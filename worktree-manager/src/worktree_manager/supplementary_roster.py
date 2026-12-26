"""Plan supplementary installables from one composed selection and committed source bytes."""
from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import json
from pathlib import Path, PurePosixPath
import posixpath
import re
import subprocess
import sys
from typing import cast

from plugin_resolve import (
    MARKETPLACE_MANIFEST_RELS, PLUGIN_MANIFEST_RELS, MarketplaceSourceKind, local_marketplace_path,
    marketplace_manifest_name, marketplace_source_kind, split_source,
)
import yaml

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from . import supplementary_committed as committed, supplementary_project_rules as rules
from .repository_suite_roster import _directory, composed_settings

SCHEMA = "worktree-manager.supplementary-roster"
MANIFEST = ".copilot-extensions/worktree-manager/installables.yaml"
MANIFEST_SCHEMA = "copilot-extensions.repository-installables"
SUITE_MARKETPLACE = "copilot-extensions"
PLATFORMS = ("windows", "linux", "darwin")
REGISTRATION_RELS = ("scripts/service.yaml", "service.yaml")
_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_REPOSITORY = r"[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)?"
_ID = re.compile(rf"(?:(?:plugin:[a-z0-9]+(?:-[a-z0-9]+)*@|repository:){_REPOSITORY}/|first-party:)[a-z0-9]+(?:-[a-z0-9]+)*")
_FIELDS = frozenset({"version", "project", "commands", "dependencies", "platforms"})
_INACTIVE = frozenset({"disabled", "not-applicable", "malformed"})
# Source outcomes that leave a selection's registrations unknown.
UNRESOLVED_STATES = frozenset({"malformed", "source-unavailable"})


# Parsed adopter documents can hold any type, and deeply nested ones exhaust the parsers' recursion.
_PARSE_ERRORS = (ValueError, UnicodeDecodeError, RecursionError)


def _version_one(value: object) -> bool:
    """Exactly the integer 1: ``true`` and ``1.0`` compare equal to it but are not schema version 1."""
    return type(value) is int and value == 1


def _strings(row: dict[str, object], key: str) -> list[str]:
    return cast("list[str]", row[key])


class Malformed(ValueError):
    """One registration is invalid; peers are still planned.

    ``parsed`` keeps every field that did validate, so a malformed registration still claims its
    name and commands and still reports them to ``which``.
    """

    def __init__(self, message: str, parsed: Mapping[str, object] | None = None) -> None:
        super().__init__(message)
        self.parsed: dict[str, object] = dict(parsed or {})


def merged_state(states: Sequence[str]) -> tuple[str, str | None]:
    """The one state of an identity registered through several rows or selections, with why.

    The rule every consumer (roster, install, ``which``, retire) applies: a single member keeps its
    state; members that are all disabled are disabled; any malformed or unavailable member makes the
    identity ``malformed`` (unresolved: blocked, with its dependents deferred, until that source is
    readable); otherwise several members -- including an enabled and a disabled alias -- are
    ambiguous, a ``conflict``. Members not applicable to this platform never take part: an identity
    whose every member is not applicable is ``not-applicable``.
    """
    applicable = [state for state in states if state != "not-applicable"]
    if not applicable:
        return "not-applicable", None
    states = applicable
    if len(states) == 1:
        return states[0], None
    listed = f"registered by {len(states)} selections ({', '.join(sorted(set(states)))})"
    if all(state == "disabled" for state in states):
        return "disabled", None
    if any(state in UNRESOLVED_STATES for state in states):
        return "malformed", f"{listed}; one is malformed or its source is unavailable"
    return "conflict", listed


@dataclass(frozen=True)
class SourceBinding:
    """A Git repository pinned to the exact commit of its fetched default branch."""

    root: Path
    repository: str
    ref: str
    commit: str

    def describe(self) -> dict[str, str]:
        return {"repository": self.repository, "ref": self.ref, "commit": self.commit}


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    return committed.run_git(root, *args, check=check)


def _repository_identity(root: Path) -> str:
    remote = _git(root, "config", "--get", "remote.origin.url", check=False).stdout.decode().strip()
    tail = re.split(r"[/:]", remote.rstrip("/").removesuffix(".git")) if remote else []
    if len(tail) >= 2 and re.fullmatch(_REPOSITORY, f"{tail[-2]}/{tail[-1]}"):
        return f"{tail[-2]}/{tail[-1]}"
    if re.fullmatch(_REPOSITORY, root.name):
        return root.name
    raise ValueError(f"Repository identity is not resolvable: {root}")


