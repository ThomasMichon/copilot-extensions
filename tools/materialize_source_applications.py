"""Emit self-contained application source projects after canonical materialization."""
from __future__ import annotations

import copy
import functools
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any, NamedTuple, cast

import materialize_installer_engine as assets
from promotion_complete_source import _path as source_path
from promotion_release_scope import load_scope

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
_OUTSIDE = "application source requires first-party projects outside its source closure: "


class ApplicationOmitted(ValueError):
    """A declared application cannot be carried by this tree, which leaves the rest of promotion intact."""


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
    return [(source, name) for source in _sources(root) if (name := _declared_name(source / _DECLARATION))]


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


def _path_sources(
    source: Path, mappings: dict[str, Any], conditional: set[str] | None = None,
) -> Iterator[tuple[str, Path]]:
    """Each local path-source tree the project reaches, transitively, with its dependency name.

    Names whose sources depend on a marker, extra or group are added to `conditional` when given.
    """
    from python_project_inventory import contained_path
    from uv_editable_ref import read_uv_sources

    pending = [(source, mappings)]
    seen: set[Path] = set()
    while pending:
        current, sources = pending.pop()
        for name, mapping in sources.items():
            entries = mapping if isinstance(mapping, list) else [mapping]
            if conditional is not None and any(
                isinstance(entry, dict) and {"marker", "extra", "group"} & entry.keys() for entry in entries
            ):
                conditional.add(_normalized(name))
            for entry in entries:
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
    """The normalized project name and extras of a complete PEP 508 name requirement, else it refuses.

    A direct reference, a local path or trailing text refuses, since sibling adoption depends on the parse.
    """
    from packaging.requirements import InvalidRequirement, Requirement

    if isinstance(requirement, dict) and set(requirement) == {"include-group"}:
        return None
    try:
        if not isinstance(requirement, str):
            raise InvalidRequirement("not a string")
        parsed = Requirement(requirement)
        if parsed.url is not None:
            raise InvalidRequirement("a direct reference")
    except InvalidRequirement as error:
        raise ValueError(f"application source requirement {requirement!r} is not a PEP 508 name: {error}") from error
    return _normalized(parsed.name), tuple(sorted({_normalized(extra) for extra in parsed.extras}))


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


def _tree(closure: _Closure, directory: Path) -> dict[str, str]:
    """Every file of a project by content, to tell identical copies from divergent ones."""
    if directory not in closure.trees:
        files = [directory] if directory.is_file() else [path for path in directory.rglob("*") if path.is_file()]
        closure.trees[directory] = {
            "" if path == directory else path.relative_to(directory).as_posix(): hashlib.sha256(
                path.read_bytes(),
            ).hexdigest()
            for path in files
        }
    return closure.trees[directory]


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
    conditional: set[str] = field(default_factory=set)
    extras: dict[str, dict[str, list[Any]]] = field(default_factory=dict)
    where: dict[str, str] = field(default_factory=dict)
    origin: dict[str, Path] = field(default_factory=dict)
    directories: dict[Path, str] = field(default_factory=dict)
    base: list[Any] = field(default_factory=list)
    placed: list[_Placed] = field(default_factory=list)
    adopted: list[str] = field(default_factory=list)
    files: dict[str, Path] = field(default_factory=dict)
    texts: dict[str, str] = field(default_factory=dict)
    trees: dict[Path, dict[str, str]] = field(default_factory=dict)


def _register(closure: _Closure, name: str, data: dict[str, Any]) -> list[Any]:
    """Record a carried project's extras, and return its base dependencies.

    A marker-specific source carries several copies of one project; a copy's extras may differ,
    so each registration adds to what an earlier copy recorded.
    """
    project = data.get("project")
    if not isinstance(project, dict):
        return []
    recorded = closure.extras.setdefault(name, {})
    for extra, items in _setting(project, "optional-dependencies").items():
        recorded.setdefault(_normalized(extra), []).extend(_requirements(items))
    return _requirements(project.get("dependencies", []))


def _place(closure: _Closure, name: str, directory: Path, location: str) -> bool:
    """Choose where a project lands; False when an identical copy is already there."""
    if name in closure.where:
        existing = closure.origin[name]
        if existing != directory and _tree(closure, existing) != _tree(closure, directory):
            raise ApplicationOmitted(f"the copies of {name} differ")
        closure.directories[directory] = closure.where[name]
        return False
    for taken in closure.where.values():
        if location == taken or location.startswith(taken + "/") or taken.startswith(location + "/"):
            raise ApplicationOmitted(f"{name} and another project both need {location}")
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


