"""素材群发回传飞书时，群档案国家码的取值回归测试。

飞书「国家/地区」列一直空着，根因是 `_group_country` 用 `utils.get_peer_id(entity)`
取到的是 -100… 标记 id，而 `group_profiles.tg_chat_id` 存的是未标记的正数 id，
查询永远对不上。这里用真实 Telethon 实体复现，防止再改回标记 id。

运行：
    cd backend && .venv/bin/python -m unittest tests/test_group_country.py
"""

from __future__ import annotations

import types
import unittest
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.dialects import postgresql
from telethon.tl import types as tl_types

from app.worker.campaign_tasks import CampaignTasksMixin


class _CountrySession:
    """按 (tg_chat_id, account_id) 返回国家码的假会话，模拟 group_profiles 表。"""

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
        for row_chat_id, row_account_id, country in self.profiles:
            if row_chat_id != chat_id:
                continue
            if account_id is not None and row_account_id != account_id:
                continue
            return country
        return None


def _channel(chat_id: int) -> tl_types.Channel:
    return tl_types.Channel(
        id=chat_id,
        title="测试群",
        photo=tl_types.ChatPhotoEmpty(),
        date=datetime.now(timezone.utc),
        access_hash=1,
    )


def _chat(chat_id: int) -> tl_types.Chat:
    return tl_types.Chat(
        id=chat_id,
        title="测试群",
        photo=tl_types.ChatPhotoEmpty(),
        participants_count=10,
        date=datetime.now(timezone.utc),
        version=1,
    )


class GroupCountryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.mixin = CampaignTasksMixin()
        self.mixin.log = types.SimpleNamespace(debug=lambda *a, **k: None)
        self.account = types.SimpleNamespace(id=uuid.uuid4())

    async def test_channel_entity_matches_positive_profile_id(self) -> None:
        session = _CountrySession([(1874005803, self.account.id, "TH")])
        country = await self.mixin._group_country(session, self.account, _channel(1874005803))
        self.assertEqual(country, "TH")
        self.assertEqual(session.queried[0]["tg_chat_id_1"], 1874005803)

    async def test_chat_entity_matches_positive_profile_id(self) -> None:
        session = _CountrySession([(1234567890, self.account.id, "VN")])
        country = await self.mixin._group_country(session, self.account, _chat(1234567890))
        self.assertEqual(country, "VN")

    async def test_other_account_profile_is_used_as_fallback(self) -> None:
        session = _CountrySession([(1874005803, uuid.uuid4(), "MY")])
        country = await self.mixin._group_country(session, self.account, _channel(1874005803))
        self.assertEqual(country, "MY")

    async def test_unprofiled_group_returns_empty(self) -> None:
        session = _CountrySession([])
        country = await self.mixin._group_country(session, self.account, _channel(1874005803))
        self.assertEqual(country, "")

    async def test_entity_without_id_returns_empty(self) -> None:
        session = _CountrySession([])
        country = await self.mixin._group_country(session, self.account, object())
        self.assertEqual(country, "")
        self.assertEqual(session.queried, [])


if __name__ == "__main__":
    unittest.main()
