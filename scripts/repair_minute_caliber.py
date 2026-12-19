#!/usr/bin/env python3
"""离线幂等修复历史分钟K口径 (qfq-as-of-cutoff → raw) 的 CLI.

默认 --dry-run: 零写盘, 仅逐日跑口径交叉校验并输出 JSON 报告 (stdout 与可选
--report)。显式 --apply --backup-dir <dir> 才改写分区; --apply 默认先对目标
范围所有分区做只读分类预检 (all-or-nothing pre-flight gate), 只要存在任意
mixed_or_unknown / failed 日即拒绝改写任何分区 (0 写盘、打印阻断清单、非零退出),
分区与备份目录严格零写盘 (若传了 --report 仅写出 JSON 报告),
除非操作者显式传 --allow-skip-unknown (即便显式放行, 存在 mixed_or_unknown 或
非全库扫描时也绝不创建全局 .raw_basis):

  - qfq_as_of_cutoff: 先备份原 part.parquet 到 <backup-dir>/date=YYYY-MM-DD/
    并在 manifest.json 原子记录 size/rows/SHA-256; 校验 amount 为原始口径后
    仅把 open/high/low/close 乘以 scale_T = total_T / cum_D (volume/amount 不动);
    写临时文件 → 重读校验 schema/行数/OHLC 对日K匹配 → os.replace 原子替换 →
    写 basis=raw sidecar。
  - raw / raw_missing_close_auction: 已属原始口径 (含 688498 缺 15:00 收盘竞价
    形态, last_close/daily_close=1.0115 但 OHL 与日K原始一致; 以及日线 high/low
    被竞价刷新但分钟价格完全落在日线区间内的物理包含形态) → 跳过不缩放, 仅写
    basis=raw sidecar。
  - mixed_or_unknown: 拒绝写入 (报告标红), 不创建全局 .raw_basis。

仅当全库扫描 (未传 --start/--end) 且 100% 扫描分区均通过校验、
mixed_or_unknown==0、failed==0 时才创建 .raw_basis, 并在 manifest.json 记录
created_raw_basis。子范围 --start/--end 运行绝不创建全局 .raw_basis (避免范围外
旧 qfq 分区被读取侧二次复权)。

--verify-only 只读复核; --rollback <backup-dir> 逐日校验备份 SHA-256 与行数后
原子写回原分区, 若本次创建了 .raw_basis 一并移除并还原 sidecar; --rollback 的
--minute-dir 必须与 manifest.minute_dir 一致, 否则拒绝回滚。

典型用法 (仓库根目录):

    backend/.venv/bin/python scripts/repair_minute_caliber.py \
        --minute-dir data/kline_minute --daily-dir data/kline_daily \
        --adj-file data/adj_factor --cutoff 2026-10-09
    ... --apply --backup-dir /tmp/minute_caliber_backup
    ... --verify-only
    ... --rollback /tmp/minute_caliber_backup
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import sys
import tempfile
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import polars as pl

_ROOT = Path(__file__).resolve().parents[1]
_BACKEND = _ROOT / "backend"
if _BACKEND.is_dir() and str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from app.services import minute_adjust, minute_caliber  # noqa: E402, I001


# ---------------------------------------------------------------- 工具

def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
        _fsync_file(Path(tmp_name))
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _fsync_file(path: Path) -> None:
    """对已写入的临时文件执行 fsync (os.replace 前落盘)。"""
    with path.open("r+b") as fh:
        fh.flush()
        os.fsync(fh.fileno())


def _atomic_write_json(path: Path, payload: Any) -> None:
    data = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    _atomic_write_bytes(path, data)


def _atomic_copy(src: Path, dest: Path) -> None:
    """分块流式复制并原子替换 (不把大分区整文件读进内存)。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "wb") as out_fh, src.open("rb") as in_fh:
            while True:
                chunk = in_fh.read(1024 * 1024)
                if not chunk:
                    break
                out_fh.write(chunk)
            out_fh.flush()
        _fsync_file(Path(tmp_name))
        os.replace(tmp_name, dest)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _parse_day(value: str) -> date:
    return date.fromisoformat(value[:10])


