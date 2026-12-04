"""群发结果回写群档案「发言状态」的回归测试。

验证发送链路把「这个号在这个群能不能说话」落到 group_profiles.send_permission
和 dialogs.can_send：
1. 发送成功 → 档案 open、会话 can_send=True；
2. 被禁言 / 被移出 / 群变私有 / 需要管理员 / 付费群 / 话题关闭 → restricted；
3. 入群申请等审批 → pending；限流和账号级错误不改群档案；
4. 私聊目标（User）不写群档案；
5. 解析/加群阶段失败、拿不到实体时也能按 @username 或 id 更新已有档案；
6. 回写本身失败不影响发送结果。

运行：
    cd backend && .venv/bin/python -m unittest tests/test_post_status.py
"""

from __future__ import annotations

import types
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from telethon import functions
from telethon.errors import (
    ChatAdminRequiredError,
    ChatGuestSendForbiddenError,
    ChatWriteForbiddenError,
    FloodWaitError,
    InviteRequestSentError,
    UserBannedInChannelError,
)
from telethon.tl import types as tl_types

from app.models import TaskType
from app.worker import campaign_tasks as campaign_mod
from app.worker.handlers import message_data_from_telethon
from app.worker.telethon_account import TaskFailure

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


class _Result:
    def __init__(self, rowcount: int = 1, row: object = None) -> None:
        self.rowcount = rowcount
        self._row = row

    def first(self) -> object:
        return self._row


class _RecordingSession:
    """记录执行过的 SQL，按编译后的文本断言；fail=True 时模拟数据库不可用。"""

    def __init__(self, fail: bool = False, row: object = None, rowcount: int = 1) -> None:
        self.sql: list[str] = []
        self.fail = fail
        self.row = row
        self.rowcount = rowcount

    async def execute(self, stmt: object) -> _Result:
        if self.fail:
            raise RuntimeError("db down")
        self.sql.append(str(stmt.compile(compile_kwargs={"literal_binds": True})))  # type: ignore[attr-defined]
        return _Result(rowcount=self.rowcount, row=self.row)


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
        self.assertIn("UPDATE group_profiles", joined)
        self.assertIn("group_profiles.tg_chat_id = 424242", joined)
        self.assertIn("group_profiles.account_id !=", joined)
        self.assertIn("can_send=false", joined)
        self.assertIn("can_send IS true", joined)

    async def test_pending_entity_does_not_downgrade_restricted(self) -> None:
        session = _RecordingSession()
        exc = InviteRequestSentError(request=None)
        await self.harness.runner._remember_post_status(session, self.account, _channel(), ok=False, exc=exc)
        joined = "\n".join(session.sql)
        self.assertIn("'pending'", joined)
        self.assertGreaterEqual(joined.count("send_permission IS DISTINCT FROM 'restricted'"), 2)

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


class StatusClassificationTests(unittest.TestCase):
    """失败原因决定写哪个状态；账号级错误和限流不能连累群档案。"""

    def setUp(self) -> None:
        self.runner = _Harness(_ScriptedClient()).runner

    def test_group_level_errors_are_restricted(self) -> None:
        cases = [
            ChatAdminRequiredError(request=None),
            ChatGuestSendForbiddenError(request=None),
            RuntimeError("ForbiddenError: ALLOW_PAYMENT_REQUIRED_2"),
            RuntimeError("RPCError 400: TOPIC_CLOSED"),
            TaskFailure("入群验证未通过，已跳过发送"),
        ]
        for exc in cases:
            with self.subTest(exc=type(exc).__name__):
                self.assertEqual(self.runner._post_status_for_error(exc), "restricted")

    def test_invite_pending_is_pending_not_restricted(self) -> None:
        self.assertEqual(
            self.runner._post_status_for_error(InviteRequestSentError(request=None)), "pending"
        )

    def test_account_level_errors_are_ignored(self) -> None:
        self.assertIsNone(self.runner._post_status_for_error(UserBannedInChannelError(request=None)))
        self.assertIsNone(self.runner._post_status_for_error(FloodWaitError(request=None, capture=30)))
        self.assertIsNone(self.runner._post_status_for_error(None))


