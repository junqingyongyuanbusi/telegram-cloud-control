"""个人 API Key、CLI Schema 自省、一次性定时（once + run_at）与定时归属校验的离线回归测试。"""

from __future__ import annotations

import types
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException
from pydantic import ValidationError

from app import security
from app.api import deps
from app.api.main import app
from app.api.routers.campaigns import _assert_schedule_access
from app.api.routers.cli_meta import cli_schema
from app.core.audit import write_audit
from app.core.request_ctx import reset_request_context, set_auth_via, set_client_ip
from app.models import UserRole
from app.schemas.campaign import (
    GroupBroadcastRequest,
    MaterialSendRequest,
    ScheduleCreateRequest,
    ScheduleUpdateRequest,
)
from app.services.campaign_scheduler import _dispatch, fire_schedule, initial_next_run


class _ScalarSession:
    def __init__(self, responses: list[object]) -> None:
        self._responses = list(responses)
        self.executed: list[object] = []
        self.added: list[object] = []
        self.commits = 0

    async def scalar(self, _stmt: object) -> object:
        return self._responses.pop(0) if self._responses else None

    async def execute(self, stmt: object) -> types.SimpleNamespace:
        self.executed.append(stmt)
        return types.SimpleNamespace(rowcount=1)

    def add(self, obj: object) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        return None


