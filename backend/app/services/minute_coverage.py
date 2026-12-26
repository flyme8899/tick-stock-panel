"""分钟覆盖分资产体检与轻量清单摘要（热路径仅读小状态文件，零全量 Parquet 扫描）。

纯 MIT 净室实现：
- 为股票（`kline_minute`）与 ETF（`kline_etf_minute`）各自维护分区级轻量清单
  `date=YYYY-MM-DD/minute-coverage.json`；
- 清单校验签名 `[minute_stamp, daily_stamp, _MANIFEST_VERSION]`，任何分钟或对应日线
  分区更新后自动失效，绝不复用陈旧「完整」结论；
- `summary()` 与 `asset_coverage_summary()` 在热路径上仅执行 `os.stat` + 小 JSON 读取，
  绝不扫描全量分钟 Parquet。
"""
from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import polars as pl

from app.services.fs_utils import atomic_write_text
from app.services.minute_gaps import (
    FULL_DAY_BARS,
    MINUTE_ASSETS,
    _daily_active_symbols,
    _read_minute_activity,
    asset_type_for_minute_dir,
    daily_dir_for,
    minute_dir_for_asset,
    minute_groups,
)

logger = logging.getLogger(__name__)

# 清单版本：校验逻辑变更时递增，自动使旧版缓存失效
_MANIFEST_VERSION = 2
_MANIFEST_NAME = "minute-coverage.json"


def _manifest(part: Path) -> Path:
    return part.parent / _MANIFEST_NAME


def _stamp(path: Path) -> list[int] | None:
    try:
        st = path.stat()
        return [st.st_mtime_ns, st.st_size, st.st_ino]
    except FileNotFoundError:
        return None


def signature(part: Path) -> list[Any]:
    """返回分区覆盖清单的有效性签名：同时绑定分钟分区与同日同资产日线分区。"""
    daily = daily_dir_for(part.parent.parent) / part.parent.name / "part.parquet"
    return [_stamp(part), _stamp(daily), _MANIFEST_VERSION]


def inspect_day(
    part: Path,
    stamp: list[Any],
    frame: pl.DataFrame | None = None,
    *,
    checked: tuple[pl.DataFrame, set[str] | None] | None = None,
) -> dict[str, Any]:
    """核对单日分钟覆盖并原子落盘 `minute-coverage.json`。

    - 有活跃日线对照且全部活跃/观测标的覆盖满 240 根 -> `level = "full"`
    - 任一活跃或观测标的覆盖不足 240 根 -> `level = "partial"`
    - 缺失同日同资产日线对照或存在未核实标的 -> `level = "unknown"`
    """
    day = part.parent.name.removeprefix("date=")
    if frame is None:
        frame = _read_minute_activity(part, None)
    if checked is None:
        groups = minute_groups(frame, date.fromisoformat(day), FULL_DAY_BARS)
        active = _daily_active_symbols(daily_dir_for(part.parent.parent), day)
    else:
        groups, active = checked

    complete = (
        set(groups.filter(pl.col("covered") == FULL_DAY_BARS)["symbol"].to_list())
        if not groups.is_empty()
        else set()
    )
    symbols = sorted(groups["symbol"].to_list()) if not groups.is_empty() else []
    observed = (
        set(groups.filter(~pl.col("zero_activity"))["symbol"].to_list())
        if not groups.is_empty()
        else set()
    )
    unverified = observed - (active or set())
    if (observed | (active or set())) - complete:
        level = "partial"
    elif not active or unverified:
        level = "unknown"
    else:
        level = "full"

    result: dict[str, Any] = {
        "date": day,
        "rows": frame.height,
        "symbols": len(symbols),
        "complete_symbols": len(complete),
        "expected_symbols": len(active) if active else None,
        "unverified_symbols": len(unverified),
        "level": level,
    }
    if stamp[0] is not None and stamp == signature(part):
        try:
            atomic_write_text(
                _manifest(part),
                json.dumps({"stamp": stamp, "symbols": symbols, "result": result}, ensure_ascii=False),
            )
        except OSError:
            logger.warning("无法保存 %s 分钟覆盖摘要", day)
    else:
        result["level"] = "unknown"
    return result


