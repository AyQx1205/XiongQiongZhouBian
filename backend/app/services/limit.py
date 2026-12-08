"""限购与地址风控（M4）。

**限购为什么放在数据库里做条件更新**：`qty + n <= limit` 与 `qty + n` 必须是
同一条语句的原子结果。先查再改在并发下会放过超买——和库存超卖是同一类
错误，只是维度换成了「用户 × 商品」。

**Redis 只是前置削峰**：缓存里的计数可能落后（进程重启、过期），所以它
只能用来「提前拒绝明显超限的请求」，最终裁决永远在数据库。Redis 挂了
直接 fail-open，不能因为限流缓存不可用就让正常用户下不了单。

**地址风控是启发式规则，不是判决**：同一地址关联的账号数超过阈值就拒绝，
宁可误伤家庭用户，也不让黄牛用一个地址批量下单。阈值和时间窗都可配置，
后续接人工审核时把「拒绝」换成「进队列」即可。
"""

import hashlib
import logging
import uuid
from collections import defaultdict
from dataclasses import dataclass

from sqlalchemy import bindparam, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.exceptions import ConflictError
from app.models.limit import UserPurchaseStat
from app.models.product import Sku

logger = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 7 * 24 * 3600


def hash_address(address: str | None) -> str | None:
    """规范化后哈希：空白折叠、大小写不敏感，避免「同一地址写成两行」。"""
    if not address or not address.strip():
        return None
    normalized = " ".join(address.split()).lower()
    material = f"{settings.address_pepper}:{normalized}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def limit_key(user_id: uuid.UUID, product_id: uuid.UUID) -> str:
    return f"limit:{product_id}:{user_id}"


@dataclass(frozen=True)
class PurchaseRequirement:
    """一次下单对某个商品的限购占用。"""

    product_id: uuid.UUID
    limit: int
    qty: int


def aggregate_requirements(
    priced: list[tuple[uuid.UUID, int, uuid.UUID, int | None]],
) -> list[PurchaseRequirement]:
    """按商品聚合：同一订单里有多个 SKU 属于同一商品时，数量要相加。

    参数项为 `(sku_id, qty, product_id, max_per_user)`。
    """
    totals: dict[uuid.UUID, list[int]] = {}
    for _, qty, product_id, max_per_user in priced:
        if max_per_user is None:
            continue
        entry = totals.setdefault(product_id, [max_per_user, 0])
        entry[1] += qty
    return [
        PurchaseRequirement(product_id=product_id, limit=limit, qty=qty)
        for product_id, (limit, qty) in totals.items()
    ]


# 无条件累加，再由调用方在同一事务里回读判断是否超限。
#
# **不依赖 rowcount 判断超限**：MySQL 的 `ON DUPLICATE KEY UPDATE` 在
# 「值未变」时返回 0，但驱动若开了 `CLIENT_FOUND_ROWS` 就会返回 1，
# 同一段代码在换驱动/换参数时会静默放过超买。回读是确定性的。
_UPSERT_SQL = text(
    """
    INSERT INTO user_purchase_stats (user_id, product_id, qty, updated_at)
    VALUES (:user_id, :product_id, :qty, NOW(3))
    ON DUPLICATE KEY UPDATE
        qty = qty + VALUES(qty),
        updated_at = NOW(3)
    """
)


async def enforce_purchase_limits(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    requirements: list[PurchaseRequirement],
) -> None:
    """先占用、再校验；超限抛 ConflictError，由外层事务整体回滚。

    「先加后检查」看起来反直觉，但它把并发窗口压到了零：并发的两个请求
    各自累加，然后各自回读——只有一个能看到 `qty <= limit`。如果先读后写，
    两个请求会同时读到旧值然后都通过。
    """
    for requirement in requirements:
        await session.execute(
            _UPSERT_SQL,
            {
                "user_id": user_id.hex,
                "product_id": requirement.product_id.hex,
                "qty": requirement.qty,
            },
        )
        current = await session.scalar(
            select(UserPurchaseStat.qty)
            .where(
                UserPurchaseStat.user_id == user_id,
                UserPurchaseStat.product_id == requirement.product_id,
            )
            .with_for_update()
        )
        if current is None or int(current) > requirement.limit:
            raise ConflictError(
                "超出每人限购数量",
                code="PURCHASE_LIMIT_EXCEEDED",
                details={
                    "product_id": str(requirement.product_id),
                    "limit": requirement.limit,
                    "already": int(current or 0) - requirement.qty,
                    "requested": requirement.qty,
                },
            )


