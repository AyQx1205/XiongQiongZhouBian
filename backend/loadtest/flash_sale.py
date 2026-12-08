"""抢购压测：N 个用户同时抢 `stock` 件，验证「不超卖、不少卖」。

不依赖 k6：用 httpx + asyncio 起并发，跑完直接查库核对守恒。
默认读取 `loadtest/data.json`（由 `prepare.py` 生成）。

    python loadtest/flash_sale.py --requests 200 --concurrency 200 \
        --config loadtest/data.json --report loadtest/flash_sale.json
"""

import argparse
import asyncio
import json
import statistics
import time
import uuid
from collections import Counter
from pathlib import Path

import httpx
from sqlalchemy import text

from app.database import SessionLocal, engine


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(int(round(fraction * (len(ordered) - 1))), len(ordered) - 1)
    return ordered[index]


async def _one(
    client: httpx.AsyncClient,
    base_url: str,
    token: str,
    sku_id: str,
    qty: int,
) -> tuple[int | str, float]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Idempotency-Key": uuid.uuid4().hex,
    }
    started = time.perf_counter()
    try:
        response = await client.post(
            f"{base_url}/api/v1/orders",
            json={"items": [{"sku_id": sku_id, "qty": qty}]},
            headers=headers,
            timeout=60,
        )
        return response.status_code, (time.perf_counter() - started) * 1000
    except Exception as exc:  # noqa: BLE001 — 压测要把异常计入统计
        return f"error:{type(exc).__name__}", (time.perf_counter() - started) * 1000


async def _verify(sku_id: str) -> dict:
    """按**本 SKU** 统计，避免同一库多次压测时把历史订单算进来。"""
    sku_key = uuid.UUID(sku_id).hex
    async with SessionLocal() as session:
        inventory = (
            await session.execute(
                text(
                    "SELECT total, available, reserved, sold FROM inventory "
                    "WHERE sku_id = :sku_id"
                ),
                {"sku_id": sku_key},
            )
        ).one()
        states = dict(
            (
                await session.execute(
                    text(
                        "SELECT o.state, COUNT(*) "
                        "FROM orders o "
                        "JOIN order_items oi ON oi.order_no = o.order_no "
                        "WHERE oi.sku_id = :sku_id "
                        "GROUP BY o.state"
                    ),
                    {"sku_id": sku_key},
                )
            ).all()
        )
    return {
        "inventory": {
            "total": int(inventory[0]),
            "available": int(inventory[1]),
            "reserved": int(inventory[2]),
            "sold": int(inventory[3]),
        },
        "orders_by_state": {str(key): int(value) for key, value in states.items()},
    }


async def main() -> int:
    parser = argparse.ArgumentParser(description="抢购压测")
    parser.add_argument("--config", type=Path, default=Path("loadtest/data.json"))
    parser.add_argument("--requests", type=int, default=200)
    parser.add_argument("--concurrency", type=int, default=200)
    parser.add_argument("--qty", type=int, default=1)
    parser.add_argument("--report", type=Path, default=None)
    args = parser.parse_args()

    config = json.loads(args.config.read_text(encoding="utf-8"))
    base_url = config["base_url"]
    sku_id = config["sku_id"]
    tokens = config["tokens"]
    stock = int(config["stock"])

    if args.requests > len(tokens):
        raise SystemExit(
            f"请求数 {args.requests} 超过可用用户数 {len(tokens)}；"
            "同一用户重复抢会被限购拦住"
        )

    limits = httpx.Limits(
        max_connections=args.concurrency, max_keepalive_connections=args.concurrency
    )
    async with httpx.AsyncClient(limits=limits) as client:
        started = time.perf_counter()
        results = await asyncio.gather(
            *[
                _one(client, base_url, tokens[index], sku_id, args.qty)
                for index in range(args.requests)
            ]
        )
        elapsed = time.perf_counter() - started

    statuses = Counter(str(status) for status, _ in results)
    latencies = [latency for _, latency in results]
    verification = await _verify(sku_id)
    inventory = verification["inventory"]
    expected_created = min(args.requests, stock // args.qty)

    report = {
        "requests": args.requests,
        "concurrency": args.concurrency,
        "qty": args.qty,
        "duration_seconds": round(elapsed, 3),
        "throughput_rps": round(args.requests / elapsed, 1),
        "status_counts": dict(statuses),
        "latency_ms": {
            "p50": round(statistics.median(latencies), 1),
            "p95": round(_percentile(latencies, 0.95), 1),
            "p99": round(_percentile(latencies, 0.99), 1),
            "max": round(max(latencies), 1),
        },
        "verification": verification,
    }

    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.report is not None:
        args.report.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    await engine.dispose()

    reserved = int(verification["orders_by_state"].get("RESERVED", 0))
    problems = []
    if (
        inventory["available"] + inventory["reserved"] + inventory["sold"]
        != inventory["total"]
    ):
        problems.append("库存守恒被破坏")
    if inventory["available"] < 0 or inventory["reserved"] < 0:
        problems.append("库存出现负数")
    if reserved != expected_created:
        problems.append(f"成交 {reserved} 单，预期 {expected_created} 单")
    if inventory["reserved"] != reserved * args.qty:
        problems.append("reserved 与成交订单不匹配")

    if problems:
        print("FAIL: " + "；".join(problems))
        return 1
    print(
        f"OK: 成交 {reserved} 单，超卖 0，库存 "
        f"{inventory['available']}/{inventory['total']} 剩余"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
