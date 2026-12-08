"""Prometheus 指标（T14）。

三条不可退让的约束：

1. **`path` 标签必须是路由模板，不能是原始 URL**。`/api/v1/orders/20261204...`
   直接当标签值，每个订单就是一个新时间序列——一百单就是一百条，压测十分钟
   能把 Prometheus 的 TSDB 打爆。模板来自 `scope["route"].path`（Starlette
   匹配成功后写入 scope），拿不到才退化成 `__unmatched__`。
2. **指标不能影响业务结果**。所有埋点都在「结果已经确定」之后执行，且计数是
   纯内存加法：不查库、不加锁、不抛异常。指标丢了可以忍，订单因此失败不行。
3. **`/metrics` 自己不被统计**。否则每抓取一次就多一条 `http_requests_total`，
   抓取流量会盖住真实 QPS，面板上看到的是一条与业务无关的直线。

**为什么不用 `make_asgi_app()` 挂子应用**：它在 `/metrics` 上会 307 到
`/metrics/`，而 Prometheus 的抓取器不跟随重定向，配置写 `metrics_path: /metrics`
会直接抓失败。自己写一个精确匹配的路由更省事。

**单进程假设**：uvicorn 多 worker 时每个进程各有一份计数，Prometheus 抓到哪台
就是哪台的一部分。真要开多 worker，得换 `prometheus_client` 的
`MultiProcessCollector` + `PROMETHEUS_MULTIPROC_DIR`；当前是单容器单进程，
不引入这个复杂度。
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from sqlalchemy import text
from starlette.requests import Request
from starlette.responses import Response

from app.database import Base, SessionLocal, engine

logger = logging.getLogger(__name__)

METRICS_PATH = "/metrics"

# outbox 积压每 5s 最多查一次库：抓取间隔通常是 15s，每次抓取都 COUNT(*) 一张
# 会随时间变大的表，等于给数据库白加一份负载。
OUTBOX_REFRESH_INTERVAL = 5.0
# 采集超时必须短于抓取超时（prometheus.yml 里 5s）。慢查询不该把一次抓取
# 拖成 "context deadline exceeded"，那会让面板断点，比少一个点更糟。
OUTBOX_QUERY_TIMEOUT = 1.0

# ── HTTP 层 ──────────────────────────────────────────────────────────────

HTTP_REQUESTS_TOTAL = Counter(
    "http_requests_total",
    "HTTP 请求总数",
    ["method", "path", "status"],
)

# 桶边界贴着验收指标设：T15 要求 P99 < 200ms，所以 0.2 这个桶必须存在，
# 否则 `histogram_quantile` 只能靠在 0.5 和 1.0 之间插值，精度不够判生死。
HTTP_REQUEST_DURATION = Histogram(
    "http_request_duration_seconds",
    "HTTP 请求耗时（秒）",
    ["method", "path"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.15, 0.2, 0.3, 0.5, 1.0, 2.5, 5.0),
)

# 在途请求数。比 QPS 更早暴露问题：Snowball 式的「连接池打满」表现为
# 在途数持续爬升而 QPS 不变。
HTTP_IN_PROGRESS = Gauge(
    "http_requests_in_progress",
    "当前正在处理的 HTTP 请求数",
)

# ── 业务层 ────────────────────────────────────────────────────────────────

# op: reserve（下单预占）/ release（取消归还）/ settle（支付结算）
# result: ok / insufficient（库存不足）/ missing（SKU 未开售）/ conflict（状态已变）
STOCK_OPERATIONS_TOTAL = Counter(
    "stock_operations_total",
    "库存操作次数（按操作类型与结果）",
    ["op", "result"],
)

# decision: pass（放行）/ reject（闸门拦截）/ fail_open（无投影或 Redis 异常）
STOCK_GATE_DECISIONS_TOTAL = Counter(
    "stock_gate_decisions_total",
    "库存闸门决策次数",
    ["decision"],
)

# state: hit / miss / null（命中空值缓存）/ error（Redis 不可用，走了降级）
#
# **口径是一次业务查询，不是一次 Redis 调用。** `hit/miss/null` 由
# `ProductService.get_detail` 在返回前记一次；`error` 由 `ProductCache.get`
# 在 Redis 异常时记。不能都放在 cache 层：`get_detail` 的击穿保护会二次
# 读缓存（抢锁后再查一遍），`wait_for_rebuild` 还会轮询 10 次——按调用次数
# 计数会把分母放大好几倍，命中率被系统性低估。
#
# `error` 也必须与 `miss` 分开：合并的话 Redis 挂掉会让命中率掉到 0，
# 面板上分不清「缓存没生效」和「缓存连不上」，而这两者的处置方式相反。
# 命中率的分母按 `hit + miss + null` 算，把 error 剔除。
CACHE_LOOKUPS_TOTAL = Counter(
    "cache_lookups_total",
    "商品详情查询的缓存结果（按业务查询计）",
    ["state"],
)

OUTBOX_PENDING = Gauge(
    "outbox_pending",
    "outbox 待投递消息数（按状态）",
    ["status"],
)

# 入队次数（按事件类型）。与 outbox_pending 一起看：入队持续增长而 SENT
# 不动，说明 relay 卡住或 broker 不可达。
OUTBOX_ENQUEUED_TOTAL = Counter(
    "outbox_enqueued_total",
    "outbox 入队事件数",
    ["event_type"],
)

# relay 的投递结果：sent / retry / failed。
# `retry` 持续增长但 `sent` 不涨 = broker 或网络有问题，而不是业务量问题。
OUTBOX_PUBLISHED_TOTAL = Counter(
    "outbox_published_total",
    "outbox 投递结果",
    ["result"],
)

# 消费结果：ok / duplicate / failed / invalid。
# `failed` 增长意味着消息进了 DLQ，必须告警；`duplicate` 增长是正常现象
# （relay 至少一次投递），只要 handler 幂等就没有副作用。
CONSUMER_EVENTS_TOTAL = Counter(
    "consumer_events_total",
    "事件消费结果",
    ["queue", "result"],
)

# 兑换码流转：issued / redeemed。
# issued 涨而 redeemed 不涨，说明用户拿到码但没核销（或核销入口有问题）。
VIRTUAL_CODES_TOTAL = Counter(
    "virtual_codes_total",
    "虚拟道具兑换码流转数量",
    ["action"],
)

# 数据库连接池。`checked_out` 接近 `size + overflow` 时，请求会开始排队：
# 这是「P99 突然变高但 CPU 不高」最常见的原因，必须在面板上可见。
DB_POOL_CHECKED_OUT = Gauge("db_pool_checked_out", "SQLAlchemy 连接池当前借出的连接数")
DB_POOL_SIZE = Gauge("db_pool_size", "SQLAlchemy 连接池常驻容量")
DB_POOL_OVERFLOW = Gauge("db_pool_overflow", "SQLAlchemy 连接池已启用的溢出连接数")

OUTBOX_COLLECT_ERRORS_TOTAL = Counter(
    "outbox_collect_errors_total",
    "outbox 积压采集失败次数",
)

# T13 会写入这三种状态。提前列出来是为了「某个状态被清空后能归零」——
# Gauge 的 labels 一旦 set 过就不会消失，不清零会让面板永远显示最后一次的值。
_OUTBOX_STATUSES = ("PENDING", "SENT", "FAILED")

# 上次真正查库的时刻（monotonic）。用模块级 float 而不是 asyncio.Lock：
# 并发抓取最多多查一次 COUNT(*)，不值得为此引入一个跨事件循环的锁对象
# （测试里每个用例一个 loop，跨 loop 复用的 Lock 会直接报错）。
_last_outbox_refresh = 0.0


# ── HTTP 中间件 ───────────────────────────────────────────────────────────


class MetricsMiddleware:
    """纯 ASGI 中间件。

    不用 `BaseHTTPMiddleware`：后者会对每个请求额外起一个 task 和一个
    memory stream，压测时这份开销会进到耗时统计里，让「应用有多快」这个
    问题失去意义。
    """

    def __init__(self, app: Callable[..., Awaitable[None]]) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http" or scope.get("path") == METRICS_PATH:
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "UNKNOWN")
        started = time.perf_counter()
        # 默认 500：如果下游直接抛异常（没走到 response.start），
        # 这个请求最终会由异常处理器变成 500，先记成 500 才是对的。
        status = 500

        async def send_wrapper(message: dict) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        HTTP_IN_PROGRESS.inc()
        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            HTTP_IN_PROGRESS.dec()
            elapsed = time.perf_counter() - started
            # `route` 由 Starlette 在匹配成功后写入 scope；404 时不存在。
            route = scope.get("route")
            path = getattr(route, "path", None) or "__unmatched__"
            HTTP_REQUESTS_TOTAL.labels(method, path, str(status)).inc()
            HTTP_REQUEST_DURATION.labels(method, path).observe(elapsed)


# ── outbox 积压采集 ───────────────────────────────────────────────────────


async def refresh_outbox_pending() -> None:
    """把 `outbox` 各状态的行数写进 Gauge。

    T13 之前 `outbox` 表还不存在。用 `Base.metadata.tables` 判断而不是
    「查一次、失败就吞」：前者是内存判断，不产生任何数据库往返；后者会让
    每次抓取都白打一次失败的 SQL，还往错误日志里刷屏。
    """
    global _last_outbox_refresh

    if "outbox" not in Base.metadata.tables:
        return

    now = time.monotonic()
    if now - _last_outbox_refresh < OUTBOX_REFRESH_INTERVAL:
        return
    _last_outbox_refresh = now

    try:
        async with asyncio.timeout(OUTBOX_QUERY_TIMEOUT):
            async with SessionLocal() as session:
                rows = (
                    await session.execute(
                        text("SELECT status, COUNT(*) FROM outbox GROUP BY status")
                    )
                ).all()
    except Exception as exc:  # noqa: BLE001 — 监控采集失败不能影响抓取
        OUTBOX_COLLECT_ERRORS_TOTAL.inc()
        logger.warning(
            "outbox pending collection failed",
            extra={"extra_fields": {"err": type(exc).__name__}},
        )
        return

    counts = {str(row[0]): int(row[1]) for row in rows}

    # 先把实际出现的状态全部写进去，再给「这轮没出现」的已知状态补 0。
    # 反过来写（只遍历已知状态）会让 T13 之后新增的状态永远不出现在指标里，
    # 而验收要的正是「`status <> 'SENT'` 全部可见」——包括 FAILED 这类
    # 平时不出现、一出就是事故的状态。
    for status, count in counts.items():
        OUTBOX_PENDING.labels(status).set(count)
    for status in _OUTBOX_STATUSES:
        if status not in counts:
            OUTBOX_PENDING.labels(status).set(0)


# ── 端点 ──────────────────────────────────────────────────────────────────


async def metrics_endpoint(_: Request) -> Response:
    """`GET /metrics`。

    采集放在渲染之前：Gauge 是「此刻的值」，而 counters 是累计量，两者的
    时间点对齐才有意义（否则面板上会出现「积压为 0 但刚投递成功」的错位）。
    """
    await refresh_outbox_pending()
    refresh_db_pool()
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


# ── 供业务层调用的薄封装 ──────────────────────────────────────────────────


def observe_stock_op(op: str, result: str) -> None:
    """库存操作计数。`op` / `result` 的取值见指标定义处的注释。"""
    STOCK_OPERATIONS_TOTAL.labels(op, result).inc()


def observe_gate(decision: str) -> None:
    STOCK_GATE_DECISIONS_TOTAL.labels(decision).inc()


def observe_cache(state: str) -> None:
    """缓存结果计数。

    `hit/miss/null` 在业务层记（一次查询记一次），`error` 在缓存层记
    （Redis 调用失败）。两者混在一层做都会让口径变形，理由见指标定义处。
    """
    CACHE_LOOKUPS_TOTAL.labels(state).inc()


def observe_outbox_enqueued(event_type: str) -> None:
    OUTBOX_ENQUEUED_TOTAL.labels(event_type).inc()


def observe_outbox_published(result: str) -> None:
    """`result`: sent / retry / failed。"""
    OUTBOX_PUBLISHED_TOTAL.labels(result).inc()


def observe_consumer_event(queue: str, result: str) -> None:
    """`result`: ok / duplicate / failed / invalid。"""
    CONSUMER_EVENTS_TOTAL.labels(queue, result).inc()


def observe_virtual_code(action: str, count: int = 1) -> None:
    """`action`: issued / redeemed。"""
    VIRTUAL_CODES_TOTAL.labels(action).inc(count)


def refresh_db_pool() -> None:
    """抓取时同步一次连接池状态。

    纯内存读取（QueuePool 的计数器），不发 SQL。放在抓取路径而不是定时
    线程：没有抓取就没有观测者，没必要空转。
    """
    pool = engine.pool
    try:
        DB_POOL_CHECKED_OUT.set(pool.checkedout())
        DB_POOL_SIZE.set(pool.size())
        DB_POOL_OVERFLOW.set(pool.overflow())
    except Exception:  # noqa: BLE001 — 监控采集不能影响抓取
        logger.warning("db pool metrics collection failed", exc_info=True)


def sample(name: str, **labels: Any) -> float | None:
    """读一个样本值，测试用。

    生产代码不要用它：直接读注册表等于绕过了指标的生命周期管理。
    """
    from prometheus_client import REGISTRY

    return REGISTRY.get_sample_value(name, labels or None)
