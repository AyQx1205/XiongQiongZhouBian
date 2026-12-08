"""支付编排：`RESERVED → PAYING → PAID`（§5.2 / §4.5）。

**为什么是两段，而不是一个事务做完**

段 A（`start`）把订单推到 `PAYING` 并**提交**；段 B（`settle`）在**另一个
事务**里 `PAYING → PAID` + `reserved → sold`。合并成一个事务看似更原子，
实际是把唯一的恢复入口关掉了：`PAYING` 如果从不落库，`pay_timeout`（§8）
就永远扫不到它，结算失败之后没有任何任务会重试——`close_expired` 只扫
`RESERVED`，`pay_timeout` 只扫 `PAYING`，而 `PAID + reserved 未清零`
两边都扫不到，是永久卡死。

**为什么段 B 必须整体回滚**

`PAID` 已提交而 `sold` 没加，会让 §4.6 ③ 在每一次支付时都短暂违反。
对账脚本会被训练成「忽略这个差异」，然后真正的事故也一起被忽略。

**结算不更新 Redis 投影**

`reserved → sold` **不改变 `available`**，而投影（§4.4）只跟踪 `available`。
在这里「顺手」补一次 `DECRBY` 会让闸门低估库存，把有货的 SKU 误拒——
这正是投影不变式 ④ 要防的方向（`Redis >= MySQL.available`）。

**时间源**

`start` 的过期判断、`settle` 的 `paid_at`、`reserve` 的 `expire_at` 全部取自
**DB 时钟**（`services/clock.db_now`），和 `close_expired` / `pay_timeout`
的 `NOW(3)` 同源。混用进程时钟与数据库时钟会得到「写入用 A 时钟、判断用
B 时钟」的隐性偏差——跨时区部署时表现为整批订单提前/延后一个时区关闭。
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.events import Event, EventType
from app.core.exceptions import ConflictError, NotFoundError
from app.core.metrics import observe_stock_op
from app.models.order import Order, OrderState
from app.services.clock import db_now
from app.services.inventory import StockResult, settle_stock
from app.services.order import PAY_DEADLINE, OrderService
from app.services.outbox import enqueue

logger = logging.getLogger(__name__)


class PaymentStatus(str, Enum):
    """网关对「这一笔付了没」的回答。

    三态而不是布尔：`PENDING` 是「还没有终态」（用户没付完、银行在清算），
    把它当失败会让一笔正在成功的支付被退掉库存。
    """

    SUCCESS = "success"
    FAILED = "failed"
    PENDING = "pending"


class SettlementFailed(Exception):
    """结算失败：订单留在 `PAYING`，等网关回调重投或 `pay_timeout` 收敛。

    **不能当成 5xx 直接扔掉**：此时网关侧很可能已经扣款成功，只是本地
    库存结算失败。接口层要返回 202（「已受理，未完成」），让客户端知道
    结果待定，而不是「支付失败，请重试」——后者会让用户付第二次。
    """

    def __init__(self, order_no: str, sku_id: uuid.UUID | None, reason: str) -> None:
        super().__init__(f"订单 {order_no} 结算失败：{reason}")
        self.order_no = order_no
        self.sku_id = sku_id
        self.reason = reason


class PaymentGateway:
    """支付网关桩。

    真实网关是异步的：发起支付拿到收银台 → 用户付款 → 网关 POST 回调。
    桩把「付款」压成瞬时成功，但**接口形状保持两段**——`charge()` 只负责
    发起、拿回 `payment_id`，状态推进由 `settle()` 完成。这样 T12 的
    `pay_timeout` 需要「查网关」时，直接在类上加 `query(payment_id)` 即可，
    调用方不用改。
    """

    async def charge(self, order_no: str, amount: Decimal) -> str:
        """发起支付，返回网关侧流水号。

        由订单号派生：同一订单重复发起拿到同一个 `payment_id`，网关侧的
        幂等就落在这个号上——真实网关的 `merchant_order_no` 也是这个作用。
        `amount` 现在没用上，但签名里必须留着：真实网关靠它做金额校验，
        少一个参数会让人以为「金额不需要核对」。
        """
        return self.payment_id_for(order_no)

    @staticmethod
    def payment_id_for(order_no: str) -> str:
        """桩的 `payment_id` 由订单号派生，`pay_timeout` 据此从订单反查网关。

        真实网关不需要这样——`orders` 表会存 `payment_id`。桩为了不加一列，
        把这个约定收在**一个**静态方法里，`charge` 和 `query` 都调它，
        避免两处各拼一次字符串然后慢慢对不上。
        """
        return f"stub-{order_no}"

    async def query(self, payment_id: str) -> PaymentStatus:
        """查支付结果。`pay_timeout` 靠它决定「重试结算」还是「退回 RESERVED」。

        桩永远返回 SUCCESS：它的 `charge()` 语义就是「立即付款成功」。
        但调用方**必须**把 FAILED / PENDING 都处理掉——只按 SUCCESS 写分支，
        换成真实网关时会把「没付成」的订单一直卡在 `PAYING`。
        """
        return PaymentStatus.SUCCESS


@dataclass
class PaymentIntent:
    order: Order
    payment_id: str


class PaymentService:
    def __init__(
        self,
        session: AsyncSession,
        gateway: PaymentGateway | None = None,
    ) -> None:
        self.session = session
        self.gateway = gateway or PaymentGateway()
        # 状态迁移只有 `OrderService.transition` 一个入口（§5.3），
        # 这里不复制一份出来，避免哪天两边对「合法边」的理解分叉。
        self.orders = OrderService(session)

    # ── 段 A：发起支付 ─────────────────────────────────────────────────────

    async def get_for_user(self, order_no: str, user_id: uuid.UUID) -> Order:
        """结算失败后重新读订单用。

        不能复用 `start()` 返回的对象：`settle()` 失败时内部 rollback 会把
        它 expire 掉，异步上下文里访问属性直接 `MissingGreenlet`。
        """
        return await self.orders.get_for_user(order_no, user_id)

    async def start(self, order_no: str, user_id: uuid.UUID) -> PaymentIntent:
        """`RESERVED → PAYING`，写 `pay_deadline`。

        用**锁定读**而不是「条件更新 + 失败后重查」：后者在 REPEATABLE READ
        下会读到本事务的旧快照，把「已过期」误报成「状态不对」（§5.3 的
        条件更新解决的是原子性，解决不了「失败原因怎么判断」）。加锁读是
        当前读，读到的一定是已提交的最新行，同时把查与改之间的窗口也关掉。

        代价是这行被锁到事务结束。支付是低频动作、锁持有时间是毫秒级，
        而它换来的是 409 的 `code` 准确——客户端要据此决定「去支付」还是
        「重新下单」，猜错就是一笔坏体验。
        """
        order = (
            await self.session.execute(
                select(Order)
                .where(Order.order_no == order_no, Order.user_id == user_id)
                .with_for_update()
            )
        ).scalar_one_or_none()

        # 他人的订单同样返回 404（和 `OrderService.get_for_user` 一致）：
        # 403 等于承认这个订单号存在。
        if order is None:
            raise NotFoundError("Order not found")

        now = await db_now(self.session)
        if order.state is OrderState.PAYING:
            raise ConflictError("支付正在进行，请等待结果", code="PAYMENT_IN_PROGRESS")
        if order.state is not OrderState.RESERVED:
            raise ConflictError(
                f"订单状态为 {order.state.value}，不可支付",
                code="ORDER_NOT_PAYABLE",
                details={"state": order.state.value},
            )
        if order.expire_at <= now:
            # **不改状态**：过期订单的关闭归 `close_expired`（T12）。
            # 在这里顺手关单，会和超时任务抢同一行，还会让「为什么支付
            # 失败」的排查多出一条不该存在的时间线。
            raise ConflictError(
                "订单已过期",
                code="ORDER_EXPIRED",
                details={"expire_at": order.expire_at.isoformat()},
            )

        deadline = now + PAY_DEADLINE
        if not await self.orders.transition(
            order_no, OrderState.RESERVED, OrderState.PAYING, pay_deadline=deadline
        ):
            # 行已被 `FOR UPDATE` 锁住，此分支理论上不可达。留着是因为
            # 「理论上不可达」的假设一旦破了，静默继续会让两段流程错位。
            raise ConflictError("订单状态已变更", code="ORDER_STATE_CONFLICT")

        order.state = OrderState.PAYING
        order.pay_deadline = deadline

        payment_id = await self.gateway.charge(order_no, order.amount_total)
        logger.info(
            "payment started order_no=%s payment_id=%s deadline=%s",
            order_no,
            payment_id,
            deadline.isoformat(),
        )
        return PaymentIntent(order=order, payment_id=payment_id)

    # ── 段 B：结算 ─────────────────────────────────────────────────────────

    async def settle(self, order_no: str) -> Order:
        """`PAYING → PAID` + `reserved → sold`，**同一事务**。

        幂等锚点是 `transition` 的条件更新（`WHERE state='PAYING'`）：
        网关重复投递、`pay_timeout` 重试结算，最终都只有一次能推进状态。

        失败时本方法内部 `rollback` 并抛 `SettlementFailed`——调用方不必
        记得清理半成品，直接按「订单仍 `PAYING`」处理即可。
        """
        order = await self.session.get(Order, order_no)
        if order is None:
            raise NotFoundError("Order not found")

        # 重复投递的常见形态：上一次已经成功，网关没收到响应又投一次。
        if order.state is OrderState.PAID:
            observe_stock_op("settle", "replay")
            return order

        if order.state is not OrderState.PAYING:
            observe_stock_op("settle", "conflict")
            raise ConflictError(
                f"订单状态为 {order.state.value}，不可结算",
                code="ORDER_NOT_PAYABLE",
                details={"state": order.state.value},
            )

        paid_at = await db_now(self.session)
        if not await self.orders.transition(
            order_no, OrderState.PAYING, OrderState.PAID, paid_at=paid_at
        ):
            # 并发的另一次回调先推进了状态。重读确认最终态：
            # 已 PAID 就是幂等成功，其余情况说明状态被别的流程改过。
            await self.session.rollback()
            latest = await self.session.get(Order, order_no)
            if latest is not None and latest.state is OrderState.PAID:
                observe_stock_op("settle", "replay")
                return latest
            observe_stock_op("settle", "conflict")
            raise ConflictError("订单状态已变更", code="ORDER_STATE_CONFLICT")

        # **按 `sku_id` 升序**：结算会锁 `inventory` 的多行，两个订单交叉持有
        # SKU（A 有 1、2，B 有 2、1）时，不固定顺序就会环等待。`reserve()`
        # 已经按这个顺序加锁（§4.2），这里必须一致——否则「下单不死锁、
        # 支付死锁」，而且只在多 SKU 订单上偶发。
        for item in sorted(order.items, key=lambda i: str(i.sku_id)):
            result = await settle_stock(self.session, item.sku_id, item.qty)
            if result is not StockResult.OK:
                # **先取出 sku_id 再 rollback**：rollback 会让 ORM 对象 expire，
                # 之后访问 `item.sku_id` 会在同步属性访问里触发一次 SELECT，
                # 异步上下文直接 `MissingGreenlet`——把一条本该是 202 的
                # 响应变成 500。
                failed_sku = item.sku_id
                # 整体回滚：`sold` 没有加上去，订单也不能停在 PAID（§4.5）。
                await self.session.rollback()
                observe_stock_op("settle", result.value)
                logger.error(
                    "settlement failed order_no=%s sku_id=%s reason=%s",
                    order_no,
                    failed_sku,
                    result.value,
                )
                raise SettlementFailed(order_no, failed_sku, result.value)

        order.state = OrderState.PAID
        # 与刚执行的 UPDATE 对齐，省一次 SELECT（同 `_reserve_once` 的做法）
        order.paid_at = paid_at
        observe_stock_op("settle", "ok")
        # 事件与订单同事务：回滚则一起消失，提交则 relay 迟早投递。
        # 放在库存结算之后——只有真正结算完成的支付才值得通知下游。
        self._enqueue_order_paid(order, paid_at)
        logger.info("order paid order_no=%s", order_no)
        return order

    def _enqueue_order_paid(self, order: Order, paid_at: datetime) -> None:
        """支付成功事件。payload 只放消费者需要的字段，不放整张表。"""
        enqueue(
            self.session,
            Event.create(
                EventType.ORDER_PAID,
                aggregate_type="order",
                aggregate_id=order.order_no,
                occurred_at=paid_at,
                payload={
                    "order_no": order.order_no,
                    "user_id": str(order.user_id),
                    "amount_total": str(order.amount_total),
                    "paid_at": paid_at.isoformat(),
                    "items": [
                        {
                            "sku_id": str(item.sku_id),
                            "qty": item.qty,
                            "price": str(item.price),
                        }
                        for item in order.items
                    ],
                },
                headers={"source": "payment.settle"},
            ),
        )
