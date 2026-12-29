"""The Host index record and how a stored row decodes into one.

:class:`HostRecord` is how to reach the Session Host that owns one
session's child; :func:`_decode_record` is the one strict reader of a
stored row. :mod:`.host_index` holds the locked, durable map of these
records and re-exports the public names here. This module imports nothing
from it, so any module can use a record without the store.
"""

from __future__ import annotations

import json
import math
import os
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import host_record_v2
from .host_inventory import MAX_PID, mesh_markers_disagree

__all__ = ["HostIndexFenceError", "HostRecord", "is_retiring", "launch_identity"]


_LAUNCH_FIELDS = (
    "session_id", "nonce", "host_pid", "child_pid", "created_at", "boundary", "launch_id",
)


def launch_identity(record: object) -> tuple[object, ...] | None:
    """The fields that tell one Host launch of a session from another (``None``: no record)."""
    if record is None:
        return None
    return tuple(getattr(record, name, None) for name in _LAUNCH_FIELDS)


def _same_local_retirement(current: HostRecord | None, expected: HostRecord | None) -> bool:
    if current is None or expected is None or current.boundary != "local" or expected.boundary != "local":
        return False
    fields = ("host_process_start", "child_process_start", "host_group_leader", "hosted_transport")
    return (
        (current.owner_generation, current.owner_pid) == (expected.owner_generation, expected.owner_pid)
        and all(current.extra.get(key) == expected.extra.get(key) for key in fields)
    )


# Bridge-side facts about a launch that a record rebuilt from its far side
# cannot know. A same-launch recovery keeps them; only an explicit value in
# the replacement changes one: how the launch was started, a stop the
# bridge owes it and the runtime (container or CodeSpace) it was pinned to
# at launch. A manual permission posture never loosens for its launch.
_LAUNCH_POSTURE = ("manual_permissions", "pending_stop", "runtime_identity")


def _launch_posture_kept(current: HostRecord, replacement: HostRecord) -> dict[str, Any]:
    """``replacement``'s extra, keeping ``current``'s launch posture for the same launch.

    A remote recovery rebuilds the record of the launch it found, which
    cannot know how that launch was started or which runtime it was pinned
    to; a different launch (another nonce, or none) keeps its own. A launch
    once recorded manual stays manual, so a later callback-free reattach
    never auto-approves it.
    """
    extra = dict(replacement.extra)
    if current.nonce and current.nonce == replacement.nonce:
        for key in _LAUNCH_POSTURE:
            if key in current.extra:
                extra.setdefault(key, current.extra[key])
        if current.extra.get("manual_permissions") is True:
            extra["manual_permissions"] = True
        if current.extra.get("unreapable") is True:
            extra["unreapable"] = True  # unknown work in this launch stays protected
    return extra


def is_unreapable(rec: object) -> bool:
    """Whether ``rec``'s launch must never be reaped automatically."""
    extra = getattr(rec, "extra", None)
    return isinstance(extra, dict) and extra.get("unreapable") is True


def is_retiring(rec: object) -> bool:
    """Whether ``rec`` carries a committed reap decision.

    A local launch keeps it until its processes have exited; a remote one
    until its far-side stop is confirmed (see ``session_host_retirement``).
    The marker is not part of :func:`launch_identity`: a recovery can rebuild
    the same launch, so the commit-time fence compares it separately: no
    replacement may clear it, and only a removal bound to that launch that
    declares its verified stop (``confirmed_stop``) may delete the record.
    """
    extra = getattr(rec, "extra", None)
    return isinstance(extra, dict) and extra.get("retiring") is True


class HostIndexFenceError(RuntimeError):
    """A launch-fenced index mutation was not admitted; nothing was changed.

    ``reason`` is one of ``lock`` (the cross-process lock timed out),
    ``read`` (fresh durable state could not be read), ``superseded`` (the
    expected launch is no longer indexed), ``reserved`` (a far-side v2
    reservation found another launch for the session), ``retiring`` (the indexed launch
    carries a committed retirement that neither a replacement may clear nor
    anything but its confirmed stop may remove) or ``flush`` (the durable
    write failed). ``current`` is the durable record that refused a
    ``superseded`` or ``retiring`` mutation (``None`` when absent or not
    read), so a caller can tell a standing retirement from a replacement.
    The message is value-free.
    """

    def __init__(self, reason: str, current: HostRecord | None = None) -> None:
        super().__init__(f"Session Host index fence not admitted ({reason})")
        self.reason = reason
        self.current = current


