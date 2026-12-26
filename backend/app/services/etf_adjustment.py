"""ETF 除权因子更新与历史前复权日线/分钟自动精准重算闭环（100% 纯 MIT 净室实现）。

核心不变量：
1. 绝不修改 `kline_etf_daily` 原始未复权日线，也绝不覆写 `.raw_basis` 下的 `kline_etf_minute` 原始分钟价；
2. 始终遵循 `Q = raw * G` 语义：基于 `kline_etf_daily` 原始 OHLC + `adj_factor_etf/all.parquet`
   重算 `kline_etf_enriched` 的前复权 OHLC，同时严格保留 `raw_close/raw_high/raw_low` 原始价列；
3. 因子文件损坏/含非正或非有限值时直接抛 `ValueError` 拒绝改写历史，绝不降级为空表把复权价覆写为原价；
4. 所有 enriched 落盘统一走 `repo.append_etf_enriched(...)`（复用 PR #312 四元组指纹 + `_write_lock` +
   `EnrichedPublication` 原子替换），并主动失效分钟复权因子缓存与 ETF 视图/历史缓存；
5. 本地纯 MIT `is_etf_symbol` 判定，零外部引擎依赖。
"""
from __future__ import annotations

import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import polars as pl

from app.indicators.pipeline import compute_enriched
from app.parquet import DAILY_STORAGE_SCHEMA, scan_daily_parquet, scan_enriched_parquet
from app.services import minute_adjust
from app.tickflow.repository import KlineRepository

logger = logging.getLogger(__name__)

_KEYS = ["symbol", "date"]
_PRICES = ["open", "high", "low", "close"]
_CHECK_COLS = [*_PRICES, "raw_close", "raw_high", "raw_low"]
_SYMBOL_RE = re.compile(r"^(?:(SH|SZ|BJ)\.)?([0-9]{6})(?:\.(SH|SZ|BJ))?$")
_SH_ETF_PREFIXES = ("51", "52", "56", "58")
_SZ_ETF_PREFIXES = ("159",)


def is_etf_symbol(symbol: str, etf_symbols: set[str] | None = None) -> bool:
    """纯 MIT 本地 ETF 代码判定（优先显式维表集合，回退沪深交易所 ETF 号段规则）。"""
    text = str(symbol or "").strip().upper()
    if not text:
        return False
    if etf_symbols is not None and text in etf_symbols:
        return True
    match = _SYMBOL_RE.match(text)
    if match is None:
        return False
    prefix_ex, digits, suffix_ex = match.groups()
    if prefix_ex and suffix_ex and prefix_ex != suffix_ex:
        return False
    exchange = suffix_ex or prefix_ex or ""
    if exchange == "SH":
        return digits.startswith(_SH_ETF_PREFIXES)
    if exchange == "SZ":
        return digits.startswith(_SZ_ETF_PREFIXES)
    if exchange == "BJ":
        return False
    return digits.startswith(_SH_ETF_PREFIXES) or digits.startswith(_SZ_ETF_PREFIXES)


def _ensure_safe_path(root: Path, target: Path) -> None:
    """拒绝符号链接或越出 data_dir 的路径，防止修复误写外部文件。"""
    resolved_root = root.resolve()
    cur = target
    while True:
        if cur.is_symlink():
            raise ValueError(f"ETF 复权修复拒绝符号链接路径: {cur}")
        if cur == root or cur == cur.parent:
            break
        cur = cur.parent
    resolved_target = target.resolve()
    try:
        resolved_target.relative_to(resolved_root)
    except ValueError as exc:
        raise ValueError(f"ETF 复权修复路径越界: {target}") from exc


def load_factors(root: Path) -> pl.DataFrame:
    """安全加载 ETF 除权因子表；文件损坏或含无效因子值时显式抛错。"""
    root = Path(root)
    path = root / "adj_factor_etf" / "all.parquet"
    _ensure_safe_path(root, path)
    if not path.exists():
        return pl.DataFrame()
    frame = pl.read_parquet(path, glob=False)
    if frame.is_empty():
        return frame
    if not {"symbol", "trade_date", "ex_factor"}.issubset(frame.columns):
        raise ValueError("ETF 除权因子文件缺少必需列 (symbol/trade_date/ex_factor)")
    frame = frame.with_columns(
        pl.col("trade_date").cast(pl.Date, strict=False),
        pl.col("ex_factor").cast(pl.Float64, strict=False),
    )
    valid = (
        pl.col("symbol").is_not_null()
        & pl.col("trade_date").is_not_null()
        & pl.col("ex_factor").is_finite()
        & (pl.col("ex_factor") > 0)
    )
    if not frame.select(valid.fill_null(False).all()).item():
        raise ValueError("ETF 除权因子文件含无效数据，已停止改写历史")
    return frame


def _parts(repo: KlineRepository, table: str) -> list[Path]:
    root = Path(repo.store.data_dir)
    folder = root / table
    if not folder.exists():
        return []
    _ensure_safe_path(root, folder)
    parts = sorted(folder.glob("date=*/*.parquet"))
    for path in parts:
        _ensure_safe_path(root, path)
    return parts


