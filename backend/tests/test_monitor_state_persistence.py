"""监控冷却状态持久化回归测试（monitor_state.json）。

覆盖:
- 盘中触发后落盘，重启引擎 load_state + set_rules 在冷却期内不重复告警
- 空闲轮零写盘（不 dirty 不落盘）
- 状态文件损坏/结构非法时 WARNING + 干净空态启动
- set_rules 按当前规则集与 cooldown 剪枝（已删规则、过期键、跨日 date 键、缩短 cooldown）
- 中文事件类型键编解码往返
- 6 个 emit 点落 _state_dirty；被过滤未 emitted 时不置 dirty
- quote_service 在 alert_store.append_many 成功后才 flush_state，失败不落盘
"""
from __future__ import annotations

import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import patch

import polars as pl
import pytest

from app.strategy.monitor import MonitorRuleEngine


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


def test_alert_persisted_then_restart_suppresses_duplicate(tmp_path):
    from app.services import monitor_state

    path = monitor_state.state_path(tmp_path)
    assert path == tmp_path / "user_data" / "monitor_state.json"

    engine = MonitorRuleEngine()
    assert engine.load_state(path) == 0
    engine.set_rules([_price_rule()])
    events = engine.evaluate(_price_df())
    assert len(events) == 1
    assert events[0]["type"] == "price"
    assert engine._state_dirty is True
    assert engine.flush_state() is True
    assert engine._state_dirty is False

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["version"] == 1
    key = "r_px\x1f600000.SH\x1fprice"
    assert key in payload["last_fire"]
    assert isinstance(payload["last_fire"][key], float)

    restarted = MonitorRuleEngine()
    assert restarted.load_state(path) == 1
    restarted.set_rules([_price_rule()])
    assert restarted.evaluate(_price_df()) == []
    assert restarted._state_dirty is False


def test_idle_round_keeps_state_file_untouched(tmp_path):
    from app.services import monitor_state

    path = monitor_state.state_path(tmp_path)
    engine = MonitorRuleEngine()
    engine.load_state(path)
    engine.set_rules([_price_rule()])
    assert len(engine.evaluate(_price_df())) == 1
    assert engine.flush_state() is True

    before_stat = path.stat()
    before_bytes = path.read_bytes()

    # 冷却期内再次评估：无新告警，不应置 dirty，也不应写盘
    assert engine.evaluate(_price_df()) == []
    assert engine._state_dirty is False
    assert engine.flush_state() is False

    after_stat = path.stat()
    assert after_stat.st_mtime_ns == before_stat.st_mtime_ns
    assert path.read_bytes() == before_bytes


@pytest.mark.parametrize(
    "content",
    [
        "not json at all",
        "[]",
        '{"version": 99, "last_fire": {}}',
        '{"version": 1, "last_fire": []}',
        '{"version": 1}',
    ],
)
def test_corrupt_state_warns_and_starts_empty(tmp_path, caplog, content):
    from app.services import monitor_state

    path = monitor_state.state_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")

    engine = MonitorRuleEngine()
    with caplog.at_level(logging.WARNING, logger="app.services.monitor_state"):
        assert engine.load_state(path) == 0
    assert engine._last_fire == {}
    assert any(r.levelno >= logging.WARNING for r in caplog.records)

    # 损坏文件不阻断启动，规则照常工作
    engine.set_rules([_price_rule()])
    assert len(engine.evaluate(_price_df())) == 1


def test_missing_state_file_starts_empty_without_warning(tmp_path, caplog):
    from app.services import monitor_state

    path = monitor_state.state_path(tmp_path)
    engine = MonitorRuleEngine()
    with caplog.at_level(logging.WARNING, logger="app.services.monitor_state"):
        assert engine.load_state(path) == 0
    assert engine._last_fire == {}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_invalid_utf8_state_warns_and_starts_empty(tmp_path, caplog):
    from app.services import monitor_state

    path = monitor_state.state_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xfe\x00not-utf8")

    engine = MonitorRuleEngine()
    with caplog.at_level(logging.WARNING, logger="app.services.monitor_state"):
        assert engine.load_state(path) == 0
    assert engine._last_fire == {}
    assert any(r.levelno >= logging.WARNING for r in caplog.records)


