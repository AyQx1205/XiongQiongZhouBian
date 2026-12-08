"""Pydantic 模型。

按域拆文件，`__init__` 做统一出口，调用方仍然 `from app.schemas import X`，
不必关心文件布局的变化。
"""

from app.schemas.blindbox import (
    BoxDrawItem,
    BoxOddsResponse,
    BoxRevealResponse,
    BoxVariantOdds,
)
from app.schemas.order import (
    OrderCreate,
    OrderItemCreate,
    OrderItemResponse,
    OrderResponse,
    OrderSummary,
)
from app.schemas.product import (
    Page,
    PageMeta,
    ProductCreate,
    ProductDetail,
    ProductSummary,
    ProductUpdate,
    SkuCreate,
    SkuResponse,
)
from app.schemas.user import (
    LoginRequest,
    MessageResponse,
    TokenResponse,
    UserRegister,
    UserResponse,
    UserUpdate,
)
from app.schemas.virtual import CodeRedeemRequest, CodeRedeemResponse

__all__ = [
    "BoxDrawItem",
    "BoxOddsResponse",
    "BoxRevealResponse",
    "BoxVariantOdds",
    "CodeRedeemRequest",
    "CodeRedeemResponse",
    "LoginRequest",
    "MessageResponse",
    "OrderCreate",
    "OrderItemCreate",
    "OrderItemResponse",
    "OrderResponse",
    "OrderSummary",
    "Page",
    "PageMeta",
    "ProductCreate",
    "ProductDetail",
    "ProductSummary",
    "ProductUpdate",
    "SkuCreate",
    "SkuResponse",
    "TokenResponse",
    "UserRegister",
    "UserResponse",
    "UserUpdate",
]
