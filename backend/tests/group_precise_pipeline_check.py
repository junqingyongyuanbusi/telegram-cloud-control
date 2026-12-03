"""免费高召回讨论组检索流水线自检（离线 fake Telethon + mock HTTP）。

运行方式：
    cd backend && PYTHONPATH=. .venv/bin/python tests/group_precise_pipeline_check.py
"""

from __future__ import annotations

import asyncio
import json
import random
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import patch

import httpx
from pydantic import SecretStr
from telethon import functions
from telethon.errors import FloodWaitError
from telethon.tl import types as tl_types

import app.api.routers.group_intel as group_intel_router
import app.services.group_search_pipeline as pipeline_mod
from app.models import AccountStatus, GroupProfile, GroupSearchMatch, TaskStatus, UserRole
from app.schemas.group_intel import PreciseSearchRequest
from app.services.group_discovery import ExtractedLink
from app.services.group_intel import upsert_profile
from app.services.group_search import build_hashtags
from app.services.group_search_pipeline import (
    Candidate,
    SearchConfig,
    harvest_tme_channel_links,
    prescreen_tme_links,
    screen_discussion_group,
)
from app.services.group_sources import SearchSource
from app.worker.group_intel import GroupIntelMixin
from app.worker.telethon_account import TaskFailure


# ---------------------------------------------------------------- 构造假 Telethon 实体


class FakeChannel:
    """模拟 Telethon Channel（超级群 megagroup=True 或广播频道 broadcast=True）。"""

    def __init__(
        self,
        chat_id: int,
        title: str,
        *,
        username: Optional[str] = None,
        megagroup: bool = True,
        broadcast: bool = False,
        participants_count: Optional[int] = 120,
        send_messages_banned: bool = False,
        join_request: bool = False,
    ) -> None:
        self.id = chat_id
        self.title = title
        self.username = username
        self.megagroup = megagroup
        self.broadcast = broadcast
        self.participants_count = participants_count
        self.default_banned_rights = SimpleNamespace(send_messages=send_messages_banned)
        self.join_request = join_request
        self.restricted = False
        self.scam = False


# 让 type(chat).__name__.lower() 包含 "channel"，与 Telethon Channel 一致
FakeChannel.__name__ = "Channel"


def _make_full(
    *,
    about: str = "",
    participants_count: Optional[int] = None,
    linked_chat_id: Optional[int] = None,
    chats: Optional[list[Any]] = None,
    invite_link: Optional[str] = None,
) -> Any:
    exported = SimpleNamespace(link=invite_link) if invite_link else None
    full_chat = SimpleNamespace(
        about=about,
        participants_count=participants_count,
        linked_chat_id=linked_chat_id,
        creator_id=None,
        restricted=False,
        date=None,
        exported_invite=exported,
    )
    return SimpleNamespace(full_chat=full_chat, chats=list(chats or []))


def _make_msg(text: str, *, days_ago: int = 1, chat_id: Optional[int] = None) -> Any:
    dt = datetime.now(tz=timezone.utc) - timedelta(days=days_ago)
    peer = tl_types.PeerChannel(chat_id) if chat_id is not None else None
    return SimpleNamespace(message=text, date=dt, peer_id=peer)


def _make_flood_wait(seconds: int) -> FloodWaitError:
    err = FloodWaitError(request=None, capture=seconds)
    err.seconds = seconds
    return err


# ---------------------------------------------------------------- 假异步 Session 与 Worker


class FakeSession:
    def __init__(
        self,
        *,
        profiles: Optional[list[GroupProfile]] = None,
        dialogs: Optional[list[Any]] = None,
        fail_match_chat_ids: Optional[set[int]] = None,
    ) -> None:
        self.profiles: dict[int, GroupProfile] = {int(p.tg_chat_id): p for p in (profiles or [])}
        self.dialogs = list(dialogs or [])
        self.fail_match_chat_ids = set(fail_match_chat_ids or ())
        self.matches: dict[int, dict[str, Any]] = {}
        self.keywords: list[dict[str, Any]] = []
        self.leads: list[Any] = []
        self.rollbacks = 0

    @asynccontextmanager
    async def begin_nested(self):
        snapshot_profiles = dict(self.profiles)
        snapshot_matches = dict(self.matches)
        try:
            yield
        except BaseException:
            self.profiles = snapshot_profiles
            self.matches = snapshot_matches
            self.rollbacks += 1
            raise

    async def scalars(self, stmt: Any) -> list[Any]:
        sql = str(stmt)
        if "group_profiles" in sql:
            return list(self.profiles.values())
        if "dialogs" in sql:
            return list(self.dialogs)
        return []

    async def scalar(self, stmt: Any) -> Any:
        sql = str(stmt)
        if "group_profiles" in sql:
            params = stmt.compile().params
            for val in params.values():
                if isinstance(val, int) and val in self.profiles:
                    return self.profiles[val]
        return None

    def add(self, obj: Any) -> None:
        if isinstance(obj, GroupProfile):
            if getattr(obj, "id", None) is None:
                obj.id = uuid.uuid4()
            self.profiles[int(obj.tg_chat_id)] = obj
        else:
            self.leads.append(obj)

    async def flush(self) -> None:
        return None

    async def execute(self, stmt: Any) -> None:
        table = getattr(stmt, "table", None)
        tname = getattr(table, "name", "")
        params = stmt.compile().params
        if tname == "group_search_matches":
            cid = int(params["tg_chat_id"])
            if cid in self.fail_match_chat_ids:
                raise RuntimeError(f"simulated db failure for {cid}")
            self.matches[cid] = dict(params)
        elif tname == "group_search_keywords":
            self.keywords.append(dict(params))


class FakeWorker(GroupIntelMixin):
    def __init__(self, client: Any, *, http_client: Optional[httpx.AsyncClient] = None) -> None:
        self._fake_client = client
        self._http_client = http_client
        self.progress: list[dict[str, Any]] = []
        self.status_updates: list[Any] = []

    def _client(self, account_id: Any) -> Any:
        return self._fake_client

    def _campaign_rng(self, task: Any, payload: dict) -> random.Random:
        return random.Random(42)

    async def _resolve_entity(self, client: Any, dialog: Any, session: Any = None) -> Any:
        return getattr(dialog, "_entity", None)

    async def _report_progress(self, session: Any, task: Any, **kwargs: Any) -> None:
        self.progress.append(kwargs)

    async def _apply_status(self, session: Any, account: Any, exc: BaseException, status: Any = None) -> None:
        self.status_updates.append((exc, status))

    def _failure(self, exc: BaseException, prefix: str = "") -> TaskFailure:
        return TaskFailure(f"{prefix}: {exc}", retryable=True)


