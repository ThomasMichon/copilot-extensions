"""Launch hook and configuration environment construction."""

from __future__ import annotations

import json
import os
from pathlib import Path
from . import config as cfg

# Copilot keeps events.jsonl unbounded unless this opt-in threshold is set.
EVENT_LOG_ROTATION_ENV = "COPILOT_SESSION_EVENT_LOG_ROTATION_BYTES"
DEFAULT_EVENT_LOG_ROTATION_BYTES = str(100 * 1024 * 1024)

# When agent-index is active for a launch, disable Copilot's per-checkout
# tgrep indexer by default so sessions use agent-index/ripgrep instead.
USE_TGREP_ENV = "USE_TGREP"
DEFAULT_USE_TGREP = "false"


def _effective_copilot_home(env: dict[str, str]) -> Path:
    if "COPILOT_HOME" in env:
        override = env["COPILOT_HOME"].strip()
        if override and os.path.isabs(override):
            return Path(override)
        return Path.home() / ".copilot"
    return cfg.copilot_home()


def _agent_index_enabled(
    work_dir: str | None = None,
    *,
    config: cfg.Config | None = None,
    copilot_home: Path | None = None,
) -> bool:
    """Return True when the ``agent-index`` plugin is active for this launch."""
    from plugin_activation import resolve_active_plugins

    candidate_root: Path | None = None
    anchor = config.default_repo.anchor if config is not None else None
    for raw in (work_dir, anchor):
        if raw:
            path = Path(raw).expanduser()
            if path.is_dir():
                candidate_root = path
                break
    try:
        report = resolve_active_plugins(
            copilot_home=copilot_home if copilot_home is not None else cfg.copilot_home(),
            include_projects=False,
            plugin_names=("agent-index",),
            project_root=candidate_root,
        )
    except Exception:
        return False
    return bool(report.active)


def _build_env(
    profile: cfg.CopilotProfile | None,
    session_env: dict[str, str] | None = None,
    work_dir: str | None = None,
    *,
    config: cfg.Config | None = None,
) -> dict[str, str]:
    """Merge automatic launch env, repository session env and profile overrides.

    Path-list profile values append to automatic values. PR hooks use the
    selected config when available; ownership is resolved from CWD or argv.
    The event-log rotation threshold carries an inherited value (even empty)
    into the plan so tmux servers receive it; otherwise it defaults to 100 MiB.
    ``USE_TGREP`` also carries any inherited value unchanged, and defaults to
    ``false`` only when ``agent-index`` is active under the effective launch
    environment. Repository or profile values override either.
    """
    env: dict[str, str] = {}
    launch_config = config
    env["COPILOT_CUSTOM_INSTRUCTIONS_DIRS"] = str(cfg.project_dir())
    env[EVENT_LOG_ROTATION_ENV] = os.environ.get(
        EVENT_LOG_ROTATION_ENV, DEFAULT_EVENT_LOG_ROTATION_BYTES
    )
    try:
        launch_config = config if config is not None else cfg.load_config()
        if launch_config.default_repo.pr.enabled:
            env["AGENT_WORKTREES_HOOKS"] = "1"
    except Exception:
        pass
    if session_env:
        env.update(session_env)
    if profile and profile.env:
        path_list_keys = {"COPILOT_CUSTOM_INSTRUCTIONS_DIRS"}
        for key, value in profile.env.items():
            if key in path_list_keys and key in env:
                env[key] = env[key] + os.pathsep + value
            else:
                env[key] = value
    if USE_TGREP_ENV not in env:
        if USE_TGREP_ENV in os.environ:
            env[USE_TGREP_ENV] = os.environ[USE_TGREP_ENV]
        elif _agent_index_enabled(
            work_dir, config=launch_config, copilot_home=_effective_copilot_home(env),
        ):
            env[USE_TGREP_ENV] = DEFAULT_USE_TGREP
    # This is read-data, not authority, and cannot be replaced by repo/profile env.
    from configuration_context import CONTEXT_ENV

    from . import project_state
    from .config_sources import configuration_report

    env[CONTEXT_ENV] = ""
    if launch_config is not None:
        try:
            report = configuration_report(launch_config, base_anchor=work_dir or None)
        except (ValueError, TypeError):
            if launch_config.knowledge_repo or project_state.namespaced():
                report = {
                    "schema": "agent-worktrees.configuration", "version": 1,
                    "error": "configuration-context-unavailable",
                }
            else:
                report = None
        if report is not None:
            env[CONTEXT_ENV] = json.dumps(report, separators=(",", ":"))
    for key in [k for k in env if k.upper().startswith("AGENT_WORKTREES_IDENTITY_VAULT_")]:
        env.pop(key, None)
    return env
