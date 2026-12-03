"""T09 验收：并发正确性（本项目的核心验收）。

为什么必须用**真实 MySQL**：SQLite 没有行级锁，`UPDATE ... WHERE available >= N`
在并发下的行为完全不同；换成 SQLite 会让这组测试全绿但毫无意义。

为什么不用共享 session：`AsyncSession` 不是并发安全的。200 个协程共用一个
session 测出来的是 SQLAlchemy 的状态机报错，不是数据库的并发行为。

连接数控制：每次 `reserve` 都需要一条连接，200 个协程同时发起会打到
MySQL 的 `max_connections`（默认 151）。所以这里用带池的 engine（池上限
50），让协程排队拿连接——**排队不影响行锁竞争的正确性**，被验证的是
「同一行的并发更新」，不是「同时建立连接的吞吐」。
"""

import asyncio
import uuid
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.order import OrderState
from app.models.product import Product, ProductStatus, Sku
from app.services.inventory import get_stock, init_stock
from app.services.order import OrderService, _is_deadlock
from tests.conftest import TEST_DATABASE_URL
from tests.invariants import invariant_diffs


@pytest_asyncio.fixture
async def pool_engine():
    """带连接池的 engine —— 200 个协程靠它排队拿连接。"""
    engine = create_async_engine(
        TEST_DATABASE_URL,
        pool_size=20,
        max_overflow=30,
        pool_pre_ping=True,
        pool_recycle=300,
    )
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def hot_sku(pool_engine, db_engine):
    """一个在售 SKU + 100 件库存，测完清理。

    依赖 `db_engine` 不是为了用它，而是为了确保**建表已完成**——它是
    session 级 fixture，`create_all` 在那里执行。少了这个依赖，测试会报
    `Table 'products' doesn't exist`。
    """
    factory = async_sessionmaker(
        pool_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as session:
        product = Product(
            name="星穹周边 · 限量 100 件", status=ProductStatus.ON_SALE
        )
        session.add(product)
        await session.flush()
        sku = Sku(product_id=product.id, spec="默认", price=Decimal("99.00"))
        session.add(sku)
        await session.flush()
        await init_stock(session, sku.id, 100)
        await session.commit()
        sku_id = sku.id

    yield factory, sku_id

    async with factory() as session:
        for table in (
            "idempotency_keys",
            "order_items",
            "orders",
            "inventory",
            "skus",
            "products",
        ):
            await session.execute(text(f"DELETE FROM {table}"))
        await session.commit()


async def _reserve_one(factory, sku_id, *, qty=1, user_id=None, idem_key=None):
    """一个并发单元：独立 session + 独立事务。"""
    async with factory() as session:
        try:
            outcome = await OrderService(session).reserve(
                user_id=user_id or uuid.uuid4(),
                items=[(sku_id, qty)],
                idem_key=idem_key or uuid.uuid4().hex,
            )
            await session.commit()
            return {"ok": True, "order_no": outcome.order.order_no}
        except Exception as exc:  # noqa: BLE001 — 失败是预期结果的一部分
            await session.rollback()
            return {"ok": False, "error": type(exc).__name__}


class TestOversell:
    async def test_200_concurrent_buy_100_stock(self, hot_sku):
        """验收①：200 并发抢 100 件，成交恰好 100，超卖 0。

        统计口径（v4 曾写错）：只有**到达 DB 且库存不足**的请求才会落
        `REJECTED` 订单。这里直接调 service、不过闸门，所以 200 个请求
        全部到达 DB，`RESERVED + REJECTED = 200` 成立。

        如果走 HTTP + 闸门，被闸门挡掉的请求不落库，那条断言会变成
        `RESERVED + REJECTED <= 总请求数`（§9.2）。
        """
        factory, sku_id = hot_sku

        results = await asyncio.gather(
            *[_reserve_one(factory, sku_id) for _ in range(200)]
        )

        succeeded = [r for r in results if r["ok"]]
        assert len(succeeded) == 100, f"成交 {len(succeeded)} 笔，应为 100"

        async with factory() as session:
            states = dict(
                (
                    await session.execute(
                        text("SELECT state, COUNT(*) FROM orders GROUP BY state")
                    )
                ).all()
            )
            assert states.get("RESERVED") == 100
            assert states.get("REJECTED") == 100

            stock = await get_stock(session, sku_id)
            assert stock.available == 0
            assert stock.reserved == 100
            assert stock.sold == 0
            assert stock.total == 100

    async def test_invariants_hold_after_stampede(self, hot_sku):
        """验收②：洪水过后四条不变式（①②③）全部成立。"""
        factory, sku_id = hot_sku

        await asyncio.gather(*[_reserve_one(factory, sku_id) for _ in range(200)])

        async with factory() as session:
            diffs = await invariant_diffs(session)
            assert all(v == 0 for v in diffs.values()), f"不变式被破坏：{diffs}"


class TestIdempotency:
    async def test_same_key_concurrent_creates_one_order(self, hot_sku):
        """验收③：同一用户同一幂等键并发 10 次 → 只生成 1 个订单。"""
        factory, sku_id = hot_sku
        user_id = uuid.uuid4()

        results = await asyncio.gather(
            *[
                _reserve_one(factory, sku_id, user_id=user_id, idem_key="same-key")
                for _ in range(10)
            ]
        )

        order_nos = {r["order_no"] for r in results if r["ok"]}
        assert len(order_nos) == 1, f"生成了多个订单：{order_nos}"

        async with factory() as session:
            total = await session.scalar(text("SELECT COUNT(*) FROM orders"))
            assert total == 1

            stock = await get_stock(session, sku_id)
            assert stock.available == 99, "幂等键没挡住重复扣减"
            assert stock.reserved == 1


class TestMultiSku:
    async def test_partial_failure_rolls_back_everything(self, hot_sku):
        """验收④：A 够、B 不够 → A 也不能被扣。

        `order_items` 的多次扣减必须在同一个事务里，任一失败整体回滚。
        """
        factory, sku_a = hot_sku
        async with factory() as session:
            sku_a_row = await session.get(Sku, sku_a)
            sku_b = Sku(
                product_id=sku_a_row.product_id,
                spec="稀缺款",
                price=Decimal("1999.00"),
            )
            session.add(sku_b)
            await session.flush()
            await init_stock(session, sku_b.id, 1)
            sku_b_id = sku_b.id
            await session.commit()

        result = await _reserve_one(
            factory, sku_a, qty=50, idem_key="multi-key-a"
        )
        # 单独构造一个同时要 A 和 B 的请求：A 够、B 不够
        async with factory() as session:
            with pytest.raises(Exception):
                await OrderService(session).reserve(
                    user_id=uuid.uuid4(),
                    items=[(sku_a, 50), (sku_b_id, 5)],
                    idem_key="multi-key-b",
                )

        async with factory() as session:
            # 第一笔成功单占了 50，第二笔整体回滚 → A 仍是 50
            stock_a = await get_stock(session, sku_a)
            assert stock_a.available == 50, "A 的扣减没有随 B 的失败一起回滚"
            assert stock_a.reserved == 50

            stock_b = await get_stock(session, sku_b_id)
            assert (stock_b.available, stock_b.reserved) == (1, 0)

        assert result["ok"] is True


class TestDeadlockRetry:
    async def test_deadlock_is_retried_once(self, hot_sku, monkeypatch):
        """验收⑤：死锁（1213）重试一次后成功，不向上抛 500。

        真实死锁的时序很难稳定复现（需要两个事务以相反顺序持锁），所以这里
        直接让第一次 `_reserve_once` 抛 1213 —— 验证的是**重试分支本身**，
        而不是 MySQL 的死锁检测（后者是数据库的职责）。
        """
        factory, sku_id = hot_sku
        original = OrderService._reserve_once
        calls = {"n": 0}

        async def flaky(self, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OperationalError(
                    "UPDATE inventory", {}, Exception(1213, "Deadlock found")
                )
            return await original(self, *args, **kwargs)

        monkeypatch.setattr(OrderService, "_reserve_once", flaky)

        async with factory() as session:
            outcome = await OrderService(session).reserve(
                user_id=uuid.uuid4(), items=[(sku_id, 1)], idem_key="dl-key"
            )
            await session.commit()

        assert calls["n"] == 2
        assert outcome.order.state is OrderState.RESERVED

    def test_error_code_detection(self):
        """1213 / 1205 才值得重试，其它错误照抛。"""
        assert _is_deadlock(OperationalError("x", {}, Exception(1213, "deadlock")))
        assert _is_deadlock(OperationalError("x", {}, Exception(1205, "timeout")))
        assert not _is_deadlock(OperationalError("x", {}, Exception(1045, "denied")))

    async def test_second_deadlock_becomes_retry_later(self, hot_sku, monkeypatch):
        """连续两次死锁 → 409 RETRY_LATER，而不是无限重试占着连接。"""
        factory, sku_id = hot_sku

        async def always_deadlock(self, *args, **kwargs):
            raise OperationalError("x", {}, Exception(1213, "Deadlock found"))

        monkeypatch.setattr(OrderService, "_reserve_once", always_deadlock)

        from app.core.exceptions import ConflictError

        async with factory() as session:
            with pytest.raises(ConflictError) as exc_info:
                await OrderService(session).reserve(
                    user_id=uuid.uuid4(), items=[(sku_id, 1)], idem_key="dl2"
                )
            assert exc_info.value.code == "RETRY_LATER"
