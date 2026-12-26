"""财务因子: 基于本地财务快照的点时 (point-in-time) 无未来函数接入。

数据契约:
- 输入为 data/financials/metrics/part.parquet, 每行一份报告期指标;
- ``announce_date`` 是公告日。因子只在 **严格晚于公告日的交易日** 才有值
  (公告多在盘后发布, 保守取 T+1 生效), 此前保持 null;
- 保留同一报告期的各次公告版本。按当日已生效的最新报告期取整行，旧期重述不覆盖新期；
  同报告期同公告日出现实质指标冲突时抛出 ``ReportConflictError``；
- 无财务数据的标的/日期一律为 null, 绝不填 0 (填 0 会污染截面排名,
  例如资产负债率 0 会被当成最优杠杆)。下游 IC/分层/评分对 null 自动剔除。

性能:
- 财务表约数千行, join_asof 按 symbol 分组回填, 对百万行面板的代价是
  毫秒级; 矩阵路径每个因子只物化一张 float32 TxN 矩阵 (T~900, N~5500
  约 20MB), 且仅在策略/挖掘请求该因子时才构建。
"""
from __future__ import annotations

from datetime import date
import logging
from pathlib import Path
from types import MappingProxyType
from typing import Any

import numpy as np
import polars as pl

from app.services.financial_versions import (
    ReportConflictError,
    build_conflict_error,
    report_day,
)

logger = logging.getLogger(__name__)
_WARNED_RAW_CLOSE_FALLBACK: set[str] = set()


def _warn_raw_close_fallback_once(site: str, factors: list[str]) -> None:
    """同一入口缺 raw_close 列回退复权 close 时单次告警，避免刷屏且绝不静默。"""
    key = f"{site}:{','.join(sorted(factors))}"
    if key in _WARNED_RAW_CLOSE_FALLBACK:
        return
    _WARNED_RAW_CLOSE_FALLBACK.add(key)
    logger.warning(
        "%s 缺少 raw_close 列，估值因子 %s 回退使用前复权 close（除权日前历史估值可能受复权缩放影响）",
        site,
        ", ".join(sorted(factors)),
    )

# 财务因子名 -> (metrics 表列名, 是否需要除以原始收盘价)
# pb_latest / pe_latest (price_ratio=True) 统一使用交易所原始收盘价 raw_close
# 作为分子（无 raw_close 列时兼容回退 close），消除高分红/高送转前复权缩放失真。
FUNDAMENTAL_FACTORS: dict[str, dict[str, Any]] = {
    "pb_latest": {"column": "bps", "price_ratio": True},
    "roe_latest": {"column": "roe", "price_ratio": False},
    "gross_margin_latest": {"column": "gross_margin", "price_ratio": False},
    "net_margin_latest": {"column": "net_margin", "price_ratio": False},
    "revenue_yoy_latest": {"column": "revenue_yoy", "price_ratio": False},
    "net_income_yoy_latest": {"column": "net_income_yoy", "price_ratio": False},
    "debt_ratio_latest": {"column": "debt_to_asset_ratio", "price_ratio": False},
    "bps_latest": {"column": "bps", "price_ratio": False},
    # 下面几项的源列不是每份财务快照都有。缺列时因子为空，不能让整张快照加载失败。
    "eps_latest": {"columns": ("basic_eps", "eps", "eps_basic"), "price_ratio": False, "optional": True},
    "pe_latest": {"columns": ("basic_eps", "eps", "eps_basic"), "price_ratio": True, "optional": True},
    "roa_latest": {"column": "roa", "price_ratio": False, "optional": True},
    "ocf_to_revenue_latest": {
        "column": "operating_cash_to_revenue", "price_ratio": False, "optional": True,
    },
}

FUNDAMENTAL_FACTOR_NAMES = frozenset(FUNDAMENTAL_FACTORS)


