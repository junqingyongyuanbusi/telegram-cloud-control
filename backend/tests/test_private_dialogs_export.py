"""「会话 → 私信」导出与批量同步历史接口的离线回归测试。

验证：
1. 私聊对象清单（PRIVATE_CONTACT_HEADER）与私聊记录明细（PRIVATE_MESSAGE_HEADER）字段口径：
   - 对方 @username（合法 handle 不加前导单引号、恶意公式仍防 CSV 注入）、对方 TG ID、对方昵称；
   - 我方账号展示名、备注、@username、我方 TG ID、系统账号 UUID，以及 Bot 私信归属列；
   - 消息时间优先使用 raw["date"]，缺失时回落 created_at；
2. 筛选条件与权限边界：
   - dialog_ids=[] → 400；from > to → 400；operator 越权 dialog_id → 403；Bot 私信对 operator 可见；
   - only_with_username / channel / from / to 等条件可正确编译为 Postgres SQL；
3. 实时统计预览接口（POST /api/export/private-dialogs/preview）；
4. 三种导出产物（contacts_csv / messages_csv / messages_zip），含同对方跨账号 ZIP 文件名防冲突与审计日志；
5. 批量排队同步历史接口（POST /api/dialogs/sync/batch）：跳过 Bot 会话、越权 403、写 dialog.sync_batch 审计；
6. FastAPI ASGI 路由装配与 /api/cli/schema 自省可见。

运行：
    cd backend && .venv/bin/python -m unittest tests/test_private_dialogs_export.py
"""

from __future__ import annotations

import csv
import io
import json
import types
import unittest
import uuid
import zipfile
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from app.api import deps
from app.api.main import app
from app.api.routers import dialogs as dialogs_mod
from app.api.routers import exports as exports_mod
from app.api.routers.dialogs import batch_sync_messages
from app.api.routers.exports import (
    MAX_EXPORT_ROWS,
    PRIVATE_CONTACT_HEADER,
    PRIVATE_MESSAGE_HEADER,
    _cell,
    _private_contact_row,
    _private_message_row,
    _resolve_private_dialog_filter,
    _tg_handle,
    export_private_dialogs,
    preview_private_dialogs_export,
)
from app.models import DialogChannel, DialogKind, MessageDirection, MessageStatus, UserRole
from app.schemas import (
    BatchSyncDialogsRequest,
    PrivateDialogExportFilter,
    PrivateDialogExportRequest,
)


def _make_account(**overrides: object) -> types.SimpleNamespace:
    defaults = {
        "id": uuid.uuid4(),
        "phone_enc": None,
        "phone_masked": "+1202****0143",
        "tg_user_id": 700100200,
        "username": "sales_us_01",
        "display_name": "Sales 01",
        "remark": "北美客服1号",
    }
    defaults.update(overrides)
    return types.SimpleNamespace(**defaults)


def _make_bot(**overrides: object) -> types.SimpleNamespace:
    defaults = {
        "id": uuid.uuid4(),
        "name": "SupportBot",
        "bot_username": "wikifx_help_bot",
        "bot_tg_id": 900800700,
    }
    defaults.update(overrides)
    return types.SimpleNamespace(**defaults)


def _make_dialog(**overrides: object) -> types.SimpleNamespace:
    defaults = {
        "id": uuid.uuid4(),
        "channel": DialogChannel.user_account,
        "kind": DialogKind.private,
        "account_id": uuid.uuid4(),
        "bot_id": None,
        "tg_chat_id": 555666777,
        "title": "Alice Trader",
        "username": "alice_fx",
        "peer_display": "Alice Trader",
        "unread_count": 2,
        "is_pinned": False,
        "last_message_at": datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc),
        "last_message_preview": "Hi, I want to check broker",
        "created_at": datetime(2026, 12, 18, 8, 0, 0, tzinfo=timezone.utc),
    }
    defaults.update(overrides)
    return types.SimpleNamespace(**defaults)


