"""飞书群机器人 webhook：批次跑完后推一条精简汇总。

边界：
- 只在「批次内所有任务都到终态」时发一次；Redis SET NX 去重 7 天，和批次取消标志同寿命；
- best-effort：任何失败只记日志，绝不冒泡到任务收尾流程；
- 没配 webhook 地址时整个功能静默关闭。
"""

from __future__ import annotations

import logging
import re
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

import httpx
from sqlalchemy import func, or_, select, text

from app.config import settings
from app.db import session_scope
from app.models import (
    TASK_TYPE_LABELS,
    AccountStatus,
    Dialog,
    GroupProfile,
    GroupSearchMatch,
    Task,
    TaskStatus,
    TgAccount,
)
from app.redis_client import get_redis

logger = logging.getLogger(__name__)

NOTIFY_TTL_SECONDS = 7 * 24 * 3600
_TIMEOUT = 6.0
_TERMINAL = {TaskStatus.completed, TaskStatus.failed, TaskStatus.cancelled}
_ABNORMAL_ACCOUNT_STATUSES = frozenset(
    {
        AccountStatus.frozen.value,
        AccountStatus.limited.value,
        AccountStatus.invalid.value,
        AccountStatus.dead.value,
        AccountStatus.needs_code.value,
    }
)

#: ISO-2 国家/地区码 → 中文展示名
COUNTRY_NAMES_ZH: dict[str, str] = {
    "VN": "越南",
    "TH": "泰国",
    "ID": "印尼",
    "MY": "马来西亚",
    "SG": "新加坡",
    "PH": "菲律宾",
    "IN": "印度",
    "PK": "巴基斯坦",
    "BD": "孟加拉",
    "MM": "缅甸",
    "KH": "柬埔寨",
    "LA": "老挝",
    "LK": "斯里兰卡",
    "CN": "中国",
    "TW": "台湾",
    "HK": "香港",
    "MO": "澳门",
    "JP": "日本",
    "KR": "韩国",
    "US": "美国",
    "CA": "加拿大",
    "GB": "英国",
    "DE": "德国",
    "FR": "法国",
    "IT": "意大利",
    "ES": "西班牙",
    "PT": "葡萄牙",
    "NL": "荷兰",
    "RU": "俄罗斯",
    "UA": "乌克兰",
    "TR": "土耳其",
    "UZ": "乌兹别克斯坦",
    "AE": "阿联酋",
    "SA": "沙特",
    "EG": "埃及",
    "NG": "尼日利亚",
    "ZA": "南非",
    "KE": "肯尼亚",
    "SO": "索马里",
    "BR": "巴西",
    "MX": "墨西哥",
    "AR": "阿根廷",
    "CO": "哥伦比亚",
    "CL": "智利",
    "PE": "秘鲁",
    "AU": "澳洲",
    "NZ": "新西兰",
}

#: ISO-639-1 语言码 → 中文展示名
LANGUAGE_NAMES_ZH: dict[str, str] = {
    "en": "英语",
    "zh": "中文",
    "vi": "越南语",
    "th": "泰语",
    "id": "印尼语",
    "ms": "马来语",
    "tl": "菲律宾语",
    "hi": "印地语",
    "te": "泰卢固语",
    "ja": "日语",
    "ko": "韩语",
    "ar": "阿拉伯语",
    "ru": "俄语",
    "es": "西班牙语",
    "pt": "葡萄牙语",
    "fr": "法语",
    "de": "德语",
    "it": "意大利语",
    "tr": "土耳其语",
    "km": "高棉语",
    "my": "缅甸语",
    "si": "僧伽罗语",
    "uz": "乌兹别克语",
    "so": "索马里语",
    "uk": "乌克兰语",
    "nl": "荷兰语",
}

