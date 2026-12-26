"""进程/容器内存预算探测与并发准入控制（纯 MIT 净室实现）。

设计原则：
1. 只读探测 Linux cgroup v2/v1 祖先内存限额，永不写入 cgroup 文件；Windows/macOS 安全退化；
2. 显式配置预算（环境变量 ``TSP_MEMORY_BUDGET_GB`` / ``MEMORY_BUDGET_GB`` 或显式参数）
   严格夹紧在 ``0..64 GiB``；``0`` 表示自动探测 cgroup 限额，未处于受限容器内时安全禁用；
3. 按预估字节数 FIFO 排队准入；单次请求超过总预算立即拒绝，排队超时抛出结构化
   ``MemoryBudgetExceededError``，绝不静默 OOM；
4. ``with reserve_memory(...)`` 在正常退出、异常退出与并发竞争下 100% 释放已占预算，
   严格拒绝 ``bool`` / ``NaN`` / ``Inf`` / 负字节数输入，绝不出现负余额或槽位泄漏。
"""
from __future__ import annotations

import math
import re
import threading
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import psutil

GIB = 1024 * 1024 * 1024
MAX_BUDGET_GIB = 64.0
MAX_BUDGET_BYTES = 64 * GIB

_PROC_SELF = Path("/proc/self")


@dataclass(frozen=True)
class MemoryBudget:
    """进程可见内存预算快照（含 Linux cgroup v2/v1 祖先约束）。"""

    total_bytes: int
    available_bytes: int
    cgroup_limit_bytes: int | None = None


class MemoryBudgetExceededError(RuntimeError):
    """内存预算准入拒绝异常（单次超限或排队超时）。"""

    def __init__(
        self,
        message: str,
        *,
        requested_bytes: int,
        available_bytes: int,
        budget_bytes: int,
        reserved_bytes: int,
        reason: str,
        operation: str = "",
        waited_s: float = 0.0,
    ) -> None:
        super().__init__(message)
        self.requested_bytes = int(requested_bytes)
        self.available_bytes = int(available_bytes)
        self.budget_bytes = int(budget_bytes)
        self.reserved_bytes = int(reserved_bytes)
        self.reason = str(reason)
        self.operation = str(operation)
        self.waited_s = float(waited_s)


def _validate_non_negative_bytes(value: Any, *, name: str = "estimated_bytes") -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0.0:
            raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")
        return math.ceil(value)
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return int(value)


def _validate_non_negative_float(value: Any, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")
    return numeric


def clamp_budget_bytes(budget_bytes: int | float) -> int:
    """校验并将预算字节数夹紧到 ``[0, 64 GiB]``。"""
    validated = _validate_non_negative_bytes(budget_bytes, name="budget_bytes")
    return min(MAX_BUDGET_BYTES, validated)


def clamp_budget_gb(budget_gb: int | float) -> float:
    """校验并将预算（GiB）夹紧到 ``[0.0, 64.0]``。"""
    validated = _validate_non_negative_float(budget_gb, name="budget_gb")
    return min(MAX_BUDGET_GIB, validated)


def _read_int(path: Path) -> int | None:
    try:
        raw = path.read_text(encoding="utf-8").strip()
        value = int(raw)
        return value if value >= 0 else None
    except (OSError, ValueError):
        return None


def _unescape_mount_path(value: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), value)


def _memory_groups(proc_self: Path = _PROC_SELF) -> list[tuple[Path, Path, bool]]:
    try:
        membership = proc_self.joinpath("cgroup").read_text(encoding="utf-8").splitlines()
        mounts = proc_self.joinpath("mountinfo").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []

    groups: list[tuple[Path, Path, bool]] = []
    for line in membership:
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        unified = parts[0] == "0" and not parts[1]
        if not unified and "memory" not in parts[1].split(","):
            continue
        member = PurePosixPath(_unescape_mount_path(parts[2]))
        if not member.is_absolute() or ".." in member.parts:
            continue
        for mount in mounts:
            before, sep, after = mount.partition(" - ")
            fields, filesystem = before.split(), after.split()
            if not sep or len(fields) < 5 or len(filesystem) < 3:
                continue
            expected_fs = "cgroup2" if unified else "cgroup"
            if filesystem[0] != expected_fs:
                continue
            if not unified and "memory" not in filesystem[2].split(","):
                continue
            root = PurePosixPath(_unescape_mount_path(fields[3]))
            point = Path(_unescape_mount_path(fields[4]))
            try:
                relative = member.relative_to(root)
            except ValueError:
                continue
            leaf = point.joinpath(*relative.parts) if relative.parts else point
            groups.append((leaf, point, unified))
    return groups