def list_partition_days(folder: Path) -> list[str]:
    """仅列目录名提取有序交易日列表，不读任何 Parquet。"""
    if not folder.is_dir():
        return []
    days: list[str] = []
    for child in folder.iterdir():
        if child.is_dir() and child.name.startswith("date="):
            day_str = child.name.removeprefix("date=")
            try:
                date.fromisoformat(day_str)
            except ValueError:
                continue
            days.append(day_str)
    days.sort()
    return days


def summary(folder: Path, days: list[str] | None = None) -> dict[str, Any]:
    """热路径汇总：仅 stat + 读取轻量 `minute-coverage.json`，严禁扫描 Parquet。"""
    day_list = sorted(days) if days is not None else list_partition_days(folder)
    full: list[str] = []
    partial_dates: list[str] = []
    unknown_dates: list[str] = []
    rows = 0
    checked = 0
    symbols: set[str] = set()

    for day in day_list:
        part = folder / f"date={day}" / "part.parquet"
        manifest = _manifest(part)
        try:
            saved = json.loads(manifest.read_bytes())
            if not isinstance(saved, dict) or saved.get("stamp") != signature(part):
                unknown_dates.append(day)
                continue
            row = saved.get("result")
            if not isinstance(row, dict) or row.get("date") != day:
                unknown_dates.append(day)
                continue
            raw_rows = row.get("rows", 0)
            if isinstance(raw_rows, bool) or not isinstance(raw_rows, int) or raw_rows < 0:
                unknown_dates.append(day)
                continue
            raw_symbols = saved.get("symbols")
            if not isinstance(raw_symbols, list) or not all(
                isinstance(s, str) and s for s in raw_symbols
            ):
                unknown_dates.append(day)
                continue
            level = row.get("level")
            if level not in ("full", "partial", "unknown"):
                unknown_dates.append(day)
                continue
            # 全部字段校验通过后再合并汇总，避免半损坏 manifest 污染 symbols/rows
            symbols.update(raw_symbols)
            rows += raw_rows
            checked += 1
            if level == "full":
                full.append(day)
            elif level == "partial":
                partial_dates.append(day)
            else:
                unknown_dates.append(day)
        except (OSError, KeyError, ValueError, TypeError):
            unknown_dates.append(day)
            continue

    return {
        "asset_type": asset_type_for_minute_dir(folder),
        "rows": rows,
        "symbols_covered": len(symbols),
        "trading_days": len(day_list),
        "earliest_date": day_list[0] if day_list else None,
        "latest_date": day_list[-1] if day_list else None,
        "checked_days": checked,
        "full_days": len(full),
        "partial_days": len(partial_dates),
        "unknown_days": len(unknown_dates),
        "earliest_full": full[0] if full else None,
        "latest_full": full[-1] if full else None,
        "partial_dates": partial_dates,
        "unknown_dates": unknown_dates,
    }


def asset_coverage_summary(
    data_dir: Path | str,
    *,
    assets: tuple[str, ...] = MINUTE_ASSETS,
) -> dict[str, dict[str, Any]]:
    """按股票与 ETF 分别返回分钟覆盖摘要（热路径仅读轻量清单）。"""
    root = Path(data_dir)
    out: dict[str, dict[str, Any]] = {}
    for asset in assets:
        folder = minute_dir_for_asset(root, asset)
        out[asset] = summary(folder)
    return out


def refresh_partition_manifest(part: Path) -> dict[str, Any] | None:
    """对单个分钟分区刷新覆盖清单（仅在写盘后或显式体检时调用）。"""
    stamp = signature(part)
    if stamp[0] is None:
        return None
    return inspect_day(part, stamp)


