"""标的维表同步服务。

盘前 9:10 调用 tf.exchanges.get_instruments("SH"/"SZ"/"BJ", type="stock")
获取全量标的元数据，flatten ext 字段，写入 instruments.parquet。

Starter+ 盘后可用 quotes.get(universes) 顺便补充 name。
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from functools import partial
from pathlib import Path
from time import sleep

import polars as pl

from app.market_time import cn_today
from app.services.fs_utils import atomic_write_parquet
from app.tickflow import client as tf_client
from app.tickflow.client import get_single_attempt_client as get_client

logger = logging.getLogger(__name__)

_EXCHANGES = {"SH": "沪市", "SZ": "深市", "BJ": "北交所"}
_SZ_RANGES = {"00", "30"}
_RETRY_DELAYS = (1, 2)
# 当现有完整名单达到一定规模时，防止上游截断分页导致骤降静默覆写。
_MIN_EXISTING_FOR_SHRINK_GUARD = 100
_MIN_RETENTION_RATIO = 0.5


class InstrumentSyncError(RuntimeError):
    """名单更新失败。只有原表仍覆盖三市时，盘后任务才能沿用原表。"""

    def __init__(self, reason: str, *, can_reuse: bool) -> None:
        self.can_reuse = can_reuse
        action = "已保留原名单" if can_reuse else "本次未写入，本地暂无完整名单"
        super().__init__(
            f"股票名单同步失败，{reason}。{action}。请在数据页点击「立即同步」重试。"
        )


def _market_names(markets: Iterable[str]) -> str:
    return "、".join(f"{_EXCHANGES[ex]}（{ex}）" for ex in markets)


def _coverage_error(symbols: Iterable[str | None], expected: tuple[str, ...]) -> str | None:
    """校验三市覆盖、深市 00/30 代码段、6 位数字代码合法性与重复代码。"""
    markets: set[str] = set()
    sz_ranges: set[str] = set()
    seen: set[str] = set()
    for symbol in symbols:
        raw = symbol if isinstance(symbol, str) else ""
        code, _, market = raw.rpartition(".")
        if market not in expected or len(code) != 6 or not code.isascii() or not code.isdigit():
            return f"{_market_names(expected)}股票代码或市场异常"
        normalized = f"{code}.{market}"
        if normalized in seen:
            return f"{_market_names([market])}股票代码重复"
        seen.add(normalized)
        markets.add(market)
        if market == "SZ":
            sz_ranges.add(code[:2])
    missing = [ex for ex in expected if ex not in markets]
    if missing:
        return f"缺少{_market_names(missing)}数据"
    if "SZ" in expected and (missing_ranges := _SZ_RANGES - sz_ranges):
        return f"缺少深市（SZ）{'、'.join(sorted(missing_ranges))}代码段"
    return None


def _existing_valid_count(path: Path) -> int | None:
    """若原名单存在且覆盖完整，返回其标的数；否则返回 None。"""
    if not path.is_file():
        return None
    try:
        symbols = pl.read_parquet(path, columns=["symbol"], glob=False)["symbol"]
        if _coverage_error(symbols, tuple(_EXCHANGES)) is not None:
            return None
        return len(symbols)
    except Exception as exc:  # noqa: BLE001
        logger.warning("原股票名单无法读取: %s", type(exc).__name__)
        return None


def _flatten_instruments(items: list[dict], *, current_limits: bool = True) -> list[dict]:
    """把 SDK 返回的 Instrument 列表 flatten 成扁平行。"""
    rows = []
    for item in items:
        row = {
            "symbol": item.get("symbol"),
            "name": item.get("name"),
            "code": item.get("code"),
            "exchange": item.get("exchange"),
            "region": item.get("region"),
            "type": item.get("type"),
        }
        ext = item.get("ext") or {}
        row["listing_date"] = ext.get("listing_date")
        row["list_status"] = (
            ext.get("list_status")
            or ext.get("listing_status")
            or ext.get("上市状态")
            or ext.get("status")
        )
        row["total_shares"] = ext.get("total_shares")
        row["float_shares"] = ext.get("float_shares")
        row["tick_size"] = ext.get("tick_size")
        row["limit_up"] = ext.get("limit_up") if current_limits else None
        row["limit_down"] = ext.get("limit_down") if current_limits else None
        rows.append(row)
    return rows


def _custom_instrument_fetcher() -> Callable[[], list[dict]] | None:
    """跟随日 K 数据源。未提供名单接口时才用 TickFlow。"""
    from app.services import preferences

    provider_name = preferences.get_daily_data_provider()
    if provider_name == "tickflow":
        return None
    from app.data_providers import custom as custom_sources

    if not custom_sources.is_custom_provider(provider_name):
        return None
    provider = custom_sources.get_provider(provider_name)
    fetch = getattr(provider, "get_instruments", None)
    if not callable(fetch):
        return None
    return partial(fetch, "stock")


def _fetch_with_retries(
    requests: dict[tuple[str, ...], Callable[[], list[dict]]],
    *,
    current_limits: bool,
    existing_count: int | None,
) -> tuple[list[dict] | None, str]:
    """按目标分组重试拉取并校验覆盖、代码段与大表骤降保护。"""
    min_expected_total = (
        int(existing_count * _MIN_RETENTION_RATIO)
        if existing_count is not None and existing_count >= _MIN_EXISTING_FOR_SHRINK_GUARD
        else 0
    )

    complete: dict[tuple[str, ...], list[dict]] = {}
    summary = ""
    for attempt, delay in enumerate((0, *_RETRY_DELAYS), start=1):
        if delay:
            sleep(delay)
        failures: list[str] = []
        for expected, fetch in requests.items():
            if expected in complete:
                continue
            try:
                rows = _flatten_instruments(fetch() or [], current_limits=current_limits)
                reason = _coverage_error((row["symbol"] for row in rows), expected)
                if reason is None:
                    complete[expected] = rows
                    logger.info("instruments %s: %d stocks", "/".join(expected), len(rows))
                    continue
            except Exception as exc:  # noqa: BLE001
                reason = f"{_market_names(expected)}拉取失败"
                # 第三方异常可能包含 URL 和凭证，只记录异常类型。
                logger.warning("get_instruments(%s): %s", "/".join(expected), type(exc).__name__)
            failures.append(reason)

        if not failures:
            snapshot = [row for key in requests for row in complete[key]]
            if min_expected_total and len(snapshot) < min_expected_total:
                summary = (
                    f"返回标的数异常骤降（{len(snapshot)} < 既有 {existing_count} 的 "
                    f"{int(_MIN_RETENTION_RATIO * 100)}%）"
                )
                complete.clear()
                logger.warning("股票名单第 %d 次同步未完成: %s", attempt, summary)
                continue
            return snapshot, ""

        summary = "，".join(failures)
        logger.warning("股票名单第 %d 次同步未完成: %s", attempt, summary)

    return None, summary


def _fetch_complete_snapshot(path: Path) -> list[dict]:
    """优先按当前自定义源拉取；失败或残缺时自动回退 TickFlow 并执行同等完整校验。"""
    existing_count = _existing_valid_count(path)
    custom_summary: str | None = None

    custom_fetch = _custom_instrument_fetcher()
    if custom_fetch is not None:
        snapshot, custom_summary = _fetch_with_retries(
            {tuple(_EXCHANGES): custom_fetch},
            current_limits=True,
            existing_count=existing_count,
        )
        if snapshot is not None:
            return snapshot
        logger.warning(
            "自定义数据源股票名单同步未通过（%s），自动回退 TickFlow",
            custom_summary,
        )

    tf = get_client()
    tf_requests = {
        (ex,): partial(tf.exchanges.get_instruments, ex, instrument_type="stock")
        for ex in _EXCHANGES
    }
    # 免费接口的限价来自历史行情，不能盖上同步日期当作当日权威价。
    current_limits = tf_client.current_mode() == "api_key"
    snapshot, tf_summary = _fetch_with_retries(
        tf_requests,
        current_limits=current_limits,
        existing_count=existing_count,
    )
    if snapshot is not None:
        return snapshot

    if custom_summary:
        reason = (
            f"自定义源失败（{custom_summary}），回退 TickFlow 亦失败（{tf_summary}），"
            f"均已重试 {len(_RETRY_DELAYS)} 次"
        )
    else:
        reason = f"{tf_summary}，已重试 {len(_RETRY_DELAYS)} 次"
    raise InstrumentSyncError(reason, can_reuse=existing_count is not None)


def sync_instruments(data_dir: Path) -> int:
    """全量同步标的维表 → data/instruments/instruments.parquet。

    返回写入的行数。任一市场重试耗尽则抛出 InstrumentSyncError，不改原文件。
    """
    out = data_dir / "instruments" / "instruments.parquet"
    all_rows = _fetch_complete_snapshot(out)

    df = pl.DataFrame(all_rows)
    df = _preserve_instrument_fields(df, data_dir)
    df = df.with_columns(pl.lit(cn_today()).alias("as_of"))

    out.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_parquet(df, out)

    logger.info("instruments synced: %d rows → %s", df.height, out)
    return df.height


# 股本与静态交易规则字段: 部分行情源的标的维表只有代码/名称/市场/类型。
# 这些字段缺失会让 enriched 的 turnover_rate / 市值为空, 因此绝不能用 null 覆盖已有值。
# 涨跌停价随交易日变化，不从历史维表继承。
_SHARE_FIELDS = (
    "listing_date", "list_status", "total_shares", "float_shares", "tick_size",
)


def _preserve_instrument_fields(df: pl.DataFrame, data_dir: Path) -> pl.DataFrame:
    """用现有维表补全 provider 未提供的名称、股本和交易规则字段。"""
    if "name" in df.columns:
        df = df.with_columns(pl.col("name").cast(pl.Utf8).str.strip_chars().replace("", None))
    available = [c for c in ("name", *_SHARE_FIELDS) if c in df.columns]
    if not available:
        return df
    if all(df[c].null_count() == 0 for c in available):
        return df

    path = data_dir / "instruments" / "instruments.parquet"
    if not path.exists():
        return df
    try:
        existing = pl.read_parquet(path, glob=False)
    except Exception as exc:  # noqa: BLE001
        logger.warning("instruments 历史维表读取失败, 无法补全字段: %s", type(exc).__name__)
        return df
    if "symbol" not in existing.columns:
        return df

    keep = ["symbol", *[c for c in available if c in existing.columns]]
    if len(keep) <= 1:
        return df
    previous = existing.select(keep).unique("symbol", keep="last")
    merged = df.join(previous, on="symbol", how="left", suffix="_prev")
    filled: list[str] = []
    for col in keep[1:]:
        prev = f"{col}_prev"
        if prev not in merged.columns:
            continue
        if merged[col].null_count() and merged[prev].is_not_null().any():
            merged = merged.with_columns(
                pl.coalesce(pl.col(col), pl.col(prev)).alias(col)
            )
            filled.append(col)
    merged = merged.drop([f"{c}_prev" for c in keep[1:] if f"{c}_prev" in merged.columns])
    if filled:
        restored = int(merged.select(
            [pl.col(c).is_not_null().sum() for c in filled]
        ).row(0)[0])
        logger.info(
            "instruments provider 缺 %s, 已逐行从历史维表补全 (首列非空 %d/%d)",
            "/".join(filled), restored, merged.height,
        )
    return merged


def enrich_names_from_quotes(
    data_dir: Path,
    quotes_data: list[dict],
) -> int:
    """从 quotes 响应中提取 name，更新 instruments 维表（兜底补充）。

    盘后 quotes.get(universes) 返回的数据中包含 ext.name，
    用来补充 instruments 中可能缺失的 name。
    """
    if not quotes_data:
        return 0

    name_map: dict[str, str] = {}
    for q in quotes_data:
        symbol = q.get("symbol", "")
        ext = q.get("ext") or {}
        name = ext.get("name") or q.get("name", "")
        if symbol and name:
            name_map[symbol] = name

    if not name_map:
        return 0

    inst_path = data_dir / "instruments" / "instruments.parquet"
    if not inst_path.exists():
        return 0

    df = pl.read_parquet(inst_path, glob=False)

    updates = pl.DataFrame({
        "symbol": list(name_map.keys()),
        "_new_name": list(name_map.values()),
    })
    df = df.join(updates, on="symbol", how="left")
    df = df.with_columns(
        pl.when(pl.col("name").is_null() | (pl.col("name") == ""))
        .then(pl.col("_new_name"))
        .otherwise(pl.col("name"))
        .alias("name"),
    ).drop("_new_name")

    atomic_write_parquet(df, inst_path)
    logger.info("instruments name enriched from quotes: %d names", len(name_map))
    return len(name_map)
