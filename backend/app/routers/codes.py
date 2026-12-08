"""虚拟道具接口：兑换码核销。"""

import logging

from fastapi import APIRouter

from app.config import settings
from app.core.exceptions import TooManyRequestsError
from app.core.ratelimit import RateLimiter
from app.dependencies import CurrentUser, DBSession, RedisClient
from app.schemas import CodeRedeemRequest, CodeRedeemResponse
from app.services.virtual import redeem_code

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/codes", tags=["Virtual Codes"])


@router.post(
    "/redeem",
    response_model=CodeRedeemResponse,
    summary="核销虚拟道具兑换码",
)
async def redeem(
    payload: CodeRedeemRequest,
    current_user: CurrentUser,
    session: DBSession,
    redis: RedisClient,
) -> CodeRedeemResponse:
    """一次性核销：只能核销发放给当前用户、且尚未使用的码。

    限流放在最前面：核销是「猜码」的主要入口，暴力尝试必须在触达数据库
    之前被挡住。Redis 不可用时 fail-open（放行），这是加固手段而不是正确性
    依赖——真正的一致性由 `redeem_code` 的行锁与状态迁移保证。
    """
    limiter = RateLimiter(
        redis,
        scope="redeem",
        limit=settings.redeem_rate_limit,
        window_seconds=settings.redeem_rate_window_seconds,
    )
    if not await limiter.hit(str(current_user.id)):
        raise TooManyRequestsError("操作过于频繁，请稍后再试", code="RATE_LIMITED")

    code = await redeem_code(session, user_id=current_user.id, code=payload.code)
    return CodeRedeemResponse(
        sku_id=code.sku_id,
        redeemed_at=code.redeemed_at,
    )
