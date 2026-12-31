"""Pure-stdlib reader for temporary worktree-leased promoted-footprint overrides.

Kept separate from ``promoted_footprint.py`` so bootstrap/Manager callers can
resolve ``<root>/promoted-footprint-lease.json`` without external dependencies
or growing ``promoted_footprint.py`` past the module-size ceiling.
"""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import stat
import time
from typing import Any

LEASE_FILE_NAME = "promoted-footprint-lease.json"
LEASE_SCHEMA = "copilot-extensions.promoted-footprint-lease"
LEASE_VERSION = 1
OVERRIDE_FILE_NAME = "promoted-footprint-override.json"
OVERRIDE_SCHEMA = "copilot-extensions.promoted-footprint-override"
OVERRIDE_VERSION = 1
MAX_LEASE_BYTES = 65536
MAX_LEASE_TTL_SECONDS = 86400.0

_LEASE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_UTC_ISO_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z")


def _check_ordinary(path: Path, error_type: type[ValueError]) -> None:
    if ".." in path.parts:
        raise error_type("Promoted-footprint lease paths must not contain parent components")
    for candidate in reversed((path, *path.parents)):
        try:
            metadata = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(metadata.st_mode) or getattr(metadata, "st_file_attributes", 0) & 0x400:
            raise error_type(f"Promoted-footprint lease must not use linked paths: {candidate}")


def _unique_object_pairs(
    pairs: list[tuple[str, Any]], error_type: type[ValueError],
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise error_type(f"Duplicate {LEASE_FILE_NAME} field: {key}")
        result[key] = value
    return result


def _parse_utc_iso(value: Any, *, field: str, error_type: type[ValueError]) -> float:
    if not isinstance(value, str) or _UTC_ISO_RE.fullmatch(value) is None:
        raise error_type(f"{LEASE_FILE_NAME} {field} must be a UTC ISO-8601 'Z' timestamp")
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00").timestamp()
    except ValueError as error:
        raise error_type(f"{LEASE_FILE_NAME} {field} is not a valid timestamp: {error}") from error


def read_active_lease_path(
    config_root: Path,
    *,
    error_type: type[ValueError],
    now: float | None = None,
) -> Path | None:
    """Return the validated target path of an active unexpired lease, or ``None``.

    Returns ``None`` when no lease file exists OR when ``now >= expires_at`` so
    expired leases cleanly fall back to the host's standing install-source.
    Raises ``error_type`` fail-closed if the lease file is linked, oversized,
    or malformed.
    """
    lease_path = config_root / LEASE_FILE_NAME
    try:
        metadata = lease_path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    _check_ordinary(lease_path, error_type)
    if not stat.S_ISREG(metadata.st_mode):
        raise error_type(f"{LEASE_FILE_NAME} must be an ordinary regular file: {lease_path}")
    if metadata.st_size > MAX_LEASE_BYTES:
        raise error_type(f"{LEASE_FILE_NAME} exceeds its 64 KiB budget: {lease_path}")
    try:
        with lease_path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(opened.st_mode)
                or (metadata.st_dev, metadata.st_ino) != (opened.st_dev, opened.st_ino)
            ):
                raise error_type(f"{LEASE_FILE_NAME} changed during validation: {lease_path}")
            content = stream.read(MAX_LEASE_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(content) > MAX_LEASE_BYTES:
        raise error_type(f"{LEASE_FILE_NAME} exceeds its 64 KiB budget: {lease_path}")
    try:
        parsed = json.loads(
            content.decode("utf-8"),
            object_pairs_hook=lambda pairs: _unique_object_pairs(pairs, error_type),
        )
    except (UnicodeError, ValueError) as error:
        if isinstance(error, error_type):
            raise
        raise error_type(f"Invalid {LEASE_FILE_NAME}: {error}") from error
    if not isinstance(parsed, dict):
        raise error_type(f"{LEASE_FILE_NAME} must be a JSON object")
    if (
        parsed.get("schema") != LEASE_SCHEMA
        or type(parsed.get("version")) is not int
        or parsed["version"] != LEASE_VERSION
    ):
        raise error_type(f"Unsupported {LEASE_FILE_NAME} schema or version")
    lease_id = parsed.get("lease_id")
    if not isinstance(lease_id, str) or _LEASE_ID_RE.fullmatch(lease_id) is None:
        raise error_type(f"{LEASE_FILE_NAME} requires a valid lease_id")
    for required_str in ("owner_ref", "worktree_id"):
        val = parsed.get(required_str)
        if (
            not isinstance(val, str)
            or not val
            or val != val.strip()
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in val)
        ):
            raise error_type(f"{LEASE_FILE_NAME} requires a valid {required_str}")

    acquired_epoch = _parse_utc_iso(parsed.get("acquired_at"), field="acquired_at", error_type=error_type)
    expires_epoch = _parse_utc_iso(parsed.get("expires_at"), field="expires_at", error_type=error_type)
    effective_start = acquired_epoch
    raw_renewed = parsed.get("renewed_at")
    if raw_renewed is not None:
        renewed_epoch = _parse_utc_iso(raw_renewed, field="renewed_at", error_type=error_type)
        if renewed_epoch < acquired_epoch:
            raise error_type(f"{LEASE_FILE_NAME} renewed_at must not precede acquired_at")
        effective_start = renewed_epoch
    if expires_epoch <= effective_start:
        raise error_type(f"{LEASE_FILE_NAME} expires_at must be after acquisition/renewal time")
    if (expires_epoch - effective_start) > MAX_LEASE_TTL_SECONDS:
        raise error_type(
            f"{LEASE_FILE_NAME} TTL exceeds the {int(MAX_LEASE_TTL_SECONDS)}s maximum"
        )

    raw_path = parsed.get("path")
    if (
        not isinstance(raw_path, str)
        or not raw_path
        or raw_path != raw_path.strip()
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_path)
    ):
        raise error_type(f"{LEASE_FILE_NAME} requires a valid string path field")
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        raise error_type(f"{LEASE_FILE_NAME} path must resolve to an absolute path: {raw_path!r}")
    if ".." in candidate.parts:
        raise error_type("Promoted-footprint lease paths must not contain parent components")

    current = time.time() if now is None else float(now)
    if current >= expires_epoch:
        return None
    _check_ordinary(candidate, error_type)
    return candidate


