"""资讯轮询线程。交易时段密、盘后疏，不占 API 事件循环。热门事件在另一条后台线程里算。

慢源 ``etf_flow``（多图视觉模型，单次最多数分钟）不放在主循环的同步串行链里：
主循环只做非阻塞投递，由单独的单飞后台 worker 执行；其余资讯源、东财 7×24
归档和钉钉推送仍按自己的节奏走，不会被它饿死。每个 source 有自己的轻量熔断/
退避计数，连续失败只影响该 source 自己。
"""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime
from datetime import time as dt_time

from app.market_time import CN_TZ, cn_now
from app.news.collectors import (
    FOREIGN_RSS_SOURCES,
    FOREIGN_SLOW_SOURCES,
    GLH_BACKOFF_CAP,
    GLH_POLL_SECONDS,
    REDDIT_MIN_GAP,
)
from app.news.config import BACKGROUND_SOURCES, SOURCE_ORDER, source_enabled
from app.news.etf_flow import etf_wait_seconds
from app.news.hot_snapshot import HOT_REFRESH_SECONDS
from app.news.service import backfill_mentions, collect_inbox, get_lexicon, run_due

logger = logging.getLogger(__name__)

# 东财 7×24 只写归档库，不在 SOURCE_ORDER 里，不进资讯页、热点和推送。
EM724_POLL_SECONDS = 60
# 主循环每轮间隔。慢源已经拆到独立 worker，主循环这里只做轻量调度和推送。
LOOP_INTERVAL_S = 15
# 主循环单轮耗时超过这个值就告警。一轮里任何一个串行源卡住，后面的源和推送
# 都会被拖住；和资金流调度器同一档看门狗阈值。
LOOP_STALL_WARN_S = 5 * 60
# 独立 etf_flow worker 单次运行超过这个时长告警（应高于 etf_flow 的抽取预算）。
ETF_JOB_STALL_WARN_S = 10 * 60
# 冷启动错峰：重启后各 source 不再同一瞬间一起出网，按启用顺序每源间隔几秒。
SOURCE_STARTUP_STAGGER_S = 2.0
# 单源连续失败退避/熔断：达到阈值后冷却，冷却期满放行一次探测，成功即恢复。
SOURCE_FAILURE_THRESHOLD = 3
SOURCE_RETRY_BACKOFF_S = 120.0
SOURCE_CIRCUIT_BASE_S = 300.0
SOURCE_CIRCUIT_MAX_S = 1800.0


def _em724_collect() -> dict:
    from app.news.em724_archive import collect

    return collect()


_EM724_REAL = _em724_collect


def outbound_paused(source: str) -> bool:
    """格隆汇默认打开。测试进程不因此请求 gelonghui.com。"""
    return source == "glh" and bool(os.environ.get("PYTEST_CURRENT_TEST"))


def interval_seconds(source: str, now: datetime | None = None) -> int:
    now = now or cn_now()
    clock = now.timetz().replace(tzinfo=None)
    weekday = now.weekday() < 5
    trading = weekday and dt_time(9, 15) <= clock <= dt_time(15, 5)
    daytime = dt_time(8, 0) <= clock <= dt_time(22, 0)
    if source == "glh":
        return GLH_POLL_SECONDS
    if source in {"cls", "wscn"}:
        if trading:
            return 45
        return 300 if daytime else 1800
    if source in {"dws", "zsxq"}:
        if trading:
            return 300
        return 900 if daytime else 1800
    if source == "ima":
        return 6 * 3600
    if source == "reddit":
        return REDDIT_MIN_GAP
    if source in FOREIGN_SLOW_SOURCES:
        return 900
    if source in FOREIGN_RSS_SOURCES:
        return 300
    if source == "sec":
        return 180
    return 600


def next_delay(source: str, result: dict | None = None, now: datetime | None = None) -> int:
    """Reddit 和格隆汇用采集返回的 retry_after。其余来源仍走固定间隔。"""
    if source == "reddit":
        raw = (result or {}).get("retry_after")
        if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
            return min(raw, 3600)
        return REDDIT_MIN_GAP
    if source == "glh":
        raw = (result or {}).get("retry_after")
        if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
            return min(raw, GLH_BACKOFF_CAP)
        return GLH_POLL_SECONDS
    return interval_seconds(source, now)


