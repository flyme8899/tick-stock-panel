"""N1：compose 的 dsa 服务必须把钩子都只读挂进容器。

``dsa_bootstrap.py`` 用 ``Path(__file__).with_name("<hook>.py")`` 找钩子，
容器里 ``/opt/tsp/`` 只有显式挂进去的文件。少挂一行，容器内就走「未找到」
分支——那是显式跳过，不是装载成功，也就等于该钩子在生产里从未生效。

本拍选的是**选项 A**（补挂载），所以这里直接断言六个钩子与完整 sidecar manifest 都在。
"""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_COMPOSE = _ROOT / "docker-compose.yml"
_SCRIPT = _ROOT / "scripts" / "dsa_upgrade_check.py"
_HOOK_DIR = "backend/app/custom/dsa"

_HOOKS = {
    "quant_evidence.py": "/opt/tsp/quant_evidence.py",
    "news_bridge.py": "/opt/tsp/news_bridge.py",
    "etf_job.py": "/opt/tsp/etf_job.py",
    "fund_flow_bridge.py": "/opt/tsp/fund_flow_bridge.py",
    "analysis_bridge.py": "/opt/tsp/analysis_bridge.py",
    "json_finite.py": "/opt/tsp/json_finite.py",
}


@pytest.fixture(scope="module")
def compose_text() -> str:
    return _COMPOSE.read_text(encoding="utf-8")


@pytest.mark.parametrize("name,target", sorted(_HOOKS.items()))
def test_dsa_service_mounts_hook(compose_text: str, name: str, target: str) -> None:
    volumes = _dsa_volumes(compose_text)
    host = f"./{_HOOK_DIR}/{name}"

    assert host in volumes, f"dsa 服务缺挂载：{host}"
    mounted_target, mode = volumes[host]
    assert mounted_target == target, f"{host} 挂到 {mounted_target}，应为 {target}"
    assert "ro" in {part.strip() for part in mode.split(",") if part.strip()}, mode


def test_fund_flow_bridge_mount_is_present(compose_text: str) -> None:
    """N1 专项：资金进出桥是这拍新补的挂载，单独按住。"""
    volumes = _dsa_volumes(compose_text)
    host = f"./{_HOOK_DIR}/fund_flow_bridge.py"

    assert host in volumes
    assert volumes[host] == ("/opt/tsp/fund_flow_bridge.py", "ro")


def test_hooks_are_mounted_read_only(compose_text: str) -> None:
    """挂载都必须带 ``:ro``，别让容器改宿主代码。"""
    volumes = _dsa_volumes(compose_text)
    for name, target in _HOOKS.items():
        host = f"./{_HOOK_DIR}/{name}"
        assert host in volumes, f"dsa 服务缺挂载：{host}"
        mounted_target, mode = volumes[host]
        assert mounted_target == target
        assert "ro" in {part.strip() for part in mode.split(",") if part.strip()}, mode


def test_dsa_service_keeps_bootstrap_entrypoint(compose_text: str) -> None:
    """挂了钩子却换掉 entrypoint 等于白挂。"""
    assert 'entrypoint: ["python", "/opt/tsp/dsa_bootstrap.py"]' in compose_text


def test_self_check_script_agrees(compose_text: str) -> None:
    """自检脚本与测试读同一份期望，避免两边各写一套挂载表。"""
    script = (_ROOT / "scripts" / "dsa_upgrade_check.py").read_text(encoding="utf-8")

    for name, target in _HOOKS.items():
        assert name in script
        assert target in script


# ===== 66 排雷：sidecar 全量 manifest 契约（纯读文件，零容器）=====

# 与 scripts/dsa_upgrade_check.py 双向同步的期望；脚本加载后再比对一遍结构。
_SINGLE_FILE_MOUNTS = {
    "dsa_bootstrap.py": (f"./{_HOOK_DIR}/dsa_bootstrap.py", "/opt/tsp/dsa_bootstrap.py"),
    "quant_evidence.yaml": (
        f"./{_HOOK_DIR}/quant_evidence.yaml",
        "/opt/tsp/quant_evidence.yaml",
    ),
}
_ENV_PAIRS = {
    "TSP_QUANT_EVIDENCE_FILE": "/opt/tsp/quant_evidence.yaml",
    "ENV_FILE": "/app/config/.env",
    "INDUSTRY_MAP_FILES": "/opt/tsp/data/ext_data/ext_hy_ths/part.parquet",
    "TSP_NEWS_BASE_URL": "http://app:3018",
}
_ENTRYPOINT = ["python", "/opt/tsp/dsa_bootstrap.py"]


