"""P1-3：资金流纯度修复工具、完整性闸与读侧回归护栏。全部离线。"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import polars as pl
import pytest

from app.fund_flow import backfill, factors, purity_repair, query, scheduler, store

CN = timezone(timedelta(hours=8))
_BOARDS = (("600", "SH"), ("000", "SZ"), ("300", "SZ"), ("688", "SH"), ("920", "BJ"))
_BOARD_NAMES = ("sh_main", "sz_main", "sz_gem", "star", "bj")


def _full_rows(
    day: str,
    *,
    count: int = store.FULL_MARKET_MIN,
    skip_boards: set[str] | None = None,
    main_base: float = 100.0,
    source: str = "eastmoney_datacenter",
    large_net: float | None = 1.0,
    super_net: float | None = 2.0,
) -> list[dict]:
    skip = skip_boards or set()
    active = [
        (board, prefix, suffix)
        for board, (prefix, suffix) in zip(_BOARD_NAMES, _BOARDS, strict=True)
        if board not in skip
    ]
    rows = []
    for index in range(count):
        _board, prefix, suffix = active[index % len(active)]
        code = f"{prefix}{index // len(active) + 1:03d}"
        rows.append({
            "symbol": f"{code}.{suffix}",
            "code": code,
            "name": f"样本{index}",
            "trade_date": day,
            "main_net": main_base + index,
            "large_net": large_net,
            "super_net": super_net,
            "source": source,
        })
    return rows


def _ths_rows(codes: list[str], day: str, *, main_net: float = 1.0) -> list[dict]:
    rows = []
    for code in codes:
        suffix = "SH" if code.startswith(("6", "9")) else "SZ"
        if code.startswith("920"):
            suffix = "BJ"
        rows.append({
            "symbol": f"{code}.{suffix}",
            "code": code,
            "name": f"样本{code}",
            "trade_date": day,
            "main_net": main_net,
            "large_net": None,
            "super_net": None,
            "source": "akshare_ths",
        })
    return rows


def _reset_anomaly_warnings() -> None:
    warned = getattr(store, "_WARNED_STOCK_ANOMALIES", None)
    if warned is not None:
        warned.clear()


@pytest.fixture(autouse=True)
def _clear_warnings():
    _reset_anomaly_warnings()
    yield
    _reset_anomaly_warnings()


def test_stock_null_ratio_excludes_b_share_rows() -> None:
    clean = _full_rows("2026-10-13", count=100)
    frame = store.frame_of("stock", clean)
    assert store.stock_null_ratio(frame) == 0.0

    mixed = list(clean)
    for index in range(5):
        mixed[index] = {**mixed[index], "large_net": None}
    b_share_codes = [f"2000{index:02d}" for index in range(5)] + [
        f"90090{index}" for index in range(5)
    ]
    for code in b_share_codes:
        mixed.append({
            "symbol": f"{code}.SZ", "code": code, "name": "B股", "trade_date": "2026-10-13",
            "main_net": 1.0, "large_net": None, "super_net": None, "source": "akshare_ths",
        })
    ratio = store.stock_null_ratio(store.frame_of("stock", mixed))
    assert ratio == pytest.approx(5 / 100)

    only_b = [row for row in store.frame_of("stock", mixed).to_dicts() if store.board_of(row["code"]) == "b_share"]
    assert store.stock_null_ratio(store.frame_of("stock", only_b)) == 0.0
    assert store.stock_null_ratio(store.empty_frame("stock")) == 0.0

    main_null_only = [{
        "symbol": "600001.SH", "code": "600001", "name": "测", "trade_date": "2026-10-13",
        "main_net": None, "large_net": 1.0, "super_net": 2.0, "source": "eastmoney_datacenter",
    }]
    assert store.stock_null_ratio(store.frame_of("stock", main_null_only)) == 0.0


@pytest.mark.parametrize(
    "source",
    ["eastmoney_sz_main", "eastmoney_bj", "akshare_em_rank", "eastmoney_datacenter"],
)
def test_stock_null_ratio_eastmoney_sources_do_not_false_trigger(source: str) -> None:
    rows = _full_rows("2026-10-13", count=100, source=source)
    frame = store.frame_of("stock", rows)
    assert store.stock_null_ratio(frame) == 0.0
    assert store.stock_null_ratio(frame) <= purity_repair.PURITY_NULL_LIMIT


def test_ths_null_columns_trigger_numeric_criteria() -> None:
    rows = _full_rows(
        "2026-10-13", count=100, source="akshare_ths", large_net=None, super_net=None,
    )
    frame = store.frame_of("stock", rows)
    assert store.stock_null_ratio(frame) == pytest.approx(1.0)
    assert store.stock_null_ratio(frame) > purity_repair.PURITY_NULL_LIMIT


def test_purity_repair_integrity_gate_skips_short_or_missing_board(tmp_path) -> None:
    day = "2026-10-13"
    old = _ths_rows(["600001", "600002", "000001"], day)
    store.write_rows(tmp_path, "stock", day, old)
    path = store.partition_file(tmp_path, "stock", day)
    mtime_before = path.stat().st_mtime_ns

    calls = {"n": 0}

    def short_fetch(trade_date, **kwargs):
        calls["n"] += 1
        return _full_rows(day, count=10)

    now = datetime(2026, 10, 13, 18, 0, tzinfo=CN)
    result = purity_repair.run_round(
        tmp_path, start=day, end=day, fetch=short_fetch, now=now,
    )
    assert result["attempted"] == [day]
    assert result["outcomes"][day] == "skipped_incomplete"
    assert path.stat().st_mtime_ns == mtime_before
    assert store.read_partition(tmp_path, "stock", day).height == 3
    saved = store.load_state(tmp_path)["kinds"]["purity_repair"]["days"][day]
    assert saved["tries"] == 1
    assert saved["outcome"] == "skipped_incomplete"

    # skipped_incomplete 是终止态：即使过了冷却窗口也不再重试
    again = purity_repair.run_round(
        tmp_path, start=day, end=day, fetch=short_fetch, now=now + timedelta(days=2),
    )
    assert again["attempted"] == []
    assert calls["n"] == 1
    assert store.load_state(tmp_path)["kinds"]["purity_repair"]["days"][day]["tries"] == 1

    day2 = "2026-10-14"
    store.write_rows(tmp_path, "stock", day2, _ths_rows(["600001"], day2))

    def missing_board_fetch(trade_date, **kwargs):
        calls["n"] += 1
        return _full_rows(day2, skip_boards={"bj"})

    result2 = purity_repair.run_round(
        tmp_path, start=day2, end=day2, fetch=missing_board_fetch, now=now,
    )
    assert result2["outcomes"][day2] == "skipped_incomplete"
    assert not store.partition_file(tmp_path, "stock", day2).exists() or (
        store.read_partition(tmp_path, "stock", day2).height == 1
    )
    assert calls["n"] == 2


def test_purity_repair_tries_persist_before_attempt_and_cooldown(tmp_path) -> None:
    day = "2026-10-13"
    store.write_rows(tmp_path, "stock", day, _ths_rows(["600001", "600002"], day))
    t0 = datetime(2026, 10, 13, 18, 0, tzinfo=CN)
    seen_tries: list[int] = []

    def failing_fetch(trade_date, **kwargs):
        state = store.load_state(tmp_path)["kinds"]["purity_repair"]["days"][day]
        seen_tries.append(state["tries"])
        raise RuntimeError("datacenter down")

    first = purity_repair.run_round(
        tmp_path, start=day, end=day, fetch=failing_fetch, now=t0,
    )
    assert first["attempted"] == [day]
    assert first["outcomes"][day] == "error"
    assert seen_tries == [1], "tries+1 必须在尝试之前就落盘"
    entry = store.load_state(tmp_path)["kinds"]["purity_repair"]["days"][day]
    assert entry["tries"] == 1
    assert entry["last_attempt_at"] == t0.isoformat(timespec="seconds")

    # 6 小时冷却内不重试
    blocked = purity_repair.run_round(
        tmp_path, start=day, end=day, fetch=failing_fetch,
        now=t0 + timedelta(hours=5),
    )
    assert blocked["attempted"] == []
    assert seen_tries == [1]

    # 过了 6 小时才允许第二次尝试
    second = purity_repair.run_round(
        tmp_path, start=day, end=day, fetch=failing_fetch,
        now=t0 + timedelta(hours=6, seconds=1),
    )
    assert second["attempted"] == [day]
    assert seen_tries == [1, 2]
    entry = store.load_state(tmp_path)["kinds"]["purity_repair"]["days"][day]
    assert entry["tries"] == 2
    assert entry["outcome"] == "error"

    # 达到 PURITY_MAX_TRIES_PER_DAY=2 后永远不再尝试
    third = purity_repair.run_round(
        tmp_path, start=day, end=day, fetch=failing_fetch,
        now=t0 + timedelta(days=3),
    )
    assert third["attempted"] == []
    assert seen_tries == [1, 2]
    assert store.load_state(tmp_path)["kinds"]["purity_repair"]["days"][day]["tries"] == 2


def test_purity_repair_one_day_per_round_and_default_scan_last_five(tmp_path) -> None:
    days = [f"2026-10-{index:02d}" for index in range(1, 9)]
    for day in days:
        store.write_rows(
            tmp_path, "stock", day,
            _ths_rows(["600001", "600002"], day),
        )
    fetched: list[str] = []

    def fetch(trade_date, **kwargs):
        fetched.append(trade_date)
        return _full_rows(trade_date)

    now = datetime(2026, 10, 9, 18, 0, tzinfo=CN)
    first = purity_repair.run_round(tmp_path, fetch=fetch, now=now)
    assert [item["trade_date"] for item in first["scanned"]] == days[-5:]
    assert first["attempted"] == [days[-5]]
    assert fetched == [days[-5]]

    second = purity_repair.run_round(tmp_path, fetch=fetch, now=now)
    assert second["attempted"] == [days[-4]]
    assert fetched == [days[-5], days[-4]]

    # 显式日期范围可以放宽扫描窗口，但 --max-days 仍封顶
    third = purity_repair.run_round(
        tmp_path, start=days[0], end=days[-1], max_days=2, fetch=fetch, now=now,
    )
    assert third["attempted"] == [days[0], days[1]]
    assert len(fetched) == 4


def test_purity_repair_dry_run_is_strictly_read_only(tmp_path, monkeypatch, capsys) -> None:
    day = "2026-10-13"
    store.write_rows(tmp_path, "stock", day, _ths_rows(["600001", "600002", "000001"], day))
    path = store.partition_file(tmp_path, "stock", day)
    mtime_before = path.stat().st_mtime_ns
    status_path = store.state_path(tmp_path)
    assert not status_path.exists()

    def forbidden_fetch(*args, **kwargs):
        raise AssertionError("--dry-run 不应出网")

    monkeypatch.setattr(purity_repair.datacenter, "fetch_market_day", forbidden_fetch)
    code = purity_repair.main(
        ["--from", day, "--to", day, "--data-dir", str(tmp_path), "--dry-run"],
    )
    assert code == 0
    out = capsys.readouterr().out
    assert day in out
    assert "null_ratio" in out
    assert "dirty" in out
    assert path.stat().st_mtime_ns == mtime_before
    assert not status_path.exists()


def test_purity_repair_success_rewrites_partition_and_clears_factor_cache(tmp_path) -> None:
    day = "2026-10-13"
    old_full = _full_rows(day, main_base=1.0)
    old = _ths_rows([row["code"] for row in old_full[:50]], day, main_net=1.0)
    store.write_rows(tmp_path, "stock", day, old)

    frame = pl.DataFrame({"symbol": ["600001.SH"], "date": [day]})
    before = factors.attach_columns(frame, include_rank=False, data_dir=tmp_path)
    assert before["ff_main_net"][0] == pytest.approx(1.0)

    fresh = _full_rows(day, main_base=100.0)
    result = purity_repair.run_round(
        tmp_path, start=day, end=day,
        fetch=lambda trade_date, **kwargs: fresh,
        now=datetime(2026, 10, 13, 18, 0, tzinfo=CN),
    )
    assert result["outcomes"][day] == "repaired"
    repaired = store.read_partition(tmp_path, "stock", day)
    assert repaired.height == store.FULL_MARKET_MIN
    assert store.stock_null_ratio(repaired) <= purity_repair.PURITY_NULL_LIMIT
    assert set(repaired["source"].to_list()) == {"eastmoney_datacenter"}
    assert factors._factor_cache == {}, "写盘后必须清空因子缓存"

    after = factors.attach_columns(frame, include_rank=False, data_dir=tmp_path)
    assert after["ff_main_net"][0] == pytest.approx(100.0)


def test_purity_repair_residual_rows_are_kept_and_stop_retry(tmp_path) -> None:
    day = "2026-10-14"
    old = _ths_rows([f"600{index:03d}" for index in range(900, 1000)], day)
    store.write_rows(tmp_path, "stock", day, old)
    store.update_kind_state(tmp_path, "stock", last_success_date="2026-10-01")
    stock_before = dict(store.load_state(tmp_path)["kinds"]["stock"])

    calls = {"n": 0}

    def fetch(trade_date, **kwargs):
        calls["n"] += 1
        return _full_rows(day)

    t0 = datetime(2026, 10, 14, 18, 0, tzinfo=CN)
    result = purity_repair.run_round(tmp_path, start=day, end=day, fetch=fetch, now=t0)
    assert result["outcomes"][day] == "residual"
    assert calls["n"] == 1
    frame = store.read_partition(tmp_path, "stock", day)
    # 数据中心当天没返回的同花顺残留行必须保留（不删数据）
    assert frame.filter(pl.col("code") == "600900").height == 1
    assert frame.filter(pl.col("code") == "600900")["source"][0] == "akshare_ths"
    assert store.stock_null_ratio(frame) > purity_repair.PURITY_NULL_LIMIT
    assert frame.height == store.FULL_MARKET_MIN + 100

    entry = store.load_state(tmp_path)["kinds"]["purity_repair"]["days"][day]
    assert entry["outcome"] == "residual"
    assert entry["tries"] == 1
    # residual 也是终止态，不重试
    again = purity_repair.run_round(
        tmp_path, start=day, end=day, fetch=fetch, now=t0 + timedelta(days=2),
    )
    assert again["attempted"] == []
    assert calls["n"] == 1
    # 纯度状态机绝不触碰 kinds.stock
    assert dict(store.load_state(tmp_path)["kinds"]["stock"]) == stock_before


def test_purity_never_affects_stock_completeness_or_mixed_limit(tmp_path, caplog) -> None:
    day = "2026-10-13"
    dirty = _full_rows(
        day, count=store.FULL_MARKET_MIN, source="akshare_ths", large_net=None, super_net=None,
    )
    store.write_rows(tmp_path, "stock", day, dirty)
    frame = store.read_partition(tmp_path, "stock", day)
    assert store.stock_null_ratio(frame) == pytest.approx(1.0)
    # 纯度判据绝不能接进这两个完整性判定
    assert store.is_partial_ranking(store.code_count(frame), 1000, frame) is False
    assert scheduler._stock_incomplete(tmp_path, day, 1000) is False
    assert scheduler._stock_day_complete(tmp_path, day, 1000) is True

    assert store._MIXED_SOURCE_LIMIT == 0.02
    day2 = "2026-10-14"
    rows = _full_rows(day2, count=100)
    rows[0] = {**rows[0], "source": "akshare_ths", "large_net": None, "super_net": None}
    rows[1] = {**rows[1], "source": "akshare_ths", "large_net": None, "super_net": None}
    store.write_rows(tmp_path, "stock", day2, rows)
    _reset_anomaly_warnings()
    with caplog.at_level(logging.WARNING):
        store.read_range(tmp_path, "stock", start=day2, end=day2)
    assert not [r for r in caplog.records if "混源" in r.getMessage()]


def test_audit_stock_source_purity_supports_date_range(tmp_path) -> None:
    for index, day in enumerate(
        ["2026-10-10", "2026-10-11", "2026-10-12", "2026-10-13", "2026-10-14", "2026-10-15"]
    ):
        store.write_rows(tmp_path, "stock", day, _full_rows(day, count=10 + index))
    audit = store.audit_stock_source_purity(tmp_path, start="2026-10-12", end="2026-10-14")
    assert audit["days_checked"] == 3
    assert [item["trade_date"] for item in audit["daily"]] == [
        "2026-10-12", "2026-10-13", "2026-10-14",
    ]
    legacy = store.audit_stock_source_purity(tmp_path, last_n_days=2)
    assert legacy["days_checked"] == 2
    assert [item["trade_date"] for item in legacy["daily"]] == ["2026-10-14", "2026-10-15"]


def test_backfill_dates_integrity_gate_and_cache_clear(tmp_path, monkeypatch) -> None:
    day = "2026-10-13"
    ready = "2026-10-10"
    store.write_rows(tmp_path, "stock", ready, _full_rows(ready, count=5))
    factors._cached_main(tmp_path)
    assert factors._factor_cache

    monkeypatch.setattr(backfill, "fetch_market_day", lambda trade_date, **kw: _full_rows(day, count=10))
    short = backfill.backfill_dates(
        tmp_path, ["2026-10-14"], sleeper=lambda _s: None, concurrency=1, spacing_s=0,
    )
    assert short.skipped == ["2026-10-14"]
    assert short.wrote == {}
    assert not store.partition_file(tmp_path, "stock", "2026-10-14").exists()

    monkeypatch.setattr(
        backfill, "fetch_market_day",
        lambda trade_date, **kw: _full_rows(trade_date, skip_boards={"bj"}),
    )
    gap = backfill.backfill_dates(
        tmp_path, ["2026-10-15"], sleeper=lambda _s: None, concurrency=1, spacing_s=0,
    )
    assert gap.skipped == ["2026-10-15"]
    assert not store.partition_file(tmp_path, "stock", "2026-10-15").exists()

    monkeypatch.setattr(
        backfill, "fetch_market_day",
        lambda trade_date, **kw: _full_rows(trade_date),
    )
    ok = backfill.backfill_dates(
        tmp_path, [day], sleeper=lambda _s: None, concurrency=1, spacing_s=0,
    )
    assert day in ok.wrote
    assert ok.skipped == []
    assert store.read_partition(tmp_path, "stock", day).height == store.FULL_MARKET_MIN
    assert factors._factor_cache == {}


def test_five_day_query_coalesce_keeps_rank_main_net_5d(tmp_path) -> None:
    day = "2026-10-13"
    rows = []
    for code in ("600001", "600002", "600003"):
        rows.append({
            "symbol": f"{code}.SH", "code": code, "name": f"样本{code}",
            "trade_date": day, "main_net": 100.0, "large_net": 1.0, "super_net": 2.0,
            "main_net_5d": 12345.0, "source": "akshare_em_rank",
        })
    store.write_rows(tmp_path, "stock", day, rows)
    inst = tmp_path / "instruments"
    inst.mkdir()
    pl.DataFrame({
        "symbol": ["600001.SH", "600002.SH", "600003.SH"],
        "code": ["600001", "600002", "600003"],
        "name": ["样本600001", "样本600002", "样本600003"],
    }).write_parquet(inst / "instruments.parquet")

    frame = query._five_day_frame(tmp_path, day)
    assert frame["ff_main_net_5d"].null_count() == 0
    assert frame["ff_main_net_5d"].to_list() == [pytest.approx(12345.0)] * 3
    body = query._stocks_5d(tmp_path)
    assert len(body["items"]) == 3
    assert all(item["ff_main_net_5d"] == pytest.approx(12345.0) for item in body["items"])
