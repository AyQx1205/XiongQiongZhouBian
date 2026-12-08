"""测试夹具：真实 MySQL，每个测试函数一个回滚事务。

与原 user-service 的 conftest 差异：

| 原实现 | 现在 | 原因 |
|---|---|---|
| `testcontainers.PostgresContainer` | 本机/CI 的 MySQL | Docker 不可用时跑不了 |
| `create_all` 建表 | 同左（不走 alembic） | 单测要快；迁移正确性单独验收 |
| `postgresql+asyncpg` | `mysql+asyncmy` | 生产同款驱动，`CHAR(32)` 才能被覆盖 |

测试库通过 `TEST_DATABASE_URL` 指定，默认指向本机 `ecommerce_test`。
库不存在会自动创建，因此只需要一个能建库的账号。
"""

import os
from typing import AsyncGenerator

# ── 环境变量必须早于 import app.* ──────────────────────────────────────────
# app.config.Settings 在模块导入时就实例化并缓存，之后再改 os.environ 无效。
from app.config import settings

# 注意：`os.getenv` 只能看到真实的环境变量，**看不到 .env 文件**。
# 开发时密码配在 .env 里，所以必须让 Settings 先解析，再取它的值——
# 只写 os.getenv(..., default) 会静默用上 default，表现为 1045 Access denied。
TEST_DATABASE_URL = (
    os.getenv("TEST_DATABASE_URL")
    or settings.test_database_url
    or "mysql+asyncmy://root:root@127.0.0.1:3306/ecommerce_test?charset=utf8mb4"
)
os.environ.setdefault("DATABASE_URL", settings.database_url)
os.environ.setdefault("SECRET_KEY", settings.secret_key)

# ── 以下 import 依赖上面的环境变量，顺序不能动 ──────────────────────────────

import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
import redis.asyncio as aioredis  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool  # noqa: E402

from app.database import Base, without_database  # noqa: E402
from app.dependencies import get_db  # noqa: E402
from app.main import app  # noqa: E402


async def _ensure_database(url: str) -> None:
    """测试库不存在则创建，省掉「先手工 CREATE DATABASE」这一步。"""
    parsed = make_url(url)
    if not parsed.database:
        raise RuntimeError(f"TEST_DATABASE_URL 缺少库名：{url}")

    server_engine = create_async_engine(without_database(url), poolclass=NullPool)
    try:
        async with server_engine.begin() as conn:
            await conn.execute(
                text(
                    f"CREATE DATABASE IF NOT EXISTS `{parsed.database}` "
                    "CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci"
                )
            )
    finally:
        await server_engine.dispose()


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def db_engine() -> AsyncGenerator:
    await _ensure_database(TEST_DATABASE_URL)

    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)

    yield engine

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest_asyncio.fixture(scope="function")
async def db_session(db_engine) -> AsyncGenerator[AsyncSession, None]:
    session_factory = async_sessionmaker(
        bind=db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    async with session_factory() as session:
        yield session
        # 不 commit：整条用例的写入随 rollback 消失，用例之间互不污染。
        await session.rollback()


@pytest_asyncio.fixture(scope="function")
async def redis_client():
    """连测试专用 Redis 库（/15），每个用例开始前清空。

    不在这里 skip：Redis 不可用时缓存层会自动降级（§6 的 fail-open），
    商品 CRUD 测试仍然有意义。需要精确控制缓存的用例用 `require_redis`。
    """
    url = os.getenv("TEST_REDIS_URL", "redis://127.0.0.1:6379/15")
    client = aioredis.from_url(url, decode_responses=True)
    try:
        await client.flushdb()
    except Exception:  # noqa: BLE001 — 连不上就让缓存层走降级分支
        pass
    yield client
    await client.aclose()


@pytest_asyncio.fixture(scope="function")
async def require_redis(redis_client):
    """给「必须验证缓存行为」的用例用：Redis 不通就直接 skip 而不是误报失败。"""
    try:
        await redis_client.ping()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Redis 不可用（{type(exc).__name__}），跳过缓存行为验证")
    return redis_client


@pytest_asyncio.fixture(scope="function")
async def client(
    db_session: AsyncSession, redis_client
) -> AsyncGenerator[AsyncClient, None]:
    async def override_get_db():
        yield db_session

    # ASGITransport 不执行 lifespan，app.state.redis 需要手动挂上；
    # 否则 get_redis 依赖会拿不到属性，所有带缓存的接口直接 500。
    app.state.redis = redis_client

    app.dependency_overrides[get_db] = override_get_db
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest_asyncio.fixture(scope="function")
async def admin_headers(db_session: AsyncSession) -> dict[str, str]:
    """管理员请求头。

    管理员用户直接建在 `db_session` 里（同一事务），`get_current_user`
    用同一个 session 查询，所以不需要额外提交。
    """
    import uuid as _uuid

    from app.models.user import User, UserRole
    from app.services.auth import create_access_token, hash_password

    user = User(
        email=f"admin-{_uuid.uuid4().hex[:8]}@example.com",
        hashed_password=hash_password("AdminPass1"),
        first_name="Admin",
        last_name="User",
        is_active=True,
        role=UserRole.ADMIN,
    )
    db_session.add(user)
    await db_session.flush()
    return {"Authorization": f"Bearer {create_access_token(str(user.id))}"}
