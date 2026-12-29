"""State map, copy plan and journal for the legacy-to-app-footprint migration.

Legacy per-application roots (``~/.<app>``) map to ``~/.copilot-extensions/apps/<app>``
with the same relative layout. agent-worktrees splits: its coupled registry goes
to ``<suite>/registry``, its projection database to ``apps/agent-worktrees/state``,
and each registered project's legacy state root to ``<suite>/repos/<project>``.
Version slots, installer infrastructure, caches, logs, run/lock files and
generated registries are never state. Every application root is mapped even
when one side is absent, so state created during the soak is rolled back too.
Legacy files are only read by apply; rollback copies back by journal, and
anything either direction would discard is moved into the journal instead.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .footprint_follow import ROOT_SCAFFOLDING
from .footprint_migration_copy import (
    SQLITE_SIDECARS, classify, copy_file, first_indirect, indirect, move_aside, narrow_to,
    sha256, write_json_private,
)
from .footprint_migration_receipt import (
    SUITE_FOOTPRINT_RECEIPT,
    ensure_suite_footprint_receipt,
    safe_restore_suite_footprint_receipt as safe_restore_suite_footprint_receipt,
)

SUITE_NAME = ".copilot-extensions"
JOURNAL_SCHEMA = "copilot-extensions.footprint-migration-journal"
RECONCILED_JOURNAL_SCHEMA = "copilot-extensions.footprint-migration-journal.reconciled"

APPLICATIONS = (
    "fleet-manager", "agent-bridge", "agent-codespaces", "agent-containers", "agent-dispatch",
    "agent-index", "agent-logger", "agent-machines", "agent-mcp", "agent-pull-requests",
    "agent-remote-driver", "agent-ssh", "agent-vault", "agent-worktrees", "budget-guidance",
    "agent-chat-service", "agent-dispatch-service", "agent-index-service",
    "agent-pull-requests-service", "agent-ssh-service", "worktree-manager",
)
# Protected connectivity: never quiesced, copied or switched.
SSH_CARRIERS = ("agent-ssh", "agent-ssh-service")
# Applications whose legacy install root is another application's root.
SHARED_ROOTS = {"agent-dispatch-service": "agent-dispatch"}

SUITE_OWNED = frozenset({
    "apps", "registry", "repos", "footprint-migration", "footprint-writers", "maintenance",
    "maintenance.json", "install-footprint", "update", "update-driver", "installer-diagnostics",
    "bin", "logs",
})
WORKTREES_REGISTRY = frozenset({
    "config.yaml", "config.d", "projects.yaml", "repos.yaml", "forks.yaml", "allow-edits.json",
    "repo-freshness.json", "guarded-anchors", "pr-remediation",
})
WORKTREES_STATE = frozenset({"worktrees-current.sqlite3"})
# Machine-global, read in place by both footprints, so neither copied nor switched.
WORKTREES_IN_PLACE = frozenset({"accounts.yaml", "control-plane-providers.d"})
# The Manager daemon's own runtime files; the incoming daemon writes its own.
MANAGER_DAEMON_OWNED = frozenset({
    "mux-mapping.json", "mux-daemon-routing", "picker-sessions", "update-check.json",
})
# Disposable Manager source-checkout and wheel-preparation caches; rebuilt on demand.
MANAGER_DISPOSABLE_CACHES = frozenset({"manager-source", "runtime-sources"})
# Disposable Dispatch-materialized companion runtime caches (legacy + new); rebuilt on demand.
DISPATCH_DISPOSABLE_RUNTIMES = frozenset({"managed-runtimes", "mr"})
# Separate warm embedding-engine runtime (kept in place / sibling app, never app state).
INDEX_ENGINE_RUNTIME = frozenset({"engine"})

_EXCLUDED_NAMES = frozenset({
    "versions", "current-version", "last-known-good", "bin", "scripts", "psmux", "staging",
    "bootstrap-acquisition", "logs", "log", "run", "tmp", "temp", ".venv", "venv",
    "__pycache__", "binstub-receipts", "deploy-manifest.json", "runtime-references.json",
    ".construction-leases", ".install-stage", ".installer-inputs", ".publication-leases",
    ".reference-transaction-leases", ".retention-leases", ".session-context",
    # Generated per-session registries, rebuilt by their writers.
    "status-monitor.d", "status-monitor-handoffs.d", "status-monitor-roots.d",
    ".payload-provision.lock.d",
    # Known rebuildable caches. Named exactly: durable files such as
    # config.d/cache.yaml must still migrate.
    "cache", "list-cache", "token-cache", "catalog-cache", "review-cache",
    "managed-mux-cache.json", "plugin-reconcile-cache.json", "worktree-status-cache.sqlite3",
})
# Installer-owned application-root scaffolding: activation regenerates it with
# its own root's paths, so carrying it across would point one footprint at the
# other. Excluded only directly under an application root (``StateRoot``); nested
# names and project roots' files of the same name are ordinary state.
_ROOT_SCAFFOLDING = ROOT_SCAFFOLDING
# Per-process runtime markers an application root holds for its live service:
# a routing table naming a pid and port, a relay port, an update-in-progress
# epoch, and the ``.ensure*`` attempt and lock files. Copied across, they send the incoming footprint's clients to a dead
# legacy endpoint or hold its update path, so each footprint writes its own.
_ROOT_RUNTIME = frozenset({
    "active.json", "active.lock", "relay-port", "update-in-progress",
    "update-in-progress.refcount", "serve.sock.endpoint",
})

_EXCLUDED_PREFIXES = ("mux-daemon", ".mux-link-cache-", ".venv.legacy-")
_EXCLUDED_SUFFIXES = (
    ".log", ".lock", ".pid", ".token", ".tmp", ".bak", "-wal", "-shm", "-journal",
    "-locks", "-routing", "-leases", ".migrating",
)
# Transient per-session telemetry directories under a project state root: live
# Copilot sessions and the telemetry uploader continuously create, drain, and
# regenerate them while sessions follow the move. Durable files directly under
# ``telemetry/`` (such as ``state.db`` or config) still migrate.
PROJECT_TRANSIENT_PATHS = frozenset({
    ("telemetry", "spool"),
    ("telemetry", "runtime"),
    ("telemetry", "hook-runs"),
})
_PROJECT = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}")
_PROJECT_MARKERS = ("config.yaml", "worktrees", "reserved-worktree-ids")
_RESERVED = re.compile(r"(?i)^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.|$)")


def suite_root(home: Path) -> Path:
    return home / SUITE_NAME


def journal_root(home: Path) -> Path:
    return suite_root(home) / "footprint-migration"


def migration_dir(home: Path, migration_id: str) -> Path:
    return journal_root(home) / migration_id


def excluded(name: str) -> bool:
    """Whether one path component is runtime, installer or cache data, never state."""
    folded = name.casefold()
    return (
        folded in _EXCLUDED_NAMES or ".bak" in folded
        or ".tmp-" in folded or folded.startswith(_EXCLUDED_PREFIXES)
        or folded.endswith(_EXCLUDED_SUFFIXES)
    )


def _fold(names: frozenset[str]) -> frozenset[str]:
    return frozenset(name.casefold() for name in names)


@dataclass(frozen=True)
class StateRoot:
    """One legacy directory and where its state lives in the app footprint.

    ``only`` limits the forward walk to those top-level names; ``skip`` names
    are never mapped in either direction. Relative layout is preserved.
    """

    app: str
    kind: str
    legacy: Path
    new: Path
    only: frozenset[str] | None = None
    skip: frozenset[str] = frozenset()

    def _admits(self, rel: tuple[str, ...]) -> bool:
        top = rel[0].casefold()
        if top in _fold(self.skip):
            return False
        if self.kind == "project":
            return len(rel) < 2 or (top, rel[1].casefold()) not in PROJECT_TRANSIENT_PATHS
        # Installer scaffolding sits only at an application root; a project's
        # identically named files are ordinary state.
        return (
            top not in _ROOT_SCAFFOLDING and top not in _ROOT_RUNTIME
            and not top.startswith((".ensure", "venv.legacy-", "current.legacy-"))
        )

    def forward(self, rel: tuple[str, ...]) -> bool:
        top = rel[0].casefold()
        return (self.only is None or top in _fold(self.only)) and self._admits(rel)

    def reverse(self, rel: tuple[str, ...]) -> bool:
        return self._admits(rel)

    def report(self) -> dict[str, Any]:
        return {
            "app": self.app, "kind": self.kind, "legacy": str(self.legacy), "new": str(self.new),
            "legacyExists": classify(self.legacy) == "directory",
            **({"only": sorted(self.only)} if self.only is not None else {}),
            **({"skip": sorted(self.skip)} if self.skip else {}),
        }


@dataclass
class StateMap:
    roots: list[StateRoot] = field(default_factory=list)
    protected: list[dict[str, Any]] = field(default_factory=list)
    notes: list[dict[str, Any]] = field(default_factory=list)
    refusals: list[dict[str, Any]] = field(default_factory=list)

    def legacy_roots(self) -> list[Path]:
        return _unique(root.legacy for root in self.roots)

    def new_roots(self) -> list[Path]:
        return _unique(root.new for root in self.roots)

    def root_keys(self) -> set[tuple[str, str, str]]:
        return {
            (root.kind, os.path.normcase(str(root.legacy)), os.path.normcase(str(root.new)))
            for root in self.roots
        }


def _unique(paths: Any) -> list[Path]:
    seen: dict[str, Path] = {}
    for path in paths:
        seen.setdefault(os.path.normcase(str(path)), path)
    return list(seen.values())


def _same(left: Path, right: Path) -> bool:
    return os.path.normcase(str(left)) == os.path.normcase(str(right))


def _read_yaml(path: Path) -> dict[str, Any]:
    import yaml

    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        value = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise ValueError(f"unreadable registry {path}: {error}") from error
    return value if isinstance(value, dict) else {}


def _expand(configured: str, home: Path) -> Path:
    if configured == "~" or configured.startswith(("~/", "~\\")):
        return home / configured[2:]
    return Path(os.path.expanduser(configured))


def _registered(registry: Path, home: Path) -> dict[str, Path]:
    """Project names a registry declares, with their legacy state roots."""
    projects = _read_yaml(registry / "projects.yaml").get("projects") or {}
    repos = _read_yaml(registry / "repos.yaml").get("repos") or {}
    namespaced = suite_root(home) / "repos"
    names: dict[str, Path] = {}
    if isinstance(projects, dict):
        for name, entry in projects.items():
            configured = entry.get("config_dir") if isinstance(entry, dict) else None
            legacy = home / f".{name}"
            if isinstance(configured, str):
                path = _expand(configured, home)
                # The app footprint records its own namespaced root; its legacy root is ~/.<name>.
                if not _same(path.parent, namespaced):
                    legacy = path
            names[str(name)] = legacy
    if isinstance(repos, dict):
        for name, entry in repos.items():
            if isinstance(entry, dict) and entry.get("class") in ("worktree", "knowledge"):
                names.setdefault(str(name), home / f".{name}")
    return names


def _project_names(home: Path, state: StateMap) -> dict[str, Path]:
    """Projects from both registries and existing ``<suite>/repos`` roots.

    The app-footprint side counts too: a project registered during the soak
    has no legacy root yet, and rollback must still carry its state back.
    """
    suite = suite_root(home)
    names: dict[str, Path] = {}
    for registry in (home / ".agent-worktrees", suite / "registry"):
        try:
            for name, legacy in _registered(registry, home).items():
                names.setdefault(name, legacy)
        except (OSError, ValueError) as error:
            state.refusals.append({
                "reason": "registry-unreadable", "registry": str(registry), "detail": str(error),
            })
    repos = suite / "repos"
    if classify(repos) == "directory":
        with os.scandir(repos) as entries:
            for entry in entries:
                if classify(Path(entry.path)) in ("directory", "indirect"):
                    names.setdefault(entry.name, home / f".{entry.name}")
    return names


def _project_roots(home: Path, state: StateMap, claimed: set[str]) -> None:
    suite = suite_root(home)
    for name, legacy in sorted(_project_names(home, state).items()):
        if not _PROJECT.fullmatch(name) or name.endswith(".") or _RESERVED.match(name):
            state.refusals.append({"reason": "project-name-invalid", "project": name})
            continue
        new = suite / "repos" / name
        old_kind, new_kind = classify(legacy), classify(new)
        detail = {"project": name, "legacy": str(legacy), "new": str(new)}
        if old_kind == "indirect":
            state.refusals.append({"reason": "project-root-indirect", **detail})
            continue
        if new_kind == "indirect":
            state.refusals.append({"reason": "destination-indirect", "path": str(new)})
            continue
        if old_kind != "directory" and new_kind != "directory":
            if old_kind == "other":
                state.notes.append({"reason": "not-project-state", **detail})
            continue
        if old_kind == "other":
            state.refusals.append({"reason": "project-root-not-directory", **detail})
            continue
        if not _same(legacy.parent, home):
            state.refusals.append({"reason": "project-root-unsupported", **detail})
            continue
        if os.path.normcase(str(legacy)) in claimed:
            # The app footprint reads project state from repos/<name>, not apps/<app>.
            if new_kind == "directory" or (old_kind == "directory" and any(
                (legacy / marker).exists() for marker in _PROJECT_MARKERS
            )):
                state.refusals.append({"reason": "project-root-is-application-root", **detail})
            else:
                state.notes.append({"reason": "project-root-is-application-root", "project": name})
            continue
        if old_kind == "directory" and not any(
            (legacy / marker).exists() for marker in _PROJECT_MARKERS
        ):
            # An unrelated dot-directory must not receive rolled-back project state.
            reason = "project-root-ambiguous" if new_kind == "directory" else None
            if reason:
                state.refusals.append({"reason": reason, **detail})
            else:
                state.notes.append({"reason": "not-project-state", **detail})
            continue
        state.roots.append(StateRoot(
            name, "project", legacy, new, skip=SUITE_OWNED if _same(legacy, suite) else frozenset(),
        ))


def _check_destinations(home: Path, state: StateMap) -> None:
    """Refuse destinations whose path passes through a symlink or junction."""
    seen: set[str] = set()
    for path in [journal_root(home), *state.new_roots()]:
        link = first_indirect(home, path)
        if link is not None and os.path.normcase(str(link)) not in seen:
            seen.add(os.path.normcase(str(link)))
            state.refusals.append({"reason": "destination-indirect", "path": str(link)})


def build_map(home: Path) -> StateMap:
    """Every application and project state root and its app-footprint destination."""
    state = StateMap()
    suite = suite_root(home)
    apps = suite / "apps"
    claimed: set[str] = set()
    for app in APPLICATIONS:
        legacy = home / f".{app}"
        if app in SSH_CARRIERS:
            claimed.add(os.path.normcase(str(legacy)))
            state.protected.append({"app": app, "legacy": str(legacy), "exists": legacy.exists()})
            continue
        if app in SHARED_ROOTS:
            state.notes.append({"reason": "shared-root", "app": app, "with": SHARED_ROOTS[app]})
            continue
        kind = classify(legacy)
        if kind in ("indirect", "other"):
            reason = "legacy-root-indirect" if kind == "indirect" else "legacy-root-not-directory"
            state.refusals.append({"reason": reason, "app": app, "legacy": str(legacy)})
            continue
        claimed.add(os.path.normcase(str(legacy)))
        if app == "agent-worktrees":
            state.roots += [
                StateRoot(
                    app, "registry", legacy, suite / "registry",
                    only=WORKTREES_REGISTRY, skip=frozenset({SUITE_FOOTPRINT_RECEIPT}),
                ),
                StateRoot(app, "state", legacy, apps / app / "state", only=WORKTREES_STATE),
                StateRoot(app, "app", legacy, apps / app, skip=(
                    WORKTREES_REGISTRY | WORKTREES_STATE | WORKTREES_IN_PLACE | {"state"}
                )),
            ]
            state.notes.append({
                "reason": "in-place", "app": app, "files": sorted(WORKTREES_IN_PLACE),
            })
        elif app == "agent-dispatch":
            state.roots.append(
                StateRoot(app, "app", legacy, apps / app, skip=DISPATCH_DISPOSABLE_RUNTIMES)
            )
        elif app == "agent-index":
            state.roots.append(
                StateRoot(app, "app", legacy, apps / app, skip=INDEX_ENGINE_RUNTIME)
            )
        elif app == "worktree-manager":
            state.roots.append(
                StateRoot(
                    app, "app", legacy, apps / app,
                    skip=MANAGER_DAEMON_OWNED | MANAGER_DISPOSABLE_CACHES,
                )
            )
        else:
            state.roots.append(StateRoot(app, "app", legacy, apps / app))
    _project_roots(home, state, claimed)
    _check_destinations(home, state)
    return state


def walk(
    directory: Path, accept: Any, skipped: list[str] | None = None,
) -> Iterator[tuple[tuple[str, ...], Path]]:
    """Regular state files below ``directory`` whose relative path ``accept`` admits.

    Symlinks and junctions are never followed; they are added to ``skipped``.
    A directory that cannot be read raises rather than reading as empty.
    """
    kind = classify(directory)
    if kind == "indirect" and skipped is not None:
        skipped.append(str(directory))
    if kind != "directory":
        return
    stack: list[tuple[tuple[str, ...], Path]] = [((), directory)]
    while stack:
        prefix, current = stack.pop()
        try:
            with os.scandir(current) as listing:
                entries = sorted(listing, key=lambda entry: entry.name)
        except FileNotFoundError:
            continue
        for entry in entries:
            rel = (*prefix, entry.name)
            if excluded(entry.name) or not accept(rel):
                continue
            path = Path(entry.path)
            if indirect(path):
                if skipped is not None:
                    skipped.append(str(path))
                continue
            if entry.is_dir(follow_symlinks=False):
                stack.append((rel, path))
            elif entry.is_file(follow_symlinks=False):
                yield rel, path


def staged_apps(home: Path) -> list[dict[str, Any]]:
    apps = suite_root(home) / "apps"
    result: list[dict[str, Any]] = []
    if apps.is_dir():
        for entry in sorted(apps.iterdir()):
            current = entry / "current-version"
            if current.is_file():
                version = current.read_text(encoding="utf-8", errors="replace").strip()
                result.append({"app": entry.name, "currentVersion": version})
    return result


def supported_journal(journal: dict[str, Any]) -> bool:
    schema, version = journal.get("schema"), journal.get("version", 1)
    return type(version) is int and (schema, version) in (
        (JOURNAL_SCHEMA, 1), (RECONCILED_JOURNAL_SCHEMA, 2),
    )


def read_journals(home: Path) -> list[dict[str, Any]]:
    """Every journal, oldest first; an unreadable journal raises rather than vanishing.

    Names carry a second-resolution time, so order comes from each journal's
    ``sequence``; the name only breaks ties between journals that predate it.
    """
    root = journal_root(home)
    result: list[tuple[int, str, dict[str, Any]]] = []
    if classify(root) != "directory":
        return []
    for directory in root.iterdir():
        if classify(directory) != "directory":
            continue
        path = directory / "journal.json"
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        value = json.loads(text)
        if (
            not isinstance(value, dict)
            or not supported_journal(value)
            or value.get("migrationId") != directory.name
        ):
            raise ValueError(f"unrecognized footprint migration journal: {path}")
        sequence = value.get("sequence", 0)
        if not isinstance(sequence, int) or isinstance(sequence, bool):
            raise ValueError(f"unrecognized footprint migration journal: {path}")
        result.append((sequence, directory.name, value))
    return [value for _sequence, _name, value in sorted(result, key=lambda item: item[:2])]


def write_journal(home: Path, journal: dict[str, Any]) -> Path:
    path = migration_dir(home, str(journal["migrationId"])) / "journal.json"
    write_json_private(path, journal)
    return path


def new_journal(home: Path, direction: str, migration_id: str) -> dict[str, Any]:
    """A journal ordered after every earlier one; maintenance serializes migrations."""
    sequence = max((journal.get("sequence", 0) for journal in read_journals(home)), default=0)
    return {
        "schema": JOURNAL_SCHEMA, "version": 1, "migrationId": migration_id,
        "sequence": sequence + 1, "direction": direction, "state": "planned",
        "createdAt": utc_now(), "home": str(home), "entries": [],
    }


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _key(path: Path | str) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def forward_pairs(
    state: StateMap, skipped: list[str] | None = None,
) -> list[tuple[StateRoot, Path, Path]]:
    pairs = []
    for root in state.roots:
        for rel, source in walk(root.legacy, root.forward, skipped):
            pairs.append((root, source, root.new.joinpath(*rel)))
    return pairs


def _known(home: Path, state: StateMap) -> set[str]:
    """Paths an earlier journal owns: every source, and targets whose copy completed.

    A planned target is owned only once its copy finished, so a foreign file that
    later appears where a failed copy never wrote is not mistaken for migrated state.
    """
    from .footprint_reconciliation_records import owned_targets

    known: set[str] = set()
    for journal in read_journals(home):
        known.update(_key(path) for path in owned_targets(journal, state))
        migration_id = journal.get("migrationId")
        done = _completed(migration_dir(home, migration_id)) if isinstance(
            migration_id, str
        ) else set()
        for entry in journal.get("entries", []):
            if not isinstance(entry, dict):
                continue
            source, target = entry.get("source"), entry.get("target")
            if isinstance(source, str):
                known.add(_key(source))
            if isinstance(target, str) and ("sha256After" in entry or _key(target) in done):
                known.add(_key(target))
    return known


_PROGRESS = "progress.jsonl"


def _progress(folder: Path) -> list[dict[str, Any]]:
    """Copies the loop recorded as written; a torn final line is an unfinished record."""
    try:
        lines = (folder / _PROGRESS).read_text(encoding="utf-8").split("\n")
    except FileNotFoundError:
        return []
    records: list[dict[str, Any]] = []
    for number, line in enumerate(lines):
        if not line:
            continue
        try:
            value = json.loads(line)
        except ValueError:
            if number == len(lines) - 1:
                break
            raise ValueError(
                f"unreadable footprint migration progress: {folder / _PROGRESS}"
            ) from None
        if isinstance(value, dict) and isinstance(value.get("target"), str):
            records.append(value)
    return records


def _completed(folder: Path) -> set[str]:
    return {_key(record["target"]) for record in _progress(folder)}


def _rollback_writes(
    home: Path, applied: dict[str, Any], current_id: str,
) -> dict[str, set[str]]:
    """Content earlier rollbacks of ``applied`` wrote to legacy, by path.

    A failed rollback can leave a legacy file holding new-side content the soak
    has since reverted; a retry recognizes that as its own write, not a legacy edit.
    """
    writes: dict[str, set[str]] = {}
    for journal in read_journals(home):
        migration_id = journal.get("migrationId")
        if (
            journal.get("direction") != "new-to-legacy"
            or journal.get("revertsMigrationId") != applied.get("migrationId")
            or not isinstance(migration_id, str) or migration_id == current_id
        ):
            continue
        records = [entry for entry in journal.get("entries", []) if isinstance(entry, dict)]
        for record in records + _progress(migration_dir(home, migration_id)):
            target, digest = record.get("target"), record.get("sha256After")
            if isinstance(target, str) and isinstance(digest, str):
                writes.setdefault(_key(target), set()).add(digest)
    return writes


def _record_copied(folder: Path, index: int, entry: dict[str, Any]) -> None:
    """Durably record one finished copy before the journal is next rewritten."""
    line = json.dumps({
        "index": index, "target": entry["target"], "sha256After": entry.get("sha256After"),
    }) + "\n"
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
    descriptor = os.open(folder / _PROGRESS, flags, 0o600)
    try:
        os.write(descriptor, line.encode("utf-8"))
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _new_side(
    state: StateMap, skipped: list[str] | None = None,
) -> Iterator[tuple[StateRoot, tuple[str, ...], Path]]:
    for root in state.roots:
        for rel, path in walk(root.new, root.reverse, skipped):
            yield root, rel, path


def _admitted(state: StateMap, target: Path) -> bool:
    """Whether today's root-aware policy still maps a recorded new-side file.

    An apply journaled before a runtime marker was excluded may still name it;
    rollback must not copy the incoming process's marker back to legacy.
    """
    for root in sorted(state.roots, key=lambda item: len(str(item.new)), reverse=True):
        try:
            rel = target.relative_to(root.new).parts
        except ValueError:
            continue
        return bool(rel) and root.reverse(rel) and not any(excluded(part) for part in rel)
    return True


def foreign_state(home: Path, state: StateMap) -> list[str]:
    """New-side state files that no earlier journal of this migration accounts for."""
    known = _known(home, state)
    return sorted({str(path) for _root, _rel, path in _new_side(state) if _key(path) not in known})


def _refuse_indirect_targets(pairs: list[tuple[Path, Path]]) -> None:
    """Refuse before anything moves when a destination passes through a link."""
    links = sorted({
        str(link) for target_root, target in pairs
        if (link := first_indirect(target_root.parent, target)) is not None
    })
    if links:
        raise RuntimeError(f"destination passes through a symlink or junction: {links[:20]}")


def copy_forward(
    home: Path, state: StateMap, journal: dict[str, Any], tick: Callable[[], None] = lambda: None,
) -> dict[str, Any]:
    """Copy legacy state forward; earlier-cycle files legacy no longer has are quarantined.

    ``tick`` runs before each file, so the caller can keep its write fence up.
    """
    folder = migration_dir(home, str(journal["migrationId"]))
    skipped: list[str] = []
    pairs = forward_pairs(state, skipped)
    _refuse_indirect_targets([(root.new, target) for root, _source, target in pairs])
    targets = {_key(target) for _root, _source, target in pairs}
    existing = [path for _root, _rel, path in _new_side(state, skipped)]
    # Checked again here, after quiesce: a file that appeared at any new-side path
    # since preflight, a planned target included, is never overwritten or moved.
    known = _known(home, state)
    unknown = [str(path) for path in existing if _key(path) not in known]
    if unknown:
        raise RuntimeError(f"new side holds state no journal accounts for: {unknown[:20]}")
    stale = [path for path in existing if _key(path) not in targets]
    journal["entries"] = [
        {"app": root.app, "rootKind": root.kind, "source": str(source), "target": str(target),
         "sourceRoot": str(root.legacy), "targetRoot": str(root.new)}
        for root, source, target in pairs
    ]
    # Deleted on legacy since an earlier cycle; moving them keeps them out of the new side.
    journal["quarantined"] = [
        {"path": str(path), "movedTo": str(folder / "quarantine" / str(index) / path.name)}
        for index, path in enumerate(stale)
    ]
    journal["skippedIndirect"] = sorted(set(skipped))
    journal["state"] = "copying"
    write_journal(home, journal)
    for record, path in zip(journal["quarantined"], stale):
        record.update(move_aside(path, Path(record["movedTo"])))
        # A database's uncheckpointed log moves with it; left behind, it would be
        # replayed into whatever later lands at this path.
        for suffix in SQLITE_SIDECARS:
            sidecar = path.with_name(path.name + suffix)
            if sidecar.is_file():
                record.setdefault("sidecars", []).append(
                    move_aside(sidecar, Path(record["movedTo"]).parent / sidecar.name)
                )
    for index, (entry, (root, source, target)) in enumerate(zip(journal["entries"], pairs)):
        tick()
        entry.update(copy_file(
            source, target, source_root=root.legacy, target_root=root.new,
            aside=folder / "displaced" / str(index),
        ))
        _record_copied(folder, index, entry)
    prior = [item for item in read_journals(home) if item.get("migrationId") != journal.get("migrationId")]
    ensure_suite_footprint_receipt(
        home, suite_root(home), folder, journal,
        persist=lambda: write_journal(home, journal),
        prior_journals=prior, folder_for=lambda mid: migration_dir(home, mid),
    )
    journal["state"] = "copied"
    write_journal(home, journal)
    return journal


def restore_receipt_for(
    home: Path, source_journal: dict[str, Any], target_journal: dict[str, Any],
) -> None:
    """Best-effort receipt cleanup using current validated suite and journal paths."""
    mid = source_journal.get("migrationId")
    if isinstance(mid, str) and mid:
        safe_restore_suite_footprint_receipt(
            home, suite_root(home), migration_dir(home, mid), source_journal, target_journal,
            folder_for=lambda oid: migration_dir(home, oid),
        )


def latest_applied(home: Path) -> dict[str, Any] | None:
    return _latest_applied(read_journals(home))


def _latest_applied(journals: list[dict[str, Any]]) -> dict[str, Any] | None:
    reverted = {
        journal.get("revertsMigrationId") for journal in journals
        if journal.get("direction") == "new-to-legacy" and journal.get("state") == "rolled-back"
    }
    applied = [
        journal for journal in journals
        if journal.get("direction") == "legacy-to-new"
        and journal.get("state") in ("copied", "switched", "applied")
        and journal.get("migrationId") not in reverted
    ]
    return applied[-1] if applied else None


def _owed_journals(home: Path, *, forward: bool, current: str) -> list[dict[str, Any]]:
    journals = [journal for journal in read_journals(home) if journal.get("migrationId") != current]
    applied = _latest_applied(journals)
    if applied is None:
        return []
    if forward:
        return [
            journal for journal in journals
            if journal.get("direction") == "new-to-legacy"
            and journal.get("revertsMigrationId") == applied.get("migrationId")
            and journal.get("state") != "rolled-back"
        ]
    return [applied]


def owed_starts(home: Path, *, forward: bool, current: str) -> list[str]:
    """Services an earlier kept failure left down, which the next switch owes a start.

    A kept apply names them in the applied journal (``restart``), which a rollback
    reads; a kept rollback names them in its own journal, which reverts that applied
    migration without rolling it back, and which the next apply reads.
    """
    owed = [
        app for journal in _owed_journals(home, forward=forward, current=current)
        for app in journal.get("restart", ())
    ]
    return sorted({app for app in owed if isinstance(app, str)})


def owed_start_options(home: Path, *, forward: bool, current: str) -> dict[str, tuple[str, ...]]:
    """Persisted per-service lifecycle options (e.g. vault ``--configuration-root``)."""
    result: dict[str, tuple[str, ...]] = {}
    for journal in _owed_journals(home, forward=forward, current=current):
        raw = journal.get("restartOptions")
        if not isinstance(raw, dict):
            continue
        for app, opts in raw.items():
            if isinstance(app, str) and isinstance(opts, list) and all(
                isinstance(item, str) for item in opts
            ):
                result[app] = tuple(opts)
    return result


def _root_of(entry: dict[str, Any], side: str) -> Path:
    value = entry.get(f"{side}Root")
    return Path(value) if isinstance(value, str) else Path(entry[side]).parent


def reconciled_digest(applied: dict[str, Any], legacy: Path, selected: Path) -> str | None:
    rows = applied.get("reconciled")
    row = rows.get(str(legacy)) if isinstance(rows, dict) else None
    if not isinstance(row, dict) or row.get("selected") != str(selected):
        return None
    digest = row.get("sha256")
    return digest if isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest) else None


def copy_back(
    home: Path, state: StateMap, applied: dict[str, Any], journal: dict[str, Any],
    tick: Callable[[], None] = lambda: None,
) -> dict[str, Any]:
    """Copy back new-side edits and new files; legacy was never modified by apply."""
    folder = migration_dir(home, str(journal["migrationId"]))
    recorded = {_key(entry["target"]) for entry in applied.get("entries", [])}
    earlier = _rollback_writes(home, applied, str(journal["migrationId"]))
    pairs: list[tuple[str, Path, Path, Path, Path, bool]] = []
    present: list[dict[str, Any]] = []
    deleted: list[str] = []
    skipped: list[str] = []
    conflicts: list[str] = []
    for entry in applied.get("entries", []):
        target, legacy = Path(entry["target"]), Path(entry["source"])
        if not _admitted(state, target):
            continue
        # A copied file, or a folder above it, that became a link during the
        # soak is reported like any other link and never followed.
        link = first_indirect(_root_of(entry, "target").parent, target)
        if link is not None:
            skipped.append(str(link))
            continue
        if not target.is_file():
            deleted.append(str(target))
            continue
        present.append(entry)
        reconciled = reconciled_digest(applied, legacy, target) if entry.get("kind") == "file" else None
        changed, mine = _changed(entry, reconciled), earlier.get(_key(legacy), set())
        current = sha256(legacy) if (reconciled or changed or mine) and legacy.is_file() else None
        # Legacy still holding a failed rollback's write is refreshed even when the
        # new side has since returned to its applied content.
        if changed or (reconciled is not None and current != reconciled) or (current is not None and current in mine):
            if (reconciled is not None and current == reconciled and sha256(target) == reconciled
                    and first_indirect(_root_of(entry, "source").parent, legacy) is None):
                continue
            # A legacy file changed since apply is kept in the journal, not overwritten.
            # A commit still in a legacy database's log leaves the main file's hash unchanged.
            moved = current is not None and (
                current != (reconciled or entry.get("sha256Before"))
                or (entry.get("kind") == "sqlite" and _pending_log(legacy))
            )
            if moved and reconciled is not None:
                conflicts.append(str(legacy))
            pairs.append((
                "changed", target, legacy, _root_of(entry, "target"), _root_of(entry, "source"),
                moved,
            ))
    linked = len(skipped)
    for root, rel, path in _new_side(state, skipped):
        if _key(path) not in recorded:
            legacy = root.legacy.joinpath(*rel)
            reconciled = reconciled_digest(applied, legacy, path)
            moved = True
            if (reconciled is not None and legacy.is_file()
                    and first_indirect(root.legacy.parent, legacy) is None):
                moved = sha256(legacy) != reconciled
                if not moved and sha256(path) == reconciled:
                    present.append({"source": str(legacy), "target": str(path),
                                    "sourceRoot": str(root.legacy), "targetRoot": str(root.new)})
                    continue
                if moved:
                    conflicts.append(str(legacy))
            pairs.append(("created", path, legacy, root.new, root.legacy, moved))
    _refuse_indirect_targets([(pair[4], pair[2]) for pair in pairs])
    journal["entries"] = [
        {"change": change, "source": str(source), "target": str(target),
         "sourceRoot": str(source_root), "targetRoot": str(target_root)}
        for change, source, target, source_root, target_root, _moved in pairs
    ]
    journal["revertsMigrationId"] = applied["migrationId"]
    # A file deleted on the new side is reported, never deleted from legacy.
    journal["deletedOnNew"] = deleted
    if conflicts:
        journal["lateWriteConflicts"] = sorted(conflicts)
    journal["skippedIndirect"] = sorted(set(skipped))
    journal["state"] = "copying"
    write_journal(home, journal)
    for index, (entry, pair) in enumerate(zip(journal["entries"], pairs)):
        _change, source, target, source_root, target_root, moved = pair
        tick()
        entry.update(copy_file(
            source, target, source_root=source_root, target_root=target_root,
            aside=folder / "displaced" / str(index), displace_target=moved,
        ))
        _record_copied(folder, index, entry)
    journal["narrowed"] = _narrow_legacy(present)
    journal["unchanged"] = len(applied.get("entries", [])) - len(deleted) - linked - sum(
        1 for pair in pairs if pair[0] == "changed"
    )
    journal["state"] = "copied"
    write_journal(home, journal)
    return journal


def _narrow_legacy(entries: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Carry access restrictions added during the soak back; legacy is never widened.

    Content comparison misses a chmod-only change to a file or a folder above it,
    so each surviving file and the folders down to it are reconciled. A legacy
    folder that several new folders mirror loses only access all of them lack.
    """
    pairs: dict[str, tuple[Path, dict[str, Path]]] = {}

    def pair(legacy: Path, new: Path) -> None:
        pairs.setdefault(_key(legacy), (legacy, {}))[1].setdefault(_key(new), new)

    for entry in entries:
        new_root, legacy_root = _root_of(entry, "target"), _root_of(entry, "source")
        target, legacy = Path(entry["target"]), Path(entry["source"])
        if not legacy.is_file() or first_indirect(legacy_root.parent, legacy) is not None:
            continue
        pair(legacy, target)
        new_dir, legacy_dir = new_root, legacy_root
        pair(legacy_dir, new_dir)
        for part in Path(os.path.relpath(target.parent, new_root)).parts:
            if part != os.curdir:
                new_dir, legacy_dir = new_dir / part, legacy_dir / part
                pair(legacy_dir, new_dir)
    changes = []
    for legacy, news in pairs.values():
        present = [new for new in news.values() if new.exists()]
        if legacy.exists() and (change := narrow_to(legacy, present)):
            changes.append(change)
    return changes


