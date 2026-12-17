"""盘中量比 (vol_ratio_5d) 的 U 型日内量能校准与开盘保护 (Phase 0 PR A Bug 3)。

旧实现 `time_factor = 240 / elapsed_minutes`:
  - elapsed=0 (09:30:00) 不折算 → 量比≈0, 09:31 突增 240 倍断崖;
  - 线性外推高估早盘: 09:35 约 3.3 倍、09:45 约 2.3 倍、10:00 约 1.9 倍、10:30 约 1.4 倍。

校准来源 (生产 data/kline_minute 实测, 2026-12-04 + 2026-12-08 两天全市场):
  5578/5579 只, 11,157 个 symbol-day; 分钟 bar 结束标注 (09:30 竞价 bar 后
  09:31..15:00), elapsed=e 时已完成 bar 行号=e+1; 取各 symbol-day 累计成交量
  占全天比例的中位数为锚点。elapsed>=240 时因子严格 1.0 (折算后的 vol_ratio 与
  盘后日线回测一致到约 1e-12 相对误差: rolling_mean 与 sum/5 浮点累加顺序差异,
  非逐位相等);
  elapsed<5 (含 0) 置空 vol_ratio_5d 且不触发 signal_volume_surge, 避免开盘
  单笔撮合/集合竞价噪音造成断崖与假放量告警。
"""
from __future__ import annotations

from datetime import date, timedelta

import polars as pl
import pytest

from app.indicators import pipeline as pipeline_mod
from app.indicators.pipeline import compute_enriched_today, compute_indicators
from app.tickflow.repository import DataStore, KlineRepository

SYMBOL = "600001.SH"
TODAY = date(2026, 12, 10)  # 周四


def _trading_days_before(end: date, n: int = 80) -> list[date]:
    days: list[date] = []
    d = end - timedelta(days=1)
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    return sorted(days)


def _history_bars(volume: float = 1000.0) -> pl.DataFrame:
    rows = [
        (SYMBOL, day, 10.0, 10.1, 9.9, 10.0, volume, volume * 10.0)
        for day in _trading_days_before(TODAY)
    ]
    return pl.DataFrame(
        rows,
        schema=["symbol", "date", "open", "high", "low", "close", "volume", "amount"],
        orient="row",
    ).with_columns(
        pl.col("close").alias("raw_close"),
        pl.col("high").alias("raw_high"),
        pl.col("low").alias("raw_low"),
    ).sort(["symbol", "date"])


def _today_ohlcv(volume: float) -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": [SYMBOL],
        "date": [TODAY],
        "open": [10.0],
        "high": [10.2],
        "low": [9.9],
        "close": [10.1],
        "volume": [volume],
        "amount": [volume * 10.1],
        "prev_close": [10.0],
    })


def _incremental(tmp_path, *, elapsed, volume: float) -> dict:
    history = _history_bars()
    hist_ind = compute_indicators(history)
    prev_day = history["date"].max()
    repo = KlineRepository(DataStore(tmp_path))
    repo._enriched_history_cache = hist_ind
    repo._build_live_agg(prev_day)
    out = compute_enriched_today(
        repo.get_live_agg(),
        hist_ind.filter(pl.col("date") == prev_day),
        _today_ohlcv(volume),
        None,
        elapsed,
    )
    return out.filter(pl.col("symbol") == SYMBOL).row(0, named=True)


# ── 纯函数: 锚点/端点/插值/保护阈值 ────────────────────────────────────────


def test_expected_cum_vol_fraction_anchors_and_endpoints():
    assert pipeline_mod.expected_cum_vol_fraction(240.0) == 1.0
    assert pipeline_mod.expected_cum_vol_fraction(300.0) == 1.0
    assert pipeline_mod.expected_cum_vol_fraction(5.0) == pytest.approx(0.067946)
    assert pipeline_mod.expected_cum_vol_fraction(10.0) == pytest.approx(0.108709)
    assert pipeline_mod.expected_cum_vol_fraction(15.0) == pytest.approx(0.143552)
    assert pipeline_mod.expected_cum_vol_fraction(30.0) == pytest.approx(0.232223)
    assert pipeline_mod.expected_cum_vol_fraction(60.0) == pytest.approx(0.359844)
    assert pipeline_mod.expected_cum_vol_fraction(120.0) == pytest.approx(0.607829)
    assert pipeline_mod.expected_cum_vol_fraction(180.0) == pytest.approx(0.806853)
    assert pipeline_mod.expected_cum_vol_fraction(210.0) == pytest.approx(0.882522)
    # 分段线性插值: 5~10 中点
    assert pipeline_mod.expected_cum_vol_fraction(7.5) == pytest.approx((0.067946 + 0.108709) / 2)


