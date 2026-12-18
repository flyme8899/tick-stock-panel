"""POST /api/ext-data 非法 config_id 校验 (P3-4)。

create_config 入口必须先按 ext_data._VALID_ID 校验 body.id, 非法 id (如 "../x")
返回 400 + 可读 detail, 不能落成 500 或裸 pydantic 422。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.ext_data import router


@pytest.fixture
def client(tmp_path) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    # db=None: _refresh_views 的 db.execute 全在 try/except 内, 裸 app 下安全跳过
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path, db=None))
    return TestClient(app)


@pytest.mark.parametrize("bad_id", ["../x", "a/b", "a b", "a-b", "a.b", "a\n", "", "a" * 65])
def test_create_config_rejects_invalid_id_with_400(client: TestClient, bad_id: str):
    resp = client.post("/api/ext-data", json={
        "id": bad_id,
        "label": "非法表",
        "mode": "snapshot",
        "fields": [{"name": "a", "dtype": "string"}],
    })
    assert resp.status_code == 400, resp.text
    detail = resp.json().get("detail")
    assert isinstance(detail, str) and detail
    # 非法 id 不得创建任何配置目录
    assert client.get("/api/ext-data").json()["items"] == []


def test_create_config_still_accepts_valid_id(client: TestClient):
    resp = client.post("/api/ext-data", json={
        "id": "valid_table_1",
        "label": "合法表",
        "mode": "snapshot",
        "fields": [{"name": "a", "dtype": "string"}],
    })
    assert resp.status_code == 200, resp.text
    assert resp.json()["id"] == "valid_table_1"
