"""T08 验收：只读闸门、投影写入、重建与缺失检测。

这些用例需要真实 Redis（`require_redis` 会在连不上时 skip）。用真实 Redis
而不是 fake：`EVALSHA`、`EXISTS` 守卫、`INCRBY` 对缺失 Key 的行为，恰恰是
本任务要验证的东西，fake 实现很容易把这些语义「实现成我们以为的样子」。
"""

import uuid

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.services.inventory import get_stock, release_stock, reserve_stock
from app.services.order import OrderService
from app.services.projection import (
    GateDecision,
    StockGate,
    StockProjection,
    stock_key,
)


@pytest_asyncio.fixture
async def env(trade, require_redis):
    """yield (projection, gate, session_factory, sku_id, redis)。"""
    factory, _, sku_id = trade
    projection = StockProjection(require_redis, factory)
    gate = StockGate(require_redis)
    return projection, gate, factory, sku_id, require_redis


class TestGate:
    async def test_missing_key_fails_open(self, env):
        """验收②：没有投影时必须放行，而不是拒绝。

        fail-open 是安全方向：Redis 说「不知道」≠「不够」。若这里返回拒绝，
        一次 Redis 重启就会让全站商品瞬间售罄。
        """
        _, gate, _, sku_id, _ = env
        assert await gate.check(sku_id, 1) is GateDecision.FAIL_OPEN

    async def test_insufficient_returns_reject(self, env):
        _, gate, _, sku_id, redis = env
        await redis.set(stock_key(sku_id), 3)

        assert await gate.check(sku_id, 5) is GateDecision.REJECT

    async def test_enough_returns_pass(self, env):
        """`PASS` 只表示「看起来够」，**不是**「批准」——真正的裁决在 MySQL。"""
        _, gate, _, sku_id, redis = env
        await redis.set(stock_key(sku_id), 100)

        assert await gate.check(sku_id, 5) is GateDecision.PASS

    async def test_gate_does_not_modify_value(self, env):
        """只读：连续查询后 Redis 里的值必须一字不变。"""
        _, gate, _, sku_id, redis = env
        await redis.set(stock_key(sku_id), 42)

        for _ in range(10):
            await gate.check(sku_id, 5)
            await gate.check(sku_id, 999)

        assert int(await redis.get(stock_key(sku_id))) == 42

    async def test_redis_error_fails_open(self, env, monkeypatch):
        """Redis 抛异常时必须放行而不是冒泡成 500。"""
        _, gate, _, sku_id, redis = env

        async def boom(*args, **kwargs):
            raise ConnectionError("redis down")

        monkeypatch.setattr(redis, "evalsha", boom)
        monkeypatch.setattr(redis, "script_load", boom)
        assert await gate.check(sku_id, 5) is GateDecision.FAIL_OPEN


class TestProjection:
    async def test_decrement_updates_value(self, env):
        projection, _, _, sku_id, redis = env
        await redis.set(stock_key(sku_id), 100)

        assert await projection.project(sku_id, -5) == 95
        assert int(await redis.get(stock_key(sku_id))) == 95

    async def test_increment_updates_value(self, env):
        projection, _, _, sku_id, redis = env
        await redis.set(stock_key(sku_id), 100)

        assert await projection.project(sku_id, 10) == 110

    async def test_absent_key_is_not_created(self, env):
        """验收⑦：Key 不存在时，扣减绝不能把它创建成负数。

        这是 v4 的真实缺陷：裸 `DECRBY stock:{sku} 5` 在 Key 不存在时会写入
        `-5`，之后闸门读到负数 → 该 SKU 被终局拒绝，直到有人手工重建。
        """
        projection, _, _, sku_id, redis = env
        await redis.delete(stock_key(sku_id))

        assert await projection.project(sku_id, -5) is None
        assert await redis.exists(stock_key(sku_id)) == 0

        # 连续多次也不该「攒」出一个 Key
        for _ in range(5):
            await projection.project(sku_id, -5)
        assert await redis.exists(stock_key(sku_id)) == 0

    async def test_write_failure_drops_key_on_decrement(self, env, monkeypatch):
        """验收⑥（扣减方向）：写失败必须 DEL，不能保留一个偏高的旧值。"""
        projection, _, _, sku_id, redis = env
        await redis.set(stock_key(sku_id), 100)

        async def boom(*args, **kwargs):
            raise ConnectionError("redis down")

        monkeypatch.setattr(redis, "evalsha", boom)
        await projection.project(sku_id, -5)

        monkeypatch.undo()
        assert await redis.exists(stock_key(sku_id)) == 0, "写失败后 Key 应被删除"

    async def test_write_failure_drops_key_on_increment(self, env, monkeypatch):
        """验收⑥（归还方向）：这个方向更危险——保留偏低旧值会直接导致误拒。"""
        projection, _, _, sku_id, redis = env
        await redis.set(stock_key(sku_id), 90)

        async def boom(*args, **kwargs):
            raise ConnectionError("redis down")

        monkeypatch.setattr(redis, "evalsha", boom)
        await projection.project(sku_id, +10)

        monkeypatch.undo()
        assert await redis.exists(stock_key(sku_id)) == 0


