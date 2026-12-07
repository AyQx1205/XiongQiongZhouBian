"""订单接口集成测试（T10）。

与其它集成测试的关键差异：**这些用例必须真正 `commit`**。

`tests/conftest.py` 的 `client` 走的是「一个用例一个事务、结束回滚」，
它适合商品 CRUD，但订单的幂等重放要在**第二个请求**里看到第一个请求
提交的数据——回滚模式下第一个订单根本没落地，重放会重新扣一次库存，
测出来的结论正好相反。所以这里用 `api` 夹具（见 `conftest.py`）：
每个请求一个 session、正常返回就提交，并在提交后跑 after-commit 回调
（同步 Redis 投影）。
"""

import uuid
from decimal import Decimal

from app.models.product import Sku
from app.services.inventory import init_stock
from app.services.projection import stock_key
from tests.integration.helpers import (
    auth,
    body,
    order_states,
    pay_headers,
    stock,
)

# ── 验收① 下单 ─────────────────────────────────────────────────────────────


class TestCreateOrder:
    async def test_creates_reserved_order_and_deducts_stock(
        self, api, catalog, buyers, factory, projection, redis_client
    ):
        sku_id, _ = catalog
        user_id, token = buyers[0]

        # 先建出投影（模拟启动时的 rebuild）：只有 Key 已存在时，
        # 提交后的 project() 才会 DECRBY——Key 缺失时它刻意不创建（§4.4.2），
        # 否则 DECRBY 会造出一个负数 Key，把该 SKU 永久误拒。
        assert await projection.rebuild(sku_id) is True
        assert await redis_client.get(stock_key(sku_id)) == "100"

        response = await api.post(
            "/api/v1/orders",
            json=body(sku_id, 3),
            headers=pay_headers(token),
        )

        assert response.status_code == 201, response.text
        payload = response.json()
        assert payload["state"] == "RESERVED"
        assert payload["amount_total"] == "297.00"  # 99.00 × 3，Decimal 序列化成字符串
        assert len(payload["items"]) == 1
        assert (await order_states(factory, user_id)) == ["RESERVED"]

        # 库存：available 100→97，reserved 0→3
        assert await stock(factory, sku_id) == (97, 3, 0)

        # 投影必须在 COMMIT 之后写：Redis 应等于 DB 的 available
        assert await redis_client.get(stock_key(sku_id)) == "97"

    async def test_multi_sku_atomicity(self, api, catalog, buyers, factory):
        """A 够 B 不够 → A 也不能被扣（整体回滚）。"""
        sku_a, product_id = catalog
        user_id, token = buyers[0]

        async with factory() as session:
            sku_b = Sku(product_id=product_id, spec="稀缺款", price=Decimal("1999.00"))
            session.add(sku_b)
            await session.flush()
            await init_stock(session, sku_b.id, 1)
            await session.commit()
            sku_b_id = sku_b.id

        response = await api.post(
            "/api/v1/orders",
            json={
                "items": [
                    {"sku_id": str(sku_a), "qty": 2},
                    {"sku_id": str(sku_b_id), "qty": 5},
                ]
            },
            headers=pay_headers(token),
        )

        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "OUT_OF_STOCK"
        assert await stock(factory, sku_a) == (100, 0, 0)
        assert await stock(factory, sku_b_id) == (1, 0, 0)


# ── 验收② 幂等 ─────────────────────────────────────────────────────────────


