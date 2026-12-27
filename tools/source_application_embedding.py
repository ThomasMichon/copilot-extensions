"""Flatten ordinary first-party libraries into an emitted application project."""
from __future__ import annotations

import ast
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import sys
from typing import Any

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

_SRC_FINDER = {"find": {"where": ["src"]}}
_DEFAULT_SETUP = ast.dump(ast.parse("from setuptools import setup\nsetup()"))


@dataclass
class EmbeddedLibraries:
    project: dict[str, Any]
    sources: dict[str, Any]
    groups: dict[str, Any]
    package_data: dict[str, Any]
    members: dict[str, Path]


def _requirements(
    items: list[Any], projects: dict[str, Any],
    markers: tuple[str, ...] = (), chain: frozenset[str] = frozenset(),
) -> list[Any]:
    result: list[Any] = []
    for item in items:
        if isinstance(item, dict) and set(item) == {"include-group"} and not chain:
            result.append(item)
            continue
        requirement = Requirement(item)
        name = canonicalize_name(requirement.name)
        conditions = markers + ((str(requirement.marker),) if requirement.marker else ())
        if name not in projects:
            if markers:
                requirement.marker = None
                item = str(requirement) + "; " + " and ".join(f"({marker})" for marker in conditions)
            result.append(item)
            continue
        project = projects[name]
        if name in chain:
            raise ValueError(f"cyclic embedded library requirement: {name}")
        if requirement.url or not requirement.specifier.contains(project["version"], prereleases=True):
            raise ValueError(f"embedded library version does not satisfy {item!r}")
        dependencies = list(project.get("dependencies", []))
        extras = {canonicalize_name(key): value for key, value in project.get("optional-dependencies", {}).items()}
        for extra in sorted(map(canonicalize_name, requirement.extras)):
            if extra not in extras:
                raise ValueError(f"unknown embedded library extra: {name}[{extra}]")
            dependencies.extend(extras[extra])
        result.extend(_requirements(dependencies, projects, conditions, chain | {name}))
    return [item for index, item in enumerate(result) if item not in result[:index]]


def _add_members(
    library: Path, settings: dict[str, Any],
    taken: set[str], members: dict[str, Path], package_data: dict[str, Any],
) -> None:
    base = library / "src"
    roots = sorted(path for path in base.iterdir() if (path / "__init__.py").is_file())
    if not roots:
        raise ValueError("embedded library has no ordinary import roots")
    files = {
        path.relative_to(base).as_posix(): path
        for root in roots for path in root.rglob("*")
        if path.is_file() and (path.suffix in {".py", ".pyi"} or path.name == "py.typed")
    }
    for root in roots:
        key = root.name.casefold()
        if not root.name.isidentifier() or key in taken:
            raise ValueError(f"embedded library package collides or is invalid: {root.name}")
        taken.add(key)
        files[f"{root.name}/LICENSE"] = library / "LICENSE"
        if (root / "py.typed").is_file():
            package_data[root.name] = sorted(set(package_data.get(root.name, [])) | {"py.typed"})
        package_data[root.name] = sorted(set(package_data.get(root.name, [])) | {"LICENSE"})
    for package, patterns in settings.get("package-data", {}).items():
        parts = package.split(".")
        if not all(part.isidentifier() for part in parts) or base / parts[0] not in roots:
            raise ValueError(f"foreign embedded library package data: {package}")
        if not isinstance(patterns, list):
            raise ValueError(f"invalid embedded library package data: {package}")
        target = base.joinpath(*parts)
        for pattern in patterns:
            if not isinstance(pattern, str) or not pattern or "\\" in pattern or (
                PurePosixPath(pattern).is_absolute() or ".." in PurePosixPath(pattern).parts
            ):
                raise ValueError(f"invalid embedded library package data: {package}")
            for path in target.glob(pattern):
                if path.is_file():
                    key = path.relative_to(base).as_posix()
                    if files.setdefault(key, path) != path:
                        raise ValueError(f"embedded library member collides: {key}")
        package_data[package] = sorted(set(package_data.get(package, [])) | set(patterns))
    members.update({f"src/{name}": path for name, path in files.items()})


def _custom_setup(library: Path) -> bool:
    path = library / "setup.py"
    if not path.exists():
        return False
    try:
        module = ast.parse(path.read_bytes())
    except SyntaxError:
        return True
    if ast.get_docstring(module) is not None:
        del module.body[0]
    return ast.dump(module) != _DEFAULT_SETUP


def embed_libraries(source: Path, manifest: dict[str, Any], libraries: dict[str, Path]) -> EmbeddedLibraries:
    uv = manifest.get("tool", {}).get("uv", {})
    setuptools = manifest.get("tool", {}).get("setuptools", {})
    if setuptools.get("packages") != _SRC_FINDER:
        raise ValueError("embedding requires the ordinary application src package finder")
    package_data = dict(setuptools.get("package-data", {}))
    projects: dict[str, Any] = {}
    members: dict[str, Path] = {}
    taken = {entry.name.casefold() for entry in (source / "src").iterdir()}
    for name, directory in sorted(libraries.items()):
        metadata = tomllib.loads((directory / "pyproject.toml").read_text(encoding="utf-8"))
        project = metadata["project"]
        settings = metadata.get("tool", {}).get("setuptools", {})
        if canonicalize_name(project["name"]) != name or settings.get("packages") != _SRC_FINDER:
            raise ValueError(f"embedded library identity or package finder differs: {name}")
        if (
            set(project) & {"scripts", "gui-scripts", "entry-points", "dynamic"}
            or set(settings) - {"packages", "package-data"}
            or _custom_setup(directory)
            or metadata.get("build-system", {}).get("build-backend") != "setuptools.build_meta"
            or project.get("requires-python", manifest["project"]["requires-python"])
            != manifest["project"]["requires-python"]
        ):
            raise ValueError(f"unsupported build, entry points or data-file metadata for embedded library: {name}")
        if any(
            canonicalize_name(key) not in libraries
            for key in metadata.get("tool", {}).get("uv", {}).get("sources", {})
        ):
            raise ValueError(f"embedded library has an unhandled source override: {name}")
        projects[name] = project
        _add_members(directory, settings, taken, members, package_data)

    project = dict(manifest["project"])
    project["dependencies"] = _requirements(project.get("dependencies", []), projects)
    if "optional-dependencies" in project:
        project["optional-dependencies"] = {
            key: _requirements(items, projects) for key, items in project["optional-dependencies"].items()
        }
    sources = {
        key: value for key, value in uv.get("sources", {}).items() if canonicalize_name(key) not in projects
    }
    groups = {key: _requirements(items, projects) for key, items in manifest.get("dependency-groups", {}).items()}
    return EmbeddedLibraries(project, sources, groups, package_data, members)


def rewrite_embedded_source(
    source: Path, text: str, origins: dict[str, Path], known: Mapping[str, Path | None],
    table: Callable[[str, str, dict[str, Any]], str],
) -> tuple[str, dict[str, Path]]:
    libraries = {key: path for key, path in origins.items() if path.is_dir()}
    if not libraries or any(known.get(key) is None for key in libraries):
        raise ValueError("source application embedding requires known first-party libraries")
    result = embed_libraries(source, tomllib.loads(text), libraries)
    for name, value in (
        ("project", result.project), ("tool.uv.sources", result.sources),
        ("dependency-groups", result.groups), ("tool.setuptools.package-data", result.package_data),
    ):
        text = table(text, name, value)
    return text, result.members