@contextmanager
def _check_script() -> Iterator[object]:
    spec = importlib.util.spec_from_file_location("tsp_dsa_upgrade_check_manifest", _SCRIPT)
    assert spec is not None and spec.loader is not None, _SCRIPT
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(spec.name, None)


def _dsa_volumes(compose_text: str) -> dict[str, tuple[str, str]]:
    """按 sidecar manifest 的真实解析路径读 ``services.dsa.volumes``。"""
    with _check_script() as module:
        block = module._service_block(compose_text, "dsa")
        assert block is not None, "compose 里找不到 dsa 服务"
        return module._parse_volumes(module._block_list(block, "volumes"))


def _manifest_tree(tmp_path: Path) -> Path:
    """复制自检脚本要读的最小文件集，返回临时仓库根。"""
    root = tmp_path / "repo"
    shutil.copytree(_ROOT / _HOOK_DIR, root / _HOOK_DIR)
    for relative in (
        "vendor/daily_stock_analysis/VENDOR.md",
        "docs/dsa-integration.md",
        "THIRD_PARTY_NOTICES.md",
        "docker-compose.yml",
    ):
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(_ROOT / relative, target)
    return root


def _replace_once(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text, f"源文件里找不到片段：{old!r}"
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def test_real_repo_passes_full_sidecar_manifest_check() -> None:
    with _check_script() as module:
        report = module.run(_ROOT)

    assert report.ok is True, report.errors
    assert report.errors == []


def test_self_check_manifest_tables_match_this_test() -> None:
    with _check_script() as module:
        assert module._HOOKS == _HOOKS
        assert module._SINGLE_FILE_MOUNTS == _SINGLE_FILE_MOUNTS
        assert module._ENV_PAIRS == _ENV_PAIRS
        assert module._ENTRYPOINT == _ENTRYPOINT


def test_self_check_script_text_covers_new_manifest_contract() -> None:
    script = _SCRIPT.read_text(encoding="utf-8")
    tokens = [
        *_HOOKS.keys(),
        *_SINGLE_FILE_MOUNTS,
        *_ENV_PAIRS,
        *_ENV_PAIRS.values(),
        *_ENTRYPOINT,
        "entrypoint",
    ]
    for token in tokens:
        assert token in script, f"scripts/dsa_upgrade_check.py 缺清单项：{token}"


_MISSING_COMPOSE_LINES = [
    pytest.param(
        "      - TSP_QUANT_EVIDENCE_FILE=/opt/tsp/quant_evidence.yaml\n",
        "TSP_QUANT_EVIDENCE_FILE",
        id="missing-quant-env",
    ),
    pytest.param(
        "      - ./backend/app/custom/dsa/quant_evidence.yaml:"
        "/opt/tsp/quant_evidence.yaml:ro\n",
        "quant_evidence.yaml",
        id="missing-quant-mount",
    ),
    pytest.param(
        "      - ./backend/app/custom/dsa/dsa_bootstrap.py:"
        "/opt/tsp/dsa_bootstrap.py:ro\n",
        "dsa_bootstrap.py",
        id="missing-bootstrap-mount",
    ),
    pytest.param(
        "      - ENV_FILE=/app/config/.env\n",
        "ENV_FILE",
        id="missing-env-file",
    ),
    pytest.param(
        "      - ./.env:/app/config/.env\n",
        "/app/config/.env",
        id="missing-env-mount",
    ),
    pytest.param(
        "      - ./data/ext_data/ext_hy_ths:"
        "/opt/tsp/data/ext_data/ext_hy_ths:ro\n",
        "ext_hy_ths",
        id="missing-industry-mount",
    ),
    pytest.param(
        "      - INDUSTRY_MAP_FILES=/opt/tsp/data/ext_data/ext_hy_ths/part.parquet\n",
        "INDUSTRY_MAP_FILES",
        id="missing-industry-env",
    ),
    pytest.param(
        "      - TSP_NEWS_BASE_URL=http://app:3018\n",
        "TSP_NEWS_BASE_URL",
        id="missing-news-url",
    ),
]


@pytest.mark.parametrize("line,expected", _MISSING_COMPOSE_LINES)
def test_missing_manifest_line_is_reported(
    tmp_path: Path, line: str, expected: str
) -> None:
    root = _manifest_tree(tmp_path)
    _replace_once(root / "docker-compose.yml", line, "")

    with _check_script() as module:
        report = module.run(root)

    assert report.ok is False
    assert any(expected in error for error in report.errors), report.errors


def test_commented_out_hook_mount_is_rejected(tmp_path: Path) -> None:
    """注释掉挂载行后整文件仍含该字符串，但 dsa 服务实际没挂，必须红。"""
    root = _manifest_tree(tmp_path)
    mount_line = f"      - ./{_HOOK_DIR}/fund_flow_bridge.py:/opt/tsp/fund_flow_bridge.py:ro\n"
    _replace_once(
        root / "docker-compose.yml",
        mount_line,
        f"      # {mount_line.strip()}\n",
    )

    with _check_script() as module:
        report = module.run(root)

    assert report.ok is False
    assert any("fund_flow_bridge.py" in error for error in report.errors), report.errors


def test_hook_mount_moved_to_app_service_is_rejected(tmp_path: Path) -> None:
    """把钩子行从 dsa 挪到 app：整文件仍能找到该行，但 sidecar 没挂到，必须红。"""
    root = _manifest_tree(tmp_path)
    compose = root / "docker-compose.yml"
    mount_line = f"      - ./{_HOOK_DIR}/news_bridge.py:/opt/tsp/news_bridge.py:ro\n"
    app_anchor = "      - ./.env:/app/.env:ro\n"
    _replace_once(compose, mount_line, "")
    _replace_once(compose, app_anchor, app_anchor + mount_line)

    with _check_script() as module:
        report = module.run(root)

    assert report.ok is False
    assert any("news_bridge.py" in error for error in report.errors), report.errors


_MANIFEST_MISMATCHES = [
    pytest.param(
        "      - TSP_QUANT_EVIDENCE_FILE=/opt/tsp/quant_evidence.yaml\n",
        "      - TSP_QUANT_EVIDENCE_FILE=/opt/other/quant_evidence.yaml\n",
        "TSP_QUANT_EVIDENCE_FILE",
        id="quant-env-target-mismatch",
    ),
    pytest.param(
        "      - ./backend/app/custom/dsa/quant_evidence.yaml:"
        "/opt/tsp/quant_evidence.yaml:ro\n",
        "      - ./backend/app/custom/dsa/quant_evidence.yaml:"
        "/opt/other/quant_evidence.yaml:ro\n",
        "quant_evidence.yaml",
        id="quant-mount-target-mismatch",
    ),
    pytest.param(
        "      - ./backend/app/custom/dsa/dsa_bootstrap.py:"
        "/opt/tsp/dsa_bootstrap.py:ro\n",
        "      - ./backend/app/custom/dsa/dsa_bootstrap.py:"
        "/opt/other/dsa_bootstrap.py:ro\n",
        "dsa_bootstrap.py",
        id="bootstrap-mount-target-mismatch",
    ),
    pytest.param(
        '    entrypoint: ["python", "/opt/tsp/dsa_bootstrap.py"]\n',
        '    entrypoint: ["python", "/opt/other/dsa_bootstrap.py"]\n',
        "entrypoint",
        id="bootstrap-entrypoint-mismatch",
    ),
    pytest.param(
        "      - ENV_FILE=/app/config/.env\n",
        "      - ENV_FILE=/app/.env\n",
        "ENV_FILE",
        id="env-file-env-mismatch",
    ),
    pytest.param(
        "      - ./.env:/app/config/.env\n",
        "      - ./.env:/app/config/.env:ro\n",
        "/app/config/.env",
        id="env-file-mount-readonly",
    ),
    pytest.param(
        "      - INDUSTRY_MAP_FILES=/opt/tsp/data/ext_data/ext_hy_ths/part.parquet\n",
        "      - INDUSTRY_MAP_FILES=/opt/other/part.parquet\n",
        "INDUSTRY_MAP_FILES",
        id="industry-env-outside-mount",
    ),
    pytest.param(
        "      - ./data/ext_data/ext_hy_ths:"
        "/opt/tsp/data/ext_data/ext_hy_ths:ro\n",
        "      - ./data/ext_data/ext_hy_ths:/opt/other/ext_hy_ths:ro\n",
        "INDUSTRY_MAP_FILES",
        id="industry-mount-target-mismatch",
    ),
    pytest.param(
        "      - TSP_NEWS_BASE_URL=http://app:3018\n",
        "      - TSP_NEWS_BASE_URL=http://app:9999\n",
        "TSP_NEWS_BASE_URL",
        id="news-base-url-mismatch",
    ),
    pytest.param(
        '    ports:\n      - "${HOST:-0.0.0.0}:${PORT:-3018}:3018"\n',
        '    ports:\n      - "${HOST:-0.0.0.0}:${PORT:-3018}:3019"\n',
        "3018",
        id="app-port-mismatch",
    ),
]


@pytest.mark.parametrize("old,new,expected", _MANIFEST_MISMATCHES)
def test_manifest_pairing_mismatch_is_reported(
    tmp_path: Path, old: str, new: str, expected: str
) -> None:
    root = _manifest_tree(tmp_path)
    _replace_once(root / "docker-compose.yml", old, new)

    with _check_script() as module:
        report = module.run(root)

    assert report.ok is False
    assert any(expected in error for error in report.errors), report.errors


# ===== 钩子 .py 在无顶层 app 包的 sidecar 环境可安全装载 =====

_HOOK_ENTRIES = {
    "quant_evidence.py": "render_skill_appendix",
    "news_bridge.py": "install",
    "etf_job.py": "install_import_hook",
    "fund_flow_bridge.py": "install",
    "analysis_bridge.py": "install",
    "json_finite.py": "install",
}

_IMPORT_PROBE = '''\
import importlib.util
import sys
from pathlib import Path


class _BlockApp:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "app" or fullname.startswith("app."):
            raise ModuleNotFoundError(
                f"No module named {fullname!r} (simulated DSA sidecar without app)"
            )
        return None


sys.meta_path.insert(0, _BlockApp())
hook = Path(sys.argv[1]).resolve()
spec = importlib.util.spec_from_file_location("tsp_sidecar_probe", hook)
assert spec is not None and spec.loader is not None
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
assert "app" not in sys.modules, sorted(
    name for name in sys.modules if name == "app" or name.startswith("app.")
)
attr = sys.argv[2]
assert hasattr(module, attr), f"{hook.name} 缺入口 {attr}"
print("LOADED", hook.name, attr)
'''


@pytest.mark.parametrize("name,entry", sorted(_HOOK_ENTRIES.items()))
def test_hook_loads_without_app_package_like_sidecar(
    tmp_path: Path, name: str, entry: str
) -> None:
    """sidecar 镜像没有 ``app`` 包；钩子必须能被 spec_from_file_location 装载。

    真实 sidecar 是 DSA 的 Python 环境（有 starlette，无 ``app``）。探针用
    ``python -I`` 隔离启动并阻断 ``app`` / ``app.*`` 导入，逐一装载六个钩子，
    装完断言 ``app`` 没进 ``sys.modules`` 且导出入口仍在。
    """
    hook = _ROOT / _HOOK_DIR / name
    assert hook.is_file(), f"缺钩子文件 {hook}"
    probe = tmp_path / "probe_hook_load.py"
    probe.write_text(_IMPORT_PROBE, encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-I", str(probe), str(hook), entry],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=tmp_path,
        timeout=60,
    )

    assert result.returncode == 0, (
        f"{name} 在无 app 包的 sidecar 环境装载失败：\n"
        f"stdout={result.stdout}\nstderr={result.stderr}"
    )
    assert f"LOADED {name} {entry}" in result.stdout
