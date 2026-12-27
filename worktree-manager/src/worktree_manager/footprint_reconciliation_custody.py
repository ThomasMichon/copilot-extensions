"""Record the legacy writers a migration deliberately let keep running."""

from __future__ import annotations

import hashlib
import os
import re
import socket
import sys
from pathlib import Path
from typing import Any

from agent_procutil._daemon_instance_identity import birth_identity, identity_state, path_identity

from . import footprint_follow as follow
from . import footprint_migration_copy as copying
from . import footprint_migration_detach as detached
from . import footprint_migration_processes as processes
from . import footprint_migration_services as services
from . import footprint_migration_state as states


_BOOT_ID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")


def _scope(home: Path) -> dict[str, str] | None:
    transient: dict[str, str]
    try:
        if sys.platform.startswith("linux") and os.readlink("/proc/self") == str(os.getpid()):
            _, boot, namespace, _ = birth_identity(os.getpid()).split(":")
            machine = Path("/etc/machine-id").read_text("ascii").strip()
            if not re.fullmatch(r"[a-f0-9]{32}", machine) or machine == "0" * 32 or not _BOOT_ID.fullmatch(boot):
                return None
            profile = home.resolve()
            stable = f"linux:{machine}:{profile}:{profile.stat().st_ino}"
            transient = {"boot": boot, "pidNamespace": namespace}
        elif sys.platform == "win32":
            stable = ":".join(("windows", *path_identity(home)))
            transient = {}
        else:
            return None
        domain = hashlib.sha256(f"{socket.gethostname()}:{stable}".encode()).hexdigest()
        return {"domain": domain, **transient}
    except (OSError, ValueError):
        return None


def _retired_boot(previous: Any, current: dict[str, str]) -> str | None:
    if not isinstance(previous, dict) or previous.get("domain") != current["domain"]:
        return None
    before, after = previous.get("boot"), current.get("boot")
    if (
        isinstance(before, str) and isinstance(after, str) and before != after
        and _BOOT_ID.fullmatch(before) is not None and _BOOT_ID.fullmatch(after) is not None
        and isinstance(previous.get("pidNamespace"), str) and bool(previous["pidNamespace"])
    ):
        return before
    return None


def _capture_birth(pid: int, start: int) -> str | None:
    try:
        birth = birth_identity(pid, include_exited=True)
    except (OSError, ValueError):
        return None
    return birth if birth.rsplit(":", 1)[-1] == str(start) else None


def capture(
    home: Path, steps: list[dict[str, Any]], *, forwarding_enabled: bool, session_hosts: list[Path],
) -> dict[str, Any]:
    drains = [step["result"] for step in steps if step.get("step") == "drain"]
    owners: set[tuple[int, str]] = set()
    complete = forwarding_enabled and bool(drains)
    for drain in drains:
        for item in drain["excluded"]:
            if item["reason"] != "hosted-session":
                continue
            executable = item.get("exe")
            if isinstance(executable, str) and processes.is_native_session_host(executable, session_hosts):
                continue
            pid, start = item.get("pid"), item.get("started")
            if (type(pid) is not int or not 0 < pid < 2**31 or type(start) is not int or start < 0
                    or (birth := _capture_birth(pid, start)) is None):
                complete = False
            else:
                owners.add((pid, birth))
    return {
        "version": 2, "admissionHold": 1, "scope": _scope(home), "complete": complete,
        "writers": [{"pid": pid, "birth": birth} for pid, birth in sorted(owners)],
    }


def original_writers(home: Path, custody: Any) -> list[dict[str, Any]] | None:
    """Return blockers, or None when capture cannot prove a complete cohort."""
    scope = _scope(home)
    if (
        scope is None or not isinstance(custody, dict) or custody.get("version") != 2
        or custody.get("admissionHold") != 1
        or custody.get("complete") is not True
        or not isinstance(custody.get("writers"), list)
    ):
        return None
    previous = custody.get("scope")
    retired_boot = _retired_boot(previous, scope)
    if previous != scope and retired_boot is None:
        return None
    blockers = []
    for item in custody["writers"]:
        if not isinstance(item, dict):
            return None
        pid, birth = item.get("pid"), item.get("birth")
        if type(pid) is not int or not 0 < pid < 2**31 or not isinstance(birth, str) or not birth:
            return None
        if retired_boot is not None:
            if not birth.startswith(f"linux:{retired_boot}:"):
                return None
            continue
        status = identity_state(pid, birth)
        if status not in {"dead", "reused"}:
            blockers.append({"pid": pid, "state": status})
    return blockers


def pending_runner(home: Path) -> bool:
    path = detached.runner_dir(home) / "state.json"
    if copying.first_indirect(home, path) is not None:
        return True
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    state = detached.read_state(home)
    return not state or state.get("version") != 1 or state.get("status") != "finished"


def migration_refusals(home: Path, applied: dict[str, Any] | None, *, rollback: bool) -> list[dict[str, Any]]:
    if rollback and applied is None:
        return [{"step": "plan", "reason": "no-applied-migration"}]
    if applied is not None and "pendingReconciliation" in applied:
        return [{"step": "plan", "reason": "reconciliation-unsettled",
                 "receipt": applied["pendingReconciliation"]}]
    if follow.reconciliation_held(home):
        return [{"step": "plan", "reason": "unattributed-reconciliation-hold"}]
    return []


def applied_for_rollback(home: Path) -> dict[str, Any]:
    """Recheck the reconciliation hold under maintenance before quiescing."""
    applied = states.latest_applied(home)
    if applied is None:
        raise RuntimeError("no applied migration to roll back")
    if "pendingReconciliation" in applied:
        raise RuntimeError("settle the reconciliation receipt before rollback")
    return applied


def current_writers(
    home: Path, roots: list[Path], migration_id: str, enumerator: processes.Enumerator,
) -> list[dict[str, Any]]:
    # Unlike initial migration, do not excuse the hosted cohort from this drain.
    found = processes.census(
        roots, enumerator=enumerator,
        session_hosts=[root / "psmux" for root in roots],
        writers=services.state_writers(roots),
        waiting=lambda: follow.waiters(home, migration_id),
        leased=lambda: follow.writer_leases(home),
    )
    return [{"pid": holder.pid, "start": holder.started} for holder in found.holders]
