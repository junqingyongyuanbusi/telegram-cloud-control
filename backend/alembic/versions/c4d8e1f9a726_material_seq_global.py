"""素材编号改为全库连续递增

旧数据按名称各自从 1 开始编号（007456 是 1…10，007457 又从 1 开始）。
这里按 (名称, 原编号, 创建时间) 重排成一条连续编号，导入和新建都从这个编号往后接。

Revision ID: c4d8e1f9a726
Revises: f2a9c7e13b58
Create Date: 2026-12-01 15:10:00
"""

from __future__ import annotations

from alembic import op

revision = "c4d8e1f9a726"
down_revision = "f2a9c7e13b58"
branch_labels = None
depends_on = None

# 文字素材按名称分组、原编号顺序重排成一条全库递增编号
_RENUMBER_GLOBAL = """
WITH numbered AS (
    SELECT id, row_number() OVER (ORDER BY name, seq, created_at, id) AS rn
    FROM materials
    WHERE kind = 'text'
)
UPDATE materials AS m
SET seq = numbered.rn
FROM numbered
WHERE m.id = numbered.id
"""

# 回退到旧语义：每个名称内部从 1 开始
_RENUMBER_PER_NAME = """
WITH numbered AS (
    SELECT id, row_number() OVER (PARTITION BY name ORDER BY seq, created_at, id) AS rn
    FROM materials
    WHERE kind = 'text'
)
UPDATE materials AS m
SET seq = numbered.rn
FROM numbered
WHERE m.id = numbered.id
"""


def upgrade() -> None:
    op.execute(_RENUMBER_GLOBAL)


def downgrade() -> None:
    op.execute(_RENUMBER_PER_NAME)
