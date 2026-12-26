"""tick-stock-panel MCP 服务器 — 开放接口的 AI 工具桥。

架构 (docs/features.md → 开放接口):
  AI 客户端 (Claude/ZCode/Cursor…) ↔ MCP stdio (JSON-RPC) ↔ 本服务器
  ↔ HTTP + Bearer Token ↔ 面板开放网关 (scope 校验 + 限流)

工具按 TSP_SCOPES 声明暴露 (逗号分隔, 默认 read:market,read:ext,read:analysis);
声明只是"展示哪些工具", 真正的权限裁决在面板网关 — 声明错了只会得到 403。
"""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Annotated

import httpx
from mcp.server.mcpserver import MCPServer
from pydantic import Field

logger = logging.getLogger(__name__)

MCP_TOKEN_PREFIX = "tspmcp_"
MAX_EXT_QUERY_LIMIT = 200
MAX_WRITE_EXT_ROWS = 1000  # 面板 IngestReq.rows 上限 5000；MCP 侧更保守，要求分批
MAX_BACKTEST_SYMBOLS = 50
MIN_BACKTEST_DAYS = 10
MAX_BACKTEST_DAYS = 2000
CN_TZ = timezone(timedelta(hours=8))


def _local_base(raw: str) -> str:
    """只接受显式本机回环源地址并规范化重构 URL，防止 DNS / 代理 / 解析差异转向远端。"""
    match = re.fullmatch(
        r"(https?)://(127\.0\.0\.1|localhost|\[::1\])(?::([0-9]{1,5}))?/?",
        raw.strip(),
        re.ASCII | re.IGNORECASE,
    )
    if not match or (match[3] and not 1 <= int(match[3]) <= 65535):
        raise ValueError("TSP_BASE 仅支持本机回环后端地址，例如 http://127.0.0.1:3018")
    scheme, host, port = match.groups()
    norm_host = "[::1]" if host.lower() == "[::1]" else "127.0.0.1"
    return f"{scheme.lower()}://{norm_host}" + (f":{int(port)}" if port else "")


try:
    BASE = _local_base(os.environ.get("TSP_BASE", "http://127.0.0.1:3018"))
except ValueError as exc:
    raise SystemExit(str(exc)) from None

TOKEN = os.environ.get("TSP_TOKEN", "")
if TOKEN and not TOKEN.startswith(MCP_TOKEN_PREFIX):
    raise SystemExit(
        "TSP_TOKEN 需要本机 MCP 专用令牌 (tspmcp_ 开头)，请在面板「设置 → 开放接口」新建 Token 并启用本机 MCP 隔离"
    )
SCOPES = {s.strip() for s in os.environ.get(
    "TSP_SCOPES", "read:market,read:ext,read:analysis",
).split(",") if s.strip()}

mcp = MCPServer(
    "tick-stock-panel",
    instructions=(
        "A股行情、策略回测与监控面板。标的代码格式 600519.SH / 000001.SZ / 510300.SH;"
        "指数如 000001.SH(上证)。涉及交易/写数据的工具需面板侧授予相应权限。"
    ),
)

_client = httpx.Client(
    base_url=BASE,
    trust_env=False,
    follow_redirects=False,
    headers={
        "Authorization": f"Bearer {TOKEN}",
        "X-TSP-Channel": "mcp",
    },
    timeout=60.0,
)


def _call(method: str, path: str, **kw) -> str:
    """调面板开放接口; 非 2xx 返回可读错误 (LLM 能据此纠正参数)。"""
    if not TOKEN:
        return "错误: 未设置 TSP_TOKEN (面板 → 设置 → 开放接口 → 新建本机 MCP 专用令牌 tspmcp_)"
    if not TOKEN.startswith(MCP_TOKEN_PREFIX):
        return "错误: TSP_TOKEN 必须是本机 MCP 专用令牌 (tspmcp_ 开头)"
    try:
        r = _client.request(method, path, **kw)
        r.raise_for_status()
        return r.text
    except httpx.HTTPStatusError as e:
        try:
            detail = e.response.json().get("detail", e.response.text[:200])
        except Exception:  # noqa: BLE001
            detail = e.response.text[:200]
        return f"HTTP {e.response.status_code}: {detail}"
    except httpx.HTTPError as e:
        return f"连接失败 ({BASE}): {e}"


