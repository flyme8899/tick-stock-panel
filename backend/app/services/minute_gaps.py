"""分钟数据缺口体检、状态持久化与按日/范围补拉。

纯 MIT 净室实现：
- 按资产分流（stock -> kline_minute / kline_daily；etf -> kline_etf_minute / kline_etf_daily）。
- 完整交易日标准为 240 根（上午 120 + 下午 120），兼容开盘标记法与收盘标记法，
  上下午独立计数避免两端抵消中间空洞。
- 当日按北京时间已开盘分钟数折算 expected，避免盘中误报。
- 整日零成交且同资产日线确认无成交的停牌残留不误报为缺口；日线缺失或不可读时
  保守保留缺口判定。
- 缺口登记持久化在 `<data_dir>/.state/minute_gaps_state.json`，热路径读取仅读小 JSON，
  不扫描全量 Parquet；补拉后按剩余缺口幂等更新并清理已补齐交易日。
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import date as _date
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import polars as pl

from app.market_time import cn_now
from app.services.fs_utils import atomic_write_text, partition_writer

logger = logging.getLogger(__name__)

# 完整交易日标准根数（上午 120 + 下午 120）
FULL_DAY_BARS = 240
# 单次扫描最多返回的缺口行数，防止全市场清单撑爆响应
MAX_GAP_ROWS = 2000

MINUTE_ASSETS: tuple[str, ...] = ("stock", "etf")
_ASSET_DIRS: dict[str, tuple[str, str]] = {
    "stock": ("kline_minute", "kline_daily"),
    "etf": ("kline_etf_minute", "kline_etf_daily"),
}
_STATE_FILENAME = "minute_gaps_state.json"
_STATE_VERSION = 1


@dataclass(frozen=True)
class MinuteGap:
    """单条缺口记录：某标的在某交易日仅覆盖 covered_bars / expected_bars 根。"""

    symbol: str
    trade_date: str
    actual_bars: int
    expected_bars: int
    covered_bars: int
    first_time: str | None
    last_time: str | None
    asset_type: str = "stock"

    @property
    def missing_bars(self) -> int:
        return max(0, self.expected_bars - self.covered_bars)

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset_type": self.asset_type,
            "symbol": self.symbol,
            "date": self.trade_date,
            "actual_bars": self.actual_bars,
            "covered_bars": self.covered_bars,
            "expected_bars": self.expected_bars,
            "missing_bars": self.missing_bars,
            "first_time": self.first_time,
            "last_time": self.last_time,
        }


def normalize_minute_asset(asset_type: str | None) -> str:
    value = str(asset_type or "stock").strip().lower()
    if value not in _ASSET_DIRS:
        raise ValueError(f"不支持的分钟资产类型: {asset_type} (仅支持 stock/etf)")
    return value


def minute_dir_for_asset(data_dir: Path | str, asset_type: str = "stock") -> Path:
    asset = normalize_minute_asset(asset_type)
    return Path(data_dir) / _ASSET_DIRS[asset][0]


def asset_type_for_minute_dir(minute_dir: Path) -> str:
    return "etf" if minute_dir.name == "kline_etf_minute" else "stock"


def daily_dir_for(minute_dir: Path) -> Path:
    return minute_dir.parent / (
        "kline_etf_daily" if minute_dir.name == "kline_etf_minute" else "kline_daily"
    )


def expected_bars_for(trade_date: _date, today: _date, now_hm: tuple[int, int]) -> int:
    """某交易日应有的分钟根数。历史日恒为 240；当日按已交易分钟折算。"""
    if trade_date != today:
        return FULL_DAY_BARS
    h, m = now_hm
    if h < 9 or (h == 9 and m < 30):
        return 0
    if h < 11 or (h == 11 and m <= 30):
        return (h - 9) * 60 + m - 30
    if h < 13:
        return 120
    if h < 15:
        return 120 + (h - 13) * 60 + m
    return FULL_DAY_BARS


def _daily_active_symbols(daily_dir: Path, date_str: str) -> set[str] | None:
    """用同资产当日日线核对成交；None 表示无法核对，不能排除零成交分钟记录。"""
    part = daily_dir / f"date={date_str}" / "part.parquet"
    if not part.exists():
        return None
    try:
        schema = pl.scan_parquet(part, glob=False).collect_schema()
        if not {"symbol", "volume", "amount"}.issubset(schema):
            return None
        daily = pl.read_parquet(part, glob=False, columns=["symbol", "volume", "amount"])
        if daily.is_empty():
            return None
        daily = daily.with_columns(
            pl.col(c).cast(pl.Float64, strict=False) for c in ("volume", "amount")
        )
        active_df = daily.filter(
            (pl.col("volume") != 0).fill_null(True) | (pl.col("amount") != 0).fill_null(True)
        )
        return set(active_df["symbol"].to_list())
    except Exception as exc:  # noqa: BLE001
        logger.warning("分钟体检日线核对失败 %s: %s", part, exc)
        return None


def _read_minute_activity(part: Path, symbols: list[str] | None) -> pl.DataFrame:
    frame = pl.scan_parquet(part, glob=False, hive_partitioning=False)
    columns = frame.collect_schema().names()
    if symbols is not None:
        frame = frame.filter(pl.col("symbol").is_in(symbols))
    selected = ["symbol", "datetime", *[c for c in ("volume", "amount") if c in columns]]
    return frame.select(selected).collect()


def _session_bars(expected: int) -> pl.Expr:
    """兼容开盘/收盘标记法，早午盘各自核对。"""
    stamp = pl.col("datetime")
    minute = stamp.dt.hour().cast(pl.Int32) * 60 + stamp.dt.minute()

    def _count(start: int, length: int) -> pl.Expr:
        if length <= 0:
            return pl.lit(0, dtype=pl.UInt32)
        return pl.max_horizontal(
            minute.filter(minute.is_between(start + shift, start + shift + length - 1)).n_unique()
            for shift in (0, 1)
        )

    return _count(570, min(expected, 120)) + _count(780, expected - 120)


def minute_groups(df: pl.DataFrame, day: _date, expected: int) -> pl.DataFrame:
    if df.is_empty():
        return pl.DataFrame(
            schema={
                "symbol": pl.String,
                "n": pl.UInt32,
                "first": pl.Datetime,
                "last": pl.Datetime,
                "covered": pl.UInt32,
                "zero_activity": pl.Boolean,
            }
        )
    stamp = pl.col("datetime")
    zero: pl.Expr = pl.lit(False)
    if {"volume", "amount"}.issubset(df.columns):
        zero = pl.all_horizontal(
            (pl.col(c).cast(pl.Float64, strict=False) == 0).fill_null(False)
            for c in ("volume", "amount")
        ).all()
    return (
        df.filter(
            pl.col("symbol").is_not_null(),
            stamp.dt.date() == day,
            stamp == stamp.dt.truncate("1m"),
        )
        .group_by("symbol")
        .agg(
            stamp.n_unique().alias("n"),
            stamp.min().alias("first"),
            stamp.max().alias("last"),
            _session_bars(expected).alias("covered"),
            zero.alias("zero_activity"),
        )
    )


def _incomplete(
    groups: pl.DataFrame,
    active: set[str] | None,
    expected: int,
) -> tuple[pl.DataFrame, int]:
    count = groups.height
    if active is not None:
        groups = groups.filter(~pl.col("zero_activity") | pl.col("symbol").is_in(list(active)))
    return groups.filter(pl.col("covered") < expected), count - groups.height


def partial_session_coverage(df: pl.DataFrame, daily_dir: Path, day: _date) -> int | None:
    """单标的历史分钟核对：完整或无成交残留返回 None，残缺返回实际覆盖分钟数。"""
    if "symbol" not in df.columns:
        df = df.with_columns(pl.lit("").alias("symbol"))
    groups = minute_groups(df, day, FULL_DAY_BARS)
    if groups.is_empty():
        return 0
    active = _daily_active_symbols(daily_dir, day.isoformat()) if groups["zero_activity"].any() else None
    bad, _ = _incomplete(groups, active, FULL_DAY_BARS)
    return None if bad.is_empty() else int(bad["covered"][0])


def count_remaining_gaps(
    minute_dir: Path,
    trade_date: _date,
    symbols: list[str],
    now: datetime,
) -> int:
    """复查刚补拉的分钟分区并刷新该日覆盖摘要。"""
    part = minute_dir / f"date={trade_date.isoformat()}" / "part.parquet"
    if not part.exists():
        return len(symbols)
    from app.services import minute_coverage

    stamp = minute_coverage.signature(part)
    df = _read_minute_activity(part, None)
    expected = expected_bars_for(trade_date, now.date(), (now.hour, now.minute))
    groups = minute_groups(df, trade_date, expected)
    active = _daily_active_symbols(daily_dir_for(minute_dir), trade_date.isoformat())
    minute_coverage.inspect_day(
        part,
        stamp,
        df,
        checked=(groups, active) if expected == FULL_DAY_BARS else None,
    )
    if not symbols:
        bad_all, _ = _incomplete(groups, active, expected)
        return bad_all.height
    scoped = groups.filter(pl.col("symbol").is_in(symbols))
    bad, _ = _incomplete(scoped, active, expected)
    return len(set(symbols)) - scoped.height + bad.height


def estimate_missing_bars(
    frame: pl.DataFrame,
    trade_date: _date,
    symbols: list[str],
    now: datetime,
) -> int:
    """逐标的、逐交易时段估算缺根数。"""
    if trade_date.weekday() >= 5 or not symbols:
        return 0
    expected = expected_bars_for(trade_date, now.date(), (now.hour, now.minute))
    if expected <= 0:
        return 0
    if frame.is_empty():
        return expected * len(symbols)
    cutoff = now.replace(tzinfo=None)
    selected = frame.filter(
        pl.col("symbol").is_in(symbols) & (pl.col("datetime") <= cutoff)
    )
    counts = minute_groups(selected, trade_date, expected)
    return max(0, expected * len(symbols) - int(counts["covered"].sum()))


def scan_minute_gaps(
    minute_dir: Path,
    *,
    today: _date,
    now_hm: tuple[int, int],
    symbols: list[str] | None = None,
    dates: list[str] | None = None,
    limit: int = MAX_GAP_ROWS,
    tracked: set[str] | None = None,
) -> dict[str, Any]:
    """扫描指定资产的分钟分区，返回缺口明细与按日汇总，并更新覆盖清单。"""
    date_set = set(dates) if dates else None
    asset_type = asset_type_for_minute_dir(minute_dir)

    gaps: list[MinuteGap] = []
    scanned_dates: list[str] = []
    scanned_symbols: set[str] = set()
    complete_dates: list[str] = []
    inactive_symbol_days = 0
    truncated = False

    from app.services import minute_coverage

    daily_dir = daily_dir_for(minute_dir)
    parts: dict[str, Path] = {}
    if minute_dir.exists():
        for p in minute_dir.glob("date=*/part.parquet"):
            parts[p.parent.name.removeprefix("date=")] = p

    scope = set(symbols) if symbols else tracked
    if scope and (parts or date_set):
        lo, hi = (min(parts), max(parts)) if parts else ("", "")
        if daily_dir.exists():
            for ref in daily_dir.glob("date=*/part.parquet"):
                key = ref.parent.name.removeprefix("date=")
                if key in date_set if date_set else (lo <= key <= hi):
                    parts.setdefault(key, minute_dir / ref.parent.name / "part.parquet")
        if date_set:
            for key in date_set:
                parts.setdefault(key, minute_dir / f"date={key}" / "part.parquet")

    for date_str in sorted(parts):
        part = parts[date_str]
        if date_set and date_str not in date_set:
            continue
        try:
            trade_date = _date.fromisoformat(date_str)
        except ValueError:
            continue
        expected = expected_bars_for(trade_date, today, now_hm)
        if expected <= 0:
            continue
        try:
            stamp = minute_coverage.signature(part)
            df = (
                _read_minute_activity(part, symbols or None)
                if stamp[0]
                else pl.DataFrame(schema={"symbol": pl.String, "datetime": pl.Datetime})
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("分钟分区读取失败 %s: %s", part, exc)
            continue
        scanned_dates.append(date_str)
        groups = minute_groups(df, trade_date, expected)
        active = _daily_active_symbols(daily_dir, date_str)
        if not symbols and stamp[0]:
            checked = (groups, active) if expected == FULL_DAY_BARS else None
            minute_coverage.inspect_day(part, stamp, df, checked=checked)
        present = set(groups["symbol"].to_list()) if not groups.is_empty() else set()
        absent = ((active or set()) & (scope or set())) - present
        if not stamp[0] and scope and active is None:
            # 整日分钟缺失且无日线对照时，对显式请求的标的不掩盖缺失
            absent = set(scope) - present
        scanned_symbols.update(present | absent)
        bad, inactive = _incomplete(groups, active, expected)
        inactive_symbol_days += inactive
        if not absent and bad.is_empty():
            if inactive < len(present):
                complete_dates.append(date_str)
            continue
        for symbol in sorted(absent):
            gaps.append(MinuteGap(symbol, date_str, 0, expected, 0, None, None, asset_type=asset_type))
            if len(gaps) >= limit:
                truncated = True
                break
        if truncated:
            break
        for row in bad.sort(["covered", "symbol"]).iter_rows(named=True):
            gaps.append(
                MinuteGap(
                    symbol=row["symbol"],
                    trade_date=date_str,
                    actual_bars=int(row["n"]),
                    covered_bars=int(row["covered"]),
                    expected_bars=expected,
                    first_time=row["first"].strftime("%H:%M") if row["first"] else None,
                    last_time=row["last"].strftime("%H:%M") if row["last"] else None,
                    asset_type=asset_type,
                )
            )
            if len(gaps) >= limit:
                truncated = True
                break
        if truncated:
            break

    by_date: dict[str, dict[str, Any]] = {}
    for gap in gaps:
        cell = by_date.setdefault(
            gap.trade_date,
            {
                "date": gap.trade_date,
                "gap_symbols": 0,
                "missing_bars": 0,
                "expected_bars": gap.expected_bars,
            },
        )
        cell["gap_symbols"] += 1
        cell["missing_bars"] += gap.missing_bars

    return {
        "status": "ok",
        "asset_type": asset_type,
        "scanned_dates": len(scanned_dates),
        "scanned_date_list": scanned_dates,
        "scanned_symbols": len(scanned_symbols),
        "inactive_symbol_days": inactive_symbol_days,
        "complete_dates": sorted(complete_dates),
        "gaps": [g.to_dict() for g in gaps],
        "summary_by_date": sorted(by_date.values(), key=lambda c: c["date"]),
        "truncated": truncated,
        "limit": limit,
    }


# --------------------------------------------------------------------------- #
# 缺口状态持久化与幂等清理 (热路径仅读小 JSON，不扫 Parquet)
# --------------------------------------------------------------------------- #


def gap_state_path(data_dir: Path | str) -> Path:
    return Path(data_dir) / ".state" / _STATE_FILENAME


def _empty_state() -> dict[str, Any]:
    return {
        "version": _STATE_VERSION,
        "updated_at": None,
        "assets": {
            "stock": {"dates": {}},
            "etf": {"dates": {}},
        },
    }


def _read_state_unlocked(data_dir: Path | str) -> dict[str, Any]:
    path = gap_state_path(data_dir)
    if not path.is_file():
        return _empty_state()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("分钟缺口状态文件不可读, 按空状态降级 %s: %s", path, exc)
        return _empty_state()
    if not isinstance(raw, dict):
        return _empty_state()
    assets = raw.get("assets")
    state = _empty_state()
    state["updated_at"] = raw.get("updated_at")
    if isinstance(assets, dict):
        for asset in MINUTE_ASSETS:
            node = assets.get(asset)
            if isinstance(node, dict) and isinstance(node.get("dates"), dict):
                state["assets"][asset]["dates"] = {
                    str(k): v for k, v in node["dates"].items() if isinstance(v, dict)
                }
    return state


def load_gap_state(
    data_dir: Path | str,
    *,
    asset_type: str | None = None,
) -> dict[str, Any]:
    """只读读取持久化的分钟缺口登记（零 Parquet 扫描）。"""
    state = _read_state_unlocked(data_dir)
    if asset_type is None or asset_type == "all":
        assets = MINUTE_ASSETS
    else:
        assets = (normalize_minute_asset(asset_type),)

    by_asset: dict[str, dict[str, Any]] = {}
    all_gaps: list[dict[str, Any]] = []
    for asset in assets:
        date_map = state["assets"][asset]["dates"]
        ordered_dates = sorted(date_map)
        asset_gaps: list[dict[str, Any]] = []
        summary_by_date: list[dict[str, Any]] = []
        for day in ordered_dates:
            entry = date_map[day]
            items = entry.get("gaps") or []
            if not items:
                continue
            asset_gaps.extend(items)
            summary_by_date.append(
                {
                    "date": day,
                    "gap_symbols": len(items),
                    "missing_bars": int(entry.get("missing_bars", 0)),
                    "expected_bars": int(entry.get("expected_bars", FULL_DAY_BARS)),
                }
            )
        by_asset[asset] = {
            "asset_type": asset,
            "gap_dates": len(summary_by_date),
            "gap_count": len(asset_gaps),
            "summary_by_date": summary_by_date,
            "gaps": asset_gaps,
        }
        all_gaps.extend(asset_gaps)
    return {
        "version": state["version"],
        "updated_at": state["updated_at"],
        "total_gaps": len(all_gaps),
        "by_asset": by_asset,
    }


def record_gap_scan(
    data_dir: Path | str,
    asset_type: str,
    scan_result: dict[str, Any],
    *,
    scanned_dates: list[str] | None = None,
    scoped_symbols: set[str] | list[str] | None = None,
) -> dict[str, Any]:
    """将一次缺口扫描结果幂等合并写入状态文件。

    - 全量扫描 (`scoped_symbols is None`)：覆盖每个扫描日的整日缺口，已补齐的扫描日自动清除；
    - 局部标的扫描/补拉 (`scoped_symbols` 非空)：仅更新/清除落在 `scoped_symbols` 内的缺口，
      100% 保留同日其他未扫描/未补拉标的的持久化缺口。
    """
    asset = normalize_minute_asset(asset_type)
    root = Path(data_dir)
    path = gap_state_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    scope_set = {str(s) for s in scoped_symbols if s} if scoped_symbols else None

    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in scan_result.get("gaps") or []:
        day = str(item.get("date") or "")
        if not day:
            continue
        if scope_set is not None and str(item.get("symbol") or "") not in scope_set:
            continue
        grouped.setdefault(day, []).append(dict(item))

    covered_dates = set(scanned_dates or scan_result.get("scanned_date_list") or [])
    covered_dates.update(scan_result.get("complete_dates") or [])
    covered_dates.update(grouped.keys())

    with partition_writer(root, "state:minute_gaps", retry_s=0.1, attempts=10, on_busy="info"):
        state = _read_state_unlocked(root)
        dates_map = dict(state["assets"][asset]["dates"])
        for day in covered_dates:
            incoming_items = grouped.get(day, [])
            if scope_set is not None:
                existing_entry = dates_map.get(day) or {}
                preserved = [
                    dict(r)
                    for r in (existing_entry.get("gaps") or [])
                    if str(r.get("symbol") or "") not in scope_set
                ]
                merged_items = [*preserved, *incoming_items]
            else:
                merged_items = incoming_items

            if not merged_items:
                dates_map.pop(day, None)
            else:
                merged_items.sort(key=lambda r: (str(r.get("symbol", "")), str(r.get("date", ""))))
                dates_map[day] = {
                    "date": day,
                    "gap_symbols": len(merged_items),
                    "missing_bars": sum(int(r.get("missing_bars", 0)) for r in merged_items),
                    "expected_bars": int(merged_items[0].get("expected_bars", FULL_DAY_BARS)),
                    "gaps": merged_items,
                }
        state["assets"][asset]["dates"] = {k: dates_map[k] for k in sorted(dates_map)}
        state["updated_at"] = cn_now().isoformat(timespec="seconds")
        atomic_write_text(path, json.dumps(state, ensure_ascii=False, indent=2))
    return load_gap_state(root, asset_type=asset)


def clear_gap_state(
    data_dir: Path | str,
    *,
    asset_type: str | None = None,
    dates: list[str] | None = None,
) -> dict[str, Any]:
    """清理持久化的分钟缺口登记（可按资产与日期精确清理）。"""
    root = Path(data_dir)
    path = gap_state_path(root)
    assets = MINUTE_ASSETS if (asset_type is None or asset_type == "all") else (normalize_minute_asset(asset_type),)
    date_set = set(dates) if dates else None

    if not path.exists():
        return load_gap_state(root)

    with partition_writer(root, "state:minute_gaps", retry_s=0.1, attempts=10, on_busy="info"):
        state = _read_state_unlocked(root)
        for asset in assets:
            if date_set is None:
                state["assets"][asset]["dates"] = {}
            else:
                for d in date_set:
                    state["assets"][asset]["dates"].pop(d, None)
        state["updated_at"] = cn_now().isoformat(timespec="seconds")
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(state, ensure_ascii=False, indent=2))
    return load_gap_state(root)


def _expand_date_list(
    *,
    dates: list[str] | None,
    start_date: _date | None,
    end_date: _date | None,
) -> list[_date]:
    resolved: set[_date] = set()
    for raw in dates or []:
        resolved.add(_date.fromisoformat(str(raw)[:10]))
    if start_date is not None or end_date is not None:
        if start_date is None or end_date is None:
            raise ValueError("start_date 与 end_date 必须同时提供")
        if end_date < start_date:
            raise ValueError("end_date 不能早于 start_date")
        if (end_date - start_date).days > 90:
            raise ValueError("单次分钟缺口补拉范围不能超过 90 自然日")
        cur = start_date
        while cur <= end_date:
            if cur.weekday() < 5:
                resolved.add(cur)
            cur += timedelta(days=1)
    return sorted(resolved)


def repair_minute_gaps(
    repo,
    capset,
    *,
    asset_type: str = "stock",
    dates: list[str] | None = None,
    start_date: _date | None = None,
    end_date: _date | None = None,
    symbols: list[str] | None = None,
    now: datetime | None = None,
    sync_fn=None,
) -> dict[str, Any]:
    """按日期/范围与资产类型补拉分钟缺口，并幂等更新缺口状态与覆盖摘要。"""
    from app.services import kline_sync

    asset = normalize_minute_asset(asset_type)
    root = Path(repo.store.data_dir)
    minute_dir = minute_dir_for_asset(root, asset)
    now_dt = now or cn_now()

    target_dates = _expand_date_list(dates=dates, start_date=start_date, end_date=end_date)
    persisted = load_gap_state(root, asset_type=asset)["by_asset"][asset]
    persisted_by_day: dict[str, list[str]] = {}
    for item in persisted["gaps"]:
        persisted_by_day.setdefault(item["date"], []).append(item["symbol"])

    if not target_dates:
        target_dates = sorted(_date.fromisoformat(d) for d in persisted_by_day)

    if not target_dates:
        return {
            "status": "noop",
            "asset_type": asset,
            "repaired_dates": [],
            "rows_written": 0,
            "remaining_gaps": 0,
        }

    explicit_symbols = sorted(set(s for s in (symbols or []) if s))
    total_written = 0
    per_day_results: list[dict[str, Any]] = []
    remaining_total = 0

    for day in target_dates:
        day_iso = day.isoformat()
        day_symbols = explicit_symbols or sorted(set(persisted_by_day.get(day_iso, [])))
        if not day_symbols:
            # 兜底：若用户显式按日重拉且未指定标的，从同资产当日日线取活跃标的
            active = _daily_active_symbols(daily_dir_for(minute_dir), day_iso)
            day_symbols = sorted(active) if active else []
        if not day_symbols:
            per_day_results.append(
                {"date": day_iso, "symbols": 0, "rows_written": 0, "remaining_gaps": 0}
            )
            continue

        if sync_fn is not None:
            written = int(sync_fn(day_symbols, day, asset))
        else:
            written = int(
                kline_sync.sync_and_persist_minute(
                    day_symbols,
                    repo,
                    capset,
                    days=1,
                    force_full_days=True,
                    asset_type=asset,
                    start_date=day,
                    end_date=day,
                )
            )
        total_written += written
        remaining = count_remaining_gaps(minute_dir, day, day_symbols, now_dt)
        remaining_total += remaining
        per_day_results.append(
            {
                "date": day_iso,
                "symbols": len(day_symbols),
                "rows_written": written,
                "remaining_gaps": remaining,
            }
        )

    # 复扫本次涉及的日期并幂等回写持久化缺口状态：局部补拉透传 scoped_symbols，绝不误删同日其他标的缺口
    post_scan = scan_minute_gaps(
        minute_dir,
        today=now_dt.date(),
        now_hm=(now_dt.hour, now_dt.minute),
        symbols=explicit_symbols or None,
        dates=[d.isoformat() for d in target_dates],
        tracked=set(explicit_symbols) if explicit_symbols else None,
    )
    record_gap_scan(
        root,
        asset,
        post_scan,
        scanned_dates=[d.isoformat() for d in target_dates],
        scoped_symbols=set(explicit_symbols) if explicit_symbols else None,
    )

    return {
        "status": "ok",
        "asset_type": asset,
        "repaired_dates": [d.isoformat() for d in target_dates],
        "rows_written": total_written,
        "remaining_gaps": remaining_total,
        "details": per_day_results,
    }