def has_history(repo: KlineRepository) -> bool:
    root = Path(repo.store.data_dir)
    if any(any((root / name).glob("date=*")) for name in ("kline_etf_daily", "kline_etf_enriched")):
        return True
    if not any(any((root / name).glob("date=*")) for name in ("kline_index_daily", "kline_index_enriched")):
        return False
    return bool(repo.get_etf_symbol_set())


def local_symbols(repo: KlineRepository) -> list[str]:
    """发现本地实际落盘的 ETF 代码（兼容独立目录与历史共用的指数目录）。"""
    if not has_history(repo):
        return []
    codes: set[str] = set()
    for table in ("kline_etf_daily", "kline_etf_enriched"):
        files = _parts(repo, table)
        if files:
            col = scan_daily_parquet(files, glob=False).select("symbol").unique().collect()["symbol"]
            codes.update(col.drop_nulls().to_list())
    legacy = repo.get_etf_symbol_set() - codes
    if legacy:
        for table in ("kline_index_daily", "kline_index_enriched"):
            files = _parts(repo, table)
            if files:
                col = (
                    scan_daily_parquet(files, glob=False)
                    .filter(pl.col("symbol").is_in(sorted(legacy)))
                    .select("symbol")
                    .unique()
                    .collect()["symbol"]
                )
                codes.update(col.drop_nulls().to_list())
    return sorted(codes)


def retain_adjusted_prices(root: Path, frame: pl.DataFrame, factors: pl.DataFrame) -> pl.DataFrame:
    """缺少某标的因子时，保留既有 enriched 分区里同根 K 线的复权比例，避免退化回未复权价。"""
    if frame.is_empty():
        return frame
    missing = set(frame["symbol"].to_list())
    if not factors.is_empty() and "symbol" in factors.columns:
        missing.difference_update(factors["symbol"].to_list())
    folder = Path(root) / "kline_etf_enriched"
    if not missing or not folder.exists() or not any(folder.glob("date=*/*.parquet")):
        return frame
    parts = sorted(folder.glob("date=*/*.parquet"))
    prior = (
        scan_enriched_parquet(parts, glob=False)
        .filter(
            pl.col("symbol").is_in(sorted(missing)),
            pl.col("raw_close").is_finite(),
            pl.col("close").is_finite(),
            pl.col("raw_close") > 0,
            pl.col("close") > 0,
            (pl.col("close") - pl.col("raw_close")).abs() > 1e-9,
        )
        .select(*_KEYS, (pl.col("close") / pl.col("raw_close")).alias("_prior_ratio"))
        .collect()
    )
    if prior.is_empty():
        return frame
    return (
        frame.join(prior, on=_KEYS, how="left", validate="m:1", maintain_order="left")
        .with_columns([pl.col(c) * pl.col("_prior_ratio").fill_null(1.0) for c in _PRICES])
        .drop("_prior_ratio")
    )


def _original_bars(raw: pl.DataFrame, old: pl.DataFrame) -> pl.DataFrame:
    """若仅有历史 enriched 行而缺 raw 行，仅在 raw_close/high/low 自洽时才还原原价。"""
    if old.is_empty():
        return raw
    missing = old.join(raw.select(_KEYS), on=_KEYS, how="anti")
    if missing.is_empty():
        return raw
    scale = pl.col("raw_close") / pl.col("close")
    usable = missing.filter(
        (pl.col("raw_close") > 0)
        & (pl.col("close") > 0)
        & pl.all_horizontal(
            [
                (pl.col("raw_" + c).is_null() & ((scale - 1.0).abs() <= 1e-12))
                | ((pl.col(c) * scale - pl.col("raw_" + c)).abs() < 1e-8)
                for c in ("high", "low")
            ]
        )
    )
    if usable.height != missing.height:
        logger.warning(
            "ETF 复权: %d 条旧日线缺少可靠原价，已保留原记录",
            missing.height - usable.height,
        )
    if usable.is_empty():
        return raw
    restored = usable.with_columns([pl.col(c) * scale for c in _PRICES])
    for col, dtype in DAILY_STORAGE_SCHEMA.items():
        if col not in restored.columns:
            restored = restored.with_columns(pl.lit(None, dtype=dtype).alias(col))
    restored = restored.select(list(DAILY_STORAGE_SCHEMA))
    return pl.concat([raw, restored], how="diagonal_relaxed")


