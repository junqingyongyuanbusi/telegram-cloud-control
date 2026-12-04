"""批次完成通知：汇总文案只写真实发生的计数，没配 webhook 时静默关闭。"""

from __future__ import annotations

import unittest
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.models import TaskStatus, TaskType
from app.services.feishu_webhook import _render, notify_batch_complete

BATCH = uuid.UUID("076acdc2-fab8-46b4-b91c-89089d26d52d")
START = datetime(2026, 12, 3, 3, 0, tzinfo=timezone.utc)


def _task(
    *,
    status: TaskStatus,
    result: dict | None = None,
    error: str = "",
    minutes: int = 0,
    account: str = "00000001",
) -> SimpleNamespace:
    return SimpleNamespace(
        type=TaskType.material_send,
        status=status,
        result=result or {},
        error=error,
        account_id=uuid.UUID(account * 4),
        created_at=START,
        completed_at=START + timedelta(minutes=minutes) if status != TaskStatus.pending else None,
    )


class RenderTest(unittest.TestCase):
    def test_completed_batch_shows_counts(self) -> None:
        tasks = [
            _task(status=TaskStatus.completed, result={"sent": 20, "failed": 1, "pending_approval": 2}, minutes=5),
            _task(status=TaskStatus.completed, result={"sent": 18, "failed": 0, "pending_approval": 0}, minutes=8),
        ]
        text = _render(BATCH, tasks)
        self.assertIn("【批次完成】素材群发", text)
        self.assertIn("批次 076acdc2 · 2 个号 · 耗时 8 分 0 秒", text)
        self.assertIn("账号：成功 2 · 失败 0 · 取消 0", text)
        self.assertIn("发送：成功 38 条 · 失败 1 条 · 待审批 2 条", text)
        self.assertNotIn("失败账号：", text)

    def test_failed_task_lists_error(self) -> None:
        tasks = [
            _task(status=TaskStatus.completed, result={"sent": 5}, minutes=2),
            _task(
                status=TaskStatus.failed,
                result={"sent": 0, "failed": 3},
                error="账号被封禁\n第二行细节",
                minutes=3,
                account="0000000a",
            ),
        ]
        text = _render(BATCH, tasks)
        self.assertIn("账号：成功 1 · 失败 1 · 取消 0", text)
        self.assertIn("失败账号：", text)
        self.assertIn("· 0000000a：账号被封禁", text)
        self.assertNotIn("第二行细节", text)

    def test_join_batch_shows_join_counts(self) -> None:
        tasks = [
            _task(
                status=TaskStatus.completed,
                result={"joined": 7, "already": 2, "pending_approval": 1, "sent": 6},
                minutes=4,
            )
        ]
        text = _render(BATCH, tasks)
        self.assertIn("加群：新加 7 · 已在群 2", text)
        self.assertIn("发送：成功 6 条 · 失败 0 条 · 待审批 1 条", text)

    def test_zero_metrics_are_omitted(self) -> None:
        text = _render(BATCH, [_task(status=TaskStatus.cancelled, minutes=1)])
        self.assertIn("账号：成功 0 · 失败 0 · 取消 1", text)
        self.assertNotIn("发送：", text)
        self.assertNotIn("加群：", text)
        self.assertNotIn("目标：", text)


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
