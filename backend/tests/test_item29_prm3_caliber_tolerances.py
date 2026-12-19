"""Item 29 PR-M3: 分钟口径分类器真实世界容错与 --apply 前置拦截.

覆盖:
- 有界缺日K锚点容忍 (<= max_missing_daily_ratio 且剩余锚点通过) vs 大面积缺锚点拒绝;
- 有界离群标的容忍 (<= max_unknown_ratio) vs 真混尺拒绝;
- 物理包含不变式识别 raw_missing_close_auction (15:00 竞价刷新 high/low、尾部少量 bar 缺失、
  09:30 零量占位 bar);
- 真残缺日 (amount_ratio 中位 0.369 / 违反包含关系) 仍严格判 mixed_or_unknown;
- --apply 默认全量前置拦截 (遇 mixed_or_unknown 零写盘) 与 --allow-skip-unknown 显式放行
  (仍绝不创建全局 .raw_basis);
- 转换后复验与 --verify-only 闭环 (含轻微缺锚点/离群容忍).
"""
from __future__ import annotations

from datetime import date, datetime

import polars as pl
import pytest

from app.services import minute_caliber

DAY = date(2026, 10, 12)
QFQ_DAY = date(2026, 8, 20)
EX_DATE = date(2026, 9, 15)
CUTOFF = date(2026, 10, 9)
EX_FACTOR = 1.25


def _dt(day: date, hour: int, minute: int) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute)


def _minute_rows(
    day: date,
    symbol: str,
    *,
    open_: float = 10.0,
    high: float = 10.5,
    low: float = 9.8,
    close: float = 10.0,
    amount: float = 1_000_000.0,
    placeholder_open: float | None = None,
    last_bar: tuple[int, int] | None = None,
) -> list[tuple]:
    rows: list[tuple] = []
    if placeholder_open is not None:
        rows.append((
            symbol, _dt(day, 9, 30), placeholder_open, placeholder_open,
            placeholder_open, placeholder_open, 0.0, 0.0,
        ))
    h_end, m_end = last_bar if last_bar is not None else (14, 57)
    rows.append((
        symbol, _dt(day, 9, 31), open_, high, low, close, 100.0, amount * 0.4,
    ))
    rows.append((
        symbol, _dt(day, h_end, m_end), open_, high, low, close, 100.0, amount * 0.6,
    ))
    return rows


def _minute_frame(rows: list[tuple]) -> pl.DataFrame:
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


def _daily_frame(rows: list[dict], day: date = DAY) -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": [r["symbol"] for r in rows],
        "date": [day] * len(rows),
        "open": [r.get("open", 10.0) for r in rows],
        "high": [r.get("high", 10.5) for r in rows],
        "low": [r.get("low", 9.8) for r in rows],
        "close": [r.get("close", 10.0) for r in rows],
        "volume": [r.get("volume", 200.0) for r in rows],
        "amount": [r.get("amount", 1_000_000.0) for r in rows],
    })


def _sym(i: int) -> str:
    return f"6{i:05d}.SH"


# ---------------------------------------------------------------- 有界缺锚点

def test_bounded_missing_daily_anchor_tolerated_and_reported():
    """200 只里 1 只缺日K锚点 (0.5% <= 1%) 不否决整日, 报告样本与比例。"""
    symbols = [_sym(i) for i in range(199)]
    rows = []
    for s in symbols:
        rows.extend(_minute_rows(DAY, s))
    rows.extend(_minute_rows(DAY, "999999.SZ"))
    minute = _minute_frame(rows)
    daily = _daily_frame([{"symbol": s} for s in symbols])

    result = minute_caliber.audit_minute_day_vs_daily(minute, daily, DAY)

    assert result["classification"] == "raw"
    assert result["missing_daily"] == 1
    assert result["missing_daily_ratio"] == pytest.approx(1 / 200)
    assert result["missing_daily_sample"] == ["999999.SZ"]
    assert result["unknown_ratio"] == 0.0
    assert result["unknown_sample"] == []
    assert result["unknown_anchored"] == 0


