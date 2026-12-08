"""create outbox and processed_events

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-08

M1：事务性 Outbox。表结构与 `app/models/outbox.py` 逐列对应，
`alembic check` 会守护两者不再漂移。
"""

from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from alembic import op

revision: str = "0005"
down_revision: Union[str, Sequence[str], None] = "0004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TZ3 = mysql.DATETIME(fsp=3)


def upgrade() -> None:
    op.create_table(
        "outbox",
        # BIGINT：这张表按时间增长，INT 用满只是时间问题
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("event_id", sa.String(length=36), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column(
            "event_version", sa.Integer(), server_default=sa.text("1"), nullable=False
        ),
        sa.Column("aggregate_type", sa.String(length=32), nullable=False),
        sa.Column("aggregate_id", sa.String(length=64), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("headers", sa.JSON(), nullable=True),
        sa.Column(
            "status",
            sa.Enum("PENDING", "SENT", "FAILED", name="outbox_status"),
            server_default="PENDING",
            nullable=False,
        ),
        sa.Column(
            "retry_count", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("next_attempt_at", TZ3, nullable=True),
        sa.Column(
            "created_at",
            TZ3,
            server_default=sa.text("CURRENT_TIMESTAMP(3)"),
            nullable=False,
        ),
        sa.Column("sent_at", TZ3, nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("event_id"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
    )
    # relay 的扫描条件：status='PENDING' AND (next_attempt_at IS NULL
    # OR next_attempt_at <= NOW(3)) ORDER BY id
    op.create_index("idx_outbox_ready", "outbox", ["status", "next_attempt_at"])

    op.create_table(
        "processed_events",
        sa.Column("consumer", sa.String(length=64), nullable=False),
        sa.Column("event_id", sa.String(length=36), nullable=False),
        sa.Column(
            "processed_at",
            TZ3,
            server_default=sa.text("CURRENT_TIMESTAMP(3)"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("consumer", "event_id"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
    )


def downgrade() -> None:
    op.drop_table("processed_events")
    op.drop_index("idx_outbox_ready", table_name="outbox")
    op.drop_table("outbox")
