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


def _resolve_relative_module(
    module_name: str | None,
    level: int,
    target: str | None,
) -> str | None:
    """把 ``from ..api.data import x`` 按当前模块解析成绝对模块名。"""
    if not module_name or level <= 0:
        return None
    package_parts = module_name.split(".")[:-1]
    up = level - 1
    if up > len(package_parts):
        return None
    base_parts = package_parts[: len(package_parts) - up]
    if target:
        base_parts.extend(target.split("."))
    return ".".join(base_parts)


def _module_name_for(path: Path) -> str:
    rel = path.relative_to(APP_DIR.parent).with_suffix("")
    parts = list(rel.parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _import_violations(
    source: str,
    filename: str = "<memory>",
    *,
    module_name: str | None = None,
) -> list[str]:
    tree = ast.parse(source, filename=filename)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_app_api_module(alias.name):
                    violations.append(f"{filename}:{node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = _resolve_relative_module(module_name, node.level, node.module)
                display = f"{'.' * node.level}{node.module or ''}"
                if base and _is_app_api_module(base):
                    violations.append(f"{filename}:{node.lineno}: from {display} import ...")
                elif base and any(
                    alias.name != "*" and _is_app_api_module(f"{base}.{alias.name}")
                    for alias in node.names
                ):
                    violations.append(f"{filename}:{node.lineno}: from {display} import ...")
            else:
                module = node.module or ""
                if _is_app_api_module(module):
                    violations.append(f"{filename}:{node.lineno}: from {module} import ...")
                elif module == "app" and any(alias.name == "api" for alias in node.names):
                    violations.append(f"{filename}:{node.lineno}: from app import api")

    # 动态 import 匹配 importlib.import_module / __import__ 的 "app.api..." 字面量。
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
        is_dunder_import = isinstance(func, ast.Name) and func.id == "__import__"
        if not (is_import_module or is_dunder_import) or not node.args:
            continue
        arg = node.args[0]
        if (
            isinstance(arg, ast.Constant)
            and isinstance(arg.value, str)
            and _is_app_api_module(arg.value)
        ):
            call_name = "import_module" if is_import_module else "__import__"
            violations.append(f"{filename}:{node.lineno}: {call_name}({arg.value!r})")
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
        "def lazy_relative():\n"
        "    from ..api.data import x\n"
        "    from .. import api\n"
        "    __import__('app.api.regime')\n"
    )
    violations = _import_violations(
        source, "services/sample.py", module_name="app.services.sample"
    )

    assert len(violations) == 8, violations
    assert any("from app.api.data" in item for item in violations)
    assert any("import app.api.regime" in item for item in violations)
    assert any("from app.api.overview" in item for item in violations)
    assert any("from app import api" in item for item in violations)
    assert any("import_module('app.api.ext_data')" in item for item in violations)
    assert any("from ..api.data" in item for item in violations)
    assert any("from .. import ..." in item for item in violations)
    assert any("__import__('app.api.regime')" in item for item in violations)


def test_ast_scanner_ignores_comments_and_services_imports() -> None:
    source = (
        "# from app.api.data import invalidate_data_cache\n"
        "from app.services.data_status_cache import invalidate_data_cache\n"
        "import app.services.overview_cache\n"
        "from .api.data import x\n"
    )
    assert _import_violations(
        source, "services/sample.py", module_name="app.services.sample"
    ) == []


def test_jobs_and_services_never_import_app_api() -> None:
    violations: list[str] = []
    scanned: dict[str, int] = {}
    for layer in LOWER_LAYERS:
        scanned[layer.name] = 0
        for path in sorted(layer.rglob("*.py")):
            scanned[layer.name] += 1
            rel = path.relative_to(APP_DIR).as_posix()
            violations.extend(
                _import_violations(
                    path.read_text(encoding="utf-8"),
                    rel,
                    module_name=_module_name_for(path),
                )
            )

    assert scanned["jobs"] > 0
    assert scanned["services"] > 0
    assert violations == [], (
        "jobs/services 不得反向 import app.api (顶层或函数内延迟导入都不允许):\n"
        + "\n".join(violations)
    )
