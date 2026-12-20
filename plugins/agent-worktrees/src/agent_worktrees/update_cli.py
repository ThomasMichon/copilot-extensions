"""Update / reconcile CLI surfaces extracted from ``__main__``."""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, TypeVar, cast

from . import config as cfg
from . import output, services as svc
from . import picker_profiles_cli, services_cli
from . import update_events as _events, update_options, update_runtime_plan, update_acquisition
from . import update_auth_context as _auth
from . import worktree_identity
from .installer_run import InstallerLaunchError
from .reconcile_freshness import check_runtime_freshness
from .update_integration import PROJECT_INTEGRATION_CAPABILITY as PROJECT_INTEGRATION_CAPABILITY, run_selected
from .update_runtime import describe_copilot_spawn_error as _describe_copilot_spawn_error
from .update_runtime import _run_engine_installer
from .update_installer_process import (  # noqa: F401 - compatibility seams used by the plan collector
    _installer_timeout as _installer_timeout,
    installer_deadline_status as installer_deadline_status,
)
from .update_runtime import (
    _invocation_update_context as _invocation_update_context,
    _project_update_context as _project_update_context,
)

_F = TypeVar("_F", bound=Callable[..., Any])


def _core() -> ModuleType:
    from . import __main__ as core

    return core


def _core_helper(name: str, local: _F) -> _F:
    candidate = vars(_core()).get(name)
    if callable(candidate) and candidate is not local:
        return cast(_F, candidate)
    return local


def _resolve_copilot(*args: Any, **kwargs: Any) -> str | None:
    return cast("str | None", _core()._resolve_copilot(*args, **kwargs))


def _usable_worktree_manager(*args: Any, **kwargs: Any) -> Any:
    return _core()._usable_worktree_manager(*args, **kwargs)


def _exec_worktree_manager(*args: Any, **kwargs: Any) -> int | None:
    return cast("int | None", _core()._exec_worktree_manager(*args, **kwargs))


def _refresh_terminal_profiles(*args: Any, **kwargs: Any) -> Any:
    return picker_profiles_cli._refresh_terminal_profiles(*args, **kwargs)


def _resolve_environment(*args: Any, **kwargs: Any) -> Any:
    return _core_helper("_resolve_environment", services_cli._resolve_environment)(*args, **kwargs)


