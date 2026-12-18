"""Item 29 PR-M1 收口回归: adj 独立成功水位、ST 自适应水位、回退过滤/去重与空池显式报错。

对应 Grok Bot 复核意见:
  - P1 + P2-1: adj_factor 独立成功水位 (部分分块失败不推进, 成功推进且安静期不回溯)
  - P2-2: st_history 增量窗口基于上次成功水位自适应 + 180 天上限告警
  - P2-3: pools 护栏按大写去重计数; instruments 回退过滤非股票/退市/指数并去重
  - P2-4: 空标的池显式写入 stage_errors 并跳过依赖全市场池的同步步骤
  - P3-1/P3-2/P3-3: 调度错峰 18:50 / 重试过滤仅网络类 / 失败出参透传与显式失败
"""
from __future__ import annotations

import json
import logging
import urllib.error
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import polars as pl
import pytest

from app.jobs import daily_pipeline
from app.market_time import CN_TZ
from app.services import (
    data_integrity,
    extend_history,
    kline_sync,
    preferences,
    shares_backfill,
    st_history_sync,
)
from app.tickflow import pools
from app.tickflow.capabilities import Cap, CapabilityLimits, CapabilitySet
from app.tickflow.repository import DataStore, KlineRepository


def _symbols(count: int, start: int = 600000) -> list[str]:
    return [f"{start + i:06d}.SH" for i in range(count)]


class _BatchCap:
    def has(self, cap):
        return cap == Cap.KLINE_DAILY_BATCH


# ── P1 + P2-1: adj_factor 独立成功水位 ────────────────────────────────────


def _write_adj_store(data_dir: Path, days: list[date]) -> None:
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


def _append_adj_store(data_dir: Path, days: list[date]) -> None:
    path = data_dir / "adj_factor" / "all.parquet"
    frame = pl.read_parquet(path) if path.exists() else pl.DataFrame(
        schema={"symbol": pl.Utf8, "trade_date": pl.Date, "ex_factor": pl.Float64},
    )
    extra = pl.DataFrame(
        {
            "symbol": ["600000.SH"] * len(days),
            "trade_date": days,
            "ex_factor": [1.0] * len(days),
        },
        schema=frame.schema,
    )
    pl.concat([frame, extra]).write_parquet(path)


def _watermark_file(data_dir: Path) -> Path:
    return data_dir / "adj_factor" / ".sync_watermark.json"


def _write_watermark(data_dir: Path, day: date) -> None:
    path = _watermark_file(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"last_synced_date": day.isoformat()}), encoding="utf-8")


def _read_watermark_day(data_dir: Path) -> date | None:
    path = _watermark_file(data_dir)
    if not path.exists():
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    raw = payload.get("last_synced_date")
    return date.fromisoformat(raw) if isinstance(raw, str) else None


