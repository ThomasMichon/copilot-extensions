"""Temporary, time-bounded worktree-leased local promoted-footprint override support.

Stores a single-holder, TTL-capped (<= 24 hours) lease in
``<suite-root>/promoted-footprint-lease.json`` (default ``~/.copilot-extensions``)
without modifying the host's standing ``promoted-footprint-override.json``.

Once ``now >= expires_at`` (or the lease is released), active-lease resolution
returns ``None`` so subsequent updates and overlay refreshes automatically
reconverge onto the machine's standing install-source.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import time
from collections.abc import Iterator
from typing import Any

LEASE_FILE_NAME = "promoted-footprint-lease.json"
LEASE_LOCK_NAME = "promoted-footprint-lease.lock"
LEASE_SCHEMA = "copilot-extensions.promoted-footprint-lease"
LEASE_VERSION = 1
MAX_LEASE_BYTES = 65536
MAX_LEASE_TTL_SECONDS = 86400.0
DEFAULT_LEASE_TTL_SECONDS = 14400.0
WORKTREE_FOOTPRINTS_DIR = "worktree-footprints"

_SHA40 = re.compile(r"[0-9a-f]{40}")
_LEASE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_UTC_ISO_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z")


class PromotedLeaseError(ValueError):
    """Raised when a promoted-footprint lease record is malformed or violates bounds."""


def default_lease_root() -> Path:
    """Return the default suite root storing promoted-footprint overrides and leases."""
    return Path.home() / ".copilot-extensions"


def _is_linked(info: os.stat_result) -> bool:
    return bool(stat.S_ISLNK(info.st_mode) or (getattr(info, "st_file_attributes", 0) & 0x400))


def _check_ordinary(path: Path) -> None:
    if ".." in path.parts:
        raise PromotedLeaseError("Promoted-footprint lease paths must not traverse parents")
    for candidate in reversed((path, *path.parents)):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if _is_linked(info):
            raise PromotedLeaseError(
                f"Promoted-footprint lease must not traverse linked paths: {candidate}"
            )


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise PromotedLeaseError(f"Duplicate JSON field in {LEASE_FILE_NAME}: {key}")
        result[key] = value
    return result


def format_utc_iso_timestamp(epoch: float) -> str:
    """Format a finite POSIX timestamp as canonical UTC ISO-8601 (``YYYY-MM-DDTHH:MM:SSZ``)."""
    if not isinstance(epoch, (int, float)) or isinstance(epoch, bool) or not math.isfinite(epoch):
        raise PromotedLeaseError(f"Invalid timestamp epoch: {epoch!r}")
    dt = datetime.fromtimestamp(float(epoch), tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc_iso_timestamp(value: Any, *, field: str) -> tuple[str, float]:
    """Parse a strict UTC ``...Z`` ISO-8601 timestamp into ``(raw_str, epoch_seconds)``."""
    if not isinstance(value, str) or _UTC_ISO_RE.fullmatch(value) is None:
        raise PromotedLeaseError(f"{LEASE_FILE_NAME} {field} must be a UTC ISO-8601 'Z' timestamp")
    try:
        dt = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise PromotedLeaseError(f"{LEASE_FILE_NAME} {field} is not a valid timestamp: {exc}") from exc
    return value, dt.timestamp()


def _validate_clean_string(value: Any, *, field: str, max_len: int = 512) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > max_len
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
    ):
        raise PromotedLeaseError(
            f"{LEASE_FILE_NAME} {field} must be a nonempty string without control characters"
        )
    return value


def _parse_abs_path(raw: Any, *, field: str, check_fs: bool = True) -> Path:
    text = _validate_clean_string(raw, field=field, max_len=4096)
    candidate = Path(text).expanduser()
    if not candidate.is_absolute():
        raise PromotedLeaseError(
            f"{LEASE_FILE_NAME} {field} must resolve to an absolute path: {text!r}"
        )
    if ".." in candidate.parts:
        raise PromotedLeaseError("Promoted-footprint lease paths must not traverse parents")
    if check_fs:
        _check_ordinary(candidate)
    return candidate


@dataclass(frozen=True)
class PromotedFootprintLease:
    """Validated worktree-owned temporary promoted-footprint lease."""

    lease_id: str
    path: Path
    owner_ref: str
    worktree_id: str
    acquired_at: str
    expires_at: str
    acquired_at_epoch: float
    expires_at_epoch: float
    revision: str | None = None
    renewed_at: str | None = None
    worktree_path: str | None = None
    source_commit: str | None = None
    reason: str | None = None

    def is_expired(self, *, now: float | None = None) -> bool:
        current = time.time() if now is None else float(now)
        return current >= self.expires_at_epoch

    def remaining_seconds(self, *, now: float | None = None) -> float:
        current = time.time() if now is None else float(now)
        return max(0.0, self.expires_at_epoch - current)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": LEASE_SCHEMA,
            "version": LEASE_VERSION,
            "lease_id": self.lease_id,
            "path": str(self.path),
            "owner_ref": self.owner_ref,
            "worktree_id": self.worktree_id,
            "acquired_at": self.acquired_at,
            "expires_at": self.expires_at,
        }
        if self.revision is not None:
            payload["revision"] = self.revision
        if self.renewed_at is not None:
            payload["renewed_at"] = self.renewed_at
        if self.worktree_path is not None:
            payload["worktree_path"] = self.worktree_path
        if self.source_commit is not None:
            payload["source_commit"] = self.source_commit
        if self.reason is not None:
            payload["reason"] = self.reason
        return payload


def _parse_lease_dict(
    parsed: dict[str, Any], *, now: float | None = None, check_target_fs: bool = True,
) -> PromotedFootprintLease:
    if (
        parsed.get("schema") != LEASE_SCHEMA
        or type(parsed.get("version")) is not int
        or parsed["version"] != LEASE_VERSION
    ):
        raise PromotedLeaseError(f"Unsupported {LEASE_FILE_NAME} schema or version")
    lease_id = parsed.get("lease_id")
    if not isinstance(lease_id, str) or _LEASE_ID_RE.fullmatch(lease_id) is None:
        raise PromotedLeaseError(f"{LEASE_FILE_NAME} requires a valid lease_id")
    owner_ref = _validate_clean_string(parsed.get("owner_ref"), field="owner_ref")
    worktree_id = _validate_clean_string(parsed.get("worktree_id"), field="worktree_id", max_len=256)
    acquired_at, acquired_epoch = parse_utc_iso_timestamp(parsed.get("acquired_at"), field="acquired_at")
    expires_at, expires_epoch = parse_utc_iso_timestamp(parsed.get("expires_at"), field="expires_at")

    renewed_at: str | None = None
    effective_start_epoch = acquired_epoch
    raw_renewed = parsed.get("renewed_at")
    if raw_renewed is not None:
        renewed_at, renewed_epoch = parse_utc_iso_timestamp(raw_renewed, field="renewed_at")
        if renewed_epoch < acquired_epoch:
            raise PromotedLeaseError(f"{LEASE_FILE_NAME} renewed_at must not precede acquired_at")
        effective_start_epoch = renewed_epoch

    if expires_epoch <= effective_start_epoch:
        raise PromotedLeaseError(f"{LEASE_FILE_NAME} expires_at must be after acquisition/renewal time")
    if (expires_epoch - effective_start_epoch) > MAX_LEASE_TTL_SECONDS:
        raise PromotedLeaseError(
            f"{LEASE_FILE_NAME} TTL exceeds the {int(MAX_LEASE_TTL_SECONDS)}s maximum"
        )

    current = time.time() if now is None else float(now)
    # Skip filesystem inspection on retired targets of already-expired leases so fallback
    # and release still work cleanly if an expired staging path was replaced or linked.
    path = _parse_abs_path(
        parsed.get("path"), field="path", check_fs=(check_target_fs and current < expires_epoch),
    )

    revision: str | None = None
    raw_revision = parsed.get("revision")
    if raw_revision is not None:
        if not isinstance(raw_revision, str) or _LEASE_ID_RE.fullmatch(raw_revision) is None:
            raise PromotedLeaseError(f"{LEASE_FILE_NAME} revision must be a valid token")
        revision = raw_revision

    worktree_path: str | None = None
    raw_wt_path = parsed.get("worktree_path")
    if raw_wt_path is not None:
        worktree_path = _validate_clean_string(raw_wt_path, field="worktree_path", max_len=4096)

    source_commit: str | None = None
    raw_commit = parsed.get("source_commit")
    if raw_commit is not None:
        if not isinstance(raw_commit, str) or _SHA40.fullmatch(raw_commit) is None:
            raise PromotedLeaseError(f"{LEASE_FILE_NAME} source_commit must be a 40-char hex SHA")
        source_commit = raw_commit

    reason: str | None = None
    raw_reason = parsed.get("reason")
    if raw_reason is not None and raw_reason != "":
        reason = _validate_clean_string(raw_reason, field="reason", max_len=512)

    return PromotedFootprintLease(
        lease_id=lease_id,
        path=path,
        owner_ref=owner_ref,
        worktree_id=worktree_id,
        acquired_at=acquired_at,
        expires_at=expires_at,
        acquired_at_epoch=acquired_epoch,
        expires_at_epoch=expires_epoch,
        revision=revision,
        renewed_at=renewed_at,
        worktree_path=worktree_path,
        source_commit=source_commit,
        reason=reason,
    )


def _read_ordinary_lease_json(path: Path) -> dict[str, Any] | None:
    try:
        info = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise PromotedLeaseError(f"Cannot inspect {LEASE_FILE_NAME} at {path}: {exc}") from exc
    _check_ordinary(path)
    if not stat.S_ISREG(info.st_mode):
        raise PromotedLeaseError(f"{LEASE_FILE_NAME} must be an ordinary regular file: {path}")
    if info.st_size > MAX_LEASE_BYTES:
        raise PromotedLeaseError(f"{LEASE_FILE_NAME} exceeds its {MAX_LEASE_BYTES}-byte budget: {path}")
    try:
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(opened.st_mode)
                or (info.st_dev, info.st_ino) != (opened.st_dev, opened.st_ino)
            ):
                raise PromotedLeaseError(f"{LEASE_FILE_NAME} changed during validation: {path}")
            content = stream.read(MAX_LEASE_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(content) > MAX_LEASE_BYTES:
        raise PromotedLeaseError(f"{LEASE_FILE_NAME} exceeds its {MAX_LEASE_BYTES}-byte budget: {path}")
    try:
        parsed = json.loads(content.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (UnicodeError, ValueError) as exc:
        raise PromotedLeaseError(f"Invalid {LEASE_FILE_NAME}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise PromotedLeaseError(f"{LEASE_FILE_NAME} must be a JSON object")
    return parsed


def lease_file_path(root: Path | None = None) -> Path:
    """Return ``<root>/promoted-footprint-lease.json``."""
    base = default_lease_root() if root is None else Path(root)
    return base / LEASE_FILE_NAME


def default_staging_dir(worktree_id: str, *, root: Path | None = None) -> Path:
    """Return the default isolated staging footprint path for ``worktree_id``."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", worktree_id.strip()).strip(".-")
    if not safe:
        raise PromotedLeaseError(f"Invalid worktree_id for staging path: {worktree_id!r}")
    base = default_lease_root() if root is None else Path(root)
    return base / WORKTREE_FOOTPRINTS_DIR / safe[:80]


