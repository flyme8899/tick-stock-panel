"""估值因子原始收盘价（raw_close）口径统一与边界回归测试（PR #285 E1 收口）。"""
from __future__ import annotations

import math
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import polars as pl
import pytest

from app.backtest.factor import FactorBacktestService, FactorConfig
from app.backtest.fundamentals import (
    attach_fundamental_factors,
    build_fundamental_matrices,
    load_fundamental_snapshot,
)
from app.backtest.matrix import MatrixComputeCache, build_market_data_matrix, matrix_feature
from app.backtest.mining_runtime import _load_compact_factor_panel
from app.backtest.strategy import _resolve_base_columns
from app.factors.registry import (
    FactorSpec,
    RAW_CLOSE_FACTORS,
    factor_dependencies,
    register_factor,
    unregister_factor,
)
from app.share_capital import apply_historical_float_shares
from app.strategy.scoring import materialize_scoring_columns, scoring_dependencies


def test_high_dividend_and_10_for_10_split_valuation_exact_regression(tmp_path: Path) -> None:
    """10 送 10 + 现金分红 2 元前后，pb_latest / pe_latest / log_float_mv / vwap_bias 均按原始收盘价计算。

    场景：
    - 除权前 (2024-05-10)：交易所原始收盘价 raw_close = 42.0；
      次交易日 (2024-05-13) 实施 10 送 10 + 每股派息 2.0 元，除权参考价 = (42 - 2) / 2 = 20.0；
      故除权前前复权价 close = 20.0（累计复权因子 = 20/42），除权后 raw_close = close = 20.0。
    - Q1 财报 (2024-04-30 公告，除权前口径)：bps = 10.0，basic_eps = 2.0；
      H1 财报 (2024-05-13 公告，除权后口径)：bps = 4.0，basic_eps = 1.0。
    - 除权前 2024-05-10：
      * 正确原始价口径：PB = 42/10 = 4.2，PE = 42/2 = 21.0，
        log_float_mv = ln(42 * 10000 / 1.0) = ln(420000)，vwap_bias = 42/42 - 1 = 0.0；
      * 错误前复权口径：PB = 20/10 = 2.0（失真 -52.4%），PE = 20/2 = 10.0（失真 -52.4%），
        log_float_mv = ln(200000)（差 ln(2.1) ≈ 0.742），vwap_bias = 20/42 - 1 ≈ -0.5238。
    """
    metrics_dir = tmp_path / "financials" / "metrics"
    metrics_dir.mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["600519.SH", "600519.SH"],
        "period_end": ["2024-03-31", "2024-05-12"],
        "announce_date": ["2024-04-30", "2024-05-13"],
        "bps": [10.0, 4.0],
        "basic_eps": [2.0, 1.0],
        "roe": [20.0, 22.0],
        "gross_margin": [90.0, 90.0],
        "net_margin": [50.0, 50.0],
        "revenue_yoy": [15.0, 15.0],
        "net_income_yoy": [18.0, 18.0],
        "debt_to_asset_ratio": [20.0, 20.0],
    }).write_parquet(metrics_dir / "part.parquet")

    panel = pl.DataFrame({
        "symbol": ["600519.SH", "600519.SH", "600519.SH"],
        "date": [date(2024, 5, 10), date(2024, 5, 13), date(2024, 5, 14)],
        "open": [20.0, 20.0, 20.0],
        "high": [20.0, 20.0, 20.0],
        "low": [20.0, 20.0, 20.0],
        "close": [20.0, 20.0, 20.0],         # 前复权价
        "raw_close": [42.0, 20.0, 20.0],     # 交易所原始价
        "raw_high": [42.0, 20.0, 20.0],
        "raw_low": [42.0, 20.0, 20.0],
        "volume": [10_000.0, 20_000.0, 20_000.0],  # 手 (100 股)
        "amount": [42.0 * 1_000_000.0, 20.0 * 2_000_000.0, 20.0 * 2_000_000.0],
        "turnover_rate": [1.0, 1.0, 1.0],
    }).sort(["symbol", "date"])

    snapshot = load_fundamental_snapshot(tmp_path)
    assert snapshot is not None

    # Polars 路径
    with_fin = attach_fundamental_factors(panel, snapshot, ["pb_latest", "pe_latest"])
    with_all = materialize_scoring_columns(with_fin, ["log_float_mv", "vwap_bias"])

    # 2024-05-10 (除权前)：使用 raw_close=42.0 与 2024-04-30 公告的 bps=10, eps=2
    assert with_all["pb_latest"].to_list() == pytest.approx([4.2, 2.0, 5.0])
    assert with_all["pe_latest"].to_list() == pytest.approx([21.0, 10.0, 20.0])
    expected_mv = [math.log(42.0 * 10_000.0), math.log(20.0 * 20_000.0), math.log(20.0 * 20_000.0)]
    assert with_all["log_float_mv"].to_list() == pytest.approx(expected_mv, rel=1e-9)
    assert with_all["vwap_bias"].to_list() == pytest.approx([0.0, 0.0, 0.0], abs=1e-9)

    # 明确验证与错误前复权口径的差异
    assert with_all["pb_latest"][0] != pytest.approx(20.0 / 10.0)
    assert with_all["pe_latest"][0] != pytest.approx(20.0 / 2.0)
    assert with_all["log_float_mv"][0] - math.log(20.0 * 10_000.0) == pytest.approx(math.log(42.0 / 20.0))

    # MarketDataMatrix 路径：双路径精确一致
    market = build_market_data_matrix(
        panel,
        field_columns={"raw_close", "raw_high", "raw_low", "amount", "turnover_rate"},
    )
    matrices = build_fundamental_matrices(market, snapshot, ["pb_latest", "pe_latest"])
    np.testing.assert_allclose(matrices["pb_latest"][:, 0], [4.2, 2.0, 5.0], rtol=1e-6)
    np.testing.assert_allclose(matrices["pe_latest"][:, 0], [21.0, 10.0, 20.0], rtol=1e-6)
    np.testing.assert_allclose(matrix_feature(market, "log_float_mv")[:, 0], expected_mv, rtol=1e-6)
    np.testing.assert_allclose(matrix_feature(market, "vwap_bias")[:, 0], [0.0, 0.0, 0.0], atol=1e-6)


