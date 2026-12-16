"""Batch 2A: docker-compose app 健康检查/日志上限、/health 安全状态、启动期盘后漏跑检查。"""
from __future__ import annotations

import asyncio
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import router as core_router
from app.jobs import daily_pipeline
from app.market_time import CN_TZ

_ROOT = Path(__file__).resolve().parents[2]
_COMPOSE = _ROOT / "docker-compose.yml"


def test_compose_app_has_healthcheck_and_bounded_logging() -> None:
    compose = yaml.safe_load(_COMPOSE.read_text(encoding="utf-8"))
    app = compose["services"]["app"]

    hc = app["healthcheck"]
    command = " ".join(hc["test"]) if isinstance(hc["test"], list) else str(hc["test"])
    assert "urllib.request" in command
    assert "http://127.0.0.1:3018/health" in command
    assert hc["interval"] == "30s"
    assert hc["timeout"] == "5s"
    assert hc["start_period"] == "60s"
    assert hc["retries"] == 3

    logging_cfg = app["logging"]
    assert logging_cfg["driver"] == "json-file"
    assert logging_cfg["options"]["max-size"] == "20m"
    assert str(logging_cfg["options"]["max-file"]) == "5"


def _health_client(*, scheduler=None, indicators_ready: bool | None = None) -> TestClient:
    app = FastAPI()
    app.include_router(core_router)
    if scheduler is not None:
        app.state.scheduler = scheduler
    if indicators_ready is not None:
        app.state.indicators_ready = indicators_ready
    return TestClient(app)


def test_health_keeps_legacy_fields_and_adds_safe_state_only() -> None:
    class _Scheduler:
        running = True

        def get_jobs(self):
            return [object(), object(), object()]

    client = _health_client(scheduler=_Scheduler(), indicators_ready=True)
    resp = client.get("/health")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert isinstance(body["version"], str) and body["version"]
    assert body["mode"] in {"none", "free", "api_key"}
    assert body["scheduler_running"] is True
    assert body["scheduler_jobs"] == 3
    assert body["indicators_ready"] is True
    lowered = resp.text.lower()
    for forbidden in ("data_dir", "traceback", "/app/", "secret", "token"):
        assert forbidden not in lowered


def test_health_degrades_to_false_without_scheduler_and_never_leaks_exception() -> None:
    class _BrokenScheduler:
        @property
        def running(self):
            raise RuntimeError("/secret/data/path exploded")

    client = _health_client(scheduler=_BrokenScheduler(), indicators_ready=None)
    resp = client.get("/health")

    assert resp.status_code == 200
    body = resp.json()
    assert body["scheduler_running"] is False
    assert body["scheduler_jobs"] == 0
    assert body["indicators_ready"] is False
    assert "/secret/data/path" not in resp.text
    assert "traceback" not in resp.text.lower()


def test_health_degrades_mode_probe_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api import routes as core_routes

    def _boom():
        raise RuntimeError("/secret/mode/path")

    monkeypatch.setattr(core_routes.tf_client, "current_mode", _boom)
    resp = _health_client(indicators_ready=True).get("/health")
    assert resp.status_code == 200
    assert resp.json()["mode"] == "none"
    assert "/secret/mode/path" not in resp.text


def test_start_scheduler_jobs_keep_coalesce_and_original_misfire_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list = []

    class _FakeTimer:
        def __init__(self, interval, function, args=None, kwargs=None):
            self.interval = interval
            self.function = function
            self.args = args or ()
            self.kwargs = kwargs or {}
            self.daemon = False
            self.started = False
            created.append(self)

        def start(self):
            self.started = True

    monkeypatch.setattr(daily_pipeline.threading, "Timer", _FakeTimer)
    from app.services import preferences

    monkeypatch.setattr(
        preferences,
        "get_review_schedule",
        lambda: {"enabled": True, "hour": 15, "minute": 40},
    )
    fake_repo = object()

    async def _run():
        sched = daily_pipeline.start_scheduler(fake_repo, object())
        try:
            return {job.id: job for job in sched.get_jobs()}
        finally:
            sched.shutdown(wait=False)

    jobs = asyncio.run(_run())
    expected_grace = {
        "pre_market_instruments": 1800,
        "daily_pipeline": 3600,
        "depth_finalize": 3600,
        "hot_rank_preopen": 1800,
        "hot_rank_postclose": 3600,
        "reprobe_capabilities": 600,
        daily_pipeline.REVIEW_JOB_ID: 7200,
    }
    for job_id, grace in expected_grace.items():
        job = jobs.get(job_id)
        assert job is not None, f"缺少调度任务 {job_id}; got {sorted(jobs)}"
        assert job.coalesce is True, job_id
        assert job.misfire_grace_time == grace, job_id

    assert len(created) == 1
    timer = created[0]
    assert timer.function is daily_pipeline._run_startup_missed_check
    assert timer.args == (fake_repo,)
    assert timer.daemon is True and timer.started is True