def _result_failed(result: object) -> bool:
    """采集返回了错误且不是显式 skipped 时算一次失败。"""
    if not isinstance(result, dict) or result.get("skipped"):
        return False
    # 单次抽取软预算耗尽（pending=True）是等待下一次 pending 轮询的软状态，
    # 不计连续失败、不触发熔断；last_outcome 仍保留 time_budget 便于观测。
    if result.get("pending") and _safe_outcome(result.get("outcome")) == "time_budget":
        return False
    return bool(result.get("error"))


def _safe_outcome(raw: object) -> str:
    """只留短枚举形态的结果码，不把可能带路径/密钥的错误文本放进状态摘要。"""
    text = str(raw or "").strip().lower()
    if not text:
        return ""
    if len(text) > 48:
        text = text[:48]
    if all(ch.isalnum() or ch in "_-.:" for ch in text):
        return text
    return "other"


def _result_outcome(result: object) -> str:
    if not isinstance(result, dict):
        return ""
    return _safe_outcome(result.get("outcome"))


def _new_source_state() -> dict:
    return {
        "consecutive_failures": 0,
        "circuit_skips": 0,
        "circuit_cycles": 0,
        "last_run_at": None,
        "last_duration_s": None,
        "last_ok": None,
        "last_outcome": "",
        "last_error_kind": None,
    }


