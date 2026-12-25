"""三市名单完整性校验、按市退避重试、自定义源拦截与 daily_pipeline 联动测试。"""
from __future__ import annotations

from collections import Counter
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import polars as pl
import pytest

from app.jobs import daily_pipeline
from app.services import instrument_sync, pipeline_jobs, preferences
from app.tickflow import client as tf_client

SYMBOLS = {
    "SH": ["600312.SH"],
    "SZ": ["000001.SZ", "300996.SZ"],
    "BJ": ["920001.BJ"],
}
ALL_SYMBOLS = [symbol for items in SYMBOLS.values() for symbol in items]


def _seed(data_dir: Path, symbols: list[str] | None = None) -> Path:
    target = data_dir / "instruments" / "instruments.parquet"
    target.parent.mkdir(parents=True, exist_ok=True)
    items = ALL_SYMBOLS if symbols is None else symbols
    pl.DataFrame([
        {
            "symbol": symbol,
            "name": "旧名称",
            "list_status": "L",
            "total_shares": 1e9,
            "float_shares": 5e8,
            "as_of": date(2026, 12, 23),
        }
        for symbol in items
    ]).write_parquet(target)
    return target


@pytest.fixture
def tickflow_markets(monkeypatch):
    calls: Counter[str] = Counter()
    replies: dict[str, list] = {ex: [] for ex in SYMBOLS}

    def fetch(ex: str, *, instrument_type: str):
        assert instrument_type == "stock"
        calls[ex] += 1
        if replies[ex]:
            reply = replies[ex].pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        return [{"symbol": symbol, "name": "新名称"} for symbol in SYMBOLS[ex]]

    client = SimpleNamespace(exchanges=SimpleNamespace(get_instruments=fetch))
    monkeypatch.setattr(preferences, "get_daily_data_provider", lambda: "tickflow")
    monkeypatch.setattr(instrument_sync, "get_client", lambda: client)
    monkeypatch.setattr(instrument_sync.tf_client, "current_mode", lambda: "none")
    monkeypatch.setattr(instrument_sync, "sleep", Mock())
    return replies, calls


def test_sync_instruments_happy_path_writes_all_markets(tmp_path: Path, tickflow_markets) -> None:
    _, calls = tickflow_markets
    target = _seed(tmp_path)

    count = instrument_sync.sync_instruments(tmp_path)
    assert count == len(ALL_SYMBOLS)
    assert calls == {"SH": 1, "SZ": 1, "BJ": 1}

    df = pl.read_parquet(target)
    assert df["symbol"].to_list() == ALL_SYMBOLS
    assert df["name"].to_list() == ["新名称"] * len(ALL_SYMBOLS)
    # 保留原表股本与 list_status 字段
    assert df["float_shares"].to_list() == [5e8] * len(ALL_SYMBOLS)
    assert df["list_status"].to_list() == ["L"] * len(ALL_SYMBOLS)


@pytest.mark.parametrize("market", list(SYMBOLS))
def test_only_retry_unavailable_market_and_recover(
    tmp_path: Path, tickflow_markets, market: str,
) -> None:
    replies, calls = tickflow_markets
    replies[market] = [TimeoutError("temporary"), []]
    target = _seed(tmp_path)

    assert instrument_sync.sync_instruments(tmp_path) == len(ALL_SYMBOLS)
    assert calls == {ex: 3 if ex == market else 1 for ex in SYMBOLS}
    assert [c.args[0] for c in instrument_sync.sleep.call_args_list] == [1, 2]
    assert pl.read_parquet(target)["name"].to_list() == ["新名称"] * len(ALL_SYMBOLS)


@pytest.mark.parametrize("market", list(SYMBOLS))
@pytest.mark.parametrize(
    "reply",
    [[], None, TimeoutError("https://secret-token@internal.invalid"), [{"symbol": None}]],
)
def test_single_market_failure_preserves_existing_table_and_redacts_secret(
    tmp_path: Path, tickflow_markets, market: str, reply, caplog,
) -> None:
    replies, calls = tickflow_markets
    replies[market] = [reply] * 3
    target = _seed(tmp_path)
    before = (target.read_bytes(), target.stat().st_mtime_ns)

    with pytest.raises(instrument_sync.InstrumentSyncError) as exc_info:
        instrument_sync.sync_instruments(tmp_path)

    err = exc_info.value
    assert err.can_reuse is True
    assert market in str(err)
    assert "已保留原名单" in str(err)
    assert "secret-token" not in str(err) + caplog.text
    assert calls == {ex: 3 if ex == market else 1 for ex in SYMBOLS}
    assert (target.read_bytes(), target.stat().st_mtime_ns) == before


