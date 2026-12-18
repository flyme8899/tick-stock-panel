"""告警/可回测信号二分元数据 (bar_state / evidence_class) 回归测试。

覆盖:
  - MonitorRuleEngine 全部真实 emit 构造点: date / sector / abnormal /
    通用规则 (price / market / signal 日线与分时 / strategy) /
    volume_delta (单条 + 批量) / ladder;
  - 既有 validation_status / validation_note 推送注记 (annotate_strategy_push)
    与 evidence_class 并存, 不互相取代;
  - quote_service._evaluate_monitors 真实路径: 落盘 alerts.jsonl 与广播给 SSE
    订阅者的 payload 携带完全一致的 bar_state / evidence_class。
"""
from __future__ import annotations

import json
from datetime import date as date_cls
from types import SimpleNamespace
from unittest.mock import patch

import polars as pl
import pytest

from app.services import alert_store
from app.strategy.monitor import MonitorRuleEngine, _alert_evidence_metadata


def _price_rule(**overrides) -> dict:
    rule = {
        "id": "r_px",
        "name": "价格提醒",
        "type": "price",
        "asset_type": "stock",
        "scope": "symbols",
        "symbols": ["600000.SH"],
        "logic": "and",
        "conditions": [{"field": "close", "op": ">=", "value": 10.0}],
        "cooldown_seconds": 3600,
        "severity": "info",
        "enabled": True,
    }
    rule.update(overrides)
    return rule


def _price_df() -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": ["600000.SH"],
        "close": [12.0],
        "change_pct": [0.05],
    })


def test_alert_evidence_metadata_covers_all_known_sources():
    assert _alert_evidence_metadata("date") == {
        "bar_state": "n/a",
        "evidence_class": "alert_only",
    }
    for source in ("price", "market", "signal", "ladder", "volume_delta", "sector", "abnormal"):
        assert _alert_evidence_metadata(source) == {
            "bar_state": "intraday_forming",
            "evidence_class": "alert_only",
        }
    assert _alert_evidence_metadata("strategy") == {
        "bar_state": "intraday_forming",
        "evidence_class": "backtestable_signal",
    }


def test_date_rule_emit_carries_metadata():
    rule = {
        "id": "r_date", "name": "到期", "type": "date", "scope": "symbols",
        "symbols": ["600000.SH"], "remind_date": "2026-08-28", "lead_days": 0,
        "cooldown_seconds": 86400, "severity": "info", "enabled": True,
    }
    eng = MonitorRuleEngine()
    eng.set_rules([rule])
    with patch("app.strategy.monitor.cn_today", return_value=date_cls(2026, 8, 28)):
        events = eng.evaluate_date_rules(now=1000.0)
    assert len(events) == 1
    ev = events[0]
    assert ev["source"] == "date"
    assert ev["bar_state"] == "n/a"
    assert ev["evidence_class"] == "alert_only"


def test_sector_rule_emit_carries_metadata():
    rule = {
        "id": "r_sec", "name": "板块", "type": "sector", "enabled": True,
        "sector_scope": "targets", "sector_trigger": "change_pct",
        "direction": "up", "threshold_pct": 1.0, "window_minutes": 5,
        "cooldown_seconds": 3600, "severity": "info",
        "sector_targets": [{
            "key": "index:000001.SH", "kind": "index",
            "name": "上证指数", "symbol": "000001.SH",
        }],
    }
    eng = MonitorRuleEngine()
    eng.set_rules([rule])
    snap_base = {
        "valid": True, "kind": "index", "name": "上证指数",
        "symbol": "000001.SH", "change_pct": 0.005,
    }
    assert eng._evaluate_sector_rule(rule, {"index:000001.SH": snap_base}, 1000.0) == []
    snap_hit = {**snap_base, "change_pct": 0.012}
    events = eng._evaluate_sector_rule(rule, {"index:000001.SH": snap_hit}, 1006.0)
    assert len(events) == 1
    ev = events[0]
    assert ev["source"] == "sector"
    assert ev["bar_state"] == "intraday_forming"
    assert ev["evidence_class"] == "alert_only"


def _abnormal_row(value: float) -> dict:
    return {
        "symbol": "600000.SH", "name": "浦发银行", "board": "主板",
        "st": False, "close": 10.0, "rt_pct": 0.05,
        "windows": {"3d": {"value": value, "threshold": 0.2, "closeness": value / 0.2}},
    }


