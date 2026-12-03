"""限流（FloodWait）后行为的离线回归测试。

验证真实执行链路（TaskRunner.run / fail_task / allow_action / note_flood /
GroupVerifier / resolve_entity / Worker._execute_tasks）在遇到 Telegram FloodWaitError 时：
1. 立即暂停并记冷却、不继续撞后续目标或群；
2. 保留有序断点，冷却后只补未完成目标，不重复发送已完成目标；
3. 有进展的暂停不消耗尝试次数，无进展的连续限流会耗尽重试上限；
4. 同号任务在同轮认领中串行等待前序任务落库，异号任务仍可并发执行。

运行：
    cd backend && .venv/bin/python -m unittest tests/test_flood_wait_behavior.py
"""

from __future__ import annotations

import asyncio
import contextlib
import types
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch

from telethon import functions
from telethon.errors import FloodWaitError, InviteRequestSentError, UserAlreadyParticipantError
from telethon.tl import types as tl_types

from app.core import tasks as task_core
from app.models import (
    AccountStatus,
    Dialog,
    Material,
    MaterialKind,
    Task,
    TaskStatus,
    TaskType,
    TgAccount,
)
from app.services import feishu_bitable, throttle
from app.worker import campaign_tasks as campaign_mod
from app.worker import entities as entities_mod
from app.worker import task_runner as runner_mod
from app.worker import worker as worker_mod
from app.worker.group_verify import GroupVerifier
from app.worker.task_runner import ClaimedTask, TaskRunner
from app.worker.telethon_account import TaskFailure


class _FakeRedis:
    """最小内存 Redis：覆盖节流读写。"""

    def __init__(self) -> None:
        self._store: dict[str, str] = {}

    async def get(self, key: str) -> Any:
        return self._store.get(key)

    async def set(self, key: str, value: Any, ex: int | None = None) -> bool:
        if key.startswith("tgcc:throttle:last:"):
            value = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        self._store[key] = str(value)
        return True

    async def incrby(self, key: str, amount: int) -> int:
        val = int(self._store.get(key) or 0) + int(amount)
        self._store[key] = str(val)
        return val

    async def expire(self, key: str, seconds: int) -> bool:
        return True


class _FakeSession:
    """支持 get/flush/commit 与少量查询的内存会话。"""

    def __init__(self, store: dict[tuple[type, Any], Any]) -> None:
        self.store = store
        self.commits = 0
        self.flushes = 0

    async def get(self, model: type, key: Any) -> Any:
        return self.store.get((model, key))

    async def flush(self) -> None:
        self.flushes += 1

    async def commit(self) -> None:
        self.commits += 1

    async def scalar(self, stmt: Any) -> Any:
        # _task_still_running 查询 Task.status
        compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        task_rows = [(obj.id, obj) for (model, _key), obj in self.store.items() if model is Task]
        for task_id, obj in task_rows:
            if str(task_id) in compiled:
                return obj.status
        if "tasks.status" in compiled and task_rows:
            return task_rows[0][1].status
        return None

    async def scalars(self, stmt: Any) -> list[Any]:
        entity = stmt.column_descriptions[0].get("entity") if getattr(stmt, "column_descriptions", None) else None
        if entity is Task:
            compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
            return [
                obj
                for (model, _), obj in self.store.items()
                if model is Task and str(obj.id).replace("-", "") in compiled
            ]
        now = datetime.now(timezone.utc)
        return [
            obj
            for (model, _), obj in self.store.items()
            if model is TgAccount
            and obj.status == AccountStatus.limited
            and obj.flood_until is not None
            and obj.flood_until <= now
        ]

    async def execute(self, stmt: Any) -> Any:
        # _recover_expired_limits 用单条 UPDATE 恢复账号：内存会话照着 SQL 的效果改一遍，
        # 否则测出来的是「ORM 有没有赋值」，而不是「SQL 条件对不对」。
        compiled = str(stmt)  # 不渲染参数：JSONB 的 literal_binds 编译不出来
        if "UPDATE tg_accounts" in compiled:
            now = datetime.now(timezone.utc)
            count = 0
            for (model, _), obj in self.store.items():
                if (
                    model is TgAccount
                    and obj.status == AccountStatus.limited
                    and obj.flood_until is not None
                    and obj.flood_until <= now
                ):
                    obj.status = AccountStatus.healthy
                    obj.status_reason = ""
                    obj.flood_until = None
                    count += 1
            return types.SimpleNamespace(rowcount=count)
        return types.SimpleNamespace(rowcount=1)


