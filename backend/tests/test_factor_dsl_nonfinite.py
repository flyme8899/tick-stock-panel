"""DSL 截面/滚动算子对 NaN/±inf 的统一处理 (Item 51)。

口径: NaN 与 ±inf 一律视作缺失 (null)。截面算子只在有限值内统计并以 null
输出非有限样本; 时序窗口遇到非有限值输出 null, 不把 NaN/inf 传播到后续;
常量窗口 ts_corr 为 null、ts_cov 为 0; 任意表达式最终输出只含有限值或 null。
"""
from __future__ import annotations

import math
from datetime import date, timedelta

import polars as pl
import pytest

from app.factors import dsl as factor_dsl
from app.factors import store
from app.factors.dsl import FACTOR_COLUMN, compile_formula
from app.factors.registry import get_factor, unregister_factor
from app.strategy import scoring

NAN = float("nan")
INF = float("inf")
NINF = float("-inf")
SENTINELS = pytest.mark.parametrize("bad", [NAN, INF, NINF], ids=["nan", "inf", "-inf"])


def _eval(formula: str, panel: pl.DataFrame) -> list[float | None]:
    compiled = compile_formula(formula)
    assert compiled.ok, [error.to_dict() for error in compiled.errors]
    assert compiled.frame_transform is not None
    out = compiled.frame_transform(panel)
    assert out is not None
    assert FACTOR_COLUMN in out.columns
    return out[FACTOR_COLUMN].to_list()


def _assert_finite_or_none(values: list[float | None], label: str = "") -> None:
    for value in values:
        assert value is None or math.isfinite(value), f"{label}: 非有限值泄漏 {value!r}"


def _frame(rows: list[dict]) -> pl.DataFrame:
    frame = pl.DataFrame(rows)
    return frame.with_columns(
        pl.col("open").cast(pl.Float64),
        pl.col("high").cast(pl.Float64),
        pl.col("low").cast(pl.Float64),
        pl.col("close").cast(pl.Float64),
        pl.col("volume").cast(pl.Float64),
        pl.col("amount").cast(pl.Float64),
        pl.col("raw_close").cast(pl.Float64),
    ).sort(["symbol", "date"])


def _bars(
    closes: list[float],
    *,
    symbol: str = "AAA",
    volumes: list[float] | None = None,
) -> pl.DataFrame:
    rows = []
    for index, close in enumerate(closes):
        volume = 100.0 + index if volumes is None else volumes[index]
        rows.append({
            "symbol": symbol,
            "date": date(2026, 1, 1) + timedelta(days=index),
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "raw_close": close,
            "volume": volume,
            "amount": None if volume is None else close * volume,
        })
    return _frame(rows)


def _cross_panel(day_values: list[list[float]], *, columns: dict[str, list[list[float]]] | None = None) -> pl.DataFrame:
    """4 只股票 x N 日的截面面板; day_values[d][i] 为第 d 日第 i 只的 close。"""
    symbols = ("A", "B", "C", "D")
    rows = []
    for day, values in enumerate(day_values):
        assert len(values) == 4
        for index, close in enumerate(values):
            column_values = (
                {name: grid[day][index] for name, grid in columns.items()}
                if columns
                else {}
            )
            volume = column_values.get("volume", 100.0 + index)
            rows.append({
                "symbol": symbols[index],
                "date": date(2026, 1, 1) + timedelta(days=day),
                "open": column_values.get("open", close),
                "high": column_values.get("high", close),
                "low": column_values.get("low", close),
                "close": close,
                "raw_close": close,
                "volume": volume,
                "amount": close * volume,
            })
    # 按日期优先排序, 便于各用例用 [4:] 直接取最后一天的 4 只股票
    return _frame(rows).sort(["date", "symbol"])


def _last_day(panel: pl.DataFrame, values: list[float | None]) -> None:
    assert panel.height == len(values)


# ---------------------------------------------------------------- 截面算子

@SENTINELS
def test_rank_ignores_nonfinite_in_denominator(bad: float) -> None:
    panel = _cross_panel([[1.0, 2.0, 3.0, 4.0], [10.0, 20.0, bad, 30.0]])
    values = _eval("rank(close)", panel)[4:]
    # 三个有限值 10/20/30 在 3 个有限样本内排名, bad 为 null
    assert values[2] is None
    assert values[0] == pytest.approx(1 / 3)
    assert values[1] == pytest.approx(2 / 3)
    assert values[3] == pytest.approx(1.0)


