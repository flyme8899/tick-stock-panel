"""分钟K单日口径交叉校验 (盘后轻量复核 / 离线修复共用).

把某交易日分钟分区聚合为日级 OHLC + amount, 与 kline_daily 原始日K 比对,
输出四态分类:

- ``raw``: 分钟已是原始口径且与日K原始 OHLC/amount 一致;
- ``raw_missing_close_auction``: 未复权分钟数据缺失 15:00 收盘集合竞价 (或尾部
  少量 bar) 的物理包含形态: 经典形态为 OHL 与日K原始一致, 仅 close 偏离且
  amount 略低于日K (~1%) (如 688498.SH 2026-10-12); 推广形态为日线 high/low
  被 15:00 竞价刷新, 但分钟价格完全落在日线区间内 (minute_open≈daily_open、
  daily_low<=minute_low、minute_high<=daily_high、minute_close 在日线区间内、
  minute_amount<=daily_amount) 且当日 amount_ratio_median 落在 [0.94, 1.005];
  该形态已属 raw, 迁移必须跳过;
- ``qfq_as_of_cutoff``: 传入 adj_scale_map (scale_T = total_T / cum_D) 后,
  分钟 OHLC × scale_T 显著匹配日K原始且 amount 比 ≈ 1.0 (旧前复权分区);
- ``mixed_or_unknown``: 缺日K锚点/缺列/逐标的口径不一致, 无法归类 → 调用方
  fail-closed, 绝不改写分区、不创建全局 .raw_basis.

真实世界有界容错 (默认阈值可配置, 报告输出比率与样本代码清单):
- ``max_missing_daily_ratio`` (默认 0.01): 少数退市/非日K标的缺日K锚点不再否决
  整日, 超过阈值 (如早期稀疏日缺 50%) 仍严格判 ``mixed_or_unknown``;
- ``max_unknown_ratio`` (默认 0.005): 极少数脏因子离群标的 (如 1-3 只/日) 只要
  其余 >= 99.5% 有锚点标的一致落入同一口径且与另一口径清晰分离即允许, 真混尺
  (如两口径各占一半或 5% 异常) 继续严格判 ``mixed_or_unknown``。

09:30 零成交量占位 bar (open=prev_close) 容忍: open 主比对取首根有成交量
bar, 价格极值/收盘也只取有成交量 bar (全为 0 时回退全量); 同时在统计里保留
原始首根 open 与日K open 的差异计数 (first_open_mismatch_count)。
"""
from __future__ import annotations

import logging
import math
from datetime import date, datetime
from pathlib import Path

import polars as pl

logger = logging.getLogger(__name__)

PRICE_RTOL = 1e-3
AMOUNT_RTOL = 0.02
CLOSE_AUCTION_MIN_AMOUNT_RATIO = 0.90
_PRICE_FLOOR = 1e-4

# 真实世界有界容错默认阈值 (可由调用方覆盖并在报告输出比率/样本)
DEFAULT_MAX_MISSING_DAILY_RATIO = 0.01   # 缺日K锚点标的 <= 1%
DEFAULT_MAX_UNKNOWN_RATIO = 0.005        # 有锚点标的中离群口径 <= 0.5%
CLOSE_AUCTION_MIN_MEDIAN_AMOUNT_RATIO = 0.94
CLOSE_AUCTION_MAX_MEDIAN_AMOUNT_RATIO = 1.005
CONTAIN_MIN_AMOUNT_RATIO = 0.80          # 物理包含: 单标的分钟/日K成交额比下界
SAMPLE_LIMIT = 10

CLASS_RAW = "raw"
CLASS_RAW_MISSING_CLOSE_AUCTION = "raw_missing_close_auction"
CLASS_QFQ_AS_OF_CUTOFF = "qfq_as_of_cutoff"
CLASS_MIXED_OR_UNKNOWN = "mixed_or_unknown"