def _load_factors(adj_path: Path | None, minute_dir: Path) -> pl.DataFrame | None:
    target = adj_path if adj_path is not None else minute_dir.parent / "adj_factor"
    try:
        if target.is_dir():
            files = sorted(target.glob("*.parquet"))
            if not files:
                return None
            return pl.read_parquet([str(f) for f in files])
        if target.is_file():
            return pl.read_parquet(target)
    except Exception as e:  # noqa: BLE001
        print(f"[WARN] 读取除权因子失败 {target}: {e}", file=sys.stderr)
    return None


def _load_daily(daily_dir: Path, day: date) -> pl.DataFrame:
    part = daily_dir / f"date={day.isoformat()}" / "part.parquet"
    if not part.exists():
        return pl.DataFrame()
    try:
        return pl.read_parquet(part)
    except Exception as e:  # noqa: BLE001
        print(f"[WARN] 读取日K失败 {part}: {e}", file=sys.stderr)
        return pl.DataFrame()


def _partition_days(minute_dir: Path, start: date | None, end: date | None) -> list[tuple[date, Path]]:
    out: list[tuple[date, Path]] = []
    if not minute_dir.is_dir():
        return out
    for p in sorted(minute_dir.glob("date=*/part.parquet")):
        name = p.parent.name
        if not name.startswith("date="):
            continue
        try:
            day = date.fromisoformat(name[5:])
        except ValueError:
            continue
        if start is not None and day < start:
            continue
        if end is not None and day > end:
            continue
        out.append((day, p))
    return out


def _classify_day(
    day: date,
    part: Path,
    daily_dir: Path,
    factors: pl.DataFrame | None,
    cutoff: date | None,
    *,
    max_missing_daily_ratio: float = minute_caliber.DEFAULT_MAX_MISSING_DAILY_RATIO,
    max_unknown_ratio: float = minute_caliber.DEFAULT_MAX_UNKNOWN_RATIO,
) -> dict:
    record: dict[str, Any] = {"date": day.isoformat(), "rows": None}
    try:
        record["size"] = part.stat().st_size
    except OSError:
        record["size"] = None
    try:
        sha, size = _sha256_file(part)
        record["sha256"] = sha
        record["size"] = size
    except OSError as e:
        record["sha256"] = None
        record["error"] = f"读取分区失败: {e}"
        return record
    try:
        df = pl.read_parquet(part)
    except Exception as e:  # noqa: BLE001
        record["error"] = f"读取 parquet 失败: {e}"
        return record
    record["rows"] = df.height
    record["symbols"] = df["symbol"].n_unique() if "symbol" in df.columns and df.height else 0
    daily_df = _load_daily(daily_dir, day)
    scales: dict[str, float] = {}
    if factors is not None and not factors.is_empty():
        scales = minute_caliber.build_scale_map_from_factors(factors, day, cutoff=cutoff)
    result = minute_caliber.audit_minute_day_vs_daily(
        df, daily_df, day, adj_scale_map=scales if scales else {},
        max_missing_daily_ratio=max_missing_daily_ratio,
        max_unknown_ratio=max_unknown_ratio,
    )
    record.update({
        "classification": result["classification"],
        "reason": result.get("reason"),
        "missing_daily": result.get("missing_daily", 0),
        "missing_daily_ratio": result.get("missing_daily_ratio", 0.0),
        "missing_daily_sample": result.get("missing_daily_sample", []),
        "suspended_zero_vol_count": result.get("suspended_zero_vol_count", 0),
        "unknown_symbols": result.get("unknown", 0),
        "unknown_anchored": result.get("unknown_anchored", 0),
        "unknown_ratio": result.get("unknown_ratio", 0.0),
        "unknown_sample": result.get("unknown_sample", []),
        "physical_containment": result.get("physical_containment", 0),
        "matched_raw": result.get("matched_raw", 0),
        "matched_raw_missing_close_auction": result.get("matched_raw_missing_close_auction", 0),
        "matched_qfq": result.get("matched_qfq", 0),
        "first_open_mismatch_count": result.get("first_open_mismatch_count", 0),
        "placeholder_open_tolerated": result.get("placeholder_open_tolerated", 0),
        "amount_ratio_median": result.get("amount_ratio_median"),
        "anomaly": result["classification"] == minute_caliber.CLASS_MIXED_OR_UNKNOWN,
    })
    record["_scales"] = scales
    record["_df"] = df
    record["_daily"] = daily_df
    return record