def read_promoted_footprint_lease(
    root: Path | None = None, *, now: float | None = None,
) -> PromotedFootprintLease | None:
    """Read and validate ``<root>/promoted-footprint-lease.json`` (including expired leases).

    Returns ``None`` when no lease file exists; raises :class:`PromotedLeaseError`
    fail-closed if the file is symlinked, oversized, or malformed.
    """
    parsed = _read_ordinary_lease_json(lease_file_path(root))
    if parsed is None:
        return None
    return _parse_lease_dict(parsed, now=now)


def active_promoted_footprint_lease(
    root: Path | None = None,
    *,
    now: float | None = None,
) -> PromotedFootprintLease | None:
    """Return the active, unexpired lease under ``root``, or ``None`` if absent or expired."""
    lease = read_promoted_footprint_lease(root, now=now)
    if lease is None or lease.is_expired(now=now):
        return None
    return lease


def active_promoted_lease_root_best_effort(
    root: Path | None = None,
    *,
    now: float | None = None,
) -> Path | None:
    """Best-effort, FIFO-safe extraction of an active unexpired lease's footprint path."""
    try:
        lease = active_promoted_footprint_lease(root, now=now)
    except (PromotedLeaseError, OSError):
        return None
    if lease is None:
        return None
    try:
        return lease.path.resolve(strict=False)
    except OSError:
        return None


