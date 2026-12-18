"""akshare 打到东财的 GET 必须经过共用限流，且只限当前线程。中证指数公司不进这把锁。"""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
import requests

from app.eastmoney.akshare_gate import install, reset_for_tests
from app.eastmoney.client import DEFAULT_MIN_INTERVAL, EastMoneyLimiter, min_interval


def test_eastmoney_gets_sleep_between_calls_and_other_hosts_do_not() -> None:
    sleeps: list[float] = []
    now = {"t": 0.0}
    limiter_urls: list[str] = []
    original_urls: list[str] = []

    def clock() -> float:
        return now["t"]

    def sleeper(seconds: float) -> None:
        sleeps.append(seconds)
        now["t"] += seconds

    def limited(url, **_kwargs):
        limiter_urls.append(url)
        return SimpleNamespace(
            status_code=200,
            url=url,
            content=b"{}",
            text="{}",
            headers={},
            encoding="utf-8",
        )

    def original(self, method, url, *args, **kwargs):
        original_urls.append(str(url))
        return SimpleNamespace(status_code=200, url=url, content=b"ok", text="ok", headers={})

    limiter = EastMoneyLimiter(
        min_interval_s=1.0,
        clock=clock,
        sleeper=sleeper,
        request=limited,
        jitter=lambda: 0.1,
    )
    saved = requests.sessions.Session.request
    requests.sessions.Session.request = original  # type: ignore[method-assign]
    reset_for_tests()
    try:
        install(limiter)
        session = requests.Session()
        first = session.get("https://datacenter-web.eastmoney.com/api/data/v1/get", timeout=5)
        second = session.get("https://data.eastmoney.com/hsgtcg/list.html", timeout=(3, 8))
        session.get(
            "https://www.csindex.com.cn/csindex-home/indexInfo/index-constituents",
            timeout=5,
        )
        assert first.status_code == 200
        assert second.status_code == 200
        assert sleeps == [pytest.approx(1.1)]
        assert limiter_urls == [
            "https://datacenter-web.eastmoney.com/api/data/v1/get",
            "https://data.eastmoney.com/hsgtcg/list.html",
        ]
        assert original_urls == [
            "https://www.csindex.com.cn/csindex-home/indexInfo/index-constituents",
        ]
    finally:
        reset_for_tests()
        requests.sessions.Session.request = saved  # type: ignore[method-assign]


def test_other_threads_are_not_rate_limited() -> None:
    sleeps: list[float] = []
    now = {"t": 0.0}
    limiter_urls: list[str] = []
    original_urls: list[str] = []

    def clock() -> float:
        return now["t"]

    def sleeper(seconds: float) -> None:
        sleeps.append(seconds)
        now["t"] += seconds

    def limited(url, **_kwargs):
        limiter_urls.append(url)
        return SimpleNamespace(status_code=200, url=url, content=b"{}", text="{}", headers={})

    def original(self, method, url, *args, **kwargs):
        original_urls.append(str(url))
        return SimpleNamespace(
            status_code=200,
            url=url,
            content=b"ok",
            text="ok",
            headers={},
            ok=True,
            marker="raw",
        )

    limiter = EastMoneyLimiter(
        min_interval_s=1.0,
        clock=clock,
        sleeper=sleeper,
        request=limited,
        jitter=lambda: 0.1,
    )
    saved = requests.sessions.Session.request
    requests.sessions.Session.request = original  # type: ignore[method-assign]
    reset_for_tests()
    other = "https://push2.eastmoney.com/api/qt/ulist.np/get"
    seen: dict = {}

    def worker() -> None:
        response = requests.Session().get(other, timeout=5)
        seen["marker"] = getattr(response, "marker", None)
        seen["ok"] = getattr(response, "ok", None)

    try:
        install(limiter)
        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(2)
        session = requests.Session()
        session.get("https://datacenter-web.eastmoney.com/api/data/v1/get", timeout=5)
        session.get("https://data.eastmoney.com/hsgtcg/list.html", timeout=5)
        assert seen["marker"] == "raw"
        assert seen["ok"] is True
        assert other in original_urls
        assert other not in limiter_urls
        assert sleeps == [pytest.approx(1.1)]
    finally:
        reset_for_tests()
        requests.sessions.Session.request = saved  # type: ignore[method-assign]


