"""create blind box tables

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-08

M5：
- products.kind / products.odds_version：商品形态与概率版本
- box_variants：款式（稀有度/权重/分款库存）
- box_draws：抽盒记录（seed + odds_version + 命中款），支持复盘
"""

from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from alembic import op

revision: str = "0008"
down_revision: Union[str, Sequence[str], None] = "0007"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TZ3 = mysql.DATETIME(fsp=3)


def upgrade() -> None:
    op.add_column(
        "products",
        sa.Column(
            "kind",
            sa.Enum("FIGURE", "BLIND_BOX", "VIRTUAL", name="product_kind"),
            server_default="FIGURE",
            nullable=False,
        ),
    )
    op.add_column(
        "products",
        sa.Column(
            "odds_version", sa.Integer(), server_default=sa.text("1"), nullable=False
        ),
    )

    op.create_table(
        "box_variants",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("product_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column(
            "rarity",
            sa.Enum("COMMON", "RARE", "HIDDEN", name="box_rarity"),
            server_default="COMMON",
            nullable=False,
        ),
        sa.Column("weight", sa.Integer(), nullable=False),
        sa.Column("total", sa.Integer(), nullable=False),
        sa.Column("available", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["product_id"], ["products.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("product_id", "name", name="uq_box_variant_name"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
    )
    op.create_index("idx_box_variants_product", "box_variants", ["product_id"])

    op.create_table(
        "box_draws",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("order_no", sa.String(length=32), nullable=False),
        sa.Column("sku_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("variant_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("seed", sa.String(length=64), nullable=False),
        sa.Column("odds_version", sa.Integer(), nullable=False),
        sa.Column("odds_snapshot", sa.JSON(), nullable=True),
        sa.Column(
            "fallback_attempts",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            TZ3,
            server_default=sa.text("CURRENT_TIMESTAMP(3)"),
            nullable=False,
        ),
        sa.Column("released_at", TZ3, nullable=True),
        sa.ForeignKeyConstraint(["sku_id"], ["skus.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["variant_id"], ["box_variants.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("order_no", "sku_id", "seq", name="uq_box_draw_seq"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
    )
    op.create_index("idx_draws_order", "box_draws", ["order_no"])
    op.create_index("idx_draws_sku", "box_draws", ["sku_id"])
    op.create_index("idx_draws_variant", "box_draws", ["variant_id"])


def downgrade() -> None:
    op.drop_table("box_draws")
    op.drop_table("box_variants")
    op.drop_column("products", "odds_version")
    op.drop_column("products", "kind")
