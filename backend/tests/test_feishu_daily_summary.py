"""飞书每日 21:00 发布总结服务单元测试与调度集成测试。"""

from __future__ import annotations

import unittest
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from app.models import TaskStatus, TaskType
from app.services import feishu_daily_summary as ds

CST = ZoneInfo("Asia/Shanghai")


def _task(
    *,
    task_type: TaskType = TaskType.material_send,
    status: TaskStatus = TaskStatus.completed,
    batch_id: str = "batch-1",
    payload: dict | None = None,
    result: dict | None = None,
    task_id: uuid.UUID | None = None,
    dialog_id: uuid.UUID | None = None,
    account_id: uuid.UUID | None = None,
):
    merged_payload = {"batch_id": batch_id, **(payload or {})}
    return SimpleNamespace(
        id=task_id or uuid.uuid4(),
        type=task_type,
        status=status,
        payload=merged_payload,
        result=result if result is not None else {},
        dialog_id=dialog_id,
        account_id=account_id or uuid.uuid4(),
        created_at=datetime(2026, 12, 10, 7, 0, tzinfo=timezone.utc),
        completed_at=datetime(2026, 12, 10, 7, 10, tzinfo=timezone.utc),
    )


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def exists(self, key: str) -> int:
        return 1 if key in self.store else 0

    async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool:
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    async def delete(self, key: str) -> int:
        return 1 if self.store.pop(key, None) is not None else 0


