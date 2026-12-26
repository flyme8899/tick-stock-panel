"""多窗口并发同输入任务合并与过载退避（纯 MIT 净室实现）。

核心契约：
- 相同 key 的在途任务只执行一次，并发调用方共享结果；
- 返回值默认按类型隔离/复制（或通过 ``clone_result`` 定制），防止多调用方互相污染可变对象；
- 执行异常原样传播给同批等待者，且**绝不缓存失败结果**，下次请求可立即重试；
- 支持 ``max_pending`` / ``max_waiters`` / ``wait_timeout_s`` 过载与超时保护，
  正常、异常、超时与协程取消路径 100% 释放槽位，无死锁、无泄漏；
- 同时支持线程同步调用（``run`` / ``run_many``）与异步协程调用（``run_async`` / ``run_many_async``），
  且二者共享同一在途合并表。
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import inspect
import math
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Hashable, Iterable, Mapping
from concurrent.futures import Future, InvalidStateError
from concurrent.futures import TimeoutError as FutureTimeoutError
from datetime import date, datetime
from types import MappingProxyType
from typing import Any, TypeVar

T = TypeVar("T")


class WorkBusyError(RuntimeError):
    """共享计算队列满载或等待超时时抛出的结构化异常。"""

    def __init__(
        self,
        message: str,
        *,
        group: str = "",
        reason: str = "busy",
    ) -> None:
        super().__init__(message)
        self.group = group
        self.reason = reason


def _validate_positive_int(value: Any, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be an integer >= 1, got {value!r}")
    return int(value)


def _validate_non_negative_int(value: Any, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be an integer >= 0, got {value!r}")
    return int(value)


def _validate_non_negative_float(value: Any, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number >= 0, got {value!r}")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0:
        raise ValueError(f"{name} must be a finite number >= 0, got {value!r}")
    return numeric


def _validate_positive_float(value: Any, *, name: str) -> float:
    numeric = _validate_non_negative_float(value, name=name)
    if numeric <= 0.0:
        raise ValueError(f"{name} must be > 0, got {value!r}")
    return numeric


def _default_size_of(value: Any) -> int:
    if hasattr(value, "nbytes") and isinstance(value.nbytes, int):
        return max(0, int(value.nbytes))
    estimated = getattr(value, "estimated_size", None)
    if callable(estimated):
        try:
            size = estimated()
            if isinstance(size, int) and size >= 0:
                return size
        except Exception:  # noqa: BLE001
            pass
    if isinstance(value, (bytes, bytearray, str)):
        return len(value)
    return 1


def _is_deeply_immutable(value: Any, *, _seen: set[int] | None = None) -> bool:
    """判断值及其嵌套字段是否全部不可变/只读，可安全零拷贝共享。"""
    if value is None or isinstance(
        value, (bool, int, float, str, bytes, frozenset, date, datetime)
    ):
        return True
    obj_id = id(value)
    seen = set() if _seen is None else _seen
    if obj_id in seen:
        return True
    module = type(value).__module__
    if module.startswith("polars") and hasattr(value, "clone"):
        return True
    if module.startswith("numpy") and hasattr(value, "flags"):
        return not bool(value.flags.writeable)
    if isinstance(value, tuple):
        seen.add(obj_id)
        try:
            return all(_is_deeply_immutable(item, _seen=seen) for item in value)
        finally:
            seen.discard(obj_id)
    if isinstance(value, MappingProxyType):
        seen.add(obj_id)
        try:
            return all(
                _is_deeply_immutable(k, _seen=seen) and _is_deeply_immutable(v, _seen=seen)
                for k, v in value.items()
            )
        finally:
            seen.discard(obj_id)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        params = getattr(type(value), "__dataclass_params__", None)
        if params is None or not getattr(params, "frozen", False):
            return False
        seen.add(obj_id)
        try:
            return all(
                _is_deeply_immutable(getattr(value, f.name), _seen=seen)
                for f in dataclasses.fields(value)
            )
        finally:
            seen.discard(obj_id)
    return False


def _default_clone_result(value: Any) -> Any:
    """为共享结果提供防篡改隔离副本，同时避免对只读对象做无谓深拷贝。"""
    if value is None or isinstance(
        value, (bool, int, float, str, bytes, frozenset, date, datetime)
    ):
        return value
    if isinstance(value, tuple):
        # 兼容 namedtuple 与普通 tuple
        if hasattr(value, "_fields"):
            return type(value)(*(_default_clone_result(item) for item in value))
        return tuple(_default_clone_result(item) for item in value)
    if isinstance(value, list):
        return [_default_clone_result(item) for item in value]
    if isinstance(value, dict):
        if type(value) is dict:
            return {
                _default_clone_result(k): _default_clone_result(v)
                for k, v in value.items()
            }
        return type(value)(
            (_default_clone_result(k), _default_clone_result(v))
            for k, v in value.items()
        )
    if isinstance(value, MappingProxyType):
        if _is_deeply_immutable(value):
            return value
        return MappingProxyType(
            {_default_clone_result(k): _default_clone_result(v) for k, v in value.items()}
        )
    if isinstance(value, set):
        return {_default_clone_result(item) for item in value}
    if isinstance(value, bytearray):
        return bytearray(value)

    # Polars DataFrame / Series: Arrow 缓冲区不可变，.clone() O(1) 隔离
    module = type(value).__module__
    if module.startswith("polars") and hasattr(value, "clone"):
        return value.clone()

    # NumPy ndarray: 只读数组直接返回只读视图，可写数组返回独立深拷贝
    if module.startswith("numpy") and hasattr(value, "flags") and hasattr(value, "copy"):
        if not value.flags.writeable:
            view = value.view()
            view.flags.writeable = False
            return view
        return value.copy()

    # Frozen dataclass: 仅当所有字段均不可变/只读时直接共享，否则安全克隆可变字段
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        params = getattr(type(value), "__dataclass_params__", None)
        if params is not None and getattr(params, "frozen", False):
            if _is_deeply_immutable(value):
                return value
            dc_fields = dataclasses.fields(value)
            if all(f.init for f in dc_fields):
                updates = {
                    f.name: _default_clone_result(getattr(value, f.name))
                    for f in dc_fields
                    if not _is_deeply_immutable(getattr(value, f.name))
                }
                return dataclasses.replace(value, **updates)

    try:
        return copy.deepcopy(value)
    except Exception:  # noqa: BLE001
        return value


def _safe_set_result(future: Future[Any], value: Any) -> None:
    with contextlib.suppress(InvalidStateError):
        future.set_result(value)


def _safe_set_exception(future: Future[Any], exc: BaseException) -> None:
    with contextlib.suppress(InvalidStateError):
        future.set_exception(exc)


async def _await_concurrent_future(
    future: Future[Any],
    *,
    timeout_s: float,
    group: str,
) -> Any:
    """在协程中等待 ``concurrent.futures.Future``，超时或取消时不取消共享任务本身。"""
    loop = asyncio.get_running_loop()
    waiter: asyncio.Future[Any] = loop.create_future()

    def _on_done(done_future: Future[Any]) -> None:
        if waiter.done() or loop.is_closed():
            return
        try:
            result = done_future.result()
        except BaseException as exc:  # noqa: BLE001
            with contextlib.suppress(RuntimeError):
                if not loop.is_closed():
                    loop.call_soon_threadsafe(
                        lambda e=exc: None if waiter.done() else waiter.set_exception(e)
                    )
        else:
            with contextlib.suppress(RuntimeError):
                if not loop.is_closed():
                    loop.call_soon_threadsafe(
                        lambda r=result: None if waiter.done() else waiter.set_result(r)
                    )

    future.add_done_callback(_on_done)
    try:
        return await asyncio.wait_for(waiter, timeout=max(0.0, timeout_s))
    except TimeoutError as exc:
        raise WorkBusyError(
            "共享计算仍在进行，等待超时，请稍后重试",
            group=group,
            reason="wait_timeout",
        ) from exc


class SharedWork:
    """按 key 合并并发同输入任务，支持正结果可选 TTL LRU 缓存与过载退避。

    不持有锁执行业务函数，失败结果永不缓存。
    """

    def __init__(
        self,
        group: str,
        *,
        max_pending: int = 64,
        max_waiters: int | None = None,
        max_entries: int = 128,
        max_bytes: int = 32 * 1024 * 1024,
        size_of: Callable[[Any], int] | None = None,
        clone_result: Callable[[Any], Any] | None = None,
        wait_timeout_s: float = 60.0,
    ) -> None:
        self.group = str(group)
        self._max_pending = _validate_positive_int(max_pending, name="max_pending")
        self._max_waiters = (
            None
            if max_waiters is None
            else _validate_positive_int(max_waiters, name="max_waiters")
        )
        self._max_entries = _validate_non_negative_int(max_entries, name="max_entries")
        self._max_bytes = _validate_non_negative_int(max_bytes, name="max_bytes")
        self._size_of = size_of if size_of is not None else _default_size_of
        self._clone = clone_result if clone_result is not None else _default_clone_result
        self._wait_timeout_s = _validate_positive_float(wait_timeout_s, name="wait_timeout_s")

        self._lock = threading.Lock()
        self._pending: dict[Hashable, Future[Any]] = {}
        self._cache: OrderedDict[Hashable, tuple[float, Any, int]] = OrderedDict()
        self._bytes = 0
        self._epoch = 0
        self._waiters = 0
        self._stats = {
            "executed": 0,
            "shared": 0,
            "cache_hit": 0,
            "rejected": 0,
            "failed": 0,
            "timed_out": 0,
        }

    def clear(self) -> None:
        """清空正结果缓存并递增代际，不影响正在执行的在途 Future。"""
        with self._lock:
            self._epoch += 1
            self._cache.clear()
            self._bytes = 0

    def cache_info(self) -> dict[str, int]:
        with self._lock:
            return {
                "entries": len(self._cache),
                "bytes": self._bytes,
                "pending": len(self._pending),
                "waiters": self._waiters,
            }

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "group": self.group,
                "entries": len(self._cache),
                "bytes": self._bytes,
                "pending": len(self._pending),
                "waiters": self._waiters,
                **self._stats,
            }

    def _drop_locked(self, key: Hashable) -> None:
        entry = self._cache.pop(key, None)
        if entry is not None:
            self._bytes = max(0, self._bytes - entry[2])

    def _evict_expired_locked(self, now: float) -> None:
        expired = [key for key, entry in self._cache.items() if entry[0] <= now]
        for key in expired:
            self._drop_locked(key)

    def _prepare(
        self,
        keys: list[Hashable],
        *,
        ttl_s: float,
    ) -> tuple[int, dict[Hashable, Any], dict[Hashable, Future[Any]], list[Hashable], bool]:
        """在锁内分流：命中缓存 / 附着在途 / 认领执行，并检查过载上限。"""
        ready: dict[Hashable, Any] = {}
        shared_futures: dict[Hashable, Future[Any]] = {}
        owned: list[Hashable] = []
        now = time.monotonic()

        with self._lock:
            epoch = self._epoch
            if self._cache:
                self._evict_expired_locked(now)

            for key in keys:
                cached = self._cache.get(key) if ttl_s > 0.0 else None
                if cached is not None:
                    ready[key] = cached[1]
                    self._cache.move_to_end(key)
                    self._stats["cache_hit"] += 1
                elif key in self._pending:
                    shared_futures[key] = self._pending[key]
                else:
                    owned.append(key)

            if len(self._pending) + len(owned) > self._max_pending:
                self._stats["rejected"] += 1
                raise WorkBusyError(
                    f"计算请求过多（{self.group} pending={len(self._pending)}/{self._max_pending}），请稍后重试",
                    group=self.group,
                    reason="max_pending",
                )

            counts_as_waiter = bool(shared_futures)
            if counts_as_waiter and self._max_waiters is not None and self._waiters >= self._max_waiters:
                self._stats["rejected"] += 1
                raise WorkBusyError(
                    f"共享计算等待队列已满（{self.group} waiters={self._waiters}/{self._max_waiters}），请稍后重试",
                    group=self.group,
                    reason="max_waiters",
                )

            if counts_as_waiter:
                self._waiters += 1
                self._stats["shared"] += len(shared_futures)

            owned_futures: dict[Hashable, Future[Any]] = {}
            for key in owned:
                self._drop_locked(key)
                fut: Future[Any] = Future()
                self._pending[key] = fut
                owned_futures[key] = fut
            if owned:
                self._stats["executed"] += 1

        # 合并所有需要等待/解析的 future，方便调用方分别处理
        all_futures = {**shared_futures, **owned_futures}
        return epoch, ready, all_futures, owned, counts_as_waiter

    def _publish_success(
        self,
        epoch: int,
        owned: list[Hashable],
        futures: Mapping[Hashable, Future[Any]],
        values: dict[Hashable, Any],
        *,
        ttl_s: float,
    ) -> dict[Hashable, Any]:
        isolated_owned = {key: self._clone(values[key]) for key in owned}
        sizes: dict[Hashable, int] = {}
        if ttl_s > 0.0 and self._max_entries > 0 and self._max_bytes > 0:
            for key in owned:
                raw_size = int(self._size_of(isolated_owned[key]))
                sizes[key] = max(0, raw_size)

        with self._lock:
            now = time.monotonic()
            for key in owned:
                if (
                    ttl_s > 0.0
                    and epoch == self._epoch
                    and self._max_entries > 0
                    and sizes.get(key, self._max_bytes + 1) <= self._max_bytes
                ):
                    self._drop_locked(key)
                    stored = self._clone(isolated_owned[key])
                    item_bytes = sizes[key]
                    self._cache[key] = (now + ttl_s, stored, item_bytes)
                    self._bytes += item_bytes
                if self._pending.get(key) is futures[key]:
                    self._pending.pop(key, None)
            while len(self._cache) > self._max_entries or self._bytes > self._max_bytes:
                self._drop_locked(next(iter(self._cache)))

        for key in owned:
            _safe_set_result(futures[key], isolated_owned[key])
        return isolated_owned

    def _publish_failure(
        self,
        owned: list[Hashable],
        futures: Mapping[Hashable, Future[Any]],
        exc: BaseException,
    ) -> None:
        with self._lock:
            self._stats["failed"] += 1
            for key in owned:
                if self._pending.get(key) is futures[key]:
                    self._pending.pop(key, None)
        for key in owned:
            _safe_set_exception(futures[key], exc)

    def _release_waiter(self) -> None:
        with self._lock:
            self._waiters = max(0, self._waiters - 1)

    def run(
        self,
        key: Hashable,
        fn: Callable[[], T],
        *,
        ttl_s: float = 0.0,
        wait_timeout_s: float | None = None,
    ) -> T:
        return self.run_many(
            [key],
            lambda _keys: {key: fn()},
            ttl_s=ttl_s,
            wait_timeout_s=wait_timeout_s,
        )[key]

    def run_many(
        self,
        keys: Iterable[Hashable],
        fn: Callable[[list[Hashable]], Mapping[Hashable, T]],
        *,
        ttl_s: float = 0.0,
        wait_timeout_s: float | None = None,
    ) -> dict[Hashable, T]:
        ttl = _validate_non_negative_float(ttl_s, name="ttl_s")
        timeout = (
            self._wait_timeout_s
            if wait_timeout_s is None
            else _validate_positive_float(wait_timeout_s, name="wait_timeout_s")
        )
        ordered_keys = list(dict.fromkeys(keys))
        if not ordered_keys:
            return {}

        epoch, cached_ready, futures, owned, counted_waiter = self._prepare(
            ordered_keys,
            ttl_s=ttl,
        )
        owned_published = False
        try:
            ready: dict[Hashable, Any] = {
                key: self._clone(val) for key, val in cached_ready.items()
            }
            if owned:
                raw_values = fn(list(owned))
                if not isinstance(raw_values, Mapping):
                    raise TypeError(
                        f"SharedWork.run_many fn must return a Mapping, got {type(raw_values).__name__}"
                    )
                resolved = {key: raw_values[key] for key in owned}
                isolated = self._publish_success(
                    epoch,
                    owned,
                    futures,
                    resolved,
                    ttl_s=ttl,
                )
                owned_published = True
                for key in owned:
                    ready[key] = self._clone(isolated[key])

            deadline = time.monotonic() + timeout
            owned_set = set(owned)
            for key, future in futures.items():
                if key in owned_set:
                    continue
                remaining = max(0.0, deadline - time.monotonic())
                try:
                    shared_value = future.result(timeout=remaining)
                except FutureTimeoutError as exc:
                    with self._lock:
                        self._stats["timed_out"] += 1
                    raise WorkBusyError(
                        "共享计算仍在进行，等待超时，请稍后重试",
                        group=self.group,
                        reason="wait_timeout",
                    ) from exc
                ready[key] = self._clone(shared_value)

            return {key: ready[key] for key in ordered_keys}
        except BaseException as exc:
            if owned and not owned_published:
                self._publish_failure(owned, futures, exc)
            raise
        finally:
            if counted_waiter:
                self._release_waiter()

    async def run_async(
        self,
        key: Hashable,
        fn: Callable[[], T | Awaitable[T]],
        *,
        ttl_s: float = 0.0,
        wait_timeout_s: float | None = None,
    ) -> T:
        async def _batch(_keys: list[Hashable]) -> dict[Hashable, T]:
            if inspect.iscoroutinefunction(fn):
                res = await fn()
            else:
                res = await asyncio.to_thread(fn)
                if inspect.isawaitable(res):
                    res = await res
            return {key: res}  # type: ignore[dict-item]

        result = await self.run_many_async(
            [key],
            _batch,
            ttl_s=ttl_s,
            wait_timeout_s=wait_timeout_s,
        )
        return result[key]

    async def run_many_async(
        self,
        keys: Iterable[Hashable],
        fn: Callable[[list[Hashable]], Mapping[Hashable, T] | Awaitable[Mapping[Hashable, T]]],
        *,
        ttl_s: float = 0.0,
        wait_timeout_s: float | None = None,
    ) -> dict[Hashable, T]:
        ttl = _validate_non_negative_float(ttl_s, name="ttl_s")
        timeout = (
            self._wait_timeout_s
            if wait_timeout_s is None
            else _validate_positive_float(wait_timeout_s, name="wait_timeout_s")
        )
        ordered_keys = list(dict.fromkeys(keys))
        if not ordered_keys:
            return {}

        epoch, cached_ready, futures, owned, counted_waiter = self._prepare(
            ordered_keys,
            ttl_s=ttl,
        )
        owned_published = False
        try:
            ready: dict[Hashable, Any] = {
                key: self._clone(val) for key, val in cached_ready.items()
            }
            if owned:
                if inspect.iscoroutinefunction(fn):
                    raw_values = await fn(list(owned))
                else:
                    raw_values = await asyncio.to_thread(fn, list(owned))
                    if inspect.isawaitable(raw_values):
                        raw_values = await raw_values
                if not isinstance(raw_values, Mapping):
                    raise TypeError(
                        f"SharedWork.run_many_async fn must return a Mapping, got {type(raw_values).__name__}"
                    )
                resolved = {key: raw_values[key] for key in owned}
                isolated = self._publish_success(
                    epoch,
                    owned,
                    futures,
                    resolved,
                    ttl_s=ttl,
                )
                owned_published = True
                for key in owned:
                    ready[key] = self._clone(isolated[key])

            deadline = time.monotonic() + timeout
            owned_set = set(owned)
            for key, future in futures.items():
                if key in owned_set:
                    continue
                remaining = max(0.0, deadline - time.monotonic())
                try:
                    shared_value = await _await_concurrent_future(
                        future,
                        timeout_s=remaining,
                        group=self.group,
                    )
                except WorkBusyError:
                    with self._lock:
                        self._stats["timed_out"] += 1
                    raise
                ready[key] = self._clone(shared_value)

            return {key: ready[key] for key in ordered_keys}
        except BaseException as exc:
            if owned and not owned_published:
                self._publish_failure(owned, futures, exc)
            raise
        finally:
            if counted_waiter:
                self._release_waiter()


__all__ = [
    "SharedWork",
    "WorkBusyError",
]
