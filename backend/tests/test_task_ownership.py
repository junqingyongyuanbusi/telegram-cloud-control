"""任务所有权、回收和 API Worker 心跳的离线回归测试。"""

from __future__ import annotations

import types
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from telethon.tl import types as tl_types

from app.api.bots import bot_tasks as bot_tasks_module
from app.core import events as core_events
from app.core import tasks as task_core
from app.models import TaskStatus, TaskType
from app.worker.task_runner import TaskRunner
from app.worker.telethon_account import TaskFailure


class _ExecuteSession:
    def __init__(self, rowcount: int = 1) -> None:
        self.rowcount = rowcount
        self.statements: list[object] = []
        self.commits = 0

    async def execute(self, statement: object) -> types.SimpleNamespace:
        self.statements.append(statement)
        return types.SimpleNamespace(rowcount=self.rowcount)

    async def commit(self) -> None:
        self.commits += 1


class _FlushSession:
    async def flush(self) -> None:
        return None


class TaskOwnershipTests(unittest.IsolatedAsyncioTestCase):
    def _running_task(self, *, worker_id: str = "worker-old") -> types.SimpleNamespace:
        return types.SimpleNamespace(
            id=uuid.uuid4(),
            status=TaskStatus.running,
            worker_id=worker_id,
            result={"logs": []},
            error="",
            attempts=1,
            max_attempts=5,
            next_run_at=datetime.now(timezone.utc),
            started_at=datetime.now(timezone.utc),
            completed_at=None,
        )

    async def test_requeue_clears_checkpoint_when_nothing_succeeded(self) -> None:
        task = types.SimpleNamespace(
            id=uuid.uuid4(),
            status=TaskStatus.failed,
            error="全部失败",
            worker_id=None,
            next_run_at=None,
            started_at=None,
            completed_at=datetime.now(timezone.utc),
            attempts=2,
            result={
                "sent": 0,
                "failed": 2,
                "material_send_checkpoint": True,
                "results": [{"target": "@a", "sent": False}, {"target": "@b", "sent": False}],
                "done_targets": ["@a", "@b"],
            },
        )

        await task_core.requeue_task(_FlushSession(), task)

        self.assertNotIn("material_send_checkpoint", task.result)
        self.assertNotIn("results", task.result)
        self.assertNotIn("done_targets", task.result)
        self.assertEqual(task.status, TaskStatus.pending)
        self.assertEqual(task.attempts, 0)

    async def test_requeue_keeps_checkpoint_when_some_target_succeeded(self) -> None:
        task = types.SimpleNamespace(
            id=uuid.uuid4(),
            status=TaskStatus.failed,
            error="中途失败",
            worker_id=None,
            next_run_at=None,
            started_at=None,
            completed_at=datetime.now(timezone.utc),
            attempts=2,
            result={
                "sent": 1,
                "failed": 1,
                "bulk_pm_checkpoint": True,
                "results": [{"target": "@a", "sent": True}, {"target": "@b", "sent": False}],
            },
        )

        await task_core.requeue_task(_FlushSession(), task)

        self.assertTrue(task.result["bulk_pm_checkpoint"])
        self.assertEqual([row["target"] for row in task.result["results"]], ["@a", "@b"])

    async def test_old_worker_cannot_complete_reclaimed_task(self) -> None:
        task = self._running_task()
        session = _ExecuteSession(rowcount=0)

        with self.assertRaises(task_core.TaskClaimError):
            await task_core.complete_task(
                session,
                task,
                {"sent": True},
                expected_worker_id="worker-old",
            )
        self.assertEqual(task.status, TaskStatus.running)

    async def test_old_worker_cannot_fail_reclaimed_task(self) -> None:
        task = self._running_task()
        session = _ExecuteSession(rowcount=0)

        with self.assertRaises(task_core.TaskClaimError):
            await task_core.fail_task(
                session,
                task,
                "旧 Worker 收尾",
                retryable=True,
                expected_worker_id="worker-old",
            )
        self.assertEqual(task.status, TaskStatus.running)

    async def test_worker_reclaim_requires_expired_owner_and_worker_task(self) -> None:
        session = _ExecuteSession(rowcount=0)
        count = await task_core.requeue_stale_running(
            session,
            started_before=datetime.now(timezone.utc) - timedelta(minutes=5),
        )

        self.assertEqual(count, 0)
        self.assertEqual(len(session.statements), 2)
        sql = "\n".join(str(statement) for statement in session.statements)
        self.assertIn("account_id", sql)
        self.assertIn("worker_id", sql)
        self.assertIn("leases", sql)

    async def test_empty_api_heartbeat_skips_reclaim(self) -> None:
        session = _ExecuteSession(rowcount=1)
        count = await bot_tasks_module.reclaim_stale_api_tasks(
            session,
            active_worker_ids=[],
        )

        self.assertEqual(count, 0)
        self.assertEqual(session.statements, [])

    async def test_api_reclaim_excludes_confirmed_live_workers(self) -> None:
        session = _ExecuteSession(rowcount=1)
        count = await bot_tasks_module.reclaim_stale_api_tasks(
            session,
            older_than_seconds=0,
            active_worker_ids=["api-live"],
        )

        self.assertEqual(count, 1)
        self.assertEqual(session.commits, 1)
        sql = str(session.statements[0])
        self.assertIn("worker_id", sql)
        self.assertIn("NOT IN", sql)
        self.assertIn("bot_id", sql)
        self.assertIn("account_id", sql)

    async def test_api_heartbeat_must_confirm_current_worker(self) -> None:
        redis = object()
        with (
            patch.object(bot_tasks_module, "get_redis", return_value=redis),
            patch.object(core_events, "set_worker_heartbeat", new=AsyncMock()),
            patch.object(
                core_events,
                "worker_heartbeats",
                new=AsyncMock(return_value=[]),
            ),
        ):
            active = await bot_tasks_module._refresh_api_heartbeats("api-current")

        self.assertIsNone(active)

    async def test_api_heartbeat_keeps_current_worker_and_other_workers(self) -> None:
        redis = object()
        with (
            patch.object(bot_tasks_module, "get_redis", return_value=redis),
            patch.object(core_events, "set_worker_heartbeat", new=AsyncMock()),
            patch.object(
                core_events,
                "worker_heartbeats",
                new=AsyncMock(
                    return_value=[
                        {"worker_id": "api-current"},
                        {"worker_id": "api-other"},
                        {"worker_id": "worker-telegram"},
                    ]
                ),
            ),
        ):
            active = await bot_tasks_module._refresh_api_heartbeats("api-current")

        self.assertEqual(active, {"api-current", "api-other"})

    async def test_public_group_join_failure_is_not_downgraded_to_private_send(self) -> None:
        worker = types.SimpleNamespace(worker_id="worker", redis=object())
        runner = TaskRunner(worker)
        task = types.SimpleNamespace(
            id=uuid.uuid4(),
            type=TaskType.material_send,
            payload={},
        )
        account = types.SimpleNamespace(id=uuid.uuid4())
        channel = tl_types.Channel(
            id=123,
            title="public",
            photo=tl_types.ChatPhotoEmpty(),
            date=datetime.now(timezone.utc),
            access_hash=1,
            username="public",
        )

        with (
            patch.object(runner, "_resolve_send_target", new=AsyncMock(return_value=channel)),
            patch.object(
                runner,
                "_join_target_for_pipeline",
                new=AsyncMock(side_effect=TaskFailure("加入公开群失败", retryable=False)),
            ),
        ):
            with self.assertRaises(TaskFailure):
                await runner._material_target_entity(
                    None,
                    task,
                    account,
                    object(),
                    "@public",
                    ensure_membership=True,
                    auto_verify=False,
                    verify_timeout=30,
                )


if __name__ == "__main__":
    unittest.main()
