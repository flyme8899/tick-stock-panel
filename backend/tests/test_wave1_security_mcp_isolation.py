"""Wave 1 PR-1 对抗性安全测试：XFF 可信代理、CORS/CSRF、require_management、本机 MCP Token 隔离。"""
from __future__ import annotations

import asyncio
import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.api import auth as auth_api
from app.api import events as events_api
from app.api import ext_data as ext_data_api
from app.api import settings as settings_api
from app.api import strategy as strategy_api
from app.services import api_gateway, api_tokens
from app.services import auth as auth_service


def _make_request(
    *,
    method: str = "GET",
    path: str = "/api/kline/daily",
    client_host: str | None = "127.0.0.1",
    host_header: str = "127.0.0.1:3018",
    headers: list[tuple[str, str]] | None = None,
) -> Request:
    raw_headers: list[tuple[bytes, bytes]] = [(b"host", host_header.encode("ascii"))]
    for key, val in headers or []:
        raw_headers.append((key.lower().encode("ascii"), val.encode("utf-8")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "root_path": "",
        "headers": raw_headers,
        "client": (client_host, 50000) if client_host is not None else None,
        "server": ("127.0.0.1", 3018),
    }
    return Request(scope)


def _fresh_main(monkeypatch: pytest.MonkeyPatch, **env: str | None):
    for key, value in env.items():
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    import app.main as main_module

    return importlib.reload(main_module)


# --------------------------------------------------------------------------- #
# 1. XFF 可信代理与 IPv6-mapped IPv4 规范化
# --------------------------------------------------------------------------- #


def test_xff_left_spoofing_blocked_behind_loopback_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """攻击者在 XFF 左端伪造 127.0.0.1, 同机反代在右端追加真实公网 IP → 必须取右端真实 IP。"""
    monkeypatch.delenv("TRUSTED_PROXY_IPS", raising=False)
    req = _make_request(
        client_host="127.0.0.1",
        headers=[("X-Forwarded-For", "127.0.0.1, 203.0.113.9")],
    )
    resolved = auth_api._client_ip(req)
    assert resolved == "203.0.113.9"
    assert not api_gateway.is_local_network(resolved)
    assert not api_gateway.is_loopback(resolved)


def test_xff_ignored_when_peer_not_in_trusted_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    """直连对端不在 TRUSTED_PROXY_IPS 内 (公网或局域网直连) → 彻底忽略 XFF。"""
    monkeypatch.delenv("TRUSTED_PROXY_IPS", raising=False)
    for peer in ("198.51.100.7", "192.168.1.50", "10.0.0.8"):
        req = _make_request(
            client_host=peer,
            headers=[("X-Forwarded-For", "127.0.0.1")],
        )
        assert auth_api._client_ip(req) == peer


def test_xff_multihop_right_to_left_peeling_with_cidr(monkeypatch: pytest.MonkeyPatch) -> None:
    """多跳反代按 TRUSTED_PROXY_IPS (含 CIDR) 从右向左剥离, 忽略客户端伪造左端。"""
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "127.0.0.0/8, 10.0.0.0/8, 172.18.0.2")
    req = _make_request(
        client_host="127.0.0.1",
        headers=[("X-Forwarded-For", "1.1.1.1, 203.0.113.5, 10.2.3.4, 172.18.0.2")],
    )
    assert auth_api._client_ip(req) == "203.0.113.5"


def test_xff_multiple_headers_folded_and_peeled_right_to_left(monkeypatch: pytest.MonkeyPatch) -> None:
    """多条 X-Forwarded-For 头按接收顺序折叠, 仍从最右剥离可信代理。"""
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "127.0.0.0/8, 10.0.0.0/8")
    req = _make_request(
        client_host="127.0.0.1",
        headers=[
            ("X-Forwarded-For", "127.0.0.1"),
            ("X-Forwarded-For", "198.51.100.42, 10.1.2.3"),
        ],
    )
    assert auth_api._client_ip(req) == "198.51.100.42"