def test_set_rules_prunes_deleted_rule_keys(tmp_path):
    from app.services import monitor_state

    now = time.time()
    path = monitor_state.state_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({
            "version": 1,
            "last_fire": {
                "r_old\x1f600000.SH\x1fprice": now - 10,
                "r_px\x1f600000.SH\x1fprice": now - 10,
            },
        }),
        encoding="utf-8",
    )

    engine = MonitorRuleEngine()
    assert engine.load_state(path) == 2
    engine.set_rules([_price_rule()])

    assert ("r_old", "600000.SH", "price") not in engine._last_fire
    assert ("r_px", "600000.SH", "price") in engine._last_fire


def test_set_rules_prunes_expired_and_shortened_cooldown_keys(tmp_path):
    from app.services import monitor_state

    now = time.time()
    path = monitor_state.state_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({
            "version": 1,
            "last_fire": {
                "r_px\x1f600000.SH\x1fprice": now - 120,
            },
        }),
        encoding="utf-8",
    )

    engine = MonitorRuleEngine()
    engine.load_state(path)
    engine.set_rules([_price_rule(cooldown_seconds=3600)])
    assert ("r_px", "600000.SH", "price") in engine._last_fire

    # cooldown 改短为 60s 后，120s 前的旧触发已过期 → 剪掉
    engine.set_rules([_price_rule(cooldown_seconds=60)])
    assert ("r_px", "600000.SH", "price") not in engine._last_fire

    # cooldown_seconds <= 0 的规则不保留冷却条目
    engine._last_fire[("r_px", "600000.SH", "price")] = now
    engine.set_rules([_price_rule(cooldown_seconds=0)])
    assert engine._last_fire == {}


def test_prune_unit_rules_with_explicit_now():
    from datetime import datetime, timedelta

    from app.market_time import CN_TZ
    from app.services import monitor_state

    now = 1_800_000_000.0
    today_iso = datetime.fromtimestamp(now, tz=CN_TZ).date().isoformat()
    yesterday_iso = (
        datetime.fromtimestamp(now, tz=CN_TZ).date() - timedelta(days=1)
    ).isoformat()

    last_fire = {
        ("r_long", "600000.SH", "price"): now - 100,
        ("r_short", "600000.SH", "price"): now - 100,
        ("r_zero", "600000.SH", "price"): now - 1,
        ("r_gone", "600000.SH", "price"): now - 1,
        ("r_date", f"_date_{yesterday_iso}", "date"): now - 60,
        ("r_date", f"_date_{today_iso}", "date"): now - 60,
    }
    kept = monitor_state.prune(
        last_fire,
        {"r_long": 3600, "r_short": 60, "r_zero": 0, "r_date": 86400},
        now=now,
    )
    assert set(kept) == {
        ("r_long", "600000.SH", "price"),
        ("r_date", f"_date_{today_iso}", "date"),
    }


def test_chinese_event_type_keys_roundtrip(tmp_path):
    from app.services import monitor_state

    path = monitor_state.state_path(tmp_path)
    state = {
        ("r_vd", "600000.SH", "轮询放量"): 1_700_000_000.5,
        ("r_l", "000001.SZ", "炸板预警"): 1_700_000_001.25,
        ("r_date", "600000.SH", "date_reminder"): 1_700_000_002.0,
    }
    monitor_state.save(path, state)

    raw = path.read_text(encoding="utf-8")
    assert "轮询放量" in raw
    assert "炸板预警" in raw
    assert "\\u001f" in raw
    assert list(path.parent.glob("*.tmp")) == []

    loaded = monitor_state.load(path)
    assert loaded == pytest.approx(state)
    for rule_id, symbol, event_type in state:
        encoded = monitor_state.encode_key(rule_id, symbol, event_type)
        assert monitor_state.decode_key(encoded) == (rule_id, symbol, event_type)