def _run_adj_pipeline(
    monkeypatch, tmp_path, fake_sync, *, now: datetime,
    universe: list[str] | None = None,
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
    monkeypatch.setattr(
        daily_pipeline, "_resolve_universe",
        lambda *_a, **_k: list(universe) if universe is not None else _symbols(4),
    )
    monkeypatch.setattr(data_integrity, "scan_recent_integrity", lambda *_a, **_k: [])
    monkeypatch.setattr(daily_pipeline, "invalidate_data_cache", lambda *_a, **_k: None)
    monkeypatch.setattr(shares_backfill, "warn_lagging_listed_shares", lambda *_a, **_k: [])
    monkeypatch.setattr(daily_pipeline, "run_pipeline", lambda **_k: 0)
    monkeypatch.setattr(daily_pipeline, "_refresh_single_view", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_views", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_candle_patterns", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_chip", lambda *_a, **_k: {"date": None, "rows": 0})
    monkeypatch.setattr(daily_pipeline, "warn_if_enriched_too_thin", lambda *_a, **_k: 0)
    monkeypatch.setattr(kline_sync, "sync_adj_factor", fake_sync)
    repo = KlineRepository(DataStore(tmp_path))
    capset = SimpleNamespace(has=lambda cap: cap == Cap.ADJ_FACTOR)
    return daily_pipeline.run_now(repo, capset)


def test_adj_watermark_only_advances_on_full_success_and_skips_quiet_backtrack(
    monkeypatch, tmp_path,
):
    """P1 回归: 部分分块失败不推进水位; 成功后推进; 安静期不再回溯 80 天。"""
    _write_adj_store(tmp_path, [date(2026, 9, 30)])
    _write_watermark(tmp_path, date(2026, 9, 30))
    calls: list[dict] = []

    def fake_sync(
        symbols, repo, capset, start_time=None, end_time=None, on_chunk_done=None,
        failed_out=None, failed_chunks_out=None, errors_out=None,
    ):
        calls.append({"start": start_time, "end": end_time})
        if len(calls) == 1:
            # chunk 1 写入 12-18 事件 (本地 max 被拉高), chunk 2 在 11-25 遇 503 失败。
            _append_adj_store(tmp_path, [date(2026, 12, 18)])
            failed_out.extend([symbols[-1]])
            failed_chunks_out.append(2)
            errors_out.append("chunk 2/2: HTTP 503 Service Unavailable (trade_date 2026-11-25)")
            return 1, [symbols[0]]
        if len(calls) == 2:
            _append_adj_store(tmp_path, [date(2026, 11, 25), date(2026, 12, 18)])
            return 2, [symbols[-1]]
        return 0, []

    round1 = datetime(2026, 12, 18, 15, 35, tzinfo=CN_TZ)
    with pytest.raises(daily_pipeline.PipelineStageError) as exc_info:
        _run_adj_pipeline(monkeypatch, tmp_path, fake_sync, now=round1)
    assert "503" in "; ".join(exc_info.value.errors)
    # 第 1 轮从旧水位 09-30 + 1 天 = 10-01 起点 (约 80 天前); 失败后水位绝不推进。
    assert calls[0]["start"] == datetime(2026, 10, 1, 0, 0)
    assert _read_watermark_day(tmp_path) == date(2026, 9, 30)
    # 本地 max 已被 chunk 1 拉到 12-18, 但水位优先 → 第 2 轮仍从 10-01 追补 11-25 事件。
    assert pl.read_parquet(tmp_path / "adj_factor" / "all.parquet")["trade_date"].max() == date(2026, 12, 18)

    _run_adj_pipeline(monkeypatch, tmp_path, fake_sync, now=round1)
    assert calls[1]["start"] == datetime(2026, 10, 1, 0, 0)
    assert _read_watermark_day(tmp_path) == date(2026, 12, 18)
    stored_days = pl.read_parquet(tmp_path / "adj_factor" / "all.parquet")["trade_date"].to_list()
    assert date(2026, 11, 25) in stored_days

    # 第 3 轮安静期: 水位=12-18 → 起点回到 15 天兜底窗口 (12-04), 不再回溯 80 天到 10-01。
    round3 = datetime(2026, 12, 19, 15, 35, tzinfo=CN_TZ)
    _run_adj_pipeline(monkeypatch, tmp_path, fake_sync, now=round3)
    assert calls[2]["start"] == round3.replace(tzinfo=None) - timedelta(days=15)
    assert (round3.date() - calls[2]["start"].date()).days == 15


def test_resolve_adj_sync_start_prefers_watermark_over_local_max(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    adj_end = datetime(2026, 12, 19, 15, 35)
    _write_adj_store(tmp_path, [date(2026, 12, 18)])  # 本地 max 已被部分写入拉高
    _write_watermark(tmp_path, date(2026, 11, 24))
    assert daily_pipeline._resolve_adj_sync_start(
        repo, daily_range_start=None, adj_end=adj_end,
    ) == datetime(2026, 11, 25, 0, 0)
    assert daily_pipeline._resolve_adj_sync_start(
        repo, daily_range_start=date(2026, 12, 18), adj_end=adj_end,
    ) == datetime(2026, 11, 25, 0, 0)

    # 安静期: 本地 events 仍停在 09-30, 但成功水位=12-18 → 不反复回溯 80 天。
    _write_adj_store(tmp_path, [date(2026, 9, 30)])
    _write_watermark(tmp_path, date(2026, 12, 18))
    assert daily_pipeline._resolve_adj_sync_start(
        repo, daily_range_start=None, adj_end=adj_end,
    ) == adj_end - timedelta(days=15)
    assert daily_pipeline._resolve_adj_sync_start(
        repo, daily_range_start=date(2026, 10, 1), adj_end=adj_end,
    ) == datetime(2026, 10, 1, 0, 0)

    # 损坏水位 → 无有效水位且本地非空 → 固定 365 天安全回溯 (不回退本地 max+1)。
    _write_adj_store(tmp_path, [date(2026, 11, 23)])
    _watermark_file(tmp_path).write_text("{not-json", encoding="utf-8")
    assert daily_pipeline._resolve_adj_sync_start(
        repo, daily_range_start=None, adj_end=adj_end,
    ) == adj_end - timedelta(days=365)


def test_standalone_adj_sync_failure_explicit_and_success_advances_watermark(
    monkeypatch, tmp_path,
):
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        earliest_daily_date=lambda: None,
    )
    refreshed: list[str] = []
    monkeypatch.setattr(daily_pipeline, "_prefs", SimpleNamespace(
        get_adj_factor_provider=lambda: "tickflow",
    ))
    monkeypatch.setattr(daily_pipeline, "invalidate_data_cache", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_single_view", lambda _repo, name: refreshed.append(name))
    monkeypatch.setattr(daily_pipeline, "_refresh_candle_patterns", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_pipeline, "run_pipeline", lambda **_k: 0)
    monkeypatch.setattr(daily_pipeline, "_resolve_universe", lambda *_a, **_k: ["600519.SH", "000001.SZ"])
    capset = SimpleNamespace(has=lambda _cap: True)

    def failing_sync(
        symbols, repo_, capset_, start_time=None, end_time=None, on_chunk_done=None,
        failed_out=None, failed_chunks_out=None, errors_out=None,
    ):
        failed_out.append("000001.SZ")
        failed_chunks_out.append(2)
        errors_out.append("chunk 2/2: HTTP 503 Service Unavailable")
        return 1, ["600519.SH"]

    monkeypatch.setattr(kline_sync, "sync_adj_factor", failing_sync)
    with pytest.raises(daily_pipeline.PipelineStageError) as exc_info:
        daily_pipeline.run_adj_factor_sync(repo, capset)
    joined = "; ".join(exc_info.value.errors)
    assert "除权因子同步不完整" in joined and "503" in joined and "分块" in joined
    assert "adj_factor" in refreshed  # 部分成功仍刷新视图
    assert not _watermark_file(tmp_path).exists()

    now = datetime(2026, 12, 18, 16, 0, tzinfo=CN_TZ)
    monkeypatch.setattr(daily_pipeline, "cn_now", lambda: now)

    def ok_sync(
        symbols, repo_, capset_, start_time=None, end_time=None, on_chunk_done=None,
        failed_out=None, failed_chunks_out=None, errors_out=None,
    ):
        return 0, []

    monkeypatch.setattr(kline_sync, "sync_adj_factor", ok_sync)
    result = daily_pipeline.run_adj_factor_sync(repo, capset)
    assert result["adj_factor_symbols"] == 0
    assert _read_watermark_day(tmp_path) == date(2026, 12, 18)


def test_standalone_adj_sync_empty_universe_is_explicit_error(monkeypatch, tmp_path):
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        earliest_daily_date=lambda: None,
    )
    monkeypatch.setattr(daily_pipeline, "_prefs", SimpleNamespace(
        get_adj_factor_provider=lambda: "tickflow",
    ))
    monkeypatch.setattr(daily_pipeline, "_resolve_universe", lambda *_a, **_k: [])
    called: list = []
    monkeypatch.setattr(kline_sync, "sync_adj_factor", lambda *a, **k: called.append(1))

    with pytest.raises(daily_pipeline.PipelineStageError) as exc_info:
        daily_pipeline.run_adj_factor_sync(repo, SimpleNamespace(has=lambda _cap: True))

    assert any("标的池为空" in e for e in exc_info.value.errors)
    assert called == []


# ── P2-2: st_history 增量窗口自适应水位 ────────────────────────────────────


def _write_st_instruments(data_dir: Path, symbols: list[str]) -> None:
    path = data_dir / "instruments" / "instruments.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": symbols,
        "name": ["示例"] * len(symbols),
        "listing_date": ["2020-01-02"] * len(symbols),
    }).write_parquet(path)