def bind_source(path: Path) -> SourceBinding:
    """Pin ``path``'s owning repository to its fetched default branch; never the live checkout."""
    top = Path(_git(path, "rev-parse", "--show-toplevel").stdout.decode().strip())
    head = _git(top, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD", check=False).stdout.decode().strip()
    candidates = [head] if head else ["refs/remotes/origin/main", "refs/remotes/origin/master"]
    for ref in candidates:
        found = _git(top, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
        if found.returncode == 0:
            return SourceBinding(top, _repository_identity(top), ref, found.stdout.decode().strip())
    raise ValueError(f"Repository has no fetched default branch: {top}")


def _reader(binding: SourceBinding) -> committed.CommitReader:
    return committed.reader(binding.root, binding.commit)


def _show(binding: SourceBinding, relative: str) -> bytes | None:
    """A committed regular file's bytes, or ``None`` when absent; any other entry is malformed."""
    try:
        return _reader(binding).show(relative)
    except committed.NotRegular as error:
        raise Malformed(str(error)) from None


def _under(base: str, name: str) -> str:
    return f"{base}/{name}" if base else name


def _candidates(base: str, rels: tuple[tuple[str, ...], ...]) -> list[str]:
    return [_under(base, "/".join(rel)) for rel in rels]


def _first(binding: SourceBinding, base: str, rels: tuple[tuple[str, ...], ...]) -> bytes | None:
    for relative in _candidates(base, rels):
        raw = _show(binding, relative)
        if raw is not None:
            return raw
    return None


def _json(raw: bytes | None, label: str) -> dict[str, object]:
    try:
        data = json.loads(raw.decode("utf-8")) if raw is not None else None
    except _PARSE_ERRORS:
        data = None
    if not isinstance(data, dict):
        raise ValueError(f"committed {label} is absent or invalid")
    return data


def _catalog(binding: SourceBinding, market: str, cache: dict[str, object]) -> dict[str, object] | ValueError:
    """The pinned catalog of ``market``, parsed once per plan however many plugins it hosts."""
    key = f"catalog:{binding.root}:{binding.commit}:{market}"
    if key not in cache:
        try:
            cache[key] = _json(_first(binding, market, MARKETPLACE_MANIFEST_RELS), "marketplace manifest")
        except ValueError as error:
            cache[key] = error
    return cast("dict[str, object] | ValueError", cache[key])


def _plugin_directory(binding: SourceBinding, market: str, plugin: str, expected: str, cache: dict[str, object]) -> str:
    """Resolve ``plugin``'s repository-relative directory from the pinned catalog."""
    catalog = _catalog(binding, market, cache)
    if isinstance(catalog, ValueError):
        raise ValueError(str(catalog))
    name = catalog.get("name")
    if not isinstance(name, str) or name.strip() != expected:
        raise ValueError("committed marketplace is renamed")
    metadata = catalog.get("metadata")
    root = metadata.get("pluginRoot", "") if isinstance(metadata, dict) else ""
    entries = catalog.get("plugins")
    matches = [
        item for item in (entries if isinstance(entries, list) else [])
        if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"].strip() == plugin
    ]
    source = matches[0].get("source") if len(matches) == 1 else None
    if not isinstance(source, str) or not isinstance(root, str):
        raise ValueError("plugin is absent, duplicated or remote in its committed marketplace")
    pieces = [market, root.strip(), source.strip()]
    if not source.strip() or any("\\" in piece or PurePosixPath(piece).is_absolute() for piece in pieces[1:]):
        raise ValueError("plugin source must be a relative path")
    joined = posixpath.normpath("/".join(piece for piece in pieces if piece))
    joined = "" if joined == "." else joined
    parts = joined.split("/") if joined else []
    if ".." in parts or ".git" in {part.lower() for part in parts} or not (
        not market or joined == market or joined.startswith(market + "/")
    ):
        raise ValueError("plugin source escapes its marketplace")
    # Catalog strings become Git paths: an unsafe one is this selection's error, never a Git argument.
    violation = committed.path_violation(joined) if joined else None
    if violation is not None:
        raise ValueError(f"plugin directory {joined!r} {violation}")
    return joined


def _check_manifest(binding: SourceBinding, joined: str, plugin: str) -> None:
    manifest = _json(_first(binding, joined, PLUGIN_MANIFEST_RELS), "plugin manifest")
    if not isinstance(manifest.get("name"), str) or str(manifest["name"]).strip() != plugin:
        raise ValueError("committed plugin manifest does not match its marketplace entry")


def _relative(value: object, label: str) -> str:
    if (
        not isinstance(value, str) or "\\" in value or ":" in value or committed.path_violation(value) is not None
        or any(part.lower() == ".git" for part in value.split("/"))
    ):
        raise Malformed(f"{label} must be a contained relative path")
    return value


def _names(value: object, label: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and _NAME.fullmatch(v) for v in value):
        raise Malformed(f"{label} must be a list of lowercase names")
    if len(set(value)) != len(value):
        raise Malformed(f"{label} has duplicates")
    return list(value)


def parse_registration(data: bytes) -> dict[str, object] | None:
    """Strict ``extensions.installable`` v1; ``None`` when the file registers nothing."""
    try:
        document = yaml.safe_load(data)
    except (yaml.YAMLError, RecursionError):
        raise Malformed("registration is not valid YAML") from None
    if not isinstance(document, dict):
        raise Malformed("registration must be a mapping")
    extensions = document.get("extensions")
    if extensions is None or (isinstance(extensions, dict) and "installable" not in extensions):
        return None
    # Each field validates on its own: an invalid one makes the registration malformed, but every
    # valid one is kept so the row still claims its name and commands (and ``which`` can name it).
    errors: list[str] = []
    parsed: dict[str, object] = {}
    name = document.get("name")
    if isinstance(name, str) and _NAME.fullmatch(name):
        parsed["name"] = name
    else:
        errors.append("registration name must be a lowercase name")
    entry = extensions["installable"] if isinstance(extensions, dict) else None
    if not isinstance(entry, dict):
        raise Malformed("extensions.installable must be a mapping", parsed)
    unknown = sorted(str(key) for key in set(entry) - _FIELDS)
    if unknown:
        errors.append(f"unknown installable fields: {', '.join(unknown)}")
    if not _version_one(entry.get("version")):
        errors.append("unsupported installable version")
    project = entry.get("project")
    if isinstance(project, str) and _NAME.fullmatch(project):
        parsed["project"] = project
    else:
        errors.append("installable project must be a lowercase name")
    raw_commands = entry.get("commands")
    # Every well-formed command is a claim even when its list is otherwise invalid.
    commands = list(dict.fromkeys(
        command for command in (raw_commands if isinstance(raw_commands, list) else [])
        if isinstance(command, str) and _NAME.fullmatch(command)
    ))
    if commands:
        parsed["commands"] = commands
    try:
        _names(raw_commands, "commands")
    except Malformed as error:
        errors.append(str(error))
    if "name" in parsed and isinstance(raw_commands, list) and parsed["name"] not in commands:
        errors.append("commands must include the registration name")
    # Dependencies are all-or-nothing: a partial list would understate what the row may depend on.
    dependencies = entry.get("dependencies", [])
    if isinstance(dependencies, list) and all(isinstance(d, str) and _ID.fullmatch(d) for d in dependencies):
        parsed["dependencies"] = sorted(set(dependencies))
    else:
        errors.append("dependencies must be qualified installable or first-party ids")
    # Invalid platforms are omitted, so the row is treated as applicable everywhere and claims.
    platforms = entry.get("platforms", list(PLATFORMS))
    if (
        isinstance(platforms, list) and platforms
        and all(isinstance(platform, str) and platform in PLATFORMS for platform in platforms)
    ):
        parsed["platforms"] = sorted(set(platforms))
    else:
        errors.append("platforms must be a non-empty subset of windows, linux, darwin")
    if errors:
        raise Malformed("; ".join(errors), parsed)
    return parsed


def _projects(binding: SourceBinding, cache: dict[str, object]) -> dict[str, str]:
    key = f"projects:{binding.root}:{binding.commit}"
    if key not in cache:
        try:
            raw = _show(binding, "pyproject.toml")
            metadata = tomllib.loads(raw.decode("utf-8")) if raw is not None else {}
            table = metadata.get("tool", {}).get("copilot-extensions", {}).get("python-projects", {})
        except committed.ReadFailed:
            raise
        except (*_PARSE_ERRORS, AttributeError, Malformed):
            table = None
        if not isinstance(table, dict):
            table = "repository python-projects declaration is invalid"
        else:
            violation = rules.location_violation(table)
            if violation is not None:
                table = f"repository python-projects declaration is invalid: {violation}"
        cache[key] = table
    table = cache[key]
    if isinstance(table, str):
        raise Malformed(table)
    return cast("dict[str, str]", table)


def _project_files(location: str) -> tuple[str, str]:
    return f"{location}/pyproject.toml", f"{location}/plugin.json"


def _resolve_project(
    binding: SourceBinding, registration: dict[str, object], within: str | None, cache: dict[str, object],
) -> str:
    project = str(registration["project"])
    location = _projects(binding, cache).get(project)
    if location is None:
        raise Malformed(f"project {project} is not declared in python-projects")
    location = _relative(location, "project location")
    if within and not (location == within or location.startswith(within + "/")):
        raise Malformed(f"project {project} is outside the registering plugin")
    manifest_path, plugin_path = _project_files(location)
    raw = _show(binding, manifest_path)
    try:
        document = tomllib.loads(raw.decode("utf-8")) if raw else None
        metadata = document.get("project", {}) if isinstance(document, dict) else None
        scripts = metadata.get("scripts", {}) if isinstance(metadata, dict) else None
    except (*_PARSE_ERRORS, AttributeError):
        document, metadata, scripts = None, None, None
    if not isinstance(document, dict) or not isinstance(metadata, dict) or not isinstance(scripts, dict) or not scripts:
        raise Malformed(f"project {project} has no readable entry points")
    if not all(isinstance(value, str) and value for value in scripts.values()):
        raise Malformed(f"project {project}'s [project.scripts] entries must be non-empty strings")
    if set(scripts) != set(_strings(registration, "commands")):
        raise Malformed(f"commands must equal project {project}'s declared entry points")
    # The emitted application is named by its primary command: the distribution name when it is
    # a command, otherwise the first declared script. Any other name could never be installed.
    distribution = metadata.get("name")
    if distribution is not None and not isinstance(distribution, str):
        raise Malformed(f"project {project} has a non-string name")
    primary = distribution if distribution in scripts else next(iter(scripts))
    if registration["name"] != primary:
        raise Malformed(
            f"registration name {registration['name']} must be project {project}'s primary command "
            f"{primary} (the distribution name when it is a command, else the first declared script)"
        )
    # The producer's own admission rules: violations would otherwise surface only mid-install.
    violation = rules.project_violation(project, document, _show(binding, plugin_path))
    if violation is not None:
        raise Malformed(violation)
    return location


def _row(identity: str, state: str, source: dict[str, object], **fields: object) -> dict[str, object]:
    return {"id": identity, "state": state, "source": source, **fields}


def _registration_rows(
    binding: SourceBinding, relative: str, owner: str, origin: Mapping[str, object], *,
    within: str | None, enabled: bool, cache: dict[str, object], fallback: str,
) -> dict[str, object] | None:
    source = {**binding.describe(), **origin, "registration": relative}
    # A registration whose fields or project failed validation keeps every field that did parse,
    # so plan and ``which`` attribute its commands and it claims them; its id stays the fallback.
    parsed: dict[str, object] = {}
    try:
        raw = _show(binding, relative)
        if raw is None:
            raise Malformed(f"registration {relative} is absent at the pinned commit")
        registration = parse_registration(raw)
        if registration is None:
            return None
        parsed = dict(registration)
        location = _resolve_project(binding, registration, within, cache)
    except Malformed as error:
        fields = parsed or error.parsed
        return _row(fallback, "malformed" if enabled else "disabled", source, **fields, error=str(error))
    except (TypeError, AttributeError, KeyError, RecursionError) as error:
        # Defense in depth: an unanticipated shape in adopter bytes is this registration's
        # problem, never a reason to abort planning for its peers.
        detail = f"registration {relative} could not be evaluated: {type(error).__name__}: {error}"
        return _row(fallback, "malformed" if enabled else "disabled", source, **parsed, error=detail)
    return _row(
        f"{owner}/{registration['name']}", "candidate" if enabled else "disabled", source,
        name=registration["name"], project=registration["project"], project_path=location,
        commands=registration["commands"], dependencies=registration["dependencies"],
        platforms=registration["platforms"],
    )


def _binding(path: Path, cache: dict[str, object]) -> SourceBinding:
    key = f"binding:{path.resolve()}"
    if key not in cache:
        cache[key] = bind_source(path)
    return cast(SourceBinding, cache[key])


def _prefetch(paths: Mapping[SourceBinding, Iterable[str]]) -> None:
    """List and read every path a planning phase needs in one batch per pinned commit.

    Prefetching only batches reads: whatever it leaves unread, ``_show`` reads and reports for the
    selection that owns the path, so one repository's batch can never abort its peers' planning.
    """
    for binding, wanted in paths.items():
        try:
            _reader(binding).prefetch(wanted)
        except Exception:  # noqa: BLE001 -- backstop; failures resurface per selection in ``_show``
            continue


def _prefetch_projects(registrations: Mapping[SourceBinding, Iterable[str]], cache: dict[str, object]) -> None:
    """Batch-read the project files that the listed registrations will resolve."""
    wanted: dict[SourceBinding, list[str]] = {}
    for binding, relatives in registrations.items():
        try:
            locations = _projects(binding, cache)
        except (Malformed, committed.ReadFailed):
            continue
        for relative in relatives:
            try:
                raw = _show(binding, relative)
                registration = parse_registration(raw) if raw is not None else None
            except (Malformed, committed.ReadFailed, TypeError, AttributeError, KeyError, RecursionError):
                continue  # reported per registration (or source) when its row is evaluated
            location = locations.get(str(registration["project"])) if registration else None
            if isinstance(location, str) and committed.path_violation(location) is None:
                wanted.setdefault(binding, []).extend(_project_files(location))
    _prefetch(wanted)


def _plugin_rows(harness: Path, cache: dict[str, object]) -> tuple[list[dict[str, object]], dict[str, dict[str, object]]]:
    settings = composed_settings(harness)
    rows: list[dict[str, object]] = []
    outcomes: dict[str, dict[str, object]] = {}
    # (key, plugin, marketplace, enabled, expected, binding, market): local selections to read.
    selected: list[tuple[str, str, str, bool, str, SourceBinding, str]] = []
    for identity, enabled in sorted(settings.enabled.items()):
        if not isinstance(identity, str) or not isinstance(enabled, bool) or "@" not in identity:
            continue  # bare keys are built-in selections, not marketplace plugins
        plugin, marketplace = split_source(identity)
        key = f"{plugin}@{marketplace}"
        if not plugin or not marketplace:
            outcomes[key] = {"state": "malformed", "error": "plugin identity must be <plugin>@<marketplace>"}
            continue
        expected = marketplace_manifest_name(marketplace, settings)
        if SUITE_MARKETPLACE in (marketplace, expected):
            outcomes[key] = {"state": "suite-owned"}
            continue
        # An explicit disable never needs its source, so an unreachable one cannot block the plan.
        unavailable = "source-unavailable" if enabled else "disabled"
        kind = marketplace_source_kind(marketplace, settings)
        if kind is not MarketplaceSourceKind.LOCAL:
            outcomes[key] = {"state": unavailable, "marketplace": kind.value}
            continue
        location = local_marketplace_path(marketplace, settings, repo_dir=harness)
        try:
            if location is None or expected is None or not location.is_dir():
                raise ValueError("local marketplace is unavailable")
            binding = _binding(location, cache)
            market = location.resolve().relative_to(binding.root.resolve()).as_posix()
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            outcomes[key] = {"state": unavailable, "error": str(error)}
            continue
        selected.append((key, plugin, marketplace, enabled, expected, binding, "" if market == "." else market))
    # Phase reads: every catalog (and the root project table), then every plugin's manifest and
    # registration candidates, then every registered project's files -- a constant number of Git
    # processes per pinned commit however many plugins and registrations are selected.
    catalogs: dict[SourceBinding, list[str]] = {}
    for _key, _plugin, _market_name, _enabled, _expected, binding, market in selected:
        catalogs.setdefault(binding, ["pyproject.toml"]).extend(_candidates(market, MARKETPLACE_MANIFEST_RELS))
    _prefetch(catalogs)
    directories: dict[str, str] = {}
    members: dict[SourceBinding, list[str]] = {}
    for key, plugin, _market_name, enabled, expected, binding, market in selected:
        try:
            directories[key] = within = _plugin_directory(binding, market, plugin, expected, cache)
        except ValueError as error:
            outcomes[key] = _unreadable(binding, enabled, error)
            continue
        members.setdefault(binding, []).extend(
            _candidates(within, PLUGIN_MANIFEST_RELS) + [_under(within, name) for name in REGISTRATION_RELS]
        )
    _prefetch(members)
    registrations: dict[str, str | None] = {}
    for key, plugin, _market_name, enabled, _expected, binding, _market in selected:
        if key not in directories:
            continue
        try:
            _check_manifest(binding, directories[key], plugin)
            registrations[key] = None
            for name in REGISTRATION_RELS:
                relative = _under(directories[key], name)
                try:
                    if _show(binding, relative) is None:
                        continue
                except Malformed:
                    pass
                registrations[key] = relative
                break
        except ValueError as error:  # includes a committed.ReadFailed
            outcomes[key] = _unreadable(binding, enabled, error)
            del directories[key]
            continue
    pending: dict[SourceBinding, list[str]] = {}
    for key, _plugin, _market_name, _enabled, _expected, binding, _market in selected:
        if registrations.get(key):
            pending.setdefault(binding, []).append(cast(str, registrations[key]))
    _prefetch_projects(pending, cache)
    for key, plugin, marketplace, enabled, _expected, binding, _market in selected:
        if key not in directories:
            continue
        found = []
        registered = registrations[key]
        if registered is not None:
            try:
                row = _registration_rows(
                    binding, registered, f"plugin:{plugin}@{binding.repository}",
                    {"marketplace": marketplace, "plugin": plugin},
                    within=directories[key], enabled=enabled, cache=cache, fallback=key,
                )
            except committed.ReadFailed as error:
                outcomes[key] = _unreadable(binding, enabled, error)
                continue
            if row is not None:
                found.append(row)
        rows.extend(found)
        outcomes[key] = {
            "state": "enabled" if enabled else "disabled", **binding.describe(), "installables": len(found),
        }
    return rows, outcomes

def _unreadable(binding: SourceBinding, enabled: bool, error: Exception) -> dict[str, object]:
    """A bound selection whose committed source could not be read (or resolved) at its commit."""
    if not enabled:
        return {"state": "disabled", "error": str(error)}
    return {"state": "source-unavailable", "repository": binding.repository, "error": str(error)}


def _repository_rows(
    repositories: Sequence[Path], cache: dict[str, object],
) -> tuple[list[dict[str, object]], dict[str, dict[str, object]]]:
    rows: list[dict[str, object]] = []
    outcomes: dict[str, dict[str, object]] = {}
    bindings: list[tuple[str, SourceBinding]] = []
    for path in repositories:
        binding = _binding(_directory(path), cache)
        key = f"repository:{binding.repository}"
        if key in outcomes or any(key == seen for seen, _ in bindings):
            raise ValueError(f"Repository listed twice: {binding.repository}")
        bindings.append((key, binding))
    _prefetch({binding: (MANIFEST, "pyproject.toml") for _key, binding in bindings})
    listed: list[tuple[str, SourceBinding, list[str], list[dict[str, object]]]] = []
    for key, binding in bindings:
        try:
            raw = _show(binding, MANIFEST)
        except committed.ReadFailed as error:
            outcomes[key] = {"state": "source-unavailable", **binding.describe(), "error": str(error)}
            continue
        except Malformed as error:
            outcomes[key] = {"state": "malformed", **binding.describe(), "error": str(error)}
            continue
        if raw is None:
            outcomes[key] = {"state": "none", **binding.describe()}
            continue
        try:
            document = yaml.safe_load(raw)
            if (
                not isinstance(document, dict) or set(document) != {"schema", "version", "registrations"}
                or document["schema"] != MANIFEST_SCHEMA or not _version_one(document["version"])
                or not isinstance(document["registrations"], list)
            ):
                raise Malformed("repository installables manifest is not schema v1")
        except (yaml.YAMLError, RecursionError, Malformed) as error:
            outcomes[key] = {"state": "malformed", **binding.describe(), "error": str(error)}
            continue
        # Entries validate one by one: an unsafe or repeated path is its own malformed row (which
        # keeps the repository's other installables retained), never a reason to drop the valid
        # registrations' name and command claims.
        relatives: list[str] = []
        invalid: list[dict[str, object]] = []
        for index, entry in enumerate(document["registrations"]):
            try:
                relatives.append(_relative(entry, "registration path"))
            except Malformed as error:
                invalid.append(_row(
                    f"{key}:#{index}", "malformed", {**binding.describe(), "registration": f"#{index}"},
                    error=f"registrations[{index}]: {error}",
                ))
        listed.append((key, binding, relatives, invalid))
    _prefetch({binding: relatives for _key, binding, relatives, _invalid in listed})
    _prefetch_projects({binding: relatives for _key, binding, relatives, _invalid in listed}, cache)
    for key, binding, relatives, invalid in listed:
        found: list[dict[str, object]] = list(invalid)
        try:
            for relative in dict.fromkeys(relatives):
                try:
                    row = _registration_rows(
                        binding, relative, key, {}, within=None, enabled=True, cache=cache, fallback=f"{key}:{relative}",
                    )
                    if row is None:
                        raise Malformed(f"registration {relative} declares no installable")
                except Malformed as error:
                    row = _row(f"{key}:{relative}", "malformed", {**binding.describe(), "registration": relative}, error=str(error))
                if relatives.count(relative) > 1:
                    # Evaluated once, but blocked: which listing was meant is ambiguous.
                    row["state"], row["error"] = "malformed", f"repository installables manifest lists {relative} twice"
                found.append(row)
        except committed.ReadFailed as error:
            # A partly read repository would look like one whose other registrations are absent.
            outcomes[key] = {"state": "source-unavailable", **binding.describe(), "error": str(error)}
            continue
        rows.extend(found)
        outcomes[key] = {"state": "listed", **binding.describe(), "installables": len(found)}
    return rows, outcomes

def _applicable(row: Mapping[str, object], platform: str) -> bool:
    """Whether ``row`` can exist on ``platform``: rows that cannot never merge or claim.

    A row whose platforms did not parse is treated as applicable, so it still claims.
    """
    platforms = row.get("platforms")
    return row["state"] != "not-applicable" and not (isinstance(platforms, list) and platform not in platforms)


def _exclude_platform(rows: list[dict[str, object]], platform: str) -> None:
    for row in rows:
        if row["state"] == "candidate" and not _applicable(row, platform):
            row["state"] = "not-applicable"


def _mark_conflicts(
    rows: list[dict[str, object]], platform: str, reserved_names: frozenset[str], reserved_commands: frozenset[str],
) -> None:
    """Every row applicable to ``platform`` that names an application or commands is a claimant.

    Platform-exclusive variants never coexist on one host, so a row whose parsed platforms exclude
    this one claims nothing. A malformed, conflicted or disabled registration still claims what it parsed, so
    a shared name or command blocks every claimant rather than letting the remaining one install.
    Rows of one qualified identity (aliases of one registration) are one claimant; a duplicated
    identity among candidates is itself a claim conflict. Only candidates change state; every
    claimant records the claim.
    """
    claims: dict[tuple[str, str], list[dict[str, object]]] = {}
    for row in rows:
        if not _applicable(row, platform):
            continue
        if row["state"] == "candidate":
            claims.setdefault(("id", str(row["id"])), []).append(row)
        if row.get("name"):
            claims.setdefault(("name", str(row["name"])), []).append(row)
        commands = row.get("commands")
        for command in commands if isinstance(commands, list) else []:
            claims.setdefault(("command", str(command)), []).append(row)
    for (kind, value), owners in claims.items():
        reserved = (kind == "name" and value in reserved_names) or (kind == "command" and value in reserved_commands)
        claimants: set[object] = {id(o) for o in owners} if kind == "id" else {str(o["id"]) for o in owners}
        if len(claimants) > 1 or reserved:
            for owner in owners:
                if owner["state"] == "candidate":
                    owner["state"] = "conflict"
                recorded = cast("list[str]", owner.setdefault("conflicts", []))
                if f"{kind}:{value}" not in recorded:
                    recorded.append(f"{kind}:{value}")


def _cycles(active: dict[str, dict[str, object]]) -> set[str]:
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    cyclic: set[str] = set()

    def visit(node: str) -> None:
        index[node] = low[node] = len(index)
        stack.append(node)
        for edge in _strings(active[node], "dependencies"):
            if edge not in active:
                continue
            if edge not in index:
                visit(edge)
                low[node] = min(low[node], low[edge])
            elif edge in stack:
                low[node] = min(low[node], index[edge])
        if low[node] == index[node]:
            component = []
            while True:
                member = stack.pop()
                component.append(member)
                if member == node:
                    break
            if len(component) > 1 or node in _strings(active[node], "dependencies"):
                cyclic.update(component)

    for node in sorted(active):
        if node not in index:
            visit(node)
    return cyclic


def resolve(
    rows: list[dict[str, object]], *, platform: str, first_party: Iterable[str] = (),
    reserved_names: Iterable[str] = (), reserved_commands: Iterable[str] = (),
) -> None:
    """Assign final states in place: platform, collisions, dependencies, cycles, then ``required``.

    ``first_party`` names the selected first-party applications: ``first-party:<name>``
    dependencies resolve against them, and their names stay reserved.
    """
    first_party = frozenset(first_party)
    providers = {f"first-party:{name}" for name in first_party}
    _exclude_platform(rows, platform)
    _mark_conflicts(
        rows, platform,
        frozenset(reserved_names) | first_party, frozenset(reserved_commands) | first_party,
    )
    while True:
        active = {str(row["id"]): row for row in rows if row["state"] == "candidate"}
        missing = [
            row for row in active.values()
            if any(dep not in active and dep not in providers for dep in _strings(row, "dependencies"))
        ]
        for row in missing:
            row["state"] = "missing-dependency"
        if missing:
            continue
        cyclic = _cycles(active)
        if not cyclic:
            break
        for identity in cyclic:
            active[identity]["state"] = "dependency-cycle"
    for row in rows:
        if row["state"] == "candidate":
            row["state"] = "required"


def _merge_identities(
    rows: list[dict[str, object]], plugin_outcomes: Mapping[str, Mapping[str, object]], platform: str,
) -> None:
    """Apply ``merged_state`` to each plugin identity selected through more than one alias.

    A plugin directory holds one registration, so every selection of one plugin name from one
    repository may name the same identity, whatever name its registration parsed (or failed to):
    members are grouped by (plugin, repository), including enabled selections whose source could
    not be read at a known repository. Only candidates change state; disabled rows stay disabled.
    Rows not applicable to ``platform`` take no part, so excluded aliases stay ``not-applicable``.
    """
    members: dict[tuple[str, str], list[tuple[str, str]]] = {}
    candidates: dict[tuple[str, str], list[dict[str, object]]] = {}
    for row in rows:
        source = row.get("source")
        if not isinstance(source, dict) or "plugin" not in source or not _applicable(row, platform):
            continue
        owner = (str(source["plugin"]), str(source.get("repository", "")))
        members.setdefault(owner, []).append((str(row["state"]), f"{source['plugin']}@{source.get('marketplace', '')}"))
        if row["state"] == "candidate":
            candidates.setdefault(owner, []).append(row)
    for key, outcome in plugin_outcomes.items():
        if outcome.get("state") in UNRESOLVED_STATES and outcome.get("repository"):
            members.setdefault((key.split("@", 1)[0], str(outcome["repository"])), []).append((str(outcome["state"]), key))
    for owner, group in members.items():
        if len(group) < 2 or owner not in candidates:
            continue
        state, detail = merged_state([state for state, _label in group])
        for row in candidates[owner]:
            row["state"] = state
            row["error"] = f"{detail}: {', '.join(sorted(label for _state, label in group))}"


def _attribute_unresolved(
    rows: list[dict[str, object]], plugin_outcomes: Mapping[str, Mapping[str, object]],
    repository_outcomes: Mapping[str, Mapping[str, object]],
) -> None:
    """Record, on each missing-dependency row, the unresolved sources its dependency closure touches.

    An unavailable or malformed source only blocks the installables that could depend on it; every
    other row keeps its own verdict. Unavailable plugins are matched by plugin name because their
    repository identity is unknown until their source can be read.
    """
    plugins: dict[str, list[tuple[str | None, str]]] = {}
    repositories: dict[str, list[str]] = {}
    for key, outcome in plugin_outcomes.items():
        if outcome["state"] in UNRESOLVED_STATES:
            plugins.setdefault(key.split("@", 1)[0], []).append((None, key))
    for key, outcome in repository_outcomes.items():
        if outcome["state"] in UNRESOLVED_STATES:
            repositories.setdefault(key.removeprefix("repository:"), []).append(key)
    for row in rows:
        if row["state"] != "malformed":
            continue
        source = cast("dict[str, object]", row.get("source", {}))
        repository = str(source.get("repository", ""))
        if "plugin" in source:
            plugins.setdefault(str(source["plugin"]), []).append((repository, str(row["id"])))
        else:
            repositories.setdefault(repository, []).append(str(row["id"]))
    # A disabled alias of an identity is not a provider: only rows that took part in resolution make
    # a dependency known, so a malformed enabled selection still owns its dependents' attribution.
    by_id = {str(row["id"]): row for row in rows if row["state"] not in {"malformed", "disabled"}}

    def direct(dependency: str) -> set[str]:
        if dependency in by_id:
            return set()
        kind, _, rest = dependency.partition(":")
        if kind == "plugin":
            plugin, _, owner = rest.partition("@")
            repository = owner.rsplit("/", 1)[0]
            return {key for found, key in plugins.get(plugin, []) if found in (None, repository)}
        if kind == "repository":
            return set(repositories.get(rest.rsplit("/", 1)[0], []))
        return set()

    touched = {
        identity: {key for dependency in _strings(row, "dependencies") for key in direct(dependency)}
        for identity, row in by_id.items() if row["state"] == "missing-dependency"
    }
    changed = True
    while changed:
        changed = False
        for identity, keys in touched.items():
            for dependency in _strings(by_id[identity], "dependencies"):
                inherited = touched.get(dependency, set()) - keys
                if inherited:
                    keys |= inherited
                    changed = True
    for identity, keys in touched.items():
        if keys:
            by_id[identity]["unresolved_sources"] = sorted(keys)


def plan(
    harness: Path, repositories: Sequence[Path] = (), *, platform: str, first_party: Iterable[str] = (),
    reserved_names: Iterable[str] = (), reserved_commands: Iterable[str] = (),
) -> dict[str, object]:
    """Plan from the harness's composed selection and the listed adopting repositories, in order."""
    if platform not in PLATFORMS:
        raise ValueError(f"Unsupported platform: {platform}")
    cache: dict[str, object] = {}
    with committed.retained():
        plugin_rows, plugin_outcomes = _plugin_rows(_directory(harness), cache)
        repository_rows, repository_outcomes = _repository_rows(repositories, cache)
    rows = plugin_rows + repository_rows
    # Platform applicability is decided per row first: excluded rows never merge or claim.
    _exclude_platform(rows, platform)
    _merge_identities(rows, plugin_outcomes, platform)
    resolve(
        rows, platform=platform, first_party=first_party,
        reserved_names=reserved_names, reserved_commands=reserved_commands,
    )
    _attribute_unresolved(rows, plugin_outcomes, repository_outcomes)
    rows.sort(key=lambda row: str(row["id"]))
    unresolved = sorted(
        [key for key, outcome in plugin_outcomes.items() if outcome["state"] in UNRESOLVED_STATES]
        + [key for key, outcome in repository_outcomes.items() if outcome["state"] in UNRESOLVED_STATES]
        + [str(row["id"]) for row in rows if row["state"] == "malformed"]
    )
    return {
        "schema": SCHEMA, "version": 1, "platform": platform, "complete": not unresolved,
        "installables": rows, "required": [row["id"] for row in rows if row["state"] == "required"],
        "sources": {**plugin_outcomes, **repository_outcomes}, "unresolved": unresolved,
    }


def current_platform() -> str:
    return {"win32": "windows", "darwin": "darwin"}.get(sys.platform, "linux")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--harness", type=Path, required=True, help="worktree whose composed plugin selection applies")
    parser.add_argument("--repository", type=Path, action="append", help="adopting checkout, in order (repeatable)")
    parser.add_argument("--platform", choices=PLATFORMS, default=current_platform())
    parser.add_argument("--first-party", action="append", default=[], help="selected first-party application")
    parser.add_argument("--reserved-name", action="append", default=[])
    parser.add_argument("--reserved-command", action="append", default=[])
    args = parser.parse_args(argv)
    try:
        result = plan(
            args.harness, tuple(args.repository or ()), platform=args.platform, first_party=args.first_party,
            reserved_names=args.reserved_name, reserved_commands=args.reserved_command,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0 if result["complete"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
