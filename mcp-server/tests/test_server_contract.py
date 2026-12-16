"""离线契约测试 — 不联网、不需要真实 TSP Token。

mock 掉 ``server._client``（httpx.Client 实例），断言：
- ``get_kline`` 发给后端的是 ``days``（不是会被后端静默忽略的 ``limit``），
  默认 120，越界 10..2000 在本地直接返回可读错误、不发请求；
- ``run_backtest`` 单独使用 ``timeout=300.0``（对齐前端 COMPUTE_REQUEST_TIMEOUT_MS），
  其它轻量工具仍不覆盖客户端默认 60s 超时；
- 核心工具的 method/path/params 契约与面板开放接口对齐。
"""
from __future__ import annotations

import importlib
import inspect
import sys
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
            request=httpx.Request(method, "http://panel.test" + path),
        )


@pytest.fixture
def srv(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TSP_TOKEN", "tsp_test_token")
    monkeypatch.setenv("TSP_BASE", "http://panel.test")
    monkeypatch.setenv("TSP_SCOPES", "read:market,read:ext,read:analysis,run:backtest")
    module = importlib.reload(server)
    old_client = module._client
    recorder = _Recorder()
    module._client = recorder
    try:
        yield module, recorder
    finally:
        module._client = old_client
        old_client.close()


def test_get_kline_takes_days_not_limit(srv) -> None:
    module, recorder = srv
    params = inspect.signature(module.get_kline).parameters

    assert "days" in params
    assert "limit" not in params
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
