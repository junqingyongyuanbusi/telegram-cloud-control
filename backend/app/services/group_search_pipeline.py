"""免费高召回 Telegram 讨论组搜索引擎。

The default path uses only free Telegram sources and public previews. An optional
external search provider adds t.me web results, verified through the same Telegram path:
1. 规划查询词（原词 + 地区/语言扩展 + 主题短词）与免费 hashtag；
2. 免费多源召回：contacts.Search / messages.SearchGlobal / channels.SearchPosts(hashtag)
   / stories.SearchPosts(hashtag) / 已入群图谱 / 人工候选链接；
3. 频道滚雪球（先推荐、再零 RPC 抓 t.me/s/ 外链、再批量拆 linked_chat、最后 t.me 预筛 + 反查）；
4. 轻量核验（7 天缓存 + 单遍 5 条消息验活 + 缺省补全）与统一筛选落库。
"""

from __future__ import annotations

import asyncio
import logging
import random
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Iterable, Literal, Mapping, Optional, Sequence

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from telethon import functions
from telethon.tl import types as tl_types

from app.config import get_settings
from app.models import (
    AccountStatus,
    Dialog,
    DialogChannel,
    DialogKind,
    GroupProfile,
    GroupSearchKeyword,
    GroupSearchMatch,
    Task,
    TgAccount,
)
from app.services.group_discovery import (
    ExtractedLink,
    extract_links,
    parse_tme_channel_posts,
    parse_tme_page,
    tme_channel_preview_url,
    tme_url,
)
from app.services.group_intel import profile_fields_from_entity, upsert_profile
from app.services.group_precision import (
    TOPIC_TERMS,
    _contains,
    _contains_username,
    _keyword_tokens,
    canonical_topics,
    detect_country,
    detect_group_language,
    discussion_verdict,
    normalize_text,
    permission_verdict,
    region_evidence,
    verification_flags,
)
from app.services.group_search import (
    SearchQuery,
    build_hashtags,
    build_message_queries,
    build_short_queries,
    clean_keyword,
    expand_queries,
)
from app.services.group_sources import SearchSource, normalize_search_source
from app.services.group_web_search import search_web_links
from app.worker.humanize import sleep_human
from app.worker.telethon_account import (
    TaskFailure,
    flood_wait_seconds,
    map_exception_to_status,
)

logger = logging.getLogger(__name__)

FLOOD_CONTINUE_MAX_SECONDS = 60
FLOOD_CONTINUE_MAX_TIMES = 3
HTTP_HEADERS = {"User-Agent": "tgcc-discovery/1.0 (public preview reader)"}
HTTP_TIMEOUT_SECONDS = 8.0
HTTP_CONCURRENCY = 5


def _now() -> datetime:
    return datetime.now(tz=timezone.utc)


def shard_list(items: Sequence[Any], account_index: int, account_count: int) -> list[Any]:
    if account_count <= 1:
        return list(items)
    idx = max(0, int(account_index)) % int(account_count)
    return list(items)[idx::account_count]


def peer_chat_id(peer: Any) -> Optional[int]:
    chat_id = getattr(peer, "channel_id", None) or getattr(peer, "chat_id", None)
    return int(chat_id) if chat_id else None


def chat_members_of(
    chat: Any,
    full_chat: Any = None,
    tme_info: Optional[dict[str, Any]] = None,
    cached: Any = None,
) -> Optional[int]:
    raw = getattr(full_chat, "participants_count", None) if full_chat is not None else None
    if raw is None or raw == 0:
        raw = getattr(chat, "participants_count", None)
    if (raw is None or raw == 0) and tme_info:
        raw = tme_info.get("member_count")
    if (raw is None or raw == 0) and cached is not None:
        raw = getattr(cached, "member_count", None)
    if raw is None:
        return None
    count = int(raw)
    if count == 0 and full_chat is None and not (tme_info and tme_info.get("member_count") == 0):
        return None
    return count


# ---------------------------------------------------------------- 领域模型


@dataclass(frozen=True)
class SearchConfig:
    keywords: list[str]
    country: Optional[str] = None
    languages: list[str] = field(default_factory=list)
    min_members: int = 0
    active_only: bool = True
    candidate_links: list[str] = field(default_factory=list)
    rpc_budget: int = 180
    account_index: int = 0
    account_count: int = 1
    shard_mode: bool = False
    batch_id: Optional[str] = None
    per_query: int = 50

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "SearchConfig":
        raw_keywords = [clean_keyword(item) for item in (payload.get("keywords") or [])]
        keywords = list(dict.fromkeys(k for k in raw_keywords if k))[:20]
        country = str(payload.get("country") or "").strip().upper() or None
        languages = list(
            dict.fromkeys(
                str(item).strip().lower() for item in (payload.get("languages") or []) if str(item).strip()
            )
        )[:6]
        min_members = max(0, int(payload.get("min_members") or 0))
        if "active_only" in payload:
            active_only = bool(payload.get("active_only"))
        else:
            active_only = bool(payload.get("verify_activity", True))
        candidate_links = [
            str(item).strip() for item in (payload.get("candidate_links") or []) if str(item).strip()
        ][:200]
        rpc_budget = max(5, min(int(payload.get("rpc_budget") or 180), 500))
        dispatch = str(payload.get("dispatch") or "round_robin").strip()
        account_index = max(0, int(payload.get("account_index") or 0))
        account_count = max(1, int(payload.get("account_count") or 1))
        shard_mode = dispatch != "each" and account_count > 1
        batch_id = str(payload.get("batch_id") or "").strip() or None
        per_query = max(1, min(int(payload.get("per_query") or payload.get("limit") or 50), 100))
        return cls(
            keywords=keywords,
            country=country,
            languages=languages,
            min_members=min_members,
            active_only=active_only,
            candidate_links=candidate_links,
            rpc_budget=rpc_budget,
            account_index=account_index,
            account_count=account_count,
            shard_mode=shard_mode,
            batch_id=batch_id,
            per_query=per_query,
        )


@dataclass
class Candidate:
    chat_id: int
    chat: Any
    sources: list[str] = field(default_factory=list)
    source_counts: dict[str, int] = field(default_factory=dict)
    evidence: list[dict[str, Any]] = field(default_factory=list)
    query: str = ""
    keyword: str = ""
    full: Any = None
    cached: Any = None
    tme: Optional[dict[str, Any]] = None
    activity: Optional[dict[str, Any]] = None
    message_hits: int = 0
    joined: bool = False
    invite_link: Optional[str] = None


def _candidate_invite_link(cand: Candidate) -> Optional[str]:
    if cand.invite_link:
        return cand.invite_link
    full_chat = getattr(cand.full, "full_chat", None) if cand.full is not None else None
    exported = getattr(full_chat, "exported_invite", None) if full_chat is not None else None
    link = getattr(exported, "link", None) if exported is not None else None
    if link:
        return str(link)
    if cand.cached is not None and getattr(cand.cached, "invite_link", None):
        return str(cand.cached.invite_link)
    return None


def _candidate_is_reachable(cand: Candidate) -> bool:
    username = str(getattr(cand.chat, "username", "") or "").strip()
    return bool(username or _candidate_invite_link(cand))


def _is_chat_entity(entity: Any) -> bool:
    return any(hasattr(entity, attr) for attr in ("megagroup", "broadcast", "participants_count"))


