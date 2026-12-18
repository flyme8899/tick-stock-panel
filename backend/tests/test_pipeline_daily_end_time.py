"""回归 (P1-1): 盘后管道日K批量窗口右端必须覆盖当日完整交易日。

旧实现三处 branch 都把 ``end_date`` 传成 ``today 00:00``(北京墙钟), 经
``kline_sync._datetime_to_ms`` 换算成当天 00:00+08 的毫秒戳; TickFlow 日线
时间戳落在当日盘中, 区间右端在 00:00 → 最新交易日日K永远拉不到
(2026-12-17 15:35 线上实测只拿到 12-15/12-16)。指数/ETF 同步同样传了
``today 00:00``。这里锁定: 股票三条同步分支 + 指数/ETF 分支的窗口右端
都覆盖 today 收盘时刻, 且不越过 tomorrow 00:00 (不拉未来日期数据)。
"""
from __future__ import annotations

from datetime import date, datetime, time
from types import SimpleNamespace

import polars as pl
import pytest

from app.jobs import daily_pipeline
from app.market_time import CN_TZ
from app.services import data_integrity, index_sync, kline_sync, preferences, shares_backfill
from app.tickflow.capabilities import Cap

TODAY = date(2026, 12, 17)
YESTERDAY = date(2026, 12, 16)

TODAY_CLOSE_MS = int(datetime(2026, 12, 17, 15, 0, tzinfo=CN_TZ).timestamp() * 1000)
TOMORROW_START_MS = int(datetime(2026, 12, 18, 0, 0, tzinfo=CN_TZ).timestamp() * 1000)
NOW_AFTER_CLOSE = datetime(2026, 12, 17, 15, 35, tzinfo=CN_TZ)
NOW_INTRADAY = datetime(2026, 12, 17, 10, 30, tzinfo=CN_TZ)


class _StopError(Exception):
    """窗口已捕获, 停止后续管道阶段。"""


class _StopPipeline(BaseException):
    """日K阶段之后停止管道 (BaseException 不被 except Exception 吞掉)。"""


def _prefs(monkeypatch, **overrides) -> None:
    payload = {
        "pipeline_pull_a_share": True,
        "pipeline_pull_index": True,
        "pipeline_pull_etf": True,
        "pipeline_regime_enabled": False,
        "minute_sync_enabled": False,
        "adj_factor_provider": "tickflow",
        "daily_data_provider": "tickflow",
    }
    payload.update(overrides)
    monkeypatch.setattr(preferences, "load", lambda: dict(payload))


def _assert_window_end_covers_today(end: datetime) -> None:
    assert isinstance(end, datetime)
    assert end.tzinfo is None  # 北京墙钟 naive, 与 _datetime_to_ms 同口径
    assert end.date() == TODAY
    assert end >= datetime.combine(TODAY, time(15, 0))
    assert end == datetime(2026, 12, 17, 23, 59, 59)
    assert end.microsecond == 0  # 不再带 .999999 微秒, 避免严格 ISO / 毫秒进位风险
    end_ms = kline_sync._datetime_to_ms(end)
    assert end_ms >= TODAY_CLOSE_MS
    assert end_ms < TOMORROW_START_MS  # 不越界到明天, 不产生未来日期请求


def _capture_stock_window(
    monkeypatch, tmp_path, *, latest_daily, override_start_date=None,
    now: datetime = NOW_AFTER_CLOSE,
) -> dict:
    captured: dict = {}

    def fake_batch(universe, repo, capset, **kwargs):
        captured.update(kwargs)
        raise _StopError()

    monkeypatch.setattr(kline_sync, "sync_and_persist_daily_batch", fake_batch)
    monkeypatch.setattr(daily_pipeline, "cn_today", lambda: TODAY)
    monkeypatch.setattr(daily_pipeline, "cn_now", lambda: now)
    monkeypatch.setattr(daily_pipeline.instrument_sync, "sync_instruments", lambda *_a, **_k: 0)
    monkeypatch.setattr(daily_pipeline, "_resolve_universe", lambda _cap, _repo=None: ["600000.SH"])
    monkeypatch.setattr(data_integrity, "scan_recent_integrity", lambda *_a, **_k: [])
    monkeypatch.setattr(daily_pipeline, "invalidate_data_cache", lambda *_a, **_k: None)
    _prefs(monkeypatch)
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        latest_daily_date=lambda: latest_daily,
    )
    capset = SimpleNamespace(has=lambda _cap: False)
    with pytest.raises(_StopError):
        daily_pipeline.run_now(repo, capset, override_start_date=override_start_date)
    return captured


