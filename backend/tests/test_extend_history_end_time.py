"""回归 (P1-1 同源): 历史扩展的日K/除权窗口右端同样不得停在边界日 00:00。

`extend_history` 往前补历史时, 日K区间终点传 ``earliest 00:00``、除权因子
终点传 ``today 00:00``: 与盘后管道同源的 ``_datetime_to_ms`` 毫秒语义下,
边界日当天的日线/当日新除权事件会落在窗口外。
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from types import SimpleNamespace

import pytest

from app.services import extend_history, index_sync, kline_sync, preferences

EARLIEST = date(2026, 3, 2)
TODAY = date(2026, 3, 10)


def _prefs(monkeypatch) -> None:
    monkeypatch.setattr(preferences, "load", lambda: {"adj_factor_provider": "tickflow"})


def test_extend_stock_daily_and_adj_end_cover_full_boundary_days(monkeypatch, tmp_path) -> None:
    captured: dict = {}

    def fake_daily(universe, repo, capset, **kwargs):
        captured["daily"] = kwargs
        return 1

    def fake_adj(symbols, repo, capset, **kwargs):
        captured["adj"] = kwargs
        return 0, []

    monkeypatch.setattr(extend_history, "cn_today", lambda: TODAY)
    monkeypatch.setattr(extend_history, "_resolve_universe", lambda *_a, **_k: ["600000.SH"])
    monkeypatch.setattr(extend_history, "invalidate_data_cache", lambda *_a, **_k: None)
    monkeypatch.setattr(extend_history, "_refresh_single_view", lambda *_a, **_k: None)
    monkeypatch.setattr(kline_sync, "sync_and_persist_daily_batch", fake_daily)
    monkeypatch.setattr(kline_sync, "sync_adj_factor", fake_adj)
    monkeypatch.setattr("app.indicators.pipeline.run_pipeline", lambda *_a, **_k: 0)
    _prefs(monkeypatch)

    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        earliest_daily_date_for=lambda _asset_type: EARLIEST,
    )
    capset = SimpleNamespace(has=lambda _cap: True)
    extend_history.run_extend_history(repo, capset, value=1, unit="month")

    daily_end = captured["daily"]["end_date"]
    assert daily_end.date() == EARLIEST
    assert daily_end >= datetime.combine(EARLIEST, time(15, 0))
    assert daily_end == datetime(EARLIEST.year, EARLIEST.month, EARLIEST.day, 23, 59, 59)
    assert daily_end.microsecond == 0
    adj_end = captured["adj"]["end_time"]
    assert adj_end.date() == TODAY
    assert adj_end >= datetime.combine(TODAY, time(15, 0))
    assert adj_end == datetime(TODAY.year, TODAY.month, TODAY.day, 23, 59, 59)
    assert adj_end.microsecond == 0


@pytest.mark.parametrize("asset_type", ["etf", "index"])
def test_extend_index_etf_end_covers_full_earliest_day(monkeypatch, tmp_path, asset_type) -> None:
    captured: dict = {}

    def fake_sync(repo, capset, **kwargs):
        captured["kwargs"] = kwargs
        return 0

    monkeypatch.setattr(extend_history, "cn_today", lambda: TODAY)
    monkeypatch.setattr(extend_history, "_resolve_index_universe", lambda *_a, **_k: ["510300.SH"])
    monkeypatch.setattr(extend_history, "invalidate_data_cache", lambda *_a, **_k: None)
    monkeypatch.setattr(extend_history, "_refresh_single_view", lambda *_a, **_k: None)
    monkeypatch.setattr(index_sync, "sync_and_persist_etf_daily", fake_sync)
    monkeypatch.setattr(index_sync, "sync_and_persist_index_daily", fake_sync)
    _prefs(monkeypatch)

    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        earliest_daily_date_for=lambda _asset_type: EARLIEST,
    )
    capset = SimpleNamespace(has=lambda _cap: True)
    extend_history.run_extend_history(repo, capset, value=1, unit="month", asset_type=asset_type)

    end_dt = captured["kwargs"]["end_date"]
    assert end_dt.date() == EARLIEST
    assert end_dt >= datetime.combine(EARLIEST, time(15, 0))
    assert end_dt == datetime(EARLIEST.year, EARLIEST.month, EARLIEST.day, 23, 59, 59)
    assert end_dt.microsecond == 0
    start_dt = captured["kwargs"]["start_date"]
    assert start_dt == datetime.combine(EARLIEST - timedelta(days=30), time(0, 0))
