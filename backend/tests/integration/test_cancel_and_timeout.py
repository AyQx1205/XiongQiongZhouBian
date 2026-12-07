"""取消 + 超时关单 + 支付超时（T12）。

三个入口，一条共同的底线：**库存只能还一次**。

| 入口 | 触发者 | 状态迁移 |
|---|---|---|
| `POST /orders/{no}/cancel` | 用户 | `RESERVED → CANCELLED` + 归还 |
| `close_expired` | beat，10s | `RESERVED → CANCELLED` + 归还 |
| `pay_timeout` | beat，10s | 成功→重试结算；失败→`RESERVED`；无终态→`PAYING` |

**重复归还不会触发守恒 CHECK**：`available + reserved + sold = total` 仍然
成立，只是 `total` 被悄悄吹大、`sold` 与已支付订单对不上。所以「重复取消」
「beat 跑两次」必须单独验，不能只跑一遍主流程就认为对了——这类错误在
主流程里永远看不见。

`pay_timeout` 的两个分支都要测：只测「成功 → 重试结算」的话，那段
「失败 → 退回 RESERVED」的代码就是死的，而它恰好是会丢钱的那一段。
"""

from datetime import datetime, timedelta

import pytest_asyncio
from sqlalchemy import text

from app.models.order import Order, OrderState
from app.services.payment import PaymentGateway, PaymentStatus
from app.services.projection import stock_key
from app.tasks.close_expired import close_expired, pay_timeout
from tests.integration.helpers import (
    backdate_pay_deadline,
    cancel,
    create_order,
    expire_order,
    order_row,
    pay,
    stock,
)
from tests.invariants import assert_invariants

# ── 夹具 ───────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def paying_order(api, catalog, buyers, factory, break_settlement):
    """停在 `PAYING` 的订单：`(order_no, sku_id, token)`。

    造法是**让第一次结算失败**，而不是手工把 state 写成 PAYING——真实
    系统里这个状态的成因就是结算事务回滚，手工造出来的状态会缺少
    「pay_deadline 已写、库存仍占用」这些细节。
    """
    sku_id, _ = catalog
    _, token = buyers[0]
    order_no = await create_order(api, sku_id, token, 2)

    response = await pay(api, order_no, token)

    assert response.status_code == 202, response.text
    assert (await order_row(factory, order_no))["state"] == "PAYING"
    return order_no, sku_id, token


class _FailingGateway(PaymentGateway):
    """网关明确说「这笔没付成」。"""

    async def query(self, payment_id: str) -> PaymentStatus:
        return PaymentStatus.FAILED


class _BrokenGateway(PaymentGateway):
    """网关连不上——既不知道扣没扣，也不能当失败处理。"""

    async def query(self, payment_id: str) -> PaymentStatus:
        raise ConnectionError("gateway unreachable")


class _PendingGateway(PaymentGateway):
    """网关说「还没有终态」（用户在输密码、银行在清算）。"""

    async def query(self, payment_id: str) -> PaymentStatus:
        return PaymentStatus.PENDING


async def run_closer(factory, projection=None) -> list[str]:
    return await close_expired(factory=factory, projection=projection)


# ── 验收① 用户取消 ─────────────────────────────────────────────────────────


class TestCancelOrder:
    async def test_reserved_order_is_cancelled_and_stock_returned(
        self, api, catalog, buyers, factory
    ):
        sku_id, _ = catalog
        _, token = buyers[0]
        order_no = await create_order(api, sku_id, token, 3)
        assert await stock(factory, sku_id) == (97, 3, 0)

        response = await cancel(api, order_no, token)

        assert response.status_code == 200, response.text
        assert response.json()["state"] == "CANCELLED"
        assert await stock(factory, sku_id) == (100, 0, 0)
        assert (await order_row(factory, order_no))["state"] == "CANCELLED"

    async def test_cancel_updates_projection(
        self, api, catalog, buyers, projection, redis_client
    ):
        """归还库存让 `available` **变大**，投影必须跟着加。

        不更新就会出现 `Redis < MySQL.available`，直接破坏不变式 ④，
        闸门开始误拒有货的 SKU——「取消的人越多，剩下的货越卖不出去」。
        """
        sku_id, _ = catalog
        _, token = buyers[0]
        await projection.rebuild(sku_id)
        order_no = await create_order(api, sku_id, token, 3)
        assert await redis_client.get(stock_key(sku_id)) == "97"

        await cancel(api, order_no, token)

        assert await redis_client.get(stock_key(sku_id)) == "100"

    async def test_cancel_keeps_invariants(self, api, catalog, buyers, factory):
        sku_id, _ = catalog
        _, token = buyers[0]
        order_no = await create_order(api, sku_id, token, 4)

        await cancel(api, order_no, token)

        async with factory() as session:
            await assert_invariants(session)


