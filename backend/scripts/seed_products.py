"""造压测数据：批量商品 + SKU。

用途：T06 验证索引在「十万级」数据下是否真的被用上（小表上 MySQL 会
直接全表扫描，`EXPLAIN` 看不出问题）。

用法：
    python -m scripts.seed_products --count 100000 --skus 2
    python -m scripts.seed_products --clean          # 清空后重造

直接写 SQL 而不是走 ORM：ORM 逐条 `INSERT` 十万次要几分钟，而且
测的是索引，不是 ORM 的性能。
"""

import argparse
import asyncio
import random
import uuid
from datetime import datetime, timedelta

from sqlalchemy import text

from app.database import engine

CATEGORIES = ["figure", "badge", "apparel", "poster", "accessory"]
BATCH = 2000


def _chunks(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i : i + size]


async def clean() -> None:
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM skus"))
        await conn.execute(text("DELETE FROM products"))
    print("已清空 products / skus")


async def seed(count: int, skus_per_product: int) -> None:
    now = datetime.now()

    product_rows: list[dict] = []
    sku_rows: list[dict] = []

    for index in range(count):
        product_id = uuid.uuid4().hex
        # 时间倒序制造「最新在前」的真实分布
        created_at = now - timedelta(minutes=count - index)
        product_rows.append(
            {
                "id": product_id,
                "name": f"压测商品-{index:06d}",
                "description": None,
                "category": CATEGORIES[index % len(CATEGORIES)],
                "status": "ON_SALE" if index % 10 else "OFF_SALE",
                "created_at": created_at,
            }
        )
        for slot in range(skus_per_product):
            sku_rows.append(
                {
                    "id": uuid.uuid4().hex,
                    "product_id": product_id,
                    "spec": f"规格-{slot}",
                    "price": f"{random.randint(10, 999)}.90",
                }
            )

    product_sql = text(
        "INSERT INTO products (id, name, description, category, status, created_at) "
        "VALUES (:id, :name, :description, :category, :status, :created_at)"
    )
    sku_sql = text(
        "INSERT INTO skus (id, product_id, spec, price) "
        "VALUES (:id, :product_id, :spec, :price)"
    )

    async with engine.begin() as conn:
        for chunk in _chunks(product_rows, BATCH):
            await conn.execute(product_sql, chunk)
        print(f"products: {len(product_rows)}")
        for chunk in _chunks(sku_rows, BATCH):
            await conn.execute(sku_sql, chunk)
        print(f"skus:     {len(sku_rows)}")


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=100_000)
    parser.add_argument("--skus", type=int, default=2)
    parser.add_argument("--clean", action="store_true")
    args = parser.parse_args()

    if args.clean:
        await clean()
        return
    if args.count <= 0:
        raise SystemExit("--count 必须大于 0")

    await seed(args.count, args.skus)
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
