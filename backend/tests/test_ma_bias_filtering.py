"""ma20_bias / ema20_bias 在选股过滤、排序与回测过滤中的按需物化测试。"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import polars as pl

from app.backtest.strategy import StrategyBacktestService, StrategyDependencyResolver
from app.strategy.engine import StrategyDataContext, StrategyDef, StrategyEngine
from app.strategy.scoring import MA_BIAS_FACTORS


def _make_daily_panel() -> pl.DataFrame:
    d0 = date(2026, 1, 5)
    rows = []
    for offset in range(5):
        day = d0 + timedelta(days=offset)
        # 000001.SZ: close=11.0, ma20=10.0 => ma20_bias=+0.10 (命中 > 0.05)
        rows.append({
            "symbol": "000001.SZ",
            "date": day,
            "name": "平安银行",
            "open": 10.8,
            "high": 11.2,
            "low": 10.7,
            "close": 11.0,
            "volume": 1_000_000.0,
            "amount": 1.1e8,
            "change_pct": 0.02,
            "ma20": 10.0,
            "ema20": 10.0,
            "signal_limit_up": False,
            "signal_limit_down": False,
        })
        # 600000.SH: close=9.8, ma20=10.0 => ma20_bias=-0.02 (不命中 > 0.05)
        rows.append({
            "symbol": "600000.SH",
            "date": day,
            "name": "浦发银行",
            "open": 9.9,
            "high": 10.0,
            "low": 9.7,
            "close": 9.8,
            "volume": 1_000_000.0,
            "amount": 9.8e7,
            "change_pct": -0.01,
            "ma20": 10.0,
            "ema20": 10.0,
            "signal_limit_up": False,
            "signal_limit_down": False,
        })
    return pl.DataFrame(rows)


def _write_strategy(directory: Path, filename: str, code: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / filename).write_text(code, encoding="utf-8")


def test_ma_bias_factors_contains_expected_keys() -> None:
    assert {"ma5_bias", "ma10_bias", "ma20_bias", "ma60_bias", "ema20_bias"}.issubset(MA_BIAS_FACTORS)
    assert "vwap_bias" not in MA_BIAS_FACTORS


def test_engine_materializes_ma20_bias_in_filter_fn_without_scoring(tmp_path: Path) -> None:
    strat_dir = tmp_path / "ai"
    _write_strategy(
        strat_dir,
        "ai_bias_filter.py",
        '''
import polars as pl
META = {
    "id": "ai_bias_filter",
    "name": "bias filter",
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 1.0},
    "order_by": "score",
    "descending": True,
}
EXECUTION_BACKEND = "polars_expr"
def filter(df: pl.DataFrame, params: dict) -> pl.Expr:
    return pl.col("ma20_bias") > 0.05
''',
    )
    engine = StrategyEngine(strategy_dirs=[strat_dir])
    panel = _make_daily_panel()
    as_of = panel["date"].max()
    current = panel.filter(pl.col("date") == as_of)

    result = engine.run(
        "ai_bias_filter",
        StrategyDataContext(
            as_of=as_of,
            asset_type="stock",
            timeframe="1d",
            current=current,
            history=panel,
        ),
    )
    assert [r["symbol"] for r in result.rows] == ["000001.SZ"]
    # 仅用于过滤的临时乖离率列不应污染输出行
    assert "ma20_bias" not in result.rows[0]


def test_engine_materializes_ma20_bias_in_filter_history_and_order_by(tmp_path: Path) -> None:
    strat_dir = tmp_path / "ai"
    _write_strategy(
        strat_dir,
        "ai_bias_history.py",
        '''
import polars as pl
META = {
    "id": "ai_bias_history",
    "name": "bias history",
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {},
    "order_by": "ma20_bias",
    "descending": True,
}
EXECUTION_BACKEND = "python_history_legacy"
def filter_history(df: pl.DataFrame, params: dict) -> pl.DataFrame:
    return df.filter(pl.col("ma20_bias") > 0.05)
''',
    )
    engine = StrategyEngine(strategy_dirs=[strat_dir])
    panel = _make_daily_panel()
    as_of = panel["date"].max()
    current = panel.filter(pl.col("date") == as_of)

    result = engine.run(
        "ai_bias_history",
        StrategyDataContext(
            as_of=as_of,
            asset_type="stock",
            timeframe="1d",
            current=current,
            history=panel,
        ),
    )
    assert [r["symbol"] for r in result.rows] == ["000001.SZ"]
    assert abs(result.rows[0]["ma20_bias"] - 0.10) < 1e-9


def test_backtest_dependency_resolver_and_candidate_mask_materialize_ma20_bias() -> None:
    def _filter_fn(df: pl.DataFrame, params: dict) -> pl.Expr:
        return pl.col("ma20_bias") > 0.05

    def _filter_history_fn(df: pl.DataFrame, params: dict) -> pl.DataFrame:
        return df.filter(pl.col("ma20_bias") > 0.05)

    resolver = StrategyDependencyResolver()
    s_expr = StrategyDef(
        meta={"id": "ai_bt_expr", "scoring": {"change_pct": 1.0}},
        basic_filter={},
        entry_signals=[],
        exit_signals=[],
        stop_loss=None,
        trailing_stop=None,
        trailing_take_profit_activate=None,
        trailing_take_profit_drawdown=None,
        max_hold_days=None,
        filter_fn=_filter_fn,
        filter_history_fn=None,
        required_features=frozenset(),
        lookback_days=1,
        source="ai",
        file_path=None,
        execution_backend="polars_expr",
    )
    plan_expr = resolver.resolve(
        s_expr,
        params={},
        basic_filter={},
        entry_signals=[],
        exit_signals=[],
    )
    assert "ma20_bias" in plan_expr.intermediate_columns
    assert "ma20" in plan_expr.indicator_columns
    assert "close" in plan_expr.base_columns

    s_hist = StrategyDef(
        meta={"id": "ai_bt_hist", "scoring": {"change_pct": 1.0}},
        basic_filter={},
        entry_signals=[],
        exit_signals=[],
        stop_loss=None,
        trailing_stop=None,
        trailing_take_profit_activate=None,
        trailing_take_profit_drawdown=None,
        max_hold_days=None,
        filter_fn=None,
        filter_history_fn=_filter_history_fn,
        required_features=frozenset(),
        lookback_days=5,
        source="ai",
        file_path=None,
        execution_backend="python_history_legacy",
    )
    plan_hist = resolver.resolve(
        s_hist,
        params={},
        basic_filter={},
        entry_signals=[],
        exit_signals=[],
    )
    assert "ma20_bias" in plan_hist.intermediate_columns
    assert "ma20" in plan_hist.indicator_columns

    service = StrategyBacktestService(SimpleNamespace(), SimpleNamespace())
    panel = _make_daily_panel()
    assert "ma20_bias" not in panel.columns

    mask_expr = service._build_candidate_filter_mask(panel, s_expr, {})
    assert int(mask_expr.sum()) == 5
    assert panel.filter(mask_expr)["symbol"].unique().to_list() == ["000001.SZ"]

    mask_hist = service._build_candidate_filter_mask(panel, s_hist, {})
    assert int(mask_hist.sum()) == 5
    assert panel.filter(mask_hist)["symbol"].unique().to_list() == ["000001.SZ"]