def memory_budget(vm: Any = None, *, proc_self: Path = _PROC_SELF) -> MemoryBudget:
    """探测进程可见总内存、可用内存与最紧 cgroup 限额（只读，绝不写 cgroup）。"""
    vm_info = psutil.virtual_memory() if vm is None else vm
    host_total = max(0, int(getattr(vm_info, "total", vm_info.available)))
    total = host_total
    available = max(0, int(vm_info.available))
    tightest_cgroup: int | None = None

    for leaf, mount, unified in _memory_groups(proc_self):
        current = leaf
        while True:
            usage = _read_int(
                current / ("memory.current" if unified else "memory.usage_in_bytes")
            )
            limit_names = (
                ("memory.max", "memory.high")
                if unified
                else ("memory.limit_in_bytes",)
            )
            for name in limit_names:
                limit = _read_int(current / name)
                if limit is not None and 0 < limit < host_total:
                    total = min(total, limit)
                    tightest_cgroup = (
                        limit if tightest_cgroup is None else min(tightest_cgroup, limit)
                    )
                    if usage is not None:
                        available = min(available, max(0, limit - usage))
            if current == mount or current.parent == current:
                break
            current = current.parent

    return MemoryBudget(
        total_bytes=total,
        available_bytes=min(total, max(0, available)),
        cgroup_limit_bytes=tightest_cgroup,
    )


def resolve_budget_bytes(
    *,
    budget_gb: float | None = None,
    proc_self: Path = _PROC_SELF,
    vm: Any = None,
) -> int:
    """解析生效的内存预算字节数。

    - 显式配置 ``> 0``：夹紧到 ``(0, 64 GiB]``；
    - 配置为 ``0``：自动探测 cgroup v2/v1 限额（夹紧至 ``64 GiB``），无容器限额时返回 ``0``（安全禁用）。
    """
    if budget_gb is None:
        from app.config import settings

        budget_gb = float(settings.memory_budget_gb)
    clamped_gb = clamp_budget_gb(budget_gb)
    if clamped_gb > 0.0:
        return min(MAX_BUDGET_BYTES, round(clamped_gb * GIB))
    detected = memory_budget(vm=vm, proc_self=proc_self)
    if detected.cgroup_limit_bytes is not None and detected.cgroup_limit_bytes > 0:
        return min(MAX_BUDGET_BYTES, int(detected.cgroup_limit_bytes))
    return 0


def estimate_matrix_bytes(
    rows: int,
    cols: int,
    field_count: int = 1,
    dtype_bytes: int = 4,
) -> int:
    """估算矩阵构建峰值内存需求（字节），拒绝非法输入。"""
    r = _validate_non_negative_bytes(rows, name="rows")
    c = _validate_non_negative_bytes(cols, name="cols")
    f = _validate_non_negative_bytes(field_count, name="field_count")
    d = _validate_non_negative_bytes(dtype_bytes, name="dtype_bytes")
    return r * c * f * d


class MemoryReservation:
    """一次内存预算预留凭证；支持锁内幂等释放，绝不重复扣减。"""

    def __init__(
        self,
        controller: MemoryBudgetController,
        *,
        bytes_reserved: int,
        operation: str,
    ) -> None:
        self._controller = controller
        self.bytes_reserved = int(bytes_reserved)
        self.operation = str(operation)
        self._released = False

    @property
    def released(self) -> bool:
        with self._controller._lock:
            return self._released

    def release(self) -> None:
        self._controller._release_reservation(self)