@SENTINELS
def test_rank_all_nonfinite_cross_section_is_null(bad: float) -> None:
    panel = _cross_panel([[1.0, 2.0, 3.0, 4.0], [bad, NAN, INF, NINF]])
    assert _eval("rank(close)", panel)[4:] == [None, None, None, None]


def test_rank_single_finite_cross_section_is_one() -> None:
    panel = _cross_panel([[1.0, 2.0, 3.0, 4.0], [NAN, NINF, 5.0, INF]])
    assert _eval("rank(close)", panel)[4:] == [None, None, 1.0, None]


@SENTINELS
def test_zscore_ignores_nonfinite_members(bad: float) -> None:
    panel = _cross_panel([[1.0, 2.0, 3.0, 4.0], [10.0, 20.0, bad, 30.0]])
    values = _eval("zscore(close)", panel)[4:]
    # 有限子样本 [10, 20, 30]: mean=20, sample std=10
    assert values[2] is None
    assert values[0] == pytest.approx(-1.0)
    assert values[1] == pytest.approx(0.0)
    assert values[3] == pytest.approx(1.0)


def test_zscore_zero_variance_and_all_missing_are_null() -> None:
    const = _cross_panel([[1.0, 2.0, 3.0, 4.0], [7.0, 7.0, 7.0, 7.0]])
    assert _eval("zscore(close)", const)[4:] == [None, None, None, None]

    missing = _cross_panel([[1.0, 2.0, 3.0, 4.0], [NAN, INF, NINF, NAN]])
    assert _eval("zscore(close)", missing)[4:] == [None, None, None, None]

    single = _cross_panel([[1.0, 2.0, 3.0, 4.0], [NAN, NINF, 5.0, INF]])
    assert _eval("zscore(close)", single)[4:] == [None, None, None, None]


@SENTINELS
def test_winsorize_ignores_nonfinite_members(bad: float) -> None:
    panel = _cross_panel([[1.0, 2.0, 3.0, 4.0], [0.0, 10.0, 10.0, bad]])
    values = _eval("winsorize(close, 1)", panel)[4:]
    finite = [0.0, 10.0, 10.0]
    mean = sum(finite) / 3
    std = (sum((value - mean) ** 2 for value in finite) / 2) ** 0.5
    lower = mean - std
    assert values[3] is None
    assert values[0] == pytest.approx(min(max(0.0, lower), mean + std))
    assert values[1] == pytest.approx(10.0)
    assert values[2] == pytest.approx(10.0)


def test_winsorize_constant_and_all_missing() -> None:
    const = _cross_panel([[1.0, 2.0, 3.0, 4.0], [7.0, 7.0, 7.0, NAN]])
    assert _eval("winsorize(close, 3)", const)[4:] == [7.0, 7.0, 7.0, None]

    missing = _cross_panel([[1.0, 2.0, 3.0, 4.0], [NAN, INF, NINF, NAN]])
    assert _eval("winsorize(close, 3)", missing)[4:] == [None, None, None, None]


def test_cross_of_ts_does_not_leak_nonfinite() -> None:
    # 前 5 日平稳变化, 末日 A=NaN B=inf C=-inf D 仍有限
    days = [[10.0 + i, 20.0 + i, 30.0 + i, 40.0 + i] for i in range(5)]
    days.append([NAN, INF, NINF, 45.0])
    volumes = [[100.0 + i * (j + 1) for j in range(4)] for i in range(6)]
    panel = _cross_panel(days, columns={"volume": volumes})
    values = _eval("rank(ts_corr(close, volume, 3))", panel)
    _assert_finite_or_none(values, "rank(ts_corr)")
    last = values[20:]
    assert last[0] is None and last[1] is None and last[2] is None
    assert last[3] == pytest.approx(1.0)


@SENTINELS
def test_nested_zscore_of_division(bad: float) -> None:
    # zscore(close / volume): 一只坏值不污染其余有限值的截面均值/标准差
    closes = [[10.0, 20.0, 30.0, 40.0], [10.0, 20.0, bad, 40.0]]
    volumes = [[100.0, 100.0, 100.0, 100.0], [100.0, 100.0, 100.0, 100.0]]
    panel = _cross_panel(closes, columns={"volume": volumes})
    values = _eval("zscore(close / volume)", panel)[4:]
    assert values[2] is None
    finite = [0.1, 0.2, 0.4]
    mean = sum(finite) / 3
    std = (sum((value - mean) ** 2 for value in finite) / 2) ** 0.5
    assert values[0] == pytest.approx((0.1 - mean) / std)
    assert values[1] == pytest.approx((0.2 - mean) / std)
    assert values[3] == pytest.approx((0.4 - mean) / std)


