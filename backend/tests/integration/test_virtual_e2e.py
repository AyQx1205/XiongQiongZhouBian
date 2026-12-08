"""端到端：支付虚拟商品 → outbox → relay → 消费者发码（M3 验收）。

这条用例把 M1 的事件链路和 M3 的发码逻辑接在一起跑真实 RabbitMQ：
付完款之后，用户手里真的多了两个可核销的码。
"""

import uuid

import aio_pika
import pytest
from aio_pika import ExchangeType
from sqlalchemy import select

from app.config import settings
from app.consumers.base import EventConsumer
from app.consumers.order_paid import IssueVirtualCodesHandler
from app.models.virtual import CodeStatus, VirtualCode, VirtualDelivery
from app.services.publisher import EXCHANGE_NAME, EventPublisher
from app.services.virtual import import_codes
from app.tasks.relay import relay_once
from tests.integration.helpers import create_order, pay


async def _broker_available() -> bool:
    try:
        connection = await aio_pika.connect_robust(settings.rabbitmq_url, timeout=3)
    except Exception:  # noqa: BLE001
        return False
    await connection.close()
    return True


async def test_paid_virtual_order_issues_codes_end_to_end(
    api, catalog, buyers, factory
) -> None:
    if not await _broker_available():
        pytest.skip("RabbitMQ 不可用")

    sku_id, _ = catalog
    user_id, token = buyers[0]
    pool = [f"E2E-{uuid.uuid4().hex[:8]}-{index}" for index in range(5)]
    async with factory() as session:
        await import_codes(session, sku_id=sku_id, codes=pool, name="端到端")
        await session.commit()

    queue_name = f"test.virtual.{uuid.uuid4().hex}"
    connection = await aio_pika.connect_robust(settings.rabbitmq_url)
    channel = await connection.channel()
    exchange = await channel.declare_exchange(
        EXCHANGE_NAME, ExchangeType.TOPIC, durable=True
    )
    queue = await channel.declare_queue(queue_name, auto_delete=True)
    await queue.bind(exchange, routing_key="order.paid")

    try:
        order_no = await create_order(api, sku_id, token, 2)
        assert (await pay(api, order_no, token)).status_code == 200

        publisher = EventPublisher(settings.rabbitmq_url)
        await publisher.connect()
        try:
            stats = await relay_once(factory, publisher)
        finally:
            await publisher.close()
        assert stats.sent == 1

        message = await queue.get(no_ack=False, fail=False, timeout=5)
        assert message is not None, "order.paid 没有到达队列"

        consumer = EventConsumer(
            session_factory=factory,
            handler=IssueVirtualCodesHandler(factory),
            queue_name="q.test.virtual.issue",
            routing_keys=["order.paid"],
        )
        await consumer.handle_message(message)

        async with factory() as session:
            rows = list(
                (
                    await session.scalars(
                        select(VirtualCode).where(VirtualCode.sku_id == sku_id)
                    )
                ).all()
            )
            delivery = await session.get(VirtualDelivery, (order_no, sku_id))

        issued = [row for row in rows if row.status is CodeStatus.ISSUED]
        assert len(issued) == 2
        assert {row.order_no for row in issued} == {order_no}
        assert {row.user_id for row in issued} == {user_id}
        assert delivery is not None and delivery.qty == 2
        # 池子里剩下的 3 个仍是 UNUSED
        assert len([row for row in rows if row.status is CodeStatus.UNUSED]) == 3
    finally:
        try:
            await channel.queue_delete(queue_name)
        except Exception:  # noqa: BLE001
            pass
        await connection.close()