def test_valuation_boundaries_fail_closed_on_missing_zero_negative_nonfinite() -> None:
    """缺失原始价 / 除零 / 负净资产 / 负收益 / NaN / Inf 全部置 null/NaN，不产生失真值。"""
    panel = pl.DataFrame({
        "symbol": ["000001.SZ"] * 6,
        "date": [date(2024, 5, d) for d in range(2, 8)],
        "open": [10.0] * 6,
        "high": [10.0] * 6,
        "low": [10.0] * 6,
        "close": [10.0] * 6,
        "raw_close": [None, 0.0, -5.0, float("nan"), float("inf"), 20.0],
        "volume": [100.0, 100.0, 100.0, 100.0, 100.0, 0.0],
        "turnover_rate": [1.0, 1.0, 1.0, 1.0, 1.0, 1.0],
    })
    snapshot = pl.DataFrame({
        "symbol": ["000001.SZ"],
        "period_end": ["2024-03-31"],
        "announce_date": ["2024-05-01"],
        "_announce": [date(2024, 5, 1)],
        "bps": [4.0],
        "basic_eps": [-1.0],  # 负净利润 / 负每股收益 → pe_latest 必须为 null/NaN
    })

    polars_out = attach_fundamental_factors(panel, snapshot, ["pb_latest", "pe_latest"])
    polars_out = materialize_scoring_columns(polars_out, ["log_float_mv"])

    # 前 5 行 raw_close 非法 → pb_latest / log_float_mv 均为 None；第 6 行有效 pb=20/4=5，但 volume=0 → log_float_mv 为 None
    assert polars_out["pb_latest"].to_list()[:5] == [None] * 5
    assert polars_out["pb_latest"][5] == pytest.approx(5.0)
    assert polars_out["pe_latest"].null_count() == 6
    assert polars_out["log_float_mv"].null_count() == 6

    # Matrix 路径同步校验
    market = build_market_data_matrix(panel, field_columns={"raw_close", "turnover_rate"})
    mats = build_fundamental_matrices(market, snapshot, ["pb_latest", "pe_latest"])
    assert np.isnan(mats["pb_latest"][:5, 0]).all()
    assert mats["pb_latest"][5, 0] == pytest.approx(5.0)
    assert np.isnan(mats["pe_latest"][:, 0]).all()
    assert np.isnan(matrix_feature(market, "log_float_mv")[:, 0]).all()

    # 显式全空 raw_close 列在 build_market_data_matrix 中保持全 NaN，不得静默复制到 close
    all_null_raw = panel.with_columns(pl.lit(None, dtype=pl.Null).alias("raw_close"))
    null_market = build_market_data_matrix(all_null_raw, field_columns={"raw_close", "turnover_rate"})
    assert np.isnan(null_market.field("raw_close")).all()
    assert np.isnan(build_fundamental_matrices(null_market, snapshot, ["pb_latest"])["pb_latest"]).all()


