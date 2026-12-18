"""回归 (P1-2): 日K批量分块失败/成片零行不得静默报成功, 少量停牌零行不得误报。

线上 2026-12-17 15:35 上游 22 次 503 导致 770/5931 只入库 0 行, 管道仍报
completed, kline_daily/date=2026-12-16 仅 5,159 行(12-15 为 5,501), 缺 342
只活跃股。修复后:
  - 单分块遇到上游 503 等瞬时异常会有限重试; 重试耗尽必须计入失败并上报
    (failed_out / failed_chunks_out), 不再只打 WARNING;
  - 管道侧传入 zero_row_out / 失败分块计数, 出现分块失败或零行比例异常时
    记入 stage_errors 并抛 PipelineStageError, 不再静默 completed;
  - 正常停牌几十只(20/5500)且无失败分块时不得误报失败。
"""
from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import polars as pl
import pytest

from app.jobs import daily_pipeline
from app.market_time import CN_TZ
from app.services import data_integrity, kline_sync, preferences, shares_backfill
from app.tickflow.capabilities import Cap
from app.tickflow.repository import DataStore, KlineRepository

TODAY = date(2026, 12, 17)


class _HTTPStatusError(Exception):
    """模拟 tickflow APIError: 带 status_code 的 5xx/429。"""

    def __init__(self, status_code: int, message: str = "error") -> None:
        super().__init__(message)
        self.status_code = status_code


def _raw_klines(symbols: list[str], day: date) -> dict:
    ts = int(datetime(day.year, day.month, day.day, 15, 0, tzinfo=CN_TZ).timestamp() * 1000)
    return {
        sym: {
            "timestamp": [ts],
            "open": [10.0],
            "high": [10.5],
            "low": [9.5],
            "close": [10.2],
            "volume": [1000.0],
            "amount": [10200.0],
        }
        for sym in symbols
    }


def _fake_client(batch_fn):
    return SimpleNamespace(klines=SimpleNamespace(batch=batch_fn))


# ── sync_daily_batch 分块重试与失败上报 ──────────────────────────────────


def test_sync_daily_batch_retries_transient_chunk_then_succeeds(monkeypatch) -> None:
    calls: list[list[str]] = []
    state = {"failed_once": False}

    def fake_batch(symbols, **kwargs):
        calls.append(list(symbols))
        if not state["failed_once"]:
            state["failed_once"] = True
            raise _HTTPStatusError(503, "503 Service Unavailable")
        return _raw_klines(symbols, TODAY)

    monkeypatch.setattr(kline_sync, "get_client", lambda: _fake_client(fake_batch))
    monkeypatch.setattr(kline_sync, "_DAILY_CHUNK_RETRY_BACKOFF_S", 0.0)
    failed: list[str] = []
    failed_chunks: list[int] = []

    df = kline_sync.sync_daily_batch(
        ["600000.SH"],
        batch_size=1,
        rpm=0,
        start_time=datetime(2026, 12, 16),
        end_time=datetime(2026, 12, 17, 23, 59, 59),
        failed_out=failed,
        failed_chunks_out=failed_chunks,
    )

    assert len(calls) == 2  # 首次 503 → 重试一次成功
    assert failed == []
    assert failed_chunks == []
    assert df.height == 1


def test_sync_daily_batch_exhausted_503_counts_failed_chunk(monkeypatch) -> None:
    attempts: list[list[str]] = []

    def fake_batch(symbols, **kwargs):
        attempts.append(list(symbols))
        raise _HTTPStatusError(503, "503 Service Unavailable")

    monkeypatch.setattr(kline_sync, "get_client", lambda: _fake_client(fake_batch))
    monkeypatch.setattr(kline_sync, "_DAILY_CHUNK_RETRY_BACKOFF_S", 0.0)
    failed: list[str] = []
    failed_chunks: list[int] = []

    df = kline_sync.sync_daily_batch(
        ["600000.SH"],
        batch_size=1,
        rpm=0,
        start_time=datetime(2026, 12, 16),
        end_time=datetime(2026, 12, 17, 23, 59, 59),
        failed_out=failed,
        failed_chunks_out=failed_chunks,
    )

    assert df.is_empty()
    assert len(attempts) == 3  # 1 次 + 2 次重试后仍失败
    assert failed == ["600000.SH"]
    assert failed_chunks == [1]


