"""Emit self-contained application source projects after canonical materialization."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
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


def _headers(text: str) -> list[tuple[int, int]]:
    """Spans of the table header lines, found outside strings and multi-line values.

    A line inside a multi-line string or array that merely starts with a bracket is part of
    that value, so it neither opens nor ends a table.
    """
    return [(start, end) for start, end in _entries(text) if text[start:end].lstrip(" \t").startswith("[")]


def _sections(text: str, name: str) -> list[tuple[int, int, int]]:
    """The header start, body start and end of each ``[name]`` table, ending at the next header."""
    headers = _headers(text)
    opener = "[" + name + "]"
    return [
        (start, end, headers[index + 1][0] if index + 1 < len(headers) else len(text))
        for index, (start, end) in enumerate(headers)
        if text[start:end].lstrip(" \t").startswith(opener)
    ]


def _table(text: str, name: str, entries: dict[str, Any]) -> str:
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
    parts = name.split(".")
    regions = _sections(text, name)
    if len(regions) > 1:
        raise ValueError("ambiguous application project table")
    if regions:
        (begin, _body, finish), = regions
        result = text[:begin] + replacement + text[finish:]
    else:
        # No table header: the table may instead be an inline or dotted entry of its parent.
        for split in range(len(parts)):
            text = _without_entries(text, ".".join(parts[:split]), tuple(parts[split:]))
        result = text.rstrip() + "\n\n" + replacement
    current: Any = tomllib.loads(result)
    for part in parts:
        current = current.get(part, {}) if isinstance(current, dict) else None
    if current != entries:
        raise ValueError("application project table could not be rewritten: " + name)
    return result


def _entries(body: str) -> list[tuple[int, int]]:
    """Spans of the lines of a table body, each key/value entry kept whole across its value."""
    spans: list[tuple[int, int]] = []
    start = depth = index = 0
    while index < len(body):
        character = body[index]
        if character == "#":
            end = body.find("\n", index)
            index = len(body) if end < 0 else end
            continue
        if body.startswith(('"""', "'''"), index):
            quote = body[index:index + 3]
            index += 3
            while index < len(body) and not body.startswith(quote, index):
                index += 2 if quote[0] == '"' and body[index] == "\\" else 1
            # The closing delimiter may follow up to two quotes of the string's own content.
            while body.startswith(quote[0], index):
                index += 1
            continue
        if character in "\"'":
            index += 1
            while index < len(body) and body[index] not in (character, "\n"):
                index += 2 if character == '"' and body[index] == "\\" else 1
            index += 1
            continue
        if character in "[{":
            depth += 1
        elif character in "]}":
            depth -= 1
        elif character == "\n" and depth <= 0:
            spans.append((start, index + 1))
            start = index + 1
        index += 1
    if start < len(body):
        spans.append((start, len(body)))
    return spans


def _without_entries(text: str, header: str, key: tuple[str, ...]) -> str:
    """Drop inline and dotted definitions of ``key`` from the body of ``[header]`` (root if empty)."""
    if header:
        sections = _sections(text, header)
        if not sections:
            return text
        _opener, begin, finish = sections[0]
    else:
        headers = _headers(text)
        begin, finish = 0, headers[0][0] if headers else len(text)
    body = text[begin:finish]
    segments = (r"(?:" + re.escape(part) + "|\"" + re.escape(part) + "\"|'" + re.escape(part) + "')" for part in key)
    entry = re.compile(r"[ \t]*" + r"[ \t]*\.[ \t]*".join(segments) + r"[ \t]*[=.]")
    kept: list[str] = []
    position = 0
    for start, end in _entries(body):
        if entry.match(body, start):
            kept.append(body[position:start])
            position = end
    kept.append(body[position:])
    return text[:begin] + "".join(kept) + text[finish:]


def _embedded(source: Path) -> dict[str, tuple[Path, dict[str, Any]]]:
    from standalone_build import embedded_projects as select_embedded

    return cast(Callable[[Path], dict[str, tuple[Path, dict[str, Any]]]], select_embedded)(source)


