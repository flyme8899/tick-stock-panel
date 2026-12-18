"""离线 Parquet 分区直读（`kline_minute/date=YYYY-MM-DD/part.parquet`）回归。

**仅供研究，不构成投资建议；执行须人工确认。**
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from pathlib import Path

import polars as pl
import pytest

from app.t_rounds.offline import build_offline_feature_frame
from app.t_rounds.offline.loader import (
    MixedCaliberError,
    assert_end_of_bar_lunch_gap,
    load_minute_parquet,
)

SYMBOL = "600000.SH"
D1 = date(2026, 1, 5)
D2 = date(2026, 1, 6)


def _grid(trade_date: date) -> list[datetime]:
    base = datetime.combine(trade_date, time(9, 30))
    morning = [base + timedelta(minutes=i) for i in range(0, 121)]
    afternoon = [
        datetime.combine(trade_date, time(13, 0)) + timedelta(minutes=i)
        for i in range(1, 121)
    ]
    return morning + afternoon


def _raw_minute(
    trade_date: date = D1,
    *,
    symbol: str = SYMBOL,
    amount_scale: float = 1.0,
    afternoon_start_1300: bool = False,
) -> pl.DataFrame:
    times = _grid(trade_date)
    if afternoon_start_1300:
        # 把 13:01 改成 13:00（开始标注错误）
        times = [
            t.replace(minute=0) if (t.hour == 13 and t.minute == 1) else t for t in times
        ]
    closes = [10.00 + 0.001 * i for i in range(len(times))]
    volume = [1000.0] * len(times)
    amount = [c * 1000.0 * 100.0 * amount_scale for c in closes]
    return pl.DataFrame(
        {
            "symbol": [symbol] * len(times),
            "datetime": times,
            "open": closes,
            "high": [c + 0.01 for c in closes],
            "low": [c - 0.01 for c in closes],
            "close": closes,
            "volume": volume,
            "amount": amount,
        }
    ).with_columns(pl.col("datetime").cast(pl.Datetime("us")))


def _write_partition(root: Path, trade_date: date, frame: pl.DataFrame, name: str = "part.parquet") -> Path:
    d = root / f"date={trade_date.isoformat()}"
    d.mkdir(parents=True, exist_ok=True)
    path = d / name
    frame.write_parquet(path)
    return d


def test_load_minute_parquet_reads_partition_and_reuses_guards(tmp_path: Path) -> None:
    root = tmp_path / "kline_minute"
    part_dir = _write_partition(root, D1, _raw_minute(D1))
    loaded = load_minute_parquet([part_dir])
    assert loaded.frame.height == 241
    assert loaded.dates == (D1,)
    assert loaded.caliber.all_single
    assert loaded.aligned is False
    assert str(part_dir) in loaded.inputs[0]
    assert not loaded.skipped

    # 既有午休断言在同一帧上通过；build_offline_feature_frame 全链路可跑
    assert_end_of_bar_lunch_gap(loaded.frame)
    features = build_offline_feature_frame(loaded)
    assert features.bars == 241
    assert set(features.dates) == {D1}
    assert set(features.columns) >= {"symbol", "date", "datetime", "price", "vwap"}


def test_load_minute_parquet_accepts_part_file_and_multi_part_directory(tmp_path: Path) -> None:
    root = tmp_path / "kline_minute"
    frame = _raw_minute(D1)
    part_path = root / "date=2026-01-05" / "part-0.parquet"
    part_path.parent.mkdir(parents=True)
    frame.head(100).write_parquet(root / "date=2026-01-05" / "part-1.parquet")
    frame.slice(100).write_parquet(root / "date=2026-01-05" / "part-2.parquet")

    by_file = load_minute_parquet([part_path]) if part_path.exists() else None
    assert by_file is None  # 未写 part-0.parquet
    by_dir = load_minute_parquet([root / "date=2026-01-05"])
    assert by_dir.frame.height == 241
    assert by_dir.dates == (D1,)

    # 单个 part 文件路径同样可读
    single = load_minute_parquet([root / "date=2026-01-05" / "part-1.parquet"])
    assert single.frame.height == 100
    assert single.dates == (D1,)


def test_load_minute_parquet_missing_and_bad_partitions_are_skipped(tmp_path: Path) -> None:
    missing = tmp_path / "date=2026-01-09"
    empty_dir = tmp_path / "empty" / "date=2026-01-08"
    empty_dir.mkdir(parents=True)

    bad_cols_dir = tmp_path / "bad" / "date=2026-01-07"
    bad_cols_dir.mkdir(parents=True)
    pl.DataFrame({"symbol": ["600000.SH"], "datetime": [datetime(2026, 1, 7, 9, 30)]}).write_parquet(
        bad_cols_dir / "part.parquet"
    )

    loaded = load_minute_parquet([missing, empty_dir, bad_cols_dir])
    assert loaded.frame.is_empty()
    assert loaded.caliber.days == ()
    assert len(loaded.skipped) == 3
    assert any("不存在" in s for s in loaded.skipped)
    assert any("没有 parquet" in s for s in loaded.skipped)
    assert any("缺列" in s for s in loaded.skipped)


def test_load_minute_parquet_filters_research_start_and_symbols(tmp_path: Path) -> None:
    root = tmp_path / "kline_minute"
    d_old = date(2025, 7, 24)
    _write_partition(root, d_old, _raw_minute(d_old))
    _write_partition(root, D1, _raw_minute(D1, symbol="600000.SH"))
    _write_partition(root, D2, _raw_minute(D2, symbol="000001.SZ"))
    loaded = load_minute_parquet([root], symbols=["600000.SH"])
    assert loaded.dates == (D1,)
    assert set(loaded.frame["symbol"].to_list()) == {"600000.SH"}
    # 旧分区(<2025-07-25)全被研究窗过滤
    old_only = load_minute_parquet([root / f"date={d_old.isoformat()}"])
    assert old_only.frame.is_empty()
    assert any("研究窗" in s for s in old_only.skipped)


def test_load_minute_parquet_mixed_caliber_needs_hint_and_reports(tmp_path: Path) -> None:
    root = tmp_path / "kline_minute"
    p1 = _write_partition(root, D1, _raw_minute(D1, amount_scale=1.0))
    _write_partition(root, D2, _raw_minute(D2, amount_scale=0.5))
    with pytest.raises(MixedCaliberError):
        load_minute_parquet([p1, root / f"date={D2.isoformat()}"])
    loaded = load_minute_parquet(
        [p1, root / f"date={D2.isoformat()}"],
        align_hint={"factor_by_date": {D1.isoformat(): 1.0, D2.isoformat(): 2.0}},
    )
    assert not loaded.caliber.all_single
    assert len(loaded.caliber.mixed_days) == 1
    assert loaded.aligned is True
    # 对齐后 ratio 回到 1
    from app.t_rounds.offline.loader import assess_caliber

    assert assess_caliber(loaded.frame).all_single


def test_parquet_wrong_lunch_label_is_caught_by_features(tmp_path: Path) -> None:
    root = tmp_path / "kline_minute"
    part_dir = _write_partition(root, D1, _raw_minute(D1, afternoon_start_1300=True))
    loaded = load_minute_parquet([part_dir])
    with pytest.raises(ValueError, match="午休结构异常"):
        build_offline_feature_frame(loaded)


def test_iter_minute_parquet_streams_ascending_one_day_at_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """多日分区目录按日期升序逐日 yield，每次只读 1 个分区且每批仅含单日数据。"""
    from app.t_rounds.offline.loader import iter_minute_parquet

    root = tmp_path / "kline_minute"
    d3 = date(2026, 1, 7)
    p3 = _write_partition(root, d3, _raw_minute(d3))
    p1 = _write_partition(root, D1, _raw_minute(D1))
    p2 = _write_partition(root, D2, _raw_minute(D2))

    read_calls: list[Path] = []
    orig_read = pl.read_parquet

    def _spy_read(source, *args, **kwargs):
        read_calls.append(Path(source))
        return orig_read(source, *args, **kwargs)

    monkeypatch.setattr(pl, "read_parquet", _spy_read)

    # 故意乱序传入，仍须按日期升序流式产出
    gen = iter_minute_parquet([p3, p1, p2])
    assert len(read_calls) == 0, "生成器未消费前不应读取任何分区"

    seen_dates: list[date] = []
    for idx, expected_date in enumerate((D1, D2, d3), start=1):
        trade_date, df = next(gen)
        assert len(read_calls) == idx, "每次迭代只能读取 1 个分区文件"
        assert trade_date == expected_date
        assert df.height == 241
        assert df["datetime"].dt.date().unique().to_list() == [expected_date]
        seen_dates.append(trade_date)
    with pytest.raises(StopIteration):
        next(gen)
    assert seen_dates == [D1, D2, d3]

    # 直接传根目录同样按日期升序逐日 yield
    read_calls.clear()
    root_dates = [d for d, _ in iter_minute_parquet([root])]
    assert root_dates == [D1, D2, d3]
    assert len(read_calls) == 3


def test_iter_minute_parquet_enforces_lunch_gap_per_day(tmp_path: Path) -> None:
    """午休缺口守卫在流式读取时按日立即生效：首日通过、次日违规即抛 ValueError。"""
    from app.t_rounds.offline.loader import iter_minute_parquet

    root = tmp_path / "kline_minute"
    _write_partition(root, D1, _raw_minute(D1))
    _write_partition(root, D2, _raw_minute(D2, afternoon_start_1300=True))

    gen = iter_minute_parquet([root])
    first_date, first_df = next(gen)
    assert first_date == D1
    assert first_df.height == 241
    with pytest.raises(ValueError, match="午休结构异常"):
        next(gen)
