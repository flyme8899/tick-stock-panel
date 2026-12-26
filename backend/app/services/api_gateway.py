"""API 开放网关 — Token 请求的 scope 校验与限流 (docs/open-platform-plan.md §4-5)。

evaluate() 是唯一入口: 认证中间件把 Bearer 明文交给它, 得到
放行 / 401 / 403 / 429 的裁决与响应头。UI 会话完全不经过本模块。

规则表按顺序匹配 (方法 + 路径前缀); 未命中 = 不对外开放 (403)。
刻意不放进规则表的: 模拟盘全部端点 (paper 写操作不开放给 Token, 只走 UI 会话)、
SSE 流端点 (EventSource 无法带 Authorization 头,
V2 用短期票据解决)、watchlist/监控规则管理、数据同步、设置 —— 保持最小开放面。
"""
from __future__ import annotations

import ipaddress
import logging
import os
import re
import threading
import time
from collections import deque
from functools import lru_cache
from pathlib import Path

from app.services import api_tokens

logger = logging.getLogger(__name__)

_RFC1918_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
_IPV6_ULA_NET = ipaddress.ip_network("fc00::/7")
_BRACKETED_IPV6_RE = re.compile(r"^\[([^\]]+)\](?::([0-9]{1,5}))?$")
DEFAULT_TRUSTED_PROXY_IPS = "127.0.0.0/8,::1/128"
_DISABLE_TRUSTED_PROXY_VALUES = frozenset({"", "none", "off", "false", "disabled"})
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


def parse_ip(host: str | None) -> IPAddress | None:
    """规范化解析 IP (支持 IPv4、IPv6、IPv4-mapped IPv6 及带端口格式)。

    解析失败返回 None (fail-closed)。IPv4-mapped IPv6 (如 ::ffff:127.0.0.1) 统一
    解包为对应 IPv4Address, 防止回环/可信代理/内网判断出现双轨口径差异。
    """
    if not host:
        return None
    raw = host.strip()
    if not raw:
        return None
    if raw.startswith("["):
        match = _BRACKETED_IPV6_RE.match(raw)
        if not match:
            return None
        port_str = match.group(2)
        if port_str is not None and not 1 <= int(port_str) <= 65535:
            return None
        raw = match.group(1)
    elif raw.count(":") == 1:
        ip_part, port_part = raw.rsplit(":", 1)
        if not port_part.isascii() or not port_part.isdigit() or not 1 <= int(port_part) <= 65535:
            return None
        try:
            return ipaddress.IPv4Address(ip_part)
        except ValueError:
            return None
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def is_loopback(host: str | None) -> bool:
    """是否本机回环地址: localhost / 127.0.0.0/8 / ::1 (含 ::ffff:127.x)。"""
    if not host:
        return False
    if host.strip().lower() == "localhost":
        return True
    addr = parse_ip(host)
    return addr is not None and addr.is_loopback


def is_local_network(host: str | None) -> bool:
    """是否本机或内网地址: localhost / 回环 / RFC1918 / IPv6 ULA (含 IPv4-mapped IPv6)。"""
    if not host:
        return False
    if host.strip().lower() == "localhost":
        return True
    addr = parse_ip(host)
    if addr is None:
        return False
    if addr.is_loopback:
        return True
    if isinstance(addr, ipaddress.IPv4Address):
        return any(addr in net for net in _RFC1918_NETS)
    return addr in _IPV6_ULA_NET


@lru_cache(maxsize=64)
def parse_trusted_proxies(raw: str) -> tuple[IPNetwork, ...]:
    """解析逗号分隔的可信代理 IP/CIDR 白名单。非法项告警并跳过 (fail-closed)。"""
    cleaned = raw.strip()
    if cleaned.lower() in _DISABLE_TRUSTED_PROXY_VALUES:
        return ()
    nets: list[IPNetwork] = []
    for item in cleaned.split(","):
        token = item.strip()
        if not token:
            continue
        addr = parse_ip(token)
        if addr is not None:
            nets.append(ipaddress.ip_network(f"{addr}/{addr.max_prefixlen}", strict=False))
            continue
        try:
            net = ipaddress.ip_network(token, strict=False)
        except ValueError:
            logger.warning("忽略无效 TRUSTED_PROXY_IPS 条目: %r", token)
            continue
        if (
            isinstance(net, ipaddress.IPv6Network)
            and net.network_address.ipv4_mapped is not None
            and net.prefixlen >= 96
        ):
            nets.append(
                ipaddress.IPv4Network(
                    (net.network_address.ipv4_mapped, net.prefixlen - 96),
                    strict=False,
                )
            )
        else:
            nets.append(net)
    return tuple(nets)


def trusted_proxy_networks() -> tuple[IPNetwork, ...]:
    """当前生效的可信代理网段集合。

    环境变量 TRUSTED_PROXY_IPS 优先 (动态读取, 便于测试与运行期覆盖); 未设时读
    settings.trusted_proxy_ips (默认仅本机回环 127.0.0.0/8,::1/128)。
    显式设为 "" / "none" / "off" 时返回空集合 (完全不采信任何 XFF)。
    """
    if "TRUSTED_PROXY_IPS" in os.environ:
        raw = os.environ["TRUSTED_PROXY_IPS"]
    else:
        from app.config import settings
        raw = settings.trusted_proxy_ips
    return parse_trusted_proxies(raw)


def _addr_in_networks(addr: IPAddress, networks: tuple[IPNetwork, ...]) -> bool:
    return any(addr.version == net.version and addr in net for net in networks)