def test_user_data_dir_helper_points_to_project_user_data(tmp_path):
    from app.services import monitor_state

    assert monitor_state.user_data_dir(tmp_path) == tmp_path / "user_data"
    assert monitor_state.state_path(tmp_path).name == "monitor_state.json"


def test_all_six_emit_paths_mark_state_dirty(tmp_path):
    """date / sector / abnormal / 通用规则 / volume_delta / ladder 触发都置 dirty。"""
    from app.services import monitor_state

    path = monitor_state.state_path(tmp_path)

    # 1) date
    date_rule = {
        "id": "r_date", "name": "到期", "type": "date", "scope": "symbols",
        "symbols": ["600000.SH"], "remind_date": "2026-08-28", "lead_days": 0,
        "cooldown_seconds": 86400, "severity": "info", "enabled": True,
    }
    eng = MonitorRuleEngine()
    eng.load_state(path)
    eng.set_rules([date_rule])
    with patch("app.strategy.monitor.cn_today", return_value=__import__("datetime").date(2026, 8, 28)):
        assert len(eng.evaluate_date_rules()) == 1
    assert eng._state_dirty is True

    # 2) sector
    sector_rule = {
        "id": "r_sec", "name": "板块", "type": "sector", "enabled": True,
        "sector_scope": "targets", "sector_trigger": "change_pct",
        "direction": "up", "threshold_pct": 1.0, "window_minutes": 5,
        "cooldown_seconds": 3600, "severity": "info",
        "sector_targets": [{
            "key": "index:000001.SH", "kind": "index",
            "name": "上证指数", "symbol": "000001.SH",
        }],
    }
    eng_s = MonitorRuleEngine()
    eng_s.load_state(path)
    eng_s.set_rules([sector_rule])
    snap_base = {
        "valid": True, "kind": "index", "name": "上证指数",
        "symbol": "000001.SH", "change_pct": 0.005,
    }
    assert eng_s._evaluate_sector_rule(sector_rule, {"index:000001.SH": snap_base}, 1000.0) == []
    snap_hit = {**snap_base, "change_pct": 0.012}
    events = eng_s._evaluate_sector_rule(sector_rule, {"index:000001.SH": snap_hit}, 1006.0)
    assert len(events) == 1
    assert eng_s._state_dirty is True

    # 3) abnormal
    ab_rule = {
        "id": "r_ab", "name": "异动", "type": "abnormal", "scope": "all",
        "symbols": [], "threshold_pct": 70, "direction": "both",
        "abnormal_window": "any", "cooldown_seconds": 3600, "severity": "warn",
        "enabled": True,
    }
    eng_a = MonitorRuleEngine()
    eng_a.load_state(path)
    eng_a.set_rules([ab_rule])

    def _ab_row(value: float) -> dict:
        return {
            "symbol": "600000.SH", "name": "浦发银行", "board": "主板",
            "st": False, "close": 10.0, "rt_pct": 0.05,
            "windows": {"3d": {"value": value, "threshold": 0.2, "closeness": value / 0.2}},
        }

    assert eng_a.evaluate_abnormal([_ab_row(0.10)], now=1000.0) == []
    assert len(eng_a.evaluate_abnormal([_ab_row(0.16)], now=1006.0)) == 1
    assert eng_a._state_dirty is True

    # 4) 通用规则 (price)
    eng_p = MonitorRuleEngine()
    eng_p.load_state(path)
    eng_p.set_rules([_price_rule()])
    assert len(eng_p.evaluate(_price_df())) == 1
    assert eng_p._state_dirty is True

    # 5) volume_delta
    vd_rule = {
        "id": "r_vd", "name": "放量", "type": "volume_delta", "scope": "all",
        "metric": "volume", "threshold_volume": 9000, "conditions": [],
        "cooldown_seconds": 300, "severity": "warn", "enabled": True,
    }
    eng_v = MonitorRuleEngine()
    eng_v.load_state(path)
    eng_v.set_rules([vd_rule])
    vd_df = pl.DataFrame({
        "symbol": ["600000.SH"], "close": [10.0], "change_pct": [0.05],
        "_volume_delta": [20000.0], "_volume_delta_span": [30.0],
    })
    assert len(eng_v.evaluate(vd_df)) == 1
    assert eng_v._state_dirty is True

    # 6) ladder
    ladder_rule = {
        "id": "r_ladder", "name": "炸板", "type": "ladder", "scope": "all",
        "metric": "sealed_vol", "threshold": 10000, "direction": "up",
        "cooldown_seconds": 600, "severity": "warn", "enabled": True,
    }
    eng_l = MonitorRuleEngine()
    eng_l.load_state(path)
    eng_l.set_rules([ladder_rule])
    ladder_df = pl.DataFrame({
        "symbol": ["600000.SH"], "close": [10.0], "change_pct": [0.05],
        "_sealed_vol": [5000.0],
    })
    assert len(eng_l.evaluate(ladder_df)) == 1
    assert eng_l._state_dirty is True


