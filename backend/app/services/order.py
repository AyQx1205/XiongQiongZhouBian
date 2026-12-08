"""订单状态机与预占事务。

两个必须守住的点：

1. **状态迁移只能走 `transition()`**。条件更新把「判断当前状态」与「改成新状态」
   合并为一次原子操作；先查后改在并发下会出现两个流程都读到 `RESERVED`
   然后各自迁移的窗口。
2. **`PAYING` 没有到 `CANCELLED` 的边**。允许它会出现「钱已扣、单已关」——
   这是整个状态机里唯一一条一旦写错就很难靠测试发现、但线上必然出事故的边。
"""

import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from functools import partial

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.exceptions import BadRequestError, ConflictError, NotFoundError
from app.core.metrics import observe_stock_op
from app.database import register_after_commit
from app.models.infra import IdempotencyKey
from app.models.inventory import Inventory
from app.models.order import Order, OrderItem, OrderState
from app.models.product import Product, ProductKind, ProductStatus, Sku
from app.services.blindbox import BlindBoxSoldOut, draw_for_order, release_draws
from app.services.clock import db_now
from app.services.inventory import StockResult, release_stock, reserve_stock
from app.services.limit import (
    CACHE_TTL_SECONDS,
    PurchaseRequirement,
    aggregate_requirements,
    count_address_accounts,
    enforce_purchase_limits,
    hash_address,
    limit_key,
    per_product_quantities,
    product_ids_for_skus,
    release_purchase_quota,
)
from app.services.projection import StockProjection

logger = logging.getLogger(__name__)

# 订单有效期 / 支付死线（§5.2：pay_deadline 必须显著小于 expire_at）
ORDER_TTL = timedelta(minutes=15)
PAY_DEADLINE = timedelta(seconds=90)


class InvalidTransition(Exception):
    """非法状态迁移。用异常而不是 assert —— `python -O` 会把 assert 整个移除。"""


# 唯一的合法边集合（§5.1）
VALID_TRANSITIONS: dict[OrderState, set[OrderState]] = {
    OrderState.CREATED: {OrderState.RESERVED, OrderState.REJECTED},
    OrderState.RESERVED: {OrderState.PAYING, OrderState.CANCELLED},
    OrderState.PAYING: {OrderState.PAID, OrderState.RESERVED},
    OrderState.PAID: {OrderState.FULFILLED},
    OrderState.FULFILLED: {OrderState.COMPLETED},
    OrderState.COMPLETED: set(),
    OrderState.CANCELLED: set(),
    OrderState.REJECTED: set(),
}


class InsufficientStock(Exception):
    def __init__(
        self, sku_id: uuid.UUID, available: int, *, order_no: str | None = None
    ) -> None:
        super().__init__(f"SKU {sku_id} 可用库存不足（{available}）")
        self.sku_id = sku_id
        self.available = available
        # 留痕成功后回填：接口层要把它放进 409 的 details，
        # 否则用户投诉「我明明点到了」时客服手里没有任何单号可查。
        self.order_no = order_no


@dataclass
class ReserveOutcome:
    order: Order
    created: bool  # False 表示命中幂等键，返回的是原订单


@dataclass(frozen=True)
class PricedItem:
    """下单明细：价格快照 + 商品维度信息（限购要按 product 聚合）。"""

    sku_id: uuid.UUID
    qty: int
    price: Decimal
    product_id: uuid.UUID
    max_per_user: int | None
    kind: ProductKind
    odds_version: int


def generate_order_no(now: datetime | None = None) -> str:
    """`yyyyMMddHHmmss` + 10 位随机 hex：时间有序便于排查，随机位防碰撞。

    时间前缀应传 **DB 时钟**（`services/clock.db_now`），否则运维按订单号
    推断时间时，看到的可能是另一个时区的时间。
    """
    return f"{(now or datetime.now()):%Y%m%d%H%M%S}{secrets.token_hex(5)}"