def is_trusted_proxy(
    host: str | None,
    networks: tuple[IPNetwork, ...] | None = None,
) -> bool:
    """判断直连 peer 或跳点 IP 是否位于可信代理集合内。"""
    addr = parse_ip(host)
    if addr is None:
        return False
    nets = trusted_proxy_networks() if networks is None else networks
    return _addr_in_networks(addr, nets)


def resolve_client_ip(
    direct_host: str | None,
    xff_values: list[str] | tuple[str, ...] | None = None,
    *,
    trusted_networks: tuple[IPNetwork, ...] | None = None,
) -> str:
    """按可信代理集合从右向左剥离 X-Forwarded-For, 还原真实客户端 IP。

    规则:
      1. 直连 peer 必须先规范化 (IPv4-mapped IPv6 → IPv4), 仅当其属于可信代理集合时
         才解析 XFF; 否则忽略 XFF, 直接返回规范化后的直连 peer。
      2. 存在多条 X-Forwarded-For 头时按接收顺序拼接后以逗号拆分, 从右向左逐跳剥离
         可信代理, 取首个不在可信代理集合内的 IP 作为真实客户端 IP。
      3. 右向扫描遇到格式异常的跳点、或可信代理传入空/纯逗号 X-Forwarded-For 时,
         立即 fail-closed 返回 "unknown", 绝不退回直连 peer 或采信左端伪造值。
      4. 所有跳点均为合法可信代理时返回最左端规范化跳点。
    """
    direct = (direct_host or "").strip()
    direct_addr = parse_ip(direct)
    direct_norm = str(direct_addr) if direct_addr is not None else (direct or "unknown")
    if direct_addr is None or not xff_values:
        return direct_norm
    nets = trusted_proxy_networks() if trusted_networks is None else trusted_networks
    if not nets or not _addr_in_networks(direct_addr, nets):
        return direct_norm

    hops: list[str] = []
    for header in xff_values:
        if not header:
            continue
        for part in header.split(","):
            hop = part.strip()
            if hop:
                hops.append(hop)
    if not hops:
        return "unknown"

    for hop in reversed(hops):
        addr = parse_ip(hop)
        if addr is None:
            return "unknown"
        if not _addr_in_networks(addr, nets):
            return str(addr)
    first_addr = parse_ip(hops[0])
    return str(first_addr) if first_addr is not None else "unknown"


def split_cors_origins(raw: str) -> list[str]:
    """逗号分隔的来源列表 → 去空白、去尾部斜杠、去空项。"""
    return [item.strip().rstrip("/") for item in raw.split(",") if item.strip()]


def configured_cors_origins() -> list[str]:
    """读取当前配置的 CORS 允许来源列表 (默认空 = 仅同源)。

    优先级: TSP_CORS_ORIGINS > CORS_ALLOW_ORIGINS > settings.cors_allow_origins。
    """
    if "TSP_CORS_ORIGINS" in os.environ:
        raw = os.environ["TSP_CORS_ORIGINS"].strip()
    elif "CORS_ALLOW_ORIGINS" in os.environ:
        raw = os.environ["CORS_ALLOW_ORIGINS"].strip()
    else:
        from app.config import settings
        raw = settings.cors_allow_origins.strip()
    if not raw:
        return []
    return split_cors_origins(raw)


def explicit_cors_origins() -> tuple[str, ...]:
    """返回排除通配 '*' 后的显式 CORS 白名单 (用于管理面与 CSRF 跨站校验)。"""
    return tuple(
        origin for origin in configured_cors_origins()
        if origin != "*" and origin.lower() != "null"
    )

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


def evaluate(
    data_dir: Path,
    method: str,
    path: str,
    plaintext: str,
    *,
    direct_loopback: bool = False,
    mcp_channel: bool = False,
) -> dict:
    """Token 请求裁决: {status: None=放行 | 401/403/429, detail, headers}。

    本机 MCP 专用隔离:
      - tspmcp_ 令牌与 mcp_only 记录仅允许直连 Loopback (无代理头、对端与 Host 均为回环);
      - 显式 MCP 通道 (X-TSP-Channel: mcp) 同样强制回环直连且拒绝普通 Open API 令牌冒充;
      - MCP 专用令牌不可换取 /api/events/ticket 短期票据, 防止降级为无来源限制凭据。
    """
    prefix_mcp = api_tokens.is_mcp_token_plaintext(plaintext)
    if prefix_mcp and not direct_loopback:
        return {"status": 403, "detail": "MCP 专用令牌仅允许本机回环直连后端", "headers": {}}
    if mcp_channel and not direct_loopback:
        return {"status": 403, "detail": "本机 MCP 通道仅允许本机回环直连后端", "headers": {}}
    if mcp_channel and not prefix_mcp:
        return {
            "status": 403,
            "detail": "本机 MCP 通道仅接受 MCP 专用令牌 (tspmcp_), 普通 Open API 令牌不可混用",
            "headers": {},
        }

    record = api_tokens.verify_token(data_dir, plaintext)
    if record is None:
        return {"status": 401, "detail": "API Token 无效或已吊销", "headers": {}}

    is_mcp = prefix_mcp or api_tokens.is_mcp_token_record(record)
    if is_mcp and not direct_loopback:
        return {"status": 403, "detail": "MCP 专用令牌仅允许本机回环直连后端", "headers": {}}
    if mcp_channel and not is_mcp:
        return {
            "status": 403,
            "detail": "本机 MCP 通道仅接受 MCP 专用令牌 (tspmcp_), 普通 Open API 令牌不可混用",
            "headers": {},
        }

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
        if is_mcp:
            return {
                "status": 403,
                "detail": "MCP 专用令牌不支持事件流票据",
                "headers": {},
            }
        # 普通有效 Token (票据签发): 已通过认证, 不校验具体 scope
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
