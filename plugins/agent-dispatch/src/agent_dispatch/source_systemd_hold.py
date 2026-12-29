"""Read-only admission for finite Manager holds at the named-supervisor boundary."""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import stat
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_RECORD_LIMIT = 8192
_MAX_WAIT = 3600.0
_MAX_BACKOFF = 30.0
_SNAPSHOT_WAIT = 3.0
_FENCE_RECORD = re.compile(rb"([1-9][0-9]{0,9}) ([0-9]{1,19}) ([!-~]{1,256})\n")


class _ReleaseInProgress(ValueError):
    def __init__(
        self, *, maintenance: bool = True, owner: tuple[str, str] | None = None,
    ) -> None:
        super().__init__("hold records changed during observation")
        self.maintenance = maintenance
        self.owner = owner


def _changing(path: Path) -> _ReleaseInProgress:
    return _ReleaseInProgress(maintenance=path.name in {"maintenance", "maintenance.json"})


@dataclass(frozen=True)
class _Hold:
    maintenance: tuple[str, str] | None = None
    fence: tuple[int, str, str] | None = None
    until: float | None = None
    marker_id: tuple[int, int] | None = None


def _owned(path: Path) -> os.stat_result:
    info = path.lstat()
    getuid = getattr(os, "getuid", None)
    if (getuid is None or not stat.S_ISREG(info.st_mode)
            or info.st_uid != getuid() or info.st_size > _RECORD_LIMIT):
        raise ValueError("unqualified hold record")
    return info


def _read(path: Path) -> tuple[bytes, os.stat_result] | None:
    if sys.platform != "linux":
        raise ValueError("named boot hold evidence requires Linux")
    try:
        info = _owned(path)
    except FileNotFoundError:
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                raise _changing(path)
            raw = stream.read(_RECORD_LIMIT + 1)
        after = _owned(path)
    except FileNotFoundError as error:
        raise _changing(path) from error
    if len(raw) > _RECORD_LIMIT:
        raise ValueError("hold record exceeds its read budget")
    if not os.path.samestat(info, after):
        raise _changing(path)
    return raw, info


def _object(raw: bytes) -> dict[str, Any]:
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise ValueError("hold record is not an object")
    return result


def _fence(path: Path, now: float) -> tuple[tuple[int, str, str], float] | None:
    from agent_procutil._daemon_instance_identity import birth_identity

    record = _read(path)
    if record is None:
        return None
    if path.parent.resolve(strict=True) != path.parent:
        raise ValueError("redirected migration fence")
    raw, info = record
    fields = _FENCE_RECORD.fullmatch(raw)
    if fields is None:
        raise ValueError("invalid migration fence")
    pid, expiry, migration_id = int(fields[1]), int(fields[2]), fields[3].decode("ascii")
    if not 0 < pid < 2**31 or not now < expiry < 2**63:
        raise ValueError("inactive migration fence is not permission")
    local_scope = hashlib.sha256("\0".join((
        sys.platform, socket.gethostname(),
        Path("/proc/sys/kernel/random/boot_id").read_text("ascii").strip(),
        os.readlink("/proc/self/ns/pid"),
    )).encode()).hexdigest()
    if os.readlink("/proc/self") != str(os.getpid()):
        raise ValueError("unproved migration PID namespace")
    try:
        birth = birth_identity(pid)
        same_namespace = os.readlink(f"/proc/{pid}/ns/pid") == os.readlink("/proc/self/ns/pid")
    except (FileNotFoundError, ProcessLookupError) as error:
        try:
            _owned(path)
        except FileNotFoundError:
            raise _changing(path) from error
        raise
    for suffix in ("0", "1"):
        witness = path.with_name(f".fence-owner-{suffix}")
        try:
            if not os.path.samestat(info, _owned(witness)):
                continue
        except FileNotFoundError:
            continue
        proof_entry = _read(witness.with_suffix(".json"))
        if proof_entry is None:
            continue
        proof = _object(proof_entry[0])
        if (
            type(proof.get("version")) is int and proof["version"] == 1
            and type(proof.get("pid")) is int and proof["pid"] == pid
            and proof.get("fileId") == [info.st_dev, info.st_ino]
            and proof.get("migrationId") == migration_id and proof.get("scope") == local_scope
            and proof.get("start") == birth.rsplit(":", 1)[-1]
            and same_namespace
        ):
            try:
                if os.path.samestat(info, _owned(path)):
                    return (pid, birth, migration_id), float(expiry)
            except FileNotFoundError as error:
                raise _changing(path) from error
            raise _changing(path)
    try:
        if not os.path.samestat(info, _owned(path)):
            raise _changing(path)
    except FileNotFoundError as error:
        raise _changing(path) from error
    raise ValueError("migration fence lacks a matching live owner")


