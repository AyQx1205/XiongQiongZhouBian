"""订单域：orders + order_items。

`order_items` 同时充当**预占明细**——v4 删掉了独立的 `stock_reservation` 表。
`SUM(qty) WHERE order.state IN ('RESERVED','PAYING')` 就是「当前占用了多少」，
不需要再维护一份会与订单表脱节的状态。

时间精度：`expire_at` / `pay_deadline` 用 `DATETIME(3)`。秒级精度下，
「15 分钟超时」和「90 秒支付死线」的边界判断会在同一秒内出现歧义，
而这两个字段恰恰是 `close_expired` / `pay_timeout` 的扫描条件。
"""

import enum
import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import Enum as SAEnum
from sqlalchemy import ForeignKey, Index, Numeric, String, Uuid, func
from sqlalchemy.dialects.mysql import DATETIME as MySQLDateTime
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

# 毫秒精度：MySQL 的 DATETIME 默认 0 位小数
DateTime3 = MySQLDateTime(fsp=3)


class OrderState(str, enum.Enum):
    CREATED = "CREATED"
    RESERVED = "RESERVED"
    PAYING = "PAYING"
    PAID = "PAID"
    FULFILLED = "FULFILLED"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"


class Order(Base):
    __tablename__ = "orders"

    order_no: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    state: Mapped[OrderState] = mapped_column(
        SAEnum(
            OrderState,
            name="order_state",
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
    )
    amount_total: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    expire_at: Mapped[datetime] = mapped_column(DateTime3, nullable=False)
    pay_deadline: Mapped[datetime | None] = mapped_column(DateTime3, nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime3, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime3, nullable=False, server_default=func.now(3)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime3, nullable=False, server_default=func.now(3)
    )
    # 收货地址的哈希（不存明文）。用于识别「同一地址多个账号」的黄牛行为，
    # 也避免把用户的真实地址散落在订单表里。
    address_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    items: Mapped[list["OrderItem"]] = relationship(
        back_populates="order", cascade="all, delete-orphan", lazy="selectin"
    )

    __table_args__ = (
        # 「我的订单」按时间倒序
        Index("idx_user_created", "user_id", "created_at"),
        # 超时关单：WHERE state='RESERVED' AND expire_at < NOW()
        Index("idx_state_expire", "state", "expire_at"),
        # 支付超时：WHERE state='PAYING' AND pay_deadline < NOW()
        Index("idx_state_paydeadline", "state", "pay_deadline"),
        # 风控：同一地址在时间窗内的订单
        Index("idx_orders_address", "address_hash", "created_at"),
    )

    def __repr__(self) -> str:
        return f"<Order {self.order_no} state={self.state} amount={self.amount_total}>"


class OrderItem(Base):
    __tablename__ = "order_items"

    order_no: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("orders.order_no", ondelete="CASCADE"),
        primary_key=True,
    )
    sku_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    qty: Mapped[int] = mapped_column(nullable=False)
    # 下单时的价格快照：商品改价不能改变历史订单的金额
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)

    order: Mapped[Order] = relationship(back_populates="items")

    __table_args__ = (
        # 不变式 ②③ 的对账查询按 sku 聚合，反向也要能查
        Index("idx_items_sku", "sku_id"),
    )

    def __repr__(self) -> str:
        return f"<OrderItem {self.order_no}/{self.sku_id} qty={self.qty}>"
