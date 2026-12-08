"""订单接口。

三件事按顺序发生，顺序不能换：

1. **闸门**（`StockGate`）先看 Redis 投影，明确不足就直接拒，不进事务
2. **预占事务**：幂等键 → 价格快照 → 逐 SKU 条件扣减 → `CREATED→RESERVED`
3. **提交后**才写 Redis 投影（由 `register_after_commit` 保证，见 `database.py`）

`GET /orders/{order_no}` 对他人的订单返回 404 而不是 403：403 等于承认
「这个订单号存在」，可以被用来枚举系统里的订单。

**支付是唯一允许在路由层手动 `commit()` 的接口**。`PAYING` 必须在结算之前
落库，否则结算失败时没有任何任务能扫到这笔订单（§4.5 / §5.2）。
"""

import hmac
import logging
from typing import Annotated

from fastapi import APIRouter, Header, Path, Query, Response, status

from app.config import settings
from app.core.exceptions import AppError, ConflictError, UnauthorizedError
from app.dependencies import (
    CurrentUser,
    DBSession,
    OrderServiceDep,
    PaymentServiceDep,
    PurchaseLimitGateDep,
    StockGateDep,
)
from app.models.order import OrderState
from app.schemas import (
    BoxDrawItem,
    BoxRevealResponse,
    OrderCreate,
    OrderResponse,
    OrderSummary,
    Page,
    PageMeta,
)
from app.services.blindbox import reveal_for_order
from app.services.order import InsufficientStock, ReserveOutcome
from app.services.payment import SettlementFailed
from app.services.projection import GateDecision

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/orders", tags=["Orders"])


def _replay(outcome: ReserveOutcome, response: Response) -> OrderResponse:
    """重放已有订单：成功单返回 200，被拒单仍然是 409。

    **被拒单不能伪装成 200**：客户端按状态码分支，看到 2xx 就会认为下单
    成功，而订单实际上是 `REJECTED`。重试携带同一个 `Idempotency-Key`
    的场景（超时重发、用户连点）里，这种误判会直接变成客诉。
    """
    if outcome.order.state is OrderState.REJECTED:
        raise ConflictError(
            "库存不足",
            code="OUT_OF_STOCK",
            details={
                "source": "replay",
                "order_no": outcome.order.order_no,
                "state": OrderState.REJECTED.value,
            },
        )
    response.status_code = status.HTTP_200_OK
    return OrderResponse.model_validate(outcome.order)


@router.post("", response_model=OrderResponse, status_code=status.HTTP_201_CREATED)
async def create_order(
    payload: OrderCreate,
    current_user: CurrentUser,
    service: OrderServiceDep,
    gate: StockGateDep,
    limit_gate: PurchaseLimitGateDep,
    response: Response,
    idem_key: Annotated[
        str, Header(alias="Idempotency-Key", min_length=8, max_length=64)
    ],
) -> OrderResponse:
    """下单。

    `Idempotency-Key` 必填：没有它，网络抖动导致的重发会变成两个真实订单。
    客户端可以用请求 UUID，重试时原样带上。

    **顺序：幂等重放 → 闸门 → 预占。** 重放放在最前面不是优化，是正确性：
    售罄后重试时投影已经是 0，先过闸门会把一笔已经成功的订单判成 409。
    """
    # ① 幂等重放：命中就返回原订单，不再过闸门、不再扣库存
    existing = await service.replay_if_exists(current_user.id, idem_key)
    if existing is not None:
        return _replay(existing, response)

    # ② 限购前置：只读 Redis 计数，明确超限直接拒；数据库仍是最终裁决
    requirements = await service.purchase_requirements(
        [(item.sku_id, item.qty) for item in payload.items]
    )
    await limit_gate.check(user_id=current_user.id, requirements=requirements)

    # ③ 库存闸门：只读 Redis，明确不足时直接拒，连 DB 连接都不用取
    for item in payload.items:
        if await gate.check(item.sku_id, item.qty) is GateDecision.REJECT:
            raise ConflictError(
                "库存不足",
                code="OUT_OF_STOCK",
                details={"source": "gate", "sku_id": str(item.sku_id)},
            )

    # ④ 预占事务
    try:
        outcome = await service.reserve(
            user_id=current_user.id,
            items=[(item.sku_id, item.qty) for item in payload.items],
            idem_key=idem_key,
            address=payload.address,
        )
    except InsufficientStock as exc:
        raise ConflictError(
            "库存不足",
            code="OUT_OF_STOCK",
            details={
                "source": "mysql",
                # 留痕成功才有单号；留痕失败（None）时不要伪造一个
                "order_no": exc.order_no,
                "state": "REJECTED",
            },
        ) from exc

    # 幂等命中：库存没有第二次扣减，语义上是「取回已创建的订单」，
    # 用 200 而不是 201，客户端不必区分「新建」还是「重放」。
    if not outcome.created:
        return _replay(outcome, response)

    return OrderResponse.model_validate(outcome.order)


@router.post(
    "/{order_no}/cancel",
    response_model=OrderResponse,
    responses={
        409: {"description": "支付进行中（PAYMENT_IN_PROGRESS）/ 状态不可取消"},
    },
)
async def cancel_order(
    order_no: Annotated[str, Path(min_length=1, max_length=32)],
    current_user: CurrentUser,
    service: OrderServiceDep,
) -> OrderResponse:
    """取消订单：`RESERVED → CANCELLED` + 归还库存（同一事务）。

    **已取消的订单再调返回 200，不是 409。** 网络抖动导致的重复请求、
    用户在结果页连点两下，都不该看到「错误」；而库存也不会第二次归还
    （`transition` 的 `WHERE state='RESERVED'` 就是幂等锚点）。

    `PAYING` 取消返回 409 `PAYMENT_IN_PROGRESS`——`PAYING` 没有到
    `CANCELLED` 的边（§5.1）。允许它就是「钱已扣、单已关」。
    """
    user_id = current_user.id
    order = await service.cancel(order_no, user_id)
    return OrderResponse.model_validate(order)