# ---------------------------------------------------------------- 时序滚动算子

_WINDOW_OPS = [
    "ts_mean(close, 3)",
    "ts_std(close, 3)",
    "ts_std0(close, 3)",
    "ts_sum(close, 3)",
    "ts_max(close, 3)",
    "ts_min(close, 3)",
    "ts_rank(close, 3)",
    "ts_pctrank(close, 3)",
    "ts_zscore(close, 3)",
    "ts_quantile(close, 3, 0.5)",
    "ts_qlinear(close, 3, 0.5)",
    "ts_slope(close, 3)",
    "ts_rsquare(close, 3)",
    "ts_resi(close, 3)",
    "ts_argmax(close, 3)",
    "ts_argmin(close, 3)",
    "decay_linear(close, 3)",
    "ts_corr(close, volume, 3)",
    "ts_cov(close, volume, 3)",
]


@SENTINELS
@pytest.mark.parametrize("formula", _WINDOW_OPS)
def test_ts_window_with_nonfinite_is_null(formula: str, bad: float) -> None:
    closes = [1.0, 2.0, 3.0, bad, 5.0, 6.0, 7.0, 8.0]
    volumes = [2.0, 3.0, 4.0, 6.0, 7.0, 8.0, 9.0, 10.0]
    panel = _bars(closes, volumes=volumes)
    values = _eval(formula, panel)
    _assert_finite_or_none(values, formula)
    # 窗口 n=3 覆盖索引 2..4 时，包含坏值的 3/4/5 位置输出 null
    assert values[3] is None and values[4] is None and values[5] is None
    # 坏值滑出窗口后恢复有限值
    assert values[6] is not None and values[7] is not None


@SENTINELS
def test_ts_delay_and_delta_with_nonfinite(bad: float) -> None:
    panel = _bars([1.0, 2.0, 3.0, bad, 5.0, 6.0, 7.0])
    delayed = _eval("ts_delay(close, 1)", panel)
    _assert_finite_or_none(delayed, "ts_delay")
    assert delayed[3] == pytest.approx(3.0) and delayed[4] is None
    assert delayed[5] == pytest.approx(5.0)

    delta = _eval("ts_delta(close, 1)", panel)
    _assert_finite_or_none(delta, "ts_delta")
    assert delta[3] is None and delta[4] is None
    assert delta[5] == pytest.approx(1.0)


@SENTINELS
def test_ts_corr_second_series_nonfinite_or_null_empties_window(bad: float) -> None:
    closes = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0]
    volumes = [2.0, 3.0, 4.0, bad, 7.0, 8.0, 9.0, 10.0]
    panel = _bars(closes, volumes=volumes)
    values = _eval("ts_corr(close, volume, 3)", panel)
    _assert_finite_or_none(values, "ts_corr second")
    assert values[3:6] == [None, None, None]

    # 另一侧为 null 同样整窗为空 (不按有效配对缩窗); 边界与 Polars rolling 一致
    null_volume = [2.0, 3.0, 4.0, None, 7.0, 8.0, 9.0, 10.0]
    panel_null = _bars(closes, volumes=null_volume)  # type: ignore[arg-type]
    values_null = _eval("ts_corr(close, volume, 3)", panel_null)
    assert values_null[3:6] == [None, None, None]


def test_ts_corr_cov_constant_window() -> None:
    close = _bars([5.0, 5.0, 5.0, 5.0], volumes=[1.0, 2.0, 3.0, 4.0])
    corr = _eval("ts_corr(close, volume, 3)", close)
    _assert_finite_or_none(corr, "ts_corr const")
    assert corr == [None, None, None, None]

    cov = _eval("ts_cov(close, volume, 3)", close)
    _assert_finite_or_none(cov, "ts_cov const")
    assert cov[:2] == [None, None]
    assert cov[2] == pytest.approx(0.0)
    assert cov[3] == pytest.approx(0.0)

    # 两列都恒定: corr null, cov 0
    both = _bars([5.0, 5.0, 5.0], volumes=[2.0, 2.0, 2.0])
    assert _eval("ts_corr(close, volume, 3)", both)[2] is None
    assert _eval("ts_cov(close, volume, 3)", both)[2] == pytest.approx(0.0)


