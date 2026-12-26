"""日 K 修正与安全备份修补闭环（100% 纯 MIT 净室实现，零外部引擎依赖）。

提供两条清晰入口：
1. `run_repair_daily`：保留原有全管道日期范围回补入口，完全兼容既有调用方；
2. `repair_integrity_issues`：针对已确认异常的精准安全修补：
   - 阶段 1（暂存校验）：新拉取或传入的修补日 K 先落盘到独立 staging 目录并跑完
     `invalid_daily_rows` 复检，任何校验失败立即中止，正式分区纹丝不动；
   - 阶段 2（先备份后替换 + 失败自动回滚）：落盘前先将原分区完整备份到 `backup_dir`
     并写 SHA-256 清单与新建分区 `created_paths`（支持 `restore_daily_backup` fail-closed
     一键回滚），随后经 `repo.replace_daily_rows` 在共享写锁内原子替换；若阶段 2 替换或
     复检失败则自动回滚已改旧分区并清理新建分区；
   - 阶段 3（衍生清理/重算与精确状态收口）：同步调用 `repo.remove_enriched_rows` 清除
     `pre_listing` 等已删标的在 `kline_*_enriched` 中的残留、重算受影响的 `kline_*_enriched`
     （严守原始价 `raw_*` 与 `Q = raw * G` 语义）并刷新视图/缓存；仅对本次实际修复的
     `(asset_type, day, symbols)` 调用 `daily_health.complete`，绝不误清同日其他未修标的。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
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
from app.tickflow.capabilities import Cap, CapabilitySet
from app.tickflow.repository import KlineRepository

logger = logging.getLogger(__name__)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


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


def _validate_relative_backup_path(root: Path, raw_rel: Any) -> tuple[Path, Path]:
    if not isinstance(raw_rel, str) or not raw_rel.strip():
        raise ValueError("备份清单包含无效相对路径")
    rel = Path(raw_rel)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"备份目标路径越界: {raw_rel}")
    dst = root / rel
    cur = dst
    while True:
        if cur.is_symlink():
            raise ValueError(f"备份恢复拒绝符号链接路径: {cur}")
        if cur == root or cur == cur.parent:
            break
        cur = cur.parent
    resolved_dst = dst.resolve()
    try:
        resolved_dst.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"备份目标路径越界: {raw_rel}") from exc
    return rel, resolved_dst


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
    for asset, day in sorted(grouped):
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
    """按资产类型精确分流拉取修补日K（绝不静默错走股票通道）。"""
    from app.services import index_sync, kline_sync, preferences

    if not symbols:
        return pl.DataFrame(schema={"symbol": pl.String, "date": pl.Date})

    start_dt = datetime(target.day.year, target.day.month, target.day.day, 0, 0, 0)
    end_dt = datetime(target.day.year, target.day.month, target.day.day, 23, 59, 59)

    if target.asset_type == "stock":
        provider_name = preferences.get_daily_data_provider()
        if provider_name != "tickflow":
            from app.data_providers import custom as custom_sources

            if custom_sources.provider_has_dataset(provider_name, "daily"):
                provider = custom_sources.get_provider(provider_name)
                iter_daily = getattr(provider, "iter_daily", None)
                if callable(iter_daily):
                    chunks = [
                        df
                        for df in iter_daily(symbols, start_time=start_dt, end_time=end_dt)
                        if df is not None and not df.is_empty()
                    ]
                    return pl.concat(chunks, how="diagonal_relaxed") if chunks else pl.DataFrame()
                return provider.get_daily(symbols, start_time=start_dt, end_time=end_dt)
        if capset is not None and not capset.has(Cap.KLINE_DAILY_BATCH):
            raise ValueError("股票日K批量补拉需要 KLINE_DAILY_BATCH 权限")
        return kline_sync.sync_daily_batch(
            symbols,
            start_time=start_dt,
            end_time=end_dt,
        )

    if target.asset_type == "etf":
        return index_sync.fetch_etf_daily_batch(
            symbols,
            capset,
            start_time=start_dt,
            end_time=end_dt,
        )

    if target.asset_type == "index":
        return index_sync.fetch_index_daily_batch(
            symbols,
            capset,
            start_time=start_dt,
            end_time=end_dt,
        )

    raise ValueError(f"不支持自动补拉的资产类型: {target.asset_type}")


def restore_daily_backup(
    data_dir: Path | str,
    backup_dir: Path | str,
    *,
    write_lock=None,
) -> dict[str, Any]:
    """从安全备份目录原子恢复日 K 分区并清理新建分区（严格 fail-closed 校验 SHA-256）。"""
    from app.tickflow.repository import replace_with_retry

    root = Path(data_dir).resolve()
    bdir = Path(backup_dir).resolve()
    manifest_path = bdir / "backup_manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"备份清单不存在: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("备份清单格式非法: 根节点必须为 JSON 对象")

    files = manifest.get("files")
    if not isinstance(files, list):
        raise ValueError("备份清单格式非法: files 必须为数组")
    created_paths = manifest.get("created_paths", [])
    if not isinstance(created_paths, list):
        raise ValueError("备份清单格式非法: created_paths 必须为数组")

    # 第一遍 fail-closed 全量校验清单与备份文件完整性，避免半恢复状态
    validated_restores: list[tuple[Path, Path, Path]] = []
    for entry in files:
        if not isinstance(entry, dict):
            raise ValueError("备份清单条目必须为对象")
        rel, dst = _validate_relative_backup_path(root, entry.get("relative_path"))
        expected_hash = entry.get("sha256")
        if not isinstance(expected_hash, str) or not _SHA256_HEX_RE.match(expected_hash.lower()):
            raise ValueError(f"备份清单条目缺少合法 SHA-256 校验和: {rel.as_posix()}")
        src = (bdir / rel).resolve()
        try:
            src.relative_to(bdir)
        except ValueError as exc:
            raise ValueError(f"备份源路径越界: {rel.as_posix()}") from exc
        if not src.is_file():
            raise FileNotFoundError(f"备份文件缺失: {src}")
        if _sha256_file(src) != expected_hash.lower():
            raise ValueError(f"备份文件校验和失配: {src}")
        validated_restores.append((rel, src, dst))

    validated_created: list[tuple[Path, Path]] = []
    for raw_created in created_paths:
        rel, dst = _validate_relative_backup_path(root, raw_created)
        validated_created.append((rel, dst))

    restored: list[str] = []
    for rel, src, dst in validated_restores:
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(f"{dst.name}.restore.{uuid.uuid4().hex[:8]}.tmp")
        try:
            shutil.copy2(src, tmp)
            if write_lock is not None:
                with write_lock:
                    replace_with_retry(tmp, dst)
            else:
                replace_with_retry(tmp, dst)
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
        restored.append(rel.as_posix())

    removed_created: list[str] = []
    for rel, dst in validated_created:
        if write_lock is not None:
            with write_lock:
                existed = dst.exists()
                if existed:
                    dst.unlink()
        else:
            existed = dst.exists()
            if existed:
                dst.unlink()
        if existed:
            removed_created.append(rel.as_posix())
            try:
                if dst.parent.is_dir() and not any(dst.parent.iterdir()):
                    dst.parent.rmdir()
            except OSError:
                pass

    return {
        "status": "restored",
        "restored_files": restored,
        "removed_created_files": removed_created,
    }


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
            if not symbols:
                return 0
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
            if not symbols:
                return 0
            lf = lf.filter(pl.col("symbol").is_in(symbols))
        raw = lf.collect()
        if raw.is_empty():
            return 0
        enriched = compute_enriched(raw, factors=None, instruments=None)
        repo.append_index_enriched(enriched)
        return enriched.height
    return 0


def _write_backup_manifest(
    backup_dir: Path,
    *,
    run_id: str,
    backup_records: list[dict[str, Any]],
    created_paths: list[str],
) -> None:
    atomic_write_text(
        backup_dir / "backup_manifest.json",
        json.dumps(
            {
                "run_id": run_id,
                "created_at": datetime.now(CN_TZ).isoformat(timespec="seconds"),
                "files": backup_records,
                "created_paths": created_paths,
            },
            ensure_ascii=False,
            indent=2,
        ),
    )


def _relevant_remaining_issues(
    remaining: list,
    target: DailyRepairTarget,
) -> list:
    """局部标的修补复检时仅拦截全分区异常或涉及本次修补/删除标的的异常，不因同日其他未修标的误回滚。"""
    if target.symbols is None:
        return remaining
    scoped = set(target.symbols) | set(target.remove_only_symbols)
    relevant = []
    for issue in remaining:
        syms = getattr(issue, "symbols", ()) or ()
        if not syms or bool(scoped.intersection(syms)):
            relevant.append(issue)
    return relevant


def repair_integrity_issues(
    repo: KlineRepository,
    capset: CapabilitySet | None,
    issues,
    *,
    backup_dir: Path | None = None,
    fetch_frames: Callable[[DailyRepairTarget, list[str]], pl.DataFrame] | None = None,
    on_progress: Callable | None = None,
    recompute: bool = True,
    check_zero_volume: bool | None = None,
) -> dict[str, Any]:
    """安全备份并精准修补日 K 异常（阶段 1 暂存校验 → 阶段 2 备份替换/失败自动回滚 → 阶段 3 重算收口）。"""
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

    def _zero_vol_flag(asset_type: str) -> bool:
        if check_zero_volume is not None:
            return bool(check_zero_volume)
        return asset_type in ("stock", "etf")

    staged_frames: dict[DailyRepairTarget, pl.DataFrame] = {}
    need_fetch_map: dict[DailyRepairTarget, list[str]] = {}
    backup_records: list[dict[str, Any]] = []
    created_paths: list[str] = []

    try:
        # 阶段 1: 拉取并校验全部修补数据（校验失败前绝不触碰正式分区）
        for idx, target in enumerate(targets):
            label = daily_health.ASSET_LABELS.get(target.asset_type, target.asset_type)
            table = data_integrity.FAMILY_TABLE[target.asset_type]
            need_fetch_symbols: list[str]
            if target.symbols is None:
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
            need_fetch_map[target] = need_fetch_symbols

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
                    check_zero_volume=_zero_vol_flag(target.asset_type),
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

        # 阶段 2: 先备份再加锁原子替换正式日 K 分区；任何失败自动调用 restore_daily_backup 回滚
        effective_backup.mkdir(parents=True, exist_ok=True)
        _write_backup_manifest(
            effective_backup,
            run_id=run_id,
            backup_records=backup_records,
            created_paths=created_paths,
        )
        stage2_mutated = False
        try:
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
                else:
                    created_paths.append(rel_path.as_posix())
                _write_backup_manifest(
                    effective_backup,
                    run_id=run_id,
                    backup_records=backup_records,
                    created_paths=created_paths,
                )

                frame = staged_frames[target]
                stage2_mutated = True
                remaining_rows = repo.replace_daily_rows(
                    target.asset_type,
                    target.day,
                    frame,
                    symbols=list(target.symbols) if target.symbols is not None else None,
                    remove_symbols=list(target.remove_only_symbols),
                )
                # 纯删除类修补（如全分区皆为上市前脏行）删除分区后允许为 0 行；其余必须复检通过
                if remaining_rows > 0 or need_fetch_map[target]:
                    raw_remaining = data_integrity.inspect_daily_partition(
                        root,
                        table,
                        target.day,
                        listing_dates=listing_dates if target.asset_type == "stock" else None,
                        check_zero_volume=_zero_vol_flag(target.asset_type),
                    )
                    relevant = _relevant_remaining_issues(raw_remaining, target)
                    if relevant:
                        raise ValueError(
                            f"{target.day} {table} 替换后复检仍不通过 ({data_integrity.describe_issues(relevant)})"
                        )
        except Exception:
            if stage2_mutated:
                try:
                    restore_daily_backup(root, effective_backup, write_lock=repo._write_lock)
                except Exception as rollback_exc:  # noqa: BLE001
                    logger.error("Stage 2 自动回滚失败 (%s): %s", effective_backup, rollback_exc)
            raise

        # 仅对本次实际修复校验通过的目标解除 needs_raw（不误改同日其他未修标的）
        for target in targets:
            repaired_syms = (
                None
                if target.symbols is None
                else sorted(set(target.symbols) | set(target.remove_only_symbols))
            )
            daily_health.mark_raw_ready(
                root,
                target.asset_type,
                day=target.day,
                symbols=repaired_syms,
            )

        # 阶段 3: 仅在原始替换通过后清理已删标的 enriched 残留 + 重算受影响 enriched + 精确按标的收口
        repaired_scope_by_asset_day: dict[tuple[str, date], set[str] | None] = {}
        for issue in issue_list:
            asset = data_integrity.TABLE_FAMILY.get(issue.table)
            if asset is None:
                continue
            key = (asset, issue.day)
            syms = set(getattr(issue, "symbols", ()) or ())
            if not syms:
                repaired_scope_by_asset_day[key] = None
            else:
                prev = repaired_scope_by_asset_day.get(key, set())
                repaired_scope_by_asset_day[key] = (prev | syms) if prev is not None else None

        assets = {asset for asset, _ in repaired_scope_by_asset_day}
        recomputed_rows = 0
        removed_enriched_rows = 0
        if recompute and assets:
            # 1) 优先同步清理 pre_listing 等已从原始日 K 移除的标的在 kline_*_enriched 中的残留
            for target in targets:
                if target.remove_only_symbols:
                    removed_enriched_rows += repo.remove_enriched_rows(
                        target.asset_type,
                        target.day,
                        list(target.remove_only_symbols),
                    )

            # 2) 按资产重算受影响的 enriched（若某资产本次仅有纯删除标的，则无需无谓重算）
            for asset in sorted(assets):
                asset_days = sorted(day for a, day in repaired_scope_by_asset_day if a == asset)
                start_day = min(asset_days)
                scopes = [repaired_scope_by_asset_day[(asset, d)] for d in asset_days]
                if any(s is None for s in scopes):
                    recompute_syms: list[str] | None = None
                else:
                    recompute_syms = sorted(
                        {
                            sym
                            for target in targets
                            if target.asset_type == asset and target.symbols is not None
                            for sym in (set(target.symbols) - set(target.remove_only_symbols))
                        }
                    )
                if recompute_syms is None or recompute_syms:
                    emit(
                        "compute_enriched",
                        70,
                        f"重算 {daily_health.ASSET_LABELS[asset]} 自 {start_day} 起的受影响指标",
                    )
                    recomputed_rows += _recompute_asset_enriched(
                        repo,
                        asset,
                        start=start_day,
                        symbols=recompute_syms,
                    )
                for day in asset_days:
                    day_scope = repaired_scope_by_asset_day[(asset, day)]
                    daily_health.mark_enriched_ready(
                        root,
                        asset,
                        start=day,
                        symbols=sorted(day_scope) if day_scope is not None else None,
                        days={day},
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

            # 3) 仅移除本次实际修完的 (asset, day, symbols) 待修记录，严禁传 symbols=None 误清同日其他未修标的
            for (asset, day), day_scope in sorted(repaired_scope_by_asset_day.items()):
                daily_health.complete(
                    root,
                    asset,
                    start=day,
                    symbols=sorted(day_scope) if day_scope is not None else None,
                    days={day},
                )

        return {
            "status": "ok",
            "repaired_partitions": len(targets),
            "recomputed_rows": recomputed_rows,
            "removed_enriched_rows": removed_enriched_rows,
            "backup_dir": str(effective_backup),
            "backed_up_files": len(backup_records),
            "created_partitions": len(created_paths),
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
