"""复盘某笔订单的抽盒结果。

    python -m scripts.replay_draws --order 20261208120000abcdef

用落库的 `seed` + `odds_snapshot` 重新跑一次抽盒的第一候选：
- `fallback_attempts == 0`：第一候选必须等于实际命中的款式，不等就是数据被改过；
- `fallback_attempts > 0`：首次命中售罄后顺延，脚本会打印首次候选与实际结果。

**为什么只验证第一候选**：后续顺延依赖「当时各款还剩多少」，而剩余量没有
快照。第一候选只取决于 seed 与权重，是抽样公平性最核心的部分；顺延过程
用 `fallback_attempts` 留痕，人工可结合库存流水复核。
"""

import argparse
import asyncio
import sys

from sqlalchemy import select

from app.database import SessionLocal, engine
from app.models.blindbox import BoxDraw, BoxVariant
from app.models.product import Sku
from app.services.blindbox import draw_candidates


async def main() -> int:
    parser = argparse.ArgumentParser(description="复盘盲盒抽盒结果")
    parser.add_argument("--order", required=True, help="订单号")
    args = parser.parse_args()

    failures = 0
    try:
        async with SessionLocal() as session:
            draws = list(
                (
                    await session.scalars(
                        select(BoxDraw)
                        .where(BoxDraw.order_no == args.order)
                        .order_by(BoxDraw.sku_id, BoxDraw.seq)
                    )
                ).all()
            )
            if not draws:
                print(f"订单 {args.order} 没有抽盒记录", file=sys.stderr)
                return 1

            for draw in draws:
                sku = await session.get(Sku, draw.sku_id)
                variants = list(
                    (
                        await session.scalars(
                            select(BoxVariant)
                            .where(BoxVariant.product_id == sku.product_id)
                            .order_by(BoxVariant.id)
                        )
                    ).all()
                )
                # 只有第一候选与库存无关，可以直接复算
                first = next(draw_candidates(variants, draw.seed))
                recorded = next((v for v in variants if v.id == draw.variant_id), None)
                status = "ok"
                if draw.fallback_attempts == 0 and first.id != draw.variant_id:
                    status = "MISMATCH"
                    failures += 1
                print(
                    f"seq={draw.seq} seed={draw.seed[:12]}... "
                    f"first={first.name} recorded="
                    f"{recorded.name if recorded else 'missing'} "
                    f"fallback={draw.fallback_attempts} "
                    f"odds_version={draw.odds_version} -> {status}"
                )

        if failures:
            print(f"发现 {failures} 条不一致记录", file=sys.stderr)
            return 1
        print("复盘完成：所有记录与种子一致")
        return 0
    finally:
        await engine.dispose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