def test_sync_daily_batch_timeout_is_not_retried(monkeypatch) -> None:
    """SDK 调用挂死超时已耗守护 deadline, 不再叠加分块重试(直接记失败)。"""
    attempts: list[list[str]] = []

    def fake_batch(symbols, **kwargs):
        attempts.append(list(symbols))
        raise kline_sync.SDKCallTimeoutError("hung")

    monkeypatch.setattr(kline_sync, "get_client", lambda: _fake_client(fake_batch))
    monkeypatch.setattr(kline_sync, "_DAILY_CHUNK_RETRY_BACKOFF_S", 0.0)
    failed: list[str] = []
    failed_chunks: list[int] = []

    df = kline_sync.sync_daily_batch(
        ["600000.SH"], count=5, batch_size=1, rpm=0,
        failed_out=failed, failed_chunks_out=failed_chunks,
    )

    assert df.is_empty()
    assert len(attempts) == 1
    assert failed == ["600000.SH"]
    assert failed_chunks == [1]


def test_sync_daily_batch_retry_respects_rate_limit(monkeypatch) -> None:
    """P2-5: 重试前同样经过 sleep_between_batches 限速 (以 >0 序号等待槽位)。"""
    pacing: list[tuple[int, int | None]] = []
    attempts: list[list[str]] = []
    state = {"failed": False}

    def fake_batch(symbols, **kwargs):
        attempts.append(list(symbols))
        if not state["failed"]:
            state["failed"] = True
            raise _HTTPStatusError(503, "503 Service Unavailable")
        return _raw_klines(symbols, TODAY)

    monkeypatch.setattr(kline_sync, "get_client", lambda: _fake_client(fake_batch))
    monkeypatch.setattr(kline_sync, "_DAILY_CHUNK_RETRY_BACKOFF_S", 0.0)
    monkeypatch.setattr(
        kline_sync, "sleep_between_batches",
        lambda index, rpm, **kwargs: pacing.append((index, rpm)),
    )

    df = kline_sync.sync_daily_batch(
        ["600000.SH"], batch_size=1, rpm=60,
        start_time=datetime(2026, 12, 16),
        end_time=datetime(2026, 12, 17, 23, 59, 59),
    )

    assert df.height == 1
    assert len(attempts) == 2
    assert len(pacing) == 2  # 初次调用 + 重试前各一次
    assert [rpm for _index, rpm in pacing] == [60, 60]
    assert pacing[0][0] == 0
    assert pacing[1][0] > 0


class _CancelHeartbeat(BaseException):
    """模拟 JobCancelledError (BaseException, 不被分块异常隔离吞掉)。"""


def test_sync_daily_batch_heartbeat_between_retries_honors_cancel(monkeypatch) -> None:
    """P2-5: 重试间隙触发心跳/取消检查, 取消后不再发下一次请求。"""
    attempts: list[list[str]] = []
    heartbeats: list[tuple[int, int]] = []

    def fake_batch(symbols, **kwargs):
        attempts.append(list(symbols))
        raise _HTTPStatusError(503, "503 Service Unavailable")

    def on_done(cur: int, tot: int) -> None:
        heartbeats.append((cur, tot))
        raise _CancelHeartbeat()

    monkeypatch.setattr(kline_sync, "get_client", lambda: _fake_client(fake_batch))
    monkeypatch.setattr(kline_sync, "_DAILY_CHUNK_RETRY_BACKOFF_S", 0.0)
    monkeypatch.setattr(kline_sync, "sleep_between_batches", lambda *a, **k: None)

    with pytest.raises(_CancelHeartbeat):
        kline_sync.sync_daily_batch(
            ["600000.SH"], batch_size=1, rpm=0,
            start_time=datetime(2026, 12, 16),
            end_time=datetime(2026, 12, 17, 23, 59, 59),
            on_chunk_done=on_done,
        )

    assert len(attempts) == 1
    assert heartbeats == [(0, 1)]


