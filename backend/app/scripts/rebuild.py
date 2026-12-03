"""投影重建 CLI。

用法：

    python -m app.scripts.rebuild --sku <uuid>
    python -m app.scripts.rebuild --all
    python -m app.scripts.rebuild --missing     # 只补 Key 不存在的

运维场景：发现某个 SKU 的闸门一直不生效（fail-open），或者压测前想确认
Redis 里的投影与 DB 一致。
"""

import argparse
import asyncio
import sys
import uuid

import redis.asyncio as aioredis

from app.config import settings
from app.database import SessionLocal, engine
from app.services.projection import StockProjection, stock_key


async def main() -> int:
    parser = argparse.ArgumentParser(description="重建库存投影")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--sku", type=uuid.UUID, help="单个 SKU")
    group.add_argument("--all", action="store_true", help="全部重建")
    group.add_argument("--missing", action="store_true", help="只补缺失的 Key")
    args = parser.parse_args()

    client = aioredis.from_url(settings.redis_url, decode_responses=True)
    projection = StockProjection(client, SessionLocal)
    try:
        if args.sku is not None:
            ok = await projection.rebuild(args.sku)
            print(f"{'ok  ' if ok else 'fail'} {args.sku} -> {stock_key(args.sku)}")
            return 0 if ok else 1

        if args.all:
            count = await projection.rebuild_all()
            print(f"重建完成：{count} 个 SKU")
            return 0

        count = await projection.rebuild_missing()
        print(f"补齐完成：{count} 个 Key")
        return 0
    finally:
        await client.aclose()
        await engine.dispose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
