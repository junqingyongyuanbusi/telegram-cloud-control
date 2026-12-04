"""触达任务自动接力：账号冻结/失效/长限流/配额耗尽时，立刻将剩余目标转派给替补账号。

设计要点：
- 同事务落库：原任务收尾失败与新建接力子任务在同一事务内提交，飞书批次汇总自动等子任务完成再发；
- 断点精确切分：按各任务类型的 checkpoint（results / done_targets）只切出尚未完成的目标，绝不重复发；
- 挑号策略：原号所属账号分组（group_id）优先、空闲备用号优先、队列负载最轻优先；同组无号时在提交人
  可见权限范围内全局兜底；each 模式下只挑本批次未参与过的备用号，防止同号重发两条；
- 双重防雪崩熔断：单条目标链最多连续转派 3 次；同一批次冻结/失效号占比 >= 50% 且 >= 3 个时停止转派。
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import visible_account_ids
from app.core.batches import is_batch_cancelled
from app.core.tasks import enqueue_task
from app.models import (
    AccountStatus,
    Dialog,
    Message,
    MessageDirection,
    Task,
    TaskStatus,
    TaskType,
    TgAccount,
    User,
)
from app.services.account_label import account_label
from app.services.throttle import action_cost, throttle_state
from app.worker.telethon_account import TaskFailure

logger = logging.getLogger(__name__)

#: 支持自动转派的触达任务类型
HANDOFF_TASK_TYPES: frozenset[TaskType] = frozenset(
    {
        TaskType.material_send,
        TaskType.join_and_send,
        TaskType.bulk_pm,
        TaskType.join_group,
        TaskType.group_broadcast,
    }
)

#: 不可恢复/不可继续发送的账号状态
UNAVAILABLE_STATUSES: frozenset[str] = frozenset(
    {
        AccountStatus.frozen.value,
        AccountStatus.dead.value,
        AccountStatus.invalid.value,
        AccountStatus.needs_code.value,
        AccountStatus.disabled.value,
    }
)

#: 触发批次级熔断的硬风控状态
CIRCUIT_BREAK_STATUSES: frozenset[str] = frozenset(
    {
        AccountStatus.frozen.value,
        AccountStatus.dead.value,
        AccountStatus.invalid.value,
    }
)

#: FloodWait 冷却超过该阈值（秒）时转派给其他健康号
LONG_FLOOD_THRESHOLD_SECONDS = 600
#: 单条目标链最大连续转派次数
MAX_HANDOFF_DEPTH = 3
#: 批次级熔断阈值：至少 N 个硬异常号且占比 >= 比例
CIRCUIT_BREAK_MIN_BROKEN = 3
CIRCUIT_BREAK_RATIO = 0.5


def _now() -> datetime:
    return datetime.now(tz=timezone.utc)


def _status_value(status: Any) -> str:
    return status.value if hasattr(status, "value") else str(status)


def _parse_uuid(value: Any) -> Optional[uuid.UUID]:
    if not value:
        return None
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


@dataclass(slots=True)
class HandoffOutcome:
    handed_off: bool
    child_task_id: Optional[uuid.UUID] = None
    target_account_id: Optional[uuid.UUID] = None
    target_account_label: str = ""
    remaining_count: int = 0
    note: str = ""


def _detect_handoff_reason(account: TgAccount, failure: TaskFailure) -> Optional[str]:
    """判定本次失败是否满足自动转派条件。"""
    if failure.handoff_reason:
        return failure.handoff_reason
    if _status_value(account.status) in UNAVAILABLE_STATUSES:
        return "account_unavailable"
    delay = int(failure.requeue_after or 0)
    err = failure.error or ""
    if delay > LONG_FLOOD_THRESHOLD_SECONDS:
        if any(word in err for word in ("限流", "冷却", "熔断", "Flood")):
            return "long_flood"
        if any(word in err for word in ("配额", "额度")):
            return "daily_quota"
    return None


async def _extract_remaining(
    session: AsyncSession, task: Task, payload: dict[str, Any]
) -> tuple[list[str], dict[str, Any]]:
    """按任务类型与断点切出尚未完成的目标，返回 (剩余目标列表, 子任务 payload 覆盖字典)。"""
    result = task.result if isinstance(task.result, dict) else {}
    task_type = task.type

    if task_type == TaskType.material_send:
        if payload.get("target_group"):
            raw_targets = [str(payload["target_group"]).strip()]
        else:
            raw_targets = [str(item).strip() for item in (payload.get("targets") or []) if str(item).strip()]
        done_rows = list(result.get("results") or []) if result.get("material_send_checkpoint") else []
        remaining = raw_targets[len(done_rows) :]
        return remaining, {"targets": remaining, "target_group": None}

    if task_type == TaskType.bulk_pm:
        raw_targets = [str(item).strip() for item in (payload.get("targets") or []) if str(item).strip()]
        done_rows = list(result.get("results") or []) if result.get("bulk_pm_checkpoint") else []
        remaining = raw_targets[len(done_rows) :]
        return remaining, {"targets": remaining}

    if task_type == TaskType.join_group:
        raw_targets = [str(item).strip() for item in (payload.get("targets") or []) if str(item).strip()]
        single = str(payload.get("target") or "").strip()
        if single and single not in raw_targets:
            raw_targets.insert(0, single)
        done_rows = list(result.get("results") or []) if result.get("join_group_checkpoint") else []
        remaining = raw_targets[len(done_rows) :]
        return remaining, {"targets": remaining, "target": None}

    if task_type == TaskType.join_and_send:
        raw_targets = [str(item).strip() for item in (payload.get("targets") or []) if str(item).strip()]
        done: set[str] = {str(item) for item in (result.get("done_targets") or [])}
        for row in result.get("results") or []:
            if isinstance(row, dict) and row.get("target"):
                done.add(str(row["target"]))
        remaining = [item for item in raw_targets if item not in done]
        return remaining, {"targets": remaining}

    if task_type == TaskType.group_broadcast:
        target = str(
            payload.get("group") or payload.get("target_group") or payload.get("target") or ""
        ).strip()
        if not target and payload.get("dialog_id"):
            dialog_uuid = _parse_uuid(payload.get("dialog_id"))
            if dialog_uuid is not None:
                dialog = await session.get(Dialog, dialog_uuid)
                if dialog is not None:
                    if dialog.username:
                        target = f"@{dialog.username.lstrip('@')}"
                    elif dialog.tg_chat_id:
                        target = str(dialog.tg_chat_id)
        if not target:
            return [], {}
        return [target], {"target_group": target, "group": None, "target": None, "dialog_id": None}

    return [], {}


async def _batch_account_ids(session: AsyncSession, batch_id: str) -> set[uuid.UUID]:
    if not batch_id:
        return set()
    rows = await session.scalars(
        select(Task.account_id)
        .where(Task.payload["batch_id"].astext == batch_id, Task.account_id.is_not(None))
        .distinct()
    )
    return {uid for uid in rows.all() if uid is not None}


async def _batch_circuit_breaker_note(
    session: AsyncSession, batch_account_ids: set[uuid.UUID], current_account: TgAccount
) -> Optional[str]:
    """检查批次级冻结熔断：硬风控账号 >= 3 且占比 >= 50% 时停止自动转派。"""
    all_ids = set(batch_account_ids) | {current_account.id}
    if len(all_ids) < CIRCUIT_BREAK_MIN_BROKEN:
        return None
    rows = (
        await session.execute(
            select(TgAccount.id, TgAccount.status).where(TgAccount.id.in_(all_ids))
        )
    ).all()
    status_map = {row.id: _status_value(row.status) for row in rows}
    status_map[current_account.id] = _status_value(current_account.status)
    broken = sum(1 for st in status_map.values() if st in CIRCUIT_BREAK_STATUSES)
    total = max(1, len(status_map))
    if broken >= CIRCUIT_BREAK_MIN_BROKEN and (broken / total) >= CIRCUIT_BREAK_RATIO:
        return f"本批次已有 {broken}/{total} 个号冻结或失效，触发防连环烧号熔断，已停止自动转派"
    return None


async def _filter_candidates_by_quota(
    session: AsyncSession,
    candidates: list[TgAccount],
    *,
    task_type: TaskType,
    payload: dict[str, Any],
    redis: Any,
) -> list[TgAccount]:
    """剔除处于冷却中、Redis 每日节流额度不足、或超过任务 daily_quota 的候选号。"""
    now = _now()
    cost = max(1, action_cost(task_type.value))
    eligible: list[TgAccount] = []
    for cand in candidates:
        until = cand.flood_until
        if until is not None:
            if until.tzinfo is None:
                until = until.replace(tzinfo=timezone.utc)
            if until > now:
                continue
        if redis is not None:
            try:
                state = await throttle_state(redis, cand)
                limit = int(state.get("daily_limit") or 0)
                if limit > 0 and max(0, limit - int(state.get("used_today") or 0)) < cost:
                    continue
            except Exception:  # noqa: BLE001 - Redis 异常不阻断选号
                pass
        eligible.append(cand)

    quota = int(payload.get("daily_quota") or 0)
    if quota <= 0 or not eligible:
        return eligible

    today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    rows = (
        await session.execute(
            select(Message.account_id, func.count())
            .where(
                Message.account_id.in_([c.id for c in eligible]),
                Message.direction == MessageDirection.outgoing,
                Message.created_at >= today_start,
            )
            .group_by(Message.account_id)
        )
    ).all()
    sent_map = {row[0]: int(row[1] or 0) for row in rows}
    return [cand for cand in eligible if sent_map.get(cand.id, 0) < quota]


async def maybe_handoff_task(
    session: AsyncSession,
    *,
    task: Task,
    account: TgAccount,
    failure: TaskFailure,
    redis: Any = None,
) -> HandoffOutcome:
    """在当前事务内尝试把中断任务的剩余目标立刻转派给替补账号。

    只读/写入当前 session，不自行 commit，也不抛异常打断主收尾流程。
    """
    try:
        if task.type not in HANDOFF_TASK_TYPES:
            return HandoffOutcome(handed_off=False)
        reason = _detect_handoff_reason(account, failure)
        if reason is None:
            return HandoffOutcome(handed_off=False)

        payload = dict(task.payload or {})
        if payload.get("auto_handoff", True) is False:
            return HandoffOutcome(handed_off=False)

        batch_id = str(payload.get("batch_id") or "")
        if batch_id and await is_batch_cancelled(batch_id):
            return HandoffOutcome(handed_off=False, note="批次已终止，未自动转派")

        remaining, target_patch = await _extract_remaining(session, task, payload)
        if not remaining:
            return HandoffOutcome(handed_off=False)

        depth = int(payload.get("handoff_depth") or 0)
        if depth >= MAX_HANDOFF_DEPTH:
            return HandoffOutcome(
                handed_off=False,
                note=f"已达连续转派上限（{MAX_HANDOFF_DEPTH} 次），停止自动转派",
            )

        batch_acc_ids = await _batch_account_ids(session, batch_id)
        breaker_note = await _batch_circuit_breaker_note(session, batch_acc_ids, account)
        if breaker_note:
            return HandoffOutcome(handed_off=False, note=breaker_note)

        # 构建排除列表：原号 + 链上用过的号；each 模式下再排除本批次所有已有号，防同号重发
        chain_excluded: set[uuid.UUID] = {account.id}
        for raw_uid in payload.get("handoff_excluded_accounts") or []:
            parsed = _parse_uuid(raw_uid)
            if parsed is not None:
                chain_excluded.add(parsed)
        excluded = set(chain_excluded)
        dispatch = str(payload.get("dispatch") or "each")
        if dispatch == "each" and batch_acc_ids:
            excluded |= batch_acc_ids

        # 遵守提交人的可见权限范围（admin 不限；operator 仅限分配给自己的号）
        visible_ids: Optional[list[uuid.UUID]] = None
        if task.created_by is not None:
            creator = await session.get(User, task.created_by)
            if creator is not None:
                visible_ids = await visible_account_ids(session, creator)

        conditions = [
            TgAccount.status == AccountStatus.healthy,
            TgAccount.session_enc.is_not(None),
            TgAccount.id.notin_(excluded),
        ]
        if visible_ids is not None:
            if not visible_ids:
                return HandoffOutcome(handed_off=False, note="可见范围内无可用替补号")
            conditions.append(TgAccount.id.in_(visible_ids))

        candidates = list((await session.scalars(select(TgAccount).where(*conditions))).all())
        if not candidates:
            return HandoffOutcome(handed_off=False, note="同分组与可见号池均无可用替补号")

        candidates = await _filter_candidates_by_quota(
            session, candidates, task_type=task.type, payload=payload, redis=redis
        )
        if not candidates:
            return HandoffOutcome(handed_off=False, note="候选替补号均处于冷却或今日额度不足")

        # 统计每个候选号当前在跑/待跑任务数：空闲优先，其次负载最轻
        load_rows = (
            await session.execute(
                select(Task.account_id, func.count())
                .where(
                    Task.account_id.in_([c.id for c in candidates]),
                    Task.status.in_([TaskStatus.pending, TaskStatus.running]),
                )
                .group_by(Task.account_id)
            )
        ).all()
        active_load = {row[0]: int(row[1] or 0) for row in load_rows}

        origin_group_id = _parse_uuid(payload.get("handoff_origin_group_id")) or account.group_id

        candidates.sort(
            key=lambda cand: (
                0 if (origin_group_id is not None and cand.group_id == origin_group_id) else 1,
                0 if active_load.get(cand.id, 0) == 0 else 1,
                active_load.get(cand.id, 0),
                0 if cand.id not in batch_acc_ids else 1,
                -int(cand.health_score or 0),
                -(cand.last_heartbeat.timestamp() if cand.last_heartbeat else 0.0),
            )
        )
        chosen = candidates[0]

        child_payload = {
            **payload,
            **target_patch,
            "auto_handoff": True,
            "handoff_from_task_id": str(task.id),
            "handoff_from_account_id": str(account.id),
            "handoff_depth": depth + 1,
            "handoff_excluded_accounts": sorted(str(uid) for uid in chain_excluded),
            "handoff_origin_group_id": str(origin_group_id) if origin_group_id else None,
            "account_index": int(payload.get("account_index") or 0) + depth + 1,
        }
        now = _now()
        child = await enqueue_task(
            session,
            type=task.type,
            account_id=chosen.id,
            payload=child_payload,
            created_by=task.created_by,
            priority=task.priority,
            run_after=now,
        )

        target_label = account_label(chosen) or chosen.id.hex[:8]
        same_group = origin_group_id is not None and chosen.group_id == origin_group_id
        scope_text = "同分组" if same_group else "全局号池兜底"
        detail = (
            f"已将剩余 {len(remaining)} 个目标转派给{scope_text}账号 {target_label}"
            f"（子任务 #{str(child.id)[:8]}，第 {depth + 1}/{MAX_HANDOFF_DEPTH} 次接力）"
        )
        previous = dict(task.result or {})
        logs = list(previous.get("logs") or [])
        logs.append({"at": now.isoformat(), "stage": "handoff", "detail": detail})
        task.result = {
            **previous,
            "handoff_to_account_id": str(chosen.id),
            "handoff_to_account_label": target_label,
            "handoff_task_id": str(child.id),
            "handoff_remaining": len(remaining),
            "handoff_reason": reason,
            "logs": logs[-50:],
        }
        await session.flush()

        logger.info(
            "任务自动接力已创建子任务",
            extra={
                "from_task_id": str(task.id),
                "to_task_id": str(child.id),
                "from_account_id": str(account.id),
                "to_account_id": str(chosen.id),
                "batch_id": batch_id,
                "reason": reason,
                "remaining": len(remaining),
                "same_group": same_group,
                "depth": depth + 1,
            },
        )
        return HandoffOutcome(
            handed_off=True,
            child_task_id=child.id,
            target_account_id=chosen.id,
            target_account_label=target_label,
            remaining_count=len(remaining),
            note=detail,
        )
    except Exception:  # noqa: BLE001 - 转派自身异常不能破坏原任务失败落库
        logger.exception(
            "任务自动接力失败，回退为原任务收尾",
            extra={"task_id": str(task.id), "account_id": str(account.id)},
        )
        return HandoffOutcome(handed_off=False)