#: 单一主归属国家/地区的语言先验（仅在群档案缺国家字段时作兜底；排除跨多国的 en/zh/ar/es/fr/de）
_UNAMBIGUOUS_LANG_COUNTRY: dict[str, str] = {
    "vi": "VN",
    "th": "TH",
    "id": "ID",
    "ms": "MY",
    "tl": "PH",
    "ja": "JP",
    "ko": "KR",
    "ru": "RU",
    "pt": "BR",
    "hi": "IN",
    "te": "IN",
    "km": "KH",
    "my": "MM",
    "si": "LK",
    "uz": "UZ",
    "so": "SO",
}

#: 按目标数口径统计的批次类型（其余类型按任务数口径统计）
_TARGET_METRIC_TYPES = frozenset(
    {
        "material_send",
        "bulk_pm",
        "join_and_send",
        "join_group",
        "leave_group",
        "force_add_member",
        "screen_groups",
        "inspect_groups",
        "storm_chat",
        "persona_chat",
    }
)

_INT_RE = re.compile(r"^-?\d+$")


@dataclass(slots=True)
class AccountHealthSummary:
    """账号健康汇总：全号池（未归档）正常/不正常数 + 本批异常数。"""

    normal: int = 0
    abnormal: int = 0
    batch_abnormal: int = 0


@dataclass(slots=True)
class BatchOutcome:
    """单个批次的目标、成功、失败、未完成与补充亮点计数。"""

    target_total: int = 0
    succeeded: int = 0
    failed: int = 0
    unfinished: int = 0
    pending_approval: int = 0
    cancelled_items: int = 0
    accepted_groups: int = 0
    review_groups: int = 0
    usable_groups: int = 0


def notify_key(batch_id: uuid.UUID | str) -> str:
    return f"campaign:batch:notified:{batch_id}"


def _enum_val(value: Any) -> str:
    return value.value if hasattr(value, "value") else str(value or "")


def _count(result: dict[str, Any], *keys: str) -> int:
    """结果里第一个存在的计数键；不同任务类型的字段名不一样。"""
    for key in keys:
        value = result.get(key)
        if isinstance(value, (int, float)):
            return int(value)
    return 0


def _duration(start: Optional[datetime], end: Optional[datetime]) -> str:
    if not start or not end:
        return ""
    seconds = max(0, int((end - start).total_seconds()))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}小时{minutes}分"
    if minutes:
        return f"{minutes}分{secs}秒"
    return f"{secs}秒"


def _time_line(started: Optional[datetime], finished: Optional[datetime]) -> str:
    if not started:
        return "时间：—"
    local_start = started.astimezone()
    text_out = f"时间：{local_start.strftime('%Y年%m月%d日 %H:%M')} 开始"
    duration = _duration(started, finished)
    if duration:
        text_out += f" · 持续 {duration}"
    return text_out


def _country_label(code: str) -> str:
    clean = str(code or "").strip()
    if not clean:
        return ""
    upper = clean.upper()
    return COUNTRY_NAMES_ZH.get(upper, upper)


def _language_label(code: str) -> str:
    clean = str(code or "").strip()
    if not clean or clean.lower() == "unknown":
        return ""
    lower = clean.lower()
    return LANGUAGE_NAMES_ZH.get(lower, lower)


def _format_labels(items: list[str], *, limit: int = 5) -> str:
    if not items:
        return "未标注"
    if len(items) <= limit:
        return "、".join(items)
    return f"{'、'.join(items[:limit])} 等 {len(items)} 个"


def _ordered_labels(counter: Counter[str], formatter) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    # Python sorted 为稳定排序：按频次降序，同频次保留原始顺序（如主语言在前）
    for key, _ in sorted(counter.items(), key=lambda pair: -pair[1]):
        label = formatter(key)
        if label and label not in seen:
            seen.add(label)
            ordered.append(label)
    return ordered


def _chat_id_variants(raw_id: int) -> set[int]:
    """Telegram 群 id 的正/负/-100 形态集合，确保能对齐 group_profiles.tg_chat_id。"""
    variants = {raw_id}
    raw_str = str(raw_id)
    if raw_str.startswith("-100") and len(raw_str) > 4:
        variants.add(int(raw_str[4:]))
    elif raw_id < 0:
        variants.add(abs(raw_id))
    return variants