def _mysql_error_code(exc: Exception) -> int | None:
    orig = getattr(exc, "orig", None)
    args = getattr(orig, "args", None)
    return args[0] if args and isinstance(args[0], int) else None


def _is_duplicate_idempotency_key(exc: IntegrityError) -> bool:
    """只把「幂等键冲突」当成幂等成功，其它唯一键冲突照抛。

    订单主键（order_no）也可能冲突，把它当成幂等成功会让用户拿到一个
    别的订单号——必须区分。
    """
    if _mysql_error_code(exc) != 1062:
        return False
    return "idempotency_keys" in str(exc.orig)


def _is_deadlock(exc: OperationalError) -> bool:
    return _mysql_error_code(exc) in (1213, 1205)


class OrderService:
    def __init__(
        self,
        session: AsyncSession,
        projection: StockProjection | None = None,
    ) -> None:
        self.session = session
        # 投影是可选的：T07 的单元/集成测试直接构造 service 时不关心 Redis，
        # 传 None 就退化成「只写 MySQL」，正好也是 §4.4 允许的降级形态。
        self.projection = projection

    # ── 查询 ───────────────────────────────────────────────────────────────

    async def get_for_user(self, order_no: str, user_id: uuid.UUID) -> Order:
        """按 (订单号, 用户) 查。他人的订单返回 404 而不是 403。

        403 等于承认「这个订单号存在」，攻击者可以靠状态码差异枚举出
        系统里有哪些订单。404 把「不存在」和「不是你的」压成同一个结果。
        """
        order = await self.session.scalar(
            select(Order).where(Order.order_no == order_no, Order.user_id == user_id)
        )
        if order is None:
            raise NotFoundError("Order not found")
        return order

    async def list_for_user(
        self, user_id: uuid.UUID, *, page: int, size: int
    ) -> tuple[list[Order], int]:
        """「我的订单」：按 `created_at DESC` 分页。

        `order_no` 是显式的第二排序键。只按 `created_at` 排时，
        同毫秒创建的多个订单在不同页之间的相对顺序由 MySQL 决定，
        翻页会出现「第 1 页和第 2 页都有它」。代价是一次 filesort，
        但排序范围被 `user_id` 限定在单个用户的订单内，量级可控。
        """
        total = await self.session.scalar(
            select(func.count()).select_from(Order).where(Order.user_id == user_id)
        )
        rows = await self.session.scalars(
            select(Order)
            .where(Order.user_id == user_id)
            .order_by(Order.created_at.desc(), Order.order_no.desc())
            .limit(size)
            .offset((page - 1) * size)
        )
        return list(rows.all()), int(total or 0)

    # ── 状态机 ─────────────────────────────────────────────────────────────

    async def transition(
        self,
        order_no: str,
        from_state: OrderState,
        to_state: OrderState,
        **extra_values,
    ) -> bool:
        """条件更新迁移。返回 False 表示当前状态不是 `from_state`（已被处理）。"""
        if to_state not in VALID_TRANSITIONS.get(from_state, set()):
            raise InvalidTransition(f"{from_state} -> {to_state}")

        result = await self.session.execute(
            update(Order)
            .where(Order.order_no == order_no, Order.state == from_state)
            .values(state=to_state, updated_at=func.now(3), **extra_values)
        )
        return result.rowcount == 1

    # ── 取消 ───────────────────────────────────────────────────────────────

    async def cancel(self, order_no: str, user_id: uuid.UUID) -> Order:
        """用户取消：`RESERVED → CANCELLED` + 归还库存（同一事务）。

        **幂等**：已经是 `CANCELLED` 直接返回，不再归还第二次库存。
        重复归还是凭空造库存——比报错严重得多，而且守恒 CHECK 拦不住它
        （`available + reserved + sold = total` 仍然成立，只是 `total`
        被悄悄吹大了）。

        `PAYING` 用锁定读判断，而不是「条件更新失败后再重查」：REPEATABLE
        READ 下重查读到的是本事务的旧快照，会把「支付中」误报成「状态
        不对」，客户端就不知道该等还是该重新下单。理由同
        `PaymentService.start()`。
        """
        order = (
            await self.session.execute(
                select(Order)
                .where(Order.order_no == order_no, Order.user_id == user_id)
                .with_for_update()
            )
        ).scalar_one_or_none()

        if order is None:
            raise NotFoundError("Order not found")

        if order.state is OrderState.CANCELLED:
            # 幂等成功。客户端重试（网络抖动、用户连点）不该看到 409。
            return order

        if order.state is OrderState.PAYING:
            # §5.1：`PAYING` 没有到 `CANCELLED` 的边。允许它就是
            # 「钱已扣、单已关」——这个项目里最不能出现的一种终态。
            raise ConflictError("支付正在进行，无法取消", code="PAYMENT_IN_PROGRESS")

        if order.state is not OrderState.RESERVED:
            raise ConflictError(
                f"订单状态为 {order.state.value}，不可取消",
                code="ORDER_NOT_CANCELLABLE",
                details={"state": order.state.value},
            )

        if not await release_order(
            self.session,
            order,
            to_state=OrderState.CANCELLED,
            projection=self.projection,
        ):
            # 行已被 `FOR UPDATE` 锁住，此分支不可达；留着防「假设破了
            # 却继续往下跑」——真出现时宁可报错，也不要静默返回一个
            # 状态没变的订单给客户端。
            raise ConflictError("订单状态已变更", code="ORDER_STATE_CONFLICT")

        order.state = OrderState.CANCELLED
        return order

    # ── 预占（下单）────────────────────────────────────────────────────────

    async def reserve(
        self,
        *,
        user_id: uuid.UUID,
        items: list[tuple[uuid.UUID, int]],
        idem_key: str,
        address: str | None = None,
    ) -> ReserveOutcome:
        """完整预占事务（§4.2）。

        调用方不需要管事务：成功路径的提交由 `get_db` 统一收口，失败路径
        在这里回滚并另起事务记录 `REJECTED`。
        """
        if not items:
            observe_stock_op("reserve", "invalid")
            raise BadRequestError("订单至少需要一个 SKU", code="EMPTY_ORDER")

        for attempt in range(2):
            try:
                outcome = await self._reserve_once(user_id, items, idem_key, address)
            except IntegrityError as exc:
                if not _is_duplicate_idempotency_key(exc):
                    observe_stock_op("reserve", "error")
                    raise
                await self.session.rollback()
                outcome = await self._replay(user_id, idem_key)
                # `replay` 与 `ok` 分开：「请求量大但库存只动了一点」的常见
                # 原因就是客户端在重试，混在一起会让容量规划算出偏大的负载。
                observe_stock_op("reserve", "replay")
                return outcome
            except InsufficientStock as exc:
                observe_stock_op("reserve", "insufficient")
                await self.session.rollback()
                # 拒绝也要留痕（§4.3）：用户投诉「我明明点到了」时能查到原因。
                # 但闸门拒绝的请求不落库——那在 HTTP 层就已经被挡掉了。
                exc.order_no = await self._record_rejected(user_id, items, idem_key)
                raise
            except NotFoundError:
                observe_stock_op("reserve", "missing")
                raise
            except BadRequestError:
                observe_stock_op("reserve", "invalid")
                raise
            except OperationalError as exc:
                if not _is_deadlock(exc):
                    observe_stock_op("reserve", "error")
                    raise
                await self.session.rollback()
                if attempt == 1:
                    # 重试一次仍死锁 → 让客户端重试，而不是无限占着连接
                    observe_stock_op("reserve", "conflict")
                    raise ConflictError("系统繁忙，请重试", code="RETRY_LATER") from exc
                logger.warning("deadlock on reserve, retrying once")
            else:
                # 计数在 `flush` 之后、`commit` 之前。`commit` 由 `get_db`
                # 收口，那里没有拿到订单号的钩子；而提交失败（连接被掐）
                # 是进程级故障，会同时打崩所有请求，不会让这个计数失真到
                # 影响判断。
                observe_stock_op("reserve", "ok")
                return outcome

        raise AssertionError("unreachable")  # pragma: no cover

    async def _reserve_once(
        self,
        user_id: uuid.UUID,
        items: list[tuple[uuid.UUID, int]],
        idem_key: str,
        address: str | None = None,
    ) -> ReserveOutcome:
        # 时间戳统一取 DB 时钟：写 `expire_at` 的时钟必须和
        # `close_expired` 判过期的时钟（SQL `NOW(3)`）是同一个。
        now = await db_now(self.session)
        order_no = generate_order_no(now)

        # 1. 幂等兜底：唯一键冲突会在 flush 时抛 IntegrityError
        self.session.add(
            IdempotencyKey(user_id=user_id, idem_key=idem_key, order_no=order_no)
        )
        await self.session.flush()

        # 2. 价格快照 + 在售校验
        priced = await self._price_items(items)
        amount_total = sum((item.price * item.qty for item in priced), Decimal("0.00"))

        # 3. 地址风控：同一地址关联的账号过多 → 拒绝（启发式，宁可误伤）
        address_hash = hash_address(address)
        if address_hash is not None:
            product_ids = sorted({item.product_id for item in priced})
            accounts = await count_address_accounts(
                self.session,
                address_hash=address_hash,
                product_ids=product_ids,
                exclude_user_id=user_id,
            )
            if accounts >= settings.risk_address_user_limit:
                raise ConflictError(
                    "该收货地址关联的账号过多，订单已拦截",
                    code="RISK_ADDRESS_LIMIT",
                    details={
                        "product_ids": [str(pid) for pid in product_ids],
                        "accounts": accounts,
                    },
                )

        # 4. 限购：与库存同一套「条件更新 + 事务内占用」
        requirements = aggregate_requirements(
            [
                (item.sku_id, item.qty, item.product_id, item.max_per_user)
                for item in priced
            ]
        )
        await enforce_purchase_limits(
            self.session, user_id=user_id, requirements=requirements
        )

        now = await db_now(self.session)
        order = Order(
            order_no=order_no,
            user_id=user_id,
            state=OrderState.CREATED,
            amount_total=amount_total,
            expire_at=now + ORDER_TTL,
            created_at=now,
            updated_at=now,
            address_hash=address_hash,
            items=[
                OrderItem(
                    order_no=order_no,
                    sku_id=item.sku_id,
                    qty=item.qty,
                    price=item.price,
                )
                for item in priced
            ],
        )
        self.session.add(order)
        await self.session.flush()

        # 5. 逐 SKU 扣减。**必须按 sku_id 升序**：两个订单交叉持有 SKU 锁时，
        #    固定顺序能避免循环等待（死锁）。
        for item in priced:
            result = await reserve_stock(self.session, item.sku_id, item.qty)
            if result is StockResult.MISSING:
                # 没开售不是「抢不到」，是配置错误 —— 不落 REJECTED（§3.4）
                raise NotFoundError(f"SKU {item.sku_id} 未开售", code="SKU_NOT_ON_SALE")
            if result is not StockResult.OK:
                available = await self.session.scalar(
                    select(Inventory.available).where(Inventory.sku_id == item.sku_id)
                )
                raise InsufficientStock(item.sku_id, available or 0)

        # 5.5 盲盒抽款：与扣库存同一事务。所有款式售罄 → 视为库存不足，
        #     整单回滚，走 REJECTED 留痕（用户看到的原因仍是「抢不到」）。
        for item in priced:
            if item.kind is not ProductKind.BLIND_BOX:
                continue
            try:
                await draw_for_order(
                    self.session,
                    order_no=order_no,
                    product_id=item.product_id,
                    sku_id=item.sku_id,
                    qty=item.qty,
                )
            except BlindBoxSoldOut:
                observe_stock_op("reserve", "insufficient")
                raise InsufficientStock(item.sku_id, 0) from None

        # 6. CREATED → RESERVED
        if not await self.transition(order_no, OrderState.CREATED, OrderState.RESERVED):
            raise ConflictError("订单状态已变更", code="ORDER_STATE_CONFLICT")

        # 与刚执行的 UPDATE 对齐。`transition` 走的是 Core UPDATE，ORM 实例
        # 上的 `state` 是否被同步取决于 `synchronize_session` 的推断结果；
        # 直接赋成同一个值，比 `refresh()` 省一次 SELECT——这是下单热路径。
        order.state = OrderState.RESERVED

        await self.session.flush()
        self._schedule_projection([(item.sku_id, -item.qty) for item in priced])
        self._schedule_limit_bump(user_id, requirements)
        return ReserveOutcome(order=order, created=True)

    def _schedule_projection(self, deltas: list[tuple[uuid.UUID, int]]) -> None:
        """把「提交后更新投影」登记到当前 session。

        `deltas` 是**带符号的**增量：扣减传负、归还传正。符号直接对应
        `available` 的变化方向，调用方不需要记「这里是减还是加」——
        归还库存时忘了翻符号会让投影反向漂移，而漂移只在下一次重建时
        才暴露，那时已经过去很久了。

        **不能在事务里扣 Redis**：一旦事务回滚，Redis 已经少了，
        投影变为「偏低」→ 闸门会误拒有货的 SKU（§4.4.1 不变式的方向）。
        登记成回调后，只有 commit 成功才会执行，最坏情况是进程崩溃导致
        投影没扣 → 偏高 → 只多打几次 DB，由重建/对账收敛。
        """
        if self.projection is None:
            return
        for sku_id, delta in deltas:
            if delta == 0:  # pragma: no cover — 调用方不会传 0
                continue
            register_after_commit(
                self.session, partial(self.projection.project, sku_id, delta)
            )

    async def _price_items(
        self, items: list[tuple[uuid.UUID, int]]
    ) -> list[PricedItem]:
        """读价格、在售状态与限购配置。

        按 sku_id 排序返回，让后面扣库存的顺序与参数顺序无关——这是防死锁的
        前提：两个请求即使传参顺序相反，也会以同一顺序加锁。
        """
        ordered = sorted(items, key=lambda pair: str(pair[0]))
        for _, qty in ordered:
            if qty <= 0:
                raise BadRequestError("数量必须为正", code="INVALID_QTY")

        sku_ids = [sku_id for sku_id, _ in ordered]
        rows = (
            await self.session.execute(
                select(
                    Sku.id,
                    Sku.price,
                    Product.status,
                    Sku.product_id,
                    Product.max_per_user,
                    Product.kind,
                    Product.odds_version,
                )
                .join(Product, Sku.product_id == Product.id)
                .where(Sku.id.in_(sku_ids))
            )
        ).all()

        info = {row[0]: row for row in rows}
        priced: list[PricedItem] = []
        for sku_id, qty in ordered:
            row = info.get(sku_id)
            if row is None:
                raise NotFoundError(f"SKU {sku_id} 不存在", code="SKU_NOT_FOUND")
            _, price, status, product_id, max_per_user, kind, odds_version = row
            if status is not ProductStatus.ON_SALE:
                # 下架的商品不可下单（T04 验收②）
                raise BadRequestError(
                    "商品已下架，无法下单", code="PRODUCT_NOT_ON_SALE"
                )
            priced.append(
                PricedItem(
                    sku_id=sku_id,
                    qty=qty,
                    price=price,
                    product_id=product_id,
                    max_per_user=max_per_user,
                    kind=kind,
                    odds_version=odds_version,
                )
            )
        return priced

    async def purchase_requirements(
        self, items: list[tuple[uuid.UUID, int]]
    ) -> list[PurchaseRequirement]:
        """给路由层的 Redis 预检用：只读限购配置，不做在售/价格校验。

        单独一个轻量查询，而不是复用 `_price_items`：预检发生在闸门之前，
        不该因为「商品下架」提前抛业务异常——那是下单事务里才该给的结论。
        """
        sku_ids = [sku_id for sku_id, _ in items]
        if not sku_ids:
            return []
        rows = (
            await self.session.execute(
                select(Sku.id, Sku.product_id, Product.max_per_user)
                .join(Product, Sku.product_id == Product.id)
                .where(Sku.id.in_(sku_ids))
            )
        ).all()
        info = {row[0]: (row[1], row[2]) for row in rows}
        priced = [
            (sku_id, qty, info[sku_id][0], info[sku_id][1])
            for sku_id, qty in items
            if sku_id in info
        ]
        return aggregate_requirements(priced)

    def _schedule_limit_bump(
        self, user_id: uuid.UUID, requirements: list[PurchaseRequirement]
    ) -> None:
        """提交后更新 Redis 限购计数。

        和库存投影同样的理由：事务内写缓存一旦回滚就会「多算一次购买」，
        用户会被自己没买成的订单挡住。缓存的 TTL 只是兜底，真正的一致性
        永远由数据库裁决。
        """
        if self.projection is None or not requirements:
            return
        redis = self.projection.redis

        async def bump() -> None:
            pipe = redis.pipeline()
            for requirement in requirements:
                key = limit_key(user_id, requirement.product_id)
                pipe.incrby(key, requirement.qty)
                pipe.expire(key, CACHE_TTL_SECONDS)
            await pipe.execute()

        register_after_commit(self.session, bump)

    def _schedule_limit_release(
        self,
        user_id: uuid.UUID,
        quantities: dict[uuid.UUID, int],
    ) -> None:
        if self.projection is None or not quantities:
            return
        redis = self.projection.redis

        async def release() -> None:
            pipe = redis.pipeline()
            for product_id, qty in quantities.items():
                pipe.decrby(limit_key(user_id, product_id), qty)
            await pipe.execute()

        register_after_commit(self.session, release)

    async def find_existing(
        self, user_id: uuid.UUID, idem_key: str
    ) -> ReserveOutcome | None:
        """按幂等键取已存在订单；未命中返回 `None`。

        这个方法必须在**闸门之前**调用：重放请求不应该再过一次 Redis 预检。
        售罄后再重试（网络超时、用户连点）时，投影早已是 0，闸门会把一个
        已经成功的订单改成 409——幂等契约恰恰在最需要它的场景里失效。
        """
        row = await self.session.get(IdempotencyKey, (user_id, idem_key))
        if row is None:
            return None
        order = await self.session.get(Order, row.order_no)
        if order is None:  # pragma: no cover — 外键缺失意味着数据被手工删过
            raise ConflictError("原订单不存在", code="ORDER_MISSING")
        return ReserveOutcome(order=order, created=False)

    async def replay_if_exists(
        self, user_id: uuid.UUID, idem_key: str
    ) -> ReserveOutcome | None:
        """路由层用的幂等重放：命中时记一次 `replay` 指标。

        指标口径必须跟着代码路径走：重放现在发生在路由层（闸门之前），
        如果只在 `reserve()` 内部埋点，这条路径会从面板上消失，而
        「请求量 vs 实际扣减量」的比值恰好靠它才有意义。
        """
        outcome = await self.find_existing(user_id, idem_key)
        if outcome is not None:
            observe_stock_op("reserve", "replay")
        return outcome

    async def _replay(self, user_id: uuid.UUID, idem_key: str) -> ReserveOutcome:
        """幂等键命中：返回原订单，不重复扣库存。"""
        outcome = await self.find_existing(user_id, idem_key)
        if outcome is None:
            # 极罕见：冲突来自并发事务未提交，回滚后查不到。让调用方重试
            raise ConflictError("幂等键冲突但记录不可见，请重试", code="RETRY_LATER")
        return outcome

    async def _record_rejected(
        self,
        user_id: uuid.UUID,
        items: list[tuple[uuid.UUID, int]],
        idem_key: str,
    ) -> str | None:
        """库存不足的留痕（独立事务，不碰 inventory）。返回订单号供接口层返回。

        这里不再做在售校验：能走到这一步说明前面的校验已经通过了，
        重复校验只会让「为什么没抢到」的排查多一个可能原因。

        幂等：同一个键重复提交（用户在售罄页反复点）时直接返回已有订单号，
        不再插一条新的 REJECTED——否则每点一次就多一条垃圾订单。
        """
        try:
            existing = await self.session.get(IdempotencyKey, (user_id, idem_key))
            if existing is not None:
                return existing.order_no

            priced = await self._price_items(items)
            now = await db_now(self.session)
            order_no = generate_order_no(now)
            amount_total = sum(
                (item.price * item.qty for item in priced), Decimal("0.00")
            )
            self.session.add(
                IdempotencyKey(user_id=user_id, idem_key=idem_key, order_no=order_no)
            )
            self.session.add(
                Order(
                    order_no=order_no,
                    user_id=user_id,
                    state=OrderState.REJECTED,
                    amount_total=amount_total,
                    expire_at=now,
                    created_at=now,
                    updated_at=now,
                    items=[
                        OrderItem(
                            order_no=order_no,
                            sku_id=item.sku_id,
                            qty=item.qty,
                            price=item.price,
                        )
                        for item in priced
                    ],
                )
            )
            await self.session.flush()
            await self.session.commit()
            return order_no
        except Exception:  # noqa: BLE001 — 留痕失败不能掩盖真正的 InsufficientStock
            await self.session.rollback()
            logger.exception("failed to record rejected order")
            return None