def test_abnormal_rule_emit_carries_metadata():
    rule = {
        "id": "r_ab", "name": "异动", "type": "abnormal", "scope": "all",
        "symbols": [], "threshold_pct": 70, "direction": "both",
        "abnormal_window": "any", "cooldown_seconds": 3600, "severity": "warn",
        "enabled": True,
    }
    eng = MonitorRuleEngine()
    eng.set_rules([rule])
    assert eng.evaluate_abnormal([_abnormal_row(0.10)], now=1000.0) == []
    events = eng.evaluate_abnormal([_abnormal_row(0.16)], now=1006.0)
    assert len(events) == 1
    ev = events[0]
    assert ev["source"] == "abnormal"
    assert ev["bar_state"] == "intraday_forming"
    assert ev["evidence_class"] == "alert_only"


@pytest.mark.parametrize(
    ("rtype", "conditions", "extra_cols"),
    [
        ("price", [{"field": "close", "op": ">=", "value": 10.0}], {}),
        ("market", [{"field": "change_pct", "op": ">=", "value": 0.03}], {}),
        (
            "signal",
            [{"field": "signal_macd_golden", "op": "truth"}],
            {"signal_macd_golden": [True]},
        ),
        (
            "signal",
            [{"field": "csgi_fast_cross", "op": "truth"}],
            {"csgi_fast_cross": [True]},
        ),
    ],
)
def test_generic_rules_emit_alert_only_metadata(rtype, conditions, extra_cols):
    rule = _price_rule(id=f"r_{rtype}", type=rtype, conditions=conditions)
    df = pl.DataFrame({
        "symbol": ["600000.SH"], "close": [12.0], "change_pct": [0.05], **extra_cols,
    })
    eng = MonitorRuleEngine()
    eng.set_rules([rule])
    events = eng.evaluate(df, reset_strategy_results=False)
    assert len(events) == 1
    ev = events[0]
    assert ev["source"] == rtype
    assert ev["bar_state"] == "intraday_forming"
    assert ev["evidence_class"] == "alert_only"


def test_strategy_rule_emit_is_backtestable_and_keeps_validation_note():
    """strategy 事件标可回测信号，同时保留既有 validation_status 注记改写。"""
    from app.strategy.engine import StrategyResult

    results = [
        StrategyResult(as_of=date_cls(2026, 12, 17), strategy_id="s_demo", rows=[
            {"symbol": "600000.SH", "close": 10.0, "change_pct": 0.05},
        ], total=1, scores={}, entry_signal_hits=[], exit_signal_hits=[]),
        StrategyResult(as_of=date_cls(2026, 12, 17), strategy_id="s_demo", rows=[
            {"symbol": "600000.SH", "close": 10.0, "change_pct": 0.05},
        ], total=1, scores={},
            entry_signal_hits=[{"symbol": "600000.SH", "signals": ["signal_buy"]}],
            exit_signal_hits=[]),
    ]

    class _Strategy:
        def __init__(self):
            self.meta = {
                "id": "s_demo", "name": "示例策略",
                "validation_status": "reverse",
            }
            self.execution_backend = "polars_expr"
            self.filter_history_fn = None
            self.lookback_days = 1

    class _StrategyEngine:
        def get(self, strategy_id):
            return _Strategy()

        def run(self, strategy_id, context, **kwargs):
            return results.pop(0)

        def required_history_bars(self, ids, **kwargs):
            return 1

    rule = {
        "id": "r_strat", "name": "策略", "type": "strategy", "asset_type": "stock",
        "scope": "symbols", "symbols": ["600000.SH"], "strategy_id": "s_demo",
        "notify_events": ["buy_signal"], "conditions": [], "direction": "entry",
        "cooldown_seconds": 3600, "severity": "info", "enabled": True,
    }
    eng = MonitorRuleEngine()
    eng.set_strategy_engine(_StrategyEngine())
    eng.set_rules([rule])
    assert eng.evaluate(_price_df()) == []  # 首轮只记录 seen，不发事件
    events = eng.evaluate(_price_df())
    assert len(events) == 1
    ev = events[0]
    assert ev["source"] == "strategy"
    assert ev["bar_state"] == "intraday_forming"
    assert ev["evidence_class"] == "backtestable_signal"
    # 既有策略体检注记仍生效 (reverse 的买入推送改写为风险提示)。
    assert "风险提示" in ev["message"]
    assert "买入信号" not in ev["message"]