def test_missing_daily_anchor_over_ratio_limit_rejects_day():
    """100/200 缺锚点 (50% > 1%) 严格判 mixed_or_unknown; 样本最多 10 个且有序。"""
    minute_rows = []
    daily_rows = []
    for i in range(200):
        s = _sym(i)
        minute_rows.extend(_minute_rows(DAY, s))
        if i < 100:
            daily_rows.append({"symbol": s})
    result = minute_caliber.audit_minute_day_vs_daily(
        _minute_frame(minute_rows), _daily_frame(daily_rows), DAY,
    )
    assert result["classification"] == "mixed_or_unknown"
    assert result["reason"] == "missing_daily_anchor"
    assert result["missing_daily"] == 100
    assert result["missing_daily_ratio"] == pytest.approx(0.5)
    assert len(result["missing_daily_sample"]) == 10
    assert result["missing_daily_sample"] == sorted(result["missing_daily_sample"])


def test_missing_daily_ratio_is_configurable():
    """同一天 0.5% 缺锚点: 默认通过, 收紧到 0.1% 则拒绝。"""
    symbols = [_sym(i) for i in range(199)]
    rows = [r for s in symbols for r in _minute_rows(DAY, s)]
    rows.extend(_minute_rows(DAY, "999999.SZ"))
    minute = _minute_frame(rows)
    daily = _daily_frame([{"symbol": s} for s in symbols])

    assert minute_caliber.audit_minute_day_vs_daily(
        minute, daily, DAY,
    )["classification"] == "raw"
    rejected = minute_caliber.audit_minute_day_vs_daily(
        minute, daily, DAY, max_missing_daily_ratio=0.001,
    )
    assert rejected["classification"] == "mixed_or_unknown"
    assert rejected["reason"] == "missing_daily_anchor"


def test_sparse_pure_qfq_early_day_still_rejected():
    """早期稀疏日: 缺锚点仅 0.3% 但一致口径覆盖仅 ~9% → 仍 mixed_or_unknown。"""
    total = 1000
    minute_rows: list[tuple] = []
    daily_rows: list[dict] = []
    scales: dict[str, float] = {}
    # 3 只无锚点 (0.3%)
    for i in range(total):
        s = _sym(i)
        if i < 90:
            # qfq as-of-cutoff: minute = raw / 1.25, amount raw
            minute_rows.extend(_minute_rows(
                DAY, s, open_=10.0 / EX_FACTOR, high=10.5 / EX_FACTOR,
                low=9.8 / EX_FACTOR, close=10.0 / EX_FACTOR,
            ))
            daily_rows.append({"symbol": s})
            scales[s] = EX_FACTOR
        elif i < 997:
            # 真残缺: 分钟价与日K/复权都不一致
            minute_rows.extend(_minute_rows(
                DAY, s, open_=7.0, high=7.2, low=6.8, close=7.1,
                amount=369_000.0,
            ))
            daily_rows.append({"symbol": s})
            scales[s] = EX_FACTOR
        else:
            minute_rows.extend(_minute_rows(DAY, s))
    result = minute_caliber.audit_minute_day_vs_daily(
        _minute_frame(minute_rows), _daily_frame(daily_rows), DAY,
        adj_scale_map=scales,
    )
    assert result["classification"] == "mixed_or_unknown"
    assert result["reason"] == "symbol_caliber_mismatch"
    assert result["missing_daily"] == 3
    assert result["missing_daily_ratio"] == pytest.approx(0.003)


# ---------------------------------------------------------------- 有界离群标的

def test_bounded_unknown_outlier_tolerated_in_raw_day():
    """500 只里 1 只脏因子 (0.2% <= 0.5%) → 允许, 报告 unknown_ratio/sample。"""
    symbols = [_sym(i) for i in range(500)]
    rows = []
    for i, s in enumerate(symbols):
        if i == 0:
            rows.extend(_minute_rows(DAY, s, close=12.0, high=12.5))
        else:
            rows.extend(_minute_rows(DAY, s))
    daily = _daily_frame([{"symbol": s} for s in symbols])

    result = minute_caliber.audit_minute_day_vs_daily(
        _minute_frame(rows), daily, DAY,
    )
    assert result["classification"] == "raw"
    assert result["unknown_ratio"] == pytest.approx(1 / 500)
    assert result["unknown_sample"] == [symbols[0]]
    # 容忍的未知标的仍计入 unknown 总数 (旧语义: unknown + missing_daily)
    assert result["unknown"] == 1
    assert result["unknown_anchored"] == 1