def test_matrix_cache_invalidates_when_raw_close_changes() -> None:
    panel = pl.DataFrame({
        "symbol": ["000001.SZ", "000002.SZ"],
        "date": [date(2024, 5, 10), date(2024, 5, 10)],
        "open": [10.0, 10.0],
        "high": [10.0, 10.0],
        "low": [10.0, 10.0],
        "close": [10.0, 10.0],
        "raw_close": [20.0, 30.0],
        "volume": [100.0, 100.0],
        "amount": [20.0 * 10_000.0, 30.0 * 10_000.0],
        "turnover_rate": [2.0, 3.0],
    })
    market = build_market_data_matrix(panel, field_columns={"raw_close", "amount", "turnover_rate"})
    revised = replace(market, fields={**market.fields, "raw_close": market.field("raw_close") * np.float32(2.0)})
    cache = MatrixComputeCache(max_bytes=1024 * 1024)

    with cache.activate(market):
        for name in ("log_float_mv", "vwap_bias"):
            first = matrix_feature(market, name)
            assert matrix_feature(market, name) is first
            second = matrix_feature(revised, name)
            assert not np.allclose(first, second, equal_nan=True)


def test_raw_close_dependency_propagation_across_all_pipelines() -> None:
    for fid in ("pb_latest", "pe_latest", "log_float_mv", "vwap_bias"):
        assert fid in RAW_CLOSE_FACTORS
        assert "raw_close" in factor_dependencies([fid])
        assert "raw_close" in scoring_dependencies({fid: 1.0})
        assert "raw_close" in _resolve_base_columns({fid})

    assert "raw_close" not in factor_dependencies(["rsi_14", "ma20_bias"])
    assert "raw_close" not in scoring_dependencies({"rsi_14": 1.0})

    # 复合因子间接依赖 pb_latest 时也必须拉入 raw_close
    comp = FactorSpec(
        id="__test_comp_pb",
        label="测试复合估值",
        group="测试",
        formula_text="z(pb_latest)",
        kind="composite",
        dependencies=frozenset({"pb_latest"}),
        components=(("pb_latest", 1.0),),
    )
    register_factor(comp)
    try:
        assert "raw_close" in factor_dependencies(["__test_comp_pb"])
    finally:
        unregister_factor("__test_comp_pb")

    # FactorBacktestService._load_factor_panel & mining_runtime._load_compact_factor_panel 请求 raw_close
    requested_columns: list[list[str]] = []

    class _RecordingEngine:
        repo = SimpleNamespace(store=SimpleNamespace(data_dir=None))

        def load_panel(self, symbols, start, end, *, columns, asset_type="stock", **_kwargs):
            requested_columns.append(list(columns))
            return pl.DataFrame()

    service = FactorBacktestService(_RecordingEngine())
    cfg = FactorConfig(factor_name="pb_latest", symbols=["000001.SZ"], start=date(2024, 5, 1), end=date(2024, 5, 10))
    service._load_factor_panel(cfg, ["pb_latest", "pe_latest", "log_float_mv"])
    assert "raw_close" in requested_columns[-1]

    _load_compact_factor_panel(
        service,
        SimpleNamespace(symbols=["000001.SZ"], start=date(2024, 5, 1), end=date(2024, 5, 10), asset_type="stock"),
        ["pb_latest", "log_float_mv"],
        expected_generation="gen-1",
        cancel_check=None,
    )
    assert "raw_close" in requested_columns[-1]


