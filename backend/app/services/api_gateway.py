"""API 开放网关 — Token 请求的 scope 校验与限流 (docs/open-platform-plan.md §4-5)。

evaluate() 是唯一入口: 认证中间件把 Bearer 明文交给它, 得到
放行 / 401 / 403 / 429 的裁决与响应头。UI 会话完全不经过本模块。

规则表按顺序匹配 (方法 + 路径前缀); 未命中 = 不对外开放 (403)。
刻意不放进规则表的: 模拟盘全部端点 (paper 写操作不开放给 Token, 只走 UI 会话)、
SSE 流端点 (EventSource 无法带 Authorization 头,
V2 用短期票据解决)、watchlist/监控规则管理、数据同步、设置 —— 保持最小开放面。
"""
from __future__ import annotations

import os
import threading
import time
from collections import deque
from pathlib import Path

from app.services import api_tokens

# (method, 路径前缀, scope) — method 用 "*" 表示任意; 顺序敏感, 具体规则在前
_RULES: list[tuple[str, str, str]] = [
    # read:market — 行情读取
    ("GET", "/api/kline/instruments/search", "read:market"),
    ("GET", "/api/kline/daily", "read:market"),
    ("GET", "/api/kline/minute", "read:market"),
    ("GET", "/api/kline/minute-range", "read:market"),
    ("GET", "/api/intraday/status", "read:market"),
    ("GET", "/api/intraday/indices", "read:market"),
    ("GET", "/api/index/daily", "read:market"),
    ("GET", "/api/index/minute", "read:market"),
    ("GET", "/api/overview/market", "read:market"),
    ("GET", "/api/screener/market-snapshot", "read:market"),
    # OpenBB 独立研究面只读；无任何交易 scope 或写方法。
    ("GET", "/api/openbb", "read:market"),
    # read:ext — 扩展数据读取 (Key 状态子路径除外, 属管理面)
    ("GET", "/api/ext-data/schema-all", "read:ext"),
    ("GET", "/api/ext-data/schema/", "read:ext"),
    ("GET", "/api/ext-data/", "read:ext"),
    ("GET", "/api/ext-data", "read:ext"),
    # read:analysis — 策略/回测结果/环境/告警 读取
    ("GET", "/api/strategies", "read:analysis"),
    ("GET", "/api/screener/strategies", "read:analysis"),
    ("GET", "/api/screener/cached", "read:analysis"),
    ("GET", "/api/screener/limit-ladder", "read:analysis"),
    ("GET", "/api/backtest/status", "read:analysis"),
    ("GET", "/api/backtest/candidates", "read:analysis"),
    ("GET", "/api/backtest/factor/columns", "read:analysis"),
    ("GET", "/api/regime", "read:analysis"),
    ("GET", "/api/alerts", "read:analysis"),
    ("GET", "/api/news/hot", "read:analysis"),
    ("GET", "/api/news/messages", "read:analysis"),
    ("GET", "/api/news/stocks", "read:analysis"),
    ("GET", "/api/fund-flow/health", "read:analysis"),
    ("GET", "/api/fund-flow/board", "read:analysis"),
    ("GET", "/api/fund-flow/stock/", "read:analysis"),
    ("GET", "/api/fund-flow/intraday", "read:analysis"),
    ("GET", "/api/fund-flow/sectors", "read:analysis"),
    ("GET", "/api/fund-flow/margin", "read:analysis"),
    ("GET", "/api/fund-flow/etf-shares", "read:analysis"),
    # run:backtest — 触发计算任务
    ("POST", "/api/screener/run", "run:backtest"),
    ("POST", "/api/screener/run_preset", "run:backtest"),
    ("POST", "/api/screener/run_all", "run:backtest"),
    ("POST", "/api/backtest/run", "run:backtest"),
    ("POST", "/api/backtest/factor/run", "run:backtest"),
    ("POST", "/api/backtest/factor/batch", "run:backtest"),
    ("POST", "/api/backtest/strategy/run", "run:backtest"),
    # paper:trade — 已整体剥离: 模拟盘 (读+写) 仅面板 UI 会话可用, 不经 Token。
    # 未列入规则表 = 不对外开放 → Bearer 访问 /api/paper* 一律 403 (fail-closed),
    # 即使历史 Token 记录里仍残留 paper:trade scope 也不放行。
    # events — 换取 SSE 短期票据: 任意有效 Token 即可 (票据只继承已有 scope,
    # 不放大权限, 故此处用 "*" 表示"仅需认证", 不做 scope 校验)
    ("POST", "/api/events/ticket", "*"),
    # SSE 流本体: 网关只做标记 (契约可见); 真正凭证是 query 里的票据,
    # 由端点内校验 (EventSource 带不了 Authorization 头)
    ("GET", "/api/events", "*"),
]

