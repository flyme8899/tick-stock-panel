"""全局配置 — 从环境变量 / .env 读取。"""
from __future__ import annotations

import math
import os
import sys
from pathlib import Path

from pydantic import AliasChoices, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# ── 运行环境检测 ──────────────────────────────────────────
# PyInstaller 打包后: __file__ 指向临时解压目录 _MEIPASS, 不能作为路径基准。
# 此时:
#   - 只读资源 (tiers.yaml / 前端 dist) 放在 _MEIPASS 内
#   - 可写用户数据 (data_dir) 放在可执行文件旁的用户目录
# 非 frozen 模式 (开发/Docker): 保持原有 __file__ 推导, 行为完全不变。
_IS_FROZEN = getattr(sys, "frozen", False)


def _user_data_root() -> Path:
    """桌面版用户数据根目录。

    定位策略 (按优先级):
      1. 环境变量 DATA_DIR (pydantic-settings 自动注入到 settings.data_dir, 不在此处理)
      2. 打包桌面版: exe 同级的 data/ 子目录 (<安装目录>/data/)
         —— 与程序同处一个总目录 (用户选择的安装目录), 视觉直观, 便于备份/迁移。
      3. 非 frozen (开发模式): 项目根 data/

    为什么不用 platformdirs 默认 (%LOCALAPPDATA%) 作为主路径:
      - 落在 C 盘系统目录, 用户不易察觉, 占系统盘空间
      - 用户期望「数据跟随程序」(便于备份/迁移)
    为什么放 {app}/data (exe 旁的 data/) 而非 {app} 外的兄弟目录:
      - 用户体验: 用户选了安装目录, 自然期望「程序和数据都在这」, 单一总目录更直观。
      - 数据安全: Inno Setup 覆盖安装(升级)时只往 {app} 写新程序文件, 不会清空
        目录里不在安装清单上的运行时文件 (data/ 即此类), 故覆盖安装不丢数据。
        (注意: 卸载时需在 .iss 中豁免 data/, 见 packaging/tsp.iss 的 [UninstallDelete]。)
    旧版本数据迁移: 见 DataStore._migrate_legacy_data_dir(), 老用户首次启动自动搬迁。
    """
    # 打包桌面版: exe 同级的 data/ 子目录 (与程序同一总目录, 覆盖安装不丢数据)
    if _IS_FROZEN:
        exe_dir = Path(sys.executable).resolve().parent
        return exe_dir / "data"

    # 开发模式: 项目根 data/
    return _PROJECT_ROOT / "data"


def _resource_root() -> Path:
    """只读资源根目录。

    frozen: PyInstaller 解压目录 (_MEIPASS)
    非 frozen: 项目根目录 (源码树)
    """
    if _IS_FROZEN:
        # sys._MEIPASS 是 PyInstaller 注入的解压根
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    return Path(__file__).resolve().parent.parent.parent


def _project_root() -> Path:
    """项目根目录 (非 frozen 用)。"""
    return Path(__file__).resolve().parent.parent.parent


