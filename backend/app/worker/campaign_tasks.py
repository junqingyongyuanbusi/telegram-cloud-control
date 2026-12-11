"""批量运营任务执行（触达中心）：8 类任务类型的 handler，以 Mixin 形式挂进 `TaskRunner`。

为什么单独成文件：这些 handler 只依赖 `TaskRunner` 上已有的公共件
（`self.worker` / `self.log` / `self._client` / `self._load_dialog` / `self._resolve_entity`
/ `self._apply_status` / `self._failure` / `self._publish_task_event`），
独立出来能让 `task_runner.py` 只保留「分派 + 公共件」，批量运营的改动面收敛在一个文件里。

任务类型与 payload 约定见 docs/API_CONTRACT.md 第 10 / 18 节。
"""

from __future__ import annotations

import asyncio
import pathlib
import uuid
from datetime import datetime, timezone
from math import ceil
from typing import Any, Optional

from telethon import functions, utils
from telethon.errors import (
    ChatAdminRequiredError,
    FloodWaitError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    UserAlreadyParticipantError,
    UserNotMutualContactError,
    UserNotParticipantError,
    ChannelPrivateError,
    InviteRequestSentError,
)
from telethon.tl import types as tl_types
from sqlalchemy import Integer, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.config import settings
from app.core.batches import is_batch_cancelled


def _message_link(entity: Any, sent: Any) -> str:
    """消息直链：公开群用用户名；私有超级群用 t.me/c/…（仅群成员可打开）。

    私聊（User）没有可分享的消息直链，t.me/用户名/消息号 只对公开频道和群有效。
    """
    message_id = int(getattr(sent, "id", 0) or 0)
    if not message_id:
        return ""
    if isinstance(entity, tl_types.User):
        return ""
    username = str(getattr(entity, "username", "") or "").strip()
    if username:
        return f"https://t.me/{username}/{message_id}"
    if isinstance(entity, tl_types.Channel):
        chat_id = str(getattr(entity, "id", "") or "")
        if chat_id:
            return f"https://t.me/c/{chat_id}/{message_id}"
    return ""
from app.models import (
    ACCOUNT_STATUS_LABELS,
    AccountStatus,
    Dialog,
    DialogChannel,
    DialogKind,
    GroupProfile,
    MATERIAL_KIND_LABELS,
    Material,
    MaterialKind,
    MessageDirection,
    MessageStatus,
    Task,
    TaskStatus,
    TgAccount,
)
from app.services.ai import ai_service
from app.services import feishu_bitable
from app.services.material_pick import MaterialNotFound, resolve_material
from app.services.inbound import publish_message, upsert_dialog
from app.services.group_intel import upsert_profile
from app.services.group_precision import detect_group_language
from app.services.task_handoff import LONG_FLOOD_THRESHOLD_SECONDS, UNAVAILABLE_STATUSES
from app.services.throttle import action_cost, allow_action, note_flood, record_action
from app.worker.handlers import MessageData, persist_message
from app.worker.entities import FLOOD_ERRORS, resolve_can_send, resolve_chat_entity, resolve_entity
from app.worker.group_verify import GroupVerifier
from app.worker.humanize import (
    naturalize,
    persona_messages,
    pick_for_index,
    pick_random,
    rng_for,
    sleep_human,
)
from app.worker.telethon_account import (
    TaskFailure,
    describe_exception,
    flood_wait_seconds,
    is_network_error,
    map_exception_to_status,
)


def _status_value(status: Any) -> str:
    """枚举 / 字符串统一成库里的取值（与 task_runner 同口径）。"""
    return status.value if hasattr(status, "value") else str(status)


def _invite_hash_of(raw: str) -> str:
    """邀请链接 → hash：支持 `t.me/+HASH`、`https://t.me/+HASH`、`t.me/joinchat/HASH`、纯 `+HASH`。"""
    value = str(raw).strip()
    if "joinchat/" in value:
        value = value.rsplit("joinchat/", 1)[1]
    elif "+" in value:
        value = value.rsplit("+", 1)[1]
    else:
        return ""
    value = value.split("?")[0].split("/")[0].strip()
    return value


def _username_from_target(raw: str) -> str:
    """从加群目标里取出公开用户名：支持 `@name`、`t.me/name`、`https://t.me/name`。"""
    value = str(raw).strip().rstrip("/")
    for prefix in ("https://", "http://"):
        if value.startswith(prefix):
            value = value[len(prefix):]
    if value.startswith("t.me/"):
        value = value[len("t.me/"):]
    if "joinchat" in value or "+" in value:
        return ""  # 邀请链接走 ImportChatInvite，不当用户名解析
    value = value.split("?")[0].split("/")[-1].strip().lstrip("@")
    return value if value and not value.startswith("+") else ""


def _extract_flood_wait(exc: BaseException) -> Optional[tuple[BaseException, int]]:
    """沿 TaskFailure.__cause__ 链取出原始限流异常与等待秒数。"""
    cause: Optional[BaseException] = exc
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        wait = flood_wait_seconds(cause)
        if wait is not None:
            return cause, wait
        cause = cause.__cause__ if isinstance(cause, TaskFailure) else None
    return None


def _restore_prefix_checkpoint(
    previous: dict[str, Any],
    flag_key: str,
    targets: list[str],
    *,
    target_key: str = "target",
    legacy_count_key: str = "",
) -> list[dict]:
    """恢复逐目标顺序执行的断点，拒绝前缀不匹配或无完整断点的旧任务。"""
    if previous.get(flag_key):
        results = list(previous.get("results") or [])
        if [row.get(target_key) for row in results] != targets[: len(results)]:
            raise TaskFailure("执行断点与目标列表不一致，已停止以免重复发送", retryable=False)
        return results
    if legacy_count_key and previous.get(legacy_count_key):
        raise TaskFailure("旧版记录没有完整断点，已停止以免重复发送", retryable=False)
    return []