def _source_columns(spec: dict[str, Any]) -> tuple[str, ...]:
    raw = spec.get("columns")
    if raw:
        return tuple(raw)
    return (spec["column"],)


def _required_metric_columns() -> set[str]:
    columns: set[str] = set()
    for spec in FUNDAMENTAL_FACTORS.values():
        if spec.get("optional"):
            continue
        columns.add(spec["column"])
    return columns


def _resolve_source_column(spec: dict[str, Any], columns: set[str]) -> str | None:
    for name in _source_columns(spec):
        if name in columns:
            return name
    return None


def load_fundamental_snapshot(
    data_dir: Path | None,
    *,
    as_of: date | None = None,
) -> pl.DataFrame | None:
    """读取财务指标快照; 文件缺失或无有效行时返回 None。

    返回列: symbol, announce_date (String), _announce (Date), 以及各因子对应的 metrics 列。
    同报告期同公告日出现实质指标冲突时抛出 ``ReportConflictError``。
    """
    if data_dir is None:
        return None
    path = data_dir / "financials" / "metrics" / "part.parquet"
    if not path.exists():
        return None
    try:
        frame = pl.read_parquet(path)
    except Exception as exc:
        logger.warning("读取财务指标快照失败: %s", exc)
        return None
    needed = {"symbol", "announce_date"} | _required_metric_columns()
    if not needed.issubset(frame.columns):
        logger.warning("财务指标快照缺少列: %s", sorted(needed - set(frame.columns)))
        return None
    optional = {
        column
        for spec in FUNDAMENTAL_FACTORS.values()
        if spec.get("optional")
        for column in _source_columns(spec)
        if column in frame.columns
    }
    period = "period_end" if "period_end" in frame.columns else "announce_date"
    selected_cols = sorted((needed | optional) - {"announce_date"})
    snapshot = (
        frame.select(
            *selected_cols,
            report_day("announce_date").alias("_announce"),
            report_day(period).alias("_period"),
        )
        .drop_nulls(["symbol", "_announce", "_period"])
        .filter(pl.col("_period") <= pl.col("_announce"))
    )
    if as_of is not None:
        snapshot = snapshot.filter(pl.col("_announce") <= as_of)
    snapshot = (
        snapshot
        .unique()
        .sort("symbol", "_announce", "_period")
        # 同日先选最新报告期。更早报告期的补发公告不能使已知的报告期倒退。
        .filter(pl.col("_period") == pl.col("_period").max().over("symbol", "_announce"))
        .filter(pl.col("_period") == pl.col("_period").cum_max().over("symbol"))
    )
    conflicts = snapshot.filter(pl.struct("symbol", "_announce").is_duplicated())
    if not conflicts.is_empty():
        first = conflicts.row(0, named=True)
        pair_rows = conflicts.filter(
            (pl.col("symbol") == first["symbol"]) & (pl.col("_announce") == first["_announce"])
        )
        raise build_conflict_error(
            str(first["symbol"]),
            "metrics",
            first["_period"],
            first["_announce"],
            pair_rows,
            ignore_columns={"symbol", "_announce", "_period"},
        )
    snapshot = snapshot.drop("_period").with_columns(
        pl.col("_announce").cast(pl.String).alias("announce_date")
    )
    if snapshot.is_empty():
        return None
    return snapshot


