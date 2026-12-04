"""素材群发回传飞书时，群档案语言码的取值回归测试。

飞书「国家/地区」列现在回语言码（en / vi / th）。取值链路是：先在群档案里查
（`_group_language`，零 RPC），查不到才拉一次简介补判并落档案
（`_ensure_group_language`，每个目标最多一次 GetFullChannel）。

两处都必须用 `utils.get_peer_id(entity, add_mark=False)`：带 -100… 标记的 id
和 `group_profiles.tg_chat_id`（未标记正数）永远对不上。

运行：
    cd backend && .venv/bin/python -m unittest tests/test_group_language.py
"""

from __future__ import annotations

import types
import unittest
import uuid
from datetime import datetime, timezone
from typing import Any
from unittest import mock

from sqlalchemy.dialects import postgresql
from telethon.tl import types as tl_types

from app.worker import campaign_tasks

NEW_GROUP_ID = 1874005803
VI_GROUP_ID = 1234567890


class _LanguageSession:
    """按 (tg_chat_id, account_id) 返回语言码的假会话，模拟 group_profiles 表。"""

    def __init__(self, profiles: list[tuple[int, uuid.UUID | None, str]]) -> None:
        self.profiles = profiles
        self.queried: list[dict[str, Any]] = []

    async def scalar(self, stmt: Any) -> str | None:
        params = stmt.compile(dialect=postgresql.dialect()).params
        self.queried.append(dict(params))
        chat_id = next(value for key, value in params.items() if key.startswith("tg_chat_id"))
        account_id = next(
            (value for key, value in params.items() if key.startswith("account_id")), None
        )
        # 退路查询带 language IS NOT NULL / != 'unknown' 两个条件，假会话按条件筛行
        skip_unknown = any(key.startswith("language") for key in params)
        for row_chat_id, row_account_id, language in self.profiles:
            if row_chat_id != chat_id:
                continue
            if account_id is not None and row_account_id != account_id:
                continue
            if skip_unknown and language == "unknown":
                continue
            return language
        return None


def _channel(chat_id: int, title: str = "测试群", about: str = "") -> tl_types.Channel:
    # Channel 本身没有 about（简介在 ChannelFull 上），这里补一个属性模拟已补全的实体
    entity = tl_types.Channel(
        id=chat_id,
        title=title,
        photo=tl_types.ChatPhotoEmpty(),
        date=datetime.now(timezone.utc),
        access_hash=1,
        megagroup=True,
    )
    entity.about = about
    return entity


def _chat(chat_id: int, title: str = "测试群") -> tl_types.Chat:
    return tl_types.Chat(
        id=chat_id,
        title=title,
        photo=tl_types.ChatPhotoEmpty(),
        participants_count=10,
        date=datetime.now(timezone.utc),
        version=1,
    )


class _Client:
    """假 Telethon client：GetFullChannel 返回固定简介，并记录调用次数。"""

    def __init__(self, about: str = "", error: Exception | None = None) -> None:
        self.about = about
        self.error = error
        self.calls = 0

    async def __call__(self, request: Any) -> Any:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return types.SimpleNamespace(
            full_chat=types.SimpleNamespace(about=self.about),
        )


class GroupLanguageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.mixin = campaign_tasks.CampaignTasksMixin()
        self.mixin.log = types.SimpleNamespace(debug=lambda *a, **k: None)
        self.account = types.SimpleNamespace(id=uuid.uuid4())
        self.upserts: list[dict[str, Any]] = []

        async def _fake_upsert(session: Any, **kwargs: Any) -> None:
            self.upserts.append(kwargs)

        patcher = mock.patch.object(campaign_tasks, "upsert_profile", _fake_upsert)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_profile_language_is_returned_without_rpc(self) -> None:
        session = _LanguageSession([(NEW_GROUP_ID, self.account.id, "th")])
        language = await self.mixin._group_language(session, self.account, _channel(NEW_GROUP_ID))
        self.assertEqual(language, "th")
        self.assertEqual(session.queried[0]["tg_chat_id_1"], NEW_GROUP_ID)

    async def test_other_account_language_is_used_as_fallback(self) -> None:
        session = _LanguageSession([(VI_GROUP_ID, uuid.uuid4(), "vi")])
        language = await self.mixin._group_language(session, self.account, _chat(VI_GROUP_ID))
        self.assertEqual(language, "vi")

    async def test_unknown_label_is_skipped(self) -> None:
        # 本账号存的是 unknown 时跳过，继续找同群别的号判出来的语言
        session = _LanguageSession(
            [(NEW_GROUP_ID, self.account.id, "unknown"), (NEW_GROUP_ID, uuid.uuid4(), "en")]
        )
        language = await self.mixin._group_language(session, self.account, _channel(NEW_GROUP_ID))
        self.assertEqual(language, "en")

    async def test_unprofiled_group_returns_empty(self) -> None:
        session = _LanguageSession([])
        language = await self.mixin._group_language(session, self.account, _channel(NEW_GROUP_ID))
        self.assertEqual(language, "")

    async def test_entity_without_id_returns_empty(self) -> None:
        session = _LanguageSession([])
        language = await self.mixin._group_language(session, self.account, object())
        self.assertEqual(language, "")
        self.assertEqual(session.queried, [])

    async def test_entity_about_is_used_and_profile_written(self) -> None:
        session = _LanguageSession([])
        client = _Client()
        entity = _channel(NEW_GROUP_ID, title="Forex Trading", about="Kumpulan trader Malaysia")
        language = await self.mixin._ensure_group_language(
            session, self.account, client, entity
        )
        self.assertEqual(language, "ms")
        self.assertEqual(client.calls, 0)  # 实体自带简介，不该再打一次请求
        self.assertEqual(self.upserts[0]["language"], "ms")
        self.assertEqual(self.upserts[0]["tg_chat_id"], NEW_GROUP_ID)
        self.assertEqual(self.upserts[0]["source"], "material_send")
        self.assertFalse(self.upserts[0]["touch_collected_at"])

    async def test_missing_about_triggers_full_channel_fetch(self) -> None:
        session = _LanguageSession([])
        client = _Client(about="Nhóm thảo luận forex Việt Nam")
        entity = _channel(NEW_GROUP_ID, title="Forex VN")
        language = await self.mixin._ensure_group_language(
            session, self.account, client, entity
        )
        self.assertEqual(language, "vi")
        self.assertEqual(client.calls, 1)

    async def test_rpc_failure_falls_back_to_title(self) -> None:
        session = _LanguageSession([])
        client = _Client(error=RuntimeError("boom"))
        entity = _channel(NEW_GROUP_ID, title="กลุ่มเทรดทอง")
        language = await self.mixin._ensure_group_language(
            session, self.account, client, entity
        )
        self.assertEqual(language, "th")
        self.assertEqual(client.calls, 1)

    async def test_unjudgeable_group_stays_empty(self) -> None:
        session = _LanguageSession([])
        client = _Client()
        entity = _channel(NEW_GROUP_ID, title="12345")
        language = await self.mixin._ensure_group_language(
            session, self.account, client, entity
        )
        self.assertEqual(language, "")
        self.assertEqual(self.upserts, [])

    async def test_plain_chat_uses_title_only(self) -> None:
        session = _LanguageSession([])
        client = _Client()
        entity = _chat(VI_GROUP_ID, title="Nhóm Forex Việt Nam")
        language = await self.mixin._ensure_group_language(
            session, self.account, client, entity
        )
        self.assertEqual(language, "vi")
        self.assertEqual(client.calls, 0)
        self.assertEqual(self.upserts[0]["tg_chat_id"], VI_GROUP_ID)


if __name__ == "__main__":
    unittest.main()