# ── 验收② PAYING 不可取消 ──────────────────────────────────────────────────


class TestCancelWhilePaying:
    async def test_paying_order_cannot_be_cancelled(self, api, paying_order, factory):
        order_no, sku_id, token = paying_order

        response = await cancel(api, order_no, token)

        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "PAYMENT_IN_PROGRESS"
        # 订单与库存都不能动：PAYING 的库存仍属于「占用」
        assert (await order_row(factory, order_no))["state"] == "PAYING"
        assert await stock(factory, sku_id) == (98, 2, 0)


# ── 验收④ 重复取消幂等 ─────────────────────────────────────────────────────


class TestCancelIdempotency:
    async def test_repeated_cancel_returns_200_and_releases_once(
        self, api, catalog, buyers, factory
    ):
        sku_id, _ = catalog
        _, token = buyers[0]
        order_no = await create_order(api, sku_id, token, 3)

        first = await cancel(api, order_no, token)
        second = await cancel(api, order_no, token)
        third = await cancel(api, order_no, token)

        # 重试和连点都不该看到 409：那不是客户端的错
        assert [first.status_code, second.status_code, third.status_code] == [
            200,
            200,
            200,
        ]
        assert third.json()["state"] == "CANCELLED"
        # **只还一次**。还两次会让 total 从 100 变成 103，而守恒 CHECK 不报错
        assert await stock(factory, sku_id) == (100, 0, 0)

    async def test_paid_order_cannot_be_cancelled(self, api, catalog, buyers, factory):
        sku_id, _ = catalog
        _, token = buyers[0]
        order_no = await create_order(api, sku_id, token, 2)
        assert (await pay(api, order_no, token)).status_code == 200

        response = await cancel(api, order_no, token)

        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "ORDER_NOT_CANCELLABLE"
        assert await stock(factory, sku_id) == (98, 0, 2)

    async def test_other_users_order_is_404(self, api, catalog, buyers, factory):
        sku_id, _ = catalog
        (_, token_a), (_, token_b) = buyers
        order_no = await create_order(api, sku_id, token_a, 1)

        response = await cancel(api, order_no, token_b)

        assert response.status_code == 404, response.text
        assert (await order_row(factory, order_no))["state"] == "RESERVED"


# ── 验收③ 超时自动关单 ─────────────────────────────────────────────────────


class TestCloseExpired:
    async def test_expired_order_is_closed_and_stock_returned(
        self, api, catalog, buyers, factory, projection
    ):
        sku_id, _ = catalog
        _, token = buyers[0]
        order_no = await create_order(api, sku_id, token, 3)
        await expire_order(factory, order_no)

        closed = await run_closer(factory, projection)

        assert closed == [order_no]
        assert (await order_row(factory, order_no))["state"] == "CANCELLED"
        assert await stock(factory, sku_id) == (100, 0, 0)

    async def test_close_expired_updates_projection(
        self, api, catalog, buyers, factory, projection, redis_client
    ):
        sku_id, _ = catalog
        _, token = buyers[0]
        await projection.rebuild(sku_id)
        order_no = await create_order(api, sku_id, token, 3)
        await expire_order(factory, order_no)

        await run_closer(factory, projection)

        assert await redis_client.get(stock_key(sku_id)) == "100"

    async def test_non_expired_order_is_untouched(
        self, api, catalog, buyers, factory, projection
    ):
        sku_id, _ = catalog
        _, token = buyers[0]
        order_no = await create_order(api, sku_id, token, 3)

        closed = await run_closer(factory, projection)

        assert closed == []
        assert (await order_row(factory, order_no))["state"] == "RESERVED"
        assert await stock(factory, sku_id) == (97, 3, 0)

    async def test_paying_order_is_not_swept(
        self, api, paying_order, factory, projection
    ):
        """`PAYING` 不在扫描范围（§8）：支付中的订单被关掉 = 钱扣了单没了。"""
        order_no, sku_id, _ = paying_order
        await expire_order(factory, order_no)

        closed = await run_closer(factory, projection)

        assert closed == []
        assert (await order_row(factory, order_no))["state"] == "PAYING"
        assert await stock(factory, sku_id) == (98, 2, 0)

    async def test_paid_order_is_not_swept(
        self, api, catalog, buyers, factory, projection
    ):
        sku_id, _ = catalog
        _, token = buyers[0]
        order_no = await create_order(api, sku_id, token, 3)
        assert (await pay(api, order_no, token)).status_code == 200
        await expire_order(factory, order_no)

        closed = await run_closer(factory, projection)

        assert closed == []
        assert (await order_row(factory, order_no))["state"] == "PAID"
        assert await stock(factory, sku_id) == (97, 0, 3)

    async def test_closes_a_whole_batch(
        self, api, catalog, buyers, factory, projection
    ):
        """一批里每条独立事务：一条失败不该拖累其他条。"""
        sku_id, _ = catalog
        _, token = buyers[0]
        order_nos = []
        for _ in range(4):
            order_no = await create_order(api, sku_id, token, 1)
            await expire_order(factory, order_no)
            order_nos.append(order_no)

        closed = await run_closer(factory, projection)

        assert sorted(closed) == sorted(order_nos)
        assert await stock(factory, sku_id) == (100, 0, 0)