@pytest.mark.parametrize(
    "exc",
    [
        _HTTPStatusError(400, "400 Bad Request"),
        _HTTPStatusError(403, "403 Forbidden"),
        RuntimeError("HTTP 403 Forbidden"),
        RuntimeError("400 Bad Request"),
    ],
)
def test_is_retryable_daily_error_rejects_4xx(exc) -> None:
    """P3-6: HTTP 4xx (非 408/429) 无论状态码在属性还是消息中都不重试。"""
    assert kline_sync._is_retryable_daily_error(exc) is False


def test_is_retryable_daily_error_accepts_network_error_without_status() -> None:
    """P3-6: 未带 HTTP 状态码的网络类异常仍可重试。"""
    assert kline_sync._is_retryable_daily_error(ConnectionError("connection reset")) is True


def test_is_retryable_daily_error_reads_response_status_code() -> None:
    class _ResponseError(Exception):
        response = SimpleNamespace(status_code=403)

    assert kline_sync._is_retryable_daily_error(_ResponseError("forbidden")) is False


@pytest.mark.parametrize("message", ["HTTP 403 Forbidden", "400 Bad Request"])
def test_sync_daily_batch_4xx_not_retried(monkeypatch, message) -> None:
    """P3-6: 403/400 不重试 (仅 1 次请求即计入失败分块)。"""
    attempts: list[list[str]] = []

    def fake_batch(symbols, **kwargs):
        attempts.append(list(symbols))
        raise RuntimeError(message)

    monkeypatch.setattr(kline_sync, "get_client", lambda: _fake_client(fake_batch))
    monkeypatch.setattr(kline_sync, "_DAILY_CHUNK_RETRY_BACKOFF_S", 0.0)
    failed_chunks: list[int] = []

    df = kline_sync.sync_daily_batch(
        ["600000.SH"], batch_size=1, rpm=0,
        start_time=datetime(2026, 12, 16),
        end_time=datetime(2026, 12, 17, 23, 59, 59),
        failed_chunks_out=failed_chunks,
    )

    assert df.is_empty()
    assert len(attempts) == 1
    assert failed_chunks == [1]


def test_sync_daily_batch_retries_network_error_without_status(monkeypatch) -> None:
    """P3-6: 无 status_code 的网络异常重试一次后成功。"""
    attempts: list[list[str]] = []
    state = {"failed": False}

    def fake_batch(symbols, **kwargs):
        attempts.append(list(symbols))
        if not state["failed"]:
            state["failed"] = True
            raise ConnectionError("connection reset by peer")
        return _raw_klines(symbols, TODAY)

    monkeypatch.setattr(kline_sync, "get_client", lambda: _fake_client(fake_batch))
    monkeypatch.setattr(kline_sync, "_DAILY_CHUNK_RETRY_BACKOFF_S", 0.0)
    monkeypatch.setattr(kline_sync, "sleep_between_batches", lambda *a, **k: None)

    df = kline_sync.sync_daily_batch(
        ["600000.SH"], batch_size=1, rpm=0,
        start_time=datetime(2026, 12, 16),
        end_time=datetime(2026, 12, 17, 23, 59, 59),
    )

    assert len(attempts) == 2
    assert df.height == 1


def test_sync_and_persist_reports_failed_chunk_separately_from_zero_rows(
    monkeypatch, tmp_path
) -> None:
    def fake_sync(symbols, **kwargs):
        kwargs["failed_out"].extend(["600000.SH"])
        kwargs["failed_chunks_out"].append(1)
        return pl.DataFrame()

    monkeypatch.setattr(kline_sync, "sync_daily_batch", fake_sync)
    monkeypatch.setattr(kline_sync.preferences, "get_daily_data_provider", lambda: "tickflow")
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    capset = SimpleNamespace(has=lambda _cap: True, limits=lambda _cap: None)
    zero: list[str] = []
    failed: list[str] = []
    failed_chunks: list[int] = []

    written = kline_sync.sync_and_persist_daily_batch(
        ["600000.SH", "000001.SZ"], repo, capset,
        start_date=datetime(2026, 12, 15),
        end_date=datetime(2026, 12, 17, 23, 59, 59),
        zero_row_out=zero,
        failed_out=failed,
        failed_chunks_out=failed_chunks,
    )

    assert written == 0
    assert failed == ["600000.SH"]
    assert failed_chunks == [1]
    # 失败分块标的不混入 zero_row_out; 未失败且 0 行的才计入零行
    assert zero == ["000001.SZ"]


