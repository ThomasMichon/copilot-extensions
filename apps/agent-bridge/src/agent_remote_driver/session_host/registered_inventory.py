"""Observe standalone Core Hosts through their existing daemon registrations."""

from __future__ import annotations

import inspect
import json
import os
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
import threading
from typing import Any

from agent_procutil.daemon_instances import REGISTRY_ENV
from agent_procutil.daemon_observation import InspectionCache, observe_instances

from agent_remote_driver.session_host.osutil import process_start_time

_SERVICE = "agent-bridge-session-host"
_HEADED_SERVICE = "agent-driver-headed-backend"
_MAX_STATE_BYTES = 64 * 1024
_MAX_V2_CACHE_ENTRIES = 4096
_LOCATOR = "observation_session_host_state_path"
_LIVE_HOST_STATES = frozenset({"running", "control_unavailable", "native_starting"})
_V2_CONTRACT = "copilot-driver.host-registration"
# Finished registrations are retained indefinitely; remember unchanged ones by
# file key so a long-lived observer reads only new or replaced records.
_REGISTRATIONS = InspectionCache()

_V2ParsedHint = tuple[int, int, str | None, str | None]


def _record_boot_id(record: dict[str, str]) -> str | None:
    """Extract the Linux boot ID from a daemon registration's birth identity."""
    birth = record.get("birth")
    if not isinstance(birth, str) or not birth.startswith("linux:"):
        return None
    parts = birth.split(":")
    return parts[1] if len(parts) >= 4 and parts[1] else None


class _V2HintCache:
    """Bounded stat-keyed cache and live-PID index for v2 registration hints."""

    def __init__(self, *, max_entries: int = _MAX_V2_CACHE_ENTRIES) -> None:
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._root_key: tuple[str, int, int] | None = None
        self._session_dirs: list[Path] = []
        self._dir_files: OrderedDict[Path, tuple[tuple[int, int], list[Path]]] = OrderedDict()
        self._hints: OrderedDict[
            Path, tuple[tuple[int, int, int], _V2ParsedHint | None, bool]
        ] = OrderedDict()
        self._by_pid: OrderedDict[int, Path] = OrderedDict()

    def clear(self) -> None:
        with self._lock:
            self._root_key = None
            self._session_dirs = []
            self._dir_files.clear()
            self._hints.clear()
            self._by_pid.clear()

    def indexed_path(self, pid: int) -> Path | None:
        with self._lock:
            path = self._by_pid.get(pid)
            if path is not None:
                self._by_pid.move_to_end(pid)
            return path

    def remember_pid(self, pid: int, path: Path) -> None:
        with self._lock:
            self._by_pid[pid] = path
            self._by_pid.move_to_end(pid)
            while len(self._by_pid) > self._max_entries:
                self._by_pid.popitem(last=False)

    def forget_pid(self, pid: int) -> None:
        with self._lock:
            self._by_pid.pop(pid, None)

    def list_files(self, root: Path) -> list[Path]:
        try:
            root_stat = root.lstat()
        except OSError:
            return []
        if root.is_symlink() or not root.is_dir():
            return []
        root_key = (str(root), root_stat.st_mtime_ns, root_stat.st_ino)
        with self._lock:
            cached_dirs = list(self._session_dirs) if self._root_key == root_key else None
        if cached_dirs is None:
            try:
                cached_dirs = [
                    entry for entry in root.iterdir()
                    if not entry.is_symlink() and entry.is_dir()
                ]
            except OSError:
                return []
            with self._lock:
                self._root_key = root_key
                self._session_dirs = list(cached_dirs)
                active_dirs = set(cached_dirs)
                for stale in [key for key in self._dir_files if key not in active_dirs]:
                    del self._dir_files[stale]
        files: list[Path] = []
        for session_dir in cached_dirs:
            try:
                dir_stat = session_dir.lstat()
            except OSError:
                continue
            if session_dir.is_symlink():
                continue
            dir_key = (dir_stat.st_mtime_ns, dir_stat.st_ino)
            with self._lock:
                cached = self._dir_files.get(session_dir)
                if cached is not None and cached[0] == dir_key:
                    self._dir_files.move_to_end(session_dir)
                    files.extend(cached[1])
                    continue
            try:
                entries = [
                    entry for entry in session_dir.iterdir()
                    if entry.suffix == ".json" and not entry.is_symlink()
                ]
            except OSError:
                continue
            with self._lock:
                self._dir_files[session_dir] = (dir_key, entries)
                self._dir_files.move_to_end(session_dir)
                while len(self._dir_files) > self._max_entries:
                    self._dir_files.popitem(last=False)
            files.extend(entries)
        return files

    def load_hint(self, path: Path) -> tuple[_V2ParsedHint | None, bool]:
        """Return ``(parsed_hint_or_none, failed)`` using a bounded stat cache."""
        try:
            info = path.lstat()
            if path.is_symlink():
                return None, True
            file_key = (info.st_mtime_ns, info.st_size, info.st_ino)
        except OSError:
            return None, True
        with self._lock:
            cached = self._hints.get(path)
            if cached is not None and cached[0] == file_key:
                self._hints.move_to_end(path)
                return cached[1], cached[2]
        parsed: _V2ParsedHint | None = None
        failed = False
        try:
            with path.open("rb") as stream:
                raw = stream.read(_MAX_STATE_BYTES + 1)
            if len(raw) > _MAX_STATE_BYTES:
                raise ValueError("oversized Host state")
            state = json.loads(raw.decode("utf-8"))
            if not isinstance(state, dict):
                raise ValueError("malformed Host state")
            if state.get("contract") == _V2_CONTRACT and state.get("version") == 2:
                pid = state.get("host_pid")
                ticks = state.get("host_start_ticks")
                sid = state.get("session_id")
                hint_boot = state.get("boot_id")
                boot_value = hint_boot if isinstance(hint_boot, str) and hint_boot else None
                if type(pid) is int and type(ticks) is int:
                    parsed = (pid, ticks, sid if isinstance(sid, str) and sid else None, boot_value)
                else:
                    failed = True
        except (OSError, ValueError, UnicodeError):
            failed = True
        with self._lock:
            self._hints[path] = (file_key, parsed, failed)
            self._hints.move_to_end(path)
            while len(self._hints) > self._max_entries:
                self._hints.popitem(last=False)
        return parsed, failed


