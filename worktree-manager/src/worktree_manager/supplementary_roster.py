"""Plan supplementary installables from one composed selection and committed source bytes."""
from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import subprocess
import sys
from typing import cast

from agent_procutil import no_window_kwargs
from plugin_resolve import (
    MARKETPLACE_MANIFEST_RELS, PLUGIN_MANIFEST_RELS, MarketplaceSourceKind, local_marketplace_path,
    marketplace_manifest_name, marketplace_source_kind, split_source,
)
import yaml

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from .git_routing import checkout_environment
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


def _strings(row: dict[str, object], key: str) -> list[str]:
    return cast("list[str]", row[key])


class Malformed(ValueError):
    """One registration is invalid; peers are still planned."""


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
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, timeout=60, check=False,
        env=checkout_environment(os.environ), **no_window_kwargs(),
    )
    if check and result.returncode:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise ValueError(f"git {' '.join(args)} failed in {root}: {detail}")
    return result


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


def _show(binding: SourceBinding, relative: str) -> bytes | None:
    """A committed regular file's bytes, or ``None`` when absent; any other entry is malformed."""
    if not relative:
        return None
    listed = _git(binding.root, "ls-tree", "-z", binding.commit, "--", relative).stdout
    meta, _, path = listed.partition(b"\0")[0].partition(b"\t")
    fields = meta.split()
    if not listed or path != relative.encode("utf-8"):
        return None
    if len(fields) != 3 or fields[0] not in (b"100644", b"100755"):
        raise Malformed(f"{relative} is not a regular committed file")
    return _git(binding.root, "cat-file", "blob", fields[2].decode("ascii")).stdout


def _under(base: str, name: str) -> str:
    return f"{base}/{name}" if base else name


def _first(binding: SourceBinding, base: str, rels: tuple[tuple[str, ...], ...]) -> bytes | None:
    for rel in rels:
        raw = _show(binding, _under(base, "/".join(rel)))
        if raw is not None:
            return raw
    return None


def _json(raw: bytes | None, label: str) -> dict[str, object]:
    try:
        data = json.loads(raw.decode("utf-8")) if raw is not None else None
    except (ValueError, UnicodeDecodeError):
        data = None
    if not isinstance(data, dict):
        raise ValueError(f"committed {label} is absent or invalid")
    return data


def _committed_plugin(binding: SourceBinding, market: str, plugin: str, expected: str) -> str:
    """Resolve ``plugin``'s repository-relative directory from the pinned catalog and manifest."""
    catalog = _json(_first(binding, market, MARKETPLACE_MANIFEST_RELS), "marketplace manifest")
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
    manifest = _json(_first(binding, joined, PLUGIN_MANIFEST_RELS), "plugin manifest")
    if not isinstance(manifest.get("name"), str) or str(manifest["name"]).strip() != plugin:
        raise ValueError("committed plugin manifest does not match its marketplace entry")
    return joined


