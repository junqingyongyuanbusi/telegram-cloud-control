"""飞书多维表格回传：素材群发成功后，把消息直链写进表格。

边界：
- 只做「写一行记录」这一件事，调用方在发送成功后 best-effort 触发，失败只记日志，绝不冒泡到发送流程；
- wiki 链接里的 `/wiki/<node>` 不是 app_token，先用 wiki 接口换成多维表格的 obj_token，换到后进程内缓存；
- 列名与列类型都从表格读一次（type 5=日期、15=链接），按真实类型拼字段值，列名改了改 `.env` 即可。
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any, Optional

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

_BASE = "https://open.feishu.cn/open-apis"
_TIMEOUT = 6.0

#: tenant_access_token 进程内缓存（有效期 2 小时，提前 60 秒过期）
_token_cache: dict[str, Any] = {"app_id": "", "token": "", "expires_at": 0.0}
#: wiki token → bitable app_token
_app_token_cache: dict[str, str] = {}
#: app_token → {列名: 列类型}
_fields_cache: dict[str, dict[str, int]] = {}


def enabled() -> bool:
    return bool(
        settings.feishu_bitable_enabled
        and settings.feishu_app_id
        and settings.feishu_app_secret
        and settings.feishu_bitable_wiki_token
        and settings.feishu_bitable_table_id
    )


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"}


def _check(data: dict[str, Any], action: str) -> None:
    if int(data.get("code") or 0) != 0:
        raise RuntimeError(f"飞书{action}失败 code={data.get('code')} msg={data.get('msg')}")


async def tenant_token(client: httpx.AsyncClient) -> str:
    app_id = settings.feishu_app_id
    if _token_cache["token"] and _token_cache["app_id"] == app_id and _token_cache["expires_at"] > time.time():
        return str(_token_cache["token"])
    resp = await client.post(
        f"{_BASE}/auth/v3/tenant_access_token/internal",
        json={"app_id": app_id, "app_secret": settings.feishu_app_secret},
    )
    data = resp.json()
    _check(data, "tenant_access_token 获取")
    token = str(data["tenant_access_token"])
    _token_cache.update(app_id=app_id, token=token, expires_at=time.time() + int(data.get("expire") or 7200) - 60)
    return token


async def app_token(client: httpx.AsyncClient, token: str) -> str:
    """取多维表格 app_token。给了 base 链接的 token 就直接用，否则从 wiki 节点解析。"""
    direct = settings.feishu_bitable_app_token.strip()
    if direct:
        return direct
    wiki = settings.feishu_bitable_wiki_token.strip()
    if wiki in _app_token_cache:
        return _app_token_cache[wiki]
    resp = await client.get(
        f"{_BASE}/wiki/v2/spaces/get_node",
        params={"token": wiki, "obj_type": "wiki"},
        headers=_headers(token),
    )
    data = resp.json()
    _check(data, "wiki 节点解析")
    node = (data.get("data") or {}).get("node") or {}
    if node.get("obj_type") != "bitable":
        raise RuntimeError(f"该 wiki 节点不是多维表格，实际是 {node.get('obj_type') or '未知'}")
    obj = str(node.get("obj_token") or "")
    if not obj:
        raise RuntimeError("wiki 节点没有返回 obj_token")
    _app_token_cache[wiki] = obj
    return obj


async def field_types(client: httpx.AsyncClient, token: str, app_token_value: str) -> dict[str, int]:
    """列名 → 列类型（1=文本 5=日期 15=链接 3=单选…）。读不到就返回空，走默认假设。"""
    if app_token_value in _fields_cache:
        return _fields_cache[app_token_value]
    resp = await client.get(
        f"{_BASE}/bitable/v1/apps/{app_token_value}/tables/{settings.feishu_bitable_table_id}/fields",
        params={"page_size": 100},
        headers=_headers(token),
    )
    data = resp.json()
    _check(data, "字段列表读取")
    items = ((data.get("data") or {}).get("items")) or []
    types = {str(item.get("field_name")): int(item.get("type") or 0) for item in items}
    _fields_cache[app_token_value] = types
    return types


#: 群档案里的 ISO-2 国家码 → 飞书「国家/地区」多选列的选项名。
#: 只映射含义明确的；RU/UZ/CN 等在表里没有对应选项，留空让人工补。
_COUNTRY_LABELS = {
    "VN": "越南 （Vietnam）",
    "TH": "泰国 （Thailand）",
    "ID": "印尼 （Indonesia）",
    "IN": "印度 （India）",
    "MY": "马来西亚 （Malaysia）",
    "KR": "韩国（Korea）",
    "JP": "日本 （Japan）",
    "TW": "台湾 （Taiwan）",
    "BR": "巴西 (Brazil)",
    "AE": "中东 （Mena）",
    "SA": "中东 （Mena）",
    "EG": "中东 （Mena）",
    "DE": "欧洲 + 北美（Europe）",
    "GB": "欧洲 + 北美（Europe）",
    "FR": "欧洲 + 北美（Europe）",
    "IT": "欧洲 + 北美（Europe）",
    "ES": "拉美 - 西语（ Spain）",
    "MX": "拉美 - 西语（ Spain）",
    "AR": "拉美 - 西语（ Spain）",
    "CO": "拉美 - 西语（ Spain）",
    "PT": "拉美 - 葡语 （Portuguese）",
}


def country_label(code: str) -> str:
    """ISO-2 国家码 → 表格选项名；没有对应选项时返回空串，不猜。"""
    return _COUNTRY_LABELS.get((code or "").strip().upper(), "")


def _field_name(types: dict[str, int], wanted: str) -> str:
    """配置的列名在飞书里常带后缀（如「时间 - Date」），按前半段再匹配一次。"""
    if not wanted:
        return ""
    if wanted in types:
        return wanted
    for name in types:
        if name.split(" - ")[0].strip() == wanted:
            return name
    return wanted


def record_fields(
    *,
    link: str,
    sent_at: Optional[datetime],
    trace: str,
    country: str = "",
    types: Optional[dict[str, int]] = None,
) -> dict[str, Any]:
    """按列类型拼一行记录。日期列要毫秒时间戳，链接列要 {link, text}，文本列给字符串即可。"""
    types = types or {}
    moment = sent_at or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    millis = int(moment.timestamp() * 1000)

    values: dict[str, Any] = {}

    time_name = _field_name(types, settings.feishu_field_time)
    if time_name:
        kind = types.get(time_name)
        values[time_name] = millis if kind in (None, 5) else moment.isoformat()

    trace_name = _field_name(types, settings.feishu_field_trace)
    if trace_name:
        values[trace_name] = trace

    link_name = _field_name(types, settings.feishu_field_link)
    if link_name and link:
        kind = types.get(link_name)
        values[link_name] = link if kind in (1, 2) else {"link": link, "text": link}

    country_name = _field_name(types, settings.feishu_field_country)
    label = country_label(country)
    kind = types.get(country_name) if country_name else None
    # 多选列要数组，单选/文本列给字符串；没有对应选项或列类型读不到就不写，避免整行被拒
    if label and kind == 4:
        values[country_name] = [label]
    elif label and kind in (1, 3):
        values[country_name] = label

    return values


async def push_material_sent(
    *, link: str, sent_at: Optional[datetime] = None, trace: str = "", country: str = ""
) -> bool:
    """写一行「发送记录」。未配置 / 无链接 / 任何异常都返回 False，不抛出。"""
    if not enabled() or not link:
        return False
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            token = await tenant_token(client)
            token_app = await app_token(client, token)
            try:
                types = await field_types(client, token, token_app)
            except Exception as exc:  # noqa: BLE001 - 读不到列类型就用默认假设
                logger.warning("飞书字段列表读取失败，按默认类型写入：%s", exc)
                types = {}
            resp = await client.post(
                f"{_BASE}/bitable/v1/apps/{token_app}/tables/{settings.feishu_bitable_table_id}/records",
                headers=_headers(token),
                json={
                    "fields": record_fields(
                        link=link, sent_at=sent_at, trace=trace, country=country, types=types
                    )
                },
            )
            data = resp.json()
            if int(data.get("code") or 0) != 0:
                logger.warning("飞书多维表格写入失败 code=%s msg=%s", data.get("code"), data.get("msg"))
                return False
            return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("飞书多维表格写入异常：%s: %s", type(exc).__name__, exc)
        return False


async def describe() -> dict[str, Any]:
    """自检用：一次性打印 token / app_token / 列名与类型，不写任何记录。"""
    info: dict[str, Any] = {
        "enabled": enabled(),
        "app_id": settings.feishu_app_id,
        "wiki_token": settings.feishu_bitable_wiki_token,
        "table_id": settings.feishu_bitable_table_id,
    }
    if not enabled():
        return info
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        token = await tenant_token(client)
        info["tenant_token_ok"] = bool(token)
        token_app = await app_token(client, token)
        info["app_token"] = token_app
        info["fields"] = await field_types(client, token, token_app)
    return info