def _project_manifest(source: Path) -> str:
    text = (source / "pyproject.toml").read_text(encoding="utf-8")
    data = tomllib.loads(text)
    embedded = _embedded(source)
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


def _path_sources(source: Path, mappings: dict[str, Any]) -> Iterator[tuple[str, Path]]:
    """Each local path-source tree the project reaches, transitively, with its dependency name."""
    from python_project_inventory import contained_path
    from uv_editable_ref import read_uv_sources

    pending = [(source, mappings)]
    seen: set[Path] = set()
    while pending:
        current, sources = pending.pop()
        for name, mapping in sources.items():
            for entry in mapping if isinstance(mapping, list) else [mapping]:
                if isinstance(entry, dict) and "path" in entry:
                    local = contained_path(current / entry["path"], source)
                    if local in seen:
                        continue
                    seen.add(local)
                    yield name, local
                    if local.is_dir():
                        pending.append((local, read_uv_sources(local)))


def _local_members(source: Path, mappings: dict[str, Any]) -> dict[str, Path]:
    """Files of every local path-source tree the emitted project reaches, nested where they are."""
    members: dict[str, Path] = {}
    for _name, local in _path_sources(source, mappings):
        for path in local.rglob("*") if local.is_dir() else [local]:
            if path.is_file():
                members[path.relative_to(source).as_posix()] = path
    return members


def _normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _first_party(root: Path) -> dict[str, Path | None]:
    """The repository's own Python projects, which no package index can supply, by name.

    A name that two projects share maps to None: no one of them can stand in for it.
    """
    from standalone_python_artifacts import COMPONENTS

    directories = {root / location for location in COMPONENTS.values()}
    for parent in ("plugins", "libs"):
        if (root / parent).is_dir():
            directories |= {entry for entry in (root / parent).iterdir() if entry.is_dir()}
    projects: dict[str, Path | None] = {}
    for directory in sorted(directories):
        try:
            project = tomllib.loads((directory / "pyproject.toml").read_text(encoding="utf-8")).get("project")
        except (OSError, ValueError):
            continue
        name = project.get("name") if isinstance(project, dict) else None
        if isinstance(name, str):
            key = _normalized(name)
            projects[key] = None if key in projects else directory
    return projects


def _requirement(requirement: Any) -> tuple[str, tuple[str, ...]] | None:
    """The normalized project name and the extras a requirement string selects."""
    match = re.match(
        r"\s*([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(?:\[([^\]]*)\])?", str(requirement),
    )
    if match is None:
        return None
    extras = tuple(_normalized(part.strip()) for part in (match.group(2) or "").split(",") if part.strip())
    return _normalized(match.group(1)), extras


