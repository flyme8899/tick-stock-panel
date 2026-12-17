"""资金流读侧告警、源纯度自检与 B 股板块归类。全部离线，不发外网请求。"""
from __future__ import annotations

import logging
from datetime import date

import polars as pl
import pytest

from app.fund_flow import store


def _clear_anomaly_warnings() -> None:
    warned = getattr(store, "_WARNED_STOCK_ANOMALIES", None)
    if warned is not None:
        warned.clear()


@pytest.fixture(autouse=True)
def _reset_stock_anomaly_warnings():
    _clear_anomaly_warnings()
    yield
    _clear_anomaly_warnings()


def _stock_row(
    code: str,
    *,
    trade_date: str,
    source: str | None = "eastmoney_datacenter",
    main_net: float = 1.0,
    large_net: float | None = 1.0,
    super_net: float | None = 2.0,
) -> dict:
    suffix = "SH" if code.startswith(("6", "9")) else "SZ"
    return {
        "symbol": f"{code}.{suffix}",
        "code": code,
        "name": f"样本{code}",
        "trade_date": trade_date,
        "main_net": main_net,
        "large_net": large_net,
        "super_net": super_net,
        "source": source,
    }


def _clean_rows(trade_date: str, count: int = 10) -> list[dict]:
    return [
        _stock_row(f"{600000 + index:06d}", trade_date=trade_date)
        for index in range(count)
    ]


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("200001", "b_share"),
        ("200012", "b_share"),
        ("201872", "b_share"),
        ("900901", "b_share"),
        ("900905", "b_share"),
        ("600000", "sh_main"),
        ("601398", "sh_main"),
        ("603000", "sh_main"),
        ("605056", "sh_main"),
        ("688981", "star"),
        ("689009", "star"),
        ("000001", "sz_main"),
        ("001979", "sz_main"),
        ("002415", "sz_main"),
        ("003816", "sz_main"),
        ("300750", "sz_gem"),
        ("301123", "sz_gem"),
        ("920001", "bj"),
        ("830799", "bj"),
        ("430047", "bj"),
    ],
)
def test_board_of_classifies_b_shares_and_keeps_existing_boards(
    code: str, expected: str,
) -> None:
    assert store.board_of(code) == expected


def test_b_share_does_not_gate_a_share_coverage(tmp_path) -> None:
    codes = (
        [f"600{i:03d}" for i in range(25)]
        + [f"688{i:03d}" for i in range(25)]
        + [f"000{i:03d}" for i in range(25)]
        + [f"300{i:03d}" for i in range(25)]
        + [f"920{i:03d}" for i in range(25)]
    )
    frame = pl.DataFrame({"code": codes})
    assert store.missing_boards(frame) == []

    inst = tmp_path / "instruments"
    inst.mkdir()
    all_codes = [*codes, "900901", "200001", "201872"]
    pl.DataFrame({"symbol": all_codes, "code": all_codes}).write_parquet(
        inst / "instruments.parquet"
    )
    expected, full = store.board_coverage(tmp_path)
    assert "b_share" not in expected
    assert store.missing_boards(frame, expected=expected, full=full) == []


def test_read_range_warns_when_large_or_super_all_null_for_a_day(
    tmp_path, caplog: pytest.LogCaptureFixture,
) -> None:
    store.write_rows(
        tmp_path,
        "stock",
        "2026-10-13",
        [
            _stock_row("600000", trade_date="2026-10-13", large_net=None, super_net=None),
            _stock_row("600001", trade_date="2026-10-13", large_net=None, super_net=None),
        ],
    )
    store.write_rows(tmp_path, "stock", "2026-10-14", _clean_rows("2026-10-14"))

    with caplog.at_level(logging.WARNING):
        frame = store.read_range(tmp_path, "stock")

    assert frame.height == 12
    messages = [record.getMessage() for record in caplog.records]
    hits = [message for message in messages if "个股资金流读侧" in message]
    assert any(
        "2026-10-13" in message and "large_net" in message and "super_net" in message
        for message in hits
    ), messages


@pytest.mark.parametrize(
    ("large_net", "super_net"),
    [(None, 2.0), (1.0, None)],
)
def test_read_range_warns_when_single_column_all_null(
    tmp_path, caplog: pytest.LogCaptureFixture, large_net, super_net,
) -> None:
    store.write_rows(
        tmp_path,
        "stock",
        "2026-10-13",
        [_stock_row("600000", trade_date="2026-10-13", large_net=large_net, super_net=super_net)],
    )

    with caplog.at_level(logging.WARNING):
        frame = store.read_range(tmp_path, "stock")

    assert frame.height == 1
    assert any("个股资金流读侧" in record.getMessage() for record in caplog.records)


