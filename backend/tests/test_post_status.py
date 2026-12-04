"""群发结果回写群档案「发言状态」的回归测试。

验证发送链路把「这个号在这个群能不能说话」落到 group_profiles.send_permission
和 dialogs.can_send：
1. 发送成功 → 档案 open、会话 can_send=True；
2. 被禁言 / 被移出 / 群变私有 → 档案 restricted、会话 can_send=False；
3. 限流（FloodWait）和账号级错误不改群档案；
4. 私聊目标（User）不写群档案；
5. 回写本身失败不影响发送结果。

运行：
    cd backend && .venv/bin/python -m unittest tests/test_post_status.py
"""

from __future__ import annotations

import types
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from telethon.errors import ChatWriteForbiddenError, FloodWaitError
from telethon.tl import types as tl_types

from app.models import TaskType
from app.worker import campaign_tasks as campaign_mod

from tests.test_flood_wait_behavior import _Harness, _ScriptedClient, _make_account, _make_task


def _channel(chat_id: int = 424242, title: str = "可发言群") -> tl_types.Channel:
    return tl_types.Channel(
        id=chat_id,
        title=title,
        photo=tl_types.ChatPhotoEmpty(),
        date=datetime.now(timezone.utc),
        access_hash=1,
        username=f"g{chat_id}",
        megagroup=True,
    )


class _RecordingSession:
    """记录执行过的 SQL，按编译后的文本断言；fail=True 时模拟数据库不可用。"""

    def __init__(self, fail: bool = False) -> None:
        self.sql: list[str] = []
        self.fail = fail

    async def execute(self, stmt: object) -> types.SimpleNamespace:
        if self.fail:
            raise RuntimeError("db down")
        self.sql.append(str(stmt.compile(compile_kwargs={"literal_binds": True})))  # type: ignore[attr-defined]
        return types.SimpleNamespace(rowcount=1)


class RememberPostStatusTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.harness = _Harness(_ScriptedClient())
        self.account = _make_account()

    async def test_success_marks_profile_open_and_dialog_sendable(self) -> None:
        session = _RecordingSession()
        await self.harness.runner._remember_post_status(session, self.account, _channel(), ok=True)
        joined = "\n".join(session.sql)
        self.assertIn("INSERT INTO group_profiles", joined)
        self.assertIn("'open'", joined)
        self.assertIn("UPDATE dialogs", joined)
        self.assertIn("can_send=true", joined)
        # 会话表里正数、-id、-100… 三种历史写法都要命中
        self.assertIn("424242", joined)
        self.assertIn("-424242", joined)
        self.assertIn("-1000000424242", joined)
        self.assertIn("tg_chat_id IN", joined)
        # 只翻当前不可发言的行，避免每次发送都写一条无变化的 UPDATE
        self.assertIn("can_send IS false", joined)

    async def test_forbidden_marks_profile_restricted(self) -> None:
        session = _RecordingSession()
        exc = ChatWriteForbiddenError(request=None)
        await self.harness.runner._remember_post_status(session, self.account, _channel(), ok=False, exc=exc)
        joined = "\n".join(session.sql)
        self.assertIn("'restricted'", joined)
        self.assertIn("can_send=false", joined)
        self.assertIn("can_send IS true", joined)

    async def test_rate_limit_leaves_profile_alone(self) -> None:
        session = _RecordingSession()
        exc = FloodWaitError(request=None, capture=30)
        await self.harness.runner._remember_post_status(session, self.account, _channel(), ok=False, exc=exc)
        self.assertEqual(session.sql, [])

    async def test_private_chat_is_not_a_group_profile(self) -> None:
        session = _RecordingSession()
        user = tl_types.User(id=77, access_hash=1, first_name="x")
        await self.harness.runner._remember_post_status(session, self.account, user, ok=True)
        self.assertEqual(session.sql, [])

    async def test_write_failure_does_not_raise(self) -> None:
        session = _RecordingSession(fail=True)
        await self.harness.runner._remember_post_status(session, self.account, _channel(), ok=True)


class SendOneHookTests(unittest.IsolatedAsyncioTestCase):
    """发送出口本身要接上回写，而不是只有某个 handler 里单独调。"""

    def setUp(self) -> None:
        self.patches = [
            patch.object(campaign_mod, "persist_message", AsyncMock()),
            patch.object(campaign_mod, "publish_message", AsyncMock()),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self.patches):
            p.stop()

    async def test_failed_send_writes_restricted(self) -> None:
        client = _ScriptedClient()
        harness = _Harness(client)
        account = _make_account()
        task = _make_task(TaskType.group_broadcast, account.id, {})
        entity = _channel()
        client.fail_on_send[f"@{entity.username}"] = ChatWriteForbiddenError(request=None)
        session = _RecordingSession()

        with self.assertRaises(ChatWriteForbiddenError):
            await harness.runner._campaign_send_one(session, task, account, client, entity, "hi")

        joined = "\n".join(session.sql)
        self.assertIn("'restricted'", joined)
        self.assertIn("can_send=false", joined)

    async def test_successful_send_writes_open(self) -> None:
        client = _ScriptedClient()
        harness = _Harness(client)
        account = _make_account()
        task = _make_task(TaskType.group_broadcast, account.id, {})
        entity = _channel()
        session = _RecordingSession()

        await harness.runner._campaign_send_one(session, task, account, client, entity, "hi")

        joined = "\n".join(session.sql)
        self.assertIn("'open'", joined)
        self.assertIn("can_send=true", joined)
        self.assertEqual(client.sent, [(f"@{entity.username}", "hi")])
