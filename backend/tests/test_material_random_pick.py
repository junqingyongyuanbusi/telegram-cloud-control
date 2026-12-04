"""素材群发「按素材组随机」的离线回归测试。

验证两件事：
1. `resolve_material(material_name=...)` 从同名素材组里取一条，组为空时报错；
2. worker 的素材群发在 payload 只给 `material_name` 时，对**每个目标**单独挑一条，
   不同目标拿到不同素材，而不是整批固定同一条。

运行：
    cd backend && .venv/bin/python -m unittest tests/test_material_random_pick.py
"""

from __future__ import annotations

import contextlib
import types
import unittest
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from app.models import MaterialKind, Task, TaskType, TgAccount
from app.services import material_pick
from app.services.material_pick import MaterialNotFound, resolve_material
from app.worker import campaign_tasks as campaign_mod

from tests.test_flood_wait_behavior import (
    _Harness,
    _ScriptedClient,
    _make_account,
    _make_task,
)


def _material(name: str, text: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        name=name,
        kind=MaterialKind.text,
        text=text,
        file_name=None,
        seq=0,
        created_at=datetime.now(timezone.utc),
    )


class _PoolSession:
    """只实现 resolve_material 用到的 scalars/get 的假会话。"""

    def __init__(self, rows: list[types.SimpleNamespace]) -> None:
        self.rows = rows
        self.statements: list[object] = []

    async def get(self, _model: type, key: object) -> types.SimpleNamespace | None:
        return next((row for row in self.rows if row.id == key), None)

    async def scalars(self, stmt: object) -> list[types.SimpleNamespace]:
        self.statements.append(stmt)
        return list(self.rows)


class ResolveMaterialTests(unittest.IsolatedAsyncioTestCase):
    async def test_material_id_returns_that_exact_row(self) -> None:
        first, second = _material("组A", "第一条"), _material("组A", "第二条")
        session = _PoolSession([first, second])
        picked = await resolve_material(session, material_id=second.id)  # type: ignore[arg-type]
        self.assertIs(picked, second)

    async def test_name_group_returns_a_member_of_the_pool(self) -> None:
        first, second = _material("组A", "第一条"), _material("组A", "第二条")
        session = _PoolSession([first, second])
        with patch.object(material_pick.random, "choice", side_effect=lambda rows: rows[1]):
            picked = await resolve_material(session, material_name="组A")  # type: ignore[arg-type]
        self.assertIs(picked, second)
        # 精确按名称过滤，不会把别的组混进来
        compiled = str(session.statements[0].compile(compile_kwargs={"literal_binds": True}))  # type: ignore[attr-defined]
        self.assertIn("materials.name = '组A'", compiled)

    async def test_empty_group_raises(self) -> None:
        session = _PoolSession([])
        with self.assertRaises(MaterialNotFound):
            await resolve_material(session, material_name="组A")  # type: ignore[arg-type]

    async def test_missing_selector_raises(self) -> None:
        session = _PoolSession([])
        with self.assertRaises(MaterialNotFound):
            await resolve_material(session)  # type: ignore[arg-type]


class MaterialSendPerTargetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.patches = [
            patch.object(campaign_mod, "sleep_human", AsyncMock()),
            patch.object(campaign_mod, "persist_message", AsyncMock()),
            patch.object(campaign_mod, "publish_message", AsyncMock()),
            patch.object(campaign_mod, "is_batch_cancelled", AsyncMock(return_value=False)),
            patch.object(campaign_mod.feishu_bitable, "push_material_sent", AsyncMock()),
            patch.object(campaign_mod, "resolve_material", AsyncMock()),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self.patches):
            p.stop()

    async def test_each_target_gets_its_own_random_pick(self) -> None:
        first, second = _material("组A", "第一条"), _material("组A", "第二条")
        campaign_mod.resolve_material.side_effect = [first, second]  # type: ignore[attr-defined]
        client = _ScriptedClient()
        harness = _Harness(client)
        account = harness.add(TgAccount, _make_account())
        task = harness.add(
            Task,
            _make_task(
                TaskType.material_send,
                account.id,
                {
                    "material_name": "组A",
                    "targets": ["@g1", "@g2"],
                    "min_interval": 0,
                    "max_interval": 0,
                },
            ),
        )

        with contextlib.ExitStack() as stack:
            from app.worker import task_runner as runner_mod
            from app.worker import worker as worker_mod

            stack.enter_context(patch.object(runner_mod, "session_scope", harness.session_scope))
            stack.enter_context(patch.object(worker_mod, "session_scope", harness.session_scope))
            ok = await harness.run_once(task)

        self.assertTrue(ok)
        # 两个目标各挑一次：第一条给 @g1，第二条给 @g2，不是整批同一条
        self.assertEqual(client.sent, [("@g1", "第一条"), ("@g2", "第二条")])
        self.assertEqual(campaign_mod.resolve_material.await_count, 2)  # type: ignore[attr-defined]
        self.assertEqual(task.result["material_name"], "组A")
        self.assertNotIn("material_id", task.result)


if __name__ == "__main__":
    unittest.main()
