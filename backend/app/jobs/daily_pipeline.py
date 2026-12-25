"""盘后管道 + 盘前维表同步。

调度:
  09:10 盘前 — 同步个股维表 instruments (全量覆盖)
  15:35 盘后 — 日K同步 + 增量除权因子 + enriched 计算 + 刷新视图
  (默认 15:35: 盘后固定价 15:30 终止 + 供应商日线定稿缓冲, 见 preferences)

盘后同步策略:
  日 K: QuoteService 交易时段已实时落盘 → 有数据时跳过 batch,首次拉 1 年区间
  除权因子: 从已有数据最新日期的下一天开始增量获取,避免重复拉取和计算
"""
from __future__ import annotations

import logging
import re
import threading
from collections.abc import Callable
from datetime import date, datetime, time as dt_time, timedelta
from pathlib import Path

import polars as pl
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.config import settings
from app.indicators.pipeline import filter_halt_days, run_pipeline
from app.market_time import CN_TZ, cn_now, cn_today
from app.services import index_sync, instrument_sync, kline_sync
from app.services.data_status_cache import invalidate_data_cache
from app.services import preferences as _prefs
from app.tickflow.capabilities import Cap, CapabilitySet
from app.tickflow.pools import DEMO_SYMBOLS, FULL_MARKET_POOL_MIN_SIZE, get_pool
from app.tickflow.repository import KlineRepository

logger = logging.getLogger(__name__)


# 日K批量健康门槛 (P1-2): 正常停牌/退市只占全市场少数(几十只, ~1%), 上游 503
# 成片失败时零行比例骤升(2026-12-17 实测 770/5931≈13%)。超过 5% 且至少 20 只
# 零行才判异常, 避免把正常停牌或小标的池里的个别停牌误报为管道失败。
DAILY_ZERO_ROW_RATIO_MAX = 0.05
DAILY_ZERO_ROW_MIN_COUNT = 20

# 除权因子缺口追补: 按本地 adj_factor 最新交易日的下一天对齐起点, 最多向前
# 回溯 365 天, 避免本地库陈旧时一次拉取无限扩大。
ADJ_GAP_MAX_LOOKBACK_DAYS = 365

# ST 历史安全增量: 工作日 18:50 错峰执行 (避开 18:40 earnings_em_daily;
# 15:35 主盘后 / 16:00 复盘 / 17:00 资金流之后)。
ST_HISTORY_JOB_ID = "st_history_incremental"
ST_HISTORY_JOB_HOUR = 18
ST_HISTORY_JOB_MINUTE = 50
ST_HISTORY_INCREMENTAL_DAYS = 30


def _daily_window_end(day: date, *, now: datetime | None = None) -> datetime:
    """日K批量窗口右端: 当日 23:59:59 (北京墙钟 naive)。

    旧实现传 ``combine(today, min.time())`` = 当天 00:00, 经
    ``kline_sync._datetime_to_ms`` 变成当天 00:00+08 的毫秒戳; 上游日线
    时间戳落在当日盘中, 晚于该右端 → 最新交易日日K永远拉不到(滞后 1 天)。
    取当日末尾既覆盖完整交易日, 又不越界到明天(不请求未来日期数据)。

    P2-2: 盘中手动触发时 ``day == today`` 且未到 15:00 收盘, 当日 bar 尚未
    闭合 (批量写入不带 quote_ts, 会被完整性层当成权威历史) → 右端收口到
    前一日 23:59:59, 由调用方在 start > end 时跳过本轮 batch。
    去掉 ``.999999`` 微秒, 避免严格 ISO 解析与毫秒取整进位风险。
    """
    current = now if now is not None else cn_now().replace(tzinfo=None)
    if day == current.date() and current.time() < dt_time(15, 0):
        day = day - timedelta(days=1)
    return datetime(day.year, day.month, day.day, 23, 59, 59)


def _daily_batch_health_error(
    *, total: int, zero_rows: int, failed_chunks: int, failed_symbols: int,
    written_daily: int,
) -> str | None:
    """日K批量结果健康判定: 分块请求失败或零行比例异常 → 返回错误描述。

    P2-1: 零行比例门禁要求本轮确实写入过数据 (``written_daily > 0``) ——
    节假日/窗口无交易日或未实际发起拉取时全量 0 行属正常, 不能判整条管道
    失败并连带跳过每周挖掘; 分块请求失败不受此前置条件影响。
    """
    details: list[str] = []
    if failed_chunks > 0:
        details.append(f"{failed_chunks} 个分块上游请求失败(涉及 {failed_symbols} 只)")
    if written_daily > 0 and total > 0 and zero_rows >= DAILY_ZERO_ROW_MIN_COUNT:
        ratio = zero_rows / total
        if ratio > DAILY_ZERO_ROW_RATIO_MAX:
            details.append(
                f"{zero_rows}/{total} 只入库 0 行 ({ratio:.1%} > {DAILY_ZERO_ROW_RATIO_MAX:.0%})"
            )
    if not details:
        return None
    return "日K批量同步不完整: " + "; ".join(details)


def _refresh_candle_patterns(data_dir: Path) -> None:
    """日 K 形态旁路。失败不影响盘后管道。"""
    try:
        from app.indicators.candle_store import refresh_candle_patterns

        refresh_candle_patterns(data_dir)
    except Exception:  # noqa: BLE001 — 形态旁路失败不让盘后管道失败
        logger.warning("candle pattern refresh failed", exc_info=True)


def _refresh_chip(data_dir: Path) -> dict:
    """enriched 落盘后重算最近交易日的筹码。失败只记日志，不让盘后管道失败。"""
    try:
        from app.chip.jobs import refresh_latest

        return refresh_latest(data_dir)
    except Exception:  # noqa: BLE001 — 筹码是估算旁路
        logger.warning("chip refresh failed", exc_info=True)
        return {"date": None, "rows": 0, "error": "failed"}

ProgressCb = Callable[..., None]


def _prune_partial_enriched_partitions(daily_dir: Path, enriched_dir: Path) -> list[str]:
    """删除 symbol 覆盖不完整的 enriched 日期分区, 返回被删的日期 (#223)。

    自选实时路径会在全市场 enriched 生成前提前创建当日分区 (只有几只自选),
    仅按日期目录计数比较会把它误判为完整分区而跳过计算, 造成日K缺失与
    均线错误。按与加工相同的停牌过滤口径检查 symbol 覆盖, 不能直接比较
    行数: 正常剔除停牌记录会让 enriched 少行, 导致每次管道都删除重算。
    删除后 run_pipeline(new_dates_only=True) 会把它们当"新日期"全市场补齐。
    daily 同日分区不存在 (今日日K尚未同步) 时不处理, 留给当日正常流程。
    """
    import shutil

    pruned: list[str] = []
    for part in enriched_dir.glob("date=*"):
        daily_part = daily_dir / part.stem
        if not daily_part.exists():
            continue
        try:
            expected: set[str] = set()
            # 每次只读单文件的停牌判定列, 不加载全历史或指标宽表。
            for path in daily_part.glob("*.parquet"):
                schema = pl.read_parquet_schema(path)
                if not {"symbol", "open", "high"}.issubset(schema):
                    raise ValueError("daily 缺少 symbol/open/high, 无法判断有效标的覆盖")
                columns = [c for c in ("symbol", "open", "high", "volume", "amount") if c in schema]
                daily = pl.read_parquet(path, columns=columns)
                expected.update(filter_halt_days(daily)["symbol"].drop_nulls().to_list())
            actual: set[str] = set()
            for path in part.glob("*.parquet"):
                actual.update(pl.read_parquet(path, columns=["symbol"])["symbol"].drop_nulls().to_list())
        except Exception as e:
            logger.warning("enriched 覆盖检查跳过 %s, 保留分区: %s", part.name, e)
            continue
        if expected - actual:
            shutil.rmtree(part, ignore_errors=True)
            pruned.append(part.stem.split("=")[1])
    return pruned


def _prune_stale_price_partitions(
    daily_dir: Path, enriched_dir: Path, max_dates: int = 5
) -> list[str]:
    """删除收盘价与官方日线不一致的 enriched 日期分区。

    实时 flush 写入的当日分区行数与 daily 相同, 但收盘价可能停留在收盘集合
    竞价前的快照 (实测: TickFlow 实时端点收盘后仍长期返回旧价, 3392/5554 只
    股票当日收盘价与官方日线不符), #223 的行数校验识别不到。对最近若干交易日
    做值级比对: enriched.raw_close 与 daily.close 任一标的差超过半个最小报价
    单位即删分区, 由后续增量重算按官方日线全市场重建。
    """
    import shutil

    common = sorted(
        (
            p.stem.split("=", 1)[1]
            for p in enriched_dir.glob("date=*")
            if (daily_dir / p.stem).exists()
        ),
        reverse=True,
    )[:max_dates]
    pruned: list[str] = []
    for ds in common:
        try:
            daily = pl.read_parquet(
                daily_dir / f"date={ds}" / "*.parquet", columns=["symbol", "close"]
            )
            enr = pl.read_parquet(
                enriched_dir / f"date={ds}" / "*.parquet", columns=["symbol", "raw_close"]
            )
        except Exception:
            continue  # 列缺失/不可读 → 交给既有完整性检查兜底
        joined = enr.join(daily, on="symbol", how="inner").drop_nulls()
        if joined.is_empty():
            continue
        bad = joined.filter((pl.col("raw_close") - pl.col("close")).abs() > 0.005)
        if not bad.is_empty():
            shutil.rmtree(enriched_dir / f"date={ds}", ignore_errors=True)
            pruned.append(ds)
    return pruned


_URI_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s]+)@")
_AUTH_HEADER_RE = re.compile(
    r"""((?:["']?)authorization(?:["']?)\s*[:=]\s*(?:["']?)\s*(?:(?:bearer|basic|token)\s+)?)([^"'\s&,;}\]]+)""",
    re.IGNORECASE,
)
_QUOTED_SECRET_KV_RE = re.compile(
    r"""(["'](?:[a-z0-9_-]*[-_])?(?:api[-_]?key|secret(?:[-_]?key)?|token|pass(?:word|wd)?|private[-_]?key)["']\s*[:=]\s*)(?:(["'])(?:\\.|[^\\])*?\2|([^"'\s&,;}\]]+))""",
    re.IGNORECASE,
)
_UNQUOTED_SECRET_KV_RE = re.compile(
    r"""((?<![A-Za-z0-9_-])(?:(?:[a-z0-9]+[-_])?(?:api[-_]?key|secret(?:[-_]?key)?|pass(?:word|wd)|private[-_]?key)|(?:[a-z0-9]+[-_])token)\s*[:=]\s*)(?:(["'])(?:\\.|[^\\])*?\2|([^"'\s&,;}\]]+))""",
    re.IGNORECASE,
)
_BARE_TOKEN_EQ_RE = re.compile(
    r"""((?<![A-Za-z0-9_-])token\s*=\s*)(?:(["'])(?:\\.|[^\\])*?\2|([^"'\s&,;}\]]+))""",
    re.IGNORECASE,
)
_BARE_TOKEN_COLON_RE = re.compile(
    r"""(?P<prefix>(?P<prev>[A-Za-z_]+)?(?:\s+|^|[,{;(])token\s*:\s*)(?:(?P<quote>["'])(?P<qval>(?:\\.|[^\\])*?)(?P=quote)|(?P<val>[^"'\s&,;}\]]+))""",
    re.IGNORECASE,
)
_PARSE_TOKEN_PRECEDERS = frozenset({
    "unexpected",
    "invalid",
    "expected",
    "unknown",
    "illegal",
    "missing",
    "near",
    "bad",
    "extra",
    "trailing",
    "unrecognized",
})


def _mask_kv_match(match: re.Match[str]) -> str:
    quote = match.group(2)
    if quote:
        return f"{match.group(1)}{quote}***{quote}"
    return f"{match.group(1)}***"


def _mask_bare_token_colon(match: re.Match[str]) -> str:
    prev = (match.group("prev") or "").lower()
    if prev in _PARSE_TOKEN_PRECEDERS:
        return match.group(0)
    quote = match.group("quote")
    raw_val = match.group("qval") if quote else (match.group("val") or "")
    # 避免误伤语法报错中的单字符/短符号片段（如 token: '<'）
    if len(raw_val) <= 2 and not raw_val.isalnum():
        return match.group(0)
    if quote:
        return f"{match.group('prefix')}{quote}***{quote}"
    return f"{match.group('prefix')}***"


