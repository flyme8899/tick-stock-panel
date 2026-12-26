"""日 K 修正与安全备份修补闭环（100% 纯 MIT 净室实现，零外部引擎依赖）。

提供两条清晰入口：
1. `run_repair_daily`：保留原有全管道日期范围回补入口，完全兼容既有调用方；
2. `repair_integrity_issues`：针对已确认异常的精准安全修补：
   - 阶段 1（暂存校验）：新拉取或传入的修补日 K 先落盘到独立 staging 目录并跑完
     `invalid_daily_rows` / `inspect_daily_partition` 复检，任何校验失败立即中止，
     正式分区纹丝不动；
   - 阶段 2（先备份后替换）：落盘前先将原分区完整备份到 `backup_dir` 并写 SHA-256 清单
     （支持 `restore_daily_backup` 一键回滚），随后经 `repo.replace_daily_rows` 在写锁内
     原子替换；
   - 阶段 3（衍生重算与状态收口）：重算受影响的 `kline_*_enriched`（严守原始价 `raw_*` 与
     `Q = raw * G` 语义）并刷新视图/缓存；仅在原始校验与衍生重算均成功后才调用
     `daily_health.complete` 移除持久化待修记录，中断重启后待修记录绝不丢失。
"""
from __future__ import annotations

import hashlib
import json
import logging
import shutil
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

import polars as pl

from app.market_time import CN_TZ, cn_today
from app.services.fs_utils import atomic_write_text
from app.tickflow.capabilities import CapabilitySet
from app.tickflow.repository import KlineRepository

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DailyRepairTarget:
    asset_type: str
    day: date
    # None 表示整日回补；非空元组表示精确修补/清理指定标的
    symbols: tuple[str, ...] | None
    # 上市前脏行等确认应删除的标的
    remove_only_symbols: tuple[str, ...] = ()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def plan_daily_repair(issues) -> list[DailyRepairTarget]:
    """将异常清单按 `(asset_type, day)` 合并为确定性修补目标。"""
    from app.services.data_integrity import TABLE_FAMILY

    grouped: dict[tuple[str, date], set[str] | None] = {}
    removals: dict[tuple[str, date], set[str]] = {}
    for issue in issues:
        if issue.kind in {"unconfirmed", "recompute"}:
            continue
        asset = TABLE_FAMILY.get(issue.table)
        if asset is None:
            continue
        key = (asset, issue.day)
        syms = set(getattr(issue, "symbols", ()) or ())
        if issue.kind == "pre_listing" and syms:
            removals.setdefault(key, set()).update(syms)
            grouped.setdefault(key, set())
            continue
        if not syms:
            grouped[key] = None
        else:
            prev = grouped.get(key, set())
            grouped[key] = (prev | syms) if prev is not None else None

    targets: list[DailyRepairTarget] = []
    for (asset, day) in sorted(grouped):
        syms = grouped[(asset, day)]
        rem = tuple(sorted(removals.get((asset, day), ())))
        targets.append(
            DailyRepairTarget(
                asset_type=asset,
                day=day,
                symbols=tuple(sorted(syms)) if syms is not None else None,
                remove_only_symbols=rem,
            )
        )
    return targets


def _default_fetch_daily_frame(
    repo: KlineRepository,
    capset: CapabilitySet | None,
    target: DailyRepairTarget,
    symbols: list[str],
) -> pl.DataFrame:
    from app.services import kline_sync

    if not symbols:
        return pl.DataFrame(schema={"symbol": pl.String, "date": pl.Date})
    start_dt = datetime(target.day.year, target.day.month, target.day.day, 0, 0, 0)
    end_dt = datetime(target.day.year, target.day.month, target.day.day, 23, 59, 59)
    return kline_sync.sync_daily_batch(
        symbols,
        start_time=start_dt,
        end_time=end_dt,
    )


