"""库存数量变更的**唯一**入口。

`grep -rn "UPDATE inventory" backend/app/` 只应该命中这个文件——这不是
约定，是可以用静态检查强制的规则。数量字段一旦被别处修改，守恒约束会
在运行时以 `IntegrityError` 的形式炸出来，但那时已经很难定位是谁改的。

所有变更都用**单条条件 UPDATE** 完成，不做「先查再改」：

```sql
UPDATE inventory
   SET available = available - 5, reserved = reserved + 5, version = version + 1
 WHERE sku_id = ? AND available >= 5;
```

`rowcount == 0` 就是「不够」，这个判断与扣减是同一条语句的原子结果，
不存在检查与执行之间的窗口。分布式锁在这里是多余的——MySQL 的单行更新
本身就是原子的。

`rowcount > 1` 是不可能的（主键更新），出现即数据事故，直接抛异常制造
告警，而不是当成成功继续跑。
"""

import enum
import uuid

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.inventory import Inventory


class StockResult(str, enum.Enum):
    OK = "ok"
    INSUFFICIENT = "insufficient"  # 行存在，但可用量不足
    MISSING = "missing"  # 行不存在 → 未开售（§3.4）
    ANOMALY = "anomaly"  # rowcount > 1，主键被破坏


class InventoryAnomaly(RuntimeError):
    """数量更新影响了多行——只可能是数据损坏。"""


def _check_rowcount(rowcount: int) -> StockResult:
    if rowcount == 1:
        return StockResult.OK
    if rowcount == 0:
        return StockResult.INSUFFICIENT
    raise InventoryAnomaly(f"inventory update affected {rowcount} rows")


async def init_stock(
    session: AsyncSession,
    sku_id: uuid.UUID,
    total: int,
    *,
    allow_existing: bool = False,
) -> Inventory:
    """初始化库存（运维动作，不暴露 HTTP）。

    T07 验收③ 与 T09 的并发测试都依赖它造初始数据——没有这个入口，
    任何库存测试都无从下手。
    """
    if total < 0:
        raise ValueError("total 不能为负")

    existing = await session.get(Inventory, sku_id)
    if existing is not None:
        if not allow_existing:
            raise ValueError(f"SKU {sku_id} 的库存已存在")
        existing.total = total
        existing.available = total
        existing.reserved = 0
        existing.sold = 0
        existing.version += 1
        await session.flush()
        return existing

    inventory = Inventory(
        sku_id=sku_id, total=total, available=total, reserved=0, sold=0, version=0
    )
    session.add(inventory)
    await session.flush()
    return inventory


async def get_stock(session: AsyncSession, sku_id: uuid.UUID) -> Inventory | None:
    return await session.get(Inventory, sku_id)


async def _diagnose(session: AsyncSession, sku_id: uuid.UUID) -> StockResult:
    """UPDATE 返回 0 之后，才多查一次区分「没记录」还是「不够」。

    成功路径只有一条 UPDATE；失败路径多一次 SELECT，只发生在真的抢不到的
    请求上——这正是需要区分原因的那批请求。
    """
    exists = await session.scalar(
        select(Inventory.sku_id).where(Inventory.sku_id == sku_id)
    )
    return StockResult.INSUFFICIENT if exists else StockResult.MISSING


async def reserve_stock(
    session: AsyncSession, sku_id: uuid.UUID, qty: int
) -> StockResult:
    """预占：available → reserved。"""
    if qty <= 0:
        raise ValueError("qty 必须为正")

    result = await session.execute(
        update(Inventory)
        .where(Inventory.sku_id == sku_id, Inventory.available >= qty)
        .values(
            available=Inventory.available - qty,
            reserved=Inventory.reserved + qty,
            version=Inventory.version + 1,
        )
    )
    if result.rowcount == 1:
        return StockResult.OK
    if result.rowcount == 0:
        return await _diagnose(session, sku_id)
    raise InventoryAnomaly(f"reserve affected {result.rowcount} rows")


async def release_stock(
    session: AsyncSession, sku_id: uuid.UUID, qty: int
) -> StockResult:
    """释放：reserved → available（取消 / 超时关单）。"""
    if qty <= 0:
        raise ValueError("qty 必须为正")

    result = await session.execute(
        update(Inventory)
        .where(Inventory.sku_id == sku_id, Inventory.reserved >= qty)
        .values(
            available=Inventory.available + qty,
            reserved=Inventory.reserved - qty,
            version=Inventory.version + 1,
        )
    )
    if result.rowcount == 1:
        return StockResult.OK
    if result.rowcount == 0:
        # reserved 不足说明有人在重复释放 —— 这是不变式 ② 的破坏信号
        return await _diagnose(session, sku_id)
    raise InventoryAnomaly(f"release affected {result.rowcount} rows")


async def settle_stock(
    session: AsyncSession, sku_id: uuid.UUID, qty: int
) -> StockResult:
    """结算：reserved → sold（支付成功，与 PAYING→PAID 同事务）。"""
    if qty <= 0:
        raise ValueError("qty 必须为正")

    result = await session.execute(
        update(Inventory)
        .where(Inventory.sku_id == sku_id, Inventory.reserved >= qty)
        .values(
            reserved=Inventory.reserved - qty,
            sold=Inventory.sold + qty,
            version=Inventory.version + 1,
        )
    )
    if result.rowcount == 1:
        return StockResult.OK
    if result.rowcount == 0:
        return await _diagnose(session, sku_id)
    raise InventoryAnomaly(f"settle affected {result.rowcount} rows")
