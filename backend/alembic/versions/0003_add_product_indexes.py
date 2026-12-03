"""add product listing indexes

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-03

T06：按真实查询模式补索引。

两个索引对应两种真实入口：

| 查询 | 走的索引 |
|---|---|
| `WHERE category=? AND status=? ORDER BY created_at DESC` | `idx_products_category_status_created` |
| `WHERE status=? ORDER BY created_at DESC`（首页「全部在售」） | `idx_products_status_created` |

排序不需要显式的 `DESC` 索引：MySQL 8 的 backward index scan 可以直接
反向遍历升序索引，`ORDER BY created_at DESC, id DESC` 不会产生 filesort。
用升序索引的好处是写法简单、迁移可移植。
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0003"
down_revision: Union[str, Sequence[str], None] = "0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index(
        "idx_products_category_status_created",
        "products",
        ["category", "status", "created_at", "id"],
    )
    op.create_index(
        "idx_products_status_created",
        "products",
        ["status", "created_at", "id"],
    )


def downgrade() -> None:
    op.drop_index("idx_products_status_created", table_name="products")
    op.drop_index("idx_products_category_status_created", table_name="products")
