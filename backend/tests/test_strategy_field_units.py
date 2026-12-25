"""change_pct 字段单位校验与内置策略兼容性测试。"""
from __future__ import annotations

import importlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api import strategy as strategy_api
from app.strategy.ai_generator import AIStrategyGenerator
from app.strategy.field_units import ratio_parameter, validate_change_params, validate_comparisons

_BUILTIN_DIR = Path(__file__).resolve().parents[1] / "app" / "strategy" / "builtin"


def test_ratio_parameter_respects_explicit_unit_and_ignores_precision_phrase() -> None:
    assert ratio_parameter({"id": "change_pct_min", "label": "最低涨幅"}) is True
    assert ratio_parameter({"id": "change_pct_min", "label": "涨幅下限（小数，0.03 表示 3%）"}) is True
    assert ratio_parameter({"id": "change_pct_min", "label": "涨幅下限（小数，0.03 表示 3％）"}) is True
    assert ratio_parameter({"id": "change_pct_max", "label": "涨幅（保留两位小数，单位为%）"}) is False
    assert ratio_parameter({"id": "change_pct_max", "label": "涨幅（%）", "unit": "ratio"}) is True
    assert ratio_parameter({"id": "change_pct_min", "label": "涨幅（小数）", "unit": "percent"}) is False


def test_validate_change_params_blocks_percent_values_on_ratio_param() -> None:
    meta = {
        "params": [
            {"id": "change_pct_min", "label": "涨幅下限（小数）", "unit": "ratio", "default": 0.03},
        ]
    }
    validate_change_params(meta, {"change_pct_min": 0.04})
    validate_change_params(meta, {"change_pct_min": -0.05})

    with pytest.raises(ValueError, match="按小数填写"):
        validate_change_params(meta, {"change_pct_min": 4})

    with pytest.raises(ValueError, match="按小数填写"):
        validate_change_params(meta, {"change_pct_min": True})

    with pytest.raises(ValueError, match="按小数填写"):
        validate_change_params(meta, {"change_pct_min": 10**400})

    pct_meta = {
        "params": [
            {"id": "change_pct_min", "label": "涨幅下限（%）", "default": 3.0},
        ]
    }
    validate_change_params(pct_meta, {"change_pct_min": 5.0})


def test_validate_comparisons_rejects_mismatched_units() -> None:
    bad_literal = '''
import polars as pl
META = {"id": "ai_bad1", "name": "t", "params": [], "scoring": {"change_pct": 1.0}}
def filter(df, params):
    return pl.col("change_pct") >= 3.0
'''
    with pytest.raises(ValueError, match="change_pct 单位不一致"):
        validate_comparisons(bad_literal, {"params": []})

    bad_percent_param_no_div = '''
import polars as pl
META = {"id": "ai_bad2", "name": "t", "params": [{"id": "min_pct", "label": "最低涨幅(%)", "default": 3.0}], "scoring": {"change_pct": 1.0}}
def filter(df, params):
    return pl.col("change_pct").ge(params.get("min_pct", 3.0))
'''
    with pytest.raises(ValueError, match="change_pct 单位不一致"):
        validate_comparisons(
            bad_percent_param_no_div,
            {"params": [{"id": "min_pct", "label": "最低涨幅(%)", "default": 3.0}]},
        )

    bad_scaled_with_decimal = '''
import polars as pl
META = {"id": "ai_bad3", "name": "t", "params": [], "scoring": {"change_pct": 1.0}}
def filter(df, params):
    return (pl.col("change_pct") * 100) >= 0.03
'''
    with pytest.raises(ValueError, match="change_pct 单位不一致"):
        validate_comparisons(bad_scaled_with_decimal, {"params": []})


def test_validate_comparisons_accepts_decimal_and_explicit_div100() -> None:
    good_decimal = '''
import polars as pl
META = {
    "id": "ai_ok1",
    "name": "ok",
    "params": [{"id": "change_pct_min", "label": "涨幅下限（小数，0.03 表示 3%）", "unit": "ratio", "default": 0.03}],
    "scoring": {"change_pct": 1.0},
}
def filter(df, params):
    return pl.col("change_pct") >= params.get("change_pct_min", 0.03)
'''
    gen = AIStrategyGenerator()
    res = gen.validate_code(good_decimal)
    assert res["valid"] is True, res["error"]

    good_div100 = '''
import polars as pl
META = {
    "id": "ai_ok2",
    "name": "ok2",
    "params": [{"id": "min_change_pct", "label": "最低涨幅(%)", "default": 2.0}],
    "scoring": {"change_pct": 1.0},
}
def filter(df, params):
    return pl.col("change_pct") >= float(params.get("min_change_pct", 2.0)) / 100.0
'''
    res2 = gen.validate_code(good_div100)
    assert res2["valid"] is True, res2["error"]


def test_ai_generator_marks_unit_error_for_structural_repair() -> None:
    bad_code = '''
import polars as pl
META = {
    "id": "ai_bad_unit",
    "name": "bad",
    "params": [{"id": "change_pct_min", "label": "涨幅下限", "default": 3.0}],
    "scoring": {"change_pct": 1.0},
}
def filter(df, params):
    return pl.col("change_pct") >= params.get("change_pct_min", 3.0)
'''
    gen = AIStrategyGenerator()
    result = gen.validate_code(bad_code)
    assert result["valid"] is False
    assert gen.needs_structural_repair(result) is True


def test_api_validate_change_param_overrides_returns_400() -> None:
    strategy = SimpleNamespace(
        meta={"params": [{"id": "change_pct_min", "label": "最低涨幅", "default": 0.03}]}
    )
    strategy_api._validate_change_param_overrides(strategy, {"params": {"change_pct_min": 0.05}})
    with pytest.raises(HTTPException) as exc_info:
        strategy_api._validate_change_param_overrides(strategy, {"params": {"change_pct_min": 5.0}})
    assert exc_info.value.status_code == 400

    with pytest.raises(HTTPException) as huge_exc:
        strategy_api._validate_change_param_overrides(
            strategy, {"params": {"change_pct_min": 10**400}},
        )
    assert huge_exc.value.status_code == 400


def test_all_builtin_strategies_pass_field_unit_validation() -> None:
    checked = 0
    for py_file in sorted(_BUILTIN_DIR.glob("*.py")):
        if py_file.name.startswith("_"):
            continue
        code = py_file.read_text(encoding="utf-8")
        mod = importlib.import_module(f"app.strategy.builtin.{py_file.stem}")
        meta = getattr(mod, "META", {})
        validate_comparisons(code, meta)
        checked += 1
    assert checked >= 15
