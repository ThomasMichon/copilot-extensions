"""Emit self-contained application source projects after canonical materialization."""
from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
import re
import shutil
import sys
from collections.abc import Callable
from typing import Any, cast

import materialize_installer_engine as assets
from promotion_complete_source import _path as source_path

_TOOLING = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_TOOLING / "libs/installer-engine"))
from runtime_application_binstubs import setup_binstubs, slot_binstubs  # noqa: E402

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

_DECLARATION = "application-source.json"
_APPLICATION_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_HELPER = "_standalone_runtime_build.py"


def _sources(root: Path) -> list[Path]:
    """Every project directory that may carry an opt-in declaration."""
    from standalone_python_artifacts import COMPONENTS

    names = {Path(name).as_posix() for name in COMPONENTS.values()}
    plugins = root / "plugins"
    if plugins.is_dir():
        names |= {f"plugins/{entry.name}" for entry in plugins.iterdir() if entry.is_dir()}
    return [root / name for name in sorted(names)]


def _declared_name(declaration: Path) -> str | None:
    """Name the application a source declares, or None when it is not opted in."""
    if not declaration.is_file():
        return None
    try:
        document = json.loads(declaration.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    name = document.get("name") if isinstance(document, dict) else None
    return name if isinstance(name, str) and _APPLICATION_NAME.fullmatch(name) else None


def _declared(root: Path) -> list[tuple[Path, str]]:
    """Opted-in sources as (source directory, application name), in stable order."""
    return [
        (source, name) for source in _sources(root)
        if (name := _declared_name(source / _DECLARATION))
    ]


def _identity(metadata: dict[str, Any]) -> str:
    """The prepared application identity: the project name if it is a command, else the first."""
    commands = metadata.get("scripts")
    if not isinstance(commands, dict) or not commands:
        raise ValueError("application source requires console commands")
    name = metadata.get("name")
    return name if isinstance(name, str) and name in commands else next(iter(commands))


def retain_outputs(root: Path, selected: tuple[str, ...]) -> tuple[str, ...]:
    """Keep generated outputs with their selected source at local promotion."""
    outputs = {
        f"apps/{name}" for source, name in _declared(root)
        if source.relative_to(root).as_posix() in selected and (root / "apps" / name).is_dir()
    }
    return tuple(sorted({*selected, *outputs})) if outputs else selected


def _setting(data: dict[str, Any], *path: str) -> dict[str, Any]:
    """A nested project table, empty when absent; any other value is a declaration error."""
    current = data
    for key in path:
        nested = current.get(key, {})
        if not isinstance(nested, dict):
            raise ValueError("application source setting " + ".".join(path) + " must be a table")
        current = nested
    return current


def _table(text: str, name: str, entries: dict[str, Any]) -> str:
    pattern = re.compile(
        r"^\[" + re.escape(name) + r"\][^\n]*\n.*?(?=^\[|\Z)", re.MULTILINE | re.DOTALL,
    )

    def value(item: Any) -> str:
        if isinstance(item, dict):
            return "{ " + ", ".join(
                json.dumps(key) + " = " + value(field) for key, field in item.items()
            ) + " }"
        if isinstance(item, list):
            return "[" + ", ".join(value(field) for field in item) + "]"
        if isinstance(item, (str, bool)):
            return json.dumps(item, ensure_ascii=True)
        raise ValueError("unsupported application project table value")

    replacement = (
        "[" + name + "]\n"
        + "".join(json.dumps(key) + " = " + value(item) + "\n" for key, item in entries.items())
        + "\n"
    ) if entries else ""
    result, count = pattern.subn(lambda _match: replacement, text)
    if count > 1:
        raise ValueError("ambiguous application project table")
    return result if count else text.rstrip() + "\n\n" + replacement


def _project_manifest(source: Path) -> str:
    from standalone_build import embedded_projects as select_embedded

    text = (source / "pyproject.toml").read_text(encoding="utf-8")
    data = tomllib.loads(text)
    embedded = cast(Callable[[Path], dict[str, tuple[Path, dict[str, Any]]]], select_embedded)(source)
    if not embedded:
        return text
    groups = dict(data.get("dependency-groups", {}))
    groups.pop("first-party-core", None)
    text = _table(text, "dependency-groups", groups)
    mappings = dict(_setting(data, "tool", "uv", "sources"))
    for name in embedded:
        mappings.pop(name)
    text = _table(text, "tool.uv.sources", mappings)
    package_data = dict(_setting(data, "tool", "setuptools", "package-data"))
    for directory, metadata in embedded.values():
        for package, patterns in _setting(metadata, "tool", "setuptools", "package-data").items():
            package_data[package] = sorted(set(package_data.get(package, ())) | set(patterns))
        roots = sorted(path for path in (directory / "src").iterdir() if (path / "__init__.py").is_file())
        if not roots:
            raise ValueError("embedded application library has no import package")
        for root in roots:
            package_data[root.name] = sorted(set(package_data.get(root.name, ())) | {"LICENSE"})
    text = _table(text, "tool.setuptools.package-data", package_data)
    tomllib.loads(text)
    return text


def _local_members(source: Path, mappings: dict[str, Any]) -> dict[str, Path]:
    """Files of every local path-source tree the emitted project reaches, nested where they are."""
    from python_project_inventory import contained_path
    from uv_editable_ref import read_uv_sources

    members: dict[str, Path] = {}
    pending = [(source, mappings)]
    seen: set[Path] = set()
    while pending:
        current, sources = pending.pop()
        for mapping in sources.values():
            for entry in mapping if isinstance(mapping, list) else [mapping]:
                if isinstance(entry, dict) and "path" in entry:
                    local = contained_path(current / entry["path"], source)
                    if local in seen:
                        continue
                    seen.add(local)
                    for path in local.rglob("*") if local.is_dir() else [local]:
                        if path.is_file():
                            members[path.relative_to(source).as_posix()] = path
                    if local.is_dir():
                        pending.append((local, read_uv_sources(local)))
    return members


def _data_files(source: Path, project: dict[str, Any]) -> dict[str, Path]:
    """The literal project files the build installs as data, which live beside the manifest."""
    declared = _setting(project, "tool", "setuptools", "data-files")
    members: dict[str, Path] = {}
    for names in declared.values():
        for name in names if isinstance(names, list) else [None]:
            if not isinstance(name, str) or not name:
                raise ValueError("application source data file must be a regular file inside the project")
            path = PurePosixPath(name)
            if (
                path.is_absolute() or ".." in path.parts or "\\" in name
                or any(character in name for character in "*?[")
                or not (source / name).is_file() or (source / name).is_symlink()
            ):
                raise ValueError("application source data file must be a regular file inside the project")
            members[path.as_posix()] = source / name
    return members


def _resources(source: Path, root: Path) -> dict[str, Path]:
    """The trusted build owner's resources for a source, none for one that declares none."""
    from standalone_python_artifacts import COMPONENTS, injected_resources

    relative = source.relative_to(root).as_posix()
    for component, location in COMPONENTS.items():
        if Path(location).as_posix() == relative:
            return injected_resources(component, root)
    if source.parent == root / "plugins":
        from plugin_runtime_resources import APPLICATIONS, CONSUMER, build_inputs

        if source.name in APPLICATIONS or source.relative_to(root) == CONSUMER:
            return build_inputs(source, root=root)[1]
    return {}


def _emit(root: Path, source: Path, declaration: Path) -> str:
    """Emit one declared application and return its report line."""
    problem = assets.derived_path_problem(declaration, root, required=True)
    if problem:
        raise ValueError(problem)
    document = json.loads(declaration.read_text(encoding="utf-8"))
    if (
        not isinstance(document, dict)
        or {key: document.get(key) for key in ("schema", "version")} != {
            "schema": "copilot-extensions.application-source", "version": 1,
        }
        or set(document) != {"schema", "version", "name"}
        or not isinstance(document["name"], str)
        or not _APPLICATION_NAME.fullmatch(document["name"])
    ):
        raise ValueError("unsupported application source declaration")
    name = document["name"]
    destination = root / "apps" / name
    if destination.exists() or destination.is_symlink():
        raise ValueError("application source output already exists")
    if problem := assets.derived_path_problem(destination / "pyproject.toml", root, required=False):
        raise ValueError(problem)
    from uv_editable_ref import materialized_local_source_problems

    if problems := materialized_local_source_problems(source):
        raise ValueError("; ".join(problems))
    packages = (source / "src").iterdir() if (source / "src").is_dir() else ()
    if not any((package / "__init__.py").is_file() for package in packages):
        raise ValueError("application source package is missing")
    resources = _resources(source, root)
    manifest = _project_manifest(source)
    metadata = tomllib.loads(manifest).get("project")
    if not isinstance(metadata, dict):
        raise ValueError("application source requires a [project] table")
    commands = metadata.get("scripts")
    python = metadata.get("requires-python")
    if (
        not isinstance(commands, dict) or not commands
        or any(not isinstance(entry, str) for entry in commands.values())
        or not isinstance(python, str) or not python.strip()
        or any(character in python for character in "\r\n\0")
    ):
        raise ValueError("application source requires console commands and declared Python")
    identity = _identity(metadata)
    if name != identity:
        raise ValueError(f"application source declaration must name {identity}")
    launchers = {}
    for command, entry in commands.items():
        for filename, text in slot_binstubs(command, entry, source_project=True).items():
            if filename in {"install", "install.cmd", "install.ps1", "install.sh"} and command != identity:
                continue
            if filename in launchers:
                raise ValueError("application source commands collide")
            launchers[filename] = text
    members = {
        path.relative_to(source).as_posix(): path
        for path in (source / "src").rglob("*") if path.is_file()
    }
    members.update({
        entry: source / entry
        for entry in ("README.md", "LICENSE", "setup.py", "_build_runtime_resource.py")
        if (source / entry).exists() or (source / entry).is_symlink()
    })
    from python_project_inventory import contained_path

    members.update(_local_members(source, _setting(tomllib.loads(manifest), "tool", "uv", "sources")))
    for entry, path in _data_files(source, tomllib.loads(manifest)).items():
        if members.setdefault(entry, path) != path:
            raise ValueError("application source data file collides with a project input")
    for resource, path in resources.items():
        path = contained_path(path, root)
        relative = "src/" + resource
        if relative in members and members[relative].read_bytes() != path.read_bytes():
            raise ValueError("included application source resource differs from its owner")
        members[relative] = path
        package, _separator, remainder = resource.partition("/_runtime_assets/")
        if remainder and "/" not in package:
            members[remainder] = path
    generated = {
        "install.py", "runtime_application_qualification.py", "pyproject.toml", "manifest.in",
        ".gitattributes", ".python-version", "runtime-source.json", _HELPER,
        *(f"bin/{filename}" for filename in setup_binstubs()), *launchers,
    }
    if any(entry.casefold() in {name.casefold() for name in generated} for entry in members):
        raise ValueError("application source input collides with a generated file")
    builds = "setup.py" in members
    if builds:
        members[_HELPER] = root / "libs/versioned-runtime/standalone_build.py"
    members["install.py"] = root / "libs/installer-engine/runtime_application_install.py"
    members["runtime_application_qualification.py"] = (
        root / "libs/installer-engine/runtime_application_qualification.py"
    )
    reserved = {Path(entry).parts[0].casefold() for entry in members} | {
        "pyproject.toml", "manifest.in", ".python-version", ".gitattributes", "bin", "build", "dist",
    }
    if any(entry.casefold() in reserved for entry in launchers):
        raise ValueError("application source commands conflict with project inputs")
    for entry in launchers:
        source_path(entry)
    for path in members.values():
        if problem := assets.derived_path_problem(path, root, required=True):
            raise ValueError(problem)
    destination.mkdir(parents=True)
    for entry, path in sorted(members.items()):
        target = destination / entry
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    (destination / "pyproject.toml").write_text(manifest, encoding="utf-8", newline="\n")
    (destination / "MANIFEST.in").write_text(
        ("include " + _HELPER + "\n" if builds else "")
        + ("include _build_runtime_resource.py\n" if "_build_runtime_resource.py" in members else "")
        + "recursive-include src *\n",
        encoding="utf-8", newline="\n",
    )
    (destination / ".gitattributes").write_text("* -text\n", encoding="utf-8", newline="\n")
    (destination / ".python-version").write_text(python + "\n", encoding="utf-8", newline="\n")
    for filename, text in launchers.items():
        path = destination / filename
        path.write_text(text, encoding="utf-8", newline="\r\n" if path.suffix == ".ps1" else "")
        if path.suffix == ".sh" or not path.suffix:
            path.chmod(0o700)
    directory = destination / "bin"
    directory.mkdir(exist_ok=True)
    for filename, text in setup_binstubs().items():
        path = directory / filename
        path.write_text(text, encoding="utf-8", newline="\r\n" if path.suffix == ".ps1" else "")
        if path.suffix == ".sh":
            path.chmod(0o700)
    if problems := materialized_local_source_problems(destination):
        raise ValueError("; ".join(problems))
    return f"OK   {destination} <- {source} (embedded application source)"


def materialize(root: Path) -> list[str]:
    """Produce each opted-in application source project without building or installing."""
    root = root.absolute()
    from governed_feed_trust import ArtifactBuildError

    lines: list[str] = []
    for source in _sources(root):
        declaration = source / _DECLARATION
        if not declaration.exists() and not declaration.is_symlink():
            continue
        try:
            lines.append(_emit(root, source, declaration))
        except (OSError, ValueError, RuntimeError, ArtifactBuildError) as error:
            lines.append(f"SKIP {declaration}: {error}")
    return lines


def bind_source(root: Path, *, source_commit: str, source_tree: str) -> list[str]:
    """Associate the emitted source inputs through the existing version owner."""
    root = root.absolute()
    lines: list[str] = []
    for source, name in _declared(root):
        application = root / "apps" / name
        target = application / "runtime-source.json"
        try:
            lines.append(_bind(root, source, name, source_commit, source_tree))
        except (OSError, ValueError, RuntimeError) as error:
            lines.append(f"SKIP {target}: {error}")
    return lines


def _bind(root: Path, source: Path, name: str, source_commit: str, source_tree: str) -> str:
    application = root / "apps" / name
    target = application / "runtime-source.json"
    if problem := assets.derived_path_problem(target, root, required=False):
        raise ValueError(problem)
    if target.exists():
        raise ValueError("application source association already exists")
    from standalone_python_artifacts import TRUSTED_ROOT

    previous = sys.path[:]
    try:
        sys.path.insert(0, str(TRUSTED_ROOT / "libs/versioned-runtime"))
        import versioned_runtime_identity as owner
        import versioned_runtime_fingerprint as fingerprints
    finally:
        sys.path[:] = previous
    metadata = tomllib.loads((application / "pyproject.toml").read_text(encoding="utf-8"))
    project = metadata.get("project")
    declared = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8")).get("project")
    project_name = project.get("name") if isinstance(project, dict) else None
    version = project.get("version") if isinstance(project, dict) else None
    source_name = declared.get("name") if isinstance(declared, dict) else None
    if (
        not isinstance(project_name, str) or not isinstance(source_name, str)
        or re.sub(r"[-_.]+", "-", project_name).lower() != re.sub(r"[-_.]+", "-", source_name).lower()
        or not isinstance(version, str)
    ):
        raise ValueError("application source project identity is invalid")
    digest = owner.assembly_hash(
        application, native_path=fingerprints.native_path,
        fingerprint=fingerprints.fingerprint_source,
    )
    identity = owner.SourceIdentity(
        name, version, source_commit, source_tree, digest,
        owner.runtime_version(version, source_commit, digest),
    )
    document = identity.document()
    owner.parse_source_identity(document, package_version=version, plugin=name)
    target.write_text(json.dumps(document, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    return f"OK   {target} (source-qualified application identity)"


def bind_promotion_source(root: Path, read_identity: Callable[[], str]) -> list[str]:
    """Keep opted-in source association with its producer, not Git discovery."""
    if not _declared(root.absolute()):
        return []
    commit, tree = read_identity().splitlines()
    return bind_source(root, source_commit=commit, source_tree=tree)


def promotion_outputs(root: Path) -> tuple[str, ...]:
    """Identify complete emitted distributions that bypass development ignores."""
    root = root.absolute()
    return tuple(
        f"apps/{name}" for _source, name in _declared(root)
        if (root / "apps" / name / "runtime-source.json").is_file()
    )
