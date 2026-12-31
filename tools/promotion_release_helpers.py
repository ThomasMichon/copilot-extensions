"""Bind release implementations and executable build inputs to qualified units."""
from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

from promotion_unit_contract import UnitEvidenceError, verify_sources
from release_controller_contract import helper_implementations
from release_helper_loaders import dynamic_loads
from release_native_paths import CONTEXT, RUNTIME

ENTRYPOINTS = (
    "promotion_frozen_candidate", "promote_release", "publish_python_artifacts",
    "qualify_promotion_candidate", "promotion_source_archive", "promotion_lifecycle",
    "tag_promotion", "seasoned_uv", "promotion_release_helpers",
)
BUILD_INPUTS = (
    "libs/agent-procutil/setup.py",
    "plugins/agent-containers/setup.py",
    "plugins/agent-containers/scripts/standalone_build.py",
    "libs/versioned-runtime/standalone_build.py",
)
DYNAMIC_INPUTS = {
    "installer_dependency_policy": (
        "libs/installer-engine/installer_dependency_config.py",
        "libs/installer-engine/installer_retained_content.py",
    ),
}
BUILD_DECISIONS = {
    "libs/versioned-runtime/standalone_build.py",
} | {path for paths in DYNAMIC_INPUTS.values() for path in paths}
BUILD_ORIGINS = {
    "plugins/agent-containers/scripts/standalone_build.py": "libs/versioned-runtime/standalone_build.py",
}
# These paths are supplied by packaged layouts, not by the reviewed source tree.
_PACKAGED_ONLY_ORIGINS = {
    RUNTIME + "versioned_runtime_source.py": (RUNTIME + "_versioned_runtime.py",),
    RUNTIME + "versioned_runtime_construction.py": (
        RUNTIME + CONTEXT.removeprefix("libs/") + "installation_context.py",
        RUNTIME + "installer_engine_footprint.py",
    ),
}


def _reject_packaged_origin_shadows(root: Path, relative: str) -> None:
    for alternate in _PACKAGED_ONLY_ORIGINS.get(relative, ()):
        try:
            (root / alternate).lstat()
        except FileNotFoundError:
            continue
        except OSError as error:
            raise UnitEvidenceError(f"cannot inspect packaged-only release implementation: {alternate}") from error
        raise UnitEvidenceError(f"packaged-only release implementation shadows qualified source: {alternate}")


def _registered_execs(tree: ast.Module, relative: str) -> set[ast.Call]:
    """No release helper has authority to execute a dynamically loaded builder."""
    return set()


def _modules(root: Path) -> dict[str, Path]:
    result: dict[str, Path] = {}

    def add(name: str, path: Path) -> None:
        if name in result and result[name] != path:
            raise UnitEvidenceError(f"ambiguous repository helper module: {name}")
        result[name] = path

    for path in sorted((root / "tools").glob("*.py")):
        add(path.stem, path)
    for initializer in sorted((root / "tools").glob("*/__init__.py")):
        for path in sorted(initializer.parent.rglob("*.py")):
            parts = path.relative_to(root / "tools").parts
            module = ".".join((*parts[:-1], path.stem))
            add(module.removesuffix(".__init__"), path)
    for path in sorted((root / "libs").glob("*/*.py")):
        if not path.name.startswith("test_") and path.stem not in ("setup", "__init__"):
            add(path.stem, path)
    for path in sorted((root / "libs").glob("*/src/**/*.py")):
        parts = path.relative_to(root / "libs").parts[2:]
        module = ".".join((*parts[:-1], path.stem))
        if path.stem == "__init__":
            module = ".".join(parts[:-1])
        add(module, path)
    return result


