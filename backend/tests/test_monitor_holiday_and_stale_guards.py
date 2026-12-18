"""节假日/非交易日与陈旧快照守卫回归测试 (P3-3)。

问题: _evaluate_monitors 仅做周几+时段判断, 节假日(工作日休市)或 stock_ready=False
(快照仍为昨日) 时, 板块轮用昨日收盘指数缓存、异动轮用历史 enriched 快照评估, 发出
bar_state=intraday_forming 的虚假告警。修复:
  - _evaluate_monitors 入口加交易日探针守卫 (_holiday_gate), 休市跳过实时行情/板块/异动;
  - 板块轮与异动轮增加 stock_ready (当日快照) 新鲜度守卫;
  - date 纯日历提醒不依赖行情, 按既有逻辑照常评估。
"""
from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import polars as pl

from app.services.ext_data import ExtConfig, ExtConfigStore, ExtField
from app.services.quote_service import QuoteService
from app.services.sector_monitor import SectorMonitorService
from app.strategy.monitor import MonitorRuleEngine

TODAY = date(2026, 9, 18)
YESTERDAY = date(2026, 9, 17)


class _Repo:
    def __init__(self, data_dir):
        self.store = SimpleNamespace(data_dir=data_dir)

    def get_name_map(self, symbols=None):
        return {"600000.SH": "浦发银行"}

    def get_index_instruments(self):
        return pl.DataFrame()

    def get_enriched_latest_asset(self, asset_type, refresh=True):
        return pl.DataFrame(), None


def _price_rule() -> dict:
    return {
        "id": "r_price", "name": "价格提醒", "type": "price", "asset_type": "stock",
        "scope": "symbols", "symbols": ["600000.SH"], "logic": "and",
        "conditions": [{"field": "close", "op": ">=", "value": 10.0}],
        "cooldown_seconds": 3600, "severity": "info", "enabled": True,
    }


def _sector_rule() -> dict:
    return {
        "id": "r_sector", "name": "板块监控", "type": "sector", "enabled": True,
        "scope": "all", "sector_kind": "index",
        "sector_targets": [{
            "key": "index:000001.SH", "kind": "index",
            "name": "上证指数", "symbol": "000001.SH",
        }],
        "sector_trigger": "change_pct", "direction": "up", "threshold_pct": 1.0,
        "window_minutes": 5, "cooldown_seconds": 0, "severity": "info",
    }


def _abnormal_rule() -> dict:
    return {
        "id": "r_abnormal", "name": "异动监控", "type": "abnormal", "enabled": True,
        "scope": "all", "symbols": [], "threshold_pct": 70, "direction": "both",
        "abnormal_window": "any", "cooldown_seconds": 0, "severity": "warn",
    }


def _date_rule() -> dict:
    return {
        "id": "r_date", "name": "到期提醒", "type": "date", "enabled": True,
        "scope": "symbols", "symbols": ["600000.SH"],
        "remind_date": TODAY.isoformat(), "lead_days": 0,
        "cooldown_seconds": 86400, "severity": "info",
    }


def _abnormal_rows(closeness: float) -> list[dict]:
    return [{
        "symbol": "600000.SH", "name": "浦发银行", "board": "主板", "st": False,
        "close": 10.0, "rt_pct": 0.05,
        "windows": {
            "3d": {
                "value": 0.15 if closeness >= 0.7 else 0.05,
                "threshold": 0.2,
                "closeness": closeness,
            },
        },
    }]


def _run_two_rounds(
    tmp_path, *, trading_verdict: bool, snapshot_date: date,
) -> list[dict]:
    """跑两轮: 第一轮条件未触发, 第二轮条件触发 (边缘触发需要 False→True)。"""
    engine = MonitorRuleEngine()
    repo = _Repo(tmp_path)
    engine.set_sector_monitor_service(SectorMonitorService(repo))
    engine.set_rules([_price_rule(), _sector_rule(), _abnormal_rule(), _date_rule()])

    svc = QuoteService.__new__(QuoteService)
    svc._repo = repo
    svc._app_state = SimpleNamespace(monitor_engine=engine, repo=repo)
    svc._abnormal_last_eval = 0.0
    svc._holiday_active = False

    stock_df = pl.DataFrame({
        "symbol": ["600000.SH"], "close": [10.0], "change_pct": [0.05],
    })
    broadcast: list[dict] = []
    state = {"round": 0}

    def _index_quotes():
        pct = 0.5 if state["round"] == 0 else 1.2
        return pl.DataFrame({
            "symbol": ["000001.SH"], "name": ["上证指数"],
            "close": [3000.0], "change_pct": [pct],
        })

    def _overview(*args, **kwargs):
        closeness = 0.5 if state["round"] == 0 else 0.9
        return {"rows": _abnormal_rows(closeness)}

    with (
        patch.object(QuoteService, "_is_continuous_trading", return_value=True),
        patch("app.services.trading_day.is_trading_day", return_value=trading_verdict),
        patch.object(QuoteService, "get_enriched_today", return_value=(stock_df, snapshot_date)),
        patch.object(QuoteService, "get_index_quotes", side_effect=_index_quotes),
        patch.object(QuoteService, "_inject_intraday_signals", side_effect=lambda df, e, at: df),
        patch.object(QuoteService, "_enrich_alerts_ext", lambda self, alerts: None),
        patch.object(QuoteService, "_broadcast_alerts", lambda self, alerts: broadcast.extend(alerts)),
        patch.object(QuoteService, "_maybe_send_system_notifications", lambda self, alerts: None),
        patch.object(QuoteService, "_maybe_send_webhook", lambda self, events, engine: None),
        patch("app.services.abnormal_moves.build_overview", side_effect=_overview),
        patch("app.services.alert_store.append_many", lambda *a, **k: None),
        patch("app.services.quote_service.cn_today", return_value=TODAY),
        patch("app.strategy.monitor.cn_today", return_value=TODAY),
    ):
        for i in range(2):
            state["round"] = i
            svc._abnormal_last_eval = 0.0  # 模拟两轮间隔 ≥30s
            svc._evaluate_monitors(stock_df, None)
    return broadcast


