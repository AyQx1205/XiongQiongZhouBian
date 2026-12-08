"""虚拟道具：发码、核销、码池导入（M3）。

三条不变式：

1. **一个订单的一个 SKU 只发一次**：`virtual_deliveries(order_no, sku_id)`
   主键；消费者重投时先查它，命中就跳过。
2. **一个兑换码只会被核销一次**：核销走「锁定读 + 状态迁移」，并发下第二个
   请求排队，醒来看到的是 `REDEEMED`，返回 409 而不是重复发放权益。
3. **码不明文落库**：只存 `sha256(pepper:code)`。pepper 独立于 JWT 密钥，
   轮换签名密钥不会让整库兑换码失效。
"""

import hashlib
import logging
import uuid
from dataclasses import dataclass

from sqlalchemy import func, select, update
from sqlalchemy.dialects.mysql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.exceptions import ConflictError, NotFoundError
from app.core.metrics import observe_virtual_code
from app.models.product import Sku
from app.models.virtual import (
    CodeStatus,
    VirtualCode,
    VirtualCodePool,
    VirtualDelivery,
)

logger = logging.getLogger(__name__)


class InsufficientCodes(RuntimeError):
    """码池不够。消费者会 nack 进 DLQ，等运维补码后人工重放。"""

    def __init__(self, sku_id: uuid.UUID, wanted: int, got: int) -> None:
        self.sku_id = sku_id
        self.wanted = wanted
        self.got = got
        super().__init__(f"SKU {sku_id} 可用兑换码不足：需要 {wanted}，实际 {got}")


def hash_code(code: str) -> str:
    """`sha256(pepper:code)`。调用方负责去掉首尾空白。"""
    material = f"{settings.virtual_code_pepper}:{code.strip()}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


async def has_pool(session: AsyncSession, sku_id: uuid.UUID) -> bool:
    pool = await session.scalar(
        select(VirtualCodePool.sku_id).where(VirtualCodePool.sku_id == sku_id)
    )
    return pool is not None


@dataclass
class ImportResult:
    read: int
    unique: int
    inserted: int

    @property
    def duplicates(self) -> int:
        return self.unique - self.inserted


async def import_codes(
    session: AsyncSession,
    *,
    sku_id: uuid.UUID,
    codes: list[str],
    name: str | None = None,
) -> ImportResult:
    """把明文码导入池子。重复码（文件内或库里已有）静默忽略。

    文件内先去重再入库：十万行里重复十几条很常见，`INSERT IGNORE` 逐条撞
    唯一键的代价比先 set 去重高得多。
    """
    sku_exists = await session.scalar(select(Sku.id).where(Sku.id == sku_id))
    if sku_exists is None:
        raise NotFoundError(f"SKU {sku_id} 不存在", code="SKU_NOT_FOUND")

    cleaned = [code.strip() for code in codes if code.strip()]
    unique_codes = sorted(set(cleaned))
    if not unique_codes:
        return ImportResult(read=0, unique=0, inserted=0)

    await session.execute(
        insert(VirtualCodePool).prefix_with("IGNORE").values(sku_id=sku_id, name=name)
    )

    inserted = 0
    for start in range(0, len(unique_codes), 1000):
        chunk = unique_codes[start : start + 1000]
        statement = (
            insert(VirtualCode)
            .prefix_with("IGNORE")
            .values(
                [{"sku_id": sku_id, "code_hash": hash_code(code)} for code in chunk]
            )
        )
        result = await session.execute(statement)
        inserted += int(result.rowcount or 0)

    await session.flush()
    logger.info(
        "virtual codes imported",
        extra={
            "extra_fields": {
                "sku_id": str(sku_id),
                "read": len(cleaned),
                "unique": len(unique_codes),
                "inserted": inserted,
            }
        },
    )
    return ImportResult(read=len(cleaned), unique=len(unique_codes), inserted=inserted)


async def issue_for_order(
    session: AsyncSession,
    *,
    order_no: str,
    user_id: uuid.UUID,
    items: list[tuple[uuid.UUID, int]],
) -> list[tuple[uuid.UUID, int]]:
    """给订单里的虚拟 SKU 各发 `qty` 个码。

    返回本次**实际新发**的 `(sku_id, qty)`；非虚拟 SKU 与已发过的 SKU 不在
    返回值里。任何一步不够都会抛 `InsufficientCodes`，由调用方整体回滚。
    """
    issued: list[tuple[uuid.UUID, int]] = []

    for sku_id, qty in items:
        if qty <= 0:
            continue
        if not await has_pool(session, sku_id):
            # 实物（或还没配置成虚拟道具）——不归发码链路管
            continue

        if await session.get(VirtualDelivery, (order_no, sku_id)) is not None:
            # 幂等：这个订单的这个 SKU 已经发过了（重投/重试）
            continue

        picked = list(
            (
                await session.scalars(
                    select(VirtualCode.id)
                    .where(
                        VirtualCode.sku_id == sku_id,
                        VirtualCode.status == CodeStatus.UNUSED,
                    )
                    .order_by(VirtualCode.id)
                    .limit(qty)
                    .with_for_update(skip_locked=True)
                )
            ).all()
        )
        if len(picked) < qty:
            raise InsufficientCodes(sku_id, qty, len(picked))

        result = await session.execute(
            update(VirtualCode)
            .where(
                VirtualCode.id.in_(picked),
                VirtualCode.status == CodeStatus.UNUSED,
            )
            .values(
                status=CodeStatus.ISSUED,
                order_no=order_no,
                user_id=user_id,
                issued_at=func.now(3),
            )
        )
        if result.rowcount != qty:  # pragma: no cover — 行已锁，理论不可达
            raise InsufficientCodes(sku_id, qty, int(result.rowcount))

        session.add(VirtualDelivery(order_no=order_no, sku_id=sku_id, qty=qty))
        await session.flush()
        observe_virtual_code("issued", qty)
        issued.append((sku_id, qty))

    return issued


async def redeem_code(
    session: AsyncSession, *, user_id: uuid.UUID, code: str
) -> VirtualCode:
    """核销：`ISSUED → REDEEMED`，只能核销发给自己的码。

    用锁定读而不是「条件 UPDATE + 失败后猜原因」：并发核销同一个码时，
    第二个请求会阻塞在行锁上，醒来看到 `REDEEMED`，可以准确返回 409；
    条件更新只能告诉我们 0 行，还要再查一次，而且读到的可能是旧快照。
    """
    digest = hash_code(code)
    row = await session.scalar(
        select(VirtualCode).where(VirtualCode.code_hash == digest).with_for_update()
    )

    # 不区分「不存在」和「不是你的」：两者都 404，避免探测他人码
    if row is None or row.user_id != user_id:
        raise NotFoundError("兑换码不存在", code="CODE_NOT_FOUND")
    if row.status is CodeStatus.REDEEMED:
        raise ConflictError("兑换码已使用", code="CODE_ALREADY_REDEEMED")
    if row.status is CodeStatus.UNUSED:
        raise ConflictError("兑换码尚未发放", code="CODE_NOT_ISSUED")

    row.status = CodeStatus.REDEEMED
    row.redeemed_at = func.now(3)
    await session.flush()
    # redeemed_at 是服务端表达式，flush 后属性处于 expired 状态；
    # 不 refresh 的话，序列化响应时会在异步上下文里触发懒加载（MissingGreenlet）。
    await session.refresh(row)
    observe_virtual_code("redeemed", 1)
    return row