def _unclaimed(first_party: dict[str, Path | None], root: Path, name: str, origin: str = "") -> str:
    """A first-party project that cannot be carried, with the reasons the source refuses it."""
    directory = first_party.get(name)
    reasons = [origin] if origin else []
    if directory is None:
        reasons.insert(0, "ambiguous: more than one project has this name")
    elif not _application(root, directory):
        reasons.insert(0, "not an application")
    return f"{name} ({'; '.join(reasons)})" if reasons else name


def _adopt(root: Path, directory: Path, closure: _Closure, name: str) -> None:
    """Carry a sibling application, flat beside the libraries it brings, inside the emitted tree."""
    from python_project_inventory import contained_path
    from uv_editable_ref import materialized_local_source_problems

    if _embedded(directory):
        raise ApplicationOmitted("it embeds its own libraries")
    if problems := materialized_local_source_problems(directory):
        raise ValueError("; ".join(problems))
    data = tomllib.loads((directory / "pyproject.toml").read_text(encoding="utf-8"))
    location = f"libs/{name}"
    _place(closure, name, contained_path(directory, root), location)
    closure.placed.append(_Placed(directory, directory, location, name))
    closure.adopted.append(name)
    closure.base += _register(closure, name, data)
    for key, local in _path_sources(directory, _setting(data, "tool", "uv", "sources"), closure.conditional):
        library = _normalized(key)
        folder = f"libs/{local.name}"
        if not _place(closure, library, local, folder):
            continue
        closure.placed.append(_Placed(local, directory, folder, library))
        if local.is_file():
            closure.files[folder] = local
        else:
            for path in local.rglob("*"):
                relative = path.relative_to(local).as_posix()
                if path.is_file() and relative != "pyproject.toml":
                    closure.files[f"{folder}/{relative}"] = path
        if (manifest := local / "pyproject.toml").is_file():
            closure.base += _register(closure, library, tomllib.loads(manifest.read_text(encoding="utf-8")))
    members = _project_members(root, directory, data, _resources(directory, root), {})
    for relative, path in members.items():
        closure.files[f"{location}/{relative}"] = path
    if "setup.py" in members:
        closure.files[f"{location}/{_HELPER}"] = root / "libs/versioned-runtime/standalone_build.py"
    closure.texts[f"{location}/MANIFEST.in"] = _manifest_in(members)


def _carried_sources(
    mappings: dict[str, Any], names: Iterable[str], closure: _Closure, owner: str, start: str = "",
) -> dict[str, Any]:
    """The source mappings with each named carried project pointing at its copy, as a path source already does.

    A Git, URL or index source repoints to the copy; sources chosen by marker, extra or group refuse.
    """
    keys = {_normalized(key): key for key in mappings}
    updated = dict(mappings)
    for name in dict.fromkeys(names):
        key = keys.get(name, name)
        mapping = updated.get(key)
        entries = mapping if isinstance(mapping, list) else [mapping]
        if entries and all(isinstance(entry, dict) and "path" in entry for entry in entries):
            continue
        chosen = isinstance(mapping, list) or {"marker", "extra", "group"} & set(mapping or {})
        if chosen or (mapping is None and name in closure.conditional):
            raise ApplicationOmitted(f"{name} has marker-specific sources, which {owner} cannot repeat")
        updated[key] = {"path": _relative(closure.where[name], start)}
    return updated


