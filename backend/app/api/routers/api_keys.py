"""个人 API Key 管理（前端弹窗 Reveal / Copy / Rotate Key + CLI 身份自检）。

设计对齐 Postiz Agents 面板体验：
- 每名登录用户（admin / operator）各有一把个人 API Key（首次访问自动生成）；
- 默认接口只返回脱敏态（仅末 5 位），点击 Reveal 时经 JWT 校验解密返回完整明文；
- Rotate Key 立即原子替换旧密钥（旧密钥即刻报 401）并写审计；
- `/api/auth/whoami` 同时支持 JWT 与 API Key，供 `tgcc auth:status` 自检。
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import __version__, security
from app.api.deps import get_current_user, get_session, require_jwt_user
from app.api.routers.auth import user_out
from app.config import settings
from app.core.audit import write_audit
from app.core.request_ctx import get_auth_via
from app.models import User, UserApiKey
from app.schemas import UserOut

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])


def _now() -> datetime:
    return datetime.now(tz=timezone.utc)


def _resolve_base_url(request: Request) -> str:
    configured = (settings.public_base_url or "").strip().rstrip("/")
    if configured and not configured.startswith(("http://localhost", "http://127.0.0.1")):
        return configured
    # 本地开发或未配公网域名时，优先按请求 Host 反推，方便前端复制出的命令直接可用
    origin = str(request.base_url).rstrip("/")
    return origin or configured or "http://127.0.0.1:8000"


class ApiKeyMetaOut(BaseModel):
    prefix: str = security.API_KEY_PREFIX
    tail: str
    masked: str
    rotated_at: datetime
    last_used_at: Optional[datetime] = None
    last_used_ip: str = ""
    api_base_url: str
    cli_package_url: str


class ApiKeyRevealOut(ApiKeyMetaOut):
    api_key: str


class ApiKeyRotateRequest(BaseModel):
    reveal: bool = True


class WhoAmIOut(BaseModel):
    user: UserOut
    auth_via: str
    version: str
    api_base_url: str


def _meta_out(row: UserApiKey, request: Request) -> ApiKeyMetaOut:
    base_url = _resolve_base_url(request)
    return ApiKeyMetaOut(
        prefix=security.API_KEY_PREFIX,
        tail=row.key_tail,
        masked=security.mask_api_key(row.key_tail),
        rotated_at=row.rotated_at,
        last_used_at=row.last_used_at,
        last_used_ip=row.last_used_ip or "",
        api_base_url=base_url,
        cli_package_url=f"{base_url}/api/cli/package.tgz",
    )


async def _ensure_user_api_key(session: AsyncSession, user: User) -> UserApiKey:
    row = await session.scalar(select(UserApiKey).where(UserApiKey.user_id == user.id))
    if row is not None:
        return row
    _, tail, key_hash, key_enc = security.generate_api_key()
    now = _now()
    row = UserApiKey(
        user_id=user.id,
        key_tail=tail,
        key_hash=key_hash,
        key_enc=key_enc,
        rotated_at=now,
    )
    session.add(row)
    await write_audit(
        session,
        action="api_key.create",
        user_id=user.id,
        target_type="user_api_key",
        target_id=str(user.id),
        detail={"tail": tail},
    )
    await session.commit()
    await session.refresh(row)
    logger.info("首次生成个人 API Key username=%s tail=%s", user.username, tail)
    return row


@router.get("/api-key", response_model=ApiKeyMetaOut, summary="获取当前用户 API Key 脱敏信息")
async def get_my_api_key(
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(require_jwt_user),
) -> ApiKeyMetaOut:
    row = await _ensure_user_api_key(session, user)
    return _meta_out(row, request)


@router.post("/api-key/reveal", response_model=ApiKeyRevealOut, summary="显示当前用户完整 API Key")
async def reveal_my_api_key(
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(require_jwt_user),
) -> ApiKeyRevealOut:
    response.headers["Cache-Control"] = "no-store"
    row = await _ensure_user_api_key(session, user)
    try:
        plaintext = security.decrypt_secret(row.key_enc)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="无法解密现有 API Key，请点击 Rotate Key 重新生成",
        ) from exc
    meta = _meta_out(row, request)
    return ApiKeyRevealOut(**meta.model_dump(), api_key=plaintext)


@router.post("/api-key/rotate", response_model=ApiKeyRevealOut | ApiKeyMetaOut, summary="轮换当前用户 API Key")
async def rotate_my_api_key(
    request: Request,
    response: Response,
    payload: Optional[ApiKeyRotateRequest] = None,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(require_jwt_user),
) -> ApiKeyRevealOut | ApiKeyMetaOut:
    response.headers["Cache-Control"] = "no-store"
    req = payload or ApiKeyRotateRequest()
    plaintext, tail, key_hash, key_enc = security.generate_api_key()
    now = _now()
    row = await session.scalar(select(UserApiKey).where(UserApiKey.user_id == user.id))
    old_tail = row.key_tail if row is not None else ""
    if row is None:
        row = UserApiKey(
            user_id=user.id,
            key_tail=tail,
            key_hash=key_hash,
            key_enc=key_enc,
            rotated_at=now,
        )
        session.add(row)
    else:
        row.key_tail = tail
        row.key_hash = key_hash
        row.key_enc = key_enc
        row.rotated_at = now
        row.last_used_at = None
        row.last_used_ip = ""

    await write_audit(
        session,
        action="api_key.rotate",
        user_id=user.id,
        target_type="user_api_key",
        target_id=str(user.id),
        detail={"old_tail": old_tail, "new_tail": tail},
    )
    await session.commit()
    await session.refresh(row)
    logger.info("轮换个人 API Key username=%s %s -> %s", user.username, old_tail or "(new)", tail)
    meta = _meta_out(row, request)
    if req.reveal:
        return ApiKeyRevealOut(**meta.model_dump(), api_key=plaintext)
    return meta


@router.get("/whoami", response_model=WhoAmIOut, summary="CLI / AI 助手身份自检")
async def whoami(
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> WhoAmIOut:
    return WhoAmIOut(
        user=await user_out(session, user),
        auth_via=get_auth_via() or "jwt",
        version=__version__,
        api_base_url=_resolve_base_url(request),
    )