def add_parsers(sub: Any) -> None:
    from .update_launch_cli import add_parsers as add_launch_parsers
    from .plugin_preparation import add_parsers as add_payload_parsers

    add_launch_parsers(sub)
    add_payload_parsers(sub)
    p = sub.add_parser("update", help="Re-deploy from repo", allow_abbrev=False)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--detach", action="store_true", help="Submit a durable update request without waiting")
    mode.add_argument("--wait", action="store_true", help="Observe the durable update through completion (default)")
    mode.add_argument("--supervised-debug", action="store_true",
                      help="Execute in the foreground under the same exclusive update authority")
    mode.add_argument("--request-status", metavar="ID", help="Read a durable update request without installing")
    mode.add_argument("--recovery-status", action="store_true", help="Read restart-confirmed settlement availability")
    mode.add_argument(
        "--recover-after-restart", action="store_true",
        help="Settle interrupted requests only after a kernel-confirmed restart; never replay",
    )
    mode.add_argument(
        "--recover-for-repair", action="store_true",
        help="Authorize release of interrupted queue fences for repair, without cleanup proof; no update runs",
    )
    p.add_argument(
        "--recreate-venv",
        action="store_true",
        help="Force full venv recreation (cannot run from managed venv)",
    )
    p.add_argument(
        "--skip-modules",
        nargs="*",
        default=None,
        metavar="MODULE",
        help="Skip module updates (all if no names given, or named modules)",
    )
    p.add_argument(
        "--no-anchor-sync",
        action="store_true",
        help="Skip fast-forwarding the managed repo anchor(s) after update",
    )
    p.add_argument(
        "--no-prune-pivots",
        action="store_true",
        help="Skip auto-removing legitimately stale Picker pivot manifest "
        "entries after update (duplicate/identity-mismatch/missing-target/"
        "invalid-entry findings whose plugin has a live, correct manifest "
        "elsewhere in the registry -- never a legacy-unattributed or "
        "not-enabled finding; those still need a human).",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="Re-run every plugin payload update and re-deploy every runtime "
        "installer even when the payload and deployed versions already match "
        "(default: skip already-current payloads and runtimes for speed)",
    )
    p.add_argument(
        "--no-manager",
        action="store_true",
        help="Use the in-plugin updater through the execution queue, bypassing the "
        "Worktree Manager seam (the escape hatch the Manager "
        "itself re-enters through, and the DQ8 fallback)",
    )
    update_options.add_update_options(p)

    sub.add_parser("pre-launch", help="Check bootstrap staleness (JSON output)")

    sp = sub.add_parser("reconcile-plugins", help="Reconcile repo enabledPlugins payloads + gated runtimes (JSON)", allow_abbrev=False)
    sp.add_argument("--auto", action="store_true", help="Automatic reconciliation; honor the automatic-update hold")
    sp.add_argument(
        "--check-update",
        action="store_true",
        help="Revalidate one native runtime action from JSON stdin without executing it.",
    )
    sp.add_argument(
        "--machine", default=None, help="Machine name (auto-detected from hostname if omitted)"
    )
    sp.add_argument(
        "--repo", default=None, help="Repo path to reconcile (defaults to the resolved anchor)"
    )
    sp.add_argument(
        "--status", default=None, help="Write detached provisioning status JSON to this path"
    )
    sp.add_argument(
        "--apply",
        action="store_true",
        help="Execute the plan in-process (2-pass) instead of printing "
        "it. Used by the provision-check sessionStart shim.",
    )
    sp.add_argument(
        "--peek",
        action="store_true",
        help="Print the plan WITHOUT persisting the reconcile cache "
        "(read-only preview; no throttle side effects).",
    )
    sp.add_argument(
        "--with-payload-refresh",
        action="store_true",
        help="Include marketplace payload install/refresh phases "
        "(`copilot plugin install/update`). OFF by default: the "
        "programmatic path is runtime-only + pull-free. Only the "
        "Picker/operator update flow opts in (#1393).",
    )

    sp = sub.add_parser(
        "uninstall-plugins",
        help="Sweep every deployed core copilot-extensions plugin runtime "
        "via each plugin's own uninstall action (JSON; dry-run by default)",
    )
    sp.add_argument(
        "--apply",
        action="store_true",
        help="Actually invoke each plugin's uninstall action. Default is "
        "dry-run: print the plan (and any diagnostics naming what this "
        "sweep cannot remove) without touching anything.",
    )
    sp.add_argument(
        "--verify",
        action="store_true",
        help="Actually EXECUTE each covered plugin's own -DryRun/--dry-run "
        "preview against live system state (safe -- every covered plugin's "
        "uninstall walks the same code paths under that switch without "
        "touching anything) and fold its real captured output into the "
        "JSON, instead of only displaying the argv that would run. Mutually "
        "exclusive with --apply.",
    )


def cmd_update_request(args: argparse.Namespace) -> int:
    from .update_driver_cli import cmd_update_request as dispatch

    return dispatch(args)


def cmd_stage_request(args: argparse.Namespace) -> int:
    from .update_driver_json_cli import cmd_stage_request as dispatch

    return dispatch(args)


def cmd_reconcile_request(args: argparse.Namespace) -> int:
    from .update_driver_json_cli import cmd_reconcile_request as dispatch

    return dispatch(args)


def cmd_update(args: argparse.Namespace) -> int:
    """Update registered payloads/runtimes, integration and managed anchors.

    Ordinary updates use a usable Manager for self-update and ``--no-manager``
    re-entry. An absent/unhealthy Manager or explicit bypass uses the engine.
    Phase/target requests stay with the engine, preserving queue custody.
    """
    update_options.validate_auth_flags(args)
    from .project_update_controller import dispatch_update
    return dispatch_update(
        args, _auth.cmd_report, manager_handoff,
        lambda: _core_helper("_cmd_update_in_plugin", _cmd_update_in_plugin)(args),
    )


def manager_handoff(args: argparse.Namespace) -> int | None:
    """Preserve the existing Manager seam without executing a fallback install."""
    if getattr(args, "target", None) is not None or getattr(args, "phase", None):
        return None
    if not getattr(args, "no_manager", False):
        mgr = _usable_worktree_manager()
        if mgr:
            update_context_env = getattr(
                _core(), "_UPDATE_CONTEXT_ENV", "AGENT_WORKTREES_UPDATE_CONTEXT"
            )
            previous_context = os.environ.get(update_context_env)
            invocation_context = _core_helper(
                "_invocation_update_context", _invocation_update_context
            )()
            if invocation_context is not None:
                os.environ[update_context_env] = str(invocation_context)
            try:
                return _exec_worktree_manager(
                    mgr,
                    cfg.active_project(),
                    subcommand=["update", *_core_helper("_update_flags", _update_flags)(args)],
                )
            finally:
                if previous_context is None:
                    os.environ.pop(update_context_env, None)
                else:
                    os.environ[update_context_env] = previous_context
    return None


