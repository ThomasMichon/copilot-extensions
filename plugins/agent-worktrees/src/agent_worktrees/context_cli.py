"""Context/introspection CLI surfaces extracted from ``__main__``.

This module holds read-only or configuration-resolution command handlers and
their parser registration so ``__main__.py`` can stay a thin composition root.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path
from collections.abc import Callable
from types import ModuleType
from typing import Any, ParamSpec, Protocol, TypeVar, cast

from agent_procutil import no_window_kwargs

from . import config as cfg
from . import output
from . import git_ops, sessions, state_root as state_root_mod, tracking
from . import installer as inst
from . import installation_cli, machine_instructions, pr_config, session_binding_cli, status_updater_cli
from . import worktree_identity
from . import context_capabilities
from .context_get_keys import GET_KEYS as _GET_KEYS, PR_GRAFT_DEPENDENT_KEYS as _PR_GRAFT_DEPENDENT_KEYS
from . import cli_pr_reminders

_pr_reminder_for = cli_pr_reminders.reminder_for
_emit_pr_reminder = cli_pr_reminders.emit

_P = ParamSpec("_P")
_R = TypeVar("_R")


class _ConfigurationEmitter(Protocol):
    def __call__(self, config: cfg.Config, *, cwd: str) -> int: ...


def _core() -> ModuleType:
    from . import __main__ as core

    return core


def _core_helper(name: str, local: Callable[_P, _R]) -> Callable[_P, _R]:
    candidate = vars(_core()).get(name)
    if callable(candidate) and candidate is not local:
        return cast(Callable[_P, _R], candidate)
    return local


def _resolve_active_project(
    *args: object, **kwargs: object,
) -> tuple[str | None, Path | None]:
    resolve: Callable[..., tuple[str | None, Path | None]] = _core()._resolve_active_project
    return resolve(*args, **kwargs)


def _cwd_is_inside_project(*args: object, **kwargs: object) -> bool:
    inside: Callable[..., bool] = _core()._cwd_is_inside_project
    return inside(*args, **kwargs)


def _in_ssh_session(*args: object, **kwargs: object) -> bool:
    from . import resolve_machine_cli

    in_ssh = _core_helper("_in_ssh_session", resolve_machine_cli._in_ssh_session)
    return in_ssh(*args, **kwargs)


def add_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    sub.add_parser(
        "install-status",
        help="Show installation status",
    )
    sub.add_parser(
        "installer-readiness",
        help="Emit the plugin-owned installer/readiness contract state as JSON",
    )

    p = sub.add_parser(
        "deploy-instructions",
        help="Retire migrated managed instruction files (machine identity now via the session-machine hook)",
    )
    p.add_argument(
        "--machine", default=None, help="Machine name (auto-detected from config if omitted)"
    )

    sub.add_parser(
        "machine-context",
        help="Emit machine identity as sessionStart additionalContext (hook entrypoint; cwd-gated)",
    )

    p = sub.add_parser("get", help="Query project paths and config values")
    p.add_argument("key", help="Key to query (use 'keys' to list available keys)")
    p.add_argument(
        "--session-id",
        dest="session_id",
        default=None,
        help="Resolve worktree-scoped keys (worktree-dir) from this "
        "session when cwd is HOME (bare resume) -- binding-first, "
        "not cwd inference",
    )

    p = sub.add_parser(
        "picker-paths",
        help="Emit Picker-owned runtime paths as JSON",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit the versioned path payload as JSON",
    )

    p = sub.add_parser(
        "picker-bootstrap",
        help="Emit the production Picker bootstrap decisions as JSON",
    )
    p.add_argument(
        "--project-config",
        action="store_true",
        help="Include effective repository and validated machine scalars in JSON",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit the versioned bootstrap payload as JSON",
    )

    p = sub.add_parser(
        "repair-stale-anchor",
        help="Best-effort repair when this machine is missing from the anchor roster",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit the versioned repair payload as JSON",
    )
    from . import picker_reconcile_cli
    picker_reconcile_cli.add_parsers(sub)

    sp = sub.add_parser(
        "state-root",
        help="Resolve where efforts/visions/logs are written (stateless-harness "
        "aware; --json / --repo NAME)",
    )
    sp.add_argument("--json", action="store_true", help="Emit the full resolution as JSON")
    sp.add_argument(
        "--repo",
        default=None,
        metavar="NAME",
        help="Explicit override: resolve this registered repo",
    )

    sub.add_parser(
        "coordination-readiness",
        help="Emit versioned claim-coordination readiness as JSON",
    )

    sp = sub.add_parser(
        "config-root",
        help="Resolve the guarded machine-local config root (run 'config-root --help')",
    )
    sp.add_argument(
        "--destination",
        default=None,
        metavar="PATH",
        help="Validate an explicit root instead of resolving the default root",
    )
    sp.add_argument(
        "--json",
        action="store_true",
        help="Emit config_root/source/repo/stateless/bound/error as JSON",
    )

    sub.add_parser(
        "knowledge",
        help="Harness/knowledge pairing utilities (run 'knowledge --help')",
    )


def _resolve_lease_origin() -> str:
    """Resolve the Git-ref lease store origin URL -- the **harness identity**."""
    try:
        from . import lease_config

        return lease_config.load_lease_settings().origin
    except Exception:
        return ""


def cmd_deploy_instructions(args: argparse.Namespace) -> int:
    """Retire migrated managed instruction files for the current machine."""
    project = cfg.project_name()
    repo_dir = worktree_identity._find_repo_dir()
    if not repo_dir:
        output.err("Cannot find repo root")
        return 1

    machine = args.machine
    if not machine:
        try:
            config = cfg.load_config()
            machine = config.machine
        except Exception:
            machine = cfg.detect_machine(repo_dir)

    try:
        registry = cfg.load_machines_yaml(repo_dir)
    except FileNotFoundError:
        output.skipped("No machines.yaml found (optional)")
        _core_helper("_cleanup_stale_instructions", installation_cli._cleanup_stale_instructions)(cfg.project_dir(project))
        return 0
    except ValueError as exc:
        output.err(f"Cannot load machines.yaml: {exc}")
        return 1

    if machine not in registry:
        output.err(f"Machine '{machine}' not found in machines.yaml")
        return 1

    proj_dir = cfg.project_dir(project)
    proj_dir.mkdir(parents=True, exist_ok=True)
    _core_helper("_deploy_copilot_instructions", installation_cli._deploy_copilot_instructions)(
        proj_dir,
        registry[machine],
        project=project,
    )
    return 0


def cmd_machine_context(args: argparse.Namespace) -> int:
    """sessionStart hook entrypoint: emit machine identity as additionalContext."""
    del args
    import json as _json
    import yaml
    from machine_transport import resolve_local_execution_context

    def platform_name() -> str:
        detector: Callable[[], str] = vars(cfg)["detect_platform"]
        return detector()

    def hostname() -> str:
        reader: Callable[[], str] = vars(cfg)["socket"].gethostname
        return reader()

    def _empty() -> int:
        print("{}")
        return 0

    try:
        project, _assumed = _core()._resolve_active_project(None)
    except Exception:
        return _empty()
    if not project:
        return _empty()
    try:
        cfg.set_active_project(project)
    except Exception:
        pass

    try:
        config = cfg.load_config()
    except Exception as exc:
        print(f"warning: Cannot load machine context config: {exc}", file=sys.stderr)
        return _empty()

    project = getattr(config, "repo_name", "") or project
    machine = getattr(config, "machine", "") or ""
    if not project or not machine:
        return _empty()

    def _identity_only() -> int:
        raw = machine_instructions.render_unresolved_context(
            machine, project=project, platform=platform_name(), hostname=hostname(),
        )
        print(_json.dumps({"additionalContext": raw}))
        return 0

    repo_dir: str | Path | None
    try:
        repo_dir = config.default_repo.anchor
    except Exception:
        repo_dir = worktree_identity._find_repo_dir()
    if not repo_dir:
        return _identity_only()

    try:
        registry = cfg.load_machines_yaml(repo_dir, config=config)
    except FileNotFoundError:
        registry = {}
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(f"warning: Cannot load machine topology: {exc}", file=sys.stderr)
        return _identity_only()

    try:
        context = resolve_local_execution_context(
            registry, hostname=hostname(), environment=platform_name(),
            configured_machine=getattr(config, "configured_machine", None),
        )
    except ValueError as exc:
        print(f"warning: Cannot resolve machine metadata: {exc}", file=sys.stderr)
        return _identity_only()

    try:
        entry = registry.get(context.customization_key) if context.customization_key else None
        raw = machine_instructions.render_local_context(
            context, entry=entry, project=project,
        ).rstrip()
    except Exception as exc:
        print(f"warning: Cannot render machine context: {exc}", file=sys.stderr)
        return _identity_only()
    if not raw:
        return _empty()

    print(_json.dumps({"additionalContext": raw}))
    return 0


def cmd_get(args: argparse.Namespace) -> int:
    """Query project paths and config values -- machine-readable output."""
    key: str = args.key

    if key == "keys":
        for k, desc in _GET_KEYS.items():
            print(f"{k:16s}  {desc}")
        return 0

    session_id = getattr(args, "session_id", None)
    session_wt_id = None
    session_cwd = None
    if session_id:
        session_wt_id = _core_helper("_activate_session_binding", session_binding_cli._activate_session_binding)(session_id)
        if not session_wt_id:
            try:
                session_cwd = sessions.session_cwd(session_id)
            except Exception:
                session_cwd = None
            if session_cwd is not None:
                _core_helper("_activate_project_for_path", status_updater_cli._activate_project_for_path)(str(session_cwd))
        if not cfg.active_project():
            # Neither the session's binding nor its recorded cwd names an adopted
            # project (it started outside one): resolve from the caller's own
            # directory, as every project-scoped command does. The session's cwd
            # then carries no identity here.
            session_cwd = None
            _core_helper("_activate_project_for_path", status_updater_cli._activate_project_for_path)(None)

    if context_capabilities.emit(key):
        return 0
    if key == "execution-identity":
        from .execution_identity_read import cmd_get_execution_identity

        return cmd_get_execution_identity()
    with getattr(cfg, "cached_load_config_scope", contextlib.nullcontext)():
        try:
            config = cfg.load_config(
                include_control_plane_related_pr=key in _PR_GRAFT_DEPENDENT_KEYS,
                include_knowledge_preferences=False)
        except Exception as e:
            output.err(f"Cannot load config: {e}")
            return 1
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
        project_values = {
            "repo-dir": lambda: repo.anchor,
            "git-remote": lambda: repo.remote or "origin",
            "worktrees-root": lambda: repo.worktree_root,
            "src-dir": lambda: config.srcroot,
            "config-dir": lambda: str(cfg.project_dir()),
            "machine": lambda: config.machine,
            "platform": lambda: config.platform,
            "project": lambda: config.repo_name,
            "lease-origin": lambda: _core_helper("_resolve_lease_origin", _resolve_lease_origin)(),
        }
        if key in project_values:
            print(project_values[key]())
            return 0

    wt_id = _core()._infer_worktree_id_from_cwd(config)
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
    identity_cwd = session_cwd if session_cwd is not None else os.getcwd()
    current_worktree = _core()._worktree_path_for_id(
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
    if not state_scope_id and (_core()._cwd_is_inside_project(Path(repo.anchor)) or session_is_anchor):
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
    values: dict[str, Callable[[], object]] = {
        "worktree-dir": lambda: current_worktree,
        "worktree-id": lambda: wt_id or "",
        "session-scope-id": lambda: session_scope_id,
        "worktree-state-dir": lambda: (str(state_dir) if state_dir is not None else ""),
        "owner-ref": lambda: (
            worktree_identity.reference_owner(config, wt_id, config.repo_name, session_id)
            if wt_id
            else ""
        ),
        "repo-remote": lambda: _core_helper("_resolve_repo_remote", pr_config._resolve_repo_remote)(config, repo),
        "pr-enabled": lambda: "true" if repo.pr.enabled else "false",
        "pr-required": lambda: "true" if repo.pr.required else "false",
        "pr-provider": lambda: repo.pr.provider if repo.pr.enabled else "",
        "pr-profile": lambda: _core_helper("_pr_flow_profile", pr_config._pr_flow_profile)(repo).profile,
    }

    if key not in values:
        output.err(f"Unknown key: {key!r}. Use 'get keys' to list available keys.")
        return 1

    print(values[key]())
    return 0


def cmd_picker_paths(args: argparse.Namespace) -> int:
    """Emit the Picker's low-frequency runtime paths as a versioned payload."""
    payload = {
        "version": 1,
        "install_dir": str(cfg.install_dir()),
        "installed_plugins_dir": str(cfg.copilot_home(fallback_home=cfg._home()) / "installed-plugins"),
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2))
    else:
        print(payload["install_dir"])
    return 0