class TestIdempotency:
    async def test_same_key_returns_same_order_without_double_deduction(
        self, api, catalog, buyers, factory, projection, redis_client
    ):
        sku_id, _ = catalog
        user_id, token = buyers[0]
        key = uuid.uuid4().hex
        headers = {**auth(token), "Idempotency-Key": key}
        await projection.rebuild(sku_id)

        first = await api.post("/api/v1/orders", json=body(sku_id, 5), headers=headers)
        second = await api.post("/api/v1/orders", json=body(sku_id, 5), headers=headers)

        assert first.status_code == 201
        assert second.status_code == 200, second.text
        assert first.json()["order_no"] == second.json()["order_no"]
        assert await stock(factory, sku_id) == (95, 5, 0)
        assert len(await order_states(factory, user_id)) == 1
        assert await redis_client.get(stock_key(sku_id)) == "95"

    async def test_retry_after_sellout_returns_original_order(
        self, api, catalog, buyers, factory, projection, redis_client
    ):
        """售罄后重试：闸门不能把一笔已经成交的订单改成 409。

        构造方式：先把投影归零（真实场景里就是 100 件卖完之后的状态），
        再用同一个 `Idempotency-Key` 重发。重放必须先于闸门，否则这个请求
        会被 `source=gate` 拒掉，而它对应的订单其实已经创建成功。
        """
        sku_id, _ = catalog
        _, token = buyers[0]
        key = uuid.uuid4().hex
        headers = {**auth(token), "Idempotency-Key": key}
        await projection.rebuild(sku_id)

        first = await api.post("/api/v1/orders", json=body(sku_id, 5), headers=headers)
        assert first.status_code == 201, first.text

        # 卖光：投影归零，闸门必然判 REJECT
        await redis_client.set(stock_key(sku_id), 0)

        second = await api.post("/api/v1/orders", json=body(sku_id, 5), headers=headers)

        assert second.status_code == 200, second.text
        assert second.json()["order_no"] == first.json()["order_no"]
        # 没有第二次扣减：仍是 95 / 5 / 0
        assert await stock(factory, sku_id) == (95, 5, 0)

    async def test_missing_idempotency_key_is_rejected(self, api, catalog, buyers):
        """没有幂等键就无法安全重试，直接 422 比「悄悄下单两次」好。"""
        sku_id, _ = catalog
        _, token = buyers[0]

        response = await api.post(
            "/api/v1/orders", json=body(sku_id), headers=auth(token)
        )

        assert response.status_code == 422
        assert response.json()["error"]["code"] == "VALIDATION_ERROR"


# ── 验收③ 库存不足 ─────────────────────────────────────────────────────────


class TestOutOfStock:
    async def test_insufficient_records_rejected_order(
        self, api, catalog, buyers, factory
    ):
        sku_id, _ = catalog
        user_id, token = buyers[0]

        async with factory() as session:
            await init_stock(session, sku_id, 2, allow_existing=True)
            await session.commit()

        response = await api.post(
            "/api/v1/orders",
            json=body(sku_id, 3),
            headers=pay_headers(token),
        )

        assert response.status_code == 409, response.text
        error = response.json()["error"]
        assert error["code"] == "OUT_OF_STOCK"
        assert error["details"]["source"] == "mysql"
        assert error["details"]["order_no"], "留痕成功时必须能给出单号"

        # 库存三字段全未变
        assert await stock(factory, sku_id) == (2, 0, 0)
        assert await order_states(factory, user_id) == ["REJECTED"]

    async def test_gate_rejection_persists_nothing(
        self, api, catalog, buyers, factory, redis_client
    ):
        """闸门否决是终局：不查 DB、不落单。"""
        sku_id, _ = catalog
        user_id, token = buyers[0]
        await redis_client.set(stock_key(sku_id), 0)

        response = await api.post(
            "/api/v1/orders",
            json=body(sku_id, 1),
            headers=pay_headers(token),
        )

        assert response.status_code == 409, response.text
        assert response.json()["error"]["details"]["source"] == "gate"
        assert await order_states(factory, user_id) == []
        assert await stock(factory, sku_id) == (100, 0, 0)

    async def test_retry_rejected_order_stays_409_and_keeps_one_row(
        self, api, catalog, buyers, factory
    ):
        """被拒订单的重放仍是 409，且只留一条 REJECTED。

        200 会让客户端认为“下单成功”，但订单状态是 REJECTED——重试场景里
        这种误判会直接变成客诉，所以 `source=replay` 必须继续走 409。
        """
        sku_id, _ = catalog
        user_id, token = buyers[0]
        async with factory() as session:
            await init_stock(session, sku_id, 1, allow_existing=True)
            await session.commit()

        headers = {**auth(token), "Idempotency-Key": uuid.uuid4().hex}

        first = await api.post(
            "/api/v1/orders", json=body(sku_id, 5), headers=headers
        )
        assert first.status_code == 409, first.text
        first_no = first.json()["error"]["details"]["order_no"]

        second = await api.post(
            "/api/v1/orders", json=body(sku_id, 5), headers=headers
        )
        assert second.status_code == 409, second.text
        details = second.json()["error"]["details"]
        assert details["source"] == "replay"
        assert details["order_no"] == first_no

        # 幂等：没有多出一条 REJECTED，库存也没有被碰
        assert await order_states(factory, user_id) == ["REJECTED"]
        assert await stock(factory, sku_id) == (1, 0, 0)


# ── 验收④ 越权 ─────────────────────────────────────────────────────────────


