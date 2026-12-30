"""Flatten ordinary first-party libraries into an emitted application project."""
from __future__ import annotations

from collections.abc import Iterable
import ast
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from glob import escape
from io import StringIO
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import sys
from tokenize import NAME, generate_tokens
from typing import Any

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

_SRC_FINDER = {"find": {"where": ["src"]}}
_DEFAULT_SETUP = ast.dump(ast.parse("from setuptools import setup\nsetup()"))
_DEFAULT_NOTICES = ("LICEN[CS]E*", "COPYING*", "NOTICE*", "AUTHORS*")
_INSTALLER_PROCESS_OWNER = "agent-procutil"
_APPLICATION_METADATA_OWNERS = {
    "agent-bridge": ("agent-repository-policy",),
    "agent-codespaces": ("agent-repository-policy",),
    "agent-containers": ("agent-repository-policy",),
    "agent-remote-driver": ("agent-repository-policy",),
}
_APPLICATION_NOTICE_GAPS = {"agent-pull-requests": ("agent-pr-filters",)}
_APPLICATION_FLAT_OWNERS = {"agent-machines": ("agent-installation-context",)}
_APPLICATION_OPTIONAL_OWNERS = {"agent-mcp": ("agent-copilot-driver-core",)}


def verify_installer_process_owner(application: Path, roots: Iterable[Path]) -> None:
    owners = []
    for root in roots:
        manifest = root / "pyproject.toml"
        if not manifest.is_file():
            continue
        project = tomllib.loads(manifest.read_text(encoding="utf-8")).get("project")
        if not isinstance(project, dict) or not isinstance(project.get("name"), str) or not project["name"]:
            raise ValueError("Frozen runtime package input has no ordinary project name")
        if project.get("name") == _INSTALLER_PROCESS_OWNER:
            owners.append(root)
    if (
        len(owners) != 1 or not (owners[0] / "src/agent_procutil/__init__.py").is_file()
        or (application / "src/agent_procutil").exists()
    ):
        raise ValueError("Application source must retain exactly one canonical agent-procutil distribution")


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
        if chain and requirement.marker and any(
            token.type == NAME and token.string in {"extra", "extras", "dependency_groups"}
            for token in generate_tokens(StringIO(str(requirement.marker)).readline)
        ):
            raise ValueError(f"library-local extra marker cannot be embedded: {item!r}")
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


