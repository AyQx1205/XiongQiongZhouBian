"""商品域数据访问。

只做查询拼装，不含业务判断（那在 service 层）。
分页排序固定为 `created_at DESC, id DESC`——加 `id` 是为了稳定排序，
否则同一秒创建的记录在翻页时可能重复出现或漏掉。
"""

import uuid

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.product import Product, ProductStatus, Sku
from app.schemas.product import ProductCreate, ProductUpdate, SkuCreate


class ProductRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create(self, data: ProductCreate) -> Product:
        product = Product(
            name=data.name,
            description=data.description,
            category=data.category,
            status=data.status,
        )
        product.skus = [
            Sku(spec=sku.spec, price=sku.price) for sku in data.skus
        ]
        self.session.add(product)
        await self.session.flush()
        return product

    async def add_sku(self, product: Product, data: SkuCreate) -> Sku:
        sku = Sku(product_id=product.id, spec=data.spec, price=data.price)
        self.session.add(sku)
        await self.session.flush()
        return sku

    async def get_by_id(self, product_id: uuid.UUID) -> Product | None:
        return await self.session.get(Product, product_id)

    async def get_by_id_for_update(self, product_id: uuid.UUID) -> Product | None:
        """行锁版本，T07 下单时用：确认商品仍在售的同一瞬间不能被下架。"""
        result = await self.session.execute(
            select(Product).where(Product.id == product_id).with_for_update()
        )
        return result.scalar_one_or_none()

    def _filtered(
        self, stmt: Select, category: str | None, status: ProductStatus | None
    ) -> Select:
        if category is not None:
            stmt = stmt.where(Product.category == category)
        if status is not None:
            stmt = stmt.where(Product.status == status)
        return stmt

    async def list_page(
        self,
        *,
        page: int,
        size: int,
        category: str | None = None,
        status: ProductStatus | None = None,
    ) -> tuple[list[Product], int]:
        base = self._filtered(select(Product), category, status)

        total = await self.session.scalar(
            self._filtered(
                select(func.count()).select_from(Product), category, status
            )
        )

        rows = await self.session.scalars(
            base.order_by(Product.created_at.desc(), Product.id.desc())
            .offset((page - 1) * size)
            .limit(size)
        )
        return list(rows), int(total or 0)

    async def update(self, product: Product, data: ProductUpdate) -> Product:
        for field, value in data.model_dump(exclude_none=True).items():
            setattr(product, field, value)
        await self.session.flush()
        return product

    async def count_skus(self, product_id: uuid.UUID) -> int:
        return int(
            await self.session.scalar(
                select(func.count())
                .select_from(Sku)
                .where(Sku.product_id == product_id)
            )
            or 0
        )
