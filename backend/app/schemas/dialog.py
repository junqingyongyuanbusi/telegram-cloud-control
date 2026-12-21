"""会话与消息 schema。"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import DialogChannel, DialogKind, MessageDirection, MessageStatus
from app.schemas.common import ORMModel


class DialogOut(ORMModel):
    id: uuid.UUID
    channel: DialogChannel
    channel_label: str = ""
    kind: DialogKind
    kind_label: str = ""
    account_id: Optional[uuid.UUID] = None
    account_label: Optional[str] = None
    bot_id: Optional[uuid.UUID] = None
    bot_label: Optional[str] = None
    tg_chat_id: int
    title: str = ""
    username: Optional[str] = None
    member_count: Optional[int] = None
    peer_display: str = ""
    unread_count: int = 0
    is_pinned: bool = False
    last_message_at: Optional[datetime] = None
    last_message_preview: str = ""


class MessageOut(ORMModel):
    id: uuid.UUID
    dialog_id: uuid.UUID
    channel: DialogChannel
    direction: MessageDirection
    direction_label: str = ""
    status: MessageStatus
    status_label: str = ""
    body: str = ""
    tg_message_id: Optional[int] = None
    sender_tg_id: Optional[int] = None
    sender_name: str = ""
    has_media: bool = False
    media_type: Optional[str] = None
    # 消息直链（运营发出后回填）：https://t.me/<群名>/<消息ID>
    link: str = ""
    created_by: Optional[uuid.UUID] = None
    created_at: Optional[datetime] = None


class DialogListResponse(BaseModel):
    items: List[DialogOut]
    total: int
    page: int = 1
    page_size: int = 20


class MessageListResponse(BaseModel):
    items: List[MessageOut]
    total: int
    dialog: DialogOut
    has_more: bool = False


class MessagePageResponse(BaseModel):
    """跨会话的消息搜索分页（GET /api/messages），不带单个 dialog 上下文。"""

    items: List[MessageOut]
    total: int
    page: int = 1
    page_size: int = 20


class SendMessageRequest(BaseModel):
    dialog_id: uuid.UUID
    text: str = Field(min_length=1, max_length=4096)
    draft_id: Optional[uuid.UUID] = Field(
        default=None, description="由 AI 草稿发送时带上，发送后草稿标记为已发送"
    )


class SendMessageResponse(BaseModel):
    ok: bool = True
    message: MessageOut
    task_id: Optional[uuid.UUID] = None
    status: MessageStatus
    detail: str = ""


class SyncDialogsRequest(BaseModel):
    account_ids: Optional[List[uuid.UUID]] = None
    scope: str = Field(default="all", description="all | selected")


class SyncMessagesRequest(BaseModel):
    """路径带 dialog_id 时 body 里可以不再重复传（路由会以后者为准）。"""

    dialog_id: Optional[uuid.UUID] = None
    limit: int = Field(default=50, ge=1, le=500)


class DraftRequest(BaseModel):
    """路径带 dialog_id 时 body 里可以不再重复传。"""

    dialog_id: Optional[uuid.UUID] = None
    instruction: str = Field(default="", max_length=500)


class DraftOut(ORMModel):
    id: uuid.UUID
    dialog_id: uuid.UUID
    body: str
    status: str = "pending"
    model: str = ""
    created_at: Optional[datetime] = None


PrivateDialogExportMode = Literal["contacts_csv", "messages_csv", "messages_zip"]


class PrivateDialogExportFilter(BaseModel):
    """「会话 → 私信」导出与预览共用筛选条件。"""

    model_config = ConfigDict(populate_by_name=True)

    dialog_ids: Optional[List[uuid.UUID]] = Field(
        default=None,
        max_length=2000,
        description="明确勾选的私信会话 ID；为空时按以下筛选条件命中全部可见私信",
    )
    channel: Optional[DialogChannel] = None
    account_id: Optional[uuid.UUID] = None
    bot_id: Optional[uuid.UUID] = None
    keyword: Optional[str] = None
    q: Optional[str] = None
    only_unread: bool = False
    only_with_username: bool = False
    from_: Optional[datetime] = Field(
        default=None,
        alias="from",
        description="消息起始时间（ISO8601，闭区间，仅影响消息记录统计与导出）",
    )
    to: Optional[datetime] = Field(
        default=None,
        description="消息结束时间（ISO8601，闭区间，仅影响消息记录统计与导出）",
    )


class PrivateDialogExportRequest(PrivateDialogExportFilter):
    """私信导出请求：对象清单 CSV / 私聊记录汇总 CSV / 按会话分文件 ZIP。"""

    mode: PrivateDialogExportMode = Field(
        default="messages_csv",
        description="contacts_csv | messages_csv | messages_zip",
    )
    sort: Optional[str] = Field(default=None, description="会话排序字段，见 DIALOG_SORT_FIELDS")
    order: Optional[str] = Field(default=None, description="asc | desc，默认 desc")


class PrivateDialogExportPreviewResponse(BaseModel):
    """私信导出前实时统计：命中的私信数、含 @username 数、已入库消息数、本地 0 消息的用户号私信。"""

    dialog_count: int = 0
    with_username_count: int = 0
    message_count: int = 0
    unsynced_user_dialog_count: int = 0
    unsynced_user_dialog_ids: List[uuid.UUID] = Field(default_factory=list)
    bot_dialog_count: int = 0
    truncated: bool = False


class BatchSyncDialogsRequest(BaseModel):
    """批量排队同步私信/会话历史消息（最多 200 个）。"""

    dialog_ids: List[uuid.UUID] = Field(min_length=1, max_length=200)
    limit: int = Field(default=100, ge=1, le=500)


class BatchSyncDialogsResponse(BaseModel):
    ok: bool = True
    queued: int = 0
    skipped_bot: int = 0
    skipped_other: int = 0
    task_ids: List[uuid.UUID] = Field(default_factory=list)
    message: str = ""