def cmd_picker_bootstrap(args: argparse.Namespace) -> int:
    """Emit the project/cwd/live bootstrap decisions the Picker needs."""
    project = cfg.project_name()
    resolved, anchor = _resolve_active_project(project)
    if not resolved:
        return output._json_error(f"unknown project {project!r}")
    should_switch = bool(anchor is not None and not _cwd_is_inside_project(anchor))
    invocation_cwd = _core()._INVOCATION_CWD or Path.cwd()
    from .worktree_identity import tracked_invocation_record

    record = tracked_invocation_record(invocation_cwd, project=resolved, anchor=anchor)
    payload = {
        "version": 1,
        "project": resolved,
        "should_switch_cwd": should_switch,
        "cwd": str(anchor.resolve()) if should_switch and anchor is not None else None,
        "workspace": record.worktree_path if record is not None and record.repo == resolved else None,
        "default_live": not _in_ssh_session(),
    }
    if getattr(args, "json", False):
        project_config: dict[str, str | None] = {"config_dir": str(cfg.project_dir(resolved))}
        payload["project_config"] = project_config
        if getattr(args, "project_config", False):
            from .execution_spaces import require_current_execution_space

            try:
                config = cfg.load_config(
                    include_control_plane_related_pr=False, project=resolved,
                )
                require_current_execution_space(config)
                project_config.update(
                    repo_dir=str(config.default_repo.anchor), machine=config.machine,
                    configured_machine=config.configured_machine,
                )
            except Exception as exc:
                return output._json_error(f"Cannot resolve Picker project configuration: {exc}")
        output._json_output(payload)
    else:
        print(payload["project"])
    return 0