def _make_message(**overrides: object) -> types.SimpleNamespace:
    defaults = {
        "id": uuid.uuid4(),
        "dialog_id": uuid.uuid4(),
        "channel": DialogChannel.user_account,
        "direction": MessageDirection.incoming,
        "status": MessageStatus.received,
        "body": "Hello from Alice",
        "tg_message_id": 101,
        "sender_tg_id": 555666777,
        "sender_name": "Alice Trader",
        "reply_to_tg_message_id": None,
        "has_media": False,
        "media_type": None,
        "raw": {"date": "2026-12-20T09:58:00+00:00"},
        "created_at": datetime(2026, 12, 21, 1, 0, 0, tzinfo=timezone.utc),
    }
    defaults.update(overrides)
    return types.SimpleNamespace(**defaults)


class _FakeResult:
    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def all(self) -> list[object]:
        return list(self._rows)


class _FakeSession:
    def __init__(
        self,
        *,
        scalar_values: list[object] | None = None,
        scalars_pages: list[list[object]] | None = None,
        execute_pages: list[list[object]] | None = None,
    ) -> None:
        self.scalar_values = list(scalar_values or [])
        self.scalars_pages = list(scalars_pages or [])
        self.execute_pages = list(execute_pages or [])
        self.added: list[object] = []
        self.commits = 0

    async def __aenter__(self) -> "_FakeSession":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def scalar(self, _stmt: object) -> object:
        return self.scalar_values.pop(0) if self.scalar_values else 0

    async def scalars(self, _stmt: object) -> _FakeResult:
        return _FakeResult(self.scalars_pages.pop(0) if self.scalars_pages else [])

    async def execute(self, _stmt: object) -> _FakeResult:
        return _FakeResult(self.execute_pages.pop(0) if self.execute_pages else [])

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


