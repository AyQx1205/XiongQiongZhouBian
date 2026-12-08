"""盲盒抽盒（M5）。

**确定性随机**：种子 = `HMAC(draw_seed_secret, order_no:sku_id:seq)`。
同一笔订单无论重放多少次，结果都完全一致；客户端拿不到密钥，无法预判。
种子落库后，复盘不依赖密钥是否轮换过。

**先按公示概率抽，售罄再重抽**：第一步在所有款式中按权重抽（与公示一致），
如果命中的款式已售罄，再从「有库存且未试过」的款式中按权重抽。这样
「隐藏款没了就把概率均摊给其他款」是显式规则，而不是悄悄改权重。

**两层库存同事务**：SKU 的 `available`（盒子数）由库存服务扣，款式的
`available` 由这里扣；取消时两边都还。`sum(variant.available) ==
sku.available` 是测试守护的不变式。
"""

import hashlib
import hmac
import logging
import random
import uuid
from collections.abc import Iterator
from dataclasses import dataclass

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.exceptions import BadRequestError, NotFoundError
from app.models.blindbox import BoxDraw, BoxVariant, Rarity
from app.models.order import Order, OrderState
from app.models.product import Product, ProductKind

logger = logging.getLogger(__name__)

MAX_REDRAWS = 5


class BlindBoxSoldOut(RuntimeError):
    """所有款式都没库存。调用方转成「库存不足」，走 REJECTED 留痕。"""


@dataclass(frozen=True)
class VariantSpec:
    name: str
    rarity: Rarity
    weight: int
    total: int


def draw_seed(order_no: str, sku_id: uuid.UUID, seq: int) -> str:
    material = f"{order_no}:{sku_id}:{seq}".encode("utf-8")
    return hmac.new(
        settings.draw_seed_secret.encode("utf-8"), material, hashlib.sha256
    ).hexdigest()


def _weighted_pick(variants: list[BoxVariant], rng: random.Random) -> BoxVariant:
    total = sum(variant.weight for variant in variants)
    point = rng.randrange(total)
    cumulative = 0
    for variant in variants:
        cumulative += variant.weight
        if point < cumulative:
            return variant
    return variants[-1]  # pragma: no cover — 数学上不可达


def draw_candidates(variants: list[BoxVariant], seed: str) -> Iterator[BoxVariant]:
    """按确定性顺序给出候选款式。

    第一个候选按**全量权重**抽（即公示概率）；后续候选从「有库存且未试过」
    的款式里按权重抽，用于售罄后的重抽。
    """
    rng = random.Random(int(seed, 16))

    first = _weighted_pick(variants, rng)
    yield first

    tried = {first.id}
    pool = [
        variant
        for variant in variants
        if variant.available > 0 and variant.id not in tried
    ]
    while pool:
        chosen = _weighted_pick(pool, rng)
        yield chosen
        tried.add(chosen.id)
        pool = [
            variant
            for variant in pool
            if variant.id not in tried and variant.available > 0
        ]


async def configure_variants(
    session: AsyncSession,
    *,
    product_id: uuid.UUID,
    specs: list[VariantSpec],
) -> Product:
    """配置盲盒款式（运维动作）。每次调用把概率版本 +1。

    **只做 upsert，不删除旧款式**：`box_draws` 还引用着它们。下线一个款式
    应该把它设为 `total=0`，而不是物理删除历史。
    """
    if not specs:
        raise BadRequestError("至少需要一个款式", code="BOX_NOT_CONFIGURED")
    for spec in specs:
        if spec.weight <= 0 or spec.total < 0:
            raise BadRequestError(
                "款式的权重必须为正、库存不能为负", code="INVALID_VARIANT"
            )

    product = await session.get(Product, product_id)
    if product is None:
        raise NotFoundError("Product not found")

    existing = {
        variant.name: variant
        for variant in (
            await session.scalars(
                select(BoxVariant).where(BoxVariant.product_id == product_id)
            )
        ).all()
    }

    for spec in specs:
        variant = existing.get(spec.name)
        if variant is None:
            session.add(
                BoxVariant(
                    product_id=product_id,
                    name=spec.name,
                    rarity=spec.rarity,
                    weight=spec.weight,
                    total=spec.total,
                    available=spec.total,
                )
            )
        else:
            variant.rarity = spec.rarity
            variant.weight = spec.weight
            variant.total = spec.total
            # 重新配置视为重新开池：剩余量回到总数（仅在没有在途订单时使用）
            variant.available = spec.total

    product.kind = ProductKind.BLIND_BOX
    product.odds_version += 1
    await session.flush()
    return product