def test_filtered_event_does_not_mark_state_dirty(tmp_path, monkeypatch):
    """事件在 _last_fire 写入之后被 annotate_strategy_push 过滤时不得置 dirty。"""
    from datetime import date as date_cls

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
            self.meta = {"id": "s_demo", "name": "示例策略"}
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
    assert eng._state_dirty is False

    monkeypatch.setattr("app.strategy.monitor.annotate_strategy_push", lambda *a, **k: None)
    assert eng.evaluate(_price_df()) == []
    # 事件被过滤未 emit → 不得记录冷却键，也不得置 dirty
    assert ("r_strat", "600000.SH", "buy_signal") not in eng._last_fire
    assert eng._state_dirty is False
    assert eng.flush_state(tmp_path / "filtered_state.json") is False
    assert not (tmp_path / "filtered_state.json").exists()


class _EtfRepo:
    def __init__(self, data_dir, etf_date):
        self.store = SimpleNamespace(data_dir=data_dir)
        self.etf_date = etf_date

    def get_name_map(self, symbols=None):
        return {"510300.SH": "沪深300ETF"}

    def get_enriched_latest_asset(self, asset_type, refresh=True):
        if asset_type != "etf":
            return pl.DataFrame(), None
        return (
            pl.DataFrame({
                "symbol": ["510300.SH", "159915.SZ"],
                "close": [4.2, 2.5],
                "change_pct": [0.012, -0.01],
            }),
            self.etf_date,
        )


def _etf_rule(**overrides) -> dict:
    rule = {
        "id": "etf_px", "name": "ETF 价格提醒", "type": "price", "asset_type": "etf",
        "scope": "symbols", "symbols": ["510300.SH"], "logic": "and",
        "conditions": [{"field": "close", "op": ">=", "value": 4.0}],
        "cooldown_seconds": 3600, "enabled": True,
    }
    rule.update(overrides)
    return rule


def _run_quote_service_monitors(tmp_path, engine, append_many):
    from datetime import date as date_cls

    from app.services.quote_service import QuoteService

    today = date_cls(2026, 9, 18)
    repo = _EtfRepo(tmp_path, today)
    svc = QuoteService.__new__(QuoteService)
    svc._repo = repo
    svc._app_state = SimpleNamespace(monitor_engine=engine, repo=repo)
    broadcast: list[dict] = []
    with (
        patch.object(QuoteService, "_is_continuous_trading", return_value=True),
        patch.object(QuoteService, "get_enriched_today", return_value=(pl.DataFrame(), None)),
        patch.object(QuoteService, "_inject_intraday_signals", side_effect=lambda df, e, at: df),
        patch.object(QuoteService, "_enrich_alerts_ext", lambda self, alerts: None),
        patch.object(QuoteService, "_broadcast_alerts", lambda self, alerts: broadcast.extend(alerts)),
        patch.object(QuoteService, "_maybe_send_system_notifications", lambda self, alerts: None),
        patch.object(QuoteService, "_maybe_send_webhook", lambda self, events, engine: None),
        patch("app.services.alert_store.append_many", append_many),
        patch("app.services.quote_service.cn_today", return_value=today),
    ):
        svc._evaluate_monitors(pl.DataFrame(), None)
    return broadcast