def _helper_closure_with_trees(
    root: Path, *, entrypoints: tuple[str, ...] = ENTRYPOINTS,
    controllers: tuple[str, ...] = (),
) -> tuple[set[str], set[str], dict[str, ast.Module]]:
    """Resolve repository imports as data, retaining parsed ASTs for decision checks."""
    modules = _modules(root)
    commands = {
        name.removesuffix(".py") for controller in controllers
        for name in helper_implementations(controller)
    }
    roots = set(entrypoints) | commands
    pending = list(roots)
    visited, sources, decisions = set(), set(), set()
    file_loaded, decision_bodies = set(), set()
    trees: dict[str, ast.Module] = {}
    by_path = {path.relative_to(root).as_posix(): name for name, path in modules.items()}

    def enqueue_file(relative: str) -> None:
        file_loaded.add(relative)
        key = by_path.get(relative)
        if key is None:
            key = "@" + relative
            modules[key] = root / relative
            by_path[relative] = key
        pending.append(key)

    for name in roots:
        if name not in modules:
            raise UnitEvidenceError(f"missing release implementation: {name}")
    while pending:
        name = pending.pop()
        if name.startswith("tools.") and name.removeprefix("tools.") in modules:
            name = name.removeprefix("tools.")
        if name in visited or name not in modules:
            continue
        visited.add(name)
        parts = name.split(".")
        pending.extend(".".join(parts[:index]) for index in range(1, len(parts)))
        path = modules[name]
        relative = path.relative_to(root).as_posix()
        if (
            path.is_symlink() or not path.is_file()
            or not path.resolve().is_relative_to(root.resolve())
        ):
            raise UnitEvidenceError(f"missing or indirect release implementation: {relative}")
        _reject_packaged_origin_shadows(root, relative)
        sources.add(relative)
        try:
            tree = ast.parse(path.read_bytes(), filename=relative)
        except (SyntaxError, UnicodeError) as error:
            raise UnitEvidenceError(f"invalid release implementation: {relative}") from error
        trees[relative] = tree
        for loaded in dynamic_loads(tree, relative):
            enqueue_file(loaded)
        registered_execs = _registered_execs(tree, relative)
        package = "" if name.startswith("@") else (
            name if path.name == "__init__.py" else name.rpartition(".")[0]
        )
        if relative.startswith("tools/"):
            package = ".".join(("tools", *path.relative_to(root / "tools").parts[:-1]))
        has_function = False
        is_tools = relative.startswith("tools/")
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                has_function = True
            elif isinstance(node, ast.Import):
                pending.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                target = node.module or ""
                if node.level:
                    parts = package.split(".")
                    if not package or node.level > len(parts):
                        raise UnitEvidenceError(f"unresolved relative release import: {relative}")
                    target = ".".join(
                        parts[:len(parts) - node.level + 1] + ([target] if target else [])
                    )
                pending.append(target)
                pending.extend(f"{target}.{alias.name}" for alias in node.names)
            elif is_tools and isinstance(node, ast.Call):
                operation = getattr(node.func, "id", getattr(node.func, "attr", ""))
                if operation in ("exec", "eval", "import_module", "run_path"):
                    registered = node in registered_execs
                    if not registered:
                        raise UnitEvidenceError(f"unregistered dynamic release implementation: {relative}")
        if has_function:
            decision_bodies.add(relative)
            if is_tools:
                decisions.add(relative)
        for dynamic in DYNAMIC_INPUTS.get(name, ()):
            if dynamic not in sources:
                match = next((key for key, value in modules.items()
                              if value.relative_to(root).as_posix() == dynamic), None)
                if match is None:
                    raise UnitEvidenceError(f"missing dynamic release implementation: {dynamic}")
                pending.append(match)
    decisions.update(file_loaded & decision_bodies)
    return sources, decisions, trees


def helper_closure(
    root: Path, *, entrypoints: tuple[str, ...] = ENTRYPOINTS,
    controllers: tuple[str, ...] = (),
) -> tuple[set[str], set[str]]:
    """Resolve repository imports as data, including registered dynamic loaders."""
    sources, decisions, _trees = _helper_closure_with_trees(
        root, entrypoints=entrypoints, controllers=controllers,
    )
    return sources, decisions


