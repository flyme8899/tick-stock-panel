"""PR #284 收口 P2：真实 main app 中间件顺序 CORS → auth → IngestBodyLimit → router。"""
from __future__ import annotations

import importlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.api.ext_data import MAX_INGEST_BODY_BYTES
from app.services import api_tokens
from app.services import auth as auth_service

_INGEST_PATH = "/api/ext-data/hot/ingest"
_ORIGIN = "https://panel.example.com"


def _oversized_body() -> bytes:
    return b"x" * (MAX_INGEST_BODY_BYTES + 16)


@pytest.fixture
def main_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TSP_CORS_ORIGINS", _ORIGIN)
    from app import main as main_module

    main_module = importlib.reload(main_module)
    monkeypatch.setattr(main_module, "settings", SimpleNamespace(data_dir=tmp_path))

    def _configured() -> bool:
        return True

    def _invalid_session(_token: str) -> bool:
        return False

    monkeypatch.setattr(auth_service, "is_configured", _configured)
    monkeypatch.setattr(auth_service, "is_valid_session", _invalid_session)
    yield TestClient(main_module.app), main_module
    monkeypatch.delenv("TSP_CORS_ORIGINS", raising=False)
    importlib.reload(main_module)


def _has_cors_header(resp) -> bool:
    return any(k.lower() == "access-control-allow-origin" for k in resp.headers)


def test_unauthenticated_oversized_ingest_hits_auth_first_and_gets_401(
    main_client: tuple[TestClient, object],
) -> None:
    client, _ = main_client
    resp = client.post(
        _INGEST_PATH,
        content=_oversized_body(),
        headers={"origin": _ORIGIN, "content-type": "application/json"},
    )
    assert resp.status_code == 401, resp.text
    assert "未登录或会话已过期" in resp.json()["detail"]
    assert "请求体过大" not in resp.text
    assert _has_cors_header(resp)


def test_authenticated_oversized_ingest_gets_413_with_cors_header(
    main_client: tuple[TestClient, object], tmp_path: Path,
) -> None:
    client, _ = main_client
    _record, token = api_tokens.create_token(tmp_path, "p2-body-limit", ["write:ext"])
    resp = client.post(
        _INGEST_PATH,
        content=_oversized_body(),
        headers={
            "origin": _ORIGIN,
            "authorization": f"Bearer {token}",
            "content-type": "application/json",
        },
    )
    assert resp.status_code == 413, resp.text
    assert "请求体过大" in resp.json()["detail"]
    assert _has_cors_header(resp)
