"""闸 2：真实双 regime 报表（外部日线指数摆动标签映射）。

**仅供研究，不构成投资建议；执行须人工确认。**
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import polars as pl
import pytest

from app.t_rounds.offline import build_regime_report, run_mode_a_backtest
from app.t_rounds.offline.regime import (
    INDEX_REGIME_RULE,
    INDEX_REGIME_SWING_THRESHOLD_PCT,
    classify_index_regime,
)

SYMBOL = "600000.SH"
D1 = date(2026, 1, 5)
D2 = date(2026, 1, 6)


def _day(prices: list[float], *, up_band: list[bool], trade_date: date) -> pl.DataFrame:
    n = len(prices)
    times = [datetime(2026, 1, trade_date.day, 9, 30) + timedelta(minutes=i) for i in range(n)]
    times.append(datetime(2026, 1, trade_date.day, 15, 0))
    values = [*list(prices), prices[-1]]
    ub = [*list(up_band), False]
    return pl.DataFrame(
        {
            "symbol": [SYMBOL] * len(times),
            "date": [trade_date] * len(times),
            "datetime": times,
            "price": values,
            "vwap": [10.0] * len(times),
            "gate_enter_band_up": pl.Series(ub, dtype=pl.Boolean),
            "gate_enter_band_down": pl.Series([False] * len(times), dtype=pl.Boolean),
            "signal_intraday_avg_cross_up": pl.Series([False] * len(times), dtype=pl.Boolean),
            "signal_intraday_avg_cross_down": pl.Series([False] * len(times), dtype=pl.Boolean),
        }
    ).with_columns(pl.lit(trade_date).cast(pl.Date).alias("date"))


def test_pinned_swing_rule_constant() -> None:
    assert INDEX_REGIME_SWING_THRESHOLD_PCT == 10.0
    assert "10%" in INDEX_REGIME_RULE
    assert "up" in INDEX_REGIME_RULE and "down" in INDEX_REGIME_RULE and "neutral" in INDEX_REGIME_RULE


def test_classify_index_regime_swing_switch() -> None:
    """10% 摆动规则：100→105 neutral→111 up→118 up→100 down→95 down→110 up。"""
    days = [date(2026, 1, 1) + timedelta(days=i) for i in range(8)]
    closes = [100.0, 105.0, 111.0, 118.0, 100.0, 95.0, 110.0, 109.0]
    labels = classify_index_regime(dict(zip(days, closes, strict=True)))
    assert labels[days[0]] == "neutral"
    assert labels[days[1]] == "neutral"
    assert labels[days[2]] == "up"
    assert labels[days[3]] == "up"
    assert labels[days[4]] == "down"  # 118→100 = -15.25%
    assert labels[days[5]] == "down"
    assert labels[days[6]] == "up"  # 95→110 = +15.79% 反转
    assert labels[days[7]] == "up"
    assert set(labels.values()) <= {"up", "down", "neutral"}


def test_classify_index_regime_accepts_dataframe_and_empty() -> None:
    df = pl.DataFrame(
        {
            "date": [date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 3)],
            "close": [100.0, 111.0, 112.0],
        }
    )
    labels = classify_index_regime(df)
    assert labels[date(2026, 1, 1)] == "neutral"
    assert labels[date(2026, 1, 2)] == "up"
    assert classify_index_regime({}) == {}
    # 默认仍为旧 pending 行为
    assert build_regime_report().as_dict()["regime_day"]["regime_source"] == "data_pending"


def _summary_two_days():
    done = _day([10.00, 10.02, 10.06, 10.05, 9.98, 9.98], up_band=[False, False, True, False, False, False], trade_date=D1)
    stuck = _day([10.00, 10.02, 10.06, 10.05, 10.08, 10.12, 10.20], up_band=[False, False, True, False, False, False, False], trade_date=D2)
    return run_mode_a_backtest(pl.concat([done, stuck]))


def test_build_regime_report_with_external_labels_fills_cells() -> None:
    summary = _summary_two_days()
    report = build_regime_report(
        summary, regime_labels={D1: "up", D2: "down"}
    )
    payload = report.as_dict()
    day = payload["regime_day"]
    assert day["regime_source"] != "data_pending"
    assert "external" in day["regime_source"] or "index" in day["regime_source"]
    assert day["buckets"] == ["up", "flat", "down"]
    cells = day["cells"]
    # 每档五档仍在
    up_cells = {c["cost_bp_tier"]: c for c in cells if c["bucket"] == "up"}
    down_cells = {c["cost_bp_tier"]: c for c in cells if c["bucket"] == "down"}
    flat_cells = {c["cost_bp_tier"]: c for c in cells if c["bucket"] == "flat"}
    assert set(up_cells) == {"0bp", "5bp", "10bp", "15bp", "20bp"}
    assert up_cells["10bp"]["n_rounds"] == 1
    assert down_cells["10bp"]["n_rounds"] == 1
    assert flat_cells["10bp"]["n_rounds"] == 0
    assert flat_cells["10bp"]["expectancy_net"] is None
    assert up_cells["0bp"]["expectancy_net"] is not None and up_cells["0bp"]["expectancy_net"] > 0
    assert down_cells["0bp"]["expectancy_net"] is not None and down_cells["0bp"]["expectancy_net"] < 0
    # 档位升高 net 下降
    assert up_cells["0bp"]["expectancy_net"] > up_cells["20bp"]["expectancy_net"]
    # 对照主表：up 桶 0bp 应等于该轮主口径 expectancy（completed 7.00 / 1）
    assert up_cells["0bp"]["expectancy_net"] == pytest.approx(7.0)


def test_neutral_label_maps_to_flat_bucket() -> None:
    summary = _summary_two_days()
    payload = build_regime_report(
        summary, regime_labels={D1: "neutral", D2: "down"}
    ).as_dict()
    day = payload["regime_day"]
    flat = next(c for c in day["cells"] if c["bucket"] == "flat" and c["cost_bp_tier"] == "10bp")
    assert flat["n_rounds"] == 1
    flat_0 = next(c for c in day["cells"] if c["bucket"] == "flat" and c["cost_bp_tier"] == "0bp")
    assert flat_0["expectancy_net"] == pytest.approx(7.0)
    # 每档全部分桶的轮次之和等于总轮次，neutral 轮次完整落入 flat 桶不丢失
    total_rounds = sum(g.counts.rounds for g in summary.groups)
    for tier in ("0bp", "5bp", "10bp", "15bp", "20bp"):
        tier_sum = sum(c["n_rounds"] for c in day["cells"] if c["cost_bp_tier"] == tier)
        assert tier_sum == total_rounds

    # 端到端核实 classify_index_regime 产出的 neutral 标签直接传入 build_regime_report 不丢轮次
    index_labels = classify_index_regime({D1: 100.0, D2: 103.0})
    assert index_labels == {D1: "neutral", D2: "neutral"}
    e2e_day = build_regime_report(summary, regime_labels=index_labels).as_dict()["regime_day"]
    e2e_flat = next(
        c for c in e2e_day["cells"] if c["bucket"] == "flat" and c["cost_bp_tier"] == "0bp"
    )
    assert e2e_flat["n_rounds"] == total_rounds
    assert e2e_flat["expectancy_net"] is not None

    # 未知标签 fail-closed
    with pytest.raises(ValueError):
        build_regime_report(summary, regime_labels={D1: "sideways", D2: "down"})
    # 缺日期标签 fail-closed
    with pytest.raises(ValueError):
        build_regime_report(summary, regime_labels={D1: "up"})


def test_near_limit_external_labels_optional() -> None:
    summary = _summary_two_days()
    report = build_regime_report(
        summary,
        regime_labels={D1: "up", D2: "down"},
        near_limit_labels={D1: "near", D2: "normal"},
    )
    near = report.as_dict()["near_limit"]
    assert near["regime_source"] != "data_pending"
    near_cells = {c["bucket"]: c for c in near["cells"] if c["cost_bp_tier"] == "10bp"}
    assert near_cells["near"]["n_rounds"] == 1
    assert near_cells["normal"]["n_rounds"] == 1
