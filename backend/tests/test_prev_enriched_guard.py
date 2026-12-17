"""盘中增量 enriched 的 prev_enriched 必须永远是 T-1 完成态, 不能被当天上一轮污染。

根因 (Phase 0 PR A Bug 1):
  `_flush_live_enriched` 每轮都从 `get_enriched_latest()` 取 prev_enriched, 而
  `flush_live_enriched_asset` 在每轮末尾把 `_enriched_cache` 更新为今天 → 当天第 2 轮起
  prev_enriched 变成"6 秒前的上一轮轮询", 均线/MACD/KDJ 交叉信号全部退化成亚分钟穿越。

口径:
  - `get_enriched_latest()` 对现有只读/API 调用方保持兼容 (仍返回最新日);
  - `get_prev_enriched(before_date)` 只返回严格 `< before_date` 的最近已完成交易日,
    并按 (asset_type, before_date) 缓存, 每 6 秒轮询不重读 Parquet;
  - `_flush_live_enriched` 无论当天第几轮都传 T-1 给 compute_enriched_today。
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone

import polars as pl

from app.indicators.pipeline import compute_indicators
from app.services.quote_service import QuoteService
from app.tickflow.repository import (
    _PREV_ENRICHED_REQUIRED_COLUMNS,
    DataStore,
    KlineRepository,
)

SYMBOL = "600001.SH"
TODAY = date(2026, 12, 10)  # 周四
CN_TZ = timezone(timedelta(hours=8))
QUOTE_TS = int(datetime(TODAY.year, TODAY.month, TODAY.day, 10, 30, tzinfo=CN_TZ).timestamp() * 1000)

PREV_REQUIRED = {
    "symbol", "date", "close", "ma5", "ma10", "ma20", "ma30", "ma60",
    "macd_dif", "macd_dea", "kdj_k", "kdj_d",
}


def _trading_days_ending_before(end: date, n: int = 80) -> list[date]:
    days: list[date] = []
    d = end - timedelta(days=1)
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    return sorted(days)


def _history_bars() -> pl.DataFrame:
    """80 个交易日 × 1 只, 收盘恒 10.0, 量恒 1000 (T-1 均线全部相等=10)。"""
    days = _trading_days_ending_before(TODAY)
    rows = [
        (SYMBOL, day, 10.0, 10.1, 9.9, 10.0, 1000.0, 10000.0)
        for day in days
    ]
    return pl.DataFrame(
        rows,
        schema=["symbol", "date", "open", "high", "low", "close", "volume", "amount"],
        orient="row",
    ).with_columns(
        pl.col("close").alias("raw_close"),
        pl.col("high").alias("raw_high"),
        pl.col("low").alias("raw_low"),
    ).sort(["symbol", "date"])


def _today_ohlcv(close: float) -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": [SYMBOL],
        "date": [TODAY],
        "open": [10.5],
        "high": [max(close, 10.6)],
        "low": [min(close, 10.4)],
        "close": [close],
        "volume": [1000.0],
        "amount": [close * 1000.0],
        "quote_ts": [QUOTE_TS],
    })


def _build_repo(tmp_path) -> KlineRepository:
    history = _history_bars()
    hist_ind = compute_indicators(history)
    repo = KlineRepository(DataStore(tmp_path))
    repo._instruments_cache = pl.DataFrame()
    repo._enriched_history_cache = hist_ind
    repo._enriched_history_start = hist_ind["date"].min()
    prev_day = history["date"].max()
    # 启动完成后的正常状态: 最新缓存 = T-1 完整 enriched (含指标)
    repo._enriched_cache = hist_ind.filter(pl.col("date") == prev_day)
    repo._enriched_cache_date = prev_day
    repo._build_live_agg(prev_day)
    repo._live_agg_check_date = TODAY
    assert repo.get_live_agg().height == 1
    return repo


def _enriched_frame(days: list[tuple[date, float]]) -> pl.DataFrame:
    """最小可用 prev_enriched 帧 (含 compute_enriched_today 需要的指标列)。"""
    rows = []
    for day, close in days:
        rows.append({
            "symbol": SYMBOL,
            "date": day,
            "open": close, "high": close, "low": close, "close": close,
            "volume": 1000.0, "amount": close * 1000.0,
            "ma5": close, "ma10": close, "ma20": close,
            "ma30": close, "ma60": close,
            "macd_dif": 0.0, "macd_dea": 0.0,
            "kdj_k": 50.0, "kdj_d": 50.0,
            "boll_upper": close, "boll_lower": close,
        })
    return pl.DataFrame(rows)


# ── 行为回归: 同一交易日连续 3 轮, prev_enriched 不被上一轮污染 ──────────────


def test_flush_live_enriched_three_rounds_keeps_prev_at_t_minus_1(tmp_path, monkeypatch):
    import app.services.quote_service as qs_module
    import app.tickflow.repository as repo_module
    from app.indicators import pipeline as pipeline_module

    monkeypatch.setattr(qs_module, "cn_today", lambda: TODAY)
    monkeypatch.setattr(repo_module, "cn_today", lambda: TODAY)
    monkeypatch.setattr(
        pipeline_module, "attach_deviation_columns_today",
        lambda df, *args, **kwargs: df,
    )

    repo = _build_repo(tmp_path)
    prev_day = _history_bars()["date"].max()
    qs = QuoteService()
    qs._repo = repo
    quote_extra = pl.DataFrame({"symbol": [SYMBOL], "prev_close": [10.0]})

    # 第 1 轮: 收盘 11.0, 上穿 MA5/MA20 (T-1 时均线相等=10)
    qs._flush_live_enriched(_today_ohlcv(11.0), quote_extra=quote_extra)
    r1 = repo.get_enriched_latest()[0].filter(pl.col("symbol") == SYMBOL).row(0, named=True)
    assert r1["signal_ma20_breakout"] is True
    assert r1["signal_ma5_breakout"] is True

    # 第 2 轮: 维持 11.1 在均线上方 —— prev 仍是 T-1(close=10) → 突破状态仍成立;
    # 若被第 1 轮(close=11)污染, _prev_close_enriched > _prev_ma20 → 变 False。
    qs._flush_live_enriched(_today_ohlcv(11.1), quote_extra=quote_extra)
    r2 = repo.get_enriched_latest()[0].filter(pl.col("symbol") == SYMBOL).row(0, named=True)
    assert r2["signal_ma20_breakout"] is True
    assert r2["signal_ma5_breakout"] is True

    # 第 3 轮: 回落到 9.0, 跌破均线 → 突破信号消失
    qs._flush_live_enriched(_today_ohlcv(9.0), quote_extra=quote_extra)
    r3 = repo.get_enriched_latest()[0].filter(pl.col("symbol") == SYMBOL).row(0, named=True)
    assert r3["signal_ma20_breakout"] is False

    # 全程基准日都是 T-1, 且缓存 key 命中 (不随轮询重读)
    prev_df, prev_date = repo.get_prev_enriched(TODAY)
    assert prev_date == prev_day
    assert prev_df["date"].unique().to_list() == [prev_day]
    assert repo._prev_enriched_cache[("stock", TODAY)][1] == prev_day


# ── repository 方法: 严格 < before_date / 缓存 / 跨日切换 / 覆盖今日缓存 ─────


def test_get_prev_enriched_strictly_before_today_ignores_today_cache(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    d1, d2, d3 = date(2026, 12, 8), date(2026, 12, 9), date(2026, 12, 10)
    frame = _enriched_frame([(d1, 9.0), (d2, 10.0), (d3, 11.0)])
    repo._enriched_history_cache = frame
    repo._enriched_history_start = d1
    # 模拟第 1 轮 flush 后 _enriched_cache 已经是今天
    repo._enriched_cache = frame.filter(pl.col("date") == d3)
    repo._enriched_cache_date = d3

    prev, prev_date = repo.get_prev_enriched(d3)
    assert prev_date == d2
    assert prev["date"].unique().to_list() == [d2]
    assert prev["close"].to_list() == [10.0]
    assert set(prev.columns) >= PREV_REQUIRED

    # 同 key 第二次命中缓存 (返回同一对象, 不重读/重过滤)
    prev2, prev_date2 = repo.get_prev_enriched(d3)
    assert prev2 is prev and prev_date2 == d2
    # 保持 get_enriched_latest() 旧语义不变: 仍返回今天缓存
    latest, latest_date = repo.get_enriched_latest()
    assert latest_date == d3 and latest["close"].to_list() == [11.0]


def test_get_prev_enriched_scans_history_cache_when_partitions_absent(tmp_path):
    """没有磁盘分区目录时, 内存历史缓存也要能给出 T-1 (不再是旧 bug 的 today)。"""
    repo = KlineRepository(DataStore(tmp_path))
    d1, d2, d3 = date(2026, 12, 8), date(2026, 12, 9), date(2026, 12, 10)
    repo._enriched_history_cache = _enriched_frame([(d1, 9.0), (d2, 10.0), (d3, 11.0)])

    prev, prev_date = repo.get_prev_enriched(d3)
    assert prev_date == d2
    assert prev["close"].to_list() == [10.0]


def test_get_prev_enriched_switches_baseline_across_days(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    d1, d2, d3 = date(2026, 12, 8), date(2026, 12, 9), date(2026, 12, 10)
    repo._enriched_history_cache = _enriched_frame([(d1, 9.0), (d2, 10.0), (d3, 11.0)])

    p1, pd1 = repo.get_prev_enriched(d3)
    assert pd1 == d2 and p1["close"].to_list() == [10.0]
    # 跨日: before_date=d3 的缓存不适用于 d4; 基准切到 d3
    d4 = date(2026, 12, 11)
    p2, pd2 = repo.get_prev_enriched(d4)
    assert pd2 == d3 and p2["close"].to_list() == [11.0]
    assert repo.get_enriched_latest(before_date=d4)[1] == d3


def test_get_prev_enriched_prefers_latest_disk_partition_before_today(tmp_path):
    """历史缓存落后时, 以磁盘最近 < today 的分区为准 (避免缓存旧日期固化一天)。"""
    repo = KlineRepository(DataStore(tmp_path))
    d1, d2, d3 = date(2026, 12, 8), date(2026, 12, 9), date(2026, 12, 10)
    repo._enriched_history_cache = _enriched_frame([(d1, 9.0)])  # 明显落后
    part = tmp_path / "kline_daily_enriched" / f"date={d2.isoformat()}" / "part.parquet"
    part.parent.mkdir(parents=True)
    _enriched_frame([(d2, 10.0)]).write_parquet(part)
    # 今天分区也在, 但不得被选为 prev
    today_part = tmp_path / "kline_daily_enriched" / f"date={d3.isoformat()}" / "part.parquet"
    today_part.parent.mkdir(parents=True)
    _enriched_frame([(d3, 11.0)]).write_parquet(today_part)

    prev, prev_date = repo.get_prev_enriched(d3)
    assert prev_date == d2
    assert prev["close"].to_list() == [10.0]


def test_clear_cache_invalidates_prev_enriched_cache(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    d1, d2 = date(2026, 12, 9), date(2026, 12, 10)
    repo._enriched_history_cache = _enriched_frame([(d1, 10.0)])
    repo.get_prev_enriched(d2)
    assert ("stock", d2) in repo._prev_enriched_cache
    repo.clear_cache()
    assert repo._prev_enriched_cache == {}


def test_get_prev_enriched_warming_guard_skips_heavy_load(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    d1, d2 = date(2026, 12, 9), date(2026, 12, 10)
    part = tmp_path / "kline_daily_enriched" / f"date={d1.isoformat()}" / "part.parquet"
    part.parent.mkdir(parents=True)
    _enriched_frame([(d1, 10.0)]).write_parquet(part)
    calls: list[tuple] = []
    repo._load_enriched_for_date = lambda *a, **k: calls.append(a) or pl.DataFrame()  # type: ignore[method-assign]
    repo._enriched_warming = True

    df, prev_date = repo.get_prev_enriched(d2)
    assert df.is_empty() and prev_date is None
    assert calls == []  # 预热中不把 150 日重算拉进轮询线程
    assert ("stock", d2) not in repo._prev_enriched_cache


def test_get_prev_enriched_empty_result_not_cached_and_recovers(tmp_path, monkeypatch):
    """空结果不得写入 prev 缓存锁死全天: 分区就绪后下一次轮询应能恢复。"""
    repo = KlineRepository(DataStore(tmp_path))
    d1, d2 = date(2026, 12, 9), date(2026, 12, 10)
    repo._enriched_history_cache = _enriched_frame([(d1, 10.0)])
    calls = {"n": 0}
    responses = [pl.DataFrame(), _enriched_frame([(d1, 10.0)])]

    def _load(asset_type, target_date):
        calls["n"] += 1
        return responses.pop(0)

    monkeypatch.setattr(repo, "_load_enriched_for_date", _load)
    p1, pd1 = repo.get_prev_enriched(d2)
    assert p1.is_empty() and pd1 == d1
    assert ("stock", d2) not in repo._prev_enriched_cache  # 空结果不缓存

    # 分区就绪: 下一次轮询重试成功并缓存非空结果
    p2, pd2 = repo.get_prev_enriched(d2)
    assert not p2.is_empty() and pd2 == d1
    assert calls["n"] == 2
    assert ("stock", d2) in repo._prev_enriched_cache
    # 成功结果命中缓存, 不重复加载
    p3, pd3 = repo.get_prev_enriched(d2)
    assert p3 is p2 and pd3 == d1
    assert calls["n"] == 2


def test_prev_enriched_required_columns_exclude_unused_boll():
    required = set(_PREV_ENRICHED_REQUIRED_COLUMNS)
    assert "boll_upper" not in required
    assert "boll_lower" not in required
    assert {"symbol", "date", "close", "ma5", "ma20", "ma60",
            "macd_dif", "macd_dea", "kdj_k", "kdj_d"} <= required


def _write_narrow_enriched_partition(tmp_path, day: date, close: float = 10.0) -> None:
    """写 14 列窄表分区 (无指标列), 模拟磁盘 enriched 落盘格式。"""
    narrow = _enriched_frame([(day, close)]).select([
        "symbol", "date", "open", "high", "low", "close", "volume", "amount",
    ])
    part = tmp_path / "kline_daily_enriched" / f"date={day.isoformat()}" / "part.parquet"
    part.parent.mkdir(parents=True, exist_ok=True)
    narrow.write_parquet(part)


def test_get_prev_enriched_skips_150d_recompute_without_history_cache(tmp_path, monkeypatch):
    """降级态 (历史缓存缺失/不含 target_date) 不在轮询线程同步重算 150 日。"""
    import app.indicators.pipeline as pipeline_module

    d1, d2 = date(2026, 12, 9), date(2026, 12, 10)
    _write_narrow_enriched_partition(tmp_path, d1)

    for history in (None, _enriched_frame([(date(2026, 12, 1), 10.0)])):
        repo = KlineRepository(DataStore(tmp_path))
        repo._enriched_history_cache = history
        calls: list = []
        orig = pipeline_module.compute_indicators

        def _spy(df, *args, _calls=calls, _orig=orig, **kwargs):
            _calls.append(1)
            return _orig(df, *args, **kwargs)

        monkeypatch.setattr(pipeline_module, "compute_indicators", _spy)
        df, prev_date = repo.get_prev_enriched(d2)
        assert df.is_empty()
        assert prev_date == d1
        assert calls == []  # 未触发 150 日全市场重算
        assert ("stock", d2) not in repo._prev_enriched_cache
        monkeypatch.setattr(pipeline_module, "compute_indicators", orig)


def test_get_prev_enriched_recompute_uses_needed_columns(tmp_path, monkeypatch):
    """历史缓存覆盖 target_date 但缺指标列时, 重算只请求所需指标列。"""
    import app.indicators.pipeline as pipeline_module

    d1, d2 = date(2026, 12, 9), date(2026, 12, 10)
    _write_narrow_enriched_partition(tmp_path, d1)
    repo = KlineRepository(DataStore(tmp_path))
    repo._enriched_history_cache = _enriched_frame([(d1, 10.0)]).select([
        "symbol", "date", "open", "high", "low", "close", "volume", "amount",
    ])
    orig = pipeline_module.compute_indicators
    seen_needed: list = []

    def _spy(df, needed=None, *args, **kwargs):
        seen_needed.append(needed)
        return orig(df, *args, needed=needed, **kwargs)

    monkeypatch.setattr(pipeline_module, "compute_indicators", _spy)
    df, prev_date = repo.get_prev_enriched(d2)
    assert prev_date == d1
    assert not df.is_empty()
    assert seen_needed == [set(_PREV_ENRICHED_REQUIRED_COLUMNS)]


def test_refresh_enriched_impl_invalidates_prev_cache_on_exit(tmp_path, monkeypatch):
    """刷新窗口内写入的 prev 基准缓存必须在 _refresh_enriched_impl 结束时失效。"""
    repo = KlineRepository(DataStore(tmp_path))
    d2, d3 = date(2026, 12, 9), date(2026, 12, 10)
    stale = (_enriched_frame([(d2, 10.0)]), d2)

    def _racing_latest():
        # 模拟刷新进行中并发轮询把旧基准写进缓存 (开始时的失效已跑过)
        repo._prev_enriched_cache[("stock", d3)] = stale
        return d3  # 该日分区不存在 → target_parquet 缺失提前 return

    monkeypatch.setattr(repo, "_latest_enriched_date_duckdb", _racing_latest)
    repo._refresh_enriched_impl()
    assert repo._prev_enriched_cache == {}


def test_flush_live_enriched_falls_back_when_prev_baseline_mismatches_live_agg(
    tmp_path, monkeypatch, caplog,
):
    """T-1 缺失退到 T-2 导致 prev_date 与 live_agg 基准不一致 → WARNING + 全量回退。"""
    import app.services.quote_service as qs_module
    import app.tickflow.repository as repo_module
    from app.indicators import pipeline as pipeline_module

    monkeypatch.setattr(qs_module, "cn_today", lambda: TODAY)
    monkeypatch.setattr(repo_module, "cn_today", lambda: TODAY)
    monkeypatch.setattr(
        pipeline_module, "attach_deviation_columns_today",
        lambda df, *args, **kwargs: df,
    )

    repo = _build_repo(tmp_path)
    prev_day = _history_bars()["date"].max()
    t_minus_2 = sorted(_trading_days_ending_before(TODAY), reverse=True)[1]
    assert repo._live_agg_cache_date == prev_day
    # 模拟 T-1 分区缺失: prev 只能退到 T-2, 与 live_agg 的 T-1 基准不一致
    repo._enriched_history_cache = repo._enriched_history_cache.filter(
        pl.col("date") < prev_day
    )
    repo._enriched_cache = None
    repo._enriched_cache_date = None
    prev_df, prev_date = repo.get_prev_enriched(TODAY)
    assert prev_date == t_minus_2 and not prev_df.is_empty()

    bars = _history_bars()
    cols = ["symbol", "date", "open", "high", "low", "close", "volume", "amount"]
    for part in bars.select(cols).partition_by("date"):
        day = part["date"][0]
        out = tmp_path / "kline_daily" / f"date={day.isoformat()}" / "part.parquet"
        out.parent.mkdir(parents=True, exist_ok=True)
        part.write_parquet(out)

    full_calls: list[int] = []
    orig_compute_enriched = pipeline_module.compute_enriched

    def _spy_compute_enriched(*args, **kwargs):
        full_calls.append(1)
        return orig_compute_enriched(*args, **kwargs)

    def _fail_incremental(*args, **kwargs):
        raise AssertionError("基准日不一致时不得走增量路径")

    monkeypatch.setattr(pipeline_module, "compute_enriched", _spy_compute_enriched)
    monkeypatch.setattr(pipeline_module, "compute_enriched_today", _fail_incremental)

    qs = QuoteService()
    qs._repo = repo
    quote_extra = pl.DataFrame({"symbol": [SYMBOL], "prev_close": [10.0]})
    with caplog.at_level(logging.WARNING, logger="app.services.quote_service"):
        qs._flush_live_enriched(_today_ohlcv(11.0), quote_extra=quote_extra)

    assert full_calls, "基准日不一致时必须回退全量计算"
    assert any("不一致" in r.getMessage() for r in caplog.records)
    latest, latest_date = repo.get_enriched_latest()
    assert latest_date == TODAY and not latest.is_empty()
