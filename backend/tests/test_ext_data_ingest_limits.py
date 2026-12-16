"""Batch 2A: 扩展表 JSON 写入请求体/行数上限（413 + 422 + 中间件流式计数）。"""
from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api import ext_data
from app.api.ext_data import (
    MAX_INGEST_BODY_BYTES,
    MAX_INGEST_ROWS,
    IngestBodyLimitMiddleware,
    IngestReq,
    router,
)


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _scope(path: str = "/api/ext-data/hot/ingest", method: str = "POST", declared: int | None = None) -> dict:
    headers = [(b"host", b"testserver")]
    if declared is not None:
        headers.append((b"content-length", str(declared).encode()))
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
        "headers": headers,
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }


async def _run_middleware(mw: IngestBodyLimitMiddleware, scope: dict, chunks: list[bytes]) -> list[dict]:
    sent: list[dict] = []
    queue = [{"type": "http.request", "body": c, "more_body": True} for c in chunks]
    queue.append({"type": "http.request", "body": b"", "more_body": False})

    async def receive():
        return queue.pop(0) if queue else {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await mw(scope, receive, send)
    return sent


def test_ingest_req_rejects_more_than_5000_rows() -> None:
    assert MAX_INGEST_ROWS == 5000
    with pytest.raises(ValidationError):
        IngestReq.model_validate({"rows": [{}] * (MAX_INGEST_ROWS + 1)})
    ok = IngestReq.model_validate({"rows": [{}] * MAX_INGEST_ROWS})
    assert len(ok.rows) == MAX_INGEST_ROWS


def test_ingest_req_still_requires_at_least_one_row() -> None:
    with pytest.raises(ValidationError):
        IngestReq.model_validate({"rows": []})


def test_middleware_fast_rejects_declared_content_length_without_calling_app() -> None:
    called = False

    async def downstream(scope, receive, send):
        nonlocal called
        called = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = IngestBodyLimitMiddleware(downstream, max_bytes=10)
    sent = asyncio.run(_run_middleware(mw, _scope(declared=11), [b"12345678901"]))
    assert called is False
    assert sent[0]["status"] == 413
    assert "请求体过大" in json.loads(sent[1]["body"])["detail"]


def test_middleware_counts_chunked_body_without_content_length() -> None:
    received: list[bytes] = []

    async def downstream(scope, receive, send):
        got = bytearray()
        while True:
            message = await receive()
            got.extend(message.get("body", b""))
            if not message.get("more_body"):
                break
        received.append(bytes(got))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = IngestBodyLimitMiddleware(downstream, max_bytes=10)
    sent = asyncio.run(_run_middleware(mw, _scope(), [b"123456", b"78901"]))
    assert received == []  # 超限中断，未把完整 body 交给下游
    assert sent[0]["status"] == 413
    assert "请求体过大" in json.loads(sent[1]["body"])["detail"]


def test_middleware_passes_under_limit_body_unchanged() -> None:
    received: list[bytes] = []

    async def downstream(scope, receive, send):
        got = bytearray()
        while True:
            message = await receive()
            got.extend(message.get("body", b""))
            if not message.get("more_body"):
                break
        received.append(bytes(got))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = IngestBodyLimitMiddleware(downstream, max_bytes=10)
    sent = asyncio.run(_run_middleware(mw, _scope(), [b"1234", b"56"]))
    assert received == [b"123456"]
    assert sent[0]["status"] == 200


def test_middleware_does_not_touch_other_routes_or_methods() -> None:
    called: list[str] = []

    async def downstream(scope, receive, send):
        called.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = IngestBodyLimitMiddleware(downstream, max_bytes=10)
    sent = asyncio.run(_run_middleware(mw, _scope("/api/ext-data/hot/rows", "GET", declared=999), []))
    assert called == ["/api/ext-data/hot/rows"]
    assert sent[0]["status"] == 200


def test_ingest_endpoint_rejects_oversized_content_length_with_413(client: TestClient) -> None:
    huge = "a" * (MAX_INGEST_BODY_BYTES + 1)
    body = '{"rows":[{"state":"' + huge + '"}]}'
    resp = client.post(
        "/api/ext-data/hot/ingest",
        content=body.encode(),
        headers={"content-type": "application/json"},
    )
    assert resp.status_code == 413, resp.text
    assert "请求体过大" in resp.json()["detail"]


def test_ingest_endpoint_rejects_too_many_rows_with_422(client: TestClient) -> None:
    rows = [{"symbol": "000001.SZ"}] * (MAX_INGEST_ROWS + 1)
    resp = client.post("/api/ext-data/hot/ingest", json={"rows": rows})
    assert resp.status_code == 422, resp.text


def test_main_registers_ingest_body_limit_middleware() -> None:
    from app import main as main_module

    assert any(
        middleware.cls is IngestBodyLimitMiddleware
        for middleware in main_module.app.user_middleware
    )