class FakeTelethonClient:
    """可编程假 Telethon 客户端，记录全部 RPC 调用顺序与参数。"""

    def __init__(
        self,
        *,
        contacts_map: Optional[dict[str, list[Any]]] = None,
        global_msgs: Optional[dict[str, tuple[list[Any], list[Any]]]] = None,
        channel_posts_map: Optional[dict[str, tuple[list[Any], list[Any]]]] = None,
        story_posts_map: Optional[dict[str, list[Any]]] = None,
        recommendations_map: Optional[dict[int, list[Any]]] = None,
        full_map: Optional[dict[int, Any]] = None,
        resolve_map: Optional[dict[str, Any]] = None,
        messages_map: Optional[dict[int, list[Any]]] = None,
        rpc_hook: Optional[Any] = None,
    ) -> None:
        self.contacts_map = contacts_map or {}
        self.global_msgs = global_msgs or {}
        self.channel_posts_map = channel_posts_map or {}
        self.story_posts_map = story_posts_map or {}
        self.recommendations_map = recommendations_map or {}
        self.full_map = full_map or {}
        self.resolve_map = resolve_map or {}
        self.messages_map = messages_map or {}
        self.rpc_hook = rpc_hook

        self.calls: list[tuple[str, Any]] = []
        self.iter_messages_calls: list[tuple[int, int]] = []

    async def __call__(self, req: Any) -> Any:
        req_name = type(req).__name__
        self.calls.append((req_name, req))
        if self.rpc_hook is not None:
            self.rpc_hook(req_name, req)

        if isinstance(req, functions.contacts.SearchRequest):
            chats = self.contacts_map.get(req.q, [])
            return SimpleNamespace(chats=list(chats), users=[])

        if isinstance(req, functions.messages.SearchGlobalRequest):
            chats, msgs = self.global_msgs.get(req.q, ([], []))
            return SimpleNamespace(chats=list(chats), messages=list(msgs))

        if isinstance(req, functions.channels.SearchPostsRequest):
            chats, msgs = self.channel_posts_map.get(str(req.hashtag or ""), ([], []))
            return SimpleNamespace(chats=list(chats), messages=list(msgs))

        stories_cls = getattr(getattr(functions, "stories", None), "SearchPostsRequest", None)
        if stories_cls is not None and isinstance(req, stories_cls):
            chats = self.story_posts_map.get(str(req.hashtag or ""), [])
            return SimpleNamespace(chats=list(chats), posts=[])

        if isinstance(req, functions.channels.GetChannelRecommendationsRequest):
            cid = int(getattr(req.channel, "id", 0) or 0)
            chats = self.recommendations_map.get(cid, [])
            return SimpleNamespace(chats=list(chats))

        if isinstance(req, functions.channels.GetFullChannelRequest):
            cid = int(getattr(req.channel, "id", 0) or 0)
            return self.full_map.get(cid, _make_full())

        if isinstance(req, functions.contacts.ResolveUsernameRequest):
            uname = str(req.username or "").casefold()
            chat = self.resolve_map.get(uname)
            return SimpleNamespace(chats=[chat] if chat is not None else [], users=[])

        raise AssertionError(f"Unexpected TL request: {req_name}")

    async def iter_messages(self, entity: Any, limit: int = 5):
        cid = int(getattr(entity, "id", 0) or 0)
        self.iter_messages_calls.append((cid, limit))
        msgs = self.messages_map.get(cid, [])
        if isinstance(msgs, BaseException):
            raise msgs
        for msg in msgs[:limit]:
            yield msg


def _make_mock_http(routes: dict[str, tuple[int, str]]) -> httpx.AsyncClient:
    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url in routes:
            status, body = routes[url]
            return httpx.Response(status, text=body)
        return httpx.Response(404, text="")

    return httpx.AsyncClient(transport=httpx.MockTransport(_handler))


# ---------------------------------------------------------------- 1. 单元测试


def test_build_hashtags_and_schema() -> None:
    tags = build_hashtags(
        ["#Forex Trading", "黄金 交流群", "เทรดทองคำ ไทย", "a", "forex trading", "XAU/USD!"],
        limit=8,
    )
    assert all(not t.startswith("#") and " " not in t for t in tags), tags
    assert all(2 <= len(t) <= 32 for t in tags), tags
    lowered = {t.casefold() for t in tags}
    assert {"forex", "trading", "forextrading", "黄金", "交流群", "เทรดทองคำ", "ไทย", "xauusd"}.issubset(lowered), tags
    assert len(lowered) == len(tags), f"case-insensitive duplicates found: {tags}"
    assert "a" not in lowered, tags
    assert len(tags) <= 8

    # PreciseSearchRequest 只保留 7 个核心字段，且容忍前端旧字段（extra="ignore"）
    req = PreciseSearchRequest(
        keywords=["forex"],
        country="TH",
        languages=["th", "en"],
        min_members=50,
        active_only=True,
        candidate_links=["https://t.me/forex_th"],
        dispatch="round_robin",
        # 旧版冗余字段必须被静默忽略
        ai_expand=True,
        expand_external_web=True,
        allow_paid_channel_posts=True,
    )
    assert req.keywords == ["forex"]
    assert req.active_only is True
    assert not hasattr(req, "ai_expand")
    assert not hasattr(req, "expand_external_web")
    assert not hasattr(req, "allow_paid_channel_posts")


