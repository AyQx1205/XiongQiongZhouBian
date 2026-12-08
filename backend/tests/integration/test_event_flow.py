"""端到端：支付 → outbox → relay → RabbitMQ → 消费者（M1 验收）。

只在 broker 可达时运行。这条用例覆盖的是**真实链路**，不是 mock：
它证明「订单提交了、事件就一定会出现在队列里，并且消费端能幂等处理」。
"""

import uuid

import aio_pika
import pytest
from aio_pika import ExchangeType
from sqlalchemy import func, select

from app.config import settings
from app.consumers.base import EventConsumer
from app.models.outbox import Outbox, OutboxStatus, ProcessedEvent
from app.services.publisher import EXCHANGE_NAME, EventPublisher
from app.tasks.relay import relay_once
from tests.integration.helpers import create_order, pay


class RecordingHandler:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def handle(self, event: dict) -> None:
        self.events.append(event)


async def _broker_available() -> bool:
    try:
        connection = await aio_pika.connect_robust(settings.rabbitmq_url, timeout=3)
    except Exception:  # noqa: BLE001
        return False
    await connection.close()
    return True


async def test_paid_order_reaches_consumer_end_to_end(
    api, catalog, buyers, factory
) -> None:
    if not await _broker_available():
        pytest.skip("RabbitMQ 不可用")

    sku_id, _ = catalog
    _, token = buyers[0]

    # 先建队列并绑定：exchange 不会为无人订阅的类型留消息
    queue_name = f"test.e2e.{uuid.uuid4().hex}"
    connection = await aio_pika.connect_robust(settings.rabbitmq_url)
    channel = await connection.channel()
    exchange = await channel.declare_exchange(
        EXCHANGE_NAME, ExchangeType.TOPIC, durable=True
    )
    queue = await channel.declare_queue(queue_name, auto_delete=True)
    await queue.bind(exchange, routing_key="order.paid")

    try:
        order_no = await create_order(api, sku_id, token, 1)
        assert (await pay(api, order_no, token)).status_code == 200

        publisher = EventPublisher(settings.rabbitmq_url)
        await publisher.connect()
        try:
            stats = await relay_once(factory, publisher)
        finally:
            await publisher.close()

        assert stats.sent == 1
        message = await queue.get(no_ack=False, fail=False, timeout=5)
        assert message is not None, "事件没有到达队列"

        handler = RecordingHandler()
        consumer = EventConsumer(
            session_factory=factory,
            handler=handler,
            queue_name="q.e2e.order.paid",
            routing_keys=["order.paid"],
        )
        await consumer.handle_message(message)
        assert len(handler.events) == 1
        assert handler.events[0]["payload"]["order_no"] == order_no

        async with factory() as session:
            processed = await session.scalar(
                select(func.count())
                .select_from(ProcessedEvent)
                .where(ProcessedEvent.consumer == "q.e2e.order.paid")
            )
            row = await session.scalar(
                select(Outbox).where(Outbox.aggregate_id == order_no)
            )

        assert processed == 1
        assert row is not None and row.status is OutboxStatus.SENT
    finally:
        try:
            await channel.queue_delete(queue_name)
        except Exception:  # noqa: BLE001
            pass
        await connection.close()
