"""T07 验收：库存守恒、预占事务、幂等、状态机。

用独立 session（不是 conftest 的 `db_session`）：`reserve()` 在拒绝路径上
需要 `rollback` + 新事务提交 `REJECTED` 订单，共享的测试 session 会把整个
用例的事务搅乱。
"""

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.core.exceptions import BadRequestError, NotFoundError
from app.models.order import OrderState
from app.models.product import Sku
from app.services.inventory import (
    StockResult,
    get_stock,
    init_stock,
    release_stock,
    reserve_stock,
    settle_stock,
)
from app.services.order import (
    InvalidTransition,
    OrderService,
)
from tests.invariants import invariant_diffs


class TestInventoryConstraint:
    async def test_init_stock(self, trade):
        """验收⑧：初始化后 available=total，reserved/sold=0。"""
        factory, _, sku_id = trade
        async with factory() as session:
            stock = await get_stock(session, sku_id)
            assert stock.total == 100
            assert stock.available == 100
            assert (stock.reserved, stock.sold) == (0, 0)
            assert (await invariant_diffs(session))["①守恒"] == 0

    async def test_unbalanced_update_is_rejected_by_db(self, trade, db_engine):
        """验收②：绕过 service 直接改 `reserved`，必须被 CHECK 约束拒绝。

        这条用例的价值在于：它证明守恒不是「代码里记得维护」的约定，
        而是数据库层面的硬约束——将来任何新增的写入路径都逃不掉。
        """
        factory, _, sku_id = trade
        async with factory() as session:
            with pytest.raises(Exception) as exc_info:
                await session.execute(
                    text(
                        "UPDATE inventory SET reserved = reserved + 1 "
                        "WHERE sku_id = :sid"
                    ),
                    {"sid": sku_id.hex},
                )
                await session.flush()
            assert "ck_inventory_conservation" in str(exc_info.value) or "Check" in str(
                exc_info.value
            )
            await session.rollback()

    async def test_reserve_then_release_roundtrip(self, trade):
        factory, _, sku_id = trade
        async with factory() as session:
            assert await reserve_stock(session, sku_id, 30) is StockResult.OK
            stock = await get_stock(session, sku_id)
            assert (stock.available, stock.reserved) == (70, 30)

            assert await release_stock(session, sku_id, 30) is StockResult.OK
            stock = await get_stock(session, sku_id)
            assert (stock.available, stock.reserved) == (100, 0)
            await session.commit()

    async def test_settle_moves_reserved_to_sold(self, trade):
        factory, _, sku_id = trade
        async with factory() as session:
            await reserve_stock(session, sku_id, 10)
            assert await settle_stock(session, sku_id, 10) is StockResult.OK
            stock = await get_stock(session, sku_id)
            assert (stock.available, stock.reserved, stock.sold) == (90, 0, 10)
            await session.commit()

    async def test_over_reserve_returns_insufficient(self, trade):
        factory, _, sku_id = trade
        async with factory() as session:
            assert await reserve_stock(session, sku_id, 101) is StockResult.INSUFFICIENT
            stock = await get_stock(session, sku_id)
            # 失败时必须三字段全未变
            assert (stock.available, stock.reserved, stock.sold) == (100, 0, 0)
            await session.rollback()