def _observe(
    root: Path, now: float, previous: _Hold, *, awaiting_snapshot: bool,
) -> tuple[_Hold, tuple[str, str] | None]:
    from . import _installation_context as contract

    suite = root.parent.parent
    if suite.resolve(strict=True) != suite:
        raise ValueError("redirected maintenance directory")
    marker = _read(suite / "maintenance")
    notice = _read(suite / "maintenance.json")
    if os.path.lexists(root / "maintenance"):
        raise ValueError("unqualified application maintenance")
    maintenance = completion = None
    maintenance_pid = None
    marker_id = (marker[1].st_dev, marker[1].st_ino) if marker is not None else None
    deadlines: list[float] = []
    if notice is not None:
        data = _object(notice[0])
        owner, started, summary = (data.get(k) for k in ("ownerSessionId", "startedAt", "summary"))
        if (
            type(data.get("version")) is not int or data["version"] != 1
            or not isinstance(owner, str) or not owner.strip()
            or not isinstance(started, str) or not started.strip()
            or not isinstance(summary, str) or not summary.strip()
        ):
            raise ValueError("ambiguous conduct maintenance notice")
        if data.get("status") == "complete":
            if marker is not None:
                if marker[0] or (previous.maintenance is not None and (
                    previous.maintenance != (owner, started) or previous.marker_id != marker_id
                    or previous.until is None or now >= previous.until
                )):
                    raise ValueError("maintenance completion contradicts the current marker")
                if _read(suite / "maintenance") is not None:
                    raise ValueError("maintenance completion left a standing marker")
                # Restart the entire observation rather than combine an old
                # marker snapshot with a newer completion notice.
                raise _ReleaseInProgress(owner=(owner, started))
            completion = (owner, started)
        else:
            from agent_procutil._daemon_instance_identity import birth_identity

            def live(pid: int) -> bool:
                try:
                    return bool(birth_identity(pid))
                except (OSError, ValueError):
                    return False

            inspect = getattr(contract, "_maintenance_inspection", None)
            if not callable(inspect):
                raise ValueError("maintenance contract is unavailable")
            result = inspect(
                profile=suite.parent, plugin_root=None,
                current_time=datetime.fromtimestamp(now, timezone.utc),
                host=socket.gethostname(), pid_is_live=live,
            )
            latest_notice = _read(suite / "maintenance.json")
            latest_marker = _read(suite / "maintenance")
            notice_matches = latest_notice is not None and (
                os.path.samestat(notice[1], latest_notice[1]) and notice[0] == latest_notice[0]
            )
            marker_matches = marker is not None and latest_marker is not None and (
                os.path.samestat(marker[1], latest_marker[1]) and marker[0] == latest_marker[0]
            )
            if (
                marker is not None and not marker[0] and data.get("status") == "active"
                and (previous.maintenance is None or (
                    previous.maintenance == (owner, started) and previous.marker_id == marker_id
                    and previous.until is not None and now < previous.until
                ))
                and (not notice_matches or not marker_matches)
                and (latest_marker is None or marker_matches)
                and (
                    latest_notice is None or (
                        latest_marker is None and (replacement := _object(latest_notice[0]))
                        and replacement.get("status") == "complete"
                        and (replacement.get("ownerSessionId"), replacement.get("startedAt"))
                        == (owner, started)
                    )
                )
            ):
                raise _ReleaseInProgress(owner=(owner, started))
            if (
                marker is None or marker[0] or data.get("status") != "active"
                or result.get("state") != "active" or result.get("scope") != "user"
                or result.get("owner") != f"worktree-manager footprint migrate:{owner}"
                or result.get("enteredAt") != started
                or result.get("authorization", {}).get("state") != "ready"
                or not notice_matches or not marker_matches
            ):
                raise ValueError("unqualified conduct maintenance")
            maintenance = (owner, started)
            maintenance_pid = result["pid"]
            deadlines.append(datetime.fromisoformat(result["expectedUntil"]).timestamp())
    elif marker is not None:
        if not marker[0] and previous.maintenance is None and awaiting_snapshot:
            raise _ReleaseInProgress()
        if (marker[0] or previous.maintenance is None or previous.marker_id != marker_id
                or previous.until is None or now >= previous.until):
            raise ValueError("maintenance has no owner proof")
        # Release removes the sidecar before this exact marker. Wait only
        # for the completion notice tied to the previously proved owner.
        maintenance = previous.maintenance
        deadlines.append(previous.until)
    fence = _fence(suite / "footprint-migration" / "fence", now)
    if fence is not None:
        if maintenance_pid is not None and fence[0][0] != maintenance_pid:
            raise ValueError("maintenance and migration fence owners disagree")
        deadlines.append(fence[1])
    until = min(deadlines) if deadlines else None
    return _Hold(maintenance, fence[0] if fence else None, until, marker_id), completion


