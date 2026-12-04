"""create products / skus

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-03

T04：商品域两张表。索引只建「现在就有查询模式」的那几个，
其余等 T06 用真实 EXPLAIN 决定——预先猜索引只会增加写放大。
"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "0002"
down_revision: Union[str, Sequence[str], None] = "0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "products",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("category", sa.String(length=64), nullable=True),
        sa.Column(
            "status",
            sa.Enum("ON_SALE", "OFF_SALE", name="product_status"),
            server_default="ON_SALE",
            nullable=False,
        ),
        sa.Column(
            "created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
    )

    op.create_table(
        "skus",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("product_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("spec", sa.String(length=128), nullable=True),
        sa.Column("price", sa.Numeric(precision=10, scale=2), nullable=False),
        sa.ForeignKeyConstraint(["product_id"], ["products.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
    )
    op.create_index("ix_skus_product_id", "skus", ["product_id"])


def downgrade() -> None:
    # 不要单独 drop_index("ix_skus_product_id")：MySQL 里这个索引被外键
    # `skus_ibfk_1` 依赖，先删索引会报
    # "Cannot drop index ...: needed in a foreign key constraint"。
    # drop_table 会连带清掉索引与外键，顺序也对（先子表后父表）。
    op.drop_table("skus")
    op.drop_table("products")
    # 枚举类型随表创建，MySQL 不需要单独删除（PostgreSQL 才需要 DROP TYPE）