def _public_record(record: dict) -> dict:
    return {k: v for k, v in record.items() if not k.startswith("_")}


def _classify_kwargs(args) -> dict:
    return {
        "max_missing_daily_ratio": float(getattr(
            args, "max_missing_daily_ratio",
            minute_caliber.DEFAULT_MAX_MISSING_DAILY_RATIO,
        )),
        "max_unknown_ratio": float(getattr(
            args, "max_unknown_ratio",
            minute_caliber.DEFAULT_MAX_UNKNOWN_RATIO,
        )),
    }


def _empty_counts() -> dict[str, int]:
    return {
        "partitions": 0,
        "raw": 0,
        "raw_missing_close_auction": 0,
        "qfq_as_of_cutoff": 0,
        "mixed_or_unknown": 0,
        "failed": 0,
        "skipped_already_raw": 0,
        "converted": 0,
    }


def _bump_count(counts: dict[str, int], classification: str) -> None:
    if classification in counts:
        counts[classification] += 1


def _write_report(args, payload: dict) -> None:
    if getattr(args, "report", None):
        _atomic_write_json(Path(args.report), payload)


def _backup_conflicts_with_minute_dir(minute_dir: Path, backup_dir: Path) -> bool:
    """backup 目录不能与 minute 目录相同、位于其内部, 也不能是其父/祖先目录。"""
    try:
        m = minute_dir.resolve()
        b = backup_dir.resolve()
    except OSError:
        return True
    if b == m:
        return True
    for inner, outer in ((b, m), (m, b)):
        try:
            inner.relative_to(outer)
            return True
        except ValueError:
            continue
    return False


def _invalid_apply_args(args, minute_dir: Path) -> str | None:
    if not minute_dir.is_dir():
        return f"--minute-dir 不存在: {minute_dir}"
    if not args.backup_dir:
        return "--apply 必须同时提供 --backup-dir"
    backup_dir = Path(args.backup_dir)
    if _backup_conflicts_with_minute_dir(minute_dir, backup_dir):
        return (
            f"--backup-dir 不能位于 --minute-dir 内部或与之一致: "
            f"{backup_dir} vs {minute_dir}"
        )
    if (backup_dir / "manifest.json").exists():
        return f"--backup-dir 已存在 manifest.json, 拒绝覆盖备份: {backup_dir / 'manifest.json'}"
    return None


# ---------------------------------------------------------------- preflight

def _preflight_apply(
    partitions: list[tuple[date, Path]],
    daily_dir: Path,
    factors: pl.DataFrame | None,
    cutoff: date | None,
    classify_kwargs: dict,
) -> tuple[dict[str, int], list[dict]]:
    """--apply 前的只读全量分类预检 (零写盘), 返回 (计数, 阻断日清单)。"""
    counts = _empty_counts()
    blocked: list[dict] = []
    for day, part in partitions:
        counts["partitions"] += 1
        rec = _classify_day(
            day, part, daily_dir, factors, cutoff, **classify_kwargs,
        )
        if rec.get("error"):
            counts["failed"] += 1
            item = _public_record(rec)
            item["blocked_reason"] = "failed"
            blocked.append(item)
            continue
        classification = rec["classification"]
        _bump_count(counts, classification)
        if classification == minute_caliber.CLASS_MIXED_OR_UNKNOWN:
            item = _public_record(rec)
            item["blocked_reason"] = rec.get("reason") or "mixed_or_unknown"
            blocked.append(item)
        rec.clear()
    return counts, blocked


# ---------------------------------------------------------------- apply