@dataclass
class CandidatePool:
    candidates: dict[int, Candidate] = field(default_factory=dict)
    channel_seeds: dict[int, Any] = field(default_factory=dict)
    pending_links: list[dict[str, Any]] = field(default_factory=list)
    source_stats: dict[str, int] = field(default_factory=dict)
    _pending_seen: set[tuple[str, str]] = field(default_factory=set, repr=False)

    def add_channel_seed(self, chat: Any, *, source: str = "") -> bool:
        chat_id = int(getattr(chat, "id", 0) or 0)
        if not chat_id:
            return False
        existing = self.channel_seeds.get(chat_id)
        if existing is not None:
            if not getattr(existing, "username", None) and getattr(chat, "username", None):
                self.channel_seeds[chat_id] = chat
            return False
        self.channel_seeds[chat_id] = chat
        if source:
            key = f"{normalize_search_source(source)}_seeds"
            self.source_stats[key] = self.source_stats.get(key, 0) + 1
        return True

    def add_chat(
        self,
        chat: Any,
        *,
        source: str,
        query: str = "",
        keyword: str = "",
        message_hit: bool = False,
        joined: bool = False,
        invite_link: Optional[str] = None,
        evidence_extra: Optional[dict[str, Any]] = None,
    ) -> bool:
        if chat is None or not _is_chat_entity(chat):
            return False
        chat_id = int(getattr(chat, "id", 0) or 0)
        if not chat_id:
            return False

        norm_source = normalize_search_source(source)
        if bool(getattr(chat, "broadcast", False)) and not bool(getattr(chat, "megagroup", False)):
            self.add_channel_seed(chat, source=norm_source)

        evidence_item: dict[str, Any] = {"source": norm_source}
        if query:
            evidence_item["query"] = str(query)[:120]
        if evidence_extra:
            for k, v in evidence_extra.items():
                if v is not None:
                    evidence_item[k] = v

        existing = self.candidates.get(chat_id)
        is_new = existing is None
        if existing is None:
            existing = Candidate(
                chat_id=chat_id,
                chat=chat,
                sources=[norm_source],
                source_counts={norm_source: 1},
                evidence=[evidence_item],
                query=str(query or "")[:255],
                keyword=str(keyword or "")[:128],
                message_hits=1 if message_hit else 0,
                joined=bool(joined),
                invite_link=invite_link,
            )
            self.candidates[chat_id] = existing
        else:
            if not getattr(existing.chat, "username", None) and getattr(chat, "username", None):
                existing.chat = chat
            elif not getattr(existing.chat, "participants_count", None) and getattr(chat, "participants_count", None):
                existing.chat = chat
            if norm_source not in existing.sources:
                existing.sources.append(norm_source)
            existing.source_counts[norm_source] = existing.source_counts.get(norm_source, 0) + 1
            if len(existing.evidence) < 15 and evidence_item not in existing.evidence:
                existing.evidence.append(evidence_item)
            if not existing.query and query:
                existing.query = str(query)[:255]
            if not existing.keyword and keyword:
                existing.keyword = str(keyword)[:128]
            if message_hit:
                existing.message_hits += 1
            if joined:
                existing.joined = True
            if invite_link and not existing.invite_link:
                existing.invite_link = invite_link

        self.source_stats[norm_source] = self.source_stats.get(norm_source, 0) + 1
        return is_new

    def add_pending_link(
        self,
        link: ExtractedLink,
        *,
        source: str,
        query: str = "",
        reason: str = "未在预算内完成实体验证",
    ) -> None:
        key = (link.kind, link.value.casefold())
        if key in self._pending_seen or len(self.pending_links) >= 200:
            return
        self._pending_seen.add(key)
        self.pending_links.append(
            {
                "kind": link.kind,
                "value": link.value,
                "url": link.url,
                "source": normalize_search_source(source),
                "query": str(query or "")[:120],
                "reason": str(reason)[:160],
            }
        )

    def eligible_supergroup_ids(self, min_members: int = 0) -> list[int]:
        ids: list[int] = []
        for cid, cand in self.candidates.items():
            if not discussion_verdict(cand.chat)[0]:
                continue
            if not _candidate_is_reachable(cand):
                continue
            send_perm, _ = permission_verdict(cand.chat)
            if send_perm == "restricted":
                continue
            if min_members > 0:
                members = chat_members_of(cand.chat, None, cand.tme, cand.cached)
                if members is not None and members < min_members:
                    continue
            ids.append(cid)
        return ids


@dataclass(frozen=True)
class ScreenResult:
    status: Literal["accepted", "needs_review", "rejected"]
    is_supergroup: bool
    send_permission: str
    member_count: Optional[int]
    relevance_score: int
    matched_keywords: list[str]
    reasons: list[str]
    language: Optional[str]
    country: Optional[str]
    topic: Optional[str]
    country_source: Optional[str] = None


def screen_discussion_group(candidate: Candidate, config: SearchConfig) -> ScreenResult:
    """统一极简筛选规则：超级群 + 可达 + 可发言 + 成员门槛 + 可选90天活跃。"""

    chat = candidate.chat
    full_chat = getattr(candidate.full, "full_chat", None) if candidate.full is not None else None
    tme_info = candidate.tme or {}
    cached = candidate.cached

    title = str(getattr(chat, "title", "") or tme_info.get("title") or "").strip()
    username = str(getattr(chat, "username", "") or "").strip() or None
    about = str(
        (getattr(full_chat, "about", "") if full_chat is not None else "")
        or (getattr(cached, "about", "") if cached is not None else "")
        or tme_info.get("about")
        or ""
    ).strip()
    member_count = chat_members_of(chat, full_chat, tme_info, cached)

    is_supergroup, type_reason = discussion_verdict(chat)
    send_permission, _ = permission_verdict(chat)

    # 元数据推断（仅填充字段，不参与拦截）
    sample = f"{title}\n{about}".strip() or (username or "")
    language = detect_group_language(title, about)
    if language == "unknown":
        language = None
    geo = detect_country(sample, username=username, language=language)
    country = geo.country
    country_source: Optional[str] = "inferred" if country else None
    if config.country:
        hit_target, _ = region_evidence(sample, config.country, username=username)
        if hit_target:
            country = config.country
            country_source = "target"
    topics = canonical_topics(config.keywords)
    topic = topics[0] if topics else None

    # 轻量相关性排序分（0..100，仅用于排序，不做准入门槛）
    title_norm = normalize_text(title)
    about_norm = normalize_text(about)
    raw_keywords = [normalize_text(k) for k in config.keywords if normalize_text(k)]
    tokens = _keyword_tokens(raw_keywords, country=config.country)
    topic_terms = [term for t in topics for term in TOPIC_TERMS.get(t, (t,))]

    matched_keywords: list[str] = []
    title_direct = False
    title_token = False
    about_hit = False
    for kw in raw_keywords:
        if _contains(title_norm, kw) or _contains_username(username, kw):
            title_direct = True
            matched_keywords.append(kw)
        elif _contains(about_norm, kw):
            about_hit = True
            matched_keywords.append(kw)
    for tok in tokens:
        if _contains(title_norm, tok) or _contains_username(username, tok):
            title_token = True
            matched_keywords.append(tok)
        elif _contains(about_norm, tok):
            about_hit = True
            matched_keywords.append(tok)
    for term in topic_terms:
        if _contains(title_norm, term) or _contains_username(username, term):
            title_token = True
            matched_keywords.append(term)
            break
    matched_keywords = list(dict.fromkeys(matched_keywords))[:12]

    score = 0
    if title_direct:
        score += 40
    elif title_token:
        score += 30
    if about_hit:
        score += 15
    if candidate.message_hits > 0:
        score += min(20, candidate.message_hits * 10)
    distinct_sources = {s for s in candidate.sources if s != SearchSource.TME_PREVIEW.value}
    if len(distinct_sources) >= 3:
        score += 15
    elif len(distinct_sources) == 2:
        score += 10
    act = candidate.activity if isinstance(candidate.activity, dict) else None
    if act and act.get("checked"):
        if int(act.get("recent_7d") or 0) > 0:
            score += 15
        elif int(act.get("recent_90d") or 0) > 0:
            score += 10
    if is_supergroup and send_permission != "restricted":
        score += 10
    relevance_score = max(0, min(100, score))

    def _result(
        status: Literal["accepted", "needs_review", "rejected"],
        reasons: list[str],
        *,
        supergroup: bool = is_supergroup,
    ) -> ScreenResult:
        return ScreenResult(
            status=status,
            is_supergroup=supergroup,
            send_permission=send_permission,
            member_count=member_count,
            relevance_score=relevance_score,
            matched_keywords=matched_keywords,
            reasons=reasons,
            language=language,
            country=country,
            topic=topic,
            country_source=country_source,
        )

    # 1. 讨论组（超级群）硬校验
    if not is_supergroup:
        reason = "广播频道，非讨论组" if bool(getattr(chat, "broadcast", False)) else f"非讨论组({type_reason})"
        return _result("rejected", [reason], supergroup=False)

    # 2. 可达性校验（公开用户名或邀请链接）
    if not _candidate_is_reachable(candidate):
        return _result("rejected", ["无公开用户名或邀请链接"])

    # 3. 可发言校验
    if send_permission == "restricted":
        return _result("rejected", ["禁言/只读群"])

    # 4. 成员数门槛
    if config.min_members > 0 and member_count is not None and member_count < config.min_members:
        return _result("rejected", [f"成员数低于门槛({member_count}<{config.min_members})"])

    # 5. 活跃度校验
    if config.active_only:
        if act and act.get("checked"):
            recent_90d = int(act.get("recent_90d") or 0)
            if recent_90d > 0:
                sampled = int(act.get("total_sampled") or 0)
                return _result("accepted", [f"近90天活跃（抽样{sampled}条中{recent_90d}条）"])
            return _result("rejected", ["近90天无发言"])
        return _result("needs_review", ["未完成活跃度校验"])

    return _result("accepted", ["公开可发言讨论组"])