def attach_fundamental_factors(
    panel: pl.DataFrame,
    snapshot: pl.DataFrame | None,
    names: Any,
    *,
    allow_close_fallback: bool = True,
) -> pl.DataFrame:
    """把财务因子列按公告日门控地并入日频面板。

    - snapshot 为 None (本地无财务数据): 产出全 null 列, 保持面板形状,
      由上层决定是否报"无财务数据"错误;
    - 面板必须已按 (symbol, date) 排序 (存储与挖掘路径均满足)。
    """
    requested = [str(name) for name in names if str(name) in FUNDAMENTAL_FACTOR_NAMES]
    missing_columns = [name for name in requested if name not in panel.columns]
    if not missing_columns:
        return panel

    if snapshot is None:
        return panel.with_columns([
            pl.lit(None, dtype=pl.Float64).alias(name)
            for name in missing_columns
        ])

    resolved: list[tuple[str, str]] = []
    absent: list[str] = []
    for name in missing_columns:
        source = _resolve_source_column(FUNDAMENTAL_FACTORS[name], set(snapshot.columns))
        if source is None:
            absent.append(name)
        else:
            resolved.append((name, source))
    if absent:
        panel = panel.with_columns([
            pl.lit(None, dtype=pl.Float64).alias(name) for name in absent
        ])
    if not resolved:
        return panel
    columns = sorted({source for _, source in resolved})
    # asof 键取生效日 (公告日次日) 而非公告日: 直接用公告日回看会在换报告期的
    # 公告当日取到「尚未生效」的新一期并被门控置 null, 打断上一期的前向填充,
    # 与矩阵路径 (searchsorted side="right") 不一致。
    right = (
        snapshot.select(["symbol", "_announce", *columns])
        .with_columns(pl.col("_announce").dt.offset_by("1d").alias("_effective"))
        .sort(["symbol", "_effective"])
    )
    joined = panel.join_asof(
        right,
        left_on="date",
        right_on="_effective",
        by="symbol",
        strategy="backward",
        check_sortedness=False,  # 双侧均已按 (symbol, key) 排序, 免除逐组检查开销
    )
    announced = pl.col("_announce").is_not_null() & (pl.col("date") > pl.col("_announce"))
    has_raw_close = "raw_close" in panel.columns
    ratio_names = [name for name, _ in resolved if FUNDAMENTAL_FACTORS[name]["price_ratio"]]
    if has_raw_close:
        quote = pl.col("raw_close").cast(pl.Float64)
    elif allow_close_fallback:
        if ratio_names:
            _warn_raw_close_fallback_once("attach_fundamental_factors", ratio_names)
        quote = pl.col("close").cast(pl.Float64)
    else:
        quote = pl.lit(None, dtype=pl.Float64)
    expressions = []
    for name, source_name in resolved:
        spec = FUNDAMENTAL_FACTORS[name]
        source = pl.col(source_name).cast(pl.Float64)
        if spec["price_ratio"]:
            # 分子优先使用交易所原始收盘价 raw_close (无 raw_close 列时兼容回退 close);
            # 任一端缺失/非正/非有限一律置 null。
            value = (
                pl.when(
                    source.is_finite()
                    & (source > 0)
                    & quote.is_finite()
                    & (quote > 0)
                )
                .then(quote / source)
                .otherwise(None)
            )
        else:
            value = pl.when(source.is_finite()).then(source).otherwise(None)
        expressions.append(
            pl.when(announced).then(value).otherwise(None).alias(name)
        )
    return joined.with_columns(expressions).drop("_effective")


