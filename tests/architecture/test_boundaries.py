"""架构边界与防回归 AST 守卫测试。

通过静态 AST 扫描与模块导出检查，永久锁住 10 个子包的分层 DAG、
跨包私有符号隔离、SQLite `.conn.` 封装边界、`__all__` 规范、
配置读取安全（禁止 `cfg.get(...) or <number>` 与裸 `float(cfg.get(...))`）
以及文档/配置中的路径一致性。
"""

from __future__ import annotations

import ast
import importlib
import sys
import types
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PKG_ROOT = REPO_ROOT / "src" / "pansearch"

# 严格 10-package 分层依赖矩阵：
#   core -> parsing -> {verify, index, catalog} -> adapters -> search -> ops -> web -> cli
#   （ops 明确禁止依赖 adapters；parsing 明确禁止依赖 sqlite3 / httpx）
ALLOWED_DEPS: dict[str, set[str]] = {
    "core": set(),
    "parsing": {"core"},
    "verify": {"core", "parsing"},
    "index": {"core", "parsing"},
    "catalog": {"core", "parsing"},
    "adapters": {"core", "parsing", "verify", "index", "catalog"},
    "search": {"core", "parsing", "verify", "index", "catalog", "adapters"},
    "ops": {"core", "parsing", "verify", "index", "catalog", "search"},
    "web": {"core", "parsing", "verify", "index", "catalog", "adapters", "search", "ops"},
    "cli": {"core", "parsing", "verify", "index", "catalog", "adapters", "search", "ops", "web"},
}

CONN_OWNERS: frozenset[str] = frozenset({
    "index/store.py",
    "index/search.py",
    "index/text.py",
    "verify/cache.py",
    "catalog/health.py",
})

STALE_PATHS: tuple[str, ...] = (
    "scripts/start-",
    "scripts/build-",
    "scripts/coverage_estimate.py",
    "src/pansearch/maintain.py",
    "tests/test_review_fixes.py",
)


def _iter_pkg_files() -> list[tuple[Path, Path, str]]:
    out: list[tuple[Path, Path, str]] = []
    for path in sorted(PKG_ROOT.rglob("*.py")):
        rel = path.relative_to(PKG_ROOT)
        pkg = rel.parts[0] if len(rel.parts) > 1 else ""
        out.append((path, rel, pkg))
    return out


def _resolve_import_from(rel: Path, node: ast.ImportFrom) -> list[str] | None:
    """将 ImportFrom 解析为 pansearch 内部路径段列表（如 ['adapters', 'apisources']）。"""
    if node.level > 0:
        base = list(rel.parts[:-1])
        up = node.level - 1
        if up > len(base):
            return None
        target_base = base[: len(base) - up] if up else base
        mod_parts = node.module.split(".") if node.module else []
        return target_base + mod_parts
    if node.module and node.module.startswith("pansearch."):
        return node.module.split(".")[1:]
    return None


def test_layer_dependency_matrix_and_no_cycles():
    actual_pkgs = {
        p.name for p in PKG_ROOT.iterdir() if p.is_dir() and (p / "__init__.py").exists()
    }
    assert actual_pkgs == set(ALLOWED_DEPS), (
        f"子包清单与分层矩阵不一致：actual={sorted(actual_pkgs)} expected={sorted(ALLOWED_DEPS)}"
    )

    graph: dict[str, set[str]] = {pkg: set() for pkg in ALLOWED_DEPS}
    violations: list[str] = []
    parsing_io_violations: list[str] = []

    for path, rel, pkg in _iter_pkg_files():
        if not pkg:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if pkg == "parsing" and node.level == 0 and node.module:
                    top = node.module.split(".")[0]
                    if top in ("sqlite3", "httpx"):
                        parsing_io_violations.append(f"{rel}:{node.lineno} imports {node.module}")
                full = _resolve_import_from(rel, node)
                if full and full[0] in ALLOWED_DEPS and full[0] != pkg:
                    target_pkg = full[0]
                    graph[pkg].add(target_pkg)
                    if target_pkg not in ALLOWED_DEPS[pkg]:
                        violations.append(f"{rel}:{node.lineno}: {pkg} -> {target_pkg}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if pkg == "parsing" and top in ("sqlite3", "httpx"):
                        parsing_io_violations.append(f"{rel}:{node.lineno} imports {alias.name}")
                    if alias.name.startswith("pansearch."):
                        parts = alias.name.split(".")[1:]
                        if parts and parts[0] in ALLOWED_DEPS and parts[0] != pkg:
                            target_pkg = parts[0]
                            graph[pkg].add(target_pkg)
                            if target_pkg not in ALLOWED_DEPS[pkg]:
                                violations.append(f"{rel}:{node.lineno}: {pkg} -> {target_pkg}")

    assert not violations, "违反分层依赖矩阵：\n" + "\n".join(violations)
    assert not parsing_io_violations, "parsing/ 禁止引入 sqlite3 或 httpx：\n" + "\n".join(
        parsing_io_violations
    )
    assert "adapters" not in graph["ops"], "ops/ 禁止直接依赖 adapters/"

    # Kahn 拓扑排序确保子包依赖图严格无环
    indeg = {node: 0 for node in graph}
    for deps in graph.values():
        for dep in deps:
            indeg[dep] += 1
    queue = [n for n, d in indeg.items() if d == 0]
    visited = 0
    while queue:
        cur = queue.pop()
        visited += 1
        for dep in graph[cur]:
            indeg[dep] -= 1
            if indeg[dep] == 0:
                queue.append(dep)
    assert visited == len(graph), f"检测到子包循环依赖：{graph}"


def test_no_cross_package_private_imports():
    violations: list[str] = []
    for path, rel, pkg in _iter_pkg_files():
        if not pkg:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            full = _resolve_import_from(rel, node)
            if not full or full[0] not in ALLOWED_DEPS or full[0] == pkg:
                continue
            for seg in full[1:]:
                if seg.startswith("_") and not (seg.startswith("__") and seg.endswith("__")):
                    violations.append(f"{rel}:{node.lineno}: 导入跨包私有模块 {'.'.join(full)}")
            for alias in node.names:
                name = alias.name
                if name.startswith("_") and not (name.startswith("__") and name.endswith("__")):
                    violations.append(
                        f"{rel}:{node.lineno}: 导入跨包私有符号 {'.'.join(full)}.{name}"
                    )
    assert not violations, "禁止跨包导入 _private 符号：\n" + "\n".join(violations)


def test_no_external_conn_attribute_access():
    violations: list[str] = []
    for path, rel, _ in _iter_pkg_files():
        rel_posix = rel.as_posix()
        if rel_posix in CONN_OWNERS:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Attribute)
                and node.value.attr == "conn"
            ):
                violations.append(f"{rel_posix}:{node.lineno}: {ast.unparse(node)}")
    assert not violations, "禁止在存储模块之外直接访问 `.conn.`：\n" + "\n".join(violations)