def _controller(root: Path) -> str:
    path = root / ".github/workflows/validate-and-promote.yml"
    if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
        raise UnitEvidenceError("release controller is indirect")
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise UnitEvidenceError(f"release controller is unavailable: {path}") from error


def _verify_helper_closure_contract(
    root: Path, manifest: dict[str, Any], sources: set[str], decisions: set[str],
) -> set[str]:
    sources.update(BUILD_INPUTS)
    sources.update(BUILD_DECISIONS)
    decisions.update(BUILD_DECISIONS)
    read = set(manifest["sources"])
    if not isinstance(manifest["sources"], dict):
        # A derived run need not read a copy: the byte check below binds it to its read origin.
        read |= {copied for copied, canonical in BUILD_ORIGINS.items() if canonical in read}
    unbound = sources - read
    uncovered = decisions - set(manifest["coverage_targets"])
    if unbound or uncovered:
        raise UnitEvidenceError(
            "release helper qualification is incomplete; unbound="
            + ",".join(sorted(unbound)) + "; uncovered=" + ",".join(sorted(uncovered))
        )
    if isinstance(manifest["sources"], dict):
        verify_sources(root.resolve(), {name: manifest["sources"][name] for name in sources})
    # Derived evidence lists the files read; its clean commit binds their bytes.
    for copied, canonical in BUILD_ORIGINS.items():
        if (root / copied).read_bytes() != (root / canonical).read_bytes():
            raise UnitEvidenceError(f"executable build input differs from its qualified origin: {copied}")
    return decisions


def verify_helper_contract(
    root: Path, manifest: dict[str, Any], *, development_root: Path | None = None,
    controllers: tuple[str, ...] = (),
) -> set[str]:
    """Require byte admission and positive decision coverage before privileges."""
    controls = (_controller(root), *controllers)
    if development_root is not None:
        controls += (_controller(development_root),)
    sources, decisions = helper_closure(root, controllers=controls)
    return _verify_helper_closure_contract(root, manifest, sources, decisions)


def _decision_lines_from_tree(tree: ast.Module) -> set[int]:
    definitions = {
        node.lineno for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    return {
        statement.lineno for function in ast.walk(tree)
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef))
        for statement in ast.walk(function)
        if isinstance(statement, ast.stmt)
        and not isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and not (
            isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant)
            and isinstance(statement.value.value, str)
        )
        and statement.lineno not in definitions
    }


def _decision_lines(path: Path) -> set[int]:
    return _decision_lines_from_tree(ast.parse(path.read_bytes()))


def verify_helper_coverage(
    root: Path, manifest: dict[str, Any], coverage: dict[str, Any], *, development_root: Path | None = None,
    controllers: tuple[str, ...] = (),
) -> None:
    """An import-only observation is not a test of a helper's decision rules."""
    controls = (_controller(root), *controllers)
    if development_root is not None:
        controls += (_controller(development_root),)
    trees: dict[str, ast.Module] = {}
    if helper_closure is _ORIGINAL_HELPER_CLOSURE:
        sources, decisions, trees = _helper_closure_with_trees(root, controllers=controls)
        decisions = _verify_helper_closure_contract(root, manifest, sources, decisions)
    else:
        decisions = verify_helper_contract(
            root, manifest, development_root=development_root, controllers=controllers,
        )
    required = {
        f"{node}|call" for node in manifest["nodes"]
    }
    files = coverage["files"]
    missing = [
        name for name in sorted(decisions)
        if name not in files or not any(
            any(context in required for context in files[name]["contexts"].get(str(line), ()))
            for line in (
                _decision_lines_from_tree(trees[name]) if name in trees else _decision_lines(root / name)
            )
        )
    ]
    if missing:
        raise UnitEvidenceError("release helper has no positive call coverage: " + ",".join(missing))


_ORIGINAL_HELPER_CLOSURE = helper_closure