_MINUTE_COLS = ("symbol", "datetime", "open", "high", "low", "close", "volume", "amount")
_DAILY_COLS = ("symbol", "open", "high", "low", "close", "amount")


def _as_day(value) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _close_expr(a: pl.Expr, b: pl.Expr) -> pl.Expr:
    max_abs = pl.max_horizontal(a.abs(), b.abs())
    tol = pl.max_horizontal(pl.lit(_PRICE_FLOOR), max_abs * PRICE_RTOL)
    return (a - b).abs() <= tol


def _tol_expr(a: pl.Expr, b: pl.Expr) -> pl.Expr:
    return pl.max_horizontal(
        pl.lit(_PRICE_FLOOR),
        pl.max_horizontal(a.abs(), b.abs()) * PRICE_RTOL,
    )


def _contain_ge(a: pl.Expr, b: pl.Expr) -> pl.Expr:
    """a >= b - tol (分钟低点不跌破日K低点)。"""
    return (a - b) >= -_tol_expr(a, b)


def _contain_le(a: pl.Expr, b: pl.Expr) -> pl.Expr:
    """a <= b + tol (分钟高点不超出日K高点)。"""
    return (a - b) <= _tol_expr(a, b)


def _empty_result(trade_date: str, reason: str | None, *, symbols: int = 0) -> dict:
    ratio = 1.0 if symbols else 0.0
    return {
        "trade_date": trade_date,
        "classification": CLASS_MIXED_OR_UNKNOWN,
        "symbols": symbols,
        "matched_raw": 0,
        "matched_raw_missing_close_auction": 0,
        "matched_qfq": 0,
        "unknown": symbols,
        "unknown_anchored": symbols,
        "missing_daily": symbols,
        "daily_only": 0,
        "suspended_zero_vol_count": 0,
        "missing_daily_ratio": ratio,
        "unknown_ratio": ratio,
        "missing_daily_sample": [],
        "unknown_sample": [],
        "physical_containment": 0,
        "raw_family": 0,
        "scaled_only": 0,
        "raw_only": 0,
        "first_open_mismatch_count": 0,
        "placeholder_open_tolerated": 0,
        "close_mismatch": 0,
        "ohl_mismatch": 0,
        "amount_ratio_median": None,
        "reason": reason,
    }


def _aggregate_minute(minute_df: pl.DataFrame, trade_date: date) -> pl.DataFrame | None:
    if minute_df is None or minute_df.is_empty():
        return None
    missing = [c for c in ("symbol", "open", "high", "low", "close", "amount") if c not in minute_df.columns]
    if missing:
        return None
    df = minute_df
    if "datetime" in df.columns:
        try:
            dtype = df.schema["datetime"]
            day_expr = pl.col("datetime") if dtype == pl.Date else pl.col("datetime").dt.date()
            df = df.filter(day_expr == trade_date)
        except Exception:  # noqa: BLE001 — 日期过滤仅收敛范围, 失败按整帧处理
            pass
        if df.is_empty():
            return df
        sort_cols = [c for c in ("symbol", "datetime") if c in df.columns]
        if sort_cols:
            df = df.sort(sort_cols)
    has_volume = "volume" in df.columns

    def _filtered(col: str, agg_name: str) -> pl.Expr:
        base = pl.col(col)
        if has_volume:
            base = base.filter(pl.col("volume") > 0)
        expr = getattr(base, agg_name)()
        return expr

    agg = df.group_by("symbol", maintain_order=True).agg(
        pl.col("open").first().alias("first_open"),
        _filtered("open", "first").alias("_open_traded"),
        _filtered("high", "max").alias("_high_traded"),
        _filtered("low", "min").alias("_low_traded"),
        _filtered("close", "last").alias("_close_traded"),
        pl.col("high").max().alias("_high_all"),
        pl.col("low").min().alias("_low_all"),
        pl.col("close").last().alias("_close_all"),
        pl.col("amount").cast(pl.Float64, strict=False).sum().alias("amount"),
    )
    return agg.with_columns(
        pl.coalesce([pl.col("_open_traded"), pl.col("first_open")]).alias("open"),
        pl.coalesce([pl.col("_high_traded"), pl.col("_high_all")]).alias("high"),
        pl.coalesce([pl.col("_low_traded"), pl.col("_low_all")]).alias("low"),
        pl.coalesce([pl.col("_close_traded"), pl.col("_close_all")]).alias("close"),
    ).drop(["_open_traded", "_high_traded", "_low_traded", "_close_traded", "_high_all", "_low_all", "_close_all"])