def _pattern(value: Any, context: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value or (
        PurePosixPath(value).is_absolute() or PureWindowsPath(value).drive or ".." in PurePosixPath(value).parts
    ):
        raise ValueError(f"invalid embedded library pattern: {context}")
    return value


def _notices(library: Path, project: dict[str, Any]) -> dict[str, Path]:
    patterns = project.get("license-files", list(_DEFAULT_NOTICES))
    if not isinstance(patterns, list):
        raise ValueError("embedded library license-files must be a list")
    license_data = project.get("license")
    if isinstance(license_data, dict) and "file" in license_data:
        patterns = [*patterns, license_data["file"]]
    files = {"LICENSE": library / "LICENSE"} if (library / "LICENSE").is_file() else {}
    for pattern in patterns:
        for path in library.glob(_pattern(pattern, "license-files")):
            if path.is_file():
                files[path.relative_to(library).as_posix()] = path
    if not files:
        raise ValueError("embedded library has no license notices")
    return files


def _reserve_import_roots(base: Path, taken: set[str]) -> list[Path]:
    roots = sorted(path for path in base.iterdir() if path.is_dir() and path.name.isidentifier())
    if not roots or any(not (root / "__init__.py").is_file() for root in roots):
        raise ValueError("embedded library has no ordinary import roots")
    if any(path.is_file() and path.suffix in {".py", ".pyi"} for path in base.iterdir()):
        raise ValueError("embedded library has unsupported top-level modules")
    for root in roots:
        key = root.name.casefold()
        if key in taken:
            raise ValueError(f"embedded library package collides: {root.name}")
        taken.add(key)
    return roots


def _add_members(
    library: Path, project: dict[str, Any], settings: dict[str, Any],
    taken: set[str], members: dict[str, Path], package_data: dict[str, Any],
) -> None:
    base = library / "src"
    roots = _reserve_import_roots(base, taken)
    files = {
        path.relative_to(base).as_posix(): path
        for root in roots for path in root.rglob("*")
        if path.is_file() and (path.suffix in {".py", ".pyi"} or path.name == "py.typed")
    }
    notices = _notices(library, project)
    for root in roots:
        for name, path in notices.items():
            member = f"{root.name}/{name}"
            if files.setdefault(member, path) != path:
                raise ValueError(f"embedded library notice collides: {member}")
        additions = {"py.typed"} if (root / "py.typed").is_file() else set()
        package_data[root.name] = sorted(set(package_data.get(root.name, [])) | notices.keys() | additions)
    for package, patterns in settings.get("package-data", {}).items():
        parts = package.split(".")
        if not all(part.isidentifier() for part in parts) or base / parts[0] not in roots:
            raise ValueError(f"foreign embedded library package data: {package}")
        if not isinstance(patterns, list):
            raise ValueError(f"invalid embedded library package data: {package}")
        target = base.joinpath(*parts)
        for pattern in patterns:
            for path in target.glob(_pattern(pattern, package)):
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


def _same_sources(
    owner: Path, sources: dict[str, Any], libraries: dict[str, Path], *, application: bool = False,
) -> None:
    for key, value in sources.items():
        target = libraries.get(canonicalize_name(key))
        if target is None and application:
            continue
        if (
            target is None or not isinstance(value, dict) or not isinstance(path := value.get("path"), str)
            or value.keys() - {"path", "editable"} or value.get("editable", False) is not False
            or Path(path).is_absolute() or PureWindowsPath(path).drive or "\\" in path
            or (owner / path).resolve() != target.resolve()
        ):
            raise ValueError(f"embedded library source does not identify the same ordinary local copy: {key}")


def _setuptools_floor(backend: dict[str, Any]) -> Version:
    requirements = backend.get("requires")
    if backend.get("build-backend") != "setuptools.build_meta" or "backend-path" in backend:
        raise ValueError("unsupported embedded library build backend")
    if isinstance(requirements, list) and len(requirements) == 1:
        requirement = Requirement(requirements[0])
        specs = list(requirement.specifier)
        if (
            canonicalize_name(requirement.name) == "setuptools" and not (
                requirement.extras or requirement.marker or requirement.url
            ) and len(specs) == 1 and specs[0].operator == ">="
        ):
            return Version(specs[0].version)
    raise ValueError("embedded library build requires a plain setuptools minimum")


def _project(metadata: dict[str, Any]) -> dict[str, Any]:
    project = metadata.get("project")
    if not isinstance(project, dict) or not all(
        isinstance(project.get(key), str) and project[key] for key in ("name", "requires-python")
    ):
        raise ValueError("embedded source project needs a name and Python requirement")
    return project


def _retained_source_closure(libraries: dict[str, Path], application: str) -> set[str]:
    pending = [
        _INSTALLER_PROCESS_OWNER, *_APPLICATION_METADATA_OWNERS.get(application, ()),
        *_APPLICATION_NOTICE_GAPS.get(application, ()),
        *_APPLICATION_FLAT_OWNERS.get(application, ()),
        *_APPLICATION_OPTIONAL_OWNERS.get(application, ()),
    ]
    retained: set[str] = set()
    while pending:
        name = pending.pop()
        if name in retained or name not in libraries:
            continue
        retained.add(name)
        manifest = tomllib.loads((libraries[name] / "pyproject.toml").read_text(encoding="utf-8"))
        pending.extend(canonicalize_name(key) for key in manifest.get("tool", {}).get("uv", {}).get("sources", {}))
    return retained


def _reserve_flat_modules(directory: Path, settings: dict[str, Any], taken: set[str]) -> None:
    from uv_editable_ref import has_canonical_python_sources

    if (
        set(settings) != {"py-modules"} or (directory / "src").exists()
        or not has_canonical_python_sources(directory)
    ):
        raise ValueError("retained flat library must declare canonical ordinary modules")
    for module in settings["py-modules"]:
        key = module.casefold()
        if key in taken:
            raise ValueError(f"retained library module collides: {module}")
        taken.add(key)


def embed_libraries(source: Path, manifest: dict[str, Any], libraries: dict[str, Path]) -> EmbeddedLibraries:
    uv = manifest.get("tool", {}).get("uv", {})
    setuptools = manifest.get("tool", {}).get("setuptools", {})
    application = _project(manifest)
    if setuptools.get("packages") != _SRC_FINDER:
        raise ValueError("embedding requires the ordinary application src package finder")
    minimum = _setuptools_floor(manifest.get("build-system", {}))
    if any(
        canonicalize_name(Requirement(item).name) in libraries for item in uv.get("dev-dependencies", [])
    ):
        raise ValueError("embedded library in legacy dev-dependencies; use dependency-groups")
    _same_sources(source, uv.get("sources", {}), libraries, application=True)
    # Keep owners whose consumers require distribution identity, along with their source closures.
    retained = _retained_source_closure(libraries, application["name"])
    flat = _APPLICATION_FLAT_OWNERS.get(application["name"], ())
    package_data = dict(setuptools.get("package-data", {}))
    projects: dict[str, Any] = {}
    members: dict[str, Path] = {}
    taken = {
        (entry.stem if entry.is_file() and entry.suffix in {".py", ".pyi"} else entry.name).casefold()
        for entry in (source / "src").iterdir()
    }
    taken.update(name.casefold() for name in setuptools.get("py-modules", []))
    for name, directory in sorted(libraries.items()):
        metadata = tomllib.loads((directory / "pyproject.toml").read_text(encoding="utf-8"))
        project = _project(metadata)
        settings = metadata.get("tool", {}).get("setuptools", {})
        if (
            canonicalize_name(project["name"]) != name
            or (name not in flat and settings.get("packages") != _SRC_FINDER)
            or not isinstance(project.get("version"), str) or not project["version"]
        ):
            raise ValueError(f"embedded library identity or package finder differs: {name}")
        if (
            set(project) & {"scripts", "gui-scripts", "entry-points", "dynamic"}
            or set(settings) - ({"py-modules"} if name in flat else {"packages", "package-data"})
            or _custom_setup(directory)
            or any((directory / filename).exists() for filename in ("setup.cfg", "MANIFEST.in"))
            or project["requires-python"] != application["requires-python"]
        ):
            raise ValueError(f"unsupported build, entry points or data-file metadata for embedded library: {name}")
        if _setuptools_floor(metadata.get("build-system", {})) > minimum:
            raise ValueError(f"application setuptools minimum is too low for embedded library: {name}")
        _same_sources(directory, metadata.get("tool", {}).get("uv", {}).get("sources", {}), libraries)
        if name in retained:
            if name in flat:
                _reserve_flat_modules(directory, settings, taken)
            else:
                _reserve_import_roots(directory / "src", taken)
            continue
        projects[name] = project
        _add_members(directory, project, settings, taken, members, package_data)

    project = dict(application)
    project["dependencies"] = _requirements(project.get("dependencies", []), projects)
    if "optional-dependencies" in project:
        project["optional-dependencies"] = {
            key: _requirements(items, projects) for key, items in project["optional-dependencies"].items()
        }
    sources = {
        key: value for key, value in uv.get("sources", {}).items() if canonicalize_name(key) not in projects
    }
    mapped = {canonicalize_name(key) for key in sources}
    for name in sorted(retained - mapped):
        sources[name] = {"path": libraries[name].relative_to(source).as_posix()}
    groups = {key: _requirements(items, projects) for key, items in manifest.get("dependency-groups", {}).items()}
    return EmbeddedLibraries(project, sources, groups, package_data, members)


def _extend_uv_cache_keys(text: str, manifest: dict[str, Any], members: Iterable[str]) -> str:
    keys = manifest.get("tool", {}).get("uv", {}).get("cache-keys")
    if keys is None:
        return text
    if not isinstance(keys, list):
        raise ValueError("application uv cache-keys must be a list")
    present = {item["file"] for item in keys if isinstance(item, dict) and isinstance(item.get("file"), str)}
    escaped = {escape(path).replace("{", "[{]").replace("}", "[}]") for path in members}
    added = sorted(escaped - present)
    if not added:
        return text
    keys.extend({"file": path} for path in added)
    quoted = [json.dumps(path, ensure_ascii=False) for path in added]
    tables = text + "".join("\n[[tool.uv.cache-keys]]\nfile = " + path + "\n" for path in quoted)
    try:
        if tomllib.loads(tables) == manifest:
            return tables
    except tomllib.TOMLDecodeError:
        pass
    values = ",\n".join("{ file = " + path + " }" for path in quoted)
    # Locate the array's closing bracket by parsing the candidate, preserving other settings verbatim.
    for index, char in enumerate(text):
        if char != "]":
            continue
        for separator in ("", ","):
            candidate = text[:index] + "\n" + separator + values + "\n" + text[index:]
            try:
                if tomllib.loads(candidate) == manifest:
                    return candidate
            except tomllib.TOMLDecodeError:
                continue
    raise ValueError("application uv cache-keys could not be extended")


def rewrite_embedded_source(
    source: Path, text: str, origins: dict[str, Path], known: Mapping[str, Path | None],
    table: Callable[[str, str, dict[str, Any]], str],
) -> tuple[str, dict[str, Path]]:
    libraries = {key: path for key, path in origins.items() if path.is_dir()}
    if not libraries or any(known.get(key) is None for key in libraries):
        raise ValueError("source application embedding requires known first-party libraries")
    manifest = tomllib.loads(text)
    result = embed_libraries(source, manifest, libraries)
    text = _extend_uv_cache_keys(text, manifest, result.members)
    for name, value in (
        ("project", result.project), ("tool.uv.sources", result.sources),
        ("dependency-groups", result.groups), ("tool.setuptools.package-data", result.package_data),
    ):
        text = table(text, name, value)
    return text, result.members
