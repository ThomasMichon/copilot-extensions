"""Scheduled 3-slot pruning and upfront staging cleanup-guard helpers for local promoted footprints."""
from __future__ import annotations

from collections.abc import Iterable
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import time
from typing import Any

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import _local_promoted_footprint_fs as _fs
import _local_promoted_footprint_liveness as _liveness
from _local_promoted_footprint_fs import LocalPromotionError
from source_preparation_process import procutil_module

CLEANUP_PENDING_MARKER = ".local-promotion-cleanup-pending"


def _current_boot_id() -> str | None:
    """Return the kernel boot UUID on Linux, or ``None`` when unavailable."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        text = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        return text or None
    except OSError:
        return None


def staging_cleanup_guard_path(staged: Path) -> Path:
    """Return the sibling cleanup-pending guard path for ``staged``."""
    return staged.parent / f".cleanup-pending.{staged.name.lstrip('.')}"


def acquire_staging_cleanup_guard(staged: Path) -> Path:
    """Create the durable ``unsettled`` guard before launching native work; fail closed on error.

    Writing ``unsettled`` upfront ensures that an ``OwnedCleanupError`` requires no
    post-failure file reopen or state transition. Normal completion or settled cleanup
    explicitly releases the guard; a prior-boot guard recovers automatically after reboot.
    """
    guard = staging_cleanup_guard_path(staged)
    _fs.ordinary(guard)
    payload = (
        json.dumps(
            {"state": "unsettled", "pid": os.getpid(), "boot_id": _current_boot_id()},
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(guard, flags, 0o600)
        try:
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        raise LocalPromotionError(
            f"Cannot establish staging cleanup guard {guard} before native build: {exc}"
        ) from exc
    return guard


def release_staging_cleanup_guard(staged: Path) -> None:
    """Release the cleanup-pending guard once native cleanup for ``staged`` has settled."""
    for candidate in (staging_cleanup_guard_path(staged), staged / CLEANUP_PENDING_MARKER):
        try:
            candidate.unlink(missing_ok=True)
        except OSError:
            pass


def has_staging_cleanup_guard(staged: Path) -> bool:
    """True when ``staged`` holds an active unsettled cleanup guard for the current boot."""
    if os.path.lexists(staged / CLEANUP_PENDING_MARKER):
        return True
    guard = staging_cleanup_guard_path(staged)
    if not os.path.lexists(guard):
        return False
    try:
        info = guard.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            return True
        parsed = json.loads(guard.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    if not isinstance(parsed, dict):
        return True
    recorded_boot = parsed.get("boot_id")
    current_boot = _current_boot_id()
    if (
        isinstance(recorded_boot, str)
        and recorded_boot
        and isinstance(current_boot, str)
        and current_boot
        and recorded_boot != current_boot
    ):
        # Prior boot's native children cannot still be alive; stale guard is recoverable.
        return False
    return True


def prune_sibling_staging_and_temps(
    output: Path,
    *,
    active_staging: str | None = None,
    retain_retired_seconds: float = _fs.DEFAULT_RETAIN_SECONDS,
    now: float | None = None,
) -> dict[str, list[str]]:
    """Remove orphaned sibling ``.<output>.{staging,backup}-<12hex>`` and temp selector entries.

    Callers MUST hold ``promotion_lock`` for ``output``. Skips sibling cleanup completely
    while ``IN_PROGRESS_MARKER_NAME`` exists (failed mirror-rollback recovery copies) and
    skips any staging directory with an active cleanup guard.
    """
    pruned_staging: list[str] = []
    pruned_temp_files: list[str] = []
    if (
        os.path.lexists(output / _fs.IN_PROGRESS_MARKER_NAME)
        or not output.parent.is_dir()
        or output.parent.is_symlink()
    ):
        return {"pruned_staging": pruned_staging, "pruned_temp_files": pruned_temp_files}

    current_time = time.time() if now is None else now
    staging_re = re.compile(rf"^\.{re.escape(output.name)}\.(?:staging|backup)-[0-9a-f]{{12}}$")
    selector_tmp_re = re.compile(
        rf"^\.{re.escape(output.name)}\.{re.escape(_fs.MANIFEST_NAME)}\.[0-9a-f]{{12}}\.tmp$"
    )
    try:
        for sibling in sorted(output.parent.iterdir(), key=lambda p: p.name):
            if sibling.is_symlink() or sibling.name == active_staging:
                continue
            is_staging = staging_re.fullmatch(sibling.name) is not None
            is_selector_tmp = not is_staging and selector_tmp_re.fullmatch(sibling.name) is not None
            if not is_staging and not is_selector_tmp:
                continue
            if is_staging and has_staging_cleanup_guard(sibling):
                continue
            if retain_retired_seconds > 0:
                try:
                    if current_time - sibling.lstat().st_mtime < retain_retired_seconds:
                        continue
                except OSError:
                    continue
            _fs._remove_entry(sibling)
            if not os.path.lexists(sibling):
                if is_staging:
                    release_staging_cleanup_guard(sibling)
                    pruned_staging.append(sibling.name)
                else:
                    pruned_temp_files.append(sibling.name)
    except OSError:
        pass
    return {"pruned_staging": pruned_staging, "pruned_temp_files": pruned_temp_files}


def _parse_manifest_generation_dir(value: object) -> str:
    """Validate that manifest ``generation_dir`` is an explicit ``generations/<id>`` reference."""
    if not isinstance(value, str) or not value or value != value.strip():
        raise LocalPromotionError(f"Invalid generation_dir in {_fs.MANIFEST_NAME}: {value!r}")
    if "\\" in value or ":" in value or value.startswith("/"):
        raise LocalPromotionError(f"Invalid generation_dir in {_fs.MANIFEST_NAME}: {value!r}")
    parts = PurePosixPath(value).parts
    if len(parts) != 2 or parts[0] != _fs.GENERATIONS_DIR:
        raise LocalPromotionError(f"Invalid generation_dir in {_fs.MANIFEST_NAME}: {value!r}")
    gen_id = parts[1]
    if not gen_id or gen_id in {".", ".."} or gen_id.startswith("."):
        raise LocalPromotionError(f"Invalid generation_dir in {_fs.MANIFEST_NAME}: {value!r}")
    return gen_id


def prune_local(
    output: Path,
    *,
    protected_generations: Iterable[str] | None = None,
    protect_backups: tuple[Path, ...] = (),
    retain_backups: int = 1,
    retain_retired_seconds: float = 0.0,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Prune non-current, non-protected footprints, excess rollback backups, and orphaned staging."""
    effective_deadline = time.monotonic() + 300.0 if deadline is None else deadline
    if not math.isfinite(retain_retired_seconds) or retain_retired_seconds < 0:
        raise LocalPromotionError("--retain-retired-seconds must be a finite non-negative number")
    if type(retain_backups) is not int or retain_backups < 0:
        raise LocalPromotionError("--retain-backups must be a non-negative integer")
    try:
        normalized_protected = _liveness.normalize_protected_generations(protected_generations)
    except ValueError as error:
        raise LocalPromotionError(str(error)) from error
    target = output.absolute()
    _fs.ordinary(target)
    if not target.parent.exists():
        return {
            "action": "pruned", "output": str(target), "active_generation": None,
            "protected_generations": sorted(normalized_protected),
            "pruned_generations": [], "kept_generations": [],
            "pruned_backups": [], "kept_backups": [],
            "pruned_staging": [], "pruned_temp_files": [],
        }
    permissions = procutil_module("python_cache_permissions")
    permissions.check(target.parent, ancestor=True)
    permissions.check_ancestors(target.parent)
    lock_path = target.parent / f".{target.name}.promote.lock"
    with _fs.promotion_lock(lock_path, deadline=effective_deadline):
        active_gen_id: str | None = None
        gens_before: set[str] = set()
        if os.path.lexists(target):
            _fs.assert_safe_replace_target(target)
            manifest_path = target / _fs.MANIFEST_NAME
            if manifest_path.is_file() and not manifest_path.is_symlink():
                parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
                if not isinstance(parsed, dict):
                    raise LocalPromotionError(f"Invalid {_fs.MANIFEST_NAME}: expected JSON object")
                if "generation_dir" in parsed and parsed["generation_dir"] is not None:
                    active_gen_id = _parse_manifest_generation_dir(parsed["generation_dir"])
            gens_root = target / _fs.GENERATIONS_DIR
            if gens_root.is_dir() and not gens_root.is_symlink():
                gens_before = {e.name for e in gens_root.iterdir() if not e.name.startswith(".")}

        _fs.prune_inactive_entries(
            target,
            active_generation=active_gen_id,
            protected_generations=normalized_protected,
            retain_retired_seconds=retain_retired_seconds,
            deadline=min(effective_deadline, time.monotonic() + 30.0),
        )
        gens_after: set[str] = set()
        gens_root = target / _fs.GENERATIONS_DIR
        if gens_root.is_dir() and not gens_root.is_symlink():
            gens_after = {e.name for e in gens_root.iterdir() if not e.name.startswith(".")}
        backup_summary = _fs.prune_backups(
            target,
            retain_count=retain_backups,
            retain_retired_seconds=retain_retired_seconds,
            protect=protect_backups,
        )
        sibling_summary = prune_sibling_staging_and_temps(
            target, retain_retired_seconds=retain_retired_seconds,
        )
    return {
        "action": "pruned",
        "output": str(target),
        "active_generation": f"{_fs.GENERATIONS_DIR}/{active_gen_id}" if active_gen_id else None,
        "protected_generations": sorted(normalized_protected),
        "pruned_generations": sorted(gens_before - gens_after),
        "kept_generations": sorted(gens_after),
        **backup_summary,
        **sibling_summary,
    }