_V2_HINTS = _V2HintCache()


def _is_v2_host_record(record: dict[str, str]) -> bool:
    for key in ("source_member", "source"):
        value = record.get(key)
        if isinstance(value, str) and value.replace("\\", "/").endswith("launch_v2_host.py"):
            return True
    return False


def _v2_registration_files() -> list[Path]:
    home = Path(os.path.realpath(os.path.expanduser("~")))
    # The v2 Session Host writer still publishes under the protocol-defined
    # profile path (~/.agent-bridge/session-hosts/v2) regardless of footprint.
    v2_root = home / ".agent-bridge" / "session-hosts" / "v2"  # footprint-path: allow host-registration-v2-protocol
    return list(_V2_HINTS.list_files(v2_root))


def _candidate(record: dict[str, str]) -> bool:
    return (
        (record.get("service") in {_SERVICE, _HEADED_SERVICE} or _LOCATOR in record)
        and record.get("purpose") == "production" and record.get("state") != "finished"
    )


@dataclass(frozen=True)
class HostEndpoint:
    instance_id: str
    session_id: str
    host_pid: int
    port: int
    nonce: str = field(repr=False)


def _target(
    pid: int, instance: str, sid: str | None, birth: str | None, cwd: str | None,
) -> dict[str, Any]:
    return {
        "kind": "session_host", "handle": sid or "host-instance:" + instance,
        "sources": ["daemon-instance"],
        "registration": {
            "session_id": sid, "instance_id": instance, "host_pid": pid,
            "host_process_start_time": birth, "cwd": cwd,
            "boundary": "local", "liveness": "observed", "controller": "original_owner",
        },
    }