class _FakeWorker:
    def __init__(self, client: Any) -> None:
        self.worker_id = "test-worker"
        self.telegram_ready = True
        self.redis = _FakeRedis()
        self._clients: dict[uuid.UUID, Any] = {}
        self.default_client = client
        self.invalidated: list[tuple[uuid.UUID, bool]] = []

    def get_connection(self, account_id: uuid.UUID) -> Any:
        client = self._clients.get(account_id, self.default_client)
        return types.SimpleNamespace(require_client=lambda: client)

    async def invalidate_connection(self, account_id: uuid.UUID, *, drop: bool = False) -> None:
        self.invalidated.append((account_id, drop))


def _make_account(account_id: uuid.UUID | None = None) -> Any:
    return types.SimpleNamespace(
        id=account_id or uuid.uuid4(),
        status=AccountStatus.healthy,
        status_reason="",
        last_error="",
        flood_until=None,
        flood_strikes=0,
        risk_flags={},
        last_checked_at=None,
        display_name="tester",
        phone="10001",
        username="tester",
        created_at=datetime.now(timezone.utc) - timedelta(days=60),
    )


def _make_task(
    task_type: TaskType,
    account_id: uuid.UUID,
    payload: dict[str, Any],
    *,
    max_attempts: int = 5,
    dialog_id: uuid.UUID | None = None,
) -> Any:
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        type=task_type,
        status=TaskStatus.pending,
        account_id=account_id,
        dialog_id=dialog_id,
        payload=payload,
        result={},
        error="",
        attempts=0,
        max_attempts=max_attempts,
        next_run_at=datetime.now(timezone.utc),
        worker_id=None,
        started_at=None,
        completed_at=None,
    )


class _Harness:
    """把 TaskRunner.run 接到内存会话和可控 Telethon 客户端。"""

    def __init__(self, client: Any) -> None:
        self.store: dict[tuple[type, Any], Any] = {}
        self.worker = _FakeWorker(client)
        self.runner = TaskRunner(self.worker)  # type: ignore[arg-type]

    def add(self, model: type, obj: Any) -> Any:
        self.store[(model, obj.id)] = obj
        return obj

    @contextlib.asynccontextmanager
    async def session_scope(self):
        yield _FakeSession(self.store)

    async def run_once(self, task: Any) -> bool:
        # 模拟 claim_tasks：pending -> running，attempts += 1，持有者写成本 Worker
        task.status = TaskStatus.running
        task.worker_id = self.worker.worker_id
        task.attempts += 1
        claim = ClaimedTask(
            id=task.id,
            type=task.type.value,
            account_id=task.account_id,
            dialog_id=task.dialog_id,
            payload=dict(task.payload),
            attempts=task.attempts,
            max_attempts=task.max_attempts,
        )
        return await self.runner.run(claim)