def test_share_capital_effective_date_max_prevents_early_split_jump() -> None:
    """share_capital 有效日 = max(period_end, announce_date)：送转预披露不得早于 period_end 生效，旧期更正不得倒退。"""
    rows = pl.DataFrame({
        "symbol": ["600000.SH"] * 5,
        "date": [
            date(2024, 4, 20),
            date(2024, 5, 15),  # 晚于预披露 announce_date=05-10，但早于 period_end=06-30
            date(2024, 6, 29),
            date(2024, 6, 30),  # 到达 max(period_end, announce_date) = 06-30 才切换
            date(2024, 7, 15),  # 晚于旧期 2023-12-31 的补发公告 07-10，不得倒退回 100M
        ],
        "float_shares": [300_000_000.0] * 5,
    })
    shares = pl.DataFrame({
        "symbol": ["600000.SH"] * 4,
        "period_end": ["2023-12-31", "2024-06-30", "2023-12-31", "2024-09-30"],
        "announce_date": ["2024-04-15", "2024-05-10", "2024-07-10", None],
        "float_shares": [100_000_000.0, 200_000_000.0, 105_000_000.0, 400_000_000.0],
    })

    resolved = apply_historical_float_shares(rows, shares, today=date(2026, 12, 26))
    assert resolved["float_shares"].to_list() == pytest.approx([
        100_000_000.0,
        100_000_000.0,
        100_000_000.0,
        200_000_000.0,
        200_000_000.0,
    ])


def test_vwap_bias_nonpositive_raw_close_matches_matrix_and_polars() -> None:
    """raw_close <= 0 且 vwap > 0 时，Polars 与 Matrix 双路径均严格返回 null/NaN。"""
    panel = pl.DataFrame({
        "symbol": ["000001.SZ"] * 4,
        "date": [date(2024, 5, d) for d in range(10, 14)],
        "open": [10.0] * 4,
        "high": [10.0] * 4,
        "low": [10.0] * 4,
        "close": [10.0] * 4,
        "raw_close": [0.0, -5.0, float("nan"), 20.0],
        "volume": [100.0] * 4,
        "amount": [20.0 * 100.0 * 100.0] * 4,
    })
    polars_vals = materialize_scoring_columns(panel, ["vwap_bias"])["vwap_bias"].to_list()
    assert polars_vals[:3] == [None, None, None]
    assert polars_vals[3] == pytest.approx(0.0)

    market = build_market_data_matrix(panel, field_columns={"raw_close", "amount"})
    mat_vals = matrix_feature(market, "vwap_bias")[:, 0]
    assert np.isnan(mat_vals[:3]).all()
    assert mat_vals[3] == pytest.approx(0.0)


