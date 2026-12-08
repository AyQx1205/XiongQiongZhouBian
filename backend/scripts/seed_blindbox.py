"""配置盲盒款式（运维 CLI）。

用法：

    python -m scripts.seed_blindbox \
        --product <product-uuid> --sku <sku-uuid> \
        --variant "常规款:COMMON:70:60" \
        --variant "稀有款:RARE:25:30" \
        --variant "隐藏款:HIDDEN:5:10"

`--variant` 格式：`名称:稀有度:权重:总数`（稀有度 COMMON/RARE/HIDDEN）。

会把商品标记为 BLIND_BOX、把概率版本 +1，并在 SKU 尚无库存时按各款式总数
之和初始化库存；已有库存且总数不一致时拒绝执行（避免两层库存从第一天就
对不上）。
"""

import argparse
import asyncio
import sys
import uuid

from app.database import SessionLocal, engine
from app.models.blindbox import Rarity
from app.models.inventory import Inventory
from app.models.product import Product, ProductKind
from app.services.blindbox import VariantSpec, configure_variants
from app.services.inventory import init_stock


def _parse_variant(raw: str) -> VariantSpec:
    parts = raw.split(":")
    if len(parts) != 4:
        raise SystemExit(f"款式格式应为 名称:稀有度:权重:总数，收到：{raw}")
    name, rarity, weight, total = parts
    try:
        spec = VariantSpec(
            name=name.strip(),
            rarity=Rarity(rarity.strip().upper()),
            weight=int(weight),
            total=int(total),
        )
    except ValueError as exc:
        raise SystemExit(f"无法解析款式 {raw}：{exc}") from exc
    return spec


async def main() -> int:
    parser = argparse.ArgumentParser(description="配置盲盒款式与概率")
    parser.add_argument("--product", required=True, type=uuid.UUID)
    parser.add_argument("--sku", required=True, type=uuid.UUID)
    parser.add_argument(
        "--variant", action="append", required=True, help="名称:稀有度:权重:总数"
    )
    args = parser.parse_args()

    specs = [_parse_variant(raw) for raw in args.variant]
    total_boxes = sum(spec.total for spec in specs)

    try:
        async with SessionLocal() as session:
            product = await session.get(Product, args.product)
            if product is None:
                print(f"商品不存在：{args.product}", file=sys.stderr)
                return 2

            product = await configure_variants(
                session, product_id=args.product, specs=specs
            )

            inventory = await session.get(Inventory, args.sku)
            if inventory is None:
                await init_stock(session, args.sku, total_boxes)
                print(f"已初始化 SKU 库存：{total_boxes}")
            elif inventory.total != total_boxes:
                print(
                    f"SKU 库存总数 {inventory.total} 与款式总数 {total_boxes} "
                    "不一致，请先调整一致再配置",
                    file=sys.stderr,
                )
                return 2

            await session.commit()
            print(
                f"ok  kind={ProductKind.BLIND_BOX.value} "
                f"odds_version={product.odds_version} "
                f"variants={len(specs)} stock={total_boxes}"
            )
            for spec in specs:
                print(
                    f"  {spec.name} {spec.rarity.value} "
                    f"weight={spec.weight} total={spec.total}"
                )
            return 0
    finally:
        await engine.dispose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