def _has(scope: str) -> bool:
    return scope in SCOPES


# ── read:market 行情 ──────────────────────────────────

if _has("read:market"):

    @mcp.tool()
    def search_instrument(query: str, limit: int = 8) -> str:
        """按代码/名称/拼音首字母搜索标的, 返回 symbol+名称 (后续工具的 symbol 从这里来)。"""
        return _call("GET", "/api/kline/instruments/search", params={"q": query, "limit": limit})

    @mcp.tool()
    def get_kline(
        symbol: str,
        days: Annotated[int, Field(ge=10, le=2000)] = 120,
        limit: int | None = None,
    ) -> str:
        """标的日K (前复权): date/open/high/low/close/volume/amount, 最新在后。

        days: 最近交易日数量，取值 10..2000（默认 120），对应 /api/kline/daily 的 days 参数。
        limit: 已弃用旧别名；仅在未传非默认 days 时映射为 days（仍按 10..2000 校验）。
        """
        if limit is not None:
            logger.warning(
                "get_kline: 参数 limit 已弃用，请改用 days（收到 limit=%r, days=%r）",
                limit,
                days,
            )
            if days == 120:
                days = limit
        if isinstance(days, bool) or not isinstance(days, int) or not 10 <= days <= 2000:
            return "错误: days 必须是 10..2000 的整数（默认 120）"
        return _call("GET", "/api/kline/daily", params={"symbol": symbol, "days": days})

    @mcp.tool()
    def get_index_kline(symbol: str = "000001.SH", days: int = 60) -> str:
        """指数日K, 如 000001.SH 上证指数 / 399006.SZ 创业板指。"""
        return _call("GET", "/api/index/daily", params={"symbol": symbol, "days": days})

    @mcp.tool()
    def get_market_overview() -> str:
        """市场总览: 快照日期、涨跌家数、成交额、涨停/连板统计、情绪指标、行情源状态。"""
        return _call("GET", "/api/overview/market")


# ── read:analysis 策略/环境/告警 ───────────────────────

if _has("read:analysis"):

    @mcp.tool()
    def get_regime_state() -> str:
        """最新市场环境 (情绪周期阶段/环境分), 大盘择时判断的一手口径。"""
        return _call("GET", "/api/regime/latest")

    @mcp.tool()
    def list_strategies() -> str:
        """策略清单 (内置+自定义): id/名称/标签/描述 — run_backtest 的 strategy_id 从这里来。"""
        return _call("GET", "/api/strategies")

    @mcp.tool()
    def get_strategy_detail(strategy_id: str) -> str:
        """单个策略的完整定义 (信号条件/参数/评分)。"""
        return _call("GET", f"/api/strategies/{strategy_id}")

    @mcp.tool()
    def get_recent_alerts(limit: int = 20) -> str:
        """最近触发的监控告警 (信号/规则/异动, 时间倒序, 最多 7 天)。"""
        return _call("GET", "/api/alerts", params={"limit": limit})


# ── read:ext / write:ext 扩展数据 ─────────────────────

if _has("read:ext"):

    @mcp.tool()
    def list_ext_tables() -> str:
        """扩展表清单 (用户接入的自有数据表): id/名称/模式/字段。"""
        return _call("GET", "/api/ext-data")

    @mcp.tool()
    def query_ext_table(
        table: str,
        filter: str | None = None,
        limit: Annotated[int, Field(ge=1, le=MAX_EXT_QUERY_LIMIT)] = 20,
    ) -> str:
        """查询扩展表行数据。limit 取值 1..200（默认 20）。filter 形如 "字段:值1|值2" (可重复传多个条件参数)。"""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_EXT_QUERY_LIMIT:
            return f"错误: limit 必须是 1..{MAX_EXT_QUERY_LIMIT} 的整数（默认 20）"
        params: dict = {"limit": limit}
        if filter:
            params["filter"] = filter
        return _call("GET", f"/api/ext-data/{table}/rows", params=params)

