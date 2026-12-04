"""create trade tables

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-03

T07：一次迁移建四张表——inventory / orders / order_items / idempotency_keys。

为什么订单表必须在本任务建，而不是等到「订单模块」：
预占 = 「写 orders + 写 order_items + 扣 inventory」，三者同事务（§4.1）。
没有订单表就没有预占；不变式 ②③ 也都要 join orders。把订单表推后会让
T07 的验收和 T09 的并发测试**在物理上无法执行**。
"""

from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from alembic import op

revision: str = "0004"
down_revision: Union[str, Sequence[str], None] = "0003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TZ3 = mysql.DATETIME(fsp=3)


def upgrade() -> None:
    # ── ④ 库存（唯一权威）───────────────────────────────────────────────
    op.create_table(
        "inventory",
        sa.Column("sku_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("total", sa.Integer(), nullable=False),
        sa.Column("available", sa.Integer(), nullable=False),
        sa.Column("reserved", sa.Integer(), nullable=False),
        sa.Column("sold", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.ForeignKeyConstraint(["sku_id"], ["skus.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("sku_id"),
        # 不变式 ①：守恒。DB 强制，绕过 service 也改不坏
        sa.CheckConstraint(
            "available + reserved + sold = total",
            name="ck_inventory_conservation",
        ),
        sa.CheckConstraint(
            "available >= 0 AND reserved >= 0 AND sold >= 0",
            name="ck_inventory_non_negative",
        ),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
    )

    # ── ⑤ 订单 ──────────────────────────────────────────────────────────
    op.create_table(
        "orders",
        sa.Column("order_no", sa.String(length=32), nullable=False),
        sa.Column("user_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column(
            "state",
            sa.Enum(
                "CREATED",
                "RESERVED",
                "PAYING",
                "PAID",
                "FULFILLED",
                "COMPLETED",
                "CANCELLED",
                "REJECTED",
                name="order_state",
            ),
            nullable=False,
        ),
        sa.Column("amount_total", sa.Numeric(precision=10, scale=2), nullable=False),
        sa.Column("expire_at", TZ3, nullable=False),
        sa.Column("pay_deadline", TZ3, nullable=True),
        sa.Column("paid_at", TZ3, nullable=True),
        sa.Column(
            "created_at",
            TZ3,
            server_default=sa.text("CURRENT_TIMESTAMP(3)"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            TZ3,
            server_default=sa.text("CURRENT_TIMESTAMP(3)"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("order_no"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
    )
    op.create_index("idx_user_created", "orders", ["user_id", "created_at"])
    op.create_index("idx_state_expire", "orders", ["state", "expire_at"])
    op.create_index("idx_state_paydeadline", "orders", ["state", "pay_deadline"])

    # ── ⑥ 订单明细（同时是预占明细）─────────────────────────────────────
    op.create_table(
        "order_items",
        sa.Column("order_no", sa.String(length=32), nullable=False),
        sa.Column("sku_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.Column("price", sa.Numeric(precision=10, scale=2), nullable=False),
        sa.ForeignKeyConstraint(["order_no"], ["orders.order_no"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("order_no", "sku_id"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
    )
    op.create_index("idx_items_sku", "order_items", ["sku_id"])

    # ── ⑦ 下单幂等（Redis 是快路径，本表兜底）───────────────────────────
    op.create_table(
        "idempotency_keys",
        sa.Column("user_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("idem_key", sa.String(length=64), nullable=False),
        sa.Column("order_no", sa.String(length=32), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        # 唯一键就是主键，冲突时 MySQL 报 1062，service 据此判定幂等命中
        sa.PrimaryKeyConstraint("user_id", "idem_key"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
    )


def downgrade() -> None:
    # 先子表后父表；索引随表删除，不单独 drop_index
    # （MySQL 里 drop_index 会被外键依赖拦住，见 0002 的教训）
    op.drop_table("idempotency_keys")
    op.drop_table("order_items")
    op.drop_table("orders")
    op.drop_table("inventory")
