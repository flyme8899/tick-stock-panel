"""ai_provider base_url 的云元数据 SSRF 防护。

只拦非 http/https scheme 与云元数据主机/IP；loopback、RFC1918、
host.docker.internal、compose 服务名必须继续放行（自托管 Ollama / vLLM 依赖它们）。

热路径 normalize_openai_base_url() 必须零 DNS（不阻塞事件循环）；
低频配置保存路径传 resolve_dns=True 做 DNS 复检。
"""
from __future__ import annotations

import socket

import pytest

from app.services import ai_provider
from app.services.ai_provider import ensure_safe_ai_base_url, normalize_openai_base_url

BLOCKED_URLS = [
    "http://169.254.169.254/latest/meta-data/",
    "http://169.254.170.2/v2/credentials",
    "http://169.254.1.1/",
    "http://100.100.100.200/latest/meta-data/",
    "http://[fd00:ec2::254]/latest/meta-data/",
    "http://[fd00:ec2::254%25eth0]/latest/meta-data/",
    "http://[fe80::1]/latest/meta-data/",
    "http://[fe80::1%25eth0]/latest/meta-data/",
    "http://metadata.google.internal/computeMetadata/v1",
    "https://METADATA.GOOGLE.INTERNAL./v1",
    "http://[::ffff:169.254.169.254]/latest/meta-data/",
    "http://[::ffff:169.254.1.1]/latest/meta-data/",
    "http://0xA9FEA9FE/",
    "http://2852039166/",
    "http://0251.0376.0251.0376/",
    "file:///etc/passwd",
    "ftp://example.com/v1",
    "gopher://127.0.0.1:6379/_INFO",
]


def _public_dns(monkeypatch):
    """所有主机名默认解析到公网地址，避免测试依赖真实 DNS。"""
    monkeypatch.setattr(
        ai_provider.socket,
        "getaddrinfo",
        lambda host, port, *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))
        ],
    )


@pytest.mark.parametrize("url", BLOCKED_URLS)
def test_cloud_metadata_and_non_http_schemes_are_rejected(url):
    with pytest.raises(ValueError):
        ensure_safe_ai_base_url(url)
    with pytest.raises(ValueError):
        normalize_openai_base_url(url)


def test_hot_path_never_resolves_dns(monkeypatch):
    """热路径 normalize_openai_base_url 不得调用 socket.getaddrinfo（不阻塞事件循环）。"""
    def forbidden(*args, **kwargs):
        raise AssertionError("normalize_openai_base_url 热路径不应触发 DNS 解析")

    monkeypatch.setattr(ai_provider.socket, "getaddrinfo", forbidden)
    assert normalize_openai_base_url("http://evil.example/v1") == "http://evil.example/v1"
    ensure_safe_ai_base_url("http://evil.example/v1")
    assert normalize_openai_base_url("http://ollama:11434") == "http://ollama:11434/v1"


@pytest.mark.parametrize(
    "resolved_ip",
    ["169.254.169.254", "169.254.1.1", "fe80::1", "fd00:ec2::254", "100.100.100.200"],
)
def test_resolve_dns_path_rejects_metadata_and_link_local(monkeypatch, resolved_ip):
    calls = []

    def fake_getaddrinfo(host, port, *args, **kwargs):
        calls.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (resolved_ip, 0))]

    monkeypatch.setattr(ai_provider.socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(ValueError):
        ensure_safe_ai_base_url("http://evil.example/v1", resolve_dns=True)
    assert calls == ["evil.example"]


def test_dns_resolution_failure_does_not_block_local_names(monkeypatch):
    def boom(*args, **kwargs):
        raise socket.gaierror("offline")

    monkeypatch.setattr(ai_provider.socket, "getaddrinfo", boom)
    assert normalize_openai_base_url("http://ollama:11434") == "http://ollama:11434/v1"
    assert (
        normalize_openai_base_url("http://host.docker.internal:11434/v1")
        == "http://host.docker.internal:11434/v1"
    )
    assert ensure_safe_ai_base_url("http://host.docker.internal:11434", resolve_dns=True) is None


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://127.0.0.1:11434", "http://127.0.0.1:11434/v1"),
        ("http://localhost:8000/v1", "http://localhost:8000/v1"),
        ("http://[::1]:8000", "http://[::1]:8000/v1"),
        ("http://192.168.1.20:8080", "http://192.168.1.20:8080/v1"),
        ("http://10.0.0.8:8080/v1", "http://10.0.0.8:8080/v1"),
        ("http://172.16.0.9:8000", "http://172.16.0.9:8000/v1"),
        ("http://host.docker.internal:11434", "http://host.docker.internal:11434/v1"),
        ("http://ollama:11434", "http://ollama:11434/v1"),
        ("https://api.openai.com/v1", "https://api.openai.com/v1"),
    ],
)
def test_private_loopback_and_docker_hosts_are_allowed(monkeypatch, url, expected):
    _public_dns(monkeypatch)
    assert normalize_openai_base_url(url) == expected
    assert ensure_safe_ai_base_url(url, resolve_dns=True) is None