def test_screen_discussion_group_rules() -> None:
    cfg_active = SearchConfig.from_payload({"keywords": ["forex"], "min_members": 50, "active_only": True})
    cfg_all = SearchConfig.from_payload({"keywords": ["forex"], "min_members": 50, "active_only": False})

    # 1) 广播频道 -> rejected
    ch = FakeChannel(101, "Forex News", username="forex_news", megagroup=False, broadcast=True, participants_count=500)
    res = screen_discussion_group(Candidate(chat_id=101, chat=ch), cfg_active)
    assert res.status == "rejected" and res.is_supergroup is False

    # 2) 无用户名且无邀请链接 -> rejected
    priv = FakeChannel(102, "Private Forex", username=None, megagroup=True, participants_count=200)
    res = screen_discussion_group(Candidate(chat_id=102, chat=priv), cfg_all)
    assert res.status == "rejected" and "无公开用户名" in res.reasons[0]

    # 带邀请链接则可达 -> accepted (active_only=False)
    res = screen_discussion_group(
        Candidate(chat_id=102, chat=priv, invite_link="https://t.me/+abcDEF123"), cfg_all
    )
    assert res.status == "accepted"

    # 3) 禁言/只读群 -> rejected
    ro = FakeChannel(
        103, "Forex Readonly", username="forex_ro", megagroup=True, participants_count=300, send_messages_banned=True
    )
    res = screen_discussion_group(Candidate(chat_id=103, chat=ro), cfg_all)
    assert res.status == "rejected" and res.send_permission == "restricted"

    # 4) 成员数低于门槛 -> rejected
    small = FakeChannel(104, "Forex Small", username="forex_small", megagroup=True, participants_count=20)
    res = screen_discussion_group(Candidate(chat_id=104, chat=small), cfg_all)
    assert res.status == "rejected" and "成员数低于门槛" in res.reasons[0]

    # 5) active_only=True：近90天有消息 -> accepted；近90天无消息 -> rejected；未验活 -> needs_review
    good = FakeChannel(105, "Forex Traders", username="forex_traders", megagroup=True, participants_count=300)
    r_act = screen_discussion_group(
        Candidate(
            chat_id=105,
            chat=good,
            activity={"checked": True, "total_sampled": 5, "recent_7d": 2, "recent_90d": 5},
        ),
        cfg_active,
    )
    assert r_act.status == "accepted" and r_act.relevance_score > 0

    r_dead = screen_discussion_group(
        Candidate(
            chat_id=105,
            chat=good,
            activity={"checked": True, "total_sampled": 5, "recent_7d": 0, "recent_90d": 0},
        ),
        cfg_active,
    )
    assert r_dead.status == "rejected" and "近90天无发言" in r_dead.reasons[0]

    r_unchecked = screen_discussion_group(Candidate(chat_id=105, chat=good), cfg_active)
    assert r_unchecked.status == "needs_review" and "未完成活跃度校验" in r_unchecked.reasons[0]

    # active_only=False -> 不需验活直接 accepted
    r_no_act = screen_discussion_group(Candidate(chat_id=105, chat=good), cfg_all)
    assert r_no_act.status == "accepted"

    # 6) 语言优先规则：英文群名 + 越语简介（full_chat / t.me 预览）→ vi 且推断归属 VN；
    #    越语群名 + 英文简介 → 仍保持 vi；英文群名 + 英文简介 → en。
    en_title_chat = FakeChannel(106, "Forex Gold Hub", username="forex_gold_hub", megagroup=True, participants_count=300)
    r_vi_full = screen_discussion_group(
        Candidate(
            chat_id=106,
            chat=en_title_chat,
            full=_make_full(about="Cộng đồng chia sẻ tín hiệu vàng miễn phí"),
        ),
        cfg_all,
    )
    assert r_vi_full.language == "vi" and r_vi_full.country == "VN", r_vi_full

    r_vi_tme = screen_discussion_group(
        Candidate(
            chat_id=106,
            chat=en_title_chat,
            tme={"about": "Cong dong giao dich Forex Viet Nam"},
        ),
        cfg_all,
    )
    assert r_vi_tme.language == "vi" and r_vi_tme.country == "VN", r_vi_tme

    vi_title_chat = FakeChannel(107, "Cộng đồng Forex Việt Nam", username="vn_fx_chat", megagroup=True, participants_count=300)
    r_vi_title = screen_discussion_group(
        Candidate(
            chat_id=107,
            chat=vi_title_chat,
            full=_make_full(about="Daily trading signals and market discussion for global traders"),
        ),
        cfg_all,
    )
    assert r_vi_title.language == "vi", r_vi_title

    r_en_both = screen_discussion_group(
        Candidate(
            chat_id=106,
            chat=en_title_chat,
            full=_make_full(about="Daily market talk and forex signals"),
        ),
        cfg_all,
    )
    assert r_en_both.language == "en", r_en_both


async def test_upsert_profile_language_priority() -> None:
    session = FakeSession()
    account_id = uuid.uuid4()

    # 仅英文群名先入库 → en；后续补齐越语简介时应细化为 vi。
    prof = await upsert_profile(
        session,
        account_id=account_id,
        tg_chat_id=6001,
        title="Forex Gold Club",
        username="forex_gold_club",
    )
    assert prof.language == "en", prof.language

    prof = await upsert_profile(
        session,
        account_id=account_id,
        tg_chat_id=6001,
        about="Cộng đồng chia sẻ tín hiệu vàng miễn phí",
    )
    assert prof.language == "vi", prof.language
    assert prof.country == "VN", prof.country

    # 已经是具体非英文语种（vi），后续即使收到英文简介也不覆盖。
    prof = await upsert_profile(
        session,
        account_id=account_id,
        tg_chat_id=6001,
        about="Daily forex signals and global market talk",
    )
    assert prof.language == "vi", prof.language


# ---------------------------------------------------------------- 2. 免费通道 + 频道滚雪球顺序 + HTTP 预筛