# ---------------------------------------------------------------- 非有限净化

@SENTINELS
def test_raw_and_arithmetic_outputs_sanitize_nonfinite(bad: float) -> None:
    panel = _bars([10.0, bad, 2.0])
    assert _eval("close", panel) == [10.0, None, 2.0]
    assert _eval("-close", panel) == [-10.0, None, -2.0]
    assert _eval("close + 1", panel) == [11.0, None, 3.0]
    assert _eval("close / 2", panel) == [5.0, None, 1.0]
    assert _eval("close / (close - close)", panel) == [None, None, None]


@SENTINELS
def test_math_functions_and_power_sanitize_nonfinite(bad: float) -> None:
    panel = _bars([10.0, bad, 0.0, 4.0])
    log_values = _eval("log(close)", panel)
    _assert_finite_or_none(log_values, "log")
    assert log_values[0] == pytest.approx(math.log(10.0))
    assert log_values[1:3] == [None, None]
    assert log_values[3] == pytest.approx(math.log(4.0))

    sqrt_panel = _bars([4.0, bad, -1.0, 9.0])
    sqrt_values = _eval("sqrt(close)", sqrt_panel)
    _assert_finite_or_none(sqrt_values, "sqrt")
    assert sqrt_values[0] == pytest.approx(2.0)
    assert sqrt_values[1] is None and sqrt_values[2] is None
    assert sqrt_values[3] == pytest.approx(3.0)

    power_values = _eval("power(close, 0.5)", sqrt_panel)
    _assert_finite_or_none(power_values, "power sqrt")
    assert power_values[0] == pytest.approx(2.0)
    assert power_values[1] is None and power_values[2] is None
    assert power_values[3] == pytest.approx(3.0)

    zero = _bars([0.0, bad, 2.0])
    inv_values = _eval("power(close, -1)", zero)
    _assert_finite_or_none(inv_values, "power -1")
    assert inv_values[0] is None and inv_values[1] is None
    assert inv_values[2] == pytest.approx(0.5)


def test_overflow_and_infinity_are_null() -> None:
    panel = _bars([1e200, 1.0, NAN, INF, NINF])
    values = _eval("close * close", panel)
    _assert_finite_or_none(values, "overflow")
    assert values[0] is None
    assert values[1] == pytest.approx(1.0)
    assert values[2:] == [None, None, None]

    huge = _bars([1e308, 0.0])
    assert _eval("close * 10", huge)[0] is None

    clamp_panel = _bars([10.0, NAN, INF, NINF, -1.0])
    clipped = _eval("clamp(close, 0, 5)", clamp_panel)
    _assert_finite_or_none(clipped, "clamp")
    assert clipped == [5.0, None, None, None, 0.0]

    abs_values = _eval("abs(close)", _bars([-3.0, NINF, INF, NAN]))
    assert abs_values == [3.0, None, None, None]


# ---------------------------------------------------------------- 策略评分端到端

def _pathological_panel() -> pl.DataFrame:
    rows = []
    start = date(2026, 1, 1)
    for symbol_index, symbol in enumerate(("AAA", "BBB", "CCC", "DDD")):
        price = 10.0 + symbol_index * 3
        for day in range(70):
            open_ = price
            close = price * (1.0 + ((day + symbol_index) % 5 - 2) * 0.01)
            high = max(open_, close) * 1.01
            low = min(open_, close) * 0.99
            volume = 1000.0 + day * 7 + symbol_index * 11
            if symbol == "BBB" and day in (20, 21):
                close = NAN if day == 20 else INF
            if symbol == "CCC" and day == 30:
                close = NINF
            if symbol == "DDD" and 10 <= day <= 25:
                # 常量窗口: ts_corr 方差为 0
                open_ = high = low = close = 12.0
            rows.append({
                "symbol": symbol,
                "date": start + timedelta(days=day),
                "open": open_,
                "high": high,
                "low": low,
                "close": close,
                "raw_close": close,
                "volume": volume,
                "amount": close * volume,
            })
            price = close if math.isfinite(close) else price
    return _frame(rows)