@pytest.mark.parametrize(
    ("elapsed", "expected"),
    [
        (None, 1.0),
        (240.0, 1.0),
        (300.0, 1.0),
        (0.0, None),
        (0.5, None),
        (4.9, None),
        (float("nan"), None),
        (float("inf"), None),
        (float("-inf"), None),
        (5.0, 1.0 / 0.067946),
        (30.0, 1.0 / 0.232223),
        (120.0, 1.0 / 0.607829),
    ],
)
def test_vol_ratio_time_factor_semantics(elapsed, expected):
    got = pipeline_mod.vol_ratio_time_factor(elapsed)
    if expected is None:
        assert got is None
    else:
        assert got == pytest.approx(expected)


# ── compute_enriched_today 数值: 无断崖、不再高估、收盘与日线一致 ───────────


@pytest.mark.parametrize("elapsed", [5.0, 15.0, 30.0, 60.0, 120.0])
def test_intraday_vol_ratio_uses_real_curve_not_linear(tmp_path, elapsed):
    curve = pipeline_mod.expected_cum_vol_fraction(elapsed)
    volume = 1000.0 * curve  # 平均量能的股票在 elapsed 时刻应有的累计成交量
    row = _incremental(tmp_path, elapsed=elapsed, volume=volume)
    assert row["vol_ratio_5d"] == pytest.approx(1.0, rel=1e-9)
    assert row["signal_volume_surge"] is False


@pytest.mark.parametrize("elapsed", [0.0, 1.0, 4.0, 4.9])
def test_early_open_vol_ratio_is_null_and_never_triggers_surge(tmp_path, elapsed):
    row = _incremental(tmp_path, elapsed=elapsed, volume=500.0)
    assert row["vol_ratio_5d"] is None
    # 信号列沿用既有 null 语义: 下游 truth/条件均按 fill_null(False) 处理, 不触发放量
    assert row["signal_volume_surge"] is not True


def test_non_finite_elapsed_yields_null_vol_ratio_not_silent_1x(tmp_path):
    """NaN/±inf 时间输入不得静默按 1.0 倍率处理, 量比应为 null。"""
    for elapsed in (float("nan"), float("inf"), float("-inf")):
        row = _incremental(tmp_path, elapsed=elapsed, volume=500.0)
        assert row["vol_ratio_5d"] is None
        assert row["signal_volume_surge"] is not True


def test_vol_ratio_at_240_and_post_close_matches_full_day(tmp_path):
    history = _history_bars()
    hist_ind = compute_indicators(history)
    prev_day = history["date"].max()
    repo = KlineRepository(DataStore(tmp_path))
    repo._enriched_history_cache = hist_ind
    repo._build_live_agg(prev_day)
    live_agg = repo.get_live_agg()
    prev = hist_ind.filter(pl.col("date") == prev_day)

    full = compute_indicators(
        pl.concat([history, _today_ohlcv(2000.0).with_columns(
            pl.col("close").alias("raw_close"),
            pl.col("high").alias("raw_high"),
            pl.col("low").alias("raw_low"),
        ).select(history.columns)], how="diagonal_relaxed").sort(["symbol", "date"])
    ).filter(pl.col("date") == TODAY).row(0, named=True)

    at_240 = compute_enriched_today(live_agg, prev, _today_ohlcv(2000.0), None, 240.0)
    at_240_row = at_240.row(0, named=True)
    post_close = compute_enriched_today(live_agg, prev, _today_ohlcv(2000.0), None, None)
    post_close_row = post_close.row(0, named=True)

    assert at_240_row["vol_ratio_5d"] == pytest.approx(2.0, rel=1e-12)
    assert post_close_row["vol_ratio_5d"] == pytest.approx(2.0, rel=1e-12)
    assert full["vol_ratio_5d"] == pytest.approx(2.0, rel=1e-12)
    assert at_240_row["vol_ratio_5d"] == pytest.approx(full["vol_ratio_5d"], rel=1e-12)
