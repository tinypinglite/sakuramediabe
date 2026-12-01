"""后端架构边界守卫测试。

用静态 AST 检查锁死单向分层约束，避免回退到循环导入、多继承门面或 import 期副作用：
- Layer 0 (`common`, `i18n`): 零上层依赖（`common` 中读配置的薄设施允许依赖 `config`）。
- Layer 1 (`config`): 零向上依赖（不导入 `model`/`schema`/`service`/`plugins`/`api`/`scheduler`/`start`）。
- Layer 2 (`model`): 只依赖 `common`/`config`，不向上依赖 `schema`/`service`/`api` 等。
- `api` / `start`: 顶层入口，下层禁止反向导入 `src.api.*` 或 `src.start.*`。
- `service`: 只可引用 `src.scheduler.contracts`，不可反向依赖 `scheduler.registry`/`worker`。
- 禁止 `service/` 中再引入多继承内部门面类；禁止 `scheduler/registry.py` 在 import 期执行插件加载。
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest

SRC_ROOT = Path("src")
MIGRATIONS_DIR = SRC_ROOT / "start" / "migrations"


def _iter_src_files(subdir: Path | None = None) -> list[Path]:
    root = subdir or SRC_ROOT
    return [
        path
        for path in sorted(root.rglob("*.py"))
        if MIGRATIONS_DIR not in path.parents
    ]


def _imported_src_modules(path: Path) -> list[tuple[int, str]]:
    """收集文件内所有（含函数内懒导入）的 `src.*` 导入目标。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("src"):
            hits.append((node.lineno, node.module))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("src"):
                    hits.append((node.lineno, alias.name))
    return hits


def _matches_prefix(module: str, forbidden: tuple[str, ...]) -> bool:
    return any(module == prefix or module.startswith(f"{prefix}.") for prefix in forbidden)


def _check_forbidden_imports(
    subdir: Path,
    forbidden: tuple[str, ...],
    *,
    allowed: tuple[str, ...] = (),
) -> list[str]:
    violations: list[str] = []
    for path in _iter_src_files(subdir):
        for lineno, module in _imported_src_modules(path):
            if _matches_prefix(module, allowed):
                continue
            if _matches_prefix(module, forbidden):
                violations.append(f"{path}:{lineno}: 禁止导入 {module}")
    return violations


_UPWARD_ABOVE_MODEL = (
    "src.schema",
    "src.service",
    "src.api",
    "src.scheduler",
    "src.start",
    "src.plugins",
    "src.metadata",
)


@pytest.mark.parametrize(
    ("subdir", "forbidden", "allowed"),
    [
        ("i18n", ("src.config", "src.model", *_UPWARD_ABOVE_MODEL), ()),
        ("common", ("src.model", "src.i18n", *_UPWARD_ABOVE_MODEL), ()),
        ("config", ("src.model", *_UPWARD_ABOVE_MODEL), ()),
        ("model", _UPWARD_ABOVE_MODEL, ()),
        ("service", ("src.scheduler",), ("src.scheduler.contracts",)),
        ("service/catalog", ("src.service.transfers", "src.schema.transfers"), ()),
        (
            "service/system",
            (
                "src.service.transfers.downloads.search_service",
                "src.service.transfers.downloads.indexer_settings_service",
            ),
            (),
        ),
    ],
    ids=[
        "i18n",
        "common",
        "config",
        "model",
        "service-scheduler",
        "catalog-transfers",
        "system-downloads",
    ],
)
def test_layer_import_boundaries(
    subdir: str, forbidden: tuple[str, ...], allowed: tuple[str, ...]
) -> None:
    violations = _check_forbidden_imports(SRC_ROOT / subdir, forbidden, allowed=allowed)
    assert not violations, "\n".join(violations)


@pytest.mark.parametrize("entrypoint", ("api", "start"))
def test_top_level_entrypoints_are_not_imported_from_below(entrypoint: str) -> None:
    entrypoint_dir = SRC_ROOT / entrypoint
    prefix = f"src.{entrypoint}"
    violations = [
        f"{path}:{lineno}: 非 {entrypoint} 模块禁止导入 {module}"
        for path in _iter_src_files()
        if entrypoint_dir not in path.parents
        for lineno, module in _imported_src_modules(path)
        if _matches_prefix(module, (prefix,))
    ]
    assert not violations, "\n".join(violations)


def test_scheduler_registry_does_not_load_plugins_at_import_time() -> None:
    registry_path = SRC_ROOT / "scheduler" / "registry.py"
    tree = ast.parse(registry_path.read_text(encoding="utf-8"))
    top_level_calls: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call):
                func = sub.func
                name = (
                    func.id
                    if isinstance(func, ast.Name)
                    else (func.attr if isinstance(func, ast.Attribute) else "")
                )
                if name in {"load_enabled_plugins", "bootstrap_plugins"}:
                    top_level_calls.append(f"{registry_path}:{sub.lineno}: {name}()")
    assert not top_level_calls, "禁止在 import 期加载插件:\n" + "\n".join(top_level_calls)


def _module_name(path: Path) -> str:
    parts = path.with_suffix("").parts
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def test_common_init_has_no_eager_submodule_imports() -> None:
    """防止 src/common/__init__.py 与 src/service/catalog/__init__.py 急切导入引发循环依赖。"""
    for init_path in (
        SRC_ROOT / "common" / "__init__.py",
        SRC_ROOT / "service" / "__init__.py",
        SRC_ROOT / "service" / "catalog" / "__init__.py",
    ):
        tree = ast.parse(init_path.read_text(encoding="utf-8"))
        eager_imports = [
            f"{init_path}:{node.lineno}"
            for node in tree.body
            if isinstance(node, ast.ImportFrom)
            and (node.level > 0 or (node.module or "").startswith("src."))
        ]
        assert not eager_imports, f"{init_path} 禁止顶层急切导入子模块:\n" + "\n".join(
            eager_imports
        )


def test_movie_query_service_does_not_import_collections_or_discovery() -> None:
    """影片只读查询服务不得依赖 collections / discovery，防止循环依赖回归。"""
    path = SRC_ROOT / "service" / "catalog" / "movie_query_service.py"
    violations = [
        f"{path}:{lineno}: 禁止导入 {module}"
        for lineno, module in _imported_src_modules(path)
        if _matches_prefix(module, ("src.service.collections", "src.service.discovery"))
    ]
    assert not violations, "\n".join(violations)


def test_service_layer_has_no_internal_multi_inheritance_facades() -> None:
    """禁止在 service 层用多继承拼装 God Facade（历史曾引发 MRO 同名方法 500）。"""
    facades: list[str] = []
    for path in _iter_src_files(SRC_ROOT / "service"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        candidates = [
            node.name
            for node in tree.body
            if isinstance(node, ast.ClassDef) and len(node.bases) >= 2
        ]
        if not candidates:
            continue
        module = importlib.import_module(_module_name(path))
        for name in candidates:
            klass = getattr(module, name, None)
            if not isinstance(klass, type):
                continue
            bases = [base for base in klass.__mro__[1:] if base is not object]
            if len(bases) >= 2 and all(base.__module__.startswith("src.") for base in bases):
                facades.append(f"{klass.__module__}.{klass.__name__}")
    assert not facades, "禁止新增多继承 service 门面:\n" + "\n".join(facades)