def test_missing_raw_close_warns_once_and_strict_mode_disables_fallback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """缺 raw_close 列回退 close 时各入口单次告警，allow_close_fallback=False 时严格返回 null/NaN。"""
    import logging

    from app.backtest import fundamentals as fund_mod
    from app.backtest import matrix as matrix_mod
    from app.strategy import scoring as scoring_mod

    fund_mod._WARNED_RAW_CLOSE_FALLBACK.clear()
    scoring_mod._WARNED_RAW_CLOSE_FALLBACK.clear()
    matrix_mod._WARNED_RAW_CLOSE_FALLBACK.clear()

    panel = pl.DataFrame({
        "symbol": ["000001.SZ"],
        "date": [date(2024, 5, 10)],
        "open": [10.0],
        "high": [10.0],
        "low": [10.0],
        "close": [10.0],
        "volume": [100.0],
        "amount": [10.0 * 100.0 * 100.0],
        "turnover_rate": [1.0],
    })
    snapshot = pl.DataFrame({
        "symbol": ["000001.SZ"],
        "period_end": ["2024-03-31"],
        "announce_date": ["2024-04-30"],
        "_announce": [date(2024, 4, 30)],
        "bps": [4.0],
    })
    market = build_market_data_matrix(panel, field_columns={"amount", "turnover_rate"})

    # 1. allow_close_fallback=False：不回退、输出 null/NaN、不发回退告警
    with caplog.at_level(logging.WARNING):
        strict_fin = attach_fundamental_factors(panel, snapshot, ["pb_latest"], allow_close_fallback=False)
        assert strict_fin["pb_latest"][0] is None
        strict_mat = build_fundamental_matrices(market, snapshot, ["pb_latest"], allow_close_fallback=False)
        assert np.isnan(strict_mat["pb_latest"][0, 0])
        strict_score = materialize_scoring_columns(panel, ["log_float_mv", "vwap_bias"], allow_close_fallback=False)
        assert strict_score["log_float_mv"][0] is None
        assert strict_score["vwap_bias"][0] is None
        assert np.isnan(matrix_feature(market, "log_float_mv", allow_close_fallback=False)[0, 0])
        assert np.isnan(matrix_feature(market, "vwap_bias", allow_close_fallback=False)[0, 0])
    assert not caplog.records

    # 2. 默认兼容回退：重复调用两次仅各记 1 条 WARNING（去重不刷屏）
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            assert attach_fundamental_factors(panel, snapshot, ["pb_latest"])["pb_latest"][0] == pytest.approx(2.5)
            assert build_fundamental_matrices(market, snapshot, ["pb_latest"])["pb_latest"][0, 0] == pytest.approx(2.5)
            scored = materialize_scoring_columns(panel, ["log_float_mv", "vwap_bias"])
            assert scored["log_float_mv"][0] == pytest.approx(math.log(1000.0))
            assert scored["vwap_bias"][0] == pytest.approx(0.0)
            assert matrix_feature(market, "log_float_mv")[0, 0] == pytest.approx(math.log(1000.0))
            assert matrix_feature(market, "vwap_bias")[0, 0] == pytest.approx(0.0)

    warn_messages = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
    assert len(warn_messages) == 6
    assert any("attach_fundamental_factors" in m for m in warn_messages)
    assert any("build_fundamental_matrices" in m for m in warn_messages)
    assert any("scoring_value_expr" in m and "log_float_mv" in m for m in warn_messages)
    assert any("scoring_value_expr" in m and "vwap_bias" in m for m in warn_messages)
    assert any("matrix_feature:log_float_mv" in m for m in warn_messages)
    assert any("matrix_feature:vwap_bias" in m for m in warn_messages)


def test_share_capital_warns_on_same_day_material_conflict_but_not_exact_duplicates(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    rows = pl.DataFrame({
        "symbol": ["600000.SH"],
        "date": [date(2024, 5, 10)],
        "float_shares": [300_000_000.0],
    })
    exact_dup = pl.DataFrame({
        "symbol": ["600000.SH", "600000.SH"],
        "period_end": ["2024-03-31", "2024-03-31"],
        "announce_date": ["2024-04-20", "20240420"],
        "float_shares": [100_000_000.0, 100_000_000.0],
    })
    with caplog.at_level(logging.WARNING, logger="app.share_capital"):
        out_dup = apply_historical_float_shares(rows, exact_dup, today=date(2026, 12, 26))
    assert out_dup["float_shares"][0] == pytest.approx(100_000_000.0)
    assert not caplog.records

    conflict = pl.DataFrame({
        "symbol": ["600000.SH", "600000.SH"],
        "period_end": ["2024-03-31", "2024-03-31"],
        "announce_date": ["2024-04-20", "2024-04-20"],
        "float_shares": [100_000_000.0, 120_000_000.0],
    })
    with caplog.at_level(logging.WARNING, logger="app.share_capital"):
        out_conflict = apply_historical_float_shares(rows, conflict, today=date(2026, 12, 26))
    assert out_conflict["float_shares"][0] == pytest.approx(120_000_000.0)
    assert any(
        rec.levelno == logging.WARNING
        and "600000.SH" in rec.getMessage()
        and "2024-03-31" in rec.getMessage()
        and "2024-04-20" in rec.getMessage()
        for rec in caplog.records
    )

    # [P3-3] 乱序冲突行必须按确定性排序键消歧，不再依赖物理行序
    conflict_reversed = conflict.reverse()
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="app.share_capital"):
        out_rev = apply_historical_float_shares(rows, conflict_reversed, today=date(2026, 12, 26))
    assert out_rev["float_shares"][0] == pytest.approx(out_conflict["float_shares"][0])
    assert out_rev["float_shares"][0] == pytest.approx(120_000_000.0)
    assert any(rec.levelno == logging.WARNING and "600000.SH" in rec.getMessage() for rec in caplog.records)


