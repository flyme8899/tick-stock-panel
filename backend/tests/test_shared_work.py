"""SharedWork 并发合并、防篡改隔离、异常不缓存、过载保护与协程兼容测试。"""
from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import polars as pl
import pytest

from app.services.shared_work import SharedWork, WorkBusyError


def test_shared_work_coalesces_concurrent_threads_and_isolates_mutable_results() -> None:
    work = SharedWork("test_coalesce", max_pending=8)
    started = threading.Event()
    release = threading.Event()
    calls = 0
    calls_lock = threading.Lock()

    def compute() -> dict[str, object]:
        nonlocal calls
        with calls_lock:
            calls += 1
        started.set()
        assert release.wait(timeout=5.0)
        return {
            "items": [1, 2, 3],
            "arr": np.array([10.0, 20.0], dtype=np.float64),
            "df": pl.DataFrame({"x": [1, 2]}),
        }

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(work.run, "same-key", compute, ttl_s=10.0) for _ in range(6)]
        assert started.wait(timeout=5.0)
        time.sleep(0.05)
        release.set()
        results = [f.result(timeout=5.0) for f in futures]

    assert calls == 1
    assert work.cache_info()["pending"] == 0
    assert work.cache_info()["waiters"] == 0

    # 修改第一个调用方返回的 dict / list / ndarray 不得污染其他调用方或 TTL 缓存
    results[0]["items"].append(999)  # type: ignore[union-attr]
    results[0]["arr"][0] = -1.0  # type: ignore[index]
    for other in results[1:]:
        assert other["items"] == [1, 2, 3]
        np.testing.assert_array_equal(other["arr"], [10.0, 20.0])

    cached = work.run("same-key", compute, ttl_s=10.0)
    assert calls == 1
    assert cached["items"] == [1, 2, 3]
    np.testing.assert_array_equal(cached["arr"], [10.0, 20.0])


def test_shared_work_propagates_exception_and_never_caches_failure() -> None:
    work = SharedWork("test_fail", max_pending=8)
    started = threading.Event()
    release = threading.Event()
    attempts = 0

    def flaky() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            started.set()
            assert release.wait(timeout=5.0)
            raise ValueError("transient boom")
        return "recovered"

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(work.run, "k1", flaky, ttl_s=30.0) for _ in range(4)]
        assert started.wait(timeout=5.0)
        time.sleep(0.05)
        release.set()
        errors = []
        for f in futs:
            with pytest.raises(ValueError, match="transient boom") as exc_info:
                f.result(timeout=5.0)
            errors.append(exc_info.value)

    assert attempts == 1
    assert len(errors) == 4
    assert work.cache_info()["pending"] == 0
    assert work.cache_info()["entries"] == 0
    assert work.cache_info()["waiters"] == 0

    # 绝不缓存失败结果：下一次请求可立即重试并成功
    assert work.run("k1", flaky, ttl_s=30.0) == "recovered"
    assert attempts == 2


def test_shared_work_enforces_max_pending_max_waiters_and_timeout_without_leaks() -> None:
    work = SharedWork("test_limits", max_pending=1, max_waiters=1, wait_timeout_s=0.1)
    started = threading.Event()
    release = threading.Event()

    def slow() -> str:
        started.set()
        release.wait(timeout=5.0)
        return "ok"

    with ThreadPoolExecutor(max_workers=4) as pool:
        owner = pool.submit(work.run, "k1", slow)
        assert started.wait(timeout=5.0)

        # 1. max_pending=1：第二个不同 key 立即被拒绝，不泄漏 pending
        with pytest.raises(WorkBusyError) as exc_pending:
            work.run("k2", lambda: "never")
        assert exc_pending.value.reason == "max_pending"
        assert work.cache_info()["pending"] == 1

        # 2. 同 key 附着等待者占满 max_waiters=1，第二个等待者立即被拒绝
        waiter_a = pool.submit(work.run, "k1", slow, wait_timeout_s=0.15)
        deadline = time.monotonic() + 2.0
        while work.cache_info()["waiters"] < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert work.cache_info()["waiters"] == 1

        with pytest.raises(WorkBusyError) as exc_waiter:
            work.run("k1", slow, wait_timeout_s=0.15)
        assert exc_waiter.value.reason == "max_waiters"

        # 3. waiter_a 超时抛出 WorkBusyError(wait_timeout) 且 100% 释放 waiter 槽位
        with pytest.raises(WorkBusyError) as exc_timeout:
            waiter_a.result(timeout=5.0)
        assert exc_timeout.value.reason == "wait_timeout"
        assert work.cache_info()["waiters"] == 0

        # 4. 释放 owner 后，新请求正常执行
        release.set()
        assert owner.result(timeout=5.0) == "ok"

    assert work.cache_info() == {"entries": 0, "bytes": 0, "pending": 0, "waiters": 0}
    assert work.run("k2", lambda: "fresh") == "fresh"


