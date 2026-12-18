"""选股和热门事件用的资金因子。

``ff_main_net_5d`` 是最近 5 个已落盘交易日的主力净流入合计（元）。不足 5 日为
null，不用 0 填。按交易日对齐，不用未来日期。

``ff_sector_net_inflow_rank`` 是行业净流入排名（1 为净流入最大）。行业归属用
扩展表「所属同花顺行业」的**二级**名称，对不上就是 null。这个排名只贴在单日帧上：
行业归属是最新快照，贴进历史多日帧会把今天的行业当成过去的行业。

扩展表里的行业是「一级-二级-三级」三级串（如 ``银行-银行-股份制银行``），
而资金榜（``stock_fund_flow_industry``）的 ``name`` 用的是**二级**名（``银行``）。
取末段（三级）会和榜名全等匹配失败，实测 90 个榜名一个都对不上 —— 必须取二级。
"""
from __future__ import annotations

from pathlib import Path

import polars as pl

from app.factors.registry import FactorSpec, get_factor, register_factor, unregister_factor
from app.fund_flow import store
from app.fund_flow.normalize import code6

_STOCK_ONLY = frozenset({"stock"})
_TAG = "fund_flow"


def _flow_spec(fid: str, label: str, formula: str, warmup: int) -> FactorSpec:
    return FactorSpec(
        id=fid,
        label=label,
        group="资金",
        formula_text=formula,
        kind="base",
        unit="currency",
        warmup_bars=warmup,
        scale_free=False,
        asset_types=_STOCK_ONLY,
        tags=(_TAG,),
    )


SPECS: tuple[FactorSpec, ...] = (
    _flow_spec("ff_main_net", "主力净流入", "当日主力净流入（元）。当日无账单时为空", 1),
    _flow_spec("ff_main_net_3d", "主力净流入3日", "最近 3 个已落盘交易日主力净流入合计（元）。不足 3 日为空", 3),
    _flow_spec(
        "ff_main_net_5d", "主力净流入5日",
        "最近 5 个已落盘交易日主力净流入合计（元）。不足 5 日为空，不把缺失当成 0", 5,
    ),
    _flow_spec("ff_main_net_10d", "主力净流入10日", "最近 10 个已落盘交易日主力净流入合计（元）。不足 10 日为空", 10),
    _flow_spec("ff_large_net", "大单净流入", "当日大单净流入（元）。源列缺失时为空", 1),
    _flow_spec("ff_super_net", "超大单净流入", "当日超大单净流入（元）。源列缺失时为空", 1),
    FactorSpec(
        id="ff_sector_net_inflow_rank",
        label="板块资金净流入排名",
        group="资金",
        formula_text="同花顺行业资金净流入排名，1 为净流入最大。行业对不上或当日无板块数据时为空",
        kind="base",
        unit="count",
        warmup_bars=1,
        scale_free=True,
        asset_types=_STOCK_ONLY,
        tags=(_TAG,),
    ),
)

_factor_cache: dict[tuple, tuple] = {}


def ensure_registered() -> None:
    """登记资金因子。挖掘用的 FACTOR_COLUMNS 视图会排除 fund_flow 标签。"""
    for spec in SPECS:
        current = get_factor(spec.id)
        if current is not None and current.version >= spec.version:
            continue
        if current is not None:
            unregister_factor(spec.id)
        register_factor(spec)


def _codes(symbols: pl.Series) -> pl.Series:
    return symbols.cast(pl.Utf8).str.extract(r"(\d{6})", 1)


_FLOW_COLUMNS = (
    "ff_main_net", "ff_main_net_3d", "ff_main_net_5d", "ff_main_net_10d",
    "ff_large_net", "ff_super_net",
)


