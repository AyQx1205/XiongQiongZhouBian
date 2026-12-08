"""Outbox relay：把 PENDING 行投递到 RabbitMQ（M1）。

**认领用租约，而不是状态位**：`SELECT ... FOR UPDATE SKIP LOCKED` 之后立刻
把 `next_attempt_at` 推到 `NOW + 60s` 并提交，锁只持有毫秒级。worker 崩溃
时租约到期，下一轮自动接手——不需要 `PUBLISHING` 状态，也不会出现「卡在
中间态永远没人扫」的行。

**失败退避**：`retry_count` 递增，`next_attempt_at` 按 2/4/8…秒推后，
超过上限置 `FAILED` 并打指标。**不在这里无限重试**：一条永远发不出去的
消息应该停在 FAILED 等人工看，而不是把 worker 的扫描时间全部吃掉。

**投递与标记分成两个事务**：先提交租约、再 publish、再标记结果。如果
publish 成功但标记失败，消息会重复投递——这是可接受的，消费端用
`processed_events` 去重；反过来（标记成功但 publish 失败）才会丢消息，
而 publisher confirms 已经把这个窗口关掉了。
"""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.core.metrics import observe_outbox_published
from app.models.outbox import Outbox, OutboxStatus
from app.services.publisher import EventPublisher
from app.tasks.celery_app import celery_app

logger = logging.getLogger(__name__)

BATCH_LIMIT = 100
LEASE_SECONDS = 60
MAX_RETRIES = 5


@dataclass
class RelayStats:
    claimed: int = 0
    sent: int = 0
    retried: int = 0
    failed: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "claimed": self.claimed,
            "sent": self.sent,
            "retried": self.retried,
            "failed": self.failed,
        }


@asynccontextmanager
async def relay_scope() -> AsyncIterator[tuple[async_sessionmaker, EventPublisher]]:
    """relay 自己的 engine / 连接。

    与 `close_expired.task_scope` 同理：Celery 每个任务一个事件循环，
    全局 engine 的连接池跨 loop 复用会报出极具误导性的驱动错误。
    """
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    publisher = EventPublisher(settings.rabbitmq_url)
    try:
        await publisher.connect()
        yield factory, publisher
    finally:
        await publisher.close()
        await engine.dispose()


async def _claim(
    factory: async_sessionmaker,
    *,
    limit: int,
    lease_seconds: int,
) -> list[Outbox]:
    async with factory() as session:
        rows = list(
            (
                await session.scalars(
                    select(Outbox)
                    .where(
                        Outbox.status == OutboxStatus.PENDING,
                        or_(
                            Outbox.next_attempt_at.is_(None),
                            Outbox.next_attempt_at <= func.now(3),
                        ),
                    )
                    .order_by(Outbox.id)
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
            ).all()
        )
        # 租约：推迟下一次可认领时间，提交后其他 worker 看不到这些行
        lease = text(f"INTERVAL {int(lease_seconds)} SECOND")
        for row in rows:
            row.next_attempt_at = func.now(3) + lease
        await session.commit()
    return rows


async def _mark_sent(factory: async_sessionmaker, event_id: str) -> None:
    async with factory() as session:
        row = await session.scalar(
            select(Outbox).where(Outbox.event_id == event_id).with_for_update()
        )
        if row is None:  # pragma: no cover — 行不可能在租约期内被删
            await session.rollback()
            return
        row.status = OutboxStatus.SENT
        row.sent_at = func.now(3)
        row.next_attempt_at = None
        row.last_error = None
        await session.commit()


async def _mark_failure(
    factory: async_sessionmaker,
    event_id: str,
    exc: Exception,
    *,
    max_retries: int,
) -> str:
    """返回 `retry` 或 `failed`。"""
    async with factory() as session:
        row = await session.scalar(
            select(Outbox).where(Outbox.event_id == event_id).with_for_update()
        )
        if row is None:  # pragma: no cover
            await session.rollback()
            return "failed"

        row.retry_count += 1
        row.last_error = f"{type(exc).__name__}: {exc}"[:1000]
        if row.retry_count >= max_retries:
            row.status = OutboxStatus.FAILED
            row.next_attempt_at = None
            verdict = "failed"
        else:
            delay = min(2**row.retry_count, 300)
            row.next_attempt_at = func.now(3) + text(f"INTERVAL {delay} SECOND")
            verdict = "retry"
        await session.commit()
    return verdict


async def relay_once(
    factory: async_sessionmaker,
    publisher: EventPublisher,
    *,
    limit: int = BATCH_LIMIT,
    lease_seconds: int = LEASE_SECONDS,
    max_retries: int = MAX_RETRIES,
) -> RelayStats:
    stats = RelayStats()
    rows = await _claim(factory, limit=limit, lease_seconds=lease_seconds)
    stats.claimed = len(rows)

    for row in rows:
        event_id = row.event_id
        try:
            await publisher.publish(row)
        except Exception as exc:  # noqa: BLE001 — 单条失败不能中断整批
            verdict = await _mark_failure(
                factory, event_id, exc, max_retries=max_retries
            )
            if verdict == "failed":
                stats.failed += 1
                observe_outbox_published("failed")
                logger.error("outbox event failed permanently event_id=%s", event_id)
            else:
                stats.retried += 1
                observe_outbox_published("retry")
                logger.warning(
                    "outbox publish failed, will retry event_id=%s err=%s",
                    event_id,
                    type(exc).__name__,
                )
        else:
            await _mark_sent(factory, event_id)
            stats.sent += 1
            observe_outbox_published("sent")
    return stats


async def relay_outbox(limit: int = BATCH_LIMIT) -> dict[str, int]:
    async with relay_scope() as (factory, publisher):
        stats = await relay_once(factory, publisher, limit=limit)
    if stats.claimed:
        logger.info("outbox relay %s", json.dumps(stats.as_dict()))
    return stats.as_dict()


@celery_app.task(name="app.tasks.relay.relay_outbox_task")
def relay_outbox_task(limit: int = BATCH_LIMIT) -> dict[str, int]:
    return asyncio.run(relay_outbox(limit))
