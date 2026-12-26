"""历史交易日数据完整性检测 — 停机缺口 / 盘中快照判别。

场景: 用户盘中停机后, 次日再启动并开实时行情, 实时 flush 写出"今天"分区后,
盘后管道的「今天已有数据 → 只刷今天」分支会让停机日的盘中快照永久留存
(close=停机时刻价, volume=半日累计, 技术指标全错且污染后续 lookback 类指标)。

判据 (quote_ts 列, 毫秒 Unix 时间戳, 仅实时 flush 写入真实值):
- null              → batch 拉取 / 盘后计算写入的权威历史 → 完整
- d < 今天 且 时刻 < d 15:00 → 盘中快照 (停机前实时写的) → 坏
- d < 今天 且 时刻 ≥ d 15:00 → 尾盘定版 (close_final) → 完整
- batch 权威行中仅夹杂少量零成交实时行 → 停牌残留 → 忽略
- d == 今天         → 实时更新中, 属正常, 不校验
- 分区缺失的候选日  → 缺口 (fuyao 日历可用按真实交易日, 否则工作日近似;
  节假日误报对修复只是空拉取, 但对 realtime_gate 是 409 死锁 —
  休市日永远无数据, 门禁循环放行不了, 故日历优先, 见 §4.24)

检测成本: 每分区只读 parquet 元数据 statistics (不解压数据页), 实测 ~0.5ms/分区。
"""
from __future__ import annotations

import contextlib
import logging
import math
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path

import polars as pl

from app.market_time import CN_TZ

logger = logging.getLogger(__name__)

# 尾盘定版线: quote_ts 达到当日 15:00 即视为收盘后写入 (含 close_final 定版)
CLOSE_CUTOFF = dt_time(15, 0)

# 扫描窗口: 最近 N 个自然日内、今天之前的交易日
SCAN_WINDOW_DAYS = 7

# 自动修复窗口: 最早坏日距今超过 N 个自然日 → 只报告不自动修 (更大缺口由用户手动 repair)
AUTO_REPAIR_MAX_LAG_DAYS = 5

# 参与检测的日K族表 (实时 flush 会写这三族的 daily/enriched)
_DAILY_TABLES = ("kline_daily", "kline_etf_daily", "kline_index_daily")

# 单日行数骤降判据 (P1-2): 某日分区总行数较近期基准中位数明显偏低 = 批量拉取缺股
# (2026-12-16 实测 5,159 vs 5,501)。正常停牌/退市只占全市场少数(几十只, ~1%),
# 相对阈值 5% + 绝对少 ≥20 行: 兼顾指数/ETF 小表, 不把正常波动几十只误报。
SHRUNK_ROW_RATIO = 0.05
SHRUNK_MIN_MISSING_ROWS = 20
SHRUNK_BASELINE_DAYS = 10

# 表 → 资产族 (用于管道/修复侧按族取起点)
TABLE_FAMILY = {
    "kline_daily": "stock",
    "kline_etf_daily": "etf",
    "kline_index_daily": "index",
}

FAMILY_TABLE = {family: table for table, family in TABLE_FAMILY.items()}

_OHLC_COLS = ("open", "high", "low", "close")
_OHLC_TOL = 1e-9


@dataclass(frozen=True)
class IntegrityIssue:
    day: date
    table: str
    kind: str  # "snapshot" | "missing" | "shrunken" | "bad_ohlc" | "zero_volume" | "pre_listing" | "corrupt"
    symbols: tuple[str, ...] = ()
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "day": self.day.isoformat(),
            "table": self.table,
            "asset_type": TABLE_FAMILY.get(self.table, "stock"),
            "kind": self.kind,
            "symbols": list(self.symbols),
            "reason": self.reason,
        }


