"""Explicit cleanup of positively exited, locally witnessed POSIX writer leases."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import socket
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any

from . import footprint_follow as follow
from . import footprint_migration_copy as copying
from . import footprint_migration_state as states

_NAME = re.compile(r"([0-9]{1,10})\.([0-9]{1,20})")
_MAX_ENTRIES = 4096
_SYNC_BATCH = 32
_MODE = {"action": "footprint-leases", "mode": "lease-cleanup"}


def _domain() -> str | None:
    """Same evidence format as Worktrees' standalone hook_process_identity."""
    seed: tuple[str, ...]
    try:
        if sys.platform.startswith("linux") and os.readlink("/proc/self") == str(os.getpid()):
            seed = (Path("/proc/sys/kernel/random/boot_id").read_text("ascii").strip(),
                    os.readlink("/proc/self/ns/pid"))
        elif sys.platform == "darwin":
            import ctypes

            libc = ctypes.CDLL(None)
            query = libc.sysctlbyname
            query.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
                              ctypes.c_void_p, ctypes.c_size_t]
            query.restype = ctypes.c_int
            value = ctypes.create_string_buffer(128)
            size = ctypes.c_size_t(len(value))
            if query(b"kern.bootsessionuuid", value, ctypes.byref(size), None, 0) != 0:
                return None
            seed = (value.value.decode("ascii"),)
        else:
            return None
        if not all(seed):
            return None
        return hashlib.sha256("\0".join((sys.platform, socket.gethostname(), *seed)).encode()).hexdigest()
    except (OSError, AttributeError, UnicodeError):
        return None


def _read(path: Path, domain: str) -> list[int] | None:
    try:
        initial = path.lstat()
    except FileNotFoundError:
        return None
    own = getattr(os, "getuid", None)
    if (
        own is None or initial.st_uid != own() or not stat.S_ISREG(initial.st_mode)
        or initial.st_size > 96 or initial.st_nlink != 1
    ):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        current = os.fstat(stream.fileno())
        if (not stat.S_ISREG(current.st_mode) or not os.path.samestat(initial, current)
                or stream.read(97) != f"v1 {domain}\n".encode("ascii")):
            return None
    return [current.st_dev, current.st_ino, current.st_ctime_ns, current.st_mtime_ns]


