"""Identity-scoped fallback takeover and orphan child settlement for Source supervisors."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import logging
import os
from pathlib import Path
import subprocess
import time
from typing import Any

from . import __version__

log = logging.getLogger("agent-dispatch.supervisor-source")


def _close_prebind_reservation(
    registry_root: Path, instance_id: str,
) -> tuple[bool, dict[str, str] | None]:
    """Atomically close a PID-less dead-launcher reservation against late admission.

    Returns ``(True, None)`` once the reservation is closed/absent, ``(True, record)``
    if a child bound its PID before the lock was acquired (caller must retire it),
    or ``(False, None)`` if the reservation could not be safely closed.
    """
    from agent_procutil import _daemon_instance_store as store
    from agent_procutil.daemon_instances import DaemonInstanceReceipt

    try:
        receipt = DaemonInstanceReceipt(instance_id, registry_root)
        with store._locked(receipt, wait_seconds=1) as path:
            try:
                record = store._read(path)
            except FileNotFoundError:
                return True, None
            if record.get("pid"):
                return True, record
            if record.get("state") in {"reserved", "starting"}:
                record.update(
                    state="finished",
                    spawn_failure="launcher-died-before-bind",
                    updated=str(store._wall_clock()),
                )
                store._write(path, record)
                return True, None
            return record.get("state") == "finished", None
    except (OSError, RuntimeError, ValueError):
        return False, None


def _stop_pinned_identity(
    pid: int, birth: str, *, deadline: float | None = None,
) -> bool:
    """Stop a pinned process gracefully, escalating to hard stop only while identity matches."""
    from agent_procutil._daemon_instance_identity import identity_state, stop_identity

    def _budget(cap: float) -> float:
        if deadline is None:
            return cap
        return max(0.0, min(cap, deadline - time.monotonic()))

    if deadline is not None and time.monotonic() >= deadline:
        return bool(identity_state(pid, birth) in {"dead", "reused"})
    try:
        if stop_identity(pid, birth, timeout=_budget(3.0), graceful=True):
            return True
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        pass
    observed = identity_state(pid, birth)
    if observed in {"dead", "reused"}:
        return True
    if observed != "matching":
        return False
    if deadline is not None and time.monotonic() >= deadline:
        return False
    try:
        if stop_identity(pid, birth, timeout=_budget(2.0), graceful=False):
            return True
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        pass
    return bool(identity_state(pid, birth) in {"dead", "reused"})


def _settle_registration_child_row(
    registry_root: Path, row: Mapping[str, Any], *, deadline: float | None = None,
) -> bool:
    """Identity-bound retirement and receipt settlement for one dead-launcher child."""
    from agent_procutil._daemon_instance_identity import identity_state
    from agent_procutil.daemon_instances import DaemonInstanceReceipt, cleanup_instance

    current: Mapping[str, Any] = row
    instance_id = current.get("instance_id")
    if current.get("state") in {"starting", "reserved"} and not current.get("pid"):
        if not isinstance(instance_id, str) or not instance_id:
            return False
        closed, bound_record = _close_prebind_reservation(registry_root, instance_id)
        if not closed:
            return False
        if bound_record is None:
            return True
        current = bound_record
    raw_pid = current.get("pid", "")
    child_birth = current.get("birth")
    try:
        child_pid = int(raw_pid)
    except (TypeError, ValueError):
        return False
    if child_pid <= 0 or child_pid == os.getpid() or not isinstance(child_birth, str) or not child_birth:
        return False
    observed = identity_state(child_pid, child_birth)
    if observed in {"dead", "reused"}:
        if isinstance(instance_id, str) and instance_id:
            try:
                cleanup_instance(DaemonInstanceReceipt(instance_id, registry_root), terminate=False)
            except (OSError, RuntimeError, ValueError):
                pass
        return True
    if observed != "matching":
        return False
    if not _stop_pinned_identity(child_pid, child_birth, deadline=deadline):
        return False
    if isinstance(instance_id, str) and instance_id:
        try:
            cleanup_instance(DaemonInstanceReceipt(instance_id, registry_root), terminate=False)
        except (OSError, RuntimeError, ValueError):
            pass
    return True


def _settle_orphaned_registration_children(
    admission: Any, *, deadline: float | None = None,
) -> bool:
    """Retire any orphaned registration child whose predecessor supervisor is dead."""
    from agent_procutil._daemon_instance_identity import identity_state
    from agent_procutil.daemon_instances import inspect_instances
    from .source_start import _path_name

    record = getattr(admission, "record", None)
    raw_registry = record.get("registry_root") if isinstance(record, dict) else None
    if not isinstance(raw_registry, str) or not raw_registry:
        return True
    registry_root = Path(raw_registry)
    if not registry_root.is_absolute():
        return True
    try:
        rows = inspect_instances(registry_root)
    except (OSError, RuntimeError, ValueError):
        return False
    effective_deadline = time.monotonic() + 15.0 if deadline is None else deadline
    install_root = _path_name(Path(admission.root).resolve(strict=False))
    root_supervisors: set[tuple[str, str]] = set()
    for row in rows:
        if row.get("service") not in {"agent-dispatch", "agent-dispatch-supervisor"}:
            continue
        raw_root = row.get("runtime_root")
        row_pid = row.get("pid")
        row_birth = row.get("birth")
        if not isinstance(raw_root, str) or not raw_root or not isinstance(row_pid, str) or not isinstance(row_birth, str):
            continue
        try:
            if Path(raw_root).samefile(admission.root):
                root_supervisors.add((row_pid, row_birth))
        except OSError:
            if _path_name(Path(raw_root).resolve(strict=False)) == install_root:
                root_supervisors.add((row_pid, row_birth))
    all_settled = True
    for row in rows:
        if (
            row.get("service") != "agent-dispatch-registration"
            or row.get("state") not in {"running", "bound", "starting", "reserved"}
        ):
            continue
        launcher_pid_raw = row.get("launcher_pid", "")
        launcher_birth = row.get("launcher_birth")
        try:
            launcher_pid = int(launcher_pid_raw)
        except (TypeError, ValueError):
            continue
        if launcher_pid <= 0 or launcher_pid == os.getpid() or not isinstance(launcher_birth, str) or not launcher_birth:
            continue
        owned_by_root = (str(launcher_pid), launcher_birth) in root_supervisors
        if not owned_by_root:
            raw_root = row.get("runtime_root")
            if isinstance(raw_root, str) and raw_root:
                owned_by_root = _path_name(Path(raw_root).resolve(strict=False)).is_relative_to(install_root)
        if not owned_by_root:
            continue
        if identity_state(launcher_pid, launcher_birth) not in {"dead", "reused"}:
            continue
        if not _settle_registration_child_row(registry_root, row, deadline=effective_deadline):
            all_settled = False
    return all_settled


def _retire_predecessor_registration_children(
    registry_root: Path,
    holder_pid: int,
    holder_birth: str,
    *,
    deadline: float | None = None,
) -> bool:
    """Retire registration children natively attributed to the retired predecessor."""
    from agent_procutil.daemon_instances import inspect_instances

    try:
        rows = inspect_instances(registry_root)
    except (OSError, RuntimeError, ValueError):
        return False
    all_retired = True
    for row in rows:
        if (
            row.get("service") != "agent-dispatch-registration"
            or row.get("state") not in {"running", "bound", "starting", "reserved"}
            or row.get("launcher_pid") != str(holder_pid)
            or row.get("launcher_birth") != holder_birth
        ):
            continue
        if not _settle_registration_child_row(registry_root, row, deadline=deadline):
            all_retired = False
    return all_retired


def retire_superseded_predecessor(
    root: Path,
    scope: str,
    old_version: str,
    holder_pid: int,
    holder_start_token: str,
    *,
    deadline: float | None = None,
) -> bool:
    """Identity-scoped fallback retirement for a verified superseded supervisor."""
    from agent_procutil._daemon_instance_identity import identity_state
    from agent_procutil.daemon_instances import default_registry_root, inspect_instances
    from . import supervisor_source
    from .companion import process_start_token
    from .source_start import require_selected_source

    if old_version == __version__ or holder_pid <= 0 or holder_pid == os.getpid():
        return False
    birth: str | None = None
    registry_root: Path | None = None
    try:
        old_prepared = supervisor_source.read_prepared(root, old_version, scope, pid=holder_pid)
    except (OSError, RuntimeError, ValueError):
        old_prepared = None
    if isinstance(old_prepared, dict) and isinstance(old_prepared.get("birth"), str) and old_prepared["birth"]:
        birth = old_prepared["birth"]
        raw_registry = old_prepared.get("registry_root")
        if isinstance(raw_registry, str) and raw_registry:
            registry_root = Path(raw_registry)
    else:
        try:
            default_registry = default_registry_root()
            for row in inspect_instances(default_registry):
                if (
                    row.get("state") == "running"
                    and row.get("pid") == str(holder_pid)
                    and isinstance(row.get("birth"), str)
                    and row["birth"]
                    and row.get("runtime_root")
                    and Path(row["runtime_root"]).samefile(root)
                ):
                    birth = row["birth"]
                    registry_root = default_registry
                    break
        except (OSError, RuntimeError, ValueError):
            return False
    if not birth:
        return False
    require_selected_source()
    if (
        identity_state(holder_pid, birth) != "matching"
        or process_start_token(holder_pid) != holder_start_token
    ):
        return False
    if not _stop_pinned_identity(holder_pid, birth, deadline=deadline):
        return False
    if registry_root is None:
        registry_root = default_registry_root()
    return _retire_predecessor_registration_children(
        registry_root, holder_pid, birth, deadline=deadline,
    )


def unconfirmed_readiness_detail(
    *,
    elapsed: float,
    lock: Path,
    status: dict[str, Any] | None,
    child: Any,
    read_prepared_pid: Callable[[], int | None],
    fallback_attempted: bool = False,
    fallback_retired: bool = False,
) -> str:
    from .single_instance import is_locked, read_holder_pid

    locked = is_locked(lock)
    holder_pid = read_holder_pid(lock) if locked else None
    status_version = status.get("runtime_version") if isinstance(status, dict) else None
    cycle_state = status.get("cycle_state") if isinstance(status, dict) else None
    try:
        prepared_pid = read_prepared_pid()
    except Exception:
        prepared_pid = None
    candidate_pid = getattr(child, "pid", None) if child is not None else None
    candidate_exit = child.poll() if child is not None else None
    return (
        f"elapsed={elapsed:.1f}s, locked={locked}, holder_pid={holder_pid}, "
        f"status_version={status_version}, cycle_state={cycle_state}, "
        f"prepared_pid={prepared_pid}, candidate_pid={candidate_pid}, "
        f"candidate_exit={candidate_exit}, fallback_attempted={fallback_attempted}, "
        f"fallback_retired={fallback_retired}"
    )