def cmd_repair_stale_anchor(args: argparse.Namespace) -> int:
    """Run the stale-anchor self-heal as a targeted, versioned JSON action."""
    from . import update_runtime

    try:
        config = cfg.load_config()
    except Exception as exc:
        return output._json_error(str(exc))
    before = update_runtime._self_entry_present(config)
    updated = update_runtime._heal_stale_anchor_if_self_missing(config)
    after = update_runtime._self_entry_present(updated)
    payload = {
        "version": 1,
        "project": cfg.project_name(),
        "status": "unchanged" if before else ("repaired" if after else "still-missing"),
        "self_present_before": before,
        "self_present_after": after,
    }
    if getattr(args, "json", False):
        output._json_output(payload)
    else:
        print(payload["status"])
    return 0


def cmd_install_status(args: argparse.Namespace) -> int:
    del args
    inst.show_install_status()
    return 0


def cmd_installer_readiness(args: argparse.Namespace) -> int:
    del args
    from .installer_readiness import emit, evaluate

    return emit(evaluate())


_UNTRACKED_WORKTREE_ERROR = "current directory is not a tracked worktree"


def _untracked_pair_context(
    pair: state_root_mod.StatePair,
    config: cfg.Config | None,
    cwd: str,
    *,
    config_error: str | None = None,
) -> tuple[dict[str, Any], str | None]:
    payload = pair.as_dict()
    if pair.error != _UNTRACKED_WORKTREE_ERROR:
        return payload, None

    try:
        git_root = state_root_mod._git_toplevel(cwd)
        checkout_path = git_root or str(Path(cwd).resolve(strict=False))
        anchor = None
        if config is not None:
            try:
                anchor = config.default_repo.anchor
            except KeyError:
                pass
        checkout_kind = (
            "anchor"
            if state_root_mod._same_path(checkout_path, anchor)
            else "untracked"
        )

        state_root = None
        state_root_error = config_error
        if config is not None:
            state_root = state_root_mod.resolve_state_root(config, cwd=cwd)
    except Exception as exc:
        # Optional diagnostics must never replace the strict pair failure.
        payload["state_root_error"] = (
            f"additional state-root context unavailable: {exc}"
        )
        return payload, None

    if state_root is not None:
        root_payload = state_root.as_dict()
        payload.update(
            {
                key: value
                for key, value in root_payload.items()
                if key != "error"
            }
        )
        state_root_error = root_payload["error"]
    if state_root_error:
        payload["state_root_error"] = state_root_error

    is_anchor = checkout_kind == "anchor"
    payload.update(
        {
            "checkout": {"kind": checkout_kind, "path": checkout_path},
            "error_code": (
                "CURRENT_CHECKOUT_IS_ANCHOR"
                if is_anchor
                else "CURRENT_DIRECTORY_UNTRACKED"
            ),
            "message": (
                "The current directory is the registered repository anchor, "
                "not a tracked worktree. The state root can still be used for "
                "read-only access, but no unique writable pair can be selected "
                "from an anchor."
                if is_anchor and state_root and state_root.bound
                else "The current directory is not a tracked worktree, so no "
                "unique writable pair can be selected."
            ),
            "recovery": {
                "read_only_path": (
                    state_root.path if state_root and state_root.bound else None
                ),
                "read_only": (
                    "Use the resolved state_root for read-only access."
                    if state_root and state_root.bound
                    else "Run `agent-worktrees state-root --json` after "
                    "repairing the project binding or configuration."
                ),
                "writable": (
                    "Run `agent-worktrees state-root --pair` from a tracked "
                    "worktree."
                ),
            },
        }
    )
    return payload, payload["message"]


