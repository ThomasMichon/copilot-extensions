"""State map, copy and journal for the legacy-to-app-footprint migration.

Legacy per-application roots (``~/.<app>``) map to ``~/.copilot-extensions/apps/<app>``
with the same relative layout. agent-worktrees splits: its coupled registry goes
to ``<suite>/registry``, its projection database to ``apps/agent-worktrees/state``,
and each registered project's legacy state root to ``<suite>/repos/<project>``.
Version slots, installer infrastructure, caches, logs and run/lock files are
never state. Legacy files are only read; rollback copies back by journal.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SUITE_NAME = ".copilot-extensions"
JOURNAL_SCHEMA = "copilot-extensions.footprint-migration-journal"
SQLITE_HEADER = b"SQLite format 3\0"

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
    "apps", "registry", "repos", "footprint-migration", "maintenance", "maintenance.json",
    "install-footprint", "update", "update-driver", "installer-diagnostics", "bin", "logs",
})
WORKTREES_REGISTRY = frozenset({
    "config.yaml", "projects.yaml", "repos.yaml", "forks.yaml", "allow-edits.json",
    "repo-freshness.json", "guarded-anchors", "pr-remediation",
})
WORKTREES_STATE = frozenset({"worktrees-current.sqlite3"})
# Read in place by both footprints, so it is neither copied nor switched.
WORKTREES_IN_PLACE = frozenset({"accounts.yaml"})
# The Manager daemon's own runtime files; the incoming daemon writes its own.
MANAGER_DAEMON_OWNED = frozenset({
    "mux-mapping.json", "mux-daemon-routing", "picker-sessions", "update-check.json",
})

_EXCLUDED_NAMES = frozenset({
    "versions", "current-version", "last-known-good", "bin", "scripts", "psmux", "staging",
    "bootstrap-acquisition", "logs", "log", "run", "tmp", "temp", ".venv", "venv",
    "__pycache__", "binstub-receipts", "deploy-manifest.json", "runtime-references.json",
    ".construction-leases", ".install-stage", ".installer-inputs", ".publication-leases",
    ".reference-transaction-leases", ".retention-leases", ".session-context",
})
_EXCLUDED_SUFFIXES = (
    ".log", ".lock", ".pid", ".token", ".tmp", ".bak", "-wal", "-shm", "-journal",
    "-locks", "-routing", "-leases", ".d",
)
_PROJECT = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}")
_PROJECT_MARKERS = ("config.yaml", "worktrees", "reserved-worktree-ids")
_RESERVED = re.compile(r"(?i)^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.|$)")


def suite_root(home: Path) -> Path:
    return home / SUITE_NAME


def journal_root(home: Path) -> Path:
    return suite_root(home) / "footprint-migration"


def excluded(name: str) -> bool:
    """Whether one path component is runtime, installer or cache data, never state."""
    folded = name.casefold()
    return (
        folded in _EXCLUDED_NAMES or "cache" in folded or ".bak" in folded
        or folded.startswith("mux-daemon")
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

    def forward(self, rel: tuple[str, ...]) -> bool:
        top = rel[0].casefold()
        return (self.only is None or top in _fold(self.only)) and top not in _fold(self.skip)

    def reverse(self, rel: tuple[str, ...]) -> bool:
        return rel[0].casefold() not in _fold(self.skip)

    def report(self) -> dict[str, Any]:
        return {
            "app": self.app, "kind": self.kind, "legacy": str(self.legacy), "new": str(self.new),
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


def _unique(paths: Any) -> list[Path]:
    seen: dict[str, Path] = {}
    for path in paths:
        seen.setdefault(os.path.normcase(str(path)), path)
    return list(seen.values())


def _indirect(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _is_dir(path: Path) -> bool:
    return path.is_dir() and not _indirect(path)


def _read_yaml(path: Path) -> dict[str, Any]:
    import yaml

    try:
        value = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    return value if isinstance(value, dict) else {}


def _project_roots(home: Path, state: StateMap, claimed: set[str]) -> None:
    registry = home / ".agent-worktrees"
    projects = _read_yaml(registry / "projects.yaml").get("projects") or {}
    repos = _read_yaml(registry / "repos.yaml").get("repos") or {}
    names: dict[str, Path] = {}
    if isinstance(projects, dict):
        for name, entry in projects.items():
            configured = entry.get("config_dir") if isinstance(entry, dict) else None
            names[str(name)] = (
                Path(os.path.expanduser(configured)) if isinstance(configured, str)
                else home / f".{name}"
            )
    if isinstance(repos, dict):
        for name, entry in repos.items():
            if isinstance(entry, dict) and entry.get("class") in ("worktree", "knowledge"):
                names.setdefault(str(name), home / f".{name}")
    suite = suite_root(home)
    for name, legacy in sorted(names.items()):
        if not _PROJECT.fullmatch(name) or name.endswith(".") or _RESERVED.match(name):
            state.refusals.append({"reason": "project-name-invalid", "project": name})
            continue
        if not _is_dir(legacy):
            continue
        if os.path.normcase(str(legacy.parent)) != os.path.normcase(str(home)):
            state.refusals.append({
                "reason": "project-root-unsupported", "project": name, "legacy": str(legacy),
            })
            continue
        if os.path.normcase(str(legacy)) in claimed:
            state.notes.append({"reason": "project-root-is-application-root", "project": name})
            continue
        if not any((legacy / marker).exists() for marker in _PROJECT_MARKERS):
            state.notes.append({
                "reason": "not-project-state", "project": name, "legacy": str(legacy),
            })
            continue
        is_suite = os.path.normcase(str(legacy)) == os.path.normcase(str(suite))
        state.roots.append(StateRoot(
            name, "project", legacy, suite / "repos" / name,
            skip=SUITE_OWNED if is_suite else frozenset(),
        ))


def build_map(home: Path) -> StateMap:
    """Every existing legacy state root and its app-footprint destination."""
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
        if not legacy.exists():
            continue
        if not _is_dir(legacy):
            state.refusals.append({
                "reason": "legacy-root-indirect", "app": app, "legacy": str(legacy),
            })
            continue
        claimed.add(os.path.normcase(str(legacy)))
        if app == "agent-worktrees":
            state.roots += [
                StateRoot(app, "registry", legacy, suite / "registry", only=WORKTREES_REGISTRY),
                StateRoot(app, "state", legacy, apps / app / "state", only=WORKTREES_STATE),
                StateRoot(app, "app", legacy, apps / app, skip=(
                    WORKTREES_REGISTRY | WORKTREES_STATE | WORKTREES_IN_PLACE | {"state"}
                )),
            ]
            state.notes.append({
                "reason": "in-place", "app": app, "files": sorted(WORKTREES_IN_PLACE),
            })
        elif app == "worktree-manager":
            state.roots.append(
                StateRoot(app, "app", legacy, apps / app, skip=MANAGER_DAEMON_OWNED)
            )
        else:
            state.roots.append(StateRoot(app, "app", legacy, apps / app))
    _project_roots(home, state, claimed)
    return state


def walk(directory: Path, accept: Any) -> Iterator[tuple[tuple[str, ...], Path]]:
    """Regular state files below ``directory`` whose relative path ``accept`` admits."""
    if not _is_dir(directory):
        return
    stack: list[tuple[tuple[str, ...], Path]] = [((), directory)]
    while stack:
        prefix, current = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda entry: entry.name)
        except OSError:
            continue
        for entry in entries:
            rel = (*prefix, entry.name)
            if excluded(entry.name) or not accept(rel):
                continue
            path = Path(entry.path)
            if _indirect(path):
                continue
            if entry.is_dir(follow_symlinks=False):
                stack.append((rel, path))
            elif entry.is_file(follow_symlinks=False):
                yield rel, path


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def kind_of(path: Path) -> str:
    with path.open("rb") as stream:
        return "sqlite" if stream.read(len(SQLITE_HEADER)) == SQLITE_HEADER else "file"


def _staged(target: Path) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    return target.with_name(f".{target.name}.{os.getpid()}.migrating")


def copy_file(source: Path, target: Path) -> dict[str, Any]:
    """Copy one state file, SQLite through the online backup API; return hashes."""
    kind = kind_of(source)
    before = sha256(source)
    staged = _staged(target)
    staged.unlink(missing_ok=True)
    try:
        if kind == "sqlite":
            reader = sqlite3.connect(source.absolute().as_uri() + "?mode=ro", uri=True)
            try:
                writer = sqlite3.connect(staged)
                try:
                    reader.backup(writer)
                finally:
                    writer.close()
            finally:
                reader.close()
        else:
            with source.open("rb") as stream, staged.open("wb") as output:
                for block in iter(lambda: stream.read(1 << 20), b""):
                    output.write(block)
                output.flush()
                os.fsync(output.fileno())
        if sha256(source) != before:
            raise RuntimeError(f"state changed while it was copied: {source}")
        os.replace(staged, target)
    finally:
        staged.unlink(missing_ok=True)
    return {"kind": kind, "sha256Before": before, "sha256After": sha256(target)}


def read_journals(home: Path) -> list[dict[str, Any]]:
    root = journal_root(home)
    result: list[dict[str, Any]] = []
    if not _is_dir(root):
        return result
    for directory in sorted(root.iterdir()):
        path = directory / "journal.json"
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(value, dict) and value.get("schema") == JOURNAL_SCHEMA:
            result.append(value)
    return result


def write_journal(home: Path, journal: dict[str, Any]) -> Path:
    path: Path = journal_root(home) / str(journal["migrationId"]) / "journal.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f"journal.json.{os.getpid()}.tmp")
    staged.write_text(json.dumps(journal, indent=2) + "\n", encoding="utf-8", newline="\n")
    os.replace(staged, path)
    return path


def new_journal(home: Path, direction: str, migration_id: str) -> dict[str, Any]:
    return {
        "schema": JOURNAL_SCHEMA, "version": 1, "migrationId": migration_id,
        "direction": direction, "state": "planned",
        "createdAt": utc_now(), "home": str(home), "entries": [],
    }


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _key(path: Path | str) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def forward_pairs(state: StateMap) -> list[tuple[StateRoot, Path, Path]]:
    pairs = []
    for root in state.roots:
        for rel, source in walk(root.legacy, root.forward):
            pairs.append((root, source, root.new.joinpath(*rel)))
    return pairs


def foreign_state(home: Path, state: StateMap) -> list[str]:
    """New-side state files that no earlier journal of this migration accounts for."""
    known = {
        _key(entry[side]) for journal in read_journals(home)
        for entry in journal.get("entries", []) for side in ("source", "target")
        if isinstance(entry, dict) and isinstance(entry.get(side), str)
    }
    foreign = []
    for root in state.roots:
        for _rel, path in walk(root.new, root.reverse):
            if _key(path) not in known:
                foreign.append(str(path))
    return sorted(set(foreign))


def _new_side(state: StateMap) -> Iterator[tuple[StateRoot, tuple[str, ...], Path]]:
    for root in state.roots:
        for rel, path in walk(root.new, root.reverse):
            yield root, rel, path


def copy_forward(home: Path, state: StateMap, journal: dict[str, Any]) -> dict[str, Any]:
    pairs = forward_pairs(state)
    journal["entries"] = [
        {"app": root.app, "rootKind": root.kind, "source": str(source), "target": str(target)}
        for root, source, target in pairs
    ]
    targets = {_key(target) for _root, _source, target in pairs}
    # Earlier-cycle files this copy does not overwrite; rollback must not resurrect them.
    journal["preexisting"] = {
        str(path): sha256(path) for _root, _rel, path in _new_side(state)
        if _key(path) not in targets
    }
    journal["state"] = "copying"
    write_journal(home, journal)
    for entry, (_root, source, target) in zip(journal["entries"], pairs):
        entry.update(copy_file(source, target))
    journal["state"] = "copied"
    write_journal(home, journal)
    return journal


def latest_applied(home: Path) -> dict[str, Any] | None:
    journals = read_journals(home)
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


def copy_back(
    home: Path, state: StateMap, applied: dict[str, Any], journal: dict[str, Any],
) -> dict[str, Any]:
    """Copy back new-side edits and new files; legacy was never modified by apply."""
    recorded = {_key(entry["target"]) for entry in applied.get("entries", [])}
    preexisting = {
        _key(path): digest for path, digest in (applied.get("preexisting") or {}).items()
    }
    pairs: list[tuple[str, Path, Path]] = []
    deleted: list[str] = []
    for entry in applied.get("entries", []):
        target = Path(entry["target"])
        if not target.is_file():
            deleted.append(str(target))
        elif _changed(entry):
            pairs.append(("changed", target, Path(entry["source"])))
    for root, rel, path in _new_side(state):
        key = _key(path)
        if key in recorded or preexisting.get(key) == sha256(path):
            continue
        pairs.append(("created", path, root.legacy.joinpath(*rel)))
    journal["entries"] = [
        {"change": change, "source": str(source), "target": str(target)}
        for change, source, target in pairs
    ]
    journal["revertsMigrationId"] = applied["migrationId"]
    # A file deleted on the new side is reported, never deleted from legacy.
    journal["deletedOnNew"] = deleted
    journal["state"] = "copying"
    write_journal(home, journal)
    for entry, (_change, source, target) in zip(journal["entries"], pairs):
        entry.update(copy_file(source, target))
    journal["unchanged"] = len(applied.get("entries", [])) - len(deleted) - sum(
        1 for change, _source, _target in pairs if change == "changed"
    )
    journal["state"] = "copied"
    write_journal(home, journal)
    return journal


def verify(journal: dict[str, Any]) -> list[str]:
    """Targets whose current content no longer matches the journal."""
    return [entry["target"] for entry in journal.get("entries", []) if _changed(entry)]


def _changed(entry: dict[str, Any]) -> bool:
    target = Path(entry["target"])
    if not target.is_file():
        return True
    if entry.get("kind") == "sqlite":
        wal = target.with_name(target.name + "-wal")
        # Committed pages still in a write-ahead log are changes the main file does not show.
        if wal.is_file() and wal.stat().st_size > 0:
            return True
    return sha256(target) != entry.get("sha256After")


def summary(state: StateMap) -> dict[str, Any]:
    roots = []
    for root in state.roots:
        files = list(walk(root.legacy, root.forward))
        roots.append({
            **root.report(), "files": len(files),
            "bytes": sum(path.stat().st_size for _rel, path in files),
        })
    return {"roots": roots, "protected": state.protected, "notes": state.notes}
