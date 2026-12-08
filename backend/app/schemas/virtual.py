"""虚拟道具接口模型。"""

import uuid
from datetime import datetime

from pydantic import BaseModel, Field


class CodeRedeemRequest(BaseModel):
    # 上限 128 字符：正常码不会这么长，但足够容纳各种格式的渠道码；
    # 下限 4 只是挡住空串和明显的误输入。
    code: str = Field(min_length=4, max_length=128)


class CodeRedeemResponse(BaseModel):
    sku_id: uuid.UUID
    redeemed_at: datetime
    message: str = "兑换成功"
