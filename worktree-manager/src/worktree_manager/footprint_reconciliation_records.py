"""Bounded file-pair evidence for post-migration Worktrees reconciliation."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import footprint_convergence as convergence
from . import footprint_migration_copy as copying
from . import footprint_migration_state as states
from . import promoted_footprint as promoted

_TRACKING = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}\.yaml")
_ATTEMPT = re.compile(r"[a-f0-9]{32}")
_OPERATION = re.compile(r"[a-f0-9]{32}(?:\.(?:execution|native))?\.json")
_MAX_DIRECTORY_ENTRIES = 512


@dataclass(frozen=True)
class Pair:
    legacy: Path
    selected: Path
    legacy_baseline: str | None
    selected_baseline: str | None


@dataclass(frozen=True)
class File:
    data: bytes
    digest: str
    identity: tuple[int, int, int, int]
    mode: int

    def evidence(self) -> dict[str, Any]:
        return {"sha256": self.digest, "identity": list(self.identity), "mode": self.mode}


def read(path: Path) -> File | None:
    promoted._ordinary(path)
    try:
        previous = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(previous.st_mode) or previous.st_nlink != 1:
        raise ValueError(f"unproved file ownership: {path}")
    raw = convergence._read_file(path, convergence._LATE_FILE_BYTES)
    current = path.lstat()
    if (raw is None or not os.path.samestat(previous, current)
            or previous.st_ctime_ns != current.st_ctime_ns):
        raise ValueError(f"file changed while reading: {path}")
    return File(
        raw, hashlib.sha256(raw).hexdigest(),
        (previous.st_dev, previous.st_ino, previous.st_mtime_ns, previous.st_ctime_ns),
        stat.S_IMODE(previous.st_mode),
    )


def pair_state(pair: Pair, legacy: File | None, selected: File | None) -> str:
    if pair.legacy_baseline is None:
        if legacy is None:
            return "absent"
        if selected is None:
            return "legacy-created"
        return "converged" if selected.digest == legacy.digest else "creation-conflict"
    if legacy is None:
        return "legacy-deleted"
    if legacy.digest == pair.legacy_baseline:
        return "legacy-unchanged"
    if selected is None:
        return "selected-deleted"
    if selected.digest == legacy.digest:
        return "converged"
    return "legacy-only" if selected.digest == pair.selected_baseline else "both-changed"


def _children(base: Path, folder: Path) -> list[str]:
    if copying.first_indirect(base, folder) is not None:
        raise ValueError(f"indirect reconciliation directory: {folder}")
    try:
        with os.scandir(folder) as iterator:
            names: list[str] = []
            for entry in iterator:
                if len(names) >= _MAX_DIRECTORY_ENTRIES:
                    raise ValueError(f"reconciliation directory exceeds its scan budget: {folder}")
                names.append(entry.name)
    except FileNotFoundError:
        return []
    return sorted(names)


def _discover(home: Path, root: Path) -> list[Path]:
    found = []
    for sub in (Path("worktrees"), Path("launch-attempts"), Path("worktrees", "launch-attempts")):
        for name in _children(home, root / sub):
            if sub == Path("worktrees") and _TRACKING.fullmatch(name):
                found.append(sub / name)
            elif sub.name == "launch-attempts" and _ATTEMPT.fullmatch(name):
                found.extend(
                    sub / name / leaf for leaf in _children(home, root / sub / name)
                    if _OPERATION.fullmatch(leaf)
                )
            if len(found) > convergence._LATE_PAIR_LIMIT:
                raise ValueError("late write inventory exceeds its pair budget")
    return found


def _admitted_new_path(relative: Path) -> bool:
    parts = relative.parts
    if len(parts) == 2 and parts[0] == "worktrees":
        return _TRACKING.fullmatch(parts[1]) is not None
    if len(parts) == 4 and parts[0] == "worktrees":
        parts = parts[1:]
    return (
        len(parts) == 3 and parts[0] == "launch-attempts"
        and _ATTEMPT.fullmatch(parts[1]) is not None and _OPERATION.fullmatch(parts[2]) is not None
    )


def owned_targets(journal: dict[str, Any], state: states.StateMap) -> Iterator[Path]:
    """Keep verified reconciled creations owned even when rollback had no copy to make."""
    baseline = journal.get("reconciled")
    if journal.get("schema") != states.RECONCILED_JOURNAL_SCHEMA or not isinstance(baseline, dict):
        return
    for source, record in baseline.items():
        target = record.get("selected") if isinstance(record, dict) else None
        if not isinstance(source, str) or not isinstance(target, str):
            continue
        legacy, selected = Path(source), Path(target)
        if legacy.is_absolute() and selected.is_absolute() and states.reconciled_digest(journal, legacy, selected):
            for root in state.roots:
                if legacy.is_relative_to(root.legacy):
                    relative = legacy.relative_to(root.legacy)
                    if selected == root.new / relative and _admitted_new_path(relative) and root.reverse(relative.parts):
                        yield selected
                        break


def pairs(
    home: Path, journal: dict[str, Any], roots: list[Any], *, interrupted: list[Any] | None = None,
) -> tuple[list[Pair], list[str]]:
    projects = convergence._late_projects(roots)
    suite = states.suite_root(home)
    app_pair = (str(home / ".agent-worktrees"), str(suite / "apps" / "agent-worktrees"))
    has_app = any(
        isinstance(root, dict) and root.get("kind") == "app" and root.get("app") == "agent-worktrees"
        and (root.get("legacy"), root.get("new")) == app_pair
        for root in roots
    )
    known: dict[Path, Pair | None] = {}
    created: dict[Path, Pair] = {}
    unsupported: list[str] = []
    for entry in journal["entries"]:
        if not isinstance(entry, dict):
            raise ValueError("migration journal contains an invalid entry")
        # A recorded but unsupported file must not later qualify as a new record.
        original = entry.get("source")
        if not isinstance(original, str):
            raise ValueError("migration journal is missing a source path")
        path = Path(original)
        if (matched := convergence._late_record_paths(home, entry, projects)) is None:
            if entry.get("kind") == "sqlite":
                unsupported.append("sqlite-report-only")
            known.setdefault(path, None)
            continue
        if entry.get("rootKind") != "project" and not has_app:
            raise ValueError("migration journal Worktrees root is not in the selected map")
        legacy, selected = matched
        before, after = entry.get("sha256Before"), entry.get("sha256After")
        if (
            legacy in known or not isinstance(before, str) or not convergence._DIGEST.fullmatch(before)
            or not isinstance(after, str) or not convergence._DIGEST.fullmatch(after)
        ):
            raise ValueError("migration journal has ambiguous or missing baseline evidence")
        reconciled = states.reconciled_digest(journal, legacy, selected)
        known[legacy] = Pair(legacy, selected, reconciled or before, reconciled or after)
    supported = [("agent-worktrees", Path(app_pair[0]), Path(app_pair[1]), "app")] if has_app else []
    supported.extend((name, Path(old), Path(new), "project") for name, old, new in sorted(projects))
    additions: list[tuple[Path, Path]] = []
    baseline = journal.get("reconciled", {})
    if not isinstance(baseline, dict):
        raise ValueError("invalid reconciliation index")
    for legacy_name, item in [*baseline.items(), *(
        (row.get("legacy"), row) if isinstance(row, dict) else (None, None)
        for row in interrupted or []
    )]:
        if not isinstance(legacy_name, str) or not isinstance(item, dict) or not isinstance(item.get("selected"), str):
            raise ValueError("invalid durable reconciliation path")
        legacy_path, selected_path = Path(legacy_name), Path(item["selected"])
        if legacy_path in known:
            original_pair = known[legacy_path]
            if original_pair is None or original_pair.selected != selected_path:
                raise ValueError("durable reconciliation path does not match the journal")
        else:
            additions.append((legacy_path, selected_path))
    accounted: set[Path] = set()
    for name, old_root, new_root, kind in supported:
        # Validate root ownership before listing anything.
        relative = Path("worktrees", "probe.yaml")
        template = {"app": name, "rootKind": kind, "kind": "file",
                    "sourceRoot": str(old_root), "targetRoot": str(new_root)}
        if convergence._late_record_paths(
            home, {**template, "source": str(old_root / relative), "target": str(new_root / relative)}, projects,
        ) is None:
            raise ValueError("invalid selected reconciliation root")
        for relative in _discover(home, old_root):
            legacy, selected = old_root / relative, new_root / relative
            if legacy not in known:
                if legacy in created:
                    raise ValueError("selected roots overlap a new reconciliation record")
                reconciled = states.reconciled_digest(journal, legacy, selected)
                created[legacy] = Pair(legacy, selected, reconciled, reconciled)
        for legacy, selected in additions:
            if (not legacy.is_relative_to(old_root) or selected != new_root / legacy.relative_to(old_root)
                    or not _admitted_new_path(legacy.relative_to(old_root))):
                continue
            reconciled = states.reconciled_digest(journal, legacy, selected)
            existing = created.setdefault(legacy, Pair(legacy, selected, reconciled, reconciled))
            if existing.selected != selected:
                raise ValueError("durable reconciliation roots overlap")
            accounted.add(legacy)
    if any(legacy not in accounted for legacy, _ in additions):
        raise ValueError("durable reconciliation path is outside the selected map")
    candidates = [pair for pair in known.values() if pair is not None] + list(created.values())
    if len(candidates) > convergence._LATE_PAIR_LIMIT:
        raise ValueError("late write inventory exceeds its pair budget")
    if len({pair.selected for pair in candidates}) != len(candidates):
        raise ValueError("selected reconciliation paths overlap")
    return sorted(candidates, key=lambda pair: pair.legacy), sorted(set(unsupported))