async def test_free_channels_stories_snowball_order_and_tme_http() -> None:
    # 初始频道种子（来自 contacts.Search）
    seed_ch = FakeChannel(
        1001, "Forex Signals Hub", username="forex_hub_ch", megagroup=False, broadcast=True, participants_count=5000
    )
    # 通过 GetChannelRecommendations 发现的新频道（必须在 Step C 拆出它的 linked_chat！）
    rec_ch = FakeChannel(
        1002, "Gold Signals Daily", username="gold_daily_ch", megagroup=False, broadcast=True, participants_count=8000
    )
    # rec_ch 绑定的公开讨论超级群（关键顺序断言对象）
    rec_linked_group = FakeChannel(
        2002, "Gold Signals Discussion", username="gold_daily_chat", megagroup=True, participants_count=900
    )
    # 通过免费 channels.SearchPosts(hashtag=...) 发现的超级群 + 频道种子
    post_group = FakeChannel(
        2003, "Forex Hashtag Chat", username="forex_tag_chat", megagroup=True, participants_count=400
    )
    post_ch = FakeChannel(
        1003, "Forex Tag Channel", username="forex_tag_ch", megagroup=False, broadcast=True, participants_count=2000
    )
    # 通过免费 stories.SearchPosts(hashtag=...) 发现的频道种子及其讨论组
    story_ch = FakeChannel(
        1004, "Forex Story Channel", username="forex_story_ch", megagroup=False, broadcast=True, participants_count=1500
    )
    story_linked_group = FakeChannel(
        2004, "Forex Story Discussion", username="forex_story_chat", megagroup=True, participants_count=350
    )
    # 通过 t.me/s/ 外链 + t.me 预筛后 ResolveUsername 得到的真实群
    resolved_group = FakeChannel(
        2005, "Forex Live Group", username="forex_live_grp", megagroup=True, participants_count=600
    )
    # HTTP 500 fail-open 后 ResolveUsername 得到的群
    failopen_group = FakeChannel(
        2006, "Forex FailOpen Group", username="forex_failopen_grp", megagroup=True, participants_count=220
    )

    http_routes = {
        # Step B: t.me/s/forex_hub_ch 返回 4 个外链：真实群、纯频道、死链、fail-open 群
        "https://t.me/s/forex_hub_ch": (
            200,
            """
            <div class="tgme_widget_message_text">
              Join our chat https://t.me/forex_live_grp
              Also channel https://t.me/pure_broadcast_only
              Dead link https://t.me/dead_link_xyz
              Backup https://t.me/forex_failopen_grp
            </div>
            """,
        ),
        "https://t.me/s/gold_daily_ch": (200, "<div></div>"),
        "https://t.me/s/forex_tag_ch": (200, "<div></div>"),
        "https://t.me/s/forex_story_ch": (200, "<div></div>"),
        # Step D: t.me/<username> 预筛页面
        "https://t.me/forex_live_grp": (
            200,
            """
            <div class="tgme_page_title"><span>Forex Live Group</span></div>
            <div class="tgme_page_extra">600 members, 32 online</div>
            <div class="tgme_page_description">Active forex discussion</div>
            """,
        ),
        "https://t.me/pure_broadcast_only": (
            200,
            """
            <div class="tgme_page_title"><span>Pure Broadcast</span></div>
            <div class="tgme_page_extra">12 000 subscribers</div>
            """,
        ),
        "https://t.me/dead_link_xyz": (
            200,
            "<html><body><div class='tgme_page_description'>If you have Telegram, you can contact @dead_link_xyz</div></body></html>",
        ),
        "https://t.me/forex_failopen_grp": (500, "Internal Server Error"),
        # post 消息里抽出的额外外链（同样指向真实群）
        "https://t.me/forex_post_link_grp": (
            200,
            """
            <div class="tgme_page_title"><span>Post Linked Group</span></div>
            <div class="tgme_page_extra">250 members</div>
            """,
        ),
    }

    post_link_group = FakeChannel(
        2007, "Post Linked Group", username="forex_post_link_grp", megagroup=True, participants_count=250
    )

    client = FakeTelethonClient(
        contacts_map={"forex": [seed_ch]},
        channel_posts_map={
            "forex": (
                [post_group, post_ch],
                [_make_msg("Check out https://t.me/forex_post_link_grp for discussion")],
            )
        },
        story_posts_map={"forex": [story_ch]},
        recommendations_map={1001: [rec_ch]},
        full_map={
            1002: _make_full(linked_chat_id=2002, chats=[rec_linked_group]),
            1004: _make_full(linked_chat_id=2004, chats=[story_linked_group]),
            2002: _make_full(about="Gold forex chat", participants_count=900),
            2003: _make_full(about="Forex hashtag chat", participants_count=400),
            2004: _make_full(about="Forex story chat", participants_count=350),
            2005: _make_full(about="Forex live chat", participants_count=600),
            2006: _make_full(about="Forex failopen chat", participants_count=220),
            2007: _make_full(about="Post linked chat", participants_count=250),
        },
        resolve_map={
            "forex_live_grp": resolved_group,
            "forex_failopen_grp": failopen_group,
            "forex_post_link_grp": post_link_group,
        },
        messages_map={
            2002: [_make_msg("hi", days_ago=1)],
            2003: [_make_msg("hello", days_ago=2)],
            2004: [_make_msg("story chat", days_ago=3)],
            2005: [_make_msg("live chat", days_ago=1)],
            2006: [_make_msg("failopen active", days_ago=4)],
            2007: [_make_msg("from post link", days_ago=2)],
        },
    )

    async with _make_mock_http(http_routes) as http_client:
        worker = FakeWorker(client, http_client=http_client)
        session = FakeSession()
        account = SimpleNamespace(id=uuid.uuid4())
        task = SimpleNamespace(
            id=uuid.uuid4(),
            payload={"keywords": ["forex"], "min_members": 100, "active_only": True},
        )
        res = await worker._search_groups(session, task, account)

    # 断言 1：channels.SearchPostsRequest 严格使用免费 hashtag，绝不传 query 或 allow_paid_stars
    post_reqs = [req for name, req in client.calls if name == "SearchPostsRequest" and isinstance(req, functions.channels.SearchPostsRequest)]
    assert len(post_reqs) >= 1, "expected channels.SearchPostsRequest calls"
    for req in post_reqs:
        assert req.hashtag == "forex"
        assert req.query is None, f"paid query must be None, got {req.query!r}"
        assert req.allow_paid_stars is None, f"allow_paid_stars must be None, got {req.allow_paid_stars!r}"

    # 断言 2：stories.SearchPostsRequest 被调用并发现 story_ch -> 拆出 story_linked_group
    stories_cls = getattr(getattr(functions, "stories", None), "SearchPostsRequest", None)
    if stories_cls is not None:
        story_reqs = [req for _, req in client.calls if isinstance(req, stories_cls)]
        assert len(story_reqs) >= 1 and story_reqs[0].hashtag == "forex"
        assert 2004 in session.matches and session.matches[2004]["status"] == "accepted"

    # 断言 3：关键顺序——GetChannelRecommendations(1001) 必须在 GetFullChannel(1002) 之前，
    # 且同一次运行内直接拆出并 accepted rec_linked_group (2002)！
    rec_idx = next(
        i
        for i, (name, req) in enumerate(client.calls)
        if name == "GetChannelRecommendationsRequest" and getattr(req.channel, "id", None) == 1001
    )
    full_rec_idx = next(
        i
        for i, (name, req) in enumerate(client.calls)
        if name == "GetFullChannelRequest" and getattr(req.channel, "id", None) == 1002
    )
    assert rec_idx < full_rec_idx, f"Recommendations ({rec_idx}) must run before GetFullChannel ({full_rec_idx})"
    assert 2002 in session.matches and session.matches[2002]["status"] == "accepted"
    assert SearchSource.LINKED_CHAT.value in session.matches[2002]["discovery_sources"]

    # 断言 4：t.me/s/forex_hub_ch 成功零 RPC 抓到外链，因此不应对 seed_ch (1001) 调用 iter_messages
    assert all(cid != 1001 for cid, _ in client.iter_messages_calls), (
        f"seed_ch 1001 had HTTP links and must not fallback to iter_messages: {client.iter_messages_calls}"
    )

    # 断言 5：t.me 预筛过滤掉了死链 (dead_link_xyz) 和纯广播频道 (pure_broadcast_only)，不消耗 ResolveUsername
    resolved_usernames = [
        str(req.username).casefold()
        for name, req in client.calls
        if name == "ResolveUsernameRequest"
    ]
    assert "dead_link_xyz" not in resolved_usernames
    assert "pure_broadcast_only" not in resolved_usernames
    assert "forex_live_grp" in resolved_usernames
    assert "forex_failopen_grp" in resolved_usernames  # HTTP 500 fail-open
    assert "forex_post_link_grp" in resolved_usernames  # 来自 channels.SearchPosts 消息文本
    assert res["metrics"]["tme_skipped"] == 2
    assert {2002, 2003, 2005, 2006, 2007}.issubset(set(session.profiles.keys()))


