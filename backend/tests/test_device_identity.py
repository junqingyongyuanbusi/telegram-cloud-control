"""设备指纹稳定性回归测试。

背景：老号与手工登录号在库里没有 device_model，连接时曾用 random 从官方客户端表里挑，
同一个号每次重连都换一台设备，在服务端看就是「一个账号在多台设备间切换」。这里锁住
三件事：按账号 id 取身份是确定性的、平台偏好生效、登录临时客户端与库里指纹一致。

运行：
    cd backend && .venv/bin/python -m unittest tests/test_device_identity.py
"""

from __future__ import annotations

import asyncio
import types
import unittest
import uuid
from unittest.mock import patch

from app.models import TgAccount
from app.services.official import OFFICIAL_CLIENTS, official_client_for
from app.worker.login import build_login_client
from app.worker.telethon_account import persist_identity


class OfficialClientForTest(unittest.TestCase):
    def test_same_seed_returns_same_client(self):
        first = official_client_for("5f0c2f34-0000-4000-8000-000000000001")
        second = official_client_for("5f0c2f34-0000-4000-8000-000000000001")
        self.assertEqual(first, second)
        self.assertIn(first, OFFICIAL_CLIENTS)

    def test_platform_preference_is_kept(self):
        for seed in ("a", "b", "c", "d"):
            self.assertEqual(official_client_for(seed, prefer="ios").lang_pack, "ios")
            self.assertEqual(official_client_for(seed, prefer="tdesktop").lang_pack, "tdesktop")

    def test_seeds_spread_across_devices(self):
        picked = {official_client_for(f"account-{index}").device_model for index in range(40)}
        self.assertGreater(len(picked), 3)


class LoginClientIdentityTest(unittest.TestCase):
    def _build(self, account: TgAccount) -> object:
        fake_settings = types.SimpleNamespace(
            telegram_api_id=12345,
            telegram_api_hash="0123456789abcdef0123456789abcdef",
        )
        with patch("app.worker.login.settings", fake_settings):
            return build_login_client(account=account)

    def test_login_uses_stored_fingerprint(self):
        account = TgAccount(
            id=uuid.uuid4(),
            device_model="Samsung SM-S918B",
            system_version="SDK 34",
            app_version="11.2.3",
            lang_code="zh",
        )
        client = self._build(account)
        self.assertEqual(client._init_request.device_model, "Samsung SM-S918B")
        self.assertEqual(client._init_request.system_version, "SDK 34")
        self.assertEqual(client._init_request.app_version, "11.2.3")
        self.assertEqual(client._init_request.lang_code, "zh")

    def test_login_without_fingerprint_is_stable(self):
        account = TgAccount(id=uuid.uuid4())
        first = self._build(account)
        second = self._build(account)
        self.assertEqual(first._init_request.device_model, second._init_request.device_model)
        self.assertEqual(first._init_request.app_version, second._init_request.app_version)


class _FakeSession:
    async def flush(self) -> None:
        return None


class PersistIdentityTest(unittest.TestCase):
    def test_missing_fingerprint_is_filled_and_stays_stable(self):
        account = TgAccount(id=uuid.uuid4())
        asyncio.run(persist_identity(_FakeSession(), account, None))
        first = (account.device_model, account.system_version, account.app_version)
        self.assertTrue(all(first))
        self.assertEqual(account.client_kind, official_client_for(str(account.id)).lang_pack)

        asyncio.run(persist_identity(_FakeSession(), account, None))
        self.assertEqual((account.device_model, account.system_version, account.app_version), first)

    def test_existing_fingerprint_is_not_overwritten(self):
        account = TgAccount(
            id=uuid.uuid4(),
            device_model="iPhone 15 Pro",
            system_version="iOS 17.5",
            app_version="11.2.0",
        )
        asyncio.run(persist_identity(_FakeSession(), account, None))
        self.assertEqual(account.device_model, "iPhone 15 Pro")
        self.assertEqual(account.app_version, "11.2.0")


if __name__ == "__main__":
    unittest.main()