# ── 管道侧健康门槛 (端到端, 仅假上游客户端) ────────────────────────────────


def _run_pipeline(
    monkeypatch, tmp_path, *, universe, batch_fn, limit_batch=1,
    pull_a_share=True, override_start_date=None,
) -> dict:
    monkeypatch.setattr(kline_sync, "get_client", lambda: _fake_client(batch_fn))
    monkeypatch.setattr(kline_sync, "_DAILY_CHUNK_RETRY_BACKOFF_S", 0.0)
    monkeypatch.setattr(preferences, "load", lambda: {
        "pipeline_pull_a_share": pull_a_share,
        "pipeline_pull_index": False,
        "pipeline_pull_etf": False,
        "pipeline_regime_enabled": False,
        "minute_sync_enabled": False,
        "adj_factor_provider": "tickflow",
        "daily_data_provider": "tickflow",
    })
    monkeypatch.setattr(daily_pipeline, "cn_today", lambda: TODAY)
    monkeypatch.setattr(
        daily_pipeline, "cn_now",
        lambda: datetime(2026, 12, 17, 15, 35, tzinfo=CN_TZ),
    )
    monkeypatch.setattr(daily_pipeline.instrument_sync, "sync_instruments", lambda *_a, **_k: 0)
    monkeypatch.setattr(daily_pipeline, "_resolve_universe", lambda *_a, **_k: list(universe))
    monkeypatch.setattr(data_integrity, "scan_recent_integrity", lambda *_a, **_k: [])
    monkeypatch.setattr(daily_pipeline, "invalidate_data_cache", lambda *_a, **_k: None)
    monkeypatch.setattr(shares_backfill, "warn_lagging_listed_shares", lambda *_a, **_k: [])
    monkeypatch.setattr(daily_pipeline, "run_pipeline", lambda **_k: 0)
    monkeypatch.setattr(daily_pipeline, "_refresh_single_view", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_views", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_candle_patterns", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_chip", lambda *_a, **_k: {"date": None, "rows": 0})
    monkeypatch.setattr(daily_pipeline, "warn_if_enriched_too_thin", lambda *_a, **_k: 0)

    repo = KlineRepository(DataStore(tmp_path))
    capset = SimpleNamespace(
        has=lambda cap: cap == Cap.KLINE_DAILY_BATCH,
        limits=lambda _cap: SimpleNamespace(batch=limit_batch, rpm=None),
    )
    return daily_pipeline.run_now(repo, capset, override_start_date=override_start_date)


def test_pipeline_chunk_503_exhausted_not_silent_success(monkeypatch, tmp_path) -> None:
    bad, good = "600000.SH", "600001.SZ"
    attempts: list[list[str]] = []

    def fake_batch(symbols, **kwargs):
        attempts.append(list(symbols))
        if bad in symbols:
            raise _HTTPStatusError(503, "503 Service Unavailable")
        return _raw_klines(symbols, TODAY)

    with pytest.raises(daily_pipeline.PipelineStageError) as exc_info:
        _run_pipeline(
            monkeypatch, tmp_path, universe=[bad, good], batch_fn=fake_batch, limit_batch=1,
        )

    joined = "; ".join(exc_info.value.errors)
    assert "日K批量同步不完整" in joined
    assert "分块" in joined
    # 失败分块经过重试后才计入失败
    assert len([c for c in attempts if bad in c]) == 3
    # 未失败分块的数据仍落盘
    part = tmp_path / "kline_daily" / f"date={TODAY.isoformat()}"
    assert part.exists()
    assert good in pl.read_parquet(part / "*.parquet")["symbol"].to_list()


def test_pipeline_mass_zero_rows_not_silent_success(monkeypatch, tmp_path) -> None:
    """上游 200 空 payload 造成成片 0 行 (无异常/无失败分块) 也须按阈值拦截。"""
    universe = [f"{600000 + i:06d}.SH" for i in range(400)]

    def fake_batch(symbols, **kwargs):
        if symbols and symbols[0] == universe[0]:
            return _raw_klines(symbols, TODAY)
        return {}

    with pytest.raises(daily_pipeline.PipelineStageError) as exc_info:
        _run_pipeline(
            monkeypatch, tmp_path, universe=universe, batch_fn=fake_batch, limit_batch=100,
        )

    joined = "; ".join(exc_info.value.errors)
    assert "日K批量同步不完整" in joined
    assert "入库 0 行" in joined


def test_pipeline_few_halted_zero_rows_not_flagged(monkeypatch, tmp_path) -> None:
    """正常停牌 20/5500 只零行且无失败分块 → 不误报管道失败。"""
    universe = [f"{600000 + i:06d}.SH" for i in range(5500)]
    halted = set(universe[:20])

    def fake_batch(symbols, **kwargs):
        return _raw_klines([s for s in symbols if s not in halted], TODAY)

    result = _run_pipeline(
        monkeypatch, tmp_path, universe=universe, batch_fn=fake_batch, limit_batch=500,
    )

    assert result["stage_errors"] == []
    assert result["universe_size"] == 5500


def test_pipeline_override_batch_failure_checked_even_if_pull_disabled(
    monkeypatch, tmp_path
) -> None:
    """手动数据修正 (override) 即使关闭 A 股拉取开关也会强制拉取, 失败同样不得静默。"""
    def fake_batch(symbols, **kwargs):
        raise _HTTPStatusError(503, "503 Service Unavailable")

    with pytest.raises(daily_pipeline.PipelineStageError) as exc_info:
        _run_pipeline(
            monkeypatch, tmp_path, universe=["600000.SH"], batch_fn=fake_batch,
            limit_batch=1, pull_a_share=False, override_start_date=TODAY,
        )

    assert "日K批量同步不完整" in "; ".join(exc_info.value.errors)


# ── P2-1: 无交易日/未实际写入不得误报 PipelineStageError ──────────────────


def test_health_error_zero_ratio_4_9_percent_allowed() -> None:
    """P3-10 边界: 零行 49/1000 = 4.9% 未过 5% 门槛 → 不报。"""
    assert daily_pipeline._daily_batch_health_error(
        total=1000, zero_rows=49, failed_chunks=0, failed_symbols=0, written_daily=1000,
    ) is None


def test_health_error_zero_ratio_5_1_percent_flagged() -> None:
    """P3-10 边界: 零行 51/1000 = 5.1% 且 ≥20 只 → 报异常。"""
    err = daily_pipeline._daily_batch_health_error(
        total=1000, zero_rows=51, failed_chunks=0, failed_symbols=0, written_daily=1000,
    )
    assert err is not None
    assert "入库 0 行" in err


def test_health_error_no_writes_and_no_failed_chunks_not_flagged() -> None:
    """P2-1: 本轮未写入任何行 (节假日/窗口无交易日) 且无失败分块 → 不误报。"""
    assert daily_pipeline._daily_batch_health_error(
        total=5500, zero_rows=5500, failed_chunks=0, failed_symbols=0, written_daily=0,
    ) is None


def test_health_error_failed_chunk_still_flagged_even_without_writes() -> None:
    """P2-1: 存在失败分块时仍直接报错 (written_daily 前置条件只约束零行门禁)。"""
    err = daily_pipeline._daily_batch_health_error(
        total=5500, zero_rows=5500, failed_chunks=1, failed_symbols=100, written_daily=0,
    )
    assert err is not None
    assert "分块" in err


def test_pipeline_holiday_zero_rows_no_writes_not_flagged(monkeypatch, tmp_path) -> None:
    """P2-1: 节假日 override 全 0 行、未实际写入且无失败分块 → 不抛 PipelineStageError。"""
    universe = [f"{600000 + i:06d}.SH" for i in range(400)]

    def fake_batch(symbols, **kwargs):
        return {}

    result = _run_pipeline(
        monkeypatch, tmp_path, universe=universe, batch_fn=fake_batch,
        limit_batch=100, override_start_date=TODAY,
    )
    assert result["stage_errors"] == []


# ── 指数/ETF 日K分块失败同样可见 ─────────────────────────────────────────


def test_index_daily_chunk_failure_recorded_and_progress_advances(
    monkeypatch, tmp_path
) -> None:
    from app.services import index_sync

    monkeypatch.setattr(index_sync.preferences, "get_index_daily_batch_size", lambda: 1)
    monkeypatch.setattr(index_sync, "sleep_between_batches", lambda *_a, **_k: None)

    def fake_sync(symbols, **kwargs):
        kwargs["failed_out"].extend(list(symbols))
        return pl.DataFrame()

    monkeypatch.setattr(index_sync.kline_sync, "sync_daily_batch", fake_sync)
    beats: list[tuple[int, int]] = []
    failed_chunks: list[int] = []

    written = index_sync.sync_and_persist_index_daily(
        SimpleNamespace(
            store=SimpleNamespace(data_dir=tmp_path),
            refresh_index_views=lambda: None,
        ),
        SimpleNamespace(has=lambda _cap: True, limits=lambda _cap: None),
        symbols_override=["000001.SH", "399001.SZ"],
        on_chunk_done=lambda cur, tot: beats.append((cur, tot)),
        failed_chunks_out=failed_chunks,
    )

    assert written == 0
    assert failed_chunks == [1, 2]
    assert beats == [(1, 2), (2, 2)]


def test_pipeline_index_chunk_failure_not_silent(monkeypatch, tmp_path) -> None:
    def fake_index(repo, capset, **kwargs):
        kwargs["failed_chunks_out"].append(1)
        return 0

    def fake_etf(repo, capset, **kwargs):
        return 0

    monkeypatch.setattr(preferences, "load", lambda: {
        "pipeline_pull_a_share": False,
        "pipeline_pull_index": True,
        "pipeline_pull_etf": True,
        "pipeline_regime_enabled": False,
        "minute_sync_enabled": False,
        "adj_factor_provider": "tickflow",
        "daily_data_provider": "tickflow",
    })
    monkeypatch.setattr(daily_pipeline, "cn_today", lambda: TODAY)
    monkeypatch.setattr(daily_pipeline, "invalidate_data_cache", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_pipeline, "run_pipeline", lambda **_k: 0)
    monkeypatch.setattr(daily_pipeline, "_refresh_single_view", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_views", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_candle_patterns", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_chip", lambda *_a, **_k: {"date": None, "rows": 0})
    monkeypatch.setattr(daily_pipeline, "warn_if_enriched_too_thin", lambda *_a, **_k: 0)
    monkeypatch.setattr(daily_pipeline.instrument_sync, "sync_instruments", lambda *_a, **_k: 0)
    monkeypatch.setattr(daily_pipeline, "_resolve_universe", lambda *_a, **_k: [])
    monkeypatch.setattr(data_integrity, "scan_recent_integrity", lambda *_a, **_k: [])
    monkeypatch.setattr(shares_backfill, "warn_lagging_listed_shares", lambda *_a, **_k: [])
    from app.services import index_sync

    monkeypatch.setattr(index_sync, "sync_index_instruments", lambda *_a, **_k: 0)
    monkeypatch.setattr(index_sync, "sync_etf_instruments", lambda *_a, **_k: 0)
    monkeypatch.setattr(index_sync, "sync_and_persist_index_daily", fake_index)
    monkeypatch.setattr(index_sync, "sync_and_persist_etf_daily", fake_etf)
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        latest_daily_date=lambda: None,
        get_etf_instruments=lambda: pl.DataFrame(),
        refresh_index_views=lambda: None,
    )
    capset = SimpleNamespace(
        has=lambda cap: cap == Cap.KLINE_DAILY_BATCH, limits=lambda _cap: None,
    )

    with pytest.raises(daily_pipeline.PipelineStageError) as exc_info:
        daily_pipeline.run_now(repo, capset)

    assert any("指数日K批量同步不完整" in e for e in exc_info.value.errors)