def test_xff_ipv6_mapped_ipv4_normalization(monkeypatch: pytest.MonkeyPatch) -> None:
    """IPv6-mapped IPv4 (::ffff:127.0.0.1 等) 规范化后参与可信代理、回环与内网判定。"""
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "127.0.0.0/8, ::1/128, ::ffff:10.0.0.0/104")
    req = _make_request(
        client_host="::ffff:127.0.0.1",
        headers=[("X-Forwarded-For", "127.0.0.1, ::ffff:203.0.113.77, ::ffff:10.9.8.7")],
    )
    assert auth_api._client_ip(req) == "203.0.113.77"
    assert api_gateway.is_loopback("::ffff:127.0.0.1") is True
    assert api_gateway.is_loopback("::ffff:7f00:1") is True
    assert api_gateway.is_local_network("::ffff:192.168.1.5") is True
    assert api_gateway.is_local_network("::ffff:203.0.113.9") is False


def test_xff_malformed_hops_and_disabled_trusted_proxies_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """异常跳点 fail-closed 返回 unknown; TRUSTED_PROXY_IPS 为空/none 时不信任何 XFF。"""
    monkeypatch.delenv("TRUSTED_PROXY_IPS", raising=False)
    bad = _make_request(
        client_host="127.0.0.1",
        headers=[("X-Forwarded-For", "127.0.0.1, not-an-ip")],
    )
    assert auth_api._client_ip(bad) == "unknown"
    assert not api_gateway.is_local_network("unknown")

    for fake in ("10.evil.com", "192.168.999.1", "169.254.169.254", "0.0.0.0", "::"):
        assert api_gateway.is_local_network(fake) is False
        assert api_gateway.is_loopback(fake) is False

    for disable in ("", "none", "off"):
        monkeypatch.setenv("TRUSTED_PROXY_IPS", disable)
        req = _make_request(
            client_host="127.0.0.1",
            headers=[("X-Forwarded-For", "203.0.113.9")],
        )
        assert auth_api._client_ip(req) == "127.0.0.1"

    monkeypatch.setenv("TRUSTED_PROXY_IPS", "not-a-cidr, 127.0.0.1")
    req = _make_request(
        client_host="127.0.0.1",
        headers=[("X-Forwarded-For", "203.0.113.8")],
    )
    assert auth_api._client_ip(req) == "203.0.113.8"


def test_setup_and_login_rate_limit_cannot_be_bypassed_by_left_xff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """公网客户端经本机反代伪造左端 XFF: 既抢不到 /setup, 也绕不开登录 IP 限流。"""
    monkeypatch.delenv("TRUSTED_PROXY_IPS", raising=False)
    monkeypatch.setattr(auth_service, "is_configured", lambda: False)
    auth_api._fail_counter.clear()

    app = FastAPI()
    app.include_router(auth_api.router)
    with TestClient(app, base_url="http://127.0.0.1:3018", client=("127.0.0.1", 50000)) as client:
        resp = client.post(
            "/api/auth/setup",
            json={"password": "attacker-password-1"},
            headers={"X-Forwarded-For": "127.0.0.1, 203.0.113.55"},
        )
        assert resp.status_code == 403

        cross = client.post(
            "/api/auth/setup",
            json={"password": "attacker-password-1"},
            headers={"Origin": "https://evil.example"},
        )
        assert cross.status_code == 403

        monkeypatch.setattr(auth_service, "is_configured", lambda: True)
        monkeypatch.setattr(auth_service, "verify_and_create_session", lambda pw, user: None)
        for i in range(auth_api._MAX_FAILS):
            r = client.post(
                "/api/auth/login",
                json={"username": f"user_{i}", "password": "wrong"},
                headers={"X-Forwarded-For": f"10.0.0.{i + 1}, 203.0.113.55"},
            )
            assert r.status_code == 401
        locked = client.post(
            "/api/auth/login",
            json={"username": "another_user", "password": "wrong"},
            headers={"X-Forwarded-For": "127.0.0.1, 203.0.113.55"},
        )
        assert locked.status_code == 429
    auth_api._fail_counter.clear()


