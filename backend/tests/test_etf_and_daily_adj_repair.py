"""Wave 2 PR-4 测试：ETF 除权自动重算（含反向拆分与原始价零污染）、PR #312 并发锁、日K异常自检与安全备份修复。"""
from __future__ import annotations

import math
import threading
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import auth as auth_api
from app.api import data as data_api
from app.services import (
    auth as auth_service,
    daily_health,
    data_integrity,
    etf_adj_factor,
    etf_adjustment,
    minute_adjust,
    repair_daily,
)
from app.tickflow.repository import DataStore, KlineRepository


def _write_etf_daily(root: Path, rows: list[tuple[str, date, float, float, float, float]]) -> None:
    df = pl.DataFrame(
        {
            "symbol": [r[0] for r in rows],
            "date": [r[1] for r in rows],
            "open": [r[2] for r in rows],
            "high": [r[3] for r in rows],
            "low": [r[4] for r in rows],
            "close": [r[5] for r in rows],
            "volume": [10000.0] * len(rows),
            "amount": [100000.0] * len(rows),
            "quote_ts": [None] * len(rows),
        },
        schema={
            "symbol": pl.String,
            "date": pl.Date,
            "open": pl.Float64,
            "high": pl.Float64,
            "low": pl.Float64,
            "close": pl.Float64,
            "volume": pl.Float64,
            "amount": pl.Float64,
            "quote_ts": pl.Int64,
        },
    )
    for part_df in df.partition_by("date"):
        day = part_df["date"][0]
        out = root / "kline_etf_daily" / f"date={day.isoformat()}" / "part.parquet"
        out.parent.mkdir(parents=True, exist_ok=True)
        part_df.write_parquet(out)


def _write_etf_factors(root: Path, rows: list[tuple[str, date, float]]) -> Path:
    path = root / "adj_factor_etf" / "all.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {
            "symbol": [r[0] for r in rows],
            "trade_date": [r[1] for r in rows],
            "ex_factor": [r[2] for r in rows],
        },
        schema={"symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64},
    ).write_parquet(path)
    return path


def _write_stock_daily_part(root: Path, day: date, df: pl.DataFrame) -> Path:
    out = root / "kline_daily" / f"date={day.isoformat()}" / "part.parquet"
    out.parent.mkdir(parents=True, exist_ok=True)
    df.write_parquet(out)
    return out


# --------------------------------------------------------------------------- #
# 1. 纯 MIT is_etf_symbol 与 ETF 除权自动重算（含正向拆分、反向拆分、原始价零污染）
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "symbol,expected",
    [
        ("510300.SH", True),
        ("560010.SH", True),
        ("588000.SH", True),
        ("520500.SH", True),
        ("159915.SZ", True),
        ("600519.SH", False),
        ("000001.SZ", False),
        ("300750.SZ", False),
        ("430047.BJ", False),
        ("000300.SH", False),
        ("bad", False),
    ],
)
def test_pure_mit_is_etf_symbol(symbol: str, expected: bool) -> None:
    assert etf_adjustment.is_etf_symbol(symbol) is expected
    assert etf_adjustment.is_etf_symbol("CUSTOM_ETF", {"CUSTOM_ETF"}) is True