def _prepare_daily(daily_df: pl.DataFrame, trade_date: date) -> tuple[pl.DataFrame | None, int]:
    """返回 (按 symbol 去重后的日K原始帧, daily_only 之外的原始行数说明)。"""
    if daily_df is None or daily_df.is_empty():
        return None, 0
    missing = [c for c in _DAILY_COLS if c not in daily_df.columns]
    if missing:
        return None, 0
    df = daily_df
    date_col = "date" if "date" in df.columns else ("trade_date" if "trade_date" in df.columns else None)
    if date_col is not None:
        try:
            dtype = df.schema[date_col]
            if dtype == pl.Date:
                day_expr = pl.col(date_col) == trade_date
            elif dtype in (pl.Datetime,):
                day_expr = pl.col(date_col).dt.date() == trade_date
            else:
                day_expr = pl.col(date_col).cast(pl.Utf8).str.slice(0, 10) == trade_date.isoformat()
            df = df.filter(day_expr)
        except Exception:  # noqa: BLE001
            pass
        if df.is_empty():
            return pl.DataFrame(), 0
    cols = ["symbol", "open", "high", "low", "close", "amount"]
    value_cols = list(cols[1:])
    if "volume" in df.columns:
        value_cols.append("volume")
    out = df.select([
        pl.col("symbol").cast(pl.Utf8),
        *[pl.col(c).cast(pl.Float64, strict=False) for c in value_cols],
    ]).group_by("symbol", maintain_order=True).agg([
        pl.col(c).last() for c in value_cols
    ])
    return out, out.height


def _validate_ratio_threshold(name: str, value, *, upper_inclusive: bool) -> float:
    """校验比例阈值: 有限且落在 [0, 1] (upper_inclusive) / [0, 1) 内。"""
    try:
        v = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须为有限数: {value!r}") from exc
    upper_ok = v <= 1.0 if upper_inclusive else v < 1.0
    if not (math.isfinite(v) and v >= 0.0 and upper_ok):
        bound = "[0, 1]" if upper_inclusive else "[0, 1)"
        raise ValueError(f"{name} 必须在 {bound} 内且有限: {value!r}")
    return v