class TestReserve:
    async def test_reserve_success_moves_stock(self, trade):
        """验收③：预占 5 件 → available-5 / reserved+5，不变式成立。"""
        factory, _, sku_id = trade
        async with factory() as session:
            service = OrderService(session)
            outcome = await service.reserve(
                user_id=uuid.uuid4(),
                items=[(sku_id, 5)],
                idem_key="key-1",
            )
            await session.commit()

            assert outcome.created is True
            order = outcome.order
            assert order.state is OrderState.RESERVED
            assert order.amount_total == Decimal("495.00")

            stock = await get_stock(session, sku_id)
            assert (stock.available, stock.reserved) == (95, 5)
            await self._assert_all_invariants(factory)

    async def test_reserve_insufficient_records_rejected(self, trade):
        """验收④：库存不足 → 落 REJECTED 订单，库存三字段未变。"""
        factory, _, sku_id = trade
        async with factory() as session:
            # 直接 `UPDATE SET available = 3` 会被守恒约束拒绝（这本身就是
            # 验收② 的证据）；重设库存必须走 init_stock，它同时改 total。
            await init_stock(session, sku_id, 3, allow_existing=True)
            await session.commit()

        async with factory() as session:
            service = OrderService(session)
            with pytest.raises(Exception) as exc_info:
                await service.reserve(
                    user_id=uuid.uuid4(), items=[(sku_id, 5)], idem_key="key-low"
                )
            assert (
                "不足" in str(exc_info.value)
                or "Insufficient" in type(exc_info.value).__name__
            )

        async with factory() as session:
            rejected = await session.scalar(
                text("SELECT COUNT(*) FROM orders WHERE state = 'REJECTED'")
            )
            assert rejected == 1, "库存不足必须留痕（§4.3）"

            stock = await get_stock(session, sku_id)
            assert (stock.available, stock.reserved, stock.sold) == (3, 0, 0)
            await self._assert_all_invariants(factory)

    async def test_idempotent_replay_returns_same_order(self, trade):
        """验收⑤：同一幂等键重复提交 → 原 order_no，库存只扣一次。"""
        factory, _, sku_id = trade
        user_id = uuid.uuid4()

        async with factory() as session:
            first = await OrderService(session).reserve(
                user_id=user_id, items=[(sku_id, 5)], idem_key="same-key"
            )
            await session.commit()
            first_no = first.order.order_no

        async with factory() as session:
            second = await OrderService(session).reserve(
                user_id=user_id, items=[(sku_id, 5)], idem_key="same-key"
            )
            assert second.created is False
            assert second.order.order_no == first_no
            await session.commit()

        async with factory() as session:
            stock = await get_stock(session, sku_id)
            assert stock.available == 95, "幂等重放不应该重复扣库存"
            total_orders = await session.scalar(text("SELECT COUNT(*) FROM orders"))
            assert total_orders == 1
            await self._assert_all_invariants(factory)

    async def test_multi_sku_partial_failure_rolls_back_all(self, trade):
        """多 SKU 时 A 够 B 不够 → A 也不能被扣（整体回滚）。"""
        factory, product_id, sku_a = trade
        async with factory() as session:
            sku_b = Sku(product_id=product_id, spec="缺货款", price=Decimal("199.00"))
            session.add(sku_b)
            await session.flush()
            await init_stock(session, sku_b.id, 1)
            sku_b_id = sku_b.id
            await session.commit()

        async with factory() as session:
            with pytest.raises(Exception):
                await OrderService(session).reserve(
                    user_id=uuid.uuid4(),
                    items=[(sku_a, 10), (sku_b_id, 2)],
                    idem_key="multi-key",
                )

        async with factory() as session:
            stock_a = await get_stock(session, sku_a)
            stock_b = await get_stock(session, sku_b_id)
            assert (stock_a.available, stock_a.reserved) == (100, 0), "A 的扣减没有回滚"
            assert (stock_b.available, stock_b.reserved) == (1, 0)
            await self._assert_all_invariants(factory)

    async def test_missing_inventory_is_not_rejected_order(self, trade):
        """未开售 SKU（无 inventory 行）→ 409，且不落 REJECTED。"""
        factory, product_id, _ = trade
        async with factory() as session:
            bare_sku = Sku(product_id=product_id, spec="未开售", price=Decimal("9.00"))
            session.add(bare_sku)
            await session.flush()
            bare_id = bare_sku.id
            await session.commit()

        async with factory() as session:
            with pytest.raises(NotFoundError):
                await OrderService(session).reserve(
                    user_id=uuid.uuid4(), items=[(bare_id, 1)], idem_key="bare-key"
                )

        async with factory() as session:
            rejected = await session.scalar(
                text("SELECT COUNT(*) FROM orders WHERE state = 'REJECTED'")
            )
            assert rejected == 0, "「没开售」不是「抢不到」，不应该记为 REJECTED"

    async def test_off_sale_product_cannot_be_ordered(self, trade):
        """T04 验收②：下架商品下单被拒。"""
        factory, product_id, sku_id = trade
        async with factory() as session:
            await session.execute(
                text("UPDATE products SET status = 'OFF_SALE' WHERE id = :pid"),
                {"pid": product_id.hex},
            )
            await session.commit()

        async with factory() as session:
            with pytest.raises(BadRequestError) as exc_info:
                await OrderService(session).reserve(
                    user_id=uuid.uuid4(), items=[(sku_id, 1)], idem_key="off-key"
                )
            assert exc_info.value.code == "PRODUCT_NOT_ON_SALE"

    async def test_empty_order_is_rejected(self, trade):
        factory, _, _ = trade
        async with factory() as session:
            with pytest.raises(BadRequestError):
                await OrderService(session).reserve(
                    user_id=uuid.uuid4(), items=[], idem_key="empty-key"
                )

    @staticmethod
    async def _assert_all_invariants(factory):
        async with factory() as session:
            diffs = await invariant_diffs(session)
            assert all(v == 0 for v in diffs.values()), f"不变式被破坏：{diffs}"


class TestTransition:
    async def test_legal_edge_succeeds(self, trade):
        factory, _, sku_id = trade
        async with factory() as session:
            outcome = await OrderService(session).reserve(
                user_id=uuid.uuid4(), items=[(sku_id, 1)], idem_key="t-key"
            )
            await session.commit()
            order_no = outcome.order.order_no

        async with factory() as session:
            service = OrderService(session)
            assert await service.transition(
                order_no, OrderState.RESERVED, OrderState.PAYING
            )
            await session.commit()

    async def test_paying_to_cancelled_raises(self, trade):
        """验收⑥：`PAYING → CANCELLED` 必须被拒绝。"""
        factory, _, sku_id = trade
        async with factory() as session:
            outcome = await OrderService(session).reserve(
                user_id=uuid.uuid4(), items=[(sku_id, 1)], idem_key="p-key"
            )
            await session.commit()
            order_no = outcome.order.order_no

        async with factory() as session:
            service = OrderService(session)
            await service.transition(order_no, OrderState.RESERVED, OrderState.PAYING)
            with pytest.raises(InvalidTransition):
                await service.transition(
                    order_no, OrderState.PAYING, OrderState.CANCELLED
                )
            await session.rollback()

    async def test_stale_from_state_returns_false(self, trade):
        """条件更新的核心语义：状态已变时返回 False，而不是「成功」。"""
        factory, _, sku_id = trade
        async with factory() as session:
            outcome = await OrderService(session).reserve(
                user_id=uuid.uuid4(), items=[(sku_id, 1)], idem_key="s-key"
            )
            await session.commit()
            order_no = outcome.order.order_no

        async with factory() as session:
            service = OrderService(session)
            # 实际状态是 RESERVED，用 CREATED 作为起点必然失败
            assert (
                await service.transition(
                    order_no, OrderState.CREATED, OrderState.RESERVED
                )
                is False
            )
            await session.rollback()
