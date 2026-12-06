"""Emit self-contained application source projects after canonical materialization."""
from __future__ import annotations

import copy
import functools
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import sys
from collections.abc import Callable, Iterator
from typing import Any, NamedTuple, cast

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


class _Entry(NamedTuple):
    """One logical entry of a TOML document: a table header or a key/value pair with its value."""

    start: int
    end: int
    parsed: dict[str, Any]
    header: tuple[str, ...] | None
    array: bool


def _header_path(parsed: Any) -> tuple[str, ...]:
    """The key path a table header names, read from its parsed single-entry document."""
    path: list[str] = []
    while True:
        if isinstance(parsed, list):
            parsed = parsed[0]
        if not isinstance(parsed, dict) or not parsed:
            return tuple(path)
        key, parsed = next(iter(parsed.items()))
        path.append(key)


def _entries(text: str) -> list[_Entry]:
    """The logical entries of ``text``, each the shortest run of lines that is valid TOML alone.

    The TOML parser, not a scanner here, decides where a string, array, inline table or comment
    ends, and the keys of an entry or header are the parsed ones, so quoting, whitespace and
    dotted spelling cannot differ from what the document means.
    """
    offsets = [0]
    for line in text.split("\n"):
        offsets.append(offsets[-1] + len(line) + 1)
    count = len(offsets) - 1 - (1 if text.endswith("\n") or not text else 0)
    entries: list[_Entry] = []
    first = 0
    while first < count:
        for last in range(first + 1, count + 1):
            start, end = offsets[first], min(offsets[last], len(text))
            try:
                parsed = tomllib.loads(text[start:end])
            except tomllib.TOMLDecodeError:
                continue
            opener = text[start:end].lstrip(" \t")
            header = _header_path(parsed) if opener.startswith("[") else None
            entries.append(_Entry(start, end, parsed, header, opener.startswith("[[")))
            first = last
            break
        else:
            raise ValueError("application project manifest has an entry that is not valid TOML")
    return entries


def _prune(value: Any) -> Any:
    """``value`` without empty tables, which a header may or may not leave behind."""
    if isinstance(value, dict):
        return {key: _prune(item) for key, item in value.items() if _prune(item) != {}}
    return [_prune(item) for item in value] if isinstance(value, list) else value


def _discard(parsed: dict[str, Any], key: tuple[str, ...]) -> dict[str, Any] | None:
    """What remains of one parsed entry without its value at ``key``, or None if it has none."""
    node: Any = parsed
    for part in key:
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    remaining = copy.deepcopy(parsed)
    holder = remaining
    for part in key[:-1]:
        holder = holder[part]
    del holder[key[-1]]
    return cast(dict[str, Any], _prune(remaining))


def _replaced(data: dict[str, Any], path: tuple[str, ...], entries: dict[str, Any]) -> dict[str, Any]:
    """``data`` with the table at ``path`` set to ``entries``, or absent when that is empty."""
    result = copy.deepcopy(data)
    node = result
    for part in path[:-1]:
        node = node.setdefault(part, {})
        if not isinstance(node, dict):
            raise ValueError("application project table has a non-table parent: " + ".".join(path))
    if entries:
        node[path[-1]] = entries
    else:
        node.pop(path[-1], None)
    return result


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
    path = tuple(name.split("."))
    expected = _replaced(tomllib.loads(text), path, entries)
    owner: tuple[str, ...] = ()
    owner_array = dropping = placed = False
    cuts: list[list[Any]] = []
    for entry in _entries(text):
        if entry.header is not None:
            owner, owner_array = entry.header, entry.array
            dropping = entry.header[:len(path)] == path
            if dropping:
                # The table's own header is rewritten in place; any subtable header is subsumed by it.
                here = entry.header == path and not entry.array
                cuts.append([entry.start, entry.end, replacement if here else ""])
                placed = placed or here
        elif dropping:
            cuts[-1][1] = entry.end
        elif entry.parsed and not owner_array and owner == path[:len(owner)] and len(owner) < len(path):
            # An inline or dotted definition of the table inside one of its parents.
            rest = _discard(entry.parsed, path[len(owner):])
            if rest:
                raise ValueError("application project table shares an entry with other settings: " + name)
            if rest is not None:
                cuts.append([entry.start, entry.end, ""])
    result = text
    for start, end, new in reversed(cuts):
        result = result[:start] + new + result[end:]
    if not placed:
        result = result.rstrip() + "\n\n" + replacement
    try:
        rewritten = tomllib.loads(result)
    except tomllib.TOMLDecodeError as error:
        raise ValueError("application project table could not be rewritten: " + name) from error
    if _prune(rewritten) != _prune(expected):
        raise ValueError("application project table could not be rewritten: " + name)
    return result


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


def _first_party(root: Path) -> set[str]:
    """Names of the repository's own Python projects, which no package index can supply."""
    from standalone_python_artifacts import COMPONENTS

    directories = {root / location for location in COMPONENTS.values()}
    for parent in ("plugins", "libs"):
        if (root / parent).is_dir():
            directories |= {entry for entry in (root / parent).iterdir() if entry.is_dir()}
    names: set[str] = set()
    for directory in directories:
        try:
            project = tomllib.loads((directory / "pyproject.toml").read_text(encoding="utf-8")).get("project")
        except (OSError, ValueError):
            continue
        name = project.get("name") if isinstance(project, dict) else None
        if isinstance(name, str):
            names.add(_normalized(name))
    return names