def audit_minute_day_vs_daily(
    minute_df: pl.DataFrame,
    daily_df: pl.DataFrame,
    trade_date,
    *,
    adj_scale_map: dict[str, float] | None = None,
    max_missing_daily_ratio: float = DEFAULT_MAX_MISSING_DAILY_RATIO,
    max_unknown_ratio: float = DEFAULT_MAX_UNKNOWN_RATIO,
) -> dict:
    """单日分钟口径 vs 日K原始锚点交叉校验, 返回分类与统计。

    ``max_missing_daily_ratio`` ([0, 1]) / ``max_unknown_ratio`` ([0, 1)) 为有界
    容错阈值: 缺日K锚点标的占比与有锚点标的中未知口径占比超过阈值时 fail-closed
    判 mixed_or_unknown; 非法/非有限值直接抛出 ValueError。
    """
    max_missing_daily_ratio = _validate_ratio_threshold(
        "max_missing_daily_ratio", max_missing_daily_ratio, upper_inclusive=True,
    )
    max_unknown_ratio = _validate_ratio_threshold(
        "max_unknown_ratio", max_unknown_ratio, upper_inclusive=False,
    )
    day = _as_day(trade_date)
    day_s = day.isoformat()
    agg = _aggregate_minute(minute_df, day)
    if agg is None or agg.is_empty():
        return _empty_result(day_s, "empty_minute")

    daily, _ = _prepare_daily(daily_df, day)
    if daily is None or daily.is_empty():
        return _empty_result(day_s, "missing_daily_anchor", symbols=agg.height)

    daily_exprs = [
        pl.col("symbol"),
        pl.col("open").alias("d_open"),
        pl.col("high").alias("d_high"),
        pl.col("low").alias("d_low"),
        pl.col("close").alias("d_close"),
        pl.col("amount").alias("d_amount"),
        pl.lit(None, dtype=pl.Float64).alias("d_volume"),
    ]
    if "volume" in daily.columns:
        daily_exprs[-1] = pl.col("volume").cast(pl.Float64, strict=False).alias("d_volume")
    d = daily.select(daily_exprs)
    # daily_only 用 symbol 集合差 (d.height - 分钟去重数 在符号错位时会低估)
    daily_only = len(set(daily["symbol"].to_list()) - set(agg["symbol"].to_list()))
    joined = agg.join(d, on="symbol", how="left")
    n = joined.height
    if adj_scale_map is not None:
        scales = [float(adj_scale_map.get(sym, 1.0)) for sym in joined["symbol"].to_list()]
        joined = joined.with_columns(pl.Series("_scale", scales, dtype=pl.Float64))
    else:
        joined = joined.with_columns(pl.lit(None, dtype=pl.Float64).alias("_scale"))

    daily_present = (
        pl.col("d_open").is_not_null()
        & pl.col("d_high").is_not_null()
        & pl.col("d_low").is_not_null()
        & pl.col("d_close").is_not_null()
        & pl.col("d_amount").is_not_null()
    )
    # 停牌/全天零成交: 日K 行存在但 amount==0 (或 volume==0), 且分钟聚合 amount==0。
    # 这类标的不存在口径矛盾, 从比对分母排除并单独计数, 不判 missing_daily。
    suspended_zero_vol = (
        daily_present
        & (
            (pl.col("d_amount") == 0)
            | (pl.col("d_volume").fill_null(1.0) == 0)
        )
        & (pl.col("amount").fill_null(0.0) == 0)
    ).fill_null(False)
    has_daily = (daily_present & (pl.col("d_amount") > 0)).fill_null(False)
    missing_daily_flag = (~has_daily & ~suspended_zero_vol).fill_null(False)
    ratio = pl.when(has_daily).then(pl.col("amount") / pl.col("d_amount")).otherwise(None)
    raw_open_ok = _close_expr(pl.col("open"), pl.col("d_open"))
    raw_high_ok = _close_expr(pl.col("high"), pl.col("d_high"))
    raw_low_ok = _close_expr(pl.col("low"), pl.col("d_low"))
    raw_close_ok = _close_expr(pl.col("close"), pl.col("d_close"))
    raw_ohl_ok = raw_open_ok & raw_high_ok & raw_low_ok
    raw_amount_ok = ratio.is_not_null() & ((ratio - 1.0).abs() <= AMOUNT_RTOL)
    raw_ok = has_daily & raw_ohl_ok & raw_close_ok & raw_amount_ok
    close_auction_missing = (
        has_daily
        & raw_ohl_ok
        & ~raw_close_ok
        & ratio.is_not_null()
        & (ratio >= CLOSE_AUCTION_MIN_AMOUNT_RATIO)
        & (ratio < 1.0 - 1e-4)
    )
    # 物理包含不变式: 未复权分钟数据仅缺 15:00 收盘竞价 (或尾部少量 bar) 时,
    # 日线 high/low 可能被竞价刷新, 但分钟价格必须完全落在日线区间内、单标的成交额
    # 比落在 [CONTAIN_MIN_AMOUNT_RATIO, 1+AMOUNT_RTOL] (分钟是全日交易的子集,
    # 低于下界视为严重残缺不放行; 日级中位成交额比另由收盘竞价区间判定), 且 open
    # 与日K原始开盘一致 (09:30 零量占位 bar 已由 open 口径容忍)。该不变式校验的
    # 是价格物理包含 + 单标的/中位成交额比口径, 不检验 bar 数或末根 bar 时间。
    # 仅对未匹配 raw / 经典缺竞价形态的标的判定。
    contain_open = raw_open_ok
    contain_low = _contain_ge(pl.col("low"), pl.col("d_low"))
    contain_high = _contain_le(pl.col("high"), pl.col("d_high"))
    contain_close = (
        _contain_ge(pl.col("close"), pl.col("d_low"))
        & _contain_le(pl.col("close"), pl.col("d_high"))
    )
    contain_amount = (
        ratio.is_not_null()
        & (ratio >= CONTAIN_MIN_AMOUNT_RATIO)
        & (ratio <= 1.0 + AMOUNT_RTOL)
    )
    physical_containment = (
        has_daily
        & ~raw_ok
        & ~close_auction_missing
        & contain_open
        & contain_low
        & contain_high
        & contain_close
        & contain_amount
    ).fill_null(False)
    raw_family = (raw_ok | close_auction_missing | physical_containment).fill_null(False)

    if adj_scale_map is not None:
        scale = pl.col("_scale").fill_null(1.0)
        scaled_open_ok = _close_expr(pl.col("open") * scale, pl.col("d_open"))
        scaled_high_ok = _close_expr(pl.col("high") * scale, pl.col("d_high"))
        scaled_low_ok = _close_expr(pl.col("low") * scale, pl.col("d_low"))
        scaled_close_ok = _close_expr(pl.col("close") * scale, pl.col("d_close"))
        scaled_amount_ok = ratio.is_not_null() & ((ratio - 1.0).abs() <= AMOUNT_RTOL)
        scaled_ok = (
            has_daily
            & scaled_open_ok
            & scaled_high_ok
            & scaled_low_ok
            & scaled_close_ok
            & scaled_amount_ok
        ).fill_null(False)
    else:
        scaled_ok = pl.lit(False)

    unknown_flag = (has_daily & ~raw_family & ~scaled_ok).fill_null(False)
    scaled_only_flag = (scaled_ok & ~raw_family).fill_null(False)
    raw_only_flag = (raw_family & ~scaled_ok).fill_null(False)

    first_open_mismatch = has_daily & ~_close_expr(pl.col("first_open"), pl.col("d_open"))
    placeholder_tolerated = first_open_mismatch & _close_expr(pl.col("open"), pl.col("d_open"))
    close_mismatch = has_daily & ~raw_close_ok
    ohl_mismatch = has_daily & ~raw_ohl_ok

    flags = {
        "missing_daily": missing_daily_flag.sum(),
        "suspended": suspended_zero_vol.sum(),
        "raw": raw_ok.sum(),
        "auction": close_auction_missing.sum(),
        "physical_containment": physical_containment.sum(),
        "raw_family": raw_family.sum(),
        "qfq": (has_daily & ~raw_family & scaled_ok).sum(),
        "scaled_ok": (has_daily & scaled_ok).sum(),
        "unknown": unknown_flag.sum(),
        "scaled_only": scaled_only_flag.sum(),
        "raw_only": raw_only_flag.sum(),
        "placeholder": placeholder_tolerated.sum(),
        "first_open_mismatch": first_open_mismatch.sum(),
        "close_mismatch": close_mismatch.sum(),
        "ohl_mismatch": ohl_mismatch.sum(),
    }
    row = joined.select([
        flags["missing_daily"].cast(pl.Int64).alias("missing_daily"),
        flags["suspended"].cast(pl.Int64).alias("suspended"),
        flags["raw"].cast(pl.Int64).alias("raw"),
        flags["auction"].cast(pl.Int64).alias("auction"),
        flags["physical_containment"].cast(pl.Int64).alias("physical_containment"),
        flags["raw_family"].cast(pl.Int64).alias("raw_family"),
        flags["qfq"].cast(pl.Int64).alias("qfq"),
        flags["scaled_ok"].cast(pl.Int64).alias("scaled_ok"),
        flags["unknown"].cast(pl.Int64).alias("unknown"),
        flags["scaled_only"].cast(pl.Int64).alias("scaled_only"),
        flags["raw_only"].cast(pl.Int64).alias("raw_only"),
        flags["placeholder"].cast(pl.Int64).alias("placeholder"),
        flags["first_open_mismatch"].cast(pl.Int64).alias("first_open_mismatch"),
        flags["close_mismatch"].cast(pl.Int64).alias("close_mismatch"),
        flags["ohl_mismatch"].cast(pl.Int64).alias("ohl_mismatch"),
    ]).row(0, named=True)
    median_ratio = joined.select(ratio.median().alias("_r"))["_r"][0]

    missing_count = int(row["missing_daily"])
    suspended_count = int(row["suspended"])
    evaluated = n - suspended_count
    anchored_eval = evaluated - missing_count
    missing_ratio = (missing_count / n) if n else 0.0
    unknown_count = int(row["unknown"])
    unknown_ratio = (unknown_count / anchored_eval) if anchored_eval > 0 else 1.0
    raw_family_cov = (row["raw_family"] / anchored_eval) if anchored_eval > 0 else 0.0
    scaled_cov = (row["scaled_ok"] / anchored_eval) if anchored_eval > 0 else 0.0
    scaled_only_ratio = (row["scaled_only"] / anchored_eval) if anchored_eval > 0 else 0.0
    raw_only_ratio = (row["raw_only"] / anchored_eval) if anchored_eval > 0 else 0.0
    auction_like = int(row["auction"]) + int(row["physical_containment"])

    classification = CLASS_MIXED_OR_UNKNOWN
    reason: str | None = None
    if missing_count > 0 and (
        missing_ratio > max_missing_daily_ratio or anchored_eval <= 0
    ):
        reason = "missing_daily_anchor"
    elif anchored_eval <= 0:
        # 全部停牌/零成交: 无口径矛盾
        classification = CLASS_RAW
    else:
        raw_accept = (
            int(row["raw_family"]) > 0
            and raw_family_cov >= 1.0 - max_unknown_ratio
            and scaled_only_ratio <= max_unknown_ratio
        )
        qfq_accept = (
            adj_scale_map is not None
            and int(row["scaled_ok"]) > 0
            and scaled_cov >= 1.0 - max_unknown_ratio
            and raw_only_ratio <= max_unknown_ratio
        )
        if raw_accept and qfq_accept:
            pick_raw: bool | None = raw_family_cov >= scaled_cov
        elif raw_accept:
            pick_raw = True
        elif qfq_accept:
            pick_raw = False
        else:
            pick_raw = None
        if pick_raw is True:
            if auction_like == 0:
                classification = CLASS_RAW
            elif (
                median_ratio is None
                or not (
                    CLOSE_AUCTION_MIN_MEDIAN_AMOUNT_RATIO
                    <= float(median_ratio)
                    <= CLOSE_AUCTION_MAX_MEDIAN_AMOUNT_RATIO
                )
            ):
                reason = "amount_ratio_out_of_range"
            else:
                classification = CLASS_RAW_MISSING_CLOSE_AUCTION
        elif pick_raw is False:
            classification = CLASS_QFQ_AS_OF_CUTOFF
        else:
            reason = "symbol_caliber_mismatch"

    missing_sample = (
        joined.filter(missing_daily_flag).select("symbol")
        .sort("symbol").head(SAMPLE_LIMIT)["symbol"].to_list()
        if missing_count > 0 else []
    )
    unknown_sample = (
        joined.filter(unknown_flag).select("symbol")
        .sort("symbol").head(SAMPLE_LIMIT)["symbol"].to_list()
        if unknown_count > 0 else []
    )

    return {
        "trade_date": day_s,
        "classification": classification,
        "symbols": n,
        "matched_raw": int(row["raw"]),
        "matched_raw_missing_close_auction": int(row["auction"]),
        "matched_qfq": int(row["qfq"]),
        "unknown": unknown_count + missing_count,
        "unknown_anchored": unknown_count,
        "missing_daily": missing_count,
        "daily_only": int(daily_only),
        "suspended_zero_vol_count": suspended_count,
        "missing_daily_ratio": float(missing_ratio),
        "unknown_ratio": float(unknown_ratio),
        "missing_daily_sample": missing_sample,
        "unknown_sample": unknown_sample,
        "physical_containment": int(row["physical_containment"]),
        "raw_family": int(row["raw_family"]),
        "scaled_only": int(row["scaled_only"]),
        "raw_only": int(row["raw_only"]),
        "first_open_mismatch_count": int(row["first_open_mismatch"]),
        "placeholder_open_tolerated": int(row["placeholder"]),
        "close_mismatch": int(row["close_mismatch"]),
        "ohl_mismatch": int(row["ohl_mismatch"]),
        "amount_ratio_median": None if median_ratio is None else float(median_ratio),
        "reason": reason,
    }


