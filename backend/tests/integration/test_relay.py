"""Relay 的投递语义（M1）。

四个必须守住的点：成功→SENT、失败→退避重试、超过上限→FAILED、
并发 worker 不重复认领同一行。
"""

import asyncio
import uuid
from datetime import datetime

import pytest_asyncio
from sqlalchemy import select, text

from app.core.events import Event, EventType
from app.models.outbox import Outbox, OutboxStatus
from app.services.outbox import enqueue
from app.tasks.relay import relay_once


class RecordingPublisher:
    def __init__(self) -> None:
        self.event_ids: list[str] = []

    async def publish(self, row: Outbox) -> None:
        self.event_ids.append(row.event_id)

    async def close(self) -> None:  # pragma: no cover - 接口对齐
        pass


class FailingPublisher:
    def __init__(self) -> None:
        self.attempts = 0

    async def publish(self, row: Outbox) -> None:
        self.attempts += 1
        raise ConnectionError("broker unreachable")

    async def close(self) -> None:  # pragma: no cover
        pass


class BlockingPublisher:
    """发布时挂起，用来模拟「认领后还没投递完」。"""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def publish(self, row: Outbox) -> None:
        self.started.set()
        await self.release.wait()

    async def close(self) -> None:  # pragma: no cover
        pass


@pytest_asyncio.fixture(autouse=True)
async def _clean_outbox(factory):
    yield
    async with factory() as session:
        await session.execute(text("DELETE FROM processed_events"))
        await session.execute(text("DELETE FROM outbox"))
        await session.commit()


async def _seed(factory, count: int = 1) -> list[str]:
    ids: list[str] = []
    async with factory() as session:
        for _ in range(count):
            event = Event.create(
                EventType.ORDER_PAID,
                aggregate_type="order",
                aggregate_id=uuid.uuid4().hex,
                payload={"order_no": uuid.uuid4().hex},
                occurred_at=datetime(2026, 12, 8, 10, 0, 0),
            )
            enqueue(session, event)
            ids.append(event.event_id)
        await session.commit()
    return ids


async def _rows(factory) -> dict[str, Outbox]:
    async with factory() as session:
        rows = list((await session.scalars(select(Outbox))).all())
    return {row.event_id: row for row in rows}


async def test_relay_marks_sent(factory) -> None:
    ids = await _seed(factory, count=2)
    publisher = RecordingPublisher()

    stats = await relay_once(factory, publisher)

    assert stats.as_dict() == {"claimed": 2, "sent": 2, "retried": 0, "failed": 0}
    assert sorted(publisher.event_ids) == sorted(ids)
    rows = await _rows(factory)
    assert all(row.status is OutboxStatus.SENT for row in rows.values())
    assert all(row.sent_at is not None for row in rows.values())
    assert all(row.next_attempt_at is None for row in rows.values())


async def test_relay_retries_and_backs_off(factory) -> None:
    await _seed(factory)
    publisher = FailingPublisher()

    stats = await relay_once(factory, publisher, max_retries=3)

    assert stats.as_dict() == {"claimed": 1, "sent": 0, "retried": 1, "failed": 0}
    row = (await _rows(factory)).popitem()[1]
    assert row.status is OutboxStatus.PENDING
    assert row.retry_count == 1
    assert row.last_error is not None and "ConnectionError" in row.last_error

    # 退避期内不会被再次认领
    second = await relay_once(factory, publisher, max_retries=3)
    assert second.claimed == 0
    assert publisher.attempts == 1


async def test_relay_marks_failed_after_max_retries(factory) -> None:
    await _seed(factory)
    publisher = FailingPublisher()

    stats = await relay_once(factory, publisher, max_retries=1)

    assert stats.failed == 1
    row = (await _rows(factory)).popitem()[1]
    assert row.status is OutboxStatus.FAILED
    assert row.next_attempt_at is None


async def test_relay_lease_prevents_double_claim(factory) -> None:
    """两个 worker 同时跑：第二个认领不到正在投递的行。"""
    await _seed(factory)
    publisher = BlockingPublisher()

    first = asyncio.create_task(relay_once(factory, publisher, lease_seconds=30))
    await asyncio.wait_for(publisher.started.wait(), timeout=5)

    second = await relay_once(factory, RecordingPublisher())
    assert second.claimed == 0, "租约生效期间不应重复认领"

    publisher.release.set()
    stats = await asyncio.wait_for(first, timeout=5)
    assert stats.sent == 1


async def test_relay_ignores_sent_events(factory) -> None:
    await _seed(factory)
    publisher = RecordingPublisher()
    await relay_once(factory, publisher)

    again = await relay_once(factory, publisher)
    assert again.claimed == 0
