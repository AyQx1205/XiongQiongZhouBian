"""限购与地址风控（M4）。

限购的正确性靠「先占用再校验 + 事务回滚」：并发请求各自累加，只有一个
能看到 `qty <= limit`。地址风控是启发式规则，命中即拒绝。
"""

import asyncio
import uuid
from decimal import Decimal

from sqlalchemy import select

from app.models.limit import UserPurchaseStat
from app.models.order import Order
from app.models.product import Product, Sku
from app.services.inventory import init_stock
from app.services.limit import hash_address, limit_key
from app.services.order import OrderService
from tests.integration.helpers import auth, body, pay_headers, stock


async def _set_limit(factory, product_id, limit: int | None) -> None:
    async with factory() as session:
        product = await session.get(Product, product_id)
        product.max_per_user = limit
        await session.commit()


async def _reserve_as(factory, sku_id, user_id, *, qty=1, address=None) -> str:
    """绕开 HTTP 直接下单：用于批量造「其他账号」的历史订单。"""
    async with factory() as session:
        outcome = await OrderService(session).reserve(
            user_id=user_id,
            items=[(sku_id, qty)],
            idem_key=uuid.uuid4().hex,
            address=address,
        )
        await session.commit()
        return outcome.order.order_no


async def _stats(factory, user_id, product_id) -> int | None:
    async with factory() as session:
        return await session.scalar(
            select(UserPurchaseStat.qty).where(
                UserPurchaseStat.user_id == user_id,
                UserPurchaseStat.product_id == product_id,
            )
        )


class TestPerUserLimit:
    async def test_rejects_order_over_limit(self, api, catalog, buyers, factory):
        sku_id, product_id = catalog
        user_id, token = buyers[0]
        await _set_limit(factory, product_id, 2)

        first = await api.post(
            "/api/v1/orders", json=body(sku_id, 2), headers=pay_headers(token)
        )
        second = await api.post(
            "/api/v1/orders", json=body(sku_id, 1), headers=pay_headers(token)
        )

        assert first.status_code == 201, first.text
        assert second.status_code == 409, second.text
        error = second.json()["error"]
        assert error["code"] == "PURCHASE_LIMIT_EXCEEDED"
        assert error["details"]["limit"] == 2
        # 超限的请求不能动库存，也不能留下统计增量
        assert await stock(factory, sku_id) == (98, 2, 0)
        assert await _stats(factory, user_id, product_id) == 2

    async def test_limit_aggregates_skus_of_same_product(
        self, api, catalog, buyers, factory
    ):
        sku_a, product_id = catalog
        user_id, token = buyers[0]
        await _set_limit(factory, product_id, 2)

        async with factory() as session:
            sku_b = Sku(product_id=product_id, spec="另一款", price=Decimal("99.00"))
            session.add(sku_b)
            await session.flush()
            await init_stock(session, sku_b.id, 10)
            await session.commit()
            sku_b_id = sku_b.id

        first = await api.post(
            "/api/v1/orders",
            json={
                "items": [
                    {"sku_id": str(sku_a), "qty": 1},
                    {"sku_id": str(sku_b_id), "qty": 1},
                ]
            },
            headers=pay_headers(token),
        )
        second = await api.post(
            "/api/v1/orders", json=body(sku_b_id, 1), headers=pay_headers(token)
        )

        assert first.status_code == 201, first.text
        assert second.status_code == 409, second.text
        assert await _stats(factory, user_id, product_id) == 2

    async def test_cancel_restores_quota(self, api, catalog, buyers, factory):
        sku_id, product_id = catalog
        user_id, token = buyers[0]
        await _set_limit(factory, product_id, 1)

        first = await api.post(
            "/api/v1/orders", json=body(sku_id, 1), headers=pay_headers(token)
        )
        assert first.status_code == 201
        order_no = first.json()["order_no"]

        assert (
            await api.post(f"/api/v1/orders/{order_no}/cancel", headers=auth(token))
        ).status_code == 200
        assert await _stats(factory, user_id, product_id) == 0

        again = await api.post(
            "/api/v1/orders", json=body(sku_id, 1), headers=pay_headers(token)
        )
        assert again.status_code == 201, again.text

    async def test_unlimited_when_null(self, api, catalog, buyers):
        sku_id, _ = catalog
        _, token = buyers[0]

        for _ in range(3):
            response = await api.post(
                "/api/v1/orders", json=body(sku_id, 5), headers=pay_headers(token)
            )
            assert response.status_code == 201, response.text

    async def test_concurrent_requests_cannot_exceed_limit(
        self, api, catalog, buyers, factory
    ):
        sku_id, product_id = catalog
        user_id, token = buyers[0]
        await _set_limit(factory, product_id, 2)

        responses = await asyncio.gather(
            *[
                api.post(
                    "/api/v1/orders",
                    json=body(sku_id, 1),
                    headers=pay_headers(token),
                )
                for _ in range(8)
            ]
        )

        created = [r for r in responses if r.status_code == 201]
        rejected = [r for r in responses if r.status_code == 409]
        assert len(created) == 2, [r.status_code for r in responses]
        assert len(rejected) == 6
        assert await _stats(factory, user_id, product_id) == 2
        assert await stock(factory, sku_id) == (98, 2, 0)


