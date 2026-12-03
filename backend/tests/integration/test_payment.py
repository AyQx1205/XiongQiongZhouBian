"""支付（桩）集成测试（T11）。

这组用例同时承担两件事：

1. 验证 T11 的六条验收
2. **证明 T12 的 `close_expired` 不会把已支付的订单回退**（验收④）——
   T12 才写那个任务，但改坏的正是这里写下的状态机

贯穿全篇的一个约束：`PAYING` 是真实存在的一段，不是可以合并掉的中间态。
要让用例能停在那一段，靠 `break_settlement` 夹具把 `settle_stock` 打断，
而不是去改 `inventory`——后者会被守恒 CHECK 挡住（`available + reserved
+ sold = total`），改完就变成在测 CHECK 约束，不是在测支付。
"""

import uuid
from datetime import datetime
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app.config import settings
from app.models.order import Order, OrderState
from app.models.product import Sku
from app.services import payment as payment_module
from app.services.inventory import init_stock
from app.services.order import PAY_DEADLINE, release_order
from app.services.projection import stock_key
from tests.integration.helpers import (
    auth,
    body,
    expire_order,
    order_row,
    pay_headers,
    stock,
)
from tests.invariants import assert_invariants

# ── 夹具 ───────────────────────────────────────────────────────────────────


