"""触达中心：批量私信 / 群发 / 素材群发 / 加群 / 退群 / 强拉进群 / 批量改资料 / 吵群 / 拟人发言。

架构：每次提交生成一个 `batch_id`（UUID），按「一个号一条任务」写 tasks 表，
Worker 按租约认领执行；`GET /campaigns/batches` 按 batch_id 聚合进度。
提交即返回逐账号回执（复用 BulkResultResponse），执行结果在任务中心 / 批次详情看。

安全与节奏：
- 账号选择器复用 BulkScopeRequest：operator 的 all 只覆盖分配给他的号，点名越权 403；
- 相邻两个号的首发时间按 campaign_stagger_seconds 错开，避免一批号同时在线；
- 吵群 / 拟人的轮数与间隔在 schema 层就按配置上限校验。
"""

from __future__ import annotations

import logging
import math
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_session, is_admin, require_admin, visible_account_ids
from app.api.routers.accounts_bulk import scope_clause
from app.api.routers import enum_value, publish_task_safely
from app.api.routers.accounts_bulk import _resolve_accounts
from app.api.routers.tasks import CANCELLABLE_STATUSES
from app.config import settings
from app.core.audit import write_audit
from app.core.batches import mark_batch_cancelled
from app.core.tasks import cancel_task, enqueue_task
from app.models import (
    TASK_STATUS_LABELS,
    TASK_TYPE_LABELS,
    CampaignSchedule,
    Dialog,
    DialogChannel,
    DialogKind,
    GroupProfile,
    Material,
    Task,
    TaskStatus,
    TaskType,
    TgAccount,
    User,
    AccountStatus,
    Bot,
)
from app.schemas import (
    BulkAccountResult,
    BulkPmRequest,
    BulkResultResponse,
    CampaignBatchItem,
    CampaignBatchListResponse,
    CampaignBatchOut,
    ForceAddRequest,
    GroupBroadcastRequest,
    JoinAndSendRequest,
    JoinGroupRequest,
    JoinMissingRequest,
    LeaveGroupRequest,
    MaterialCoverageOut,
    MaterialCoverageRequest,
    MaterialSendRequest,
    PersonaRequest,
    ProfileBulkRequest,
    StormRequest,
)
from app.schemas.campaign import (
    SCHEDULE_ACTION_LABELS,
    GenerateTextsRequest,
    ScheduleCreateRequest,
    ScheduleOut,
    ScheduleUpdateRequest,
)
from app.services.campaign_scheduler import fire_schedule, initial_next_run, next_daily_run, normalize_run_at
from app.services.feishu_daily_summary import (
    generate_daily_summary,
    is_sent_for_date,
    resolve_webhook_url,
    send_daily_summary,
)
from app.services.feishu_webhook import notify_batch_complete
from app.services.material_pick import MaterialNotFound, resolve_material

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/campaigns", tags=["campaigns"])


def _now() -> datetime:
    return datetime.now(tz=timezone.utc)


def _item(account: TgAccount, ok: bool = True, message: str = "", task_id: Optional[uuid.UUID] = None) -> BulkAccountResult:
    return BulkAccountResult(
        account_id=account.id,
        account_label=account.phone_masked or str(account.id)[:8],
        ok=ok,
        message=message,
        task_id=task_id,
    )


def _split_round_robin(targets: list[str], index: int, count: int) -> list[str]:
    """把目标按账号轮询切分：`round_robin` 模式下每个目标只交给一个号。

    比「每个号都把全部目标发一遍」更像真人分头干活，也避免同一个目标被多个号连续打扰。
    """
    if count <= 1 or not targets:
        return list(targets)
    step = max(1, count)
    return [target for position, target in enumerate(targets) if position % step == index]


def _plan_join_send_tasks(
    accounts: List[TgAccount],
    targets: List[str],
    *,
    groups_per_account: int,
    accounts_per_wave: int,
    dispatch: str,
) -> List[dict]:
    """把群链接切成任务，并决定每个任务交给哪个号、属于第几轮。

    - `round_robin`（默认）：一个群只交给一个号。没填 `groups_per_account` 时按账号数
      均分（1000 群 / 100 号 = 每号 10 个），所以「只填账号不填每号群数」也会轮训；
    - `each`：每个号都把全部群跑一遍（复制发送），群块仍按 `groups_per_account` 切。

    旧实现在 `groups_per_account=0` 时只切出一个群块，于是整批只派给 `accounts[0]`
    ——这就是「选了很多号却只有一个号在发」的原因。
    """
    if not accounts or not targets:
        return []
    if dispatch == "each":
        per_task = groups_per_account or len(targets)
        chunks = [targets[i : i + per_task] for i in range(0, len(targets), per_task)]
        wave_size = max(1, accounts_per_wave or len(accounts))
        wave_total = max(1, math.ceil(len(chunks) / wave_size))
        plan: List[dict] = []
        for chunk_index, chunk in enumerate(chunks):
            for account_index in range(len(accounts)):
                plan.append(
                    {
                        "account_index": account_index,
                        "targets": chunk,
                        "chunk_index": chunk_index,
                        "chunk_total": len(chunks),
                        "wave_index": chunk_index // wave_size,
                        "wave_total": wave_total,
                    }
                )
        return plan

    per_task = groups_per_account or max(1, math.ceil(len(targets) / len(accounts)))
    chunks = [targets[i : i + per_task] for i in range(0, len(targets), per_task)]
    wave_size = max(1, accounts_per_wave or len(accounts))
    wave_total = max(1, math.ceil(len(chunks) / wave_size))
    return [
        {
            "account_index": chunk_index % len(accounts),
            "targets": chunk,
            "chunk_index": chunk_index,
            "chunk_total": len(chunks),
            "wave_index": chunk_index // wave_size,
            "wave_total": wave_total,
        }
        for chunk_index, chunk in enumerate(chunks)
    ]


async def _ensure_material(session: AsyncSession, material_id) -> None:
    """带素材的批量动作：入队前就把「素材不存在」拦掉，别等 Worker 跑起来才报错。"""
    if not material_id:
        return
    material = await session.get(Material, material_id)
    if material is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="素材不存在（可能已被删除）")


#: 自动补号：默认补到多少个号（目标本身有限，补太多没意义）
AUTO_SUPPLY_DEFAULT = 10
#: 补号上限：一次最多用多少个号承担一批目标，避免把号池全拉起来
AUTO_SUPPLY_MAX = 50


async def _auto_supply_accounts(
    session: AsyncSession, user: User, accounts: List[TgAccount], *, need: int
) -> List[TgAccount]:
    """号不够时从号池补位：只挑**状态正常、有会话、且不在现有列表里**的号。

    补进来的号同样受节流与每日配额约束（执行侧门禁对每个号独立生效），
    所以「补号」只是让任务跑得更快，不会让某个号超发。
    """
    target = max(1, min(int(need), AUTO_SUPPLY_MAX))
    if len(accounts) >= target:
        return accounts
    existing = {item.id for item in accounts}
    conditions = [
        TgAccount.status == AccountStatus.healthy,
        TgAccount.session_enc.is_not(None),
    ]
    if existing:
        conditions.append(TgAccount.id.notin_(existing))
    visible = await visible_account_ids(session, user)
    clause = scope_clause(TgAccount.id, visible)
    if clause is not None:
        conditions.append(clause)
    extra = list(
        (
            await session.scalars(
                select(TgAccount)
                .where(*conditions)
                .order_by(TgAccount.last_heartbeat.desc().nulls_last(), TgAccount.created_at)
                .limit(target - len(accounts))
            )
        ).all()
    )
    if extra:
        logger.info("自动补号：补入 %s 个可用号承担本批目标", len(extra))
    return accounts + extra

async def _split_by_quota(
    accounts: List[TgAccount], task_type: TaskType
) -> tuple[List[TgAccount], List[TgAccount], int]:
    """按今日剩余额度分两拨：够的本轮派活，不够的当场跳出来。

    额度是「每号每天多少次动作」，一次动作的成本见 action_cost（群发一条 = 3 点）。
    不预检的话，任务派下去只会被节流拦下、推到第二天早上——页面上就是一排
    「待执行」干等 8 小时，看着跟卡死一样。
    """
    from app.redis_client import get_redis
    from app.services.throttle import action_cost, throttle_state

    cost = max(1, action_cost(task_type.value))
    redis = get_redis()
    ready: List[TgAccount] = []
    out_of_quota: List[TgAccount] = []
    for account in accounts:
        try:
            state = await throttle_state(redis, account)
            limit = int(state.get("daily_limit") or 0)
            if limit <= 0:  # 每日额度已关闭（throttle.DAILY_QUOTA_ENABLED=False）→ 不限，直接放行
                ready.append(account)
                continue
            remaining = max(0, limit - int(state.get("used_today") or 0))
        except Exception:  # noqa: BLE001 - 读不到额度就当它够用，别把活卡在入口
            remaining = cost
        (ready if remaining >= cost else out_of_quota).append(account)
    return ready, out_of_quota, cost


