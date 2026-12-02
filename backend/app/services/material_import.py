"""粘贴「Code / Telegram Message」块的解析与入库。

编码占一行，下面的行都是这条消息，可以换行，遇到下一个编码行才结束；
`Code` / `Telegram Message` 是分组表头，跳过。
素材名就是编码本身，可以重复；`seq` 是全库文字素材的连续编号，跨名称递增不重置。
同一名称下内容相同的消息只入库一次，所以重复粘贴同一段不会产生重复素材。
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Material, MaterialKind

#: 分组表头，大小写不敏感
_HEADER_LINES = {"code", "telegram message"}
#: 素材编码：字母、数字、下划线、短横线
_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
#: 编号锁的键（"tgcc"），只用来串行化「读最大值 + 插入」
_SEQ_LOCK_KEY = 0x74676363


@dataclass(frozen=True)
class MessagePair:
    code: str
    text: str


@dataclass(frozen=True)
class ImportOutcome:
    created: int
    skipped: int


def parse_message_pairs(content: str) -> list[MessagePair]:
    """把粘贴块解析成 (编码, 消息) 列表；格式不对时抛 ValueError，消息带行号。

    编码后面紧接着的一行一定是消息，即使它看起来像编码（兼容单行消息）；
    消息再往后，只有能当编码的行才开始下一条，其余行都算消息的续行。
    """
    pairs: list[MessagePair] = []
    pending: tuple[int, str] | None = None
    lines: list[str] = []

    def flush() -> None:
        nonlocal pending
        if pending is None:
            return
        if not lines:
            raise ValueError(f"第 {pending[0]} 行的编码 {pending[1]} 后面没有消息内容")
        pairs.append(MessagePair(code=pending[1], text="\n".join(lines)))
        pending = None
        lines.clear()

    for number, raw in enumerate(content.splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        if pending is None:
            if line.casefold() in _HEADER_LINES:
                continue
            if not _CODE_RE.match(line):
                raise ValueError(f"第 {number} 行应是素材编码（字母、数字、下划线或短横线），实际是「{line[:40]}」")
            pending = (number, line)
            continue
        if lines and _CODE_RE.match(line):
            flush()
            pending = (number, line)
            continue
        lines.append(line)
    flush()
    if not pairs:
        raise ValueError("没有解析到素材：请按「编码一行、消息一行」的格式粘贴")
    return pairs


async def next_text_seq(session: AsyncSession) -> int:
    """全库下一条文字素材的编号（从 1 开始，跨名称连续递增）。

    事务级 advisory lock 把「读最大值 + 插入」串起来：两个并发导入同时读到同一个
    max 就会发出重复编号，而编号不重复正是这个字段的用途。锁随提交/回滚释放。
    """
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _SEQ_LOCK_KEY})
    highest = await session.scalar(select(func.max(Material.seq)).where(Material.kind == MaterialKind.text))
    return int(highest or 0) + 1


async def import_message_pairs(
    session: AsyncSession,
    pairs: list[MessagePair],
    *,
    user_id: uuid.UUID,
) -> ImportOutcome:
    """按全库连续编号入库；同名称下已存在相同内容时跳过。"""
    grouped: dict[str, list[str]] = {}
    for pair in pairs:
        grouped.setdefault(pair.code, []).append(pair.text)

    created = skipped = 0
    seq = await next_text_seq(session)
    for code, texts in grouped.items():
        existing = list(
            (
                await session.scalars(
                    select(Material).where(
                        Material.kind == MaterialKind.text,
                        Material.name == code,
                    )
                )
            ).all()
        )
        seen = {row.text.strip() for row in existing}
        for text in texts:
            if text in seen:
                skipped += 1
                continue
            session.add(
                Material(
                    name=code,
                    seq=seq,
                    kind=MaterialKind.text,
                    text=text,
                    created_by=user_id,
                )
            )
            seen.add(text)
            seq += 1
            created += 1
    return ImportOutcome(created=created, skipped=skipped)
