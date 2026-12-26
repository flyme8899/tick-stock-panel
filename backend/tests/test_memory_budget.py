"""MemoryBudgetController 内存预算准入、cgroup 探测、并发释放与边界校验测试。"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.services.memory_budget import (
    GIB,
    MAX_BUDGET_BYTES,
    MAX_BUDGET_GIB,
    MemoryBudgetController,
    MemoryBudgetExceededError,
    clamp_budget_bytes,
    clamp_budget_gb,
    estimate_matrix_bytes,
    memory_budget,
    reserve_memory,
    resolve_budget_bytes,
)


def test_budget_clamping_and_validation() -> None:
    assert clamp_budget_bytes(0) == 0
    assert clamp_budget_bytes(4 * GIB) == 4 * GIB
    assert clamp_budget_bytes(128 * GIB) == MAX_BUDGET_BYTES
    assert clamp_budget_gb(0.0) == 0.0
    assert clamp_budget_gb(100.0) == MAX_BUDGET_GIB

    # Settings 环境变量超 64 GiB 自动夹紧，负值/NaN/Inf 明确拒绝
    s = Settings(memory_budget_gb=128.0)
    assert s.memory_budget_gb == 64.0
    with pytest.raises(ValueError):
        Settings(memory_budget_gb=-1.0)
    with pytest.raises(ValueError):
        Settings(memory_budget_gb=float("nan"))
    with pytest.raises(ValueError):
        Settings(memory_budget_gb=float("inf"))


@pytest.mark.parametrize(
    "bad_value",
    [True, False, -1, -0.5, float("nan"), float("inf"), float("-inf"), "1024", None],
)
def test_reserve_memory_rejects_invalid_inputs(bad_value: object) -> None:
    controller = MemoryBudgetController(budget_bytes=1024)
    with pytest.raises(ValueError), reserve_memory(bad_value, controller=controller):  # type: ignore[arg-type]
        pass
    if bad_value is not None:
        with pytest.raises(ValueError), reserve_memory(100, timeout_s=bad_value, controller=controller):  # type: ignore[arg-type]
            pass
    with pytest.raises(ValueError):
        clamp_budget_bytes(bad_value)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        estimate_matrix_bytes(bad_value, 10)  # type: ignore[arg-type]
    assert controller.reserved_bytes == 0


def test_reserve_releases_on_normal_and_exception_exit_and_idempotent_release() -> None:
    controller = MemoryBudgetController(budget_bytes=1000)

    with reserve_memory(400, operation="normal", controller=controller) as lease:
        assert controller.reserved_bytes == 400
        assert controller.available_bytes == 600
        assert lease.released is False
    assert lease.released is True
    assert controller.reserved_bytes == 0
    # 重复 release 幂等，绝不出现负余额
    lease.release()
    assert controller.reserved_bytes == 0

    with pytest.raises(RuntimeError, match="boom"), reserve_memory(700, operation="failing", controller=controller):
        assert controller.reserved_bytes == 700
        raise RuntimeError("boom")
    assert controller.reserved_bytes == 0
    assert controller.available_bytes == 1000


def test_exceeds_total_budget_fails_immediately_and_timeout_unblocks_fifo_queue() -> None:
    controller = MemoryBudgetController(budget_bytes=1000, default_timeout_s=5.0)

    # 单次预估大于总预算：零等待立即抛结构化异常
    t0 = time.monotonic()
    with (
        pytest.raises(MemoryBudgetExceededError) as exc_over,
        reserve_memory(1500, operation="huge_matrix", timeout_s=5.0, controller=controller),
    ):
        pass
    assert (time.monotonic() - t0) < 0.5
    assert exc_over.value.reason == "exceeds_total_budget"
    assert exc_over.value.requested_bytes == 1500
    assert exc_over.value.budget_bytes == 1000
    assert controller.reserved_bytes == 0

    # 并发竞争 + FIFO 排队：A 占 700，B 要 600 等待超时后必须唤醒队尾要 200 的 C
    hold_a = threading.Event()
    release_a = threading.Event()

    def worker_a() -> None:
        with reserve_memory(700, operation="holder", controller=controller):
            hold_a.set()
            assert release_a.wait(timeout=5.0)

    def worker_b_timeout() -> None:
        with reserve_memory(600, operation="waiter_b", timeout_s=0.1, controller=controller):
            pass

    def worker_c_small() -> str:
        with reserve_memory(200, operation="waiter_c", timeout_s=2.0, controller=controller):
            return "admitted"

    with ThreadPoolExecutor(max_workers=3) as pool:
        fa = pool.submit(worker_a)
        assert hold_a.wait(timeout=5.0)

        fb = pool.submit(worker_b_timeout)
        time.sleep(0.02)
        fc = pool.submit(worker_c_small)

        with pytest.raises(MemoryBudgetExceededError) as exc_to:
            fb.result(timeout=5.0)
        assert exc_to.value.reason == "timeout"

        # B 超时退出队首后，C (200 B) 无需等 A 释放即可立即获批（700 + 200 <= 1000）
        assert fc.result(timeout=2.0) == "admitted"
        release_a.set()
        fa.result(timeout=5.0)

    snap = controller.snapshot()
    assert snap["reserved_bytes"] == 0
    assert snap["active_reservations"] == 0
    assert snap["waiting"] == 0
    assert snap["timeouts"] == 1


def test_high_concurrency_stress_never_exceeds_budget_or_leaks() -> None:
    budget = 1000
    controller = MemoryBudgetController(budget_bytes=budget, default_timeout_s=5.0)
    peak_observed = 0
    peak_lock = threading.Lock()

    def task(idx: int) -> None:
        nonlocal peak_observed
        need = 250 if idx % 2 == 0 else 300
        with reserve_memory(need, operation=f"t{idx}", controller=controller):
            cur = controller.reserved_bytes
            with peak_lock:
                peak_observed = max(peak_observed, cur)
            assert cur <= budget
            time.sleep(0.005)
            if idx % 7 == 0:
                raise RuntimeError("injected failure")

    with ThreadPoolExecutor(max_workers=12) as pool:
        futs = [pool.submit(task, i) for i in range(40)]
        for i, f in enumerate(futs):
            if i % 7 == 0:
                with pytest.raises(RuntimeError, match="injected failure"):
                    f.result(timeout=10.0)
            else:
                f.result(timeout=10.0)

    assert peak_observed <= budget
    assert controller.reserved_bytes == 0
    assert controller.snapshot()["active_reservations"] == 0


def test_cgroup_v2_and_v1_detection_and_zero_budget_auto_mode(tmp_path: Path) -> None:
    host_vm = SimpleNamespace(total=16 * GIB, available=12 * GIB)

    # 1. cgroup v2: 父级限额 2 GiB 比叶子 4 GiB 更紧，应取祖先最紧值 2 GiB
    proc_v2 = tmp_path / "proc_v2"
    mount_v2 = tmp_path / "cgroup2"
    parent_dir = mount_v2 / "kubepods"
    leaf_dir = parent_dir / "pod1"
    leaf_dir.mkdir(parents=True)
    proc_v2.mkdir(parents=True)

    (parent_dir / "memory.max").write_text(str(2 * GIB), encoding="utf-8")
    (parent_dir / "memory.current").write_text(str(512 * 1024 * 1024), encoding="utf-8")
    (leaf_dir / "memory.max").write_text(str(4 * GIB), encoding="utf-8")
    (leaf_dir / "memory.current").write_text(str(256 * 1024 * 1024), encoding="utf-8")
    (proc_v2 / "cgroup").write_text("0::/kubepods/pod1\n", encoding="utf-8")
    (proc_v2 / "mountinfo").write_text(
        f"10 1 0:20 / {mount_v2.as_posix()} rw - cgroup2 cgroup2 rw\n",
        encoding="utf-8",
    )

    mb_v2 = memory_budget(vm=host_vm, proc_self=proc_v2)
    assert mb_v2.cgroup_limit_bytes == 2 * GIB
    assert mb_v2.total_bytes == 2 * GIB
    assert mb_v2.available_bytes == 2 * GIB - 512 * 1024 * 1024
    assert resolve_budget_bytes(budget_gb=0.0, proc_self=proc_v2, vm=host_vm) == 2 * GIB

    # 2. cgroup v1: 读取 memory.limit_in_bytes
    proc_v1 = tmp_path / "proc_v1"
    mount_v1 = tmp_path / "cgroup_v1_mem"
    leaf_v1 = mount_v1 / "docker" / "c1"
    leaf_v1.mkdir(parents=True)
    proc_v1.mkdir(parents=True)
    (leaf_v1 / "memory.limit_in_bytes").write_text(str(3 * GIB), encoding="utf-8")
    (leaf_v1 / "memory.usage_in_bytes").write_text(str(1 * GIB), encoding="utf-8")
    (proc_v1 / "cgroup").write_text("4:memory:/docker/c1\n", encoding="utf-8")
    (proc_v1 / "mountinfo").write_text(
        f"12 1 0:22 / {mount_v1.as_posix()} rw - cgroup cgroup rw,memory\n",
        encoding="utf-8",
    )

    mb_v1 = memory_budget(vm=host_vm, proc_self=proc_v1)
    assert mb_v1.cgroup_limit_bytes == 3 * GIB
    assert mb_v1.available_bytes == 2 * GIB
    assert resolve_budget_bytes(budget_gb=0.0, proc_self=proc_v1, vm=host_vm) == 3 * GIB

    # 3. 无 cgroup 目录时 budget_gb=0 安全禁用
    missing_proc = tmp_path / "no_proc"
    assert resolve_budget_bytes(budget_gb=0.0, proc_self=missing_proc, vm=host_vm) == 0
    disabled = MemoryBudgetController(budget_bytes=0)
    assert disabled.enabled is False
    with reserve_memory(10 * GIB, controller=disabled):
        assert disabled.reserved_bytes == 10 * GIB
    assert disabled.reserved_bytes == 0


def test_matrix_loader_enforces_memory_budget_when_configured(tmp_path: Path) -> None:
    from datetime import date

    import polars as pl

    from app.backtest.matrix import load_market_data_matrix_from_parquet
    from app.services.memory_budget import reset_memory_budget_controller

    root = tmp_path / "kline_budget"
    (root / "date=2024-05-10").mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["000001.SZ", "000002.SZ"],
        "open": [10.0, 20.0],
        "high": [10.0, 20.0],
        "low": [10.0, 20.0],
        "close": [10.0, 20.0],
        "volume": [100.0, 200.0],
    }).write_parquet(root / "date=2024-05-10" / "part.parquet")

    try:
        # 1 字节预算必触发结构化 MemoryBudgetExceededError，且释放后余额归零
        ctrl = reset_memory_budget_controller(budget_bytes=1, default_timeout_s=0.1)
        with pytest.raises(MemoryBudgetExceededError) as exc_info:
            load_market_data_matrix_from_parquet(
                root,
                date(2024, 5, 10),
                date(2024, 5, 10),
                field_columns=set(),
            )
        assert exc_info.value.reason == "exceeds_total_budget"
        assert ctrl.reserved_bytes == 0

        # 放宽预算后正常加载且退出后余额归零
        ctrl_ok = reset_memory_budget_controller(budget_bytes=10 * 1024 * 1024)
        mat = load_market_data_matrix_from_parquet(
            root,
            date(2024, 5, 10),
            date(2024, 5, 10),
            field_columns=set(),
        )
        assert mat.shape == (1, 2)
        assert ctrl_ok.reserved_bytes == 0
    finally:
        reset_memory_budget_controller(budget_bytes=0)


def test_memory_reservation_concurrent_release_is_atomic_and_never_double_decrements() -> None:
    """[P3-3] 多线程并发重复调用同一 reservation.release() 必须锁内幂等，绝不误扣其他预留或出现负余额。"""
    controller = MemoryBudgetController(budget_bytes=1000)

    for _ in range(30):
        with reserve_memory(400, operation="steady_holder", controller=controller):
            cm = reserve_memory(300, operation="racy_holder", controller=controller)
            lease = cm.__enter__()
            assert controller.reserved_bytes == 700
            barrier = threading.Barrier(12)

            def _racy_release(
                b: threading.Barrier = barrier,
                res=lease,
            ) -> None:
                b.wait(timeout=5.0)
                res.release()

            with ThreadPoolExecutor(max_workers=12) as pool:
                futs = [pool.submit(_racy_release) for _ in range(12)]
                for f in futs:
                    f.result(timeout=5.0)

            assert lease.released is True
            assert controller.reserved_bytes == 400
            assert controller.snapshot()["active_reservations"] == 1
            cm.__exit__(None, None, None)
            assert controller.reserved_bytes == 400
            assert controller.snapshot()["active_reservations"] == 1

    assert controller.reserved_bytes == 0
    assert controller.snapshot()["active_reservations"] == 0