def _update_flags(args: argparse.Namespace) -> list[str]:
    """Forward update flags through the Manager, excluding its re-entry bypass."""
    return update_options.update_flags(args)


def _cmd_update_in_plugin(args: argparse.Namespace) -> int:
    """Run the update with auth scopes, outcome telemetry and human framing."""
    phase = getattr(args, "phase", None)
    with output.human_operation(f"update/phase/{phase}" if phase else "update/engine") as human:
        _events.start("engine")
        try:
            rc = _auth.run_update(args, _update_in_plugin_steps)
        except BaseException as exc:
            _events.finish(None, exc)
            raise
        rc_opt = _events.finish(rc, partial=True) if phase else _events.finish(rc)
        final_rc = rc if rc_opt is None else rc_opt
        if human is not None:
            detail = f"partial phase {phase}; full update not attempted; exit {final_rc}" if phase else f"exit {final_rc}"
            human.complete("done" if final_rc == 0 else "failed", detail)
        return final_rc


def _update_in_plugin_steps(args: argparse.Namespace) -> int:
    sources = None
    if getattr(args, "runtime_sources", None) is not None:
        from .update_runtime_source import parse_sources

        try:
            sources = parse_sources(args.runtime_sources)
        except (OSError, ValueError) as error:
            output.err(f"Runtime source selection: {error}")
            _events.record("runtime_preflight", "runtime-sources", f"invalid source selection: {error}")
            return 1
    if getattr(args, "target", None) is not None:
        from .installation_updates import update_target

        return update_target(args.target)
    phase = getattr(args, "phase", None)
    selected = frozenset(getattr(args, "plugin", None) or ())
    if phase in {"anchors", "prune"}:
        _events.enter("anchor_sync" if phase == "anchors" else "prune")
        name, helper = (
            ("_fast_forward_project_anchors", _fast_forward_project_anchors)
            if phase == "anchors" else
            ("_prune_stale_pivots_after_update", _prune_stale_pivots_after_update)
        )
        _core_helper(name, helper)()
        return 0
    if getattr(args, "recreate_venv", False):
        output.warn("--recreate-venv is not supported by the plugin-based update flow; use 'agent-worktrees install' instead")

    registered_targets = {} if phase == "integration" else dict(_core_helper("_registered_plugin_targets", _registered_plugin_targets)())
    if selected:
        selected_targets = update_options.select_plugin_targets(selected, registered_targets)
        if selected_targets is None:
            return 1
        registered_targets = selected_targets
    plugin_ref, payloads_ok = "agent-worktrees@copilot-extensions", True
    from .update_runtime_application import fallback_engine_payload, uses_decoupled_applications

    decoupled = uses_decoupled_applications(sources)
    if phase in (None, "payloads") and decoupled:
        if phase == "payloads":
            return 0
    elif phase in (None, "payloads"):
        _events.enter("payload_refresh")
        peers = {name: target for name, target in registered_targets.items() if name != "agent-worktrees"}
        update_registered = _core_helper("_update_registered_plugins", _update_registered_plugins)
        peer_options: dict[str, Any] = (
            {"allow_project_fallback": False} if phase == "payloads" and selected else {}
        )
        # --force repairs payloads: never skip an update on a catalog version match.
        force = bool(getattr(args, "force", False))
        if force and update_runtime._accepts_keyword(update_registered, "allow_version_skip"):
            peer_options["allow_version_skip"] = False
        if not selected or "agent-worktrees" in selected:
            output.info(f"Updating plugin: {plugin_ref}")
            engine_context = _auth._marketplace_context()
            engine_catalog = None
            if (phase is None or peers) and update_runtime._accepts_keyword(
                update_registered, "pre_refreshed_contexts",
            ):
                # Refresh the engine context once, up front, under the same
                # promoted-footprint isolation acquisition uses: an unchanged
                # engine payload may then skip its update, and the peer step
                # reuses this refresh instead of repeating it.
                from . import promoted_footprint_overlay, reconcile

                with promoted_footprint_overlay.promoted_acquisition_contexts(
                    [engine_context],
                    fallback_resolver=_core_helper(
                        "_project_update_context", update_runtime._project_update_context,
                    ),
                ) as effective_contexts:
                    effective_context = effective_contexts.get(engine_context, engine_context)
                    _auth.prepare_marketplace(effective_context, required=True)
                    _events.enter("payload_refresh")
                    engine_refreshed = _core_helper("_refresh_marketplace", _refresh_marketplace)(
                        reconcile.MARKETPLACE, cwd=effective_context,
                    )
                peer_options["pre_refreshed_contexts"] = {effective_context: engine_refreshed}
                if (
                    not force and engine_refreshed and effective_context == engine_context
                    and update_runtime._accepts_keyword(update_acquisition.acquire, "catalog_versions")
                ):
                    engine_catalog = update_acquisition.read_refreshed_catalog_versions(
                        reconcile.MARKETPLACE, cwd=engine_context,
                    )
            payload_status = update_acquisition.acquire(
                "agent-worktrees", "copilot-extensions", _resolve_copilot() or "copilot",
                cwd=engine_context, engine=True,
                **({"catalog_versions": engine_catalog} if engine_catalog is not None else {}),
            )
            payloads_ok = payload_status.startswith("OK")
            _events.record("payload_refresh", plugin_ref, payload_status,
                           changed=False if payload_status == "OK (current)" else None)
        if (
            payloads_ok
            and (phase is None or peers)
            and update_registered(peers, **peer_options) is False
        ):
            payloads_ok = False
        if not payloads_ok:
            output.err(
                "Required payload acquisition failed; no runtime installers or local "
                "integration will run. Resolve the reported failure and retry update."
            )
            return 1
        if phase == "payloads":
            return 0

    plugin_dir = fallback_engine_payload(
        _core_helper("_find_installed_plugin_dir", _find_installed_plugin_dir)(), sources,
    )
    if not plugin_dir:
        output.err("Cannot find installed plugin directory")
        output.err("Expected at ~/.copilot/installed-plugins/copilot-extensions/agent-worktrees/")
        _events.record("payload_refresh", plugin_ref, "installed payload missing")
        return 1

    output.info(f"Plugin source: {plugin_dir}")
    _events.enter("runtime_preflight")
    plat = cfg.detect_platform()
    if phase == "integration":
        return 0 if run_selected(plugin_dir, plat, controller_args=args) else 1
    force = getattr(args, "force", False)
    forced = update_options.forced_runtimes(args)
    skip_modules = getattr(args, "skip_modules", None)
    engine_step, module_plan, registered_plan = update_runtime_plan.plan_portfolio(
        plugin_dir, plat, skip_modules, force=force,
        targets=registered_targets, force_runtimes=forced, sources=sources,
        selected_plugins=selected if selected else (),
        isolated_engine=phase in {"preflight", "runtimes"},
    )
    portfolio = tuple(
        step for step in (engine_step, *module_plan, *registered_plan) if step is not None
    )
    if sources is not None:
        from .update_runtime_source import check_source_coverage

        try:
            check_source_coverage(sources, portfolio)
        except ValueError as error:
            output.err(f"Runtime preflight: {error}; no runtime installers will run")
            _events.record("runtime_preflight", "runtime-sources", f"invalid source selection: {error}")
            return 1
    if not update_options.check_forced_runtimes(
        args, registered_targets, plugin_dir,
        eligible={step.name for step in portfolio if step.eligible},
        phase="runtime_preflight",
    ):
        return 1
    blockers = [
        step for step in portfolio
        if step.required and step.blocked
    ]
    if blockers:
        for step in blockers:
            output.err(f"Runtime preflight: {step.name}: {step.status}")
            _events.record("runtime_preflight", f"{step.name}@copilot-extensions", step.status)
        output.err(
            "Required runtime preflight failed; no runtime installers or local "
            "integration will run. Resolve the reported blockers and retry update."
        )
        return 1

    if selected and not update_options.check_selected_runtimes(selected, portfolio):
        return 1
    if phase == "preflight":
        for step in portfolio:
            output.info(f"Runtime plan: {step.name}: {step.status or 'ready'} (not executed)")
        return 0
    from . import update_stage

    stage_status, stage_path, stage_lock = (
        update_stage.application_status() if engine_step is not None else ({}, None, None)
    )
    applied_fingerprint = (
        update_stage.fingerprint(plugin_dir)
        if stage_status.get("plugin_changed") and engine_step is not None and engine_step.source is None and not engine_step.status
        else ""
    )

    def acknowledge_engine() -> None:
        if applied_fingerprint and engine_step is not None and engine_step.runtime_root is not None:
            update_stage.acknowledge_applied(
                stage_status, plugin_dir, engine_step.runtime_root, applied_fingerprint,
                status=stage_path, lock=stage_lock,
            )

    if engine_step is not None:
        _events.enter("engine_runtime")
        if engine_step.status:
            output.ok(
                f"Runtime already at {engine_step.target_version} -- skipping installer "
                "(use --force to re-deploy)"
            )
            _events.record("engine_runtime", plugin_ref, "SKIPPED (current)", changed=False)
        else:
            rc = _run_engine_installer(
                list(engine_step.argv), plugin_dir, engine_step.deadline_s,
                engine_step.environment, runtime_root=engine_step.runtime_root,
                target_version=engine_step.target_version,
                **({"source_step": engine_step} if engine_step.source is not None else {}),
            )
            if rc != 0:
                return rc

    runtimes_ok = True
    if phase is None or module_plan:
        _events.enter("module_update")
        if (
            _core_helper("_update_modules", _update_modules)(
                plugin_dir,
                plat,
                skip_modules,
                force=force,
                targets=registered_targets,
                force_runtimes=forced,
                plan=module_plan,
            )
            is False
        ):
            runtimes_ok = False

    if phase is None or registered_plan:
        _events.enter("runtime_reconcile")
        if (
            _core_helper("_reconcile_registered_runtimes", _reconcile_registered_runtimes)(
                plugin_dir,
                plat,
                skip_modules,
                force=force,
                targets=registered_targets,
                force_runtimes=forced,
                plan=registered_plan,
            )
            is False
        ):
            runtimes_ok = False

    if phase == "runtimes":
        if runtimes_ok:
            acknowledge_engine()
        return 0 if runtimes_ok else 1

    if not getattr(args, "no_anchor_sync", False):
        _events.enter("anchor_sync")
        _core_helper("_fast_forward_project_anchors", _fast_forward_project_anchors)()

    if not getattr(args, "no_prune_pivots", False):
        _events.enter("prune")
        _core_helper("_prune_stale_pivots_after_update", _prune_stale_pivots_after_update)()

    from .update_integration import finish

    integration_ok = finish(plugin_dir, plat, dict(engine_step.environment) if engine_step is not None else {})
    if payloads_ok and runtimes_ok and integration_ok:
        acknowledge_engine()
    return 0 if payloads_ok and runtimes_ok and integration_ok else 1


