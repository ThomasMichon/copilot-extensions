"""Bounded collection over the owning store's instance and cursor operations."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import AbstractContextManager
import math
import os
from pathlib import Path
import re
from typing import TYPE_CHECKING, Literal, Protocol, TypedDict

from .daemon_instances import DaemonInstanceReceipt, InstanceCleanupResult

if TYPE_CHECKING:
    from ._daemon_instance_store import _CustodyLock


class _Store(Protocol):
    @property
    def _ID(self) -> re.Pattern[str]: ...
    @property
    def _cursor_guard(self) -> _CustodyLock: ...
    def _monotonic_clock(self) -> float: ...
    def _wall_clock(self) -> float: ...
    def registry_root(self) -> Path: ...
    def _root(self, path: Path) -> Path: ...
    def _runtime_scope_key(self, runtime_root: str | os.PathLike[str]) -> bytes: ...
    def _inventory_exists(self, root: Path) -> bool: ...
    def _inventory_paths(self, root: Path) -> Iterator[Path]: ...
    def _read_cursor(self, root: Path, runtime_root: str | os.PathLike[str] | None) -> str: ...
    def _write_cursor(
        self, root: Path, key: str, runtime_root: str | os.PathLike[str] | None, *,
        deadline: float | None = None,
    ) -> None: ...
    def _file_lock(
        self, path: Path, *, guard: _CustodyLock, nonblocking: bool,
    ) -> AbstractContextManager[None]: ...
    def _read(self, path: Path) -> dict[str, str]: ...
    def _write(
        self, path: Path, record: dict[str, str], *, deadline: float | None = None,
    ) -> None: ...
    def _plain(self, path: Path) -> os.stat_result: ...
    def identity_state(self, pid: int, birth: str) -> str: ...
    def _remaining(self, deadline: float | None) -> float | None: ...
    def _expire(self, record: dict[str, str], now: float) -> bool: ...
    def cleanup(
        self, receipt: DaemonInstanceReceipt, *, stop_timeout: float, terminate: bool,
        runtime_root: str | os.PathLike[str] | None, _caller_pid: int | None = None,
        _collection: bool = False, deadline: float | None = None,
    ) -> InstanceCleanupResult: ...


class _CleanupOptions(TypedDict, total=False):
    stop_timeout: float
    terminate: bool
    runtime_root: str | os.PathLike[str] | None
    _caller_pid: int
    _collection: bool
    deadline: float


def reconcile(
    store: _Store, root: str | os.PathLike[str] | None, limit: int, max_seconds: float = 5, *,
    _caller_pid: int | None = None, terminate: bool = False,
    runtime_root: str | os.PathLike[str] | None = None,
) -> list[InstanceCleanupResult]:
    started = store._monotonic_clock()
    if type(limit) is not int or not 1 <= limit <= 4096:
        raise ValueError("daemon reconciliation limit must be between 1 and 4096")
    if isinstance(max_seconds, bool) or not math.isfinite(max_seconds) or max_seconds <= 0:
        raise ValueError("daemon reconciliation deadline must be finite and positive")
    if type(terminate) is not bool:
        raise ValueError("daemon reconciliation termination policy must be boolean")
    scope_key = None
    if runtime_root is not None:
        runtime_root = Path(runtime_root)
        scope_key = store._runtime_scope_key(runtime_root)
        if (
            not runtime_root.is_absolute()
            or store._runtime_scope_key(runtime_root.resolve()) != scope_key
        ):
            raise ValueError("daemon reconciliation runtime scope must be absolute and unredirected")
    registry = Path(root) if root is not None else store.registry_root()
    if not store._inventory_exists(registry):
        return []
    store._root(registry)
    paths = sorted(store._inventory_paths(registry))
    cursor = store._read_cursor(registry, runtime_root)
    deadline = started + max_seconds
    if not paths:
        from ._daemon_instance_prune import (
            DEFAULT_ORPHAN_LOCK_GRACE_SECONDS, has_canonical_lock, prune_orphan_locks_bounded,
        )

        if has_canonical_lock(store, registry):
            with store._file_lock(
                registry / ".reconcile.lock", guard=store._cursor_guard, nonblocking=True,
            ):
                prune_orphan_locks_bounded(
                    store,
                    registry,
                    grace_seconds=DEFAULT_ORPHAN_LOCK_GRACE_SECONDS,
                    limit=limit,
                    deadline=deadline,
                    persist_cursor=False,
                )
        return []
    if any(not store._ID.fullmatch(path.stem) for path in paths):
        raise ValueError("noncanonical inventory instance key")
    results = []
    with store._file_lock(
        registry / ".reconcile.lock", guard=store._cursor_guard, nonblocking=True,
    ):
        cursor = store._read_cursor(registry, runtime_root)
        ordered = [path for path in paths if path.stem > cursor]
        ordered += [path for path in paths if path.stem <= cursor]
        visited = None
        try:
            for count, path in enumerate(ordered):
                if count >= limit:
                    break
                remaining = deadline - store._monotonic_clock()
                if remaining <= 0:
                    break
                visited = path.stem
                try:
                    candidate = store._read(path)
                    if scope_key is not None and (
                        store._runtime_scope_key(candidate["runtime_root"]) != scope_key
                    ):
                        continue
                    production = candidate["purpose"] == "production"
                    finite_production = (
                        production and candidate.get("lifecycle") == "finite-worker"
                    )
                    # A resident's own guard exit writes "finished"; only its
                    # control record is collectable, after observed exit.
                    finished_resident = (
                        production and (candidate.get("lifecycle") or "resident") == "resident"
                        and candidate.get("state") == "finished"
                    )
                    if not (finite_production or finished_resident) and (
                        production or not store._expire(candidate, store._wall_clock())
                    ):
                        continue
                except (OSError, ValueError, KeyError):
                    results.append(InstanceCleanupResult(path.stem, "held", "invalid-record"))
                    continue
                options: _CleanupOptions = {
                    "stop_timeout": min(5, remaining), "terminate": terminate,
                    "runtime_root": runtime_root, "_collection": True, "deadline": deadline,
                }
                if _caller_pid is not None:
                    options["_caller_pid"] = _caller_pid
                results.append(store.cleanup(DaemonInstanceReceipt(path.stem, registry), **options))
        finally:
            if visited is not None and visited != cursor:
                store._write_cursor(registry, visited, runtime_root, deadline=deadline)
        if deadline - store._monotonic_clock() > 0:
            from ._daemon_instance_prune import (
                DEFAULT_ORPHAN_LOCK_GRACE_SECONDS, prune_orphan_locks_bounded,
            )

            prune_orphan_locks_bounded(
                store,
                registry,
                grace_seconds=DEFAULT_ORPHAN_LOCK_GRACE_SECONDS,
                limit=limit,
                deadline=deadline,
                persist_cursor=False,
            )
    return results

def confirm_tree_settled(
    store: _Store, path: Path, record: dict[str, str], deadline: float | None = None,
) -> bool:
    """Validate the settlement witness and persist its proof on the record first."""
    if record.get("tree_settled") == "1":
        return True
    try:
        proof = store._read(path.with_suffix(".settled"))
    except (OSError, ValueError):
        return False
    if proof.get("tree_settled") != "1" or any(
        proof.get(key) != record.get(key) for key in (
            "pid", "birth", "supervisor_pid", "supervisor_birth",
        )
    ):
        return False
    record["tree_settled"] = "1"
    store._write(path, record, deadline=deadline)
    return True

def settle_resident(
    store: _Store, path: Path, record: dict[str, str], deadline: float | None,
    removed: list[str],
) -> tuple[Literal["settled", "held", "live"], str] | None:
    """Remove only a finished resident's control record after observed exit."""
    if record["purpose"] != "production" or (record.get("lifecycle") or "resident") != "resident":
        return None
    if record["state"] != "finished":
        return "held", "resident-production"
    if record.get("spawn_failure"):
        return "held", "spawn-failure-held"
    state = store.identity_state(int(record["pid"]), record["birth"])
    if state == "matching":
        return "live", "resident-finished-running"
    if state != "dead":
        return "held", "process-" + state
    witness = path.with_suffix(".settled")
    supervisor_pid = record.get("supervisor_pid")
    if supervisor_pid:
        supervisor_birth = record.get("supervisor_birth")
        if not supervisor_birth:
            return "held", "supervisor-identity-incomplete"
        supervisor_state = store.identity_state(int(supervisor_pid), supervisor_birth)
        if supervisor_state == "matching":
            return "live", "resident-supervisor-running"
        if supervisor_state != "dead":
            return "held", "supervisor-" + supervisor_state
        if not confirm_tree_settled(store, path, record, deadline):
            return "held", "descendant-settlement-unconfirmed"
        store._remaining(deadline)
        try:
            store._plain(witness)
            witness.unlink()
        except FileNotFoundError:
            pass
        else:
            removed.append(str(witness))
    store._remaining(deadline)
    path.unlink()
    store._remaining(deadline)
    return "settled", "resident-finished-exit-observed"