# ---------------------------------------------------------------- 零 RPC HTTP 辅助


async def harvest_tme_channel_links(
    seeds: Sequence[Any],
    *,
    max_channels: int = 30,
    per_channel_limit: int = 40,
    http_client: Optional[httpx.AsyncClient] = None,
) -> tuple[dict[int, list[ExtractedLink]], dict[str, int]]:
    """并发抓取公开频道 `t.me/s/<username>` 页面提取外链，零 Telegram RPC 消耗。"""

    targets: list[tuple[int, str]] = []
    for seed in seeds:
        if len(targets) >= max_channels:
            break
        seed_id = int(getattr(seed, "id", 0) or 0)
        username = str(getattr(seed, "username", "") or "").strip()
        if seed_id and username:
            targets.append((seed_id, username))

    links_by_seed: dict[int, list[ExtractedLink]] = {}
    stats = {"tme_channels_fetched": 0, "tme_channel_links": 0, "tme_errors": 0}
    if not targets:
        return links_by_seed, stats

    sem = asyncio.Semaphore(HTTP_CONCURRENCY)

    async def _fetch(client: httpx.AsyncClient, seed_id: int, username: str) -> None:
        async with sem:
            try:
                resp = await client.get(tme_channel_preview_url(username))
                if resp.status_code != 200:
                    stats["tme_errors"] += 1
                    return
                stats["tme_channels_fetched"] += 1
                extracted = parse_tme_channel_posts(
                    resp.text, channel_username=username, limit=per_channel_limit
                )
                if extracted:
                    links_by_seed[seed_id] = extracted
                    stats["tme_channel_links"] += len(extracted)
            except BaseException:  # noqa: BLE001
                stats["tme_errors"] += 1

    if http_client is not None:
        await asyncio.gather(*(_fetch(http_client, sid, uname) for sid, uname in targets))
    else:
        async with httpx.AsyncClient(
            timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=True, headers=HTTP_HEADERS
        ) as owned:
            await asyncio.gather(*(_fetch(owned, sid, uname) for sid, uname in targets))
    return links_by_seed, stats


async def prescreen_tme_links(
    links: Sequence[ExtractedLink],
    *,
    http_client: Optional[httpx.AsyncClient] = None,
) -> tuple[list[tuple[ExtractedLink, Optional[dict[str, Any]]]], int]:
    """在调 ResolveUsername 之前用 `t.me/<username>` 零 RPC 预筛，过滤死链与纯广播频道。

    网络异常或非 200 时 fail-open 保留链接，避免网络抖动漏掉有效群。
    不跟随重定向，防止 t.me 链接把抓取带到任意主机。
    """

    if not links:
        return [], 0

    results: list[Optional[tuple[ExtractedLink, Optional[dict[str, Any]]]]] = [None] * len(links)
    skipped = 0
    sem = asyncio.Semaphore(HTTP_CONCURRENCY)

    async def _check(client: httpx.AsyncClient, idx: int, link: ExtractedLink) -> None:
        nonlocal skipped
        if link.kind != "username":
            results[idx] = (link, None)
            return
        async with sem:
            try:
                resp = await client.get(tme_url(link.value), follow_redirects=False)
                if resp.status_code != 200:
                    results[idx] = (link, None)
                    return
                parsed = parse_tme_page(resp.text, username=link.value)
                if not parsed.get("title") and not parsed.get("extra"):
                    skipped += 1
                    return
                if parsed.get("kind") == "channel":
                    skipped += 1
                    return
                results[idx] = (link, parsed)
            except BaseException:  # noqa: BLE001
                # fail-open：HTTP 失败不丢链，交给后续 ResolveUsername
                results[idx] = (link, None)

    if http_client is not None:
        await asyncio.gather(*(_check(http_client, i, item) for i, item in enumerate(links)))
    else:
        async with httpx.AsyncClient(
            timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=True, headers=HTTP_HEADERS
        ) as owned:
            await asyncio.gather(*(_check(owned, i, item) for i, item in enumerate(links)))

    kept = [pair for pair in results if pair is not None]
    return kept, skipped


async def enrich_candidates_from_tme(
    candidates: dict[int, Candidate],
    target_ids: Sequence[int],
    *,
    http_client: Optional[httpx.AsyncClient] = None,
) -> tuple[int, int]:
    """对缺少简介或成员数的公开候选并发补抓 `t.me/<username>` 公开页（零 RPC）。"""

    targets: list[tuple[int, str]] = []
    for cid in target_ids:
        cand = candidates.get(cid)
        if cand is None or cand.tme is not None:
            continue
        username = str(getattr(cand.chat, "username", "") or "").strip()
        if username:
            targets.append((cid, username))
    if not targets:
        return 0, 0

    enriched = 0
    errors = 0
    sem = asyncio.Semaphore(HTTP_CONCURRENCY)

    async def _fetch(client: httpx.AsyncClient, cid: int, username: str) -> None:
        nonlocal enriched, errors
        async with sem:
            try:
                # 不跟随重定向：只认 t.me 自己返回的页面，避免被带到其他主机。
                resp = await client.get(tme_url(username), follow_redirects=False)
                if resp.status_code != 200:
                    return
                parsed = parse_tme_page(resp.text, username=username)
                if parsed.get("title") or parsed.get("about") or parsed.get("member_count") is not None:
                    candidates[cid].tme = parsed
                    enriched += 1
            except BaseException:  # noqa: BLE001
                errors += 1

    if http_client is not None:
        await asyncio.gather(*(_fetch(http_client, cid, uname) for cid, uname in targets))
    else:
        async with httpx.AsyncClient(
            timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=True, headers=HTTP_HEADERS
        ) as owned:
            await asyncio.gather(*(_fetch(owned, cid, uname) for cid, uname in targets))
    return enriched, errors


# ---------------------------------------------------------------- 预算与限流控制