def _parse_target_token(
    raw: Any,
    *,
    chat_ids: set[int],
    usernames: set[str],
    invite_hashes: set[str],
    invite_links: set[str],
    dialog_ids: set[uuid.UUID],
) -> None:
    if raw is None:
        return
    if isinstance(raw, int):
        chat_ids.update(_chat_id_variants(raw))
        return
    token = str(raw).strip()
    if not token:
        return
    if _INT_RE.match(token):
        chat_ids.update(_chat_id_variants(int(token)))
        return
    try:
        dialog_ids.add(uuid.UUID(token))
        return
    except ValueError:
        pass
    cleaned = token.rstrip("/")
    if "joinchat/" in cleaned or "+" in cleaned:
        invite_links.add(cleaned)
        part = cleaned.rsplit("joinchat/", 1)[1] if "joinchat/" in cleaned else cleaned.rsplit("+", 1)[1]
        invite_hash = part.split("?")[0].split("/")[0].strip()
        if invite_hash:
            invite_hashes.add(invite_hash)
        return
    stripped = cleaned
    for prefix in ("https://", "http://"):
        if stripped.lower().startswith(prefix):
            stripped = stripped[len(prefix) :]
    if stripped.lower().startswith("t.me/"):
        stripped = stripped[5:]
    username = stripped.split("?")[0].split("/")[-1].strip().lstrip("@")
    if username and not username.startswith("+"):
        usernames.add(username.lower())


def _extract_inline_geo(tasks: Iterable[Task]) -> tuple[Counter[str], Counter[str]]:
    """不查库，仅从任务 payload / result 里提取已带的国家与语言码。"""
    countries: Counter[str] = Counter()
    languages: Counter[str] = Counter()

    def _add_country(value: Any) -> None:
        if isinstance(value, str):
            code = value.strip().upper()
            if code:
                countries[code] += 1
        elif isinstance(value, (list, tuple, set)):
            for item in value:
                _add_country(item)

    def _add_language(value: Any) -> None:
        if isinstance(value, str):
            code = value.strip().lower()
            if code and code != "unknown":
                languages[code] += 1
        elif isinstance(value, (list, tuple, set)):
            for item in value:
                _add_language(item)

    for task in tasks:
        payload = task.payload if isinstance(getattr(task, "payload", None), dict) else {}
        result = task.result if isinstance(getattr(task, "result", None), dict) else {}

        # payload 与 result 同名字段（如 search_groups）只取一份，避免重复计数
        country_val = result.get("country") or payload.get("country")
        _add_country(country_val)
        _add_country(result.get("countries") or payload.get("countries"))

        lang_val = result.get("language") or payload.get("language")
        _add_language(lang_val)
        _add_language(result.get("languages") or payload.get("languages"))

        rows = result.get("results")
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                _add_country(row.get("country"))
                _add_language(row.get("language"))

    return countries, languages


def _apply_language_country_fallback(
    countries: Counter[str], languages: Counter[str]
) -> None:
    """当完全没有明确国家/地区时，用单一主归属语言补地区（如 th→TH、vi→VN）。"""
    if countries or not languages:
        return
    for lang, count in languages.items():
        inferred = _UNAMBIGUOUS_LANG_COUNTRY.get(lang)
        if inferred:
            countries[inferred] += count


