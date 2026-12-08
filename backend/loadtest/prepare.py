"""压测数据准备：一个限量商品 + N 个可登录用户。

直接写库（不走 HTTP），与 `scripts/seed_*` 同一套 `SESSION` 配置：
`DATABASE_URL` 指向哪个库就往哪个库写。建议压测用独立库：

    DATABASE_URL=mysql+asyncmy://root:***@127.0.0.1:3306/ecommerce_loadtest \
        python loadtest/prepare.py --stock 100 --users 200 --out loadtest/data.json

输出 `data.json`：`{base_url, product_id, sku_id, tokens[]}`，供
`flash_sale.py` / `k6_flash_sale.js` 使用。
"""

import argparse
import asyncio
import json
import uuid
from decimal import Decimal
from pathlib import Path

from app.database import SessionLocal, engine
from app.models.product import Product, ProductStatus, Sku
from app.models.user import User
from app.services.auth import create_access_token, hash_password
from app.services.inventory import init_stock


async def main() -> int:
    parser = argparse.ArgumentParser(description="准备压测数据")
    parser.add_argument("--base-url", default="http://127.0.0.1:8010")
    parser.add_argument("--stock", type=int, default=100)
    parser.add_argument("--users", type=int, default=200)
    parser.add_argument("--price", default="99.00")
    parser.add_argument("--out", type=Path, default=Path("loadtest/data.json"))
    args = parser.parse_args()

    async with SessionLocal() as session:
        product = Product(
            name=f"压测限定手办-{uuid.uuid4().hex[:6]}",
            description="load test drop",
            category="loadtest",
            status=ProductStatus.ON_SALE,
        )
        session.add(product)
        await session.flush()

        sku = Sku(product_id=product.id, spec="默认", price=Decimal(args.price))
        session.add(sku)
        await session.flush()
        await init_stock(session, sku.id, args.stock)

        tokens: list[str] = []
        for index in range(args.users):
            user = User(
                email=f"loadtest-{uuid.uuid4().hex[:12]}@example.com",
                hashed_password=hash_password("LoadTest1"),
                first_name="Load",
                last_name=f"User{index}",
                is_active=True,
            )
            session.add(user)
            await session.flush()
            tokens.append(create_access_token(str(user.id)))

        await session.commit()
        payload = {
            "base_url": args.base_url,
            "product_id": str(product.id),
            "sku_id": str(sku.id),
            "stock": args.stock,
            "tokens": tokens,
        }

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload), encoding="utf-8")
    print(
        f"prepared product={product.id} sku={sku.id} "
        f"stock={args.stock} users={len(tokens)} -> {args.out}"
    )
    await engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
