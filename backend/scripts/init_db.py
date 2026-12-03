"""建库脚本（本机 / CI 用）。

Docker 里由 `infrastructure/mysql/init.sql` 在容器首启时建库；本机跑 MySQL
没有那个入口，所以需要这一步。`alembic upgrade head` 只建表不建库，
库不存在时会直接报 1049。

用法：
    python -m scripts.init_db
"""

import asyncio
import sys

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.database import without_database

# 与 init.sql、迁移文件里的 charset/collation 保持一致
CHARSET = "utf8mb4"
COLLATION = "utf8mb4_0900_ai_ci"


async def ensure_database(url: str) -> str:
    parsed = make_url(url)
    if not parsed.database:
        raise ValueError(f"URL 缺少库名：{url}")

    # 连到同一台服务器但不指定库，否则「库不存在」时连不上
    server_engine = create_async_engine(without_database(url), poolclass=NullPool)
    try:
        async with server_engine.begin() as conn:
            await conn.execute(
                text(
                    f"CREATE DATABASE IF NOT EXISTS `{parsed.database}` "
                    f"CHARACTER SET {CHARSET} COLLATE {COLLATION}"
                )
            )
    finally:
        await server_engine.dispose()
    return parsed.database


async def main() -> int:
    targets = [settings.database_url]
    if settings.test_database_url:
        targets.append(settings.test_database_url)

    created = []
    for url in targets:
        name = await ensure_database(url)
        created.append(name)
        print(f"  ok  {name}")

    print(f"已就绪：{', '.join(created)}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
