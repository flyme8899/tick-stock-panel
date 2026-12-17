"""分时监控标的池: 并集计数 / 超限可见性 / 自定义盘中信号前缀修复。

覆盖:
  - /api/monitor-rules/options 对 timeframe=intraday 的自定义信号返回 csgi_ 前缀,
    日线保持 csg_ 前缀, 并透出 timeframe;
  - csgi_ 自定义信号在监控引擎中真实触发 (修复 _build_condition_mask 空表);
  - 保存时 400 超限闸与 list_rules runtime_warning 按解析后成员并集计数
    (symbols ∪ watchlist_group ∪ holdings);
  - API 回落路径超限时绝不静默返回空: 优先保留 symbols 作用域规则标的,
    剩余配额分配给动态范围, 截断并打去重 WARNING, 存量规则仍正常触发。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import polars as pl
import pytest
from fastapi import HTTPException

from app.api import monitor_rules as monitor_rules_api
from app.config import settings
from app.services import quote_service as qs
from app.services import watchlist
from app.services.kline_sync import fetch_intraday_monitor_batch
from app.strategy import lots as lots_domain
from app.strategy import monitor_rules
from app.strategy.intraday_signals import IntradaySignalEvaluator
from app.strategy.monitor import MonitorRuleEngine
from app.tickflow.capabilities import Cap, CapabilityLimits, CapabilitySet


def _fake_request(tmp_path):
    repo = MagicMock()
    repo.store.data_dir = tmp_path
    repo.resolve_asset_type.return_value = "stock"
    repo.get_etf_symbol_set.return_value = set()
    repo.get_index_symbol_set.return_value = set()
    state = SimpleNamespace(repo=repo)
    return SimpleNamespace(app=SimpleNamespace(state=state))


def _intraday_cond(field: str = "signal_intraday_avg_cross_up") -> list[dict]:
    return [{"field": field, "op": "truth"}]


def _rule(
    rid: str,
    *,
    scope: str = "symbols",
    symbols: list[str] | None = None,
    group_id: str | None = None,
    conditions: list[dict] | None = None,
    enabled: bool = True,
) -> dict:
    return {
        "id": rid, "name": rid, "type": "signal", "asset_type": "stock",
        "scope": scope, "symbols": symbols or [], "group_id": group_id,
        "logic": "and", "conditions": conditions or _intraday_cond(),
        "cooldown_seconds": 0, "enabled": enabled,
    }


def _lot(lot_id: str, symbol: str) -> dict:
    return {
        "id": lot_id, "symbol": symbol, "qty": 100,
        "cost_price": 10.0, "target_pct": 10, "stop_pct": 5,
    }


def _minute_rows(prices: list[float]) -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": ["600000.SH"] * len(prices),
        "datetime": [datetime(2026, 7, 17, 9, 30 + i) for i in range(len(prices))],
        "close": prices,
        "volume": [1.0] * len(prices),
        "amount": [price * 100.0 for price in prices],
    })


# ── 前置 D: options 前缀 + 自定义盘中信号真实触发 ─────────────

def test_options_maps_intraday_custom_signal_to_csgi_prefix_and_exposes_timeframe(
    monkeypatch, tmp_path,
):
    monkeypatch.setattr(
        "app.services.kline_sync.intraday_monitor_support",
        lambda capset: {"available": True, "source": "minute_batch", "max_symbols": 100, "reason": "ok"},
    )
    sig_dir = tmp_path / "user_data" / "custom_signals"
    sig_dir.mkdir(parents=True)
    (sig_dir / "fast_cross.json").write_text(json.dumps({
        "id": "fast_cross", "name": "快速上穿", "kind": "entry", "enabled": True,
        "timeframe": "intraday",
        "conditions": [{"left": "price", "op": "cross_up", "right": "field:vwap"}],
    }, ensure_ascii=False), encoding="utf-8")
    (sig_dir / "day_break.json").write_text(json.dumps({
        "id": "day_break", "name": "日线突破", "kind": "entry", "enabled": True,
        "conditions": [{"left": "close", "op": ">", "right": "field:ma20"}],
    }, ensure_ascii=False), encoding="utf-8")

    opts = monitor_rules_api.get_options(_fake_request(tmp_path))
    by_label = {item["label"]: item for item in opts["custom_signals"]}
    assert by_label["快速上穿"]["key"] == "csgi_fast_cross"
    assert by_label["快速上穿"]["timeframe"] == "intraday"
    assert by_label["日线突破"]["key"] == "csg_day_break"
    assert by_label["日线突破"]["timeframe"] == "daily"
    assert {"key": "holdings", "label": "持仓标的"} in opts["scopes"]


def test_custom_intraday_signal_triggers_in_monitor_engine():
    sig = {
        "id": "fast_cross", "name": "快速上穿", "kind": "entry",
        "timeframe": "intraday", "enabled": True,
        "conditions": [{"left": "price", "op": "cross_up", "right": "field:vwap"}],
    }
    evaluator = IntradaySignalEvaluator()
    kwargs = {
        "symbols": {"600000.SH"},
        "prev_close": {"600000.SH": 10.0},
        "asset_type": "stock",
        "signals": [sig],
    }
    assert evaluator.evaluate(_minute_rows([9.0]), now=datetime(2026, 7, 17, 9, 32), **kwargs) == []
    signals = evaluator.evaluate(_minute_rows([9.0, 11.0]), now=datetime(2026, 7, 17, 9, 33), **kwargs)
    assert signals and signals[0]["csgi_fast_cross"] is True

    rule = _rule(
        "r_csgi_rule",
        symbols=["600000.SH"],
        conditions=[{"field": "csgi_fast_cross", "op": "truth"}],
    )
    monitor_rules.validate(rule)  # 修复前 csgi_ 前缀不被认作信号列, 校验直接失败

    enriched = pl.DataFrame({
        "symbol": ["600000.SH"], "close": [11.0], "change_pct": [0.1],
    })
    engine = MonitorRuleEngine()
    engine.set_rules([rule])
    events = engine.evaluate(evaluator.inject(enriched, signals))
    assert len(events) == 1
    assert events[0]["signals"] == ["csgi_fast_cross"]


# ── 前置 A: 解析后成员并集计数 (保存闸 + 列表警告) ────────────

def test_save_gate_counts_resolved_union_of_symbols_group_and_holdings(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(
        "app.services.kline_sync.intraday_monitor_support",
        lambda capset: {"available": True, "source": "minute_batch", "max_symbols": 3, "reason": "ok"},
    )
    _, group = watchlist.create_group("并集池")
    gid = group["id"]
    watchlist.add("000001.SZ", group_id=gid)
    lots_domain.save_one(tmp_path, _lot("lot_u1", "600000.SH"))
    lots_domain.save_one(tmp_path, _lot("lot_u2", "300750.SZ"))
    req = _fake_request(tmp_path)

    # 分组 1 只 + 持仓 2 只 = 并集 3 只, 恰好到上限: 两条均应允许保存
    existing = _rule("r_union_group", scope="watchlist_group", group_id=gid)
    resp = monitor_rules_api.save_rule(monitor_rules_api.RuleModel(**existing), req)
    assert resp["ok"] is True
    existing_holdings = _rule("r_union_holdings", scope="holdings")
    resp = monitor_rules_api.save_rule(monitor_rules_api.RuleModel(**existing_holdings), req)
    assert resp["ok"] is True

    # 再保存一条 symbols 规则 (新标的) → 并集 4 > 3 必须 400 拒绝
    new_rule = _rule("r_union_new", scope="symbols", symbols=["000002.SZ"])
    with pytest.raises(HTTPException) as exc_info:
        monitor_rules_api.save_rule(monitor_rules_api.RuleModel(**new_rule), req)
    assert exc_info.value.status_code == 400
    assert "3" in str(exc_info.value.detail)


def test_list_rules_runtime_warning_uses_resolved_union_and_exposes_count(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(
        "app.services.kline_sync.intraday_monitor_support",
        lambda capset: {"available": True, "source": "minute_batch", "max_symbols": 2, "reason": "ok"},
    )
    lots_domain.save_one(tmp_path, _lot("lot_w1", "000001.SZ"))
    lots_domain.save_one(tmp_path, _lot("lot_w2", "300750.SZ"))
    static_rule = _rule("r_warn_symbols", scope="symbols", symbols=["600000.SH"])
    holdings_rule = _rule("r_warn_holdings", scope="holdings")
    for rule in (static_rule, holdings_rule):
        monitor_rules.validate(rule)
        monitor_rules.save_one(tmp_path, monitor_rules.normalize(rule))

    listed = monitor_rules_api.list_rules(_fake_request(tmp_path))
    by_id = {r["id"]: r for r in listed["rules"]}
    for rid in ("r_warn_symbols", "r_warn_holdings"):
        assert "超限" in by_id[rid]["runtime_warning"]
        assert "指定标的" in by_id[rid]["runtime_warning"]
    assert by_id["r_warn_symbols"]["resolved_symbol_count"] == 1
    assert by_id["r_warn_holdings"]["resolved_symbol_count"] == 2


def test_resolved_counts_filter_dynamic_symbols_by_asset_type(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(
        "app.services.kline_sync.intraday_monitor_support",
        lambda capset: {"available": True, "source": "minute_batch", "max_symbols": 1, "reason": "ok"},
    )
    repo = MagicMock()
    repo.store.data_dir = tmp_path
    repo.resolve_asset_type.return_value = "stock"
    repo.get_etf_symbol_set.return_value = {"510300.SH"}
    repo.get_index_symbol_set.return_value = set()
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=repo)))
    lots_domain.save_one(tmp_path, _lot("lot_mix_etf", "510300.SH"))
    lots_domain.save_one(tmp_path, _lot("lot_mix_stk", "600000.SH"))

    rule = _rule("r_mixed_holdings", scope="holdings")
    # 若 ETF 持仓被计入 stock 规则标的池, 并集 2 > 1 会被 400 拒绝
    resp = monitor_rules_api.save_rule(monitor_rules_api.RuleModel(**rule), req)
    assert resp["ok"] is True

    listed = monitor_rules_api.list_rules(req)
    row = next(r for r in listed["rules"] if r["id"] == "r_mixed_holdings")
    assert row["resolved_symbol_count"] == 1
    assert "runtime_warning" not in row


def test_save_gate_and_list_warning_pool_by_asset_type(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(
        "app.services.kline_sync.intraday_monitor_support",
        lambda capset: {"available": True, "source": "minute_batch", "max_symbols": 2, "reason": "ok"},
    )
    req = _fake_request(tmp_path)
    stock_rule = _rule("r_pool_stock", symbols=["600519.SH", "600000.SH"])
    etf_rule = _rule("r_pool_etf", symbols=["510300.SH", "510500.SH"])
    etf_rule["asset_type"] = "etf"
    for rule in (stock_rule, etf_rule):
        resp = monitor_rules_api.save_rule(monitor_rules_api.RuleModel(**rule), req)
        assert resp["ok"] is True

    listed = monitor_rules_api.list_rules(req)
    by_id = {r["id"]: r for r in listed["rules"]}
    for rid in ("r_pool_stock", "r_pool_etf"):
        assert "runtime_warning" not in by_id[rid]

    # 同一资产 3 只 > 上限 2 → 仍 400 拒绝
    extra_stock = _rule("r_pool_stock_over", symbols=["000001.SZ"])
    with pytest.raises(HTTPException) as exc_info:
        monitor_rules_api.save_rule(monitor_rules_api.RuleModel(**extra_stock), req)
    assert exc_info.value.status_code == 400
    assert "2" in str(exc_info.value.detail)

    # 直接落盘让 stock 池达到 3 只: 只给 stock 规则标超限, ETF 规则不受影响
    over_stock = _rule("r_pool_stock_extra", symbols=["000001.SZ"])
    monitor_rules.validate(over_stock)
    monitor_rules.save_one(tmp_path, monitor_rules.normalize(over_stock))
    listed = monitor_rules_api.list_rules(req)
    by_id = {r["id"]: r for r in listed["rules"]}
    assert "超限" in by_id["r_pool_stock"]["runtime_warning"]
    assert "超限" in by_id["r_pool_stock_extra"]["runtime_warning"]
    assert "runtime_warning" not in by_id["r_pool_etf"]


def test_static_priority_orders_by_created_at_and_preserves_rule_symbol_order():
    old_rule = _rule("z_old", symbols=["600519.SH", "600000.SH", "600519.SH"])
    old_rule["created_at"] = "2026-01-01T00:00:00+00:00"
    late_new = _rule("a_new", symbols=["000001.SZ"])
    late_new["created_at"] = "2026-02-01T00:00:00+00:00"
    late_tie_a = _rule("r_a", symbols=["300750.SZ"])
    late_tie_a["created_at"] = "2026-02-01T00:00:00+00:00"
    late_tie_b = _rule("r_b", symbols=["002594.SZ"])
    late_tie_b["created_at"] = "2026-02-01T00:00:00+00:00"

    eng = MonitorRuleEngine()
    eng.set_rules([late_tie_b, late_new, old_rule, late_tie_a])
    pool = eng.intraday_signal_pool("stock")
    assert pool["priority"] == [
        "600519.SH", "600000.SH", "000001.SZ", "300750.SZ", "002594.SZ",
    ]


def test_list_rules_marks_truncated_rules_by_static_creation_order(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(
        "app.services.kline_sync.intraday_monitor_support",
        lambda capset: {"available": True, "source": "minute_batch", "max_symbols": 1, "reason": "ok"},
    )
    early = _rule("r_early", symbols=["600519.SH"])
    early["created_at"] = "2026-01-01T00:00:00+00:00"
    late = _rule("r_late", symbols=["000001.SZ"])
    late["created_at"] = "2026-02-01T00:00:00+00:00"
    for rule in (early, late):
        monitor_rules.validate(rule)
        monitor_rules.save_one(tmp_path, monitor_rules.normalize(rule))

    listed = monitor_rules_api.list_rules(_fake_request(tmp_path))
    by_id = {r["id"]: r for r in listed["rules"]}
    assert by_id["r_early"]["intraday_pool_status"] == "protected"
    assert by_id["r_early"]["intraday_pool_truncated_symbols"] == 0
    assert "本规则" not in by_id["r_early"]["runtime_warning"]
    assert by_id["r_late"]["intraday_pool_status"] == "truncated"
    assert by_id["r_late"]["intraday_pool_truncated_symbols"] == 1
    assert "本规则" in by_id["r_late"]["runtime_warning"]
    assert "截断" in by_id["r_late"]["runtime_warning"]


def test_dynamic_scope_uses_single_dimension_snapshot(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(
        "app.services.kline_sync.intraday_monitor_support",
        lambda capset: {"available": True, "source": "minute_batch", "max_symbols": 100, "reason": "ok"},
    )
    for i, sym in enumerate(["600000.SH", "000001.SZ", "300750.SZ", "510300.SH", "510500.SH"]):
        lots_domain.save_one(tmp_path, _lot(f"lot_snap_{i}", sym))
    repo = MagicMock()
    repo.store.data_dir = tmp_path
    repo.resolve_asset_type.return_value = "stock"
    repo.get_etf_symbol_set.return_value = {"510300.SH", "510500.SH"}
    repo.get_index_symbol_set.return_value = set()
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=repo)))
    rule = _rule("r_snap_holdings", scope="holdings")
    monitor_rules.validate(rule)
    monitor_rules.save_one(tmp_path, monitor_rules.normalize(rule))

    listed = monitor_rules_api.list_rules(req)
    row = next(r for r in listed["rules"] if r["id"] == "r_snap_holdings")
    assert row["resolved_symbol_count"] == 3
    assert repo.get_etf_symbol_set.call_count == 1
    assert repo.get_index_symbol_set.call_count == 1
    assert repo.resolve_asset_type.call_count == 0


def test_dynamic_scope_keeps_symbols_when_dimension_snapshot_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(
        "app.services.kline_sync.intraday_monitor_support",
        lambda capset: {"available": True, "source": "minute_batch", "max_symbols": 100, "reason": "ok"},
    )
    for i, sym in enumerate(["600000.SH", "000001.SZ", "300750.SZ", "510300.SH", "510500.SH"]):
        lots_domain.save_one(tmp_path, _lot(f"lot_fail_{i}", sym))
    repo = MagicMock()
    repo.store.data_dir = tmp_path
    repo.get_etf_symbol_set.side_effect = RuntimeError("ETF 维表不可用")
    repo.get_index_symbol_set.return_value = set()
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=repo)))
    rule = _rule("r_snap_fail", scope="holdings")
    monitor_rules.validate(rule)
    monitor_rules.save_one(tmp_path, monitor_rules.normalize(rule))

    listed = monitor_rules_api.list_rules(req)
    row = next(r for r in listed["rules"] if r["id"] == "r_snap_fail")
    assert row["resolved_symbol_count"] == 5
    assert repo.get_etf_symbol_set.call_count == 1


def test_list_rules_skips_rule_missing_id(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    req = _fake_request(tmp_path)
    monkeypatch.setattr(
        monitor_rules_api.monitor_rules,
        "load_all",
        lambda data_dir: [{
            "name": "无 id 规则", "type": "signal", "asset_type": "stock",
            "scope": "symbols", "symbols": ["600000.SH"], "enabled": True,
            "logic": "and", "conditions": [{"field": "rsi_14", "op": "<", "value": 50}],
        }],
    )
    listed = monitor_rules_api.list_rules(req)
    assert len(listed["rules"]) == 1
    assert "resolved_symbol_count" not in listed["rules"][0]


# ── 前置 B: API 路径超限不静默返回空, 优先保留 symbols 规则 ──

def test_quote_service_api_overflow_keeps_symbols_scope_and_logs_once(
    monkeypatch, tmp_path, caplog,
):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    _, group = watchlist.create_group("动态大池")
    gid = group["id"]
    for sym in ("000001.SZ", "000002.SZ", "000003.SZ"):
        watchlist.add(sym, group_id=gid)
    lots_domain.save_one(tmp_path, _lot("lot_ov1", "300750.SZ"))

    static_rule = _rule("r_overflow_static", scope="symbols", symbols=["600000.SH"])
    group_rule = _rule("r_overflow_group", scope="watchlist_group", group_id=gid)
    holdings_rule = _rule("r_overflow_holdings", scope="holdings")
    engine = MonitorRuleEngine()
    engine.set_data_dir(tmp_path)
    engine.set_rules([static_rule, group_rule, holdings_rule])
    pool = engine.intraday_signal_pool("stock")
    assert pool["priority"][0] == "600000.SH"
    assert pool["symbols"] == {"600000.SH", "000001.SZ", "000002.SZ", "000003.SZ", "300750.SZ"}

    service = qs.QuoteService()
    service._repo = SimpleNamespace(get_minute_batch=lambda syms, d: pl.DataFrame())
    service._app_state = SimpleNamespace(
        minute_refresh=SimpleNamespace(is_healthy=lambda: False),
        capabilities=None,
    )
    captured: dict = {}
    fetched: list[list[str]] = []
    service._intraday_signal_evaluator = SimpleNamespace(
        evaluate=lambda minute_df, **kw: (
            captured.update(kw),
            [{"symbol": "600000.SH", "signal_intraday_avg_cross_up": True}],
        )[1],
        inject=IntradaySignalEvaluator.inject,
    )
    service._intraday_signal_bucket = {}

    monkeypatch.setattr(
        "app.services.kline_sync.intraday_monitor_support",
        lambda capset: {"available": True, "source": "minute_batch", "max_symbols": 2, "reason": "ok"},
    )

    def fake_fetch(symbols, capset, *, now=None):
        fetched.append(list(symbols))
        return pl.DataFrame({
            "symbol": list(symbols),
            "datetime": [datetime(2026, 7, 17, 9, 31)] * len(symbols),
        })

    monkeypatch.setattr("app.services.kline_sync.fetch_intraday_monitor_batch", fake_fetch)

    enriched = pl.DataFrame({
        "symbol": ["600000.SH", "000001.SZ", "000002.SZ", "000003.SZ", "300750.SZ"],
        "close": [10.0, 11.0, 12.0, 13.0, 14.0],
        "change_pct": [0.01, 0.02, 0.03, 0.04, 0.05],
        "prev_close": [9.9, 10.9, 11.9, 12.9, 13.9],
    })
    with caplog.at_level(logging.WARNING, logger="app.services.quote_service"):
        out = service._inject_intraday_signals(enriched, engine, asset_type="stock")

    assert len(fetched) == 1
    assert set(fetched[0]) == {"600000.SH", "000001.SZ"}  # symbols 优先 + 最小动态标的
    assert captured["symbols"] == {"600000.SH", "000001.SZ"}
    assert out.filter(pl.col("symbol") == "600000.SH")["signal_intraday_avg_cross_up"][0] is True
    overflow_warnings = [
        r for r in caplog.records
        if r.levelno == logging.WARNING and "超限" in r.getMessage()
    ]
    assert len(overflow_warnings) == 1

    # 存量 scope=symbols 规则正常触发 (动态范围扩张不连累同池存量规则)
    events = engine.evaluate(out)
    assert [(e["rule_id"], e["symbol"]) for e in events] == [("r_overflow_static", "600000.SH")]

    # 同一超限状态重复进入 → WARNING 去重, 不再刷日志
    caplog.clear()
    service._intraday_signal_bucket = {}
    with caplog.at_level(logging.WARNING, logger="app.services.quote_service"):
        service._inject_intraday_signals(enriched, engine, asset_type="stock")
    assert [r for r in caplog.records if "超限" in r.getMessage()] == []


def test_quote_service_filters_dynamic_pool_to_current_asset_universe(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    lots_domain.save_one(tmp_path, _lot("lot_q_etf", "510300.SH"))
    lots_domain.save_one(tmp_path, _lot("lot_q_stk", "600000.SH"))
    rule = _rule("r_mixed_quote", scope="holdings")
    engine = MonitorRuleEngine()
    engine.set_data_dir(tmp_path)
    engine.set_rules([rule])

    service = qs.QuoteService()
    service._repo = SimpleNamespace(get_minute_batch=lambda syms, d: pl.DataFrame())
    service._app_state = SimpleNamespace(
        minute_refresh=SimpleNamespace(is_healthy=lambda: False),
        capabilities=None,
    )
    captured: dict = {}
    fetched: list[list[str]] = []
    service._intraday_signal_evaluator = SimpleNamespace(
        evaluate=lambda minute_df, **kw: (
            captured.update(kw),
            (
                [{"symbol": "600000.SH", "signal_intraday_avg_cross_up": True}]
                if "600000.SH" in kw["symbols"] else []
            ),
        )[1],
        inject=IntradaySignalEvaluator.inject,
    )
    service._intraday_signal_bucket = {}
    monkeypatch.setattr(
        "app.services.kline_sync.intraday_monitor_support",
        lambda capset: {"available": True, "source": "minute_batch", "max_symbols": 1, "reason": "ok"},
    )

    def fake_fetch(symbols, capset, *, now=None):
        fetched.append(list(symbols))
        return pl.DataFrame({
            "symbol": list(symbols),
            "datetime": [datetime(2026, 7, 17, 9, 31)] * len(symbols),
        })

    monkeypatch.setattr("app.services.kline_sync.fetch_intraday_monitor_batch", fake_fetch)
    enriched = pl.DataFrame({
        "symbol": ["600000.SH"],
        "close": [10.0],
        "change_pct": [0.01],
        "prev_close": [9.9],
    })
    out = service._inject_intraday_signals(enriched, engine, asset_type="stock")
    # ETF 持仓 510300.SH 不应挤占 stock 池 (限额 1) 导致 600000.SH 被截断
    assert fetched == [["600000.SH"]]
    assert captured["symbols"] == {"600000.SH"}
    events = engine.evaluate(out)
    assert [(e["rule_id"], e["symbol"]) for e in events] == [("r_mixed_quote", "600000.SH")]


def test_fetch_intraday_monitor_batch_truncates_instead_of_returning_empty(monkeypatch, caplog):
    monkeypatch.setattr("app.services.preferences.get_minute_data_provider", lambda: "tickflow")
    capset = CapabilitySet({Cap.KLINE_MINUTE_BATCH: CapabilityLimits(batch=2, rpm=30)})
    captured: list[list[str]] = []

    def fake_sync(symbols, start_time=None, end_time=None, batch_size=None, rpm=None, **kw):
        captured.append(list(symbols))
        return pl.DataFrame({"symbol": list(symbols), "close": [1.0] * len(symbols)})

    monkeypatch.setattr("app.services.kline_sync.sync_minute_batch", fake_sync)
    argv = ["600000.SH", "000001.SZ", "300750.SZ"]
    now = datetime(2026, 7, 17, 10, 0)
    with caplog.at_level(logging.WARNING, logger="app.services.kline_sync"):
        out = fetch_intraday_monitor_batch(argv, capset, now=now)
        out2 = fetch_intraday_monitor_batch(argv, capset, now=now)

    assert captured == [["600000.SH", "000001.SZ"], ["600000.SH", "000001.SZ"]]
    assert out.height == 2  # 绝不静默返回空
    assert out2.height == 2
    warnings = [
        r for r in caplog.records
        if r.levelno == logging.WARNING and "超限" in r.getMessage()
    ]
    assert len(warnings) == 1