# ── 验收⑤ beat 跑两次不重复关单 ────────────────────────────────────────────


class TestCloseExpiredIdempotency:
    async def test_second_run_closes_nothing_and_releases_once(
        self, api, catalog, buyers, factory, projection
    ):
        sku_id, _ = catalog
        _, token = buyers[0]
        order_no = await create_order(api, sku_id, token, 3)
        await expire_order(factory, order_no)

        first = await run_closer(factory, projection)
        second = await run_closer(factory, projection)

        assert first == [order_no]
        assert second == [], "第二轮必须扫不到它——状态已经不是 RESERVED"
        assert await stock(factory, sku_id) == (100, 0, 0)

    async def test_two_workers_claiming_at_once_close_it_once(
        self, api, catalog, buyers, factory, projection
    ):
        """模拟两个 beat 同时触发：都认领到同一单，只有一个能迁移成功。

        `FOR UPDATE SKIP LOCKED` 让它们通常拿到不同的单，但抢到同一单
        （锁释放后）时也不是错误——条件更新会把第二个挡掉。这个用例
        验证的是「挡得住」，不是「抢不到」。
        """
        import asyncio

        sku_id, _ = catalog
        _, token = buyers[0]
        order_no = await create_order(api, sku_id, token, 2)
        await expire_order(factory, order_no)

        first, second = await asyncio.gather(
            run_closer(factory, projection),
            run_closer(factory, projection),
        )

        assert len(first) + len(second) == 1, "同一单只能被关一次"
        assert await stock(factory, sku_id) == (100, 0, 0)


# ── 验收⑥ 支付超时：重试结算 ───────────────────────────────────────────────


class TestPayTimeoutRetriesSettlement:
    async def test_gateway_success_settles_instead_of_reverting(
        self, api, paying_order, factory
    ):
        """§4.5 的核心：网关已成功但结算曾失败 → **重试结算**，不退回 RESERVED。

        退回就是「钱扣了、货退了」；而如果不推它，订单永远停在 `PAYING`，
        `close_expired` 和 `pay_timeout` 两边都扫不到它（前者只看 RESERVED）。
        """
        order_no, sku_id, _ = paying_order
        await backdate_pay_deadline(factory, order_no)
        assert await stock(factory, sku_id) == (98, 2, 0)

        result = await pay_timeout(factory=factory)

        assert result["settled"] == 1
        assert result["reverted"] == 0
        assert (await order_row(factory, order_no))["state"] == "PAID"
        assert await stock(factory, sku_id) == (98, 0, 2)

    async def test_retry_keeps_invariants(self, api, paying_order, factory):
        order_no, _, _ = paying_order
        await backdate_pay_deadline(factory, order_no)

        await pay_timeout(factory=factory)

        async with factory() as session:
            await assert_invariants(session)


# ── 支付超时的另外两个分支 ─────────────────────────────────────────────────