def sanitize_stage_error(text: str) -> str:
    """脱敏阶段报错中的 URI 凭据、Authorization 头与常见密钥键值，保留正常诊断与中文报错。"""
    cleaned = _URI_CRED_RE.sub(r"\1***@", str(text))
    cleaned = _AUTH_HEADER_RE.sub(r"\1***", cleaned)
    cleaned = _QUOTED_SECRET_KV_RE.sub(_mask_kv_match, cleaned)
    cleaned = _UNQUOTED_SECRET_KV_RE.sub(_mask_kv_match, cleaned)
    cleaned = _BARE_TOKEN_EQ_RE.sub(_mask_kv_match, cleaned)
    return _BARE_TOKEN_COLON_RE.sub(_mask_bare_token_colon, cleaned)


_sanitize_stage_error = sanitize_stage_error


class PipelineStageError(RuntimeError):
    """管道有阶段软失败(数据可能陈旧)时抛出, 让上层 job_store 把任务标记为 failed。

    这些阶段单独 try/except 吞掉异常以不中断整条管道, 但一旦失败即代表对应数据陈旧。
    抛出前进度协议已走完(done/100), 故前端进度条正常收尾, 仅终态如实反映为 failed ——
    不再"部分失败却报成功"。
    """

    def __init__(self, errors: list[str], *, instrument_error: str | None = None) -> None:
        self.errors = errors
        self.instrument_error = instrument_error
        self.failed_stage = "sync_instruments" if instrument_error else None
        super().__init__("盘后管道部分阶段失败: " + "; ".join(errors))

    def sanitized_message(self) -> str:
        sanitized = [_sanitize_stage_error(err) for err in self.errors if err]
        if not sanitized:
            return _sanitize_stage_error(self.instrument_error or str(self))
        return "盘后管道部分阶段失败: " + "; ".join(sanitized)


def _noop(stage: str, pct: int, msg: str, **kwargs) -> None:  # noqa: ARG001
    pass


# instruments.list_status 明确退市值; null/空 保留 (生产该列全为空)。
_DELISTED_INSTRUMENT_STATUS = ("D", "DELISTED", "退市", "已退市", "终止上市")


def _normalize_symbol_set(items) -> set[str]:
    return {
        str(item).strip().upper()
        for item in (items or [])
        if item is not None and str(item).strip()
    }


def _normalize_universe_symbols(symbols) -> list[str]:
    """大写去重并保持首次出现顺序 (避免大小写重复绕过规模下限)。"""
    seen: set[str] = set()
    out: list[str] = []
    for item in symbols or []:
        text = str(item).strip().upper() if item is not None else ""
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
    return out


def _is_index_like_symbol(symbol: str) -> bool:
    """常见指数代码: SH 000/930/950、SZ 399、BJ 899。"""
    code, _, market = symbol.partition(".")
    if market == "SH":
        return code.startswith(("000", "930", "950"))
    if market == "SZ":
        return code.startswith("399")
    if market == "BJ":
        return code.startswith("899")
    return False


def _local_index_symbol_set(data_dir: Path) -> set[str]:
    """本地 instruments_index 分区里的指数 symbol 集合。"""
    out: set[str] = set()
    root = Path(data_dir) / "instruments_index"
    if not root.exists():
        return out
    for path in sorted(root.rglob("*.parquet")):
        try:
            frame = pl.read_parquet(path, columns=["symbol"])
        except Exception as e:  # noqa: BLE001
            logger.warning("读取本地指数维表失败, 跳过 %s: %s", path, e)
            continue
        out.update(_normalize_universe_symbols(frame["symbol"].drop_nulls().to_list()))
    return out


def _local_full_market_symbols(repo=None) -> list[str]:
    """本地 instruments 里的全市场股票符号。

    P2-3: 有 type 列只保留股票; 有 list_status 列排除明确退市项
    (null/空 保留); 无论 repo 是否存在都剔除指数; 最终大写去重。
    """
    data_dir = Path(settings.data_dir)
    inst_path = data_dir / "instruments" / "instruments.parquet"
    symbols: list[str] = []
    if inst_path.exists():
        try:
            inst = pl.read_parquet(inst_path)
        except Exception as e:  # noqa: BLE001
            logger.warning("instruments fallback read failed: %s", e)
            inst = None
        if inst is not None and "symbol" in inst.columns:
            frame = inst
            if "type" in frame.columns:
                types = (
                    frame["type"].cast(pl.Utf8, strict=False)
                    .str.strip_chars().str.to_lowercase()
                )
                frame = frame.filter(types == "stock")
            if "list_status" in frame.columns:
                status = (
                    frame["list_status"].cast(pl.Utf8, strict=False)
                    .str.strip_chars().str.to_uppercase().fill_null("")
                )
                frame = frame.filter(
                    ~status.is_in(list(_DELISTED_INSTRUMENT_STATUS))
                )
            symbols = _normalize_universe_symbols(
                frame["symbol"].drop_nulls().to_list()
            )

    index_set = _local_index_symbol_set(data_dir)
    if repo is not None:
        try:
            index_set |= _normalize_symbol_set(repo.get_index_symbol_set())
        except Exception as e:  # noqa: BLE001
            logger.warning("instruments fallback index filter failed: %s", e)
    filtered = [
        symbol
        for symbol in symbols
        if symbol not in index_set and not _is_index_like_symbol(symbol)
    ]
    return sorted(filtered)


def _resolve_universe(capset: CapabilitySet, repo=None) -> list[str]:
    """解析标的池 — 以 CN_Equity_A (沪深京A股 ~5522只) 为主。

    有 batch 能力 → 直接拉 CN_Equity_A universe
    其他用户 → 用 instruments parquet + watchlist 兜底

    repo 传入时过滤自选兜底里的指数 symbol (指数日K走独立 kline_index_* 存储,
    进股票池会污染 kline_daily/kline_minute)。ETF 刻意保留 (既有行为)。
    """
    if capset.has(Cap.KLINE_DAILY_BATCH):
        all_a: list[str] = []
        try:
            all_a = _normalize_universe_symbols(get_pool("CN_Equity_A", refresh=True))
        except Exception as e:  # noqa: BLE001
            logger.warning("CN_Equity_A pool unavailable, fallback: %s", e)
        if len(all_a) >= FULL_MARKET_POOL_MIN_SIZE:
            return sorted(all_a)
        logger.warning(
            "CN_Equity_A 标的池异常塌缩: 仅 %d 只 (< 全市场下限 %d), 拒绝采纳; "
            "回退本地 instruments 全市场符号",
            len(all_a), FULL_MARKET_POOL_MIN_SIZE,
        )
        local = _local_full_market_symbols(repo)
        if len(local) >= FULL_MARKET_POOL_MIN_SIZE:
            logger.warning("全市场标的池回退本地 instruments: %d 只", len(local))
            return local
        logger.warning(
            "本地 instruments 全市场符号也仅 %d 只 (< 下限 %d), 本轮拒绝使用极小全市场池",
            len(local), FULL_MARKET_POOL_MIN_SIZE,
        )
        return []

    # Free 用户兜底: instruments parquet + watchlist + demo
    base: set[str] = set(DEMO_SYMBOLS)
    base.update(get_pool("watchlist"))
    d = Path(settings.data_dir)
    inst_path = d / "instruments" / "instruments.parquet"
    if inst_path.exists():
        try:
            inst = pl.read_parquet(inst_path, columns=["symbol"])
            base.update(inst["symbol"].to_list())
        except Exception as e:  # noqa: BLE001
            logger.warning("instruments supplement failed: %s", e)
    # 过滤自选兜底里的指数 symbol (指数日K走独立 kline_index_* 存储,
    # 进股票池会污染 kline_daily/kline_minute)。ETF 刻意保留 (既有行为)。
    if repo is not None:
        try:
            base -= _normalize_symbol_set(repo.get_index_symbol_set())
        except Exception as e:  # noqa: BLE001
            logger.warning("watchlist fallback index filter failed: %s", e)
    base -= _local_index_symbol_set(Path(settings.data_dir))
    return sorted(
        symbol
        for symbol in _normalize_universe_symbols(base)
        if not _is_index_like_symbol(symbol)
    )


def run_instruments_sync(repo: KlineRepository) -> dict:
    """盘前同步个股维表。

    维表含当日涨跌停价 (limit_up/down), 同步完成后刷新 enriched 内存缓存,
    确保跨天后连板梯队/选股等读到的是基于最新维表的数据 (而非前一交易日残留)。
    """
    rows = instrument_sync.sync_instruments(repo.store.data_dir)
    _refresh_instruments_view(repo)
    invalidate_data_cache("instruments")
    # 维表更新后重建 enriched 缓存 (clear + refresh, 与设置页「清理并刷新」同等效果)
    if rows > 0:
        repo.clear_cache()
        repo.refresh_cache()
    return {"instruments_rows": rows}


def _local_adj_factor_max_date(data_dir: Path) -> date | None:
    """本地 adj_factor/all.parquet 的 max(trade_date); 空库/不可读返回 None。"""
    path = Path(data_dir) / "adj_factor" / "all.parquet"
    if not path.exists():
        return None
    try:
        frame = pl.read_parquet(path, columns=["trade_date"])
    except Exception as e:  # noqa: BLE001
        logger.warning("读取本地除权因子最新日期失败, 不扩展追补窗口: %s", e)
        return None
    if frame.is_empty():
        return None
    series = frame["trade_date"].cast(pl.Date, strict=False).drop_nulls()
    if series.is_empty():
        return None
    value = series.max()
    if isinstance(value, datetime):
        return value.date()
    return value if isinstance(value, date) else None


def _resolve_adj_sync_start(
    repo, *, daily_range_start: date | None, adj_end: datetime,
) -> datetime:
    """除权同步起点: 原日K窗口与上次成功水位/本地缺口起点取较早者。

    P1: 若有有效 ``.sync_watermark``, 用 ``watermark + 1 day`` (优先于本地
    ``max(trade_date)``, 避免部分分块写入把 max 拉高后永久漏掉旧除权事件,
    安静期也按成功水位前移而非反复回溯旧区间)。
    P1 二轮: 无有效水位 (冷启动/升级/坏水位) 且本地已有除权数据时, 不再回退
    本地 ``max(trade_date) + 1 day`` —— 首轮 chunk 1 写入新事件而 chunk 2 失败
    (不写水位) 会把 max 拉高, 次轮起点随之跳走导致缺口永久漏补; 改取固定安全
    回溯窗口 ``adj_end - 365 天`` (与 base 取较早者), 直到首次 0 失败成功落盘
    水位后再切回水位增量。空库 (无文件或 0 行) 维持既有 base 逻辑。
    候选起点受 ``adj_end`` 向前 365 天安全上限与 base_start 约束。
    """
    if daily_range_start is not None:
        base = datetime.combine(daily_range_start, datetime.min.time())
    else:
        base = adj_end - timedelta(days=15)
    data_dir = Path(repo.store.data_dir)
    earliest = adj_end - timedelta(days=ADJ_GAP_MAX_LOOKBACK_DAYS)
    watermark = kline_sync.read_adj_sync_watermark(data_dir)
    if watermark is not None:
        gap_start = datetime.combine(watermark + timedelta(days=1), datetime.min.time())
        if gap_start < earliest:
            gap_start = earliest
        return min(base, gap_start)
    # 无有效水位且本地已有除权数据: 固定 365 天安全回溯, 不读本地 max+1。
    if _local_adj_factor_max_date(data_dir) is None:
        return base
    return min(base, earliest)