def build_scale_map_from_factors(
    factors_df: pl.DataFrame,
    trade_day,
    cutoff=None,
) -> dict[str, float]:
    """按因子表构建 (symbol -> scale_T = total_T / cum_D)。"""
    if factors_df is None or factors_df.is_empty():
        return {}
    missing = [c for c in ("symbol", "trade_date", "ex_factor") if c not in factors_df.columns]
    if missing:
        return {}
    day = _as_day(trade_day)
    cutoff_day = _as_day(cutoff) if cutoff is not None else None
    df = factors_df.select([
        pl.col("symbol").cast(pl.Utf8),
        pl.col("trade_date").cast(pl.Date, strict=False),
        pl.col("ex_factor").cast(pl.Float64, strict=False),
    ]).drop_nulls().unique(
        subset=["symbol", "trade_date"], keep="last",
    ).sort(["symbol", "trade_date"])
    events: dict[str, list[tuple[date, float]]] = {}
    for symbol, d, factor in df.iter_rows():
        if d is None or factor is None or not (factor > 0):
            continue
        events.setdefault(str(symbol), []).append((d, float(factor)))
    out: dict[str, float] = {}
    for symbol, items in events.items():
        cum_d = 1.0
        total_t = 1.0
        for d, factor in items:
            if d <= day:
                cum_d *= factor
            if cutoff_day is None or d <= cutoff_day:
                total_t *= factor
        if cum_d <= 0 or total_t <= 0:
            continue
        out[symbol] = total_t / cum_d
    return out


