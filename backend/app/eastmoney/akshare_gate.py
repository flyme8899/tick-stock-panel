"""把 akshare 里打到东财的 HTTP 收进共用限流。

akshare 自己用 ``requests``。补丁挂在 ``Session.request`` 上，但只对
调用 ``call_akshare`` / ``install`` 的那个线程生效：主机是
``eastmoney.com`` 的 GET 改走 ``EastMoneyLimiter``，其它主机仍走原来的
requests。这个线程没有自带超时时，补上连接和读取超时。资金流、研报等
其它线程即使撞上补丁，也拿原来的响应，不进这把锁，也不被改超时。

``install(..., timeout_only=True)`` 只补缺省超时，不经过东财限流，也不占用
同花顺间隔（给两融 / ETF 份额 / 龙虎榜 / 北向这些非翻页接口用）。
同花顺分页（``10jqka.com.cn``）用自己的 pacer，和东财共用限流各拿一把锁，
东财某次请求卡住时不会把同花顺翻页也堵在同一个锁上。
"""
from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

from app.eastmoney.client import EastMoneyLimiter, _host_allowed, get_limiter
from app.selection_fields.timeouts import REQUEST_TIMEOUT

# 同花顺资金流分页。opt-in 线程里这些 GET 走独立的同花顺 pacer，再走原来的 requests。
_PACED_SUFFIXES = ("10jqka.com.cn",)

_lock = threading.Lock()
_local = threading.local()
_depth = 0
_original: Callable[..., Any] | None = None
_limiter: EastMoneyLimiter | None = None
_ths_pacer: _ThsPacer | None = None


class AkshareStoppedError(Exception):
    """调用方按 stop 回调要求退出（deadline / cancel）。

    ``stop_requested`` 让 ``call_with_retry`` 直接抛出，不计入熔断失败。
    """

    stop_requested = True


class _ThsPacer:
    """同花顺翻页自己的间隔锁。与 ``EastMoneyLimiter._lock`` 完全分开。"""

    def __init__(
        self,
        *,
        min_interval_s: float,
        clock: Callable[[], float],
        sleeper: Callable[[float], None],
        jitter: Callable[[], float],
    ) -> None:
        self._min_interval_s = min_interval_s
        self._clock = clock
        self._sleep = sleeper
        self._jitter = jitter
        self._lock = threading.Lock()
        self._next = 0.0

    def pace(self) -> None:
        with self._lock:
            now = self._clock()
            wait = self._next - now
            if wait > 0:
                self._sleep(wait)
            self._next = self._clock() + self._min_interval_s + max(0.0, self._jitter())


def _thread_depth() -> int:
    return int(getattr(_local, "depth", 0) or 0)


def _set_thread_depth(value: int) -> None:
    _local.depth = value


def _push_mode(timeout_only: bool, stop: Callable[[], bool] | None) -> None:
    stack = getattr(_local, "mode_stack", None)
    if stack is None:
        stack = []
        _local.mode_stack = stack
    stack.append((bool(timeout_only), stop))


def _pop_mode() -> None:
    stack = getattr(_local, "mode_stack", None)
    if stack:
        stack.pop()


def _current_mode() -> tuple[bool, Callable[[], bool] | None]:
    stack = getattr(_local, "mode_stack", None)
    if stack:
        return stack[-1]
    return False, None


def _stop_requested() -> bool:
    _timeout_only, stop = _current_mode()
    return stop is not None and bool(stop())


class _Response:
    """httpx 响应上 akshare 会用到的那几个属性。"""

    def __init__(self, raw: Any) -> None:
        self.status_code = int(getattr(raw, "status_code", 200) or 200)
        self.url = str(getattr(raw, "url", "") or "")
        self.headers = getattr(raw, "headers", {}) or {}
        self.encoding = getattr(raw, "encoding", None) or "utf-8"
        self._raw = raw
        content = getattr(raw, "content", b"")
        if isinstance(content, str):
            content = content.encode(self.encoding, errors="replace")
        self._content = content or b""

    @property
    def content(self) -> bytes:
        return self._content

    @property
    def text(self) -> str:
        raw_text = getattr(self._raw, "text", None)
        if isinstance(raw_text, str):
            return raw_text
        return self._content.decode(self.encoding or "utf-8", errors="replace")

    @property
    def apparent_encoding(self) -> str:
        return self.encoding or "utf-8"

    def json(self, **_kwargs: Any) -> Any:
        reader = getattr(self._raw, "json", None)
        if callable(reader):
            return reader()
        import json

        return json.loads(self.text)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"eastmoney HTTP {self.status_code}")


def _paced_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == suffix or host.endswith("." + suffix) for suffix in _PACED_SUFFIXES)