def run_now(
    repo: KlineRepository,
    capset: CapabilitySet,
    on_progress: ProgressCb | None = None,
    override_start_date: _date | None = None,
) -> dict:
    """立即执行一次盘后管道,支持进度回调。

    跳过的 stage **不 emit**,避免前端把"无 capability"的卡片错误标记为 active/done。
    result 里带 skipped_stages 列表供前端展示。

    override_start_date: 传入时强制走 batch 拉取分支,用该日期作为日K/除权/指数的
        拉取起点(到今天),用于「数据修正/补数据」场景。None 时走原有自动判定逻辑。
    """
    emit = on_progress or _noop
    skipped: list[str] = []
    # 阶段软失败累积: 下列阶段 try/except 吞异常以不中断管道, 但失败即代表数据可能陈旧。
    # 管道末尾若非空则抛 PipelineStageError, 让任务终态如实标记为 failed(而非误报成功)。
    stage_errors: list[str] = []

    # Step 0: 先同步个股维表, 再解析标的池 — 确保标的池基于最新 instruments
    emit("sync_instruments", 2, "同步个股维表…")
    instrument_error: str | None = None
    try:
        inst_rows = instrument_sync.sync_instruments(repo.store.data_dir)
    except instrument_sync.InstrumentSyncError as exc:
        if not exc.can_reuse:
            raise  # 不用残缺名单或空表跑全市场任务
        instrument_error = str(exc)
        stage_errors.append(instrument_error)
        emit("sync_instruments", 8, instrument_error)
    else:
        if inst_rows > 0:
            _refresh_instruments_view(repo)
        emit("sync_instruments", 8, f"个股维表同步完成,{inst_rows} 只标的")
        invalidate_data_cache("instruments")

    emit("resolve_universe", 9, "解析标的池…")
    universe = _resolve_universe(capset, repo)
    emit("resolve_universe", 10, f"标的池规模:{len(universe)} 只")
    if not universe:
        msg = (
            "标的池为空: CN_Equity_A 全市场池不可用且本地 instruments 回退不足, "
            "本轮跳过依赖全市场池的同步步骤"
        )
        logger.error("resolve_universe: %s", msg)
        emit("resolve_universe", 10, "标的池为空, 本轮跳过全市场同步")
        stage_errors.append(msg)

    # Step 1: 日 K 同步
    #   override_start_date 传入 → 强制 batch 拉取 [override_start_date ~ today] (数据修正)
    #   付费档 + 今天有数据 → 实时行情接口拉一次覆写（1请求全市场）
    #   有历史数据 → batch K-line API 补齐缺口
    #   无任何数据 → batch K-line API 拉首次 1 年
    from datetime import date as _date, timedelta as _td, datetime as _dt
    latest_daily = repo.latest_daily_date()
    # 管道「今天」必须是北京日期: 美西主机 15:35 北京时间仍是本地昨天,
    # date.today() 会把昨日日K当成已齐, 当日官方收盘价永远拉不进来。
    today = cn_today()
    today_exists = latest_daily and latest_daily >= today
    new_daily_days = 0

    # 完整性自愈: 检测最近交易日的盘中快照/缺口 (盘中停机后次日开实时会留下
    # 中午快照, 而下方"今天已有数据→只刷今天"分支会让它永久留存)。
    # 命中 → 本次管道放弃实时覆写分支, 降级为从最早坏日起的范围拉取。
    integrity_issues: list = []
    stale_day: _date | None = None
    etf_stale_day: _date | None = None
    index_stale_day: _date | None = None
    if override_start_date is None:
        try:
            from app.services import data_integrity
            integrity_issues = data_integrity.scan_recent_integrity(
                repo.store.data_dir, today=today,
            )
            if integrity_issues:
                stale_day = data_integrity.earliest_issue_day(integrity_issues, ("kline_daily",))
                etf_stale_day = data_integrity.earliest_issue_day(integrity_issues, ("kline_etf_daily",))
                index_stale_day = data_integrity.earliest_issue_day(integrity_issues, ("kline_index_daily",))
                logger.warning(
                    "integrity: 检测到 %d 个不完整分区(%s), 本次管道改走范围拉取修复",
                    len(integrity_issues), data_integrity.describe_issues(integrity_issues),
                )
        except Exception as e:  # noqa: BLE001
            logger.warning("integrity scan failed (soft, 按无坏数据处理): %s", e)
            integrity_issues = []
    # 日K范围拉取的起点(分支3补缺口/分支4首次/数据修正); 实时增量/跳过时为 None。
    # 供 Step 1.5 除权因子回溯范围对齐: 范围拉取→用日K范围, 非范围→最近N天兜底。
    daily_range_start: _date | None = None
    # 本轮日K批量的健康采集 (P1-2): 零行标的与失败分块分别上报, 分支结束后统一判定。
    daily_zero_rows: list[str] = []
    daily_failed_symbols: list[str] = []
    daily_failed_chunks: list[int] = []

    # A 股日K拉取开关(默认开);关闭时跳过日K同步,保留已有数据。
    # 数据修正(override_start_date)时即使关闭开关也强制拉取 — 修正就是来补数据的。
    pull_a_share = _prefs.get_pipeline_pull_a_share()
    if not universe:
        written_daily = 0
        emit("sync_daily", 45, "已跳过 A 股日K同步(标的池为空)")
        logger.warning("sync_daily: skipped (empty universe)")
    elif not pull_a_share and not override_start_date:
        emit("sync_daily", 45, "已跳过 A 股日K同步(拉取内容未勾选)")
        logger.info("sync_daily: skipped (pipeline_pull_a_share=False)")
    elif override_start_date:
        # 数据修正: 强制用传入日期作起点 batch 拉取, 忽略实时行情覆写分支。
        start_date = override_start_date
        daily_range_start = start_date
        end_date = _daily_window_end(today)
        start_dt = _dt.combine(start_date, _dt.min.time())
        if start_dt > end_date:
            # 盘中手动修正今天: 当日 bar 未收盘, 不允许拉入权威日K。
            written_daily = 0
            emit("sync_daily", 45, f"日K 跳过: {start_date} 盘中尚未收盘")
            logger.info("sync_daily: skip [%s ~ %s] (intraday, not closed yet)",
                        start_date, today)
        else:
            emit("sync_daily", 12, f"获取日K [{start_date} ~ {today}]…")
            logger.info("sync_daily: [%s ~ %s] repair/override", start_date, today)

            def _daily_chunk_progress(cur: int, tot: int) -> None:
                emit("sync_daily", 12 + int(33 * cur / tot),
                     f"日K 批次 {cur}/{tot}", stage_pct=int(100 * cur / tot), skip_log=True)
            written_daily = kline_sync.sync_and_persist_daily_batch(
                universe, repo, capset,
                start_date=start_dt,
                end_date=end_date,
                on_chunk_done=_daily_chunk_progress,
                zero_row_out=daily_zero_rows,
                failed_out=daily_failed_symbols,
                failed_chunks_out=daily_failed_chunks,
            )
            gap_days = (today - start_date).days
            new_daily_days = gap_days
            emit("sync_daily", 45, f"日K 完成,覆盖 {gap_days} 天")
            logger.info("sync_daily: [%s ~ %s] done, %d days", start_date, today, gap_days)
    elif (
        today_exists
        and stale_day is None
        and capset.has(Cap.QUOTE_POOL)
        and _prefs.get_daily_data_provider() == "tickflow"
    ):
        # 付费档:今天有数据(QuoteService 已落盘)→ 实时行情覆写,确保最新。
        # stale_day 非空时禁用本分支: "只刷今天"会让停机日的盘中快照永久留存,
        # 降级到下方 batch 路径从坏日起重拉。
        # free/none 档无 quote.pool 能力,即便今天已有数据(如从 expert 降级),
        # 也降级到下方 batch 路径刷新,避免调用无权限的实时行情接口。
        emit("sync_daily", 12, f"获取日K [{today} ~ {today}] 实时行情…")
        written_daily = kline_sync.sync_daily_by_quotes(repo)
        new_daily_days = 1
        emit("sync_daily", 45, f"日K 完成,{written_daily} 只标的")
        logger.info("sync_daily: [%s ~ %s] live quotes, %d symbols", today, today, written_daily)
    elif latest_daily or stale_day:
        # 有历史 → batch 补齐缺口。
        # 也覆盖"今天已有数据但无实时行情权限(free/none)"的降级场景:
        #   此时 start_date = latest_daily = today,batch 刷新当天日K。
        # 完整性修复场景: start_date = min(本地最新日, 最早坏日) —
        #   today_exists 时 latest_daily=今天, 不取 min 会漏掉坏日。
        start_date = min(d for d in (latest_daily, stale_day) if d is not None)
        daily_range_start = start_date
        end_date = _daily_window_end(today)
        start_dt = _dt.combine(start_date, _dt.min.time())
        if start_dt > end_date:
            # start 落在今天且未收盘 (如只有今天实时分区) → 本轮无可拉交易日。
            written_daily = 0
            emit("sync_daily", 45, f"日K 跳过: {start_date} 盘中尚未收盘")
            logger.info("sync_daily: skip [%s ~ %s] (intraday, not closed yet)",
                        start_date, today)
        else:
            emit("sync_daily", 12, f"获取日K [{start_date} ~ {today}]…")
            logger.info("sync_daily: [%s ~ %s] %s", start_date, today,
                        "refresh today" if today_exists else "gap fill")

            def _daily_chunk_progress(cur: int, tot: int) -> None:
                emit("sync_daily", 12 + int(33 * cur / tot),
                     f"日K 批次 {cur}/{tot}", stage_pct=int(100 * cur / tot), skip_log=True)
            written_daily = kline_sync.sync_and_persist_daily_batch(
                universe, repo, capset,
                start_date=start_dt,
                end_date=end_date,
                on_chunk_done=_daily_chunk_progress,
                zero_row_out=daily_zero_rows,
                failed_out=daily_failed_symbols,
                failed_chunks_out=daily_failed_chunks,
            )
            gap_days = (today - start_date).days
            new_daily_days = gap_days
            emit("sync_daily", 45, f"日K 完成,覆盖 {gap_days} 天")
            logger.info("sync_daily: [%s ~ %s] done, %d days", start_date, today, gap_days)
    else:
        # 首次：无任何数据 → batch 拉 1 年
        start_date = today - _td(days=365)
        daily_range_start = start_date
        emit("sync_daily", 12, f"获取日K [{start_date} ~ {today}]…")
        logger.info("sync_daily: [%s ~ %s] initial fetch", start_date, today)

        def _daily_chunk_progress(cur: int, tot: int) -> None:
            emit("sync_daily", 12 + int(33 * cur / tot),
                 f"日K 批次 {cur}/{tot}", stage_pct=int(100 * cur / tot), skip_log=True)
        written_daily = kline_sync.sync_and_persist_daily_batch(
            universe, repo, capset,
            start_date=_dt.combine(start_date, _dt.min.time()),
            end_date=_daily_window_end(today),
            on_chunk_done=_daily_chunk_progress,
            zero_row_out=daily_zero_rows,
            failed_out=daily_failed_symbols,
            failed_chunks_out=daily_failed_chunks,
        )
        new_daily_days = 365
        emit("sync_daily", 45, "日K 完成")
        logger.info("sync_daily: [%s ~ %s] done", start_date, today)
    if pull_a_share or override_start_date is not None:
        health_error = _daily_batch_health_error(
            total=len(universe),
            zero_rows=len(daily_zero_rows),
            failed_chunks=len(daily_failed_chunks),
            failed_symbols=len(daily_failed_symbols),
            written_daily=written_daily,
        )
        if health_error:
            logger.warning("sync_daily: %s", health_error)
            stage_errors.append(health_error)
    invalidate_data_cache("daily")

    # 完整性修复时删除股票 enriched 的坏分区: 增量重算只算 enriched 里不存在
    # 的日期, 盘中快照日分区已存在(虽是错的), 不删永远不会被重算。删除后
    # Step 2 把这些日期当"新日期"重算 (剩余分区最近 60 天做历史前缀, 窗口 ≤5 天回看充足)。
    repair_start = override_start_date if override_start_date is not None else stale_day
    if repair_start is not None:
        try:
            from app.services.data_integrity import prune_enriched_partitions
            pruned = prune_enriched_partitions(
                repo.store.data_dir, repair_start, "kline_daily_enriched",
            )
            if pruned:
                logger.info("integrity: 已删除 %d 个待重算的 enriched 分区 (≥ %s)", pruned, repair_start)
        except Exception as e:  # noqa: BLE001
            logger.warning("enriched prune failed (soft): %s", e)


    # 单标的新鲜度: 全局 max(date) 会被任一有今日数据的标的"拉高", 掩盖停牌/复牌/
    # 一直拉失败而掉队的个股缺口(全局判据只刷"今天", 永不回补掉队标的的历史缺口)。
    # 这里检测并**可见化**(WARNING + 计入结果), 让掉队标的不再隐形。
    # (自动回补暂不做 —— 需带退市判定, 否则对已退市标的每轮空拉浪费 API 额度。)
    lagging_symbols: list[str] = []
    if pull_a_share and latest_daily:
        try:
            lagging_symbols = repo.symbols_lagging(today, min_gap_days=3)
            if lagging_symbols:
                logger.warning("日K新鲜度: %d 只标的落后 >3 日 (停牌/退市/拉取失败; 样例: %s)",
                               len(lagging_symbols), lagging_symbols[:10])
        except Exception as e:  # noqa: BLE001
            logger.warning("laggard detection failed: %s", e)
            stage_errors.append(f"laggard detection: {e}")

    # 近端仍有成交、但股本断更的股票只记日志。现网 instruments.list_status 全空，
    # 这里的「在市」就是近 30 日日线有成交，不是退市状态列。回测市值直接读这张表，
    # 断更会把市值算低，但告警不能把盘后管道打成失败，也不在这里打外部源。
    try:
        from app.services.shares_backfill import warn_lagging_listed_shares

        warn_lagging_listed_shares(repo.store.data_dir, as_of=today)
    except Exception as e:  # noqa: BLE001
        logger.warning("股本滞后检查失败(不阻断): %s", e)

    # Step 1.5: 同步除权因子 — 范围与日K拉取方式对齐
    #   日K范围拉取(补缺口/首次) → 除权用日K范围 [daily_range_start, now]
    #     首次会覆盖整个日K区间内的历史除权事件; 补缺口天然只增量(起点=latest_daily≈昨天)
    #   日K实时增量/跳过(分支2/分支1) → 除权兜底拉最近 30 天, 补可能遗漏的新除权
    #     (这两类分支不拉历史日K, 除权不能用日K范围, 只能兜底最近几日)
    written_adj = 0
    affected_symbols: list[str] = []
    adj_failed_symbols: list[str] = []
    adj_failed_chunks: list[int] = []
    adj_errors: list[str] = []
    adj_provider = _prefs.get_adj_factor_provider()
    can_sync_adj = capset.has(Cap.ADJ_FACTOR) or adj_provider != "tickflow"
    if can_sync_adj and not universe:
        logger.warning("sync_adj: skipped (empty universe)")
        emit("sync_adj", 50, "除权因子跳过: 标的池为空")
    elif can_sync_adj:
        adj_end = cn_now().replace(tzinfo=None)
        adj_start = _resolve_adj_sync_start(
            repo, daily_range_start=daily_range_start, adj_end=adj_end,
        )
        adj_start_str = adj_start.strftime("%Y-%m-%d")
        adj_end_str = adj_end.strftime("%Y-%m-%d")
        emit("sync_adj", 50, f"获取除权因子 [{adj_start_str} ~ {adj_end_str}]…")
        logger.info("sync_adj: [%s ~ %s] start", adj_start_str, adj_end_str)

        def _adj_chunk_progress(cur: int, tot: int) -> None:
            emit("sync_adj", 50 + int(10 * cur / tot),
                 f"除权因子批次 {cur}/{tot}", stage_pct=int(100 * cur / tot), skip_log=True)
        written_adj, affected_symbols = kline_sync.sync_adj_factor(
            universe, repo, capset,
            start_time=adj_start, end_time=adj_end,
            on_chunk_done=_adj_chunk_progress,
            failed_out=adj_failed_symbols,
            failed_chunks_out=adj_failed_chunks,
            errors_out=adj_errors,
        )
        if adj_failed_chunks:
            if affected_symbols:
                # 部分分块成功时仍刷新视图，避免已写入的因子变更延迟可见。
                _refresh_single_view(repo, "adj_factor")
                logger.warning(
                    "sync_adj: 部分分块成功, %d 只标的因子变更已落盘",
                    len(affected_symbols),
                )
            detail = "; ".join(adj_errors[:3])
            err = (
                f"除权因子同步不完整: {len(adj_failed_chunks)} 个分块失败"
                f"(涉及 {len(adj_failed_symbols)} 只标的)"
                + (f": {detail}" if detail else "")
            )
            logger.error("sync_adj: %s", err)
            stage_errors.append(err)
            emit("sync_adj", 60, f"除权因子同步失败: {len(adj_failed_chunks)} 个分块失败")
        else:
            # P1: 仅当本轮 0 失败分块且 universe 非空才推进独立成功水位为本次截止日。
            try:
                kline_sync.write_adj_sync_watermark(
                    Path(repo.store.data_dir), adj_end.date(),
                )
                logger.info("sync_adj: 同步水位推进至 %s", adj_end.date().isoformat())
            except OSError as e:
                logger.warning("sync_adj: 写入同步水位失败: %s", e)
            if affected_symbols:
                _refresh_single_view(repo, "adj_factor")
                emit("sync_adj", 60, f"除权因子完成,新增 {len(affected_symbols)} 只个股")
                logger.info("sync_adj: [%s ~ %s] done, %d symbols", adj_start_str, adj_end_str, len(affected_symbols))
            else:
                emit("sync_adj", 60, "除权因子完成,无新增")
                logger.info("sync_adj: [%s ~ %s] no new factors", adj_start_str, adj_end_str)
        invalidate_data_cache("adj_factor")
    else:
        skipped.append("sync_adj")
        logger.info("sync_adj skipped: no ADJ_FACTOR capability")

    # Step 2: 计算 enriched
    #   判断策略:
    #     - 首次 (enriched 目录不存在) → 全量
    #     - 往前扩展历史 (新日期 < enriched 已有最早日期) → 全量
    #       前面的除权因子会改变累积因子链,影响后面所有日期的复权价格
    #     - 往后新增日期或已有历史区间内的缺口
    #       → 增量补新区块(所有标的) + 受除权影响个股全日期重算
    #     - 无新日期 + 有新除权因子 → 增量: 只重算受影响个股的全部日期
    #     - 无新日期 + 无变化 → 跳过
    enriched_dir = repo.store.data_dir / "kline_daily_enriched"
    enriched_exists = enriched_dir.exists() and any(enriched_dir.glob("date=*"))
    daily_dir = repo.store.data_dir / "kline_daily"
    daily_days = len(list(daily_dir.glob("date=*"))) if daily_dir.exists() else 0
    prev_enriched_days = len(list(enriched_dir.glob("date=*"))) if enriched_exists else 0

    # 部分分区修复 (#223) + 收盘价过期分区修复: 删除被实时合并提前创建、覆盖不全
    # 或收盘价停留在竞价前快照的 enriched 分区, 让下方计数比较与增量计算把它们
    # 重新当新日期处理 (值级比对以官方日线为准, 实时源不纠错也能自愈)
    if enriched_exists:
        partial_pruned = _prune_partial_enriched_partitions(daily_dir, enriched_dir)
        stale_pruned = _prune_stale_price_partitions(daily_dir, enriched_dir)
        pruned_dates = sorted(set(partial_pruned) | set(stale_pruned))
        if pruned_dates:
            logger.warning(
                "compute_enriched: 发现 %d 个异常 enriched 分区 (覆盖不全 %d / 收盘价过期 %d), "
                "已删除待重算: %s",
                len(pruned_dates), len(partial_pruned), len(stale_pruned),
                ", ".join(pruned_dates[:10]),
            )
            enriched_exists = enriched_dir.exists() and any(enriched_dir.glob("date=*"))
            prev_enriched_days = len(list(enriched_dir.glob("date=*"))) if enriched_exists else 0

    # 判断新日期方向: 找 daily 和 enriched 的日期集合做比较
    forward_incremental = False
    backward_extension = False

    if daily_days > prev_enriched_days and enriched_exists:
        daily_dates = sorted(d.stem.split("=")[1] for d in daily_dir.glob("date=*"))
        enriched_dates = sorted(d.stem.split("=")[1] for d in enriched_dir.glob("date=*"))
        earliest_enriched = enriched_dates[0]
        new_dates = set(daily_dates) - set(enriched_dates)
        if new_dates:
            # 有新日期早于 enriched 最早日期 → 往前扩展
            if any(d < earliest_enriched for d in new_dates):
                backward_extension = True
            # 包含中间被删的异常分区; 没有新增末日也必须补算。
            # 往前扩展仍由下方优先走全量分支。
            forward_incremental = True

    def _enriched_batch_progress(cur: int, tot: int) -> None:
        emit("compute_enriched", 65 + int(23 * cur / tot),
             f"计算指标 批次 {cur}/{tot}", stage_pct=int(100 * cur / tot), skip_log=True)

    if not enriched_exists or backward_extension:
        # 首次 或 往前扩展 → 全量
        emit("compute_enriched", 65, "全量计算 enriched…")
        logger.info("compute_enriched: full rebuild (first=%s, backward=%s, daily=%d, enriched=%d)",
                    not enriched_exists, backward_extension, daily_days, prev_enriched_days)
        written_enriched = run_pipeline(on_batch_done=_enriched_batch_progress)
        new_enriched_days = len(list(enriched_dir.glob("date=*")))
        emit("compute_enriched", 88, f"enriched 完成,覆盖 {new_enriched_days} 天")
        logger.info("compute_enriched: full rebuild done, %d days", new_enriched_days)
    elif forward_incremental:
        # 往后新增日期: 增量补新区块 + 受影响个股全日期重算
        symbols_to_recompute = list(set(affected_symbols)) if affected_symbols else []
        emit("compute_enriched", 65,
             f"增量计算 enriched (新日期 + {len(symbols_to_recompute)} 只个股重算)…"
             if symbols_to_recompute else "增量计算 enriched (新日期)…")
        logger.info("compute_enriched: forward incremental, %d symbols to recompute",
                    len(symbols_to_recompute))
        written_enriched = run_pipeline(
            new_dates_only=True,
            symbols=symbols_to_recompute or None,
            on_batch_done=_enriched_batch_progress,
        )
        new_enriched_days = len(list(enriched_dir.glob("date=*")))
        emit("compute_enriched", 88, f"enriched 完成,覆盖 {new_enriched_days} 天")
        logger.info("compute_enriched: forward incremental done, %d days", new_enriched_days)
    elif affected_symbols:
        # 无新日期,仅除权因子变更 → 只重算受影响个股的全部日期
        emit("compute_enriched", 65, f"增量计算 enriched ({len(affected_symbols)} 只个股)…")
        logger.info("compute_enriched: adj_factor incremental, %d symbols", len(affected_symbols))
        written_enriched = run_pipeline(symbols=affected_symbols, on_batch_done=_enriched_batch_progress)
        emit("compute_enriched", 88, f"enriched 完成,{len(affected_symbols)} 只个股")
    else:
        written_enriched = 0
        logger.info("compute_enriched: skip (no new daily, no adj_factor changes)")
    _refresh_single_view(repo, "kline_enriched")
    invalidate_data_cache("enriched")
    _refresh_candle_patterns(repo.store.data_dir)
    chip_summary = _refresh_chip(repo.store.data_dir)
    if chip_summary.get("rows"):
        logger.info("chip_daily: %s rows on %s", chip_summary.get("rows"), chip_summary.get("date"))

    # Step 2.1: 数据充足性可见化 (#303) — 空库首跑/仅当日实时覆写 1 天的库,
    # 均线/动量/量比等指标暖机不足, 管道各 stage 都"成功"但选股会静默全 0。
    enriched_total_days = warn_if_enriched_too_thin(repo.store.data_dir)

    # Step 2.3: 指数 / ETF 同步 — 物理分开存储；ETF 可复权，指数不复权。
    written_index_daily = 0
    written_etf_daily = 0
    index_count = 0
    etf_count = 0
    etf_adj_symbols = 0
    pull_index = _prefs.get_pipeline_pull_index()
    pull_etf = _prefs.get_pipeline_pull_etf()

    if capset.has(Cap.KLINE_DAILY_BATCH) and (pull_index or pull_etf):
        _types = []
        if pull_index:
            _types.append("指数")
        if pull_etf:
            _types.append("ETF")
        emit("sync_index", 88, f"同步{'+'.join(_types)}日K…")
        # 子阶段进度分配: 88.0(开始) → 89.0(完成), 指数占前半, ETF 占后半
        try:
            if pull_index:
                emit("sync_index", 88, "同步指数维表…")
                index_count = index_sync.sync_index_instruments(repo, pull_index=True, pull_etf=False)
                emit("sync_index", 88, f"指数维表完成,{index_count} 只")
                index_dir = repo.store.data_dir / "kline_index_enriched"
                index_dates = sorted(
                    d.name[5:] for d in index_dir.glob("date=*")
                    if d.is_dir() and d.name.startswith("date=")
                ) if index_dir.exists() else []
                # 数据修正模式下用传入起点; 否则用本地指数最新日期补到今天;
                # 完整性修复时起点再提前到最早坏日 (实时写过今天的指数分区时,
                # "最新日期=今天"会让停机日的快照/缺口永久留存)
                if override_start_date:
                    index_start = override_start_date
                else:
                    index_start = _date.fromisoformat(index_dates[-1]) if index_dates else today - _td(days=365)
                if index_stale_day is not None and index_start > index_stale_day:
                    index_start = index_stale_day

                index_failed_chunks: list[int] = []
                index_start_dt = _dt.combine(index_start, _dt.min.time())
                index_end_dt = _daily_window_end(today)
                if index_start_dt > index_end_dt:
                    emit("sync_index", 88, f"指数日K跳过: {index_start} 盘中尚未收盘")
                else:
                    def _index_chunk(cur: int, tot: int) -> None:
                        emit("sync_index", 88, f"指数日K批次 {cur}/{tot}",
                             stage_pct=int(100 * cur / tot) if tot else 100, skip_log=cur < tot)

                    written_index_daily = index_sync.sync_and_persist_index_daily(
                        repo,
                        capset,
                        start_date=index_start_dt,
                        end_date=index_end_dt,
                        on_chunk_done=_index_chunk,
                        failed_chunks_out=index_failed_chunks,
                    )
                    if index_failed_chunks:
                        msg = f"指数日K批量同步不完整: {len(index_failed_chunks)} 个分块上游请求失败"
                        logger.warning("%s", msg)
                        stage_errors.append(msg)
                emit("sync_index", 88, f"指数日K完成,{written_index_daily} 行")
                invalidate_data_cache("index_instruments")
                invalidate_data_cache("index_daily")
                invalidate_data_cache("index_enriched")

            if pull_etf:
                emit("sync_index", 88, "同步 ETF 维表…")
                etf_count = index_sync.sync_etf_instruments(repo)
                emit("sync_index", 88, f"ETF 维表完成,{etf_count} 只")
                etf_symbols: list[str] = []
                etf_inst = repo.get_etf_instruments()
                if not etf_inst.is_empty() and "symbol" in etf_inst.columns:
                    etf_symbols = sorted(set(etf_inst["symbol"].to_list()))
                if etf_symbols:
                    try:
                        emit("sync_index", 88, "同步 ETF 除权因子…")
                        # 全量最多每周一次，且不打腾讯、不把全部收盘读进内存。
                        # 缺价或新浪空表的代码保留旧行，次日只重试这些代码。
                        outcome = index_sync.sync_etf_adj_factor_if_due(
                            etf_symbols,
                            repo,
                            capset,
                        )
                        if outcome.skipped:
                            emit("sync_index", 88, "ETF 除权因子本周已同步, 跳过")
                        else:
                            etf_adj_symbols = len(outcome.affected)
                            emit(
                                "sync_index", 88,
                                f"ETF 除权因子完成,{etf_adj_symbols} 只"
                                + (f", {len(outcome.failed)} 只保留旧值" if outcome.failed else ""),
                            )
                    except Exception as e:  # noqa: BLE001
                        logger.warning("ETF adj_factor skipped: %s", e)
                        stage_errors.append(f"ETF adj_factor: {e}")
                etf_dir = repo.store.data_dir / "kline_etf_enriched"
                etf_dates = sorted(
                    d.name[5:] for d in etf_dir.glob("date=*")
                    if d.is_dir() and d.name.startswith("date=")
                ) if etf_dir.exists() else []
                etf_start = _date.fromisoformat(etf_dates[-1]) if etf_dates else today - _td(days=365)
                # 同指数: 完整性修复时把 ETF 起点提前到最早坏日
                if etf_stale_day is not None and etf_start > etf_stale_day:
                    etf_start = etf_stale_day

                etf_failed_chunks: list[int] = []
                etf_start_dt = _dt.combine(etf_start, _dt.min.time())
                etf_end_dt = _daily_window_end(today)
                if etf_start_dt > etf_end_dt:
                    emit("sync_index", 88, f"ETF 日K跳过: {etf_start} 盘中尚未收盘")
                else:
                    def _etf_chunk(cur: int, tot: int) -> None:
                        emit("sync_index", 88, f"ETF 日K批次 {cur}/{tot}",
                             stage_pct=int(100 * cur / tot) if tot else 100, skip_log=cur < tot)

                    written_etf_daily = index_sync.sync_and_persist_etf_daily(
                        repo,
                        capset,
                        start_date=etf_start_dt,
                        end_date=etf_end_dt,
                        on_chunk_done=_etf_chunk,
                        failed_chunks_out=etf_failed_chunks,
                    )
                    if etf_failed_chunks:
                        msg = f"ETF 日K批量同步不完整: {len(etf_failed_chunks)} 个分块上游请求失败"
                        logger.warning("%s", msg)
                        stage_errors.append(msg)
                emit("sync_index", 88, f"ETF 日K完成,{written_etf_daily} 行")
                invalidate_data_cache("etf_instruments")
                invalidate_data_cache("etf_daily")

            repo.refresh_index_views()
            emit(
                "sync_index",
                89,
                f"同步完成,指数 {index_count} 只/{written_index_daily} 行, ETF {etf_count} 只/{written_etf_daily} 行"
                + (f", ETF复权 {etf_adj_symbols} 只" if etf_adj_symbols else ""),
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("sync_index/etf failed: %s", e)
            emit("sync_index", 89, f"指数/ETF同步失败:{e}")
            stage_errors.append(f"index/etf sync: {e}")
    else:
        skipped.append("sync_index")

    # Step 2.5: 分钟 K 同步(可选) — 未启用或无 capability 时静默跳过(不 emit)
    from app.services import preferences
    minute_on = preferences.get_minute_sync_enabled()
    minute_days = preferences.get_minute_sync_days()
    written_minute = 0
    if minute_on and capset.has(Cap.KLINE_MINUTE_BATCH):
        minute_start = today - _td(days=minute_days)
        emit("sync_minute", 90, f"获取分钟K [{minute_start} ~ {today}]…")
        logger.info("sync_minute: [%s ~ %s] start", minute_start, today)
        minute_symbols = _resolve_minute_symbols(capset, repo)
        def _minute_chunk_progress(cur: int, tot: int, seg_label: str = "") -> None:
            emit("sync_minute", 90 + int(3 * cur / tot),
                 f"分钟K 批次 {cur}/{tot}" + (f" [{seg_label}]" if seg_label else ""),
                 stage_pct=int(100 * cur / tot), skip_log=True)
        written_minute = kline_sync.sync_and_persist_minute(
            minute_symbols, repo, capset, days=minute_days,
            on_chunk_done=_minute_chunk_progress,
        )
        minute_dir = repo.store.data_dir / "kline_minute"
        minute_cover_days = len(list(minute_dir.glob("date=*"))) if minute_dir.exists() else 0
        emit("sync_minute", 93, f"分钟K完成,覆盖 {minute_cover_days} 天")
        logger.info("sync_minute: [%s ~ %s] done, %d days", minute_start, today, minute_cover_days)
        invalidate_data_cache("minute")
    else:
        skipped.append("sync_minute")
        if minute_on:
            logger.info("sync_minute skipped: no KLINE_MINUTE_BATCH capability")
        else:
            logger.info("sync_minute skipped: user disabled")

    # Step 2.55: 当日分钟口径轻量复核 — 只读当日 1 天分钟分区与日K锚点,
    # 更新按日 sidecar 的 caliber_ok/caliber_note (软失败不阻断盘后日K主流程)。
    try:
        from app.services import minute_caliber

        minute_caliber.audit_day_and_update_sidecar(repo.store.data_dir, today)
    except Exception as e:  # noqa: BLE001
        logger.warning("minute caliber audit failed (soft): %s", e)

    # Step 2.6: 市场环境(regime) 增量计算 — enriched 已就绪后聚合环境指标。
    # 双检测(缺口+stale), 自动补算遗漏/被覆写的日。软失败: 不阻断主管道。
    # 默认关闭: regime 是本地聚合计算(非拉取), 首次/regime 表为空时需全量回填
    # 多日, 内存与耗时较高。用户可在数据页「市场环境」卡片设置里开启自动计算,
    # 或直接在该页面点「重算」手动触发(不受此开关影响)。
    regime_days = 0
    from app.services import preferences as _prefs_regime
    if not _prefs_regime.get_pipeline_regime_enabled():
        skipped.append("regime")
        logger.info("compute_regime skipped: user disabled (pipeline_regime_enabled=False)")
    else:
        try:
            emit("compute_regime", 90, "计算市场环境…")
            from app.services import regime_builder

            # 增量入口自己会在口径漂移时拒绝补算(返回空表)。这里先读一次结论, 好让
            # 管道把它记成"跳过的原因", 而不是安静地显示"市场环境 0 天"。
            caliber_blocked = False
            try:
                from app.services import regime_caliber

                _caliber = regime_caliber.check_caliber(repo.store.data_dir)
                caliber_blocked = not _caliber["match"] and _caliber["reason"] == "changed"
                if caliber_blocked:
                    logger.warning(
                        "compute_regime 跳过: %s — 需要 POST /api/regime/recompute 全量重算",
                        regime_caliber.describe_drift(_caliber),
                    )
            except Exception as e:  # noqa: BLE001
                # 自检本身失败时不要拦: 让 compute_regime_incremental 自己判断,
                # 它那边还有一道同样的检查。
                logger.warning("regime caliber 检查失败(忽略, 交给增量入口判断): %s", e)

            new_regime = regime_builder.compute_regime_incremental(repo, repo.store.data_dir)
            regime_days = new_regime.height if not new_regime.is_empty() else 0
            if regime_days:
                regime_builder.clear_regime_rows_cache()
                logger.info("compute_regime: %d days", regime_days)
            if caliber_blocked:
                skipped.append("regime_caliber_drift")
                emit("compute_regime", 92, "市场环境口径已变更, 需全量重算")
            else:
                emit("compute_regime", 92, f"市场环境 {regime_days} 天")
            # 阶段切换推送监控通知 (软失败, 不影响管道): 末两日阶段不同 = 今日发生切换。
            # 切入退潮/冰点为风险信号, 用 warn 级别; 其余 info。
            if regime_days:
                try:
                    _push_phase_change_alert(repo.store.data_dir)
                except Exception as e:
                    logger.warning("phase change alert failed (soft): %s", e)
        except Exception as e:  # noqa: BLE001
            logger.warning("compute_regime failed (soft): %s", e)
            stage_errors.append(f"compute_regime: {e}")
            skipped.append("regime")

    # Step 2.7: 市场主线(概念/行业涨停梯队聚合) 增量计算 — regime 同开关。
    # 只窄扫连板 >=1 的行, 增量通常 1 天, 开销可忽略。软失败: 不阻断主管道。
    mainline_rows = 0
    if not _prefs_regime.get_pipeline_regime_enabled():
        skipped.append("mainline")
    else:
        try:
            emit("compute_mainline", 93, "计算市场主线…")
            from app.services import market_mainline
            for _kind in ("concept", "industry"):
                rows = market_mainline.compute_mainline_incremental(
                    repo, repo.store.data_dir, kind=_kind
                )
                mainline_rows += rows.height if not rows.is_empty() else 0
            if mainline_rows:
                logger.info("compute_mainline: %d rows", mainline_rows)
            emit("compute_mainline", 94, f"市场主线 {mainline_rows} 行")
        except Exception as e:
            logger.warning("compute_mainline failed (soft): %s", e)
            stage_errors.append(f"compute_mainline: {e}")
            skipped.append("mainline")

    # Step 2.8: 模拟盘结算: 顺延单按当日开盘/收盘撮合 → 除权调整 → 定版净值。
    # 幂等: 重跑同日不会重复成交/二次除权 (订单状态与 corp_action 台账守卫)。
    # 必须在日K/除权同步之后, 才能读到当日 raw OHLC 与因子。核心账务不受
    # 「市场环境」等可选开关控制, 恒运行 (开销可忽略); 软失败不阻断主管道。
    paper_summary: dict = {}
    try:
        emit("paper_settle", 94, "模拟盘结算…")
        from app.strategy import paper as paper_trading
        # 逐账户结算 (账户间订单/台账隔离), 汇总合并供日志与结果展示
        totals = {"filled": 0, "expired": 0, "corp_actions": 0, "nav": None, "accounts": []}
        for acc_id in paper_trading.list_account_ids(repo.store.data_dir):
            s = paper_trading.settle_day(repo.store.data_dir, today.isoformat(), account_id=acc_id)
            totals["filled"] += s.get("filled", 0)
            totals["expired"] += s.get("expired", 0)
            totals["corp_actions"] += s.get("corp_actions", 0)
            if s.get("nav") is not None:
                totals["nav"] = s["nav"]
            totals["accounts"].append({"account": acc_id, **{k: s.get(k) for k in ("filled", "expired", "corp_actions")}})
        paper_summary = totals
        if paper_summary.get("filled") or paper_summary.get("corp_actions"):
            logger.info("paper_settle: %s", paper_summary)
        # 结算成交留痕 (V3): next_open/close 单的成交发生在盘后管道内, 盘中钩子
        # 覆盖不到; 管道无 SSE 广播器, 这里补 alert_store 留痕进监控中心即可见。
        if totals["filled"]:
            try:
                from app.services import alert_store
                settle_events = []
                for acc_id in paper_trading.list_account_ids(repo.store.data_dir):
                    settle_events.extend(paper_trading.day_fill_events(
                        repo.store.data_dir, today.isoformat(), account_id=acc_id))
                if settle_events:
                    alert_store.append_many(repo.store.data_dir, settle_events)
            except Exception as e:
                logger.warning("模拟盘结算成交留痕失败: %s", e)
        emit("paper_settle", 94, "模拟盘结算完成")
    except Exception as e:
        logger.warning("paper_settle failed (soft): %s", e)
        stage_errors.append(f"paper_settle: {e}")

    # Step 3: 刷新视图
    emit("refresh_views", 95, "刷新 DuckDB 视图…")
    _refresh_views(repo)

    emit("done", 100, "完成")
    invalidate_data_cache(None)  # 兜底:全清

    result = {
        "universe_size": len(universe),
        "daily_days": new_daily_days,
        "adj_factor_symbols": len(affected_symbols),
        "adj_factor_failed_chunks": len(adj_failed_chunks),
        "adj_factor_failed_symbols": len(adj_failed_symbols),
        "adj_factor_errors": adj_errors[:10],
        "enriched_days": written_enriched,
        "chip_rows": chip_summary.get("rows", 0),
        "chip_date": chip_summary.get("date"),
        "index_count": index_count,
        "index_daily_rows": written_index_daily,
        "etf_count": etf_count,
        "etf_daily_rows": written_etf_daily,
        "etf_adj_factor_symbols": etf_adj_symbols,
        "minute_rows": written_minute,
        "regime_days": regime_days,
        "mainline_rows": mainline_rows,
        "paper_settle": paper_summary,
        "lagging_symbols": len(lagging_symbols),
        "enriched_total_days": enriched_total_days,
        "integrity_repair_from": repair_start.isoformat() if repair_start else None,
        "integrity_issues": len(integrity_issues),
        "skipped_stages": skipped,
        "stage_errors": stage_errors,
    }

    # 有阶段软失败: 进度协议已走完(done/100, 前端进度条正常收尾), 但数据可能陈旧,
    # 抛出让上层 job_store 把终态标记为 failed —— 不再"部分失败却报成功"。
    if stage_errors:
        raise PipelineStageError(stage_errors, instrument_error=instrument_error)

    return result


def run_adj_factor_sync(
    repo: KlineRepository,
    capset: CapabilitySet,
    on_progress: ProgressCb | None = None,
) -> dict:
    """独立同步除权因子(数据页单独按钮)。

    与盘后管道 Step 1.5 的差异: 管道只拉日K范围或 15 天兜底窗口;
    这里 start_time=None 拉**全历史** —— 用于切换数据源后的因子修复、
    以及事件明细列扩表后的存量回填 (明细回填不改变 ex_factor,
    sync_adj_factor 的变化判定不会因此触发 enriched 重算)。

    下游联动与管道同语义: adj_factor 视图刷新 → 受影响个股 enriched
    局部重算(全部日期) → kline_enriched 视图刷新 → 两表缓存失效。
    enriched 尚未构建时跳过重算 (全量计算是盘后管道的职责)。
    """
    from datetime import datetime

    emit = on_progress or _noop
    adj_provider = _prefs.get_adj_factor_provider()
    if not (capset.has(Cap.ADJ_FACTOR) or adj_provider != "tickflow"):
        return {
            "adj_factor_symbols": 0,
            "adj_written": 0,
            "enriched_days": 0,
            "skipped_stages": ["sync_adj"],
            "reason": "无可用除权因子数据源",
        }

    emit("resolve_universe", 5, "解析标的池…")
    universe = _resolve_universe(capset, repo)
    emit("resolve_universe", 10, f"标的池规模:{len(universe)} 只")
    if not universe:
        msg = (
            "标的池为空: CN_Equity_A 全市场池不可用且本地 instruments 回退不足, "
            "已中止除权因子同步"
        )
        logger.error("standalone adj sync: %s", msg)
        raise PipelineStageError([msg])

    def _adj_chunk_progress(cur: int, tot: int) -> None:
        emit("sync_adj", 10 + int(55 * cur / tot),
             f"除权因子批次 {cur}/{tot}", stage_pct=int(100 * cur / tot), skip_log=True)

    # 按需窗口: 钳到本地日K起点。前复权里早于任一根已存K线的事件在
    # cum/total 两侧同时出现、恰好抵消, 对所有已存价格零影响 (见
    # indicators.pipeline._apply_adj_factor) — 拉它们只会为远古事件
    # 逐只回补历史K线, 全市场一次曾多花 ~15 分钟。
    store_min = repo.earliest_daily_date()
    start = datetime(store_min.year, store_min.month, store_min.day) if store_min else None
    window_label = f"自 {store_min.isoformat()}" if store_min else "全历史"
    logger.info(
        "standalone adj sync: %d symbols, event window %s",
        len(universe), window_label,
    )
    emit("sync_adj", 10, f"获取除权因子 [{window_label}, {len(universe)} 只]…")
    adj_failed_symbols: list[str] = []
    adj_failed_chunks: list[int] = []
    adj_errors: list[str] = []
    adj_end = cn_now().replace(tzinfo=None)
    written_adj, affected = kline_sync.sync_adj_factor(
        universe, repo, capset,
        start_time=start, end_time=adj_end,
        on_chunk_done=_adj_chunk_progress,
        failed_out=adj_failed_symbols,
        failed_chunks_out=adj_failed_chunks,
        errors_out=adj_errors,
    )
    affected = sorted(set(affected))
    _refresh_single_view(repo, "adj_factor")
    if not adj_failed_chunks and universe:
        try:
            kline_sync.write_adj_sync_watermark(Path(repo.store.data_dir), adj_end.date())
        except OSError as e:
            logger.warning("standalone adj sync: 写入同步水位失败: %s", e)
    failure_message: str | None = None
    if adj_failed_chunks:
        detail = "; ".join(adj_errors[:3])
        failure_message = (
            f"除权因子同步不完整: {len(adj_failed_chunks)} 个分块失败"
            f"(涉及 {len(adj_failed_symbols)} 只标的)"
            + (f": {detail}" if detail else "")
        )
        logger.error("standalone adj sync: %s", failure_message)
        emit("sync_adj", 65,
             f"除权因子同步失败: {len(adj_failed_chunks)} 个分块失败")
    else:
        emit("sync_adj", 65,
             f"除权因子完成,新增 {written_adj} 行,因子变更 {len(affected)} 只")
    invalidate_data_cache("adj_factor")

    # enriched 局部重算: 与管道「无新日期 + 有新除权因子」分支同语义 (只重算受影响个股)
    enriched_dir = repo.store.data_dir / "kline_daily_enriched"
    enriched_exists = enriched_dir.exists() and any(enriched_dir.glob("date=*"))
    written_enriched = 0
    if affected and enriched_exists:
        def _enriched_batch_progress(cur: int, tot: int) -> None:
            emit("compute_enriched", 65 + int(30 * cur / tot),
                 f"计算指标 批次 {cur}/{tot}", stage_pct=int(100 * cur / tot), skip_log=True)

        emit("compute_enriched", 65, f"增量计算 enriched ({len(affected)} 只个股)…")
        logger.info("compute_enriched: adj_factor incremental (standalone), %d symbols", len(affected))
        written_enriched = run_pipeline(symbols=affected, on_batch_done=_enriched_batch_progress)
        _refresh_single_view(repo, "kline_enriched")
        emit("compute_enriched", 95, f"enriched 完成,{len(affected)} 只个股")
        invalidate_data_cache("enriched")
        _refresh_candle_patterns(repo.store.data_dir)
    elif affected:
        logger.info("standalone adj sync: enriched 未构建, 跳过局部重算 (交由盘后管道全量计算)")

    emit("done", 100, "完成")
    result = {
        "universe_size": len(universe),
        "adj_written": written_adj,
        "adj_factor_symbols": len(affected),
        "adj_failed_chunks": len(adj_failed_chunks),
        "adj_failed_symbols": len(adj_failed_symbols),
        "adj_errors": adj_errors[:10],
        "enriched_days": written_enriched,
        "skipped_stages": [],
    }
    if failure_message is not None:
        raise PipelineStageError([failure_message])
    return result


def warn_if_enriched_too_thin(data_dir: Path) -> int:
    """enriched 总覆盖天数; 低于常见指标暖机窗口时 WARN 引导全量回填 (#303)。

    返回天数供管道 result 上报。目录列举 O(天数), 不在热路径。
    """
    from app.services.screener import MIN_INDICATOR_WARMUP_DAYS, enriched_history_days

    days = enriched_history_days(data_dir)
    if days < MIN_INDICATOR_WARMUP_DAYS:
        logger.warning(
            "enriched 仅覆盖 %d 个交易日 (<%d): 指标暖机不足, 选股可能全部 0 命中且无提示 — "
            "建议全量回填 (同步标的维表 → 日K批量同步(带后缀符号) → 重算 enriched)",
            days, MIN_INDICATOR_WARMUP_DAYS,
        )
    return days


def _refresh_views(repo: KlineRepository) -> None:
    """刷新所有 DuckDB 视图 —— 委托给 repository 的唯一权威实现 rebuild_views()。"""
    repo.rebuild_views()


def _refresh_single_view(repo: KlineRepository, name: str) -> None:
    """刷新单个 DuckDB 视图。"""
    d = repo.store.data_dir.as_posix()
    paths = {
        "kline_daily": f"{d}/kline_daily/**/*.parquet",
        "kline_enriched": f"{d}/kline_daily_enriched/**/*.parquet",
        "kline_index_daily": f"{d}/kline_index_daily/**/*.parquet",
        "kline_index_enriched": f"{d}/kline_index_enriched/**/*.parquet",
        "kline_etf_daily": f"{d}/kline_etf_daily/**/*.parquet",
        "kline_etf_enriched": f"{d}/kline_etf_enriched/**/*.parquet",
        "kline_etf_minute": f"{d}/kline_etf_minute/**/*.parquet",
        "kline_minute": f"{d}/kline_minute/**/*.parquet",
        "adj_factor": f"{d}/adj_factor/**/*.parquet",
        "adj_factor_etf": f"{d}/adj_factor_etf/**/*.parquet",
        "instruments": f"{d}/instruments/**/*.parquet",
        "instruments_index": f"{d}/instruments_index/**/*.parquet",
        "instruments_etf": f"{d}/instruments_etf/**/*.parquet",
    }
    path = paths.get(name)
    if not path:
        return
    try:
        repo.db.execute(
            f"CREATE OR REPLACE VIEW {name} AS "
            f"SELECT * FROM read_parquet('{path}', union_by_name=true)"
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("refresh view %s failed: %s", name, e)


def _resolve_minute_symbols(capset: CapabilitySet, repo=None) -> list[str]:
    """分钟 K 同步标的 — 与日K共用同一标的池。"""
    return _resolve_universe(capset, repo)


def _refresh_instruments_view(repo: KlineRepository) -> None:
    """单独刷新 instruments 视图。"""
    d = repo.store.data_dir.as_posix()
    try:
        repo.db.execute(
            f"CREATE OR REPLACE VIEW instruments AS "
            f"SELECT * FROM read_parquet('{d}/instruments/**/*.parquet', union_by_name=true)"
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("refresh instruments view failed: %s", e)


def _push_phase_change_alert(data_dir) -> None:
    """情绪周期阶段切换 → 推送监控通知(SSE toast + 监控中心)。

    阶段切换(如 退潮→冰点)是重要的市场信号, 原先只有打开市场环境页才能看到。
    复用 quote_service.push_alerts 广播通道; 未发生切换静默返回。
    """
    from app.services.market_phase import PHASE_LABELS
    from app.services.regime_builder import latest_phase_transition

    tr = latest_phase_transition(data_dir)
    if not tr:
        return
    prev, cur, d = tr
    msg = f"情绪周期阶段切换: {PHASE_LABELS.get(prev, prev)} → {PHASE_LABELS.get(cur, cur)} ({d})"
    severity = "warn" if cur in ("ebb", "ice") else "info"
    app_state = _get_app_state()
    qs = getattr(app_state, "quote_service", None) if app_state else None
    if qs:
        qs.push_alerts([{
            "source": "market",
            "type": "phase_change",
            "message": msg,
            "severity": severity,
        }])
    logger.info("phase change alert: %s (severity=%s)", msg, severity)


def _run_tracked(fn, job_label: str) -> bool:
    """调度触发时包装 JobStore 跟踪，确保同步历史有记录。

    单飞: 若已有活跃(pending∨running)任务(手动同步中), 本次调度直接跳过, 不并发。
    重任务执行槽: 再挡一层僵尸并发(reap 后线程仍活时不得并行写 parquet)。
    返回 True 仅表示任务已成功并且执行槽已释放。
    """
    from app.services.pipeline_jobs import JobCancelledError, job_store, release_run_slot, run_with_capacity, try_acquire_run_slot

    job_id, is_new = job_store.create()
    if not is_new:
        logger.info("scheduled %s 跳过: 已有活跃任务在运行 (job_id=%s)", job_label, job_id)
        return False
    if not try_acquire_run_slot(job_id):
        logger.warning("scheduled %s 跳过: 重任务执行槽被占用(疑似上次任务卡死)", job_label)
        job_store.fail(job_id, f"scheduled {job_label} skipped: 已有数据任务在运行")
        return False

    def progress(stage: str, pct: int, msg: str, stage_pct: int | None = None,
                 skip_log: bool = False) -> None:
        job_store.progress(job_id, stage, pct, msg, stage_pct=stage_pct, skip_log=skip_log)

    succeeded = False
    try:
        result = run_with_capacity(job_id, lambda: fn(on_progress=progress))
        job_store.succeed(job_id, result)
        succeeded = True
        logger.info("scheduled %s completed: job_id=%s", job_label, job_id)
    except JobCancelledError:
        # 已由 terminate() 标记失败(卡死/手动取消), 拉取线程在分块回调处自行退出
        logger.warning("scheduled %s cancelled: job_id=%s", job_label, job_id)
    except instrument_sync.InstrumentSyncError as exc:
        logger.warning("scheduled %s failed: %s", job_label, exc)
        job_store.fail(job_id, str(exc))
    except PipelineStageError as exc:
        # 保留全部阶段错误（与手动 /api/pipeline/run 一致），并脱敏潜在凭证片段。
        logger.exception("scheduled %s failed: job_id=%s", job_label, job_id)
        job_store.fail(
            job_id,
            exc.sanitized_message() or f"scheduled {job_label} failed",
            stage=exc.failed_stage,
        )
    except Exception:
        logger.exception("scheduled %s failed: job_id=%s", job_label, job_id)
        job_store.fail(job_id, f"scheduled {job_label} failed")
    finally:
        release_run_slot(job_id)
    return succeeded


def _scheduled_pipeline_task(pipeline_fn) -> None:
    """Run weekly mining only after the tracked daily pipeline has fully succeeded."""
    if not _run_tracked(pipeline_fn, "daily_pipeline"):
        return
    try:
        from app.services.mining_schedule import run_weekly_mining

        result = run_weekly_mining(_get_app_state())
        logger.info("scheduled mining result: %s", result)
    except Exception:
        logger.exception("scheduled mining enqueue failed; daily pipeline remains succeeded")


def _scheduled_st_history_incremental(repo) -> None:
    """工作日 18:50 ST 区间安全增量: 独立 job_store 跟踪, 失败隔离不牵连其他调度。"""
    try:
        from app.services import st_history_sync

        if not st_history_sync.enabled():
            logger.info(
                "scheduled st_history_incremental skipped: disabled "
                "(ST_HISTORY_SYNC_ENABLED=0 或测试进程)"
            )
            return

        def _task(on_progress=None):
            emit = on_progress or _noop
            emit("sync_st_history", 5, "同步 ST 区间增量…")
            store = getattr(repo, "store", None)
            data_dir = Path(getattr(store, "data_dir", settings.data_dir))
            written = st_history_sync.sync_st_history_incremental(
                data_dir, days=ST_HISTORY_INCREMENTAL_DAYS,
            )
            result = {"st_history_intervals": written}
            emit("done", 100, f"ST 区间增量同步完成,{written} 行")
            return result

        _run_tracked(_task, ST_HISTORY_JOB_ID)
    except Exception:  # 独立调度失败绝不影响其他调度器/盘后主管道
        logger.exception("scheduled st_history_incremental failed (isolated)")


# ================================================================
# 定时复盘 (AI 大盘复盘报告)
# ================================================================

REVIEW_JOB_ID = "scheduled_review"


async def _run_scheduled_review(repo) -> None:
    """定时复盘 job: 流式生成复盘 → 实时推 SSE(开着页面可见) → 落盘归档 → 推飞书。

    与手动「生成复盘」体验一致: 流式事件经 quote_service.push_review_event →
    /api/intraday/stream 的 review_progress 事件 → 前端 reviewStore, 用户开着复盘页
    即可看到报告边生成边显示, 切走再回来也能看到生成中/已生成。
    LLM 偶发断流(peer closed connection)时自动重试最多 2 次。
    任何异常都吞掉只记日志, 绝不影响调度器主循环。
    """
    import json

    try:
        from app.services import market_recap_reports
        from app import secrets_store as ss

        # AI Key 未配置时跳过(避免每日报错刷日志)
        if not ss.get_ai_key():
            logger.info("scheduled review skipped: AI key not configured")
            return

        app_state = _get_app_state()
        quote_service = getattr(app_state, "quote_service", None) if app_state else None
        depth_service = getattr(app_state, "depth_service", None) if app_state else None

        content, meta = await _stream_review_with_retry(repo, quote_service, depth_service)
        if not content:
            logger.warning("scheduled review produced no content (meta=%s)", meta)
            # 通知前端进入 error 态(若有页面在听)
            if quote_service:
                quote_service.push_review_event(json.dumps(
                    {"type": "error", "message": "复盘生成失败,请稍后手动重试"},
                    ensure_ascii=False))
            return

        # 落盘: 与手动生成完全相同的归档格式
        market_recap_reports.save_report({
            "as_of": meta.get("as_of"),
            "focus": "",
            "content": content,
            "summary": meta.get("summary", ""),
            "emotion_score": meta.get("emotion_score"),
            "emotion_label": meta.get("emotion_label", ""),
        })
        logger.info("scheduled review saved: as_of=%s", meta.get("as_of"))

        # 通知前端: 生成完成且已归档(archived=true 让前端只刷新列表, 不重复归档)
        if quote_service:
            quote_service.push_review_event(json.dumps(
                {"type": "done", "archived": True}, ensure_ascii=False))

        # 推送门控: review_push_mode=manual 时定时复盘只归档不推送,
        # 由用户对当日报告显式确认后才推; auto 时保持既有自动推送行为。
        # 失败静默降级, 不影响已归档的报告。
        if _prefs.get_review_push_mode() == "auto":
            _maybe_push_review(content, meta)
    except Exception as e:  # noqa: BLE001
        logger.exception("scheduled review failed: %s", e)
        # 兜底: 异常时通知前端停止「生成中」状态, 避免页面卡在 streaming
        try:
            app_state = _get_app_state()
            qs = getattr(app_state, "quote_service", None) if app_state else None
            if qs:
                import json as _json
                qs.push_review_event(_json.dumps(
                    {"type": "error", "message": "复盘生成异常,请稍后手动重试"},
                    ensure_ascii=False))
        except Exception:  # noqa: BLE001
            pass


async def _stream_review_with_retry(repo, quote_service, depth_service) -> tuple[str, dict]:
    """流式生成复盘, 每个事件推 SSE + 累积内容。LLM 断流时最多重试 2 次。

    返回 (content, meta)。重试时推一个 retry 事件让前端清空已累积内容重新开始。
    成功(收到 done/无 error)或耗尽重试后返回。
    """
    import asyncio
    import json
    from app.services.market_recap import recap_market_stream

    max_attempts = 3  # 初次 + 2 次重试
    last_meta: dict = {}
    content_parts: list[str] = []

    for attempt in range(1, max_attempts + 1):
        content_parts = []  # 每次重试重新累积
        failed = False
        try:
            async for evt_json in recap_market_stream(repo, quote_service, depth_service):
                evt = json.loads(evt_json)
                t = evt.get("type")

                # 推给前端(让开着页面的用户实时看到, 与手动一致)
                if quote_service:
                    quote_service.push_review_event(evt_json)

                if t == "meta":
                    last_meta = evt
                elif t == "delta" and evt.get("content"):
                    content_parts.append(evt["content"])
                elif t == "error":
                    failed = True
                    logger.warning("scheduled review stream error (attempt %d/%d): %s",
                                   attempt, max_attempts, evt.get("message"))
                    break  # 触发重试
                elif t == "done":
                    # 正常完成
                    return "".join(content_parts), last_meta
            # 流自然结束(无 done 事件)且有内容, 视为成功
            if content_parts and not failed:
                return "".join(content_parts), last_meta
        except Exception as e:  # noqa: BLE001
            # LLM 断流等异常(httpx.RemoteProtocolError)落到这里
            failed = True
            logger.warning("scheduled review stream exception (attempt %d/%d): %s",
                           attempt, max_attempts, e)

        # 失败: 决定是否重试
        if attempt < max_attempts:
            logger.info("scheduled review retrying in 3s (attempt %d → %d)", attempt, attempt + 1)
            # 通知前端: 即将重试, 清空已累积内容重新开始
            if quote_service:
                quote_service.push_review_event(json.dumps(
                    {"type": "retry", "attempt": attempt + 1}, ensure_ascii=False))
            await asyncio.sleep(3)

    # 耗尽重试, 返回已累积内容(可能为空)和最后 meta
    return "".join(content_parts), last_meta


def _maybe_push_review(content: str, meta: dict) -> None:
    """复盘报告归档后, 按 review_push_channels 选定的外部工具逐个推送完整报告。

    定时生成与手动生成共用本函数 (手动归档端点 POST /api/market-recap/reports 也会调用)。
    channels 为空则不推送; 复用监控中心的全局外部渠道配置。
    推送失败静默降级 (Webhook 是辅助通道), 不影响已归档的报告。
    """
    try:
        from app import secrets_store
        from app.services import email_adapter, preferences, webhook_adapter

        channels = preferences.get_review_push_channels()
        if not channels:
            return

        emotion = f"{meta.get('emotion_label') or ''}".strip()
        as_of = meta.get("as_of") or ""
        subtitle = as_of + (f" · 情绪 {emotion}" if emotion else "")

        for ch in channels:
            if ch == "feishu":
                url = preferences.get_feishu_webhook_url()
                if not url:
                    logger.info("review push(feishu) skipped: webhook not configured")
                    continue
                secret = preferences.get_feishu_webhook_secret()
                ok = webhook_adapter.send_feishu_card(
                    url, "每日复盘", subtitle, content, secret
                )
                logger.info("review push(feishu) %s", "sent" if ok else "failed")
            elif ch == "wecom":
                url = preferences.get_wecom_webhook_url()
                if not url:
                    logger.info("review push(wecom) skipped: webhook not configured")
                    continue
                # 企业微信 markdown 标题已含一级标题, subtitle 拼到正文首行
                full_body = (f"**{subtitle}**\n\n{content}" if subtitle else content)
                ok = webhook_adapter.send_wecom_markdown(
                    url, "每日复盘", full_body
                )
                logger.info("review push(wecom) %s", "sent" if ok else "failed")
            elif ch == "custom":
                url = preferences.get_custom_webhook_url()
                if not url:
                    logger.info("review push(custom) skipped: webhook not configured")
                    continue
                ok = webhook_adapter.send_custom(
                    url,
                    "每日复盘",
                    content,
                    "market_review",
                    meta,
                    secrets_store.get_custom_webhook_secret(),
                )
                logger.info("review push(custom) %s", "sent" if ok else "failed")
            elif ch == "email":
                config = preferences.get_email_smtp_config()
                if not email_adapter.is_configured(config):
                    logger.info("review push(email) skipped: SMTP not configured")
                    continue
                email_body = (f"{subtitle}\n\n{content}" if subtitle else content)
                ok = email_adapter.send_email(
                    config,
                    secrets_store.get_email_smtp_password(),
                    "每日复盘",
                    email_body,
                )
                logger.info("review push(email) %s", "sent" if ok else "failed")
            # 未来更多渠道在此追加分支
    except Exception as e:  # noqa: BLE001
        logger.warning("review push error: %s", e)


def _register_review_job(scheduler, repo, hour: int, minute: int) -> None:
    """注册/更新定时复盘 job(工作日 mon-fri, Asia/Shanghai)。

    供 start_scheduler(启动时) 和 settings API(改时间时) 共用。
    用 replace_existing=True, 重复注册只更新 trigger。

    注意: _run_scheduled_review 是协程函数, 必须把函数对象本身(配合 args)传给
    add_job, 而非用 lambda 包裹 —— 否则 APScheduler 会把 lambda 当同步函数在线程池
    执行, 仅得到一个未 await 的协程对象, 复盘实际不会运行。
    """
    scheduler.add_job(
        _run_scheduled_review,
        args=[repo],
        trigger=CronTrigger(day_of_week="mon-fri",
                            hour=hour, minute=minute,
                            timezone="Asia/Shanghai"),
        id=REVIEW_JOB_ID,
        coalesce=True,
        misfire_grace_time=7200,  # 复盘非关键, 允许 2 小时内补跑
        replace_existing=True,
    )


def start_scheduler(repo: KlineRepository, capset: CapabilitySet) -> AsyncIOScheduler:
    """启动调度器。

    工作日 09:10 — 同步个股维表
    工作日 HH:MM — 盘后管道（时间由用户偏好决定，默认 15:35）
    """
    from app.services import preferences
    sched = preferences.get_pipeline_schedule()
    inst_sched = preferences.get_instruments_schedule()

    scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")

    # 盘前: 同步 instruments（时间由偏好决定）
    def _instruments_task(on_progress=None):
        emit = on_progress or _noop
        emit("sync_instruments", 0, "同步个股维表…")
        result = run_instruments_sync(repo)
        emit("done", 100, f"个股维表同步完成,{result.get('instruments_rows', 0)} 只标的")
        return result

    scheduler.add_job(
        lambda: _run_tracked(_instruments_task, "instruments_sync"),
        trigger=CronTrigger(day_of_week="mon-fri",
                            hour=inst_sched["hour"], minute=inst_sched["minute"],
                            timezone="Asia/Shanghai"),
        id="pre_market_instruments",
        coalesce=True,
        misfire_grace_time=1800,
        replace_existing=True,
    )

    # 盘后: 日 K + enriched（时间由偏好决定）
    def _pipeline_then_refresh(on_progress=None):
        # 与手动触发 (/api/pipeline/run) 对齐: 管道落盘后重建 Polars 内存缓存,
        # 否则 live_agg 的昨日连板数等基准列会停留在旧交易日, 次日开盘连板梯队
        # 整体少算一档 (仅手动触发或重启才会刷缓存, cron 调度路径此前漏了这步)。
        # 用 app.state 上的**实时** capset(周期重探会热更新它), 而非启动时捕获的
        # 旧 capset —— 否则 Key 中途过期/续费后, 调度管道仍按旧档位打端点。
        app_state = _get_app_state()
        capset_live = getattr(app_state, "capabilities", None) or capset
        # 管道运行期间暂停实时行情取数, 防止覆写同一批 parquet 竞态
        qs = getattr(app_state, "quote_service", None)
        try:
            if qs:
                with qs.paused():
                    result = run_now(repo, capset_live, on_progress=on_progress)
            else:
                result = run_now(repo, capset_live, on_progress=on_progress)
        finally:
            # 即便有阶段软失败(run_now 末尾抛 PipelineStageError), 已落盘的日K/enriched
            # 仍需刷进内存缓存, 否则 live_agg 基准列停留在旧交易日。放 finally 保证部分
            # 成功也生效; 随后异常继续上抛, 由 _run_tracked 标记任务 failed。
            repo.refresh_cache()
        return result

    scheduler.add_job(
        lambda: _scheduled_pipeline_task(_pipeline_then_refresh),
        trigger=CronTrigger(day_of_week="mon-fri",
                            hour=sched["hour"], minute=sched["minute"],
                            timezone="Asia/Shanghai"),
        id="daily_pipeline",
        coalesce=True,
        misfire_grace_time=3600,
        replace_existing=True,
    )

    # 盘后: 五档盘口 sealed 定版(时间由偏好决定, 默认15:02, 范围15:01~18:00)
    depth_sched = preferences.get_depth_finalize_time()

    def _depth_finalize():
        depth_svc = getattr(_get_app_state(), "depth_service", None) if _get_app_state() else None
        if depth_svc:
            depth_svc.finalize()

    scheduler.add_job(
        _depth_finalize,
        trigger=CronTrigger(day_of_week="mon-fri",
                            hour=depth_sched["hour"], minute=depth_sched["minute"],
                            timezone="Asia/Shanghai"),
        id="depth_finalize",
        coalesce=True,
        misfire_grace_time=3600,
        replace_existing=True,
    )

    # 热点事件榜：09:10 收盘前最后一版次日口径，15:06 冻结刚收盘的榜。
    # 5 分钟热榜循环在窗口内也会落盘；这里补一次，进程刚起来或循环错过窗口时用。
    def _capture_hot_rank():
        try:
            from app.news.hot_rank import capture_hot_rank_now

            capture_hot_rank_now()
        except Exception as exc:  # noqa: BLE001
            logger.warning("热点事件榜补拍失败: %s", type(exc).__name__)

    scheduler.add_job(
        _capture_hot_rank,
        trigger=CronTrigger(day_of_week="mon-fri", hour=9, minute=10, timezone="Asia/Shanghai"),
        id="hot_rank_preopen",
        coalesce=True,
        misfire_grace_time=1800,
        replace_existing=True,
    )
    scheduler.add_job(
        _capture_hot_rank,
        trigger=CronTrigger(day_of_week="mon-fri", hour=15, minute=6, timezone="Asia/Shanghai"),
        id="hot_rank_postclose",
        coalesce=True,
        misfire_grace_time=3600,
        replace_existing=True,
    )

    # 周期性能力重探: 付费 Key 中途过期/续费无需重启即可被发现。
    # 只热更新 app.state.capabilities(API 端点、盘后管道 _pipeline_then_refresh 均读它);
    # 档位变化记 WARNING, 让「Key 失效」在日志/前端可见, 不再静默按旧档位打 403 端点。
    def _reprobe_capabilities():
        from app.tickflow.policy import detect_capabilities, tier_label
        app_state = _get_app_state()
        if app_state is None:
            return
        try:
            old = getattr(app_state, "capabilities", None)
            old_n = len(old.all()) if old else -1
            new_capset = detect_capabilities(force=True)
            app_state.capabilities = new_capset
            new_n = len(new_capset.all())
            if old_n != new_n:
                logger.warning(
                    "能力集变化: %d → %d capabilities (档位=%s)。Key 过期/续费或端点波动, "
                    "已热更新 app.state.capabilities。", old_n, new_n, tier_label(),
                )
        except Exception as e:  # noqa: BLE001
            logger.warning("周期能力重探失败(保留现有能力集): %s", e)

    scheduler.add_job(
        _reprobe_capabilities,
        trigger=IntervalTrigger(minutes=60),
        id="reprobe_capabilities",
        coalesce=True,
        misfire_grace_time=600,
        replace_existing=True,
    )

    # 定时复盘 (AI 大盘复盘报告): 工作日到点自动生成并归档。
    # 默认关闭 —— 仅当用户在复盘页开启时才注册 job。
    # 复用 recap_market_once(非流式) + market_recap_reports.save_report(落盘)。
    # quote_service / depth_service 通过 _get_app_state() 延迟取用。
    review_sched = preferences.get_review_schedule()
    if review_sched["enabled"]:
        _register_review_job(scheduler, repo, review_sched["hour"], review_sched["minute"])
        logger.info("scheduled_review enabled @%02d:%02d mon-fri",
                    review_sched["hour"], review_sched["minute"])

    try:
        from app.fund_flow.scheduler import register_jobs

        register_jobs(scheduler)
    except Exception as e:  # noqa: BLE001
        logger.warning("fund-flow scheduler job not registered: %s", e)

    try:
        from app.services.auction_scan import register_jobs as register_auction_scan

        register_auction_scan(scheduler, repo)
    except Exception as e:  # noqa: BLE001
        logger.warning("auction-scan scheduler job not registered: %s", e)

    # 业绩预告 / 快报 / 报表（东财）：工作日 18:40 增量最近 2 个报告期。
    # EARNINGS_SYNC_ENABLED=0 可关；测试进程里 run_daily 直接返回，不出网。
    try:
        from app.services.earnings_sync import register_job as register_earnings

        register_earnings(scheduler)
    except Exception as e:  # noqa: BLE001
        logger.warning("earnings scheduler job not registered: %s", e)

    # ST 区间安全增量: 工作日 18:50 与 earnings_em_daily (18:40) 错峰; 默认测试进程与
    # ST_HISTORY_SYNC_ENABLED=0 下跳过执行, 失败在独立 job_store 中记录且隔离。
    try:
        scheduler.add_job(
            lambda: _scheduled_st_history_incremental(repo),
            trigger=CronTrigger(
                day_of_week="mon-fri",
                hour=ST_HISTORY_JOB_HOUR,
                minute=ST_HISTORY_JOB_MINUTE,
                timezone="Asia/Shanghai",
            ),
            id=ST_HISTORY_JOB_ID,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=3600,
            replace_existing=True,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("st_history incremental scheduler job not registered: %s", e)

    scheduler.start()
    logger.info("scheduler started; instruments@%02d:%02d, pipeline@%02d:%02d, depth@%02d:%02d, st_history@%02d:%02d mon-fri",
                inst_sched["hour"], inst_sched["minute"], sched["hour"], sched["minute"],
                depth_sched["hour"], depth_sched["minute"],
                ST_HISTORY_JOB_HOUR, ST_HISTORY_JOB_MINUTE)
    # 启动期漏跑检查（只读、延迟到守护线程，不阻塞 uvicorn 启动）：仅在已过当日盘后
    # 管道时点、且今日 kline_daily / kline_daily_enriched 未就绪时打清晰 WARNING。
    try:
        timer = threading.Timer(0.5, _run_startup_missed_check, args=(repo,))
        timer.daemon = True
        timer.start()
    except Exception as exc:  # noqa: BLE001
        logger.warning("启动期漏跑检查调度失败（不影响启动）: %s", exc)
    return scheduler


def check_startup_missed_pipeline(repo, *, now: datetime | None = None) -> bool:
    """启动期只读检查：已过今天盘后管道时点且今日盘后产物未就绪 → 打一条 WARNING。

    只在工作日、且当前时间 >= 偏好设置的 pipeline_schedule 时点才判定；周几近似
    不触发联网交易日探针（节假日最多误报一条 warning，无副作用）。仅读
    ``latest_daily_date()`` / ``latest_enriched_date("stock")``，不创建任务、不写盘。
    返回是否发出 warning；任何异常吞掉并返回 False，绝不影响启动。
    """
    try:
        moment = now or cn_now()
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=CN_TZ)
        else:
            moment = moment.astimezone(CN_TZ)
        if moment.weekday() >= 5:
            return False
        from app.services import preferences

        sched = preferences.get_pipeline_schedule()
        hour, minute = int(sched["hour"]), int(sched["minute"])
        scheduled_at = moment.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if moment < scheduled_at:
            return False
        latest_daily_fn = getattr(repo, "latest_daily_date", None)
        latest_enriched_fn = getattr(repo, "latest_enriched_date", None)
        if not callable(latest_daily_fn) or not callable(latest_enriched_fn):
            return False
        today = moment.date()
        try:
            latest_enriched = latest_enriched_fn("stock")
        except TypeError:
            latest_enriched = latest_enriched_fn()
        latest_daily = latest_daily_fn()
        daily_ready = latest_daily is not None and latest_daily >= today
        enriched_ready = latest_enriched is not None and latest_enriched >= today
        if daily_ready and enriched_ready:
            return False

        def _day(value) -> str:
            return value.isoformat() if hasattr(value, "isoformat") else "无"

        logger.warning(
            "启动检查：今天 %s 已过盘后管道时点 %02d:%02d，但当日盘后产物未就绪"
            "（kline_daily 最新=%s，kline_daily_enriched(stock) 最新=%s）。"
            "可能是停机/重启错过了定时运行；可手动执行盘后管道（POST /api/pipeline/run）补跑，"
            "或等待下一次调度。",
            today.isoformat(), hour, minute, _day(latest_daily), _day(latest_enriched),
        )
        return True
    except Exception as exc:  # noqa: BLE001 — 启动自检不得影响服务启动
        logger.warning("启动期盘后漏跑检查失败（忽略）: %s", exc)
        return False


def _run_startup_missed_check(repo) -> None:
    """守护线程入口：不向外抛异常。"""
    try:
        check_startup_missed_pipeline(repo)
    except Exception as exc:  # noqa: BLE001
        logger.warning("启动期盘后漏跑检查异常（忽略）: %s", exc)


# app_state 延迟引用(start_scheduler 在 lifespan 早期调用, app.state 可能还没就绪)
_app_state_ref = None


def set_app_state(app_state) -> None:
    """lifespan 注册 app.state 引用, 供 scheduled job 访问 depth_service 等单例。"""
    global _app_state_ref
    _app_state_ref = app_state


def _get_app_state():
    return _app_state_ref