def validate_lease_ttl(ttl_seconds: float) -> float:
    """Validate that ``ttl_seconds`` is finite and in ``(0, MAX_LEASE_TTL_SECONDS]``."""
    if (
        isinstance(ttl_seconds, bool)
        or not isinstance(ttl_seconds, (int, float))
        or not math.isfinite(ttl_seconds)
        or ttl_seconds <= 0.0
        or ttl_seconds > MAX_LEASE_TTL_SECONDS
    ):
        raise PromotedLeaseError(
            f"Lease TTL must be > 0 and <= {int(MAX_LEASE_TTL_SECONDS)} seconds (24h): {ttl_seconds!r}"
        )
    return float(ttl_seconds)


@contextmanager
def lease_lock(root: Path | None = None, *, timeout: float = 10.0) -> Iterator[Path]:
    """Acquire an exclusive cross-platform lock on ``<root>/promoted-footprint-lease.lock``."""
    base = default_lease_root() if root is None else Path(root)
    _check_ordinary(base)
    base.mkdir(parents=True, exist_ok=True)
    lock_path = base / LEASE_LOCK_NAME
    _check_ordinary(lock_path)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(lock_path), flags, 0o600)
    locked = False
    deadline = time.monotonic() + max(0.1, float(timeout))
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"0")
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for lease lock {lock_path}: {exc}") from exc
                    time.sleep(0.05)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError as exc:
                    if exc.errno not in {errno.EACCES, errno.EAGAIN} or time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for lease lock {lock_path}: {exc}") from exc
                    time.sleep(0.05)
        yield lock_path
    finally:
        if locked:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _atomic_write_lease_file(base: Path, validated: PromotedFootprintLease) -> PromotedFootprintLease:
    _check_ordinary(base)
    base.mkdir(parents=True, exist_ok=True)
    target = base / LEASE_FILE_NAME
    _check_ordinary(target)
    nonce = secrets.token_hex(6)
    temp_path = base / f".{LEASE_FILE_NAME}.{os.getpid()}.{nonce}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    raw_bytes = (json.dumps(validated.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(str(temp_path), flags, 0o600)
    try:
        try:
            view = memoryview(raw_bytes)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError(f"Short write persisting {LEASE_FILE_NAME}")
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(str(temp_path), str(target))
    except Exception:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return validated


