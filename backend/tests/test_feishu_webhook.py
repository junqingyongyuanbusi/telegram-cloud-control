"""批次完成通知：精简 6 行文案、地区/语言解析、接力去重计数与账号健康汇总。"""

from __future__ import annotations

import unittest
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from app.models import AccountStatus, TaskStatus, TaskType
from app.services import feishu_webhook
from app.services.feishu_webhook import (
    AccountHealthSummary,
    _render,
    _resolve_geo_from_db,
    notify_batch_complete,
)

BATCH = uuid.UUID("076acdc2-fab8-46b4-b91c-89089d26d52d")
START = datetime(2026, 12, 10, 2, 30, tzinfo=timezone.utc)


def _task(
    *,
    task_type: TaskType = TaskType.material_send,
    status: TaskStatus = TaskStatus.completed,
    payload: dict | None = None,
    result: dict | None = None,
    error: str = "",
    minutes: int = 0,
    seconds: int = 0,
    account: str = "00000001",
    task_id: uuid.UUID | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=task_id or uuid.uuid4(),
        type=task_type,
        status=status,
        payload=payload or {},
        result=result or {},
        error=error,
        account_id=uuid.UUID(account * 4),
        created_at=START,
        completed_at=(
            START + timedelta(minutes=minutes, seconds=seconds)
            if status != TaskStatus.pending
            else None
        ),
    )


def _account(
    *,
    status: AccountStatus = AccountStatus.healthy,
    archived_at: datetime | None = None,
    account_id: uuid.UUID | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=account_id or uuid.uuid4(),
        status=status,
        archived_at=archived_at,
    )


