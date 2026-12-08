"""读多场景压测：商品详情（缓存命中）与列表页。

    python loadtest/mixed_read.py --config loadtest/data.json \
        --duration 10 --concurrency 50 --report loadtest/mixed_read.json

只打公开接口，不需要 token。详情接口走 Redis 缓存三件套，列表走
`idx_products_*` 索引——用来验证「读路径」没有被写路径拖垮。
"""

import argparse
import asyncio
import json
import random
import statistics
import time
from collections import Counter
from pathlib import Path

import httpx


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(int(round(fraction * (len(ordered) - 1))), len(ordered) - 1)
    return ordered[index]


async def main() -> int:
    parser = argparse.ArgumentParser(description="读多场景压测")
    parser.add_argument("--config", type=Path, default=Path("loadtest/data.json"))
    parser.add_argument("--duration", type=float, default=10.0)
    parser.add_argument("--concurrency", type=int, default=50)
    parser.add_argument("--report", type=Path, default=None)
    args = parser.parse_args()

    config = json.loads(args.config.read_text(encoding="utf-8"))
    base_url = config["base_url"]
    product_id = config["product_id"]
    deadline = time.perf_counter() + args.duration

    latencies: list[float] = []
    statuses: Counter[str] = Counter()
    endpoints: Counter[str] = Counter()

    async with httpx.AsyncClient(
        limits=httpx.Limits(
            max_connections=args.concurrency,
            max_keepalive_connections=args.concurrency,
        )
    ) as client:

        async def worker() -> None:
            while time.perf_counter() < deadline:
                if random.random() < 0.6:
                    path = f"/api/v1/products/{product_id}"
                    kind = "detail"
                else:
                    path = "/api/v1/products?page=1&size=20"
                    kind = "list"
                started = time.perf_counter()
                try:
                    response = await client.get(f"{base_url}{path}", timeout=30)
                    statuses[str(response.status_code)] += 1
                except Exception as exc:  # noqa: BLE001
                    statuses[f"error:{type(exc).__name__}"] += 1
                finally:
                    latencies.append((time.perf_counter() - started) * 1000)
                    endpoints[kind] += 1

        started = time.perf_counter()
        await asyncio.gather(*[worker() for _ in range(args.concurrency)])
        elapsed = time.perf_counter() - started

    total = sum(endpoints.values())
    report = {
        "duration_seconds": round(elapsed, 3),
        "concurrency": args.concurrency,
        "requests": total,
        "throughput_rps": round(total / elapsed, 1),
        "endpoints": dict(endpoints),
        "status_counts": dict(statuses),
        "latency_ms": {
            "p50": round(statistics.median(latencies), 2),
            "p95": round(_percentile(latencies, 0.95), 2),
            "p99": round(_percentile(latencies, 0.99), 2),
            "max": round(max(latencies), 2),
        },
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.report is not None:
        args.report.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
