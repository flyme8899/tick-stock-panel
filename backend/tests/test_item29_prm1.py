"""Item 29 PR-M1: 全市场标的池护栏、adj_factor 失败可见化/缺口追补、ST 增量调度。"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import polars as pl
import pytest

from app.jobs import daily_pipeline
from app.market_time import CN_TZ
from app.services import (
    data_integrity,
    kline_sync,
    pipeline_jobs,
    preferences,
    shares_backfill,
    st_history_sync,
)
from app.services.st_history_sync import intervals_frame, st_history_path
from app.tickflow import pools
from app.tickflow.capabilities import Cap, CapabilityLimits, CapabilitySet
from app.tickflow.repository import DataStore, KlineRepository


def _symbols(count: int) -> list[str]:
    return [f"{600000 + i:06d}.SH" for i in range(count)]


def _seed_pool_cache(tmp_path, pool_id: str, symbols: list[str]) -> None:
    path = tmp_path / "pools" / f"{pool_id}.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": symbols,
        "as_of": [date(2026, 12, 18)] * len(symbols),
    }).write_parquet(path)


# ── 1. 全市场标的池下限保护 ────────────────────────────────────────────────


def test_get_pool_full_market_rejects_small_fetch_without_cache(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(pools, "settings", SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(pools, "_fetch_pool", lambda _pool_id: ["600000.SH", "600001.SH"])

    with caplog.at_level(logging.WARNING, logger=pools.logger.name):
        got = pools.get_pool("CN_Equity_A", refresh=True)

    assert got == []
    assert not (tmp_path / "pools" / "CN_Equity_A.parquet").exists()
    assert any(
        "CN_Equity_A" in record.getMessage()
        and ("下限" in record.getMessage() or "塌缩" in record.getMessage())
        for record in caplog.records
    )


def test_get_pool_full_market_rejects_tiny_fetch_and_keeps_valid_cache(
    tmp_path, monkeypatch, caplog
):
    old = _symbols(1200)
    _seed_pool_cache(tmp_path, "CN_Equity_A", old)
    monkeypatch.setattr(pools, "settings", SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(pools, "_fetch_pool", lambda _pool_id: _symbols(5))

    with caplog.at_level(logging.WARNING, logger=pools.logger.name):
        got = pools.get_pool("CN_Equity_A", refresh=True)

    assert got == old
    cache = pl.read_parquet(tmp_path / "pools" / "CN_Equity_A.parquet")
    assert cache["symbol"].to_list() == old
    assert any("CN_Equity_A" in record.getMessage() for record in caplog.records)


def test_get_pool_full_market_rejects_collapse_ratio_above_absolute_floor(
    tmp_path, monkeypatch, caplog
):
    old = _symbols(5000)
    _seed_pool_cache(tmp_path, "CN_Equity_A", old)
    monkeypatch.setattr(pools, "settings", SimpleNamespace(data_dir=tmp_path))
    # 3000 >= 1000 绝对下限, 但只有旧缓存的 60% (< 80%), 仍视为上游异常塌缩。
    monkeypatch.setattr(pools, "_fetch_pool", lambda _pool_id: _symbols(3000))

    with caplog.at_level(logging.WARNING, logger=pools.logger.name):
        got = pools.get_pool("CN_Equity_A", refresh=True)

    assert got == old
    assert pl.read_parquet(tmp_path / "pools" / "CN_Equity_A.parquet")["symbol"].to_list() == old
    assert any("CN_Equity_A" in record.getMessage() for record in caplog.records)


def test_get_pool_full_market_accepts_healthy_refresh(tmp_path, monkeypatch):
    old = _symbols(1200)
    new = _symbols(1500)
    _seed_pool_cache(tmp_path, "CN_Equity_A", old)
    monkeypatch.setattr(pools, "settings", SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(pools, "_fetch_pool", lambda _pool_id: new)

    assert pools.get_pool("CN_Equity_A", refresh=True) == new
    assert pl.read_parquet(tmp_path / "pools" / "CN_Equity_A.parquet")["symbol"].to_list() == new


def test_get_pool_small_pool_is_not_subject_to_full_market_floor(tmp_path, monkeypatch):
    monkeypatch.setattr(pools, "settings", SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(pools, "_fetch_pool", lambda _pool_id: ["600000.SH", "600001.SH"])

    assert pools.get_pool("CSI300", refresh=True) == ["600000.SH", "600001.SH"]
    assert pl.read_parquet(tmp_path / "pools" / "CSI300.parquet")["symbol"].to_list() == [
        "600000.SH", "600001.SH",
    ]


class _BatchCap:
    def has(self, cap):
        return cap == Cap.KLINE_DAILY_BATCH


def test_resolve_universe_rejects_tiny_full_market_and_falls_back_to_instruments(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(daily_pipeline, "settings", SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(
        daily_pipeline, "get_pool", lambda name, refresh=False: ["600000.SH", "600001.SH"],
    )
    local = [*_symbols(1000), "000001.SH"]
    inst_dir = tmp_path / "instruments"
    inst_dir.mkdir()
    pl.DataFrame({"symbol": local}).write_parquet(inst_dir / "instruments.parquet")
    fake_repo = SimpleNamespace(get_index_symbol_set=lambda: {"000001.SH"})

    with caplog.at_level(logging.WARNING, logger=daily_pipeline.logger.name):
        universe = daily_pipeline._resolve_universe(_BatchCap(), fake_repo)

    assert universe == sorted(_symbols(1000))
    assert "000001.SH" not in universe
    assert any(
        "CN_Equity_A" in record.getMessage()
        and ("塌缩" in record.getMessage() or "下限" in record.getMessage())
        for record in caplog.records
    )


def test_resolve_universe_rejects_tiny_full_market_without_local_fallback(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(daily_pipeline, "settings", SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(daily_pipeline, "get_pool", lambda name, refresh=False: _symbols(5))

    with caplog.at_level(logging.WARNING, logger=daily_pipeline.logger.name):
        universe = daily_pipeline._resolve_universe(_BatchCap(), None)

    assert universe == []
    assert any("CN_Equity_A" in record.getMessage() for record in caplog.records)


def test_resolve_universe_accepts_healthy_full_market(tmp_path, monkeypatch):
    monkeypatch.setattr(daily_pipeline, "settings", SimpleNamespace(data_dir=tmp_path))
    healthy = list(reversed(_symbols(1200)))
    monkeypatch.setattr(daily_pipeline, "get_pool", lambda name, refresh=False: healthy)

    assert daily_pipeline._resolve_universe(_BatchCap(), None) == sorted(healthy)


# ── 2. adj_factor 失败显式化 + 缺口追补 ────────────────────────────────────


class _HTTPStatusError(Exception):
    def __init__(self, status_code: int, message: str = "error") -> None:
        super().__init__(message)
        self.status_code = status_code


def _adj_capset(batch: int = 2) -> CapabilitySet:
    return CapabilitySet({
        Cap.ADJ_FACTOR: CapabilityLimits(batch=batch, rpm=600),
    })


def test_sync_adj_factor_reports_403_chunk_failures(monkeypatch, tmp_path):
    calls: list[list[str]] = []

    class _Klines:
        def ex_factors(self, symbols, **kwargs):
            calls.append(list(symbols))
            raise RuntimeError("HTTP 403 Forbidden")

    monkeypatch.setattr(kline_sync, "get_client", lambda: SimpleNamespace(klines=_Klines()))
    monkeypatch.setattr(kline_sync.preferences, "get_adj_factor_provider", lambda: "tickflow")
    monkeypatch.setattr(kline_sync, "sleep_between_batches", lambda *_a, **_k: None)
    monkeypatch.setattr(kline_sync, "_ADJ_CHUNK_RETRY_BACKOFF_S", 0.0)
    repo = KlineRepository(DataStore(tmp_path))
    symbols = ["600000.SH", "600001.SH", "600002.SH"]
    failed: list[str] = []
    failed_chunks: list[int] = []
    errors: list[str] = []

    written, affected = kline_sync.sync_adj_factor(
        symbols,
        repo,
        _adj_capset(batch=2),
        failed_out=failed,
        failed_chunks_out=failed_chunks,
        errors_out=errors,
    )

    assert written == 0 and affected == []
    assert failed == symbols
    assert failed_chunks == [1, 2]
    assert len(errors) == 2
    assert all("403" in item for item in errors)
    # 403 权限错误不重试: 每个分块只请求一次。
    assert calls == [symbols[:2], symbols[2:]]
    assert not (tmp_path / "adj_factor" / "all.parquet").exists()


def test_sync_adj_factor_retries_429_then_succeeds(monkeypatch, tmp_path):
    symbols = ["600000.SH", "600001.SH"]
    calls: list[list[str]] = []

    class _Klines:
        def ex_factors(self, chunk, **kwargs):
            calls.append(list(chunk))
            if len(calls) <= 2:
                raise _HTTPStatusError(429, "429 Too Many Requests")
            return {
                symbol: [{"trade_date": date(2026, 12, 18), "ex_factor": 1.5}]
                for symbol in chunk
            }

    monkeypatch.setattr(kline_sync, "get_client", lambda: SimpleNamespace(klines=_Klines()))
    monkeypatch.setattr(kline_sync.preferences, "get_adj_factor_provider", lambda: "tickflow")
    monkeypatch.setattr(kline_sync, "sleep_between_batches", lambda *_a, **_k: None)
    monkeypatch.setattr(kline_sync, "_ADJ_CHUNK_RETRY_BACKOFF_S", 0.0)
    repo = KlineRepository(DataStore(tmp_path))
    failed: list[str] = []
    failed_chunks: list[int] = []
    errors: list[str] = []

    written, affected = kline_sync.sync_adj_factor(
        symbols,
        repo,
        _adj_capset(batch=2),
        failed_out=failed,
        failed_chunks_out=failed_chunks,
        errors_out=errors,
    )

    assert len(calls) == 3
    assert written == 2
    assert affected == sorted(symbols)
    assert failed == [] and failed_chunks == [] and errors == []
    stored = pl.read_parquet(tmp_path / "adj_factor" / "all.parquet")
    assert sorted(stored["symbol"].to_list()) == sorted(symbols)


def test_sync_adj_factor_exhausted_503_is_reported(monkeypatch, tmp_path):
    calls: list[list[str]] = []

    class _Klines:
        def ex_factors(self, chunk, **kwargs):
            calls.append(list(chunk))
            raise _HTTPStatusError(503, "503 Service Unavailable")

    monkeypatch.setattr(kline_sync, "get_client", lambda: SimpleNamespace(klines=_Klines()))
    monkeypatch.setattr(kline_sync.preferences, "get_adj_factor_provider", lambda: "tickflow")
    monkeypatch.setattr(kline_sync, "sleep_between_batches", lambda *_a, **_k: None)
    monkeypatch.setattr(kline_sync, "_ADJ_CHUNK_RETRY_BACKOFF_S", 0.0)
    repo = KlineRepository(DataStore(tmp_path))
    failed: list[str] = []
    failed_chunks: list[int] = []
    errors: list[str] = []

    written, affected = kline_sync.sync_adj_factor(
        ["600000.SH", "600001.SH"],
        repo,
        _adj_capset(batch=2),
        failed_out=failed,
        failed_chunks_out=failed_chunks,
        errors_out=errors,
    )

    assert len(calls) == 3  # 1 次 + 2 次有限重试
    assert written == 0 and affected == []
    assert failed == ["600000.SH", "600001.SH"]
    assert failed_chunks == [1]
    assert errors and "503" in errors[0]


def _write_adj_store(data_dir, days: list[date]) -> None:
    path = data_dir / "adj_factor" / "all.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {
            "symbol": ["600000.SH"] * len(days),
            "trade_date": days,
            "ex_factor": [1.0] * len(days),
        },
        schema={"symbol": pl.Utf8, "trade_date": pl.Date, "ex_factor": pl.Float64},
    ).write_parquet(path)


def test_resolve_adj_sync_start_aligns_gap_and_clamps_lookback(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    adj_end = datetime(2026, 12, 19, 15, 35)
    # 空库 (无 adj_factor/all.parquet): 维持既有 base 逻辑。
    assert daily_pipeline._resolve_adj_sync_start(
        repo, daily_range_start=date(2026, 12, 18), adj_end=adj_end,
    ) == datetime(2026, 12, 18, 0, 0)
    assert daily_pipeline._resolve_adj_sync_start(
        repo, daily_range_start=None, adj_end=adj_end,
    ) == adj_end - timedelta(days=15)

    # 二轮 P1: 无水位 + 本地已有数据 → 固定 365 天安全回溯 (不回退本地 max+1)。
    _write_adj_store(tmp_path, [date(2026, 11, 23)])
    assert daily_pipeline._resolve_adj_sync_start(
        repo, daily_range_start=date(2026, 12, 18), adj_end=adj_end,
    ) == adj_end - timedelta(days=365)
    assert daily_pipeline._resolve_adj_sync_start(
        repo, daily_range_start=None, adj_end=adj_end,
    ) == adj_end - timedelta(days=365)

    # 有效水位但过旧 → 仍受 365 天安全上限钳制。
    kline_sync.write_adj_sync_watermark(tmp_path, date(2024, 1, 2))
    assert daily_pipeline._resolve_adj_sync_start(
        repo, daily_range_start=date(2026, 12, 18), adj_end=adj_end,
    ) == adj_end - timedelta(days=365)


def _run_adj_pipeline(
    monkeypatch, tmp_path, fake_sync, *, now: datetime, events=None, refresh_calls=None,
):
    monkeypatch.setattr(daily_pipeline, "cn_today", lambda: now.date())
    monkeypatch.setattr(daily_pipeline, "cn_now", lambda: now)
    monkeypatch.setattr(daily_pipeline, "settings", SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(
        preferences,
        "load",
        lambda: {
            "pipeline_pull_a_share": False,
            "pipeline_pull_index": False,
            "pipeline_pull_etf": False,
            "pipeline_regime_enabled": False,
            "minute_sync_enabled": False,
            "adj_factor_provider": "tickflow",
            "daily_data_provider": "tickflow",
        },
    )
    monkeypatch.setattr(daily_pipeline.instrument_sync, "sync_instruments", lambda *_a, **_k: 0)
    monkeypatch.setattr(daily_pipeline, "_resolve_universe", lambda *_a, **_k: _symbols(30))
    monkeypatch.setattr(data_integrity, "scan_recent_integrity", lambda *_a, **_k: [])
    monkeypatch.setattr(daily_pipeline, "invalidate_data_cache", lambda *_a, **_k: None)
    monkeypatch.setattr(shares_backfill, "warn_lagging_listed_shares", lambda *_a, **_k: [])
    monkeypatch.setattr(daily_pipeline, "run_pipeline", lambda **_k: 0)
    if refresh_calls is None:
        monkeypatch.setattr(daily_pipeline, "_refresh_single_view", lambda *_a, **_k: None)
    else:
        monkeypatch.setattr(
            daily_pipeline, "_refresh_single_view",
            lambda _repo, name: refresh_calls.append(name),
        )
    monkeypatch.setattr(daily_pipeline, "_refresh_views", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_candle_patterns", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_chip", lambda *_a, **_k: {"date": None, "rows": 0})
    monkeypatch.setattr(daily_pipeline, "warn_if_enriched_too_thin", lambda *_a, **_k: 0)
    monkeypatch.setattr(kline_sync, "sync_adj_factor", fake_sync)
    repo = KlineRepository(DataStore(tmp_path))
    capset = SimpleNamespace(has=lambda cap: cap == Cap.ADJ_FACTOR)
    progress = (lambda stage, pct, msg, **kwargs: events.append((stage, pct, msg))) if events is not None else None
    return daily_pipeline.run_now(repo, capset, on_progress=progress)


def test_pipeline_adj_start_fills_local_gap(monkeypatch, tmp_path):
    _write_adj_store(tmp_path, [date(2026, 11, 23)])
    captured: dict = {}

    def fake_sync(
        symbols, repo, capset, start_time=None, end_time=None, on_chunk_done=None,
        failed_out=None, failed_chunks_out=None, errors_out=None,
    ):
        captured["start_time"] = start_time
        captured["end_time"] = end_time
        return 0, []

    result = _run_adj_pipeline(
        monkeypatch, tmp_path, fake_sync, now=datetime(2026, 12, 19, 15, 35, tzinfo=CN_TZ),
    )

    # 二轮 P1: 无水位冷启动且本地已有数据 → 固定 365 天安全回溯, 覆盖 11-24.. 缺口。
    assert captured["start_time"] == datetime(2025, 12, 19, 15, 35)
    assert result["stage_errors"] == []


def test_pipeline_all_adj_chunks_failed_is_stage_error_not_success(
    monkeypatch, tmp_path, caplog
):
    _write_adj_store(tmp_path, [date(2026, 11, 23)])
    captured: dict = {}

    def fake_sync(
        symbols, repo, capset, start_time=None, end_time=None, on_chunk_done=None,
        failed_out=None, failed_chunks_out=None, errors_out=None,
    ):
        captured["start_time"] = start_time
        failed_out.extend(symbols)
        failed_chunks_out.extend(range(1, 31))
        errors_out.extend(f"chunk {i}/30: HTTP 403 Forbidden" for i in range(1, 31))
        return 0, []

    events: list[tuple[str, int, str]] = []
    with (
        caplog.at_level(logging.INFO, logger=daily_pipeline.logger.name),
        pytest.raises(daily_pipeline.PipelineStageError) as exc_info,
    ):
        _run_adj_pipeline(
            monkeypatch,
            tmp_path,
            fake_sync,
            now=datetime(2026, 12, 19, 15, 35, tzinfo=CN_TZ),
            events=events,
        )

    joined = "; ".join(exc_info.value.errors)
    assert "除权因子同步不完整" in joined
    assert "30 个分块" in joined and "30 只标的" in joined
    assert "403" in joined
    assert captured["start_time"] == datetime(2025, 12, 19, 15, 35)
    assert not any("no new factors" in record.getMessage() for record in caplog.records)
    assert not any("无新增" in msg for _stage, _pct, msg in events)
    assert any(record.levelno >= logging.ERROR for record in caplog.records)


def test_pipeline_partial_adj_failure_refreshes_written_view_and_errors(
    monkeypatch, tmp_path,
):
    def fake_sync(
        symbols, repo, capset, start_time=None, end_time=None, on_chunk_done=None,
        failed_out=None, failed_chunks_out=None, errors_out=None,
    ):
        failed_out.append("600001.SH")
        failed_chunks_out.append(2)
        errors_out.append("chunk 2/2: HTTP 429 Too Many Requests")
        return 3, ["600000.SH"]

    refresh_calls: list[str] = []
    with pytest.raises(daily_pipeline.PipelineStageError) as exc_info:
        _run_adj_pipeline(
            monkeypatch,
            tmp_path,
            fake_sync,
            now=datetime(2026, 12, 19, 15, 35, tzinfo=CN_TZ),
            refresh_calls=refresh_calls,
        )

    assert "adj_factor" in refresh_calls
    joined = "; ".join(exc_info.value.errors)
    assert "除权因子同步不完整" in joined and "429" in joined


# ── 3. ST 历史安全增量合并 + 调度 ─────────────────────────────────────────


def _write_st_instruments(data_dir, symbols: list[str]) -> None:
    path = data_dir / "instruments" / "instruments.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": symbols,
        "name": ["示例"] * len(symbols),
        "listing_date": ["2020-01-02"] * len(symbols),
    }).write_parquet(path)


def _seed_st_rows(data_dir, rows: list[dict]) -> None:
    path = st_history_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    intervals_frame(rows).write_parquet(path)


def _read_st_map(data_dir) -> dict[str, list[tuple[date, date | None]]]:
    frame = pl.read_parquet(st_history_path(data_dir))
    out: dict[str, list[tuple[date, date | None]]] = {}
    for row in frame.sort(["symbol", "start_date"]).iter_rows(named=True):
        out.setdefault(row["symbol"], []).append((row["start_date"], row["end_date"]))
    return out


def test_st_history_incremental_merges_losslessly(tmp_path, monkeypatch):
    import app.services.st_history_sync as sync_mod

    monkeypatch.setattr(sync_mod, "_RETRY_BACKOFF_S", 0.0)
    symbols = ["600001.SH", "600002.SH", "600003.SH", "600004.SH"]
    _write_st_instruments(tmp_path, symbols)
    _seed_st_rows(tmp_path, [
        {
            "symbol": "600001.SH",
            "start_date": date(2020, 1, 2),
            "end_date": date(2020, 2, 3),
            "st_type": "ST",
            "source": "baostock",
        },
        {
            "symbol": "600002.SH",
            "start_date": date(2020, 1, 2),
            "end_date": None,
            "st_type": "ST",
            "source": "baostock",
        },
        {
            "symbol": "600004.SH",
            "start_date": date(2020, 1, 2),
            "end_date": None,
            "st_type": "ST",
            "source": "baostock",
        },
    ])
    seen_windows: dict[str, tuple[date, date]] = {}

    def fetch(code: str, start: date, end: date):
        symbol = {"sh.600001": "600001.SH", "sh.600002": "600002.SH",
                  "sh.600003": "600003.SH", "sh.600004": "600004.SH"}[code]
        seen_windows[symbol] = (start, end)
        if symbol == "600001.SH":
            return [(date(2026, 12, 1), False), (date(2026, 12, 2), False)]
        if symbol == "600002.SH":
            return [
                (date(2026, 12, 1), True),
                (date(2026, 12, 2), True),
                (date(2026, 12, 3), False),
            ]
        if symbol == "600003.SH":
            return [
                (date(2026, 12, 1), False),
                (date(2026, 12, 2), True),
                (date(2026, 12, 3), True),
            ]
        raise RuntimeError("transient upstream down")

    failed: list[str] = []
    written = sync_mod.sync_st_history_incremental(
        tmp_path,
        days=30,
        end=date(2026, 12, 20),
        fetch_flags=fetch,
        failed_out=failed,
    )

    merged = _read_st_map(tmp_path)
    assert merged["600001.SH"] == [(date(2020, 1, 2), date(2020, 2, 3))]
    assert merged["600002.SH"] == [(date(2020, 1, 2), date(2026, 12, 3))]
    assert merged["600003.SH"] == [(date(2026, 12, 2), None)]
    assert merged["600004.SH"] == [(date(2020, 1, 2), None)]
    assert failed == ["600004.SH"]
    assert written == 4
    assert seen_windows == {
        symbol: (date(2026, 11, 20), date(2026, 12, 20)) for symbol in symbols
    }


def test_st_history_incremental_continues_open_interval_without_duplicate(tmp_path, monkeypatch):
    import app.services.st_history_sync as sync_mod

    monkeypatch.setattr(sync_mod, "_RETRY_BACKOFF_S", 0.0)
    _write_st_instruments(tmp_path, ["600002.SH"])
    _seed_st_rows(tmp_path, [{
        "symbol": "600002.SH",
        "start_date": date(2020, 1, 2),
        "end_date": None,
        "st_type": "ST",
        "source": "baostock",
    }])

    def fetch(code: str, start: date, end: date):
        return [(date(2026, 12, 1), True), (date(2026, 12, 2), True)]

    written = sync_mod.sync_st_history_incremental(
        tmp_path, days=30, end=date(2026, 12, 20), fetch_flags=fetch,
    )

    assert written == 1
    assert _read_st_map(tmp_path)["600002.SH"] == [(date(2020, 1, 2), None)]


def test_st_history_incremental_closes_then_reopens(tmp_path, monkeypatch):
    import app.services.st_history_sync as sync_mod

    monkeypatch.setattr(sync_mod, "_RETRY_BACKOFF_S", 0.0)
    _write_st_instruments(tmp_path, ["600002.SH"])
    _seed_st_rows(tmp_path, [{
        "symbol": "600002.SH",
        "start_date": date(2020, 1, 2),
        "end_date": None,
        "st_type": "ST",
        "source": "baostock",
    }])

    def fetch(code: str, start: date, end: date):
        return [
            (date(2026, 12, 1), True),
            (date(2026, 12, 2), False),
            (date(2026, 12, 3), True),
        ]

    sync_mod.sync_st_history_incremental(
        tmp_path, days=30, end=date(2026, 12, 20), fetch_flags=fetch,
    )

    assert _read_st_map(tmp_path)["600002.SH"] == [
        (date(2020, 1, 2), date(2026, 12, 2)),
        (date(2026, 12, 3), None),
    ]


def test_st_history_incremental_retries_transient_fetch(tmp_path, monkeypatch):
    import app.services.st_history_sync as sync_mod

    monkeypatch.setattr(sync_mod, "_RETRY_BACKOFF_S", 0.0)
    _write_st_instruments(tmp_path, ["600002.SH"])
    _seed_st_rows(tmp_path, [{
        "symbol": "600002.SH",
        "start_date": date(2020, 1, 2),
        "end_date": None,
        "st_type": "ST",
        "source": "baostock",
    }])
    calls = {"n": 0}

    def fetch(code: str, start: date, end: date):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("connection reset")
        return [(date(2026, 12, 1), False)]

    failed: list[str] = []
    written = sync_mod.sync_st_history_incremental(
        tmp_path,
        days=30,
        end=date(2026, 12, 20),
        fetch_flags=fetch,
        failed_out=failed,
    )

    assert calls["n"] == 2
    assert written == 1
    assert failed == []
    assert _read_st_map(tmp_path)["600002.SH"] == [(date(2020, 1, 2), date(2026, 12, 1))]


def test_st_history_incremental_atomic_write_keeps_old_on_crash(tmp_path, monkeypatch):
    import app.services.st_history_sync as sync_mod

    monkeypatch.setattr(sync_mod, "_RETRY_BACKOFF_S", 0.0)
    _write_st_instruments(tmp_path, ["600002.SH"])
    _seed_st_rows(tmp_path, [{
        "symbol": "600002.SH",
        "start_date": date(2020, 1, 2),
        "end_date": None,
        "st_type": "ST",
        "source": "baostock",
    }])
    old = pl.read_parquet(st_history_path(tmp_path))
    real_write = pl.DataFrame.write_parquet

    def broken_write(self, file, *args, **kwargs):
        Path(file).write_bytes(b"PAR1truncated")
        raise OSError("simulated kill during write_parquet")

    monkeypatch.setattr(pl.DataFrame, "write_parquet", broken_write)

    def fetch(code: str, start: date, end: date):
        return [(date(2026, 12, 1), False)]

    with pytest.raises(OSError, match="simulated kill"):
        sync_mod.sync_st_history_incremental(
            tmp_path, days=30, end=date(2026, 12, 20), fetch_flags=fetch,
        )

    monkeypatch.setattr(pl.DataFrame, "write_parquet", real_write)
    assert pl.read_parquet(st_history_path(tmp_path)).equals(old)
    assert not list((tmp_path / "st_history").glob("*.tmp"))


def test_st_history_enabled_respects_env_and_pytest(monkeypatch):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("ST_HISTORY_SYNC_ENABLED", "0")
    assert st_history_sync.enabled() is False
    monkeypatch.setenv("ST_HISTORY_SYNC_ENABLED", "1")
    assert st_history_sync.enabled() is True
    monkeypatch.delenv("ST_HISTORY_SYNC_ENABLED", raising=False)
    assert st_history_sync.enabled() is True
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "test")
    assert st_history_sync.enabled() is False


class _FakeTimer:
    instances: ClassVar[list[_FakeTimer]] = []

    def __init__(self, interval, function, args=None, kwargs=None):
        self.interval = interval
        self.function = function
        self.args = args or ()
        self.kwargs = kwargs or {}
        self.daemon = False
        self.started = False
        _FakeTimer.instances.append(self)

    def start(self):
        self.started = True


def test_start_scheduler_registers_st_history_incremental_job(monkeypatch):
    _FakeTimer.instances = []
    monkeypatch.setattr(daily_pipeline.threading, "Timer", _FakeTimer)
    monkeypatch.setattr(preferences, "get_pipeline_schedule", lambda: {"hour": 15, "minute": 35})
    monkeypatch.setattr(preferences, "get_instruments_schedule", lambda: {"hour": 9, "minute": 10})
    monkeypatch.setattr(preferences, "get_depth_finalize_time", lambda: {"hour": 15, "minute": 2})
    monkeypatch.setattr(preferences, "get_review_schedule", lambda: {"enabled": False, "hour": 16, "minute": 0})

    async def _run():
        sched = daily_pipeline.start_scheduler(object(), object())
        try:
            return {job.id: job for job in sched.get_jobs()}
        finally:
            sched.shutdown(wait=False)

    jobs = asyncio.run(_run())
    job = jobs[daily_pipeline.ST_HISTORY_JOB_ID]
    assert job.coalesce is True
    assert job.misfire_grace_time == 3600
    trigger_text = str(job.trigger)
    assert "hour='18'" in trigger_text
    assert "minute='50'" in trigger_text
    assert "day_of_week='mon-fri'" in trigger_text


class _FakeJobStore:
    def __init__(self):
        self.created = False
        self.progress_calls: list[tuple] = []
        self.succeeded: tuple[str, object] | None = None
        self.failed: tuple[str, str] | None = None

    def create(self):
        self.created = True
        return "job-1", True

    def progress(self, job_id, stage, pct, msg, **kwargs):
        self.progress_calls.append((job_id, stage, pct, msg, kwargs))

    def succeed(self, job_id, result):
        self.succeeded = (job_id, result)

    def fail(self, job_id, error):
        self.failed = (job_id, error)


def _install_fake_job_store(monkeypatch) -> _FakeJobStore:
    store = _FakeJobStore()
    released: list[str | None] = []
    monkeypatch.setattr(pipeline_jobs, "job_store", store)
    monkeypatch.setattr(pipeline_jobs, "try_acquire_run_slot", lambda owner="": True)
    monkeypatch.setattr(pipeline_jobs, "release_run_slot", lambda owner=None: released.append(owner))
    monkeypatch.setattr(pipeline_jobs, "run_with_capacity", lambda job_id, fn: fn())
    store.released = released  # type: ignore[attr-defined]
    return store


def test_scheduled_st_history_skips_when_disabled(monkeypatch, tmp_path):
    monkeypatch.setattr(st_history_sync, "enabled", lambda: False)
    called: list = []
    monkeypatch.setattr(
        st_history_sync, "sync_st_history_incremental",
        lambda *a, **k: called.append((a, k)),
    )
    monkeypatch.setattr(
        daily_pipeline, "_run_tracked",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("disabled job must not run")),
    )
    daily_pipeline._scheduled_st_history_incremental(
        SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    )
    assert called == []


def test_scheduled_st_history_records_success_in_job_store(monkeypatch, tmp_path):
    store = _install_fake_job_store(monkeypatch)
    monkeypatch.setattr(st_history_sync, "enabled", lambda: True)
    calls: list[tuple] = []

    def fake_incremental(data_dir, **kwargs):
        calls.append((data_dir, kwargs))
        return 4

    monkeypatch.setattr(st_history_sync, "sync_st_history_incremental", fake_incremental)
    daily_pipeline._scheduled_st_history_incremental(
        SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    )

    assert store.created is True
    assert calls and calls[0][0] == tmp_path
    assert store.succeeded == ("job-1", {"st_history_intervals": 4})
    assert store.failed is None
    assert store.released == ["job-1"]
    assert store.progress_calls[0][0] == "job-1"


def test_scheduled_st_history_failure_is_isolated_and_marks_job_failed(
    monkeypatch, tmp_path, caplog
):
    store = _install_fake_job_store(monkeypatch)
    monkeypatch.setattr(st_history_sync, "enabled", lambda: True)

    def boom(data_dir, **kwargs):
        raise RuntimeError("upstream down")

    monkeypatch.setattr(st_history_sync, "sync_st_history_incremental", boom)

    with caplog.at_level(logging.ERROR, logger=daily_pipeline.logger.name):
        daily_pipeline._scheduled_st_history_incremental(
            SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
        )

    assert store.created is True
    assert store.failed is not None and store.failed[0] == "job-1"
    assert store.succeeded is None
    assert store.released == ["job-1"]
    assert any(record.levelno >= logging.ERROR for record in caplog.records)