class _RunState:
    def __init__(
        self,
        *,
        config: SearchConfig,
        session: Any,
        account: TgAccount,
        task: Task,
        rng: random.Random,
        apply_status: Callable[..., Awaitable[Any]],
        record_query_stat: Callable[..., Awaitable[None]],
    ) -> None:
        self.config = config
        self.session = session
        self.account = account
        self.task = task
        self.rng = rng
        self._apply_status = apply_status
        self._record_query_stat = record_query_stat

        self.rpc_budget = config.rpc_budget
        if self.rpc_budget >= 20:
            self.reserved_rpc = min(max(10, int(self.rpc_budget * 0.40)), self.rpc_budget - 5)
            self.verify_reserve = min(max(4, int(self.reserved_rpc * 0.35)), max(0, self.reserved_rpc - 2))
        else:
            self.reserved_rpc = 0
            self.verify_reserve = 0
        self.discovery_rpc_cap = max(1, self.rpc_budget - self.reserved_rpc)

        self.flood_hit: Optional[int] = None
        self.flood_continues = 0
        self.budget_hit = False
        self.discovery_budget_hit = False
        self.ai_notes: list[str] = []
        self.metrics: dict[str, int] = {
            "rpc_used": 0,
            "queries_run": 0,
            "short_queries_run": 0,
            "message_queries_run": 0,
            "channel_posts_run": 0,
            "story_posts_run": 0,
            "joined_found": 0,
            "recommendations_found": 0,
            "linked_found": 0,
            "links_resolved": 0,
            "tme_skipped": 0,
            "tme_enriched": 0,
            "tme_errors": 0,
            "activity_checked": 0,
            "full_checked": 0,
            "invite_leads": 0,
            "query_errors": 0,
            "persist_errors": 0,
            "accepted": 0,
            "needs_review": 0,
            "rejected": 0,
            "channels": 0,
            "readonly": 0,
            "dropped_members": 0,
        }

    def push_note(self, text: str) -> None:
        cleaned = str(text or "").strip()
        if cleaned and cleaned not in self.ai_notes:
            self.ai_notes.append(cleaned)

    @property
    def remaining_rpc(self) -> int:
        return max(0, self.rpc_budget - self.metrics["rpc_used"])

    def take_rpc(self, cost: int = 1, *, reserve: int = 0) -> bool:
        if self.flood_hit:
            return False
        limit = max(0, self.rpc_budget - max(0, reserve))
        if self.metrics["rpc_used"] + cost > limit:
            if reserve == 0 and not self.budget_hit:
                self.budget_hit = True
                self.push_note(f"达到单账号 Telegram RPC 预算上限({self.rpc_budget})，已转入核验落库")
            return False
        self.metrics["rpc_used"] += cost
        return True

    def take_discovery_rpc(self, cost: int = 1) -> bool:
        if self.flood_hit:
            return False
        if self.reserved_rpc > 0 and self.metrics["rpc_used"] + cost > self.discovery_rpc_cap:
            if not self.discovery_budget_hit:
                self.discovery_budget_hit = True
                self.push_note(
                    f"发现阶段达到预算({self.discovery_rpc_cap}/{self.rpc_budget})，保留 {self.reserved_rpc} 次 RPC 用于拆群与验活"
                )
            return False
        return self.take_rpc(cost)

    async def handle_rpc_exc(self, exc: BaseException) -> Optional[int]:
        mapped = map_exception_to_status(exc)
        if mapped in (
            AccountStatus.dead,
            AccountStatus.invalid,
            AccountStatus.needs_code,
            AccountStatus.frozen,
        ):
            raise exc
        wait = flood_wait_seconds(exc)
        if wait:
            if wait <= FLOOD_CONTINUE_MAX_SECONDS and self.flood_continues < FLOOD_CONTINUE_MAX_TIMES:
                self.flood_continues += 1
                self.metrics["flood_wait_seconds"] = max(int(self.metrics.get("flood_wait_seconds") or 0), wait)
                await self._apply_status(
                    self.session, self.account, exc, status=mapped or AccountStatus.limited
                )
                self.push_note(f"触发 Telegram {wait}s 限流，等待后继续（第 {self.flood_continues} 次）")
                await sleep_human(wait, wait + 2.0, self.rng)
                return None
            self.flood_hit = max(self.flood_hit or 0, wait)
            await self._apply_status(
                self.session, self.account, exc, status=mapped or AccountStatus.limited
            )
            self.push_note(f"触发 Telegram {wait}s 长限流，已提前收敛并核验已有候选")
        return wait

    async def record_keyword(
        self,
        query: str,
        source: str,
        *,
        status: str,
        raw: int,
        found: int,
        error: str = "",
    ) -> None:
        norm_src = normalize_search_source(source)[:24]
        try:
            async with self.session.begin_nested():
                await self.session.execute(
                    pg_insert(GroupSearchKeyword)
                    .values(
                        id=uuid.uuid4(),
                        task_id=self.task.id,
                        account_id=self.account.id,
                        query=str(query or "")[:255],
                        source=norm_src,
                        status=status,
                        raw_count=raw,
                        found_count=found,
                        error=str(error or "")[:1000],
                    )
                    .on_conflict_do_update(
                        index_elements=["task_id", "source", "query"],
                        set_={
                            "status": status,
                            "raw_count": raw,
                            "found_count": found,
                            "error": str(error or "")[:1000],
                            "updated_at": _now(),
                        },
                    )
                )
        except BaseException:  # noqa: BLE001
            pass

    async def record_query_stat(
        self, item: SearchQuery, *, raw_count: int, found_count: int, error: str = ""
    ) -> None:
        try:
            await self._record_query_stat(
                self.session, item, raw_count=raw_count, found_count=found_count, error=error
            )
        except BaseException:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- 免费召回阶段


async def _stage_contacts_search(
    client: Any,
    pool: CandidatePool,
    state: _RunState,
    primary_queries: Sequence[SearchQuery],
    short_queries: Sequence[SearchQuery],
) -> None:
    """1a) contacts.SearchRequest：原词优先，再跑扩展词与短词，并预留发现配额给后续免费源。"""

    # 预留消息搜索的份额。再留 1 个发现额度，避免 contacts 在极小预算下吃满整份配额。
    contacts_cap = max(len(state.config.keywords), int(state.discovery_rpc_cap * 0.55))
    contacts_cap = min(contacts_cap, state.discovery_rpc_cap - _message_search_cap(state) - 1)
    ran = 0
    combined: list[tuple[SearchQuery, str]] = [
        *((q, SearchSource.CONTACTS_SEARCH.value) for q in primary_queries),
        *((q, SearchSource.SHORT_QUERY.value) for q in short_queries),
    ]
    for idx, (item, source_tag) in enumerate(combined):
        if ran >= contacts_cap or state.flood_hit or state.discovery_budget_hit:
            break
        if not state.take_discovery_rpc():
            break
        ran += 1
        try:
            res = await client(functions.contacts.SearchRequest(q=item.query, limit=state.config.per_query))
        except BaseException as exc:  # noqa: BLE001
            state.metrics["query_errors"] += 1
            err = f"{type(exc).__name__}: {str(exc)[:160]}"
            await state.record_keyword(item.query, source_tag, status="error", raw=0, found=0, error=err)
            await state.record_query_stat(item, raw_count=0, found_count=0, error=err)
            if await state.handle_rpc_exc(exc):
                break
            continue

        chats = list(getattr(res, "chats", []) or [])
        found = 0
        for chat in chats:
            if pool.add_chat(chat, source=source_tag, query=item.query, keyword=item.keyword):
                found += 1
        state.metrics["queries_run"] += 1
        if source_tag == SearchSource.SHORT_QUERY.value:
            state.metrics["short_queries_run"] += 1
        await state.record_keyword(item.query, source_tag, status="ok", raw=len(chats), found=found)
        await state.record_query_stat(item, raw_count=len(chats), found_count=found)
        if idx < len(combined) - 1 and ran < contacts_cap:
            await sleep_human(0.8, 1.8, state.rng)