def _placed_manifest(closure: _Closure, placed: _Placed, text: str) -> str:
    """A carried project's manifest, its local sources pointing at the emitted layout.

    A project locks with the sources it declares itself, so each carried first-party requirement
    it makes, in its dependencies, extras or dependency groups, names its emitted copy, whether or
    not the source tree already declared one.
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
        tables = [_setting(project, "optional-dependencies"), _setting(data, "dependency-groups")]
        requirements += [item for table in tables for items in table.values() for item in _requirements(items)]
        names = [
            parsed[0] for requirement in requirements
            if (parsed := _requirement(requirement)) and parsed[0] in closure.where and parsed[0] != placed.name
        ]
        updated = _carried_sources(updated, names, closure, placed.name, placed.location)
    return _table(text, "tool.uv.sources", updated) if updated != mappings else text


def _close_manifest(
    text: str, source: Path, root: Path, first_party: dict[str, Path | None],
) -> tuple[str, list[str], _Closure]:
    """Keep first-party requirements inside the project's own source closure.

    A source-form install locks every extra and dependency group, and a sibling application
    outside the copied tree resolves from no index. Extras and groups that name one are emptied of
    that requirement, matching a prepared footprint that selects no extras. A base dependency on
    one is satisfied by carrying that application, flat beside its libraries, in the emitted tree;
    one that is not an application, or cannot be carried, refuses, as does one a copied library
    makes, which this tree cannot rewrite. A requirement also reaches a sibling through the extras
    it selects on a carried project, followed through those projects' own extras and through the
    application's own extras when a base dependency selects them, as those are then mandatory.
    """
    data = tomllib.loads(text)
    project = data["project"]
    conditional: set[str] = set()
    reached = list(_path_sources(source, _setting(data, "tool", "uv", "sources"), conditional))
    root_name = _normalized(str(project.get("name", "")))
    closure = _Closure(names={root_name}, conditional=conditional)
    closure.extras[root_name] = {
        _normalized(extra): _requirements(items)
        for extra, items in _setting(project, "optional-dependencies").items()
    }
    libraries: list[Any] = []
    copied: set[str] = set()
    for name, local in reached:
        key = _normalized(name)
        copied.add(key)
        closure.names.add(key)
        closure.where.setdefault(key, local.relative_to(source).as_posix())
        closure.origin.setdefault(key, local)
        closure.directories[local] = local.relative_to(source).as_posix()
        if (manifest := local / "pyproject.toml").is_file():
            libraries += _register(closure, key, tomllib.loads(manifest.read_text(encoding="utf-8")))

    def outside(
        requirement: Any, sink: set[str] | None = None, followed: frozenset[tuple[str, str]] = frozenset(),
        through: bool = False, mandatory: bool = True, copied_extras: bool = True,
    ) -> list[str]:
        """First-party projects outside the closure that a requirement reaches, through selected extras.

        A name reached through the extras of a library the source already copies also goes to the sink:
        that library's manifest is copied unchanged, so it cannot gain a source for it. The
        application's own extras are trimmed, so one reaches a sibling only from a base dependency.
        Without `copied_extras`, only names that do not depend on a copied library's extras are found.
        """
        parsed = _requirement(requirement)
        if parsed is None:
            return []
        name, extras = parsed
        if name in first_party and name not in closure.names:
            if through and sink is not None:
                sink.add(name)
            return [name]
        if name == root_name and not mandatory:
            return []
        found: set[str] = set()
        for extra in extras if copied_extras or name not in copied else ():
            if (name, extra) not in followed:
                for item in closure.extras.get(name, {}).get(extra, []):
                    found.update(
                        outside(
                            item, sink, followed | {(name, extra)}, through or name in copied, mandatory, copied_extras,
                        ),
                    )
        return sorted(found)

    def refuse(blocked: Iterable[str], origin: str = "", via: Collection[str] = ()) -> ValueError:
        listed = [_unclaimed(first_party, root, name, origin if name in via else "") for name in sorted(blocked)]
        return ApplicationOmitted(_OUTSIDE + ", ".join(listed))

    # A copied library's own base dependencies are locked with the application's.
    fixed = {name for item in libraries for name in outside(item)}
    base = _requirements(project.get("dependencies", []))
    if fixed:
        raise refuse(
            fixed | {name for item in base for name in outside(item)},
            "a copied library's base dependency, whose manifest cannot be rewritten", fixed,
        )
    while True:
        stuck: set[str] = set()
        every = [*base, *closure.base]
        blocked = sorted({name for item in every for name in outside(item, stuck)})
        if not blocked:
            break
        # Names a copied library's extras reach are adopted when the application requires them directly.
        direct = {name for item in every for name in outside(item, copied_extras=False)}
        carried = [
            (name, directory) for name in sorted(direct)
            if (directory := first_party.get(name)) and _application(root, directory)
        ]
        if not carried:
            raise refuse(blocked, "reached through a copied library's extra, whose manifest cannot be rewritten", stuck)
        name, directory = carried[0]
        try:
            _adopt(root, directory, closure, name)
        except ApplicationOmitted as error:
            raise ApplicationOmitted(f"{_OUTSIDE}{name} ({error})") from error
    omitted: list[str] = []

    def keep(table: dict[str, Any], label: str) -> dict[str, Any]:
        kept = {}
        for key, items in table.items():
            items = _requirements(items)
            kept[key] = [item for item in items if not outside(item, mandatory=False)]
            omitted.extend(f"{label}:{key}:{name}" for item in items for name in outside(item, mandatory=False))
        return kept

    extras = keep(_setting(project, "optional-dependencies"), "extra")
    groups = keep(_setting(data, "dependency-groups"), "group")
    if extras != project.get("optional-dependencies", {}):
        text = _table(text, "project.optional-dependencies", extras)
    if groups != data.get("dependency-groups", {}):
        text = _table(text, "dependency-groups", groups)
    if closure.placed:
        mappings = _setting(data, "tool", "uv", "sources")
        copied = {placed.name for placed in closure.placed}
        kept = [*base, *(item for items in [*extras.values(), *groups.values()] for item in items)]
        needed = [parsed[0] for item in kept if (parsed := _requirement(item)) and parsed[0] in copied]
        if (updated := _carried_sources(mappings, needed, closure, root_name)) != mappings:
            text = _table(text, "tool.uv.sources", updated)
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


def _path_collision(entries: list[str]) -> bool:
    """Whether two emitted paths are one path once case is folded, or one is a directory the other sits in."""
    folded = [entry.casefold() for entry in entries]
    taken = set(folded)
    return len(taken) != len(folded) or any(
        str(parent) in taken for entry in taken for parent in PurePosixPath(entry).parents
    )


def _emit(root: Path, source: Path, declaration: Path, first_party: Callable[[], dict[str, Path | None]]) -> str:
    """Emit one declared application and return its report line.

    ``first_party`` yields the repository's own projects, scanned at most once per run.
    """
    if problem := assets.derived_path_problem(declaration, root, required=True):
        raise ValueError(problem)
    name = _declared_name(declaration)
    if name is None or json.loads(declaration.read_text(encoding="utf-8")) != {
        "schema": "copilot-extensions.application-source", "version": 1, "name": name,
    }:
        raise ValueError("unsupported application source declaration")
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
    embedded = bool(_embedded(source))
    if not embedded:
        manifest, omitted, closure = _close_manifest(manifest, source, root, first_party())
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
            raise ApplicationOmitted("carried sibling application input collides with a project input")
    if (closure.files or closure.texts) and _path_collision([*members, *closure.texts]):
        raise ApplicationOmitted("carried sibling application input collides with a project input")
    generated = {
        "install.py", "runtime_application_qualification.py", "pyproject.toml", "MANIFEST.in",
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
    scope = load_scope(root)
    if scope is not None:
        # Promotion publishes only the released paths, so the emitted bytes are exactly those.
        members = {
            entry: path for entry, path in members.items()
            if scope.released(f"apps/{name}/{entry}")
        }
    for path in members.values():
        if problem := assets.derived_path_problem(path, root, required=True):
            raise ValueError(problem)
    destination.mkdir(parents=True)
    for entry, path in sorted(members.items()):
        target = destination / entry
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    texts = {
        **closure.texts, "pyproject.toml": manifest, "MANIFEST.in": _manifest_in(members),
        ".gitattributes": "* -text\n", ".python-version": python + "\n",
    }
    for entry, text in texts.items():
        (destination / entry).parent.mkdir(parents=True, exist_ok=True)
        (destination / entry).write_text(text, encoding="utf-8", newline="\n")
    (destination / "bin").mkdir(exist_ok=True)
    for filename, text in {**launchers, **{f"bin/{stub}": body for stub, body in setup_binstubs().items()}}.items():
        path = destination / filename
        path.write_text(text, encoding="utf-8", newline="\r\n" if path.suffix == ".ps1" else "")
        if path.suffix == ".sh" or not path.suffix:
            path.chmod(0o700)
    if problems := materialized_local_source_problems(destination):
        raise ValueError("; ".join(problems))
    note = f"; omitted outside its source closure: {', '.join(omitted)}" if omitted else ""
    if closure.placed:
        adopted = sorted(placed.name for placed in closure.placed if placed.name in closure.adopted)
        note += f"; carried sibling applications: {', '.join(adopted)}"
    kind = "embedded application source" if embedded else "application source"
    return f"OK   {destination} <- {source} ({kind}{note})"


def materialize(root: Path) -> list[str]:
    """Produce each opted-in application source project without building or installing.

    An application this tree cannot carry reports ``OMIT`` and leaves nothing behind, so promotion
    publishes the others; any other refusal reports ``SKIP``, which stays fatal to promotion.
    """
    root = root.absolute()
    from governed_feed_trust import ArtifactBuildError

    lines: list[str] = []
    first_party = functools.cache(lambda: _first_party(root))
    for source in _sources(root):
        declaration = source / _DECLARATION
        if not declaration.exists() and not declaration.is_symlink():
            continue
        name = _declared_name(declaration)
        output = root / "apps" / name if name else None
        existed = output is not None and (output.exists() or output.is_symlink())
        try:
            lines.append(_emit(root, source, declaration, first_party))
        except (OSError, ValueError, RuntimeError, ArtifactBuildError) as error:
            if output is not None and not existed and output.is_dir() and not output.is_symlink():
                shutil.rmtree(output, ignore_errors=True)
            lines.append(f"{'OMIT' if isinstance(error, ApplicationOmitted) else 'SKIP'} {declaration}: {error}")
    return lines


def bind_source(root: Path, *, source_commit: str, source_tree: str) -> list[str]:
    """Associate the emitted source inputs through the existing version owner.

    An application that materialization omitted has no output to bind and is reported, not refused.
    """
    root = root.absolute()
    lines: list[str] = []
    for source, name in _declared(root):
        application = root / "apps" / name
        target = application / "runtime-source.json"
        if not application.exists():
            lines.append(f"OMIT {application}: not emitted")
            continue
        try:
            lines.append(_bind(root, source, name, source_commit, source_tree))
        except (OSError, ValueError, RuntimeError) as error:
            lines.append(f"SKIP {target}: {error}")
    return lines


def _identity_owner() -> tuple[Any, Any]:
    """The trusted source-identity and fingerprint modules."""
    from standalone_python_artifacts import TRUSTED_ROOT

    previous = sys.path[:]
    try:
        sys.path.insert(0, str(TRUSTED_ROOT / "libs/versioned-runtime"))
        import versioned_runtime_identity as owner
        import versioned_runtime_fingerprint as fingerprints
    finally:
        sys.path[:] = previous
    return owner, fingerprints


def _refuse_links(name: str, paths: Iterable[Path]) -> None:
    """Fail closed on a symbolic link or Windows reparse point among ``paths``."""
    for current in paths:
        info = current.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError(f"published application {name} must not contain links: {current}")


def _bind(root: Path, source: Path, name: str, source_commit: str, source_tree: str) -> str:
    application = root / "apps" / name
    target = application / "runtime-source.json"
    if problem := assets.derived_path_problem(target, root, required=False):
        raise ValueError(problem)
    if target.exists():
        raise ValueError("application source association already exists")
    _refuse_links(name, (application, *application.rglob("*")))
    scope = load_scope(root)
    if scope is not None and (stray := sorted(
        path.relative_to(root).as_posix() for path in application.rglob("*")
        if path.is_file() and not scope.released(path.relative_to(root).as_posix())
    )):
        raise ValueError("application source carries paths outside the release scope: " + stray[0])
    owner, fingerprints = _identity_owner()
    metadata = tomllib.loads((application / "pyproject.toml").read_text(encoding="utf-8"))
    project = metadata.get("project")
    declared = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8")).get("project")
    project_name = project.get("name") if isinstance(project, dict) else None
    version = project.get("version") if isinstance(project, dict) else None
    source_name = declared.get("name") if isinstance(declared, dict) else None
    if (
        not isinstance(project_name, str) or not isinstance(source_name, str)
        or _normalized(project_name) != _normalized(source_name)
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


def adopt_published(root: Path, project: Path, *, source_commit: str, source_tree: str) -> str | None:
    """Make a declared project of a private composed tree its published application.

    Promotion published ``apps/<name>`` and bound it to the composed source. The project
    directory is replaced by exactly those bytes so every later build, assembly digest and
    profile reads the published application, never a second copy of its source. A project that
    has not opted in is left alone; an opted-in one whose application is missing, linked, bound
    to another source or not byte-exact to its own digest fails closed.
    """
    root = root.absolute()
    name = next((name for source, name in _declared(root) if source == project.absolute()), None)
    if name is None:
        return None
    application = root / "apps" / name
    if not application.is_dir():
        raise ValueError(f"declared application {name} is not published")
    parts = project.absolute().relative_to(root).parts
    chain = (root.joinpath(*parts[:count]) for count in range(1, len(parts) + 1))
    _refuse_links(name, (application, *application.rglob("*"), *chain))
    owner, fingerprints = _identity_owner()
    try:
        version = tomllib.loads(
            (application / "pyproject.toml").read_text(encoding="utf-8")
        )["project"]["version"]
        document = json.loads((application / "runtime-source.json").read_text(encoding="utf-8"))
        identity = owner.parse_source_identity(document, package_version=version, plugin=name)
        digest = owner.assembly_hash(
            application, native_path=fingerprints.native_path,
            fingerprint=fingerprints.fingerprint_source,
        )
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise ValueError(f"published application {name} has no valid source identity: {error}") from error
    if (identity.source_commit, identity.source_tree) != (source_commit, source_tree):
        raise ValueError(f"published application {name} is bound to another source")
    if digest != identity.assembly_hash:
        raise ValueError(f"published application {name} does not match its source identity")
    shutil.rmtree(project)
    shutil.copytree(application, project, symlinks=True)
    return name