def _quote_ts_max_ms(part_dir: Path) -> int | None:
    """读单个日期分区的 max(quote_ts); 列不存在/全 null/无统计 → None。

    优先走 parquet 元数据 row-group statistics (不解压数据页),
    statistics 缺失时回退 polars 列扫描。
    """
    import pyarrow.parquet as pq

    candidates: list[int | None] = []
    files = sorted(part_dir.glob("*.parquet"))
    if not files:
        return None
    for path in files:
        try:
            meta = pq.read_metadata(path)
            names = [meta.schema.column(i).name for i in range(meta.num_columns)]
            if "quote_ts" not in names:
                continue
            idx = names.index("quote_ts")
            file_max: int | None = None
            for rg in range(meta.num_row_groups):
                stats = meta.row_group(rg).column(idx).statistics
                if stats is not None and stats.max is not None:
                    value = stats.max
                    file_max = int(value) if file_max is None else max(file_max, int(value))
            if file_max is None and meta.num_rows > 0:
                # statistics 未写入 → 回退列扫描
                file_max = (
                    pl.scan_parquet(path)
                    .select(pl.col("quote_ts").max())
                    .collect()
                    .item()
                )
            candidates.append(file_max)
        except Exception as e:  # noqa: BLE001
            logger.debug("quote_ts scan skipped %s: %s", path, e)
    values = [v for v in candidates if v is not None]
    return max(values) if values else None


def _partition_row_count(part_dir: Path) -> int | None:
    """读单个日期分区的总行数 (parquet 元数据 num_rows, 不解压数据页)。"""
    import pyarrow.parquet as pq

    files = sorted(part_dir.glob("*.parquet"))
    if not files:
        return None
    total = 0
    for path in files:
        try:
            total += int(pq.read_metadata(path).num_rows)
        except Exception as e:  # noqa: BLE001
            logger.warning("row count scan skipped %s: %s", path, e)
            return None
    return total


def _recent_row_counts(base: Path, existing: set[date], today: date) -> dict[date, int]:
    """近期(今天之前最近 N 个)已存在分区的总行数, 供单日行数骤降比较。"""
    days = sorted((d for d in existing if d < today), reverse=True)[:SHRUNK_BASELINE_DAYS]
    counts: dict[date, int] = {}
    for d in days:
        n = _partition_row_count(base / f"date={d.isoformat()}")
        if n is not None:
            counts[d] = n
    return counts


def _shrunken_baseline(counts: dict[date, int], exclude: date) -> int | None:
    """近期分区行数的抗污染基准: 其余分区的最近秩上四分位 (nearest-rank p75)。

    P2-4: 中位数在「基准里过半分区本身残缺」时会塌到残缺值 (6/10 残缺 →
    一个都不标记); p75 在 6–7 天残缺时仍以正常日立基准, 又不像 max 那样
    容易被单日异常高值拉高。
    """
    baseline = sorted(n for d, n in counts.items() if d != exclude and n > 0)
    if not baseline:
        return None
    rank = max(1, math.ceil(0.75 * len(baseline)))
    return baseline[rank - 1]


def _is_shrunken_row_count(day: date, counts: dict[date, int]) -> bool:
    """该日总行数是否较近期基准 (其余分区 p75) 骤降 (单日成片缺股)。"""
    count = counts.get(day)
    if count is None:
        return False
    baseline = _shrunken_baseline(counts, day)
    if baseline is None or baseline <= 0:
        return False
    return (
        baseline - count >= SHRUNK_MIN_MISSING_ROWS
        and count < baseline * (1 - SHRUNK_ROW_RATIO)
    )


def _is_snapshot(day: date, quote_ts_ms: int | None) -> bool:
    """非空 quote_ts 且对应北京时间时刻早于当日收盘线 → 盘中快照。"""
    if quote_ts_ms is None:
        return False
    try:
        ts = datetime.fromtimestamp(int(quote_ts_ms) / 1000, tz=CN_TZ)
    except (OverflowError, OSError, ValueError):
        return False
    return ts.date() == day and ts.time() < CLOSE_CUTOFF