@pytest.mark.parametrize("bad", ["http://[::1", "http://[2001:db8:::1]/"])
def test_malformed_url_raises_value_error(bad):
    with pytest.raises(ValueError):
        ensure_safe_ai_base_url(bad)
    with pytest.raises(ValueError):
        ensure_safe_ai_base_url(bad, resolve_dns=True)
    with pytest.raises(ValueError):
        normalize_openai_base_url(bad)


def test_save_ai_settings_rejects_metadata_base_url(monkeypatch):
    from fastapi import HTTPException

    from app.api import settings as settings_api
    from app.config import settings as app_settings

    saved: dict = {}
    monkeypatch.setattr(settings_api.secrets_store, "save", lambda updates: saved.update(updates))
    monkeypatch.setattr(settings_api.secrets_store, "load", lambda: saved)
    monkeypatch.setattr(app_settings, "ai_provider", "openai_compat")
    monkeypatch.setattr(app_settings, "ai_base_url", "")

    with pytest.raises(HTTPException) as exc:
        settings_api.save_ai_settings(
            settings_api.AiSettingsIn(
                provider="openai",
                base_url="http://169.254.169.254/latest/meta-data/",
            )
        )

    assert exc.value.status_code == 400
    assert "ai_base_url" not in saved
    assert app_settings.ai_base_url == ""
    # 校验在任何内存字段被改写之前：provider 也不能已经被改成 "openai"
    assert app_settings.ai_provider == "openai_compat"


def test_save_ai_settings_keeps_allowing_local_ollama(monkeypatch):
    from app.api import settings as settings_api
    from app.config import settings as app_settings

    saved: dict = {}
    monkeypatch.setattr(settings_api.secrets_store, "save", lambda updates: saved.update(updates))
    monkeypatch.setattr(settings_api.secrets_store, "load", lambda: saved)
    monkeypatch.setattr(app_settings, "ai_provider", "openai_compat")
    monkeypatch.setattr(app_settings, "ai_base_url", "")
    monkeypatch.setattr(app_settings, "ai_codex_command", "codex")
    monkeypatch.setattr(app_settings, "ai_max_output_tokens", 16384)
    monkeypatch.setattr(app_settings, "ai_context_window", 128000)
    monkeypatch.setattr(app_settings, "ai_round_checkpoint", 0)

    settings_api.save_ai_settings(
        settings_api.AiSettingsIn(provider="openai_compat", base_url="http://127.0.0.1:11434")
    )

    assert saved["ai_base_url"] == "http://127.0.0.1:11434"
    assert app_settings.ai_base_url == "http://127.0.0.1:11434"


def test_save_ai_settings_passes_resolve_dns_true(monkeypatch):
    from app.api import settings as settings_api
    from app.config import settings as app_settings
    from app.services import ai_provider

    saved: dict = {}
    monkeypatch.setattr(settings_api.secrets_store, "save", lambda updates: saved.update(updates))
    monkeypatch.setattr(settings_api.secrets_store, "load", lambda: saved)
    monkeypatch.setattr(app_settings, "ai_provider", "openai_compat")
    monkeypatch.setattr(app_settings, "ai_base_url", "")
    monkeypatch.setattr(app_settings, "ai_codex_command", "codex")
    monkeypatch.setattr(app_settings, "ai_max_output_tokens", 16384)
    monkeypatch.setattr(app_settings, "ai_context_window", 128000)
    monkeypatch.setattr(app_settings, "ai_round_checkpoint", 0)

    seen: dict = {}
    real = ai_provider.ensure_safe_ai_base_url

    def spy(url, *, resolve_dns=False):
        seen["url"] = url
        seen["resolve_dns"] = resolve_dns
        return real(url, resolve_dns=resolve_dns)

    monkeypatch.setattr(ai_provider, "ensure_safe_ai_base_url", spy)

    settings_api.save_ai_settings(
        settings_api.AiSettingsIn(provider="openai_compat", base_url="http://127.0.0.1:11434")
    )

    assert seen == {"url": "http://127.0.0.1:11434", "resolve_dns": True}
    assert saved["ai_base_url"] == "http://127.0.0.1:11434"


def test_save_ai_settings_resolves_dns_and_rejects_hostname_to_metadata(monkeypatch):
    from fastapi import HTTPException

    from app.api import settings as settings_api
    from app.config import settings as app_settings
    from app.services import ai_provider

    saved: dict = {}
    monkeypatch.setattr(settings_api.secrets_store, "save", lambda updates: saved.update(updates))
    monkeypatch.setattr(settings_api.secrets_store, "load", lambda: saved)
    monkeypatch.setattr(app_settings, "ai_provider", "openai_compat")
    monkeypatch.setattr(app_settings, "ai_base_url", "")

    calls = []

    def fake_getaddrinfo(host, port, *args, **kwargs):
        calls.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.1.1", 0))]

    monkeypatch.setattr(ai_provider.socket, "getaddrinfo", fake_getaddrinfo)

    with pytest.raises(HTTPException) as exc:
        settings_api.save_ai_settings(
            settings_api.AiSettingsIn(provider="openai", base_url="http://evil.example/v1")
        )

    assert exc.value.status_code == 400
    assert calls == ["evil.example"]
    assert "ai_base_url" not in saved
    assert app_settings.ai_provider == "openai_compat"