async def _resolve_geo_from_db(
    session: Any,
    tasks: list[Task],
) -> tuple[list[str], list[str]]:
    """结合任务字段、群档案（group_profiles）和检索匹配记录解析覆盖地区与语言。"""
    countries, languages = _extract_inline_geo(tasks)

    chat_ids: set[int] = set()
    usernames: set[str] = set()
    invite_hashes: set[str] = set()
    invite_links: set[str] = set()
    dialog_ids: set[uuid.UUID] = set()
    profile_ids: set[uuid.UUID] = set()

    for task in tasks:
        payload = task.payload if isinstance(getattr(task, "payload", None), dict) else {}
        result = task.result if isinstance(getattr(task, "result", None), dict) else {}

        for key in ("targets", "groups", "links"):
            raw_list = payload.get(key)
            if isinstance(raw_list, list):
                for item in raw_list:
                    _parse_target_token(
                        item,
                        chat_ids=chat_ids,
                        usernames=usernames,
                        invite_hashes=invite_hashes,
                        invite_links=invite_links,
                        dialog_ids=dialog_ids,
                    )
        for key in ("target_group", "target", "group", "dialog_id"):
            _parse_target_token(
                payload.get(key),
                chat_ids=chat_ids,
                usernames=usernames,
                invite_hashes=invite_hashes,
                invite_links=invite_links,
                dialog_ids=dialog_ids,
            )
        if result.get("tg_chat_id") is not None:
            _parse_target_token(
                result.get("tg_chat_id"),
                chat_ids=chat_ids,
                usernames=usernames,
                invite_hashes=invite_hashes,
                invite_links=invite_links,
                dialog_ids=dialog_ids,
            )
        raw_profile_id = result.get("profile_id") or payload.get("profile_id")
        if raw_profile_id:
            try:
                profile_ids.add(uuid.UUID(str(raw_profile_id)))
            except ValueError:
                pass
        rows = result.get("results")
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                if row.get("tg_chat_id") is not None:
                    _parse_target_token(
                        row.get("tg_chat_id"),
                        chat_ids=chat_ids,
                        usernames=usernames,
                        invite_hashes=invite_hashes,
                        invite_links=invite_links,
                        dialog_ids=dialog_ids,
                    )
                if row.get("target"):
                    _parse_target_token(
                        row.get("target"),
                        chat_ids=chat_ids,
                        usernames=usernames,
                        invite_hashes=invite_hashes,
                        invite_links=invite_links,
                        dialog_ids=dialog_ids,
                    )

    if dialog_ids:
        dialog_chats = (
            await session.scalars(select(Dialog.tg_chat_id).where(Dialog.id.in_(dialog_ids)))
        ).all()
        for cid in dialog_chats:
            if cid is not None:
                chat_ids.update(_chat_id_variants(int(cid)))

    profile_clauses = []
    if chat_ids:
        profile_clauses.append(GroupProfile.tg_chat_id.in_(chat_ids))
    if usernames:
        profile_clauses.append(func.lower(GroupProfile.username).in_(usernames))
    if profile_ids:
        profile_clauses.append(GroupProfile.id.in_(profile_ids))
    if invite_links:
        profile_clauses.append(GroupProfile.invite_link.in_(invite_links))
    for h in list(invite_hashes)[:50]:
        escaped = h.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        profile_clauses.append(GroupProfile.invite_link.ilike(f"%{escaped}%", escape="\\"))

    if profile_clauses:
        rows = (
            await session.execute(
                select(GroupProfile.tg_chat_id, GroupProfile.country, GroupProfile.language).where(
                    or_(*profile_clauses)
                )
            )
        ).all()
        # 同群被多个号各自建档时按 tg_chat_id 去重，避免频次失真
        per_chat_country: dict[int, str] = {}
        per_chat_lang: dict[int, str] = {}
        for tg_chat_id, country, language in rows:
            cid = int(tg_chat_id)
            c = str(country or "").strip().upper()
            l = str(language or "").strip().lower()
            if c and cid not in per_chat_country:
                per_chat_country[cid] = c
            if l and l != "unknown" and cid not in per_chat_lang:
                per_chat_lang[cid] = l
        for cid, l in per_chat_lang.items():
            languages[l] += 1
            if cid not in per_chat_country:
                inferred = _UNAMBIGUOUS_LANG_COUNTRY.get(l)
                if inferred:
                    per_chat_country[cid] = inferred
        for c in per_chat_country.values():
            countries[c] += 1

    # 全局找群（没指定目标国家/语言）时，从实际命中的讨论组记录补全覆盖地区和语言
    task_type = _enum_val(tasks[0].type) if tasks else ""
    if task_type == "search_groups" and (not countries or not languages):
        task_ids = [task.id for task in tasks if getattr(task, "id", None) is not None]
        if task_ids:
            match_rows = (
                await session.execute(
                    select(
                        GroupSearchMatch.tg_chat_id,
                        GroupSearchMatch.country,
                        GroupSearchMatch.language,
                    ).where(
                        GroupSearchMatch.task_id.in_(task_ids),
                        GroupSearchMatch.status.in_(("accepted", "needs_review")),
                    )
                )
            ).all()
            seen_c: dict[int, str] = {}
            seen_l: dict[int, str] = {}
            for tg_chat_id, country, language in match_rows:
                cid = int(tg_chat_id)
                c = str(country or "").strip().upper()
                l = str(language or "").strip().lower()
                if c and cid not in seen_c:
                    seen_c[cid] = c
                if l and l != "unknown" and cid not in seen_l:
                    seen_l[cid] = l
            if not countries:
                for c in seen_c.values():
                    countries[c] += 1
            if not languages:
                for l in seen_l.values():
                    languages[l] += 1

    _apply_language_country_fallback(countries, languages)
    return (
        _ordered_labels(countries, _country_label),
        _ordered_labels(languages, _language_label),
    )


