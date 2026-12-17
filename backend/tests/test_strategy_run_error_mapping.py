"""策略执行 API (/api/strategies/run, /run-all) 的 ValueError 映射契约。

缺当日分钟K分区等数据/参数类 ValueError 必须映射为 400 (带可读 detail),
不得在 /run 一律 404 或在 /run-all 漏成 500; 策略不存在仍保留 404。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api import strategy as strategy_api
from app.services import screener as screener_module

AS_OF = date(2026, 8, 25)
MISSING_MINUTE_DETAIL = (
    "缺少 2026-08-25 当日分钟K数据（本地最新分钟分区为 2026-08-24）；"
    "分钟策略不回退其它交易日"
)


@dataclass
class _FakeResult:
    as_of: date = AS_OF
    strategy: str = "s1"
    rows: list = field(default_factory=list)
    total: int = 0
    elapsed_ms: float = 0.0


class _FakeEngine:
    def get(self, sid: str):
        if sid == "s1":
            return SimpleNamespace(meta={"id": "s1", "name": "S1"}, basic_filter={})
        raise ValueError(f"unknown strategy: {sid}")

    def list_strategies(self):
        return [{"id": "s1", "asset_types": ["stock"], "timeframes": ["1d", "1m"]}]

    def run(self, sid, context, **kwargs):
        return _FakeResult(strategy=sid)

    def run_all(
        self, context, *, params_map=None, overrides_map=None,
        strategy_ids=None, parallel=True,
    ):
        return {sid: _FakeResult(strategy=sid) for sid in (strategy_ids or [])}


class _MissingPartitionService:
    def __init__(self, repo, asset_type="stock"):
        pass

    def latest_date(self):
        return AS_OF

    def build_strategy_context(self, *args, **kwargs):
        raise ValueError(MISSING_MINUTE_DETAIL)


class _OkService:
    def __init__(self, repo, asset_type="stock"):
        pass

    def latest_date(self):
        return AS_OF

    def build_strategy_context(self, *args, **kwargs):
        return SimpleNamespace(as_of=AS_OF)


def _request(tmp_path, engine):
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    state = SimpleNamespace(
        repo=repo,
        strategy_engine=engine,
        strategy_monitor=None,
        monitor_engine=None,
    )
    return SimpleNamespace(app=SimpleNamespace(state=state))


@pytest.fixture
def missing_minute_service(monkeypatch):
    monkeypatch.setattr(screener_module, "ScreenerService", _MissingPartitionService)


def test_run_maps_missing_minute_partition_to_400_with_detail(
    tmp_path, missing_minute_service,
):
    req = strategy_api.RunRequest(strategy_id="s1", as_of=AS_OF, timeframe="1m")
    with pytest.raises(HTTPException) as excinfo:
        strategy_api.run_strategy(req, _request(tmp_path, _FakeEngine()))
    assert excinfo.value.status_code == 400
    assert "分钟K" in str(excinfo.value.detail)
    assert "2026-08-25" in str(excinfo.value.detail)


def test_run_keeps_404_for_unknown_strategy(tmp_path, monkeypatch):
    monkeypatch.setattr(screener_module, "ScreenerService", _OkService)
    req = strategy_api.RunRequest(strategy_id="nope", as_of=AS_OF)
    with pytest.raises(HTTPException) as excinfo:
        strategy_api.run_strategy(req, _request(tmp_path, _FakeEngine()))
    assert excinfo.value.status_code == 404
    assert "unknown strategy" in str(excinfo.value.detail)


def test_run_all_maps_missing_minute_partition_to_400_with_detail(
    tmp_path, missing_minute_service,
):
    req = strategy_api.RunAllRequest(as_of=AS_OF, timeframe="1m")
    with pytest.raises(HTTPException) as excinfo:
        strategy_api.run_all(req, _request(tmp_path, _FakeEngine()))
    assert excinfo.value.status_code == 400
    assert "分钟K" in str(excinfo.value.detail)
    assert "2026-08-25" in str(excinfo.value.detail)
