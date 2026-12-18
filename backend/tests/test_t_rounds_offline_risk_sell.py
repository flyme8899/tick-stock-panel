"""单腿「昨仓盘中风控卖点」反事实评估器回归（Item 22 Step 1）。

**仅供研究，不构成投资建议；执行须人工确认。**

覆盖：
- `INTRADAY_FEATURES` 白名单 + 外部预注册触发条件；
- 严格遵守下一根成交（`fill_idx = trigger_idx + 1`）；
- 主基准同日 14:57 价格 / 次基准次日 09:30 开盘价（只报不判）；
- 跌停封死 `limit_locked` 留在分母；
- 风控分解指标 + 块自助 / NW-HAC 95% CI；
- bar 级截断重放 + 注入反例必红。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta

import polars as pl
import pytest

from app.t_rounds.offline.risk_sell import (
    RiskSellLookaheadError,
    TriggerSpec,
    _as_naive,
    assert_risk_sell_bar_lookahead,
    assert_risk_sell_causal_order,
    evaluate_risk_sell,
)

SYMBOL = "600000.SH"
D1 = date(2026, 1, 5)


def _feature_day(
    prices: list[float],
    *,
    vwap: float | list[float],
    times: list[datetime] | None = None,
    symbol: str = SYMBOL,
    trade_date: date = D1,
) -> pl.DataFrame:
    n = len(prices)
    if times is None:
        times = [datetime(2026, 1, trade_date.day, 9, 30) + timedelta(minutes=i) for i in range(n)]
    vw = [float(vwap)] * n if not isinstance(vwap, list) else [float(v) for v in vwap]
    assert len(times) == n and len(vw) == n
    return pl.DataFrame(
        {
            "symbol": [symbol] * n,
            "date": [trade_date] * n,
            "datetime": times,
            "price": [float(p) for p in prices],
            "vwap": vw,
        }
    ).with_columns(pl.lit(trade_date).cast(pl.Date).alias("date"))


def _trigger_price_above_vwap(pct: float) -> TriggerSpec:
    return TriggerSpec(
        name="price_above_vwap_band",
        features=("price", "vwap"),
        condition=lambda f: f["price"] >= f["vwap"] * (1.0 + pct),
    )


def test_risk_sell_basic_metrics_and_benchmarks() -> None:
    times = [
        datetime(2026, 1, 5, 9, 30),
        datetime(2026, 1, 5, 9, 31),
        datetime(2026, 1, 5, 9, 32),
        datetime(2026, 1, 5, 14, 57),
    ]
    frame = _feature_day(
        [10.00, 10.10, 10.05, 10.00],
        vwap=10.0,
        times=times,
    )
    trigger = _trigger_price_above_vwap(0.005)
    res = evaluate_risk_sell(
        frame,
        trigger,
        next_open_map={(SYMBOL, D1): 9.90},
    )
    assert res.n_events == 1
    assert res.n_days == 1
    ev = res.events[0]
    assert ev.trigger_idx == 1 and ev.fill_idx == 2
    assert ev.trigger_ts == times[1] and ev.fill_ts == times[2]
    assert ev.sell_px == pytest.approx(10.05)
    assert ev.bench_px == pytest.approx(10.00)
    expected_delta = (10.05 - 10.00) / 10.05 * 10_000.0
    assert ev.delta_bp == pytest.approx(expected_delta)
    assert res.mean_delta_bp == pytest.approx(expected_delta)
    assert res.median_delta_bp == pytest.approx(expected_delta)
    assert res.p05_bp == pytest.approx(expected_delta)
    assert res.p95_bp == pytest.approx(expected_delta)
    assert res.hit_rate == pytest.approx(1.0)
    assert res.avoided_drawdown_mean_bp == pytest.approx(expected_delta)
    assert res.opportunity_cost_mean_bp == pytest.approx(0.0)
    assert res.limit_locked_count == 0
    assert res.limit_locked_ratio == pytest.approx(0.0)
    # 次日 09:30 开盘只报不判
    expected_next = (10.05 - 9.90) / 10.05 * 10_000.0
    assert res.next_open_mean_delta_bp == pytest.approx(expected_next)
    assert res.next_open_covered_count == 1
    assert res.as_dict()["mean_delta_bp"] == pytest.approx(expected_delta)
    assert res.as_dict()["next_open_covered_count"] == 1
    for key in (
        "median_delta_bp",
        "p05_bp",
        "p95_bp",
        "hit_rate",
        "avoided_drawdown_mean_bp",
        "opportunity_cost_mean_bp",
        "limit_locked_count",
        "limit_locked_ratio",
        "next_open_covered_count",
    ):
        assert key in res.as_dict()


def test_risk_sell_opportunity_cost_component() -> None:
    """卖后继续涨：avoided=0，opportunity>0，delta 为负。"""
    frame = _feature_day(
        [10.00, 10.10, 10.05, 10.30] ,
        vwap=10.0,
        times=[
            datetime(2026, 1, 5, 9, 30),
            datetime(2026, 1, 5, 9, 31),
            datetime(2026, 1, 5, 9, 32),
            datetime(2026, 1, 5, 14, 57),
        ],
    )
    res = evaluate_risk_sell(frame, _trigger_price_above_vwap(0.005))
    ev = res.events[0]
    assert ev.delta_bp < 0
    assert res.avoided_drawdown_mean_bp == 0.0
    assert res.opportunity_cost_mean_bp == pytest.approx(-ev.delta_bp)
    assert res.hit_rate == 0.0


def test_trigger_spec_enforces_intraday_feature_whitelist() -> None:
    frame = _feature_day([10.0, 10.1, 10.05], vwap=10.0)
    with pytest.raises(ValueError):
        TriggerSpec(
            name="bad",
            features=("price", "custom_magic_indicator"),
            condition=lambda f: f["price"] > 0,
        )
    # 合法 TriggerSpec 支持返回 pl.Expr 或 Series
    expr_spec = TriggerSpec(
        name="expr",
        features=("price", "vwap"),
        condition=lambda f: pl.col("price") >= pl.col("vwap") * 1.005,
    )
    res = evaluate_risk_sell(frame, expr_spec)
    assert res.n_events == 1


def test_risk_sell_limit_locked_stays_in_denominator() -> None:
    """跌停锁死卖不出 = 被迫持有至 14:57 基准：delta_bp 强制归 0、留在分母、不计次日开盘价差。"""
    # 9:31 跌停 9.00 锁死卖不出，即使 14:57 反弹到 9.50，主终点 delta_bp 也必须为 0.0
    d1 = _feature_day(
        [9.10, 9.00, 9.50],
        vwap=9.15,
        times=[datetime(2026, 1, 5, 9, 30), datetime(2026, 1, 5, 9, 31), datetime(2026, 1, 5, 14, 57)],
        symbol="600000.SH",
    )
    d2 = _feature_day(
        [10.20, 10.10, 10.00],
        vwap=10.0,
        times=[datetime(2026, 1, 5, 9, 30), datetime(2026, 1, 5, 9, 31), datetime(2026, 1, 5, 14, 57)],
        symbol="000001.SZ",
    )
    trigger = TriggerSpec(
        name="price_not_equal_vwap",
        features=("price", "vwap"),
        condition=lambda f: f["price"] != f["vwap"],
    )
    frame = pl.concat([d1, d2])
    res = evaluate_risk_sell(
        frame,
        trigger,
        prev_close_map={("600000.SH", D1): 10.0, ("000001.SZ", D1): 10.0},
        next_open_map={("600000.SH", D1): 9.20, ("000001.SZ", D1): 9.95},
    )
    assert res.n_events == 2, "跌停锁死的事件必须留在分母"
    assert res.limit_locked_count == 1
    assert res.limit_locked_ratio == pytest.approx(0.5)
    locked = next(e for e in res.events if e.limit_locked)
    assert locked.symbol == "600000.SH"
    assert locked.sell_px == pytest.approx(9.00)
    assert locked.delta_bp == 0.0
    assert locked.avoided_drawdown_bp == 0.0
    assert locked.opportunity_cost_bp == 0.0
    assert locked.delta_next_open_bp is None
    unlocked = next(e for e in res.events if not e.limit_locked)
    assert unlocked.symbol == "000001.SZ"
    assert unlocked.delta_bp > 0
    assert res.mean_delta_bp == pytest.approx(unlocked.delta_bp / 2.0)
    assert res.avoided_drawdown_mean_bp == pytest.approx(unlocked.avoided_drawdown_bp / 2.0)
    assert res.opportunity_cost_mean_bp == pytest.approx(0.0)
    assert res.hit_rate == pytest.approx(0.5), "锁死事件 delta_bp=0 不计命中"
    assert res.next_open_covered_count == 1
    assert res.as_dict()["next_open_covered_count"] == 1
    assert res.next_open_mean_delta_bp == pytest.approx(unlocked.delta_next_open_bp)
    assert res.mean_delta_bp < unlocked.delta_bp, "锁死事件不得被剔除出均值"


def test_risk_sell_as_naive_converts_utc_to_beijing_time() -> None:
    """UTC/非北京时区 cutoff 必须先转 Asia/Shanghai 再去 tzinfo，不能直剥产生 8 小时偏移。"""
    utc_dt = datetime(2026, 1, 5, 1, 36, tzinfo=UTC)
    assert _as_naive(utc_dt) == datetime(2026, 1, 5, 9, 36)
    naive_dt = datetime(2026, 1, 5, 9, 36)
    assert _as_naive(naive_dt) == naive_dt

    raw = _raw_minute_frame()
    report = assert_risk_sell_bar_lookahead(
        raw,
        cutoffs=[utc_dt],
        trigger=_trigger_price_above_vwap(0.005),
    )
    assert report.cutoffs == (datetime(2026, 1, 5, 9, 36),)
    assert report.n_events_compared > 0


def test_risk_sell_clustered_cis_and_multiday() -> None:
    frames = []
    next_open = {}
    for i in range(10):
        trade_date = date(2026, 1, 5) + timedelta(days=i)
        base = 10.0 + 0.05 * i
        prices = [base, base * 1.02, base * 1.01, base * 1.03 + 0.01 * i]
        frame = _feature_day(
            prices,
            vwap=base,
            times=[
                datetime(2026, 1, trade_date.day, 9, 30),
                datetime(2026, 1, trade_date.day, 9, 31),
                datetime(2026, 1, trade_date.day, 9, 32),
                datetime(2026, 1, trade_date.day, 14, 57),
            ],
            trade_date=trade_date,
        )
        frames.append(frame)
        next_open[(SYMBOL, trade_date)] = base * 1.005
    frame = pl.concat(frames)
    res = evaluate_risk_sell(
        frame,
        _trigger_price_above_vwap(0.005),
        next_open_map=next_open,
        n_boot=300,
        seed=7,
    )
    assert res.n_events == 10
    assert res.n_days == 10
    assert res.deff_date is not None and res.deff_date > 0
    assert res.n_eff == pytest.approx(res.n_events / res.deff_date)
    assert res.ci_bootstrap_95 is not None and len(res.ci_bootstrap_95) == 2
    assert res.ci_bootstrap_95[0] <= res.mean_delta_bp <= res.ci_bootstrap_95[1]
    assert res.ci_hac_95 is not None and len(res.ci_hac_95) == 2
    assert res.ci_hac_95[0] <= res.mean_delta_bp <= res.ci_hac_95[1]
    assert res.next_open_mean_delta_bp is not None
    # 同 seed 可复现
    res2 = evaluate_risk_sell(
        frame,
        _trigger_price_above_vwap(0.005),
        next_open_map=next_open,
        n_boot=300,
        seed=7,
    )
    assert res.ci_bootstrap_95 == res2.ci_bootstrap_95


# ============================================================ bar 级前视截断


def _minute_grid(trade_date: date) -> list[datetime]:
    base = datetime.combine(trade_date, time(9, 30))
    morning = [base + timedelta(minutes=i) for i in range(0, 121)]
    afternoon = [
        datetime.combine(trade_date, time(13, 0)) + timedelta(minutes=i)
        for i in range(1, 121)
    ]
    return morning + afternoon


def _raw_minute_frame(trade_date: date = D1) -> pl.DataFrame:
    times = _minute_grid(trade_date)
    path = {0: 10.00, 1: 10.00, 2: 10.01, 3: 10.10, 4: 10.08, 5: 9.95, 6: 9.96}
    closes = [float(path.get(i, 9.96)) for i in range(len(times))]
    volume = [1000.0] * len(times)
    amount = [closes[i] * volume[i] * 100.0 for i in range(len(times))]
    return pl.DataFrame(
        {
            "symbol": [SYMBOL] * len(times),
            "datetime": times,
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": volume,
            "amount": amount,
        }
    ).with_columns(pl.col("datetime").cast(pl.Datetime("us")))


def test_risk_sell_bar_level_audit_green_and_causal_order() -> None:
    raw = _raw_minute_frame()
    trigger = _trigger_price_above_vwap(0.005)
    report = assert_risk_sell_bar_lookahead(
        raw,
        cutoffs=[
            datetime(2026, 1, 5, 9, 34),
            datetime(2026, 1, 5, 9, 36),
            datetime(2026, 1, 5, 10, 15),
        ],
        trigger=trigger,
    )
    assert report.n_feature_rows_compared > 0
    assert report.n_events_compared > 0
    assert report.cutoffs == (
        datetime(2026, 1, 5, 9, 34),
        datetime(2026, 1, 5, 9, 36),
        datetime(2026, 1, 5, 10, 15),
    )


def test_risk_sell_causal_order_green() -> None:
    frame = _feature_day(
        [10.00, 10.10, 10.05, 10.00],
        vwap=10.0,
        times=[
            datetime(2026, 1, 5, 9, 30),
            datetime(2026, 1, 5, 9, 31),
            datetime(2026, 1, 5, 9, 32),
            datetime(2026, 1, 5, 14, 57),
        ],
    )
    trigger = _trigger_price_above_vwap(0.005)
    res = evaluate_risk_sell(frame, trigger)
    assert_risk_sell_causal_order(frame, res, trigger=trigger)


def test_risk_sell_audit_injected_zero_delay_is_red() -> None:
    """注入反例：卖点取触发 bar 自己收盘（零延迟）→ bar 级审计/因果断言必红。"""
    raw = _raw_minute_frame()
    trigger = _trigger_price_above_vwap(0.005)

    def zero_delay_evaluator(frame, trig, **kwargs):
        res = evaluate_risk_sell(frame, trig, **kwargs)
        bad_events = []
        for ev in res.events:
            day = frame.filter(
                (pl.col("symbol") == ev.symbol) & (pl.col("date") == ev.trade_date)
            ).sort("datetime")
            trig_px = float(day["price"][ev.trigger_idx])
            bad_events.append(
                replace(
                    ev,
                    fill_idx=ev.trigger_idx,
                    fill_ts=ev.trigger_ts,
                    sell_px=trig_px,
                )
            )
        return replace(res, events=tuple(bad_events))

    with pytest.raises(RiskSellLookaheadError):
        assert_risk_sell_bar_lookahead(
            raw,
            cutoffs=[datetime(2026, 1, 5, 9, 36)],
            trigger=trigger,
            evaluator=zero_delay_evaluator,
        )


def test_risk_sell_causal_order_rejects_mutated_fill_ts() -> None:
    frame = _feature_day(
        [10.00, 10.10, 10.05, 10.00],
        vwap=10.0,
        times=[
            datetime(2026, 1, 5, 9, 30),
            datetime(2026, 1, 5, 9, 31),
            datetime(2026, 1, 5, 9, 32),
            datetime(2026, 1, 5, 14, 57),
        ],
    )
    trigger = _trigger_price_above_vwap(0.005)
    res = evaluate_risk_sell(frame, trigger)
    bad = replace(res, events=(replace(res.events[0], fill_idx=res.events[0].trigger_idx),))
    with pytest.raises(RiskSellLookaheadError):
        assert_risk_sell_causal_order(frame, bad, trigger=trigger)