async def _today_batch_seq(
    session: Any,
    batch_id: uuid.UUID | str,
    batch_started: datetime,
) -> int:
    """计算本批次在当天（本机时区）已发起批次里的序号，从 1 开始。"""
    local_tz = datetime.now().astimezone().tzinfo
    local_started = batch_started.astimezone(local_tz)
    day_start = local_started.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(
        timezone.utc
    )
    scan_start = day_start - timedelta(days=1)
    count = await session.scalar(
        text(
            "SELECT count(*) FROM ("
            "  SELECT payload->>'batch_id' AS bid "
            "  FROM tasks "
            "  WHERE payload ? 'batch_id' AND created_at >= :scan_start "
            "  GROUP BY 1 "
            "  HAVING min(created_at) >= :day_start "
            "    AND (min(created_at) < :batch_started "
            "         OR (min(created_at) = :batch_started AND payload->>'batch_id' <= :batch_id))"
            ") AS today_batches"
        ),
        {
            "scan_start": scan_start,
            "day_start": day_start,
            "batch_started": batch_started,
            "batch_id": str(batch_id),
        },
    )
    return max(1, int(count or 1))


async def _query_account_health(
    session: Any,
    batch_accounts: dict[Any, TgAccount],
) -> AccountHealthSummary:
    """查询全号池（未归档）正常/不正常账号数，以及本批参与账号中的异常数。"""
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

    batch_abnormal = sum(
        1
        for acc in batch_accounts.values()
        if getattr(acc, "archived_at", None) is not None
        or _enum_val(getattr(acc, "status", "")) in _ABNORMAL_ACCOUNT_STATUSES
    )
    return AccountHealthSummary(
        normal=normal,
        abnormal=abnormal,
        batch_abnormal=batch_abnormal,
    )


def _health_from_accounts(accounts: dict[Any, TgAccount]) -> AccountHealthSummary:
    normal = 0
    abnormal = 0
    for acc in accounts.values():
        val = _enum_val(getattr(acc, "status", ""))
        if getattr(acc, "archived_at", None) is not None or val in _ABNORMAL_ACCOUNT_STATUSES:
            abnormal += 1
        elif val == AccountStatus.healthy.value:
            normal += 1
    return AccountHealthSummary(normal=normal, abnormal=abnormal, batch_abnormal=abnormal)