def test_etf_reconcile_recomputes_qfq_preserves_raw_and_handles_reverse_split_minute(
    tmp_path: Path,
) -> None:
    """ETF 除权更新触发历史前复权重算：原始日线/分钟零污染，正向拆分与反向拆分均精确满足 Q = raw * G。"""
    etf_split = "510300.SH"   # 1拆2 (ex_factor = 2.0)
    etf_rev = "159915.SZ"     # 2合1 反向拆分 (ex_factor = 0.5)
    d1 = date(2026, 12, 10)
    d2 = date(2026, 12, 11)

    _write_etf_daily(
        tmp_path,
        [
            (etf_split, d1, 4.0, 4.2, 3.8, 4.0),
            (etf_split, d2, 2.0, 2.1, 1.9, 2.0),
            (etf_rev, d1, 1.0, 1.1, 0.9, 1.0),
            (etf_rev, d2, 2.0, 2.2, 1.8, 2.0),
        ],
    )
    # 写入原始 ETF 分钟并开启 .raw_basis
    etf_min_root = tmp_path / "kline_etf_minute"
    minute_adjust.mark_minute_basis_raw(tmp_path, minute_root=etf_min_root)
    min_part = etf_min_root / f"date={d1.isoformat()}" / "part.parquet"
    min_part.parent.mkdir(parents=True, exist_ok=True)
    min_raw = pl.DataFrame(
        {
            "symbol": [etf_split, etf_rev],
            "datetime": [datetime(2026, 12, 10, 9, 30), datetime(2026, 12, 10, 9, 30)],
            "open": [4.0, 1.0],
            "high": [4.0, 1.0],
            "low": [4.0, 1.0],
            "close": [4.0, 1.0],
            "volume": [100.0, 100.0],
            "amount": [40000.0, 10000.0],
        }
    )
    min_raw.write_parquet(min_part)

    raw_daily_before = pl.read_parquet(tmp_path / "kline_etf_daily" / f"date={d1.isoformat()}" / "part.parquet")
    raw_min_bytes_before = min_part.read_bytes()

    repo = KlineRepository(DataStore(tmp_path))
    # 先在无因子时读一次分钟，填充分钟因子缓存
    pre_split = repo.get_minute(etf_split, d1, asset_type="etf")
    pre_rev = repo.get_minute(etf_rev, d1, asset_type="etf")
    assert abs(pre_split["close"][0] - 4.0) < 1e-12
    assert abs(pre_rev["close"][0] - 1.0) < 1e-12

    # 写入新除权因子（含正向拆分与反向拆分）并触发自动精准重算
    _write_etf_factors(
        tmp_path,
        [
            (etf_split, d2, 2.0),
            (etf_rev, d2, 0.5),
        ],
    )
    res = etf_adjustment.reconcile_etf_adjustments(repo, [etf_split, etf_rev])
    assert sorted(res["repaired_symbols"]) == sorted([etf_split, etf_rev])
    assert res["repaired_rows"] == 4
    assert res["minute_cache_invalidated"] is True
    assert res["minute_basis"] == "raw"

    # 1. 原始 kline_etf_daily 与原始 kline_etf_minute 零修改
    raw_daily_after = pl.read_parquet(tmp_path / "kline_etf_daily" / f"date={d1.isoformat()}" / "part.parquet")
    assert raw_daily_after.equals(raw_daily_before)
    assert min_part.read_bytes() == raw_min_bytes_before

    # 2. kline_etf_enriched 精确前复权且 raw_* 保留原始价 (Q = raw * G)
    enr_d1 = pl.read_parquet(tmp_path / "kline_etf_enriched" / f"date={d1.isoformat()}" / "part.parquet")
    row_split = enr_d1.filter(pl.col("symbol") == etf_split).to_dicts()[0]
    row_rev = enr_d1.filter(pl.col("symbol") == etf_rev).to_dicts()[0]
    assert abs(row_split["close"] - 2.0) < 1e-9
    assert abs(row_split["raw_close"] - 4.0) < 1e-9
    assert abs(row_rev["close"] - 2.0) < 1e-9
    assert abs(row_rev["raw_close"] - 1.0) < 1e-9

    # 3. 再次重算无差异 -> 幂等 no-op
    res2 = etf_adjustment.reconcile_etf_adjustments(repo, [etf_split, etf_rev])
    assert res2["repaired_symbols"] == []
    assert res2["repaired_rows"] == 0

    # 4. 读取分钟线自动投影新因子（含反向拆分 ratio = 2.0 不被错误短路）
    post_split = repo.get_minute(etf_split, d1, asset_type="etf")
    post_rev = repo.get_minute(etf_rev, d1, asset_type="etf")
    assert abs(post_split["close"][0] - 2.0) < 1e-9
    assert abs(post_split["amount"][0] - 20000.0) < 1e-6
    assert abs(post_rev["close"][0] - 2.0) < 1e-9
    assert abs(post_rev["amount"][0] - 20000.0) < 1e-6


