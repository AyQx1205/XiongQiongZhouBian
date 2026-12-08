"""Outbox 写入（M1）。

`enqueue()` 只做一件事：把事件行 `add` 到**调用方的事务**里。它不 commit、
不 flush、不碰网络——所以事件与业务数据天然同生共死：

- 业务事务回滚 → 事件行一起消失，不会发出「订单没建成却通知已支付」；
- 业务事务提交 → 事件行落库，relay 迟早会把它投出去。

这就是「事务性 outbox」的全部秘密：不是让 MQ 参与事务，而是让**数据库**
同时保存业务状态和待发消息。
"""

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.events import Event
from app.core.metrics import observe_outbox_enqueued
from app.models.outbox import Outbox, OutboxStatus

logger = logging.getLogger(__name__)


def enqueue(session: AsyncSession, event: Event) -> Outbox:
    """登记一条待投递事件（随当前事务提交）。

    调用方必须在事务内调用，并且**不要**在调用后单独 commit 事件行——
    那会把它从业务事务里摘出来，失去「要么都对、要么都不发生」的语义。
    """
    row = Outbox(
        event_id=event.event_id,
        event_type=event.event_type,
        event_version=event.event_version,
        aggregate_type=event.aggregate_type,
        aggregate_id=event.aggregate_id,
        payload=event.payload,
        headers=event.headers,
        status=OutboxStatus.PENDING,
    )
    session.add(row)
    observe_outbox_enqueued(event.event_type)
    logger.info(
        "outbox event enqueued",
        extra={
            "extra_fields": {
                "event_id": event.event_id,
                "event_type": event.event_type,
                "aggregate_id": event.aggregate_id,
            }
        },
    )
    return row