def test_volume_delta_single_and_batch_emit_metadata():
    rule = {
        "id": "r_vd", "name": "放量", "type": "volume_delta", "asset_type": "stock",
        "scope": "all", "enabled": True, "threshold_volume": 9000,
        "cooldown_seconds": 300, "severity": "warn",
    }
    single_df = pl.DataFrame({
        "symbol": ["600000.SH"], "close": [10.0], "change_pct": [0.05],
        "_volume_delta": [20000.0], "_volume_delta_span": [30.0],
    })
    eng = MonitorRuleEngine()
    eng.set_rules([rule])
    events = eng.evaluate(single_df)
    assert len(events) == 1
    assert events[0]["source"] == "volume_delta"
    assert events[0]["bar_state"] == "intraday_forming"
    assert events[0]["evidence_class"] == "alert_only"

    batch_size = 6
    batch_df = pl.DataFrame({
        "symbol": [f"6000{i:02d}.SH" for i in range(batch_size)],
        "close": [10.0] * batch_size,
        "change_pct": [0.05] * batch_size,
        "_volume_delta": [20000.0] * batch_size,
        "_volume_delta_span": [30.0] * batch_size,
    })
    eng_batch = MonitorRuleEngine()
    eng_batch.set_rules([rule])
    batch_events = eng_batch.evaluate(batch_df)
    assert len(batch_events) == 1
    batch_ev = batch_events[0]
    assert batch_ev["symbol"] == ""
    assert batch_ev["source"] == "volume_delta"
    assert batch_ev["bar_state"] == "intraday_forming"
    assert batch_ev["evidence_class"] == "alert_only"


def test_ladder_rule_emit_carries_metadata():
    rule = {
        "id": "r_ladder", "name": "炸板", "type": "ladder", "scope": "all",
        "metric": "sealed_vol", "threshold": 10000, "direction": "up",
        "cooldown_seconds": 600, "severity": "warn", "enabled": True,
    }
    df = pl.DataFrame({
        "symbol": ["600000.SH"], "close": [10.0], "change_pct": [0.05],
        "_sealed_vol": [5000.0],
    })
    eng = MonitorRuleEngine()
    eng.set_rules([rule])
    events = eng.evaluate(df)
    assert len(events) == 1
    ev = events[0]
    assert ev["source"] == "ladder"
    assert ev["bar_state"] == "intraday_forming"
    assert ev["evidence_class"] == "alert_only"


# ── 落盘与 SSE 广播通道一致性 ──────────────────────────────


class _Repo:
    def __init__(self, data_dir, today):
        self.store = SimpleNamespace(data_dir=data_dir)
        self._today = today

    def get_name_map(self, symbols=None):
        return {"600000.SH": "浦发银行"}

    def get_enriched_latest_asset(self, asset_type, refresh=True):
        if asset_type != "etf":
            return pl.DataFrame(), None
        return pl.DataFrame({
            "symbol": ["510300.SH"], "close": [4.2], "change_pct": [0.01],
        }), self._today


def _run_stock_round(tmp_path, engine, appended, broadcast, today):
    from app.services.quote_service import QuoteService

    repo = _Repo(tmp_path, today)
    svc = QuoteService.__new__(QuoteService)
    svc._repo = repo
    svc._app_state = SimpleNamespace(monitor_engine=engine, repo=repo)
    svc._abnormal_last_eval = 0.0
    stock_df = pl.DataFrame({
        "symbol": ["600000.SH"], "close": [12.0], "change_pct": [0.05],
    })
    real_append = alert_store.append_many

    def _append(data_dir, events):
        real_append(data_dir, events)
        appended.extend(events)

    with (
        patch.object(QuoteService, "_is_continuous_trading", return_value=True),
        patch.object(QuoteService, "_holiday_gate", return_value=True),
        patch.object(QuoteService, "get_enriched_today", return_value=(stock_df, today)),
        patch.object(QuoteService, "_inject_intraday_signals", side_effect=lambda df, e, at: df),
        patch.object(QuoteService, "_enrich_alerts_ext", lambda self, alerts: None),
        patch.object(QuoteService, "_broadcast_alerts", lambda self, alerts: broadcast.extend(alerts)),
        patch.object(QuoteService, "_maybe_send_system_notifications", lambda self, alerts: None),
        patch.object(QuoteService, "_maybe_send_webhook", lambda self, events, engine: None),
        patch("app.services.alert_store.append_many", _append),
        patch("app.services.quote_service.cn_today", return_value=today),
        patch("app.strategy.monitor.cn_today", return_value=today),
    ):
        svc._evaluate_monitors(stock_df, None)