def test_shared_work_lru_eviction_and_clear_epoch() -> None:
    work = SharedWork("test_lru", max_entries=2, max_bytes=16, size_of=lambda v: len(v))
    assert work.run("a", lambda: b"12345678", ttl_s=60.0) == b"12345678"
    assert work.run("b", lambda: b"abcdefgh", ttl_s=60.0) == b"abcdefgh"
    assert work.cache_info()["entries"] == 2
    assert work.cache_info()["bytes"] == 16

    # 触碰 "a" 使其变热，再写入 "c" 应驱逐 "b"
    assert work.run("a", lambda: b"SHOULD_NOT_RUN", ttl_s=60.0) == b"12345678"
    assert work.run("c", lambda: b"ijklmnop", ttl_s=60.0) == b"ijklmnop"
    assert work.cache_info()["entries"] == 2
    assert work.run("a", lambda: b"SHOULD_NOT_RUN", ttl_s=60.0) == b"12345678"
    ran_b = False

    def recompute_b() -> bytes:
        nonlocal ran_b
        ran_b = True
        return b"new_bbbb"

    assert work.run("b", recompute_b, ttl_s=60.0) == b"new_bbbb"
    assert ran_b is True

    work.clear()
    assert work.cache_info()["entries"] == 0
    assert work.cache_info()["bytes"] == 0


async def test_shared_work_async_coalescing_and_waiter_cancellation_safety() -> None:
    work = SharedWork("test_async", max_pending=4, max_waiters=8)
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def compute_async() -> list[int]:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return [1, 2, 3]

    t1 = asyncio.create_task(work.run_async("ak", compute_async))
    await asyncio.wait_for(started.wait(), timeout=2.0)
    t2 = asyncio.create_task(work.run_async("ak", compute_async))
    t3 = asyncio.create_task(work.run_async("ak", compute_async))
    await asyncio.sleep(0.02)

    # 取消一个等待者不得取消共享任务本身，且不能阻塞其余等待者
    t2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t2

    release.set()
    r1, r3 = await asyncio.gather(t1, t3)
    assert calls == 1
    assert r1 == [1, 2, 3]
    assert r3 == [1, 2, 3]
    r1.append(99)
    assert r3 == [1, 2, 3]
    assert work.cache_info()["pending"] == 0
    assert work.cache_info()["waiters"] == 0


def test_shared_work_rejects_invalid_numeric_parameters() -> None:
    with pytest.raises(ValueError):
        SharedWork("bad", max_pending=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        SharedWork("bad", max_pending=0)
    with pytest.raises(ValueError):
        SharedWork("bad", wait_timeout_s=float("nan"))
    with pytest.raises(ValueError):
        SharedWork("bad", wait_timeout_s=float("inf"))
    work = SharedWork("ok")
    with pytest.raises(ValueError):
        work.run("k", lambda: 1, ttl_s=float("nan"))
    with pytest.raises(ValueError):
        work.run("k", lambda: 1, ttl_s=-1.0)
    with pytest.raises(ValueError):
        work.run("k", lambda: 1, wait_timeout_s=False)  # type: ignore[arg-type]


def test_factor_backtest_service_coalesces_concurrent_panel_loads() -> None:
    from datetime import date

    from app.backtest.factor import FactorBacktestService, FactorConfig

    started = threading.Event()
    release = threading.Event()
    load_calls = 0
    lock = threading.Lock()

    class _SlowEngine:
        def load_panel(self, symbols, start, end, *, columns, asset_type="stock", **_kwargs):
            nonlocal load_calls
            with lock:
                load_calls += 1
            started.set()
            assert release.wait(timeout=5.0)
            return pl.DataFrame({
                "symbol": ["000001.SZ"],
                "date": [date(2024, 5, 10)],
                "open": [10.0],
                "high": [10.0],
                "low": [10.0],
                "close": [10.0],
                "volume": [100.0],
                "amount": [100_000.0],
                "turnover_rate": [1.0],
            })

    service = FactorBacktestService(_SlowEngine())  # type: ignore[arg-type]
    cfg = FactorConfig(
        factor_name="turnover_rate",
        symbols=["000001.SZ"],
        start=date(2024, 5, 10),
        end=date(2024, 5, 10),
    )
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(service._load_factor_panel, cfg, ["turnover_rate"]) for _ in range(4)]
        assert started.wait(timeout=5.0)
        time.sleep(0.05)
        release.set()
        frames = [f.result(timeout=5.0) for f in futs]

    assert load_calls == 1
    assert all(frame.height == 1 for frame in frames)


