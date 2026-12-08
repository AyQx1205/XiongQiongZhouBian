"""事件信封与事件目录（M1）。

事件是**业务事实**，不是命令：`order.paid` 描述「订单已支付」，而不是
「去发码」。这样同一个事件可以被多个消费者各自解释，生产者不需要知道
下游有谁——这是把「发码」从支付链路里摘出去的前提。

三条约定：

1. **`event_id` 由生产者在事务内生成**，并随 outbox 行一起落库。relay 重投
   时 id 不变，消费者据此去重（`processed_events`）。
2. **`occurred_at` 用 DB 时钟**（`services/clock.db_now`）。事件时间与订单
   时间必须同源，否则排查「支付成功但迟迟没发码」时先要换算时区。
3. **`version` 只增不改**。消费者按 `(type, version)` 分支，字段只能追加。
   真要改语义就发新类型，不要偷偷改 payload 形状。
"""

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class EventType(str, Enum):
    """事件目录。新增事件先加在这里，而不是散在字符串里。"""

    ORDER_PAID = "order.paid"
    ORDER_CANCELLED = "order.cancelled"


CURRENT_VERSION = 1


@dataclass(frozen=True, slots=True)
class Event:
    event_id: str
    event_type: str
    event_version: int
    occurred_at: datetime
    aggregate_type: str
    aggregate_id: str
    payload: dict[str, Any]
    headers: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def create(
        cls,
        event_type: EventType | str,
        *,
        aggregate_type: str,
        aggregate_id: str,
        payload: dict[str, Any],
        occurred_at: datetime,
        headers: dict[str, Any] | None = None,
    ) -> "Event":
        return cls(
            event_id=str(uuid.uuid4()),
            event_type=(
                event_type.value if isinstance(event_type, EventType) else event_type
            ),
            event_version=CURRENT_VERSION,
            occurred_at=occurred_at,
            aggregate_type=aggregate_type,
            aggregate_id=str(aggregate_id),
            payload=payload,
            headers=dict(headers or {}),
        )

    def to_body(self) -> dict[str, Any]:
        """AMQP body。只放 JSON 原生类型，消费者不需要知道 Python 类型。"""
        return {
            "event_id": self.event_id,
            "type": self.event_type,
            "version": self.event_version,
            "occurred_at": self.occurred_at.isoformat(),
            "aggregate": {
                "type": self.aggregate_type,
                "id": self.aggregate_id,
            },
            "payload": self.payload,
        }

    @property
    def routing_key(self) -> str:
        """路由键就是事件类型：`order.paid` → 绑定它的队列。

        不额外加一层「主题.动作」的拼接，路由规则直接可读。
        """
        return self.event_type