def read_override_config_file(
    path: Path,
    *,
    error_type: type[ValueError],
) -> Path | None:
    """Read an override JSON file at ``path``; return ``None`` if absent (before symlink checks)."""
    try:
        metadata = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    _check_ordinary(path, error_type)
    if not stat.S_ISREG(metadata.st_mode):
        raise error_type(f"{OVERRIDE_FILE_NAME} must be an ordinary regular file: {path}")
    if metadata.st_size > MAX_LEASE_BYTES:
        raise error_type(f"{OVERRIDE_FILE_NAME} exceeds its 64 KiB budget: {path}")
    try:
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(opened.st_mode)
                or (metadata.st_dev, metadata.st_ino) != (opened.st_dev, opened.st_ino)
            ):
                raise error_type(f"{OVERRIDE_FILE_NAME} changed during validation: {path}")
            content = stream.read(MAX_LEASE_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(content) > MAX_LEASE_BYTES:
        raise error_type(f"{OVERRIDE_FILE_NAME} exceeds its 64 KiB budget: {path}")
    try:
        parsed = json.loads(
            content.decode("utf-8"),
            object_pairs_hook=lambda pairs: _unique_object_pairs(pairs, error_type),
        )
    except (UnicodeError, ValueError) as error:
        if isinstance(error, error_type):
            raise
        raise error_type(f"Invalid {OVERRIDE_FILE_NAME}: {error}") from error
    if not isinstance(parsed, dict):
        raise error_type(f"{OVERRIDE_FILE_NAME} must be a JSON object")
    if (
        parsed.get("schema") != OVERRIDE_SCHEMA
        or type(parsed.get("version")) is not int
        or parsed["version"] != OVERRIDE_VERSION
    ):
        raise error_type(f"Unsupported {OVERRIDE_FILE_NAME} schema or version")
    raw_path = parsed.get("path")
    if (
        not isinstance(raw_path, str)
        or not raw_path
        or raw_path != raw_path.strip()
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_path)
    ):
        raise error_type(f"{OVERRIDE_FILE_NAME} requires a valid string path field")
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        raise error_type(f"{OVERRIDE_FILE_NAME} promoted-footprint override must resolve to an absolute path: {raw_path!r}")
    _check_ordinary(candidate, error_type)
    return candidate