def reconcile_etf_adjustments(
    repo: KlineRepository,
    symbols: list[str] | None = None,
    *,
    on_batch_done: Callable[[int, int], None] | None = None,
    batch_size: int = 200,
) -> dict[str, Any]:
    """按最新 ETF 除权因子从原始日线精准重算历史前复权 enriched，并同步失效分钟复权缓存。

    - 仅改写 `kline_etf_enriched` 中前复权或原始列存在差异的行；
    - 绝不修改 `kline_etf_daily` 与 `.raw_basis` 下的 `kline_etf_minute` 原始价格；
    - 通过 `repo.append_etf_enriched` 落盘，完整复用 PR #312 文件/线程锁与原子替换。
    """
    root = Path(repo.store.data_dir)
    factors = load_factors(root)
    etf_set = repo.get_etf_symbol_set()
    candidates = symbols if symbols is not None else local_symbols(repo)
    candidates = sorted({s for s in candidates if is_etf_symbol(s, etf_set)})

    minute_root = root / "kline_etf_minute"
    minute_basis = "raw" if minute_adjust.minute_basis_is_raw(root, minute_root=minute_root) else "legacy"
    minute_adjust.invalidate_factor_cache(root, "etf")

    if not candidates or factors.is_empty():
        return {
            "checked_symbols": len(candidates),
            "repaired_symbols": [],
            "repaired_rows": 0,
            "minute_cache_invalidated": True,
            "minute_basis": minute_basis,
        }

    factor_symbols = set(factors["symbol"].to_list())
    selected = sorted(set(candidates) & factor_symbols)
    if not selected:
        return {
            "checked_symbols": len(candidates),
            "repaired_symbols": [],
            "repaired_rows": 0,
            "minute_cache_invalidated": True,
            "minute_basis": minute_basis,
        }

    raw_files = _parts(repo, "kline_etf_daily")
    published = _parts(repo, "kline_etf_enriched")
    legacy_raw = _parts(repo, "kline_index_daily")
    legacy_enriched = _parts(repo, "kline_index_enriched")

    repaired_symbols: set[str] = set()
    repaired_rows = 0
    total_batches = (len(selected) + batch_size - 1) // batch_size

    try:
        for batch_idx, start in enumerate(range(0, len(selected), batch_size), 1):
            batch = selected[start : start + batch_size]
            keep = pl.col("symbol").is_in(batch)
            raw = (
                scan_daily_parquet(raw_files, glob=False).filter(keep).collect()
                if raw_files
                else pl.DataFrame(schema=DAILY_STORAGE_SCHEMA)
            )
            if legacy_raw:
                earlier = scan_daily_parquet(legacy_raw, glob=False).filter(keep).collect()
                if not earlier.is_empty():
                    raw = pl.concat(
                        [raw, earlier.join(raw.select(_KEYS), on=_KEYS, how="anti")],
                        how="diagonal_relaxed",
                    )
            old = (
                scan_enriched_parquet(published, glob=False).filter(keep).collect()
                if published
                else pl.DataFrame()
            )
            raw = _original_bars(raw, old)
            if legacy_enriched:
                earlier_enr = scan_enriched_parquet(legacy_enriched, glob=False).filter(keep).collect()
                raw = _original_bars(raw, earlier_enr)

            if not raw.is_empty():
                valid = raw.filter(
                    pl.col("date").is_not_null(),
                    pl.all_horizontal([pl.col(c).is_finite() & (pl.col(c) > 0) for c in _PRICES]),
                )
                if not valid.is_empty():
                    batch_factors = factors.filter(keep)
                    expected = compute_enriched(valid, factors=batch_factors, instruments=None)
                    if not old.is_empty():
                        compare = expected.join(
                            old.select(_KEYS + _CHECK_COLS),
                            on=_KEYS,
                            how="left",
                            suffix="_old",
                        )
                        differs = pl.any_horizontal(
                            [
                                (pl.col(c) - pl.col(c + "_old")).abs().gt(1e-9).fill_null(True)
                                for c in _CHECK_COLS
                            ]
                        )
                        expected = compare.filter(differs).select(expected.columns)
                    if not expected.is_empty():
                        for day in expected["date"].unique().to_list():
                            dest = root / "kline_etf_enriched" / f"date={day}" / "part.parquet"
                            _ensure_safe_path(root, dest)
                        repaired_symbols.update(expected["symbol"].unique().to_list())
                        repaired_rows += expected.height
                        repo.append_etf_enriched(expected)

            if on_batch_done:
                on_batch_done(batch_idx, total_batches)
    finally:
        if repaired_symbols:
            repo.invalidate_enriched_asset("etf")
            repo.refresh_index_views()
            try:
                from app.services.screener import ScreenerService

                ScreenerService.clear_history_cache(asset_type="etf")
            except Exception:  # noqa: BLE001
                pass
            try:
                from app.services.data_status_cache import invalidate_data_cache

                invalidate_data_cache("etf_enriched")
            except Exception:  # noqa: BLE001
                pass

    return {
        "checked_symbols": len(candidates),
        "repaired_symbols": sorted(repaired_symbols),
        "repaired_rows": repaired_rows,
        "minute_cache_invalidated": True,
        "minute_basis": minute_basis,
    }


def reconcile(
    repo: KlineRepository,
    symbols: list[str] | None = None,
    on_batch_done: Callable[[int, int], None] | None = None,
) -> list[str]:
    """兼容精简签名：返回实际触发历史前复权重算的 ETF 代码列表。"""
    result = reconcile_etf_adjustments(repo, symbols, on_batch_done=on_batch_done)
    return result["repaired_symbols"]
