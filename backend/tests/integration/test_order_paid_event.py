"""支付成功事件与订单同事务（M1-6）。

断言两件事：结算成功才入队；结算失败/重复回调不产生重复事件。
"""

from sqlalchemy import func, select

from app.config import settings
from app.models.order import Order, OrderState
from app.models.outbox import Outbox
from tests.integration.helpers import create_order, pay


async def _outbox_rows(factory) -> list[Outbox]:
    async with factory() as session:
        return list((await session.scalars(select(Outbox))).all())


async def test_paid_order_enqueues_order_paid_event(
    api, catalog, buyers, factory
) -> None:
    sku_id, _ = catalog
    _, token = buyers[0]
    order_no = await create_order(api, sku_id, token, 2)

    response = await pay(api, order_no, token)
    assert response.status_code == 200, response.text

    rows = await _outbox_rows(factory)
    assert len(rows) == 1
    row = rows[0]
    assert row.event_type == "order.paid"
    assert row.event_version == 1
    assert row.aggregate_type == "order"
    assert row.aggregate_id == order_no
    assert row.payload["order_no"] == order_no
    assert row.payload["amount_total"] == "198.00"
    assert row.payload["items"] == [{"sku_id": str(sku_id), "qty": 2, "price": "99.00"}]
    assert row.sent_at is None  # 还没 relay


async def test_callback_replay_does_not_duplicate_event(
    api, catalog, buyers, factory
) -> None:
    sku_id, _ = catalog
    _, token = buyers[0]
    order_no = await create_order(api, sku_id, token, 1)
    assert (await pay(api, order_no, token)).status_code == 200

    # 网关重复投递：settle 看到 PAID 直接返回，不再入队
    replay = await api.post(
        f"/api/v1/orders/{order_no}/pay/callback",
        headers={"X-Payment-Signature": settings.payment_callback_secret},
    )
    assert replay.status_code == 200, replay.text

    rows = await _outbox_rows(factory)
    assert len(rows) == 1, "重复回调不应该产生第二条事件"


async def test_failed_settlement_does_not_enqueue_event(
    api, catalog, buyers, factory, break_settlement
) -> None:
    """结算失败 → 订单留在 PAYING、事件也不存在；两者同生共死。"""
    sku_id, _ = catalog
    _, token = buyers[0]
    order_no = await create_order(api, sku_id, token, 2)

    response = await pay(api, order_no, token)
    assert response.status_code == 202, response.text

    async with factory() as session:
        state = await session.scalar(
            select(Order.state).where(Order.order_no == order_no)
        )
    assert state is OrderState.PAYING
    assert await _outbox_rows(factory) == []


async def test_outbox_has_one_event_per_order(factory, api, catalog, buyers) -> None:
    sku_id, _ = catalog
    _, token = buyers[0]
    order_no = await create_order(api, sku_id, token, 1)
    assert (await pay(api, order_no, token)).status_code == 200

    async with factory() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(Outbox)
            .where(Outbox.aggregate_id == order_no)
        )
    assert count == 1