def _exited(pid: int, expected: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    observed = follow._start_ticks(pid)
    return observed is not None and observed != expected


def _stale(path: Path, domain: str) -> dict[str, Any] | None:
    match = _NAME.fullmatch(path.name)
    if match is None:
        return None
    pid, start = map(int, match.groups())
    if not 0 < pid < 2**31 or not (observed := _read(path, domain)) or not _exited(pid, start):
        return None
    return {"name": path.name, "identity": observed}


def _plan(home: Path, *, maintenance_owned: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {**_MODE, "ready": False}
    domain = _domain()
    if domain is None:
        return {**result, "reason": "process-domain-unavailable"}
    folder = follow.writers_folder(home)
    try:
        for path in (folder, follow.folder(home)):
            if copying.first_indirect(home, path) is not None:
                return {**result, "reason": "indirect-state-path"}
        if not maintenance_owned and os.path.lexists(states.suite_root(home) / "maintenance"):
            return {**result, "reason": "maintenance-held"}
        if follow.describe_fence(home)["state"] != "absent":
            return {**result, "reason": "write-fence-present"}
        try:
            info = folder.lstat()
        except FileNotFoundError:
            return {**result, "reason": "no-writer-leases", "leases": []}
        own = getattr(os, "getuid", None)
        if (own is None or not stat.S_ISDIR(info.st_mode) or info.st_uid != own()
                or info.st_mode & 0o022):
            return {**result, "reason": "lease-directory-custody-unproved"}
        found = []
        with os.scandir(folder) as entries:
            for index, entry in enumerate(entries):
                if index >= _MAX_ENTRIES:
                    return {**result, "reason": "lease-inventory-budget-exhausted"}
                if stale := _stale(Path(entry.path), domain):
                    found.append(stale)
    except OSError as error:
        return {**result, "reason": "lease-inventory-unavailable", "detail": str(error)}
    if not found:
        return {**result, "reason": "no-proven-stale-leases", "leases": []}
    found.sort(key=lambda row: row["name"])
    fingerprint = hashlib.sha256(copying.json_bytes([str(folder), domain, found])).hexdigest()
    return {**result, "ready": True, "leases": found, "fingerprint": fingerprint}


def _prune(home: Path, observed: dict[str, Any]) -> dict[str, Any]:
    domain = _domain()
    if domain is None:
        return {**observed, "outcome": "refused", "reason": "process-domain-unavailable"}
    root = follow.folder(home)
    if not root.exists():
        copying.private_directory(root)
    directory = Path(tempfile.mkdtemp(prefix="lease-cleanup-", dir=root))
    path = directory / "receipt.json"
    progress = directory / "unlinked.log"
    removed: list[str] = []
    record: dict[str, Any] = {
        "schema": "copilot-extensions.footprint-lease-cleanup", "version": 1,
        "before": observed, "state": "prepared", "removed": removed, "progress": str(progress),
    }
    copying.write_json_private(path, record)
    folder = follow.writers_folder(home)
    try:
        with progress.open("x", encoding="ascii") as events:
            copying._sync_directory(directory)
            for candidate in observed["leases"]:
                lease = folder / candidate["name"]
                if copying.first_indirect(home, lease) is not None or _stale(lease, domain) != candidate:
                    raise ValueError(f"lease no longer matches the observation: {lease.name}")
                lease.unlink()
                removed.append(lease.name)
                events.write(lease.name + "\n")
                if len(removed) % _SYNC_BATCH == 0:
                    events.flush()
                    os.fsync(events.fileno())
                    copying._sync_directory(folder)
            if len(removed) % _SYNC_BATCH:
                events.flush()
                os.fsync(events.fileno())
                copying._sync_directory(folder)
    except (OSError, ValueError) as error:
        record.update(state="interrupted", error=str(error))
    else:
        record.update(state="pruned", completedAt=states.utc_now())
    result = {
        **observed, "outcome": "pruned" if record["state"] == "pruned" else "failed",
        "removed": removed, "receipt": str(path), "progress": str(progress),
        **({"error": record["error"]} if "error" in record else {}),
    }
    try:
        copying.write_json_private(path, record)
    except (OSError, ValueError) as error:
        result.update(outcome="failed", receiptError=str(error))
    return result


def cleanup(home: Path, confirmation: str | None, owner: str | None) -> dict[str, Any]:
    from .footprint_migration import Maintenance

    before = _plan(home)
    if confirmation is None:
        return {**before, "outcome": "preview"}
    if not before["ready"] or before["fingerprint"] != confirmation:
        return {**before, "outcome": "refused", "reason": before.get("reason", "lease-inventory-changed")}
    owner = (owner or os.environ.get("COPILOT_AGENT_SESSION_ID", "")).strip()
    if not owner:
        return {**before, "outcome": "refused", "reason": "owner-session-required"}
    maintenance = Maintenance(home, owner, "prune confirmed stale footprint writer leases")
    result = {**before, "outcome": "failed"}
    try:
        maintenance.enter(120)
        observed = _plan(home, maintenance_owned=True)
        if observed.get("fingerprint") != confirmation:
            result = {**observed, "outcome": "refused", "reason": observed.get("reason", "lease-inventory-changed")}
        else:
            result = _prune(home, observed)
    except (OSError, ValueError) as error:
        result["error"] = str(error)
    finally:
        if maintenance.token is not None:
            try:
                report = maintenance.release()
                result["maintenance"] = report
                if not report["released"]:
                    result.update(outcome="failed", reason="maintenance-release-refused")
            except (OSError, ValueError) as error:
                result.update(outcome="failed", maintenanceError=str(error))
    return result


def main(args: argparse.Namespace) -> int:
    import json

    result = cleanup(Path.home(), args.confirm, args.owner_session)
    print(json.dumps(result, indent=2))
    return {"preview": 0, "pruned": 0, "refused": 2}.get(result["outcome"], 1)