def main_net_frame(data_dir: Path) -> pl.DataFrame:
    """每个代码每个交易日一行。窗口不足的滚动合计为 null，不用 0 填。"""
    frame = store.read_range(data_dir, "stock")
    empty = pl.DataFrame(schema={
        "code": pl.Utf8,
        "trade_date": pl.Utf8,
        **{name: pl.Float64 for name in _FLOW_COLUMNS},
    })
    if frame.is_empty() or "main_net" not in frame.columns:
        return empty
    ordered = frame.sort(["code", "trade_date"])
    exprs = [
        pl.col("main_net").alias("ff_main_net"),
        pl.col("main_net").rolling_sum(window_size=3, min_samples=3).over("code").alias("ff_main_net_3d"),
        pl.col("main_net").rolling_sum(window_size=5, min_samples=5).over("code").alias("ff_main_net_5d"),
        pl.col("main_net").rolling_sum(window_size=10, min_samples=10).over("code").alias("ff_main_net_10d"),
        (
            pl.col("large_net").alias("ff_large_net")
            if "large_net" in ordered.columns
            else pl.lit(None).cast(pl.Float64).alias("ff_large_net")
        ),
        (
            pl.col("super_net").alias("ff_super_net")
            if "super_net" in ordered.columns
            else pl.lit(None).cast(pl.Float64).alias("ff_super_net")
        ),
    ]
    return ordered.with_columns(exprs).select("code", "trade_date", *_FLOW_COLUMNS)


def _cached_main(data_dir: Path) -> pl.DataFrame:
    dates = tuple(store.list_dates(data_dir, "stock"))
    key = (str(data_dir), dates)
    cached = _factor_cache.get(key)
    if cached is not None and cached[0] == dates:
        return cached[1]
    frame = main_net_frame(data_dir)
    _factor_cache[key] = (dates, frame)
    return frame


def latest_sector_ranks(data_dir: Path, kind: str, trade_date: str | None = None) -> pl.DataFrame:
    """当日排名。有收盘快照用收盘，否则用当天最后一次盘中快照。"""
    empty = pl.DataFrame(schema={"name": pl.Utf8, "rank": pl.Int64, "net_inflow": pl.Float64, "trade_date": pl.Utf8})
    day = trade_date or store.latest_date(data_dir, kind)
    if day is None:
        return empty
    frame = store.read_partition(data_dir, kind, day)
    needed = ("snapshot", "captured_at", "name", "rank", "net_inflow", "trade_date")
    if frame.is_empty() or any(name not in frame.columns for name in needed):
        return empty
    close = frame.filter(pl.col("snapshot") == "close")
    chosen = close if not close.is_empty() else frame.sort("captured_at").unique(subset=["name"], keep="last")
    return chosen.select("name", "rank", "net_inflow", "trade_date")


def ths_industry_level2(name: object) -> str | None:
    """把「一级-二级-三级」的同花顺行业串取成二级名，与资金榜 ``name`` 同口径。

    资金榜（``stock_fund_flow_industry``）的 name 是二级名（``银行``），扩展表
    「所属同花顺行业」是三级串（``银行-银行-股份制银行``）。取末段会全等匹配失败。

    只有两侧都用这个函数换算，匹配率才是实测的 90/90。单段串（没有连字符）原样
    返回，保证上游只有一级时还能对上；空值返回 None。
    """
    text = str(name or "").strip()
    if not text:
        return None
    parts = [part for part in text.split("-") if part]
    if not parts:
        return None
    return parts[1] if len(parts) > 1 else parts[0]


def _industry_by_code(data_dir: Path) -> pl.DataFrame:
    path = Path(data_dir) / "ext_data" / "ext_hy_ths" / "part.parquet"
    empty = pl.DataFrame(schema={"code": pl.Utf8, "industry": pl.Utf8})
    if not path.exists():
        return empty
    try:
        frame = pl.read_parquet(path)
    except Exception:  # noqa: BLE001
        return empty
    code_col = next((name for name in ("code", "symbol", "股票代码") if name in frame.columns), None)
    if code_col is None or "所属同花顺行业" not in frame.columns:
        return empty
    raw = frame.select(
        _codes(frame[code_col]).alias("code"),
        pl.col("所属同花顺行业").cast(pl.Utf8),
    )
    # 取二级: 先 split, 命中 2 段以上取第 2 段, 否则退回第 1 段(上游只给一级时)。
    split = pl.col("所属同花顺行业").str.split("-")
    return raw.select(
        "code",
        pl.when(split.list.len() >= 2)
        .then(split.list.get(1))
        .otherwise(split.list.get(0))
        .alias("industry"),
    ).drop_nulls(["code", "industry"])


