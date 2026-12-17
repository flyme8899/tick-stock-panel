"""监控规则 scope=holdings — 持仓批次动态作用域。

覆盖:
  - holdings 成员解析自 strategy/lots.py 的全部已登记批次 (去重), 批次增删后 mtime
    指纹失效, 下一轮评估自动生效;
  - 空自选分组 / 空持仓批次 fail-closed 并打一次去重 WARNING;
  - normalize 清空 symbols/group_id; 分时信号允许 holdings 作用域 (拒绝 all/sector)。
"""
from __future__ import annotations

import logging
import time

import polars as pl
import pytest

from app.config import settings
from app.services import watchlist
from app.strategy import lots as lots_domain
from app.strategy import monitor_rules
from app.strategy.monitor import MonitorRuleEngine


def _lot(lot_id: str, symbol: str) -> dict:
    return {
        "id": lot_id,
        "symbol": symbol,
        "qty": 100,
        "cost_price": 10.0,
        "target_pct": 10,
        "stop_pct": 5,
    }


def _holdings_rule(rid: str = "r_holdings", **overrides) -> dict:
    rule = {
        "id": rid, "name": rid, "type": "signal", "asset_type": "stock",
        "scope": "holdings", "symbols": [], "logic": "or",
        "conditions": [{"field": "rsi_14", "op": "<", "value": 100}],
        "cooldown_seconds": 0, "enabled": True,
    }
    rule.update(overrides)
    return rule


def _stock_df() -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": ["600000.SH", "000001.SZ", "300750.SZ"],
        "name": ["浦发银行", "平安银行", "宁德时代"],
        "close": [10.0, 12.0, 200.0],
        "change_pct": [1.0, 2.0, 3.0],
        "rsi_14": [40.0, 50.0, 60.0],
    })


def test_normalize_holdings_scope_clears_symbols_and_group():
    r = monitor_rules.normalize({
        **_holdings_rule(),
        "symbols": ["600000.SH"],
        "group_id": "g1",
    })
    assert r["scope"] == "holdings"
    assert r["symbols"] == []
    assert r["group_id"] is None


def test_holdings_scope_validation_allows_intraday_and_rejects_all_sector():
    intraday_conds = [{"field": "signal_intraday_avg_cross_up", "op": "truth"}]
    monitor_rules.validate(_holdings_rule(conditions=intraday_conds))
    for scope in ("all", "sector"):
        with pytest.raises(ValueError, match="仅支持指定标的"):
            monitor_rules.validate(_holdings_rule(scope=scope, conditions=intraday_conds))


