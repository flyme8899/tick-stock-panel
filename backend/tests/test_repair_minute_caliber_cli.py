"""离线幂等历史分钟口径修复 CLI (scripts/repair_minute_caliber.py) 闭环测试。

覆盖:
- 默认 --dry-run 零写盘, 仅输出逐日分类与异常 JSON 报告;
- --backup-dir 位于 --minute-dir 内或相同 → 拒绝执行;
- --apply 还原 qfq 分区 / 跳过 raw 与 raw_missing_close_auction 分区 /
  拒写 mixed_or_unknown 分区且不建 .raw_basis;
- 全部通过时创建 .raw_basis 并记录 created_raw_basis;
- --verify-only 复核;
- --rollback 逐字节 SHA-256 还原并移除本次创建的 .raw_basis/还原 sidecar;
- 688498 缺 15:00 收盘竞价形态不缩放 (回滚后逐字节一致)。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from datetime import date, datetime
from pathlib import Path

import polars as pl
import pytest

from app.services import minute_adjust

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "repair_minute_caliber.py"
_SPEC = importlib.util.spec_from_file_location("repair_minute_caliber", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
repair_cli = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = repair_cli
_SPEC.loader.exec_module(repair_cli)

AA = "600001.SH"
STAR = "688498.SH"
QFQ_DAY = date(2026, 8, 20)
RAW_DAY = date(2026, 10, 9)
AUCTION_DAY = date(2026, 10, 12)
UNKNOWN_DAY = date(2026, 10, 13)
EX_DATE = date(2026, 9, 15)
EX_FACTOR = 1.25
CUTOFF = "2026-10-09"


def _minute_entries(entries: list[dict]) -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": [e["symbol"] for e in entries],
        "datetime": [e["datetime"] for e in entries],
        "open": [e["open"] for e in entries],
        "high": [e["high"] for e in entries],
        "low": [e["low"] for e in entries],
        "close": [e["close"] for e in entries],
        "volume": [e["volume"] for e in entries],
        "amount": [e["amount"] for e in entries],
    })


def _raw_bars(day: date, close: float = 10.0, amount: float = 1_000_000.0, symbol: str = AA) -> pl.DataFrame:
    return _minute_entries([
        {
            "symbol": symbol, "datetime": datetime(day.year, day.month, day.day, 9, 31),
            "open": 10.0, "high": 10.5, "low": 9.8, "close": 10.0,
            "volume": 100.0, "amount": amount * 0.4,
        },
        {
            "symbol": symbol, "datetime": datetime(day.year, day.month, day.day, 14, 57),
            "open": 10.0, "high": 10.5, "low": 9.8, "close": close,
            "volume": 100.0, "amount": amount * 0.6,
        },
    ])


def _qfq_bars(day: date, symbol: str = AA, scale: float = EX_FACTOR) -> pl.DataFrame:
    k = 1.0 / scale
    return _minute_entries([
        {
            "symbol": symbol, "datetime": datetime(day.year, day.month, day.day, 9, 31),
            "open": 10.0 * k, "high": 10.5 * k, "low": 9.8 * k, "close": 10.0 * k,
            "volume": 100.0, "amount": 400_000.0,
        },
        {
            "symbol": symbol, "datetime": datetime(day.year, day.month, day.day, 14, 57),
            "open": 10.0 * k, "high": 10.5 * k, "low": 9.8 * k, "close": 10.0 * k,
            "volume": 100.0, "amount": 600_000.0,
        },
    ])


def _daily(day: date, rows: list[dict]) -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": [r["symbol"] for r in rows],
        "date": [day] * len(rows),
        "open": [r.get("open", 10.0) for r in rows],
        "high": [r.get("high", 10.5) for r in rows],
        "low": [r.get("low", 9.8) for r in rows],
        "close": [r.get("close", 10.0) for r in rows],
        "volume": [200.0 for _ in rows],
        "amount": [r.get("amount", 1_000_000.0) for r in rows],
    })


def _write_part(root: Path, day: date, df: pl.DataFrame) -> Path:
    part = root / f"date={day.isoformat()}" / "part.parquet"
    part.parent.mkdir(parents=True, exist_ok=True)
    df.write_parquet(part)
    return part


def _snapshot(root: Path) -> dict[str, tuple[int, str]]:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            data = p.read_bytes()
            out[str(p.relative_to(root))] = (p.stat().st_mtime_ns, hashlib.sha256(data).hexdigest())
    return out


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _setup_dataset(tmp_path: Path, *, with_unknown: bool = True) -> dict:
    minute_dir = tmp_path / "kline_minute"
    daily_dir = tmp_path / "kline_daily"
    adj_dir = tmp_path / "adj_factor"
    adj_dir.mkdir(parents=True)
    pl.DataFrame(
        {
            "symbol": [AA, STAR],
            "trade_date": [EX_DATE, EX_DATE],
            "ex_factor": [EX_FACTOR, EX_FACTOR],
        },
        schema={"symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64},
    ).write_parquet(adj_dir / "all.parquet")

    qfq_part = _write_part(minute_dir, QFQ_DAY, _qfq_bars(QFQ_DAY))
    _write_part(daily_dir, QFQ_DAY, _daily(QFQ_DAY, [{"symbol": AA}]))

    raw_part = _write_part(minute_dir, RAW_DAY, _raw_bars(RAW_DAY))
    _write_part(daily_dir, RAW_DAY, _daily(RAW_DAY, [{"symbol": AA}]))

    # 688498 缺 15:00 收盘竞价: OHL 一致, close=10.115 (+1.15%), amount 低 1%
    auction_bars = _minute_entries([
        {
            "symbol": STAR, "datetime": datetime(2026, 10, 12, 9, 31),
            "open": 10.0, "high": 10.5, "low": 9.8, "close": 10.05,
            "volume": 100.0, "amount": 490_000.0,
        },
        {
            "symbol": STAR, "datetime": datetime(2026, 10, 12, 14, 57),
            "open": 10.05, "high": 10.4, "low": 9.9, "close": 10.115,
            "volume": 100.0, "amount": 500_000.0,
        },
    ])
    auction_part = _write_part(minute_dir, AUCTION_DAY, auction_bars)
    _write_part(daily_dir, AUCTION_DAY, _daily(AUCTION_DAY, [{"symbol": STAR}]))

    unknown_part = None
    if with_unknown:
        unknown_part = _write_part(
            minute_dir, UNKNOWN_DAY, _raw_bars(UNKNOWN_DAY, close=12.5),
        )
        _write_part(daily_dir, UNKNOWN_DAY, _daily(UNKNOWN_DAY, [{"symbol": AA}]))

    return {
        "minute_dir": minute_dir,
        "daily_dir": daily_dir,
        "adj_dir": adj_dir,
        "qfq_part": qfq_part,
        "raw_part": raw_part,
        "auction_part": auction_part,
        "unknown_part": unknown_part,
    }


def _base_args(ds: dict) -> list[str]:
    return [
        "--minute-dir", str(ds["minute_dir"]),
        "--daily-dir", str(ds["daily_dir"]),
        "--adj-file", str(ds["adj_dir"]),
        "--cutoff", CUTOFF,
    ]


def test_cli_default_dry_run_touches_nothing_and_reports_anomalies(tmp_path):
    ds = _setup_dataset(tmp_path)
    report = tmp_path / "dry_report.json"
    before_min = _snapshot(ds["minute_dir"])
    before_daily = _snapshot(ds["daily_dir"])

    rc = repair_cli.main([*_base_args(ds), "--report", str(report)])

    assert rc == 0
    # 零写盘: minute 目录逐字节无变化 (报告写在数据目录之外)
    assert _snapshot(ds["minute_dir"]) == before_min
    assert _snapshot(ds["daily_dir"]) == before_daily
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["mode"] == "dry-run"
    by_day = {d["date"]: d for d in payload["days"]}
    assert by_day[QFQ_DAY.isoformat()]["classification"] == "qfq_as_of_cutoff"
    assert by_day[QFQ_DAY.isoformat()]["action"] == "would_scale"
    assert by_day[RAW_DAY.isoformat()]["classification"] == "raw"
    assert by_day[AUCTION_DAY.isoformat()]["classification"] == "raw_missing_close_auction"
    assert by_day[AUCTION_DAY.isoformat()]["action"] == "skip_already_raw"
    assert by_day[UNKNOWN_DAY.isoformat()]["classification"] == "mixed_or_unknown"
    assert by_day[UNKNOWN_DAY.isoformat()]["action"] == "refuse_unknown"
    unknown_rec = by_day[UNKNOWN_DAY.isoformat()]
    assert unknown_rec["unknown_ratio"] == pytest.approx(1.0)
    assert unknown_rec["unknown_sample"] == [AA]
    assert unknown_rec["missing_daily_ratio"] == 0.0
    assert unknown_rec["missing_daily_sample"] == []
    assert unknown_rec["physical_containment"] == 0
    assert payload["counts"]["mixed_or_unknown"] == 1
    assert payload["anomalies"]
    assert payload["created_raw_basis"] is False
    assert not (ds["minute_dir"] / ".raw_basis").exists()


def test_cli_rejects_backup_dir_inside_or_equal_minute_dir(tmp_path):
    ds = _setup_dataset(tmp_path, with_unknown=False)
    before = _snapshot(ds["minute_dir"])
    for bad in (ds["minute_dir"], ds["minute_dir"] / "backups"):
        rc = repair_cli.main([
            *_base_args(ds), "--apply", "--backup-dir", str(bad),
        ])
        assert rc != 0
        assert _snapshot(ds["minute_dir"]) == before
        assert not (ds["minute_dir"] / ".raw_basis").exists()

    # --apply 缺 --backup-dir 也必须拒绝
    rc = repair_cli.main([*_base_args(ds), "--apply"])
    assert rc != 0
    assert _snapshot(ds["minute_dir"]) == before


def test_cli_apply_refuses_unknown_and_rollback_restores_bytes(tmp_path):
    ds = _setup_dataset(tmp_path, with_unknown=True)
    backup = tmp_path / "backup"
    original_qfq = _sha(ds["qfq_part"])
    original_raw = _sha(ds["raw_part"])
    original_auction = _sha(ds["auction_part"])
    original_unknown = _sha(ds["unknown_part"])
    qfq_bytes = ds["qfq_part"].read_bytes()

    report = tmp_path / "apply_report.json"
    rc = repair_cli.main([
        *_base_args(ds), "--apply", "--allow-skip-unknown",
        "--backup-dir", str(backup), "--report", str(report),
    ])
    assert rc == 1  # 存在 mixed_or_unknown → 未完全收敛
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["mode"] == "apply"
    assert payload["ok"] is False
    assert payload["allow_skip_unknown"] is True
    assert payload["created_raw_basis"] is False
    assert not (ds["minute_dir"] / ".raw_basis").exists()
    counts = payload["counts"]
    assert counts["qfq_as_of_cutoff"] == 1
    assert counts["raw"] == 1
    assert counts["raw_missing_close_auction"] == 1
    assert counts["mixed_or_unknown"] == 1
    assert counts["converted"] == 1
    assert counts["skipped_already_raw"] == 2

    # qfq 分区已还原为 raw: 价格 = raw, volume/amount 不变
    scaled = pl.read_parquet(ds["qfq_part"])
    assert scaled["open"].max() == pytest.approx(10.0)
    assert scaled["high"].max() == pytest.approx(10.5)
    assert scaled["low"].min() == pytest.approx(9.8)
    assert scaled["close"][-1] == pytest.approx(10.0)
    assert scaled["amount"].sum() == pytest.approx(1_000_000.0)
    assert scaled["volume"].sum() == pytest.approx(200.0)
    # raw / raw_missing / unknown 分区绝不改写
    assert _sha(ds["raw_part"]) == original_raw
    assert _sha(ds["auction_part"]) == original_auction
    assert _sha(ds["unknown_part"]) == original_unknown
    # sidecar: 通过校验的 raw 日期写入; unknown 不写
    assert minute_adjust.read_day_basis(ds["minute_dir"].parent, QFQ_DAY)["basis"] == "raw"
    assert minute_adjust.read_day_basis(ds["minute_dir"].parent, RAW_DAY)["basis"] == "raw"
    assert minute_adjust.read_day_basis(ds["minute_dir"].parent, AUCTION_DAY)["basis"] == "raw"
    assert minute_adjust.read_day_basis(ds["minute_dir"].parent, UNKNOWN_DAY) is None

    # 备份与 manifest 记录
    manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
    qfq_entry = manifest["days"][QFQ_DAY.isoformat()]
    assert qfq_entry["action"] == "scaled"
    assert qfq_entry["sha256"] == original_qfq
    assert qfq_entry["size"] == len(qfq_bytes)
    assert qfq_entry["rows"] == 2
    backup_file = backup / qfq_entry["backup"]
    assert backup_file.read_bytes() == qfq_bytes
    assert manifest["created_raw_basis"] is False

    # verify-only: 存在 unknown → 失败 (非零), 且零写盘
    before_verify = _snapshot(ds["minute_dir"])
    verify_report = tmp_path / "verify_report.json"
    rc_verify = repair_cli.main([
        *_base_args(ds), "--verify-only", "--report", str(verify_report),
    ])
    assert rc_verify == 1
    assert _snapshot(ds["minute_dir"]) == before_verify
    vpayload = json.loads(verify_report.read_text(encoding="utf-8"))
    assert vpayload["mode"] == "verify-only"
    assert vpayload["ok"] is False

    # rollback: 逐字节 SHA-256 还原 qfq 分区, 清理 sidecar
    rollback_report = tmp_path / "rollback_report.json"
    rc_rb = repair_cli.main([
        "--minute-dir", str(ds["minute_dir"]),
        "--rollback", str(backup),
        "--report", str(rollback_report),
    ])
    assert rc_rb == 0
    assert _sha(ds["qfq_part"]) == original_qfq
    assert _sha(ds["auction_part"]) == original_auction
    assert _sha(ds["unknown_part"]) == original_unknown
    for day in (QFQ_DAY, RAW_DAY, AUCTION_DAY, UNKNOWN_DAY):
        assert minute_adjust.read_day_basis(ds["minute_dir"].parent, day) is None
    assert not (ds["minute_dir"] / ".raw_basis").exists()


def test_cli_apply_converges_creates_raw_basis_and_rollback_removes_it(tmp_path):
    ds = _setup_dataset(tmp_path, with_unknown=False)
    backup = tmp_path / "backup2"
    original_qfq = _sha(ds["qfq_part"])
    original_auction = _sha(ds["auction_part"])

    report = tmp_path / "apply_ok.json"
    rc = repair_cli.main([
        *_base_args(ds), "--apply", "--backup-dir", str(backup), "--report", str(report),
    ])
    assert rc == 0
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["ok"] is True
    assert payload["created_raw_basis"] is True
    assert (ds["minute_dir"] / ".raw_basis").exists()
    manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["created_raw_basis"] is True
    assert manifest["raw_basis_existed_before"] is False

    # verify-only 全部通过, 且 zero write
    before = _snapshot(ds["minute_dir"])
    rc_v = repair_cli.main([*_base_args(ds), "--verify-only"])
    assert rc_v == 0
    assert _snapshot(ds["minute_dir"]) == before

    # rollback: 移除本次创建的 .raw_basis, 分区逐字节还原
    rc_rb = repair_cli.main([
        "--minute-dir", str(ds["minute_dir"]),
        "--rollback", str(backup),
    ])
    assert rc_rb == 0
    assert not (ds["minute_dir"] / ".raw_basis").exists()
    assert _sha(ds["qfq_part"]) == original_qfq
    assert _sha(ds["auction_part"]) == original_auction
    assert minute_adjust.read_day_basis(ds["minute_dir"].parent, QFQ_DAY) is None
    assert minute_adjust.read_day_basis(ds["minute_dir"].parent, AUCTION_DAY) is None


# ================================================================
# PR #307 收口 (Grok Bot 二轮): P1 子范围 .raw_basis + P2×2 + P3×1
# ================================================================

def test_cli_subrange_apply_never_creates_global_raw_basis(tmp_path):
    ds = _setup_dataset(tmp_path, with_unknown=False)
    backup = tmp_path / "subrange_backup"
    old_qfq = ds["qfq_part"]  # 2026-08-20 旧 qfq 分区, 在子范围之外
    before_qfq = _sha(old_qfq)
    report = tmp_path / "sub_report.json"

    rc = repair_cli.main([
        *_base_args(ds),
        "--start", RAW_DAY.isoformat(), "--end", RAW_DAY.isoformat(),
        "--apply", "--backup-dir", str(backup), "--report", str(report),
    ])
    assert rc == 0
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["full_scan"] is False
    assert payload["created_raw_basis"] is False
    assert payload.get("raw_basis_note")
    assert not (ds["minute_dir"] / ".raw_basis").exists()
    assert _sha(old_qfq) == before_qfq
    manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["created_raw_basis"] is False
    assert manifest["full_scan"] is False

    # 范围外旧 qfq 日读取不被二次复权: 无全局标记 → 原样返回 qfq 价 8.0 而非 6.4
    from app.services.price_basis import minute_reads_are_adjusted
    from app.tickflow.repository import DataStore, KlineRepository

    data_dir = ds["minute_dir"].parent
    assert minute_adjust.minute_basis_is_raw(data_dir) is False
    assert minute_reads_are_adjusted(data_dir, QFQ_DAY) is False
    repo = KlineRepository(DataStore(data_dir))
    out = repo._maybe_adjust_minute(_qfq_bars(QFQ_DAY), "stock")
    assert out["close"][0] == pytest.approx(10.0 / EX_FACTOR)


def test_cli_rejects_backup_dir_that_is_parent_or_ancestor(tmp_path):
    ds = _setup_dataset(tmp_path, with_unknown=False)
    before = _snapshot(ds["minute_dir"])
    for bad in (ds["minute_dir"].parent, ds["minute_dir"].parent.parent):
        rc = repair_cli.main([
            *_base_args(ds), "--apply", "--backup-dir", str(bad),
        ])
        assert rc != 0
        assert _snapshot(ds["minute_dir"]) == before
        assert not (ds["minute_dir"] / ".raw_basis").exists()

    m = ds["minute_dir"]
    assert repair_cli._backup_conflicts_with_minute_dir(m, m) is True
    assert repair_cli._backup_conflicts_with_minute_dir(m, m / "backups") is True
    assert repair_cli._backup_conflicts_with_minute_dir(m, m.parent) is True
    assert repair_cli._backup_conflicts_with_minute_dir(m, m.parent.parent) is True
    # 同级兄弟前缀目录 (如 kline_minute_bak) 仍放行
    sibling = m.with_name(m.name + "_bak")
    assert repair_cli._backup_conflicts_with_minute_dir(m, sibling) is False
    rc = repair_cli.main([
        *_base_args(ds), "--apply", "--backup-dir", str(sibling),
    ])
    assert rc == 0
    assert (sibling / "manifest.json").is_file()


def test_cli_rollback_rejects_mismatched_minute_dir(tmp_path, capsys):
    ds = _setup_dataset(tmp_path, with_unknown=False)
    backup = tmp_path / "backup_rb"
    assert repair_cli.main([
        *_base_args(ds), "--apply", "--backup-dir", str(backup),
    ]) == 0
    scaled_qfq = _sha(ds["qfq_part"])

    other = tmp_path / "other_minute"
    other_part = other / f"date={QFQ_DAY.isoformat()}" / "part.parquet"
    other_part.parent.mkdir(parents=True)
    other_part.write_bytes(b"untouched")
    other_before = _snapshot(other)
    capsys.readouterr()

    rc = repair_cli.main([
        "--minute-dir", str(other),
        "--rollback", str(backup),
    ])
    assert rc != 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert "--minute-dir" in payload["error"]
    assert "manifest" in payload["error"]
    assert _sha(ds["qfq_part"]) == scaled_qfq  # 未被误回滚
    assert _snapshot(other) == other_before  # 未误写其它目录
    assert (ds["minute_dir"] / ".raw_basis").exists()


def test_atomic_copy_streams_and_cleans_temp_on_failure(tmp_path, monkeypatch):
    src = tmp_path / "src.bin"
    payload = (b"0123456789abcdef" * 4096) * 64  # 4 MiB
    src.write_bytes(payload)
    dest_dir = tmp_path / "dest"
    dest = dest_dir / "part.parquet"

    def _boom(self):
        raise AssertionError("_atomic_copy 不应整文件 read_bytes")

    with monkeypatch.context() as m:
        m.setattr(Path, "read_bytes", _boom)
        repair_cli._atomic_copy(src, dest)
    assert dest.read_bytes() == payload
    assert [p.name for p in dest_dir.iterdir()] == ["part.parquet"]

    # 失败路径: os.replace 抛错 → 清理临时文件, 不产生目标文件
    dest2 = dest_dir / "part2.parquet"
    with monkeypatch.context() as m:
        m.setattr(repair_cli.os, "replace", lambda a, b: (_ for _ in ()).throw(
            RuntimeError("replace boom"),
        ))
        with pytest.raises(RuntimeError):
            repair_cli._atomic_copy(src, dest2)
    assert sorted(p.name for p in dest_dir.iterdir()) == ["part.parquet"]


def test_cli_apply_fsyncs_partition_tmp_before_replace(tmp_path, monkeypatch):
    ds = _setup_dataset(tmp_path, with_unknown=False)
    backup = tmp_path / "backup_fsync"
    synced: list[str] = []
    real_fsync = repair_cli._fsync_file

    def spy(path):
        synced.append(str(path))
        real_fsync(Path(path))

    monkeypatch.setattr(repair_cli, "_fsync_file", spy)
    rc = repair_cli.main([
        *_base_args(ds), "--apply", "--backup-dir", str(backup),
    ])
    assert rc == 0
    assert any(Path(p).name.endswith(".parquet.tmp") for p in synced)


# ================================================================
# PR-M3: --apply 默认全量前置拦截 + 有界缺锚点/离群闭环
# ================================================================

def test_cli_apply_preflight_blocks_all_writes_on_unknown_by_default(tmp_path, capsys):
    """默认 --apply 遇任一 mixed_or_unknown 日 → 0 写盘 (不建备份/manifest/标记)。"""
    ds = _setup_dataset(tmp_path, with_unknown=True)
    backup = tmp_path / "blocked_backup"
    report = tmp_path / "blocked_report.json"
    before_min = _snapshot(ds["minute_dir"])
    before_daily = _snapshot(ds["daily_dir"])
    before_adj = _snapshot(ds["adj_dir"])
    original_qfq = _sha(ds["qfq_part"])
    capsys.readouterr()

    rc = repair_cli.main([
        *_base_args(ds), "--apply", "--backup-dir", str(backup),
        "--report", str(report),
    ])

    assert rc != 0
    assert _snapshot(ds["minute_dir"]) == before_min
    assert _snapshot(ds["daily_dir"]) == before_daily
    assert _snapshot(ds["adj_dir"]) == before_adj
    assert _sha(ds["qfq_part"]) == original_qfq
    assert not backup.exists()
    assert not (ds["minute_dir"] / ".raw_basis").exists()
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["mode"] == "apply"
    assert payload["blocked"] is True
    assert payload["ok"] is False
    assert payload["counts"]["converted"] == 0
    assert payload["counts"]["mixed_or_unknown"] == 1
    assert [b["date"] for b in payload["blocking_days"]] == [UNKNOWN_DAY.isoformat()]
    blocked = payload["blocking_days"][0]
    assert blocked["classification"] == "mixed_or_unknown"
    assert blocked["unknown_ratio"] == pytest.approx(1.0)
    assert blocked["unknown_sample"] == [AA]
    captured = capsys.readouterr()
    assert "[BLOCK]" in captured.err
    assert UNKNOWN_DAY.isoformat() in captured.err


def test_cli_apply_allow_skip_unknown_never_creates_raw_basis(tmp_path, capsys):
    """显式 --allow-skip-unknown 放行已知日, 但存在 mixed_or_unknown 绝不建全局标记。"""
    ds = _setup_dataset(tmp_path, with_unknown=True)
    backup = tmp_path / "allow_backup"
    report = tmp_path / "allow_report.json"
    original_unknown = _sha(ds["unknown_part"])
    original_qfq = _sha(ds["qfq_part"])

    rc = repair_cli.main([
        *_base_args(ds), "--apply", "--allow-skip-unknown",
        "--backup-dir", str(backup), "--report", str(report),
    ])

    assert rc != 0  # 仍有未收敛日
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["ok"] is False
    assert payload["allow_skip_unknown"] is True
    assert payload["blocked"] is False
    assert payload["created_raw_basis"] is False
    assert not (ds["minute_dir"] / ".raw_basis").exists()
    assert payload["counts"]["converted"] == 1
    assert payload["counts"]["mixed_or_unknown"] == 1
    assert _sha(ds["unknown_part"]) == original_unknown
    assert _sha(ds["qfq_part"]) != original_qfq
    manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["created_raw_basis"] is False
    assert manifest["allow_skip_unknown"] is True


def _bounded_dataset(tmp_path: Path, total: int = 500) -> dict:
    """500 只: 1 只缺日K锚点 (0.2%) + 2 只脏因子 (0.4%) + 497 只 qfq。"""
    minute_dir = tmp_path / "kline_minute"
    daily_dir = tmp_path / "kline_daily"
    adj_dir = tmp_path / "adj_factor"
    adj_dir.mkdir(parents=True)
    symbols = [f"6{i:05d}.SH" for i in range(total)]
    missing, dirty = symbols[0], symbols[1:3]

    minute_rows: list[tuple] = []
    daily_rows: list[dict] = []
    factor_rows: list[tuple] = []
    for s in symbols:
        if s == missing:
            minute_rows.extend(_bounded_minute_rows(QFQ_DAY, s, 12.34, 12.6, 12.1, 12.5, 1_000_000.0))
            continue
        factor_rows.append((s, EX_DATE, EX_FACTOR))
        daily_rows.append({
            "symbol": s, "open": 10.0, "high": 10.5, "low": 9.8,
            "close": 10.0, "volume": 200.0, "amount": 1_000_000.0,
        })
        k = 0.7 if s in dirty else 1.0 / EX_FACTOR  # 0.7: 既非 raw 也非 qfq
        minute_rows.extend(_bounded_minute_rows(
            QFQ_DAY, s, 10.0 * k, 10.5 * k, 9.8 * k, 10.0 * k, 1_000_000.0,
        ))

    _write_part(minute_dir, QFQ_DAY, _bounded_minute_frame(minute_rows))
    _write_part(daily_dir, QFQ_DAY, _bounded_daily(daily_rows))
    pl.DataFrame(
        {
            "symbol": [r[0] for r in factor_rows],
            "trade_date": [r[1] for r in factor_rows],
            "ex_factor": [r[2] for r in factor_rows],
        },
        schema={"symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64},
    ).write_parquet(adj_dir / "all.parquet")
    return {
        "minute_dir": minute_dir, "daily_dir": daily_dir, "adj_dir": adj_dir,
        "qfq_part": minute_dir / f"date={QFQ_DAY.isoformat()}" / "part.parquet",
        "missing": missing, "dirty": dirty,
    }


def _bounded_minute_rows(day: date, symbol: str, o: float, h: float, low_: float, c: float,
                         amount: float) -> list[tuple]:
    return [
        (symbol, datetime(day.year, day.month, day.day, 9, 31), o, h, low_, c, 100.0, amount * 0.4),
        (symbol, datetime(day.year, day.month, day.day, 14, 57), o, h, low_, c, 100.0, amount * 0.6),
    ]


def _bounded_minute_frame(rows: list[tuple]) -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": [r[0] for r in rows],
        "datetime": [r[1] for r in rows],
        "open": [r[2] for r in rows],
        "high": [r[3] for r in rows],
        "low": [r[4] for r in rows],
        "close": [r[5] for r in rows],
        "volume": [r[6] for r in rows],
        "amount": [r[7] for r in rows],
    })


def test_cli_bounded_tolerance_apply_and_verify_closure(tmp_path):
    """轻微缺锚点+离群日: 可配置阈值生效, apply 成功换算且 verify-only 闭环通过。"""
    ds = _bounded_dataset(tmp_path)
    # 收紧 unknown 阈值 → 该日被拦截 (dry-run 报告体现)
    tight = tmp_path / "tight.json"
    rc = repair_cli.main([
        *_base_args(ds), "--max-unknown-ratio", "0.001", "--report", str(tight),
    ])
    assert rc == 0  # dry-run 的 ok 仅看 failed
    tpayload = json.loads(tight.read_text(encoding="utf-8"))
    tday = tpayload["days"][0]
    assert tday["classification"] == "mixed_or_unknown"

    # 默认阈值: qfq 通过并转换; 缺锚点标的按 scale=1.0 保持不变
    backup = tmp_path / "bounded_backup"
    report = tmp_path / "bounded_apply.json"
    rc = repair_cli.main([
        *_base_args(ds), "--apply", "--backup-dir", str(backup),
        "--report", str(report),
    ])
    assert rc == 0
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["ok"] is True
    assert payload["created_raw_basis"] is True
    assert payload["counts"]["converted"] == 1
    assert (ds["minute_dir"] / ".raw_basis").exists()
    stored = pl.read_parquet(ds["qfq_part"])
    good_close = stored.filter(pl.col("symbol") == "600003.SH")["close"].to_list()
    assert good_close[-1] == pytest.approx(10.0)
    missing_rows = stored.filter(pl.col("symbol") == ds["missing"])
    assert missing_rows["close"][-1] == pytest.approx(12.5)  # scale=1.0 不变
    dirty_rows = stored.filter(pl.col("symbol") == ds["dirty"][0])
    assert dirty_rows["close"][-1] == pytest.approx(10.0 * 0.7 * EX_FACTOR)

    # 转换后 --verify-only 复核闭环通过且零写盘
    before = _snapshot(ds["minute_dir"])
    rc_v = repair_cli.main([*_base_args(ds), "--verify-only"])
    assert rc_v == 0
    assert _snapshot(ds["minute_dir"]) == before


def _bounded_daily(rows: list[dict]) -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": [r["symbol"] for r in rows],
        "date": [QFQ_DAY] * len(rows),
        "open": [r.get("open", 10.0) for r in rows],
        "high": [r.get("high", 10.5) for r in rows],
        "low": [r.get("low", 9.8) for r in rows],
        "close": [r.get("close", 10.0) for r in rows],
        "volume": [r.get("volume", 200.0) for r in rows],
        "amount": [r.get("amount", 1_000_000.0) for r in rows],
    })


# ================================================================
# PR-M3 收口: 行内重读透传阈值 / 库与 CLI 参数校验
# ================================================================

def _thin_anchor_or_outlier_dataset(tmp_path: Path, *, total: int = 200,
                                    missing: int = 0, dirty: int = 0) -> dict:
    """qfq 日: 可配置缺日K锚点/脏因子标的数量 (默认其余为正常 qfq)."""
    minute_dir = tmp_path / "kline_minute"
    daily_dir = tmp_path / "kline_daily"
    adj_dir = tmp_path / "adj_factor"
    adj_dir.mkdir(parents=True)
    symbols = [f"6{i:05d}.SH" for i in range(total)]
    missing_syms = set(symbols[:missing])
    dirty_syms = set(symbols[missing:missing + dirty])
    minute_rows: list[tuple] = []
    daily_rows: list[dict] = []
    factor_rows: list[tuple] = []
    for s in symbols:
        if s in missing_syms:
            minute_rows.extend(_bounded_minute_rows(
                QFQ_DAY, s, 12.34, 12.6, 12.1, 12.5, 1_000_000.0,
            ))
            continue
        factor_rows.append((s, EX_DATE, EX_FACTOR))
        daily_rows.append({
            "symbol": s, "open": 10.0, "high": 10.5, "low": 9.8,
            "close": 10.0, "volume": 200.0, "amount": 1_000_000.0,
        })
        k = 0.7 if s in dirty_syms else 1.0 / EX_FACTOR
        minute_rows.extend(_bounded_minute_rows(
            QFQ_DAY, s, 10.0 * k, 10.5 * k, 9.8 * k, 10.0 * k, 1_000_000.0,
        ))
    _write_part(minute_dir, QFQ_DAY, _bounded_minute_frame(minute_rows))
    _write_part(daily_dir, QFQ_DAY, _bounded_daily(daily_rows))
    pl.DataFrame(
        {
            "symbol": [r[0] for r in factor_rows],
            "trade_date": [r[1] for r in factor_rows],
            "ex_factor": [r[2] for r in factor_rows],
        },
        schema={"symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64},
    ).write_parquet(adj_dir / "all.parquet")
    return {
        "minute_dir": minute_dir, "daily_dir": daily_dir, "adj_dir": adj_dir,
        "qfq_part": minute_dir / f"date={QFQ_DAY.isoformat()}" / "part.parquet",
    }


def test_cli_apply_inline_reread_uses_configured_missing_threshold(tmp_path):
    """1.5% 缺锚点 qfq 日: --max-missing-daily-ratio 0.02 时预检/行内重读/后置复核一致通过;
    收紧到 0.0 时预检拦截且严格零写盘。"""
    ds = _thin_anchor_or_outlier_dataset(tmp_path, total=200, missing=3)

    strict_backup = tmp_path / "strict_backup"
    strict_report = tmp_path / "strict_report.json"
    before = _snapshot(ds["minute_dir"])
    rc = repair_cli.main([
        *_base_args(ds), "--apply", "--backup-dir", str(strict_backup),
        "--max-missing-daily-ratio", "0.0", "--report", str(strict_report),
    ])
    assert rc == 2
    assert _snapshot(ds["minute_dir"]) == before
    assert not strict_backup.exists()
    spayload = json.loads(strict_report.read_text(encoding="utf-8"))
    assert spayload["blocked"] is True
    assert spayload["counts"]["converted"] == 0

    backup = tmp_path / "tol_backup"
    report = tmp_path / "tol_report.json"
    rc = repair_cli.main([
        *_base_args(ds), "--apply", "--backup-dir", str(backup),
        "--max-missing-daily-ratio", "0.02", "--report", str(report),
    ])
    assert rc == 0
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["ok"] is True
    assert payload["counts"]["converted"] == 1
    assert payload["counts"]["failed"] == 0
    assert all(d["verify_pass"] for d in payload["verify_days"])
    rc_v = repair_cli.main([
        *_base_args(ds), "--verify-only", "--max-missing-daily-ratio", "0.02",
    ])
    assert rc_v == 0


def test_cli_apply_inline_reread_uses_configured_unknown_threshold(tmp_path):
    """1% 脏因子 qfq 日: --max-unknown-ratio 0.02 时行内重读与预检口径一致并转换成功。"""
    ds = _thin_anchor_or_outlier_dataset(tmp_path, total=200, dirty=2)
    backup = tmp_path / "unk_backup"
    report = tmp_path / "unk_report.json"
    rc = repair_cli.main([
        *_base_args(ds), "--apply", "--backup-dir", str(backup),
        "--max-unknown-ratio", "0.02", "--report", str(report),
    ])
    assert rc == 0
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["ok"] is True
    assert payload["counts"]["converted"] == 1
    assert payload["counts"]["failed"] == 0


@pytest.mark.parametrize("flag,value", [
    ("--max-unknown-ratio", "1.0"),
    ("--max-unknown-ratio", "nan"),
    ("--max-unknown-ratio", "inf"),
    ("--max-unknown-ratio", "-0.1"),
    ("--max-missing-daily-ratio", "nan"),
    ("--max-missing-daily-ratio", "inf"),
    ("--max-missing-daily-ratio", "-0.1"),
    ("--max-missing-daily-ratio", "1.5"),
])
def test_cli_rejects_invalid_ratio_thresholds_without_writes(tmp_path, capsys, flag, value):
    ds = _setup_dataset(tmp_path, with_unknown=True)
    report = tmp_path / "invalid_report.json"
    before = _snapshot(ds["minute_dir"])
    rc = repair_cli.main([
        *_base_args(ds), "--verify-only", flag, value, "--report", str(report),
    ])
    assert rc == 2
    captured = capsys.readouterr()
    assert flag in captured.err
    assert not report.exists()
    assert _snapshot(ds["minute_dir"]) == before


def test_cli_verify_only_all_garbage_day_is_not_raw(tmp_path):
    """100% 垃圾分区即便 --max-unknown-ratio 0.999999 也不能判 raw。"""
    minute_dir = tmp_path / "kline_minute"
    daily_dir = tmp_path / "kline_daily"
    adj_dir = tmp_path / "adj_factor"
    adj_dir.mkdir()
    symbols = [f"6{i:05d}.SH" for i in range(50)]
    minute_df = pl.concat([
        _raw_bars(UNKNOWN_DAY, close=12.5, symbol=s) for s in symbols
    ])
    _write_part(minute_dir, UNKNOWN_DAY, minute_df)
    _write_part(daily_dir, UNKNOWN_DAY, _daily(
        UNKNOWN_DAY, [{"symbol": s} for s in symbols],
    ))
    report = tmp_path / "garbage_report.json"
    rc = repair_cli.main([
        "--minute-dir", str(minute_dir), "--daily-dir", str(daily_dir),
        "--adj-file", str(adj_dir), "--verify-only",
        "--max-unknown-ratio", "0.999999", "--report", str(report),
    ])
    assert rc == 1
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["ok"] is False
    assert payload["counts"]["raw"] == 0
    assert payload["days"][0]["classification"] == "mixed_or_unknown"