class ApiKeyAndCliTests(unittest.IsolatedAsyncioTestCase):
    def tearDown(self) -> None:
        reset_request_context()

    def test_generate_and_decrypt_api_key(self) -> None:
        plaintext, tail, key_hash, key_enc = security.generate_api_key()
        self.assertTrue(security.is_api_key_token(plaintext))
        self.assertEqual(tail, plaintext[-5:])
        self.assertEqual(key_hash, security.hash_api_key(plaintext))
        self.assertEqual(security.decrypt_secret(key_enc), plaintext)
        self.assertTrue(security.mask_api_key(tail).endswith(tail))
        self.assertNotIn(plaintext[6:20], security.mask_api_key(tail))

    async def test_load_user_by_api_key_and_require_jwt(self) -> None:
        plaintext, tail, key_hash, key_enc = security.generate_api_key()
        user_id = uuid.uuid4()
        key_row = types.SimpleNamespace(
            id=uuid.uuid4(),
            user_id=user_id,
            key_tail=tail,
            key_hash=key_hash,
            key_enc=key_enc,
            last_used_at=None,
        )
        active_user = types.SimpleNamespace(id=user_id, username="ops", is_active=True, role=UserRole.operator)
        session = _ScalarSession([key_row, active_user])

        loaded = await deps.load_user_by_api_key(session, plaintext)
        self.assertIs(loaded, active_user)
        self.assertEqual(session.commits, 1)

        inactive_user = types.SimpleNamespace(id=user_id, username="ops", is_active=False, role=UserRole.operator)
        session_inactive = _ScalarSession([key_row, inactive_user])
        self.assertIsNone(await deps.load_user_by_api_key(session_inactive, plaintext))

        set_auth_via("api_key")
        with self.assertRaises(HTTPException) as ctx:
            await deps.require_jwt_user(active_user)
        self.assertEqual(ctx.exception.status_code, 403)

        set_auth_via("jwt")
        self.assertIs(await deps.require_jwt_user(active_user), active_user)

    async def test_write_audit_tags_api_key_via_without_mutating_caller_dict(self) -> None:
        session = _ScalarSession([])
        set_auth_via("api_key")
        set_client_ip("203.0.113.10")
        original = {"name": "promo"}

        log = await write_audit(
            session,
            action="material.create",
            user_id=uuid.uuid4(),
            detail=original,
        )
        self.assertEqual(original, {"name": "promo"})
        self.assertEqual(log.detail, {"name": "promo", "_via": "api_key"})
        self.assertEqual(log.client_ip, "203.0.113.10")

    async def test_cli_schema_filters_and_resolves_refs(self) -> None:
        fake_request = types.SimpleNamespace(app=app)
        summary = await cli_schema(
            request=fake_request,
            tag="campaigns",
            q="schedules",
            method="POST",
            include_schema=True,
            limit=20,
            _=None,
        )
        self.assertGreaterEqual(summary["returned"], 1)
        paths = [item["path"] for item in summary["endpoints"]]
        self.assertIn("/api/campaigns/schedules", paths)
        self.assertIn("ScheduleCreateRequest", summary.get("schemas", {}))

        all_res = await cli_schema(
            request=fake_request,
            tag=None,
            q="webhook",
            method=None,
            include_schema=False,
            limit=50,
            _=None,
        )
        for item in all_res["endpoints"]:
            self.assertFalse(item["path"].startswith("/api/webhook/"))

    def test_schedule_once_and_send_window_schemas(self) -> None:
        with self.assertRaises(ValidationError):
            ScheduleCreateRequest(action="material_send", repeat_kind="once", payload={})

        run_at = datetime(2026, 12, 20, 10, 0, tzinfo=timezone(timedelta(hours=8)))
        req = ScheduleCreateRequest(
            action="material_send",
            repeat_kind="once",
            run_at=run_at,
            send_window="09:00-22:00",
            payload={"material_name": "demo", "targets": ["@group1"]},
        )
        self.assertEqual(req.total_runs, 1)
        next_utc = initial_next_run(
            datetime.now(tz=timezone.utc),
            repeat_kind="once",
            daily_time="",
            start_in_minutes=0,
            run_at=run_at,
        )
        self.assertEqual(next_utc, datetime(2026, 12, 20, 2, 0, tzinfo=timezone.utc))

        with self.assertRaises(ValidationError):
            ScheduleUpdateRequest(repeat_kind="once")

        gb = GroupBroadcastRequest(target_group="@g1", text="hi", send_window="09:00-21:00")
        ms = MaterialSendRequest(material_name="pool1", targets=["@g1"], send_window="09:00-21:00")
        self.assertEqual(gb.send_window, "09:00-21:00")
        self.assertEqual(ms.send_window, "09:00-21:00")

    def test_schedule_access_rbac(self) -> None:
        owner_id = uuid.uuid4()
        other_id = uuid.uuid4()
        row = types.SimpleNamespace(created_by=owner_id)
        admin_user = types.SimpleNamespace(id=other_id, role=UserRole.admin)
        owner_user = types.SimpleNamespace(id=owner_id, role=UserRole.operator)
        other_op = types.SimpleNamespace(id=other_id, role=UserRole.operator)

        _assert_schedule_access(admin_user, row)
        _assert_schedule_access(owner_user, row)
        with self.assertRaises(HTTPException) as ctx:
            _assert_schedule_access(other_op, row)
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_fire_schedule_once_disables_and_forwards_send_window(self) -> None:
        uid = uuid.uuid4()
        active_user = types.SimpleNamespace(id=uid, username="admin", is_active=True, role=UserRole.admin)
        captured: dict[str, object] = {}

        async def _fake_material_send(req, session, user):
            captured["send_window"] = req.send_window
            return types.SimpleNamespace(task_ids=[uuid.uuid4()])

        class _GetSession(_ScalarSession):
            async def get(self, _model, _pk):
                return active_user

        schedule = types.SimpleNamespace(
            id=uuid.uuid4(),
            action="material_send",
            payload={"material_name": "pool1", "targets": ["@g1"]},
            repeat_kind="once",
            daily_time="",
            interval_minutes=30,
            total_runs=1,
            scheduled_runs=0,
            run_count=0,
            send_window="09:00-20:00",
            enabled=True,
            next_run_at=datetime.now(tz=timezone.utc),
            last_run_at=None,
            last_error="",
            created_by=uid,
        )
        session = _GetSession([])
        with patch("app.api.routers.campaigns.material_send", new=AsyncMock(side_effect=_fake_material_send)):
            await fire_schedule(session, schedule, manual=False)

        self.assertEqual(captured.get("send_window"), "09:00-20:00")
        self.assertFalse(schedule.enabled)
        self.assertEqual(schedule.scheduled_runs, 1)
        self.assertEqual(schedule.run_count, 1)

    async def test_dispatch_auto_disables_inactive_creator(self) -> None:
        uid = uuid.uuid4()
        inactive = types.SimpleNamespace(id=uid, username="gone", is_active=False, role=UserRole.operator)

        class _GetSession(_ScalarSession):
            async def get(self, _model, _pk):
                return inactive

        schedule = types.SimpleNamespace(
            id=uuid.uuid4(),
            action="material_send",
            payload={"material_name": "pool1", "targets": ["@g1"]},
            send_window="",
            enabled=True,
            created_by=uid,
        )
        with self.assertRaises(ValueError):
            await _dispatch(_GetSession([]), schedule)
        self.assertFalse(schedule.enabled)

    async def test_http_asgi_api_key_lifecycle_and_cli_endpoints(self) -> None:
        """真实走 FastAPI ASGI 路由 + 中间件，验证 Reveal/Rotate/whoami/schema/package.tgz。"""
        user = types.SimpleNamespace(
            id=uuid.uuid4(),
            username="cli_tester",
            display_name="CLI Tester",
            role=UserRole.admin,
            is_active=True,
            last_login_at=None,
            created_at=datetime.now(tz=timezone.utc),
        )
        store: dict[str, object] = {"row": None}

        class _FakeDbSession:
            def add(self, obj: object) -> None:
                if hasattr(obj, "key_hash"):
                    if getattr(obj, "id", None) is None:
                        obj.id = uuid.uuid4()
                    store["row"] = obj

            async def scalar(self, stmt: object) -> object:
                sql = str(stmt)
                if "count(" in sql.lower():
                    return 3
                if "user_api_keys" in sql:
                    row = store["row"]
                    if row is None:
                        return None
                    # 若是按 key_hash 查且当前已轮换，检查绑定参数是否匹配
                    compiled = stmt.compile()
                    params = list(compiled.params.values())
                    if row.key_hash in params or row.user_id in params:
                        return row
                    return None
                if "users" in sql:
                    return user
                return None

            async def execute(self, _stmt: object) -> types.SimpleNamespace:
                return types.SimpleNamespace(rowcount=1)

            async def flush(self) -> None:
                return None

            async def commit(self) -> None:
                return None

            async def refresh(self, _obj: object) -> None:
                return None

            async def rollback(self) -> None:
                return None

        async def _override_session():
            yield _FakeDbSession()

        jwt_token = security.create_access_token(str(user.id), extra={"username": user.username, "role": "admin"})
        app.dependency_overrides[deps.get_session] = _override_session
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                # 1) JWT 首次打开弹窗自动创建脱敏 API Key
                meta_res = await client.get(
                    "/api/auth/api-key", headers={"Authorization": f"Bearer {jwt_token}"}
                )
                self.assertEqual(meta_res.status_code, 200)
                meta = meta_res.json()
                self.assertEqual(meta["prefix"], "tgcc_")
                self.assertEqual(len(meta["tail"]), 5)

                # 2) JWT Reveal 返回明文并带 no-store
                rev_res = await client.post(
                    "/api/auth/api-key/reveal", headers={"Authorization": f"Bearer {jwt_token}"}
                )
                self.assertEqual(rev_res.status_code, 200)
                self.assertEqual(rev_res.headers.get("cache-control"), "no-store")
                key_v1 = rev_res.json()["api_key"]
                self.assertTrue(key_v1.startswith("tgcc_"))

                # 3) 用 API Key 直接调用 /api/auth/whoami 与 /api/cli/schema
                who_res = await client.get(
                    "/api/auth/whoami", headers={"Authorization": f"Bearer {key_v1}"}
                )
                self.assertEqual(who_res.status_code, 200)
                self.assertEqual(who_res.json()["auth_via"], "api_key")
                self.assertEqual(who_res.json()["user"]["username"], "cli_tester")

                schema_res = await client.get(
                    "/api/cli/schema?tag=campaigns&limit=5",
                    headers={"X-API-Key": key_v1},
                )
                self.assertEqual(schema_res.status_code, 200)
                self.assertGreaterEqual(schema_res.json()["returned"], 1)

                # 4) API Key 本身禁止调用 Rotate / Reveal（仅限网页 JWT）
                forbid_res = await client.post(
                    "/api/auth/api-key/rotate", headers={"Authorization": f"Bearer {key_v1}"}
                )
                self.assertEqual(forbid_res.status_code, 403)

                # 5) JWT Rotate 后旧 Key 立即 401，新 Key 立即可用
                rot_res = await client.post(
                    "/api/auth/api-key/rotate",
                    headers={"Authorization": f"Bearer {jwt_token}"},
                    json={"reveal": True},
                )
                self.assertEqual(rot_res.status_code, 200)
                key_v2 = rot_res.json()["api_key"]
                self.assertNotEqual(key_v1, key_v2)

                old_res = await client.get(
                    "/api/auth/whoami", headers={"Authorization": f"Bearer {key_v1}"}
                )
                self.assertEqual(old_res.status_code, 401)
                new_res = await client.get(
                    "/api/auth/whoami", headers={"Authorization": f"Bearer {key_v2}"}
                )
                self.assertEqual(new_res.status_code, 200)

                # 6) 自托管 CLI 安装包下载接口（已通过 scripts/build_cli_pack.sh 生成）
                pkg_res = await client.get("/api/cli/package.tgz")
                self.assertEqual(pkg_res.status_code, 200)
                self.assertGreater(len(pkg_res.content), 1000)
                self.assertEqual(pkg_res.content[:2], b"\x1f\x8b")
        finally:
            app.dependency_overrides.pop(deps.get_session, None)


if __name__ == "__main__":
    unittest.main()
