"""群发定时计划调度：到点把计划里的批量动作排进任务队列。

与 bot 任务轮询同一套路，常驻在 API 进程里：每 20 秒扫一次「到点且启用」的计划，
按计划里存的 payload **复用对应端点的提交逻辑**（校验、解析账号范围、一号一任务、
错峰入队全都不重写一遍），跑完把计划顺延到下一次。

两种节奏：
- `interval`：跑完顺延 `interval_minutes`；
- `daily`：每次取严格晚于当前时间的下一个 `daily_time`（本机时区），例如每天 10:00。
  API 停机几天后恢复只补跑一次，然后回到定点网格；`total_runs` 跑满后自动停用。

素材群发只给 `material_name` 时原样下发给 worker，由每个账号、每个群在发送时
从同名素材组里各自随机挑一条（`services/material_pick.py`），计划这边不预先定死。

时间窗（send_window）交给任务侧的 `_gate_send_window` 继续兜底：
计划照常提交，不在窗口内的任务会自己顺延到窗口开始，不会白挨一次 PeerFlood。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.db import session_scope
from app.models import CampaignSchedule, User

logger = logging.getLogger("app.scheduler")

#: 扫描间隔（秒）：计划的颗粒度是分钟级，20 秒足够跟手
POLL_SECONDS = 20
#: 一轮最多处理多少条到期计划，避免一次涌进来几百条把库压住
BATCH = 20


def _now() -> datetime:
    return datetime.now(tz=timezone.utc)


def next_daily_run(now: datetime, daily_time: str) -> datetime:
    """下一个「本机时区 HH:MM」，严格晚于 now，返回 UTC。

    与 Worker 时间窗一样按本机时区解释；部署到 UTC 容器时需显式设置 TZ。
    """
    hour_text, _, minute_text = (daily_time or "").strip().partition(":")
    try:
        hour, minute = int(hour_text), int(minute_text)
    except ValueError as exc:
        raise ValueError(f"daily_time 不是合法的 HH:MM：{daily_time!r}") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"daily_time 不是合法的 HH:MM：{daily_time!r}")

    local_tz = datetime.now().astimezone().tzinfo
    local_now = now.astimezone(local_tz)
    candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= local_now:
        candidate += timedelta(days=1)
    return candidate.astimezone(timezone.utc)


def normalize_run_at(run_at: datetime) -> datetime:
    """把 run_at 统一转成带 UTC 时区的 datetime；无时区时按本机时区解释。"""
    if run_at.tzinfo is None:
        local_tz = datetime.now().astimezone().tzinfo
        return run_at.replace(tzinfo=local_tz).astimezone(timezone.utc)
    return run_at.astimezone(timezone.utc)


def next_run_for(schedule: CampaignSchedule, now: datetime) -> datetime:
    """按计划节奏算下一次执行时间；daily 配置损坏时退回间隔模式，别把调度循环拖死。"""
    kind = str(getattr(schedule, "repeat_kind", "interval") or "interval")
    if kind == "once":
        return now
    if kind == "daily":
        try:
            return next_daily_run(now, str(getattr(schedule, "daily_time", "") or ""))
        except ValueError:
            logger.warning(
                "计划 %s 的 daily_time 不合法，退回间隔模式：%r", schedule.id, schedule.daily_time
            )
    return now + timedelta(minutes=max(1, int(schedule.interval_minutes or 30)))


def initial_next_run(
    now: datetime,
    *,
    repeat_kind: str,
    daily_time: str,
    start_in_minutes: int,
    run_at: Optional[datetime] = None,
) -> datetime:
    """建计划时的首次执行时间：once 取 run_at，daily 取 start 之后最近定点，interval 保持旧语义。"""
    if repeat_kind == "once" and run_at is not None:
        return normalize_run_at(run_at)
    base = now + timedelta(minutes=max(0, int(start_in_minutes or 0)))
    if repeat_kind == "daily":
        return next_daily_run(base, daily_time)
    return base


async def _dispatch(session, schedule: CampaignSchedule) -> int:
    """按计划 payload 调对应端点的提交函数，返回入队任务数。"""
    # 延迟导入：routers 那边会 import services，顶层 import 会成环
    from app.api.routers.campaigns import (
        BulkPmRequest,
        GroupBroadcastRequest,
        MaterialSendRequest,
        bulk_pm,
        group_broadcast,
        material_send,
    )

    builders = {
        "bulk_pm": (BulkPmRequest, bulk_pm),
        "group_broadcast": (GroupBroadcastRequest, group_broadcast),
        "material_send": (MaterialSendRequest, material_send),
    }
    entry = builders.get(schedule.action)
    if entry is None:
        raise ValueError(f"不支持定时的动作：{schedule.action}")
    request_cls, endpoint = entry

    if schedule.created_by is None:
        raise ValueError("计划没有记录创建人，无法解析账号范围")
    user = await session.get(User, schedule.created_by)
    if user is None:
        schedule.enabled = False
        raise ValueError("计划的创建人已被删除，计划已自动停用")
    if not user.is_active:
        schedule.enabled = False
        raise ValueError("计划的创建人已被停用，计划已自动停用")

    # 每次提交现生成 batch_id / account_index，计划里存的那份作废
    raw = {
        key: value
        for key, value in dict(schedule.payload or {}).items()
        if key not in {"batch_id", "account_index", "account_count"}
    }
    # 计划级别配置了 send_window 时透传给对应动作，确保 Worker 时间窗门禁真实生效
    if (schedule.send_window or "").strip() and not str(raw.get("send_window") or "").strip():
        raw["send_window"] = schedule.send_window.strip()
    # 同名素材组原样传给端点：worker 每发一个目标现挑一条，不同账号、不同群不同内容。
    request = request_cls(**raw)
    result = await endpoint(request, session=session, user=user)
    return len(result.task_ids or [])


async def fire_schedule(session, schedule: CampaignSchedule, *, manual: bool = False) -> None:
    """跑一条计划，并按节奏顺延（提交无论成败都顺延，免得卡在原地空转）。

    自动执行会累加 `scheduled_runs`，跑满 `total_runs` 后自动停用；
    页面上的「立即执行」传 `manual=True`：只加 `run_count`，不改下次执行时间。
    """
    now = _now()
    try:
        count = await _dispatch(session, schedule)
        schedule.last_error = ""
        logger.info(
            "定时计划已提交 schedule=%s action=%s 入队=%s manual=%s",
            schedule.id,
            schedule.action,
            count,
            manual,
        )
    except Exception as exc:  # noqa: BLE001 - 单条计划失败不影响其它计划
        schedule.last_error = f"{type(exc).__name__}: {exc}"[:255]
        logger.warning("定时计划提交失败 schedule=%s: %s", schedule.id, exc)

    schedule.last_run_at = now
    schedule.run_count = (schedule.run_count or 0) + 1
    if not manual:
        schedule.scheduled_runs = (schedule.scheduled_runs or 0) + 1
        schedule.next_run_at = next_run_for(schedule, now)
        kind = str(getattr(schedule, "repeat_kind", "interval") or "interval")
        total = int(schedule.total_runs or 0)
        if kind == "once" or (total > 0 and schedule.scheduled_runs >= total):
            schedule.enabled = False
            logger.info("定时计划已完成（kind=%s runs=%s），自动停止 schedule=%s", kind, schedule.scheduled_runs, schedule.id)
    await session.commit()


async def run_due() -> int:
    """跑一轮到期计划，返回处理条数。异常在这里收口，不让调度循环停摆。"""
    fired = 0
    try:
        async with session_scope() as session:
            rows = list(
                await session.scalars(
                    select(CampaignSchedule)
                    .where(
                        CampaignSchedule.enabled.is_(True),
                        CampaignSchedule.next_run_at <= _now(),
                    )
                    .order_by(CampaignSchedule.next_run_at)
                    .limit(BATCH)
                )
            )
            for schedule in rows:
                await fire_schedule(session, schedule)
                fired += 1
    except Exception:  # noqa: BLE001
        logger.exception("定时计划扫描失败")
    return fired


async def schedule_loop() -> None:
    """常驻循环：API 进程启动时挂上（见 app/api/main.py）。"""
    logger.info("定时群发调度已启动：每 %s 秒扫描一次到期计划", POLL_SECONDS)
    while True:
        await asyncio.sleep(POLL_SECONDS)
        await run_due()