def test_holiday_gate_blocks_realtime_sector_and_abnormal_keeps_date(tmp_path):
    """节假日 (_holiday_gate 拦截): 即使快照看似当日, 也不得发实时/板块/异动告警。"""
    alerts = _run_two_rounds(tmp_path, trading_verdict=False, snapshot_date=TODAY)
    rule_ids = {ev["rule_id"] for ev in alerts}
    assert "r_price" not in rule_ids
    assert "r_sector" not in rule_ids
    assert "r_abnormal" not in rule_ids
    # 纯日历提醒不依赖行情, 按既有逻辑照常评估
    assert rule_ids == {"r_date"}


def test_stale_snapshot_blocks_stock_and_abnormal_but_allows_index_sector(tmp_path):
    """正常交易日但 stock_ready=False (昨日陈旧快照): 股票/异动轮不得 emit;
    指数板块轮只用新鲜指数快照, 与 stock_ready 解耦后仍应评估。"""
    alerts = _run_two_rounds(tmp_path, trading_verdict=True, snapshot_date=YESTERDAY)
    rule_ids = {ev["rule_id"] for ev in alerts}
    assert "r_price" not in rule_ids
    assert "r_abnormal" not in rule_ids
    assert rule_ids == {"r_sector", "r_date"}


def test_trading_day_with_fresh_snapshot_still_triggers_sector_and_abnormal(tmp_path):
    """正常交易日 + stock_ready=True: 股票/板块/异动/日期轮照常触发 (守卫不误伤)。"""
    alerts = _run_two_rounds(tmp_path, trading_verdict=True, snapshot_date=TODAY)
    rule_ids = {ev["rule_id"] for ev in alerts}
    assert rule_ids == {"r_price", "r_sector", "r_abnormal", "r_date"}
    for ev in alerts:
        if ev["rule_id"] in {"r_price", "r_sector", "r_abnormal"}:
            assert ev["bar_state"] == "intraday_forming"


def test_stale_index_quotes_cache_blocks_sector_with_fresh_stock(tmp_path):
    """股票快照是当日但指数缓存仍为昨日: 板块轮不得用昨日收盘指数发告警。"""
    repo = _Repo(tmp_path)
    engine = MonitorRuleEngine()
    engine.set_sector_monitor_service(SectorMonitorService(repo))
    engine.set_rules([_sector_rule()])
    svc = QuoteService()
    svc._repo = repo
    svc._app_state = SimpleNamespace(monitor_engine=engine, repo=repo)
    svc._abnormal_last_eval = 0.0
    svc._holiday_active = False
    def _stale_quotes(change_pct: float) -> pl.DataFrame:
        return pl.DataFrame({
            "symbol": ["000001.SH"], "name": ["上证指数"],
            "close": [3000.0], "change_pct": [change_pct],
        })

    svc._index_quotes_cache = _stale_quotes(0.5)
    svc._index_quotes_date = YESTERDAY
    svc._index_symbol_count = 1
    stock_df = pl.DataFrame({
        "symbol": ["600000.SH"], "close": [10.0], "change_pct": [0.05],
    })
    broadcast: list[dict] = []
    with (
        patch.object(QuoteService, "_is_continuous_trading", return_value=True),
        patch("app.services.trading_day.is_trading_day", return_value=True),
        patch.object(QuoteService, "get_enriched_today", return_value=(stock_df, TODAY)),
        patch.object(QuoteService, "_inject_intraday_signals", side_effect=lambda df, e, at: df),
        patch.object(QuoteService, "_enrich_alerts_ext", lambda self, alerts: None),
        patch.object(QuoteService, "_broadcast_alerts", lambda self, alerts: broadcast.extend(alerts)),
        patch.object(QuoteService, "_maybe_send_system_notifications", lambda self, alerts: None),
        patch.object(QuoteService, "_maybe_send_webhook", lambda self, events, engine: None),
        patch("app.services.alert_store.append_many", lambda *a, **k: None),
        patch("app.services.quote_service.cn_today", return_value=TODAY),
        patch("app.strategy.monitor.cn_today", return_value=TODAY),
    ):
        for i in range(2):
            if i == 1:
                # 第 2 轮旧日缓存涨幅上穿阈值: 旧实现会据此发出板块告警
                svc._index_quotes_cache = _stale_quotes(2.0)
                svc._index_quotes_date = YESTERDAY
            svc._abnormal_last_eval = 0.0
            svc._evaluate_monitors(stock_df, None)
    assert [ev for ev in broadcast if ev["rule_id"] == "r_sector"] == []
    assert svc.get_index_quotes().is_empty()