def _close_manifest(text: str, source: Path, first_party: set[str]) -> tuple[str, list[str]]:
    """Keep first-party requirements inside the project's own source closure.

    A source-form install locks every extra and dependency group, and a sibling application
    outside the copied tree resolves from no index. Integration extras and groups that name one
    are emptied of that requirement, matching a prepared footprint that selects no extras; a base
    dependency on one, from the project or a library it copies, has no such fallback and refuses.
    A requirement also reaches a sibling through the extras it selects on a copied library, so those
    are followed through the copied libraries' own extras, and through the application's own extras
    when a base dependency selects them, since those extras are then part of the mandatory closure.
    """
    data = tomllib.loads(text)
    project = data["project"]
    reached = list(_path_sources(source, _setting(data, "tool", "uv", "sources")))
    closure = {_normalized(str(project.get("name", "")))} | {_normalized(name) for name, _local in reached}

    def requirements(value: Any) -> list[Any]:
        if not isinstance(value, list):
            raise ValueError("application source requirements must be lists")
        return value

    root_name = _normalized(str(project.get("name", "")))
    carried_projects: list[dict[str, Any]] = []
    libraries: dict[str, dict[str, list[Any]]] = {
        root_name: {
            _normalized(extra): requirements(items)
            for extra, items in _setting(project, "optional-dependencies").items()
        },
    }
    for name, local in reached:
        if (local / "pyproject.toml").is_file():
            carried = tomllib.loads((local / "pyproject.toml").read_text(encoding="utf-8")).get("project")
            if isinstance(carried, dict):
                carried_projects.append(carried)
                # A marker-specific source carries several copies; a copy's extras may differ.
                for extra, items in _setting(carried, "optional-dependencies").items():
                    libraries.setdefault(_normalized(name), {}).setdefault(
                        _normalized(extra), [],
                    ).extend(requirements(items))

    def outside(
        requirement: Any, mandatory: bool, followed: frozenset[tuple[str, str]] = frozenset(),
    ) -> list[str]:
        """First-party projects outside the closure that a requirement reaches, through selected extras.

        The application's own extras are trimmed, so a selection of one reaches a sibling only
        from a base dependency, where it is part of the mandatory closure and trimming cannot help.
        """
        match = re.match(
            r"\s*([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(?:\[([^\]]*)\])?", str(requirement),
        )
        if match is None:
            return []
        name = _normalized(match.group(1))
        if name in first_party and name not in closure:
            return [name]
        if name == root_name and not mandatory:
            return []
        found: set[str] = set()
        for extra in (part.strip() for part in (match.group(2) or "").split(",")):
            key = (name, _normalized(extra))
            if extra and key not in followed:
                for item in libraries.get(name, {}).get(key[1], []):
                    found.update(outside(item, mandatory, followed | {key}))
        return sorted(found)

    # A copied library's own base dependencies are locked with the application's.
    base = list(requirements(project.get("dependencies", [])))
    for library in carried_projects:
        base += requirements(library.get("dependencies", []))
    if blocked := sorted({name for item in base for name in outside(item, True)}):
        raise ValueError(
            "application source requires first-party projects outside its source closure: "
            + ", ".join(blocked),
        )
    omitted: list[str] = []

    def keep(table: dict[str, Any], label: str) -> dict[str, Any]:
        kept = {}
        for key, items in table.items():
            items = requirements(items)
            kept[key] = [item for item in items if not outside(item, False)]
            omitted.extend(
                f"{label}:{key}:{name}" for item in items for name in outside(item, False)
            )
        return kept

    extras = keep(_setting(project, "optional-dependencies"), "extra")
    groups = keep(_setting(data, "dependency-groups"), "group")
    if extras != project.get("optional-dependencies", {}):
        text = _table(text, "project.optional-dependencies", extras)
    if groups != data.get("dependency-groups", {}):
        text = _table(text, "dependency-groups", groups)
    tomllib.loads(text)
    return text, omitted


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


def _emit(root: Path, source: Path, declaration: Path, first_party: Callable[[], set[str]]) -> str:
    """Emit one declared application and return its report line.

    ``first_party`` yields the repository's own project names, scanned at most once per run.
    """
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
    omitted: list[str] = []
    embedded = bool(_embedded(source))
    if not embedded:
        manifest, omitted = _close_manifest(manifest, source, first_party())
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
    note = f"; omitted outside its source closure: {', '.join(omitted)}" if omitted else ""
    kind = "embedded application source" if embedded else "application source"
    return f"OK   {destination} <- {source} ({kind}{note})"


def materialize(root: Path) -> list[str]:
    """Produce each opted-in application source project without building or installing."""
    root = root.absolute()
    from governed_feed_trust import ArtifactBuildError

    lines: list[str] = []
    first_party = functools.cache(lambda: _first_party(root))
    for source in _sources(root):
        declaration = source / _DECLARATION
        if not declaration.exists() and not declaration.is_symlink():
            continue
        try:
            lines.append(_emit(root, source, declaration, first_party))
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