async def release_purchase_quota(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    product_id: uuid.UUID,
    qty: int,
) -> None:
    """取消 / 超时关单时归还额度，`GREATEST` 保证不会为负。"""
    await session.execute(
        update(UserPurchaseStat)
        .where(
            UserPurchaseStat.user_id == user_id,
            UserPurchaseStat.product_id == product_id,
        )
        .values(
            qty=func.greatest(UserPurchaseStat.qty - qty, 0),
            updated_at=func.now(3),
        )
    )


async def product_ids_for_skus(
    session: AsyncSession, sku_ids: list[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID]:
    if not sku_ids:
        return {}
    rows = await session.execute(
        select(Sku.id, Sku.product_id).where(Sku.id.in_(sku_ids))
    )
    return {row[0]: row[1] for row in rows}


async def count_address_accounts(
    session: AsyncSession,
    *,
    address_hash: str,
    product_ids: list[uuid.UUID],
    exclude_user_id: uuid.UUID,
    window_days: int | None = None,
) -> int:
    """同一地址、同一商品、时间窗内的**其他**账号数。"""
    if not product_ids:
        return 0
    statement = text(
        """
        SELECT COUNT(DISTINCT o.user_id)
          FROM orders o
          JOIN order_items oi ON oi.order_no = o.order_no
          JOIN skus s ON s.id = oi.sku_id
         WHERE o.address_hash = :address_hash
           AND o.user_id <> :user_id
           AND o.created_at >= NOW(3) - INTERVAL :days DAY
           AND s.product_id IN :product_ids
        """
    ).bindparams(bindparam("product_ids", expanding=True))

    return int(
        await session.scalar(
            statement,
            {
                "address_hash": address_hash,
                "user_id": exclude_user_id.hex,
                "days": window_days or settings.risk_address_window_days,
                "product_ids": [product_id.hex for product_id in product_ids],
            },
        )
        or 0
    )


class PurchaseLimitGate:
    """Redis 前置检查：只读缓存，命中超限就拒绝，不碰数据库。

    缓存值可能落后于数据库，所以这里**只做「明确超限」的拒绝**，
    不做「看起来没超」的放行承诺——放行之后仍由数据库裁决。
    """

    def __init__(self, redis) -> None:
        self.redis = redis

    async def check(
        self,
        *,
        user_id: uuid.UUID,
        requirements: list[PurchaseRequirement],
    ) -> None:
        for requirement in requirements:
            try:
                raw = await self.redis.get(limit_key(user_id, requirement.product_id))
            except Exception as exc:  # noqa: BLE001 — 前置检查不能变成下单故障
                logger.warning(
                    "purchase limit cache unavailable, fail-open",
                    extra={"extra_fields": {"err": type(exc).__name__}},
                )
                return
            if raw is None:
                continue
            if int(raw) + requirement.qty > requirement.limit:
                raise ConflictError(
                    "超出每人限购数量",
                    code="PURCHASE_LIMIT_EXCEEDED",
                    details={
                        "source": "cache",
                        "product_id": str(requirement.product_id),
                        "limit": requirement.limit,
                    },
                )


def per_product_quantities(
    items: list[tuple[uuid.UUID, int]],
    product_map: dict[uuid.UUID, uuid.UUID],
) -> dict[uuid.UUID, int]:
    totals: dict[uuid.UUID, int] = defaultdict(int)
    for sku_id, qty in items:
        product_id = product_map.get(sku_id)
        if product_id is not None:
            totals[product_id] += qty
    return dict(totals)
