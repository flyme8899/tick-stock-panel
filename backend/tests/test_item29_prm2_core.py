"""Item 29 PR-M2: 按日 .basis sidecar 守卫、分钟读写口径保护与迁移修复。

覆盖 (TDD 先红后绿):
- 按日 sidecar 原子读写 / 损坏 JSON 降级 / 全局 .raw_basis 冲突识别;
- audit_minute_day_vs_daily 四态分类: raw / raw_missing_close_auction /
  qfq_as_of_cutoff / mixed_or_unknown (含 09:30 零成交量占位 bar 容忍);
- migrate_minute_to_raw 对缺 15:00 集合竞价分区 (688498 形态) 跳过不缩放,
  对无法归类分区 fail-closed 不写盘;
- 混合目录读取侧 O(1) 守卫 + 全局标记与冲突 sidecar 拒绝二次投影;
- sync_minute_batch / sync_and_persist_minute 对 raw 日期强制 adjust="none";
- minute_refresh 写入 raw 分区后落 sidecar;
- 盘后单日口径复核更新 sidecar caliber_ok/caliber_note.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime
from pathlib import Path
from threading import Lock
from types import SimpleNamespace

import polars as pl
import pytest

from app.market_time import CN_TZ
from app.services import kline_sync, minute_adjust, minute_caliber, minute_refresh, preferences
from app.services.price_basis import lookup_minute_price_factors, minute_reads_are_adjusted
from app.tickflow.repository import DataStore, KlineRepository

AA = "600001.SH"
STAR = "688498.SH"
DAY = date(2026, 10, 12)
QFQ_DAY = date(2026, 8, 20)
EX_DATE = date(2026, 9, 15)
EX_FACTOR = 1.25


# ---------------------------------------------------------------- 夹具

def _minute_frame(entries: list[dict]) -> pl.DataFrame:
    """entries: symbol, datetime, open, high, low, close, volume, amount."""
    return pl.DataFrame({
        "symbol": [e["symbol"] for e in entries],
        "datetime": [e["datetime"] for e in entries],
        "open": [e["open"] for e in entries],
        "high": [e["high"] for e in entries],
        "low": [e["low"] for e in entries],
        "close": [e["close"] for e in entries],
        "volume": [e["volume"] for e in entries],
        "amount": [e["amount"] for e in entries],
    })


def _raw_day_bars(
    day: date,
    symbol: str = AA,
    *,
    open_: float = 10.0,
    high: float = 10.5,
    low: float = 9.8,
    close: float = 10.0,
    amount: float = 1_000_000.0,
    placeholder_open: float | None = None,
) -> pl.DataFrame:
    entries: list[dict] = []
    t0 = datetime(day.year, day.month, day.day, 9, 30)
    if placeholder_open is not None:
        entries.append({
            "symbol": symbol, "datetime": t0,
            "open": placeholder_open, "high": placeholder_open,
            "low": placeholder_open, "close": placeholder_open,
            "volume": 0.0, "amount": 0.0,
        })
    entries.extend([
        {
            "symbol": symbol, "datetime": datetime(day.year, day.month, day.day, 9, 31),
            "open": open_, "high": high, "low": low, "close": open_,
            "volume": 100.0, "amount": amount * 0.4,
        },
        {
            "symbol": symbol, "datetime": datetime(day.year, day.month, day.day, 14, 57),
            "open": open_, "high": high, "low": low, "close": close,
            "volume": 100.0, "amount": amount * 0.6,
        },
    ])
    return _minute_frame(entries)


def _close_auction_missing_bars(day: date, symbol: str = STAR) -> pl.DataFrame:
    """688498 形态: 缺 15:00 收盘竞价 → OHL 与日K一致, 仅 close 偏离 +1.15%,
    amount 约低 1%。"""
    amount = 1_000_000.0
    entries = [
        {
            "symbol": symbol, "datetime": datetime(day.year, day.month, day.day, 9, 31),
            "open": 10.0, "high": 10.5, "low": 9.8, "close": 10.05,
            "volume": 100.0, "amount": amount * 0.49,
        },
        {
            "symbol": symbol, "datetime": datetime(day.year, day.month, day.day, 14, 57),
            "open": 10.05, "high": 10.4, "low": 9.9, "close": 10.115,
            "volume": 100.0, "amount": amount * 0.50,
        },
    ]
    return _minute_frame(entries)


def _qfq_bars(day: date, symbol: str = AA, scale: float = EX_FACTOR) -> pl.DataFrame:
    """旧前复权 (as-of-cutoff) 落盘: 价格 = raw / scale, amount 保持原始。"""
    raw = 10.0
    k = 1.0 / scale
    entries = [
        {
            "symbol": symbol, "datetime": datetime(day.year, day.month, day.day, 9, 31),
            "open": raw * k, "high": raw * 1.05 * k, "low": raw * 0.98 * k,
            "close": raw * k, "volume": 100.0, "amount": 400_000.0,
        },
        {
            "symbol": symbol, "datetime": datetime(day.year, day.month, day.day, 14, 57),
            "open": raw * k, "high": raw * 1.05 * k, "low": raw * 0.98 * k,
            "close": raw * k, "volume": 100.0, "amount": 600_000.0,
        },
    ]
    return _minute_frame(entries)


def _daily_rows(rows: list[dict], day: date | None = None) -> pl.DataFrame:
    out = {
        "symbol": [r["symbol"] for r in rows],
        "open": [r.get("open", 10.0) for r in rows],
        "high": [r.get("high", 10.5) for r in rows],
        "low": [r.get("low", 9.8) for r in rows],
        "close": [r.get("close", 10.0) for r in rows],
        "amount": [r.get("amount", 1_000_000.0) for r in rows],
    }
    if day is not None:
        out["date"] = [day] * len(rows)
    return pl.DataFrame(out)


def _write_minute(data_dir: Path, day: date, df: pl.DataFrame, *, root_name: str = "kline_minute") -> Path:
    d = data_dir / root_name / f"date={day.isoformat()}"
    d.mkdir(parents=True, exist_ok=True)
    path = d / "part.parquet"
    df.write_parquet(path)
    return path


def _write_daily(data_dir: Path, day: date, df: pl.DataFrame, *, root_name: str = "kline_daily") -> Path:
    d = data_dir / root_name / f"date={day.isoformat()}"
    d.mkdir(parents=True, exist_ok=True)
    path = d / "part.parquet"
    df.write_parquet(path)
    return path


def _write_factors(data_dir: Path, rows: list[tuple[str, date, float]]) -> None:
    d = data_dir / "adj_factor"
    d.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {
            "symbol": [r[0] for r in rows],
            "trade_date": [r[1] for r in rows],
            "ex_factor": [r[2] for r in rows],
        },
        schema={"symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64},
    ).write_parquet(d / "all.parquet")


# ---------------------------------------------------------------- sidecar

def test_day_basis_sidecar_atomic_roundtrip_and_bad_bytes(tmp_path, caplog):
    day = date(2026, 10, 12)
    path = minute_adjust.write_day_basis(
        tmp_path, day, basis="raw", source="unit", row_count=3,
        caliber_ok=True, caliber_note="raw",
    )
    assert path == tmp_path / "kline_minute" / ".basis" / "2026-10-12.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    for key in ("trade_date", "basis", "source", "row_count", "caliber_ok", "caliber_note", "updated_at"):
        assert key in payload
    assert payload["trade_date"] == "2026-10-12"
    assert payload["basis"] == "raw"
    assert minute_adjust.read_day_basis(tmp_path, day)["basis"] == "raw"

    # 非 UTF-8 坏字节 → WARNING 降级 None, 不抛异常
    path.write_bytes(b"\xff\xfe\x00not-json")
    with caplog.at_level(logging.WARNING, logger=minute_adjust.logger.name):
        assert minute_adjust.read_day_basis(tmp_path, day) is None
    assert any(rec.levelno >= logging.WARNING for rec in caplog.records)
    info = minute_adjust.resolve_day_basis(tmp_path, day)
    assert info["basis"] == "unknown"
    assert info["conflict"] is False


def test_resolve_day_basis_conflict_detection(tmp_path):
    day = date(2026, 10, 12)
    minute_adjust.mark_minute_basis_raw(tmp_path)

    # 全局标记存在、无 sidecar → raw
    info = minute_adjust.resolve_day_basis(tmp_path, day)
    assert info["basis"] == "raw" and info["conflict"] is False

    # 全局标记存在但当日 sidecar 明确 qfq → 冲突
    minute_adjust.write_day_basis(
        tmp_path, day, basis="qfq_as_of_cutoff", source="unit", caliber_ok=True,
    )
    info = minute_adjust.resolve_day_basis(tmp_path, day)
    assert info["conflict"] is True
    assert info["basis"] == "qfq_as_of_cutoff"

    # caliber_ok=False 也视为冲突
    minute_adjust.write_day_basis(
        tmp_path, day, basis="raw", source="unit", caliber_ok=False, caliber_note="mixed",
    )
    info = minute_adjust.resolve_day_basis(tmp_path, day)
    assert info["conflict"] is True


# ---------------------------------------------------------------- audit

def test_audit_classifies_raw_and_tolerates_zero_volume_placeholder():
    df = _raw_day_bars(DAY, placeholder_open=9.5)
    daily = _daily_rows([{"symbol": AA}], DAY)
    result = minute_caliber.audit_minute_day_vs_daily(df, daily, DAY)
    assert result["classification"] == "raw"
    assert result["first_open_mismatch_count"] == 1
    assert result["placeholder_open_tolerated"] == 1


def test_audit_classifies_close_auction_missing_688498_shape():
    df = _close_auction_missing_bars(DAY)
    daily = _daily_rows([{"symbol": STAR, "close": 10.0, "amount": 1_000_000.0}], DAY)
    result = minute_caliber.audit_minute_day_vs_daily(df, daily, DAY)
    assert result["classification"] == "raw_missing_close_auction"
    assert result["close_mismatch"] >= 1
    assert result["amount_ratio_median"] == pytest.approx(0.99, abs=1e-6)


def test_audit_classifies_qfq_as_of_cutoff_only_with_scale_map():
    df = _qfq_bars(QFQ_DAY)
    daily = _daily_rows([{"symbol": AA}], QFQ_DAY)
    without = minute_caliber.audit_minute_day_vs_daily(df, daily, QFQ_DAY)
    assert without["classification"] == "mixed_or_unknown"
    with_scales = minute_caliber.audit_minute_day_vs_daily(
        df, daily, QFQ_DAY, adj_scale_map={AA: EX_FACTOR},
    )
    assert with_scales["classification"] == "qfq_as_of_cutoff"


def test_audit_missing_daily_anchor_is_mixed_or_unknown():
    df = _raw_day_bars(DAY)
    result = minute_caliber.audit_minute_day_vs_daily(df, pl.DataFrame(), DAY)
    assert result["classification"] == "mixed_or_unknown"
    assert result["missing_daily"] == 1


def test_build_scale_map_from_factors_respects_cutoff():
    factors = pl.DataFrame({
        "symbol": [AA, AA],
        "trade_date": [date(2026, 9, 15), date(2026, 10, 20)],
        "ex_factor": [1.25, 2.0],
    })
    # cutoff 2026-10-09: total_T = 1.25; D=2026-08-20 cum_D=1.0 → 1.25
    scales = minute_caliber.build_scale_map_from_factors(
        factors, QFQ_DAY, cutoff=date(2026, 10, 9),
    )
    assert scales[AA] == pytest.approx(1.25)
    # 无 cutoff: total = 1.25*2.0 = 2.5 → 2.5
    assert minute_caliber.build_scale_map_from_factors(factors, QFQ_DAY)[AA] == pytest.approx(2.5)


# ---------------------------------------------------------------- migrate

def test_migrate_skips_close_auction_missing_partition_and_writes_sidecar(tmp_path):
    part = _write_minute(tmp_path, DAY, _close_auction_missing_bars(DAY))
    original = part.read_bytes()
    _write_daily(tmp_path, DAY, _daily_rows([{"symbol": STAR, "close": 10.0, "amount": 1_000_000.0}], DAY))
    _write_factors(tmp_path, [(STAR, EX_DATE, EX_FACTOR)])

    stats = minute_adjust.migrate_minute_to_raw(tmp_path)
    assert stats["skipped_already_raw"] == 1
    assert stats["converted_symbols"] == 0
    assert stats["failed"] == 0
    assert stats["marked"] is True
    assert part.read_bytes() == original  # 绝不缩放
    assert minute_adjust.read_day_basis(tmp_path, DAY)["basis"] == "raw"


def test_migrate_fails_closed_on_unknown_partition(tmp_path):
    # 分钟与日K完全不一致 → mixed_or_unknown → 不写盘、不建全局标记
    part = _write_minute(tmp_path, DAY, _raw_day_bars(DAY, close=12.5, high=12.5))
    original = part.read_bytes()
    _write_daily(tmp_path, DAY, _daily_rows([{"symbol": AA}], DAY))
    _write_factors(tmp_path, [(AA, EX_DATE, EX_FACTOR)])

    stats = minute_adjust.migrate_minute_to_raw(tmp_path)
    assert stats["mixed_or_unknown"] == 1
    assert stats["marked"] is False
    assert minute_adjust.minute_basis_is_raw(tmp_path) is False
    assert part.read_bytes() == original
    assert minute_adjust.read_day_basis(tmp_path, DAY) is None


def test_migrate_converts_qfq_day_and_marks_raw(tmp_path):
    _write_factors(tmp_path, [(AA, EX_DATE, EX_FACTOR)])
    part = _write_minute(tmp_path, QFQ_DAY, _qfq_bars(QFQ_DAY))
    _write_daily(tmp_path, QFQ_DAY, _daily_rows([{"symbol": AA}], QFQ_DAY))

    stats = minute_adjust.migrate_minute_to_raw(tmp_path)
    assert stats["converted_symbols"] == 1
    assert stats["failed"] == 0
    assert stats["marked"] is True
    stored = pl.read_parquet(part)
    assert stored["close"][-1] == pytest.approx(10.0)
    assert stored["amount"][-1] == pytest.approx(600_000.0)
    assert minute_adjust.read_day_basis(tmp_path, QFQ_DAY)["basis"] == "raw"


# ---------------------------------------------------------------- 读取侧守卫

def _mixed_repo(tmp_path):
    old_day = date(2026, 6, 30)
    new_day = date(2026, 6, 29)
    daily_frame = pl.DataFrame({
        "symbol": [AA, AA],
        "date": [old_day, new_day],
        "close": [8.0, 8.0],
        "raw_close": [10.0, 10.0],
    })

    class _Repo:
        def __init__(self):
            self.store = SimpleNamespace(data_dir=tmp_path)

        def get_daily_batch(self, symbols, start, end, columns=None):
            frame = daily_frame
            if columns:
                frame = frame.select([c for c in columns if c in frame.columns])
            return frame

    return _Repo(), old_day, new_day


def test_mixed_directory_read_guard_and_conflict_sidecar(tmp_path):
    _write_factors(tmp_path, [(AA, EX_DATE, EX_FACTOR)])
    old_day = date(2026, 6, 30)
    new_day = date(2026, 6, 29)
    _write_minute(tmp_path, old_day, _raw_day_bars(old_day))
    _write_minute(tmp_path, new_day, _raw_day_bars(new_day))
    minute_adjust.write_day_basis(tmp_path, new_day, basis="raw", source="minute_refresh", caliber_ok=True)

    repo, _, _ = _mixed_repo(tmp_path)
    kline_repo = KlineRepository(DataStore(tmp_path))

    # 无全局标记: 明确 raw 的新日与旧日都原样返回 (raw 语义)
    for day in (old_day, new_day):
        out = kline_repo._maybe_adjust_minute(_raw_day_bars(day), "stock")
        assert out["close"][0] == pytest.approx(10.0)

    # 混合目录: 仅明确 raw 的新日需要乘因子投影到复权尺度; 旧日无 sidecar 不二次复权
    factors = lookup_minute_price_factors(repo, [AA], [old_day, new_day], "stock")
    assert (AA, new_day.isoformat()) in factors
    assert factors[(AA, new_day.isoformat())] == pytest.approx(0.8)
    assert (AA, old_day.isoformat()) not in factors
    assert minute_reads_are_adjusted(tmp_path) is False
    assert minute_reads_are_adjusted(tmp_path, new_day) is False

    # 全局 .raw_basis 开启: 两日都投影; 冲突 sidecar 当日拒绝投影 (原样返回)
    minute_adjust.mark_minute_basis_raw(tmp_path)
    adjusted_old = kline_repo._maybe_adjust_minute(_raw_day_bars(old_day), "stock")
    adjusted_new = kline_repo._maybe_adjust_minute(_raw_day_bars(new_day), "stock")
    assert adjusted_old["close"][0] == pytest.approx(8.0)
    assert adjusted_new["close"][0] == pytest.approx(8.0)
    assert minute_reads_are_adjusted(tmp_path, new_day) is True

    minute_adjust.write_day_basis(
        tmp_path, new_day, basis="qfq_as_of_cutoff", source="unit", caliber_ok=True,
    )
    conflicted = kline_repo._maybe_adjust_minute(_raw_day_bars(new_day), "stock")
    assert conflicted["close"][0] == pytest.approx(10.0)  # 拒绝二次投影
    still_adjusted = kline_repo._maybe_adjust_minute(_raw_day_bars(old_day), "stock")
    assert still_adjusted["close"][0] == pytest.approx(8.0)
    assert minute_reads_are_adjusted(tmp_path, new_day) is False
    assert minute_reads_are_adjusted(tmp_path, old_day) is True


# ---------------------------------------------------------------- 写入守卫

def test_sync_minute_batch_forces_adjust_none_for_raw_day_sidecar(tmp_path, monkeypatch):
    day = date(2026, 12, 18)
    minute_adjust.write_day_basis(tmp_path, day, basis="raw", source="minute_refresh", caliber_ok=True)
    captured: dict = {}

    class _FakeKlines:
        @staticmethod
        def batch(symbols, period, start_time=None, end_time=None, **kwargs):
            captured["adjust"] = kwargs.get("adjust")
            return []

    class _FakeClient:
        klines = _FakeKlines

    monkeypatch.setattr(kline_sync, "_try_custom_minute", lambda *a, **kw: (None, True))
    monkeypatch.setattr(kline_sync, "get_client", lambda: _FakeClient())
    kline_sync.sync_minute_batch(
        [AA],
        start_time=datetime(2026, 12, 18, 9, 25, tzinfo=CN_TZ),
        end_time=datetime(2026, 12, 18, 15, 5, tzinfo=CN_TZ),
        batch_size=100,
        rpm=60,
        data_dir=tmp_path,
        raw_basis=False,
    )
    assert captured["adjust"] == "none"


def test_sync_and_persist_minute_uses_raw_for_raw_day_and_keeps_sidecar(tmp_path, monkeypatch):
    day = date(2026, 12, 18)
    now = datetime(2026, 12, 18, 15, 5, tzinfo=CN_TZ)
    _write_minute(tmp_path, day, _raw_day_bars(day))
    minute_adjust.write_day_basis(tmp_path, day, basis="raw", source="minute_refresh", caliber_ok=True)

    captured: dict = {}
    new_df = _raw_day_bars(day, close=10.1, amount=1_050_000.0)

    def fake_sync(symbols, **kwargs):
        captured.update(kwargs)
        on_segment = kwargs.get("on_segment")
        if on_segment is not None:
            on_segment(new_df)
            return pl.DataFrame()
        return new_df

    monkeypatch.setattr(kline_sync.preferences, "get_minute_data_provider", lambda: "tickflow")
    monkeypatch.setattr(kline_sync.preferences, "get_minute_sync_segment_days", lambda: 20)
    monkeypatch.setattr(kline_sync, "cn_now", lambda: now)
    monkeypatch.setattr(kline_sync, "_cleanup_null_datetime_minute", lambda repo: None)
    monkeypatch.setattr(kline_sync, "_migrate_symbol_to_date_partition", lambda repo: None)
    monkeypatch.setattr(kline_sync, "resolve_limit", lambda *a, **kw: SimpleNamespace(batch=100, rpm=60))
    monkeypatch.setattr(kline_sync, "sync_minute_batch", fake_sync)
    monkeypatch.setattr(kline_sync, "_write_minute_partition", lambda df, d: df.height)

    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        db=SimpleNamespace(execute=lambda sql: None),
        _write_lock=Lock(),
        execute_one=lambda sql: (datetime(2026, 12, 18, 14, 30),),
    )
    capset = SimpleNamespace(has=lambda cap: True)
    written = kline_sync.sync_and_persist_minute([AA], repo, capset, days=5)
    assert written == new_df.height
    assert captured["raw_basis"] is True
    assert minute_adjust.read_day_basis(tmp_path, day)["basis"] == "raw"


def test_minute_refresh_writes_raw_day_sidecar(tmp_path, monkeypatch):
    _isolated_prefs = tmp_path / "preferences.json"
    monkeypatch.setattr(preferences, "_path", lambda: _isolated_prefs)
    preferences._invalidate_cache()
    preferences.save({"minute_refresh_enabled": True})
    monkeypatch.setattr(preferences, "get_full_minute_data_provider", lambda: "tickflow")
    from app.services import trading_day
    monkeypatch.setattr(trading_day, "is_trading_day", lambda now=None: None)
    monkeypatch.setattr(minute_refresh, "_in_continuous_session", lambda now=None: True)

    day = date(2026, 8, 25)
    df = _raw_day_bars(day)

    class _Repo:
        def __init__(self):
            self.store = SimpleNamespace(data_dir=tmp_path)

        def get_instruments(self):
            return pl.DataFrame({"symbol": [AA]})

    def fake_burst(symbols, capset, *, count=300):
        return (df, 1)

    monkeypatch.setattr(kline_sync, "fetch_intraday_full_market_burst", fake_burst)
    monkeypatch.setattr(minute_refresh.MinuteRefreshService, "_today_coverage_lag_minutes", lambda self: None)

    class _CapSet:
        def has(self, cap):
            return True

    svc = minute_refresh.MinuteRefreshService(_Repo())
    svc.set_app_state(SimpleNamespace(capabilities=_CapSet()))
    svc._run_round()

    part = tmp_path / "kline_minute" / f"date={day.isoformat()}" / "part.parquet"
    assert part.exists()
    sidecar = minute_adjust.read_day_basis(tmp_path, day)
    assert sidecar is not None
    assert sidecar["basis"] == "raw"
    assert sidecar["source"] == "minute_refresh"
    assert sidecar["row_count"] == df.height
    assert minute_adjust.minute_basis_is_raw(tmp_path) is False


def test_minute_batch_api_pull_forces_raw_for_raw_day_sidecar(tmp_path, monkeypatch):
    from unittest.mock import MagicMock

    from app.api import kline as kline_api

    day = date(2026, 12, 18)
    minute_adjust.write_day_basis(tmp_path, day, basis="raw", source="minute_refresh", caliber_ok=True)
    captured: dict = {}
    live = _raw_day_bars(day, close=10.1, amount=1_050_000.0)

    def fake_sync(symbols, **kwargs):
        captured.update(kwargs)
        return live

    writes: list[pl.DataFrame] = []
    monkeypatch.setattr(kline_api.kline_sync, "sync_minute_batch", fake_sync)
    monkeypatch.setattr(
        kline_api.kline_sync, "_write_minute_partition",
        lambda df, d: writes.append(df) or df.height,
    )
    # 读取侧此时无全局标记 → 原样 raw 返回
    monkeypatch.setattr(kline_api, "minute_reads_are_adjusted", lambda *a, **k: False)

    repo = MagicMock()
    repo.store.data_dir = tmp_path
    repo.get_etf_symbol_set.return_value = set()
    repo.get_minute_batch.return_value = pl.DataFrame()
    repo._write_lock = Lock()
    capset = MagicMock()
    capset.has.return_value = True
    capset.limits.return_value = None
    request = MagicMock()
    request.app.state.repo = repo
    request.app.state.capabilities = capset

    kline_api.get_minute_batch(request, {"symbols": [AA], "date": day.isoformat()})
    assert captured.get("raw_basis") is True  # 当日 sidecar raw → 强制 adjust=none
    assert writes and writes[0].height == live.height
    sidecar = minute_adjust.read_day_basis(tmp_path, day)
    assert sidecar is not None and sidecar["basis"] == "raw"


# ---------------------------------------------------------------- 盘后复核

def test_daily_hook_updates_sidecar_caliber(tmp_path):
    _write_minute(tmp_path, DAY, _close_auction_missing_bars(DAY))
    _write_daily(tmp_path, DAY, _daily_rows([{"symbol": STAR, "close": 10.0, "amount": 1_000_000.0}], DAY))
    _write_factors(tmp_path, [(STAR, EX_DATE, EX_FACTOR)])

    result = minute_caliber.audit_day_and_update_sidecar(tmp_path, DAY)
    assert result is not None
    assert result["classification"] == "raw_missing_close_auction"
    sidecar = minute_adjust.read_day_basis(tmp_path, DAY)
    assert sidecar["basis"] == "raw"
    assert sidecar["caliber_ok"] is True
    assert "raw_missing_close_auction" in sidecar["caliber_note"]


def test_daily_hook_skips_when_minute_partition_absent(tmp_path):
    assert minute_caliber.audit_day_and_update_sidecar(tmp_path, DAY) is None
    assert minute_adjust.read_day_basis(tmp_path, DAY) is None


def test_daily_pipeline_runs_minute_caliber_hook_after_close(tmp_path, monkeypatch):
    """盘后管道日K完成后低开销复核当日分钟口径并更新 sidecar (软失败不阻断)。"""
    from app.jobs import daily_pipeline
    from app.services import data_integrity, shares_backfill
    from app.tickflow.capabilities import Cap

    day = date(2026, 12, 18)
    now = datetime(2026, 12, 18, 15, 35, tzinfo=CN_TZ)
    _write_minute(tmp_path, day, _close_auction_missing_bars(day))
    _write_daily(
        tmp_path, day,
        _daily_rows([{"symbol": STAR, "close": 10.0, "amount": 1_000_000.0}], day),
    )
    monkeypatch.setattr(daily_pipeline, "cn_today", lambda: day)
    monkeypatch.setattr(daily_pipeline, "cn_now", lambda: now)
    monkeypatch.setattr(daily_pipeline, "settings", SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(
        preferences, "load",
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
    monkeypatch.setattr(daily_pipeline, "_resolve_universe", lambda *_a, **_k: [STAR])
    monkeypatch.setattr(data_integrity, "scan_recent_integrity", lambda *_a, **_k: [])
    monkeypatch.setattr(daily_pipeline, "invalidate_data_cache", lambda *_a, **_k: None)
    monkeypatch.setattr(shares_backfill, "warn_lagging_listed_shares", lambda *_a, **_k: [])
    monkeypatch.setattr(daily_pipeline, "run_pipeline", lambda **_k: 0)
    monkeypatch.setattr(daily_pipeline, "_refresh_single_view", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_views", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_candle_patterns", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_chip", lambda *_a, **_k: {"date": None, "rows": 0})
    monkeypatch.setattr(daily_pipeline, "warn_if_enriched_too_thin", lambda *_a, **_k: 0)
    monkeypatch.setattr(kline_sync, "sync_adj_factor", lambda *_a, **_k: (0, []))

    repo = KlineRepository(DataStore(tmp_path))
    capset = SimpleNamespace(has=lambda cap: cap == Cap.ADJ_FACTOR)
    result = daily_pipeline.run_now(repo, capset)
    assert result["stage_errors"] == []
    sidecar = minute_adjust.read_day_basis(tmp_path, day)
    assert sidecar is not None
    assert sidecar["basis"] == "raw"
    assert sidecar["caliber_ok"] is True
    assert "raw_missing_close_auction" in sidecar["caliber_note"]


# ================================================================
# PR #307 收口 (Grok Bot 二轮): P2×6 + P3×4 回归
# ================================================================

SUSPENDED = "600002.SH"


def _suspended_bars(day: date, symbol: str = SUSPENDED) -> pl.DataFrame:
    """停牌/全天零成交: 分钟全零量零额, 日K amount=0。"""
    base = datetime(day.year, day.month, day.day, 9, 31)
    return _minute_frame([
        {"symbol": symbol, "datetime": base, "open": 10.0, "high": 10.0,
         "low": 10.0, "close": 10.0, "volume": 0.0, "amount": 0.0},
        {"symbol": symbol, "datetime": base.replace(hour=14, minute=57),
         "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0,
         "volume": 0.0, "amount": 0.0},
    ])


def test_audit_excludes_suspended_zero_volume_stock_from_denominator():
    df = pl.concat([_raw_day_bars(DAY), _suspended_bars(DAY)])
    daily = _daily_rows([
        {"symbol": AA, "amount": 1_000_000.0},
        {"symbol": SUSPENDED, "amount": 0.0},
    ], DAY)
    result = minute_caliber.audit_minute_day_vs_daily(df, daily, DAY)
    assert result["classification"] == "raw"
    assert result["missing_daily"] == 0
    assert result["unknown"] == 0
    assert result["suspended_zero_vol_count"] == 1
    assert result["symbols"] == 2


def test_audit_qfq_excludes_suspended_zero_volume_stock():
    df = pl.concat([_qfq_bars(QFQ_DAY), _suspended_bars(QFQ_DAY)])
    daily = _daily_rows([
        {"symbol": AA, "amount": 1_000_000.0},
        {"symbol": SUSPENDED, "amount": 0.0},
    ], QFQ_DAY)
    result = minute_caliber.audit_minute_day_vs_daily(
        df, daily, QFQ_DAY, adj_scale_map={AA: EX_FACTOR},
    )
    assert result["classification"] == "qfq_as_of_cutoff"
    assert result["missing_daily"] == 0
    assert result["unknown"] == 0
    assert result["suspended_zero_vol_count"] == 1


def test_audit_daily_only_uses_symbol_set_difference():
    minute_other = "600003.SH"
    daily_only_sym = "600004.SH"
    df = pl.concat([
        _raw_day_bars(DAY, symbol=AA),
        _raw_day_bars(DAY, symbol=minute_other),
    ])
    daily = _daily_rows([
        {"symbol": AA, "amount": 1_000_000.0},
        {"symbol": daily_only_sym, "amount": 1_000_000.0},
    ], DAY)
    result = minute_caliber.audit_minute_day_vs_daily(df, daily, DAY)
    assert result["daily_only"] == 1
    assert result["missing_daily"] == 1


def test_audit_other_day_minute_frame_returns_empty_not_whole_frame():
    df = _raw_day_bars(date(2026, 10, 13))
    daily = _daily_rows([{"symbol": AA}], DAY)
    result = minute_caliber.audit_minute_day_vs_daily(df, daily, DAY)
    assert result["classification"] == "mixed_or_unknown"
    assert result["reason"] == "empty_minute"
    assert result["symbols"] == 0


def test_audit_other_day_daily_frame_treated_as_missing_anchor():
    df = _raw_day_bars(DAY)
    daily = _daily_rows([{"symbol": AA}], date(2026, 10, 13))
    result = minute_caliber.audit_minute_day_vs_daily(df, daily, DAY)
    assert result["classification"] == "mixed_or_unknown"
    assert result["reason"] == "missing_daily_anchor"
    assert result["missing_daily"] == 1


def test_build_scale_map_dedups_duplicate_symbol_date_events():
    factors = pl.DataFrame({
        "symbol": [AA, AA, AA],
        "trade_date": [EX_DATE, EX_DATE, date(2026, 10, 20)],
        "ex_factor": [EX_FACTOR, EX_FACTOR, 2.0],
    })
    # EX_DATE 行重复 2 次: 只能乘一次 1.25 (旧实现会连乘成 1.5625)
    scales = minute_caliber.build_scale_map_from_factors(
        factors, QFQ_DAY, cutoff=date(2026, 10, 9),
    )
    assert scales[AA] == pytest.approx(EX_FACTOR)
    # 无 cutoff: 1.25 * 2.0 = 2.5 (旧实现 1.5625 * 2.0 = 3.125)
    assert minute_caliber.build_scale_map_from_factors(factors, QFQ_DAY)[AA] == pytest.approx(2.5)


def test_corrupt_day_sidecar_with_global_marker_marks_conflict(tmp_path, caplog):
    _write_factors(tmp_path, [(AA, EX_DATE, EX_FACTOR)])
    day = QFQ_DAY  # 除权日前 → 复权投影 ratio = 0.8, 可直接观测
    minute_adjust.mark_minute_basis_raw(tmp_path)
    side = minute_adjust.basis_path(tmp_path, day)
    side.parent.mkdir(parents=True, exist_ok=True)
    side.write_bytes(b"\xff\xfe not-json")

    with caplog.at_level(logging.WARNING, logger=minute_adjust.logger.name):
        info = minute_adjust.resolve_day_basis(tmp_path, day)
    assert info["conflict"] is True
    assert info["basis"] == "unknown"
    assert minute_reads_are_adjusted(tmp_path, day) is False
    repo = KlineRepository(DataStore(tmp_path))
    out = repo._maybe_adjust_minute(_raw_day_bars(day), "stock")
    assert out["close"][0] == pytest.approx(10.0)  # fail-safe 拒绝二次复权
    assert any(rec.levelno >= logging.WARNING for rec in caplog.records)


ETF = "159001.SZ"


def _write_etf_factors(data_dir: Path, rows: list[tuple[str, date, float]]) -> None:
    d = data_dir / "adj_factor_etf"
    d.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {
            "symbol": [r[0] for r in rows],
            "trade_date": [r[1] for r in rows],
            "ex_factor": [r[2] for r in rows],
        },
        schema={"symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64},
    ).write_parquet(d / "all.parquet")


def test_etf_minute_read_guard_uses_etf_minute_root(tmp_path):
    _write_etf_factors(tmp_path, [(ETF, EX_DATE, EX_FACTOR)])
    etf_root = tmp_path / "kline_etf_minute"
    day = QFQ_DAY
    assert minute_reads_are_adjusted(tmp_path, day) is False  # 股票根未标记
    minute_adjust.mark_minute_basis_raw(tmp_path, minute_root=etf_root)
    assert minute_reads_are_adjusted(tmp_path, day, minute_root=etf_root) is True

    repo = KlineRepository(DataStore(tmp_path))
    projected = repo._maybe_adjust_minute(_raw_day_bars(day, symbol=ETF), "etf")
    assert projected["close"][0] == pytest.approx(10.0 / EX_FACTOR)  # ETF 根标记生效

    # ETF 冲突 sidecar 写在 kline_etf_minute/.basis, 股票目录不被污染
    minute_adjust.write_day_basis(
        tmp_path, day, basis="qfq_as_of_cutoff", source="unit", caliber_ok=True,
        minute_root=etf_root,
    )
    assert (etf_root / ".basis" / f"{day.isoformat()}.json").exists()
    assert not (tmp_path / "kline_minute" / ".basis").exists()
    assert minute_adjust.read_day_basis(tmp_path, day) is None
    assert minute_reads_are_adjusted(tmp_path, day, minute_root=etf_root) is False
    refused = repo._maybe_adjust_minute(_raw_day_bars(day, symbol=ETF), "etf")
    assert refused["close"][0] == pytest.approx(10.0)
    # 股票读取完全不受 ETF 标记/sidecar 影响 (股票根无全局标记 → 原样)
    stock_out = repo._maybe_adjust_minute(_raw_day_bars(day), "stock")
    assert stock_out["close"][0] == pytest.approx(10.0)


def test_minute_batch_api_etf_uses_etf_minute_root_for_read_and_write(tmp_path, monkeypatch):
    from unittest.mock import MagicMock

    from app.api import kline as kline_api

    day = date(2026, 12, 18)
    etf_root = tmp_path / "kline_etf_minute"
    minute_adjust.mark_minute_basis_raw(tmp_path, minute_root=etf_root)
    captured: dict = {}
    live = _raw_day_bars(day, symbol=ETF, close=10.1, amount=1_050_000.0)

    def fake_sync(symbols, **kwargs):
        captured.update(kwargs)
        return live

    monkeypatch.setattr(kline_api.kline_sync, "sync_minute_batch", fake_sync)
    monkeypatch.setattr(
        kline_api.kline_sync, "_write_minute_partition",
        lambda df, d: df.height,
    )
    monkeypatch.setattr(kline_api, "minute_reads_are_adjusted", lambda *a, **k: False)

    repo = MagicMock()
    repo.store.data_dir = tmp_path
    repo.get_etf_symbol_set.return_value = {ETF}
    repo.get_minute_batch.return_value = pl.DataFrame()
    repo._write_lock = Lock()
    capset = MagicMock()
    capset.has.return_value = True
    capset.limits.return_value = None
    request = MagicMock()
    request.app.state.repo = repo
    request.app.state.capabilities = capset

    kline_api.get_minute_batch(request, {"symbols": [ETF], "date": day.isoformat()})
    assert captured.get("raw_basis") is True  # ETF 根标记 → 强制 adjust=none
    etf_sidecar = minute_adjust.read_day_basis(tmp_path, day, minute_root=etf_root)
    assert etf_sidecar is not None and etf_sidecar["basis"] == "raw"
    assert not (tmp_path / "kline_minute" / ".basis").exists()  # 不污染股票目录


def _patch_sync_and_persist(
    monkeypatch, tmp_path, *, latest_dt, frames, write_impl=None,
):
    monkeypatch.setattr(kline_sync.preferences, "get_minute_data_provider", lambda: "tickflow")
    monkeypatch.setattr(kline_sync.preferences, "get_minute_sync_segment_days", lambda: 20)
    monkeypatch.setattr(kline_sync, "cn_now", lambda: datetime(2026, 12, 18, 15, 5, tzinfo=CN_TZ))
    monkeypatch.setattr(kline_sync, "_cleanup_null_datetime_minute", lambda repo: None)
    monkeypatch.setattr(kline_sync, "_migrate_symbol_to_date_partition", lambda repo: None)
    monkeypatch.setattr(
        kline_sync, "resolve_limit", lambda *a, **kw: SimpleNamespace(batch=100, rpm=60),
    )
    captured: dict = {}

    def fake_sync(symbols, **kwargs):
        captured.update(kwargs)
        on_segment = kwargs.get("on_segment")
        if on_segment is not None:
            for frame in frames:
                on_segment(frame)
            return pl.DataFrame()
        return pl.concat(frames) if frames else pl.DataFrame()

    monkeypatch.setattr(kline_sync, "sync_minute_batch", fake_sync)
    written_frames: list[pl.DataFrame] = []

    def default_write(df, d):
        written_frames.append(df)
        return df.height

    monkeypatch.setattr(kline_sync, "_write_minute_partition", write_impl or default_write)
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        db=SimpleNamespace(execute=lambda sql: None),
        _write_lock=Lock(),
        execute_one=lambda sql: (latest_dt,),
    )
    return repo, captured, written_frames


def test_sync_and_persist_minute_global_raw_skips_conflict_day(tmp_path, monkeypatch):
    conflict_day = date(2026, 12, 17)
    ok_day = date(2026, 12, 18)
    minute_adjust.mark_minute_basis_raw(tmp_path)
    minute_adjust.write_day_basis(
        tmp_path, conflict_day, basis="qfq_as_of_cutoff", source="unit", caliber_ok=True,
    )
    frames = [
        _raw_day_bars(conflict_day, close=10.05, amount=1_000_000.0),
        _raw_day_bars(ok_day, close=10.1, amount=1_050_000.0),
    ]
    repo, captured, written_frames = _patch_sync_and_persist(
        monkeypatch, tmp_path, latest_dt=datetime(2026, 12, 17, 14, 30), frames=frames,
    )
    written = kline_sync.sync_and_persist_minute(
        [AA], repo, SimpleNamespace(has=lambda cap: True), days=5,
    )
    assert captured.get("raw_basis") is True
    written_days = {
        d for f in written_frames
        for d in f.select(pl.col("datetime").dt.date()).to_series().to_list()
    }
    assert written_days == {ok_day}
    assert written == frames[1].height
    assert minute_adjust.read_day_basis(tmp_path, conflict_day)["basis"] == "qfq_as_of_cutoff"
    assert minute_adjust.read_day_basis(tmp_path, ok_day)["basis"] == "raw"


def test_sync_and_persist_minute_skips_sidecar_when_zero_rows_written(tmp_path, monkeypatch):
    day = date(2026, 12, 18)
    minute_adjust.mark_minute_basis_raw(tmp_path)
    repo, _captured, _ = _patch_sync_and_persist(
        monkeypatch, tmp_path,
        latest_dt=datetime(2026, 12, 17, 14, 30),
        frames=[_raw_day_bars(day)],
        write_impl=lambda df, d: 0,
    )
    written = kline_sync.sync_and_persist_minute(
        [AA], repo, SimpleNamespace(has=lambda cap: True), days=5,
    )
    assert written == 0
    assert minute_adjust.read_day_basis(tmp_path, day) is None


def test_sync_and_persist_minute_mixed_window_keeps_brand_new_day(tmp_path, monkeypatch):
    old_day = date(2026, 12, 16)
    raw_day = date(2026, 12, 17)
    new_day = date(2026, 12, 18)
    _write_minute(tmp_path, old_day, _raw_day_bars(old_day))
    _write_minute(tmp_path, raw_day, _raw_day_bars(raw_day))
    minute_adjust.write_day_basis(
        tmp_path, raw_day, basis="raw", source="minute_refresh", caliber_ok=True,
    )
    assert minute_adjust.minute_basis_is_raw(tmp_path) is False
    frames = [_raw_day_bars(old_day), _raw_day_bars(raw_day), _raw_day_bars(new_day)]
    repo, captured, written_frames = _patch_sync_and_persist(
        monkeypatch, tmp_path, latest_dt=datetime(2026, 12, 17, 14, 30), frames=frames,
    )
    written = kline_sync.sync_and_persist_minute(
        [AA], repo, SimpleNamespace(has=lambda cap: True), days=5,
    )
    assert captured.get("raw_basis") is True
    written_days = sorted({
        d for f in written_frames
        for d in f.select(pl.col("datetime").dt.date()).to_series().to_list()
    })
    assert written_days == [raw_day, new_day]  # 已有非 raw 旧分区跳过; 全新日保留
    assert written == frames[1].height + frames[2].height
    assert minute_adjust.read_day_basis(tmp_path, new_day)["basis"] == "raw"
    assert minute_adjust.read_day_basis(tmp_path, old_day) is None


def test_push_minute_reads_adjusted_passes_trade_day(tmp_path, monkeypatch):
    from app.news import push as push_mod
    from app.services import price_basis

    day = date(2026, 12, 18)
    minute_adjust.mark_minute_basis_raw(tmp_path)
    minute_adjust.write_day_basis(
        tmp_path, day, basis="qfq_as_of_cutoff", source="unit", caliber_ok=True,
    )

    class _Store:
        data_dir = tmp_path

    class _Repo:
        store = _Store()

    bars = [
        {"datetime": datetime(2026, 12, 18, 9, 31), "close": 10.0},
        {"datetime": datetime(2026, 12, 18, 9, 32), "close": 10.1},
    ]
    monkeypatch.setattr(push_mod, "_T_MINUTE_PROBE", None)
    monkeypatch.setattr(push_mod, "_repo_or_none", lambda: _Repo())
    monkeypatch.setattr(push_mod, "_minute_frames", lambda repo, symbols, d: {AA: bars})
    monkeypatch.setattr(
        push_mod, "_prior_levels", lambda symbols: {AA: {"name": "AA", "prev_close": 10.0}},
    )
    monkeypatch.setattr(push_mod, "_processed_stamps", lambda symbol, d: set())
    monkeypatch.setattr("app.market_time.cn_today", lambda: day)

    seen: list[bool] = []
    real_prev = price_basis.minute_prev_close

    def spy(prev, **kwargs):
        seen.append(kwargs.get("reads_adjusted"))
        return real_prev(prev, **kwargs)

    monkeypatch.setattr(price_basis, "minute_prev_close", spy)
    found = push_mod._minute_bars_for_symbols([AA])
    assert len(found) == 1
    assert seen == [False]  # 全局标记 + 当日冲突 sidecar → 读取未投影

    minute_adjust.write_day_basis(
        tmp_path, day, basis="raw", source="unit", caliber_ok=True,
    )
    seen.clear()
    push_mod._minute_bars_for_symbols([AA])
    assert seen == [True]
