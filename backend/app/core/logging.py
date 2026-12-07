"""结构化日志 + request_id 上下文。

设计取舍：

- **不引入 structlog**。stdlib `logging` + 自定义 Formatter 已经够，
  少一个依赖就少一处版本冲突。
- **输出 JSON lines**。机器可读，`docker logs | jq` 直接过滤；本地开发
  想看得舒服就 `| jq -r '.ts + " " + .level + " " + .msg'`。
- **request_id 走 ContextVar**。同一请求内任意深度的日志都能自动带上，
  不用把 request 对象一层层往下传。

日志里绝不出现密码、token、完整请求体——`redact()` 负责兜底。
"""

import contextvars
import json
import logging
import sys
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

# 中间件写入、Formatter 读取；默认 "-" 表示不在请求上下文中（如启动日志）
request_id_ctx: contextvars.ContextVar[str] = contextvars.ContextVar(
    "request_id", default="-"
)

# 出现在这些键名里的值一律打码
_SENSITIVE_KEYS = frozenset(
    {
        "password",
        "hashed_password",
        "token",
        "access_token",
        "refresh_token",
        "authorization",
        "secret",
        "secret_key",
    }
)


def redact(payload: dict[str, Any]) -> dict[str, Any]:
    """把敏感字段替换成 ***，避免日志成为第二个泄露面。"""
    return {
        key: ("***" if key.lower() in _SENSITIVE_KEYS else value)
        for key, value in payload.items()
    }


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "request_id": request_id_ctx.get(),
        }
        # logger.info("...", extra={"extra_fields": {...}}) 附加结构化字段
        extra = getattr(record, "extra_fields", None)
        if isinstance(extra, dict):
            entry.update(redact(extra))

        if record.exc_info:
            # 堆栈只进日志，绝不进 HTTP 响应体（T03 验收①）
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False, default=str)


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)

    # uvicorn 自带的 handler 会输出非 JSON，重复且难解析，交给 root 统一处理
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True


class RequestContextMiddleware(BaseHTTPMiddleware):
    """给每个请求分配 request_id，并记录一行访问日志。

    `X-Request-ID` 由客户端传入时沿用（便于跨服务串联），否则生成一个。
    响应头回写同一个值，报错时用户报这个 id 就能直接 grep 到日志。
    """

    async def dispatch(self, request: Request, call_next) -> Response:
        request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex
        token = request_id_ctx.set(request_id)
        request.state.request_id = request_id

        logger = logging.getLogger("app.access")
        started = time.perf_counter()
        try:
            response = await call_next(request)
            status_code = response.status_code
        except Exception:
            # 兜底成 500：堆栈只进日志，响应体不含任何内部细节（T03 验收①）。
            # 在这里返回而不是 re-raise，是为了保证 500 响应也带 X-Request-ID。
            logger.exception(
                "request failed",
                extra={
                    "extra_fields": {
                        "method": request.method,
                        "path": request.url.path,
                    }
                },
            )
            status_code = 500
            response = JSONResponse(
                status_code=500,
                content={
                    "error": {
                        "code": "INTERNAL_ERROR",
                        "message": "Internal server error",
                        "request_id": request_id,
                    }
                },
            )
        finally:
            elapsed_ms = (time.perf_counter() - started) * 1000
            logger.info(
                "%s %s %s %.1fms",
                request.method,
                request.url.path,
                status_code,
                elapsed_ms,
                extra={
                    "extra_fields": {
                        "method": request.method,
                        "path": request.url.path,
                        "status": status_code,
                        "elapsed_ms": round(elapsed_ms, 1),
                    }
                },
            )
            request_id_ctx.reset(token)

        response.headers["X-Request-ID"] = request_id
        return response