def _state_root_pair(json_out: bool) -> int:
    """Resolve the paired (harness/knowledge sibling) worktree of the cwd."""
    config_error = None
    try:
        config = cfg.load_config()
    except (OSError, RuntimeError, ValueError) as exc:
        config = None
        config_error = str(exc)
    cwd = os.getcwd()
    pair = state_root_mod.resolve_pair(config, cwd=cwd)
    payload, guidance = _untracked_pair_context(
        pair, config, cwd, config_error=config_error
    )
    if json_out:
        print(json.dumps(payload, indent=2))
    elif pair.sibling and not pair.error:
        print(pair.sibling.path)
    elif pair.error:
        print(pair.error, file=sys.stderr)
        if guidance:
            print(guidance, file=sys.stderr)
            recovery = payload.get("recovery", {})
            if recovery.get("read_only_path"):
                print(
                    f"Read-only state root: {recovery['read_only_path']}",
                    file=sys.stderr,
                )
            print(recovery["writable"], file=sys.stderr)
    return 0 if pair.paired and pair.sibling and not pair.error else 3


def cmd_state_root_dispatch(argv: list[str]) -> int:
    """Resolve the state root (where efforts/visions/logs should be written)."""
    p = argparse.ArgumentParser(
        prog="agent-worktrees state-root",
        description=(
            "Resolve the repo checkout where personal state (efforts, visions, "
            "logs) should be written for the current launch context."
        ),
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit the full resolution as JSON (state_root/source/repo/"
        "stateless/bound/error) instead of the bare path.",
    )
    p.add_argument(
        "--repo",
        default=None,
        metavar="NAME",
        help="Explicit override: resolve this registered repo's checkout "
        "(target the harness itself or a product repo, ignoring the "
        "stateless binding).",
    )
    p.add_argument(
        "--pair",
        action="store_true",
        help="Resolve the PAIRED worktree (the citadel -harness/-knowledge "
        "sibling of the current worktree): print the sibling's checkout "
        "path, or JSON (pair_id/role/sibling id/role/path/kind) with "
        "--json. Exit 3 when the current worktree is unpaired/untracked; "
        "an untracked anchor still reports its resolved read-only state root.",
    )
    p.add_argument(
        "--conduct",
        action="store_true",
        help='Emit the sessionStart "the user\'s state repo" definition '
        "(Markdown) binding the term to the resolved checkout, for the "
        "session-conduct hook. Always exits 0 (prints an unbound notice "
        "when no state repo is bound).",
    )
    p.add_argument(
        "--configuration",
        action="store_true",
        help="Read owner-qualified configuration identity, binding and source roots.",
    )
    try:
        args = p.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)

    if args.configuration:
        from .config_sources import configuration_request_valid

        validate_configuration: Callable[[argparse.Namespace], bool] = configuration_request_valid
        if not validate_configuration(args):
            return 2
    if args.pair:
        return _state_root_pair(args.json)

    config = cfg.load_config(
        include_control_plane_related_pr=False,
        include_knowledge_preferences=args.conduct,
    )
    if args.configuration:
        from .config_sources import emit_configuration_report

        emit_configuration: _ConfigurationEmitter = emit_configuration_report
        return emit_configuration(config, cwd=os.getcwd())
    res = state_root_mod.resolve_state_root(config, repo_override=args.repo)

    if args.conduct:
        launch_path = state_root_mod._git_toplevel(os.getcwd())
        try:
            launch_anchor = config.default_repo.anchor
        except KeyError:
            launch_anchor = None
        pair = state_root_mod.resolve_pair(config, cwd=os.getcwd())
        print(
            state_root_mod.state_repo_definition(
                res,
                pair=pair,
                launch_path=launch_path,
                launch_anchor=launch_anchor,
            )
        )
        return 0

    if args.json:
        print(json.dumps(res.as_dict(), indent=2))
    else:
        if res.path:
            print(res.path)
        if res.error:
            print(res.error, file=sys.stderr)
    return 0 if res.path else 3


