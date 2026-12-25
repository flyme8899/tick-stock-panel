"""日线 Parquet 并发写防丢失更新与除权存储加锁加固测试 (Item 63 PR-B)。

覆盖:
1. 四元组文件身份指纹 (st_dev, st_ino, st_mtime_ns, st_size): 外部经 os.replace
   写入同大小且强制同 mtime_ns 的新 parquet 时, 仍能借 st_ino 变化检出冲突并触发重试,
   不丢失任一方数据;
2. _read_partition_snapshot: 正常文件、缺失文件、0 行合法 parquet、0 字节空文件、
   损坏文件及 fstat/read 异常时的 fd 安全关闭与无 Windows 句柄占用;
3. flush_live_enriched_asset: 锁外快照失效时禁止误跳过覆写, 且并发刷新零异常零残留;
4. 多线程并发压测: _optimistic_upsert_partition、flush_live_enriched_asset、
   save_index_instruments / save_etf_instruments、_merge_adj_factor_store 均零异常、
   零 .tmp 残留、100% 保留全部写入行无丢失更新;
5. kline_sync._atomic_write_parquet 与 repository._atomic_write_parquet 唯一临时名防踩踏。
"""
from __future__ import annotations

import os
import threading
from datetime import date
from pathlib import Path

import polars as pl
import pytest

from app.services import kline_sync
from app.services.fs_utils import PartitionLockBusy, partition_file_lock
from app.tickflow.repository import DataStore, KlineRepository


def _daily_frame(symbols: list[str], close: float = 10.0, dt: date = date(2026, 9, 8)) -> pl.DataFrame:
    n = len(symbols)
    return pl.DataFrame({
        "symbol": symbols,
        "date": [dt] * n,
        "close": [close] * n,
    })


def _enriched_frame(symbols: list[str], close: float = 10.0, dt: date = date(2026, 9, 8)) -> pl.DataFrame:
    n = len(symbols)
    return pl.DataFrame({
        "symbol": symbols,
        "date": [dt] * n,
        "open": [close] * n,
        "high": [close + 0.5] * n,
        "low": [close - 0.5] * n,
        "close": [close] * n,
        "volume": [1000.0] * n,
        "amount": [10000.0] * n,
    })


def _adj_rows(symbols: list[str], trade_date: date = date(2026, 6, 26), factor: float = 1.05) -> pl.DataFrame:
    n = len(symbols)
    return pl.DataFrame({
        "symbol": symbols,
        "trade_date": [trade_date] * n,
        "ex_factor": [factor] * n,
    })


def _run_together(worker, items: list) -> list[tuple[object, str]]:
    barrier = threading.Barrier(len(items))
    errors: list[tuple[object, str]] = []
    err_lock = threading.Lock()

    def runner(item) -> None:
        barrier.wait()
        try:
            worker(item)
        except Exception as exc:  # noqa: BLE001 — 收集线程内全部异常
            with err_lock:
                errors.append((item, f"{type(exc).__name__}: {exc}"))

    threads = [threading.Thread(target=runner, args=(item,), daemon=True) for item in items]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert all(not t.is_alive() for t in threads), "并发测试线程超时未退出"
    return errors


# --------------------------------------------------------------------------- #
# 1. 四元组文件身份指纹与同 size + 同 mtime_ns 冲突检出
# --------------------------------------------------------------------------- #