def _assert_frame_finite(frame: pl.DataFrame, columns: list[str], label: str) -> None:
    leaks = {}
    for name in columns:
        assert name in frame.columns, f"{label}: 缺少列 {name}"
        series = frame[name]
        bad = series.filter(series.is_not_null() & ~series.is_finite())
        if bad.len() > 0:
            leaks[name] = bad.to_list()[:3]
    assert leaks == {}, f"{label}: 非有限值泄漏 {leaks}"


def test_alpha158_group_has_no_nonfinite_leak() -> None:
    from app.factors.alpha158 import ALPHA158_IDS, compute_alpha158

    panel = _pathological_panel()
    out = compute_alpha158(panel, chunk_symbols=4)
    _assert_frame_finite(out, list(ALPHA158_IDS), "alpha158")


def test_gtja191_group_has_no_nonfinite_leak() -> None:
    from app.factors.gtja191 import GTJA191_IDS, compute_gtja191

    panel = _pathological_panel()
    out = compute_gtja191(panel, chunk_symbols=4)
    _assert_frame_finite(out, list(GTJA191_IDS), "gtja191")


def test_custom_factor_materialize_has_no_nonfinite_leak() -> None:
    factor_id = "uf_item51_corr"
    try:
        store.register_definition({
            "id": factor_id, "kind": "custom", "version": 1, "label": "常量窗口相关",
            "formula": "ts_corr(close, volume, 3)", "status": "draft",
        })
        panel = _bars([5.0, 5.0, 5.0, 5.0], volumes=[1.0, 2.0, 3.0, 4.0])
        out = scoring.materialize_scoring_columns(panel, [factor_id])
        _assert_frame_finite(out, [factor_id], "custom")
        assert out[factor_id].to_list() == [None, None, None, None]
    finally:
        if get_factor(factor_id) is not None:
            unregister_factor(factor_id)


def test_composite_zscore_ignores_nonfinite_member() -> None:
    factor_id = "cf_item51_nan"
    try:
        store.register_definition({
            "id": factor_id, "kind": "composite", "version": 1, "label": "复合 NaN",
            "members": {"close": 0.6, "volume": 0.4}, "status": "draft",
        })
        panel = _cross_panel(
            [[10.0, 20.0, NAN, INF], [12.0, 18.0, 25.0, 30.0]],
            columns={"volume": [[100.0, 200.0, 300.0, 400.0], [100.0, 200.0, 300.0, 400.0]]},
        )
        out = scoring.materialize_scoring_columns(panel, [factor_id])
        _assert_frame_finite(out, [factor_id], "composite")
        first_day = out.filter(pl.col("date") == date(2026, 1, 1))[factor_id].to_list()
        assert first_day[0] is not None and first_day[1] is not None
        assert first_day[2] is None and first_day[3] is None
    finally:
        if get_factor(factor_id) is not None:
            unregister_factor(factor_id)


# ---------------------------------------------------------------- Grok Bot 第二轮复核回归

@pytest.mark.parametrize(
    "finite_fn",
    [factor_dsl._finite_simple, scoring._finite_expr],
    ids=["dsl__finite_simple", "scoring__finite_expr"],
)
def test_finite_helpers_cast_boolean_int_and_float32(finite_fn) -> None:
    frame = pl.DataFrame({
        "flag": [True, False, None],
        "count": [5, -2, None],
        "ratio": pl.Series([1.5, NAN, None], dtype=pl.Float32),
    })
    out = frame.select(
        finite_fn(pl.col("flag")).alias("flag"),
        finite_fn(pl.col("count")).alias("count"),
        finite_fn(pl.col("ratio")).alias("ratio"),
    )
    assert out["flag"].dtype == pl.Float64
    assert out["count"].dtype == pl.Float64
    assert out["ratio"].dtype == pl.Float64
    assert out["flag"].to_list() == [1.0, 0.0, None]
    assert out["count"].to_list() == [5.0, -2.0, None]
    assert out["ratio"].to_list() == [1.5, None, None]


@pytest.mark.parametrize(
    "finite_fn",
    [factor_dsl._finite_simple, scoring._finite_expr],
    ids=["dsl__finite_simple", "scoring__finite_expr"],
)
def test_finite_helpers_sanitize_float64_nonfinite(finite_fn) -> None:
    frame = pl.DataFrame({"value": [1.0, NAN, INF, NINF, None]})
    out = frame.select(finite_fn(pl.col("value")).alias("value"))
    assert out["value"].dtype == pl.Float64
    assert out["value"].to_list() == [1.0, None, None, None, None]