async def test_tme_helpers_directly() -> None:
    seed = FakeChannel(9001, "Hub", username="hub_ch", megagroup=False, broadcast=True)
    routes = {
        "https://t.me/s/hub_ch": (
            200,
            "<div class='tgme_widget_message_text'>https://t.me/hub_ch https://t.me/grp_ok https://t.me/+InviteHash99</div>",
        ),
        "https://t.me/grp_ok": (
            200,
            "<div class='tgme_page_title'>OK Group</div><div class='tgme_page_extra'>120 members</div>",
        ),
        "https://t.me/chan_skip": (
            200,
            "<div class='tgme_page_title'>Chan</div><div class='tgme_page_extra'>500 subscribers</div>",
        ),
        "https://t.me/dead_skip": (200, "<html></html>"),
    }
    async with _make_mock_http(routes) as http_client:
        by_seed, stats = await harvest_tme_channel_links([seed], http_client=http_client)
        assert 9001 in by_seed
        vals = {lk.value for lk in by_seed[9001]}
        assert "hub_ch" not in vals  # 自引用过滤
        assert "grp_ok" in vals and "InviteHash99" in vals
        assert stats["tme_errors"] == 0

        links = [
            ExtractedLink(kind="username", value="grp_ok", url="https://t.me/grp_ok"),
            ExtractedLink(kind="username", value="chan_skip", url="https://t.me/chan_skip"),
            ExtractedLink(kind="username", value="dead_skip", url="https://t.me/dead_skip"),
            ExtractedLink(kind="invite", value="InviteHash99", url="https://t.me/+InviteHash99"),
        ]
        kept, skipped = await prescreen_tme_links(links, http_client=http_client)
        assert skipped == 2
        assert [lk.value for lk, _ in kept] == ["grp_ok", "InviteHash99"]


# ---------------------------------------------------------------- 3. FloodWait + RPC 预算预留 + Savepoint 隔离


async def test_floodwait_short_continue_and_long_converge() -> None:
    grp = FakeChannel(3001, "Forex Active", username="forex_active", megagroup=True, participants_count=300)

    # A) 短限流 (10s <= 60s)：等待后继续执行并完成验活 -> accepted
    short_triggered = {"done": False}

    def _short_hook(name: str, req: Any) -> None:
        if name == "SearchGlobalRequest" and not short_triggered["done"]:
            short_triggered["done"] = True
            raise _make_flood_wait(10)

    client_short = FakeTelethonClient(
        contacts_map={"forex": [grp]},
        full_map={3001: _make_full(about="forex active", participants_count=300)},
        messages_map={3001: [_make_msg("recent", days_ago=1)]},
        rpc_hook=_short_hook,
    )
    async with _make_mock_http({}) as http_client:
        worker = FakeWorker(client_short, http_client=http_client)
        session = FakeSession()
        res_short = await worker._search_groups(
            session,
            SimpleNamespace(id=uuid.uuid4(), payload={"keywords": ["forex"], "active_only": True}),
            SimpleNamespace(id=uuid.uuid4()),
        )
    assert res_short["source_stats"]["flood_continues"] == 1
    assert res_short["source_stats"]["flood_stopped"] == 0
    assert res_short["accepted"] == 1
    assert session.matches[3001]["status"] == "accepted"

    # B) 长限流 (120s > 60s)：优雅收敛，已有候选落盘（未验活 -> needs_review），写 ai_notes
    def _long_hook(name: str, req: Any) -> None:
        if name == "SearchGlobalRequest":
            raise _make_flood_wait(120)

    client_long = FakeTelethonClient(
        contacts_map={"forex": [grp]},
        messages_map={3001: [_make_msg("recent", days_ago=1)]},
        rpc_hook=_long_hook,
    )
    async with _make_mock_http({}) as http_client:
        worker = FakeWorker(client_long, http_client=http_client)
        session = FakeSession()
        res_long = await worker._search_groups(
            session,
            SimpleNamespace(id=uuid.uuid4(), payload={"keywords": ["forex"], "active_only": True}),
            SimpleNamespace(id=uuid.uuid4()),
        )
    assert res_long["source_stats"]["flood_stopped"] == 1
    assert any("120s" in note for note in res_long["ai_notes"]), res_long["ai_notes"]
    assert 3001 in session.matches and session.matches[3001]["status"] == "needs_review"


async def test_rpc_budget_reservation_and_savepoint_isolation() -> None:
    # 预算 25 -> 预留 10 次 RPC 给核验/拆群，发现阶段最多 15 次
    seed_ch = FakeChannel(4001, "FX Hub", username="fx_hub_budget", megagroup=False, broadcast=True)
    linked_ok = FakeChannel(4002, "FX Linked OK", username="fx_linked_ok", megagroup=True, participants_count=300)
    broken_grp = FakeChannel(4003, "FX Broken DB", username="fx_broken_db", megagroup=True, participants_count=200)

    # 用多个关键词制造大量查询，确保发现阶段触达 discovery_rpc_cap=15 但仍为 linked_chat & 验活留出 10 次
    keywords = [f"fxkw{i}" for i in range(15)]
    contacts_map = {keywords[0]: [seed_ch, broken_grp]}

    client = FakeTelethonClient(
        contacts_map=contacts_map,
        full_map={
            4001: _make_full(linked_chat_id=4002, chats=[linked_ok]),
            4002: _make_full(about="fx linked", participants_count=300),
            4003: _make_full(about="fx broken", participants_count=200),
        },
        messages_map={
            4002: [_make_msg("active!", days_ago=1)],
            4003: [_make_msg("active!", days_ago=1)],
        },
    )
    async with _make_mock_http({}) as http_client:
        worker = FakeWorker(client, http_client=http_client)
        # 模拟 4003 落库失败，验证 savepoint 隔离不会拖垮 4002
        session = FakeSession(fail_match_chat_ids={4003})
        res = await worker._search_groups(
            session,
            SimpleNamespace(
                id=uuid.uuid4(),
                payload={"keywords": keywords, "rpc_budget": 25, "active_only": True},
            ),
            SimpleNamespace(id=uuid.uuid4()),
        )

    assert res["metrics"]["rpc_used"] <= 25
    assert any("保留" in note for note in res["ai_notes"]), res["ai_notes"]
    assert res["metrics"]["linked_found"] == 1
    assert res["metrics"]["persist_errors"] == 1
    assert session.rollbacks >= 1
    assert 4002 in session.matches and session.matches[4002]["status"] == "accepted"
    assert 4002 in session.profiles
    assert 4003 not in session.matches and 4003 not in session.profiles