def _st_watermark_file(data_dir: Path) -> Path:
    return data_dir / "st_history" / ".incremental_watermark.json"


def _write_st_watermark(data_dir: Path, day: date) -> None:
    path = _st_watermark_file(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"last_success_end": day.isoformat()}), encoding="utf-8")


def _read_st_watermark_day(data_dir: Path) -> date | None:
    path = _st_watermark_file(data_dir)
    if not path.exists():
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    raw = payload.get("last_success_end")
    return date.fromisoformat(raw) if isinstance(raw, str) else None


def test_st_history_incremental_uses_watermark_after_long_downtime(tmp_path, monkeypatch):
    monkeypatch.setattr(st_history_sync, "_RETRY_BACKOFF_S", 0.0)
    _write_st_instruments(tmp_path, ["600002.SH"])
    _write_st_watermark(tmp_path, date(2026, 11, 1))
    seen: dict[str, date] = {}

    def fetch(code: str, start: date, end: date):
        seen["start"] = start
        seen["end"] = end
        return [(date(2026, 11, 2), True), (date(2026, 11, 3), False)]

    written = st_history_sync.sync_st_history_incremental(
        tmp_path, days=30, end=date(2026, 12, 20), fetch_flags=fetch,
    )

    assert seen == {"start": date(2026, 11, 1), "end": date(2026, 12, 20)}
    assert written == 1
    assert _read_st_watermark_day(tmp_path) == date(2026, 12, 20)


