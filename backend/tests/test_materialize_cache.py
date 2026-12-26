"""FactorMaterializeCache 确定性键、0.0 精度漂移、LRU 淘汰、防篡改与评分接线测试。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import polars as pl
import pytest

from app.factors import materialize_cache as mc
from app.factors.dsl import compile_formula
from app.factors.materialize_cache import FactorMaterializeCache
from app.factors.registry import FactorSpec, register_factor, unregister_factor
from app.strategy.scoring import materialize_scoring_columns


def _sample_panel(rows: int = 12) -> pl.DataFrame:
    base = date(2024, 5, 1)
    return pl.DataFrame({
        "symbol": ["000001.SZ" if i < rows // 2 else "600519.SH" for i in range(rows)],
        "date": [base + timedelta(days=i % (rows // 2)) for i in range(rows)],
        "close": [10.0 + i * 0.5 for i in range(rows)],
        "raw_close": [20.0 + i * 1.0 for i in range(rows)],
        "adj_factor": [0.5] * rows,
        "volume": [1000.0 + i * 10.0 for i in range(rows)],
    })


def test_cache_key_invalidates_on_any_input_context_or_param_change() -> None:
    cache = FactorMaterializeCache(min_rows=0)
    df = _sample_panel()
    base_key = cache.cache_key("uf_x", "close / volume", 1, df, ["close", "volume"], params={"win": 5})
    assert base_key is not None

    # 1. 因子定义 / 版本 / 参数变更
    assert cache.cache_key("uf_y", "close / volume", 1, df, ["close", "volume"], params={"win": 5}) != base_key
    assert cache.cache_key("uf_x", "close / (volume + 1)", 1, df, ["close", "volume"], params={"win": 5}) != base_key
    assert cache.cache_key("uf_x", "close / volume", 2, df, ["close", "volume"], params={"win": 5}) != base_key
    assert cache.cache_key("uf_x", "close / volume", 1, df, ["close", "volume"], params={"win": 10}) != base_key

    # 2. raw_close / adj_factor / 日期区间 / 标的集合变化（即使未显式列入 dependency_columns）
    df_raw = df.with_columns((pl.col("raw_close") * 1.01).alias("raw_close"))
    assert cache.cache_key("uf_x", "close / volume", 1, df_raw, ["close", "volume"], params={"win": 5}) != base_key

    df_adj = df.with_columns(pl.lit(0.75).alias("adj_factor"))
    assert cache.cache_key("uf_x", "close / volume", 1, df_adj, ["close", "volume"], params={"win": 5}) != base_key

    df_date = df.with_columns((pl.col("date") + timedelta(days=1)).alias("date"))
    assert cache.cache_key("uf_x", "close / volume", 1, df_date, ["close", "volume"], params={"win": 5}) != base_key

    df_sym = df.with_columns(
        pl.when(pl.col("symbol") == "600519.SH").then(pl.lit("600000.SH")).otherwise(pl.col("symbol")).alias("symbol")
    )
    assert cache.cache_key("uf_x", "close / volume", 1, df_sym, ["close", "volume"], params={"win": 5}) != base_key

    # 3. 依赖列数值、行序与 NaN vs null 掩码变化
    df_reversed = df.reverse()
    assert cache.cache_key("uf_x", "close / volume", 1, df_reversed, ["close", "volume"], params={"win": 5}) != base_key

    df_nan = df.with_columns(
        pl.when(pl.arange(0, pl.len()) == 0).then(float("nan")).otherwise(pl.col("close")).alias("close")
    )
    df_null = df.with_columns(
        pl.when(pl.arange(0, pl.len()) == 0).then(None).otherwise(pl.col("close")).alias("close")
    )
    k_nan = cache.cache_key("uf_x", "close / volume", 1, df_nan, ["close", "volume"], params={"win": 5})
    k_null = cache.cache_key("uf_x", "close / volume", 1, df_null, ["close", "volume"], params={"win": 5})
    assert k_nan != base_key
    assert k_null != base_key
    assert k_nan != k_null

    # 4. 原地 replace_column 修改同一 DataFrame 对象也绝不脏命中
    mutable_df = _sample_panel()
    k_before = cache.cache_key("uf_x", "close / volume", 1, mutable_df, ["close", "volume"])
    mutable_df.replace_column(
        mutable_df.get_column_index("raw_close"),
        pl.Series("raw_close", [99.0] * mutable_df.height),
    )
    k_after = cache.cache_key("uf_x", "close / volume", 1, mutable_df, ["close", "volume"])
    assert k_before != k_after


def test_matrix_cache_key_and_zero_drift_readonly_isolation() -> None:
    cache = FactorMaterializeCache(min_rows=0, max_entries=8, max_bytes=1024 * 1024)
    ts = np.array([1, 2, 3], dtype=np.int64)
    syms = ("000001.SZ", "600519.SH")
    close = np.array([[10.0, 20.0], [11.0, np.nan], [12.0, 22.0]], dtype=np.float32)
    raw_close = np.array([[20.0, 40.0], [22.0, np.nan], [24.0, 44.0]], dtype=np.float32)
    adj = np.ones_like(close)

    k1 = cache.matrix_cache_key(
        "f_mat",
        "close/raw_close",
        1,
        timestamps=ts,
        symbols=syms,
        arrays={"close": close, "raw_close": raw_close, "adj_factor": adj},
        params={"allow_close_fallback": False},
    )
    k2 = cache.matrix_cache_key(
        "f_mat",
        "close/raw_close",
        1,
        timestamps=ts,
        symbols=syms,
        arrays={"close": close, "raw_close": raw_close * 1.5, "adj_factor": adj},
        params={"allow_close_fallback": False},
    )
    assert k1 is not None and k2 is not None and k1 != k2

    cold = np.array([[0.5, 0.5], [0.5, np.nan], [0.5, 0.5]], dtype=np.float32)
    cache.put_cached(k1, cold)
    # 写入后修改调用方原始数组不得污染缓存
    cold[0, 0] = -999.0

    hit = cache.get_cached(k1, expected_shape=cold.shape)
    assert isinstance(hit, np.ndarray)
    expected = np.array([[0.5, 0.5], [0.5, np.nan], [0.5, 0.5]], dtype=np.float32)
    np.testing.assert_array_equal(np.isnan(hit), np.isnan(expected))
    finite = np.isfinite(expected)
    assert float(np.max(np.abs(hit[finite] - expected[finite]))) == 0.0
    # 命中返回只读视图，试图篡改立即抛 ValueError
    assert hit.flags.writeable is False
    with pytest.raises(ValueError, match="read-only"):
        hit[0, 0] = 123.0


def test_lru_eviction_by_entries_and_bytes_and_disk_roundtrip_zero_drift(tmp_path: Path) -> None:
    cache = FactorMaterializeCache(
        min_rows=0,
        max_entries=2,
        max_bytes=128,
        disk_enabled=True,
        disk_dir=tmp_path / "factor_cache",
        disk_max_files=10,
    )
    s1 = pl.Series("f", [1.0, float("nan"), None, 4.5], dtype=pl.Float64)
    s2 = pl.Series("f", [2.0, 3.0, 4.0, 5.0], dtype=pl.Float64)
    s3 = pl.Series("f", [9.0, 8.0, 7.0, 6.0], dtype=pl.Float64)

    cache.put_cached("k1", s1)
    cache.put_cached("k2", s2)
    assert cache.stats()["entries"] == 2
    # 触碰 k1 使其成为 MRU，写入 k3 后应淘汰 k2
    assert cache.get_cached("k1", expected_rows=4) is not None
    cache.put_cached("k3", s3)
    assert cache.stats()["entries"] == 2
    assert cache.stats()["evictions"] >= 1

    # 清空内存后从磁盘 L2 恢复 k1，数值与 NaN/null 掩码 0.0 漂移
    cache.invalidate(disk=False)
    from_disk = cache.get_cached("k1", expected_rows=4)
    assert isinstance(from_disk, pl.Series)
    assert cache.stats()["disk_hit"] == 1
    assert from_disk.is_null().to_list() == s1.is_null().to_list()
    assert from_disk.is_nan().fill_null(False).to_list() == s1.is_nan().fill_null(False).to_list()
    assert from_disk[0] == 1.0 and from_disk[3] == 4.5

    # 损坏的磁盘缓存自动删除并 fail-open 返回 None
    corrupt = tmp_path / "factor_cache" / "k_corrupt.parquet"
    corrupt.write_bytes(b"not a valid parquet")
    assert cache.get_cached("k_corrupt", expected_rows=4) is None
    assert not corrupt.exists()
    assert cache.stats()["error"] >= 1

    # 超出 max_bytes 的大条目跳过缓存且不清空已有 LRU 条目
    huge = pl.Series("big", list(range(1000)), dtype=pl.Float64)
    before_entries = cache.stats()["entries"]
    cache.put_cached("k_huge", huge)
    assert cache.stats()["skipped_oversize"] == 1
    assert cache.stats()["entries"] == before_entries


def test_materialize_cache_thread_safety() -> None:
    cache = FactorMaterializeCache(min_rows=0, max_entries=16, max_bytes=64 * 1024)
    df = _sample_panel(rows=20)

    def worker(idx: int) -> None:
        key = cache.cache_key(f"f_{idx % 5}", "close + volume", 1, df, ["close", "volume"])
        assert key is not None
        res = cache.get_or_compute(
            key,
            lambda: pl.Series("v", [float(idx % 5)] * df.height, dtype=pl.Float64),
            expected_rows=df.height,
        )
        assert isinstance(res, pl.Series)
        assert res.len() == df.height
        assert res[0] == float(idx % 5)

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(worker, i) for i in range(60)]
        for f in futs:
            f.result(timeout=10.0)

    st = cache.stats()
    assert st["entries"] <= 16
    assert st["lru_hit"] > 0


def test_materialize_scoring_columns_uses_cache_with_zero_drift(monkeypatch) -> None:
    mc.reset_default_cache(min_rows=0, max_entries=16, max_bytes=16 * 1024 * 1024, disk_enabled=False)
    fid = "uf_cache_test_zero_drift"
    formula = "(close - ts_mean(close, 3)) / (ts_std(close, 3) + 0.001)"
    compiled = compile_formula(formula)
    assert compiled.ok

    spec = FactorSpec(
        id=fid,
        label="测试缓存因子",
        group="测试",
        formula_text=formula,
        kind="custom",
        version=1,
        dependencies=compiled.dependencies,
        warmup_bars=compiled.warmup_bars,
    )
    register_factor(spec)
    try:
        df = _sample_panel(rows=20)
        # 冷算
        cold_out = materialize_scoring_columns(df, [fid])
        st1 = mc.stats()
        assert st1["miss"] == 1 and st1["store"] == 1

        # 命中缓存：结果与冷算 0.0 漂移
        hit_out = materialize_scoring_columns(df, [fid])
        st2 = mc.stats()
        assert st2["lru_hit"] == 1

        cold_col = cold_out[fid].to_numpy()
        hit_col = hit_out[fid].to_numpy()
        np.testing.assert_array_equal(np.isnan(cold_col), np.isnan(hit_col))
        valid = np.isfinite(cold_col)
        assert float(np.max(np.abs(cold_col[valid] - hit_col[valid]))) == 0.0

        # 变更 raw_close 后自然失效并重算
        df_changed_raw = df.with_columns((pl.col("raw_close") + 1.0).alias("raw_close"))
        _ = materialize_scoring_columns(df_changed_raw, [fid])
        assert mc.stats()["miss"] == 2
    finally:
        unregister_factor(fid)
        mc.reset_default_cache()


def test_matrix_cache_key_supports_object_dtype_timestamps_and_arrays() -> None:
    """[P2-3] timestamps=list[datetime.date] 与 object dtype 数组可安全生成确定性指纹并感知变化。"""
    cache = FactorMaterializeCache(min_rows=0, max_entries=8, max_bytes=1024 * 1024)
    dates_a = [date(2024, 5, 1), date(2024, 5, 2)]
    dates_b = [date(2024, 5, 1), date(2024, 5, 3)]
    close = np.array([[10.0, 20.0], [11.0, 21.0]], dtype=np.float32)
    tags_a = np.array([["A", None], ["B", "C"]], dtype=object)
    tags_b = np.array([["A", "X"], ["B", "C"]], dtype=object)

    k1 = cache.matrix_cache_key(
        "f_obj",
        "close",
        1,
        timestamps=dates_a,
        symbols=("000001.SZ", "600519.SH"),
        arrays={"close": close, "tags": tags_a},
    )
    k1_repeat = cache.matrix_cache_key(
        "f_obj",
        "close",
        1,
        timestamps=dates_a,
        symbols=("000001.SZ", "600519.SH"),
        arrays={"close": close, "tags": tags_a},
    )
    k2_dates = cache.matrix_cache_key(
        "f_obj",
        "close",
        1,
        timestamps=dates_b,
        symbols=("000001.SZ", "600519.SH"),
        arrays={"close": close, "tags": tags_a},
    )
    k3_tags = cache.matrix_cache_key(
        "f_obj",
        "close",
        1,
        timestamps=dates_a,
        symbols=("000001.SZ", "600519.SH"),
        arrays={"close": close, "tags": tags_b},
    )
    assert k1 is not None
    assert k1 == k1_repeat
    assert k1 != k2_dates
    assert k1 != k3_tags
