"""市场总览聚合缓存 — 共享状态、锁与读写/失效入口。

``app.api.overview`` 保留同名再导出; services 层直接使用本模块, 不再反向 import API。
"""
from __future__ import annotations

import threading
import time
from typing import Any

_CACHE_TTL = 5.0
_cache: dict[str, Any] | None = None
_cache_key: str | None = None
_cache_ts: float = 0.0
# 缓存跨线程读写锁: market_overview 在 FastAPI 线程池读, invalidate 在数据刷新线程清,
# 无锁会读到撕裂/过期状态。用模块级 Lock 守护 check-then-set 与 clear。
_cache_lock = threading.Lock()


def invalidate_overview_cache() -> None:
    """清空总览聚合结果缓存。

    清除数据后调用, 避免看板在 TTL 窗口内继续返回旧的聚合结果。
    """
    global _cache, _cache_key, _cache_ts
    with _cache_lock:
        _cache = None
        _cache_key = None
        _cache_ts = 0.0


def read_overview_cache(cache_key: str, *, now: float | None = None) -> dict[str, Any] | None:
    """读总览缓存命中项；未命中/过期/键不匹配返回 None。"""
    current = time.time() if now is None else now
    with _cache_lock:
        if (
            _cache is not None
            and _cache_key == cache_key
            and (current - _cache_ts) < _CACHE_TTL
        ):
            return _cache
    return None


def write_overview_cache(
    cache_key: str,
    data: dict[str, Any],
    *,
    now: float | None = None,
) -> None:
    """写总览缓存；装配在锁外完成, 写回时短暂持锁。"""
    global _cache, _cache_key, _cache_ts
    current = time.time() if now is None else now
    with _cache_lock:
        _cache = data
        _cache_key = cache_key
        _cache_ts = current
