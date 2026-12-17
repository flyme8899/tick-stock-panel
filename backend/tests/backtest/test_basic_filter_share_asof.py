"""回测基础过滤的价格和总市值不能用前复权价或当前股本。

价格带对比的是当日不复权收盘。总市值 = 不复权收盘 × 当天已经公开的总股本。
股本来自 financials/shares, 严格按公告日生效 (CONTRIBUTING §3.4):
可用日是 period_end 与 announce_date 中较晚的那个; announce_date 为空的行不生效
(不得回退到 period_end, 否则 12-31 的年报会在次年 3-4 月公告前提前泄露);
股本表整列缺 announce_date 时历史不可用, 整段回退 instruments 当前股本。
"""
from __future__ import annotations

import logging
from datetime import date
from pathlib import Path

import numpy as np
import polars as pl
import pyarrow.dataset as pads

from app.backtest.matrix import (
    MarketDataMatrix,
    _build_basic_filter_mask_uncached,
    _instrument_axis_values,
    _resolve_matrix_storage_fields,
    _total_share_events,
    load_market_data_matrix_from_parquet,
)


def _market(
    close: list,
    *,
    raw_close: list | None = None,
    total_shares: list | None = None,
    symbols: tuple[str, ...] | None = None,
) -> MarketDataMatrix:
    prices = np.asarray(close, dtype=np.float32)
    if prices.ndim == 1:
        prices = prices.reshape(-1, 1)
    rows, assets = prices.shape
    if symbols is None:
        symbols = tuple(f"S{index}" for index in range(assets))
    fields: dict[str, np.ndarray] = {}
    if raw_close is not None:
        fields["raw_close"] = np.asarray(raw_close, dtype=np.float32).reshape(rows, assets)
    if total_shares is not None:
        fields["total_shares"] = np.asarray(total_shares, dtype=np.float32).reshape(rows, assets)
    return MarketDataMatrix(
        timestamps=np.arange(rows, dtype=np.int64),
        timestamp_labels=tuple(f"d{index}" for index in range(rows)),
        session_ids=np.arange(rows, dtype=np.int32),
        symbols=symbols,
        names=symbols,
        open=prices,
        high=prices,
        low=prices,
        close=prices,
        volume=np.ones((rows, assets), dtype=np.float32),
        tradable=np.ones((rows, assets), dtype=np.uint8),
        limit_up_locked=np.zeros((rows, assets), dtype=np.uint8),
        limit_down_locked=np.zeros((rows, assets), dtype=np.uint8),
        fields=fields,
    )


def test_price_filter_keeps_stock_whose_raw_price_is_above_three() -> None:
    """前复权价低于 3、当日实际价高于 3 时, 不能被价格带误杀。"""
    market = _market(
        close=[[2.5, 10.0], [1.0, 10.0]],
        raw_close=[[10.0, 2.5], [100.0, 400.0]],
        symbols=("LOW_ADJ.SZ", "LOW_RAW.SZ"),
    )
    mask = _build_basic_filter_mask_uncached(
        market,
        {"enabled": True, "price_min": 3, "price_max": 300},
    )
    assert mask.tolist() == [[True, False], [True, False]]


def test_price_filter_without_raw_close_still_uses_close() -> None:
    market = _market(close=[[2.0], [4.0]])
    mask = _build_basic_filter_mask_uncached(
        market,
        {"enabled": True, "price_min": 3},
    )
    assert mask[:, 0].tolist() == [False, True]


def test_market_cap_uses_old_shares_before_change_and_raw_price() -> None:
    """股本变更后: 变更前用旧股本, 变更后用新股本; 价格用当日实际价。"""
    market = _market(
        close=[[2.0], [2.0]],
        raw_close=[[10.0], [10.0]],
        total_shares=[[100.0], [300.0]],
        symbols=("000001.SZ",),
    )
    mask = _build_basic_filter_mask_uncached(
        market,
        {"enabled": True, "market_cap_min": 2000},
    )
    # 10×100=1000 不够; 10×300=3000 通过。前复权 2 元无论哪档股本都到不了 2000。
    assert mask[:, 0].tolist() == [False, True]