def _run_apply(args, minute_dir: Path, daily_dir: Path, factors: pl.DataFrame | None,
               cutoff: date | None, partitions: list[tuple[date, Path]]) -> tuple[int, dict]:
    backup_root = Path(args.backup_dir)
    data_dir = minute_dir.parent
    marker = minute_dir / ".raw_basis"
    raw_basis_existed = marker.exists()
    is_full_scan = args.start is None and args.end is None
    classify_kwargs = _classify_kwargs(args)
    allow_skip_unknown = bool(getattr(args, "allow_skip_unknown", False))
    counts = _empty_counts()
    days_out: list[dict] = []
    anomalies: list[dict] = []
    errors: list[str] = []
    backup_root.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "version": 1,
        "created_at": _now_iso(),
        "minute_dir": str(minute_dir),
        "daily_dir": str(daily_dir),
        "cutoff": cutoff.isoformat() if cutoff else None,
        "full_scan": is_full_scan,
        "allow_skip_unknown": allow_skip_unknown,
        "raw_basis_existed_before": raw_basis_existed,
        "created_raw_basis": False,
        "days": {},
    }
    manifest_path = backup_root / "manifest.json"
    _atomic_write_json(manifest_path, manifest)

    for day, part in partitions:
        counts["partitions"] += 1
        rec = _classify_day(
            day, part, daily_dir, factors, cutoff, **classify_kwargs,
        )
        day_s = day.isoformat()
        if rec.get("error"):
            counts["failed"] += 1
            rec["action"] = "failed"
            anomalies.append(_public_record(rec))
            days_out.append(_public_record(rec))
            continue
        classification = rec["classification"]
        _bump_count(counts, classification)
        scales = rec.get("_scales") or {}
        df = rec["_df"]
        daily_df = rec["_daily"]
        if classification in (
            minute_caliber.CLASS_RAW,
            minute_caliber.CLASS_RAW_MISSING_CLOSE_AUCTION,
        ):
            counts["skipped_already_raw"] += 1
            rec["action"] = "skipped_already_raw"
            sidecar_before = minute_adjust.read_day_basis(
                data_dir, day, minute_root=minute_dir,
            )
            manifest["days"][day_s] = {
                "action": "skipped_already_raw",
                "classification": classification,
                "rows": rec.get("rows"),
                "size": rec.get("size"),
                "sha256": rec.get("sha256"),
                "sidecar_before": sidecar_before,
            }
            _atomic_write_json(manifest_path, manifest)
            try:
                minute_adjust.write_day_basis(
                    data_dir, day, basis="raw", source="repair_minute_caliber",
                    row_count=df.height, caliber_ok=True,
                    caliber_note=classification, minute_root=minute_dir,
                )
            except Exception as e:  # noqa: BLE001
                counts["failed"] += 1
                rec["action"] = "failed"
                rec["error"] = f"写 sidecar 失败: {e}"
                errors.append(f"{day_s}: {e}")
                anomalies.append(_public_record(rec))
        elif classification == minute_caliber.CLASS_QFQ_AS_OF_CUTOFF:
            rec["action"] = "scaled"
            sidecar_before = minute_adjust.read_day_basis(
                data_dir, day, minute_root=minute_dir,
            )
            backup_rel = f"date={day_s}/part.parquet"
            backup_path = backup_root / backup_rel
            try:
                _atomic_copy(part, backup_path)
            except Exception as e:  # noqa: BLE001
                counts["failed"] += 1
                rec["action"] = "failed"
                rec["error"] = f"备份失败: {e}"
                errors.append(f"{day_s}: {e}")
                anomalies.append(_public_record(rec))
                days_out.append(_public_record(rec))
                continue
            manifest["days"][day_s] = {
                "action": "scaled",
                "classification": classification,
                "rows": rec.get("rows"),
                "size": rec.get("size"),
                "sha256": rec.get("sha256"),
                "backup": backup_rel,
                "sidecar_before": sidecar_before,
            }
            # 先落 manifest (备份已就位), 再改写原分区
            _atomic_write_json(manifest_path, manifest)
            tmp = part.with_name(part.name + ".tmp")
            scaled_df: pl.DataFrame | None = None
            try:
                scaled_df = minute_adjust._scaled_minute_frame(df, scales)
                scaled_df.write_parquet(tmp)
                reread = pl.read_parquet(tmp)
                schema_ok = reread.schema == df.schema
                rows_ok = reread.height == df.height
                re_audit = minute_caliber.audit_minute_day_vs_daily(
                    reread, daily_df, day,
                    adj_scale_map=scales if scales else {},
                    **classify_kwargs,
                )
                cls_ok = re_audit["classification"] in (
                    minute_caliber.CLASS_RAW,
                    minute_caliber.CLASS_RAW_MISSING_CLOSE_AUCTION,
                )
                if not (schema_ok and rows_ok and cls_ok):
                    raise RuntimeError(
                        f"重读校验未通过 schema_ok={schema_ok} rows_ok={rows_ok} "
                        f"classification={re_audit['classification']}"
                    )
                _fsync_file(tmp)
                os.replace(tmp, part)
                minute_adjust.write_day_basis(
                    data_dir, day, basis="raw", source="repair_minute_caliber",
                    row_count=reread.height, caliber_ok=True,
                    caliber_note=f"{classification}->{re_audit['classification']}",
                    minute_root=minute_dir,
                )
                counts["converted"] += 1
                symbols = df["symbol"].cast(pl.Utf8).unique().to_list() if "symbol" in df.columns else []
                rec["converted_symbols"] = sum(
                    1 for s in symbols if abs(float(scales.get(s, 1.0)) - 1.0) > 1e-12
                )
                rec["verified_classification"] = re_audit["classification"]
            except Exception as e:  # noqa: BLE001
                counts["failed"] += 1
                rec["action"] = "failed"
                rec["error"] = str(e)
                errors.append(f"{day_s}: {e}")
                anomalies.append(_public_record(rec))
                manifest["days"][day_s]["action"] = "failed"
                manifest["days"][day_s]["error"] = str(e)
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
            _atomic_write_json(manifest_path, manifest)
        else:
            rec["action"] = "refused_unknown"
            rec["anomaly"] = True
            anomalies.append(_public_record(rec))
        days_out.append(_public_record(rec))

    # 全部目标日完成后自动复核 (重读全部目标分区)
    verify_failures = 0
    verify_days: list[dict] = []
    for day, part in partitions:
        vrec = _classify_day(
            day, part, daily_dir, factors, cutoff, **classify_kwargs,
        )
        passed = (
            not vrec.get("error")
            and vrec.get("classification") in (
                minute_caliber.CLASS_RAW,
                minute_caliber.CLASS_RAW_MISSING_CLOSE_AUCTION,
            )
        )
        vrec["verify_pass"] = passed
        if not passed:
            verify_failures += 1
        verify_days.append({"date": day.isoformat(), "verify_pass": passed,
                            "classification": vrec.get("classification")})
    all_verified = (
        bool(partitions)
        and verify_failures == 0
        and counts["mixed_or_unknown"] == 0
        and counts["failed"] == 0
    )
    created_raw_basis = False
    raw_basis_note: str | None = None
    if not is_full_scan:
        raw_basis_note = (
            "子范围 --start/--end 运行不创建全局 .raw_basis "
            "(仅全库扫描且全部通过时才创建)"
        )
    elif all_verified and not raw_basis_existed:
        minute_adjust.mark_minute_basis_raw(data_dir, minute_root=minute_dir)
        created_raw_basis = True
    manifest["created_raw_basis"] = created_raw_basis
    manifest["raw_basis_note"] = raw_basis_note
    manifest["verified"] = all_verified
    manifest["verify_failures"] = verify_failures
    manifest["finished_at"] = _now_iso()
    _atomic_write_json(manifest_path, manifest)

    payload = {
        "mode": "apply",
        "generated_at": _now_iso(),
        "minute_dir": str(minute_dir),
        "daily_dir": str(daily_dir),
        "cutoff": cutoff.isoformat() if cutoff else None,
        "full_scan": is_full_scan,
        "blocked": False,
        "allow_skip_unknown": allow_skip_unknown,
        "backup_dir": str(backup_root),
        "counts": counts,
        "raw_basis_existed_before": raw_basis_existed,
        "created_raw_basis": created_raw_basis,
        "raw_basis_note": raw_basis_note,
        "ok": all_verified,
        "verify_days": verify_days,
        "days": days_out,
        "anomalies": anomalies,
        "errors": errors,
    }
    _write_report(args, payload)
    return (0 if all_verified else 1), payload