class MemoryBudgetController:
    """线程安全的 FIFO 内存预算准入控制器。"""

    def __init__(
        self,
        budget_bytes: int | float | None = None,
        *,
        default_timeout_s: float = 30.0,
    ) -> None:
        self._budget_bytes = (
            resolve_budget_bytes()
            if budget_bytes is None
            else clamp_budget_bytes(budget_bytes)
        )
        self._default_timeout_s = _validate_non_negative_float(
            default_timeout_s,
            name="default_timeout_s",
        )
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._reserved_bytes = 0
        self._peak_reserved_bytes = 0
        self._active_reservations = 0
        self._wait_queue: deque[object] = deque()
        self._grants = 0
        self._rejections = 0
        self._timeouts = 0

    @property
    def budget_bytes(self) -> int:
        return self._budget_bytes

    @property
    def enabled(self) -> bool:
        return self._budget_bytes > 0

    @property
    def reserved_bytes(self) -> int:
        with self._lock:
            return self._reserved_bytes

    @property
    def available_bytes(self) -> int:
        with self._lock:
            if self._budget_bytes <= 0:
                return 0
            return max(0, self._budget_bytes - self._reserved_bytes)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            avail = max(0, self._budget_bytes - self._reserved_bytes) if self._budget_bytes > 0 else 0
            return {
                "enabled": self._budget_bytes > 0,
                "budget_bytes": self._budget_bytes,
                "reserved_bytes": self._reserved_bytes,
                "available_bytes": avail,
                "peak_reserved_bytes": self._peak_reserved_bytes,
                "active_reservations": self._active_reservations,
                "waiting": len(self._wait_queue),
                "grants": self._grants,
                "rejections": self._rejections,
                "timeouts": self._timeouts,
            }

    def _release_reservation(self, reservation: MemoryReservation) -> None:
        with self._cond:
            if reservation._released:
                return
            reservation._released = True
            amount = reservation.bytes_reserved
            if amount > 0:
                self._reserved_bytes = max(0, self._reserved_bytes - amount)
            self._active_reservations = max(0, self._active_reservations - 1)
            self._cond.notify_all()

    @contextmanager
    def reserve(
        self,
        estimated_bytes: int | float,
        *,
        operation: str = "",
        timeout_s: float | None = None,
    ) -> Iterator[MemoryReservation]:
        amount = _validate_non_negative_bytes(estimated_bytes, name="estimated_bytes")
        timeout = (
            self._default_timeout_s
            if timeout_s is None
            else _validate_non_negative_float(timeout_s, name="timeout_s")
        )
        op_label = str(operation)
        started = time.monotonic()

        with self._cond:
            if self._budget_bytes > 0 and amount > self._budget_bytes:
                self._rejections += 1
                avail = max(0, self._budget_bytes - self._reserved_bytes)
                raise MemoryBudgetExceededError(
                    f"内存预算不足（{op_label or 'task'} 预估 {amount} B 超过总预算 {self._budget_bytes} B）",
                    requested_bytes=amount,
                    available_bytes=avail,
                    budget_bytes=self._budget_bytes,
                    reserved_bytes=self._reserved_bytes,
                    reason="exceeds_total_budget",
                    operation=op_label,
                    waited_s=0.0,
                )

            if self._budget_bytes > 0 and amount > 0:
                ticket = object()
                self._wait_queue.append(ticket)
                deadline = started + timeout
                try:
                    while True:
                        is_front = bool(self._wait_queue) and self._wait_queue[0] is ticket
                        if is_front and self._reserved_bytes + amount <= self._budget_bytes:
                            break
                        remaining = deadline - time.monotonic()
                        if remaining <= 0.0:
                            self._rejections += 1
                            self._timeouts += 1
                            avail = max(0, self._budget_bytes - self._reserved_bytes)
                            raise MemoryBudgetExceededError(
                                f"等待内存预算超时（{op_label or 'task'} 需要 {amount} B，"
                                f"可用 {avail} B / 预算 {self._budget_bytes} B）",
                                requested_bytes=amount,
                                available_bytes=avail,
                                budget_bytes=self._budget_bytes,
                                reserved_bytes=self._reserved_bytes,
                                reason="timeout",
                                operation=op_label,
                                waited_s=max(0.0, time.monotonic() - started),
                            )
                        self._cond.wait(timeout=remaining)
                finally:
                    with suppress(ValueError):
                        self._wait_queue.remove(ticket)
                    # 队首出队（无论放行、超时还是异常中断）后必须唤醒后续等待者
                    self._cond.notify_all()

            self._reserved_bytes += amount
            self._peak_reserved_bytes = max(self._peak_reserved_bytes, self._reserved_bytes)
            self._active_reservations += 1
            self._grants += 1
            reservation = MemoryReservation(
                self,
                bytes_reserved=amount,
                operation=op_label,
            )

        try:
            yield reservation
        finally:
            reservation.release()


_DEFAULT_LOCK = threading.Lock()
_DEFAULT_CONTROLLER: MemoryBudgetController | None = None


def get_memory_budget_controller() -> MemoryBudgetController:
    global _DEFAULT_CONTROLLER
    with _DEFAULT_LOCK:
        if _DEFAULT_CONTROLLER is None:
            from app.config import settings

            _DEFAULT_CONTROLLER = MemoryBudgetController(
                budget_bytes=resolve_budget_bytes(budget_gb=settings.memory_budget_gb),
                default_timeout_s=float(settings.memory_budget_timeout_s),
            )
        return _DEFAULT_CONTROLLER


def reset_memory_budget_controller(
    budget_bytes: int | float | None = None,
    *,
    default_timeout_s: float = 30.0,
) -> MemoryBudgetController:
    """重置进程级默认内存预算控制器（配置变更或测试隔离用）。"""
    global _DEFAULT_CONTROLLER
    controller = MemoryBudgetController(
        budget_bytes=budget_bytes,
        default_timeout_s=default_timeout_s,
    )
    with _DEFAULT_LOCK:
        _DEFAULT_CONTROLLER = controller
    return controller


@contextmanager
def reserve_memory(
    estimated_bytes: int | float,
    *,
    operation: str = "",
    timeout_s: float | None = None,
    controller: MemoryBudgetController | None = None,
) -> Iterator[MemoryReservation]:
    """进程级内存预算准入上下文管理器。"""
    active = controller if controller is not None else get_memory_budget_controller()
    with active.reserve(estimated_bytes, operation=operation, timeout_s=timeout_s) as lease:
        yield lease


__all__ = [
    "GIB",
    "MAX_BUDGET_BYTES",
    "MAX_BUDGET_GIB",
    "MemoryBudget",
    "MemoryBudgetController",
    "MemoryBudgetExceededError",
    "MemoryReservation",
    "clamp_budget_bytes",
    "clamp_budget_gb",
    "estimate_matrix_bytes",
    "get_memory_budget_controller",
    "memory_budget",
    "reserve_memory",
    "reset_memory_budget_controller",
    "resolve_budget_bytes",
]
