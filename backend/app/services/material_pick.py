"""素材选择：按 id 取一条，或从「同名素材池」里轮发一条。

素材名允许重复（粘贴导入时同一个 Code 下会有多条文案），所以一次群发可以只给名字。
选中规则：
- 给了 `material_id` 就只用它；
- 只给 `material_name` 时按名称**精确匹配**取出整组（007456 不会碰到 007457）；
- `seed` 非空时用 md5(seed + 素材 id) 做稳定洗牌，并按 `occurrence` 取模——同一条计划
  每次执行换一条，池子用完之前不重复；没有 seed（即时发送）则真随机。

调度器在展开「一号一任务」之前调用一次，把选中的 material_id 交给现有提交路径，
保证同一次执行里所有账号发的是同一条内容。
"""

from __future__ import annotations

import hashlib
import random
import uuid
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Material


class MaterialNotFound(ValueError):
    """素材不存在 / 名称下没有素材：由调用方转成面向用户的 404。"""


async def resolve_material(
    session: AsyncSession,
    *,
    material_id: Optional[uuid.UUID] = None,
    material_name: Optional[str] = None,
    seed: Optional[str] = None,
    occurrence: int = 0,
) -> Material:
    """按 id 或名称取一条素材；名称模式支持稳定轮发。"""
    if material_id is not None:
        row = await session.get(Material, material_id)
        if row is None:
            raise MaterialNotFound("素材不存在（可能已被删除）")
        return row

    name = (material_name or "").strip()
    if not name:
        raise MaterialNotFound("material_id 与 material_name 至少要给一个")

    rows = list(
        await session.scalars(
            select(Material)
            .where(Material.name == name)
            .order_by(Material.seq, Material.created_at, Material.id)
        )
    )
    if not rows:
        raise MaterialNotFound(f"没有名为「{name}」的素材，请先在素材库导入")

    if not seed:
        return random.choice(rows)
    ordered = sorted(rows, key=lambda row: hashlib.md5(f"{seed}:{row.id}".encode("utf-8")).hexdigest())
    return ordered[max(0, int(occurrence)) % len(ordered)]
