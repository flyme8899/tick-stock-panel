"""ma20_bias / ema20_bias 在选股过滤、排序与回测过滤中的按需物化测试。"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import polars as pl

from app.backtest.strategy import StrategyBacktestService, StrategyDependencyResolver
from app.services import trade_marks
from app.strategy.engine import StrategyDataContext, StrategyDef, StrategyEngine
from app.strategy.scoring import MA_BIAS_FACTORS, materialize_available_ma_bias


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


def test_materialize_available_ma_bias_handles_zero_null_and_preserves_existing() -> None:
    frame = pl.DataFrame({
        "symbol": ["000001.SZ", "000002.SZ", "000003.SZ"],
        "date": [date(2026, 1, 5)] * 3,
        "close": [11.0, 10.0, 10.0],
        "ma20": [10.0, 0.0, None],
        "ema20": [10.0, float("nan"), 10.0],
        "ma5_bias": [0.99, 0.99, 0.99],
        "ma5": [10.0, 10.0, 10.0],
    })
    out, added = materialize_available_ma_bias(frame)
    assert "ma20_bias" in added and "ema20_bias" in added
    assert "ma5_bias" not in added  # 已有列不覆盖
    assert out["ma5_bias"].to_list() == [0.99, 0.99, 0.99]
    assert abs(out["ma20_bias"][0] - 0.10) < 1e-9
    assert out["ma20_bias"][1] is None  # 0 均线安全置 null，无除零
    assert out["ma20_bias"][2] is None
    assert out["ema20_bias"][1] is None  # NaN 均线安全置 null


def test_dynamic_ma_bias_column_name_in_engine_backtest_and_trade_marks(tmp_path: Path) -> None:
    strat_dir = tmp_path / "ai"
    _write_strategy(
        strat_dir,
        "ai_dyn_expr.py",
        '''
import polars as pl
META = {
    "id": "ai_dyn_expr",
    "name": "dyn expr",
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 1.0},
    "order_by": "score",
    "descending": True,
}
EXECUTION_BACKEND = "polars_expr"
def filter(df: pl.DataFrame, params: dict) -> pl.Expr:
    col_name = "ma20" + "_bias"
    return pl.col(col_name) > 0.05
''',
    )
    _write_strategy(
        strat_dir,
        "ai_dyn_hist.py",
        '''
import polars as pl
META = {
    "id": "ai_dyn_hist",
    "name": "dyn hist",
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 1.0},
    "order_by": "score",
    "descending": True,
}
EXECUTION_BACKEND = "python_history_legacy"
def filter_history(df: pl.DataFrame, params: dict) -> pl.DataFrame:
    col_name = "ma20" + "_bias"
    return df.filter(pl.col(col_name) > 0.05)
''',
    )

    engine = StrategyEngine(strategy_dirs=[strat_dir])
    panel = _make_daily_panel()
    as_of = panel["date"].max()
    current = panel.filter(pl.col("date") == as_of)
    service = StrategyBacktestService(SimpleNamespace(), engine)

    for sid in ("ai_dyn_expr", "ai_dyn_hist"):
        res = engine.run(
            sid,
            StrategyDataContext(
                as_of=as_of,
                asset_type="stock",
                timeframe="1d",
                current=current,
                history=panel,
            ),
        )
        assert [r["symbol"] for r in res.rows] == ["000001.SZ"]
        assert "ma20_bias" not in res.rows[0]

        defn = engine.get(sid)
        mask = service._build_candidate_filter_mask(panel, defn, {})
        assert int(mask.sum()) == 5

        dates_hit, entry_hit, _, _, _ = trade_marks._python_masks(defn, panel, "000001.SZ", {})
        assert len(dates_hit) == 5
        assert entry_hit == [True] * 5

        dates_miss, entry_miss, _, _, _ = trade_marks._python_masks(defn, panel, "600000.SH", {})
        assert len(dates_miss) == 5
        assert entry_miss == [False] * 5


def test_backtest_loads_ma20_for_history_strategy_with_nonempty_required_features(
    tmp_path: Path, monkeypatch,
) -> None:
    """P3-1 回归：非空 REQUIRED_FEATURES（不含 ma20/ma20_bias）+ filter_history 用 ma20_bias/动态名，
    端到端回测加载列与命中结果须与 engine、trade_marks 一致（非 0 命中）。
    """
    from app.backtest.engine import BacktestEngine
    from app.backtest.strategy import StrategyBacktestConfig

    strat_dir = tmp_path / "ai"
    _write_strategy(
        strat_dir,
        "ai_req_vol_dyn_bias.py",
        '''
import polars as pl
META = {
    "id": "ai_req_vol_dyn_bias",
    "name": "req vol dyn bias",
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 1.0},
    "order_by": "score",
    "descending": True,
}
EXECUTION_BACKEND = "python_history_legacy"
REQUIRED_FEATURES = {"volume"}
def filter_history(df: pl.DataFrame, params: dict) -> pl.DataFrame:
    col = "ma20" + "_bias"
    return df.filter((pl.col("volume") > 0) & (pl.col(col) > 0.05) & (pl.col("ma20_bias") > 0.05))
''',
    )
    engine = StrategyEngine(strategy_dirs=[strat_dir])
    defn = engine.get("ai_req_vol_dyn_bias")

    # 1) 依赖解析：非空 REQUIRED_FEATURES 不触发全量回退，但仍加载 ma20 等基础均线列
    plan = StrategyDependencyResolver().resolve(
        defn,
        params={},
        basic_filter={"enabled": False},
        entry_signals=[],
        exit_signals=[],
    )
    assert plan.full_feature_fallback is False
    assert "ma20" in plan.indicator_columns
    assert "close" in plan.base_columns
    assert "ma20_bias" in plan.intermediate_columns

    # 2) 端到端构造 35 日行情（前 25 日平盘 10.0，后 10 日 000001.SZ 拉升至 12.0 使 ma20_bias > 0.05）
    start = date(2025, 1, 2)
    dates = [start + timedelta(days=i) for i in range(35)]
    rows = []
    for i, day in enumerate(dates):
        px_hit = 10.0 if i < 25 else 12.0
        rows.append({
            "symbol": "000001.SZ", "date": day,
            "open": px_hit, "high": px_hit, "low": px_hit, "close": px_hit,
            "raw_close": px_hit, "raw_high": px_hit, "raw_low": px_hit,
            "volume": 1_000_000.0, "amount": px_hit * 1_000_000.0,
            "change_pct": 0.02 if i >= 25 else 0.0,
        })
        rows.append({
            "symbol": "600000.SH", "date": day,
            "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0,
            "raw_close": 10.0, "raw_high": 10.0, "raw_low": 10.0,
            "volume": 1_000_000.0, "amount": 10_000_000.0,
            "change_pct": 0.0,
        })
    raw_panel = pl.DataFrame(rows)
    monkeypatch.setattr(
        "app.backtest.engine.pl.scan_parquet",
        lambda *_a, **_k: raw_panel.lazy(),
    )
    instruments = pl.DataFrame({
        "symbol": ["000001.SZ", "600000.SH"],
        "name": ["平安银行", "浦发银行"],
        "limit_up": [20.0, 20.0],
        "limit_down": [5.0, 5.0],
    })
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        get_enriched_range=lambda *_a, **_k: None,
        get_instruments_asset=lambda _at: instruments,
        get_historical_shares=lambda: pl.DataFrame(),
    )

    bt_engine = BacktestEngine(repo)
    loaded = bt_engine.load_panel_for_backtest(
        ["000001.SZ", "600000.SH"], start, dates[-1], plan, asset_type="stock",
    )
    assert "ma20" in loaded.columns

    # 回测候选掩码、选股引擎、图表 trade_marks 三路一致性核对
    service = StrategyBacktestService(bt_engine, engine)
    mask = service._build_candidate_filter_mask(loaded, defn, {})
    bt_hit_days = sorted(loaded.filter(mask).filter(pl.col("symbol") == "000001.SZ")["date"].to_list())
    assert len(bt_hit_days) > 0
    assert loaded.filter(mask).filter(pl.col("symbol") == "600000.SH").is_empty()

    as_of = bt_hit_days[0]
    eng_res = engine.run(
        "ai_req_vol_dyn_bias",
        StrategyDataContext(
            as_of=as_of,
            asset_type="stock",
            timeframe="1d",
            current=loaded.filter(pl.col("date") == as_of),
            history=loaded,
        ),
        overrides={"basic_filter": {"enabled": False}},
    )
    assert [r["symbol"] for r in eng_res.rows] == ["000001.SZ"]

    tm_dates, tm_entry, _, _, _ = trade_marks._python_masks(defn, loaded, "000001.SZ", {})
    tm_hit_days = [d for d, hit in zip(tm_dates, tm_entry, strict=True) if hit]
    assert tm_hit_days == [d.isoformat() for d in bt_hit_days]

    # 端到端 StrategyBacktestService.run 非 0 候选与非空结果
    bt_res = service.run(
        StrategyBacktestConfig(
            strategy_id="ai_req_vol_dyn_bias",
            symbols=["000001.SZ", "600000.SH"],
            start=dates[24],
            end=dates[-1],
            overrides={"basic_filter": {"enabled": False}},
        )
    )
    assert bt_res.error is None, bt_res.error
    assert bt_res.stats["n_trades"] >= 1


def test_filter_fn_checking_df_columns_for_ma20_bias_is_resolved() -> None:
    def _cond_filter(df: pl.DataFrame, params: dict) -> pl.Expr:
        if "ma20_bias" in df.columns and "amount" in df.columns:
            return (pl.col("ma20_bias") > 0.05) & (pl.col("amount") > 1e7)
        return pl.lit(False)

    s = StrategyDef(
        meta={"id": "ai_cond_bias", "scoring": {"change_pct": 1.0}},
        basic_filter={},
        entry_signals=[],
        exit_signals=[],
        stop_loss=None,
        trailing_stop=None,
        trailing_take_profit_activate=None,
        trailing_take_profit_drawdown=None,
        max_hold_days=None,
        filter_fn=_cond_filter,
        filter_history_fn=None,
        required_features=frozenset(),
        lookback_days=1,
        source="ai",
        file_path=None,
        execution_backend="polars_expr",
    )
    plan = StrategyDependencyResolver().resolve(
        s,
        params={},
        basic_filter={},
        entry_signals=[],
        exit_signals=[],
    )
    assert "ma20_bias" in plan.intermediate_columns
    assert "ma20" in plan.indicator_columns
    assert "amount" in plan.base_columns


def test_filter_fn_exception_fallback_keeps_ma_bias_dependencies() -> None:
    def _failing_probe_filter(df: pl.DataFrame, params: dict) -> pl.Expr:
        if df.is_empty():
            raise RuntimeError("probe frame is empty")
        return pl.col("ma20_bias") > 0.05

    s = StrategyDef(
        meta={"id": "ai_err_probe", "scoring": {"change_pct": 1.0}},
        basic_filter={},
        entry_signals=[],
        exit_signals=[],
        stop_loss=None,
        trailing_stop=None,
        trailing_take_profit_activate=None,
        trailing_take_profit_drawdown=None,
        max_hold_days=None,
        filter_fn=_failing_probe_filter,
        filter_history_fn=None,
        required_features=frozenset({"volume"}),
        lookback_days=1,
        source="ai",
        file_path=None,
        execution_backend="polars_expr",
    )
    plan = StrategyDependencyResolver().resolve(
        s,
        params={},
        basic_filter={},
        entry_signals=[],
        exit_signals=[],
    )
    assert "ma20_bias" in plan.intermediate_columns
    assert "ma20" in plan.indicator_columns
