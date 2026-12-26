"""历史股本解析。

财务股本按公告日可用，历史缺失时回退 instruments 最新流通股本。
"""
from __future__ import annotations

import logging
from datetime import date
from pathlib import Path

import polars as pl

logger = logging.getLogger(__name__)
_warned_missing_announce_date = False


def _warn_missing_announce_date_once() -> None:
    """一次性告警：缺 announce_date 时历史股本会整体回退最新值。"""
    global _warned_missing_announce_date
    if _warned_missing_announce_date:
        return
    _warned_missing_announce_date = True
    logger.warning(
        "财务股本表缺少 announce_date 列：历史流通股本回退为最新值，"
        "可能影响历史换手率与 log_float_mv 因子"
    )


def load_share_history(data_dir: Path) -> pl.DataFrame:
    """读取本地财务股本表；未同步或损坏时返回空表。"""
    path = data_dir / "financials" / "shares" / "part.parquet"
    if not path.exists():
        return pl.DataFrame()
    try:
        shares = pl.read_parquet(path)
        if not {"symbol", "period_end", "float_shares"} <= set(shares.columns):
            return pl.DataFrame()
        return shares
    except Exception:
        return pl.DataFrame()


def apply_historical_float_shares(
    rows: pl.DataFrame,
    shares: pl.DataFrame | None,
    *,
    today: date,
) -> pl.DataFrame:
    """为行情行解析有效流通股本。

    当日保留 rows.float_shares；历史日期使用公告日不晚于交易日的最新股本，
    找不到历史记录时继续使用 rows.float_shares。
    """
    required = {"symbol", "date", "float_shares"}
    if (
        rows.is_empty()
        or not required <= set(rows.columns)
        or shares is None
        or shares.is_empty()
        or not {"symbol", "period_end", "float_shares"} <= set(shares.columns)
    ):
        return rows

    # 严格按公告日生效 (CONTRIBUTING §3.4): 缺失 announce_date 不可回退到 period_end，
    # 否则年报 12-31 会在次年 3-4 月公告前提前生效造成未来函数。
    # 有效日取 max(period_end, announce_date)，避免提前预披露导致的送转前股本跳变。
    if "announce_date" not in shares.columns:
        _warn_missing_announce_date_once()
        return rows
    from app.services.financial_versions import report_day

    period_date = report_day("period_end")
    announce_date = report_day("announce_date")
    available_date = (
        pl.when(announce_date.is_not_null())
        .then(pl.max_horizontal(period_date, announce_date))
        .otherwise(None)
    )

    history = (
        shares
        .select(
            pl.col("symbol").cast(pl.Utf8),
            available_date.alias("_share_available_date"),
            period_date.alias("_share_period_end"),
            pl.col("float_shares").cast(pl.Float64, strict=False).alias("_historical_float_shares"),
        )
        .filter(
            pl.col("symbol").is_not_null()
            & pl.col("_share_available_date").is_not_null()
            & pl.col("_share_period_end").is_not_null()
            & (pl.col("_historical_float_shares") > 0)
        )
        .sort(["symbol", "_share_available_date", "_share_period_end", "_historical_float_shares"])
        .filter(
            pl.col("_share_period_end")
            == pl.col("_share_period_end").max().over("symbol", "_share_available_date")
        )
        .filter(
            pl.col("_share_period_end")
            == pl.col("_share_period_end").cum_max().over("symbol")
        )
        .unique(maintain_order=True)
    )
    conflicts = history.filter(pl.struct("symbol", "_share_available_date").is_duplicated())
    if not conflicts.is_empty():
        grouped = (
            conflicts.group_by(["symbol", "_share_available_date", "_share_period_end"])
            .agg(pl.col("_historical_float_shares").sort().alias("values"))
            .sort(["symbol", "_share_available_date", "_share_period_end"])
        )
        samples = [
            f"{r['symbol']}@{r['_share_period_end']}(有效日 {r['_share_available_date']}): {r['values']}"
            for r in grouped.head(5).iter_rows(named=True)
        ]
        logger.warning(
            "财务股本表存在 %d 组同日同报告期多条不同流通股本记录（按确定性排序消歧保留最大值），示例: %s",
            grouped.height,
            "; ".join(samples),
        )
    history = (
        history
        .sort(["symbol", "_share_available_date", "_share_period_end", "_historical_float_shares"])
        .unique(subset=["symbol", "_share_available_date"], keep="last", maintain_order=True)
        .sort(["symbol", "_share_available_date"])
    )
    if history.is_empty():
        return rows

    resolved = (
        rows
        .with_row_index("_share_row_order")
        .with_columns(
            pl.col("symbol").cast(pl.Utf8),
            pl.col("date").cast(pl.Date, strict=False).alias("_share_trade_date"),
        )
        .sort(["symbol", "_share_trade_date"])
        .join_asof(
            history,
            left_on="_share_trade_date",
            right_on="_share_available_date",
            by="symbol",
            strategy="backward",
            check_sortedness=False,
        )
        .with_columns(
            pl.when(pl.col("_share_trade_date") == pl.lit(today))
            .then(pl.col("float_shares"))
            .otherwise(
                pl.coalesce("_historical_float_shares", "float_shares")
            )
            .alias("float_shares")
        )
        .sort("_share_row_order")
    )
    return resolved.drop(
        "_share_row_order",
        "_share_trade_date",
        "_share_available_date",
        "_share_period_end",
        "_historical_float_shares",
    )