def test_default_timeout_applies_to_cni_csindex_and_eastmoney_only_on_this_thread() -> None:
    from app.selection_fields.timeouts import REQUEST_TIMEOUT

    limiter_timeouts: list = []
    original_timeouts: list[tuple[str, object]] = []

    def limited(url, **kwargs):
        limiter_timeouts.append(kwargs.get("timeout"))
        return SimpleNamespace(
            status_code=200,
            url=url,
            content=b"{}",
            text="{}",
            headers={},
            encoding="utf-8",
        )

    def original(self, method, url, *args, **kwargs):
        original_timeouts.append((str(url), kwargs.get("timeout")))
        return SimpleNamespace(status_code=200, url=url, content=b"ok", text="ok", headers={}, ok=True)

    limiter = EastMoneyLimiter(
        min_interval_s=1.0,
        clock=lambda: 0.0,
        sleeper=lambda _seconds: None,
        request=limited,
        jitter=lambda: 0.0,
    )
    saved = requests.sessions.Session.request
    requests.sessions.Session.request = original  # type: ignore[method-assign]
    reset_for_tests()
    other: dict = {}

    def worker() -> None:
        response = requests.Session().get("https://www.cnindex.com.cn/other")
        other["timeout"] = original_timeouts[-1][1]
        other["ok"] = getattr(response, "ok", None)

    try:
        install(limiter)
        session = requests.Session()
        session.get("https://www.cnindex.com.cn/sample-detail/download-history")
        session.get("https://oss-ch.csindex.com.cn/static/000300cons.xls")
        session.get("https://datacenter-web.eastmoney.com/api/data/v1/get")
        session.get("https://www.csindex.com.cn/explicit", timeout=5)
        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(2)
        assert original_timeouts[0] == (
            "https://www.cnindex.com.cn/sample-detail/download-history",
            REQUEST_TIMEOUT,
        )
        assert original_timeouts[1] == (
            "https://oss-ch.csindex.com.cn/static/000300cons.xls",
            REQUEST_TIMEOUT,
        )
        assert original_timeouts[2][0] == "https://www.csindex.com.cn/explicit"
        assert original_timeouts[2][1] == 5
        assert limiter_timeouts == [REQUEST_TIMEOUT]
        assert other["timeout"] is None
        assert other["ok"] is True
    finally:
        reset_for_tests()
        requests.sessions.Session.request = saved  # type: ignore[method-assign]


