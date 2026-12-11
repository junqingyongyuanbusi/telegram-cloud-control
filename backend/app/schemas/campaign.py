"""批量运营 schema：批量私信 / 群发 / 素材群发 / 加群 / 退群 / 强拉 / 批量改资料 / 吵群 / 拟人发言。

这些能力从「触达中心」页面发起，按「一个号一条任务」落 `tasks` 表，
`payload.batch_id` 把同一次提交聚合成一个批次，批次进度在 `/campaigns/batches` 查。

设计约束：
- 每个请求体都带账号选择器（复用 BulkScopeRequest），operator 的 all 只覆盖分配给他的号；
- 文本 / 资料支持「一池多文」：texts 按账号序号取模分配，让不同号说的话不一样；
- 吵群 / 拟人发言的轮数与间隔有硬上限（见 config），提交时校验，不让任务无限跑。
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from app.config import settings
from app.schemas.bulk import BulkScopeRequest
from app.services.username import normalize_username, validate_username
from app.schemas.common import ORMModel
from app.models.material import MaterialKind

#: 吵群 / 拟人发言的文本池上限（防 payload 无限膨胀）
MAX_TEXT_POOL = 100
#: 每个文本最长字节数（Telegram 单条上限 4096，这里留校验余量）
MAX_TEXT_LEN = 4000


# ---------------- 公共校验 ----------------

def _validate_texts(texts: Optional[List[str]]) -> List[str]:
    if not texts:
        return []
    cleaned = [str(item).strip() for item in texts[:MAX_TEXT_POOL]]
    cleaned = [item for item in cleaned if item]
    if not cleaned:
        return []
    for item in cleaned:
        if len(item.encode("utf-8")) > MAX_TEXT_LEN:
            raise ValueError(f"文本过长：单条最多 {MAX_TEXT_LEN} 字节")
    return cleaned


def _validate_targets(targets: Optional[List[str]]) -> List[str]:
    if not targets:
        return []
    cleaned = list(dict.fromkeys(str(item).strip() for item in targets if str(item).strip()))
    if len(cleaned) > 100:
        raise ValueError("目标列表最多 100 个")
    return cleaned


class _TextPoolMixin(BaseModel):
    """text（所有号同一句）或 texts（按号取模分配），至少给一个。"""

    text: Optional[str] = Field(default=None, description="所有号发送同一段文本")
    texts: Optional[List[str]] = Field(default=None, description="文本池：按账号顺序取模分配，最多 100 条")
    naturalize: bool = Field(
        default=False, description="发送前做轻度口语化（标点、语气词微调），让话更像真人"
    )

    @model_validator(mode="after")
    def _check_text(self):
        if not self.text and not self.texts:
            raise ValueError("text 与 texts 至少要给一个")
        if self.text:
            if len(str(self.text).encode("utf-8")) > MAX_TEXT_LEN:
                raise ValueError(f"文本过长：单条最多 {MAX_TEXT_LEN} 字节")
        self.texts = _validate_texts(self.texts)
        return self


# ---------------- 批量私信 ----------------

class BulkPmRequest(BulkScopeRequest, _TextPoolMixin):
    targets: List[str] = Field(default_factory=list, description="私信目标：@username / 手机号 / 数字 user_id")
    min_interval: float = Field(default=3.0, ge=1, le=600, description="同一号每两个目标之间的最小间隔（秒）")
    max_interval: float = Field(default=8.0, ge=1, le=1200, description="同一号每两个目标之间的最大间隔（秒）")
    material_id: Optional[uuid.UUID] = Field(
        default=None,
        description="可选：附带素材（图片/视频/文档），文本会作为配文一起发；不填则只发文本",
    )
    # ---- 自动化：定时 / 定量 / 自动补号 ----
    send_window: str = Field(
        default="",
        pattern=r"^$|^([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d$",
        description="发送时间窗（如 09:00-23:00）；不在窗内自动顺延到窗口开始，空=不限",
    )
    daily_quota: int = Field(
        default=0, ge=0, le=2000, description="每个号每天最多发多少条（0=不限）；超了自动顺延到次日"
    )
    auto_supply: bool = Field(
        default=False, description="选中的号不足时，自动从可用的号里补足（补号只挑状态正常的）"
    )
    auto_handoff: bool = Field(
        default=True,
        description="执行中途账号冻结/失效/长限流或配额耗尽时，自动将剩余目标转派给同分组优先的替补账号",
    )
    # ---- 内容形态：富文本 / 转发（可隐藏来源）/ 名片 ----
    parse_mode: str = Field(
        default="",
        pattern=r"^$|^(md|markdown|html)$",
        description="富文本解析：md 支持**加粗**、*斜体*、> 引用、`代码`；html 支持 <b> 等；留空=纯文本",
    )
    forward_from_chat_id: Optional[int] = Field(default=None, description="转发来源会话 id（与消息 id 成对使用）")
    forward_from_message_id: Optional[int] = Field(default=None, description="转发来源消息 id")
    drop_author: bool = Field(default=False, description="转发时隐藏原来源（对手叫「隐藏转发频道」）")
    contact_phone: str = Field(default="", max_length=32, description="发名片：手机号")
    contact_first_name: str = Field(default="", max_length=64, description="发名片：名")
    contact_last_name: str = Field(default="", max_length=64, description="发名片：姓")
    # ---- 多通道：账号私信 / Bot 私信 ----
    via_bot: bool = Field(
        default=False,
        description="改用 Bot 发送（不占账号配额、不受冻结影响）；注意 Bot 只能给**和它交互过**的用户发私信",
    )
    bot_id: Optional[uuid.UUID] = Field(default=None, description="via_bot=true 时必填：用哪个 Bot")

    @model_validator(mode="after")
    def _check_targets(self):
        self.targets = _validate_targets(self.targets)
        if not self.targets:
            raise ValueError("targets 不能为空")
        if self.max_interval < self.min_interval:
            raise ValueError("max_interval 不能小于 min_interval")
        return self


# ---------------- 群发 / 素材群发 ----------------

class GroupBroadcastRequest(BulkScopeRequest, _TextPoolMixin):
    target_group: str = Field(
        default="", description="目标群（单个）：@username / 数字 chat_id / 会话 dialog_id"
    )
    target_groups: List[str] = Field(
        default_factory=list,
        description="目标群（可多选）：从「哪些号在哪些群」里勾出来的那几个；填了就按每个群各发一批，忽略 target_group",
    )
    material_id: Optional[uuid.UUID] = Field(
        default=None,
        description="可选：附带素材（图片/视频/文档），文本会作为配文一起发；不填则只发文本",
    )
    only_members: bool = Field(
        default=True,
        description="只发给「确实在那个群里」的号——不在群里的号发出去只会换一次失败，白占队列、还多挨一次限流",
    )
    ignore_active_hours: bool = Field(
        default=False,
        description="跳过「活跃时段」闸门（默认 8-24 点）：用户要求立刻发时打开；最小间隔 / 每日配额 / 熔断照常",
    )
    auto_handoff: bool = Field(
        default=True,
        description="执行中途账号冻结/失效/长限流或配额耗尽时，自动将剩余目标转派给同分组优先的替补账号",
    )
    send_window: str = Field(
        default="",
        max_length=64,
        description="发送时间窗（本机时区 HH:MM-HH:MM，如 09:00-22:00；留空不限）",
    )
    parse_mode: str = Field(
        default="",
        pattern=r"^$|^(md|markdown|html)$",
        description="富文本解析：md 支持**加粗**、*斜体*、> 引用、`代码`；html 支持 <b> 等；留空=纯文本",
    )
    forward_from_chat_id: Optional[int] = Field(default=None, description="转发来源会话 id（与消息 id 成对使用）")
    forward_from_message_id: Optional[int] = Field(default=None, description="转发来源消息 id")
    drop_author: bool = Field(default=False, description="转发时隐藏原来源（对手叫「隐藏转发频道」）")
    contact_phone: str = Field(default="", max_length=32, description="发名片：手机号")
    contact_first_name: str = Field(default="", max_length=64, description="发名片：名")
    contact_last_name: str = Field(default="", max_length=64, description="发名片：姓")

class JoinAndSendRequest(BulkScopeRequest):
    """加群群发：一个号一条任务，号内逐群「加群 → 过验证 → 发内容」。"""

    targets: List[str] = Field(
        default_factory=list,
        description="群链接或 @公开群，一行一个；最多 100 个",
    )
    dispatch: str = Field(
        default="round_robin",
        pattern=r"^(each|round_robin)$",
        description="round_robin=轮训：一个群只由一个号发；each=每个号都把全部群发一遍",
    )
    accounts_per_wave: int = Field(
        default=0, ge=0, le=1000, description="每轮账号数：0 = 全部账号一轮跑完；Worker 会等上一轮结束再开下一轮"
    )
    groups_per_account: int = Field(
        default=0,
        ge=0,
        le=100,
        description="每个号每轮处理多少个群：轮训下 0 = 按账号数均分，重复下 0 = 每个号跑全部群",
    )
    max_accounts: int = Field(
        default=0, ge=0, le=500, description="自动挑号上限：0 = 不限制；按健康分优先挑选"
    )
    text: Optional[str] = Field(default=None, description="所有号发送同一段文本（素材模式下作为配文）")
    texts: Optional[List[str]] = Field(default=None, description="文本池：按账号顺序取模分配，最多 100 条")
    naturalize: bool = Field(default=False, description="发送前做轻度口语化")
    material_id: Optional[uuid.UUID] = Field(
        default=None, description="可选：附带素材（图片/视频/文档），发送时作为文件+配文"
    )
    parse_mode: str = Field(
        default="",
        pattern=r"^$|^(md|markdown|html)$",
        description="富文本解析：md / html；留空 = 纯文本",
    )
    join_min_interval: float = Field(default=20.0, ge=5, le=300, description="同一个号两个群之间的最小加群间隔（秒）")
    join_max_interval: float = Field(default=60.0, ge=5, le=600, description="同一个号两个群之间的最大加群间隔（秒）")
    send_min_interval: float = Field(default=3.0, ge=1, le=60, description="加群成功到发送之间的最小等待（秒）")
    send_max_interval: float = Field(default=8.0, ge=1, le=120, description="加群成功到发送之间的最大等待（秒）")
    delay_after_join: float = Field(
        default=0.0, ge=0, le=600, description="加群成功后再固定等多少秒才发言（避开慢速模式，0=立刻发）"
    )
    auto_verify: bool = Field(default=True, description="加群后自动过入群验证（佩奇 Cap / NuoMi Turnstile）")
    verify_timeout: int = Field(default=150, ge=30, le=600, description="等待验证消息的秒数")
    ignore_active_hours: bool = Field(default=False, description="跳过活跃时段闸门（熔断 / 最小间隔照常）")
    auto_handoff: bool = Field(
        default=True,
        description="执行中途账号冻结/失效/长限流或配额耗尽时，自动将剩余目标转派给同分组优先的替补账号",
    )

    @model_validator(mode="after")
    def _check(self):
        self.targets = _validate_targets(self.targets)
        if not self.targets:
            raise ValueError("targets 不能为空：至少给一个群链接")
        self.texts = _validate_texts(self.texts)
        if self.text:
            if len(str(self.text).encode("utf-8")) > MAX_TEXT_LEN:
                raise ValueError(f"文本过长：单条最多 {MAX_TEXT_LEN} 字节")
        if not (self.text or self.texts or self.material_id):
            raise ValueError("text / texts / material_id 至少要给一个")
        if self.join_max_interval < self.join_min_interval:
            raise ValueError("join_max_interval 不能小于 join_min_interval")
        if self.send_max_interval < self.send_min_interval:
            raise ValueError("send_max_interval 不能小于 send_min_interval")
        return self


class MaterialSendRequest(BulkScopeRequest):
    material_id: Optional[uuid.UUID] = Field(
        default=None, description="素材库里的指定素材；与 material_name 二选一"
    )
    material_name: Optional[str] = Field(
        default=None,
        max_length=128,
        description="按素材名成组：每个账号、每个群发送时从同名素材里随机选一条，与 material_id 二选一",
    )
    target_group: Optional[str] = Field(
        default=None,
        description="旧版单群目标（@username / chat_id）；新界面统一走 targets，保留字段只为兼容已建的定时计划",
    )
    targets: Optional[List[str]] = Field(
        default=None, description="发送目标（每行一个）：@用户名 / 手机号 / 群 ID，群与私信目标可混排"
    )
    min_interval: float = Field(default=3.0, ge=1, le=600)
    max_interval: float = Field(default=8.0, ge=1, le=1200)
    ensure_membership: bool = Field(
        default=True,
        description=(
            "不在群的号先加群再发：邀请链接目标先加群再发（已在群里自动跳过）；"
            "纯数字群 ID 没有邀请链接，加不了群，仍只发给已入群的号"
        ),
    )
    auto_verify: bool = Field(default=True, description="补加群后自动过入群验证（佩奇 Cap / NuoMi Turnstile）")
    verify_timeout: int = Field(default=150, ge=30, le=600, description="等待入群验证消息的秒数")
    join_min_interval: float = Field(default=20.0, ge=5, le=300, description="同一个号两次补加群之间的最小间隔（秒）")
    join_max_interval: float = Field(default=60.0, ge=5, le=600, description="同一个号两次补加群之间的最大间隔（秒）")
    auto_handoff: bool = Field(
        default=True,
        description="执行中途账号冻结/失效/长限流或配额耗尽时，自动将剩余目标转派给同分组优先的替补账号",
    )
    send_window: str = Field(
        default="",
        max_length=64,
        description="发送时间窗（本机时区 HH:MM-HH:MM，如 09:00-22:00；留空不限）",
    )

    @model_validator(mode="after")
    def _check_target(self):
        self.targets = _validate_targets(self.targets)
        self.material_name = (self.material_name or "").strip() or None
        if bool(self.material_id) == bool(self.material_name):
            raise ValueError("material_id 与 material_name 必须二选一")
        if not self.target_group and not self.targets:
            raise ValueError("至少给一个发送目标：@用户名 / 群 ID / 会话 ID")
        if self.max_interval < self.min_interval:
            raise ValueError("max_interval 不能小于 min_interval")
        return self


# ---------------- 加群 / 退群 / 强拉 ----------------


class MaterialCoverageRequest(BulkScopeRequest):
    """素材群发前的覆盖预览：每个目标群在当前账号范围里能覆盖到几个号。"""

    targets: List[str] = Field(
        default_factory=list, description="要检查的目标群：@username / -100xxx / dialog_id；与素材群发的目标写法一致"
    )

    @model_validator(mode="after")
    def _check_targets(self):
        self.targets = _validate_targets(self.targets)
        if not self.targets:
            raise ValueError("至少给一个目标群")
        return self


class TargetCoverageOut(BaseModel):
    """一个目标群的覆盖情况：dialogs 缓存里能发言的号算「在群」。"""

    target: str
    member_count: int = 0
    total_accounts: int = 0
    joinable: bool = False


class MaterialCoverageOut(BaseModel):
    total_accounts: int = 0
    targets: List[TargetCoverageOut] = Field(default_factory=list)


class JoinGroupRequest(BulkScopeRequest):
    """批量加群：一次可给多个群，群与账号之间按 dispatch 决定怎么配对。"""

    target: Optional[str] = Field(default=None, description="单个群：邀请链接（t.me/+...）或公开群 @username")
    targets: Optional[List[str]] = Field(
        default=None, description="多个群（每行一个，最多 50 个）；与 target 二选一，同时给则合并"
    )
    auto_verify: bool = Field(
        default=True,
        description=(
            "加群后自动过入群验证：识别佩奇(Cap)/NuoMi(Turnstile) 等验证机器人，"
            "自动打开浏览器完成验证并回查能否发言；失败会退群重进重试。"
        ),
    )
    verify_timeout: int = Field(
        default=150, ge=30, le=600, description="等待验证消息的秒数（验证链接寿命很短，不宜过长）"
    )
    ignore_active_hours: bool = Field(
        default=False,
        description=(
            "忽略活跃时段限制（默认 8-24 点）：勾选后凌晨也能立即加群；"
            "熔断 / 最小间隔 / 每日配额仍然生效"
        ),
    )
    auto_handoff: bool = Field(
        default=True,
        description="执行中途账号冻结/失效/长限流或配额耗尽时，自动将剩余目标转派给同分组优先的替补账号",
    )

    @model_validator(mode="after")
    def _merge_targets(self):
        merged = [str(item).strip() for item in (self.targets or []) if str(item).strip()]
        if self.target and str(self.target).strip():
            merged.insert(0, str(self.target).strip())
        merged = list(dict.fromkeys(merged))
        if not merged:
            raise ValueError("至少给一个群：邀请链接或 @公开群")
        if len(merged) > 50:
            raise ValueError("单次最多 50 个群，请分批")
        self.targets = merged
        return self


class JoinMissingRequest(BulkScopeRequest):
    """补齐覆盖：让选中的号都进这些群——已经在里头的号自动跳过，只给缺的排加群任务。"""

    targets: List[str] = Field(
        default_factory=list, description="要覆盖的群：@username / -100xxx / dialog_id；从「选择群」里勾"
    )
    min_interval: float = Field(default=20.0, ge=5, le=600, description="两个群之间的最小间隔（秒）")
    max_interval: float = Field(default=60.0, ge=5, le=900, description="两个群之间的最大间隔（秒）")
    auto_verify: bool = Field(default=True, description="加群后自动过入群验证（佩奇 / NuoMi）")
    verify_timeout: int = Field(default=150, ge=30, le=600, description="等待验证消息的秒数")

    @model_validator(mode="after")
    def _check_targets(self):
        self.targets = [str(item).strip() for item in (self.targets or []) if str(item).strip()]
        if not self.targets:
            raise ValueError("至少要选一个群")
        return self


class LeaveGroupRequest(BulkScopeRequest):
    target: Optional[str] = Field(default=None, description="单个群：@username / 数字 chat_id / 会话 dialog_id")
    targets: Optional[List[str]] = Field(default=None, description="多个群（每行一个，最多 50 个）；与 target 二选一")
    delete_history: bool = Field(default=True, description="退出后同时删除该会话记录")

    @model_validator(mode="after")
    def _merge_targets(self):
        merged = [str(item).strip() for item in (self.targets or []) if str(item).strip()]
        if self.target and str(self.target).strip():
            merged.insert(0, str(self.target).strip())
        merged = list(dict.fromkeys(merged))
        if not merged:
            raise ValueError("至少给一个群")
        if len(merged) > 50:
            raise ValueError("单次最多 50 个群，请分批")
        self.targets = merged
        return self


class ForceAddRequest(BulkScopeRequest):
    group: Optional[str] = Field(
        default=None, description="单个目标群：@username / 数字 chat_id / 会话 dialog_id（执行号须为该群管理员）"
    )
    groups: Optional[List[str]] = Field(
        default=None, description="多个目标群（每行一个，最多 20 个）；与 group 二选一，同时给则合并"
    )
    members: List[str] = Field(description="要拉进群的成员：@username / 手机号 / 数字 user_id，最多 50 个")

    @model_validator(mode="after")
    def _merge_groups(self):
        merged = [str(item).strip() for item in (self.groups or []) if str(item).strip()]
        if self.group and str(self.group).strip():
            merged.insert(0, str(self.group).strip())
        merged = list(dict.fromkeys(merged))
        if not merged:
            raise ValueError("至少给一个目标群")
        if len(merged) > 20:
            raise ValueError("单次最多 20 个群，请分批")
        self.groups = merged
        return self

    @model_validator(mode="after")
    def _check_members(self):
        self.members = _validate_targets(self.members)
        if not self.members:
            raise ValueError("members 不能为空")
        if len(self.members) > 50:
            raise ValueError("单次最多强拉 50 个成员")
        return self


# ---------------- 批量改资料 ----------------

class ProfileFields(BaseModel):
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    bio: Optional[str] = None
    username: Optional[str] = None
    photo_url: Optional[str] = None
    # 头像直接选素材库里的图片（与 photo_url 二选一）
    photo_material_id: Optional[uuid.UUID] = None

    @field_validator("username")
    @classmethod
    def _check_username(cls, value):
        """用户名先清洗再校验：`@woieduanai`、`t.me/woieduanai` 都会被整理成 `woieduanai`。

        不清洗的话会原样发给 Telegram，然后报「用户名不合法」——但其实是多了个 @，
        运营同学很难从那句话里看出来。
        """
        if value in (None, ""):
            return None
        try:
            return validate_username(str(value))
        except ValueError as exc:
            raise ValueError(str(exc)) from exc

    def clean(self) -> Dict[str, Any]:
        # UUID（例如 photo_material_id）要转成字符串才能进 JSONB 载荷
        return {
            key: (str(value) if isinstance(value, uuid.UUID) else value)
            for key, value in self.model_dump().items()
            if value not in (None, "")
        }


class ProfileBulkRequest(BulkScopeRequest):
    """批量改资料：三种玩法，按需组合。

    1. **统一**：`profile` 填一份，所有号改成一样；
    2. **按号指定**：`per_account` 按账号 id 单独覆盖（谁用哪个名字说得清）；
    3. **池化随机**：`*_pool` 给一组候选，每个号按 `assign_mode` 取一个——
       一批号资料完全一致是明显的批量特征，池化能让每个号长得不一样。
    """

    profile: ProfileFields = Field(default_factory=ProfileFields, description="所有号统一的资料（留空字段不改）")
    per_account: Optional[Dict[uuid.UUID, ProfileFields]] = Field(
        default=None, description="按账号覆盖（键是账号 id），只对列出的号生效"
    )
    # ---- 池化随机 ----
    first_name_pool: Optional[List[str]] = Field(default=None, description="名字候选池，每行一个")
    last_name_pool: Optional[List[str]] = Field(default=None, description="姓氏候选池，每行一个")
    bio_pool: Optional[List[str]] = Field(default=None, description="简介候选池，每行一个")
    assign_mode: str = Field(
        default="sequence",
        description="池化取值方式：sequence=按账号顺序轮流取（同批不重复）；random=每个号随机取一个",
    )
    # ---- 用户名批量：@username 全局唯一，用「前缀 + 随机数字」更实际 ----
    username_prefix: Optional[str] = Field(default=None, description="用户名前缀；实际写入 前缀+随机数字")
    username_random_digits: int = Field(default=4, ge=2, le=8, description="用户名后缀随机数字位数")

    @field_validator("per_account")
    @classmethod
    def _cap_per_account(cls, value):
        if value is None:
            return value
        if len(value) > 200:
            raise ValueError("per_account 最多 200 个条目")
        return value


# ---------------- 吵群 / 拟人发言 ----------------

class _ChatLoopBase(BulkScopeRequest):
    """吵群与拟人发言的公共参数：目标会话 + 轮数 + 间隔（有硬上限）。"""

    dialog_id: Optional[uuid.UUID] = Field(default=None, description="会话 id（已同步的群）")
    group: Optional[str] = Field(default=None, description="或直接给群：@username / 数字 chat_id")
    rounds: int = Field(default=5, ge=1, le=settings.campaign_max_rounds)
    min_interval: float = Field(default=8.0, ge=settings.campaign_min_interval_seconds,
                                le=settings.campaign_max_interval_seconds)
    max_interval: float = Field(default=30.0, ge=settings.campaign_min_interval_seconds,
                                le=settings.campaign_max_interval_seconds)

    @model_validator(mode="after")
    def _check(self):
        if not self.dialog_id and not self.group:
            raise ValueError("dialog_id 与 group 至少要给一个")
        if self.max_interval < self.min_interval:
            raise ValueError("max_interval 不能小于 min_interval")
        # 总时长上限：任务执行太久会被 Worker 的僵尸回收误伤
        if self.rounds * self.max_interval > settings.campaign_max_duration_seconds:
            raise ValueError(
                f"总时长超限：rounds × max_interval 不能超过 {settings.campaign_max_duration_seconds} 秒"
            )
        return self


class StormRequest(_ChatLoopBase):
    texts: List[str] = Field(description="吵群文本池：每轮随机挑一条，最多 100 条")
    reply_probability: float = Field(
        default=0.0, ge=0, le=1, description="每轮对群内最近一条消息进行回复的概率（更像对话）"
    )

    @model_validator(mode="after")
    def _check_texts(self):
        self.texts = _validate_texts(self.texts)
        if not self.texts:
            raise ValueError("吵群文本池不能为空")
        return self


class PersonaRequest(_ChatLoopBase):
    persona: str = Field(description="人设：给 AI 的角色设定（语气、身份、说话习惯）")
    topic: Optional[str] = Field(default=None, description="发言围绕的话题；不给则由 AI 看群里在聊什么")
    use_ai: bool = Field(default=True, description="true 用 AI 生成话术；false 或 AI 未配置时退回 texts 池")
    texts: Optional[List[str]] = Field(default=None, description="AI 不可用时的备用文本池")

    @model_validator(mode="after")
    def _check_texts(self):
        self.texts = _validate_texts(self.texts)
        return self


# ---------------- 批次聚合 ----------------

class CampaignBatchItem(BaseModel):
    account_id: Optional[uuid.UUID] = None
    account_label: str = ""
    task_id: uuid.UUID
    type: str
    type_label: str = ""
    status: str
    status_label: str = ""
    attempts: int = 0
    error: str = ""
    # 运行中进度（来自 task.result）：加群群发等长任务在批次详情里逐号展示
    stage: str = ""
    detail: str = ""
    joined: int = 0
    sent: int = 0
    total: int = 0
    # 轮次编排：同一批次里第几轮、共几轮、第几个群块
    wave_index: int = 0
    wave_total: int = 0
    chunk_index: int = 0
    chunk_total: int = 0
    # 逐群结果：[{target, joined, sent, link, error}]，操作员可点开消息链接核对
    results: List[Dict[str, Any]] = Field(default_factory=list)
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None


class CampaignBatchOut(BaseModel):
    batch_id: uuid.UUID
    created_at: Optional[datetime] = None
    created_by_name: Optional[str] = None
    total: int = 0
    counts: Dict[str, int] = Field(default_factory=dict)
    items: List[CampaignBatchItem] = Field(default_factory=list)


class CampaignBatchListResponse(BaseModel):
    items: List[CampaignBatchOut]
    total: int
    page: int = 1
    page_size: int = 20


# ---------------- 素材 ----------------

class MaterialCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128, description="素材名（便于识别，例如：八月活动话术）")
    kind: MaterialKind = MaterialKind.text
    text: Optional[str] = Field(default=None, description="文字内容；媒体素材可作为 caption")
    file_name: Optional[str] = Field(default=None, description="已上传文件的存储名（由上传接口回填）")

    @model_validator(mode="after")
    def _check(self):
        if self.kind == MaterialKind.text and not (self.text or "").strip():
            raise ValueError("文字素材必须给 text")
        return self


class MaterialRename(BaseModel):
    """备注素材名：只改 name，不动文件、编号与内容。"""

    name: str = Field(min_length=1, max_length=128, description="素材名（便于识别）")


class MaterialOut(ORMModel):
    id: uuid.UUID
    name: str
    seq: int = 0
    kind: MaterialKind
    kind_label: str = ""
    text: str = ""
    file_name: Optional[str] = None
    original_name: Optional[str] = None
    size_bytes: int = 0
    mime_type: Optional[str] = None
    created_by: Optional[uuid.UUID] = None
    created_at: Optional[datetime] = None


class MaterialListResponse(BaseModel):
    items: List[MaterialOut]
    total: int
    page: int = 1
    page_size: int = 20


class MaterialNameGroup(BaseModel):
    """同名素材成组：素材群发可以只选名字，由系统在组内轮发。"""

    name: str
    count: int = 0
    seq_min: int = 0
    seq_max: int = 0


class MaterialImportRequest(BaseModel):
    """粘贴导入：编码一行、消息一行，可连续多组。"""

    content: str = Field(min_length=1, max_length=200_000, description="粘贴的 Code / Telegram Message 块")


class MaterialImportResult(BaseModel):
    created: int = 0
    skipped: int = 0


class GenerateTextsRequest(BaseModel):
    """AI 生成一批话术：发送时从这批里取不同的句子，保证不重复，又都限定在这个范围内。"""

    topic: str = Field(min_length=2, max_length=200, description="要围绕什么说，例如「CAFINX 虚拟卡开卡」")
    count: int = Field(default=10, ge=1, le=50, description="生成几条")
    style: str = Field(default="自然口语，像真人随手打的，不要广告腔", max_length=200, description="语气风格")
    language: str = Field(default="中文", max_length=20, description="语言")

class ScreenGroupsRequest(BulkScopeRequest):
    """筛群：给一批群链接/用户名，检测成色。"""

    targets: List[str] = Field(default_factory=list, description="群链接 / @username / chat_id，一行或逗号分隔")
    limit: int = Field(default=200, ge=1, le=200, description="最多检测多少个群")
    min_interval: float = Field(default=1.5, ge=0.5, le=30, description="两次检测之间的最小间隔（秒）")
    max_interval: float = Field(default=4.0, ge=0.5, le=60, description="最大间隔（秒）")

    @model_validator(mode="after")
    def _check(self):
        self.targets = _validate_targets(self.targets)
        if not self.targets:
            raise ValueError("targets 不能为空")
        return self


# ---------------------------------------------------------------- 定时计划

#: 允许做成定时的动作（都是「一批号各发一条」这类可以反复跑的）
SCHEDULE_ACTIONS = ("bulk_pm", "group_broadcast", "material_send")

SCHEDULE_ACTION_LABELS = {
    "bulk_pm": "批量私信",
    "group_broadcast": "群发",
    "material_send": "素材群发",
}

#: daily 模式的定点时刻：HH:MM（00:00 - 23:59）
_DAILY_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

SCHEDULE_REPEAT_KINDS = ("interval", "daily", "once")


class ScheduleCreateRequest(BaseModel):
    """建一条定时计划。

    `payload` 就是对应动作的原始请求体（与 `/api/campaigns/group-broadcast` 等入参一致），
    到点时调度器原样交给那个端点的提交逻辑，不另写一套展开规则。
    """

    action: str = Field(default="group_broadcast", description="bulk_pm / group_broadcast / material_send")
    name: str = Field(default="", max_length=64, description="计划名；留空则按动作和目标自动拼")
    interval_minutes: int = Field(default=30, ge=1, le=1440, description="每隔多少分钟跑一次（interval 模式）")
    repeat_kind: str = Field(default="interval", description="interval = 每 N 分钟；daily = 每天定点；once = 指定时间跑一次")
    daily_time: str = Field(default="", max_length=5, description="daily 模式的定点时刻 HH:MM（本机时区）")
    run_at: Optional[datetime] = Field(default=None, description="once 模式的一次性执行时间（ISO-8601 带时区）")
    total_runs: int = Field(default=0, ge=0, le=365, description="自动执行次数上限；0 = 不限（once 模式默认 1）")
    send_window: str = Field(default="", max_length=64, description="发送时间窗，如 09:00-22:00；空 = 不限")
    start_in_minutes: int = Field(default=0, ge=0, le=1440, description="多久后跑第一次；0 = 立刻（daily/once 模式忽略）")
    enabled: bool = Field(default=True, description="建好就启用")
    payload: Dict[str, Any] = Field(default_factory=dict, description="对应动作的请求体")

    @field_validator("action")
    @classmethod
    def _check_action(cls, value: str) -> str:
        action = (value or "").strip()
        if action not in SCHEDULE_ACTIONS:
            raise ValueError(f"不支持定时的动作：{value}（可选：{'、'.join(SCHEDULE_ACTIONS)}）")
        return action

    @field_validator("repeat_kind")
    @classmethod
    def _check_repeat_kind(cls, value: str) -> str:
        kind = (value or "interval").strip()
        if kind not in SCHEDULE_REPEAT_KINDS:
            raise ValueError(f"不支持的重复方式：{value}（可选：{'、'.join(SCHEDULE_REPEAT_KINDS)}）")
        return kind

    @model_validator(mode="after")
    def _check_daily_time(self):
        self.daily_time = (self.daily_time or "").strip()
        if self.repeat_kind == "daily" and not _DAILY_TIME_RE.match(self.daily_time):
            raise ValueError("repeat_kind=daily 时必须给 HH:MM 格式的 daily_time，例如 10:00")
        if self.daily_time and not _DAILY_TIME_RE.match(self.daily_time):
            raise ValueError("daily_time 格式应为 HH:MM，例如 10:00")
        if self.repeat_kind == "once":
            if self.run_at is None:
                raise ValueError("repeat_kind=once 时必须提供 run_at（ISO-8601 时间，如 2026-12-15T10:00:00+08:00）")
            if self.total_runs == 0:
                self.total_runs = 1
        return self


class ScheduleUpdateRequest(BaseModel):
    """改计划：只动节奏与开关。改内容（目标 / 文案）请删了重建，避免半新半旧。"""

    name: Optional[str] = Field(default=None, max_length=64)
    interval_minutes: Optional[int] = Field(default=None, ge=1, le=1440)
    repeat_kind: Optional[str] = Field(default=None, description="interval | daily | once")
    daily_time: Optional[str] = Field(default=None, max_length=5, description="daily 模式的定点时刻 HH:MM")
    run_at: Optional[datetime] = Field(default=None, description="once 模式的一次性执行时间（ISO-8601 带时区）")
    total_runs: Optional[int] = Field(default=None, ge=0, le=365)
    send_window: Optional[str] = Field(default=None, max_length=64)
    enabled: Optional[bool] = None

    @field_validator("repeat_kind")
    @classmethod
    def _check_repeat_kind(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        kind = value.strip()
        if kind not in SCHEDULE_REPEAT_KINDS:
            raise ValueError(f"不支持的重复方式：{value}（可选：{'、'.join(SCHEDULE_REPEAT_KINDS)}）")
        return kind

    @field_validator("daily_time")
    @classmethod
    def _check_daily_time(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if cleaned and not _DAILY_TIME_RE.match(cleaned):
            raise ValueError("daily_time 格式应为 HH:MM，例如 10:00")
        return cleaned

    @model_validator(mode="after")
    def _require_daily_time(self):
        if self.repeat_kind == "daily" and not (self.daily_time or "").strip():
            raise ValueError("切到 daily 时必须同时给 daily_time，例如 10:00")
        if self.repeat_kind == "once" and self.run_at is None:
            raise ValueError("切到 once 时必须同时给 run_at（ISO-8601 时间）")
        return self


class ScheduleOut(ORMModel):
    id: uuid.UUID
    name: str
    action: str
    action_label: str = ""
    #: 从 payload 里提炼的一行人话（给列表直接显示，不用前端自己解析）
    target_summary: str = ""
    interval_minutes: int
    repeat_kind: str = "interval"
    daily_time: str = ""
    run_at: Optional[datetime] = None
    total_runs: int = 0
    scheduled_runs: int = 0
    send_window: str = ""
    enabled: bool
    next_run_at: datetime
    last_run_at: Optional[datetime] = None
    run_count: int = 0
    last_error: str = ""
    created_by_name: str = ""
    created_at: datetime
