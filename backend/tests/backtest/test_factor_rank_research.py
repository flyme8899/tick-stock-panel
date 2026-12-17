from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import polars as pl
import pytest
from fastapi import HTTPException

from app.api import screener as screener_api
from app.api import strategy as strategy_api
from app.backtest.engine import BacktestEngine
from app.backtest.matrix import (
    build_market_data_matrix,
    validate_signal_matrix,
)
from app.backtest.optimizer import expand_param_grid
from app.backtest.strategy import (
    StrategyBacktestConfig,
    StrategyBacktestService,
    StrategyDependencyResolver,
)
from app.strategy.engine import StrategyEngine

STRATEGY_PATH = (
    Path(__file__).resolve().parents[2]
    / "app"
    / "strategy"
    / "builtin"
    / "factor_rank_research.py"
)


def _market():
    panel = pl.DataFrame({
        "symbol": ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ"] * 2,
        "date": [date(2024, 1, 2)] * 4 + [date(2024, 1, 3)] * 4,
        "open": [10.0] * 8,
        "high": [10.5] * 8,
        "low": [9.5] * 8,
        "close": [10.0] * 8,
        "volume": [1_000.0] * 8,
        "amount": [1.0, 2.0, 3.0, 4.0, 4.0, 3.0, 2.0, 1.0],
        "turnover_rate": [4.0, 3.0, 2.0, 1.0, 1.0, 2.0, 3.0, 4.0],
    })
    return build_market_data_matrix(
        panel,
        field_columns={"amount", "turnover_rate"},
    )


def test_strategy_loads_as_builtin_matrix_native_and_grid_params_validate():
    strategy = StrategyEngine._load_file(STRATEGY_PATH)

    assert strategy.meta["id"] == "factor_rank_research"
    assert strategy.meta["research_only"] is True
    assert strategy.execution_backend == "matrix_native"
    assert strategy.matrix_strategy is not None
    assert strategy.meta["scoring"] == {}
    combos = expand_param_grid(
        strategy.meta["params"],
        {
            "entry_score": [50.0, 75.0],
            "exit_score": [20.0],
            "top_rank": [1, 2],
        },
    )
    assert len(combos) == 4
    assert strategy.matrix_strategy.required_warmup_bars({}) == 60
    assert {"amount", "turnover_rate", "close"}.issubset(
        strategy.matrix_strategy.required_fields()
    )


def test_research_template_is_hidden_from_ordinary_strategy_apis(tmp_path):
    engine = StrategyEngine(strategy_dirs=[STRATEGY_PATH.parent])
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(strategy_engine=engine, repo=repo))
    )

    screener_payload = screener_api.strategies(request)
    strategy_payload = strategy_api.list_strategies(request)

    assert engine.has("factor_rank_research")
    assert "factor_rank_research" in {
        item["id"] for item in engine.list_strategies(include_research=True)
    }
    assert "factor_rank_research" not in {
        item["id"] for item in screener_payload["presets"]
    }
    assert "factor_rank_research" not in {
        item["id"] for item in strategy_payload["strategies"]
    }

    with pytest.raises(HTTPException) as screener_error:
        screener_api.run_preset(
            screener_api.PresetRequest(
                strategy_id="factor_rank_research",
                as_of=date(2024, 1, 2),
            ),
            request,
        )
    assert screener_error.value.status_code == 404

    with pytest.raises(HTTPException) as strategy_error:
        strategy_api.run_strategy(
            strategy_api.RunRequest(
                strategy_id="factor_rank_research",
                as_of=date(2024, 1, 2),
            ),
            request,
        )
    assert strategy_error.value.status_code == 404


def test_dependency_resolver_includes_parameter_scoring_fields():
    strategy = StrategyEngine._load_file(STRATEGY_PATH)

    plan = StrategyDependencyResolver().resolve(
        strategy,
        params={"scoring": {"amount": 1.0, "ma20_bias": 1.0}},
        basic_filter={"enabled": False},
        entry_signals=strategy.entry_signals,
        exit_signals=strategy.exit_signals,
    )

    assert {"amount", "close"}.issubset(plan.base_columns)
    assert plan.indicator_columns == frozenset()
    assert {"amount", "close"}.issubset(plan.matrix_columns)


def test_strategy_uses_controlled_scoring_directions_thresholds_and_top_rank():
    strategy = StrategyEngine._load_file(STRATEGY_PATH).matrix_strategy
    market = _market()

    signals = strategy.compute_signals(
        market,
        {
            "scoring": {"amount": 1.0, "turnover_rate": 1.0},
            "directions": {"amount": "high", "turnover_rate": "low"},
            "entry_score": 60.0,
            "exit_score": 25.0,
            "top_rank": 1,
        },
    )

    validate_signal_matrix(signals, market.shape)
    assert signals.entry.sum(axis=1).tolist() == [1, 1]
    assert signals.entry.tolist() == [[0, 0, 0, 1], [1, 0, 0, 0]]
    assert signals.exit.tolist() == [[1, 0, 0, 0], [0, 0, 0, 1]]
    assert signals.entry_signal_ids == ("signal_factor_rank_entry",)
    assert signals.exit_signal_ids == ("signal_factor_rank_exit",)
    assert not signals.score.flags.writeable