# ---------------------------------------------------------------- 4. 批次跨账号去重合并（无 compute_source_trust）


async def test_batch_endpoint_dedup_merge() -> None:
    batch_id = uuid.uuid4()
    t1_id = uuid.uuid4()
    t2_id = uuid.uuid4()
    prof_id = uuid.uuid4()

    tasks = [
        SimpleNamespace(
            id=t1_id,
            status=TaskStatus.completed,
            result={
                "source_stats": {"contacts_search": 1, "accepted": 0},
                "pending_candidates": [{"kind": "username", "value": "forex_merged", "url": "https://t.me/forex_merged"}],
                "ai_notes": ["note-a"],
            },
        ),
        SimpleNamespace(
            id=t2_id,
            status=TaskStatus.completed,
            result={
                "source_stats": {"linked_chat": 1, "accepted": 1},
                "pending_candidates": [{"kind": "username", "value": "still_pending", "url": "https://t.me/still_pending"}],
                "ai_notes": ["note-a", "note-b"],
            },
        ),
    ]

    now = datetime.now(tz=timezone.utc)
    # 故意把低优先级的 needs_review 排在前面、高优先级的 accepted 排在后面，验证合并逻辑完整提升状态/分数/人数
    match_rows = [
        SimpleNamespace(
            id=uuid.uuid4(),
            task_id=t1_id,
            profile_id=None,
            tg_chat_id=5001,
            title="Forex Merged Group",
            username="forex_merged",
            member_count=200,
            source="contacts_search",
            query="forex",
            relevance_score=45,
            breakdown={},
            matched_keywords=["forex"],
            discovery_sources=["contacts_search"],
            source_counts={"contacts_search": 1},
            evidence=[{"source": "contacts_search", "query": "forex"}],
            verification_tier="tg_verified",
            trust_bonus=0,
            language="en",
            country="TH",
            topic="forex",
            status="needs_review",
            reasons=["未完成活跃度校验"],
            raw={"source_counts": {"contacts_search": 1}, "evidence": [{"source": "contacts_search", "query": "forex"}]},
            created_at=now,
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            task_id=t2_id,
            profile_id=prof_id,
            tg_chat_id=5001,
            title="Forex Merged Group",
            username="forex_merged",
            member_count=260,
            source="linked_chat",
            query="gold",
            relevance_score=78,
            breakdown={},
            matched_keywords=["gold"],
            discovery_sources=["linked_chat"],
            source_counts={"linked_chat": 1},
            evidence=[{"source": "linked_chat", "query": "gold"}],
            verification_tier="tg_verified",
            trust_bonus=0,
            language="en",
            country="TH",
            topic="forex",
            status="accepted",
            reasons=["近90天活跃（抽样5条中4条）"],
            raw={"source_counts": {"linked_chat": 1}, "evidence": [{"source": "linked_chat", "query": "gold"}]},
            created_at=now,
        ),
    ]

    class _StreamResult:
        def __init__(self, items: list[Any]) -> None:
            self._items = items

        def __aiter__(self):
            self._idx = 0
            return self

        async def __anext__(self):
            if self._idx >= len(self._items):
                raise StopAsyncIteration
            item = self._items[self._idx]
            self._idx += 1
            return item

        async def close(self) -> None:
            return None

    class _BatchSession:
        async def scalars(self, stmt: Any) -> list[Any]:
            return tasks

        async def stream_scalars(self, stmt: Any) -> _StreamResult:
            return _StreamResult(match_rows)

    admin_user = SimpleNamespace(id=uuid.uuid4(), role=UserRole.admin)
    out = await group_intel_router.get_precise_batch(
        batch_id=batch_id,
        status_filter=None,
        limit=300,
        session=_BatchSession(),
        user=admin_user,
    )

    assert out.total_tasks == 2 and out.completed_tasks == 2
    assert len(out.matches) == 1
    merged = out.matches[0]
    assert merged.tg_chat_id == 5001
    assert merged.status == "accepted"
    assert merged.profile_id == prof_id
    # 严禁再用 compute_source_trust 篡改 relevance_score
    assert merged.relevance_score == 78
    assert merged.member_count == 260
    assert set(merged.discovery_sources) == {"contacts_search", "linked_chat"}
    assert set(merged.matched_keywords) == {"forex", "gold"}
    assert merged.source_counts == {"contacts_search": 1, "linked_chat": 1}
    assert len(merged.evidence) == 2
    # 已验证的 forex_merged 应从 unverified_candidates 剔除，只留 still_pending
    assert [c["value"] for c in out.unverified_candidates] == ["still_pending"]
    assert out.ai_notes == ["note-a", "note-b"]


async def test_channel_stats_and_resolve_links_starvation() -> None:
    """25 个频道种子不得饿死外链解析与候选验活，且广播频道不再重复计入 rejected。"""
    seeds = [
        FakeChannel(
            5000 + i,
            f"FX Broadcast {i}",
            username=f"fx_bc_{i}",
            megagroup=False,
            broadcast=True,
            participants_count=1000 + i,
        )
        for i in range(25)
    ]
    existing_grp = FakeChannel(5101, "FX Existing Active", username="fx_existing_active", megagroup=True, participants_count=350)
    resolved_grp = FakeChannel(5100, "FX Resolved Active", username="starved_group", megagroup=True, participants_count=420)

    http_routes = {
        "https://t.me/s/fx_bc_24": (200, '<div class="tgme_widget_message_text">join https://t.me/starved_group</div>'),
        "https://t.me/starved_group": (
            200,
            '<div class="tgme_page_title">FX Resolved Active</div>'
            '<div class="tgme_page_extra">420 members</div>'
            '<div class="tgme_page_description">Cộng đồng chia sẻ tín hiệu vàng miễn phí</div>',
        ),
    }

    client = FakeTelethonClient(
        contacts_map={"forex": [*seeds, existing_grp]},
        resolve_map={"starved_group": resolved_grp},
        full_map={
            5100: _make_full(about="Cộng đồng chia sẻ tín hiệu vàng miễn phí", participants_count=420),
            5101: _make_full(about="English forex active group", participants_count=350),
        },
        messages_map={
            5100: [_make_msg("hi!", days_ago=1)],
            5101: [_make_msg("active!", days_ago=1)],
        },
    )
    async with _make_mock_http(http_routes) as http_client:
        worker = FakeWorker(client, http_client=http_client)
        session = FakeSession()
        res = await worker._search_groups(
            session,
            SimpleNamespace(id=uuid.uuid4(), payload={"keywords": ["forex"], "rpc_budget": 45, "active_only": True}),
            SimpleNamespace(id=uuid.uuid4()),
        )

    # 广播频道只算进 channels，不重复算进 rejected
    assert res["metrics"]["channels"] == 25, res["metrics"]
    assert res["metrics"]["rejected"] == 0, res["metrics"]
    # 外链解析与候选验活均未被 25 个频道种子饿死
    assert res["metrics"]["links_resolved"] >= 1, res["metrics"]
    assert 5100 in session.matches and session.matches[5100]["status"] == "accepted"
    assert 5101 in session.matches and session.matches[5101]["status"] == "accepted"
    assert session.matches[5100]["raw"]["type_reason"] == "ok"
    assert "tín hiệu vàng" in session.matches[5100]["raw"]["about"]