def cmd_coordination_readiness_dispatch(argv: list[str]) -> int:
    """Emit the versioned preflight for claim-producing integrations."""
    from .coordination_readiness_cli import dispatch

    return dispatch(argv)


def cmd_config_root_dispatch(argv: list[str]) -> int:
    """Resolve the guarded machine-local root for supported setup writers."""
    p = argparse.ArgumentParser(
        prog="agent-worktrees config-root",
        description=(
            "Resolve the machine-local configuration root for the current "
            "project and reject an explicit stateless-checkout destination."
        ),
    )
    p.add_argument(
        "--destination",
        default=None,
        metavar="PATH",
        help=(
            "Validate an explicit configuration root instead of resolving the "
            "default machine-local root"
        ),
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit config_root/source/repo/stateless/bound/error as JSON",
    )
    try:
        args = p.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)

    try:
        if args.destination and not cfg.active_project():
            res = state_root_mod.validate_config_destination(args.destination)
        else:
            project = cfg.project_name()
            res = state_root_mod.resolve_config_root(
                cfg.load_config(),
                destination=args.destination,
                project=project,
            )
    except (OSError, RuntimeError, ValueError) as exc:
        res = state_root_mod.ConfigRoot(
            None,
            "explicit" if args.destination else "machine_local",
            "",
            False,
            False,
            error=str(exc),
        )
    if args.json:
        print(json.dumps(res.as_dict(), indent=2))
    else:
        if res.path:
            print(res.path)
        if res.error:
            print(res.error, file=sys.stderr)
    return 0 if res.path else 3