class RenderTest(unittest.TestCase):
    def test_material_send_renders_compact_summary(self) -> None:
        tasks = [
            _task(
                status=TaskStatus.completed,
                payload={"targets": [f"@g{i}" for i in range(23)]},
                result={
                    "sent": 20,
                    "failed": 1,
                    "pending_approval": 2,
                    "results": [
                        {"target": "@g0", "sent": True, "country": "VN", "language": "vi"},
                        {"target": "@g1", "sent": True, "country": "TH", "language": "th"},
                    ],
                },
                minutes=5,
                seconds=31,
            ),
            _task(
                status=TaskStatus.completed,
                payload={"targets": [f"@h{i}" for i in range(18)]},
                result={
                    "sent": 18,
                    "failed": 0,
                    "pending_approval": 0,
                    "results": [
                        {"target": "@h0", "sent": True, "country": "VN", "language": "vi"},
                    ],
                },
                minutes=8,
            ),
        ]
        health = AccountHealthSummary(normal=27, abnormal=4, batch_abnormal=1)
        text = _render(BATCH, tasks, today_seq=1, health=health)
        lines = text.splitlines()

        self.assertEqual(len(lines), 6)
        self.assertEqual(lines[0], "【今日第 1 次任务 · 素材群发】")
        expected_start = START.astimezone().strftime("%Y年%m月%d日 %H:%M")
        self.assertEqual(lines[1], f"时间：{expected_start} 开始 · 持续 8分0秒")
        self.assertEqual(lines[2], "推广地区：越南、泰国 · 语言：越南语、泰语")
        self.assertEqual(lines[3], "任务目标：41 个 · 成功 38 · 失败 1")
        self.assertEqual(lines[4], "账号健康：87% · 正常 27 个 · 不正常 4 个（本批异常 1 个）")
        self.assertEqual(lines[5], "当日剩余任务：3 未完成（含待审批 2）")

    def test_search_groups_omits_verbose_error_dump(self) -> None:
        tasks = [
            *[
                _task(
                    task_type=TaskType.search_groups,
                    status=TaskStatus.completed,
                    payload={"country": "TH", "languages": ["th", "en"]},
                    result={"country": "TH", "languages": ["th", "en"], "accepted": 1 if i < 18 else 0, "needs_review": 1 if i < 5 else 0},
                    minutes=5,
                    seconds=31,
                )
                for i in range(27)
            ],
            *[
                _task(
                    task_type=TaskType.search_groups,
                    status=TaskStatus.failed,
                    payload={"country": "TH", "languages": ["th", "en"]},
                    result={"total": 1},
                    error="找群失败：Telegram 调用失败 (FrozenMethodInvalidError: You tried to use a method...)",
                    minutes=1,
                )
                for _ in range(4)
            ],
        ]
        health = AccountHealthSummary(normal=27, abnormal=4, batch_abnormal=4)
        text = _render(BATCH, tasks, today_seq=2, health=health)

        self.assertIn("【今日第 2 次任务 · 按关键词找群】", text)
        self.assertIn("推广地区：泰国 · 语言：泰语、英语", text)
        self.assertIn("任务目标：31 个 · 成功 27 · 失败 4（保留 18 群 · 待确认 5 群）", text)
        self.assertIn("账号健康：87% · 正常 27 个 · 不正常 4 个（本批异常 4 个）", text)
        self.assertIn("当日剩余任务：4 未完成", text)
        self.assertNotIn("FrozenMethodInvalidError", text)
        self.assertNotIn("失败账号：", text)

    def test_handoff_child_does_not_double_count_targets(self) -> None:
        parent_id = uuid.uuid4()
        child_id = uuid.uuid4()
        parent = _task(
            task_id=parent_id,
            status=TaskStatus.failed,
            payload={"targets": [f"@g{i}" for i in range(10)]},
            result={"sent": 4, "failed": 0, "handoff_task_id": str(child_id)},
            minutes=2,
        )
        child = _task(
            task_id=child_id,
            status=TaskStatus.completed,
            payload={
                "targets": [f"@g{i}" for i in range(4, 10)],
                "handoff_from_task_id": str(parent_id),
            },
            result={"sent": 5, "failed": 1},
            minutes=5,
        )
        text = _render(
            BATCH,
            [parent, child],
            today_seq=3,
            health=AccountHealthSummary(normal=20, abnormal=1, batch_abnormal=1),
        )
        self.assertIn("任务目标：10 个 · 成功 9 · 失败 1", text)
        self.assertIn("当日剩余任务：1 未完成", text)

    def test_aborted_leaf_failure_counts_unprocessed_targets_as_failed(self) -> None:
        task = _task(
            status=TaskStatus.failed,
            payload={"targets": [f"@g{i}" for i in range(10)]},
            result={"sent": 4, "failed": 0},
            error="账号已冻结",
            minutes=3,
        )
        text = _render(
            BATCH,
            [task],
            health=AccountHealthSummary(normal=9, abnormal=1, batch_abnormal=1),
        )
        self.assertIn("任务目标：10 个 · 成功 4 · 失败 6", text)
        self.assertIn("当日剩余任务：6 未完成", text)

    def test_cancelled_tasks_and_join_and_send_early_cancel(self) -> None:
        t1 = _task(
            task_type=TaskType.join_and_send,
            status=TaskStatus.completed,
            payload={"targets": ["@g1", "@g2", "@g3", "@g4", "@g5"]},
            result={"sent": 2, "joined": 2, "cancelled": True, "total": 5, "results": []},
            minutes=2,
        )
        t2 = _task(
            task_type=TaskType.join_and_send,
            status=TaskStatus.cancelled,
            payload={"targets": ["@g6", "@g7", "@g8"]},
            result={},
            minutes=2,
        )
        text = _render(
            BATCH,
            [t1, t2],
            health=AccountHealthSummary(normal=10, abnormal=0, batch_abnormal=0),
        )
        self.assertIn("任务目标：8 个 · 成功 2 · 失败 0", text)
        self.assertIn("账号健康：100% · 正常 10 个 · 不正常 0 个（本批无异常）", text)
        self.assertIn("当日剩余任务：6 未完成（已取消 6）", text)

    def test_group_broadcast_with_handoff(self) -> None:
        p_id = uuid.uuid4()
        c_id = uuid.uuid4()
        tasks = [
            _task(
                task_id=p_id,
                task_type=TaskType.group_broadcast,
                status=TaskStatus.failed,
                result={"handoff_task_id": str(c_id)},
                minutes=1,
            ),
            _task(
                task_id=c_id,
                task_type=TaskType.group_broadcast,
                status=TaskStatus.completed,
                payload={"handoff_from_task_id": str(p_id)},
                result={"tg_chat_id": 123, "country": "ID", "language": "id"},
                minutes=2,
            ),
            _task(
                task_type=TaskType.group_broadcast,
                status=TaskStatus.failed,
                result={},
                minutes=2,
            ),
        ]
        text = _render(
            BATCH,
            tasks,
            health=AccountHealthSummary(normal=18, abnormal=2, batch_abnormal=2),
        )
        self.assertIn("推广地区：印尼 · 语言：印尼语", text)
        self.assertIn("任务目标：2 个 · 成功 1 · 失败 1", text)
        self.assertIn("当日剩余任务：1 未完成", text)

    def test_language_country_fallback_respects_ambiguity_and_explicit_country(self) -> None:
        # 单一主归属语言可兜底补地区
        vi_task = _task(result={"sent": 1, "results": [{"language": "vi"}]}, minutes=1)
        self.assertIn("推广地区：越南 · 语言：越南语", _render(BATCH, [vi_task]))

        # 跨多国语言（英语）不强猜地区
        en_task = _task(result={"sent": 1, "results": [{"language": "en"}]}, minutes=1)
        self.assertIn("推广地区：未标注 · 语言：英语", _render(BATCH, [en_task]))

        # 已明确指定新加坡时，马来语不会误补成马来西亚
        sg_task = _task(
            task_type=TaskType.search_groups,
            payload={"country": "SG", "languages": ["ms", "en"]},
            result={"country": "SG", "languages": ["ms", "en"]},
            minutes=1,
        )
        self.assertIn("推广地区：新加坡 · 语言：马来语、英语", _render(BATCH, [sg_task]))

    def test_unknown_geo_and_empty_health(self) -> None:
        task = _task(
            task_type=TaskType.bulk_pm,
            payload={"targets": ["@u1", "@u2"]},
            result={"sent": 2, "failed": 0},
            minutes=1,
        )
        text = _render(BATCH, [task])
        self.assertIn("推广地区：未标注 · 语言：未标注", text)
        self.assertIn("账号健康：— · 正常 0 个 · 不正常 0 个", text)
        self.assertIn("当日剩余任务：0 未完成", text)


