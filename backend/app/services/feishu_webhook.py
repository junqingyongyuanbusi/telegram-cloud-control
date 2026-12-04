"""飞书群机器人 webhook：批次跑完后推一条汇总。

边界：
- 只在「批次内所有任务都到终态」时发一次；Redis SET NX 去重 7 天，和批次取消标志同寿命；
- best-effort：任何失败只记日志，绝不冒泡到任务收尾流程；
- 没配 webhook 地址时整个功能静默关闭。
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Any, Optional

import httpx
from sqlalchemy import select

from app.config import settings
from app.db import session_scope
from app.models import TASK_TYPE_LABELS, Task, TaskStatus, TgAccount
from app.redis_client import get_redis
from app.services.account_label import account_label

logger = logging.getLogger(__name__)

NOTIFY_TTL_SECONDS = 7 * 24 * 3600
_TIMEOUT = 6.0
_TERMINAL = {TaskStatus.completed, TaskStatus.failed, TaskStatus.cancelled}


def notify_key(batch_id: uuid.UUID | str) -> str:
    return f"campaign:batch:notified:{batch_id}"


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
        return f"{hours} 小时 {minutes} 分"
    if minutes:
        return f"{minutes} 分 {secs} 秒"
    return f"{secs} 秒"


def _local(value: Optional[datetime]) -> str:
    if not value:
        return "—"
    return value.astimezone().strftime("%Y-%m-%d %H:%M")


def _render(
    batch_id: uuid.UUID | str,
    tasks: list[Task],
    accounts: Optional[dict[Any, TgAccount]] = None,
) -> str:
    """把一批任务的结果拼成一条飞书文本消息。"""
    accounts = accounts or {}
    completed = sum(1 for task in tasks if task.status == TaskStatus.completed)
    failed = sum(1 for task in tasks if task.status == TaskStatus.failed)
    cancelled = sum(1 for task in tasks if task.status == TaskStatus.cancelled)

    sent = send_failed = pending_approval = 0
    joined = already = left = skipped = added = usable = rounds = targets = 0
    failures: list[str] = []
    for task in tasks:
        result = task.result if isinstance(task.result, dict) else {}
        sent += _count(result, "sent")
        send_failed += _count(result, "failed")
        pending_approval += _count(result, "pending_approval")
        joined += _count(result, "joined")
        already += _count(result, "already", "already_in_group")
        left += _count(result, "left")
        skipped += _count(result, "skipped")
        added += _count(result, "added")
        usable += _count(result, "usable")
        rounds += _count(result, "rounds")
        targets += _count(result, "total", "targets")
        if task.status == TaskStatus.failed:
            label = account_label(accounts.get(task.account_id)) or (
                task.account_id.hex[:8] if task.account_id else "—"
            )
            error = (task.error or "未知错误").strip().splitlines()[0][:120]
            failures.append(f"· {label}：{error}")

    type_label = TASK_TYPE_LABELS.get(tasks[0].type, str(tasks[0].type))
    started = min((task.created_at for task in tasks if task.created_at), default=None)
    finished = max((task.completed_at for task in tasks if task.completed_at), default=None)

    lines = [f"【批次完成】{type_label}"]
    head = f"批次 {str(batch_id)[:8]} · {len(tasks)} 个号"
    duration = _duration(started, finished)
    if duration:
        head += f" · 耗时 {duration}"
    lines.append(head)
    lines.append(f"账号：成功 {completed} · 失败 {failed} · 取消 {cancelled}")
    if targets:
        lines.append(f"目标：{targets} 个")
    if sent or send_failed or pending_approval:
        lines.append(f"发送：成功 {sent} 条 · 失败 {send_failed} 条 · 待审批 {pending_approval} 条")
    if joined or already:
        lines.append(f"加群：新加 {joined} · 已在群 {already}")
    if left or skipped:
        lines.append(f"退群：退出 {left} · 本来不在 {skipped}")
    if added:
        lines.append(f"强拉：新增 {added} 人")
    if usable:
        lines.append(f"筛群：{usable} 个值得投放")
    if rounds:
        lines.append(f"轮次：{rounds} 轮")
    lines.append(f"开始：{_local(started)} · 结束：{_local(finished)}")
    if failures:
        lines.append("失败账号：")
        lines.extend(failures[:10])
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
            text = _render(batch_id, tasks, accounts)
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
            resp = await client.post(url, json={"msg_type": "text", "content": {"text": text}})
            data = resp.json()
        code = data.get("code", data.get("StatusCode"))
        if code not in (0, None):
            raise RuntimeError(f"code={code} msg={data.get('msg') or data.get('StatusMessage')}")
        logger.info("批次完成通知已发送 batch=%s tasks=%s", batch_id, len(tasks))
        return True
    except Exception:  # noqa: BLE001 - 通知失败不能影响任务状态流转
        logger.warning("批次完成通知发送失败 batch=%s", batch_id, exc_info=True)
        return False


__all__ = ["NOTIFY_TTL_SECONDS", "notify_batch_complete", "notify_key"]