def restore_daily_backup(
    data_dir: Path | str,
    backup_dir: Path | str,
    *,
    write_lock=None,
) -> dict[str, Any]:
    """从安全备份目录原子恢复日 K 分区（校验备份清单 SHA-256）。"""
    from app.tickflow.repository import replace_with_retry

    root = Path(data_dir).resolve()
    bdir = Path(backup_dir)
    manifest_path = bdir / "backup_manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"备份清单不存在: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    restored: list[str] = []
    for entry in manifest.get("files", []):
        rel = Path(entry["relative_path"])
        src = bdir / rel
        if not src.is_file():
            raise FileNotFoundError(f"备份文件缺失: {src}")
        expected_hash = entry.get("sha256")
        if expected_hash and _sha256_file(src) != expected_hash:
            raise ValueError(f"备份文件校验和失配: {src}")
        dst = (root / rel).resolve()
        try:
            dst.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"备份目标路径越界: {rel}") from exc
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(f"{dst.name}.restore.{uuid.uuid4().hex[:8]}.tmp")
        shutil.copy2(src, tmp)
        if write_lock is not None:
            with write_lock:
                replace_with_retry(tmp, dst)
        else:
            replace_with_retry(tmp, dst)
        restored.append(rel.as_posix())
    return {"status": "restored", "restored_files": restored}


def _recompute_asset_enriched(
    repo: KlineRepository,
    asset_type: str,
    *,
    start: date,
    symbols: list[str] | None,
) -> int:
    root = Path(repo.store.data_dir)
    if asset_type == "etf":
        from app.services import etf_adjustment

        res = etf_adjustment.reconcile_etf_adjustments(repo, symbols=symbols)
        return int(res.get("repaired_rows", 0))

    if asset_type == "stock":
        from app.indicators.pipeline import _history_for, compute_enriched
        from app.parquet import scan_daily_parquet

        daily_dir = root / "kline_daily"
        parts = sorted(daily_dir.glob("date=*/part.parquet")) if daily_dir.is_dir() else []
        if not parts:
            return 0
        lf = scan_daily_parquet(parts, glob=False)
        if symbols is not None:
            lf = lf.filter(pl.col("symbol").is_in(symbols))
        raw = lf.collect()
        if raw.is_empty():
            return 0
        adj_dir = root / "adj_factor"
        adj_files = sorted(adj_dir.glob("*.parquet")) if adj_dir.is_dir() else []
        factors = (
            pl.concat([pl.read_parquet(f, glob=False) for f in adj_files], how="diagonal_relaxed")
            if adj_files
            else pl.DataFrame()
        )
        if not factors.is_empty() and symbols is not None and "symbol" in factors.columns:
            factors = factors.filter(pl.col("symbol").is_in(symbols))
        inst_path = root / "instruments" / "instruments.parquet"
        instruments = pl.read_parquet(inst_path, glob=False) if inst_path.is_file() else pl.DataFrame()
        if not instruments.is_empty() and symbols is not None and "symbol" in instruments.columns:
            instruments = instruments.filter(pl.col("symbol").is_in(symbols))
        st_history = _history_for(root)
        enriched = compute_enriched(
            raw,
            factors=factors if not factors.is_empty() else None,
            instruments=instruments if not instruments.is_empty() else None,
            st_history=st_history,
        )
        if symbols is None:
            enriched = enriched.filter(pl.col("date") >= start)
        if enriched.is_empty():
            return 0
        repo.append_enriched(enriched)
        return enriched.height

    if asset_type == "index":
        from app.indicators.pipeline import compute_enriched
        from app.parquet import scan_daily_parquet

        daily_dir = root / "kline_index_daily"
        parts = sorted(daily_dir.glob("date=*/part.parquet")) if daily_dir.is_dir() else []
        if not parts:
            return 0
        lf = scan_daily_parquet(parts, glob=False)
        if symbols is not None:
            lf = lf.filter(pl.col("symbol").is_in(symbols))
        raw = lf.collect()
        if raw.is_empty():
            return 0
        enriched = compute_enriched(raw, factors=None, instruments=None)
        repo.append_index_enriched(enriched)
        return enriched.height
    return 0


