"""Promotion, update/overlay, and cross-platform staging-prune helpers for ``deploy_lease``."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import time
from typing import Any

import agent_procutil
from plugin_resolve import (
    PROMOTED_OVERRIDE_ENV,
    PROMOTED_OVERRIDE_FILE_NAME,
    PROMOTED_WORKTREE_FOOTPRINTS_DIR,
    PromotedMarketplaceOverride,
    active_promoted_footprint_lease,
    promoted_lease_lock,
    resolve_promoted_marketplace_override,
)
from plugin_resolve.promoted_override import hold_promoted_footprint_read_lease

from . import promoted_footprint_overlay as pfo


def split_command_line(command: str, *, windows: bool | None = None) -> list[str]:
    """Split a CLI command string, handling Windows quoted paths and ``\"`` escapes cleanly."""
    is_win = (sys.platform == "win32") if windows is None else windows
    if not is_win:
        return shlex.split(command, posix=True)
    # Standard Windows CommandLineToArgvW / MSVC CRT argv parsing rules.
    args: list[str] = []
    i = 0
    n = len(command)
    while i < n:
        while i < n and command[i] in " \t\r\n":
            i += 1
        if i >= n:
            break
        buf: list[str] = []
        in_quotes = False
        while i < n:
            ch = command[i]
            if not in_quotes and ch in " \t\r\n":
                break
            if ch == "\\":
                slashes = 0
                while i < n and command[i] == "\\":
                    slashes += 1
                    i += 1
                if i < n and command[i] == '"':
                    buf.append("\\" * (slashes // 2))
                    if slashes % 2 == 1:
                        buf.append('"')
                        i += 1
                    else:
                        in_quotes = not in_quotes
                        i += 1
                else:
                    buf.append("\\" * slashes)
            elif ch == '"':
                if in_quotes and i + 1 < n and command[i + 1] == '"':
                    buf.append('"')
                    i += 2
                else:
                    in_quotes = not in_quotes
                    i += 1
            else:
                buf.append(ch)
                i += 1
        args.append("".join(buf))
    return args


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


def validate_complete_promoted_footprint(
    staging_dir: Path,
    *,
    error_type: type[RuntimeError] = RuntimeError,
) -> PromotedMarketplaceOverride:
    """Hold the shared footprint read lock and validate marketplace + apps + wheels completeness."""
    with hold_promoted_footprint_read_lease(staging_dir):
        validated = resolve_promoted_marketplace_override(explicit=staging_dir)
        if validated is None:
            raise error_type(f"Staging directory {staging_dir} is not a valid promoted footprint")
        manifest_path = validated.footprint_root / "promoted-footprint.json"
        if manifest_path.is_file():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise error_type(f"Cannot read promoted-footprint.json in {staging_dir}: {exc}") from exc
            content_root = validated.generation_root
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
    suite_root: Path,
    source_checkout: Path | None = None,
    error_type: type[RuntimeError] = RuntimeError,
    loader: Any = None,
) -> Path | None:
    """Safely replace ``staging_dir`` with ``build_dir`` after ownership admission.

    Applies ``assert_safe_replace_target()``, source-checkout overlap checks, and
    cross-platform live-process/generation retention (failing closed if helpers
    are unavailable) before moving the previous directory to a hidden sibling
    that the caller retains until lease publication and claim journaling commit.
    """
    if source_checkout is not None and paths_overlap(staging_dir, source_checkout):
        raise error_type(
            f"Staging directory {staging_dir} overlaps source checkout {source_checkout}; "
            "choose an isolated staging directory"
        )
    staging_dir.parent.mkdir(parents=True, exist_ok=True)
    if not staging_dir.exists() and not staging_dir.is_symlink():
        os.replace(str(build_dir), str(staging_dir))
        return None

    modules = (load_footprint_liveness_modules if loader is None else loader)()
    if modules is None:
        raise error_type(
            f"Footprint protection helpers unavailable; refusing unsafe replacement of {staging_dir}"
        )
    fs_mod, lv_mod = modules
    try:
        fs_mod.assert_safe_replace_target(staging_dir)
    except Exception as exc:
        raise error_type(f"Refusing to replace unsafe staging destination {staging_dir}: {exc}") from exc

    resolved_target = staging_dir.resolve()
    deadline = time.monotonic() + 10.0
    try:
        with fs_mod.hold_footprint_lease(resolved_target, exclusive=True, deadline=time.monotonic() + 5.0):
            held_root = lv_mod.live_process_generations(
                resolved_target.parent.parent,
                frozenset({resolved_target.name}),
                generations_dir=resolved_target.parent.name,
                deadline=deadline,
            )
            if resolved_target.name in held_root:
                raise error_type(
                    f"Staging directory {staging_dir} is currently referenced by a live process; "
                    "wait for active sessions to exit or choose a different --staging-dir"
                )
            gen_root = resolved_target / "generations"
            if gen_root.is_dir():
                fs_mod.prune_inactive_entries(
                    resolved_target,
                    active_generation=None,
                    retain_retired_seconds=0.0,
                    deadline=deadline,
                )
                if gen_root.exists():
                    raise error_type(
                        f"Staging directory {staging_dir} still holds live/leased generations; "
                        "refusing destructive replacement"
                    )
            displaced = resolved_target.parent / f".{resolved_target.name}.replaced-{secrets.token_hex(4)}"
            os.replace(str(resolved_target), str(displaced))
            try:
                os.replace(str(build_dir), str(resolved_target))
            except Exception as exc:
                try:
                    os.replace(str(displaced), str(resolved_target))
                except OSError:
                    pass
                raise error_type(f"Failed to install staged footprint into {staging_dir}: {exc}") from exc
            return displaced
    except error_type:
        raise
    except Exception as exc:
        raise error_type(f"Cannot safely replace staging directory {staging_dir}: {exc}") from exc


def restore_displaced_staging(staging_dir: Path, displaced_dir: Path) -> None:
    """Restore ``displaced_dir`` back onto ``staging_dir`` during rollback."""
    if not displaced_dir.exists():
        return
    aborted: Path | None = None
    if staging_dir.exists():
        aborted = staging_dir.parent / f".{staging_dir.name}.aborted-{secrets.token_hex(4)}"
        os.replace(str(staging_dir), str(aborted))
    os.replace(str(displaced_dir), str(staging_dir))
    if aborted is not None and aborted.exists():
        shutil.rmtree(aborted, ignore_errors=True)


def resolve_git_head(checkout: Path, error_type: type[RuntimeError]) -> str:
    proc = subprocess.run(
        ["git", "-C", str(checkout), "rev-parse", "--verify", "HEAD^{commit}"],
        capture_output=True,
        text=True,
        check=False,
        **agent_procutil.no_window_kwargs(),
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise error_type(
            f"Cannot resolve HEAD commit in source checkout {checkout}: {proc.stderr.strip()}"
        )
    return str(proc.stdout).strip()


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


def run_update_and_overlays(
    *,
    update_cmd: str | None,
    suite_root: Path,
    refresh_overlays: bool = True,
    leased_footprint: Path | None = None,
    clear_override_env: bool = False,
    error_type: type[RuntimeError] = RuntimeError,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    if update_cmd:
        argv = split_command_line(update_cmd)
        if not argv:
            raise error_type("--update-cmd must be non-empty")
        sub_env = os.environ.copy()
        if leased_footprint is not None:
            # Transport the leased footprint through COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT
            # so even a pre-lease Manager binary converges onto the leased staging footprint.
            sub_env[PROMOTED_OVERRIDE_ENV] = str(leased_footprint)
        elif clear_override_env:
            sub_env.pop(PROMOTED_OVERRIDE_ENV, None)
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            check=False,
            env=sub_env,
            **agent_procutil.no_window_kwargs(),
        )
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
    """Load packaged, wheel-resource, or source ``_local_promoted_footprint_{fs,liveness}`` modules."""
    here = Path(__file__).resolve()
    candidates = [
        here.parent / "_runtime_assets" / "scripts" / "project-manager-release" / "tools",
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
    if resolved_target.parent != allowed_parent:
        return {
            "pruned": False,
            "reason": "nested_staging_path_unsupported",
            "path": str(resolved_target),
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
        if active_lease is not None and paths_overlap(active_lease.path, resolved_target):
            return {"pruned": False, "reason": "reacquired_by_active_lease", "path": str(resolved_target)}
        standing_root = read_standing_override_path(suite_root)
        if standing_root is not None and paths_overlap(standing_root, resolved_target):
            return {"pruned": False, "reason": "selected_as_standing_override", "path": str(resolved_target)}
        raw_env = os.environ.get(PROMOTED_OVERRIDE_ENV, "").strip()
        if raw_env:
            try:
                if paths_overlap(Path(raw_env).expanduser(), resolved_target):
                    return {"pruned": False, "reason": "selected_by_env_override", "path": str(resolved_target)}
            except OSError:
                pass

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
                # For legacy generation-backed layouts, delegate reclamation to prune_inactive_entries
                # so per-generation reader locks (.lease), Dekker .reclaiming markers, and session
                # leases are honored; refuse root deletion if any generation remains.
                gen_root = resolved_target / "generations"
                if gen_root.is_dir():
                    fs_mod.prune_inactive_entries(
                        resolved_target,
                        active_generation=None,
                        retain_retired_seconds=0.0,
                        deadline=deadline,
                    )
                    if gen_root.exists():
                        return {
                            "pruned": False,
                            "reason": "legacy_generations_still_held",
                            "path": str(resolved_target),
                        }
                reclaim_path = resolved_target.parent / f".{resolved_target.name}.reclaiming-{secrets.token_hex(4)}"
                os.replace(str(resolved_target), str(reclaim_path))
        except Exception as exc:
            return {"pruned": False, "reason": f"footprint_busy_or_locked: {exc}", "path": str(resolved_target)}

    if reclaim_path is not None and reclaim_path.exists():
        shutil.rmtree(reclaim_path)
    return {"pruned": True, "path": str(resolved_target)}