def _relative(value: object, label: str) -> str:
    if (
        not isinstance(value, str) or not value or "\\" in value or ":" in value or "\0" in value
        or PurePosixPath(value).is_absolute()
        or any(part.lower() in {"", ".", "..", ".git"} for part in value.split("/"))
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
    except yaml.YAMLError:
        raise Malformed("registration is not valid YAML") from None
    if not isinstance(document, dict):
        raise Malformed("registration must be a mapping")
    extensions = document.get("extensions")
    if extensions is None or (isinstance(extensions, dict) and "installable" not in extensions):
        return None
    if not isinstance(extensions, dict) or not isinstance(extensions["installable"], dict):
        raise Malformed("extensions.installable must be a mapping")
    entry = extensions["installable"]
    unknown = sorted(str(key) for key in set(entry) - _FIELDS)
    if unknown:
        raise Malformed(f"unknown installable fields: {', '.join(unknown)}")
    name = document.get("name")
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise Malformed("registration name must be a lowercase name")
    if entry.get("version") != 1 or isinstance(entry.get("version"), bool):
        raise Malformed("unsupported installable version")
    project = entry.get("project")
    if not isinstance(project, str) or not _NAME.fullmatch(project):
        raise Malformed("installable project must be a lowercase name")
    commands = _names(entry.get("commands"), "commands")
    if name not in commands:
        raise Malformed("commands must include the registration name")
    dependencies = entry.get("dependencies", [])
    if not isinstance(dependencies, list) or not all(isinstance(d, str) and _ID.fullmatch(d) for d in dependencies):
        raise Malformed("dependencies must be qualified installable or first-party ids")
    platforms = entry.get("platforms", list(PLATFORMS))
    if (
        not isinstance(platforms, list) or not platforms
        or not all(isinstance(platform, str) and platform in PLATFORMS for platform in platforms)
    ):
        raise Malformed("platforms must be a non-empty subset of windows, linux, darwin")
    return {
        "name": name, "project": project, "commands": commands,
        "dependencies": sorted(set(dependencies)), "platforms": sorted(set(platforms)),
    }


def _projects(binding: SourceBinding, cache: dict[str, object]) -> dict[str, str]:
    key = f"projects:{binding.root}"
    if key not in cache:
        raw = _show(binding, "pyproject.toml")
        try:
            metadata = tomllib.loads(raw.decode("utf-8")) if raw is not None else {}
            table = metadata.get("tool", {}).get("copilot-extensions", {}).get("python-projects", {})
        except (tomllib.TOMLDecodeError, UnicodeDecodeError, AttributeError):
            table = None
        cache[key] = table
    table = cache[key]
    if not isinstance(table, dict):
        raise Malformed("repository python-projects declaration is invalid")
    return table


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
    raw = _show(binding, f"{location}/pyproject.toml")
    try:
        metadata = tomllib.loads(raw.decode("utf-8")).get("project", {}) if raw else None
        scripts = metadata.get("scripts", {}) if isinstance(metadata, dict) else None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, AttributeError):
        metadata, scripts = None, None
    if not isinstance(metadata, dict) or not isinstance(scripts, dict) or not scripts:
        raise Malformed(f"project {project} has no readable entry points")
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
    return location


def _row(identity: str, state: str, source: dict[str, object], **fields: object) -> dict[str, object]:
    return {"id": identity, "state": state, "source": source, **fields}


def _registration_rows(
    binding: SourceBinding, relative: str, owner: str, origin: Mapping[str, object], *,
    within: str | None, enabled: bool, cache: dict[str, object], fallback: str,
) -> dict[str, object] | None:
    source = {**binding.describe(), **origin, "registration": relative}
    try:
        raw = _show(binding, relative)
        if raw is None:
            raise Malformed(f"registration {relative} is absent at the pinned commit")
        registration = parse_registration(raw)
        if registration is None:
            return None
        location = _resolve_project(binding, registration, within, cache)
    except Malformed as error:
        return _row(fallback, "malformed" if enabled else "disabled", source, error=str(error))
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


def _plugin_rows(harness: Path, cache: dict[str, object]) -> tuple[list[dict[str, object]], dict[str, dict[str, object]]]:
    settings = composed_settings(harness)
    rows: list[dict[str, object]] = []
    outcomes: dict[str, dict[str, object]] = {}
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
            within = _committed_plugin(binding, "" if market == "." else market, plugin, expected)
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            outcomes[key] = {"state": unavailable, "error": str(error)}
            continue
        origin = {"marketplace": marketplace, "plugin": plugin}
        found = []
        for name in REGISTRATION_RELS:
            relative = _under(within, name)
            try:
                if _show(binding, relative) is None:
                    continue
            except Malformed:
                pass
            row = _registration_rows(
                binding, relative, f"plugin:{plugin}@{binding.repository}", origin,
                within=within, enabled=enabled, cache=cache, fallback=key,
            )
            if row is not None:
                found.append(row)
            break
        rows.extend(found)
        outcomes[key] = {
            "state": "enabled" if enabled else "disabled", **binding.describe(), "installables": len(found),
        }
    return rows, outcomes