def test_index_sector_fires_without_stock_snapshot_but_concept_does_not(tmp_path):
    """交易日 stock_ready=False: 新鲜指数快照驱动 index 规则触发, concept 规则不触发。"""
    config = ExtConfig(
        id="concept_test",
        label="概念测试",
        mode="snapshot",
        fields=[
            ExtField("symbol", "string", "标的代码"),
            ExtField("concept", "string", "所属概念"),
        ],
    )
    ExtConfigStore(tmp_path).upsert(config)
    pl.DataFrame({
        "symbol": ["A", "B", "C", "D", "E"],
        "concept": ["人工智能"] * 5,
    }).write_parquet(tmp_path / "ext_data" / config.id / "part.parquet")

    repo = _Repo(tmp_path)
    service = SectorMonitorService(repo)
    concept_target = next(
        t for t in service.list_targets()["concept"] if t["name"] == "人工智能"
    )
    concept_rule = {
        "id": "r_concept", "name": "概念监控", "type": "sector", "enabled": True,
        "scope": "all", "sector_kind": "concept", "sector_targets": [concept_target],
        "sector_trigger": "change_pct", "direction": "up", "threshold_pct": 1.0,
        "window_minutes": 5, "cooldown_seconds": 0, "severity": "info",
    }
    engine = MonitorRuleEngine()
    engine.set_sector_monitor_service(service)
    engine.set_rules([_sector_rule(), concept_rule])

    svc = QuoteService()
    svc._repo = repo
    svc._app_state = SimpleNamespace(monitor_engine=engine, repo=repo)
    svc._abnormal_last_eval = 0.0
    svc._holiday_active = False

    def _index_quotes(pct: float) -> pl.DataFrame:
        return pl.DataFrame({
            "symbol": ["000001.SH"], "name": ["上证指数"],
            "close": [3000.0], "change_pct": [pct],
        })

    def _stock_frame(pct: float) -> pl.DataFrame:
        return pl.DataFrame({
            "symbol": ["A", "B", "C", "D", "E"],
            "name": ["甲", "乙", "丙", "丁", "戊"],
            "close": [10.0] * 5,
            "change_pct": [pct] * 5,
        })

    svc._index_quotes_cache = _index_quotes(0.5)
    svc._index_quotes_date = TODAY
    svc._index_symbol_count = 1
    broadcast: list[dict] = []
    state = {"round": 0}

    def _enriched_today():
        return _stock_frame(0.005 if state["round"] == 0 else 0.02), YESTERDAY

    with (
        patch.object(QuoteService, "_is_continuous_trading", return_value=True),
        patch("app.services.trading_day.is_trading_day", return_value=True),
        patch.object(QuoteService, "get_enriched_today", side_effect=_enriched_today),
        patch.object(QuoteService, "_inject_intraday_signals", side_effect=lambda df, e, at: df),
        patch.object(QuoteService, "_enrich_alerts_ext", lambda self, alerts: None),
        patch.object(QuoteService, "_broadcast_alerts", lambda self, alerts: broadcast.extend(alerts)),
        patch.object(QuoteService, "_maybe_send_system_notifications", lambda self, alerts: None),
        patch.object(QuoteService, "_maybe_send_webhook", lambda self, events, engine: None),
        patch("app.services.alert_store.append_many", lambda *a, **k: None),
        patch("app.services.quote_service.cn_today", return_value=TODAY),
        patch("app.strategy.monitor.cn_today", return_value=TODAY),
    ):
        for i in range(2):
            state["round"] = i
            if i == 1:
                svc._index_quotes_cache = _index_quotes(1.2)
                svc._index_quotes_date = TODAY
            svc._evaluate_monitors(_stock_frame(0.005), None)

    rule_ids = {ev["rule_id"] for ev in broadcast}
    assert rule_ids == {"r_sector"}
    assert all(ev["sector_kind"] == "index" for ev in broadcast)