# 后缀规则表 — 路径中段含动态段 (如 config_id), 前缀表表达不了"以 X 结尾"语义。
# 限定在 /api/ext-data/ 下, 防止误伤其他路由的巧合后缀。
_SUFFIX_RULES: list[tuple[str, str, str]] = [
    # write:ext — 程序化行数据写入 (结构配置/上传/拉取等管理端点仍不开放)
    ("POST", "/ingest", "write:ext"),
]

_RATE_WINDOW_S = 60.0

# 重计算端点（按 scope 判定）— 在每分钟限流之外，再限制单 Token 的并发。
# run:backtest 覆盖筛股/回测/因子回测/策略回测等触发重计算任务；同一 Token 同时
# 发起多个只在内存里排队/占重任务槽，先堵在这里。默认 1，可设 1~2。
_HEAVY_SCOPES = frozenset({"run:backtest"})
HEAVY_CONCURRENCY_LIMIT = 1
_HEAVY_INFLIGHT: dict[str, int] = {}
_HEAVY_LOCK = threading.Lock()


def rate_limit_per_min() -> int:
    """每 Token 每分钟上限 (env OPEN_API_RATE_LIMIT_PER_MIN, 默认 120, 范围 1~10000)。"""
    try:
        v = int(os.environ.get("OPEN_API_RATE_LIMIT_PER_MIN", "120"))
        return v if 1 <= v <= 10000 else 120
    except ValueError:
        return 120


def heavy_concurrency_limit() -> int:
    """单 Token 重计算并发上限 (env OPEN_API_HEAVY_CONCURRENCY, 范围 1~2, 默认 1)。"""
    try:
        v = int(os.environ.get("OPEN_API_HEAVY_CONCURRENCY", str(HEAVY_CONCURRENCY_LIMIT)))
        return v if 1 <= v <= 2 else HEAVY_CONCURRENCY_LIMIT
    except ValueError:
        return HEAVY_CONCURRENCY_LIMIT


def acquire_heavy_slot(token_id: str) -> tuple[bool, int]:
    """尝试占用一个重计算并发槽。返回 (是否成功, 当前上限)。"""
    limit = heavy_concurrency_limit()
    with _HEAVY_LOCK:
        current = _HEAVY_INFLIGHT.get(token_id, 0)
        if current >= limit:
            return False, limit
        _HEAVY_INFLIGHT[token_id] = current + 1
        return True, limit


def release_heavy_slot(token_id: str) -> None:
    """归还重计算并发槽（幂等：多还不会变负）。"""
    with _HEAVY_LOCK:
        current = _HEAVY_INFLIGHT.get(token_id, 0)
        if current <= 1:
            _HEAVY_INFLIGHT.pop(token_id, None)
        else:
            _HEAVY_INFLIGHT[token_id] = current - 1


def in_flight_heavy(token_id: str) -> int:
    """只读观测某 Token 当前占用的重计算槽数（测试/诊断）。"""
    with _HEAVY_LOCK:
        return _HEAVY_INFLIGHT.get(token_id, 0)


def reset_concurrency_for_tests() -> None:
    with _HEAVY_LOCK:
        _HEAVY_INFLIGHT.clear()


def _api_docs_enabled() -> bool:
    raw = os.environ.get("TSP_ENABLE_API_DOCS", "").strip().lower()
    return raw not in ("", "0", "false", "no", "off")