def _prune_stale_pivots_after_update() -> None:
    from .update_integration import prune_stale_pivots

    prune_stale_pivots()


def _refresh_marketplace(marketplace: str, *, cwd: Path | None = None) -> bool:
    """Refresh the local marketplace catalog (best-effort, non-fatal)."""
    if _auth.blocked(cwd, marketplace):
        return False
    try:
        r = _auth.run_acquisition(
            subprocess.run,
            [_resolve_copilot() or "copilot", "plugin", "marketplace", "update", marketplace],
            capture_output=True, text=True, timeout=120,
            cwd=cwd, context=cwd, marketplace=marketplace,
            **cast(dict[str, Any], _auth.child_environment(cwd)),
        )
        if r.returncode != 0:
            output.warn("Marketplace refresh returned non-zero -- continuing")
            return False
        return True
    except (OSError, InstallerLaunchError) as exc:
        detail = _describe_copilot_spawn_error(exc, cwd=cwd) if isinstance(exc, OSError) else str(exc)
        output.warn(f"{detail} -- skipping marketplace refresh")
        return False
    except subprocess.TimeoutExpired:
        output.warn("Marketplace refresh timed out -- continuing")
        return False


def _browse_marketplace_plugins(marketplace: str, *, cwd: Path | None = None) -> set[str] | None:
    """Return the refreshed marketplace's plugin names, or ``None`` if unknown."""
    if _auth.blocked(cwd, marketplace):
        return None
    try:
        r = _auth.run_acquisition(
            subprocess.run,
            [_resolve_copilot() or "copilot", "plugin", "marketplace", "browse", marketplace],
            capture_output=True, text=True, timeout=120,
            cwd=cwd, context=cwd, marketplace=marketplace,
            **cast(dict[str, Any], _auth.child_environment(cwd)),
        )
    except (OSError, InstallerLaunchError) as exc:
        detail = _describe_copilot_spawn_error(exc, cwd=cwd) if isinstance(exc, OSError) else str(exc)
        output.warn(f"{detail} -- skipping retired plugin purge")
        return None
    except subprocess.TimeoutExpired:
        output.warn("Marketplace inventory timed out -- skipping retired plugin purge")
        return None

    if r.returncode != 0:
        output.warn("Marketplace inventory returned non-zero -- skipping retired plugin purge")
        return None

    names: set[str] = set()
    for line in r.stdout.splitlines():
        stripped = line.strip()
        if not stripped.startswith("\u2022 "):
            continue
        name = stripped[2:].split(" - ", 1)[0].strip()
        if name:
            names.add(name)
    if not names:
        output.warn(
            "Marketplace inventory contained no plugin names -- skipping retired plugin purge"
        )
        return None
    return names


