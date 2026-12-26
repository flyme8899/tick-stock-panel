"""数据画像 API —— 让前端知道"我们本地有什么数据"。"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import date, datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.api.auth import require_management
from app.enriched_generation import EnrichedPublication
from app.indicators.pipeline import ENRICHED_COLUMNS
from app.services.data_status_cache import (
    get_storage as _get_storage_impl,
    get_table_stats as _get_table_stats,
    invalidate_data_cache,
    invalidate_storage_cache,
    last_finished as _last_finished,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/data", tags=["data"])
_MANAGE = [Depends(require_management)]


def _safe_aggregate(repo, view: str) -> dict | None:
    """聚合视图基础统计;视图不存在或为空时返 None。"""
    try:
        row = repo.execute_one(
            f"""SELECT count(*) AS rows,
                       min(date) AS earliest,
                       max(date) AS latest,
                       count(DISTINCT symbol) AS symbols,
                       count(DISTINCT date) AS trading_days
                FROM {view}"""
        )
    except Exception as e:  # noqa: BLE001
        logger.debug("aggregate %s failed: %s", view, e)
        return None
    if not row or not row[0]:
        return None
    return {
        "rows": int(row[0]),
        "earliest_date": str(row[1]) if row[1] else None,
        "latest_date": str(row[2]) if row[2] else None,
        "symbols_covered": int(row[3] or 0),
        "trading_days": int(row[4] or 0),
    }


def _safe_aggregate_daily(repo, view: str = "kline_daily") -> dict | None:
    """日K轻量统计 — 零数据扫描。

    从分区目录名获取日期范围和交易日数，不读任何 parquet。
    标的数从 instruments 小表获取（~5000行，毫秒级）。
    """
    daily_dir = repo.store.data_dir / "kline_daily"
    if not daily_dir.exists():
        return None
    dates: list[str] = []
    for d in daily_dir.iterdir():
        if d.is_dir() and d.name.startswith("date="):
            dates.append(d.name[5:])
    if not dates:
        return None
    dates.sort()

    symbols = _count_instruments_symbols(repo)

    return {
        "rows": 0,
        "earliest_date": dates[0],
        "latest_date": dates[-1],
        "symbols_covered": symbols,
        "trading_days": len(dates),
    }


def _safe_aggregate_enriched(repo) -> dict | None:
    """Enriched 轻量统计 — 零数据扫描。

    字段数从 DESCRIBE 读 schema（不碰数据），毫秒级。
    日期范围从分区目录名获取（同 minute 策略），不读任何 parquet。
    标的数从 instruments 小表取。
    """
    # 字段数：读 schema，不碰数据
    fields = 0
    try:
        cols = repo.execute_all("DESCRIBE kline_enriched")
        fields = len(cols)
    except Exception:  # noqa: BLE001
        pass

    # 日期范围：从分区目录名获取，不扫数据
    enriched_dir = repo.store.data_dir / "kline_daily_enriched"
    if not enriched_dir.exists():
        return None
    dates: list[str] = []
    for d in enriched_dir.iterdir():
        if d.is_dir() and d.name.startswith("date="):
            dates.append(d.name[5:])
    if not dates:
        return None
    dates.sort()

    symbols = _count_instruments_symbols(repo)

    return {
        "rows": 0,
        "fields": fields,
        "earliest_date": dates[0],
        "latest_date": dates[-1],
        "symbols_covered": symbols,
        "trading_days": len(dates),
    }


def _count_instruments_symbols(repo) -> int:
    """从 instruments 小表取标的数（~5000行，毫秒级）。"""
    try:
        sym_row = repo.execute_one(
            "SELECT count(DISTINCT symbol) FROM instruments"
        )
        if sym_row and sym_row[0]:
            return int(sym_row[0])
    except Exception:  # noqa: BLE001
        pass
    return 0


def _safe_aggregate_instruments(repo) -> dict | None:
    """instruments 视图统计(无 date 列,用 as_of)。"""
    try:
        row = repo.execute_one(
            """SELECT count(*) AS rows,
                      count(DISTINCT symbol) AS symbols,
                      max(as_of) AS latest_as_of,
                      count_if(name IS NOT NULL AND name != '') AS named
               FROM instruments"""
        )
    except Exception as e:  # noqa: BLE001
        logger.debug("aggregate instruments failed: %s", e)
        return None
    if not row or not row[0]:
        return None
    return {
        "rows": int(row[0]),
        "symbols_covered": int(row[1] or 0),
        "latest_as_of": str(row[2]) if row[2] else None,
        "named": int(row[3] or 0),
    }


def _safe_aggregate_index_daily(repo) -> dict | None:
    """指数日K统计。指数数据量较小，直接读取 parquet 元数据统计真实行数。"""
    return _safe_aggregate(repo, "kline_index_daily")


def _safe_aggregate_index_enriched(repo) -> dict | None:
    """指数 enriched 统计。指数数据量较小，直接读取 parquet 元数据统计真实行数。"""
    fields = 0
    try:
        cols = repo.execute_all("DESCRIBE kline_index_enriched")
        fields = len(cols)
    except Exception:  # noqa: BLE001
        pass
    stats = _safe_aggregate(repo, "kline_index_enriched")
    if not stats:
        return None
    return {**stats, "fields": fields}


def _safe_aggregate_index_instruments(repo) -> dict | None:
    """指数 instruments 视图统计。"""
    try:
        row = repo.execute_one(
            """SELECT count(*) AS rows,
                      count(DISTINCT symbol) AS symbols,
                      count_if(name IS NOT NULL AND name != '') AS named
               FROM instruments_index"""
        )
    except Exception as e:  # noqa: BLE001
        logger.debug("aggregate instruments_index failed: %s", e)
        return None
    if not row or not row[0]:
        return None
    return {
        "rows": int(row[0]),
        "symbols_covered": int(row[1] or 0),
        "latest_as_of": None,
        "named": int(row[2] or 0),
    }


def _safe_aggregate_etf_instruments(repo) -> dict | None:
    """ETF instruments 统计 — 优先独立 instruments_etf，兼容旧 instruments_index。"""
    queries = [
        """SELECT count(*) AS rows,
                  count(DISTINCT symbol) AS symbols,
                  count_if(name IS NOT NULL AND name != '') AS named
           FROM instruments_etf""",
        """SELECT count(*) AS rows,
                  count(DISTINCT symbol) AS symbols,
                  count_if(name IS NOT NULL AND name != '') AS named
           FROM instruments_index
           WHERE asset_type = 'etf'""",
    ]
    for sql in queries:
        try:
            row = repo.execute_one(sql)
        except Exception as e:  # noqa: BLE001
            logger.debug("aggregate etf instruments fallback failed: %s", e)
            continue
        if row and row[0]:
            return {
                "rows": int(row[0]),
                "symbols_covered": int(row[1] or 0),
                "latest_as_of": None,
                "named": int(row[2] or 0),
            }
    return None


def _safe_aggregate_etf_enriched(repo) -> dict | None:
    """ETF enriched 统计 — 独立 kline_etf_enriched。"""
    fields = 0
    try:
        cols = repo.execute_all("DESCRIBE kline_etf_enriched")
        fields = len(cols)
    except Exception:  # noqa: BLE001
        pass
    stats = _safe_aggregate(repo, "kline_etf_enriched")
    if not stats:
        return None
    return {**stats, "fields": fields}


def _safe_aggregate_etf_daily(repo) -> dict | None:
    """ETF 日K统计 — 优先独立 kline_etf_daily，兼容旧 index 存储。"""
    queries = [
        """SELECT count(*) AS rows,
                  min(date) AS earliest,
                  max(date) AS latest,
                  count(DISTINCT symbol) AS symbols,
                  count(DISTINCT date) AS trading_days
           FROM kline_etf_daily""",
        """SELECT count(*) AS rows,
                  min(date) AS earliest,
                  max(date) AS latest,
                  count(DISTINCT symbol) AS symbols,
                  count(DISTINCT date) AS trading_days
           FROM kline_index_daily
           WHERE symbol IN (
               SELECT DISTINCT symbol FROM instruments_index WHERE asset_type = 'etf'
           )""",
    ]
    for sql in queries:
        try:
            row = repo.execute_one(sql)
        except Exception as e:  # noqa: BLE001
            logger.debug("aggregate etf daily fallback failed: %s", e)
            continue
        if row and row[0]:
            return {
                "rows": int(row[0]),
                "earliest_date": str(row[1]) if row[1] else None,
                "latest_date": str(row[2]) if row[2] else None,
                "symbols_covered": int(row[3] or 0),
                "trading_days": int(row[4] or 0),
            }
    return None


def _safe_aggregate_adj_factor(repo) -> dict | None:
    """adj_factor 视图统计,日期范围对齐日 K 覆盖区间。"""
    try:
        # 取日 K 的日期范围作为过滤条件
        dr = repo.execute_one(
            "SELECT min(date), max(date) FROM kline_daily"
        )
        if not dr or not dr[0]:
            return None
        d_min, d_max = dr[0], dr[1]
        row = repo.execute_one(
            """SELECT count(*) AS rows,
                      count(DISTINCT symbol) AS symbols,
                      count(DISTINCT trade_date) AS trading_days
               FROM adj_factor
               WHERE trade_date BETWEEN ? AND ?""",
            [str(d_min), str(d_max)],
        )
        if not row or not row[0]:
            return None
        return {
            "rows": int(row[0]),
            "symbols_covered": int(row[1]) if isinstance(row[1], (int, float)) else 0,
            "earliest_date": str(d_min),
            "latest_date": str(d_max),
            "trading_days": int(row[2] or 0),
        }
    except Exception as e:  # noqa: BLE001
        logger.debug("aggregate adj_factor failed: %s", e)
        return None


def _safe_aggregate_minute(repo) -> dict | None:
    """kline_minute 统计 — 热路径仅读分区目录名与轻量 `minute-coverage.json` 清单，零 Parquet 扫描。"""
    from app.services import minute_coverage

    minute_dir = repo.store.data_dir / "kline_minute"
    if not minute_dir.exists():
        return None
    days = minute_coverage.list_partition_days(minute_dir)
    if not days:
        return None
    return minute_coverage.summary(minute_dir, days)


def _safe_aggregate_etf_minute(repo) -> dict | None:
    """kline_etf_minute 统计 — 与股票分钟隔离，热路径零 Parquet 扫描。"""
    from app.services import minute_coverage

    minute_dir = repo.store.data_dir / "kline_etf_minute"
    if not minute_dir.exists():
        return None
    days = minute_coverage.list_partition_days(minute_dir)
    if not days:
        return None
    return minute_coverage.summary(minute_dir, days)


def _safe_aggregate_financials(repo) -> dict | None:
    """财务数据统计 — 检查各表文件是否存在及行数。"""
    data_dir = repo.store.data_dir
    tables_info: dict[str, dict] = {}
    total_rows = 0

    for table in ("metrics", "income", "balance_sheet", "cash_flow", "shares"):
        path = data_dir / "financials" / table / "part.parquet"
        if path.exists():
            try:
                import polars as pl
                df = pl.read_parquet(path, columns=["symbol"])
                rows = len(df)
                symbols = df["symbol"].n_unique() if not df.is_empty() else 0
                tables_info[table] = {"rows": rows, "symbols": symbols}
                total_rows += rows
            except Exception:
                tables_info[table] = {"rows": 0, "symbols": 0}
        else:
            tables_info[table] = {"rows": 0, "symbols": 0}

    if total_rows == 0:
        return None

    return {
        "rows": total_rows,
        "tables": tables_info,
    }


def _scan_dir_stats(dirpath: Path) -> tuple[int, float]:
    """单次遍历统计目录下文件数和总大小(MB)。比 rglob+stat 快很多。"""
    if not dirpath.exists():
        return 0, 0.0
    count = 0
    total = 0
    for entry in os.scandir(dirpath):
        if entry.is_dir(follow_symlinks=False):
            c, s = _scan_dir_recursive(entry)
            count += c
            total += s
        elif entry.is_file(follow_symlinks=False):
            try:
                total += entry.stat().st_size
            except OSError:
                pass
            count += 1
    return count, round(total / 1048576, 2)


def _scan_dir_recursive(entry: os.DirEntry) -> tuple[int, int]:
    """递归统计一个 DirEntry 下的文件数和总字节数。"""
    count = 0
    total = 0
    try:
        for sub in os.scandir(entry.path):
            if sub.is_dir(follow_symlinks=False):
                c, s = _scan_dir_recursive(sub)
                count += c
                total += s
            elif sub.is_file(follow_symlinks=False):
                try:
                    total += sub.stat().st_size
                except OSError:
                    pass
                count += 1
    except PermissionError:
        pass
    return count, total


def _compute_storage(data_dir: Path) -> dict:
    """单次遍历计算 storage 统计，避免多次 rglob。"""
    import os

    # 只统计关心的子目录
    subdirs = {
        "daily": data_dir / "kline_daily",
        "enriched": data_dir / "kline_daily_enriched",
        "index_daily": data_dir / "kline_index_daily",
        "index_enriched": data_dir / "kline_index_enriched",
        "index_instruments": data_dir / "instruments_index",
        "etf_daily": data_dir / "kline_etf_daily",
        "etf_enriched": data_dir / "kline_etf_enriched",
        "etf_instruments": data_dir / "instruments_etf",
        "etf_adj_factor": data_dir / "adj_factor_etf",
        "minute": data_dir / "kline_minute",
        "adj_factor": data_dir / "adj_factor",
        "instruments": data_dir / "instruments",
        "ext_data": data_dir / "ext_data",
    }
    stats = {}
    total_size = 0
    for key, d in subdirs.items():
        fc, sz = _scan_dir_stats(d)
        total_size += sz
        stats[f"{key}_files"] = fc
        stats[f"{key}_size_mb"] = sz

    # total: 再加上其他零散目录 (financials 有下方专属明细统计, 不在此列)
    other_dirs = ["pools", "backtest_results", "screener_results", "ai_cache"]
    for name in other_dirs:
        d = data_dir / name
        if d.exists():
            _, s = _scan_dir_stats(d)
            total_size += s

    # financials 单独统计 (明细与 total 各计入一次, 不得与其他目录循环重复累加)
    fin_dir = data_dir / "financials"
    if fin_dir.exists():
        fc, sz = _scan_dir_stats(fin_dir)
        stats["financials_files"] = fc
        stats["financials_size_mb"] = sz
        total_size += sz
    # 根目录散文件
    for entry in os.scandir(data_dir):
        if entry.is_file(follow_symlinks=False):
            try:
                total_size += entry.stat().st_size / 1048576
            except OSError:
                pass
    stats["total_size_mb"] = round(total_size, 2)
    return stats


def _next_cron_run(scheduler, job_id: str) -> str | None:
    """读 APScheduler 下次执行时间。"""
    if not scheduler:
        return None
    try:
        job = scheduler.get_job(job_id)
        if job and job.next_run_time:
            return job.next_run_time.isoformat(timespec="seconds")
    except Exception:  # noqa: BLE001
        pass
    return None


def _get_storage(data_dir: Path) -> dict:
    """返回缓存的 storage 统计；状态/锁/读写由 app.services.data_status_cache 持有。"""
    return _get_storage_impl(data_dir, _compute_storage)


@router.get("/status")
def status(request: Request) -> dict:
    repo = request.app.state.repo
    scheduler = getattr(request.app.state, "scheduler", None)
    data_dir = repo.store.data_dir

    from app.services import daily_health

    dh = daily_health.snapshot(data_dir)
    return {
        "daily":       _get_table_stats("daily",       lambda: _safe_aggregate_daily(repo)),
        "enriched":    _get_table_stats("enriched",    lambda: _safe_aggregate_enriched(repo)),
    "index_daily":       _get_table_stats("index_daily",       lambda: _safe_aggregate_index_daily(repo)),
    "index_enriched":    _get_table_stats("index_enriched",    lambda: _safe_aggregate_index_enriched(repo)),
    "index_instruments": _get_table_stats("index_instruments", lambda: _safe_aggregate_index_instruments(repo)),
    "etf_daily":         _get_table_stats("etf_daily",         lambda: _safe_aggregate_etf_daily(repo)),
    "etf_enriched":      _get_table_stats("etf_enriched",      lambda: _safe_aggregate_etf_enriched(repo)),
    "etf_instruments":   _get_table_stats("etf_instruments",   lambda: _safe_aggregate_etf_instruments(repo)),
    "etf_minute":        _get_table_stats("etf_minute",        lambda: _safe_aggregate_etf_minute(repo)),
    "minute":      _get_table_stats("minute",      lambda: _safe_aggregate_minute(repo)),
        "adj_factor":  _get_table_stats("adj_factor",  lambda: _safe_aggregate_adj_factor(repo)),
        "instruments": _get_table_stats("instruments", lambda: _safe_aggregate_instruments(repo)),
        "financials":  _get_table_stats("financials",  lambda: _safe_aggregate_financials(repo)),
        "daily_health": {
            "pending_count": len(dh["entries"]),
            "revisions": dh["revisions"],
        },

        # 文件层面信息(缓存)
        "storage": _get_storage(data_dir),

        # 调度
        "next_instruments_run": _next_cron_run(scheduler, "pre_market_instruments"),
        "next_pipeline_run":    _next_cron_run(scheduler, "daily_pipeline"),
        "last_instruments_run": _last_finished("instruments"),
        "last_pipeline_run":    _last_finished("pipeline"),
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        # 指标缓存就绪标志 (启动时 enriched 异步预热, 完成前为 false)
        "indicators_ready": getattr(request.app.state, "indicators_ready", True),
    }


@router.post("/clear", dependencies=_MANAGE)
def clear_data(request: Request):
    """清除所有本地 Parquet 数据（保留 capabilities.json 和目录结构）。"""
    import shutil

    repo = request.app.state.repo
    data_dir = repo.store.data_dir
    deleted = 0
    # recover=True: 清空语义就是接管一切 — 外部进程(崩掉的脚本/中断的管道)
    # 残留的 publishing 标记(owner pid 已死)不应永久阻塞清空; 活进程的发布
    # 仍会被拦(another publication is active), 写盘竞态保护不受影响。
    publications = {
        "kline_daily_enriched": EnrichedPublication(data_dir, "stock", recover=True),
        "kline_etf_enriched": EnrichedPublication(data_dir, "etf", recover=True),
    }

    for sub in (
        "kline_daily", "kline_daily_enriched", "kline_index_daily", "kline_index_enriched",
        "kline_etf_daily", "kline_etf_enriched", "kline_etf_minute", "kline_minute",
        "adj_factor", "adj_factor_etf", "instruments", "instruments_index", "instruments_etf", "pools", "financials",
        "backtest_results", "screener_results", "ai_cache",
    ):
        d = data_dir / sub
        if not d.exists():
            continue
        publication = publications.get(sub)
        parquet_files = list(d.rglob("*.parquet"))
        if publication is not None and parquet_files:
            publication.begin()
        try:
            for f in parquet_files:
                f.unlink()
                deleted += 1
                if publication is not None:
                    publication.mark_changed()
            for child in list(d.iterdir()):
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
            if publication is not None:
                publication.commit()
            if sub == "adj_factor_etf":
                # 只删 parquet 会留下 sync_state.json，下一次管道会以为本周已同步。
                from app.services.etf_adj_factor import clear_sync_state
                clear_sync_state(data_dir)
        except BaseException:
            if publication is not None:
                publication.abandon()
            raise

    # 清除同步历史（内存 + 磁盘 job_store/ 文件夹）
    from app.services.pipeline_jobs import job_store
    job_store.clear()

    # 清除日K健康待修状态、分钟缺口持久化状态及分钟复权因子缓存
    from app.services import daily_health, minute_adjust, minute_gaps
    daily_health.clear_assets(data_dir)
    minute_gaps.clear_gap_state(data_dir)
    minute_adjust.invalidate_factor_cache(data_dir)

    # 清除财务数据
    fin_dir = data_dir / "financials"
    for sub in ("metrics", "income", "balance_sheet", "cash_flow"):
        fp = fin_dir / sub / "part.parquet"
        if fp.exists():
            fp.unlink()
            deleted += 1

    # 清除监控运行数据 (user_data 下仅清运行产物, 不动 monitor_rules/preferences/secrets 等用户配置)
    # - 触发记录 alerts.jsonl
    from app.services import alert_store
    alert_store.clear(data_dir)
    # - 待推送的实时通知队列 (进程内存)
    qs = getattr(request.app.state, "quote_service", None)
    if qs is not None:
        qs.clear_pending_alerts()

    # 清除 Polars 缓存
    # 先 clear_cache 无条件清空内存 (refresh_cache 在磁盘无数据时会提前 return,
    # 导致 _enriched_cache 等旧数据残留 —— 清数据后看板仍显示旧数据的根因),
    # 再 refresh_cache 尝试重载 (磁盘有数据则重建缓存)。
    repo.clear_cache()
    repo.refresh_cache()

    # 清除 Screener 进程级 _history_cache (TTL 缓存)
    from app.services.screener import ScreenerService
    ScreenerService.clear_history_cache()

    # 清除 Overview 总览聚合结果缓存 (5s TTL)
    from app.api.overview import invalidate_overview_cache
    invalidate_overview_cache()

    # 刷新 DuckDB 视图（空 parquet 目录也需要重新挂载）——
    # 委托给 repository 的唯一权威实现, 覆盖全部视图 (此前这里内联的副本漏了几张)。
    repo.rebuild_views()

    logger.info("数据已清除: 删除 %d 个 parquet 文件", deleted)
    invalidate_data_cache(None)
    return {"deleted_files": deleted}


# 各表字段说明
_TABLE_FIELD_DESC: dict[str, dict[str, str]] = {
    "kline_daily": {
        "symbol": "股票代码",
        "date": "交易日期",
        "open": "开盘价",
        "high": "最高价",
        "low": "最低价",
        "close": "收盘价",
        "volume": "成交量",
        "amount": "成交额",
    },
    "kline_enriched": ENRICHED_COLUMNS,
    "kline_index_daily": {
        "symbol": "指数代码",
        "date": "交易日期",
        "open": "开盘点位",
        "high": "最高点位",
        "low": "最低点位",
        "close": "收盘点位",
        "volume": "成交量",
        "amount": "成交额",
    },
    "kline_index_enriched": ENRICHED_COLUMNS,
    "kline_etf_daily": {
        "symbol": "ETF代码",
        "date": "交易日期",
        "open": "开盘价",
        "high": "最高价",
        "low": "最低价",
        "close": "收盘价",
        "volume": "成交量",
        "amount": "成交额",
    },
    "kline_etf_enriched": ENRICHED_COLUMNS,
    "kline_minute": {
        "symbol": "股票代码",
        "datetime": "分钟时间戳",
        "open": "开盘价",
        "high": "最高价",
        "low": "最低价",
        "close": "收盘价",
        "volume": "成交量",
        "amount": "成交额",
    },
    "adj_factor": {
        "symbol": "股票代码",
        "trade_date": "除权除息日",
        "ex_factor": "单事件等比因子 = 除权前收盘价 / 除权参考价, 按日期连乘得累计复权因子",
        # 事件明细列: 表结构固定 8 列, 明细由提供事件的数据源(扶摇)回填, TickFlow 源为 null
        "dividend": "每股现金分红(税前, 元)。可空, 仅事件明细数据源回填",
        "bonus": "每股送转比例(10送3 = 0.3)。可空, 仅事件明细数据源回填",
        "allot": "每股配股比例。可空, 仅事件明细数据源回填",
        "allot_price": "配股价(元/股)。可空, 仅事件明细数据源回填",
        "prev_close": "除权前一日收盘价(元), 因子推导基准。可空, 仅事件明细数据源回填",
    },
    "instruments": {
        "symbol": "股票代码",
        "name": "股票名称",
        "code": "股票编码(纯数字)",
        "exchange": "交易所(SH/SZ/BJ)",
        "region": "地区",
        "type": "证券类型",
        "listing_date": "上市日期",
        "total_shares": "总股本",
        "float_shares": "流通股本",
        "tick_size": "最小价格变动单位",
        "limit_up": "涨停限制(%)",
        "limit_down": "跌停限制(%)",
        "as_of": "快照日期",
    },
    "instruments_index": {
        "symbol": "指数代码",
        "name": "指数名称",
        "code": "指数编码(纯数字)",
        "asset_type": "资产类型(index)",
    },
    "instruments_etf": {
        "symbol": "ETF代码",
        "name": "ETF名称",
        "code": "ETF编码(纯数字)",
        "asset_type": "资产类型(etf)",
        "source": "数据源",
    },
}

# view 名 → DuckDB 视图名
_SCHEMA_VIEWS: dict[str, str] = {
    "daily": "kline_daily",
    "enriched": "kline_enriched",
    "index_daily": "kline_index_daily",
    "index_enriched": "kline_index_enriched",
    "index_instruments": "instruments_index",
    "etf_daily": "kline_etf_daily",
    "etf_enriched": "kline_etf_enriched",
    "etf_instruments": "instruments_etf",
    "minute": "kline_minute",
    "adj_factor": "adj_factor",
    "instruments": "instruments",
}


@router.get("/schema/{table}")
def table_schema(request: Request, table: str) -> list[dict]:
    """返回指定表的字段名、类型和中文说明。

    优先从 DuckDB DESCRIBE 读取(有数据时含精确类型)；
    视图不存在(无数据)时回退到 _TABLE_FIELD_DESC 静态定义。
    """
    view = _SCHEMA_VIEWS.get(table)
    if not view:
        return []
    desc_map = _TABLE_FIELD_DESC.get(view, {})
    repo = request.app.state.repo
    fields: list[dict] = []
    try:
        cols = repo.execute_all(f"DESCRIBE {view}")
        for col in cols:
            name = col[0]
            dtype = col[1]
            fields.append({
                "name": name,
                "type": dtype,
                "desc": desc_map.get(name, ""),
            })
    except Exception:  # noqa: BLE001
        # 视图不存在(本地无数据)，用静态字段定义兜底
        if desc_map:
            for name, desc in desc_map.items():
                fields.append({"name": name, "type": "—", "desc": desc})
    return fields


@router.get("/version")
def get_version(request: Request) -> dict:
    """返回当前项目版本号。

    优先读 app.__version__ (与 /health 接口同源, 唯一权威版本),
    回退到项目根 VERSION 文件, 最后兜底 v0.0.0。
    """
    from app import __version__

    # 1. 优先用 app.__version__ (唯一权威版本, 运行时从 frontend/package.json 加载)
    if __version__:
        v = __version__.strip()
        return {"version": v if v.startswith("v") else f"v{v}"}

    # 2. 回退到项目根 VERSION 文件
    from app.config import settings
    project_root = Path(settings.data_dir).parent
    version_file = project_root / "VERSION"
    if version_file.exists():
        v = version_file.read_text(encoding="utf-8").strip()
        if v:
            return {"version": v}

    return {"version": "v0.0.0"}


@router.post("/refresh-cache")
def refresh_cache(request: Request) -> dict:
    """重建 Polars 内存缓存 (clear + refresh), 不清数据、不清 alerts。

    用于跨天后缓存残留、或维表更新后手动刷新场景。
    与设置页「清理并刷新」的区别: 那个清前端 react-query, 这个重建后端 enriched 缓存。
    """
    repo = request.app.state.repo
    repo.clear_cache()
    repo.refresh_cache()
    # 清除 Overview 总览聚合结果缓存 + Screener 历史 TTL 缓存
    from app.api.overview import invalidate_overview_cache
    invalidate_overview_cache()
    from app.services.screener import ScreenerService
    ScreenerService.clear_history_cache()
    logger.info("refresh-cache: Polars 缓存已重建")
    return {"ok": True}


# --------------------------------------------------------------------------- #
# Wave 2 PR-4: 分钟分资产覆盖/缺口体检 + ETF 除权重算 + 日K健康与安全备份修复
# 只读体检路由与既有查看路由权限一致; 所有扫描写状态/清理/修复/重算路由统一挂 _MANAGE。
# --------------------------------------------------------------------------- #


async def _parse_json_object(request: Request) -> dict:
    """解析可选 JSON 请求体并强制校验为 dict（非对象如 []/标量/坏 JSON 统一返回 HTTP 400）。"""
    raw = await request.body()
    if not raw or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"请求体 JSON 格式非法: {exc}") from exc
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=400, detail="请求体必须为 JSON 对象")
    return parsed


@router.get("/minute/coverage")
def minute_coverage_status(request: Request) -> dict:
    """只读返回股票与 ETF 分钟覆盖摘要与持久化缺口计数（热路径零 Parquet 扫描）。"""
    from app.services import minute_coverage, minute_gaps

    data_dir = request.app.state.repo.store.data_dir
    return {
        "status": "ok",
        "by_asset": minute_coverage.asset_coverage_summary(data_dir),
        "persisted_gaps": minute_gaps.load_gap_state(data_dir),
    }


@router.get("/minute/gaps")
def get_minute_gaps(
    request: Request,
    asset_type: str = Query("all", description="stock | etf | all"),
) -> dict:
    """只读返回持久化的分钟缺口登记（热路径零 Parquet 扫描）。"""
    from app.services import minute_gaps

    if asset_type not in ("all", "stock", "etf"):
        raise HTTPException(status_code=400, detail="asset_type 仅支持 stock/etf/all")
    data_dir = request.app.state.repo.store.data_dir
    return {
        "status": "ok",
        **minute_gaps.load_gap_state(data_dir, asset_type=asset_type),
    }


@router.post("/minute/gaps/scan", dependencies=_MANAGE)
async def scan_minute_gaps_endpoint(request: Request) -> dict:
    """扫描股票/ETF 分钟分区缺口、刷新覆盖清单并持久化缺口状态（重 IO 在工作线程执行）。"""
    from app.market_time import cn_now
    from app.services import minute_gaps

    body = await _parse_json_object(request)
    asset_type = str(body.get("asset_type") or "all").strip().lower()
    if asset_type not in ("all", "stock", "etf"):
        raise HTTPException(status_code=400, detail="asset_type 仅支持 stock/etf/all")
    symbols = body.get("symbols")
    if symbols is not None and (not isinstance(symbols, list) or not all(isinstance(s, str) for s in symbols)):
        raise HTTPException(status_code=400, detail="symbols 必须为字符串数组或省略")
    dates = body.get("dates")
    if dates is not None and (not isinstance(dates, list) or not all(isinstance(d, str) for d in dates)):
        raise HTTPException(status_code=400, detail="dates 必须为字符串数组或省略")
    raw_limit = body.get("limit", minute_gaps.MAX_GAP_ROWS)
    if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or raw_limit < 1 or raw_limit > 20000:
        raise HTTPException(status_code=400, detail="limit 必须在 1..20000 之间")

    data_dir = request.app.state.repo.store.data_dir
    now = cn_now()
    assets = ("stock", "etf") if asset_type == "all" else (asset_type,)
    scoped_symbols = set(symbols) if symbols else None

    def _run_scan() -> dict:
        results: dict[str, dict] = {}
        for asset in assets:
            folder = minute_gaps.minute_dir_for_asset(data_dir, asset)
            res = minute_gaps.scan_minute_gaps(
                folder,
                today=now.date(),
                now_hm=(now.hour, now.minute),
                symbols=symbols,
                dates=dates,
                limit=raw_limit,
            )
            minute_gaps.record_gap_scan(
                data_dir,
                asset,
                res,
                scoped_symbols=scoped_symbols,
            )
            results[asset] = res
        return {
            "status": "ok",
            "results": results,
            "persisted_gaps": minute_gaps.load_gap_state(data_dir, asset_type=asset_type),
        }

    payload = await asyncio.to_thread(_run_scan)
    invalidate_data_cache("minute")
    invalidate_data_cache("etf_minute")
    return payload


@router.post("/minute/gaps/repair", dependencies=_MANAGE)
async def repair_minute_gaps_endpoint(request: Request) -> dict:
    """按日期/范围与资产类型补拉分钟缺口并幂等清理已补齐登记（重 IO 在工作线程执行）。"""
    from app.services import minute_gaps

    body = await _parse_json_object(request)
    asset_type = str(body.get("asset_type") or "stock").strip().lower()
    if asset_type not in ("stock", "etf"):
        raise HTTPException(status_code=400, detail="asset_type 仅支持 stock/etf")
    raw_start = body.get("start_date")
    raw_end = body.get("end_date")
    try:
        s_date = date.fromisoformat(str(raw_start)) if raw_start else None
        e_date = date.fromisoformat(str(raw_end)) if raw_end else None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"日期格式错误: {exc}") from exc

    repo = request.app.state.repo
    capset = getattr(request.app.state, "capabilities", None)
    try:
        res = await asyncio.to_thread(
            minute_gaps.repair_minute_gaps,
            repo,
            capset,
            asset_type=asset_type,
            dates=body.get("dates"),
            start_date=s_date,
            end_date=e_date,
            symbols=body.get("symbols"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    invalidate_data_cache("minute")
    invalidate_data_cache("etf_minute")
    return res


@router.post("/minute/gaps/clear", dependencies=_MANAGE)
async def clear_minute_gaps_endpoint(request: Request) -> dict:
    """清理持久化的分钟缺口登记（可按资产与日期过滤）。"""
    from app.services import minute_gaps

    body = await _parse_json_object(request)
    asset_type = str(body.get("asset_type") or "all").strip().lower()
    if asset_type not in ("all", "stock", "etf"):
        raise HTTPException(status_code=400, detail="asset_type 仅支持 stock/etf/all")
    data_dir = request.app.state.repo.store.data_dir
    state = await asyncio.to_thread(
        minute_gaps.clear_gap_state,
        data_dir,
        asset_type=asset_type,
        dates=body.get("dates"),
    )
    return {"status": "ok", **state}


@router.post("/etf/reconcile-adjustments", dependencies=_MANAGE)
async def reconcile_etf_adjustments_endpoint(request: Request) -> dict:
    """基于原始 ETF 日线与最新除权因子精准重算历史前复权 enriched 并失效分钟复权缓存。"""
    from app.services import etf_adjustment

    body = await _parse_json_object(request)
    symbols = body.get("symbols")
    if symbols is not None and not isinstance(symbols, list):
        raise HTTPException(status_code=400, detail="symbols 必须为字符串数组或省略")
    repo = request.app.state.repo
    try:
        res = await asyncio.to_thread(
            etf_adjustment.reconcile_etf_adjustments,
            repo,
            symbols=symbols,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "ok", **res}


@router.get("/daily/health")
def get_daily_health(
    request: Request,
    asset_type: str | None = Query(None, description="可选 stock | etf | index"),
) -> dict:
    """只读返回持久化的日 K 待修状态（热路径仅 stat + 小 JSON，零 Parquet 扫描）。"""
    from app.services import daily_health

    if asset_type is not None and asset_type not in daily_health.ASSET_LABELS:
        raise HTTPException(status_code=400, detail="asset_type 仅支持 stock/etf/index")
    data_dir = request.app.state.repo.store.data_dir
    snap = daily_health.snapshot(data_dir)
    entries = (
        [e for e in snap["entries"] if e["asset_type"] == asset_type]
        if asset_type is not None
        else snap["entries"]
    )
    return {
        "status": "ok",
        "pending_count": len(entries),
        "entries": entries,
        "revisions": snap["revisions"],
    }


@router.post("/daily/health/scan", dependencies=_MANAGE)
async def scan_daily_health_endpoint(request: Request) -> dict:
    """扫描历史日 K 异常并持久化待修清单（重 IO 在工作线程执行）。"""
    from app.services import data_integrity

    body = await _parse_json_object(request)
    raw_start = body.get("start_date")
    raw_end = body.get("end_date")
    try:
        s_date = date.fromisoformat(str(raw_start)) if raw_start else None
        e_date = date.fromisoformat(str(raw_end)) if raw_end else None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"日期格式错误: {exc}") from exc
    raw_lookback = body.get("lookback_days", data_integrity.SCAN_WINDOW_DAYS)
    if isinstance(raw_lookback, bool) or not isinstance(raw_lookback, int) or raw_lookback < 1 or raw_lookback > 3650:
        raise HTTPException(status_code=400, detail="lookback_days 必须在 1..3650 之间")

    data_dir = request.app.state.repo.store.data_dir
    try:
        return await asyncio.to_thread(
            data_integrity.scan_daily_health,
            data_dir,
            assets=body.get("assets"),
            start_date=s_date,
            end_date=e_date,
            lookback_days=raw_lookback,
            check_zero_volume=bool(body.get("check_zero_volume", True)),
            persist=bool(body.get("persist", True)),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/daily/repair-issues", dependencies=_MANAGE)
async def repair_daily_issues_endpoint(request: Request) -> dict:
    """按持久化待修清单（或显式异常列表）执行先备份后修补与衍生重算（重 IO 在工作线程执行）。"""
    from app.services import daily_health, data_integrity, repair_daily

    body = await _parse_json_object(request)

    repo = request.app.state.repo
    capset = getattr(request.app.state, "capabilities", None)
    data_dir = repo.store.data_dir

    raw_issues = body.get("issues")
    issues: list[data_integrity.IntegrityIssue] = []
    if raw_issues is not None:
        if not isinstance(raw_issues, list):
            raise HTTPException(status_code=400, detail="issues 必须为列表")
        for item in raw_issues:
            if not isinstance(item, dict):
                raise HTTPException(status_code=400, detail="issues 条目必须为 JSON 对象")
            try:
                asset = str(item.get("asset_type") or data_integrity.TABLE_FAMILY.get(item.get("table", ""), ""))
                table = item.get("table") or data_integrity.FAMILY_TABLE[asset]
                issues.append(
                    data_integrity.IntegrityIssue(
                        day=date.fromisoformat(str(item["day"])),
                        table=table,
                        kind=str(item.get("kind") or "bad_ohlc"),
                        symbols=tuple(item.get("symbols") or ()),
                        reason=str(item.get("reason") or ""),
                    )
                )
            except (KeyError, ValueError, TypeError) as exc:
                raise HTTPException(status_code=400, detail=f"无效的异常条目: {exc}") from exc
    else:
        asset_filter = body.get("asset_type")
        for entry in daily_health.pending_entries(data_dir, asset_type=asset_filter):
            table = data_integrity.FAMILY_TABLE.get(entry["asset_type"])
            if not table:
                continue
            issues.append(
                data_integrity.IntegrityIssue(
                    day=date.fromisoformat(entry["day"]),
                    table=table,
                    kind=entry.get("kind", "bad_ohlc"),
                    symbols=(entry["symbol"],) if entry.get("symbol") else (),
                    reason=entry.get("reason", ""),
                )
            )

    if not issues:
        return {"status": "noop", "repaired_partitions": 0, "pending_remaining": 0}

    check_zero_vol = body.get("check_zero_volume")
    if check_zero_vol is not None and not isinstance(check_zero_vol, bool):
        raise HTTPException(status_code=400, detail="check_zero_volume 必须为布尔值或省略")

    try:
        return await asyncio.to_thread(
            repair_daily.repair_integrity_issues,
            repo,
            capset,
            issues,
            recompute=bool(body.get("recompute", True)),
            check_zero_volume=check_zero_vol,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/daily/health/clear", dependencies=_MANAGE)
async def clear_daily_health_endpoint(request: Request) -> dict:
    """显式清理持久化的日 K 待修状态（需 confirm=true）。"""
    from app.services import daily_health

    body = await _parse_json_object(request)
    if not body.get("confirm"):
        raise HTTPException(status_code=400, detail="需传 confirm: true 以确认清理")
    assets = body.get("assets")
    asset_set = set(assets) if isinstance(assets, list) and assets else None
    data_dir = request.app.state.repo.store.data_dir
    snap = await asyncio.to_thread(daily_health.clear_assets, data_dir, asset_set)
    return {"status": "ok", "pending_count": len(snap["entries"]), "revisions": snap["revisions"]}
