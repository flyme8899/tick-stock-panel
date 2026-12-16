"""20261216upstream 单项移植 T1–T7 回归测试（离线、无网络）。

T1 分钟回放触发时间时区；T2 模拟盘非盘中按最近收盘价估值；
T4 策略排序 None/NaN 最后与矩阵升序不二次反转；T5 历史股本严格公告日；
T6 换手率缺失时保留原值；T7 扶摇单日 dump 缺失标的补查。
T3 前端成交额格式化见 frontend/src/components 测试。
"""
from __future__ import annotations

import logging
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.paper import router as paper_router
from app.backtest.minute_replay import _trigger_hhmm
from app.indicators import pipeline
from app.market_time import CN_TZ
from app.share_capital import apply_historical_float_shares
from app.strategy import paper
from app.strategy.engine import (
    StrategyDataContext,
    StrategyEngine,
    _matrix_rank_key,
    _sort_result_frame,
)


# ── T1: 分钟回放触发时间 ──────────────────────────────────────────────
@pytest.mark.parametrize(
    "value,want",
    [
        (datetime(2026, 7, 1, 9, 35), "09:35"),       # 北京墙钟 naive，不能 +8h
        (datetime(2026, 7, 1, 14, 57), "14:57"),
        (datetime(2026, 7, 1, 11, 30), "11:30"),
        (datetime(2026, 7, 1, 1, 35), "09:35"),       # 旧版 naive-UTC 兼容
        (datetime(2026, 7, 1, 1, 35, tzinfo=UTC), "09:35"),
        (datetime(2026, 7, 1, 9, 35, tzinfo=CN_TZ), "09:35"),
        ("2026-07-01 09:35:00", "09:35"),
        (None, ""),
    ],
)
def test_trigger_hhmm_keeps_beijing_wallclock_and_legacy_naive_utc(value, want: str) -> None:
    assert _trigger_hhmm(value) == want


# ── T2: 模拟盘非盘中按最近收盘价估值 ──────────────────────────────────
def _write_daily_kline(data_dir: Path, symbol: str, day: date, close: float) -> None:
    part = data_dir / "kline_daily" / f"date={day.isoformat()}" / "part.parquet"
    part.parent.mkdir(parents=True, exist_ok=True)
    df = pl.DataFrame({
        "symbol": [symbol],
        "date": [day],
        "open": [close],
        "high": [close],
        "low": [close],
        "close": [close],
        "volume": [1000.0],
        "amount": [close * 1000.0 * 100],
    })
    if part.exists():
        df = pl.concat([pl.read_parquet(part), df], how="vertical_relaxed")
    df.write_parquet(part)


def _paper_client(data_dir: Path, *, quote_service=None) -> TestClient:
    app = FastAPI()
    app.include_router(paper_router)
    app.state.repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=data_dir),
        resolve_asset_type=lambda _: "stock",
    )
    app.state.quote_service = quote_service
    return TestClient(app)


def _setup_paper_position(data_dir: Path, *, symbol: str = "600519.SH", qty: int = 500) -> tuple[date, date]:
    day_buy = date(2026, 11, 20)
    day_end = date(2026, 11, 25)
    _write_daily_kline(data_dir, symbol, day_buy, 100.0)
    _write_daily_kline(data_dir, symbol, day_end, 125.0)
    paper.create_account(
        data_dir, initial_cash=100_000.0, account_id="acc1", name="测试账户",
        commission_pct=0.0, stamp_tax_pct=0.0, slippage_bps=0.0,
    )
    order, err = paper.create_order(
        data_dir, symbol, "buy", account_id="acc1", qty=qty, order_type="close", ref_price=100.0,
    )
    assert err is None and order is not None
    paper.settle_day(data_dir, day_buy.isoformat(), account_id="acc1")
    return day_buy, day_end


def test_paper_valuation_uses_latest_close_when_no_intraday_snapshot(tmp_path: Path) -> None:
    _, day_end = _setup_paper_position(tmp_path)
    nav = paper.daily_nav(tmp_path, day_end.isoformat(), account_id="acc1")
    assert nav is not None

    client = _paper_client(tmp_path)
    ov = client.get("/api/paper/overview?account=acc1").json()
    assert ov["estimating"] is False
    assert ov["total"] == pytest.approx(nav["nav"])
    assert ov["holdings"][0]["last_price"] == pytest.approx(125.0)
    assert ov["holdings"][0]["pnl"] == pytest.approx(12_495.0)

    pos = client.get("/api/paper/positions?account=acc1").json()
    assert pos["holdings"][0]["last_price"] == pytest.approx(125.0)

    cmp_rows = client.get("/api/paper/compare").json()["accounts"]
    assert len(cmp_rows) == 1
    assert cmp_rows[0]["total"] == pytest.approx(nav["nav"])
    assert cmp_rows[0]["pnl_pct"] == pytest.approx(12.5)
    assert not any(key.startswith("live_") for key in cmp_rows[0])