def _uninstall_one_plugin_payload(name: str, marketplace: str, *, cwd: Path | None = None) -> str:
    """Uninstall one confirmed-retired, inactive marketplace payload."""
    ref = f"{name}@{marketplace}"
    try:
        r = subprocess.run(
            [_resolve_copilot() or "copilot", "plugin", "uninstall", ref],
            capture_output=True,
            text=True,
            timeout=120,
            cwd=cwd,
        )
    except OSError as exc:
        return _describe_copilot_spawn_error(exc, cwd=cwd)
    except subprocess.TimeoutExpired:
        return "uninstall timed out"
    if r.returncode == 0:
        for line in r.stdout.strip().splitlines():
            output.ok(line)
        return "OK (purged)"
    return f"uninstall exited {r.returncode}"


def _update_one_plugin_payload(
    name: str, marketplace: str, *, cwd: Path | None = None,
    catalog_versions: dict[str, str] | None = None,
) -> str:
    """Update (or install) a single copilot-extensions plugin payload."""
    copilot = _resolve_copilot() or "copilot"
    if catalog_versions is None:
        return update_acquisition.acquire(name, marketplace, copilot, cwd=cwd)
    return update_acquisition.acquire(
        name, marketplace, copilot, cwd=cwd, catalog_versions=catalog_versions,
    )