def _message_search_cap(state: _RunState) -> int:
    return min(10, max(1, state.discovery_rpc_cap // 4))


async def _stage_global_messages(
    client: Any,
    pool: CandidatePool,
    state: _RunState,
    queries: Sequence[SearchQuery],
) -> None:
    """1b) messages.SearchGlobalRequest：每条短语只取一页，优先覆盖更多不同短语。"""
    targets = queries[:_message_search_cap(state)]
    for q_idx, item in enumerate(targets):
        if state.flood_hit or not state.take_discovery_rpc():
            break
        try:
            res = await client(
                functions.messages.SearchGlobalRequest(
                    q=item.query,
                    filter=tl_types.InputMessagesFilterEmpty(),
                    min_date=None,
                    max_date=None,
                    offset_rate=0,
                    offset_peer=tl_types.InputPeerEmpty(),
                    offset_id=0,
                    limit=30,
                )
            )
        except BaseException as exc:  # noqa: BLE001
            state.metrics["query_errors"] += 1
            err = f"{type(exc).__name__}: {str(exc)[:160]}"
            await state.record_keyword(
                item.query, SearchSource.GLOBAL_MESSAGE_SEARCH.value, status="error", raw=0, found=0, error=err
            )
            if await state.handle_rpc_exc(exc):
                return
        else:
            chats = list(getattr(res, "chats", []) or [])
            hit_chat_ids = {
                peer_chat_id(getattr(msg, "peer_id", None)) for msg in (getattr(res, "messages", []) or [])
            }
            found = sum(pool.add_chat(
                chat,
                source=SearchSource.GLOBAL_MESSAGE_SEARCH.value,
                query=item.query,
                keyword=item.keyword,
                message_hit=getattr(chat, "id", None) in hit_chat_ids,
            ) for chat in chats)
            state.metrics["message_queries_run"] += 1
            await state.record_keyword(
                item.query, SearchSource.GLOBAL_MESSAGE_SEARCH.value, status="ok", raw=len(chats), found=found
            )
        if q_idx < len(targets) - 1:
            await sleep_human(0.8, 1.8, state.rng)


async def _stage_channel_posts(
    client: Any,
    pool: CandidatePool,
    state: _RunState,
    hashtags: Sequence[str],
    harvested_links: list[tuple[str, ExtractedLink, str]],
) -> None:
    """1c) 免费 channels.SearchPostsRequest(hashtag=tag, query=None, allow_paid_stars=None)。"""

    if not hasattr(functions, "channels") or not hasattr(functions.channels, "SearchPostsRequest"):
        return
    primary_kw = state.config.keywords[0] if state.config.keywords else ""
    for idx, tag in enumerate(hashtags):
        if state.flood_hit or state.discovery_budget_hit:
            break
        if not state.take_discovery_rpc():
            break
        try:
            # 严禁传 query 或 allow_paid_stars，只用免费 hashtag 检索
            res = await client(
                functions.channels.SearchPostsRequest(
                    hashtag=tag,
                    query=None,
                    offset_rate=0,
                    offset_peer=tl_types.InputPeerEmpty(),
                    offset_id=0,
                    limit=20,
                    allow_paid_stars=None,
                )
            )
        except BaseException as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {str(exc)[:160]}"
            await state.record_keyword(f"#{tag}", SearchSource.CHANNEL_POSTS.value, status="error", raw=0, found=0, error=err)
            if await state.handle_rpc_exc(exc):
                break
            continue

        chats = list(getattr(res, "chats", []) or [])
        msgs = list(getattr(res, "messages", []) or [])
        found = 0
        for chat in chats:
            if pool.add_chat(chat, source=SearchSource.CHANNEL_POSTS.value, query=f"#{tag}", keyword=primary_kw):
                found += 1
        texts = [str(getattr(m, "message", "") or "") for m in msgs if getattr(m, "message", None)]
        for link in extract_links(texts, limit=25):
            harvested_links.append((SearchSource.CHANNEL_POSTS.value, link, f"#{tag}"))
        state.metrics["channel_posts_run"] += 1
        await state.record_keyword(f"#{tag}", SearchSource.CHANNEL_POSTS.value, status="ok", raw=len(chats), found=found)
        if idx < len(hashtags) - 1:
            await sleep_human(0.8, 1.8, state.rng)


async def _stage_story_posts(
    client: Any,
    pool: CandidatePool,
    state: _RunState,
    hashtags: Sequence[str],
) -> None:
    """1d) 免费 stories.SearchPostsRequest(offset="", limit=20, hashtag=tag)。"""

    stories_ns = getattr(functions, "stories", None)
    request_cls = getattr(stories_ns, "SearchPostsRequest", None) if stories_ns is not None else None
    if request_cls is None:
        return
    primary_kw = state.config.keywords[0] if state.config.keywords else ""
    for idx, tag in enumerate(hashtags):
        if state.flood_hit or state.discovery_budget_hit:
            break
        if not state.take_discovery_rpc():
            break
        try:
            res = await client(request_cls(offset="", limit=20, hashtag=tag))
        except BaseException as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {str(exc)[:160]}"
            await state.record_keyword(f"#{tag}", SearchSource.STORY_POSTS.value, status="error", raw=0, found=0, error=err)
            if await state.handle_rpc_exc(exc):
                break
            continue

        chats = list(getattr(res, "chats", []) or [])
        found = 0
        for chat in chats:
            if pool.add_chat(chat, source=SearchSource.STORY_POSTS.value, query=f"#{tag}", keyword=primary_kw):
                found += 1
        state.metrics["story_posts_run"] += 1
        await state.record_keyword(f"#{tag}", SearchSource.STORY_POSTS.value, status="ok", raw=len(chats), found=found)
        if idx < len(hashtags) - 1:
            await sleep_human(0.8, 1.8, state.rng)


async def _stage_joined_groups(
    client: Any,
    session: Any,
    account: TgAccount,
    pool: CandidatePool,
    state: _RunState,
    harvested_links: list[tuple[str, ExtractedLink, str]],
    *,
    resolve_entity_fn: Callable[[Any, Any, Any], Awaitable[Any]],
) -> None:
    """1e) 已入群图谱：匹配同主题已加入的群，并从最近消息抽取外链（无 GetCommonChats）。"""

    if state.flood_hit or state.discovery_budget_hit:
        return
    try:
        rows = list(
            await session.scalars(
                select(Dialog)
                .where(
                    Dialog.account_id == account.id,
                    Dialog.channel == DialogChannel.user_account,
                    Dialog.kind == DialogKind.group,
                )
                .order_by(Dialog.member_count.desc().nulls_last(), Dialog.id)
                .limit(200)
            )
        )
    except BaseException:  # noqa: BLE001
        return

    match_terms = [*state.config.keywords, *_keyword_tokens(state.config.keywords, country=state.config.country)]
    matched = [
        dlg
        for dlg in rows
        if any(_contains(f"{dlg.title or ''} {dlg.username or ''}", term) for term in match_terms)
    ][:15]
    primary_kw = state.config.keywords[0] if state.config.keywords else ""
    entities: list[Any] = []
    for dlg in matched:
        if state.flood_hit or not state.take_discovery_rpc():
            break
        try:
            entity = await resolve_entity_fn(client, dlg, session)
        except BaseException as exc:  # noqa: BLE001
            if await state.handle_rpc_exc(exc):
                break
            continue
        if entity is None:
            continue
        if pool.add_chat(entity, source=SearchSource.JOINED_GROUP_GRAPH.value, keyword=primary_kw, joined=True):
            state.metrics["joined_found"] += 1
        entities.append(entity)

    for entity in entities[:3]:
        if state.flood_hit or not state.take_discovery_rpc():
            break
        texts: list[str] = []
        try:
            async for msg in client.iter_messages(entity, limit=40):
                text = getattr(msg, "message", "") or ""
                if text:
                    texts.append(text)
        except BaseException as exc:  # noqa: BLE001
            if await state.handle_rpc_exc(exc):
                break
            continue
        for link in extract_links(texts, limit=15):
            harvested_links.append((SearchSource.JOINED_GROUP_GRAPH.value, link, primary_kw))


# ---------------------------------------------------------------- 频道滚雪球阶段（固定顺序 A -> B -> C -> D）


async def _stage_channel_recommendations(
    client: Any,
    pool: CandidatePool,
    state: _RunState,
) -> None:
    """Step A（必须先于 linked_chat）：拉取种子频道的相似推荐，新频道直接并入 pool.channel_seeds。"""

    seeds = list(pool.channel_seeds.values())[:10]
    primary_kw = state.config.keywords[0] if state.config.keywords else ""
    for idx, seed in enumerate(seeds):
        if state.flood_hit or state.discovery_budget_hit:
            break
        if not state.take_discovery_rpc():
            break
        seed_id = int(getattr(seed, "id", 0) or 0)
        try:
            res = await client(functions.channels.GetChannelRecommendationsRequest(channel=seed))
        except BaseException as exc:  # noqa: BLE001
            if await state.handle_rpc_exc(exc):
                break
            continue
        for chat in list(getattr(res, "chats", []) or []):
            if pool.add_chat(
                chat,
                source=SearchSource.CHANNEL_RECOMMENDATION.value,
                keyword=primary_kw,
                evidence_extra={"seed_chat_id": seed_id} if seed_id else None,
            ):
                state.metrics["recommendations_found"] += 1
        if idx < len(seeds) - 1:
            await sleep_human(0.8, 1.6, state.rng)


async def _stage_harvest_channel_links(
    client: Any,
    pool: CandidatePool,
    state: _RunState,
    harvested_links: list[tuple[str, ExtractedLink, str]],
    *,
    http_client: Optional[httpx.AsyncClient] = None,
) -> None:
    """Step B：优先零 RPC 抓 `t.me/s/<username>` 提取频道外链；仅对 HTTP 无产出的种子回退 iter_messages。"""

    seeds = list(pool.channel_seeds.values())
    if not seeds:
        return
    primary_kw = state.config.keywords[0] if state.config.keywords else ""
    links_by_seed, stats = await harvest_tme_channel_links(
        seeds, max_channels=30, per_channel_limit=40, http_client=http_client
    )
    state.metrics["tme_errors"] += stats["tme_errors"]
    for _seed_id, links in links_by_seed.items():
        for link in links:
            harvested_links.append((SearchSource.CHANNEL_MESSAGE_LINK.value, link, primary_kw))

    # 仅对 HTTP 没拿到链接的种子回退 iter_messages（消耗 discovery RPC，最多 8 个）
    fallback_seeds = [
        seed
        for seed in seeds
        if int(getattr(seed, "id", 0) or 0) not in links_by_seed
    ][:8]
    for idx, seed in enumerate(fallback_seeds):
        if state.flood_hit or state.discovery_budget_hit:
            break
        if not state.take_discovery_rpc():
            break
        texts: list[str] = []
        try:
            async for msg in client.iter_messages(seed, limit=50):
                text = getattr(msg, "message", "") or ""
                if text:
                    texts.append(text)
        except BaseException as exc:  # noqa: BLE001
            if await state.handle_rpc_exc(exc):
                break
            continue
        self_username = str(getattr(seed, "username", "") or "").strip().casefold()
        for link in extract_links(texts, limit=25):
            if link.kind == "username" and self_username and link.value == self_username:
                continue
            harvested_links.append((SearchSource.CHANNEL_MESSAGE_LINK.value, link, primary_kw))
        if idx < len(fallback_seeds) - 1:
            await sleep_human(0.8, 1.5, state.rng)


async def _stage_expand_linked_chats(
    client: Any,
    pool: CandidatePool,
    state: _RunState,
    *,
    has_harvested_links: bool = False,
) -> None:
    """Step C：对频道种子（按规模/公开性优先）GetFullChannel 拆出 linked_chat 讨论组，并为外链解析与验活留预算。"""

    available = max(0, state.remaining_rpc - state.verify_reserve)
    if available <= 0:
        return
    seed_cap = min(25, max(1, available // 2)) if has_harvested_links else min(35, available)
    seeds = sorted(
        pool.channel_seeds.values(),
        key=lambda s: (int(getattr(s, "participants_count", 0) or 0), bool(getattr(s, "username", None))),
        reverse=True,
    )[:seed_cap]
    primary_kw = state.config.keywords[0] if state.config.keywords else ""
    for idx, seed in enumerate(seeds):
        if state.flood_hit or state.budget_hit:
            break
        if not state.take_rpc(reserve=state.verify_reserve):
            break
        seed_id = int(getattr(seed, "id", 0) or 0)
        try:
            full = await client(functions.channels.GetFullChannelRequest(channel=seed))
        except BaseException as exc:  # noqa: BLE001
            if await state.handle_rpc_exc(exc):
                break
            continue
        linked_id = int(getattr(getattr(full, "full_chat", None), "linked_chat_id", 0) or 0)
        if not linked_id:
            continue
        linked = next(
            (c for c in (getattr(full, "chats", []) or []) if int(getattr(c, "id", 0) or 0) == linked_id),
            None,
        )
        if linked is None:
            if not state.take_rpc(reserve=state.verify_reserve):
                continue
            try:
                linked = await client.get_entity(tl_types.PeerChannel(linked_id))
            except BaseException as exc:  # noqa: BLE001
                if await state.handle_rpc_exc(exc):
                    break
                continue
        if pool.add_chat(
            linked,
            source=SearchSource.LINKED_CHAT.value,
            keyword=primary_kw,
            evidence_extra={"seed_chat_id": seed_id} if seed_id else None,
        ):
            state.metrics["linked_found"] += 1
        if idx < len(seeds) - 1:
            await sleep_human(0.6, 1.2, state.rng)


async def _stage_resolve_links(
    client: Any,
    session: Any,
    account: TgAccount,
    pool: CandidatePool,
    state: _RunState,
    harvested_links: Sequence[tuple[str, ExtractedLink, str]],
    *,
    verify_link_fn: Callable[..., Awaitable[Optional[dict]]],
    http_client: Optional[httpx.AsyncClient] = None,
) -> None:
    """Step D：先零 RPC `t.me/<username>` 预筛（过滤死链和广播频道），再 ResolveUsername/CheckChatInvite。"""

    known_usernames = {
        str(getattr(c.chat, "username", "") or "").strip().lstrip("@").casefold()
        for c in pool.candidates.values()
        if getattr(c.chat, "username", None)
    }
    known_usernames.update(
        str(getattr(s, "username", "") or "").strip().lstrip("@").casefold()
        for s in pool.channel_seeds.values()
        if getattr(s, "username", None)
    )

    priority_map = {
        SearchSource.CANDIDATE_LINK.value: 0,
        SearchSource.JOINED_GROUP_GRAPH.value: 1,
    }
    prioritized_links = sorted(
        harvested_links,
        key=lambda item: priority_map.get(normalize_search_source(item[0]), 2),
    )

    deduped: list[tuple[str, ExtractedLink, str]] = []
    seen_keys: set[tuple[str, str]] = set()
    for src, link, query in prioritized_links:
        if link.kind == "username" and link.value.casefold() in known_usernames:
            continue
        key = (link.kind, link.value.casefold())
        if key in seen_keys:
            continue
        seen_keys.add(key)
        deduped.append((src, link, query))
        if len(deduped) >= 120:
            break

    if not deduped:
        return

    # 网页搜索已经给出直接 t.me 链接，不再抓 t.me 预览页；候选直接进 Telegram RPC 解析。
    web_source = SearchSource.EXTERNAL_WEB.value
    kept_pairs, skipped = await prescreen_tme_links(
        [link for src, link, _ in deduped if src != web_source], http_client=http_client
    )
    state.metrics["tme_skipped"] += skipped
    previews = {(link.kind, link.value.casefold()): data for link, data in kept_pairs}
    kept = [
        (src, link, query) for src, link, query in deduped
        if src == web_source or (link.kind, link.value.casefold()) in previews
    ]

    primary_kw = state.config.keywords[0] if state.config.keywords else ""
    for idx, (src, link, query) in enumerate(kept):
        pre_tme = previews.get((link.kind, link.value.casefold()))
        if state.flood_hit or not state.take_rpc(reserve=state.verify_reserve):
            reason = (
                "已预留 RPC 给候选验活，暂未解析该外链"
                if state.verify_reserve > 0 and state.remaining_rpc <= state.verify_reserve
                else "未在预算内完成实体验证"
            )
            pool.add_pending_link(link, source=src, query=query, reason=reason)
            continue

        def _on_chat(chat: Any, source_tag: str, seed_id: Optional[int]) -> None:
            inv = link.url if link.kind == "invite" else None
            pool.add_chat(
                chat,
                source=source_tag,
                query=query,
                keyword=primary_kw,
                invite_link=inv,
                evidence_extra={"link": link.url, **({"seed_chat_id": seed_id} if seed_id else {})},
            )
            cid = int(getattr(chat, "id", 0) or 0)
            if cid in pool.candidates and pre_tme:
                pool.candidates[cid].tme = pre_tme

        try:
            hit = await verify_link_fn(
                client,
                session,
                account,
                link,
                source=src,
                query=query,
                seed_chat_id=None,
                metrics=state.metrics,
                store_directly=False,
                on_chat=_on_chat,
                extra_raw={"batch_id": state.config.batch_id} if state.config.batch_id else None,
            )
            if hit:
                state.metrics["links_resolved"] += 1
        except BaseException as exc:  # noqa: BLE001
            if await state.handle_rpc_exc(exc):
                pool.add_pending_link(link, source=src, query=query, reason="触发限流未完成验证")
        if idx < len(kept) - 1 and not state.flood_hit:
            await sleep_human(0.5, 1.2, state.rng)


# ---------------------------------------------------------------- 轻量核验与落库阶段


async def _stage_verify_candidates(
    client: Any,
    session: Any,
    pool: CandidatePool,
    state: _RunState,
    *,
    http_client: Optional[httpx.AsyncClient] = None,
) -> None:
    """加载 7 天缓存、单遍 5 条消息验活（新群优先）、补全缺失 GetFullChannel 与 t.me 公开页。"""

    eligible_ids = pool.eligible_supergroup_ids(min_members=state.config.min_members)
    if not eligible_ids:
        return

    now_utc = _now()
    cache_cutoff = now_utc - timedelta(days=7)
    known_chat_ids: set[int] = set()
    try:
        rows = list(
            await session.scalars(
                select(GroupProfile).where(GroupProfile.tg_chat_id.in_(eligible_ids))
            )
        )
        for prof in rows:
            cid = int(getattr(prof, "tg_chat_id", 0) or 0)
            if not cid:
                continue
            known_chat_ids.add(cid)
            verified_at = getattr(prof, "last_verified_at", None)
            if verified_at is not None and verified_at.tzinfo is None:
                verified_at = verified_at.replace(tzinfo=timezone.utc)
            if (
                getattr(prof, "verification_status", None) == "full"
                and verified_at is not None
                and verified_at >= cache_cutoff
                and cid in pool.candidates
            ):
                pool.candidates[cid].cached = prof
    except BaseException:  # noqa: BLE001
        pass

    # 新群排在已知群之前，避免库里旧群吃满验活与 GetFullChannel 名额
    prioritized_ids = sorted(
        eligible_ids,
        key=lambda cid: (
            0 if cid in known_chat_ids else 1,
            pool.candidates[cid].message_hits,
            chat_members_of(pool.candidates[cid].chat, None, pool.candidates[cid].tme, pool.candidates[cid].cached) or 0,
        ),
        reverse=True,
    )

    # 3a) 单遍轻量验活（limit=5 条消息）
    if state.config.active_only:
        cutoff_7d = now_utc - timedelta(days=7)
        cutoff_90d = now_utc - timedelta(days=90)
        for idx, cid in enumerate(prioritized_ids[:40]):
            if state.flood_hit or not state.take_rpc():
                break
            cand = pool.candidates[cid]
            total_sampled = 0
            recent_7d = 0
            recent_90d = 0
            last_msg_at: Optional[datetime] = None
            try:
                async for msg in client.iter_messages(cand.chat, limit=5):
                    total_sampled += 1
                    msg_date = getattr(msg, "date", None)
                    if msg_date is not None:
                        aware = msg_date if msg_date.tzinfo else msg_date.replace(tzinfo=timezone.utc)
                        if aware >= cutoff_7d:
                            recent_7d += 1
                        if aware >= cutoff_90d:
                            recent_90d += 1
                        if last_msg_at is None or aware > last_msg_at:
                            last_msg_at = aware
            except BaseException as exc:  # noqa: BLE001
                if await state.handle_rpc_exc(exc):
                    break
                continue
            cand.activity = {
                "checked": True,
                "total_sampled": total_sampled,
                "recent_7d": recent_7d,
                "recent_90d": recent_90d,
                "last_message_days": (now_utc - last_msg_at).days if last_msg_at else None,
            }
            state.metrics["activity_checked"] += 1
            if idx < min(len(prioritized_ids), 40) - 1:
                await sleep_human(0.5, 1.2, state.rng)

    # 3b) 对未缓存且缺简介/成员数的超级群补拉 GetFullChannel
    need_full = [
        cid
        for cid in prioritized_ids
        if pool.candidates[cid].cached is None
        and pool.candidates[cid].full is None
        and (
            not (pool.candidates[cid].tme or {}).get("about")
            or chat_members_of(pool.candidates[cid].chat, None, pool.candidates[cid].tme) is None
        )
    ][:40]
    for idx, cid in enumerate(need_full):
        if state.flood_hit or not state.take_rpc():
            break
        cand = pool.candidates[cid]
        try:
            cand.full = await client(functions.channels.GetFullChannelRequest(channel=cand.chat))
            state.metrics["full_checked"] += 1
        except BaseException as exc:  # noqa: BLE001
            if await state.handle_rpc_exc(exc):
                break
            continue
        if idx < len(need_full) - 1:
            await sleep_human(0.5, 1.2, state.rng)

    # 3c) 仍缺简介或成员数的公开超级群，零 RPC 补抓 t.me/<username>
    need_tme = [
        cid
        for cid in prioritized_ids
        if pool.candidates[cid].full is None
        and (
            not getattr(pool.candidates[cid].cached, "about", "")
            or chat_members_of(
                pool.candidates[cid].chat, None, pool.candidates[cid].tme, pool.candidates[cid].cached
            )
            is None
        )
    ][:40]
    if need_tme:
        enriched, errors = await enrich_candidates_from_tme(
            pool.candidates, need_tme, http_client=http_client
        )
        state.metrics["tme_enriched"] += enriched
        state.metrics["tme_errors"] += errors


async def _stage_screen_and_persist(
    session: Any,
    account: TgAccount,
    task: Task,
    pool: CandidatePool,
    state: _RunState,
) -> None:
    """用 screen_discussion_group 筛选所有候选，在 savepoint 内写 GroupSearchMatch 与 GroupProfile。"""

    now_utc = _now()
    for chat_id, cand in pool.candidates.items():
        result = screen_discussion_group(cand, state.config)
        chat = cand.chat
        full_chat = getattr(cand.full, "full_chat", None) if cand.full is not None else None
        tme_info = cand.tme or {}
        cached = cand.cached

        if not result.is_supergroup:
            state.metrics["channels"] += 1
        elif result.send_permission == "restricted":
            state.metrics["readonly"] += 1
        elif (
            state.config.min_members > 0
            and result.member_count is not None
            and result.member_count < state.config.min_members
        ):
            state.metrics["dropped_members"] += 1

        title = str(getattr(chat, "title", "") or tme_info.get("title") or "").strip()
        username = str(getattr(chat, "username", "") or "").strip() or None
        about = str(
            (getattr(full_chat, "about", "") if full_chat is not None else "")
            or (getattr(cached, "about", "") if cached is not None else "")
            or tme_info.get("about")
            or ""
        ).strip()
        flags = verification_flags(chat, cand.full)
        if flags["verification_status"] == "entity_only" and cached is not None:
            flags["verification_status"] = "cached_full"
            if flags["linked_channel_id"] is None:
                flags["linked_channel_id"] = getattr(cached, "linked_channel_id", None)

        fields = profile_fields_from_entity(chat, cand.full)
        if title and not fields.get("title"):
            fields["title"] = title
        if about and not fields.get("about"):
            fields["about"] = about
        if result.member_count is not None and not fields.get("member_count"):
            fields["member_count"] = result.member_count
        inv = _candidate_invite_link(cand)
        if inv and not fields.get("invite_link"):
            fields["invite_link"] = inv

        primary_source = str(cand.sources[0] if cand.sources else SearchSource.CONTACTS_SEARCH.value)[:24]
        _, type_reason = discussion_verdict(chat)
        match_raw: dict[str, Any] = {
            **flags,
            "type_reason": type_reason,
            "message_hits": cand.message_hits,
            "source_counts": dict(cand.source_counts),
            "evidence": list(cand.evidence[:15]),
            "verification_tier": "tg_verified",
            "joined": cand.joined,
        }
        if about:
            match_raw["about"] = about[:2000]
        if inv:
            match_raw["invite_link"] = inv
        if result.country_source:
            match_raw["country_source"] = result.country_source
        if cand.activity:
            match_raw["activity"] = cand.activity
        if tme_info:
            match_raw["tme_preview"] = tme_info

        profile: Optional[GroupProfile] = None
        try:
            async with session.begin_nested():
                if result.status == "accepted":
                    profile = await upsert_profile(
                        session,
                        account_id=account.id,
                        tg_chat_id=chat_id,
                        source="precise_search",
                        touch_collected_at=False,
                        raw={
                            "precise": True,
                            "sources": list(cand.sources),
                            "source_counts": dict(cand.source_counts),
                            "query": cand.query,
                            "keyword": cand.keyword,
                            **({"activity": cand.activity} if cand.activity else {}),
                        },
                        **fields,
                        language=result.language,
                        country=result.country,
                        country_source=result.country_source,
                        topic=result.topic,
                        relevance_score=result.relevance_score,
                        send_permission=result.send_permission,
                        join_request=flags["join_request"],
                        linked_channel_id=flags["linked_channel_id"],
                        verification_status=flags["verification_status"],
                        last_verified_at=now_utc,
                        discovery_sources=list(cand.sources),
                        matched_keywords=list(result.matched_keywords),
                    )
                await session.execute(
                    pg_insert(GroupSearchMatch)
                    .values(
                        id=uuid.uuid4(),
                        task_id=task.id,
                        account_id=account.id,
                        profile_id=profile.id if profile is not None else None,
                        tg_chat_id=chat_id,
                        title=title[:255],
                        username=username,
                        member_count=result.member_count,
                        source=primary_source,
                        query=str(cand.query or "")[:255],
                        keywords=list(state.config.keywords),
                        relevance_score=result.relevance_score,
                        breakdown={},
                        matched_keywords=list(result.matched_keywords),
                        discovery_sources=list(cand.sources),
                        language=result.language,
                        country=result.country,
                        topic=result.topic,
                        status=result.status,
                        reasons=list(result.reasons),
                        raw=match_raw,
                    )
                    .on_conflict_do_update(
                        index_elements=["task_id", "tg_chat_id"],
                        set_={
                            "profile_id": profile.id if profile is not None else None,
                            "title": title[:255],
                            "username": username,
                            "member_count": result.member_count,
                            "source": primary_source,
                            "relevance_score": result.relevance_score,
                            "matched_keywords": list(result.matched_keywords),
                            "discovery_sources": list(cand.sources),
                            "status": result.status,
                            "reasons": list(result.reasons),
                            "raw": match_raw,
                            "updated_at": now_utc,
                        },
                    )
                )
        except BaseException as exc:  # noqa: BLE001
            state.metrics["persist_errors"] += 1
            logger.debug("精准检索落档失败 tg_chat_id=%s: %s", chat_id, exc)
            continue

        # 广播频道只算进 channels 种子统计，不重复计入 rejected（讨论组排除数）
        if result.is_supergroup or result.status != "rejected":
            state.metrics[result.status] += 1


# ---------------------------------------------------------------- 主入口


async def run_free_discussion_search(
    *,
    client: Any,
    session: Any,
    account: TgAccount,
    task: Task,
    payload: Mapping[str, Any],
    rng: random.Random,
    resolve_entity_fn: Callable[[Any, Any, Any], Awaitable[Any]],
    verify_link_fn: Callable[..., Awaitable[Optional[dict]]],
    report_progress_fn: Callable[..., Awaitable[None]],
    apply_status_fn: Callable[..., Awaitable[Any]],
    record_query_stat_fn: Callable[..., Awaitable[None]],
    failure_fn: Callable[..., TaskFailure],
    http_client: Optional[httpx.AsyncClient] = None,
) -> dict[str, Any]:
    """执行免费高召回讨论组检索完整流水线。"""

    config = SearchConfig.from_payload(payload)
    if not config.keywords:
        raise TaskFailure("找群任务缺少关键词", retryable=False)

    regions = [config.country] if config.country else []
    primary_queries = expand_queries(
        config.keywords, regions=regions, languages=config.languages, max_queries=60
    )
    message_queries = build_message_queries(config.keywords, regions=regions, languages=config.languages)
    primary_set = {q.query.casefold() for q in primary_queries}
    short_queries = [
        q
        for q in build_short_queries(
            config.keywords,
            regions=regions,
            languages=config.languages,
            limit=20,
            strict_topic=True,
        )
        if q.query.casefold() not in primary_set
    ]
    hashtags = build_hashtags(config.keywords, limit=8)
    manual_links = extract_links(config.candidate_links, limit=200)

    if config.shard_mode:
        primary_queries = shard_list(primary_queries, config.account_index, config.account_count)
        message_queries = shard_list(message_queries, config.account_index, config.account_count)
        short_queries = shard_list(short_queries, config.account_index, config.account_count)
        hashtags = shard_list(hashtags, config.account_index, config.account_count)
        manual_links = shard_list(manual_links, config.account_index, config.account_count)

    pool = CandidatePool()
    state = _RunState(
        config=config,
        session=session,
        account=account,
        task=task,
        rng=rng,
        apply_status=apply_status_fn,
        record_query_stat=record_query_stat_fn,
    )

    web_owner = config.account_index == 0 and int(getattr(task, "attempts", 1) or 1) == 1
    if config.shard_mode and not any((primary_queries, message_queries, short_queries, hashtags, manual_links)) and not web_owner:
        await report_progress_fn(
            session, task, stage="done", detail="当前分片无待执行查询", scanned=0, found=0, total=0
        )
        return {
            "mode": "precise",
            "keywords": config.keywords,
            "country": config.country,
            "languages": config.languages,
            "active_only": config.active_only,
            "candidates": 0,
            "accepted": 0,
            "needs_review": 0,
            "rejected": 0,
            "source_stats": {},
            "pending_candidates": [],
            "ai_notes": [],
            "metrics": state.metrics,
            "summary": "当前分片无待执行查询",
        }

    harvested_links: list[tuple[str, ExtractedLink, str]] = [
        (SearchSource.CANDIDATE_LINK.value, link, "") for link in manual_links
    ]

    try:
        # 阶段 1：免费多源召回
        await report_progress_fn(
            session, task, stage="searching", detail="正在执行免费多源召回", scanned=0, found=0, total=len(primary_queries)
        )
        await _stage_contacts_search(client, pool, state, primary_queries, short_queries)
        await _stage_global_messages(client, pool, state, message_queries)
        await _stage_channel_posts(client, pool, state, hashtags, harvested_links)
        await _stage_story_posts(client, pool, state, hashtags)
        await _stage_joined_groups(
            client, session, account, pool, state, harvested_links, resolve_entity_fn=resolve_entity_fn
        )

        # 阶段 2：频道滚雪球（固定顺序：A 推荐 -> B t.me/s/ 抓外链 -> C 拆 linked_chat -> D t.me 预筛 + 反查）
        await report_progress_fn(
            session,
            task,
            stage="expanding",
            detail=f"召回 {len(pool.candidates)} 个候选、{len(pool.channel_seeds)} 个频道种子，开始频道滚雪球",
            scanned=state.metrics["queries_run"],
            found=len(pool.candidates),
            total=max(len(primary_queries), 1),
        )
        await _stage_channel_recommendations(client, pool, state)
        await _stage_harvest_channel_links(client, pool, state, harvested_links, http_client=http_client)
        if web_owner:
            settings = get_settings()
            for result in await search_web_links(
                config.keywords,
                enabled=settings.external_search_enabled,
                provider=settings.external_search_engine_provider,
                api_key=settings.external_search_engine_api_key,
                base_url=settings.external_search_engine_base_url,
                http_client=http_client,
            ):
                source = result.source.value
                harvested_links.extend((source, link, result.query) for link in result.links)
                await state.record_keyword(
                    result.query, source, status="error" if result.error else "ok",
                    raw=result.raw_count, found=len(result.links), error=result.error,
                )
        await _stage_expand_linked_chats(
            client, pool, state, has_harvested_links=bool(harvested_links)
        )
        await _stage_resolve_links(
            client,
            session,
            account,
            pool,
            state,
            harvested_links,
            verify_link_fn=verify_link_fn,
            http_client=http_client,
        )

        # 阶段 3：轻量核验与统一筛选落库
        await report_progress_fn(
            session,
            task,
            stage="verifying",
            detail=f"共 {len(pool.candidates)} 个候选进入核验与活跃度校验",
            scanned=state.metrics["queries_run"],
            found=len(pool.candidates),
            total=max(len(primary_queries), 1),
        )
        await _stage_verify_candidates(client, session, pool, state, http_client=http_client)
        await _stage_screen_and_persist(session, account, task, pool, state)

        verified_usernames = {
            str(getattr(c.chat, "username", "") or "").strip().lstrip("@").casefold()
            for c in pool.candidates.values()
            if getattr(c.chat, "username", None)
        }
        filtered_pending = [
            item
            for item in pool.pending_links
            if not (item.get("kind") == "username" and str(item.get("value") or "").casefold() in verified_usernames)
        ]

        pool.source_stats.update(
            {
                "accepted": state.metrics["accepted"],
                "needs_review": state.metrics["needs_review"],
                "rejected": state.metrics["rejected"],
                "channels": state.metrics["channels"],
                "readonly": state.metrics["readonly"],
                "dropped_members": state.metrics["dropped_members"],
                "tme_skipped": state.metrics["tme_skipped"],
                "flood_stopped": 1 if state.flood_hit else 0,
                "flood_continues": state.flood_continues,
                "budget_stopped": 1 if state.budget_hit else 0,
                "rpc_used": state.metrics["rpc_used"],
                "unverified_pending": len(filtered_pending),
            }
        )

        flood_suffix = f"（触发 {state.flood_hit}s 限流已提前收敛）" if state.flood_hit else ""
        detail = (
            f"检索完成：{len(pool.candidates)} 个候选，保留 {state.metrics['accepted']} 个、"
            f"待确认 {state.metrics['needs_review']} 个、排除 {state.metrics['rejected']} 个{flood_suffix}"
        )
        await report_progress_fn(
            session,
            task,
            stage="done",
            detail=detail,
            scanned=state.metrics["queries_run"],
            found=state.metrics["accepted"],
            total=max(len(primary_queries), 1),
        )
    except TaskFailure:
        raise
    except BaseException as exc:  # noqa: BLE001
        await apply_status_fn(session, account, exc)
        raise failure_fn(exc, "找群失败") from exc

    return {
        "mode": "precise",
        "keywords": config.keywords,
        "country": config.country,
        "languages": config.languages,
        "active_only": config.active_only,
        "candidates": len(pool.candidates),
        "accepted": state.metrics["accepted"],
        "needs_review": state.metrics["needs_review"],
        "rejected": state.metrics["rejected"],
        "source_stats": dict(pool.source_stats),
        "pending_candidates": filtered_pending,
        "ai_notes": list(state.ai_notes),
        "metrics": dict(state.metrics),
        "summary": detail,
    }
