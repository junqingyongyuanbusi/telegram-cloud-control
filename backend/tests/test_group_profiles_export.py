"""群档案 CSV 导出接口（GET /api/export/group-profiles.csv）的离线回归测试。

验证：
1. 17 列中文表头与单元格格式化（无 @ 用户名、群链接优先邀请链接、中文枚举标签、负群ID保持数值、防 CSV 注入）；
2. 筛选条件 helper（全量不传参 / 组合筛选 / 操作员账号可见范围）与列表接口共用同一套逻辑；
3. 流式导出响应头（UTF-8 BOM、CRLF、Content-Disposition、X-Export-Total、X-Export-Truncated）及审计记录；
4. FastAPI 路由注册与 /api/cli/schema 自省可见。

运行：
    cd backend && .venv/bin/python -m unittest tests/test_group_profiles_export.py
"""

from __future__ import annotations

import csv
import io
import types
import unittest
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy.dialects import postgresql

from app.api import deps
from app.api.main import app
from app.api.routers import exports as exports_mod
from app.api.routers.exports import (
    GROUP_PROFILE_HEADER,
    MAX_EXPORT_ROWS,
    _cell,
    _group_profile_row,
    export_group_profiles,
)
from app.api.routers.group_intel import profile_filter_conditions
from app.models import UserRole


def _make_profile(**overrides: object) -> types.SimpleNamespace:
    defaults = {
        "id": uuid.uuid4(),
        "account_id": uuid.uuid4(),
        "tg_chat_id": -1001234567890,
        "title": "GOLD PRO TRADER",
        "username": "@Gold_Pro_Trader",
        "invite_link": None,
        "kind": "megagroup",
        "language": "en",
        "country": "US",
        "send_permission": "open",
        "join_request": False,
        "is_public": True,
        "is_restricted": False,
        "member_count": 433111,
        "member_sampled": 120,
        "about": "Forex signals & discussion",
        "source": "precise_search",
        "collected_at": datetime(2026, 12, 20, 8, 30, 0, tzinfo=timezone.utc),
        "last_verified_at": datetime(2026, 12, 21, 0, 15, 0, tzinfo=timezone.utc),
    }
    defaults.update(overrides)
    return types.SimpleNamespace(**defaults)


class _FakeResult:
    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def all(self) -> list[object]:
        return list(self._rows)


class _FakeExportSession:
    def __init__(self, *, total: int, pages: list[list[object]]) -> None:
        self.total = total
        self.pages = list(pages)
        self.scalar_stmts: list[object] = []
        self.scalars_stmts: list[object] = []
        self.added: list[object] = []
        self.commits = 0

    async def __aenter__(self) -> "_FakeExportSession":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def scalar(self, stmt: object) -> int:
        self.scalar_stmts.append(stmt)
        return self.total

    async def scalars(self, stmt: object) -> _FakeResult:
        self.scalars_stmts.append(stmt)
        return _FakeResult(self.pages.pop(0) if self.pages else [])

    def add(self, obj: object) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1


async def _collect_stream(response: object) -> bytes:
    chunks: list[bytes] = []
    async for chunk in response.body_iterator:  # type: ignore[attr-defined]
        chunks.append(chunk if isinstance(chunk, bytes) else chunk.encode("utf-8"))
    return b"".join(chunks)


def _compile_pg(expr: object) -> tuple[str, dict[str, object]]:
    compiled = expr.compile(dialect=postgresql.dialect())  # type: ignore[attr-defined]
    return str(compiled), dict(compiled.params)