def _partition_is_snapshot(day: date, part_dir: Path, quote_ts_max_ms: int | None) -> bool:
    """判断整个分区是否仍是盘中快照, 而非同步后遗留的停牌实时行。

    batch 行用 null quote_ts 标识权威历史。实时轮询曾把停牌股票的 09:15、
    零成交记录写入分区; 后续 batch 会过滤停牌日, merge-upsert 因而留下这些
    孤立行。若分区已有 batch 行, 且当日收盘前的实时行全部零成交, 则它们不应
    让整个分区反复进入修复。整分区都是实时行时仍按快照处理, 包括盘前零成交。
    """
    if not _is_snapshot(day, quote_ts_max_ms):
        return False

    start_ms = int(datetime.combine(day, dt_time.min, tzinfo=CN_TZ).timestamp() * 1000)
    cutoff_ms = int(datetime.combine(day, CLOSE_CUTOFF, tzinfo=CN_TZ).timestamp() * 1000)
    authoritative_rows = 0
    suspicious_rows = 0

    for path in sorted(part_dir.glob("*.parquet")):
        try:
            schema = pl.read_parquet_schema(path)
            if "quote_ts" not in schema:
                continue
            columns = [
                name for name in ("quote_ts", "volume", "amount")
                if name in schema
            ]
            frame = pl.read_parquet(path, columns=columns).with_columns(
                pl.col("quote_ts").cast(pl.Int64, strict=False),
            )
            authoritative_rows += frame["quote_ts"].null_count()
            suspicious = frame.filter(
                pl.col("quote_ts").is_between(start_ms, cutoff_ms, closed="left")
            )
            if suspicious.is_empty():
                continue
            suspicious_rows += suspicious.height

            activity_columns = [
                name for name in ("volume", "amount") if name in suspicious.columns
            ]
            if not activity_columns:
                return True
            has_activity = suspicious.select(
                pl.any_horizontal(
                    pl.col(name).cast(pl.Float64, strict=False).fill_null(0) > 0
                    for name in activity_columns
                ).any()
            ).item()
            if has_activity:
                return True
        except Exception as e:
            logger.debug("snapshot residue scan skipped %s: %s", path, e)
            return True

    return suspicious_rows > 0 and authoritative_rows <= suspicious_rows


def _candidate_days(today: date, lookback_days: int) -> list[date]:
    """最近 lookback_days 自然日内、严格早于今天的交易日。

    fuyao 交易日历可用时按真实日历过滤 (休市日不进候选, 消除节假日误报 —
    2026 中秋 09-25 休市日曾被当缺失日, realtime_gate 409 死锁);
    从未取到日历时回退工作日近似 (历史行为)。
    """
    calendar = _trading_calendar()
    days: list[date] = []
    for offset in range(1, lookback_days + 1):
        d = today - timedelta(days=offset)
        if calendar is not None:
            if d in calendar:
                days.append(d)
        elif d.weekday() < 5:
            days.append(d)
    return sorted(days)


# ---------------------------------------------------------------------------
# 交易日历 (fuyao) — 「工作日近似」在节假日误报 missing; 修复任务对休市日
# 永远拉不到数据, realtime_gate 因此循环 409 (2026-09-25 中秋实证)。
# 取数失败时沿用上一次成功结果 (stale-while-error): 节假日表近乎不变,
# 陈旧日历仍远好于退回工作日近似 (长假期内误报会让门禁反复死锁)。
# ---------------------------------------------------------------------------
_CAL_TTL_S = 1800.0  # 成功/失败结论统一 30 分钟复取 (日历变化极稀疏)
_CAL_LOCK = threading.Lock()
_CAL: tuple[float, set[date] | None] = (0.0, None)  # (取数时刻, 交易日集合)


def _trading_calendar() -> set[date] | None:
    """A 股交易日集合 (fuyao 近一年); 从未取到过 → None (调用方回退周几近似)。

    与 trading_day.is_trading_day 探测链第 1 环同源; 这里需要**任意历史日**
    的判定, 故直接消费整年集合。线程安全 (gate / boot / 修复管道共用)。
    """
    now = time.monotonic()
    global _CAL
    with _CAL_LOCK:
        fetched_at, cached = _CAL
        if fetched_at and now - fetched_at < _CAL_TTL_S:
            return cached
    fetched: set[date] | None = None
    try:
        from app.data_providers import custom as custom_sources

        if custom_sources.is_custom_provider("fuyao"):
            raw = custom_sources.get_provider("fuyao").trading_days()
            if raw:
                fetched = set(raw)
    except Exception:  # noqa: BLE001 — 日历不可用不上抛, 回退 stale/近似
        fetched = None
    with _CAL_LOCK:
        _CAL = (now, fetched if fetched is not None else cached)
        return _CAL[1]


