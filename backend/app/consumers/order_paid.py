"""`order.paid` 消费者：给订单里的虚拟 SKU 发码（M3）。

队列名与路由键在 M1 就定下了，消费者实现从「只记日志」换成「发码」——
生产者不需要改，这正是事件驱动的好处。

手动运行（需要 RabbitMQ）：

    python -m app.consumers.order_paid
"""

import asyncio
import logging
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.consumers.base import EventConsumer
from app.services.virtual import issue_for_order

logger = logging.getLogger(__name__)

QUEUE_NAME = "q.order.paid"
ROUTING_KEYS = ["order.paid"]


class IssueVirtualCodesHandler:
    """按订单明细发码；非虚拟 SKU 直接跳过。

    每个事件一个事务：发码、写发放记录一起提交。失败则整个事务回滚，
    消息 nack 进 DLQ——不会留下「发了一半」的订单。
    """

    def __init__(self, session_factory: async_sessionmaker) -> None:
        self.session_factory = session_factory

    async def handle(self, event: dict[str, Any]) -> None:
        payload = event["payload"]
        order_no = payload["order_no"]
        user_id = uuid.UUID(payload["user_id"])
        items = [
            (uuid.UUID(item["sku_id"]), int(item["qty"]))
            for item in payload.get("items", [])
        ]

        async with self.session_factory() as session:
            issued = await issue_for_order(
                session,
                order_no=order_no,
                user_id=user_id,
                items=items,
            )
            await session.commit()

        logger.info(
            "order.paid consumed",
            extra={
                "extra_fields": {
                    "event_id": event.get("event_id"),
                    "order_no": order_no,
                    "virtual_skus": [str(sku_id) for sku_id, _ in issued],
                }
            },
        )


async def main() -> None:
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    consumer = EventConsumer(
        session_factory=factory,
        handler=IssueVirtualCodesHandler(factory),
        queue_name=QUEUE_NAME,
        routing_keys=ROUTING_KEYS,
    )
    try:
        await consumer.run()
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
