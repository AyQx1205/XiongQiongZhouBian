"""数据库连接与会话。

T01 只提供 engine / SessionLocal / Base 三件基础设施；
T02 搬迁 user 模块时，models 直接继承这里的 Base。

T10 增加「提交后回调」：Redis 投影**必须**在 `COMMIT` 之后写（§4.4.2），
而事务边界由 `session_scope` 统一收口，路由层拿不到「提交完成」这个时刻。
所以由 service 把回调登记在 `session.info` 上，`session_scope` 在 commit
成功后依序执行。
"""

import logging
from collections.abc import AsyncIterator, Awaitable, Callable

from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.config import settings

logger = logging.getLogger(__name__)

# `session.info` 里的键名。用常量而不是散落的字符串字面量，
# 拼错时会静默不执行，这类 bug 在压测里表现为「投影一直不动」。
AFTER_COMMIT_KEY = "after_commit"

AfterCommitHook = Callable[[], Awaitable[None]]


class Base(DeclarativeBase):
    """所有 ORM 模型的基类，Alembic 的 target_metadata 取自它的 metadata。"""


def without_database(url: str) -> URL:
    """去掉路径里的库名，得到「连服务器但不选库」的 URL。

    建库、`SHOW DATABASES` 这类操作必须先连上服务器，而库还不存在时
    带着库名连会直接报 1049。

    **不能用 `url.set(database=None)`**：SQLAlchemy 的 `URL.set()` 把 `None`
    当作「该字段未提供」，会原样保留旧的库名——看起来改了，实际没改。
    只能用 `URL.create` 重建。
    """
    parsed = make_url(url)
    return URL.create(
        drivername=parsed.drivername,
        username=parsed.username,
        password=parsed.password,
        host=parsed.host,
        port=parsed.port,
        query=parsed.query,
    )


engine: AsyncEngine = create_async_engine(
    settings.database_url,
    # 连接池里的死连接会被 MySQL 的 wait_timeout 掐掉，pre_ping 先探一下
    pool_pre_ping=True,
    pool_size=20,
    max_overflow=10,
    pool_recycle=1800,
    echo=False,
)

SessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


def register_after_commit(session: AsyncSession, hook: AfterCommitHook) -> None:
    """登记一个「事务提交成功后」执行的回调。

    只有提交成功才会执行——回滚时 `session.info` 里的回调被丢弃，这正是
    Redis 投影需要的语义：**数据库没落地的扣减，绝不能反映到投影里**。
    """
    session.info.setdefault(AFTER_COMMIT_KEY, []).append(hook)


async def run_after_commit(session: AsyncSession) -> None:
    """执行已登记的回调。单个失败只告警，不影响其它回调与响应。

    这些回调是 best-effort 的旁路动作（同步 Redis 投影）。让它们把已经
    提交成功的请求变成 500，等于用「缓存没更新」否定「订单已创建」——
    比例完全失衡。投影失败时回调自己会 `DEL` Key 退回 fail-open。
    """
    hooks: list[AfterCommitHook] = session.info.pop(AFTER_COMMIT_KEY, [])
    for hook in hooks:
        try:
            await hook()
        except Exception:  # noqa: BLE001 — 旁路动作不能污染主流程
            logger.warning("after-commit hook failed", exc_info=True)


async def get_db() -> AsyncIterator[AsyncSession]:
    """FastAPI 依赖：每请求一个 session，正常返回则提交、抛异常则回滚。

    这是「事务边界 = 请求边界」的 Unit-of-Work 约定：service 层只 `flush()`
    不 `commit()`，由这里统一收口。搬迁自 user-service，行为保持一致。
    """
    async with SessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        # commit 之后再跑旁路动作；放在 try 外面，避免回调异常触发回滚
        await run_after_commit(session)