def verify(journal: dict[str, Any]) -> list[str]:
    """Targets whose current content no longer matches the journal."""
    return [entry["target"] for entry in journal.get("entries", []) if _changed(entry)]


def _changed(entry: dict[str, Any], baseline: str | None = None) -> bool:
    target = Path(entry["target"])
    if not target.is_file():
        return True
    # Committed pages still in a database log are changes the main file does not show.
    if entry.get("kind") == "sqlite" and _pending_log(target):
        return True
    return sha256(target) != (baseline if baseline is not None else entry.get("sha256After"))


def _pending_log(path: Path) -> bool:
    return any(
        log.is_file() and log.stat().st_size > 0
        for log in (path.with_name(path.name + "-wal"), path.with_name(path.name + "-journal"))
    )


def fingerprint(state: StateMap, *, new_side: bool) -> dict[str, str]:
    """Digest of every state file on one side, database logs included."""
    result: dict[str, str] = {}
    for root in state.roots:
        top, accept = (root.new, root.reverse) if new_side else (root.legacy, root.forward)
        for _rel, path in walk(top, accept, []):
            value = sha256(path)
            for suffix in ("-wal", "-journal"):
                log = path.with_name(path.name + suffix)
                if log.is_file() and log.stat().st_size > 0:
                    value += f"|{suffix}:{sha256(log)}"
            result[str(path)] = value
    return result


def changed_paths(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """Files added, removed or rewritten between two fingerprints."""
    return sorted(key for key in before.keys() | after.keys() if before.get(key) != after.get(key))


def summary(state: StateMap) -> dict[str, Any]:
    roots = []
    for root in state.roots:
        skipped: list[str] = []
        files = list(walk(root.legacy, root.forward, skipped))
        for _item in walk(root.new, root.reverse, skipped):
            pass
        roots.append({
            **root.report(), "files": len(files),
            "bytes": sum(path.stat().st_size for _rel, path in files),
            **({"indirect": sorted(set(skipped))} if skipped else {}),
        })
    return {"roots": roots, "protected": state.protected, "notes": state.notes}