class TestRebuild:
    async def test_rebuild_restores_value(self, env):
        projection, _, _, sku_id, redis = env
        await redis.delete(stock_key(sku_id))

        assert await projection.rebuild(sku_id) is True
        assert int(await redis.get(stock_key(sku_id))) == 100

    async def test_rebuild_all_recreates_deleted_keys(self, env):
        """验收③：删掉全部 Key 后全量重建。"""
        projection, _, _, sku_id, redis = env
        await redis.flushdb()

        await projection.rebuild_all()
        assert int(await redis.get(stock_key(sku_id))) == 100

    async def test_rebuild_survives_concurrent_release(
        self, env, monkeypatch
    ):
        """验收⑧：rebuild 的 SET 覆盖了并发的 INCRBY 时，version 校验要能救回来。

        完整时序：

            1. rebuild 读到 (available=90, version=v1)
            2. 并发释放提交：DB available=100、version=v2，Redis INCRBY 90→100
            3. rebuild SET 90                    ← 覆盖掉刚才的 INCRBY
            4. 重读 version = v2 ≠ v1            ← 发现了
            5. 重做：SET 100                     ← 正确
        """
        projection, _, factory, sku_id, redis = env

        async with factory() as session:
            await reserve_stock(session, sku_id, 10)  # available 90 / reserved 10
            await session.commit()
        await redis.set(stock_key(sku_id), 90)

        fired = {"done": False}
        original_set = redis.set

        async def hooked_set(key, value, *args, **kwargs):
            if not fired["done"]:
                fired["done"] = True
                # 模拟并发释放：DB 变更 + 投影 INCRBY
                async with factory() as session:
                    await release_stock(session, sku_id, 10)
                    await session.commit()
                await redis.incrby(stock_key(sku_id), 10)
            return await original_set(key, value, *args, **kwargs)

        monkeypatch.setattr(redis, "set", hooked_set)

        assert await projection.rebuild(sku_id) is True
        assert fired["done"] is True

        monkeypatch.undo()
        async with factory() as session:
            stock = await get_stock(session, sku_id)
        redis_value = int(await redis.get(stock_key(sku_id)))

        assert redis_value == 100
        assert redis_value >= stock.available, "重建把投影写低了，闸门会误拒"

    async def test_rebuild_missing_repairs_deleted_key(self, env):
        """验收⑨：`DEL` 之后必须有人把 Key 建回来，否则削峰永久失效。"""
        projection, _, _, sku_id, redis = env
        await redis.delete(stock_key(sku_id))
        assert await redis.exists(stock_key(sku_id)) == 0

        repaired = await projection.rebuild_missing()

        assert repaired == 1
        assert int(await redis.get(stock_key(sku_id))) == 100

    async def test_rebuild_missing_is_idempotent(self, env):
        projection, _, _, sku_id, redis = env
        await projection.rebuild_all()

        assert await projection.rebuild_missing() == 0
        assert int(await redis.get(stock_key(sku_id))) == 100


class TestInvariant4:
    async def test_understated_projection_is_detected(self, env):
        """验收⑤：`Redis < MySQL` 必须被检出——这是「COMMIT 前 DECRBY」
        这类 bug 的唯一外部症状。"""
        projection, _, _, sku_id, redis = env
        await redis.set(stock_key(sku_id), 50)  # DB 是 100

        violations = await projection.find_understated()

        assert len(violations) == 1
        assert violations[0]["sku_id"] == sku_id
        assert violations[0]["gap"] == 50

    async def test_overstated_projection_is_not_a_violation(self, env):
        """偏高是安全方向：只会多打几次 DB，不该告警。"""
        projection, _, _, sku_id, redis = env
        await redis.set(stock_key(sku_id), 150)

        assert await projection.find_understated() == []

    async def test_missing_key_is_not_a_violation(self, env):
        """无投影 = fail-open，也不该算「低估」。"""
        projection, _, _, sku_id, redis = env
        await redis.delete(stock_key(sku_id))

        assert await projection.find_understated() == []


class TestGateCannotCauseOversell:
    async def test_gate_pass_is_still_rejected_by_db(self, env):
        """验收④：人为调高 Redis（100 → 150），请求被放行到 DB，但 DB 拦住。

        这条用例证明「误放行」是安全的——闸门说够，只是让请求多跑一趟，
        真正的裁决永远是 `WHERE available >= N`。
        """
        _, gate, factory, sku_id, redis = env
        await redis.set(stock_key(sku_id), 150)

        assert await gate.check(sku_id, 120) is GateDecision.PASS

        async with factory() as session:
            with pytest.raises(Exception):
                await OrderService(session).reserve(
                    user_id=uuid.uuid4(), items=[(sku_id, 120)], idem_key="over-key"
                )

        async with factory() as session:
            stock = await get_stock(session, sku_id)
            assert (stock.available, stock.reserved) == (100, 0), "超卖了"
            oversold = await session.scalar(
                text("SELECT COALESCE(SUM(sold), 0) FROM inventory")
            )
            assert int(oversold) == 0