def test_holdings_scope_resolves_lots_and_updates_after_mtime_change(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    lots_domain.save_one(tmp_path, _lot("lot_a", "600000.SH"))
    lots_domain.save_one(tmp_path, _lot("lot_b", "600000.SH"))  # 同标的重复批次去重
    lots_domain.save_one(tmp_path, _lot("lot_c", "000001.SZ"))

    eng = MonitorRuleEngine()
    eng.set_rules([_holdings_rule()])
    df = _stock_df()
    events = eng.evaluate(df)
    assert {e["symbol"] for e in events} == {"600000.SH", "000001.SZ"}

    # 新增批次 → mtime 指纹变化, 下一轮自动纳入
    lots_domain.save_one(tmp_path, _lot("lot_d", "300750.SZ"))
    events = eng.evaluate(df)
    assert {e["symbol"] for e in events} == {"600000.SH", "000001.SZ", "300750.SZ"}

    # 删除批次 → 下一轮自动退出
    lots_domain.delete_one(tmp_path, "lot_d")
    events = eng.evaluate(df)
    assert "300750.SZ" not in {e["symbol"] for e in events}


def test_holdings_scope_reloads_when_lot_symbol_edited_in_place(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    lots_domain.save_one(tmp_path, _lot("lot_edit", "600000.SH"))
    eng = MonitorRuleEngine()
    eng.set_rules([_holdings_rule(rid="r_holdings_edit")])
    df = _stock_df()
    assert {e["symbol"] for e in eng.evaluate(df)} == {"600000.SH"}

    time.sleep(0.02)  # 确保 mtime_ns 变化
    lots_domain.save_one(tmp_path, _lot("lot_edit", "300750.SZ"))
    assert {e["symbol"] for e in eng.evaluate(df)} == {"300750.SZ"}


def test_empty_holdings_scope_fails_closed_and_warns_once(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    rid = "r_empty_holdings_once"
    eng = MonitorRuleEngine()
    eng.set_rules([_holdings_rule(rid=rid)])
    df = _stock_df()
    with caplog.at_level(logging.WARNING, logger="app.strategy.monitor"):
        assert eng.evaluate(df) == []
        assert eng.evaluate(df) == []
    warnings = [
        r for r in caplog.records
        if r.levelno == logging.WARNING and rid in r.getMessage()
    ]
    assert len(warnings) == 1


def test_empty_group_scope_fails_closed_and_warns_once(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    _, group = watchlist.create_group("空分组")
    rid = "r_empty_group_once"
    rule = {
        "id": rid, "name": rid, "type": "signal", "asset_type": "stock",
        "scope": "watchlist_group", "group_id": group["id"], "symbols": [],
        "logic": "or",
        "conditions": [{"field": "rsi_14", "op": "<", "value": 100}],
        "cooldown_seconds": 0, "enabled": True,
    }
    eng = MonitorRuleEngine()
    eng.set_rules([rule])
    df = _stock_df()
    with caplog.at_level(logging.WARNING, logger="app.strategy.monitor"):
        assert eng.evaluate(df) == []
        assert eng.evaluate(df) == []
    warnings = [
        r for r in caplog.records
        if r.levelno == logging.WARNING and rid in r.getMessage()
    ]
    assert len(warnings) == 1


def test_empty_holdings_warning_resets_after_recovery(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    rid = "r_empty_holdings_recover"
    eng = MonitorRuleEngine()
    eng.set_rules([_holdings_rule(rid=rid)])
    df = _stock_df()
    with caplog.at_level(logging.WARNING, logger="app.strategy.monitor"):
        assert eng.evaluate(df) == []
        assert eng.evaluate(df) == []
        assert len([
            r for r in caplog.records
            if r.levelno == logging.WARNING and rid in r.getMessage()
        ]) == 1
        lots_domain.save_one(tmp_path, _lot("lot_recover", "600000.SH"))
        assert {e["symbol"] for e in eng.evaluate(df)} == {"600000.SH"}
        lots_domain.delete_one(tmp_path, "lot_recover")
        assert eng.evaluate(df) == []
        assert eng.evaluate(df) == []
    warnings = [
        r for r in caplog.records
        if r.levelno == logging.WARNING and rid in r.getMessage()
    ]
    assert len(warnings) == 2


def test_empty_group_warning_resets_after_recovery(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    _, group = watchlist.create_group("空分组恢复")
    gid = group["id"]
    rid = "r_empty_group_recover"
    rule = {
        "id": rid, "name": rid, "type": "signal", "asset_type": "stock",
        "scope": "watchlist_group", "group_id": gid, "symbols": [],
        "logic": "or",
        "conditions": [{"field": "rsi_14", "op": "<", "value": 100}],
        "cooldown_seconds": 0, "enabled": True,
    }
    eng = MonitorRuleEngine()
    eng.set_rules([rule])
    df = _stock_df()
    with caplog.at_level(logging.WARNING, logger="app.strategy.monitor"):
        assert eng.evaluate(df) == []
        assert eng.evaluate(df) == []
        assert len([
            r for r in caplog.records
            if r.levelno == logging.WARNING and rid in r.getMessage()
        ]) == 1
        watchlist.add("600000.SH", group_id=gid)
        assert {e["symbol"] for e in eng.evaluate(df)} == {"600000.SH"}
        watchlist.remove_from_group("600000.SH", gid)
        assert eng.evaluate(df) == []
        assert eng.evaluate(df) == []
    warnings = [
        r for r in caplog.records
        if r.levelno == logging.WARNING and rid in r.getMessage()
    ]
    assert len(warnings) == 2


def test_recovered_nonempty_scope_clears_warned_keys(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    from app.strategy import monitor as monitor_mod

    _, group = watchlist.create_group("已恢复分组")
    gid = group["id"]
    watchlist.add("600000.SH", group_id=gid)
    lots_domain.save_one(tmp_path, _lot("lot_cleared", "600000.SH"))
    key = ("r_cleared", gid)
    monitor_mod._warned_missing_groups.add(key)
    monitor_mod._warned_empty_groups.add(key)
    monitor_mod._warned_empty_holdings.add("r_cleared")

    assert monitor_mod._group_members_or_none({"id": "r_cleared", "group_id": gid}) == {"600000.SH"}
    assert monitor_mod._holdings_members_or_none({"id": "r_cleared"}, tmp_path) == {"600000.SH"}
    assert key not in monitor_mod._warned_missing_groups
    assert key not in monitor_mod._warned_empty_groups
    assert "r_cleared" not in monitor_mod._warned_empty_holdings
