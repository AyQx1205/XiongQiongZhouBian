"""生成订单压测数据（T10 验收⑥ 用）。

只往 `orders` / `order_items` 写，**不动 `inventory`**，所以状态只能取
「不参与库存守恒式」的那两种（§4.6）：

| 状态 | 不变式 ② | 不变式 ③ |
|---|---|---|
| `CANCELLED` / `REJECTED` | 不计入 | 不计入 |

如果这里灌 `PAID`，不变式 ③（`sold == SUM(PAID 的数量)`）立刻为假，
后续任何对账都会被这批假数据污染。要让 `PAID` 也成立就得同步把
`inventory.sold` 加上去——而 `inventory` 是压测要用的真实库存，
不能被灌水。索引性能与状态分布无关，所以选不破坏一致性的那两种。

用法：

```bash
python -m scripts.seed_orders --count 100000 --users 1000
```
"""

import argparse
import asyncio
import random
import time
import uuid
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.database import engine

ORDERS_SQL = text(
    """
    INSERT INTO orders
        (order_no, user_id, state, amount_total, expire_at, created_at, updated_at)
    VALUES
        (:order_no, :user_id, :state, :amount, :expire_at, :created_at, :created_at)
    """
)

ITEMS_SQL = text(
    """
    INSERT INTO order_items (order_no, sku_id, qty, price)
    VALUES (:order_no, :sku_id, :qty, :price)
    """
)

NEUTRAL_STATES = ("CANCELLED", "REJECTED")


def _hex(value) -> str:
    """统一成 CHAR(32) 的十六进制串。

    `orders.user_id` 是 SQLAlchemy `Uuid` 渲染出的 `CHAR(32)`，裸 SQL 读
    回来的是字符串而不是 `uuid.UUID`；而合成 id 走的是 UUID 对象。
    两种来源都要能落表，所以在这里统一。
    """
    return value.hex if isinstance(value, uuid.UUID) else str(value)


async def _pick_user_ids(session, count: int) -> tuple[list[str], str]:
    """优先用真实用户，没有就造确定性 UUID。返回 `(hex 列表, 说明)`。"""
    rows = (
        await session.execute(
            text("SELECT id FROM users ORDER BY created_at LIMIT :n"),
            {"n": count},
        )
    ).scalars()
    existing = [_hex(row) for row in rows]
    if existing:
        return existing, f"users 表里的 {len(existing)} 个真实用户"

    return (
        [uuid.UUID(int=index + 1).hex for index in range(count)],
        f"{count} 个合成 UUID（users 表为空）",
    )


async def seed(count: int, users: int, batch: int) -> None:
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        user_ids, note = await _pick_user_ids(session, users)

        sku_row = (
            await session.execute(text("SELECT id, price FROM skus LIMIT 1"))
        ).first()
        if sku_row is None:
            raise SystemExit("skus 表为空，先跑 scripts.seed_products")
        sku_id, price = sku_row[0], sku_row[1]

        print(f"用户来源：{note}")
        print(f"SKU：{sku_id}  单价：{price}")

        started = time.perf_counter()
        now = datetime.now()
        buffer: list[dict] = []

        for index in range(count):
            # 时间向前铺开，让 created_at 有真实的离散度
            created_at = now - timedelta(seconds=count - index)
            buffer.append(
                {
                    "order_no": f"SEED{index:020d}",
                    "user_id": user_ids[index % len(user_ids)],
                    "state": random.choice(NEUTRAL_STATES),
                    "amount": price,
                    "expire_at": created_at + timedelta(minutes=15),
                    "created_at": created_at,
                }
            )

            if len(buffer) >= batch:
                await _flush(session, buffer, sku_id, price)
                buffer.clear()
                print(f"  {index + 1}/{count}", end="\r", flush=True)

        if buffer:
            await _flush(session, buffer, sku_id, price)

        await session.commit()
        elapsed = time.perf_counter() - started

        total = await session.scalar(text("SELECT COUNT(*) FROM orders"))
        print(f"\n完成：orders 共 {total} 行，耗时 {elapsed:.1f}s")
        print(f"首个用户：{user_ids[0]}（约 {count // len(user_ids)} 单）")

    await engine.dispose()


async def _flush(session, buffer: list[dict], sku_id, price) -> None:
    await session.execute(ORDERS_SQL, buffer)
    await session.execute(
        ITEMS_SQL,
        [
            {
                "order_no": row["order_no"],
                "sku_id": _hex(sku_id),
                "qty": 1,
                "price": price,
            }
            for row in buffer
        ],
    )
    await session.flush()


def main() -> None:
    parser = argparse.ArgumentParser(description="生成订单压测数据")
    parser.add_argument("--count", type=int, default=100_000)
    parser.add_argument("--users", type=int, default=1000)
    parser.add_argument("--batch", type=int, default=2000)
    args = parser.parse_args()
    asyncio.run(seed(args.count, args.users, args.batch))


if __name__ == "__main__":
    main()
