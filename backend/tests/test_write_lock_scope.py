"""_write_lock 锁区间瘦身的回归测试。

背景: polars 并发执行存在死锁风险 (app.polars_guard), 若 polars 读/合并/排序
悬死在 _write_lock 内, 全局写锁被永久持有 → 所有写路径排队冻结 (2026-09-07
线上全站冻结事故的放大器)。乐观并发模式把重活移到锁外, 此处验证:
- 并发 upsert 不丢行 (乐观重试的正确性);
- 合并计算期间 _write_lock 可被其他线程获取 (重活确实不在锁内)。
"""
from __future__ import annotations

import threading
from datetime import date
from pathlib import Path

import polars as pl

from app.tickflow.repository import DataStore, KlineRepository


def _frame(symbols: list[str], dt: date = date(2026, 9, 7)) -> pl.DataFrame:
    n = len(symbols)
    return pl.DataFrame({
        "symbol": symbols,
        "date": [dt] * n,
        "close": [10.0 + i for i in range(n)],
    })


def test_concurrent_upserts_do_not_lose_rows(tmp_path: Path) -> None:
    repo = KlineRepository(DataStore(tmp_path))

    groups = [[f"{i:03d}{j:04d}.SZ" for j in range(8)] for i in range(6)]
    errors: list[BaseException] = []

    def worker(symbols: list[str]) -> None:
        try:
            for _ in range(3):  # 每线程多轮写, 提高乐观重试路径命中
                repo.merge_live_daily_asset("stock", _frame(symbols))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(g,), daemon=True) for g in groups]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors, errors
    assert all(not t.is_alive() for t in threads)

    out = tmp_path / "kline_daily" / "date=2026-09-07" / "part.parquet"
    final = pl.read_parquet(out)
    assert final["symbol"].n_unique() == sum(len(g) for g in groups)  # 无一丢失
    assert final["symbol"].to_list() == sorted(final["symbol"].to_list())


def test_heavy_merge_runs_outside_write_lock(tmp_path: Path, monkeypatch) -> None:
    repo = KlineRepository(DataStore(tmp_path))
    # 预置旧分区内容, 让 upsert 走「读旧 + concat 合并」路径。
    repo.merge_live_daily_asset("stock", _frame(["000001.SZ"]))

    merge_entered = threading.Event()
    original_concat = pl.concat

    def slow_concat(*args, **kwargs):
        merge_entered.set()
        import time

        time.sleep(0.4)  # 模拟重合并耗时; 期间 _write_lock 必须是空闲的
        return original_concat(*args, **kwargs)

    monkeypatch.setattr(pl, "concat", slow_concat)

    done = threading.Event()

    def upsert() -> None:
        repo.merge_live_daily_asset("stock", _frame(["000002.SZ"]))
        done.set()

    t = threading.Thread(target=upsert, daemon=True)
    t.start()
    assert merge_entered.wait(timeout=5), "合并路径未被触发"

    acquired = repo._write_lock.acquire(timeout=1.0)
    assert acquired, "合并计算期间 _write_lock 被占用 — 重活仍在锁内"
    repo._write_lock.release()

    assert done.wait(timeout=5)
    t.join(timeout=5)
    out = tmp_path / "kline_daily" / "date=2026-09-07" / "part.parquet"
    assert pl.read_parquet(out)["symbol"].to_list() == ["000001.SZ", "000002.SZ"]


def test_upsert_detects_concurrent_writer_between_read_and_lock(
    tmp_path: Path, monkeypatch,
) -> None:
    """W2 在 W1 读到「文件不存在」之后、W1 拿写锁之前先落盘一行 (P3-2)。

    旧实现先读 existing 再取 base_fp: 若 W2 恰好在这两步之间建好文件, base_fp
    取到的是 W2 的新指纹, 锁内比对误判「无冲突」, 直接用只含 W1 的 merged 覆盖,
    丢掉 W2 的行。修复后先取指纹再读: W1 必须检测到指纹失配并重试合并。
    """
    repo = KlineRepository(DataStore(tmp_path))
    out = tmp_path / "kline_daily" / "date=2026-09-07" / "part.parquet"
    out.parent.mkdir(parents=True, exist_ok=True)

    original_exists = Path.exists
    fired = {"done": False}

    def racing_exists(path: Path) -> bool:
        if path == out and not fired["done"]:
            fired["done"] = True
            # 并发写入者 W2 在 W1 判定「文件不存在」的这一刻抢先落盘一行
            _frame(["000002.SZ"]).write_parquet(out)
            return False
        return original_exists(path)

    fp_calls = []
    original_fp = KlineRepository._partition_fingerprint

    def counting_fp(path: Path):
        fp_calls.append(path)
        return original_fp(path)

    monkeypatch.setattr(Path, "exists", racing_exists)
    monkeypatch.setattr(repo, "_partition_fingerprint", counting_fp)

    repo.merge_live_daily_asset("stock", _frame(["000001.SZ"]))

    final = pl.read_parquet(out)
    assert sorted(final["symbol"].to_list()) == ["000001.SZ", "000002.SZ"]
    # 修复后: base_fp=None → 读时遭 W2 → 锁内指纹失配 → 重试合并 (指纹至少取 4 次)
    assert len(fp_calls) >= 4