async def odds_for_product(
    session: AsyncSession, product_id: uuid.UUID
) -> tuple[Product, list[dict]]:
    product = await session.get(Product, product_id)
    if product is None:
        raise NotFoundError("Product not found")
    if product.kind is not ProductKind.BLIND_BOX:
        raise BadRequestError("该商品不是盲盒", code="NOT_A_BLIND_BOX")

    variants = list(
        (
            await session.scalars(
                select(BoxVariant)
                .where(BoxVariant.product_id == product_id)
                .order_by(BoxVariant.id)
            )
        ).all()
    )
    total_weight = sum(variant.weight for variant in variants)
    if total_weight <= 0:  # pragma: no cover — configure 已校验
        raise BadRequestError("盲盒概率未配置", code="BOX_NOT_CONFIGURED")

    rows = [
        {
            "name": variant.name,
            "rarity": variant.rarity.value,
            "probability": round(variant.weight / total_weight, 6),
        }
        for variant in variants
    ]
    return product, rows


async def draw_for_order(
    session: AsyncSession,
    *,
    order_no: str,
    product_id: uuid.UUID,
    sku_id: uuid.UUID,
    qty: int,
) -> list[BoxDraw]:
    """给订单里的 `qty` 盒各抽一个款式，返回落库的记录。

    失败时抛 `BlindBoxSoldOut`；调用方必须在同一事务里回滚——包括已经扣掉
    的 SKU 库存，否则会出现「盒子卖出去了但没有款式可发」。
    """
    variants = list(
        (
            await session.scalars(
                select(BoxVariant)
                .where(BoxVariant.product_id == product_id)
                .order_by(BoxVariant.id)
            )
        ).all()
    )
    if not variants:
        raise BadRequestError("盲盒未配置款式", code="BOX_NOT_CONFIGURED")

    product = await session.get(Product, product_id)
    odds_version = product.odds_version if product is not None else 0

    draws: list[BoxDraw] = []
    # 权重快照：配置可以改，但每笔历史必须能按当时的权重复算
    snapshot = [
        {"variant_id": str(v.id), "name": v.name, "weight": v.weight} for v in variants
    ]
    for seq in range(qty):
        seed = draw_seed(order_no, sku_id, seq)
        matched = None
        attempts = 0
        for attempt, variant in enumerate(draw_candidates(variants, seed)):
            result = await session.execute(
                update(BoxVariant)
                .where(BoxVariant.id == variant.id, BoxVariant.available >= 1)
                .values(available=BoxVariant.available - 1)
            )
            if result.rowcount == 1:
                matched = variant
                attempts = attempt
                break
        if matched is None:
            raise BlindBoxSoldOut(f"SKU {sku_id} 的所有款式均已售罄（第 {seq + 1} 盒）")
        record = BoxDraw(
            order_no=order_no,
            sku_id=sku_id,
            seq=seq,
            variant_id=matched.id,
            seed=seed,
            odds_version=odds_version,
            odds_snapshot=snapshot,
            fallback_attempts=attempts,
        )
        session.add(record)
        draws.append(record)

    await session.flush()
    return draws


async def release_draws(session: AsyncSession, order_no: str) -> int:
    """取消/超时：把该订单占用的款式库存还回去。

    只处理 `released_at IS NULL` 的记录，重复调用不会多还。记录不删除——
    `box_draws` 是审计数据，取消不应该抹掉「当时抽到了什么」。
    """
    rows = list(
        (
            await session.scalars(
                select(BoxDraw)
                .where(
                    BoxDraw.order_no == order_no,
                    BoxDraw.released_at.is_(None),
                )
                .with_for_update()
            )
        ).all()
    )
    for row in rows:
        await session.execute(
            update(BoxVariant)
            .where(BoxVariant.id == row.variant_id)
            .values(available=BoxVariant.available + 1)
        )
        row.released_at = func.now(3)
    return len(rows)


REVEAL_STATES = {
    OrderState.PAID,
    OrderState.FULFILLED,
    OrderState.COMPLETED,
}


async def reveal_for_order(
    session: AsyncSession, order: Order
) -> tuple[bool, list[dict]]:
    """支付后才揭示抽盒结果。

    未支付返回 `(False, [])`：抽盒记录在预占时就已落库，但对外不可见——
    否则「抽到隐藏款不付款」会占住稀缺款。
    """
    if order.state not in REVEAL_STATES:
        return False, []

    draws = list(
        (
            await session.scalars(
                select(BoxDraw)
                .where(
                    BoxDraw.order_no == order.order_no,
                    BoxDraw.released_at.is_(None),
                )
                .order_by(BoxDraw.seq)
            )
        ).all()
    )
    if not draws:
        return False, []

    variant_ids = {draw.variant_id for draw in draws}
    variants = {
        variant.id: variant
        for variant in (
            await session.scalars(
                select(BoxVariant).where(BoxVariant.id.in_(variant_ids))
            )
        ).all()
    }

    return True, [
        {
            "sku_id": draw.sku_id,
            "seq": draw.seq,
            "variant_name": variants[draw.variant_id].name,
            "rarity": variants[draw.variant_id].rarity.value,
        }
        for draw in draws
        if draw.variant_id in variants
    ]


def variant_quantities(variants: list[BoxVariant]) -> dict[str, int]:
    """测试/运维用：按稀有度汇总剩余量。"""
    result: dict[str, int] = {}
    for variant in variants:
        result[variant.rarity.value] = (
            result.get(variant.rarity.value, 0) + variant.available
        )
    return result
