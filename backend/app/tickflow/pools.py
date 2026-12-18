"""标的池(Universe)定义(§6.3)。

Phase 1 实现:
  - 常用指数成份(沪深 300 / 中证 500 / 上证 50)用 TickFlow `quote.pool` 端点拉取并缓存
  - 全 A 通过 instruments.batch 获取
  - 自选池 = 用户的 watchlist
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Literal

import polars as pl

from app.config import settings
from app.market_time import cn_today
from app.tickflow.client import get_client

logger = logging.getLogger(__name__)

PoolId = Literal["CSI300", "CSI500", "SSE50", "CN_Equity_A", "CN_Index", "watchlist"]

# 全市场大池的最小规模与单次刷新塌缩比例护栏。只匹配明确识别的全市场池，
# 不误伤 CSI300/CSI500/SSE50 等指数池或用户自选小池。
FULL_MARKET_POOL_MIN_SIZE = 1000
_FULL_MARKET_POOLS = frozenset({"CN_Equity_A"})
_POOL_COLLAPSE_RATIO = 0.8

# TickFlow universe id 是它内部命名(见 tf.universes.list())。
# 没有官方对照表,启动时按名称模糊匹配从 universes.list() 里找。
# 常见名:沪深300 / 中证500 / 上证50 / 全 A
_POOL_NAME_HINTS = {
    "CSI300": ["沪深300", "HS300", "CSI300"],
    "CSI500": ["中证500", "ZZ500", "CSI500"],
    "SSE50":  ["上证50",  "SH50", "SSE50"],
}


def _find_universe_id(hints: list[str]) -> str | None:
    """从 universes.list() 里按 name/id 子串匹配找一个 universe id。"""
    try:
        tf = get_client()
        unis = tf.universes.list()
    except Exception as e:  # noqa: BLE001
        logger.warning("universes.list failed: %s", e)
        return None
    for u in unis or []:
        item = u if isinstance(u, dict) else {"id": getattr(u, "id", ""), "name": getattr(u, "name", "")}
        haystack = (item.get("id", "") + " " + item.get("name", "")).lower()
        for h in hints:
            if h.lower() in haystack:
                return item["id"]
    return None


def _pool_cache_path(pool_id: str) -> Path:
    return settings.data_dir / "pools" / f"{pool_id}.parquet"


def _read_pool_cache(cache: Path) -> list[str]:
    try:
        df = pl.read_parquet(cache)
        if "symbol" not in df.columns:
            logger.warning("标的池缓存缺少 symbol 列, 视为无效: %s", cache)
            return []
        return [str(item) for item in df["symbol"].drop_nulls().to_list() if str(item)]
    except Exception as e:  # noqa: BLE001
        logger.warning("读取标的池缓存失败, 视为无效: %s (%s)", cache, e)
        return []


def _normalize_pool_symbols(symbols) -> list[str]:
    """大写去重并保持顺序: 规模护栏按规范化后的唯一代码计数。"""
    seen: set[str] = set()
    out: list[str] = []
    for item in symbols or []:
        text = str(item).strip().upper() if item is not None else ""
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
    return out


def get_pool(pool_id: PoolId, refresh: bool = False) -> list[str]:
    """返回标的池里的 symbol 列表。"""
    if pool_id == "watchlist":
        return _load_watchlist()

    cache = _pool_cache_path(pool_id)
    is_full_market = pool_id in _FULL_MARKET_POOLS
    if not is_full_market:
        # 小池/指数池保持既有契约: 缓存存在且不刷新直接读 (损坏照旧抛错);
        # 刷新时用上游结果重写非空缓存。
        if cache.exists() and not refresh:
            df = pl.read_parquet(cache)
            return df["symbol"].to_list()
        symbols = _normalize_pool_symbols(_fetch_pool(pool_id))
        if symbols:
            from app.services.fs_utils import atomic_write_parquet

            cache.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_parquet(
                pl.DataFrame({"symbol": symbols, "as_of": [cn_today()] * len(symbols)}),
                cache,
            )
        return symbols

    cached: list[str] = []
    cache_valid = False
    if cache.exists():
        cached = _normalize_pool_symbols(_read_pool_cache(cache))
        if len(cached) < FULL_MARKET_POOL_MIN_SIZE:
            logger.warning(
                "标的池 %s 本地缓存规范化去重后仅 %d 只, 低于全市场绝对下限 %d, 视为无效缓存: %s",
                pool_id, len(cached), FULL_MARKET_POOL_MIN_SIZE, cache,
            )
            cached = []
        else:
            cache_valid = True
    if cache_valid and not refresh:
        return cached

    symbols = _normalize_pool_symbols(_fetch_pool(pool_id))
    if is_full_market:
        if len(symbols) < FULL_MARKET_POOL_MIN_SIZE:
            logger.warning(
                "标的池 %s 上游规范化去重后仅返回 %d 只, 低于全市场绝对下限 %d, 疑似异常塌缩; "
                "拒绝写入缓存%s",
                pool_id,
                len(symbols),
                FULL_MARKET_POOL_MIN_SIZE,
                f", 回退本地有效缓存 {len(cached)} 只" if cache_valid else "",
            )
            return cached if cache_valid else []
        if (
            cache_valid
            and len(symbols) < len(cached) * _POOL_COLLAPSE_RATIO
        ):
            logger.warning(
                "标的池 %s 上游规范化去重后仅返回 %d 只, 为本地有效缓存 %d 只的 %.1f%% "
                "(< %.0f%% 塌缩阈值), 疑似异常塌缩; 拒绝覆盖缓存并回退本地缓存",
                pool_id,
                len(symbols),
                len(cached),
                100.0 * len(symbols) / len(cached),
                100.0 * _POOL_COLLAPSE_RATIO,
            )
            return cached

    if symbols:
        from app.services.fs_utils import atomic_write_parquet

        cache.parent.mkdir(parents=True, exist_ok=True)
        # 原子写: 半截缓存会让上面的 read_parquet 每次都抛错, 不会自愈
        atomic_write_parquet(pl.DataFrame({"symbol": symbols, "as_of": [cn_today()] * len(symbols)}), cache)
    return symbols


def _fetch_pool(pool_id: PoolId) -> list[str]:
    """从 TickFlow 拉取池成份。

    实现:先用 universes.list 找到 universe id,再 quotes.get_by_universes 拉成份。
    """
    tf = get_client()

    if pool_id in _POOL_NAME_HINTS:
        uid = _find_universe_id(_POOL_NAME_HINTS[pool_id])
        if not uid:
            logger.warning("无法在 TickFlow universes 列表里匹配到 %s", pool_id)
            return []
        try:
            df = tf.quotes.get_by_universes([uid], as_dataframe=True)
            if df is not None and len(df) > 0 and "symbol" in df.columns:
                return df["symbol"].astype(str).tolist()
        except Exception as e:  # noqa: BLE001
            logger.warning("fetch pool %s via universe %s failed: %s", pool_id, uid, e)

    if pool_id == "CN_Equity_A":
        # 全 A — 优先直接用 CN_Equity_A universe (包含沪深京三市)
        uid = _find_universe_id(["CN_Equity_A", "沪深京A股", "全A"])
        if uid:
            try:
                df = tf.quotes.get_by_universes([uid], as_dataframe=True)
                if df is not None and len(df) > 0 and "symbol" in df.columns:
                    return sorted(set(df["symbol"].astype(str).tolist()))
            except Exception as e:  # noqa: BLE001
                logger.warning("fetch CN_Equity_A via universe %s failed: %s", uid, e)

        # fallback: 聚合申万一级行业 (覆盖度较低, 缺北交所/新股)
        try:
            unis = tf.universes.list()
        except Exception as e:  # noqa: BLE001
            logger.warning("universes.list failed: %s", e)
            unis = []
        sw1_ids = []
        for u in unis or []:
            item = u if isinstance(u, dict) else {"id": getattr(u, "id", "")}
            uid = item.get("id", "")
            if "SW1_" in uid:
                sw1_ids.append(uid)
        if sw1_ids:
            try:
                df = tf.quotes.get_by_universes(sw1_ids, as_dataframe=True)
                if df is not None and "symbol" in df.columns:
                    return sorted(set(df["symbol"].astype(str).tolist()))
            except Exception as e:  # noqa: BLE001
                logger.warning("aggregate SW1 fetch failed: %s", e)

    if pool_id == "CN_Index":
        uid = _find_universe_id(["CN_Index", "沪深指数", "指数"])
        ids = [uid] if uid else ["CN_Index"]
        try:
            df = tf.quotes.get_by_universes(ids, as_dataframe=True)
            if df is not None and len(df) > 0 and "symbol" in df.columns:
                return sorted(set(df["symbol"].astype(str).tolist()))
        except Exception as e:  # noqa: BLE001
            logger.warning("fetch CN_Index via universe %s failed: %s", ids, e)

    return []


def _load_watchlist() -> list[str]:
    """读取用户自选(由 watchlist service 维护)。"""
    path = settings.data_dir / "user_data" / "watchlist.parquet"
    if not path.exists():
        return []
    df = pl.read_parquet(path)
    if df.is_empty() or "symbol" not in df.columns:
        return []
    return df["symbol"].to_list()


# 兜底:Free 用户/无 API 时给一个小型可用集合,让 UI 不至于空白
DEMO_SYMBOLS = [
    "600000.SH",  # 浦发银行
    "600036.SH",  # 招商银行
    "600519.SH",  # 贵州茅台
    "601318.SH",  # 中国平安
    "601398.SH",  # 工商银行
    "000001.SZ",  # 平安银行
    "000333.SZ",  # 美的集团
    "000651.SZ",  # 格力电器
    "000858.SZ",  # 五粮液
    "002594.SZ",  # 比亚迪
]