# ---------------------------------------------------------------- dry-run / verify

def _run_scan(args, minute_dir: Path, daily_dir: Path, factors: pl.DataFrame | None,
              cutoff: date | None, partitions: list[tuple[date, Path]], *, verify_only: bool
              ) -> tuple[int, dict]:
    classify_kwargs = _classify_kwargs(args)
    counts = _empty_counts()
    days_out: list[dict] = []
    anomalies: list[dict] = []
    ok = bool(partitions)
    for day, part in partitions:
        counts["partitions"] += 1
        rec = _classify_day(
            day, part, daily_dir, factors, cutoff, **classify_kwargs,
        )
        if rec.get("error"):
            counts["failed"] += 1
            rec["action"] = "verify_fail" if verify_only else "failed"
            ok = False
            anomalies.append(_public_record(rec))
            days_out.append(_public_record(rec))
            continue
        classification = rec["classification"]
        _bump_count(counts, classification)
        if classification in (
            minute_caliber.CLASS_RAW,
            minute_caliber.CLASS_RAW_MISSING_CLOSE_AUCTION,
        ):
            counts["skipped_already_raw"] += 1
            if verify_only:
                rec["action"] = "verify_pass"
            else:
                rec["action"] = "skip_already_raw"
        elif classification == minute_caliber.CLASS_QFQ_AS_OF_CUTOFF:
            if verify_only:
                rec["action"] = "verify_fail"
                rec["anomaly"] = True
                anomalies.append(_public_record(rec))
                ok = False
            else:
                rec["action"] = "would_scale"
        else:
            rec["action"] = "verify_fail" if verify_only else "refuse_unknown"
            rec["anomaly"] = True
            anomalies.append(_public_record(rec))
            ok = False
        days_out.append(_public_record(rec))
    if verify_only:
        ok = ok and counts["mixed_or_unknown"] == 0 and counts["failed"] == 0
    payload = {
        "mode": "verify-only" if verify_only else "dry-run",
        "generated_at": _now_iso(),
        "minute_dir": str(minute_dir),
        "daily_dir": str(daily_dir),
        "cutoff": cutoff.isoformat() if cutoff else None,
        "counts": counts,
        "created_raw_basis": False,
        "ok": bool(ok) if verify_only else (counts["failed"] == 0),
        "days": days_out,
        "anomalies": anomalies,
    }
    _write_report(args, payload)
    return (0 if payload["ok"] else 1), payload