def test_read_range_clean_data_does_not_warn(
    tmp_path, caplog: pytest.LogCaptureFixture,
) -> None:
    store.write_rows(tmp_path, "stock", "2026-10-13", _clean_rows("2026-10-13"))
    store.write_rows(tmp_path, "stock", "2026-10-14", _clean_rows("2026-10-14"))

    with caplog.at_level(logging.WARNING):
        frame = store.read_range(tmp_path, "stock")

    assert frame.height == 20
    assert not [record for record in caplog.records if "个股资金流读侧" in record.getMessage()]


def test_read_range_warns_when_mixed_source_over_two_percent(
    tmp_path, caplog: pytest.LogCaptureFixture,
) -> None:
    rows = _clean_rows("2026-10-13", count=100)
    for index in range(5):
        rows[index] = _stock_row(
            f"{600000 + index:06d}",
            trade_date="2026-10-13",
            source="akshare_ths",
            large_net=None,
            super_net=None,
        )
    store.write_rows(tmp_path, "stock", "2026-10-13", rows)

    with caplog.at_level(logging.WARNING):
        frame = store.read_range(tmp_path, "stock")

    assert frame.height == 100
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "个股资金流读侧" in message
        and "混源" in message
        and "2026-10-13" in message
        and "akshare_ths" in message
        for message in messages
    ), messages


def test_read_range_two_percent_non_datacenter_is_not_flagged_as_mixed(
    tmp_path, caplog: pytest.LogCaptureFixture,
) -> None:
    rows = _clean_rows("2026-10-13", count=100)
    for index in range(2):
        rows[index] = _stock_row(
            f"{600000 + index:06d}",
            trade_date="2026-10-13",
            source="akshare_em_rank",
        )
    store.write_rows(tmp_path, "stock", "2026-10-13", rows)

    with caplog.at_level(logging.WARNING):
        frame = store.read_range(tmp_path, "stock")

    assert frame.height == 100
    assert not [record for record in caplog.records if "混源" in record.getMessage()]


def test_read_range_mixed_warning_lists_only_affected_dates_sources(
    tmp_path, caplog: pytest.LogCaptureFixture,
) -> None:
    # 10-12 有 20 行 akshare_em_rank（2%，不应触发混源），但行基数大；
    # 10-13 有 3 行 akshare_ths（3%，触发）。告警只应列受影响日期的混入源。
    many = _clean_rows("2026-10-12", count=1000)
    for index in range(20):
        many[index] = _stock_row(
            f"{600000 + index:06d}",
            trade_date="2026-10-12",
            source="akshare_em_rank",
        )
    store.write_rows(tmp_path, "stock", "2026-10-12", many)
    few = _clean_rows("2026-10-13", count=100)
    for index in range(3):
        few[index] = _stock_row(
            f"{600000 + index:06d}",
            trade_date="2026-10-13",
            source="akshare_ths",
            large_net=None,
            super_net=None,
        )
    store.write_rows(tmp_path, "stock", "2026-10-13", few)

    with caplog.at_level(logging.WARNING):
        frame = store.read_range(tmp_path, "stock")

    assert frame.height == 1100
    mixed_messages = [
        record.getMessage() for record in caplog.records if "混源" in record.getMessage()
    ]
    assert mixed_messages
    message = mixed_messages[-1]
    assert "2026-10-13" in message
    assert "akshare_ths" in message
    assert "akshare_em_rank" not in message


def test_read_range_handles_date_typed_trade_date_partition(
    tmp_path, caplog: pytest.LogCaptureFixture,
) -> None:
    """9 列分区把 trade_date 存成 pl.Date 时，读侧告警不得抛 TypeError。"""
    day = "2026-10-13"
    rows = []
    for index in range(100):
        row = _stock_row(
            f"{600000 + index:06d}",
            trade_date=day,
            source="akshare_ths" if index < 5 else "eastmoney_datacenter",
        )
        row["trade_date"] = date.fromisoformat(day)
        row["main_net_5d"] = None
        rows.append(row)
    frame = pl.DataFrame(rows).with_columns(
        pl.col("main_net_5d").cast(pl.Float64),
    )
    assert len(frame.columns) == 9
    assert frame.schema["trade_date"] == pl.Date
    path = store.partition_file(tmp_path, "stock", day)
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.write_parquet(path)

    with caplog.at_level(logging.WARNING):
        result = store.read_range(tmp_path, "stock")

    assert result.height == 100
    messages = [record.getMessage() for record in caplog.records]
    assert any("混源" in message and day in message for message in messages), messages