from . import update_runtime

_PluginActivation = update_runtime._PluginActivation
_RegisteredPluginTarget = update_runtime._RegisteredPluginTarget
_update_registered_plugins = update_runtime._update_registered_plugins
_registered_plugin_targets = update_runtime._registered_plugin_targets
_module_names = update_runtime._module_names
_reconcile_registered_runtimes = update_runtime._reconcile_registered_runtimes
_reconcile_one_runtime = update_runtime._reconcile_one_runtime
_fast_forward_project_anchors = update_runtime._fast_forward_project_anchors
_self_entry_present = update_runtime._self_entry_present
_heal_stale_anchor_if_self_missing = update_runtime._heal_stale_anchor_if_self_missing
_update_modules = update_runtime._update_modules
_find_installed_plugin_dir = update_runtime._find_installed_plugin_dir

_BOOTSTRAP_SERVICES = ("agent-worktrees",)


def plan_pre_launch() -> dict[str, Any]:
    """Check bootstrap service staleness and return an action plan dict."""
    from . import reconcile as _reconcile

    repo_dir = worktree_identity._find_repo_dir()
    if not repo_dir:
        return {"action": "continue", "reason": "no-repo"}

    try:
        config = cfg.load_config(include_control_plane_related_pr=False)
    except Exception:
        return {"action": "continue", "reason": "no-config"}

    env = _resolve_environment(config)
    all_services = svc.discover_services(
        repo_dir,
        env,
        service_paths=config.default_repo.service_paths or None,
    )

    bootstrap_names = _BOOTSTRAP_SERVICES + tuple(
        getattr(config.default_repo, "bootstrap_services", None) or ()
    )
    bootstrap = {s.name: s for s in all_services if s.name in bootstrap_names}
    diagnostics: list[dict[str, str]] = []
    bootstrap.pop("agent-worktrees", None)
    aw_plugin_dir = _reconcile.core_installed_payload_dir("agent-worktrees")
    aw_runtime_root: Path | None = None
    aw_environment: dict[str, str] = {}
    aw_resolution_failed = False
    if aw_plugin_dir is None:
        aw_resolution_failed = True
        try:
            explicit_context = _reconcile._explicit_context_target()
        except ValueError as error:
            diagnostics.append(
                {
                    "service": "agent-worktrees",
                    "reason": "installation-context-invalid",
                    "message": str(error),
                }
            )
        else:
            if explicit_context is not None:
                diagnostics.append(
                    {
                        "service": "agent-worktrees",
                        "reason": "installation-context-payload-missing",
                        "message": (
                            "selected context cannot be validated because the "
                            "agent-worktrees payload is not installed"
                        ),
                    }
                )
    else:
        try:
            aw_environment, aw_runtime_root = _reconcile.runtime_installer_environment(
                "agent-worktrees",
                aw_plugin_dir,
                base={},
            )
        except ValueError as error:
            aw_resolution_failed = True
            diagnostics.append(
                {
                    "service": "agent-worktrees",
                    "phase": "runtime",
                    "reason": "installation-context-invalid",
                    "message": str(error),
                }
            )

    if not aw_resolution_failed and aw_runtime_root is not None and aw_plugin_dir is not None:
        wm_dir = aw_runtime_root
        wm_manifest = wm_dir / "deploy-manifest.json"
        if not wm_manifest.exists():
            staleness = "missing"
        else:
            _manifest_data = svc._read_manifest(wm_manifest)
            _source_kind = ((_manifest_data or {}).get("source") or {}).get("kind")
            if _source_kind == "marketplace":
                staleness = svc.check_marketplace_staleness(wm_manifest, aw_plugin_dir)
            else:
                staleness = svc.check_staleness(wm_manifest, repo_dir)
        diagnostic = None
        freshness: Any = None
        if staleness != "current":
            from .reconcile_deployment import publication_diagnostic

            diagnostic = publication_diagnostic(
                "agent-worktrees", aw_plugin_dir, aw_runtime_root,
                context=(
                    Path(aw_environment["COPILOT_EXTENSIONS_CONTEXT"])
                    if "COPILOT_EXTENSIONS_CONTEXT" in aw_environment else None
                ),
            )
            if diagnostic is not None:
                diagnostics.append(diagnostic)
            else:
                freshness, diagnostic = check_runtime_freshness(
                    "agent-worktrees", aw_plugin_dir, aw_runtime_root,
                )
                if diagnostic is not None:
                    diagnostics.append(diagnostic)
        if staleness != "current" and diagnostic is None:
            installer = next(
                (
                    aw_plugin_dir / "scripts" / name
                    for name in svc._preferred_installer_order()
                    if (aw_plugin_dir / "scripts" / name).exists()
                ),
                None,
            )
            argv_pair = (
                _core_helper("_build_installer_argv", _build_installer_argv)(
                    installer,
                    install_dir=aw_runtime_root,
                )
                if installer is not None
                else None
            )
            if argv_pair is not None:
                cmd, cmd_argv = argv_pair
                updates: list[dict[str, Any]] = [
                    {
                        "service": "agent-worktrees",
                        "phase": "runtime",
                        "payload_root": str(aw_plugin_dir),
                        "staleness": staleness,
                        "command": cmd,
                        "argv": cmd_argv,
                        "environment": aw_environment,
                        "unset_environment": list(_reconcile._RUNTIME_ENV_UNSET),
                        "runtime_root": str(aw_runtime_root),
                        "runtime_freshness": freshness,
                    }
                ]
                append_update_if_stale = _core_helper(
                    "_append_update_if_stale", _append_update_if_stale
                )
                for s in bootstrap.values():
                    append_update_if_stale(s, repo_dir, updates)
                plan_out: dict[str, Any] = {"action": "self-update", "updates": updates}
                if diagnostics:
                    plan_out["diagnostics"] = diagnostics
                return plan_out

    service_updates: list[dict[str, Any]] = []
    append_update_if_stale = _core_helper("_append_update_if_stale", _append_update_if_stale)
    for s in bootstrap.values():
        append_update_if_stale(s, repo_dir, service_updates)

    if service_updates:
        plan_out = {"action": "self-update", "updates": service_updates}
        if diagnostics:
            plan_out["diagnostics"] = diagnostics
        return plan_out
    plan_out = {"action": "continue"}
    if diagnostics:
        plan_out["diagnostics"] = diagnostics
    return plan_out