class _FakeRepo:
    def __init__(self, daily: date | None, enriched: date | None):
        self._daily = daily
        self._enriched = enriched
        self.calls: list[str] = []

    def latest_daily_date(self):
        self.calls.append("daily")
        return self._daily

    def latest_enriched_date(self, asset_type: str = "stock"):
        self.calls.append(f"enriched:{asset_type}")
        return self._enriched


def _schedule(monkeypatch: pytest.MonkeyPatch, hour: int = 15, minute: int = 35) -> None:
    from app.services import preferences

    monkeypatch.setattr(
        preferences,
        "get_pipeline_schedule",
        lambda: {"hour": hour, "minute": minute},
    )


def test_startup_missed_pipeline_warns_only_after_due_time_when_not_ready(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    _schedule(monkeypatch)
    due_after = datetime(2026, 12, 16, 16, 0, tzinfo=CN_TZ)  # 周三
    repo = _FakeRepo(date(2026, 12, 15), date(2026, 12, 15))

    with caplog.at_level("WARNING", logger=daily_pipeline.logger.name):
        warned = daily_pipeline.check_startup_missed_pipeline(repo, now=due_after)

    assert warned is True
    assert repo.calls == ["enriched:stock", "daily"]
    messages = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any("盘后产物未就绪" in m and "15:35" in m and "补跑" in m for m in messages)


def test_startup_missed_pipeline_silent_before_due_or_on_weekend_or_when_ready(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    _schedule(monkeypatch)
    caplog.set_level("WARNING", logger=daily_pipeline.logger.name)

    before = datetime(2026, 12, 16, 15, 34, 59, tzinfo=CN_TZ)
    assert daily_pipeline.check_startup_missed_pipeline(
        _FakeRepo(None, None), now=before
    ) is False

    weekend = datetime(2026, 12, 19, 16, 0, tzinfo=CN_TZ)  # 周六
    assert daily_pipeline.check_startup_missed_pipeline(
        _FakeRepo(None, None), now=weekend
    ) is False

    ready = datetime(2026, 12, 16, 16, 0, tzinfo=CN_TZ)
    assert daily_pipeline.check_startup_missed_pipeline(
        _FakeRepo(date(2026, 12, 16), date(2026, 12, 16)), now=ready
    ) is False

    assert not [r for r in caplog.records if "盘后产物未就绪" in r.getMessage()]


def test_startup_missed_pipeline_warns_when_only_daily_or_only_enriched_missing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    _schedule(monkeypatch)
    now = datetime(2026, 12, 16, 16, 0, tzinfo=CN_TZ)
    caplog.set_level("WARNING", logger=daily_pipeline.logger.name)

    assert daily_pipeline.check_startup_missed_pipeline(
        _FakeRepo(date(2026, 12, 16), date(2026, 12, 15)), now=now
    ) is True
    assert daily_pipeline.check_startup_missed_pipeline(
        _FakeRepo(date(2026, 12, 15), date(2026, 12, 16)), now=now
    ) is True


def test_startup_missed_pipeline_accepts_naive_beijing_datetime_and_schedule_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _schedule(monkeypatch, hour=14, minute=0)
    warned = daily_pipeline.check_startup_missed_pipeline(
        _FakeRepo(None, None), now=datetime(2026, 12, 16, 14, 1)
    )
    assert warned is True


def test_startup_missed_pipeline_swallows_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    _schedule(monkeypatch)

    class _Broken:
        def latest_daily_date(self):
            raise RuntimeError("boom")

    now = datetime(2026, 12, 16, 16, 0, tzinfo=CN_TZ)
    assert daily_pipeline.check_startup_missed_pipeline(_Broken(), now=now) is False
    assert daily_pipeline.check_startup_missed_pipeline(object(), now=now) is False
    daily_pipeline._run_startup_missed_check(object())