@dataclass
class HostRecord:
    """How to reach the Session Host that owns one session's child."""

    session_id: str
    port: int
    host_pid: int
    child_pid: int
    host_version: str = ""
    protocol_version: int = 1
    state_file: str = ""
    created_at: float = 0.0
    resume_on_reattach: bool = False
    # Connect-auth nonce to present on ATTACH (empty == unsecured legacy host).
    nonce: str = ""
    # Which boundary the host lives across -- decides how the endpoint is
    # re-pointed on reattach (local: direct loopback, no-op; ssh/codespace:
    # re-establish the forward). Local is the only P2a boundary.
    boundary: str = "local"
    # For a remote (ssh/codespace) boundary, how to rebuild the frontend -L
    # forward and any dedicated -R relay supervisors from ssh-manager ALONE after
    # a frontend restart -- no live Spawner, no agent-codespaces import. Empty
    # for a local host. See
    # ``session_host.endpoints``.
    endpoint: dict[str, Any] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)
    # Generation-scoped ownership claim (effort
    # agent-bridge-unified-zdd-cutover, Phase 2): which agent-bridge daemon
    # *generation* currently owns this session-host record, and the pid to
    # probe for that generation's liveness. This is the frontend daemon's own
    # pid, never the session-host child's -- ``host_pid``/``child_pid`` above
    # already track the child; this pair tracks which daemon instance may
    # hand it off. Empty/zero means "never claimed" (a record from before
    # this field existed, or one a generation registered but has not yet
    # explicitly claimed) -- ``zdd.claims.is_recoverable`` treats that the
    # same as a claim whose owner is dead: free for the taking, no live
    # handshake required.
    owner_generation: str = ""
    owner_pid: int = 0
    # Far-side Session Host v2 (``protocol_version == 2``; design section 11,
    # :mod:`.host_record_v2`). A v1 record keeps every default, and its row
    # omits them (:func:`.host_record_v2.record_wire`). ``launch_secret`` is
    # the handshake key: it lives only in this 0600 file, never in a repr,
    # argv, environment or log.
    launch_id: str = ""
    launch_secret: str = field(default="", repr=False)
    launch_state: str = ""
    instance: dict[str, Any] = field(default_factory=dict)
    instance_scope: str = ""
    runtime_identity: dict[str, Any] = field(default_factory=dict)
    p3_eligible: bool = False
    fence_token: str = ""
    host_start_ticks: int = 0
    host_sid: int = 0
    host_generation: str = ""

    @classmethod
    def from_state_file(cls, session_id: str, state_file: str | os.PathLike[str],
                        host_version: str = "") -> HostRecord:
        """Build a record from the JSON the launcher's ``run_host`` wrote."""
        data = json.loads(Path(state_file).read_text())
        recorded_session = str(data.get("session_id") or session_id)
        if recorded_session != session_id:
            raise ValueError(
                f"state file session mismatch: {recorded_session} != {session_id}"
            )
        return cls(
            session_id=session_id,
            port=int(data["port"]),
            host_pid=int(data.get("host_pid", data["pid"])),
            child_pid=int(data["child_pid"]),
            host_version=host_version or str(data.get("host_version") or ""),
            protocol_version=int(data.get("protocol_version", 1)),
            state_file=str(state_file),
            created_at=float(data.get("created_at") or 0.0),
            nonce=str(data.get("nonce") or ""),
            extra={
                "child_executable": str(data.get("child_executable") or ""),
                "cwd": str(data.get("cwd") or ""),
            },
        )


# The JSON types each supplied field must carry (``bool`` is never an ``int``
# here). An absent field takes its legacy default; a field this build does
# not know makes the row undecodable.
_FIELD_TYPES: dict[str, tuple[type, ...]] = {
    "session_id": (str,), "port": (int,), "host_pid": (int,), "child_pid": (int,),
    "host_version": (str,), "protocol_version": (int,), "state_file": (str,),
    "created_at": (int, float), "resume_on_reattach": (bool,), "nonce": (str,),
    "boundary": (str,), "endpoint": (dict,), "extra": (dict,),
    "owner_generation": (str,), "owner_pid": (int,),
    **host_record_v2.V2_FIELD_TYPES,
}
_REQUIRED_FIELDS = ("session_id", "port", "host_pid", "child_pid")
# ``extra`` entries a launch fence or reap acts on: process identities, how
# to signal them and the committed reap decision.
_EXTRA_TYPES: dict[str, tuple[type, ...]] = {
    "host_process_start": (str, type(None)),
    "child_process_start": (str, type(None)),
    "retiring": (bool,),
    "host_group_leader": (bool,),
    "elevated": (bool,),
    "pending_stop": (bool,),
    "unreapable": (bool,),
}
_PID_FIELDS = ("host_pid", "child_pid", "owner_pid")


