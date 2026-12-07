"""T05 验收：缓存三兄弟 + 降级。

这些用例需要真实 Redis（`require_redis` 会在连不上时 skip）。
不使用 HTTP 客户端：并发场景下 `AsyncClient` 会把所有请求绑到同一个
`AsyncSession` 上，而 AsyncSession 不是并发安全的——测出来的会是 SQLAlchemy
的报错，而不是缓存的互斥行为。
"""

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.exceptions import NotFoundError
from app.database import run_after_commit
from app.models.product import ProductStatus
from app.repositories.product import ProductRepository
from app.schemas.product import ProductCreate, ProductDetail
from app.services.cache import ProductCache
from app.services.product import ProductService


@pytest_asyncio.fixture(autouse=True)
async def _cleanup_committed_products(db_engine):
    """本模块会用 `session.commit()` 造数据（并发测试必须让其他连接看见），
    这些行不会随 `db_session` 的 rollback 消失。

    不清理的话，后面 test_products 里的 `total == 25` 断言会因为这里残留的
    商品而失败——而且失败信息看起来像分页 bug，很容易查错方向。
    """
    yield
    async with db_engine.begin() as conn:
        await conn.execute(text("DELETE FROM skus"))
        await conn.execute(text("DELETE FROM products"))


@pytest.fixture
def db_hits(monkeypatch):
    """统计 `ProductRepository.get_by_id` 的真实调用次数。

    直接打桩仓储而不是打桩 service：要证明的是「缓存把 DB 挡住了」，
    桩必须打在缓存的下游。
    """
    counter = {"n": 0}
    original = ProductRepository.get_by_id

    async def wrapper(self, product_id):
        counter["n"] += 1
        return await original(self, product_id)

    monkeypatch.setattr(ProductRepository, "get_by_id", wrapper)
    return counter


async def _make_product(db_engine, name: str = "缓存测试商品") -> uuid.UUID:
    factory = async_sessionmaker(db_engine, expire_on_commit=False, autoflush=False)
    async with factory() as session:
        service = ProductService(ProductRepository(session))
        product = await service.create(
            ProductCreate(name=name, category="test", skus=[])
        )
        await session.commit()
        return product.id


class TestPenetration:
    async def test_missing_id_hits_db_only_once(
        self, db_session, require_redis, db_hits
    ):
        """穿透防护：1000 次查不存在的 ID，DB 只应该被查 1 次。"""
        service = ProductService(
            ProductRepository(db_session), ProductCache(require_redis)
        )
        missing = uuid.uuid4()

        for _ in range(1000):
            with pytest.raises(NotFoundError):
                await service.get_detail(missing)

        assert db_hits["n"] == 1, "空值缓存失效，请求直接穿透到了 DB"

    async def test_null_cache_expires_quickly(self, require_redis):
        """空值 TTL 必须短：否则「刚创建的商品查不到」会很难排查。"""
        cache = ProductCache(require_redis, null_ttl=60)
        missing = uuid.uuid4()

        await cache.set_null(missing)

        assert await require_redis.exists(cache._key(missing))
        ttl = await require_redis.ttl(cache._key(missing))
        assert 0 < ttl <= 60


class TestBreakdown:
    async def test_concurrent_miss_hits_db_only_once(
        self, db_engine, require_redis, db_hits
    ):
        """击穿防护：缓存为空时 100 并发，只允许 1 个请求回源。"""
        product_id = await _make_product(db_engine)
        await require_redis.flushdb()
        db_hits["n"] = 0

        factory = async_sessionmaker(
            db_engine, expire_on_commit=False, autoflush=False
        )

        async def one_call():
            async with factory() as session:
                service = ProductService(
                    ProductRepository(session), ProductCache(require_redis)
                )
                return await service.get_detail(product_id)

        results = await asyncio.gather(*[one_call() for _ in range(100)])

        assert all(r.id == product_id for r in results)
        assert db_hits["n"] == 1, f"击穿防护失效，DB 被打了 {db_hits['n']} 次"

    async def test_lock_is_released_after_rebuild(self, db_engine, require_redis):
        product_id = await _make_product(db_engine)
        await require_redis.flushdb()
        cache = ProductCache(require_redis)

        assert await cache.acquire_lock(product_id) is True
        # 同一个 Key 第二次抢必须失败（NX 语义）
        assert await cache.acquire_lock(product_id) is False

        await cache.release_lock(product_id)
        assert await cache.acquire_lock(product_id) is True
        await cache.release_lock(product_id)


