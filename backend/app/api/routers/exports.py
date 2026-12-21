"""CSV 导出：账号 / 会话 / 消息 / 任务 / 审计 / 群档案。

契约（docs/API_CONTRACT.md 第 11 节）：
- `GET /api/export/{accounts,dialogs,messages,tasks,audit,group-profiles}.csv`；
- 查询参数与对应列表接口一致（筛选 + `sort`/`order` + `q`），但**不受 page/page_size 影响**：
  导出的就是当前筛选条件下的全部数据；
- 流式响应：`text/csv; charset=utf-8`，首字节是 UTF-8 BOM（Excel 打开中文不乱码），
  附件名形如 `accounts_20260928T130707Z.csv`（UTC 时间戳）；
- 最多 `MAX_EXPORT_ROWS` 行；真实条数与是否截断放在 `X-Export-Total` / `X-Export-Truncated` 头里
  （浏览器要读这两个头，所以显式加了 `Access-Control-Expose-Headers`）；
- 每次导出都写一条 `export.download` 审计：谁在什么时候导了哪张表。

实现细节：响应体是异步生成器，而 FastAPI 的 yield 依赖会在响应开始发送前关闭，
所以**不复用请求级 session**，生成器里自己开一个 SessionFactory 会话，分批（EXPORT_BATCH 行）
查库、逐行 yield，最后在 finally 里关掉会话。任何一批查库失败只记日志并结束流，
不把「已经发出去一半的 CSV」变成 500。
"""

from __future__ import annotations

import csv
import io
import json
import logging
import re
import uuid
import zipfile
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, List, Optional, Sequence

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy import DateTime, case, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import noload

from app.api.deps import (
    assert_account_access,
    assert_dialog_access,
    get_current_user,
    get_session,
    visible_account_ids,
)
from app.api.routers import build_order_by, dedupe, ensure_utc, enum_value
from app.api.routers.accounts import ACCOUNT_SORT_FIELDS
from app.api.routers.audit import AUDIT_SORT_FIELDS
from app.api.routers.dialogs import (
    DIALOG_SORT_FIELDS,
    MESSAGE_SORT_FIELDS,
    _keyword_condition,
    dialog_conditions,
)
from app.api.routers.group_intel import (
    PROFILE_SORT,
    profile_dedup_subquery,
    profile_filter_conditions,
)
from app.api.routers.tasks import TASK_SORT_FIELDS, task_filter_conditions
from app.core.audit import ACTION_LABELS, write_audit
from app.db import SessionFactory
from app.models import (
    ACCOUNT_STATUS_LABELS,
    COLLECT_SOURCE_LABELS,
    CURRENT_TASK_LABELS,
    TASK_STATUS_LABELS,
    TASK_TYPE_LABELS,
    AccountStatus,
    AuditLog,
    Bot,
    CurrentTask,
    Dialog,
    DialogChannel,
    DialogKind,
    GroupProfile,
    Lease,
    Message,
    MessageDirection,
    MessageStatus,
    Task,
    TaskStatus,
    TaskType,
    TgAccount,
    User,
)
from app.schemas import (
    PrivateDialogExportFilter,
    PrivateDialogExportPreviewResponse,
    PrivateDialogExportRequest,
)
from app.services.account_label import account_label

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/export", tags=["export"])

#: 单次导出行数上限：再多就该走数据库直连或分批导，别让一个请求拖住连接池
MAX_EXPORT_ROWS = 50_000
#: 每次查库的行数
EXPORT_BATCH = 1000

DIALOG_CHANNEL_LABELS = {"user_account": "用户号", "bot": "官方 Bot"}
DIALOG_KIND_LABELS = {"private": "私信", "group": "群聊"}
DIRECTION_LABELS = {"incoming": "收到", "outgoing": "发出"}
MESSAGE_STATUS_LABELS = {
    "received": "已接收",
    "pending": "待发送",
    "sent": "已发送",
    "failed": "发送失败",
}
GROUP_KIND_LABELS = {
    "group": "普通群",
    "megagroup": "超级群",
    "channel": "频道",
    "chat": "群聊",
}
GROUP_SEND_PERMISSION_LABELS = {
    "open": "可发言",
    "restricted": "禁言",
    "pending": "待审批",
    "unknown": "未校验",
}
GROUP_PROFILE_SOURCE_LABELS = {
    **COLLECT_SOURCE_LABELS,
    "profile_sync": "资料同步",
    "precise_search": "精准检索",
    "import": "导入",
    "tme_preview": "t.me 公开页",
    "collect_link": "按链接采集",
    "keyword_search": "关键词检索",
    "recommendation": "相似推荐",
    "keyword_watch": "关键词监听",
}


# ---------------- 公共工具 ----------------

_SAFE_TG_HANDLE_RE = re.compile(r"^@[A-Za-z0-9_]{3,64}$")


class _SafeText(str):
    """已校验安全的文本单元格（例如合法 Telegram @username），跳过 CSV 公式转义。"""


def _tg_handle(raw: Optional[str]) -> str:
    """规范化 Telegram 用户名输出为 @username；仅对合法字符集豁免公式转义。"""
    cleaned = (raw or "").strip().lstrip("@")
    if not cleaned:
        return ""
    handle = f"@{cleaned}"
    if _SAFE_TG_HANDLE_RE.match(handle):
        return _SafeText(handle)
    return handle


def _safe_filename_part(name: str, fallback: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\s]+', "_", (name or "").strip())
    return (cleaned or fallback)[:48]


def _iso(value: Optional[datetime]) -> str:
    return value.isoformat() if value else ""


