"""Discover and bind root-local launcher journals without a complete slot."""

from __future__ import annotations

import hashlib
import importlib
import os
from collections.abc import Callable, Collection
from pathlib import Path
from types import ModuleType
from typing import Any

from ._windows_paths import extended_path_key, same_extended_path

MANAGER_COMMANDS = ("worktree-manager", "worktree-manager-install")
_LAUNCHER_SUFFIXES = ("", ".cmd", ".ps1", ".sh")


def launcher_names(*, root_local: bool = False) -> tuple[str, ...]:
    commands = (*MANAGER_COMMANDS, "setup") if root_local else MANAGER_COMMANDS
    return tuple(command + suffix for command in commands for suffix in _LAUNCHER_SUFFIXES)


def local_pending_targets(root: Path, check_parents: Callable[[Path], None]) -> list[Path]:
    directory = root / "bin"
    check_parents(directory / "launcher")
    return [directory / name for name in launcher_names(root_local=True)
            if os.path.lexists(directory / f".{name}.manager-rollback.json")]


def check_local_journal_bindings(
    root: Path, seed: dict[Path, dict[str, Any]], all_records: dict[Path, dict[str, Any]], local: list[Path],
    binding: Callable[[dict[str, Any]], str | None],
) -> None:
    if local and len({record.get("generation") for record in all_records.values()
                      if isinstance(record.get("generation"), str)}) != 1:
        raise ValueError("Manager root-local and shared journals name different transactions")
    for path in local:
        record = all_records.get(path)
        if record is None or not same_extended_path(record.get("root"), root) or not isinstance(record.get("generation"), str):
            raise ValueError(f"Manager root-local journal has no attributable owner: {path}")
        peers = [other for other in seed.values() if same_extended_path(other.get("root"), root)
                 and other.get("generation") == record["generation"]]
        if not peers or "selectors" in record and any(
            "selectors" in other and (
                binding(other) != binding(record)
                or "cutover_route" in other and "cutover_route" in record
                and other["cutover_route"] != record["cutover_route"]
            )
            for other in peers
        ):
            raise ValueError(f"Manager root-local journal belongs to another transaction: {path}")


def pending_installation(
    requested: Path, targets: list[Path], supported: Collection[Path], publication: ModuleType, *,
    load_journal: Callable[[Path, ModuleType], tuple[Any, dict[str, Any]]],
    check_parents: Callable[[Path], None],
) -> tuple[Path, dict[Path, dict[str, Any]]]:
    records: dict[Path, dict[str, Any]] = {}
    roots: dict[str, Path] = {}
    supported_keys = {extended_path_key(item) for item in supported}
    requested_key = extended_path_key(requested)
    for path in targets:
        _, record = load_journal(path, publication)
        if not record:
            continue
        raw_root = record.get("root", str(requested))
        if not isinstance(raw_root, str) or not raw_root or "\x00" in raw_root:
            raise ValueError("Manager launcher journal names an unsupported installation root")
        root = Path(raw_root)
        root_key = extended_path_key(root)
        if root_key not in supported_keys:
            raise ValueError("Manager launcher journal names an unsupported installation root")
        check_parents(root / "current-version")
        if extended_path_key(root.resolve(strict=True)) != root_key or not root.is_dir():
            raise ValueError("Manager launcher journal installation is indirect")
        roots.setdefault(root_key, requested if root_key == requested_key else root)
        records[path] = record
    if len(roots) > 1:
        raise ValueError("Shared Manager launchers have conflicting rollback owners")
    return next(iter(roots.values()), requested), records


def restore_committed_frontdoor_proof(
    root: Path, targets: list[Path], records: dict[Path, dict[str, Any]], runtime: ModuleType, publication: ModuleType,
) -> None:
    """Rebuild lost ownership before the launcher journals are retired."""
    from .self_install_recovery import _verified_recovery_slot
    from .self_install_selector_recovery import SelectorsNotCommitted, selector_disposition

    generation = runtime.current_version(root, _tolerate_slot_error=True)
    if not generation or runtime.read_last_known_good(root) != generation:
        return
    shared = {
        path: records[path] for path in targets if path in records
        and records[path].get("generation") == generation and "replacement" in records[path]
    }
    if not shared:
        return
    ownership = importlib.import_module("runtime_uninstall")
    try:
        _, prior = ownership._read_frontdoor_proof(root, publication)
    except (OSError, ValueError):
        prior = {}
    if prior.get("generation") == generation and all(
        prior["frontdoors"].get(path.name) == record["replacement"]
        and publication.state_path(path) == publication.PhysicalState.parse(record["replacement"])
        for path, record in shared.items()
    ):
        return

    def committed(path: Path, record: dict[str, Any]) -> bool:
        try:
            selector_disposition(
                path, root, record, publication, unpublished=False,
                resume_cutover=lambda *_: False, commit_only=True,
            )
        except SelectorsNotCommitted:
            return False
        return True

    observed = [committed(path, record) for path, record in shared.items()]
    if not any(observed):
        return
    if not all(observed):
        raise ValueError("Manager launcher journals disagree on selector commit")
    slot = _verified_recovery_slot(runtime, root, generation)
    created = {path: publication.PhysicalState.parse(record["replacement"]) for path, record in shared.items()}
    expected_names = ownership._shared_frontdoor_names(slot)
    if prior.get("generation") == generation:
        for path in targets:
            if path not in created and path.name in expected_names and path.name in prior["frontdoors"]:
                created[path] = publication.PhysicalState.parse(prior["frontdoors"][path.name])
    if {path.name for path in created} != expected_names:
        raise ValueError("Committed Manager launcher journals do not prove the complete ownership set")
    previous = prior.get("generation")
    if isinstance(previous, str):
        digest = hashlib.sha256((previous + "\n").encode()).hexdigest()
        if any((record["selectors"].get("current-version") or {}).get("digest") != digest for record in shared.values()):
            previous = None
    ownership.record_frontdoor_publication(root, generation, created, previous=previous)
    _, proof = ownership._read_frontdoor_proof(root, publication)
    if proof.get("generation") != generation or {
        name: publication.PhysicalState.parse(state) for name, state in proof["frontdoors"].items()
    } != {path.name: state for path, state in created.items()}:
        raise ValueError("Committed Manager launcher ownership was not recorded; journals retained")