def load_day_scale_map(
    data_dir: Path | str,
    trade_day,
    *,
    asset_type: str = "stock",
    cutoff=None,
) -> dict[str, float]:
    table_dir = Path(data_dir) / ("adj_factor_etf" if asset_type == "etf" else "adj_factor")
    files = sorted(table_dir.glob("*.parquet")) if table_dir.exists() else []
    if not files:
        return {}
    try:
        factors = pl.read_parquet([str(f) for f in files])
    except Exception as e:  # noqa: BLE001 — 缺因子表时不缩放
        logger.warning("分钟口径校验读取因子表失败 %s: %s", table_dir, e)
        return {}
    return build_scale_map_from_factors(factors, trade_day, cutoff=cutoff)


def _read_minute_columns(path: Path) -> pl.DataFrame:
    try:
        schema = pl.read_parquet_schema(path)
        cols = [c for c in _MINUTE_COLS if c in schema]
        return pl.read_parquet(path, columns=cols)
    except Exception:  # noqa: BLE001 — 少数旧分区列集不同, 回退整帧读取
        return pl.read_parquet(path)


def audit_day_and_update_sidecar(
    data_dir: Path | str,
    trade_date,
    *,
    asset_type: str = "stock",
    minute_root: Path | str | None = None,
    daily_root: Path | str | None = None,
    adj_file: Path | str | None = None,
    cutoff=None,
) -> dict | None:
    """盘后单日轻量复核: 分钟分区存在时比对当日日K并更新 sidecar caliber_ok/note.

    只读该 1 天分区; 缺少日K锚点/读取失败时跳过 (不污染既有 sidecar), 绝不抛给
    调用方阻断盘后主流程 (调用方仍应自行 try/except)。
    """
    from app.services import minute_adjust

    day = _as_day(trade_date)
    root = (
        Path(minute_root)
        if minute_root is not None
        else Path(data_dir) / ("kline_etf_minute" if asset_type == "etf" else "kline_minute")
    )
    part = root / f"date={day.isoformat()}" / "part.parquet"
    if not part.exists():
        return None
    d_root = (
        Path(daily_root)
        if daily_root is not None
        else Path(data_dir) / ("kline_etf_daily" if asset_type == "etf" else "kline_daily")
    )
    d_part = d_root / f"date={day.isoformat()}" / "part.parquet"
    if not d_part.exists():
        logger.warning("分钟口径复核跳过 %s: 缺少日K分区 %s", day, d_part)
        return None
    try:
        minute_df = _read_minute_columns(part)
        daily_df = pl.read_parquet(d_part)
    except Exception as e:  # noqa: BLE001
        logger.warning("分钟口径复核读取失败 %s: %s", day, e)
        return None

    if adj_file is not None:
        try:
            files = (
                sorted(Path(adj_file).glob("*.parquet"))
                if Path(adj_file).is_dir()
                else [Path(adj_file)]
            )
            factors = pl.read_parquet([str(f) for f in files]) if files else pl.DataFrame()
            scales = build_scale_map_from_factors(factors, day, cutoff=cutoff)
        except Exception as e:  # noqa: BLE001
            logger.warning("分钟口径复核读取 --adj 文件失败: %s", e)
            scales = {}
    else:
        scales = load_day_scale_map(data_dir, day, asset_type=asset_type, cutoff=cutoff)
    result = audit_minute_day_vs_daily(minute_df, daily_df, day, adj_scale_map=scales or {})
    classification = result["classification"]
    existing = minute_adjust.read_day_basis(data_dir, day, minute_root=root)
    if classification in (CLASS_RAW, CLASS_RAW_MISSING_CLOSE_AUCTION):
        basis = "raw"
    elif classification == CLASS_QFQ_AS_OF_CUTOFF:
        basis = "qfq_as_of_cutoff"
    else:
        prev = existing.get("basis") if isinstance(existing, dict) else None
        basis = prev if prev in ("raw", "qfq_as_of_cutoff", "unknown") else "unknown"
    note = classification + (f": {result['reason']}" if result.get("reason") else "")
    source = existing.get("source") if isinstance(existing, dict) and existing.get("source") else "daily_audit"
    try:
        minute_adjust.write_day_basis(
            data_dir,
            day,
            basis=basis,
            source=source,
            row_count=int(minute_df.height),
            caliber_ok=classification != CLASS_MIXED_OR_UNKNOWN,
            caliber_note=note,
            minute_root=root,
        )
    except Exception as e:  # noqa: BLE001 — 复核结果落盘失败不影响主流程
        logger.warning("分钟口径 sidecar 写入失败 %s: %s", day, e)
    return result
