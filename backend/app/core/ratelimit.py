"""Redis 固定窗口限流。

用途：兑换码核销、登录这类「低成本接口 + 高滥用价值」的入口。它**不是**
库存闸门——限流失败必须放行（fail-open），而闸门失败也是放行，但两者理由
不同：限流挂了只是暂时没有防爆破，业务本身仍然正确。
"""

import logging
from pathlib import Path

import redis.asyncio as aioredis

logger = logging.getLogger(__name__)

# 与 projection.py 相同的取脚本方式：启动时读一次，避免每个请求读磁盘
RATE_LIMIT_LUA = (
    Path(__file__).resolve().parent.parent / "scripts" / "ratelimit.lua"
).read_text(encoding="utf-8")


class RateLimiter:
    def __init__(
        self,
        redis: aioredis.Redis,
        *,
        scope: str,
        limit: int,
        window_seconds: int,
    ) -> None:
        self.redis = redis
        self.scope = scope
        self.limit = limit
        self.window_seconds = window_seconds
        # register_script 会缓存 SHA，NOSCRIPT 时自动回退到 EVAL，
        # 不需要像闸门那样手写 NoScriptError 分支。
        self._script = redis.register_script(RATE_LIMIT_LUA)

    async def hit(self, subject: str) -> bool:
        """记一次访问；返回 `True` 表示放行。

        Redis 不可用时返回 `True`（fail-open）：限流是加固，不是正确性。
        """
        key = f"rl:{self.scope}:{subject}"
        try:
            current = int(await self._script(keys=[key], args=[self.window_seconds]))
        except Exception as exc:  # noqa: BLE001 — 加固手段不能变成单点故障
            logger.warning(
                "rate limiter unavailable, fail-open",
                extra={
                    "extra_fields": {
                        "scope": self.scope,
                        "err": type(exc).__name__,
                    }
                },
            )
            return True
        return current <= self.limit
