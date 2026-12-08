"""集成测试共用夹具。

夹具都放这里而不是某个测试文件里，原因就是「夹具重复定义最容易出的问题是
两份定义悄悄分叉」——`catalog` 一边改成 100 件库存、另一边还是 50 件，
两个文件的结论会开始互相矛盾，而且没人会发现。

`helpers.py` 放普通函数（`auth()` / `stock()` 之类）。夹具能被 pytest 自动
发现，普通函数不能，所以两者分开——把 `stock()` 写成夹具会让每个用例都被
强制注入一个用不到的参数。
"""

import uuid
from decimal import Decimal

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.database import run_after_commit
from app.dependencies import get_db
from app.main import app
from app.models.product import Product, ProductStatus, Sku
from app.models.user import User, UserRole
from app.services import payment as payment_module
from app.services.auth import create_access_token, hash_password
from app.services.inventory import init_stock
from app.services.projection import StockProjection

# 按外键依赖倒序清理；不清理会让后续用例看到残留行
CLEANUP_TABLES = (
    "box_draws",
    "box_variants",
    "processed_events",
    "outbox",
    "virtual_deliveries",
    "virtual_codes",
    "virtual_code_pools",
    "user_purchase_stats",
    "idempotency_keys",
    "order_items",
    "orders",
    "inventory",
    "skus",
    "products",
)


@pytest_asyncio.fixture
async def factory(db_engine):
    """独立 session 工厂。

    不用 `db_session`：被测代码会 `commit`，共享一个回滚型 session 会把
    整个用例的事务搅乱（预占的幂等重放要在第二个请求里看到第一个请求
    提交的数据）。
    """
    return async_sessionmaker(db_engine, expire_on_commit=False, autoflush=False)


@pytest_asyncio.fixture
async def projection(factory, redis_client):
    return StockProjection(redis_client, factory)


@pytest_asyncio.fixture
async def api(projection, factory, redis_client):
    """每请求一事务、提交后跑投影回调。等价于生产环境的 `get_db`。

    `tests/conftest.py` 的 `client` 走「一个用例一个事务、结束回滚」，
    适合商品 CRUD；交易域的用例必须真正提交，否则第二个请求看不到第一个
    请求的写入，测出来的结论正好相反。
    """

    async def override_get_db():
        async with factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise
            await run_after_commit(session)

    app.state.redis = redis_client
    app.state.projection = projection
    app.dependency_overrides[get_db] = override_get_db
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def catalog(factory):
    """在售商品 + 1 个 SKU + 100 件库存。返回 `(sku_id, product_id)`。"""
    async with factory() as session:
        product = Product(
            name="星穹周边 · 限量手办", status=ProductStatus.ON_SALE, category="figure"
        )
        session.add(product)
        await session.flush()
        sku = Sku(product_id=product.id, spec="默认", price=Decimal("99.00"))
        session.add(sku)
        await session.flush()
        await init_stock(session, sku.id, 100)
        await session.commit()
        ids = (sku.id, product.id)

    yield ids

    async with factory() as session:
        for table in CLEANUP_TABLES:
            await session.execute(text(f"DELETE FROM {table}"))
        await session.commit()


@pytest_asyncio.fixture
async def buyers(factory):
    """两个用户，用来验证「看不到别人的订单」。返回 `[(id, token), ...]`。"""
    created: list[tuple[uuid.UUID, str]] = []
    async with factory() as session:
        for index in (1, 2):
            user = User(
                email=f"buyer{index}-{uuid.uuid4().hex[:8]}@example.com",
                hashed_password=hash_password("pw123456"),
                first_name="Buyer",
                last_name=f"Number{index}",
                is_active=True,
            )
            session.add(user)
            await session.flush()
            created.append((user.id, create_access_token(str(user.id))))
        await session.commit()

    yield created

    async with factory() as session:
        for user_id, _ in created:
            await session.execute(
                text("DELETE FROM users WHERE id = :uid"),
                {"uid": user_id.hex},
            )
        await session.commit()


@pytest_asyncio.fixture
async def admin(factory):
    """管理员用户，返回 `(id, token)`。"""
    async with factory() as session:
        user = User(
            email=f"admin-{uuid.uuid4().hex[:8]}@example.com",
            hashed_password=hash_password("AdminPass1"),
            first_name="Admin",
            last_name="User",
            is_active=True,
            role=UserRole.ADMIN,
        )
        session.add(user)
        await session.flush()
        admin_id = user.id
        token = create_access_token(str(user.id))
        await session.commit()

    yield admin_id, token

    async with factory() as session:
        await session.execute(
            text("DELETE FROM users WHERE id = :uid"), {"uid": admin_id.hex}
        )
        await session.commit()


@pytest_asyncio.fixture
async def trade(catalog, factory):
    """`catalog` 的旧签名：`(session_factory, product_id, sku_id)`。

    库存相关的老用例按这个顺序解包，改签名会牵动十几个测试。让它薄薄地
    套在 `catalog` 上（并复用它的清理），比维护两份「建商品 + 建 SKU +
    初始化库存」的代码可靠。
    """
    sku_id, product_id = catalog
    yield factory, product_id, sku_id


@pytest.fixture
def break_settlement(monkeypatch):
    """让 `settle_stock` 对指定 SKU 失败，可控制失败次数。

    用来造「订单停在 `PAYING`」这个真实中间态：结算的事务已经开了、
    `PAID` 已写入未提交，此时 `UPDATE inventory` 失败 → 整笔回滚。
    直接改 `inventory` 造不出这个状态——守恒 CHECK 会先把写入拦住
    （`available + reserved + sold = total`），测的就变成 CHECK 了。

    用法：
    ```python
    break_settlement              # 下一次结算失败
    break_settlement["target"] = sku_id   # 只让这个 SKU 失败
    break_settlement["failures"] = 2      # 失败两次
    ```
    """
    real = payment_module.settle_stock
    state: dict = {"calls": 0, "target": None, "failures": 1}

    async def flaky(session, sku_id, qty):
        state["calls"] += 1
        target = state["target"]
        should_fail = state["failures"] > 0 and (target is None or target == sku_id)
        if should_fail:
            state["failures"] -= 1
            return payment_module.StockResult.INSUFFICIENT
        return await real(session, sku_id, qty)

    monkeypatch.setattr(payment_module, "settle_stock", flaky)
    return state