def test_read_range_swallows_anomaly_warning_errors(
    tmp_path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store.write_rows(tmp_path, "stock", "2026-10-13", _clean_rows("2026-10-13"))

    def boom(_frame: pl.DataFrame) -> None:
        raise TypeError("warn failed")

    monkeypatch.setattr(store, "_warn_stock_range_anomalies", boom)
    with caplog.at_level(logging.DEBUG):
        result = store.read_range(tmp_path, "stock")

    assert result.height == 10
    assert any(
        "读侧告警检测失败" in record.getMessage() and "warn failed" in record.getMessage()
        for record in caplog.records
    )


def test_read_range_mixed_warning_labels_null_source_as_unknown(
    tmp_path, caplog: pytest.LogCaptureFixture,
) -> None:
    rows = _clean_rows("2026-10-13", count=100)
    for index in range(5):
        rows[index] = _stock_row(
            f"{600000 + index:06d}",
            trade_date="2026-10-13",
            source=None,
            large_net=None,
            super_net=None,
        )
    store.write_rows(tmp_path, "stock", "2026-10-13", rows)

    with caplog.at_level(logging.WARNING):
        result = store.read_range(tmp_path, "stock")

    assert result.height == 100
    messages = [record.getMessage() for record in caplog.records if "混源" in record.getMessage()]
    assert messages, [record.getMessage() for record in caplog.records]
    assert "unknown" in messages[-1]
    assert "(空)" not in messages[-1]


def test_read_range_warns_once_per_dirty_date_set(
    tmp_path, caplog: pytest.LogCaptureFixture,
) -> None:
    store.write_rows(tmp_path, "stock", "2026-10-13", [
        _stock_row("600000", trade_date="2026-10-13", large_net=None, super_net=None),
    ])
    with caplog.at_level(logging.WARNING):
        first = store.read_range(tmp_path, "stock")
        second = store.read_range(tmp_path, "stock")

    hits = [record.getMessage() for record in caplog.records if "整日全空" in record.getMessage()]
    assert first.height == second.height == 1
    assert len(hits) == 1, hits

    store.write_rows(tmp_path, "stock", "2026-10-14", [
        _stock_row("600001", trade_date="2026-10-14", large_net=None, super_net=None),
    ])
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        third = store.read_range(tmp_path, "stock")

    hits = [record.getMessage() for record in caplog.records if "整日全空" in record.getMessage()]
    assert third.height == 2
    assert len(hits) == 1, hits
    assert "2026-10-14" in hits[0]


def test_audit_stock_source_purity_clean_partitions(tmp_path) -> None:
    for index in range(5):
        day = f"2026-10-{13 + index:02d}"
        store.write_rows(tmp_path, "stock", day, _clean_rows(day, count=12))

    audit = store.audit_stock_source_purity(tmp_path, last_n_days=5)

    assert audit["ok"] is True
    assert audit["days_checked"] == 5
    assert audit["issues"] == []
    assert [item["trade_date"] for item in audit["daily"]] == [
        "2026-10-13", "2026-10-14", "2026-10-15", "2026-10-16", "2026-10-17",
    ]
    first = audit["daily"][0]
    assert first["rows"] == 12
    assert first["datacenter_ratio"] == pytest.approx(1.0)
    assert first["large_non_null_ratio"] == pytest.approx(1.0)
    assert first["super_non_null_ratio"] == pytest.approx(1.0)
    assert first["sources"] == {"eastmoney_datacenter": 12}


def test_audit_stock_source_purity_flags_mixed_ths_partition(tmp_path) -> None:
    old = "2026-10-10"
    store.write_rows(
        tmp_path,
        "stock",
        old,
        [_stock_row("600000", trade_date=old, source="akshare_ths", large_net=None, super_net=None)],
    )
    for index in range(4):
        day = f"2026-10-{13 + index:02d}"
        store.write_rows(tmp_path, "stock", day, _clean_rows(day, count=10))
    mixed_day = "2026-10-17"
    mixed = _clean_rows(mixed_day, count=10)
    for index in range(5):
        mixed[index] = _stock_row(
            f"{600000 + index:06d}",
            trade_date=mixed_day,
            source="akshare_ths",
            large_net=None,
            super_net=None,
        )
    store.write_rows(tmp_path, "stock", mixed_day, mixed)

    audit = store.audit_stock_source_purity(tmp_path, last_n_days=5)

    assert audit["ok"] is False
    assert audit["days_checked"] == 5
    # 只有最近 5 个分区参与检查，10-10 的旧脏分区不影响本次结论。
    assert audit["daily"][0]["trade_date"] == "2026-10-13"
    assert any("2026-10-17" in issue and "akshare_ths" in issue for issue in audit["issues"])
    assert any("large_net" in issue for issue in audit["issues"])
    assert any("super_net" in issue for issue in audit["issues"])
    last = audit["daily"][-1]
    assert last["trade_date"] == mixed_day
    assert last["rows"] == 10
    assert last["datacenter_ratio"] == pytest.approx(0.5)
    assert last["large_non_null_ratio"] == pytest.approx(0.5)
    assert last["super_non_null_ratio"] == pytest.approx(0.5)
    assert last["sources"] == {"eastmoney_datacenter": 5, "akshare_ths": 5}