def _target_clause(target: str) -> Optional[Any]:
    """目标群 → dialogs 查询条件：支持 @username、-100xxx、dialog_id 三种写法。

    返回 None 表示认不出这个目标（例如邀请链接、手机号），调用方按「未知」处理。
    """
    raw = (target or "").strip()
    if not raw:
        return None
    if raw.startswith("@"):
        return Dialog.username == raw.lstrip("@")
    if raw.lstrip("-").isdigit():
        return Dialog.tg_chat_id == int(raw)
    try:
        return Dialog.id == uuid.UUID(raw)
    except ValueError:
        return None


def _can_join_target(target: str) -> bool:
    """这个目标能不能靠「加群」补上：邀请链接或公开 @用户名可以，纯数字群 ID 不行。"""
    raw = (target or "").strip()
    if not raw:
        return False
    if raw.lstrip("-").isdigit():
        return False
    return raw.startswith("@") or "t.me/" in raw or "joinchat" in raw or raw.startswith("+")


async def _accounts_in_target_chat(
    session: AsyncSession, accounts: List[TgAccount], target: str, *, sendable_only: bool = True
) -> List[TgAccount]:
    """只留下「这个号确实在那个群里」的账号。

    群发到不在的群只会换一次「无法向该会话发消息」的失败：白占队列、还多挨一次限流。
    依据是系统已经同步下来的会话列表（dialogs）——@username、-100xxx、dialog_id 三种写法都能对上。
    `sendable_only` 默认只算「能发言」的会话：被禁言、频道里没发言权的号发不出去，
    不该占轮询名额；加群任务要的是「在不在」而不是「能不能说」，那边传 False。
    """
    clause = _target_clause(target)
    if clause is None or not accounts:
        return accounts
    query = select(Dialog.account_id).where(clause, Dialog.account_id.in_([a.id for a in accounts]))
    if sendable_only:
        query = query.where(Dialog.can_send.is_(True))
    rows = await session.scalars(query)
    members = {row for row in rows if row is not None}
    return [account for account in accounts if account.id in members]


async def _assign_targets_for_round_robin(
    session: AsyncSession, accounts: List[TgAccount], targets: List[str], *, ensure_membership: bool
) -> tuple[Dict[uuid.UUID, List[str]], List[str]]:
    """轮询模式下按「谁在这个群里」分配目标，而不是盲切。

    规则（智能补）：
    - 群里已有账号在，就分给其中当前任务最少的那个号，保证负载均衡；
    - 一个在群账号都没有时，开关打开且目标能加群（邀请链接 / 公开 @用户名），
      派给当前任务最少的号，Worker 到点会先加群再发；
    - 否则这个群跳过并回报，不派必败的任务。

    返回 (每个号分到的目标, 被跳过的目标列表)。
    """
    load = {account.id: 0 for account in accounts}
    assigned: Dict[uuid.UUID, List[str]] = {account.id: [] for account in accounts}
    skipped: List[str] = []
    for target in targets:
        members = await _accounts_in_target_chat(session, accounts, target)
        if members:
            owner = min(members, key=lambda account: load[account.id])
        elif ensure_membership and _can_join_target(target):
            owner = min(accounts, key=lambda account: load[account.id])
        else:
            skipped.append(target)
            continue
        assigned[owner.id].append(target)
        load[owner.id] += 1
    return assigned, skipped


def _merge_results(
    merged: Optional[BulkResultResponse], incoming: BulkResultResponse, group: str
) -> BulkResultResponse:
    """多目标群的提交结果合并成一份：任务 id 与逐账号回执都拼起来。"""
    if merged is None:
        merged = incoming.model_copy(deep=True)
        merged.message = f"[{group}] {incoming.message}"
        return merged
    merged.ok = merged.ok and incoming.ok
    merged.requested += incoming.requested
    merged.succeeded += incoming.succeeded
    merged.failed += incoming.failed
    merged.skipped += incoming.skipped
    merged.truncated = merged.truncated or incoming.truncated
    merged.task_ids = list(merged.task_ids or []) + list(incoming.task_ids or [])
    merged.items = list(merged.items or []) + list(incoming.items or [])
    merged.message = f"{merged.message}；[{group}] {incoming.message}"
    return merged


async def _submit_campaign(
    *,
    action: str,    task_type: TaskType,
    payload_scope,
    params: dict,
    session: AsyncSession,
    user: User,
    per_account: Optional[Callable[[TgAccount, int, int], dict]] = None,
    planner: Optional[Callable[[List[TgAccount]], Awaitable[tuple[Dict[uuid.UUID, List[str]], List[str]]]]] = None,
    priority: int = 80,
    account_filter: Optional[Callable[[List[TgAccount]], Any]] = None,
    account_filter_empty_detail: str = (
        "选中的号都不在目标群里：群发只发给群成员——先在「会话」里同步这些号的群列表，或关掉「只发给群成员」开关"
    ),
    usable_only: bool = True,
) -> BulkResultResponse:
    """公共提交流程：解析账号范围 → 生成 batch_id → 每号一条任务（错峰入队）→ 审计 + 回执。

    `usable_only=False` 用于**只读**动作（关键词找群等）：冻结号仍能连接、读取和搜索，
    只有写操作会被 Telegram 拒绝，不应在这里被过滤掉。
    """
    accounts, scope, truncated = await _resolve_accounts(session, user, payload_scope, usable_only=usable_only)
    if account_filter is not None:
        # 动作专属的二次筛选（群发用「这个号在不在目标群」，找群用「已登录且持有租约」）
        before = len(accounts)
        accounts = await account_filter(accounts)
        if before and not accounts:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=account_filter_empty_detail,
            )
    # 无号自动补号：勾了这项、而可用的号不够承担这批目标时，自动从号池里补状态正常的号。
    # 运营不用手动一个个挑——号源少了任务会变慢，这个开关让系统自己把坑填上。
    if getattr(payload_scope, "auto_supply", False):
        wanted = int(getattr(payload_scope, "auto_supply_target", 0) or 0) or AUTO_SUPPLY_DEFAULT
        accounts = await _auto_supply_accounts(session, user, accounts, need=wanted)
    if not accounts:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="没有匹配到账号：请先勾选账号，或用 all / group:<分组ID> 指定范围",
        )
    batch_id = uuid.uuid4()
    items: List[BulkAccountResult] = []
    task_ids: List[uuid.UUID] = []
    #: 轮询切片分不到目标的号（目标数少于账号数），单独计数，别混进「额度不足」
    target_skipped = 0

    # 额度预检：今日额度不够的号当场标出来，不派下去干等到明天
    accounts, out_of_quota, quota_cost = await _split_by_quota(accounts, task_type)
    for account in out_of_quota:
        items.append(
            _item(account, message=f"今日额度不足（这次动作需要 {quota_cost} 点），额度明天自动恢复")
        )
    if not accounts:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"选中的号今日额度都不够（这次动作需要 {quota_cost} 点）："
                "可以等明天额度自动恢复，或在「账号 → 设置发送节流」里调大每日上限"
            ),
        )

    stagger = max(0.0, float(settings.campaign_stagger_seconds))
    # 目标 → 账号的分配方案（轮询按成员资格分），在额度过滤之后算，只算一次
    planned: Optional[Dict[uuid.UUID, List[str]]] = None
    skipped_targets: List[str] = []
    if planner is not None:
        planned, skipped_targets = await planner(accounts)
        if not any(planned.values()):
            sample = "、".join(skipped_targets[:3])
            more = f" 等 {len(skipped_targets)} 个" if len(skipped_targets) > 3 else ""
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"这些群在会话缓存里都没有可发言的账号（{sample}{more}）："
                    "先在「会话」里同步这些号的群列表；私有群请用邀请链接，并打开「不在群的号先加群再发」"
                ),
            )
    for index, account in enumerate(accounts):
        payload = {
            **params,
            "batch_id": str(batch_id),
            "account_index": index,
            "account_count": len(accounts),
        }
        extra: dict = {}
        if planned is not None:
            extra = {"targets": planned.get(account.id, [])}
        elif per_account is not None:
            # 第 3 个参数是账号总数：轮询切分需要它才能算出「这个号该拿哪些目标」
            extra = per_account(account, index, len(accounts))
        if extra:
            # 目标数少于账号数时，轮询切片会出现空列表。发给它只会变成一条必然失败的
            # 「缺少目标」任务，直接跳过并如实回执（有 target_group 的动作不受影响）。
            if "targets" in extra and not extra["targets"] and not params.get("target_group"):
                target_skipped += 1
                items.append(_item(account, message="轮询分配后没有目标，已跳过"))
                continue
            payload.update(extra)
        try:
            task = await enqueue_task(
                session,
                type=task_type,
                account_id=account.id,
                payload=payload,
                created_by=user.id,
                priority=priority,
                run_after=_now() + timedelta(seconds=stagger * index),
            )
            task_ids.append(task.id)
            items.append(_item(account, message=f"已排队（{TASK_TYPE_LABELS.get(task_type.value, task_type.value)}）", task_id=task.id))
        except Exception as exc:  # noqa: BLE001 - 单个号入队失败不影响整批
            logger.warning("批量运营入队失败 action=%s account_id=%s: %s", action, account.id, exc)
            items.append(_item(account, ok=False, message=f"入队失败：{exc}"))

    await write_audit(
        session,
        action=action,
        user_id=user.id,
        target_type="campaign_batch",
        target_id=str(batch_id),
        detail={
            "batch_id": str(batch_id),
            "scope": scope,
            "task_type": task_type.value,
            "count": len(items),
            "truncated": truncated,
        },
    )
    await session.commit()
    await publish_task_safely(
        {"task_id": None, "type": task_type.value, "ok": True, "detail": f"批次 {batch_id} 已排队 {len(task_ids)} 个号"}
    )
    succeeded = sum(1 for item in items if item.ok and item.task_id)
    quota_skipped = sum(1 for item in items if item.ok and not item.task_id) - target_skipped
    failed = sum(1 for item in items if not item.ok)
    logger.info(
        "批量运营提交 action=%s batch=%s 成功=%s 额度跳过=%s 无目标跳过=%s 失败=%s by=%s",
        action,
        batch_id,
        succeeded,
        quota_skipped,
        target_skipped,
        failed,
        user.username,
    )
    return BulkResultResponse(
        ok=failed == 0,
        action=action,
        message=(
            f"批次 {batch_id}：已排队 {succeeded} 个号"
            + (f"，{quota_skipped} 个号今日额度不足、已跳过" if quota_skipped else "")
            + (f"，{target_skipped} 个号轮询后没有目标、已跳过" if target_skipped else "")
            + (f"，{len(skipped_targets)} 个群没有在群账号、已跳过" if skipped_targets else "")
            + (f"，失败 {failed} 个" if failed else "")
        ),
        requested=len(accounts) + len(out_of_quota),
        succeeded=succeeded,
        failed=failed,
        skipped=quota_skipped + target_skipped,
        truncated=truncated,
        batch_id=batch_id,
        task_ids=task_ids,
        items=items,
    )