def test_strategy_direction_changes_score_without_dynamic_formula_execution():
    strategy = StrategyEngine._load_file(STRATEGY_PATH).matrix_strategy
    market = _market()

    high = strategy.compute_signals(
        market,
        {
            "scoring": {"amount": 1.0},
            "directions": {"amount": "high"},
            "entry_score": 0.0,
            "exit_score": 0.0,
            "top_rank": 4,
        },
    )
    low = strategy.compute_signals(
        market,
        {
            "scoring": {"amount": 1.0},
            "directions": {"amount": "low"},
            "entry_score": 0.0,
            "exit_score": 0.0,
            "top_rank": 4,
        },
    )

    np.testing.assert_allclose(high.score + low.score, 100.0)
    with pytest.raises(ValueError, match="unsupported matrix feature"):
        strategy.compute_signals(
            market,
            {
                "scoring": {"__import__('os').system('bad')": 1.0},
                "entry_score": 50.0,
                "exit_score": 20.0,
                "top_rank": 1,
            },
        )


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"scoring": {}}, "non-empty scoring"),
        (
            {"scoring": {f"factor_{index}": 1.0 for index in range(5)}},
            "at most 4 factors",
        ),
        (
            {
                "scoring": {"amount": 1.0},
                "directions": {"turnover_rate": "low"},
            },
            "absent from scoring",
        ),
        (
            {
                "scoring": {"amount": 1.0},
                "entry_score": 20.0,
                "exit_score": 30.0,
            },
            "exit_score must not exceed",
        ),
    ],
)
def test_strategy_rejects_uncontrolled_or_invalid_research_params(params, message):
    strategy = StrategyEngine._load_file(STRATEGY_PATH).matrix_strategy

    with pytest.raises(ValueError, match=message):
        strategy.compute_signals(_market(), params)


def test_exit_on_score_drop_false_blanks_exit_signal_and_keeps_entry_score():
    """关闭跌出阈值卖出: exit 全 False, entry/score 与默认完全一致。"""
    strategy = StrategyEngine._load_file(STRATEGY_PATH).matrix_strategy
    market = _market()
    params = {
        "scoring": {"amount": 1.0, "turnover_rate": 1.0},
        "directions": {"amount": "high", "turnover_rate": "low"},
        "entry_score": 60.0,
        "exit_score": 25.0,
        "top_rank": 1,
    }
    default = strategy.compute_signals(market, dict(params))
    disabled = strategy.compute_signals(
        market, {**params, "exit_on_score_drop": False}
    )

    validate_signal_matrix(disabled, market.shape)
    assert disabled.exit.sum() == 0
    assert not disabled.exit.any()
    assert disabled.exit.shape == default.exit.shape
    np.testing.assert_array_equal(disabled.entry, default.entry)
    np.testing.assert_array_equal(disabled.score, default.score)
    # 默认 (True) 行为不变: 跌出阈值仍然卖出。
    assert default.exit.sum() == 2


def test_exit_on_score_drop_accepts_string_false():
    """直接 run 路径不经 backtest 的 bool 归一: 字符串 "false" 也必须视为关闭。"""
    strategy = StrategyEngine._load_file(STRATEGY_PATH).matrix_strategy
    signals = strategy.compute_signals(
        _market(),
        {
            "scoring": {"amount": 1.0, "turnover_rate": 1.0},
            "directions": {"amount": "high", "turnover_rate": "low"},
            "entry_score": 60.0,
            "exit_score": 25.0,
            "top_rank": 1,
            "exit_on_score_drop": "false",
        },
    )
    validate_signal_matrix(signals, _market().shape)
    assert signals.exit.sum() == 0


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (True, True),
        (False, False),
        ("true", True),
        ("TRUE", True),
        ("false", False),
        (" false ", False),
        ("", False),
        ("1", False),
        ("yes", False),
        ("on", False),
        ("0", False),
        ("no", False),
        ("off", False),
        ("unknown", False),
        (None, True),
        (0, True),
        (0.0, True),
        (1, True),
    ],
)
def test_bool_param_matches_backtest_normalize_params(raw, expected):
    """直接 run 与 backtest 两条路径对 bool 参数的归一逐输入一致。"""
    from app.strategy.builtin.factor_rank_research import _bool_param

    strategy = StrategyEngine._load_file(STRATEGY_PATH)
    normalized = StrategyBacktestService._normalize_params(
        {"exit_on_score_drop": raw}, strategy
    )
    assert normalized["exit_on_score_drop"] is expected
    assert _bool_param(raw, default=True) is expected

    market = _market()
    common = {
        "scoring": {"amount": 1.0, "turnover_rate": 1.0},
        "directions": {"amount": "high", "turnover_rate": "low"},
        "entry_score": 60.0,
        "exit_score": 25.0,
        "top_rank": 1,
    }
    direct = strategy.matrix_strategy.compute_signals(
        market, {**common, "exit_on_score_drop": raw}
    )
    via_backtest = strategy.matrix_strategy.compute_signals(
        market, {**common, "exit_on_score_drop": normalized["exit_on_score_drop"]}
    )
    np.testing.assert_array_equal(direct.exit, via_backtest.exit)
    assert bool(direct.exit.any()) is expected