# --------------------------------------------------------------------------- #
# 2. CORS 默认收紧与非 Bearer 跨站写拦截
# --------------------------------------------------------------------------- #


def test_cross_origin_mutating_request_blocked_even_when_cors_wildcard_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """通配 '*' 永不视为可信 CSRF 来源: 非 Bearer 跨站 POST 仍被 403 拒绝。"""
    main_module = _fresh_main(
        monkeypatch, TSP_CORS_ORIGINS="*", CORS_ALLOW_ORIGINS=None, TSP_ENABLE_API_DOCS=None,
    )
    assert main_module._CORS_ALLOW_CREDENTIALS is False
    with TestClient(main_module.app, base_url="http://127.0.0.1:3018", client=("127.0.0.1", 50000)) as client:
        r1 = client.post(
            "/api/auth/logout",
            headers={"Origin": "https://evil.example.com"},
        )
        assert r1.status_code == 403
        assert "跨站" in r1.json()["detail"]

        r2 = client.post(
            "/api/auth/logout",
            headers={"Origin": "null"},
        )
        assert r2.status_code == 403

        r3 = client.post(
            "/api/auth/logout",
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        assert r3.status_code == 403
    _fresh_main(monkeypatch, TSP_CORS_ORIGINS=None, CORS_ALLOW_ORIGINS=None)


# --------------------------------------------------------------------------- #
# 3. 显式 require_management 门禁对抗验证
# --------------------------------------------------------------------------- #


def test_require_management_enforces_session_origin_and_forbids_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """独立路由挂 require_management 后: Token/跨站/未登录/未设密码非回环一律拒绝。"""
    app = FastAPI()
    app.include_router(settings_api.router)
    app.include_router(strategy_api.router)
    app.include_router(ext_data_api.router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))

    _, regular_tok = api_tokens.create_token(tmp_path, "normal", ["read:market"])
    _, mcp_tok = api_tokens.create_token(tmp_path, "mcp", ["read:market"], mcp_only=True)

    monkeypatch.setattr(auth_service, "is_configured", lambda: True)
    monkeypatch.setattr(auth_service, "is_valid_session", lambda t: t == "valid-session")

    with TestClient(app, base_url="http://127.0.0.1:3018", client=("127.0.0.1", 50000)) as client:
        assert client.get("/api/settings/api-tokens").status_code == 401
        assert client.post("/api/strategies/code/save", json={}).status_code == 401
        assert client.get("/api/ext-data/demo/api-key").status_code == 401

        client.cookies.set(auth_api.COOKIE_NAME, "valid-session")
        for tok in (regular_tok, mcp_tok):
            r = client.get(
                "/api/settings/api-tokens",
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert r.status_code == 403

        r_origin = client.get(
            "/api/settings/api-tokens",
            headers={"Origin": "https://evil.example"},
        )
        assert r_origin.status_code == 403
        r_sfs = client.get(
            "/api/settings/api-tokens",
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        assert r_sfs.status_code == 403

        ok = client.get(
            "/api/settings/api-tokens",
            headers={"Origin": "http://127.0.0.1:3018"},
        )
        assert ok.status_code == 200
        assert len(ok.json()["tokens"]) == 2

        created = client.post(
            "/api/settings/api-tokens",
            json={"name": "local-mcp", "scopes": ["read:market"], "mcp_only": True},
        )
        assert created.status_code == 200
        body = created.json()
        assert body["plaintext"].startswith("tspmcp_")
        assert body["token"]["mcp_only"] is True

    monkeypatch.setattr(auth_service, "is_configured", lambda: False)
    with TestClient(app, base_url="http://192.168.1.50:3018", client=("192.168.1.50", 50000)) as lan:
        assert lan.get("/api/settings/api-tokens").status_code == 403
    with TestClient(app, base_url="http://evil.example:3018", client=("127.0.0.1", 50000)) as rebind:
        assert rebind.get("/api/settings/api-tokens").status_code == 403
    with TestClient(app, base_url="http://127.0.0.1:3018", client=("127.0.0.1", 50000)) as local:
        assert local.get("/api/settings/api-tokens").status_code == 200


# --------------------------------------------------------------------------- #
# 4. 本机专用 MCP Token 隔离 (Loopback-Only + 双向防混用 + 存量兼容)
# --------------------------------------------------------------------------- #


def test_mcp_only_token_loopback_isolation_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 main.auth_middleware 端到端验证 MCP Token 回环直连、代理穿透拒绝与双向隔离。"""
    main_module = _fresh_main(
        monkeypatch, TSP_CORS_ORIGINS=None, CORS_ALLOW_ORIGINS=None, TSP_ENABLE_API_DOCS=None,
    )
    monkeypatch.setattr(main_module, "settings", SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(auth_service, "is_configured", lambda: True)

    legacy_plain = "tsp_" + "b" * 64
    p = tmp_path / "user_data" / "api_tokens.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps({
            "tokens": [{
                "id": "tok_old_compat",
                "name": "存量旧令牌",
                "token_hash": api_tokens._hash(legacy_plain),
                "scopes": ["read:market"],
                "created_at": "2026-10-01T09:00:00+08:00",
                "last_used_at": None,
                "revoked": False,
            }]
        }),
        encoding="utf-8",
    )
    mcp_rec, mcp_tok = api_tokens.create_token(
        tmp_path, "本机MCP", ["read:market"], mcp_only=True,
    )
    assert mcp_tok.startswith("tspmcp_")
    assert mcp_rec["mcp_only"] is True
    listed = {item["id"]: item for item in api_tokens.list_tokens(tmp_path)}
    assert listed["tok_old_compat"]["mcp_only"] is False
    assert listed[mcp_rec["id"]]["mcp_only"] is True
    assert mcp_tok not in p.read_text(encoding="utf-8")

    async def ok_next(_request):
        return JSONResponse({"ok": True})

    async def run_cases() -> None:
        for peer, host_hdr in (
            ("127.0.0.1", "127.0.0.1:3018"),
            ("::1", "[::1]:3018"),
            ("::ffff:127.0.0.1", "127.0.0.1:3018"),
            ("127.0.0.1", "localhost:3018"),
        ):
            req = _make_request(
                client_host=peer,
                host_header=host_hdr,
                headers=[
                    ("Authorization", f"Bearer {mcp_tok}"),
                    ("X-TSP-Channel", "mcp"),
                ],
            )
            resp = await main_module.auth_middleware(req, ok_next)
            assert resp.status_code == 200, (peer, host_hdr, resp.body)

        for peer in ("192.168.1.50", "10.0.0.2", "203.0.113.9", "::ffff:192.168.1.50"):
            req = _make_request(
                client_host=peer,
                host_header="127.0.0.1:3018",
                headers=[("Authorization", f"Bearer {mcp_tok}")],
            )
            resp = await main_module.auth_middleware(req, ok_next)
            assert resp.status_code == 403, (peer, resp.status_code)

        for proxy_hdr in (
            ("X-Forwarded-For", "127.0.0.1"),
            ("X-Forwarded-For", "203.0.113.9"),
            ("X-Forwarded-Host", "127.0.0.1:3018"),
            ("X-Forwarded-Proto", "https"),
            ("Forwarded", "for=127.0.0.1"),
            ("Via", "1.1 nginx"),
            ("X-Real-IP", "127.0.0.1"),
            ("CF-Connecting-IP", "203.0.113.9"),
        ):
            req = _make_request(
                client_host="127.0.0.1",
                host_header="127.0.0.1:3018",
                headers=[("Authorization", f"Bearer {mcp_tok}"), proxy_hdr],
            )
            resp = await main_module.auth_middleware(req, ok_next)
            assert resp.status_code == 403, (proxy_hdr, resp.status_code)

        req_host = _make_request(
            client_host="127.0.0.1",
            host_header="panel.example.com",
            headers=[("Authorization", f"Bearer {mcp_tok}")],
        )
        assert (await main_module.auth_middleware(req_host, ok_next)).status_code == 403

        req_ticket = _make_request(
            method="POST",
            path="/api/events/ticket",
            client_host="127.0.0.1",
            host_header="127.0.0.1:3018",
            headers=[("Authorization", f"Bearer {mcp_tok}")],
        )
        resp_ticket = await main_module.auth_middleware(req_ticket, ok_next)
        assert resp_ticket.status_code == 403
        assert "事件流票据" in resp_ticket.body.decode("utf-8")

        for method, path in (
            ("GET", "/api/ext-data"),
            ("GET", "/api/settings/api-tokens"),
            ("POST", "/api/paper/orders"),
        ):
            req_deny = _make_request(
                method=method,
                path=path,
                client_host="127.0.0.1",
                host_header="127.0.0.1:3018",
                headers=[("Authorization", f"Bearer {mcp_tok}")],
            )
            assert (await main_module.auth_middleware(req_deny, ok_next)).status_code == 403

        req_legacy_ok = _make_request(
            client_host="192.168.1.50",
            host_header="192.168.1.10:3018",
            headers=[("Authorization", f"Bearer {legacy_plain}")],
        )
        assert (await main_module.auth_middleware(req_legacy_ok, ok_next)).status_code == 200

        req_legacy_mcp = _make_request(
            client_host="127.0.0.1",
            host_header="127.0.0.1:3018",
            headers=[
                ("Authorization", f"Bearer {legacy_plain}"),
                ("X-TSP-Channel", "mcp"),
            ],
        )
        resp_legacy_mcp = await main_module.auth_middleware(req_legacy_mcp, ok_next)
        assert resp_legacy_mcp.status_code == 403
        assert "tspmcp_" in resp_legacy_mcp.body.decode("utf-8")

    asyncio.run(run_cases())


def test_events_ticket_endpoint_rejects_mcp_token_directly(tmp_path: Path) -> None:
    """纵深防御: 即使绕过网关直接调 /api/events/ticket 端点, MCP 令牌依然 403。"""
    _, mcp_tok = api_tokens.create_token(tmp_path, "mcp", ["read:market"], mcp_only=True)
    app = FastAPI()
    app.include_router(events_api.router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    with TestClient(app) as client:
        resp = client.post("/api/events/ticket", headers={"Authorization": f"Bearer {mcp_tok}"})
        assert resp.status_code == 403
        assert "事件流票据" in resp.json()["detail"]


def test_tampered_mcp_only_flag_on_regular_prefix_still_requires_loopback(tmp_path: Path) -> None:
    """即便存储文件里被手工标了 mcp_only=True + 旧 tsp_ 前缀, 非直连回环也必须 403。"""
    plaintext = "tsp_" + "c" * 64
    p = tmp_path / "user_data" / "api_tokens.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps({
            "tokens": [{
                "id": "tok_tampered",
                "name": "tampered",
                "token_hash": api_tokens._hash(plaintext),
                "scopes": ["read:market"],
                "mcp_only": True,
                "created_at": "2026-12-26T10:00:00+08:00",
                "last_used_at": None,
                "revoked": False,
            }]
        }),
        encoding="utf-8",
    )
    denied = api_gateway.evaluate(tmp_path, "GET", "/api/kline/daily", plaintext, direct_loopback=False)
    assert denied["status"] == 403
    allowed = api_gateway.evaluate(tmp_path, "GET", "/api/kline/daily", plaintext, direct_loopback=True)
    assert allowed["status"] is None
