"""商品域：SPU（Product）+ SKU。

两层结构的原因：库存与下单的最小粒度是 SKU（「黑色-L」和「白色-M」是两个
可独立售罄的东西），而展示、分类、上下架是 SPU 的属性。

时钟精度：MySQL 的 `DATETIME` 默认 0 位小数，对 `created_at` 足够；
订单域的 `expire_at` / `pay_deadline` 需要毫秒级，那是 T07 的事。
"""

import enum
import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import Enum as SAEnum
from sqlalchemy import (
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class ProductStatus(str, enum.Enum):
    ON_SALE = "ON_SALE"
    OFF_SALE = "OFF_SALE"


class ProductKind(str, enum.Enum):
    """商品形态：手办（实物）/ 盲盒 / 虚拟道具。

    决定履约路径：实物走发货，盲盒下单时抽款、支付后揭示，虚拟道具走发码。
    """

    FIGURE = "FIGURE"
    BLIND_BOX = "BLIND_BOX"
    VIRTUAL = "VIRTUAL"


class Product(Base):
    __tablename__ = "products"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[ProductStatus] = mapped_column(
        SAEnum(
            ProductStatus,
            name="product_status",
            values_callable=lambda e: [member.value for member in e],
        ),
        nullable=False,
        default=ProductStatus.ON_SALE,
        server_default=ProductStatus.ON_SALE.value,
    )
    # 每人限购件数（按商品聚合所有 SKU）。NULL = 不限购。
    # 放在商品而不是 SKU 上：限量手办的「每人 2 件」通常跨款式计算。
    max_per_user: Mapped[int | None] = mapped_column(Integer, nullable=True)

    kind: Mapped[ProductKind] = mapped_column(
        SAEnum(
            ProductKind,
            name="product_kind",
            values_callable=lambda members: [member.value for member in members],
        ),
        nullable=False,
        default=ProductKind.FIGURE,
        server_default=ProductKind.FIGURE.value,
    )
    # 概率版本：改款式/权重时 +1，抽盒记录带上它才能复盘
    odds_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )

    created_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), nullable=False
    )

    skus: Mapped[list["Sku"]] = relationship(
        back_populates="product",
        cascade="all, delete-orphan",
        lazy="selectin",
    )

    __table_args__ = (
        # 与迁移 0003 保持一致。**索引必须声明在模型里**：
        # 1. `alembic revision --autogenerate` 以 metadata 为准，模型里没有
        #    就会生成 `op.drop_index`，一次例行迁移就把线上索引删掉；
        # 2. 集成测试用 `create_all` 建表，模型里没有就测不到索引。
        Index(
            "idx_products_category_status_created",
            "category",
            "status",
            "created_at",
            "id",
        ),
        Index(
            "idx_products_status_created",
            "status",
            "created_at",
            "id",
        ),
    )

    def __repr__(self) -> str:
        return f"<Product id={self.id} name={self.name} status={self.status}>"


class Sku(Base):
    __tablename__ = "skus"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    product_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("products.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    spec: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # 金额一律 Decimal：float 在 0.1 + 0.2 上就已经不精确，金额不能赌
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)

    product: Mapped[Product] = relationship(back_populates="skus")

    def __repr__(self) -> str:
        return f"<Sku id={self.id} spec={self.spec} price={self.price}>"