class PrivateDialogsExportTests(unittest.IsolatedAsyncioTestCase):
    def test_tg_handle_and_row_formatting(self) -> None:
        # 合法 Telegram 用户名保留 @ 前缀、不污染前导单引号；非法/危险文本仍做防公式注入转义
        self.assertEqual(_cell(_tg_handle("alice_fx")), "@alice_fx")
        self.assertEqual(_cell(_tg_handle("@Alice_FX_99")), "@Alice_FX_99")
        self.assertEqual(_cell(_tg_handle("")), "")
        self.assertEqual(_cell(_tg_handle("SUM(1+1)")), "'@SUM(1+1)")

        acc = _make_account()
        dialog = _make_dialog(account_id=acc.id, title="=HYPERLINK(\"http://bad\")")
        msg = _make_message(
            dialog_id=dialog.id,
            body="=1+1 formula",
            has_media=True,
            media_type="photo",
            reply_to_tg_message_id=99,
        )

        contact_row = [_cell(v) for v in _private_contact_row(dialog, acc, None, 12)]
        self.assertEqual(len(contact_row), len(PRIVATE_CONTACT_HEADER))
        self.assertEqual(contact_row[0], "@alice_fx")
        self.assertEqual(contact_row[1], 555666777)
        self.assertEqual(contact_row[2], "'=HYPERLINK(\"http://bad\")")
        self.assertEqual(contact_row[3], "用户号")
        self.assertEqual(contact_row[4], "'+1202****0143")
        self.assertEqual(contact_row[5], "北美客服1号")
        self.assertEqual(contact_row[6], "@sales_us_01")
        self.assertEqual(contact_row[7], 700100200)
        self.assertEqual(contact_row[8], str(acc.id))
        self.assertEqual(contact_row[9], "")
        self.assertEqual(contact_row[12], 12)
        self.assertEqual(contact_row[18], str(dialog.id))

        msg_row = [_cell(v) for v in _private_message_row(msg, dialog, acc, None)]
        self.assertEqual(len(msg_row), len(PRIVATE_MESSAGE_HEADER))
        # 优先使用 raw["date"]，而非 created_at
        self.assertEqual(msg_row[0], "2026-12-20T09:58:00+00:00")
        self.assertEqual(msg_row[1], "@alice_fx")
        self.assertEqual(msg_row[2], 555666777)
        self.assertEqual(msg_row[7], "@sales_us_01")
        self.assertEqual(msg_row[8], 700100200)
        self.assertEqual(msg_row[9], str(acc.id))
        self.assertEqual(msg_row[13], "收到")
        self.assertEqual(msg_row[14], "已接收")
        self.assertEqual(msg_row[17], "'=1+1 formula")
        self.assertEqual(msg_row[18], "是")
        self.assertEqual(msg_row[19], "photo")
        self.assertEqual(msg_row[20], 101)
        self.assertEqual(msg_row[21], 99)

        # Bot 私信：填充 Bot 标识，用户号列留空
        bot = _make_bot()
        bot_dialog = _make_dialog(
            channel=DialogChannel.bot,
            account_id=None,
            bot_id=bot.id,
            username=None,
            title="Bob",
        )
        bot_row = [_cell(v) for v in _private_contact_row(bot_dialog, None, bot, 3)]
        self.assertEqual(bot_row[0], "")
        self.assertEqual(bot_row[3], "官方 Bot")
        self.assertEqual(bot_row[4], "")
        self.assertEqual(bot_row[9], "@wikifx_help_bot")
        self.assertEqual(bot_row[10], 900800700)
        self.assertEqual(bot_row[11], str(bot.id))

    async def test_filter_validation_rbac_and_sql_compilation(self) -> None:
        operator = types.SimpleNamespace(id=uuid.uuid4(), username="op", role=UserRole.operator)
        allowed_acc = uuid.uuid4()
        forbidden_acc = uuid.uuid4()
        d_allowed = uuid.uuid4()
        d_forbidden = uuid.uuid4()
        d_bot = uuid.uuid4()

        # 1. 空 dialog_ids → 400
        with patch.object(exports_mod, "visible_account_ids", AsyncMock(return_value=[allowed_acc])):
            with self.assertRaises(HTTPException) as ctx:
                await _resolve_private_dialog_filter(
                    _FakeSession(),  # type: ignore[arg-type]
                    operator,  # type: ignore[arg-type]
                    PrivateDialogExportFilter(dialog_ids=[]),
                )
            self.assertEqual(ctx.exception.status_code, 400)

        # 2. from > to → 400
        with self.assertRaises(HTTPException) as ctx2:
            await _resolve_private_dialog_filter(
                _FakeSession(),  # type: ignore[arg-type]
                operator,  # type: ignore[arg-type]
                PrivateDialogExportFilter(
                    from_=datetime(2026, 12, 21, tzinfo=timezone.utc),
                    to=datetime(2026, 12, 20, tzinfo=timezone.utc),
                ),
            )
        self.assertEqual(ctx2.exception.status_code, 400)

        # 3. operator 选了别人账号的 dialog_id → 403
        check_session = _FakeSession(
            execute_pages=[[(d_forbidden, DialogChannel.user_account, forbidden_acc)]]
        )
        with patch.object(exports_mod, "visible_account_ids", AsyncMock(return_value=[allowed_acc])):
            with self.assertRaises(HTTPException) as ctx3:
                await _resolve_private_dialog_filter(
                    check_session,  # type: ignore[arg-type]
                    operator,  # type: ignore[arg-type]
                    PrivateDialogExportFilter(dialog_ids=[d_forbidden]),
                )
            self.assertEqual(ctx3.exception.status_code, 403)

        # 4. operator 选了自己账号 + Bot 私信 + only_with_username + q → 通过并可编译为 Postgres SQL
        ok_session = _FakeSession(
            execute_pages=[
                [
                    (d_allowed, DialogChannel.user_account, allowed_acc),
                    (d_bot, DialogChannel.bot, None),
                ]
            ]
        )
        with patch.object(exports_mod, "visible_account_ids", AsyncMock(return_value=[allowed_acc])):
            conds, start, end, wanted = await _resolve_private_dialog_filter(
                ok_session,  # type: ignore[arg-type]
                operator,  # type: ignore[arg-type]
                PrivateDialogExportFilter(
                    dialog_ids=[d_allowed, d_bot, d_allowed],
                    only_with_username=True,
                    only_unread=True,
                    q="alice",
                    from_=datetime(2026, 12, 1, tzinfo=timezone.utc),
                    to=datetime(2026, 12, 21, tzinfo=timezone.utc),
                ),
            )
        self.assertEqual(wanted, [d_allowed, d_bot])
        self.assertIsNotNone(start)
        self.assertIsNotNone(end)
        compiled_sql = "\n".join(_compile_pg(c)[0] for c in conds)
        self.assertIn("dialogs.kind =", compiled_sql)
        self.assertIn("dialogs.id IN", compiled_sql)
        self.assertIn("dialogs.unread_count >", compiled_sql)
        self.assertIn("ltrim(dialogs.username", compiled_sql)

    async def test_preview_returns_counts_and_unsynced_ids(self) -> None:
        admin = types.SimpleNamespace(id=uuid.uuid4(), username="admin", role=UserRole.admin)
        synced_id = uuid.uuid4()
        unsynced_id = uuid.uuid4()
        session = _FakeSession(
            # dialog_count, with_username_count, bot_dialog_count, message_count(via synced_id), unsynced_count
            scalar_values=[5, 3, 1, 42, 2],
            # synced_dialog_ids, unsynced_user_dialog_ids
            scalars_pages=[[synced_id], [unsynced_id]],
        )
        with patch.object(exports_mod, "visible_account_ids", AsyncMock(return_value=None)):
            res = await preview_private_dialogs_export(
                PrivateDialogExportFilter(only_with_username=False),
                session=session,  # type: ignore[arg-type]
                user=admin,  # type: ignore[arg-type]
            )
        self.assertEqual(res.dialog_count, 5)
        self.assertEqual(res.with_username_count, 3)
        self.assertEqual(res.bot_dialog_count, 1)
        self.assertEqual(res.message_count, 42)
        self.assertEqual(res.unsynced_user_dialog_count, 2)
        self.assertEqual(res.unsynced_user_dialog_ids, [unsynced_id])
        self.assertFalse(res.truncated)

    async def test_export_contacts_csv_and_messages_csv(self) -> None:
        admin = types.SimpleNamespace(id=uuid.uuid4(), username="admin", role=UserRole.admin)
        acc = _make_account()
        dialog = _make_dialog(account_id=acc.id)
        msg = _make_message(dialog_id=dialog.id)

        # 1. contacts_csv
        req_session = _FakeSession(scalar_values=[1])
        stream_session = _FakeSession(
            execute_pages=[
                [(dialog, acc, None)],
                [(dialog.id, 7)],
            ]
        )
        with (
            patch.object(exports_mod, "visible_account_ids", AsyncMock(return_value=None)),
            patch.object(exports_mod, "SessionFactory", return_value=stream_session),
            patch.object(exports_mod, "write_audit", AsyncMock()) as mock_audit,
        ):
            resp = await export_private_dialogs(
                PrivateDialogExportRequest(mode="contacts_csv", dialog_ids=[dialog.id]),
                session=req_session,  # type: ignore[arg-type]
                user=admin,  # type: ignore[arg-type]
            )
            raw = await _collect_stream(resp)

        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(resp.headers["X-Export-Total"], "1")
        self.assertEqual(resp.headers["X-Export-Truncated"], "false")
        self.assertIn("private_contacts_", resp.headers["Content-Disposition"])
        parsed = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
        self.assertEqual(parsed[0], PRIVATE_CONTACT_HEADER)
        self.assertEqual(parsed[1][0], "@alice_fx")
        self.assertEqual(parsed[1][7], "700100200")
        self.assertEqual(parsed[1][8], str(acc.id))
        self.assertEqual(parsed[1][12], "7")
        self.assertEqual(mock_audit.await_args.kwargs["target_id"], "private_dialogs:contacts_csv")

        # 2. messages_csv（走 synced_dialog_ids 索引直查路径，不 JOIN dialogs）
        req_session_m = _FakeSession(
            scalar_values=[MAX_EXPORT_ROWS + 5],
            scalars_pages=[[dialog.id]],
        )
        stream_session_m = _FakeSession(
            execute_pages=[
                [(dialog, acc, None)],
                [(dialog.id, 1)],
            ],
            scalars_pages=[[msg]],
        )
        with (
            patch.object(exports_mod, "visible_account_ids", AsyncMock(return_value=None)),
            patch.object(exports_mod, "SessionFactory", return_value=stream_session_m),
            patch.object(exports_mod, "write_audit", AsyncMock()) as mock_audit_m,
        ):
            resp_m = await export_private_dialogs(
                PrivateDialogExportRequest(mode="messages_csv"),
                session=req_session_m,  # type: ignore[arg-type]
                user=admin,  # type: ignore[arg-type]
            )
            raw_m = await _collect_stream(resp_m)

        self.assertEqual(resp_m.headers["X-Export-Total"], str(MAX_EXPORT_ROWS + 5))
        self.assertEqual(resp_m.headers["X-Export-Truncated"], "true")
        self.assertIn("private_messages_", resp_m.headers["Content-Disposition"])
        parsed_m = list(csv.reader(io.StringIO(raw_m.decode("utf-8-sig"))))
        self.assertEqual(parsed_m[0], PRIVATE_MESSAGE_HEADER)
        self.assertEqual(parsed_m[1][0], "2026-12-20T09:58:00+00:00")
        self.assertEqual(parsed_m[1][1], "@alice_fx")
        self.assertEqual(parsed_m[1][17], "Hello from Alice")
        self.assertEqual(mock_audit_m.await_args.kwargs["target_id"], "private_dialogs:messages_csv")

    async def test_export_messages_zip_handles_same_peer_across_two_accounts(self) -> None:
        admin = types.SimpleNamespace(id=uuid.uuid4(), username="admin", role=UserRole.admin)
        acc_a = _make_account(username="acct_a", tg_user_id=10001)
        acc_b = _make_account(username="acct_b", tg_user_id=10002)
        # 两个我方账号都和同一个对方 tg_chat_id=555666777 私聊过，外加一个 0 消息私信
        d_a = _make_dialog(account_id=acc_a.id, tg_chat_id=555666777, username="alice_fx")
        d_b = _make_dialog(account_id=acc_b.id, tg_chat_id=555666777, username="alice_fx")
        d_empty = _make_dialog(account_id=acc_a.id, tg_chat_id=888999000, username=None, title="NoMsgUser")
        m_a = _make_message(dialog_id=d_a.id, body="Msg via A")
        m_b = _make_message(dialog_id=d_b.id, body="Msg via B")

        session = _FakeSession(
            scalar_values=[3],
            execute_pages=[
                # 1. dialog_rows（含 0 消息会话）
                [(d_a, acc_a, None), (d_b, acc_b, None), (d_empty, acc_a, None)],
                # 2. counts_by_dialog（所有匹配会话）
                [(d_a.id, 1), (d_b.id, 1)],
                # 3. _iter_private_messages_for_dialogs: meta_rows
                [(d_a, acc_a, None), (d_b, acc_b, None)],
                # 4. _iter_private_messages_for_dialogs: counts
                [(d_a.id, 1), (d_b.id, 1)],
            ],
            scalars_pages=[
                # 5. _iter_private_messages_for_dialogs: messages（乱序到达，验证按会话顺序稳定排序）
                [m_b, m_a],
            ],
        )
        with (
            patch.object(exports_mod, "visible_account_ids", AsyncMock(return_value=None)),
            patch.object(exports_mod, "write_audit", AsyncMock()) as mock_audit,
        ):
            resp = await export_private_dialogs(
                PrivateDialogExportRequest(mode="messages_zip"),
                session=session,  # type: ignore[arg-type]
                user=admin,  # type: ignore[arg-type]
            )
            raw_zip = await _collect_stream(resp)

        self.assertEqual(resp.media_type, "application/zip")
        self.assertEqual(resp.headers["X-Export-Total"], "2")
        self.assertIn("private_chats_", resp.headers["Content-Disposition"])
        self.assertEqual(mock_audit.await_args.kwargs["target_id"], "private_dialogs:messages_zip")

        with zipfile.ZipFile(io.BytesIO(raw_zip), "r") as zf:
            names = zf.namelist()
            self.assertIn("contacts.csv", names)
            self.assertIn("manifest.json", names)
            chat_files = [n for n in names if n.startswith("chats/")]
            # 两个同对方会话分别生成独立文件（靠 short dialog_id 防冲突），0 消息会话不在 chats/ 里但在 contacts.csv 里
            self.assertEqual(len(chat_files), 2)
            self.assertEqual(len(set(chat_files)), 2)

            contacts = list(csv.reader(io.StringIO(zf.read("contacts.csv").decode("utf-8-sig"))))
            self.assertEqual(len(contacts), 4)  # header + 3 dialogs
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            self.assertEqual(manifest["dialog_count"], 3)
            self.assertEqual(manifest["with_username_count"], 2)
            self.assertEqual(manifest["exported_message_count"], 2)
            self.assertEqual(manifest["unsynced_dialog_count"], 1)
            self.assertEqual(manifest["chat_files_count"], 2)

    async def test_batch_sync_messages_queues_user_skips_bot_and_enforces_rbac(self) -> None:
        operator = types.SimpleNamespace(id=uuid.uuid4(), username="op", role=UserRole.operator)
        acc_ok = uuid.uuid4()
        acc_bad = uuid.uuid4()
        d_user = _make_dialog(channel=DialogChannel.user_account, account_id=acc_ok)
        d_bot = _make_dialog(channel=DialogChannel.bot, account_id=None, bot_id=uuid.uuid4())
        d_missing = uuid.uuid4()

        fake_task = types.SimpleNamespace(id=uuid.uuid4())
        session = _FakeSession(scalars_pages=[[d_user, d_bot]])
        with (
            patch.object(dialogs_mod, "visible_account_ids", AsyncMock(return_value=[acc_ok])),
            patch.object(dialogs_mod, "enqueue_task", AsyncMock(return_value=fake_task)) as mock_enqueue,
            patch.object(dialogs_mod, "write_audit", AsyncMock()) as mock_audit,
        ):
            res = await batch_sync_messages(
                BatchSyncDialogsRequest(dialog_ids=[d_user.id, d_bot.id, d_missing], limit=80),
                session=session,  # type: ignore[arg-type]
                user=operator,  # type: ignore[arg-type]
            )
        self.assertTrue(res.ok)
        self.assertEqual(res.queued, 1)
        self.assertEqual(res.skipped_bot, 1)
        self.assertEqual(res.skipped_other, 1)
        self.assertEqual(res.task_ids, [fake_task.id])
        self.assertEqual(mock_enqueue.await_count, 1)
        self.assertEqual(mock_audit.await_args.kwargs["action"], "dialog.sync_batch")

        # 越权会话 → 403
        d_forbidden = _make_dialog(channel=DialogChannel.user_account, account_id=acc_bad)
        session_403 = _FakeSession(scalars_pages=[[d_forbidden]])
        with patch.object(dialogs_mod, "visible_account_ids", AsyncMock(return_value=[acc_ok])):
            with self.assertRaises(HTTPException) as ctx:
                await batch_sync_messages(
                    BatchSyncDialogsRequest(dialog_ids=[d_forbidden.id]),
                    session=session_403,  # type: ignore[arg-type]
                    user=operator,  # type: ignore[arg-type]
                )
            self.assertEqual(ctx.exception.status_code, 403)

    async def test_asgi_routes_and_cli_schema_discovery(self) -> None:
        admin = types.SimpleNamespace(id=uuid.uuid4(), username="admin", role=UserRole.admin)
        synced_id = uuid.uuid4()
        preview_session = _FakeSession(
            scalar_values=[2, 1, 0, 15, 0],
            scalars_pages=[[synced_id], []],
        )

        async def _override_session():
            yield preview_session

        app.dependency_overrides[deps.get_current_user] = lambda: admin
        app.dependency_overrides[deps.get_session] = _override_session
        try:
            with patch.object(exports_mod, "visible_account_ids", AsyncMock(return_value=None)):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                    resp = await client.post(
                        "/api/export/private-dialogs/preview",
                        json={"only_with_username": True},
                    )
                    self.assertEqual(resp.status_code, 200)
                    body = resp.json()
                    self.assertEqual(body["dialog_count"], 2)
                    self.assertEqual(body["with_username_count"], 1)
                    self.assertEqual(body["message_count"], 15)

                    schema_resp = await client.get("/api/cli/schema", params={"q": "private-dialogs"})
                    self.assertEqual(schema_resp.status_code, 200)
                    paths = {ep["path"] for ep in schema_resp.json()["endpoints"]}
                    self.assertIn("/api/export/private-dialogs/preview", paths)
                    self.assertIn("/api/export/private-dialogs", paths)
        finally:
            app.dependency_overrides.clear()


if __name__ == "__main__":
    unittest.main()
