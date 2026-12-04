#!/usr/bin/env python3
"""回填飞书表格里历史行的语言码。

「国家/地区」列现在回传群档案的语言码（en / vi / th），但改造之前写的行是空的。
这些行在消息记录里有直链信息，在群档案里有语言，对回去就能补。

默认 dry-run，只打印会改多少行、缺多少；加 ``--apply`` 才真正调飞书批量更新。
放在 ``app/scripts`` 是因为镜像只 COPY 了 ``app``；在 worker 容器里跑：

    docker exec tgcc-worker-1 python -m app.scripts.backfill_feishu_language --dry-run
    docker exec tgcc-worker-1 python -m app.scripts.backfill_feishu_language --apply

只读数据库；只改飞书表格「国家/地区」列为空的行，已经填了国家名的行不动。
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.db import SessionFactory
from app.models import Dialog, GroupProfile, Message
from app.models.enums import MessageDirection
from app.services import feishu_bitable

# 表格里最早的行是 12 月初；只有我们发出去的素材群发消息才会进表
DEFAULT_SINCE_DAYS = 60
_BATCH = 500


def bare_chat_id(dialog_chat_id: int) -> int:
    """dialogs.tg_chat_id 带 -100 标记，group_profiles.tg_chat_id 是未标记正数。"""
    value = abs(int(dialog_chat_id))
    return value % 10**10 if value >= 10**10 else value


async def link_language_pairs(since: datetime, limit: int) -> list[tuple[str, str]]:
    """消息记录 → [(消息直链, 语言码)]，规则与 worker 的 ``_message_link`` 一致。"""
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    offset = 0
    async with SessionFactory() as session:
        while True:
            rows = (
                await session.execute(
                    select(Message.tg_message_id, Dialog.tg_chat_id)
                    .join(Dialog, Dialog.id == Message.dialog_id)
                    .where(
                        Message.tg_message_id.is_not(None),
                        Message.created_at >= since,
                        Message.direction == MessageDirection.outgoing,
                    )
                    .order_by(Message.created_at.desc())
                    .offset(offset)
                    .limit(_BATCH)
                )
            ).all()
            if not rows:
                break
            offset += len(rows)
            chat_ids = {bare_chat_id(chat_id) for _, chat_id in rows}
            profiles = (
                await session.scalars(
                    select(GroupProfile).where(GroupProfile.tg_chat_id.in_(chat_ids))
                )
            ).all()
            by_chat: dict[int, list[GroupProfile]] = {}
            for profile in profiles:
                by_chat.setdefault(int(profile.tg_chat_id), []).append(profile)
            for message_tg_id, dialog_chat_id in rows:
                chat_id = bare_chat_id(dialog_chat_id)
                language = ""
                username = ""
                for profile in by_chat.get(chat_id, []):
                    if not username:
                        username = str(profile.username or "").strip()
                    candidate = str(profile.language or "").strip()
                    if candidate and candidate != "unknown":
                        language = candidate
                        break
                if not language or not message_tg_id:
                    continue
                link = (
                    f"https://t.me/{username}/{int(message_tg_id)}"
                    if username
                    else f"https://t.me/c/{chat_id}/{int(message_tg_id)}"
                )
                if link in seen:
                    continue
                seen.add(link)
                pairs.append((link, language))
                if limit and len(pairs) >= limit:
                    return pairs
    return pairs


async def run(args: argparse.Namespace) -> int:
    since = datetime.now(timezone.utc) - timedelta(days=args.since_days)
    pairs = await link_language_pairs(since, args.limit)
    print(f"candidates={len(pairs)} since={since.date()} apply={args.apply}", flush=True)
    for link, language in pairs[:10]:
        print(f"  {link} -> {language}", flush=True)
    report = await feishu_bitable.backfill_languages(pairs, dry_run=not args.apply)
    print(
        f"SUMMARY updated={report['updated']} missing={len(report['missing'])} "
        f"errors={len(report['errors'])}",
        flush=True,
    )
    for error in report["errors"]:
        print(f"ERROR {error}", flush=True)
    return 0 if not report["errors"] else 2


def main() -> None:
    parser = argparse.ArgumentParser(description="回填飞书表格历史行的语言码")
    parser.add_argument("--apply", action="store_true", help="真正写飞书；默认只预览")
    parser.add_argument("--limit", type=int, default=0, help="最多处理多少条链接（0=不限）")
    parser.add_argument("--since-days", type=int, default=DEFAULT_SINCE_DAYS, help="回看天数")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