class TestAvalanche:
    async def test_ttl_is_jittered(self, require_redis):
        """雪崩防护：批量写入的 Key 不能在同一秒集体过期。"""
        cache = ProductCache(require_redis, base_ttl=300, ttl_jitter=300)
        detail = ProductDetail(
            id=uuid.uuid4(),
            name="抖动测试",
            category=None,
            description=None,
            status=ProductStatus.ON_SALE,
            created_at=datetime.now(timezone.utc),
            skus=[],
        )

        ttls = set()
        for _ in range(50):
            product_id = uuid.uuid4()
            await cache.set_detail(product_id, detail)
            ttls.add(await require_redis.ttl(cache._key(product_id)))

        assert len(ttls) > 1, "TTL 没有抖动，所有 Key 会同时过期"
        assert all(300 <= t <= 600 for t in ttls)


class TestCacheAside:
    async def test_hit_serves_without_db(self, db_engine, require_redis, db_hits):
        product_id = await _make_product(db_engine)
        await require_redis.flushdb()

        factory = async_sessionmaker(db_engine, expire_on_commit=False, autoflush=False)
        async with factory() as session:
            service = ProductService(
                ProductRepository(session), ProductCache(require_redis)
            )
            first = await service.get_detail(product_id)
            assert db_hits["n"] == 1

            second = await service.get_detail(product_id)
            assert second.id == first.id
            assert db_hits["n"] == 1, "第二次读取仍然打了 DB，缓存没生效"

    async def test_update_invalidates_cache(self, db_engine, require_redis):
        product_id = await _make_product(db_engine, name="旧名字")
        await require_redis.flushdb()

        factory = async_sessionmaker(db_engine, expire_on_commit=False, autoflush=False)
        async with factory() as session:
            service = ProductService(
                ProductRepository(session), ProductCache(require_redis)
            )
            await service.get_detail(product_id)  # 回填缓存

            from app.schemas.product import ProductUpdate

            await service.update(product_id, ProductUpdate(name="新名字"))
            await session.commit()
            # 生产链路由 get_db 在提交后统一执行回调；这里手动跑一遍，
            # 验证的正是「缓存失效发生在 COMMIT 之后」这条语义。
            await run_after_commit(session)

            after = await service.get_detail(product_id)
            assert after.name == "新名字", "更新后仍读到旧缓存"

    async def test_invalidation_is_deferred_until_after_commit(
        self, db_engine, require_redis
    ):
        """删除动作必须发生在 COMMIT 之后，而不是 flush 之后。

        否则并发读会在「flush 已执行、commit 未完成」的窗口里读到旧值并
        把它写回缓存；等 commit 完成，旧值会一直活到 TTL 到期。
        """
        product_id = await _make_product(db_engine, name="旧名字")
        await require_redis.flushdb()

        factory = async_sessionmaker(db_engine, expire_on_commit=False, autoflush=False)
        async with factory() as session:
            service = ProductService(
                ProductRepository(session), ProductCache(require_redis)
            )
            await service.get_detail(product_id)  # 回填缓存

            from app.schemas.product import ProductUpdate

            await service.update(product_id, ProductUpdate(name="新名字"))
            await session.commit()

            # 回调此刻还没执行：缓存里仍是旧值，证明删除被推迟了
            assert (
                await require_redis.get(ProductCache._key(product_id)) is not None
            )

            await run_after_commit(session)
            assert await require_redis.get(ProductCache._key(product_id)) is None


class TestDegradation:
    async def test_redis_down_still_serves(self, db_engine):
        """Redis 不可用时必须直查 DB，而不是 500。

        用一条指向未监听端口的连接来模拟 Redis 挂掉——比 monkeypatch 更接近
        真实故障（连接阶段失败，而不是方法被替换）。
        """
        import redis.asyncio as aioredis

        broken = aioredis.from_url(
            "redis://127.0.0.1:1/0",
            decode_responses=True,
            socket_connect_timeout=0.2,
            socket_timeout=0.2,
        )
        try:
            product_id = await _make_product(db_engine, name="降级测试")

            factory = async_sessionmaker(
                db_engine, expire_on_commit=False, autoflush=False
            )
            async with factory() as session:
                service = ProductService(
                    ProductRepository(session), ProductCache(broken)
                )
                detail = await service.get_detail(product_id)

            assert detail.name == "降级测试"
        finally:
            await broken.aclose()