def restore_promoted_footprint_lease(
    lease: PromotedFootprintLease,
    *,
    root: Path | None = None,
) -> PromotedFootprintLease:
    """Atomically restore an exact prior lease snapshot (caller must hold :func:`lease_lock`)."""
    base = default_lease_root() if root is None else Path(root)
    validated = _parse_lease_dict(lease.to_dict())
    return _atomic_write_lease_file(base, validated)


def write_promoted_footprint_lease(
    *,
    path: Path,
    owner_ref: str,
    worktree_id: str,
    ttl_seconds: float = DEFAULT_LEASE_TTL_SECONDS,
    root: Path | None = None,
    lease_id: str | None = None,
    acquired_at: str | None = None,
    worktree_path: str | None = None,
    source_commit: str | None = None,
    reason: str | None = None,
    now: float | None = None,
) -> PromotedFootprintLease:
    """Atomically write ``<root>/promoted-footprint-lease.json`` (caller should hold :func:`lease_lock`)."""
    ttl = validate_lease_ttl(ttl_seconds)
    base = default_lease_root() if root is None else Path(root)

    current = time.time() if now is None else float(now)
    # Truncate to whole seconds so expires_epoch - effective_start_epoch stays <= MAX_LEASE_TTL_SECONDS
    # after ISO-8601 formatting.
    now_sec = math.floor(current)
    now_iso = format_utc_iso_timestamp(now_sec)
    expires_iso = format_utc_iso_timestamp(now_sec + math.floor(ttl))
    if expires_iso == now_iso:
        expires_iso = format_utc_iso_timestamp(now_sec + 1)

    is_renewal = acquired_at is not None
    eff_acquired = acquired_at if is_renewal else now_iso
    eff_renewed = now_iso if is_renewal else None
    eff_id = lease_id if lease_id is not None else secrets.token_hex(8)

    candidate_dict: dict[str, Any] = {
        "schema": LEASE_SCHEMA,
        "version": LEASE_VERSION,
        "lease_id": eff_id,
        "revision": secrets.token_hex(8),
        "path": str(Path(path).expanduser()),
        "owner_ref": owner_ref,
        "worktree_id": worktree_id,
        "acquired_at": eff_acquired,
        "expires_at": expires_iso,
        **({"renewed_at": eff_renewed} if eff_renewed is not None else {}),
        **({"worktree_path": worktree_path} if worktree_path is not None else {}),
        **({"source_commit": source_commit} if source_commit is not None else {}),
        **({"reason": reason} if reason else {}),
    }
    validated = _parse_lease_dict(candidate_dict)
    return _atomic_write_lease_file(base, validated)


def remove_promoted_footprint_lease(
    root: Path | None = None,
    *,
    expected_lease_id: str | None = None,
) -> bool:
    """Safely remove ``<root>/promoted-footprint-lease.json`` (returns True if removed)."""
    target = lease_file_path(root)
    _check_ordinary(target)
    try:
        info = target.stat(follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise PromotedLeaseError(f"Refusing to remove non-regular lease path: {target}")
    if expected_lease_id is not None:
        current = read_promoted_footprint_lease(root)
        if current is None or current.lease_id != expected_lease_id:
            return False
    try:
        target.unlink()
        return True
    except FileNotFoundError:
        return False