def test_failure_without_existing_table_marks_can_reuse_false(
    tmp_path: Path, tickflow_markets,
) -> None:
    replies, _ = tickflow_markets
    replies["BJ"] = [[], [], []]

    with pytest.raises(instrument_sync.InstrumentSyncError) as exc_info:
        instrument_sync.sync_instruments(tmp_path)

    assert exc_info.value.can_reuse is False
    assert "本地暂无完整名单" in str(exc_info.value)
    assert not (tmp_path / "instruments" / "instruments.parquet").exists()


@pytest.mark.parametrize(
    "sz_items,expected_segment",
    [
        ([{"symbol": "000001.SZ"}], "30"),
        ([{"symbol": "300750.SZ"}], "00"),
    ],
)
def test_missing_sz_code_segment_rejected(
    tmp_path: Path, tickflow_markets, sz_items: list[dict], expected_segment: str,
) -> None:
    replies, _ = tickflow_markets
    replies["SZ"] = [sz_items] * 3
    target = _seed(tmp_path)
    before = target.read_bytes()

    with pytest.raises(instrument_sync.InstrumentSyncError, match=expected_segment) as exc_info:
        instrument_sync.sync_instruments(tmp_path)

    assert exc_info.value.can_reuse is True
    assert target.read_bytes() == before


@pytest.mark.parametrize(
    "bad_sh",
    [
        [{"symbol": "60000.SH"}],
        [{"symbol": "60000A.SH"}],
        [{"symbol": "000001.SZ"}],
        [{"symbol": "600000.SH"}, {"symbol": "600000.SH"}],
    ],
)
def test_invalid_or_duplicate_symbols_rejected(
    tmp_path: Path, tickflow_markets, bad_sh: list[dict],
) -> None:
    replies, _ = tickflow_markets
    replies["SH"] = [bad_sh] * 3
    _seed(tmp_path)

    with pytest.raises(instrument_sync.InstrumentSyncError) as exc_info:
        instrument_sync.sync_instruments(tmp_path)
    assert exc_info.value.can_reuse is True


def test_shrink_guard_blocks_abrupt_truncation_of_large_existing_table(
    tmp_path: Path, tickflow_markets,
) -> None:
    large = (
        [f"60{i:04d}.SH" for i in range(40)]
        + [f"00{i:04d}.SZ" for i in range(40)]
        + [f"30{i:04d}.SZ" for i in range(25)]
        + [f"92{i:04d}.BJ" for i in range(15)]
    )
    target = _seed(tmp_path, symbols=large)
    before = target.read_bytes()

    # 上游虽含三市及 00/30，但从 120 只骤降至 4 只（< 50%）→ 拦截保护旧表
    with pytest.raises(instrument_sync.InstrumentSyncError, match="异常骤降") as exc_info:
        instrument_sync.sync_instruments(tmp_path)

    assert exc_info.value.can_reuse is True
    assert target.read_bytes() == before


def test_custom_provider_failure_falls_back_to_tickflow_and_writes(
    tmp_path: Path, tickflow_markets, monkeypatch,
) -> None:
    _, calls = tickflow_markets
    target = _seed(tmp_path)
    custom_attempts = 0

    def failing_custom():
        nonlocal custom_attempts
        custom_attempts += 1
        # 模拟自定义源 3 次均缺北交所
        return [{"symbol": "600000.SH"}, {"symbol": "000001.SZ"}, {"symbol": "300750.SZ"}]

    monkeypatch.setattr(instrument_sync, "_custom_instrument_fetcher", lambda: failing_custom)

    count = instrument_sync.sync_instruments(tmp_path)
    assert custom_attempts == 3
    assert calls == {"SH": 1, "SZ": 1, "BJ": 1}
    assert count == len(ALL_SYMBOLS)
    df = pl.read_parquet(target)
    assert df["symbol"].to_list() == ALL_SYMBOLS
    assert df["name"].to_list() == ["新名称"] * len(ALL_SYMBOLS)