@router.post(
    "/{order_no}/pay",
    response_model=OrderResponse,
    status_code=status.HTTP_200_OK,
    responses={
        202: {"description": "支付已受理，结算未完成，等待回调重试"},
        409: {"description": "订单不存在 / 状态不可支付 / 已过期"},
    },
)
async def pay_order(
    order_no: Annotated[str, Path(min_length=1, max_length=32)],
    current_user: CurrentUser,
    payment: PaymentServiceDep,
    session: DBSession,
    response: Response,
) -> OrderResponse:
    """发起支付并（桩网关）立即结算。

    两段提交，中间有一个真实的 `PAYING` 窗口：

    ```
    start()  → RESERVED → PAYING  ← 这里 commit
    settle() → PAYING → PAID + reserved→sold（同一事务）
    ```

    `commit()` 必须放在路由层，不能交给 `get_db` 收口：`get_db` 在响应
    返回之后才提交，而 `settle()` 需要「已提交的 `PAYING`」作为输入——
    否则结算失败时那笔订单根本不在 `PAYING` 的扫描范围内（§4.5）。
    """
    # **先把 id 取出来**：`settle()` 失败时会 rollback，把 `current_user`
    # 这个 ORM 对象 expire 掉；之后再访问 `current_user.id` 会在同步属性
    # 访问里触发一次 SELECT，异步上下文直接 `MissingGreenlet`。
    user_id = current_user.id

    intent = await payment.start(order_no, user_id)
    await session.commit()

    try:
        paid = await payment.settle(order_no)
    except SettlementFailed:
        # 网关侧很可能已扣款，本地结算失败。返回 202 而不是 5xx/4xx：
        # 后两者会让客户端认为「支付失败」，引导用户再付一次。
        # 订单留在 `PAYING`，由回调重投或 `pay_timeout`（T12）收敛。
        response.status_code = status.HTTP_202_ACCEPTED
        pending = await payment.get_for_user(order_no, user_id)
        return OrderResponse.model_validate(pending)

    logger.info(
        "payment settled order_no=%s payment_id=%s",
        order_no,
        intent.payment_id,
    )
    return OrderResponse.model_validate(paid)


@router.post(
    "/{order_no}/pay/callback",
    response_model=OrderResponse,
    responses={
        401: {"description": "回调签名不合法"},
        503: {"description": "结算失败，等待网关重投"},
    },
)
async def payment_callback(
    order_no: Annotated[str, Path(min_length=1, max_length=32)],
    payment: PaymentServiceDep,
    signature: Annotated[str, Header(alias="X-Payment-Signature")],
) -> OrderResponse:
    """网关回调：只做结算，可以重复投递。

    **没有用户鉴权**——网关不是用户。安全性靠验签，且这个端点的能力被
    压到最小：只能把一笔**已经是 `PAYING`** 的订单推成 `PAID`，既不能
    造单也不能改金额。重复投递由 `settle()` 的条件更新吸收。
    """
    if not hmac.compare_digest(
        signature.encode(), settings.payment_callback_secret.encode()
    ):
        raise UnauthorizedError("回调签名不合法", code="INVALID_SIGNATURE")

    try:
        order = await payment.settle(order_no)
    except SettlementFailed as exc:
        # 用 503 而不是 4xx：网关见到 4xx 会判定「永久失败」不再重投，
        # 那笔已扣款的订单就永远停在 `PAYING` 上，没有任何任务能救它。
        raise AppError(
            "结算失败，请稍后重试",
            code="SETTLEMENT_FAILED",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            details={"order_no": order_no},
        ) from exc

    return OrderResponse.model_validate(order)


@router.get("", response_model=Page[OrderSummary])
async def list_orders(
    current_user: CurrentUser,
    service: OrderServiceDep,
    page: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> Page[OrderSummary]:
    """我的订单，按创建时间倒序。走 `idx_user_created`。"""
    orders, total = await service.list_for_user(current_user.id, page=page, size=size)
    return Page[OrderSummary](
        items=[OrderSummary.model_validate(order) for order in orders],
        meta=PageMeta(total=total, page=page, size=size),
    )


@router.get("/{order_no}/box", response_model=BoxRevealResponse)
async def reveal_box(
    order_no: Annotated[str, Path(min_length=1, max_length=32)],
    current_user: CurrentUser,
    service: OrderServiceDep,
    session: DBSession,
) -> BoxRevealResponse:
    """开盒：支付后才返回抽到的款式。

    未支付时 `revealed=false`、`draws` 为空——抽盒结果在预占时已经落库，
    但对未付款用户不可见，避免「抽到隐藏款不付款」占住稀缺款。
    """
    order = await service.get_for_user(order_no, current_user.id)
    revealed, draws = await reveal_for_order(session, order)
    return BoxRevealResponse(
        revealed=revealed,
        order_no=order_no,
        draws=[BoxDrawItem(**draw) for draw in draws],
        message=None if revealed else "支付后开盒",
    )


@router.get("/{order_no}", response_model=OrderResponse)
async def get_order(
    order_no: Annotated[str, Path(min_length=1, max_length=32)],
    current_user: CurrentUser,
    service: OrderServiceDep,
) -> OrderResponse:
    order = await service.get_for_user(order_no, current_user.id)
    return OrderResponse.model_validate(order)
