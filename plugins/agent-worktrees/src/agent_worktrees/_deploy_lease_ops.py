"""Promotion, update/overlay, and cross-platform staging-prune helpers for ``deploy_lease``."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any

from plugin_resolve import (
    PROMOTED_WORKTREE_FOOTPRINTS_DIR,
    active_promoted_footprint_lease,
    configured_promoted_footprint_root,
    promoted_lease_lock,
)

from . import promoted_footprint_overlay as pfo


def resolve_git_head(checkout: Path, error_type: type[RuntimeError]) -> str:
    proc = subprocess.run(
        ["git", "-C", str(checkout), "rev-parse", "--verify", "HEAD^{commit}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise error_type(
            f"Cannot resolve HEAD commit in source checkout {checkout}: {proc.stderr.strip()}"
        )
    return proc.stdout.strip()


def resolve_producer_checkout(
    explicit: str | None, worktree_path: str | None, error_type: type[RuntimeError],
) -> Path:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser().resolve())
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
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise error_type(f"Local promotion into {staging_dir} failed: {detail[:600]}")
    try:
        parsed = json.loads(proc.stdout)
        return parsed if isinstance(parsed, dict) else {"raw": proc.stdout.strip()}
    except ValueError:
        return {"raw": proc.stdout.strip()}


def run_update_and_overlays(
    *,
    update_cmd: str | None,
    suite_root: Path,
    refresh_overlays: bool = True,
    error_type: type[RuntimeError] = RuntimeError,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    if update_cmd:
        argv = shlex.split(update_cmd, posix=(sys.platform != "win32"))
        if not argv:
            raise error_type("--update-cmd must be non-empty")
        proc = subprocess.run(argv, capture_output=True, text=True, check=False)
        result["update"] = {
            "command": argv,
            "returncode": proc.returncode,
            "stdout_tail": proc.stdout[-500:] if proc.stdout else "",
            "stderr_tail": proc.stderr[-500:] if proc.stderr else "",
        }
        if proc.returncode != 0:
            raise error_type(
                f"Update command {' '.join(argv)} failed (exit {proc.returncode}): "
                f"{(proc.stderr or proc.stdout).strip()[-400:]}"
            )
    if refresh_overlays:
        report = pfo.refresh_managed_overlays(suite_root=suite_root)
        result["overlays"] = {
            "override_active": report.get("override_active"),
            "marketplace_dir": report.get("marketplace_dir"),
            "processed": report.get("processed"),
            "changed": report.get("changed"),
            "errors": report.get("errors"),
        }
        if report.get("errors"):
            raise error_type(f"Overlay refresh reported {len(report['errors'])} error(s)")
    return result


def load_footprint_liveness_modules() -> tuple[Any, Any] | None:
    """Load packaged or source ``_local_promoted_footprint_{fs,liveness}`` modules, or ``None``."""
    here = Path(__file__).resolve()
    candidates = [
        here.parents[2] / "scripts" / "project-manager-release" / "tools",
        here.parents[4] / "tools",
    ]
    for tools_dir in candidates:
        fs_path = tools_dir / "_local_promoted_footprint_fs.py"
        lv_path = tools_dir / "_local_promoted_footprint_liveness.py"
        if not (fs_path.is_file() and lv_path.is_file()):
            continue
        tools_str = str(tools_dir)
        if tools_str not in sys.path:
            sys.path.insert(0, tools_str)
        try:
            lv_spec = importlib.util.spec_from_file_location("_local_promoted_footprint_liveness", lv_path)
            fs_spec = importlib.util.spec_from_file_location("_local_promoted_footprint_fs", fs_path)
            if lv_spec is None or lv_spec.loader is None or fs_spec is None or fs_spec.loader is None:
                continue
            lv_mod = sys.modules.get("_local_promoted_footprint_liveness")
            if lv_mod is None:
                lv_mod = importlib.util.module_from_spec(lv_spec)
                sys.modules["_local_promoted_footprint_liveness"] = lv_mod
                lv_spec.loader.exec_module(lv_mod)
            fs_mod = sys.modules.get("_local_promoted_footprint_fs")
            if fs_mod is None:
                fs_mod = importlib.util.module_from_spec(fs_spec)
                sys.modules["_local_promoted_footprint_fs"] = fs_mod
                fs_spec.loader.exec_module(fs_mod)
            return fs_mod, lv_mod
        except Exception:
            continue
    return None


def safe_prune_staging_dir(
    staging_dir: Path,
    suite_root: Path,
    *,
    loader: Any = None,
) -> dict[str, Any]:
    """Coordinate with acquisition/readers and remove ``staging_dir`` only when provably idle."""
    allowed_parent = (suite_root / PROMOTED_WORKTREE_FOOTPRINTS_DIR).resolve()
    resolved_target = staging_dir.resolve()
    if resolved_target == allowed_parent or not resolved_target.is_relative_to(allowed_parent):
        return {
            "pruned": False,
            "reason": "outside_worktree_footprints_root",
            "path": str(staging_dir),
        }
    modules = (load_footprint_liveness_modules if loader is None else loader)()
    if modules is None:
        return {
            "pruned": False,
            "reason": "liveness_protection_unavailable",
            "path": str(resolved_target),
        }
    fs_mod, lv_mod = modules
    reclaim_path: Path | None = None
    with promoted_lease_lock(suite_root):
        if not resolved_target.exists():
            return {"pruned": False, "reason": "already_absent", "path": str(resolved_target)}
        active_lease = active_promoted_footprint_lease(suite_root)
        if active_lease is not None and active_lease.path.resolve(strict=False) == resolved_target:
            return {"pruned": False, "reason": "reacquired_by_active_lease", "path": str(resolved_target)}
        effective_root = configured_promoted_footprint_root(root=suite_root)
        if effective_root is not None and effective_root.resolve(strict=False) == resolved_target:
            return {"pruned": False, "reason": "selected_as_standing_override", "path": str(resolved_target)}

        deadline = time.monotonic() + 10.0
        try:
            with fs_mod.hold_footprint_lease(resolved_target, exclusive=True, deadline=time.monotonic() + 1.0):
                held_staging = lv_mod.live_process_generations(
                    suite_root,
                    frozenset({resolved_target.name}),
                    generations_dir=PROMOTED_WORKTREE_FOOTPRINTS_DIR,
                    deadline=deadline,
                )
                if resolved_target.name in held_staging:
                    return {"pruned": False, "reason": "referenced_by_live_process", "path": str(resolved_target)}
                gen_root = resolved_target / "generations"
                if gen_root.is_dir():
                    gen_names = frozenset(
                        entry.name
                        for entry in gen_root.iterdir()
                        if entry.is_dir() and not entry.name.startswith(".")
                    )
                    if gen_names:
                        held_gens = lv_mod.live_process_generations(
                            resolved_target, gen_names, deadline=deadline,
                        )
                        if held_gens:
                            return {"pruned": False, "reason": "generation_referenced_by_live_process", "path": str(resolved_target)}
                        for gen_name in sorted(gen_names):
                            if lv_mod.has_live_session_leases(resolved_target, gen_name, deadline=deadline):
                                return {"pruned": False, "reason": "generation_held_by_session_lease", "path": str(resolved_target)}
                reclaim_path = resolved_target.parent / f".{resolved_target.name}.reclaiming-{secrets.token_hex(4)}"
                os.replace(str(resolved_target), str(reclaim_path))
        except Exception as exc:
            return {"pruned": False, "reason": f"footprint_busy_or_locked: {exc}", "path": str(resolved_target)}

    if reclaim_path is not None and reclaim_path.exists():
        shutil.rmtree(reclaim_path)
    return {"pruned": True, "path": str(resolved_target)}
