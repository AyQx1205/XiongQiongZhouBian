"""虚拟道具：码池、兑换码、发放记录（M3）。

**为什么库存不是数量而是序列号**：虚拟道具可以“无限生成”，但每个可兑换的
凭证必须唯一。用计数器表示库存，超发就是两条记录指向同一个序列号；用序列号
池 + 唯一约束，超发在数据库层就不可能发生——这是把「不变量」放到约束里，
而不是放在业务代码的 if 里。

**三个状态**：`UNUSED`（池子里，可分配）→ `ISSUED`（已发给某个订单/用户）
→ `REDEEMED`（已核销）。只允许向前走：核销是终态，重发和回滚都不合法。

**发放记录 `virtual_deliveries` 是幂等锚点**：`(order_no, sku_id)` 主键。
relay 至少一次投递、消费者重投、进程崩溃后重试，都靠它把「同一个订单的
同一批道具只发一次」钉死。
"""

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    ForeignKey,
    Index,
    Integer,
    String,
    Uuid,
    func,
)
from sqlalchemy import (
    Enum as SAEnum,
)
from sqlalchemy.dialects.mysql import DATETIME as MySQLDateTime
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

DateTime3 = MySQLDateTime(fsp=3)


class CodeStatus(str, enum.Enum):
    UNUSED = "UNUSED"
    ISSUED = "ISSUED"
    REDEEMED = "REDEEMED"


class VirtualCodePool(Base):
    """「这个 SKU 是虚拟道具」的权威标记。

    没有这张表，发码逻辑只能靠「池子里有没有码」猜——一个还没导入码的虚拟
    SKU 会被当成实物静默跳过，用户付了钱却永远拿不到东西。有了标记，
    「有池子但没码」是一个明确的失败（进 DLQ），而不是静默成功。
    """

    __tablename__ = "virtual_code_pools"

    sku_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("skus.id", ondelete="CASCADE"),
        primary_key=True,
    )
    name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime3, nullable=False, server_default=func.now(3)
    )

    def __repr__(self) -> str:
        return f"<VirtualCodePool sku={self.sku_id} name={self.name}>"


class VirtualCode(Base):
    __tablename__ = "virtual_codes"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    sku_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("skus.id", ondelete="CASCADE"),
        nullable=False,
    )
    # 只存哈希：拖库或误打日志都拿不到可用的兑换码
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    status: Mapped[CodeStatus] = mapped_column(
        SAEnum(
            CodeStatus,
            name="virtual_code_status",
            values_callable=lambda members: [member.value for member in members],
        ),
        nullable=False,
        default=CodeStatus.UNUSED,
        server_default=CodeStatus.UNUSED.value,
    )
    order_no: Mapped[str | None] = mapped_column(String(32), nullable=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    issued_at: Mapped[datetime | None] = mapped_column(DateTime3, nullable=True)
    redeemed_at: Mapped[datetime | None] = mapped_column(DateTime3, nullable=True)

    __table_args__ = (
        # 发码的取数条件：sku_id + status，按 id 顺序取前 N 条
        Index("idx_codes_pick", "sku_id", "status", "id"),
        # 一个订单对同一个 SKU 只发一批；重投时靠它判重
        Index("idx_codes_order", "order_no"),
    )

    def __repr__(self) -> str:
        return f"<VirtualCode {self.id} sku={self.sku_id} {self.status}>"


class VirtualDelivery(Base):
    """发放记录：`(order_no, sku_id)` 主键，发码幂等的锚点。"""

    __tablename__ = "virtual_deliveries"

    order_no: Mapped[str] = mapped_column(String(32), primary_key=True)
    sku_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("skus.id", ondelete="CASCADE"),
        primary_key=True,
    )
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime3, nullable=False, server_default=func.now(3)
    )

    def __repr__(self) -> str:
        return f"<VirtualDelivery {self.order_no}/{self.sku_id} qty={self.qty}>"
