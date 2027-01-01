"""Shared invocation context without importing the command dispatcher."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast


def _override(name: str, local: Callable[..., Any]) -> Callable[..., Any]:
    for module_name in ("agent_worktrees.__main__", "agent_worktrees.front_door_cli"):
        module = sys.modules.get(module_name)
        candidate = vars(module).get(name) if module is not None else None
        if callable(candidate) and candidate is not local:
            return cast(Callable[..., Any], candidate)
    return local


_pre_routing_cwd: str | None = None
_unanchored_author_project: str | None = None


def pre_routing_cwd() -> str | None:
    """Return the process CWD captured before explicit ``-p`` routing chdir'd to an anchor."""
    return _pre_routing_cwd


def take_unanchored_author_project() -> str | None:
    global _unanchored_author_project
    project = _unanchored_author_project
    _unanchored_author_project = None
    return project


def resolve_invocation_project(
    args_list: list[str],
    explicit: str | None,
    resolve_project: Callable[[str | None], tuple[str | None, Any]],
    contains_cwd: Callable[[Any], bool],
    is_no_project: Callable[[list[str]], bool],
) -> bool:
    global _pre_routing_cwd, _unanchored_author_project
    _pre_routing_cwd = None
    _unanchored_author_project = None
    if args_list[:1] == ["doctor"] and any(
        option.startswith("--rec") and "--recovery-report".startswith(option)
        for option in (arg.partition("=")[0] for arg in args_list[1:])
    ):
        return False

    own_closeout = args_list[:1] == ["finalize"] and any(
        len(option) > 2 and option.startswith("--") and any(
            name.startswith(option) for name in (
                "--dispatch-task-id", "--dispatch-reservation-key", "--dispatch-native-id",
            )
        ) for option in (arg.partition("=")[0] for arg in args_list[1:])
    )
    if own_closeout and explicit:
        raise ValueError("Own-worker closeout cannot override its actual cwd project")
    if args_list and (args_list[0] == "record" or own_closeout):
        from . import config as cfg
        from .record_config import metadata_project

        cfg.set_active_project(metadata_project(explicit))
        return bool(cfg.active_project())
    needs_project = not is_no_project(args_list)
    author_probe = args_list[:1] == ["pr-author-capabilities"]
    optional_project = (
        bool(args_list)
        and not needs_project
        and (
            args_list[0] in {"config-root", "launch-update", "job", "space"}
            or (author_probe and not any(arg.split("=", 1)[0] == "--config" for arg in args_list[1:]))
        )
    )
    if explicit:
        project, assumed = resolve_project(explicit)
        if author_probe and not project:
            raise ValueError("Explicit project is unavailable for author capability discovery")
        if author_probe and assumed is None:
            _unanchored_author_project = project
    elif needs_project or optional_project:
        project, assumed = resolve_project(None)
    else:
        project, assumed = None, None
    if project:
        from . import config as cfg

        cfg.set_active_project(project)
        if explicit and assumed is not None and not contains_cwd(assumed):
            try:
                _pre_routing_cwd = os.getcwd()
                os.chdir(assumed)
            except OSError:
                _pre_routing_cwd = None
        return bool(cfg.active_project())
    loaded_cfg = sys.modules.get("agent_worktrees.config")
    if loaded_cfg is not None:
        return bool(loaded_cfg.active_project())
    from . import project_context

    return bool(project_context.active_project(None))


def _extract_project_flag(args_list: list[str]) -> tuple[list[str], str | None]:
    out: list[str] = []
    project: str | None = None
    i = 0
    while i < len(args_list):
        arg = args_list[i]
        if arg == "--":
            out.extend(args_list[i:])
            break
        if project is None and arg in ("--project", "-p"):
            if i + 1 < len(args_list):
                project = args_list[i + 1]
                i += 2
                continue
            i += 1
            continue
        if project is None and arg.startswith("--project="):
            project = arg.split("=", 1)[1]
            i += 1
            continue
        out.append(arg)
        i += 1
    return out, (project.strip() if project else None)


