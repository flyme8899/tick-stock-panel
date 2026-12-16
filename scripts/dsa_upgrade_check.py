#!/usr/bin/env python3
"""DSA 钉一致性、钩子挂载与 sidecar manifest 自检（只读，不改工作树）。

流程见 ``docs/dsa-upgrade.md``。``--check`` 是唯一模式：只读文件、只比对，
不写盘、不调 git、不起容器，重复执行结果一致，适合在开 PR 前跑一次。

检查项：

* 四处钉同值且都是 40 位小写十六进制；钉不是 ``latest`` / ``main`` /
  ``HEAD`` 之类浮动引用；
* 钩子文件齐全，且 compose 把钩子逐个只读挂进 ``/opt/tsp/``；
* ``quant_evidence.yaml`` 单文件只读挂载与 ``TSP_QUANT_EVIDENCE_FILE`` 成对；
* ``dsa_bootstrap.py`` 单文件只读挂载与 ``entrypoint`` 一致；
* ``ENV_FILE`` ↔ ``./.env:/app/config/.env``（可写单文件挂载）；
* ``INDUSTRY_MAP_FILES`` 指向 ``ext_hy_ths`` 只读挂载目录内；
* ``TSP_NEWS_BASE_URL`` 指向 compose 内网 ``app:3018``，且 ``app`` 服务声明 3018。

退出码：``0`` 全部一致，``1`` 有不一致（逐条打印原因）。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SHA_RE = re.compile(r"[0-9a-f]{40}")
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DSA 钉一致性、钩子挂载与 sidecar manifest 自检（只读）")
    parser.add_argument("--check", action="store_true", help="只检查不改动（默认行为）")
    parser.add_argument("--root", default=str(ROOT), help="仓库根目录，默认脚本上一级")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    report = run(Path(args.root).resolve())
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