def _task_planned_targets(task_type: str, payload: dict[str, Any], result: dict[str, Any]) -> int:
    if task_type in (
        "material_send",
        "bulk_pm",
        "join_and_send",
        "join_group",
        "leave_group",
        "screen_groups",
    ):
        targets = payload.get("targets")
        if isinstance(targets, list) and targets:
            return len(targets)
        if payload.get("target_group") or payload.get("target"):
            return 1
        return _count(result, "total", "targets")
    if task_type == "inspect_groups":
        links = payload.get("links") or payload.get("targets")
        if isinstance(links, list) and links:
            return len(links)
        return _count(result, "total", "targets")
    if task_type == "force_add_member":
        members = payload.get("members")
        groups = payload.get("groups") or ([payload["group"]] if payload.get("group") else [])
        if isinstance(members, list) and members:
            return len(members) * max(1, len(groups) if isinstance(groups, list) else 1)
        return _count(result, "total", "targets")
    if task_type in ("storm_chat", "persona_chat"):
        rounds = int(payload.get("rounds") or 0)
        if rounds > 0:
            return rounds
        return _count(result, "rounds") or 1
    return 1


def _summarize_outcomes(tasks: list[Task]) -> BatchOutcome:
    """按任务类型汇总目标数、成功数、失败数与未完成数（避免自动接力子任务重复计目标）。"""
    out = BatchOutcome()
    if not tasks:
        return out

    task_type = _enum_val(tasks[0].type)
    handed_off_parent_ids: set[str] = set()
    for task in tasks:
        payload = task.payload if isinstance(getattr(task, "payload", None), dict) else {}
        parent_id = str(payload.get("handoff_from_task_id") or "").strip()
        if parent_id:
            handed_off_parent_ids.add(parent_id)

    def _is_root(task: Task) -> bool:
        payload = task.payload if isinstance(getattr(task, "payload", None), dict) else {}
        return not str(payload.get("handoff_from_task_id") or "").strip()

    def _is_handed_off_parent(task: Task) -> bool:
        result = task.result if isinstance(getattr(task, "result", None), dict) else {}
        tid = str(getattr(task, "id", "") or "")
        return (bool(tid) and tid in handed_off_parent_ids) or bool(result.get("handoff_task_id"))

    if task_type not in _TARGET_METRIC_TYPES:
        for task in tasks:
            result = task.result if isinstance(getattr(task, "result", None), dict) else {}
            if _is_root(task):
                out.target_total += 1
            if task.status == TaskStatus.completed:
                out.succeeded += 1
            elif not _is_handed_off_parent(task):
                if task.status == TaskStatus.failed:
                    out.failed += 1
                elif task.status == TaskStatus.cancelled:
                    out.cancelled_items += 1
            if task_type == "search_groups":
                out.accepted_groups += _count(result, "accepted")
                out.review_groups += _count(result, "needs_review")
        out.target_total = max(out.target_total, out.succeeded)
        out.unfinished = max(0, out.target_total - out.succeeded)
        return out

    for task in tasks:
        payload = task.payload if isinstance(getattr(task, "payload", None), dict) else {}
        result = task.result if isinstance(getattr(task, "result", None), dict) else {}
        res_list = result.get("results") if isinstance(result.get("results"), list) else []

        t_ok = 0
        t_fail = 0
        t_pending = 0
        if task_type in ("material_send", "bulk_pm"):
            t_ok = _count(result, "sent")
            t_fail = _count(result, "failed")
            t_pending = _count(result, "pending_approval")
        elif task_type == "join_and_send":
            t_ok = _count(result, "sent")
            t_pending = _count(result, "pending_approval")
            if "failed" in result:
                t_fail = _count(result, "failed")
            else:
                t_fail = sum(
                    1
                    for item in res_list
                    if isinstance(item, dict)
                    and item.get("error")
                    and not item.get("pending_approval")
                    and not item.get("sent")
                )
        elif task_type == "join_group":
            t_ok = _count(result, "joined") + _count(result, "already", "already_in_group")
            t_pending = _count(result, "pending_approval")
            if "failed" in result:
                t_fail = _count(result, "failed")
            else:
                t_fail = sum(
                    1
                    for item in res_list
                    if isinstance(item, dict)
                    and item.get("error")
                    and not item.get("pending_approval")
                    and not item.get("joined")
                    and not item.get("already")
                )
        elif task_type == "leave_group":
            t_ok = _count(result, "left") + _count(result, "skipped")
            t_fail = _count(result, "failed")
        elif task_type == "force_add_member":
            t_ok = _count(result, "added") + _count(result, "already_in_group", "already")
            t_fail = _count(result, "failed")
        elif task_type == "screen_groups":
            if res_list:
                t_ok = sum(1 for item in res_list if isinstance(item, dict) and item.get("ok"))
                t_fail = sum(1 for item in res_list if isinstance(item, dict) and not item.get("ok"))
            elif task.status == TaskStatus.completed:
                t_ok = _count(result, "total")
            out.usable_groups += _count(result, "usable")
        elif task_type == "inspect_groups":
            t_ok = _count(result, "ok")
            t_fail = _count(result, "failed")
        elif task_type in ("storm_chat", "persona_chat"):
            t_ok = _count(result, "sent")
            t_fail = _count(result, "failed")

        t_planned = _task_planned_targets(task_type, payload, result)
        if t_planned == 0:
            t_planned = t_ok + t_fail + t_pending
            if t_planned == 0 and task.status in (TaskStatus.failed, TaskStatus.cancelled):
                t_planned = 1

        if _is_root(task):
            out.target_total += t_planned

        out.succeeded += t_ok
        out.failed += t_fail
        out.pending_approval += t_pending

        if not _is_handed_off_parent(task):
            unprocessed = max(0, t_planned - t_ok - t_fail - t_pending)
            if task.status == TaskStatus.failed:
                out.failed += unprocessed
            elif task.status == TaskStatus.cancelled or bool(result.get("cancelled")):
                out.cancelled_items += unprocessed

    out.target_total = max(out.target_total, out.succeeded + out.failed + out.pending_approval)
    out.unfinished = max(0, out.target_total - out.succeeded)
    return out


