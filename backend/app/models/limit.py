"""限购统计：`(user_id, product_id) → 已购买件数`（M4）。

**为什么是独立表而不是聚合一遍订单**：限购要在下单事务里原子判断，而
`SUM(order_items.qty) JOIN orders` 既慢又需要锁多行。一行统计 + 条件更新
（`qty + n <= limit`）把「判断」和「占用」合成一次原子写——和库存扣减是
同一个思路，只是维度从 SKU 换成了「用户 × 商品」。

**取消/超时要归还额度**：否则用户取消一次就永久少买一件，这是限购功能
最容易被忽略的漏洞。归还用 `GREATEST(qty - n, 0)`，不依赖顺序、不会为负。
"""

import uuid
from datetime import datetime

from sqlalchemy import ForeignKey, Index, Integer, Uuid, func, text
from sqlalchemy.dialects.mysql import DATETIME as MySQLDateTime
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

DateTime3 = MySQLDateTime(fsp=3)


class UserPurchaseStat(Base):
    __tablename__ = "user_purchase_stats"

    user_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    product_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("products.id", ondelete="CASCADE"),
        primary_key=True,
    )
    qty: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime3, nullable=False, server_default=func.now(3)
    )

    # 显式声明 product_id 索引：MySQL 会为外键自动建索引，但模型里不写的话
    # `alembic check` 会把它当成「数据库多出来的索引」。
    __table_args__ = (Index("idx_purchase_stats_product", "product_id"),)

    def __repr__(self) -> str:
        return f"<UserPurchaseStat {self.user_id}/{self.product_id} qty={self.qty}>"
