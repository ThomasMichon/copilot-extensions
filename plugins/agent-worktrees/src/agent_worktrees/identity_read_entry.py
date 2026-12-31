"""Early lazy-import entry for read-only ``--version`` and ``get`` queries.

Keeps high-frequency identity reads (``get machine``, ``get project``,
``get worktree-id``, ``get session-scope-id``, ``get worktree-dir``,
``--version``) out of ``__main__.py`` so they load only the modules required
by the requested field rather than the full lifecycle command dispatcher
(ThomasMichon/copilot-extensions#11801).
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import cast


def _parse_get_argv(argv: list[str]) -> tuple[str, str | None, str | None] | None:
    """Return ``(key, project, session_id)`` for a supported ``get`` invocation."""
    project: str | None = None
    session_id: str | None = None
    positionals: list[str] = []
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in ("--project", "-p"):
            if project is not None or index + 1 >= len(argv):
                return None
            value = argv[index + 1].strip()
            if not value or value.startswith("-"):
                return None
            project = value
            index += 2
            continue
        if arg.startswith("--project="):
            if project is not None:
                return None
            value = arg.split("=", 1)[1].strip()
            if not value or value.startswith("-"):
                return None
            project = value
            index += 1
            continue
        if arg == "--session-id":
            if (
                not positionals
                or positionals[0] != "get"
                or session_id is not None
                or index + 1 >= len(argv)
            ):
                return None
            value = argv[index + 1]
            if not value or value.startswith("-"):
                return None
            session_id = value
            index += 2
            continue
        if arg.startswith("--session-id="):
            if not positionals or positionals[0] != "get" or session_id is not None:
                return None
            value = arg.split("=", 1)[1]
            if not value or value.startswith("-"):
                return None
            session_id = value
            index += 1
            continue
        if arg.startswith("-"):
            return None
        positionals.append(arg)
        index += 1
    if len(positionals) != 2 or positionals[0] != "get" or not positionals[1]:
        return None
    return positionals[1], project, session_id


def select_identity_read(argv: list[str]) -> Callable[[], int] | None:
    """Select ``--version`` or ``get <key>`` without imports or filesystem I/O."""
    if not argv:
        return None
    args = argv[1:] if argv[0] == "agent-worktrees" else argv
    if not args:
        return None
    if len(args) == 1 and args[0] in ("--version", "-V"):
        return _run_version
    parsed = _parse_get_argv(args)
    if parsed is None:
        return None
    key, project, session_id = parsed
    return lambda: _run_get(key, project, session_id)


_SESSION_BIND_PROJECT = "AGENT_WORKTREES_BIND_PROJECT"
_SESSION_BIND_WORKTREE = "AGENT_WORKTREES_BIND_WORKTREE_ID"
_SESSION_BIND_SESSION = "AGENT_WORKTREES_BIND_SESSION_ID"


def _run_version() -> int:
    import json
    from . import install_root, output

    output.ensure_utf8_stdio()
    try:
        from ._build_info import BUILD_INFO
    except ImportError:
        BUILD_INFO = {"version": "?.?.?", "commit": "unknown", "build_timestamp": "unknown"}
    v = BUILD_INFO.get("runtime_version", BUILD_INFO.get("version", "?.?.?"))
    c = BUILD_INFO.get("commit", "unknown")[:10]
    ts = BUILD_INFO.get("build_timestamp", "unknown")
    br = BUILD_INFO.get("branch", "unknown")
    print(f"agent-worktrees {v}  commit {c}  branch {br}  built {ts}")
    manifest_path = install_root.install_dir() / "deploy-manifest.json"
    if manifest_path.exists():
        try:
            m = json.loads(manifest_path.read_text())
            dep_at = m.get("deployed_at", "?")
            dirty = " (DIRTY)" if m.get("dirty") else ""
            src = m.get("plugin_source", "?")
            print(f"deployed {dep_at}{dirty}  source {src}")
        except Exception:
            pass
    return 0


def _resolve_lease_origin() -> str:
    try:
        from . import lease_config

        return lease_config.load_lease_settings().origin
    except Exception:
        return ""


def _resolve_project_lightweight(explicit: str | None) -> tuple[str | None, Path | None]:
    """Resolve active project without pulling in the full CLI dispatcher."""
    from . import invocation_project as context
    from .record_config import metadata_project

    if explicit:
        anchor_for = cast(Callable[[str], Path | None], context._anchor_for_project)
        return explicit, anchor_for(explicit)
    discovered = metadata_project(None)
    if discovered:
        return discovered, None
    resolve_active = cast(
        Callable[[str | None], tuple[str | None, Path | None]],
        context._resolve_active_project,
    )
    return resolve_active(None)


def _cwd_inside_project(anchor: Path) -> bool:
    from . import invocation_project as context

    checker = cast(Callable[[Path], bool], context._cwd_is_inside_project)
    return checker(anchor)


def _activate_session_binding_lightweight(session_id: str | None) -> str | None:
    """Activate a scoped bare-resume worktree binding without importing ``__main__``."""
    import os
    from . import config as cfg

    bound_session = os.environ.get(_SESSION_BIND_SESSION)
    if not session_id or not bound_session:
        return None
    worktree_id = os.environ.get(_SESSION_BIND_WORKTREE)
    project = os.environ.get(_SESSION_BIND_PROJECT)
    if not worktree_id or not project:
        return None
    try:
        resolved, _anchor = _resolve_project_lightweight(project)
        if not resolved:
            return None
        if bound_session != session_id:
            from .session_liveness import activate_switched_session_binding

            return activate_switched_session_binding(
                resolved, worktree_id, bound_session, session_id,
            )
        cfg.set_active_project(resolved)
    except Exception:
        return None
    return worktree_id


def _activate_project_for_path_lightweight(path: str | None) -> None:
    """Resolve and activate the project owning ``path`` without importing ``__main__``."""
    from . import config as cfg, invocation_project as context
    from .front_door_cli import _reverse_lookup_project

    if cfg.active_project():
        return
    git_toplevel = cast(Callable[[Path | None], Path | None], context._git_toplevel)
    name: str | None = None
    try:
        anchor = git_toplevel(Path(path) if path else Path.cwd())
        if anchor is not None:
            name = _reverse_lookup_project(anchor)
    except Exception:
        name = None
    if name:
        cfg.set_active_project(name)


def _run_get(key: str, explicit_project: str | None, session_id: str | None) -> int:
    import os
    from . import config as cfg, output
    from .context_get_keys import GET_KEYS, PR_GRAFT_DEPENDENT_KEYS

    output.ensure_utf8_stdio()
    os.environ.pop("AGENT_WORKTREES_PROJECT_ROUTED", None)

    if session_id is None:
        project, assumed = _resolve_project_lightweight(explicit_project)
        if project:
            cfg.set_active_project(project)
            if (
                explicit_project
                and isinstance(assumed, Path)
                and not _cwd_inside_project(assumed)
            ):
                try:
                    os.chdir(assumed)
                except OSError:
                    pass
        if not cfg.active_project():
            from .front_door_cli import cmd_help_unrouted

            return cmd_help_unrouted(requested="get")
    else:
        if explicit_project:
            project, assumed = _resolve_project_lightweight(explicit_project)
            if project:
                cfg.set_active_project(project)
                if isinstance(assumed, Path) and not _cwd_inside_project(assumed):
                    try:
                        os.chdir(assumed)
                    except OSError:
                        pass

    if key == "keys":
        for k, desc in GET_KEYS.items():
            print(f"{k:16s}  {desc}")
        return 0

    session_wt_id: str | None = None
    session_cwd: Path | None = None
    if session_id:
        from . import sessions

        session_wt_id = _activate_session_binding_lightweight(session_id)
        if not session_wt_id:
            try:
                session_cwd = sessions.session_cwd(session_id)
            except Exception:
                session_cwd = None
            if session_cwd is not None:
                _activate_project_for_path_lightweight(str(session_cwd))
        if not cfg.active_project():
            session_cwd = None
            _activate_project_for_path_lightweight(None)

    from . import context_capabilities

    if context_capabilities.emit(key):
        return 0
    if key == "execution-identity":
        from .execution_identity_read import cmd_get_execution_identity

        return cmd_get_execution_identity()

    from .config_cache import cached_load_config_scope

    with cached_load_config_scope():
        try:
            config = cfg.load_config(
                include_control_plane_related_pr=key in PR_GRAFT_DEPENDENT_KEYS,
                include_knowledge_preferences=False,
            )
        except Exception as exc:
            output.err(f"Cannot load config: {exc}")
            return 1

        if key == "lease-origin":
            print(_resolve_lease_origin())
            return 0

    if key in {"machine", "owner-ref"}:
        from .execution_spaces import ExecutionSpaceError, require_current_execution_space

        try:
            require_current_execution_space(config)
        except ExecutionSpaceError as exc:
            output.err(str(exc))
            return 1

    repo = config.default_repo
    if key == "update-controller":
        from .project_update_controller import configured_script

        print(configured_script(repo))
        return 0

    project_values: dict[str, Callable[[], object]] = {
        "repo-dir": lambda: repo.anchor,
        "git-remote": lambda: repo.remote or "origin",
        "worktrees-root": lambda: repo.worktree_root,
        "src-dir": lambda: config.srcroot,
        "config-dir": lambda: str(cfg.project_dir()),
        "machine": lambda: config.machine,
        "platform": lambda: config.platform,
        "project": lambda: config.repo_name,
    }
    if key in project_values:
        print(project_values[key]())
        return 0

    if key == "pr-enabled":
        print("true" if repo.pr.enabled else "false")
        return 0
    if key == "pr-required":
        print("true" if repo.pr.required else "false")
        return 0
    if key == "pr-provider":
        print(repo.pr.provider if repo.pr.enabled else "")
        return 0
    if key == "pr-profile":
        from . import pr_config

        print(pr_config._pr_flow_profile(repo).profile)
        return 0
    if key == "repo-remote":
        from . import pr_config

        print(pr_config._resolve_repo_remote(config, repo))
        return 0

    if key not in {
        "worktree-dir",
        "worktree-id",
        "session-scope-id",
        "worktree-state-dir",
        "owner-ref",
    }:
        output.err(f"Unknown key: {key!r}. Use 'get keys' to list available keys.")
        return 1

    import subprocess
    from agent_procutil import no_window_kwargs
    from . import git_ops, tracking, worktree_identity

    wt_id = worktree_identity._infer_worktree_id_from_cwd(config)
    if not wt_id and session_id:
        if not session_wt_id:
            try:
                session_wt_id = tracking.find_worktree_id_by_session(session_id)
            except Exception:
                session_wt_id = None
        if not session_wt_id and session_cwd is not None:
            try:
                session_wt_id = tracking.find_worktree_id_by_cwd(str(session_cwd))
            except Exception:
                session_wt_id = None
        wt_id = session_wt_id
    identity_cwd: str | Path = session_cwd if session_cwd is not None else os.getcwd()
    current_worktree = worktree_identity._worktree_path_for_id(
        config,
        wt_id,
        cwd=identity_cwd,
    )
    state_scope_id = wt_id
    session_is_anchor = False
    if session_cwd is not None and not wt_id:
        try:
            proc = subprocess.run(
                ["git", "-C", str(session_cwd), "rev-parse", "--show-toplevel"],
                capture_output=True,
                text=True,
                timeout=5,
                env=git_ops.repository_identity_env(),
                stdin=subprocess.DEVNULL,
                **no_window_kwargs(),
            )
            session_is_anchor = proc.returncode == 0 and git_ops._normalize_wt_path(
                proc.stdout.strip()
            ) == git_ops._normalize_wt_path(str(repo.anchor))
        except Exception:
            session_is_anchor = False
    if not state_scope_id and (
        _cwd_inside_project(Path(repo.anchor)) or session_is_anchor
    ):
        state_scope_id = tracking.ANCHOR_ID

    if key == "worktree-state-dir" and session_id and not state_scope_id:
        output.err(
            f"Cannot resolve state directory for session {session_id!r}; "
            "the session is unknown or is not associated with an adopted project."
        )
        return 1

    state_dir = cfg.project_dir() / "worktrees" / state_scope_id if state_scope_id else None
    if key == "worktree-state-dir" and state_dir is not None:
        try:
            state_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            output.err(f"Cannot create worktree state directory: {exc}")
            return 1

    session_scope_id = wt_id or (
        f"anchor-{config.repo_name}"
        if state_scope_id == tracking.ANCHOR_ID and config.repo_name
        else ""
    )
    worktree_values: dict[str, Callable[[], object]] = {
        "worktree-dir": lambda: current_worktree,
        "worktree-id": lambda: wt_id or "",
        "session-scope-id": lambda: session_scope_id,
        "worktree-state-dir": lambda: (str(state_dir) if state_dir is not None else ""),
        "owner-ref": lambda: (
            worktree_identity.reference_owner(config, wt_id, config.repo_name, session_id)
            if wt_id
            else ""
        ),
    }
    print(worktree_values[key]())
    return 0
