"""Wave 1 PR-3: DSA 桥接层与狙击价位告警防呆单测（数值拒收、倒挂拦截、护栏一致性）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.custom.dsa import analysis_bridge as bridge
from app.custom.dsa import sniper_alerts as sniper

CN = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 26, 10, 30, tzinfo=CN)


@pytest.mark.parametrize(
    "bad_value",
    [
        True,
        False,
        None,
        0,
        0.0,
        -1,
        -10.5,
        float("nan"),
        float("inf"),
        float("-inf"),
        "NaN",
        "nan",
        "Inf",
        "-Inf",
        "infinity",
        "true",
        "False",
        "0",
        "-10.5",
        "止损：-10元",
        "5%",
        "-3.5%",
        "1e309",
        "MA5附近",
        "无法解析文本",
        "",
        "-",
        "N/A",
        {"price": 10},
        [10.0],
    ],
)
def test_parse_positive_price_rejects_invalid_values(bad_value) -> None:
    assert bridge.parse_positive_price(bad_value) is None


@pytest.mark.parametrize(
    "raw,expected",
    [
        (100, 100.0),
        (12.34567, 12.3457),
        ("1800", 1800.0),
        ("1,800.50元", 1800.5),
        ("理想买入点：1800元", 1800.0),
        ("次优买入点：95.5元（在MA10附近）", 95.5),
        ("MA5下方 18.25 元", 18.25),
    ],
)
def test_parse_positive_price_accepts_valid_inputs(raw, expected: float) -> None:
    assert bridge.parse_positive_price(raw) == expected


@pytest.mark.parametrize(
    "bad_value",
    [True, False, None, 0, -5, float("nan"), float("inf"), float("-inf"), "NaN", "Inf", "true", "abc"],
)
def test_validate_positive_finite_rejects_bool_nonfinite_and_nonpositive(bad_value) -> None:
    assert bridge.is_positive_finite(bad_value) is False
    with pytest.raises(ValueError):
        bridge.validate_positive_finite(bad_value, field_name="threshold")


def test_validate_positive_finite_accepts_positive_numbers() -> None:
    assert bridge.is_positive_finite(12.5) is True
    assert bridge.validate_positive_finite(12.5, field_name="threshold") == 12.5
    assert bridge.validate_positive_finite("12.5", field_name="threshold") == 12.5


@pytest.mark.parametrize(
    "levels,expected_reason",
    [
        ({"ideal_buy": 100, "stop_loss": 100, "take_profit": 120}, "inverted:stop_loss>=ideal_buy"),
        ({"ideal_buy": 100, "stop_loss": 105, "take_profit": 120}, "inverted:stop_loss>=ideal_buy"),
        (
            {"ideal_buy": 100, "secondary_buy": 95, "stop_loss": 95, "take_profit": 120},
            "inverted:stop_loss>=secondary_buy",
        ),
        (
            {"ideal_buy": 100, "secondary_buy": 95, "stop_loss": 98, "take_profit": 120},
            "inverted:stop_loss>=secondary_buy",
        ),
        (
            {"ideal_buy": 100, "secondary_buy": 102, "stop_loss": 90, "take_profit": 120},
            "inverted:secondary_buy>ideal_buy",
        ),
        ({"ideal_buy": 100, "stop_loss": 90, "take_profit": 100}, "inverted:take_profit<=ideal_buy"),
        ({"ideal_buy": 100, "stop_loss": 90, "take_profit": 95}, "inverted:take_profit<=ideal_buy"),
        ({"ideal_buy": None, "stop_loss": 100, "take_profit": 100}, "inverted:take_profit<=stop_loss"),
        ({"ideal_buy": None, "stop_loss": 100, "take_profit": 90}, "inverted:take_profit<=stop_loss"),
        (
            {"ideal_buy": None, "secondary_buy": 95, "stop_loss": 90, "take_profit": 94},
            "inverted:take_profit<=secondary_buy",
        ),
    ],
)
def test_inverted_sniper_levels_are_rejected_in_bridge_and_alerts(
    tmp_path: Path, levels: dict, expected_reason: str
) -> None:
    validation = bridge.validate_sniper_levels(levels)
    assert validation["inverted"] is True
    assert validation["valid"] is False
    assert expected_reason in validation["rejected_reasons"]

    result = SimpleNamespace(
        success=True,
        code="600519",
        name="贵州茅台",
        dashboard={"battle_plan": {"sniper_points": levels}},
    )
    assert bridge.sniper_payload(result, query_id="q-inv", history_id=11) is None

    path = tmp_path / "lines.json"
    seed = {
        "symbol": "600519",
        "name": "贵州茅台",
        "analysis_id": "seed",
        "analyzed_at": NOW.isoformat(timespec="seconds"),
        "ideal_buy": 100,
        "stop_loss": 90,
        "take_profit": 120,
    }
    first = sniper.register(seed, now=NOW, path=path)
    assert first["replaced"] is True

    bad_payload = {
        "symbol": "600519",
        "name": "贵州茅台",
        "analysis_id": "bad",
        "analyzed_at": NOW.isoformat(timespec="seconds"),
        **levels,
    }
    rejected = sniper.register(bad_payload, now=NOW, path=path)
    assert rejected["replaced"] is False
    assert rejected["rejected"] is True
    assert expected_reason in rejected["rejected_reasons"]
    kept = {row["kind"]: row["price"] for row in sniper.chart_levels("600519.SH", now=NOW, path=path)}
    assert kept == {"buy": 100.0, "stop": 90.0, "target": 120.0}


def test_valid_levels_including_secondary_buy_pass_bridge_and_alerts(tmp_path: Path) -> None:
    points = {
        "ideal_buy": "理想买入点：100元",
        "secondary_buy": "次优买入点：95元（MA10附近）",
        "stop_loss": "90元",
        "take_profit": "120元",
    }
    result = SimpleNamespace(
        success=True,
        code="600519",
        name="贵州茅台",
        action="buy",
        dashboard={"battle_plan": {"sniper_points": points}},
    )
    payload = bridge.sniper_payload(result, query_id="q-ok", history_id=42)
    assert payload is not None
    assert payload["ideal_buy"] == 100.0
    assert payload["secondary_buy"] == 95.0
    assert payload["stop_loss"] == 90.0
    assert payload["take_profit"] == 120.0

    path = tmp_path / "lines.json"
    saved = sniper.register(payload, now=NOW, path=path)
    assert saved["replaced"] is True
    assert saved["rejected"] is False
    assert saved["rejected_reasons"] == []
    levels = {row["kind"]: row["price"] for row in sniper.chart_levels("600519.SH", now=NOW, path=path)}
    assert levels == {"buy": 100.0, "secondary_buy": 95.0, "stop": 90.0, "target": 120.0}


def test_bool_and_nonfinite_payload_fields_are_rejected_with_traceable_reasons(tmp_path: Path) -> None:
    path = tmp_path / "lines.json"
    payload = {
        "symbol": "600519",
        "name": "贵州茅台",
        "analysis_id": "bad-num",
        "analyzed_at": NOW.isoformat(timespec="seconds"),
        "ideal_buy": True,
        "stop_loss": float("nan"),
        "take_profit": float("inf"),
    }
    res = sniper.register(payload, now=NOW, path=path)
    assert res["replaced"] is False
    assert res["rejected"] is True
    assert set(res["rejected_reasons"]) == {
        "invalid_price:ideal_buy",
        "invalid_price:stop_loss",
        "invalid_price:take_profit",
    }
    assert sniper.chart_levels("600519.SH", now=NOW, path=path) == []


@pytest.mark.parametrize(
    "meta",
    [
        {"decision_type": "hold"},
        {"decision_type": "wait"},
        {"action": "avoid"},
        {"action": "sell"},
        {"operation_advice": "大盘退潮，观望为主"},
        {"operation_advice": "暂不买入，等待企稳"},
        {"operation_advice": "Do not buy on rebound"},
        {"risk_veto": {"veto": True, "reason": "高位乖离过大"}},
        {"trigger": "risk_downgrade"},
        {"guardrail_downgraded": True},
        {"dashboard": {"daily_market_context_guardrail": {"adjustments": ["daily_market_context_buy_softened"]}}},
    ],
)
def test_guardrail_downgrade_or_non_buy_suppresses_buy_alert(tmp_path: Path, meta: dict) -> None:
    buy_only = SimpleNamespace(
        success=True,
        code="600519",
        name="贵州茅台",
        get_sniper_points=lambda: {"ideal_buy": 100.0, "secondary_buy": 95.0, "stop_loss": None, "take_profit": None},
        **meta,
    )
    assert bridge.sniper_payload(buy_only, query_id="q-guard", history_id=9) is None

    with_defense = SimpleNamespace(
        success=True,
        code="600519",
        name="贵州茅台",
        get_sniper_points=lambda: {"ideal_buy": 100.0, "stop_loss": 90.0, "take_profit": 120.0},
        **meta,
    )
    payload = bridge.sniper_payload(with_defense, query_id="q-def", history_id=10)
    assert payload is not None
    assert payload["ideal_buy"] is None
    assert payload["stop_loss"] == 90.0
    assert payload["take_profit"] == 120.0
    assert any(r.startswith("guardrail_suppressed_buy:") for r in payload.get("rejected_reasons", []))

    path = tmp_path / "lines.json"
    direct_payload = {
        "symbol": "600519",
        "name": "贵州茅台",
        "analysis_id": "g1",
        "analyzed_at": NOW.isoformat(timespec="seconds"),
        "ideal_buy": 100.0,
        "stop_loss": 90.0,
        "take_profit": 120.0,
        **meta,
    }
    saved = sniper.register(direct_payload, now=NOW, path=path)
    kinds = {row["kind"] for row in saved["lines"]}
    assert "buy" not in kinds
    assert kinds == {"stop", "target"}
    assert any(r.startswith("guardrail_suppressed_buy:") for r in saved["rejected_reasons"])


def test_buy_and_hold_advice_is_allowed_while_contradictory_negated_buy_is_blocked() -> None:
    legit = SimpleNamespace(
        success=True,
        code="600519",
        name="贵州茅台",
        decision_type="buy",
        operation_advice="逢低买入并持有",
        get_sniper_points=lambda: {"ideal_buy": 100.0, "stop_loss": 90.0, "take_profit": 120.0},
    )
    ok_payload = bridge.sniper_payload(legit, query_id="q-bh", history_id=12)
    assert ok_payload is not None
    assert ok_payload["ideal_buy"] == 100.0

    contradictory = SimpleNamespace(
        success=True,
        code="600519",
        name="贵州茅台",
        decision_type="buy",
        operation_advice="不建议买入，等待回踩确认",
        get_sniper_points=lambda: {"ideal_buy": 100.0, "stop_loss": None, "take_profit": None},
    )
    assert bridge.sniper_payload(contradictory, query_id="q-contra", history_id=13) is None


def test_evaluate_ignores_bool_and_nonfinite_prices_and_levels() -> None:
    lines = [
        {"symbol": "600519.SH", "name": "贵州茅台", "kind": "buy", "label": "理想买入", "price": 100.0, "analyzed_at": NOW.isoformat()},
        {"symbol": "600519.SH", "name": "贵州茅台", "kind": "stop", "label": "止损", "price": float("nan"), "analyzed_at": NOW.isoformat()},
        {"symbol": "600519.SH", "name": "贵州茅台", "kind": "target", "label": "目标价", "price": True, "analyzed_at": NOW.isoformat()},
    ]
    for bad_quote in (True, False, float("nan"), float("inf"), float("-inf"), -10.0, 0.0):
        triggers, prev, fired = sniper.evaluate(
            lines,
            {"600519.SH": bad_quote},  # type: ignore[dict-item]
            {"600519.SH": 110.0},
            {},
            NOW,
        )
        assert triggers == []
        assert prev["600519.SH"] == 110.0
        assert fired == {}

    triggers, prev, fired = sniper.evaluate(
        lines,
        {"600519.SH": 99.0},
        {"600519.SH": float("nan")},
        {},
        NOW,
        gap_from={"600519.SH": True},  # type: ignore[dict-item]
    )
    assert triggers == []
    assert prev["600519.SH"] == 99.0
    assert fired == {}