def scan_recent_integrity(
    data_dir: Path,
    *,
    today: date | None = None,
    lookback_days: int = SCAN_WINDOW_DAYS,
) -> list[IntegrityIssue]:
    """扫描最近交易日的数据完整性, 返回坏分区列表 (按日期升序)。

    每族表独立判定; 族内"最近无任何活动"(最新分区早于窗口)时整族跳过 —
    覆盖首次启动(无数据)与长期停用(用户自主)两类不应自动修复的场景。
    """
    data_dir = Path(data_dir)
    today = today or datetime.now(CN_TZ).date()
    window_start = today - timedelta(days=lookback_days)
    issues: list[IntegrityIssue] = []

    for table in _DAILY_TABLES:
        base = data_dir / table
        existing: set[date] = set()
        if base.exists():
            for part in base.glob("date=*"):
                try:
                    existing.add(date.fromisoformat(part.name[5:]))
                except ValueError:
                    continue
        latest = max(existing) if existing else None
        # 族内近期无活动 → 不判定 (首次启动 / 长期停用)
        if latest is None or latest < window_start:
            continue

        row_counts = _recent_row_counts(base, existing, today)

        for day in _candidate_days(today, lookback_days):
            if day not in existing:
                # 只报"尾部缺口": 晚于本地最新分区的缺失日。
                # 历史内部空洞是另一类问题(laggards), 已有独立告警, 不在此扩面。
                if day > latest:
                    issues.append(IntegrityIssue(day=day, table=table, kind="missing"))
                continue
            part_dir = base / f"date={day.isoformat()}"
            quote_ts = _quote_ts_max_ms(part_dir)
            if _partition_is_snapshot(day, part_dir, quote_ts):
                issues.append(IntegrityIssue(day=day, table=table, kind="snapshot"))
            if _is_shrunken_row_count(day, row_counts):
                issues.append(IntegrityIssue(day=day, table=table, kind="shrunken"))

    issues.sort(key=lambda i: (i.day, i.table))
    return issues


def earliest_issue_day(
    issues: list[IntegrityIssue],
    tables: Iterable[str] | None = None,
) -> date | None:
    """坏分区中最早的一天; tables 限定参与的表族 (None=全部)。"""
    scoped = (
        [i for i in issues if i.table in tables] if tables is not None else issues
    )
    return min((i.day for i in scoped), default=None)


def within_auto_repair_window(day: date | None, *, today: date | None = None) -> bool:
    """最早坏日是否落在自动修复窗口内 (≤ AUTO_REPAIR_MAX_LAG_DAYS 自然日)。"""
    if day is None:
        return False
    today = today or datetime.now(CN_TZ).date()
    return (today - day).days <= AUTO_REPAIR_MAX_LAG_DAYS


def prune_enriched_partitions(
    data_dir: Path,
    start: date,
    table: str = "kline_daily_enriched",
) -> int:
    """删除 enriched 表 date ≥ start 的日期分区, 使修复重算把它们当"新日期"。

    股票 enriched 增量重算只算 enriched 里不存在的日期; 盘中快照日分区已存在
    (虽是错的), 不删则永远不会被重算。指数/ETF 的 enriched 走 merge-upsert
    全行覆盖, 无需删除。删除后 run_pipeline(new_dates_only=True) 用剩余分区
    最近 60 天做历史前缀重算 (修复窗口 ≤5 天, 回看充足)。
    """
    base = Path(data_dir) / table
    if not base.exists():
        return 0
    import shutil

    removed = 0
    for part in base.glob("date=*"):
        try:
            d = date.fromisoformat(part.name[5:])
        except ValueError:
            continue
        if d >= start:
            shutil.rmtree(part, ignore_errors=True)
            removed += 1
    return removed


def load_listing_dates(data_dir: Path | str) -> dict[str, date]:
    """从 instruments 维表读取 {symbol: listing_date}（仅用于上市前脏行自检）。"""
    path = Path(data_dir) / "instruments" / "instruments.parquet"
    if not path.is_file():
        return {}
    try:
        schema = pl.read_parquet_schema(path)
        if not {"symbol", "listing_date"}.issubset(schema):
            return {}
        df = pl.read_parquet(path, columns=["symbol", "listing_date"], glob=False)
    except Exception as exc:  # noqa: BLE001
        logger.debug("load_listing_dates skipped: %s", exc)
        return {}
    out: dict[str, date] = {}
    for sym, raw in df.iter_rows():
        if not sym or raw is None:
            continue
        if isinstance(raw, datetime):
            out[str(sym)] = raw.date()
        elif isinstance(raw, date):
            out[str(sym)] = raw
        else:
            text = str(raw).strip()
            if not text:
                continue
            try:
                if len(text) == 8 and text.isascii() and text.isdigit():
                    out[str(sym)] = date(int(text[:4]), int(text[4:6]), int(text[6:8]))
                else:
                    out[str(sym)] = date.fromisoformat(text[:10])
            except ValueError:
                continue
    return out