def _collect(
    *,
    observer: Callable[..., list[dict[str, str]]] | None = None,
    birth_reader: Callable[[int], str | None] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], list[HostEndpoint], int]:
    """Read birth-matched Host metadata without attachment, claims or cleanup."""
    observer = observer or observe_instances
    birth_reader = birth_reader or process_start_time
    root = os.environ.get(REGISTRY_ENV)
    registry = Path(root) if root else None
    try:
        inspect.signature(observer).bind(
            registry, service=None, keep=_candidate, cache=_REGISTRATIONS,
        )
        supports_cache = True
    except (TypeError, ValueError):
        supports_cache = False
    try:
        if supports_cache:
            records = observer(registry, service=None, keep=_candidate, cache=_REGISTRATIONS)
        else:
            records = observer(registry, service=None)
    except (OSError, ValueError, TypeError):
        return [], {"availability": "unavailable", "reason": "instance_observation_unavailable"}, [], 0
    by_root: dict[Path, dict[int, set[str]]] = {}
    by_file: dict[Path, dict[int, set[str]]] = {}
    v2_owners: dict[int, str] = {}
    record_boots: dict[int, str | None] = {}
    admitted: dict[int, str] = {}
    admitted_priority: dict[int, int] = {}
    incomplete = False
    for record in records:
        if record.get("reason") == "invalid-record":
            incomplete = True
            continue
        if record.get("service") not in {_SERVICE, _HEADED_SERVICE} and _LOCATOR not in record:
            continue
        if record.get("purpose") != "production":
            continue
        if record.get("state") == "finished":
            continue
        identity = record.get("process_identity_state")
        if record.get("state") in {"bound", "running"} and identity in {"dead", "reused"}:
            continue
        if record.get("state") != "running":
            incomplete = True
            continue
        if identity != "matching":
            incomplete = True
            continue
        try:
            pid = int(record["pid"])
            instance_id = record["instance_id"]
            locator = record.get(_LOCATOR)
            priority = (2 if locator is not None else 0) + (1 if record.get("service") == _SERVICE else 0)
            if pid not in admitted or priority > admitted_priority.get(pid, -1):
                admitted[pid] = instance_id
                admitted_priority[pid] = priority
            record_boots[pid] = _record_boot_id(record)
            if locator is None and _is_v2_host_record(record):
                v2_owners[pid] = instance_id
                continue
            path = Path(locator) if locator is not None else Path(record["runtime_root"])
            if not path.is_absolute():
                raise ValueError("relative Host location")
            locations = by_file if locator is not None else by_root
            locations.setdefault(path, {}).setdefault(pid, set()).add(instance_id)
        except (KeyError, ValueError):
            incomplete = True
    for directory, owners in by_root.items():
        try:
            paths = [entry for entry in directory.iterdir() if entry.name.startswith("host-")
                     and entry.suffix == ".json"]
        except OSError:
            incomplete = True
            continue
        for path in paths:
            file_owners = by_file.setdefault(path, {})
            for pid, ids in owners.items():
                file_owners.setdefault(pid, set()).update(ids)
    targets: list[dict[str, Any]] = []
    endpoints: list[HostEndpoint] = []
    endpoint_expected = 0
    seen: set[int] = set()
    if v2_owners:
        def _try_v2_path(path: Path) -> None:
            parsed, failed = _V2_HINTS.load_hint(path)
            if failed or parsed is None:
                return
            hint_pid, hint_ticks, hint_sid, hint_boot = parsed
            if hint_pid not in v2_owners or hint_pid in seen:
                return
            expected_boot = record_boots.get(hint_pid)
            if expected_boot is not None and hint_boot != expected_boot:
                return
            if birth_reader(hint_pid) != str(hint_ticks):
                return
            seen.add(hint_pid)
            _V2_HINTS.remember_pid(hint_pid, path)
            targets.append(_target(hint_pid, v2_owners[hint_pid], hint_sid, str(hint_ticks), None))

        # Fast path: verify already-indexed live v2 hosts directly without scanning
        # historical session directories.
        for pid in list(v2_owners):
            indexed = _V2_HINTS.indexed_path(pid)
            if indexed is not None:
                _try_v2_path(indexed)
                if pid not in seen:
                    _V2_HINTS.forget_pid(pid)
        if any(pid not in seen for pid in v2_owners):
            for path in _v2_registration_files():
                _try_v2_path(path)
                if all(pid in seen for pid in v2_owners):
                    break
    for path, owners in by_file.items():
        try:
            if path.is_symlink():
                raise ValueError("unavailable Host state")
            with path.open("rb") as stream:
                raw = stream.read(_MAX_STATE_BYTES + 1)
            if len(raw) > _MAX_STATE_BYTES:
                raise ValueError("oversized Host state")
            state = json.loads(raw.decode("utf-8"))
            if not isinstance(state, dict):
                raise ValueError("malformed Host state")
            state_pid = state.get("host_pid")
            if type(state_pid) is not int or state_pid not in owners or state_pid in seen:
                continue
            if state.get("contract") == _V2_CONTRACT and state.get("version") == 2:
                ticks = state.get("host_start_ticks")
                expected_boot = record_boots.get(state_pid)
                hint_boot = state.get("boot_id")
                boot_ok = expected_boot is None or (isinstance(hint_boot, str) and hint_boot == expected_boot)
                if not boot_ok or type(ticks) is not int or birth_reader(state_pid) != str(ticks):
                    incomplete = True
                    continue
                sid = state.get("session_id")
                sid = sid if isinstance(sid, str) and sid else None
                seen.add(state_pid)
                targets.append(_target(state_pid, admitted[state_pid], sid, str(ticks), None))
                continue
            birth = state.get("host_process_start_time")
            declared_instance = state.get("host_instance_id")
            owner_ids = owners[state_pid]
            if declared_instance is not None:
                matched = isinstance(declared_instance, str) and declared_instance in owner_ids
                selected_instance = declared_instance if matched else admitted[state_pid]
            else:
                matched = isinstance(birth, str) and birth_reader(state_pid) == birth
                selected_instance = (
                    admitted[state_pid] if admitted[state_pid] in owner_ids else sorted(owner_ids)[0]
                )
            if not matched:
                incomplete = True
                continue
            host_state = state.get("state")
            if host_state in {"child_exited", "closed", "stopped", "failed"}:
                seen.add(state_pid)
                continue
            if host_state not in _LIVE_HOST_STATES:
                incomplete = True
                continue
            if not isinstance(birth, str):
                birth = birth_reader(state_pid)
            sid = state.get("session_id")
            sid = sid if isinstance(sid, str) and sid else None
            cwd = state.get("cwd")
            cwd = cwd if isinstance(cwd, str) else None
            seen.add(state_pid)
            targets.append(_target(state_pid, selected_instance, sid, birth, cwd))
            if host_state == "running":
                endpoint_expected += 1
                port, nonce = state.get("port"), state.get("nonce")
                if (
                    sid is not None and type(port) is int and 0 < port < 65536
                    and isinstance(nonce, str) and 32 <= len(nonce) <= 256
                    and nonce.isascii() and all(character.isalnum() or character in "-_"
                                               for character in nonce)
                ):
                    endpoints.append(HostEndpoint(selected_instance, sid, state_pid, port, nonce))
        except (OSError, ValueError, UnicodeError):
            incomplete = True
    for pid, instance in admitted.items():
        if pid not in seen:
            targets.append(_target(pid, instance, None, birth_reader(pid), None))
            endpoint_expected += 1
            incomplete = True
    return targets, {
        "availability": "unavailable" if incomplete else "available",
        "reason": "host_metadata_unconfirmed" if incomplete else None,
    }, endpoints, endpoint_expected


def registered_hosts(
    *,
    observer: Callable[..., list[dict[str, str]]] | None = None,
    birth_reader: Callable[[int], str | None] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return only public observations, without local connection capabilities."""
    targets, source, _, _ = _collect(observer=observer, birth_reader=birth_reader)
    return targets, source


def registered_host_endpoints() -> tuple[list[HostEndpoint], dict[str, Any]]:
    """Select private connection capabilities from the same exact Host observations."""
    _targets, source, endpoints, expected = _collect()
    if len(endpoints) != expected:
        source = {"availability": "unavailable", "reason": "host_endpoint_unconfirmed"}
    return endpoints, source
