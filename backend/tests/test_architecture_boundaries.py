"""架构边界守卫: jobs/services 不得反向依赖 app.api。

新增守卫的目的: 历史上 jobs / services 里用函数内延迟 import 绕开循环依赖,
把业务状态留在 API 模块里。这里用 AST 扫描所有函数体与模块顶层, 防止回流。
"""
from __future__ import annotations

import ast
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
LOWER_LAYERS = (APP_DIR / "jobs", APP_DIR / "services")


def _is_app_api_module(module: str | None) -> bool:
    return bool(module) and (module == "app.api" or module.startswith("app.api."))


def _import_violations(source: str, filename: str = "<memory>") -> list[str]:
    tree = ast.parse(source, filename=filename)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_app_api_module(alias.name):
                    violations.append(f"{filename}:{node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if _is_app_api_module(module):
                violations.append(f"{filename}:{node.lineno}: from {module} import ...")
            elif module == "app" and any(alias.name == "api" for alias in node.names):
                violations.append(f"{filename}:{node.lineno}: from app import api")

    # 动态 import 仅匹配最常见的 importlib.import_module("app.api...") 字面量。
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_import_module = (
            isinstance(func, ast.Attribute)
            and func.attr == "import_module"
            and isinstance(func.value, ast.Name)
            and func.value.id == "importlib"
        ) or (isinstance(func, ast.Name) and func.id == "import_module")
        if not is_import_module or not node.args:
            continue
        arg = node.args[0]
        if (
            isinstance(arg, ast.Constant)
            and isinstance(arg.value, str)
            and _is_app_api_module(arg.value)
        ):
            violations.append(f"{filename}:{node.lineno}: import_module({arg.value!r})")
    return violations


def test_ast_scanner_detects_top_level_and_nested_app_api_imports() -> None:
    source = (
        "from app.api.data import invalidate_data_cache\n"
        "import app.api.regime\n"
        "def lazy():\n"
        "    from app.api.overview import invalidate_overview_cache\n"
        "    from app import api\n"
        "    import importlib\n"
        "    importlib.import_module('app.api.ext_data')\n"
    )
    violations = _import_violations(source, "sample.py")

    assert len(violations) == 5, violations
    assert any("from app.api.data" in item for item in violations)
    assert any("import app.api.regime" in item for item in violations)
    assert any("from app.api.overview" in item for item in violations)
    assert any("from app import api" in item for item in violations)
    assert any("import_module('app.api.ext_data')" in item for item in violations)


def test_ast_scanner_ignores_comments_and_services_imports() -> None:
    source = (
        "# from app.api.data import invalidate_data_cache\n"
        "from app.services.data_status_cache import invalidate_data_cache\n"
        "import app.services.overview_cache\n"
    )
    assert _import_violations(source, "sample.py") == []


def test_jobs_and_services_never_import_app_api() -> None:
    violations: list[str] = []
    scanned = 0
    for layer in LOWER_LAYERS:
        for path in sorted(layer.rglob("*.py")):
            scanned += 1
            rel = path.relative_to(APP_DIR).as_posix()
            violations.extend(
                _import_violations(path.read_text(encoding="utf-8"), rel)
            )

    assert scanned > 0
    assert violations == [], (
        "jobs/services 不得反向 import app.api (顶层或函数内延迟导入都不允许):\n"
        + "\n".join(violations)
    )