def test_paper_overview_uses_intraday_snapshot_and_falls_back_to_close_for_missing_symbol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    day_buy, day_end = _setup_paper_position(tmp_path, symbol="600519.SH", qty=500)
    # 同账户第二只标的，快照里不出现 → 应回退最近收盘价（20），不能回退成本价（10）
    _write_daily_kline(tmp_path, "000001.SZ", day_buy, 10.0)
    _write_daily_kline(tmp_path, "000001.SZ", day_end, 20.0)
    order, err = paper.create_order(
        tmp_path, "000001.SZ", "buy", account_id="acc1", qty=1_000,
        order_type="close", ref_price=10.0,
    )
    assert err is None and order is not None
    paper.settle_day(tmp_path, day_buy.isoformat(), account_id="acc1")

    monkeypatch.setattr(paper, "cn_today", lambda: day_end)
    monkeypatch.setattr("app.market_time.cn_today", lambda: day_end)
    snapshot = pl.DataFrame({"symbol": ["600519.SH"], "raw_close": [130.0]})
    qs = SimpleNamespace(get_enriched_today=lambda: (snapshot, day_end))
    client = _paper_client(tmp_path, quote_service=qs)

    ov = client.get("/api/paper/overview?account=acc1").json()
    assert ov["estimating"] is True
    by_symbol = {h["symbol"]: h for h in ov["holdings"]}
    assert by_symbol["600519.SH"]["last_price"] == pytest.approx(130.0)
    assert by_symbol["000001.SZ"]["last_price"] == pytest.approx(20.0)
    expected_total = ov["cash"] + 500 * 130.0 + 1_000 * 20.0
    assert ov["total"] == pytest.approx(expected_total)


def test_paper_overview_default_estimating_flag_keeps_old_meaning(tmp_path: Path) -> None:
    _setup_paper_position(tmp_path)
    with_price = paper.overview(tmp_path, {"600519.SH": 130.0}, account_id="acc1")
    assert with_price["estimating"] is True
    without_price = paper.overview(tmp_path, account_id="acc1")
    assert without_price["estimating"] is False


def test_latest_close_prices_distinguishes_etf_and_ignores_nonpositive(tmp_path: Path) -> None:
    day1, day2 = date(2026, 11, 20), date(2026, 11, 25)
    _write_daily_kline(tmp_path, "000001.SZ", day1, 10.0)
    _write_daily_kline(tmp_path, "000001.SZ", day2, 0.0)  # 最新收盘非正 → 忽略该标的
    _write_daily_kline(tmp_path, "600519.SH", day2, 125.0)
    etf_dir = tmp_path / "kline_etf_daily" / f"date={day2.isoformat()}"
    etf_dir.mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["510300.SH"], "date": [day2], "close": [2.5],
    }).write_parquet(etf_dir / "part.parquet")

    out = paper.latest_close_prices(
        tmp_path,
        [("000001.SZ", "stock"), ("600519.SH", "stock"), ("510300.SH", "etf"), ("MISSING", "stock")],
    )
    assert out == {"600519.SH": 125.0, "510300.SH": 2.5}


# ── T4: 策略排序 None/NaN 最后 + 矩阵升序不二次反转 ──────────────────
def _polars_strategy_code(strategy_id: str, *, order_by: str, descending: bool, limit: int = 2) -> str:
    return f'''import polars as pl
META = {{
    "id": "{strategy_id}",
    "name": "{strategy_id}",
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "order_by": "{order_by}",
    "descending": {descending!r},
    "limit": {limit},
}}
EXECUTION_BACKEND = "polars_expr"
def filter(df, params):
    return pl.lit(True)
'''


@pytest.mark.parametrize("descending", [True, False])
def test_polars_strategy_sorting_puts_none_and_nan_last(
    tmp_path: Path, descending: bool,
) -> None:
    strategy_id = "s_null_desc" if descending else "s_null_asc"
    strat_dir = tmp_path / "strats"
    strat_dir.mkdir()
    (strat_dir / f"{strategy_id}.py").write_text(
        _polars_strategy_code(strategy_id, order_by="custom_metric", descending=descending),
        encoding="utf-8",
    )
    engine = StrategyEngine(strategy_dirs=[strat_dir])
    current = pl.DataFrame({
        "symbol": ["A", "B", "C", "D", "E"],
        "close": [10.0] * 5,
        "volume": [1_000_000] * 5,
        "amount": [5e8] * 5,
        "custom_metric": [None, 80.0, 95.0, float("nan"), float("inf")],
    })
    ctx = StrategyDataContext(asset_type="stock", timeframe="1d", as_of=date(2026, 1, 5), current=current)
    res = engine.run(strategy_id, ctx, overrides={"basic_filter": {"enabled": False}})
    # 降序: 95, 80；升序: 80, 95；None/NaN/Inf 永远最后（limit 不先被空值占掉）
    assert [r["symbol"] for r in res.rows] == (["C", "B"] if descending else ["B", "C"])