def test_custom_provider_and_tickflow_both_fail_refuses_overwrite(
    tmp_path: Path, tickflow_markets, monkeypatch,
) -> None:
    replies, calls = tickflow_markets
    replies["BJ"] = [[], [], []]
    target = _seed(tmp_path)
    before = target.read_bytes()
    custom_attempts = 0

    def partial_custom():
        nonlocal custom_attempts
        custom_attempts += 1
        return [{"symbol": "600000.SH"}, {"symbol": "000001.SZ"}, {"symbol": "300750.SZ"}]

    monkeypatch.setattr(instrument_sync, "_custom_instrument_fetcher", lambda: partial_custom)

    with pytest.raises(instrument_sync.InstrumentSyncError, match="回退 TickFlow 亦失败") as exc_info:
        instrument_sync.sync_instruments(tmp_path)

    assert custom_attempts == 3
    assert calls == {"SH": 1, "SZ": 1, "BJ": 3}
    assert exc_info.value.can_reuse is True
    assert target.read_bytes() == before


def test_reset_clients_closes_single_attempt_client(monkeypatch) -> None:
    fake = Mock()
    monkeypatch.setattr(tf_client, "_single_attempt_client", fake)
    tf_client.reset_clients()
    fake.close.assert_called_once()
    assert tf_client._single_attempt_client is None
    assert not hasattr(instrument_sync, "_can_reuse")


def test_daily_pipeline_blocks_when_instrument_sync_cannot_reuse(
    tmp_path: Path, monkeypatch,
) -> None:
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    capset = SimpleNamespace()
    monkeypatch.setattr(
        daily_pipeline.instrument_sync,
        "sync_instruments",
        Mock(side_effect=instrument_sync.InstrumentSyncError("缺少北交所（BJ）数据", can_reuse=False)),
    )
    resolve_called = Mock()
    monkeypatch.setattr(daily_pipeline, "_resolve_universe", resolve_called)

    with pytest.raises(instrument_sync.InstrumentSyncError) as exc_info:
        daily_pipeline.run_now(repo, capset)

    assert exc_info.value.can_reuse is False
    resolve_called.assert_not_called()


def test_daily_pipeline_run_tracked_preserves_all_stage_errors_and_redacts_secrets(
    tmp_path: Path, monkeypatch,
) -> None:
    store = pipeline_jobs.JobStore(store_dir=tmp_path / "jobs")
    monkeypatch.setattr(pipeline_jobs, "job_store", store)
    monkeypatch.setattr(pipeline_jobs, "try_acquire_run_slot", lambda _jid: True)
    monkeypatch.setattr(pipeline_jobs, "release_run_slot", lambda _jid: None)
    monkeypatch.setattr(pipeline_jobs, "run_with_capacity", lambda _jid, fn: fn())

    def failing_pipeline(on_progress=None):
        inst_msg = "股票名单同步失败，缺少北交所（BJ）数据。已保留原名单。"
        other_msg = "compute_regime: https://user:topsecret@api.invalid/x?token=abc123 failed"
        raise daily_pipeline.PipelineStageError([inst_msg, other_msg], instrument_error=inst_msg)

    ok = daily_pipeline._run_tracked(failing_pipeline, "daily_pipeline")
    assert ok is False
    recent = store.list_recent(limit=1)
    assert recent
    assert recent[0]["status"] == "failed"
    assert recent[0]["stage"] == "sync_instruments"
    err = recent[0]["error"] or ""
    assert "已保留原名单" in err
    assert "compute_regime:" in err
    assert "topsecret" not in err
    assert "abc123" not in err