async def test_shared_work_clone_error_releases_owned_pending_slots_sync_and_async() -> None:
    """[P2-2] cached_ready 克隆抛错时也绝不泄漏已认领的 owned _pending 槽位。"""
    fail_on_cached = {"enabled": False}

    def flaky_clone(value: object) -> object:
        if fail_on_cached["enabled"] and value == "cached-val":
            raise RuntimeError("clone boom")
        return value

    work = SharedWork("test_clone_fail", max_pending=4, clone_result=flaky_clone)
    assert work.run("k_cached", lambda: "cached-val", ttl_s=60.0) == "cached-val"

    # 同步 run_many: k_cached 命中缓存，k_new 认领 owned；clone(cached-val) 抛错后 pending 必须归 0
    fail_on_cached["enabled"] = True
    with pytest.raises(RuntimeError, match="clone boom"):
        work.run_many(["k_cached", "k_new"], lambda keys: {k: "new-val" for k in keys}, ttl_s=60.0)
    assert work.cache_info()["pending"] == 0
    assert work.cache_info()["waiters"] == 0

    # 异步 run_many_async 同样不得泄漏 owned pending 槽位
    with pytest.raises(RuntimeError, match="clone boom"):
        await work.run_many_async(
            ["k_cached", "k_new_async"],
            lambda keys: {k: "async-val" for k in keys},
            ttl_s=60.0,
        )
    assert work.cache_info()["pending"] == 0
    assert work.cache_info()["waiters"] == 0

    # 恢复后被中断的 key 可立即正常执行
    fail_on_cached["enabled"] = False
    assert work.run("k_new", lambda: "recovered-sync") == "recovered-sync"
    assert work.run("k_new_async", lambda: "recovered-async") == "recovered-async"


def test_shared_work_recursive_container_isolation_and_frozen_dataclass() -> None:
    """[P3-1] 容器递归隔离保留内嵌只读 ndarray 只读性；frozen dataclass 含可变字段时安全克隆。"""
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class PureImmutable:
        name: str
        arr: np.ndarray

    @dataclass(frozen=True)
    class MixedFrozen:
        items: list[int]
        ro: np.ndarray
        rw: np.ndarray

    ro = np.array([1.0, 2.0], dtype=np.float32)
    ro.flags.writeable = False

    work = SharedWork("test_clone_semantics", max_pending=4)

    # 1. dict/list 嵌套只读 ndarray 与可写 ndarray
    box1 = work.run(
        "nested",
        lambda: {"ro": ro, "rw": np.array([3.0, 4.0]), "lst": [ro, [10, 20]]},
        ttl_s=60.0,
    )
    box2 = work.run("nested", lambda: {}, ttl_s=60.0)
    assert box1["ro"].flags.writeable is False
    assert box2["ro"].flags.writeable is False
    assert box1["lst"][0].flags.writeable is False
    box1["rw"][0] = 999.0
    box1["lst"][1].append(30)
    assert box2["rw"][0] == 3.0
    assert box2["lst"][1] == [10, 20]

    # 2. 全不可变 frozen dataclass 零拷贝共享
    pure_src = PureImmutable(name="ok", arr=ro)
    pure1 = work.run("pure", lambda: pure_src, ttl_s=60.0)
    pure2 = work.run("pure", lambda: pure_src, ttl_s=60.0)
    assert pure1 is pure_src
    assert pure2 is pure_src
    assert pure1.arr.flags.writeable is False

    # 3. 含可变字段的 frozen dataclass 安全克隆，同时保持内嵌只读数组不可写
    mixed1 = work.run(
        "mixed",
        lambda: MixedFrozen(items=[1, 2], ro=ro, rw=np.array([5.0, 6.0])),
        ttl_s=60.0,
    )
    mixed2 = work.run("mixed", lambda: None, ttl_s=60.0)
    assert mixed1 is not mixed2
    assert mixed1.ro.flags.writeable is False
    assert mixed2.ro.flags.writeable is False
    mixed1.items.append(99)
    mixed1.rw[0] = -1.0
    assert mixed2.items == [1, 2]
    assert mixed2.rw[0] == 5.0


def test_await_concurrent_future_closed_loop_does_not_raise() -> None:
    """[P3-2] event loop 关闭后后台 Future 才完成时，回调安全抑制 RuntimeError 不抛未处理异常。"""
    from concurrent.futures import Future

    from app.services.shared_work import _await_concurrent_future

    async def _attach_and_timeout(fut: Future[str]) -> None:
        with pytest.raises(WorkBusyError):
            await _await_concurrent_future(fut, timeout_s=0.01, group="closed_loop")

    for finish in (
        lambda f: f.set_result("late-value"),
        lambda f: f.set_exception(ValueError("late-error")),
    ):
        fut: Future[str] = Future()
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(_attach_and_timeout(fut))
        finally:
            loop.close()
        # loop 已显式关闭，此时后台 Future 完成触发 _on_done 回调绝不抛 RuntimeError
        finish(fut)