def test_all_exports():
    violations: list[str] = []
    for path, rel, _ in _iter_pkg_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        defines_all = any(
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets)
            for node in tree.body
        )
        if not defines_all:
            continue
        if rel == Path("__init__.py"):
            mod_name = "pansearch"
        else:
            parts = list(rel.with_suffix("").parts)
            if parts[-1] == "__init__":
                parts = parts[:-1]
            mod_name = "pansearch." + ".".join(parts)
        mod = importlib.import_module(mod_name)
        exports = getattr(mod, "__all__", None)
        if not isinstance(exports, (list, tuple)):
            violations.append(f"{rel.as_posix()}: __all__ 不是 list/tuple")
            continue
        for name in exports:
            if not isinstance(name, str):
                violations.append(f"{rel.as_posix()}: __all__ 含非字符串项 {name!r}")
                continue
            if name.startswith("_"):
                violations.append(f"{rel.as_posix()}: __all__ 导出私有符号 {name!r}")
            if not hasattr(mod, name):
                violations.append(f"{rel.as_posix()}: __all__ 导出未定义符号 {name!r}")
                continue
            val = getattr(mod, name)
            if (
                isinstance(val, types.ModuleType)
                and val.__name__.split(".")[0] in sys.stdlib_module_names
            ):
                violations.append(
                    f"{rel.as_posix()}: __all__ 导出标准库模块 {name!r} ({val.__name__})"
                )
    assert not violations, "__all__ 导出校验失败：\n" + "\n".join(violations)


def _is_cfg_expr(expr: ast.AST) -> bool:
    text = ast.unparse(expr).lower()
    return "cfg" in text or "config" in text


def test_no_cfg_or_number_or_raw_float_cfg_get():
    violations: list[str] = []
    for path, rel, _ in _iter_pkg_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            # 1. cfg.get(...) or <number>（会吞掉合法的 0）
            if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
                for left, right in zip(node.values, node.values[1:]):
                    if (
                        isinstance(left, ast.Call)
                        and isinstance(left.func, ast.Attribute)
                        and left.func.attr == "get"
                        and _is_cfg_expr(left.func.value)
                        and isinstance(right, ast.Constant)
                        and isinstance(right.value, (int, float))
                        and not isinstance(right.value, bool)
                    ):
                        violations.append(
                            f"{rel.as_posix()}:{node.lineno}: 禁止 `cfg.get(...) or <number>`：{ast.unparse(node)}"
                        )
            # 2. float(cfg.get(...)) / int(cfg.get(...))（YAML null 会抛 TypeError）
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in ("float", "int")
                and node.args
            ):
                arg = node.args[0]
                if (
                    isinstance(arg, ast.Call)
                    and isinstance(arg.func, ast.Attribute)
                    and arg.func.attr == "get"
                    and _is_cfg_expr(arg.func.value)
                ):
                    violations.append(
                        f"{rel.as_posix()}:{node.lineno}: 禁止裸 `{node.func.id}(cfg.get(...))`（请用 cfg_float/cfg_int）：{ast.unparse(node)}"
                    )
    assert not violations, "检测到配置数值读取回归：\n" + "\n".join(violations)


def test_no_stale_paths_in_config_and_readme():
    targets = [
        *sorted((REPO_ROOT / "config").rglob("*.yaml")),
        *sorted((REPO_ROOT / "config").rglob("*.yml")),
        REPO_ROOT / "README.md",
    ]
    violations: list[str] = []
    for file in targets:
        if not file.exists():
            continue
        rel = file.relative_to(REPO_ROOT).as_posix()
        for lineno, line in enumerate(file.read_text(encoding="utf-8").splitlines(), 1):
            for pat in STALE_PATHS:
                if pat in line:
                    violations.append(f"{rel}:{lineno}: 含过期路径 `{pat}`")
    assert not violations, "配置或 README 含重构前的过期路径：\n" + "\n".join(violations)