def _decode_record(sid: str, rec: object, *, v2: bool = False) -> HostRecord | None:
    """``rec`` as the launch filed under ``sid``, or ``None`` when it is not one.

    Every supplied field must carry its annotated JSON type (a ``bool`` is
    not an ``int``), pids and ports must be in range (a zero port is a
    supported placeholder), ``created_at`` finite, and the fenced ``extra``
    entries well typed; the embedded ``session_id`` must name ``sid``, and
    the boundary and endpoint ``kind`` must agree on whether it is a mesh
    SSH launch (:func:`.mesh_markers_disagree`), so no reader dials or
    signals a far-side Host's ports and pids on this machine.
    Dataclass construction checks none of this, and a row that decodes
    with a wrong type only fails later, at a reattach that then looks like
    an ordinary failed attach. Total: a check that raises (an integer too
    large for a float, say) leaves the row undecodable instead of escaping
    the index read.

    A far-side v2 launch (``protocol_version == 2``) decodes only for a
    ``v2`` reader, and only complete and valid
    (:func:`.host_record_v2.validate`); every other reader keeps it as an
    undecodable row, so the cache, reattach, prune and every v1 fence see
    it as a launch they cannot read and fail closed. A row of any other
    protocol carrying a v2 field with a value other than its default is
    undecodable to every reader (a default is what a v1 record holds, and
    is dropped again on the next flush).
    """
    try:
        return _checked_record(sid, rec, v2=v2)
    except Exception:  # noqa: BLE001 -- any failed check is an undecodable row
        return None


def _checked_record(sid: str, rec: object, *, v2: bool = False) -> HostRecord | None:
    if type(rec) is not dict or not all(key in rec for key in _REQUIRED_FIELDS):
        return None
    if host_record_v2.is_v2_row(rec):
        if not v2 or not all(key in rec for key in host_record_v2.V2_FIELD_TYPES):
            return None
    elif any(
        not host_record_v2.is_default(key, value) for key, value in rec.items()
        if key in host_record_v2.V2_DEFAULTS
    ):
        return None
    for key, value in rec.items():
        types = _FIELD_TYPES.get(key)
        if types is None or type(value) not in types:
            return None
        if type(value) is int and value < 0:
            return None
    extra = rec.get("extra", {})
    if any(
        key in extra and type(extra[key]) not in types for key, types in _EXTRA_TYPES.items()
    ):
        return None
    if (
        rec["session_id"] != sid or rec["port"] > 65535
        or any(rec.get(key, 0) > MAX_PID for key in _PID_FIELDS)
        or not math.isfinite(rec.get("created_at", 0.0))
        or mesh_markers_disagree(rec.get("boundary", "local"), rec.get("endpoint", {}))
    ):
        return None
    record = HostRecord(**rec)
    if host_record_v2.is_v2(record):
        host_record_v2.validate(record)
    return record


def _published(
    records: dict[str, HostRecord], undecodable: dict[str, Any],
) -> tuple[dict[str, HostRecord], dict[str, Any]]:
    """Split far-side v2 launches out of a map before it reaches the cache.

    The cache, reattach, prune and every v1 fence must never see a v2
    launch as a record (:func:`_decode_record`); its wire row is kept with
    the undecodable rows instead, so it still survives every flush.
    """
    kept: dict[str, HostRecord] = {}
    rows = dict(undecodable)
    for sid, record in records.items():
        if host_record_v2.is_v2(record):
            rows[sid] = host_record_v2.record_wire(record)
        else:
            kept[sid] = record
    return kept, rows


def _private_root(directory: Path) -> None:
    """Make the index root private to its owner (0700) on POSIX.

    A far-side v2 launch journals its secret in the index (design I3). The
    file is already 0600; an existing root this user owns with group or
    other access is tightened, one owned by anyone else is refused.
    """
    if sys.platform == "win32":
        return
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError("Session Host index root is not a directory")
    if stat.S_IMODE(info.st_mode) & 0o077:
        if info.st_uid != os.geteuid():
            raise PermissionError("Session Host index root is not private")
        os.chmod(directory, stat.S_IMODE(info.st_mode) & 0o700)


def _create_root(directory: Path) -> bool:
    """Create the index root (0700) and its missing ancestors; whether this call made the root.

    Each directory that was missing is published before this returns -- its
    parent fsynced, deepest first, one a concurrent provisioner made too --
    so a power loss cannot drop the root, and a launch journalled in it,
    after the far side ran (design I5). An existing root is left as it is.
    """
    missing: list[Path] = []
    path = directory
    while not path.is_dir():
        if os.path.lexists(path) or path.parent == path:
            raise NotADirectoryError("Session Host index root is not a directory")
        missing.append(path)
        path = path.parent
    created = False
    for path in reversed(missing):
        try:
            os.mkdir(path, 0o700 if path == directory else 0o777)
        except FileExistsError:
            if not path.is_dir():
                raise
        else:
            created = created or path == directory
    if os.name == "posix":
        for path in missing:
            parent_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
    return created