def test_total_shares_resolved_as_daily_matrix(tmp_path: Path) -> None:
    pl.DataFrame({
        "symbol": ["000001.SZ"],
        "date": [date(2024, 4, 15)],
        "open": [10.0],
        "high": [10.0],
        "low": [10.0],
        "close": [10.0],
        "volume": [1.0],
        "raw_close": [10.0],
    }).write_parquet(tmp_path / "part.parquet")
    dataset = pads.dataset(str(tmp_path / "part.parquet"), format="parquet")
    instruments = pl.DataFrame({
        "symbol": ["000001.SZ"],
        "total_shares": [100.0],
        "float_shares": [80.0],
    })
    _parquet_fields, matrix_fields, vector_fields = _resolve_matrix_storage_fields(
        dataset,
        frozenset({"total_shares", "float_shares", "raw_close"}),
        instruments,
    )
    assert "total_shares" in matrix_fields
    assert "total_shares" not in vector_fields
    assert vector_fields == ["float_shares"]


def test_share_asof_boundaries_use_later_of_period_and_announce() -> None:
    dates = [
        date(2024, 4, 12),
        date(2024, 4, 15),
        date(2024, 4, 16),
        date(2024, 6, 28),
        date(2024, 7, 1),
        date(2024, 8, 13),
        date(2024, 8, 14),
    ]
    symbols = ["AAA.SZ", "BBB.SZ", "CCC.SZ", "DDD.SZ", "EEE.SZ", "FFF.SZ"]
    instruments = pl.DataFrame({
        "symbol": symbols,
        "name": symbols,
        "total_shares": [999.0, 50.0, 999.0, 999.0, 999.0, 999.0],
    })
    history = pl.DataFrame({
        "symbol": [
            "AAA.SZ", "AAA.SZ", "AAA.SZ",
            "CCC.SZ", "CCC.SZ",
            "DDD.SZ", "DDD.SZ", "DDD.SZ",
            "EEE.SZ", "EEE.SZ",
            "FFF.SZ",
        ],
        "period_end": [
            date(2023, 12, 31), date(2024, 6, 30), date(2024, 3, 31),
            date(2023, 12, 31), date(2024, 3, 31),
            date(2023, 9, 30), date(2024, 1, 31), date(2024, 3, 31),
            date(2023, 12, 31), date(2024, 4, 15),
            date(2024, 12, 31),
        ],
        "announce_date": [
            date(2024, 4, 15), date(2024, 4, 20), date(2024, 8, 14),
            date(2024, 1, 1), date(2024, 4, 13),
            date(2024, 1, 1), date(2024, 4, 15), date(2024, 4, 15),
            date(2024, 1, 1), None,
            date(2024, 12, 31),
        ],
        "total_shares": [
            100.0, 180.0, 250.0,
            40.0, 70.0,
            1.0, 5.0, 10.0,
            30.0, 80.0,
            80.0,
        ],
    })

    _names, fields, _limits = _instrument_axis_values(
        symbols,
        {"total_shares"},
        instruments,
        time_count=len(dates),
        trading_dates=dates,
        share_history=history,
    )
    shares = fields["total_shares"]
    assert [symbol for symbol in symbols] == list(symbols)
    # 最早公告 4/15。4/12 早于任何记录, 用最早已知 100, 不用当前 999。
    # 6/30 是周日, 且晚于 4/20 的公告, 所以 6/28 仍是 100, 7/1 才是 180。
    # 8/14 公告当天才换成 250。
    np.testing.assert_array_equal(
        shares[:, 0],
        np.array([100, 100, 100, 100, 180, 180, 250], dtype=np.float32),
    )
    # 财务表没有 BBB, 整列退回 instruments 当前股本。
    np.testing.assert_array_equal(shares[:, 1], np.full(len(dates), 50, dtype=np.float32))
    # 4/13 是周六。周五仍用旧股本, 下周一才用新股本。
    np.testing.assert_array_equal(
        shares[:, 2],
        np.array([40, 70, 70, 70, 70, 70, 70], dtype=np.float32),
    )
    # 同一可用日两条记录, 报告期更晚的 10 覆盖 5。
    np.testing.assert_array_equal(
        shares[:, 3],
        np.array([1, 10, 10, 10, 10, 10, 10], dtype=np.float32),
    )
    # 公告日为空的那条 (period_end 4/15, 股本 80) 不生效 (CONTRIBUTING §3.4):
    # 不能回退到报告期 4/15 提前泄露, 整段保持 4/13 已公告的旧股本 30。
    np.testing.assert_array_equal(
        shares[:, 4],
        np.array([30, 30, 30, 30, 30, 30, 30], dtype=np.float32),
    )
    # 窗口内全部早于唯一记录: 整段用最早已知 80, 不用当前 999。
    np.testing.assert_array_equal(shares[:, 5], np.full(len(dates), 80, dtype=np.float32))


