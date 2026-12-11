"""个人 API Key：供 CLI 与 AI 助手长期免交互认证（权限与所属用户一致）。

设计要点：
- 每名用户维护一把当前活跃密钥（`user_id` 唯一约束），轮换（Rotate）时原子覆盖，旧 Key 立即失效；
- 绝不存明文：`key_hash`（SHA-256 唯一索引）用于请求鉴权，`key_enc`（Fernet 对称加密）仅用于
  已登录本人在前端点击 Reveal / Copy 时解密回显；
- `key_tail` 记录末尾 5 位，默认脱敏态展示无需解密。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, uuid_pk


class UserApiKey(Base, TimestampMixin):
    __tablename__ = "user_api_keys"

    id: Mapped[uuid.UUID] = uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
        index=True,
    )
    #: 展示用末 5 位（例如 "a32d8"）
    key_tail: Mapped[str] = mapped_column(String(8), nullable=False)
    #: SHA-256 hex（64 字符），唯一索引，O(1) 鉴权查询
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    #: Fernet 对称加密后的完整密钥（供已登录本人 Reveal / Copy）
    key_enc: Mapped[str] = mapped_column(String(512), nullable=False)
    rotated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_ip: Mapped[str] = mapped_column(String(64), nullable=False, default="")

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<UserApiKey user={self.user_id} tail={self.key_tail}>"
