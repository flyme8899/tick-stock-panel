"""Batch 2B: news scheduler 防阻塞、错峰、单源熔断/看门狗/只读状态。"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.market_time import CN_TZ
from app.news import scheduler as sch


def _quiet_scheduler(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sch, "backfill_mentions", lambda lexicon: None)
    monkeypatch.setattr(sch, "get_lexicon", lambda: None)
    monkeypatch.setattr("app.news.push.tick", lambda now: None)
    monkeypatch.setattr(sch.NewsScheduler, "_run_em724", lambda self, stamp: None)


def _wait_for(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def test_startup_offsets_stagger_enabled_sources_deterministically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixed = datetime(2026, 10, 9, 10, 0, tzinfo=CN_TZ)
    monkeypatch.setattr(sch, "cn_now", lambda: fixed)
    monkeypatch.setattr(sch, "SOURCE_STARTUP_STAGGER_S", 3.0)
    enabled = {"cls", "wscn", "sec"}
    monkeypatch.setattr(sch, "source_enabled", lambda source: source in enabled)

    first = sch.NewsScheduler()
    second = sch.NewsScheduler()
    base = fixed.timestamp()
    assert first._next == {
        "cls": base,
        "wscn": base + 3.0,
        "sec": base + 6.0,
    }
    assert second._next == first._next


def test_slow_etf_flow_does_not_block_loop_and_does_not_reenter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [datetime(2026, 10, 9, 10, 0, tzinfo=CN_TZ)]
    monkeypatch.setattr(sch, "cn_now", lambda: clock[0])
    monkeypatch.setattr(sch, "SOURCE_STARTUP_STAGGER_S", 0.0)
    monkeypatch.setattr(sch, "source_enabled", lambda source: source in {"cls", "etf_flow"})
    _quiet_scheduler(monkeypatch)

    etf_started = threading.Event()
    release_etf = threading.Event()
    etf_calls: list[str] = []
    other_calls: list[str] = []
    push_calls: list[datetime] = []

    def run_due(source: str) -> dict:
        if source == "etf_flow":
            etf_calls.append(source)
            etf_started.set()
            assert release_etf.wait(5.0)
            return {"found": True, "pending": False}
        other_calls.append(source)
        return {"inserted": 0, "duplicate": 0}

    monkeypatch.setattr(sch, "run_due", run_due)
    monkeypatch.setattr("app.news.push.tick", lambda now: push_calls.append(now))

    sched = sch.NewsScheduler()
    try:
        started = time.monotonic()
        sched._run_iteration(clock[0])
        assert time.monotonic() - started < 1.0
        assert etf_started.wait(2.0)
        assert other_calls == ["cls"]
        assert push_calls == [clock[0]]
        assert sched.status()["etf_worker_running"] is True

        # 已有 etf worker 在跑时再次进入主循环不得重入第二个抽取
        sched._next["cls"] = 0.0
        sched._run_iteration(clock[0])
        assert len(etf_calls) == 1
        assert other_calls == ["cls", "cls"]
        assert sched.status()["etf_busy_skips"] >= 1
    finally:
        release_etf.set()
        sched.stop()
    assert _wait_for(
        lambda: not sched.status()["etf_worker_running"]
        and sched._next.get("etf_flow", 0.0) > clock[0].timestamp()
    )
    stats = sched.status()["sources"]["etf_flow"]
    assert stats["last_ok"] is True
    assert stats["last_outcome"] == "ok"
    assert sched._next["etf_flow"] > clock[0].timestamp()


def test_single_source_failure_backoff_circuit_and_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [datetime(2026, 10, 9, 10, 0, tzinfo=CN_TZ)]
    monkeypatch.setattr(sch, "cn_now", lambda: clock[0])
    monkeypatch.setattr(sch, "SOURCE_STARTUP_STAGGER_S", 0.0)
    monkeypatch.setattr(sch, "source_enabled", lambda source: source in {"cls", "wscn"})
    monkeypatch.setattr(sch, "SOURCE_FAILURE_THRESHOLD", 3)
    monkeypatch.setattr(sch, "SOURCE_RETRY_BACKOFF_S", 120.0)
    monkeypatch.setattr(sch, "SOURCE_CIRCUIT_BASE_S", 300.0)
    monkeypatch.setattr(sch, "SOURCE_CIRCUIT_MAX_S", 1800.0)
    _quiet_scheduler(monkeypatch)

    calls = {"cls": 0, "wscn": 0}
    mode = {"cls": "raise"}

    def run_due(source: str) -> dict:
        calls[source] += 1
        if source == "cls":
            if mode["cls"] == "raise":
                raise RuntimeError("boom")
            if mode["cls"] == "error":
                return {"inserted": 0, "duplicate": 0, "error": "source failed"}
        return {"inserted": 0, "duplicate": 0}

    monkeypatch.setattr(sch, "run_due", run_due)
    sched = sch.NewsScheduler()

    sched._run_iteration(clock[0])
    assert sched._next["cls"] == clock[0].timestamp() + 120.0
    assert sched.status()["sources"]["cls"]["consecutive_failures"] == 1
    assert sched.status()["sources"]["cls"]["circuit_open"] is False

    clock[0] += timedelta(seconds=1)
    mode["cls"] = "error"
    sched._next["cls"] = 0.0
    sched._next["wscn"] = 0.0
    sched._run_iteration(clock[0])
    assert sched.status()["sources"]["cls"]["consecutive_failures"] == 2
    assert sched.status()["sources"]["cls"]["circuit_open"] is False

    clock[0] += timedelta(seconds=1)
    mode["cls"] = "raise"
    sched._next["cls"] = 0.0
    sched._next["wscn"] = 0.0
    sched._run_iteration(clock[0])
    assert calls == {"cls": 3, "wscn": 3}
    state = sched.status()["sources"]["cls"]
    assert state["consecutive_failures"] == 3
    assert state["circuit_open"] is True
    open_until = sched._open_until["cls"]
    assert open_until == clock[0].timestamp() + 300.0
    assert sched._next["cls"] == open_until

    # 熔断期内即使 _next 被强制归零也不打 cls，但 wscn 继续正常工作
    clock[0] += timedelta(seconds=10)
    sched._next["cls"] = 0.0
    sched._next["wscn"] = 0.0
    sched._run_iteration(clock[0])
    assert calls == {"cls": 3, "wscn": 4}
    assert sched.status()["sources"]["cls"]["circuit_open"] is True

    # 冷却期满后自动恢复；成功清零熔断状态
    mode["cls"] = "ok"
    clock[0] = datetime.fromtimestamp(open_until + 1.0, CN_TZ)
    sched._next["cls"] = 0.0
    sched._next["wscn"] = 0.0
    sched._run_iteration(clock[0])
    assert calls["cls"] == 4
    state = sched.status()["sources"]["cls"]
    assert state["circuit_open"] is False
    assert state["consecutive_failures"] == 0
    assert "cls" not in sched._open_until


def test_loop_stall_watchdog_duration_stats_and_safe_status(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    fixed = datetime(2026, 10, 9, 10, 5, tzinfo=CN_TZ)
    monkeypatch.setattr(sch, "cn_now", lambda: fixed)
    monkeypatch.setattr(sch, "SOURCE_STARTUP_STAGGER_S", 0.0)
    monkeypatch.setattr(sch, "LOOP_STALL_WARN_S", 0.01)
    monkeypatch.setattr(sch, "source_enabled", lambda source: source == "cls")
    _quiet_scheduler(monkeypatch)

    def run_due(source: str) -> dict:
        time.sleep(0.03)
        return {"inserted": 0, "duplicate": 0}

    monkeypatch.setattr(sch, "run_due", run_due)
    sched = sch.NewsScheduler()
    with caplog.at_level("WARNING", logger=sch.logger.name):
        sched._run_iteration(fixed)
    assert any("资讯主循环本轮耗时" in rec.getMessage() for rec in caplog.records)
    status = sched.status()
    assert status["sources"]["cls"]["last_ok"] is True
    assert status["sources"]["cls"]["last_duration_s"] >= 0.02
    assert status["last_loop_duration_s"] >= 0.02
    assert status["loop_stalled"] is True

    sched._last_loop_duration_s = None
    sched._heartbeat_mono = time.monotonic() - 100.0
    caplog.clear()
    with caplog.at_level("WARNING", logger=sch.logger.name):
        assert sched._check_loop_stall() is True
    assert any("资讯主循环心跳停滞" in rec.getMessage() for rec in caplog.records)
    assert sched.status()["loop_stalled"] is True

    blob = json.dumps(sched.status(), ensure_ascii=False).lower()
    for forbidden in ("/", "\\", "secret", "token", "password", "data_dir"):
        assert forbidden not in blob


def test_news_health_exposes_safe_scheduler_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api import news as news_api

    monkeypatch.setattr(news_api, "health_payload", lambda: {"sources": []})
    sched = sch.NewsScheduler()
    app = FastAPI()
    app.include_router(news_api.router)
    app.state.news_scheduler = sched
    resp = TestClient(app).get("/api/news/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["sources"] == []
    assert body["scheduler"]["etf_worker_running"] is False
    assert "sources" in body["scheduler"]
    assert "data_dir" not in resp.text.lower()


def test_etf_flow_time_budget_pending_is_soft_and_keeps_pending_cadence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [datetime(2026, 10, 9, 10, 0, tzinfo=CN_TZ)]
    monkeypatch.setattr(sch, "cn_now", lambda: clock[0])
    monkeypatch.setattr(sch, "SOURCE_STARTUP_STAGGER_S", 0.0)
    monkeypatch.setattr(sch, "source_enabled", lambda source: source == "etf_flow")
    _quiet_scheduler(monkeypatch)
    calls: list[str] = []

    def run_due(source: str) -> dict:
        calls.append(source)
        return {
            "error": "单次抽取超出总时长预算",
            "pending": True,
            "outcome": "time_budget",
        }

    monkeypatch.setattr(sch, "run_due", run_due)
    sched = sch.NewsScheduler()
    try:
        for offset in range(3):
            clock[0] = datetime(2026, 10, 9, 10, 0, offset, tzinfo=CN_TZ)
            sched._next["etf_flow"] = 0.0
            sched._run_iteration(clock[0])
            assert _wait_for(lambda: not sched.status()["etf_worker_running"])
            assert sched._next["etf_flow"] == clock[0].timestamp() + 30 * 60
    finally:
        sched.stop()
    assert calls == ["etf_flow", "etf_flow", "etf_flow"]
    status = sched.status()
    stats = status["sources"]["etf_flow"]
    assert stats["last_ok"] is True
    assert stats["last_outcome"] == "time_budget"
    assert stats["consecutive_failures"] == 0
    assert stats["circuit_open"] is False
    assert "etf_flow" not in sched._open_until