# ---------------------------------------------------------------- rollback

def _run_rollback(args, minute_dir: Path) -> tuple[int, dict]:
    backup_root = Path(args.rollback)
    manifest_path = backup_root / "manifest.json"
    if not manifest_path.is_file():
        return 2, {"mode": "rollback", "ok": False,
                   "error": f"找不到 manifest: {manifest_path}"}
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return 2, {"mode": "rollback", "ok": False, "error": f"manifest 读取失败: {e}"}
    manifest_minute_dir = manifest.get("minute_dir")
    if not manifest_minute_dir:
        return 2, {"mode": "rollback", "ok": False,
                   "error": "manifest 缺少 minute_dir, 拒绝回滚"}
    try:
        same_dir = Path(manifest_minute_dir).resolve() == minute_dir.resolve()
    except OSError as e:
        return 2, {"mode": "rollback", "ok": False, "error": f"minute_dir 解析失败: {e}"}
    if not same_dir:
        return 2, {
            "mode": "rollback", "ok": False,
            "error": (
                f"--minute-dir 与 manifest 记录不一致, 拒绝回滚: "
                f"{minute_dir} != {manifest_minute_dir}"
            ),
        }
    entries = manifest.get("days") or {}
    if not isinstance(entries, dict):
        return 2, {"mode": "rollback", "ok": False, "error": "manifest.days 非对象"}
    data_dir = minute_dir.parent
    # 第一遍: 逐日校验备份 SHA-256 与行数 (全部通过才写回)
    for day_s, entry in entries.items():
        if not isinstance(entry, dict) or not entry.get("backup"):
            continue
        backup_path = backup_root / entry["backup"]
        if not backup_path.is_file():
            return 1, {"mode": "rollback", "ok": False,
                       "error": f"备份缺失: {backup_path}"}
        try:
            sha, size = _sha256_file(backup_path)
        except OSError as e:
            return 1, {"mode": "rollback", "ok": False, "error": f"读取备份失败 {backup_path}: {e}"}
        if entry.get("sha256") and sha != entry["sha256"]:
            return 1, {"mode": "rollback", "ok": False,
                       "error": f"备份 SHA-256 不匹配 {day_s}: {sha} != {entry['sha256']}"}
        if entry.get("size") is not None and size != entry["size"]:
            return 1, {"mode": "rollback", "ok": False,
                       "error": f"备份大小不匹配 {day_s}: {size} != {entry['size']}"}
        try:
            rows = pl.read_parquet(backup_path).height
        except Exception as e:  # noqa: BLE001
            return 1, {"mode": "rollback", "ok": False, "error": f"备份 parquet 不可读 {day_s}: {e}"}
        if entry.get("rows") is not None and rows != entry["rows"]:
            return 1, {"mode": "rollback", "ok": False,
                       "error": f"备份行数不匹配 {day_s}: {rows} != {entry['rows']}"}

    restored_days: list[str] = []
    for day_s, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        if entry.get("backup"):
            backup_path = backup_root / entry["backup"]
            target = minute_dir / f"date={day_s}" / "part.parquet"
            _atomic_copy(backup_path, target)
        # 还原 sidecar
        sidecar_before = entry.get("sidecar_before")
        sidecar_path = minute_adjust.basis_path(data_dir, day_s, minute_root=minute_dir)
        if sidecar_before is None:
            try:
                if sidecar_path.exists():
                    sidecar_path.unlink()
            except OSError:
                pass
        else:
            _atomic_write_json(sidecar_path, sidecar_before)
        restored_days.append(day_s)

    removed_raw_basis = False
    if manifest.get("created_raw_basis") is True:
        marker = minute_dir / ".raw_basis"
        try:
            if marker.exists():
                marker.unlink()
                removed_raw_basis = True
        except OSError as e:
            return 1, {"mode": "rollback", "ok": False,
                       "error": f"移除 .raw_basis 失败: {e}",
                       "restored_days": restored_days}
    manifest["rolled_back_at"] = _now_iso()
    _atomic_write_json(manifest_path, manifest)
    payload = {
        "mode": "rollback",
        "generated_at": _now_iso(),
        "backup_dir": str(backup_root),
        "minute_dir": str(minute_dir),
        "ok": True,
        "restored_days": restored_days,
        "removed_raw_basis": removed_raw_basis,
    }
    _write_report(args, payload)
    return 0, payload


