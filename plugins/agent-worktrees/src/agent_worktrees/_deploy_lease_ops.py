"""Promotion, complete-footprint validation, and overlay helpers for ``deploy_lease``."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from typing import Any

import agent_procutil
from plugin_resolve import (
    PROMOTED_OVERRIDE_ENV,
    PROMOTED_OVERRIDE_FILE_NAME,
    PromotedMarketplaceOverride,
    resolve_promoted_marketplace_override,
)
from plugin_resolve.promoted_override import hold_promoted_footprint_read_lease

from . import git_ops, promoted_footprint_overlay as pfo


def read_standing_override_path(suite_root: Path) -> Path | None:
    """Read ``<suite_root>/promoted-footprint-override.json`` directly, ignoring leases/env."""
    cfg_file = suite_root / PROMOTED_OVERRIDE_FILE_NAME
    try:
        info = cfg_file.stat(follow_symlinks=False)
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
        return None
    try:
        parsed = json.loads(cfg_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    raw = parsed.get("path") if isinstance(parsed, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return None
    candidate = Path(raw.strip()).expanduser()
    return candidate.resolve(strict=False) if candidate.is_absolute() else None


def paths_overlap(left: Path, right: Path) -> bool:
    """Return True if ``left`` and ``right`` are equal or one is a descendant of the other."""
    rl = left.resolve(strict=False)
    rr = right.resolve(strict=False)
    return rl == rr or rl.is_relative_to(rr) or rr.is_relative_to(rl)


def _is_ordinary_dir(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not (
        stat.S_ISLNK(info.st_mode) or (getattr(info, "st_file_attributes", 0) & 0x400)
    )


def _validate_install_source_record(
    content_root: Path,
    manifest: dict[str, Any],
    *,
    staging_dir: Path,
    error_type: type[RuntimeError],
) -> None:
    record_path = content_root / "install-source.json"
    try:
        info = record_path.lstat()
    except FileNotFoundError as exc:
        raise error_type(
            f"Staging footprint {staging_dir} is missing required install-source.json in {content_root}"
        ) from exc
    except OSError as exc:
        raise error_type(
            f"Cannot inspect install-source.json in {staging_dir}: {exc}"
        ) from exc
    if (
        stat.S_ISLNK(info.st_mode)
        or (getattr(info, "st_file_attributes", 0) & 0x400)
        or not stat.S_ISREG(info.st_mode)
        or info.st_size > (4 << 20)
    ):
        raise error_type(
            f"Staging footprint {staging_dir} install-source.json must be a bounded ordinary file"
        )
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise error_type(
            f"Invalid install-source.json in {staging_dir}: {exc}"
        ) from exc
    if (
        not isinstance(record, dict)
        or record.get("source_commit") != manifest.get("source_commit")
        or record.get("source_tree") != manifest.get("source_tree")
    ):
        raise error_type(
            f"Staging footprint {staging_dir} install-source.json commit/tree does not match promoted-footprint.json"
        )


def validate_complete_promoted_footprint(
    staging_dir: Path,
    *,
    error_type: type[RuntimeError] = RuntimeError,
) -> PromotedMarketplaceOverride:
    """Hold the shared footprint read lock and validate marketplace + apps + wheels + install-source completeness."""
    with hold_promoted_footprint_read_lease(staging_dir):
        validated = resolve_promoted_marketplace_override(explicit=staging_dir)
        if validated is None:
            raise error_type(f"Staging directory {staging_dir} is not a valid promoted footprint")
        manifest_path = validated.footprint_root / "promoted-footprint.json"
        if not manifest_path.is_file():
            raise error_type(
                f"Staging footprint {staging_dir} must be a local-promotion footprint containing "
                "promoted-footprint.json (marketplace-only or release-pipeline directories are not accepted)"
            )
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise error_type(f"Cannot read promoted-footprint.json in {staging_dir}: {exc}") from exc
        content_root = validated.generation_root
        _validate_install_source_record(
            content_root, manifest, staging_dir=staging_dir, error_type=error_type,
        )
        wheels_rel = manifest.get("wheels_dir")
        if not isinstance(wheels_rel, str) or not wheels_rel.strip():
            raise error_type(
                f"Staging footprint {staging_dir} is missing required wheels_dir for Manager updates"
            )
        wheels_path = validated.footprint_root / wheels_rel
        if not _is_ordinary_dir(wheels_path) or not wheels_path.resolve().is_relative_to(content_root.resolve()):
            raise error_type(
                f"Staging footprint {staging_dir} wheels_dir is missing or outside footprint: {wheels_path}"
            )
        apps = manifest.get("apps")
        if not isinstance(apps, list) or not apps:
            raise error_type(
                f"Staging footprint {staging_dir} must declare a non-empty apps list for Manager updates"
            )
        for app in apps:
            if not isinstance(app, str) or not app.strip() or "/" in app or "\\" in app or app in {".", ".."}:
                raise error_type(f"Staging footprint {staging_dir} declares invalid app name: {app!r}")
            candidates = (content_root / "apps" / app, content_root / "footprint" / "apps" / app)
            if not any(_is_ordinary_dir(cand) and cand.resolve().is_relative_to(content_root.resolve()) for cand in candidates):
                raise error_type(
                    f"Staging footprint {staging_dir} is missing declared application directory for {app!r}"
                )
        return validated


def publish_staged_build(
    build_dir: Path,
    staging_dir: Path,
    *,
    source_checkout: Path | None = None,
    error_type: type[RuntimeError] = RuntimeError,
) -> None:
    """Atomically install an isolated ``build_dir`` into a fresh, non-existent ``staging_dir``.

    Never overwrites or deletes an existing directory in place: each promotion
    publishes into a fresh immutable slot so active sessions, legacy generation
    readers, and rollback targets remain completely untouched.
    """
    if source_checkout is not None and paths_overlap(staging_dir, source_checkout):
        raise error_type(
            f"Staging directory {staging_dir} overlaps source checkout {source_checkout}; "
            "choose an isolated staging directory"
        )
    if staging_dir.exists() or staging_dir.is_symlink():
        raise error_type(
            f"Staging directory {staging_dir} already exists; pass a fresh --staging-dir "
            "or omit --staging-dir so each promotion publishes to an immutable slot"
        )
    staging_dir.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(str(build_dir), str(staging_dir))
    except OSError as exc:
        raise error_type(
            f"Failed to install staged footprint into fresh slot {staging_dir}: {exc}"
        ) from exc


def resolve_git_head(checkout: Path, error_type: type[RuntimeError]) -> str:
    try:
        proc = git_ops.git(
            "rev-parse", "--verify", "HEAD^{commit}",
            cwd=checkout,
            isolated_repository=True,
            input_data=b"",
            timeout=15,
            kill_tree=True,
            check=False,
        )
    except (git_ops.GitError, subprocess.TimeoutExpired, OSError) as exc:
        raise error_type(f"Cannot resolve HEAD commit in source checkout {checkout}: {exc}") from exc
    out = os.fsdecode(proc.stdout).strip()
    if proc.returncode != 0 or not out:
        err = os.fsdecode(proc.stderr).strip()
        raise error_type(f"Cannot resolve HEAD commit in source checkout {checkout}: {err}")
    return out


def resolve_producer_checkout(
    explicit: str | None, worktree_path: str | None, error_type: type[RuntimeError],
) -> Path:
    if explicit is not None:
        resolved = Path(explicit).expanduser().resolve()
        if (resolved / "tools" / "local_promoted_footprint.py").is_file():
            return resolved
        raise error_type(
            f"Explicit --source-checkout does not contain tools/local_promoted_footprint.py: {resolved}"
        )
    candidates: list[Path] = []
    if worktree_path:
        candidates.append(Path(worktree_path).expanduser().resolve())
    candidates.append(Path.cwd().resolve())
    for cand in candidates:
        if (cand / "tools" / "local_promoted_footprint.py").is_file():
            return cand
    raise error_type(
        "Cannot locate tools/local_promoted_footprint.py; pass --source-checkout <copilot-extensions-checkout>"
    )


def build_local_promotion_cmd(
    *,
    source_checkout: Path,
    staging_dir: Path,
    commit: str,
    source_policy: str,
    uv: str | None = None,
    error_type: type[RuntimeError] = RuntimeError,
) -> list[str]:
    producer = source_checkout / "tools" / "local_promoted_footprint.py"
    if not producer.is_file():
        raise error_type(f"Missing local promotion producer: {producer}")
    cmd = [
        sys.executable,
        str(producer),
        "--source-checkout",
        str(source_checkout),
        "--output",
        str(staging_dir),
        "--commit",
        commit,
        "--source-policy",
        source_policy,
    ]
    if uv:
        cmd.extend(["--uv", uv])
    return cmd


def run_local_promotion(
    *,
    source_checkout: Path,
    staging_dir: Path,
    commit: str,
    source_policy: str,
    uv: str | None = None,
    error_type: type[RuntimeError] = RuntimeError,
) -> dict[str, Any]:
    cmd = build_local_promotion_cmd(
        source_checkout=source_checkout,
        staging_dir=staging_dir,
        commit=commit,
        source_policy=source_policy,
        uv=uv,
        error_type=error_type,
    )
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
        **agent_procutil.no_window_kwargs(),
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise error_type(f"Local promotion into {staging_dir} failed: {detail[:600]}")
    try:
        parsed = json.loads(proc.stdout)
        return parsed if isinstance(parsed, dict) else {"raw": proc.stdout.strip()}
    except ValueError:
        return {"raw": proc.stdout.strip()}


def refresh_overlays_for_suite(
    suite_root: Path,
    *,
    error_type: type[RuntimeError] = RuntimeError,
) -> dict[str, Any]:
    """Refresh managed overlays against the live ``suite_root`` lease/override state."""
    clean_env = {k: v for k, v in os.environ.items() if k != PROMOTED_OVERRIDE_ENV}
    report = pfo.refresh_managed_overlays(
        suite_root=suite_root, env=clean_env, include_user_settings=False,
    )
    result = {
        "overlays": {
            "override_active": report.get("override_active"),
            "marketplace_dir": report.get("marketplace_dir"),
            "processed": report.get("processed"),
            "changed": report.get("changed"),
            "errors": report.get("errors"),
        }
    }
    if report.get("errors"):
        raise error_type(f"Overlay refresh reported {len(report['errors'])} error(s)")
    return result
