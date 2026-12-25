"""Install adopter-registered supplementary applications through Manager-owned construction.

``plan`` and ``status`` are read-only. ``install`` reuses a qualified selected
generation, otherwise produces the adopter projects at their pinned commit,
exports the dependency closure as an application footprint and constructs it
through ``application_footprints`` under the explicit-request driver. Receipts
are written only after activation.

Exit codes: 0 success, 1 failure, 2 usage error, 3 blocked or incomplete plan.
(The read-only roster planner reports an incomplete plan as 2; this command
keeps 2 for argparse usage errors, so a blocked plan is 3.)
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import redirect_stdout
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
from typing import Any, Protocol, cast
import uuid

from . import supplementary_roster as roster

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_BLOCKED = 3
RECEIPTS_SCHEMA = "worktree-manager.supplementary-receipts"
_INSTALL_STEPS = ("produce", "export", "stage", "activate")
_RETRY_DELAY = 2.0


@dataclass(frozen=True)
class Context:
    """Where installed applications, launchers and Manager-owned receipts live."""

    home: Path
    apps_root: Path
    state_dir: Path
    platform: str

    @classmethod
    def for_home(cls, home: Path, platform: str | None = None) -> Context:
        apps_root = home / ".copilot-extensions" / "apps"
        return cls(
            home, apps_root, apps_root / "worktree-manager" / "state" / "supplementary",
            platform or roster.current_platform(),
        )

    @property
    def receipts_path(self) -> Path:
        return self.state_dir / "receipts.json"


Produce = Callable[[Path, str, str, tuple[str, ...], Path, float], Mapping[str, Path]]
# (snapshots by application name, IPC edges by name, project key by name, output, deadline)
Export = Callable[[Mapping[str, Path], Mapping[str, tuple[str, ...]], Mapping[str, str], Path, float], Path]
Construct = Callable[[list[str]], int]
Qualify = Callable[[Context, str, tuple[str, ...], str], "str | None"]


class Derive(Protocol):
    """``supplementary_roster.plan``'s shape; convergence substitutes a memoized derivation."""

    def __call__(
        self, harness: Path, repositories: Sequence[Path] = (), *, platform: str, first_party: Iterable[str] = (),
        reserved_names: Iterable[str] = (), reserved_commands: Iterable[str] = (),
    ) -> dict[str, object]: ...


class Blocked(Exception):
    """The plan cannot proceed; nothing was changed."""


@dataclass
class Item:
    id: str
    state: str
    source: dict[str, str]
    name: str = ""
    project: str = ""
    commands: tuple[str, ...] = ()
    dependencies: tuple[str, ...] = ()
    action: str = "skipped"
    reasons: list[str] = field(default_factory=list)
    generation: str | None = None
    error: str = ""

    def report(self, *, stage: bool = False) -> dict[str, object]:
        steps: list[str] = {
            "reused": ["reuse"], "recover": ["recover-receipt"],
            "install": list(_INSTALL_STEPS[:3] if stage else _INSTALL_STEPS),
        }.get(self.action, [])
        record: dict[str, object] = {
            "id": self.id, "state": self.state, "action": self.action, "source": self.source,
            "name": self.name, "commands": list(self.commands), "steps": steps,
        }
        if self.reasons:
            record["reasons"] = list(self.reasons)
        if self.generation is not None:
            record["generation"] = self.generation
        return record


# --- installed state (read-only) -------------------------------------------------------------


def _current(root: Path) -> str | None:
    from .self_install import current_version

    version = current_version(root)
    return version if version and (root / "versions" / version).is_dir() else None


def _declaration(slot: Path) -> dict[str, Any] | None:
    try:
        data = json.loads((slot / "application.json").read_bytes())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _source_commit(declaration: Mapping[str, Any]) -> str | None:
    construction = declaration.get("construction")
    identity = construction.get("identity") if isinstance(construction, dict) else None
    source = identity.get("runtime_source") if isinstance(identity, dict) else None
    commit = source.get("source_commit") if isinstance(source, dict) else None
    return commit if isinstance(commit, str) else None


def _commands(declaration: Mapping[str, Any]) -> tuple[str, ...]:
    commands = declaration.get("commands")
    if not isinstance(commands, list):
        return ()
    return tuple(str(command) for command in commands)


def selected_declaration(ctx: Context, name: str) -> tuple[str, dict[str, Any]] | None:
    """The selected generation and its declaration, if ``name`` has one."""
    root = ctx.apps_root / name
    version = _current(root)
    if version is None:
        return None
    declaration = _declaration(root / "versions" / version)
    return None if declaration is None else (version, declaration)


def _complete(root: Path, version: str) -> bool:
    from .self_install import _runtime_installer

    factory: Callable[[], Any] = _runtime_installer
    return bool(factory().runtime.is_complete(root, version))