class DailySummaryRenderTests(unittest.TestCase):
    def test_empty_day_renders_compact_heartbeat(self) -> None:
        report = ds.build_report_from_tasks(
            [
                # 非发布类批次（按关键词找群 / 账号检测）必须被忽略
                _task(
                    task_type=TaskType.search_groups,
                    batch_id="search-1",
                    result={"accepted": 147},
                ),
                _task(
                    task_type=TaskType.account_check,
                    batch_id="check-1",
                ),
            ],
            report_date=date(2026, 12, 13),
            tz_name="Asia/Shanghai",
            window_start=datetime(2026, 12, 13, 0, 0, tzinfo=CST).astimezone(timezone.utc),
            window_end=datetime(2026, 12, 13, 21, 0, tzinfo=CST).astimezone(timezone.utc),
            health=ds.DailyAccountHealth(normal=13, abnormal=0, today_abnormal=0),
        )
        self.assertEqual(report.batch_total, 0)
        self.assertEqual(
            report.text,
            "\n".join(
                [
                    "【每日发布总结 · 2026年12月13日】",
                    "统计时段：00:00 – 21:00（东八区）",
                    "今日暂无发布任务",
                    "账号健康：100% · 正常 13 个 · 不正常 0 个（今日无新增异常）",
                ]
            ),
        )

    def test_publish_day_with_region_breakdown_and_excluded_search_batch(self) -> None:
        tasks = [
            # 找群批次应被完全排除
            _task(task_type=TaskType.search_groups, batch_id="b-search", result={"accepted": 147}),
            # 批次 1：俄罗斯素材群发（5 成功，1 失败）
            _task(
                task_type=TaskType.material_send,
                batch_id="b-ru-1",
                payload={"targets": [f"ru_{i}" for i in range(6)]},
                result={
                    "sent": 5,
                    "failed": 1,
                    "pending_approval": 0,
                    "results": [
                        {"target": f"ru_{i}", "country": "RU", "language": "ru", "sent": True}
                        for i in range(5)
                    ]
                    + [{"target": "ru_5", "country": "RU", "language": "en", "error": "muted"}],
                },
            ),
            # 批次 2：印尼素材群发（13 成功，2 失败，3 待审批）
            _task(
                task_type=TaskType.material_send,
                batch_id="b-id-1",
                payload={"targets": [f"id_{i}" for i in range(18)]},
                result={
                    "sent": 13,
                    "failed": 2,
                    "pending_approval": 3,
                    "results": [
                        {"target": f"id_{i}", "country": "ID", "language": "id", "sent": True}
                        for i in range(13)
                    ]
                    + [
                        {"target": "id_13", "country": "ID", "language": "ar", "error": "forbidden"},
                        {"target": "id_14", "country": "ID", "language": "en", "error": "forbidden"},
                    ]
                    + [
                        {"target": f"id_{i}", "country": "ID", "language": "id", "pending_approval": True}
                        for i in range(15, 18)
                    ],
                },
            ),
        ]
        report = ds.build_report_from_tasks(
            tasks,
            report_date=date(2026, 12, 10),
            tz_name="Asia/Shanghai",
            window_start=datetime(2026, 12, 10, 0, 0, tzinfo=CST).astimezone(timezone.utc),
            window_end=datetime(2026, 12, 10, 21, 0, tzinfo=CST).astimezone(timezone.utc),
            health=ds.DailyAccountHealth(normal=13, abnormal=0, today_abnormal=0),
        )
        self.assertEqual(report.batch_total, 2)
        self.assertEqual(report.batches_completed, 2)
        self.assertEqual(report.target_total, 24)
        self.assertEqual(report.succeeded, 18)
        self.assertEqual(report.failed, 3)
        self.assertEqual(report.pending_approval, 3)
        self.assertEqual(report.unfinished, 6)
        self.assertIn("发布批次：共 2 批（已完成 2 · 进行中 0）· 素材群发 2 批", report.text)
        self.assertIn("发布汇总：目标 24 个 · 成功 18（75%）· 失败 3 · 待审批 3", report.text)
        self.assertIn("分地区：\n· 印尼：13/18（失败 2 · 待审批 3）\n· 俄罗斯：5/6（失败 1）", report.text)
        self.assertIn("账号健康：100% · 正常 13 个 · 不正常 0 个（今日无新增异常）", report.text)
        self.assertIn("当日剩余：6 未完成（含待审批 3）", report.text)

    def test_handoff_dedup_in_progress_and_overflow_other_region(self) -> None:
        parent_id = uuid.uuid4()
        child_id = uuid.uuid4()
        lookup = ds._GeoLookup(
            by_username={
                "vn_pending": ("VN", "vi"),
                "my_cancel": ("MY", "ms"),
            }
        )
        tasks = [
            # 批次 1：接力转派（父任务跑 2 个后冻结，余下 3 个交给子任务）
            _task(
                task_id=parent_id,
                task_type=TaskType.material_send,
                status=TaskStatus.failed,
                batch_id="b-handoff",
                payload={"targets": ["ru1", "ru2", "id1", "id2", "id3"]},
                result={
                    "sent": 1,
                    "failed": 1,
                    "handoff_task_id": str(child_id),
                    "results": [
                        {"target": "ru1", "country": "RU", "language": "ru", "sent": True},
                        {"target": "ru2", "country": "RU", "language": "ru", "error": "err"},
                    ],
                },
            ),
            _task(
                task_id=child_id,
                task_type=TaskType.material_send,
                status=TaskStatus.completed,
                batch_id="b-handoff",
                payload={"targets": ["id1", "id2", "id3"], "handoff_from_task_id": str(parent_id)},
                result={
                    "sent": 2,
                    "failed": 0,
                    "pending_approval": 1,
                    "results": [
                        {"target": "id1", "country": "ID", "language": "id", "sent": True},
                        {"target": "id2", "country": "ID", "language": "id", "sent": True},
                        {"target": "id3", "country": "ID", "language": "id", "pending_approval": True},
                    ],
                },
            ),
            # 批次 2：进行中任务，通过 lookup 解析未处理目标的地区
            _task(
                task_type=TaskType.join_and_send,
                status=TaskStatus.running,
                batch_id="b-running",
                payload={"targets": ["@vn_pending"]},
                result={},
            ),
            # 批次 3：已取消批次
            _task(
                task_type=TaskType.material_send,
                status=TaskStatus.cancelled,
                batch_id="b-cancelled",
                payload={"targets": ["@my_cancel"]},
                result={},
            ),
            # 补充 4 个额外地区，验证前 5 之后汇总到「其他」
            _task(
                task_type=TaskType.group_broadcast,
                status=TaskStatus.completed,
                batch_id="b-th",
                payload={"country": "TH", "language": "th"},
            ),
            _task(
                task_type=TaskType.group_broadcast,
                status=TaskStatus.completed,
                batch_id="b-ph",
                payload={"country": "PH", "language": "tl"},
            ),
            _task(
                task_type=TaskType.group_broadcast,
                status=TaskStatus.completed,
                batch_id="b-sg",
                payload={"country": "SG", "language": "en"},
            ),
            _task(
                task_type=TaskType.group_broadcast,
                status=TaskStatus.completed,
                batch_id="b-us",
                payload={"country": "US", "language": "en"},
            ),
        ]
        report = ds.build_report_from_tasks(
            tasks,
            report_date=date(2026, 12, 10),
            tz_name="Asia/Shanghai",
            window_start=datetime(2026, 12, 10, 0, 0, tzinfo=CST).astimezone(timezone.utc),
            window_end=datetime(2026, 12, 10, 21, 0, tzinfo=CST).astimezone(timezone.utc),
            health=ds.DailyAccountHealth(normal=11, abnormal=2, today_abnormal=2),
            lookup=lookup,
        )
        # 目标总数：接力批次 5 + 进行中 1 + 取消 1 + 4 个群发 = 11（绝不因接力变成 14）
        self.assertEqual(report.batch_total, 7)
        self.assertEqual(report.batches_completed, 5)
        self.assertEqual(report.batches_in_progress, 1)
        self.assertEqual(report.batches_cancelled, 1)
        self.assertEqual(report.target_total, 11)
        self.assertEqual(report.succeeded, 7)
        self.assertEqual(report.failed, 1)
        self.assertEqual(report.pending_approval, 1)
        self.assertEqual(report.in_progress_items, 1)
        self.assertEqual(report.cancelled_items, 1)
        self.assertEqual(report.unfinished, 4)
        self.assertIn("· 印尼：2/3（待审批 1）", report.text)
        self.assertIn("· 俄罗斯：1/2（失败 1）", report.text)
        self.assertIn("· 其他地区：", report.text)
        self.assertIn("账号健康：85% · 正常 11 个 · 不正常 2 个（今日新增异常 2 个）", report.text)
        self.assertIn("当日剩余：4 未完成（含待审批 1 · 进行中 1 · 已取消 1）", report.text)

    def test_all_unlabeled_regions_omits_region_breakdown_block(self) -> None:
        tasks = [
            _task(
                task_type=TaskType.bulk_pm,
                batch_id="b-pm",
                payload={"targets": ["u1", "u2"]},
                result={"sent": 2, "failed": 0},
            )
        ]
        report = ds.build_report_from_tasks(
            tasks,
            report_date=date(2026, 12, 10),
            tz_name="Asia/Shanghai",
            window_start=datetime(2026, 12, 10, 0, 0, tzinfo=CST).astimezone(timezone.utc),
            window_end=datetime(2026, 12, 10, 21, 0, tzinfo=CST).astimezone(timezone.utc),
            health=ds.DailyAccountHealth(normal=5, abnormal=0, today_abnormal=0),
        )
        self.assertNotIn("分地区：", report.text)
        self.assertIn("覆盖范围：未标注 · 语言：未标注", report.text)


