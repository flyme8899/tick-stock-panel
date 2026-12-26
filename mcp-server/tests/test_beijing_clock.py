"""北京时间跨零点回归测试: UTC 20:00 时北京已是次日 04:00。"""
from __future__ import annotations

import importlib
import os
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import httpx

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import tsp_mcp_server.server as server  # noqa: E402

_RealDateTime = datetime


class _FrozenDateTime(_RealDateTime):
    @classmethod
    def now(cls, tz=None):  # noqa: ANN001
        base = _RealDateTime(2030, 1, 1, 20, 0, tzinfo=UTC)
        if tz is None:
            return base.replace(tzinfo=None)
        return base.astimezone(tz)


def test_run_backtest_default_window_uses_beijing_date_across_utc_midnight(monkeypatch) -> None:
    monkeypatch.setenv("TSP_TOKEN", "tspmcp_test_token")
    monkeypatch.setenv("TSP_BASE", "http://127.0.0.1:3018")
    monkeypatch.setenv("TSP_SCOPES", "run:backtest,read:market")
    original_env = {
        key: os.environ.get(key)
        for key in ("TSP_TOKEN", "TSP_BASE", "TSP_SCOPES")
    }

    old_client = server._client
    module = importlib.reload(server)
    fresh_client = module._client
    recorded: list[dict] = []

    class _Recorder:
        def request(self, method: str, path: str, **kwargs) -> httpx.Response:
            recorded.append({"method": method, "path": path, "kwargs": kwargs})
            return httpx.Response(
                200,
                text='{"ok": true}',
                request=httpx.Request(method, "http://127.0.0.1:3018" + path),
            )

    try:
        assert module.CN_TZ == timezone(timedelta(hours=8))
        monkeypatch.setattr(module, "datetime", _FrozenDateTime)
        module._client = _Recorder()

        out = module.run_backtest("ma_golden_cross", ["600519.SH"], days=30)

        assert out == '{"ok": true}'
        assert recorded[-1]["method"] == "POST"
        assert recorded[-1]["path"] == "/api/backtest/strategy/run"
        body = recorded[-1]["kwargs"]["json"]
        assert body["end"] == "2030-01-02"
        assert body["start"] == "2029-12-03"
    finally:
        fresh_client.close()
        if old_client is not None:
            old_client.close()
        for key, value in original_env.items():
            if value is None:
                monkeypatch.delenv(key, raising=False)
            else:
                monkeypatch.setenv(key, value)
        # 重新加载回原始 scope/环境，避免后续同进程测试看到本文件的临时工具集。
        importlib.reload(server)