class NewsScheduler:
    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._hot_thread: threading.Thread | None = None
        self._next: dict[str, float] = {}
        self._lock = threading.RLock()
        # 各 source 的熔断/退避与最近运行统计（安全只读：只放时间/耗时/布尔/短结果码）。
        self._sources: dict[str, dict] = {}
        self._open_until: dict[str, float] = {}
        self._heartbeat_at: str | None = None
        self._heartbeat_mono: float | None = None
        self._loop_iterations = 0
        self._last_loop_duration_s: float | None = None
        # etf_flow 单飞后台 worker。
        self._etf_wake = threading.Event()
        self._etf_thread: threading.Thread | None = None
        self._etf_busy = False
        self._etf_busy_skips = 0
        self._etf_started_mono: float | None = None
        self._seed_schedule(cn_now().timestamp())

    def _seed_schedule(self, stamp: float) -> None:
        """按当前启用顺序做确定性冷启动错峰，避免重启后所有源同时出网。"""
        with self._lock:
            # 只重建 SOURCE_ORDER 的排期，保留 em724_archive 等旁路键。
            kept = {key: value for key, value in self._next.items() if key not in SOURCE_ORDER}
            self._next = kept
            slot = 0
            for source in SOURCE_ORDER:
                if source in BACKGROUND_SOURCES or outbound_paused(source):
                    continue
                try:
                    enabled = source_enabled(source)
                except Exception:  # noqa: BLE001 — 开关读失败不挡住排期
                    enabled = False
                if not enabled:
                    continue
                self._next[source] = stamp + slot * float(SOURCE_STARTUP_STAGGER_S)
                self._sources.setdefault(source, _new_source_state())
                slot += 1

    def start(self) -> None:
        collector_alive = self._thread is not None and self._thread.is_alive()
        hot_alive = self._hot_thread is not None and self._hot_thread.is_alive()
        if collector_alive and hot_alive:
            return
        self._stop.clear()
        if not hot_alive:
            from app.news.hot_snapshot import load_persisted_snapshot

            try:
                load_persisted_snapshot()
            except Exception as exc:  # noqa: BLE001
                logger.warning("热门事件快照读取失败: %s", exc)
            self._hot_thread = threading.Thread(
                target=self._hot_loop, name="news-hot-events", daemon=True,
            )
            self._hot_thread.start()
        if not collector_alive:
            self._thread = threading.Thread(target=self._loop, name="news-collector", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._etf_wake.set()
        for thread in (self._thread, self._hot_thread, self._etf_thread):
            if thread:
                thread.join(timeout=3)

    # ------------------------------------------------------------------ 调度

    def _source_state(self, source: str) -> dict:
        with self._lock:
            return self._sources.setdefault(source, _new_source_state())

    def _record_success(
        self,
        source: str,
        stamp: float,
        base_delay: float,
        *,
        outcome: str = "ok",
        duration_s: float = 0.0,
        now: datetime | None = None,
    ) -> None:
        moment = now or cn_now()
        with self._lock:
            state = self._sources.setdefault(source, _new_source_state())
            state["consecutive_failures"] = 0
            state["circuit_cycles"] = 0
            state["last_run_at"] = moment.astimezone(CN_TZ).isoformat(timespec="seconds")
            state["last_duration_s"] = round(max(0.0, float(duration_s)), 6)
            state["last_ok"] = True
            state["last_outcome"] = _safe_outcome(outcome) or "ok"
            state["last_error_kind"] = None
            self._open_until.pop(source, None)
            self._next[source] = stamp + max(0.0, float(base_delay))

    def _record_failure(
        self,
        source: str,
        stamp: float,
        *,
        outcome: str = "error",
        error_kind: str | None = None,
        duration_s: float = 0.0,
        now: datetime | None = None,
    ) -> None:
        """记录一次失败；连续失败达到阈值后打开该源自己的熔断冷却。"""
        moment = now or cn_now()
        with self._lock:
            state = self._sources.setdefault(source, _new_source_state())
            failures = int(state.get("consecutive_failures") or 0) + 1
            state["consecutive_failures"] = failures
            state["last_run_at"] = moment.astimezone(CN_TZ).isoformat(timespec="seconds")
            state["last_duration_s"] = round(max(0.0, float(duration_s)), 6)
            state["last_ok"] = False
            state["last_outcome"] = _safe_outcome(outcome) or "error"
            state["last_error_kind"] = error_kind
            if failures >= SOURCE_FAILURE_THRESHOLD:
                cooldown = min(
                    float(SOURCE_CIRCUIT_BASE_S)
                    * (2 ** (failures - SOURCE_FAILURE_THRESHOLD)),
                    float(SOURCE_CIRCUIT_MAX_S),
                )
                open_until = stamp + cooldown
                self._open_until[source] = open_until
                state["circuit_cycles"] = int(state.get("circuit_cycles") or 0) + 1
                self._next[source] = open_until
            else:
                self._next[source] = stamp + max(0.0, float(SOURCE_RETRY_BACKOFF_S))

    def _check_loop_stall(self) -> bool:
        base = self._heartbeat_mono
        if base is None:
            return False
        age = time.monotonic() - base
        if age > LOOP_STALL_WARN_S:
            logger.warning(
                "资讯主循环心跳停滞 %.1f 秒，超过看门狗阈值 %s 秒",
                age,
                LOOP_STALL_WARN_S,
            )
            return True
        return False

    def _run_iteration(self, now: datetime) -> None:
        started_mono = time.monotonic()
        stamp = now.timestamp()
        self._check_loop_stall()
        with self._lock:
            self._heartbeat_at = now.astimezone(CN_TZ).isoformat(timespec="seconds")
        for source in SOURCE_ORDER:
            if self._stop.is_set():
                break
            if (
                outbound_paused(source)
                or source in BACKGROUND_SOURCES
                or not source_enabled(source)
            ):
                continue
            with self._lock:
                state = self._sources.setdefault(source, _new_source_state())
            if source == "etf_flow":
                self._dispatch_etf_flow(source, stamp)
                continue
            with self._lock:
                due = self._next.get(source, 0.0)
            if stamp < due:
                continue
            if stamp < float(self._open_until.get(source, 0.0)):
                with self._lock:
                    state["circuit_skips"] = int(state.get("circuit_skips") or 0) + 1
                continue
            self._run_source(source, now, stamp)
        self._run_em724(stamp)
        if int(stamp) % 3600 < 30:
            try:
                backfill_mentions(get_lexicon())
            except Exception as exc:  # noqa: BLE001
                logger.debug("补抽提及失败: %s", exc)
        try:
            from app.news.push import tick

            tick(now)
        except Exception as exc:  # noqa: BLE001
            logger.warning("钉钉推送失败: %s", exc)
        elapsed = time.monotonic() - started_mono
        with self._lock:
            self._loop_iterations += 1
            self._last_loop_duration_s = round(max(0.0, elapsed), 6)
            self._heartbeat_mono = time.monotonic()
        if elapsed > LOOP_STALL_WARN_S:
            logger.warning(
                "资讯主循环本轮耗时 %.3f 秒，超过看门狗阈值 %s 秒",
                elapsed,
                LOOP_STALL_WARN_S,
            )
        with self._lock:
            etf_started = self._etf_started_mono
        if (
            etf_started is not None
            and time.monotonic() - etf_started > ETF_JOB_STALL_WARN_S
        ):
            logger.warning(
                "etf_flow 后台任务已运行 %.1f 秒，超过看门狗阈值 %s 秒",
                time.monotonic() - etf_started,
                ETF_JOB_STALL_WARN_S,
            )

    def _run_source(self, source: str, now: datetime, stamp: float) -> None:
        started = time.monotonic()
        try:
            if source in {"dws", "zsxq"}:
                collect_inbox()
                duration_s = time.monotonic() - started
                self._record_success(
                    source,
                    stamp,
                    interval_seconds(source, now),
                    outcome="ok",
                    duration_s=duration_s,
                    now=now,
                )
                with self._lock:
                    self._next["dws"] = stamp + interval_seconds("dws", now)
                    self._next["zsxq"] = stamp + interval_seconds("zsxq", now)
                return
            result = run_due(source) or {}
            if source in {"reddit", "glh"}:
                base_delay = next_delay(source, result, now)
            else:
                base_delay = interval_seconds(source, now)
            duration_s = time.monotonic() - started
            if _result_failed(result):
                self._record_failure(
                    source,
                    stamp,
                    outcome=_result_outcome(result) or "error",
                    error_kind="result_error",
                    duration_s=duration_s,
                    now=now,
                )
                return
            outcome = _result_outcome(result)
            if not outcome and isinstance(result, dict) and result.get("pending"):
                outcome = "pending"
            self._record_success(
                source,
                stamp,
                base_delay,
                outcome=outcome or "ok",
                duration_s=duration_s,
                now=now,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("资讯轮询 %s 失败: %s", source, exc)
            self._record_failure(
                source,
                stamp,
                outcome="error",
                error_kind=type(exc).__name__,
                duration_s=time.monotonic() - started,
                now=now,
            )

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._run_iteration(cn_now())
            self._stop.wait(LOOP_INTERVAL_S)

    # --------------------------------------------------------- etf_flow 旁路

    def _ensure_etf_worker(self) -> bool:
        with self._lock:
            if self._etf_thread is not None and self._etf_thread.is_alive():
                return True
            if self._stop.is_set():
                return False
            thread = threading.Thread(
                target=self._etf_worker_loop, name="news-etf-flow", daemon=True,
            )
            self._etf_thread = thread
            thread.start()
            return True

    def _dispatch_etf_flow(self, source: str, stamp: float) -> bool:
        """非阻塞投递一次 etf_flow 采集；已有任务在跑时不重入。"""
        with self._lock:
            self._sources.setdefault(source, _new_source_state())
            if stamp < self._next.get(source, 0.0):
                return False
            if stamp < float(self._open_until.get(source, 0.0)):
                state = self._sources[source]
                state["circuit_skips"] = int(state.get("circuit_skips") or 0) + 1
                return False
            if self._etf_busy:
                self._etf_busy_skips += 1
                return False
            self._etf_busy = True
            self._etf_started_mono = time.monotonic()
        if not self._ensure_etf_worker():
            with self._lock:
                self._etf_busy = False
                self._etf_started_mono = None
            return False
        self._etf_wake.set()
        return True

    def _etf_worker_loop(self) -> None:
        while not self._stop.is_set():
            if not self._etf_wake.wait(timeout=0.5):
                continue
            self._etf_wake.clear()
            if self._stop.is_set():
                break
            with self._lock:
                if not self._etf_busy:
                    continue
            self._run_etf_job()
        with self._lock:
            # 停止时丢弃还没开始的投递，避免 busy 标志卡在 true。
            self._etf_busy = False
            self._etf_started_mono = None

    def _run_etf_job(self) -> None:
        started = time.monotonic()
        result: dict = {}
        error_kind: str | None = None
        try:
            result = run_due("etf_flow") or {}
        except Exception as exc:  # noqa: BLE001
            error_kind = type(exc).__name__
            logger.warning("资讯轮询 etf_flow 失败: %s", exc)
        duration_s = time.monotonic() - started
        done_now = cn_now()
        done_stamp = done_now.timestamp()
        with self._lock:
            self._etf_busy = False
            self._etf_started_mono = None
        if error_kind is not None:
            self._record_failure(
                "etf_flow",
                done_stamp,
                outcome="error",
                error_kind=error_kind,
                duration_s=duration_s,
                now=done_now,
            )
            return
        pending = bool(result.get("pending")) if isinstance(result, dict) else False
        if _result_failed(result):
            self._record_failure(
                "etf_flow",
                done_stamp,
                outcome=_result_outcome(result) or "error",
                error_kind="result_error",
                duration_s=duration_s,
                now=done_now,
            )
            return
        wait = etf_wait_seconds(done_now, pending=pending)
        outcome = _result_outcome(result)
        if not outcome and pending:
            outcome = "pending"
        self._record_success(
            "etf_flow",
            done_stamp,
            wait,
            outcome=outcome or "ok",
            duration_s=duration_s,
            now=done_now,
        )
        if duration_s > ETF_JOB_STALL_WARN_S:
            logger.warning(
                "etf_flow 后台任务耗时 %.1f 秒，超过看门狗阈值 %s 秒",
                duration_s,
                ETF_JOB_STALL_WARN_S,
            )

    # --------------------------------------------------------------- 状态摘要

    def status(self) -> dict:
        """安全只读状态摘要：只有时间、耗时、布尔和短结果码，不含路径或配置。"""
        with self._lock:
            now_stamp = cn_now().timestamp()
            sources: dict[str, dict] = {}
            for name, state in self._sources.items():
                open_until = float(self._open_until.get(name, 0.0))
                remaining = max(0.0, open_until - now_stamp)
                sources[name] = {
                    "last_run_at": state.get("last_run_at"),
                    "last_duration_s": state.get("last_duration_s"),
                    "last_ok": state.get("last_ok"),
                    "last_outcome": state.get("last_outcome") or "",
                    "last_error_kind": state.get("last_error_kind"),
                    "consecutive_failures": int(state.get("consecutive_failures") or 0),
                    "circuit_open": remaining > 0,
                    "circuit_remaining_s": round(remaining, 3) if remaining > 0 else 0,
                    "circuit_skips": int(state.get("circuit_skips") or 0),
                    "circuit_cycles": int(state.get("circuit_cycles") or 0),
                }
            heartbeat_age_s = None
            if self._heartbeat_mono is not None:
                heartbeat_age_s = round(max(0.0, time.monotonic() - self._heartbeat_mono), 6)
            stalled = False
            if self._last_loop_duration_s is not None:
                stalled = self._last_loop_duration_s > LOOP_STALL_WARN_S
            if (
                not stalled
                and heartbeat_age_s is not None
                and heartbeat_age_s > LOOP_STALL_WARN_S
            ):
                stalled = True
            etf_elapsed_s = None
            if self._etf_started_mono is not None:
                etf_elapsed_s = round(max(0.0, time.monotonic() - self._etf_started_mono), 6)
            return {
                "running": bool(self._thread is not None and self._thread.is_alive()),
                "heartbeat_at": self._heartbeat_at,
                "heartbeat_age_s": heartbeat_age_s,
                "loop_iterations": self._loop_iterations,
                "last_loop_duration_s": self._last_loop_duration_s,
                "loop_stalled": stalled,
                "etf_worker_running": bool(self._etf_busy),
                "etf_busy_skips": int(self._etf_busy_skips),
                "etf_worker_elapsed_s": etf_elapsed_s,
                "sources": sources,
            }

    def _run_em724(self, stamp: float) -> None:
        # 测试进程不请求东财，除非测试替换了采集函数。
        if os.environ.get("PYTEST_CURRENT_TEST") and globals()["_em724_collect"] is _EM724_REAL:
            return
        if stamp < self._next.get("em724_archive", 0):
            return
        try:
            result = _em724_collect() or {}
            if result.get("inserted"):
                logger.info("东财7×24归档 %s", result)
            self._next["em724_archive"] = stamp + EM724_POLL_SECONDS
        except Exception as exc:  # noqa: BLE001
            logger.warning("东财7×24归档失败: %s", exc)
            self._next["em724_archive"] = stamp + 120

    def _hot_loop(self) -> None:
        from app.news.hot_snapshot import refresh_hot_events_sync

        while not self._stop.is_set():
            try:
                refresh_hot_events_sync()
            except Exception as exc:  # noqa: BLE001
                logger.warning("热门事件快照计算失败: %s", exc)
            self._stop.wait(HOT_REFRESH_SECONDS)
