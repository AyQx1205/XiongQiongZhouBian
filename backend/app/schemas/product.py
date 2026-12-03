"""商品域请求 / 响应模型。

金额用 `Decimal` 而不是 `float`：Pydantic v2 在 JSON 模式下把 `Decimal`
序列化成**字符串**（`"9.99"`），这是刻意的——JSON 的 number 是 IEEE754，
前端 `JSON.parse` 之后 0.1+0.2 就不再精确。前端按字符串展示、按分转整数计算。
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from app.models.product import ProductStatus

T = TypeVar("T")


class SkuCreate(BaseModel):
    spec: str | None = Field(default=None, max_length=128)
    price: Decimal = Field(gt=0, max_digits=10, decimal_places=2)


class ProductCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    description: str | None = None
    category: str | None = Field(default=None, max_length=64)
    status: ProductStatus = ProductStatus.ON_SALE
    # 允许「建商品的同时建 SKU」，避免前端两次往返后留下一个没有 SKU 的空商品
    skus: list[SkuCreate] = Field(default_factory=list)


class ProductUpdate(BaseModel):
    """PATCH 语义：只改传了的字段。

    `status` 单独走 `/products/{id}/status` 也可以，但合并进 PATCH 少一个端点；
    下架在业务上就是一次状态变更，没有额外副作用。
    """

    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = None
    category: str | None = Field(default=None, max_length=64)
    status: ProductStatus | None = None


class SkuResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    spec: str | None
    price: Decimal


class ProductSummary(BaseModel):
    """列表页只需要这些，不返回 SKU 明细——列表一次拉几十个 SKU 纯属浪费。"""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    category: str | None
    status: ProductStatus
    created_at: datetime


class ProductDetail(ProductSummary):
    description: str | None
    skus: list[SkuResponse]


class PageMeta(BaseModel):
    total: int
    page: int
    size: int

    @property
    def pages(self) -> int:
        return (self.total + self.size - 1) // self.size if self.size else 0


class Page(BaseModel, Generic[T]):
    items: list[T]
    meta: PageMeta