def launcher_for(ctx: Context, command: str) -> Path | None:
    from .footprint_migration_services import launcher

    return launcher(ctx.home, command)


def qualify_installed(
    ctx: Context, name: str, commands: tuple[str, ...], commit: str, *,
    complete: Callable[[Path, str], bool] = _complete,
) -> str | None:
    """Why the selected installed generation is not ready for this registration, or ``None``."""
    selected = selected_declaration(ctx, name)
    if selected is None:
        return "no selected installed generation"
    version, declaration = selected
    if declaration.get("name") != name or sorted(_commands(declaration)) != sorted(commands):
        return "selected generation's declaration differs from the registration"
    installed_commit = _source_commit(declaration)
    if installed_commit is None:
        return "selected generation does not record its source commit"
    if installed_commit != commit:
        return f"selected generation is from commit {installed_commit}"
    if not complete(ctx.apps_root / name, version):
        return "selected generation has no completion evidence"
    missing = [command for command in commands if launcher_for(ctx, command) is None]
    if missing:
        return f"launcher missing for {', '.join(missing)}"
    return None


def _installed_names(ctx: Context) -> list[str]:
    try:
        return sorted(entry.name for entry in ctx.apps_root.iterdir() if entry.is_dir())
    except FileNotFoundError:
        return []


def _launcher_commands(ctx: Context) -> set[str]:
    from .footprint_migration_services import LAUNCHER_SUFFIXES, _command_of, bin_dir

    directory = bin_dir(ctx.home)
    try:
        entries = list(directory.iterdir())
    except FileNotFoundError:
        return set()
    return {
        _command_of(entry.name)[0] for entry in entries
        if _command_of(entry.name)[1] in LAUNCHER_SUFFIXES
    }