# ---------------- 批量私信 ----------------

@router.post("/bulk-pm", response_model=BulkResultResponse, summary="批量私信：一批号各向目标逐个发消息")
async def bulk_pm(
    payload: BulkPmRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> BulkResultResponse:
    # 多通道分流：选「用 Bot 发送」时不走账号，直接派 Bot 任务。
    # Bot 不受账号冻结 / 每日配额 / 设备指纹影响，代价是只能发给**和它交互过**的用户。
    if payload.via_bot:
        if payload.bot_id is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="用 Bot 发送时必须选择 bot_id")
        bot = await session.get(Bot, payload.bot_id)
        if bot is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bot 不存在")
        text = (payload.text or "").strip() or (payload.texts[0] if payload.texts else "")
        if not text:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="用 Bot 发送同样需要文本或文本池")
        task = await enqueue_task(
            session,
            type=TaskType.bot_broadcast,
            bot_id=bot.id,
            payload={"targets": payload.targets, "text": text, "source": "bulk_pm_via_bot"},
            created_by=user.id,
            priority=70,
        )
        await write_audit(
            session,
            action="campaign.bulk_pm_via_bot",
            user_id=user.id,
            target_type="bot",
            target_id=str(bot.id),
            detail={"targets": len(payload.targets)},
        )
        await session.commit()
        return BulkResultResponse(
            ok=True,
            action="bulk_pm_via_bot",
            message=(
                f"已排队：用 @{bot.bot_username or bot.name} 给 {len(payload.targets)} 个目标发私信。"
                "注意 Bot 只能给与它交互过的用户发消息，陌生人会失败（Telegram 限制）。"
            ),
            requested=len(payload.targets),
            succeeded=1,
            failed=0,
            skipped=0,
            truncated=False,
            task_ids=[task.id],
            items=[],
        )
    params = {
        "targets": payload.targets,
        "texts": payload.texts,
        "text": payload.text,
        "naturalize": payload.naturalize,
        "min_interval": payload.min_interval,
        "max_interval": payload.max_interval,
        # 可选附带素材：文本作为配文一起发
        "material_id": str(payload.material_id) if payload.material_id else None,
        # 内容形态：富文本 / 转发（可隐藏来源）/ 名片
        "parse_mode": payload.parse_mode,
        "forward_from_chat_id": payload.forward_from_chat_id,
        "forward_from_message_id": payload.forward_from_message_id,
        "drop_author": payload.drop_author,
        "contact_phone": payload.contact_phone,
        "contact_first_name": payload.contact_first_name,
        "contact_last_name": payload.contact_last_name,
        "auto_handoff": payload.auto_handoff,
        "send_window": (payload.send_window or "").strip(),
    }
    await _ensure_material(session, payload.material_id)
    round_robin = payload.dispatch == "round_robin"
    return await _submit_campaign(
        action="campaign.bulk_pm",
        task_type=TaskType.bulk_pm,
        payload_scope=payload,
        params={**params, "dispatch": payload.dispatch},
        session=session,
        user=user,
        # 轮询模式：目标切片后每个号只跑自己那份，多号并行分摊
        per_account=(
            (lambda account, index, total: {"targets": _split_round_robin(payload.targets, index, total)})
            if round_robin
            else None
        ),
    )


# ---------------- 群发 ----------------

@router.post("/group-broadcast", response_model=BulkResultResponse, summary="批量群发：一批号各向指定群发一条")
async def group_broadcast(
    payload: GroupBroadcastRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> BulkResultResponse:
    await _ensure_material(session, payload.material_id)
    params = {
        "target_group": payload.target_group.strip(),
        "texts": payload.texts,
        "text": payload.text,
        "naturalize": payload.naturalize,
        "material_id": str(payload.material_id) if payload.material_id else None,
        "parse_mode": payload.parse_mode,
        "forward_from_chat_id": payload.forward_from_chat_id,
        "forward_from_message_id": payload.forward_from_message_id,
        "drop_author": payload.drop_author,
        "ignore_active_hours": payload.ignore_active_hours,
        "auto_handoff": payload.auto_handoff,
        "send_window": (payload.send_window or "").strip(),
    }
    # 目标群：单个（target_group）或多选（target_groups）。多选时按「一个群一批」逐个提交，
    # 每个群都只派给「确实在那个群里」的号——各群的在群号本来就不同。
    targets = [str(item).strip() for item in (payload.target_groups or []) if str(item).strip()]
    if not targets:
        single = str(payload.target_group or "").strip()
        if not single:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="至少要选一个目标群：可以从「选择群」里勾，也可以手填 @username / chat_id / dialog_id",
            )
        targets = [single]

    merged: Optional[BulkResultResponse] = None
    for group in targets:
        group_params = {**params, "target_group": group}
        result = await _submit_campaign(
            action="campaign.group_broadcast",
            task_type=TaskType.group_broadcast,
            payload_scope=payload,
            params=group_params,
            session=session,
            user=user,
            account_filter=(
                (lambda accounts, target=group: _accounts_in_target_chat(session, accounts, target))
                if payload.only_members
                else None
            ),
        )
        merged = _merge_results(merged, result, group)
    assert merged is not None
    return merged