def test_dsl_boolean_base_column_operand_is_sanitized_as_float() -> None:
    panel = pl.DataFrame({"turnover_rate": [True, False, None]})
    assert _eval("abs(turnover_rate)", panel) == [1.0, 0.0, None]
    values = _eval("turnover_rate", panel)
    assert values == [1.0, 0.0, None]


def test_safe_division_plan_does_not_expand_denominator() -> None:
    expression = factor_dsl._safe_div(pl.col("num"), pl.col("den"))
    serialized = expression.meta.serialize(format="json")
    assert serialized.count('"Column":"den"') == 1
    assert serialized.count('"Column":"num"') == 1


def test_safe_division_sanitizes_numerator_and_denominator() -> None:
    frame = pl.DataFrame({
        "num": [1.0, 1.0, 1.0, 1.0, 1.0, NAN, INF, NINF, 6.0],
        "den": [0.0, NAN, INF, NINF, 2.0, 1.0, 1.0, 1.0, 3.0],
    })
    out = frame.select(factor_dsl._safe_div(pl.col("num"), pl.col("den")).alias("ratio"))
    assert out["ratio"].to_list() == [None, None, None, None, 0.5, None, None, None, 2.0]


def test_safe_division_nested_formula_is_linear_and_finite() -> None:
    formula = "close / (close / (close / (close / (close / open))))"
    panel = _bars([2.0, 0.0, NAN, 4.0, 8.0]).with_columns(pl.lit(1.0).alias("open"))
    values = _eval(formula, panel)
    _assert_finite_or_none(values, formula)
    assert values[1] is None
    assert values[2] is None
    assert values[0] == pytest.approx(2.0)
    assert values[3] == pytest.approx(4.0)
    assert values[4] == pytest.approx(8.0)


def test_zscore_and_ts_zscore_reject_infinite_std() -> None:
    panel = _cross_panel([[1.0, 2.0, 3.0, 4.0], [1e200, -1e200, 0.0, 1.0]])
    assert _eval("zscore(close)", panel)[4:] == [None, None, None, None]

    single = _bars([1e200, -1e200, 0.0, 1.0])
    values = _eval("ts_zscore(close, 3)", single)
    _assert_finite_or_none(values, "ts_zscore")
    assert values[0] is None and values[1] is None
    assert values[2] is None


def test_winsorize_handles_infinite_std_without_invalid_clip() -> None:
    panel = _cross_panel([[1.0, 2.0, 3.0, 4.0], [1e200, -1e200, 0.0, 1.0]])
    values = _eval("winsorize(close, 3)", panel)[4:]
    assert values == pytest.approx([1e200, -1e200, 0.0, 1.0])


def test_composite_zscore_rejects_infinite_std() -> None:
    factor_id = "cf_item51_inf_std"
    try:
        store.register_definition({
            "id": factor_id, "kind": "composite", "version": 1, "label": "复合 inf std",
            "members": {"close": 0.6, "volume": 0.4}, "status": "draft",
        })
        panel = _cross_panel(
            [[1.0, 2.0, 3.0, 4.0], [1e200, -1e200, 0.0, 1.0]],
            columns={"volume": [
                [100.0, 200.0, 300.0, 400.0],
                [1e200, -1e200, 0.0, 1.0],
            ]},
        )
        out = scoring.materialize_scoring_columns(panel, [factor_id])
        _assert_frame_finite(out, [factor_id], "composite inf std")
        assert out.filter(pl.col("date") == date(2026, 1, 2))[factor_id].to_list() == [
            None, None, None, None,
        ]
    finally:
        if get_factor(factor_id) is not None:
            unregister_factor(factor_id)


def test_if_else_null_comparison_takes_otherwise_branch() -> None:
    start = date(2026, 1, 1)
    rows = []
    for index, close in enumerate([10.0, NAN, 8.0]):
        rows.append({
            "symbol": "AAA",
            "date": start + timedelta(days=index),
            "open": 9.0,
            "high": 10.0,
            "low": 8.0,
            "close": close,
            "raw_close": close,
            "volume": 100.0,
            "amount": 1000.0,
        })
    panel = _frame(rows)
    assert _eval("if_else(close > open, 1, 0)", panel) == [1.0, 0.0, 0.0]


