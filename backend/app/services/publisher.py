"""AMQP 事件发布器（M1）。

只做一件事：把一条 outbox 行投递到 topic exchange，并且**等到 broker 确认**。

**为什么必须开 publisher confirms**：`channel.publish()` 默认只是把字节写进
TCP 缓冲区就返回。broker 在收到之前崩溃，消息就静默丢了——而 relay 已经把
这行标成 SENT，等于永久丢事件。`publisher_confirms=True` 让 publish 等到
`basic.ack`，这时才能说「投递成功」。

**为什么用 durable exchange + persistent message**：MQ 重启后交换机和消息
都要还在。少了任何一个，重启就是一次静默的数据丢失。

**为什么不做自动重连**：`connect_robust` 负责连接级重连；单条消息的失败
交给 relay 的退避重试（数据库里有状态、可观测），而不是在客户端里藏一个
无限重试循环——那种循环在 broker 长时间不可用时会吃满内存，还说不清进度。
"""

import json
import logging

import aio_pika
from aio_pika import DeliveryMode, ExchangeType, Message
from aio_pika.abc import AbstractChannel, AbstractConnection, AbstractExchange

from app.core.events import Event
from app.models.outbox import Outbox

logger = logging.getLogger(__name__)

EXCHANGE_NAME = "ecommerce.events"


class EventPublisher:
    def __init__(self, url: str, exchange_name: str = EXCHANGE_NAME) -> None:
        self.url = url
        self.exchange_name = exchange_name
        self._connection: AbstractConnection | None = None
        self._channel: AbstractChannel | None = None
        self._exchange: AbstractExchange | None = None

    async def connect(self) -> None:
        self._connection = await aio_pika.connect_robust(self.url)
        self._channel = await self._connection.channel(publisher_confirms=True)
        self._exchange = await self._channel.declare_exchange(
            self.exchange_name,
            ExchangeType.TOPIC,
            durable=True,
        )

    async def publish(self, event: Outbox) -> None:
        if self._exchange is None:
            raise RuntimeError("EventPublisher.connect() must be called first")

        # 用同一个信封定义构造 body：否则「事件长什么样」会有两份实现，
        # 改了一处忘了另一处，消费者就要开始兼容两种形状。
        envelope = Event(
            event_id=event.event_id,
            event_type=event.event_type,
            event_version=event.event_version,
            # 入队时刻即事件发生时：enqueue 与业务写在同一事务里，
            # 业务时间戳（如 paid_at）在 payload 里另存。
            occurred_at=event.created_at,
            aggregate_type=event.aggregate_type,
            aggregate_id=event.aggregate_id,
            payload=event.payload,
            headers=event.headers or {},
        )
        message = Message(
            body=json.dumps(envelope.to_body(), ensure_ascii=False).encode("utf-8"),
            content_type="application/json",
            message_id=envelope.event_id,
            type=envelope.event_type,
            delivery_mode=DeliveryMode.PERSISTENT,
            headers=envelope.headers,
        )
        # 路由键 = 事件类型，消费者按类型绑定队列
        await self._exchange.publish(
            message,
            routing_key=envelope.routing_key,
            mandatory=False,
        )
        logger.info(
            "event published",
            extra={
                "extra_fields": {
                    "event_id": event.event_id,
                    "event_type": event.event_type,
                }
            },
        )

    async def close(self) -> None:
        if self._connection is not None:
            await self._connection.close()
            self._connection = None
            self._channel = None
            self._exchange = None