class TestPayTimeoutRevertsOrWaits:
    async def test_gateway_failure_reverts_to_reserved(
        self, api, paying_order, factory
    ):
        order_no, sku_id, token = paying_order
        await backdate_pay_deadline(factory, order_no)

        result = await pay_timeout(factory=factory, gateway=_FailingGateway())

        assert result["reverted"] == 1
        row = await order_row(factory, order_no)
        assert row["state"] == "RESERVED"
        # 死线要清掉：留着旧值会让下一轮扫描立刻又扫到它
        assert row["pay_deadline"] is None
        # 库存不动：退回 RESERVED 只是「还能再试一次支付」，不是归还
        assert await stock(factory, sku_id) == (98, 2, 0)

        # 退回之后用户可以重新发起支付，也可以取消
        assert (await pay(api, order_no, token)).status_code == 200
        assert (await order_row(factory, order_no))["state"] == "PAID"

    async def test_pending_status_keeps_paying(
        self, api, paying_order, factory
    ):
        """`PENDING` 不是失败：保持 `PAYING`，既不放库存也不关单。

        用户可能正在付款，退回 `RESERVED` 会让库存被别人买走，等他扣款
        成功时订单已经不可结算——「钱已扣、单已关」。宁可多等一轮。
        """
        order_no, sku_id, _ = paying_order
        await backdate_pay_deadline(factory, order_no)

        result = await pay_timeout(factory=factory, gateway=_PendingGateway())

        assert result["pending"] == 1
        assert result["reverted"] == 0
        row = await order_row(factory, order_no)
        assert row["state"] == "PAYING"
        # 死线保留：它是排查「卡了多久」的线索
        assert row["pay_deadline"] is not None
        assert await stock(factory, sku_id) == (98, 2, 0)

    async def test_gateway_unreachable_keeps_paying(self, api, paying_order, factory):
        """网关连不上时**必须保持 PAYING**。

        这时既不知道钱扣没扣，退回 `RESERVED` 会让一笔已扣款的订单放出
        库存——宁可多等一轮，也不能在不确定时做不可逆的动作。
        """
        order_no, sku_id, _ = paying_order
        await backdate_pay_deadline(factory, order_no)

        result = await pay_timeout(factory=factory, gateway=_BrokenGateway())

        assert result["failed"] == 1
        assert (await order_row(factory, order_no))["state"] == "PAYING"
        assert await stock(factory, sku_id) == (98, 2, 0)

    async def test_non_overdue_paying_order_is_untouched(
        self, api, paying_order, factory
    ):
        """死线还没到（90 秒内），不该被提前处理。"""
        order_no, _, _ = paying_order

        result = await pay_timeout(factory=factory)

        assert result["claimed"] == 0
        assert (await order_row(factory, order_no))["state"] == "PAYING"


# ── 扫描条件本身 ───────────────────────────────────────────────────────────


class TestScanConditions:
    async def test_scan_uses_the_right_index(self, api, catalog, buyers, factory):
        """扫描条件与 `idx_state_expire` 对齐，且走索引而不是全表扫。

        **为什么必须灌够数据**：只造一两行时，`idx_state_expire` 和
        `idx_state_paydeadline` 的成本对优化器来说一样（都是
        `state='RESERVED'` 的 ref 访问 + 覆盖索引），它会随便挑一个。
        挑中 `idx_state_paydeadline` 时 `expire_at` 只能回表过滤——数据量
        一大就等于扫全部待支付订单。灌 800 条未过期的之后，两个索引的
        选择性才拉开差距，优化器的选择才有意义。

        这条不是性能测试（T10 已实测 10 万行），而是防止有人在 WHERE 里
        加了反向条件——索引还在，结果全错。
        """
        from decimal import Decimal

        from sqlalchemy import insert

        sku_id, _ = catalog
        user_id, token = buyers[0]
        order_no = await create_order(api, sku_id, token, 1)
        await expire_order(factory, order_no)

        now = datetime.now()
        filler = [
            {
                "order_no": f"T{index:023d}",
                "user_id": user_id,
                "state": OrderState.RESERVED,
                "amount_total": Decimal("1.00"),
                "expire_at": now + timedelta(minutes=10),
            }
            for index in range(800)
        ]
        async with factory() as session:
            await session.execute(insert(Order), filler)
            await session.commit()

        async with factory() as session:
            plan = (
                await session.execute(
                    text(
                        "EXPLAIN SELECT order_no FROM orders "
                        "WHERE state = 'RESERVED' AND expire_at < NOW(3)"
                    )
                )
            ).all()

        # EXPLAIN 的列序：id, select_type, table, partitions, type,
        # possible_keys, key, key_len, ref, rows, filtered, Extra
        row = plan[0]
        access_type, possible_keys, chosen = row[4], row[5], row[6]
        assert access_type != "ALL", f"扫描退化成全表扫：{plan}"
        assert "idx_state_expire" in (possible_keys or ""), plan
        assert chosen == "idx_state_expire", f"优化器没选预期索引：{plan}"
