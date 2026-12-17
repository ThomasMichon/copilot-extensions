"""Carrier-backed per-machine mechanical maintenance queue (write-once bundles + receipts)."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_procutil import no_window_kwargs

BUNDLE_SCHEMA = "agent-machines.maintenance-bundle"
RECEIPT_SCHEMA = "agent-machines.maintenance-receipt"
SCHEMA_VERSION = 1
CARRIER_ENV = "AGENT_MACHINES_MAINTENANCE_CARRIER"
MANIFEST_NAME = "manifest.json"
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
_MAX_OUTPUT_TAIL = 4096


class MaintenanceQueueError(ValueError):
    """Raised on malformed, untrusted, or conflicting maintenance-queue artifacts."""


@dataclass(frozen=True)
class BundleManifest:
    task_id: str
    target_machine: str
    platform: str
    entrypoint: str
    files: dict[str, str]
    requires_elevation: bool
    created_at: str
    summary: str = ""
    expires_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": BUNDLE_SCHEMA,
            "version": SCHEMA_VERSION,
            "task_id": self.task_id,
            "target_machine": self.target_machine,
            "platform": self.platform,
            "entrypoint": self.entrypoint,
            "files": dict(self.files),
            "requires_elevation": self.requires_elevation,
            "created_at": self.created_at,
            "summary": self.summary,
        }
        if self.expires_at is not None:
            payload["expires_at"] = self.expires_at
        return payload


@dataclass(frozen=True)
class ExecutionReceipt:
    task_id: str
    target_machine: str
    status: str
    exit_code: int | None
    started_at: str
    finished_at: str
    stdout_tail: str = ""
    stderr_tail: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": RECEIPT_SCHEMA,
            "version": SCHEMA_VERSION,
            **asdict(self),
        }


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_identifier(value: str, label: str) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value) or ".." in value:
        raise MaintenanceQueueError(f"invalid {label}: {value!r}")
    return value


def _validate_relpath(relpath: str) -> Path:
    if not isinstance(relpath, str) or not relpath or relpath.startswith(("/", "\\")) or "\x00" in relpath:
        raise MaintenanceQueueError(f"invalid bundle relative path: {relpath!r}")
    path = Path(relpath)
    if path.is_absolute() or ".." in path.parts or path.name == MANIFEST_NAME:
        raise MaintenanceQueueError(f"disallowed bundle relative path: {relpath!r}")
    return path


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _ensure_plain_child(root: Path, child: Path) -> None:
    resolved_root = Path(os.path.realpath(str(root)))
    if child.is_symlink():
        raise MaintenanceQueueError(f"symlink disallowed in maintenance bundle: {child.name}")
    resolved_child = Path(os.path.realpath(str(child)))
    if not resolved_child.is_relative_to(resolved_root):
        raise MaintenanceQueueError(f"path escapes bundle root: {child.name}")


def _write_once_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Create a write-once JSON file atomically; refuse if destination already exists."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        raise MaintenanceQueueError(f"write-once artifact already exists: {path}")
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(tmp, path)
        except OSError:
            if path.exists() or path.is_symlink():
                raise MaintenanceQueueError(f"write-once artifact already exists: {path}")
            os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def enqueue_bundle(
    carrier_root: Path,
    *,
    task_id: str,
    target_machine: str,
    platform: str,
    entrypoint: str,
    files: Mapping[str, bytes],
    requires_elevation: bool = False,
    summary: str = "",
    expires_at: str | None = None,
) -> BundleManifest:
    """Stage a write-once bundle under ``<carrier>/pending/<machine>/<task_id>/``.

    Writes all payload files first, then commits ``manifest.json`` LAST so a
    partially synchronized folder is never treated as ready to execute.
    """
    clean_task = _validate_identifier(task_id, "task_id")
    clean_machine = _validate_identifier(target_machine, "target_machine")
    if platform not in {"windows", "linux", "wsl", "darwin", "any"}:
        raise MaintenanceQueueError(f"unsupported platform: {platform!r}")
    entry_rel = _validate_relpath(entrypoint).as_posix()
    normalized_files: dict[str, bytes] = {}
    for rel, content in files.items():
        norm_rel = _validate_relpath(rel).as_posix()
        normalized_files[norm_rel] = content
    if entry_rel not in normalized_files:
        raise MaintenanceQueueError(f"entrypoint {entry_rel!r} is missing from bundle files")

    bundle_dir = carrier_root / "pending" / clean_machine / clean_task
    receipt_path = carrier_root / "receipts" / clean_machine / f"{clean_task}.receipt.json"
    if bundle_dir.exists() or receipt_path.exists():
        raise MaintenanceQueueError(
            f"task {clean_task!r} already exists in pending or receipts for {clean_machine!r}"
        )

    bundle_dir.mkdir(parents=True, exist_ok=False)
    hashes: dict[str, str] = {}
    for rel, content in sorted(normalized_files.items()):
        dest = bundle_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
        hashes[rel] = _sha256_file(dest)

    manifest = BundleManifest(
        task_id=clean_task,
        target_machine=clean_machine,
        platform=platform,
        entrypoint=entry_rel,
        files=hashes,
        requires_elevation=requires_elevation,
        created_at=_utc_now(),
        summary=summary,
        expires_at=expires_at,
    )
    # Write manifest LAST so half-synced bundles are ignored until complete.
    _write_once_json(bundle_dir / MANIFEST_NAME, manifest.to_dict())
    return manifest


def verify_bundle(bundle_dir: Path, *, expected_machine: str) -> BundleManifest:
    """Validate manifest schema, target machine, and exact SHA-256 file inventory."""
    if not bundle_dir.is_dir() or bundle_dir.is_symlink():
        raise MaintenanceQueueError(f"bundle directory unavailable: {bundle_dir}")
    manifest_path = bundle_dir / MANIFEST_NAME
    if not manifest_path.is_file() or manifest_path.is_symlink():
        raise MaintenanceQueueError(f"bundle is incomplete (missing {MANIFEST_NAME}): {bundle_dir.name}")
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MaintenanceQueueError(f"malformed bundle manifest: {exc}") from exc
    if (
        not isinstance(raw, dict)
        or raw.get("schema") != BUNDLE_SCHEMA
        or raw.get("version") != SCHEMA_VERSION
    ):
        raise MaintenanceQueueError("unsupported maintenance bundle schema or version")
    task_id = _validate_identifier(str(raw.get("task_id", "")), "task_id")
    if task_id != bundle_dir.name:
        raise MaintenanceQueueError("bundle directory name does not match manifest task_id")
    target_machine = _validate_identifier(str(raw.get("target_machine", "")), "target_machine")
    if target_machine.casefold() != expected_machine.casefold():
        raise MaintenanceQueueError(
            f"bundle target_machine {target_machine!r} does not match host {expected_machine!r}"
        )
    raw_files = raw.get("files")
    if not isinstance(raw_files, dict) or not raw_files:
        raise MaintenanceQueueError("bundle manifest must declare at least one file")
    expected_files: dict[str, str] = {}
    for rel, digest in raw_files.items():
        norm_rel = _validate_relpath(str(rel)).as_posix()
        if not isinstance(digest, str) or len(digest) != 64:
            raise MaintenanceQueueError(f"invalid sha256 digest for {norm_rel!r}")
        expected_files[norm_rel] = digest.lower()

    entrypoint = _validate_relpath(str(raw.get("entrypoint", ""))).as_posix()
    if entrypoint not in expected_files:
        raise MaintenanceQueueError("bundle entrypoint is not listed in manifest files")

    actual_files: set[str] = set()
    for path in bundle_dir.rglob("*"):
        if path.is_dir():
            if path.is_symlink():
                raise MaintenanceQueueError(f"symlink directory disallowed in bundle: {path.name}")
            continue
        _ensure_plain_child(bundle_dir, path)
        rel_posix = path.relative_to(bundle_dir).as_posix()
        if rel_posix == MANIFEST_NAME:
            continue
        actual_files.add(rel_posix)

    if actual_files != set(expected_files):
        missing = sorted(set(expected_files) - actual_files)
        extra = sorted(actual_files - set(expected_files))
        raise MaintenanceQueueError(
            f"bundle inventory mismatch (missing={missing}, unexpected={extra})"
        )
    for rel_posix, expected_hash in expected_files.items():
        actual_hash = _sha256_file(bundle_dir / rel_posix)
        if actual_hash != expected_hash:
            raise MaintenanceQueueError(f"sha256 mismatch for {rel_posix!r}")

    return BundleManifest(
        task_id=task_id,
        target_machine=target_machine,
        platform=str(raw.get("platform", "any")),
        entrypoint=entrypoint,
        files=expected_files,
        requires_elevation=bool(raw.get("requires_elevation", False)),
        created_at=str(raw.get("created_at", "")),
        summary=str(raw.get("summary", "")),
        expires_at=str(raw["expires_at"]) if raw.get("expires_at") is not None else None,
    )


def list_pending_bundles(carrier_root: Path, machine: str) -> list[Path]:
    pending_dir = carrier_root / "pending" / _validate_identifier(machine, "machine")
    if not pending_dir.is_dir():
        return []
    return sorted(p for p in pending_dir.iterdir() if p.is_dir() and not p.is_symlink())


def read_receipts(carrier_root: Path, machine: str) -> list[dict[str, Any]]:
    receipts_dir = carrier_root / "receipts" / _validate_identifier(machine, "machine")
    if not receipts_dir.is_dir():
        return []
    results: list[dict[str, Any]] = []
    for path in sorted(receipts_dir.glob("*.receipt.json")):
        if path.is_symlink():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict):
            results.append(data)
    return results


@contextlib.contextmanager
def _local_maintain_lock(state_dir: Path, timeout: float = 5.0) -> Iterator[None]:
    """Serialize local ``maintain`` invocations on this host."""
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / "maintain.lock"
    deadline = time.monotonic() + timeout
    with lock_path.open("a+b") as handle:
        while True:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    os.lseek(handle.fileno(), 0, os.SEEK_SET)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise MaintenanceQueueError(
                        "another 'agent-machines maintain' invocation holds the local lock"
                    ) from None
                time.sleep(0.05)
        try:
            yield
        finally:
            if sys.platform == "win32":
                import msvcrt

                os.lseek(handle.fileno(), 0, os.SEEK_SET)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _entrypoint_argv(entry_path: Path) -> list[str]:
    suffix = entry_path.suffix.casefold()
    if suffix == ".py":
        return [sys.executable, str(entry_path)]
    if suffix == ".ps1":
        pwsh = shutil.which("pwsh") or shutil.which("powershell") or "pwsh"
        return [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(entry_path)]
    if suffix in {".sh", ".bash"}:
        return ["bash", str(entry_path)]
    return [str(entry_path)]


def _is_expired(expires_at: str | None) -> bool:
    if not expires_at:
        return False
    parsed = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) >= parsed


def run_maintain(
    carrier_root: Path,
    *,
    machine: str,
    platform: str,
    state_dir: Path,
    apply: bool = False,
    task_filter: str | None = None,
    reconcile_interrupted: bool = False,
    timeout_seconds: float = 300.0,
) -> dict[str, Any]:
    """Preview (``apply=False``) or execute (``apply=True``) pending bundles for ``machine``."""
    clean_machine = _validate_identifier(machine, "machine")
    outcomes: list[dict[str, Any]] = []
    with _local_maintain_lock(state_dir):
        bundles = list_pending_bundles(carrier_root, clean_machine)
        for bundle_dir in bundles:
            if task_filter and bundle_dir.name != task_filter:
                continue
            receipt_path = carrier_root / "receipts" / clean_machine / f"{bundle_dir.name}.receipt.json"
            in_progress = state_dir / f"{bundle_dir.name}.in-progress.json"
            if receipt_path.exists():
                if apply:
                    shutil.rmtree(bundle_dir, ignore_errors=True)
                    in_progress.unlink(missing_ok=True)
                outcomes.append({
                    "task_id": bundle_dir.name,
                    "status": "already-completed-cleared" if apply else "already-completed",
                    "receipt": str(receipt_path),
                })
                continue
            if in_progress.exists() and not reconcile_interrupted:
                outcomes.append({
                    "task_id": bundle_dir.name,
                    "status": "interrupted-reconcile-required",
                    "detail": (
                        "Prior execution did not record a terminal receipt; inspect host state "
                        "and pass --reconcile-interrupted only when replay is confirmed safe."
                    ),
                })
                continue
            try:
                manifest = verify_bundle(bundle_dir, expected_machine=clean_machine)
            except MaintenanceQueueError as exc:
                outcomes.append({
                    "task_id": bundle_dir.name,
                    "status": "invalid-bundle",
                    "detail": str(exc),
                })
                continue
            if manifest.platform not in {"any", platform}:
                outcomes.append({
                    "task_id": manifest.task_id,
                    "status": "platform-mismatch",
                    "detail": f"bundle targets {manifest.platform!r}, host is {platform!r}",
                })
                continue
            if _is_expired(manifest.expires_at):
                started = _utc_now()
                receipt = ExecutionReceipt(
                    task_id=manifest.task_id,
                    target_machine=clean_machine,
                    status="expired",
                    exit_code=None,
                    started_at=started,
                    finished_at=started,
                    detail=f"expired at {manifest.expires_at}",
                )
                if apply:
                    _write_once_json(receipt_path, receipt.to_dict())
                    shutil.rmtree(bundle_dir, ignore_errors=True)
                    in_progress.unlink(missing_ok=True)
                outcomes.append(receipt.to_dict())
                continue
            if not apply:
                outcomes.append({
                    "task_id": manifest.task_id,
                    "status": "pending-verified",
                    "entrypoint": manifest.entrypoint,
                    "requires_elevation": manifest.requires_elevation,
                    "summary": manifest.summary,
                })
                continue

            started = _utc_now()
            in_progress.write_text(
                json.dumps({"task_id": manifest.task_id, "started_at": started}) + "\n",
                encoding="utf-8",
            )
            argv = _entrypoint_argv(bundle_dir / manifest.entrypoint)
            try:
                proc = subprocess.run(
                    argv,
                    cwd=str(bundle_dir),
                    capture_output=True,
                    text=True,
                    timeout=timeout_seconds,
                    **no_window_kwargs(),
                )
                receipt = ExecutionReceipt(
                    task_id=manifest.task_id,
                    target_machine=clean_machine,
                    status="completed" if proc.returncode == 0 else "failed",
                    exit_code=proc.returncode,
                    started_at=started,
                    finished_at=_utc_now(),
                    stdout_tail=(proc.stdout or "")[-_MAX_OUTPUT_TAIL:],
                    stderr_tail=(proc.stderr or "")[-_MAX_OUTPUT_TAIL:],
                )
            except (OSError, subprocess.SubprocessError) as exc:
                receipt = ExecutionReceipt(
                    task_id=manifest.task_id,
                    target_machine=clean_machine,
                    status="failed",
                    exit_code=None,
                    started_at=started,
                    finished_at=_utc_now(),
                    detail=str(exc),
                )
            _write_once_json(receipt_path, receipt.to_dict())
            # Clear pending bundle ONLY after durable write-once receipt succeeds.
            shutil.rmtree(bundle_dir, ignore_errors=True)
            in_progress.unlink(missing_ok=True)
            outcomes.append(receipt.to_dict())

    ok = all(
        item.get("status") in {
            "completed", "pending-verified", "already-completed",
            "already-completed-cleared", "expired",
        }
        for item in outcomes
    )
    return {
        "schema": "agent-machines.maintain-run",
        "version": SCHEMA_VERSION,
        "machine": clean_machine,
        "apply": apply,
        "ok": ok,
        "outcomes": outcomes,
        "console_note": (
            "Interactive operator console execution is most reliable when tasks require "
            "UAC elevation or attended authentication ceremonies."
        ),
    }
