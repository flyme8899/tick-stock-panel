"""Matrix structures, builders, NumPy features, and matrix-strategy contract."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import threading
import time
import uuid
import weakref
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, datetime
from datetime import time as dt_time
from pathlib import Path
from types import MappingProxyType
from typing import Any, NamedTuple, Protocol, runtime_checkable

import numpy as np
import polars as pl
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as pads
import pyarrow.parquet as pq

from app.backtest.liquidity import release_one_price_boards
from app.backtest.minute_trigger import build_minute_exit_reference
from app.backtest.numba_runtime import run_numba_parallel
from app.market_time import CN_TZ, cn_now
from app.services.memory_budget import estimate_matrix_bytes, reserve_memory
from app.services.shared_work import SharedWork
from app.price_limits import (
    LEGACY_MAIN_BOARD_ST_LIMIT,
    MAIN_BOARD_LIMIT,
    MAIN_BOARD_ST_LIMIT_CHANGE_DATE,
    numpy_limit_pct_vectors,
    numpy_limit_price,
    write_numpy_price_limit_matrix,
)
from app.services.st_history_sync import (
    build_st_matrix,
    listing_dates_for_symbols,
    load_st_history,
    st_history_fingerprint,
    trading_day_counts,
)
from app.strategy.scoring import SCORING_DIRECTION_LOW

try:
    from numba import njit, prange
except ImportError:
    def njit(*args, **kwargs):
        if len(args) == 1 and callable(args[0]) and not kwargs:
            return args[0]

        def decorator(func):
            return func

        return decorator

    prange = range

_MATRIX_CACHE_VERSION = 1
# 6: total_shares 从「当前股本广播」改为按交易日的股本矩阵。
# 7: price_limit_pct / ST 过滤按 st_history 区间, 不再把当前名称套到每一天。
# 8: 历史总股本严格按公告日 (缺 announce_date 的行不再回退 period_end), 旧缓存作废。
# 9: 按分区解析 raw_close 统一 schema 并持久化 allow_close_fallback 与 raw_close_synthesized 元信息。
_DIRECT_MATRIX_LOADER_VERSION = 9
_MATRIX_AXIS_INDEX_VERSION = 1
_ARROW_BATCH_SIZE = 131_072
_SCORE_ASSET_CHUNK_SIZE = 256
_ROLLING_MATERIALIZED_WINDOW_BUDGET_BYTES = 32 * 1024 * 1024
_MATRIX_DISK_CACHE_DEFAULT_MAX_BYTES = 512 * 1024 * 1024
_MATRIX_CACHE_BUILD_WORK = SharedWork(
    "matrix_disk_cache_build",
    max_pending=16,
    max_entries=0,
    max_bytes=0,
)

logger = logging.getLogger(__name__)
_warned_missing_announce_date = False
_warned_dropped_null_announce = False
_WARNED_RAW_CLOSE_FALLBACK: set[str] = set()


def _warn_raw_close_fallback_once(site: str) -> None:
    """同一矩阵入口缺 raw_close 列回退复权 close 时单次告警，避免刷屏且绝不静默。"""
    if site in _WARNED_RAW_CLOSE_FALLBACK:
        return
    _WARNED_RAW_CLOSE_FALLBACK.add(site)
    logger.warning(
        "%s 缺少 raw_close 列，回退使用前复权 close（除权日前历史估值可能受复权缩放影响）",
        site,
    )
_warned_empty_share_events = False


def _warn_missing_announce_date_once() -> None:
    """一次性告警: 缺 announce_date 时历史总股本整体回退当前维表股本。"""
    global _warned_missing_announce_date
    if _warned_missing_announce_date:
        return
    _warned_missing_announce_date = True
    logger.warning(
        "财务股本表缺少 announce_date 列：历史总股本回退为 instruments 当前值, "
        "历史总市值/流通市值口径可能失真"
    )


def _warn_dropped_null_announce_once(dropped_rows: int, dropped_symbols: int) -> None:
    """一次性告警: 因缺公告日丢弃行会拉长「最早已知值」的回填窗口。"""
    global _warned_dropped_null_announce
    if _warned_dropped_null_announce:
        return
    _warned_dropped_null_announce = True
    logger.warning(
        "财务股本表丢弃缺 announce_date 的行 %d 行 (涉及 %d 个标的)："
        "早于首条有效记录的区间只能沿用最早已知总股本, 回填窗口被拉长",
        dropped_rows,
        dropped_symbols,
    )


def _warn_empty_share_events_once(dropped_rows: int, dropped_symbols: int) -> None:
    """一次性告警: 过滤后没有有效总股本事件, 历史总股本整段回退当前维表股本。"""
    global _warned_empty_share_events
    if _warned_empty_share_events:
        return
    _warned_empty_share_events = True
    logger.warning(
        "财务股本表过滤缺 announce_date 行后无有效总股本事件 (丢弃 %d 行, 涉及 %d 个标的)："
        "历史总股本整段回退 instruments 当前值, 历史总市值/流通市值口径可能失真",
        dropped_rows,
        dropped_symbols,
    )


class MatrixPrewarmCancelledError(RuntimeError):
    """A matrix cache prewarm was cancelled during application shutdown."""


def _raise_if_matrix_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise MatrixPrewarmCancelledError("matrix cache prewarm cancelled")


_MATRIX_DISK_CACHE_LOCK = threading.RLock()
_MATRIX_DISK_CACHE_LEASES: dict[str, int] = {}
_MATRIX_DISK_CACHE_PENDING_DELETE: set[str] = set()
_ACTIVE_MATRIX_CACHE: ContextVar[MatrixComputeCache | None] = ContextVar(
    "active_matrix_compute_cache",
    default=None,
)
_ACTIVE_VALID_BAR_INDEX: ContextVar[Any] = ContextVar(
    "active_valid_bar_index",
    default=None,
)


def _freeze_cache_value(value: Any) -> Any:
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, dict):
        return tuple(
            (str(key), _freeze_cache_value(item))
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        )
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_cache_value(item) for item in value)
    if isinstance(value, set):
        return tuple(sorted((_freeze_cache_value(item) for item in value), key=repr))
    if isinstance(value, float):
        if np.isnan(value):
            return ("float", "nan")
        if np.isposinf(value):
            return ("float", "inf")
        if np.isneginf(value):
            return ("float", "-inf")
        return ("float", value)
    if isinstance(value, (str, int, bool, bytes, type(None))):
        return value
    return (type(value).__qualname__, repr(value))


class MatrixComputeCache:
    """Job-scoped byte-bounded cache for deterministic matrix operations."""

    def __init__(
        self,
        *,
        max_bytes: int = 512 * 1024 * 1024,
        max_item_bytes: int = 256 * 1024 * 1024,
    ) -> None:
        if max_bytes <= 0:
            raise ValueError("matrix cache max_bytes must be positive")
        if max_item_bytes <= 0:
            raise ValueError("matrix cache max_item_bytes must be positive")
        self.max_bytes = int(max_bytes)
        self.max_item_bytes = min(int(max_item_bytes), self.max_bytes)
        self._entries: OrderedDict[tuple, np.ndarray] = OrderedDict()
        self._lineage: dict[int, tuple[weakref.ReferenceType[np.ndarray], tuple]] = {}
        self._market_tokens: dict[int, tuple[MarketDataMatrix, tuple]] = {}
        self._market_counter = 0
        self._lock = threading.RLock()
        self._closed = False
        self._current_bytes = 0
        self._peak_bytes = 0
        self._calls = 0
        self._hits = 0
        self._misses = 0
        self._evictions = 0
        self._skipped = 0
        self._fingerprint_bytes = 0
        self._fingerprint_ms = 0.0
        self._operations: dict[str, dict[str, int | float]] = {}

    @contextmanager
    def activate(self, market: MarketDataMatrix) -> Iterator[MatrixComputeCache]:
        self.register_market(market)
        token = _ACTIVE_MATRIX_CACHE.set(self)
        try:
            yield self
        finally:
            _ACTIVE_MATRIX_CACHE.reset(token)

    def register_market(self, market: MarketDataMatrix) -> tuple:
        self._ensure_open()
        market_id = id(market)
        with self._lock:
            existing = self._market_tokens.get(market_id)
            if existing is not None and existing[0] is market:
                return existing[1]
            self._market_counter += 1
            token = ("market", self._market_counter)
            self._market_tokens[market_id] = (market, token)
            arrays = {
                "timestamps": market.timestamps,
                "session_ids": market.session_ids,
                "valid_bar_offsets": market.valid_bars.offsets,
                "valid_bar_rows": market.valid_bars.rows,
                "open": market.open,
                "high": market.high,
                "low": market.low,
                "close": market.close,
                "volume": market.volume,
                "tradable": market.tradable,
                "limit_up_locked": market.limit_up_locked,
                "limit_down_locked": market.limit_down_locked,
                **{f"field:{name}": values for name, values in market.fields.items()},
            }
            for name, values in arrays.items():
                self._register_lineage(values, (token, name))
            return token

    @contextmanager
    def suspend(self) -> Iterator[None]:
        """Temporarily bypass this cache without changing its retained entries."""
        token = _ACTIVE_MATRIX_CACHE.set(None)
        try:
            yield
        finally:
            _ACTIVE_MATRIX_CACHE.reset(token)

    def market_token(self, market: MarketDataMatrix) -> tuple:
        return self.register_market(market)

    def get_or_compute(
        self,
        operation: str,
        inputs: tuple[np.ndarray, ...],
        params: Any,
        compute: Callable[[], np.ndarray],
        *,
        key_parts: Any = (),
    ) -> np.ndarray:
        self._ensure_open()
        input_tokens = tuple(self._array_token(values) for values in inputs)
        key = (
            _MATRIX_CACHE_VERSION,
            str(operation),
            input_tokens,
            _freeze_cache_value(params),
            _freeze_cache_value(key_parts),
        )
        with self._lock:
            self._calls += 1
            op_stats = self._operations.setdefault(
                str(operation),
                {
                    "calls": 0,
                    "hits": 0,
                    "misses": 0,
                    "compute_ms": 0.0,
                    "computed_bytes": 0,
                },
            )
            op_stats["calls"] += 1
            cached = self._entries.get(key)
            if cached is not None:
                self._hits += 1
                op_stats["hits"] += 1
                self._entries.move_to_end(key)
                return cached
            self._misses += 1
            op_stats["misses"] += 1

        compute_started = time.perf_counter()
        result = np.asarray(compute())
        compute_ms = (time.perf_counter() - compute_started) * 1000.0
        with self._lock:
            op_stats = self._operations[str(operation)]
            op_stats["compute_ms"] = float(op_stats["compute_ms"]) + compute_ms
            op_stats["computed_bytes"] = int(op_stats["computed_bytes"]) + int(result.nbytes)
        if result.ndim == 0:
            raise ValueError(f"cached matrix operation {operation} returned a scalar")
        if result.flags.writeable:
            result.flags.writeable = False
        if result.nbytes > self.max_item_bytes or result.nbytes > self.max_bytes:
            with self._lock:
                self._skipped += 1
            return result

        with self._lock:
            existing = self._entries.get(key)
            if existing is not None:
                self._entries.move_to_end(key)
                return existing
            self._evict_for(result.nbytes)
            self._entries[key] = result
            self._current_bytes += int(result.nbytes)
            self._peak_bytes = max(self._peak_bytes, self._current_bytes)
            derived = hashlib.blake2b(repr(key).encode("utf-8"), digest_size=16).digest()
            self._register_lineage(result, ("derived", derived))
        return result

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            hit_rate = self._hits / self._calls if self._calls else 0.0
            return {
                "enabled": True,
                "max_bytes": self.max_bytes,
                "max_item_bytes": self.max_item_bytes,
                "current_bytes": self._current_bytes,
                "peak_bytes": self._peak_bytes,
                "entries": len(self._entries),
                "calls": self._calls,
                "hits": self._hits,
                "misses": self._misses,
                "evictions": self._evictions,
                "skipped": self._skipped,
                "hit_rate": round(float(hit_rate), 6),
                "fingerprint_bytes": self._fingerprint_bytes,
                "fingerprint_ms": round(self._fingerprint_ms, 3),
                "operations": {
                    name: {
                        **values,
                        "compute_ms": round(float(values["compute_ms"]), 3),
                    }
                    for name, values in sorted(self._operations.items())
                },
            }

    @property
    def current_bytes(self) -> int:
        with self._lock:
            return int(self._current_bytes)

    def has_cached_operation(self, operation: str) -> bool:
        with self._lock:
            return any(key[1] == operation for key in self._entries)

    def close(self) -> None:
        with self._lock:
            self._entries.clear()
            self._lineage.clear()
            self._market_tokens.clear()
            self._current_bytes = 0
            self._closed = True

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("matrix compute cache is closed")

    def _array_token(self, values: np.ndarray) -> tuple:
        array = np.asarray(values)
        with self._lock:
            existing = self._lineage.get(id(array))
            if existing is not None and existing[0]() is array:
                return existing[1]

        contiguous = array if array.flags.c_contiguous else np.ascontiguousarray(array)
        started = time.perf_counter()
        digest = hashlib.blake2b(contiguous.view(np.uint8), digest_size=16).digest()
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        with self._lock:
            self._fingerprint_bytes += int(contiguous.nbytes)
            self._fingerprint_ms += elapsed_ms
        return ("content", array.dtype.str, tuple(array.shape), digest)

    def _register_lineage(self, array: np.ndarray, token: tuple) -> None:
        array_id = id(array)

        def _remove(reference: weakref.ReferenceType[np.ndarray]) -> None:
            with self._lock:
                current = self._lineage.get(array_id)
                if current is not None and current[0] is reference:
                    self._lineage.pop(array_id, None)

        reference = weakref.ref(array, _remove)
        self._lineage[array_id] = (reference, token)

    def _evict_for(self, incoming_bytes: int) -> None:
        while self._entries and self._current_bytes + incoming_bytes > self.max_bytes:
            _, evicted = self._entries.popitem(last=False)
            self._current_bytes -= int(evicted.nbytes)
            self._evictions += 1


def active_matrix_compute_cache() -> MatrixComputeCache | None:
    return _ACTIVE_MATRIX_CACHE.get()


@contextmanager
def _activate_valid_bar_index(index: ValidBarIndex) -> Iterator[None]:
    token = _ACTIVE_VALID_BAR_INDEX.set(index)
    try:
        yield
    finally:
        _ACTIVE_VALID_BAR_INDEX.reset(token)


def _cached_matrix_operation(
    operation: str,
    inputs: tuple[np.ndarray, ...],
    params: Any,
    compute: Callable[[], np.ndarray],
    *,
    key_parts: Any = (),
) -> np.ndarray:
    cache = active_matrix_compute_cache()
    if cache is None:
        return compute()
    return cache.get_or_compute(
        operation,
        inputs,
        params,
        compute,
        key_parts=key_parts,
    )


@dataclass(frozen=True)
class MatrixCacheProfile:
    """Shared disk-cache boundary for one matrix-native asset universe."""

    field_columns: frozenset[str]
    warmup_bars: int
    forward_bars: int
    max_disk_bytes: int = _MATRIX_DISK_CACHE_DEFAULT_MAX_BYTES
    generation: str = "default"


@dataclass(frozen=True)
class ValidBarIndex:
    """Asset-major CSR index of effective market bars."""

    shape: tuple[int, int]
    offsets: np.ndarray
    rows: np.ndarray

    @property
    def nbytes(self) -> int:
        return int(self.offsets.nbytes + self.rows.nbytes)


def _build_valid_bar_index(valid_mask: np.ndarray) -> ValidBarIndex:
    valid = np.asarray(valid_mask, dtype=bool)
    if valid.ndim != 2:
        raise ValueError("valid bar index requires a 2D mask")
    counts = np.count_nonzero(valid, axis=0).astype(np.int64, copy=False)
    offsets = np.empty(valid.shape[1] + 1, dtype=np.int64)
    offsets[0] = 0
    np.cumsum(counts, out=offsets[1:])
    rows = np.empty(int(offsets[-1]), dtype=np.int32)
    for asset_id in range(valid.shape[1]):
        start = int(offsets[asset_id])
        stop = int(offsets[asset_id + 1])
        rows[start:stop] = np.flatnonzero(valid[:, asset_id]).astype(
            np.int32,
            copy=False,
        )
    offsets.flags.writeable = False
    rows.flags.writeable = False
    return ValidBarIndex(shape=valid.shape, offsets=offsets, rows=rows)


@dataclass(frozen=True)
class MarketDataMatrix:
    """Compact base market data shared by matrix-native strategies and matchers."""

    timestamps: np.ndarray
    timestamp_labels: tuple[str, ...]
    session_ids: np.ndarray
    symbols: tuple[str, ...]
    names: tuple[str, ...]

    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray
    tradable: np.ndarray
    limit_up_locked: np.ndarray
    limit_down_locked: np.ndarray
    fields: Mapping[str, np.ndarray]
    cache_status: str = "memory"
    cache_path: str | None = None
    cache_lease: Any | None = field(default=None, compare=False, repr=False)
    vector_fields: frozenset[str] = field(default_factory=frozenset)
    cache_timing_ms: Mapping[str, float] = field(default_factory=dict)
    # False: 面板没有成交量列, volume 是 1 手占位, 不能用于参与率裁剪。
    volume_observed: bool = True
    # True: fields["raw_close"] 系缺 raw_close 列时由前复权 close 兼容合成，非真实交易所原始价。
    raw_close_synthesized: bool = False
    # st_point_in_time 为真时 is_st[d, symbol] 来自 st_history (start <= d < end)。
    # 为假或 is_st 为空时, 过滤回退到当前名称。
    is_st: np.ndarray | None = None
    st_point_in_time: bool = False
    listing_dates: tuple[date | None, ...] | None = None
    trading_calendar: tuple[date, ...] | None = None
    _valid_bars: ValidBarIndex | None = field(
        default=None,
        compare=False,
        repr=False,
    )

    @property
    def shape(self) -> tuple[int, int]:
        return self.open.shape

    @property
    def nbytes(self) -> int:
        arrays = [
            self.timestamps,
            self.session_ids,
            self.open,
            self.high,
            self.low,
            self.close,
            self.volume,
            self.tradable,
            self.limit_up_locked,
            self.limit_down_locked,
            *self.fields.values(),
        ]
        index_bytes = self._valid_bars.nbytes if self._valid_bars is not None else 0
        return int(sum(array.nbytes for array in arrays) + index_bytes)

    @property
    def valid_bars(self) -> ValidBarIndex:
        index = self._valid_bars
        if index is None:
            index = _build_valid_bar_index(np.isfinite(self.close))
            object.__setattr__(self, "_valid_bars", index)
        return index

    def field(self, name: str) -> np.ndarray:
        if name == "open":
            return self.open
        if name == "high":
            return self.high
        if name == "low":
            return self.low
        if name == "close":
            return self.close
        if name == "volume":
            return self.volume
        try:
            return self.fields[name]
        except KeyError as exc:
            raise ValueError(f"MarketDataMatrix missing field: {name}") from exc


@dataclass(frozen=True)
class SignalMatrix:
    """Strategy output before execution delays are applied."""

    entry: np.ndarray
    exit: np.ndarray
    score: np.ndarray
    entry_signal_code: np.ndarray
    exit_signal_code: np.ndarray
    entry_signal_ids: tuple[str, ...] = ()
    exit_signal_ids: tuple[str, ...] = ()

    @property
    def shape(self) -> tuple[int, int]:
        return self.entry.shape

    @property
    def nbytes(self) -> int:
        return int(sum(
            value.nbytes
            for value in self.__dict__.values()
            if isinstance(value, np.ndarray)
        ))


@dataclass(frozen=True)
class MarketMatrix:
    """Execution matrix consumed by the Python matcher and future Numba kernel."""

    timestamps: np.ndarray
    timestamp_labels: tuple[str, ...]
    session_ids: np.ndarray
    symbols: tuple[str, ...]
    names: tuple[str, ...]

    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray
    score: np.ndarray
    entry: np.ndarray
    exit: np.ndarray
    tradable: np.ndarray
    limit_up_locked: np.ndarray
    limit_down_locked: np.ndarray
    reference_price: np.ndarray

    entry_signal_time: np.ndarray
    exit_signal_time: np.ndarray
    entry_signal_code: np.ndarray
    exit_signal_code: np.ndarray
    entry_signal_ids: tuple[str, ...]
    exit_signal_ids: tuple[str, ...]
    # 逐格入场价覆盖 (time x asset, NaN=回退 open/close 惯例)。分钟策略回测用:
    # 信号在盘中第 m 根触发, 入场价 = 触发分钟收盘价, 而非当日开盘/收盘。
    entry_price: np.ndarray | None = None
    volume_observed: bool = True

    @property
    def shape(self) -> tuple[int, int]:
        return self.open.shape

    @property
    def nbytes(self) -> int:
        return int(sum(
            value.nbytes
            for value in self.__dict__.values()
            if isinstance(value, np.ndarray)
        ))


def build_market_data_matrix(
    panel: pl.DataFrame,
    *,
    field_columns: set[str] | frozenset[str] | None = None,
    allow_close_fallback: bool = True,
) -> MarketDataMatrix:
    """Encode a long base panel into immutable ``time x asset`` arrays."""
    if panel.is_empty():
        raise ValueError("cannot build MarketDataMatrix from an empty panel")

    timestamp_col, unique_timestamps, symbol_values, time_id, asset_id = _encode_axes(panel)
    shape = (len(unique_timestamps), len(symbol_values))

    def float_matrix(
        column: str,
        default: float = np.nan,
        null_fill: float | None = None,
    ) -> np.ndarray:
        return _float_matrix(panel, column, shape, time_id, asset_id, default, null_fill)

    open_ = float_matrix("open")
    high = float_matrix("high")
    low = float_matrix("low")
    close = float_matrix("close")
    volume = float_matrix("volume", 0.0 if "volume" in panel.columns else 1.0, 0.0)
    limit_up_locked = _bool_matrix(panel, "signal_limit_up", shape, time_id, asset_id)
    limit_down_locked = _bool_matrix(panel, "signal_limit_down", shape, time_id, asset_id)
    tradable = _tradable_matrix(open_, high, low, close, volume)
    release_one_price_boards(
        tradable, open_, high, low, close, volume, limit_up_locked, limit_down_locked,
    )

    core_columns = {
        timestamp_col,
        "symbol",
        "name",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "signal_limit_up",
        "signal_limit_down",
    }
    wanted_fields = set(field_columns or ()) - core_columns
    fields: dict[str, np.ndarray] = {}
    raw_close_synthesized = False
    for column in sorted(wanted_fields):
        if column == "price_limit_pct":
            continue
        if column in panel.columns and panel[column].dtype.is_numeric():
            fields[column] = float_matrix(column)
        elif column == "raw_close" and column in panel.columns and panel[column].dtype == pl.Null:
            # 面板显式带了全空 raw_close 列时保持全 NaN，不静默回退到复权 close。
            fields[column] = np.full(shape, np.nan, dtype=np.float32)
        elif column == "raw_close":
            if allow_close_fallback:
                # A live quote is already an unadjusted price when no separate raw
                # field is supplied. Keep this explicit compatibility contract for
                # strategies that estimate market value from historical raw prices.
                _warn_raw_close_fallback_once("build_market_data_matrix")
                fields[column] = np.array(close, copy=True)
                raw_close_synthesized = True
            else:
                fields[column] = np.full(shape, np.nan, dtype=np.float32)

    names = [""] * len(symbol_values)
    if "name" in panel.columns:
        row_names = panel["name"].fill_null("").cast(pl.Utf8).to_numpy()
        for row, aid in enumerate(asset_id):
            if not names[int(aid)] and row_names[row]:
                names[int(aid)] = str(row_names[row])

    if "price_limit_pct" in wanted_fields:
        trading_dates = unique_timestamps.cast(pl.Date).to_list()
        fields["price_limit_pct"] = write_numpy_price_limit_matrix(
            np.empty(shape, dtype=np.float32),
            trading_dates,
            symbol_values,
            names,
            valid=np.isfinite(close),
        )

    timestamp_labels = tuple(str(value)[:19] for value in unique_timestamps.to_numpy())
    timestamps = _timestamp_int64(unique_timestamps)
    session_dates = unique_timestamps.cast(pl.Date).to_numpy()
    session_values = np.unique(session_dates)
    session_ids = np.searchsorted(session_values, session_dates).astype(np.int32)

    arrays = (
        timestamps,
        session_ids,
        open_,
        high,
        low,
        close,
        volume,
        tradable,
        limit_up_locked,
        limit_down_locked,
        *fields.values(),
    )
    _make_read_only(*arrays)

    return MarketDataMatrix(
        timestamps=timestamps,
        timestamp_labels=timestamp_labels,
        session_ids=session_ids,
        symbols=tuple(str(value) for value in symbol_values),
        names=tuple(names),
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=volume,
        tradable=tradable,
        limit_up_locked=limit_up_locked,
        limit_down_locked=limit_down_locked,
        fields=MappingProxyType(fields),
        volume_observed="volume" in panel.columns,
        raw_close_synthesized=raw_close_synthesized,
    )


def _live_rewritten_partition_date(now: datetime | None = None) -> date | None:
    """Beijing day whose daily partition is still being replaced.

    Quote flush rewrites ``date=<today>`` from the 09:15 pre-open through the
    15:30 close-final deadline on weekdays. Opening that file during the rewrite
    raises OSError (``Couldn't deserialize thrift`` / ``Page was smaller than
    expected``). Naive datetimes are Beijing wall time.
    """
    current = cn_now() if now is None else now
    current = (
        current.replace(tzinfo=CN_TZ)
        if current.tzinfo is None
        else current.astimezone(CN_TZ)
    )
    if current.weekday() >= 5:
        return None
    clock = current.time()
    if dt_time(9, 15) <= clock <= dt_time(15, 30):
        return current.date()
    return None


def _skipped_live_partitions(root: Path, now: datetime | None = None) -> frozenset[date]:
    live = _live_rewritten_partition_date(now)
    if live is None:
        return frozenset()
    partition = root / f"date={live.isoformat()}"
    if not partition.is_dir():
        return frozenset()
    logger.info(
        "matrix parquet skips live partition date=%s while quotes are still rewriting it",
        live.isoformat(),
    )
    return frozenset({live})


def _inspect_raw_close_partitions(
    root: Path,
    start: date,
    end: date,
    *,
    skip: frozenset[date],
) -> str:
    """按分区检查 [start, end] 内 raw_close 列与类型。

    返回值：
    - ``"numeric"``：至少一个分区包含数值型 raw_close（保留全部有效分区值，不整体覆盖为 close）；
    - ``"null_only"``：无数值型分区，但至少一个分区显式带有 Null 类型 raw_close（保持全 NaN，不回退）；
    - ``"missing"``：范围内所有分区均不含 raw_close 列。
    """
    has_null = False
    for partition in sorted(root.glob("date=*")):
        try:
            partition_date = date.fromisoformat(partition.name.removeprefix("date="))
        except ValueError:
            continue
        if partition_date in skip or partition_date < start or partition_date > end:
            continue
        for parquet_file in sorted(partition.rglob("*.parquet")):
            try:
                schema = pq.read_schema(parquet_file)
            except OSError:
                continue
            if "raw_close" not in schema.names:
                continue
            dtype = schema.field("raw_close").type
            if _arrow_numeric(dtype):
                return "numeric"
            if pa.types.is_null(dtype):
                has_null = True
    return "null_only" if has_null else "missing"


def _open_matrix_parquet_dataset(
    root: Path,
    *,
    skip: frozenset[date],
    force_raw_close_float: bool = False,
) -> pads.Dataset:
    """Open the hive dataset without a partition that is still being replaced."""
    partitioning = pads.partitioning(
        pa.schema([("date", pa.date32())]),
        flavor="hive",
    )
    if not skip:
        dataset = pads.dataset(str(root), format="parquet", partitioning=partitioning)
        if not force_raw_close_float:
            return dataset
        if "raw_close" in dataset.schema.names and _arrow_numeric(
            dataset.schema.field("raw_close").type
        ):
            return dataset
        unified_fields = [
            pa.field("raw_close", pa.float64()) if f.name == "raw_close" else f
            for f in dataset.schema
        ]
        if "raw_close" not in dataset.schema.names:
            unified_fields.append(pa.field("raw_close", pa.float64()))
        return pads.dataset(
            str(root),
            format="parquet",
            partitioning=partitioning,
            schema=pa.schema(unified_fields),
        )
    files: list[str] = []
    for partition in sorted(root.glob("date=*")):
        try:
            partition_date = date.fromisoformat(partition.name.removeprefix("date="))
        except ValueError:
            continue
        if partition_date in skip:
            continue
        files.extend(str(path) for path in sorted(partition.rglob("*.parquet")))
    if not files:
        raise ValueError("本地指标数据为空，请先在数据页面同步日K并完成指标计算")
    dataset = pads.dataset(
        files,
        format="parquet",
        partitioning=partitioning,
        partition_base_dir=str(root),
    )
    if not force_raw_close_float:
        return dataset
    if "raw_close" in dataset.schema.names and _arrow_numeric(
        dataset.schema.field("raw_close").type
    ):
        return dataset
    unified_fields = [
        pa.field("raw_close", pa.float64()) if f.name == "raw_close" else f
        for f in dataset.schema
    ]
    if "raw_close" not in dataset.schema.names:
        unified_fields.append(pa.field("raw_close", pa.float64()))
    return pads.dataset(
        files,
        format="parquet",
        partitioning=partitioning,
        partition_base_dir=str(root),
        schema=pa.schema(unified_fields),
    )


def load_market_data_matrix_from_parquet(
    parquet_root: Path,
    start: date,
    end: date,
    *,
    field_columns: set[str] | frozenset[str],
    symbols: list[str] | None = None,
    instruments: pl.DataFrame | None = None,
    batch_size: int = _ARROW_BATCH_SIZE,
    cache_root: Path | None = None,
    coverage_start: date | None = None,
    coverage_end: date | None = None,
    cache_field_columns: set[str] | frozenset[str] | None = None,
    cache_max_bytes: int = _MATRIX_DISK_CACHE_DEFAULT_MAX_BYTES,
    profile_generation: str = "default",
    source_generation: str | None = None,
    cancel_event: threading.Event | None = None,
    allow_close_fallback: bool = True,
) -> MarketDataMatrix:
    """Load a daily market matrix, reusing a covering read-only mmap when possible.

    During the Beijing quote-flush window, today's still-rewritten partition is
    left out of the scan. One OSError from a torn parquet read is retried.
    """
    try:
        return _load_market_data_matrix_from_parquet_once(
            parquet_root,
            start,
            end,
            field_columns=field_columns,
            symbols=symbols,
            instruments=instruments,
            batch_size=batch_size,
            cache_root=cache_root,
            coverage_start=coverage_start,
            coverage_end=coverage_end,
            cache_field_columns=cache_field_columns,
            cache_max_bytes=cache_max_bytes,
            profile_generation=profile_generation,
            source_generation=source_generation,
            cancel_event=cancel_event,
            allow_close_fallback=allow_close_fallback,
        )
    except OSError as exc:
        logger.warning("matrix parquet scan failed (%s); retrying once", exc)
        return _load_market_data_matrix_from_parquet_once(
            parquet_root,
            start,
            end,
            field_columns=field_columns,
            symbols=symbols,
            instruments=instruments,
            batch_size=batch_size,
            cache_root=cache_root,
            coverage_start=coverage_start,
            coverage_end=coverage_end,
            cache_field_columns=cache_field_columns,
            cache_max_bytes=cache_max_bytes,
            profile_generation=profile_generation,
            source_generation=source_generation,
            cancel_event=cancel_event,
            allow_close_fallback=allow_close_fallback,
        )


def _load_market_data_matrix_from_parquet_once(
    parquet_root: Path,
    start: date,
    end: date,
    *,
    field_columns: set[str] | frozenset[str],
    symbols: list[str] | None = None,
    instruments: pl.DataFrame | None = None,
    batch_size: int = _ARROW_BATCH_SIZE,
    cache_root: Path | None = None,
    coverage_start: date | None = None,
    coverage_end: date | None = None,
    cache_field_columns: set[str] | frozenset[str] | None = None,
    cache_max_bytes: int = _MATRIX_DISK_CACHE_DEFAULT_MAX_BYTES,
    profile_generation: str = "default",
    source_generation: str | None = None,
    cancel_event: threading.Event | None = None,
    allow_close_fallback: bool = True,
) -> MarketDataMatrix:
    _raise_if_matrix_cancelled(cancel_event)
    if start > end:
        raise ValueError("matrix parquet range start must not exceed end")
    root = Path(parquet_root)
    if not root.exists():
        raise ValueError(f"matrix parquet root does not exist: {root}")
    skip = _skipped_live_partitions(root)
    available_start, available_end = _partition_date_bounds(root, skip=skip)
    if available_start is None or available_end is None:
        raise ValueError("本地指标数据为空，请先在数据页面同步日K并完成指标计算")
    effective_start = max(start, available_start)
    effective_end = min(end, available_end)
    if effective_start > effective_end:
        raise ValueError("matrix parquet range contains no market data")
    requested_fields = _normalize_matrix_cache_fields(field_columns)
    requested_coverage_start = coverage_start or start
    requested_coverage_end = coverage_end or end
    if requested_coverage_start > start or requested_coverage_end < end:
        raise ValueError("matrix cache coverage must include the requested range")
    build_start = max(requested_coverage_start, available_start)
    build_end = min(requested_coverage_end, available_end)
    build_fields = frozenset(
        requested_fields
        | _normalize_matrix_cache_fields(cache_field_columns or field_columns)
    )
    normalized_symbols = _normalize_symbol_request(symbols)
    instrument_fingerprint = _instrument_fingerprint(instruments).hex()
    if "total_shares" in requested_fields or "total_shares" in build_fields:
        # 财务股本文件更新后, 按日总股本矩阵必须重算。
        instrument_fingerprint += ":" + _share_history_fingerprint(root)
    history_fingerprint = st_history_fingerprint(root.parent)
    inspect_start = effective_start if cache_root is None else build_start
    inspect_end = effective_end if cache_root is None else build_end
    raw_close_status = (
        _inspect_raw_close_partitions(root, inspect_start, inspect_end, skip=skip)
        if ("raw_close" in requested_fields or "raw_close" in build_fields)
        else "missing"
    )

    dataset = _open_matrix_parquet_dataset(
        root,
        skip=skip,
        force_raw_close_float=(raw_close_status == "numeric"),
    )
    _validate_matrix_dataset_schema(dataset)

    if cache_root is None:
        return _build_market_data_matrix_from_dataset(
            dataset,
            root,
            effective_start,
            effective_end,
            requested_fields,
            normalized_symbols,
            instruments,
            batch_size=batch_size,
            cache_status="disabled",
            cancel_event=cancel_event,
            raw_close_status=raw_close_status,
            allow_close_fallback=allow_close_fallback,
        )

    cache_dir = Path(cache_root)
    cache_dir.mkdir(parents=True, exist_ok=True)
    requested_partitions = (
        {}
        if source_generation
        else _partition_fingerprints(
            root,
            effective_start,
            effective_end,
            include_predecessor=True,
            skip=skip,
        )
    )
    covering = _find_covering_matrix_cache(
        cache_dir,
        root,
        effective_start,
        effective_end,
        requested_fields,
        normalized_symbols,
        requested_partitions,
        instrument_fingerprint,
        source_generation,
        history_fingerprint,
        allow_close_fallback=allow_close_fallback,
    )
    if covering is not None:
        path, status = covering
        try:
            market = _load_market_data_matrix_cache(path, cache_status=status)
            return _slice_and_project_market_data_matrix(
                market,
                effective_start,
                effective_end,
                requested_fields,
            )
        except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
            logger.warning("invalid matrix disk cache %s: %s", path, exc)
            shutil.rmtree(path, ignore_errors=True)

    build_partitions = _partition_fingerprints(
        root,
        build_start,
        build_end,
        skip=skip,
    )
    if not build_partitions:
        raise ValueError("matrix parquet range contains no market data")
    cache_path = _matrix_disk_cache_path(
        cache_dir,
        root,
        build_start,
        build_end,
        build_fields,
        normalized_symbols,
        build_partitions,
        instrument_fingerprint,
        profile_generation,
        source_generation,
        history_fingerprint,
        allow_close_fallback=allow_close_fallback,
    )
    if (cache_path / "manifest.json").exists():
        market = _load_market_data_matrix_cache(cache_path, cache_status="exact")
        return _slice_and_project_market_data_matrix(
            market,
            effective_start,
            effective_end,
            requested_fields,
        )

    def _build_cache_once() -> None:
        if (cache_path / "manifest.json").exists():
            return
        _build_market_data_matrix_cache_from_dataset(
            dataset,
            root,
            cache_path,
            build_start,
            build_end,
            build_fields,
            normalized_symbols,
            instruments,
            build_partitions,
            instrument_fingerprint,
            profile_generation,
            source_generation,
            batch_size=batch_size,
            axis_cache_root=cache_dir,
            cancel_event=cancel_event,
            raw_close_status=raw_close_status,
            allow_close_fallback=allow_close_fallback,
        )

    for attempt in range(2):
        try:
            _MATRIX_CACHE_BUILD_WORK.run(str(cache_path), _build_cache_once)
            break
        except MatrixPrewarmCancelledError:
            # 后台预热取消不得误伤共享同一 cache_path 的前台请求；
            # 仅当自身 cancel_event 未置位时受控重试一次，再失败则直接本地构建防无限递归。
            if cancel_event is not None and cancel_event.is_set():
                raise
            if attempt == 1:
                _build_cache_once()
    _raise_if_matrix_cancelled(cancel_event)
    _prune_matrix_disk_cache(
        cache_dir,
        keep=cache_path,
        max_bytes=int(cache_max_bytes),
        current_source_generation=source_generation,
    )
    market = _load_market_data_matrix_cache(cache_path, cache_status="built")
    return _slice_and_project_market_data_matrix(
        market,
        effective_start,
        effective_end,
        requested_fields,
    )


def _validate_matrix_dataset_schema(dataset: pads.Dataset) -> None:
    available = set(dataset.schema.names)
    required = {"symbol", "date", "open", "high", "low", "close", "volume"}
    missing = required - available
    if missing:
        raise ValueError(f"matrix parquet missing columns: {sorted(missing)}")


def _normalize_matrix_cache_fields(
    field_columns: set[str] | frozenset[str],
) -> frozenset[str]:
    ignored = {
        "symbol",
        "date",
        "name",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "signal_limit_up",
        "signal_limit_down",
    }
    return frozenset(str(name) for name in field_columns if str(name) not in ignored)


def _normalize_symbol_request(symbols: list[str] | None) -> tuple[str, ...] | None:
    if symbols is None:
        return None
    return tuple(sorted({str(symbol) for symbol in symbols}))


def _matrix_filter_expression(
    start: date,
    end: date,
    symbols: tuple[str, ...] | None,
):
    expression = (pads.field("date") >= pa.scalar(start)) & (
        pads.field("date") <= pa.scalar(end)
    )
    if symbols is not None:
        expression &= pads.field("symbol").isin(list(symbols))
    return expression


def _resolve_matrix_storage_fields(
    dataset: pads.Dataset,
    wanted_fields: frozenset[str],
    instruments: pl.DataFrame | None,
    *,
    raw_close_status: str = "numeric",
) -> tuple[list[str], list[str], list[str]]:
    available = set(dataset.schema.names)
    parquet_fields = sorted(
        name
        for name in wanted_fields
        if name != "price_limit_pct"
        and not (name == "raw_close" and raw_close_status != "numeric")
        and name in available
        and _arrow_numeric(dataset.schema.field(name).type)
    )
    instrument_columns = set(instruments.columns) if instruments is not None else set()
    matrix_fields = set(parquet_fields)
    vector_fields = {
        name
        for name in ("total_shares", "float_shares")
        if name in wanted_fields
        and name in instrument_columns
        and name not in parquet_fields
    }
    # 总股本随增发/送转变化。留在 vector_fields 会把 instruments 的当前股本
    # 广播到每个交易日, 市值过滤就带上了未来股本。改成整段时间轴上的矩阵,
    # 由 _instrument_axis_values 按公告日向前填充。
    if "total_shares" in vector_fields:
        vector_fields.remove("total_shares")
        matrix_fields.add("total_shares")
    if "raw_close" in wanted_fields:
        matrix_fields.add("raw_close")
    if "turnover_rate" in wanted_fields:
        matrix_fields.add("turnover_rate")
        if "turnover_rate" not in parquet_fields and "float_shares" in instrument_columns:
            vector_fields.add("float_shares")
    if "price_limit_pct" in wanted_fields:
        matrix_fields.add("price_limit_pct")
    resolved = matrix_fields | vector_fields
    unresolved = wanted_fields - resolved
    if unresolved:
        raise ValueError(f"matrix parquet fields unavailable: {sorted(unresolved)}")
    return parquet_fields, sorted(matrix_fields), sorted(vector_fields)


def _build_market_data_matrix_from_dataset(
    dataset: pads.Dataset,
    root: Path,
    start: date,
    end: date,
    wanted_fields: frozenset[str],
    symbols: tuple[str, ...] | None,
    instruments: pl.DataFrame | None,
    *,
    batch_size: int,
    cache_status: str,
    cancel_event: threading.Event | None = None,
    raw_close_status: str = "numeric",
    allow_close_fallback: bool = True,
) -> MarketDataMatrix:
    _raise_if_matrix_cancelled(cancel_event)
    filter_expr = _matrix_filter_expression(start, end, symbols)
    actual_dates, actual_symbols = _collect_parquet_axes(
        dataset,
        filter_expr,
        batch_size=batch_size,
        cancel_event=cancel_event,
    )
    if not actual_dates or not actual_symbols:
        raise ValueError("matrix parquet range contains no market data")
    parquet_fields, matrix_fields, vector_fields = _resolve_matrix_storage_fields(
        dataset,
        wanted_fields,
        instruments,
        raw_close_status=raw_close_status,
    )
    shape = (len(actual_dates), len(actual_symbols))
    estimated_bytes = estimate_matrix_bytes(
        shape[0],
        shape[1],
        field_count=5 + len(matrix_fields),
        dtype_bytes=4,
    )
    with reserve_memory(estimated_bytes, operation="matrix_build"):
        arrays = {
            "open": np.full(shape, np.nan, dtype=np.float32),
            "high": np.full(shape, np.nan, dtype=np.float32),
            "low": np.full(shape, np.nan, dtype=np.float32),
            "close": np.full(shape, np.nan, dtype=np.float32),
            "volume": np.zeros(shape, dtype=np.float32),
        }
        fields = {
            name: np.full(shape, np.nan, dtype=np.float32)
            for name in matrix_fields
        }
        seen = np.zeros(shape, dtype=bool)
        _scan_matrix_values(
            dataset,
            filter_expr,
            actual_dates,
            actual_symbols,
            arrays,
            fields,
            parquet_fields,
            seen,
            batch_size=batch_size,
            cancel_event=cancel_event,
        )
        _raise_if_matrix_cancelled(cancel_event)
        share_history = (
            _load_matrix_share_history(root) if "total_shares" in wanted_fields else None
        )
        derived = _populate_matrix_derived_arrays(
            actual_symbols,
            arrays,
            fields,
            wanted_fields,
            instruments,
            seen,
            parquet_fields=parquet_fields,
            vector_fields=vector_fields,
            trading_dates=actual_dates,
            share_history=share_history,
            data_dir=root.parent,
            trading_calendar=_local_trading_calendar(root),
            raw_close_status=raw_close_status,
            allow_close_fallback=allow_close_fallback,
        )
        names = derived.names
        latest_limits = derived.latest_limits
        if "price_limit_pct" in fields:
            write_numpy_price_limit_matrix(
                fields["price_limit_pct"],
                actual_dates,
                actual_symbols,
                names,
                valid=seen,
                is_st=derived.is_st if derived.st_point_in_time else None,
            )
        for name in vector_fields:
            fields[name] = np.where(seen, fields[name], np.nan).astype(np.float32, copy=False)
        tradable = _tradable_matrix(
            arrays["open"],
            arrays["high"],
            arrays["low"],
            arrays["close"],
            arrays["volume"],
        )
        raw_close_field = fields.get("raw_close")
        limit_raw_close = (
            np.where(np.isfinite(raw_close_field), raw_close_field, arrays["close"])
            if raw_close_field is not None
            else arrays["close"]
        )
        limit_up_locked, limit_down_locked = _limit_lock_matrices(
            arrays["close"],
            limit_raw_close,
            seen,
            actual_dates,
            actual_symbols,
            names,
            latest_limits,
            apply_latest_limits=actual_dates[-1] == _latest_partition_date(root),
            is_st=derived.is_st if derived.st_point_in_time else None,
        )
        release_one_price_boards(
            tradable,
            arrays["open"],
            arrays["high"],
            arrays["low"],
            arrays["close"],
            arrays["volume"],
            limit_up_locked,
            limit_down_locked,
        )
        timestamps, session_ids = _matrix_time_axes(actual_dates)
        _make_read_only(
            timestamps,
            session_ids,
            *arrays.values(),
            tradable,
            limit_up_locked,
            limit_down_locked,
            *fields.values(),
        )
        return MarketDataMatrix(
            timestamps=timestamps,
            timestamp_labels=tuple(value.isoformat() for value in actual_dates),
            session_ids=session_ids,
            symbols=tuple(actual_symbols),
            names=tuple(names),
            open=arrays["open"],
            high=arrays["high"],
            low=arrays["low"],
            close=arrays["close"],
            volume=arrays["volume"],
            tradable=tradable,
            limit_up_locked=limit_up_locked,
            limit_down_locked=limit_down_locked,
            fields=MappingProxyType(fields),
            cache_status=cache_status,
            raw_close_synthesized=derived.raw_close_synthesized,
            is_st=_readonly_optional(derived.is_st),
            st_point_in_time=derived.st_point_in_time,
            listing_dates=derived.listing_dates,
            trading_calendar=derived.trading_calendar,
        )


def _build_market_data_matrix_cache_from_dataset(
    dataset: pads.Dataset,
    root: Path,
    cache_path: Path,
    start: date,
    end: date,
    wanted_fields: frozenset[str],
    symbols: tuple[str, ...] | None,
    instruments: pl.DataFrame | None,
    source_partitions: Mapping[str, str],
    instrument_fingerprint: str,
    profile_generation: str,
    source_generation: str | None,
    *,
    batch_size: int,
    axis_cache_root: Path,
    cancel_event: threading.Event | None = None,
    raw_close_status: str = "numeric",
    allow_close_fallback: bool = True,
) -> None:
    _raise_if_matrix_cancelled(cancel_event)
    build_started = time.perf_counter()
    timing_ms: dict[str, float] = {}
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = cache_path.parent / f".{cache_path.name}.{uuid.uuid4().hex}.tmp"
    temporary.mkdir()
    mapped: list[np.memmap] = []
    try:
        filter_expr = _matrix_filter_expression(start, end, symbols)
        stage_started = time.perf_counter()
        actual_dates, actual_symbols = _load_or_build_matrix_axes(
            dataset,
            root,
            start,
            end,
            symbols,
            source_partitions,
            filter_expr,
            batch_size=batch_size,
            cache_root=axis_cache_root,
            cancel_event=cancel_event,
        )
        _raise_if_matrix_cancelled(cancel_event)
        if not actual_dates or not actual_symbols:
            raise ValueError("matrix parquet range contains no market data")
        timing_ms["axes"] = round((time.perf_counter() - stage_started) * 1000, 1)
        stage_started = time.perf_counter()
        parquet_fields, matrix_fields, vector_fields = _resolve_matrix_storage_fields(
            dataset,
            wanted_fields,
            instruments,
            raw_close_status=raw_close_status,
        )
        shape = (len(actual_dates), len(actual_symbols))
        array_specs, field_specs, total_bytes = _matrix_binary_layout(
            shape,
            matrix_fields,
            vector_fields,
        )
        with reserve_memory(total_bytes, operation="matrix_disk_cache_build"):
            data_path = temporary / "matrix.bin"
            with data_path.open("wb") as stream:
                stream.truncate(total_bytes)

            arrays = {
                name: _open_matrix_memmap(data_path, spec, mapped)
                for name, spec in array_specs.items()
            }
            fields = {
                name: _open_matrix_memmap(data_path, spec, mapped)
                for name, spec in field_specs.items()
            }
            timestamps, session_ids = _matrix_time_axes(actual_dates)
            arrays["timestamps"][:] = timestamps
            arrays["session_ids"][:] = session_ids
            timing_ms["layout"] = round((time.perf_counter() - stage_started) * 1000, 1)
            stage_started = time.perf_counter()
            seen = np.zeros(shape, dtype=bool)
            _scan_matrix_values(
                dataset,
                filter_expr,
                actual_dates,
                actual_symbols,
                arrays,
                fields,
                parquet_fields,
                seen,
                batch_size=batch_size,
                cancel_event=cancel_event,
            )
            _raise_if_matrix_cancelled(cancel_event)
            if not seen.any():
                raise ValueError("matrix parquet range contains no requested market data")
            timing_ms["scan"] = round((time.perf_counter() - stage_started) * 1000, 1)
            stage_started = time.perf_counter()
            _mask_unseen_staging_core(arrays, fields, parquet_fields, seen)
            share_history = (
                _load_matrix_share_history(root) if "total_shares" in wanted_fields else None
            )
            derived = _populate_matrix_derived_arrays(
                actual_symbols,
                arrays,
                fields,
                wanted_fields,
                instruments,
                seen,
                parquet_fields=parquet_fields,
                vector_fields=vector_fields,
                trading_dates=actual_dates,
                share_history=share_history,
                data_dir=root.parent,
                trading_calendar=_local_trading_calendar(root),
                raw_close_status=raw_close_status,
                allow_close_fallback=allow_close_fallback,
            )
            names = derived.names
            latest_limits = derived.latest_limits
            _mask_unseen_staging_fields(fields, seen)
            _raise_if_matrix_cancelled(cancel_event)
            if "price_limit_pct" in fields:
                write_numpy_price_limit_matrix(
                    fields["price_limit_pct"],
                    actual_dates,
                    actual_symbols,
                    names,
                    valid=seen,
                    is_st=derived.is_st if derived.st_point_in_time else None,
                )
            _write_tradable_matrix(
                arrays["tradable"],
                arrays["open"],
                arrays["high"],
                arrays["low"],
                arrays["close"],
                arrays["volume"],
            )
            raw_close_field = fields.get("raw_close")
            limit_raw_close = (
                np.where(np.isfinite(raw_close_field), raw_close_field, arrays["close"])
                if raw_close_field is not None
                else arrays["close"]
            )
            _limit_lock_matrices(
                arrays["close"],
                limit_raw_close,
                seen,
                actual_dates,
                actual_symbols,
                names,
                latest_limits,
                out_up=arrays["limit_up_locked"],
                out_down=arrays["limit_down_locked"],
                apply_latest_limits=actual_dates[-1] == _latest_partition_date(root),
                is_st=derived.is_st if derived.st_point_in_time else None,
            )
            release_one_price_boards(
                arrays["tradable"],
                arrays["open"],
                arrays["high"],
                arrays["low"],
                arrays["close"],
                arrays["volume"],
                arrays["limit_up_locked"],
                arrays["limit_down_locked"],
            )
            timing_ms["derived"] = round((time.perf_counter() - stage_started) * 1000, 1)
            _raise_if_matrix_cancelled(cancel_event)
            stage_started = time.perf_counter()
            for values in mapped:
                values.flush()
            _close_matrix_memmaps(mapped)
            mapped.clear()
            timing_ms["flush_close"] = round((time.perf_counter() - stage_started) * 1000, 1)
            timing_ms["total_before_publish"] = round(
                (time.perf_counter() - build_started) * 1000,
                1,
            )

        manifest = {
            "version": _DIRECT_MATRIX_LOADER_VERSION,
            "storage": "matrix.bin",
            "parquet_root": str(root.resolve()),
            "coverage_start": start.isoformat(),
            "coverage_end": end.isoformat(),
            "cache_field_columns": sorted(wanted_fields),
            "symbols_request": None if symbols is None else list(symbols),
            "source_partitions": dict(source_partitions),
            "instrument_fingerprint": instrument_fingerprint,
            "profile_generation": str(profile_generation),
            "source_generation": source_generation,
            "build_timing_ms": timing_ms,
            "timestamp_labels": [value.isoformat() for value in actual_dates],
            "symbols": list(actual_symbols),
            "names": list(names),
            "arrays": array_specs,
            "fields": field_specs,
            "allow_close_fallback": bool(allow_close_fallback),
            "raw_close_synthesized": bool(derived.raw_close_synthesized),
            "st_point_in_time": derived.st_point_in_time,
            "st_history_fingerprint": st_history_fingerprint(root.parent),
            "listing_dates": [
                None if value is None else value.isoformat()
                for value in (derived.listing_dates or ())
            ],
            "trading_calendar": [
                value.isoformat() for value in (derived.trading_calendar or ())
            ],
        }
        (temporary / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        _raise_if_matrix_cancelled(cancel_event)
        try:
            os.replace(temporary, cache_path)
        except OSError:
            if (cache_path / "manifest.json").exists():
                shutil.rmtree(temporary, ignore_errors=True)
            else:
                raise
    except BaseException:
        _close_matrix_memmaps(mapped)
        shutil.rmtree(temporary, ignore_errors=True)
        raise


def _matrix_binary_layout(
    shape: tuple[int, int],
    matrix_fields: list[str],
    vector_fields: list[str],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], int]:
    time_count = shape[0]
    arrays = [
        ("timestamps", np.dtype(np.int64), (time_count,)),
        ("session_ids", np.dtype(np.int32), (time_count,)),
        ("open", np.dtype(np.float32), shape),
        ("high", np.dtype(np.float32), shape),
        ("low", np.dtype(np.float32), shape),
        ("close", np.dtype(np.float32), shape),
        ("volume", np.dtype(np.float32), shape),
        ("tradable", np.dtype(np.uint8), shape),
        ("limit_up_locked", np.dtype(np.uint8), shape),
        ("limit_down_locked", np.dtype(np.uint8), shape),
    ]
    offset = 0

    def add_spec(dtype: np.dtype, value_shape: tuple[int, ...]) -> dict[str, Any]:
        nonlocal offset
        offset += (-offset) % 64
        spec = {
            "offset": offset,
            "dtype": dtype.str,
            "shape": list(value_shape),
        }
        offset += int(np.prod(value_shape, dtype=np.int64)) * dtype.itemsize
        return spec

    array_specs = {name: add_spec(dtype, value_shape) for name, dtype, value_shape in arrays}
    field_specs = {
        name: add_spec(np.dtype(np.float32), shape)
        for name in matrix_fields
    }
    field_specs.update({
        name: add_spec(np.dtype(np.float32), (shape[1],))
        for name in vector_fields
    })
    return array_specs, field_specs, offset


def _open_matrix_memmap(
    path: Path,
    spec: Mapping[str, Any],
    mapped: list[np.memmap],
) -> np.memmap:
    values = np.memmap(
        path,
        dtype=np.dtype(str(spec["dtype"])),
        mode="r+",
        offset=int(spec["offset"]),
        shape=tuple(int(value) for value in spec["shape"]),
        order="C",
    )
    mapped.append(values)
    return values


def _mask_unseen_staging_core(
    arrays: Mapping[str, np.ndarray],
    fields: Mapping[str, np.ndarray],
    parquet_fields: list[str],
    seen: np.ndarray,
) -> None:
    rows_per_chunk = max(1, (32 * 1024 * 1024) // max(1, seen.shape[1]))
    targets = [
        arrays["open"],
        arrays["high"],
        arrays["low"],
        arrays["close"],
        *(fields[name] for name in parquet_fields),
    ]
    for start in range(0, seen.shape[0], rows_per_chunk):
        stop = min(seen.shape[0], start + rows_per_chunk)
        missing = ~seen[start:stop]
        for target in targets:
            target[start:stop][missing] = np.nan


def _mask_unseen_staging_fields(
    fields: Mapping[str, np.ndarray],
    seen: np.ndarray,
) -> None:
    rows_per_chunk = max(1, (32 * 1024 * 1024) // max(1, seen.shape[1]))
    for start in range(0, seen.shape[0], rows_per_chunk):
        stop = min(seen.shape[0], start + rows_per_chunk)
        missing = ~seen[start:stop]
        for target in fields.values():
            if target.ndim == 2:
                target[start:stop][missing] = np.nan


def _close_matrix_memmaps(mapped: list[np.memmap]) -> None:
    for values in reversed(mapped):
        try:
            values.flush()
        except (OSError, ValueError):
            pass
        mmap_obj = getattr(values, "_mmap", None)
        if mmap_obj is not None:
            try:
                mmap_obj.close()
            except (OSError, ValueError):
                pass


def _scan_matrix_values(
    dataset: pads.Dataset,
    filter_expr,
    actual_dates: list[date],
    actual_symbols: list[str],
    arrays: Mapping[str, np.ndarray],
    fields: Mapping[str, np.ndarray],
    parquet_fields: list[str],
    seen: np.ndarray,
    *,
    batch_size: int,
    cancel_event: threading.Event | None = None,
) -> None:
    date_to_id = {value: index for index, value in enumerate(actual_dates)}
    symbol_to_id = {value: index for index, value in enumerate(actual_symbols)}
    scan_columns = [
        "symbol",
        "date",
        "open",
        "high",
        "low",
        "close",
        "volume",
        *parquet_fields,
    ]
    scanner = dataset.scanner(
        columns=scan_columns,
        filter=filter_expr,
        batch_size=int(batch_size),
        use_threads=True,
    )
    flat_seen = seen.ravel()
    asset_count = len(actual_symbols)
    scan_targets = {
        "open": arrays["open"],
        "high": arrays["high"],
        "low": arrays["low"],
        "close": arrays["close"],
        "volume": arrays["volume"],
        **{name: fields[name] for name in parquet_fields},
    }
    for batch in scanner.to_batches():
        _raise_if_matrix_cancelled(cancel_event)
        time_ids = _arrow_axis_ids(_batch_column(batch, "date"), date_to_id)
        asset_ids = _arrow_axis_ids(_batch_column(batch, "symbol"), symbol_to_id)
        flat_ids = time_ids.astype(np.int64) * asset_count + asset_ids
        if np.unique(flat_ids).size != flat_ids.size or flat_seen[flat_ids].any():
            raise ValueError("MarketDataMatrix requires unique date/symbol rows")
        flat_seen[flat_ids] = True
        for name, target in scan_targets.items():
            values = _arrow_float_values(
                _batch_column(batch, name),
                null_fill=0.0 if name == "volume" else np.nan,
            )
            target[time_ids, asset_ids] = values


class _MatrixDerived(NamedTuple):
    names: list[str]
    latest_limits: Mapping[str, np.ndarray]
    is_st: np.ndarray | None
    st_point_in_time: bool
    listing_dates: tuple[date | None, ...] | None
    trading_calendar: tuple[date, ...] | None
    raw_close_synthesized: bool = False


def _populate_matrix_derived_arrays(
    actual_symbols: list[str],
    arrays: Mapping[str, np.ndarray],
    fields: dict[str, np.ndarray],
    wanted_fields: frozenset[str],
    instruments: pl.DataFrame | None,
    seen: np.ndarray,
    *,
    parquet_fields: list[str],
    vector_fields: list[str],
    trading_dates: Sequence[date] | None = None,
    share_history: pl.DataFrame | None = None,
    data_dir: Path | None = None,
    trading_calendar: tuple[date, ...] | None = None,
    raw_close_status: str = "missing",
    allow_close_fallback: bool = True,
) -> _MatrixDerived:
    instrument_wanted = set(wanted_fields)
    if "turnover_rate" in wanted_fields and "turnover_rate" not in fields:
        instrument_wanted.add("float_shares")
    share_out = fields.get("total_shares")
    if (
        share_out is None
        or share_out.ndim != 2
        or share_out.shape != seen.shape
    ):
        share_out = None
    names, instrument_fields, latest_limits = _instrument_axis_values(
        actual_symbols,
        instrument_wanted,
        instruments,
        time_count=seen.shape[0],
        trading_dates=trading_dates,
        share_history=share_history,
        total_shares_out=share_out,
    )
    for name, values in instrument_fields.items():
        # 按日总股本直接写进预分配矩阵, 避免再复制一整块 time × asset。
        if values is fields.get(name):
            _mask_unseen_staging_fields({name: values}, seen)
            continue
        if name in parquet_fields:
            continue
        if name not in fields:
            fields[name] = values
            continue
        if name in vector_fields:
            fields[name][:] = values[0]
        else:
            np.copyto(fields[name], values, where=seen)
    raw_close_synthesized = False
    if "raw_close" in wanted_fields and "raw_close" not in parquet_fields:
        if raw_close_status == "null_only":
            # 全部分区 raw_close 均为显式 Null 全空列时保持全 NaN，与 Polars 面板路径一致不回退 close。
            fields["raw_close"].fill(np.nan)
        elif allow_close_fallback:
            _warn_raw_close_fallback_once("load_direct_matrix")
            np.copyto(fields["raw_close"], arrays["close"])
            raw_close_synthesized = True
        else:
            fields["raw_close"].fill(np.nan)
    if "turnover_rate" in wanted_fields and "turnover_rate" not in parquet_fields:
        float_shares = fields.get("float_shares")
        if float_shares is None:
            # 非股票资产 (etf/index) 无股本数据: instruments 无 float_shares 列,
            # 也无法从 parquet 读到 turnover_rate (数据源不提供, ETF 无换手率口径)。
            # 此时矩阵中该字段保持全 NaN 列 (matrix_fields 已占位), 与运行期
            # _optional_field 的降级语义一致, 供不需要换手率的策略正常回测。
            # 若本应有股本 (vector_fields 含 float_shares) 却取不到值, 才是数据
            # 异常, 由 _resolve_matrix_storage_fields 的 vector 装载路径显式失败。
            if "float_shares" in vector_fields:
                raise ValueError("matrix turnover_rate requires float_shares")
            logger.debug(
                "turnover_rate unavailable (asset has no float_shares); keeping NaN column"
            )
        else:
            _write_turnover_rate_matrix(
                fields["turnover_rate"],
                arrays["volume"],
                float_shares,
            )
    is_st, st_point_in_time = _st_matrix_for_dates(
        trading_dates or [],
        actual_symbols,
        data_dir,
        names=names,
    )
    listing_dates = listing_dates_for_symbols(actual_symbols, instruments)
    return _MatrixDerived(
        names,
        latest_limits,
        is_st,
        st_point_in_time,
        listing_dates,
        trading_calendar,
        raw_close_synthesized,
    )


def _st_matrix_for_dates(
    trading_dates: Sequence[date],
    symbols: Sequence[str],
    data_dir: Path | None,
    *,
    names: Sequence[str] | None = None,
) -> tuple[np.ndarray | None, bool]:
    """有 st_history 时返回逐日矩阵; 文件缺失时告警并交给名称回退。

    baostock 不覆盖北交所, .BJ 列按当前名称整段标记 (与旧口径一致)。
    """
    if data_dir is None or not trading_dates or not symbols:
        return None, False
    history = load_st_history(data_dir)
    if history is None:
        return None, False
    matrix = build_st_matrix(trading_dates, symbols, history)
    if names is not None and len(names) == len(symbols):
        for asset_id, (symbol, name) in enumerate(zip(symbols, names, strict=True)):
            text = str(name or "").upper()
            if str(symbol).upper().endswith(".BJ") and ("ST" in text or "退" in text):
                matrix[:, asset_id] = True
    return matrix, True


def _local_trading_calendar(root: Path) -> tuple[date, ...]:
    found: list[date] = []
    for partition in root.glob("date=*"):
        try:
            found.append(date.fromisoformat(partition.name.removeprefix("date=")))
        except ValueError:
            continue
    return tuple(sorted(found))


def _readonly_optional(values: np.ndarray | None) -> np.ndarray | None:
    if values is None:
        return None
    values.flags.writeable = False
    return values


def _write_turnover_rate_matrix(
    target: np.ndarray,
    volume: np.ndarray,
    float_shares: np.ndarray,
) -> None:
    shares = (
        float_shares
        if float_shares.ndim == 2
        else np.broadcast_to(float_shares.reshape(1, -1), volume.shape)
    )
    rows_per_chunk = max(1, (32 * 1024 * 1024) // max(1, volume.shape[1] * 4))
    for start in range(0, volume.shape[0], rows_per_chunk):
        stop = min(volume.shape[0], start + rows_per_chunk)
        out = target[start:stop]
        np.multiply(volume[start:stop], np.float32(10_000.0), out=out)
        shares_chunk = shares[start:stop]
        valid = np.isfinite(shares_chunk) & (shares_chunk != 0)
        np.divide(
            out,
            shares_chunk,
            out=out,
            where=valid,
        )
        out[~valid] = np.nan


def _write_tradable_matrix(
    target: np.ndarray,
    open_: np.ndarray,
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    volume: np.ndarray,
) -> None:
    rows_per_chunk = max(1, (32 * 1024 * 1024) // max(1, open_.shape[1] * 4))
    for start in range(0, open_.shape[0], rows_per_chunk):
        stop = min(open_.shape[0], start + rows_per_chunk)
        values = (
            np.isfinite(open_[start:stop])
            & np.isfinite(high[start:stop])
            & np.isfinite(low[start:stop])
            & np.isfinite(close[start:stop])
            & np.isfinite(volume[start:stop])
            & (volume[start:stop] > 0)
        )
        target[start:stop] = values.astype(np.uint8, copy=False)


def _matrix_time_axes(actual_dates: list[date]) -> tuple[np.ndarray, np.ndarray]:
    epoch = date(1970, 1, 1)
    timestamps = np.asarray(
        [(value - epoch).days * 86_400_000 for value in actual_dates],
        dtype=np.int64,
    )
    return timestamps, np.arange(len(actual_dates), dtype=np.int32)


def _matrix_disk_cache_path(
    cache_root: Path,
    parquet_root: Path,
    start: date,
    end: date,
    field_columns: frozenset[str],
    symbols: tuple[str, ...] | None,
    source_partitions: Mapping[str, str],
    instrument_fingerprint: str,
    profile_generation: str,
    source_generation: str | None,
    st_history_token: str,
    *,
    allow_close_fallback: bool = True,
) -> Path:
    payload = {
        "version": _DIRECT_MATRIX_LOADER_VERSION,
        "parquet_root": str(parquet_root.resolve()),
        "coverage_start": start.isoformat(),
        "coverage_end": end.isoformat(),
        "fields": sorted(field_columns),
        "symbols": symbols,
        "source_partitions": dict(source_partitions),
        "instrument_fingerprint": instrument_fingerprint,
        "profile_generation": str(profile_generation),
        "source_generation": source_generation,
        "st_history_fingerprint": st_history_token,
        "allow_close_fallback": bool(allow_close_fallback),
    }
    digest = hashlib.blake2b(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"),
        digest_size=20,
    )
    return cache_root / f"v{_DIRECT_MATRIX_LOADER_VERSION}-{digest.hexdigest()}"


def _partition_fingerprints(
    root: Path,
    start: date,
    end: date,
    *,
    include_predecessor: bool = False,
    skip: frozenset[date] = frozenset(),
) -> dict[str, str]:
    selected: list[tuple[date, Path]] = []
    predecessor: tuple[date, Path] | None = None
    for partition in root.glob("date=*"):
        try:
            partition_date = date.fromisoformat(partition.name.removeprefix("date="))
        except ValueError:
            continue
        if partition_date in skip:
            continue
        if partition_date < start:
            if predecessor is None or partition_date > predecessor[0]:
                predecessor = (partition_date, partition)
            continue
        if partition_date <= end:
            selected.append((partition_date, partition))
    if include_predecessor and predecessor is not None:
        selected.append(predecessor)
    result: dict[str, str] = {}
    for partition_date, partition in sorted(selected):
        digest = hashlib.blake2b(digest_size=20)
        files = sorted(partition.rglob("*.parquet"))
        if not files:
            continue
        for path in files:
            stat = path.stat()
            digest.update(str(path.relative_to(root)).encode("utf-8"))
            digest.update(int(stat.st_size).to_bytes(8, "little", signed=False))
            digest.update(int(stat.st_mtime_ns).to_bytes(8, "little", signed=False))
        result[partition_date.isoformat()] = digest.hexdigest()
    return result


def _partition_date_bounds(
    root: Path,
    *,
    skip: frozenset[date] = frozenset(),
) -> tuple[date | None, date | None]:
    earliest: date | None = None
    latest: date | None = None
    for partition in root.glob("date=*"):
        try:
            value = date.fromisoformat(partition.name.removeprefix("date="))
        except ValueError:
            continue
        if value in skip:
            continue
        if earliest is None or value < earliest:
            earliest = value
        if latest is None or value > latest:
            latest = value
    return earliest, latest


def _latest_partition_date(root: Path) -> date | None:
    return _partition_date_bounds(root)[1]


def _instrument_fingerprint(instruments: pl.DataFrame | None) -> bytes:
    if instruments is None or instruments.is_empty() or "symbol" not in instruments.columns:
        return b"no-instruments"
    columns = [
        name
        for name in (
            "symbol",
            "name",
            "total_shares",
            "float_shares",
            "limit_up",
            "limit_down",
            "listing_date",
            "list_date",
        )
        if name in instruments.columns
    ]
    payload = instruments.select(columns).sort("symbol").to_dicts()
    return hashlib.blake2b(
        json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"),
        digest_size=20,
    ).digest()


def _find_covering_matrix_cache(
    root: Path,
    parquet_root: Path,
    start: date,
    end: date,
    requested_fields: frozenset[str],
    symbols: tuple[str, ...] | None,
    source_partitions: Mapping[str, str],
    instrument_fingerprint: str,
    source_generation: str | None,
    st_history_token: str,
    *,
    allow_close_fallback: bool = True,
) -> tuple[Path, str] | None:
    matches: list[tuple[int, int, Path, str]] = []
    for path in root.glob(f"v{_DIRECT_MATRIX_LOADER_VERSION}-*"):
        manifest_path = path / "manifest.json"
        if not manifest_path.exists():
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if int(manifest.get("version", -1)) != _DIRECT_MATRIX_LOADER_VERSION:
                continue
            if bool(manifest.get("allow_close_fallback", True)) != bool(allow_close_fallback):
                continue
            if manifest.get("parquet_root") != str(parquet_root.resolve()):
                continue
            if manifest.get("symbols_request") != (None if symbols is None else list(symbols)):
                continue
            if manifest.get("instrument_fingerprint") != instrument_fingerprint:
                continue
            if manifest.get("st_history_fingerprint") != st_history_token:
                continue
            if source_generation is not None:
                if manifest.get("source_generation") != source_generation:
                    continue
            cached_start = date.fromisoformat(str(manifest["coverage_start"]))
            cached_end = date.fromisoformat(str(manifest["coverage_end"]))
            if cached_start > start or cached_end < end:
                continue
            cached_fields = frozenset(str(name) for name in manifest["cache_field_columns"])
            if not requested_fields.issubset(cached_fields):
                continue
            cached_partitions = manifest.get("source_partitions", {})
            if source_generation is None:
                relevant_partitions = {
                    key: value
                    for key, value in source_partitions.items()
                    if date.fromisoformat(key) >= cached_start
                }
                if any(
                    cached_partitions.get(key) != value
                    for key, value in relevant_partitions.items()
                ):
                    continue
            storage = path / str(manifest.get("storage", "matrix.bin"))
            size = storage.stat().st_size
            exact = (
                cached_start == start
                and cached_end == end
                and cached_fields == requested_fields
            )
            matches.append((size, -path.stat().st_mtime_ns, path, "exact" if exact else "covering"))
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            continue
    if not matches:
        return None
    _size, _mtime, path, status = min(matches)
    return path, status


class _MatrixDiskCacheLease:
    def __init__(self, path: Path) -> None:
        self.path = str(path)
        with _MATRIX_DISK_CACHE_LOCK:
            _MATRIX_DISK_CACHE_LEASES[self.path] = (
                _MATRIX_DISK_CACHE_LEASES.get(self.path, 0) + 1
            )

    def __del__(self) -> None:
        path = self.path
        should_delete = False
        with _MATRIX_DISK_CACHE_LOCK:
            remaining = _MATRIX_DISK_CACHE_LEASES.get(path, 0) - 1
            if remaining > 0:
                _MATRIX_DISK_CACHE_LEASES[path] = remaining
            else:
                _MATRIX_DISK_CACHE_LEASES.pop(path, None)
                should_delete = path in _MATRIX_DISK_CACHE_PENDING_DELETE
        if should_delete:
            _try_delete_matrix_cache_path(Path(path))


def _try_delete_matrix_cache_path(path: Path) -> bool:
    try:
        shutil.rmtree(path)
    except OSError as exc:
        logger.debug("matrix disk cache prune skipped %s: %s", path, exc)
        with _MATRIX_DISK_CACHE_LOCK:
            _MATRIX_DISK_CACHE_PENDING_DELETE.add(str(path))
        return False
    with _MATRIX_DISK_CACHE_LOCK:
        _MATRIX_DISK_CACHE_PENDING_DELETE.discard(str(path))
    return True


def _load_market_data_matrix_cache(
    path: Path,
    *,
    cache_status: str,
) -> MarketDataMatrix:
    manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
    if int(manifest["version"]) != _DIRECT_MATRIX_LOADER_VERSION:
        raise ValueError("matrix disk cache version mismatch")
    storage_path = path / str(manifest["storage"])

    def load_array(spec: Mapping[str, Any]) -> np.ndarray:
        values = np.memmap(
            storage_path,
            dtype=np.dtype(str(spec["dtype"])),
            mode="r",
            offset=int(spec["offset"]),
            shape=tuple(int(value) for value in spec["shape"]),
            order="C",
        )
        values.flags.writeable = False
        return values

    arrays = {name: load_array(spec) for name, spec in manifest["arrays"].items()}
    stored_fields = {name: load_array(spec) for name, spec in manifest["fields"].items()}
    shape = arrays["open"].shape
    if any(
        values.shape != shape
        for name, values in arrays.items()
        if name not in {"timestamps", "session_ids"}
    ):
        raise ValueError("matrix disk cache contains inconsistent array shapes")
    if any(
        values.shape not in {shape, (shape[1],)}
        for values in stored_fields.values()
    ):
        raise ValueError("matrix disk cache contains inconsistent field shapes")
    vector_field_names = frozenset(
        name
        for name, values in stored_fields.items()
        if values.shape == (shape[1],)
    )
    fields = {
        name: (
            values
            if values.shape == shape
            else np.broadcast_to(values.reshape(1, -1), shape)
        )
        for name, values in stored_fields.items()
    }
    _make_read_only(*fields.values())
    os.utime(path, None)
    is_st, st_point_in_time, listing_dates, trading_calendar = _pit_state_from_manifest(manifest)
    return MarketDataMatrix(
        timestamps=arrays["timestamps"],
        timestamp_labels=tuple(str(value) for value in manifest["timestamp_labels"]),
        session_ids=arrays["session_ids"],
        symbols=tuple(str(value) for value in manifest["symbols"]),
        names=tuple(str(value) for value in manifest["names"]),
        open=arrays["open"],
        high=arrays["high"],
        low=arrays["low"],
        close=arrays["close"],
        volume=arrays["volume"],
        tradable=arrays["tradable"],
        limit_up_locked=arrays["limit_up_locked"],
        limit_down_locked=arrays["limit_down_locked"],
        fields=MappingProxyType(fields),
        cache_status=cache_status,
        cache_path=str(path),
        cache_lease=_MatrixDiskCacheLease(path),
        vector_fields=vector_field_names,
        cache_timing_ms=MappingProxyType({
            str(name): float(value)
            for name, value in manifest.get("build_timing_ms", {}).items()
        }),
        raw_close_synthesized=bool(manifest.get("raw_close_synthesized", False)),
        is_st=is_st,
        st_point_in_time=st_point_in_time,
        listing_dates=listing_dates,
        trading_calendar=trading_calendar,
    )


def _pit_state_from_manifest(
    manifest: Mapping[str, Any],
) -> tuple[np.ndarray | None, bool, tuple[date | None, ...] | None, tuple[date, ...] | None]:
    """磁盘缓存不存 ST 矩阵, 按清单里的指纹对应的区间表重建。"""
    point = bool(manifest.get("st_point_in_time", False))
    listing_raw = manifest.get("listing_dates") or None
    listing = None
    if listing_raw:
        listing = tuple(
            None if value is None else date.fromisoformat(str(value))
            for value in listing_raw
        )
    calendar_raw = manifest.get("trading_calendar") or ()
    calendar = tuple(date.fromisoformat(str(value)) for value in calendar_raw) or None
    if not point:
        return None, False, listing, calendar
    labels = manifest.get("timestamp_labels") or []
    symbols = [str(value) for value in manifest.get("symbols") or []]
    trading_dates = [date.fromisoformat(str(value)[:10]) for value in labels]
    data_dir = Path(str(manifest.get("parquet_root") or "")).parent
    is_st, restored = _st_matrix_for_dates(
        trading_dates,
        symbols,
        data_dir,
        names=[str(value) for value in manifest.get("names") or []],
    )
    if not restored:
        return None, False, listing, calendar
    return _readonly_optional(is_st), True, listing, calendar


def _slice_and_project_market_data_matrix(
    market: MarketDataMatrix,
    start: date,
    end: date,
    requested_fields: frozenset[str],
) -> MarketDataMatrix:
    labels = market.timestamp_labels
    start_label = start.isoformat()
    end_label = end.isoformat()
    start_id = 0
    while start_id < len(labels) and labels[start_id] < start_label:
        start_id += 1
    stop_id = start_id
    while stop_id < len(labels) and labels[stop_id] <= end_label:
        stop_id += 1
    if start_id >= stop_id:
        raise ValueError("matrix parquet range contains no market data")
    sliced = slice_market_data_matrix(market, start_id, stop_id)
    missing = requested_fields - set(sliced.fields)
    if missing:
        raise ValueError(f"matrix disk cache missing requested fields: {sorted(missing)}")
    projected_values: dict[str, np.ndarray] = {}
    for name in sorted(requested_fields):
        values = sliced.fields[name]
        if name in sliced.vector_fields:
            values = np.where(np.isfinite(sliced.close), values, np.nan).astype(
                np.float32,
                copy=False,
            )
            values.flags.writeable = False
        projected_values[name] = values
    projected = MappingProxyType(projected_values)
    return MarketDataMatrix(
        timestamps=sliced.timestamps,
        timestamp_labels=sliced.timestamp_labels,
        session_ids=sliced.session_ids,
        symbols=sliced.symbols,
        names=sliced.names,
        open=sliced.open,
        high=sliced.high,
        low=sliced.low,
        close=sliced.close,
        volume=sliced.volume,
        tradable=sliced.tradable,
        limit_up_locked=sliced.limit_up_locked,
        limit_down_locked=sliced.limit_down_locked,
        fields=projected,
        cache_status=sliced.cache_status,
        cache_path=sliced.cache_path,
        cache_lease=sliced.cache_lease,
        vector_fields=frozenset(),
        volume_observed=sliced.volume_observed,
        raw_close_synthesized=bool(sliced.raw_close_synthesized and "raw_close" in projected_values),
        cache_timing_ms=sliced.cache_timing_ms,
        is_st=sliced.is_st,
        st_point_in_time=sliced.st_point_in_time,
        listing_dates=sliced.listing_dates,
        trading_calendar=sliced.trading_calendar,
    )


def _prune_matrix_disk_cache(
    root: Path,
    *,
    keep: Path,
    max_bytes: int,
    current_source_generation: str | None = None,
) -> None:
    if max_bytes <= 0:
        raise ValueError("matrix disk cache max_bytes must be positive")
    with _MATRIX_DISK_CACHE_LOCK:
        pending = [Path(value) for value in _MATRIX_DISK_CACHE_PENDING_DELETE]
    for path in pending:
        with _MATRIX_DISK_CACHE_LOCK:
            leased = _MATRIX_DISK_CACHE_LEASES.get(str(path), 0) > 0
        if not leased:
            _try_delete_matrix_cache_path(path)

    entries: list[tuple[Path, int, int]] = []
    for path in root.glob("v*-*"):
        if not path.is_dir():
            continue
        try:
            size = sum(item.stat().st_size for item in path.rglob("*") if item.is_file())
            entries.append((path, size, path.stat().st_mtime_ns))
        except OSError:
            continue
    if current_source_generation is not None:
        try:
            keep_manifest = json.loads(
                (keep / "manifest.json").read_text(encoding="utf-8")
            )
            keep_parquet_root = keep_manifest.get("parquet_root")
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            keep_parquet_root = None
        for path, _size, _mtime in list(entries):
            if path == keep:
                continue
            try:
                manifest = json.loads(
                    (path / "manifest.json").read_text(encoding="utf-8")
                )
                same_universe = (
                    keep_parquet_root is not None
                    and manifest.get("parquet_root") == keep_parquet_root
                    and manifest.get("symbols_request") is None
                )
                old_generation = manifest.get("source_generation") != current_source_generation
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                same_universe = False
                old_generation = False
            if not (same_universe and old_generation):
                continue
            with _MATRIX_DISK_CACHE_LOCK:
                leased = _MATRIX_DISK_CACHE_LEASES.get(str(path), 0) > 0
                if leased:
                    _MATRIX_DISK_CACHE_PENDING_DELETE.add(str(path))
            if not leased:
                _try_delete_matrix_cache_path(path)
        entries = [entry for entry in entries if entry[0] == keep or entry[0].exists()]
    total = sum(size for _path, size, _mtime in entries)
    for path, size, _mtime in sorted(entries, key=lambda item: item[2]):
        if total <= max_bytes:
            break
        if path == keep:
            continue
        with _MATRIX_DISK_CACHE_LOCK:
            leased = _MATRIX_DISK_CACHE_LEASES.get(str(path), 0) > 0
            if leased:
                _MATRIX_DISK_CACHE_PENDING_DELETE.add(str(path))
        if leased:
            continue
        if _try_delete_matrix_cache_path(path):
            total -= size


def _matrix_axis_cache_path(
    cache_root: Path,
    parquet_root: Path,
    start: date,
    end: date,
    symbols: tuple[str, ...] | None,
) -> Path:
    payload = json.dumps(
        {
            "root": str(parquet_root.resolve()),
            "start": start.isoformat(),
            "end": end.isoformat(),
            "symbols": symbols,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.blake2b(payload.encode("utf-8"), digest_size=16).hexdigest()
    return cache_root / f".axes-v{_MATRIX_AXIS_INDEX_VERSION}-{digest}.json"


def _load_or_build_matrix_axes(
    dataset: pads.Dataset,
    parquet_root: Path,
    start: date,
    end: date,
    symbols: tuple[str, ...] | None,
    source_partitions: Mapping[str, str],
    filter_expr,
    *,
    batch_size: int,
    cache_root: Path,
    cancel_event: threading.Event | None = None,
) -> tuple[list[date], list[str]]:
    _raise_if_matrix_cancelled(cancel_event)
    path = _matrix_axis_cache_path(cache_root, parquet_root, start, end, symbols)
    previous: dict[str, Any] | None = None
    if path.exists():
        try:
            previous = json.loads(path.read_text(encoding="utf-8"))
            if (
                int(previous.get("version", -1)) == _MATRIX_AXIS_INDEX_VERSION
                and previous.get("source_partitions") == dict(source_partitions)
            ):
                return (
                    [date.fromisoformat(value) for value in previous["dates"]],
                    [str(value) for value in previous["symbols"]],
                )
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            previous = None

    if previous is not None:
        previous_partitions = previous.get("source_partitions", {})
        changed_labels = {
            value
            for value, fingerprint in source_partitions.items()
            if previous_partitions.get(value) != fingerprint
        }
        removed_labels = set(previous_partitions) - set(source_partitions)
        rewritten_labels = {
            value for value in changed_labels if value in previous_partitions
        }
        if removed_labels or rewritten_labels:
            actual_dates, actual_symbols = _collect_parquet_axes(
                dataset,
                filter_expr,
                batch_size=batch_size,
                cancel_event=cancel_event,
            )
            changed_labels = set()
            retained_dates = {value.isoformat() for value in actual_dates}
        else:
            retained_dates = {
                str(value)
                for value in previous.get("dates", [])
                if str(value) in source_partitions and str(value) not in changed_labels
            }
            actual_symbols = sorted({str(value) for value in previous.get("symbols", [])})
        if changed_labels:
            changed_dates = [date.fromisoformat(value) for value in sorted(changed_labels)]
            changed_filter = _matrix_filter_expression(
                min(changed_dates),
                max(changed_dates),
                symbols,
            ) & pads.field("date").isin(changed_dates)
            scanner = dataset.scanner(
                columns=["date", "symbol"],
                filter=changed_filter,
                batch_size=int(batch_size),
                use_threads=True,
            )
            symbols_set = set(actual_symbols)
            for batch in scanner.to_batches():
                _raise_if_matrix_cancelled(cancel_event)
                retained_dates.update(
                    value.isoformat()
                    for value in pc.unique(_batch_column(batch, "date")).to_pylist()
                )
                symbols_set.update(
                    str(value)
                    for value in pc.unique(_batch_column(batch, "symbol")).to_pylist()
                )
            actual_symbols = sorted(symbols_set)
        actual_dates = [date.fromisoformat(value) for value in sorted(retained_dates)]
    else:
        actual_dates, actual_symbols = _collect_parquet_axes(
            dataset,
            filter_expr,
            batch_size=batch_size,
            cancel_event=cancel_event,
        )

    _raise_if_matrix_cancelled(cancel_event)
    payload = {
        "version": _MATRIX_AXIS_INDEX_VERSION,
        "source_partitions": dict(source_partitions),
        "dates": [value.isoformat() for value in actual_dates],
        "symbols": list(actual_symbols),
    }
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    os.replace(temporary, path)
    return actual_dates, actual_symbols


def _collect_parquet_axes(
    dataset: pads.Dataset,
    filter_expr,
    *,
    batch_size: int,
    cancel_event: threading.Event | None = None,
) -> tuple[list[date], list[str]]:
    dates: set[date] = set()
    symbols: set[str] = set()
    scanner = dataset.scanner(
        columns=["date", "symbol"],
        filter=filter_expr,
        batch_size=int(batch_size),
        use_threads=True,
    )
    for batch in scanner.to_batches():
        _raise_if_matrix_cancelled(cancel_event)
        dates.update(pc.unique(_batch_column(batch, "date")).to_pylist())
        symbols.update(
            str(value)
            for value in pc.unique(_batch_column(batch, "symbol")).to_pylist()
        )
    return sorted(dates), sorted(symbols)


def _arrow_axis_ids(values: pa.Array, mapping: Mapping[Any, int]) -> np.ndarray:
    encoded = pc.dictionary_encode(values)
    dictionary_ids = np.asarray(
        [mapping[value] for value in encoded.dictionary.to_pylist()],
        dtype=np.int32,
    )
    indices = encoded.indices.to_numpy(zero_copy_only=False)
    return dictionary_ids[np.asarray(indices, dtype=np.int32)]


def _batch_column(batch: pa.RecordBatch, name: str) -> pa.Array:
    return batch.column(batch.schema.get_field_index(name))


def _arrow_float_values(values: pa.Array, *, null_fill: float) -> np.ndarray:
    casted = pc.cast(values, pa.float32(), safe=False)
    if casted.null_count:
        casted = pc.fill_null(casted, pa.scalar(null_fill, type=pa.float32()))
    result = np.array(
        casted.to_numpy(zero_copy_only=False),
        dtype=np.float32,
        copy=True,
    )
    replacement = np.float32(null_fill)
    result[~np.isfinite(result)] = replacement
    return result


def _arrow_numeric(value_type: pa.DataType) -> bool:
    return bool(
        pa.types.is_integer(value_type)
        or pa.types.is_floating(value_type)
        or pa.types.is_decimal(value_type)
    )


def _share_history_path(parquet_root: Path) -> Path:
    return Path(parquet_root).parent / "financials" / "shares" / "part.parquet"


def _share_history_fingerprint(parquet_root: Path) -> str:
    path = _share_history_path(parquet_root)
    try:
        stat = path.stat()
    except OSError:
        return "missing"
    return f"{stat.st_size}:{stat.st_mtime_ns}"


def _load_matrix_share_history(parquet_root: Path) -> pl.DataFrame | None:
    """读取财务股本里按日总股本要用的列。未同步时返回 None, 不告警。

    严格按公告日生效 (CONTRIBUTING §3.4): 整列缺 ``announce_date`` 时历史不可用,
    返回 None 走 instruments 当前股本回退, 并只告警一次。
    """
    path = _share_history_path(parquet_root)
    if not path.exists():
        return None
    try:
        schema_names = set(pl.scan_parquet(path).collect_schema().names())
        if not {"symbol", "period_end", "total_shares"} <= schema_names:
            logger.warning("matrix share history missing total_shares columns: %s", path)
            return None
        if "announce_date" not in schema_names:
            _warn_missing_announce_date_once()
            return None
        columns = ["symbol", "period_end", "total_shares", "announce_date"]
        return pl.read_parquet(path, columns=columns)
    except (OSError, ValueError, pl.exceptions.PolarsError) as exc:
        logger.warning("matrix share history unreadable %s: %s", path, exc)
        return None


def _share_date_expr(column: str, schema: Mapping[str, pl.DataType]) -> pl.Expr:
    dtype = schema[column]
    if dtype in (pl.Utf8, pl.String):
        return pl.col(column).str.slice(0, 10).str.to_date(strict=False)
    if isinstance(dtype, pl.Datetime):
        return pl.col(column).dt.date()
    return pl.col(column).cast(pl.Date, strict=False)


def _total_share_events(history: pl.DataFrame, symbols: Sequence[str]) -> pl.DataFrame | None:
    """按可用日压缩成每个 (symbol, 可用日) 的最后一条总股本。

    可用日是 period_end 与 announce_date 中较晚的那个: 报告期还没结束,
    或者公告还没发布, 这条股本都不能进当天的回测。公告日为空的行直接丢弃,
    绝不回退到 period_end (否则年报 12-31 会在次年公告前泄露, CONTRIBUTING §3.4)。
    整列缺 announce_date 时历史不可用, 返回 None 由调用方回退 instruments 股本。

    注意: 丢弃缺公告日的早期行会把首条有效记录后移, 从而拉长
    「早于首条有效记录用最早已知值」的前向回填窗口。
    """
    if history.is_empty() or not {"symbol", "period_end", "total_shares"} <= set(history.columns):
        return None
    if "announce_date" not in history.columns:
        _warn_missing_announce_date_once()
        return None
    schema = history.schema
    period = _share_date_expr("period_end", schema)
    announce = _share_date_expr("announce_date", schema)
    available = pl.max_horizontal(period, announce)
    projected = history.select(
        pl.col("symbol").cast(pl.Utf8).alias("symbol"),
        available.alias("_available"),
        period.alias("_period_end"),
        pl.col("total_shares").cast(pl.Float64, strict=False).alias("total_shares"),
        announce.alias("_announce_date"),
    )
    requested = projected.filter(
        pl.col("symbol").is_not_null() & pl.col("symbol").is_in(list(symbols))
    )
    dropped = requested.filter(pl.col("_announce_date").is_null())
    dropped_rows = dropped.height
    dropped_symbols = dropped.get_column("symbol").n_unique()
    if dropped_rows > 0:
        _warn_dropped_null_announce_once(dropped_rows, dropped_symbols)
    events = (
        requested.filter(
            pl.col("_announce_date").is_not_null()
            & pl.col("_available").is_not_null()
            & pl.col("total_shares").is_not_null()
            & (pl.col("total_shares") > 0)
        )
        .sort(["symbol", "_available", "_period_end"])
        .unique(subset=["symbol", "_available"], keep="last")
        .with_columns(pl.col("_available").dt.epoch("d").cast(pl.Int32).alias("_ord"))
        .select("symbol", "_ord", "total_shares")
        .sort(["symbol", "_ord"])
    )
    if events.is_empty():
        _warn_empty_share_events_once(dropped_rows, dropped_symbols)
        return None
    return events


def _forward_fill_share_column(column: np.ndarray, start: int) -> None:
    segment = column[start:]
    positions = np.arange(segment.size, dtype=np.int32)
    chosen = np.where(np.isfinite(segment), positions, np.int32(0))
    np.maximum.accumulate(chosen, out=chosen)
    segment[:] = segment[chosen]


def _write_asof_total_shares(
    out: np.ndarray,
    symbols: list[str],
    trading_dates: Sequence[date],
    history: pl.DataFrame,
    fallback: np.ndarray,
) -> bool:
    """把当时已知的总股本前向填充进 ``out`` (time × asset)。

    某个交易日用「可用日 <= 该日」的最新一条。可用日当天若是交易日, 当天就用
    新股本。可用日落在非交易日时, 从其后第一个交易日起生效。

    早于该股票最早一条记录的交易日, 没有当时已经公开的股本。这时回退到
    **最早一条已知总股本**, 而不是 instruments 里的最新股本, 避免把之后的
    增发或送转提前用到上市初期。财务表里完全没有记录的股票才用 fallback
    (instruments 当前总股本, 或缺失时为 NaN)。

    注意: 缺公告日被丢弃的早期行会把首条有效记录后移, 拉长
    「早于首条有效记录用最早已知值」的回填窗口, 最早已知值可能来自更晚的报告期。
    """
    events = _total_share_events(history, symbols)
    if events is None:
        return False
    epoch = date(1970, 1, 1)
    date_ords = np.asarray(
        [(value - epoch).days for value in trading_dates],
        dtype=np.int32,
    )
    symbol_to_id = {symbol: index for index, symbol in enumerate(symbols)}
    out[:] = fallback.reshape(1, -1)
    grouped = events.group_by("symbol", maintain_order=True).agg(
        pl.col("_ord"),
        pl.col("total_shares"),
    )
    for symbol, ords, shares in grouped.iter_rows():
        asset_id = symbol_to_id.get(str(symbol))
        if asset_id is None:
            continue
        ord_values = np.asarray(ords, dtype=np.int32)
        share_values = np.asarray(shares, dtype=np.float32)
        if ord_values.size == 0:
            continue
        order = np.argsort(ord_values, kind="mergesort")
        ord_values = ord_values[order]
        share_values = share_values[order]
        column = out[:, asset_id]
        positions = np.searchsorted(date_ords, ord_values, side="left")
        in_window = positions < date_ords.size
        if not np.any(in_window):
            column[:] = share_values[0]
            continue
        column[:] = np.nan
        in_pos = positions[in_window]
        in_shares = share_values[in_window]
        for pos, value in zip(in_pos, in_shares, strict=True):
            column[int(pos)] = value
        first_idx = int(in_pos[0])
        if first_idx > 0:
            column[:first_idx] = share_values[0]
        _forward_fill_share_column(column, first_idx)
    return True


def _instrument_axis_values(
    symbols: list[str],
    wanted_fields: set[str],
    instruments: pl.DataFrame | None,
    *,
    time_count: int,
    trading_dates: Sequence[date] | None = None,
    share_history: pl.DataFrame | None = None,
    total_shares_out: np.ndarray | None = None,
) -> tuple[list[str], dict[str, np.ndarray], dict[str, np.ndarray]]:
    names = [""] * len(symbols)
    fields: dict[str, np.ndarray] = {}
    limits = {
        "limit_up": np.full(len(symbols), np.nan, dtype=np.float32),
        "limit_down": np.full(len(symbols), np.nan, dtype=np.float32),
    }
    if instruments is None or instruments.is_empty() or "symbol" not in instruments.columns:
        return names, fields, limits

    by_symbol = {
        str(row["symbol"]): row
        for row in instruments.unique(subset=["symbol"]).iter_rows(named=True)
    }
    numeric_fields = [
        name
        for name in sorted(wanted_fields)
        if name in instruments.columns and instruments[name].dtype.is_numeric()
    ]
    vectors = {
        name: np.full(len(symbols), np.nan, dtype=np.float32)
        for name in numeric_fields
    }
    for asset_id, symbol in enumerate(symbols):
        row = by_symbol.get(symbol)
        if row is None:
            continue
        names[asset_id] = str(row.get("name") or "")
        for name, target in vectors.items():
            value = row.get(name)
            if value is not None:
                target[asset_id] = np.float32(value)
        for name, target in limits.items():
            value = row.get(name)
            if value is not None:
                target[asset_id] = np.float32(value)

    share_matrix: np.ndarray | None = None
    if (
        "total_shares" in vectors
        and trading_dates is not None
        and share_history is not None
        and not share_history.is_empty()
    ):
        if len(trading_dates) != time_count:
            logger.warning(
                "share history date axis %s does not match matrix rows %s",
                len(trading_dates),
                time_count,
            )
        else:
            target = total_shares_out
            if (
                target is None
                or target.shape != (time_count, len(symbols))
                or target.dtype != np.float32
            ):
                target = np.empty((time_count, len(symbols)), dtype=np.float32)
            if _write_asof_total_shares(
                target,
                symbols,
                trading_dates,
                share_history,
                vectors["total_shares"],
            ):
                vectors.pop("total_shares")
                share_matrix = target

    shape = (1, len(symbols))
    fields.update({
        name: np.broadcast_to(values.reshape(shape), (time_count, len(symbols)))
        for name, values in vectors.items()
    })
    if share_matrix is not None:
        fields["total_shares"] = share_matrix
    return names, fields, limits


def _limit_lock_matrices(
    close: np.ndarray,
    raw_close: np.ndarray,
    seen: np.ndarray,
    trading_dates: Sequence[date],
    symbols: list[str],
    names: list[str],
    latest_limits: Mapping[str, np.ndarray],
    *,
    out_up: np.ndarray | None = None,
    out_down: np.ndarray | None = None,
    apply_latest_limits: bool = True,
    is_st: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    shape = close.shape
    up_locked = out_up if out_up is not None else np.zeros(shape, dtype=np.uint8)
    down_locked = out_down if out_down is not None else np.zeros(shape, dtype=np.uint8)
    if up_locked.shape != shape or down_locked.shape != shape:
        raise ValueError("limit lock output shape mismatch")
    if len(trading_dates) != shape[0]:
        raise ValueError("price-limit date axis mismatch")
    up_locked.fill(0)
    down_locked.fill(0)
    legacy_pct, current_pct = numpy_limit_pct_vectors(symbols, names)
    if is_st is not None and is_st.shape != shape:
        raise ValueError("limit lock is_st shape mismatch")
    main_board = current_pct == MAIN_BOARD_LIMIT

    previous_close = np.full(shape[1], np.nan, dtype=np.float64)
    previous_raw = np.full(shape[1], np.nan, dtype=np.float64)
    previous_adjustment = np.full(shape[1], np.nan, dtype=np.float64)
    for time_id in range(shape[0]):
        if (
            is_st is not None
            and trading_dates[time_id] < MAIN_BOARD_ST_LIMIT_CHANGE_DATE
        ):
            limit_pct = current_pct.copy()
            limit_pct[main_board & is_st[time_id]] = LEGACY_MAIN_BOARD_ST_LIMIT
        else:
            limit_pct = (
                legacy_pct
                if trading_dates[time_id] < MAIN_BOARD_ST_LIMIT_CHANGE_DATE
                else current_pct
            )
        present = seen[time_id]
        current_close = close[time_id].astype(np.float64, copy=False)
        current_raw = raw_close[time_id].astype(np.float64, copy=False)
        current_adjustment = np.full(shape[1], np.nan, dtype=np.float64)
        np.divide(
            current_close,
            current_raw,
            out=current_adjustment,
            where=np.isfinite(current_raw) & (current_raw != 0),
        )
        adjustment_changed = (
            np.isfinite(current_adjustment)
            & np.isfinite(previous_adjustment)
            & (np.abs(current_adjustment - previous_adjustment) > 1e-6)
        )
        # 除权日: 前复权昨收 / 当日复权因子 = 原始价尺度的交易所参考价。
        # 因子未变时仍用原始昨收, 避免把复权价和原始价混比 (见 pipeline 同口径)。
        ex_rights_raw = np.full(shape[1], np.nan, dtype=np.float64)
        np.divide(
            previous_close,
            current_adjustment,
            out=ex_rights_raw,
            where=(
                np.isfinite(previous_close)
                & np.isfinite(current_adjustment)
                & (current_adjustment != 0)
            ),
        )
        reference = np.where(adjustment_changed, ex_rights_raw, previous_raw)
        valid = (
            present
            & np.isfinite(reference)
            & (reference > 0)
            & np.isfinite(current_raw)
            & (current_raw > 0)
        )
        if valid.any():
            up_price = numpy_limit_price(reference, limit_pct, up=True)
            down_price = numpy_limit_price(reference, limit_pct, up=False)
            if apply_latest_limits and time_id == shape[0] - 1:
                latest_up = latest_limits["limit_up"]
                latest_down = latest_limits["limit_down"]
                use_up = np.isfinite(latest_up) & (latest_up < 10_000.0)
                use_down = np.isfinite(latest_down) & (latest_down < 10_000.0)
                up_price = np.where(use_up, latest_up, up_price)
                down_price = np.where(use_down, latest_down, down_price)
            up_locked[time_id, valid] = (
                current_raw[valid] >= up_price[valid] - 0.005
            ).astype(np.uint8)
            down_locked[time_id, valid] = (
                current_raw[valid] <= down_price[valid] + 0.005
            ).astype(np.uint8)

        previous_close[present] = current_close[present]
        previous_raw[present] = current_raw[present]
        previous_adjustment[present] = current_adjustment[present]
    return up_locked, down_locked


def make_signal_matrix(
    shape: tuple[int, int],
    *,
    entry: np.ndarray | None = None,
    exit: np.ndarray | None = None,
    score: np.ndarray | None = None,
    entry_signal_code: np.ndarray | None = None,
    exit_signal_code: np.ndarray | None = None,
    entry_signal_ids: tuple[str, ...] = (),
    exit_signal_ids: tuple[str, ...] = (),
) -> SignalMatrix:
    """Create a compact read-only signal matrix with canonical dtypes."""
    entry_array = _coerce_array(entry, shape, np.uint8, 0)
    exit_array = _coerce_array(exit, shape, np.uint8, 0)
    score_array = _coerce_array(score, shape, np.float32, 0.0)
    entry_codes = _coerce_array(entry_signal_code, shape, np.int16, -1)
    exit_codes = _coerce_array(exit_signal_code, shape, np.int16, -1)
    return _finalize_signal_matrix(
        entry_array,
        exit_array,
        score_array,
        entry_codes,
        exit_codes,
        entry_signal_ids=entry_signal_ids,
        exit_signal_ids=exit_signal_ids,
    )


def _finalize_signal_matrix(
    entry: np.ndarray,
    exit_: np.ndarray,
    score: np.ndarray,
    entry_signal_code: np.ndarray,
    exit_signal_code: np.ndarray,
    *,
    entry_signal_ids: tuple[str, ...] = (),
    exit_signal_ids: tuple[str, ...] = (),
) -> SignalMatrix:
    shape = entry.shape
    _make_read_only(entry, exit_, score, entry_signal_code, exit_signal_code)
    result = SignalMatrix(
        entry=entry,
        exit=exit_,
        score=score,
        entry_signal_code=entry_signal_code,
        exit_signal_code=exit_signal_code,
        entry_signal_ids=tuple(entry_signal_ids),
        exit_signal_ids=tuple(exit_signal_ids),
    )
    validate_signal_matrix(result, shape)
    return result


def validate_signal_matrix(signals: SignalMatrix, shape: tuple[int, int]) -> None:
    """Fail explicitly when a matrix strategy violates the shared output contract."""
    specs = {
        "entry": (signals.entry, np.dtype(np.uint8)),
        "exit": (signals.exit, np.dtype(np.uint8)),
        "score": (signals.score, np.dtype(np.float32)),
        "entry_signal_code": (signals.entry_signal_code, np.dtype(np.int16)),
        "exit_signal_code": (signals.exit_signal_code, np.dtype(np.int16)),
    }
    for name, (array, dtype) in specs.items():
        if not isinstance(array, np.ndarray):
            raise TypeError(f"SignalMatrix.{name} must be a numpy array")
        if array.shape != shape:
            raise ValueError(
                f"SignalMatrix.{name} shape {array.shape} does not match market {shape}"
            )
        if array.dtype != dtype:
            raise TypeError(f"SignalMatrix.{name} must use {dtype}, got {array.dtype}")
        if array.flags.writeable:
            raise ValueError(f"SignalMatrix.{name} must be read-only")
    if not np.isfinite(signals.score).all():
        raise ValueError("SignalMatrix.score must contain only finite values")


def build_market_matrix_from_signals(
    market: MarketDataMatrix,
    signals: SignalMatrix,
    *,
    entry_delay_bars: int = 0,
    exit_delay_bars: int = 0,
    reference_price: np.ndarray | None = None,
    minute_exit_trigger: bool = False,
    entry_price_override: np.ndarray | None = None,
) -> MarketMatrix:
    """Combine base data and strategy signals into the matcher input matrix."""
    if entry_delay_bars not in (0, 1) or exit_delay_bars not in (0, 1):
        raise ValueError("phase-two MarketMatrix supports only zero or one bar delay")
    validate_signal_matrix(signals, market.shape)
    if entry_price_override is not None and entry_price_override.shape != market.shape:
        raise ValueError("entry_price_override shape does not match MarketDataMatrix")

    present = _present_matrix(market.open, market.high, market.low, market.close, market.volume)
    entry, entry_signal_time, entry_signal_code = _delay_signal_matrix(
        signals.entry,
        signals.entry_signal_code,
        present,
        entry_delay_bars,
    )
    exit_, exit_signal_time, exit_signal_code = _delay_signal_matrix(
        signals.exit,
        signals.exit_signal_code,
        present,
        exit_delay_bars,
    )

    if reference_price is not None:
        if reference_price.shape != market.shape:
            raise ValueError("reference_price shape does not match MarketDataMatrix")
        resolved_reference_price = np.array(reference_price, dtype=np.float32, copy=True)
    else:
        # polars_expr / 长表路径不传 reference_price, 回退用 panel 均线。
        # enriched maN 含当根收盘; 盘中成交不可能知道当日收盘, 代数剔除
        # 与 build_minute_entry_reference / 卖出侧同一纪律 (#388 只修了
        # matrix_native 显式传入的那条路径)。
        resolved_reference_price = np.full(market.shape, np.nan, dtype=np.float32)
        with np.errstate(divide="ignore", invalid="ignore"):
            for window, column in ((5, "ma5"), (10, "ma10"), (20, "ma20")):
                values = market.fields.get(column)
                if values is None:
                    continue
                stripped = (float(window) * values - market.close) / float(window - 1)
                use = (
                    ~np.isfinite(resolved_reference_price)
                    & np.isfinite(stripped)
                    & (stripped > 0)
                )
                resolved_reference_price[use] = stripped[use].astype(np.float32, copy=False)

    if minute_exit_trigger:
        trigger_reference = build_minute_exit_reference(
            market.close,
            market.fields,
            signals.exit_signal_code,
            signals.exit_signal_ids,
        )
        trigger_mask = signals.exit != 0
        resolved_reference_price[trigger_mask] = trigger_reference[trigger_mask]

    _make_read_only(
        entry,
        exit_,
        resolved_reference_price,
        entry_signal_time,
        exit_signal_time,
        entry_signal_code,
        exit_signal_code,
    )

    return MarketMatrix(
        timestamps=market.timestamps,
        timestamp_labels=market.timestamp_labels,
        session_ids=market.session_ids,
        symbols=market.symbols,
        names=market.names,
        open=market.open,
        high=market.high,
        low=market.low,
        close=market.close,
        volume=market.volume,
        score=signals.score,
        entry=entry,
        exit=exit_,
        tradable=market.tradable,
        limit_up_locked=market.limit_up_locked,
        limit_down_locked=market.limit_down_locked,
        reference_price=resolved_reference_price,
        entry_signal_time=entry_signal_time,
        exit_signal_time=exit_signal_time,
        entry_signal_code=entry_signal_code,
        exit_signal_code=exit_signal_code,
        entry_signal_ids=signals.entry_signal_ids,
        exit_signal_ids=signals.exit_signal_ids,
        entry_price=(
            np.array(entry_price_override, dtype=np.float32, copy=True)
            if entry_price_override is not None
            else None
        ),
        volume_observed=market.volume_observed,
    )


def build_market_matrix(
    panel: pl.DataFrame,
    entries: pl.Series | None,
    exits: pl.Series | None,
    *,
    entry_delay_bars: int = 0,
    exit_delay_bars: int = 0,
    entry_signal_ids: list[str] | None = None,
    exit_signal_ids: list[str] | None = None,
    minute_exit_trigger: bool = False,
) -> MarketMatrix:
    """Backward-compatible long-panel boundary used by legacy/Polars strategies."""
    if panel.is_empty():
        raise ValueError("cannot build MarketMatrix from an empty panel")
    market = build_market_data_matrix(
        panel,
        field_columns={"score", "ma5", "ma10", "ma20"},
    )
    _, _, _, time_id, asset_id = _encode_axes(panel)
    shape = market.shape

    raw_entry = _scatter_bool_series(entries, len(panel), shape, time_id, asset_id)
    raw_exit = _scatter_bool_series(exits, len(panel), shape, time_id, asset_id)
    entry_codes, normalized_entry_ids = _signal_code_matrix(
        panel,
        entry_signal_ids,
        shape,
        time_id,
        asset_id,
    )
    exit_codes, normalized_exit_ids = _signal_code_matrix(
        panel,
        exit_signal_ids,
        shape,
        time_id,
        asset_id,
    )
    score = market.fields.get("score")
    signals = make_signal_matrix(
        shape,
        entry=raw_entry,
        exit=raw_exit,
        score=np.nan_to_num(score, nan=0.0) if score is not None else None,
        entry_signal_code=entry_codes,
        exit_signal_code=exit_codes,
        entry_signal_ids=normalized_entry_ids,
        exit_signal_ids=normalized_exit_ids,
    )
    return build_market_matrix_from_signals(
        market,
        signals,
        entry_delay_bars=entry_delay_bars,
        exit_delay_bars=exit_delay_bars,
        minute_exit_trigger=minute_exit_trigger,
    )


def slice_market_data_matrix(market: MarketDataMatrix, start: int, stop: int) -> MarketDataMatrix:
    """Return a read-only time slice without copying the underlying market arrays."""
    fields = {name: values[start:stop] for name, values in market.fields.items()}
    result = MarketDataMatrix(
        timestamps=market.timestamps[start:stop],
        timestamp_labels=market.timestamp_labels[start:stop],
        session_ids=market.session_ids[start:stop],
        symbols=market.symbols,
        names=market.names,
        open=market.open[start:stop],
        high=market.high[start:stop],
        low=market.low[start:stop],
        close=market.close[start:stop],
        volume=market.volume[start:stop],
        tradable=market.tradable[start:stop],
        limit_up_locked=market.limit_up_locked[start:stop],
        limit_down_locked=market.limit_down_locked[start:stop],
        fields=MappingProxyType(fields),
        cache_status=market.cache_status,
        cache_path=market.cache_path,
        cache_lease=market.cache_lease,
        vector_fields=market.vector_fields,
        cache_timing_ms=market.cache_timing_ms,
        volume_observed=market.volume_observed,
        raw_close_synthesized=market.raw_close_synthesized,
        is_st=None if market.is_st is None else market.is_st[start:stop],
        st_point_in_time=market.st_point_in_time,
        listing_dates=market.listing_dates,
        trading_calendar=market.trading_calendar,
    )
    _make_read_only(
        result.timestamps,
        result.session_ids,
        result.open,
        result.high,
        result.low,
        result.close,
        result.volume,
        result.tradable,
        result.limit_up_locked,
        result.limit_down_locked,
        *fields.values(),
    )
    return result


def slice_signal_matrix(signals: SignalMatrix, start: int, stop: int) -> SignalMatrix:
    return _finalize_signal_matrix(
        signals.entry[start:stop],
        signals.exit[start:stop],
        signals.score[start:stop],
        signals.entry_signal_code[start:stop],
        signals.exit_signal_code[start:stop],
        entry_signal_ids=signals.entry_signal_ids,
        exit_signal_ids=signals.exit_signal_ids,
    )


class RealtimeMarketDataMatrix:
    """Mutable staging buffer for one live asset universe.

    Historical rows are built once. Repeated snapshots for the current bar only
    overwrite the last row; a later timestamp appends one row. Strategies only
    receive read-only views through :meth:`snapshot`.
    """

    def __init__(
        self,
        panel: pl.DataFrame,
        *,
        field_columns: set[str] | frozenset[str],
        build_count: int = 1,
    ) -> None:
        self.field_columns = frozenset(field_columns)
        self.market = _writable_market_copy(
            build_market_data_matrix(panel, field_columns=self.field_columns)
        )
        self.generation = 1
        self.build_count = int(build_count)
        self.update_count = 0

    def update(self, latest_panel: pl.DataFrame) -> None:
        if latest_panel.is_empty():
            raise ValueError("cannot update live matrix from an empty panel")
        timestamp_col = "datetime" if "datetime" in latest_panel.columns else "date"
        if timestamp_col not in latest_panel.columns:
            raise ValueError("live matrix update requires date or datetime")
        if latest_panel[timestamp_col].n_unique() != 1:
            raise ValueError("live matrix update must contain exactly one timestamp")

        latest = build_market_data_matrix(
            latest_panel,
            field_columns=self.field_columns,
        )
        target_ids = _live_target_asset_ids(self.market.symbols, latest.symbols)
        latest_timestamp = int(latest.timestamps[0])
        current_timestamp = int(self.market.timestamps[-1])
        if latest_timestamp < current_timestamp:
            raise ValueError("live matrix update timestamp is older than current snapshot")

        if latest_timestamp == current_timestamp:
            _overwrite_latest_market_row(self.market, latest, target_ids)
        else:
            self.market = _append_market_row(self.market, latest, target_ids)
        self.generation += 1
        self.update_count += 1

    def snapshot(self) -> MarketDataMatrix:
        return _readonly_market_view(self.market)


def _live_target_asset_ids(
    symbols: tuple[str, ...],
    latest_symbols: tuple[str, ...],
) -> np.ndarray:
    symbol_array = np.asarray(symbols)
    latest_array = np.asarray(latest_symbols)
    target_ids = np.searchsorted(symbol_array, latest_array)
    valid = target_ids < len(symbol_array)
    if not valid.all() or not np.array_equal(symbol_array[target_ids], latest_array):
        raise ValueError("live matrix symbol axis changed; rebuild required")
    return target_ids.astype(np.int32, copy=False)


def _market_array_fields() -> tuple[str, ...]:
    return (
        "open",
        "high",
        "low",
        "close",
        "volume",
        "tradable",
        "limit_up_locked",
        "limit_down_locked",
    )


def _writable_market_copy(market: MarketDataMatrix) -> MarketDataMatrix:
    fields = {name: np.array(values, copy=True) for name, values in market.fields.items()}
    return MarketDataMatrix(
        timestamps=np.array(market.timestamps, copy=True),
        timestamp_labels=market.timestamp_labels,
        session_ids=np.array(market.session_ids, copy=True),
        symbols=market.symbols,
        names=market.names,
        open=np.array(market.open, copy=True),
        high=np.array(market.high, copy=True),
        low=np.array(market.low, copy=True),
        close=np.array(market.close, copy=True),
        volume=np.array(market.volume, copy=True),
        tradable=np.array(market.tradable, copy=True),
        limit_up_locked=np.array(market.limit_up_locked, copy=True),
        limit_down_locked=np.array(market.limit_down_locked, copy=True),
        fields=MappingProxyType(fields),
        volume_observed=market.volume_observed,
        raw_close_synthesized=market.raw_close_synthesized,
        is_st=None if market.is_st is None else np.array(market.is_st, copy=True),
        st_point_in_time=market.st_point_in_time,
        listing_dates=market.listing_dates,
        trading_calendar=market.trading_calendar,
    )


def _readonly_view(values: np.ndarray) -> np.ndarray:
    view = values.view()
    view.flags.writeable = False
    return view


def _readonly_market_view(market: MarketDataMatrix) -> MarketDataMatrix:
    fields = {name: _readonly_view(values) for name, values in market.fields.items()}
    return MarketDataMatrix(
        timestamps=_readonly_view(market.timestamps),
        timestamp_labels=market.timestamp_labels,
        session_ids=_readonly_view(market.session_ids),
        symbols=market.symbols,
        names=market.names,
        open=_readonly_view(market.open),
        high=_readonly_view(market.high),
        low=_readonly_view(market.low),
        close=_readonly_view(market.close),
        volume=_readonly_view(market.volume),
        tradable=_readonly_view(market.tradable),
        limit_up_locked=_readonly_view(market.limit_up_locked),
        limit_down_locked=_readonly_view(market.limit_down_locked),
        fields=MappingProxyType(fields),
        volume_observed=market.volume_observed,
        raw_close_synthesized=market.raw_close_synthesized,
        is_st=None if market.is_st is None else _readonly_view(market.is_st),
        st_point_in_time=market.st_point_in_time,
        listing_dates=market.listing_dates,
        trading_calendar=market.trading_calendar,
    )


def _overwrite_latest_market_row(
    market: MarketDataMatrix,
    latest: MarketDataMatrix,
    target_ids: np.ndarray,
) -> None:
    for name in _market_array_fields():
        getattr(market, name)[-1, target_ids] = getattr(latest, name)[0]
    for name, values in market.fields.items():
        latest_values = latest.fields.get(name)
        if latest_values is None:
            raise ValueError(f"live matrix update missing field: {name}")
        values[-1, target_ids] = latest_values[0]
    object.__setattr__(market, "_valid_bars", None)


def _append_market_row(
    market: MarketDataMatrix,
    latest: MarketDataMatrix,
    target_ids: np.ndarray,
) -> MarketDataMatrix:
    asset_count = len(market.symbols)

    def aligned(values: np.ndarray, fill: float | int) -> np.ndarray:
        row = np.full(asset_count, fill, dtype=values.dtype)
        row[target_ids] = values[0]
        return row

    arrays: dict[str, np.ndarray] = {}
    for name in _market_array_fields():
        source = getattr(latest, name)
        fill = np.nan if np.issubdtype(source.dtype, np.floating) else 0
        arrays[name] = np.concatenate(
            [getattr(market, name), aligned(source, fill)[None, :]],
            axis=0,
        )

    fields: dict[str, np.ndarray] = {}
    for name, old_values in market.fields.items():
        latest_values = latest.fields.get(name)
        if latest_values is None:
            raise ValueError(f"live matrix update missing field: {name}")
        fields[name] = np.concatenate(
            [old_values, aligned(latest_values, np.nan)[None, :]],
            axis=0,
        )

    latest_label = latest.timestamp_labels[0]
    same_session = latest_label[:10] == market.timestamp_labels[-1][:10]
    next_session = int(market.session_ids[-1]) if same_session else int(market.session_ids[-1]) + 1
    return MarketDataMatrix(
        timestamps=np.concatenate([market.timestamps, latest.timestamps[:1]]),
        timestamp_labels=(*market.timestamp_labels, latest_label),
        session_ids=np.concatenate([
            market.session_ids,
            np.array([next_session], dtype=np.int32),
        ]),
        symbols=market.symbols,
        names=market.names,
        fields=MappingProxyType(fields),
        volume_observed=market.volume_observed and latest.volume_observed,
        raw_close_synthesized=market.raw_close_synthesized or latest.raw_close_synthesized,
        is_st=_append_is_st_row(market, latest, target_ids),
        st_point_in_time=market.st_point_in_time,
        listing_dates=market.listing_dates,
        trading_calendar=market.trading_calendar,
        **arrays,
    )


def _append_is_st_row(
    market: MarketDataMatrix,
    latest: MarketDataMatrix,
    target_ids: np.ndarray,
) -> np.ndarray | None:
    if market.is_st is None:
        return None
    row = np.zeros(len(market.symbols), dtype=bool)
    if latest.is_st is not None:
        row[target_ids] = np.asarray(latest.is_st[0], dtype=bool)
    return np.concatenate([market.is_st, row[None, :]], axis=0)


def _encode_axes(
    panel: pl.DataFrame,
) -> tuple[str, pl.Series, np.ndarray, np.ndarray, np.ndarray]:
    timestamp_col = "datetime" if "datetime" in panel.columns else "date"
    required = {timestamp_col, "symbol", "open", "high", "low", "close"}
    missing = required - set(panel.columns)
    if missing:
        raise ValueError(f"MarketDataMatrix missing columns: {sorted(missing)}")

    timestamp_series = panel[timestamp_col]
    unique_timestamps = timestamp_series.unique().sort()
    symbol_series = panel["symbol"].cast(pl.Utf8)
    unique_symbols = symbol_series.unique().sort()
    row_timestamps = timestamp_series.to_numpy()
    timestamp_values = unique_timestamps.to_numpy()
    row_symbols = symbol_series.to_numpy()
    symbol_values = unique_symbols.to_numpy()
    time_id = np.searchsorted(timestamp_values, row_timestamps).astype(np.int32)
    asset_id = np.searchsorted(symbol_values, row_symbols).astype(np.int32)
    keys = time_id.astype(np.int64) * len(symbol_values) + asset_id
    if np.unique(keys).size != len(panel):
        raise ValueError("MarketDataMatrix requires unique timestamp/symbol rows")
    return timestamp_col, unique_timestamps, symbol_values, time_id, asset_id


def _float_matrix(
    panel: pl.DataFrame,
    column: str,
    shape: tuple[int, int],
    time_id: np.ndarray,
    asset_id: np.ndarray,
    default: float = np.nan,
    null_fill: float | None = None,
) -> np.ndarray:
    out = np.full(shape, default, dtype=np.float32)
    if column not in panel.columns:
        return out
    values = np.array(
        panel[column].cast(pl.Float32, strict=False).to_numpy(),
        dtype=np.float32,
        copy=True,
    )
    values[~np.isfinite(values)] = np.nan if null_fill is None else null_fill
    out[time_id, asset_id] = values
    return out


def _timestamp_int64(series: pl.Series) -> np.ndarray:
    if series.dtype == pl.Date:
        return series.cast(pl.Datetime("ms")).cast(pl.Int64).to_numpy()
    if isinstance(series.dtype, pl.Datetime):
        return series.cast(pl.Datetime("ms")).cast(pl.Int64).to_numpy()
    return series.cast(pl.Int64, strict=False).to_numpy()


def _bool_matrix(
    panel: pl.DataFrame,
    column: str,
    shape: tuple[int, int],
    time_id: np.ndarray,
    asset_id: np.ndarray,
) -> np.ndarray:
    out = np.zeros(shape, dtype=np.uint8)
    if column in panel.columns:
        out[time_id, asset_id] = panel[column].fill_null(False).cast(pl.UInt8).to_numpy()
    return out


def _tradable_matrix(
    open_: np.ndarray,
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    volume: np.ndarray,
) -> np.ndarray:
    present = _present_matrix(open_, high, low, close, volume)
    valid_ohlc = present & ((open_ > 0) | (high > 0) | (low > 0) | (close > 0))
    max_price = np.array(open_, dtype=np.float32, copy=True)
    min_price = np.array(open_, dtype=np.float32, copy=True)
    for values in (high, low, close):
        np.fmax(max_price, values, out=max_price)
        np.fmin(min_price, values, out=min_price)
    spread = max_price - min_price
    tolerance = np.maximum(np.abs(close) * np.float32(1e-4), np.float32(0.01))
    suspended_zero_volume = ((volume <= 0) | np.isnan(volume)) & (spread <= tolerance)
    return (valid_ohlc & ~suspended_zero_volume).astype(np.uint8)


def _present_matrix(
    open_: np.ndarray,
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    volume: np.ndarray,
) -> np.ndarray:
    del volume
    return (
        np.isfinite(open_)
        | np.isfinite(high)
        | np.isfinite(low)
        | np.isfinite(close)
    )


def _normalize_signal(signal: str) -> str:
    return signal if signal.startswith(("signal_", "csg_")) else f"signal_{signal}"


def _signal_code_matrix(
    panel: pl.DataFrame,
    signal_ids: list[str] | None,
    shape: tuple[int, int],
    time_id: np.ndarray,
    asset_id: np.ndarray,
) -> tuple[np.ndarray, tuple[str, ...]]:
    normalized = tuple(_normalize_signal(signal) for signal in (signal_ids or []))
    row_codes = np.full(len(panel), -1, dtype=np.int16)
    for code, column in enumerate(normalized):
        if column not in panel.columns:
            continue
        mask = panel[column].fill_null(False).cast(pl.Boolean).to_numpy()
        row_codes[(row_codes < 0) & mask] = code
    codes = np.full(shape, -1, dtype=np.int16)
    codes[time_id, asset_id] = row_codes
    return codes, normalized


def _scatter_bool_series(
    series: pl.Series | None,
    length: int,
    shape: tuple[int, int],
    time_id: np.ndarray,
    asset_id: np.ndarray,
) -> np.ndarray:
    out = np.zeros(shape, dtype=np.uint8)
    if series is None or len(series) != length:
        return out
    out[time_id, asset_id] = series.fill_null(False).cast(pl.UInt8).to_numpy()
    return out


def _delay_signal_matrix(
    raw: np.ndarray,
    codes: np.ndarray,
    present: np.ndarray,
    delay_bars: int,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    shape = raw.shape
    output = np.zeros(shape, dtype=np.uint8)
    signal_time = np.full(shape, -1, dtype=np.int32)
    signal_code = np.full(shape, -1, dtype=np.int16)
    for asset_id in range(shape[1]):
        rows = np.flatnonzero(present[:, asset_id])
        if len(rows) <= delay_bars:
            continue
        source_rows = rows[: len(rows) - delay_bars] if delay_bars else rows
        target_rows = rows[delay_bars:] if delay_bars else rows
        active = raw[source_rows, asset_id] != 0
        if not active.any():
            continue
        sources = source_rows[active]
        targets = target_rows[active]
        output[targets, asset_id] = 1
        signal_time[targets, asset_id] = sources.astype(np.int32)
        signal_code[targets, asset_id] = codes[sources, asset_id]
    return output, signal_time, signal_code


def _coerce_array(
    value: np.ndarray | None,
    shape: tuple[int, int],
    dtype: np.dtype | type,
    fill: int | float,
) -> np.ndarray:
    if value is None:
        return np.full(shape, fill, dtype=dtype)
    array = np.asarray(value, dtype=dtype)
    if array.shape != shape:
        raise ValueError(f"matrix shape {array.shape} does not match expected {shape}")
    return np.array(array, dtype=dtype, copy=True)


def _make_read_only(*arrays: np.ndarray) -> None:
    for array in arrays:
        array.flags.writeable = False


# ============================================================================
# Shared NumPy feature primitives
# ============================================================================


def shift(values: np.ndarray, periods: int = 1) -> np.ndarray:
    source = np.asarray(values, dtype=np.float32)
    out = np.full(source.shape, np.nan, dtype=np.float32)
    if periods == 0:
        out[:] = source
    elif periods > 0 and periods < source.shape[0]:
        out[periods:] = source[:-periods]
    elif periods < 0 and -periods < source.shape[0]:
        out[:periods] = source[-periods:]
    return out


def _resolve_valid_bar_index(
    source: np.ndarray,
    valid: np.ndarray,
    bar_index: ValidBarIndex | None,
) -> ValidBarIndex:
    if bar_index is not None:
        if bar_index.shape != source.shape:
            raise ValueError("valid bar index shape does not match values")
        return bar_index
    active = _ACTIVE_VALID_BAR_INDEX.get()
    if isinstance(active, ValidBarIndex) and active.shape == source.shape:
        return active
    return _build_valid_bar_index(valid)


@njit(cache=True, nogil=True, parallel=True)
def _valid_shift_kernel(
    source: np.ndarray,
    valid: np.ndarray,
    offsets: np.ndarray,
    rows: np.ndarray,
    periods: int,
) -> np.ndarray:
    out = np.full(source.shape, np.nan, dtype=np.float32)
    distance = abs(periods)
    for asset_id in prange(source.shape[1]):
        start = int(offsets[asset_id])
        stop = int(offsets[asset_id + 1])
        ring = np.empty(distance, dtype=np.int32)
        seen = 0
        if periods > 0:
            for position in range(start, stop):
                row = int(rows[position])
                if not valid[row, asset_id] or not np.isfinite(source[row, asset_id]):
                    continue
                slot = seen % distance
                if seen >= distance:
                    out[row, asset_id] = source[int(ring[slot]), asset_id]
                ring[slot] = row
                seen += 1
        else:
            for position in range(stop - 1, start - 1, -1):
                row = int(rows[position])
                if not valid[row, asset_id] or not np.isfinite(source[row, asset_id]):
                    continue
                slot = seen % distance
                if seen >= distance:
                    out[row, asset_id] = source[int(ring[slot]), asset_id]
                ring[slot] = row
                seen += 1
    return out


def valid_shift(
    values: np.ndarray,
    periods: int = 1,
    valid_mask: np.ndarray | None = None,
    *,
    bar_index: ValidBarIndex | None = None,
) -> np.ndarray:
    """Shift by effective observations, skipping missing market bars.

    The matrix keeps a shared time axis, so a suspended asset can have NaN
    rows between two valid bars.  Standard per-symbol indicators must treat
    those rows as absent rather than as observations.
    """
    source = np.asarray(values, dtype=np.float32)
    valid = (
        np.isfinite(source)
        if valid_mask is None
        else np.asarray(valid_mask, dtype=bool) & np.isfinite(source)
    )
    if valid.shape != source.shape:
        raise ValueError("valid_shift mask shape does not match values")
    if periods == 0:
        out = np.full(source.shape, np.nan, dtype=np.float32)
        out[valid] = source[valid]
        return out
    index = _resolve_valid_bar_index(source, valid, bar_index)

    return _cached_matrix_operation(
        "valid_shift",
        (source, valid, index.offsets, index.rows),
        {"periods": int(periods)},
        lambda: run_numba_parallel(
            lambda: _valid_shift_kernel(
                source,
                valid,
                index.offsets,
                index.rows,
                int(periods),
            )
        ),
    )


def rolling_min(values: np.ndarray, window: int) -> np.ndarray:
    source = np.asarray(values, dtype=np.float32)
    return _cached_matrix_operation(
        "rolling_min",
        (source,),
        {"window": int(window)},
        lambda: _rolling_reduce(source, window, np.min),
    )


def rolling_max(values: np.ndarray, window: int) -> np.ndarray:
    source = np.asarray(values, dtype=np.float32)
    return _cached_matrix_operation(
        "rolling_max",
        (source,),
        {"window": int(window)},
        lambda: _rolling_reduce(source, window, np.max),
    )


def rolling_mean(values: np.ndarray, window: int) -> np.ndarray:
    source = np.asarray(values, dtype=np.float32)
    return _cached_matrix_operation(
        "rolling_mean",
        (source,),
        {"window": int(window)},
        lambda: _rolling_reduce(source, window, np.mean),
    )


def rolling_sum(values: np.ndarray, window: int) -> np.ndarray:
    source = np.asarray(values, dtype=np.float32)
    return _cached_matrix_operation(
        "rolling_sum",
        (source,),
        {"window": int(window)},
        lambda: _rolling_reduce(source, window, np.sum),
    )


def rolling_std(values: np.ndarray, window: int, *, ddof: int = 0) -> np.ndarray:
    source = np.asarray(values, dtype=np.float32)
    return _cached_matrix_operation(
        "rolling_std",
        (source,),
        {"window": int(window), "ddof": int(ddof)},
        lambda: _rolling_reduce(
            source,
            window,
            lambda view, axis: np.std(view, axis=axis, ddof=int(ddof)),
            materialized_window_budget_bytes=_ROLLING_MATERIALIZED_WINDOW_BUDGET_BYTES,
        ),
    )


_VALID_REDUCE_MIN = 0
_VALID_REDUCE_MAX = 1
_VALID_REDUCE_MEAN = 2
_VALID_REDUCE_STD = 3
_VALID_REDUCE_SUM = 4


@njit(cache=True, nogil=True, parallel=True)
def _valid_rolling_kernel(
    source: np.ndarray,
    valid: np.ndarray,
    offsets: np.ndarray,
    rows: np.ndarray,
    window: int,
    operation: int,
    ddof: int,
) -> np.ndarray:
    out = np.full(source.shape, np.nan, dtype=np.float32)
    window_value = float(window)
    denominator = float(window - ddof)
    for asset_id in prange(source.shape[1]):
        start = int(offsets[asset_id])
        stop = int(offsets[asset_id + 1])
        ring = np.empty(window, dtype=np.float32)
        seen = 0
        for position in range(start, stop):
            row = int(rows[position])
            value = source[row, asset_id]
            if not valid[row, asset_id] or not np.isfinite(value):
                continue
            ring[seen % window] = value
            seen += 1
            if seen < window:
                continue
            first = seen - window
            if operation == _VALID_REDUCE_MIN:
                result = ring[first % window]
                for offset in range(1, window):
                    candidate = ring[(first + offset) % window]
                    if candidate < result:
                        result = candidate
                out[row, asset_id] = result
            elif operation == _VALID_REDUCE_MAX:
                result = ring[first % window]
                for offset in range(1, window):
                    candidate = ring[(first + offset) % window]
                    if candidate > result:
                        result = candidate
                out[row, asset_id] = result
            else:
                total = 0.0
                for offset in range(window):
                    total += float(ring[(first + offset) % window])
                mean = total / window_value
                if operation == _VALID_REDUCE_MEAN:
                    out[row, asset_id] = mean
                elif operation == _VALID_REDUCE_SUM:
                    out[row, asset_id] = total
                else:
                    squared = 0.0
                    for offset in range(window):
                        delta = float(ring[(first + offset) % window]) - mean
                        squared += delta * delta
                    out[row, asset_id] = np.sqrt(squared / denominator)
    return out


def _valid_rolling_reduce(
    values: np.ndarray,
    valid_mask: np.ndarray,
    window: int,
    operation: int,
    *,
    ddof: int = 0,
    bar_index: ValidBarIndex | None = None,
) -> np.ndarray:
    source = np.asarray(values, dtype=np.float32)
    valid = np.asarray(valid_mask, dtype=bool)
    if source.ndim != 2 or valid.shape != source.shape:
        raise ValueError("valid rolling inputs must be matching 2D arrays")
    if window <= 0:
        raise ValueError("valid rolling window must be positive")
    if ddof < 0 or ddof >= window:
        raise ValueError("valid rolling ddof must be in [0, window)")
    index = _resolve_valid_bar_index(source, valid, bar_index)
    return run_numba_parallel(
        lambda: _valid_rolling_kernel(
            source,
            valid,
            index.offsets,
            index.rows,
            int(window),
            int(operation),
            int(ddof),
        )
    )


def valid_rolling_min(
    values: np.ndarray,
    valid_mask: np.ndarray,
    window: int,
    *,
    bar_index: ValidBarIndex | None = None,
) -> np.ndarray:
    source = np.asarray(values, dtype=np.float32)
    valid = np.asarray(valid_mask, dtype=bool) & np.isfinite(source)
    index = _resolve_valid_bar_index(source, valid, bar_index)
    return _cached_matrix_operation(
        "valid_rolling_min",
        (source, valid, index.offsets, index.rows),
        {"window": int(window)},
        lambda: _valid_rolling_reduce(
            source,
            valid,
            window,
            _VALID_REDUCE_MIN,
            bar_index=index,
        ),
    )


def valid_rolling_max(
    values: np.ndarray,
    valid_mask: np.ndarray,
    window: int,
    *,
    bar_index: ValidBarIndex | None = None,
) -> np.ndarray:
    source = np.asarray(values, dtype=np.float32)
    valid = np.asarray(valid_mask, dtype=bool) & np.isfinite(source)
    index = _resolve_valid_bar_index(source, valid, bar_index)
    return _cached_matrix_operation(
        "valid_rolling_max",
        (source, valid, index.offsets, index.rows),
        {"window": int(window)},
        lambda: _valid_rolling_reduce(
            source,
            valid,
            window,
            _VALID_REDUCE_MAX,
            bar_index=index,
        ),
    )


def valid_rolling_mean(
    values: np.ndarray,
    valid_mask: np.ndarray,
    window: int,
    *,
    bar_index: ValidBarIndex | None = None,
) -> np.ndarray:
    source = np.asarray(values, dtype=np.float32)
    valid = np.asarray(valid_mask, dtype=bool) & np.isfinite(source)
    index = _resolve_valid_bar_index(source, valid, bar_index)
    return _cached_matrix_operation(
        "valid_rolling_mean",
        (source, valid, index.offsets, index.rows),
        {"window": int(window)},
        lambda: _valid_rolling_reduce(
            source,
            valid,
            window,
            _VALID_REDUCE_MEAN,
            bar_index=index,
        ),
    )


def valid_rolling_std(
    values: np.ndarray,
    valid_mask: np.ndarray,
    window: int,
    *,
    ddof: int = 0,
    bar_index: ValidBarIndex | None = None,
) -> np.ndarray:
    source = np.asarray(values, dtype=np.float32)
    valid = np.asarray(valid_mask, dtype=bool) & np.isfinite(source)
    index = _resolve_valid_bar_index(source, valid, bar_index)
    return _cached_matrix_operation(
        "valid_rolling_std",
        (source, valid, index.offsets, index.rows),
        {"window": int(window), "ddof": int(ddof)},
        lambda: _valid_rolling_reduce(
            source,
            valid,
            window,
            _VALID_REDUCE_STD,
            ddof=int(ddof),
            bar_index=index,
        ),
    )


def valid_rolling_sum(
    values: np.ndarray,
    valid_mask: np.ndarray,
    window: int,
    *,
    bar_index: ValidBarIndex | None = None,
) -> np.ndarray:
    source = np.asarray(values, dtype=np.float32)
    valid = np.asarray(valid_mask, dtype=bool) & np.isfinite(source)
    index = _resolve_valid_bar_index(source, valid, bar_index)
    return _cached_matrix_operation(
        "valid_rolling_sum",
        (source, valid, index.offsets, index.rows),
        {"window": int(window)},
        lambda: _valid_rolling_reduce(
            source,
            valid,
            window,
            _VALID_REDUCE_SUM,
            bar_index=index,
        ),
    )


def rolling_quantile(values: np.ndarray, window: int, quantile: float) -> np.ndarray:
    source = np.asarray(values, dtype=np.float32)
    q = float(quantile)
    if not 0.0 <= q <= 1.0:
        raise ValueError("rolling quantile must be in [0, 1]")
    return _cached_matrix_operation(
        "rolling_quantile",
        (source,),
        {"window": int(window), "quantile": q},
        lambda: _rolling_reduce(
            source,
            window,
            lambda view, axis: np.quantile(view, q, axis=axis),
            materialized_window_budget_bytes=_ROLLING_MATERIALIZED_WINDOW_BUDGET_BYTES,
        ),
    )


def ewm_adjust_false(
    values: np.ndarray,
    *,
    span: int | None = None,
    alpha: float | None = None,
) -> np.ndarray:
    """Pandas-compatible EWM mean for ``adjust=False, ignore_na=False``."""
    if alpha is None:
        if span is None or span <= 0:
            raise ValueError("span must be positive when alpha is omitted")
        alpha = 2.0 / (float(span) + 1.0)
    if not 0.0 < float(alpha) <= 1.0:
        raise ValueError("alpha must be in (0, 1]")

    source = np.asarray(values, dtype=np.float32)
    alpha_value = float(alpha)

    def _compute() -> np.ndarray:
        out = np.full(source.shape, np.nan, dtype=np.float32)
        weighted = np.zeros(source.shape[1], dtype=np.float64)
        old_weight = np.ones(source.shape[1], dtype=np.float64)
        initialized = np.zeros(source.shape[1], dtype=bool)
        decay = 1.0 - alpha_value

        for time_id in range(source.shape[0]):
            row = source[time_id].astype(np.float64, copy=False)
            finite = np.isfinite(row)
            continuing = finite & initialized
            starting = finite & ~initialized

            old_weight[initialized] *= decay
            if continuing.any():
                denominator = old_weight[continuing] + alpha_value
                weighted[continuing] = (
                    old_weight[continuing] * weighted[continuing]
                    + alpha_value * row[continuing]
                ) / denominator
                old_weight[continuing] = 1.0
            if starting.any():
                weighted[starting] = row[starting]
                old_weight[starting] = 1.0
                initialized[starting] = True
            out[time_id, initialized] = weighted[initialized].astype(np.float32)
        return out

    return _cached_matrix_operation(
        "ewm_adjust_false",
        (source,),
        {"alpha": alpha_value},
        _compute,
    )


@njit(cache=True, nogil=True, parallel=True)
def _valid_ewm_kernel(
    source: np.ndarray,
    valid: np.ndarray,
    offsets: np.ndarray,
    rows: np.ndarray,
    alpha: float,
) -> np.ndarray:
    out = np.full(source.shape, np.nan, dtype=np.float32)
    decay = 1.0 - alpha
    for asset_id in prange(source.shape[1]):
        start = int(offsets[asset_id])
        stop = int(offsets[asset_id + 1])
        initialized = False
        state = 0.0
        for position in range(start, stop):
            row = int(rows[position])
            value = source[row, asset_id]
            if not valid[row, asset_id] or not np.isfinite(value):
                continue
            if initialized:
                state = decay * state + alpha * float(value)
            else:
                state = float(value)
                initialized = True
            out[row, asset_id] = np.float32(state)
    return out


def valid_ewm_adjust_false(
    values: np.ndarray,
    valid_mask: np.ndarray,
    *,
    span: int | None = None,
    alpha: float | None = None,
    bar_index: ValidBarIndex | None = None,
) -> np.ndarray:
    """Pandas-compatible EWM that advances only on effective observations."""
    if alpha is None:
        if span is None or span <= 0:
            raise ValueError("span must be positive when alpha is omitted")
        alpha = 2.0 / (float(span) + 1.0)
    if not 0.0 < float(alpha) <= 1.0:
        raise ValueError("alpha must be in (0, 1]")
    source = np.asarray(values, dtype=np.float32)
    valid = np.asarray(valid_mask, dtype=bool) & np.isfinite(source)
    if valid.shape != source.shape:
        raise ValueError("valid_ewm mask shape does not match values")
    alpha_value = float(alpha)
    index = _resolve_valid_bar_index(source, valid, bar_index)

    return _cached_matrix_operation(
        "valid_ewm_adjust_false",
        (source, valid, index.offsets, index.rows),
        {"alpha": alpha_value},
        lambda: run_numba_parallel(
            lambda: _valid_ewm_kernel(
                source,
                valid,
                index.offsets,
                index.rows,
                alpha_value,
            )
        ),
    )


def safe_divide(numerator: np.ndarray, denominator: np.ndarray) -> np.ndarray:
    out = np.full(np.broadcast_shapes(numerator.shape, denominator.shape), np.nan, dtype=np.float32)
    np.divide(
        numerator,
        denominator,
        out=out,
        where=np.isfinite(denominator) & (denominator != 0),
    )
    return out


def _rolling_reduce(
    values: np.ndarray,
    window: int,
    reducer: Callable[..., np.ndarray],
    *,
    asset_chunk_size: int = 256,
    materialized_window_budget_bytes: int | None = None,
) -> np.ndarray:
    if window <= 0:
        raise ValueError("rolling window must be positive")
    source = np.asarray(values, dtype=np.float32)
    if source.ndim != 2:
        raise ValueError("matrix rolling features require a 2D array")
    out = np.full(source.shape, np.nan, dtype=np.float32)
    if source.shape[0] < window:
        return out

    if materialized_window_budget_bytes is not None:
        output_rows = source.shape[0] - window + 1
        logical_bytes_per_asset = output_rows * window * source.itemsize
        if logical_bytes_per_asset > 0:
            budget_chunk_size = max(
                1,
                int(materialized_window_budget_bytes) // logical_bytes_per_asset,
            )
            asset_chunk_size = min(asset_chunk_size, budget_chunk_size)

    for start in range(0, source.shape[1], asset_chunk_size):
        stop = min(start + asset_chunk_size, source.shape[1])
        view = np.lib.stride_tricks.sliding_window_view(
            source[:, start:stop],
            window_shape=window,
            axis=0,
        )
        out[window - 1 :, start:stop] = reducer(view, axis=-1).astype(np.float32, copy=False)
    return out


# ============================================================================
# Matrix-native strategy protocol and framework-owned pipeline
# ============================================================================


@runtime_checkable
class MatrixStrategy(Protocol):
    def required_fields(self) -> frozenset[str]: ...

    def required_warmup_bars(self, params: dict) -> int: ...

    def compute_signals(
        self,
        market: MarketDataMatrix,
        params: dict,
    ) -> SignalMatrix: ...


@dataclass(frozen=True)
class MatrixPipelineConfig:
    basic_filter: dict
    scoring: dict[str, float]
    order_by: str | None
    descending: bool
    scoring_directions: dict[str, str] = field(default_factory=dict)
    asset_mask: np.ndarray | None = None
    protect_strategy_cache: bool = False


class MatrixStrategyPipeline:
    """Apply framework-owned filtering and scoring to a matrix strategy output."""

    def run(
        self,
        strategy: MatrixStrategy,
        market: MarketDataMatrix,
        params: dict,
        config: MatrixPipelineConfig,
        timing_ms: dict[str, float] | None = None,
    ) -> SignalMatrix:
        with _activate_valid_bar_index(market.valid_bars):
            return self._run_with_valid_bars(
                strategy,
                market,
                params,
                config,
                timing_ms,
            )

    def _run_with_valid_bars(
        self,
        strategy: MatrixStrategy,
        market: MarketDataMatrix,
        params: dict,
        config: MatrixPipelineConfig,
        timing_ms: dict[str, float] | None,
    ) -> SignalMatrix:
        strategy_started = time.perf_counter()
        signals = strategy.compute_signals(market, params)
        validate_signal_matrix(signals, market.shape)
        if timing_ms is not None:
            timing_ms["strategy_signals"] = round(
                (time.perf_counter() - strategy_started) * 1000,
                1,
            )

        filter_started = time.perf_counter()
        cache = active_matrix_compute_cache()
        protect_cache = (
            cache is not None
            and config.protect_strategy_cache
            and not cache.has_cached_operation("basic_filter_mask")
            and cache.current_bytes + _estimate_pipeline_cache_bytes(market, config)
            > cache.max_bytes
        )
        cache_scope = (
            cache.suspend()
            if protect_cache
            else nullcontext()
        )
        with cache_scope:
            basic_mask = build_pipeline_filter_mask(market, config)
            entry = (signals.entry.astype(bool) & basic_mask).astype(np.uint8)
            score = build_matrix_score(
                market,
                entry.astype(bool),
                config.scoring,
                config.order_by,
                config.descending,
                fallback=signals.score,
                directions=config.scoring_directions,
            )
            entry_codes = np.where(entry != 0, signals.entry_signal_code, -1).astype(np.int16)
            exit_codes = np.where(signals.exit != 0, signals.exit_signal_code, -1).astype(np.int16)
        if timing_ms is not None:
            timing_ms["filter_score"] = round(
                (time.perf_counter() - filter_started) * 1000,
                1,
            )
        return make_signal_matrix(
            market.shape,
            entry=entry,
            exit=signals.exit,
            score=score,
            entry_signal_code=entry_codes,
            exit_signal_code=exit_codes,
            entry_signal_ids=signals.entry_signal_ids,
            exit_signal_ids=signals.exit_signal_ids,
        )


def _estimate_pipeline_cache_bytes(
    market: MarketDataMatrix,
    config: MatrixPipelineConfig,
) -> int:
    float_bytes = int(market.close.nbytes)
    bool_bytes = int(market.shape[0] * market.shape[1])
    estimated = bool_bytes
    if config.asset_mask is not None:
        estimated += bool_bytes

    feature_names = {
        name
        for name, weight in config.scoring.items()
        if float(weight) != 0.0
    }
    if not feature_names and config.order_by and config.order_by != "score":
        feature_names.add(str(config.order_by))
    for name in feature_names:
        if name in {"open", "high", "low", "close", "volume"} or name in market.fields:
            continue
        estimated += 5 * float_bytes
    return estimated


def build_pipeline_filter_mask(
    market: MarketDataMatrix,
    config: MatrixPipelineConfig,
) -> np.ndarray:
    basic_mask = build_basic_filter_mask(market, config.basic_filter)
    if config.asset_mask is None:
        return basic_mask

    asset_mask = np.asarray(config.asset_mask, dtype=bool)
    if asset_mask.shape != (market.shape[1],):
        raise ValueError("matrix strategy asset mask length does not match market")
    return _cached_matrix_operation(
        "pipeline_filter_mask",
        (basic_mask, asset_mask),
        {},
        lambda: basic_mask & asset_mask[None, :],
    )


def build_basic_filter_mask(
    market: MarketDataMatrix,
    config: dict,
    *,
    allow_close_fallback: bool = True,
) -> np.ndarray:
    cache = active_matrix_compute_cache()
    if cache is None:
        return _build_basic_filter_mask_uncached(
            market,
            config,
            allow_close_fallback=allow_close_fallback,
        )
    cache_config = (
        config
        if allow_close_fallback
        else {**config, "__allow_close_fallback__": False}
    )
    return cache.get_or_compute(
        "basic_filter_mask",
        (),
        cache_config,
        lambda: _build_basic_filter_mask_uncached(
            market,
            config,
            allow_close_fallback=allow_close_fallback,
        ),
        key_parts=cache.market_token(market),
    )


def _build_basic_filter_mask_uncached(
    market: MarketDataMatrix,
    config: dict,
    *,
    allow_close_fallback: bool = True,
) -> np.ndarray:
    if not config or not config.get("enabled", True):
        return np.ones(market.shape, dtype=bool)

    mask = np.ones(market.shape, dtype=bool)
    close = market.close
    # 价格带和总市值用当日不复权收盘。market.close 是前复权价, 除权后会把
    # 早期价格和市值一起缩小。raw_close 才是当日实际价; 没有该列时按 allow_close_fallback 决定是否回退 close。
    uses_price = (
        config.get("price_min") is not None
        or config.get("price_max") is not None
        or config.get("market_cap_min") is not None
        or config.get("market_cap_max") is not None
    )
    has_real_raw_close = (
        "raw_close" in market.fields
        and not bool(getattr(market, "raw_close_synthesized", False))
    )
    if has_real_raw_close:
        price = market.fields["raw_close"]
    elif allow_close_fallback:
        if uses_price:
            _warn_raw_close_fallback_once("build_basic_filter_mask")
        price = market.fields.get("raw_close", close)
    else:
        price = np.full(market.shape, np.nan, dtype=np.float32)

    if config.get("price_min") is not None:
        mask &= price >= float(config["price_min"])
    if config.get("price_max") is not None:
        mask &= price <= float(config["price_max"])

    total_shares = _optional_field(market, "total_shares")
    if (
        not has_real_raw_close
        and not allow_close_fallback
        and (config.get("market_cap_min") is not None or config.get("market_cap_max") is not None)
        and np.isfinite(total_shares).any()
    ):
        mask &= False
    else:
        _apply_bound(mask, price * total_shares, config, "market_cap")
    _apply_bound(mask, close * _optional_field(market, "float_shares"), config, "float_cap")
    _apply_bound(mask, _required_field_for_bound(market, config, "amount"), config, "amount")
    _apply_bound(mask, _optional_field(market, "turnover_rate"), config, "turnover")

    if config.get("exclude_st"):
        mask &= _st_exclusion_rows(market)

    _apply_exclude_new_days(mask, market, config)

    boards = config.get("boards")
    if isinstance(boards, list) and boards:
        board_mask = np.zeros(len(market.symbols), dtype=bool)
        for asset_id, symbol in enumerate(market.symbols):
            board_mask[asset_id] = _symbol_in_boards(symbol, boards)
        mask &= board_mask[None, :]
    return mask


_MISSING_LISTING_WARNED = False


def _st_exclusion_rows(market: MarketDataMatrix) -> np.ndarray:
    if (
        market.st_point_in_time
        and market.is_st is not None
        and market.is_st.shape == market.shape
    ):
        return ~np.asarray(market.is_st, dtype=bool)
    kept = np.fromiter(
        (
            not any(token in str(name).upper() for token in ("ST", "*ST", "退"))
            for name in market.names
        ),
        dtype=bool,
        count=len(market.names),
    )
    return np.broadcast_to(kept, market.shape)


def _apply_exclude_new_days(mask: np.ndarray, market: MarketDataMatrix, config: dict) -> None:
    """上市日起按交易日计数, 剔除前 exclude_new_days 个交易日。"""
    raw = config.get("exclude_new_days")
    if raw is None:
        return
    try:
        days = int(raw)
    except (TypeError, ValueError):
        return
    if days <= 0:
        return
    listing = market.listing_dates
    if listing is None or len(listing) != len(market.symbols):
        _warn_missing_listing_dates()
        return
    axis = [date.fromisoformat(str(label)[:10]) for label in market.timestamp_labels]
    calendar = market.trading_calendar or tuple(axis)
    counts = trading_day_counts(axis, listing, calendar)
    known = np.fromiter(
        (value is not None for value in listing),
        dtype=bool,
        count=len(listing),
    )
    if known.any():
        mask[:, known] &= counts[:, known] > days


def _warn_missing_listing_dates() -> None:
    global _MISSING_LISTING_WARNED
    if _MISSING_LISTING_WARNED:
        return
    _MISSING_LISTING_WARNED = True
    logger.warning("exclude_new_days 已配置, 但矩阵没有上市日, 跳过次新股过滤")


def build_matrix_score(
    market: MarketDataMatrix,
    universe: np.ndarray,
    scoring: dict[str, float],
    order_by: str | None,
    descending: bool,
    *,
    fallback: np.ndarray,
    directions: Mapping[str, str] | None = None,
) -> np.ndarray:
    weights = {name: float(weight) for name, weight in scoring.items() if float(weight) != 0.0}
    total_weight = sum(weights.values())
    if weights and total_weight > 0:
        score = np.zeros(market.shape, dtype=np.float32)
        all_finite = universe.copy()
        row_count, asset_count = market.shape
        chunk_size = min(_SCORE_ASSET_CHUNK_SIZE, asset_count)
        finite_scratch = np.empty((row_count, chunk_size), dtype=bool)
        work_mask = np.empty((row_count, chunk_size), dtype=bool)
        value_scratch = np.empty((row_count, chunk_size), dtype=np.float32)
        for name, weight in weights.items():
            values = matrix_feature(market, name)
            row_min = np.full(row_count, np.inf, dtype=np.float32)
            row_max = np.full(row_count, -np.inf, dtype=np.float32)
            for start in range(0, asset_count, chunk_size):
                stop = min(start + chunk_size, asset_count)
                width = stop - start
                finite = finite_scratch[:, :width]
                values_chunk = values[:, start:stop]
                np.isfinite(values_chunk, out=finite)
                all_finite[:, start:stop] &= finite
                finite &= universe[:, start:stop]
                np.minimum(
                    row_min,
                    np.min(values_chunk, axis=1, where=finite, initial=np.inf),
                    out=row_min,
                )
                np.maximum(
                    row_max,
                    np.max(values_chunk, axis=1, where=finite, initial=-np.inf),
                    out=row_max,
                )
            row_range = row_max - row_min
            varying_rows = np.isfinite(row_range) & (row_range > 0)
            normalized_weight = np.float32(weight / total_weight)
            for start in range(0, asset_count, chunk_size):
                stop = min(start + chunk_size, asset_count)
                width = stop - start
                finite = finite_scratch[:, :width]
                mask = work_mask[:, :width]
                scratch = value_scratch[:, :width]
                values_chunk = values[:, start:stop]
                np.isfinite(values_chunk, out=finite)
                finite &= universe[:, start:stop]
                scratch.fill(0.0)
                np.logical_and(finite, varying_rows[:, None], out=mask)
                np.subtract(values_chunk, row_min[:, None], out=scratch, where=mask)
                np.divide(scratch, row_range[:, None], out=scratch, where=mask)
                np.logical_and(finite, ~varying_rows[:, None], out=mask)
                scratch[mask] = np.float32(0.5)
                if (directions or {}).get(name) == SCORING_DIRECTION_LOW:
                    scratch[finite] = np.float32(1.0) - scratch[finite]
                scratch *= normalized_weight
                score[:, start:stop] += scratch
        score *= np.float32(100.0)
        score[~universe | ~all_finite] = 0.0
        return score

    if order_by and order_by != "score":
        values = matrix_feature(market, order_by)
        result = np.zeros(market.shape, dtype=np.float32)
        direction = np.float32(1.0 if descending else -1.0)
        for start in range(0, market.shape[1], _SCORE_ASSET_CHUNK_SIZE):
            stop = min(start + _SCORE_ASSET_CHUNK_SIZE, market.shape[1])
            values_chunk = values[:, start:stop]
            valid = universe[:, start:stop] & np.isfinite(values_chunk)
            np.multiply(
                values_chunk,
                direction,
                out=result[:, start:stop],
                where=valid,
            )
        return result
    result = np.zeros(market.shape, dtype=np.float32)
    np.copyto(result, fallback, where=universe)
    return result


_MATRIX_COMPUTED_FEATURES = frozenset({
    "prev_close", "change_pct", "change_amount", "amplitude",
    "boll_upper", "boll_lower", "boll_position", "boll_width",
    "high_60d", "low_60d", "annual_vol_20d",
    "macd_dif", "macd_dea", "macd_hist",
    "macd_dif_pct", "macd_dea_pct", "macd_hist_pct",
    "kdj_k", "kdj_d", "kdj_j", "atr_14", "atr_pct",
    "vol_ma5", "vol_ma10", "vol_ratio_5d", "vol_ratio_10d", "vol_trend_5_10",
    "turnover_ratio_5d", "log_amount", "amount_ratio_5d",
    "gap_return", "intraday_return", "close_position",
    "distance_to_high_60d", "distance_from_low_60d",
    "max_ret_20d", "ret_skew_20d", "up_days_20d",
    "amihud_20d", "turnover_z_60d", "vol_price_corr_20d",
    "vwap_bias", "vol_trend_5_60",
    "limit_up_count_20d", "limit_up_count_60d",
    # --- 扩充批次 (2026-09-05): 与注册表/scoring 口径一致的 16 个新虚拟因子 ---
    "log_float_mv", "mom_accel_20_60", "rsi_14_delta_5d",
    "overnight_ret_20d", "intraday_ret_20d", "downside_vol_20d",
    "vol_regime_5_60", "amplitude_trend_20_60", "obv_trend_20d",
    "amount_mean_20d", "turnover_mean_20d", "turnover_std_20d",
    "position_240d", "distance_to_high_240d", "kdj_kd_diff",
})


def matrix_feature(
    market: MarketDataMatrix,
    name: str,
    *,
    allow_close_fallback: bool = True,
) -> np.ndarray:
    if name in {"open", "high", "low", "close", "volume"} or name in market.fields:
        return market.field(name)
    supported = (
        name in _MATRIX_COMPUTED_FEATURES
        or (name.startswith("ma") and name.endswith("_bias") and name[2:-5].isdigit())
        or (name.startswith("ema") and name.endswith("_bias") and name[3:-5].isdigit())
        or (name.startswith("ma") and name[2:].isdigit())
        or (name.startswith("ema") and name[3:].isdigit())
        or (name.startswith("rsi_") and name[4:].isdigit())
        or (name.startswith("momentum_") and name.endswith("d"))
    )
    if not supported:
        raise ValueError(f"unsupported matrix feature: {name}")
    cache_inputs: tuple[np.ndarray, ...]
    cache_params: dict[str, Any] = {"name": name}
    if name == "vwap_bias":
        quote = market.fields.get("raw_close", market.close)
        optional_raw = tuple(
            arr
            for key in ("raw_low", "raw_high")
            if (arr := market.fields.get(key)) is not None
        )
        cache_inputs = (market.close, quote, market.volume, market.field("amount"), *optional_raw)
        if not allow_close_fallback:
            cache_params["allow_close_fallback"] = False
        if bool(getattr(market, "raw_close_synthesized", False)):
            cache_params["raw_close_synthesized"] = True
    elif name == "log_float_mv":
        quote = market.fields.get("raw_close", market.close)
        cache_inputs = (market.close, quote, market.volume, market.field("turnover_rate"))
        if not allow_close_fallback:
            cache_params["allow_close_fallback"] = False
        if bool(getattr(market, "raw_close_synthesized", False)):
            cache_params["raw_close_synthesized"] = True
    else:
        cache_inputs = (market.close,)
    with _activate_valid_bar_index(market.valid_bars):
        return _cached_matrix_operation(
            "matrix_feature",
            cache_inputs,
            cache_params,
            lambda: _compute_matrix_feature(
                market,
                name,
                allow_close_fallback=allow_close_fallback,
            ),
        )


def _compute_matrix_feature(
    market: MarketDataMatrix,
    name: str,
    *,
    allow_close_fallback: bool = True,
) -> np.ndarray:
    close_valid = np.isfinite(market.close)
    if name == "prev_close":
        return valid_shift(market.close, 1, close_valid)
    if name == "change_pct":
        return _valid_return_over_bars(market.close, close_valid, 1)
    if name == "change_amount":
        previous = valid_shift(market.close, 1, close_valid)
        out = np.full(market.shape, np.nan, dtype=np.float32)
        np.subtract(market.close, previous, out=out, where=np.isfinite(previous))
        return out
    if name == "amplitude":
        previous = valid_shift(market.close, 1, close_valid)
        out = np.full(market.shape, np.nan, dtype=np.float32)
        np.divide(
            market.high - market.low,
            previous,
            out=out,
            where=np.isfinite(previous) & (previous > 0),
        )
        return out
    if name.startswith("momentum_") and name.endswith("d"):
        try:
            bars = int(name.removeprefix("momentum_").removesuffix("d"))
        except ValueError as exc:
            raise ValueError(f"unsupported matrix feature: {name}") from exc
        return _valid_return_over_bars(market.close, close_valid, bars)
    if name.startswith("ma") and name.endswith("_bias"):
        period = int(name.removeprefix("ma").removesuffix("_bias"))
        return _matrix_relative(market.close, valid_rolling_mean(market.close, close_valid, period))
    if name.startswith("ema") and name.endswith("_bias"):
        period = int(name.removeprefix("ema").removesuffix("_bias"))
        return _matrix_relative(market.close, _matrix_ema(market.close, close_valid, period))
    if name.startswith("ma") and name[2:].isdigit():
        return valid_rolling_mean(market.close, close_valid, int(name[2:]))
    if name.startswith("ema") and name[3:].isdigit():
        return _matrix_ema(market.close, close_valid, int(name[3:]))
    if name in {"macd_dif", "macd_dea", "macd_hist"}:
        dif, dea = _matrix_macd(market.close, close_valid)
        if name == "macd_dif":
            return dif
        if name == "macd_dea":
            return dea
        return ((dif - dea) * np.float32(2.0)).astype(np.float32, copy=False)
    if name in {"macd_dif_pct", "macd_dea_pct", "macd_hist_pct"}:
        source = matrix_feature(market, name.removesuffix("_pct"))
        return _matrix_ratio(source, market.close)
    if name in {"vol_ratio_5d", "vol_ratio_10d"}:
        window = 5 if name == "vol_ratio_5d" else 10
        volume_valid = close_valid & np.isfinite(market.volume)
        previous_volume = valid_shift(market.volume, 1, volume_valid)
        previous_mean = valid_rolling_mean(
            previous_volume,
            np.isfinite(previous_volume),
            window,
        )
        return _matrix_ratio(market.volume, previous_mean)
    if name in {"vol_ma5", "vol_ma10"}:
        window = 5 if name == "vol_ma5" else 10
        volume_valid = close_valid & np.isfinite(market.volume)
        return valid_rolling_mean(market.volume, volume_valid, window)
    if name == "vol_trend_5_10":
        return _matrix_relative(
            matrix_feature(market, "vol_ma5"),
            matrix_feature(market, "vol_ma10"),
        )
    if name == "turnover_ratio_5d":
        turnover = market.field("turnover_rate")
        valid = close_valid & np.isfinite(turnover)
        previous = valid_shift(turnover, 1, valid)
        return _matrix_relative(
            turnover,
            valid_rolling_mean(previous, np.isfinite(previous), 5),
        )
    if name == "log_amount":
        amount = market.field("amount")
        out = np.full(market.shape, np.nan, dtype=np.float32)
        valid = close_valid & np.isfinite(amount) & (amount >= 0)
        np.log(amount + np.float32(1.0), out=out, where=valid)
        return out
    if name == "amount_ratio_5d":
        amount = market.field("amount")
        valid = close_valid & np.isfinite(amount)
        previous = valid_shift(amount, 1, valid)
        return _matrix_relative(
            amount,
            valid_rolling_mean(previous, np.isfinite(previous), 5),
        )
    if name == "boll_upper" or name == "boll_lower":
        middle = valid_rolling_mean(market.close, close_valid, 20)
        deviation = valid_rolling_std(market.close, close_valid, 20, ddof=1)
        offset = np.float32(2.0) * deviation
        return middle + offset if name == "boll_upper" else middle - offset
    if name == "boll_position":
        return _matrix_ratio(
            market.close - matrix_feature(market, "boll_lower"),
            matrix_feature(market, "boll_upper") - matrix_feature(market, "boll_lower"),
        )
    if name == "boll_width":
        return _matrix_ratio(
            matrix_feature(market, "boll_upper") - matrix_feature(market, "boll_lower"),
            matrix_feature(market, "ma20"),
        )
    if name == "high_60d":
        return valid_rolling_max(market.close, close_valid, 60)
    if name == "low_60d":
        return valid_rolling_min(market.close, close_valid, 60)
    if name == "annual_vol_20d":
        daily = _valid_return_over_bars(market.close, close_valid, 1)
        return valid_rolling_std(
            daily,
            np.isfinite(daily),
            20,
            ddof=1,
        ) * np.float32(252 ** 0.5)
    if name in {"kdj_k", "kdj_d", "kdj_j"}:
        low_valid = close_valid & np.isfinite(market.low)
        high_valid = close_valid & np.isfinite(market.high)
        low_9 = valid_rolling_min(market.low, low_valid, 9)
        high_9 = valid_rolling_max(market.high, high_valid, 9)
        rsv = _matrix_ratio(market.close - low_9, high_9 - low_9) * np.float32(100.0)
        k = valid_ewm_adjust_false(rsv, np.isfinite(rsv), alpha=1.0 / 3.0)
        if name == "kdj_k":
            return k
        d = valid_ewm_adjust_false(k, np.isfinite(k), alpha=1.0 / 3.0)
        if name == "kdj_d":
            return d
        return (np.float32(3.0) * k - np.float32(2.0) * d).astype(np.float32, copy=False)
    if name in {"atr_14", "atr_pct"}:
        previous = valid_shift(market.close, 1, close_valid)
        true_range = np.fmax.reduce([
            market.high - market.low,
            np.abs(market.high - previous),
            np.abs(market.low - previous),
        ]).astype(np.float32, copy=False)
        true_range[~close_valid] = np.nan
        atr = valid_ewm_adjust_false(true_range, np.isfinite(true_range), alpha=1.0 / 14.0)
        return atr if name == "atr_14" else _matrix_ratio(atr, market.close)
    if name.startswith("rsi_") and name[4:].isdigit():
        window = int(name[4:])
        delta = market.close - valid_shift(market.close, 1, close_valid)
        delta_valid = close_valid
        gain = np.where(delta > 0, delta, 0.0).astype(np.float32, copy=False)
        loss = np.where(delta < 0, -delta, 0.0).astype(np.float32, copy=False)
        gain[~delta_valid] = np.nan
        loss[~delta_valid] = np.nan
        average_gain = valid_ewm_adjust_false(
            gain,
            delta_valid,
            alpha=1.0 / window,
        )
        average_loss = valid_ewm_adjust_false(
            loss,
            delta_valid,
            alpha=1.0 / window,
        )
        denominator = np.where(average_loss == 0, np.float32(1e-12), average_loss)
        out = np.full(market.shape, np.nan, dtype=np.float32)
        np.divide(average_gain, denominator, out=out, where=np.isfinite(denominator))
        out = np.float32(100.0) - np.float32(100.0) / (np.float32(1.0) + out)
        return out
    if name == "gap_return":
        return _matrix_relative(market.open, valid_shift(market.close, 1, close_valid))
    if name == "intraday_return":
        return _matrix_relative(market.close, market.open)
    if name == "close_position":
        return _matrix_ratio(market.close - market.low, market.high - market.low)
    if name == "distance_to_high_60d":
        return _matrix_relative(market.close, matrix_feature(market, "high_60d"))
    if name == "distance_from_low_60d":
        return _matrix_relative(market.close, matrix_feature(market, "low_60d"))
    if name == "max_ret_20d":
        daily = matrix_feature(market, "change_pct")
        return valid_rolling_max(daily, np.isfinite(daily), 20)
    if name == "ret_skew_20d":
        return _matrix_rolling_skew(matrix_feature(market, "change_pct"), 20)
    if name == "up_days_20d":
        daily = matrix_feature(market, "change_pct")
        up = np.where(daily > 0, np.float32(1.0), np.float32(0.0)).astype(np.float32)
        up[~np.isfinite(daily)] = np.nan
        return valid_rolling_sum(up, np.isfinite(up), 20)
    if name == "amihud_20d":
        daily = matrix_feature(market, "change_pct")
        amount = market.field("amount")
        amount_yi = amount / np.float32(1e8)
        illiquidity = _matrix_ratio(np.abs(daily), amount_yi)
        return valid_rolling_mean(
            illiquidity,
            close_valid & np.isfinite(illiquidity),
            20,
        )
    if name == "turnover_z_60d":
        turnover = market.field("turnover_rate")
        valid = close_valid & np.isfinite(turnover)
        previous = valid_shift(turnover, 1, valid)
        baseline_valid = np.isfinite(previous)
        mean = valid_rolling_mean(previous, baseline_valid, 60)
        std = valid_rolling_std(previous, baseline_valid, 60, ddof=1)
        deviation = _matrix_ratio(turnover - mean, std)
        deviation[np.isfinite(std) & (std <= 0)] = np.nan
        return deviation
    if name == "vol_price_corr_20d":
        daily = matrix_feature(market, "change_pct")
        return _matrix_rolling_corr(daily, market.volume, close_valid, 20)
    if name == "vwap_bias":
        amount = market.field("amount")
        shares = market.volume * np.float32(100.0)
        # amount/(volume×100) 是不复权均价。除权日用 raw_close, 缺列时回退 close
        # (与 strategy/scoring.py 同口径; raw_close == close 时结果不变)。
        # 脏 amount 只对照不复权价格回填。没有 raw_close 时不改 amount，避免复权价误判。
        raw_close = market.fields.get("raw_close")
        has_real_raw_close = raw_close is not None and not bool(
            getattr(market, "raw_close_synthesized", False)
        )
        raw_low = market.fields.get("raw_low")
        raw_high = market.fields.get("raw_high")
        # 缺任一不复权高低价或 raw_close 为复权合成列就不洗，避免复权价误判原始成交额。
        if has_real_raw_close and raw_low is not None and raw_high is not None:
            from app.services.amount_guard import sanitize_amount_array

            amount = sanitize_amount_array(
                amount,
                market.volume,
                low=raw_low,
                high=raw_high,
                close=raw_close,
            ).astype(np.float32, copy=False)
        if has_real_raw_close:
            price = raw_close
        elif allow_close_fallback:
            _warn_raw_close_fallback_once("matrix_feature:vwap_bias")
            price = raw_close if raw_close is not None else market.close
        else:
            return np.full(market.shape, np.nan, dtype=np.float32)
        price_valid = np.isfinite(price) & (price > 0)
        valid = price_valid & np.isfinite(amount) & (market.volume > 0) & (amount > 0)
        vwap = np.full(market.shape, np.nan, dtype=np.float32)
        np.divide(amount, shares, out=vwap, where=valid)
        return _matrix_relative(price, vwap)
    if name == "vol_trend_5_60":
        volume_valid = close_valid & np.isfinite(market.volume)
        fast = valid_rolling_mean(market.volume, volume_valid, 5)
        slow = valid_rolling_mean(market.volume, volume_valid, 60)
        return _matrix_relative(fast, slow)
    if name in {"limit_up_count_20d", "limit_up_count_60d"}:
        window = 20 if name == "limit_up_count_20d" else 60
        consecutive = market.field("consecutive_limit_ups")
        hits = np.where(np.isfinite(consecutive) & (consecutive > 0), np.float32(1.0), np.float32(0.0))
        hits = hits.astype(np.float32)
        return valid_rolling_sum(hits, close_valid, window)
    # --- 扩充批次 (2026-09-05): numpy 内核实现, 口径与 strategy/scoring.py 一致 ---
    if name == "log_float_mv":
        # 优先使用交易所原始收盘价 raw_close，无 raw_close 字段时按 allow_close_fallback 决定是否回退 market.close
        # (与 strategy/scoring.py 同口径)。
        raw_close = market.fields.get("raw_close")
        has_real_raw_close = raw_close is not None and not bool(
            getattr(market, "raw_close_synthesized", False)
        )
        if has_real_raw_close:
            price = raw_close
        elif allow_close_fallback:
            _warn_raw_close_fallback_once("matrix_feature:log_float_mv")
            price = raw_close if raw_close is not None else market.close
        else:
            return np.full(market.shape, np.nan, dtype=np.float32)
        turnover = market.field("turnover_rate")
        valid = (
            np.isfinite(price)
            & (price > 0)
            & np.isfinite(turnover)
            & (turnover > 0)
            & np.isfinite(market.volume)
            & (market.volume > 0)
        )
        out = np.full(market.shape, np.nan, dtype=np.float32)
        np.multiply(price, market.volume, out=out, where=valid)
        np.divide(out, turnover, out=out, where=valid)
        np.log(out, out=out, where=valid)
        out[~np.isfinite(out)] = np.nan
        return out
    if name == "mom_accel_20_60" or name == "kdj_kd_diff":
        left, right = (
            (matrix_feature(market, "momentum_20d"), matrix_feature(market, "momentum_60d"))
            if name == "mom_accel_20_60"
            else (matrix_feature(market, "kdj_k"), matrix_feature(market, "kdj_d"))
        )
        out = np.full(market.shape, np.nan, dtype=np.float32)
        np.subtract(left, right, out=out, where=np.isfinite(left) & np.isfinite(right))
        return out
    if name == "rsi_14_delta_5d":
        rsi = matrix_feature(market, "rsi_14")
        return rsi - valid_shift(rsi, 5, np.isfinite(rsi))
    if name == "overnight_ret_20d":
        overnight = _matrix_relative(market.open, matrix_feature(market, "prev_close"))
        return valid_rolling_sum(overnight, np.isfinite(overnight), 20)
    if name == "intraday_ret_20d":
        intraday = _matrix_relative(market.close, market.open)
        return valid_rolling_sum(intraday, np.isfinite(intraday), 20)
    if name == "downside_vol_20d":
        daily = matrix_feature(market, "change_pct")
        downside = np.where(
            np.isfinite(daily), np.minimum(daily, np.float32(0.0)), np.nan,
        ).astype(np.float32)
        mean_sq = valid_rolling_mean(np.square(downside, dtype=np.float32), np.isfinite(downside), 20)
        out = np.full(market.shape, np.nan, dtype=np.float32)
        np.sqrt(mean_sq, out=out, where=np.isfinite(mean_sq))
        return out
    if name == "vol_regime_5_60":
        daily = matrix_feature(market, "change_pct")
        valid = np.isfinite(daily)
        return _matrix_ratio(
            valid_rolling_std(daily, valid, 5, ddof=1),
            valid_rolling_std(daily, valid, 60, ddof=1),
        )
    if name == "amplitude_trend_20_60":
        amplitude = matrix_feature(market, "amplitude")
        valid = np.isfinite(amplitude)
        return _matrix_relative(
            valid_rolling_mean(amplitude, valid, 20),
            valid_rolling_mean(amplitude, valid, 60),
        )
    if name == "obv_trend_20d":
        daily = matrix_feature(market, "change_pct")
        volume_valid = close_valid & np.isfinite(market.volume)
        signed = np.where(
            np.isfinite(daily), np.sign(daily) * market.volume, np.nan,
        ).astype(np.float32)
        total = valid_rolling_sum(signed, volume_valid & np.isfinite(daily), 20)
        scale = valid_rolling_mean(market.volume, volume_valid, 20) * np.float32(20.0)
        return _matrix_ratio(total, scale)
    if name == "amount_mean_20d":
        amount = market.field("amount")
        return valid_rolling_mean(amount / np.float32(1e8), np.isfinite(amount), 20)
    if name == "turnover_mean_20d" or name == "turnover_std_20d":
        turnover = market.field("turnover_rate")
        valid = np.isfinite(turnover)
        mean = valid_rolling_mean(turnover, valid, 20)
        if name == "turnover_mean_20d":
            return mean
        return _matrix_ratio(valid_rolling_std(turnover, valid, 20, ddof=1), mean)
    if name == "position_240d":
        high = valid_rolling_max(market.close, close_valid, 240)
        low = valid_rolling_min(market.close, close_valid, 240)
        return _matrix_ratio(market.close - low, high - low)
    if name == "distance_to_high_240d":
        return _matrix_relative(market.close, valid_rolling_max(market.close, close_valid, 240))
    raise ValueError(f"unsupported matrix feature: {name}")


def _matrix_rolling_skew(values: np.ndarray, window: int) -> np.ndarray:
    valid = np.isfinite(values)
    first = valid_rolling_mean(values, valid, window)
    second = valid_rolling_mean(np.square(values, dtype=np.float32), valid, window)
    third = valid_rolling_mean(
        (values * values * values).astype(np.float32), valid, window
    )
    variance = second - np.square(first, dtype=np.float32)
    central_third = (
        third
        - np.float32(3.0) * first * second
        + np.float32(2.0) * np.power(first, 3)
    )
    out = _matrix_ratio(central_third, np.sqrt(np.power(variance, 3)))
    out[np.isfinite(variance) & (variance <= 0)] = np.nan
    return out


def _matrix_rolling_corr(
    left: np.ndarray, right: np.ndarray, valid_mask: np.ndarray, window: int
) -> np.ndarray:
    valid = valid_mask & np.isfinite(left) & np.isfinite(right)
    product = (left * right).astype(np.float32)
    mean_left = valid_rolling_mean(left, valid, window)
    mean_right = valid_rolling_mean(right, valid, window)
    mean_product = valid_rolling_mean(product, valid, window)
    mean_left_sq = valid_rolling_mean(
        np.square(left, dtype=np.float32), valid, window
    )
    mean_right_sq = valid_rolling_mean(
        np.square(right, dtype=np.float32), valid, window
    )
    covariance = mean_product - mean_left * mean_right
    variance_left = mean_left_sq - np.square(mean_left, dtype=np.float32)
    variance_right = mean_right_sq - np.square(mean_right, dtype=np.float32)
    denominator = np.sqrt(variance_left * variance_right)
    out = _matrix_ratio(covariance, denominator)
    degenerate = (
        np.isfinite(variance_left)
        & np.isfinite(variance_right)
        & ((variance_left <= 0) | (variance_right <= 0))
    )
    out[degenerate] = np.nan
    return out


def _matrix_ema(values: np.ndarray, valid: np.ndarray, period: int) -> np.ndarray:
    return valid_ewm_adjust_false(values, valid, alpha=2.0 / (period + 1.0))


def _matrix_macd(values: np.ndarray, valid: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    dif = _matrix_ema(values, valid, 12) - _matrix_ema(values, valid, 26)
    dif = dif.astype(np.float32, copy=False)
    dea = valid_ewm_adjust_false(dif, np.isfinite(dif), alpha=2.0 / 10.0)
    return dif, dea


def _matrix_ratio(numerator: np.ndarray, denominator: np.ndarray) -> np.ndarray:
    out = np.full(numerator.shape, np.nan, dtype=np.float32)
    valid = np.isfinite(numerator) & np.isfinite(denominator) & (denominator != 0)
    np.divide(numerator, denominator, out=out, where=valid)
    return out


def _matrix_relative(numerator: np.ndarray, denominator: np.ndarray) -> np.ndarray:
    out = _matrix_ratio(numerator, denominator)
    out[np.isfinite(out)] -= np.float32(1.0)
    return out


def apply_time_masks(
    signals: SignalMatrix,
    entry_time_mask: np.ndarray,
    exit_time_mask: np.ndarray,
) -> SignalMatrix:
    if entry_time_mask.shape != (signals.shape[0],) or exit_time_mask.shape != (signals.shape[0],):
        raise ValueError("time mask length does not match SignalMatrix")
    entry_mask = np.asarray(entry_time_mask, dtype=bool)
    exit_mask = np.asarray(exit_time_mask, dtype=bool)
    entry = np.array(signals.entry, dtype=np.uint8, copy=True)
    exit_ = np.array(signals.exit, dtype=np.uint8, copy=True)
    entry[~entry_mask] = 0
    exit_[~exit_mask] = 0
    entry_codes = np.array(signals.entry_signal_code, dtype=np.int16, copy=True)
    exit_codes = np.array(signals.exit_signal_code, dtype=np.int16, copy=True)
    entry_codes[entry == 0] = -1
    exit_codes[exit_ == 0] = -1
    return _finalize_signal_matrix(
        entry,
        exit_,
        signals.score,
        entry_codes,
        exit_codes,
        entry_signal_ids=signals.entry_signal_ids,
        exit_signal_ids=signals.exit_signal_ids,
    )


def _valid_return_over_bars(
    values: np.ndarray,
    valid_mask: np.ndarray,
    bars: int,
) -> np.ndarray:
    previous = valid_shift(values, bars, valid_mask)
    out = np.full(values.shape, np.nan, dtype=np.float32)
    np.divide(values, previous, out=out, where=np.isfinite(previous) & (previous != 0))
    out -= np.float32(1.0)
    return out


def _optional_field(market: MarketDataMatrix, name: str) -> np.ndarray:
    values = market.fields.get(name)
    if values is None:
        return np.full(market.shape, np.nan, dtype=np.float32)
    return values


def _required_field_for_bound(
    market: MarketDataMatrix,
    config: dict,
    name: str,
) -> np.ndarray:
    if config.get(f"{name}_min") is None and config.get(f"{name}_max") is None:
        return np.full(market.shape, np.nan, dtype=np.float32)
    return market.field(name)


def _apply_bound(mask: np.ndarray, values: np.ndarray, config: dict, prefix: str) -> None:
    minimum = config.get(f"{prefix}_min")
    maximum = config.get(f"{prefix}_max")
    if minimum is not None and np.isfinite(values).any():
        mask &= values >= float(minimum)
    if maximum is not None and np.isfinite(values).any():
        mask &= values <= float(maximum)


def _symbol_in_boards(symbol: str, boards: list[str]) -> bool:
    for board in boards:
        if board == "沪主板" and symbol.startswith("60"):
            return True
        if board == "深主板" and symbol.startswith(("00", "001")):
            return True
        if board == "创业板" and symbol.startswith(("300", "301", "302")):
            return True
        if board == "科创板" and symbol.startswith(("688", "689")):
            return True
        if board == "北交所" and symbol.endswith(".BJ"):
            return True
    return False