def await_release(
    root: Path, validate: Callable[[], None], *,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    wall: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Wait only for a proved, unchanged finite owner. Expiry never clears a marker."""
    deadline = clock() + _MAX_WAIT if deadline is None else deadline
    interval = 1.0
    proof: _Hold = _Hold()
    retry_deadline: float | None = None
    snapshot_requires_notice = False
    snapshot_owner = None
    reobserved = False

    def remaining_budget(bound: float) -> float:
        remaining = bound - clock()
        return min(remaining, proof.until - wall()) if proof.until is not None else remaining

    while True:
        if remaining_budget(deadline) <= 0:
            raise ValueError("finite boot hold did not clear within its wait budget")
        validate()
        now = wall()
        try:
            current, completion = _observe(
                root, now, proof, awaiting_snapshot=snapshot_requires_notice,
            )
        except _ReleaseInProgress as release:
            reobserved = True
            if retry_deadline is None:
                retry_deadline = deadline if proof.until is not None else min(
                    deadline, clock() + _SNAPSHOT_WAIT,
                )
            if release.owner is not None:
                if snapshot_owner is not None and snapshot_owner != release.owner:
                    raise ValueError("maintenance release owner changed") from release
                snapshot_owner = release.owner
            snapshot_requires_notice |= release.maintenance and proof.maintenance is None
            remaining = remaining_budget(retry_deadline)
            if remaining <= 0:
                raise ValueError("hold snapshot did not settle") from release
            sleep(min(0.1, remaining))
            continue
        if remaining_budget(retry_deadline if retry_deadline is not None else deadline) <= 0:
            raise ValueError("hold snapshot settled outside its wait budget")
        if snapshot_requires_notice:
            observed_owner = current.maintenance or completion
            if observed_owner is None:
                # The Manager publishes completion after unlinking both files.
                # Absence never authorizes admission after a changing snapshot.
                if retry_deadline is None or (remaining := remaining_budget(retry_deadline)) <= 0:
                    raise ValueError("unconfirmed maintenance release")
                sleep(min(0.1, remaining))
                continue
            if snapshot_owner is not None and snapshot_owner != observed_owner:
                raise ValueError("unconfirmed maintenance release")
        snapshot_requires_notice, snapshot_owner, retry_deadline = False, None, None
        if (
            (proof.maintenance and current.maintenance
             and proof.maintenance != current.maintenance)
            or (proof.fence and current.fence and proof.fence != current.fence)
        ):
            raise ValueError("hold ownership changed")
        waiting_notice = proof.maintenance is not None and completion != proof.maintenance
        if current.until is None and not waiting_notice:
            return reobserved or proof.until is not None
        until = current.until if current.until is not None else proof.until
        if until is None:
            raise ValueError("maintenance completion was not proved")
        delay = min(interval, remaining_budget(deadline), until - wall())
        if delay <= 0:
            raise ValueError("finite boot hold did not clear within its wait budget")
        proof = _Hold(
            current.maintenance or (proof.maintenance if waiting_notice else None),
            current.fence or proof.fence, until, current.marker_id or proof.marker_id,
        )
        sleep(delay)
        interval = min(interval * 2, _MAX_BACKOFF)
