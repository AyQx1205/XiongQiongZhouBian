"""基础设施表：下单幂等。

Redis 是幂等判定的快路径，这张表是兜底——Redis 丢了、过期了、或者进程
重启后内存里的值没了，唯一键冲突仍然能挡住重复下单。

**不能只靠 Redis**：`SET NX` 成功但后续事务失败时，Key 已经占住，用户重试
会被误判为「重复下单」而拿不到订单。DB 唯一键的好处是「只有真正提交成功
的订单才占用它」。
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, String, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class IdempotencyKey(Base):
    __tablename__ = "idempotency_keys"

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True
    )
    idem_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    order_no: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:
        return f"<IdempotencyKey {self.user_id}/{self.idem_key} -> {self.order_no}>"