def test_st_history_incremental_caps_very_long_downtime_with_warning(
    tmp_path, monkeypatch, caplog,
):
    monkeypatch.setattr(st_history_sync, "_RETRY_BACKOFF_S", 0.0)
    _write_st_instruments(tmp_path, ["600002.SH"])
    _write_st_watermark(tmp_path, date(2025, 1, 1))
    seen: dict[str, date] = {}

    def fetch(code: str, start: date, end: date):
        seen["start"] = start
        return [(date(2026, 6, 24), False)]

    with caplog.at_level(logging.WARNING, logger=st_history_sync.logger.name):
        st_history_sync.sync_st_history_incremental(
            tmp_path, days=30, end=date(2026, 12, 20), fetch_flags=fetch,
        )

    assert seen["start"] == date(2026, 12, 20) - timedelta(days=180)
    assert any(
        "180" in record.getMessage() and "全量" in record.getMessage()
        for record in caplog.records
    )


def test_st_history_incremental_failure_does_not_advance_watermark(tmp_path, monkeypatch):
    monkeypatch.setattr(st_history_sync, "_RETRY_BACKOFF_S", 0.0)
    _write_st_instruments(tmp_path, ["600002.SH"])
    _write_st_watermark(tmp_path, date(2026, 11, 1))

    def fetch(code: str, start: date, end: date):
        raise ConnectionError("connection reset")

    failed: list[str] = []
    st_history_sync.sync_st_history_incremental(
        tmp_path, days=30, end=date(2026, 12, 20), fetch_flags=fetch, failed_out=failed,
    )

    assert failed == ["600002.SH"]
    assert _read_st_watermark_day(tmp_path) == date(2026, 11, 1)


def test_st_history_full_sync_updates_watermark_only_without_failures(tmp_path, monkeypatch):
    monkeypatch.setattr(st_history_sync, "_RETRY_BACKOFF_S", 0.0)
    _write_st_instruments(tmp_path, ["600002.SH"])
    st_history_sync.sync_st_history(
        tmp_path,
        end=date(2026, 12, 20),
        fresh=True,
        fetch_flags=lambda code, start, end: [(date(2026, 12, 1), False)],
    )
    assert _read_st_watermark_day(tmp_path) == date(2026, 12, 20)


# ── P2-3: pools 大写去重计数 + instruments 回退过滤 ──────────────────────


def _seed_pool_cache(tmp_path: Path, pool_id: str, symbols: list[str]) -> None:
    path = tmp_path / "pools" / f"{pool_id}.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": symbols,
        "as_of": [date(2026, 12, 18)] * len(symbols),
    }).write_parquet(path)


def test_pools_guard_counts_uppercase_dedup_and_rejects_duplicate_bypass(
    tmp_path, monkeypatch, caplog,
):
    monkeypatch.setattr(pools, "settings", SimpleNamespace(data_dir=tmp_path))
    # 999 只去重后 + 5 条小写重复 = 原始 1004, 但规范去重只有 999 (<1000 下限)。
    unique = _symbols(999)
    duplicated = unique + [s.lower() for s in unique[:5]]
    monkeypatch.setattr(pools, "_fetch_pool", lambda _pool_id: duplicated)

    with caplog.at_level(logging.WARNING, logger=pools.logger.name):
        got = pools.get_pool("CN_Equity_A", refresh=True)

    assert got == []
    assert not (tmp_path / "pools" / "CN_Equity_A.parquet").exists()
    assert any("CN_Equity_A" in record.getMessage() for record in caplog.records)

    # 相对 80% 护栏同样按规范化计数: 5000 → 4000 原始 (含重复) 但去重仅 3999 → 拒绝。
    old = _symbols(5000)
    _seed_pool_cache(tmp_path, "CN_Equity_A", old)
    fresh_unique = _symbols(3999, start=601000)
    fresh_with_dup = [*fresh_unique, "601000.SH"]
    monkeypatch.setattr(pools, "_fetch_pool", lambda _pool_id: fresh_with_dup)
    assert pools.get_pool("CN_Equity_A", refresh=True) == old


def test_pools_small_pool_corrupt_cache_keeps_legacy_exception_and_self_heals(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr(pools, "settings", SimpleNamespace(data_dir=tmp_path))
    cache = tmp_path / "pools" / "CSI300.parquet"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(b"PAR1truncated")

    # 小池现状契约: refresh=False 直接读坏缓存会抛错 (不悄无声息返回空列表)。
    with pytest.raises((pl.exceptions.PolarsError, OSError)):
        pools.get_pool("CSI300", refresh=False)

    monkeypatch.setattr(pools, "_fetch_pool", lambda _pool_id: ["600000.SH", "600001.SH"])
    assert pools.get_pool("CSI300", refresh=True) == ["600000.SH", "600001.SH"]
    assert pools.get_pool("CSI300", refresh=False) == ["600000.SH", "600001.SH"]


def _write_instruments(tmp_path: Path, rows: list[tuple[str, str | None, str | None]]) -> None:
    path = tmp_path / "instruments" / "instruments.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": [row[0] for row in rows],
        "type": [row[1] for row in rows],
        "list_status": [row[2] for row in rows],
    }).write_parquet(path)