def test_quote_service_persisted_and_sse_payload_share_alert_metadata(tmp_path):
    """真实 _evaluate_monitors 路径: alerts.jsonl 与 SSE 广播字段完全一致。"""
    today = date_cls(2026, 9, 18)
    date_rule = {
        "id": "r_date", "name": "到期", "type": "date", "scope": "symbols",
        "symbols": ["600000.SH"], "remind_date": today.isoformat(), "lead_days": 0,
        "cooldown_seconds": 86400, "severity": "info", "enabled": True,
    }
    engine = MonitorRuleEngine()
    engine.set_rules([_price_rule(), date_rule])
    appended: list[dict] = []
    broadcast: list[dict] = []

    _run_stock_round(tmp_path, engine, appended, broadcast, today)

    assert appended and broadcast

    def _meta_by_rule(events: list[dict]) -> set[tuple[str, str, str]]:
        return {(ev["rule_id"], ev["bar_state"], ev["evidence_class"]) for ev in events}

    expected = {
        ("r_px", "intraday_forming", "alert_only"),
        ("r_date", "n/a", "alert_only"),
    }
    assert _meta_by_rule(appended) == expected
    assert _meta_by_rule(broadcast) == expected
    assert _meta_by_rule(appended) == _meta_by_rule(broadcast)

    # alerts.jsonl 落盘记录同样带两字段。
    lines = (tmp_path / "user_data" / "alerts.jsonl").read_text(encoding="utf-8").splitlines()
    persisted = [json.loads(line) for line in lines if line.strip()]
    assert _meta_by_rule(persisted) == expected

    # SSE 广播 payload 与落盘记录逐条字段一致 (不只是集合相等)。
    def _by_rule(events: list[dict]) -> dict[str, tuple[str, str]]:
        return {
            ev["rule_id"]: (ev["bar_state"], ev["evidence_class"])
            for ev in events
        }

    assert _by_rule(broadcast) == _by_rule(persisted)


# ── 手工触发 trigger-ladder 与自动引擎 ladder 同源 ────────────


class _LadderRepo:
    def __init__(self, data_dir, today):
        self.store = SimpleNamespace(data_dir=data_dir)
        self._today = today

    def enriched_latest_date(self):
        return self._today

    def get_enriched_latest(self):
        return pl.DataFrame({
            "symbol": ["600000.SH"], "close": [10.0], "change_pct": [0.05],
        }), self._today

    def get_instruments(self):
        return pl.DataFrame({"symbol": ["600000.SH"], "name": ["浦发银行"]})


class _LadderDepth:
    def get_sealed_map(self, latest, is_down=False):
        return {} if is_down else {"600000.SH": {"vol": 5000}}


class _LadderEngine:
    def __init__(self, rules):
        self.rules = {r["id"]: r for r in rules}

    def has_rule_type(self, rule_type):
        return rule_type == "ladder"


class _LadderQuote:
    def __init__(self):
        self.pushed: list[dict] = []
        self.webhook_events: list[dict] = []

    def push_alerts(self, alerts):
        self.pushed.extend(alerts)

    def _maybe_send_webhook(self, events, engine):
        self.webhook_events.extend(events)


def test_trigger_ladder_persists_and_broadcasts_metadata(tmp_path):
    """手工触发 ladder 事件与自动引擎同源: 落盘 + SSE payload 都带二分元数据。"""
    from app.api.monitor_rules import trigger_ladder

    today = date_cls(2026, 9, 18)
    rule = {
        "id": "r_ladder", "name": "炸板", "type": "ladder", "scope": "all",
        "symbols": ["600000.SH"], "metric": "sealed_vol", "threshold": 10000,
        "direction": "up", "cooldown_seconds": 600, "severity": "warn", "enabled": True,
    }
    quote = _LadderQuote()
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        repo=_LadderRepo(tmp_path, today),
        depth_service=_LadderDepth(),
        monitor_engine=_LadderEngine([rule]),
        quote_service=quote,
    )))

    result = trigger_ladder(request)

    assert result["ok"] is True
    assert result["triggered"] == 1

    lines = (tmp_path / "user_data" / "alerts.jsonl").read_text(encoding="utf-8").splitlines()
    persisted = [json.loads(line) for line in lines if line.strip()]
    assert len(persisted) == 1
    assert persisted[0]["source"] == "ladder"
    assert persisted[0]["bar_state"] == "intraday_forming"
    assert persisted[0]["evidence_class"] == "alert_only"

    assert len(quote.pushed) == 1
    assert quote.pushed[0]["rule_id"] == "r_ladder"
    assert quote.pushed[0]["bar_state"] == "intraday_forming"
    assert quote.pushed[0]["evidence_class"] == "alert_only"

    # 手工触发与自动引擎 ladder 告警的两键完全一致。
    meta = _alert_evidence_metadata("ladder")
    for ev in (persisted[0], quote.pushed[0]):
        assert (ev["bar_state"], ev["evidence_class"]) == (
            meta["bar_state"], meta["evidence_class"],
        )