def test_dirty_outliers_five_percent_rejected_as_mixed():
    """500 只里 25 只脏因子 (5% > 0.5%) → 严格 mixed_or_unknown。"""
    symbols = [_sym(i) for i in range(500)]
    rows = []
    bad = set(symbols[:25])
    for s in symbols:
        if s in bad:
            rows.extend(_minute_rows(DAY, s, close=12.0, high=12.5))
        else:
            rows.extend(_minute_rows(DAY, s))
    daily = _daily_frame([{"symbol": s} for s in symbols])

    result = minute_caliber.audit_minute_day_vs_daily(
        _minute_frame(rows), daily, DAY,
    )
    assert result["classification"] == "mixed_or_unknown"
    assert result["reason"] == "symbol_caliber_mismatch"
    assert result["unknown_ratio"] == pytest.approx(25 / 500)
    assert len(result["unknown_sample"]) == 10


def test_unknown_ratio_is_configurable_and_qfq_outlier_tolerated():
    """qfq 日 1 只脏因子 (0.2%) 默认通过; 收紧到 0.1% 拒绝。"""
    symbols = [_sym(i) for i in range(500)]
    rows = []
    scales = {}
    for i, s in enumerate(symbols):
        scales[s] = EX_FACTOR
        if i == 0:
            rows.extend(_minute_rows(
                DAY, s, open_=10.0 / EX_FACTOR, high=10.5 / EX_FACTOR,
                low=9.8 / EX_FACTOR, close=12.0,
            ))
        else:
            rows.extend(_minute_rows(
                DAY, s, open_=10.0 / EX_FACTOR, high=10.5 / EX_FACTOR,
                low=9.8 / EX_FACTOR, close=10.0 / EX_FACTOR,
            ))
    minute = _minute_frame(rows)
    daily = _daily_frame([{"symbol": s} for s in symbols])

    result = minute_caliber.audit_minute_day_vs_daily(
        minute, daily, DAY, adj_scale_map=scales,
    )
    assert result["classification"] == "qfq_as_of_cutoff"
    assert result["unknown_ratio"] == pytest.approx(1 / 500)
    assert result["unknown_sample"] == [symbols[0]]

    rejected = minute_caliber.audit_minute_day_vs_daily(
        minute, daily, DAY, adj_scale_map=scales, max_unknown_ratio=0.001,
    )
    assert rejected["classification"] == "mixed_or_unknown"


def test_mixed_raw_and_qfq_half_half_rejected():
    """50% raw + 50% qfq 真混尺 (两口径各占一半) → mixed_or_unknown。"""
    symbols = [_sym(i) for i in range(100)]
    rows = []
    scales = {}
    for i, s in enumerate(symbols):
        scales[s] = EX_FACTOR
        if i < 50:
            rows.extend(_minute_rows(DAY, s))  # raw
        else:
            rows.extend(_minute_rows(
                DAY, s, open_=10.0 / EX_FACTOR, high=10.5 / EX_FACTOR,
                low=9.8 / EX_FACTOR, close=10.0 / EX_FACTOR,
            ))
    result = minute_caliber.audit_minute_day_vs_daily(
        _minute_frame(rows), _daily_frame([{"symbol": s} for s in symbols]),
        DAY, adj_scale_map=scales,
    )
    assert result["classification"] == "mixed_or_unknown"
    assert result["reason"] == "symbol_caliber_mismatch"


# ---------------------------------------------------------------- 物理包含

def test_physical_containment_close_auction_refresh_high_low():
    """15:00 竞价刷新日线 high/low (分钟落在日线区间内) → raw_missing_close_auction。"""
    symbols = [_sym(i) for i in range(100)]
    rows = []
    for i, s in enumerate(symbols):
        if i < 60:
            # 缺 15:00 收盘竞价: 分钟 O/H/L/C 均被包含, 但日线 high 更高 / low 更低,
            # close 不同, amount 少 1.5%
            rows.extend(_minute_rows(
                DAY, s, open_=10.0, high=10.5, low=9.8, close=10.1,
                amount=985_000.0, placeholder_open=9.5,
            ))
        else:
            rows.extend(_minute_rows(DAY, s))
    daily_rows = []
    for i, s in enumerate(symbols):
        if i < 60:
            daily_rows.append({
                "symbol": s, "open": 10.0, "high": 10.9, "low": 9.6,
                "close": 10.3, "amount": 1_000_000.0,
            })
        else:
            daily_rows.append({"symbol": s})
    result = minute_caliber.audit_minute_day_vs_daily(
        _minute_frame(rows), _daily_frame(daily_rows), DAY,
    )
    assert result["classification"] == "raw_missing_close_auction"
    assert result["physical_containment"] == 60
    assert result["unknown"] == 0
    assert result["unknown_ratio"] == 0.0
    assert result["amount_ratio_median"] == pytest.approx(0.985, abs=1e-4)
    # 09:30 零量占位 bar 的 open 被正确容忍
    assert result["placeholder_open_tolerated"] == 60