async def release_order(
    session: AsyncSession,
    order: Order,
    *,
    to_state: OrderState,
    projection: StockProjection | None = None,
) -> bool:
    """取消 / 超时关单：状态迁移 + 归还库存，同一事务（§4.5）。

    返回 False 表示订单已不在 `RESERVED`（被别的流程处理过），**此时没有
    改任何库存**——幂等的锚点就是这个条件更新的 affected rows。

    `projection` 必须传：归还库存让 `available` **变大**，不更新投影就会
    出现 `Redis < MySQL.available`，直接把不变式 ④ 打破，闸门开始误拒
    有货的 SKU。注册的是提交后回调，回滚时自动丢弃（同 `reserve()`）。
    """
    service = OrderService(session, projection)
    if not await service.transition(order.order_no, OrderState.RESERVED, to_state):
        # `skip` 是幂等命中，不是失败。单独一个标签，才能把「真取消」和
        # 「重复取消」分开：两者都返回 200，只看 HTTP 状态码分不出来。
        observe_stock_op("release", "skip")
        return False
    # 与 `reserve()` 相同的加锁顺序：多 SKU 的库存行必须按 `sku_id` 升序
    # 更新，否则两个订单交叉持有 SKU 时会环等待（A 等 B 的 SKU2、
    # B 等 A 的 SKU1），表现为偶发死锁——只在多 SKU 订单上出现。
    items = sorted(order.items, key=lambda i: str(i.sku_id))
    for item in items:
        result = await release_stock(session, item.sku_id, item.qty)
        if result is not StockResult.OK:
            observe_stock_op("release", result.value)
            raise InvalidTransition(f"订单 {order.order_no} 归还库存失败：{result}")
    service._schedule_projection([(item.sku_id, item.qty) for item in items])

    # 盲盒：把抽到的款式库存还回去（记录保留，标记 released_at）
    await release_draws(session, order.order_no)

    # 归还限购额度：取消/超时后用户应该能重新买，否则「点错一次少买一件」
    # 会变成客服工单。按商品聚合，和占用时的粒度保持一致。
    product_map = await product_ids_for_skus(session, [item.sku_id for item in items])
    quotas = per_product_quantities(
        [(item.sku_id, item.qty) for item in items], product_map
    )
    for product_id, qty in quotas.items():
        await release_purchase_quota(
            session, user_id=order.user_id, product_id=product_id, qty=qty
        )
    service._schedule_limit_release(order.user_id, quotas)

    observe_stock_op("release", "ok")
    return True