def test_sanitize_stage_error_covers_all_credential_formats_without_false_positives() -> None:
    fn = daily_pipeline.sanitize_stage_error

    # (a) JSON / 引号键值
    quoted = '{"api_key": "sk-live-999", \'secret_key\': \'sec-888\', "token": "tok-777"}'
    out_quoted = fn(quoted)
    assert "sk-live-999" not in out_quoted
    assert "sec-888" not in out_quoted
    assert "tok-777" not in out_quoted
    assert '"api_key": "***"' in out_quoted
    assert "'secret_key': '***'" in out_quoted
    assert '"token": "***"' in out_quoted

    # (b) 常见键名变体与连字符
    kv = "api-key=ak1 secret_key=sk2 passwd=pw3 password=pw4 authorization=auth5 access-token=at6"
    out_kv = fn(kv)
    for secret in ("ak1", "sk2", "pw3", "pw4", "auth5", "at6"):
        assert secret not in out_kv

    # (c) Authorization: Bearer（大小写不敏感）
    bearer = "HTTP 401 Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig; authorization: bearer lowtok"
    out_bearer = fn(bearer)
    assert "eyJhbGciOiJIUzI1NiJ9" not in out_bearer
    assert "lowtok" not in out_bearer
    assert "Authorization: Bearer ***" in out_bearer

    # (d) 非 http(s) 协议 URI 凭据，含密码内含 @ 直到最后一个 @
    uris = "postgres://user:p@ss:w0rd@db.internal:5432/app redis://:r3d@pw@127.0.0.1:6379/0"
    out_uris = fn(uris)
    assert "p@ss" not in out_uris and "w0rd" not in out_uris and "r3d@pw" not in out_uris
    assert "postgres://***@db.internal:5432/app" in out_uris
    assert "redis://***@127.0.0.1:6379/0" in out_uris

    # 不误伤常见解析报错与正常中文报错
    parse_err = "JSONDecodeError: Unexpected token: '<' at line 1"
    assert fn(parse_err) == parse_err
    cn_err = "股票名单同步失败，缺少北交所（BJ）数据。已保留原名单。"
    assert fn(cn_err) == cn_err


def test_manual_pipeline_api_sanitizes_failure_message(tmp_path: Path, monkeypatch) -> None:
    import asyncio

    from app.api import pipeline as pipeline_api

    store = pipeline_jobs.JobStore(store_dir=tmp_path / "jobs")
    monkeypatch.setattr(pipeline_api, "job_store", store)
    monkeypatch.setattr(pipeline_api, "try_acquire_run_slot", lambda _jid: True)
    monkeypatch.setattr(pipeline_api, "release_run_slot", lambda _jid: None)
    monkeypatch.setattr(pipeline_api, "run_with_capacity", lambda _jid, fn: fn())
    monkeypatch.setattr(pipeline_api, "invalidate_storage_cache", lambda: None)

    repo = SimpleNamespace(refresh_cache=lambda: None)

    async def _run_case(exc: Exception) -> dict:
        resp = await pipeline_api._submit_job(
            repo,
            None,
            lambda _progress: (lambda: (_ for _ in ()).throw(exc)),
        )
        # 等待后台 task 落盘终态
        for _ in range(50):
            job = store.get(resp["job_id"])
            if job and job["status"] == "failed":
                return job
            await asyncio.sleep(0.01)
        raise AssertionError("pipeline job did not finish")

    stage_exc = daily_pipeline.PipelineStageError(
        [
            "股票名单同步失败，缺少北交所（BJ）数据。已保留原名单。",
            'upstream failed: Authorization: Bearer raw_bearer_999 {"api_key": "raw_key_888"}',
        ],
        instrument_error="股票名单同步失败，缺少北交所（BJ）数据。已保留原名单。",
    )
    job1 = asyncio.run(_run_case(stage_exc))
    assert job1["stage"] == "sync_instruments"
    assert "raw_bearer_999" not in (job1["error"] or "")
    assert "raw_key_888" not in (job1["error"] or "")
    assert "已保留原名单" in (job1["error"] or "")

    raw_exc = RuntimeError("connect postgres://admin:db@pass@10.0.0.1:5432/tsp failed")
    job2 = asyncio.run(_run_case(raw_exc))
    assert "db@pass" not in (job2["error"] or "")
    assert "postgres://***@10.0.0.1:5432/tsp" in (job2["error"] or "")
