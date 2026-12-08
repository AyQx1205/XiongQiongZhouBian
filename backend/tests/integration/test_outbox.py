"""Outbox 写入的事务性（M1）。

核心断言只有一条：**事件行和业务数据同生共死**。回滚时事件不存在，
提交时事件是 PENDING——中间没有「事件已发但订单没落库」的第三种状态。
"""

from datetime import datetime

import pytest_asyncio
from sqlalchemy import func, select, text

from app.core.events import Event, EventType
from app.models.outbox import Outbox, OutboxStatus
from app.services.outbox import enqueue


@pytest_asyncio.fixture(autouse=True)
async def _clean_outbox(factory):
    """outbox 行不属于 catalog 的清理范围，单独收尾。"""
    yield
    async with factory() as session:
        await session.execute(text("DELETE FROM processed_events"))
        await session.execute(text("DELETE FROM outbox"))
        await session.commit()


def _event() -> Event:
    return Event.create(
        EventType.ORDER_PAID,
        aggregate_type="order",
        aggregate_id="20261208100000abcdef",
        payload={"order_no": "20261208100000abcdef", "amount_total": "99.00"},
        occurred_at=datetime(2026, 12, 8, 10, 0, 0),
    )


async def test_enqueue_rolls_back_with_business_transaction(factory) -> None:
    event = _event()

    async with factory() as session:
        enqueue(session, event)
        await session.rollback()

    async with factory() as session:
        count = await session.scalar(select(func.count()).select_from(Outbox))
    assert count == 0


async def test_enqueue_persists_pending_event(factory) -> None:
    event = _event()

    async with factory() as session:
        enqueue(session, event)
        await session.commit()

    async with factory() as session:
        row = await session.scalar(select(Outbox))

    assert row is not None
    assert row.event_id == event.event_id
    assert row.event_type == "order.paid"
    assert row.status is OutboxStatus.PENDING
    assert row.retry_count == 0
    # NULL 表示立刻可投递，relay 的扫描条件依赖它
    assert row.next_attempt_at is None
    assert row.payload["amount_total"] == "99.00"


async def test_duplicate_event_id_is_rejected_by_unique_key(factory) -> None:
    """relay 重投不会改 event_id；同一 id 不能入队两次。"""
    event = _event()

    async with factory() as session:
        enqueue(session, event)
        await session.commit()

    async with factory() as session:
        enqueue(session, event)
        try:
            await session.commit()
        except Exception as exc:  # noqa: BLE001 — 断言的是唯一键行为
            await session.rollback()
            assert "1062" in str(exc) or "Duplicate" in str(exc)
        else:  # pragma: no cover
            raise AssertionError("重复 event_id 没有被唯一键拦住")
