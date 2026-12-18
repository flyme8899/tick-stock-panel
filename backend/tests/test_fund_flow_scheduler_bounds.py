"""P1-4：资金流调度防卡死硬 deadline、板块独立 worker/熔断、gate 超时与 health 心跳。"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.fund_flow import jobs, query, scheduler, store
from app.fund_flow.circuit import CircuitBreaker, call_with_retry
from app.fund_flow.jobs import RunResult
from app.fund_flow.sources import AK_ALLOWLIST, SourceClients

CN = timezone(timedelta(hours=8))


def _day(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 10, 9, hour, minute, tzinfo=CN)


def _flags_env(monkeypatch: pytest.MonkeyPatch, **enabled: bool) -> None:
    names = {
        "stock": "FUND_FLOW_STOCK",
        "stock_intraday": "FUND_FLOW_STOCK_INTRADAY",
        "sector": "FUND_FLOW_SECTOR",
        "margin": "FUND_FLOW_MARGIN",
        "etf_shares": "FUND_FLOW_ETF_SHARES",
        "southbound": "FUND_FLOW_SOUTHBOUND",
        "northbound_turnover": "FUND_FLOW_NORTHBOUND_TURNOVER",
        "lhb_backup": "FUND_FLOW_LHB_BACKUP",
    }
    monkeypatch.setenv("FUND_FLOW_ENABLED", "true")
    for key, var in names.items():
        monkeypatch.setenv(var, "true" if enabled.get(key, False) else "false")
    # 这些边界用例只走 due_tasks 的定时路径，不让收盘补缺任务混进来阻塞/抢跑。
    monkeypatch.setattr(scheduler, "catchup_tasks", lambda *args, **kwargs: [])


def _sector_ak(industry_rows, concept_rows):
    def ak(name, **kwargs):
        if name == "stock_fund_flow_industry":
            return industry_rows() if callable(industry_rows) else industry_rows
        if name == "stock_fund_flow_concept":
            return concept_rows() if callable(concept_rows) else concept_rows
        return []

    return ak


def _sector_good(name, **kwargs):
    if name == "stock_fund_flow_industry":
        return [{"行业": "银行", "净额": "1亿"}]
    if name == "stock_fund_flow_concept":
        return [{"概念": "白酒", "净额": "1亿"}]
    return []


def test_sector_worker_does_not_block_main_loop(tmp_path, monkeypatch) -> None:
    """板块卡住时主循环仍要快速返回，并且同一轮里的其他任务照常调度。"""
    _flags_env(monkeypatch, sector=True, margin=True)
    jobs.reset_sector_cache()
    entered = threading.Event()
    release = threading.Event()
    margin_called = {"n": 0}

    def ak(name, **kwargs):
        if name == "stock_fund_flow_industry":
            entered.set()
            release.wait(5)
            return [{"行业": "银行", "净额": "1亿"}]
        if name == "stock_fund_flow_concept":
            return [{"概念": "白酒", "净额": "1亿"}]
        if name.startswith("stock_margin") or name.startswith("fund_scale"):
            margin_called["n"] += 1
            return []
        raise AssertionError(name)

    worker = scheduler.FundFlowWorker()
    clients = SourceClients(ak_call=ak)
    try:
        started = time.monotonic()
        ran = worker.run_once(
            now=_day(10, 0),
            data_dir=tmp_path,
            clients=clients,
            symbols=[],
            trading=True,
            busy=False,
            detach_intraday=True,
        )
        elapsed = time.monotonic() - started
        assert elapsed < 3.0
        assert "sector_intraday" in ran
        assert "margin" in ran
        assert margin_called["n"] > 0
        assert entered.wait(3), "sector worker 没有启动"
        first_thread = worker._sector_thread
        status = worker.sector_status()
        assert status["busy"] is True
        assert status["elapsed_s"] is not None
        # 还没到 180 秒间隔：再跑一轮也不该重复投递
        again = worker.run_once(
            now=_day(10, 1),
            data_dir=tmp_path,
            clients=clients,
            symbols=[],
            trading=True,
            busy=False,
            detach_intraday=True,
        )
        assert again == []
        assert worker._sector_thread is first_thread
    finally:
        release.set()
        worker.wait_sector(5)
        jobs.reset_sector_cache()


def test_sector_hard_deadline_times_out_without_restarting(tmp_path, monkeypatch) -> None:
    """超过 SECTOR_DEADLINE_S 记 timeout + abandoned_count，孤儿线程退出前绝不重启。"""
    _flags_env(monkeypatch, sector=True)
    jobs.reset_sector_cache()
    clock = {"t": 1000.0}
    monkeypatch.setattr(scheduler, "time_time", lambda: clock["t"])
    entered = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    def ak(name, **kwargs):
        if name == "stock_fund_flow_industry":
            calls["n"] += 1
            entered.set()
            release.wait(5)
            return [{"行业": "银行", "净额": "1亿"}]
        return [{"概念": "白酒", "净额": "1亿"}]

    worker = scheduler.FundFlowWorker()
    clients = SourceClients(ak_call=ak)

    def round_at(minute: int, t: float, hour: int = 10) -> list[str]:
        clock["t"] = t
        return worker.run_once(
            now=_day(hour, minute),
            data_dir=tmp_path,
            clients=clients,
            symbols=[],
            trading=True,
            busy=False,
            detach_intraday=True,
        )

    try:
        ran = round_at(0, 1000.0)
        assert "sector_intraday" in ran
        assert entered.wait(3)
        first_thread = worker._sector_thread
        assert round_at(1, 1060.0) == []

        # 即使把 last_attempt_at 拨旧让 due_tasks 再次点名，单飞也不许起第二个线程
        store.update_kind_state(
            tmp_path, "sector_intraday", last_attempt_at="2026-10-09T09:50:00+08:00",
        )
        assert round_at(2, 1000.0 + 120.0) == []
        assert calls["n"] == 1
        assert worker._sector_thread is first_thread

        # 超过硬 deadline：记 timeout 与 abandoned_count=1；线程还活着，不重启
        clock["t"] = 1000.0 + scheduler.SECTOR_DEADLINE_S + 1
        assert round_at(3, clock["t"]) == []
        assert calls["n"] == 1
        assert worker._sector_thread is first_thread
        saved = store.load_state(tmp_path)["kinds"]["sector_intraday"]
        assert saved["last_outcome"] == "timeout"
        assert saved["abandoned_count"] == 1

        # 下一轮：孤儿线程仍未退出 → 不重复计数、不重启
        assert round_at(6, 1000.0 + 361.0) == []
        assert calls["n"] == 1
        assert store.load_state(tmp_path)["kinds"]["sector_intraday"]["abandoned_count"] == 1

        # 孤儿真正退出后才允许再次投递
        release.set()
        first_thread.join(5)
        assert not first_thread.is_alive()
        # P3-1：超时作废的孤儿线程严禁在退出前写分区或改 kind state
        assert not store.partition_file(tmp_path, "industry", "2026-10-09").exists()
        assert not store.partition_file(tmp_path, "concept", "2026-10-09").exists()
        stale_kinds = store.load_state(tmp_path)["kinds"]
        assert "industry" not in stale_kinds
        assert "concept" not in stale_kinds
        jobs.reset_sector_cache()
        ran_after = round_at(9, 1000.0 + 541.0)
        assert "sector_intraday" in ran_after
        worker.wait_sector(5)
        assert calls["n"] == 2
        assert worker.sector_status()["busy"] is False
        final = store.load_state(tmp_path)["kinds"]["sector_intraday"]
        assert final["last_outcome"] == "ok"
        assert final["last_success_at"] == _day(10, 9).isoformat(timespec="seconds")
    finally:
        release.set()
        worker.wait_sector(5)
        jobs.reset_sector_cache()


def test_sector_abandoned_limit_disables_for_day(tmp_path, monkeypatch, caplog) -> None:
    """abandoned_count 达到 SECTOR_MAX_ABANDONED 后当天停用并打 WARNING。"""
    _flags_env(monkeypatch, sector=True)
    jobs.reset_sector_cache()
    clock = {"t": 1000.0}
    monkeypatch.setattr(scheduler, "time_time", lambda: clock["t"])
    entered = threading.Event()
    release = threading.Event()
    calls = {"n": 0}
    blocking = {"on": True}

    def ak(name, **kwargs):
        if name == "stock_fund_flow_industry":
            calls["n"] += 1
            if blocking["on"]:
                entered.set()
                release.wait(5)
            return [{"行业": "银行", "净额": "1亿"}]
        if name == "stock_fund_flow_concept":
            return [{"概念": "白酒", "净额": "1亿"}]
        return []

    worker = scheduler.FundFlowWorker()
    clients = SourceClients(ak_call=ak)

    def round_at(minute: int, t: float) -> list[str]:
        clock["t"] = t
        return worker.run_once(
            now=_day(10, minute),
            data_dir=tmp_path,
            clients=clients,
            symbols=[],
            trading=True,
            busy=False,
            detach_intraday=True,
        )

    try:
        with caplog.at_level(logging.WARNING):
            round_at(0, 1000.0)
            assert entered.wait(3)
            round_at(3, 1181.0)  # 第一次 timeout → abandoned=1
            assert store.load_state(tmp_path)["kinds"]["sector_intraday"]["abandoned_count"] == 1
            release.set()
            worker.wait_sector(5)
            release.clear()
            entered.clear()
            jobs.reset_sector_cache()
            round_at(6, 1361.0)  # 旧线程已退出 → 第二次投递
            assert entered.wait(3)
            assert calls["n"] == 2
            round_at(9, 1541.0)  # 第二次 timeout → abandoned=2 → 当天停用
            saved = store.load_state(tmp_path)["kinds"]["sector_intraday"]
            assert saved["abandoned_count"] == 2
            assert saved["last_outcome"] == "timeout"
            assert saved.get("disabled_date") == "2026-10-09"
            messages = [record.getMessage() for record in caplog.records]
            assert any("停用" in message for message in messages), messages

            # 当天后续轮次不再投递
            release.set()
            worker.wait_sector(5)
            before = calls["n"]
            assert round_at(12, 1721.0) == []
            assert calls["n"] == before

            body = query.health(tmp_path)
            assert body["sector"]["abandoned"] == 2
            assert body["sector"]["last_outcome"] == "timeout"
    finally:
        release.set()
        worker.wait_sector(5)
        jobs.reset_sector_cache()


def test_sector_intraday_records_outcome_and_success_stamp(tmp_path, monkeypatch) -> None:
    _flags_env(monkeypatch, sector=True)
    jobs.reset_sector_cache()
    worker = scheduler.FundFlowWorker()
    clients = SourceClients(ak_call=_sector_good)
    ran = worker.run_once(
        now=_day(10, 0),
        data_dir=tmp_path,
        clients=clients,
        symbols=[],
        trading=True,
        busy=False,
        detach_intraday=False,
    )
    assert "sector_intraday" in ran
    saved = store.load_state(tmp_path)["kinds"]["sector_intraday"]
    assert saved["last_outcome"] == "ok"
    assert saved["last_success_at"] == _day(10, 0).isoformat(timespec="seconds")
    hb = store.load_state(tmp_path)["kinds"]["_scheduler"]
    assert isinstance(hb.get("last_round_s"), (int, float))

    monkeypatch.setattr(
        scheduler.jobs,
        "sync_sectors",
        lambda *a, **kw: RunResult(kind=kw["kind"], errors=["sector down"]),
    )
    ran_fail = worker.run_once(
        now=_day(10, 4),
        data_dir=tmp_path,
        clients=clients,
        symbols=[],
        trading=True,
        busy=False,
        detach_intraday=False,
    )
    assert "sector_intraday" in ran_fail
    saved = store.load_state(tmp_path)["kinds"]["sector_intraday"]
    assert saved["last_outcome"] == "error"
    assert saved["last_success_at"] == _day(10, 0).isoformat(timespec="seconds")


def test_sector_close_worker_does_not_block_main_loop(tmp_path, monkeypatch) -> None:
    """P2-2：盘后板块收盘快照也要走硬 deadline 旁路，卡住时主循环继续推进。"""
    _flags_env(monkeypatch, sector=True, margin=True)
    jobs.reset_sector_cache()
    clock = {"t": 1000.0}
    monkeypatch.setattr(scheduler, "time_time", lambda: clock["t"])
    entered = threading.Event()
    release = threading.Event()
    margin_calls = {"n": 0}

    def ak(name, **kwargs):
        if name == "stock_fund_flow_industry":
            entered.set()
            release.wait(5)
            return [{"行业": "银行", "净额": "1亿"}]
        if name == "stock_fund_flow_concept":
            return [{"概念": "白酒", "净额": "1亿"}]
        raise AssertionError(name)

    def fake_margin(*args, **kwargs):
        margin_calls["n"] += 1
        return RunResult(kind="margin")

    monkeypatch.setattr(scheduler.jobs, "sync_margin", fake_margin)
    worker = scheduler.FundFlowWorker()
    clients = SourceClients(ak_call=ak)
    try:
        started = time.monotonic()
        ran = worker.run_once(
            now=_day(15, 5),
            data_dir=tmp_path,
            clients=clients,
            symbols=[],
            trading=True,
            busy=False,
            detach_intraday=True,
        )
        elapsed = time.monotonic() - started
        assert elapsed < 3.0
        assert "sector_close" in ran
        assert "margin" in ran
        assert margin_calls["n"] == 1
        assert entered.wait(3), "sector_close worker 没有启动"
        first_thread = worker._sector_thread
        assert first_thread is not None and first_thread.is_alive()

        # 超过硬 deadline：记 sector_close timeout，孤儿线程退出前不重启
        clock["t"] = 1000.0 + scheduler.SECTOR_DEADLINE_S + 1
        assert worker.run_once(
            now=_day(15, 8),
            data_dir=tmp_path,
            clients=clients,
            symbols=[],
            trading=True,
            busy=False,
            detach_intraday=True,
        ) == []
        saved = store.load_state(tmp_path)["kinds"]["sector_close"]
        assert saved["last_outcome"] == "timeout"
        assert saved["abandoned_count"] == 1
        assert worker._sector_thread is first_thread

        # 释放孤儿线程：过期世代不得写分区或改状态
        release.set()
        first_thread.join(5)
        assert not first_thread.is_alive()
        assert not store.partition_file(tmp_path, "industry", "2026-10-09").exists()
        assert not store.partition_file(tmp_path, "concept", "2026-10-09").exists()
        assert worker.run_once(
            now=_day(15, 9),
            data_dir=tmp_path,
            clients=clients,
            symbols=[],
            trading=True,
            busy=False,
            detach_intraday=True,
        ) == []
        assert not worker._sector_running()

        # 冷却过后正常投递，并记录 close 成功结果
        clock["t"] = 1000.0 + 300.0
        jobs.reset_sector_cache()
        ran_ok = worker.run_once(
            now=_day(15, 36),
            data_dir=tmp_path,
            clients=clients,
            symbols=[],
            trading=True,
            busy=False,
            detach_intraday=True,
        )
        assert "sector_close" in ran_ok
        worker.wait_sector(5)
        final = store.load_state(tmp_path)["kinds"]["sector_close"]
        assert final["last_outcome"] == "ok"
        assert final["last_success_date"] == "2026-10-09"
        assert final["last_success_at"] == _day(15, 36).isoformat(timespec="seconds")
        for kind in ("industry", "concept"):
            frame = store.read_partition(tmp_path, kind, "2026-10-09")
            assert set(frame["snapshot"].to_list()) == {"close"}
            assert set(frame["captured_at"].to_list()) == {"2026-10-09T15:00:00"}
    finally:
        release.set()
        worker.wait_sector(5)
        jobs.reset_sector_cache()


def test_sector_close_records_error_outcome(tmp_path, monkeypatch) -> None:
    _flags_env(monkeypatch, sector=True)
    jobs.reset_sector_cache()

    def fake_sync(*args, **kwargs):
        return RunResult(kind=kwargs["kind"], errors=["sector close down"])

    monkeypatch.setattr(scheduler.jobs, "sync_sectors", fake_sync)
    worker = scheduler.FundFlowWorker()
    try:
        ran = worker.run_once(
            now=_day(15, 5),
            data_dir=tmp_path,
            clients=SourceClients(ak_call=lambda *_a, **_k: []),
            symbols=[],
            trading=True,
            busy=False,
            detach_intraday=True,
        )
        assert "sector_close" in ran
        worker.wait_sector(5)
        saved = store.load_state(tmp_path)["kinds"]["sector_close"]
        assert saved["last_outcome"] == "error"
        assert saved["last_error"] == "sector close down"
    finally:
        worker.wait_sector(5)
        jobs.reset_sector_cache()


def test_sync_sectors_stale_generation_does_not_write_or_update_state(tmp_path) -> None:
    jobs.reset_sector_cache()
    store.update_kind_state(tmp_path, "industry", last_error="old-error")

    def good_ak(name, **kwargs):
        if name == "stock_fund_flow_industry":
            return [{"行业": "银行", "净额": "1亿"}]
        return [{"概念": "白酒", "净额": "1亿"}]

    result = jobs.sync_sectors(
        tmp_path,
        SourceClients(ak_call=good_ak),
        kind="industry",
        trade_date="2026-10-09",
        captured_at="2026-10-09T15:05:00",
        snapshot="close",
        breaker=CircuitBreaker("sector", clock=lambda: 0.0),
        is_current=lambda: False,
    )
    assert jobs.STALE_GENERATION in result.errors
    assert result.wrote == 0
    assert not store.partition_file(tmp_path, "industry", "2026-10-09").exists()
    assert store.load_state(tmp_path)["kinds"]["industry"]["last_error"] == "old-error"

    jobs.reset_sector_cache()

    def boom(name, **kwargs):
        raise RuntimeError("sector boom")

    failed = jobs.sync_sectors(
        tmp_path,
        SourceClients(ak_call=boom),
        kind="industry",
        trade_date="2026-10-09",
        captured_at="2026-10-09T15:06:00",
        snapshot="close",
        breaker=CircuitBreaker("sector", clock=lambda: 0.0),
        sleeper=lambda _s: None,
        is_current=lambda: False,
    )
    assert failed.errors
    assert store.load_state(tmp_path)["kinds"]["industry"]["last_error"] == "old-error"
    jobs.reset_sector_cache()


def test_sector_cache_key_includes_snapshot(tmp_path) -> None:
    jobs.reset_sector_cache()
    clock = {"now": 500.0}
    calls: list[str] = []

    def ak(name, **kwargs):
        calls.append(name)
        if name == "stock_fund_flow_industry":
            return [{"行业": "银行", "净额": "1亿"}]
        return [{"概念": "白酒", "净额": "1亿"}]

    clients = SourceClients(ak_call=ak)
    first = jobs.fetch_sector_rows(clients, "industry", snapshot="intraday", clock=lambda: clock["now"])
    jobs.fetch_sector_rows(clients, "industry", snapshot="close", clock=lambda: clock["now"] + 5)
    again = jobs.fetch_sector_rows(clients, "industry", snapshot="intraday", clock=lambda: clock["now"] + 10)
    assert calls == ["stock_fund_flow_industry", "stock_fund_flow_industry"]
    assert first == again

    calls.clear()
    clock2 = {"now": 2000.0}
    breaker = CircuitBreaker("sector", clock=lambda: 0.0)
    r1 = jobs.sync_sectors(
        tmp_path, clients, kind="industry", trade_date="2026-10-09",
        captured_at="2026-10-09T10:00:00", snapshot="intraday", breaker=breaker,
        clock=lambda: clock2["now"],
    )
    r2 = jobs.sync_sectors(
        tmp_path, clients, kind="industry", trade_date="2026-10-09",
        captured_at="2026-10-09T15:05:00", snapshot="close", breaker=breaker,
        clock=lambda: clock2["now"] + 5,
    )
    assert not r1.errors and not r2.errors
    assert calls == ["stock_fund_flow_industry", "stock_fund_flow_industry"]
    frame = store.read_partition(tmp_path, "industry", "2026-10-09")
    assert set(frame["snapshot"].to_list()) == {"intraday", "close"}
    jobs.reset_sector_cache()


def test_sector_has_independent_breaker(tmp_path, monkeypatch) -> None:
    worker = scheduler.FundFlowWorker()
    assert "sector" in worker.breakers
    assert worker.breakers["sector"] is not worker.breakers["akshare"]
    flags = {
        "enabled": True, "stock": True, "stock_intraday": True, "sector": True,
        "margin": True, "etf_shares": True, "southbound": True,
        "northbound_turnover": True, "lhb_backup": True,
    }
    state = {"kinds": {}}
    only_sector = scheduler.due_tasks(
        _day(10, 0), trading=True, state=state, flags=flags, breakers_open={"sector"},
    )
    assert "sector_intraday" not in only_sector
    assert "margin" in only_sector
    assert "stock_intraday" in only_sector
    only_ak = scheduler.due_tasks(
        _day(10, 0), trading=True, state=state, flags=flags, breakers_open={"akshare"},
    )
    assert "sector_intraday" in only_ak
    assert "margin" not in only_ak

    seen: dict = {}

    def fake_sync(*args, **kwargs):
        seen["breaker"] = kwargs.get("breaker")
        return RunResult(kind=kwargs["kind"], errors=["sector down"])

    monkeypatch.setattr(scheduler.jobs, "sync_sectors", fake_sync)
    _flags_env(monkeypatch, sector=True)
    worker.run_once(
        now=_day(10, 0), data_dir=tmp_path,
        clients=SourceClients(ak_call=lambda *_a, **_k: []),
        symbols=[], trading=True, busy=False, detach_intraday=False,
    )
    assert seen["breaker"] is worker.breakers["sector"]
    assert worker.breakers["akshare"].consecutive_failures == 0

    seen.clear()
    worker.run_once(
        now=_day(16, 45), data_dir=tmp_path,
        clients=SourceClients(ak_call=lambda *_a, **_k: []),
        symbols=[], trading=True, busy=False, detach_intraday=False,
    )
    assert seen.get("breaker") is worker.breakers["sector"]

    for _ in range(worker.breakers["sector"].failure_limit):
        worker.breakers["sector"].failure()
    assert worker.breakers["sector"].allow() is False
    assert worker.breakers["akshare"].allow() is True


def test_akshare_gate_covers_margin_etf_and_timeout_only_sources() -> None:
    from app.fund_flow import sources

    gated = {
        "stock_margin_sse",
        "stock_margin_detail_sse",
        "stock_margin_szse",
        "stock_margin_detail_szse",
        "fund_etf_scale_sse",
        "fund_scale_daily_szse",
    }
    timeout_only = {"stock_lhb_detail_em", "stock_hsgt_hist_em"}
    assert gated <= sources._GATED_AK_NAMES
    assert set(sources._TIMEOUT_ONLY_AK_NAMES) == timeout_only
    assert set(sources._GATED_AK_NAMES).isdisjoint(sources._TIMEOUT_ONLY_AK_NAMES)
    assert (set(sources._GATED_AK_NAMES) | set(sources._TIMEOUT_ONLY_AK_NAMES)) <= AK_ALLOWLIST


def test_live_clients_routes_gated_and_timeout_only(monkeypatch) -> None:
    calls: list[tuple[str, str]] = []

    def fake_gated(name, **kwargs):
        calls.append(("gated", name))
        return []

    def fake_timeout(name, **kwargs):
        calls.append(("timeout_only", name))
        return []

    monkeypatch.setattr("app.eastmoney.akshare_gate.call_akshare", fake_gated)
    monkeypatch.setattr("app.eastmoney.akshare_gate.call_akshare_timeout_only", fake_timeout)
    from app.fund_flow.sources import live_clients

    clients = live_clients()
    six = [
        "stock_margin_sse", "stock_margin_detail_sse", "stock_margin_szse",
        "stock_margin_detail_szse", "fund_etf_scale_sse", "fund_scale_daily_szse",
    ]
    for name in six:
        clients.ak(name)
    for name in ("stock_lhb_detail_em", "stock_hsgt_hist_em"):
        clients.ak(name)
    assert calls == [("gated", name) for name in six] + [
        ("timeout_only", "stock_lhb_detail_em"),
        ("timeout_only", "stock_hsgt_hist_em"),
    ]


def test_timeout_only_mode_fills_timeout_without_limiter(monkeypatch) -> None:
    import requests

    from app.eastmoney.akshare_gate import install, reset_for_tests
    from app.eastmoney.client import EastMoneyLimiter
    from app.selection_fields.timeouts import REQUEST_TIMEOUT

    limiter_calls: list[object] = []
    limiter = EastMoneyLimiter(
        min_interval_s=1.0,
        clock=lambda: 0.0,
        sleeper=lambda seconds: limiter_calls.append(("sleep", seconds)),
        request=lambda url, **kwargs: limiter_calls.append(("request", url)),
        jitter=lambda: 0.0,
    )
    seen: list[tuple[str, object]] = []

    def original(self, method, url, *args, **kwargs):
        seen.append((str(url), kwargs.get("timeout")))
        return SimpleNamespace(status_code=200, url=url, content=b"ok", text="ok", headers={})

    saved = requests.sessions.Session.request
    requests.sessions.Session.request = original  # type: ignore[method-assign]
    reset_for_tests()
    try:
        install(limiter, timeout_only=True)
        session = requests.Session()
        session.get("https://datacenter-web.eastmoney.com/api/data/v1/get")
        session.get("http://data.10jqka.com.cn/funds/ggzjl/1/")
        assert seen[0] == ("https://datacenter-web.eastmoney.com/api/data/v1/get", REQUEST_TIMEOUT)
        assert seen[1][1] == REQUEST_TIMEOUT
        assert limiter_calls == []
    finally:
        reset_for_tests()
        requests.sessions.Session.request = saved  # type: ignore[method-assign]


def test_call_akshare_timeout_only_uses_timeout_mode(monkeypatch) -> None:
    import akshare as ak
    import requests

    from app.eastmoney import akshare_gate
    from app.selection_fields.timeouts import REQUEST_TIMEOUT

    seen: dict = {}

    def original(self, method, url, *args, **kwargs):
        seen["url"] = str(url)
        seen["timeout"] = kwargs.get("timeout")
        return SimpleNamespace(status_code=200, url=url, content=b"ok", text="ok", headers={})

    def fake_fn(**kwargs):
        requests.Session().get("https://datacenter-web.eastmoney.com/api/data/v1/get")
        return kwargs

    saved = requests.sessions.Session.request
    requests.sessions.Session.request = original  # type: ignore[method-assign]
    monkeypatch.setattr(ak, "stock_lhb_detail_em", fake_fn)
    akshare_gate.reset_for_tests()
    try:
        out = akshare_gate.call_akshare_timeout_only("stock_lhb_detail_em", start_date="2026-10-09")
        assert out == {"start_date": "2026-10-09"}
        assert seen == {
            "url": "https://datacenter-web.eastmoney.com/api/data/v1/get",
            "timeout": REQUEST_TIMEOUT,
        }
    finally:
        akshare_gate.reset_for_tests()
        requests.sessions.Session.request = saved  # type: ignore[method-assign]


def test_ths_pacer_is_independent_from_eastmoney_limiter() -> None:
    """东财 limiter 锁被占住时，同花顺翻页仍能继续走自己的 pacer。"""
    import requests

    from app.eastmoney.akshare_gate import install, reset_for_tests
    from app.eastmoney.client import EastMoneyLimiter

    locked = threading.Event()
    release = threading.Event()
    limiter_urls: list[str] = []

    def limited(url, **kwargs):
        limiter_urls.append(url)
        locked.set()
        release.wait(5)
        return SimpleNamespace(status_code=200, url=url, content=b"{}", text="{}", headers={})

    limiter = EastMoneyLimiter(
        min_interval_s=1.0,
        clock=lambda: 0.0,
        sleeper=lambda _s: None,
        request=limited,
        jitter=lambda: 0.0,
    )
    seen: list[str] = []

    def original(self, method, url, *args, **kwargs):
        seen.append(str(url))
        return SimpleNamespace(status_code=200, url=url, content=b"ok", text="ok", headers={})

    saved = requests.sessions.Session.request
    requests.sessions.Session.request = original  # type: ignore[method-assign]
    reset_for_tests()
    holder = threading.Thread(
        target=lambda: limiter.get("https://push2.eastmoney.com/api/qt/ulist.np/get"),
    )
    try:
        install(limiter)
        holder.start()
        assert locked.wait(2)
        started = time.monotonic()
        response = requests.Session().get(
            "http://data.10jqka.com.cn/funds/ggzjl/field/zdf/order/desc/ajax/1/free/1/",
            timeout=5,
        )
        elapsed = time.monotonic() - started
        assert response.status_code == 200
        assert elapsed < 1.0
        assert seen and seen[0].startswith("http://data.10jqka.com.cn/")
    finally:
        release.set()
        holder.join(5)
        reset_for_tests()
        requests.sessions.Session.request = saved  # type: ignore[method-assign]


def test_health_exposes_scheduler_heartbeat_and_sector_status(tmp_path, monkeypatch) -> None:
    from app.fund_flow import query

    now = datetime(2026, 10, 9, 10, 0, 30, tzinfo=CN)
    store.set_heartbeat_clock(lambda: datetime(2026, 10, 9, 10, 0, 0, tzinfo=CN))
    try:
        store.touch_heartbeat(tmp_path, deferred=None, last_round_s=1.5)
    finally:
        store.set_heartbeat_clock(None)
    monkeypatch.setattr(query, "cn_now", lambda: now)
    fake_worker = SimpleNamespace(
        deferred_reason=None,
        sector_status=lambda: {
            "busy": True, "elapsed_s": 12.5, "abandoned": 1, "last_outcome": "timeout",
        },
    )
    monkeypatch.setattr(query, "get_worker", lambda: fake_worker)
    body = query.health(tmp_path)
    assert body["scheduler"]["updated_at"] == "2026-10-09T10:00:00+08:00"
    assert body["scheduler"]["age_s"] == pytest.approx(30.0)
    assert body["scheduler"]["loop_stalled"] is False
    assert body["scheduler"]["last_round_s"] == pytest.approx(1.5)
    assert body["sector"]["busy"] is True
    assert body["sector"]["elapsed_s"] == pytest.approx(12.5)
    assert body["sector"]["abandoned"] == 1
    assert body["sector"]["last_outcome"] == "timeout"

    monkeypatch.setattr(query, "cn_now", lambda: now + timedelta(seconds=600))
    assert query.health(tmp_path)["scheduler"]["loop_stalled"] is True
    empty = tmp_path / "empty"
    empty.mkdir()
    assert query.health(empty)["scheduler"]["loop_stalled"] is True


def test_health_after_real_heartbeat_is_fresh(tmp_path) -> None:
    """真实 touch_heartbeat 写入带时区的心跳，health 不得误判停摆。"""
    store.set_heartbeat_clock(None)
    store.touch_heartbeat(tmp_path, deferred=None, last_round_s=0.2)
    stamp = store.load_state(tmp_path)["kinds"]["_scheduler"]["updated_at"]
    assert stamp.endswith("+08:00")
    body = query.health(tmp_path)
    assert body["scheduler"]["age_s"] is not None
    assert 0.0 <= body["scheduler"]["age_s"] < 5.0
    assert body["scheduler"]["loop_stalled"] is False


def test_heartbeat_is_beijing_time_on_utc_host(tmp_path, monkeypatch) -> None:
    """UTC 宿主上裸 datetime.now() 写出的心跳会早 8 小时 → 误判 loop_stalled。"""
    from datetime import UTC
    from datetime import datetime as real_datetime

    class UtcHostDatetime(real_datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return real_datetime.now(UTC).replace(tzinfo=None)
            return real_datetime.now(tz)

    monkeypatch.setattr(store, "datetime", UtcHostDatetime)
    store.set_heartbeat_clock(None)
    store.touch_heartbeat(tmp_path, deferred=None)
    stamp = store.load_state(tmp_path)["kinds"]["_scheduler"]["updated_at"]
    assert stamp.endswith("+08:00")
    body = query.health(tmp_path)
    assert body["scheduler"]["age_s"] is not None
    assert 0.0 <= body["scheduler"]["age_s"] < 5.0
    assert body["scheduler"]["loop_stalled"] is False


def test_sync_stock_intraday_stale_generation_does_not_write_last_error(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("FUND_FLOW_INTRADAY_PRIMARY", "ths")
    store.update_kind_state(tmp_path, "stock_intraday", last_error="old-error")

    def ak(name, **kwargs):
        raise RuntimeError("ths boom")

    result = jobs.sync_stock_intraday(
        tmp_path,
        SourceClients(ak_call=ak),
        trade_date="2026-10-09",
        captured_at="2026-10-09T10:00:00",
        breaker=CircuitBreaker("akshare", clock=lambda: 0.0),
        sleeper=lambda _s: None,
        is_current=lambda: False,
    )
    assert result.errors
    saved = store.load_state(tmp_path)["kinds"]["stock_intraday"]
    assert saved["last_error"] == "old-error"

    empty_clients = SourceClients(ak_call=lambda name, **kwargs: [])
    jobs.sync_stock_intraday(
        tmp_path,
        empty_clients,
        trade_date="2026-10-09",
        captured_at="2026-10-09T10:01:00",
        breaker=CircuitBreaker("akshare", clock=lambda: 0.0),
        sleeper=lambda _s: None,
        is_current=lambda: False,
    )
    saved = store.load_state(tmp_path)["kinds"]["stock_intraday"]
    assert saved["last_error"] == "old-error"

    current = jobs.sync_stock_intraday(
        tmp_path,
        SourceClients(ak_call=ak),
        trade_date="2026-10-09",
        captured_at="2026-10-09T10:02:00",
        breaker=CircuitBreaker("akshare", clock=lambda: 0.0),
        sleeper=lambda _s: None,
        is_current=lambda: True,
    )
    assert current.errors
    saved = store.load_state(tmp_path)["kinds"]["stock_intraday"]
    assert saved["last_error"] == "ths boom"


def test_sync_sectors_stop_callback_exits_before_network(tmp_path) -> None:
    jobs.reset_sector_cache()
    calls: list[dict] = []

    def ak(name, **kwargs):
        calls.append(kwargs)
        raise AssertionError("stop 之后不应再出网")

    result = jobs.sync_sectors(
        tmp_path,
        SourceClients(ak_call=ak),
        kind="industry",
        trade_date="2026-10-09",
        captured_at="2026-10-09T10:00:00",
        snapshot="intraday",
        breaker=CircuitBreaker("sector", clock=lambda: 0.0),
        stop=lambda: True,
    )
    assert result.skipped == "stopped"
    assert result.errors == []
    assert calls == []


def test_akshare_gate_stop_raises_between_requests(monkeypatch) -> None:
    import requests

    from app.eastmoney import akshare_gate

    calls = {"n": 0}

    def original(self, method, url, *args, **kwargs):
        calls["n"] += 1
        return SimpleNamespace(status_code=200, url=url, content=b"ok", text="ok", headers={})

    saved = requests.sessions.Session.request
    requests.sessions.Session.request = original  # type: ignore[method-assign]
    akshare_gate.reset_for_tests()
    try:
        akshare_gate.install(stop=lambda: calls["n"] >= 1)
        session = requests.Session()
        response = session.get("https://www.csindex.com.cn/a")
        assert response.status_code == 200
        with pytest.raises(akshare_gate.AkshareStoppedError):
            session.get("https://www.csindex.com.cn/b")
        assert calls["n"] == 1
    finally:
        akshare_gate.reset_for_tests()
        requests.sessions.Session.request = saved  # type: ignore[method-assign]


def test_call_with_retry_does_not_count_stop_as_breaker_failure() -> None:
    from app.eastmoney.akshare_gate import AkshareStoppedError

    breaker = CircuitBreaker("x", clock=lambda: 0.0, failure_limit=1)

    def stop_now():
        raise AkshareStoppedError("stop")

    with pytest.raises(AkshareStoppedError):
        call_with_retry("x", stop_now, breaker)
    assert breaker.consecutive_failures == 0
    assert breaker.allow() is True
