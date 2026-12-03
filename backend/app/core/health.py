"""三级健康检查（§2.4）。

| 端点 | 语义 | 谁在用 |
|---|---|---|
| `GET /health` | liveness：活着就 200，不探外部依赖 | 容器编排：要不要重启 |
| `GET /health/ready` | readiness：**只看硬依赖**（MySQL+迁移） | 负载均衡：摘不摘流量 |
| `GET /health/degraded` | 软依赖体检（Redis / RabbitMQ），恒 200 | 运维看哪些能力降级 |

关键约束：**Redis 挂了绝不能让 `ready` 返回 503**。一旦返回 503，负载均衡
会把整个实例摘掉，§4.4 的闸门 fail-open 就永远执行不到——降级能力被自己的
健康检查废掉了。
"""

import asyncio
import logging
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.config import settings
from app.database import engine

router = APIRouter(prefix="/health", tags=["Health"])
logger = logging.getLogger(__name__)

# 探活超时：连不上就该快速失败，不能把探针拖成慢请求
_PROBE_TIMEOUT = 1.0


@router.get("", summary="liveness")
async def live() -> dict[str, str]:
    """进程活着就 200。不碰 MySQL、不碰 Redis。"""
    return {"status": "ok", "service": settings.app_name}


async def _check_mysql() -> str:
    try:
        async with asyncio.timeout(_PROBE_TIMEOUT):
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        return "ok"
    except Exception as exc:  # noqa: BLE001 — 探活失败要吞掉，不能抛给调用方
        return f"error: {type(exc).__name__}"


async def _check_migrations() -> str:
    """硬依赖的一部分：迁移没跑完，表结构就是错的，不该接流量。

    表不存在（1146）同样算失败——这正是「冷启动没跑 alembic」的典型症状
    （审计 OPS-01）。
    """
    try:
        async with asyncio.timeout(_PROBE_TIMEOUT):
            async with engine.connect() as conn:
                result = await conn.execute(
                    text("SELECT version_num FROM alembic_version LIMIT 1")
                )
                version = result.scalar_one_or_none()
        return "ok" if version else "error: no_revision_applied"
    except Exception as exc:  # noqa: BLE001
        return f"error: {type(exc).__name__}"


def _rabbitmq_endpoint() -> tuple[str, int]:
    parsed = urlparse(settings.rabbitmq_url)
    return parsed.hostname or "localhost", parsed.port or 5672


async def _check_rabbitmq() -> str:
    """只为探活建一条 TCP 连接，不引 AMQP 客户端。

    T13 接 outbox 时会换成 aio-pika 的 heartbeat 检测，那时才有必要
    在连接层面判断「通道可用」。
    """
    host, port = _rabbitmq_endpoint()
    try:
        async with asyncio.timeout(_PROBE_TIMEOUT):
            _, writer = await asyncio.open_connection(host, port)
            writer.close()
            await writer.wait_closed()
        return "ok"
    except Exception as exc:  # noqa: BLE001
        return f"error: {type(exc).__name__}"


async def _check_redis(request: Request) -> str:
    client = getattr(request.app.state, "redis", None)
    if client is None:
        return "error: not_initialized"
    try:
        async with asyncio.timeout(_PROBE_TIMEOUT):
            await client.ping()
        return "ok"
    except Exception as exc:  # noqa: BLE001
        return f"error: {type(exc).__name__}"


@router.get("/ready", summary="readiness（硬依赖）")
async def ready() -> JSONResponse:
    checks = {
        "mysql": await _check_mysql(),
        "migrations": await _check_migrations(),
    }
    is_ready = all(v == "ok" for v in checks.values())
    return JSONResponse(
        status_code=200 if is_ready else 503,
        content={
            "status": "ready" if is_ready else "not_ready",
            "checks": checks,
        },
    )


@router.get("/degraded", summary="软依赖体检")
async def degraded(request: Request) -> JSONResponse:
    """永远 200——它描述的是「能力」而不是「可用性」。

    Redis 挂了 → 闸门 fail-open、缓存直查 DB，服务仍然正确，只是慢。
    """
    checks: dict[str, Any] = {
        "redis": await _check_redis(request),
        "rabbitmq": await _check_rabbitmq(),
    }
    status = "ok" if all(v == "ok" for v in checks.values()) else "degraded"
    return JSONResponse(status_code=200, content={"status": status, "checks": checks})