def test_physical_containment_tail_bars_missing_like_1103():
    """类似 2026-11-03: 尾部少量 bar 缺失, amount 比 ~0.96, 日线极值刷新 → 接受。"""
    symbols = [_sym(i) for i in range(200)]
    rows = []
    daily_rows = []
    for s in symbols:
        rows.extend(_minute_rows(
            DAY, s, open_=10.0, high=10.5, low=9.6, close=10.1,
            amount=962_000.0, last_bar=(14, 41),
        ))
        daily_rows.append({
            "symbol": s, "open": 10.0, "high": 10.7, "low": 9.4,
            "close": 10.4, "amount": 1_000_000.0,
        })
    result = minute_caliber.audit_minute_day_vs_daily(
        _minute_frame(rows), _daily_frame(daily_rows), DAY,
    )
    assert result["classification"] == "raw_missing_close_auction"
    assert result["physical_containment"] == 200
    assert result["amount_ratio_median"] == pytest.approx(0.962, abs=1e-4)


def test_partial_day_amount_ratio_369_rejected():
    """真残缺日 (amount 比 0.369) 即使价格被日线区间包含也必须拦截。"""
    symbols = [_sym(i) for i in range(200)]
    rows = []
    daily_rows = []
    for s in symbols:
        rows.extend(_minute_rows(
            DAY, s, open_=10.0, high=10.4, low=9.9, close=10.0,
            amount=369_000.0,
        ))
        daily_rows.append({
            "symbol": s, "open": 10.0, "high": 10.5, "low": 9.8,
            "close": 10.0, "amount": 1_000_000.0,
        })
    result = minute_caliber.audit_minute_day_vs_daily(
        _minute_frame(rows), _daily_frame(daily_rows), DAY,
    )
    assert result["classification"] == "mixed_or_unknown"
    # 0.369 低于单标的物理包含下界 → 全部归为未知口径 (中位仍为 0.369)
    assert result["reason"] == "symbol_caliber_mismatch"
    assert result["unknown_ratio"] == pytest.approx(1.0)
    assert result["amount_ratio_median"] == pytest.approx(0.369, abs=1e-4)


def test_median_amount_ratio_below_close_auction_range_rejected():
    """全部标的成交额比 0.85: 通过单标的下界 (>=0.80) 但日级中位低于 0.94 区间。"""
    symbols = [_sym(i) for i in range(100)]
    rows = []
    daily_rows = []
    for s in symbols:
        rows.extend(_minute_rows(
            DAY, s, open_=10.0, high=10.5, low=9.8, close=10.1,
            amount=850_000.0,
        ))
        daily_rows.append({
            "symbol": s, "open": 10.0, "high": 10.9, "low": 9.6,
            "close": 10.3, "amount": 1_000_000.0,
        })
    result = minute_caliber.audit_minute_day_vs_daily(
        _minute_frame(rows), _daily_frame(daily_rows), DAY,
    )
    assert result["classification"] == "mixed_or_unknown"
    assert result["reason"] == "amount_ratio_out_of_range"
    assert result["physical_containment"] == 100


def test_physical_containment_violations_rejected():
    """违反包含关系 (开放价不符 / 分钟低点低于日K低点 / 高点超日K高点 / 成交额超日K
    / 收盘价超出日K区间) 必须判 mixed_or_unknown。"""
    cases = [
        # (minute kwargs, daily kwargs)
        ({"open_": 9.9}, {}),
        ({"low": 9.5}, {}),
        ({"high": 10.8}, {}),
        ({"amount": 1_050_000.0}, {}),
        ({"close": 11.0}, {"high": 10.5}),
    ]
    for minute_kw, daily_kw in cases:
        symbols = [_sym(i) for i in range(50)]
        rows = [
            r for s in symbols
            for r in _minute_rows(DAY, s, **minute_kw)
        ]
        daily = _daily_frame([{"symbol": s, **daily_kw} for s in symbols])
        result = minute_caliber.audit_minute_day_vs_daily(
            _minute_frame(rows), daily, DAY,
        )
        assert result["classification"] == "mixed_or_unknown", (minute_kw, daily_kw)
        assert result["reason"] == "symbol_caliber_mismatch"


