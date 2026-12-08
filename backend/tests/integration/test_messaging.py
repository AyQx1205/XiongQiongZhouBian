"""真实 RabbitMQ 的投递测试（M1）。

只在 broker 可达时运行；不可达就 skip（本机没起 MQ 时，其余测试仍然有意义）。
验证的是「publisher confirms + durable topic exchange + 路由键」这条真实链路，
而不是 mock。
"""

import asyncio
import json
import uuid
from datetime import datetime

import aio_pika
import pytest
from aio_pika import ExchangeType

from app.config import settings
from app.models.outbox import Outbox, OutboxStatus
from app.services.publisher import EXCHANGE_NAME, EventPublisher


async def _broker_available() -> bool:
    try:
        connection = await aio_pika.connect_robust(settings.rabbitmq_url, timeout=3)
    except Exception:  # noqa: BLE001 — 连不上就 skip
        return False
    await connection.close()
    return True


def _row() -> Outbox:
    return Outbox(
        event_id=str(uuid.uuid4()),
        event_type="order.paid",
        event_version=1,
        aggregate_type="order",
        aggregate_id="20261208100000abcdef",
        payload={"order_no": "20261208100000abcdef", "amount_total": "99.00"},
        headers={"trace_id": "test-trace"},
        status=OutboxStatus.PENDING,
        created_at=datetime(2026, 12, 8, 10, 0, 0),
    )


async def test_publisher_delivers_to_bound_queue() -> None:
    if not await _broker_available():
        pytest.skip("RabbitMQ 不可用")

    queue_name = f"test.relay.{uuid.uuid4().hex}"
    connection = await aio_pika.connect_robust(settings.rabbitmq_url)
    channel = None
    try:
        channel = await connection.channel()
        exchange = await channel.declare_exchange(
            EXCHANGE_NAME, ExchangeType.TOPIC, durable=True
        )
        queue = await channel.declare_queue(queue_name, auto_delete=True)
        await queue.bind(exchange, routing_key="order.paid")

        publisher = EventPublisher(settings.rabbitmq_url)
        await publisher.connect()
        row = _row()
        try:
            await publisher.publish(row)
            message = await queue.get(no_ack=False, fail=False, timeout=5)
        finally:
            await publisher.close()

        assert message is not None, "消息没有到达绑定的队列"
        body = json.loads(message.body)
        assert body["event_id"] == row.event_id
        assert body["type"] == "order.paid"
        assert body["version"] == 1
        assert body["aggregate"] == {
            "type": "order",
            "id": "20261208100000abcdef",
        }
        assert body["payload"]["amount_total"] == "99.00"
        # 事件 id 同时写进 AMQP message_id，便于在管理台按 id 检索
        assert message.message_id == row.event_id
        await message.ack()
    finally:
        if channel is not None:
            try:
                await channel.queue_delete(queue_name)
            except Exception:  # noqa: BLE001 — 清理失败不影响结论
                pass
        await connection.close()


async def test_publisher_routing_is_exact() -> None:
    """未绑定的事件类型不会进这个队列（topic 精确匹配）。"""
    if not await _broker_available():
        pytest.skip("RabbitMQ 不可用")

    queue_name = f"test.relay.{uuid.uuid4().hex}"
    connection = await aio_pika.connect_robust(settings.rabbitmq_url)
    channel = None
    try:
        channel = await connection.channel()
        exchange = await channel.declare_exchange(
            EXCHANGE_NAME, ExchangeType.TOPIC, durable=True
        )
        queue = await channel.declare_queue(queue_name, auto_delete=True)
        await queue.bind(exchange, routing_key="order.cancelled")

        publisher = EventPublisher(settings.rabbitmq_url)
        await publisher.connect()
        try:
            await publisher.publish(_row())  # order.paid
            message = await queue.get(no_ack=False, fail=False, timeout=2)
        finally:
            await publisher.close()

        assert message is None, "order.paid 不应该被投进 order.cancelled 的队列"
    finally:
        if channel is not None:
            try:
                await channel.queue_delete(queue_name)
            except Exception:  # noqa: BLE001
                pass
        await connection.close()


async def test_connect_fails_fast_on_unreachable_broker() -> None:
    """连不上时立刻失败，让 relay 的退避逻辑接管，而不是挂在默认超时上。"""
    publisher = EventPublisher("amqp://guest:guest@127.0.0.1:1/")
    with pytest.raises(Exception):
        await asyncio.wait_for(publisher.connect(), timeout=5)
