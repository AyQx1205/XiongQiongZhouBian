"""应用入口。

装配顺序有讲究：

1. `setup_logging()` 必须在任何 logger 取用之前执行，否则早期日志会走
   uvicorn 的默认 handler（非 JSON）。
2. `RequestContextMiddleware` 用 `add_middleware` 挂在最外层，保证所有
   响应（包括 500）都带 `X-Request-ID`。
3. 异常处理器在中间件之后注册，处理中间件内层抛出的业务异常。
4. 业务路由统一挂 `/api/v1`；健康检查不挂版本前缀——运维脚本不该跟着
   业务 API 一起升级。

lifespan 里做两件事（§4.4.4 / §4.4.5）：

- **启动时全量重建投影**：进程重启后 Redis 可能还是旧数据（甚至被 FLUSH 过）
- **启动缺失检测协程**：每 60s 补回被 `DEL` 掉的 Key，否则该 SKU 会永久
  fail-open、削峰永久失效
"""

import asyncio
import logging
from contextlib import asynccontextmanager, suppress

import redis.asyncio as aioredis
from fastapi import APIRouter, FastAPI

from app.config import settings
from app.core.exceptions import register_exception_handlers
from app.core.health import router as health_router
from app.core.logging import RequestContextMiddleware, setup_logging
from app.core.metrics import (
    METRICS_PATH,
    MetricsMiddleware,
    metrics_endpoint,
)
from app.database import SessionLocal, engine
from app.routers import auth, codes, orders, products, users
from app.services.projection import StockProjection

setup_logging("DEBUG" if settings.debug else "INFO")
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # from_url 是惰性的，这里不会因为 Redis 没起而启动失败——
    # 那是刻意的：Redis 是软依赖（§2.4），挂了服务也要能启动。
    app.state.redis = aioredis.from_url(settings.redis_url, decode_responses=True)
    app.state.projection = StockProjection(app.state.redis, SessionLocal)

    detector: asyncio.Task | None = None
    try:
        # 启动重建失败不能阻止服务启动：投影不是正确性的前提，
        # 只是削峰手段。失败了就是暂时没削峰，DB 仍然兜得住。
        with suppress(Exception):
            await app.state.projection.rebuild_all()

        detector = asyncio.create_task(
            app.state.projection.run_missing_detector(interval=60.0),
            name="projection-missing-detector",
        )
        yield
    finally:
        if detector is not None:
            detector.cancel()
            with suppress(asyncio.CancelledError):
                await detector
        await app.state.redis.aclose()
        await engine.dispose()


app = FastAPI(
    title="Ecommerce Backend",
    description="High-concurrency e-commerce backend (modular monolith)",
    version="0.1.0",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)

# 后加的中间件在**外层**：Metrics 必须包住 RequestContext，
# 否则 RequestContext 内部兜底生成的 500 响应到不了 Metrics，
# 错误率会永远偏低（而错误率偏低比偏高危险得多）。
app.add_middleware(RequestContextMiddleware)
app.add_middleware(MetricsMiddleware)
register_exception_handlers(app)

app.include_router(health_router)

# 监控端点不挂 `/api/v1`：Prometheus 的抓取路径写死在配置文件里，
# 不该跟着业务 API 一起升版本。也不进 OpenAPI——它不是给人调的。
app.add_route(METRICS_PATH, metrics_endpoint, include_in_schema=False)

api_v1 = APIRouter(prefix="/api/v1")
api_v1.include_router(auth.router)
api_v1.include_router(users.router)
api_v1.include_router(products.router)
api_v1.include_router(orders.router)
api_v1.include_router(codes.router)
app.include_router(api_v1)