def _openapi_hint() -> str:
    """403 提示里的清单指引：仅在文档开关打开时才指向 openapi 视图。"""
    if _api_docs_enabled():
        return "；开放清单见 /api/openapi.json?tier=a（交互式文档已开启）"
    return "；交互式文档默认关闭（自托管调试可设 TSP_ENABLE_API_DOCS=1 开启），开放清单以面板「设置 → 开放接口」为准"


def required_scope(method: str, path: str) -> str | None:
    """路径+方法 → 所需 scope; None = 该端点不对外开放。

    返回 "*" 表示仅需有效 Token (不做特定 scope 校验)。
    """
    for m, prefix, scope in _RULES:
        if (m == "*" or m == method) and (path == prefix or path.startswith(prefix.rstrip("/") + "/")):
            # read:ext 域内的拉取 Key 状态子路径属管理面 (脱敏也不外露)
            if scope == "read:ext" and path.endswith("/api-key"):
                return None
            return scope
    if path.startswith("/api/ext-data/"):
        for m, suffix, scope in _SUFFIX_RULES:
            if (m == "*" or m == method) and path.endswith(suffix):
                return scope
    return None


# ── 限流: 进程内滑动窗口 (每 token_id 一个 deque; 重启清零无害) ──
_BUCKETS: dict[str, deque[float]] = {}
_BUCKET_LOCK = threading.Lock()


def _allow(key: str, limit: int) -> tuple[bool, int, int]:
    """返回 (是否放行, 剩余额度, 重试等待秒)。"""
    now = time.monotonic()
    with _BUCKET_LOCK:
        q = _BUCKETS.setdefault(key, deque())
        while q and now - q[0] >= _RATE_WINDOW_S:
            q.popleft()
        if len(q) >= limit:
            retry = max(1, int(_RATE_WINDOW_S - (now - q[0])) + 1)
            return False, 0, retry
        q.append(now)
        return True, limit - len(q), 0


def evaluate(data_dir: Path, method: str, path: str, plaintext: str) -> dict:
    """Token 请求裁决: {status: None=放行 | 401/403/429, detail, headers}。"""
    record = api_tokens.verify_token(data_dir, plaintext)
    if record is None:
        return {"status": 401, "detail": "API Token 无效或已吊销", "headers": {}}

    scope = required_scope(method, path)
    if scope is None:
        return {
            "status": 403,
            "detail": (
                f"该端点 ({method} {path}) 未对外开放：Token 通道只覆盖规则表内的只读查询与回测触发端点，"
                f"其余端点仅面板 UI 会话可用{_openapi_hint()}"
            ),
            "headers": {},
        }
    if scope == "*":
        pass  # 仅需有效 Token (票据签发): 已通过认证, 不校验具体 scope
    elif scope not in record.get("scopes", []):
        held = record.get("scopes", [])
        return {
            "status": 403,
            "detail": (
                f"Token 缺少所需 scope: {scope}（所需权限: {scope}；当前持有: {held or '无'}）；"
                "请在面板「设置 → 开放接口」为 Token 勾选该权限后重试"
            ),
            "headers": {},
        }

    limit = rate_limit_per_min()
    ok, remaining, retry = _allow(record["id"], limit)
    if not ok:
        return {
            "status": 429,
            "detail": f"请求超出限额 ({limit}/分钟), {retry} 秒后重试",
            "headers": {"Retry-After": str(retry)},
        }
    verdict = {
        "status": None,
        "detail": "",
        "headers": {
            "X-RateLimit-Limit": str(limit),
            "X-RateLimit-Remaining": str(remaining),
        },
    }
    if scope in _HEAVY_SCOPES:
        acquired, heavy_limit = acquire_heavy_slot(record["id"])
        if not acquired:
            return {
                "status": 429,
                "detail": (
                    f"该 Token 的重计算请求并发已达上限 ({heavy_limit})，"
                    "请等待当前回测/重计算任务完成后再提交"
                ),
                "headers": {"Retry-After": "1"},
            }
        verdict["release_key"] = record["id"]
    return verdict