def _safe_cwd() -> Path | None:
    override = _override("_safe_cwd", _safe_cwd)
    if override is not _safe_cwd:
        res = override()
        return res if isinstance(res, Path) or res is None else Path(str(res))
    try:
        return Path.cwd()
    except OSError:
        return None


def _git_show_toplevel_uncached(path: Path) -> Path | None:
    import subprocess

    from agent_procutil import no_window_kwargs

    from . import git_ops

    try:
        result = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=5,
            env=git_ops.repository_identity_env(), stdin=subprocess.DEVNULL,
            **_override("no_window_kwargs", no_window_kwargs)(),
        )
        if result.returncode == 0 and result.stdout.strip():
            return Path(result.stdout.strip()).resolve()
    except Exception:
        pass
    return None


def _git_show_toplevel(path: Path | None) -> Path | None:
    if path is None:
        return None
    from .config_cache import memoize_in_scope

    return memoize_in_scope(_git_show_toplevel_uncached, path)


def _git_toplevel(path: Path | None) -> Path | None:
    override = _override("_git_toplevel", _git_toplevel)
    if override is not _git_toplevel:
        res = override(path)
        return res if isinstance(res, Path) or res is None else Path(str(res))
    if path is None:
        return None
    import subprocess

    from agent_procutil import no_window_kwargs

    from . import git_ops

    top = _git_show_toplevel(path)
    if top is not None:
        return Path(git_ops.resolve_to_anchor(top))
    try:
        result = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--is-bare-repository", "--git-dir"],
            capture_output=True, text=True, timeout=5,
            env=git_ops.repository_identity_env(), stdin=subprocess.DEVNULL,
            **_override("no_window_kwargs", no_window_kwargs)(),
        )
        lines = result.stdout.strip().splitlines()
        if result.returncode == 0 and len(lines) == 2 and lines[0].strip() == "true":
            git_dir = Path(lines[1].strip())
            if not git_dir.is_absolute():
                git_dir = (path / git_dir).resolve()
            return Path(git_ops.resolve_to_anchor(git_dir.parent if git_dir.name == ".git" else git_dir))
    except Exception:
        pass
    return None


def _anchor_for_project(name: str) -> Path | None:
    override = _override("_anchor_for_project", _anchor_for_project)
    if override is not _anchor_for_project:
        res = override(name)
        return res if isinstance(res, Path) or res is None else Path(str(res))
    from . import config as cfg
    from . import installer as inst

    try:
        entry = inst.read_projects_registry().get("projects", {}).get(name)
        if isinstance(entry, dict) and entry.get("anchor"):
            path = Path(entry["anchor"])
            if path.is_dir():
                return path.resolve()
    except Exception:
        pass
    try:
        anchor = cfg._resolve_anchor_from_registry(name, cfg.detect_platform())
        if anchor and Path(anchor).is_dir():
            return Path(anchor).resolve()
    except Exception:
        pass
    return None


def _cwd_is_inside_project(anchor: Path | str) -> bool:
    override = _override("_cwd_is_inside_project", _cwd_is_inside_project)
    if override is not _cwd_is_inside_project:
        return bool(override(anchor))
    from . import git_ops

    top = _git_toplevel(_safe_cwd())
    return top is not None and bool(
        git_ops._normalize_wt_path(str(top)) == git_ops._normalize_wt_path(str(anchor))
    )


def _resolve_active_project(
    project_override: str | None,
    *,
    reverse_lookup: Callable[[Path], str | None] | None = None,
) -> tuple[str | None, Path | None]:
    override = _override("_resolve_active_project", _resolve_active_project)
    if override is not _resolve_active_project:
        raw = override(project_override)
        return (raw[0], raw[1])
    if project_override:
        return project_override, _anchor_for_project(project_override)
    if reverse_lookup is None:
        from .front_door_cli import _reverse_lookup_project
        lookup: Callable[[Path], str | None] = _reverse_lookup_project
    else:
        lookup = reverse_lookup

    anchor = _git_toplevel(_safe_cwd())
    if anchor is not None:
        name = lookup(anchor)
        if name:
            return name, None
    return None, None
