"""内容寻址因子物化缓存（纯 MIT 净室实现 · 0.0 精度漂移）。

核心契约：
1. 缓存键完整涵盖：因子定义（``factor_id`` / ``formula_text`` / ``version`` / 参数）
   + 输入面板或矩阵的确定性内容指纹（自动纳入 ``symbol``、``date``/``datetime``、
   ``raw_close``、``adj_factor`` 及全部依赖列，行序/日期区间/标的集合/NaN 掩码任一变化均自然失效）；
2. 进程内 LRU 同时受条目数上限（``max_entries``）与字节数上限（``max_bytes``）双约束，线程安全；
   可选支持 L2 磁盘 Parquet 缓存（原子临时文件替换，fail-open，目录可整删）；
3. 命中返回防篡改副本（Polars ``Series.clone()`` / NumPy 只读视图），绝不发生调用方污染缓存；
4. 命中结果与冷算结果在数值列与 NaN/null 掩码上保持 0.0 漂移。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import shutil
import threading
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

logger = logging.getLogger(__name__)

_DEFAULT_MIN_ROWS = 50_000
_DEFAULT_MAX_ENTRIES = 256
_DEFAULT_MAX_BYTES = 256 * 1024 * 1024
_DEFAULT_DISK_MAX_FILES = 1000
_DISK_SUBDIR = Path("cache") / "factor_columns"

# 只要面板/矩阵存在这些上下文列，即使调用方未显式列入 dependency_columns，
# 也自动纳入指纹，杜绝换日期区间/换标的/换 raw_close/换复权因子后的脏命中。
_AUTO_CONTEXT_COLUMNS = ("symbol", "date", "datetime", "raw_close", "adj_factor")


def _validate_non_negative_int(value: Any, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be an integer >= 0, got {value!r}")
    return int(value)


def _validate_positive_int(value: Any, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be an integer >= 1, got {value!r}")
    return int(value)


def _canonicalize_param(value: Any) -> Any:
    if isinstance(value, np.generic):
        value = value.item()
    if value is None:
        return ["none"]
    if isinstance(value, bool):
        return ["bool", value]
    if isinstance(value, int):
        return ["int", value]
    if isinstance(value, float):
        if math.isnan(value):
            return ["float", "nan"]
        if math.isinf(value):
            return ["float", "+inf" if value > 0 else "-inf"]
        # 区分 +0.0 与 -0.0
        sign = "-0.0" if value == 0.0 and math.copysign(1.0, value) < 0 else repr(value)
        return ["float", sign]
    if isinstance(value, (date, datetime)):
        return [type(value).__name__, value.isoformat()]
    if isinstance(value, str):
        return ["str", value]
    if isinstance(value, bytes):
        return ["bytes", value.hex()]
    if isinstance(value, Mapping):
        return [
            "map",
            [
                [str(k), _canonicalize_param(v)]
                for k, v in sorted(value.items(), key=lambda pair: str(pair[0]))
            ],
        ]
    if isinstance(value, (list, tuple)):
        return [type(value).__name__, [_canonicalize_param(item) for item in value]]
    if isinstance(value, (set, frozenset)):
        items = [_canonicalize_param(item) for item in value]
        items.sort(key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":")))
        return ["set", items]
    return [type(value).__qualname__, repr(value)]


def _serialize_params(params: Mapping[str, Any] | None) -> str:
    if not params:
        return "{}"
    return json.dumps(
        _canonicalize_param(dict(params)),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def _series_digest(
    series: pl.Series,
    column: str,
) -> str:
    """计算单列确定性内容指纹（列名 + dtype + 行数 + null/NaN 掩码 + 行序敏感哈希）。"""
    digest = hashlib.sha256()
    digest.update(column.encode("utf-8"))
    digest.update(b"|")
    digest.update(str(series.dtype).encode("utf-8"))
    digest.update(f"|rows={series.len()}|nulls={series.null_count()}|".encode())

    if series.len() > 0:
        if series.dtype.is_float():
            nan_mask = series.is_nan().fill_null(False)
            digest.update(f"nans={int(nan_mask.sum())}|".encode())
            digest.update(nan_mask.to_numpy().tobytes())
        if series.null_count() > 0:
            digest.update(series.is_null().to_numpy().tobytes())
        digest.update(
            series.hash(seed=0, seed_1=0, seed_2=0, seed_3=0).to_numpy().tobytes()
        )
    return digest.hexdigest()


def _column_digest(
    frame: pl.DataFrame,
    column: str,
    *,
    digest_memo: dict[str, str] | None = None,
) -> str:
    if digest_memo is not None and column in digest_memo:
        return digest_memo[column]
    value = _series_digest(frame.get_column(column), column)
    if digest_memo is not None:
        digest_memo[column] = value
    return value


def _ndarray_digest(array: np.ndarray, name: str) -> str:
    arr = np.asarray(array)
    digest = hashlib.sha256()
    digest.update(name.encode())
    digest.update(f"|{arr.dtype.str}|{arr.shape}|".encode())
    if arr.dtype.hasobject:
        payload = json.dumps(
            [_canonicalize_param(item) for item in arr.flat],
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        digest.update(b"obj|")
        digest.update(payload.encode())
        return digest.hexdigest()
    contiguous = arr if arr.flags.c_contiguous else np.ascontiguousarray(arr)
    digest.update(contiguous.view(np.uint8).tobytes())
    return digest.hexdigest()


@dataclass
class _CacheEntry:
    value: pl.Series | np.ndarray
    nbytes: int
    kind: str  # "series" | "ndarray"


def _store_isolated(value: pl.Series | np.ndarray) -> tuple[pl.Series | np.ndarray, int, str]:
    if isinstance(value, pl.Series):
        cloned = value.clone()
        nbytes = max(1, int(cloned.estimated_size()))
        return cloned, nbytes, "series"
    if isinstance(value, np.ndarray):
        private = np.array(value, copy=True)
        private.flags.writeable = False
        nbytes = max(1, int(private.nbytes))
        return private, nbytes, "ndarray"
    raise TypeError(f"unsupported cached factor value type: {type(value).__name__}")


def _checkout_isolated(entry: _CacheEntry) -> pl.Series | np.ndarray:
    if entry.kind == "series":
        assert isinstance(entry.value, pl.Series)
        return entry.value.clone()
    assert isinstance(entry.value, np.ndarray)
    view = entry.value.view()
    view.flags.writeable = False
    return view


class FactorMaterializeCache:
    """线程安全的两层因子物化缓存（L1 内存 LRU + 可选 L2 磁盘 Parquet）。"""

    def __init__(
        self,
        *,
        max_entries: int = _DEFAULT_MAX_ENTRIES,
        max_bytes: int = _DEFAULT_MAX_BYTES,
        min_rows: int = _DEFAULT_MIN_ROWS,
        disk_enabled: bool = False,
        disk_dir: Path | None = None,
        disk_max_files: int = _DEFAULT_DISK_MAX_FILES,
    ) -> None:
        self._max_entries = _validate_positive_int(max_entries, name="max_entries")
        self._max_bytes = _validate_positive_int(max_bytes, name="max_bytes")
        self._min_rows = _validate_non_negative_int(min_rows, name="min_rows")
        self._disk_enabled = bool(disk_enabled)
        self._disk_dir = Path(disk_dir) if disk_dir is not None else None
        self._disk_max_files = _validate_non_negative_int(disk_max_files, name="disk_max_files")

        self._lock = threading.Lock()
        self._lru: OrderedDict[str, _CacheEntry] = OrderedDict()
        self._lru_bytes = 0
        self._stats = {
            "lru_hit": 0,
            "disk_hit": 0,
            "miss": 0,
            "store": 0,
            "evictions": 0,
            "skipped_oversize": 0,
            "bypass_small": 0,
            "error": 0,
        }

    @property
    def min_rows(self) -> int:
        return self._min_rows

    @property
    def max_entries(self) -> int:
        return self._max_entries

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    def _resolved_disk_root(self) -> Path | None:
        if not self._disk_enabled:
            return None
        if self._disk_dir is not None:
            return self._disk_dir
        from app.config import settings

        return Path(settings.data_dir) / _DISK_SUBDIR

    def _disk_path(self, key: str) -> Path | None:
        root = self._resolved_disk_root()
        if root is None:
            return None
        return root / f"{key}.parquet"

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                **self._stats,
                "entries": len(self._lru),
                "bytes": self._lru_bytes,
            }

    def invalidate(self, *, disk: bool = False) -> None:
        with self._lock:
            self._lru.clear()
            self._lru_bytes = 0
            for key in self._stats:
                self._stats[key] = 0
        if disk:
            root = self._resolved_disk_root()
            if root is not None and root.exists():
                shutil.rmtree(root, ignore_errors=True)

    def cache_key(
        self,
        factor_id: str,
        formula_text: str,
        version: int,
        frame: pl.DataFrame,
        dependency_columns: Iterable[str],
        *,
        params: Mapping[str, Any] | None = None,
        digest_memo: dict[str, str] | None = None,
    ) -> str | None:
        """为 Polars 面板生成确定性缓存键；小帧或缺依赖列返回 ``None``。"""
        if frame.height < self._min_rows:
            with self._lock:
                self._stats["bypass_small"] += 1
            return None

        frame_cols = set(frame.columns)
        dep_cols = sorted({str(col) for col in dependency_columns})
        for col in dep_cols:
            if col not in frame_cols:
                return None

        context_cols = [col for col in _AUTO_CONTEXT_COLUMNS if col in frame_cols]
        all_cols = sorted(set(dep_cols) | set(context_cols))
        col_digests = [
            f"{col}={_column_digest(frame, col, digest_memo=digest_memo)}"
            for col in all_cols
        ]

        digest = hashlib.sha256()
        digest.update(
            (
                f"frame|id={factor_id}|v={int(version)}|formula={formula_text}|"
                f"params={_serialize_params(params)}|rows={frame.height}|"
                f"ctx={','.join(context_cols)}|"
            ).encode()
        )
        digest.update(";".join(col_digests).encode("utf-8"))
        return digest.hexdigest()

    def matrix_cache_key(
        self,
        factor_id: str,
        formula_text: str,
        version: int,
        *,
        timestamps: np.ndarray | Iterable[Any],
        symbols: Iterable[str],
        arrays: Mapping[str, np.ndarray],
        params: Mapping[str, Any] | None = None,
        min_elements: int | None = None,
    ) -> str | None:
        """为矩阵输入生成确定性缓存键（涵盖时间戳、标的、raw_close/adj_factor 及全部依赖矩阵）。"""
        ts_arr = np.asarray(list(timestamps) if not isinstance(timestamps, np.ndarray) else timestamps)
        sym_tuple = tuple(str(s) for s in symbols)
        total_cells = int(ts_arr.size) * len(sym_tuple)
        threshold = self._min_rows if min_elements is None else _validate_non_negative_int(
            min_elements, name="min_elements"
        )
        if total_cells < threshold:
            with self._lock:
                self._stats["bypass_small"] += 1
            return None

        digest = hashlib.sha256()
        digest.update(
            (
                f"matrix|id={factor_id}|v={int(version)}|formula={formula_text}|"
                f"params={_serialize_params(params)}|shape=({ts_arr.size},{len(sym_tuple)})|"
            ).encode()
        )
        digest.update(json.dumps(sym_tuple, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        digest.update(b"|ts=")
        digest.update(_ndarray_digest(ts_arr, "timestamps").encode("utf-8"))
        for name in sorted(arrays):
            digest.update(b"|")
            digest.update(_ndarray_digest(arrays[name], str(name)).encode("utf-8"))
        return digest.hexdigest()

    def get_cached(
        self,
        key: str,
        *,
        expected_rows: int | None = None,
        expected_shape: tuple[int, ...] | None = None,
    ) -> pl.Series | np.ndarray | None:
        """读取缓存结果（L1 命中直接返回隔离副本；Series 未命中时可回查 L2 磁盘并晋升）。"""
        with self._lock:
            entry = self._lru.get(key)
            if entry is not None:
                valid = True
                if entry.kind == "series":
                    assert isinstance(entry.value, pl.Series)
                    if expected_rows is not None and entry.value.len() != expected_rows:
                        valid = False
                else:
                    assert isinstance(entry.value, np.ndarray)
                    if expected_shape is not None and entry.value.shape != expected_shape:
                        valid = False
                if valid:
                    self._lru.move_to_end(key)
                    self._stats["lru_hit"] += 1
                    return _checkout_isolated(entry)
                evicted = self._lru.pop(key)
                self._lru_bytes = max(0, self._lru_bytes - evicted.nbytes)

        # L2 磁盘缓存仅针对 Polars Series（按 expected_rows 校验）
        disk_path = self._disk_path(key) if expected_shape is None else None
        if disk_path is None or not disk_path.exists():
            with self._lock:
                self._stats["miss"] += 1
            return None

        try:
            series = pl.read_parquet(disk_path, glob=False).to_series(0)
            if expected_rows is not None and series.len() != expected_rows:
                raise ValueError(f"cached series rows mismatch: {series.len()} != {expected_rows}")
        except Exception as exc:  # noqa: BLE001 — 损坏磁盘缓存自动清除并回退冷算
            with self._lock:
                self._stats["error"] += 1
                self._stats["miss"] += 1
            logger.debug("factor cache disk read failed %s: %s", key[:12], exc)
            with contextlib.suppress(OSError):
                disk_path.unlink(missing_ok=True)
            return None

        with self._lock:
            self._stats["disk_hit"] += 1
        self._store_lru(key, series)
        return series.clone()

    def _store_lru(self, key: str, value: pl.Series | np.ndarray) -> None:
        stored, nbytes, kind = _store_isolated(value)
        if nbytes > self._max_bytes:
            with self._lock:
                self._stats["skipped_oversize"] += 1
            return

        with self._lock:
            previous = self._lru.pop(key, None)
            if previous is not None:
                self._lru_bytes = max(0, self._lru_bytes - previous.nbytes)
            while self._lru and (
                len(self._lru) >= self._max_entries
                or self._lru_bytes + nbytes > self._max_bytes
            ):
                _, evicted = self._lru.popitem(last=False)
                self._lru_bytes = max(0, self._lru_bytes - evicted.nbytes)
                self._stats["evictions"] += 1
            self._lru[key] = _CacheEntry(value=stored, nbytes=nbytes, kind=kind)
            self._lru_bytes += nbytes
            self._stats["store"] += 1

    def put_cached(self, key: str, value: pl.Series | np.ndarray) -> None:
        """写入缓存（超限条目跳过不驱逐全表，磁盘写入原子替换且 fail-open）。"""
        self._store_lru(key, value)
        if not isinstance(value, pl.Series):
            return
        disk_path = self._disk_path(key)
        if disk_path is None or self._disk_max_files <= 0:
            return
        try:
            root = disk_path.parent
            root.mkdir(parents=True, exist_ok=True)
            if not disk_path.exists():
                existing_count = sum(1 for _ in root.glob("*.parquet"))
                if existing_count >= self._disk_max_files:
                    return
            tmp = root / f".{key}.{uuid.uuid4().hex}.tmp"
            try:
                value.to_frame().write_parquet(tmp)
                os.replace(tmp, disk_path)
            except BaseException:
                with contextlib.suppress(OSError):
                    tmp.unlink(missing_ok=True)
                raise
        except OSError as exc:
            with self._lock:
                self._stats["error"] += 1
            logger.debug("factor cache disk write failed %s: %s", key[:12], exc)

    def get_or_compute(
        self,
        key: str | None,
        compute: Callable[[], pl.Series | np.ndarray],
        *,
        expected_rows: int | None = None,
        expected_shape: tuple[int, ...] | None = None,
    ) -> pl.Series | np.ndarray:
        """命中返回防篡改副本，未命中执行 ``compute()`` 后回填缓存并返回隔离副本。"""
        if key is None:
            return compute()
        hit = self.get_cached(
            key,
            expected_rows=expected_rows,
            expected_shape=expected_shape,
        )
        if hit is not None:
            return hit
        computed = compute()
        self.put_cached(key, computed)
        if isinstance(computed, pl.Series):
            return computed.clone()
        if isinstance(computed, np.ndarray):
            view = np.array(computed, copy=True)
            view.flags.writeable = False
            return view
        return computed


_DEFAULT_CACHE_LOCK = threading.Lock()
_DEFAULT_CACHE: FactorMaterializeCache | None = None


def get_default_cache() -> FactorMaterializeCache:
    global _DEFAULT_CACHE
    with _DEFAULT_CACHE_LOCK:
        if _DEFAULT_CACHE is None:
            from app.config import settings

            _DEFAULT_CACHE = FactorMaterializeCache(
                max_entries=int(settings.factor_materialize_cache_max_entries),
                max_bytes=int(settings.factor_materialize_cache_max_mb) * 1024 * 1024,
                min_rows=int(settings.factor_materialize_cache_min_rows),
                disk_enabled=bool(settings.factor_materialize_cache_disk_enabled),
            )
        return _DEFAULT_CACHE


def reset_default_cache(
    *,
    max_entries: int | None = None,
    max_bytes: int | None = None,
    min_rows: int | None = None,
    disk_enabled: bool | None = None,
    disk_dir: Path | None = None,
) -> FactorMaterializeCache:
    global _DEFAULT_CACHE
    from app.config import settings

    cache = FactorMaterializeCache(
        max_entries=(
            int(settings.factor_materialize_cache_max_entries)
            if max_entries is None
            else max_entries
        ),
        max_bytes=(
            int(settings.factor_materialize_cache_max_mb) * 1024 * 1024
            if max_bytes is None
            else max_bytes
        ),
        min_rows=(
            int(settings.factor_materialize_cache_min_rows)
            if min_rows is None
            else min_rows
        ),
        disk_enabled=(
            bool(settings.factor_materialize_cache_disk_enabled)
            if disk_enabled is None
            else disk_enabled
        ),
        disk_dir=disk_dir,
    )
    with _DEFAULT_CACHE_LOCK:
        _DEFAULT_CACHE = cache
    return cache


def stats() -> dict[str, int]:
    return get_default_cache().stats()


def invalidate(*, disk: bool = False) -> None:
    get_default_cache().invalidate(disk=disk)


def cache_key(
    factor_id: str,
    formula_text: str,
    version: int,
    frame: pl.DataFrame,
    dependency_columns: Iterable[str],
    *,
    params: Mapping[str, Any] | None = None,
    digest_memo: dict[str, str] | None = None,
) -> str | None:
    return get_default_cache().cache_key(
        factor_id,
        formula_text,
        version,
        frame,
        dependency_columns,
        params=params,
        digest_memo=digest_memo,
    )


def matrix_cache_key(
    factor_id: str,
    formula_text: str,
    version: int,
    *,
    timestamps: np.ndarray | Iterable[Any],
    symbols: Iterable[str],
    arrays: Mapping[str, np.ndarray],
    params: Mapping[str, Any] | None = None,
    min_elements: int | None = None,
) -> str | None:
    return get_default_cache().matrix_cache_key(
        factor_id,
        formula_text,
        version,
        timestamps=timestamps,
        symbols=symbols,
        arrays=arrays,
        params=params,
        min_elements=min_elements,
    )


def get_cached(
    key: str,
    expected_rows: int | None = None,
    *,
    expected_shape: tuple[int, ...] | None = None,
) -> pl.Series | np.ndarray | None:
    return get_default_cache().get_cached(
        key,
        expected_rows=expected_rows,
        expected_shape=expected_shape,
    )


def put_cached(key: str, value: pl.Series | np.ndarray) -> None:
    get_default_cache().put_cached(key, value)


__all__ = [
    "FactorMaterializeCache",
    "cache_key",
    "get_cached",
    "get_default_cache",
    "invalidate",
    "matrix_cache_key",
    "put_cached",
    "reset_default_cache",
    "stats",
]