def test_polars_strategy_integer_order_by_column_still_sorts(tmp_path: Path) -> None:
    strat_dir = tmp_path / "strats"
    strat_dir.mkdir()
    (strat_dir / "s_int.py").write_text(
        _polars_strategy_code("s_int", order_by="volume", descending=True, limit=2),
        encoding="utf-8",
    )
    engine = StrategyEngine(strategy_dirs=[strat_dir])
    current = pl.DataFrame({
        "symbol": ["A", "B", "C"],
        "close": [10.0] * 3,
        "volume": [10, 30, 20],
        "amount": [5e8] * 3,
    })
    ctx = StrategyDataContext(asset_type="stock", timeframe="1d", as_of=date(2026, 1, 5), current=current)
    res = engine.run("s_int", ctx, overrides={"basic_filter": {"enabled": False}})
    assert [r["symbol"] for r in res.rows] == ["B", "C"]


@pytest.mark.parametrize("descending", [True, False])
def test_sort_result_frame_puts_none_nan_and_inf_last(descending: bool) -> None:
    df = pl.DataFrame({
        "symbol": ["NONE", "NAN", "LOW", "HIGH", "INF", "NINF"],
        "metric": [None, float("nan"), 1.0, 9.0, float("inf"), float("-inf")],
    })
    sorted_df = _sort_result_frame(df, "metric", descending=descending)
    first_two = sorted_df["symbol"].to_list()[:2]
    assert first_two == (["HIGH", "LOW"] if descending else ["LOW", "HIGH"])
    assert set(sorted_df["symbol"].to_list()[2:]) == {"NONE", "NAN", "INF", "NINF"}
    # 非浮点 order_by 列不得调用 fill_nan 触发 Polars 类型错误
    ints = pl.DataFrame({"symbol": ["A", "B", "C"], "metric": [None, 3, 5]})
    assert _sort_result_frame(ints, "metric", descending=descending)["symbol"].to_list()[0] == (
        "C" if descending else "B"
    )


def test_matrix_strategy_ascending_order_not_double_reversed(tmp_path: Path) -> None:
    strat_dir = tmp_path / "strats"
    strat_dir.mkdir()
    (strat_dir / "s_asc.py").write_text(
        '''import numpy as np
from app.backtest.matrix import MarketDataMatrix, SignalMatrix, make_signal_matrix

META = {
    "id": "s_asc",
    "name": "s_asc",
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "order_by": "close",
    "descending": False,
    "limit": 2,
}
EXECUTION_BACKEND = "matrix_native"

class _AscMatrixStrategy:
    def required_fields(self) -> frozenset[str]:
        return frozenset()

    def required_warmup_bars(self, params: dict) -> int:
        return 0

    def compute_signals(self, market: MarketDataMatrix, params: dict) -> SignalMatrix:
        entry = np.ones(market.shape, dtype=np.uint8)
        return make_signal_matrix(market.shape, entry=entry)

MATRIX_STRATEGY = _AscMatrixStrategy()
''',
        encoding="utf-8",
    )
    engine = StrategyEngine(strategy_dirs=[strat_dir])
    day = date(2026, 1, 5)
    history = pl.DataFrame({
        "symbol": ["LOW", "MID", "HIGH"],
        "date": [day, day, day],
        "open": [5.0, 15.0, 30.0],
        "high": [5.5, 15.5, 30.5],
        "low": [4.5, 14.5, 29.5],
        "close": [5.0, 15.0, 30.0],
        "volume": [1e6, 1e6, 1e6],
        "amount": [5e8, 5e8, 5e8],
        "name": ["低价", "中价", "高价"],
    })
    ctx = StrategyDataContext(
        asset_type="stock", timeframe="1d", as_of=day, current=history, history=history,
    )
    res = engine.run("s_asc", ctx, overrides={"basic_filter": {"enabled": False}})
    assert [r["symbol"] for r in res.rows] == ["LOW", "MID"]


def test_matrix_rank_key_places_non_finite_after_finite_descending() -> None:
    scores = [float("nan"), 5.0, 9.0, float("inf"), float("-inf")]
    ordered = sorted(scores, key=_matrix_rank_key, reverse=True)
    assert ordered[:2] == [9.0, 5.0]
    assert all(not np.isfinite(v) for v in ordered[2:])