class RememberTargetStatusTests(unittest.IsolatedAsyncioTestCase):
    """解析/加群阶段失败拿不到实体时，也要按目标标识更新已有档案。"""

    def setUp(self) -> None:
        self.harness = _Harness(_ScriptedClient())
        self.account = _make_account()

    async def test_username_target_updates_existing_profile_and_dialog(self) -> None:
        session = _RecordingSession()
        await self.harness.runner._remember_target_status(
            session, self.account, "@CosmosAirdrops", None, InviteRequestSentError(request=None)
        )
        joined = "\n".join(session.sql)
        self.assertIn("UPDATE group_profiles", joined)
        self.assertIn("'pending'", joined)
        self.assertIn("lower(group_profiles.username) = 'cosmosairdrops'", joined)
        # 群级状态同步同群所有账号的档案行，不能被 account_id 限制只改发消息号
        update_gp = next(sql for sql in session.sql if sql.startswith("UPDATE group_profiles"))
        self.assertNotIn("group_profiles.account_id", update_gp)
        self.assertIn("UPDATE dialogs", joined)
        self.assertIn("lower(dialogs.username) = 'cosmosairdrops'", joined)
        self.assertIn("can_send=false", joined)

    async def test_numeric_target_updates_by_positive_id(self) -> None:
        session = _RecordingSession()
        await self.harness.runner._remember_target_status(
            session,
            self.account,
            "-1001234567890",
            None,
            ChatAdminRequiredError(request=None),
        )
        joined = "\n".join(session.sql)
        self.assertIn("'restricted'", joined)
        self.assertIn("group_profiles.tg_chat_id = 1234567890", joined)

    async def test_unrecognized_target_is_ignored(self) -> None:
        session = _RecordingSession()
        await self.harness.runner._remember_target_status(
            session, self.account, "not-a-target", None, ChatWriteForbiddenError(request=None)
        )
        self.assertEqual(session.sql, [])

    async def test_entity_path_delegates_to_profile_writer(self) -> None:
        session = _RecordingSession()
        await self.harness.runner._remember_target_status(
            session, self.account, "@g424242", _channel(), ChatWriteForbiddenError(request=None)
        )
        joined = "\n".join(session.sql)
        self.assertIn("INSERT INTO group_profiles", joined)
        self.assertIn("'restricted'", joined)

    async def test_pending_does_not_downgrade_restricted(self) -> None:
        session = _RecordingSession()
        await self.harness.runner._remember_target_status(
            session, self.account, "@x_group", None, InviteRequestSentError(request=None)
        )
        joined = "\n".join(session.sql)
        self.assertIn("group_profiles.send_permission IS DISTINCT FROM 'restricted'", joined)

    async def test_missing_profile_is_created_from_dialog(self) -> None:
        """档案没有行时用会话表里的真实 chat_id 补一条，档案页才看得到失败状态。"""
        dialog = types.SimpleNamespace(tg_chat_id=-1001234567890, title="失败群", kind="group")
        session = _RecordingSession(row=dialog, rowcount=0)
        await self.harness.runner._remember_target_status(
            session, self.account, "@FailedGroup", None, ChatAdminRequiredError(request=None)
        )
        joined = "\n".join(session.sql)
        self.assertIn("INSERT INTO group_profiles", joined)
        self.assertIn("'restricted'", joined)
        self.assertIn("1234567890", joined)
        self.assertIn("'FailedGroup'", joined)

    async def test_private_dialog_is_not_created_as_group(self) -> None:
        dialog = types.SimpleNamespace(tg_chat_id=555, title="私聊", kind="private")
        session = _RecordingSession(row=dialog, rowcount=0)
        await self.harness.runner._remember_target_status(
            session, self.account, "@someone", None, ChatWriteForbiddenError(request=None)
        )
        self.assertNotIn("INSERT INTO group_profiles", "\n".join(session.sql))


class JoinApprovalChatTests(unittest.IsolatedAsyncioTestCase):
    """加群被判「需审批」时，把已解析的群实体带在异常上，档案才写得了 pending。"""

    def setUp(self) -> None:
        self.harness = _Harness(_ScriptedClient())

    async def test_username_join_request_carries_resolved_chat(self) -> None:
        chat = _channel()

        async def call(request):
            if isinstance(request, functions.contacts.ResolveUsernameRequest):
                return types.SimpleNamespace(chats=[chat], users=[])
            raise InviteRequestSentError(request=None)

        with self.assertRaises(InviteRequestSentError) as ctx:
            await self.harness.runner._join_target_for_pipeline(call, "@NeedsApproval")
        self.assertIs(getattr(ctx.exception, "chat", None), chat)

    async def test_invite_link_join_request_peeks_chat(self) -> None:
        chat = _channel()

        async def call(request):
            if isinstance(request, functions.messages.CheckChatInviteRequest):
                return types.SimpleNamespace(chat=chat)
            raise InviteRequestSentError(request=None)

        with self.assertRaises(InviteRequestSentError) as ctx:
            await self.harness.runner._join_target_for_pipeline(call, "https://t.me/+AbCdEf123")
        self.assertIs(getattr(ctx.exception, "chat", None), chat)


class MessageSenderFallbackTests(unittest.TestCase):
    """handlers.message_data_from_telethon 的发送者显示名兜底不能抛 NameError。"""

    def test_falls_back_to_message_sender_then_post_author(self) -> None:
        sender = types.SimpleNamespace(first_name="Alice", last_name="Lin", username="alice")
        msg = types.SimpleNamespace(
            id=101, chat_id=-100123, message="hello", out=False, sender_id=9, sender=sender, media=None
        )
        data = message_data_from_telethon(message=msg, chat=_channel(), sender_name="")
        self.assertEqual(data.sender_name, "Alice Lin")

        post = types.SimpleNamespace(
            id=102, chat_id=-100123, message="news", out=False, sender_id=None, sender=None, post_author="Editor", media=None
        )
        data2 = message_data_from_telethon(message=post, chat=_channel(), sender_name="")
        self.assertEqual(data2.sender_name, "Editor")

        empty = types.SimpleNamespace(
            id=103, chat_id=-100123, message="anon", out=False, sender_id=None, sender=None, post_author=None, media=None
        )
        data3 = message_data_from_telethon(message=empty, chat=_channel(), sender_name="")
        self.assertEqual(data3.sender_name, "")
