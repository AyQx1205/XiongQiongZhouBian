"""限流器的降级行为（不依赖真实 Redis）。

Redis 挂了必须 fail-open：限流是加固，不是正确性依赖。这个用例用一个指向
未监听端口的连接模拟故障——连接阶段就失败，不会挂住测试。
"""

import redis.asyncio as aioredis

from app.core.ratelimit import RateLimiter


async def test_fail_open_when_redis_unavailable() -> None:
    client = aioredis.from_url(
        "redis://127.0.0.1:1/0",
        decode_responses=True,
        socket_connect_timeout=0.2,
        socket_timeout=0.2,
    )
    try:
        limiter = RateLimiter(client, scope="unit", limit=1, window_seconds=60)
        assert await limiter.hit("user-1") is True
    finally:
        await client.aclose()
