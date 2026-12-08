"""`order.paid` 消费者（M1 演示版）。

M1 只把它记进日志，用来验证「支付 → outbox → relay → 消费」整条链路；
M3 会把它替换成「发虚拟道具」，队列名与路由键保持不变——消费者替换不影响
生产者，这正是事件驱动的好处。

手动运行（需要 RabbitMQ）：

    python -m app.consumers.order_paid
"""

import asyncio
import logging
from typing import Any

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.consumers.base import EventConsumer

logger = logging.getLogger(__name__)

QUEUE_NAME = "q.order.paid"
ROUTING_KEYS = ["order.paid"]


class OrderPaidLogger:
    """把事件内容打到结构化日志里，方便本地/CI 观察链路。"""

    async def handle(self, event: dict[str, Any]) -> None:
        payload = event.get("payload", {})
        logger.info(
            "order.paid consumed",
            extra={
                "extra_fields": {
                    "event_id": event.get("event_id"),
                    "order_no": payload.get("order_no"),
                    "amount_total": payload.get("amount_total"),
                }
            },
        )


async def main() -> None:
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    consumer = EventConsumer(
        session_factory=factory,
        handler=OrderPaidLogger(),
        queue_name=QUEUE_NAME,
        routing_keys=ROUTING_KEYS,
    )
    try:
        await consumer.run()
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
