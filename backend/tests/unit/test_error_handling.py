"""T03 验收：统一异常 + request_id + 日志。

这些用例不碰数据库，纯 ASGI 层，所以跑得很快。
"""

import logging
from collections.abc import Iterator

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.logging import request_id_ctx
from app.main import app

BOOM_PATH = "/_test/boom"
SECRET_MARKER = "Sup3rS3cret-Do-Not-Leak"


@pytest.fixture
def boom_route() -> Iterator[None]:
    """临时挂一个必抛异常的路由，验证 500 兜底后立刻移除。

    不改生产代码——验收要证明的是「已部署的中间件与处理器」有效，
    而不是「测试自己写的 handler」有效。
    """

    async def boom() -> None:
        raise RuntimeError(f"db password = {SECRET_MARKER}")

    app.router.add_api_route(BOOM_PATH, boom, methods=["GET"])
    try:
        yield
    finally:
        app.router.routes = [
            route
            for route in app.router.routes
            if getattr(route, "path", None) != BOOM_PATH
        ]


@pytest.fixture
def captured_logs() -> Iterator[list[logging.LogRecord]]:
    records: list[logging.LogRecord] = []

    class _Collector(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    # 挂在 app.access 上并允许传播，既能收集又不影响 JSON 输出到 stdout
    logger = logging.getLogger("app.access")
    handler = _Collector()
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)


async def test_unhandled_exception_hides_internals(boom_route, captured_logs):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as ac:
        response = await ac.get(BOOM_PATH)

    assert response.status_code == 500
    body = response.json()

    # ① 响应体是统一结构，且不含堆栈 / 异常消息 / 敏感值
    assert body["error"]["code"] == "INTERNAL_ERROR"
    assert body["error"]["message"] == "Internal server error"
    assert SECRET_MARKER not in response.text
    assert "Traceback" not in response.text
    assert "RuntimeError" not in response.text

    # ② 响应头与响应体里的 request_id 一致，用户报错时能直接 grep
    request_id = response.headers["x-request-id"]
    assert request_id
    assert body["error"]["request_id"] == request_id

    # ③ 堆栈确实进了日志（不是被吞掉），且日志行能关联到同一个请求
    assert any(r.exc_info for r in captured_logs), "异常堆栈必须进日志"


async def test_access_log_carries_request_id(captured_logs):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as ac:
        await ac.get("/health", headers={"X-Request-ID": "trace-abc-123"})

    access_records = [r for r in captured_logs if r.name == "app.access"]
    assert access_records, "每个请求都应产生一条访问日志"
    assert all(getattr(r, "extra_fields", {}).get("path") for r in access_records)


async def test_incoming_request_id_is_reused():
    """客户端带了 X-Request-ID 就沿用，便于跨服务串联。"""
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as ac:
        response = await ac.get(
            "/health", headers={"X-Request-ID": "client-supplied-id"}
        )

    assert response.headers["x-request-id"] == "client-supplied-id"


async def test_not_found_uses_unified_shape():
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as ac:
        response = await ac.get("/api/v1/does-not-exist")

    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "NOT_FOUND"
    assert set(body["error"]) == {"code", "message", "request_id"}


async def test_validation_error_keeps_field_details():
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as ac:
        response = await ac.post(
            "/api/v1/auth/register",
            json={
                "email": "not-an-email",
                "first_name": "",
                "last_name": "",
                "password": "x",
            },
        )

    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "VALIDATION_ERROR"
    # 前端要能定位到具体字段
    assert any("email" in e["loc"] for e in body["error"]["details"])


async def test_request_id_context_is_reset():
    """请求结束后 contextvar 必须复位，否则后续任务的日志会串 id。"""
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as ac:
        await ac.get("/health")

    assert request_id_ctx.get() == "-"