def test_share_asof_ignores_null_announce_rows_without_leaking_period_end() -> None:
    """年报 period_end=12-31 但 announce_date 为空: 次年公告前不得提前生效。"""
    dates = [
        date(2024, 12, 30),
        date(2024, 12, 31),
        date(2025, 1, 2),
        date(2025, 3, 3),
        date(2025, 4, 30),
    ]
    instruments = pl.DataFrame({
        "symbol": ["AAA.SZ"],
        "name": ["AAA"],
        "total_shares": [999.0],
    })
    history = pl.DataFrame({
        "symbol": ["AAA.SZ", "AAA.SZ", "AAA.SZ"],
        "period_end": [
            date(2023, 12, 31), date(2024, 9, 30), date(2024, 12, 31),
        ],
        "announce_date": [date(2024, 4, 15), date(2024, 10, 25), None],
        "total_shares": [100.0, 150.0, 900.0],
    })
    _names, fields, _limits = _instrument_axis_values(
        ["AAA.SZ"],
        {"total_shares"},
        instruments,
        time_count=len(dates),
        trading_dates=dates,
        share_history=history,
    )
    # 900 那条 announce_date 为空, 整段不得生效; 一直沿用 10-25 已公告的 150。
    np.testing.assert_array_equal(
        fields["total_shares"][:, 0],
        np.array([150, 150, 150, 150, 150], dtype=np.float32),
    )


def test_share_asof_keeps_later_period_end_when_announce_precedes_it() -> None:
    """announce_date 早于 period_end 时仍取两者较晚的报告期 (保留 max 保守语义)。"""
    dates = [date(2024, 3, 20), date(2024, 3, 29), date(2024, 4, 1)]
    instruments = pl.DataFrame({
        "symbol": ["AAA.SZ"],
        "name": ["AAA"],
        "total_shares": [999.0],
    })
    history = pl.DataFrame({
        "symbol": ["AAA.SZ", "AAA.SZ"],
        "period_end": [date(2023, 12, 31), date(2024, 3, 31)],
        # 第二条公告日早于报告期: 公告时报告期还没结束, 只能按 3/31 生效。
        "announce_date": [date(2024, 2, 1), date(2024, 3, 20)],
        "total_shares": [100.0, 250.0],
    })
    _names, fields, _limits = _instrument_axis_values(
        ["AAA.SZ"],
        {"total_shares"},
        instruments,
        time_count=len(dates),
        trading_dates=dates,
        share_history=history,
    )
    np.testing.assert_array_equal(
        fields["total_shares"][:, 0],
        np.array([100, 100, 250], dtype=np.float32),
    )


def test_share_asof_symbol_with_all_null_announce_falls_back_to_instruments() -> None:
    """某标的全部行 announce_date 为空: 回退 instruments, 不抛异常也不拖累别的标的。"""
    dates = [date(2024, 4, 15), date(2024, 6, 28)]
    instruments = pl.DataFrame({
        "symbol": ["AAA.SZ", "BBB.SZ"],
        "name": ["AAA", "BBB"],
        "total_shares": [999.0, 888.0],
    })
    history = pl.DataFrame({
        "symbol": ["AAA.SZ", "BBB.SZ", "BBB.SZ"],
        "period_end": [date(2023, 12, 31), date(2023, 12, 31), date(2024, 3, 31)],
        "announce_date": [date(2024, 1, 1), None, None],
        "total_shares": [100.0, 200.0, 300.0],
    })
    _names, fields, _limits = _instrument_axis_values(
        ["AAA.SZ", "BBB.SZ"],
        {"total_shares"},
        instruments,
        time_count=len(dates),
        trading_dates=dates,
        share_history=history,
    )
    np.testing.assert_array_equal(
        fields["total_shares"][:, 0],
        np.array([100, 100], dtype=np.float32),
    )
    np.testing.assert_array_equal(
        fields["total_shares"][:, 1],
        np.array([888, 888], dtype=np.float32),
    )


def test_total_share_events_missing_announce_column_returns_none(monkeypatch, caplog) -> None:
    """整列缺 announce_date 的股本表不可用于历史总股本 (直接调用也 fail-closed)。"""
    from app.backtest import matrix as matrix_module

    monkeypatch.setattr(matrix_module, "_warned_missing_announce_date", False)
    history = pl.DataFrame({
        "symbol": ["AAA.SZ"],
        "period_end": [date(2023, 12, 31)],
        "total_shares": [100.0],
    })
    with caplog.at_level(logging.WARNING, logger=matrix_module.__name__):
        assert _total_share_events(history, ["AAA.SZ"]) is None
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING and "announce_date" in record.getMessage()
    ]
    assert len(warnings) == 1


