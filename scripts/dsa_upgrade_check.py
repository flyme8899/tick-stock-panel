#!/usr/bin/env python3
"""DSA 钉一致性、钩子挂载、离线脱敏自检（--doctor）与 vendor 补丁基线守卫（只读，不改工作树）。

流程见 ``docs/dsa-upgrade.md``。
- ``--check``（默认）：检查四处钉、6 个钩子文件与 compose sidecar manifest；
- ``--doctor``：离线脱敏自检（零外网请求、严禁回显密钥/Webhook/密码原文），
  覆盖 Python/关键依赖、目录与核心配置、``templates/`` 模板契约、
  7 独有 + 25 本地 vendor 补丁基线防漂移、以及 ``custom/dsa/`` 桥接健康边界；
- ``--baseline``：单独执行 7 独有 + 25 本地 vendor 补丁基线与 ``templates/`` 校验。

退出码：``0`` 全部通过，``1`` 有阻断失败项（逐条打印原因）。
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]

SHA_RE = re.compile(r"[0-9a-f]{40}")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
FLOATING = {"latest", "main", "master", "head", "develop", "dev", "trunk"}

_COMMIT_LINE = re.compile(r"Upstream commit:\s*`([^`]+)`")

_PIN_SOURCES = (
    (
        "catalog.py",
        "backend/app/custom/dsa/catalog.py",
        re.compile(r'^UPSTREAM_COMMIT\s*=\s*"([^"]+)"', re.M),
    ),
    ("VENDOR.md", "vendor/daily_stock_analysis/VENDOR.md", _COMMIT_LINE),
    ("dsa-integration.md", "docs/dsa-integration.md", re.compile(r"提交\s*`([^`]+)`")),
    ("THIRD_PARTY_NOTICES.md", "THIRD_PARTY_NOTICES.md", _COMMIT_LINE),
)

# 钩子文件名 -> 容器内挂载路径（只读）。
_HOOKS = {
    "quant_evidence.py": "/opt/tsp/quant_evidence.py",
    "news_bridge.py": "/opt/tsp/news_bridge.py",
    "etf_job.py": "/opt/tsp/etf_job.py",
    "fund_flow_bridge.py": "/opt/tsp/fund_flow_bridge.py",
    "analysis_bridge.py": "/opt/tsp/analysis_bridge.py",
    "json_finite.py": "/opt/tsp/json_finite.py",
}
_HOOK_DIR = "backend/app/custom/dsa"
_COMPOSE = "docker-compose.yml"

# sidecar 单文件只读挂载：文件名 -> (宿主相对挂载源, 容器内目标)。
_SINGLE_FILE_MOUNTS = {
    "dsa_bootstrap.py": (f"./{_HOOK_DIR}/dsa_bootstrap.py", "/opt/tsp/dsa_bootstrap.py"),
    "quant_evidence.yaml": (
        f"./{_HOOK_DIR}/quant_evidence.yaml",
        "/opt/tsp/quant_evidence.yaml",
    ),
}

_ENTRYPOINT = ["python", "/opt/tsp/dsa_bootstrap.py"]

# sidecar 环境变量 -> 期望值。每一项都要和 compose 挂载/服务成对存在。
_ENV_PAIRS = {
    "TSP_QUANT_EVIDENCE_FILE": "/opt/tsp/quant_evidence.yaml",
    "ENV_FILE": "/app/config/.env",
    "INDUSTRY_MAP_FILES": "/opt/tsp/data/ext_data/ext_hy_ths/part.parquet",
    "TSP_NEWS_BASE_URL": "http://app:3018",
}

_ENV_HOST_MOUNT = "./.env"
_INDUSTRY_HOST_MOUNT = "./data/ext_data/ext_hy_ths"
_NEWS_APP_SERVICE = "app"
_NEWS_APP_PORT = 3018
_RO = "ro"

_VENDOR_DIR = "vendor/daily_stock_analysis"
_BASELINE_RELATIVE = "docs/dsa-vendor-patch-baseline.json"
_EXPECTED_UNIQUE_COUNT = 7
_EXPECTED_MODIFIED_COUNT = 25
_IGNORED_VENDOR_DIRS = frozenset({"__pycache__", ".pytest_cache"})
_IGNORED_VENDOR_SUFFIXES = (".pyc", ".pyo")
_REQUIRED_TEMPLATES = (
    "templates/_macros.j2",
    "templates/report_brief.j2",
    "templates/report_markdown.j2",
    "templates/report_wechat.j2",
)
_BRIDGE_MODULES = (
    "analysis_bridge.py",
    "sniper_alerts.py",
    "ledger_audit.py",
    "stock_context.py",
    "dsa_bootstrap.py",
    "catalog.py",
    "proxy.py",
    "routes.py",
)
_DOCTOR_CORE_DEPS = ("fastapi", "pydantic", "polars")
_DOCTOR_OPTIONAL_DEPS = ("httpx", "yaml", "jinja2")
_DOCTOR_ENV_KEYS = (
    "DSA_BASE_URL",
    "NEWS_DSA_FEED_TOKEN",
    "DSA_REVIEW_DINGTALK_WEBHOOK_URL",
    "DINGTALK_WEBHOOK_URL",
    "DINGTALK_SECRET",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "DEEPSEEK_API_KEY",
)
_SENSITIVE_KEY_TOKENS = (
    "KEY",
    "SECRET",
    "TOKEN",
    "WEBHOOK",
    "PASSWORD",
    "PASSWD",
    "PWD",
    "CREDENTIAL",
    "AUTH",
    "COOKIE",
    "PRIVATE",
    "DSN",
    "DATABASE_URL",
)
_SECRET_TEXT_PATTERNS = (
    re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{6,}"),
    re.compile(r"(?i)([?&](?:access_token|token|key|secret|api_key|apikey|password|pwd|sign)=)[^&\s'\"]+"),
    re.compile(r"(https?://)([^/\s:@]+):([^/\s@]+)@"),
    re.compile(r"\b(?:sk-[A-Za-z0-9_-]{10,}|ghp_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|AIza[0-9A-Za-z_-]{16,})\b"),
)


@dataclass
class Report:
    ok: bool = True
    pins: dict[str, str | None] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def fail(self, message: str) -> None:
        self.ok = False
        self.errors.append(message)


def _read(root: Path, relative: str) -> str | None:
    try:
        return (root / relative).read_text(encoding="utf-8")
    except OSError:
        return None


def _strip_quotes(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {'"', "'"}:
        return text[1:-1]
    return text


def _service_block(compose_text: str, service: str) -> str | None:
    """取 compose 里某个 service 的缩进块（只做缩进扫描，不引第三方 YAML）。"""
    lines = compose_text.splitlines()
    header = re.compile(rf"^(\s+){re.escape(service)}:\s*(?:#.*)?$")
    start: int | None = None
    base_indent = 0
    for index, line in enumerate(lines):
        match = header.match(line)
        if match:
            start = index + 1
            base_indent = len(match.group(1))
            break
    if start is None:
        return None
    end = len(lines)
    for index in range(start, len(lines)):
        stripped = lines[index].strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(lines[index]) - len(lines[index].lstrip())
        if indent <= base_indent:
            end = index
            break
    return "\n".join(lines[start:end])


def _block_list(block: str, key: str) -> list[str]:
    """取 service 块里 ``key:`` 下的 ``- item`` 列表项（去掉外层引号）。"""
    items: list[str] = []
    collecting = False
    key_indent = 0
    for line in block.splitlines():
        stripped = line.strip()
        if not collecting:
            match = re.match(rf"^(\s*){re.escape(key)}:\s*(?:#.*)?$", line)
            if match:
                collecting = True
                key_indent = len(match.group(1))
            continue
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if indent <= key_indent:
            break
        match = re.match(r"^\s*-\s+(.*)$", line)
        if match:
            items.append(_strip_quotes(match.group(1).strip()))
    return items


def _parse_env(items: list[str]) -> dict[str, str]:
    env: dict[str, str] = {}
    for item in items:
        if "=" in item:
            key, value = item.split("=", 1)
            env[key.strip()] = _strip_quotes(value.strip())
    return env


def _parse_volumes(items: list[str]) -> dict[str, tuple[str, str]]:
    volumes: dict[str, tuple[str, str]] = {}
    for item in items:
        parts = item.split(":")
        if len(parts) < 2:
            continue
        host, target = parts[0], parts[1]
        mode = parts[2] if len(parts) >= 3 else ""
        volumes[host] = (target, mode)
    return volumes


def _parse_entrypoint(block: str) -> list[str] | None:
    for line in block.splitlines():
        match = re.match(r"^\s*entrypoint:\s*(.+?)\s*$", line)
        if not match:
            continue
        try:
            value = json.loads(match.group(1))
        except json.JSONDecodeError:
            return None
        if isinstance(value, list):
            return [str(part) for part in value]
        return None
    return None


def _exposes_port(block: str, port: int) -> bool:
    for item in _block_list(block, "ports"):
        container_port = item.rsplit(":", 1)[-1].split("/", 1)[0].strip()
        if container_port == str(port):
            return True
    return False


def _has_ro(mode: str) -> bool:
    return _RO in {part.strip() for part in mode.split(",") if part.strip()}


def check_pins(root: Path, report: Report) -> None:
    for label, relative, pattern in _PIN_SOURCES:
        text = _read(root, relative)
        if text is None:
            report.pins[label] = None
            report.fail(f"缺少 {relative}")
            continue
        found = pattern.search(text)
        value = found.group(1).strip() if found else None
        report.pins[label] = value
        if value is None:
            report.fail(f"{relative} 里没找到钉")
        elif value.lower() in FLOATING or not SHA_RE.fullmatch(value):
            report.fail(f"{relative} 的钉不是 40 位小写十六进制：{value}")

    values = {label: value for label, value in report.pins.items() if value}
    if len(values) == len(_PIN_SOURCES) and len(set(values.values())) > 1:
        detail = "、".join(f"{label}={value}" for label, value in values.items())
        report.fail(f"四处钉不一致：{detail}")


def check_hooks(root: Path, report: Report) -> None:
    for name in _HOOKS:
        if not (root / _HOOK_DIR / name).is_file():
            report.fail(f"缺少钩子文件 {_HOOK_DIR}/{name}")


def _check_readonly_mount(
    report: Report,
    volumes: dict[str, tuple[str, str]],
    *,
    host: str,
    expected_target: str,
) -> str | None:
    """校验一个只读 bind mount 的 source→target→:ro（缺挂载返回 None）。"""
    mount = volumes.get(host)
    if mount is None:
        report.fail(f"dsa 服务缺只读挂载 {host}:{expected_target}:{_RO}")
        return None
    target, mode = mount
    if target != expected_target:
        report.fail(f"dsa 服务里 {host} 挂到 {target}，应为 {expected_target}")
    if not _has_ro(mode):
        report.fail(f"dsa 服务里 {host}:{target} 必须只读（:{_RO}）")
    return target


def check_compose(root: Path, report: Report) -> None:
    text = _read(root, _COMPOSE)
    if text is None:
        report.fail(f"缺少 {_COMPOSE}")
        return

    block = _service_block(text, "dsa")
    if block is None:
        report.fail(f"{_COMPOSE} 找不到 dsa 服务")
        return
    env = _parse_env(_block_list(block, "environment"))
    volumes = _parse_volumes(_block_list(block, "volumes"))

    # 六个钩子与单文件 manifest 都只从 services.dsa.volumes 解析：
    # 整文件子串匹配会被注释行或误挂到 app 服务骗过去。
    for name, target in _HOOKS.items():
        _check_readonly_mount(
            report,
            volumes,
            host=f"./{_HOOK_DIR}/{name}",
            expected_target=target,
        )

    # 单文件只读挂载：quant_evidence.yaml 与 dsa_bootstrap.py。
    mount_targets: dict[str, str | None] = {}
    for name, (host, expected_target) in _SINGLE_FILE_MOUNTS.items():
        mount_targets[name] = _check_readonly_mount(
            report,
            volumes,
            host=host,
            expected_target=expected_target,
        )

    # quant_evidence.yaml 挂载 ↔ TSP_QUANT_EVIDENCE_FILE（成对且同路径）。
    expected_evidence = _ENV_PAIRS["TSP_QUANT_EVIDENCE_FILE"]
    evidence_env = env.get("TSP_QUANT_EVIDENCE_FILE")
    if evidence_env is None:
        report.fail(f"dsa 服务缺环境变量 TSP_QUANT_EVIDENCE_FILE={expected_evidence}")
    elif evidence_env != expected_evidence:
        report.fail(f"TSP_QUANT_EVIDENCE_FILE={evidence_env}，应为 {expected_evidence}")

    # dsa_bootstrap.py 挂载 ↔ entrypoint（同一路径）。
    entrypoint = _parse_entrypoint(block)
    if entrypoint is None:
        report.fail(f"dsa 服务缺 entrypoint: {json.dumps(_ENTRYPOINT)}")
    elif entrypoint != _ENTRYPOINT:
        report.fail(f"dsa entrypoint 为 {entrypoint}，应为 {_ENTRYPOINT}")
    elif mount_targets.get("dsa_bootstrap.py") != entrypoint[-1]:
        report.fail(
            "dsa_bootstrap.py 挂载目标 "
            f"{mount_targets.get('dsa_bootstrap.py')} 与 entrypoint {entrypoint[-1]} 不一致"
        )

    # ENV_FILE ↔ ./.env:/app/config/.env（需要可写，不能 :ro）。
    expected_env_file = _ENV_PAIRS["ENV_FILE"]
    env_file = env.get("ENV_FILE")
    if env_file is None:
        report.fail(f"dsa 服务缺环境变量 ENV_FILE={expected_env_file}")
    elif env_file != expected_env_file:
        report.fail(f"ENV_FILE={env_file}，应为 {expected_env_file}")
    env_mount = volumes.get(_ENV_HOST_MOUNT)
    if env_mount is None:
        report.fail(f"dsa 服务缺单文件挂载 {_ENV_HOST_MOUNT}:{expected_env_file}")
    else:
        target, mode = env_mount
        if target != expected_env_file:
            report.fail(f"{_ENV_HOST_MOUNT} 挂到 {target}，应为 {expected_env_file}")
        if _has_ro(mode):
            report.fail(f"{_ENV_HOST_MOUNT}:{target} 不能只读（ENV_FILE 需要可写）")
        elif env_file is not None and env_file != target:
            report.fail(f"ENV_FILE={env_file} 与 .env 挂载目标 {target} 不一致")

    # INDUSTRY_MAP_FILES ↔ ext_hy_ths 只读挂载目录。
    expected_industry = _ENV_PAIRS["INDUSTRY_MAP_FILES"]
    expected_industry_dir = expected_industry.rsplit("/", 1)[0]
    industry_env = env.get("INDUSTRY_MAP_FILES")
    if industry_env is None:
        report.fail(f"dsa 服务缺环境变量 INDUSTRY_MAP_FILES={expected_industry}")
    elif industry_env != expected_industry:
        report.fail(f"INDUSTRY_MAP_FILES={industry_env}，应为 {expected_industry}")
    industry_mount = volumes.get(_INDUSTRY_HOST_MOUNT)
    if industry_mount is None:
        report.fail(
            f"dsa 服务缺只读目录挂载 {_INDUSTRY_HOST_MOUNT}:{expected_industry_dir}:{_RO}"
        )
    else:
        target, mode = industry_mount
        if target != expected_industry_dir:
            report.fail(
                f"INDUSTRY_MAP_FILES 应与 {_INDUSTRY_HOST_MOUNT} 挂载目录 "
                f"{expected_industry_dir} 配对；当前挂到 {target}"
            )
        if not _has_ro(mode):
            report.fail(f"{_INDUSTRY_HOST_MOUNT}:{target} 必须只读（:{_RO}）")
        if industry_env is not None and target == expected_industry_dir:
            parent = industry_env.rsplit("/", 1)[0] if "/" in industry_env else ""
            if parent != target:
                report.fail(f"INDUSTRY_MAP_FILES={industry_env} 不在挂载目录 {target} 下")

    # TSP_NEWS_BASE_URL ↔ compose 内网 app 服务 3018 端口。
    expected_news = _ENV_PAIRS["TSP_NEWS_BASE_URL"]
    news_url = env.get("TSP_NEWS_BASE_URL")
    if news_url is None:
        report.fail(f"dsa 服务缺环境变量 TSP_NEWS_BASE_URL={expected_news}")
    elif news_url.rstrip("/") != expected_news:
        report.fail(f"TSP_NEWS_BASE_URL={news_url}，应为 {expected_news}")
    app_block = _service_block(text, _NEWS_APP_SERVICE)
    if app_block is None:
        report.fail(f"TSP_NEWS_BASE_URL 配对失败：{_COMPOSE} 找不到 {_NEWS_APP_SERVICE} 服务")
    elif not _exposes_port(app_block, _NEWS_APP_PORT):
        report.fail(
            f"TSP_NEWS_BASE_URL 配对失败：{_NEWS_APP_SERVICE} 服务未声明容器端口 {_NEWS_APP_PORT}"
        )


def run(root: Path = ROOT) -> Report:
    report = Report()
    check_pins(root, report)
    check_hooks(root, report)
    check_compose(root, report)
    return report


def is_sensitive_key(key: str) -> bool:
    upper = key.strip().upper()
    return any(token in upper for token in _SENSITIVE_KEY_TOKENS)


def redact_text(text: str) -> str:
    """对任意诊断文本做兜底脱敏，防止密钥、Token 或 Webhook 凭据回显。"""
    sanitized = str(text)
    sanitized = _SECRET_TEXT_PATTERNS[0].sub(r"\1<REDACTED>", sanitized)
    sanitized = _SECRET_TEXT_PATTERNS[1].sub(r"\1<REDACTED>", sanitized)
    sanitized = _SECRET_TEXT_PATTERNS[2].sub(r"\1<REDACTED>:<REDACTED>@", sanitized)
    sanitized = _SECRET_TEXT_PATTERNS[3].sub("<REDACTED>", sanitized)
    return sanitized


def _sanitize_url_for_doctor(raw_url: str) -> str:
    text = raw_url.strip()
    if not text:
        return "unset"
    try:
        parts = urlsplit(text)
    except ValueError:
        return "<REDACTED>"
    if not parts.scheme or not parts.hostname:
        return "<REDACTED>"
    host = parts.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = f":{parts.port}" if parts.port is not None else ""
    return f"{parts.scheme}://{host}{port}"


def redact_env_value(key: str, value: str | None) -> str:
    """将环境变量转成脱敏状态摘要：绝不输出敏感键原文。"""
    text = (value or "").strip()
    if not text:
        return "unset"
    if is_sensitive_key(key):
        return f"configured(redacted,len={len(text)})"
    if key.strip().upper().endswith("_URL"):
        return _sanitize_url_for_doctor(text)
    return redact_text(text)


def _parse_dotenv_keys(path: Path) -> dict[str, str]:
    """只读解析 .env 键值用于脱敏存在性检查，不修改环境、不回显原文。"""
    if not path.is_file():
        return {}
    result: dict[str, str] = {}
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        if key:
            result[key] = _strip_quotes(value.strip())
    return result


def _file_sha256_lf(path: Path) -> str:
    raw = path.read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(raw).hexdigest()


def check_templates(root: Path) -> dict[str, Any]:
    """校验 vendor/daily_stock_analysis/templates/ 完整性与 Dockerfile.tsp 打包覆盖。"""
    vendor_root = root / _VENDOR_DIR
    templates_dir = vendor_root / "templates"
    errors: list[str] = []
    present: list[str] = []
    missing: list[str] = []

    if not templates_dir.is_dir():
        errors.append(f"缺少模板目录 {_VENDOR_DIR}/templates/")
        missing = list(_REQUIRED_TEMPLATES)
    else:
        for rel in _REQUIRED_TEMPLATES:
            target = vendor_root / rel
            if not target.is_file():
                missing.append(rel)
                errors.append(f"缺少必备模板 {_VENDOR_DIR}/{rel}")
                continue
            try:
                text = target.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                errors.append(f"模板不可读或非 UTF-8：{_VENDOR_DIR}/{rel}")
                continue
            if not text.strip():
                errors.append(f"模板文件为空：{_VENDOR_DIR}/{rel}")
                continue
            present.append(rel)

    dockerfile_path = vendor_root / "Dockerfile.tsp"
    dockerfile_copies_templates = False
    if not dockerfile_path.is_file():
        errors.append(f"缺少 {_VENDOR_DIR}/Dockerfile.tsp")
    else:
        docker_text = _read(root, f"{_VENDOR_DIR}/Dockerfile.tsp") or ""
        for line in docker_text.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if re.match(r"^COPY\s+\.\s+\.\s*$", stripped) or re.match(
                r"^COPY\s+templates/?\s+\.?/?templates/?\s*$", stripped
            ):
                dockerfile_copies_templates = True
                break
        if not dockerfile_copies_templates:
            errors.append(f"{_VENDOR_DIR}/Dockerfile.tsp 未显式复制 templates/（缺少 COPY . . 或 COPY templates/）")

    return {
        "ok": not errors,
        "required_count": len(_REQUIRED_TEMPLATES),
        "present": present,
        "missing": missing,
        "dockerfile_copies_templates": dockerfile_copies_templates,
        "errors": errors,
    }


def _list_vendor_disk_files(vendor_root: Path) -> list[str]:
    """枚举 vendor 目录在盘上的全部文件（仅跳过 Python 运行期缓存）。"""
    if not vendor_root.is_dir():
        return []
    found: list[str] = []
    for path in sorted(vendor_root.rglob("*")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(vendor_root).parts
        if any(part in _IGNORED_VENDOR_DIRS for part in rel_parts):
            continue
        rel = path.relative_to(vendor_root).as_posix()
        if rel.endswith(_IGNORED_VENDOR_SUFFIXES):
            continue
        found.append(rel)
    return found


def check_vendor_baseline(
    root: Path,
    *,
    baseline_path: Path | None = None,
) -> dict[str, Any]:
    """离线校验钉死提交下 vendor 全树基线（7 独有 + 25 补丁 + 459 未改上游文件）。

    强制规则：
    - 任一条目 ``sha256_lf`` 为空或非 64 位小写十六进制即直接判 FAIL（绝不静默跳过）；
    - 校验全树文件集合：清单外新增文件、任意文件缺失或哈希漂移（含非补丁上游文件）均判 FAIL。
    """
    target_baseline = baseline_path or (root / _BASELINE_RELATIVE)
    errors: list[str] = []
    empty_result: dict[str, Any] = {
        "ok": False,
        "baseline_file": str(target_baseline.name),
        "upstream_commit": None,
        "expected_total": 0,
        "expected_unique": _EXPECTED_UNIQUE_COUNT,
        "expected_modified": _EXPECTED_MODIFIED_COUNT,
        "expected_unmodified": 0,
        "unique_ok": 0,
        "modified_ok": 0,
        "unmodified_ok": 0,
        "missing_unique": [],
        "drifted_unique": [],
        "missing_modified": [],
        "drifted_modified": [],
        "missing_unmodified": [],
        "drifted_unmodified": [],
        "unexpected_files": [],
        "invalid_hashes": [],
        "errors": [],
    }
    if not target_baseline.is_file():
        empty_result["errors"] = [f"缺少 vendor 补丁基线清单 {_BASELINE_RELATIVE}"]
        return empty_result

    try:
        baseline = json.loads(target_baseline.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        empty_result["errors"] = [f"vendor 补丁基线 JSON 解析失败：{exc}"]
        return empty_result

    upstream_commit = str(baseline.get("upstream_commit") or "").strip()
    if not SHA_RE.fullmatch(upstream_commit):
        errors.append(f"基线 upstream_commit 不是 40 位小写十六进制：{upstream_commit}")

    unique_entries = baseline.get("unique_files") if isinstance(baseline.get("unique_files"), list) else []
    modified_entries = baseline.get("modified_files") if isinstance(baseline.get("modified_files"), list) else []
    unmodified_raw = baseline.get("unmodified_files")
    if not isinstance(unmodified_raw, dict):
        errors.append("基线缺少 unmodified_files 全树哈希映射，无法执行非补丁上游文件防漂移校验")
        unmodified_map: dict[str, Any] = {}
    else:
        unmodified_map = unmodified_raw

    if len(unique_entries) != _EXPECTED_UNIQUE_COUNT:
        errors.append(f"基线独有文件数应为 {_EXPECTED_UNIQUE_COUNT}，实际 {len(unique_entries)}")
    if len(modified_entries) != _EXPECTED_MODIFIED_COUNT:
        errors.append(f"基线本地补丁文件数应为 {_EXPECTED_MODIFIED_COUNT}，实际 {len(modified_entries)}")

    vendor_root = root / _VENDOR_DIR
    missing_unique: list[str] = []
    drifted_unique: list[str] = []
    missing_modified: list[str] = []
    drifted_modified: list[str] = []
    missing_unmodified: list[str] = []
    drifted_unmodified: list[str] = []
    invalid_hashes: list[str] = []
    seen_paths: set[str] = set()

    def _check_entry(
        rel: str,
        raw_sha: Any,
        *,
        label: str,
        missing_bucket: list[str],
        drifted_bucket: list[str],
    ) -> bool:
        if not rel:
            invalid_hashes.append(f"{label}:<empty_path>")
            errors.append(f"基线存在空路径条目（{label}）")
            return False
        if rel in seen_paths:
            errors.append(f"基线存在重复路径条目：{_VENDOR_DIR}/{rel}")
            return False
        seen_paths.add(rel)
        expected_sha = str(raw_sha or "").strip().lower() if isinstance(raw_sha, str) else ""
        if not expected_sha or not SHA256_RE.fullmatch(expected_sha):
            invalid_hashes.append(rel)
            errors.append(f"基线条目 sha256_lf 缺失或格式非法：{_VENDOR_DIR}/{rel}")
            return False
        fpath = vendor_root / rel
        if not fpath.is_file():
            missing_bucket.append(rel)
            errors.append(f"缺失{label} vendor 文件：{_VENDOR_DIR}/{rel}")
            return False
        actual_sha = _file_sha256_lf(fpath)
        if actual_sha != expected_sha:
            drifted_bucket.append(rel)
            errors.append(f"{label} vendor 文件发生漂移：{_VENDOR_DIR}/{rel}")
            return False
        return True

    unique_ok = 0
    for entry in unique_entries:
        rel = str(entry.get("path") or "").strip() if isinstance(entry, dict) else ""
        raw_sha = entry.get("sha256_lf") if isinstance(entry, dict) else None
        if _check_entry(rel, raw_sha, label="本仓独有", missing_bucket=missing_unique, drifted_bucket=drifted_unique):
            unique_ok += 1

    modified_ok = 0
    for entry in modified_entries:
        rel = str(entry.get("path") or "").strip() if isinstance(entry, dict) else ""
        raw_sha = entry.get("sha256_lf") if isinstance(entry, dict) else None
        if _check_entry(rel, raw_sha, label="本地补丁", missing_bucket=missing_modified, drifted_bucket=drifted_modified):
            modified_ok += 1

    unmodified_ok = 0
    for rel_key, raw_sha in sorted(unmodified_map.items()):
        rel = str(rel_key or "").strip()
        if _check_entry(rel, raw_sha, label="未改上游", missing_bucket=missing_unmodified, drifted_bucket=drifted_unmodified):
            unmodified_ok += 1

    expected_total_decl = baseline.get("expected_total_files")
    expected_total = len(unique_entries) + len(modified_entries) + len(unmodified_map)
    if expected_total_decl is not None and (
        isinstance(expected_total_decl, bool) or expected_total_decl != expected_total
    ):
        errors.append(
            f"基线 expected_total_files ({expected_total_decl}) 与条目总数 ({expected_total}) 不一致"
        )

    disk_files = _list_vendor_disk_files(vendor_root)
    unexpected_files = [rel for rel in disk_files if rel not in seen_paths]
    for rel in unexpected_files:
        errors.append(f"检测到基线外未登记 vendor 文件：{_VENDOR_DIR}/{rel}")

    return {
        "ok": not errors,
        "baseline_file": _BASELINE_RELATIVE,
        "upstream_commit": upstream_commit,
        "expected_total": expected_total,
        "expected_unique": len(unique_entries),
        "expected_modified": len(modified_entries),
        "expected_unmodified": len(unmodified_map),
        "unique_ok": unique_ok,
        "modified_ok": modified_ok,
        "unmodified_ok": unmodified_ok,
        "missing_unique": missing_unique,
        "drifted_unique": drifted_unique,
        "missing_modified": missing_modified,
        "drifted_modified": drifted_modified,
        "missing_unmodified": missing_unmodified,
        "drifted_unmodified": drifted_unmodified,
        "unexpected_files": unexpected_files,
        "invalid_hashes": invalid_hashes,
        "errors": errors,
    }


def doctor(
    root: Path = ROOT,
    *,
    env: Mapping[str, str] | None = None,
    baseline_path: Path | None = None,
) -> dict[str, Any]:
    """离线脱敏环境与集成健康自检（零外网请求、严禁输出任何敏感原文）。"""
    errors: list[str] = []
    warnings: list[str] = []

    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    py_ok = sys.version_info >= (3, 10)
    if not py_ok:
        errors.append(f"Python 版本过低：{py_ver}（要求 >= 3.10）")
    deps_core = {name: (importlib.util.find_spec(name) is not None) for name in _DOCTOR_CORE_DEPS}
    deps_opt = {name: (importlib.util.find_spec(name) is not None) for name in _DOCTOR_OPTIONAL_DEPS}
    missing_core_deps = [name for name, ok in deps_core.items() if not ok]
    if missing_core_deps:
        warnings.append(f"当前解释器缺少可选运行库（如在非 backend venv 下运行可忽略）：{', '.join(missing_core_deps)}")

    pin_report = run(root)
    if not pin_report.ok:
        errors.extend(pin_report.errors)

    required_paths = (
        _HOOK_DIR,
        _VENDOR_DIR,
        f"{_VENDOR_DIR}/Dockerfile.tsp",
        "docs/dsa-upgrade.md",
        "docs/dsa-integration.md",
        _COMPOSE,
    )
    missing_paths = [rel for rel in required_paths if not (root / rel).exists()]
    for rel in missing_paths:
        errors.append(f"缺少关键目录或文件：{rel}")

    dotenv_path = root / ".env"
    dotenv_map = _parse_dotenv_keys(dotenv_path)
    active_env = os.environ if env is None else env
    redacted_config: dict[str, str] = {}
    for key in _DOCTOR_ENV_KEYS:
        raw_val = active_env.get(key)
        if not (raw_val or "").strip():
            raw_val = dotenv_map.get(key)
        redacted_config[key] = redact_env_value(key, raw_val)
    extra_sensitive_present = sorted(
        key
        for key in set(dotenv_map) | set(active_env)
        if is_sensitive_key(key) and key not in _DOCTOR_ENV_KEYS and str(active_env.get(key) or dotenv_map.get(key) or "").strip()
    )

    templates_result = check_templates(root)
    if not templates_result["ok"]:
        errors.extend(templates_result["errors"])

    baseline_result = check_vendor_baseline(root, baseline_path=baseline_path)
    if not baseline_result["ok"]:
        errors.extend(baseline_result["errors"])

    missing_bridge = [name for name in _BRIDGE_MODULES if not (root / _HOOK_DIR / name).is_file()]
    for name in missing_bridge:
        errors.append(f"缺少桥接模块：{_HOOK_DIR}/{name}")
    pinned_values = {v for v in pin_report.pins.values() if v}
    baseline_commit = baseline_result.get("upstream_commit")
    if len(pinned_values) == 1 and baseline_commit and next(iter(pinned_values)) != baseline_commit:
        errors.append(
            f"vendor 补丁基线 commit ({baseline_commit}) 与四处钉 ({next(iter(pinned_values))}) 不一致"
        )

    sanitized_errors = [redact_text(msg) for msg in errors]
    sanitized_warnings = [redact_text(msg) for msg in warnings]
    overall_ok = len(sanitized_errors) == 0
    status = "fail" if not overall_ok else ("warn" if sanitized_warnings else "ok")

    return {
        "ok": overall_ok,
        "status": status,
        "offline": True,
        "redacted": True,
        "checks": {
            "python_runtime": {
                "ok": py_ok,
                "version": py_ver,
                "core_dependencies": deps_core,
                "optional_dependencies": deps_opt,
            },
            "pins_hooks_compose": {
                "ok": pin_report.ok,
                "pins": pin_report.pins,
                "error_count": len(pin_report.errors),
            },
            "directories_and_config": {
                "ok": not missing_paths,
                "missing_paths": missing_paths,
                "dotenv_present": dotenv_path.is_file(),
                "config_status": redacted_config,
                "extra_sensitive_keys_configured_count": len(extra_sensitive_present),
            },
            "templates_contract": templates_result,
            "vendor_patch_baseline": baseline_result,
            "bridge_boundary": {
                "ok": not missing_bridge,
                "checked_modules": list(_BRIDGE_MODULES),
                "missing_modules": missing_bridge,
            },
        },
        "warnings": sanitized_warnings,
        "errors": sanitized_errors,
    }


def _print_doctor_human(result: dict[str, Any]) -> None:
    checks = result["checks"]
    py_info = checks["python_runtime"]
    tpl_info = checks["templates_contract"]
    base_info = checks["vendor_patch_baseline"]
    cfg_info = checks["directories_and_config"]
    header = "OK" if result["ok"] else "FAIL"
    print(f"{header} DSA 离线脱敏自检（status={result['status']}, offline=true, redacted=true）")
    print(f"  - Python: {py_info['version']} (ok={py_info['ok']})")
    print(
        f"  - Pins/Hooks/Compose: ok={checks['pins_hooks_compose']['ok']} "
        f"(hooks={len(_HOOKS)})"
    )
    print(
        f"  - Templates: ok={tpl_info['ok']} "
        f"({len(tpl_info['present'])}/{tpl_info['required_count']}, "
        f"dockerfile_copy={tpl_info['dockerfile_copies_templates']})"
    )
    print(
        f"  - Vendor Baseline: ok={base_info['ok']} "
        f"(unique={base_info['unique_ok']}/{base_info['expected_unique']}, "
        f"modified={base_info['modified_ok']}/{base_info['expected_modified']}, "
        f"unmodified={base_info['unmodified_ok']}/{base_info['expected_unmodified']}, "
        f"unexpected={len(base_info['unexpected_files'])})"
    )
    print(
        f"  - Bridge Boundary: ok={checks['bridge_boundary']['ok']} "
        f"(modules={len(checks['bridge_boundary']['checked_modules'])})"
    )
    print(
        f"  - Config (.env present={cfg_info['dotenv_present']}, redacted): "
        + ", ".join(f"{k}={v}" for k, v in cfg_info["config_status"].items())
    )
    for warn in result["warnings"]:
        print(f"  [WARN] {warn}")
    for err in result["errors"]:
        print(f"  [ERR]  {err}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="DSA 钉一致性、钩子挂载、离线脱敏 --doctor 与 vendor 补丁基线自检（只读）"
    )
    parser.add_argument("--check", action="store_true", help="只检查四处钉、钩子与 compose manifest（默认行为）")
    parser.add_argument("--doctor", action="store_true", help="运行离线脱敏全项体检（含 templates 与 7+25 vendor 补丁基线）")
    parser.add_argument("--baseline", action="store_true", help="仅校验 7 独有 + 25 本地 vendor 补丁基线与 templates 契约")
    parser.add_argument("--root", default=str(ROOT), help="仓库根目录，默认脚本上一级")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()

    if args.doctor:
        result = doctor(root)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            _print_doctor_human(result)
        return 0 if result["ok"] else 1

    if args.baseline:
        templates_result = check_templates(root)
        baseline_result = check_vendor_baseline(root)
        ok = templates_result["ok"] and baseline_result["ok"]
        errors = [*templates_result["errors"], *baseline_result["errors"]]
        payload = {
            "ok": ok,
            "templates_contract": templates_result,
            "vendor_patch_baseline": baseline_result,
            "errors": errors,
        }
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        elif ok:
            print(
                f"OK vendor 全树基线一致（unique={baseline_result['unique_ok']}/{baseline_result['expected_unique']}, "
                f"modified={baseline_result['modified_ok']}/{baseline_result['expected_modified']}, "
                f"unmodified={baseline_result['unmodified_ok']}/{baseline_result['expected_unmodified']}, "
                f"unexpected={len(baseline_result['unexpected_files'])}, "
                f"templates={len(templates_result['present'])}/{templates_result['required_count']}）"
            )
        else:
            print("FAIL vendor 基线 / templates 校验未通过：")
            for message in errors:
                print(f"  - {message}")
        return 0 if ok else 1

    report = run(root)
    if args.json:
        payload = {"ok": report.ok, "pins": report.pins, "errors": report.errors}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif report.ok:
        pins = {value for value in report.pins.values() if value}
        print(f"OK 四处钉一致 {pins.pop()}；{len(_HOOKS)} 个钩子与 sidecar manifest 齐全且已挂载")
    else:
        print("FAIL DSA 钉 / 钩子自检未通过：")
        for message in report.errors:
            print(f"  - {message}")
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