class GroupProfilesExportTests(unittest.IsolatedAsyncioTestCase):
    def test_header_and_row_formatting(self) -> None:
        self.assertEqual(
            GROUP_PROFILE_HEADER,
            [
                "群名", "用户名", "群ID", "群链接", "邀请链接", "类型", "语言", "国家/地区",
                "发言权限", "需入群审批", "是否公开", "成员数", "已采成员", "简介", "来源",
                "采集时间", "最近校验时间",
            ],
        )

        # 公开群（无邀请链接）：用户名去 @，群链接自动拼 https://t.me/{username}
        public_group = _make_profile()
        row = [_cell(v) for v in _group_profile_row(public_group)]
        self.assertEqual(len(row), len(GROUP_PROFILE_HEADER))
        self.assertEqual(row[0], "GOLD PRO TRADER")
        self.assertEqual(row[1], "Gold_Pro_Trader")  # 不带 @，不被加前导单引号
        self.assertEqual(row[2], -1001234567890)     # 负整数保持数值
        self.assertEqual(row[3], "https://t.me/Gold_Pro_Trader")
        self.assertEqual(row[4], "")
        self.assertEqual(row[5], "超级群")
        self.assertEqual(row[6], "en")
        self.assertEqual(row[7], "US")
        self.assertEqual(row[8], "可发言")
        self.assertEqual(row[9], "否")
        self.assertEqual(row[10], "是")
        self.assertEqual(row[11], 433111)
        self.assertEqual(row[12], 120)
        self.assertEqual(row[13], "Forex signals & discussion")
        self.assertEqual(row[14], "精准检索")
        self.assertEqual(row[15], "2026-12-20T08:30:00+00:00")
        self.assertEqual(row[16], "2026-12-21T00:15:00+00:00")

        # 私群（有邀请链接，无用户名）+ 危险公式标题 + 未知来源兜底 + None 可选布尔
        private_group = _make_profile(
            title="=HYPERLINK(\"http://evil\")",
            username=None,
            invite_link="https://t.me/+AbCdEfGh",
            kind="group",
            send_permission="pending",
            join_request=None,
            is_public=False,
            about="@admin contact +123",
            source="keyword_search",
            collected_at=None,
            last_verified_at=None,
        )
        row2 = [_cell(v) for v in _group_profile_row(private_group)]
        self.assertEqual(row2[0], "'=HYPERLINK(\"http://evil\")")
        self.assertEqual(row2[1], "")
        self.assertEqual(row2[3], "https://t.me/+AbCdEfGh")
        self.assertEqual(row2[4], "https://t.me/+AbCdEfGh")
        self.assertEqual(row2[5], "普通群")
        self.assertEqual(row2[8], "待审批")
        self.assertEqual(row2[9], "")
        self.assertEqual(row2[10], "否")
        self.assertEqual(row2[13], "'@admin contact +123")
        self.assertEqual(row2[14], "关键词检索")
        self.assertEqual(row2[15], "")
        self.assertEqual(row2[16], "")

    def test_profile_filter_conditions_all_and_filtered(self) -> None:
        conds_all, facets_all = profile_filter_conditions(None)
        self.assertEqual(conds_all, [])
        self.assertEqual(facets_all, [])

        acc_id = uuid.uuid4()
        conds, facets = profile_filter_conditions(
            [acc_id],
            q="forex",
            kind="Megagroup",
            country="th",
            language="EN",
            country_source="Inferred",
            min_members=500,
            public_only=True,
            speakable=True,
        )
        # kind / country / language / country_source 只进入 conds，不污染 facet_conditions
        self.assertEqual(len(conds) - len(facets), 4)
        compiled_pairs = [_compile_pg(c) for c in conds]
        compiled_sql = "\n".join(sql for sql, _ in compiled_pairs)
        all_values = [val for _, params in compiled_pairs for val in params.values()]
        self.assertIn("group_profiles.account_id IN", compiled_sql)
        self.assertIn("websearch_to_tsquery", compiled_sql)
        self.assertIn("group_profiles.member_count >=", compiled_sql)
        self.assertIn("group_profiles.username IS NOT NULL", compiled_sql)
        self.assertIn("group_profiles.send_permission =", compiled_sql)
        self.assertIn("group_profiles.kind =", compiled_sql)
        self.assertIn("group_profiles.country =", compiled_sql)
        self.assertIn("group_profiles.language =", compiled_sql)
        self.assertIn("group_profiles.country_source =", compiled_sql)
        for expected in (500, "restricted", "megagroup", "TH", "en", "inferred", "forex"):
            self.assertIn(expected, all_values)

    async def test_export_group_profiles_streams_bom_csv_headers_and_audit(self) -> None:
        profile_a = _make_profile(title="Alpha Group", username="alpha_group", member_count=5000)
        profile_b = _make_profile(
            tg_chat_id=3643989895,
            title="Beta Channel",
            username=None,
            kind="channel",
            send_permission=None,
            source="recommendation",
            member_count=1200,
        )
        req_session = _FakeExportSession(total=2, pages=[])
        stream_session = _FakeExportSession(total=2, pages=[[profile_a, profile_b]])
        admin = types.SimpleNamespace(id=uuid.uuid4(), username="admin", role=UserRole.admin)

        with (
            patch.object(exports_mod, "visible_account_ids", AsyncMock(return_value=None)),
            patch.object(exports_mod, "SessionFactory", return_value=stream_session),
            patch.object(exports_mod, "write_audit", AsyncMock()) as mock_audit,
        ):
            resp = await export_group_profiles(
                q="forex",
                keyword=None,
                account_id=None,
                kind="megagroup",
                country=None,
                language="en",
                country_source=None,
                min_members=100,
                public_only=False,
                speakable=True,
                sort="member_count",
                order="desc",
                session=req_session,  # type: ignore[arg-type]
                user=admin,  # type: ignore[arg-type]
            )
            raw = await _collect_stream(resp)

        self.assertEqual(resp.media_type, "text/csv; charset=utf-8")
        self.assertEqual(resp.headers["X-Export-Total"], "2")
        self.assertEqual(resp.headers["X-Export-Truncated"], "false")
        self.assertIn('filename="group_profiles_', resp.headers["Content-Disposition"])
        self.assertIn("X-Export-Total", resp.headers["Access-Control-Expose-Headers"])
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"\r\n", raw)

        parsed = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
        self.assertEqual(len(parsed), 3)
        self.assertEqual(parsed[0], GROUP_PROFILE_HEADER)
        self.assertEqual(parsed[1][0], "Alpha Group")
        self.assertEqual(parsed[1][3], "https://t.me/alpha_group")
        self.assertEqual(parsed[2][0], "Beta Channel")
        self.assertEqual(parsed[2][5], "频道")
        self.assertEqual(parsed[2][14], "相似推荐")

        # 验证 SQL 包含按 tg_chat_id 去重与排序
        self.assertEqual(len(stream_session.scalars_stmts), 1)
        sql, _ = _compile_pg(stream_session.scalars_stmts[0])
        self.assertIn("DISTINCT ON (group_profiles.tg_chat_id)", sql)
        self.assertIn("ORDER BY group_profiles.member_count DESC NULLS LAST", sql)

        # 验证写入 export.download 审计
        mock_audit.assert_awaited_once()
        audit_kwargs = mock_audit.await_args.kwargs
        self.assertEqual(audit_kwargs["action"], "export.download")
        self.assertEqual(audit_kwargs["target_id"], "group_profiles")
        self.assertEqual(audit_kwargs["detail"]["rows"], 2)
        self.assertEqual(audit_kwargs["detail"]["filters"]["q"], "forex")
        self.assertEqual(audit_kwargs["detail"]["filters"]["speakable"], "True")
        self.assertEqual(req_session.commits, 1)

    async def test_export_group_profiles_unfiltered_and_truncation_header(self) -> None:
        req_session = _FakeExportSession(total=MAX_EXPORT_ROWS + 5, pages=[])
        stream_session = _FakeExportSession(total=MAX_EXPORT_ROWS + 5, pages=[[]])
        admin = types.SimpleNamespace(id=uuid.uuid4(), username="admin", role=UserRole.admin)

        with (
            patch.object(exports_mod, "visible_account_ids", AsyncMock(return_value=None)),
            patch.object(exports_mod, "SessionFactory", return_value=stream_session),
            patch.object(exports_mod, "write_audit", AsyncMock()) as mock_audit,
        ):
            resp = await export_group_profiles(
                q=None,
                keyword=None,
                account_id=None,
                kind=None,
                country=None,
                language=None,
                country_source=None,
                min_members=None,
                public_only=False,
                speakable=False,
                sort=None,
                order=None,
                session=req_session,  # type: ignore[arg-type]
                user=admin,  # type: ignore[arg-type]
            )
            raw = await _collect_stream(resp)

        self.assertEqual(resp.headers["X-Export-Total"], str(MAX_EXPORT_ROWS + 5))
        self.assertEqual(resp.headers["X-Export-Truncated"], "true")
        parsed = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
        self.assertEqual(parsed, [GROUP_PROFILE_HEADER])
        self.assertEqual(mock_audit.await_args.kwargs["detail"]["filters"], {})

    async def test_http_asgi_export_group_profiles_route(self) -> None:
        """真实走 FastAPI ASGI 路由验证 GET /api/export/group-profiles.csv 的筛选、响应头与正文。"""
        profile = _make_profile(title="ASGI Export Group", username="asgi_export_group", member_count=888)
        req_session = _FakeExportSession(total=1, pages=[])
        stream_session = _FakeExportSession(total=1, pages=[[profile]])
        admin = types.SimpleNamespace(id=uuid.uuid4(), username="admin", role=UserRole.admin)

        async def _override_session():
            yield req_session

        app.dependency_overrides[deps.get_session] = _override_session
        app.dependency_overrides[deps.get_current_user] = lambda: admin
        try:
            with (
                patch.object(exports_mod, "visible_account_ids", AsyncMock(return_value=None)),
                patch.object(exports_mod, "SessionFactory", return_value=stream_session),
                patch.object(exports_mod, "write_audit", AsyncMock()),
            ):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                    res = await client.get(
                        "/api/export/group-profiles.csv",
                        params={"q": "ASGI", "kind": "megagroup", "speakable": "true", "language": "en"},
                    )
        finally:
            app.dependency_overrides.pop(deps.get_session, None)
            app.dependency_overrides.pop(deps.get_current_user, None)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers.get("x-export-total"), "1")
        self.assertEqual(res.headers.get("x-export-truncated"), "false")
        self.assertIn('filename="group_profiles_', res.headers.get("content-disposition", ""))
        self.assertTrue(res.content.startswith(b"\xef\xbb\xbf"))
        parsed = list(csv.reader(io.StringIO(res.content.decode("utf-8-sig"))))
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0], GROUP_PROFILE_HEADER)
        self.assertEqual(parsed[1][0], "ASGI Export Group")
        self.assertEqual(parsed[1][3], "https://t.me/asgi_export_group")

    def test_route_registered_in_openapi(self) -> None:
        paths = app.openapi().get("paths") or {}
        self.assertIn("/api/export/group-profiles.csv", paths)
        op = paths["/api/export/group-profiles.csv"]["get"]
        param_names = {p["name"] for p in op.get("parameters", [])}
        self.assertTrue({"q", "kind", "language", "country", "min_members", "speakable", "public_only", "sort", "order"}.issubset(param_names))


if __name__ == "__main__":
    unittest.main()
