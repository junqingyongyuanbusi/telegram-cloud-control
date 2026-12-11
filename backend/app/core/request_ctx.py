"""请求级上下文（ContextVar）：记录认证方式（jwt / api_key）与客户端 IP。

由 API 中间件与 `deps.py` 写入，`write_audit` 自动读取，
让所有业务路由无需改签名即可在审计日志中分辨人工控制台操作与 CLI/AI 操作。
"""

from __future__ import annotations

from contextvars import ContextVar

_auth_via: ContextVar[str] = ContextVar("tgcc_auth_via", default="")
_client_ip: ContextVar[str] = ContextVar("tgcc_client_ip", default="")


def set_auth_via(via: str) -> None:
    _auth_via.set(via or "")


def get_auth_via() -> str:
    return _auth_via.get()


def set_client_ip(ip: str) -> None:
    _client_ip.set((ip or "").strip()[:64])


def get_client_ip() -> str:
    return _client_ip.get()


def reset_request_context() -> None:
    _auth_via.set("")
    _client_ip.set("")