@pytest.fixture
def break_settlement(monkeypatch):
    """让 `settle_stock` 对指定 SKU 失败（默认：无条件失败一次）。

    用作验收⑥的注入点：结算的事务已经开了、`PAID` 已写入未提交，此时
    `UPDATE inventory` 失败 → 整笔回滚 → 订单停在 `PAYING`。

    返回一个 `calls` 计数器，用例可以据此断言「第一次失败、第二次成功」。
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


@pytest_asyncio.fixture
async def two_sku_order(api, catalog, buyers, factory):
    """含两个 SKU 的订单：`(order_no, first_sku, second_sku, token, snapshot)`。

    `_price_items` 按 `sku_id` 的字符串升序处理，所以「第一个成功、第二个
    失败」可以稳定构造——把失败目标指向字符串更大的那个即可。

    `snapshot` 是**下单之后**的库存三元组。不能在这里写死 `(98, 2, 0)`：
    哪个 SKU 排在前面取决于随机生成的 UUID，写死数字的断言会有一半概率
    指向另一个 SKU（100 件 vs 10 件），表现为「单独跑通过、全量跑失败」。
    """
    sku_a, product_id = catalog
    _, token = buyers[0]

    async with factory() as session:
        sku_b = Sku(product_id=product_id, spec="另一款", price=Decimal("49.00"))
        session.add(sku_b)
        await session.flush()
        await init_stock(session, sku_b.id, 10)
        await session.commit()
        sku_b_id = sku_b.id

    first, second = sorted((sku_a, sku_b_id), key=str)

    response = await api.post(
        "/api/v1/orders",
        json={
            "items": [
                {"sku_id": str(first), "qty": 2},
                {"sku_id": str(second), "qty": 1},
            ]
        },
        headers=pay_headers(token),
    )
    assert response.status_code == 201, response.text

    snapshot = {
        "first": await stock(factory, first),
        "second": await stock(factory, second),
    }
    return response.json()["order_no"], first, second, token, snapshot


# ── 小工具 ─────────────────────────────────────────────────────────────────


async def create_order(api, sku_id, token, qty: int = 3) -> str:
    response = await api.post(
        "/api/v1/orders", json=body(sku_id, qty), headers=pay_headers(token)
    )
    assert response.status_code == 201, response.text
    return response.json()["order_no"]


async def pay(api, order_no: str, token: str):
    return await api.post(f"/api/v1/orders/{order_no}/pay", headers=auth(token))


async def callback(api, order_no: str, *, signature: str | None = None):
    return await api.post(
        f"/api/v1/orders/{order_no}/pay/callback",
        headers={"X-Payment-Signature": signature or settings.payment_callback_secret},
    )


async def run_close_expired(factory) -> list[str]:
    """T12 的 `close_expired` 的等价物：扫 `RESERVED` 且已过期，逐单关单。

    T11 里还没有这个任务（T12 才写），但验收④ 要求证明「支付成功后它不会
    把订单回退」。这里用**和 T12 完全相同的扫描条件 + 关单逻辑**跑一遍；
    等 T12 真的落地时，它验证的就是同一件事。
    """
    async with factory() as session:
        candidates = list(
            (
                await session.scalars(
                    select(Order.order_no).where(
                        Order.state == OrderState.RESERVED,
                        Order.expire_at < func.now(3),
                    )
                )
            ).all()
        )

    closed: list[str] = []
    for order_no in candidates:
        async with factory() as session:
            order = await session.get(Order, order_no)
            if order is not None and await release_order(
                session, order, to_state=OrderState.CANCELLED
            ):
                await session.commit()
                closed.append(order_no)
            else:
                await session.rollback()
    return closed


# ── 验收① 支付成功 ─────────────────────────────────────────────────────────


class TestPaySuccess:
    async def test_reserved_order_becomes_paid_and_stock_moves_to_sold(
        self, api, catalog, buyers, factory
    ):
        sku_id, _ = catalog
        user_id, token = buyers[0]
        order_no = await create_order(api, sku_id, token, 3)
        assert await stock(factory, sku_id) == (97, 3, 0)

        response = await pay(api, order_no, token)

        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["state"] == "PAID"
        # 结算成功必须留下时间戳，否则「已支付」这件事在表里查不到
        assert payload["paid_at"] is not None
        assert payload["pay_deadline"] is not None

        # 库存：reserved 3→0，sold 0→3，available 不变
        assert await stock(factory, sku_id) == (97, 0, 3)
        assert (await order_row(factory, order_no))["state"] == "PAID"

    async def test_pay_deadline_is_ninety_seconds_ahead(
        self, api, catalog, buyers
    ):
        """§5.2 的硬约束：`pay_deadline` 必须显著小于 `expire_at`(15 分钟)。"""
        sku_id, _ = catalog
        _, token = buyers[0]
        order_no = await create_order(api, sku_id, token, 1)

        response = await pay(api, order_no, token)
        payload = response.json()
        deadline = datetime.fromisoformat(payload["pay_deadline"])
        expire_at = datetime.fromisoformat(payload["expire_at"])

        expected = datetime.now() + PAY_DEADLINE
        assert abs((deadline - expected).total_seconds()) < 10
        assert deadline < expire_at, "支付死线不能晚于订单过期，否则释放库存时还在支付"

    async def test_settlement_does_not_touch_projection(
        self, api, catalog, buyers, projection, redis_client
    ):
        """`reserved → sold` 不改 `available`，投影就不该动（§4.5）。

        在这里顺手 DECRBY 会让闸门低估库存，把有货的 SKU 误拒——正是
        投影不变式 ④（`Redis >= MySQL.available`）要防的方向。
        """
        sku_id, _ = catalog
        _, token = buyers[0]
        await projection.rebuild(sku_id)
        order_no = await create_order(api, sku_id, token, 3)
        assert await redis_client.get(stock_key(sku_id)) == "97"

        await pay(api, order_no, token)

        assert await redis_client.get(stock_key(sku_id)) == "97"

    async def test_invariants_hold_after_payment(self, api, catalog, buyers, factory):
        """①②③ 全部成立——支付是本项目唯一会同时动两张表的写路径。"""
        sku_id, _ = catalog
        _, token = buyers[0]
        order_no = await create_order(api, sku_id, token, 4)

        await pay(api, order_no, token)

        async with factory() as session:
            await assert_invariants(session)


# ── 验收② PAYING 互斥 ──────────────────────────────────────────────────────


class TestPayingIsExclusive:
    async def test_second_pay_while_paying_is_409(
        self, api, catalog, buyers, factory, break_settlement
    ):
        sku_id, _ = catalog
        _, token = buyers[0]
        order_no = await create_order(api, sku_id, token, 2)

        # 第一次结算失败 → 订单停在 PAYING（真实存在的一段，不是理论上的）
        first = await pay(api, order_no, token)
        assert first.status_code == 202, first.text
        assert first.json()["state"] == "PAYING"

        second = await pay(api, order_no, token)

        assert second.status_code == 409, second.text
        error = second.json()["error"]
        assert error["code"] == "PAYMENT_IN_PROGRESS"
        # 库存仍在「占用」状态：PAYING 属于不变式 ② 的 RESERVED 集合
        assert await stock(factory, sku_id) == (98, 2, 0)

    async def test_cancelled_order_cannot_be_paid(self, api, catalog, buyers, factory):
        sku_id, _ = catalog
        _, token = buyers[0]
        order_no = await create_order(api, sku_id, token, 1)

        async with factory() as session:
            order = await session.get(Order, order_no)
            assert await release_order(session, order, to_state=OrderState.CANCELLED)
            await session.commit()

        response = await pay(api, order_no, token)

        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "ORDER_NOT_PAYABLE"
        # 已取消的订单不能再被扣一次库存（取消已把 1 件归还）
        assert await stock(factory, sku_id) == (100, 0, 0)


# ── 验收③ 过期 ─────────────────────────────────────────────────────────────


class TestExpiry:
    async def test_expired_order_is_rejected_and_stays_reserved(
        self, api, catalog, buyers, factory
    ):
        sku_id, _ = catalog
        _, token = buyers[0]
        order_no = await create_order(api, sku_id, token, 3)
        await expire_order(factory, order_no)

        response = await pay(api, order_no, token)

        assert response.status_code == 409, response.text
        error = response.json()["error"]
        assert error["code"] == "ORDER_EXPIRED"
        assert error["details"]["expire_at"]

        # 状态**不变**：过期订单的关闭是 close_expired 的职责（T12），
        # 支付接口顺手改状态会和它抢同一行
        assert (await order_row(factory, order_no))["state"] == "RESERVED"
        assert await stock(factory, sku_id) == (97, 3, 0)


# ── 验收④ 支付后不回退 ─────────────────────────────────────────────────────


class TestNoRollbackAfterPaid:
    async def test_close_expired_does_not_touch_paid_order(
        self, api, catalog, buyers, factory
    ):
        sku_id, _ = catalog
        _, token = buyers[0]
        order_no = await create_order(api, sku_id, token, 3)
        assert (await pay(api, order_no, token)).status_code == 200

        # 构造「支付完成时刻恰好越过 expire_at」——真实场景里 close_expired
        # 与支付回调并发时就是这样
        await expire_order(factory, order_no)

        closed = await run_close_expired(factory)
        assert closed == [], "已支付的订单不能被超时任务扫到"
        assert (await order_row(factory, order_no))["state"] == "PAID"
        assert await stock(factory, sku_id) == (97, 0, 3)

    async def test_release_is_a_noop_even_if_called_directly(
        self, api, catalog, buyers, factory
    ):
        """第二道防线：即使有人绕过扫描条件，`PAID` 也迁不到 `CANCELLED`。

        扫描条件（`state='RESERVED'`）是第一道，`transition` 的
        `WHERE state='RESERVED'` 是第二道。两道都测，是因为**只有第二道
        同时保护了 T12 的取消接口**——用户点取消时也可能撞上支付完成。
        """
        sku_id, _ = catalog
        _, token = buyers[0]
        order_no = await create_order(api, sku_id, token, 2)
        assert (await pay(api, order_no, token)).status_code == 200

        async with factory() as session:
            order = await session.get(Order, order_no)
            assert (
                await release_order(session, order, to_state=OrderState.CANCELLED)
                is False
            )

        assert await stock(factory, sku_id) == (98, 0, 2)


# ── 验收⑤ 404 ──────────────────────────────────────────────────────────────


class TestNotFound:
    async def test_unknown_order_is_404(self, api, catalog, buyers):
        _, token = buyers[0]
        response = await pay(api, uuid.uuid4().hex[:24], token)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "NOT_FOUND"

    async def test_other_users_order_is_404(self, api, catalog, buyers, factory):
        """和 `GET /orders/{no}` 一致：403 会泄露订单号的存在性。"""
        sku_id, _ = catalog
        (_, token_a), (_, token_b) = buyers
        order_no = await create_order(api, sku_id, token_a, 1)

        response = await pay(api, order_no, token_b)

        assert response.status_code == 404, response.text
        # 别人的支付尝试不能动这笔订单
        assert (await order_row(factory, order_no))["state"] == "RESERVED"
        assert await stock(factory, sku_id) == (99, 1, 0)


# ── 验收⑥ 结算失败与重试收敛 ───────────────────────────────────────────────


class TestSettlementFailure:
    async def test_failure_keeps_paying_then_callback_succeeds(
        self, api, catalog, buyers, factory, break_settlement
    ):
        sku_id, _ = catalog
        _, token = buyers[0]
        order_no = await create_order(api, sku_id, token, 3)

        first = await pay(api, order_no, token)

        # 202 而不是 5xx：网关侧可能已扣款，不能让客户端以为「支付失败」
        assert first.status_code == 202, first.text
        assert first.json()["state"] == "PAYING"
        # **没有**出现「PAID 但库存没结算」
        assert (await order_row(factory, order_no))["state"] == "PAYING"
        assert (await order_row(factory, order_no))["paid_at"] is None
        assert await stock(factory, sku_id) == (97, 3, 0)

        # 重投一次回调 → 收敛
        retried = await callback(api, order_no)

        assert retried.status_code == 200, retried.text
        assert retried.json()["state"] == "PAID"
        assert await stock(factory, sku_id) == (97, 0, 3)
        assert break_settlement["calls"] >= 2

    async def test_partial_settlement_rolls_back_all_skus(
        self, api, two_sku_order, factory, break_settlement
    ):
        """两个 SKU 时，第二个失败 → 第一个的 `reserved` 也必须还原。

        「同一事务」的可执行定义就是这个：不存在「A 已结算、B 没结算」的
        中间态。拆成两条 UPDATE 各自提交会在这里露馅。
        """
        order_no, first_sku, second_sku, token, snapshot = two_sku_order
        # 让排在后面的那个失败，确保「前一个已经写过」再回滚
        break_settlement["target"] = second_sku

        response = await pay(api, order_no, token)

        assert response.status_code == 202, response.text
        # 两个 SKU 都必须回到「下单之后」的数字：第一个的 `reserved → sold`
        # 也该被回滚掉，否则就是「A 已结算、B 没结算」
        assert await stock(factory, first_sku) == snapshot["first"]
        assert await stock(factory, second_sku) == snapshot["second"]
        assert (await order_row(factory, order_no))["state"] == "PAYING"

    async def test_repeated_callback_is_idempotent(self, api, catalog, buyers, factory):
        sku_id, _ = catalog
        _, token = buyers[0]
        order_no = await create_order(api, sku_id, token, 3)
        assert (await pay(api, order_no, token)).status_code == 200

        for _ in range(3):
            again = await callback(api, order_no)
            assert again.status_code == 200, again.text
            assert again.json()["state"] == "PAID"

        # 库存只结算一次：重复回调若再加一次 sold，这里会是 6
        assert await stock(factory, sku_id) == (97, 0, 3)

    async def test_callback_requires_valid_signature(
        self, api, catalog, buyers, factory
    ):
        sku_id, _ = catalog
        _, token = buyers[0]
        order_no = await create_order(api, sku_id, token, 1)

        forged = await callback(api, order_no, signature="not-the-secret")
        assert forged.status_code == 401, forged.text
        assert forged.json()["error"]["code"] == "INVALID_SIGNATURE"

        # 伪签名的请求不能推进状态
        assert (await order_row(factory, order_no))["state"] == "RESERVED"
        assert await stock(factory, sku_id) == (99, 1, 0)

    async def test_callback_without_signature_is_422(self, api, catalog, buyers):
        sku_id, _ = catalog
        _, token = buyers[0]
        order_no = await create_order(api, sku_id, token, 1)

        response = await api.post(f"/api/v1/orders/{order_no}/pay/callback")
        assert response.status_code == 422
