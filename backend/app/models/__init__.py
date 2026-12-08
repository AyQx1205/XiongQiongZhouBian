"""ORM 模型。

所有模型必须在这里 import 一次，Alembic 的 `target_metadata` 才看得见它们
（`Base.metadata` 只收集「已导入模块」里定义的表）。
"""

from app.models.blindbox import BoxDraw, BoxVariant, Rarity
from app.models.infra import IdempotencyKey
from app.models.inventory import Inventory
from app.models.limit import UserPurchaseStat
from app.models.order import Order, OrderItem, OrderState
from app.models.outbox import Outbox, OutboxStatus, ProcessedEvent
from app.models.product import Product, ProductKind, ProductStatus, Sku
from app.models.user import User, UserRole
from app.models.virtual import (
    CodeStatus,
    VirtualCode,
    VirtualCodePool,
    VirtualDelivery,
)

__all__ = [
    "BoxDraw",
    "BoxVariant",
    "CodeStatus",
    "IdempotencyKey",
    "Inventory",
    "Order",
    "OrderItem",
    "OrderState",
    "Outbox",
    "OutboxStatus",
    "ProcessedEvent",
    "Product",
    "ProductKind",
    "ProductStatus",
    "Rarity",
    "Sku",
    "User",
    "UserRole",
    "UserPurchaseStat",
    "VirtualCode",
    "VirtualCodePool",
    "VirtualDelivery",
]