def _render(
    batch_id: uuid.UUID | str,
    tasks: list[Task],
    accounts: Optional[dict[Any, TgAccount]] = None,
    *,
    today_seq: int = 1,
    regions: Optional[list[str]] = None,
    languages: Optional[list[str]] = None,
    health: Optional[AccountHealthSummary] = None,
) -> str:
    """把一批任务的结果拼成一条精简飞书文本消息。"""
    accounts = accounts or {}
    if not tasks:
        return ""

    task_type_val = _enum_val(tasks[0].type)
    type_label = TASK_TYPE_LABELS.get(task_type_val, task_type_val)
    started = min((task.created_at for task in tasks if task.created_at), default=None)
    finished = max((task.completed_at for task in tasks if task.completed_at), default=None)

    if regions is None or languages is None:
        inline_countries, inline_languages = _extract_inline_geo(tasks)
        _apply_language_country_fallback(inline_countries, inline_languages)
        if regions is None:
            regions = _ordered_labels(inline_countries, _country_label)
        if languages is None:
            languages = _ordered_labels(inline_languages, _language_label)

    outcome = _summarize_outcomes(tasks)
    if health is None:
        health = _health_from_accounts(accounts)

    seq = max(1, int(today_seq or 1))
    lines = [
        f"【今日第 {seq} 次任务 · {type_label}】",
        _time_line(started, finished),
        f"推广地区：{_format_labels(regions)} · 语言：{_format_labels(languages)}",
    ]

    target_line = f"任务目标：{outcome.target_total} 个 · 成功 {outcome.succeeded} · 失败 {outcome.failed}"
    extras: list[str] = []
    if outcome.accepted_groups or outcome.review_groups:
        parts = []
        if outcome.accepted_groups:
            parts.append(f"保留 {outcome.accepted_groups} 群")
        if outcome.review_groups:
            parts.append(f"待确认 {outcome.review_groups} 群")
        extras.append(" · ".join(parts))
    elif outcome.usable_groups:
        extras.append(f"值得投放 {outcome.usable_groups} 群")
    if extras:
        target_line += f"（{' · '.join(extras)}）"
    lines.append(target_line)

    pool_total = health.normal + health.abnormal
    if pool_total > 0:
        rate = round(health.normal * 100 / pool_total)
        batch_note = f"本批异常 {health.batch_abnormal} 个" if health.batch_abnormal else "本批无异常"
        lines.append(
            f"账号健康：{rate}% · 正常 {health.normal} 个 · 不正常 {health.abnormal} 个（{batch_note}）"
        )
    else:
        lines.append("账号健康：— · 正常 0 个 · 不正常 0 个")

    remaining_line = f"当日剩余任务：{outcome.unfinished} 未完成"
    remaining_notes: list[str] = []
    if outcome.pending_approval:
        remaining_notes.append(f"含待审批 {outcome.pending_approval}")
    if outcome.cancelled_items:
        remaining_notes.append(f"已取消 {outcome.cancelled_items}")
    if remaining_notes:
        remaining_line += f"（{' · '.join(remaining_notes)}）"
    lines.append(remaining_line)

    return "\n".join(lines)


