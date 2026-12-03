"""任务核心：入队、按租约领取（FOR UPDATE SKIP LOCKED）、重试与收尾。

设计要点：
- 页面只写 tasks 表；Worker 只领「自己租约内的用户号」任务；API 只领 Bot 任务。
- 失败退避写入 next_run_at，超过 max_attempts 记为 failed，页面可手工重试。
- Redis 丢了不影响这里，事实以 Postgres 为准。
"""

from __future__ import annotations

import random
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional, Sequence

from sqlalchemy import and_, exists, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import Lease, Task, TaskStatus, TaskType


class TaskClaimError(RuntimeError):
    """任务被别的进程抢先处理。"""


def _now() -> datetime:
    return datetime.now(tz=timezone.utc)


def backoff_seconds(attempts: int) -> int:
    """指数退避 + 抖动，避免失败任务同时重试。"""
    base = max(1, settings.task_retry_base_seconds)
    delay = min(base * (2 ** max(0, attempts - 1)), settings.task_retry_max_seconds)
    return int(delay * (0.8 + random.random() * 0.4))


async def enqueue_task(
    session: AsyncSession,
    *,
    type: TaskType,  # noqa: A002 - 与列名保持一致
    payload: Optional[dict] = None,
    account_id: Optional[uuid.UUID] = None,
    bot_id: Optional[uuid.UUID] = None,
    dialog_id: Optional[uuid.UUID] = None,
    created_by: Optional[uuid.UUID] = None,
    status: TaskStatus = TaskStatus.pending,
    priority: int = 100,
    run_after: Optional[datetime] = None,
    max_attempts: Optional[int] = None,
    dedupe_key: Optional[str] = None,
) -> Task:
    task = Task(
        type=type,
        status=status,
        account_id=account_id,
        bot_id=bot_id,
        dialog_id=dialog_id,
        payload=payload or {},
        priority=priority,
        next_run_at=run_after or _now(),
        max_attempts=max_attempts or settings.task_max_attempts,
        created_by=created_by,
        dedupe_key=dedupe_key,
    )
    if dedupe_key:
        existing = await session.scalar(select(Task).where(Task.dedupe_key == dedupe_key))
        if existing is not None:
            return existing
    try:
        # 用 SAVEPOINT 包住，去重冲突不能把外层事务（比如刚写入的消息）一起回滚
        async with session.begin_nested():
            session.add(task)
            await session.flush()
    except IntegrityError:
        if dedupe_key:
            existing = await session.scalar(select(Task).where(Task.dedupe_key == dedupe_key))
            if existing is not None:
                return existing
        raise
    return task


async def claim_tasks(
    session: AsyncSession,
    *,
    claimer_id: str,
    kind: str,
    limit: Optional[int] = None,
    account_ids: Optional[Sequence[uuid.UUID]] = None,
) -> list[Task]:
    """领取一批任务。

    kind="worker"：仅用户号任务，且该号租约属于 claimer_id。
    kind="bot"：仅 Bot 任务（API 侧执行）。
    """
    batch = limit or settings.task_batch
    stmt = (
        select(Task)
        .where(
            Task.status == TaskStatus.pending,
            Task.next_run_at <= _now(),
        )
        .order_by(Task.priority.asc(), Task.next_run_at.asc(), Task.created_at.asc())
        .limit(batch)
        .with_for_update(skip_locked=True, of=Task)
    )

    if kind == "worker":
        if account_ids is not None:
            if not account_ids:
                return []
            stmt = stmt.where(Task.account_id.in_(list(account_ids)))
        else:
            stmt = stmt.join(Lease, Lease.account_id == Task.account_id).where(
                Lease.worker_id == claimer_id, Lease.lease_until > _now()
            )
        stmt = stmt.where(Task.account_id.is_not(None))
    elif kind == "bot":
        stmt = stmt.where(Task.bot_id.is_not(None), Task.account_id.is_(None))
    else:
        raise ValueError(f"unknown claim kind: {kind}")

    tasks = list((await session.scalars(stmt)).all())
    if not tasks:
        return []

    ids = [t.id for t in tasks]
    now = _now()
    # synchronize_session=False：自增只由下面这行 SQL 负责，避免 ORM 同步与手工赋值叠加导致 attempts 翻倍
    await session.execute(
        update(Task)
        .where(Task.id.in_(ids))
        .values(
            status=TaskStatus.running,
            worker_id=claimer_id,
            started_at=now,
            attempts=Task.attempts + 1,
        )
        .execution_options(synchronize_session=False)
    )
    for task in tasks:
        # 让返回出去的对象反映刚提交的状态，省一次往返查询
        task.status = TaskStatus.running
        task.worker_id = claimer_id
        task.attempts = task.attempts + 1
        task.started_at = now
    await session.commit()
    return tasks