_PROJECT_ROOT = _project_root()
_RESOURCE_ROOT = _resource_root()
_ENV_FILE = Path(
    os.environ.get(
        "TICKFLOW_ENV_FILE",
        str(_RESOURCE_ROOT / ".env") if not _IS_FROZEN else ".env",
    )
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(_ENV_FILE),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # TickFlow
    tickflow_api_key: str = Field(default="", description="留空启用 free 模式")

    # AI
    ai_provider: str = "openai_compat"
    ai_base_url: str = "https://llm.runninghub.ai/v1"
    ai_api_key: str = ""
    ai_model: str = "openai/gpt-6-astra-saver"
    ai_codex_command: str = "codex"
    ai_codex_reasoning_effort: str = ""
    # 默认浏览器风格 UA,绕过 Cloudflare 等 CDN/WAF 的 Bot 拦截(Issue #8)。
    # 用户可在 AI 设置页按需修改。
    ai_user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    )
    # AI 输出上限 (max_tokens) 与输入上下文窗口上限 (约 token)。
    # 任务级 max_tokens 会被钳制到 ai_max_output_tokens; 输入估算超出上下文窗口时给出明确报错。
    # 钳制仅封顶不放大: 现有任务最多请求 4500, 上调默认值只影响用户自行调高任务上限的场景。
    # 上下文 128000 对齐当前主流模型底线 (GPT/Claude/GLM/DeepSeek/Kimi 均 ≥128k); 可在 AI 设置里调整。
    ai_max_output_tokens: int = 16384
    ai_context_window: int = 128000
    # AI 助手工具轮次检查点: 连续 N 轮工具调用未完成时弹「继续/停止」卡; 0=不检查。
    ai_round_checkpoint: int = 100

    # Server
    host: str = "0.0.0.0"
    port: int = 3018
    log_level: str = "INFO"
    backtest_range_guard: bool = False
    backtest_matrix_disk_cache_enabled: bool = True
    backtest_matrix_cache_max_mb: int = 512
    backtest_matrix_cache_prewarm: bool = True
    backtest_matrix_cache_prewarm_years: int = 5

    # 轻量性能护栏（Wave 2 PR-5）：内存预算（0..64 GiB，0=自动探测 cgroup 或安全禁用）与因子物化缓存
    memory_budget_gb: float = Field(
        default=0.0,
        validation_alias=AliasChoices("TSP_MEMORY_BUDGET_GB", "MEMORY_BUDGET_GB", "memory_budget_gb"),
    )
    memory_budget_timeout_s: float = Field(
        default=30.0,
        validation_alias=AliasChoices(
            "TSP_MEMORY_BUDGET_TIMEOUT_S",
            "MEMORY_BUDGET_TIMEOUT_S",
            "memory_budget_timeout_s",
        ),
    )
    factor_materialize_cache_enabled: bool = Field(
        default=True,
        validation_alias=AliasChoices(
            "TSP_FACTOR_CACHE_ENABLED",
            "FACTOR_MATERIALIZE_CACHE_ENABLED",
            "factor_materialize_cache_enabled",
        ),
    )
    factor_materialize_cache_max_entries: int = Field(
        default=256,
        validation_alias=AliasChoices(
            "TSP_FACTOR_CACHE_MAX_ENTRIES",
            "FACTOR_MATERIALIZE_CACHE_MAX_ENTRIES",
            "factor_materialize_cache_max_entries",
        ),
    )
    factor_materialize_cache_max_mb: int = Field(
        default=256,
        validation_alias=AliasChoices(
            "TSP_FACTOR_CACHE_MAX_MB",
            "FACTOR_MATERIALIZE_CACHE_MAX_MB",
            "factor_materialize_cache_max_mb",
        ),
    )
    factor_materialize_cache_min_rows: int = Field(
        default=50_000,
        validation_alias=AliasChoices(
            "TSP_FACTOR_CACHE_MIN_ROWS",
            "FACTOR_MATERIALIZE_CACHE_MIN_ROWS",
            "factor_materialize_cache_min_rows",
        ),
    )
    factor_materialize_cache_disk_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "TSP_FACTOR_CACHE_DISK_ENABLED",
            "FACTOR_MATERIALIZE_CACHE_DISK_ENABLED",
            "factor_materialize_cache_disk_enabled",
        ),
    )

    # polars collect 并发闸 — polars 共享执行器在多线程并发 collect 下存在死锁
    # (上游 #24448/#25754 同族), 限流并发是社区验证的缓解手段。background 限额
    # 保证预热/增量等后台计算不占满闸位饿死页面读请求。
    polars_collect_permits: int = 4
    polars_collect_background_permits: int = 2

    # 后端自愈看门狗 — 探测 collect 闸与全局写锁, 连续失败即退出交由
    # supervisor 拉起 (见 app/watchdog.py)。误伤防护靠保守阈值。
    # 环境变量 WATCHDOG_FAILURE_THRESHOLD / WATCHDOG_INTERVAL_S /
    # WATCHDOG_PROBE_TIMEOUT_S / WATCHDOG_ENABLED 由下面的字段读入。
    watchdog_enabled: bool = Field(
        default=True,
        validation_alias=AliasChoices("WATCHDOG_ENABLED", "watchdog_enabled"),
    )
    watchdog_interval_s: float = Field(
        default=30.0,
        validation_alias=AliasChoices("WATCHDOG_INTERVAL_S", "watchdog_interval_s"),
    )
    watchdog_probe_timeout_s: float = Field(
        default=15.0,
        validation_alias=AliasChoices("WATCHDOG_PROBE_TIMEOUT_S", "watchdog_probe_timeout_s"),
    )
    watchdog_failure_threshold: int = Field(
        default=2,
        validation_alias=AliasChoices("WATCHDOG_FAILURE_THRESHOLD", "watchdog_failure_threshold"),
    )

    # 策略批量执行 (run_all / 策略页全量跑) 的并发 worker 上限。实测 2026-09-07:
    # polars eager 操作内部已多线程并行, 外层再并发 4 worker 属超订, 41 策略
    # 299.6s 慢于串行 — 默认 1 (串行)。保留开关供配合 POLARS_MAX_THREADS 调优实验。
    strategy_run_all_workers: int = 1

    # run_all 渐进式返回: HTTP 同步等待时限 (秒)。策略按历史耗时升序执行,
    # 到点后已算完的随响应返回, 未算完的转后台继续算并逐个写入策略缓存,
    # 前端轮询 cached-summary 点亮卡片。0 = 关闭 (整段阻塞, 旧行为)。
    strategy_run_all_first_return_s: float = 15.0

    # 资讯采集。来源默认关闭；页面偏好或 NEWS_<来源>_ENABLED 打开。
    # ima 缺凭据、钉钉或知识星球缺群号、SEC 缺带邮箱的 User-Agent 时，即使打开也保持关闭。
    ima_client_id: str = ""
    ima_api_key: str = ""
    ima_kb_id: str = ""
    ima_kb_name: str = "【爱分享】的财经资讯"
    # 个人知识库里的券商研报全文。ID 只从环境变量来，不写死在代码里。
    ima_research_kb_id: str = ""
    ima_research_times: str = "06:30,08:30"
    news_ima_research_enabled: str = ""
    dingtalk_webhook_url: str = ""
    dingtalk_secret: str = ""
    # BSS **命中**钉钉通道(P-ding-later)。独立键, 与上面的资讯/定义态/狙击共群、
    # 以及 DSA_REVIEW_* 复盘通道都**不相通**。留空 = 命中拒发
    # (reason=hits_webhook_not_configured), **不会**回落 dingtalk_webhook_url。
    # 注意: 本字段只是"能不能发"的配置位, 不是"要不要发"的开关 —— 没有额外的
    # enable 旗标, URL 非空即门(对标 DSA_REVIEW_*)。
    buy_sell_signals_hits_dingtalk_webhook_url: str = ""
    buy_sell_signals_hits_dingtalk_secret: str = ""
    news_dsa_feed_token: str = ""
    news_cls_enabled: str = ""
    news_wscn_enabled: str = ""
    # 留空时格隆汇默认打开，见 news.config.source_enabled。false 才关闭。
    news_glh_enabled: str = ""
    news_ima_enabled: str = ""
    news_dws_enabled: str = ""
    news_zsxq_enabled: str = ""
    news_cnbc_enabled: str = ""
    news_marketwatch_enabled: str = ""
    news_wsj_enabled: str = ""
    news_bloomberg_enabled: str = ""
    news_scmp_enabled: str = ""
    news_reuters_enabled: str = ""
    news_reddit_enabled: str = ""
    # 逗号分隔。留空时采集用 wallstreetbets,stocks,investing。
    news_reddit_subreddits: str = ""
    # 预留。当前采集不换 token，请求里也不带 Authorization。
    reddit_client_id: str = ""
    reddit_client_secret: str = ""
    news_sec_enabled: str = ""
    # 例：TSP-News ops@example.com。不含邮箱时 SEC 来源保持未配置。
    sec_user_agent: str = ""
    news_llm_extract: str = ""
    news_dws_group_id: str = ""
    # 单个星球号，或逗号分隔的多个星球号。名称用 news_zsxq_groups。
    news_zsxq_group_id: str = ""
    # 「星球号:名称」逗号分隔。非空时优先于 news_zsxq_group_id。
    news_zsxq_groups: str = ""
    # 留空时下载帖子里的 PDF 研报。false 才关闭。mp3、xlsx 仍只记元数据。
    news_zsxq_files_enabled: str = ""
    news_zsxq_files_max_mb: str = ""
    news_zsxq_files_per_round: str = ""
    news_zsxq_files_gap_ms: str = ""
    news_zsxq_files_keep_days: str = ""
    news_zsxq_files_max_total_mb: str = ""
    # true 时正文写入研报库后删除 PDF。留空则保留文件，另有天数和总量上限。
    news_zsxq_files_delete_after: str = ""
    # 扫描版 PDF 每轮 OCR 上限。0 关闭。北京时间 09:15–15:05 不跑。
    news_zsxq_ocr_max_per_round: str = ""
    news_etf_flow_enabled: str = ""
    # ETF 申赎表格的视觉模型。和上面的 ai_api_key / ai_model 分开，避免把文本模型当成视觉模型。
    vision_ai_api_key: str = ""
    vision_ai_base_url: str = "https://tokenhub.tencentmaas.com/v1"
    vision_ai_model: str = "deepseek/deepseek-v4-flash-vision-exp"
    # 微信申赎稿的 DeepSeek Fetch 兜底。开关默认关；密钥只给这个兜底用。
    etf_flow_fetch_fallback: str = ""
    deepseek_api_key: str = ""
    # 钉钉推送默认全关。总开关和每一类都要打开才会发。
    news_push_enabled: str = ""
    news_push_hot_enabled: str = ""
    news_push_abnormal_enabled: str = ""
    news_push_t_enabled: str = ""
    news_push_abnormal_include_hot: str = ""
    news_push_t_include_positions: str = ""
    news_push_premarket: str = "08:45"
    news_push_postclose: str = "15:40"
    news_push_top_n: int = 5
    news_push_min_stories: int = 2
    news_push_score_jump: float = 0.5
    news_push_hot_cooldown_min: int = 30
    news_push_symbol_cooldown_min: int = 30
    news_push_t_cooldown_min: int = 60
    news_push_t_range_cooldown_min: int = 60
    news_push_t_range_once_per_day: str = ""
    news_push_t_daily_cap: int = 20

    # Auth — 首次启动时预置访问密码(明文, 仅用于初始化, 详见 services/auth.bootstrap_from_env)
    # 公网服务器部署时免去 SSH 端口转发设密码的麻烦。写入 auth.json(哈希)后即不再读取。
    auth_password: str = ""
    # 多用户账号。空 = data/users.json。可为 JSON 文件路径，或内联 JSON（只放哈希）。
    auth_users: str = ""
    # 可信反向代理 IP/CIDR 白名单 (逗号分隔, 默认仅本机回环; 设为空或 "none" 表示不信任任何 XFF)。
    trusted_proxy_ips: str = Field(
        default="127.0.0.0/8,::1/128",
        validation_alias=AliasChoices("TRUSTED_PROXY_IPS", "trusted_proxy_ips"),
    )
    # 可选 CORS 允许来源白名单 (逗号分隔, 默认为空 = 仅同源访问; 兼容 TSP_CORS_ORIGINS / CORS_ALLOW_ORIGINS)。
    cors_allow_origins: str = Field(
        default="",
        validation_alias=AliasChoices("TSP_CORS_ORIGINS", "CORS_ALLOW_ORIGINS", "cors_allow_origins"),
    )

    # Data — frozen: exe 同级 data/ 子目录; 非 frozen: 项目根 data/
    # (均可被环境变量 DATA_DIR 覆盖, pydantic-settings 自动注入)
    data_dir: Path = _user_data_root()

    # tiers.yaml 路径 — frozen: 资源目录内; 非 frozen: 项目根目录
    tiers_yaml: Path = _RESOURCE_ROOT / "tiers.yaml" if _IS_FROZEN else _PROJECT_ROOT / "tiers.yaml"

    # 静态文件(前端 dist) — frozen: 资源目录的 static/; 非 frozen: frontend/dist
    static_dir: Path = _RESOURCE_ROOT / "static" if _IS_FROZEN else (_PROJECT_ROOT / "frontend" / "dist")

    @model_validator(mode="after")
    def _resolve_paths(self) -> Settings:
        """确保 data_dir 是绝对路径（环境变量传入的相对路径基于项目根目录解析）。"""
        if not self.data_dir.is_absolute():
            # 相对路径基于项目根目录解析，而非 CWD
            self.data_dir = (_PROJECT_ROOT / self.data_dir).resolve()
        if self.backtest_matrix_cache_max_mb <= 0:
            raise ValueError("backtest_matrix_cache_max_mb must be positive")
        if self.backtest_matrix_cache_prewarm_years <= 0:
            raise ValueError("backtest_matrix_cache_prewarm_years must be positive")
        if self.ai_max_output_tokens <= 0:
            raise ValueError("ai_max_output_tokens must be positive")
        if self.ai_context_window <= 0:
            raise ValueError("ai_context_window must be positive")
        if self.polars_collect_permits < 2:
            raise ValueError("polars_collect_permits must be >= 2")
        if not 1 <= self.polars_collect_background_permits < self.polars_collect_permits:
            raise ValueError(
                "polars_collect_background_permits must be in [1, polars_collect_permits)"
            )
        if self.watchdog_interval_s <= 0 or self.watchdog_probe_timeout_s <= 0:
            raise ValueError("watchdog intervals must be positive")
        if self.watchdog_failure_threshold < 1:
            raise ValueError("watchdog_failure_threshold must be >= 1")
        if self.strategy_run_all_workers < 1:
            raise ValueError("strategy_run_all_workers must be >= 1")
        if self.strategy_run_all_first_return_s < 0:
            raise ValueError("strategy_run_all_first_return_s must be >= 0")
        if not math.isfinite(self.memory_budget_gb) or self.memory_budget_gb < 0:
            raise ValueError("memory_budget_gb must be finite and >= 0")
        if self.memory_budget_gb > 64.0:
            self.memory_budget_gb = 64.0
        if not math.isfinite(self.memory_budget_timeout_s) or self.memory_budget_timeout_s < 0:
            raise ValueError("memory_budget_timeout_s must be finite and >= 0")
        if self.factor_materialize_cache_max_entries < 1:
            raise ValueError("factor_materialize_cache_max_entries must be >= 1")
        if self.factor_materialize_cache_max_mb < 1:
            raise ValueError("factor_materialize_cache_max_mb must be >= 1")
        if self.factor_materialize_cache_min_rows < 0:
            raise ValueError("factor_materialize_cache_min_rows must be >= 0")
        return self

    @property
    def use_free_mode(self) -> bool:
        """是否走 Free 模式。优先看 secrets.json,其次看 .env。"""
        from app import secrets_store
        return not secrets_store.get_tickflow_key()


settings = Settings()