def invalid_daily_rows(
    df: pl.DataFrame,
    trade_day: date | None = None,
    *,
    listing_dates: dict[str, date] | None = None,
    check_zero_volume: bool = True,
) -> pl.DataFrame:
    """检出单日/批次日 K 中的异常行，并附加 `_anomaly_kind` 列。

    检测维度：
    1. `bad_ohlc`: OHLC 任一为空/非有限/`<= 0`、`low > high`、`open`/`close` 越出 `[low, high]`，
       或 `volume`/`amount` 非有限/为负；
    2. `zero_volume`: 成交量或成交额为 0（开启 `check_zero_volume` 时）；
    3. `pre_listing`: 日期严格早于标的上市日期 (`listing_dates`)。
    """
    if df.is_empty():
        return df.with_columns(pl.lit("", dtype=pl.String).alias("_anomaly_kind"))

    cast_exprs = []
    for col in (*_OHLC_COLS, "volume", "amount"):
        if col in df.columns:
            cast_exprs.append(pl.col(col).cast(pl.Float64, strict=False).alias(f"__f_{col}"))
    work = df.with_columns(cast_exprs)

    bad_checks: list[pl.Expr] = []
    if all(col in df.columns for col in _OHLC_COLS):
        for col in _OHLC_COLS:
            c = pl.col(f"__f_{col}")
            bad_checks.append(c.is_null() | ~c.is_finite() | (c <= 0))
        o, h, l, cl = (pl.col(f"__f_{c}") for c in _OHLC_COLS)
        bad_checks.extend(
            [
                l > h + _OHLC_TOL,
                o < l - _OHLC_TOL,
                o > h + _OHLC_TOL,
                cl < l - _OHLC_TOL,
                cl > h + _OHLC_TOL,
            ]
        )
    else:
        bad_checks.append(pl.lit(True))

    for col in ("volume", "amount"):
        if col in df.columns:
            c = pl.col(f"__f_{col}")
            bad_checks.append(c.is_not_null() & (~c.is_finite() | (c < 0)))

    if trade_day is not None and "date" in df.columns:
        d_col = pl.col("date").cast(pl.Date, strict=False)
        bad_checks.append(d_col.is_null() | (d_col != trade_day))

    is_bad_ohlc = pl.any_horizontal(bad_checks).fill_null(True)

    is_zero_vol: pl.Expr = pl.lit(False)
    if check_zero_volume and ("volume" in df.columns or "amount" in df.columns):
        # 正常平盘停牌 (O == H == L == C 且 volume == 0 且 amount == 0) 不判为异常零成交；
        # 真异常零成交仅含:
        #   1. volume 或 amount 为空；
        #   2. 量额矛盾 (volume == 0 且 amount > 0，或 volume > 0 且 amount == 0)；
        #   3. 价格有波动 (high != low 或 open != close) 却 volume == 0 且 amount == 0。
        if all(col in df.columns for col in _OHLC_COLS):
            o, h, l, cl = (pl.col(f"__f_{c}") for c in _OHLC_COLS)
            is_flat_price = (
                ((h - l).abs() <= _OHLC_TOL)
                & ((o - cl).abs() <= _OHLC_TOL)
                & ((o - l).abs() <= _OHLC_TOL)
            ).fill_null(False)
        else:
            is_flat_price = pl.lit(False)

        if "volume" in df.columns and "amount" in df.columns:
            vc = pl.col("__f_volume")
            ac = pl.col("__f_amount")
            is_flat_halt = is_flat_price & (vc == 0) & (ac == 0)
            is_zero_vol = (
                vc.is_null()
                | ac.is_null()
                | ((vc == 0) & (ac > 0))
                | ((vc > 0) & (ac == 0))
                | ((vc == 0) & (ac == 0) & ~is_flat_halt)
            ).fill_null(True)
        elif "volume" in df.columns:
            vc = pl.col("__f_volume")
            is_zero_vol = (vc.is_null() | ((vc == 0) & ~is_flat_price)).fill_null(True)
        else:
            ac = pl.col("__f_amount")
            is_zero_vol = (ac.is_null() | ((ac == 0) & ~is_flat_price)).fill_null(True)

    is_pre_listing: pl.Expr = pl.lit(False)
    if listing_dates and "symbol" in df.columns:
        if "date" in df.columns:
            row_day = pl.col("date").cast(pl.Date, strict=False)
        elif trade_day is not None:
            row_day = pl.lit(trade_day, dtype=pl.Date)
        else:
            row_day = None
        if row_day is not None:
            list_df = pl.DataFrame(
                {
                    "symbol": list(listing_dates.keys()),
                    "__listing_date": list(listing_dates.values()),
                },
                schema={"symbol": pl.String, "__listing_date": pl.Date},
            )
            work = work.join(list_df, on="symbol", how="left")
            is_pre_listing = (
                pl.col("__listing_date").is_not_null()
                & row_day.is_not_null()
                & (row_day < pl.col("__listing_date"))
            )

    kind_expr = (
        pl.when(is_bad_ohlc)
        .then(pl.lit("bad_ohlc"))
        .when(is_pre_listing)
        .then(pl.lit("pre_listing"))
        .when(is_zero_vol)
        .then(pl.lit("zero_volume"))
        .otherwise(pl.lit(""))
        .alias("_anomaly_kind")
    )
    flagged = work.with_columns(kind_expr).filter(pl.col("_anomaly_kind") != "")
    drop_cols = [c for c in flagged.columns if c.startswith("__f_") or c == "__listing_date"]
    return flagged.drop(drop_cols)


