"""商品接口。

阶段说明：T04 只做 CRUD 与分页，**不加鉴权**。管理端鉴权需要角色模型，
当前 `users` 表没有 `role` 字段，硬加一个 `is_admin` 会在后续 RBAC 时返工。
计划里也没有这一项——先把业务跑通，鉴权属于上线前的独立任务。
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status

from app.dependencies import AdminUser, DBSession, ProductServiceDep
from app.models.product import ProductStatus
from app.schemas import (
    BoxOddsResponse,
    BoxVariantOdds,
    PageMeta,
    ProductCreate,
    ProductDetail,
    ProductSummary,
    ProductUpdate,
    SkuCreate,
    SkuResponse,
)
from app.schemas.product import Page
from app.services.blindbox import odds_for_product

router = APIRouter(prefix="/products", tags=["Products"])


@router.post("", response_model=ProductDetail, status_code=status.HTTP_201_CREATED)
async def create_product(
    data: ProductCreate, service: ProductServiceDep, _admin: AdminUser
) -> ProductDetail:
    product = await service.create(data)
    return ProductDetail.model_validate(product)


@router.get("", response_model=Page[ProductSummary])
async def list_products(
    service: ProductServiceDep,
    page: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 20,
    category: Annotated[str | None, Query(max_length=64)] = None,
    status_filter: Annotated[ProductStatus | None, Query(alias="status")] = None,
) -> Page[ProductSummary]:
    products, total = await service.list(
        page=page, size=size, category=category, status=status_filter
    )
    return Page[ProductSummary](
        items=[ProductSummary.model_validate(p) for p in products],
        meta=PageMeta(total=total, page=page, size=size),
    )


@router.get("/{product_id}", response_model=ProductDetail)
async def get_product(
    product_id: uuid.UUID, service: ProductServiceDep
) -> ProductDetail:
    # 走缓存三件套（§6.2）；Redis 不可用时 service 内部自动降级直查 DB
    return await service.get_detail(product_id)


@router.get("/{product_id}/odds", response_model=BoxOddsResponse)
async def get_box_odds(product_id: uuid.UUID, session: DBSession) -> BoxOddsResponse:
    """盲盒概率公示。

    概率按**权重占比**计算，不因为某款售罄而动态变化——售罄后的重抽规则
    写在响应之外（见 README），公示表本身必须稳定，否则用户无法核对。
    """
    product, variants = await odds_for_product(session, product_id)
    return BoxOddsResponse(
        product_id=product.id,
        odds_version=product.odds_version,
        variants=[BoxVariantOdds(**row) for row in variants],
    )


@router.patch("/{product_id}", response_model=ProductDetail)
async def update_product(
    product_id: uuid.UUID,
    data: ProductUpdate,
    service: ProductServiceDep,
    _admin: AdminUser,
) -> ProductDetail:
    product = await service.update(product_id, data)
    return ProductDetail.model_validate(product)


@router.post(
    "/{product_id}/skus",
    response_model=SkuResponse,
    status_code=status.HTTP_201_CREATED,
)
async def add_sku(
    product_id: uuid.UUID,
    data: SkuCreate,
    service: ProductServiceDep,
    _admin: AdminUser,
) -> SkuResponse:
    sku = await service.add_sku(product_id, data)
    return SkuResponse.model_validate(sku)
