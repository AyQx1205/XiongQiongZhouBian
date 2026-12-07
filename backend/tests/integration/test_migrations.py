"""迁移一致性测试。

其余集成测试用 `Base.metadata.create_all` 建表：跑得快，但**绕过了迁移**。
于是「模型里有、迁移里没有」或反过来的漂移永远暴露不出来——0003 里的两个
列表索引就是这么在模型里丢了两个月，直到 `alembic check` 才被看见。

这个文件用真实 MySQL 跑一遍真实迁移，再让 alembic 自己比对 metadata：
任何漂移都会让 `alembic check` 以非零码退出。
"""

import asyncio
import os
import subprocess
import sys
import uuid
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.database import without_database
from tests.conftest import TEST_DATABASE_URL

BACKEND_DIR = Path(__file__).resolve().parents[2]


async def _create_database(url: str) -> None:
    engine = create_async_engine(without_database(url), poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            database = make_url(url).database
            await conn.execute(
                text(
                    f"CREATE DATABASE IF NOT EXISTS `{database}` "
                    "CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci"
                )
            )
    finally:
        await engine.dispose()


async def _drop_database(url: str) -> None:
    engine = create_async_engine(without_database(url), poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            database = make_url(url).database
            await conn.execute(text(f"DROP DATABASE IF EXISTS `{database}`"))
    finally:
        await engine.dispose()


def _run_alembic(url: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "DATABASE_URL": url}
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


async def test_migrations_apply_cleanly_and_match_models() -> None:
    """`upgrade head` 成功、`check` 无漂移、`downgrade base` 可回滚。"""
    scratch = f"ecommerce_mig_{uuid.uuid4().hex[:10]}"
    url = (
        make_url(TEST_DATABASE_URL)
        .set(database=scratch)
        .render_as_string(hide_password=False)
    )

    await _create_database(url)
    try:
        upgrade = _run_alembic(url, "upgrade", "head")
        assert upgrade.returncode == 0, upgrade.stderr

        check = _run_alembic(url, "check")
        assert check.returncode == 0, (
            "模型与迁移已经漂移，按提示补迁移或补模型：\n"
            f"{check.stdout}\n{check.stderr}"
        )

        downgrade = _run_alembic(url, "downgrade", "base")
        assert downgrade.returncode == 0, downgrade.stderr
    finally:
        await _drop_database(url)


if __name__ == "__main__":  # pragma: no cover — 便于单独调试
    asyncio.run(test_migrations_apply_cleanly_and_match_models())
