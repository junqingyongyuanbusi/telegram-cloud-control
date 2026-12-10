"""飞书群机器人每日发布总结：每天东八区 21:00 汇总当天发布/触达类批次并推送。

设计边界：
- 仅统计发布/触达类批次（素材群发、群发、加群群发、批量私信、吵群、拟人发言），不混入找群与运维任务；
- 显式按 `Asia/Shanghai`（可配 `FEISHU_DAILY_SUMMARY_TZ`）划分自然日 `00:00` 到截止时刻，不依赖宿主机时区；
- 后台循环每 30 秒检查一次：到达触发时刻且在宽限窗口（默认 60 分钟）内，用 Redis `SET NX` 占坑后发送；
  发送失败自动释放坑位以便下次重试，发送成功后保留 35 天去重记录；
- Webhook 地址优先读 `FEISHU_DAILY_SUMMARY_WEBHOOK_URL`，留空时自动复用 `FEISHU_BATCH_WEBHOOK_URL`；
- 管理员预览与手动测试发送默认不占用当日 21:00 的自动推送去重名额。
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from sqlalchemy import func, or_, select

from app.config import settings
from app.db import session_scope
from app.models import (
    TASK_TYPE_LABELS,
    AccountStatus,
    Dialog,
    GroupProfile,
    Task,
    TaskStatus,
    TaskType,
    TgAccount,
)
from app.redis_client import get_redis
from app.services.feishu_webhook import (
    _ABNORMAL_ACCOUNT_STATUSES,
    _TARGET_METRIC_TYPES,
    _TERMINAL,
    _UNAMBIGUOUS_LANG_COUNTRY,
    _chat_id_variants,
    _count,
    _country_label,
    _enum_val,
    _format_labels,
    _language_label,
    _ordered_labels,
    _parse_target_token,
    _task_planned_targets,
)

logger = logging.getLogger("app.feishu_daily_summary")

#: 纳入「每日发布总结」的发布/触达类任务类型
PUBLISH_TASK_TYPES: frozenset[str] = frozenset(
    {
        TaskType.material_send.value,
        TaskType.group_broadcast.value,
        TaskType.join_and_send.value,
        TaskType.bulk_pm.value,
        TaskType.storm_chat.value,
        TaskType.persona_chat.value,
    }
)
_PUBLISH_TASK_ENUMS: tuple[TaskType, ...] = tuple(TaskType(v) for v in sorted(PUBLISH_TASK_TYPES))

POLL_SECONDS = 30
SENT_TTL_SECONDS = 35 * 24 * 3600
_TIMEOUT = 8.0
_MAX_REGION_LINES = 5

_TZ_LABELS_ZH: dict[str, str] = {
    "Asia/Shanghai": "东八区",
    "Asia/Chongqing": "东八区",
    "Asia/Hong_Kong": "东八区",
    "Asia/Taipei": "东八区",
    "Asia/Singapore": "东八区",
    "Etc/GMT-8": "东八区",
}


@dataclass(slots=True)
class RegionStats:
    """单个国家/地区在当日发布中的聚合统计。"""

    code: str
    total: int = 0
    succeeded: int = 0
    failed: int = 0
    pending_approval: int = 0
    in_progress: int = 0
    cancelled: int = 0


@dataclass(slots=True)
class DailyAccountHealth:
    """当日总结用的账号健康概览（当前未归档号池 + 当日新增异常/归档折损）。"""

    normal: int = 0
    abnormal: int = 0
    today_abnormal: int = 0


@dataclass(slots=True)
class DailySummaryReport:
    """每日发布总结的结构化结果与最终推送文本。"""

    report_date: date
    tz_name: str
    window_start: datetime
    window_end: datetime
    batch_total: int = 0
    batches_completed: int = 0
    batches_in_progress: int = 0
    batches_cancelled: int = 0
    batches_by_type: dict[str, int] = field(default_factory=dict)
    target_total: int = 0
    succeeded: int = 0
    failed: int = 0
    pending_approval: int = 0
    in_progress_items: int = 0
    cancelled_items: int = 0
    unfinished: int = 0
    regions: list[str] = field(default_factory=list)
    languages: list[str] = field(default_factory=list)
    region_breakdown: list[RegionStats] = field(default_factory=list)
    health: DailyAccountHealth = field(default_factory=DailyAccountHealth)
    text: str = ""


@dataclass(slots=True)
class _GeoLookup:
    by_chat_id: dict[int, tuple[str, str]] = field(default_factory=dict)
    by_username: dict[str, tuple[str, str]] = field(default_factory=dict)
    by_invite_hash: dict[str, tuple[str, str]] = field(default_factory=dict)
    by_invite_link: dict[str, tuple[str, str]] = field(default_factory=dict)
    by_dialog_id: dict[uuid.UUID, tuple[str, str]] = field(default_factory=dict)

    def lookup_token(self, raw: Any) -> tuple[str, str]:
        if raw is None:
            return "", ""
        chat_ids: set[int] = set()
        usernames: set[str] = set()
        invite_hashes: set[str] = set()
        invite_links: set[str] = set()
        dialog_ids: set[uuid.UUID] = set()
        _parse_target_token(
            raw,
            chat_ids=chat_ids,
            usernames=usernames,
            invite_hashes=invite_hashes,
            invite_links=invite_links,
            dialog_ids=dialog_ids,
        )
        for did in dialog_ids:
            if did in self.by_dialog_id:
                return self.by_dialog_id[did]
        for cid in chat_ids:
            if cid in self.by_chat_id:
                return self.by_chat_id[cid]
        for uname in usernames:
            if uname in self.by_username:
                return self.by_username[uname]
        for h in invite_hashes:
            if h in self.by_invite_hash:
                return self.by_invite_hash[h]
        for link in invite_links:
            if link in self.by_invite_link:
                return self.by_invite_link[link]
        return "", ""


def sent_key(report_date: date | str) -> str:
    day = report_date.isoformat() if isinstance(report_date, date) else str(report_date)
    return f"feishu:daily_summary:sent:{day}"


def resolve_webhook_url() -> str:
    """每日总结优先走专用 webhook；未配置时自动复用批次完成通知 webhook。"""
    dedicated = (settings.feishu_daily_summary_webhook_url or "").strip()
    if dedicated:
        return dedicated
    return (settings.feishu_batch_webhook_url or "").strip()


def resolve_tz(tz_name: Optional[str] = None) -> tuple[ZoneInfo, str]:
    name = (tz_name or settings.feishu_daily_summary_tz or "Asia/Shanghai").strip() or "Asia/Shanghai"
    try:
        return ZoneInfo(name), name
    except ZoneInfoNotFoundError:
        logger.warning("无效时区 %r，回退到 Asia/Shanghai", name)
        return ZoneInfo("Asia/Shanghai"), "Asia/Shanghai"


def parse_summary_time(time_str: Optional[str] = None) -> tuple[int, int]:
    raw = (time_str or settings.feishu_daily_summary_time or "21:00").strip()
    hour_s, sep, minute_s = raw.partition(":")
    if not sep:
        return 21, 0
    try:
        hour, minute = int(hour_s), int(minute_s)
    except ValueError:
        return 21, 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return 21, 0
    return hour, minute


def _tz_label(tz_name: str) -> str:
    return _TZ_LABELS_ZH.get(tz_name, tz_name)


def _format_percent(succeeded: int, total: int) -> str:
    if total <= 0:
        return "0%"
    pct = succeeded * 100.0 / total
    rounded = round(pct, 1)
    if rounded == int(rounded):
        return f"{int(rounded)}%"
    return f"{rounded:.1f}%"


def _clean_country(raw: Any) -> str:
    text = str(raw or "").strip().upper()
    return text if text else ""


def _clean_lang(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    if not text or text == "unknown":
        return ""
    return text


def _pick_first_country(mapping: dict[str, Any]) -> str:
    for key in ("country", "target_country", "region"):
        val = mapping.get(key)
        if isinstance(val, str):
            code = _clean_country(val)
            if code:
                return code
        elif isinstance(val, list):
            for entry in val:
                code = _clean_country(entry)
                if code:
                    return code
    return ""


def _pick_first_lang(mapping: dict[str, Any]) -> str:
    for key in ("language", "target_language", "lang"):
        val = mapping.get(key)
        if isinstance(val, str):
            code = _clean_lang(val)
            if code:
                return code
        elif isinstance(val, list):
            for entry in val:
                code = _clean_lang(entry)
                if code:
                    return code
    return ""


async def _build_geo_lookup(session: Any, tasks: Iterable[Task]) -> _GeoLookup:
    """一次批量查询当日所有发布任务涉及群的 GroupProfile 国家/语言映射。"""
    lookup = _GeoLookup()
    chat_ids: set[int] = set()
    usernames: set[str] = set()
    invite_hashes: set[str] = set()
    invite_links: set[str] = set()
    dialog_ids: set[uuid.UUID] = set()

    for task in tasks:
        if getattr(task, "dialog_id", None) is not None:
            dialog_ids.add(task.dialog_id)
        payload = task.payload if isinstance(getattr(task, "payload", None), dict) else {}
        result = task.result if isinstance(getattr(task, "result", None), dict) else {}
        for key in ("targets", "groups"):
            seq = payload.get(key)
            if isinstance(seq, list):
                for raw in seq:
                    _parse_target_token(
                        raw,
                        chat_ids=chat_ids,
                        usernames=usernames,
                        invite_hashes=invite_hashes,
                        invite_links=invite_links,
                        dialog_ids=dialog_ids,
                    )
        for key in ("target_group", "group", "target", "dialog_id"):
            _parse_target_token(
                payload.get(key),
                chat_ids=chat_ids,
                usernames=usernames,
                invite_hashes=invite_hashes,
                invite_links=invite_links,
                dialog_ids=dialog_ids,
            )
        res_list = result.get("results")
        if isinstance(res_list, list):
            for item in res_list:
                if not isinstance(item, dict):
                    continue
                for key in ("tg_chat_id", "chat_id", "target", "dialog_id"):
                    _parse_target_token(
                        item.get(key),
                        chat_ids=chat_ids,
                        usernames=usernames,
                        invite_hashes=invite_hashes,
                        invite_links=invite_links,
                        dialog_ids=dialog_ids,
                    )

    dialog_to_chat: dict[uuid.UUID, int] = {}
    if dialog_ids:
        dialog_rows = (
            await session.execute(
                select(Dialog.id, Dialog.tg_chat_id).where(Dialog.id.in_(dialog_ids))
            )
        ).all()
        for did, tg_cid in dialog_rows:
            if tg_cid is not None:
                cid = int(tg_cid)
                dialog_to_chat[did] = cid
                chat_ids.update(_chat_id_variants(cid))

    conditions = []
    if chat_ids:
        conditions.append(GroupProfile.tg_chat_id.in_(chat_ids))
    if usernames:
        conditions.append(func.lower(GroupProfile.username).in_(usernames))
    if invite_links:
        conditions.append(func.lower(GroupProfile.invite_link).in_(invite_links))
    for h in list(invite_hashes)[:50]:
        escaped = h.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        conditions.append(GroupProfile.invite_link.ilike(f"%{escaped}%", escape="\\"))
    if not conditions:
        return lookup

    rows = (
        await session.execute(
            select(
                GroupProfile.tg_chat_id,
                GroupProfile.username,
                GroupProfile.invite_link,
                GroupProfile.country,
                GroupProfile.language,
            ).where(or_(*conditions))
        )
    ).all()

    def _merge(existing: tuple[str, str] | None, country: str, lang: str) -> tuple[str, str]:
        if not existing:
            return country, lang
        return existing[0] or country, existing[1] or lang

    for tg_cid, uname, ilink, country_raw, lang_raw in rows:
        country = _clean_country(country_raw)
        lang = _clean_lang(lang_raw)
        if not country and lang in _UNAMBIGUOUS_LANG_COUNTRY:
            country = _UNAMBIGUOUS_LANG_COUNTRY[lang]
        if not country and not lang:
            continue
        if tg_cid is not None:
            for variant in _chat_id_variants(int(tg_cid)):
                lookup.by_chat_id[variant] = _merge(lookup.by_chat_id.get(variant), country, lang)
        if uname:
            u = str(uname).strip().lstrip("@").lower()
            if u:
                lookup.by_username[u] = _merge(lookup.by_username.get(u), country, lang)
        if ilink:
            lk = str(ilink).strip().lower()
            if lk:
                lookup.by_invite_link[lk] = _merge(lookup.by_invite_link.get(lk), country, lang)
                parsed_hashes: set[str] = set()
                _parse_target_token(
                    ilink,
                    chat_ids=set(),
                    usernames=set(),
                    invite_hashes=parsed_hashes,
                    invite_links=set(),
                    dialog_ids=set(),
                )
                for h in parsed_hashes:
                    lookup.by_invite_hash[h] = _merge(lookup.by_invite_hash.get(h), country, lang)

    for did, cid in dialog_to_chat.items():
        for variant in _chat_id_variants(cid):
            if variant in lookup.by_chat_id:
                lookup.by_dialog_id[did] = lookup.by_chat_id[variant]
                break

    return lookup


def _resolve_geo(
    *,
    item: Optional[dict[str, Any]] = None,
    payload: Optional[dict[str, Any]] = None,
    result: Optional[dict[str, Any]] = None,
    dialog_id: Optional[uuid.UUID] = None,
    target_token: Any = None,
    lookup: Optional[_GeoLookup] = None,
) -> tuple[str, str]:
    country = ""
    lang = ""
    if item:
        country = _pick_first_country(item)
        lang = _pick_first_lang(item)
    if lookup is not None and (not country or not lang):
        candidates: list[Any] = []
        if item:
            for key in ("tg_chat_id", "chat_id", "dialog_id", "target"):
                if item.get(key) is not None:
                    candidates.append(item.get(key))
        if target_token is not None:
            candidates.append(target_token)
        if dialog_id is not None:
            candidates.append(dialog_id)
        if payload:
            for key in ("target_group", "group", "target", "dialog_id"):
                if payload.get(key) is not None:
                    candidates.append(payload.get(key))
        for token in candidates:
            lc, ll = lookup.lookup_token(token)
            if not country and lc:
                country = lc
            if not lang and ll:
                lang = ll
            if country and lang:
                break
    if result and (not country or not lang):
        if not country:
            country = _pick_first_country(result)
        if not lang:
            lang = _pick_first_lang(result)
    if payload and (not country or not lang):
        if not country:
            country = _pick_first_country(payload)
        if not lang:
            lang = _pick_first_lang(payload)
    if not country and lang in _UNAMBIGUOUS_LANG_COUNTRY:
        country = _UNAMBIGUOUS_LANG_COUNTRY[lang]
    return country, lang


def _region_bucket(buckets: dict[str, RegionStats], country_code: str) -> RegionStats:
    key = country_code or ""
    bucket = buckets.get(key)
    if bucket is None:
        bucket = RegionStats(code=key)
        buckets[key] = bucket
    return bucket


def _add_outcome(
    bucket: RegionStats,
    *,
    succeeded: int = 0,
    failed: int = 0,
    pending_approval: int = 0,
    in_progress: int = 0,
    cancelled: int = 0,
    extra_total: int = 0,
) -> None:
    bucket.succeeded += succeeded
    bucket.failed += failed
    bucket.pending_approval += pending_approval
    bucket.in_progress += in_progress
    bucket.cancelled += cancelled
    bucket.total += succeeded + failed + pending_approval + in_progress + cancelled + extra_total


def _normalize_target_key(raw: Any) -> str:
    if raw is None:
        return ""
    text = str(raw).strip()
    if text.startswith("@"):
        return text[1:].lower()
    return text.lower()


def _aggregate_batch(
    batch_tasks: list[Task],
    *,
    lookup: Optional[_GeoLookup],
    region_buckets: dict[str, RegionStats],
    country_counts: Counter[str],
    language_counts: Counter[str],
) -> tuple[str, str]:
    """聚合单个发布批次的结果，返回 (task_type_value, batch_status)。

    batch_status 取值：'completed' | 'in_progress' | 'cancelled'
    """
    task_type = _enum_val(batch_tasks[0].type)
    handed_off_parent_ids: set[str] = set()
    for task in batch_tasks:
        payload = task.payload if isinstance(getattr(task, "payload", None), dict) else {}
        parent_id = str(payload.get("handoff_from_task_id") or "").strip()
        if parent_id:
            handed_off_parent_ids.add(parent_id)

    def _is_handed_off_parent(task: Task) -> bool:
        result = task.result if isinstance(getattr(task, "result", None), dict) else {}
        tid = str(getattr(task, "id", "") or "")
        return (bool(tid) and tid in handed_off_parent_ids) or bool(result.get("handoff_task_id"))

    has_active = any(task.status not in _TERMINAL for task in batch_tasks)
    batch_succeeded = 0
    batch_cancelled_tasks = 0

    for task in batch_tasks:
        payload = task.payload if isinstance(getattr(task, "payload", None), dict) else {}
        result = task.result if isinstance(getattr(task, "result", None), dict) else {}
        handed_off = _is_handed_off_parent(task)
        if task.status == TaskStatus.cancelled:
            batch_cancelled_tasks += 1

        if task_type not in _TARGET_METRIC_TYPES:
            # group_broadcast：一条任务对应一个群目标；接力父任务不计终态，由子任务承接
            if handed_off:
                continue
            country, lang = _resolve_geo(
                payload=payload,
                result=result,
                dialog_id=getattr(task, "dialog_id", None),
                lookup=lookup,
            )
            if country:
                country_counts[country] += 1
            if lang:
                language_counts[lang] += 1
            bucket = _region_bucket(region_buckets, country)
            if task.status == TaskStatus.completed:
                _add_outcome(bucket, succeeded=1)
                batch_succeeded += 1
            elif task.status == TaskStatus.failed:
                _add_outcome(bucket, failed=1)
            elif task.status == TaskStatus.cancelled:
                _add_outcome(bucket, cancelled=1)
            else:
                _add_outcome(bucket, in_progress=1)
            continue

        # 多目标发布类型（material_send / join_and_send / bulk_pm / storm_chat / persona_chat）
        res_list = result.get("results") if isinstance(result.get("results"), list) else []
        processed_keys: set[str] = set()
        res_ok = 0
        res_fail = 0
        res_pending = 0

        for item in res_list:
            if not isinstance(item, dict):
                continue
            key = _normalize_target_key(item.get("target") or item.get("tg_chat_id"))
            if key:
                processed_keys.add(key)
            country, lang = _resolve_geo(
                item=item,
                payload=payload,
                result=result,
                dialog_id=getattr(task, "dialog_id", None),
                lookup=lookup,
            )
            if country:
                country_counts[country] += 1
            if lang:
                language_counts[lang] += 1
            bucket = _region_bucket(region_buckets, country)
            if item.get("sent") or item.get("ok"):
                _add_outcome(bucket, succeeded=1)
                res_ok += 1
                batch_succeeded += 1
            elif item.get("pending_approval"):
                _add_outcome(bucket, pending_approval=1)
                res_pending += 1
            elif item.get("error"):
                _add_outcome(bucket, failed=1)
                res_fail += 1
            else:
                # 兼容旧结构：仅有结果条目未标注失败时视为已处理失败或跳过
                _add_outcome(bucket, failed=1)
                res_fail += 1

        # 汇总字段与 results 列表存在差额时（如 storm_chat / persona_chat 或简化结果），按任务默认地区补齐
        if task_type in ("material_send", "bulk_pm"):
            t_ok = _count(result, "sent")
            t_fail = _count(result, "failed")
            t_pending = _count(result, "pending_approval")
        elif task_type == "join_and_send":
            t_ok = _count(result, "sent")
            t_pending = _count(result, "pending_approval")
            t_fail = _count(result, "failed") if "failed" in result else res_fail
        else:  # storm_chat / persona_chat
            t_ok = _count(result, "sent")
            t_fail = _count(result, "failed")
            t_pending = 0

        delta_ok = max(0, t_ok - res_ok)
        delta_fail = max(0, t_fail - res_fail)
        delta_pending = max(0, t_pending - res_pending)
        if delta_ok or delta_fail or delta_pending:
            country, lang = _resolve_geo(
                payload=payload,
                result=result,
                dialog_id=getattr(task, "dialog_id", None),
                lookup=lookup,
            )
            delta_total = delta_ok + delta_fail + delta_pending
            if country:
                country_counts[country] += delta_total
            if lang:
                language_counts[lang] += delta_total
            bucket = _region_bucket(region_buckets, country)
            _add_outcome(
                bucket,
                succeeded=delta_ok,
                failed=delta_fail,
                pending_approval=delta_pending,
            )
            batch_succeeded += delta_ok

        effective_ok = max(t_ok, res_ok)
        effective_fail = max(t_fail, res_fail)
        effective_pending = max(t_pending, res_pending)
        processed_count = effective_ok + effective_fail + effective_pending

        if handed_off:
            continue

        t_planned = _task_planned_targets(task_type, payload, result)
        if t_planned == 0:
            t_planned = processed_count
            if t_planned == 0 and task.status in (TaskStatus.failed, TaskStatus.cancelled):
                t_planned = 1
        unprocessed = max(0, t_planned - processed_count)
        if unprocessed <= 0:
            continue

        # 尽量从 payload["targets"] 里找出尚未处理的原目标，精确归到对应地区
        raw_targets = payload.get("targets") if isinstance(payload.get("targets"), list) else []
        remaining_tokens: list[Any] = []
        if raw_targets:
            used = set(processed_keys)
            for raw in raw_targets:
                k = _normalize_target_key(raw)
                if k and k in used:
                    used.remove(k)
                    continue
                remaining_tokens.append(raw)
            remaining_tokens = remaining_tokens[:unprocessed]

        if len(remaining_tokens) < unprocessed:
            remaining_tokens.extend([None] * (unprocessed - len(remaining_tokens)))

        for token in remaining_tokens:
            country, lang = _resolve_geo(
                payload=payload,
                result=result,
                dialog_id=getattr(task, "dialog_id", None),
                target_token=token,
                lookup=lookup,
            )
            if country:
                country_counts[country] += 1
            if lang:
                language_counts[lang] += 1
            bucket = _region_bucket(region_buckets, country)
            if task.status == TaskStatus.failed:
                _add_outcome(bucket, failed=1)
            elif task.status == TaskStatus.cancelled or bool(result.get("cancelled")):
                _add_outcome(bucket, cancelled=1)
            elif task.status not in _TERMINAL:
                _add_outcome(bucket, in_progress=1)
            else:
                _add_outcome(bucket, extra_total=1)

    if has_active:
        batch_status = "in_progress"
    elif batch_succeeded == 0 and (
        batch_cancelled_tasks == len(batch_tasks)
        or all(
            task.status == TaskStatus.cancelled
            or (isinstance(task.result, dict) and bool(task.result.get("cancelled")))
            for task in batch_tasks
        )
    ):
        batch_status = "cancelled"
    else:
        batch_status = "completed"

    return task_type, batch_status


async def _query_daily_account_health(
    session: Any,
    *,
    day_start_utc: datetime,
    window_end_utc: datetime,
    publish_account_ids: set[Any],
) -> DailyAccountHealth:
    """统计当前活跃号池健康度 + 当日新增异常/归档折损账号数。"""
    rows = (
        await session.execute(
            select(TgAccount.status, func.count())
            .where(TgAccount.archived_at.is_(None))
            .group_by(TgAccount.status)
        )
    ).all()
    normal = 0
    abnormal = 0
    for status, cnt in rows:
        val = _enum_val(status)
        n = int(cnt or 0)
        if val == AccountStatus.healthy.value:
            normal += n
        elif val in _ABNORMAL_ACCOUNT_STATUSES:
            abnormal += n

    abnormal_enum_values = tuple(AccountStatus(v) for v in sorted(_ABNORMAL_ACCOUNT_STATUSES))
    today_conds = [
        (TgAccount.archived_at >= day_start_utc) & (TgAccount.archived_at < window_end_utc),
        (
            TgAccount.archived_at.is_(None)
            & TgAccount.status.in_(abnormal_enum_values)
            & (TgAccount.updated_at >= day_start_utc)
            & (TgAccount.updated_at < window_end_utc)
        ),
    ]
    if publish_account_ids:
        today_conds.append(
            TgAccount.id.in_(publish_account_ids)
            & (TgAccount.archived_at.is_not(None) | TgAccount.status.in_(abnormal_enum_values))
        )

    today_abnormal = int(
        (
            await session.scalar(
                select(func.count(func.distinct(TgAccount.id))).where(or_(*today_conds))
            )
        )
        or 0
    )
    return DailyAccountHealth(normal=normal, abnormal=abnormal, today_abnormal=today_abnormal)


def _format_region_line(label: str, stats: RegionStats) -> str:
    notes: list[str] = []
    if stats.failed:
        notes.append(f"失败 {stats.failed}")
    if stats.pending_approval:
        notes.append(f"待审批 {stats.pending_approval}")
    if stats.in_progress:
        notes.append(f"进行中 {stats.in_progress}")
    if stats.cancelled:
        notes.append(f"已取消 {stats.cancelled}")
    line = f"· {label}：{stats.succeeded}/{stats.total}"
    if notes:
        line += f"（{' · '.join(notes)}）"
    return line


def render_daily_summary(report: DailySummaryReport) -> str:
    """按审批定稿的精简纯文本模板渲染每日发布总结。"""
    tz, tz_name = resolve_tz(report.tz_name)
    local_end = report.window_end.astimezone(tz)
    date_label = report.report_date.strftime("%Y年%m月%d日")
    end_hhmm = local_end.strftime("%H:%M")
    if local_end.date() > report.report_date:
        end_hhmm = "24:00"

    lines = [
        f"【每日发布总结 · {date_label}】",
        f"统计时段：00:00 – {end_hhmm}（{_tz_label(tz_name)}）",
    ]

    pool_total = report.health.normal + report.health.abnormal
    if pool_total > 0:
        health_rate = round(report.health.normal * 100 / pool_total)
        delta_note = (
            f"今日新增异常 {report.health.today_abnormal} 个"
            if report.health.today_abnormal
            else "今日无新增异常"
        )
        health_line = (
            f"账号健康：{health_rate}% · 正常 {report.health.normal} 个 · "
            f"不正常 {report.health.abnormal} 个（{delta_note}）"
        )
    else:
        health_line = "账号健康：— · 正常 0 个 · 不正常 0 个"

    if report.batch_total <= 0:
        lines.append("今日暂无发布任务")
        lines.append(health_line)
        return "\n".join(lines)

    status_parts = [
        f"已完成 {report.batches_completed}",
        f"进行中 {report.batches_in_progress}",
    ]
    if report.batches_cancelled:
        status_parts.append(f"已取消 {report.batches_cancelled}")

    type_parts = [
        f"{TASK_TYPE_LABELS.get(t, t)} {cnt} 批"
        for t, cnt in sorted(report.batches_by_type.items(), key=lambda pair: -pair[1])
        if cnt > 0
    ]
    batch_line = f"发布批次：共 {report.batch_total} 批（{' · '.join(status_parts)}）"
    if type_parts:
        batch_line += f"· {'、'.join(type_parts)}"
    lines.append(batch_line)

    rate = _format_percent(report.succeeded, report.target_total)
    summary_line = (
        f"发布汇总：目标 {report.target_total} 个 · "
        f"成功 {report.succeeded}（{rate}）· 失败 {report.failed}"
    )
    if report.pending_approval:
        summary_line += f" · 待审批 {report.pending_approval}"
    lines.append(summary_line)

    lines.append(
        f"覆盖范围：{_format_labels(report.regions)} · 语言：{_format_labels(report.languages)}"
    )

    known_regions = [r for r in report.region_breakdown if r.code and r.total > 0]
    unknown_regions = [r for r in report.region_breakdown if not r.code and r.total > 0]
    if known_regions:
        lines.append("分地区：")
        known_regions.sort(key=lambda r: (-r.total, -r.succeeded, _country_label(r.code)))
        top_regions = known_regions[:_MAX_REGION_LINES]
        overflow_known = known_regions[_MAX_REGION_LINES:]
        for item in top_regions:
            lines.append(_format_region_line(_country_label(item.code), item))
        if overflow_known:
            other = RegionStats(code="OTHER")
            for item in overflow_known:
                other.total += item.total
                other.succeeded += item.succeeded
                other.failed += item.failed
                other.pending_approval += item.pending_approval
                other.in_progress += item.in_progress
                other.cancelled += item.cancelled
            lines.append(_format_region_line("其他地区", other))
        if unknown_regions:
            unlabeled = RegionStats(code="")
            for item in unknown_regions:
                unlabeled.total += item.total
                unlabeled.succeeded += item.succeeded
                unlabeled.failed += item.failed
                unlabeled.pending_approval += item.pending_approval
                unlabeled.in_progress += item.in_progress
                unlabeled.cancelled += item.cancelled
            lines.append(_format_region_line("未标注地区", unlabeled))

    lines.append(health_line)

    remaining_line = f"当日剩余：{report.unfinished} 未完成"
    remaining_notes: list[str] = []
    if report.pending_approval:
        remaining_notes.append(f"含待审批 {report.pending_approval}")
    if report.in_progress_items:
        remaining_notes.append(f"进行中 {report.in_progress_items}")
    if report.cancelled_items:
        remaining_notes.append(f"已取消 {report.cancelled_items}")
    if remaining_notes:
        remaining_line += f"（{' · '.join(remaining_notes)}）"
    lines.append(remaining_line)

    return "\n".join(lines)


def build_report_from_tasks(
    tasks: list[Task],
    *,
    report_date: date,
    tz_name: str,
    window_start: datetime,
    window_end: datetime,
    health: DailyAccountHealth,
    lookup: Optional[_GeoLookup] = None,
) -> DailySummaryReport:
    """纯内存汇总（方便单元测试与数据库查询复用同一套口径）。"""
    batches: dict[str, list[Task]] = {}
    for task in tasks:
        if _enum_val(task.type) not in PUBLISH_TASK_TYPES:
            continue
        payload = task.payload if isinstance(getattr(task, "payload", None), dict) else {}
        bid = str(payload.get("batch_id") or "").strip()
        if not bid:
            continue
        batches.setdefault(bid, []).append(task)

    region_buckets: dict[str, RegionStats] = {}
    country_counts: Counter[str] = Counter()
    language_counts: Counter[str] = Counter()
    batches_by_type: Counter[str] = Counter()
    batches_completed = 0
    batches_in_progress = 0
    batches_cancelled = 0

    for batch_tasks in batches.values():
        task_type, bstatus = _aggregate_batch(
            batch_tasks,
            lookup=lookup,
            region_buckets=region_buckets,
            country_counts=country_counts,
            language_counts=language_counts,
        )
        batches_by_type[task_type] += 1
        if bstatus == "in_progress":
            batches_in_progress += 1
        elif bstatus == "cancelled":
            batches_cancelled += 1
        else:
            batches_completed += 1

    region_list = list(region_buckets.values())
    target_total = sum(r.total for r in region_list)
    succeeded = sum(r.succeeded for r in region_list)
    failed = sum(r.failed for r in region_list)
    pending_approval = sum(r.pending_approval for r in region_list)
    in_progress_items = sum(r.in_progress for r in region_list)
    cancelled_items = sum(r.cancelled for r in region_list)
    unfinished = max(0, target_total - succeeded)

    report = DailySummaryReport(
        report_date=report_date,
        tz_name=tz_name,
        window_start=window_start,
        window_end=window_end,
        batch_total=len(batches),
        batches_completed=batches_completed,
        batches_in_progress=batches_in_progress,
        batches_cancelled=batches_cancelled,
        batches_by_type=dict(batches_by_type),
        target_total=target_total,
        succeeded=succeeded,
        failed=failed,
        pending_approval=pending_approval,
        in_progress_items=in_progress_items,
        cancelled_items=cancelled_items,
        unfinished=unfinished,
        regions=_ordered_labels(country_counts, _country_label),
        languages=_ordered_labels(language_counts, _language_label),
        region_breakdown=region_list,
        health=health,
    )
    report.text = render_daily_summary(report)
    return report


def _compute_window(
    *,
    target_date: Optional[date] = None,
    now_utc: Optional[datetime] = None,
    tz_name: Optional[str] = None,
) -> tuple[date, str, datetime, datetime]:
    tz, resolved_tz_name = resolve_tz(tz_name)
    now = now_utc or datetime.now(timezone.utc)
    local_now = now.astimezone(tz)
    day = target_date or local_now.date()
    day_start_local = datetime(day.year, day.month, day.day, 0, 0, 0, tzinfo=tz)
    if target_date is None or day == local_now.date():
        window_end_local = local_now
    else:
        # 历史日期按配置触发时刻（默认 21:00）截止；若设为 00:00 则取整天
        hour, minute = parse_summary_time()
        window_end_local = datetime(day.year, day.month, day.day, hour, minute, 0, tzinfo=tz)
    return (
        day,
        resolved_tz_name,
        day_start_local.astimezone(timezone.utc),
        window_end_local.astimezone(timezone.utc),
    )


async def generate_daily_summary(
    session: Any,
    *,
    target_date: Optional[date] = None,
    now_utc: Optional[datetime] = None,
    tz_name: Optional[str] = None,
) -> DailySummaryReport:
    """从数据库聚合指定日期的每日发布总结（纯只读，不发消息）。"""
    day, resolved_tz_name, day_start_utc, window_end_utc = _compute_window(
        target_date=target_date,
        now_utc=now_utc,
        tz_name=tz_name,
    )
    scan_start = day_start_utc - timedelta(days=1)
    batch_id_col = Task.payload["batch_id"].astext

    batch_rows = (
        await session.execute(
            select(batch_id_col.label("bid"), func.min(Task.created_at).label("first_created"))
            .where(
                batch_id_col.is_not(None),
                Task.created_at >= scan_start,
                Task.type.in_(_PUBLISH_TASK_ENUMS),
            )
            .group_by(batch_id_col)
            .having(
                func.min(Task.created_at) >= day_start_utc,
                func.min(Task.created_at) < window_end_utc,
            )
            .order_by(func.min(Task.created_at), batch_id_col)
        )
    ).all()
    batch_ids = [str(row[0]) for row in batch_rows if row[0]]

    tasks: list[Task] = []
    if batch_ids:
        tasks = list(
            (
                await session.scalars(
                    select(Task)
                    .where(
                        batch_id_col.in_(batch_ids),
                        Task.type.in_(_PUBLISH_TASK_ENUMS),
                    )
                    .order_by(Task.created_at)
                )
            ).all()
        )

    publish_account_ids = {task.account_id for task in tasks if task.account_id is not None}
    lookup = await _build_geo_lookup(session, tasks) if tasks else _GeoLookup()
    health = await _query_daily_account_health(
        session,
        day_start_utc=day_start_utc,
        window_end_utc=window_end_utc,
        publish_account_ids=publish_account_ids,
    )
    return build_report_from_tasks(
        tasks,
        report_date=day,
        tz_name=resolved_tz_name,
        window_start=day_start_utc,
        window_end=window_end_utc,
        health=health,
        lookup=lookup,
    )


async def _post_feishu_text(url: str, text_body: str) -> None:
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        resp = await client.post(url, json={"msg_type": "text", "content": {"text": text_body}})
        resp.raise_for_status()
        data = resp.json()
    code = data.get("code", data.get("StatusCode"))
    if code not in (0, None):
        raise RuntimeError(f"code={code} msg={data.get('msg') or data.get('StatusMessage')}")


async def is_sent_for_date(report_date: date) -> bool:
    try:
        return bool(await get_redis().exists(sent_key(report_date)))
    except Exception:  # noqa: BLE001
        return False


async def send_daily_summary(
    *,
    target_date: Optional[date] = None,
    now_utc: Optional[datetime] = None,
    claim_dedupe: bool = False,
) -> tuple[bool, DailySummaryReport]:
    """生成并推送每日发布总结。

    - 定时自动触发时 `claim_dedupe=True`：用 Redis `SET NX` 按天去重；若推送失败会释放坑位以便重试；
    - 管理员手动测试时默认 `claim_dedupe=False`：直接发送，不占用当日 21:00 的自动定时名额。
    """
    async with session_scope() as session:
        report = await generate_daily_summary(session, target_date=target_date, now_utc=now_utc)

    url = resolve_webhook_url()
    if not url:
        logger.info("未配置飞书 webhook，跳过每日发布总结推送 date=%s", report.report_date)
        return False, report

    key = sent_key(report.report_date)
    claimed = False
    if claim_dedupe:
        try:
            claimed = bool(await get_redis().set(key, "1", nx=True, ex=SENT_TTL_SECONDS))
        except Exception:  # noqa: BLE001
            logger.warning("每日发布总结去重读取失败，跳过本轮避免重复发送 date=%s", report.report_date, exc_info=True)
            return False, report
        if not claimed:
            return False, report

    try:
        await _post_feishu_text(url, report.text)
    except Exception:  # noqa: BLE001
        if claim_dedupe and claimed:
            try:
                await get_redis().delete(key)
            except Exception:  # noqa: BLE001
                pass
        logger.warning("每日发布总结发送失败 date=%s", report.report_date, exc_info=True)
        return False, report

    logger.info(
        "每日发布总结已发送 date=%s batches=%s targets=%s succeeded=%s dedupe=%s",
        report.report_date,
        report.batch_total,
        report.target_total,
        report.succeeded,
        claim_dedupe,
    )
    return True, report


def should_trigger_now(now_utc: datetime) -> Optional[date]:
    """判断当前时刻是否落在「触发时刻 ~ 触发时刻 + 宽限分钟」窗口内（兼容跨午夜配置）。"""
    if not settings.feishu_daily_summary_enabled or not resolve_webhook_url():
        return None
    tz, _ = resolve_tz()
    local_now = now_utc.astimezone(tz)
    hour, minute = parse_summary_time()
    grace = timedelta(minutes=max(1, int(settings.feishu_daily_summary_grace_minutes or 60)))
    for day_offset in (0, -1):
        day = local_now.date() + timedelta(days=day_offset)
        trigger_at = datetime(day.year, day.month, day.day, hour, minute, 0, tzinfo=tz)
        if trigger_at <= local_now < trigger_at + grace:
            return day
    return None


async def tick(now_utc: Optional[datetime] = None) -> bool:
    """单次轮询检查：在触发窗口内且当日尚未发送时推送一次。"""
    now = now_utc or datetime.now(timezone.utc)
    due_date = should_trigger_now(now)
    if due_date is None:
        return False
    if await is_sent_for_date(due_date):
        return False
    sent, _ = await send_daily_summary(target_date=due_date, now_utc=now, claim_dedupe=True)
    return sent


async def daily_summary_loop() -> None:
    """常驻 API 进程的每日发布总结调度循环（默认东八区 21:00，含重启补发宽限窗口）。"""
    logger.info(
        "每日发布总结调度已启动 enabled=%s time=%s tz=%s grace=%sm webhook=%s",
        settings.feishu_daily_summary_enabled,
        settings.feishu_daily_summary_time,
        settings.feishu_daily_summary_tz,
        settings.feishu_daily_summary_grace_minutes,
        bool(resolve_webhook_url()),
    )
    while True:
        try:
            await tick()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("每日发布总结调度轮询异常")
        await asyncio.sleep(POLL_SECONDS)


async def _cli_main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="飞书每日发布总结 CLI（预览或手动推送）")
    parser.add_argument("--date", dest="date_str", help="统计日期 YYYY-MM-DD（默认东八区今天）")
    parser.add_argument("--send", action="store_true", help="真正推送到飞书（默认仅打印预览）")
    parser.add_argument("--mark-sent", action="store_true", help="配合 --send 写入当日去重锁")
    args = parser.parse_args(argv)

    target_date = date.fromisoformat(args.date_str) if args.date_str else None
    if args.send:
        sent, report = await send_daily_summary(
            target_date=target_date,
            claim_dedupe=bool(args.mark_sent),
        )
        print(report.text)
        print(f"\n[sent={sent} date={report.report_date}]")
        return 0 if sent else 1

    async with session_scope() as session:
        report = await generate_daily_summary(session, target_date=target_date)
    print(report.text)
    return 0


__all__ = [
    "DailyAccountHealth",
    "DailySummaryReport",
    "PUBLISH_TASK_TYPES",
    "RegionStats",
    "build_report_from_tasks",
    "daily_summary_loop",
    "generate_daily_summary",
    "is_sent_for_date",
    "parse_summary_time",
    "render_daily_summary",
    "resolve_tz",
    "resolve_webhook_url",
    "send_daily_summary",
    "sent_key",
    "should_trigger_now",
    "tick",
]


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_cli_main()))
