"""全局配置。所有可变项走环境变量，密钥不进镜像。"""

from __future__ import annotations

import base64
import hashlib
import os
import socket
from functools import lru_cache
from typing import List

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=os.environ.get("ENV_FILE", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ---------- 基础 ----------
    app_name: str = "wikifxtg云控"
    environment: str = "development"
    debug: bool = False
    log_level: str = "INFO"
    component: str = "api"

    # ---------- 数据库 / Redis ----------
    database_url: str = "postgresql+asyncpg://cloudctl:cloudctl@localhost:5432/cloudctl"
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_pool_timeout: int = 30
    db_echo: bool = False

    redis_url: str = "redis://localhost:6379/0"

    # ---------- 安全 ----------
    secret_key: str = "dev-insecure-secret-change-me"
    # Fernet key（44 字符 urlsafe base64）。为空时由 secret_key 派生，仅限开发环境。
    session_encryption_key: str = ""
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 720
    bootstrap_admin_username: str = "admin"
    bootstrap_admin_password: str = ""

    # ---------- Telegram ----------
    telegram_api_id: int = 0
    telegram_api_hash: str = ""
    telegram_device_model: str = "Cloud Control"
    telegram_system_version: str = "Linux"
    telegram_app_version: str = "1.0"
    login_session_ttl_seconds: int = 900
    # 扫码登录：二维码总有效窗口（秒）× 轮询间隔（秒）。二维码 token 自己约 30 秒一换，
    # Worker 会持续导出新 token 并把新 URL 写回 Redis，页面刷新二维码即可。
    qr_login_ttl_seconds: int = 180
    qr_poll_interval_seconds: float = 1.5

    external_search_enabled: bool = False
    external_search_engine_provider: str = ""
    external_search_engine_base_url: str = ""
    external_search_engine_api_key: SecretStr = SecretStr("")

    # ---------- 租约 / 任务 ----------
    worker_id: str = ""
    lease_ttl_seconds: int = 30
    lease_renew_seconds: int = 10
    accounts_per_replica: int = 100
    task_batch: int = 10
    # 同时执行多少个任务（一个任务绑定一个账号，账号之间天然互不影响）。
    # 号池大就把它调大：20-30 个号同时干活时，这里至少给到账号数的一半。
    task_concurrency: int = 10
    task_poll_interval: float = 2.0
    task_max_attempts: int = 5
    task_retry_base_seconds: int = 10
    task_retry_max_seconds: int = 600
    worker_metrics_port: int = 9101
    api_metrics_port: int = 9100
    account_reconnect_backoff_seconds: int = 15
    account_reconnect_backoff_max_seconds: int = 300

    # ---------- API / Bot ----------
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    # Telegram 回调用，必须是公网可达地址
    public_base_url: str = "http://localhost:8000"
    webhook_secret: str = "change-me-webhook-secret"
    cors_origins: str = "*"
    bot_task_poll_interval: float = 1.0

    # ---------- AI ----------
    ai_enabled: bool = False
    ai_base_url: str = "https://api.openai.com/v1"
    ai_api_key: str = ""
    ai_model: str = "gpt-4o-mini"
    ai_timeout_seconds: int = 30
    ai_max_history: int = 20

    # ---------- 转发 ----------
    relay_include_source_header: bool = True

    # ---------- 批量运营 ----------
    # 素材文件落盘目录（媒体素材）；文字素材只进库
    materials_dir: str = "materials"
    # 批量任务里相邻两个号的首发间隔秒数（错峰，避免一批号同时上线打同一目标）
    campaign_stagger_seconds: float = 2.0
    # 吵群 / 拟人发言的安全上限：轮数、单轮间隔、总时长（超出会被 API 拒绝）
    campaign_max_rounds: int = 20
    campaign_min_interval_seconds: float = 3.0
    campaign_max_interval_seconds: float = 120.0
    campaign_max_duration_seconds: int = 1500
    # 拟人发言每次向 AI 要的近邻消息条数
    campaign_persona_context_messages: int = 10

    # ---------- 飞书多维表格回传 ----------
    # 素材群发成功后把消息直链写进表格；凭据为空时整个功能静默关闭
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    # wiki 链接 /wiki/<token>?table=<table_id> 里的两个 token
    feishu_bitable_wiki_token: str = ""
    feishu_bitable_app_token: str = ""
    feishu_bitable_table_id: str = ""
    feishu_bitable_enabled: bool = True
    # 批次跑完后往这个群机器人 webhook 推一条汇总；为空时静默关闭
    feishu_batch_webhook_url: str = ""
    # 每日发布总结（东八区定时汇总推送）；webhook 留空时默认复用 feishu_batch_webhook_url
    feishu_daily_summary_enabled: bool = True
    feishu_daily_summary_webhook_url: str = ""
    feishu_daily_summary_time: str = "21:00"
    feishu_daily_summary_tz: str = "Asia/Shanghai"
    feishu_daily_summary_grace_minutes: int = 60
    # 列名沿用表格里的表头；改表格列名时同步改这里
    feishu_field_time: str = "时间"
    feishu_field_trace: str = "追参编号"
    feishu_field_link: str = "发送链接"
    # 「国家/地区」列现在回传群档案的语言码（en / vi / th …），列名不变
    feishu_field_country: str = "国家/地区"
    # 语言码写哪一列；留空 = 和 feishu_field_country 同一列（表格加独立列时再改这里）
    feishu_field_language: str = ""
    # 该列的真实含义：language=写语言码，country=写映射后的中文国家名（旧行为）
    feishu_country_field_kind: str = "language"
    # 列类型缓存秒数。飞书表格改列类型后不能一直用旧类型拼值，过期就重读
    feishu_fields_cache_ttl: float = 600.0

    # ---------- 账号矩阵：节流与防封 ----------
    # 号龄养号阶梯之外的全局上限（阶梯见 services/throttle.py 的 WARMUP_LADDER）
    throttle_daily_default: int = 200
    # 允许动作的活跃时段（本地时区，闭开区间；8-24 表示 08:00–24:00，0-24 表示全天）
    throttle_active_hours: str = "8-24"
    # 收到 FloodWait 后在原等待时间上额外加的冷却秒数
    throttle_flood_cooldown_seconds: int = 30
    # 单次批量导入的账号上限（防误传十几万行把库打满）
    import_max_accounts: int = 500

    # ---------- 群情报（无感采集） ----------
    # 是否监听入群/退群事件（只写库，不在群里回应任何内容）
    group_intel_watch_enabled: bool = True
    # 采成员时每页拉多少个
    group_intel_page_size: int = 100
    # 页与页之间的间隔秒数（读接口也要有节奏，避免触发风控）
    group_intel_page_interval_seconds: float = 3.0
    # 单个任务最多采多少成员（大群不要一次性拉全量）
    group_intel_max_members_per_task: int = 500

    # ---------- 属性 ----------
    @property
    def cors_origin_list(self) -> List[str]:
        raw = (self.cors_origins or "").strip()
        if not raw or raw == "*":
            return ["*"]
        return [item.strip() for item in raw.split(",") if item.strip()]

    @property
    def fernet_key(self) -> bytes:
        """会话 / Bot Token 的对称加密密钥。"""
        if self.session_encryption_key:
            key = self.session_encryption_key.encode()
            try:
                base64.urlsafe_b64decode(key)
                if len(base64.urlsafe_b64decode(key)) == 32:
                    return key
            except Exception:  # noqa: BLE001 - 非法 key 走派生逻辑
                pass
            digest = hashlib.sha256(self.session_encryption_key.encode()).digest()
            return base64.urlsafe_b64encode(digest)
        digest = hashlib.sha256(self.secret_key.encode()).digest()
        return base64.urlsafe_b64encode(digest)

    @property
    def is_production(self) -> bool:
        return self.environment.lower() in {"production", "prod"}

    def resolve_worker_id(self) -> str:
        if self.worker_id:
            return self.worker_id
        return f"{socket.gethostname()}-{os.getpid()}"

    def webhook_url(self, bot_id: str) -> str:
        base = self.public_base_url.rstrip("/")
        return f"{base}/api/webhook/{bot_id}/{self.webhook_secret}"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
