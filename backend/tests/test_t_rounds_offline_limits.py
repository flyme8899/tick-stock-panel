"""闸 6（P1）：接入 `app.price_limits` 精确涨跌停 + `mtm_unattainable` 回归。

**仅供研究，不构成投资建议；执行须人工确认。**

未传 `prev_close_map` 时保持旧行为不炸既有单测；传了即严格生效：
- 第一腿（开仓）遇对应方向涨跌停 → `no_fill_limit`，不建记录、不进分母；
- 第二腿（平仓）被涨跌停锁死直至 14:57 → `limit_locked` 桶（**留在分母**）；
- 未回摆轮 14:57 盯市价等于不可成交方向涨跌停 → `mtm_unattainable=True` 并单列占比。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import numpy as np
import polars as pl
import pytest

from app import price_limits
from app.t_rounds.offline import run_mode_a_backtest
from app.t_rounds.offline.backtest import resolve_price_limits

SYMBOL = "600000.SH"
D1 = date(2026, 1, 5)
D2 = date(2026, 1, 6)


def _frame(
    prices: list[float],
    vwap: float | list[float],
    *,
    up_band: list[bool] | None = None,
    down_band: list[bool] | None = None,
    up_cross: list[bool] | None = None,
    down_cross: list[bool] | None = None,
    trade_date: date = D1,
    tail_1500: bool = True,
) -> pl.DataFrame:
    times = [datetime(2026, 1, trade_date.day, 9, 30) + timedelta(minutes=i) for i in range(len(prices))]
    values = [float(p) for p in prices]
    if tail_1500:
        times.append(datetime(2026, 1, trade_date.day, 15, 0))
        values.append(values[-1])
    n = len(times)
    if isinstance(vwap, list):
        vwap_seq = [float(v) for v in vwap]
        if tail_1500:
            vwap_seq.append(vwap_seq[-1])
    else:
        vwap_seq = [float(vwap)] * n
    assert len(vwap_seq) == n, f"vwap 长度 {len(vwap_seq)} != bar 数 {n}"
    pad = n - len(prices)
    ub = (up_band or [False] * len(prices)) + [False] * pad
    db = (down_band or [False] * len(prices)) + [False] * pad
    uc = (up_cross or [False] * len(prices)) + [False] * pad
    dc = (down_cross or [False] * len(prices)) + [False] * pad
    return pl.DataFrame(
        {
            "symbol": [SYMBOL] * n,
            "date": [trade_date] * n,
            "datetime": times,
            "price": values,
            "vwap": vwap_seq,
            "gate_enter_band_up": pl.Series(ub, dtype=pl.Boolean),
            "gate_enter_band_down": pl.Series(db, dtype=pl.Boolean),
            "signal_intraday_avg_cross_up": pl.Series(uc, dtype=pl.Boolean),
            "signal_intraday_avg_cross_down": pl.Series(dc, dtype=pl.Boolean),
        }
    ).with_columns(pl.lit(trade_date).cast(pl.Date).alias("date"))


def _group(summary, mode: str, path: str):
    return next(g for g in summary.groups if g.mode == mode and g.path == path)


def test_buyback_at_limit_up_lands_in_limit_locked_and_stays_in_denominator() -> None:
    """先卖后买：买回时价格封在涨停价 → `limit_locked`，留在分母，mtm_unattainable=True。"""
    # prev_close=10.0 → 主板 limit_up=11.00, limit_down=9.00
    frame = _frame(
        [9.50, 9.60, 11.00, 11.00],
        [9.00, 9.00, 11.00, 11.00],  # 后段 vwap 抬到 11.0 让 11.0 满足 offset<=0
        up_band=[True, False, False, False],
    )
    summary = run_mode_a_backtest(
        frame,
        prev_close_map={(SYMBOL, D1): 10.0},
        notional_cny=1000.0,
    )
    g = _group(summary, "sell_first", "B")
    assert g.counts.limit_locked == 1
    assert g.counts.rounds == 1, "limit_locked 必须留在分母"
    assert g.counts.data_problem == 0, "涨跌停是流动性不是数据问题"
    rec = next(r for r in summary.records if r.trigger_layer_ref.endswith("B"))
    assert rec.round_status == "limit_locked"
    assert rec.mtm_unattainable is True
    assert rec.limit_locked_reason
    assert g.mtm_unattainable_rounds == 1
    assert g.mtm_unattainable_ratio == pytest.approx(1.0)
    payload = summary.as_dict()
    row = next(r for r in payload["groups"] if r["mode"] == "sell_first" and r["path"] == "B")
    assert row["mtm_unattainable_rounds"] == 1
    assert row["mtm_unattainable_ratio"] == pytest.approx(1.0)


def test_sell_at_limit_down_lands_in_limit_locked() -> None:
    """先买后卖：卖出腿遇跌停价 → `limit_locked`，mtm_unattainable=True。"""
    frame = _frame(
        [9.95, 9.94, 9.00, 9.00],
        [10.00, 10.00, 9.00, 9.00],  # 后段 vwap=9.0 让 9.0 满足 offset>=0
        down_band=[True, False, False, False],
    )
    summary = run_mode_a_backtest(
        frame,
        prev_close_map={(SYMBOL, D1): 10.0},
        notional_cny=1000.0,
    )
    g = _group(summary, "buy_first", "B")
    assert g.counts.limit_locked == 1
    assert g.counts.rounds == 1
    rec = next(r for r in summary.records if r.trigger_layer_ref.endswith("B"))
    assert rec.round_status == "limit_locked"
    assert rec.mtm_unattainable is True
    assert "limit_down" in (rec.limit_locked_reason or "") or "跌停" in (rec.limit_locked_reason or "")


def test_unreverted_mtm_at_limit_up_is_marked_unattainable_and_ratio_reported() -> None:
    """未回摆轮 14:57 盯市价等于涨停（买不回）→ mtm_unattainable 单列计数与占比。

    构造两天：
      - D1 卖出后一路涨到涨停 11.00 未回摆 → mtm_unattainable=True
      - D2 卖出后停在 9.80（未触及 11.00）未回摆 → mtm_unattainable=False
    占比 = 1/2。
    """
    d1 = _frame(
        [9.50, 9.60, 9.80, 10.20, 11.00],
        vwap=9.0,
        up_band=[True, False, False, False, False],
        trade_date=D1,
    )
    d2 = _frame(
        [9.50, 9.60, 9.70, 9.80, 9.80],
        vwap=9.0,
        up_band=[True, False, False, False, False],
        trade_date=D2,
    )
    summary = run_mode_a_backtest(
        pl.concat([d1, d2]),
        prev_close_map={(SYMBOL, D1): 10.0, (SYMBOL, D2): 10.0},
        notional_cny=1000.0,
    )
    g = _group(summary, "sell_first", "B")
    assert g.counts.unreverted_at_cutoff == 2
    assert g.mtm_unattainable_rounds == 1
    assert g.mtm_unattainable_ratio == pytest.approx(0.5)
    flags = [r.mtm_unattainable for r in summary.records if r.round_status == "unreverted_at_cutoff"]
    assert sorted(flags) == [False, True]


def test_entry_buy_at_limit_up_is_no_fill_not_a_round() -> None:
    """第一腿买入遇涨停（买不到）→ no_fill_limit，不建记录、不进分母。"""
    frame = _frame(
        [11.00, 11.00],
        vwap=12.0,  # price <= vwap*(1-eps) 让下带成立，但 11.00 正是涨停价
        down_band=[True, False],
    )
    summary = run_mode_a_backtest(
        frame,
        prev_close_map={(SYMBOL, D1): 10.0},
        notional_cny=1000.0,
    )
    g = _group(summary, "buy_first", "B")
    assert g.counts.rounds == 0
    assert g.counts.no_fill_limit == 1
    assert g.counts.no_fill_bar == 0


@pytest.mark.parametrize(
    ("symbol", "is_st", "trade_date", "expected_pct"),
    [
        ("600000.SH", False, date(2026, 1, 5), 0.10),
        ("600000.SH", True, date(2026, 1, 5), 0.05),
        ("600000.SH", True, date(2026, 7, 6), 0.10),
        ("300001.SZ", False, date(2026, 1, 5), 0.20),
        ("688001.SH", False, date(2026, 1, 5), 0.20),
        ("920045.BJ", False, date(2026, 1, 5), 0.30),
    ],
)
def test_resolve_price_limits_matches_price_limits_module_rounding(
    symbol: str, is_st: bool, trade_date: date, expected_pct: float
) -> None:
    prev_close = 10.05
    up, down = resolve_price_limits(
        symbol,
        trade_date,
        prev_close_map={(symbol, trade_date): prev_close},
        st_lookup=lambda s, d: is_st,
    )
    pct = price_limits.price_limit_pct(symbol, trade_date, is_risk_warning=is_st)
    assert pct == pytest.approx(expected_pct)
    expected_up = float(
        price_limits.numpy_limit_price(
            np.array([prev_close]), np.array([pct]), up=True
        )[0]
    )
    expected_down = float(
        price_limits.numpy_limit_price(
            np.array([prev_close]), np.array([pct]), up=False
        )[0]
    )
    assert up == pytest.approx(expected_up)
    assert down == pytest.approx(expected_down)
    if symbol == "600000.SH" and not is_st and trade_date == date(2026, 1, 5):
        assert up == 11.06 and down == 9.05  # 10.05*1.1=11.055→11.06; *0.9=9.045→9.05


def test_resolve_price_limits_uses_name_map_and_no_limit_window() -> None:
    up, down = resolve_price_limits(
        "600000.SH",
        date(2026, 1, 5),
        prev_close_map={("600000.SH", date(2026, 1, 5)): 10.0},
        name_map={"600000.SH": "ST测试"},
    )
    assert (up, down) == (10.50, 9.50)  # 主板 ST 改革前 5%

    # 上市初期无涨跌幅窗口 → 不做涨跌停判定
    up2, down2 = resolve_price_limits(
        "600001.SH",
        date(2026, 1, 6),
        prev_close_map={("600001.SH", date(2026, 1, 6)): 10.0},
        listing_date_map={"600001.SH": date(2026, 1, 5)},
    )
    assert (up2, down2) == (None, None)


def test_prev_close_map_missing_key_fails_closed() -> None:
    frame = _frame([9.50, 9.60, 9.80], vwap=9.0, up_band=[True, False, False])
    with pytest.raises(KeyError, match="prev_close_map"):
        run_mode_a_backtest(
            frame,
            prev_close_map={(SYMBOL, date(2026, 1, 6)): 10.0},
            notional_cny=1000.0,
        )
