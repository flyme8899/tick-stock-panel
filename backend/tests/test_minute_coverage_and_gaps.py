"""Wave 2 PR-4 测试：分钟覆盖分资产体检、热路径零 Parquet 扫描、缺口持久化与范围补拉、权限门禁。"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import auth as auth_api
from app.api import data as data_api
from app.services import auth as auth_service
from app.services import minute_coverage, minute_gaps
from app.services.data_status_cache import invalidate_data_cache
from app.tickflow.repository import DataStore, KlineRepository


def _full_day_timestamps(day: date, *, close_stamped: bool = False) -> list[datetime]:
    """生成完整交易日 240 根分钟时间戳（支持开盘/收盘标记法）。"""
    shift = 1 if close_stamped else 0
    morning_start = datetime(day.year, day.month, day.day, 9, 30) + timedelta(minutes=shift)
    afternoon_start = datetime(day.year, day.month, day.day, 13, 0) + timedelta(minutes=shift)
    return [morning_start + timedelta(minutes=i) for i in range(120)] + [
        afternoon_start + timedelta(minutes=i) for i in range(120)
    ]


def _make_minute_df(
    symbol: str,
    day: date,
    *,
    timestamps: list[datetime] | None = None,
    price: float = 10.0,
    volume: float = 100.0,
    amount: float = 100000.0,
) -> pl.DataFrame:
    ts = timestamps if timestamps is not None else _full_day_timestamps(day)
    n = len(ts)
    return pl.DataFrame(
        {
            "symbol": [symbol] * n,
            "datetime": ts,
            "open": [price] * n,
            "high": [price * 1.01] * n,
            "low": [price * 0.99] * n,
            "close": [price] * n,
            "volume": [volume] * n,
            "amount": [amount] * n,
        }
    )


def _write_minute(root: Path, asset: str, day: date, df: pl.DataFrame) -> Path:
    folder = root / ("kline_etf_minute" if asset == "etf" else "kline_minute")
    part = folder / f"date={day.isoformat()}" / "part.parquet"
    part.parent.mkdir(parents=True, exist_ok=True)
    df.write_parquet(part)
    return part


def _write_daily(
    root: Path,
    asset: str,
    day: date,
    rows: list[tuple[str, float, float]],
) -> Path:
    folder = root / ("kline_etf_daily" if asset == "etf" else "kline_daily")
    part = folder / f"date={day.isoformat()}" / "part.parquet"
    part.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {
            "symbol": [r[0] for r in rows],
            "date": [day] * len(rows),
            "open": [10.0] * len(rows),
            "high": [10.5] * len(rows),
            "low": [9.5] * len(rows),
            "close": [10.2] * len(rows),
            "volume": [r[1] for r in rows],
            "amount": [r[2] for r in rows],
        }
    ).write_parquet(part)
    return part


def test_stock_and_etf_coverage_split_and_hot_path_zero_parquet_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """股票与 ETF 分资产独立覆盖汇总（full/partial/unknown），且热路径严格零 Parquet 扫描。"""
    d1 = date(2026, 12, 18)
    d2 = date(2026, 12, 21)
    d3 = date(2026, 12, 22)

    # 股票：d1 完整 (open-stamped), d2 部分缺口 (仅上午 120 根), d3 缺日线对照 -> unknown
    _write_daily(tmp_path, "stock", d1, [("600001.SH", 1000.0, 10000.0)])
    p_s1 = _write_minute(tmp_path, "stock", d1, _make_minute_df("600001.SH", d1))

    _write_daily(tmp_path, "stock", d2, [("600001.SH", 1000.0, 10000.0)])
    p_s2 = _write_minute(
        tmp_path,
        "stock",
        d2,
        _make_minute_df("600001.SH", d2, timestamps=_full_day_timestamps(d2)[:120]),
    )

    p_s3 = _write_minute(tmp_path, "stock", d3, _make_minute_df("600001.SH", d3))

    # ETF：d1 完整 (close-stamped 09:31..11:30 & 13:01..15:00), d2 有停牌零成交残留 + 正常 ETF -> full
    _write_daily(tmp_path, "etf", d1, [("510300.SH", 5000.0, 20000.0)])
    p_e1 = _write_minute(
        tmp_path,
        "etf",
        d1,
        _make_minute_df("510300.SH", d1, timestamps=_full_day_timestamps(d1, close_stamped=True)),
    )

    _write_daily(
        tmp_path,
        "etf",
        d2,
        [("510300.SH", 5000.0, 20000.0), ("510500.SH", 0.0, 0.0)],
    )
    etf_d2_df = pl.concat(
        [
            _make_minute_df("510300.SH", d2),
            _make_minute_df(
                "510500.SH",
                d2,
                timestamps=_full_day_timestamps(d2)[:5],
                volume=0.0,
                amount=0.0,
            ),
        ]
    )
    p_e2 = _write_minute(tmp_path, "etf", d2, etf_d2_df)

    # 先执行一次离线体检/清单刷新（此时允许读 Parquet 生成轻量 minute-coverage.json）
    for part in (p_s1, p_s2, p_s3, p_e1, p_e2):
        res = minute_coverage.refresh_partition_manifest(part)
        assert res is not None

    # 强制封死 Polars Parquet 读写入口，验证全部热路径均 0 次 Parquet 扫描
    def _forbid_parquet(*args, **kwargs):
        raise AssertionError("热路径严禁扫描或读取 Parquet 文件！")

    monkeypatch.setattr(pl, "read_parquet", _forbid_parquet)
    monkeypatch.setattr(pl, "scan_parquet", _forbid_parquet)

    by_asset = minute_coverage.asset_coverage_summary(tmp_path)
    stock = by_asset["stock"]
    etf = by_asset["etf"]

    assert stock["asset_type"] == "stock"
    assert stock["trading_days"] == 3
    assert stock["checked_days"] == 3
    assert stock["full_days"] == 1
    assert stock["partial_days"] == 1
    assert stock["unknown_days"] == 1
    assert stock["earliest_full"] == d1.isoformat()
    assert stock["latest_full"] == d1.isoformat()
    assert stock["partial_dates"] == [d2.isoformat()]
    assert stock["unknown_dates"] == [d3.isoformat()]

    assert etf["asset_type"] == "etf"
    assert etf["trading_days"] == 2
    assert etf["checked_days"] == 2
    assert etf["full_days"] == 2
    assert etf["partial_days"] == 0
    assert etf["unknown_days"] == 0
    assert etf["earliest_full"] == d1.isoformat()
    assert etf["latest_full"] == d2.isoformat()

    # HTTP 只读体检接口同样零 Parquet 扫描
    invalidate_data_cache(None)
    app = FastAPI()
    app.include_router(data_api.router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    with TestClient(app) as client:
        r_cov = client.get("/api/data/minute/coverage")
        assert r_cov.status_code == 200
        payload = r_cov.json()
        assert payload["by_asset"]["stock"]["full_days"] == 1
        assert payload["by_asset"]["etf"]["full_days"] == 2

        r_gaps = client.get("/api/data/minute/gaps")
        assert r_gaps.status_code == 200
        assert r_gaps.json()["total_gaps"] == 0


def test_coverage_manifest_invalidates_when_partition_changes(tmp_path: Path) -> None:
    """分钟或日线分区一旦被改写，旧 `minute-coverage.json` 签名立即失配，不再误报 full。"""
    day = date(2026, 12, 18)
    _write_daily(tmp_path, "stock", day, [("600001.SH", 1000.0, 10000.0)])
    part = _write_minute(tmp_path, "stock", day, _make_minute_df("600001.SH", day))
    res = minute_coverage.refresh_partition_manifest(part)
    assert res is not None and res["level"] == "full"

    assert minute_coverage.summary(tmp_path / "kline_minute")["full_days"] == 1

    # 覆写为残缺分区（不刷新清单）
    _write_minute(
        tmp_path,
        "stock",
        day,
        _make_minute_df("600001.SH", day, timestamps=_full_day_timestamps(day)[:60]),
    )
    stale = minute_coverage.summary(tmp_path / "kline_minute")
    assert stale["full_days"] == 0
    assert stale["unknown_days"] == 1


def test_session_bars_does_not_mask_midday_hole_and_expected_bars_intraday() -> None:
    """早午盘独立计数：两端都存在不能抵消中间空洞；盘中 expected 按北京时刻折算。"""
    day = date(2026, 12, 18)
    ts = _full_day_timestamps(day)
    # 去掉上午中间 20 根，同时多加一根 11:30（模拟端点冗余）
    holed = ts[:30] + ts[50:120] + [datetime(2026, 12, 18, 11, 30)] + ts[120:]
    df = _make_minute_df("600001.SH", day, timestamps=holed)
    groups = minute_gaps.minute_groups(df, day, minute_gaps.FULL_DAY_BARS)
    assert int(groups["covered"][0]) == 220

    assert minute_gaps.expected_bars_for(day, day, (9, 25)) == 0
    assert minute_gaps.expected_bars_for(day, day, (10, 0)) == 30
    assert minute_gaps.expected_bars_for(day, day, (12, 0)) == 120
    assert minute_gaps.expected_bars_for(day, day, (14, 0)) == 180
    assert minute_gaps.expected_bars_for(day, day, (15, 5)) == 240
    assert minute_gaps.expected_bars_for(day, date(2026, 12, 19), (9, 0)) == 240


def test_gap_scan_persistence_backfill_and_idempotent_cleanup(tmp_path: Path) -> None:
    """缺口扫描持久化 -> 局部补拉后已补齐日自动清除、未补拉日保留 -> 支持显式清理。"""
    d1 = date(2026, 12, 17)
    d2 = date(2026, 12, 18)
    _write_daily(tmp_path, "etf", d1, [("510300.SH", 5000.0, 20000.0)])
    _write_daily(tmp_path, "etf", d2, [("510300.SH", 5000.0, 20000.0)])
    _write_minute(
        tmp_path,
        "etf",
        d1,
        _make_minute_df("510300.SH", d1, timestamps=_full_day_timestamps(d1)[:100]),
    )
    _write_minute(
        tmp_path,
        "etf",
        d2,
        _make_minute_df("510300.SH", d2, timestamps=_full_day_timestamps(d2)[:150]),
    )

    etf_dir = tmp_path / "kline_etf_minute"
    scan = minute_gaps.scan_minute_gaps(
        etf_dir,
        today=date(2026, 12, 21),
        now_hm=(16, 0),
    )
    assert len(scan["gaps"]) == 2
    state1 = minute_gaps.record_gap_scan(tmp_path, "etf", scan)
    assert state1["total_gaps"] == 2

    # 幂等重录同一扫描结果
    state1_again = minute_gaps.record_gap_scan(tmp_path, "etf", scan)
    assert state1_again["total_gaps"] == 2

    # 仅补拉 d1，验证 d1 缺口自动清除而 d2 缺口保留，且 d1 覆盖清单升级为 full
    repo = KlineRepository(DataStore(tmp_path))

    def _fake_sync(syms: list[str], day: date, asset: str) -> int:
        assert asset == "etf"
        df = pl.concat([_make_minute_df(s, day) for s in syms])
        _write_minute(tmp_path, asset, day, df)
        return df.height

    repaired = minute_gaps.repair_minute_gaps(
        repo,
        None,
        asset_type="etf",
        dates=[d1.isoformat()],
        now=datetime(2026, 12, 21, 16, 0),
        sync_fn=_fake_sync,
    )
    assert repaired["status"] == "ok"
    assert repaired["rows_written"] == 240
    assert repaired["remaining_gaps"] == 0

    state2 = minute_gaps.load_gap_state(tmp_path, asset_type="etf")
    assert state2["total_gaps"] == 1
    assert [g["date"] for g in state2["by_asset"]["etf"]["gaps"]] == [d2.isoformat()]

    cov = minute_coverage.summary(etf_dir)
    assert cov["full_days"] == 1
    assert cov["partial_days"] == 1
    assert cov["earliest_full"] == d1.isoformat()

    # 显式按日期清理剩余缺口状态
    cleared = minute_gaps.clear_gap_state(tmp_path, asset_type="etf", dates=[d2.isoformat()])
    assert cleared["total_gaps"] == 0


def test_minute_gap_management_endpoints_require_manage_auth(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """所有分钟缺口扫描/修复/清理写端点均须挂 _MANAGE；只读查询不受写门禁阻断。"""
    monkeypatch.setattr(auth_service, "is_configured", lambda: True)
    monkeypatch.setattr(auth_service, "is_valid_session", lambda t: t == "admin-session")
    monkeypatch.delenv("TSP_CORS_ORIGINS", raising=False)
    monkeypatch.delenv("CORS_ALLOW_ORIGINS", raising=False)

    app = FastAPI()
    app.include_router(data_api.router)
    app.state.repo = KlineRepository(DataStore(tmp_path))
    app.state.capabilities = SimpleNamespace(has=lambda cap: False)

    with TestClient(app, base_url="http://127.0.0.1:3018", client=("127.0.0.1", 50000)) as client:
        # 未登录访问写端点 -> 401
        for path, body in (
            ("/api/data/minute/gaps/scan", {"asset_type": "stock"}),
            ("/api/data/minute/gaps/repair", {"asset_type": "stock"}),
            ("/api/data/minute/gaps/clear", {"asset_type": "stock"}),
        ):
            r = client.post(path, json=body)
            assert r.status_code == 401, (path, r.status_code)

        # 已登录但跨站 Origin -> 403
        client.cookies.set(auth_api.COOKIE_NAME, "admin-session")
        r_csrf = client.post(
            "/api/data/minute/gaps/scan",
            json={"asset_type": "stock"},
            headers={"Origin": "https://evil.example"},
        )
        assert r_csrf.status_code == 403

        # 同源已登录 -> 200
        r_ok = client.post("/api/data/minute/gaps/scan", json={"asset_type": "all"})
        assert r_ok.status_code == 200
        assert r_ok.json()["status"] == "ok"


def test_partial_symbol_repair_and_scan_preserve_other_symbols_on_same_day(tmp_path: Path) -> None:
    """R2 P2-1: 局部标的补拉或局部扫描仅更新 scoped_symbols，绝不误删同日其他标的缺口。"""
    day = date(2026, 12, 18)
    _write_daily(
        tmp_path,
        "stock",
        day,
        [("000001.SZ", 1000.0, 10000.0), ("600519.SH", 2000.0, 300000.0)],
    )
    _write_minute(
        tmp_path,
        "stock",
        day,
        pl.concat(
            [
                _make_minute_df("000001.SZ", day, timestamps=_full_day_timestamps(day)[:100]),
                _make_minute_df("600519.SH", day, timestamps=_full_day_timestamps(day)[:80]),
            ]
        ),
    )

    stock_dir = tmp_path / "kline_minute"
    full_scan = minute_gaps.scan_minute_gaps(
        stock_dir,
        today=date(2026, 12, 21),
        now_hm=(16, 0),
    )
    assert sorted(g["symbol"] for g in full_scan["gaps"]) == ["000001.SZ", "600519.SH"]
    minute_gaps.record_gap_scan(tmp_path, "stock", full_scan)

    # 仅对 000001.SZ 执行局部补拉：把 000001.SZ 补满 240 根，同时保留 600519.SH 的残缺数据
    repo = KlineRepository(DataStore(tmp_path))

    def _fake_sync(syms: list[str], target_day: date, asset: str) -> int:
        assert syms == ["000001.SZ"]
        part = stock_dir / f"date={target_day.isoformat()}" / "part.parquet"
        existing = pl.read_parquet(part).filter(~pl.col("symbol").is_in(syms))
        fixed = _make_minute_df("000001.SZ", target_day)
        pl.concat([existing, fixed]).sort(["symbol", "datetime"]).write_parquet(part)
        return fixed.height

    res = minute_gaps.repair_minute_gaps(
        repo,
        None,
        asset_type="stock",
        dates=[day.isoformat()],
        symbols=["000001.SZ"],
        now=datetime(2026, 12, 21, 16, 0),
        sync_fn=_fake_sync,
    )
    assert res["status"] == "ok"
    assert res["remaining_gaps"] == 0

    state = minute_gaps.load_gap_state(tmp_path, asset_type="stock")
    assert state["total_gaps"] == 1
    remaining_gaps = state["by_asset"]["stock"]["gaps"]
    assert len(remaining_gaps) == 1
    assert remaining_gaps[0]["symbol"] == "600519.SH"
    assert remaining_gaps[0]["date"] == day.isoformat()


def test_half_corrupt_manifest_does_not_pollute_summary_symbols(tmp_path: Path) -> None:
    """R2 P3-2: 半损坏 manifest（合法 stamp/date/symbols 但非法 rows）不得污染 symbols_covered 或 rows。"""
    import json

    d1 = date(2026, 12, 18)
    d2 = date(2026, 12, 21)
    _write_daily(tmp_path, "stock", d1, [("600001.SH", 1000.0, 10000.0)])
    p1 = _write_minute(tmp_path, "stock", d1, _make_minute_df("600001.SH", d1))
    assert minute_coverage.refresh_partition_manifest(p1) is not None

    _write_daily(tmp_path, "stock", d2, [("600002.SH", 1000.0, 10000.0)])
    p2 = _write_minute(tmp_path, "stock", d2, _make_minute_df("600002.SH", d2))
    stamp2 = minute_coverage.signature(p2)

    for bad_rows in ("not-an-int", True, -10):
        (p2.parent / "minute-coverage.json").write_text(
            json.dumps(
                {
                    "stamp": stamp2,
                    "symbols": ["POISON_SYM.SH"],
                    "result": {"date": d2.isoformat(), "rows": bad_rows, "level": "full"},
                }
            ),
            encoding="utf-8",
        )
        agg = minute_coverage.summary(tmp_path / "kline_minute")
        assert agg["full_days"] == 1
        assert agg["unknown_days"] == 1
        assert agg["symbols_covered"] == 1
        assert agg["rows"] == 240


def test_minute_post_endpoints_reject_non_object_json_with_400(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 P3-1: POST 传入非 JSON 对象（如 [] / 标量 / 坏 JSON）统一返回 HTTP 400 而非 500。"""
    monkeypatch.setattr(auth_service, "is_configured", lambda: True)
    monkeypatch.setattr(auth_service, "is_valid_session", lambda t: t == "admin-session")
    monkeypatch.delenv("TSP_CORS_ORIGINS", raising=False)
    monkeypatch.delenv("CORS_ALLOW_ORIGINS", raising=False)

    app = FastAPI()
    app.include_router(data_api.router)
    app.state.repo = KlineRepository(DataStore(tmp_path))
    app.state.capabilities = SimpleNamespace(has=lambda cap: False)

    with TestClient(app, base_url="http://127.0.0.1:3018", client=("127.0.0.1", 50000)) as client:
        client.cookies.set(auth_api.COOKIE_NAME, "admin-session")
        for path in (
            "/api/data/minute/gaps/scan",
            "/api/data/minute/gaps/repair",
            "/api/data/minute/gaps/clear",
        ):
            assert client.post(path, json=[]).status_code == 400
            assert client.post(path, json="bad").status_code == 400
            assert (
                client.post(path, content=b"{not-json", headers={"Content-Type": "application/json"}).status_code
                == 400
            )