def _patched(self: Any, method: str, url: str, *args: Any, **kwargs: Any) -> Any:
    opted_in = _thread_depth() > 0
    original = _original
    if not opted_in:
        if original is None:
            raise RuntimeError("东财 akshare 补丁没有原请求")
        return original(self, method, url, *args, **kwargs)
    if _stop_requested():
        raise AkshareStoppedError("调用方已请求停止")
    if kwargs.get("timeout") is None:
        kwargs["timeout"] = REQUEST_TIMEOUT
    timeout_only, _stop = _current_mode()
    limiter = _limiter
    if (
        not timeout_only
        and limiter is not None
        and str(method).upper() == "GET"
        and _paced_host(str(url))
    ):
        pacer = _ths_pacer
        if pacer is not None:
            if _stop_requested():
                raise AkshareStoppedError("调用方已请求停止")
            pacer.pace()
            if _stop_requested():
                raise AkshareStoppedError("调用方已请求停止")
    if (
        not timeout_only
        and limiter is not None
        and str(method).upper() == "GET"
        and _host_allowed(str(url))
    ):
        if _stop_requested():
            raise AkshareStoppedError("调用方已请求停止")
        response = limiter.get(
            str(url),
            params=kwargs.get("params"),
            headers=kwargs.get("headers"),
            timeout=kwargs.get("timeout"),
        )
        return _Response(response)
    if original is None:
        raise RuntimeError("东财 akshare 补丁没有原请求")
    return original(self, method, url, *args, **kwargs)


def _make_ths_pacer(limiter: EastMoneyLimiter) -> _ThsPacer:
    return _ThsPacer(
        min_interval_s=limiter.min_interval_s,
        clock=limiter._clock,
        sleeper=limiter._sleep,
        jitter=limiter._jitter,
    )


def install(
    limiter: EastMoneyLimiter | None = None,
    *,
    timeout_only: bool = False,
    stop: Callable[[], bool] | None = None,
) -> None:
    """套上补丁，并且只把当前线程放进限流。其它线程仍走原来的请求。

    ``timeout_only=True`` 只补缺省请求超时，不走东财限流、不占同花顺间隔。
    ``stop`` 返回真时，下一次请求前抛 ``AkshareStopped``，让翻页尽早退出。
    """
    global _depth, _original, _limiter, _ths_pacer
    import requests

    with _lock:
        if _depth == 0:
            _original = requests.sessions.Session.request
            requests.sessions.Session.request = _patched  # type: ignore[method-assign]
        # ``timeout_only`` 只影响当前线程的模式栈，不碰共享限流器。晚到的 gated
        # 线程即使遇到 ``_depth > 0`` 也必须把共用 limiter / 同花顺 pacer 建起来，
        # 否则先进入的 timeout_only 线程会让并发线程的限流全部失效。
        if not timeout_only and _limiter is None:
            resolved = limiter or get_limiter()
            if resolved is not None:
                _limiter = resolved
                _ths_pacer = _make_ths_pacer(resolved)
        _depth += 1
    _set_thread_depth(_thread_depth() + 1)
    _push_mode(timeout_only, stop)


def uninstall() -> None:
    """当前线程退出限流。最后一个线程退出时才把 ``Session.request`` 还原。"""
    global _depth, _original, _limiter, _ths_pacer
    import requests

    depth = _thread_depth()
    if depth <= 0:
        return
    _set_thread_depth(depth - 1)
    _pop_mode()
    with _lock:
        _depth = max(0, _depth - 1)
        if _depth == 0 and _original is not None:
            requests.sessions.Session.request = _original  # type: ignore[method-assign]
            _original = None
            _limiter = None
            _ths_pacer = None


def reset_for_tests() -> None:
    global _depth, _original, _limiter, _ths_pacer
    import requests

    with _lock:
        if _original is not None:
            requests.sessions.Session.request = _original  # type: ignore[method-assign]
        _depth = 0
        _original = None
        _limiter = None
        _ths_pacer = None
    _set_thread_depth(0)
    _local.mode_stack = []


def call_akshare(
    name: str, /, *, stop: Callable[[], bool] | None = None, **kwargs: Any,
) -> Any:
    """调用允许的 akshare 函数。东财 GET 会经过共用限流。"""
    import akshare as ak

    fn = getattr(ak, name)
    install(get_limiter(), stop=stop)
    try:
        return fn(**kwargs)
    finally:
        uninstall()


def call_akshare_timeout_only(
    name: str, /, *, stop: Callable[[], bool] | None = None, **kwargs: Any,
) -> Any:
    """只补响应超时的 akshare 调用。不进东财限流，也不占用同花顺间隔。"""
    import akshare as ak

    fn = getattr(ak, name)
    install(timeout_only=True, stop=stop)
    try:
        return fn(**kwargs)
    finally:
        uninstall()