async def test_save_search_match_and_dispatch_filter() -> None:
    """验证：1) 找群派发只留已登录且持有租约的可运行号；2) needs_review 一键入库；3) 批次排序 accepted 优先。"""
    now = datetime.now(tz=timezone.utc)
    a_ok = SimpleNamespace(id=uuid.uuid4(), status=AccountStatus.healthy, session_enc="enc")
    a_lim = SimpleNamespace(id=uuid.uuid4(), status=AccountStatus.limited, session_enc="enc")
    a_froz = SimpleNamespace(id=uuid.uuid4(), status=AccountStatus.frozen, session_enc="enc")
    a_unleased = SimpleNamespace(id=uuid.uuid4(), status=AccountStatus.healthy, session_enc="enc")
    a_dead = SimpleNamespace(id=uuid.uuid4(), status=AccountStatus.dead, session_enc="enc")
    a_disabled = SimpleNamespace(id=uuid.uuid4(), status=AccountStatus.disabled, session_enc="enc")
    a_code = SimpleNamespace(id=uuid.uuid4(), status=AccountStatus.needs_code, session_enc="enc")
    a_nosess = SimpleNamespace(id=uuid.uuid4(), status=AccountStatus.healthy, session_enc=None)
    leased_ids = {a_ok.id, a_lim.id, a_froz.id, a_dead.id, a_disabled.id, a_code.id, a_nosess.id}

    class _FilterSession:
        async def scalars(self, _stmt: Any) -> list[Any]:
            return list(leased_ids)

    filtered = await group_intel_router._filter_search_accounts(
        _FilterSession(),
        [a_ok, a_lim, a_froz, a_unleased, a_dead, a_disabled, a_code, a_nosess],
    )
    assert [a.id for a in filtered] == [a_ok.id, a_lim.id, a_froz.id]

    # 一键入库：保留 about 并触发语言/国家推断，且把状态升为 accepted
    acc_id = uuid.uuid4()
    match_id = uuid.uuid4()
    task_id = uuid.uuid4()
    match_obj = GroupSearchMatch(
        id=match_id,
        task_id=task_id,
        account_id=acc_id,
        profile_id=None,
        tg_chat_id=6100,
        title="Forex Gold Global",
        username="fx_vn_review",
        member_count=240,
        source="contacts_search",
        query="forex",
        keywords=["forex"],
        relevance_score=55,
        breakdown={},
        matched_keywords=["forex"],
        discovery_sources=["contacts_search"],
        language="vi",
        country="VN",
        topic="forex",
        status="needs_review",
        reasons=["未完成活跃度校验"],
        raw={
            "type_reason": "ok",
            "about": "Cộng đồng giao dịch Forex Việt Nam",
            "send_permission": "open",
            "verification_status": "full",
            "country_source": "inferred",
        },
    )

    class _SaveSession(FakeSession):
        def __init__(self) -> None:
            super().__init__()
            self.committed = False
            self.audits: list[Any] = []

        async def get(self, model: Any, pk: Any) -> Any:
            if model is GroupSearchMatch and pk == match_id:
                return match_obj
            return None

        def add(self, obj: Any) -> None:
            if isinstance(obj, GroupProfile):
                if getattr(obj, "id", None) is None:
                    obj.id = uuid.uuid4()
                if getattr(obj, "created_at", None) is None:
                    obj.created_at = now
                if getattr(obj, "member_sampled", None) is None:
                    obj.member_sampled = 0
                self.profiles[int(obj.tg_chat_id)] = obj
            else:
                self.audits.append(obj)

        async def commit(self) -> None:
            self.committed = True

    save_sess = _SaveSession()
    admin_user = SimpleNamespace(id=uuid.uuid4(), role=UserRole.admin)
    saved = await group_intel_router.save_search_match(match_id=match_id, session=save_sess, user=admin_user)
    assert saved.ok and saved.status == "accepted"
    assert match_obj.status == "accepted" and match_obj.profile_id == saved.profile_id
    assert save_sess.committed is True
    assert 6100 in save_sess.profiles
    assert save_sess.profiles[6100].about == "Cộng đồng giao dịch Forex Việt Nam"
    assert save_sess.profiles[6100].language == "vi"

    # 批次排序：accepted (score 60) 必须排在 needs_review (score 90) 前面
    b_id = uuid.uuid4()
    bt_id = uuid.uuid4()
    batch_rows = [
        SimpleNamespace(
            id=uuid.uuid4(), task_id=bt_id, profile_id=None, tg_chat_id=7001,
            title="High Score Review", username="hs_rev", member_count=500,
            source="contacts_search", query="forex", relevance_score=90,
            breakdown={}, matched_keywords=["forex"], discovery_sources=["contacts_search"],
            source_counts={}, evidence=[], verification_tier="tg_verified", trust_bonus=0,
            language="en", country=None, topic="forex", status="needs_review",
            reasons=["未完成活跃度校验"], raw={"type_reason": "ok"}, created_at=now,
        ),
        SimpleNamespace(
            id=uuid.uuid4(), task_id=bt_id, profile_id=uuid.uuid4(), tg_chat_id=7002,
            title="Accepted Group", username="acc_grp", member_count=200,
            source="contacts_search", query="forex", relevance_score=60,
            breakdown={}, matched_keywords=["forex"], discovery_sources=["contacts_search"],
            source_counts={}, evidence=[], verification_tier="tg_verified", trust_bonus=0,
            language="en", country=None, topic="forex", status="accepted",
            reasons=["近90天活跃"], raw={"type_reason": "ok"}, created_at=now,
        ),
    ]

    class _Stream:
        def __init__(self, items: list[Any]) -> None:
            self._items = items
        def __aiter__(self):
            self._i = 0
            return self
        async def __anext__(self):
            if self._i >= len(self._items):
                raise StopAsyncIteration
            v = self._items[self._i]
            self._i += 1
            return v
        async def close(self) -> None:
            return None

    class _OrderSession:
        async def scalars(self, _stmt: Any) -> list[Any]:
            return [SimpleNamespace(id=bt_id, status=TaskStatus.completed, result={})]
        async def stream_scalars(self, _stmt: Any) -> _Stream:
            return _Stream(batch_rows)

    batch_out = await group_intel_router.get_precise_batch(
        batch_id=b_id, status_filter=None, limit=300, session=_OrderSession(), user=admin_user
    )
    assert [m.tg_chat_id for m in batch_out.matches] == [7002, 7001], [m.tg_chat_id for m in batch_out.matches]