async def notify_batch_complete(batch_id: uuid.UUID | str | None) -> bool:
    """批次内所有任务都到终态时，往飞书群推一条汇总；返回是否真的发了。"""
    url = (settings.feishu_batch_webhook_url or "").strip()
    if not url or not batch_id:
        return False
    try:
        async with session_scope() as session:
            tasks = list(
                (
                    await session.scalars(
                        select(Task).where(Task.payload["batch_id"].astext == str(batch_id))
                    )
                ).all()
            )
            if not tasks or any(task.status not in _TERMINAL for task in tasks):
                return False
            account_ids = {task.account_id for task in tasks if task.account_id}
            accounts = (
                {
                    account.id: account
                    for account in (
                        await session.scalars(select(TgAccount).where(TgAccount.id.in_(account_ids)))
                    ).all()
                }
                if account_ids
                else {}
            )
            started = min(
                (task.created_at for task in tasks if task.created_at),
                default=datetime.now(timezone.utc),
            )
            today_seq = await _today_batch_seq(session, batch_id, started)
            regions, languages = await _resolve_geo_from_db(session, tasks)
            health = await _query_account_health(session, accounts)
            text_body = _render(
                batch_id,
                tasks,
                accounts,
                today_seq=today_seq,
                regions=regions,
                languages=languages,
                health=health,
            )
        # 先占坑再发：并发收尾时只有一个进程会真正发出去
        try:
            claimed = await get_redis().set(
                notify_key(batch_id), "1", nx=True, ex=NOTIFY_TTL_SECONDS
            )
        except Exception:  # noqa: BLE001 - Redis 挂了宁可重复通知，也别静默
            logger.warning("批次完成通知去重失败，继续发送 batch=%s", batch_id, exc_info=True)
            claimed = True
        if not claimed:
            return False
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            resp = await client.post(url, json={"msg_type": "text", "content": {"text": text_body}})
            data = resp.json()
        code = data.get("code", data.get("StatusCode"))
        if code not in (0, None):
            raise RuntimeError(f"code={code} msg={data.get('msg') or data.get('StatusMessage')}")
        logger.info("批次完成通知已发送 batch=%s tasks=%s", batch_id, len(tasks))
        return True
    except Exception:  # noqa: BLE001 - 通知失败不能影响任务状态流转
        logger.warning("批次完成通知发送失败 batch=%s", batch_id, exc_info=True)
        return False


__all__ = [
    "AccountHealthSummary",
    "BatchOutcome",
    "COUNTRY_NAMES_ZH",
    "LANGUAGE_NAMES_ZH",
    "NOTIFY_TTL_SECONDS",
    "notify_batch_complete",
    "notify_key",
]