def build_fundamental_matrices(
    market: Any,
    snapshot: pl.DataFrame | None,
    names: Any,
    *,
    allow_close_fallback: bool = True,
) -> dict[str, np.ndarray]:
    """为 MarketDataMatrix 构建财务因子 TxN float32 字段。

    与 attach_fundamental_factors 同一口径: 公告日次一交易日起前向填充,
    无数据为 NaN。pb_latest / pe_latest 优先使用原始收盘价 raw_close，
    兼容没有原价列的历史输入。
    """
    requested = [str(name) for name in names if str(name) in FUNDAMENTAL_FACTOR_NAMES]
    if not requested:
        return {}

    shape = market.shape
    result: dict[str, np.ndarray] = {}
    if snapshot is None:
        for name in requested:
            result[name] = np.full(shape, np.nan, dtype=np.float32)
        return result

    asset_index = {symbol: index for index, symbol in enumerate(market.symbols)}
    labels = market.timestamp_labels
    label_dates = np.array([label[:10] for label in labels], dtype="datetime64[D]")

    resolved_names: dict[str, str] = {}
    for name in requested:
        source = _resolve_source_column(FUNDAMENTAL_FACTORS[name], set(snapshot.columns))
        if source is not None:
            resolved_names[name] = source
    raw_columns = {
        source: np.full(shape, np.nan, dtype=np.float32)
        for source in set(resolved_names.values())
    }
    announce_text = snapshot["announce_date"].cast(pl.String).str.slice(0, 10)
    for row_index, symbol in enumerate(snapshot["symbol"].to_list()):
        column_index = asset_index.get(symbol)
        if column_index is None:
            continue
        announce = announce_text[row_index]
        if announce is None:
            continue
        # 公告日之后 (严格大于) 的首个时间行索引
        start = int(np.searchsorted(label_dates, np.datetime64(announce, "D"), side="right"))
        if start >= shape[0]:
            continue
        for column, target in raw_columns.items():
            value = snapshot[column][row_index]
            numeric = float("nan") if value is None else float(value)
            # 新一期该指标为空时必须覆盖旧值为 NaN: 跳过写入会让同一行混用两期
            # 报告 (bps 取新期、roe 停在上一期), 与 polars 侧 join_asof 只认
            # 最新一期整行的口径不一致。
            target[start:, column_index] = numeric if np.isfinite(numeric) else np.nan

    has_real_raw_close = (
        "raw_close" in market.fields
        and not bool(getattr(market, "raw_close_synthesized", False))
    )
    ratio_names = [
        name
        for name in requested
        if FUNDAMENTAL_FACTORS[name]["price_ratio"] and name in resolved_names
    ]
    if has_real_raw_close:
        price_quote = market.fields["raw_close"]
    elif allow_close_fallback:
        if ratio_names:
            _warn_raw_close_fallback_once("build_fundamental_matrices", ratio_names)
        price_quote = market.fields.get("raw_close", market.close)
    else:
        price_quote = np.full(shape, np.nan, dtype=np.float32)

    for name in requested:
        spec = FUNDAMENTAL_FACTORS[name]
        source_name = resolved_names.get(name)
        if source_name is None:
            result[name] = np.full(shape, np.nan, dtype=np.float32)
            continue
        source = raw_columns[source_name]
        if spec["price_ratio"]:
            # 与 attach_fundamental_factors 同口径: 分子优先取交易所原始收盘价
            # raw_close，无 raw_close 字段时按 allow_close_fallback 决定是否回退 market.close；缺失/非正/非有限置 NaN。
            quote = price_quote
            valid = (
                np.isfinite(source)
                & (source > 0)
                & np.isfinite(quote)
                & (quote > 0)
            )
            matrix = np.full(shape, np.nan, dtype=np.float32)
            with np.errstate(divide="ignore", invalid="ignore"):
                np.divide(quote, source, out=matrix, where=valid)
            matrix[~np.isfinite(matrix)] = np.nan
        else:
            matrix = source
        result[name] = matrix
    return result


def attach_matrix_fundamental_fields(
    market: Any,
    data_dir: Path | None,
    names: Any,
    *,
    allow_close_fallback: bool = True,
) -> Any:
    """把财务因子作为 matrix fields 附加到 (frozen) MarketDataMatrix 副本。"""
    import dataclasses

    requested = [str(name) for name in names if str(name) in FUNDAMENTAL_FACTOR_NAMES]
    if not requested:
        return market
    snapshot = load_fundamental_snapshot(data_dir)
    extra = build_fundamental_matrices(
        market,
        snapshot,
        requested,
        allow_close_fallback=allow_close_fallback,
    )
    if not extra:
        return market
    merged = {**dict(market.fields), **extra}
    for array in extra.values():
        array.flags.writeable = False
    return dataclasses.replace(market, fields=MappingProxyType(merged))
