"""Strict host-index storage observations; no native custody or liveness claims."""

from __future__ import annotations

from dataclasses import dataclass, field, fields
import json
import math
import os
from pathlib import Path
import stat
from typing import TYPE_CHECKING

from .unchained import raise_unchained

if TYPE_CHECKING:
    from .host_index import HostRecord

MAX_INDEX_BYTES = 16 * 1024 * 1024
# The largest pid any supported OS issues (a signed 32-bit ``pid_t``); a larger
# one overflows every process call that would check or signal it.
MAX_PID = 2**31 - 1


class HostInventoryError(ValueError):
    """The existing host index cannot be completely and safely observed."""


@dataclass(frozen=True)
class HostInventory:
    present: bool
    records: tuple[HostRecord, ...] = field(repr=False)
    file_identity: tuple[int, ...] | None
    _wire: bytes | None = field(repr=False)
    native_custody_verified: bool = field(default=False, init=False)

    @property
    def storage_complete(self) -> bool:
        return self.present


def plain_parents(path: Path) -> None:
    for parent in (path.parent, *path.parent.parents):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise HostInventoryError("Host inventory parent is not an ordinary directory")


def _identity(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise HostInventoryError("Duplicate host inventory field")
        result[key] = value
    return result


def _invalid_constant(value: str) -> None:
    raise HostInventoryError(f"Nonfinite host inventory value: {value}")


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise HostInventoryError("Nonfinite host inventory float")
    return number


def _finite(number: float) -> bool:
    try:
        return math.isfinite(number)
    except OverflowError:  # an integer too large for a float
        return False


def mesh_markers_disagree(boundary: object, endpoint: object) -> bool:
    """Whether exactly one of a row's two mesh SSH markers says ``ssh``.

    A mesh Session Host launch records ``boundary == "ssh"`` and an ``ssh``
    endpoint ``kind`` together, and no other launch carries either. Readers
    choose how to reach or reap a Host from the boundary (a ``local`` one is
    dialled and signalled on this machine), so a row with only one marker is
    not a launch this build wrote and is never decoded as one.
    """
    kind = endpoint.get("kind") if type(endpoint) is dict else None
    return (boundary == "ssh") != (kind == "ssh")


def strict_index_hosts(wire: bytes) -> dict[str, object]:
    """The ``hosts`` map of ``wire`` read as an exact version-1 Host index envelope.

    The one JSON reading every Host index reader shares. ``json`` keeps the
    last of a repeated key, so a duplicate at any depth (envelope, ``hosts``
    map, record, ``extra``) could hide a live launch; it, a non-finite
    number, a version that is not exactly the integer ``1`` (``true`` and
    ``1.0`` compare equal to it) and any other envelope field are unknown
    storage, raised as :class:`HostInventoryError` (a ``ValueError``).
    """
    try:
        raw = json.loads(
            wire.decode("utf-8"), object_pairs_hook=_unique,
            parse_constant=_invalid_constant, parse_float=_finite_float,
        )
    except (ValueError, UnicodeError, RecursionError):
        raise_unchained(HostInventoryError("Host inventory is not valid strict JSON"))
    if (
        type(raw) is not dict or set(raw) != {"version", "hosts"}
        or type(raw["version"]) is not int or raw["version"] != 1
        or type(raw["hosts"]) is not dict
    ):
        raise HostInventoryError("Unsupported host inventory schema")
    return raw["hosts"]


def read_inventory(path: Path, *, storage_only: bool = False) -> HostInventory:
    from .host_index import HostRecord

    plain_parents(path)
    try:
        named = path.lstat()
    except FileNotFoundError:
        return HostInventory(False, (), None, None)
    if (
        not stat.S_ISREG(named.st_mode) or named.st_nlink != 1
        or getattr(named, "st_file_attributes", 0) & 0x400
    ):
        raise HostInventoryError("Host inventory must be a single-link ordinary file")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if _identity(opened) != _identity(named) or opened.st_nlink != 1:
            raise HostInventoryError("Host inventory changed before reading")
        wire = stream.read(MAX_INDEX_BYTES + 1)
        final = os.fstat(stream.fileno())
        if (
            len(wire) > MAX_INDEX_BYTES or len(wire) != opened.st_size
            or _identity(final) != _identity(opened)
            or _identity(path.lstat()) != _identity(opened)
        ):
            raise HostInventoryError("Host inventory changed or exceeds its bound")
    hosts = strict_index_hosts(wire)
    expected = {item.name for item in fields(HostRecord)}
    records = []
    for sid, row in sorted(hosts.items()):
        if (
            not sid or "\0" in sid or type(row) is not dict or set(row) != expected
            or row["session_id"] != sid
            or any(type(row[key]) is not int or row[key] < 1
                   for key in ("port", "host_pid", "child_pid", "protocol_version"))
            or row["port"] > 65535 or (not storage_only and row["protocol_version"] != 1)
            or type(row["owner_pid"]) is not int or row["owner_pid"] < 0
            or any(row[key] > MAX_PID for key in ("host_pid", "child_pid", "owner_pid"))
            or type(row["created_at"]) not in (int, float)
            or not _finite(row["created_at"]) or row["created_at"] < 0
            or type(row["resume_on_reattach"]) is not bool
            or any(type(row[key]) is not dict for key in ("endpoint", "extra"))
            or any(type(row[key]) is not str or "\0" in row[key] for key in (
                "session_id", "host_version", "state_file", "nonce", "boundary", "owner_generation",
            ))
            or mesh_markers_disagree(row["boundary"], row["endpoint"])
        ):
            raise HostInventoryError("Incomplete, unsupported or inconsistent host record")
        records.append(HostRecord(**row))
    return HostInventory(True, tuple(records), _identity(opened), wire)
