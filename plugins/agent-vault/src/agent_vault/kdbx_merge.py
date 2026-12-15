"""Conflict-safe KeePassXC database backup and ``keepassxc-cli merge`` helpers.

Protects synchronized KeePassXC databases (for example on OneDrive or another
optional user-state carrier) against concurrent-write duplicate conflicts by:

1. Taking an owner-private local backup snapshot (outside the synced folder)
   under the per-database writer lease before mutating or merging the target.
2. Detecting unambiguous cloud-sync conflict copies beside ``<stem>.kdbx``
   (such as ``<stem> (1).kdbx``, ``<stem> - Copy.kdbx``, or
   ``<stem>-conflict-*.kdbx``) while keeping ambiguous hyphenated siblings
   (such as ``<stem>-<HOST>.kdbx`` vs ``<stem>-work.kdbx``) opt-in via explicit
   selection so independent databases are never merged by mistake.
3. Merging an immutable local snapshot of each conflict copy into the canonical
   database via ``keepassxc-cli merge -q -s``, verifying the target opens
   cleanly, rolling back while preserving target security on failure, and
   archiving only the exact conflict revision that was merged.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_procutil import no_window_kwargs

from .identity_key import IdentityKeyError
from .identity_key_lock import database_creation_lock
from .kdbx_merge_io import (
    DEFAULT_BACKUP_KEEP,
    archive_verified_conflict,
    capture_target_security,
    default_archive_dir,
    default_backup_dir,
    file_sha256,
    is_ordinary_dir,
    is_ordinary_file,
    plan_snapshot_backup,
    restore_file_preserving_security,
    snapshot_backup,
    stage_immutable_copy,
    write_private_file_from,
)

SCHEMA = "agent-vault.kdbx-merge"
_CONFLICT_RES = (
    r"\s*\(\d+\)",
    r"\s*-\s*Copy(?:\s*\(\d+\))?",
    r"[-_]conflict[-_][A-Za-z0-9._-]+",
    r"\s*\([^)]*conflicted\s+copy[^)]*\)",
)


@dataclass(frozen=True)
class MergeResult:
    """Structured result of merging one KeePassXC database into another."""

    ok: bool
    target: str
    source: str
    backup_path: str | None = None
    restored_from_backup: bool = False
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "target": self.target,
            "source": self.source,
            "backup_path": self.backup_path,
            "restored_from_backup": self.restored_from_backup,
            "detail": self.detail,
        }


def _iter_kdbx_siblings(kpdb: Path) -> tuple[str, list[Path]]:
    target = kpdb.expanduser()
    parent = target.parent
    if not is_ordinary_dir(parent):
        return "", []
    stem = target.stem
    if not stem or target.suffix.casefold() != ".kdbx":
        return "", []
    target_folded = target.name.casefold()
    siblings: list[Path] = []
    for entry in sorted(parent.iterdir(), key=lambda p: p.name.casefold()):
        if entry.name.casefold() == target_folded:
            continue
        if entry.suffix.casefold() != ".kdbx":
            continue
        if is_ordinary_file(entry):
            siblings.append(entry)
    return stem, siblings


def detect_conflict_copies(kpdb: Path) -> list[Path]:
    """Return sorted ordinary ``.kdbx`` unambiguous sync conflict copies of *kpdb*.

    Matches explicit conflict/copy suffixes:
    - ``<stem> (<N>).kdbx``
    - ``<stem> - Copy.kdbx`` / ``<stem> - Copy (<N>).kdbx``
    - ``<stem>-conflict-*.kdbx`` / ``<stem>_conflict_*.kdbx``
    - ``<stem> (<...conflicted copy...>).kdbx``
    """
    stem, siblings = _iter_kdbx_siblings(kpdb)
    if not stem:
        return []
    pattern = re.compile(rf"^{re.escape(stem)}(?:{'|'.join(_CONFLICT_RES)})$", re.IGNORECASE)
    return [entry for entry in siblings if pattern.fullmatch(entry.stem)]


def detect_ambiguous_siblings(kpdb: Path) -> list[Path]:
    """Return hyphen-suffixed ``<stem>-<token>.kdbx`` siblings requiring explicit selection.

    OneDrive can append ``-<HOSTNAME>`` on sync conflicts, which cannot be
    distinguished syntactically from independent databases like ``vault-work.kdbx``.
    Callers surface these candidates for explicit ``--source`` selection instead of
    auto-merging them.
    """
    stem, siblings = _iter_kdbx_siblings(kpdb)
    if not stem:
        return []
    unambiguous = {p.name.casefold() for p in detect_conflict_copies(kpdb)}
    ambiguous_re = re.compile(rf"^{re.escape(stem)}-[A-Za-z0-9._-]+$", re.IGNORECASE)
    return [
        entry
        for entry in siblings
        if entry.name.casefold() not in unambiguous and ambiguous_re.fullmatch(entry.stem)
    ]


def _default_runner(
    argv: list[str],
    *,
    stdin: str,
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        argv,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        **no_window_kwargs(),
    )


def _default_invalidate_caches(target: Path) -> None:
    """Clear local persistent cache and ask any running daemon to invalidate *target*."""
    resolved = str(target.resolve())
    try:
        from .cache import get_cache

        get_cache().clear()
    except Exception:  # noqa: S110
        pass
    try:
        from . import cli, config

        context = config.resolve_context()
        cli.send_command(
            {"action": "lock", "kpdb": resolved, "reason": "kdbx-merge"},
            timeout=3.0,
            require_endpoint=True,
            _context=context,
        )
    except Exception:  # noqa: S110
        pass


def merge_databases(
    cli_path: str,
    target_kpdb: Path,
    source_kpdb: Path,
    password: str,
    *,
    source_password: str | None = None,
    backup_dir: Path | None = None,
    timeout: float = 30.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] = _default_runner,
    cache_invalidator: Callable[[Path], None] | None = None,
    _display_source: Path | None = None,
) -> MergeResult:
    """Safely merge *source_kpdb* into *target_kpdb* using ``keepassxc-cli merge``.

    Serializes snapshot, merge, verification, cache invalidation, and rollback
    under the per-target writer lease shared with local ``agent-vault`` writers.
    """
    target = target_kpdb.expanduser()
    source = source_kpdb.expanduser()
    reported_source = str((_display_source or source).expanduser())
    if not cli_path:
        return MergeResult(
            False, str(target), reported_source, detail="keepassxc-cli is unavailable",
        )
    if not is_ordinary_file(target):
        return MergeResult(
            False,
            str(target),
            reported_source,
            detail="target database is missing or not an ordinary file",
        )
    if not is_ordinary_file(source):
        return MergeResult(
            False,
            str(target),
            reported_source,
            detail="source database is missing or not an ordinary file",
        )
    if os.path.normcase(str(target.resolve())) == os.path.normcase(str(source.resolve())):
        return MergeResult(
            False,
            str(target),
            reported_source,
            detail="target and source databases are the same file",
        )

    deadline = time.monotonic() + max(timeout, 5.0)
    invalidate = cache_invalidator or _default_invalidate_caches
    try:
        with database_creation_lock(str(target), deadline):
            return _merge_locked(
                cli_path,
                target,
                source,
                reported_source,
                password,
                source_password=source_password,
                backup_dir=backup_dir,
                timeout=timeout,
                runner=runner,
                cache_invalidator=invalidate,
            )
    except (IdentityKeyError, OSError) as exc:
        return MergeResult(
            False, str(target), reported_source, detail=f"database lock failed: {exc}",
        )


def _merge_locked(
    cli_path: str,
    target: Path,
    source: Path,
    reported_source: str,
    password: str,
    *,
    source_password: str | None,
    backup_dir: Path | None,
    timeout: float,
    runner: Callable[..., subprocess.CompletedProcess[str]],
    cache_invalidator: Callable[[Path], None],
) -> MergeResult:
    try:
        saved_security = capture_target_security(target)
        backup = snapshot_backup(target, backup_dir=backup_dir, _lock_acquired=True)
        pre_digest = file_sha256(backup)
        work_copy = backup.with_name(f".{backup.name}.work-{os.getpid()}.kdbx")
        write_private_file_from(backup, work_copy)
    except (OSError, ValueError, PermissionError) as exc:
        return MergeResult(
            False, str(target), reported_source, detail=f"pre-merge backup failed: {exc}",
        )

    same_creds = source_password is None or source_password == password
    args = [cli_path, "merge", "-q"]
    stdin = password + "\n"
    if same_creds or source_password is None:
        args.append("-s")
    else:
        stdin += source_password + "\n"
    args.extend([str(work_copy), str(source)])

    def _fail_untouched(reason: str) -> MergeResult:
        return MergeResult(
            ok=False,
            target=str(target),
            source=reported_source,
            backup_path=str(backup),
            restored_from_backup=False,
            detail=reason,
        )

    try:
        try:
            merged = runner(args, stdin=stdin, timeout=timeout)
        except Exception as exc:
            return _fail_untouched(f"keepassxc-cli merge raised {type(exc).__name__}")
        if merged.returncode != 0:
            out_text = (merged.stderr or merged.stdout).strip()
            detail = out_text or f"keepassxc-cli merge exited {merged.returncode}"
            return _fail_untouched(detail)

        try:
            verified = runner(
                [cli_path, "ls", "-q", str(work_copy), "/"],
                stdin=password + "\n",
                timeout=timeout,
            )
        except Exception as exc:
            return _fail_untouched(f"post-merge verification raised {type(exc).__name__}")
        if verified.returncode != 0:
            out_text = (verified.stderr or verified.stdout).strip()
            detail = out_text or "post-merge ls verification failed"
            return _fail_untouched(f"post-merge verification failed: {detail}")

        # Refuse to publish if an external writer (sync client / GUI) changed the
        # live database while merge ran on the isolated working copy.
        try:
            live_digest = file_sha256(target)
        except OSError as exc:
            return _fail_untouched(f"target database became unreadable before publish: {exc}")
        if live_digest != pre_digest:
            return _fail_untouched(
                "target database changed externally during merge; live database left untouched",
            )

        try:
            restore_file_preserving_security(work_copy, target, saved_security)
        except OSError as exc:
            restored = False
            try:
                if file_sha256(target) == pre_digest:
                    restored = True
                else:
                    restore_file_preserving_security(backup, target, saved_security)
                    restored = True
            except OSError:
                restored = False
            return MergeResult(
                ok=False,
                target=str(target),
                source=reported_source,
                backup_path=str(backup),
                restored_from_backup=restored,
                detail=f"publishing merged database failed: {exc}",
            )
    finally:
        work_copy.unlink(missing_ok=True)

    cache_invalidator(target)

    return MergeResult(
        ok=True,
        target=str(target),
        source=reported_source,
        backup_path=str(backup),
        restored_from_backup=False,
        detail="merged and verified",
    )


def _select_sources(
    target: Path, explicit_sources: Sequence[Path] | None,
) -> tuple[list[Path], str | None]:
    if not explicit_sources:
        return [], None
    target_norm = os.path.normcase(str(target.resolve()))
    selected: list[Path] = []
    seen: set[str] = set()
    for raw in explicit_sources:
        path = raw.expanduser()
        if not is_ordinary_file(path):
            return [], f"Explicit source database is missing or not an ordinary file: {path}"
        norm = os.path.normcase(str(path.resolve()))
        if norm == target_norm:
            return [], f"Explicit source database cannot be the target itself: {path}"
        if norm not in seen:
            seen.add(norm)
            selected.append(path)
    return selected, None


def reconcile_conflicts(
    cli_path: str | None,
    target_kpdb: Path,
    password: str | None,
    *,
    apply: bool = False,
    sources: Sequence[Path] | None = None,
    backup_dir: Path | None = None,
    archive_dir: Path | None = None,
    timeout: float = 30.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] = _default_runner,
) -> dict[str, Any]:
    """Inspect or merge cloud-sync conflict copies beside *target_kpdb*."""
    target = target_kpdb.expanduser()
    if not is_ordinary_file(target):
        return {
            "schema": SCHEMA,
            "version": 1,
            "state": "failed",
            "apply": apply,
            "target": str(target),
            "conflicts": [],
            "ambiguous_candidates": [],
            "detail": f"Target KeePass database is missing or not an ordinary file: {target}",
            "results": [],
        }

    explicit, err = _select_sources(target, sources)
    if err is not None:
        return {
            "schema": SCHEMA,
            "version": 1,
            "state": "failed",
            "apply": apply,
            "target": str(target),
            "conflicts": [],
            "ambiguous_candidates": [],
            "detail": err,
            "results": [],
        }

    detected = detect_conflict_copies(target)
    ambiguous = detect_ambiguous_siblings(target)
    merged_queue: list[Path] = []
    seen: set[str] = set()
    for path in [*detected, *explicit]:
        norm = os.path.normcase(str(path.resolve()))
        if norm not in seen:
            seen.add(norm)
            merged_queue.append(path)
    remaining_ambiguous = [
        p for p in ambiguous if os.path.normcase(str(p.resolve())) not in seen
    ]

    if not merged_queue:
        if remaining_ambiguous:
            return {
                "schema": SCHEMA,
                "version": 1,
                "state": "ambiguous-candidates",
                "apply": apply,
                "target": str(target),
                "conflicts": [],
                "ambiguous_candidates": [str(p) for p in remaining_ambiguous],
                "detail": (
                    "Found hyphen-suffixed sibling database(s) that may be host conflicts or "
                    "independent vaults; pass --source <path> explicitly to merge one"
                ),
                "results": [],
            }
        return {
            "schema": SCHEMA,
            "version": 1,
            "state": "clean",
            "apply": apply,
            "target": str(target),
            "conflicts": [],
            "ambiguous_candidates": [],
            "results": [],
        }

    if not apply:
        return {
            "schema": SCHEMA,
            "version": 1,
            "state": "conflicts-detected",
            "apply": False,
            "target": str(target),
            "conflicts": [str(p) for p in merged_queue],
            "ambiguous_candidates": [str(p) for p in remaining_ambiguous],
            "results": [],
        }

    if not cli_path:
        return {
            "schema": SCHEMA,
            "version": 1,
            "state": "failed",
            "apply": True,
            "target": str(target),
            "conflicts": [str(p) for p in merged_queue],
            "ambiguous_candidates": [str(p) for p in remaining_ambiguous],
            "detail": "keepassxc-cli is unavailable",
            "results": [],
        }
    if password is None:
        return {
            "schema": SCHEMA,
            "version": 1,
            "state": "locked",
            "apply": True,
            "target": str(target),
            "conflicts": [str(p) for p in merged_queue],
            "ambiguous_candidates": [str(p) for p in remaining_ambiguous],
            "detail": (
                "Vault is locked; unlock or pass --password-stdin before merging conflict copies"
            ),
            "results": [],
        }

    dest_archive = (archive_dir or default_archive_dir()).expanduser()
    staging_root = (backup_dir or default_backup_dir()).expanduser()
    results: list[dict[str, Any]] = []
    any_degraded = False
    abort_detail: str | None = None
    for conflict in merged_queue:
        try:
            staged = stage_immutable_copy(conflict, staging_root)
        except (OSError, ValueError, PermissionError) as exc:
            any_degraded = True
            fail_res = MergeResult(
                False, str(target), str(conflict), detail=f"conflict staging failed: {exc}",
            )
            results.append(fail_res.to_dict())
            continue
        try:
            res = merge_databases(
                cli_path,
                target,
                staged.staged_path,
                password,
                backup_dir=backup_dir,
                timeout=timeout,
                runner=runner,
                _display_source=conflict,
            )
            row = res.to_dict()
            if res.ok:
                try:
                    archived, changed, archive_detail = archive_verified_conflict(
                        conflict, staged, dest_archive,
                    )
                except (OSError, ValueError, PermissionError) as exc:
                    any_degraded = True
                    row["archived"] = False
                    row["archive_error"] = str(exc)
                else:
                    if changed:
                        any_degraded = True
                        row["archived"] = False
                        row["conflict_changed"] = True
                        row["archive_error"] = archive_detail
                        if archived is not None:
                            row["recovery_path"] = str(archived)
                    else:
                        row["archived"] = True
                        row["archived_to"] = str(archived)
            else:
                any_degraded = True
                if (
                    res.backup_path
                    and not res.restored_from_backup
                    and res.detail.startswith("publishing merged database failed:")
                ):
                    row["aborted_remaining"] = True
                    abort_detail = (
                        "stopped after publish/rollback failure to protect target database "
                        "and backup"
                    )
                    results.append(row)
                    break
            results.append(row)
        finally:
            staged.staged_path.unlink(missing_ok=True)

    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "version": 1,
        "state": "degraded" if any_degraded else "merged",
        "apply": True,
        "target": str(target),
        "conflicts": [str(p) for p in merged_queue],
        "ambiguous_candidates": [str(p) for p in remaining_ambiguous],
        "results": results,
    }
    if abort_detail is not None:
        payload["detail"] = abort_detail
    return payload


__all__ = [
    "DEFAULT_BACKUP_KEEP",
    "SCHEMA",
    "MergeResult",
    "default_archive_dir",
    "default_backup_dir",
    "detect_ambiguous_siblings",
    "detect_conflict_copies",
    "merge_databases",
    "plan_snapshot_backup",
    "reconcile_conflicts",
    "snapshot_backup",
]
