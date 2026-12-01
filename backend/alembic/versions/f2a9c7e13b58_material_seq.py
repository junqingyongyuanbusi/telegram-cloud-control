"""素材名恢复为编码本体，序号拆到 seq 列

旧数据的名称把序号和编码写在一起（007456-03），这里拆成 name=007456、seq=3，
名称从此可以重复，同组素材靠 seq 区分。

Revision ID: f2a9c7e13b58
Revises: d4e8b6a2f037
Create Date: 2026-12-01 14:32:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "f2a9c7e13b58"
down_revision = "d4e8b6a2f037"
branch_labels = None
depends_on = None

# `.+` 要求横线前至少一个字符，避免把「-01」这种名字截成空名
_SPLIT_SEQ_FROM_NAME = """
UPDATE materials
SET seq = substring(name from '([0-9]+)$')::int,
    name = substring(name from '^(.*)-([0-9]+)$')
WHERE name ~ '^.+-[0-9]+$'
"""

_REBUILD_NAME = """
UPDATE materials
SET name = name || '-' || lpad(seq::text, 2, '0')
WHERE seq > 0
"""


def upgrade() -> None:
    op.add_column(
        "materials",
        sa.Column("seq", sa.Integer(), nullable=False, server_default="0"),
    )
    op.execute(_SPLIT_SEQ_FROM_NAME)


def downgrade() -> None:
    op.execute(_REBUILD_NAME)
    op.drop_column("materials", "seq")
