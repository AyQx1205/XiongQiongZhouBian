"""订单域请求 / 响应模型。

**请求体里没有 `idem_key`**：幂等键走 `Idempotency-Key` 请求头。
原因是它的生命周期属于「一次提交动作」，不属于「一份订单内容」——
放进请求体意味着客户端每次都要在 JSON 里塞一个与业务无关的字段，
而且一旦重试时改了 body（比如数量从 3 改成 2）却复用同一个键，
服务端会返回旧订单，客户端会以为改单成功了。

`idem_key` 由客户端生成（UUID / 请求 ID），服务端只保证「同键同单」。
"""

import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.order import OrderState


class OrderItemCreate(BaseModel):
    sku_id: uuid.UUID
    # 上限 999：既挡住「误输入 6 个 0」这种明显错误，也不至于把
    # 正常的批量采购挡在门外。
    qty: int = Field(ge=1, le=999)


class OrderCreate(BaseModel):
    items: list[OrderItemCreate] = Field(min_length=1, max_length=20)
    # 收货地址（可选）：只用于风控哈希与后续履约，当前不落明文。
    # 上限 200 字符足够容纳中文地址 + 备注。
    address: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def _no_duplicate_sku(self) -> "OrderCreate":
        """同一 SKU 不允许出现两次。

        合并数量看起来更「友好」，但它会让「客户端传了 1 件、服务端扣了 2 件」
        这种差异变得不可见。下单失败重试时最怕的就是这种静默改写，
        所以宁可 422 让客户端把请求改对。
        """
        seen: set[uuid.UUID] = set()
        for item in self.items:
            if item.sku_id in seen:
                raise ValueError("同一 SKU 不能重复出现，请合并数量")
            seen.add(item.sku_id)
        return self


class OrderItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    sku_id: uuid.UUID
    qty: int
    # 下单时的价格快照，不是商品当前价
    price: Decimal


class OrderSummary(BaseModel):
    """列表项：不含 items。列表页拉 20 个订单再展开各自明细纯属浪费。"""

    model_config = ConfigDict(from_attributes=True)

    order_no: str
    state: OrderState
    amount_total: Decimal
    created_at: datetime


class OrderResponse(OrderSummary):
    expire_at: datetime
    # `PAYING` 期间才有值；客户端据此显示「还剩 N 秒完成支付」。
    # 它是 `PAYING → RESERVED` 的判据（§5.2），展示出来比让前端自己算准。
    pay_deadline: datetime | None = None
    paid_at: datetime | None = None
    items: list[OrderItemResponse]