class CampaignTasksMixin:
    """批量私信 / 群发 / 素材群发 / 加群 / 退群 / 强拉 / 吵群 / 拟人发言。

    宿主类（TaskRunner）需提供：`worker`（含 `worker_id` / `redis` / `get_connection`）、
    `log`、`_client`、`_load_dialog`、`_resolve_entity`、`_apply_status`、`_failure`、
    `_publish_task_event`。
    """

    # ---------------- 公共件 ----------------

    def _ensure_sendable(self, account: TgAccount) -> None:
        """发送类动作的前置检查：healthy 与 limited（临时限流）都放行。"""
        status_value = _status_value(account.status)
        # limited 也给一次机会：真限流的话会再吃一次 FloodWait 并重新打标，
        # 没限流就正常发出去、顺带自愈回「正常」——不然它会一直卡着没人管
        if status_value not in (AccountStatus.healthy.value, AccountStatus.limited.value):
            label = ACCOUNT_STATUS_LABELS.get(status_value, status_value)
            raise TaskFailure(
                f"账号不是正常状态（当前：{label}），不替它发送",
                retryable=False,
                handoff_reason="account_unavailable",
            )

    async def _note_account_status(
        self, session: Any, account: TgAccount, exc: BaseException
    ) -> None:
        """循环内单条目标失败时的账号级收口。

        批量动作里单条失败不中断整批，但 PeerFlood / 冻结 / 注销这类错误是**账号**的问题：
        不写回状态的话，界面还挂着「正常」，下一个任务又拿同一个号去撞墙——
        用户只会看到「一直在失败，检测又查不出毛病」。
        只有能映射到账号状态的异常才动手，打错目标之类的业务错误不碰账号。
        """
        if isinstance(exc, asyncio.CancelledError):
            return
        if map_exception_to_status(exc) is None:
            return
        await self._apply_status(session, account, exc)

    async def _pause_for_flood(
        self,
        session: Any,
        task: Task,
        account: TgAccount,
        exc: BaseException,
        *,
        action_label: str,
        checkpoint: Optional[dict[str, Any]] = None,
        progress_made: bool = False,
        count_attempt: Optional[bool] = None,
    ) -> TaskFailure:
        """吃到 Telegram FloodWait 时统一收口：标 limited + 记冷却 + 落断点 + 挂起重试。"""
        extracted = _extract_flood_wait(exc)
        assert extracted is not None
        cause, wait = extracted
        await self._apply_status(session, account, cause)
        await note_flood(account, wait)
        delay = max(1, ceil((account.flood_until - datetime.now(timezone.utc)).total_seconds()))
        detail = f"Telegram 限流，已暂停{action_label}；冷却 {delay} 秒后可继续"
        previous = dict(task.result or {})
        logs = list(previous.get("logs") or [])
        logs.append({
            "at": datetime.now(timezone.utc).isoformat(),
            "stage": "flood_wait",
            "detail": detail,
        })
        task.result = {
            **previous,
            **(checkpoint or {}),
            "stage": "flood_wait",
            "detail": detail,
            "flood_until": account.flood_until.isoformat(),
            "logs": logs[-50:],
        }
        return TaskFailure(
            detail,
            retryable=True,
            requeue_after=delay,
            count_attempt=not progress_made if count_attempt is None else count_attempt,
            handoff_reason="long_flood" if delay > LONG_FLOOD_THRESHOLD_SECONDS else None,
        )

    async def _halt_if_blocked(self, session: Any, task: Task, account: TgAccount) -> None:
        """逐目标循环的下一轮先看号还能不能用：冻结/失效/掉登录就停手，限流就等冷却。

        单目标失败里遇到 PeerFlood / 冻结会就地写回账号状态；继续把剩余目标打完
        只会白撞一连串必败请求，还会把「号被冻结」淹没在几十条目标错误里。
        """
        status_value = _status_value(account.status)
        if status_value == AccountStatus.frozen.value:
            raise TaskFailure(
                "该号已被 Telegram 冻结，剩余目标未执行（换号后重试）",
                retryable=False,
                handoff_reason="account_unavailable",
            )
        if status_value in (
            AccountStatus.dead.value,
            AccountStatus.invalid.value,
            AccountStatus.needs_code.value,
            AccountStatus.disabled.value,
        ):
            label = ACCOUNT_STATUS_LABELS.get(status_value, status_value)
            raise TaskFailure(
                f"该号已不可用（当前：{label}），剩余目标未执行",
                retryable=False,
                handoff_reason="account_unavailable",
            )
        if status_value != AccountStatus.limited.value:
            return
        now = datetime.now(timezone.utc)
        until = account.flood_until
        if until is not None and until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        if until is not None and until <= now:
            # 冷却已经过去，恢复协程还没扫到：就地恢复，别把剩下的目标按「仍在限流」再推一轮。
            account.status = AccountStatus.healthy
            account.status_reason = ""
            return
        delay = max(5, ceil((until - now).total_seconds())) if until is not None else 60
        await self._report_progress(
            session, task, stage="throttled",
            detail=f"账号被限流，{delay} 秒后继续剩余目标",
            flood_until=account.flood_until.isoformat() if account.flood_until else "",
        )
        raise TaskFailure(
            f"账号被限流，{delay} 秒后继续剩余目标",
            retryable=True,
            requeue_after=delay,
            handoff_reason="long_flood" if delay > LONG_FLOOD_THRESHOLD_SECONDS else None,
        )

    async def _throttle_gate(
        self,
        account: TgAccount,
        task: Task,
        *,
        cost: Optional[int] = None,
        task_type: Optional[str] = None,
        ignore_active_hours: bool = False,
    ) -> None:
        """发出前的节流闸门：熔断 / 活跃时段 / 最小间隔 / 每日配额四道检查。

        不通过时按「可重试失败 + 顺延」处理，绝不硬发出去换个 PeerFlood 回来。
        `ignore_active_hours` 只跳过活跃时段（用户要求立刻发），其余三道照常；
        任务 payload 里带 `ignore_active_hours=true` 时同样生效，各任务类型不用各自接线。
        """
        kind = task_type or task.type.value
        decision = await allow_action(
            self.worker.redis,
            account,
            task_type=kind,
            cost=cost,
            ignore_active_hours=ignore_active_hours
            or bool((task.payload or {}).get("ignore_active_hours")),
        )
        if not decision.ok:
            self.log.warning(
                "节流拦下动作",
                extra={
                    "worker_id": self.worker.worker_id,
                    "account_id": str(account.id),
                    "task_id": str(task.id),
                    "task_type": kind,
                    "reason": decision.reason,
                    "retry_after": decision.retry_after,
                },
            )
            retry_after = max(5, int(decision.retry_after))
            handoff_reason = None
            if "配额" in decision.reason or "额度" in decision.reason:
                handoff_reason = "daily_quota"
            elif ("熔断" in decision.reason or "冷却" in decision.reason) and retry_after > LONG_FLOOD_THRESHOLD_SECONDS:
                handoff_reason = "long_flood"
            raise TaskFailure(
                f"节流拦下：{decision.reason}",
                retryable=True,
                requeue_after=retry_after,
                handoff_reason=handoff_reason,
            )

    async def _throttle_record(
        self, account: TgAccount, task: Task, *, cost: Optional[int] = None, task_type: Optional[str] = None
    ) -> None:
        """记一次动作额度；发送类动作按条计数，加群/强拉按动作权重计数。"""
        kind = task_type or task.type.value
        weight = cost if cost is not None else action_cost(kind)
        if weight <= 0:
            return
        await record_action(self.worker.redis, account, cost=weight, task_type=kind)

    def _campaign_rng(self, task: Task, payload: dict, salt: int = 0) -> Any:
        index = int(payload.get("account_index") or 0)
        return rng_for(task.id, index, salt)

    def _campaign_text(self, payload: dict, rng: Any) -> str:
        """按账号序号从文本池取一句，可选做口语化。"""
        texts = [str(item).strip() for item in (payload.get("texts") or []) if str(item).strip()]
        if texts:
            text = pick_for_index(texts, int(payload.get("account_index") or 0))
        else:
            text = str(payload.get("text") or "").strip()
        if not text:
            raise TaskFailure("任务没有可发送的文本", retryable=False)
        return naturalize(text, rng) if payload.get("naturalize") else text

    def _campaign_text_optional(self, payload: dict, rng: Any) -> str:
        """同 `_campaign_text`，但允许为空：加群群发可以只发素材（文本作为可选配文）。"""
        texts = [str(item).strip() for item in (payload.get("texts") or []) if str(item).strip()]
        if texts:
            text = pick_for_index(texts, int(payload.get("account_index") or 0))
        else:
            text = str(payload.get("text") or "").strip()
        return naturalize(text, rng) if text and payload.get("naturalize") else text

    async def _resolve_group_entity(self, session: Any, task: Task, payload: dict, client: Any) -> Any:
        """目标群 → Telethon 实体：优先 dialog_id，其次 @username / 数字 chat_id。"""
        if payload.get("dialog_id"):
            dialog = await self._load_dialog(session, task, payload)
            return await self._resolve_entity(client, dialog)
        raw = str(payload.get("group") or payload.get("target_group") or payload.get("target") or "").strip()
        if not raw:
            raise TaskFailure("任务缺少目标群", retryable=False)
        try:
            # 群 id 可能是频道的原始 id（正数），解析交给 resolve_entity 统一处理
            return await resolve_entity(client, raw)
        except ValueError as exc:
            raise TaskFailure(f"找不到目标群：{raw}", retryable=False) from exc
        except Exception as exc:  # noqa: BLE001
            wait = flood_wait_seconds(exc)
            if wait is not None:
                raise TaskFailure(
                    f"目标群解析被限流（{raw}），{wait} 秒后重试",
                    retryable=True,
                    requeue_after=max(1, wait) + 1,
                ) from exc
            network = is_network_error(exc)
            raise TaskFailure(
                f"目标群打不开（{raw}）：{describe_exception(exc)}", retryable=network
            ) from exc

    async def _why_unresolvable(self, client: Any, value: str) -> str:
        """解析失败后追问一句原因：目标不存在，还是这个号被限制/冻结。

        `get_entity()` 对两种情况都抛同一个 `ValueError`，光看它分不清——
        之前就是因此把「号被冻结」误报成「找不到成员」，把排查方向带偏了。
        """
        name = value.lstrip("@").strip()
        try:
            await client(functions.contacts.ResolveUsernameRequest(username=name))
            return "ok"
        except BaseException as exc:  # noqa: BLE001 - opentele 之外的异常都在这里收口
            if flood_wait_seconds(exc) is not None:
                raise
            name_of_exc = type(exc).__name__
            if "Frozen" in name_of_exc or "Restricted" in name_of_exc:
                return "frozen"
            if name_of_exc in ("UsernameNotOccupiedError", "UsernameInvalidError", "UsernameOccupiedError"):
                return "not_found"
            if "UsernameNotOccupied" in str(exc) or "USERNAME_NOT_OCCUPIED" in str(exc):
                return "not_found"
            return "unknown"

    async def _resolve_member_entity(
        self, client: Any, raw: str, *, session: Any = None, account: Any = None
    ) -> Any:
        """成员目标（@username / 手机号 / 数字 user_id）→ 实体。

        失败时把原因说清楚：目标不存在 / 这个号被冻结或受限 / 其它。
        判定为冻结时会顺手把账号状态标成冻结，后续任务不再拿它去撞墙。
        """
        value = str(raw).strip()
        try:
            return await client.get_entity(value)
        except ValueError as exc:
            try:
                reason = await self._why_unresolvable(client, value)
            except FLOOD_ERRORS as flood:
                raise TaskFailure(
                    f"解析成员被限流（{value}），稍后重试", retryable=True,
                    requeue_after=max(1, flood_wait_seconds(flood) or 0) + 1,
                ) from flood
            if reason == "ok":
                # ResolveUsername 能查到，说明只是这个号解析缓存/权限的偶发问题
                raise TaskFailure(f"暂时解析不到成员 {value}，稍后重试", retryable=True) from exc
            if reason == "frozen":
                if session is not None and account is not None:
                    await self._apply_status(session, account, exc)
                raise TaskFailure(
                    f"该号被 Telegram 冻结，无法解析/联系目标 {value}"
                    "（冻结期间不能联系他人，需要找 @SpamBot 申诉解冻）",
                    retryable=False,
                ) from exc
            if reason == "not_found":
                raise TaskFailure(
                    f"目标不存在或搜不到：{value}（用户名拼错、已注销，或对方隐私设置不允许被搜索）",
                    retryable=False,
                ) from exc
            raise TaskFailure(f"找不到成员：{value}", retryable=False) from exc
        except Exception as exc:  # noqa: BLE001
            wait = flood_wait_seconds(exc)
            if wait is not None:
                raise TaskFailure(
                    f"解析成员被限流（{value}），稍后重试", retryable=True,
                    requeue_after=max(1, wait) + 1,
                ) from exc
            raise TaskFailure(
                f"成员打不开（{value}）：{describe_exception(exc)}", retryable=is_network_error(exc)
            ) from exc

    async def _resolve_send_target(
        self, session: Any, task: Task, account: Optional[TgAccount], client: Any, raw: str
    ) -> Any:
        """素材群发的单个目标：数字 id 按群/频道纠正（群常常没有用户名），其余按用户名/手机号/用户 id。

        目标列表把群和私信人混在一起后，分流放在这里，调用方不再按字段挑解析器。
        """
        value = str(raw).strip()
        # 群/频道的 chat_id 都是负数（-100…）；正数当用户 id，保持合并前 targets 的老语义
        if value.startswith("-") and value[1:].isdigit():
            return await self._resolve_group_entity(session, task, {"target_group": value}, client)
        return await self._resolve_member_entity(client, value, session=session, account=account)

    async def _verify_after_join(self, client: Any, chat: Any, *, auto_verify: bool, timeout: float) -> None:
        """补加群后过入群验证：验证没过就不发，避免发出去也是白发。验证器自身故障不拖垮发送。"""
        if not auto_verify or chat is None:
            return
        try:
            outcome = await GroupVerifier(client).handle(chat, timeout=timeout)
        except (*FLOOD_ERRORS, asyncio.CancelledError):
            raise
        except Exception:  # noqa: BLE001 - 验证器故障按「未触发验证」处理
            return
        if outcome.get("attempted") and not outcome.get("passed"):
            raise TaskFailure("入群验证未通过，已跳过发送", retryable=False)

    async def _material_target_entity(
        self,
        session: Any,
        task: Task,
        account: TgAccount,
        client: Any,
        raw: str,
        *,
        ensure_membership: bool,
        auto_verify: bool,
        verify_timeout: float,
    ) -> tuple[Any, bool]:
        """素材群发的单个目标 → (会话实体, 这次是否新加了群)。

        没开补群时按原样解析；开了以后，邀请链接先加群（已在群里自动跳过），
        @公开群解析成频道后再补一次加群。数字群 ID 和私信目标没有加入途径，仍按原样发送。
        """
        if ensure_membership and _invite_hash_of(raw):
            chat, _via, already = await self._join_target_for_pipeline(client, raw)
            if chat is None:
                chat = await resolve_chat_entity(client, raw, session=session)
            if not already:
                await self._throttle_record(account, task)
                await self._remember_joined_chat(session, account, client, chat, raw)
            # 已在群里也要过验证：上次可能刚加完群、没走完验证就被限流挂起，
            # 恢复后 Telegram 只会回「已在群里」，不能据此认定验证已经做过。
            await self._verify_after_join(client, chat, auto_verify=auto_verify, timeout=verify_timeout)
            return chat, not already

        entity = await self._resolve_send_target(session, task, account, client, raw)
        public_name = raw.strip().startswith("@") or "t.me/" in raw
        if ensure_membership and public_name and isinstance(entity, tl_types.Channel):
            chat, _via, already = await self._join_target_for_pipeline(client, raw)
            if chat is None:
                chat = entity
            if not already:
                await self._throttle_record(account, task)
                await self._remember_joined_chat(session, account, client, chat, raw)
            await self._verify_after_join(client, chat, auto_verify=auto_verify, timeout=verify_timeout)
            return chat, not already
        return entity, False

    async def _record_campaign_sent(
        self, session: Any, task: Task, account: TgAccount, entity: Any, text: str, sent: Any
    ) -> None:
        """批量运营的发出消息回填 messages 表（与单条发送同口径，页面能立刻看到）。"""
        is_group = isinstance(entity, (tl_types.Chat, tl_types.Channel))
        data = MessageData(
            tg_chat_id=int(getattr(entity, "id", 0)),
            kind=DialogKind.group if is_group else DialogKind.private,
            title=str(getattr(entity, "title", None) or ""),
            username=getattr(entity, "username", None),
            peer_display=str(getattr(entity, "title", None) or ""),
            body=text,
            tg_message_id=getattr(sent, "id", None),
            direction=MessageDirection.outgoing,
            status=MessageStatus.sent,
            sender_name=account.display_name or "",
            raw={"source": "campaign", "link": _message_link(entity, sent)},
        )
        if not data.tg_chat_id:
            return
        try:
            dialog, row, _ = await persist_message(session, account_id=account.id, data=data)
            await publish_message(self.worker.redis, dialog, row)
        except Exception:  # noqa: BLE001 - 回填失败不影响任务本身
            self.log.warning(
                "批量运营消息回填失败",
                extra={"worker_id": self.worker.worker_id, "account_id": str(account.id), "task_id": str(task.id)},
            )

    async def _campaign_send_one(
        self,
        session: Any,
        task: Task,
        account: TgAccount,
        client: Any,
        entity: Any,
        text: str,
        *,
        reply_to: Any = None,
        material: Any = None,
    ) -> Any:
        """发一条并回填；FloodWait 交给调用方决定重试策略。

        `material` 非空时发的是素材（图片/视频/文档），文本作为配文（caption）一起发——
        这样「批量私信 / 群发」也能带图带文件，不必非走单独的素材群发入口。

        内容形态（都在 payload 里开关，互斥按优先级：转发 > 名片 > 素材 > 纯文本）：
        - `parse_mode`：`md`/`html` 让文字支持**加粗/斜体/引用/代码块**（对手叫「广告文字格式」）；
        - `forward_from_chat_id` + `forward_from_message_id`：转发某条消息，
          配 `drop_author` 可**隐藏原来源**；
        - `contact_phone` 等：发**名片**（vCard）。
        """
        payload = dict(task.payload or {})
        # 内容形态：富文本解析模式（Telegram 原生 Markdown/HTML）
        parse_mode = str(payload.get("parse_mode") or "").strip() or None
        if parse_mode not in ("md", "markdown", "html"):
            parse_mode = None

        # 转发模式：把某个群/频道里的某条消息原样转过来，可选隐藏原来源
        forward_chat = payload.get("forward_from_chat_id")
        forward_message = payload.get("forward_from_message_id")
        try:
            if forward_chat is not None and forward_message is not None:
                sent = await client.forward_messages(
                    entity,
                    messages=int(forward_message),
                    from_peer=int(forward_chat),
                    # 彩虹那类工具叫「隐藏转发频道」：转发后不显示原频道署名
                    drop_author=bool(payload.get("drop_author", False)),
                )
                text = text or f"[转发 {forward_chat}#{forward_message}]"
            elif payload.get("contact_phone"):
                # 名片：把联系人信息作为 vCard 发出去（加好友/引荐场景）
                contact = functions.messages.InputMediaContact(
                    phone_number=str(payload["contact_phone"]),
                    first_name=str(payload.get("contact_first_name") or ""),
                    last_name=str(payload.get("contact_last_name") or ""),
                    vcard="",
                )
                sent = await client(
                    functions.messages.SendMediaRequest(
                        peer=entity, media=contact, message=text or "", random_id=utils.get_random_long()
                    )
                )
            elif material is not None and getattr(material, "kind", None) != MaterialKind.text:
                path = self._material_path(material)
                kwargs: dict[str, Any] = {"caption": text or None}
                if material.kind == MaterialKind.document:
                    kwargs["force_document"] = True
                if material.kind == MaterialKind.photo and parse_mode:
                    kwargs["parse_mode"] = parse_mode
                sent = await client.send_file(entity, path, reply_to=reply_to, **kwargs)
                text = text or f"[{MATERIAL_KIND_LABELS.get(material.kind.value, material.kind.value)}]"
            else:
                sent = await client.send_message(entity, text, reply_to=reply_to, parse_mode=parse_mode)
        except Exception as exc:  # noqa: BLE001 - 先记群档案再原样抛出，由调用方决定重试
            await self._remember_post_status(session, account, entity, ok=False, exc=exc)
            raise
        await self._remember_post_status(session, account, entity, ok=True)
        await self._record_campaign_sent(session, task, account, entity, text, sent)
        # 每发出一条就记一个额度：吵群/拟人这类高频动作会很快撞到当日上限
        await self._throttle_record(account, task, cost=1)
        self.log.info(
            "批量运营消息已发出",
            extra={
                "worker_id": self.worker.worker_id,
                "account_id": str(account.id),
                "task_id": str(task.id),
                "tg_chat_id": getattr(entity, "id", None),
                "tg_message_id": getattr(sent, "id", None),
            },
        )
        return sent

    @staticmethod
    def _interval_of(payload: dict, key: str, default: float) -> float:
        try:
            return max(0.0, float(payload.get(key, default)))
        except (TypeError, ValueError):
            return default

    # ---------------- 批量私信 ----------------

    async def _payload_material(self, session: Any, payload: dict) -> Any:
        """payload 里可选带 `material_id`：批量私信 / 群发想配图配文件时用它。"""
        material_id = payload.get("material_id")
        if not material_id:
            return None
        material = await session.get(Material, uuid.UUID(str(material_id)))
        if material is None:
            raise TaskFailure("素材不存在（可能已被删除），请重新选择", retryable=False)
        return material

    async def _gate_send_window(self, task: Task, payload: dict) -> None:
        """发送时间窗：不在窗内就顺延到窗口开始，而不是硬发。

        运营要的是「只在白天发」这种节奏，靠人工盯时间点不现实——任务照常入队，到点自动开始。
        """
        from datetime import datetime

        window = str(payload.get("send_window") or "").strip()
        if not window:
            return
        try:
            start_text, end_text = window.split("-", 1)
            start_h, start_m = (int(x) for x in start_text.split(":"))
            end_h, end_m = (int(x) for x in end_text.split(":"))
        except (ValueError, TypeError):
            return  # 参数坏了就别卡任务，按「不限」处理
        now = datetime.now()  # 用本机时区：运营说的「白天」是他自己的白天
        minutes = now.hour * 60 + now.minute
        start_minutes = start_h * 60 + start_m
        end_minutes = end_h * 60 + end_m
        in_window = (
            start_minutes <= minutes < end_minutes
            if start_minutes <= end_minutes
            else (minutes >= start_minutes or minutes < end_minutes)  # 跨零点，如 22:00-06:00
        )
        if in_window:
            return
        wait = (start_minutes - minutes) % (24 * 60) or 24 * 60
        raise TaskFailure(
            f"不在发送时间窗（{window}）内，已顺延到窗口开始再发",
            retryable=True,
            requeue_after=wait * 60,
        )

    async def _gate_daily_quota(
        self, session: Any, task: Task, account: TgAccount, payload: dict
    ) -> None:
        """每日配额：该号今天发够了就顺延到明天，避免「配 50 条、一发几百条」。"""
        from datetime import datetime, timedelta

        from sqlalchemy import func, select

        from app.models import Message

        quota = int(payload.get("daily_quota") or 0)
        if quota <= 0:
            return
        today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        sent_today = int(
            await session.scalar(
                select(func.count())
                .select_from(Message)
                .where(
                    Message.account_id == account.id,
                    Message.direction == MessageDirection.outgoing,
                    Message.created_at >= today_start,
                )
            )
            or 0
        )
        if sent_today < quota:
            return
        tomorrow = today_start + timedelta(days=1)
        wait = max(60, int((tomorrow - datetime.now()).total_seconds()))
        raise TaskFailure(
            f"该号今日已达发送配额（{sent_today}/{quota} 条），顺延到明天继续",
            retryable=True,
            requeue_after=wait,
            handoff_reason="daily_quota",
        )

    async def _bulk_pm(self, session: Any, task: Task, account: Optional[TgAccount]) -> dict:
        """批量私信：向 payload.targets 逐个发消息，目标之间随机间隔。"""
        assert account is not None
        self._ensure_sendable(account)
        await self._throttle_gate(account, task)
        payload = dict(task.payload or {})
        targets = [str(item).strip() for item in (payload.get("targets") or []) if str(item).strip()]
        if not targets:
            raise TaskFailure("批量私信任务缺少目标", retryable=False)
        # 定时：不在发送时间窗内就顺延到窗口开始（不占号、不算失败）
        await self._gate_send_window(task, payload)
        # 定量：该号今天发够了就先歇着，顺延到明天
        await self._gate_daily_quota(session, task, account, payload)
        client = self._client(account.id)
        rng = self._campaign_rng(task, payload)
        text = self._campaign_text(payload, rng)
        material = await self._payload_material(session, payload)
        min_interval = self._interval_of(payload, "min_interval", 3.0)
        max_interval = self._interval_of(payload, "max_interval", 8.0)

        results = _restore_prefix_checkpoint(
            dict(task.result or {}), "bulk_pm_checkpoint", targets, legacy_count_key="sent"
        )
        start_index = len(results)
        sent = sum(1 for row in results if row.get("sent"))
        failures = [row for row in results if not row.get("sent")]
        failed = len(failures)
        for index in range(start_index, len(targets)):
            await self._halt_if_blocked(session, task, account)
            raw = targets[index]
            try:
                entity = await self._resolve_member_entity(client, raw, session=session, account=account)
                await self._campaign_send_one(
                    session, task, account, client, entity, text, material=material
                )
                sent += 1
                results.append({"target": raw, "sent": True})
            except Exception as exc:  # noqa: BLE001 - 限流整任务暂停，其它单目标失败继续
                if _extract_flood_wait(exc) is not None:
                    raise await self._pause_for_flood(
                        session,
                        task,
                        account,
                        exc,
                        action_label="批量私信",
                        checkpoint={
                            "bulk_pm_checkpoint": True,
                            "sent": sent,
                            "failed": failed,
                            "total": len(targets),
                            "results": list(results),
                        },
                        progress_made=index > start_index,
                    ) from exc
                # 号本身出问题（PeerFlood / 冻结 / 掉登录）先写回状态；若号已不可用，
                # 不把当前这条因号故障中断的目标算进已完成断点，立刻收口并交给自动接力重发它。
                if not isinstance(exc, TaskFailure):
                    await self._note_account_status(session, account, exc)
                if _status_value(account.status) in UNAVAILABLE_STATUSES:
                    await self._report_progress(
                        session, task, stage="sending",
                        detail=f"账号异常中断（已发 {sent}/{len(targets)}）",
                        sent=sent, failed=failed, total=len(targets), flood_until="",
                        bulk_pm_checkpoint=True, results=list(results),
                    )
                    await self._halt_if_blocked(session, task, account)
                failed += 1
                error = exc.error if isinstance(exc, TaskFailure) else describe_exception(exc)
                row = {"target": raw, "sent": False, "error": error}
                failures.append(row)
                results.append(row)
            await self._report_progress(
                session, task, stage="sending",
                detail=f"已发 {sent}/{len(targets)}：{raw}",
                sent=sent, failed=failed, total=len(targets), flood_until="",
                bulk_pm_checkpoint=True, results=list(results),
            )
            if index < len(targets) - 1:
                await sleep_human(min_interval, max_interval, rng)

        if sent == 0 and failed:
            raise TaskFailure(f"批量私信全部失败（{failed} 个目标），首错：{failures[0]['error']}", retryable=False)
        return {"sent": sent, "failed": failed, "targets": len(targets), "failures": failures[:20]}

    # ---------------- 群发 ----------------

    async def _group_broadcast(self, session: Any, task: Task, account: Optional[TgAccount]) -> dict:
        """群发：向指定群发一条（文本池按号分配）。"""
        assert account is not None
        self._ensure_sendable(account)
        await self._throttle_gate(account, task)
        payload = dict(task.payload or {})
        # 群发同样支持「定时 + 定量」：与私信共用同一套门禁，
        # 不在时间窗内 / 当日配额用完 → 顺延，而不是硬发。
        await self._gate_send_window(task, payload)
        await self._gate_daily_quota(session, task, account, payload)
        client = self._client(account.id)
        rng = self._campaign_rng(task, payload)
        text = self._campaign_text(payload, rng)
        material = await self._payload_material(session, payload)
        entity: Any = None
        try:
            entity = await self._resolve_group_entity(session, task, payload, client)
            await self._campaign_send_one(session, task, account, client, entity, text, material=material)
        except Exception as exc:  # noqa: BLE001
            if _extract_flood_wait(exc) is not None:
                raise await self._pause_for_flood(
                    session, task, account, exc, action_label="群发"
                ) from exc
            await self._remember_target_status(
                session,
                account,
                payload.get("group") or payload.get("target_group") or payload.get("target"),
                entity,
                exc,
            )
            if isinstance(exc, TaskFailure):
                raise
            await self._apply_status(session, account, exc)
            raise self._failure(exc, "群发失败") from exc
        target_country = await self._group_country(session, account, entity)
        target_language = await self._group_language(session, account, entity)
        summary: dict = {"tg_chat_id": getattr(entity, "id", None)}
        if target_country:
            summary["country"] = target_country
        if target_language:
            summary["language"] = target_language
        return summary

    # ---------------- 素材群发 ----------------

    async def _group_country(self, session: Any, account: TgAccount, entity: Any) -> str:
        """目标群档案里的国家码；优先本账号采的档案，没有就取同群任意一份。

        回传是尽力而为：实体或查询异常都不影响发送，查不到就当空。
        """
        try:
            # 档案里的 tg_chat_id 存的是未标记的正数 id（int(chat.id)），
            # get_peer_id 默认返回 -100… 标记 id，拿去查永远对不上。
            chat_id = utils.get_peer_id(entity, add_mark=False)
        except TypeError:
            chat_id = getattr(entity, "id", None)
        if chat_id is None:
            return ""
        try:
            own = await session.scalar(
                select(GroupProfile.country)
                .where(GroupProfile.tg_chat_id == chat_id, GroupProfile.account_id == account.id)
                .limit(1)
            )
            if own:
                return str(own)
            other = await session.scalar(
                select(GroupProfile.country).where(GroupProfile.tg_chat_id == chat_id).limit(1)
            )
            return str(other or "")
        except Exception:  # noqa: BLE001 - 回传是尽力而为，查不到就不写国家
            self.log.debug("查询群档案国家失败", exc_info=True)
            return ""

    async def _group_language(self, session: Any, account: TgAccount, entity: Any) -> str:
        """目标群档案里的语言码（en / vi / th …）；优先本账号采的档案，没有就取同群任意一份。"""
        try:
            chat_id = utils.get_peer_id(entity, add_mark=False)
        except TypeError:
            chat_id = getattr(entity, "id", None)
        if chat_id is None:
            return ""
        try:
            own = await session.scalar(
                select(GroupProfile.language)
                .where(GroupProfile.tg_chat_id == chat_id, GroupProfile.account_id == account.id)
                .limit(1)
            )
            language = str(own or "")
            if language and language != "unknown":
                return language
            other = await session.scalar(
                select(GroupProfile.language)
                .where(
                    GroupProfile.tg_chat_id == chat_id,
                    GroupProfile.language.is_not(None),
                    GroupProfile.language != "unknown",
                )
                .limit(1)
            )
            return str(other or "")
        except Exception:  # noqa: BLE001 - 回传是尽力而为，查不到就不写语言
            self.log.debug("查询群档案语言失败", exc_info=True)
            return ""

    async def _ensure_group_language(
        self, session: Any, account: TgAccount, client: Any, entity: Any
    ) -> str:
        """素材群发前给目标群补齐档案语言，回传给飞书的语言码就来自这里。

        只读一次 GetFullChannel 拿真实简介，不读消息、不进群：简介通常是英文的，
        语言判断会退到群名，比单看群名准得多。失败一律当「没有语言」，不影响发送。
        """
        try:
            if isinstance(entity, tl_types.Channel) and getattr(entity, "megagroup", False):
                about = str(getattr(entity, "about", "") or "")
                if not about:
                    try:
                        full = await client(functions.channels.GetFullChannelRequest(channel=entity))
                        about = str(getattr(getattr(full, "full_chat", None), "about", "") or "")
                    except FLOOD_ERRORS:
                        raise
                    except Exception:  # noqa: BLE001 - 拿不到简介就只用群名判断
                        about = ""
                language = detect_group_language(
                    str(getattr(entity, "title", "") or ""), about
                )
                if language and language != "unknown":
                    await upsert_profile(
                        session,
                        account_id=account.id,
                        tg_chat_id=utils.get_peer_id(entity, add_mark=False),
                        title=str(getattr(entity, "title", "") or ""),
                        username=getattr(entity, "username", None),
                        kind="megagroup",
                        about=about,
                        language=language,
                        source="material_send",
                        touch_collected_at=False,
                    )
                return "" if language == "unknown" else language
            if isinstance(entity, tl_types.Chat):
                # 普通群没有简介；名字里能判出语言就补上，判不出就留空
                language = detect_group_language(str(getattr(entity, "title", "") or ""), "")
                if language and language != "unknown":
                    await upsert_profile(
                        session,
                        account_id=account.id,
                        tg_chat_id=int(getattr(entity, "id", 0)),
                        title=str(getattr(entity, "title", "") or ""),
                        kind="chat",
                        language=language,
                        source="material_send",
                        touch_collected_at=False,
                    )
                return "" if language == "unknown" else language
        except Exception:  # noqa: BLE001 - 回传是尽力而为，判语言失败不影响发送
            self.log.debug("素材群发补群语言失败", exc_info=True)
        return ""

    async def _material_send(self, session: Any, task: Task, account: Optional[TgAccount]) -> dict:
        """素材群发：按素材库内容发给指定群或逐个私信目标。

        payload 带 `material_id` 时整批固定发这一条；带 `material_name` 时每个目标
        现从同名素材组里随机挑一条，同一批任务里不同账号、不同群互不相同。
        """
        assert account is not None
        self._ensure_sendable(account)
        await self._throttle_gate(account, task)
        payload = dict(task.payload or {})
        await self._gate_send_window(task, payload)
        material_id = payload.get("material_id")
        material_name = str(payload.get("material_name") or "").strip()
        if not material_id and not material_name:
            raise TaskFailure("素材群发任务缺少 material_id / material_name", retryable=False)
        material: Optional[Material] = None
        if material_id:
            material = await session.get(Material, uuid.UUID(str(material_id)))
            if material is None:
                raise TaskFailure("素材不存在（可能已被删除）", retryable=False)
        client = self._client(account.id)
        rng = self._campaign_rng(task, payload)

        if payload.get("target_group"):
            raw_targets = [str(payload["target_group"]).strip()]
        else:
            raw_targets = [str(item).strip() for item in (payload.get("targets") or []) if str(item).strip()]
        if not raw_targets:
            raise TaskFailure("素材群发任务缺少目标", retryable=False)
        ensure_membership = bool(payload.get("ensure_membership", True))
        auto_verify = bool(payload.get("auto_verify", True))
        verify_timeout = float(payload.get("verify_timeout") or 150)
        join_min = self._interval_of(payload, "join_min_interval", 20.0)
        join_max = self._interval_of(payload, "join_max_interval", 60.0)

        min_interval = self._interval_of(payload, "min_interval", 3.0)
        max_interval = self._interval_of(payload, "max_interval", 8.0)
        results = _restore_prefix_checkpoint(
            dict(task.result or {}), "material_send_checkpoint", raw_targets, legacy_count_key="sent"
        )
        start_index = len(results)
        sent = sum(1 for row in results if row["sent"])
        pending_approval = sum(1 for row in results if row.get("pending_approval"))
        failures = [row for row in results if not row["sent"] and not row.get("pending_approval")]
        failed = len(failures)
        for index in range(start_index, len(raw_targets)):
            await self._halt_if_blocked(session, task, account)
            raw = raw_targets[index]
            joined_now = False
            entity: Any = None
            target_language = ""
            target_country = ""
            try:
                entity, joined_now = await self._material_target_entity(
                    session,
                    task,
                    account,
                    client,
                    raw,
                    ensure_membership=ensure_membership,
                    auto_verify=auto_verify,
                    verify_timeout=verify_timeout,
                )
                # 先查档案（零 RPC），查不到才拉一次简介补判，免得每个目标都多打一次请求
                target_language = await self._group_language(session, account, entity)
                if not target_language:
                    target_language = await self._ensure_group_language(session, account, client, entity)
                target_country = await self._group_country(session, account, entity)
                picked = material
                if material_name:
                    try:
                        # 每个目标单独挑：组里每条都有可能，账号之间、群之间不固定同一条。
                        picked = await resolve_material(session, material_name=material_name)
                    except MaterialNotFound as exc:
                        raise TaskFailure(str(exc), retryable=False) from exc
                assert picked is not None
                caption = (
                    naturalize(picked.text, rng)
                    if (picked.text and payload.get("naturalize"))
                    else (picked.text or "")
                )
                if picked.kind == MaterialKind.text:
                    body = str(picked.text or "").strip()
                    if not body:
                        raise TaskFailure("文字素材内容为空", retryable=False)
                    sent_msg = await self._campaign_send_one(session, task, account, client, entity, body)
                else:
                    # 走统一的发送口：文件/图片也要记节流额度与动作时间，
                    # 之前直接 send_file 让媒体发送完全绕过了每日配额和最小间隔。
                    sent_msg = await self._campaign_send_one(
                        session, task, account, client, entity, caption, material=picked
                    )
            except Exception as exc:  # noqa: BLE001
                if _extract_flood_wait(exc) is not None:
                    # 与回队列状态一起落库；当前目标没有终态，不推进断点。
                    raise await self._pause_for_flood(
                        session,
                        task,
                        account,
                        exc,
                        action_label="素材发送",
                        checkpoint={
                            "material_send_checkpoint": True,
                            "sent": sent,
                            "failed": failed,
                            "total": len(raw_targets),
                            "results": list(results),
                        },
                        progress_made=index > start_index,
                    ) from exc
                if isinstance(exc, InviteRequestSentError):
                    # 需要管理员审批的群：申请已提交，这次发不出去，但不算失败
                    pending_approval += 1
                    results.append(
                        {
                            "target": raw,
                            "sent": False,
                            "pending_approval": True,
                            "error": "已提交入群申请，等待管理员通过",
                        }
                    )
                    await self._remember_target_status(
                        session, account, raw, getattr(exc, "chat", None) or entity, exc
                    )
                else:
                    await self._note_account_status(session, account, exc)
                    if _status_value(account.status) in UNAVAILABLE_STATUSES:
                        # 账号冻结/失效导致当前目标未发出：不推进断点，立刻中断让替补号从这条开始接力
                        await self._report_progress(
                            session, task, stage="sending", detail=f"账号异常中断（已发 {sent}/{len(raw_targets)}）",
                            sent=sent, failed=failed, total=len(raw_targets), flood_until="",
                            material_send_checkpoint=True, results=list(results),
                        )
                        await self._halt_if_blocked(session, task, account)
                    failed += 1
                    error = exc.error if isinstance(exc, TaskFailure) else describe_exception(exc)
                    result: dict = {"target": raw, "sent": False, "error": error}
                    if target_country:
                        result["country"] = target_country
                    if target_language:
                        result["language"] = target_language
                    failures.append(result)
                    results.append(result)
                    await self._remember_target_status(session, account, raw, entity, exc)
            else:
                sent += 1
                link = _message_link(entity, sent_msg)
                pushed = (
                    await feishu_bitable.push_material_sent(
                        link=link,
                        sent_at=getattr(sent_msg, "date", None),
                        trace=str(picked.name or "").strip() or f"#{str(picked.id)[:8]}",
                        language=target_language,
                    )
                    if link
                    else False
                )
                row_out: dict = {"target": raw, "sent": True, "link": link, "feishu": pushed}
                if target_country:
                    row_out["country"] = target_country
                if target_language:
                    row_out["language"] = target_language
                results.append(row_out)
            await self._report_progress(
                session, task, stage="sending", detail=f"已发 {sent}/{len(raw_targets)}",
                sent=sent, failed=failed, total=len(raw_targets), flood_until="",
                material_send_checkpoint=True, results=list(results),
            )
            if index < len(raw_targets) - 1:
                # 刚补过群的任务按加群间隔放慢，别在一分钟内连进好几个群
                if joined_now:
                    await sleep_human(join_min, join_max, rng)
                else:
                    await sleep_human(min_interval, max_interval, rng)

        if sent == 0 and failed:
            raise TaskFailure(f"素材群发全部失败，首错：{failures[0]['error']}", retryable=False)
        summary: dict = {
            "sent": sent,
            "failed": failed,
            "pending_approval": pending_approval,
            "results": results[:100],
            "failures": failures[:20],
        }
        if material is not None:
            summary["material_id"] = str(material.id)
            summary["kind"] = material.kind.value
        else:
            # 按组随机时每个目标可能不同，结果里记组名，不记某一条的 id。
            summary["material_name"] = material_name
        return summary

    def _material_path(self, material: Material) -> str:
        """素材 → 本地文件绝对路径。"""
        base = pathlib.Path(settings.materials_dir)
        if not base.is_absolute():
            base = pathlib.Path.cwd() / base
        path = base / (material.file_name or "")
        if not material.file_name or not path.is_file():
            raise TaskFailure(
                f"素材「{material.name}」的媒体文件不存在（{material.file_name or '未记录'}），请重新上传",
                retryable=False,
            )
        return str(path)

    #: 发送/加群失败能确定「这个号在这个群发不了」的错误特征。账号级错误是 PeerFlood、
    #: UserBannedInChannel 一类，不在这个列表里，所以不会连累具体某个群。
    _POST_FORBIDDEN_HINTS = (
        "ChatWriteForbiddenError",
        "ChatGuestSendForbiddenError",
        "UserNotParticipantError",
        "ChannelPrivateError",
        "ChatAdminRequiredError",
        "ChatSendPlainForbiddenError",
        "ChatSendMediaForbiddenError",
        "ChatSendStickersForbiddenError",
        "ChatSendGifsForbiddenError",
        "ChatSendInlineForbiddenError",
        "ChatSendDocsForbiddenError",
        "ChatSendPhotosForbiddenError",
        "ChatSendVideosForbiddenError",
        "ChatSendPollsForbiddenError",
        "ChatSendVoicesForbiddenError",
        "ChatSendRoundvideosForbiddenError",
        "没有在该会话发言的权限",
        "ALLOW_PAYMENT_REQUIRED",
        "TOPIC_CLOSED",
        "入群验证未通过",
    )
    #: 入群申请已提交、等管理员通过：先记「待审批」，批了以后一次发送会刷成 open。
    _POST_PENDING_HINTS = ("InviteRequestSentError", "已提交入群申请")

    def _post_status_for_error(self, exc: Optional[BaseException]) -> Optional[str]:
        """失败原因 → 档案里的发言状态；与群权限无关的错误（限流、账号级）返回 None。"""
        if exc is None:
            return None
        text = describe_exception(exc)
        if any(hint in text for hint in self._POST_PENDING_HINTS):
            return "pending"
        if any(hint in text for hint in self._POST_FORBIDDEN_HINTS):
            return "restricted"
        return None

    async def _remember_post_status(
        self,
        session: Any,
        account: TgAccount,
        entity: Any,
        *,
        ok: bool,
        exc: BaseException | None = None,
    ) -> None:
        """把这次发送的结果写回群档案的发言状态和会话的 can_send。

        群档案是一号一群一行，`send_permission` 记的就是这个号在这个群能不能说话：
        发出去了就是 open，被禁言 / 被移出 / 群变私有就是 restricted，入群申请
        待管理员审批就是 pending。写回之后，找群列表、群发选群、覆盖预览都读
        同一份状态，不用等下一次会话同步。只认会话级错误，限流和账号级错误
        不改档案；回写失败只记日志，不改变发送结果。
        """
        if not isinstance(entity, (tl_types.Chat, tl_types.Channel)):
            return
        status = "open" if ok else self._post_status_for_error(exc)
        if status is None:
            return
        try:
            chat_id = utils.get_peer_id(entity, add_mark=False)
        except TypeError:
            chat_id = getattr(entity, "id", None)
        if chat_id is None:
            return
        chat_id = int(chat_id)
        if isinstance(entity, tl_types.Chat):
            kind = "chat"
        elif getattr(entity, "megagroup", False):
            kind = "megagroup"
        else:
            kind = "channel"
        now = datetime.now(timezone.utc)
        try:
            stmt = pg_insert(GroupProfile).values(
                account_id=account.id,
                tg_chat_id=chat_id,
                title=str(getattr(entity, "title", "") or "")[:255],
                username=getattr(entity, "username", None),
                kind=kind,
                send_permission=status,
                last_verified_at=now,
                source="message",
            )
            on_conflict_kwargs: dict[str, Any] = {
                "index_elements": ["account_id", "tg_chat_id"],
                "set_": {"send_permission": status, "last_verified_at": now},
            }
            if status == "pending":
                on_conflict_kwargs["where"] = GroupProfile.send_permission.is_distinct_from("restricted")
            stmt = stmt.on_conflict_do_update(**on_conflict_kwargs)
            await session.execute(stmt)
            # 群档案按 (account_id, tg_chat_id) 建行：采集号和发送号常常不是同一个号。
            # 不同步同群的其他行时，群档案列表按语言/人数筛选或去重会继续挑到旧采集行的 open。
            sync_stmt = update(GroupProfile).where(
                GroupProfile.tg_chat_id == chat_id,
                GroupProfile.account_id != account.id,
            )
            if status == "pending":
                sync_stmt = sync_stmt.where(GroupProfile.send_permission.is_distinct_from("restricted"))
            await session.execute(sync_stmt.values(send_permission=status, last_verified_at=now))
            # 会话表的 tg_chat_id 历史上混入了带标记的负数，三种写法都匹配一遍
            dialog_ids = {chat_id, -chat_id, -1000000000000 - chat_id}
            # 只翻状态不一致的行，避免每次发送都写一条无变化的 UPDATE
            await session.execute(
                update(Dialog)
                .where(
                    Dialog.account_id == account.id,
                    Dialog.tg_chat_id.in_(dialog_ids),
                    Dialog.can_send.is_(not ok),
                )
                .values(can_send=ok)
            )
        except Exception as exc2:  # noqa: BLE001 - 回写失败不该把发送结果变成任务异常
            self.log.warning(
                "回写群档案发言状态失败",
                extra={
                    "worker_id": self.worker.worker_id,
                    "account_id": str(account.id),
                    "tg_chat_id": chat_id,
                    "error": str(exc2)[:200],
                },
            )

    async def _remember_target_status(
        self, session: Any, account: TgAccount, raw: Any, entity: Any, exc: BaseException
    ) -> None:
        """实体都拿不到时（解析失败、加群被拒、待审批）也把状态写回档案。

        这些错误发生在发送口之前，`_remember_post_status` 没有实体可写，只能按
        任务里的 @username 或数字 id 找已有的档案行。会话表里通常有这个群的真实
        chat_id 和标题，档案还没有时用它补一条最小档案，否则档案页永远看不到
        这个群的失败状态。
        """
        if isinstance(entity, (tl_types.Chat, tl_types.Channel)):
            await self._remember_post_status(session, account, entity, ok=False, exc=exc)
            return
        status = self._post_status_for_error(exc)
        if status is None:
            return
        target = str(raw or "").strip()
        if target.startswith("@"):
            name = target.lstrip("@").lower()
            if not name:
                return
            profile_clause = func.lower(GroupProfile.username) == name
            dialog_clause = func.lower(Dialog.username) == name
        elif target.lstrip("-").isdigit():
            chat_id = self._positive_chat_id(target)
            if chat_id is None:
                return
            profile_clause = GroupProfile.tg_chat_id == chat_id
            dialog_clause = Dialog.tg_chat_id.in_({chat_id, -chat_id, -1000000000000 - chat_id})
        else:
            return
        now = datetime.now(timezone.utc)
        try:
            dialog = (
                await session.execute(
                    select(Dialog.tg_chat_id, Dialog.title, Dialog.kind)
                    .where(Dialog.account_id == account.id, dialog_clause)
                    .limit(1)
                )
            ).first()
            updated = await self._update_profile_status(
                session, account, profile_clause, status, now
            )
            if not updated and dialog is not None:
                chat_id = self._positive_chat_id(dialog.tg_chat_id)
                if chat_id is not None:
                    updated = await self._update_profile_status(
                        session, account, GroupProfile.tg_chat_id == chat_id, status, now
                    )
            if not updated and dialog is not None:
                await self._insert_failed_profile(session, account, target, dialog, status, now)
            await session.execute(
                update(Dialog)
                .where(Dialog.account_id == account.id, dialog_clause, Dialog.can_send.is_(True))
                .values(can_send=False)
            )
        except Exception as exc2:  # noqa: BLE001
            self.log.warning(
                "回写目标群发言状态失败",
                extra={
                    "worker_id": self.worker.worker_id,
                    "account_id": str(account.id),
                    "target": target[:100],
                    "error": str(exc2)[:200],
                },
            )

    async def _update_profile_status(
        self,
        session: Any,
        account: TgAccount,
        clause: Any,
        status: str,
        now: datetime,
    ) -> bool:
        """按条件更新同群全部档案行的发言状态，返回是否命中了行。"""
        del account  # 群级状态跨同群所有账号档案行同步，避免旧采集行继续显示 open
        stmt = update(GroupProfile).where(clause)
        if status == "pending":
            # 已经确认禁言的群不因为一条待审批申请被降级
            stmt = stmt.where(GroupProfile.send_permission.is_distinct_from("restricted"))
        result = await session.execute(
            stmt.values(send_permission=status, last_verified_at=now)
        )
        return bool(getattr(result, "rowcount", 0))

    async def _insert_failed_profile(
        self,
        session: Any,
        account: TgAccount,
        target: str,
        dialog: Any,
        status: str,
        now: datetime,
    ) -> None:
        """会话表里有这个群、档案却没有时补一条最小档案（标题、用户名、状态）。"""
        chat_id = self._positive_chat_id(dialog.tg_chat_id)
        if chat_id is None:
            return
        if getattr(dialog.kind, "value", dialog.kind) != "group":
            return
        name = target.lstrip("@") if target.startswith("@") else None
        await session.execute(
            pg_insert(GroupProfile)
            .values(
                account_id=account.id,
                tg_chat_id=chat_id,
                title=str(dialog.title or target or name or str(chat_id))[:255],
                username=name,
                kind="group",
                send_permission=status,
                last_verified_at=now,
                source="message",
            )
            .on_conflict_do_nothing(index_elements=["account_id", "tg_chat_id"])
        )

    @staticmethod
    def _positive_chat_id(value: Any) -> Optional[int]:
        """频道/群的带标记 id（-100…、-…）统一成正数，与档案表口径一致。"""
        try:
            chat_id = int(value)
        except (TypeError, ValueError):
            return None
        if chat_id < 0:
            chat_id = -chat_id - 1000000000000 if chat_id < -1000000000000 else -chat_id
        return chat_id

    # ---------------- 加群 / 退群 / 强拉 ----------------

    @staticmethod
    def _invite_hash(raw: str) -> str:
        """邀请链接 → hash：支持 https://t.me/+HASH / t.me/+HASH / +HASH / 纯 HASH。"""
        value = str(raw).strip()
        if "+" in value:
            value = value.rsplit("+", 1)[1]
        return value.split("?")[0].strip()

    async def _remember_joined_chat(
        self, session: Any, account: TgAccount, client: Any, chat: Any, target: str
    ) -> None:
        """把刚加入的群写进 dialogs：群发页的「目标群」只认这张表，不写就选不到。"""
        try:
            if chat is None:
                chat = await resolve_chat_entity(client, target, session=session)
            title = getattr(chat, "title", "") or ""
            dialog = await upsert_dialog(
                session,
                channel=DialogChannel.user_account,
                kind=DialogKind.group,
                tg_chat_id=int(chat.id),
                account_id=account.id,
                title=title,
                username=getattr(chat, "username", None),
                peer_display=title,
                member_count=getattr(chat, "participants_count", None),
            )
            # 刚加的群不一定是能发言的（频道、默认禁言群），顺手把权限记下来
            can_send = await resolve_can_send(client, chat)
            if can_send is not None:
                dialog.can_send = can_send
        except FLOOD_ERRORS:
            # 限流不是「写会话失败」：抛回加群循环，让它标冷却并挂起，
            # 否则这里吞掉以后下一个目标会立刻再撞一次。
            raise
        except Exception as exc:  # noqa: BLE001 - 写会话失败不该把「已加群」判成失败
            self.log.warning(
                "加群后写会话失败",
                extra={
                    "worker_id": self.worker.worker_id,
                    "account_id": str(account.id),
                    "target": target,
                    "error": str(exc)[:200],
                },
            )

    async def _join_group(self, session: Any, task: Task, account: Optional[TgAccount]) -> dict:
        """加群：邀请链接（ImportChatInvite）或公开群 @username（JoinChannel）。"""
        assert account is not None
        payload = dict(task.payload or {})
        # 兼容单个 target 与多目标 targets：批量加群时一个号可以连着进好几个群
        raw_targets = [str(item).strip() for item in (payload.get("targets") or []) if str(item).strip()]
        single = str(payload.get("target") or "").strip()
        if single and single not in raw_targets:
            raw_targets.insert(0, single)
        if not raw_targets:
            raise TaskFailure("加群任务缺少目标", retryable=False)
        # 加群是高风险动作：按权重预检，并在成功加入后记账。
        # 勾了「忽略活跃时段」时只跳过时段闸门，熔断 / 最小间隔 / 每日配额照常。
        await self._throttle_gate(
            account, task, ignore_active_hours=bool(payload.get("ignore_active_hours"))
        )
        client = self._client(account.id)
        rng = self._campaign_rng(task, payload)
        min_interval = self._interval_of(payload, "min_interval", 20.0)
        max_interval = self._interval_of(payload, "max_interval", 60.0)

        results = _restore_prefix_checkpoint(
            dict(task.result or {}), "join_group_checkpoint", raw_targets, legacy_count_key="joined"
        )
        start_index = len(results)
        joined = sum(1 for row in results if row.get("joined"))
        already = sum(1 for row in results if row.get("already"))
        for index in range(start_index, len(raw_targets)):
            await self._halt_if_blocked(session, task, account)
            target = raw_targets[index]
            try:
                # 开工前先报一句：加群本身就要等 20–60 秒的群间间隔，审核制群还要再等验证，
                # 不报的话页面上就是「执行中」干等好几分钟，看着像卡死
                await self._report_progress(
                    session, task, stage="joining",
                    detail=f"正在处理 {index + 1}/{len(raw_targets)}：{target}",
                    joined=joined, total=len(raw_targets),
                )
                invite_hash = _invite_hash_of(target)
                if invite_hash:
                    updates = await client(functions.messages.ImportChatInviteRequest(hash=invite_hash))
                    # 邀请链接的返回里带 chats，直接拿来写会话；拿不到再按链接反查
                    chat = next(iter(getattr(updates, "chats", None) or []), None)
                    via = "invite"
                else:
                    # 公开群 / 频道：必须用 contacts.ResolveUsername 解析。
                    # 不能用 get_input_entity(用户名)——它对「没缓存过的频道」会当成用户去查，
                    # 直接抛 `No user has "xxx" as username`，把「群存在但解析方式不对」误报成「群不存在」。
                    username = _username_from_target(target)
                    if not username:
                        raise TaskFailure(f"无法识别的加群目标：{target}", retryable=False)
                    resolved = await client(functions.contacts.ResolveUsernameRequest(username=username))
                    if not resolved.chats:
                        if resolved.users:
                            raise TaskFailure(
                                f"@{username} 是用户账号、不是群或频道，无法加群", retryable=False
                            )
                        raise TaskFailure(f"@{username} 解析不到群或频道", retryable=False)
                    chat = resolved.chats[0]
                    if isinstance(chat, tl_types.Chat):
                        raise TaskFailure(
                            f"@{username} 是普通群，不能按用户名直接加入；"
                            "请用该群的邀请链接（t.me/+...）",
                            retryable=False,
                        )
                    await client(functions.channels.JoinChannelRequest(channel=chat))
                    via = "username"
                await self._throttle_record(account, task)
                joined += 1
                # 加群成功后立刻落会话：否则群发页的目标群列表里看不到刚加的群
                await self._remember_joined_chat(session, account, client, chat, target)
                results.append({"target": target, "joined": True, "via": via})
            except InviteRequestSentError as exc:
                # 审核制群：申请已提交就算走到了位——佩奇/NuoMi 的验证正是发生在这个阶段，
                # 后续 auto_verify 会去把验证过掉，管理员才会放行。判成失败会直接跳过验证。
                joined += 1
                results.append({
                    "target": target, "joined": True, "pending_approval": True,
                    "detail": describe_exception(exc),
                })
            except (UserAlreadyParticipantError, InviteHashExpiredError) as exc:
                already += 1
                results.append({"target": target, "joined": False, "already": True, "detail": describe_exception(exc)})
            except (InviteHashInvalidError, ValueError) as exc:
                results.append({"target": target, "joined": False, "error": describe_exception(exc)})
            except Exception as exc:  # noqa: BLE001
                if _extract_flood_wait(exc) is not None:
                    raise await self._pause_for_flood(
                        session,
                        task,
                        account,
                        exc,
                        action_label="加群",
                        checkpoint={
                            "join_group_checkpoint": True,
                            "joined": joined,
                            "already": already,
                            "total": len(raw_targets),
                            "results": list(results),
                        },
                        progress_made=index > start_index,
                    ) from exc
                await self._apply_status(session, account, exc)
                if _status_value(account.status) in UNAVAILABLE_STATUSES:
                    await self._report_progress(
                        session, task, stage="joining",
                        detail=f"账号异常中断（已处理 {len(results)}/{len(raw_targets)}）",
                        joined=joined, already=already, total=len(raw_targets), flood_until="",
                        join_group_checkpoint=True, results=list(results),
                    )
                    await self._halt_if_blocked(session, task, account)
                await self._remember_target_status(session, account, target, None, exc)
                results.append({"target": target, "joined": False, "error": describe_exception(exc)})
                if joined == 0 and len(results) == len(raw_targets):
                    raise self._failure(exc, "加群失败") from exc
            await self._report_progress(
                session, task, stage="joining",
                detail=f"已处理 {len(results)}/{len(raw_targets)}：{target}",
                joined=joined, already=already, total=len(raw_targets), flood_until="",
                join_group_checkpoint=True, results=list(results),
            )
            if index < len(raw_targets) - 1:
                # 连着进群之间留出间隔：短时间连续加入是最容易被判异常的动作之一
                await sleep_human(min_interval, max_interval, rng)

        if joined == 0 and already == 0 and results:
            first_error = next((item.get("error") for item in results if item.get("error")), "未知原因")
            raise TaskFailure(f"加群全部失败，首错：{first_error}", retryable=False)

        # 加群后自动过验证：佩奇走 Cap、NuoMi 走 Turnstile，通道不同但都交给真 Chrome 打开。
        # 之所以挂在加群流程里同步做：验证链接寿命很短（佩奇 300s、NuoMi 60s），事后补来不及。
        verified = sum(1 for item in results if item.get("verified") is True)
        failed_verify = sum(1 for item in results if item.get("verified") is False)
        verified_in_run = 0
        if joined > 0 and payload.get("auto_verify", True):
            verifier = GroupVerifier(client)
            for item in results:
                if not item.get("joined") or "verify" in item or "verified" in item or "verify_error" in item:
                    continue
                try:
                    await self._halt_if_blocked(session, task, account)
                    target_chat = await resolve_chat_entity(client, item["target"], session=session)
                    outcome = await verifier.handle(
                        target_chat, timeout=float(payload.get("verify_timeout") or 150)
                    )
                    item["verify"] = outcome
                    if outcome.get("passed"):
                        verified += 1
                        item["verified"] = True
                    elif outcome.get("attempted"):
                        failed_verify += 1
                        item["verified"] = False
                        item["verify_error"] = outcome.get("error") or outcome.get("reason") or "验证未通过"
                    verified_in_run += 1
                except asyncio.CancelledError:
                    raise
                except BaseException as exc:  # noqa: BLE001 - 限流暂停，其余单个群验证出问题不拖垮整批
                    if _extract_flood_wait(exc) is not None:
                        raise await self._pause_for_flood(
                            session,
                            task,
                            account,
                            exc,
                            action_label="加群验证",
                            checkpoint={
                                "join_group_checkpoint": True,
                                "joined": joined,
                                "already": already,
                                "total": len(raw_targets),
                                "results": list(results),
                            },
                            progress_made=len(results) > start_index or verified_in_run > 0,
                        ) from exc
                    item["verify_error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
                    verified_in_run += 1
                # 验证可能一个群卡好几分钟：逐群报进度，别让任务中心以为卡死，
                # 也别让 Worker 的「长时间无进展」回收逻辑把它当成失联任务。
                await self._report_progress(
                    session, task, stage="verifying",
                    detail=f"入群验证 {verified_in_run} 个：{item.get('target')}",
                    verified=verified, verify_failed=failed_verify,
                    total=len(raw_targets), flood_until="",
                    join_group_checkpoint=True, results=list(results),
                )

        summary = {
            "joined": joined,
            "already": already,
            "total": len(raw_targets),
            "results": results[:50],
        }
        if verified or failed_verify:
            summary["verified"] = verified
            summary["verify_failed"] = failed_verify
        return summary

    async def _join_target_for_pipeline(self, client: Any, target: str) -> tuple[Any, str, bool]:
        """加一个群，返回 (chat, via, already)，供加群群发流水线使用。

        与 `_join_group` 的单群逻辑一致，区别是「已在群里」也把 chat 返回：
        流水线下一步要发消息，必须拿到带 access_hash 的实体。
        `_join_group` 保持原样不动，避免影响已上线的纯加群任务。
        """
        invite_hash = _invite_hash_of(target)
        if invite_hash:
            try:
                updates = await client(functions.messages.ImportChatInviteRequest(hash=invite_hash))
            except InviteRequestSentError as exc:
                # 审核制群：申请已提交，但调用方拿到 chat 才能把「待审批」写进群档案
                try:
                    checked = await client(functions.messages.CheckChatInviteRequest(hash=invite_hash))
                except Exception:  # noqa: BLE001 - 拿不到实体只影响档案，不影响任务结果
                    checked = None
                exc.chat = getattr(checked, "chat", None)  # type: ignore[attr-defined]
                raise
            except UserAlreadyParticipantError:
                # 已在群里：CheckChatInvite 返回 ChatInviteAlready，里面带着 chat
                checked = await client(functions.messages.CheckChatInviteRequest(hash=invite_hash))
                return getattr(checked, "chat", None), "invite", True
            chat = next(iter(getattr(updates, "chats", None) or []), None)
            return chat, "invite", False
        username = _username_from_target(target)
        if not username:
            raise TaskFailure(f"无法识别的加群目标：{target}", retryable=False)
        resolved = await client(functions.contacts.ResolveUsernameRequest(username=username))
        if not resolved.chats:
            if resolved.users:
                raise TaskFailure(f"@{username} 是用户账号、不是群或频道，无法加群", retryable=False)
            raise TaskFailure(f"@{username} 解析不到群或频道", retryable=False)
        chat = resolved.chats[0]
        if isinstance(chat, tl_types.Chat):
            raise TaskFailure(
                f"@{username} 是普通群，不能按用户名直接加入；请用该群的邀请链接（t.me/+...）",
                retryable=False,
            )
        try:
            await client(functions.channels.JoinChannelRequest(channel=chat))
        except InviteRequestSentError as exc:
            # 公开群开了入群审核：chat 已经解析出来了，带给调用方写档案
            exc.chat = chat  # type: ignore[attr-defined]
            raise
        except UserAlreadyParticipantError:
            return chat, "username", True
        return chat, "username", False

    async def _wait_previous_waves(self, session: Any, task: Task) -> None:
        """轮次闸门：同一批次里更早的 wave 没跑完，就把自己放回队列等一会。

        批量提交时任务是一次性全排进去的；只靠「入队顺序」不足以保证 100 个号都做完
        才开下一轮——Worker 会并发领任务，第 2 轮的任务可能在第 1 轮还没跑完时就开跑。
        """
        payload = dict(task.payload or {})
        batch_id = payload.get("batch_id")
        try:
            wave_index = int(payload.get("wave_index") or 0)
        except (TypeError, ValueError):
            wave_index = 0
        if not batch_id or wave_index <= 0:
            return
        try:
            remaining = await session.scalar(
                select(func.count())
                .select_from(Task)
                .where(
                    Task.payload["batch_id"].astext == str(batch_id),
                    Task.payload["wave_index"].astext.cast(Integer) < wave_index,
                    Task.status.in_(
                        [TaskStatus.pending, TaskStatus.running, TaskStatus.pending_confirmation]
                    ),
                )
            )
        except Exception:  # noqa: BLE001 - 编排查询失败不该把任务打挂
            return
        if remaining:
            raise TaskFailure(
                f"等待上一轮完成（同一批次还剩 {int(remaining)} 条任务）",
                retryable=True,
                requeue_after=30,
            )

    async def _join_and_send(self, session: Any, task: Task, account: Optional[TgAccount]) -> dict:
        """加群群发：一个号一条任务，号内逐群「加群 → 过验证 → 发内容」。

        与旧「加群 + 群发」两组任务的区别：
        - 不依赖 Dialogs 同步，也不做 only_members 过滤——刚加的群当场就能发；
        - 号内严格串行（加一个群、发一条、再进下一个），同号不会并发多条任务；
        - 审核制群（InviteRequestSent）只记「待审批」，跳过发送；
        - 进度写 `task.result`（stage/joined/sent/done_targets），批次详情逐号可见。
        """
        assert account is not None
        self._ensure_sendable(account)
        await self._wait_previous_waves(session, task)
        payload = dict(task.payload or {})
        targets = [str(item).strip() for item in (payload.get("targets") or []) if str(item).strip()]
        if not targets:
            raise TaskFailure("加群群发任务缺少群链接", retryable=False)
        material = await self._payload_material(session, payload)
        rng = self._campaign_rng(task, payload)
        text = self._campaign_text_optional(payload, rng)
        if not text and material is None:
            raise TaskFailure("任务没有可发送的内容（文本、文本池、素材都为空）", retryable=False)
        # 加群是高风险动作：先按权重预检；发送的额度由 _campaign_send_one 单独记
        await self._throttle_gate(
            account, task, ignore_active_hours=bool(payload.get("ignore_active_hours"))
        )
        client = self._client(account.id)
        join_min = self._interval_of(payload, "join_min_interval", 20.0)
        join_max = self._interval_of(payload, "join_max_interval", 60.0)
        send_min = self._interval_of(payload, "send_min_interval", 3.0)
        send_max = self._interval_of(payload, "send_max_interval", 8.0)
        delay_after_join = self._interval_of(payload, "delay_after_join", 0.0)
        auto_verify = bool(payload.get("auto_verify", True))
        verify_timeout = float(payload.get("verify_timeout") or 150)

        result = dict(task.result or {})
        done = {str(item) for item in (result.get("done_targets") or [])}
        if result.get("join_and_send_checkpoint"):
            results = list(result.get("results") or [])
            joined = sum(1 for row in results if row.get("joined"))
            already = sum(1 for row in results if row.get("already"))
            sent = sum(1 for row in results if row.get("sent"))
            pending = sum(1 for row in results if row.get("pending_approval"))
            skipped = sum(
                1
                for row in results
                if row.get("error") == "入群验证未通过，已跳过发送"
            )
            done.update(str(row.get("target")) for row in results if row.get("target"))
        else:
            joined = already = sent = pending = skipped = 0
            results = []
        processed_in_run = 0

        def _join_send_checkpoint() -> dict[str, Any]:
            # 计数从 results 反推：当前目标若在「加群成功、验证/发送未完成」时被限流，
            # 它还没进 results，不能提前算进 joined，否则断点会比实际多一条。
            rows = list(results)
            return {
                "join_and_send_checkpoint": True,
                "joined": sum(1 for row in rows if row.get("joined")),
                "already": sum(1 for row in rows if row.get("already")),
                "sent": sum(1 for row in rows if row.get("sent")),
                "pending_approval": sum(1 for row in rows if row.get("pending_approval")),
                "total": len(targets),
                "done_targets": sorted(done),
                "results": rows,
            }

        cancelled = False
        for index, target in enumerate(targets):
            # 批次被页面终止：在下一组动作前收尾，不再加群 / 发言
            if await is_batch_cancelled(payload.get("batch_id")):
                cancelled = True
                break
            if target in done:
                continue
            await self._halt_if_blocked(session, task, account)
            await self._report_progress(
                session, task, stage="joining",
                detail=f"正在处理 {index + 1}/{len(targets)}：{target}",
                joined=joined + already, sent=sent, total=len(targets), done_targets=sorted(done),
            )
            item: dict = {"target": target}
            chat = None
            try:
                chat, via, was_already = await self._join_target_for_pipeline(client, target)
                item["via"] = via
                if was_already:
                    already += 1
                    item["already"] = True
                else:
                    await self._throttle_record(account, task)
                    joined += 1
                    item["joined"] = True
                    await self._remember_joined_chat(session, account, client, chat, target)
            except InviteRequestSentError as exc:
                # 审核制群：申请已提交，管理员放行前发不了，跳过发送
                pending += 1
                item.update({"pending_approval": True, "detail": describe_exception(exc)})
                await self._remember_target_status(
                    session, account, target, getattr(exc, "chat", None), exc
                )
                done.add(target)
                results.append(item)
                processed_in_run += 1
                await self._report_progress(
                    session, task, stage="joining",
                    detail=f"待审批：{target}",
                    flood_until="",
                    **_join_send_checkpoint(),
                )
                continue
            except (InviteHashExpiredError, InviteHashInvalidError, ValueError) as exc:
                item["error"] = describe_exception(exc)
                done.add(target)
                results.append(item)
                processed_in_run += 1
                await self._report_progress(
                    session, task, stage="joining",
                    detail=f"跳过：{target}",
                    flood_until="",
                    **_join_send_checkpoint(),
                )
                continue
            except Exception as exc:  # noqa: BLE001
                if _extract_flood_wait(exc) is not None:
                    raise await self._pause_for_flood(
                        session,
                        task,
                        account,
                        exc,
                        action_label="加群群发",
                        checkpoint=_join_send_checkpoint(),
                        progress_made=processed_in_run > 0 or joined + already > 0,
                    ) from exc
                await self._apply_status(session, account, exc)
                if _status_value(account.status) in UNAVAILABLE_STATUSES:
                    await self._report_progress(
                        session, task, stage="joining",
                        detail=f"账号异常中断：{target}",
                        flood_until="",
                        **_join_send_checkpoint(),
                    )
                    await self._halt_if_blocked(session, task, account)
                await self._remember_target_status(session, account, target, None, exc)
                item["error"] = describe_exception(exc)
                results.append(item)
                processed_in_run += 1
                await self._report_progress(
                    session, task, stage="joining",
                    detail=f"加群失败：{target}",
                    flood_until="",
                    **_join_send_checkpoint(),
                )
                continue

            if chat is None:
                try:
                    chat = await resolve_chat_entity(client, target, session=session)
                except Exception as exc:  # noqa: BLE001
                    if _extract_flood_wait(exc) is not None:
                        raise await self._pause_for_flood(
                            session,
                            task,
                            account,
                            exc,
                            action_label="加群群发",
                            checkpoint=_join_send_checkpoint(),
                            progress_made=processed_in_run > 0 or joined + already > 0,
                        ) from exc
                    item["error"] = f"加群后解析不到会话实体：{describe_exception(exc)}"
                    results.append(item)
                    processed_in_run += 1
                    continue

            if chat is not None:
                if getattr(chat, "id", None) is not None:
                    item["tg_chat_id"] = getattr(chat, "id", None)
                chat_country = await self._group_country(session, account, chat)
                chat_language = await self._group_language(session, account, chat)
                if chat_country:
                    item["country"] = chat_country
                if chat_language:
                    item["language"] = chat_language

            # 自动过入群验证：没通过就不发，避免发出去也是白费。
            # 「已在群里」也要验证：上一次执行可能刚加完群、还没走完验证就吃了限流，
            # 恢复时 Telegram 只会回 UserAlreadyParticipant，不能据此认定验证做过。
            if auto_verify:
                try:
                    outcome = await GroupVerifier(client).handle(chat, timeout=verify_timeout)
                    item["verify"] = outcome
                    if outcome.get("attempted") and not outcome.get("passed"):
                        skipped += 1
                        item["error"] = "入群验证未通过，已跳过发送"
                        done.add(target)
                        results.append(item)
                        processed_in_run += 1
                        await self._report_progress(
                            session, task, stage="joining",
                            detail=f"验证未通过：{target}",
                            flood_until="",
                            **_join_send_checkpoint(),
                        )
                        continue
                except asyncio.CancelledError:
                    raise
                except BaseException as exc:  # noqa: BLE001 - 限流暂停，其余验证器故障不拖垮整批
                    if _extract_flood_wait(exc) is not None:
                        raise await self._pause_for_flood(
                            session,
                            task,
                            account,
                            exc,
                            action_label="加群群发",
                            checkpoint=_join_send_checkpoint(),
                            progress_made=processed_in_run > 0 or joined + already > 0,
                        ) from exc
                    item["verify_error"] = f"{type(exc).__name__}: {str(exc)[:120]}"

            # 加群后缓一下再发言：给群一个「我刚刚进来」的缓冲，也避开慢速模式
            await self._report_progress(
                session, task, stage="sending",
                detail=f"已加群，准备发送：{target}",
                joined=joined + already, sent=sent, total=len(targets), done_targets=sorted(done),
            )
            if delay_after_join > 0:
                await sleep_human(delay_after_join, delay_after_join + 1, rng)
            else:
                await sleep_human(send_min, send_max, rng)
            try:
                sent_msg = await self._campaign_send_one(
                    session, task, account, client, chat, text, material=material
                )
                sent += 1
                item["sent"] = True
                item["link"] = _message_link(chat, sent_msg)
                done.add(target)
            except Exception as exc:  # noqa: BLE001
                if _extract_flood_wait(exc) is not None:
                    raise await self._pause_for_flood(
                        session,
                        task,
                        account,
                        exc,
                        action_label="加群群发",
                        checkpoint=_join_send_checkpoint(),
                        progress_made=processed_in_run > 0 or joined + already > 0,
                    ) from exc
                await self._apply_status(session, account, exc)
                if _status_value(account.status) in UNAVAILABLE_STATUSES:
                    await self._report_progress(
                        session, task, stage="sending",
                        detail=f"账号异常中断：{target}",
                        flood_until="",
                        **_join_send_checkpoint(),
                    )
                    await self._halt_if_blocked(session, task, account)
                item["error"] = describe_exception(exc)
            results.append(item)
            processed_in_run += 1
            await self._report_progress(
                session, task, stage="sending",
                detail=f"已发 {sent} 条 · 最新：{target}",
                flood_until="",
                **_join_send_checkpoint(),
            )
            if index < len(targets) - 1:
                await sleep_human(join_min, join_max, rng)

        if cancelled:
            await self._report_progress(
                session, task, stage="cancelled",
                detail="批次已终止：任务在下一组动作前停止",
                joined=joined + already, sent=sent, total=len(targets), done_targets=sorted(done),
            )

        failed = [item for item in results if item.get("error")]
        if failed and sent == 0 and joined == 0 and already == 0 and pending == 0 and not cancelled:
            first_error = next((item.get("error") for item in failed), "未知原因")
            raise TaskFailure(f"加群群发全部失败，首错：{first_error}", retryable=False)

        summary = {
            "joined": joined,
            "already": already,
            "sent": sent,
            "failed": len(failed),
            "pending_approval": pending,
            "skipped": skipped,
            "total": len(targets),
            "processed": len(done),
            "done_targets": sorted(done),
            "cancelled": cancelled,
            "links": [item["link"] for item in results if item.get("link")],
            "results": results[:50],
        }
        return summary

    async def _screen_groups(self, session: Any, task: Task, account: Optional[TgAccount]) -> dict:
        """筛群：批量检测一批群的成色，决定值不值得投。

        对手（彩虹/云端漫步）都有这个工具，因为「发进死群」等于白烧号。每个群只做一次
        `GetFullChannel`（只读），拿到：有效性、人数、在线数、类型、是否需审核加入、
        能否发言（默认禁言权限）、慢速模式、简介。
        """
        assert account is not None
        self._ensure_sendable(account)
        payload = dict(task.payload or {})
        raw_targets = [str(item).strip() for item in (payload.get("targets") or []) if str(item).strip()]
        if not raw_targets:
            raise TaskFailure("筛群任务缺少目标", retryable=False)
        limit = max(1, min(int(payload.get("limit") or len(raw_targets)), 200))
        raw_targets = raw_targets[:limit]
        client = self._client(account.id)
        rng = self._campaign_rng(task, payload)
        min_interval = self._interval_of(payload, "min_interval", 1.5)
        max_interval = self._interval_of(payload, "max_interval", 4.0)

        results: list[dict] = []
        usable = 0
        for index, target in enumerate(raw_targets):
            await self._halt_if_blocked(session, task, account)
            row: dict = {"target": target}
            try:
                entity = await resolve_entity(client, target)
                full = await client(functions.channels.GetFullChannelRequest(channel=entity))
                fc = getattr(full, "full_chat", None)
                is_megagroup = bool(getattr(fc, "megagroup", False))
                is_broadcast = bool(getattr(fc, "broadcast", False))
                banned = getattr(fc, "default_banned_rights", None)
                can_send = not bool(getattr(banned, "send_messages", False)) if banned is not None else True
                members = getattr(fc, "participants_count", None)
                online = getattr(fc, "online_count", None)
                row.update(
                    {
                        "ok": True,
                        "title": getattr(entity, "title", None) or "",
                        "username": getattr(entity, "username", None),
                        "tg_chat_id": getattr(entity, "id", None),
                        "kind": "超级群" if is_megagroup else ("频道" if is_broadcast else "普通群"),
                        "members": members,
                        "online": online,
                        "needs_approval": bool(getattr(fc, "join_request", False)),
                        "can_send": can_send,
                        "slowmode": int(getattr(fc, "slowmode_seconds", 0) or 0),
                        "about": (getattr(fc, "about", "") or "")[:140],
                    }
                )
                # 投放价值：能发言 + 有人 + 不需要审核加入
                row["worth_it"] = bool(can_send and not row["needs_approval"] and (members or 0) > 0)
                if row["worth_it"]:
                    usable += 1
            except BaseException as exc:  # noqa: BLE001 - 单个群失败继续
                if isinstance(exc, asyncio.CancelledError):
                    raise
                if _extract_flood_wait(exc) is not None:
                    # 只读的筛群也会吃 FloodWait：不能记一条「群检测失败」继续扫剩下 199 个
                    raise await self._pause_for_flood(
                        session,
                        task,
                        account,
                        exc,
                        action_label="筛群",
                        checkpoint={
                            "screen_groups_checkpoint": True,
                            "scanned": index,
                            "found": usable,
                            "total": len(raw_targets),
                            "results": list(results),
                        },
                        progress_made=index > 0,
                    ) from exc
                row.update({"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:120]}"})
                await self._note_account_status(session, account, exc)
            results.append(row)
            if (index + 1) % 5 == 0 or index == len(raw_targets) - 1:
                await self._report_progress(
                    session, task, stage="screening",
                    detail=f"已检测 {index + 1}/{len(raw_targets)} 个群，其中 {usable} 个值得投放",
                    scanned=index + 1, found=usable, total=len(raw_targets),
                )
            if index < len(raw_targets) - 1:
                await sleep_human(min_interval, max_interval, rng)

        return {
            "total": len(raw_targets),
            "usable": usable,
            "results": results,
            "summary": f"检测 {len(raw_targets)} 个群，{usable} 个值得投放（可发言、需审核=否、有人）",
        }

    async def _leave_group(self, session: Any, task: Task, account: Optional[TgAccount]) -> dict:
        """退群：频道用 LeaveChannel，普通群用 DeleteChatUser；可选删除本地会话。"""
        assert account is not None
        # 退群也是要发请求的动作：同号前序任务刚吃过限流时，先过闸门再动手
        self._ensure_sendable(account)
        await self._throttle_gate(account, task)
        payload = dict(task.payload or {})
        raw_targets = [str(item).strip() for item in (payload.get("targets") or []) if str(item).strip()]
        single = str(payload.get("target") or "").strip()
        if single and single not in raw_targets:
            raw_targets.insert(0, single)
        if not raw_targets:
            raise TaskFailure("退群任务缺少目标", retryable=False)
        client = self._client(account.id)
        rng = self._campaign_rng(task, payload)
        min_interval = self._interval_of(payload, "min_interval", 5.0)
        max_interval = self._interval_of(payload, "max_interval", 20.0)
        results = _restore_prefix_checkpoint(
            dict(task.result or {}), "leave_group_checkpoint", raw_targets, legacy_count_key="left"
        )
        start_index = len(results)
        left = sum(1 for row in results if row.get("left"))
        skipped = sum(1 for row in results if row.get("skipped"))
        failed = sum(1 for row in results if row.get("error"))
        for index in range(start_index, len(raw_targets)):
            await self._halt_if_blocked(session, task, account)
            target = raw_targets[index]
            try:
                entity = await resolve_entity(client, target)
            except ValueError:  # noqa: BLE001 - 找不到的群单独记，不拖垮整批
                # 解析不到这个群，常见原因就是「本来就不在里面」——退群目标其实已达成，
                # 记成跳过而不是失败，否则整批任务会顶着一个没意义的错误收尾
                skipped += 1
                results.append(
                    {"target": target, "left": False, "skipped": True, "detail": "本来就不在该群（无需退出）"}
                )
                await self._report_progress(
                    session, task, stage="leaving", detail=f"已处理 {len(results)}/{len(raw_targets)}",
                    left=left, skipped=skipped, failed=failed, total=len(raw_targets), flood_until="",
                    leave_group_checkpoint=True, results=list(results),
                )
                continue
            except Exception as exc:  # noqa: BLE001
                if _extract_flood_wait(exc) is not None:
                    raise await self._pause_for_flood(
                        session,
                        task,
                        account,
                        exc,
                        action_label="退群",
                        checkpoint={
                            "leave_group_checkpoint": True,
                            "left": left,
                            "skipped": skipped,
                            "failed": failed,
                            "total": len(raw_targets),
                            "results": list(results),
                        },
                        progress_made=index > start_index,
                    ) from exc
                failed += 1
                results.append({"target": target, "left": False, "error": describe_exception(exc)})
                await self._note_account_status(session, account, exc)
                await self._report_progress(
                    session, task, stage="leaving", detail=f"已处理 {len(results)}/{len(raw_targets)}",
                    left=left, skipped=skipped, failed=failed, total=len(raw_targets), flood_until="",
                    leave_group_checkpoint=True, results=list(results),
                )
                continue
            try:
                if isinstance(entity, (tl_types.Channel, tl_types.ChannelForbidden)):
                    await client(functions.channels.LeaveChannelRequest(channel=entity))
                else:
                    await client(functions.messages.DeleteChatUserRequest(chat_id=int(entity.id), user_id="me"))
                if payload.get("delete_history", True):
                    try:
                        await client.delete_dialog(entity)
                    except Exception:  # noqa: BLE001 - 删本地会话失败不影响退群结果
                        self.log.debug(
                            "删除会话记录失败",
                            extra={"account_id": str(account.id), "tg_chat_id": getattr(entity, "id", None)},
                        )
                left += 1
                results.append({"target": target, "left": True, "tg_chat_id": getattr(entity, "id", None)})
            except UserNotParticipantError:
                # Telegram 明确回答「你就不是这个群的成员」——这就是退群想要的结果
                skipped += 1
                results.append(
                    {"target": target, "left": False, "skipped": True, "detail": "本来就不在该群（无需退出）"}
                )
            except (ChannelPrivateError, ChatAdminRequiredError) as exc:
                # 群不可访问：多数情况是已经不在里面或已被移出，同样按跳过处理
                skipped += 1
                results.append(
                    {
                        "target": target,
                        "left": False,
                        "skipped": True,
                        "detail": f"该群已无法访问（多半本来就不在）：{describe_exception(exc)}",
                    }
                )
            except Exception as exc:  # noqa: BLE001 - 限流整任务暂停，其它单群失败继续下一个
                if _extract_flood_wait(exc) is not None:
                    raise await self._pause_for_flood(
                        session,
                        task,
                        account,
                        exc,
                        action_label="退群",
                        checkpoint={
                            "leave_group_checkpoint": True,
                            "left": left,
                            "skipped": skipped,
                            "failed": failed,
                            "total": len(raw_targets),
                            "results": list(results),
                        },
                        progress_made=index > start_index,
                    ) from exc
                failed += 1
                results.append({"target": target, "left": False, "error": describe_exception(exc)})
                await self._note_account_status(session, account, exc)
            await self._report_progress(
                session, task, stage="leaving", detail=f"已处理 {len(results)}/{len(raw_targets)}",
                left=left, skipped=skipped, failed=failed, total=len(raw_targets), flood_until="",
                leave_group_checkpoint=True, results=list(results),
            )
            if index < len(raw_targets) - 1:
                await sleep_human(min_interval, max_interval, rng)
        # 只有真正失败（限流 / 网络 / 权限）才报失败；「本来就不在群里」算跳过
        if left == 0 and failed and len(raw_targets) == failed:
            raise TaskFailure(f"退群全部失败，首错：{results[0].get('error')}", retryable=False)
        return {
            "left": left,
            "skipped": skipped,
            "failed": failed,
            "total": len(raw_targets),
            "summary": f"退出 {left} 个，{skipped} 个本来就不在群里，失败 {failed} 个",
            "results": results[:50],
        }

    async def _force_add_member(self, session: Any, task: Task, account: Optional[TgAccount]) -> dict:
        """强拉进群：把 members 拉进 group（执行号须为该群管理员）。"""
        assert account is not None
        payload = dict(task.payload or {})
        groups_raw = [str(item).strip() for item in (payload.get("groups") or []) if str(item).strip()]
        single_group = str(payload.get("group") or "").strip()
        if single_group and single_group not in groups_raw:
            groups_raw.insert(0, single_group)
        members = [str(item).strip() for item in (payload.get("members") or []) if str(item).strip()]
        if not groups_raw or not members:
            raise TaskFailure("强拉任务缺少群或成员", retryable=False)
        # 强拉成员同样是高风险动作
        await self._throttle_gate(account, task)
        client = self._client(account.id)
        try:
            group = await resolve_entity(client, groups_raw[0])
        except ValueError as exc:
            raise TaskFailure(f"找不到目标群：{groups_raw[0]}", retryable=False) from exc
        except Exception as exc:  # noqa: BLE001
            if _extract_flood_wait(exc) is not None:
                raise await self._pause_for_flood(
                    session, task, account, exc, action_label="强拉进群"
                ) from exc
            raise TaskFailure(f"群打不开（{groups_raw[0]}）：{describe_exception(exc)}", retryable=is_network_error(exc)) from exc

        results = _restore_prefix_checkpoint(
            dict(task.result or {}), "force_add_checkpoint", members, target_key="member", legacy_count_key="added"
        )
        start_index = len(results)
        added = sum(1 for row in results if row.get("added"))
        already = sum(1 for row in results if row.get("already"))
        failures = [{"member": row["member"], "error": row["error"]} for row in results if row.get("error")]
        is_channel = isinstance(group, (tl_types.Channel, tl_types.ChannelForbidden))
        for index in range(start_index, len(members)):
            await self._halt_if_blocked(session, task, account)
            raw = members[index]
            try:
                user = await client.get_entity(raw)
                input_user = utils.get_input_user(user)
                if input_user is None:
                    row = {"member": raw, "error": "无法解析成员身份"}
                    failures.append(row)
                    results.append(row)
                    await self._report_progress(
                        session, task, stage="adding", detail=f"已处理 {len(results)}/{len(members)}",
                        added=added, already=already, total=len(members), flood_until="",
                        force_add_checkpoint=True, results=list(results),
                    )
                    continue
                if is_channel:
                    await client(functions.channels.InviteToChannelRequest(channel=group, users=[input_user]))
                else:
                    await client(functions.messages.AddChatUserRequest(
                        chat_id=int(group.id), user_id=input_user, fwd_limit=0
                    ))
                added += 1
                results.append({"member": raw, "added": True})
                await self._throttle_record(account, task, cost=1)
            except UserAlreadyParticipantError:
                already += 1
                results.append({"member": raw, "already": True})
            except (UserNotMutualContactError, ChatAdminRequiredError) as exc:
                row = {"member": raw, "error": describe_exception(exc)}
                failures.append(row)
                results.append(row)
            except Exception as exc:  # noqa: BLE001
                if _extract_flood_wait(exc) is not None:
                    raise await self._pause_for_flood(
                        session,
                        task,
                        account,
                        exc,
                        action_label="强拉进群",
                        checkpoint={
                            "force_add_checkpoint": True,
                            "added": added,
                            "already": already,
                            "total": len(members),
                            "results": list(results),
                        },
                        progress_made=index > start_index,
                    ) from exc
                row = {"member": raw, "error": describe_exception(exc)}
                failures.append(row)
                results.append(row)
                await self._note_account_status(session, account, exc)
            await self._report_progress(
                session, task, stage="adding", detail=f"已处理 {len(results)}/{len(members)}",
                added=added, already=already, total=len(members), flood_until="",
                force_add_checkpoint=True, results=list(results),
            )
        if added == 0 and failures and not already:
            raise TaskFailure(f"强拉全部失败，首错：{failures[0]['error']}", retryable=False)
        return {"added": added, "already_in_group": already, "failed": len(failures), "failures": failures[:20]}

    # ---------------- 吵群 / 拟人发言 ----------------

    async def _task_still_running(self, session: Any, task_id: uuid.UUID) -> bool:
        """循环任务每轮检查：被页面取消（或其它状态变化）或改派给别的 Worker 就收手。"""
        from sqlalchemy import func, select

        status_value = await session.scalar(
            select(Task.status).where(
                Task.id == task_id,
                Task.worker_id == self.worker.worker_id,
            )
        )
        return status_value == TaskStatus.running

    async def _chat_loop(
        self,
        *,
        session: Any,
        task: Task,
        account: TgAccount,
        client: Any,
        entity: Any,
        payload: dict,
        make_text: Any,
    ) -> dict:
        """吵群 / 拟人共用的循环：每轮取文本 → （可选）回复群内最近消息 → 发送 → 随机间隔。"""
        rounds = max(1, min(int(payload.get("rounds") or 5), settings.campaign_max_rounds))
        min_interval = self._interval_of(payload, "min_interval", 8.0)
        max_interval = self._interval_of(payload, "max_interval", 30.0)
        reply_probability = min(1.0, max(0.0, float(payload.get("reply_probability") or 0.0)))
        previous = dict(task.result or {})
        start_round = int(previous.get("completed_rounds") or 0) + 1 if previous.get("chat_loop_checkpoint") else 1
        # 随机序列跟着轮次走：续跑时用轮次当 salt，才不会再抽到第 1 轮用过的文本和间隔
        rng = self._campaign_rng(task, payload, salt=start_round - 1)
        sent = int(previous.get("sent") or 0) if previous.get("chat_loop_checkpoint") else 0
        cancelled = 0
        for round_no in range(start_round, rounds + 1):
            if not await self._task_still_running(session, task.id):
                cancelled = rounds - round_no + 1
                break
            try:
                produced = make_text(round_no, rng)
                text = await produced if asyncio.iscoroutine(produced) else produced
                if not text or not str(text).strip():
                    raise TaskFailure("本轮没有可用文本", retryable=False)
                reply_to = None
                if reply_probability and rng.random() < reply_probability:
                    try:
                        recent = await client.get_messages(entity, limit=1)
                        if recent and getattr(recent[0], "id", None):
                            reply_to = recent[0].id
                    except Exception as exc:  # noqa: BLE001 - 限流向上抛，其余拿不到最近消息就不回复
                        if _extract_flood_wait(exc) is not None:
                            raise
                        reply_to = None
                await self._campaign_send_one(session, task, account, client, entity, text, reply_to=reply_to)
                sent += 1
                await self._report_progress(
                    session, task, stage="chatting",
                    detail=f"第 {round_no}/{rounds} 轮已发出",
                    sent=sent, total=rounds, completed_rounds=round_no,
                    chat_loop_checkpoint=True, flood_until="",
                )
            except Exception as exc:  # noqa: BLE001
                if _extract_flood_wait(exc) is not None:
                    raise await self._pause_for_flood(
                        session,
                        task,
                        account,
                        exc,
                        action_label="循环发言",
                        checkpoint={
                            "chat_loop_checkpoint": True,
                            "completed_rounds": round_no - 1,
                            "sent": sent,
                            "total": rounds,
                        },
                        progress_made=round_no > start_round,
                    ) from exc
                status = map_exception_to_status(exc)
                await self._apply_status(session, account, exc, status)
                raise self._failure(exc, "循环发言失败", retryable=status is None) from exc
            if round_no < rounds and await self._task_still_running(session, task.id):
                await sleep_human(min_interval, max_interval, rng)
        return {"rounds": rounds, "sent": sent, "cancelled": cancelled}

    async def _storm_chat(self, session: Any, task: Task, account: Optional[TgAccount]) -> dict:
        """吵群：按文本池随机挑句、随机间隔连续发言。"""
        assert account is not None
        self._ensure_sendable(account)
        await self._throttle_gate(account, task)
        payload = dict(task.payload or {})
        texts = [str(item).strip() for item in (payload.get("texts") or []) if str(item).strip()]
        if not texts:
            raise TaskFailure("吵群任务没有文本池", retryable=False)
        client = self._client(account.id)
        try:
            entity = await self._resolve_group_entity(session, task, payload, client)
        except Exception as exc:  # noqa: BLE001
            if _extract_flood_wait(exc) is not None:
                raise await self._pause_for_flood(session, task, account, exc, action_label="吵群") from exc
            raise

        def make_text(_round_no: int, rng: Any) -> str:
            text = pick_random(texts, rng)
            return naturalize(text, rng) if payload.get("naturalize") else text

        result = await self._chat_loop(
            session=session, task=task, account=account, client=client,
            entity=entity, payload=payload, make_text=make_text,
        )
        result["tg_chat_id"] = getattr(entity, "id", None)
        return result

    async def _persona_chat(self, session: Any, task: Task, account: Optional[TgAccount]) -> dict:
        """拟人发言：按人设用 AI 生成话术；AI 不可用时退回文本池。"""
        assert account is not None
        self._ensure_sendable(account)
        await self._throttle_gate(account, task)
        payload = dict(task.payload or {})
        persona = str(payload.get("persona") or "").strip()
        if not persona:
            raise TaskFailure("拟人发言任务缺少人设", retryable=False)
        fallback = [str(item).strip() for item in (payload.get("texts") or []) if str(item).strip()]
        client = self._client(account.id)
        try:
            entity = await self._resolve_group_entity(session, task, payload, client)
        except Exception as exc:  # noqa: BLE001
            if _extract_flood_wait(exc) is not None:
                raise await self._pause_for_flood(session, task, account, exc, action_label="拟人发言") from exc
            raise
        topic = payload.get("topic")
        use_ai = bool(payload.get("use_ai", True)) and ai_service.available

        async def make_text(round_no: int, rng: Any) -> str:
            if use_ai:
                try:
                    recent = list(await client.get_messages(entity, limit=settings.campaign_persona_context_messages))
                    context = [
                        str(getattr(msg, "message", "") or "").strip()
                        for msg in recent
                        if str(getattr(msg, "message", "") or "").strip()
                    ]
                    messages = persona_messages(persona=persona, topic=topic, context=context)
                    reply = await ai_service.chat(messages, temperature=0.9)
                    if reply:
                        return naturalize(reply, rng) if payload.get("naturalize") else reply
                except FLOOD_ERRORS:
                    # 读上下文被限流不是「AI 抖动」：必须在原处抛出，交给 _chat_loop 暂停，
                    # 退回文本池继续发只会在冷却期里接着撞。
                    raise
                except Exception:  # noqa: BLE001 - AI 抖动退回文本池，循环继续
                    self.log.warning(
                        "拟人发言 AI 生成失败，本轮退回文本池",
                        extra={
                            "worker_id": self.worker.worker_id,
                            "account_id": str(account.id),
                            "task_id": str(task.id),
                        },
                    )
            if fallback:
                return naturalize(pick_random(fallback, rng), rng)
            raise TaskFailure("AI 生成失败且没有备用文本池", retryable=False)

        result = await self._chat_loop(
            session=session, task=task, account=account, client=client,
            entity=entity, payload=payload, make_text=make_text,
        )
        result["tg_chat_id"] = getattr(entity, "id", None)
        result["used_ai"] = use_ai
        return result


__all__ = ["CampaignTasksMixin"]