def _slot_commits(ctx: Context, name: str) -> set[str]:
    versions = ctx.apps_root / name / "versions"
    commits: set[str] = set()
    try:
        slots = list(versions.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return commits
    for slot in slots:
        declaration = _declaration(slot)
        commit = _source_commit(declaration) if declaration is not None and declaration.get("name") == name else None
        if commit is not None:
            commits.add(commit)
    return commits


# --- receipts ------------------------------------------------------------------------------


def load_receipts(ctx: Context) -> dict[str, dict[str, Any]]:
    try:
        raw = ctx.receipts_path.read_bytes()
    except FileNotFoundError:
        return {}
    document = json.loads(raw)
    if (
        not isinstance(document, dict) or document.get("schema") != RECEIPTS_SCHEMA
        or document.get("version") != 1 or not isinstance(document.get("receipts"), dict)
    ):
        raise ValueError(f"unsupported supplementary receipts: {ctx.receipts_path}")
    return cast("dict[str, dict[str, Any]]", document["receipts"])


def _merge_receipts(ctx: Context, entries: Mapping[str, Mapping[str, Any]]) -> None:
    """Merge new receipts into the latest document under the receipt lock.

    Only this read-modify-write is serialized; production and construction stay outside it.
    """
    from .config_write_lock import config_write_lock

    ctx.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with config_write_lock(ctx.receipts_path):
        merge_receipts_locked(ctx, entries)


def merge_receipts_locked(ctx: Context, entries: Mapping[str, Mapping[str, Any]]) -> None:
    """``_merge_receipts`` for a caller that already holds the receipt lock."""
    receipts = load_receipts(ctx)
    for key, entry in entries.items():
        for other_id, other in receipts.items():
            if other_id != key and (
                other.get("name") == entry.get("name")
                or set(other.get("commands", [])) & set(entry.get("commands", []))
            ):
                raise ValueError(f"{key} conflicts with concurrently recorded {other_id}; re-plan")
    receipts.update({key: dict(entry) for key, entry in entries.items()})
    _write_receipts(ctx, receipts)


def _write_receipts(ctx: Context, receipts: Mapping[str, Mapping[str, Any]]) -> None:
    payload = json.dumps(
        {"schema": RECEIPTS_SCHEMA, "version": 1, "receipts": dict(sorted(receipts.items()))},
        indent=2, sort_keys=True,
    ) + "\n"
    descriptor, temporary = tempfile.mkstemp(prefix=".receipts-", dir=ctx.state_dir)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, ctx.receipts_path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _receipt(item: Item, version: str, generation: str, declaration: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": item.id, "name": item.name,
        "source": {key: item.source[key] for key in ("repository", "ref", "commit", "registration")},
        "version": version, "generation": generation, "commands": list(item.commands),
        "dependencies": list(item.dependencies), "root_environment": declaration.get("root_environment"),
    }


# --- planning ------------------------------------------------------------------------------


def _item(row: Mapping[str, object]) -> Item:
    source = row.get("source")
    return Item(
        str(row["id"]), str(row["state"]),
        {str(k): str(v) for k, v in source.items()} if isinstance(source, dict) else {},
        name=str(row.get("name", "")), project=str(row.get("project", "")),
        commands=tuple(cast("list[str]", row.get("commands", []))),
        dependencies=tuple(cast("list[str]", row.get("dependencies", []))),
        error=str(row.get("error", "")),
    )


def _items(rows: Sequence[Mapping[str, object]]) -> dict[str, Item]:
    """Items by id; an identity registered by several selection aliases never installs on one."""
    grouped: dict[str, list[Item]] = {}
    for row in rows:
        item = _item(row)
        grouped.setdefault(item.id, []).append(item)
    items: dict[str, Item] = {}
    for key, group in grouped.items():
        item = items[key] = group[0]
        if len(group) > 1:
            states = ", ".join(sorted({other.state for other in group}))
            item.state, item.error = "conflict", f"registered by {len(group)} selections ({states})"
    return items


def _owned(ctx: Context, item: Item, receipts: Mapping[str, Mapping[str, Any]]) -> bool:
    receipt = receipts.get(item.id)
    if receipt is not None and receipt.get("name") == item.name:
        return True
    return item.source.get("commit") in _slot_commits(ctx, item.name)


def _selector_reason(ctx: Context) -> str | None:
    from .application_footprints import _selector_path, install_footprint

    try:
        selected = install_footprint(ctx.home)
    except ValueError as error:
        return str(error)
    if selected == "new":
        return None
    path = _selector_path(ctx.home)
    return (
        f"install footprint selector {path} selects 'legacy'; supplementary installables target the "
        f"new application footprint (write 'new' to {path} to opt in; it is never changed implicitly)"
    )


@dataclass
class Plan:
    complete: bool
    unresolved: list[str]
    items: dict[str, Item]
    selector: str | None
    roster: dict[str, object]

    def report(self, *, stage: bool = False, selected: Iterable[str] | None = None) -> dict[str, object]:
        wanted = set(self.items if selected is None else selected)
        return {
            "complete": self.complete, "unresolved": self.unresolved,
            "installables": [item.report(stage=stage) for key, item in self.items.items() if key in wanted],
        }

    def blocked(self, selected: Iterable[str]) -> bool:
        return not self.complete or any(self.items[key].action == "blocked" for key in selected)


def build_plan(
    ctx: Context, harness: Path, repositories: Sequence[Path] = (), *,
    qualify: Qualify = qualify_installed, derive: Derive = roster.plan,
) -> Plan:
    """Roster, namespace reservations and warm-path qualification; never writes."""
    receipts = load_receipts(ctx)
    first = derive(harness, repositories, platform=ctx.platform)
    rows = [_item(row) for row in cast("list[dict[str, object]]", first["installables"])]
    ours = {item.name for item in rows if item.name and _owned(ctx, item, receipts)}
    receipt_names = {str(receipt.get("name")) for receipt in receipts.values()}
    receipt_commands = {str(c) for receipt in receipts.values() for c in receipt.get("commands", [])}
    first_party: list[str] = []
    reserved_names: list[str] = []
    own_commands: set[str] = set()
    for name in _installed_names(ctx):
        selected = selected_declaration(ctx, name)
        if name in ours or name in receipt_names:
            own_commands.update(_commands(selected[1]) if selected else ())
        elif selected is not None:
            first_party.append(name)
        else:
            reserved_names.append(name)
    reserved_commands = sorted(_launcher_commands(ctx) - receipt_commands - own_commands)
    # The canonical first-party namespace is reserved whether or not it is installed here;
    # only installed, selected applications become ``first-party:`` providers.
    from .footprint_migration_state import APPLICATIONS

    result = derive(
        harness, repositories, platform=ctx.platform, first_party=first_party,
        reserved_names=sorted({*reserved_names, *APPLICATIONS}),
        reserved_commands=sorted({*reserved_commands, *APPLICATIONS}),
    )
    items = _items(cast("list[dict[str, object]]", result["installables"]))
    conflicts = {
        str(row["id"]): cast("list[str]", row.get("conflicts", []))
        for row in cast("list[dict[str, object]]", result["installables"])
    }
    complete = bool(result["complete"])
    unresolved = [str(key) for key in cast("list[object]", result["unresolved"])]
    selector = _selector_reason(ctx)
    required = [item for item in items.values() if item.state == "required"]
    projects: dict[tuple[str, str], list[Item]] = {}
    for item in required:
        # Project keys are local to their repository's python-projects table.
        projects.setdefault((item.source.get("repository", ""), item.project), []).append(item)
    order = _topological([item.id for item in required], items)
    for key in order:
        item = items[key]
        receipt = receipts.get(key)
        selected = selected_declaration(ctx, item.name)
        commit = item.source["commit"]
        reason = qualify(ctx, item.name, item.commands, commit)
        if selector is not None:
            # Refuse before either warm path: a legacy profile neither reuses nor recovers.
            item.reasons.append(selector)
        if (
            not item.reasons and receipt is not None and selected is not None and reason is None
            and receipt.get("name") == item.name and receipt.get("generation") == selected[0]
            and receipt.get("source", {}).get("commit") == commit
            and receipt.get("source", {}).get("registration") == item.source.get("registration")
        ):
            item.action, item.generation = "reused", selected[0]
            continue
        if not complete:
            item.reasons.append(f"roster is incomplete: {', '.join(unresolved)}")
        for other_id, other in receipts.items():
            if other_id == key:
                continue
            if other.get("name") == item.name:
                item.reasons.append(f"name {item.name} is owned by {other_id}")
            for command in sorted(set(item.commands) & {str(c) for c in other.get("commands", [])}):
                item.reasons.append(f"command {command} is owned by {other_id}")
        if len(projects[(item.source.get("repository", ""), item.project)]) > 1:
            item.reasons.append(f"project key {item.project} is registered by more than one installable")
        for dependency in item.dependencies:
            if dependency in items and items[dependency].action == "blocked":
                item.reasons.append(f"dependency {dependency} is blocked")
        # A receipt left from this owner's previous generation is stale, not proof against recovery.
        if (
            (receipt is None or receipt.get("name") == item.name) and selected is not None and reason is None
            and _source_commit(selected[1]) == commit and not item.reasons
        ):
            item.action, item.generation = "recover", selected[0]
            continue
        item.action = "blocked" if item.reasons else "install"
    for item in items.values():
        if item.state in {"conflict", "missing-dependency", "dependency-cycle", "malformed"}:
            item.action = "blocked"
            item.reasons.append(item.state)
            if item.error:
                item.reasons.append(item.error)
            item.reasons.extend(f"reserved {value}" for value in conflicts.get(item.id, []))
            if item.state == "missing-dependency":
                missing = [
                    dependency for dependency in item.dependencies
                    if dependency.startswith("first-party:") and dependency[12:] not in first_party
                ]
                item.reasons.extend(f"{dependency} is not installed" for dependency in missing)
    return Plan(complete, unresolved, items, selector, result)


def _topological(keys: Iterable[str], items: Mapping[str, Item]) -> list[str]:
    from graphlib import TopologicalSorter

    wanted = set(keys)
    graph = {key: [dep for dep in items[key].dependencies if dep in wanted] for key in sorted(wanted)}
    return list(TopologicalSorter(graph).static_order())


def _reach(keys: Iterable[str], items: Mapping[str, Item]) -> set[str]:
    """The dependency closure, unordered: it may contain a cycle the roster already blocked."""
    pending, seen = list(keys), set[str]()
    while pending:
        key = pending.pop()
        if key in seen:
            continue
        seen.add(key)
        pending.extend(dep for dep in items[key].dependencies if dep in items)
    return seen


# --- default boundaries ----------------------------------------------------------------------


def default_produce(
    checkout: Path, commit: str, ref: str, projects: tuple[str, ...], output: Path, deadline: float,
) -> Mapping[str, Path]:
    from .runtime_source_prepare import prepare_adopter_applications, preparer

    return prepare_adopter_applications(preparer(), checkout, commit, ref, projects, output, deadline=deadline)


def default_export(
    snapshots: Mapping[str, Path], dependencies: Mapping[str, tuple[str, ...]], projects: Mapping[str, str],
    output: Path, deadline: float,
) -> Path:
    from .runtime_source_prepare import export_prepared_footprint, preparer

    return export_prepared_footprint(
        preparer(), snapshots, dependencies, output, deadline=deadline, projects=projects,
    )


def default_construct(argv: list[str]) -> int:
    from .application_footprints import main as construct

    with redirect_stdout(sys.stderr):
        return construct(argv)


# --- installation ----------------------------------------------------------------------------


def _checkouts(harness: Path, repositories: Sequence[Path], items: Iterable[Item]) -> dict[str, roster.SourceBinding]:
    """Bind each item's committed source to a local checkout at exactly its planned commit."""
    from plugin_resolve import local_marketplace_path

    from .repository_suite_roster import composed_settings

    bindings: dict[str, roster.SourceBinding] = {}
    repository_bindings = [roster.bind_source(path) for path in repositories]
    settings = None
    for item in items:
        marketplace = item.source.get("marketplace")
        if marketplace:
            settings = settings or composed_settings(harness)
            location = local_marketplace_path(marketplace, settings, repo_dir=harness)
            candidates = [roster.bind_source(location)] if location is not None else []
        else:
            candidates = repository_bindings
        binding = next((
            candidate for candidate in candidates
            if candidate.repository == item.source["repository"] and candidate.commit == item.source["commit"]
            and candidate.ref == item.source["ref"]
        ), None)
        if binding is None:
            raise ValueError(f"source of {item.id} moved since planning; re-plan")
        bindings[item.id] = binding
    return bindings


def _validate_footprint(footprint: Path, build: Sequence[Item], items: Mapping[str, Item]) -> dict[str, dict[str, Any]]:
    record = json.loads((footprint / "footprint.json").read_bytes())
    rows = {str(row["name"]): row for row in record["apps"]}
    if sorted(rows) != sorted(item.name for item in build):
        raise ValueError("exported footprint applications differ from the registrations")
    declarations: dict[str, dict[str, Any]] = {}
    for item in build:
        declaration = _declaration(footprint / "apps" / item.name)
        expected_dependencies = sorted(items[dep].name for dep in item.dependencies if dep in items)
        if (
            declaration is None or declaration.get("name") != item.name
            or sorted(_commands(declaration)) != sorted(item.commands)
            or item.name not in _commands(declaration)
            or sorted(rows[item.name]["dependencies"]) != expected_dependencies
        ):
            raise ValueError(f"exported application {item.name} differs from its registration {item.id}")
        declarations[item.name] = declaration
    return declarations


def _environment_conflicts(
    ctx: Context, declarations: Mapping[str, Mapping[str, Any]], receipts: Mapping[str, Mapping[str, Any]],
    build: Sequence[Item],
) -> list[str]:
    owners: dict[str, str] = {}
    for name in _installed_names(ctx):
        selected = selected_declaration(ctx, name)
        if selected is not None and isinstance(selected[1].get("root_environment"), str):
            owners[selected[1]["root_environment"]] = name
    for receipt in receipts.values():
        if isinstance(receipt.get("root_environment"), str):
            owners.setdefault(receipt["root_environment"], str(receipt.get("name")))
    names = {item.name for item in build}
    return [
        f"root environment {declaration.get('root_environment')} of {name} is owned by {owners[str(declaration.get('root_environment'))]}"
        for name, declaration in declarations.items()
        if str(declaration.get("root_environment")) in owners
        and owners[str(declaration.get("root_environment"))] not in names
    ]


def _installed_bindings(ctx: Context, plan: Plan, build: Sequence[Item]) -> list[str]:
    """``VARIABLE=ROOT`` for every installed dependency of the build, transitively."""
    building = {item.id for item in build}
    names: set[str] = set()
    pending = [dep for item in build for dep in item.dependencies]
    seen: set[str] = set()
    while pending:
        dep = pending.pop()
        if dep in seen or dep in building:
            continue
        seen.add(dep)
        if dep.startswith("first-party:"):
            names.add(dep.split(":", 1)[1])
        elif dep in plan.items:
            names.add(plan.items[dep].name)
            pending.extend(plan.items[dep].dependencies)
    bindings: list[str] = []
    for name in sorted(names):
        selected = selected_declaration(ctx, name)
        variable = selected[1].get("root_environment") if selected is not None else None
        if isinstance(variable, str) and variable:
            bindings.append(f"{variable}={ctx.apps_root / name}")
    return bindings


def install(
    ctx: Context, harness: Path, repositories: Sequence[Path] = (), ids: Sequence[str] = (), *,
    dry_run: bool = False, stage: bool = False, timeout: float = 1800.0,
    produce: Produce = default_produce, export: Export = default_export,
    construct: Construct = default_construct, qualify: Qualify = qualify_installed,
    sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
    derive: Derive = roster.plan,
) -> tuple[int, dict[str, object]]:
    deadline = clock() + timeout
    while True:
        plan = build_plan(ctx, harness, repositories, qualify=qualify, derive=derive)
        # Enabled registrations the roster could not make required (conflict, missing dependency, ...)
        # are selectable so they block visibly instead of being skipped.
        eligible = [
            key for key, item in plan.items.items() if item.state == "required" or item.action == "blocked"
        ]
        unknown = [key for key in ids if key not in eligible]
        if unknown:
            report = plan.report(stage=stage)
            report["error"] = f"not a required installable: {', '.join(unknown)}"
            return EXIT_BLOCKED, report
        selected = list(ids) or eligible
        closure = _reach(selected, plan.items)
        report = plan.report(stage=stage, selected=closure)
        report["dry_run"] = dry_run
        # Before ordering: a blocked closure may hold a dependency cycle.
        if plan.blocked(closure):
            return EXIT_BLOCKED, report
        if dry_run:
            return EXIT_OK, report
        ordered = _topological(closure, plan.items)
        from . import supplementary_ownership as ownership

        # The attempt leases what it builds on and publishes, and publishes recovered receipts
        # in the same locked step, so a concurrent retirement cannot remove them underneath it.
        actions = {key: plan.items[key].action for key in ordered}
        publishing = [key for key, action in actions.items() if action in {"install", "recover"}]
        held: str | None = None
        if publishing:
            recovered = {} if stage else _recovered(ctx, [plan.items[key] for key in publishing])
            held, busy = ownership.lease(
                ctx, installed=[key for key, action in actions.items() if action == "reused"],
                publishing=publishing, recovered=recovered, lifetime=deadline - clock(),
            )
            if held is None:
                if clock() + _RETRY_DELAY >= deadline:
                    report["result"] = "failed"
                    report["error"] = f"{busy} until the deadline; nothing was installed"
                    return EXIT_FAILED, report
                sleep(_RETRY_DELAY)
                continue
        try:
            code = _attempt(
                ctx, harness, repositories, plan, ordered, report, stage=stage, deadline=deadline,
                produce=produce, export=export, construct=construct, qualify=qualify, clock=clock,
            )
        finally:
            if held is not None:
                ownership.release(ctx, held)
        if code is not None:
            return code, report
        if clock() + _RETRY_DELAY >= deadline:
            report["result"] = "failed"
            report["error"] = "construction stayed busy until the deadline; no request was admitted"
            return EXIT_FAILED, report
        sleep(_RETRY_DELAY)


def _recovered(ctx: Context, items: Sequence[Item]) -> dict[str, dict[str, Any]]:
    """Receipts to re-publish for selected generations recovered without one."""
    entries: dict[str, dict[str, Any]] = {}
    for item in items:
        if item.action != "recover":
            continue
        found = selected_declaration(ctx, item.name)
        if found is None:
            raise ValueError(f"selected generation of {item.name} disappeared; re-plan")
        entries[item.id] = _receipt(item, str(found[1]["construction"]["runtime_version"]), found[0], found[1])
    return entries


def _attempt(
    ctx: Context, harness: Path, repositories: Sequence[Path], plan: Plan, ordered: list[str],
    report: dict[str, object], *, stage: bool, deadline: float, produce: Produce, export: Export,
    construct: Construct, qualify: Qualify, clock: Callable[[], float],
) -> int | None:
    """Build one planned, leased closure; ``None`` means construction was busy."""
    # Reused and recovered dependencies are installed inputs: never produced or activated again.
    build = [plan.items[key] for key in ordered if plan.items[key].action == "install"]
    if not build:
        report["result"] = "complete"
        return EXIT_OK
    return _install_once(
        ctx, harness, repositories, plan, build,
        stage=stage, deadline=deadline, produce=produce, export=export, construct=construct,
        qualify=qualify, clock=clock, report=report,
    )


def _install_once(
    ctx: Context, harness: Path, repositories: Sequence[Path], plan: Plan, build: list[Item], *,
    stage: bool, deadline: float, produce: Produce, export: Export, construct: Construct,
    qualify: Qualify, clock: Callable[[], float], report: dict[str, object],
) -> int | None:
    """One attempt; ``None`` means the driver was busy and admitted nothing."""
    from .application_footprints import BUSY_EXIT

    attempt = uuid.uuid4().hex
    prepared_root = ctx.state_dir / "prepared"
    export_root = ctx.state_dir / "exports"
    outputs: list[Path] = []
    try:
        bindings = _checkouts(harness, repositories, build)
        snapshots: dict[str, Path] = {}
        groups: dict[tuple[str, str, str], list[Item]] = {}
        for item in build:
            binding = bindings[item.id]
            groups.setdefault((str(binding.root), binding.commit, binding.ref), []).append(item)
        produced: dict[str, Path] = {}
        for index, ((root, commit, ref), members) in enumerate(groups.items()):
            output = prepared_root / f"{attempt}-{index}"
            outputs.append(output)
            ctx.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            prepared_root.mkdir(mode=0o700, exist_ok=True)
            result = produce(Path(root), commit, ref, tuple(item.project for item in members), output, deadline)
            if set(result) != {item.project for item in members}:
                raise ValueError("producer returned a different project set")
            produced.update((item.id, result[item.project]) for item in members)
        for item in build:
            # Export identities are app names; project keys are only unique within one repository.
            snapshots[item.name] = produced[item.id]
        building = {item.id for item in build}
        # Edges to installed dependencies are satisfied already; the footprint carries only built ones.
        dependencies = {
            item.name: tuple(plan.items[dep].name for dep in item.dependencies if dep in building)
            for item in build
        }
        export_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        output = export_root / attempt
        outputs.append(output)
        footprint = export(snapshots, dependencies, {item.name: item.project for item in build}, output, deadline)
        declarations = _validate_footprint(footprint, build, {key: plan.items[key] for key in building})
        receipts = load_receipts(ctx)
        conflicts = _environment_conflicts(ctx, declarations, receipts, build)
        if conflicts:
            report["result"] = "blocked"
            report["error"] = "; ".join(conflicts)
            return EXIT_BLOCKED
        remaining = deadline - clock()
        if not math.isfinite(remaining) or remaining <= 0:
            raise TimeoutError("supplementary installation deadline expired before construction")
        argv = [
            str(footprint), "--apps-root", str(ctx.apps_root), "--apply",
            *(flag for item in build for flag in ("--app", item.name)),
            # Installed dependencies keep their roots bound for the built applications' setup.
            *(flag for binding in _installed_bindings(ctx, plan, build) for flag in ("--root-binding", binding)),
            *(["--stage"] if stage else []), "--timeout", str(min(remaining, 7200.0)),
        ]
        code = construct(argv)
        if code == BUSY_EXIT:
            return None
        if code != 0:
            report["result"] = "failed"
            report["error"] = (
                f"application construction exited {code}; it is not replayed. Inspect "
                "`worktree-manager update --recovery-status` before retrying"
            )
            return EXIT_FAILED
        if stage:
            report["result"] = "staged"
            return EXIT_OK
        entries: dict[str, dict[str, Any]] = {}
        incomplete: list[str] = []
        for item in build:
            found = selected_declaration(ctx, item.name)
            version = str(declarations[item.name]["construction"]["runtime_version"])
            reason = qualify(ctx, item.name, item.commands, item.source["commit"])
            if reason is None and found is not None and found[0] != version and not found[0].startswith(
                version + ".repair."
            ):
                reason = f"selected {found[0]}, not the constructed {version}"
            if reason is not None or found is None:
                incomplete.append(f"{item.name}: {reason}")
                continue
            entries[item.id] = _receipt(item, version, found[0], found[1])
        if incomplete:
            report["result"] = "incomplete"
            report["error"] = (
                "construction finished but the installed generation does not qualify; no receipt was "
                "recorded: " + "; ".join(incomplete)
            )
            return EXIT_FAILED
        _merge_receipts(ctx, entries)
        report["result"] = "installed"
        report["installed"] = [item.id for item in build]
        return EXIT_OK
    finally:
        for path in outputs:
            shutil.rmtree(path, ignore_errors=True)


# --- status / which --------------------------------------------------------------------------


def status(ctx: Context, *, qualify: Qualify = qualify_installed) -> dict[str, object]:
    rows = []
    for key, receipt in sorted(load_receipts(ctx).items()):
        name = str(receipt.get("name"))
        commands = tuple(str(c) for c in receipt.get("commands", []))
        reason = qualify(ctx, name, commands, str(receipt.get("source", {}).get("commit")))
        selected = selected_declaration(ctx, name)
        if reason is None and (selected is None or selected[0] != receipt.get("generation")):
            reason = "selected generation differs from the receipt"
        rows.append({
            "id": key, "name": name, "source": receipt.get("source"), "version": receipt.get("version"),
            "generation": receipt.get("generation"), "qualified": reason is None,
            **({"reason": reason} if reason else {}),
        })
    return {"receipts_path": str(ctx.receipts_path), "installables": rows}


def install_command(
    key: str, harness: Path | None, repositories: Sequence[Path] = (), *, windows: bool | None = None,
) -> str:
    """The complete explicit install action for ``key``: install requires its source context.

    Windows renders PowerShell literal strings (no ``$`` or backtick expansion); elsewhere POSIX sh.
    """
    import re
    import shlex

    powershell = os.name == "nt" if windows is None else windows

    def quoted(path: Path | str) -> str:
        text = str(path)
        if powershell:
            # Barewords stay readable; a leading ``-`` or ``@`` would be a parameter or a splat.
            safe = re.fullmatch(r"[A-Za-z0-9_.:/\\@-]+", text) and text[0] not in "-@"
            return text if safe else "'" + text.replace("'", "''") + "'"
        return shlex.quote(text)

    return " ".join([
        "worktree-manager", "supplementary", "install", quoted(key),
        "--harness", quoted(harness) if harness is not None else "<harness-checkout>",
        *(part for path in repositories for part in ("--repository", quoted(path))),
    ])


def which(
    ctx: Context, command: str, harness: Path | None = None, repositories: Sequence[Path] = (),
) -> tuple[int, str]:
    """The installed launcher for ``command``; never installs and never falls back to source."""
    for key, receipt in sorted(load_receipts(ctx).items()):
        if command in receipt.get("commands", []):
            path = launcher_for(ctx, command)
            if path is not None:
                return EXIT_OK, str(path)
            return EXIT_FAILED, (
                f"{command} is owned by {key} but its launcher is not installed; run "
                f"`{install_command(key, harness, repositories)}`"
            )
    if harness is not None:
        result = roster.plan(harness, repositories, platform=ctx.platform)
        for row in cast("list[dict[str, object]]", result["installables"]):
            if command in cast("list[str]", row.get("commands", [])):
                return EXIT_FAILED, (
                    f"{command} is not installed; run `{install_command(str(row['id']), harness, repositories)}`"
                )
    return EXIT_FAILED, f"{command} is not provided by any installed supplementary installable"


# --- CLI ---------------------------------------------------------------------------------------


def _text(report: Mapping[str, object]) -> str:
    lines = []
    for row in cast("list[dict[str, Any]]", report.get("installables", [])):
        detail = "; ".join(row.get("reasons", []))
        steps = ",".join(row.get("steps", []))
        lines.append(
            f"{row['action']:<8} {row['id']}" + (f" [{steps}]" if steps else "") + (f" ({detail})" if detail else "")
        )
    for key in ("result", "error"):
        if key in report:
            lines.append(f"{key}: {report[key]}")
    return "\n".join(lines) if lines else "no supplementary installables"


def main(argv: list[str] | None = None, *, context: Context | None = None) -> int:
    parser = argparse.ArgumentParser(prog="worktree-manager supplementary", description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)

    def sources(sub: argparse.ArgumentParser, *, required: bool) -> None:
        sub.add_argument("--harness", type=Path, required=required, help="worktree whose composed selection applies")
        sub.add_argument("--repository", type=Path, action="append", default=[], help="adopting checkout (repeatable)")

    planned = commands.add_parser("plan", allow_abbrev=False, help="read-only roster and install actions")
    sources(planned, required=True)
    planned.add_argument("--json", action="store_true")
    installing = commands.add_parser("install", allow_abbrev=False, help="install required installables")
    installing.add_argument("ids", nargs="*", metavar="ID")
    sources(installing, required=True)
    installing.add_argument("--dry-run", "-n", action="store_true")
    installing.add_argument("--stage", action="store_true", help="stage only; never activate or record a receipt")
    installing.add_argument("--timeout", type=float, default=1800.0)
    installing.add_argument("--json", action="store_true")
    reporting = commands.add_parser("status", allow_abbrev=False, help="receipts and installed qualification")
    reporting.add_argument("--json", action="store_true")
    resolving = commands.add_parser("which", allow_abbrev=False, help="installed launcher for a command")
    resolving.add_argument("name", metavar="COMMAND")
    sources(resolving, required=False)
    from . import supplementary_retire, supplementary_update

    supplementary_retire.add_parser(commands, sources)
    supplementary_update.add_parsers(commands, sources)
    args = parser.parse_args(argv)
    ctx = context or Context.for_home(Path.home())
    try:
        if args.command == "retire":
            code, report = supplementary_retire.run(args, ctx, parser.error)
            print(json.dumps(report, indent=2, sort_keys=True) if args.json else supplementary_retire.text(report))
            return code
        if args.command == supplementary_update.UPDATE_STEP_COMMAND:
            # Work output goes to stderr so the completion contract is the only stdout line.
            with redirect_stdout(sys.stderr):
                payload = supplementary_update.update_step_payload(ctx)
            print(json.dumps(payload))
            return EXIT_OK
        if args.command in {"enroll", "unenroll", "converge"}:
            code, report = supplementary_update.run(args, ctx)
            print(json.dumps(report, indent=2, sort_keys=True))
            return code
        if args.command == "which":
            harness, repositories = args.harness, args.repository
            enrolled = supplementary_update.load_enrollment(ctx) if harness is None else None
            if enrolled is not None:
                harness, repositories = enrolled
            code, message = which(ctx, args.name, harness, repositories)
            print(message, file=sys.stdout if code == EXIT_OK else sys.stderr)
            return code
        if args.command == "status":
            report = status(ctx)
            print(json.dumps(report, indent=2, sort_keys=True) if args.json else "\n".join(
                f"{'ready' if row['qualified'] else 'unready':<8} {row['id']} {row['generation']}"
                + (f" ({row['reason']})" if "reason" in row else "")
                for row in cast("list[dict[str, Any]]", report["installables"])
            ) or "no supplementary receipts")
            return EXIT_OK
        if args.command == "plan":
            plan = build_plan(ctx, args.harness, args.repository)
            report = plan.report()
            code = EXIT_BLOCKED if plan.blocked(plan.items) else EXIT_OK
        else:
            if not math.isfinite(args.timeout) or not 0 < args.timeout <= 7200:
                parser.error("--timeout must be finite seconds in (0, 7200]")
            code, report = install(
                ctx, args.harness, args.repository, args.ids,
                dry_run=args.dry_run, stage=args.stage, timeout=args.timeout,
            )
    except (OSError, ValueError, KeyError, TimeoutError) as error:
        print(f"supplementary: {error}", file=sys.stderr)
        return EXIT_FAILED
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else _text(report))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
