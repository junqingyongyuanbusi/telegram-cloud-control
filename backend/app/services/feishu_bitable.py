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
#: app_token → (读到的时刻, {列名: 列类型})
_fields_cache: dict[str, tuple[float, dict[str, int]]] = {}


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
    """列名 → 列类型（1=文本 5=日期 15=链接 3=单选…）。读不到就返回空，走默认假设。

    缓存按 ``settings.feishu_fields_cache_ttl`` 过期：表格列类型被改过之后，
    进程不重启也要能按新类型拼值，而不是一直用启动时读到的旧类型。
    """
    cached = _fields_cache.get(app_token_value)
    if cached is not None and time.time() - cached[0] < settings.feishu_fields_cache_ttl:
        return cached[1]
    resp = await client.get(
        f"{_BASE}/bitable/v1/apps/{app_token_value}/tables/{settings.feishu_bitable_table_id}/fields",
        params={"page_size": 100},
        headers=_headers(token),
    )
    data = resp.json()
    _check(data, "字段列表读取")
    items = ((data.get("data") or {}).get("items")) or []
    types = {str(item.get("field_name")): int(item.get("type") or 0) for item in items}
    _fields_cache[app_token_value] = (time.time(), types)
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


#: 只在列还是多选/单选时有用：选项名固定，写别的值整行会被拒。
_KNOWN_OPTIONS = frozenset(_COUNTRY_LABELS.values())


def language_field(kind: str = "") -> str:
    """语言码写进哪一列。

    ``kind == "country"``（旧行为）时语言不单独写；否则优先 ``feishu_field_language``，
    没配就和「国家/地区」同列——回填脚本要按它判断这一列该不该动。
    """
    if kind.strip().lower() == "country":
        return ""
    return (settings.feishu_field_language or "").strip() or settings.feishu_field_country


def _write_cell(
    values: dict[str, Any],
    name: str,
    raw: str,
    kind: int,
    known_options: frozenset[str] = _KNOWN_OPTIONS,
) -> None:
    """把 raw 按列类型塞进 values；列类型不匹配就整列留空，不写会让整行被拒的值。

    - 文本列（1）：原样写，语言码 en / vi / th 直接进单元格；
    - 多选（4）/单选（3）：只认已有选项。单选列被改走时，非选项值会顶掉表里原有的值；
    - 类型读不到（None）按文本处理。
    """
    value = (raw or "").strip()
    if not value:
        return
    if kind in (3, 4) and value not in known_options:
        label = country_label(value)
        if not label:
            return
        value = label
    if kind == 4:
        values[name] = [value]
    elif kind in (1, 3, None):
        values[name] = value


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
    language: str = "",
    types: Optional[dict[str, int]] = None,
) -> dict[str, Any]:
    """按列类型拼一行记录。日期列要毫秒时间戳，链接列要 {link, text}，文本列给字符串即可。

    语言码写哪一列由 ``language_field()`` 决定：默认和「国家/地区」同列（写语言码，
    判不出语言时退回国家名）；配了独立语言列就两边各写各的；``country`` 模式不写语言。
    """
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
    language_name = _field_name(types, language_field(settings.feishu_country_field_kind))
    if language_name and language_name == country_name:
        # 同一列：写语言码，语言判定不出来时退回国家名，不让单元格空着
        _write_cell(values, country_name, language or country_label(country), types.get(country_name))
    else:
        # 表格后面拆出独立语言列时：两边各写各的
        if country_name:
            _write_cell(values, country_name, country_label(country), types.get(country_name))
        if language_name:
            _write_cell(values, language_name, language, types.get(language_name))

    return values


async def push_material_sent(
    *,
    link: str,
    sent_at: Optional[datetime] = None,
    trace: str = "",
    country: str = "",
    language: str = "",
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
                        link=link,
                        sent_at=sent_at,
                        trace=trace,
                        country=country,
                        language=language,
                        types=types,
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


async def backfill_languages(pairs: list[tuple[str, str]], *, dry_run: bool = True) -> dict[str, Any]:
    """把已有记录「国家/地区」列按消息直链补上语言码。

    ``pairs`` 是 ``[(消息直链, 语言码), ...]``。只改该列为空、或值不是国家选项名的行，
    已经有人工填过国家名的行不动；同一链接有多行时全部更新。
    返回 ``{"updated": n, "missing": [链接...], "errors": [...]}``，单行失败不影响其余行。
    """
    report: dict[str, Any] = {"updated": 0, "missing": [], "errors": []}
    if not enabled() or not pairs:
        return report
    wanted = {link: (code or "").strip() for link, code in pairs if link}
    wanted = {link: code for link, code in wanted.items() if code}
    if not wanted:
        return report
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            token = await tenant_token(client)
            token_app = await app_token(client, token)
            types = await field_types(client, token, token_app)
            link_name = _field_name(types, settings.feishu_field_link)
            name = _field_name(types, language_field(settings.feishu_country_field_kind))
            if not link_name or not name:
                raise RuntimeError("表格里找不到发送链接列或语言列")
            kind = types.get(name)
            base = f"{_BASE}/bitable/v1/apps/{token_app}/tables/{settings.feishu_bitable_table_id}/records"
            page_token = ""
            records: list[dict[str, Any]] = []
            while True:
                params = {"page_size": 500}
                if page_token:
                    params["page_token"] = page_token
                resp = await client.get(base, params=params, headers=_headers(token))
                data = resp.json()
                _check(data, "记录列表读取")
                payload = data.get("data") or {}
                records.extend(payload.get("items") or [])
                if not payload.get("has_more"):
                    break
                page_token = str(payload.get("page_token") or "")
                if not page_token:
                    break

            seen: set[str] = set()
            updates: list[dict[str, Any]] = []
            for record in records:
                fields = record.get("fields") or {}
                raw_link = fields.get(link_name)
                link = raw_link.get("link") if isinstance(raw_link, dict) else raw_link
                link = str(link or "").strip()
                if not link or link not in wanted:
                    continue
                seen.add(link)
                current = fields.get(name)
                if isinstance(current, list):
                    current_text = " ".join(str(item.get("text", item)) if isinstance(item, dict) else str(item) for item in current)
                elif isinstance(current, dict):
                    current_text = str(current.get("text") or "")
                else:
                    current_text = str(current or "")
                if current_text.strip() in _KNOWN_OPTIONS:
                    continue  # 人工填过国家名，不动
                cell: dict[str, Any] = {}
                _write_cell(cell, name, wanted[link], kind if kind is not None else 1)
                if name not in cell:
                    continue
                updates.append({"record_id": record.get("record_id"), "fields": cell})
                if dry_run:
                    logger.info("回填预览 %s -> %s", link, cell)
                    report["updated"] += 1

            report["missing"] = sorted(set(wanted) - seen)
            if dry_run:
                return report
            for index in range(0, len(updates), 100):
                resp = await client.post(f"{base}/batch_update", headers=_headers(token), json={"records": updates[index : index + 100]})
                data = resp.json()
                if int(data.get("code") or 0) != 0:
                    report["errors"].append(f"batch_update code={data.get('code')} msg={data.get('msg')}")
                    continue
                report["updated"] += len(updates[index : index + 100])
    except Exception as exc:  # noqa: BLE001
        report["errors"].append(f"{type(exc).__name__}: {exc}")
    return report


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