def test_all_null_announce_history_falls_back_to_instruments_without_raising(
    monkeypatch, caplog,
) -> None:
    """整张股本表所有行 announce_date 都为空: 全表回退 instruments, 不抛异常。

    丢弃行告警与全部回退告警各自模块级去重一次, 且记录丢弃行数与涉及标的数。
    """
    from app.backtest import matrix as matrix_module

    monkeypatch.setattr(matrix_module, "_warned_missing_announce_date", False)
    monkeypatch.setattr(matrix_module, "_warned_dropped_null_announce", False)
    monkeypatch.setattr(matrix_module, "_warned_empty_share_events", False)
    dates = [date(2024, 4, 15), date(2024, 6, 28)]
    instruments = pl.DataFrame({
        "symbol": ["AAA.SZ"],
        "name": ["AAA"],
        "total_shares": [999.0],
    })
    history = pl.DataFrame({
        "symbol": ["AAA.SZ", "AAA.SZ"],
        "period_end": [date(2023, 12, 31), date(2024, 3, 31)],
        "announce_date": [None, None],
        "total_shares": [100.0, 400.0],
    })
    with caplog.at_level(logging.WARNING, logger=matrix_module.__name__):
        _names, fields, _limits = _instrument_axis_values(
            ["AAA.SZ"],
            {"total_shares"},
            instruments,
            time_count=len(dates),
            trading_dates=dates,
            share_history=history,
        )
        _names_again, fields_again, _limits_again = _instrument_axis_values(
            ["AAA.SZ"],
            {"total_shares"},
            instruments,
            time_count=len(dates),
            trading_dates=dates,
            share_history=history,
        )
    np.testing.assert_array_equal(
        fields["total_shares"][:, 0],
        np.array([999, 999], dtype=np.float32),
    )
    np.testing.assert_array_equal(
        fields_again["total_shares"][:, 0],
        np.array([999, 999], dtype=np.float32),
    )
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
    ]
    drop_warnings = [message for message in messages if "丢弃缺 announce_date" in message]
    fallback_warnings = [message for message in messages if "回退 instruments" in message]
    assert len(drop_warnings) == 1
    assert len(fallback_warnings) == 1
    assert "2 行" in drop_warnings[0] and "1 个标的" in drop_warnings[0]
    assert "2 行" in fallback_warnings[0] and "1 个标的" in fallback_warnings[0]


def test_null_announce_rows_dropped_warns_once_with_counts(monkeypatch, caplog) -> None:
    """行级 announce_date 为空被丢弃时只告警一次, 记录行数与涉及标的数。"""
    from app.backtest import matrix as matrix_module

    monkeypatch.setattr(matrix_module, "_warned_dropped_null_announce", False)
    monkeypatch.setattr(matrix_module, "_warned_empty_share_events", False)
    history = pl.DataFrame({
        "symbol": ["AAA.SZ", "AAA.SZ", "BBB.SZ", "CCC.SZ"],
        "period_end": [
            date(2023, 12, 31), date(2024, 3, 31),
            date(2024, 3, 31), date(2024, 3, 31),
        ],
        "announce_date": [date(2024, 4, 15), None, None, date(2024, 4, 15)],
        "total_shares": [100.0, 900.0, 200.0, 300.0],
    })
    with caplog.at_level(logging.WARNING, logger=matrix_module.__name__):
        first = _total_share_events(history, ["AAA.SZ", "BBB.SZ"])
        second = _total_share_events(history, ["AAA.SZ", "BBB.SZ"])

    assert first is not None and second is not None
    assert first["symbol"].to_list() == ["AAA.SZ"]
    assert first["total_shares"].to_list() == [100.0]
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
    ]
    drop_warnings = [message for message in messages if "丢弃缺 announce_date" in message]
    assert len(drop_warnings) == 1
    assert "2 行" in drop_warnings[0]
    assert "2 个标的" in drop_warnings[0]
    assert not any("回退 instruments" in message for message in messages)