def test_resolve_universe_fallback_filters_non_stock_delisted_and_index_without_repo(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr(daily_pipeline, "settings", SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(daily_pipeline, "get_pool", lambda *_a, **_k: _symbols(5))
    valid = _symbols(1000)
    rows: list[tuple[str, str | None, str | None]] = [
        (symbol, "stock", None) for symbol in valid
    ]
    rows.extend([
        ("510300.SH", "etf", None),
        ("159915.SZ", "etf", None),
        ("110053.SH", "bond", None),
        ("601999.SH", "stock", "D"),
        ("602000.SH", "stock", "退市"),
        ("000300.SH", "index", None),
        ("000001.SH", "stock", None),   # 指数代码即使 type 误标 stock 也应剔除
        ("399001.SZ", "stock", None),
    ])
    _write_instruments(tmp_path, rows)

    universe = daily_pipeline._resolve_universe(_BatchCap(), None)

    assert universe == sorted(valid)
    for excluded in ("510300.SH", "159915.SZ", "110053.SH", "601999.SH",
                     "602000.SH", "000300.SH", "000001.SH", "399001.SZ"):
        assert excluded not in universe


def test_resolve_universe_fallback_rejects_case_duplicate_count_bypass(
    tmp_path, monkeypatch, caplog,
):
    monkeypatch.setattr(daily_pipeline, "settings", SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(daily_pipeline, "get_pool", lambda *_a, **_k: _symbols(5))
    unique = _symbols(999)
    rows = [(symbol, "stock", None) for symbol in unique]
    rows += [(symbol.lower(), "stock", None) for symbol in unique[:5]]
    _write_instruments(tmp_path, rows)

    with caplog.at_level(logging.WARNING, logger=daily_pipeline.logger.name):
        universe = daily_pipeline._resolve_universe(_BatchCap(), None)

    assert universe == []
    assert any(
        "塌缩" in record.getMessage() or "下限" in record.getMessage()
        for record in caplog.records
    )


# ── P2-4: 空标的池显式写 stage_errors 并中止全市场同步 ─────────────────────


def test_run_now_empty_universe_writes_stage_error_and_skips_market_sync(
    monkeypatch, tmp_path,
):
    now = datetime(2026, 12, 18, 15, 35, tzinfo=CN_TZ)
    monkeypatch.setattr(daily_pipeline, "cn_today", lambda: now.date())
    monkeypatch.setattr(daily_pipeline, "cn_now", lambda: now)
    monkeypatch.setattr(daily_pipeline, "settings", SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(
        preferences,
        "load",
        lambda: {
            "pipeline_pull_a_share": True,
            "pipeline_pull_index": False,
            "pipeline_pull_etf": False,
            "pipeline_regime_enabled": False,
            "minute_sync_enabled": False,
            "adj_factor_provider": "tickflow",
            "daily_data_provider": "tickflow",
        },
    )
    monkeypatch.setattr(daily_pipeline.instrument_sync, "sync_instruments", lambda *_a, **_k: 0)
    monkeypatch.setattr(daily_pipeline, "_resolve_universe", lambda *_a, **_k: [])
    monkeypatch.setattr(data_integrity, "scan_recent_integrity", lambda *_a, **_k: [])
    monkeypatch.setattr(daily_pipeline, "invalidate_data_cache", lambda *_a, **_k: None)
    monkeypatch.setattr(shares_backfill, "warn_lagging_listed_shares", lambda *_a, **_k: [])
    monkeypatch.setattr(daily_pipeline, "run_pipeline", lambda **_k: 0)
    monkeypatch.setattr(daily_pipeline, "_refresh_single_view", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_views", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_candle_patterns", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_chip", lambda *_a, **_k: {"date": None, "rows": 0})
    monkeypatch.setattr(daily_pipeline, "warn_if_enriched_too_thin", lambda *_a, **_k: 0)

    def boom(*_a, **_k):
        raise AssertionError("空标的池不得调用全市场同步")

    monkeypatch.setattr(kline_sync, "sync_adj_factor", boom)
    monkeypatch.setattr(kline_sync, "sync_and_persist_daily_batch", boom)
    monkeypatch.setattr(kline_sync, "sync_daily_by_quotes", boom)
    repo = KlineRepository(DataStore(tmp_path))
    capset = SimpleNamespace(has=lambda cap: cap in (Cap.KLINE_DAILY_BATCH, Cap.ADJ_FACTOR))

    with pytest.raises(daily_pipeline.PipelineStageError) as exc_info:
        daily_pipeline.run_now(repo, capset)

    joined = "; ".join(exc_info.value.errors)
    assert "标的池为空" in joined
    assert any("标的池为空" in error for error in exc_info.value.errors)


# ── P3-2: 重试过滤仅限 HTTP 429/5xx/408 与网络/IO/超时异常 ────────────────


@pytest.mark.parametrize(
    "exc",
    [
        ValueError("bad payload shape"),
        TypeError("unexpected None"),
        KeyError("close"),
        RuntimeError("plain internal bug"),
        kline_sync.SDKCallTimeoutError("hung"),
    ],
)
def test_is_retryable_daily_error_rejects_code_errors(exc) -> None:
    assert kline_sync._is_retryable_daily_error(exc) is False


@pytest.mark.parametrize(
    "exc",
    [
        ConnectionError("connection reset"),
        TimeoutError("read timed out"),
        OSError("network unreachable"),
        httpx.ConnectError("connect failed"),
        httpx.ReadTimeout("read timeout"),
        urllib.error.URLError("name resolution failed"),
    ],
)
def test_is_retryable_daily_error_accepts_network_io_errors(exc) -> None:
    assert kline_sync._is_retryable_daily_error(exc) is True


def test_sync_adj_factor_does_not_retry_code_error(monkeypatch, tmp_path):
    attempts: list[list[str]] = []

    class _Klines:
        def ex_factors(self, chunk, **kwargs):
            attempts.append(list(chunk))
            raise ValueError("malformed SDK payload")

    monkeypatch.setattr(kline_sync, "get_client", lambda: SimpleNamespace(klines=_Klines()))
    monkeypatch.setattr(kline_sync.preferences, "get_adj_factor_provider", lambda: "tickflow")
    monkeypatch.setattr(kline_sync, "sleep_between_batches", lambda *_a, **_k: None)
    monkeypatch.setattr(kline_sync, "_ADJ_CHUNK_RETRY_BACKOFF_S", 0.0)
    repo = KlineRepository(DataStore(tmp_path))
    failed_chunks: list[int] = []

    kline_sync.sync_adj_factor(
        ["600000.SH", "600001.SH"], repo,
        CapabilitySet({Cap.ADJ_FACTOR: CapabilityLimits(batch=2, rpm=600)}),
        failed_chunks_out=failed_chunks,
    )

    assert len(attempts) == 1  # ValueError 不得重试
    assert failed_chunks == [1]


def test_sync_daily_batch_does_not_retry_code_error(monkeypatch):
    attempts: list[list[str]] = []

    def fake_batch(symbols, **kwargs):
        attempts.append(list(symbols))
        raise KeyError("trade_date")

    monkeypatch.setattr(
        kline_sync, "get_client",
        lambda: SimpleNamespace(klines=SimpleNamespace(batch=fake_batch)),
    )
    monkeypatch.setattr(kline_sync, "_DAILY_CHUNK_RETRY_BACKOFF_S", 0.0)
    failed_chunks: list[int] = []

    frame = kline_sync.sync_daily_batch(
        ["600000.SH"], batch_size=1, rpm=0,
        start_time=datetime(2026, 12, 16), end_time=datetime(2026, 12, 17, 23, 59, 59),
        failed_chunks_out=failed_chunks,
    )

    assert frame.is_empty()
    assert len(attempts) == 1
    assert failed_chunks == [1]


# ── P3-3: extend_history adj 失败出参透传与显式失败 ────────────────────────


def test_extend_stock_adj_chunk_failure_is_explicit_and_keeps_watermark(
    monkeypatch, tmp_path,
):
    captured: dict = {}

    def fake_daily(universe, repo, capset, **kwargs):
        return 1

    def fake_adj(symbols, repo, capset, **kwargs):
        captured["adj"] = kwargs
        kwargs["failed_out"].extend(["600001.SH"])
        kwargs["failed_chunks_out"].append(2)
        kwargs["errors_out"].append("chunk 2/2: HTTP 503 Service Unavailable")
        return 0, []

    monkeypatch.setattr(extend_history, "cn_today", lambda: date(2026, 3, 10))
    monkeypatch.setattr(extend_history, "_resolve_universe", lambda *_a, **_k: ["600000.SH", "600001.SH"])
    monkeypatch.setattr(extend_history, "invalidate_data_cache", lambda *_a, **_k: None)
    monkeypatch.setattr(extend_history, "_refresh_single_view", lambda *_a, **_k: None)
    monkeypatch.setattr(kline_sync, "sync_and_persist_daily_batch", fake_daily)
    monkeypatch.setattr(kline_sync, "sync_adj_factor", fake_adj)
    monkeypatch.setattr("app.indicators.pipeline.run_pipeline", lambda *_a, **_k: 0)
    monkeypatch.setattr(preferences, "load", lambda: {"adj_factor_provider": "tickflow"})

    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        earliest_daily_date_for=lambda _asset_type: date(2026, 3, 2),
    )
    capset = SimpleNamespace(has=lambda _cap: True)

    with pytest.raises(RuntimeError) as exc_info:
        extend_history.run_extend_history(repo, capset, value=1, unit="month")

    joined = str(exc_info.value)
    assert "除权因子同步不完整" in joined and "503" in joined and "分块" in joined
    assert captured["adj"]["failed_chunks_out"] == [2]
    assert captured["adj"]["failed_out"] == ["600001.SH"]
    assert captured["adj"]["errors_out"] == ["chunk 2/2: HTTP 503 Service Unavailable"]
    assert not _watermark_file(tmp_path).exists()


# ── 二轮收口: 无水位冷启动 365 天固定回溯 ─────────────────────────────────


def test_adj_cold_start_without_watermark_uses_fixed_365d_lookback(
    monkeypatch, tmp_path,
):
    """P1 二轮: 无水位冷启动遇部分分块失败不得回退本地 max+1 造成跨轮漏补。

    首轮 chunk1 写 12-18、chunk2 在 11-25 遇 503 失败 (不写水位); 次轮仍无水位,
    起点仍走固定 365 天安全回溯 (而非本地 max=12-18 推回 12-03), 补回 11-25
    并全成功落盘水位 12-18; 第 3 轮有水位后回到 15 天兜底不再回溯 365 天。
    """
    # 空库 (无 adj_factor/all.parquet) 维持既有 base (15 天兜底) 逻辑。
    empty_repo = KlineRepository(DataStore(tmp_path / "empty"))
    adj_end = datetime(2026, 12, 18, 15, 35)
    assert daily_pipeline._resolve_adj_sync_start(
        empty_repo, daily_range_start=None, adj_end=adj_end,
    ) == adj_end - timedelta(days=15)

    _write_adj_store(tmp_path, [date(2026, 11, 23)])
    assert not _watermark_file(tmp_path).exists()
    calls: list[dict] = []

    def fake_sync(
        symbols, repo, capset, start_time=None, end_time=None, on_chunk_done=None,
        failed_out=None, failed_chunks_out=None, errors_out=None,
    ):
        calls.append({"start": start_time, "end": end_time})
        if len(calls) == 1:
            _append_adj_store(tmp_path, [date(2026, 12, 18)])
            failed_out.extend([symbols[-1]])
            failed_chunks_out.append(2)
            errors_out.append("chunk 2/2: HTTP 503 Service Unavailable (trade_date 2026-11-25)")
            return 1, [symbols[0]]
        if len(calls) == 2:
            _append_adj_store(tmp_path, [date(2026, 11, 25), date(2026, 12, 18)])
            return 2, [symbols[-1]]
        return 0, []

    round1 = datetime(2026, 12, 18, 15, 35, tzinfo=CN_TZ)
    cold_start = round1.replace(tzinfo=None) - timedelta(days=365)
    with pytest.raises(daily_pipeline.PipelineStageError) as exc_info:
        _run_adj_pipeline(monkeypatch, tmp_path, fake_sync, now=round1)
    assert "503" in "; ".join(exc_info.value.errors)
    assert calls[0]["start"] == cold_start
    # 失败不落盘水位; 本地 max 已被 chunk1 拉高到 12-18。
    assert not _watermark_file(tmp_path).exists()
    assert pl.read_parquet(tmp_path / "adj_factor" / "all.parquet")["trade_date"].max() == date(2026, 12, 18)

    # 第 2 轮: 仍无水位 → 仍按固定 365 天回溯 (不会从 12-03 起步漏掉 11-25)。
    _run_adj_pipeline(monkeypatch, tmp_path, fake_sync, now=round1)
    assert calls[1]["start"] == cold_start
    assert _read_watermark_day(tmp_path) == date(2026, 12, 18)
    stored_days = pl.read_parquet(tmp_path / "adj_factor" / "all.parquet")["trade_date"].to_list()
    assert date(2026, 11, 25) in stored_days

    # 第 3 轮: 已有水位 12-18 → 回到 15 天兜底, 不再回溯 365 天。
    round3 = datetime(2026, 12, 19, 15, 35, tzinfo=CN_TZ)
    _run_adj_pipeline(monkeypatch, tmp_path, fake_sync, now=round3)
    assert calls[2]["start"] == round3.replace(tzinfo=None) - timedelta(days=15)


# ── 二轮收口: extend_history 小池回退不推进全市场水位 ──────────────────────


def test_extend_history_demo_fallback_does_not_advance_full_market_watermark(
    monkeypatch, tmp_path,
):
    """P2 二轮: 上游池 5 只 + 无缓存无 instruments 回退 10 只 DEMO 同步,
    绝不推进全市场 .sync_watermark.json; 达到全市场下限才推进。"""
    from app.config import settings as app_settings

    monkeypatch.setattr(pools, "settings", SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(app_settings, "data_dir", tmp_path)
    monkeypatch.setattr(pools, "_fetch_pool", lambda _pool_id: _symbols(5))

    captured: dict = {}

    def fake_daily(universe, repo, capset, **kwargs):
        captured["universe"] = list(universe)
        return 1

    def fake_adj(symbols, repo, capset, **kwargs):
        return 0, []

    monkeypatch.setattr(extend_history, "cn_today", lambda: date(2026, 3, 10))
    monkeypatch.setattr(extend_history, "invalidate_data_cache", lambda *_a, **_k: None)
    monkeypatch.setattr(extend_history, "_refresh_single_view", lambda *_a, **_k: None)
    monkeypatch.setattr(kline_sync, "sync_and_persist_daily_batch", fake_daily)
    monkeypatch.setattr(kline_sync, "sync_adj_factor", fake_adj)
    monkeypatch.setattr("app.indicators.pipeline.run_pipeline", lambda *_a, **_k: 0)
    monkeypatch.setattr(preferences, "load", lambda: {"adj_factor_provider": "tickflow"})

    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        earliest_daily_date_for=lambda _asset_type: date(2026, 3, 2),
    )
    capset = SimpleNamespace(has=lambda _cap: True)

    result = extend_history.run_extend_history(repo, capset, value=1, unit="month")

    assert result["universe_size"] == len(pools.DEMO_SYMBOLS)
    assert sorted(captured["universe"]) == sorted(pools.DEMO_SYMBOLS)
    assert result["universe_size"] < pools.FULL_MARKET_POOL_MIN_SIZE
    assert not _watermark_file(tmp_path).exists()

    # 达到全市场下限的正常扩展仍需推进水位 (守卫不得一刀切)。
    monkeypatch.setattr(extend_history, "_resolve_universe", lambda *_a, **_k: _symbols(1000))
    result = extend_history.run_extend_history(repo, capset, value=1, unit="month")
    assert result["universe_size"] == 1000
    assert _read_watermark_day(tmp_path) == date(2026, 3, 10)


# ── 二轮收口: 坏水位非 UTF-8 字节优雅降级 ─────────────────────────────────


def test_watermark_readers_degrade_on_invalid_utf8_bytes(tmp_path, caplog):
    """P3 二轮: 水位文件含非法字节 (b'\\xff\\xfe\\x00') 返回 None 且不抛异常。"""
    adj_path = _watermark_file(tmp_path)
    adj_path.parent.mkdir(parents=True, exist_ok=True)
    adj_path.write_bytes(b"\xff\xfe\x00")
    st_path = _st_watermark_file(tmp_path)
    st_path.parent.mkdir(parents=True, exist_ok=True)
    st_path.write_bytes(b"\xff\xfe\x00")

    with caplog.at_level(logging.WARNING):
        assert kline_sync.read_adj_sync_watermark(tmp_path) is None
        assert st_history_sync.read_incremental_watermark(tmp_path) is None

    assert any("adj_factor" in r.getMessage() for r in caplog.records)
    assert any("ST 增量水位" in r.getMessage() for r in caplog.records)

    # 坏水位等价于无水位: 本地非空 → 固定 365 天回溯, 不崩。
    _write_adj_store(tmp_path, [date(2026, 11, 23)])
    repo = KlineRepository(DataStore(tmp_path))
    adj_end = datetime(2026, 12, 19, 15, 35)
    assert daily_pipeline._resolve_adj_sync_start(
        repo, daily_range_start=None, adj_end=adj_end,
    ) == adj_end - timedelta(days=365)


# ── 二轮收口: ST 增量传 symbols 子集不推进全局水位 ─────────────────────────


def test_st_history_incremental_symbol_subset_does_not_advance_watermark(tmp_path):
    """P3 二轮: 显式 symbols 子集同步成功不得推进全局增量水位。"""
    _write_st_instruments(tmp_path, ["600000.SH", "600001.SH"])
    seen: list[str] = []

    def fetch(code, start, end):
        seen.append(code)
        return [(date(2026, 12, 1), True), (date(2026, 12, 2), False)]

    written = st_history_sync.sync_st_history_incremental(
        tmp_path, days=30, end=date(2026, 12, 20),
        symbols=["600000.SH"], fetch_flags=fetch,
    )

    assert len(seen) == 1
    assert written == 1
    assert not _st_watermark_file(tmp_path).exists()