def test_default_interval_stays_one_second(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EASTMONEY_MIN_INTERVAL", raising=False)
    assert DEFAULT_MIN_INTERVAL == 1.0
    assert min_interval() == 1.0


def test_ths_pages_use_own_pacer_and_default_timeout() -> None:
    """同花顺分页走独立 pacer（不占东财 limiter 的锁），并补上缺省超时。"""
    from app.selection_fields.timeouts import REQUEST_TIMEOUT

    sleeps: list[float] = []
    now = {"t": 0.0}
    seen: list[tuple[str, object]] = []

    def clock() -> float:
        return now["t"]

    def sleeper(seconds: float) -> None:
        sleeps.append(seconds)
        now["t"] += seconds

    def limited(url, **kwargs):
        seen.append((url, kwargs.get("timeout")))
        return SimpleNamespace(
            status_code=200, url=url, content=b"{}", text="{}", headers={}, encoding="utf-8",
        )

    def original(self, method, url, *args, **kwargs):
        seen.append((str(url), kwargs.get("timeout")))
        return SimpleNamespace(status_code=200, url=url, content=b"ok", text="ok", headers={})

    limiter = EastMoneyLimiter(
        min_interval_s=1.0,
        clock=clock,
        sleeper=sleeper,
        request=limited,
        jitter=lambda: 0.0,
    )
    saved = requests.sessions.Session.request
    requests.sessions.Session.request = original  # type: ignore[method-assign]
    reset_for_tests()
    try:
        install(limiter)
        session = requests.Session()
        session.get("http://data.10jqka.com.cn/funds/ggzjl/field/zdf/order/desc/ajax/1/free/1/")
        session.get("http://data.10jqka.com.cn/funds/ggzjl/field/zdf/order/desc/ajax/2/free/1/")
        session.get("https://datacenter-web.eastmoney.com/api/data/v1/get", timeout=5)
        session.get("https://www.csindex.com.cn/csindex-home/indexInfo/index-constituents")
        # 只有同花顺自己的第二页等了 1 秒；东财第一次请求不受同花顺 _next 影响。
        assert sleeps == [pytest.approx(1.0)]
        assert seen[0][0].startswith("http://data.10jqka.com.cn/")
        assert seen[0][1] == REQUEST_TIMEOUT
        assert seen[1][1] == REQUEST_TIMEOUT
        assert seen[2][0].startswith("https://datacenter-web.eastmoney.com/")
        assert seen[2][1] == 5
        assert seen[3][0].startswith("https://www.csindex.com.cn/")
        # 缺省超时对 opt-in 线程的所有主机都补上；中证不占用间隔，所以没有第三次 sleep。
        assert seen[3][1] == REQUEST_TIMEOUT
    finally:
        reset_for_tests()
        requests.sessions.Session.request = saved  # type: ignore[method-assign]


def test_timeout_only_first_does_not_disable_concurrent_gated_limiter(monkeypatch) -> None:
    """先进入的 timeout_only 线程不得把全局 limiter / 同花顺 pacer 置空。

    旧实现里 ``_depth`` 1→2 的第二个线程跳过初始化，导致并发 gated 线程的
    东财限流与同花顺翻页间隔全部失效。
    """
    from app.eastmoney import akshare_gate
    from app.selection_fields.timeouts import REQUEST_TIMEOUT

    sleeps: list[float] = []
    limited_urls: list[str] = []
    original_urls: list[tuple[str, object]] = []
    clock = {"t": 0.0}

    def sleeper(seconds: float) -> None:
        sleeps.append(seconds)
        clock["t"] += seconds

    def limited(url, **_kwargs):
        limited_urls.append(url)
        return SimpleNamespace(
            status_code=200, url=url, content=b"{}", text="{}", headers={}, encoding="utf-8",
        )

    def original(self, method, url, *args, **kwargs):
        original_urls.append((str(url), kwargs.get("timeout")))
        return SimpleNamespace(status_code=200, url=url, content=b"ok", text="ok", headers={})

    limiter = EastMoneyLimiter(
        min_interval_s=1.0,
        clock=lambda: clock["t"],
        sleeper=sleeper,
        request=limited,
        jitter=lambda: 0.0,
    )
    get_limiter_calls = {"n": 0}

    def fake_get_limiter():
        get_limiter_calls["n"] += 1
        return limiter

    monkeypatch.setattr(akshare_gate, "get_limiter", fake_get_limiter)
    saved = requests.sessions.Session.request
    requests.sessions.Session.request = original  # type: ignore[method-assign]
    reset_for_tests()
    a_installed = threading.Event()
    b_done = threading.Event()
    failures: list[BaseException] = []

    def thread_a() -> None:
        try:
            akshare_gate.install(timeout_only=True)
            a_installed.set()
            assert b_done.wait(5)
            requests.Session().get("https://datacenter-web.eastmoney.com/api/data/v1/get")
            requests.Session().get("http://data.10jqka.com.cn/funds/ggzjl/1/")
        except BaseException as exc:  # noqa: BLE001
            failures.append(exc)
        finally:
            akshare_gate.uninstall()

    def thread_b() -> None:
        try:
            assert a_installed.wait(5)
            akshare_gate.install(akshare_gate.get_limiter())
            try:
                session = requests.Session()
                session.get("http://data.10jqka.com.cn/funds/ggzjl/1/", timeout=5)
                session.get("http://data.10jqka.com.cn/funds/ggzjl/2/", timeout=5)
                session.get("https://datacenter-web.eastmoney.com/api/data/v1/get", timeout=5)
            finally:
                akshare_gate.uninstall()
        except BaseException as exc:  # noqa: BLE001
            failures.append(exc)
        finally:
            b_done.set()

    a = threading.Thread(target=thread_a)
    b = threading.Thread(target=thread_b)
    try:
        a.start()
        assert a_installed.wait(2)
        b.start()
        a.join(10)
        b.join(10)
        assert not a.is_alive() and not b.is_alive()
        assert failures == []
        # 线程 A 的 timeout_only 安装不查 get_limiter；只有线程 B 显式查一次
        assert get_limiter_calls["n"] == 1
        # 线程 B 仍走同花顺独立 pacer（第二页等 1 秒）与东财共用 limiter
        assert sleeps == [pytest.approx(1.0)]
        assert limited_urls == ["https://datacenter-web.eastmoney.com/api/data/v1/get"]
        # 线程 A 的请求只补缺省超时，不进东财限流
        assert (
            "http://data.10jqka.com.cn/funds/ggzjl/1/",
            REQUEST_TIMEOUT,
        ) in original_urls
        assert (
            "https://datacenter-web.eastmoney.com/api/data/v1/get",
            REQUEST_TIMEOUT,
        ) in original_urls
    finally:
        a_installed.set()
        b_done.set()
        a.join(5)
        b.join(5)
        reset_for_tests()
        requests.sessions.Session.request = saved  # type: ignore[method-assign]
