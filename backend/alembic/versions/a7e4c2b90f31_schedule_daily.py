"""定时计划支持「每天定点」与次数上限

Revision ID: a7e4c2b90f31
Revises: c4d8e1f9a726
Create Date: 2026-11-30 23:35:00.000000

- `repeat_kind`：interval（旧的「每 N 分钟」）| daily（每天 HH:MM）
- `daily_time`：daily 模式下本机时区的定点时刻，例如 "10:00"
- `total_runs`：自动执行次数上限，0 = 不限；例如 7 = 连续 7 天
- `scheduled_runs`：已自动执行的次数（手动「立即执行」不计），用来算轮发序号与是否跑满

老数据默认 repeat_kind=interval，语义与升级前完全一致。
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a7e4c2b90f31"
down_revision: Union[str, None] = "c4d8e1f9a726"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "campaign_schedules",
        sa.Column("repeat_kind", sa.String(length=16), nullable=False, server_default="interval"),
    )
    op.add_column(
        "campaign_schedules",
        sa.Column("daily_time", sa.String(length=5), nullable=False, server_default=""),
    )
    op.add_column(
        "campaign_schedules",
        sa.Column("total_runs", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "campaign_schedules",
        sa.Column("scheduled_runs", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("campaign_schedules", "scheduled_runs")
    op.drop_column("campaign_schedules", "total_runs")
    op.drop_column("campaign_schedules", "daily_time")
    op.drop_column("campaign_schedules", "repeat_kind")