@pytest.mark.parametrize(
    ("branch", "latest_daily", "override"),
    [
        ("override", YESTERDAY, YESTERDAY),  # 数据修正/补拉分支
        ("gap_fill", YESTERDAY, None),       # 有历史 → 补缺口分支
        ("initial", None, None),             # 无历史 → 首次 1 年分支
    ],
)
def test_stock_batch_window_end_covers_today(
    monkeypatch, tmp_path, branch, latest_daily, override
) -> None:
    captured = _capture_stock_window(
        monkeypatch, tmp_path, latest_daily=latest_daily, override_start_date=override,
    )
    assert "end_date" in captured, f"{branch} 分支应调用日K批量同步"
    _assert_window_end_covers_today(captured["end_date"])


def test_index_and_etf_batch_window_end_covers_today(monkeypatch, tmp_path) -> None:
    """指数 / ETF 日K同步同源传了 today 00:00, 同样必须覆盖当日收盘后。"""
    captured: dict = {}

    def fake_index(repo, capset, **kwargs):
        captured["index"] = kwargs
        return 0

    def fake_etf(repo, capset, **kwargs):
        captured["etf"] = kwargs
        return 0

    _prefs(monkeypatch, pipeline_pull_a_share=False, pipeline_pull_index=True, pipeline_pull_etf=True)
    monkeypatch.setattr(daily_pipeline, "cn_today", lambda: TODAY)
    monkeypatch.setattr(daily_pipeline, "cn_now", lambda: NOW_AFTER_CLOSE)
    monkeypatch.setattr(daily_pipeline, "invalidate_data_cache", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_pipeline, "run_pipeline", lambda **_k: 0)
    monkeypatch.setattr(daily_pipeline, "_refresh_single_view", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_views", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_candle_patterns", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_chip", lambda *_a, **_k: {"date": None, "rows": 0})
    monkeypatch.setattr(daily_pipeline, "warn_if_enriched_too_thin", lambda *_a, **_k: 0)
    monkeypatch.setattr(daily_pipeline.instrument_sync, "sync_instruments", lambda *_a, **_k: 0)
    monkeypatch.setattr(daily_pipeline, "_resolve_universe", lambda *_a, **_k: ["600000.SH"])
    monkeypatch.setattr(data_integrity, "scan_recent_integrity", lambda *_a, **_k: [])
    monkeypatch.setattr(shares_backfill, "warn_lagging_listed_shares", lambda *_a, **_k: [])
    monkeypatch.setattr(index_sync, "sync_index_instruments", lambda *_a, **_k: 0)
    monkeypatch.setattr(index_sync, "sync_etf_instruments", lambda *_a, **_k: 0)
    monkeypatch.setattr(index_sync, "sync_and_persist_index_daily", fake_index)
    monkeypatch.setattr(index_sync, "sync_and_persist_etf_daily", fake_etf)

    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        latest_daily_date=lambda: None,
        get_etf_instruments=lambda: pl.DataFrame(),
        refresh_index_views=lambda: None,
    )
    capset = SimpleNamespace(
        has=lambda cap: cap == Cap.KLINE_DAILY_BATCH,
        limits=lambda _cap: None,
    )
    daily_pipeline.run_now(repo, capset)  # type: ignore[arg-type]

    assert "index" in captured and "etf" in captured
    _assert_window_end_covers_today(captured["index"]["end_date"])
    _assert_window_end_covers_today(captured["etf"]["end_date"])