def test_matrix_builders_allow_close_fallback_false_and_synthesized_flag_block_fake_pb(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """[P2-1] build_market_data_matrix & load_market_data_matrix_from_parquet 严防绕过 allow_close_fallback=False。"""
    import logging

    from app.backtest import fundamentals as fund_mod
    from app.backtest import matrix as matrix_mod
    from app.backtest.matrix import (
        build_basic_filter_mask,
        load_market_data_matrix_from_parquet,
    )

    fund_mod._WARNED_RAW_CLOSE_FALLBACK.clear()
    matrix_mod._WARNED_RAW_CLOSE_FALLBACK.clear()

    panel_no_raw = pl.DataFrame({
        "symbol": ["000001.SZ"],
        "date": [date(2024, 5, 10)],
        "open": [10.0],
        "high": [10.0],
        "low": [10.0],
        "close": [10.0],
        "volume": [100.0],
        "amount": [10.0 * 100.0 * 100.0],
        "turnover_rate": [1.0],
        "total_shares": [1_000_000.0],
    })
    snapshot = pl.DataFrame({
        "symbol": ["000001.SZ"],
        "period_end": ["2024-03-31"],
        "announce_date": ["2024-04-30"],
        "_announce": [date(2024, 4, 30)],
        "bps": [4.0],
        "basic_eps": [2.0],
    })

    # 1. build_market_data_matrix(..., allow_close_fallback=False)：不告警、raw_close 全 NaN，下游不产出假估值
    with caplog.at_level(logging.WARNING):
        strict_m = build_market_data_matrix(
            panel_no_raw,
            field_columns={"raw_close", "amount", "turnover_rate", "total_shares"},
            allow_close_fallback=False,
        )
        assert strict_m.raw_close_synthesized is False
        assert np.isnan(strict_m.field("raw_close")).all()
        mats = build_fundamental_matrices(strict_m, snapshot, ["pb_latest", "pe_latest"])
        assert np.isnan(mats["pb_latest"]).all()
        assert np.isnan(mats["pe_latest"]).all()
        assert np.isnan(matrix_feature(strict_m, "log_float_mv")).all()
        assert np.isnan(matrix_feature(strict_m, "vwap_bias")).all()
    assert not caplog.records

    # 2. 默认 allow_close_fallback=True 合成 raw_close 后，下游 allow_close_fallback=False 仍严禁绕过
    synth_m = build_market_data_matrix(
        panel_no_raw,
        field_columns={"raw_close", "amount", "turnover_rate", "total_shares"},
    )
    assert synth_m.raw_close_synthesized is True
    assert np.isnan(
        build_fundamental_matrices(synth_m, snapshot, ["pb_latest"], allow_close_fallback=False)["pb_latest"]
    ).all()
    assert np.isnan(matrix_feature(synth_m, "log_float_mv", allow_close_fallback=False)).all()
    assert np.isnan(matrix_feature(synth_m, "vwap_bias", allow_close_fallback=False)).all()

    # 3. load_market_data_matrix_from_parquet(..., allow_close_fallback=False)（直读 + 磁盘缓存双路径）
    parquet_root = tmp_path / "kline_no_raw"
    part_dir = parquet_root / "date=2024-05-10"
    part_dir.mkdir(parents=True)
    panel_no_raw.drop("date").write_parquet(part_dir / "part.parquet")

    for cache_root in (None, tmp_path / "disk_cache"):
        caplog.clear()
        matrix_mod._WARNED_RAW_CLOSE_FALLBACK.clear()
        with caplog.at_level(logging.WARNING, logger="app.backtest.matrix"):
            loaded_strict = load_market_data_matrix_from_parquet(
                parquet_root,
                date(2024, 5, 10),
                date(2024, 5, 10),
                field_columns={"raw_close", "amount", "turnover_rate"},
                cache_root=cache_root,
                allow_close_fallback=False,
            )
            assert loaded_strict.raw_close_synthesized is False
            assert np.isnan(loaded_strict.field("raw_close")).all()
            assert np.isnan(
                build_fundamental_matrices(loaded_strict, snapshot, ["pb_latest"])["pb_latest"]
            ).all()
        assert not [r for r in caplog.records if "raw_close" in r.getMessage()]

        # 同一磁盘缓存目录先后以 allow_close_fallback=False 与 True 加载不得互相污染
        loaded_compat = load_market_data_matrix_from_parquet(
            parquet_root,
            date(2024, 5, 10),
            date(2024, 5, 10),
            field_columns={"raw_close", "amount", "turnover_rate"},
            cache_root=cache_root,
            allow_close_fallback=True,
        )
        assert loaded_compat.raw_close_synthesized is True
        assert loaded_compat.field("raw_close")[0, 0] == pytest.approx(10.0)
        assert np.isnan(
            build_fundamental_matrices(loaded_compat, snapshot, ["pb_latest"], allow_close_fallback=False)["pb_latest"]
        ).all()

    # 4. [P3-1] build_basic_filter_mask 缺 raw_close 单次告警 + allow_close_fallback=False 严格过滤
    caplog.clear()
    matrix_mod._WARNED_RAW_CLOSE_FALLBACK.clear()
    no_raw_field_m = build_market_data_matrix(
        panel_no_raw,
        field_columns={"total_shares"},
    )
    with caplog.at_level(logging.WARNING, logger="app.backtest.matrix"):
        m1 = build_basic_filter_mask(no_raw_field_m, {"price_min": 5.0, "market_cap_min": 1_000_000.0})
        m2 = build_basic_filter_mask(no_raw_field_m, {"price_min": 5.0, "market_cap_min": 1_000_000.0})
    assert bool(m1[0, 0]) is True and bool(m2[0, 0]) is True
    basic_warns = [r for r in caplog.records if "build_basic_filter_mask" in r.getMessage()]
    assert len(basic_warns) == 1

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="app.backtest.matrix"):
        strict_price_mask = build_basic_filter_mask(
            synth_m,
            {"price_min": 5.0},
            allow_close_fallback=False,
        )
        strict_mcap_mask = build_basic_filter_mask(
            synth_m,
            {"market_cap_min": 1_000_000.0},
            allow_close_fallback=False,
        )
    assert bool(strict_price_mask[0, 0]) is False
    assert bool(strict_mcap_mask[0, 0]) is False
    assert not caplog.records


