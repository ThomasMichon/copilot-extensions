"""Read a physical runtime slot binding without granting installation authority."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path
from typing import Any

SHORT_RUNTIME_OWNERSHIP_FILE = ".runtime-slot-ownership.json"
_SHORT_RUNTIME_SCHEMA = "copilot-extensions.runtime-slot-ownership"
_SHORT_RUNTIME_NAME = re.compile(r"~s-[0-9a-f]{24}")
_SHORT_RUNTIME_VERSION = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._+-]{0,126}[A-Za-z0-9])?")


def short_runtime_name(version: str) -> str:
    if not _SHORT_RUNTIME_VERSION.fullmatch(version):
        raise ValueError("Invalid logical runtime version for short slot")
    return "~s-" + hashlib.sha256(version.encode("ascii")).hexdigest()[:24]


def is_short_runtime_name(name: str) -> bool:
    return _SHORT_RUNTIME_NAME.fullmatch(name.casefold()) is not None


def _short_runtime_ordinary(info: os.stat_result, mode: int) -> bool:
    return stat.S_IFMT(info.st_mode) == mode and not getattr(info, "st_file_attributes", 0) & 0x400


def _short_runtime_windows_spelling(path: str) -> str:
    if path.startswith("\\\\?\\"):
        return path
    return "\\\\?\\UNC\\" + path[2:] if path.startswith("\\\\") else "\\\\?\\" + path


def _short_runtime_native(path: Path) -> Path:
    return Path(_short_runtime_windows_spelling(os.fspath(path))) if os.name == "nt" else path


def _short_runtime_exists(path: Path) -> bool:
    try:
        _short_runtime_native(path).lstat()
    except FileNotFoundError:
        return False
    return True


def _short_runtime_stamp(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode), info.st_size, info.st_mtime_ns


def _short_runtime_unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate short runtime slot receipt field")
        result[key] = value
    return result


def read_short_runtime_version(slot: Path) -> str:
    """Validate the bounded ownership projection at the exact physical directory."""
    if not is_short_runtime_name(slot.name) or not slot.is_absolute():
        raise ValueError("Invalid physical short runtime slot name")
    for directory in (slot.parent, slot):
        if not _short_runtime_ordinary(_short_runtime_native(directory).lstat(), stat.S_IFDIR):
            raise ValueError("Short runtime slot is not an ordinary directory")
    receipt = _short_runtime_native(slot / SHORT_RUNTIME_OWNERSHIP_FILE)
    before = receipt.lstat()
    if not _short_runtime_ordinary(before, stat.S_IFREG):
        raise ValueError("Short runtime slot ownership is not an ordinary file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(receipt, flags), "rb") as stream:
        actual = os.fstat(stream.fileno())
        if _short_runtime_stamp(before) != _short_runtime_stamp(actual):
            raise ValueError("Short runtime slot ownership changed before read")
        raw = stream.read(16385)
        after = os.fstat(stream.fileno())
    named_after = receipt.lstat()
    if len(raw) > 16384 or (
        _short_runtime_stamp(before) != _short_runtime_stamp(named_after)
        or before.st_ctime_ns != named_after.st_ctime_ns
        or _short_runtime_stamp(actual) != _short_runtime_stamp(after)
        or actual.st_ctime_ns != after.st_ctime_ns
        or not _short_runtime_ordinary(named_after, stat.S_IFREG)
    ):
        raise ValueError("Short runtime slot ownership changed or exceeds its size limit")
    value = json.loads(raw, object_pairs_hook=_short_runtime_unique)
    runtime = value.get("runtime") if isinstance(value, dict) else None
    if (
        not isinstance(runtime, dict) or set(runtime) != {"version", "root"}
        or value.get("schema") != _SHORT_RUNTIME_SCHEMA
        or type(value.get("version")) is not int or value["version"] != 1
        or not isinstance(runtime["version"], str) or short_runtime_name(runtime["version"]) != slot.name
        or not isinstance(runtime["root"], str)
        or not Path(runtime["root"]).is_absolute() or ".." in Path(runtime["root"]).parts
        or _short_runtime_native(Path(runtime["root"])) != _short_runtime_native(slot)
    ):
        raise ValueError("Short runtime slot ownership does not match the physical slot")
    return runtime["version"]


def find_short_runtime_slot(versions: Path, version: str) -> Path | None:
    """Do not scan directories or choose between two owners of one identity."""
    if not _SHORT_RUNTIME_VERSION.fullmatch(version):
        return None
    slot = versions / short_runtime_name(version)
    if not _short_runtime_exists(slot):
        return None
    if _short_runtime_exists(versions / version) or read_short_runtime_version(slot) != version:
        raise ValueError("Short runtime slot ownership conflicts with the requested version")
    return slot


def short_runtime_version_for_selection(slot: Path) -> str:
    """Unusable short evidence is a refusal, not an absent legacy candidate."""
    try:
        version = read_short_runtime_version(slot)
        if _short_runtime_exists(slot.parent / version):
            raise ValueError("Short runtime slot ownership conflicts with a legacy slot")
        return version
    except OSError as error:
        raise ValueError("Short runtime slot ownership is unreadable") from error