def test_etf_load_factors_rejects_corrupt_values_without_overwriting_history(tmp_path: Path) -> None:
    """除权因子含非正或 NaN 时必须直接抛 ValueError，绝不降级为空表毁掉历史复权。"""
    _write_etf_factors(tmp_path, [("510300.SH", date(2026, 12, 11), 0.0)])
    with pytest.raises(ValueError, match="无效数据"):
        etf_adjustment.load_factors(tmp_path)

    _write_etf_factors(tmp_path, [("510300.SH", date(2026, 12, 11), float("nan"))])
    with pytest.raises(ValueError, match="无效数据"):
        etf_adjustment.load_factors(tmp_path)


def test_etf_adj_factor_concurrent_commit_preserves_all_symbols_no_tmp(tmp_path: Path) -> None:
    """PR #312 并发锁加固：多线程并发写入 adj_factor_etf 零丢失更新、零残留 .tmp 文件。"""
    symbols = [f"510{i:03d}.SH" for i in range(12)]
    barrier = threading.Barrier(len(symbols))
    errors: list[Exception] = []

    def _worker(sym: str) -> None:
        try:
            df = pl.DataFrame(
                {
                    "symbol": [sym],
                    "trade_date": [date(2026, 12, 11)],
                    "ex_factor": [1.25],
                }
            )
            barrier.wait(timeout=5)
            etf_adj_factor._commit_events(tmp_path, df, [sym], [])
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(s,)) for s in symbols]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert not errors
    stored = pl.read_parquet(tmp_path / "adj_factor_etf" / "all.parquet")
    assert set(stored["symbol"].to_list()) == set(symbols)
    leftover_tmp = list((tmp_path / "adj_factor_etf").glob("*.tmp"))
    assert leftover_tmp == []


# --------------------------------------------------------------------------- #
# 2. 日 K 异常自检（坏 OHLC / 零成交 / 上市前脏行）+ 持久化不因重启/缩窗丢失 + 安全备份修补
# --------------------------------------------------------------------------- #


def test_daily_health_detects_bad_ohlc_zero_volume_pre_listing_and_persists_across_restart(
    tmp_path: Path,
) -> None:
    """准确检出坏 OHLC / 零成交 / 上市前脏行，持久化状态在重启和缩窗复检后均不丢失。"""
    inst_dir = tmp_path / "instruments"
    inst_dir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {
            "symbol": ["600001.SH", "600002.SH", "600003.SH", "600004.SH"],
            "listing_date": ["2020-01-01", "2020-01-01", "2026-12-20", "2020-01-01"],
        }
    ).write_parquet(inst_dir / "instruments.parquet")

    d_old = date(2026, 12, 10)
    d_new = date(2026, 12, 18)

    # d_old: 600001 坏 OHLC (low > high), 600002 零成交, 600003 上市前脏行, 600004 正常
    _write_stock_daily_part(
        tmp_path,
        d_old,
        pl.DataFrame(
            {
                "symbol": ["600001.SH", "600002.SH", "600003.SH", "600004.SH"],
                "date": [d_old] * 4,
                "open": [10.0, 20.0, 5.0, 15.0],
                "high": [9.0, 20.5, 5.2, 15.5],   # 600001: low(11) > high(9)
                "low": [11.0, 19.5, 4.8, 14.5],
                "close": [10.0, 20.0, 5.0, 15.2],
                "volume": [1000.0, 0.0, 500.0, 2000.0],  # 600002: zero volume
                "amount": [10000.0, 0.0, 2500.0, 30000.0],
                "quote_ts": [None] * 4,
            }
        ),
    )
    # d_new: 全部正常
    _write_stock_daily_part(
        tmp_path,
        d_new,
        pl.DataFrame(
            {
                "symbol": ["600004.SH"],
                "date": [d_new],
                "open": [15.0],
                "high": [15.8],
                "low": [14.9],
                "close": [15.6],
                "volume": [3000.0],
                "amount": [46000.0],
                "quote_ts": [None],
            }
        ),
    )

    # 全量扫描 d_old..d_new
    scan = data_integrity.scan_daily_health(
        tmp_path,
        assets=["stock"],
        start_date=d_old,
        end_date=d_new,
        today=date(2026, 12, 22),
        persist=True,
    )
    kinds = {item["kind"]: item["symbols"] for item in scan["issues"]}
    assert kinds["bad_ohlc"] == ["600001.SH"]
    assert kinds["zero_volume"] == ["600002.SH"]
    assert kinds["pre_listing"] == ["600003.SH"]
    assert scan["pending_total"] == 3

    # 模拟进程重启（清空内存缓存），验证持久化状态仍完整存在且 assert_usable 拦住
    daily_health.invalidate_cache(tmp_path)
    snap = daily_health.snapshot(tmp_path)
    assert len(snap["entries"]) == 3
    with pytest.raises(daily_health.DailyIntegrityError):
        daily_health.assert_usable(tmp_path, "stock")

    # 缩小扫描窗口仅查 d_new（正常日） -> 窗外 d_old 的 3 条待修记录绝不被误删！
    narrow = data_integrity.scan_daily_health(
        tmp_path,
        assets=["stock"],
        start_date=d_new,
        end_date=d_new,
        today=date(2026, 12, 22),
        persist=True,
    )
    assert narrow["issues_found"] == 0
    assert narrow["pending_total"] == 3