@router.post("/material-send", response_model=BulkResultResponse, summary="素材群发：按素材库内容发给指定群或目标")
async def material_send(
    payload: MaterialSendRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> BulkResultResponse:
    # 先验证素材存在（按名成组时确认组里至少有一条），但选中哪一条交给 worker：
    # 每个账号、每个群发送时各自随机，不在提交这一刻定死一条。
    try:
        material = await resolve_material(
            session, material_id=payload.material_id, material_name=payload.material_name
        )
    except MaterialNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    selection = (
        {"material_name": payload.material_name}
        if payload.material_name
        else {"material_id": str(material.id)}
    )
    params = {
        **selection,
        "target_group": payload.target_group.strip() if payload.target_group else None,
        "targets": payload.targets,
        "min_interval": payload.min_interval,
        "max_interval": payload.max_interval,
        # 不在群的号先加群再发：补群参数随任务下发，worker 复用加群群发那套加群与验证逻辑
        "ensure_membership": payload.ensure_membership,
        "auto_verify": payload.auto_verify,
        "verify_timeout": payload.verify_timeout,
        "join_min_interval": payload.join_min_interval,
        "join_max_interval": payload.join_max_interval,
        "auto_handoff": payload.auto_handoff,
        "send_window": (payload.send_window or "").strip(),
    }
    async def _plan_round_robin(accounts: List[TgAccount]) -> tuple[Dict[uuid.UUID, List[str]], List[str]]:
        return await _assign_targets_for_round_robin(
            session,
            accounts,
            list(payload.targets or []),
            ensure_membership=payload.ensure_membership,
        )

    return await _submit_campaign(
        action="campaign.material_send",
        task_type=TaskType.material_send,
        payload_scope=payload,
        params={**params, "dispatch": payload.dispatch},
        session=session,
        user=user,
        # 轮询模式：按「谁在这个群里」分配目标，没人在群的群要么派一个号去补，要么跳过
        planner=(
            _plan_round_robin
            if payload.dispatch == "round_robin" and payload.targets
            else None
        ),
    )


@router.post(
    "/material-send/coverage",
    response_model=MaterialCoverageOut,
    summary="素材群发：预览每个目标群能覆盖到几个账号",
)
async def material_send_coverage(
    payload: MaterialCoverageRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> MaterialCoverageOut:
    """只读预览：按 dialogs 缓存看每个目标群有几个可发言的号。

    提交素材群发前用它确认覆盖，别等任务跑完才发现某个群一个号都不在。
    """
    accounts, _, _ = await _resolve_accounts(session, user, payload, usable_only=True)
    rows: List[dict] = []
    for target in payload.targets:
        members = await _accounts_in_target_chat(session, accounts, target)
        rows.append(
            {
                "target": target,
                "member_count": len(members),
                "total_accounts": len(accounts),
                "joinable": _can_join_target(target),
            }
        )
    return MaterialCoverageOut(total_accounts=len(accounts), targets=rows)


# ---------------- 加群群发（一号一条流水线）/ 退群 / 强拉 ----------------


@router.post(
    "/join-and-send",
    response_model=BulkResultResponse,
    summary="加群群发：逐群「加群 → 过验证 → 发内容」，按轮次控制账号数量",
)
async def join_and_send(
    payload: JoinAndSendRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> BulkResultResponse:
    """把群链接切成「每号每轮 N 个」的小块，再按轮次派给自动挑选的账号。

    与旧版「一个号一条任务、每个号覆盖全部群」的区别：
    - 群链接按 `groups_per_account` 切块，每块一条任务（一个号一轮只处理一块）；
    - 任务按 `accounts_per_wave` 编成轮次，Worker 会等上一轮结束再开下一轮；
    - 账号按健康分优先自动挑选，`max_accounts` 限制最多用多少个号；
    - 终止批次会让正在跑的任务在下一组动作前停下，而不是等它把整批群跑完。
    """
    if payload.material_id is not None:
        material = await session.get(Material, payload.material_id)
        if material is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="素材不存在")
    targets = [str(item).strip() for item in payload.targets if str(item).strip()]
    if not targets:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="targets 不能为空：至少给一个群链接")

    accounts, scope, truncated = await _resolve_accounts(session, user, payload, usable_only=True)
    # 健康分优先；同分时最近有心跳的优先，避免「看起来健康但很久没上线」的号排在前面
    accounts.sort(
        key=lambda item: (
            int(item.health_score or 0),
            item.last_heartbeat.timestamp() if item.last_heartbeat else 0.0,
        ),
        reverse=True,
    )
    if payload.max_accounts > 0:
        accounts = accounts[: payload.max_accounts]
    accounts, out_of_quota, quota_cost = await _split_by_quota(accounts, TaskType.join_and_send)
    if not accounts:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"没有可用账号（今日额度都不够，这次动作需要 {quota_cost} 点），"
                "或所选范围内没有健康 / 限流中的号"
            ),
        )

    plan = _plan_join_send_tasks(
        accounts,
        targets,
        groups_per_account=payload.groups_per_account,
        accounts_per_wave=payload.accounts_per_wave,
        dispatch=payload.dispatch,
    )
    wave_total = plan[0]["wave_total"] if plan else 0
    wave_size = max(1, payload.accounts_per_wave or len(accounts))
    batch_id = uuid.uuid4()

    params = {
        "text": payload.text,
        "texts": payload.texts,
        "naturalize": payload.naturalize,
        "material_id": str(payload.material_id) if payload.material_id else None,
        "parse_mode": payload.parse_mode,
        # 号内节奏：跨群间隔 / 加群到发送的等待 / 加群后固定延迟
        "join_min_interval": payload.join_min_interval,
        "join_max_interval": payload.join_max_interval,
        "send_min_interval": payload.send_min_interval,
        "send_max_interval": payload.send_max_interval,
        "delay_after_join": payload.delay_after_join,
        # 加群后自动过验证（佩奇 Cap / NuoMi Turnstile）；审核制群跳过发送
        "auto_verify": payload.auto_verify,
        "verify_timeout": payload.verify_timeout,
        "ignore_active_hours": payload.ignore_active_hours,
        "dispatch": payload.dispatch,
        "auto_handoff": payload.auto_handoff,
    }
    items: List[BulkAccountResult] = [
        _item(account, message=f"今日额度不足（这次动作需要 {quota_cost} 点），额度明天自动恢复")
        for account in out_of_quota
    ]
    task_ids: List[uuid.UUID] = []
    stagger = max(0.0, float(settings.campaign_stagger_seconds))
    for plan_index, step in enumerate(plan):
        account = accounts[step["account_index"]]
        wave_index = step["wave_index"]
        task_payload = {
            **params,
            "targets": step["targets"],
            "batch_id": str(batch_id),
            "account_index": step["account_index"],
            "account_count": len(accounts),
            "wave_index": wave_index,
            "wave_total": wave_total,
            "chunk_index": step["chunk_index"],
            "chunk_total": step["chunk_total"],
        }
        try:
            task = await enqueue_task(
                session,
                type=TaskType.join_and_send,
                account_id=account.id,
                payload=task_payload,
                created_by=user.id,
                priority=80,
                # 同轮内错峰；轮与轮之间由 Worker 的「等待上一轮」闸门保证
                run_after=_now() + timedelta(seconds=stagger * (plan_index % wave_size)),
            )
            task_ids.append(task.id)
            items.append(
                _item(
                    account,
                    message=f"已排队（第 {wave_index + 1}/{wave_total} 轮 · {len(step['targets'])} 个群）",
                    task_id=task.id,
                )
            )
        except Exception as exc:  # noqa: BLE001 - 单个任务入队失败不影响整批
            logger.warning("加群群发入队失败 account_id=%s: %s", account.id, exc)
            items.append(_item(account, ok=False, message=f"入队失败：{exc}"))

    await write_audit(
        session,
        action="campaign.join_and_send",
        user_id=user.id,
        target_type="campaign_batch",
        target_id=str(batch_id),
        detail={
            "batch_id": str(batch_id),
            "scope": scope,
            "task_type": TaskType.join_and_send.value,
            "targets": len(targets),
            "tasks": len(plan),
            "dispatch": payload.dispatch,
            "wave_total": wave_total,
            "accounts": len(accounts),
            "truncated": truncated,
        },
    )
    await session.commit()
    succeeded = len(task_ids)
    failed = sum(1 for item in items if not item.ok)
    await publish_task_safely(
        {
            "task_id": None,
            "type": TaskType.join_and_send.value,
            "ok": failed == 0,
            "detail": f"批次 {batch_id} 已排队 {succeeded} 个任务（{wave_total} 轮）",
        }
    )
    logger.info(
        "加群群发提交 batch=%s 目标=%s 任务=%s 轮次=%s 账号=%s by=%s",
        batch_id, len(targets), succeeded, wave_total, len(accounts), user.username,
    )
    return BulkResultResponse(
        ok=failed == 0,
        action="campaign.join_and_send",
        message=(
            f"批次 {batch_id}：{len(targets)} 个群切成 {len(plan)} 个任务，"
            f"分 {wave_total} 轮执行（每轮最多 {wave_size} 个号，"
            f"{'轮训：一个群只发一次' if payload.dispatch == 'round_robin' else '重复：每个号都发全部群'}）"
            + ("，仅 1 个可用账号，未发生轮训" if len(accounts) == 1 and len(plan) > 1 else "")
            + (f"，{len(out_of_quota)} 个号今日额度不足、已跳过" if out_of_quota else "")
            + (f"，失败 {failed} 个" if failed else "")
        ),
        requested=len(items),
        succeeded=succeeded,
        failed=failed,
        skipped=len(out_of_quota),
        truncated=truncated,
        batch_id=batch_id,
        task_ids=task_ids,
        items=items,
    )