def _requirements(value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise ValueError("application source requirements must be lists")
    return value


def _relative(target: str, start: str) -> str:
    """The path from one emitted directory to another, both relative to the application root."""
    destination, origin = PurePosixPath(target).parts, PurePosixPath(start).parts
    common = 0
    while common < min(len(destination), len(origin)) and destination[common] == origin[common]:
        common += 1
    return "/".join([".."] * (len(origin) - common) + list(destination[common:])) or "."


def _tree(directory: Path) -> dict[str, str]:
    """Every file of a project by content, to tell identical copies from divergent ones."""
    return {
        path.relative_to(directory).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in directory.rglob("*") if path.is_file()
    }


@dataclass
class _Placed:
    """A project the emitted tree gains, with the project that contained it at the source."""

    directory: Path
    container: Path
    location: str
    name: str


@dataclass
class _Closure:
    """The first-party projects the emitted tree carries, and what carrying siblings adds to it."""

    names: set[str]
    extras: dict[str, dict[str, list[Any]]] = field(default_factory=dict)
    where: dict[str, str] = field(default_factory=dict)
    origin: dict[str, Path] = field(default_factory=dict)
    directories: dict[Path, str] = field(default_factory=dict)
    base: list[Any] = field(default_factory=list)
    placed: list[_Placed] = field(default_factory=list)
    adopted: list[str] = field(default_factory=list)
    files: dict[str, Path] = field(default_factory=dict)
    texts: dict[str, str] = field(default_factory=dict)


def _register(closure: _Closure, name: str, data: dict[str, Any]) -> list[Any]:
    """Record a carried project's extras, and return its base dependencies."""
    project = data.get("project")
    if not isinstance(project, dict):
        return []
    closure.extras[name] = {
        _normalized(extra): _requirements(items)
        for extra, items in _setting(project, "optional-dependencies").items()
    }
    return _requirements(project.get("dependencies", []))


def _place(closure: _Closure, name: str, directory: Path, location: str) -> bool:
    """Choose where a project lands; False when an identical copy is already there."""
    if name in closure.where:
        existing = closure.origin[name]
        if existing != directory and _tree(existing) != _tree(directory):
            raise ValueError(f"the copies of {name} differ")
        closure.directories[directory] = closure.where[name]
        return False
    for taken in closure.where.values():
        if location == taken or location.startswith(taken + "/") or taken.startswith(location + "/"):
            raise ValueError(f"{name} and another project both need {location}")
    closure.where[name] = location
    closure.origin[name] = directory
    closure.directories[directory] = location
    closure.names.add(name)
    return True


def _application(root: Path, directory: Path | None) -> bool:
    """Whether a project is one of the repository's applications, rather than a library."""
    from standalone_python_artifacts import COMPONENTS

    return directory is not None and (
        directory.parent == root / "plugins" or directory in {root / location for location in COMPONENTS.values()}
    )


def _adopt(root: Path, directory: Path, closure: _Closure, name: str) -> None:
    """Carry a sibling application, flat beside the libraries it brings, inside the emitted tree."""
    from python_project_inventory import contained_path
    from uv_editable_ref import materialized_local_source_problems

    if _embedded(directory):
        raise ValueError("it embeds its own libraries")
    if problems := materialized_local_source_problems(directory):
        raise ValueError("; ".join(problems))
    data = tomllib.loads((directory / "pyproject.toml").read_text(encoding="utf-8"))
    location = f"libs/{name}"
    _place(closure, name, contained_path(directory, root), location)
    closure.placed.append(_Placed(directory, directory, location, name))
    closure.adopted.append(name)
    closure.base += _register(closure, name, data)
    for key, local in _path_sources(directory, _setting(data, "tool", "uv", "sources")):
        library = _normalized(key)
        folder = f"libs/{local.name}"
        if not _place(closure, library, local, folder):
            continue
        closure.placed.append(_Placed(local, directory, folder, library))
        for path in (local.rglob("*") if local.is_dir() else ()):
            relative = path.relative_to(local).as_posix()
            if path.is_file() and relative != "pyproject.toml":
                closure.files[f"{folder}/{relative}"] = path
        if (local / "pyproject.toml").is_file():
            closure.base += _register(
                closure, library, tomllib.loads((local / "pyproject.toml").read_text(encoding="utf-8")),
            )
    members = _project_members(root, directory, data, _resources(directory, root), {})
    for relative, path in members.items():
        closure.files[f"{location}/{relative}"] = path
    if "setup.py" in members:
        closure.files[f"{location}/{_HELPER}"] = root / "libs/versioned-runtime/standalone_build.py"
    closure.texts[f"{location}/MANIFEST.in"] = _manifest_in(members)


def _placed_manifest(closure: _Closure, placed: _Placed, text: str) -> str:
    """A carried project's manifest, its local sources pointing at the emitted layout.

    A project locks with the sources it declares itself, so each carried first-party requirement
    it makes names its emitted copy, whether or not the source tree already declared one.
    """
    from python_project_inventory import contained_path

    data = tomllib.loads(text)
    mappings = _setting(data, "tool", "uv", "sources")

    def repoint(entry: Any) -> Any:
        if isinstance(entry, dict) and "path" in entry:
            target = closure.directories.get(contained_path(placed.directory / entry["path"], placed.container))
            if target is not None:
                return {**entry, "path": _relative(target, placed.location)}
        return entry

    updated = {
        key: [repoint(item) for item in mapping] if isinstance(mapping, list) else repoint(mapping)
        for key, mapping in mappings.items()
    }
    project = data.get("project")
    if isinstance(project, dict):
        requirements = _requirements(project.get("dependencies", []))
        for items in _setting(project, "optional-dependencies").values():
            requirements += _requirements(items)
        declared = {_normalized(key) for key in mappings}
        for requirement in requirements:
            parsed = _requirement(requirement)
            if parsed and parsed[0] in closure.where and parsed[0] != placed.name and parsed[0] not in declared:
                updated[parsed[0]] = {"path": _relative(closure.where[parsed[0]], placed.location)}
    return _table(text, "tool.uv.sources", updated) if updated != mappings else text


def _close_manifest(text: str, source: Path, root: Path) -> tuple[str, list[str], _Closure]:
    """Keep first-party requirements inside the project's own source closure.

    A source-form install locks every extra and dependency group, and a sibling application
    outside the copied tree resolves from no index. Integration extras and groups that name one
    are emptied of that requirement, matching a prepared footprint that selects no extras. A base
    dependency on one is satisfied by carrying that application, flat beside its libraries, in the
    emitted tree, so the install resolves it from there; one that is not an application, or that
    cannot be carried, refuses, as does one a copied library makes, which this tree cannot rewrite.
    A requirement also reaches a sibling through the extras it selects on a carried project, so
    those are followed through the carried projects' own extras.
    """
    data = tomllib.loads(text)
    project = data["project"]
    first_party = _first_party(root)
    reached = list(_path_sources(source, _setting(data, "tool", "uv", "sources")))
    closure = _Closure(names={_normalized(str(project.get("name", "")))})
    libraries: list[Any] = []
    copied: set[str] = set()
    for name, local in reached:
        key = _normalized(name)
        copied.add(key)
        closure.names.add(key)
        closure.where.setdefault(key, local.relative_to(source).as_posix())
        closure.origin.setdefault(key, local)
        closure.directories[local] = local.relative_to(source).as_posix()
        if (local / "pyproject.toml").is_file():
            libraries += _register(
                closure, key, tomllib.loads((local / "pyproject.toml").read_text(encoding="utf-8")),
            )

    def outside(
        requirement: Any, sink: set[str] | None = None, followed: frozenset[tuple[str, str]] = frozenset(),
        through: bool = False,
    ) -> list[str]:
        """First-party projects outside the closure that a requirement reaches, through selected extras.

        A name reached through the extras of a library the source already copies goes to the sink as
        well: that library's manifest is copied unchanged, so it cannot gain a source for it.
        """
        parsed = _requirement(requirement)
        if parsed is None:
            return []
        name, extras = parsed
        if name in first_party and name not in closure.names:
            if through and sink is not None:
                sink.add(name)
            return [name]
        found: set[str] = set()
        for extra in extras:
            if (name, extra) not in followed:
                for item in closure.extras.get(name, {}).get(extra, []):
                    found.update(outside(item, sink, followed | {(name, extra)}, through or name in copied))
        return sorted(found)

    def refuse(blocked: list[str]) -> ValueError:
        return ValueError(
            "application source requires first-party projects outside its source closure: " + ", ".join(blocked),
        )

    # A copied library's own base dependencies are locked with the application's.
    fixed = {name for item in libraries for name in outside(item)}
    base = _requirements(project.get("dependencies", []))
    if fixed:
        raise refuse(sorted(fixed | {name for item in base for name in outside(item)}))
    while True:
        stuck: set[str] = set()
        blocked = sorted({name for item in [*base, *closure.base] for name in outside(item, stuck)})
        if stuck:
            raise refuse(sorted(stuck | set(blocked)))
        if not blocked:
            break
        carried = [
            (name, directory) for name in blocked
            if (directory := first_party.get(name)) and _application(root, directory)
        ]
        if not carried:
            raise refuse(blocked)
        name, directory = carried[0]
        try:
            _adopt(root, directory, closure, name)
        except ValueError as error:
            raise refuse([f"{name} ({error})"]) from error
    omitted: list[str] = []

    def keep(table: dict[str, Any], label: str) -> dict[str, Any]:
        kept = {}
        for key, items in table.items():
            items = _requirements(items)
            kept[key] = [item for item in items if not outside(item)]
            omitted.extend(
                f"{label}:{key}:{name}" for item in items for name in outside(item)
            )
        return kept

    extras = keep(_setting(project, "optional-dependencies"), "extra")
    groups = keep(_setting(data, "dependency-groups"), "group")
    if extras != project.get("optional-dependencies", {}):
        text = _table(text, "project.optional-dependencies", extras)
    if groups != data.get("dependency-groups", {}):
        text = _table(text, "dependency-groups", groups)
    if closure.placed:
        mappings = _setting(data, "tool", "uv", "sources")
        declared = {_normalized(key) for key in mappings}
        carried_names = {placed.name for placed in closure.placed}
        added = {
            parsed[0]: {"path": closure.where[parsed[0]]}
            for item in [*base, *(item for items in [*extras.values(), *groups.values()] for item in items)]
            if (parsed := _requirement(item)) and parsed[0] in carried_names and parsed[0] not in declared
        }
        if added:
            text = _table(text, "tool.uv.sources", {**mappings, **added})
        for placed in closure.placed:
            path = placed.directory / "pyproject.toml"
            if not path.is_file():
                continue
            original = path.read_text(encoding="utf-8")
            rewritten = _placed_manifest(closure, placed, original)
            if rewritten == original:
                closure.files[f"{placed.location}/pyproject.toml"] = path
            else:
                closure.texts[f"{placed.location}/pyproject.toml"] = rewritten
    tomllib.loads(text)
    return text, omitted, closure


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


def _manifest_in(members: dict[str, Path]) -> str:
    return (
        ("include " + _HELPER + "\n" if "setup.py" in members else "")
        + ("include _build_runtime_resource.py\n" if "_build_runtime_resource.py" in members else "")
        + "recursive-include src *\n"
    )


def _project_members(
    root: Path, source: Path, data: dict[str, Any], resources: dict[str, Path], local: dict[str, Path],
) -> dict[str, Path]:
    """The files of one project's source that its emitted copy carries, keyed by emitted path."""
    from python_project_inventory import contained_path

    members = {
        path.relative_to(source).as_posix(): path
        for path in (source / "src").rglob("*") if path.is_file()
    }
    members.update({
        entry: source / entry
        for entry in ("README.md", "LICENSE", "setup.py", "_build_runtime_resource.py")
        if (source / entry).exists() or (source / entry).is_symlink()
    })
    members.update(local)
    for entry, path in _data_files(source, data).items():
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
    return members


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
    if not isinstance(tomllib.loads(manifest).get("project"), dict):
        raise ValueError("application source requires a [project] table")
    local = _local_members(source, _setting(tomllib.loads(manifest), "tool", "uv", "sources"))
    omitted: list[str] = []
    closure = _Closure(names=set())
    if not _embedded(source):
        manifest, omitted, closure = _close_manifest(manifest, source, root)
    metadata = tomllib.loads(manifest)["project"]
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
    members = _project_members(root, source, tomllib.loads(manifest), resources, local)
    for entry, path in closure.files.items():
        if members.setdefault(entry, path) != path and members[entry].read_bytes() != path.read_bytes():
            raise ValueError("carried sibling application input collides with a project input")
    if closure.files or closure.texts:
        carried = [*members, *closure.texts]
        if (
            any(entry in members for entry in closure.texts)
            or len({entry.casefold() for entry in carried}) != len(carried)
        ):
            raise ValueError("carried sibling application input collides with a project input")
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
    for entry, text in closure.texts.items():
        (destination / entry).write_text(text, encoding="utf-8", newline="\n")
    (destination / "pyproject.toml").write_text(manifest, encoding="utf-8", newline="\n")
    (destination / "MANIFEST.in").write_text(_manifest_in(members), encoding="utf-8", newline="\n")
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
    note = f"; omitted outside its source closure: {', '.join(omitted)}" if omitted else ""
    if closure.placed:
        adopted = sorted(placed.name for placed in closure.placed if placed.name in closure.adopted)
        note += f"; carried sibling applications: {', '.join(adopted)}"
    return f"OK   {destination} <- {source} (embedded application source{note})"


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
