"""财务报表读端的 PIT（Point-in-Time）公告选版与版本冲突硬拦截。

原始 Parquet 保留同一报告期的全部公告版本；读端按截止日期 ``as_of`` 选择
截至当日最新合法公告版本，同报告期同公告日出现实质指标冲突时抛出
``ReportConflictError``，绝不按物理行序猜测覆盖。
"""
from __future__ import annotations

from collections.abc import Collection
from datetime import date, datetime
import math
from typing import Any

import polars as pl

from app.market_time import cn_today

_PERIOD_CANDIDATES = ("period_end", "report_date", "end_date", "date")
_ANNOUNCE_CANDIDATES = ("announce_date", "ann_date")
_INTERNAL_COLUMNS = frozenset({"_period", "_published", "versions_available"})
_ISO_DATE_PREFIX_RE = r"^\d{4}-\d{2}-\d{2}(?:$|\s|T)"
_COMPACT_DATE_PREFIX_RE = r"^\d{8}(?:$|\s|T|\.0+$)"


class ReportConflictError(ValueError):
    """同一报告期最新公告出现多条实质内容冲突的记录，禁止按行序猜测覆盖。"""


def report_day(column: str) -> pl.Expr:
    """将日期列统一解析为 ``pl.Date``（兼容 Date/Datetime/YYYY-MM-DD/YYYYMMDD、精确整数 Float64 如 20240420.0 及带时间戳字符串）。"""
    text = pl.col(column).cast(pl.String).str.strip_chars()
    iso_part = (
        pl.when(text.str.contains(_ISO_DATE_PREFIX_RE))
        .then(text.str.slice(0, 10))
        .otherwise(None)
        .str.to_date("%Y-%m-%d", strict=False)
    )
    compact_part = (
        pl.when(text.str.contains(_COMPACT_DATE_PREFIX_RE))
        .then(text.str.slice(0, 8))
        .otherwise(None)
        .str.to_date("%Y%m%d", strict=False)
    )
    return pl.coalesce(iso_part, compact_part)


def _normalize_cell(value: Any) -> Any:
    if isinstance(value, float):
        if math.isnan(value):
            return ("__nan__",)
        if value == 0.0:
            return 0.0
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return value


def _display_cell(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, float) and math.isnan(value):
        return "NaN"
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return repr(value)


def format_conflict_detail(
    conflict_rows: pl.DataFrame,
    *,
    ignore_columns: Collection[str] = (),
    max_fields: int = 8,
) -> str:
    """汇总同一版本键下存在实质差异的字段名与冲突值摘要。"""
    ignored = set(ignore_columns) | _INTERNAL_COLUMNS
    diffs: list[str] = []
    for col in conflict_rows.columns:
        if col in ignored:
            continue
        raw_values = conflict_rows[col].to_list()
        seen: list[Any] = []
        display: list[str] = []
        for raw in raw_values:
            norm = _normalize_cell(raw)
            if norm not in seen:
                seen.append(norm)
                display.append(_display_cell(raw))
        if len(seen) > 1:
            diffs.append(f"{col}=[{', '.join(display)}]")
            if len(diffs) >= max_fields:
                break
    return "; ".join(diffs) if diffs else "存在多条不完全一致记录"


def build_conflict_error(
    symbol: str,
    table: str,
    period: Any,
    announce: Any,
    conflict_rows: pl.DataFrame,
    *,
    ignore_columns: Collection[str] = (),
) -> ReportConflictError:
    """构造带标的、报告期、公告日与冲突字段摘要的 ``ReportConflictError``。"""
    period_text = period.isoformat() if isinstance(period, (date, datetime)) else str(period)
    announce_text = (
        announce.isoformat()
        if isinstance(announce, (date, datetime))
        else (str(announce) if announce is not None else "未知")
    )
    detail = format_conflict_detail(conflict_rows, ignore_columns=ignore_columns)
    return ReportConflictError(
        f"{symbol} {table} {period_text} (公告日 {announce_text}) 公告版本冲突，"
        f"冲突字段: {detail}，请核对原始财报"
    )


def select_reports(
    df: pl.DataFrame,
    symbol: str,
    table: str,
    periods: int | None = None,
    *,
    as_of: date | None = None,
) -> pl.DataFrame:
    """按 PIT 公告口径选择单只标的的报告期记录（按报告期升序）。

    - 严格按 ``cutoff = min(as_of, cn_today())`` 过滤，杜绝未来披露；
    - 存在公告日列时要求 ``announce_date <= cutoff``（缺失或非法公告日拒收）；
    - 无公告日列时：历史时点查询（``as_of is not None``）直接返回空表，绝不前视；
    - 完全一致的重复行允许幂等去重；
    - 同一报告期最新公告日出现实质指标冲突时抛出 ``ReportConflictError``。
    """
    if df.is_empty() or "symbol" not in df.columns:
        return df.clear()
    if periods is not None and periods <= 0:
        return df.clear()

    period_col = next((k for k in _PERIOD_CANDIDATES if k in df.columns), None)
    announce_col = next((k for k in _ANNOUNCE_CANDIDATES if k in df.columns), None)
    if not period_col:
        return df.clear()

    today = cn_today()
    cutoff = min(as_of, today) if as_of is not None else today

    rows = df.filter(pl.col("symbol") == symbol)
    if rows.is_empty():
        return df.clear()

    rows = rows.with_columns(report_day(period_col).alias("_period")).filter(
        pl.col("_period").is_not_null() & (pl.col("_period") <= cutoff)
    )
    if announce_col:
        rows = rows.with_columns(report_day(announce_col).alias("_published")).filter(
            pl.col("_published").is_not_null() & (pl.col("_published") <= cutoff)
        )
    elif as_of is not None:
        # 无公告日的旧表不能回推历史时点已公开，fail-closed 返回空表。
        return df.clear()
    else:
        rows = rows.with_columns(pl.lit(None, dtype=pl.Date).alias("_published"))

    if rows.is_empty():
        return df.clear()

    # 按规范化日期 + 全部业务列去重，避免同一公告仅因日期格式差异（如 YYYY-MM-DD vs YYYYMMDD）误报冲突。
    dedup_subset = [
        c for c in rows.columns if c not in {period_col, announce_col}
    ]
    rows = rows.unique(subset=dedup_subset, maintain_order=True)

    rows = rows.with_columns(pl.len().over("_period").alias("versions_available"))
    if announce_col:
        rows = rows.filter(pl.col("_published") == pl.col("_published").max().over("_period"))

    if periods is not None:
        latest_periods = rows["_period"].unique().sort().tail(periods)
        rows = rows.filter(pl.col("_period").is_in(latest_periods.implode()))

    rows = rows.sort("_period")
    conflicts = rows.filter(pl.col("_period").is_duplicated())
    if conflicts.height > 0:
        first_period = conflicts["_period"][0]
        first_rows = conflicts.filter(pl.col("_period") == first_period)
        first_announce = first_rows["_published"][0]
        ignore = {"symbol", period_col}
        if announce_col:
            ignore.add(announce_col)
        raise build_conflict_error(
            symbol,
            table,
            first_period,
            first_announce,
            first_rows,
            ignore_columns=ignore,
        )

    return rows.with_columns(
        pl.col("_published").cast(pl.String).alias("selected_announce_date"),
        (pl.col("versions_available") > 1).alias("restated"),
    ).drop("_period", "_published")