async def complete_task(
    session: AsyncSession,
    task: Task,
    result: Optional[Any] = None,
    *,
    expected_worker_id: Optional[str] = None,
) -> None:
    """在任务仍属于预期 Worker 时完成任务，避免旧执行者覆盖新状态。"""
    # 保留执行过程中写入的实时日志（result.logs）：任务跑完清掉的话，
    # 页面上的「这一步做了什么」就永远看不到了——失败排查尤其需要它。
    previous = task.result if isinstance(task.result, dict) else {}
    completed_result = result
    if isinstance(result, dict) and previous.get("logs"):
        completed_result = {**result, "logs": previous["logs"]}
    owner_id = expected_worker_id if expected_worker_id is not None else task.worker_id
    filters = [Task.id == task.id, Task.status == TaskStatus.running]
    if owner_id is not None:
        filters.append(Task.worker_id == owner_id)
    completed_at = _now()
    updated = await session.execute(
        update(Task)
        .where(*filters)
        .values(
            status=TaskStatus.completed,
            result=completed_result,
            error="",
            completed_at=completed_at,
        )
        .execution_options(synchronize_session=False)
    )
    if int(updated.rowcount or 0) != 1:
        raise TaskClaimError(f"任务已失去执行权，放弃完成：{task.id}")
    task.status = TaskStatus.completed
    task.result = completed_result
    task.error = ""
    task.completed_at = completed_at

async def fail_task(
    session: AsyncSession,
    task: Task,
    error: str,
    *,
    retryable: bool = True,
    requeue_after: Optional[int] = None,
    count_attempt: bool = True,
    expected_worker_id: Optional[str] = None,
) -> TaskStatus:
    """在任务仍属于预期 Worker 时记录失败或重新排队。"""
    error_text = (error or "")[:4000]
    # 失败时更要保住实时日志：最后一步卡在哪，全靠它
    failure_result = task.result
    if isinstance(task.result, dict) and task.result.get("logs"):
        failure_result = {**task.result, "error": error_text}
    elif task.result is None:
        failure_result = {"logs": [], "error": error_text}

    attempts = int(task.attempts or 0)
    # 节流拦下 / 轮次等待 / 有进展的限流暂停都不算一次真正失败：把这次计数还回去，
    # 否则大批量任务多暂停几轮就会在 max_attempts=5 处提前死掉。
    if (not count_attempt or "节流拦下" in error_text or "等待上一轮" in error_text) and attempts > 0:
        attempts -= 1
    exhausted = attempts >= task.max_attempts
    status = TaskStatus.pending if retryable and not exhausted else TaskStatus.failed
    now = _now()
    filters = [Task.id == task.id]
    if expected_worker_id is not None or task.status == TaskStatus.running:
        owner_id = expected_worker_id if expected_worker_id is not None else task.worker_id
        filters.append(Task.status == TaskStatus.running)
        if owner_id is not None:
            filters.append(Task.worker_id == owner_id)
    else:
        filters.append(Task.status == task.status)

    values: dict[str, Any] = {
        "status": status,
        "error": error_text,
        "result": failure_result,
        "attempts": attempts,
        "worker_id": None,
        "started_at": None,
    }
    if status is TaskStatus.pending:
        delay = requeue_after if requeue_after is not None else backoff_seconds(attempts)
        values.update(next_run_at=now + timedelta(seconds=delay), completed_at=None)
    else:
        values["completed_at"] = now

    updated = await session.execute(
        update(Task)
        .where(*filters)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if int(updated.rowcount or 0) != 1:
        raise TaskClaimError(f"任务已失去执行权，放弃记录失败：{task.id}")

    task.status = status
    task.error = error_text
    task.result = failure_result
    task.attempts = attempts
    task.worker_id = None
    task.started_at = None
    task.completed_at = values["completed_at"]
    if status is TaskStatus.pending:
        task.next_run_at = values["next_run_at"]
    return status


async def cancel_task(session: AsyncSession, task: Task) -> None:
    task.status = TaskStatus.cancelled
    task.completed_at = _now()
    await session.flush()


_PROGRESS_ROW_KEYS = ("sent", "joined", "left", "added", "already", "pending_approval", "verified", "forwarded", "ok")
_PROGRESS_COUNT_KEYS = ("completed_rounds", "sent", "joined", "left", "added", "already", "pending_approval", "verified")


def _made_progress(result: dict) -> bool:
    """这批目标里有没有一个真做成了（发送/加群/退群/强拉/验证）。"""
    rows = result.get("results")
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict) and any(row.get(key) for key in _PROGRESS_ROW_KEYS):
                return True
    for key in _PROGRESS_COUNT_KEYS:
        value = result.get(key)
        if isinstance(value, int) and value > 0:
            return True
    return False


async def requeue_task(session: AsyncSession, task: Task, *, reset_attempts: bool = True) -> Task:
    """页面上的「重试」。"""
    previous = dict(task.result or {})
    if previous and not _made_progress(previous):
        # 一条都没成功却留下了断点（比如所有目标都失败后的 results 前缀）：
        # 不清掉的话恢复逻辑会认为「目标全做完了」，重试直接秒失败。
        for key in [key for key in previous if key.endswith("_checkpoint")]:
            previous.pop(key, None)
        previous.pop("results", None)
        previous.pop("done_targets", None)
        task.result = previous or None
    task.status = TaskStatus.pending
    task.error = ""
    task.worker_id = None
    task.next_run_at = _now()
    task.started_at = None
    task.completed_at = None
    if reset_attempts:
        task.attempts = 0
    await session.flush()
    return task