def cmd_pre_launch(args: argparse.Namespace) -> int:
    """Emit the pre-launch staleness plan as JSON (see ``plan_pre_launch``)."""
    print(json.dumps(_core_helper("plan_pre_launch", plan_pre_launch)()))
    return 0


def _build_installer_argv(
    installer: Path,
    *,
    install_dir: Path | None = None,
) -> tuple[str, list[str]] | None:
    """Build a (display_cmd, argv) pair for running an installer."""
    if installer.suffix == ".sh":
        if platform.system() == "Windows":
            ps1_sibling = installer.with_name("install.ps1")
            if ps1_sibling.exists():
                installer = ps1_sibling
            else:
                return None
        else:
            cmd = f"bash {installer} update"
            argv = ["bash", str(installer), "update"]
            if install_dir is not None:
                argv.extend(["--install-dir", str(install_dir)])
            return cmd, argv
    if installer.suffix == ".ps1":
        cmd = f"pwsh -File {installer} update"
        argv = ["pwsh", "-File", str(installer), "update"]
        if install_dir is not None:
            argv.extend(["-InstallDir", str(install_dir)])
        return cmd, argv
    return None


def _append_update_if_stale(
    service: svc.ServiceInfo,
    repo_dir: Path,
    updates: list[dict[str, Any]],
) -> None:
    """Check staleness and append an update entry if needed."""
    st = svc.get_service_status(service, repo_dir)
    if st.staleness == "current":
        return
    if not service.installer_path:
        return
    installer = repo_dir / service.installer_path
    if not installer.exists():
        return
    result = _core_helper("_build_installer_argv", _build_installer_argv)(installer)
    if not result:
        return
    cmd, argv = result
    updates.append(
        {
            "service": service.name,
            "staleness": st.staleness,
            "command": cmd,
            "argv": argv,
        }
    )


