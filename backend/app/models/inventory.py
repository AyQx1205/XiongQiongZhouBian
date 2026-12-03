"""库存：唯一的权威来源。

设计要点（§3、§4）：

1. **守恒由数据库强制**。`CHECK (available + reserved + sold = total)` 不是
   文档约定，是 DB 层的硬约束——任何绕过 service 直接改数的代码都会被拒绝。
2. **`version` 每次数量变更 +1**。它不参与业务，只用于投影重建的写后校验
   （§4.4.4）：rebuild 读 `(available, version)` → `SET` → 重读 `version`，
   变了说明期间有事务提交，这次 SET 可能偏低，必须重做。
3. **数量字段只允许通过 `services/inventory.py` 修改**。`grep -rn "UPDATE inventory"`
   应该只命中那一个文件。
"""

import uuid

from sqlalchemy import CheckConstraint, ForeignKey, Integer, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class Inventory(Base):
    __tablename__ = "inventory"

    sku_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("skus.id", ondelete="CASCADE"),
        primary_key=True,
    )
    total: Mapped[int] = mapped_column(Integer, nullable=False)
    available: Mapped[int] = mapped_column(Integer, nullable=False)
    reserved: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sold: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )

    __table_args__ = (
        CheckConstraint(
            "available >= 0 AND reserved >= 0 AND sold >= 0",
            name="ck_inventory_non_negative",
        ),
        # 不变式 ①：逐 SKU 守恒。这一条让「少卖」和「超卖」同时变得不可能
        CheckConstraint(
            "available + reserved + sold = total",
            name="ck_inventory_conservation",
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<Inventory sku={self.sku_id} total={self.total} "
            f"available={self.available} reserved={self.reserved} sold={self.sold}>"
        )
