"""统一的「现在」。

**为什么不用 `datetime.now()`**：`expire_at` / `pay_deadline` 的写入方是
应用进程，判断方是 `close_expired` / `pay_timeout`（它们用 SQL 的 `NOW(3)`）。
两个时钟一旦不一致（容器 TZ 与 MySQL `time_zone` 不同、跨机部署、夏令时），
订单会被提前或延后整整一个时区扫走——而且是整批，不是个例。

所以所有「写时间戳」和「拿当前时间做比较」的地方都从数据库取时间：
同一台 MySQL、同一个 `time_zone`，写和判永远同源。代价是每笔交易多一次
`SELECT NOW(3)`（本地约 0.2ms），换掉一整类时区事故。
"""

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession


async def db_now(session: AsyncSession) -> datetime:
    """取数据库当前时间（毫秒精度，与 `DATETIME(3)` 列对齐）。"""
    value = await session.scalar(select(func.now(3)))
    if value is None:  # pragma: no cover — SELECT NOW(3) 不会返回 NULL
        raise RuntimeError("database returned no current timestamp")
    return value
