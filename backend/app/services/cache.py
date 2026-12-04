"""商品详情缓存：穿透 / 击穿 / 雪崩三件套（§6）。

三条硬规则：

1. **缓存不是权威**。任何 Redis 异常都必须降级为「回源查 DB」，绝不能让
   缓存故障变成接口 5xx。所以每个 Redis 调用都包在 try/except 里。
2. **库存不进这个缓存**（§6.3）。`cache:product:*` 是数据副本，可以陈旧；
   `stock:*` 是预检信号，语义完全不同，混用会出现「刷新商品缓存把库存
   覆盖成旧值」。
3. **锁只防击穿，不保证互斥正确性**。锁过期（10s）后别人照常重建，
   结果仍然是正确的（只是多查一次 DB）——所以不需要 Redlock 那种续期机制。
"""

import asyncio
import enum
import logging
import random
import uuid
from typing import Any

import redis.asyncio as aioredis

from app.core.metrics import observe_cache
from app.schemas.product import ProductDetail

logger = logging.getLogger(__name__)

# 空值哨兵：与「Key 不存在」区分开。用字符串而不是空串，避免某些客户端
# 把空串当 falsy 处理。
NULL_SENTINEL = "__NULL__"


class CacheState(str, enum.Enum):
    HIT = "hit"
    NULL = "null"  # 命中了空值缓存（记录确实不存在）
    MISS = "miss"  # 未命中，或 Redis 不可用 —— 两种情况都该回源查 DB


def _log_extra(product_id: uuid.UUID, exc: Exception | None = None) -> dict:
    """日志附加字段。抽出来是因为四个写路径要记同样的东西，
    内联写会让每行都超长、且容易漏掉某个字段。"""
    fields: dict[str, str] = {"sku": str(product_id)}
    if exc is not None:
        fields["err"] = type(exc).__name__
    return {"extra_fields": fields}


class ProductCache:
    def __init__(
        self,
        redis: aioredis.Redis,
        *,
        base_ttl: int = 300,
        ttl_jitter: int = 300,
        null_ttl: int = 60,
        lock_ttl: int = 10,
    ) -> None:
        self.redis = redis
        self.base_ttl = base_ttl
        self.ttl_jitter = ttl_jitter
        self.null_ttl = null_ttl
        self.lock_ttl = lock_ttl

    # ── key ────────────────────────────────────────────────────────────────

    @staticmethod
    def _key(product_id: uuid.UUID) -> str:
        return f"cache:product:{product_id}"

    @staticmethod
    def _lock_key(product_id: uuid.UUID) -> str:
        return f"lock:product:{product_id}"

    def next_ttl(self) -> int:
        """雪崩防护：同一批写入的 Key 不能在同一秒集体过期。

        固定 TTL 的后果是「缓存刚上线时写入的那批商品，300 秒后同时失效」，
        流量瞬间全砸到 DB。抖动把过期时间摊平到 10 分钟窗口内。
        """
        return self.base_ttl + random.randint(0, self.ttl_jitter)

    # ── 读 ─────────────────────────────────────────────────────────────────

    async def get(self, product_id: uuid.UUID) -> tuple[CacheState, Any]:
        try:
            raw = await self.redis.get(self._key(product_id))
        except Exception as exc:  # noqa: BLE001 — 降级优先，不让缓存故障变成 5xx
            observe_cache("error")
            logger.warning(
                "cache read failed, falling back to db",
                extra=_log_extra(product_id, exc),
            )
            return CacheState.MISS, None

        if raw is None:
            return CacheState.MISS, None
        if raw == NULL_SENTINEL:
            return CacheState.NULL, None

        try:
            detail = ProductDetail.model_validate_json(raw)
        except Exception:  # noqa: BLE001 — 缓存里是旧版本结构，当未命中处理
            logger.warning("cache payload invalid, treating as miss")
            return CacheState.MISS, None
        return CacheState.HIT, detail

    # ── 写 ─────────────────────────────────────────────────────────────────

    async def set_detail(self, product_id: uuid.UUID, detail: ProductDetail) -> None:
        ttl = self.next_ttl()
        try:
            await self.redis.set(
                self._key(product_id), detail.model_dump_json(), ex=ttl
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "cache write failed",
                extra=_log_extra(product_id, exc),
            )

    async def set_null(self, product_id: uuid.UUID) -> None:
        """穿透防护：不存在的 ID 也缓存，但只缓存 60 秒。

        TTL 必须**明显短于**正常数据：万一这个 ID 后来被创建了，最多 60 秒
        就能查到。用长 TTL 会让「新建的商品查不到」变成难排查的线上问题。
        """
        try:
            await self.redis.set(
                self._key(product_id), NULL_SENTINEL, ex=self.null_ttl
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "cache null-write failed",
                extra=_log_extra(product_id, exc),
            )

    async def invalidate(self, product_id: uuid.UUID) -> None:
        """更新/下架后主动删缓存，避免读到旧值。"""
        try:
            await self.redis.delete(self._key(product_id))
        except Exception:  # noqa: BLE001 — 删失败最多是读到旧值，TTL 到点自愈
            logger.warning("cache invalidate failed", extra=_log_extra(product_id))

    # ── 互斥锁（击穿防护）─────────────────────────────────────────────────

    async def acquire_lock(self, product_id: uuid.UUID) -> bool:
        """`SET NX EX` 抢重建权。抢不到不代表失败，只代表「别人在重建」。"""
        try:
            return bool(
                await self.redis.set(
                    self._lock_key(product_id), "1", nx=True, ex=self.lock_ttl
                )
            )
        except Exception:  # noqa: BLE001 — Redis 挂了就谁也别等了，直接查 DB
            return False

    async def release_lock(self, product_id: uuid.UUID) -> None:
        try:
            await self.redis.delete(self._lock_key(product_id))
        except Exception:  # noqa: BLE001 — 有 TTL 兜底，删不掉也会自己过期
            pass

    async def wait_for_rebuild(
        self, product_id: uuid.UUID, *, attempts: int = 10, interval: float = 0.02
    ) -> tuple[CacheState, Any]:
        """抢不到锁时短暂等待持有者回填，而不是立刻也去查 DB。

        这就是「只有 1 个请求打到 DB」的实现要点：失败方**先等缓存**，
        等到了就直接返回。总等待上限 200ms —— 超过就说明重建方挂了，
        这时回源查 DB 比继续等更合理。
        """
        for _ in range(attempts):
            await asyncio.sleep(interval)
            state, value = await self.get(product_id)
            if state is not CacheState.MISS:
                return state, value
        return CacheState.MISS, None