def inspect_daily_partition(
    data_dir: Path | str,
    table: str,
    day: date,
    *,
    listing_dates: dict[str, date] | None = None,
    check_zero_volume: bool = True,
    today: date | None = None,
) -> list[IntegrityIssue]:
    """对单个日 K 分区执行细粒度自检（坏 OHLC / 零成交 / 上市前脏行 / 盘中快照残留 / 损坏文件）。"""
    root = Path(data_dir)
    part_dir = root / table / f"date={day.isoformat()}"
    files = sorted(part_dir.glob("*.parquet")) if part_dir.is_dir() else []
    if not files:
        return [
            IntegrityIssue(
                day=day,
                table=table,
                kind="missing",
                reason="分区文件缺失",
            )
        ]
    try:
        frames = [pl.read_parquet(f, glob=False) for f in files]
        df = pl.concat(frames, how="diagonal_relaxed") if len(frames) > 1 else frames[0]
    except Exception as exc:  # noqa: BLE001
        return [
            IntegrityIssue(
                day=day,
                table=table,
                kind="corrupt",
                reason=f"分区 Parquet 不可读: {exc}",
            )
        ]

    issues: list[IntegrityIssue] = []
    ref_today = today or datetime.now(CN_TZ).date()
    if day < ref_today:
        quote_ts = _quote_ts_max_ms(part_dir)
        if _partition_is_snapshot(day, part_dir, quote_ts):
            issues.append(
                IntegrityIssue(
                    day=day,
                    table=table,
                    kind="snapshot",
                    reason="停机前盘中快照残留",
                )
            )

    if df.is_empty():
        issues.append(
            IntegrityIssue(
                day=day,
                table=table,
                kind="corrupt",
                reason="分区行数为 0",
            )
        )
        return issues

    effective_listing = listing_dates if (table == "kline_daily") else None
    effective_zero = check_zero_volume and (table in ("kline_daily", "kline_etf_daily"))
    bad = invalid_daily_rows(
        df,
        day,
        listing_dates=effective_listing,
        check_zero_volume=effective_zero,
    )
    if not bad.is_empty() and "symbol" in bad.columns:
        reason_map = {
            "bad_ohlc": "OHLC 异常 (low > high / close <= 0 / 非有限值)",
            "pre_listing": "上市前脏行 (交易日早于上市日)",
            "zero_volume": "零成交异常行 (volume <= 0 或 amount <= 0)",
        }
        for kind in ("bad_ohlc", "pre_listing", "zero_volume"):
            sub = bad.filter(pl.col("_anomaly_kind") == kind)
            if sub.is_empty():
                continue
            syms = tuple(sorted({str(s) for s in sub["symbol"].drop_nulls().to_list()}))
            issues.append(
                IntegrityIssue(
                    day=day,
                    table=table,
                    kind=kind,
                    symbols=syms,
                    reason=reason_map[kind],
                )
            )
    return issues


