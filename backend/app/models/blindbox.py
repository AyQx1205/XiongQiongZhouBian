"""盲盒：款式、抽盒记录（M5）。

**为什么抽盒结果要落库并带 seed**：盲盒的核心争议是「概率是否被后台改过」。
把 `seed`、`odds_version`、命中的 `variant_id` 一起写进 `box_draws`，任何
一笔历史订单都可以用 `scripts/replay_draws.py` 复算——这比公示一张概率表
更有说服力。

**为什么分款库存要单独维护**：SKU 的库存是「盒子数」，隐藏款售罄时不能
把整盒卖出去。两层库存（SKU / 款式）在每一笔成交里同时 -1，取消时同时 +1，
守恒由测试守护。

**开盒时间**：下单预占时就抽（结果落库但不对外），支付后才通过
`/orders/{no}/box` 揭示。支付后抽会出现「付了钱没货发」，预抽则最多是
「抽到后没付款」，后者由超时关单自然回收。
"""

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy import (
    Enum as SAEnum,
)
from sqlalchemy.dialects.mysql import DATETIME as MySQLDateTime
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

DateTime3 = MySQLDateTime(fsp=3)


class Rarity(str, enum.Enum):
    COMMON = "COMMON"
    RARE = "RARE"
    HIDDEN = "HIDDEN"


class BoxVariant(Base):
    __tablename__ = "box_variants"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    product_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("products.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    rarity: Mapped[Rarity] = mapped_column(
        SAEnum(
            Rarity,
            name="box_rarity",
            values_callable=lambda members: [member.value for member in members],
        ),
        nullable=False,
        default=Rarity.COMMON,
        server_default=Rarity.COMMON.value,
    )
    # 概率权重，不要求加起来是 100：概率 = weight / SUM(weight)
    weight: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    total: Mapped[int] = mapped_column(Integer, nullable=False)
    available: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        UniqueConstraint("product_id", "name", name="uq_box_variant_name"),
        # 外键会隐式建索引，显式声明避免 alembic check 报漂移
        Index("idx_box_variants_product", "product_id"),
    )

    def __repr__(self) -> str:
        return (
            f"<BoxVariant {self.name} {self.rarity} "
            f"weight={self.weight} available={self.available}/{self.total}>"
        )


class BoxDraw(Base):
    __tablename__ = "box_draws"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    order_no: Mapped[str] = mapped_column(String(32), nullable=False)
    sku_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("skus.id", ondelete="CASCADE"),
        nullable=False,
    )
    # 同一订单同一 SKU 买 3 盒 → seq 0/1/2，每盒一个独立种子
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    variant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("box_variants.id"),
        nullable=False,
    )
    seed: Mapped[str] = mapped_column(String(64), nullable=False)
    odds_version: Mapped[int] = mapped_column(Integer, nullable=False)
    # 抽盒时的权重快照：配置可以改，但历史必须可复盘
    odds_snapshot: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # 0 表示首次命中；>0 表示命中的款式当时售罄，顺延了几次
    fallback_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime3, nullable=False, server_default=func.now(3)
    )
    # 取消/超时后置位：记录保留用于审计，但不再占用款式库存
    released_at: Mapped[datetime | None] = mapped_column(DateTime3, nullable=True)

    __table_args__ = (
        UniqueConstraint("order_no", "sku_id", "seq", name="uq_box_draw_seq"),
        Index("idx_draws_order", "order_no"),
        Index("idx_draws_sku", "sku_id"),
        Index("idx_draws_variant", "variant_id"),
    )

    def __repr__(self) -> str:
        return (
            f"<BoxDraw {self.order_no}/{self.sku_id}#{self.seq} "
            f"variant={self.variant_id}>"
        )