@dataclass
class MinuteAudit:
    """分钟同步/回填的增量计数与逐日核实审计器。"""

    received: int = 0
    rejected: int = 0
    added: int = 0
    updated: int = 0
    symbols: set[str] = field(default_factory=set)
    parts: set[Path] = field(default_factory=set)
    folders: set[Path] = field(default_factory=set)

    def record(self, part: Path, incoming: pl.DataFrame, old: pl.DataFrame | None) -> None:
        self.parts.add(part)
        self.folders.add(part.parent.parent)
        self.received += incoming.height
        if incoming.is_empty():
            return
        self.symbols.update(incoming["symbol"].unique().to_list())
        keys = ["symbol", "datetime"]
        batch = incoming.unique(subset=keys, keep="last")
        if old is None or old.is_empty():
            self.added += batch.height
            return
        old_scoped = old.filter(pl.col("symbol").is_in(batch["symbol"].unique().implode()))
        if old_scoped.is_empty():
            self.added += batch.height
            return
        aligned = pl.concat([old_scoped, batch], how="diagonal_relaxed")
        before, after = aligned.head(old_scoped.height), aligned.slice(old_scoped.height)
        before = before.unique(subset=keys, keep="last")
        matched = after.join(before, on=keys, how="semi")
        self.added += after.height - matched.height
        self.updated += matched.join(before, on=after.columns, how="anti", nulls_equal=True).height

    def finish(
        self,
        universe: list[str],
        date_range: tuple[date, date] | None = None,
        on_check: Callable[[int, int], None] | None = None,
        trading_calendar: set[date] | None = None,
    ) -> dict[str, Any]:
        """在写锁外按交易日核实覆盖并产出分资产报告。"""
        parts = set(self.parts)
        calendar_unknown = False
        if date_range and self.folders:
            start, end = date_range
            calendar = trading_calendar
            if calendar is None:
                try:
                    from app.services.data_integrity import _trading_calendar

                    calendar = _trading_calendar()
                except Exception:  # noqa: BLE001
                    calendar = None
            for folder in self.folders:
                daily_dir = daily_dir_for(folder)
                if daily_dir.is_dir():
                    for daily in daily_dir.glob("date=*/part.parquet"):
                        day_str = daily.parent.name.removeprefix("date=")
                        if start.isoformat() <= day_str <= end.isoformat():
                            parts.add(folder / daily.parent.name / "part.parquet")
                if calendar is not None:
                    cur = start
                    while cur <= end:
                        if cur in calendar:
                            parts.add(folder / f"date={cur.isoformat()}" / "part.parquet")
                        cur += timedelta(days=1)
                else:
                    calendar_unknown = True

        days: list[dict[str, Any]] = []
        ordered_parts = sorted(parts)
        for index, part in enumerate(ordered_parts, 1):
            if on_check:
                on_check(index, len(ordered_parts))
            day = part.parent.name.removeprefix("date=")
            try:
                stamp = signature(part)
                row = (
                    inspect_day(part, stamp)
                    if stamp[0]
                    else {"date": day, "level": "missing", "rows": 0}
                )
            except (OSError, ValueError, pl.exceptions.PolarsError):
                logger.warning("无法核对 %s 的分钟覆盖", day)
                row = {"date": day, "level": "unknown"}
            days.append({"asset_type": asset_type_for_minute_dir(part.parent.parent), **row})

        returned = len(self.symbols.intersection(universe))
        partial = (
            self.rejected > 0
            or calendar_unknown
            or returned < len(universe)
            or not days
            or any(d.get("level") != "full" for d in days)
        )
        return {
            "minute_rows": self.added + self.updated,
            "minute_received": self.received,
            "minute_added": self.added,
            "minute_source_rows": self.received + self.rejected,
            "minute_rejected": self.rejected,
            "minute_updated": self.updated,
            "minute_skipped": max(0, self.received - self.added - self.updated),
            "symbols_covered": returned,
            "symbols_missing": max(0, len(universe) - returned),
            "minute_requested": len(universe),
            "distinct_days": len({d["date"] for d in days if d.get("rows")}),
            "coverage_by_day": days,
            "coverage_status": "partial" if partial else "full",
        }