class DailySummaryDbQueryTests(unittest.IsolatedAsyncioTestCase):
    async def test_build_geo_lookup_and_health_sql_use_valid_orm_columns(self) -> None:
        dialog_id = uuid.uuid4()
        executed_stmts: list[str] = []

        class _FakeResult:
            def __init__(self, rows):
                self._rows = rows

            def all(self):
                return self._rows

        class _FakeSession:
            async def execute(self, stmt):
                sql = str(stmt)
                executed_stmts.append(sql)
                if "FROM dialogs" in sql:
                    return _FakeResult([(dialog_id, -100123456789)])
                if "FROM group_profiles" in sql:
                    return _FakeResult(
                        [
                            (123456789, "ru_group", "https://t.me/+AbCdEf123", "RU", "ru"),
                        ]
                    )
                if "FROM tg_accounts" in sql:
                    return _FakeResult([("healthy", 13)])
                return _FakeResult([])

            async def scalar(self, stmt):
                executed_stmts.append(str(stmt))
                return 0

        fake_session = _FakeSession()
        tasks = [
            _task(
                task_type=TaskType.material_send,
                dialog_id=dialog_id,
                payload={"targets": ["@ru_group", "https://t.me/+AbCdEf123", -100123456789]},
            )
        ]
        lookup = await ds._build_geo_lookup(fake_session, tasks)
        self.assertEqual(lookup.lookup_token(-100123456789), ("RU", "ru"))
        self.assertEqual(lookup.lookup_token("@ru_group"), ("RU", "ru"))
        self.assertEqual(lookup.lookup_token("https://t.me/+AbCdEf123"), ("RU", "ru"))
        self.assertEqual(lookup.lookup_token(dialog_id), ("RU", "ru"))

        health = await ds._query_daily_account_health(
            fake_session,
            day_start_utc=datetime(2026, 12, 10, 0, 0, tzinfo=CST).astimezone(timezone.utc),
            window_end_utc=datetime(2026, 12, 10, 21, 0, tzinfo=CST).astimezone(timezone.utc),
            publish_account_ids={uuid.uuid4()},
        )
        self.assertEqual((health.normal, health.abnormal, health.today_abnormal), (13, 0, 0))
        self.assertTrue(any("group_profiles.invite_link" in s for s in executed_stmts))


