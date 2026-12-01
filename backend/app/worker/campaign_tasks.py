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
from typing import Any, Optional

from telethon import functions, utils
from telethon.errors import (
    ChatAdminRequiredError,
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
from app.services.inbound import publish_message, upsert_dialog
from app.services.throttle import action_cost, allow_action, note_flood, record_action
from app.worker.handlers import MessageData, persist_message
from app.worker.entities import resolve_can_send, resolve_chat_entity, resolve_entity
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
            raise TaskFailure(f"账号不是正常状态（当前：{label}），不替它发送", retryable=False)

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
            raise TaskFailure(
                f"节流拦下：{decision.reason}",
                retryable=True,
                requeue_after=max(5, int(decision.retry_after)),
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
            if flood_wait_seconds(exc):
                return "flood"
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
            reason = await self._why_unresolvable(client, value)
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
            if reason == "flood":
                raise TaskFailure(f"解析成员被限流（{value}），稍后重试", retryable=True, requeue_after=60) from exc
            if reason == "not_found":
                raise TaskFailure(
                    f"目标不存在或搜不到：{value}（用户名拼错、已注销，或对方隐私设置不允许被搜索）",
                    retryable=False,
                ) from exc
            raise TaskFailure(f"找不到成员：{value}", retryable=False) from exc
        except Exception as exc:  # noqa: BLE001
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
        except BaseException:  # noqa: BLE001 - 验证器故障按「未触发验证」处理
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
                await self._verify_after_join(client, chat, auto_verify=auto_verify, timeout=verify_timeout)
            return chat, not already

        entity = await self._resolve_send_target(session, task, account, client, raw)
        public_name = raw.strip().startswith("@") or "t.me/" in raw
        if ensure_membership and public_name and isinstance(entity, tl_types.Channel):
            try:
                chat, _via, already = await self._join_target_for_pipeline(client, raw)
            except TaskFailure:
                # @username 是用户账号或解析不到群：这是私信目标，按原样发
                return entity, False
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

        sent = failed = 0
        failures: list[dict] = []
        for index, raw in enumerate(targets):
            try:
                entity = await self._resolve_member_entity(client, raw, session=session, account=account)
                await self._campaign_send_one(
                    session, task, account, client, entity, text, material=material
                )
                sent += 1
                await self._report_progress(
                    session, task, stage="sending",
                    detail=f"已发 {sent}/{len(targets)}：{raw}",
                    sent=sent, total=len(targets),
                )
            except TaskFailure as exc:
                failed += 1
                failures.append({"target": raw, "error": exc.error})
            except Exception as exc:  # noqa: BLE001 - 单个目标失败不中断整批
                failed += 1
                failures.append({"target": raw, "error": describe_exception(exc)})
                # 号本身出问题（PeerFlood / 冻结）就地写回状态，别让界面继续显示「正常」
                await self._note_account_status(session, account, exc)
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
        entity = await self._resolve_group_entity(session, task, payload, client)
        rng = self._campaign_rng(task, payload)
        text = self._campaign_text(payload, rng)
        material = await self._payload_material(session, payload)
        try:
            await self._campaign_send_one(session, task, account, client, entity, text, material=material)
        except Exception as exc:  # noqa: BLE001
            await self._apply_status(session, account, exc)
            raise self._failure(exc, "群发失败") from exc
        return {"tg_chat_id": getattr(entity, "id", None)}

    # ---------------- 素材群发 ----------------

    async def _material_send(self, session: Any, task: Task, account: Optional[TgAccount]) -> dict:
        """素材群发：按素材库内容发给指定群或逐个私信目标。"""
        assert account is not None
        self._ensure_sendable(account)
        await self._throttle_gate(account, task)
        payload = dict(task.payload or {})
        material_id = payload.get("material_id")
        if not material_id:
            raise TaskFailure("素材群发任务缺少 material_id", retryable=False)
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
        ensure_membership = bool(payload.get("ensure_membership"))
        auto_verify = bool(payload.get("auto_verify", True))
        verify_timeout = float(payload.get("verify_timeout") or 150)
        join_min = self._interval_of(payload, "join_min_interval", 20.0)
        join_max = self._interval_of(payload, "join_max_interval", 60.0)

        min_interval = self._interval_of(payload, "min_interval", 3.0)
        max_interval = self._interval_of(payload, "max_interval", 8.0)
        caption = naturalize(material.text, rng) if (material.text and payload.get("naturalize")) else (material.text or "")
        sent = failed = 0
        failures: list[dict] = []
        # 每个目标一条结果（含消息直链），批次进度展开就能看到逐目标链接
        results: list[dict] = []
        # 逐个目标「解析 / 补群 → 发送」：单个目标打不开不再连坐整条任务
        for index, raw in enumerate(raw_targets):
            joined_now = False
            entity: Any = None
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
                if material.kind == MaterialKind.text:
                    body = str(material.text or "").strip()
                    if not body:
                        raise TaskFailure("文字素材内容为空", retryable=False)
                    sent_msg = await self._campaign_send_one(session, task, account, client, entity, body)
                else:
                    path = self._material_path(material)
                    kwargs = {"caption": caption or None}
                    if material.kind == MaterialKind.document:
                        kwargs["force_document"] = True
                    sent_msg = await client.send_file(entity, path, **kwargs)
                    await self._record_campaign_sent(
                        session,
                        task,
                        account,
                        entity,
                        caption or f"[{MATERIAL_KIND_LABELS.get(material.kind.value, material.kind.value)}]",
                        sent_msg,
                    )
                sent += 1
                link = _message_link(entity, sent_msg)
                # 飞书回传只认「有直链的成功发送」；未配置或写入失败都只记日志，继续发
                pushed = (
                    await feishu_bitable.push_material_sent(
                        link=link,
                        sent_at=getattr(sent_msg, "date", None),
                        trace=str(material.name or "").strip() or f"#{str(material.id)[:8]}",
                    )
                    if link
                    else False
                )
                results.append({"target": raw, "sent": True, "link": link, "feishu": pushed})
                await self._report_progress(
                    session, task, stage="sending",
                    detail=f"已发 {sent}/{len(raw_targets)}", sent=sent, total=len(raw_targets),
                    results=results[-50:],
                )
            except Exception as exc:  # noqa: BLE001
                failed += 1
                error = describe_exception(exc)
                failures.append({"target": raw, "error": error})
                results.append({"target": raw, "sent": False, "error": error})
                await self._note_account_status(session, account, exc)
                await self._mark_target_unreachable(session, account, raw, entity, exc)
            if index < len(raw_targets) - 1:
                # 刚补过群的任务按加群间隔放慢，别在一分钟内连进好几个群
                if joined_now:
                    await sleep_human(join_min, join_max, rng)
                else:
                    await sleep_human(min_interval, max_interval, rng)

        if sent == 0 and failed:
            raise TaskFailure(f"素材群发全部失败，首错：{failures[0]['error']}", retryable=False)
        return {
            "material_id": str(material.id),
            "kind": material.kind.value,
            "sent": sent,
            "failed": failed,
            "results": results[:100],
            "failures": failures[:20],
        }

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

    async def _mark_target_unreachable(
        self, session: Any, account: TgAccount, target: str, entity: Any, exc: BaseException
    ) -> None:
        """发送失败说明「这个号在这个群发不了」时，把会话标成不可发言（can_send=False）。

        只认会话级错误：被禁言 / 已被移出 / 群变私有。账号级错误（PeerFlood、全局限制）
        不该连累某个具体的群。标下来之后，覆盖预览和轮询分配就不会再把这个群派给这个号，
        少一次必败的尝试；真正重新同步会话时这个值会被刷回来。
        """
        text = describe_exception(exc)
        if not any(
            hint in text
            for hint in ("ChatWriteForbiddenError", "UserNotParticipantError", "ChannelPrivateError", "没有在该会话发言的权限")
        ):
            return
        raw = (target or "").strip()
        chat_id = getattr(entity, "id", None) if entity is not None else None
        if chat_id:
            clause = Dialog.tg_chat_id == int(chat_id)
        elif raw.startswith("@"):
            clause = Dialog.username == raw.lstrip("@")
        elif raw.lstrip("-").isdigit():
            clause = Dialog.tg_chat_id == int(raw)
        else:
            return
        try:
            await session.execute(
                update(Dialog).where(clause, Dialog.account_id == account.id).values(can_send=False)
            )
        except Exception as exc2:  # noqa: BLE001 - 回写失败不该把发送失败变成任务异常
            self.log.warning(
                "回写会话可发言状态失败",
                extra={
                    "worker_id": self.worker.worker_id,
                    "account_id": str(account.id),
                    "target": raw,
                    "error": str(exc2)[:200],
                },
            )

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

        joined = already = 0
        results: list[dict] = []
        for index, target in enumerate(raw_targets):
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
                await self._report_progress(
                    session, task, stage="joining",
                    detail=f"已加入 {joined}/{len(raw_targets)}：{target}",
                    joined=joined, total=len(raw_targets),
                )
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
            except Exception as exc:  # noqa: BLE001 - FloodWait 等交给调用方决定重试
                await self._apply_status(session, account, exc)
                results.append({"target": target, "joined": False, "error": describe_exception(exc)})
                if joined == 0 and len(results) == len(raw_targets):
                    raise self._failure(exc, "加群失败") from exc
            if index < len(raw_targets) - 1:
                # 连着进群之间留出间隔：短时间连续加入是最容易被判异常的动作之一
                await sleep_human(min_interval, max_interval, rng)

        if joined == 0 and already == 0 and results:
            first_error = next((item.get("error") for item in results if item.get("error")), "未知原因")
            raise TaskFailure(f"加群全部失败，首错：{first_error}", retryable=False)

        # 加群后自动过验证：佩奇走 Cap、NuoMi 走 Turnstile，通道不同但都交给真 Chrome 打开。
        # 之所以挂在加群流程里同步做：验证链接寿命很短（佩奇 300s、NuoMi 60s），事后补来不及。
        verified = failed_verify = 0
        if joined > 0 and payload.get("auto_verify", True):
            verifier = GroupVerifier(client)
            for item in results:
                if not item.get("joined"):
                    continue
                try:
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
                except BaseException as exc:  # noqa: BLE001 - 单个群验证出问题不该拖垮整批
                    item["verify_error"] = f"{type(exc).__name__}: {str(exc)[:120]}"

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
        joined = already = sent = pending = skipped = 0
        results: list[dict] = []

        cancelled = False
        for index, target in enumerate(targets):
            # 批次被页面终止：在下一组动作前收尾，不再加群 / 发言
            if await is_batch_cancelled(payload.get("batch_id")):
                cancelled = True
                break
            if target in done:
                continue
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
                done.add(target)
                results.append(item)
                continue
            except (InviteHashExpiredError, InviteHashInvalidError, ValueError) as exc:
                item["error"] = describe_exception(exc)
                done.add(target)
                results.append(item)
                continue
            except Exception as exc:  # noqa: BLE001 - FloodWait 等交给上层判定重试
                await self._apply_status(session, account, exc)
                item["error"] = describe_exception(exc)
                results.append(item)
                continue

            if chat is None:
                try:
                    chat = await resolve_chat_entity(client, target, session=session)
                except Exception as exc:  # noqa: BLE001
                    item["error"] = f"加群后解析不到会话实体：{describe_exception(exc)}"
                    results.append(item)
                    continue

            # 自动过入群验证：没通过就不发，避免发出去也是白费
            if auto_verify and not item.get("already"):
                try:
                    outcome = await GroupVerifier(client).handle(chat, timeout=verify_timeout)
                    item["verify"] = outcome
                    if outcome.get("attempted") and not outcome.get("passed"):
                        skipped += 1
                        item["error"] = "入群验证未通过，已跳过发送"
                        done.add(target)
                        results.append(item)
                        continue
                except BaseException as exc:  # noqa: BLE001 - 验证器故障不拖垮整批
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
                await self._apply_status(session, account, exc)
                item["error"] = describe_exception(exc)
            results.append(item)
            await self._report_progress(
                session, task, stage="sending",
                detail=f"已发 {sent} 条 · 最新：{target}",
                joined=joined + already, sent=sent, total=len(targets), done_targets=sorted(done),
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
        left = failed = skipped = 0
        results: list[dict] = []
        for index, target in enumerate(raw_targets):
            try:
                entity = await resolve_entity(client, target)
            except ValueError:  # noqa: BLE001 - 找不到的群单独记，不拖垮整批
                # 解析不到这个群，常见原因就是「本来就不在里面」——退群目标其实已达成，
                # 记成跳过而不是失败，否则整批任务会顶着一个没意义的错误收尾
                skipped += 1
                results.append(
                    {"target": target, "left": False, "skipped": True, "detail": "本来就不在该群（无需退出）"}
                )
                continue
            except Exception as exc:  # noqa: BLE001
                failed += 1
                results.append({"target": target, "left": False, "error": describe_exception(exc)})
                await self._note_account_status(session, account, exc)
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
            except Exception as exc:  # noqa: BLE001 - 单个群失败继续下一个
                failed += 1
                results.append({"target": target, "left": False, "error": describe_exception(exc)})
                await self._note_account_status(session, account, exc)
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
            raise TaskFailure(f"群打不开（{group_raw}）：{describe_exception(exc)}", retryable=is_network_error(exc)) from exc

        added = already = 0
        failures: list[dict] = []
        is_channel = isinstance(group, (tl_types.Channel, tl_types.ChannelForbidden))
        for raw in members:
            try:
                user = await client.get_entity(raw)
                input_user = utils.get_input_user(user)
                if input_user is None:
                    failures.append({"member": raw, "error": "无法解析成员身份"})
                    continue
                if is_channel:
                    await client(functions.channels.InviteToChannelRequest(channel=group, users=[input_user]))
                else:
                    await client(functions.messages.AddChatUserRequest(
                        chat_id=int(group.id), user_id=input_user, fwd_limit=0
                    ))
                added += 1
                await self._throttle_record(account, task, cost=1)
            except UserAlreadyParticipantError:
                already += 1
            except (UserNotMutualContactError, ChatAdminRequiredError) as exc:
                failures.append({"member": raw, "error": describe_exception(exc)})
            except Exception as exc:  # noqa: BLE001
                failures.append({"member": raw, "error": describe_exception(exc)})
                await self._note_account_status(session, account, exc)
        if added == 0 and failures and not already:
            raise TaskFailure(f"强拉全部失败，首错：{failures[0]['error']}", retryable=False)
        return {"added": added, "already_in_group": already, "failed": len(failures), "failures": failures[:20]}

    # ---------------- 吵群 / 拟人发言 ----------------

    async def _task_still_running(self, session: Any, task_id: uuid.UUID) -> bool:
        """循环任务每轮检查：被页面取消（或其它状态变化）就收手。"""
        from sqlalchemy import func, select

        status_value = await session.scalar(select(Task.status).where(Task.id == task_id))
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
        rng = self._campaign_rng(task, payload)
        sent = cancelled = 0
        for round_no in range(1, rounds + 1):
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
                    except Exception:  # noqa: BLE001 - 拿不到最近消息就不回复
                        reply_to = None
                await self._campaign_send_one(session, task, account, client, entity, text, reply_to=reply_to)
                sent += 1
                await self._publish_task_event(task, ok=True, detail=f"第 {round_no}/{rounds} 轮已发出")
            except Exception as exc:  # noqa: BLE001
                wait = flood_wait_seconds(exc)
                if wait:
                    await note_flood(account, wait)
                    self.log.warning(
                        "循环发言被限流，等待后继续",
                        extra={
                            "worker_id": self.worker.worker_id,
                            "account_id": str(account.id),
                            "task_id": str(task.id),
                            "wait": wait,
                        },
                    )
                    await asyncio.sleep(wait + 1)
                else:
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
        entity = await self._resolve_group_entity(session, task, payload, client)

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
        entity = await self._resolve_group_entity(session, task, payload, client)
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
