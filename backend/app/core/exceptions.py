"""统一错误响应。

约定：所有 4xx/5xx 的响应体都是同一个形状——

```json
{"error": {"code": "NOT_FOUND", "message": "User not found", "request_id": "..."}}
```

`code` 是给前端做分支判断的稳定标识（不随文案变化），`message` 是给人看的，
`request_id` 让用户报错时能直接定位日志。

三类来源都要能落到这个形状：

1. `AppError` —— 新代码主动抛的业务异常（T04 起使用）
2. `HTTPException` —— FastAPI / 老代码（service 层现在抛的就是它）
3. 其它未捕获异常 —— 500，**响应体绝不含堆栈**，堆栈只进日志
"""

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.status import (
    HTTP_400_BAD_REQUEST,
    HTTP_401_UNAUTHORIZED,
    HTTP_403_FORBIDDEN,
    HTTP_404_NOT_FOUND,
    HTTP_405_METHOD_NOT_ALLOWED,
    HTTP_409_CONFLICT,
    HTTP_429_TOO_MANY_REQUESTS,
    HTTP_500_INTERNAL_SERVER_ERROR,
    HTTP_503_SERVICE_UNAVAILABLE,
)

# Starlette 近期把 HTTP_422_UNPROCESSABLE_ENTITY 改名为 ..._CONTENT，
# 两侧版本不一定都有新名字，直接用字面量避免跟着版本漂移。
HTTP_422 = 422

logger = logging.getLogger(__name__)

_STATUS_TO_CODE = {
    HTTP_400_BAD_REQUEST: "BAD_REQUEST",
    HTTP_401_UNAUTHORIZED: "UNAUTHORIZED",
    HTTP_403_FORBIDDEN: "FORBIDDEN",
    HTTP_404_NOT_FOUND: "NOT_FOUND",
    HTTP_405_METHOD_NOT_ALLOWED: "METHOD_NOT_ALLOWED",
    HTTP_409_CONFLICT: "CONFLICT",
    HTTP_422: "VALIDATION_ERROR",
    HTTP_429_TOO_MANY_REQUESTS: "TOO_MANY_REQUESTS",
    HTTP_500_INTERNAL_SERVER_ERROR: "INTERNAL_ERROR",
    HTTP_503_SERVICE_UNAVAILABLE: "SERVICE_UNAVAILABLE",
}


class AppError(Exception):
    """业务异常基类。

    子类只需覆盖 `status_code` 与 `code`，抛的时候给一句人话。
    刻意不用 `assert` 做状态校验——`python -O` 会把 assert 整个移除。
    """

    status_code: int = HTTP_400_BAD_REQUEST
    code: str = "BAD_REQUEST"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status_code: int | None = None,
        details: Any = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if status_code is not None:
            self.status_code = status_code
        self.details = details


class BadRequestError(AppError):
    status_code = HTTP_400_BAD_REQUEST
    code = "BAD_REQUEST"


class UnauthorizedError(AppError):
    status_code = HTTP_401_UNAUTHORIZED
    code = "UNAUTHORIZED"


class ForbiddenError(AppError):
    status_code = HTTP_403_FORBIDDEN
    code = "FORBIDDEN"


class NotFoundError(AppError):
    status_code = HTTP_404_NOT_FOUND
    code = "NOT_FOUND"


class ConflictError(AppError):
    status_code = HTTP_409_CONFLICT
    code = "CONFLICT"


class TooManyRequestsError(AppError):
    status_code = HTTP_429_TOO_MANY_REQUESTS
    code = "TOO_MANY_REQUESTS"


def _request_id(request: Request) -> str:
    return getattr(request.state, "request_id", "-")


def _error_body(
    request: Request,
    code: str,
    message: str,
    details: Any = None,
) -> dict[str, Any]:
    error: dict[str, Any] = {
        "code": code,
        "message": message,
        "request_id": _request_id(request),
    }
    if details is not None:
        error["details"] = details
    return {"error": error}


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(request: Request, exc: AppError) -> JSONResponse:
        # 4xx 是预期内的业务结果，用 info；5xx 才值得 warn
        log = logger.warning if exc.status_code >= 500 else logger.info
        log(
            "%s %s",
            exc.code,
            exc.message,
            extra={
                "extra_fields": {
                    "path": request.url.path,
                    "status": exc.status_code,
                    "error_code": exc.code,
                }
            },
        )
        return JSONResponse(
            status_code=exc.status_code,
            content=_error_body(request, exc.code, exc.message, exc.details),
        )

    # 注册 Starlette 的 HTTPException，而不是 fastapi.HTTPException：
    # 路由层的 404/405 抛的是 Starlette 版本，按 MRO 精确匹配查找处理器，
    # 注册子类会漏掉它们（404 会退回 {"detail": "Not Found"}）。
    @app.exception_handler(StarletteHTTPException)
    async def _http_exception(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        code = _STATUS_TO_CODE.get(exc.status_code, "HTTP_ERROR")
        return JSONResponse(
            status_code=exc.status_code,
            content=_error_body(request, code, str(exc.detail)),
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # 422 的 details 保留 FastAPI 原始结构，前端可以定位到具体字段。
        # 必须过一遍 jsonable_encoder：校验失败时 errors() 里的 `input` 是
        # 原始值，可能带 Decimal / UUID / datetime，直接丢给 JSONResponse 会
        # 抛 "Object of type Decimal is not JSON serializable"，
        # 把一个本该 422 的请求变成 500。
        return JSONResponse(
            status_code=HTTP_422,
            content=_error_body(
                request,
                "VALIDATION_ERROR",
                "Request validation failed",
                jsonable_encoder(exc.errors()),
            ),
        )

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        # 堆栈进日志；响应体只有一句固定文案 + request_id
        logger.exception(
            "unhandled exception",
            extra={"extra_fields": {"path": request.url.path}},
        )
        return JSONResponse(
            status_code=HTTP_500_INTERNAL_SERVER_ERROR,
            content=_error_body(request, "INTERNAL_ERROR", "Internal server error"),
        )