# ── T5: 历史股本严格按公告日 ─────────────────────────────────────────
def test_apply_historical_float_shares_requires_announce_date() -> None:
    rows = pl.DataFrame({
        "symbol": ["000001.SZ", "000001.SZ"],
        "date": [date(2025, 2, 10), date(2025, 5, 10)],
        "float_shares": [100.0, 100.0],
    })
    shares_no_col = pl.DataFrame({
        "symbol": ["000001.SZ", "000001.SZ"],
        "period_end": ["2024-12-31", "2025-03-31"],
        "float_shares": [200.0, 300.0],
    })
    out_no_col = apply_historical_float_shares(rows, shares_no_col, today=date(2026, 1, 1))
    assert out_no_col["float_shares"].to_list() == [100.0, 100.0]

    shares_missing_ann = pl.DataFrame({
        "symbol": ["000001.SZ", "000001.SZ"],
        "period_end": ["2024-12-31", "2025-03-31"],
        "announce_date": [None, "2025-04-28"],
        "float_shares": [200.0, 300.0],
    })
    out = apply_historical_float_shares(rows, shares_missing_ann, today=date(2026, 1, 1))
    # 2025-02-10 不能套用年报 period_end(2024-12-31) 的 200 股；2025-05-10 可用 2025-04-28 公告的 300 股
    assert out["float_shares"].to_list() == [100.0, 300.0]


def test_missing_announce_date_warns_once(monkeypatch, caplog) -> None:
    """PR #285 复核遗留：缺 announce_date 列时补一次性告警，行为仍保持 fail-closed。"""
    from app import share_capital

    monkeypatch.setattr(share_capital, "_warned_missing_announce_date", False)
    rows = pl.DataFrame({
        "symbol": ["000001.SZ", "000001.SZ"],
        "date": [date(2025, 2, 10), date(2025, 5, 10)],
        "float_shares": [100.0, 100.0],
    })
    shares_no_col = pl.DataFrame({
        "symbol": ["000001.SZ", "000001.SZ"],
        "period_end": ["2024-12-31", "2025-03-31"],
        "float_shares": [200.0, 300.0],
    })

    with caplog.at_level(logging.WARNING, logger=share_capital.__name__):
        out_first = apply_historical_float_shares(rows, shares_no_col, today=date(2026, 1, 1))
        out_second = apply_historical_float_shares(rows, shares_no_col, today=date(2026, 1, 1))

    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
        and "announce_date" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "流通股本" in warnings[0]
    assert "换手率" in warnings[0]
    assert "log_float_mv" in warnings[0]
    assert out_first["float_shares"].to_list() == [100.0, 100.0]
    assert out_second["float_shares"].to_list() == [100.0, 100.0]


# ── T6: 换手率缺失时保留原值 ─────────────────────────────────────────
def test_compute_limit_signals_preserves_existing_turnover_when_float_shares_missing() -> None:
    bars = pl.DataFrame({
        "symbol": ["600000.SH", "600000.SH"],
        "date": [date(2024, 4, 15), date(2024, 4, 16)],
        "volume": [10_000.0, 10_000.0],
        "turnover_rate": [3.2, 4.5],
    })
    instruments = pl.DataFrame({"symbol": ["600000.SH"], "float_shares": [0.0]})
    result = pipeline.compute_limit_signals(bars, instruments, needed={"turnover_rate"})
    assert result["turnover_rate"].to_list() == pytest.approx([3.2, 4.5])


def test_compute_limit_signals_computes_turnover_when_float_shares_valid() -> None:
    bars = pl.DataFrame({
        "symbol": ["600000.SH"],
        "date": [date(2024, 4, 15)],
        "volume": [10_000.0],
        "turnover_rate": [3.2],
    })
    instruments = pl.DataFrame({"symbol": ["600000.SH"], "float_shares": [100_000_000.0]})
    result = pipeline.compute_limit_signals(bars, instruments, needed={"turnover_rate"})
    assert result["turnover_rate"].to_list() == pytest.approx([1.0])


def test_compute_limit_signals_keeps_turnover_when_float_shares_column_absent() -> None:
    bars = pl.DataFrame({
        "symbol": ["600000.SH"],
        "date": [date(2024, 4, 15)],
        "volume": [10_000.0],
        "turnover_rate": [3.2],
    })
    instruments = pl.DataFrame({"symbol": ["600000.SH"]})
    result = pipeline.compute_limit_signals(bars, instruments, needed={"turnover_rate"})
    assert result["turnover_rate"].to_list() == pytest.approx([3.2])