def cmd_knowledge_dispatch(argv: list[str]) -> int:
    """Manage the launch-time harness/knowledge composition boundary."""
    if argv and argv[0] in ("control-plane", "repair-pair"):
        from . import control_plane_cli, knowledge_pair_recovery

        return (control_plane_cli.main if argv[0] == "control-plane" else knowledge_pair_recovery.main)(argv[1:])
    p = argparse.ArgumentParser(
        prog="agent-worktrees knowledge",
        description=(
            "Manage machine-local composition between a stateless harness and "
            "its paired private knowledge checkout."
        ),
    )
    sub = p.add_subparsers(dest="command")
    sub.add_parser("repair-pair", help="Inspect or restore an existing harness's knowledge companion")
    sub.add_parser(
        "control-plane",
        help="Read the declared harness/knowledge roles from an explicit topology",
    )
    compose_p = sub.add_parser(
        "compose-plugins",
        help=(
            "Compose the paired knowledge checkout's local and remote plugin "
            "settings into the harness settings.local.json"
        ),
    )
    compose_p.add_argument(
        "--cwd",
        default=None,
        help=(
            "Resolve the tracked pair containing this path (defaults to the "
            "current directory; launchers pass the real worktree for Bare resume)"
        ),
    )
    compose_p.add_argument(
        "--harness-path",
        default=None,
        help="Explicit harness checkout (requires --knowledge-path; bypasses pair lookup)",
    )
    compose_p.add_argument(
        "--knowledge-path",
        default=None,
        help="Explicit knowledge checkout (requires --harness-path; bypasses pair lookup)",
    )
    compose_p.add_argument(
        "--json", action="store_true", help="Emit the composition summary as JSON"
    )
    compose_p.add_argument(
        "--prepare-projections", action="store_true",
        help="Compatibility flag: prepare launch tools and remove retired "
        "instruction copies after composition; no instructions are copied",
    )
    try:
        args = p.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    if args.command != "compose-plugins":
        p.print_help()
        return 2
    if bool(args.harness_path) != bool(args.knowledge_path):
        print(
            "agent-worktrees knowledge compose-plugins: error: --harness-path "
            "and --knowledge-path must be supplied together",
            file=sys.stderr,
        )
        return 2

    from . import knowledge_plugins

    try:
        if args.harness_path:
            summary = knowledge_plugins.compose(args.harness_path, args.knowledge_path)
        else:
            _core_helper("_activate_project_for_path", status_updater_cli._activate_project_for_path)(args.cwd)
            summary = knowledge_plugins.compose_from_pair(cwd=args.cwd)
        if args.prepare_projections:
            from dataclasses import asdict
            from . import local_cache_refresh

            root = args.harness_path or args.cwd or os.getcwd()
            result = local_cache_refresh.prepare_for_launch(root)
            summary["projections"] = asdict(result)
            if result.status not in ("ready", "skipped"):
                if args.json:
                    print(json.dumps(summary, indent=2))
                return 3
    except knowledge_plugins.KnowledgePluginError as exc:
        summary = {
            "action": "error",
            "paired": False,
            "sanitized": False,
            "error": str(exc),
        }
        if isinstance(exc, knowledge_plugins.KnowledgeRedirectError):
            summary["redirect_diagnostics"] = exc.redirect_diagnostics
        if args.json:
            print(json.dumps(summary, indent=2))
        else:
            print(f"Knowledge plugin preflight failed: {exc}", file=sys.stderr)
        return 3

    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        outcome = summary["action"]
        if outcome == "composed":
            action = "Updated" if summary["changed"] else "Verified"
            print(f"{action} knowledge plugin overlay: {summary['settings_local']}")
            print(f"  knowledge: {summary['knowledge_path']}")
            if summary["marketplaces"]:
                print(f"  marketplaces: {', '.join(summary['marketplaces'])}")
            if summary["enabled_plugins"]:
                print(f"  enabled: {', '.join(summary['enabled_plugins'])}")
            conflicts = summary["conflicts"]
            if conflicts["marketplaces"] or conflicts["enabled_plugins"]:
                print(
                    "  preserved conflicting harness/unmanaged settings: "
                    f"{len(conflicts['marketplaces'])} marketplace(s), "
                    f"{len(conflicts['enabled_plugins'])} plugin enable(s)",
                    file=sys.stderr,
                )
        elif outcome == "retired":
            print(f"Retired stale knowledge plugin overlay: {summary['settings_local']}")
            print(f"  pair error: {summary['pair_error']}")
        else:
            print(f"Knowledge plugin preflight: no-op ({summary['pair_error']})")
    return 0


def cmd_reconcile_marketplaces(args: argparse.Namespace) -> int:
    """Deprecated no-op compatibility shim for the retired command."""
    if args.stdin:
        try:
            sys.stdin.read()
        except OSError:
            pass
    if args.session_start:
        print("{}")
    elif args.json:
        print(json.dumps({"action": "no-op", "changed": False, "reason": "retired"}, indent=2))
    else:
        print("Marketplace source overrides were retired; nothing to reconcile.")
    return 0