def test_partition_fingerprint_returns_four_tuple_and_none_when_missing(tmp_path: Path) -> None:
    missing = tmp_path / "missing.parquet"
    assert KlineRepository._partition_fingerprint(missing) is None

    target = tmp_path / "part.parquet"
    _daily_frame(["000001.SZ"]).write_parquet(target)
    st = target.stat()
    fp = KlineRepository._partition_fingerprint(target)
    assert fp == (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
    assert len(fp) == 4


def test_optimistic_upsert_detects_same_size_same_mtime_replace_via_inode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """外部用 os.replace 写入同大小且强制同 mtime_ns 的新 parquet 时,
    四元组身份指纹必须因 st_ino 变化检出冲突并触发重试合并, 绝不丢失外部写入行。
    """
    repo = KlineRepository(DataStore(tmp_path))
    out = tmp_path / "kline_daily" / "date=2026-09-08" / "part.parquet"
    out.parent.mkdir(parents=True, exist_ok=True)
    _daily_frame(["000001.SZ"], close=10.0).write_parquet(out)

    st_before = out.stat()
    fp_before = KlineRepository._partition_fingerprint(out)
    assert fp_before is not None

    original_snapshot = KlineRepository._read_partition_snapshot
    state = {"injected": False, "snapshot_calls": 0}

    def racing_snapshot(path: Path):
        state["snapshot_calls"] += 1
        snap = original_snapshot(path)
        if path == out and not state["injected"]:
            state["injected"] = True
            # 外部写入者构造一份「字节数完全相同且 mtime_ns 强制对齐」的新文件并原子替换:
            # 旧二元组 (mtime_ns, size) 完全盲区; 四元组借 st_ino 变化必能检出。
            replacement = out.with_name("external_writer.parquet.tmp")
            _daily_frame(["000002.SZ"], close=10.0).write_parquet(replacement)
            os.utime(replacement, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
            os.replace(replacement, out)

            st_after = out.stat()
            assert st_after.st_size == st_before.st_size
            assert st_after.st_mtime_ns == st_before.st_mtime_ns
            assert st_after.st_ino != st_before.st_ino
        return snap

    monkeypatch.setattr(repo, "_read_partition_snapshot", racing_snapshot)

    repo._optimistic_upsert_partition(out, _daily_frame(["000003.SZ"], close=10.0), None)

    assert state["injected"] is True
    assert state["snapshot_calls"] >= 2  # 必然触发了失配重试
    final = pl.read_parquet(out)
    assert sorted(final["symbol"].to_list()) == ["000002.SZ", "000003.SZ"]
    assert list(out.parent.glob("*.tmp")) == []


# --------------------------------------------------------------------------- #
# 2. _read_partition_snapshot 契约与异常安全
# --------------------------------------------------------------------------- #


def test_read_partition_snapshot_existing_and_missing(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.parquet"
    assert KlineRepository._read_partition_snapshot(missing) == (None, None)

    target = tmp_path / "part.parquet"
    expected = _daily_frame(["600519.SH", "000001.SZ"])
    expected.write_parquet(target)
    st = target.stat()

    df, fp = KlineRepository._read_partition_snapshot(target)
    assert df is not None
    assert df.equals(expected)
    assert fp == (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)

    # 确认 fd 已释放: 立即原子替换与删除在 Windows NTFS / Linux 均无句柄锁冲突
    replacement = tmp_path / "replacement.tmp"
    _daily_frame(["300750.SZ"]).write_parquet(replacement)
    os.replace(replacement, target)
    target.unlink()
    assert not target.exists()


def test_read_partition_snapshot_empty_zero_byte_and_zero_row_files(tmp_path: Path) -> None:
    zero_byte = tmp_path / "empty.parquet"
    zero_byte.write_bytes(b"")
    st_zero = zero_byte.stat()
    df_zero, fp_zero = KlineRepository._read_partition_snapshot(zero_byte)
    assert df_zero is not None and df_zero.is_empty()
    assert fp_zero == (st_zero.st_dev, st_zero.st_ino, st_zero.st_mtime_ns, 0)

    zero_row = tmp_path / "zero_row.parquet"
    pl.DataFrame({
        "symbol": pl.Series([], dtype=pl.String),
        "date": pl.Series([], dtype=pl.Date),
        "close": pl.Series([], dtype=pl.Float64),
    }).write_parquet(zero_row)
    st_zr = zero_row.stat()
    df_zr, fp_zr = KlineRepository._read_partition_snapshot(zero_row)
    assert df_zr is not None and df_zr.is_empty()
    assert df_zr.columns == ["symbol", "date", "close"]
    assert fp_zr == (st_zr.st_dev, st_zr.st_ino, st_zr.st_mtime_ns, st_zr.st_size)


def test_read_partition_snapshot_closes_fd_on_corrupt_or_io_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    corrupt = tmp_path / "corrupt.parquet"
    corrupt.write_bytes(b"NOT_A_VALID_PARQUET_PAYLOAD")

    with pytest.raises(pl.exceptions.ComputeError):
        KlineRepository._read_partition_snapshot(corrupt)
    # fd 已关闭, Windows 上可立刻删除
    corrupt.unlink()
    assert not corrupt.exists()

    good = tmp_path / "good.parquet"
    _daily_frame(["000001.SZ"]).write_parquet(good)
    closed_fds: list[int] = []
    real_close = os.close

    def tracking_close(fd: int) -> None:
        closed_fds.append(fd)
        real_close(fd)

    def failing_fstat(fd: int):
        raise OSError("simulated fstat failure")

    monkeypatch.setattr(os, "close", tracking_close)
    monkeypatch.setattr(os, "fstat", failing_fstat)

    with pytest.raises(OSError, match="simulated fstat failure"):
        KlineRepository._read_partition_snapshot(good)
    assert len(closed_fds) == 1


# --------------------------------------------------------------------------- #
# 3. flush_live_enriched_asset 锁外快照防误跳过 + 并发安全
# --------------------------------------------------------------------------- #


def test_flush_live_enriched_asset_does_not_skip_when_replaced_same_size_mtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """锁外快照读到与待写帧相同的数据, 若锁前外部替换为同 size 同 mtime 的新内容,
    锁内必须因四元组指纹失配作废快照并强制覆写, 不能误判「无变化」跳过。
    """
    repo = KlineRepository(DataStore(tmp_path))
    target_df = _enriched_frame(["600000.SH"], close=10.0)
    repo.flush_live_enriched_asset("index", target_df)

    out = tmp_path / "kline_index_enriched" / "date=2026-09-08" / "part.parquet"
    st_before = out.stat()

    original_snapshot = KlineRepository._read_partition_snapshot
    injected = {"done": False}

    def racing_snapshot(path: Path):
        snap = original_snapshot(path)
        if path == out and not injected["done"]:
            injected["done"] = True
            # 外部写入不同价格但同字节大小、强制同 mtime_ns 的文件
            other = _enriched_frame(["600000.SH"], close=20.0)
            tmp = out.with_name("external_enriched.tmp")
            other.write_parquet(tmp)
            os.utime(tmp, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
            os.replace(tmp, out)
            st_after = out.stat()
            assert st_after.st_size == st_before.st_size
            assert st_after.st_mtime_ns == st_before.st_mtime_ns
            assert st_after.st_ino != st_before.st_ino
        return snap

    monkeypatch.setattr(repo, "_read_partition_snapshot", racing_snapshot)

    repo.flush_live_enriched_asset("index", target_df)

    assert injected["done"] is True
    on_disk = pl.read_parquet(out)
    assert on_disk["close"].to_list() == [10.0]


@pytest.mark.parametrize("asset_type", ["stock", "index"])
def test_concurrent_flush_live_enriched_asset_no_error_no_tmp(
    tmp_path: Path, asset_type: str,
) -> None:
    repo = KlineRepository(DataStore(tmp_path))
    # 预置一次空维表避免多线程反复打 instruments 缺失日志
    if asset_type == "stock":
        inst_path = tmp_path / "instruments" / "instruments.parquet"
        inst_path.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame({
            "symbol": [f"6000{i:02d}.SH" for i in range(6)],
            "name": [f"股票{i}" for i in range(6)],
            "total_shares": [1e8] * 6,
            "float_shares": [1e8] * 6,
        }).write_parquet(inst_path)
        repo._refresh_instruments()

    def worker(idx: int) -> None:
        for round_idx in range(4):
            df = _enriched_frame(
                [f"6000{idx:02d}.SH", "600999.SH"],
                close=10.0 + idx + round_idx * 0.1,
            )
            repo.flush_live_enriched_asset(asset_type, df)

    errors = _run_together(worker, list(range(6)))
    assert errors == []

    table = "kline_daily_enriched" if asset_type == "stock" else "kline_index_enriched"
    part_dir = tmp_path / table / "date=2026-09-08"
    out = part_dir / "part.parquet"
    assert out.exists()
    assert list(part_dir.glob("*.tmp")) == []
    disk = pl.read_parquet(out)
    assert disk.height == 2
    cached, cached_dt = repo.get_enriched_latest_asset(asset_type, refresh=False)
    assert cached_dt == date(2026, 9, 8)
    assert sorted(cached["symbol"].to_list()) == sorted(disk["symbol"].to_list())


# --------------------------------------------------------------------------- #
# 4. 多线程并发压测: _optimistic_upsert_partition / instruments / adj_factor
# --------------------------------------------------------------------------- #


def test_concurrent_optimistic_upsert_partition_preserves_all_rows_no_tmp(tmp_path: Path) -> None:
    repo = KlineRepository(DataStore(tmp_path))
    out = tmp_path / "kline_daily" / "date=2026-09-08" / "part.parquet"
    out.parent.mkdir(parents=True, exist_ok=True)

    groups = [[f"{tid:02d}{seq:04d}.SZ" for seq in range(10)] for tid in range(8)]

    def worker(symbols: list[str]) -> None:
        for half in (symbols[:5], symbols[5:]):
            repo._optimistic_upsert_partition(out, _daily_frame(half), None)

    errors = _run_together(worker, groups)
    assert errors == []
    assert list(out.parent.glob("*.tmp")) == []
    final = pl.read_parquet(out)
    expected_symbols = sorted(s for g in groups for s in g)
    assert final["symbol"].to_list() == expected_symbols


def test_concurrent_save_index_and_etf_instruments_consistent_no_tmp(tmp_path: Path) -> None:
    repo = KlineRepository(DataStore(tmp_path))

    def index_worker(idx: int) -> None:
        df = pl.DataFrame({
            "symbol": [f"0000{idx:02d}.SH", "000300.SH"],
            "name": [f"指数{idx}", "沪深300"],
            "code": [f"0000{idx:02d}", "000300"],
            "asset_type": ["index", "index"],
        })
        repo.save_index_instruments(df)

    def etf_worker(idx: int) -> None:
        df = pl.DataFrame({
            "symbol": [f"5100{idx:02d}.SH", "510300.SH"],
            "name": [f"ETF{idx}", "沪深300ETF"],
            "code": [f"5100{idx:02d}", "510300"],
        })
        repo.save_etf_instruments(df)

    assert _run_together(index_worker, list(range(6))) == []
    assert _run_together(etf_worker, list(range(6))) == []

    idx_out = tmp_path / "instruments_index" / "instruments_index.parquet"
    etf_out = tmp_path / "instruments_etf" / "instruments_etf.parquet"
    assert list(idx_out.parent.glob("*.tmp")) == []
    assert list(etf_out.parent.glob("*.tmp")) == []
    assert repo.get_index_instruments()["symbol"].to_list() == pl.read_parquet(idx_out)["symbol"].to_list()
    assert repo.get_etf_instruments()["symbol"].to_list() == pl.read_parquet(etf_out)["symbol"].to_list()


def test_concurrent_merge_adj_factor_store_preserves_all_rows_no_tmp(tmp_path: Path) -> None:
    """多线程并发调用 _merge_adj_factor_store 写入不同标的除权事件,
    必须受 partition_writer 串行保护: 零异常、零 .tmp 残留、100% 保留全部行。
    """
    out = tmp_path / "adj_factor" / "all.parquet"
    groups = [[f"{tid:02d}{seq:04d}.SH" for seq in range(15)] for tid in range(8)]

    def worker(symbols: list[str]) -> None:
        added, changed = kline_sync._merge_adj_factor_store(out, _adj_rows(symbols))
        assert added == len(symbols)
        assert changed == sorted(symbols)

    errors = _run_together(worker, groups)
    assert errors == []
    assert out.exists()
    assert list(out.parent.glob("*.tmp")) == []

    final = pl.read_parquet(out)
    expected_symbols = sorted(s for g in groups for s in g)
    assert final.height == len(expected_symbols)
    assert final["symbol"].to_list() == expected_symbols


def test_merge_adj_factor_store_raises_visible_error_when_file_lock_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """跨进程锁语义: 当目标除权分区的文件锁被占用时, _merge_adj_factor_store 必须
    可见失败 (PartitionLockBusy) 而非绕过锁静默覆写。
    """
    out = tmp_path / "adj_factor" / "all.parquet"
    out.parent.mkdir(parents=True, exist_ok=True)
    lock_key = f"adj_factor:{out.resolve()}"

    # 缩短重试间隔以便快速验证耗尽后抛出 PartitionLockBusy
    real_pw = kline_sync.partition_writer

    def fast_pw(lock_dir, key, **kwargs):
        return real_pw(lock_dir, key, retry_s=0.01, attempts=2, on_busy="info")

    monkeypatch.setattr(kline_sync, "partition_writer", fast_pw)

    with partition_file_lock(out.parent, lock_key) as acquired:
        assert acquired is True
        with pytest.raises(PartitionLockBusy):
            kline_sync._merge_adj_factor_store(out, _adj_rows(["600519.SH"]))

    assert not out.exists()


def test_kline_sync_and_repo_atomic_write_use_unique_tmp_under_concurrency(tmp_path: Path) -> None:
    """两处 _atomic_write_parquet 迁移至 fs_utils 后并发写不撞固定 .tmp, 零残留。"""
    target_a = tmp_path / "repo_part.parquet"
    target_b = tmp_path / "sync_part.parquet"

    def write_repo(idx: int) -> None:
        KlineRepository._atomic_write_parquet(_daily_frame([f"0000{idx:02d}.SZ"]), target_a)

    def write_sync(idx: int) -> None:
        kline_sync._atomic_write_parquet(_daily_frame([f"6000{idx:02d}.SH"]), target_b)

    assert _run_together(write_repo, list(range(8))) == []
    assert _run_together(write_sync, list(range(8))) == []
    assert target_a.exists() and pl.read_parquet(target_a).height == 1
    assert target_b.exists() and pl.read_parquet(target_b).height == 1
    assert list(tmp_path.glob("*.tmp")) == []