# ── P2-2: 盘中跑管道不得把当日未收盘 bar 落为权威日 K ──────────────────────


def test_daily_window_end_intraday_stops_at_previous_day() -> None:
    """P2-2: 盘中 (10:30) 窗口右端收口到前一日 23:59:59, 不含今天。"""
    end = daily_pipeline._daily_window_end(TODAY, now=NOW_INTRADAY)
    assert end == datetime(2026, 12, 16, 23, 59, 59)
    assert end.microsecond == 0
    end_ms = kline_sync._datetime_to_ms(end)
    today_start_ms = int(datetime(2026, 12, 17, 0, 0, tzinfo=CN_TZ).timestamp() * 1000)
    assert end_ms < today_start_ms


@pytest.mark.parametrize(
    "now",
    [
        datetime(2026, 12, 17, 15, 0, tzinfo=CN_TZ),
        NOW_AFTER_CLOSE,
    ],
)
def test_daily_window_end_after_close_includes_today_without_microseconds(now) -> None:
    """P2-2/P3-7: 15:00 起含当天, 右端为 23:59:59 且无微秒。"""
    end = daily_pipeline._daily_window_end(TODAY, now=now)
    assert end == datetime(2026, 12, 17, 23, 59, 59)
    assert end.microsecond == 0


def test_pipeline_intraday_manual_run_does_not_pull_today(monkeypatch, tmp_path) -> None:
    """P2-2: 盘中模拟 10:30 跑管道 → end_date 落到前一日 23:59:59。"""
    captured = _capture_stock_window(
        monkeypatch, tmp_path, latest_daily=YESTERDAY, now=NOW_INTRADAY,
    )
    end = captured["end_date"]
    assert end == datetime(2026, 12, 16, 23, 59, 59)
    assert end.date() != TODAY


def test_pipeline_after_close_window_end_has_no_microseconds(monkeypatch, tmp_path) -> None:
    """P2-2: 模拟 15:35 跑管道 → end_date 含当天 23:59:59 且无微秒。"""
    captured = _capture_stock_window(
        monkeypatch, tmp_path, latest_daily=YESTERDAY, now=NOW_AFTER_CLOSE,
    )
    end = captured["end_date"]
    assert end == datetime(2026, 12, 17, 23, 59, 59)
    assert end.microsecond == 0


def test_pipeline_intraday_override_today_skips_batch(monkeypatch, tmp_path) -> None:
    """P2-2: 盘中 override_start_date=today 时 start>end, 跳过本轮 batch。"""
    calls: list[dict] = []

    def fake_batch(universe, repo, capset, **kwargs):
        calls.append(kwargs)
        raise AssertionError("盘中 start_date=today 不应发起日K batch")

    def fake_invalidate(table=None):
        if table == "daily":
            raise _StopPipeline()

    monkeypatch.setattr(kline_sync, "sync_and_persist_daily_batch", fake_batch)
    monkeypatch.setattr(daily_pipeline, "cn_today", lambda: TODAY)
    monkeypatch.setattr(daily_pipeline, "cn_now", lambda: NOW_INTRADAY)
    monkeypatch.setattr(daily_pipeline.instrument_sync, "sync_instruments", lambda *_a, **_k: 0)
    monkeypatch.setattr(daily_pipeline, "_resolve_universe", lambda _cap, _repo=None: ["600000.SH"])
    monkeypatch.setattr(data_integrity, "scan_recent_integrity", lambda *_a, **_k: [])
    monkeypatch.setattr(daily_pipeline, "invalidate_data_cache", fake_invalidate)
    _prefs(monkeypatch)
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        latest_daily_date=lambda: YESTERDAY,
    )
    capset = SimpleNamespace(has=lambda _cap: False)
    with pytest.raises(_StopPipeline):
        daily_pipeline.run_now(repo, capset, override_start_date=TODAY)
    assert calls == []
