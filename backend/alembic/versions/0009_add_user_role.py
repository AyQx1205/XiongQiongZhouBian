"""add user role

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-08

M2（最小 RBAC）：`users.role` 只有 USER / ADMIN 两档。
普通用户不能调用商品写接口；管理员由 `scripts/grant_admin.py` 授予。
"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "0009"
down_revision: Union[str, Sequence[str], None] = "0008"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "role",
            sa.Enum("USER", "ADMIN", name="user_role"),
            server_default="USER",
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("users", "role")
