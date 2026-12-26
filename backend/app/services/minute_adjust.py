"""分钟K复权投影与原始基准迁移 (与日K复权架构同构, 见 CONTRIBUTING §3.2)。

三层架构:
- 事实层: kline_minute / kline_etf_minute 存原始价 + 原始 amount (拉取 adjust='none',
  落盘后不可变)。原始价与成交额天然同口径, 均价线在存储层即正确。
- 因子层: 共享日K的 adj_factor (股票) / adj_factor_etf (ETF), 只追加。
- 投影层: 读取时复权 ratio = 截至 D 日累积因子 / 全部累积因子, 价格与 amount 同乘,
  volume 不变。amount 同乘保证 VWAP 与复权价严格同口径。当日 ratio 恒为 1
  (今天不可能有未来事件), 盘中实时路径整体短路。

基准标记 data/kline_minute/.raw_basis:
- 存在 → 分区已是原始口径: 读取应用复权投影, TickFlow 拉取 adjust='none'。
- 不存在 → 旧基准 (拉取时前复权, 混合口径): 读取原样返回, 拉取维持 adjust='forward'。
- 迁移任务把全部分区换算为原始口径后创建标记; 失败不标记, 幂等可续跑。

性能 (2026-09 本机实测, 133 万行/日真实分区):
- 单股单日 240 根: 复权 +6~9ms; 当日全市场: ratio 全 1 短路, 开销为零。
- 实现为「去重 (symbol,date) 小表 asof → hash join 贴回 → ratio=1 短路」三层。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from datetime import date, datetime, timezone
from pathlib import Path

import polars as pl

logger = logging.getLogger(__name__)

PRICE_COLS = ("open", "high", "low", "close")
ADJUSTED_COLS = ("open", "high", "low", "close", "amount")

_MARKER_NAME = ".raw_basis"
BASIS_DIR_NAME = ".basis"
VALID_BASIS = ("raw", "qfq_as_of_cutoff", "unknown")

# 因子表内存缓存: (data_dir, 表名) -> (源文件指纹元组, fs帧, total帧)。
# 因子表仅数千行 (全市场一年 ~5000 事件), 读盘 ~10ms, 按 (name, mtime_ns, size, ino) 失效。
_factor_cache: dict[tuple[str, str], tuple[tuple[tuple[str, int, int, int], ...], pl.DataFrame, pl.DataFrame]] = {}
_factor_cache_lock = threading.Lock()


def invalidate_factor_cache(
    data_dir: Path | str | None = None,
    asset_type: str | None = None,
) -> None:
    """显式失效分钟复权因子缓存（除权更新或清空数据后调用）。"""
    with _factor_cache_lock:
        if data_dir is None and asset_type is None:
            _factor_cache.clear()
            return
        target_dir = str(Path(data_dir)) if data_dir is not None else None
        target_table = (
            ("adj_factor_etf" if asset_type == "etf" else "adj_factor")
            if asset_type is not None
            else None
        )
        for key in list(_factor_cache):
            if (target_dir is None or key[0] == target_dir) and (
                target_table is None or key[1] == target_table
            ):
                _factor_cache.pop(key, None)


def minute_dir(data_dir: Path | str) -> Path:
    return Path(data_dir) / "kline_minute"


def _minute_root(data_dir: Path | str, minute_root: Path | str | None = None) -> Path:
    return Path(minute_root) if minute_root is not None else minute_dir(data_dir)


def marker_path(data_dir: Path | str, *, minute_root: Path | str | None = None) -> Path:
    return _minute_root(data_dir, minute_root) / _MARKER_NAME


def minute_basis_is_raw(data_dir: Path | str, *, minute_root: Path | str | None = None) -> bool:
    """分区数据是否已迁移为原始口径 (标记文件存在)。"""
    try:
        return marker_path(data_dir, minute_root=minute_root).exists()
    except (OSError, TypeError, ValueError):
        return False


def mark_minute_basis_raw(data_dir: Path | str, *, minute_root: Path | str | None = None) -> None:
    """迁移完成后创建标记。目录不存在时一并创建 (空库直接切新基准)。"""
    p = marker_path(data_dir, minute_root=minute_root)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.touch()


def minute_fetch_adjust(data_dir: Path | str) -> str:
    """TickFlow 分钟拉取的 adjust 参数: 已迁移 → 'none' (原始), 否则 'forward' (旧行为)。"""
    return "none" if minute_basis_is_raw(data_dir) else "forward"


# ================================================================
# 按日基准 sidecar: data/kline_minute/.basis/<YYYY-MM-DD>.json
# 位于隐藏目录, 不匹配 *.parquet glob; 原子写 mkstemp + fsync + os.replace。
# ================================================================

def _day_iso(trade_date) -> str:
    if isinstance(trade_date, datetime):
        return trade_date.date().isoformat()
    if isinstance(trade_date, date):
        return trade_date.isoformat()
    return date.fromisoformat(str(trade_date)[:10]).isoformat()


def basis_dir(data_dir: Path | str, *, minute_root: Path | str | None = None) -> Path:
    return _minute_root(data_dir, minute_root) / BASIS_DIR_NAME


def basis_path(
    data_dir: Path | str,
    trade_date,
    *,
    minute_root: Path | str | None = None,
) -> Path:
    return basis_dir(data_dir, minute_root=minute_root) / f"{_day_iso(trade_date)}.json"


def _load_day_basis(
    data_dir: Path | str,
    trade_date,
    *,
    minute_root: Path | str | None = None,
) -> tuple[dict | None, bool]:
    """读取某日基准 sidecar 并区分「文件不存在」与「文件存在但损坏」。

    返回 (payload, corrupt): 缺失 → (None, False); 坏字节/坏 JSON/非对象/读取失败
    → (None, True) 并打 WARNING。调用方在全局 .raw_basis 存在时把 corrupt 视为
    冲突 (fail-safe 拒绝二次复权投影)。
    """
    try:
        path = basis_path(data_dir, trade_date, minute_root=minute_root)
    except (OSError, ValueError, TypeError) as e:
        logger.warning("分钟基准 sidecar 路径解析失败(降级): %s: %s", trade_date, e)
        return None, False
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, False
    except (OSError, ValueError, TypeError) as e:
        logger.warning("分钟基准 sidecar 读取失败(按损坏降级): %s (%s: %s)", path, type(e).__name__, e)
        return None, True
    try:
        payload = json.loads(text)
    except ValueError as e:
        logger.warning("分钟基准 sidecar JSON 解析失败(按损坏降级): %s: %s", path, e)
        return None, True
    if not isinstance(payload, dict):
        logger.warning("分钟基准 sidecar 内容非对象(降级): %s", path)
        return None, True
    return payload, False


def read_day_basis(
    data_dir: Path | str,
    trade_date,
    *,
    minute_root: Path | str | None = None,
) -> dict | None:
    """读取某日基准 sidecar; 缺失/损坏均返回 None (损坏详情见 _load_day_basis)。"""
    payload, _corrupt = _load_day_basis(data_dir, trade_date, minute_root=minute_root)
    return payload


def write_day_basis(
    data_dir: Path | str,
    trade_date,
    *,
    basis: str,
    source: str,
    row_count: int | None = None,
    caliber_ok: bool | None = None,
    caliber_note: str | None = None,
    minute_root: Path | str | None = None,
) -> Path:
    """原子写入按日基准 sidecar (mkstemp + fsync + os.replace, 隐藏目录内)。"""
    if basis not in VALID_BASIS:
        raise ValueError(f"非法 basis: {basis!r}")
    day_s = _day_iso(trade_date)
    path = basis_path(data_dir, day_s, minute_root=minute_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "trade_date": day_s,
        "basis": basis,
        "source": source,
        "row_count": row_count,
        "caliber_ok": caliber_ok,
        "caliber_note": caliber_note,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    fd, tmp_name = tempfile.mkstemp(prefix=f".{day_s}.", suffix=".json.tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def resolve_day_basis(
    data_dir: Path | str,
    trade_date,
    *,
    minute_root: Path | str | None = None,
) -> dict:
    """解析某日口径: 全局 .raw_basis 与按日 sidecar 冲突时显式标记 conflict。

    返回字段: trade_date, basis, source (global/sidecar/conflict/none),
    conflict, global_raw, caliber_ok, sidecar。

    全局 .raw_basis 存在且当日 sidecar 文件存在但损坏 (坏字节/坏 JSON/非对象) 时,
    同样按冲突处理 (basis=unknown, source=conflict, conflict=True), fail-safe 拒绝
    读取侧二次复权投影。
    """
    day_s = _day_iso(trade_date)
    global_raw = minute_basis_is_raw(data_dir, minute_root=minute_root)
    sidecar, corrupt = _load_day_basis(data_dir, day_s, minute_root=minute_root)
    sidecar_basis = sidecar.get("basis") if sidecar is not None else None
    caliber_ok = sidecar.get("caliber_ok") if sidecar is not None else None
    sidecar_not_raw = sidecar is not None and (sidecar_basis != "raw" or caliber_ok is False)
    base = {
        "trade_date": day_s,
        "global_raw": global_raw,
        "caliber_ok": caliber_ok,
        "sidecar": sidecar,
    }
    if global_raw:
        if corrupt:
            return {
                **base,
                "basis": "unknown",
                "source": "conflict",
                "conflict": True,
            }
        if sidecar_not_raw:
            return {
                **base,
                "basis": sidecar_basis if sidecar_basis in VALID_BASIS else "unknown",
                "source": "conflict",
                "conflict": True,
            }
        return {
            **base,
            "basis": "raw",
            "source": "sidecar" if sidecar is not None else "global",
            "conflict": False,
        }
    if sidecar is not None:
        basis = sidecar_basis if sidecar_basis in VALID_BASIS else "unknown"
        if caliber_ok is False:
            basis = "unknown"
        return {**base, "basis": basis, "source": "sidecar", "conflict": False}
    return {**base, "basis": "unknown", "source": "none", "conflict": False}


def day_requires_raw(
    data_dir: Path | str,
    trade_date,
    *,
    minute_root: Path | str | None = None,
) -> bool:
    """该日是否必须按 raw 口径写入 (全局标记或当日 sidecar 明确 raw)。"""
    if minute_basis_is_raw(data_dir, minute_root=minute_root):
        return True
    sidecar = read_day_basis(data_dir, trade_date, minute_root=minute_root)
    return bool(
        sidecar is not None
        and sidecar.get("basis") == "raw"
        and sidecar.get("caliber_ok") is not False
    )


def has_any_day_basis(
    data_dir: Path | str,
    *,
    minute_root: Path | str | None = None,
) -> bool:
    """是否至少存在一个按日 sidecar (O(1) 目录扫描, 不读 JSON)。"""
    try:
        d = basis_dir(data_dir, minute_root=minute_root)
        if not d.is_dir():
            return False
        with os.scandir(d) as entries:
            for entry in entries:
                if entry.name.endswith(".json"):
                    return True
        return False
    except (OSError, TypeError, ValueError):
        return False


def any_day_requires_raw(
    data_dir: Path | str,
    start_date,
    end_date,
    *,
    minute_root: Path | str | None = None,
) -> bool:
    """[start_date, end_date] 内是否存在必须 raw 写入的日期。"""
    if start_date is None or end_date is None:
        return False
    if minute_basis_is_raw(data_dir, minute_root=minute_root):
        return True
    if not has_any_day_basis(data_dir, minute_root=minute_root):
        return False
    start = _as_date(start_date)
    end = _as_date(end_date)
    if end < start:
        return False
    cur = start
    while cur <= end:
        if day_requires_raw(data_dir, cur, minute_root=minute_root):
            return True
        cur = date.fromordinal(cur.toordinal() + 1)
    return False


def _as_date(value) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _factor_table_dir(data_dir: Path, asset_type: str) -> Path:
    return data_dir / ("adj_factor_etf" if asset_type == "etf" else "adj_factor")


def _load_factor_frames(data_dir: Path, asset_type: str) -> tuple[pl.DataFrame, pl.DataFrame]:
    """读因子表并构建 (symbol, trade_date, cum) 与 (symbol, total) 两帧, 按 mtime 缓存。

    返回空帧表示该资产类型无因子数据 (调用方按恒等处理)。
    """
    table_dir = _factor_table_dir(data_dir, asset_type)
    files = sorted(table_dir.glob("*.parquet")) if table_dir.exists() else []
    if not files:
        return (pl.DataFrame(), pl.DataFrame())
    stamp = tuple(
        (f.name, st.st_mtime_ns, st.st_size, st.st_ino)
        for f in files
        for st in (f.stat(),)
    )
    key = (str(data_dir), table_dir.name)
    with _factor_cache_lock:
        cached = _factor_cache.get(key)
        if cached is not None and cached[0] == stamp:
            return cached[1], cached[2]

    factors = pl.read_parquet([str(f) for f in files])
    if factors.is_empty() or not {"symbol", "trade_date", "ex_factor"}.issubset(factors.columns):
        frames = (pl.DataFrame(), pl.DataFrame())
    else:
        fs = (
            factors.with_columns(
                pl.col("trade_date").cast(pl.Date, strict=False),
                pl.col("ex_factor").cast(pl.Float64, strict=False),
            )
            .select("symbol", "trade_date", "ex_factor")
            .drop_nulls()
            .unique(subset=["symbol", "trade_date"])
            .sort(["symbol", "trade_date"])
            .with_columns(pl.col("ex_factor").cum_prod().over("symbol").alias("cum"))
        )
        total = fs.group_by("symbol").agg(pl.col("cum").last().alias("total"))
        frames = (fs.select("symbol", "trade_date", "cum"), total)
    with _factor_cache_lock:
        _factor_cache[key] = (stamp, frames[0], frames[1])
    return frames


def compute_ratio_pairs(
    df: pl.DataFrame,
    data_dir: Path | str,
    asset_type: str = "stock",
) -> pl.DataFrame:
    """为 df 中出现的去重 (symbol, 交易日) 对计算复权 ratio。

    返回 schema: symbol, _d (Date), _ratio。无因子/无事件时 _ratio 恒为 1。
    """
    if asset_type == "index" or df.is_empty() or "datetime" not in df.columns:
        return pl.DataFrame(schema={"symbol": pl.String, "_d": pl.Date, "_ratio": pl.Float64})
    fs, total = _load_factor_frames(Path(data_dir), asset_type)
    pairs = df.select(pl.col("symbol"), pl.col("datetime").dt.date().alias("_d")).unique()
    if fs.is_empty():
        return pairs.with_columns(pl.lit(1.0).alias("_ratio"))
    pairs = (
        pairs.sort(["symbol", "_d"])
        .join_asof(fs, left_on="_d", right_on="trade_date", by="symbol", strategy="backward", check_sortedness=False)
        .join(total, on="symbol", how="left")
        .with_columns(
            (pl.col("cum").fill_null(1.0) / pl.col("total").fill_null(1.0)).alias("_ratio")
        )
        .select("symbol", "_d", "_ratio")
    )
    return pairs


def apply_minute_adjustment(
    df: pl.DataFrame,
    data_dir: Path | str,
    asset_type: str = "stock",
) -> pl.DataFrame:
    """读取时复权投影: 价格与 amount 乘以 ratio (volume 不变), 纯函数无副作用。

    - 指数无复权概念, 原样返回;
    - 因子表为空 → ratio 恒 1, 原样返回 (fail-open, 与日K缺因子语义一致);
    - 当日/无事件数据 ratio 全 1, 短路返回原帧 (零拷贝)。
    """
    if df.is_empty() or asset_type == "index":
        return df
    cols = [c for c in ADJUSTED_COLS if c in df.columns]
    if not cols or "datetime" not in df.columns:
        return df
    pairs = compute_ratio_pairs(df, data_dir, asset_type)
    if pairs.is_empty() or (pairs["_ratio"] - 1.0).abs().max() <= 1e-12:
        return df
    out = (
        df.with_columns(pl.col("datetime").dt.date().alias("_d"))
        .join(pairs, on=["symbol", "_d"], how="left")
        .with_columns([pl.col(c) * pl.col("_ratio").fill_null(1.0) for c in cols])
        .drop(["_d", "_ratio"])
    )
    return out


# ================================================================
# 存量迁移: 拉取时前复权 (as-of-cutoff) 旧分区 → 原始口径
# 按日 audit_minute_day_vs_daily (OHL + amount) 判定, 不再用单点 close 锚点
# ================================================================

def _daily_frame_lookup(daily_dir: Path, trade_day: date) -> pl.DataFrame | None:
    """读某交易日日K分区 (原始 OHLC/amount)。分区缺失或读失败返回 None。"""
    part = daily_dir / f"date={trade_day.isoformat()}" / "part.parquet"
    if not part.exists():
        return None
    try:
        df = pl.read_parquet(part)
    except Exception as e:  # noqa: BLE001
        logger.warning("迁移读日K分区失败 %s: %s", part, e)
        return None
    if df.is_empty():
        return None
    keep = [c for c in ("symbol", "date", "open", "high", "low", "close", "volume", "amount") if c in df.columns]
    return df.select(keep)


def _scaled_minute_frame(df: pl.DataFrame, scale_map: dict[str, float]) -> pl.DataFrame:
    """仅对 OHLC 乘以 scale_T = total_T / cum_D (volume/amount 不动), 保序保 dtype。"""
    symbols = df["symbol"].cast(pl.Utf8).unique(maintain_order=True).to_list()
    scale_df = pl.DataFrame({
        "symbol": symbols,
        "_scale": [float(scale_map.get(s, 1.0)) for s in symbols],
    }, schema={"symbol": pl.String, "_scale": pl.Float64})
    out = df.join(scale_df, on="symbol", how="left").with_columns(
        pl.col("_scale").fill_null(1.0)
    )
    price_cols = [c for c in PRICE_COLS if c in df.columns]
    out = out.with_columns([
        (pl.col(c).cast(pl.Float64) * pl.col("_scale")).alias(c) for c in price_cols
    ])
    out = out.drop("_scale").select([
        pl.col(c).cast(df.schema[c]).alias(c) for c in df.columns
    ])
    return out


def migrate_minute_to_raw(
    data_dir: Path | str,
    write_lock: threading.Lock | None = None,
    progress_cb=None,
) -> dict:
    """把 kline_minute / kline_etf_minute 全部分区换算为原始口径, 成功后创建基准标记。

    逐日按 OHL + amount 交叉校验判定 (services/minute_caliber):
    - raw / raw_missing_close_auction → 已属原始口径, 跳过不缩放, 写 basis=raw sidecar;
    - qfq_as_of_cutoff → OHLC × scale_T = total_T / cum_D (amount 保持原始), 复验后原子替换;
    - mixed_or_unknown / 缺日K锚点 → 严格 fail-closed: 不改写、不建全局标记。
    仅当 failed==0, skipped_no_daily==0, mixed_or_unknown==0 时才创建 .raw_basis。

    返回统计: partitions / converted_symbols / skipped_no_daily / failed / marked /
    skipped_already_raw / mixed_or_unknown。
    """
    from app.services import minute_caliber

    data_dir = Path(data_dir)
    stats = {
        "partitions": 0,
        "converted_symbols": 0,
        "skipped_no_daily": 0,
        "failed": 0,
        "marked": False,
        "skipped_already_raw": 0,
        "mixed_or_unknown": 0,
    }
    if minute_basis_is_raw(data_dir):
        stats["marked"] = True
        return stats

    jobs: list[tuple[Path, Path, str]] = [
        (data_dir / "kline_minute", data_dir / "kline_daily", "stock"),
        (data_dir / "kline_etf_minute", data_dir / "kline_etf_daily", "etf"),
    ]
    seen_roots: list[Path] = []
    clean_roots: list[Path] = []
    for minute_root, daily_root, asset_type in jobs:
        if not minute_root.exists():
            continue
        seen_roots.append(minute_root)
        bad_before = stats["failed"] + stats["skipped_no_daily"] + stats["mixed_or_unknown"]
        partitions = sorted(p for p in minute_root.glob("date=*") if (p / "part.parquet").exists())
        for part_dir in partitions:
            trade_day = date.fromisoformat(part_dir.name[5:])
            stats["partitions"] += 1
            try:
                daily_df = _daily_frame_lookup(daily_root, trade_day)
                if daily_df is None:
                    # 无日K锚点的分区无法判定, 留待日K补齐后续跑
                    stats["skipped_no_daily"] += 1
                    continue
                part = part_dir / "part.parquet"
                df = pl.read_parquet(part)
                if df.is_empty() or "close" not in df.columns:
                    continue
                scales = minute_caliber.load_day_scale_map(
                    data_dir, trade_day, asset_type=asset_type,
                )
                result = minute_caliber.audit_minute_day_vs_daily(
                    df, daily_df, trade_day, adj_scale_map=scales or {},
                )
                classification = result["classification"]
                if classification in (
                    minute_caliber.CLASS_RAW,
                    minute_caliber.CLASS_RAW_MISSING_CLOSE_AUCTION,
                ):
                    stats["skipped_already_raw"] += 1
                    write_day_basis(
                        data_dir,
                        trade_day,
                        basis="raw",
                        source="migrate_minute_to_raw",
                        row_count=df.height,
                        caliber_ok=True,
                        caliber_note=classification,
                        minute_root=minute_root,
                    )
                elif classification == minute_caliber.CLASS_QFQ_AS_OF_CUTOFF:
                    fixed = _scaled_minute_frame(df, scales)
                    check = minute_caliber.audit_minute_day_vs_daily(fixed, daily_df, trade_day)
                    if check["classification"] not in (
                        minute_caliber.CLASS_RAW,
                        minute_caliber.CLASS_RAW_MISSING_CLOSE_AUCTION,
                    ):
                        stats["failed"] += 1
                        logger.warning(
                            "分钟分区迁移复验未通过 %s: %s",
                            part_dir.name, check["classification"],
                        )
                        continue
                    changed = sum(
                        1 for s in df["symbol"].cast(pl.Utf8).unique().to_list()
                        if abs(float(scales.get(s, 1.0)) - 1.0) > 1e-12
                    )
                    tmp = part.with_suffix(".parquet.tmp")
                    fixed.write_parquet(tmp)
                    if write_lock is not None:
                        with write_lock:
                            tmp.replace(part)
                    else:
                        tmp.replace(part)
                    stats["converted_symbols"] += changed
                    write_day_basis(
                        data_dir,
                        trade_day,
                        basis="raw",
                        source="migrate_minute_to_raw",
                        row_count=fixed.height,
                        caliber_ok=True,
                        caliber_note=f"{classification}->{check['classification']}",
                        minute_root=minute_root,
                    )
                else:
                    stats["mixed_or_unknown"] += 1
                    logger.warning(
                        "分钟分区口径无法归类, 拒绝改写 %s: %s",
                        part_dir.name, result.get("reason"),
                    )
            except Exception as e:  # noqa: BLE001
                stats["failed"] += 1
                logger.warning("分钟分区迁移失败 %s: %s", part_dir.name, e)
            if progress_cb is not None:
                progress_cb(stats)
        bad_after = stats["failed"] + stats["skipped_no_daily"] + stats["mixed_or_unknown"]
        if bad_after == bad_before:
            clean_roots.append(minute_root)

    if not seen_roots:
        # 空库直接切新基准 (与旧行为一致: 仅标股票根)
        clean_roots.append(minute_dir(data_dir))
    marked_roots: list[str] = []
    for root in clean_roots:
        mark_minute_basis_raw(data_dir, minute_root=root)
        marked_roots.append(str(root))
    stats["marked"] = bool(marked_roots)
    stats["marked_roots"] = marked_roots
    if marked_roots:
        logger.info(
            "分钟K已迁移为原始口径: %d 分区, 换算 %d symbol·日, 已属 raw 跳过 %d, 缺日K %d, 标记根 %s",
            stats["partitions"], stats["converted_symbols"],
            stats["skipped_already_raw"], stats["skipped_no_daily"],
            ", ".join(marked_roots),
        )
    return stats