class TestRedisPrecheck:
    async def test_cache_hit_rejects_before_database(
        self, api, catalog, buyers, factory, redis_client
    ):
        sku_id, product_id = catalog
        user_id, token = buyers[0]
        await _set_limit(factory, product_id, 2)
        # 缓存里已经是「买满」：预检应该直接拒绝，不再触达数据库
        await redis_client.set(limit_key(user_id, product_id), 2)

        response = await api.post(
            "/api/v1/orders", json=body(sku_id, 1), headers=pay_headers(token)
        )

        assert response.status_code == 409, response.text
        assert response.json()["error"]["details"]["source"] == "cache"
        # 被缓存拒绝的请求没有写统计、也没有扣库存
        assert await _stats(factory, user_id, product_id) is None
        assert await stock(factory, sku_id) == (100, 0, 0)

    async def test_cache_is_bumped_after_commit(
        self, api, catalog, buyers, factory, redis_client
    ):
        sku_id, product_id = catalog
        user_id, token = buyers[0]
        await _set_limit(factory, product_id, 5)

        response = await api.post(
            "/api/v1/orders", json=body(sku_id, 2), headers=pay_headers(token)
        )
        assert response.status_code == 201, response.text
        assert await redis_client.get(limit_key(user_id, product_id)) == "2"


class TestAddressRisk:
    async def test_shared_address_with_many_accounts_is_rejected(
        self, api, catalog, buyers, factory
    ):
        sku_id, _ = catalog
        address = "北京市朝阳区某某路 1 号 3 单元 501"
        for _ in range(3):
            await _reserve_as(factory, sku_id, uuid.uuid4(), address=address)

        _, token = buyers[0]
        response = await api.post(
            "/api/v1/orders",
            json={"items": [{"sku_id": str(sku_id), "qty": 1}], "address": address},
            headers=pay_headers(token),
        )

        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "RISK_ADDRESS_LIMIT"

    async def test_different_address_is_allowed(self, api, catalog, buyers, factory):
        sku_id, _ = catalog
        shared = "上海市浦东新区某某路 2 号"
        for _ in range(3):
            await _reserve_as(factory, sku_id, uuid.uuid4(), address=shared)

        _, token = buyers[0]
        response = await api.post(
            "/api/v1/orders",
            json={
                "items": [{"sku_id": str(sku_id), "qty": 1}],
                "address": "广州市天河区另一条路 9 号",
            },
            headers=pay_headers(token),
        )
        assert response.status_code == 201, response.text

    async def test_address_is_stored_as_hash_only(self, api, catalog, buyers, factory):
        sku_id, _ = catalog
        _, token = buyers[0]
        address = "杭州市西湖区某某街 8 号"

        response = await api.post(
            "/api/v1/orders",
            json={"items": [{"sku_id": str(sku_id), "qty": 1}], "address": address},
            headers=pay_headers(token),
        )
        assert response.status_code == 201, response.text

        async with factory() as session:
            order = await session.get(Order, response.json()["order_no"])

        assert order.address_hash == hash_address(address)
        assert order.address_hash != address
        assert len(order.address_hash) == 64

    async def test_no_address_skips_risk_check(self, api, catalog, buyers, factory):
        sku_id, _ = catalog
        for _ in range(5):
            await _reserve_as(factory, sku_id, uuid.uuid4())

        _, token = buyers[0]
        response = await api.post(
            "/api/v1/orders", json=body(sku_id, 1), headers=pay_headers(token)
        )
        assert response.status_code == 201, response.text