def attach_columns(df: pl.DataFrame, *, include_rank: bool, data_dir: Path | None = None) -> pl.DataFrame:
    if df.is_empty() or "symbol" not in df.columns or "date" not in df.columns:
        return df
    if data_dir is None:
        from app.config import settings
        data_dir = Path(settings.data_dir)
    if not (Path(data_dir) / "fund_flow").exists():
        return df
    factors = _cached_main(data_dir)
    work = df.with_columns(
        _codes(df["symbol"]).alias("_ff_code"),
        pl.col("date").cast(pl.Utf8).str.slice(0, 10).alias("_ff_date"),
    )
    if not factors.is_empty():
        work = work.join(
            factors,
            left_on=["_ff_code", "_ff_date"],
            right_on=["code", "trade_date"],
            how="left",
        )
    missing_flow = [name for name in _FLOW_COLUMNS if name not in work.columns]
    if missing_flow:
        work = work.with_columns([pl.lit(None).cast(pl.Float64).alias(name) for name in missing_flow])
    if include_rank:
        day = work["_ff_date"].drop_nulls().unique().to_list()
        trade_date = day[0] if len(day) == 1 else None
        ranks = latest_sector_ranks(data_dir, "industry", trade_date)
        industry = _industry_by_code(data_dir)
        if not ranks.is_empty() and not industry.is_empty():
            mapped = industry.join(ranks, left_on="industry", right_on="name", how="left")
            mapped = mapped.select(
                "code",
                pl.col("rank").alias("ff_sector_net_inflow_rank"),
            )
            work = work.join(mapped, left_on="_ff_code", right_on="code", how="left")
        elif "ff_sector_net_inflow_rank" not in work.columns:
            work = work.with_columns(pl.lit(None).cast(pl.Int64).alias("ff_sector_net_inflow_rank"))
    return work.drop([name for name in ("_ff_code", "_ff_date") if name in work.columns])


def clear_cache() -> None:
    """清空进程内因子缓存。重写已有 ``stock`` 分区后调用，避免继续吐旧值。"""
    _factor_cache.clear()


def annotate_hot(candidates: list[dict], data_dir: Path) -> list[dict]:
    """给热门候选补资金字段。没有数据时 fund_flow 为 null，不把空值写成 0。"""
    if not candidates:
        return []
    main = main_net_frame(data_dir)
    latest_day = store.latest_date(data_dir, "stock")
    by_code: dict[str, float | None] = {}
    if latest_day and not main.is_empty():
        latest = main.filter(pl.col("trade_date") == latest_day)
        for row in latest.iter_rows(named=True):
            by_code[row["code"]] = row["ff_main_net_5d"]
    industry = {
        row["name"]: row for row in latest_sector_ranks(data_dir, "industry").iter_rows(named=True)
    }
    concept = {
        row["name"]: row for row in latest_sector_ranks(data_dir, "concept").iter_rows(named=True)
    }
    out = []
    for item in candidates:
        fund = _candidate_flow(item, by_code, industry, concept)
        out.append({**item, "fund_flow": fund})
    return out


def _candidate_flow(item: dict, by_code: dict, industry: dict, concept: dict) -> dict | None:
    kind = item.get("kind")
    key = str(item.get("key") or "")
    name = str(item.get("name") or "")
    payload: dict = {}
    if kind == "etf":
        return None
    if kind == "stock":
        code = code6(key) or code6(name)
        if code in by_code and by_code[code] is not None:
            payload["main_net_5d"] = by_code[code]
    else:
        row = industry.get(name) or industry.get(key) or concept.get(name) or concept.get(key)
        if row is not None:
            payload["sector_net_inflow_rank"] = row["rank"]
            payload["sector_net_inflow"] = row["net_inflow"]
            payload["sector_name"] = row["name"]
    return payload or None
