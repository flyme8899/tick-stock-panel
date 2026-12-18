"""告警 uid 精确删除回归测试 (P1-5)。

背景: monitor.evaluate() 同轮多条告警共享同一毫秒 ts; 旧实现 alert_store.delete_one
与 DELETE /api/alerts/{ts} 只按 ts 删第一条, 前端也按 confirmTs === ev.ts 高亮确认态,
导致同批误删/整批串行确认。修复后:
  - append/append_many 落盘前为每条无 uid 事件分配全局唯一 uid (ts-boot_id-seq);
  - delete_one 优先按 uid 精确删除, 兼容旧记录按整数 ts 回退删第一条无 uid 记录;
  - DELETE /api/alerts/{alert_id} 接受 str, uid 与旧 ts 都可用;
  - quote_service SSE strategy_alert payload 携带与落盘一致的 uid。
"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import patch

import polars as pl
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.alerts import router
from app.services import alert_store


def _client(tmp_path) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    return TestClient(app)


def _read_raw(tmp_path) -> list[dict]:
    p = tmp_path / "user_data" / "alerts.jsonl"
    if not p.exists():
        return []
    return [
        json.loads(line)
        for line in p.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_append_many_assigns_unique_uid_for_same_ms_batch(tmp_path):
    ts = int(time.time() * 1000)
    events = [
        {"ts": ts, "rule_id": f"r{i}", "source": "monitor", "type": "price"}
        for i in range(5)
    ]
    alert_store.append_many(tmp_path, events)
    persisted = _read_raw(tmp_path)
    assert len(persisted) == 5
    uids = [ev.get("uid") for ev in persisted]
    assert all(isinstance(u, str) and u for u in uids)
    assert len(set(uids)) == 5
    # 落盘与调用方事件对象一致 (SSE 路径复用同一批事件)
    assert [ev.get("uid") for ev in events] == uids


def test_uid_unique_across_process_restart_same_ms(tmp_path, monkeypatch):
    """跨进程重启 (boot 标识切换 + 序号归零) 后同毫秒写入不得复用旧 uid。"""
    ts = int(time.time() * 1000)
    monkeypatch.setattr(alert_store, "_uid_seq", 0)
    first = {"ts": ts, "rule_id": "r_before", "source": "monitor", "type": "price"}
    alert_store.append(tmp_path, first)
    old_uid = first["uid"]
    assert isinstance(getattr(alert_store, "_BOOT_ID", None), str)
    assert alert_store._BOOT_ID

    # 模拟进程重启: 新启动标识 + 同一毫秒 ts 的序号从 0 重新开始。
    monkeypatch.setattr(alert_store, "_uid_seq", 0)
    monkeypatch.setattr(alert_store, "_BOOT_ID", "restart")
    second = {"ts": ts, "rule_id": "r_after", "source": "monitor", "type": "price"}
    alert_store.append(tmp_path, second)

    assert second["uid"] != old_uid
    assert len({ev["uid"] for ev in _read_raw(tmp_path)}) == 2


def test_delete_one_by_uid_removes_only_that_record(tmp_path):
    ts = int(time.time() * 1000)
    events = [
        {"ts": ts, "rule_id": f"r{i}", "source": "monitor", "type": "price"}
        for i in range(5)
    ]
    alert_store.append_many(tmp_path, events)
    target_uid = events[2]["uid"]
    assert alert_store.delete_one(tmp_path, target_uid) is True
    remaining = _read_raw(tmp_path)
    assert [ev["rule_id"] for ev in remaining] == ["r0", "r1", "r3", "r4"]
    # 再删同一个 uid: 已不存在, 不误删同 ts 其他记录
    assert alert_store.delete_one(tmp_path, target_uid) is False
    assert len(_read_raw(tmp_path)) == 4


def test_delete_one_falls_back_to_ts_for_legacy_records(tmp_path):
    ts = 1700000000123
    p = tmp_path / "user_data" / "alerts.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    legacy = [
        {"ts": ts, "rule_id": "old0", "source": "monitor", "type": "price"},
        {"ts": ts, "rule_id": "old1", "source": "monitor", "type": "price"},
    ]
    p.write_text("\n".join(json.dumps(ev) for ev in legacy) + "\n", encoding="utf-8")
    assert alert_store.delete_one(tmp_path, ts) is True
    remaining = _read_raw(tmp_path)
    assert [ev["rule_id"] for ev in remaining] == ["old1"]
    # 旧调用方传纯数字字符串同样回退 ts
    assert alert_store.delete_one(tmp_path, str(ts)) is True
    assert _read_raw(tmp_path) == []
    assert alert_store.delete_one(tmp_path, ts) is False


def test_delete_one_bare_ts_never_removes_uid_record(tmp_path):
    """裸 ts 回退只用于无 uid 的历史记录, 不得误删同毫秒已有 uid 的新记录。"""
    ts = 1700000000456
    p = tmp_path / "user_data" / "alerts.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {"ts": ts, "rule_id": "new_with_uid", "source": "monitor", "type": "price",
         "uid": f"{ts}-bootid-1"},
        {"ts": ts, "rule_id": "legacy_no_uid", "source": "monitor", "type": "price"},
    ]
    p.write_text("\n".join(json.dumps(ev) for ev in records) + "\n", encoding="utf-8")

    assert alert_store.delete_one(tmp_path, ts) is True
    assert [ev["rule_id"] for ev in _read_raw(tmp_path)] == ["new_with_uid"]
    # 只剩带 uid 的新记录时, 裸 ts 不得命中
    assert alert_store.delete_one(tmp_path, ts) is False
    assert [ev["rule_id"] for ev in _read_raw(tmp_path)] == ["new_with_uid"]


def test_delete_api_accepts_uid_and_legacy_ts(tmp_path):
    client = _client(tmp_path)
    ts = int(time.time() * 1000)
    events = [
        {"ts": ts, "rule_id": f"r{i}", "source": "monitor", "type": "price"}
        for i in range(3)
    ]
    alert_store.append_many(tmp_path, events)
    # 按 uid 删中间一条
    resp = client.delete(f"/api/alerts/{events[1]['uid']}")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"ok": True}
    assert [ev["rule_id"] for ev in _read_raw(tmp_path)] == ["r0", "r2"]
    # 未知 uid → 404 (不 500)
    assert client.delete("/api/alerts/nonexistent-uid").status_code == 404
    # 空白标识 → 400
    assert client.delete("/api/alerts/%20").status_code == 400
    # Unicode 上标数字 / 超长数字串不得让 int() 抛 ValueError 变 500
    assert client.delete("/api/alerts/%C2%B2").status_code == 404
    assert alert_store.delete_one(tmp_path, "1" * 5000) is False
    # 旧整数 ts 兼容: 只剩一条无 uid 的历史记录
    p = tmp_path / "user_data" / "alerts.jsonl"
    p.write_text(
        json.dumps({"ts": ts, "rule_id": "legacy", "source": "monitor"}) + "\n",
        encoding="utf-8",
    )
    resp = client.delete(f"/api/alerts/{ts}")
    assert resp.status_code == 200, resp.text
    assert _read_raw(tmp_path) == []
    assert client.delete(f"/api/alerts/{ts}").status_code == 404


class _Repo:
    def __init__(self, data_dir, today):
        self.store = SimpleNamespace(data_dir=data_dir)
        self._today = today

    def get_name_map(self, symbols=None):
        return {"600000.SH": "浦发银行"}

    def get_enriched_latest_asset(self, asset_type, refresh=True):
        return pl.DataFrame(), None


def test_quote_service_sse_payload_carries_persisted_uid(tmp_path):
    from datetime import date as date_cls

    from app.services.quote_service import QuoteService
    from app.strategy.monitor import MonitorRuleEngine

    today = date_cls(2026, 9, 18)
    engine = MonitorRuleEngine()
    engine.set_rules([{
        "id": "r_px", "name": "价格提醒", "type": "price", "asset_type": "stock",
        "scope": "symbols", "symbols": ["600000.SH"], "logic": "and",
        "conditions": [{"field": "close", "op": ">=", "value": 10.0}],
        "cooldown_seconds": 3600, "severity": "info", "enabled": True,
    }])
    repo = _Repo(tmp_path, today)
    svc = QuoteService.__new__(QuoteService)
    svc._repo = repo
    svc._app_state = SimpleNamespace(monitor_engine=engine, repo=repo)
    svc._abnormal_last_eval = 0.0
    broadcast: list[dict] = []
    stock_df = pl.DataFrame({
        "symbol": ["600000.SH"], "close": [12.0], "change_pct": [0.05],
    })
    with (
        patch.object(QuoteService, "_is_continuous_trading", return_value=True),
        patch.object(QuoteService, "_holiday_gate", return_value=True),
        patch.object(QuoteService, "get_enriched_today", return_value=(stock_df, today)),
        patch.object(QuoteService, "_inject_intraday_signals", side_effect=lambda df, e, at: df),
        patch.object(QuoteService, "_enrich_alerts_ext", lambda self, alerts: None),
        patch.object(QuoteService, "_broadcast_alerts", lambda self, alerts: broadcast.extend(alerts)),
        patch.object(QuoteService, "_maybe_send_system_notifications", lambda self, alerts: None),
        patch.object(QuoteService, "_maybe_send_webhook", lambda self, events, engine: None),
        patch("app.services.quote_service.cn_today", return_value=today),
        patch("app.strategy.monitor.cn_today", return_value=today),
    ):
        svc._evaluate_monitors(stock_df, None)

    persisted = _read_raw(tmp_path)
    assert len(persisted) == 1 and len(broadcast) == 1
    assert persisted[0].get("uid")
    assert broadcast[0].get("uid") == persisted[0]["uid"]
