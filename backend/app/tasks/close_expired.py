"""超时关单与支付超时（§8）。

两个任务共用一条纪律：**扫描只是一次「提名」，真正的判断交给条件更新**。

扫描用的是普通读（REPEATABLE READ 快照），从扫到候选到真正处理之间，
订单可能已经支付、已经取消。所以每一步都必须用 `WHERE state='RESERVED'`
（或 `'PAYING'`）再确认一次，`affected=0` 就安静跳过——这不是异常，
是高并发下的正常竞态。

**每单一个事务**：一批里一条失败不能影响其他条。批量提交会把「一条
库存对不上」变成「整批回滚」，然后下一轮又扫到同一批、又失败一次，
整批订单永远关不掉。
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass

import redis.asyncio as aioredis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.database import run_after_commit
from app.models.order import Order, OrderState
from app.services.order import OrderService, release_order
from app.services.payment import PaymentGateway, PaymentService, PaymentStatus
from app.services.projection import StockProjection
from app.tasks.celery_app import celery_app

logger = logging.getLogger(__name__)

# 一轮最多处理多少单。太小会让积压追不上（10s 一轮 × 200 = 20 单/秒），
# 太大会让单轮耗时拉长、beat 触发时上一轮还没跑完。按「每秒几十单的
# 超时速率」估，200 是够用的起点，压测后再调。
BATCH_LIMIT = 200


@dataclass
class TaskContext:
    factory: async_sessionmaker
    projection: StockProjection
    redis: aioredis.Redis


@asynccontextmanager
async def task_scope() -> AsyncIterator[TaskContext]:
    """任务自己的 engine 与 Redis 连接。

    **不复用 `app.database.engine`**：Celery 每个任务 `asyncio.run()` 起一个
    新事件循环，而全局 engine 的连接池绑定在「第一次用它的事件循环」上。
    跨 loop 复用 asyncmy 连接时，驱动会在已经关闭的 proactor transport 上
    写数据，报的是一句极具误导性的
    `AttributeError: 'NoneType' object has no attribute 'send'`——它看起来
    像网络问题，实际是连接属于上一个事件循环。而且只在**第二个**任务开始
    出现，第一轮永远测不出来。

    `NullPool` 每次新建连接、用完 dispose。定时任务是 10 秒一次的低频操作，
    多几次握手换「绝不串 loop」是划算的。
    """
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    redis = aioredis.from_url(settings.redis_url, decode_responses=True)
    try:
        yield TaskContext(factory, StockProjection(redis, factory), redis)
    finally:
        # Redis 连不上时 aclose 也会抛，但它不该掩盖任务本身的异常
        with suppress(Exception):
            await redis.aclose()
        await engine.dispose()


async def _claim(
    factory: async_sessionmaker,
    *,
    state: OrderState,
    deadline_column,
    limit: int,
) -> list[str]:
    """认领一批到期待处理的订单号。

    `FOR UPDATE SKIP LOCKED` 让多个 worker 各拿不同的单，减少重复劳动；
    认领完立刻提交释放锁。**锁不是正确性的来源**——后面 `release_order`
    的条件更新才是，所以这里拿多了、拿重了都不会出错，只是白跑一趟。
    """
    async with factory() as session:
        rows = await session.scalars(
            select(Order.order_no)
            .where(Order.state == state, deadline_column < func.now(3))
            .order_by(deadline_column)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        claimed = list(rows.all())
        # 纯 SELECT 事务，commit 只为放锁
        await session.commit()
    return claimed


async def close_expired(
    limit: int = BATCH_LIMIT,
    *,
    factory: async_sessionmaker | None = None,
    projection: StockProjection | None = None,
) -> list[str]:
    """把 `RESERVED` 且已过期的订单关掉，返回本次关闭的单号。

    `factory` / `projection` 可注入：测试直接调这个函数，不必经过 Celery
    也不必新建 engine。生产路径不传，走 `task_scope()`。
    """
    if factory is not None:
        return await _close_expired(factory, limit, projection)

    async with task_scope() as ctx:
        return await _close_expired(ctx.factory, limit, ctx.projection)


async def _close_expired(
    factory: async_sessionmaker,
    limit: int,
    projection: StockProjection | None,
) -> list[str]:
    claimed = await _claim(
        factory, state=OrderState.RESERVED, deadline_column=Order.expire_at, limit=limit
    )

    closed: list[str] = []
    for order_no in claimed:
        async with factory() as session:
            order = await session.get(Order, order_no)
            if order is None:
                await session.rollback()
                continue
            try:
                if await release_order(
                    session,
                    order,
                    to_state=OrderState.CANCELLED,
                    projection=projection,
                ):
                    await session.commit()
                    # 归还库存让 `available` 变大，投影必须跟着加，
                    # 否则 `Redis < MySQL.available` 直接破坏不变式 ④
                    await run_after_commit(session)
                    closed.append(order_no)
                else:
                    # 认领到处理之间被支付 / 被取消 —— 正常竞态
                    await session.rollback()
            except Exception:  # noqa: BLE001 — 一单失败不能拖垮一批
                await session.rollback()
                logger.exception("close_expired failed order_no=%s", order_no)
    return closed


async def pay_timeout(
    limit: int = BATCH_LIMIT,
    *,
    factory: async_sessionmaker | None = None,
    gateway: PaymentGateway | None = None,
) -> dict[str, int]:
    """`PAYING` 且过了 `pay_deadline` 的订单：查网关决定去向（§4.5）。

    两条路，**都不碰库存**（库存已经是「占用」状态）：

    - 网关成功 → **重试结算事务**。走到这一步说明上一次结算失败了，订单
      停在 `PAYING`；不推它过去就永远卡住（`close_expired` 只看
      `RESERVED`，两边都扫不到）。
    - 网关**明确失败** → `PAYING → RESERVED`，用户可以取消或重新支付。

    网关**无终态（`PENDING`）或连不上**时保持 `PAYING` 不动：这时既不知道
    钱扣没扣，退回 `RESERVED` 会让一笔已扣款的订单放出库存，之后扣款成功
    时订单已不可结算——正是「钱已扣、单已关」。宁可多等一轮。
    """
    if factory is None:
        async with task_scope() as ctx:
            return await _pay_timeout(ctx.factory, limit, gateway or PaymentGateway())
    return await _pay_timeout(factory, limit, gateway or PaymentGateway())


async def _pay_timeout(
    factory: async_sessionmaker,
    limit: int,
    gateway: PaymentGateway,
) -> dict[str, int]:
    claimed = await _claim(
        factory,
        state=OrderState.PAYING,
        deadline_column=Order.pay_deadline,
        limit=limit,
    )

    result = {
        "claimed": len(claimed),
        "settled": 0,
        "reverted": 0,
        "failed": 0,
        "pending": 0,
    }
    for order_no in claimed:
        async with factory() as session:
            order = await session.get(Order, order_no)
            if order is None or order.state is not OrderState.PAYING:
                await session.rollback()
                continue

            try:
                status = await gateway.query(PaymentGateway.payment_id_for(order_no))
            except Exception:  # noqa: BLE001 — 网关不可达不是「支付失败」
                await session.rollback()
                logger.exception(
                    "pay_timeout: gateway query failed order_no=%s", order_no
                )
                result["failed"] += 1
                continue

            if status is PaymentStatus.SUCCESS:
                try:
                    await PaymentService(session, gateway).settle(order_no)
                    await session.commit()
                    result["settled"] += 1
                except Exception:  # noqa: BLE001 — 留给下一轮重试
                    await session.rollback()
                    logger.exception("pay_timeout: settle failed order_no=%s", order_no)
                    result["failed"] += 1
            elif status is PaymentStatus.FAILED:
                # 只有网关**明确说没付成**才退回。`PENDING` 走下面的分支：
                # 用户可能正在付款，退回 RESERVED 会释放库存，等他扣款成功
                # 时订单已经不可结算——这是本项目明令禁止的终态。
                if await OrderService(session).transition(
                    order_no,
                    OrderState.PAYING,
                    OrderState.RESERVED,
                    # 清掉死线：留着旧值会让下一轮 `_claim` 立刻又扫到它，
                    # 排查时也会误以为「这笔还在支付中」。
                    pay_deadline=None,
                ):
                    await session.commit()
                    result["reverted"] += 1
                else:
                    await session.rollback()
            else:
                # PENDING / 未知状态：保持 PAYING，下一轮继续查网关。
                # 死线保留：它是排查「卡了多久」的唯一线索。
                await session.rollback()
                result["pending"] += 1

    return result


# ── Celery 入口 ────────────────────────────────────────────────────────────
# task 是同步函数，内部用 `asyncio.run()` 起一个独立事件循环。
# 配合 `task_scope()` 的 NullPool，一个任务一个 loop 一套连接，不串。


@celery_app.task(name="app.tasks.close_expired.close_expired_task")
def close_expired_task(limit: int = BATCH_LIMIT) -> dict[str, int]:
    closed = asyncio.run(close_expired(limit))
    logger.info("close_expired closed=%d", len(closed))
    return {"closed": len(closed)}


@celery_app.task(name="app.tasks.close_expired.pay_timeout_task")
def pay_timeout_task(limit: int = BATCH_LIMIT) -> dict[str, int]:
    result = asyncio.run(pay_timeout(limit))
    logger.info("pay_timeout %s", result)
    return result
