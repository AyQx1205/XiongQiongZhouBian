"""盲盒接口模型。"""

import uuid

from pydantic import BaseModel, Field


class BoxVariantOdds(BaseModel):
    name: str
    rarity: str
    probability: float


class BoxOddsResponse(BaseModel):
    product_id: uuid.UUID
    odds_version: int
    variants: list[BoxVariantOdds]


class BoxDrawItem(BaseModel):
    sku_id: uuid.UUID
    seq: int
    variant_name: str
    rarity: str


class BoxRevealResponse(BaseModel):
    revealed: bool
    order_no: str
    draws: list[BoxDrawItem] = Field(default_factory=list)
    message: str | None = None
