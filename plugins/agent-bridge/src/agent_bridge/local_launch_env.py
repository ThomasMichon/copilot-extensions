"""Default launch environment values for non-project local bridge sessions."""

from __future__ import annotations

from collections.abc import Sequence
import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    from .spawn_target import SpawnTarget

EVENT_LOG_ROTATION_ENV = "COPILOT_SESSION_EVENT_LOG_ROTATION_BYTES"
DEFAULT_EVENT_LOG_ROTATION_BYTES = str(100 * 1024 * 1024)
USE_TGREP_ENV = "USE_TGREP"
DEFAULT_USE_TGREP = "false"
_OPTIONAL_PROFILE_LOOKUP_SECONDS = 2.0


class _ActivationReadLimit(TypedDict, total=False):
    max_settings_bytes: int


def is_ordinary_direct_target(target: SpawnTarget) -> bool:
    return target.type == "local" and not (
        target.uses_worktree_owner or target.elevated or target.user
        or target.spawn_command or target.codespace or target.container
    )


def _copilot_home_from_env(env: dict[str, str]) -> Path:
    override = env.get("COPILOT_HOME", "").strip()
    if override and os.path.isabs(override):
        return Path(override)
    return Path.home() / ".copilot"


def _path_trusted(copilot_home: Path, target: Path, *, max_bytes: int | None = None) -> bool | None:
    """Return True when ``target`` is covered by ``trustedFolders`` in ``config.json``."""
    from plugin_activation import PluginStateError, read_json_object

    config_path = copilot_home / "config.json"
    try:
        if not config_path.is_file():
            return None if max_bytes is not None and config_path.is_symlink() else False
        _, data = read_json_object(
            config_path, jsonc_header=True,
            **({"max_bytes": max_bytes} if max_bytes is not None else {}),
        )
    except (OSError, PluginStateError, RecursionError):
        return None if max_bytes is not None else False
    folders = data.get("trustedFolders")
    if not isinstance(folders, list):
        return None if max_bytes is not None and "trustedFolders" in data else False
    if max_bytes is not None and any(not isinstance(folder, str) for folder in folders):
        return None
    try:
        norm_target = os.path.normcase(str(target.expanduser().resolve()))
    except OSError:
        return False
    for folder in folders:
        if not isinstance(folder, str) or not folder.strip():
            continue
        try:
            norm_folder = os.path.normcase(str(Path(folder).expanduser().resolve()))
        except OSError:
            continue
        if norm_target == norm_folder or norm_target.startswith(
            norm_folder.rstrip(os.sep) + os.sep
        ):
            return True
    return False


def _plugin_args_include_agent_index(plugin_args: Sequence[str] | None) -> bool:
    """Return True when explicit ``--plugin-dir`` launch args load ``agent-index``."""
    if not plugin_args:
        return False
    dirs: list[str] = []
    idx = 0
    while idx < len(plugin_args):
        arg = plugin_args[idx]
        if arg.startswith("--plugin-dir="):
            dirs.append(arg.split("=", 1)[1])
        elif arg == "--plugin-dir" and idx + 1 < len(plugin_args):
            dirs.append(plugin_args[idx + 1])
            idx += 1
        idx += 1
    for raw in dirs:
        if not raw:
            continue
        root = Path(raw).expanduser()
        manifest = root / "plugin.json"
        if manifest.is_file():
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and data.get("name") == "agent-index":
                return True
        elif root.name == "agent-index":
            return True
    return False


def _agent_index_enabled(
    work_dir: str | None,
    env: dict[str, str],
    *,
    plugin_args: Sequence[str] | None = None,
    max_settings_bytes: int | None = None,
    profile_home: Path | None = None,
) -> bool:
    """Return True when ``agent-index`` is active for this local launch.

    Non-project ACP launches cannot prompt for folder trust, so repository
    settings are only consulted when ``work_dir`` is already covered by the
    selected Copilot home's ``trustedFolders``; untrusted checkouts fall back
    to global activation only. Explicit ``--plugin-dir`` arguments prepared for
    the child process are also honored.
    """
    if _plugin_args_include_agent_index(plugin_args):
        return True
    from dropin_registry import ScanAuthority
    from plugin_activation import resolve_active_plugins

    copilot_home = profile_home if profile_home is not None else _copilot_home_from_env(env)
    project_root: Path | None = None
    if work_dir:
        candidate = Path(work_dir).expanduser()
        trusted = _path_trusted(copilot_home, candidate, max_bytes=max_settings_bytes) if candidate.is_dir() else False
        if trusted is None:
            return False
        if trusted:
            project_root = candidate
            for parent in (candidate, *candidate.parents):
                if (parent / ".git").exists():
                    project_root = parent
                    break
    try:
        limit: _ActivationReadLimit = {}
        if max_settings_bytes is not None:
            limit["max_settings_bytes"] = max_settings_bytes
        report = resolve_active_plugins(
            copilot_home=copilot_home,
            include_projects=False,
            plugin_names=("agent-index",),
            project_root=project_root,
            **limit,
        )
    except Exception:
        return False
    if max_settings_bytes is not None and report.authority is ScanAuthority.INDETERMINATE:
        return False
    return bool(report.active)


def apply_local_launch_env_defaults(
    env: dict[str, str],
    work_dir: str | None,
    *,
    plugin_args: Sequence[str] | None = None,
    include_rotation: bool = True,
    max_settings_bytes: int | None = None,
    profile_home: Path | None = None,
) -> None:
    """Apply event-log rotation and agent-index-gated tgrep defaults in place."""
    if include_rotation:
        env.setdefault(EVENT_LOG_ROTATION_ENV, DEFAULT_EVENT_LOG_ROTATION_BYTES)
    if USE_TGREP_ENV not in env and _agent_index_enabled(
        work_dir, env, plugin_args=plugin_args, max_settings_bytes=max_settings_bytes,
        profile_home=profile_home,
    ):
        env[USE_TGREP_ENV] = DEFAULT_USE_TGREP


async def prepare_direct_launch_env_defaults(
    env: dict[str, str], work_dir: str | None, plugin_args: Sequence[str],
    target: SpawnTarget,
) -> dict[str, str]:
    from agent_remote_driver.session_preferences import SOURCE_ENV

    if (
        target.env.get(SOURCE_ENV) != "target-settings" or USE_TGREP_ENV in env
        or not is_ordinary_direct_target(target)
    ):
        apply_local_launch_env_defaults(env, work_dir, plugin_args=plugin_args)
        return env

    from .local_acp_preferences import (
        LOCAL_SETTINGS_MAX_BYTES, LocalProfileIOError, local_child_environment,
        local_profile_home, run_local_profile_io,
    )

    def prepare() -> dict[str, str]:
        candidate = env.copy()
        try:
            profile_home = local_profile_home(local_child_environment(candidate))
        except (OSError, KeyError, ValueError):
            candidate.setdefault(EVENT_LOG_ROTATION_ENV, DEFAULT_EVENT_LOG_ROTATION_BYTES)
            return candidate
        apply_local_launch_env_defaults(
            candidate, work_dir, plugin_args=plugin_args, max_settings_bytes=LOCAL_SETTINGS_MAX_BYTES,
            profile_home=profile_home,
        )
        return candidate

    try:
        return await run_local_profile_io(
            prepare, timeout=_OPTIONAL_PROFILE_LOOKUP_SECONDS, optional=True,
        )
    except LocalProfileIOError:
        env.setdefault(EVENT_LOG_ROTATION_ENV, DEFAULT_EVENT_LOG_ROTATION_BYTES)
        return env