def test_safe_backup_repair_staging_abort_recompute_and_rollback(tmp_path: Path) -> None:
    """先暂存校验、再备份后原子替换；坏补数中止不脏正式盘；成功备份可一键精确回滚。"""
    inst_dir = tmp_path / "instruments"
    inst_dir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {
            "symbol": ["600001.SH", "600003.SH", "600004.SH"],
            "listing_date": ["2020-01-01", "2026-12-20", "2020-01-01"],
        }
    ).write_parquet(inst_dir / "instruments.parquet")

    day = date(2026, 12, 10)
    bad_df = pl.DataFrame(
        {
            "symbol": ["600001.SH", "600003.SH", "600004.SH"],
            "date": [day] * 3,
            "open": [10.0, 5.0, 15.0],
            "high": [10.5, 5.2, 15.5],
            "low": [9.5, 4.8, 14.5],
            "close": [math.nan, 5.0, 15.2],   # 600001 非有限 close; 600003 上市前脏行
            "volume": [1000.0, 500.0, 2000.0],
            "amount": [10000.0, 2500.0, 30000.0],
            "quote_ts": [None] * 3,
        }
    )
    part_path = _write_stock_daily_part(tmp_path, day, bad_df)
    orig_bytes = part_path.read_bytes()

    scan = data_integrity.scan_daily_health(
        tmp_path,
        assets=["stock"],
        start_date=day,
        end_date=day,
        today=date(2026, 12, 22),
        persist=True,
    )
    assert scan["pending_total"] == 2
    issues = [
        data_integrity.IntegrityIssue(
            day=date.fromisoformat(i["day"]),
            table=i["table"],
            kind=i["kind"],
            symbols=tuple(i["symbols"]),
            reason=i["reason"],
        )
        for i in scan["issues"]
    ]
    repo = KlineRepository(DataStore(tmp_path))

    # A. 修补源仍返回坏数据 -> 在 staging 校验阶段直接中止，正式文件字节级未变
    def _bad_fetcher(target, syms):
        return pl.DataFrame(
            {
                "symbol": syms,
                "date": [target.day] * len(syms),
                "open": [10.0] * len(syms),
                "high": [10.5] * len(syms),
                "low": [9.5] * len(syms),
                "close": [-1.0] * len(syms),  # close <= 0 仍异常
                "volume": [1000.0] * len(syms),
                "amount": [10000.0] * len(syms),
                "quote_ts": [None] * len(syms),
            }
        )

    with pytest.raises(ValueError, match="仍存在异常行"):
        repair_daily.repair_integrity_issues(repo, None, issues, fetch_frames=_bad_fetcher)
    assert part_path.read_bytes() == orig_bytes
    assert len(daily_health.snapshot(tmp_path)["entries"]) == 2

    # B. 正确修补（先只跑原始替换不重算 recompute=False -> 模拟中断重启，pending 必须保留）
    def _good_fetcher(target, syms):
        return pl.DataFrame(
            {
                "symbol": syms,
                "date": [target.day] * len(syms),
                "open": [10.0] * len(syms),
                "high": [10.6] * len(syms),
                "low": [9.8] * len(syms),
                "close": [10.4] * len(syms),
                "volume": [1500.0] * len(syms),
                "amount": [15600.0] * len(syms),
                "quote_ts": [None] * len(syms),
            }
        )

    backup_dir = tmp_path / "custom_backup"
    partial_res = repair_daily.repair_integrity_issues(
        repo,
        None,
        issues,
        backup_dir=backup_dir,
        fetch_frames=_good_fetcher,
        recompute=False,
    )
    assert partial_res["repaired_partitions"] == 1
    assert partial_res["backed_up_files"] == 1
    assert (backup_dir / "backup_manifest.json").is_file()
    # 尚未重算 enriched -> 重启后 pending 仍保留（needs_raw=False, needs_enriched=True）
    daily_health.invalidate_cache(tmp_path)
    mid_entries = daily_health.snapshot(tmp_path)["entries"]
    assert len(mid_entries) == 2
    assert all(e["needs_raw"] is False and e["needs_enriched"] is True for e in mid_entries)

    # 验证正式分区已修好 600001、移除上市前脏行 600003、保留正常 600004
    repaired_df = pl.read_parquet(part_path).sort("symbol")
    assert repaired_df["symbol"].to_list() == ["600001.SH", "600004.SH"]
    assert abs(repaired_df.filter(pl.col("symbol") == "600001.SH")["close"][0] - 10.4) < 1e-9

    # C. 验证备份可精确回滚到修复前字节
    rollback = repair_daily.restore_daily_backup(tmp_path, backup_dir, write_lock=repo._write_lock)
    assert rollback["status"] == "restored"
    assert part_path.read_bytes() == orig_bytes

    # D. 端到端完整修补（含 enriched 重算与状态收口）
    full_res = repair_daily.repair_integrity_issues(
        repo,
        None,
        issues,
        backup_dir=tmp_path / "full_backup",
        fetch_frames=_good_fetcher,
        recompute=True,
    )
    assert full_res["status"] == "ok"
    assert full_res["pending_remaining"] == 0
    daily_health.invalidate_cache(tmp_path)
    daily_health.assert_usable(tmp_path, "stock")
    enr = pl.read_parquet(tmp_path / "kline_daily_enriched" / f"date={day.isoformat()}" / "part.parquet")
    row_600001 = enr.filter(pl.col("symbol") == "600001.SH").to_dicts()[0]
    assert abs(row_600001["close"] - 10.4) < 1e-9
    assert abs(row_600001["raw_close"] - 10.4) < 1e-9