def test_missing_announce_column_falls_back_to_instruments_and_warns_once(
    tmp_path: Path, monkeypatch, caplog,
) -> None:
    """股本表整列缺 announce_date: 历史总股本回退 instruments, 且只告警一次。"""
    from app.backtest import matrix as matrix_module

    monkeypatch.setattr(matrix_module, "_warned_missing_announce_date", False)
    root = tmp_path / "kline_daily_enriched"
    days = [date(2024, 4, 12), date(2024, 4, 15)]
    for current in days:
        partition = root / f"date={current.isoformat()}"
        partition.mkdir(parents=True)
        pl.DataFrame({
            "symbol": ["000001.SZ"],
            "date": [current],
            "open": [10.0],
            "high": [10.0],
            "low": [10.0],
            "close": [10.0],
            "volume": [1000.0],
            "raw_close": [10.0],
        }).write_parquet(partition / "part.parquet")
    share_dir = tmp_path / "financials" / "shares"
    share_dir.mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["000001.SZ", "000001.SZ"],
        "period_end": [date(2023, 12, 31), date(2024, 3, 31)],
        "total_shares": [100.0, 400.0],
    }).write_parquet(share_dir / "part.parquet")
    instruments = pl.DataFrame({
        "symbol": ["000001.SZ"],
        "name": ["测试"],
        "total_shares": [999.0],
        "float_shares": [999.0],
    })

    with caplog.at_level(logging.WARNING, logger=matrix_module.__name__):
        first_history = matrix_module._load_matrix_share_history(root)
        second_history = matrix_module._load_matrix_share_history(root)

    assert first_history is None
    assert second_history is None
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING and "announce_date" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "总股本" in warnings[0]
    # 缺公告日列 → 历史总股本不可用, 整段回退 instruments 当前股本 999。
    loaded = load_market_data_matrix_from_parquet(
        root, days[0], days[-1],
        field_columns={"raw_close", "total_shares"},
        instruments=instruments,
    )
    np.testing.assert_array_equal(
        loaded.field("total_shares")[:, 0],
        np.array([999, 999], dtype=np.float32),
    )


def test_share_asof_accepts_string_dates() -> None:
    history = pl.DataFrame({
        "symbol": ["AAA.SZ", "AAA.SZ"],
        "period_end": ["2023-12-31", "2024-03-31"],
        "announce_date": ["2024-04-12", "2024-04-16"],
        "total_shares": [100.0, 200.0],
    })
    dates = [date(2024, 4, 12), date(2024, 4, 15), date(2024, 4, 16)]
    instruments = pl.DataFrame({
        "symbol": ["AAA.SZ"],
        "name": ["AAA"],
        "total_shares": [999.0],
    })
    _names, fields, _limits = _instrument_axis_values(
        ["AAA.SZ"],
        {"total_shares"},
        instruments,
        time_count=len(dates),
        trading_dates=dates,
        share_history=history,
    )
    np.testing.assert_array_equal(
        fields["total_shares"][:, 0],
        np.array([100, 100, 200], dtype=np.float32),
    )


def test_loader_filters_with_raw_close_and_announced_shares(tmp_path: Path) -> None:
    root = tmp_path / "kline_daily_enriched"
    days = [date(2024, 4, 12), date(2024, 4, 15)]
    for current in days:
        partition = root / f"date={current.isoformat()}"
        partition.mkdir(parents=True)
        pl.DataFrame({
            "symbol": ["000001.SZ"],
            "date": [current],
            "open": [2.5],
            "high": [2.5],
            "low": [2.5],
            "close": [2.5],
            "volume": [1000.0],
            "raw_close": [10.0],
        }).write_parquet(partition / "part.parquet")
    share_dir = tmp_path / "financials" / "shares"
    share_dir.mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["000001.SZ", "000001.SZ"],
        "period_end": ["2023-12-31", "2024-03-31"],
        "announce_date": ["2024-01-10", "2024-04-15"],
        "total_shares": [100.0, 400.0],
    }).write_parquet(share_dir / "part.parquet")
    instruments = pl.DataFrame({
        "symbol": ["000001.SZ"],
        "name": ["测试"],
        "total_shares": [999.0],
        "float_shares": [999.0],
    })

    market = load_market_data_matrix_from_parquet(
        root,
        days[0],
        days[-1],
        field_columns={"raw_close", "total_shares"},
        instruments=instruments,
    )

    np.testing.assert_array_equal(
        market.field("total_shares")[:, 0],
        np.array([100, 400], dtype=np.float32),
    )
    mask = _build_basic_filter_mask_uncached(
        market,
        {"enabled": True, "price_min": 3, "market_cap_min": 2000},
    )
    # 实际价 10 元过价格带。10×100 不够 2000, 10×400 够。
    # 若误用前复权 2.5, 两天都会被价格带或市值线去掉。
    assert mask[:, 0].tolist() == [False, True]