def repair_integrity_issues(
    repo: KlineRepository,
    capset: CapabilitySet | None,
    issues,
    *,
    backup_dir: Path | None = None,
    fetch_frames: Callable[[DailyRepairTarget, list[str]], pl.DataFrame] | None = None,
    on_progress: Callable | None = None,
    recompute: bool = True,
) -> dict[str, Any]:
    """安全备份并精准修补日 K 异常（阶段 1 暂存校验 → 阶段 2 备份替换 → 阶段 3 重算收口）。"""
    from app.services import daily_health, data_integrity

    root = Path(repo.store.data_dir)
    issue_list = list(issues)
    if issue_list:
        daily_health.record_issues(root, issue_list)

    targets = plan_daily_repair(issue_list)
    run_id = datetime.now(CN_TZ).strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:8]
    effective_backup = Path(backup_dir) if backup_dir is not None else (root / ".daily_repair_backups" / run_id)
    staging = root / ".daily_repair_staging" / run_id
    listing_dates = data_integrity.load_listing_dates(root)

    def emit(stage: str, pct: int, msg: str, *, stage_pct: int = 0) -> None:
        if on_progress:
            on_progress(stage, pct, msg, stage_pct=stage_pct)

    staged_frames: dict[DailyRepairTarget, pl.DataFrame] = {}
    backup_records: list[dict[str, Any]] = []

    try:
        # 阶段 1: 拉取并校验全部修补数据（校验失败前绝不触碰正式分区）
        for idx, target in enumerate(targets):
            label = daily_health.ASSET_LABELS.get(target.asset_type, target.asset_type)
            table = data_integrity.FAMILY_TABLE[target.asset_type]
            need_fetch_symbols: list[str]
            if target.symbols is None:
                # 整日修补：从既有分区提取标的集，若无则回退同资产维表
                part_file = root / table / f"date={target.day.isoformat()}" / "part.parquet"
                if part_file.is_file():
                    need_fetch_symbols = sorted(
                        set(pl.read_parquet(part_file, columns=["symbol"], glob=False)["symbol"].drop_nulls().to_list())
                    )
                else:
                    inst = repo.get_instruments_asset(target.asset_type)
                    need_fetch_symbols = (
                        sorted(set(inst["symbol"].drop_nulls().to_list()))
                        if (not inst.is_empty() and "symbol" in inst.columns)
                        else []
                    )
            else:
                need_fetch_symbols = sorted(set(target.symbols) - set(target.remove_only_symbols))

            emit(
                "sync_daily",
                int(40 * idx / max(len(targets), 1)),
                f"暂存校验 {target.day} {label}日K ({len(need_fetch_symbols)} 只)",
            )
            if need_fetch_symbols:
                if fetch_frames is not None:
                    incoming = fetch_frames(target, need_fetch_symbols)
                else:
                    incoming = _default_fetch_daily_frame(repo, capset, target, need_fetch_symbols)
                if incoming is None or incoming.is_empty():
                    raise ValueError(
                        f"数据源未返回 {target.day} 的修补日K ({', '.join(need_fetch_symbols[:10])})，原数据保持不变"
                    )
                if not {"symbol", "date"}.issubset(incoming.columns):
                    raise ValueError("修补日K缺少 symbol 或 date 列，原数据保持不变")
                incoming = incoming.with_columns(
                    pl.col("date").cast(pl.Date, strict=False),
                    pl.col("symbol").cast(pl.String),
                ).filter((pl.col("date") == target.day) & pl.col("symbol").is_in(need_fetch_symbols))
                incoming = incoming.unique(subset=["symbol", "date"], keep="last")
                bad = data_integrity.invalid_daily_rows(
                    incoming,
                    target.day,
                    listing_dates=listing_dates if target.asset_type == "stock" else None,
                    check_zero_volume=(target.asset_type in ("stock", "etf")),
                )
                if not bad.is_empty():
                    raise ValueError(f"修补日K {target.day} 仍存在异常行，已拒绝写入正式分区")
                missing = set(need_fetch_symbols) - set(incoming["symbol"].to_list())
                if missing:
                    raise ValueError(
                        f"{target.day} 修补日K缺少标的: {', '.join(sorted(missing)[:10])}，原数据保持不变"
                    )
            else:
                incoming = pl.DataFrame(schema={"symbol": pl.String, "date": pl.Date})

            stage_part = staging / table / f"date={target.day.isoformat()}"
            stage_part.mkdir(parents=True, exist_ok=True)
            incoming.write_parquet(stage_part / "part.parquet")
            staged_frames[target] = incoming

        # 阶段 2: 先备份再加锁原子替换正式日 K 分区
        effective_backup.mkdir(parents=True, exist_ok=True)
        for idx, target in enumerate(targets):
            table = data_integrity.FAMILY_TABLE[target.asset_type]
            emit(
                "sync_daily",
                45 + int(15 * idx / max(len(targets), 1)),
                f"备份并替换 {target.day} {table}",
            )
            rel_path = Path(table) / f"date={target.day.isoformat()}" / "part.parquet"
            src_part = root / rel_path
            part_backup_dir = effective_backup / table / f"date={target.day.isoformat()}"
            if src_part.is_file():
                part_backup_dir.mkdir(parents=True, exist_ok=True)
                dst_backup = part_backup_dir / "part.parquet"
                shutil.copy2(src_part, dst_backup)
                backup_records.append(
                    {
                        "relative_path": rel_path.as_posix(),
                        "sha256": _sha256_file(dst_backup),
                        "size": dst_backup.stat().st_size,
                    }
                )
            atomic_write_text(
                effective_backup / "backup_manifest.json",
                json.dumps(
                    {
                        "run_id": run_id,
                        "created_at": datetime.now(CN_TZ).isoformat(timespec="seconds"),
                        "files": backup_records,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
            )
            frame = staged_frames[target]
            repo.replace_daily_rows(
                target.asset_type,
                target.day,
                frame,
                symbols=list(target.symbols) if target.symbols is not None else None,
                remove_symbols=list(target.remove_only_symbols),
            )
            remaining = data_integrity.inspect_daily_partition(
                root,
                table,
                target.day,
                listing_dates=listing_dates if target.asset_type == "stock" else None,
                check_zero_volume=(target.asset_type in ("stock", "etf")),
            )
            if remaining:
                raise ValueError(
                    f"{target.day} {table} 替换后复检仍不通过 ({data_integrity.describe_issues(remaining)})"
                )
            daily_health.record_scan(
                root,
                [],
                assets=[target.asset_type],
                start=target.day,
                end=target.day,
                checked={(target.asset_type, target.day.isoformat())},
            )

        # 阶段 3: 仅在原始替换通过后重算衍生 enriched；未完成前 pending 状态继续持久化保留
        handled = {
            (data_integrity.TABLE_FAMILY[i.table], i.day.isoformat())
            for i in issue_list
            if i.table in data_integrity.TABLE_FAMILY
        }
        assets = {asset for asset, _ in handled}
        handled_days = {
            asset: {date.fromisoformat(day) for a, day in handled if a == asset}
            for asset in assets
        }
        recomputed_rows = 0
        if recompute and assets:
            entries = [
                e for e in daily_health.snapshot(root)["entries"]
                if (e["asset_type"], e["day"]) in handled
            ]
            for asset in sorted(assets):
                asset_entries = [e for e in entries if e["asset_type"] == asset]
                if not asset_entries:
                    continue
                start_day = min(date.fromisoformat(e["day"]) for e in asset_entries)
                sym_list = (
                    None
                    if any(e["symbol"] is None for e in asset_entries)
                    else sorted({str(e["symbol"]) for e in asset_entries})
                )
                emit(
                    "compute_enriched",
                    70,
                    f"重算 {daily_health.ASSET_LABELS[asset]} 自 {start_day} 起的受影响指标",
                )
                recomputed_rows += _recompute_asset_enriched(
                    repo,
                    asset,
                    start=start_day,
                    symbols=sym_list,
                )
                daily_health.mark_enriched_ready(
                    root,
                    asset,
                    start=start_day,
                    symbols=sym_list,
                    days=handled_days[asset],
                )
                repo.invalidate_enriched_asset(asset)

            repo.rebuild_views()
            try:
                from app.services.screener import ScreenerService

                for asset in assets:
                    ScreenerService.clear_history_cache(asset_type=asset)
            except Exception:  # noqa: BLE001
                pass
            try:
                from app.services.data_status_cache import invalidate_data_cache

                invalidate_data_cache(None)
            except Exception:  # noqa: BLE001
                pass

            for asset in sorted(assets):
                day_min = min(handled_days[asset])
                daily_health.complete(
                    root,
                    asset,
                    start=day_min,
                    symbols=None,
                    days=handled_days[asset],
                )

        return {
            "status": "ok",
            "repaired_partitions": len(targets),
            "recomputed_rows": recomputed_rows,
            "backup_dir": str(effective_backup),
            "backed_up_files": len(backup_records),
            "pending_remaining": len(daily_health.snapshot(root)["entries"]),
        }
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def run_repair_daily(
    repo: KlineRepository,
    capset: CapabilitySet,
    start_date: date,
    end_date: date | None = None,
    on_progress: Callable | None = None,
) -> dict:
    """修正 / 补全数据 — 复用盘后管道，日期范围由用户指定（100% 兼容旧调用签名）。"""
    today = cn_today()
    if start_date > today:
        return {"error": "起始日期不能晚于今天"}

    logger.info("repair_daily: run pipeline with override_start_date=%s", start_date)

    from app.jobs.daily_pipeline import run_now

    return run_now(repo, capset, on_progress=on_progress, override_start_date=start_date)