class GeoResolutionTest(unittest.IsolatedAsyncioTestCase):
    async def test_resolve_geo_from_group_profiles_and_dedupe_by_chat_id(self) -> None:
        class _FakeResult:
            def __init__(self, rows):
                self._rows = rows

            def all(self):
                return self._rows

        class _FakeSession:
            async def execute(self, stmt):
                # 同一个群被两个号建档，再加一个只有泰语没有国家的群
                return _FakeResult(
                    [
                        (1001, "VN", "vi"),
                        (1001, "VN", "vi"),
                        (1002, None, "th"),
                    ]
                )

        task = _task(
            payload={"targets": ["https://t.me/vn_group", "https://t.me/+abc_123"]},
            result={"sent": 2, "failed": 0},
        )
        regions, languages = await _resolve_geo_from_db(_FakeSession(), [task])
        self.assertEqual(set(regions), {"越南", "泰国"})
        self.assertEqual(set(languages), {"越南语", "泰语"})


class NotifyFlowTest(unittest.IsolatedAsyncioTestCase):
    async def test_notify_batch_complete_sends_formatted_payload(self) -> None:
        acc_ok_id = uuid.uuid4()
        acc_bad_id = uuid.uuid4()
        tasks = [
            _task(
                status=TaskStatus.completed,
                payload={"batch_id": str(BATCH), "targets": ["@g1", "@g2"]},
                result={"sent": 2, "failed": 0, "results": [{"country": "VN", "language": "vi"}]},
                minutes=3,
            ),
        ]
        tasks[0].account_id = acc_ok_id
        batch_accounts = [
            _account(status=AccountStatus.healthy, account_id=acc_ok_id),
        ]

        class _ListRes:
            def __init__(self, items):
                self._items = items

            def all(self):
                return self._items

        class _FakeSession:
            def __init__(self):
                self.scalars_calls = 0

            async def scalars(self, stmt):
                self.scalars_calls += 1
                if self.scalars_calls == 1:
                    return _ListRes(tasks)
                if self.scalars_calls == 2:
                    return _ListRes(batch_accounts)
                return _ListRes([])

            async def scalar(self, stmt, params=None):
                # _today_batch_seq 返回今日第 3 次任务
                return 3

            async def execute(self, stmt):
                sql_str = str(stmt)
                if "tg_accounts" in sql_str:
                    return _ListRes([(AccountStatus.healthy, 18), (AccountStatus.frozen, 2)])
                return _ListRes([])

        @asynccontextmanager
        async def _fake_scope():
            yield _FakeSession()

        class _FakeRedis:
            async def set(self, key, value, nx=False, ex=None):
                return True

        posted: list[dict] = []

        class _FakeResp:
            def json(self):
                return {"code": 0}

        class _FakeClient:
            def __init__(self, timeout=None):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, json=None):
                posted.append({"url": url, "json": json})
                return _FakeResp()

        from app.config import settings

        original = settings.feishu_batch_webhook_url
        settings.feishu_batch_webhook_url = "https://example.invalid/hook"
        try:
            with (
                mock.patch.object(feishu_webhook, "session_scope", _fake_scope),
                mock.patch.object(feishu_webhook, "get_redis", return_value=_FakeRedis()),
                mock.patch.object(feishu_webhook.httpx, "AsyncClient", _FakeClient),
            ):
                sent = await notify_batch_complete(BATCH)
        finally:
            settings.feishu_batch_webhook_url = original

        self.assertTrue(sent)
        self.assertEqual(len(posted), 1)
        body = posted[0]["json"]["content"]["text"]
        self.assertIn("【今日第 3 次任务 · 素材群发】", body)
        self.assertIn("推广地区：越南 · 语言：越南语", body)
        self.assertIn("任务目标：2 个 · 成功 2 · 失败 0", body)
        self.assertIn("账号健康：90% · 正常 18 个 · 不正常 2 个（本批无异常）", body)
        self.assertIn("当日剩余任务：0 未完成", body)


class GateTest(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_without_url(self) -> None:
        from app.config import settings

        original = settings.feishu_batch_webhook_url
        settings.feishu_batch_webhook_url = ""
        try:
            self.assertFalse(await notify_batch_complete(BATCH))
        finally:
            settings.feishu_batch_webhook_url = original

    async def test_disabled_without_batch_id(self) -> None:
        from app.config import settings

        original = settings.feishu_batch_webhook_url
        settings.feishu_batch_webhook_url = "https://example.invalid/hook"
        try:
            self.assertFalse(await notify_batch_complete(None))
        finally:
            settings.feishu_batch_webhook_url = original


if __name__ == "__main__":
    unittest.main()