def test_etf_and_daily_health_endpoints_auth_and_zero_parquet_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """新增写端点全挂 _MANAGE；只读 /daily/health 零 Parquet 扫描且正常放行。"""
    monkeypatch.setattr(auth_service, "is_configured", lambda: True)
    monkeypatch.setattr(auth_service, "is_valid_session", lambda t: t == "admin-session")
    monkeypatch.delenv("TSP_CORS_ORIGINS", raising=False)
    monkeypatch.delenv("CORS_ALLOW_ORIGINS", raising=False)

    app = FastAPI()
    app.include_router(data_api.router)
    app.state.repo = KlineRepository(DataStore(tmp_path))
    app.state.capabilities = SimpleNamespace(has=lambda cap: False)

    with TestClient(app, base_url="http://127.0.0.1:3018", client=("127.0.0.1", 50000)) as client:
        # 全部新写/修复/清理/重算端点未登录必须返回 401
        for path, payload in (
            ("/api/data/etf/reconcile-adjustments", {}),
            ("/api/data/daily/health/scan", {}),
            ("/api/data/daily/repair-issues", {}),
            ("/api/data/daily/health/clear", {"confirm": True}),
        ):
            r = client.post(path, json=payload)
            assert r.status_code == 401, (path, r.status_code)

        # 只读 /daily/health 零 Parquet 扫描
        def _forbid(*args, **kwargs):
            raise AssertionError("只读 /daily/health 严禁扫描 Parquet！")

        monkeypatch.setattr(pl, "read_parquet", _forbid)
        monkeypatch.setattr(pl, "scan_parquet", _forbid)
        r_read = client.get("/api/data/daily/health")
        assert r_read.status_code == 200
        assert r_read.json()["pending_count"] == 0