# ---------------------------------------------------------------- CLI

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="离线幂等修复历史分钟K口径 (默认 --dry-run 零写盘)",
    )
    p.add_argument("--minute-dir", default="data/kline_minute",
                   help="分钟K分区根目录 (含 date=YYYY-MM-DD/part.parquet)")
    p.add_argument("--daily-dir", default=None,
                   help="日K分区根目录 (默认 <minute-dir 父目录>/kline_daily)")
    p.add_argument("--adj-file", default=None,
                   help="除权因子 parquet 文件或目录 (默认 <minute-dir 父目录>/adj_factor)")
    p.add_argument("--start", default=None, help="起始日期 YYYY-MM-DD (含)")
    p.add_argument("--end", default=None, help="结束日期 YYYY-MM-DD (含)")
    p.add_argument("--cutoff", default=None,
                   help="前复权 as-of 截止日 YYYY-MM-DD (scale_T = total_T / cum_D)")
    p.add_argument("--dry-run", action="store_true", help="只读试算 (默认模式)")
    p.add_argument("--apply", action="store_true", help="执行改写 (需 --backup-dir)")
    p.add_argument(
        "--allow-skip-unknown", action="store_true",
        help="--apply 时显式允许跳过 mixed_or_unknown 分区 (默认任一分区未通过只读"
             "预检即拒绝改写任何分区); 即便显式放行也绝不创建全局 .raw_basis",
    )
    p.add_argument("--backup-dir", default=None, help="--apply 的备份目录 (不能位于 minute-dir 内)")
    p.add_argument(
        "--max-missing-daily-ratio", type=float,
        default=minute_caliber.DEFAULT_MAX_MISSING_DAILY_RATIO,
        help="缺日K锚点标的占分钟标的最大比例 (默认 0.01 = 1%%; 取值 [0, 1])",
    )
    p.add_argument(
        "--max-unknown-ratio", type=float,
        default=minute_caliber.DEFAULT_MAX_UNKNOWN_RATIO,
        help="有锚点标的中未知口径占比上限 (默认 0.005 = 0.5%%; 取值 [0, 1))",
    )
    p.add_argument("--verify-only", action="store_true", help="只读复核当前口径")
    p.add_argument("--rollback", default=None, metavar="BACKUP_DIR",
                   help="按备份 manifest 原子回滚")
    p.add_argument("--report", default=None, help="JSON 报告输出文件 (可选)")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    minute_dir = Path(args.minute_dir)

    if args.rollback:
        if args.apply or args.verify_only:
            print("--rollback 不能与 --apply/--verify-only 同时使用", file=sys.stderr)
            return 2
        rc, payload = _run_rollback(args, minute_dir)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return rc

    if args.apply and args.verify_only:
        print("--apply 与 --verify-only 不能同时使用", file=sys.stderr)
        return 2
    if args.apply and args.dry_run:
        print("--apply 与 --dry-run 不能同时使用", file=sys.stderr)
        return 2
    if args.dry_run and args.verify_only:
        print("--dry-run 与 --verify-only 不能同时使用", file=sys.stderr)
        return 2

    if not minute_dir.is_dir():
        print(f"--minute-dir 不存在: {minute_dir}", file=sys.stderr)
        return 2
    daily_dir = (
        Path(args.daily_dir) if args.daily_dir
        else minute_dir.parent / "kline_daily"
    )
    try:
        start = _parse_day(args.start) if args.start else None
        end = _parse_day(args.end) if args.end else None
        cutoff = _parse_day(args.cutoff) if args.cutoff else None
    except ValueError as e:
        print(f"日期格式非法 (需 YYYY-MM-DD): {e}", file=sys.stderr)
        return 2
    for name, upper_inclusive in (
        ("max_missing_daily_ratio", True),
        ("max_unknown_ratio", False),
    ):
        value = float(getattr(args, name))
        upper_ok = value <= 1.0 if upper_inclusive else value < 1.0
        if not (math.isfinite(value) and value >= 0.0 and upper_ok):
            bound = "[0, 1]" if upper_inclusive else "[0, 1)"
            print(
                f"--{name.replace('_', '-')} 必须在 {bound} 内: {value}",
                file=sys.stderr,
            )
            return 2
    partitions = _partition_days(minute_dir, start, end)

    if args.apply:
        err = _invalid_apply_args(args, minute_dir)
        if err:
            print(err, file=sys.stderr)
            return 2

    factors = _load_factors(Path(args.adj_file) if args.adj_file else None, minute_dir)

    if args.apply and not args.allow_skip_unknown:
        pre_counts, blocked = _preflight_apply(
            partitions, daily_dir, factors, cutoff, _classify_kwargs(args),
        )
        if blocked:
            for item in blocked:
                print(
                    f"[BLOCK] {item.get('date')} "
                    f"classification={item.get('classification')} "
                    f"reason={item.get('blocked_reason')} "
                    f"missing_daily_ratio={item.get('missing_daily_ratio')} "
                    f"unknown_ratio={item.get('unknown_ratio')} "
                    f"missing_daily_sample={item.get('missing_daily_sample')} "
                    f"unknown_sample={item.get('unknown_sample')}",
                    file=sys.stderr,
                )
            print(
                f"[BLOCK] --apply 前置拦截: {len(blocked)} 个分区未通过只读分类预检, "
                "拒绝改写任何分区 (分区与备份目录严格零写盘; 若传了 --report "
                "仅写出 JSON 报告); 如确认仅跳过这些分区可显式加 "
                "--allow-skip-unknown",
                file=sys.stderr,
            )
            payload = {
                "mode": "apply",
                "generated_at": _now_iso(),
                "minute_dir": str(minute_dir),
                "daily_dir": str(daily_dir),
                "cutoff": cutoff.isoformat() if cutoff else None,
                "full_scan": args.start is None and args.end is None,
                "backup_dir": str(Path(args.backup_dir)),
                "blocked": True,
                "ok": False,
                "allow_skip_unknown": False,
                "created_raw_basis": False,
                "counts": pre_counts,
                "blocking_days": blocked,
                "errors": [],
                "days": [],
                "anomalies": blocked,
            }
            _write_report(args, payload)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 2

    if args.apply:
        rc, payload = _run_apply(
            args, minute_dir, daily_dir, factors, cutoff, partitions,
        )
    else:
        rc, payload = _run_scan(
            args, minute_dir, daily_dir, factors, cutoff, partitions,
            verify_only=bool(args.verify_only),
        )
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
