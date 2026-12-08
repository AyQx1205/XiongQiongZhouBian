"""消费者框架的行为（M1）。

不依赖 broker：直接构造「消息」对象调用 `handle_message()`，验证 ack/nack、
幂等去重、坏消息拒绝这三条分支。
"""

import json
import uuid

import pytest_asyncio
from sqlalchemy import func, select, text

from app.consumers.base import EventConsumer
from app.models.outbox import ProcessedEvent


class FakeMessage:
    def __init__(self, body: bytes) -> None:
        self.body = body
        self.acked = False
        self.nacked = False
        self.rejected = False

    async def ack(self) -> None:
        self.acked = True

    async def nack(self, requeue: bool = True) -> None:
        self.nacked = True

    async def reject(self, requeue: bool = True) -> None:
        self.rejected = True


class RecordingHandler:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def handle(self, event: dict) -> None:
        self.events.append(event)


class FailingHandler:
    async def handle(self, event: dict) -> None:
        raise RuntimeError("handler boom")


def _body(event_id: str | None = None) -> bytes:
    payload = {
        "event_id": event_id or str(uuid.uuid4()),
        "type": "order.paid",
        "version": 1,
        "occurred_at": "2026-12-08T10:00:00",
        "aggregate": {"type": "order", "id": "A1"},
        "payload": {"order_no": "A1", "amount_total": "99.00"},
    }
    return json.dumps(payload).encode()


def _consumer(factory, handler, queue: str) -> EventConsumer:
    return EventConsumer(
        session_factory=factory,
        handler=handler,
        queue_name=queue,
        routing_keys=["order.paid"],
    )


@pytest_asyncio.fixture(autouse=True)
async def _clean(factory):
    yield
    async with factory() as session:
        await session.execute(text("DELETE FROM processed_events"))
        await session.commit()


async def _processed_count(factory, queue: str) -> int:
    async with factory() as session:
        return int(
            await session.scalar(
                select(func.count())
                .select_from(ProcessedEvent)
                .where(ProcessedEvent.consumer == queue)
            )
        )


async def test_consumer_acks_and_records_processed(factory) -> None:
    handler = RecordingHandler()
    consumer = _consumer(factory, handler, "q.test.ok")
    message = FakeMessage(_body())

    await consumer.handle_message(message)

    assert message.acked is True
    assert message.nacked is False
    assert len(handler.events) == 1
    assert handler.events[0]["payload"]["order_no"] == "A1"
    assert await _processed_count(factory, "q.test.ok") == 1


async def test_consumer_deduplicates_by_event_id(factory) -> None:
    handler = RecordingHandler()
    consumer = _consumer(factory, handler, "q.test.dup")
    event_id = str(uuid.uuid4())

    first = FakeMessage(_body(event_id))
    second = FakeMessage(_body(event_id))
    await consumer.handle_message(first)
    await consumer.handle_message(second)

    assert first.acked and second.acked
    assert len(handler.events) == 1, "同一 event_id 只应处理一次"
    assert await _processed_count(factory, "q.test.dup") == 1


async def test_consumer_nacks_when_handler_fails(factory) -> None:
    consumer = _consumer(factory, FailingHandler(), "q.test.fail")
    message = FakeMessage(_body())

    await consumer.handle_message(message)

    assert message.nacked is True
    assert message.acked is False
    # 失败不留幂等记录：重投后还要再试一次
    assert await _processed_count(factory, "q.test.fail") == 0


async def test_consumer_rejects_malformed_body(factory) -> None:
    consumer = _consumer(factory, RecordingHandler(), "q.test.bad")
    message = FakeMessage(b"not-json")

    await consumer.handle_message(message)

    assert message.rejected is True
    assert message.acked is False


async def test_consumer_rejects_event_without_id(factory) -> None:
    consumer = _consumer(factory, RecordingHandler(), "q.test.noid")
    message = FakeMessage(json.dumps({"type": "order.paid"}).encode())

    await consumer.handle_message(message)

    assert message.rejected is True
