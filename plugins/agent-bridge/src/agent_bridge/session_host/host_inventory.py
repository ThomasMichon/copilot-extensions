"""Strict host-index storage observations; no native custody or liveness claims."""

from __future__ import annotations

from dataclasses import dataclass, field, fields
import json
import math
import os
from pathlib import Path
import stat
from typing import TYPE_CHECKING, Any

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
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise HostInventoryError("Host inventory is not valid strict JSON") from exc
    if (
        type(raw) is not dict or set(raw) != {"version", "hosts"}
        or type(raw["version"]) is not int or raw["version"] != 1
        or type(raw["hosts"]) is not dict
    ):
        raise HostInventoryError("Unsupported host inventory schema")
    return raw["hosts"]


def _fields_match(row: dict[str, Any], v2: bool, v1_fields: set[str], v2_fields: set[str]) -> bool:
    """Whether ``row`` has exactly its protocol's fields.

    A v1 row may also carry every v2 field at its default (what a v1
    record holds), never a v2 value.
    """
    from . import host_record_v2

    keys = set(row)
    if v2:
        return keys == v2_fields
    return keys == v1_fields or (keys == v2_fields and all(
        host_record_v2.is_default(name, row[name]) for name in host_record_v2.V2_DEFAULTS
    ))


def read_inventory(path: Path, *, storage_only: bool = False) -> HostInventory:
    """Strictly read every record of the index at ``path``.

    A v1 row carries exactly the v1 fields. A far-side v2 launch
    (``protocol_version == 2``, :mod:`.host_record_v2`) carries the v1 and
    v2 fields, may still have no port or PIDs while ``launching``, and is
    accepted only for a ``storage_only`` read: no inventory that claims
    process custody can account for a far-side Host yet, so one fails
    closed while a v2 launch is indexed.
    """
    from . import host_record_v2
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
    v2_fields = {item.name for item in fields(HostRecord)}
    v1_fields = v2_fields - set(host_record_v2.V2_FIELD_TYPES)
    records = []
    for sid, row in sorted(hosts.items()):
        v2 = host_record_v2.is_v2_row(row)
        floor = 0 if v2 else 1
        if (
            not sid or "\0" in sid or type(row) is not dict
            or not _fields_match(row, v2, v1_fields, v2_fields)
            or row["session_id"] != sid
            or any(type(row[key]) is not int or row[key] < floor
                   for key in ("port", "host_pid", "child_pid"))
            or type(row["protocol_version"]) is not int or row["protocol_version"] < 1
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
        record = HostRecord(**row)
        if v2:
            try:
                host_record_v2.validate(record)
            except ValueError:
                raise HostInventoryError(
                    "Incomplete, unsupported or inconsistent host record",
                ) from None
        records.append(record)
    return HostInventory(True, tuple(records), _identity(opened), wire)