def _repository_rows(
    repositories: Sequence[Path], cache: dict[str, object],
) -> tuple[list[dict[str, object]], dict[str, dict[str, object]]]:
    rows: list[dict[str, object]] = []
    outcomes: dict[str, dict[str, object]] = {}
    for path in repositories:
        binding = _binding(_directory(path), cache)
        key = f"repository:{binding.repository}"
        if key in outcomes:
            raise ValueError(f"Repository listed twice: {binding.repository}")
        try:
            raw = _show(binding, MANIFEST)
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
                or document["schema"] != MANIFEST_SCHEMA or document["version"] != 1
                or not isinstance(document["registrations"], list)
            ):
                raise Malformed("repository installables manifest is not schema v1")
            relatives = [_relative(entry, "registration path") for entry in document["registrations"]]
            if len(set(relatives)) != len(relatives):
                raise Malformed("repository installables manifest lists a registration twice")
        except (yaml.YAMLError, Malformed) as error:
            outcomes[key] = {"state": "malformed", **binding.describe(), "error": str(error)}
            continue
        count = 0
        for relative in relatives:
            try:
                row = _registration_rows(
                    binding, relative, key, {}, within=None, enabled=True, cache=cache, fallback=f"{key}:{relative}",
                )
                if row is None:
                    raise Malformed(f"registration {relative} declares no installable")
            except Malformed as error:
                row = _row(f"{key}:{relative}", "malformed", {**binding.describe(), "registration": relative}, error=str(error))
            rows.append(row)
            count += 1
        outcomes[key] = {"state": "listed", **binding.describe(), "installables": count}
    return rows, outcomes


def _mark_conflicts(active: list[dict[str, object]], reserved_names: frozenset[str], reserved_commands: frozenset[str]) -> None:
    claims: dict[tuple[str, str], list[dict[str, object]]] = {}
    for row in active:
        claims.setdefault(("id", str(row["id"])), []).append(row)
        claims.setdefault(("name", str(row["name"])), []).append(row)
        for command in _strings(row, "commands"):
            claims.setdefault(("command", command), []).append(row)
    for (kind, value), owners in claims.items():
        reserved = (kind == "name" and value in reserved_names) or (kind == "command" and value in reserved_commands)
        if len({id(o) for o in owners}) > 1 or reserved:
            for owner in owners:
                owner["state"] = "conflict"
                cast("list[str]", owner.setdefault("conflicts", [])).append(f"{kind}:{value}")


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
    for row in rows:
        if row["state"] == "candidate" and platform not in _strings(row, "platforms"):
            row["state"] = "not-applicable"
    _mark_conflicts(
        [row for row in rows if row["state"] == "candidate"],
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


def plan(
    harness: Path, repositories: Sequence[Path] = (), *, platform: str, first_party: Iterable[str] = (),
    reserved_names: Iterable[str] = (), reserved_commands: Iterable[str] = (),
) -> dict[str, object]:
    """Plan from the harness's composed selection and the listed adopting repositories, in order."""
    if platform not in PLATFORMS:
        raise ValueError(f"Unsupported platform: {platform}")
    cache: dict[str, object] = {}
    plugin_rows, plugin_outcomes = _plugin_rows(_directory(harness), cache)
    repository_rows, repository_outcomes = _repository_rows(repositories, cache)
    rows = plugin_rows + repository_rows
    resolve(
        rows, platform=platform, first_party=first_party,
        reserved_names=reserved_names, reserved_commands=reserved_commands,
    )
    rows.sort(key=lambda row: str(row["id"]))
    unresolved = sorted(
        [key for key, outcome in plugin_outcomes.items() if outcome["state"] in {"source-unavailable", "malformed"}]
        + [key for key, outcome in repository_outcomes.items() if outcome["state"] == "malformed"]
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