def test_quote_service_does_not_flush_when_append_many_fails(tmp_path):
    from app.services import monitor_state

    path = monitor_state.state_path(tmp_path)
    engine = MonitorRuleEngine()
    engine.load_state(path)
    engine.set_rules([_etf_rule()])

    def _boom(*args, **kwargs):
        raise RuntimeError("disk full")

    broadcast = _run_quote_service_monitors(tmp_path, engine, _boom)
    assert broadcast  # 告警已在内存中广播（不因落盘失败丢失）
    # 未成功落盘的告警不得记录冷却（下一轮可重试，fail-open on duplicates）
    assert ("etf_px", "510300.SH", "price") not in engine._last_fire
    assert engine._state_dirty is False
    assert not path.exists()


def test_failed_append_alert_retries_next_round_without_suppression(tmp_path):
    """上一轮落盘失败的告警，下一轮成功落盘时不得被未持久化的冷却键压掉。"""
    from app.services import monitor_state

    path = monitor_state.state_path(tmp_path)
    engine = MonitorRuleEngine()
    engine.load_state(path)
    rule_a = _etf_rule()
    rule_b = _etf_rule(
        id="etf_px_b", name="ETF 价格提醒 B",
        symbols=["159915.SZ"],
        conditions=[{"field": "close", "op": ">=", "value": 2.0}],
    )
    engine.set_rules([rule_a])

    def _boom(*args, **kwargs):
        raise RuntimeError("disk full")

    _run_quote_service_monitors(tmp_path, engine, _boom)
    assert ("etf_px", "510300.SH", "price") not in engine._last_fire
    assert not path.exists()

    engine.set_rules([rule_a, rule_b])
    appended: list[dict] = []
    _run_quote_service_monitors(
        tmp_path, engine, lambda _data_dir, evs: appended.extend(evs),
    )
    # A 未被未落盘的冷却键压掉，和 B 一起重试并成功落盘
    assert sorted(ev["rule_id"] for ev in appended) == ["etf_px", "etf_px_b"]
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert "etf_px\x1f510300.SH\x1fprice" in payload["last_fire"]
    assert "etf_px_b\x1f159915.SZ\x1fprice" in payload["last_fire"]


def test_quote_service_flushes_after_append_many_succeeds(tmp_path):
    from app.services import monitor_state

    path = monitor_state.state_path(tmp_path)
    engine = MonitorRuleEngine()
    engine.load_state(path)
    engine.set_rules([_etf_rule()])

    appended: list[dict] = []

    def _append(_data_dir, events):
        appended.extend(events)

    _run_quote_service_monitors(tmp_path, engine, _append)
    assert len(appended) == 1
    assert path.exists()
    assert engine._state_dirty is False

    restarted = MonitorRuleEngine()
    restarted.load_state(path)
    restarted.set_rules([_etf_rule()])
    assert restarted.evaluate(pl.DataFrame({
        "symbol": ["510300.SH"], "close": [4.2], "change_pct": [0.012],
    }), asset_type="etf") == []


def test_flush_save_failure_restores_dirty(tmp_path, monkeypatch):
    from app.services import monitor_state

    path = monitor_state.state_path(tmp_path)
    engine = MonitorRuleEngine()
    engine.load_state(path)
    engine.set_rules([_price_rule()])
    assert len(engine.evaluate(_price_df())) == 1
    assert engine._state_dirty is True

    original_save = monitor_state.save

    def _boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(monitor_state, "save", _boom)
    assert engine.flush_state() is False
    assert engine._state_dirty is True
    assert not path.exists()

    monkeypatch.setattr(monitor_state, "save", original_save)
    assert engine.flush_state() is True
    assert engine._state_dirty is False
    assert path.exists()
