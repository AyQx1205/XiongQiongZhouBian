"""事务性 Outbox 与消费幂等表（M1）。

**为什么不是「业务写库 + 直接 publish」**：两步之间没有事务，进程在任何
位置崩溃都会留下两种坏状态之一——订单已支付但事件丢了，或事件发出去了
但订单回滚了。Outbox 把「要发什么」和业务数据写在同一个事务里，再由一个
独立的 relay 进程把 PENDING 行投递出去：崩溃只会导致「晚发」，不会导致
「丢发」或「错发」。

**状态机只有三条边**：`PENDING → SENT`（投递成功）、`PENDING → PENDING`
（失败退避重试）、`PENDING → FAILED`（超过重试上限，等人工介入）。没有
`SENT → *`：已投递的消息不该被应用层再碰，消费端幂等由 `processed_events`
负责，而不是靠重发。

**`next_attempt_at` 兼作租约**：relay 认领时把它推到 `NOW + lease`，
并发 worker 不会重复认领同一行；worker 崩溃后租约到期，下一轮自动接手。
这比引入 `PUBLISHING` 状态少一次状态迁移，也少一类「卡在中间态」的故障。
"""

import enum
from datetime import datetime

from sqlalchemy import JSON, BigInteger, Index, Integer, String, Text, func, text
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.mysql import DATETIME as MySQLDateTime
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

DateTime3 = MySQLDateTime(fsp=3)


class OutboxStatus(str, enum.Enum):
    PENDING = "PENDING"
    SENT = "SENT"
    FAILED = "FAILED"


class Outbox(Base):
    __tablename__ = "outbox"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    # 消费端的幂等键。relay 重投不会改变它，消费者据此去重。
    event_id: Mapped[str] = mapped_column(String(36), unique=True, nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    event_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    aggregate_type: Mapped[str] = mapped_column(String(32), nullable=False)
    aggregate_id: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    headers: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[OutboxStatus] = mapped_column(
        SAEnum(
            OutboxStatus,
            name="outbox_status",
            values_callable=lambda members: [member.value for member in members],
        ),
        nullable=False,
        default=OutboxStatus.PENDING,
        server_default=OutboxStatus.PENDING.value,
    )
    retry_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    # relay 的认领租约 / 退避时间。NULL 表示「立刻可投递」。
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime3, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime3, nullable=False, server_default=func.now(3)
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime3, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        # relay 的扫描条件：status='PENDING' AND (next_attempt_at IS NULL
        # OR next_attempt_at <= NOW(3)) ORDER BY id
        Index("idx_outbox_ready", "status", "next_attempt_at"),
    )

    def __repr__(self) -> str:
        return (
            f"<Outbox {self.id} {self.event_type} {self.status} "
            f"retry={self.retry_count}>"
        )


class ProcessedEvent(Base):
    """消费幂等锚点：`(consumer, event_id)` 唯一。

    按消费者而不是按事件建主键：同一事件会被多个消费者各处理一次
    （发码、通知），共用一个 event_id 主键会让第二个消费者永远「已处理」。
    """

    __tablename__ = "processed_events"

    consumer: Mapped[str] = mapped_column(String(64), primary_key=True)
    event_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    processed_at: Mapped[datetime] = mapped_column(
        DateTime3, nullable=False, server_default=func.now(3)
    )

    def __repr__(self) -> str:
        return f"<ProcessedEvent {self.consumer}/{self.event_id}>"