def test_qfq_prices_are_not_mistaken_for_physical_containment():
    """qfq 价格整体低于日K (低点跌破日K低点) 不能靠物理包含蒙混过关。"""
    symbols = [_sym(i) for i in range(50)]
    rows = [
        r for s in symbols
        for r in _minute_rows(
            DAY, s, open_=10.0 / EX_FACTOR, high=10.5 / EX_FACTOR,
            low=9.8 / EX_FACTOR, close=10.0 / EX_FACTOR,
        )
    ]
    result = minute_caliber.audit_minute_day_vs_daily(
        _minute_frame(rows), _daily_frame([{"symbol": s} for s in symbols]), DAY,
    )
    assert result["classification"] == "mixed_or_unknown"
    assert result["physical_containment"] == 0


# ---------------------------------------------------------------- migrate 闭环

def test_migrate_tolerates_bounded_missing_anchor_and_outliers(tmp_path):
    """migrate_minute_to_raw: 0.2% 缺锚点 + 0.4% 脏因子仍可转换并复验通过建标记。"""
    from app.services import minute_adjust

    symbols = [_sym(i) for i in range(500)]
    missing, dirty, good = symbols[0], symbols[1:3], symbols[3:]
    minute_rows: list[tuple] = []
    daily_rows: list[dict] = []
    factor_rows: list[tuple] = []
    for s in symbols:
        if s == missing:
            minute_rows.extend(_minute_rows(QFQ_DAY, s))
            continue
        factor_rows.append((s, EX_DATE, EX_FACTOR))
        daily_rows.append({"symbol": s})
        k = 0.7 if s in dirty else 1.0 / EX_FACTOR
        minute_rows.extend(_minute_rows(
            QFQ_DAY, s, open_=10.0 * k, high=10.5 * k,
            low=9.8 * k, close=10.0 * k,
        ))

    minute_part = tmp_path / "kline_minute" / f"date={QFQ_DAY.isoformat()}" / "part.parquet"
    minute_part.parent.mkdir(parents=True)
    _minute_frame(minute_rows).write_parquet(minute_part)
    daily_part = tmp_path / "kline_daily" / f"date={QFQ_DAY.isoformat()}" / "part.parquet"
    daily_part.parent.mkdir(parents=True)
    _daily_frame(daily_rows, QFQ_DAY).write_parquet(daily_part)
    adj_dir = tmp_path / "adj_factor"
    adj_dir.mkdir()
    pl.DataFrame(
        {
            "symbol": [r[0] for r in factor_rows],
            "trade_date": [r[1] for r in factor_rows],
            "ex_factor": [r[2] for r in factor_rows],
        },
        schema={"symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64},
    ).write_parquet(adj_dir / "all.parquet")

    stats = minute_adjust.migrate_minute_to_raw(tmp_path)
    assert stats["failed"] == 0
    assert stats["mixed_or_unknown"] == 0
    assert stats["converted_symbols"] == 499
    assert stats["marked"] is True
    stored = pl.read_parquet(minute_part)
    assert stored.filter(pl.col("symbol") == good[0])["close"].to_list()[-1] == pytest.approx(10.0)
    # 缺日K锚点标的不缩放、不崩溃 (scale=1.0)
    assert stored.filter(pl.col("symbol") == missing)["close"].to_list()[-1] == pytest.approx(10.0)
    assert minute_adjust.read_day_basis(tmp_path, QFQ_DAY)["basis"] == "raw"


# ---------------------------------------------------------------- 收口: contain_amount 下界

@pytest.mark.parametrize("bad_ratio", [0.05, 0.369])
def test_severely_incomplete_minority_cannot_bypass_physical_containment(bad_ratio):
    """49% 标的严重残缺 (成交额比 0.05/0.369, 价格仍在日K区间) + 51% 正常 raw
    不得因中位成交额比 ~1.0 而放行, 必须判 mixed_or_unknown。"""
    symbols = [_sym(i) for i in range(100)]
    rows = []
    daily_rows = []
    for i, s in enumerate(symbols):
        if i < 49:
            rows.extend(_minute_rows(
                DAY, s, open_=10.0, high=10.5, low=9.8, close=10.1,
                amount=1_000_000.0 * bad_ratio,
            ))
            daily_rows.append({
                "symbol": s, "open": 10.0, "high": 10.9, "low": 9.6,
                "close": 10.3, "amount": 1_000_000.0,
            })
        else:
            rows.extend(_minute_rows(DAY, s))
            daily_rows.append({"symbol": s})
    result = minute_caliber.audit_minute_day_vs_daily(
        _minute_frame(rows), _daily_frame(daily_rows), DAY,
    )
    assert result["classification"] == "mixed_or_unknown"
    assert result["reason"] == "symbol_caliber_mismatch"
    assert result["physical_containment"] == 0
    assert result["unknown_ratio"] == pytest.approx(49 / 100)


def test_few_low_amount_outliers_tolerated_like_production_days():
    """少数真实低额标的 (0.2%, 成交额比 0.5) 低于单标的下界时仍按有界离群容忍,
    不把正常缺收盘竞价日 (如 2026-11-03) 误杀为 mixed_or_unknown。"""
    total = 5000
    symbols = [_sym(i) for i in range(total)]
    rows = []
    daily_rows = []
    for i, s in enumerate(symbols):
        ratio = 0.5 if i < 10 else 0.985
        rows.extend(_minute_rows(
            DAY, s, open_=10.0, high=10.5, low=9.8, close=10.1,
            amount=1_000_000.0 * ratio,
        ))
        daily_rows.append({
            "symbol": s, "open": 10.0, "high": 10.9, "low": 9.6,
            "close": 10.3, "amount": 1_000_000.0,
        })
    result = minute_caliber.audit_minute_day_vs_daily(
        _minute_frame(rows), _daily_frame(daily_rows), DAY,
    )
    assert result["classification"] == "raw_missing_close_auction"
    assert result["physical_containment"] == total - 10
    assert result["unknown_anchored"] == 10
    assert result["unknown_ratio"] == pytest.approx(10 / total)
    assert result["amount_ratio_median"] == pytest.approx(0.985, abs=1e-6)


# ---------------------------------------------------------------- 收口: 阈值校验与零匹配防护

@pytest.mark.parametrize("bad_kwargs", [
    {"max_missing_daily_ratio": float("nan")},
    {"max_missing_daily_ratio": float("inf")},
    {"max_missing_daily_ratio": -0.1},
    {"max_missing_daily_ratio": 1.0001},
    {"max_unknown_ratio": float("nan")},
    {"max_unknown_ratio": float("inf")},
    {"max_unknown_ratio": -0.1},
    {"max_unknown_ratio": 1.0},
    {"max_unknown_ratio": 1.0001},
])
def test_invalid_ratio_thresholds_raise_value_error(bad_kwargs):
    symbols = [_sym(i) for i in range(5)]
    rows = [r for s in symbols for r in _minute_rows(DAY, s)]
    daily = _daily_frame([{"symbol": s} for s in symbols])
    with pytest.raises(ValueError):
        minute_caliber.audit_minute_day_vs_daily(
            _minute_frame(rows), daily, DAY, **bad_kwargs,
        )


def test_ratio_threshold_boundaries_accepted():
    """max_missing_daily_ratio 上界 1.0 合法; max_unknown_ratio 严格 < 1.0。"""
    symbols = [_sym(i) for i in range(5)]
    rows = [r for s in symbols for r in _minute_rows(DAY, s)]
    daily = _daily_frame([{"symbol": s} for s in symbols])
    result = minute_caliber.audit_minute_day_vs_daily(
        _minute_frame(rows), daily, DAY,
        max_missing_daily_ratio=1.0, max_unknown_ratio=0.999,
    )
    assert result["classification"] == "raw"


def test_all_garbage_day_never_classified_raw():
    """100% 垃圾分区在 max_unknown_ratio 逼近 1 时仍不能判 raw; 传 1.0 直接 ValueError。"""
    symbols = [_sym(i) for i in range(100)]
    rows = [
        r for s in symbols
        for r in _minute_rows(DAY, s, close=12.0, high=12.5)
    ]
    daily = _daily_frame([{"symbol": s} for s in symbols])
    result = minute_caliber.audit_minute_day_vs_daily(
        _minute_frame(rows), daily, DAY, max_unknown_ratio=0.999,
    )
    assert result["classification"] == "mixed_or_unknown"
    assert result["raw_family"] == 0
    assert result["matched_qfq"] == 0
    with pytest.raises(ValueError):
        minute_caliber.audit_minute_day_vs_daily(
            _minute_frame(rows), daily, DAY, max_unknown_ratio=1.0,
        )
