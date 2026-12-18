"""闸 4（P0）bar 级前视截断审计 + 闸 2（P1）出场延迟对称性回归测试。

**仅供研究，不构成投资建议；执行须人工确认。**

这些用例全部先写 RED 再实现：

1. 默认 `exit_delay_bars=1`：回摆确认 bar 的**下一根**成交，不是确认 bar 自己；
2. 14:57 触发但下一根越过截点 → 不得 completed，按未回摆盯市；
3. bar 级截断重放：从**原始分钟帧**按盘中 cutoff 截断 → 重算特征 → 重跑模拟，
   截断窗内的特征值与成交字段必须与全天运行逐位一致；
4. 日内因果顺序强断言：`fill_idx == confirm_idx + 1` 且出场搜索起点严格
   `> fill_idx`，且出场按 `exit_delay_bars` 落在越侧确认 bar 的下一根；
5. 注入反例必红：入场取确认 bar 自己收盘、出场零延迟、特征偷看未来，三条故障
   注入都必须让新闸门抛错（正常引擎全绿）。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timedelta
from typing import Any

import polars as pl
import pytest

from app.t_rounds.offline import build_offline_feature_frame, run_mode_a_backtest
from app.t_rounds.offline.loader import LoadedMinutes, prepare_loaded_minutes
from app.t_rounds.offline.lookahead_audit import (
    BarLookaheadAuditError,
    assert_bar_level_lookahead,
    assert_intraday_causal_order,
)

SYMBOL = "600000.SH"
D1 = date(2026, 1, 5)
D2 = date(2026, 1, 6)


def _day_frame(
    prices: list[float],
    *,
    vwap: float,
    up_band: list[bool],
    start: datetime | None = None,
    trade_date: date = D1,
) -> pl.DataFrame:
    start = start or datetime.combine(trade_date, time(9, 30))
    n = len(prices)
    return pl.DataFrame(
        {
            "symbol": [SYMBOL] * n,
            "date": [trade_date] * n,
            "datetime": [start + timedelta(minutes=i) for i in range(n)],
            "price": [float(p) for p in prices],
            "vwap": [float(vwap)] * n,
            "gate_enter_band_up": pl.Series(up_band, dtype=pl.Boolean),
            "gate_enter_band_down": pl.Series([False] * n, dtype=pl.Boolean),
            "signal_intraday_avg_cross_up": pl.Series([False] * n, dtype=pl.Boolean),
            "signal_intraday_avg_cross_down": pl.Series([False] * n, dtype=pl.Boolean),
        }
    ).with_columns(
        [
            pl.lit(trade_date).cast(pl.Date).alias("date"),
        ]
    )


def _group(summary: Any, mode: str, path: str):
    for g in summary.groups:
        if g.mode == mode and g.path == path:
            return g
    raise AssertionError(f"missing group {mode}/{path}")


# ============================================================ 闸 2：出场延迟对称


def test_default_exit_delay_is_next_bar_after_cross() -> None:
    """默认 `exit_delay_bars=1`：越侧 bar 的**下一根**成交。

    价格：10.00 → 10.02 → 10.06（确认）→ 10.05（卖出成交）
          → 9.98（越到均价下方，触发）→ 9.97（下一根，买入成交）。
    旧实现会在 9.98 自己那根成交（零延迟，偏乐观）。
    """
    frame = _day_frame(
        [10.00, 10.02, 10.06, 10.05, 9.98, 9.97],
        vwap=10.0,
        up_band=[False, False, True, False, False, False],
    )
    summary = run_mode_a_backtest(frame, notional_cny=1000.0)
    rec = next(r for r in summary.records if r.trigger_layer_ref.endswith("B"))
    assert rec.round_status == "completed"
    assert rec.leg1_price == pytest.approx(10.05)
    assert rec.leg2_price == pytest.approx(9.97), "出场必须落在越侧 bar 的下一根"
    assert rec.leg2_ts is not None
    assert rec.leg2_ts.minute == 35, f"预期 09:35 成交，实际 {rec.leg2_ts}"


def test_exit_delay_zero_is_explicit_comparison_only() -> None:
    """`exit_delay_bars=0` 只作为显式对照：此时才在越侧 bar 自己收盘价成交。"""
    frame = _day_frame(
        [10.00, 10.02, 10.06, 10.05, 9.98, 9.97],
        vwap=10.0,
        up_band=[False, False, True, False, False, False],
    )
    summary = run_mode_a_backtest(frame, exit_delay_bars=0, notional_cny=1000.0)
    rec = next(r for r in summary.records if r.trigger_layer_ref.endswith("B"))
    assert rec.round_status == "completed"
    assert rec.leg2_price == pytest.approx(9.98)
    assert rec.leg2_ts is not None and rec.leg2_ts.minute == 34


def test_exit_trigger_at_cutoff_without_next_bar_is_unreverted() -> None:
    """越侧恰好发生在 14:57，下一根已越过截点 → 按未回摆盯市，不得 completed。"""
    n = 8
    times = [datetime(2026, 1, 5, 14, 49 + i) for i in range(n)]  # 14:49..14:56
    prices = [10.00, 10.02, 10.06, 10.05, 10.02, 10.01, 10.01, 9.96]
    # 把最后一根设成 14:57（连续每分钟），它 triggers exit，但无下一根 <= 14:57
    times[-1] = datetime(2026, 1, 5, 14, 57)
    frame = pl.DataFrame(
        {
            "symbol": [SYMBOL] * n,
            "date": [D1] * n,
            "datetime": times,
            "price": prices,
            "vwap": [10.0] * n,
            "gate_enter_band_up": pl.Series(
                [False, False, True, False, False, False, False, False], dtype=pl.Boolean
            ),
            "gate_enter_band_down": pl.Series([False] * n, dtype=pl.Boolean),
            "signal_intraday_avg_cross_up": pl.Series([False] * n, dtype=pl.Boolean),
            "signal_intraday_avg_cross_down": pl.Series([False] * n, dtype=pl.Boolean),
        }
    ).with_columns(pl.lit(D1).cast(pl.Date).alias("date"))
    summary = run_mode_a_backtest(frame, notional_cny=1000.0)
    rec = next(r for r in summary.records if r.trigger_layer_ref.endswith("B"))
    assert rec.round_status == "unreverted_at_cutoff"
    assert rec.leg2_price is None
    assert rec.mtm_price == pytest.approx(9.96)


def test_exit_delay_negative_rejected() -> None:
    with pytest.raises(ValueError):
        run_mode_a_backtest(pl.DataFrame(), exit_delay_bars=-1)


# ============================================================ 闸 4：bar 级截断重放


def _minute_grid(trade_date: date) -> list[datetime]:
    """09:30 + 09:31..11:30 + 13:01..15:00 = 241 根（结束标注）。"""
    base = datetime.combine(trade_date, time(9, 30))
    morning = [base + timedelta(minutes=i) for i in range(0, 121)]  # 09:30..11:30
    afternoon = [datetime.combine(trade_date, time(13, 0)) + timedelta(minutes=i) for i in range(1, 121)]
    return morning + afternoon


def _raw_minute_frame(shift: float = 0.0, trade_date: date = D1) -> pl.DataFrame:
    """合成原始分钟帧：09:32 上穿 → 09:33 进带 → 09:34 成交 → 09:35 越侧 → 09:36 出场。

    价格构造（vwap 是累计成交均价，amount=close*volume*100 保持同尺）：
      09:30 10.00 · 09:31 10.00 · 09:32 10.01（上穿）· 09:33 10.10（首次进带）
      09:34 10.08（卖出成交）· 09:35 9.95（跌破均价）· 09:36 9.96（买回成交）
      09:37 起恒 9.96。
    """
    times = _minute_grid(trade_date)
    path: dict[int, float] = {
        0: 10.00,
        1: 10.00,
        2: 10.01,
        3: 10.10,
        4: 10.08,
        5: 9.95,
        6: 9.96,
    }
    closes: list[float] = []
    for i in range(len(times)):
        px = path.get(i, 9.96) + shift
        closes.append(px)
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


def _full_and_truncated_features(raw: pl.DataFrame, cutoff: datetime):
    full_loaded = prepare_loaded_minutes(raw)
    full_features = build_offline_feature_frame(full_loaded)
    trunc_loaded = prepare_loaded_minutes(raw.filter(pl.col("datetime") <= cutoff))
    trunc_features = build_offline_feature_frame(trunc_loaded)
    return full_features, trunc_features


def test_bar_level_audit_green_on_normal_engine() -> None:
    """正常引擎：多个盘中 cutoff 的截断重放全部逐位一致，因果顺序通过。"""
    raw = _raw_minute_frame()
    cutoffs = [
        datetime(2026, 1, 5, 9, 34),
        datetime(2026, 1, 5, 9, 36),
        datetime(2026, 1, 5, 10, 15),
        datetime(2026, 1, 5, 11, 0),
        datetime(2026, 1, 5, 14, 0),
    ]
    report = assert_bar_level_lookahead(raw, cutoffs=cutoffs)
    assert report.cutoffs == tuple(cutoffs)
    assert report.n_feature_rows_compared > 0
    assert report.n_rounds_compared > 0
    assert report.n_completed_compared > 0


def test_bar_level_audit_injected_feature_lookahead_is_red() -> None:
    """注入特征级前视：把全天最高价广播到每一根（截断后最高价不同）→ 必红。"""
    raw = _raw_minute_frame()

    def leaky_builder(loaded: LoadedMinutes):
        result = build_offline_feature_frame(loaded)
        day_max = pl.col("price").max().over("date")
        leaked = result.frame.with_columns(day_max.alias("price"))
        return replace(result, frame=leaked)

    with pytest.raises(BarLookaheadAuditError):
        assert_bar_level_lookahead(
            raw,
            cutoffs=[datetime(2026, 1, 5, 9, 32)],
            feature_builder=leaky_builder,
        )


def test_bar_level_audit_injected_confirm_bar_entry_is_red() -> None:
    """注入反例：入场取确认 bar 自己收盘（fill = confirm）→ 因果强断言必红。"""
    raw = _raw_minute_frame()

    def confirm_bar_entry_runner(frame: pl.DataFrame, **kwargs: Any):
        summary = run_mode_a_backtest(frame, **kwargs)
        bad_records = []
        for rec in summary.records:
            confirm_raw = rec.metadata.get("confirm_ts") or rec.feature_frame_ref.rsplit("/", 1)[-1]
            confirm_ts = datetime.fromisoformat(str(confirm_raw))
            row = frame.filter(
                (pl.col("symbol") == rec.symbol)
                & (pl.col("date") == rec.trade_date)
                & (pl.col("datetime") == confirm_ts)
            )
            if row.height == 0:
                bad_records.append(rec)
                continue
            confirm_px = float(row["price"][0])
            bad_records.append(
                rec.with_fields(leg1_ts=confirm_ts.replace(tzinfo=rec.created_at.tzinfo), leg1_price=confirm_px)
            )
        return replace(summary, records=tuple(bad_records))

    with pytest.raises(BarLookaheadAuditError):
        assert_bar_level_lookahead(
            raw,
            cutoffs=[datetime(2026, 1, 5, 9, 36)],
            runner=confirm_bar_entry_runner,
        )


def test_bar_level_audit_injected_zero_delay_exit_is_red() -> None:
    """注入反例：出场零延迟（在越侧 bar 自己成交）→ 延迟对称强断言必红。"""
    raw = _raw_minute_frame()

    def zero_delay_exit_runner(frame: pl.DataFrame, **kwargs: Any):
        kwargs = dict(kwargs, exit_delay_bars=0)
        summary = run_mode_a_backtest(frame, **kwargs)
        return summary

    # runner 自己用 0 延迟产出记录，但审计按默认 1 根检查因果顺序 → 红
    with pytest.raises(BarLookaheadAuditError):
        assert_bar_level_lookahead(
            raw,
            cutoffs=[datetime(2026, 1, 5, 9, 36)],
            runner=zero_delay_exit_runner,
        )


def test_causal_order_assertion_green_and_red() -> None:
    raw = _raw_minute_frame()
    loaded = prepare_loaded_minutes(raw)
    features = build_offline_feature_frame(loaded)
    summary = run_mode_a_backtest(features.frame, notional_cny=1000.0)
    # 正常结果全绿
    assert_intraday_causal_order(features.frame, summary.records, exit_delay_bars=1)

    # 把入场时刻改到确认 bar 自己 → 必须红
    rec = next(r for r in summary.records if r.leg1_ts is not None)
    confirm_ts = datetime.fromisoformat(str(rec.metadata["confirm_ts"]))
    bad = rec.with_fields(leg1_ts=confirm_ts.replace(tzinfo=rec.leg1_ts.tzinfo))
    with pytest.raises(BarLookaheadAuditError):
        assert_intraday_causal_order(features.frame, [bad], exit_delay_bars=1)


def test_bar_audit_entry_registered_in_lookahead_fixture() -> None:
    from app.backtest import lookahead_fixture as lf

    lf.ensure_default_entries_registered()
    assert lf.ENTRY_T_ROUNDS_OFFLINE_BAR in lf.list_entries()
    from datetime import timezone

    raw = _raw_minute_frame()
    cutoff = datetime(2026, 1, 5, 9, 36, tzinfo=timezone(timedelta(hours=8)))
    result = lf.run_truncated_replay(
        lf.ENTRY_T_ROUNDS_OFFLINE_BAR, lf.build_bar_run_config(raw), cutoff
    )
    assert result.records
    assert all(r["trade_date"] == D1 for r in result.records)