@router.post("/join-group", response_model=BulkResultResponse, summary="批量加群：邀请链接或公开群")
async def join_group(
    payload: JoinGroupRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> BulkResultResponse:
    targets = payload.targets or []
    round_robin = payload.dispatch == "round_robin"
    return await _submit_campaign(
        action="campaign.join_group",
        task_type=TaskType.join_group,
        payload_scope=payload,
        params={
            "target": targets[0] if targets else "",
            "targets": targets,
            "dispatch": payload.dispatch,
            # 加群后自动过验证（佩奇 Cap / NuoMi Turnstile）
            "auto_verify": payload.auto_verify,
            "verify_timeout": payload.verify_timeout,
            # 用户勾了「忽略活跃时段」：只跳过时段闸门，其余节流照常
            "ignore_active_hours": payload.ignore_active_hours,
            "auto_handoff": payload.auto_handoff,
        },
        session=session,
        user=user,
        # 轮询模式：群按账号轮流切分，一个群只由一个号去加（避免所有号都去挤同一个群）
        per_account=(
            (lambda account, index, total: {"targets": _split_round_robin(targets, index, total)})
            if round_robin
            else None
        ),
    )


@router.post("/leave-group", response_model=BulkResultResponse, summary="批量退群")
async def leave_group(
    payload: LeaveGroupRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> BulkResultResponse:
    return await _submit_campaign(
        action="campaign.leave_group",
        task_type=TaskType.leave_group,
        payload_scope=payload,
        params={
            "target": (payload.targets or [""])[0],
            "targets": payload.targets,
            "delete_history": payload.delete_history,
            "dispatch": payload.dispatch,
        },
        session=session,
        user=user,
    )


@router.post("/force-add", response_model=BulkResultResponse, summary="强拉进群：把成员拉进群（执行号须为管理员）")
async def force_add(
    payload: ForceAddRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> BulkResultResponse:
    return await _submit_campaign(
        action="campaign.force_add",
        task_type=TaskType.force_add_member,
        payload_scope=payload,
        params={
            "group": (payload.groups or [""])[0],
            "groups": payload.groups,
            "members": payload.members,
            "dispatch": payload.dispatch,
        },
        session=session,
        user=user,
    )


# ---------------- 批量改资料 ----------------

@router.post("/profile-update", response_model=BulkResultResponse, summary="批量改资料：一批号统一改名 / 简介 / 头像")
async def profile_update(
    payload: ProfileBulkRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> BulkResultResponse:
    base = payload.profile.clean()

    def per(account: TgAccount, _index: int, _total: int) -> dict:
        merged = dict(base)
        if payload.per_account and account.id in payload.per_account:
            merged.update(payload.per_account[account.id].clean())
        return merged

    pools = {
        "first_name_pool": [s.strip() for s in (payload.first_name_pool or []) if s.strip()],
        "last_name_pool": [s.strip() for s in (payload.last_name_pool or []) if s.strip()],
        "bio_pool": [s.strip() for s in (payload.bio_pool or []) if s.strip()],
        "assign_mode": payload.assign_mode,
        "username_prefix": (payload.username_prefix or "").strip() or None,
        "username_random_digits": payload.username_random_digits,
    }
    if not any(v for k, v in pools.items() if k.endswith("_pool")) and not pools["username_prefix"] and not base:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="没有要改的字段：填统一资料、候选池或用户名前缀其中之一",
        )
    return await _submit_campaign(
        action="campaign.profile_update",
        task_type=TaskType.update_profile,
        payload_scope=payload,
        params={**pools},
        per_account=per,
        session=session,
        user=user,
        priority=70,
    )


# ---------------- 吵群 / 拟人发言 ----------------

@router.post("/storm", response_model=BulkResultResponse, summary="吵群：一批号按文本池和随机间隔连续发言")
async def storm(
    payload: StormRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> BulkResultResponse:
    params = {
        "dialog_id": str(payload.dialog_id) if payload.dialog_id else None,
        "group": payload.group.strip() if payload.group else None,
        "rounds": payload.rounds,
        "min_interval": payload.min_interval,
        "max_interval": payload.max_interval,
        "texts": payload.texts,
        "reply_probability": payload.reply_probability,
    }
    return await _submit_campaign(
        action="campaign.storm",
        task_type=TaskType.storm_chat,
        payload_scope=payload,
        params=params,
        session=session,
        user=user,
        priority=60,
    )


@router.post("/persona", response_model=BulkResultResponse, summary="拟人发言：一批号按人设生成话术连续发言")
async def persona(
    payload: PersonaRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> BulkResultResponse:
    params = {
        "dialog_id": str(payload.dialog_id) if payload.dialog_id else None,
        "group": payload.group.strip() if payload.group else None,
        "persona": payload.persona.strip(),
        "topic": payload.topic.strip() if payload.topic else None,
        "use_ai": payload.use_ai,
        "texts": payload.texts,
        "rounds": payload.rounds,
        "min_interval": payload.min_interval,
        "max_interval": payload.max_interval,
    }
    return await _submit_campaign(
        action="campaign.persona",
        task_type=TaskType.persona_chat,
        payload_scope=payload,
        params=params,
        session=session,
        user=user,
        priority=60,
    )


# ---------------- 批次聚合 ----------------

def _batch_clause(ids: Optional[List[uuid.UUID]]):
    conditions = []
    if ids is not None:
        conditions.append(Task.account_id.in_(ids))
    conditions.append(Task.payload["batch_id"].astext.is_not(None))
    return conditions


def _enrich_batch_item(task: Task, account: Optional[TgAccount]) -> CampaignBatchItem:
    type_value = enum_value(task.type)
    status_value = enum_value(task.status)
    # 长任务（加群群发）把运行中的 stage / 计数透给批次详情
    progress = task.result if isinstance(task.result, dict) else {}
    payload = task.payload if isinstance(task.payload, dict) else {}
    return CampaignBatchItem(
        account_id=task.account_id,
        account_label=account.phone_masked if account else "",
        task_id=task.id,
        type=type_value,
        type_label=TASK_TYPE_LABELS.get(type_value, type_value),
        status=status_value,
        status_label=TASK_STATUS_LABELS.get(status_value, status_value),
        attempts=int(task.attempts or 0),
        error=task.error or "",
        stage=str(progress.get("stage") or ""),
        detail=str(progress.get("detail") or ""),
        joined=int(progress.get("joined") or 0),
        sent=int(progress.get("sent") or 0),
        total=int(progress.get("total") or 0),
        results=list(progress.get("results") or []),
        wave_index=int(payload.get("wave_index") or 0),
        wave_total=int(payload.get("wave_total") or 0),
        chunk_index=int(payload.get("chunk_index") or 0),
        chunk_total=int(payload.get("chunk_total") or 0),
        started_at=task.started_at,
        completed_at=task.completed_at,
    )


@router.get("/batches", response_model=CampaignBatchListResponse, summary="批次列表（按 batch_id 聚合）")
async def list_batches(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> CampaignBatchListResponse:
    ids = await visible_account_ids(session, user)
    scope_sql = ""
    params: dict = {"off": (page - 1) * page_size, "lim": page_size}
    if ids is not None:
        scope_sql = "AND account_id = ANY(:ids)"
        params["ids"] = [str(item) for item in ids]
    # JSONB 聚合用原生 SQL：SQLAlchemy 对 payload->>'batch_id' 的 GROUP BY 渲染会退化
    rows = (
        await session.execute(
            text(
                "SELECT payload->>'batch_id' AS batch_id, count(*) AS total, min(created_at) AS first_created "
                "FROM tasks WHERE payload ? 'batch_id' "
                + scope_sql
                + " GROUP BY 1 ORDER BY min(created_at) DESC OFFSET :off LIMIT :lim"
            ),
            params,
        )
    ).all()
    total = await session.scalar(
        select(func.count()).select_from(
            text("(SELECT 1 FROM tasks WHERE payload ? 'batch_id' " + scope_sql + " GROUP BY payload->>'batch_id') AS batches")
        ),
        params,
    )
    return CampaignBatchListResponse(
        items=[
            CampaignBatchOut(
                batch_id=uuid.UUID(row.batch_id),
                created_at=row.first_created,
                total=int(row.total or 0),
            )
            for row in rows
        ],
        total=int(total or 0),
        page=page,
        page_size=page_size,
    )


@router.get("/batches/{batch_id}", response_model=CampaignBatchOut, summary="批次详情（逐号状态）")
async def get_batch(
    batch_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> CampaignBatchOut:
    ids = await visible_account_ids(session, user)
    conditions = _batch_clause(ids)
    conditions.append(Task.payload["batch_id"].astext == str(batch_id))
    tasks = list((await session.scalars(select(Task).where(*conditions).order_by(Task.created_at.asc()))).all())
    if not tasks:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="批次不存在或不属于你的账号")
    account_ids = {item.account_id for item in tasks if item.account_id}
    accounts = {
        row.id: row
        for row in (await session.scalars(select(TgAccount).where(TgAccount.id.in_(account_ids)))).all()
    } if account_ids else {}
    counts = {item.value: 0 for item in TaskStatus}
    items: List[CampaignBatchItem] = []
    for task in tasks:
        status_value = enum_value(task.status)
        counts[status_value] = counts.get(status_value, 0) + 1
        items.append(_enrich_batch_item(task, accounts.get(task.account_id)))
    return CampaignBatchOut(
        batch_id=batch_id,
        created_at=tasks[0].created_at,
        total=len(tasks),
        counts=counts,
        items=items,
    )


@router.post("/batches/{batch_id}/cancel", summary="取消批次（待执行 / 等待确认 / 执行中的任务）")
async def cancel_batch(
    batch_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> BulkResultResponse:
    ids = await visible_account_ids(session, user)
    conditions = _batch_clause(ids)
    conditions.append(Task.payload["batch_id"].astext == str(batch_id))
    tasks = list((await session.scalars(select(Task).where(*conditions))).all())
    if not tasks:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="批次不存在或不属于你的账号")
    cancelled = 0
    for task in tasks:
        if task.status in CANCELLABLE_STATUSES:
            await cancel_task(session, task)
            cancelled += 1
    # 正在执行的长任务（加群群发）不会因为数据库状态变了就停：写跨进程标志，
    # Worker 在下一组动作前检查它并收尾。
    await mark_batch_cancelled(batch_id)
    await write_audit(
        session,
        action="campaign.batch_cancel",
        user_id=user.id,
        target_type="campaign_batch",
        target_id=str(batch_id),
        detail={"total": len(tasks), "cancelled": cancelled},
    )
    await session.commit()
    await publish_task_safely({"task_id": None, "type": "", "ok": False, "detail": f"批次 {batch_id} 已取消 {cancelled} 条任务"})
    # 还在跑的任务会自己收尾，那时由 Worker 侧补发；这里只处理「取消后已全部终态」的批次
    await notify_batch_complete(batch_id)
    logger.info("取消批次 batch=%s 取消=%s by=%s", batch_id, cancelled, user.username)
    return BulkResultResponse(
        ok=True,
        action="cancel",
        message=f"批次 {batch_id}：共 {len(tasks)} 条任务，已取消 {cancelled} 条（其余为已完成 / 失败状态）",
        requested=len(tasks),
        succeeded=cancelled,
        failed=0,
        skipped=len(tasks) - cancelled,
    )


@router.post("/generate-texts", summary="AI 生成一批话术（按主题与风格）")
async def generate_texts(
    payload: GenerateTextsRequest,
    user: User = Depends(get_current_user),
) -> dict:
    """让 AI 按主题生成 N 条互不相同的话术，填进文本池。

    设计意图：运营要的是「每次发出去的话不一样，但都在我能接受的范围内」——
    先一次性生成一批**受控**话术，再由发送端逐条取用；
    而不是让模型每次发送时自由发挥（那会跑偏到无法预期的内容）。
    """
    from app.services.ai import ai_service

    if not ai_service.available:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "AI 未启用：请在 backend/.env 配置 AI_ENABLED=true、AI_API_KEY、AI_BASE_URL、AI_MODEL"
                "（OpenAI 兼容接口，DeepSeek / 通义 / 本地 vLLM 都行），改完重启后端。"
            ),
        )
    prompt = (
        f"请围绕主题「{payload.topic}」，用{payload.language}写出 {payload.count} 条互不相同的短消息。"
        f"语气要求：{payload.style}。要求：每条独立成行，行首不要序号与引号；"
        "长度 40 字以内，像真人随手发的；不要模板腔，最多一个 emoji；直接输出这些消息，不要解释。"
    )
    raw = await ai_service.chat(
        [
            {"role": "system", "content": "你是资深社群运营，擅长写不同口吻的短消息。"},
            {"role": "user", "content": prompt},
        ],
        temperature=1.0,
    )
    import re as _re

    texts: list[str] = []
    for line in (raw or "").splitlines():
        item = line.strip()
        if not item:
            continue
        item = _re.sub(r"^[0-9]+[.、)]\s*", "", item)
        item = item.strip('"\'“”「」 ')
        if 1 < len(item) <= 200:
            texts.append(item)
    texts = list(dict.fromkeys(texts))[: payload.count]
    if not texts:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="AI 没有返回可用文本，请稍后重试或换个主题")
    return {"texts": texts}


@router.post("/join-missing", response_model=BulkResultResponse, summary="补齐覆盖：让选中的号都进这些群")
async def join_missing(
    payload: JoinMissingRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> BulkResultResponse:
    """只给「还不在群里」的号排加群任务，已经在里头的自动跳过。

    一个号一条任务、任务里带上它缺的那几个群——加群本身就是要慢慢来的动作
    （群与群之间 20–60 秒间隔），拆成几十条任务只会互相抢并发。
    """
    accounts, scope, truncated = await _resolve_accounts(session, user, payload, usable_only=True)
    if not accounts:
        raise _empty()

    batch_id = uuid.uuid4()
    items: List[BulkAccountResult] = []
    task_ids: List[uuid.UUID] = []
    for account in accounts:
        missing: List[str] = []
        for target in payload.targets:
            # 这里判的是「在不在群里」，不是「能不能发言」：被禁言的群不用再加一遍
            if not await _accounts_in_target_chat(session, [account], target, sendable_only=False):
                missing.append(target)
        if not missing:
            items.append(_item(account, message="已经在所有目标群里，跳过"))
            continue
        try:
            task = await enqueue_task(
                session,
                type=TaskType.join_group,
                account_id=account.id,
                payload={
                    "targets": missing,
                    "batch_id": str(batch_id),
                    "source": "join_missing",
                    "auto_verify": payload.auto_verify,
                    "verify_timeout": payload.verify_timeout,
                    "min_interval": payload.min_interval,
                    "max_interval": payload.max_interval,
                },
                created_by=user.id,
                priority=80,
            )
            task_ids.append(task.id)
            items.append(_item(account, message=f"待加入 {len(missing)} 个群", task_id=task.id))
        except Exception as exc:  # noqa: BLE001 - 单个号入队失败不影响其它号
            items.append(_item(account, ok=False, message=f"入队失败：{exc}"))

    await session.commit()
    await publish_task_safely(
        {"task_id": None, "type": TaskType.join_group.value, "ok": True, "detail": f"补齐覆盖：{len(task_ids)} 个号"}
    )
    succeeded = sum(1 for item in items if item.ok and item.task_id)
    skipped = sum(1 for item in items if item.ok and not item.task_id)
    return BulkResultResponse(
        ok=True,
        action="campaign.join_missing",
        message=f"已为 {succeeded} 个号排加群任务；{skipped} 个号已经在群里，跳过",
        requested=len(accounts),
        succeeded=succeeded,
        failed=0,
        skipped=skipped,
        truncated=truncated,
        task_ids=task_ids,
        items=items,
    )


@router.get("/group-options", summary="可群发的群：按会话聚合，带「哪些号在里头」")
async def group_options(
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> List[dict]:
    """列出「系统里的号都在哪些群里」，给群发页勾选目标群。

    数据来自已同步的会话列表：一个群只出现一次，带上是哪些号在里面——
    选群时就能看出「这个群我有几个号能发」，不会选到一个人都发不了的群。
    不能发言的群（频道非管理员、被禁言、被踢）直接不列：选进去也发不出去。
    """
    visible = await visible_account_ids(session, user)
    stmt = select(Dialog.tg_chat_id, Dialog.title, Dialog.username, Dialog.account_id).where(
        Dialog.channel == DialogChannel.user_account,
        # 只要群/频道：个人私聊和 Bot（Spam Info Bot、PeiQiBot 这些）不是群发的目标，
        # 混进列表里既没用、还容易手滑选中
        Dialog.kind == DialogKind.group,
        Dialog.can_send.is_(True),
    )
    if visible is not None:
        stmt = stmt.where(Dialog.account_id.in_(visible))
    rows = list(await session.execute(stmt))

    agg: dict[int, dict] = {}
    for tg_chat_id, title, username, account_id in rows:
        item = agg.setdefault(
            int(tg_chat_id),
            {
                "tg_chat_id": int(tg_chat_id),
                "title": title or "",
                "username": username or "",
                "account_ids": [],
            },
        )
        if account_id is not None:
            item["account_ids"].append(str(account_id))

    groups = sorted(agg.values(), key=lambda item: (-len(item["account_ids"]), item["title"]))

    # 关联群档案的 kind：channel（频道）只有管理员能发言，普通成员群发必吃 ChatAdminRequiredError，
    # 列表里标出来，选之前就知道这个目标发不了
    kind_map: dict[int, str] = {}
    if groups:
        rows = await session.execute(
            select(GroupProfile.tg_chat_id, GroupProfile.kind).where(
                GroupProfile.tg_chat_id.in_([group["tg_chat_id"] for group in groups])
            )
        )
        for tg_chat_id, kind in rows:
            if kind:
                kind_map[int(tg_chat_id)] = str(kind)

    return [
        {
            # 交给群发接口的目标写法：有公开用户名就用 @username，否则用数字 chat_id
            "value": f"@{group['username']}" if group["username"] else str(group["tg_chat_id"]),
            **group,
            "account_count": len(group["account_ids"]),
            # channel = 频道（要管理员才能发）；megagroup = 普通超级群（成员可发）
            "kind": kind_map.get(group["tg_chat_id"], ""),
        }
        for group in groups
    ]


# ---------------------------------------------------------------- 定时计划
#
# 「到点自动跑一批」：计划只存参数与节奏，到点交给对应端点的提交逻辑展开成任务，
# 所以校验、账号范围、错峰入队只有一份实现（调度器见 services/campaign_scheduler.py）。


def _schedule_target_summary(action: str, payload: dict) -> str:
    """列表里那一行人话：目标是谁、多少个。"""
    targets = [str(item) for item in (payload.get("targets") or []) if str(item).strip()]
    if action == "material_send":
        name = str(payload.get("material_name") or "").strip()
        material = f"素材 {name}" if name else f"素材 #{str(payload.get('material_id') or '')[:8]}"
        if payload.get("target_group"):
            return f"{material} → {payload['target_group']}"
        return f"{material} → {len(targets)} 个目标" if targets else f"{material}（没有目标）"
    if action == "group_broadcast":
        return str(payload.get("target_group") or "（没有目标群）")
    if not targets:
        return "（没有目标）"
    return targets[0] + (f" 等 {len(targets)} 个" if len(targets) > 1 else "")


def _validate_schedule_payload(action: str, raw: dict):
    """建计划时先用对应请求类校验一遍：填错当场报，别等到点才发现。返回校验后的请求对象。"""
    builders = {
        "bulk_pm": BulkPmRequest,
        "group_broadcast": GroupBroadcastRequest,
        "material_send": MaterialSendRequest,
    }
    builder = builders.get(action)
    if builder is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"不支持定时的动作：{action}")
    try:
        return builder(**(raw or {}))
    except Exception as exc:  # noqa: BLE001 - pydantic 的报错直接透给用户
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=f"计划参数不合法：{exc}"
        ) from exc


def _schedule_out(row: CampaignSchedule, names: dict) -> ScheduleOut:
    payload = dict(row.payload or {})
    action = str(row.action)
    return ScheduleOut(
        id=row.id,
        name=row.name
        or f"{SCHEDULE_ACTION_LABELS.get(action, action)} · {_schedule_target_summary(action, payload)}",
        action=action,
        action_label=SCHEDULE_ACTION_LABELS.get(action, action),
        target_summary=_schedule_target_summary(action, payload),
        interval_minutes=row.interval_minutes,
        repeat_kind=row.repeat_kind,
        daily_time=row.daily_time,
        run_at=getattr(row, "run_at", None),
        total_runs=row.total_runs,
        scheduled_runs=row.scheduled_runs,
        send_window=row.send_window,
        enabled=row.enabled,
        next_run_at=row.next_run_at,
        last_run_at=row.last_run_at,
        run_count=row.run_count,
        last_error=row.last_error,
        created_by_name=names.get(row.created_by, ""),
        created_at=row.created_at,
    )


def _assert_schedule_access(user: User, row: CampaignSchedule) -> None:
    """定时计划归属校验：admin 可管全部，operator 只管自己建的计划。"""
    if is_admin(user):
        return
    if row.created_by != user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权操作他人的定时计划")


@router.get("/schedules", response_model=List[ScheduleOut], summary="定时计划列表")
async def list_schedules(
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> List[ScheduleOut]:
    """页面下方「正在定时」那一块：按启用优先、下次执行时间排序。"""
    stmt = select(CampaignSchedule)
    if not is_admin(user):
        stmt = stmt.where(CampaignSchedule.created_by == user.id)
    rows = list(
        await session.scalars(
            stmt.order_by(CampaignSchedule.enabled.desc(), CampaignSchedule.next_run_at)
        )
    )
    names = {row.id: row.username for row in await session.scalars(select(User))}
    return [_schedule_out(row, names) for row in rows]


@router.post("/schedules", response_model=ScheduleOut, summary="新建定时计划")
async def create_schedule(
    payload: ScheduleCreateRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> ScheduleOut:
    request_obj = _validate_schedule_payload(payload.action, payload.payload)
    if isinstance(request_obj, MaterialSendRequest):
        # 建计划时就确认池子存在：名字打错、素材被删都当场报，别等到 10 点才失败
        try:
            await resolve_material(
                session,
                material_id=request_obj.material_id,
                material_name=request_obj.material_name,
            )
        except MaterialNotFound as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    normalized_run_at = normalize_run_at(payload.run_at) if payload.run_at is not None else None
    row = CampaignSchedule(
        name=payload.name.strip(),
        action=payload.action,
        payload=payload.payload,
        interval_minutes=payload.interval_minutes,
        repeat_kind=payload.repeat_kind,
        daily_time=payload.daily_time.strip(),
        run_at=normalized_run_at,
        total_runs=payload.total_runs,
        send_window=payload.send_window.strip(),
        enabled=payload.enabled,
        next_run_at=initial_next_run(
            _now(),
            repeat_kind=payload.repeat_kind,
            daily_time=payload.daily_time.strip(),
            start_in_minutes=payload.start_in_minutes,
            run_at=normalized_run_at,
        ),
        created_by=user.id,
    )
    session.add(row)
    await write_audit(
        session,
        action="campaign.schedule_create",
        user_id=user.id,
        target_type="campaign_schedule",
        target_id=str(row.id),
        detail={
            "action": payload.action,
            "interval_minutes": payload.interval_minutes,
            "repeat_kind": payload.repeat_kind,
            "daily_time": payload.daily_time,
            "run_at": normalized_run_at.isoformat() if normalized_run_at else None,
            "total_runs": payload.total_runs,
        },
    )
    await session.commit()
    await session.refresh(row)
    return _schedule_out(row, {user.id: user.username})


@router.patch("/schedules/{schedule_id}", response_model=ScheduleOut, summary="改定时计划（节奏 / 启停）")
async def update_schedule(
    schedule_id: uuid.UUID,
    payload: ScheduleUpdateRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> ScheduleOut:
    row = await session.get(CampaignSchedule, schedule_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="计划不存在")
    _assert_schedule_access(user, row)
    data = payload.model_dump(exclude_unset=True)
    if "run_at" in data and data["run_at"] is not None:
        data["run_at"] = normalize_run_at(data["run_at"])
    for key, value in data.items():
        setattr(row, key, value)
    now = _now()
    # 手动重开已跑满的计划 = 从头再跑一轮，否则一开就立刻再次「完成」
    if data.get("enabled") is True and row.total_runs > 0 and row.scheduled_runs >= row.total_runs:
        row.scheduled_runs = 0
    # 节奏变了就按新节奏重算下次时间；重新启用且已过期时同理，避免一开开关就补跑
    rhythm_changed = any(key in data for key in ("repeat_kind", "daily_time", "run_at"))
    if row.repeat_kind == "once":
        if row.run_at is not None and (rhythm_changed or data.get("enabled") is True):
            row.next_run_at = normalize_run_at(row.run_at)
    elif row.repeat_kind == "daily":
        if rhythm_changed or (data.get("enabled") is True and row.next_run_at <= now):
            try:
                row.next_run_at = next_daily_run(now, row.daily_time)
            except ValueError as exc:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    elif rhythm_changed or (data.get("enabled") is True and row.next_run_at <= now):
        row.next_run_at = now + timedelta(minutes=max(1, int(row.interval_minutes or 30)))
    audit_detail = {
        k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in data.items()
    }
    await write_audit(
        session,
        action="campaign.schedule_update",
        user_id=user.id,
        target_type="campaign_schedule",
        target_id=str(row.id),
        detail=audit_detail,
    )
    await session.commit()
    await session.refresh(row)
    return _schedule_out(row, {})


@router.delete("/schedules/{schedule_id}", summary="删除定时计划")
async def delete_schedule(
    schedule_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict:
    row = await session.get(CampaignSchedule, schedule_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="计划不存在")
    _assert_schedule_access(user, row)
    await write_audit(
        session,
        action="campaign.schedule_delete",
        user_id=user.id,
        target_type="campaign_schedule",
        target_id=str(row.id),
        detail={"action": row.action},
    )
    await session.delete(row)
    await session.commit()
    return {"ok": True, "message": "计划已删除"}


@router.post("/schedules/{schedule_id}/run-now", response_model=ScheduleOut, summary="立即执行一次（不影响后续节奏）")
async def run_schedule_now(
    schedule_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> ScheduleOut:
    """手动催一次：只加 run_count，不占天数、不挪下次时间。手动选材随机，不占轮发序号。"""
    row = await session.get(CampaignSchedule, schedule_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="计划不存在")
    _assert_schedule_access(user, row)
    await write_audit(
        session,
        action="campaign.schedule_run_now",
        user_id=user.id,
        target_type="campaign_schedule",
        target_id=str(row.id),
        detail={"action": row.action, "name": row.name},
    )
    await fire_schedule(session, row, manual=True)
    await session.refresh(row)
    return _schedule_out(row, {user.id: user.username})


@router.get("/my-summary", summary="当前用户可见范围的当日发布统计（不要求管理员）")
async def my_daily_summary(
    report_date: Optional[str] = Query(default=None, alias="date", description="统计日期 YYYY-MM-DD，默认东八区今天"),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict:
    """按当前用户可见账号范围汇总当日触达任务状态，供普通员工与 CLI 复盘使用。"""
    from zoneinfo import ZoneInfo

    tz_name = settings.feishu_daily_summary_tz or "Asia/Shanghai"
    tz = ZoneInfo(tz_name)
    target = _parse_optional_date(report_date) or datetime.now(tz=tz).date()
    start_local = datetime(target.year, target.month, target.day, tzinfo=tz)
    end_local = start_local + timedelta(days=1)
    start_utc = start_local.astimezone(timezone.utc)
    end_utc = end_local.astimezone(timezone.utc)

    campaign_types = (
        TaskType.bulk_pm,
        TaskType.group_broadcast,
        TaskType.material_send,
        TaskType.join_and_send,
        TaskType.storm_chat,
        TaskType.persona_chat,
    )
    conditions = [
        Task.type.in_(campaign_types),
        Task.created_at >= start_utc,
        Task.created_at < end_utc,
    ]
    visible = await visible_account_ids(session, user)
    clause = scope_clause(Task.account_id, visible)
    if clause is not None:
        conditions.append(clause)

    rows = list((await session.scalars(select(Task).where(*conditions))).all())
    batches: set[str] = set()
    by_status: Dict[str, int] = {}
    sent_targets = 0
    failed_targets = 0
    for row in rows:
        st = enum_value(row.status)
        by_status[st] = by_status.get(st, 0) + 1
        bid = str((row.payload or {}).get("batch_id") or "")
        if bid:
            batches.add(bid)
        res = row.result or {}
        if isinstance(res, dict):
            sent_targets += int(res.get("sent") or 0)
            failed_targets += int(res.get("failed") or 0)

    return {
        "date": target.isoformat(),
        "timezone": tz_name,
        "scope": "all" if visible is None else f"{len(visible)} accounts",
        "batch_total": len(batches),
        "task_total": len(rows),
        "by_status": by_status,
        "sent_targets": sent_targets,
        "failed_targets": failed_targets,
    }


# ---------------------------------------------------------------- 每日发布总结（飞书 21:00）


class DailySummarySendRequest(BaseModel):
    date: Optional[str] = None
    mark_sent: bool = False


def _parse_optional_date(raw: Optional[str]) -> Optional[date]:
    if not raw or not raw.strip():
        return None
    try:
        return date.fromisoformat(raw.strip())
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"日期格式应为 YYYY-MM-DD：{raw!r}",
        ) from exc


@router.get("/daily-summary/preview", summary="预览每日发布总结（不发送飞书）")
async def preview_daily_summary(
    report_date: Optional[str] = Query(default=None, alias="date", description="统计日期 YYYY-MM-DD，默认东八区今天"),
    session: AsyncSession = Depends(get_session),
    _: User = Depends(require_admin),
) -> dict:
    parsed_date = _parse_optional_date(report_date)
    report = await generate_daily_summary(session, target_date=parsed_date)
    sent_today = await is_sent_for_date(report.report_date)
    return {
        "date": report.report_date.isoformat(),
        "timezone": report.tz_name,
        "window_start": report.window_start.isoformat(),
        "window_end": report.window_end.isoformat(),
        "webhook_configured": bool(resolve_webhook_url()),
        "sent_today": sent_today,
        "batch_total": report.batch_total,
        "batches_completed": report.batches_completed,
        "batches_in_progress": report.batches_in_progress,
        "batches_cancelled": report.batches_cancelled,
        "target_total": report.target_total,
        "succeeded": report.succeeded,
        "failed": report.failed,
        "pending_approval": report.pending_approval,
        "in_progress_items": report.in_progress_items,
        "cancelled_items": report.cancelled_items,
        "unfinished": report.unfinished,
        "regions": report.regions,
        "languages": report.languages,
        "text": report.text,
    }


@router.post("/daily-summary/send", summary="手动推送每日发布总结到飞书")
async def trigger_daily_summary_send(
    payload: Optional[DailySummarySendRequest] = None,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(require_admin),
) -> dict:
    """管理员手动测试推送；默认 mark_sent=False，不占用当天 21:00 自动推送名额。"""
    req = payload or DailySummarySendRequest()
    parsed_date = _parse_optional_date(req.date)
    if not resolve_webhook_url():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="未配置飞书 Webhook（FEISHU_DAILY_SUMMARY_WEBHOOK_URL / FEISHU_BATCH_WEBHOOK_URL）",
        )
    sent, report = await send_daily_summary(
        target_date=parsed_date,
        claim_dedupe=bool(req.mark_sent),
    )
    await write_audit(
        session,
        action="campaign.daily_summary_send",
        user_id=user.id,
        target_type="feishu_daily_summary",
        target_id=report.report_date.isoformat(),
        detail={"sent": sent, "mark_sent": bool(req.mark_sent), "batch_total": report.batch_total},
    )
    await session.commit()
    return {
        "sent": sent,
        "date": report.report_date.isoformat(),
        "mark_sent": bool(req.mark_sent),
        "text": report.text,
    }