class DailySummarySchedulerTests(unittest.IsolatedAsyncioTestCase):
    def test_should_trigger_window_in_cst(self) -> None:
        with (
            patch.object(ds.settings, "feishu_daily_summary_enabled", True),
            patch.object(ds.settings, "feishu_daily_summary_webhook_url", ""),
            patch.object(ds.settings, "feishu_batch_webhook_url", "https://open.feishu.cn/hook/test"),
            patch.object(ds.settings, "feishu_daily_summary_time", "21:00"),
            patch.object(ds.settings, "feishu_daily_summary_tz", "Asia/Shanghai"),
            patch.object(ds.settings, "feishu_daily_summary_grace_minutes", 60),
        ):
            # 20:59 CST -> 不触发
            self.assertIsNone(ds.should_trigger_now(datetime(2026, 12, 10, 12, 59, tzinfo=timezone.utc)))
            # 21:00 CST -> 触发 2026-12-10
            self.assertEqual(
                ds.should_trigger_now(datetime(2026, 12, 10, 13, 0, tzinfo=timezone.utc)),
                date(2026, 12, 10),
            )
            # 21:45 CST（重启补发宽限窗口内）-> 触发 2026-12-10
            self.assertEqual(
                ds.should_trigger_now(datetime(2026, 12, 10, 13, 45, tzinfo=timezone.utc)),
                date(2026, 12, 10),
            )
            # 22:00 CST（超宽限窗口）-> 不触发
            self.assertIsNone(ds.should_trigger_now(datetime(2026, 12, 10, 14, 0, tzinfo=timezone.utc)))

    def test_webhook_fallback_and_override(self) -> None:
        with (
            patch.object(ds.settings, "feishu_daily_summary_webhook_url", ""),
            patch.object(ds.settings, "feishu_batch_webhook_url", "https://open.feishu.cn/hook/batch"),
        ):
            self.assertEqual(ds.resolve_webhook_url(), "https://open.feishu.cn/hook/batch")
        with (
            patch.object(ds.settings, "feishu_daily_summary_webhook_url", "https://open.feishu.cn/hook/daily"),
            patch.object(ds.settings, "feishu_batch_webhook_url", "https://open.feishu.cn/hook/batch"),
        ):
            self.assertEqual(ds.resolve_webhook_url(), "https://open.feishu.cn/hook/daily")

    async def test_tick_dedupe_retry_and_manual_send_isolation(self) -> None:
        fake_redis = _FakeRedis()
        sample_report = ds.DailySummaryReport(
            report_date=date(2026, 12, 10),
            tz_name="Asia/Shanghai",
            window_start=datetime(2026, 12, 10, 0, 0, tzinfo=CST).astimezone(timezone.utc),
            window_end=datetime(2026, 12, 10, 21, 0, tzinfo=CST).astimezone(timezone.utc),
            text="【每日发布总结 · 2026年12月10日】\n测试正文",
        )

        @asynccontextmanager
        async def fake_scope():
            yield object()

        post_mock = AsyncMock(side_effect=[None, RuntimeError("network boom"), None])

        with (
            patch.object(ds.settings, "feishu_daily_summary_enabled", True),
            patch.object(ds.settings, "feishu_daily_summary_webhook_url", "https://open.feishu.cn/hook/daily"),
            patch.object(ds.settings, "feishu_daily_summary_time", "21:00"),
            patch.object(ds.settings, "feishu_daily_summary_tz", "Asia/Shanghai"),
            patch.object(ds.settings, "feishu_daily_summary_grace_minutes", 60),
            patch.object(ds, "session_scope", fake_scope),
            patch.object(ds, "generate_daily_summary", AsyncMock(return_value=sample_report)),
            patch.object(ds, "get_redis", return_value=fake_redis),
            patch.object(ds, "_post_feishu_text", post_mock),
        ):
            # 1) 19:30 CST 管理员手动测试发送（claim_dedupe=False）不应占用 21:00 去重锁
            manual_sent, _ = await ds.send_daily_summary(
                target_date=date(2026, 12, 10),
                claim_dedupe=False,
            )
            self.assertTrue(manual_sent)
            self.assertFalse(await ds.is_sent_for_date(date(2026, 12, 10)))

            # 2) 21:00 CST 首次自动触发遇到网络失败：释放去重锁，下一轮可重试
            due_time = datetime(2026, 12, 10, 13, 0, tzinfo=timezone.utc)
            self.assertFalse(await ds.tick(now_utc=due_time))
            self.assertFalse(await ds.is_sent_for_date(date(2026, 12, 10)))

            # 3) 21:01 CST 重试成功：写入去重锁
            retry_time = datetime(2026, 12, 10, 13, 1, tzinfo=timezone.utc)
            self.assertTrue(await ds.tick(now_utc=retry_time))
            self.assertTrue(await ds.is_sent_for_date(date(2026, 12, 10)))

            # 4) 21:05 CST 再次轮询：已去重，不再重复发送
            again_time = datetime(2026, 12, 10, 13, 5, tzinfo=timezone.utc)
            self.assertFalse(await ds.tick(now_utc=again_time))
            self.assertEqual(post_mock.await_count, 3)


if __name__ == "__main__":
    unittest.main()