def write_reconcile_status(status_arg: str | Path | None, payload: dict[str, object]) -> None:
    """Atomically publish canonical provisioning status, including driver failures."""
    if not status_arg:
        return
    status_path = Path(status_arg).expanduser()
    status_path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "version": 1,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        **payload,
    }
    temp = status_path.with_name(f".{status_path.name}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, status_path)


def cmd_reconcile_plugins(args: argparse.Namespace) -> int:
    """Reconcile repo-configured copilot-extensions plugins (JSON action plan)."""
    from . import reconcile

    if getattr(args, "check_update", False):
        from .reconcile_deployment import execution_diagnostic

        try:
            update = json.load(sys.stdin)
            if (
                not isinstance(update, dict)
                or update.get("phase") != "runtime"
                or not isinstance(update.get("service"), str)
                or not update["service"]
                or not isinstance(update.get("environment", {}), dict)
                or any(
                    not isinstance(key, str) or not key or not isinstance(value, str)
                    for key, value in update.get("environment", {}).items()
                )
            ):
                raise ValueError("Expected one runtime action with service and environment metadata.")
            diagnostic = execution_diagnostic(
                update, staged=update.get("trigger") == "stage-update",
            )
        except (OSError, ValueError) as error:
            diagnostic = {
                "reason": "execution-admission-invalid", "message": str(error),
            }
        print(json.dumps({
            "allowed": diagnostic is None,
            "diagnostics": [diagnostic] if diagnostic else [],
        }))
        return 3 if diagnostic else 0

    status_arg = getattr(args, "status", None)

    def _write_status(payload: dict[str, object]) -> None:
        write_reconcile_status(status_arg, payload)

    repo_override = getattr(args, "repo", None)
    repo_dir = repo_override or worktree_identity._find_repo_dir()
    if not repo_dir:
        if getattr(args, "apply", False):
            _write_status({"ok": False, "reason": "no-repo", "failed": []})
        print(json.dumps({"action": "continue", "reason": "no-repo"}))
        return 1 if getattr(args, "apply", False) else 0

    machine = getattr(args, "machine", None)
    with_payload = getattr(args, "with_payload_refresh", False)

    if getattr(args, "apply", False):
        from agent_procutil.owned_process import OwnedCleanupError
        from update_driver import DriverError, ParticipantError

        def _log(msg: str) -> None:
            print(msg, file=sys.stderr, flush=True)

        try:
            summary = reconcile.apply_plan(
                Path(repo_dir),
                machine=machine,
                include_payload_refresh=with_payload,
                log=_log,
                **(
                    {"output_fd": args.installer_output_fd}
                    if getattr(args, "installer_output_fd", None) is not None else {}
                ),
            )
        except (DriverError, ParticipantError, OwnedCleanupError):
            raise
        except Exception as e:
            print(f"provision: error: {e}", file=sys.stderr)
            failure = {
                "ok": False,
                "repo": str(Path(repo_dir).resolve()),
                "reason": str(e),
                "failed": [],
            }
            _write_status(failure)
            print(json.dumps({"action": "reconcile", "executed": [], **failure}))
            return 1
        failed = [item for item in summary.get("executed", []) if not item.get("ok", False)]
        incomplete = {key: summary[key] for key in ("diagnostics", "skipped") if summary.get(key)}
        _write_status({
            "ok": not failed and not incomplete,
            "repo": str(Path(repo_dir).resolve()),
            "failed": failed,
            **incomplete,
        })
        print(json.dumps(summary))
        return 1 if failed or incomplete else 0

    try:
        plan = reconcile.build_plan(
            Path(repo_dir),
            machine=machine,
            include_payload_refresh=with_payload,
            save=not getattr(args, "peek", False),
        )
    except Exception as e:
        print(json.dumps({"action": "continue", "reason": f"error: {e}"}))
        return 0

    print(json.dumps(plan))
    return 0


def cmd_uninstall_plugins(args: argparse.Namespace) -> int:
    """Sweep every deployed core plugin runtime via its own uninstall action."""
    from . import reconcile

    apply_ = getattr(args, "apply", False)
    verify = getattr(args, "verify", False)
    if apply_ and verify:
        print(json.dumps({"error": "--apply and --verify are mutually exclusive"}))
        return 2

    if apply_ or verify:

        def _log(msg: str) -> None:
            print(msg, file=sys.stderr, flush=True)

        summary = reconcile.apply_uninstall_plan(dry_run=verify, log=_log)
        failed = [item for item in summary.get("executed", []) if not item.get("ok", False)]
        print(json.dumps(summary))
        return 1 if failed else 0

    plan = reconcile.build_uninstall_plan()
    print(json.dumps(plan, indent=2))
    return 0