class TestOwnership:
    async def test_other_users_order_is_404(self, api, catalog, buyers):
        sku_id, _ = catalog
        (_, token_a), (_, token_b) = buyers

        created = await api.post(
            "/api/v1/orders",
            json=body(sku_id, 1),
            headers=pay_headers(token_a),
        )
        order_no = created.json()["order_no"]

        own = await api.get(f"/api/v1/orders/{order_no}", headers=auth(token_a))
        other = await api.get(f"/api/v1/orders/{order_no}", headers=auth(token_b))

        assert own.status_code == 200
        assert other.status_code == 404, "403 会泄露订单号的存在性"
        assert other.json()["error"]["code"] == "NOT_FOUND"

    async def test_list_only_returns_own_orders(self, api, catalog, buyers):
        sku_id, _ = catalog
        (_, token_a), (_, token_b) = buyers

        for _ in range(2):
            await api.post(
                "/api/v1/orders",
                json=body(sku_id, 1),
                headers=pay_headers(token_a),
            )

        mine = await api.get("/api/v1/orders", headers=auth(token_a))
        others = await api.get("/api/v1/orders", headers=auth(token_b))

        assert mine.json()["meta"]["total"] == 2
        assert others.json()["meta"]["total"] == 0
        assert others.json()["items"] == []

    async def test_requires_authentication(self, api, catalog):
        sku_id, _ = catalog
        response = await api.get("/api/v1/orders")
        assert response.status_code == 401

    async def test_refresh_token_cannot_be_used_as_access_token(self, api, catalog):
        """审计 SEC-02：refresh token 有效期 7 天，不能当 access token 用。"""
        from app.services.auth import create_refresh_token

        token = create_refresh_token(str(uuid.uuid4()))

        response = await api.get("/api/v1/orders", headers=auth(token))
        assert response.status_code == 401


# ── 验收⑤ 分页 ─────────────────────────────────────────────────────────────


class TestPagination:
    async def test_page_two_returns_remaining_and_is_ordered(
        self, api, catalog, buyers
    ):
        sku_id, _ = catalog
        _, token = buyers[0]

        created: list[dict] = []
        for _ in range(25):
            response = await api.post(
                "/api/v1/orders",
                json=body(sku_id, 1),
                headers=pay_headers(token),
            )
            assert response.status_code == 201
            created.append(response.json())

        first = await api.get("/api/v1/orders?page=1&size=20", headers=auth(token))
        second = await api.get("/api/v1/orders?page=2&size=20", headers=auth(token))

        assert first.json()["meta"] == {"total": 25, "page": 1, "size": 20}
        assert len(first.json()["items"]) == 20
        assert len(second.json()["items"]) == 5

        # 倒序：created_at DESC, order_no DESC（同毫秒时用单号做 tie-breaker）
        keys = [
            (item["created_at"], item["order_no"]) for item in first.json()["items"]
        ]
        assert keys == sorted(keys, reverse=True)

        # 两页不重复、并集等于全集
        seen = {item["order_no"] for item in first.json()["items"]}
        seen |= {item["order_no"] for item in second.json()["items"]}
        assert seen == {order["order_no"] for order in created}


# ── 请求校验 ───────────────────────────────────────────────────────────────


class TestValidation:
    async def test_duplicate_sku_is_rejected(self, api, catalog, buyers):
        sku_id, _ = catalog
        _, token = buyers[0]

        response = await api.post(
            "/api/v1/orders",
            json={
                "items": [
                    {"sku_id": str(sku_id), "qty": 1},
                    {"sku_id": str(sku_id), "qty": 2},
                ]
            },
            headers=pay_headers(token),
        )

        assert response.status_code == 422

    async def test_empty_items_is_rejected(self, api, catalog, buyers):
        _, token = buyers[0]
        response = await api.post(
            "/api/v1/orders",
            json={"items": []},
            headers=pay_headers(token),
        )
        assert response.status_code == 422

    async def test_qty_must_be_positive(self, api, catalog, buyers):
        sku_id, _ = catalog
        _, token = buyers[0]
        response = await api.post(
            "/api/v1/orders",
            json={"items": [{"sku_id": str(sku_id), "qty": 0}]},
            headers=pay_headers(token),
        )
        assert response.status_code == 422

    async def test_unknown_sku_is_404(self, api, catalog, buyers):
        _, token = buyers[0]
        response = await api.post(
            "/api/v1/orders",
            json=body(uuid.uuid4(), 1),
            headers=pay_headers(token),
        )
        assert response.status_code == 404
