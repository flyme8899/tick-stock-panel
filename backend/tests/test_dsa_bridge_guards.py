"""Wave 1 PR-3: DSA 桥接层与狙击价位告警防呆单测（数值拒收、倒挂拦截、护栏一致性）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.custom.dsa import analysis_bridge as bridge
from app.custom.dsa import sniper_alerts as sniper
from app.custom.dsa.routes import SniperLineRequest, build_router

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
        " - 5",
        "−5",
        "－ 10.5",
        "– 8",
        "止损：-10元",
        "止损：- 10元",
        "1_000",
        "3.2万",
        "1.5亿",
        "12.5.6",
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
        (12.34567, 12.34567),
        ("1800", 1800.0),
        ("1,800.50元", 1800.5),
        ("理想买入点：1800元", 1800.0),
        ("次优买入点：95.5元（在MA10附近）", 95.5),
        ("MA5下方 18.25 元", 18.25),
    ],
)
def test_parse_positive_price_accepts_valid_inputs(raw, expected: float) -> None:
    assert bridge.parse_positive_price(raw) == expected


def test_validate_sniper_levels_compares_unrounded_floats() -> None:
    # 10.00002 > 10.00001 在原始浮点上合法，不得因先 round(4) 被误判为 10.0 >= 10.0
    ok = bridge.validate_sniper_levels({"ideal_buy": 10.00002, "stop_loss": 10.00001})
    assert ok["inverted"] is False
    assert ok["valid"] is True
    assert ok["levels"]["ideal_buy"] == 10.00002
    assert ok["levels"]["stop_loss"] == 10.00001

    # 10.00002 > 10.00001 作为 secondary_buy > ideal_buy 必须判倒挂，不得因 round(4) 放行
    inv = bridge.validate_sniper_levels({"ideal_buy": 10.00001, "secondary_buy": 10.00002})
    assert inv["inverted"] is True
    assert "inverted:secondary_buy>ideal_buy" in inv["rejected_reasons"]


def test_sniper_alerts_has_no_unused_validate_positive_finite_import() -> None:
    assert not hasattr(sniper, "validate_positive_finite")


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
        {"action": "卖出"},
        {"action": "观望"},
        {"action": "空仓"},
        {"decision_type": "减仓"},
        {"decision_type": "减持"},
        {"decision_type": "离场"},
        {"operation_advice": "大盘退潮，观望为主"},
        {"operation_advice": "空仓等待右侧信号"},
        {"operation_advice": "逢高减持"},
        {"operation_advice": "建议离场"},
        {"operation_advice": "暂不买入，等待企稳"},
        {"operation_advice": "不建议此时盲目买入"},
        {"operation_advice": "不宜高位追涨买入"},
        {"operation_advice": "勿轻率买入"},
        {"operation_advice": "Do not buy on rebound"},
        {"risk_veto": {"veto": True, "reason": "高位乖离过大"}},
        {"risk_veto": {"veto": "true", "reason": "字符串 true"}},
        {"risk_veto": {"veto": " 1 ", "reason": "字符串 1"}},
        {"risk_veto": {"veto": "YES", "reason": "字符串 yes"}},
        {"risk_veto": "true"},
        {"trigger": "risk_downgrade"},
        {"guardrail_downgraded": True},
        {"guardrail_downgraded": "true"},
        {"risk_downgraded": "1"},
        {"buy_softened": "yes"},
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


def test_false_string_veto_and_flags_do_not_suppress_legit_buy() -> None:
    legit = SimpleNamespace(
        success=True,
        code="600519",
        name="贵州茅台",
        risk_veto={"veto": "false", "reason": None},
        guardrail_downgraded="0",
        buy_softened="no",
        get_sniper_points=lambda: {"ideal_buy": 100.0, "stop_loss": 90.0, "take_profit": 120.0},
    )
    payload = bridge.sniper_payload(legit, query_id="q-false-flag", history_id=14)
    assert payload is not None
    assert payload["ideal_buy"] == 100.0


# ── P2-1：风控/非买入抑制导致新线为空时清理残留旧买入告警线 ──


@pytest.mark.parametrize(
    "followup_payload",
    [
        {"operation_advice": "卖出", "ideal_buy": 10.0, "stop_loss": None, "take_profit": None},
        {"operation_advice": "建议离场", "ideal_buy": None, "stop_loss": None, "take_profit": None},
        {"action": "空仓", "ideal_buy": 10.0, "secondary_buy": 9.5},
        {"risk_veto": {"veto": "true", "reason": "跌破支撑"}},
    ],
)
def test_guardrail_non_buy_clears_stale_buy_lines_when_no_new_lines_survive(
    tmp_path: Path, followup_payload: dict
) -> None:
    path = tmp_path / "lines.json"
    seed = {
        "symbol": "000001",
        "name": "平安银行",
        "analysis_id": "seed-buy",
        "analyzed_at": NOW.isoformat(timespec="seconds"),
        "ideal_buy": 10.0,
        "secondary_buy": 9.5,
        "stop_loss": 9.0,
        "take_profit": 12.0,
    }
    first = sniper.register(seed, now=NOW, path=path)
    assert first["replaced"] is True
    assert {r["kind"] for r in sniper.chart_levels("000001.SZ", now=NOW, path=path)} == {
        "buy",
        "secondary_buy",
        "stop",
        "target",
    }

    after = sniper.register(
        {
            "symbol": "000001",
            "name": "平安银行",
            "analysis_id": "sell-update",
            "analyzed_at": NOW.isoformat(timespec="seconds"),
            **followup_payload,
        },
        now=NOW,
        path=path,
    )
    assert after["replaced"] is True
    assert after.get("cleared_buy_lines") is True
    assert after["rejected"] is True
    remaining_kinds = {r["kind"] for r in sniper.chart_levels("000001.SZ", now=NOW, path=path)}
    assert "buy" not in remaining_kinds
    assert "secondary_buy" not in remaining_kinds
    assert remaining_kinds == {"stop", "target"}


# ── P1-1 & P1-2：FastAPI 路由级 POST /api/dsa/sniper-lines 集成与对抗测试 ──


def _route_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, Path]:
    path = tmp_path / "route_lines.json"
    monkeypatch.setattr(sniper, "lines_path", lambda: path)
    app = FastAPI()
    app.include_router(build_router())
    return TestClient(app), path


def test_route_sniper_lines_persists_secondary_buy_and_rejects_inversion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, path = _route_client(tmp_path, monkeypatch)
    fresh_ts = datetime.now(CN).isoformat(timespec="seconds")

    # 1) 正常登记含 secondary_buy
    ok_resp = client.post(
        "/api/dsa/sniper-lines",
        json={
            "symbol": "600519",
            "name": "贵州茅台",
            "analysis_id": "r1",
            "analyzed_at": fresh_ts,
            "ideal_buy": 100.0,
            "secondary_buy": 95.0,
            "stop_loss": 90.0,
            "take_profit": 120.0,
        },
    )
    assert ok_resp.status_code == 200
    body = ok_resp.json()
    assert body["replaced"] is True
    assert {row["kind"]: row["price"] for row in body["lines"]} == {
        "buy": 100.0,
        "secondary_buy": 95.0,
        "stop": 90.0,
        "target": 120.0,
    }

    # 2) secondary_buy=13 与 take_profit=12 倒挂拦截（不得被 Pydantic 静默丢弃 secondary_buy！）
    inv_resp = client.post(
        "/api/dsa/sniper-lines",
        json={
            "symbol": "600519",
            "name": "贵州茅台",
            "analysis_id": "r2",
            "analyzed_at": fresh_ts,
            "secondary_buy": 13.0,
            "take_profit": 12.0,
        },
    )
    assert inv_resp.status_code == 200
    inv_body = inv_resp.json()
    assert inv_body["replaced"] is False
    assert inv_body["rejected"] is True
    assert "inverted:take_profit<=secondary_buy" in inv_body["rejected_reasons"]

    # 3) 风控元数据透传：卖出建议清除旧 buy / secondary_buy
    guard_resp = client.post(
        "/api/dsa/sniper-lines",
        json={
            "symbol": "600519",
            "name": "贵州茅台",
            "analysis_id": "r3",
            "analyzed_at": fresh_ts,
            "ideal_buy": 100.0,
            "operation_advice": "卖出",
            "risk_veto": {"veto": "true", "reason": "跌破关键位"},
        },
    )
    assert guard_resp.status_code == 200
    guard_body = guard_resp.json()
    assert guard_body["replaced"] is True
    assert guard_body.get("cleared_buy_lines") is True
    kept = {row["kind"] for row in sniper.chart_levels("600519.SH", path=path)}
    assert "buy" not in kept and "secondary_buy" not in kept


@pytest.mark.parametrize(
    "raw_json",
    [
        '{"symbol": "000005", "ideal_buy": true}',
        '{"symbol": "000005", "ideal_buy": false}',
        '{"symbol": "000005", "stop_loss": true}',
        '{"symbol": "000005", "ideal_buy": true, "stop_loss": 9}',
        '{"symbol": "000005", "secondary_buy": true}',
        '{"symbol": "000005", "take_profit": false}',
        '{"symbol": "000005", "ideal_buy": NaN}',
        '{"symbol": "000005", "stop_loss": Infinity}',
        '{"symbol": "000005", "take_profit": -Infinity}',
        '{"symbol": "000005", "ideal_buy": "NaN"}',
        '{"symbol": "000005", "ideal_buy": "Inf"}',
        '{"symbol": "000005", "ideal_buy": -5}',
        '{"symbol": "000005", "ideal_buy": 0}',
        '{"symbol": "000005", "ideal_buy": " - 5"}',
        '{"symbol": "000005", "ideal_buy": "\\u22125"}',
        '{"symbol": "000005", "levels": {"ideal_buy": true}}',
    ],
)
def test_route_sniper_lines_rejects_bool_nonfinite_and_nonpositive_at_http_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw_json: str
) -> None:
    client, path = _route_client(tmp_path, monkeypatch)
    resp = client.post(
        "/api/dsa/sniper-lines",
        content=raw_json.encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 422, f"expected 422 for {raw_json}, got {resp.status_code}: {resp.text}"
    assert sniper.chart_levels("000005.SZ", path=path) == []


@pytest.mark.parametrize("bad_val", [True, False, float("nan"), float("inf"), float("-inf"), 0, -1.5, "NaN", "Inf"])
def test_sniper_line_request_model_rejects_bool_and_nonfinite_before_coercion(bad_val) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        SniperLineRequest.model_validate({"symbol": "000005", "ideal_buy": bad_val})
    with pytest.raises(ValidationError):
        SniperLineRequest.model_validate({"symbol": "000005", "stop_loss": bad_val})


# ── R3 [P2-1]：FastAPI 嵌套 levels 透传、倒挂拦截与 bool/NaN 422 拒收 ──


def test_route_sniper_lines_nested_levels_valid_inverted_and_422(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, path = _route_client(tmp_path, monkeypatch)
    fresh_ts = datetime.now(CN).isoformat(timespec="seconds")

    # 1) 合法嵌套 levels（顶层不传价位，不应被 None 遮蔽）
    ok_resp = client.post(
        "/api/dsa/sniper-lines",
        json={
            "symbol": "600519",
            "name": "贵州茅台",
            "analysis_id": "nested-ok",
            "analyzed_at": fresh_ts,
            "levels": {
                "ideal_buy": 100.0,
                "secondary_buy": 95.0,
                "stop_loss": 90.0,
                "take_profit": 120.0,
            },
        },
    )
    assert ok_resp.status_code == 200
    ok_body = ok_resp.json()
    assert ok_body["replaced"] is True
    assert ok_body["rejected"] is False
    assert {row["kind"]: row["price"] for row in ok_body["lines"]} == {
        "buy": 100.0,
        "secondary_buy": 95.0,
        "stop": 90.0,
        "target": 120.0,
    }

    # 2) 嵌套 levels 倒挂（secondary_buy=13 > take_profit=12）必须返回 rejected=True 且不覆盖旧线
    inv_resp = client.post(
        "/api/dsa/sniper-lines",
        json={
            "symbol": "600519",
            "name": "贵州茅台",
            "analysis_id": "nested-inv",
            "analyzed_at": fresh_ts,
            "ideal_buy": None,
            "levels": {
                "secondary_buy": 13.0,
                "take_profit": 12.0,
            },
        },
    )
    assert inv_resp.status_code == 200
    inv_body = inv_resp.json()
    assert inv_body["replaced"] is False
    assert inv_body["rejected"] is True
    assert "inverted:take_profit<=secondary_buy" in inv_body["rejected_reasons"]
    assert {row["kind"]: row["price"] for row in sniper.chart_levels("600519.SH", path=path)} == {
        "buy": 100.0,
        "secondary_buy": 95.0,
        "stop": 90.0,
        "target": 120.0,
    }

    # 3) 嵌套 levels 含 bool / NaN 必须返回 HTTP 422
    for raw_json in (
        '{"symbol": "600519", "levels": {"ideal_buy": true}}',
        '{"symbol": "600519", "levels": {"stop_loss": "NaN"}}',
        '{"symbol": "600519", "levels": {"take_profit": NaN}}',
    ):
        bad_resp = client.post(
            "/api/dsa/sniper-lines",
            content=raw_json.encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        assert bad_resp.status_code == 422, f"expected 422 for {raw_json}, got {bad_resp.status_code}"


# ── R3 [P2-2]：中文买点纪律文案放行 vs 纯非买/追高警示/离场抑制 ──


@pytest.mark.parametrize(
    "advice",
    [
        "回调买入，切勿追高",
        "低吸买入，不要追高",
        "逢低买，勿追高",
        "建议买入，跌破95止损离场",
        "分批买入，跌破MA20止损离场",
    ],
)
def test_chinese_buy_advice_with_chase_caution_or_stop_loss_exit_is_allowed(advice: str) -> None:
    res = SimpleNamespace(
        success=True,
        code="600519",
        name="贵州茅台",
        operation_advice=advice,
        get_sniper_points=lambda: {"ideal_buy": 100.0, "stop_loss": 95.0, "take_profit": 120.0},
    )
    payload = bridge.sniper_payload(res, query_id="q-zh-buy", history_id=31)
    assert payload is not None
    assert payload["ideal_buy"] == 100.0
    assert payload["stop_loss"] == 95.0
    assert payload["take_profit"] == 120.0
    assert not payload.get("rejected_reasons")


@pytest.mark.parametrize(
    "advice",
    [
        "切勿追高",
        "不要追高",
        "勿追高",
        "建议离场",
        "不建议追高买入",
        "卖出离场",
        "清仓离场",
    ],
)
def test_chinese_non_buy_or_pure_chase_caution_suppresses_buy(advice: str) -> None:
    res = SimpleNamespace(
        success=True,
        code="600519",
        name="贵州茅台",
        operation_advice=advice,
        get_sniper_points=lambda: {"ideal_buy": 100.0, "stop_loss": 95.0, "take_profit": 120.0},
    )
    payload = bridge.sniper_payload(res, query_id="q-zh-block", history_id=32)
    assert payload is not None
    assert payload["ideal_buy"] is None
    assert payload["stop_loss"] == 95.0
    assert payload["take_profit"] == 120.0
    assert any(r.startswith("guardrail_suppressed_buy:") for r in payload.get("rejected_reasons", []))
