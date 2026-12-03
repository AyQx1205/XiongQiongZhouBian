"""集成测试的小工具。

夹具放 `conftest.py`（pytest 自动发现），普通函数放这里。把它们写成夹具
会让每个用例都被强制注入一个用不到的参数，反而更难读。
"""

import uuid

from sqlalchemy import text


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def body(sku_id: uuid.UUID, qty: int = 3) -> dict:
    return {"items": [{"sku_id": str(sku_id), "qty": qty}]}


def pay_headers(token: str, **extra: str) -> dict[str, str]:
    """下单请求头：鉴权 + 幂等键。"""
    return {**auth(token), "Idempotency-Key": uuid.uuid4().hex, **extra}


async def create_order(api, sku_id: uuid.UUID, token: str, qty: int = 3) -> str:
    """下单并返回订单号。断言 201——下单失败的话后面的断言都没意义。"""
    response = await api.post(
        "/api/v1/orders", json=body(sku_id, qty), headers=pay_headers(token)
    )
    assert response.status_code == 201, response.text
    return response.json()["order_no"]


async def pay(api, order_no: str, token: str):
    return await api.post(f"/api/v1/orders/{order_no}/pay", headers=auth(token))


async def cancel(api, order_no: str, token: str):
    return await api.post(f"/api/v1/orders/{order_no}/cancel", headers=auth(token))


async def stock(factory, sku_id: uuid.UUID) -> tuple[int, int, int]:
    """`(available, reserved, sold)`，直接读表。

    不走 ORM：这几条断言要看的正是**表里的真实数字**，从 identity map 里
    取到的对象可能带着未 flush 的期望值。
    """
    async with factory() as session:
        row = (
            await session.execute(
                text(
                    "SELECT available, reserved, sold FROM inventory "
                    "WHERE sku_id = :sid"
                ),
                {"sid": sku_id.hex},
            )
        ).one()
        return int(row[0]), int(row[1]), int(row[2])


async def order_states(factory, user_id: uuid.UUID) -> list[str]:
    async with factory() as session:
        rows = (
            await session.execute(
                text("SELECT state FROM orders WHERE user_id = :uid"),
                {"uid": user_id.hex},
            )
        ).all()
        return [row[0] for row in rows]


async def order_row(factory, order_no: str) -> dict:
    async with factory() as session:
        row = (
            await session.execute(
                text(
                    "SELECT state, pay_deadline, paid_at, expire_at FROM orders "
                    "WHERE order_no = :no"
                ),
                {"no": order_no},
            )
        ).one()
        return {
            "state": row[0],
            "pay_deadline": row[1],
            "paid_at": row[2],
            "expire_at": row[3],
        }


async def expire_order(factory, order_no: str, *, minutes: int = 1) -> None:
    """把订单的 `expire_at` 推到过去，用来构造「已经超时未支付」。

    直接改表而不是等 15 分钟：用例里没有时间旅行的余地，而 `expire_at`
    是 `close_expired` 唯一的扫描条件。
    """
    async with factory() as session:
        await session.execute(
            text(
                "UPDATE orders SET expire_at = NOW(3) - INTERVAL :m MINUTE "
                "WHERE order_no = :no"
            ),
            {"m": minutes, "no": order_no},
        )
        await session.commit()


async def backdate_pay_deadline(factory, order_no: str, *, seconds: int = 5) -> None:
    """把 `pay_deadline` 推到过去，构造「支付死线已过但订单还停在 PAYING」。

    这个状态在真实系统里很常见：结算事务失败回滚，订单留在 `PAYING`，
    等 `pay_timeout` 来救。用例不等 90 秒，直接改表——`pay_deadline` 是
    `pay_timeout` 唯一的扫描条件。
    """
    async with factory() as session:
        await session.execute(
            text(
                "UPDATE orders SET pay_deadline = NOW(3) - INTERVAL :s SECOND "
                "WHERE order_no = :no"
            ),
            {"s": seconds, "no": order_no},
        )
        await session.commit()
