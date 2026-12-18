"""闸 1/3：真实 A 股成本模型（固定名义 + 最低 5 元佣金 + 未回摆扣成本）回归。

**仅供研究，不构成投资建议；执行须人工确认。**
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import polars as pl
import pytest

from app.t_rounds.offline import (
    build_cost_sensitivity,
    build_sensitivity_payload,
    run_mode_a_backtest,
)
from app.t_rounds.offline import costs as costs_mod
from app.t_rounds.offline.costs import (
    DEFAULT_COST_MODEL,
    DEFAULT_MIN_COMMISSION_CNY,
    DEFAULT_NOTIONAL_CNY,
    SPREAD_SCENARIO_HALF_SPREAD_BP,
    CostModel,
    break_even_half_spread_bp,
    cost_model_for_spread_scenario,
    qty_for_notional,
    real_cost_breakdown,
)

SYMBOL = "600000.SH"
D1 = date(2026, 1, 5)


def _day(prices: list[float], *, up_band: list[bool], trade_date: date = D1, tail: bool = True) -> pl.DataFrame:
    times = [datetime(2026, 1, trade_date.day, 9, 30) + timedelta(minutes=i) for i in range(len(prices))]
    values = list(prices)
    if tail:
        times.append(datetime(2026, 1, trade_date.day, 15, 0))
        values.append(values[-1])
    n = len(times)
    ub = up_band + [False] * (n - len(up_band))
    return pl.DataFrame(
        {
            "symbol": [SYMBOL] * n,
            "date": [trade_date] * n,
            "datetime": times,
            "price": values,
            "vwap": [10.0] * n,
            "gate_enter_band_up": pl.Series(ub, dtype=pl.Boolean),
            "gate_enter_band_down": pl.Series([False] * n, dtype=pl.Boolean),
            "signal_intraday_avg_cross_up": pl.Series([False] * n, dtype=pl.Boolean),
            "signal_intraday_avg_cross_down": pl.Series([False] * n, dtype=pl.Boolean),
        }
    ).with_columns(pl.lit(trade_date).cast(pl.Date).alias("date"))


def test_default_cost_model_constants() -> None:
    assert DEFAULT_NOTIONAL_CNY == 50_000.0
    assert DEFAULT_MIN_COMMISSION_CNY == 5.0
    assert DEFAULT_COST_MODEL.notional_cny == 50_000.0
    assert DEFAULT_COST_MODEL.commission_bp == 2.5
    assert DEFAULT_COST_MODEL.stamp_bp == 5.0
    assert DEFAULT_COST_MODEL.transfer_bp == 0.1
    assert DEFAULT_COST_MODEL.half_spread_bp == 0.0
    assert pytest.approx(
        {"p50": 2.21, "p75": 3.90, "p90": 7.36}
    ) == SPREAD_SCENARIO_HALF_SPREAD_BP


@pytest.mark.parametrize(
    ("price", "notional", "expected"),
    [
        (10.0, 50_000.0, 5000),
        (10.05, 50_000.0, 4900),
        (500.0, 50_000.0, 100),
        (600.0, 50_000.0, 100),  # 不足一手名义也至少 1 手
        (10.0, 1000.0, 100),
    ],
)
def test_qty_for_notional_round_lot(price: float, notional: float, expected: int) -> None:
    assert qty_for_notional(price, notional) == expected


@pytest.mark.parametrize(("price", "notional"), [(0.0, 50_000.0), (-1.0, 50_000.0), (10.0, 0.0)])
def test_qty_for_notional_rejects_nonpositive(price: float, notional: float) -> None:
    with pytest.raises(ValueError):
        qty_for_notional(price, notional)


def test_backtest_notional_cny_sizes_round_lots() -> None:
    """传 `notional_cny` 时，每轮股数按固定名义换算整手，毛价差随之缩放。"""
    frame = _day(
        [10.00, 10.02, 10.06, 10.05, 9.98, 9.98],
        up_band=[False, False, True, False, False, False],
    )
    summary = run_mode_a_backtest(frame, notional_cny=50_000.0)
    rec = next(r for r in summary.records if r.trigger_layer_ref.endswith("B"))
    assert rec.leg1_price == pytest.approx(10.05)
    expected_qty = qty_for_notional(10.05, 50_000.0)
    assert expected_qty == 4900
    assert rec.leg1_qty == expected_qty
    assert rec.gross_spread == pytest.approx((10.05 - 9.98) * expected_qty)
    # 不传 notional_cny 时保持旧 LOT_SIZE=100 的对照口径
    legacy = run_mode_a_backtest(frame)
    legacy_rec = next(r for r in legacy.records if r.trigger_layer_ref.endswith("B"))
    assert legacy_rec.leg1_qty == 100


def test_real_cost_breakdown_splits_commission_stamp_transfer() -> None:
    """手算：qty=100, 买 10.00 / 卖 10.10，费率按默认。

    buy_notional=1000, sell_notional=1010
    commission = max(5, 0.25) + max(5, 0.2525) = 10.0
    stamp = 1010 * 5bp = 0.505
    transfer = 2010 * 0.1bp = 0.0201
    spread = 0 (half_spread_bp=0)
    """
    bd = real_cost_breakdown(10.10, 10.00, 100, leg1_side="sell")
    assert bd.buy_price == 10.00 and bd.sell_price == 10.10
    assert bd.buy_notional == pytest.approx(1000.0)
    assert bd.sell_notional == pytest.approx(1010.0)
    assert bd.commission == pytest.approx(10.0)
    assert bd.stamp == pytest.approx(0.505)
    assert bd.transfer == pytest.approx(0.0201)
    assert bd.spread == 0.0
    assert bd.total == pytest.approx(10.5251)
    assert bd.notional == pytest.approx(1005.0)
    assert bd.total_bp_of_notional == pytest.approx(10.5251 / 1005.0 * 10_000.0)

    # stamp 只在卖出腿：买卖价互换后卖出名义变成 1000
    bd2 = real_cost_breakdown(10.10, 10.00, 100, leg1_side="buy")
    assert bd2.stamp == pytest.approx(1000.0 * 5.0 / 10_000.0)
    assert bd2.commission == pytest.approx(10.0)


def test_real_cost_breakdown_min_commission_and_spread_double_sided() -> None:
    small = real_cost_breakdown(1.00, 1.00, 100, leg1_side="sell")
    assert small.commission == pytest.approx(10.0), "每边最低 5 元"
    base = real_cost_breakdown(10.00, 10.00, 1000, leg1_side="sell", model=DEFAULT_COST_MODEL)
    with_spread = real_cost_breakdown(
        10.00,
        10.00,
        1000,
        leg1_side="sell",
        model=CostModel(half_spread_bp=5.0),
    )
    # 双边合计 2 × half_spread_bp = 10bp of notional
    assert (with_spread.total_bp_of_notional - base.total_bp_of_notional) == pytest.approx(10.0)


def test_cost_model_for_spread_scenario_uses_depth5_pinned_values() -> None:
    assert cost_model_for_spread_scenario("p50").half_spread_bp == pytest.approx(2.21)
    assert cost_model_for_spread_scenario("p75").half_spread_bp == pytest.approx(3.90)
    assert cost_model_for_spread_scenario("p90").half_spread_bp == pytest.approx(7.36)
    with pytest.raises(KeyError):
        cost_model_for_spread_scenario("p99")


def test_break_even_half_spread_bp_is_fee_only_expectancy_over_two() -> None:
    assert break_even_half_spread_bp(20.0) == pytest.approx(10.0)
    assert break_even_half_spread_bp(0.0) == 0.0
    assert break_even_half_spread_bp(-5.0) == pytest.approx(-2.5)
    with pytest.raises(ValueError):
        break_even_half_spread_bp(1.0, spread_slope_bp=0.0)


def test_mtm_cost_is_deducted_in_cost_sensitivity() -> None:
    """未回摆轮的盯市盈亏必须按各档成本扣减（旧实现 mtm_total 扣 0）。"""
    done = _day([10.00, 10.02, 10.06, 10.05, 9.98, 9.98], up_band=[False, False, True, False, False, False])
    stuck = _day([10.00, 10.02, 10.06, 10.05, 10.08, 10.12, 10.20], up_band=[False, False, True, False, False, False, False], trade_date=date(2026, 1, 6))
    summary = run_mode_a_backtest(pl.concat([done, stuck]))
    n_rounds = sum(g.counts.rounds for g in summary.groups)
    assert n_rounds == 2
    mtm_rec = next(r for r in summary.records if r.mtm_pnl is not None)
    assert mtm_rec.mtm_price is not None and mtm_rec.leg1_price is not None
    completed = [r for r in summary.records if r.round_status == "completed"]

    rows = {r.cost_bp_tier: r for r in build_cost_sensitivity(summary)}
    for tier in ("0bp", "5bp", "10bp", "15bp", "20bp"):
        comp_cost = sum(
            costs_mod.cost_amount_for_tier(
                tier, leg1_price=r.leg1_price, leg2_price=r.leg2_price, qty=r.leg1_qty
            )
            for r in completed
        )
        mtm_cost = costs_mod.cost_amount_for_tier(
            tier,
            leg1_price=mtm_rec.leg1_price,
            leg2_price=mtm_rec.mtm_price,
            qty=mtm_rec.leg1_qty,
        )
        expected_net = (
            sum(r.net_spread for r in completed)
            - comp_cost
            + float(mtm_rec.mtm_pnl)
            - mtm_cost
        ) / n_rounds
        assert rows[tier].expectancy_net == pytest.approx(expected_net), tier
        assert rows[tier].cost_amount_sum == pytest.approx(comp_cost + mtm_cost)
        if tier == "0bp":
            assert mtm_cost == 0.0
            assert rows[tier].expectancy_net == pytest.approx(rows[tier].expectancy_gross)
        else:
            assert mtm_cost > 0.0


def test_real_cost_accounting_and_payload_break_even() -> None:
    from app.t_rounds.offline.sensitivity import build_real_cost_accounting

    frame = _day([10.00, 10.02, 10.06, 10.05, 9.98, 9.98], up_band=[False, False, True, False, False, False])
    summary = run_mode_a_backtest(frame)
    acc = build_real_cost_accounting(summary)
    assert acc.n_rounds == 1
    assert acc.expectancy_gross_bp is not None and acc.expectancy_gross_bp > 0
    assert acc.expectancy_net_bp is not None
    assert acc.expectancy_net_bp < acc.expectancy_gross_bp
    assert acc.expectancy_net_bp == pytest.approx(acc.expectancy_gross_bp - acc.cost_bp_mean)
    assert acc.break_even_half_spread_bp == pytest.approx(acc.expectancy_net_bp / 2.0)
    assert acc.break_even_half_spread_bp > 0
    # 情景档：半价差越大净期望越低，且按 2×half_spread 线性变化
    base = acc.expectancy_net_bp
    assert acc.scenario_expectancy_net_bp["p50"] == pytest.approx(base - 2 * 2.21)
    assert acc.scenario_expectancy_net_bp["p75"] == pytest.approx(base - 2 * 3.90)
    assert acc.scenario_expectancy_net_bp["p90"] == pytest.approx(base - 2 * 7.36)
    assert acc.break_even_half_spread_bp < 2.21 * 100  # 合理量级

    payload = build_sensitivity_payload(summary)
    assert payload["break_even_half_spread_bp"] == pytest.approx(acc.break_even_half_spread_bp)
    real = payload["real_cost_model"]
    assert real["notional_cny"] == 50_000.0
    assert real["min_commission_cny"] == 5.0
    assert real["spread_scenarios_half_bp"] == SPREAD_SCENARIO_HALF_SPREAD_BP
    assert real["break_even_half_spread_bp"] == pytest.approx(acc.break_even_half_spread_bp)
    assert real["mtm_cost_deducted"] is True


def test_limit_locked_mtm_cost_is_deducted_too() -> None:
    """limit_locked 的盯市核算同样扣减一整轮平仓成本。"""
    times = [datetime(2026, 1, 5, 9, 30) + timedelta(minutes=i) for i in range(4)]
    times.append(datetime(2026, 1, 5, 15, 0))
    prices = [9.50, 9.60, 11.0, 11.0, 11.0]
    vwap = [9.0, 9.0, 11.0, 11.0, 11.0]
    frame = pl.DataFrame(
        {
            "symbol": [SYMBOL] * 5,
            "date": [D1] * 5,
            "datetime": times,
            "price": prices,
            "vwap": vwap,
            "gate_enter_band_up": pl.Series([True, False, False, False, False], dtype=pl.Boolean),
            "gate_enter_band_down": pl.Series([False] * 5, dtype=pl.Boolean),
            "signal_intraday_avg_cross_up": pl.Series([False] * 5, dtype=pl.Boolean),
            "signal_intraday_avg_cross_down": pl.Series([False] * 5, dtype=pl.Boolean),
        }
    ).with_columns(pl.lit(D1).cast(pl.Date).alias("date"))
    summary = run_mode_a_backtest(frame, prev_close_map={(SYMBOL, D1): 10.0})
    rec = next(r for r in summary.records if r.round_status == "limit_locked")
    assert rec.mtm_pnl is not None
    rows = {r.cost_bp_tier: r for r in build_cost_sensitivity(summary)}
    n_rounds = sum(g.counts.rounds for g in summary.groups)
    mtm_cost_20 = costs_mod.cost_amount_for_tier(
        "20bp", leg1_price=rec.leg1_price, leg2_price=rec.mtm_price, qty=rec.leg1_qty
    )
    # 单轮 limit_locked：净期望 = (mtm_pnl - mtm_cost) / n_rounds
    assert n_rounds == 1
    assert rows["20bp"].expectancy_net == pytest.approx(
        (float(rec.mtm_pnl) - mtm_cost_20) / n_rounds
    )
    assert rows["0bp"].expectancy_net == pytest.approx(float(rec.mtm_pnl) / n_rounds)


def test_break_even_half_spread_exact_when_n_costed_less_than_n_rounds() -> None:
    """存在 data_truncated 时 n_costed < n_rounds，h* = fee_only_net_bp * n_rounds / (2 * n_costed)。"""
    from app.t_rounds.offline.sensitivity import build_real_cost_accounting

    done_1 = _day(
        [10.00, 10.02, 10.06, 10.05, 9.95, 9.95],
        up_band=[False, False, True, False, False, False],
        trade_date=date(2026, 1, 5),
    )
    done_2 = _day(
        [10.00, 10.02, 10.08, 10.07, 9.96, 9.96],
        up_band=[False, False, True, False, False, False],
        trade_date=date(2026, 1, 6),
    )
    # 盘中截断（tail=False 且不回摆）→ data_truncated，进分母但不计价
    truncated = _day(
        [10.00, 10.02, 10.06, 10.05, 10.08],
        up_band=[False, False, True, False, False],
        trade_date=date(2026, 1, 7),
        tail=False,
    )
    summary = run_mode_a_backtest(pl.concat([done_1, done_2, truncated]))
    acc = build_real_cost_accounting(summary)
    assert acc.n_rounds == 3
    assert acc.n_costed_rounds == 2
    assert acc.expectancy_net_bp is not None and acc.expectancy_net_bp > 0
    assert acc.break_even_half_spread_bp is not None
    expected_h = acc.expectancy_net_bp * 3.0 / (2.0 * 2.0)
    assert acc.break_even_half_spread_bp == pytest.approx(expected_h)
    # 带入精确解析解 h* 后净期望应恰好归零
    at_be = build_real_cost_accounting(
        summary, model=CostModel(half_spread_bp=acc.break_even_half_spread_bp)
    )
    assert at_be.expectancy_net_bp == pytest.approx(0.0, abs=1e-9)


def test_break_even_half_spread_none_when_zero_costed_rounds() -> None:
    """全部为 data_truncated（n_costed_rounds == 0）时，break_even_half_spread_bp 必须返回 None。"""
    from app.t_rounds.offline.sensitivity import build_real_cost_accounting

    truncated = _day(
        [10.00, 10.02, 10.06, 10.05, 10.08],
        up_band=[False, False, True, False, False],
        trade_date=date(2026, 1, 7),
        tail=False,
    )
    summary = run_mode_a_backtest(truncated)
    acc = build_real_cost_accounting(summary)
    assert acc.n_rounds == 1
    assert acc.n_costed_rounds == 0
    assert acc.break_even_half_spread_bp is None
    assert break_even_half_spread_bp(0.0, n_rounds=1, n_costed_rounds=0) is None