class _ScriptedClient:
    """按目标/请求脚本化返回或抛 FloodWaitError 的假 Telethon 客户端。"""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.joined: list[str] = []
        self.left: list[str] = []
        self.added: list[str] = []
        self.resolve_calls: list[str] = []
        self.fail_on_send: dict[str, BaseException] = {}
        self.fail_on_resolve: dict[str, BaseException] = {}
        self.fail_on_join: dict[str, BaseException] = {}
        self.fail_on_leave: dict[str, BaseException] = {}
        self.fail_on_add: dict[str, BaseException] = {}
        self.send_sequence_errors: list[BaseException | None] = []
        self._msg_id = 100
        self._id_map: dict[str, int] = {}

    def _entity_for(self, raw: Any) -> Any:
        key = str(raw).lstrip("@")
        if key not in self._id_map:
            self._id_map[key] = 1000 + len(self._id_map)
        if key in {"m1", "m2"}:
            return tl_types.User(
                id=self._id_map[key],
                access_hash=1,
                first_name=key,
                username=key,
            )
        if key in {"lg1", "lg2", "lg3"}:
            return tl_types.Channel(
                id=2000 + len(self._id_map),
                title=key,
                photo=tl_types.ChatPhotoEmpty(),
                date=datetime.now(timezone.utc),
                access_hash=1,
                username=key,
            )
        chat_id = self._id_map[key]
        return types.SimpleNamespace(id=chat_id, title=key, username=key)

    async def get_entity(self, raw: Any) -> Any:
        key = str(raw)
        self.resolve_calls.append(key)
        if key in self.fail_on_resolve:
            exc = self.fail_on_resolve.pop(key)
            raise exc
        return self._entity_for(key)

    async def send_message(self, entity: Any, text: str, **_kwargs: Any) -> Any:
        target = f"@{entity.username}" if getattr(entity, "username", None) else str(entity.id)
        if self.send_sequence_errors:
            exc = self.send_sequence_errors.pop(0)
            if exc is not None:
                raise exc
        if target in self.fail_on_send:
            exc = self.fail_on_send.pop(target)
            raise exc
        self.sent.append((target, text))
        self._msg_id += 1
        return types.SimpleNamespace(id=self._msg_id, date=datetime.now(timezone.utc))

    async def send_file(self, entity: Any, _path: str, **kwargs: Any) -> Any:
        return await self.send_message(entity, kwargs.get("caption") or "")

    async def get_dialogs(self, **_kwargs: Any) -> list[Any]:
        return []

    async def delete_dialog(self, _entity: Any) -> None:
        return None

    async def __call__(self, request: Any) -> Any:
        if isinstance(request, functions.contacts.ResolveUsernameRequest):
            key = f"@{request.username}"
            if key in self.fail_on_resolve:
                raise self.fail_on_resolve.pop(key)
            chat = tl_types.Channel(
                id=2000 + len(self._id_map),
                title=request.username,
                photo=tl_types.ChatPhotoEmpty(),
                date=datetime.now(timezone.utc),
                access_hash=1,
                username=request.username,
            )
            return types.SimpleNamespace(chats=[chat], users=[])
        if isinstance(request, functions.channels.JoinChannelRequest):
            key = f"@{request.channel.username}"
            if key in self.fail_on_join:
                raise self.fail_on_join.pop(key)
            if key in self.joined:
                raise UserAlreadyParticipantError(request=request)
            self.joined.append(key)
            return types.SimpleNamespace(chats=[request.channel])
        if isinstance(request, functions.channels.LeaveChannelRequest):
            key = f"@{request.channel.username}"
            if key in self.fail_on_leave:
                raise self.fail_on_leave.pop(key)
            self.left.append(key)
            return types.SimpleNamespace()
        if isinstance(request, functions.messages.DeleteChatUserRequest):
            self.left.append(str(request.chat_id))
            return types.SimpleNamespace()
        if isinstance(request, functions.channels.InviteToChannelRequest):
            member_id = request.users[0].user_id
            member_name = next(
                (name for name, value in self._id_map.items() if value == member_id), str(member_id)
            )
            member = f"@{member_name}"
            if member in self.fail_on_add:
                raise self.fail_on_add.pop(member)
            self.added.append(member)
            return types.SimpleNamespace()
        if isinstance(request, functions.messages.AddChatUserRequest):
            member_id = getattr(request.user_id, "user_id", request.user_id)
            member_name = next(
                (name for name, value in self._id_map.items() if value == member_id), str(member_id)
            )
            member = f"@{member_name}"
            if member in self.fail_on_add:
                raise self.fail_on_add.pop(member)
            self.added.append(member)
            return types.SimpleNamespace()
        raise AssertionError(f"未预期的请求类型：{type(request)}")


async def _noop_async(*_args: Any, **_kwargs: Any) -> Any:
    return None


class FloodWaitBehaviorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.patches = [
            patch.object(throttle, "_outside_active_window", return_value=None),
            patch.object(campaign_mod, "sleep_human", _noop_async),
            patch.object(campaign_mod, "persist_message", _noop_async),
            patch.object(campaign_mod, "publish_message", _noop_async),
            patch.object(campaign_mod, "is_batch_cancelled", _noop_async),
            patch.object(feishu_bitable, "push_material_sent", _noop_async),
            patch.object(runner_mod.core_events, "publish_task_event", _noop_async),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self.patches):
            p.stop()

    def _bind_session(self, harness: _Harness) -> contextlib.ExitStack:
        stack = contextlib.ExitStack()
        stack.enter_context(patch.object(runner_mod, "session_scope", harness.session_scope))
        stack.enter_context(patch.object(worker_mod, "session_scope", harness.session_scope))
        return stack

    async def test_material_send_pauses_checkpoints_and_resumes_without_duplicates(self) -> None:
        client = _ScriptedClient()
        client.fail_on_send["@g2"] = FloodWaitError(request=None, capture=24)
        harness = _Harness(client)
        account = harness.add(TgAccount, _make_account())
        material = harness.add(
            Material,
            types.SimpleNamespace(
                id=uuid.uuid4(),
                name="测试物料",
                kind=MaterialKind.text,
                text="你好，这是一条测试素材",
                file_name=None,
            ),
        )
        task = harness.add(
            Task,
            _make_task(
                TaskType.material_send,
                account.id,
                {
                    "material_id": str(material.id),
                    "targets": ["@g1", "@g2", "@g3"],
                    "min_interval": 0,
                    "max_interval": 0,
                },
            ),
        )

        with self._bind_session(harness):
            ok_first = await harness.run_once(task)
            self.assertFalse(ok_first)
            # 吃到限流后立即停止，@g3 没有被尝试，@g1 只发了一次
            self.assertEqual([t for t, _ in client.sent], ["@g1"])
            self.assertEqual(account.status, AccountStatus.limited)
            self.assertEqual(account.flood_strikes, 1)
            self.assertIsNotNone(account.flood_until)
            self.assertEqual(task.status, TaskStatus.pending)
            # 第 1 个目标已推进，本次暂停不消耗重试次数
            self.assertEqual(task.attempts, 0)
            self.assertEqual(task.result["stage"], "flood_wait")
            self.assertTrue(task.result["material_send_checkpoint"])
            self.assertEqual([r["target"] for r in task.result["results"]], ["@g1"])
            self.assertGreater(
                (task.next_run_at - datetime.now(timezone.utc)).total_seconds(),
                24,
            )

            # 冷却期未过时就算被提前唤醒，也应先被节流闸门拦下
            ok_early = await harness.run_once(task)
            self.assertFalse(ok_early)
            self.assertEqual(len(client.sent), 1)
            self.assertEqual(task.attempts, 0)

            # 模拟冷却期过去后自动恢复，再续跑剩余目标
            account.flood_until = datetime.now(timezone.utc) - timedelta(seconds=1)
            async with harness.session_scope() as session:
                fake_worker = worker_mod.Worker()
                fake_worker.worker_id = "w1"
                recovered = await fake_worker._recover_expired_limits(session)
                self.assertEqual(recovered, 1)
            self.assertEqual(account.status, AccountStatus.healthy)

            ok_second = await harness.run_once(task)
            self.assertTrue(ok_second)
            self.assertEqual(task.status, TaskStatus.completed)
            self.assertEqual([t for t, _ in client.sent], ["@g1", "@g2", "@g3"])
            self.assertEqual(task.result["sent"], 3)
            self.assertEqual(task.result["failed"], 0)

    async def test_material_send_records_join_request_as_pending_approval(self) -> None:
        """需要管理员审批的群：入群申请已提交，记待审批而不是失败。"""
        client = _ScriptedClient()
        client.fail_on_join["@lg2"] = InviteRequestSentError(request=None)
        harness = _Harness(client)
        account = harness.add(TgAccount, _make_account())
        material = harness.add(
            Material,
            types.SimpleNamespace(
                id=uuid.uuid4(),
                name="物料",
                kind=MaterialKind.text,
                text="正文",
                file_name=None,
            ),
        )
        task = harness.add(
            Task,
            _make_task(
                TaskType.material_send,
                account.id,
                {
                    "material_id": str(material.id),
                    "targets": ["@lg1", "@lg2"],
                    "ensure_membership": True,
                    "auto_verify": False,
                    "min_interval": 0,
                    "max_interval": 0,
                },
            ),
        )

        with self._bind_session(harness):
            ok = await harness.run_once(task)

        self.assertTrue(ok)
        self.assertEqual(task.status, TaskStatus.completed)
        self.assertEqual([t for t, _ in client.sent], ["@lg1"])
        self.assertEqual(task.result["sent"], 1)
        self.assertEqual(task.result["failed"], 0)
        self.assertEqual(task.result["pending_approval"], 1)
        self.assertTrue(task.result["results"][1]["pending_approval"])

    async def test_material_send_wrapped_resolve_flood_wait_also_pauses_and_refund_only_on_progress(self) -> None:
        client = _ScriptedClient()
        # 第一个目标在 resolve_entity 阶段就触发 FloodWaitError（无进展）
        client.fail_on_resolve["@g1"] = FloodWaitError(request=None, capture=18)
        harness = _Harness(client)
        account = harness.add(TgAccount, _make_account())
        material = harness.add(
            Material,
            types.SimpleNamespace(
                id=uuid.uuid4(),
                name="物料",
                kind=MaterialKind.text,
                text="正文",
                file_name=None,
            ),
        )
        task = harness.add(
            Task,
            _make_task(
                TaskType.material_send,
                account.id,
                {"material_id": str(material.id), "targets": ["@g1", "@g2"]},
                max_attempts=2,
            ),
        )

        with self._bind_session(harness):
            await harness.run_once(task)
            self.assertEqual(account.status, AccountStatus.limited)
            self.assertEqual(task.status, TaskStatus.pending)
            # 无任何推进时应消耗一次尝试次数，防止死循环
            self.assertEqual(task.attempts, 1)
            self.assertEqual(client.sent, [])

            account.flood_until = datetime.now(timezone.utc) - timedelta(seconds=1)
            client.fail_on_resolve["@g1"] = FloodWaitError(request=None, capture=18)
            await harness.run_once(task)
            self.assertEqual(task.status, TaskStatus.failed)
            self.assertEqual(task.attempts, 2)

    async def test_material_send_rejects_legacy_partial_result_without_checkpoint(self) -> None:
        client = _ScriptedClient()
        harness = _Harness(client)
        account = harness.add(TgAccount, _make_account())
        material = harness.add(
            Material,
            types.SimpleNamespace(
                id=uuid.uuid4(),
                name="物料",
                kind=MaterialKind.text,
                text="正文",
                file_name=None,
            ),
        )
        task = harness.add(
            Task,
            _make_task(
                TaskType.material_send,
                account.id,
                {"material_id": str(material.id), "targets": ["@g1", "@g2"]},
            ),
        )
        task.result = {"sent": 1}

        with self._bind_session(harness):
            ok = await harness.run_once(task)
            self.assertFalse(ok)
            self.assertEqual(task.status, TaskStatus.failed)
            self.assertEqual(client.sent, [])

    async def test_bulk_pm_pauses_and_resumes_from_flood_target(self) -> None:
        client = _ScriptedClient()
        client.fail_on_send["@u2"] = FloodWaitError(request=None, capture=15)
        harness = _Harness(client)
        account = harness.add(TgAccount, _make_account())
        task = harness.add(
            Task,
            _make_task(
                TaskType.bulk_pm,
                account.id,
                {"targets": ["@u1", "@u2", "@u3"], "text": "hello", "min_interval": 0, "max_interval": 0},
            ),
        )

        with self._bind_session(harness):
            self.assertFalse(await harness.run_once(task))
            self.assertEqual([t for t, _ in client.sent], ["@u1"])
            self.assertEqual(task.status, TaskStatus.pending)
            self.assertEqual(task.attempts, 0)
            self.assertEqual(account.status, AccountStatus.limited)

            account.flood_until = datetime.now(timezone.utc) - timedelta(seconds=1)
            account.status = AccountStatus.healthy
            self.assertTrue(await harness.run_once(task))
            self.assertEqual([t for t, _ in client.sent], ["@u1", "@u2", "@u3"])
            self.assertEqual(task.result["sent"], 3)

    async def test_group_broadcast_marks_limited_and_pauses(self) -> None:
        client = _ScriptedClient()
        client.fail_on_send["@group1"] = FloodWaitError(request=None, capture=20)
        harness = _Harness(client)
        account = harness.add(TgAccount, _make_account())
        task = harness.add(
            Task,
            _make_task(
                TaskType.group_broadcast,
                account.id,
                {"target": "@group1", "text": "broadcast"},
            ),
        )

        with self._bind_session(harness):
            self.assertFalse(await harness.run_once(task))
            self.assertEqual(account.status, AccountStatus.limited)
            self.assertEqual(account.flood_strikes, 1)
            self.assertEqual(task.status, TaskStatus.pending)
            self.assertEqual(task.result["stage"], "flood_wait")

            account.flood_until = datetime.now(timezone.utc) - timedelta(seconds=1)
            account.status = AccountStatus.healthy
            self.assertTrue(await harness.run_once(task))
            self.assertEqual([t for t, _ in client.sent], ["@group1"])

    async def test_join_group_and_group_verifier_propagate_flood_wait(self) -> None:
        client = _ScriptedClient()
        # 第 2 个群加群时触发 FloodWait
        client.fail_on_join["@grp2"] = FloodWaitError(request=None, capture=12)
        harness = _Harness(client)
        account = harness.add(TgAccount, _make_account())
        task = harness.add(
            Task,
            _make_task(
                TaskType.join_group,
                account.id,
                {"targets": ["@grp1", "@grp2"], "auto_verify": True, "min_interval": 0, "max_interval": 0},
            ),
        )

        # GroupVerifier 必须把 FloodWaitError 原样向上抛，不能被内部 BaseException 吞掉
        async def _verify_side_effect(self_verifier: GroupVerifier, chat: Any, timeout: float = 150) -> dict:
            if getattr(chat, "username", "") == "grp2":
                raise FloodWaitError(request=None, capture=14)
            return {"attempted": True, "passed": True}

        with (
            self._bind_session(harness),
            patch.object(campaign_mod.CampaignTasksMixin, "_remember_joined_chat", _noop_async),
            patch.object(GroupVerifier, "handle", _verify_side_effect),
        ):
            self.assertFalse(await harness.run_once(task))
            self.assertEqual(client.joined, ["@grp1"])
            self.assertEqual(task.status, TaskStatus.pending)
            self.assertEqual(task.attempts, 0)

            # 恢复后加完 @grp2，在验证 @grp2 时再次遇到 FloodWaitError
            account.flood_until = datetime.now(timezone.utc) - timedelta(seconds=1)
            account.status = AccountStatus.healthy
            self.assertFalse(await harness.run_once(task))
            self.assertEqual(client.joined, ["@grp1", "@grp2"])
            # 刚加进 @grp2 属于本轮进展，不扣尝试次数
            self.assertEqual(task.attempts, 0)

            # 如果验证再次直接遇到 FloodWaitError 且本轮没有任何进展，应消耗一次尝试次数
            account.flood_until = datetime.now(timezone.utc) - timedelta(seconds=1)
            account.status = AccountStatus.healthy
            self.assertFalse(await harness.run_once(task))
            self.assertEqual(task.attempts, 1)

        # 额外直接验证 GroupVerifier 内部捕获点不会吞掉 FloodWaitError
        class _FloodingVerifyClient:
            async def get_entity(self, _raw: Any) -> Any:
                raise FloodWaitError(request=None, capture=9)

            async def get_messages(self, *_args: Any, **_kwargs: Any) -> Any:
                raise FloodWaitError(request=None, capture=9)

            async def send_message(self, *_args: Any, **_kwargs: Any) -> Any:
                raise FloodWaitError(request=None, capture=9)

            async def __call__(self, _req: Any) -> Any:
                raise FloodWaitError(request=None, capture=9)

        verifier = GroupVerifier(_FloodingVerifyClient())
        chat = types.SimpleNamespace(id=123, username="grp")
        with self.assertRaises(FloodWaitError):
            await verifier._member_state(chat)
        with self.assertRaises(FloodWaitError):
            await verifier._can_send(chat)
        with self.assertRaises(FloodWaitError):
            await verifier._scan_messages(chat, types.SimpleNamespace(id=1), set())
        with self.assertRaises(FloodWaitError):
            await verifier._retry_join(chat)

    async def test_join_and_send_pauses_without_marking_limited_target_done(self) -> None:
        client = _ScriptedClient()
        # 第一个群正常加+发；第二个群加完后发送阶段被限流
        client.fail_on_send["@js2"] = FloodWaitError(request=None, capture=16)
        harness = _Harness(client)
        account = harness.add(TgAccount, _make_account())
        task = harness.add(
            Task,
            _make_task(
                TaskType.join_and_send,
                account.id,
                {
                    "targets": ["@js1", "@js2"],
                    "text": "hi group",
                    "auto_verify": False,
                    "join_min_interval": 0,
                    "join_max_interval": 0,
                    "send_min_interval": 0,
                    "send_max_interval": 0,
                },
            ),
        )

        with (
            self._bind_session(harness),
            patch.object(campaign_mod.CampaignTasksMixin, "_remember_joined_chat", _noop_async),
        ):
            self.assertFalse(await harness.run_once(task))
            self.assertEqual([t for t, _ in client.sent], ["@js1"])
            self.assertNotIn("@js2", task.result.get("done_targets", []))
            self.assertEqual(task.attempts, 0)

            account.flood_until = datetime.now(timezone.utc) - timedelta(seconds=1)
            account.status = AccountStatus.healthy
            self.assertTrue(await harness.run_once(task))
            # @js1 不应重复发送，@js2 必须补发成功
            self.assertEqual([t for t, _ in client.sent], ["@js1", "@js2"])
            self.assertEqual(task.result["sent"], 2)

    async def test_leave_group_and_force_add_pause_and_resume(self) -> None:
        client = _ScriptedClient()
        client.fail_on_leave["@lg2"] = FloodWaitError(request=None, capture=10)
        client.fail_on_add["@m2"] = FloodWaitError(request=None, capture=10)
        harness = _Harness(client)
        account = harness.add(TgAccount, _make_account())

        leave_task = harness.add(
            Task,
            _make_task(
                TaskType.leave_group,
                account.id,
                {"targets": ["@lg1", "@lg2", "@lg3"], "min_interval": 0, "max_interval": 0},
            ),
        )
        add_task = harness.add(
            Task,
            _make_task(
                TaskType.force_add_member,
                account.id,
                {"group": "@hostgrp", "members": ["@m1", "@m2"]},
            ),
        )

        with self._bind_session(harness):
            self.assertFalse(await harness.run_once(leave_task))
            self.assertEqual(client.left, ["@lg1"])
            account.flood_until = datetime.now(timezone.utc) - timedelta(seconds=1)
            account.status = AccountStatus.healthy
            self.assertTrue(await harness.run_once(leave_task))
            self.assertEqual(client.left, ["@lg1", "@lg2", "@lg3"])

            self.assertFalse(await harness.run_once(add_task))
            self.assertEqual(client.added, ["@m1"])
            account.flood_until = datetime.now(timezone.utc) - timedelta(seconds=1)
            account.status = AccountStatus.healthy
            self.assertTrue(await harness.run_once(add_task))
            self.assertEqual(client.added, ["@m1", "@m2"])

    async def test_storm_chat_pauses_immediately_and_resumes_exact_remaining_rounds(self) -> None:
        client = _ScriptedClient()
        # 第 1 轮成功，第 2 轮触发 FloodWait，后续第 2、3 轮成功
        client.send_sequence_errors = [
            None,
            FloodWaitError(request=None, capture=22),
            None,
            None,
        ]
        harness = _Harness(client)
        account = harness.add(TgAccount, _make_account())
        task = harness.add(
            Task,
            _make_task(
                TaskType.storm_chat,
                account.id,
                {
                    "target": "@chatgrp",
                    "texts": ["hi"],
                    "rounds": 3,
                    "min_interval": 0,
                    "max_interval": 0,
                },
            ),
        )

        with (
            self._bind_session(harness),
            patch.object(asyncio, "sleep", side_effect=AssertionError("不应该在协程内 sleep 等限流")),
        ):
            self.assertFalse(await harness.run_once(task))
            self.assertEqual(len(client.sent), 1)
            self.assertEqual(task.result["completed_rounds"], 1)
            self.assertEqual(task.attempts, 0)

            account.flood_until = datetime.now(timezone.utc) - timedelta(seconds=1)
            account.status = AccountStatus.healthy
            self.assertTrue(await harness.run_once(task))
            self.assertEqual(len(client.sent), 3)
            self.assertEqual(task.result["sent"], 3)

    async def test_resolve_entity_and_task_runner_propagate_flood_wait(self) -> None:
        class _FloodEntityClient:
            async def get_entity(self, _raw: Any) -> Any:
                raise FloodWaitError(request=None, capture=19)

            async def get_dialogs(self, **_kwargs: Any) -> list[Any]:
                return []

        client = _FloodEntityClient()
        with self.assertRaises(FloodWaitError):
            await entities_mod.resolve_entity(client, "-100123456")
        with self.assertRaises(FloodWaitError):
            await entities_mod.resolve_chat_entity(client, "-100123456", username_hint="grp")

        runner = TaskRunner(_FakeWorker(client))  # type: ignore[arg-type]
        dialog = Dialog(account_id=uuid.uuid4(), tg_chat_id=123456, username="grp")
        with self.assertRaises(TaskFailure) as ctx:
            await runner._resolve_entity(client, dialog)
        self.assertTrue(ctx.exception.retryable)
        self.assertEqual(ctx.exception.requeue_after, 20)

    async def test_worker_serializes_same_account_and_allows_cross_account_concurrency(self) -> None:
        acc1 = _make_account()
        acc2 = _make_account()
        client1 = _ScriptedClient()
        client1.fail_on_send["@a1"] = FloodWaitError(request=None, capture=30)
        client2 = _ScriptedClient()
        harness = _Harness(client1)
        harness.add(TgAccount, acc1)
        harness.add(TgAccount, acc2)
        harness.worker._clients[acc2.id] = client2

        material = harness.add(
            Material,
            types.SimpleNamespace(
                id=uuid.uuid4(),
                name="并发测试",
                kind=MaterialKind.text,
                text="并发测试正文",
                file_name=None,
            ),
        )
        t1 = harness.add(
            Task,
            _make_task(TaskType.material_send, acc1.id, {"material_id": str(material.id), "targets": ["@a1"]}),
        )
        t2 = harness.add(
            Task,
            _make_task(TaskType.material_send, acc1.id, {"material_id": str(material.id), "targets": ["@a2"]}),
        )
        t3 = harness.add(
            Task,
            _make_task(TaskType.material_send, acc2.id, {"material_id": str(material.id), "targets": ["@b1"]}),
        )
        for t in (t1, t2, t3):
            t.status = TaskStatus.running
            t.worker_id = harness.worker.worker_id
            t.attempts = 1

        real_worker = worker_mod.Worker()
        real_worker.worker_id = "w-conc"
        real_worker.held = {acc1.id, acc2.id}
        real_worker.runner = harness.runner

        active_by_account: dict[uuid.UUID, int] = {acc1.id: 0, acc2.id: 0}
        max_concurrent_acc1 = 0
        acc2_started_while_acc1_running = False
        orig_run = harness.runner.run

        async def traced_run(claim: ClaimedTask) -> bool:
            nonlocal max_concurrent_acc1, acc2_started_while_acc1_running
            assert claim.account_id is not None
            active_by_account[claim.account_id] += 1
            if claim.account_id == acc1.id:
                max_concurrent_acc1 = max(max_concurrent_acc1, active_by_account[acc1.id])
                await asyncio.sleep(0.03)
            elif active_by_account[acc1.id] > 0:
                acc2_started_while_acc1_running = True
            try:
                return await orig_run(claim)
            finally:
                active_by_account[claim.account_id] -= 1

        async def fake_claim_tasks(*_args: Any, **_kwargs: Any) -> list[Any]:
            return [t1, t2, t3]

        with (
            self._bind_session(harness),
            patch.object(worker_mod, "claim_tasks", fake_claim_tasks),
            patch.object(harness.runner, "run", traced_run),
        ):
            await real_worker._execute_tasks()

        # 同号任务串行执行：t2 直接退回队列，不占用锁、也不请求 Telegram
        self.assertEqual(max_concurrent_acc1, 1)
        self.assertTrue(acc2_started_while_acc1_running)
        self.assertEqual(client1.sent, [])
        self.assertEqual(client1.resolve_calls, ["@a1"])
        self.assertIn("等待上一轮", t2.error)
        self.assertEqual([t for t, _ in client2.sent], ["@b1"])


if __name__ == "__main__":
    unittest.main()
