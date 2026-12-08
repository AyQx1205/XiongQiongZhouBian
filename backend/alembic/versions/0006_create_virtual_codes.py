"""create virtual code tables

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-08

M3：虚拟道具的序列号池。三张表：
- virtual_code_pools：标记「这个 SKU 是虚拟道具」，避免静默跳过
- virtual_codes：序列号池，状态 UNUSED → ISSUED → REDEEMED
- virtual_deliveries：(order_no, sku_id) 发放幂等锚点
"""

from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from alembic import op

revision: str = "0006"
down_revision: Union[str, Sequence[str], None] = "0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TZ3 = mysql.DATETIME(fsp=3)


def upgrade() -> None:
    op.create_table(
        "virtual_code_pools",
        sa.Column("sku_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=True),
        sa.Column(
            "created_at",
            TZ3,
            server_default=sa.text("CURRENT_TIMESTAMP(3)"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["sku_id"], ["skus.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("sku_id"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
    )

    op.create_table(
        "virtual_codes",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("sku_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("code_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "UNUSED",
                "ISSUED",
                "REDEEMED",
                name="virtual_code_status",
            ),
            server_default="UNUSED",
            nullable=False,
        ),
        sa.Column("order_no", sa.String(length=32), nullable=True),
        sa.Column("user_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("issued_at", TZ3, nullable=True),
        sa.Column("redeemed_at", TZ3, nullable=True),
        sa.ForeignKeyConstraint(["sku_id"], ["skus.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("code_hash"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
    )
    op.create_index("idx_codes_pick", "virtual_codes", ["sku_id", "status", "id"])
    op.create_index("idx_codes_order", "virtual_codes", ["order_no"])

    op.create_table(
        "virtual_deliveries",
        sa.Column("order_no", sa.String(length=32), nullable=False),
        sa.Column("sku_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            TZ3,
            server_default=sa.text("CURRENT_TIMESTAMP(3)"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["sku_id"], ["skus.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("order_no", "sku_id"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
    )


def downgrade() -> None:
    # 索引随表删除，不单独 drop_index：MySQL 会把 idx_codes_pick 当成
    # sku_id 外键的支撑索引，先删索引会被外键依赖拦住（0002 踩过同样的坑）。
    op.drop_table("virtual_deliveries")
    op.drop_table("virtual_codes")
    op.drop_table("virtual_code_pools")