def test_materialize_virtual_ret_skew_constant_window_is_null() -> None:
    panel = _bars([10.0] * 25)
    frame = scoring.materialize_scoring_columns(panel, {"ret_skew_20d"})
    _assert_frame_finite(frame, ["ret_skew_20d"], "ret_skew_20d constant window")
    assert frame["ret_skew_20d"].to_list()[-1] is None


def _virtual_dirty_panel() -> pl.DataFrame:
    start = date(2026, 1, 1)
    rows = []
    for symbol_index, symbol in enumerate(("AAA", "BBB", "CCC", "DDD")):
        price = 10.0 + symbol_index * 5
        for day in range(70):
            open_ = price
            close = price * (1.0 + ((day + symbol_index) % 7 - 3) * 0.008)
            high = max(open_, close) * 1.01
            low = min(open_, close) * 0.99
            volume = 1000.0 + day * 13 + symbol_index * 17
            turnover = 2.0 + (day % 5) * 0.4 + symbol_index
            ma5 = price * (1.0 + ((day + 1) % 5 - 2) * 0.005)
            if symbol == "BBB" and day in (20, 21, 22):
                close = (NAN, INF, NINF)[day - 20]
            if symbol == "CCC":
                if day in (30, 31):
                    volume = 0.0
                elif day == 32:
                    volume = INF
                elif day == 33:
                    turnover = 0.0
                elif day == 34:
                    turnover = INF
                elif day == 35:
                    turnover = -1.0
                elif day == 36:
                    turnover = NAN
                elif day == 37:
                    ma5 = 0.0
                elif day == 38:
                    ma5 = INF
            if symbol == "DDD" and 15 <= day <= 45:
                open_ = high = low = close = 12.0
                price = 12.0
            rows.append({
                "symbol": symbol,
                "date": start + timedelta(days=day),
                "open": open_,
                "high": high,
                "low": low,
                "close": close,
                "raw_close": close,
                "raw_high": high,
                "raw_low": low,
                "volume": volume,
                "amount": close * volume,
                "turnover_rate": turnover,
                "ma5": ma5,
            })
            if math.isfinite(close) and close > 0:
                price = close
    return _frame(rows)


def test_virtual_scoring_factors_sanitize_nonfinite() -> None:
    panel = _virtual_dirty_panel()
    names = [
        "vwap_bias", "ma5_bias", "amihud_20d", "log_float_mv",
        "downside_vol_20d", "max_ret_20d", "ret_skew_20d",
    ]
    frame = scoring.materialize_scoring_columns(panel, names)
    _assert_frame_finite(frame, names, "virtual scoring")
    ccc = frame.filter(pl.col("symbol") == "CCC")
    assert ccc.filter(pl.col("date") == date(2026, 1, 31))["vwap_bias"][0] is None
    assert ccc.filter(pl.col("date") == date(2026, 2, 7))["ma5_bias"][0] is None
    assert ccc.filter(pl.col("date") == date(2026, 2, 8))["ma5_bias"][0] is None
    ddd_tail = frame.filter(
        (pl.col("symbol") == "DDD") & (pl.col("date") == date(2026, 2, 15))
    )["ret_skew_20d"][0]
    assert ddd_tail is None


def test_turnover_z_rejects_infinite_std() -> None:
    start = date(2026, 1, 1)
    rows = []
    for day in range(65):
        turnover = 1e200 if day % 2 == 0 else -1e200
        rows.append({
            "symbol": "AAA",
            "date": start + timedelta(days=day),
            "open": 10.0,
            "high": 10.0,
            "low": 10.0,
            "close": 10.0,
            "raw_close": 10.0,
            "volume": 100.0,
            "amount": 1000.0,
            "turnover_rate": turnover,
        })
    panel = _frame(rows)
    frame = scoring.materialize_scoring_columns(panel, {"turnover_z_60d"})
    _assert_frame_finite(frame, ["turnover_z_60d"], "turnover_z_60d")
    assert frame["turnover_z_60d"].to_list()[-1] is None


def test_scoring_ratio_sanitizes_numerator_and_denominator() -> None:
    frame = pl.DataFrame({
        "num": [1.0, NAN, INF, NINF, 6.0, 1.0, 1.0, 1.0],
        "den": [0.0, 2.0, 2.0, 2.0, 3.0, NAN, INF, NINF],
    })
    out = frame.select(scoring._ratio(pl.col("num"), pl.col("den")).alias("ratio"))
    values = out["ratio"].to_list()
    assert values == [None, None, None, None, 2.0, None, None, None]