def scan_daily_health(
    data_dir: Path | str,
    *,
    assets: list[str] | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    today: date | None = None,
    lookback_days: int = SCAN_WINDOW_DAYS,
    check_zero_volume: bool = True,
    persist: bool = True,
) -> dict:
    """执行历史日 K 异常自检，并将结果持久化到 `daily_health`（绝不丢弃窗外待修记录）。"""
    root = Path(data_dir)
    ref_today = today or datetime.now(CN_TZ).date()
    selected_assets = [a for a in (assets or ["stock", "etf", "index"]) if a in FAMILY_TABLE]
    if not selected_assets:
        raise ValueError("assets 至少包含 stock/etf/index 之一")

    listing_dates = load_listing_dates(root) if "stock" in selected_assets else {}
    issues: list[IntegrityIssue] = []
    checked: set[tuple[str, str]] = set()

    for asset in selected_assets:
        table = FAMILY_TABLE[asset]
        base = root / table
        existing: set[date] = set()
        if base.is_dir():
            for part in base.glob("date=*"):
                try:
                    existing.add(date.fromisoformat(part.name[5:]))
                except ValueError:
                    continue
        if start_date is not None or end_date is not None:
            s_day = start_date or (min(existing) if existing else ref_today - timedelta(days=lookback_days))
            e_day = end_date or ref_today
            target_days = sorted(d for d in existing if s_day <= d <= e_day)
        else:
            cutoff = ref_today - timedelta(days=lookback_days)
            target_days = sorted(d for d in existing if cutoff <= d < ref_today)

        row_counts = _recent_row_counts(base, existing, ref_today)
        for day in target_days:
            checked.add((asset, day.isoformat()))
            part_issues = inspect_daily_partition(
                root,
                table,
                day,
                listing_dates=listing_dates,
                check_zero_volume=check_zero_volume,
                today=ref_today,
            )
            issues.extend(part_issues)
            if _is_shrunken_row_count(day, row_counts):
                issues.append(
                    IntegrityIssue(
                        day=day,
                        table=table,
                        kind="shrunken",
                        reason="单日分区行数骤降",
                    )
                )

    issues.sort(key=lambda i: (i.day, i.table, i.kind))
    if persist:
        from app.services import daily_health

        if checked:
            all_days = [date.fromisoformat(d) for _, d in checked]
            scan_start, scan_end = min(all_days), max(all_days)
        else:
            scan_start = start_date or (ref_today - timedelta(days=lookback_days))
            scan_end = end_date or ref_today
        state = daily_health.record_scan(
            root,
            issues,
            assets=selected_assets,
            start=scan_start,
            end=scan_end,
            checked=checked,
        )
    else:
        from app.services import daily_health

        state = daily_health.snapshot(root)

    return {
        "status": "ok",
        "assets": selected_assets,
        "checked_partitions": len(checked),
        "issues_found": len(issues),
        "issues": [i.to_dict() for i in issues],
        "pending_total": len(state["entries"]),
        "pending_entries": state["entries"],
    }


def describe_issues(issues: list[IntegrityIssue]) -> str:
    """面向用户的一句话描述 (409 详情 / 日志用)。"""
    if not issues:
        return ""
    days = sorted({i.day for i in issues})
    day_text = "、".join(d.isoformat() for d in days)
    kinds = {i.kind for i in issues}
    reasons: list[str] = []
    if "snapshot" in kinds:
        reasons.append("停机前的盘中快照")
    if "shrunken" in kinds:
        reasons.append("单日行数残缺")
    if "missing" in kinds:
        reasons.append("缺失")
    if "bad_ohlc" in kinds:
        reasons.append("OHLC 异常")
    if "zero_volume" in kinds:
        reasons.append("零成交异常")
    if "pre_listing" in kinds:
        reasons.append("上市前脏行")
    if "corrupt" in kinds:
        reasons.append("分区损坏")
    reason = "、".join(reasons) if reasons else "异常"
    return f"{day_text} 的数据为{reason}"


