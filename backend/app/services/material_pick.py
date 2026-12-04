"""素材选择：按 id 取一条，或从「同名素材组」里随机取一条。

素材名允许重复（粘贴导入时同一个 Code 下会有多条文案），所以一次群发可以只给名字。
选中规则：
- 给了 `material_id` 就只用它；
- 只给 `material_name` 时按名称**精确匹配**取出整组（007456 不会碰到 007457），
  每次调用随机返回组里的一条。

素材群发在 worker 里对每个目标调用一次，所以每个账号、每个群拿到的内容各自独立，
不再像以前那样在提交任务时就定死一条、整批发同一个。
"""

from __future__ import annotations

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
) -> Material:
    """按 id 或名称取一条素材；名称模式随机返回组里的一条。"""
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

    return random.choice(rows)