def test_meta_declares_exit_on_score_drop_bool_param_default_true():
    meta = StrategyEngine._load_file(STRATEGY_PATH).meta

    assert {
        "id": "exit_on_score_drop",
        "label": "跌出阈值即卖出",
        "type": "bool",
        "default": True,
    } in meta["params"]
    # STOP_LOSS 保持模块常量, 不升格为策略 param (不波及 engine 全局协议)。
    assert "stop_loss" not in {param["id"] for param in meta["params"]}
    assert "exit_on_score_drop=False" in meta["description"]
    assert "严禁传 0" in meta["description"]
    assert "导出失败；" in meta["validation_note"]
    assert "止损" in meta["validation_note"]
    assert "跌出阈值" in meta["validation_note"]
    assert "研究回测" in meta["validation_note"]
    assert "exit_on_score_drop" not in meta["validation_note"]
    assert "overrides" not in meta["validation_note"]


class _RepoStub:
    def get_index_daily(self, *args, **kwargs) -> pl.DataFrame:
        return pl.DataFrame()


def _research_backtest_panel() -> pl.DataFrame:
    """两标的: A 始终高 amount 入选, 入选后第 2 天跌破 8% 止损线。"""
    days = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4), date(2024, 1, 8)]
    rows = []
    for index, day in enumerate(days):
        a_close = 10.0 if index < 2 else 8.0
        rows.append({
            "symbol": "000001.SZ", "name": "A", "date": day,
            "open": a_close, "high": a_close, "low": a_close, "close": a_close,
            "raw_close": a_close, "raw_high": a_close, "raw_low": a_close,
            "volume": 1000.0, "amount": 200.0, "turnover_rate": 4.0,
        })
        rows.append({
            "symbol": "000002.SZ", "name": "B", "date": day,
            "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0,
            "raw_close": 10.0, "raw_high": 10.0, "raw_low": 10.0,
            "volume": 1000.0, "amount": 100.0, "turnover_rate": 4.0,
        })
    return pl.DataFrame(rows).sort(["symbol", "date"])


def _run_research_backtest(overrides: dict):
    panel = _research_backtest_panel()
    bt_engine = BacktestEngine(_RepoStub())

    def _load_mdm(self, symbols, start, end, feature_plan, asset_type="stock", **kw):
        df = panel.filter((pl.col("date") >= start) & (pl.col("date") <= end))
        if symbols:
            df = df.filter(pl.col("symbol").is_in(symbols))
        columns = sorted(set(feature_plan.base_columns) & set(df.columns))
        return build_market_data_matrix(
            df.select(columns), field_columns=feature_plan.matrix_columns
        )

    bt_engine.load_market_data_matrix_for_backtest = _load_mdm.__get__(bt_engine)
    service = StrategyBacktestService(
        bt_engine, StrategyEngine(strategy_dirs=[STRATEGY_PATH.parent])
    )
    result = service.run(StrategyBacktestConfig(
        strategy_id="factor_rank_research",
        symbols=None,
        start=date(2024, 1, 2),
        end=date(2024, 1, 8),
        params={"scoring": {"amount": 1.0}, "exit_on_score_drop": False},
        overrides={
            "basic_filter": {"enabled": False},
            **overrides,
        },
        matching="close_t",
        fees_pct=0,
        commission_pct=None,
        stamp_tax_pct=None,
        slippage_bps=0,
    ))
    return result


def test_backtest_stop_loss_none_disables_stop_loss_exit():
    """overrides={"stop_loss": None} → 端到端回测不产生 stop_loss 出场原因。"""
    result = _run_research_backtest({"stop_loss": None})

    assert result.error is None, f"回测失败: {result.error}"
    assert result.trades, "应产出交易"
    assert all(trade["exit_reason"] != "stop_loss" for trade in result.trades)
    assert all(trade["exit_reason"] != "signal" for trade in result.trades)


def test_backtest_stop_loss_zero_still_triggers_exit():
    """反例契约: stop_loss=0 不是关闭止损, 而是「pnl <= 0 立即出场」。"""
    result = _run_research_backtest({"stop_loss": 0})

    assert result.error is None, f"回测失败: {result.error}"
    assert any(trade["exit_reason"] == "stop_loss" for trade in result.trades)
