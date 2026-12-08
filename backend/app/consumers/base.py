"""事件消费者框架（M1）。

三条纪律：

1. **手动 ack**：只有 handler 成功、且幂等记录落库之后才 ack。处理到一半
   崩溃，消息会重投——所以 handler 必须幂等（发码用唯一约束、通知用
   `processed_events` 兜底）。
2. **失败进 DLQ，不在消费者里死循环**：`nack(requeue=False)` 让 broker 按
   队列参数把消息送到死信队列。重试次数、退避节奏由队列策略决定，消费者
   自己不做无限重试——那会堵住 prefetch 名额，把后面的消息也饿死。
3. **按 `(consumer, event_id)` 去重**：同一事件会被多个消费者各处理一次，
   所以主键带 consumer；重复投递直接 ack，不重复产生副作用。
"""

import asyncio
import json
import logging
from typing import Any, Protocol

import aio_pika
from aio_pika import ExchangeType, IncomingMessage
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import settings
from app.core.metrics import observe_consumer_event
from app.models.outbox import ProcessedEvent
from app.services.publisher import EXCHANGE_NAME

logger = logging.getLogger(__name__)


class EventHandler(Protocol):
    async def handle(self, event: dict[str, Any]) -> None: ...


class EventConsumer:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker,
        handler: EventHandler,
        queue_name: str,
        routing_keys: list[str],
        url: str | None = None,
        exchange_name: str = EXCHANGE_NAME,
        prefetch: int = 10,
    ) -> None:
        self.session_factory = session_factory
        self.handler = handler
        self.queue_name = queue_name
        self.routing_keys = routing_keys
        self.url = url or settings.rabbitmq_url
        self.exchange_name = exchange_name
        self.prefetch = prefetch
        self.dead_letter_queue = f"{queue_name}.dlq"

    # ── 消息处理（不依赖 broker，可单测）──────────────────────────────────

    async def handle_message(self, message: IncomingMessage) -> None:
        try:
            body = json.loads(message.body)
        except (ValueError, UnicodeDecodeError):
            logger.error("consumer got malformed event body queue=%s", self.queue_name)
            observe_consumer_event(self.queue_name, "invalid")
            await message.reject(requeue=False)
            return

        event_id = body.get("event_id")
        if not event_id:
            logger.error(
                "consumer got event without event_id queue=%s", self.queue_name
            )
            observe_consumer_event(self.queue_name, "invalid")
            await message.reject(requeue=False)
            return

        if await self._already_processed(event_id):
            observe_consumer_event(self.queue_name, "duplicate")
            await message.ack()
            return

        try:
            await self.handler.handle(body)
        except Exception:  # noqa: BLE001 — 单条失败交给 DLQ，不阻塞后续消息
            logger.exception(
                "consumer handler failed queue=%s event_id=%s",
                self.queue_name,
                event_id,
            )
            observe_consumer_event(self.queue_name, "failed")
            await message.nack(requeue=False)
            return

        await self._mark_processed(event_id)
        observe_consumer_event(self.queue_name, "ok")
        await message.ack()

    async def _already_processed(self, event_id: str) -> bool:
        async with self.session_factory() as session:
            return (
                await session.get(ProcessedEvent, (self.queue_name, event_id))
                is not None
            )

    async def _mark_processed(self, event_id: str) -> None:
        async with self.session_factory() as session:
            session.add(ProcessedEvent(consumer=self.queue_name, event_id=event_id))
            try:
                await session.commit()
            except IntegrityError:
                # 另一个消费者实例先写入了同一行：等价于「已处理」，不影响 ack
                await session.rollback()

    # ── broker 生命周期 ───────────────────────────────────────────────────

    async def run(self) -> None:
        connection = await aio_pika.connect_robust(self.url)
        try:
            channel = await connection.channel()
            await channel.set_qos(prefetch_count=self.prefetch)

            exchange = await channel.declare_exchange(
                self.exchange_name, ExchangeType.TOPIC, durable=True
            )
            # 死信队列：失败消息落在这里等人工/补偿，而不是被丢弃
            await channel.declare_queue(self.dead_letter_queue, durable=True)
            queue = await channel.declare_queue(
                self.queue_name,
                durable=True,
                arguments={
                    "x-dead-letter-exchange": "",
                    "x-dead-letter-routing-key": self.dead_letter_queue,
                },
            )
            for routing_key in self.routing_keys:
                await queue.bind(exchange, routing_key=routing_key)

            await queue.consume(self.handle_message, no_ack=False)
            logger.info(
                "consumer started queue=%s routing_keys=%s",
                self.queue_name,
                self.routing_keys,
            )
            await asyncio.Future()  # 由外部 cancel / 进程信号结束
        finally:
            await connection.close()
