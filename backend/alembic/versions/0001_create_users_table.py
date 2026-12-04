"""create users table (MySQL)

Revision ID: 0001
Revises:
Create Date: 2026-12-03

T02：把 user-service 的 `6e9314e0b6ec_create_users_table` 迁移重写为 MySQL 版本。

与原迁移的差异只有类型层：
- `sa.UUID()`（PostgreSQL 原生 UUID）→ `sa.Uuid(as_uuid=True)`
  MySQL 无原生 UUID，通用 `Uuid` 渲染为 `CHAR(32)`，Python 侧仍是 uuid.UUID。
- `server_default=sa.text("now()")` → `sa.func.now()`
  MySQL 的 `NOW()` 可用，但 `func.now()` 由方言处理，更稳妥。
- 显式指定 InnoDB / utf8mb4，避免受服务器默认值影响。
"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "0001"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("hashed_password", sa.String(length=255), nullable=False),
        sa.Column("first_name", sa.String(length=100), nullable=False),
        sa.Column("last_name", sa.String(length=100), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("is_verified", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
    )
    op.create_index("ix_users_email", "users", ["email"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_users_email", table_name="users")
    op.drop_table("users")