async def pending_confirmation_task(
    session: AsyncSession, *, account_id: uuid.UUID, dialog_id: uuid.UUID
) -> Optional[Task]:
    """账号上是否还有等待确认发送的任务，用于当前任务显示。"""
    return await session.scalar(
        select(Task)
        .where(
            Task.account_id == account_id,
            Task.dialog_id == dialog_id,
            Task.status.in_([TaskStatus.pending_confirmation, TaskStatus.pending]),
            Task.type == TaskType.send_message,
        )
        .order_by(Task.created_at.desc())
        .limit(1)
    )


async def due_task_metrics(session: AsyncSession) -> dict:
    """给 Prometheus / 告警用的队列计数。"""
    from sqlalchemy import func

    pending = await session.scalar(
        select(func.count()).select_from(Task).where(Task.status == TaskStatus.pending)
    )
    running = await session.scalar(
        select(func.count()).select_from(Task).where(Task.status == TaskStatus.running)
    )
    failed = await session.scalar(
        select(func.count()).select_from(Task).where(Task.status == TaskStatus.failed)
    )
    overdue = await session.scalar(
        select(func.count())
        .select_from(Task)
        .where(Task.status == TaskStatus.pending, Task.next_run_at < _now() - timedelta(minutes=5))
    )
    stuck = await session.scalar(
        select(func.count())
        .select_from(Task)
        .where(
            Task.status == TaskStatus.running,
            Task.started_at < _now() - timedelta(minutes=30),
        )
    )
    return {
        "pending": int(pending or 0),
        "running": int(running or 0),
        "failed": int(failed or 0),
        "overdue": int(overdue or 0),
        "stuck": int(stuck or 0),
    }


async def reclaim_stale_running(
    session: AsyncSession, *, claimer_id: str, older_than_seconds: int = 1800
) -> int:
    """本进程重启后，把自己名下卡在 running 的任务放回队列。"""
    cutoff = _now() - timedelta(seconds=older_than_seconds)
    result = await session.execute(
        update(Task)
        .where(
            Task.status == TaskStatus.running,
            Task.worker_id == claimer_id,
            or_(Task.started_at.is_(None), Task.started_at < cutoff),
        )
        .values(status=TaskStatus.pending, worker_id=None, next_run_at=_now())
        .execution_options(synchronize_session=False)
    )
    return int(result.rowcount or 0)


def filter_by_types(stmt, types: Iterable[TaskType]):
    return stmt.where(Task.type.in_(list(types)))


__all__ = [
    "TaskClaimError",
    "backoff_seconds",
    "enqueue_task",
    "claim_tasks",
    "complete_task",
    "fail_task",
    "cancel_task",
    "requeue_task",
    "pending_confirmation_task",
    "due_task_metrics",
    "reclaim_stale_running",
    "and_",
]


async def requeue_stale_running(
    session: AsyncSession,
    *,
    started_before: datetime,
    inactive_before: Optional[datetime] = None,
) -> int:
    """回收失联或长时间没有数据库进展的用户号任务。

    失联 Worker 的任务按较短的租约失效窗口回收。仍持有有效租约的任务只有在
    `updated_at` 长时间没有变化时才回收，避免正常长任务因 `started_at` 太早而重复执行。
    Bot 任务没有 `account_id`，由 API 自己收尾，因此不参与这里的回收。
    """
    now = _now()
    inactive_before = inactive_before or started_before
    active_owner = exists(
        select(Lease.account_id).where(
            Lease.account_id == Task.account_id,
            Lease.worker_id == Task.worker_id,
            Lease.lease_until > now,
        )
    )
    owner_lost = and_(~active_owner, Task.updated_at < started_before)
    owner_stalled = and_(active_owner, Task.updated_at < inactive_before)
    stale = (
        Task.status == TaskStatus.running,
        Task.account_id.is_not(None),
        Task.updated_at < started_before,
        or_(owner_lost, owner_stalled),
    )

    failed_result = await session.execute(
        update(Task)
        .where(*stale, Task.attempts >= Task.max_attempts)
        .values(
            status=TaskStatus.failed,
            worker_id=None,
            started_at=None,
            completed_at=now,
            error="任务在「执行中」被中断（Worker 失联或长时间无进展），且重试次数已用完",
        )
        .execution_options(synchronize_session=False)
    )
    pending_result = await session.execute(
        update(Task)
        .where(*stale, Task.attempts < Task.max_attempts)
        .values(
            status=TaskStatus.pending,
            worker_id=None,
            started_at=None,
            completed_at=None,
            next_run_at=now,
            error="任务在「执行中」被中断（Worker 失联或长时间无进展），已重新排队",
        )
        .execution_options(synchronize_session=False)
    )
    return int(failed_result.rowcount or 0) + int(pending_result.rowcount or 0)
