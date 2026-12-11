"""新增个人 API Key 表（user_api_keys）与一次性定时字段（campaign_schedules.run_at）

Revision ID: e8f1a2b3c4d5
Revises: a7e4c2b90f31
Create Date: 2026-12-11 00:35:00.000000

纯加法迁移：
- 新建 `user_api_keys` 表：支撑 CLI / AI 助手长期 API Key 鉴权与前端 Reveal / Copy / Rotate Key；
- 为 `campaign_schedules` 新增可空 `run_at`（TIMESTAMPTZ）：支撑 `repeat_kind="once"` 一次性指定日期发布。
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e8f1a2b3c4d5"
down_revision: Union[str, None] = "a7e4c2b90f31"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "user_api_keys",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("key_tail", sa.String(length=8), nullable=False),
        sa.Column("key_hash", sa.String(length=64), nullable=False),
        sa.Column("key_enc", sa.String(length=512), nullable=False),
        sa.Column("rotated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_ip", sa.String(length=64), nullable=False, server_default=""),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index("uq_user_api_keys_user_id", "user_api_keys", ["user_id"], unique=True)
    op.create_index("uq_user_api_keys_key_hash", "user_api_keys", ["key_hash"], unique=True)

    op.add_column(
        "campaign_schedules",
        sa.Column("run_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("campaign_schedules", "run_at")
    op.drop_index("uq_user_api_keys_key_hash", table_name="user_api_keys")
    op.drop_index("uq_user_api_keys_user_id", table_name="user_api_keys")
    op.drop_table("user_api_keys")