def test_load_direct_matrix_checks_raw_close_per_partition_and_preserves_null_only(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """[P2-2] 早分区缺 raw_close 或为 Null 类型不得覆盖晚分区有效 raw_close；全 Null 分区输出 NaN 不回退。"""
    import logging

    from app.backtest import matrix as matrix_mod
    from app.backtest.matrix import load_market_data_matrix_from_parquet

    # 场景 A：早分区缺 raw_close + 中分区 Null 类型 raw_close + 晚分区有效 raw_close=42.0 (close=20.0)
    mixed_root = tmp_path / "mixed_raw_close"
    for d in ("2024-05-08", "2024-05-09", "2024-05-10"):
        (mixed_root / f"date={d}").mkdir(parents=True)

    pl.DataFrame({
        "symbol": ["600519.SH"],
        "open": [20.0],
        "high": [20.0],
        "low": [20.0],
        "close": [20.0],
        "volume": [1000.0],
    }).write_parquet(mixed_root / "date=2024-05-08" / "part.parquet")

    pl.DataFrame({
        "symbol": ["600519.SH"],
        "open": [20.0],
        "high": [20.0],
        "low": [20.0],
        "close": [20.0],
        "volume": [1000.0],
        "raw_close": pl.Series([None], dtype=pl.Null),
    }).write_parquet(mixed_root / "date=2024-05-09" / "part.parquet")

    pl.DataFrame({
        "symbol": ["600519.SH"],
        "open": [20.0],
        "high": [20.0],
        "low": [20.0],
        "close": [20.0],
        "volume": [1000.0],
        "raw_close": [42.0],
    }).write_parquet(mixed_root / "date=2024-05-10" / "part.parquet")

    for cache_root in (None, tmp_path / "mixed_cache"):
        market = load_market_data_matrix_from_parquet(
            mixed_root,
            date(2024, 5, 8),
            date(2024, 5, 10),
            field_columns={"raw_close"},
            cache_root=cache_root,
        )
        assert market.raw_close_synthesized is False
        rc = market.field("raw_close")[:, 0]
        assert np.isnan(rc[0])
        assert np.isnan(rc[1])
        assert rc[2] == pytest.approx(42.0)

    # 场景 B：全部分区 raw_close 均为 Null 类型 → 保持全 NaN，不告警、不回退 close（与 Polars 面板一致）
    null_root = tmp_path / "all_null_raw_close"
    for d in ("2024-05-08", "2024-05-09"):
        (null_root / f"date={d}").mkdir(parents=True)
        pl.DataFrame({
            "symbol": ["600519.SH"],
            "open": [20.0],
            "high": [20.0],
            "low": [20.0],
            "close": [20.0],
            "volume": [1000.0],
            "raw_close": pl.Series([None], dtype=pl.Null),
        }).write_parquet(null_root / f"date={d}" / "part.parquet")

    for cache_root in (None, tmp_path / "null_cache"):
        caplog.clear()
        matrix_mod._WARNED_RAW_CLOSE_FALLBACK.clear()
        with caplog.at_level(logging.WARNING, logger="app.backtest.matrix"):
            null_market = load_market_data_matrix_from_parquet(
                null_root,
                date(2024, 5, 8),
                date(2024, 5, 9),
                field_columns={"raw_close"},
                cache_root=cache_root,
            )
        assert null_market.raw_close_synthesized is False
        assert np.isnan(null_market.field("raw_close")).all()
        assert not caplog.records


def test_prewarm_cancellation_does_not_abort_foreground_caller_sharing_cache_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[P2-1] 后台预热取消共享同一 cache_path 的构建时，前台未取消请求自动重建并成功返回。"""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from app.backtest import matrix as matrix_mod
    from app.backtest.matrix import (
        MatrixPrewarmCancelledError,
        load_market_data_matrix_from_parquet,
    )

    parquet_root = tmp_path / "kline_prewarm_race"
    (parquet_root / "date=2024-05-10").mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["000001.SZ"],
        "open": [10.0],
        "high": [10.0],
        "low": [10.0],
        "close": [10.0],
        "raw_close": [20.0],
        "volume": [100.0],
    }).write_parquet(parquet_root / "date=2024-05-10" / "part.parquet")
    cache_root = tmp_path / "disk_cache"

    original_builder = matrix_mod._build_market_data_matrix_cache_from_dataset
    prewarm_entered = threading.Event()
    foreground_joined = threading.Event()
    prewarm_cancel = threading.Event()
    build_calls = 0

    def intercepted_builder(*args, **kwargs):
        nonlocal build_calls
        build_calls += 1
        ce = kwargs.get("cancel_event")
        if ce is prewarm_cancel:
            prewarm_entered.set()
            assert foreground_joined.wait(timeout=5.0)
            ce.set()
            raise MatrixPrewarmCancelledError("simulated prewarm shutdown")
        return original_builder(*args, **kwargs)

    monkeypatch.setattr(
        matrix_mod,
        "_build_market_data_matrix_cache_from_dataset",
        intercepted_builder,
    )

    def _run_prewarm():
        return load_market_data_matrix_from_parquet(
            parquet_root,
            date(2024, 5, 10),
            date(2024, 5, 10),
            field_columns={"raw_close"},
            cache_root=cache_root,
            cancel_event=prewarm_cancel,
        )

    def _run_foreground():
        return load_market_data_matrix_from_parquet(
            parquet_root,
            date(2024, 5, 10),
            date(2024, 5, 10),
            field_columns={"raw_close"},
            cache_root=cache_root,
            cancel_event=None,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_prewarm = pool.submit(_run_prewarm)
        assert prewarm_entered.wait(timeout=5.0)
        f_foreground = pool.submit(_run_foreground)
        # 等前台线程附着到 _MATRIX_CACHE_BUILD_WORK 的在途 Future 后再触发预热取消
        import time

        deadline = time.monotonic() + 5.0
        while (
            matrix_mod._MATRIX_CACHE_BUILD_WORK.cache_info()["waiters"] < 1
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert matrix_mod._MATRIX_CACHE_BUILD_WORK.cache_info()["waiters"] >= 1
        foreground_joined.set()

        with pytest.raises(MatrixPrewarmCancelledError):
            f_prewarm.result(timeout=5.0)
        fg_market = f_foreground.result(timeout=5.0)

    assert fg_market.field("raw_close")[0, 0] == pytest.approx(20.0)
    assert build_calls == 2
    assert matrix_mod._MATRIX_CACHE_BUILD_WORK.cache_info()["pending"] == 0
    assert matrix_mod._MATRIX_CACHE_BUILD_WORK.cache_info()["waiters"] == 0