def _cell(value: Any) -> Any:
    """CSV 单元格。

    文本以 = + - @ 开头时 Excel 会当公式执行（CSV 注入），加一个前导单引号；
    数字、None 与已校验的 Telegram @username 原样处理，避免破坏负数或污染 @username。
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, _SafeText):
        return str(value)
    if isinstance(value, str):
        if value[:1] in ("=", "+", "-", "@", "\t", "\r"):
            return "'" + value
        return value
    return value


def _filename(kind: str, ext: str = "csv") -> str:
    stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{kind}_{stamp}.{ext}"


def _csv_response(
    kind: str,
    header: Sequence[str],
    total: int,
    fetch: Callable[[AsyncSession, int, int], Awaitable[List[Sequence[Any]]]],
    *,
    truncated: bool,
) -> StreamingResponse:
    """把「分批取数」包装成带 BOM 的流式 CSV 响应。"""

    async def body():
        yield "\ufeff".encode("utf-8")  # BOM：Excel 打开中文不乱码
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\r\n")
        writer.writerow(list(header))
        yield buffer.getvalue().encode("utf-8")
        buffer.seek(0)
        buffer.truncate(0)

        offset = 0
        emitted = 0
        try:
            async with SessionFactory() as session:
                while emitted < MAX_EXPORT_ROWS:
                    limit = min(EXPORT_BATCH, MAX_EXPORT_ROWS - emitted)
                    try:
                        rows = await fetch(session, offset, limit)
                    except Exception:  # noqa: BLE001 - 头已经发出去了，只能记日志收尾
                        logger.warning("导出 %s 时查询失败，已提前结束流", kind, exc_info=True)
                        return
                    if not rows:
                        return
                    for row in rows:
                        writer.writerow([_cell(value) for value in row])
                        emitted += 1
                    yield buffer.getvalue().encode("utf-8")
                    buffer.seek(0)
                    buffer.truncate(0)
                    if len(rows) < limit:
                        return
                    offset += len(rows)
        except Exception:  # noqa: BLE001
            logger.warning("导出 %s 中途失败", kind, exc_info=True)

    filename = _filename(kind)
    return StreamingResponse(
        body(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Export-Total": str(total),
            "X-Export-Truncated": "true" if truncated else "false",
            # 浏览器要读上面两个头 + 文件名
            "Access-Control-Expose-Headers": "Content-Disposition, X-Export-Total, X-Export-Truncated",
            "Cache-Control": "no-store",
        },
    )


async def _count(session: AsyncSession, stmt) -> int:
    """把带 where / join 的 select 包成 count(*)。"""
    return int(await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)


async def _audit_export(
    session: AsyncSession,
    user: User,
    *,
    kind: str,
    total: int,
    filters: dict,
) -> None:
    await write_audit(
        session,
        action="export.download",
        user_id=user.id,
        target_type="export",
        target_id=kind,
        detail={"kind": kind, "rows": total, "filters": {k: str(v) for k, v in filters.items() if v is not None}},
    )
    await session.commit()


# ---------------- 账号 ----------------

ACCOUNT_HEADER = [
    "手机号(脱敏)", "用户名", "用户ID", "显示名", "号龄(天)", "群数量", "分组", "代理",
    "状态", "状态说明", "当前任务", "最后心跳", "最后检测", "最后错误", "备注",
    "Worker", "租约到期", "建档时间", "账号ID",
]


@router.get("/accounts.csv", summary="导出账号 CSV（带当前筛选条件）")
async def export_accounts(
    group_id: Optional[uuid.UUID] = Query(default=None),
    status_filter: Optional[AccountStatus] = Query(default=None, alias="status"),
    current_task: Optional[CurrentTask] = Query(default=None),
    phone: Optional[str] = Query(default=None),
    keyword: Optional[str] = Query(default=None),
    sort: Optional[str] = Query(default=None),
    order: Optional[str] = Query(default=None),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> StreamingResponse:
    """导出账号表当前筛选结果；operator 只导出分配给他的号。"""
    ids = await visible_account_ids(session, user)
    conditions = []
    if ids is not None:
        conditions.append(TgAccount.id.in_(ids))
    if group_id is not None:
        conditions.append(TgAccount.group_id == group_id)
    if status_filter is not None:
        conditions.append(TgAccount.status == status_filter)
    if current_task is not None:
        conditions.append(TgAccount.current_task == current_task)
    for raw in (phone, keyword):
        if raw and raw.strip():
            pattern = f"%{raw.strip()}%"
            conditions.append(
                or_(
                    TgAccount.phone_masked.ilike(pattern),
                    TgAccount.username.ilike(pattern),
                    TgAccount.display_name.ilike(pattern),
                )
            )

    order_by = build_order_by(
        sort=sort, order=order, mapping=ACCOUNT_SORT_FIELDS,
        default_field="created_at", default_order="desc", tiebreaker=TgAccount.id,
    )
    total = await _count(session, select(TgAccount.id).where(*conditions))

    async def fetch(db: AsyncSession, offset: int, limit: int) -> List[Sequence[Any]]:
        stmt = (
            select(TgAccount, Lease.worker_id, Lease.lease_until)
            .outerjoin(Lease, Lease.account_id == TgAccount.id)
            .where(*conditions)
            .order_by(*order_by)
            .offset(offset)
            .limit(limit)
        )
        rows = (await db.execute(stmt)).all()
        out = []
        for account, worker_id, lease_until in rows:
            status_value = enum_value(account.status)
            out.append(
                [
                    account.phone_masked, account.username, account.tg_user_id, account.display_name,
                    account.age_days, account.group_count,
                    account.group.name if account.group else "",
                    account.proxy.endpoint if account.proxy else "",
                    ACCOUNT_STATUS_LABELS.get(status_value, status_value), account.status_reason,
                    CURRENT_TASK_LABELS.get(enum_value(account.current_task), ""),
                    _iso(account.last_heartbeat), _iso(account.last_checked_at), account.last_error,
                    account.remark, worker_id or "", _iso(lease_until), _iso(account.created_at),
                    str(account.id),
                ]
            )
        return out

    await _audit_export(
        session, user, kind="accounts", total=total,
        filters={"group_id": group_id, "status": status_filter, "current_task": current_task, "phone": phone, "keyword": keyword},
    )
    return _csv_response("accounts", ACCOUNT_HEADER, total, fetch, truncated=total > MAX_EXPORT_ROWS)


# ---------------- 会话 ----------------

DIALOG_HEADER = [
    "会话ID", "通道", "类型", "账号", "标题", "用户名", "对方", "成员数", "未读",
    "最近消息时间", "最近消息预览", "置顶", "建档时间",
]


@router.get("/dialogs.csv", summary="导出会话 CSV")
async def export_dialogs(
    channel: Optional[DialogChannel] = Query(default=None),
    kind: Optional[DialogKind] = Query(default=None),
    account_id: Optional[uuid.UUID] = Query(default=None),
    bot_id: Optional[uuid.UUID] = Query(default=None),
    keyword: Optional[str] = Query(default=None, description="标题 / 对方 / 用户名 / 最近预览 / 消息正文"),
    q: Optional[str] = Query(default=None, description="keyword 的别名"),
    only_unread: bool = Query(default=False),
    sort: Optional[str] = Query(default=None),
    order: Optional[str] = Query(default=None),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> StreamingResponse:
    """导出会话；`q` / `keyword` 跨标题与正文搜索（与列表接口同口径）。"""
    ids = await visible_account_ids(session, user)
    conditions = dialog_conditions(ids)
    if channel is not None:
        conditions.append(Dialog.channel == channel)
    if kind is not None:
        conditions.append(Dialog.kind == kind)
    if account_id is not None:
        await assert_account_access(session, user, account_id)
        conditions.append(Dialog.account_id == account_id)
    if bot_id is not None:
        conditions.append(Dialog.bot_id == bot_id)
    if only_unread:
        conditions.append(Dialog.unread_count > 0)
    for raw in (q, keyword):
        if raw and raw.strip():
            pattern = f"%{raw.strip()}%"
            conditions.append(
                or_(
                    Dialog.title.ilike(pattern),
                    Dialog.peer_display.ilike(pattern),
                    Dialog.username.ilike(pattern),
                    Dialog.last_message_preview.ilike(pattern),
                    Dialog.id.in_(select(Message.dialog_id).where(Message.body.ilike(pattern)).limit(500)),
                )
            )

    order_by = build_order_by(
        sort=sort, order=order, mapping=DIALOG_SORT_FIELDS,
        default_field="last_message_at", default_order="desc", nulls_last=True, tiebreaker=Dialog.id,
    )
    total = await _count(session, select(Dialog).where(*conditions))

    async def fetch(db: AsyncSession, offset: int, limit: int) -> List[Sequence[Any]]:
        stmt = (
            select(Dialog, TgAccount.phone_masked)
            .outerjoin(TgAccount, TgAccount.id == Dialog.account_id)
            .where(*conditions)
            .order_by(*order_by)
            .offset(offset)
            .limit(limit)
        )
        rows = (await db.execute(stmt)).all()
        return [
            [
                str(dialog.id),
                DIALOG_CHANNEL_LABELS.get(enum_value(dialog.channel), ""),
                DIALOG_KIND_LABELS.get(enum_value(dialog.kind), ""),
                phone_masked or "",
                dialog.title, dialog.username, dialog.peer_display, dialog.member_count,
                dialog.unread_count, _iso(dialog.last_message_at), dialog.last_message_preview,
                dialog.is_pinned, _iso(dialog.created_at),
            ]
            for dialog, phone_masked in rows
        ]

    await _audit_export(
        session, user, kind="dialogs", total=total,
        filters={"channel": channel, "kind": kind, "account_id": account_id, "bot_id": bot_id, "q": q or keyword},
    )
    return _csv_response("dialogs", DIALOG_HEADER, total, fetch, truncated=total > MAX_EXPORT_ROWS)


# ---------------- 消息 ----------------

MESSAGE_HEADER = [
    "时间", "会话标题", "账号", "通道", "方向", "状态", "发送人", "正文",
    "有媒体", "媒体类型", "TG消息ID", "会话ID", "消息ID",
]


def _message_conditions(
    ids: Optional[List[uuid.UUID]],
    *,
    q: Optional[str],
    channel: Optional[DialogChannel],
    kind: Optional[DialogKind],
    account_id: Optional[uuid.UUID],
    dialog_id: Optional[uuid.UUID],
    direction: Optional[MessageDirection],
    status_filter: Optional[MessageStatus],
) -> list:
    """消息的筛选条件；可见范围靠 join dialogs 判定（用户号会话跟着账号分配走）。"""
    conditions = []
    if ids is not None:
        conditions.append((Dialog.channel == DialogChannel.bot) | (Dialog.account_id.in_(ids)))
    if dialog_id is not None:
        conditions.append(Message.dialog_id == dialog_id)
    if account_id is not None:
        conditions.append(Dialog.account_id == account_id)
    if channel is not None:
        conditions.append(Message.channel == channel)
    if kind is not None:
        conditions.append(Dialog.kind == kind)
    if direction is not None:
        conditions.append(Message.direction == direction)
    if status_filter is not None:
        conditions.append(Message.status == status_filter)
    if q and q.strip():
        conditions.append(Message.body.ilike(f"%{q.strip()}%"))
    return conditions


@router.get("/messages.csv", summary="导出消息 CSV（支持正文搜索 q=）")
async def export_messages(
    q: Optional[str] = Query(default=None, description="正文关键词"),
    channel: Optional[DialogChannel] = Query(default=None),
    kind: Optional[DialogKind] = Query(default=None),
    account_id: Optional[uuid.UUID] = Query(default=None),
    dialog_id: Optional[uuid.UUID] = Query(default=None),
    direction: Optional[MessageDirection] = Query(default=None),
    status_filter: Optional[MessageStatus] = Query(default=None, alias="status"),
    sort: Optional[str] = Query(default=None),
    order: Optional[str] = Query(default=None),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> StreamingResponse:
    """导出消息；带 `dialog_id` 时会先校验该会话是否可见（越权 403）。"""
    if dialog_id is not None:
        dialog = await session.scalar(select(Dialog).where(Dialog.id == dialog_id))
        if dialog is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在")
        await assert_dialog_access(session, user, dialog)
    if account_id is not None:
        await assert_account_access(session, user, account_id)

    ids = await visible_account_ids(session, user)
    conditions = _message_conditions(
        ids, q=q, channel=channel, kind=kind, account_id=account_id,
        dialog_id=dialog_id, direction=direction, status_filter=status_filter,
    )
    order_by = build_order_by(
        sort=sort, order=order, mapping=MESSAGE_SORT_FIELDS,
        default_field="created_at", default_order="desc", tiebreaker=Message.id,
    )
    total = await _count(
        session, select(Message.id).join(Dialog, Dialog.id == Message.dialog_id).where(*conditions)
    )

    async def fetch(db: AsyncSession, offset: int, limit: int) -> List[Sequence[Any]]:
        stmt = (
            select(Message, Dialog.title, TgAccount.phone_masked)
            .join(Dialog, Dialog.id == Message.dialog_id)
            .outerjoin(TgAccount, TgAccount.id == Dialog.account_id)
            .where(*conditions)
            .order_by(*order_by)
            .offset(offset)
            .limit(limit)
        )
        rows = (await db.execute(stmt)).all()
        return [
            [
                _iso(message.created_at), title, phone_masked or "",
                DIALOG_CHANNEL_LABELS.get(enum_value(message.channel), ""),
                DIRECTION_LABELS.get(enum_value(message.direction), ""),
                MESSAGE_STATUS_LABELS.get(enum_value(message.status), ""),
                message.sender_name, message.body, message.has_media, message.media_type,
                message.tg_message_id, str(message.dialog_id), str(message.id),
            ]
            for message, title, phone_masked in rows
        ]

    await _audit_export(
        session, user, kind="messages", total=total,
        filters={"q": q, "channel": channel, "dialog_id": dialog_id, "account_id": account_id},
    )
    return _csv_response("messages", MESSAGE_HEADER, total, fetch, truncated=total > MAX_EXPORT_ROWS)


# ---------------- 任务 ----------------

TASK_HEADER = [
    "建档时间", "类型", "状态", "账号", "Bot", "优先级", "尝试次数", "最大尝试", "Worker",
    "错误", "下次执行", "开始时间", "完成时间", "创建人", "任务ID",
]


@router.get("/tasks.csv", summary="导出任务 CSV")
async def export_tasks(
    status_filter: Optional[TaskStatus] = Query(default=None, alias="status"),
    type_filter: Optional[TaskType] = Query(default=None, alias="type"),
    account_id: Optional[uuid.UUID] = Query(default=None),
    bot_id: Optional[uuid.UUID] = Query(default=None),
    only_failed: bool = Query(default=False),
    sort: Optional[str] = Query(default=None),
    order: Optional[str] = Query(default=None),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> StreamingResponse:
    """导出任务；operator 只导出自己号上的任务（Bot 任务对他不可见）。"""
    ids = await visible_account_ids(session, user)
    conditions = task_filter_conditions(ids, status_filter, type_filter, account_id, bot_id, only_failed)
    order_by = build_order_by(
        sort=sort, order=order, mapping=TASK_SORT_FIELDS,
        default_field="created_at", default_order="desc", tiebreaker=Task.id,
    )
    total = await _count(session, select(Task.id).where(*conditions))

    async def fetch(db: AsyncSession, offset: int, limit: int) -> List[Sequence[Any]]:
        stmt = (
            select(Task, TgAccount.phone_masked, Bot.name, User.username)
            .outerjoin(TgAccount, TgAccount.id == Task.account_id)
            .outerjoin(Bot, Bot.id == Task.bot_id)
            .outerjoin(User, User.id == Task.created_by)
            .where(*conditions)
            .order_by(*order_by)
            .offset(offset)
            .limit(limit)
        )
        rows = (await db.execute(stmt)).all()
        out = []
        for task, phone_masked, bot_name, username in rows:
            type_value = enum_value(task.type)
            status_value = enum_value(task.status)
            out.append(
                [
                    _iso(task.created_at), TASK_TYPE_LABELS.get(type_value, type_value),
                    TASK_STATUS_LABELS.get(status_value, status_value),
                    phone_masked or "", bot_name or "", task.priority, task.attempts, task.max_attempts,
                    task.worker_id or "", task.error, _iso(task.next_run_at), _iso(task.started_at),
                    _iso(task.completed_at), username or "", str(task.id),
                ]
            )
        return out

    await _audit_export(
        session, user, kind="tasks", total=total,
        filters={"status": status_filter, "type": type_filter, "account_id": account_id, "only_failed": only_failed},
    )
    return _csv_response("tasks", TASK_HEADER, total, fetch, truncated=total > MAX_EXPORT_ROWS)


# ---------------- 审计 ----------------

AUDIT_HEADER = ["时间", "动作", "动作名", "操作人", "账号", "目标类型", "目标ID", "详情", "IP"]


@router.get("/audit.csv", summary="导出审计 CSV")
async def export_audit(
    action: Optional[str] = Query(default=None),
    user_id: Optional[uuid.UUID] = Query(default=None),
    account_id: Optional[uuid.UUID] = Query(default=None),
    bot_id: Optional[uuid.UUID] = Query(default=None),
    from_: Optional[datetime] = Query(default=None, alias="from", description="ISO8601，created_at >= from"),
    to: Optional[datetime] = Query(default=None, description="ISO8601，created_at <= to"),
    sort: Optional[str] = Query(default=None),
    order: Optional[str] = Query(default=None),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> StreamingResponse:
    """导出审计；operator 只导出与自己相关的记录（自己操作的或自己号上的）。

    时间范围参数与列表接口一致（`from`/`to`，作用在 created_at 上，闭区间）。
    """
    conditions = []
    ids = await visible_account_ids(session, user)
    if ids is not None:
        conditions.append(or_(AuditLog.user_id == user.id, AuditLog.account_id.in_(ids)))
    if action:
        conditions.append(AuditLog.action == action)
    if user_id is not None:
        conditions.append(AuditLog.user_id == user_id)
    if account_id is not None:
        conditions.append(AuditLog.account_id == account_id)
    if bot_id is not None:
        conditions.append(AuditLog.bot_id == bot_id)
    if from_ is not None or to is not None:
        start, end = ensure_utc(from_), ensure_utc(to)
        if start is not None and end is not None and start > end:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="时间范围不合法：from 不能晚于 to"
            )
        if start is not None:
            conditions.append(AuditLog.created_at >= start)
        if end is not None:
            conditions.append(AuditLog.created_at <= end)

    order_by = build_order_by(
        sort=sort, order=order, mapping=AUDIT_SORT_FIELDS,
        default_field="created_at", default_order="desc", tiebreaker=AuditLog.id,
    )
    total = await _count(session, select(AuditLog.id).where(*conditions))

    async def fetch(db: AsyncSession, offset: int, limit: int) -> List[Sequence[Any]]:
        stmt = (
            select(AuditLog, User.username, TgAccount.phone_masked)
            .outerjoin(User, User.id == AuditLog.user_id)
            .outerjoin(TgAccount, TgAccount.id == AuditLog.account_id)
            .where(*conditions)
            .order_by(*order_by)
            .offset(offset)
            .limit(limit)
        )
        rows = (await db.execute(stmt)).all()
        out = []
        for log, username, phone_masked in rows:
            detail = ""
            if log.detail is not None:
                try:
                    detail = json.dumps(log.detail, ensure_ascii=False)
                except (TypeError, ValueError):
                    detail = str(log.detail)
            out.append(
                [
                    _iso(log.created_at), log.action, ACTION_LABELS.get(log.action, log.action),
                    username or "", phone_masked or "", log.target_type, log.target_id,
                    detail, log.client_ip,
                ]
            )
        return out

    await _audit_export(
        session, user, kind="audit", total=total,
        filters={"action": action, "user_id": user_id, "account_id": account_id, "from": from_, "to": to},
    )
    return _csv_response("audit", AUDIT_HEADER, total, fetch, truncated=total > MAX_EXPORT_ROWS)


# ---------------- 群档案 ----------------

GROUP_PROFILE_HEADER = [
    "群名", "用户名", "群ID", "群链接", "邀请链接", "类型", "语言", "国家/地区",
    "发言权限", "需入群审批", "是否公开", "成员数", "已采成员", "简介", "来源",
    "采集时间", "最近校验时间",
]


def _group_profile_row(profile: GroupProfile) -> list[Any]:
    """把一条 GroupProfile 转为 CSV 导出行（Excel 友好：中文标签、无 @ 用户名、可点击群链接）。"""
    username = (profile.username or "").strip().lstrip("@")
    invite_link = (profile.invite_link or "").strip()
    group_link = invite_link or (f"https://t.me/{username}" if username else "")
    kind_value = (profile.kind or "").strip()
    perm_value = (profile.send_permission or "").strip()
    source_value = (profile.source or "").strip()
    return [
        profile.title or "",
        username,
        profile.tg_chat_id,
        group_link,
        invite_link,
        GROUP_KIND_LABELS.get(kind_value, kind_value),
        profile.language or "",
        profile.country or "",
        GROUP_SEND_PERMISSION_LABELS.get(perm_value, perm_value) if perm_value else "",
        profile.join_request,
        profile.is_public,
        profile.member_count,
        profile.member_sampled,
        profile.about or "",
        GROUP_PROFILE_SOURCE_LABELS.get(source_value, source_value),
        _iso(profile.collected_at),
        _iso(profile.last_verified_at),
    ]


@router.get("/group-profiles.csv", summary="导出群档案 CSV（支持筛选或全量导出）")
async def export_group_profiles(
    q: Optional[str] = Query(default=None, description="按群名/用户名/简介搜索"),
    keyword: Optional[str] = Query(default=None, description="q 的别名"),
    account_id: Optional[uuid.UUID] = Query(default=None),
    kind: Optional[str] = Query(default=None, description="按群类型过滤，如 megagroup / group / chat / channel"),
    country: Optional[str] = Query(default=None, description="按国家/地区代码过滤，如 TH / VN"),
    language: Optional[str] = Query(default=None, description="按语言代码过滤，如 th / vi / en"),
    country_source: Optional[str] = Query(
        default=None, description="按国家来源过滤：target 检索目标回填 / inferred 文本推断"
    ),
    min_members: Optional[int] = Query(default=None, ge=0),
    public_only: bool = Query(default=False, description="只看有公开用户名的群"),
    speakable: bool = Query(
        default=False,
        description="只看能发言的讨论组/聊天室：排除频道、受限群与已禁言的群",
    ),
    sort: Optional[str] = Query(default=None),
    order: Optional[str] = Query(default=None),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> StreamingResponse:
    """导出群档案当前筛选结果（不传筛选参数则全量导出），与列表接口同口径去重与排序。"""
    effective_q = q if (q and q.strip()) else keyword
    ids = await visible_account_ids(session, user)
    conditions, _ = profile_filter_conditions(
        ids,
        q=effective_q,
        account_id=account_id,
        kind=kind,
        country=country,
        language=language,
        country_source=country_source,
        min_members=min_members,
        public_only=public_only,
        speakable=speakable,
    )
    order_by = build_order_by(
        sort=sort,
        order=order,
        mapping=PROFILE_SORT,
        default_field="member_count",
        default_order="desc",
        nulls_last=True,
        tiebreaker=GroupProfile.id,
    )
    total = int(
        await session.scalar(
            select(func.count(func.distinct(GroupProfile.tg_chat_id))).where(*conditions)
        )
        or 0
    )

    async def fetch(db: AsyncSession, offset: int, limit: int) -> List[Sequence[Any]]:
        per_chat = profile_dedup_subquery(conditions)
        stmt = (
            select(GroupProfile)
            .where(GroupProfile.id.in_(select(per_chat.c.id)))
            .order_by(*order_by)
            .offset(offset)
            .limit(limit)
        )
        rows = (await db.scalars(stmt)).all()
        return [_group_profile_row(profile) for profile in rows]

    await _audit_export(
        session,
        user,
        kind="group_profiles",
        total=total,
        filters={
            "q": effective_q.strip() if effective_q and effective_q.strip() else None,
            "account_id": account_id,
            "kind": kind,
            "country": country,
            "language": language,
            "country_source": country_source,
            "min_members": min_members,
            "public_only": public_only if public_only else None,
            "speakable": speakable if speakable else None,
        },
    )
    return _csv_response(
        "group_profiles",
        GROUP_PROFILE_HEADER,
        total,
        fetch,
        truncated=total > MAX_EXPORT_ROWS,
    )


# ---------------- 私信（对象清单 / 私聊记录 CSV / 按会话分文件 ZIP） ----------------

PRIVATE_CONTACT_HEADER = [
    "对方@username",
    "对方TG ID",
    "对方昵称",
    "归属通道",
    "我方账号",
    "我方账号备注",
    "我方账号@username",
    "我方账号TG ID",
    "系统账号ID",
    "我方Bot",
    "我方Bot TG ID",
    "系统Bot ID",
    "已入库消息数",
    "未读数",
    "最近消息时间",
    "最近消息预览",
    "置顶",
    "建档时间",
    "会话ID",
]

PRIVATE_MESSAGE_HEADER = [
    "消息时间",
    "对方@username",
    "对方TG ID",
    "对方昵称",
    "归属通道",
    "我方账号",
    "我方账号备注",
    "我方账号@username",
    "我方账号TG ID",
    "系统账号ID",
    "我方Bot",
    "我方Bot TG ID",
    "系统Bot ID",
    "方向",
    "状态",
    "发送人",
    "发送人TG ID",
    "消息正文",
    "有媒体",
    "媒体类型",
    "TG消息ID",
    "回复消息ID",
    "会话ID",
    "消息ID",
]


def _has_username_condition():
    return Dialog.username.is_not(None) & (func.length(func.trim(func.ltrim(Dialog.username, "@"))) > 0)


def _message_effective_time_expr():
    """SQL 层消息真实时间：优先 raw->>'date'（Telegram 原始发送时间），回落 created_at。"""
    raw_date = Message.raw["date"].astext
    parsed_raw = case(
        (raw_date.op("~")(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}"), cast(raw_date, DateTime(timezone=True))),
        else_=None,
    )
    return func.coalesce(parsed_raw, Message.created_at)


_PRIVATE_EXPORT_LOAD_OPTIONS = (
    noload(Dialog.account),
    noload(Dialog.bot),
    noload(TgAccount.group),
    noload(TgAccount.proxy),
)


def _message_effective_time(message: Message) -> Optional[datetime]:
    raw = message.raw if isinstance(message.raw, dict) else None
    raw_date = raw.get("date") if raw else None
    if isinstance(raw_date, str) and raw_date.strip():
        try:
            parsed = datetime.fromisoformat(raw_date.strip().replace("Z", "+00:00"))
            return ensure_utc(parsed)
        except ValueError:
            pass
    return message.created_at


def _owner_columns(
    dialog: Dialog, account: Optional[TgAccount], bot: Optional[Bot]
) -> tuple[str, Any, str, Any, Optional[int], str, Any, Optional[int], str]:
    channel_value = enum_value(dialog.channel)
    channel_label = DIALOG_CHANNEL_LABELS.get(channel_value, channel_value)
    if account is not None:
        raw_label = account_label(account) or ""
        acc_display: Any = _tg_handle(raw_label) if raw_label.startswith("@") else raw_label
        acc_remark = account.remark or ""
        acc_handle: Any = _tg_handle(account.username)
        acc_tg_id = account.tg_user_id
        acc_uuid = str(account.id)
    else:
        acc_display = ""
        acc_remark = ""
        acc_handle = ""
        acc_tg_id = None
        acc_uuid = str(dialog.account_id) if dialog.account_id else ""

    if bot is not None:
        bot_display: Any = _tg_handle(bot.bot_username) if bot.bot_username else (bot.name or "")
        bot_tg_id = bot.bot_tg_id
        bot_uuid = str(bot.id)
    else:
        bot_display = ""
        bot_tg_id = None
        bot_uuid = str(dialog.bot_id) if dialog.bot_id else ""

    return (
        channel_label,
        acc_display,
        acc_remark,
        acc_handle,
        acc_tg_id,
        acc_uuid,
        bot_display,
        bot_tg_id,
        bot_uuid,
    )


def _private_contact_row(
    dialog: Dialog,
    account: Optional[TgAccount],
    bot: Optional[Bot],
    message_count: int,
) -> list[Any]:
    peer_name = (dialog.title or dialog.peer_display or "").strip()
    (
        channel_label,
        acc_display,
        acc_remark,
        acc_handle,
        acc_tg_id,
        acc_uuid,
        bot_display,
        bot_tg_id,
        bot_uuid,
    ) = _owner_columns(dialog, account, bot)
    return [
        _tg_handle(dialog.username),
        dialog.tg_chat_id,
        peer_name,
        channel_label,
        acc_display,
        acc_remark,
        acc_handle,
        acc_tg_id,
        acc_uuid,
        bot_display,
        bot_tg_id,
        bot_uuid,
        int(message_count),
        dialog.unread_count,
        _iso(dialog.last_message_at),
        dialog.last_message_preview or "",
        dialog.is_pinned,
        _iso(dialog.created_at),
        str(dialog.id),
    ]


def _private_message_row(
    message: Message,
    dialog: Dialog,
    account: Optional[TgAccount],
    bot: Optional[Bot],
) -> list[Any]:
    peer_name = (dialog.title or dialog.peer_display or "").strip()
    (
        channel_label,
        acc_display,
        acc_remark,
        acc_handle,
        acc_tg_id,
        acc_uuid,
        bot_display,
        bot_tg_id,
        bot_uuid,
    ) = _owner_columns(dialog, account, bot)
    return [
        _iso(_message_effective_time(message)),
        _tg_handle(dialog.username),
        dialog.tg_chat_id,
        peer_name,
        channel_label,
        acc_display,
        acc_remark,
        acc_handle,
        acc_tg_id,
        acc_uuid,
        bot_display,
        bot_tg_id,
        bot_uuid,
        DIRECTION_LABELS.get(enum_value(message.direction), enum_value(message.direction)),
        MESSAGE_STATUS_LABELS.get(enum_value(message.status), enum_value(message.status)),
        message.sender_name or "",
        message.sender_tg_id,
        message.body or "",
        message.has_media,
        message.media_type or "",
        message.tg_message_id,
        message.reply_to_tg_message_id,
        str(dialog.id),
        str(message.id),
    ]


def _private_message_time_conditions(
    start: Optional[datetime], end: Optional[datetime]
) -> list[Any]:
    conds: list[Any] = []
    if start is not None or end is not None:
        time_expr = _message_effective_time_expr()
        if start is not None:
            conds.append(time_expr >= start)
        if end is not None:
            conds.append(time_expr <= end)
    return conds


#: 每次 IN 查询的会话 ID 批大小：显式用 dialogs.id 列表驱动 ix_messages_dialog_id 索引，
#: 避免 messages 表百万行级（绝大部分是群消息）时规划器对 JOIN dialogs 误选全表扫描。
_DIALOG_ID_CHUNK = 200


async def _count_messages_for_dialogs(
    session: AsyncSession,
    dialog_ids: Sequence[uuid.UUID],
    msg_time_conds: Sequence[Any],
) -> int:
    """按已命中的私信 dialog_ids 分批计数消息，强制走 ix_messages_dialog_id 索引。"""
    if not dialog_ids:
        return 0
    total = 0
    for i in range(0, len(dialog_ids), _DIALOG_ID_CHUNK):
        chunk = dialog_ids[i : i + _DIALOG_ID_CHUNK]
        cnt = await session.scalar(
            select(func.count(Message.id)).where(Message.dialog_id.in_(chunk), *msg_time_conds)
        )
        total += int(cnt or 0)
    return total


async def _counts_by_dialog_for_ids(
    session: AsyncSession,
    dialog_ids: Sequence[uuid.UUID],
    msg_time_conds: Sequence[Any],
) -> dict[uuid.UUID, int]:
    """按 dialog_id 聚合消息数（分批走 ix_messages_dialog_id 索引）。"""
    counts: dict[uuid.UUID, int] = {}
    for i in range(0, len(dialog_ids), _DIALOG_ID_CHUNK):
        chunk = dialog_ids[i : i + _DIALOG_ID_CHUNK]
        rows = (
            await session.execute(
                select(Message.dialog_id, func.count(Message.id))
                .where(Message.dialog_id.in_(chunk), *msg_time_conds)
                .group_by(Message.dialog_id)
            )
        ).all()
        for did, cnt in rows:
            counts[did] = int(cnt or 0)
    return counts


async def _iter_private_messages_for_dialogs(
    db: AsyncSession,
    ordered_dialog_ids: Sequence[uuid.UUID],
    msg_time_conds: Sequence[Any],
    *,
    max_rows: int = MAX_EXPORT_ROWS,
):
    """按会话既定顺序逐批产出 (Message, Dialog, TgAccount, Bot)。

    所有 messages 查询均以小批 dialog_id IN (...) 直接命中 ix_messages_dialog_id，
    绝不与 dialogs 做大表 JOIN，避免在千万级群消息库上退化为全表扫描。
    """
    time_expr = _message_effective_time_expr()
    msg_order = [
        time_expr.asc(),
        Message.tg_message_id.asc().nulls_last(),
        Message.id.asc(),
    ]
    emitted = 0

    for i in range(0, len(ordered_dialog_ids), _DIALOG_ID_CHUNK):
        if emitted >= max_rows:
            return
        chunk_ids = list(ordered_dialog_ids[i : i + _DIALOG_ID_CHUNK])
        meta_rows = (
            await db.execute(
                select(Dialog, TgAccount, Bot)
                .options(*_PRIVATE_EXPORT_LOAD_OPTIONS)
                .outerjoin(TgAccount, TgAccount.id == Dialog.account_id)
                .outerjoin(Bot, Bot.id == Dialog.bot_id)
                .where(Dialog.id.in_(chunk_ids))
            )
        ).all()
        meta_by_id = {dialog.id: (dialog, acc, bot) for dialog, acc, bot in meta_rows}
        counts = await _counts_by_dialog_for_ids(db, chunk_ids, msg_time_conds)

        # 按预估消息量把小会话合批、大会话单独分页拉取，既减少往返又防止单批内存过大
        mini_batch: list[uuid.UUID] = []
        mini_est = 0

        async def _emit_mini_batch(batch_ids: list[uuid.UUID]) -> None:
            nonlocal emitted
            if not batch_ids or emitted >= max_rows:
                return
            rank = {did: idx for idx, did in enumerate(batch_ids)}
            if len(batch_ids) == 1 and counts.get(batch_ids[0], 0) > EXPORT_BATCH:
                did = batch_ids[0]
                meta = meta_by_id.get(did)
                if meta is None:
                    return
                offset = 0
                while emitted < max_rows:
                    limit = min(EXPORT_BATCH, max_rows - emitted)
                    msgs = list(
                        (
                            await db.scalars(
                                select(Message)
                                .where(Message.dialog_id == did, *msg_time_conds)
                                .order_by(*msg_order)
                                .offset(offset)
                                .limit(limit)
                            )
                        ).all()
                    )
                    if not msgs:
                        break
                    dialog_obj, acc_obj, bot_obj = meta
                    for msg in msgs:
                        yield_item = (msg, dialog_obj, acc_obj, bot_obj)
                        batch_out.append(yield_item)
                        emitted += 1
                    if len(msgs) < limit:
                        break
                    offset += len(msgs)
                return

            limit = max_rows - emitted
            msgs = list(
                (
                    await db.scalars(
                        select(Message)
                        .where(Message.dialog_id.in_(batch_ids), *msg_time_conds)
                        .order_by(*msg_order)
                        .limit(limit)
                    )
                ).all()
            )
            # Python sort 稳定：先按会话顺序归组，同会话内保持 SQL 的时间正序
            msgs.sort(key=lambda m: rank.get(m.dialog_id, 0))
            for msg in msgs:
                if emitted >= max_rows:
                    break
                meta = meta_by_id.get(msg.dialog_id)
                if meta is None:
                    continue
                dialog_obj, acc_obj, bot_obj = meta
                batch_out.append((msg, dialog_obj, acc_obj, bot_obj))
                emitted += 1

        for did in chunk_ids:
            est = counts.get(did, 0)
            if est <= 0 or did not in meta_by_id:
                continue
            if est > EXPORT_BATCH:
                if mini_batch:
                    batch_out: list[tuple[Message, Dialog, Optional[TgAccount], Optional[Bot]]] = []
                    await _emit_mini_batch(mini_batch)
                    if batch_out:
                        yield batch_out
                    mini_batch = []
                    mini_est = 0
                batch_out = []
                await _emit_mini_batch([did])
                if batch_out:
                    yield batch_out
                continue
            if mini_batch and mini_est + est > EXPORT_BATCH:
                batch_out = []
                await _emit_mini_batch(mini_batch)
                if batch_out:
                    yield batch_out
                mini_batch = []
                mini_est = 0
            mini_batch.append(did)
            mini_est += est

        if mini_batch and emitted < max_rows:
            batch_out = []
            await _emit_mini_batch(mini_batch)
            if batch_out:
                yield batch_out


async def _resolve_private_dialog_filter(
    session: AsyncSession,
    user: User,
    payload: PrivateDialogExportFilter,
) -> tuple[list[Any], Optional[datetime], Optional[datetime], Optional[List[uuid.UUID]]]:
    start, end = ensure_utc(payload.from_), ensure_utc(payload.to)
    if start is not None and end is not None and start > end:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="时间范围不合法：from 不能晚于 to",
        )
    if payload.account_id is not None:
        await assert_account_access(session, user, payload.account_id)

    ids = await visible_account_ids(session, user)
    wanted: Optional[List[uuid.UUID]] = None
    if payload.dialog_ids is not None:
        wanted = dedupe(payload.dialog_ids)
        if not wanted:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="请至少选择一个私信会话，或省略 dialog_ids 以按筛选条件导出",
            )
        if ids is not None:
            allowed_set = set(ids)
            check_rows = (
                await session.execute(
                    select(Dialog.id, Dialog.channel, Dialog.account_id).where(Dialog.id.in_(wanted))
                )
            ).all()
            for _dialog_id, ch, acc_id in check_rows:
                if enum_value(ch) != DialogChannel.bot.value and (acc_id is None or acc_id not in allowed_set):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="没有权限导出部分选中的会话",
                    )

    conditions: list[Any] = [Dialog.kind == DialogKind.private, *dialog_conditions(ids)]
    if wanted is not None:
        conditions.append(Dialog.id.in_(wanted))
    if payload.channel is not None:
        conditions.append(Dialog.channel == payload.channel)
    if payload.account_id is not None:
        conditions.append(Dialog.account_id == payload.account_id)
    if payload.bot_id is not None:
        conditions.append(Dialog.bot_id == payload.bot_id)
    if payload.only_unread:
        conditions.append(Dialog.unread_count > 0)
    if payload.only_with_username:
        conditions.append(_has_username_condition())
    for raw in (payload.q, payload.keyword):
        kw = _keyword_condition(raw)
        if kw is not None:
            conditions.append(kw)

    return conditions, start, end, wanted


@router.post(
    "/private-dialogs/preview",
    response_model=PrivateDialogExportPreviewResponse,
    summary="私信导出前实时统计（命中会话数 / 含 @username 数 / 消息数 / 未同步历史会话）",
)
async def preview_private_dialogs_export(
    payload: PrivateDialogExportFilter,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> PrivateDialogExportPreviewResponse:
    """导出弹窗实时预览本次导出的覆盖范围，并标出本地尚无历史消息的用户号私信。"""
    conditions, start, end, _wanted = await _resolve_private_dialog_filter(session, user, payload)
    msg_time_conds = _private_message_time_conditions(start, end)

    dialog_count = int(
        await session.scalar(select(func.count(Dialog.id)).where(*conditions)) or 0
    )
    with_username_count = int(
        await session.scalar(
            select(func.count(Dialog.id)).where(*conditions, _has_username_condition())
        )
        or 0
    )
    bot_dialog_count = int(
        await session.scalar(
            select(func.count(Dialog.id)).where(*conditions, Dialog.channel == DialogChannel.bot)
        )
        or 0
    )

    # 先通过 Index Only Scan 挑出确有消息的私信 dialog_id，再分批走 ix_messages_dialog_id 计数
    has_messages_exists = select(Message.id).where(Message.dialog_id == Dialog.id).exists()
    synced_dialog_ids = list(
        (await session.scalars(select(Dialog.id).where(*conditions, has_messages_exists))).all()
    )
    message_count = await _count_messages_for_dialogs(session, synced_dialog_ids, msg_time_conds)

    no_messages_exists = ~has_messages_exists
    unsynced_conditions = [
        *conditions,
        Dialog.channel == DialogChannel.user_account,
        Dialog.account_id.is_not(None),
        no_messages_exists,
    ]
    unsynced_user_dialog_count = int(
        await session.scalar(select(func.count(Dialog.id)).where(*unsynced_conditions)) or 0
    )
    unsynced_user_dialog_ids = list(
        (
            await session.scalars(
                select(Dialog.id)
                .where(*unsynced_conditions)
                .order_by(Dialog.last_message_at.desc().nulls_last(), Dialog.id.desc())
                .limit(200)
            )
        ).all()
    )

    return PrivateDialogExportPreviewResponse(
        dialog_count=dialog_count,
        with_username_count=with_username_count,
        message_count=message_count,
        unsynced_user_dialog_count=unsynced_user_dialog_count,
        unsynced_user_dialog_ids=unsynced_user_dialog_ids,
        bot_dialog_count=bot_dialog_count,
        truncated=message_count > MAX_EXPORT_ROWS or dialog_count > MAX_EXPORT_ROWS,
    )


def _write_csv_bytes(header: Sequence[str], rows: Sequence[Sequence[Any]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(list(header))
    for row in rows:
        writer.writerow([_cell(val) for val in row])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


@router.post(
    "/private-dialogs",
    summary="导出私信（对象清单 CSV / 私聊记录汇总 CSV / 按会话分文件 ZIP）",
)
async def export_private_dialogs(
    payload: PrivateDialogExportRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> StreamingResponse:
    """导出「会话 → 私信」勾选或筛选后的对象清单与聊天记录。

    - `mode=contacts_csv`：每会话一行，含对方 `@username`、对方 TG ID、我方账号/Bot 全套标识与消息统计；
    - `mode=messages_csv`：逐条私聊记录汇总为单张 CSV，按会话与消息真实时间正序；
    - `mode=messages_zip`：压缩包，含 `contacts.csv` + `chats/<对方>_<tg_chat_id>_<短ID>.csv` + `manifest.json`。
    """
    conditions, start, end, wanted = await _resolve_private_dialog_filter(session, user, payload)
    msg_time_conds = _private_message_time_conditions(start, end)
    dialog_order_by = build_order_by(
        sort=payload.sort,
        order=payload.order,
        mapping=DIALOG_SORT_FIELDS,
        default_field="last_message_at",
        default_order="desc",
        nulls_last=True,
        tiebreaker=Dialog.id,
    )

    audit_filters = {
        "mode": payload.mode,
        "dialog_ids_count": len(wanted) if wanted is not None else None,
        "channel": payload.channel,
        "account_id": payload.account_id,
        "bot_id": payload.bot_id,
        "q": (payload.q or payload.keyword or "").strip() or None,
        "only_unread": payload.only_unread if payload.only_unread else None,
        "only_with_username": payload.only_with_username if payload.only_with_username else None,
        "from": start.isoformat() if start else None,
        "to": end.isoformat() if end else None,
    }

    if payload.mode == "contacts_csv":
        total = int(await session.scalar(select(func.count(Dialog.id)).where(*conditions)) or 0)

        async def fetch_contacts(db: AsyncSession, offset: int, limit: int) -> List[Sequence[Any]]:
            stmt = (
                select(Dialog, TgAccount, Bot)
                .options(*_PRIVATE_EXPORT_LOAD_OPTIONS)
                .outerjoin(TgAccount, TgAccount.id == Dialog.account_id)
                .outerjoin(Bot, Bot.id == Dialog.bot_id)
                .where(*conditions)
                .order_by(*dialog_order_by)
                .offset(offset)
                .limit(limit)
            )
            rows = (await db.execute(stmt)).all()
            if not rows:
                return []
            page_dialog_ids = [dialog.id for dialog, _acc, _bot in rows]
            counts_by_dialog = await _counts_by_dialog_for_ids(db, page_dialog_ids, msg_time_conds)
            return [
                _private_contact_row(dialog, account, bot, counts_by_dialog.get(dialog.id, 0))
                for dialog, account, bot in rows
            ]

        await _audit_export(
            session,
            user,
            kind="private_dialogs:contacts_csv",
            total=total,
            filters=audit_filters,
        )
        return _csv_response(
            "private_contacts",
            PRIVATE_CONTACT_HEADER,
            total,
            fetch_contacts,
            truncated=total > MAX_EXPORT_ROWS,
        )

    has_messages_exists = select(Message.id).where(Message.dialog_id == Dialog.id).exists()

    if payload.mode == "messages_csv":
        synced_dialog_ids = list(
            (
                await session.scalars(
                    select(Dialog.id)
                    .where(*conditions, has_messages_exists)
                    .order_by(*dialog_order_by)
                )
            ).all()
        )
        total = await _count_messages_for_dialogs(session, synced_dialog_ids, msg_time_conds)
        truncated = total > MAX_EXPORT_ROWS

        await _audit_export(
            session,
            user,
            kind="private_dialogs:messages_csv",
            total=total,
            filters=audit_filters,
        )

        async def stream_messages_csv():
            yield "\ufeff".encode("utf-8")
            buffer = io.StringIO()
            writer = csv.writer(buffer, lineterminator="\r\n")
            writer.writerow(list(PRIVATE_MESSAGE_HEADER))
            yield buffer.getvalue().encode("utf-8")
            buffer.seek(0)
            buffer.truncate(0)
            if not synced_dialog_ids:
                return
            try:
                async with SessionFactory() as db:
                    async for batch in _iter_private_messages_for_dialogs(
                        db, synced_dialog_ids, msg_time_conds, max_rows=MAX_EXPORT_ROWS
                    ):
                        for message, dialog, account, bot in batch:
                            writer.writerow(
                                [_cell(v) for v in _private_message_row(message, dialog, account, bot)]
                            )
                        yield buffer.getvalue().encode("utf-8")
                        buffer.seek(0)
                        buffer.truncate(0)
            except Exception:  # noqa: BLE001
                logger.warning("导出私信记录 CSV 中途失败", exc_info=True)

        filename = _filename("private_messages")
        return StreamingResponse(
            stream_messages_csv(),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "X-Export-Total": str(total),
                "X-Export-Truncated": "true" if truncated else "false",
                "Access-Control-Expose-Headers": "Content-Disposition, X-Export-Total, X-Export-Truncated",
                "Cache-Control": "no-store",
            },
        )

    # mode == "messages_zip": 对象总表 contacts.csv + 每会话独立 CSV + manifest.json
    dialog_total = int(await session.scalar(select(func.count(Dialog.id)).where(*conditions)) or 0)
    dialog_rows = (
        await session.execute(
            select(Dialog, TgAccount, Bot)
            .options(*_PRIVATE_EXPORT_LOAD_OPTIONS)
            .outerjoin(TgAccount, TgAccount.id == Dialog.account_id)
            .outerjoin(Bot, Bot.id == Dialog.bot_id)
            .where(*conditions)
            .order_by(*dialog_order_by)
            .limit(MAX_EXPORT_ROWS)
        )
    ).all()

    matched_dialog_ids = [dialog.id for dialog, _acc, _bot in dialog_rows]
    counts_by_dialog = await _counts_by_dialog_for_ids(session, matched_dialog_ids, msg_time_conds)
    synced_ordered_ids = [did for did in matched_dialog_ids if counts_by_dialog.get(did, 0) > 0]
    if dialog_total > MAX_EXPORT_ROWS:
        all_synced_ids = list(
            (await session.scalars(select(Dialog.id).where(*conditions, has_messages_exists))).all()
        )
        message_total = await _count_messages_for_dialogs(session, all_synced_ids, msg_time_conds)
    else:
        message_total = sum(counts_by_dialog.values())

    zip_buf = io.BytesIO()
    chat_files: list[str] = []
    exported_messages = 0
    with_username_count = 0
    unsynced_dialog_count = 0

    with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as bundle:
        contact_csv_rows: list[list[Any]] = []
        for dialog, account, bot in dialog_rows:
            msg_cnt = counts_by_dialog.get(dialog.id, 0)
            if (dialog.username or "").strip().lstrip("@"):
                with_username_count += 1
            if msg_cnt == 0:
                unsynced_dialog_count += 1
            contact_csv_rows.append(_private_contact_row(dialog, account, bot, msg_cnt))
        bundle.writestr("contacts.csv", _write_csv_bytes(PRIVATE_CONTACT_HEADER, contact_csv_rows))

        # 仅针对确有消息的私信会话，按既定会话顺序分批走 ix_messages_dialog_id 索引导出
        current_dialog_id: Optional[uuid.UUID] = None
        current_chat_path = ""
        current_rows: list[list[Any]] = []

        def _flush_current_chat() -> None:
            nonlocal current_dialog_id, current_chat_path, current_rows
            if current_dialog_id is not None and current_rows:
                bundle.writestr(current_chat_path, _write_csv_bytes(PRIVATE_MESSAGE_HEADER, current_rows))
                chat_files.append(current_chat_path)
            current_dialog_id = None
            current_chat_path = ""
            current_rows = []

        async for batch in _iter_private_messages_for_dialogs(
            session, synced_ordered_ids, msg_time_conds, max_rows=MAX_EXPORT_ROWS
        ):
            for message, dialog, account, bot in batch:
                if dialog.id != current_dialog_id:
                    _flush_current_chat()
                    current_dialog_id = dialog.id
                    peer_slug = _safe_filename_part(
                        (dialog.username or "").strip().lstrip("@") or dialog.title or dialog.peer_display,
                        str(dialog.tg_chat_id),
                    )
                    current_chat_path = f"chats/{peer_slug}_{dialog.tg_chat_id}_{str(dialog.id)[:8]}.csv"
                current_rows.append(_private_message_row(message, dialog, account, bot))
                exported_messages += 1
        _flush_current_chat()

        truncated = message_total > MAX_EXPORT_ROWS or dialog_total > MAX_EXPORT_ROWS
        manifest = {
            "exported_at": datetime.now(tz=timezone.utc).isoformat(),
            "mode": payload.mode,
            "dialog_count": dialog_total,
            "exported_dialog_count": len(dialog_rows),
            "with_username_count": with_username_count,
            "message_count": message_total,
            "exported_message_count": exported_messages,
            "unsynced_dialog_count": unsynced_dialog_count,
            "chat_files_count": len(chat_files),
            "truncated": truncated,
            "max_rows": MAX_EXPORT_ROWS,
            "filters": {k: str(v) for k, v in audit_filters.items() if v is not None},
            "files": ["contacts.csv", *chat_files],
            "note": "由 wikifxtg云控「会话 → 私信」导出；CSV 均为 UTF-8 BOM，Excel 可直接打开",
        }
        bundle.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"))

    await _audit_export(
        session,
        user,
        kind="private_dialogs:messages_zip",
        total=message_total,
        filters={**audit_filters, "dialog_count": dialog_total},
    )

    zip_buf.seek(0)
    filename = _filename("private_chats", "zip")
    truncated = message_total > MAX_EXPORT_ROWS or dialog_total > MAX_EXPORT_ROWS
    return StreamingResponse(
        zip_buf,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Export-Total": str(message_total),
            "X-Export-Truncated": "true" if truncated else "false",
            "Access-Control-Expose-Headers": "Content-Disposition, X-Export-Total, X-Export-Truncated",
            "Cache-Control": "no-store",
        },
    )
