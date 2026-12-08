"""add purchase limits and address risk

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-08

M4：
- products.max_per_user：每人限购件数（NULL = 不限）
- user_purchase_stats：用户 × 商品的已购件数，条件更新做原子限购
- orders.address_hash：收货地址哈希，用于「同地址多账号」风控
"""

from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from alembic import op

revision: str = "0007"
down_revision: Union[str, Sequence[str], None] = "0006"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TZ3 = mysql.DATETIME(fsp=3)


def upgrade() -> None:
    op.add_column("products", sa.Column("max_per_user", sa.Integer(), nullable=True))

    op.create_table(
        "user_purchase_stats",
        sa.Column("user_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("product_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("qty", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "updated_at",
            TZ3,
            server_default=sa.text("CURRENT_TIMESTAMP(3)"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["product_id"], ["products.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id", "product_id"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
    )
    # 显式索引：外键会自动建一个，模型里不声明的话 alembic check 会报漂移
    op.create_index("idx_purchase_stats_product", "user_purchase_stats", ["product_id"])

    op.add_column(
        "orders", sa.Column("address_hash", sa.String(length=64), nullable=True)
    )
    op.create_index("idx_orders_address", "orders", ["address_hash", "created_at"])


def downgrade() -> None:
    op.drop_index("idx_orders_address", table_name="orders")
    op.drop_column("orders", "address_hash")
    op.drop_table("user_purchase_stats")
    op.drop_column("products", "max_per_user")