def launch_integrity_repair(app_state, start_date: date, reason: str) -> tuple[str | None, bool]:
    """自动创建数据修复任务 (复用 repair_daily 管道 + JobStore 任务体系)。

    返回 (job_id, is_new):
    - (None, False)  : 无法修复 (无 batch 能力 / 无 repo)
    - (id, False)    : 已有 pending/running 任务复用 (singleflight)
    - (id, True)     : 新建并启动
    任务体与 /api/kline/repair_daily 完全一致: run slot + 实时 paused 互斥 +
    run_repair_daily(override_start_date)。

    调度自适应: 调用方在事件循环内 (API 端点) → executor 后台执行;
    无事件循环 (boot Timer 线程) → 独立 daemon 线程执行。
    """
    import asyncio
    import threading

    repo = getattr(app_state, "repo", None)
    capset = getattr(app_state, "capabilities", None)
    if repo is None or capset is None:
        return None, False
    try:
        from app.tickflow.capabilities import Cap

        if not capset.has(Cap.KLINE_DAILY_BATCH):
            logger.info("integrity repair skipped: no KLINE_DAILY_BATCH capability")
            return None, False
    except Exception:  # noqa: BLE001
        return None, False

    from app.services.pipeline_jobs import (
        JobCancelledError,
        job_store,
        release_run_slot,
        run_with_capacity,
        try_acquire_run_slot,
    )
    from app.services.repair_daily import run_repair_daily

    job_id, is_new = job_store.create()
    if not is_new:
        return job_id, False

    qs = getattr(app_state, "quote_service", None)

    def progress(stage: str, pct: int, msg: str,
                 stage_pct: int | None = None, skip_log: bool = False) -> None:
        job_store.progress(job_id, stage, pct, msg, stage_pct=stage_pct, skip_log=skip_log)

    def _run() -> dict:
        # 修复期间暂停实时取数, 防止覆写同一批 parquet 竞态
        if qs:
            with qs.paused():
                return run_repair_daily(repo, capset, start_date, on_progress=progress)
        return run_repair_daily(repo, capset, start_date, on_progress=progress)

    def _execute() -> None:
        try:
            if not try_acquire_run_slot(job_id):
                job_store.fail(job_id, "已有数据任务在运行(或上一次任务卡死未结束),请稍后再试")
                return
            result = run_with_capacity(job_id, _run)
            if isinstance(result, dict) and "error" in result:
                job_store.fail(job_id, str(result["error"]))
            else:
                job_store.succeed(job_id, result)
        except JobCancelledError:
            pass  # 已由 terminate() 标记失败
        except Exception as e:  # noqa: BLE001
            logger.exception("integrity repair failed: job_id=%s", job_id)
            job_store.fail(job_id, str(e))
        finally:
            release_run_slot(job_id)
            with contextlib.suppress(Exception):
                from app.services.data_status_cache import invalidate_storage_cache

                invalidate_storage_cache()

    try:
        loop = asyncio.get_running_loop()

        async def task() -> None:
            await loop.run_in_executor(None, _execute)

        asyncio.create_task(task())
    except RuntimeError:
        threading.Thread(
            target=_execute, daemon=True, name=f"integrity-repair-{job_id[:8]}"
        ).start()

    logger.warning("integrity: 自动修复任务启动 job=%s start=%s reason=%s", job_id, start_date, reason)
    return job_id, True


def boot_integrity_check(app_state) -> None:
    """启动自检 (后台线程调用): 发现窗口内的坏数据自动创建修复任务。

    分钟K缺口无需单独处理 — 修复管道 Step 2.5 在 minute_sync_enabled 时
    以 start=max(datetime) 增量补洞, 天然覆盖停机缺口。
    """
    repo = getattr(app_state, "repo", None)
    if repo is None:
        return
    try:
        issues = scan_recent_integrity(repo.store.data_dir)
    except Exception as e:  # noqa: BLE001
        logger.warning("boot integrity scan failed: %s", e)
        return
    if not issues:
        logger.info("boot integrity check: 近 %d 个交易日数据完整", SCAN_WINDOW_DAYS)
        return
    earliest = earliest_issue_day(issues)
    logger.warning("boot integrity check: %s (共 %d 个坏分区)", describe_issues(issues), len(issues))
    if not within_auto_repair_window(earliest):
        logger.warning(
            "integrity: 最早坏日 %s 超出自动修复窗口(%d 天), 请在数据页手动执行数据修正",
            earliest, AUTO_REPAIR_MAX_LAG_DAYS,
        )
        return
    with contextlib.suppress(Exception):
        launch_integrity_repair(app_state, earliest, "boot_integrity_check")
