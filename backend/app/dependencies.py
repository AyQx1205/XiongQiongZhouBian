"""FastAPI 依赖装配。

搬迁自 `services/user-service/app/dependencies.py`，改动三处：

1. `get_db` 直接复用 `app.database` 的实现（唯一的事务边界定义处），
   这里 re-export 而不是重写，保证 `dependency_overrides` 覆盖的是同一个对象。
2. `get_redis` 取 lifespan 里建好的连接池，而不是每个请求新建 client。
3. `OAuth2PasswordBearer` 的 `tokenUrl` 带上 `/api/v1` 前缀，Swagger 的
   Authorize 按钮才能用。
"""

import uuid
from typing import Annotated

import redis.asyncio as aioredis
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.exceptions import ForbiddenError
from app.database import SessionLocal, get_db
from app.models import User, UserRole
from app.repositories.product import ProductRepository
from app.repositories.user import UserRepository
from app.services.cache import ProductCache
from app.services.limit import PurchaseLimitGate
from app.services.order import OrderService
from app.services.payment import PaymentService
from app.services.product import ProductService
from app.services.projection import StockGate, StockProjection
from app.services.user import UserService

__all__ = [
    "CurrentUser",
    "AdminUser",
    "DBSession",
    "OrderServiceDep",
    "PaymentServiceDep",
    "ProductServiceDep",
    "RedisClient",
    "StockGateDep",
    "UserRepo",
    "UserServiceDep",
    "get_current_active_user",
    "get_current_user",
    "get_db",
    "get_limit_gate",
    "get_order_service",
    "get_payment_service",
    "get_product_repository",
    "get_product_service",
    "get_projection",
    "get_redis",
    "get_stock_gate",
    "get_user_repository",
    "get_user_service",
    "oauth2_scheme",
    "require_admin",
]

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login")


async def get_redis(request: Request) -> aioredis.Redis:
    """复用 lifespan 建立的连接池。

    每个请求新建 `Redis.from_url` 会创建一条新连接再关闭，高并发下等于把
    连接管理交给 GC。lifespan 里建一个、全局共享，是这个项目的既定做法。
    """
    return request.app.state.redis


async def get_user_repository(
    session: Annotated[AsyncSession, Depends(get_db)],
) -> UserRepository:
    return UserRepository(session)


async def get_current_user(
    token: Annotated[str, Depends(oauth2_scheme)],
    repo: Annotated[UserRepository, Depends(get_user_repository)],
) -> User:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(
            token,
            settings.secret_key,
            algorithms=[settings.algorithm],
        )
        user_id: str = payload.get("sub")
        if user_id is None:
            raise credentials_exception
        # 必须校验 type（审计 SEC-02）：`create_refresh_token` 与 access token
        # 用同一把密钥签名，只靠 exp 区分。7 天有效的 refresh token 若能当
        # access token 用，短有效期的意义就没了——下单/支付这类写接口尤其不能接受。
        if payload.get("type") != "access":
            raise credentials_exception
    except JWTError:
        raise credentials_exception

    user = await repo.get_by_id(uuid.UUID(user_id))
    if user is None:
        raise credentials_exception
    return user


async def get_current_active_user(
    current_user: Annotated[User, Depends(get_current_user)],
) -> User:
    if not current_user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is disabled",
        )
    return current_user


async def require_admin(
    current_user: Annotated[User, Depends(get_current_active_user)],
) -> User:
    """管理员守卫：普通用户调用管理动作返回 403。

    角色从数据库读（`get_current_user` 每请求加载一次用户），而不是塞进
    JWT：token 签发后角色被降级时，旧 token 不该继续拥有管理权限。
    """
    if current_user.role is not UserRole.ADMIN:
        raise ForbiddenError("需要管理员权限", code="ADMIN_REQUIRED")
    return current_user


async def get_user_service(
    repo: Annotated[UserRepository, Depends(get_user_repository)],
) -> UserService:
    return UserService(repo)


async def get_product_repository(
    session: Annotated[AsyncSession, Depends(get_db)],
) -> ProductRepository:
    return ProductRepository(session)


async def get_product_cache(
    redis: Annotated[aioredis.Redis, Depends(get_redis)],
) -> ProductCache:
    return ProductCache(redis)


async def get_product_service(
    repo: Annotated[ProductRepository, Depends(get_product_repository)],
    cache: Annotated[ProductCache, Depends(get_product_cache)],
) -> ProductService:
    return ProductService(repo, cache)


async def get_projection(request: Request) -> StockProjection:
    """取 lifespan 建好的投影实例。

    `ASGITransport` 跑集成测试时不会执行 lifespan，`app.state.projection`
    可能不存在——此时按同一套连接池临时补一个，而不是让接口 500。
    投影是旁路组件，缺了它顶多少一层削峰，不该影响下单。
    """
    projection = getattr(request.app.state, "projection", None)
    if projection is None:
        projection = StockProjection(request.app.state.redis, SessionLocal)
        request.app.state.projection = projection
    return projection


async def get_stock_gate(
    redis: Annotated[aioredis.Redis, Depends(get_redis)],
) -> StockGate:
    return StockGate(redis)


async def get_limit_gate(
    redis: Annotated[aioredis.Redis, Depends(get_redis)],
) -> PurchaseLimitGate:
    return PurchaseLimitGate(redis)


async def get_order_service(
    session: Annotated[AsyncSession, Depends(get_db)],
    projection: Annotated[StockProjection, Depends(get_projection)],
) -> OrderService:
    return OrderService(session, projection)


async def get_payment_service(
    session: Annotated[AsyncSession, Depends(get_db)],
) -> PaymentService:
    """支付不需要投影：结算只动 `reserved/sold`，`available` 不变（§4.5）。"""
    return PaymentService(session)


# Type aliases for cleaner endpoint signatures
DBSession = Annotated[AsyncSession, Depends(get_db)]
RedisClient = Annotated[aioredis.Redis, Depends(get_redis)]
UserRepo = Annotated[UserRepository, Depends(get_user_repository)]
CurrentUser = Annotated[User, Depends(get_current_active_user)]
AdminUser = Annotated[User, Depends(require_admin)]
UserServiceDep = Annotated[UserService, Depends(get_user_service)]
ProductServiceDep = Annotated[ProductService, Depends(get_product_service)]
OrderServiceDep = Annotated[OrderService, Depends(get_order_service)]
PurchaseLimitGateDep = Annotated[PurchaseLimitGate, Depends(get_limit_gate)]
PaymentServiceDep = Annotated[PaymentService, Depends(get_payment_service)]
StockGateDep = Annotated[StockGate, Depends(get_stock_gate)]
