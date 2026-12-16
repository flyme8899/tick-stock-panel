"""Batch 2A: 回测公开请求模型的数值边界（NaN/Infinity / 合理区间）。

入口即 422，避免 NaN/Infinity 或离谱费率/资金流进 Polars / 撮合引擎。
"""
from __future__ import annotations

import math

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api import backtest as backtest_api

_STRATEGY_BASE = {"strategy_id": "ma_golden_cross", "symbols": ["600519.SH"]}
_FACTOR_MODELS = [
    (backtest_api.FactorBacktestRequest, {"factor_name": "rsi"}),
    (backtest_api.FactorBatchRequest, {"factor_names": ["rsi"]}),
    (backtest_api.FactorJobRequest, {"kind": "factor", "factor_name": "rsi"}),
]


@pytest.mark.parametrize("field", ["fees_pct", "slippage_bps", "stop_loss_pct"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_backtest_request_rejects_non_finite(field: str, value: float) -> None:
    with pytest.raises(ValidationError):
        backtest_api.BacktestRequest.model_validate(
            {"symbols": ["600519.SH"], field: value}
        )


@pytest.mark.parametrize(
    "field,value",
    [
        ("fees_pct", -0.0001),
        ("fees_pct", 0.051),
        ("slippage_bps", -1),
        ("slippage_bps", 501),
        ("stop_loss_pct", -0.01),
        ("stop_loss_pct", 1.01),
        ("max_hold_days", 0),
        ("max_hold_days", 2501),
    ],
)
def test_backtest_request_rejects_out_of_range(field: str, value: float) -> None:
    with pytest.raises(ValidationError):
        backtest_api.BacktestRequest.model_validate(
            {"symbols": ["600519.SH"], field: value}
        )


def test_backtest_request_accepts_valid_boundaries() -> None:
    low = backtest_api.BacktestRequest.model_validate({
        "symbols": ["600519.SH"],
        "fees_pct": 0.0,
        "slippage_bps": 0.0,
        "stop_loss_pct": 0.0,
        "max_hold_days": 1,
    })
    high = backtest_api.BacktestRequest.model_validate({
        "symbols": ["600519.SH"],
        "fees_pct": 0.05,
        "slippage_bps": 500.0,
        "stop_loss_pct": 1.0,
        "max_hold_days": 2500,
    })
    assert low.fees_pct == 0.0 and high.slippage_bps == 500.0


@pytest.mark.parametrize("model_cls,base", _FACTOR_MODELS)
@pytest.mark.parametrize(
    "field,value",
    [
        ("fees_pct", float("nan")),
        ("fees_pct", float("inf")),
        ("fees_pct", -0.0001),
        ("fees_pct", 0.051),
        ("slippage_bps", float("nan")),
        ("slippage_bps", float("inf")),
        ("slippage_bps", 501),
    ],
)
def test_factor_requests_reject_non_finite_or_out_of_range(
    model_cls, base: dict, field: str, value: float
) -> None:
    with pytest.raises(ValidationError):
        model_cls.model_validate({**base, field: value})


@pytest.mark.parametrize("model_cls,base", _FACTOR_MODELS)
def test_factor_requests_keep_defaults(model_cls, base: dict) -> None:
    req = model_cls.model_validate(base)
    assert req.fees_pct == 0.0002
    assert req.slippage_bps == 5.0


def test_strategy_request_defaults_match_frontend() -> None:
    req = backtest_api.StrategyBacktestRequest.model_validate(_STRATEGY_BASE)

    assert req.fees_pct == 0.0002
    assert req.commission_pct == 0.00025
    assert req.stamp_tax_pct == 0.0005
    assert req.slippage_bps == 5.0
    assert req.max_positions == 10
    assert req.max_exposure_pct == 1.0
    assert req.initial_capital == 1_000_000.0
    assert req.holding_days == 5
    assert req.volume_limit is None
    assert req.min_confirm == 0
    assert backtest_api.OverlayChild(strategy_id="a").weight == 1.0


@pytest.mark.parametrize(
    "field",
    [
        "fees_pct",
        "commission_pct",
        "stamp_tax_pct",
        "slippage_bps",
        "max_exposure_pct",
        "initial_capital",
        "volume_limit",
    ],
)
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_strategy_request_rejects_non_finite(field: str, value: float) -> None:
    with pytest.raises(ValidationError):
        backtest_api.StrategyBacktestRequest.model_validate({**_STRATEGY_BASE, field: value})


@pytest.mark.parametrize(
    "field,value",
    [
        ("fees_pct", -0.0001),
        ("fees_pct", 0.051),
        ("commission_pct", -0.0001),
        ("commission_pct", 0.051),
        ("stamp_tax_pct", -0.0001),
        ("stamp_tax_pct", 0.051),
        ("slippage_bps", -1),
        ("slippage_bps", 501),
        ("max_positions", 0),
        ("max_positions", 1001),
        ("max_exposure_pct", -0.01),
        ("max_exposure_pct", 1.01),
        ("initial_capital", 0),
        ("initial_capital", -1),
        ("initial_capital", 1e13),
        ("holding_days", 0),
        ("holding_days", 2501),
        ("volume_limit", -0.01),
        ("volume_limit", 1.01),
        ("min_confirm", -1),
        ("min_confirm", 101),
    ],
)
def test_strategy_request_rejects_out_of_range(field: str, value: float) -> None:
    with pytest.raises(ValidationError):
        backtest_api.StrategyBacktestRequest.model_validate({**_STRATEGY_BASE, field: value})


@pytest.mark.parametrize("field", ["params", "overrides", "regime_filter"])
@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_strategy_request_rejects_non_finite_nested_mapping(field: str, bad: float) -> None:
    payload = {**_STRATEGY_BASE, field: {"nested": [bad]}}
    with pytest.raises(ValidationError):
        backtest_api.StrategyBacktestRequest.model_validate(payload)


@pytest.mark.parametrize(
    "overrides",
    [
        {"fees_pct": 0.0},
        {"fees_pct": 0.05},
        {"commission_pct": None},
        {"commission_pct": 0.0},
        {"stamp_tax_pct": 0.0},
        {"slippage_bps": 0},
        {"slippage_bps": 500},
        {"max_positions": 1},
        {"max_positions": 1000},
        {"max_exposure_pct": 0.0},
        {"max_exposure_pct": 1.0},
        {"initial_capital": 1.0},
        {"initial_capital": 1e12},
        {"holding_days": 1},
        {"holding_days": 2500},
        {"volume_limit": 0.0},
        {"volume_limit": 1.0},
        {"min_confirm": 0},
        {"min_confirm": 100},
        {"overlay_children": [{"strategy_id": "a", "weight": 0.0}]},
        {"overlay_children": [{"strategy_id": "a", "weight": 100.0}]},
    ],
)
def test_strategy_request_accepts_boundary_values(overrides: dict) -> None:
    req = backtest_api.StrategyBacktestRequest.model_validate({**_STRATEGY_BASE, **overrides})
    assert req.strategy_id == "ma_golden_cross"


@pytest.mark.parametrize("weight", [float("nan"), float("inf"), -0.1, 100.1])
def test_overlay_child_rejects_bad_weight(weight: float) -> None:
    with pytest.raises(ValidationError):
        backtest_api.OverlayChild.model_validate({"strategy_id": "a", "weight": weight})


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(backtest_api.router)
    return TestClient(app)


@pytest.mark.parametrize(
    "path,body",
    [
        ("/api/backtest/run", '{"symbols":["600519.SH"],"fees_pct":NaN}'),
        ("/api/backtest/run", '{"symbols":["600519.SH"],"fees_pct":Infinity}'),
        ("/api/backtest/strategy/run", '{"strategy_id":"ma_golden_cross","initial_capital":NaN}'),
        ("/api/backtest/strategy/run", '{"strategy_id":"ma_golden_cross","initial_capital":Infinity}'),
        ("/api/backtest/strategy/run", '{"strategy_id":"ma_golden_cross","slippage_bps":Infinity}'),
        ("/api/backtest/strategy/run", '{"strategy_id":"ma_golden_cross","overrides":{"keep":NaN}}'),
        ("/api/backtest/factor/run", '{"factor_name":"rsi","fees_pct":NaN}'),
        ("/api/backtest/factor/batch", '{"factor_names":["rsi"],"slippage_bps":Infinity}'),
        ("/api/backtest/factor/runs", '{"kind":"factor","factor_name":"rsi","fees_pct":NaN}'),
    ],
)
def test_http_rejects_non_finite_with_422(client: TestClient, path: str, body: str) -> None:
    resp = client.post(path, content=body.encode(), headers={"content-type": "application/json"})
    assert resp.status_code == 422, resp.text


def test_http_rejects_out_of_range_with_422(client: TestClient) -> None:
    resp = client.post(
        "/api/backtest/strategy/run",
        json={**_STRATEGY_BASE, "initial_capital": 0, "max_positions": 5000},
    )
    assert resp.status_code == 422, resp.text


def test_http_accepts_frontend_default_payload_shape(client: TestClient) -> None:
    """边界只拦非法值：合法默认入参必须通过校验（不触发真实回测）。"""
    req = backtest_api.StrategyBacktestRequest.model_validate({
        **_STRATEGY_BASE,
        "start": "2026-11-01",
        "end": "2026-12-01",
        "params": {"fast": 5},
        "overrides": {"max_hold_days": 10},
    })
    assert math.isfinite(req.initial_capital)
