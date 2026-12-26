"""财报 PIT 公告选版、版本冲突硬拦截与全读端接入回归测试。"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.financials import router as financials_router
from app.backtest.fundamentals import attach_fundamental_factors, load_fundamental_snapshot
from app.custom.assistant import tools
from app.services import financial_analyzer, stock_analyzer
from app.services import financial_sync as fs
from app.services import financial_versions as fv
from app.services.financial_versions import ReportConflictError, select_reports
from app.tickflow.capabilities import Cap, CapabilityLimits, CapabilitySet


def _sample_income_rows() -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": ["001299.SZ"] * 5,
        "period_end": ["2024-03-31", "2024-03-31", "2023-12-31", "2023-09-30", "2023-06-30"],
        "announce_date": ["2024-04-28", "2024-08-27", "2024-04-03", "2023-10-30", "2023-08-30"],
        "income": [10.0, -20.0, 7.0, 8.0, 9.0],
        "eps": [1.0, None, 3.0, 4.0, 5.0],
    })


def test_as_of_switching_restatement_and_zero_lookahead(monkeypatch) -> None:
    monkeypatch.setattr(fv, "cn_today", lambda: date(2025, 1, 10))
    df = _sample_income_rows()

    # 1. 首个公告日前：完全看不到任何记录
    assert select_reports(df, "001299.SZ", "income", 4, as_of=date(2023, 8, 29)).is_empty()

    # 2. 更正公告前一日 (2024-08-26)：看到 2024-03-31 初版 (income=10, eps=1, restated=False)
    before = select_reports(df, "001299.SZ", "income", 1, as_of=date(2024, 8, 26))
    assert before.height == 1
    assert before["income"].item() == pytest.approx(10.0)
    assert before["eps"].item() == pytest.approx(1.0)
    assert before["selected_announce_date"].item() == "2024-04-28"
    assert before["versions_available"].item() == 1
    assert before["restated"].item() is False

    # 3. 更正公告当日 (2024-08-27)：切换到更正版，不跨版本拼接旧版 eps
    after = select_reports(df, "001299.SZ", "income", 1, as_of=date(2024, 8, 27))
    assert after.height == 1
    assert after["income"].item() == pytest.approx(-20.0)
    assert after["eps"].item() is None
    assert after["selected_announce_date"].item() == "2024-08-27"
    assert after["versions_available"].item() == 2
    assert after["restated"].item() is True

    # 4. 未来公告即使传入更晚的 as_of 也被 cn_today 截断，绝不前视
    future_row = pl.DataFrame({
        "symbol": ["001299.SZ"],
        "period_end": ["2024-12-31"],
        "announce_date": ["2025-03-15"],
        "income": [999.0],
        "eps": [9.9],
    })
    with_future = pl.concat([df, future_row])
    capped = select_reports(with_future, "001299.SZ", "income", 1, as_of=date(2025, 12, 31))
    assert capped["period_end"].item() == "2024-03-31"
    assert capped["income"].item() == pytest.approx(-20.0)


def test_exact_duplicates_deduplicate_without_conflict(monkeypatch) -> None:
    monkeypatch.setattr(fv, "cn_today", lambda: date(2025, 1, 10))
    df = _sample_income_rows()
    # 完全重复行（含 None、NaN 及仅日期格式 YYYY-MM-DD vs YYYYMMDD 差异）必须幂等去重，不误报 ReportConflictError
    nan_row = pl.DataFrame({
        "symbol": ["001299.SZ"],
        "period_end": ["2024-06-30"],
        "announce_date": ["2024-08-28"],
        "income": [float("nan")],
        "eps": [None],
    })
    compact_date_dup = df.slice(1, 1).with_columns(
        pl.lit("20240331").alias("period_end"),
        pl.lit("20240827").alias("announce_date"),
    )
    duplicated = pl.concat([df, df.head(2), nan_row, nan_row, compact_date_dup])
    selected = select_reports(duplicated, "001299.SZ", "income", 2)
    assert selected["period_end"].to_list() == ["2024-03-31", "2024-06-30"]
    assert selected["versions_available"].to_list() == [2, 1]


def test_same_day_material_conflict_raises_with_field_summary(monkeypatch) -> None:
    monkeypatch.setattr(fv, "cn_today", lambda: date(2025, 1, 10))
    df = _sample_income_rows()
    conflict_row = df.slice(1, 1).with_columns(pl.lit(88.0).alias("income"))
    with pytest.raises(ReportConflictError) as exc_info:
        select_reports(pl.concat([df, conflict_row]), "001299.SZ", "income", 1)

    msg = str(exc_info.value)
    assert "001299.SZ" in msg
    assert "income" in msg
    assert "2024-03-31" in msg
    assert "2024-08-27" in msg
    assert "公告版本冲突" in msg
    assert "-20.0" in msg and "88.0" in msg


def test_missing_or_null_announce_date_and_date_formats(monkeypatch) -> None:
    monkeypatch.setattr(fv, "cn_today", lambda: date(2025, 1, 10))
    df = _sample_income_rows()

    # 支持 Date / Datetime / YYYYMMDD / YYYY-MM-DD 格式
    date_typed = df.with_columns(
        pl.col("period_end").str.to_date(),
        pl.col("announce_date").str.replace_all("-", "").alias("announce_date"),
    )
    selected = select_reports(date_typed, "001299.SZ", "income", 1, as_of=date(2024, 8, 26))
    assert selected["income"].item() == pytest.approx(10.0)
    assert selected["selected_announce_date"].item() == "2024-04-28"

    dt_typed = df.with_columns(
        pl.col("announce_date").str.to_date().cast(pl.Datetime),
    )
    assert select_reports(dt_typed, "001299.SZ", "income", 1, as_of=date(2024, 8, 27))["income"].item() == pytest.approx(-20.0)

    # announce_date 列存在但取值为空 → 拒收，不静默前视
    null_ann = df.with_columns(pl.lit(None, dtype=pl.String).alias("announce_date"))
    assert select_reports(null_ann, "001299.SZ", "income", 1).is_empty()

    # 缺 announce_date 列：历史 as_of 查询返回空表；当前摘要 (as_of=None) 同报告期冲突仍拦截
    no_ann = df.drop("announce_date")
    assert select_reports(no_ann, "001299.SZ", "income", 2, as_of=date(2024, 9, 1)).is_empty()
    with pytest.raises(ReportConflictError, match="公告版本冲突"):
        select_reports(no_ann, "001299.SZ", "income", 1)


def test_sync_preserves_versions_and_readers_stay_consistent(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(fv, "cn_today", lambda: date(2025, 1, 10))
    source = _sample_income_rows()
    symbol = "001299.SZ"
    table = "income"
    monkeypatch.setattr(fs, "_fetch_table", lambda *a, **k: pl.concat([source, source.head(1)]))
    for _ in range(2):
        assert fs._sync_history_table_for_symbols(table, [symbol], tmp_path, None) == 5

    # financial_analyzer & stock_analyzer
    fin = financial_analyzer._load_stock_financials(tmp_path, symbol)[table]
    assert len(fin) == 4
    assert fin[0]["income"] == pytest.approx(-20.0)
    assert fin[0]["eps"] is None
    assert fin[0]["restated"] is True
    assert fin[0]["versions_available"] == 2
    assert fin[0]["selected_announce_date"] == "2024-08-27"
    assert stock_analyzer._load_financials(tmp_path, symbol)[table] == fin[:2]

    # assistant tools: as_of 零前视 + 宽表保留版本元数据
    ctx = tools.ToolContext.build(data_dir=tmp_path)
    before = tools._get_financials({"symbol": symbol, "table": table, "as_of": "2024-08-26"}, ctx)
    assert before["rows"][-1]["income"] == pytest.approx(10.0)

    wide = source.with_columns(*[pl.lit(i).alias(f"metric_{i}") for i in range(70)])
    fs._write_table("income", wide, tmp_path)
    wide_res = tools._get_financials({"symbol": symbol, "table": table, "periods": 1}, ctx)
    row = wide_res["rows"][0]
    assert row["selected_announce_date"] == "2024-08-27"
    assert row["restated"] is True
    assert row["versions_available"] == 2


def test_api_financials_supports_as_of_and_returns_409_on_conflict(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(fv, "cn_today", lambda: date(2025, 1, 10))
    source = _sample_income_rows()
    fs._write_table("income", source, tmp_path)

    app = FastAPI()
    app.include_router(financials_router)
    app.state.capabilities = CapabilitySet({Cap.FINANCIAL: CapabilityLimits()})
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    client = TestClient(app)

    r_before = client.get("/api/financials/income", params={"symbol": "001299.SZ", "as_of": "2024-08-26", "periods": 1})
    assert r_before.status_code == 200
    assert r_before.json()["data"][0]["income"] == pytest.approx(10.0)

    r_after = client.get("/api/financials/income", params={"symbol": "001299.SZ", "as_of": "2024-08-27", "periods": 1})
    assert r_after.status_code == 200
    assert r_after.json()["data"][0]["income"] == pytest.approx(-20.0)
    assert r_after.json()["data"][0]["restated"] is True

    # 其他财务端点同样走 PIT 选版
    for table, endpoint in (
        ("metrics", "/api/financials/metrics"),
        ("balance_sheet", "/api/financials/balance-sheet"),
        ("cash_flow", "/api/financials/cash-flow"),
        ("shares", "/api/financials/shares"),
    ):
        fs._write_table(table, source, tmp_path)
        resp = client.get(endpoint, params={"symbol": "001299.SZ", "as_of": "2024-08-26", "periods": 1})
        assert resp.status_code == 200
        assert resp.json()["data"][0]["income"] == pytest.approx(10.0)

    # 写入同日冲突记录 → API 显式返回 409 Conflict
    conflict = source.slice(1, 1).with_columns(pl.lit(88.0).alias("income"))
    fs._write_table("income", pl.concat([source, conflict]), tmp_path)
    r_conflict = client.get("/api/financials/income", params={"symbol": "001299.SZ"})
    assert r_conflict.status_code == 409
    assert "公告版本冲突" in r_conflict.json()["detail"]
    assert "income" in r_conflict.json()["detail"]


async def test_analyzers_stream_error_event_on_conflict(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(fv, "cn_today", lambda: date(2025, 1, 10))
    source = _sample_income_rows()
    conflict = source.slice(1, 1).with_columns(pl.lit(88.0).alias("income"))
    fs._write_table("income", pl.concat([source, conflict]), tmp_path)

    events = [
        json.loads(chunk)
        async for chunk in financial_analyzer.analyze_financials_stream(tmp_path, "001299.SZ")
    ]
    assert len(events) == 1
    assert events[0]["type"] == "error"
    assert "公告版本冲突" in events[0]["message"]

    kline = pl.DataFrame({
        "symbol": ["001299.SZ"] * 3,
        "date": [date(2024, 8, 25), date(2024, 8, 26), date(2024, 8, 27)],
        "open": [10.0, 10.2, 10.5],
        "high": [10.5, 10.6, 10.8],
        "low": [9.8, 10.0, 10.3],
        "close": [10.2, 10.5, 10.7],
        "volume": [100.0, 110.0, 120.0],
    })
    repo = SimpleNamespace(
        resolve_asset_type=lambda _sym: "stock",
        get_daily_asset=lambda *_a, **_k: kline,
    )
    stock_events = [
        json.loads(chunk)
        async for chunk in stock_analyzer.analyze_stock_stream(repo, tmp_path, "001299.SZ")
    ]
    assert len(stock_events) == 1
    assert stock_events[0]["type"] == "error"
    assert "公告版本冲突" in stock_events[0]["message"]


def test_fundamental_snapshot_blocks_period_regression_and_conflicts(tmp_path: Path) -> None:
    out = tmp_path / "financials" / "metrics"
    out.mkdir(parents=True)
    rows = pl.DataFrame({
        "period_end": ["2024-12-31", "2024-12-31", "2025-03-31", "2024-12-31", "2024-12-31"],
        "announce_date": ["20250320", "20250401", "20250410", "20250410", "20250412"],
        "roe": [10.0, 11.0, 12.0, 13.0, 14.0],
    }).with_columns(
        pl.lit("600000.SH").alias("symbol"),
        *[
            pl.lit(1.0).alias(k)
            for k in (
                "gross_margin",
                "net_margin",
                "revenue_yoy",
                "net_income_yoy",
                "debt_to_asset_ratio",
                "bps",
            )
        ],
    )
    path = out / "part.parquet"
    # 乱序 + 重复行写入
    pl.concat([rows.reverse(), rows.head(1)]).write_parquet(path)

    snapshot = load_fundamental_snapshot(tmp_path)
    assert snapshot is not None
    assert snapshot["roe"].to_list() == [10.0, 11.0, 12.0]
    assert snapshot["announce_date"].to_list() == ["2025-03-20", "2025-04-01", "2025-04-10"]

    # 历史 as_of 截断
    snap_early = load_fundamental_snapshot(tmp_path, as_of=date(2025, 4, 1))
    assert snap_early is not None
    assert snap_early["roe"].to_list() == [10.0, 11.0]

    panel = pl.DataFrame({
        "symbol": ["600000.SH"] * 4,
        "date": [date(2025, 4, 10) + timedelta(days=i) for i in range(4)],
        "close": [10.0] * 4,
        "raw_close": [10.0] * 4,
    })
    daily = attach_fundamental_factors(panel, snapshot, ["roe_latest"])
    assert daily["roe_latest"].to_list() == [11.0, 12.0, 12.0, 12.0]

    # 同报告期同公告日指标冲突 → 必须抛 ReportConflictError 并携带字段摘要
    pl.concat([rows, rows.head(1).with_columns(pl.lit(9.0).alias("roe"))]).write_parquet(path)
    with pytest.raises(ReportConflictError) as exc_info:
        load_fundamental_snapshot(tmp_path)
    msg = str(exc_info.value)
    assert "600000.SH" in msg
    assert "2024-12-31" in msg
    assert "2025-03-20" in msg
    assert "roe" in msg
    assert "公告版本冲突" in msg


def test_report_day_strips_whitespace_and_handles_compact_timestamps_and_invalid_dates(
    monkeypatch,
) -> None:
    monkeypatch.setattr(fv, "cn_today", lambda: date(2025, 1, 10))
    raw = pl.DataFrame({
        "d": [
            " 2024-04-20 ",
            "20240420 18:30:00",
            " 20240420T09:30:00 ",
            "2024-04-20T08:00:00Z",
            "20240420",
            "202404201",
            "2024-02-30",
            "2024-04-20extra",
            "not-a-date",
            "",
            None,
        ]
    })
    parsed = raw.select(fv.report_day("d").alias("parsed"))["parsed"].to_list()
    assert parsed == [
        date(2024, 4, 20),
        date(2024, 4, 20),
        date(2024, 4, 20),
        date(2024, 4, 20),
        date(2024, 4, 20),
        None,
        None,
        None,
        None,
        None,
        None,
    ]

    # 首尾空格不得截成 2024-04-02 导致 18 天前视
    padded = pl.DataFrame({
        "symbol": ["600000.SH"],
        "period_end": [" 2023-12-31 "],
        "announce_date": [" 2024-04-20 "],
        "roe": [15.0],
    })
    assert select_reports(padded, "600000.SH", "metrics", 1, as_of=date(2024, 4, 19)).is_empty()
    hit = select_reports(padded, "600000.SH", "metrics", 1, as_of=date(2024, 4, 20))
    assert hit.height == 1
    assert hit["selected_announce_date"].item() == "2024-04-20"


def test_pipeline_logs_warning_on_report_conflict(
    tmp_path: Path,
    monkeypatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    from app.config import settings
    from app.indicators import pipeline

    out = tmp_path / "financials" / "metrics"
    out.mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["600000.SH", "600000.SH"],
        "period_end": ["2024-12-31", "2024-12-31"],
        "announce_date": ["2025-03-20", "2025-03-20"],
        "roe": [10.0, 12.0],
        "gross_margin": [30.0, 30.0],
        "net_margin": [10.0, 10.0],
        "revenue_yoy": [5.0, 5.0],
        "net_income_yoy": [5.0, 5.0],
        "debt_to_asset_ratio": [40.0, 40.0],
        "bps": [5.0, 5.0],
    }).write_parquet(out / "part.parquet")

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    df = pl.DataFrame({
        "symbol": ["600000.SH"],
        "date": [date(2025, 3, 25)],
        "close": [10.0],
        "raw_close": [10.0],
    })
    with caplog.at_level(logging.WARNING, logger="app.indicators.pipeline"):
        result = pipeline._attach_referenced_extras(
            df,
            {"sig_roe": pl.col("roe_latest") > 5},
            needed={"sig_roe"},
            include_candles=False,
        )
    assert result.height == 1
    assert "roe_latest" not in result.columns
    assert any(
        rec.levelno == logging.WARNING and "公告版本冲突" in rec.getMessage()
        for rec in caplog.records
    )


def test_report_day_handles_float64_exact_integer_dates_and_rejects_fractional_or_nonfinite(
    monkeypatch,
) -> None:
    """[P3-3] Float64 精确整数 8 位日期 (如 20240420.0) 安全解析；小数 (20240420.5) 或非有限值返回 None。"""
    monkeypatch.setattr(fv, "cn_today", lambda: date(2025, 1, 10))
    frame = pl.DataFrame({
        "d": pl.Series(
            [
                20240420.0,
                20231231.0,
                20240420.5,
                20240420.0001,
                float("nan"),
                float("inf"),
                float("-inf"),
                -20240420.0,
                20240230.0,
                202404201.0,
                None,
            ],
            dtype=pl.Float64,
        )
    })
    parsed = frame.select(fv.report_day("d").alias("parsed"))["parsed"].to_list()
    assert parsed == [
        date(2024, 4, 20),
        date(2023, 12, 31),
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
    ]

    # 端到端验证 select_reports 在 Float64 公告日下精确切版且拒收带小数/NaN 公告日
    df = pl.DataFrame({
        "symbol": ["600000.SH"] * 3,
        "period_end": pl.Series([20231231.0, 20240331.0, 20240630.0], dtype=pl.Float64),
        "announce_date": pl.Series([20240420.0, 20240428.5, float("nan")], dtype=pl.Float64),
        "roe": [15.0, 20.0, 25.0],
    })
    selected = select_reports(df, "600000.SH", "metrics", 5, as_of=date(2024, 12, 31))
    assert selected.height == 1
    assert selected["selected_announce_date"].item() == "2024-04-20"
    assert selected["roe"].item() == pytest.approx(15.0)
