"""Batch 2A: 开放网关重计算并发上限、try/finally 释放、403 提示可发现性。"""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.services import api_gateway, api_tokens

_HEAVY_PATH = "/api/backtest/strategy/run"


@pytest.fixture(autouse=True)
def _reset_heavy_inflight():
    api_gateway.reset_concurrency_for_tests()
    yield
    api_gateway.reset_concurrency_for_tests()


def _token(tmp_path: Path, scopes: list[str]):
    return api_tokens.create_token(tmp_path, "batch2a", scopes)


def _scope(path: str, method: str, token: str) -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"authorization", f"Bearer {token}".encode()),
            (b"host", b"testserver"),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }


def test_heavy_concurrency_default_one_blocks_second_and_releases(tmp_path: Path) -> None:
    record, token = _token(tmp_path, ["run:backtest"])

    first = api_gateway.evaluate(tmp_path, "POST", _HEAVY_PATH, token)
    assert first["status"] is None
    assert first.get("release_key") == record["id"]
    assert api_gateway.in_flight_heavy(record["id"]) == 1

    second = api_gateway.evaluate(tmp_path, "POST", _HEAVY_PATH, token)
    assert second["status"] == 429
    assert "并发" in second["detail"]
    assert second["headers"].get("Retry-After") == "1"
    assert api_gateway.in_flight_heavy(record["id"]) == 1  # 被拒请求不占新槽

    api_gateway.release_heavy_slot(first["release_key"])
    assert api_gateway.in_flight_heavy(record["id"]) == 0
    # 多还一次幂等，不会变负
    api_gateway.release_heavy_slot(first["release_key"])
    assert api_gateway.in_flight_heavy(record["id"]) == 0

    third = api_gateway.evaluate(tmp_path, "POST", _HEAVY_PATH, token)
    assert third["status"] is None
    assert api_gateway.in_flight_heavy(record["id"]) == 1
    api_gateway.release_heavy_slot(third["release_key"])
    assert api_gateway.in_flight_heavy(record["id"]) == 0


def test_heavy_concurrency_limit_can_be_two(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPEN_API_HEAVY_CONCURRENCY", "2")
    record, token = _token(tmp_path, ["run:backtest"])

    first = api_gateway.evaluate(tmp_path, "POST", _HEAVY_PATH, token)
    second = api_gateway.evaluate(tmp_path, "POST", _HEAVY_PATH, token)
    assert first["status"] is None and second["status"] is None
    assert api_gateway.in_flight_heavy(record["id"]) == 2

    third = api_gateway.evaluate(tmp_path, "POST", _HEAVY_PATH, token)
    assert third["status"] == 429
    assert "(2)" in third["detail"]

    api_gateway.release_heavy_slot(first["release_key"])
    fourth = api_gateway.evaluate(tmp_path, "POST", _HEAVY_PATH, token)
    assert fourth["status"] is None
    api_gateway.release_heavy_slot(second["release_key"])
    api_gateway.release_heavy_slot(fourth["release_key"])
    assert api_gateway.in_flight_heavy(record["id"]) == 0


def test_heavy_concurrency_invalid_env_falls_back_to_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPEN_API_HEAVY_CONCURRENCY", "999")
    assert api_gateway.heavy_concurrency_limit() == 1
    monkeypatch.setenv("OPEN_API_HEAVY_CONCURRENCY", "not-int")
    assert api_gateway.heavy_concurrency_limit() == 1


def test_light_scope_does_not_take_heavy_slot(tmp_path: Path) -> None:
    record, token = _token(tmp_path, ["read:analysis"])
    verdict = api_gateway.evaluate(tmp_path, "GET", "/api/backtest/candidates", token)
    assert verdict["status"] is None
    assert "release_key" not in verdict
    assert api_gateway.in_flight_heavy(record["id"]) == 0


def test_heavy_scope_per_token_not_shared(tmp_path: Path) -> None:
    rec_a, tok_a = _token(tmp_path, ["run:backtest"])
    rec_b, tok_b = _token(tmp_path, ["run:backtest"])
    assert api_gateway.evaluate(tmp_path, "POST", _HEAVY_PATH, tok_a)["status"] is None
    # 另一个 Token 有自己的槽位，不应被 A 阻塞
    v_b = api_gateway.evaluate(tmp_path, "POST", _HEAVY_PATH, tok_b)
    assert v_b["status"] is None
    assert api_gateway.in_flight_heavy(rec_a["id"]) == 1
    assert api_gateway.in_flight_heavy(rec_b["id"]) == 1
    api_gateway.reset_concurrency_for_tests()
    assert api_gateway.in_flight_heavy(rec_a["id"]) == 0
    assert api_gateway.in_flight_heavy(rec_b["id"]) == 0


def test_403_unlisted_endpoint_hint_respects_docs_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, token = _token(tmp_path, ["read:market"])
    monkeypatch.delenv("TSP_ENABLE_API_DOCS", raising=False)

    off = api_gateway.evaluate(tmp_path, "GET", "/api/settings/api-tokens", token)
    assert off["status"] == 403
    assert "未对外开放" in off["detail"]
    assert "/api/openapi.json" not in off["detail"]
    assert "TSP_ENABLE_API_DOCS=1" in off["detail"]

    monkeypatch.setenv("TSP_ENABLE_API_DOCS", "1")
    on = api_gateway.evaluate(tmp_path, "GET", "/api/settings/api-tokens", token)
    assert on["status"] == 403
    assert "/api/openapi.json?tier=a" in on["detail"]


def test_403_missing_scope_names_required_scope_and_how_to_grant(tmp_path: Path) -> None:
    _, token = _token(tmp_path, ["read:market"])
    verdict = api_gateway.evaluate(tmp_path, "POST", "/api/ext-data/x/ingest", token)
    assert verdict["status"] == 403
    assert "缺少所需 scope: write:ext" in verdict["detail"]
    assert "当前持有" in verdict["detail"]
    assert "设置 → 开放接口" in verdict["detail"]


def test_auth_middleware_releases_heavy_slot_on_success_error_and_concurrency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import main as main_module

    record, token = _token(tmp_path, ["run:backtest"])
    monkeypatch.setattr(main_module, "settings", SimpleNamespace(data_dir=tmp_path))

    async def flow() -> None:
        async def boom(_request):
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError):
            await main_module.auth_middleware(Request(_scope(_HEAVY_PATH, "POST", token)), boom)
        assert api_gateway.in_flight_heavy(record["id"]) == 0

        async def ok(_request):
            return JSONResponse({"ok": True})

        resp = await main_module.auth_middleware(Request(_scope(_HEAVY_PATH, "POST", token)), ok)
        assert resp.status_code == 200
        assert api_gateway.in_flight_heavy(record["id"]) == 0

        started = asyncio.Event()
        release = asyncio.Event()

        async def hold(_request):
            started.set()
            await release.wait()
            return JSONResponse({"ok": True})

        task = asyncio.create_task(
            main_module.auth_middleware(Request(_scope(_HEAVY_PATH, "POST", token)), hold)
        )
        await started.wait()
        blocked = await main_module.auth_middleware(
            Request(_scope(_HEAVY_PATH, "POST", token)), ok
        )
        assert blocked.status_code == 429
        release.set()
        await task
        assert api_gateway.in_flight_heavy(record["id"]) == 0

    asyncio.run(flow())