if _has("write:ext"):

    @mcp.tool()
    def write_ext_rows(
        table: str,
        rows: Annotated[list[dict], Field(max_length=MAX_WRITE_EXT_ROWS)],
    ) -> str:
        """向扩展表写入行数据 (会进入策略/回测数据面)。rows 每行须含表定义的必填字段；单批最多 1000 行，更多请分批写入。"""
        if not isinstance(rows, list) or len(rows) > MAX_WRITE_EXT_ROWS:
            count = len(rows) if isinstance(rows, list) else "非数组"
            return f"错误: rows 单批最多 {MAX_WRITE_EXT_ROWS} 行（当前 {count}），请分批写入"
        return _call("POST", f"/api/ext-data/{table}/ingest", json={"rows": rows})


# ── run:backtest 回测 ─────────────────────────────────

if _has("run:backtest"):

    @mcp.tool()
    def run_backtest(
        strategy_id: str,
        symbols: Annotated[list[str], Field(min_length=1, max_length=MAX_BACKTEST_SYMBOLS)],
        days: Annotated[int, Field(ge=MIN_BACKTEST_DAYS, le=MAX_BACKTEST_DAYS)] = 90,
    ) -> str:
        """对指定标的跑策略回测 (纯 Polars 引擎), 返回指标/回合/净值。

        symbols: 原始入参数组 1..50 只（与 JSON Schema 的 maxItems=50 一致）；
            发往后端前做保序去重。越限或全空直接返回错误，不发请求。
        days: 回测窗口天数，取值 10..2000（默认 90）；窗口别太大, 90~365 天为宜。
        """
        if (
            isinstance(days, bool)
            or not isinstance(days, int)
            or not MIN_BACKTEST_DAYS <= days <= MAX_BACKTEST_DAYS
        ):
            return "错误: days 必须是 10..2000 的整数（默认 90）"
        if not isinstance(symbols, list):
            return (
                f"错误: symbols 必须是股票代码数组"
                f"（原始入参数组 1..{MAX_BACKTEST_SYMBOLS} 只）"
            )
        if len(symbols) > MAX_BACKTEST_SYMBOLS:
            return (
                f"错误: symbols 原始入参数组最多 {MAX_BACKTEST_SYMBOLS} 只"
                f"（当前 {len(symbols)} 只），请分批回测"
            )
        deduped: list[str] = []
        seen: set[str] = set()
        for raw in symbols:
            if not isinstance(raw, str):
                return (
                    f"错误: symbols 每项必须是股票代码字符串"
                    f"（原始入参数组 1..{MAX_BACKTEST_SYMBOLS} 只）"
                )
            symbol = raw.strip()
            if not symbol:
                return (
                    f"错误: symbols 里的股票代码不能为空"
                    f"（原始入参数组 1..{MAX_BACKTEST_SYMBOLS} 只）"
                )
            if symbol in seen:
                continue
            seen.add(symbol)
            deduped.append(symbol)
        if not deduped:
            return (
                f"错误: symbols 至少需要 1 只股票"
                f"（原始入参数组 1..{MAX_BACKTEST_SYMBOLS} 只）"
            )
        end = datetime.now(CN_TZ).date()
        start = end - timedelta(days=days)
        return _call(
            "POST",
            "/api/backtest/strategy/run",
            json={
                "strategy_id": strategy_id,
                "symbols": deduped,
                "start": start.isoformat(),
                "end": end.isoformat(),
            },
            # 长耗时计算接口：对齐前端 COMPUTE_REQUEST_TIMEOUT_MS=300_000，不能沿用全局 60s。
            timeout=300.0,
        )


def main() -> None:
    if not TOKEN:
        raise SystemExit("未设置 TSP_TOKEN，请在面板「设置 → 开放接口」新建本机 MCP 专用令牌 (tspmcp_)")
    mcp.run(transport="stdio")  # stdio 传输, 由 MCP 客户端拉起


if __name__ == "__main__":
    main()
