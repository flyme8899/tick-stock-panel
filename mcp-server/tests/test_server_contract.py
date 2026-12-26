"""离线契约测试 — 不联网、不需要真实 TSP Token。

mock 掉 ``server._client``（httpx.Client 实例），断言：
- ``get_kline`` 发给后端的是 ``days``（不是会被后端静默忽略的 ``limit``），
  默认 120，越界 10..2000 在本地直接返回可读错误、不发请求；
- ``run_backtest`` 单独使用 ``timeout=300.0``（对齐前端 COMPUTE_REQUEST_TIMEOUT_MS），
  其它轻量工具仍不覆盖客户端默认 60s 超时；
- 核心工具的 method/path/params 契约与面板开放接口对齐。
"""
from __future__ import annotations

import asyncio
import importlib
import inspect
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

import httpx
import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import tsp_mcp_server.server as server  # noqa: E402


class _Recorder:
    """替代 server._client：记录发出的请求并按 httpx 返回 200。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        self.calls.append({"method": method, "path": path, "kwargs": kwargs})
        return httpx.Response(
            200,
            text='{"ok": true}',
            request=httpx.Request(method, "http://127.0.0.1:3018" + path),
        )


@pytest.fixture
def srv(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TSP_TOKEN", "tspmcp_test_token")
    monkeypatch.setenv("TSP_BASE", "http://127.0.0.1:3018")
    monkeypatch.setenv(
        "TSP_SCOPES", "read:market,read:ext,read:analysis,run:backtest,write:ext"
    )
    # reload 会新建 httpx.Client：先关旧的，避免每次 fixture 泄漏一个连接池
    server._client.close()
    module = importlib.reload(server)
    fresh_client = module._client
    recorder = _Recorder()
    recorder.default_timeout = fresh_client.timeout  # 记录未覆盖 timeout 时的默认值（60s）
    recorder.fresh_client = fresh_client
    module._client = recorder
    try:
        yield module, recorder
    finally:
        module._client = fresh_client
        fresh_client.close()


def test_get_kline_takes_days_with_deprecated_limit_alias(srv) -> None:
    module, recorder = srv
    params = inspect.signature(module.get_kline).parameters

    assert "days" in params
    assert "limit" in params  # 仅作旧客户端兼容别名（见 limit 映射用例）
    assert params["days"].default == 120

    out = module.get_kline("600519.SH", days=60)

    assert out == '{"ok": true}'
    call = recorder.calls[-1]
    assert call["method"] == "GET"
    assert call["path"] == "/api/kline/daily"
    assert call["kwargs"]["params"] == {"symbol": "600519.SH", "days": 60}
    assert "limit" not in call["kwargs"]["params"]


def test_get_kline_default_is_120_days(srv) -> None:
    module, recorder = srv

    module.get_kline("600519.SH")

    assert recorder.calls[-1]["kwargs"]["params"] == {"symbol": "600519.SH", "days": 120}


def test_get_kline_schema_exposes_days_range(srv) -> None:
    module, _recorder = srv

    tools = asyncio.run(module.mcp.list_tools())
    tool = next(item for item in tools if item.name == "get_kline")
    schema = tool.input_schema

    props = schema["properties"]
    assert props["days"]["type"] == "integer"
    assert props["days"]["minimum"] == 10
    assert props["days"]["maximum"] == 2000
    assert props["days"]["default"] == 120
    assert schema["required"] == ["symbol"]
    # 旧客户端缓存里的 limit 别名仍暴露为可选，便于平滑过渡
    assert "limit" in props


def test_get_kline_legacy_limit_alias_maps_to_days_with_warning(srv, caplog) -> None:
    module, recorder = srv

    with caplog.at_level("WARNING", logger=module.logger.name):
        out = module.get_kline("600519.SH", limit=45)
    assert out == '{"ok": true}'
    assert recorder.calls[-1]["kwargs"]["params"] == {"symbol": "600519.SH", "days": 45}
    warnings = [
        record for record in caplog.records
        if record.levelname == "WARNING" and "limit" in record.getMessage() and "弃用" in record.getMessage()
    ]
    assert len(warnings) == 1

    # 旧客户端同时传了非默认 days → days 优先，limit 仍打弃用 warning
    caplog.clear()
    module.get_kline("600519.SH", days=60, limit=10)
    assert recorder.calls[-1]["kwargs"]["params"]["days"] == 60
    assert any(
        record.levelname == "WARNING" and "limit" in record.getMessage()
        for record in caplog.records
    )

    # limit 别名也走 10..2000 校验，越界不发请求
    calls_before = len(recorder.calls)
    out = module.get_kline("600519.SH", limit=9)
    assert "10..2000" in out
    assert len(recorder.calls) == calls_before


@pytest.mark.parametrize("bad", [9, 0, -1, 2001, 10_000])
def test_get_kline_rejects_out_of_range_days_without_request(srv, bad: int) -> None:
    module, recorder = srv

    out = module.get_kline("600519.SH", days=bad)

    assert "10..2000" in out
    assert recorder.calls == []


def test_get_kline_accepts_range_boundaries(srv) -> None:
    module, recorder = srv

    module.get_kline("600519.SH", days=10)
    module.get_kline("600519.SH", days=2000)

    assert recorder.calls[0]["kwargs"]["params"]["days"] == 10
    assert recorder.calls[1]["kwargs"]["params"]["days"] == 2000


def test_run_backtest_uses_300s_timeout_only_for_this_call(srv) -> None:
    module, recorder = srv

    module.run_backtest("ma_golden_cross", ["600519.SH"], days=30)

    call = recorder.calls[-1]
    assert call["method"] == "POST"
    assert call["path"] == "/api/backtest/strategy/run"
    assert call["kwargs"]["timeout"] == 300.0
    body = call["kwargs"]["json"]
    assert body["strategy_id"] == "ma_golden_cross"
    assert body["symbols"] == ["600519.SH"]
    assert body["start"] < body["end"]

    # 其它轻量接口不传 timeout，继续走客户端默认 60s
    module.get_market_overview()
    assert "timeout" not in recorder.calls[-1]["kwargs"]
    assert recorder.default_timeout.connect == 60.0
    assert recorder.default_timeout.read == 60.0
    assert recorder.default_timeout.write == 60.0
    assert recorder.default_timeout.pool == 60.0


def test_core_tool_contracts(srv) -> None:
    module, recorder = srv

    module.search_instrument("贵州茅台", limit=3)
    call = recorder.calls[-1]
    assert call["method"] == "GET"
    assert call["path"] == "/api/kline/instruments/search"
    assert call["kwargs"]["params"] == {"q": "贵州茅台", "limit": 3}

    module.get_index_kline("000001.SH", days=30)
    call = recorder.calls[-1]
    assert call["path"] == "/api/index/daily"
    assert call["kwargs"]["params"] == {"symbol": "000001.SH", "days": 30}

    module.list_strategies()
    assert recorder.calls[-1]["path"] == "/api/strategies"

    module.get_recent_alerts(limit=5)
    assert recorder.calls[-1]["kwargs"]["params"] == {"limit": 5}

    module.get_market_overview()
    assert recorder.calls[-1]["path"] == "/api/overview/market"


def test_missing_token_returns_readable_error_without_request(srv, monkeypatch) -> None:
    module, recorder = srv
    monkeypatch.setattr(module, "TOKEN", "")

    out = module.get_market_overview()

    assert "TSP_TOKEN" in out
    assert recorder.calls == []


def test_call_http_status_error_returns_readable_error(srv) -> None:
    module, _recorder = srv
    request = httpx.Request("GET", "http://127.0.0.1:3018/api/overview/market")
    response = httpx.Response(422, json={"detail": "bad symbol"}, request=request)

    class _StatusErrorClient:
        def request(self, method: str, path: str, **kwargs) -> httpx.Response:
            return response

    module._client = _StatusErrorClient()
    assert module.get_market_overview() == "HTTP 422: bad symbol"


def test_call_http_status_error_non_json_body_falls_back_to_text(srv) -> None:
    module, _recorder = srv
    request = httpx.Request("GET", "http://127.0.0.1:3018/api/overview/market")
    response = httpx.Response(500, text="oops", request=request)

    class _TextErrorClient:
        def request(self, method: str, path: str, **kwargs) -> httpx.Response:
            return response

    module._client = _TextErrorClient()
    assert module.get_market_overview() == "HTTP 500: oops"


def test_call_http_error_returns_readable_error(srv) -> None:
    module, _recorder = srv

    class _ConnectErrorClient:
        def request(self, method: str, path: str, **kwargs) -> httpx.Response:
            raise httpx.ConnectError("boom", request=httpx.Request(method, "http://127.0.0.1:3018" + path))

    module._client = _ConnectErrorClient()
    out = module.get_market_overview()
    assert out.startswith("连接失败")
    assert "boom" in out


def test_query_ext_table_schema_and_limit_bounds(srv) -> None:
    module, recorder = srv

    tools = asyncio.run(module.mcp.list_tools())
    tool = next(item for item in tools if item.name == "query_ext_table")
    props = tool.input_schema["properties"]
    assert props["limit"]["type"] == "integer"
    assert props["limit"]["minimum"] == 1
    assert props["limit"]["maximum"] == 200
    assert props["limit"]["default"] == 20

    module.query_ext_table("hot", filter="code:000001", limit=200)
    call = recorder.calls[-1]
    assert call["method"] == "GET"
    assert call["path"] == "/api/ext-data/hot/rows"
    assert call["kwargs"]["params"] == {"limit": 200, "filter": "code:000001"}

    module.query_ext_table("hot")
    assert recorder.calls[-1]["kwargs"]["params"] == {"limit": 20}

    calls_before = len(recorder.calls)
    for bad in (0, -1, 201, 10_000):
        out = module.query_ext_table("hot", limit=bad)
        assert "1..200" in out
    assert len(recorder.calls) == calls_before


def test_write_ext_rows_limit_and_schema(srv) -> None:
    module, recorder = srv

    tools = asyncio.run(module.mcp.list_tools())
    tool = next(item for item in tools if item.name == "write_ext_rows")
    props = tool.input_schema["properties"]
    assert props["rows"]["type"] == "array"
    assert props["rows"].get("maxItems") == 1000

    rows = [{"symbol": "000001.SZ", "heat": 1.0}]
    module.write_ext_rows("hot", rows=rows)
    call = recorder.calls[-1]
    assert call["method"] == "POST"
    assert call["path"] == "/api/ext-data/hot/ingest"
    assert call["kwargs"]["json"] == {"rows": rows}

    calls_before = len(recorder.calls)
    too_many = module.write_ext_rows("hot", rows=[{}] * 1001)
    assert "1000" in too_many and "分批" in too_many
    assert len(recorder.calls) == calls_before


# ── run_backtest 边界：symbols 1..50 保序去重、days 10..2000 ──────────────


def test_run_backtest_schema_exposes_symbols_and_days_bounds(srv) -> None:
    module, _recorder = srv

    tools = asyncio.run(module.mcp.list_tools())
    tool = next(item for item in tools if item.name == "run_backtest")
    schema = tool.input_schema
    props = schema["properties"]

    assert props["symbols"]["type"] == "array"
    assert props["symbols"]["minItems"] == 1
    assert props["symbols"]["maxItems"] == 50
    assert props["symbols"]["items"]["type"] == "string"
    assert props["days"]["type"] == "integer"
    assert props["days"]["minimum"] == 10
    assert props["days"]["maximum"] == 2000
    assert props["days"]["default"] == 90
    assert set(schema["required"]) == {"strategy_id", "symbols"}


def test_run_backtest_dedups_symbols_preserving_order(srv) -> None:
    module, recorder = srv

    out = module.run_backtest(
        "ma_golden_cross",
        [" 600519.SH ", "000001.SZ", "600519.SH", "000001.SZ", "300750.SZ"],
        days=30,
    )

    assert out == '{"ok": true}'
    body = recorder.calls[-1]["kwargs"]["json"]
    assert body["symbols"] == ["600519.SH", "000001.SZ", "300750.SZ"]
    assert body["strategy_id"] == "ma_golden_cross"


def test_run_backtest_accepts_50_symbols_boundary(srv) -> None:
    module, recorder = srv
    symbols = [f"{600000 + index}.SH" for index in range(50)]

    out = module.run_backtest("ma_golden_cross", symbols, days=10)

    assert out == '{"ok": true}'
    body = recorder.calls[-1]["kwargs"]["json"]
    assert body["symbols"] == symbols


def test_run_backtest_rejects_more_than_50_symbols_without_request(srv) -> None:
    module, recorder = srv
    symbols = [f"{600000 + index}.SH" for index in range(51)]

    out = module.run_backtest("ma_golden_cross", symbols, days=30)

    assert "50" in out and "symbols" in out and "原始入参数组" in out
    assert recorder.calls == []


def test_run_backtest_rejects_raw_symbols_over_50_even_with_duplicates(srv) -> None:
    """JSON Schema maxItems=50 约束原始入参数组；去重前超过 50 也要本地拦截。"""
    module, recorder = srv
    symbols = [f"{600000 + index}.SH" for index in range(30)] * 2  # 60 原始，去重后 30

    out = module.run_backtest("ma_golden_cross", symbols, days=30)

    assert "50" in out and "symbols" in out and "原始入参数组" in out
    assert recorder.calls == []


def test_run_backtest_docstring_states_raw_symbol_array_bound(srv) -> None:
    module, _recorder = srv
    doc = inspect.getdoc(module.run_backtest) or ""

    assert "原始入参数组" in doc
    assert "1..50" in doc


@pytest.mark.parametrize("symbols", [[], [""], ["   "], ["", "\t"]], ids=["empty", "blank", "spaces", "mixed-blank"])
def test_run_backtest_rejects_blank_symbols_without_request(srv, symbols) -> None:
    module, recorder = srv

    out = module.run_backtest("ma_golden_cross", symbols, days=30)

    assert "symbols" in out
    assert recorder.calls == []


def test_run_backtest_rejects_non_string_symbol_without_request(srv) -> None:
    module, recorder = srv

    out = module.run_backtest("ma_golden_cross", ["600519.SH", 1], days=30)

    assert "symbols" in out
    assert recorder.calls == []


def test_run_backtest_accepts_days_boundaries(srv) -> None:
    module, recorder = srv

    module.run_backtest("ma_golden_cross", ["600519.SH"], days=10)
    first = recorder.calls[-1]["kwargs"]["json"]
    module.run_backtest("ma_golden_cross", ["600519.SH"], days=2000)
    second = recorder.calls[-1]["kwargs"]["json"]

    assert (date.fromisoformat(first["end"]) - date.fromisoformat(first["start"])).days == 10
    assert (date.fromisoformat(second["end"]) - date.fromisoformat(second["start"])).days == 2000


@pytest.mark.parametrize("bad", [9, 0, -1, 2001, 10_000, True])
def test_run_backtest_rejects_out_of_range_days_without_request(srv, bad) -> None:
    module, recorder = srv

    out = module.run_backtest("ma_golden_cross", ["600519.SH"], days=bad)

    assert "10..2000" in out
    assert recorder.calls == []


# ── 本机回环与专用 MCP Token 隔离契约 ────────────────────────────────────


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("http://127.0.0.1:3018/", "http://127.0.0.1:3018"),
        ("http://LOCALHOST:3001", "http://127.0.0.1:3001"),
        ("https://[::1]", "https://[::1]"),
        ("http://[::1]:3018/", "http://[::1]:3018"),
    ],
)
def test_local_base_accepts_explicit_loopback_origins(srv, raw: str, expected: str) -> None:
    module, _ = srv
    assert module._local_base(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "http://0.0.0.0:3018",
        "http://192.168.1.42:3018",
        "https://panel.example",
        "http://localhost.example",
        "http://127.0.0.1@panel.example",
        "http://user@localhost:3018",
        "http://[::]:3018",
        "http://[::ffff:10.0.0.1]:3018",
        "http://localhost:3018/path",
        "http://localhost:3018?q=1",
        "http://localhost:3018#frag",
        "ftp://localhost:3018",
        "http://localhost:0",
        "http://localhost:65536",
    ],
)
def test_local_base_rejects_non_loopback_and_malformed_urls(srv, raw: str) -> None:
    module, _ = srv
    with pytest.raises(ValueError, match="TSP_BASE"):
        module._local_base(raw)


def test_http_client_disables_proxy_env_redirects_and_tags_mcp_channel(srv) -> None:
    _module, recorder = srv
    client = recorder.fresh_client
    assert client._trust_env is False
    assert client.follow_redirects is False
    assert client.headers.get("x-tsp-channel") == "mcp"


def test_call_rejects_non_mcp_token_at_runtime_without_request(srv, monkeypatch) -> None:
    module, recorder = srv
    monkeypatch.setattr(module, "TOKEN", "tsp_regular_token_should_be_blocked")

    out = module.get_market_overview()

    assert "tspmcp_" in out
    assert "tsp_regular_token_should_be_blocked" not in out
    assert recorder.calls == []


@pytest.mark.parametrize(
    "base,token,expected_field",
    [
        ("https://remote.example", "tspmcp_secret_val_123", "TSP_BASE"),
        ("http://192.168.1.10:3018", "tspmcp_secret_val_456", "TSP_BASE"),
        ("http://127.0.0.1:3018", "tsp_regular_secret_789", "TSP_TOKEN"),
    ],
)
def test_startup_fails_closed_without_leaking_token(
    base: str, token: str, expected_field: str,
) -> None:
    env = {
        **os.environ,
        "TSP_BASE": base,
        "TSP_TOKEN": token,
        "PYTHONPATH": str(_SRC),
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    result = subprocess.run(
        [sys.executable, "-m", "tsp_mcp_server.server"],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    assert result.returncode != 0
    assert expected_field in result.stderr
    assert token not in result.stderr
    assert token not in result.stdout