async def test_message_budget_and_hashtag_stage_order() -> None:
    client = FakeTelethonClient()
    async with _make_mock_http({}) as http_client:
        worker = FakeWorker(client, http_client=http_client)
        task = SimpleNamespace(id=uuid.uuid4(), attempts=2, payload={
            "keywords": [f"market{i}" for i in range(20)], "rpc_budget": 180,
        })
        recorded_requests: list[Any] = []

        async def record_joined(*_args: Any, **_kwargs: Any) -> None:
            recorded_requests.extend(req for _, req in client.calls)

        with patch.object(pipeline_mod, "_stage_joined_groups", side_effect=record_joined):
            await worker._search_groups(FakeSession(), task, SimpleNamespace(id=uuid.uuid4()))

    searches = [req.q for req in recorded_requests if isinstance(req, functions.messages.SearchGlobalRequest)]
    assert len(searches) == len(set(searches)) == 10
    request_types = list(dict.fromkeys(map(type, recorded_requests)))
    channel_search = functions.channels.SearchPostsRequest
    stories_search = functions.stories.SearchPostsRequest
    assert channel_search in request_types
    assert request_types.index(channel_search) < request_types.index(stories_search)


async def test_web_results_use_telegram_verification() -> None:
    web_requests: list[str] = []
    http_hosts: set[str] = set()

    def handle(request: httpx.Request) -> httpx.Response:
        http_hosts.add(request.url.host)
        if request.url.host == "t.me":
            # t.me 预览补全对网页来源同样生效；这里返回 404 表示拿不到简介，不影响后续 RPC 核验。
            return httpx.Response(404)
        assert request.url.host == "google.serper.dev"
        assert request.headers["X-API-KEY"] == "test-token"
        web_requests.append(json.loads(request.content)["q"])
        results = [
            {"link": "https://project.example/community", "title": "Join https://t.me/ForexWebsiteOnly"},
            {"link": "https://t.me/ForexPublic"},
            {"link": "https://t.me/s/ForexRestricted/42"},
        ]
        return httpx.Response(200, json={"organic": results})

    group = FakeChannel(8001, "Forex Public Discussion", username="forexpublic", participants_count=300)
    restricted = FakeChannel(8002, "Forex Restricted Discussion", username="forexrestricted", participants_count=300,
                             send_messages_banned=True)
    client = FakeTelethonClient(
        resolve_map={"forexpublic": group, "forexrestricted": restricted},
        full_map={8001: None},  # No metadata from Telegram; do not fall back to visiting the search result.
        messages_map={8001: [_make_msg("forex discussion", days_ago=1)]},
    )
    settings = SimpleNamespace(
        external_search_enabled=True,
        external_search_engine_provider="serper",
        external_search_engine_base_url="",
        external_search_engine_api_key=SecretStr("test-token"),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle), follow_redirects=True) as http_client:
        worker = FakeWorker(client, http_client=http_client)

        async def run(index: int, attempts: int, rpc_budget: int = 180) -> tuple[FakeSession, dict]:
            session = FakeSession()
            task = SimpleNamespace(id=uuid.uuid4(), attempts=attempts, payload={
                "keywords": ["forex", "gold"], "account_index": index, "account_count": 2, "dispatch": "each",
                "rpc_budget": rpc_budget,
            })
            result = await worker._search_groups(session, task, SimpleNamespace(id=uuid.uuid4()))
            return session, result

        with patch.object(pipeline_mod, "get_settings", return_value=settings):
            session, result = await run(0, 1)
            await run(1, 1)
            await run(0, 2)
            _, budget_result = await run(0, 1, rpc_budget=5)

    first_attempt_queries = ['"forex" Telegram group site:t.me', '"gold" Telegram group site:t.me']
    assert web_requests == first_attempt_queries * 2
    assert http_hosts == {"google.serper.dev", "t.me"}
    assert result["pending_candidates"] == []
    assert {item["value"]: item["source"] for item in budget_result["pending_candidates"]} == {
        "forexpublic": "external_web", "forexrestricted": "external_web",
    }
    assert session.matches[8001]["status"] == "accepted"
    assert session.matches[8001]["discovery_sources"] == ["external_web"]
    assert session.matches[8002]["status"] == "rejected"
    assert session.matches[8002]["discovery_sources"] == ["external_web"]
    assert [req.username for name, req in client.calls if name == "ResolveUsernameRequest"] == [
        "forexpublic", "forexrestricted",
    ]


async def _run_all() -> None:
    async def _no_sleep(*_args: Any, **_kwargs: Any) -> None:
        return None

    orig_sleep = pipeline_mod.sleep_human
    pipeline_mod.sleep_human = _no_sleep
    try:
        test_build_hashtags_and_schema()
        test_screen_discussion_group_rules()
        await test_upsert_profile_language_priority()
        await test_tme_helpers_directly()
        await test_free_channels_stories_snowball_order_and_tme_http()
        await test_floodwait_short_continue_and_long_converge()
        await test_rpc_budget_reservation_and_savepoint_isolation()
        await test_batch_endpoint_dedup_merge()
        await test_channel_stats_and_resolve_links_starvation()
        await test_message_budget_and_hashtag_stage_order()
        await test_web_results_use_telegram_verification()
        await test_save_search_match_and_dispatch_filter()
    finally:
        pipeline_mod.sleep_human = orig_sleep


if __name__ == "__main__":
    asyncio.run(_run_all())
    print("group_precise_pipeline_check: ok")
