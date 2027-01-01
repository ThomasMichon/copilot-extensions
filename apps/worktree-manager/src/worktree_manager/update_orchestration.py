"""Manager self-update and call-scoped engine-suite orchestration."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, Literal, TypedDict

from .update_events import UpdateRun

SELF_UPDATE_REEXEC_ENV = "WORKTREE_MANAGER_SELF_UPDATE_REEXEC"

if TYPE_CHECKING:
    from .runtime_source import ResolvedSource
    from .runtime_source_update import PreparedSuite
    from .self_install import SelfUpdateResult


def _run_pinned_self_update(
    prepared: PreparedSuite,
    *,
    version: str,
    fresh_manager: bool,
    self_update_fn: Callable[..., SelfUpdateResult],
    result_cls: type[SelfUpdateResult],
) -> SelfUpdateResult:
    """Run Manager self-update under the exact source selection prepared for the suite."""
    if fresh_manager:
        return result_cls(action="already-current", version=version)
    import os
    from . import promoted_footprint as _pf
    from . import runtime_application_update, self_install

    if (
        self_update_fn is self_install.self_update
        and prepared.promoted_footprint is None
        and not os.environ.get(_pf.OVERRIDE_ENV)
    ):
        if prepared.manager_already_current:
            return result_cls(action="already-current", version=version)
        if prepared.manager_prepared_footprint is not None:
            fp, commit, tree, manager_deadline = prepared.manager_prepared_footprint
            return runtime_application_update.install_prepared_footprint(
                self_install.default_root().resolve(), fp,
                expected_commit=commit, expected_tree=tree, dry_run=False,
                deadline=manager_deadline,
            )
        if prepared.manager_preparation_error is not None:
            return result_cls(
                action="error",
                previous=self_install.current_version(self_install.default_root().resolve()),
                version=None,
                reason=prepared.manager_preparation_error,
            )

    pin_key: str | None = None
    pin_value: str | None = None
    clear_key: str | None = None
    if prepared.promoted_footprint is not None and not os.environ.get(_pf.OVERRIDE_ENV):
        pin_key, pin_value = _pf.OVERRIDE_ENV, str(prepared.promoted_footprint)
        clear_key = _pf.OVERRIDE_DISABLE_ENV
    elif (
        prepared.promoted_footprint is None
        and "--runtime-sources" in prepared.arguments
        and not os.environ.get(_pf.OVERRIDE_ENV)
    ):
        pin_key, pin_value = _pf.OVERRIDE_DISABLE_ENV, "1"
    if pin_key is None or pin_value is None:
        return self_update_fn(dry_run=False)
    prev_pin = os.environ.get(pin_key)
    prev_clear = os.environ.get(clear_key) if clear_key is not None else None
    try:
        os.environ[pin_key] = pin_value
        if clear_key is not None:
            os.environ.pop(clear_key, None)
        return self_update_fn(dry_run=False)
    finally:
        if prev_pin is None:
            os.environ.pop(pin_key, None)
        else:
            os.environ[pin_key] = prev_pin
        if clear_key is not None:
            if prev_clear is None:
                os.environ.pop(clear_key, None)
            else:
                os.environ[clear_key] = prev_clear


class PassthroughOptions(TypedDict, total=False):
    environment: dict[str, str]
    engine_command: list[str]
    headless: bool
    verified_inventory: dict[str, Any]


def preflight_runtime_source(run: UpdateRun | None = None, *, suite: bool = False) -> bool:
    from .runtime_source_config import configured_source, require_marketplace

    try:
        configured_source() if suite else require_marketplace()
    except (OSError, ValueError) as error:
        if run is None:
            print(f"Runtime source: {error}", file=sys.stderr)
        else:
            run.say(str(error), state="failed")
            run.record_engine_error(str(error), missing=False)
        return False
    return True


def extract_project(rest: list[str]) -> tuple[str | None, list[str]]:
    out: list[str] = []
    project: str | None = None
    i = 0
    while i < len(rest):
        if rest[i] == "--project" and i + 1 < len(rest):
            project, i = rest[i + 1], i + 2
            continue
        if rest[i].startswith("--project="):
            project = rest[i].partition("=")[2]
            i += 1
            continue
        out.append(rest[i])
        i += 1
    return project, out


def execute_update(
    rest: list[str], steps: Callable[..., int], *, trigger: str = "manual",
    automatic_trigger: str | None = None,
) -> int:
    """Admit a Manager update and preserve its targeted or suite transaction."""
    from .maintenance_policy import admit_update

    if not admit_update(rest):
        return 3
    if any(arg == "--target" or arg.startswith("--target=") for arg in rest):
        from .installation_updates import run_targeted_update

        return run_targeted_update(rest, trigger=trigger, automatic_trigger=automatic_trigger)
    from .runtime_source import SourceAcquisitionError
    from .runtime_source_update import repair_selection
    from .update_bootstrap import prepare_update
    from .update_events import UpdateRun

    if not preflight_runtime_source(suite=True):
        return 1
    run = None
    try:
        with repair_selection(rest) as runtime_source:
            source_arguments = (
                {"runtime_source": runtime_source} if runtime_source is not None else {}
            )
            prepared = prepare_update(rest, **source_arguments)
            if prepared.exit_code:
                return prepared.exit_code
            run = UpdateRun(trigger=trigger, automatic_trigger=automatic_trigger)
            rc = steps(
                prepared.arguments, run, fresh_manager=prepared.fresh_manager,
                environment=prepared.environment, **source_arguments,
            )
        return run.finish(rc)
    except (OSError, ValueError, SourceAcquisitionError) as error:
        if run is None:
            print(f"Runtime source: {error}", file=sys.stderr)
            return 1
        run.say(f"Runtime source: {error}", state="failed")
        run.record_engine_error(str(error), missing=False)
        return run.finish(1)
    except BaseException as error:
        if run is not None:
            run.abort(error)
        raise


_POST_UPDATE_RECONCILE_SUBCOMMAND = "_post-update-reconcile"
_POST_UPDATE_RECONCILE_ACTION = "post-update-reconcile"
_POST_UPDATE_RECONCILE_TIMEOUT_S = 60.0


def _slot_command(root: Path, version: str, subcommand: list[str]) -> list[str]:
    """Build a safe interpreter command targeting *version* under *root*."""
    import re
    from . import self_install

    if not re.fullmatch(r"[0-9][A-Za-z0-9._+-]*", version):
        raise RuntimeError(f"Updated Manager slot name is invalid: {version!r}")
    installer = self_install._runtime_installer()
    python = installer.runtime.slot_python(root, version)
    if python is None or not Path(python).is_file():
        raise RuntimeError(f"Updated Manager slot {version!r} has no usable interpreter")
    slot = root / "versions" / version
    if slot.is_symlink() or not slot.is_dir():
        raise RuntimeError(f"Updated Manager slot {version!r} is unavailable")
    bootstrap = slot / ".runtime-bootstrap" / "runtime_launcher.py"
    app_entry = slot / "worktree-manager.py"
    if bootstrap.is_file() and not bootstrap.is_symlink():
        return [
            str(python), "-I", "-S", "-B", "-X", "utf8", str(bootstrap),
            "-m", "worktree_manager", *subcommand,
        ]
    if app_entry.is_file() and not app_entry.is_symlink():
        return [str(python), "-I", "-X", "utf8", "-B", str(app_entry), *subcommand]
    return [str(python), "-I", "-X", "utf8", "-B", "-m", "worktree_manager", *subcommand]


def _reexec_updated_manager(
    root: Path, version: str, rest: list[str], environment: dict[str, str] | None,
) -> int:
    """Re-execute *rest* under the newly activated Manager slot without re-enqueueing."""
    argv = _slot_command(root, version, ["update", *rest])
    child_env = dict(os.environ if environment is None else environment)
    for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__"):
        child_env.pop(key, None)
    child_env[SELF_UPDATE_REEXEC_ENV] = "1"
    from .automatic_updates_cli import CONTINUATION_TOKEN_ENV, active_continuation_token

    continuation = active_continuation_token()
    if continuation:
        child_env[CONTINUATION_TOKEN_ENV] = continuation
    try:
        from update_driver import participant_environment

        child_env.update(participant_environment())
    except ImportError:
        pass
    options: dict[str, object] = {"env": child_env, "check": False}
    if os.name == "nt":
        from agent_procutil import no_window_kwargs

        options.update(no_window_kwargs())
        options.update(stdout=sys.stdout, stderr=sys.stderr)
    return int(subprocess.run(argv, **options).returncode)  # type: ignore[call-overload]


def _is_context_bound(environment: dict[str, str] | None = None) -> bool:
    return bool(
        (
            (environment or {}).get("COPILOT_EXTENSIONS_CONTEXT")
            or os.environ.get("COPILOT_EXTENSIONS_CONTEXT")
            or ""
        ).strip()
    )


# Engine update modes that are not a full suite update: one phase or plugin, a read-only report,
# an authentication repair, or a queued/status/recovery request that installs nothing here.
_SCOPED_UPDATE_OPTIONS = frozenset({
    "--phase", "--plugin", "--target", "--inventory", "--auth-report", "--auth-cleanup",
    "--apply-auth-cleanup", "--revert-auth-cleanup", "--detach", "--request-status",
    "--recovery-status", "--recover-after-restart", "--recover-for-repair",
})


def _scoped_update(arguments: Sequence[str]) -> str | None:
    """The first option (``--name`` or ``--name=value``) that makes this update not a full one."""
    for token in arguments:
        if token == "--":
            break
        name = token.split("=", 1)[0]
        if name in _SCOPED_UPDATE_OPTIONS:
            return name
    return None


def _converge_supplementary(
    say: Callable[..., None], selected: tuple[Path, str] | None = None,
    environment: dict[str, str] | None = None,
) -> None:
    """Opt-in supplementary install/retire after the anchor sync; never affects the update's rc.

    After a self-update the selected Manager runs it, so its handler and producer apply; only a
    slot that confirms it lacks the step (before executing anything) falls back to this one.
    """
    try:
        from . import supplementary_update

        if selected is not None and supplementary_update.delegate_update_step(
            *selected, environment, say,
        ) != "unsupported":
            return
        supplementary_update.run_update_step(say)
    except Exception as error:  # noqa: BLE001 - a supplementary failure never fails the first-party update
        say(f"supplementary: convergence skipped: {error}")


def reconcile_post_update(
    say: Callable[[str], None], *, environment: dict[str, str] | None = None,
) -> None:
    """Run post-update legacy shim installation, daemon reconciliation, and prune."""
    if _is_context_bound(environment):
        return
    from . import (
        application_footprints,
        footprint_migration_monitor,
        footprint_migration_shims,
        legacy_runtime_prune,
    )

    home = Path.home()
    footprint = application_footprints.install_footprint()
    if footprint == "new":
        footprint_migration_shims.install(home)
        if sys.platform == "win32":
            try:
                from . import windows_logon_startup

                logon_report = windows_logon_startup.reconcile(home)
                if logon_report.get("registered"):
                    apps_list = ", ".join(logon_report["registered"])
                    say(f"Reconciled Windows new-footprint logon startup for: {apps_list}")
                if logon_report.get("heldLegacyRun"):
                    held_list = ", ".join(logon_report["heldLegacyRun"])
                    say(f"Held stale legacy HKCU Run entry(s): {held_list}")
                if logon_report.get("errors"):
                    errs = "; ".join(logon_report["errors"])
                    say(f"Windows logon startup reconciliation warning(s): {errs}")
            except Exception as error:  # noqa: BLE001 - best-effort post-update logon startup
                say(f"Windows logon startup reconciliation skipped: {error}")
        try:
            legacy_daemons = footprint_migration_monitor.reconcile_post_update_legacy_daemons(home)
            if legacy_daemons.get("replacement_monitor_failed"):
                say(
                    "Replacement new-footprint status-monitor failed to start; kept legacy "
                    "status-monitor running. Run 'agent-worktrees status-monitor-restart' "
                    "to start the selected monitor, then re-run update."
                )
            retired_monitors = legacy_daemons.get("retired_monitors") or []
            if retired_monitors:
                pids = ", ".join(str(item["pid"]) for item in retired_monitors)
                say(f"Retired legacy status-monitor daemon(s) under ~/.agent-worktrees (PID {pids})")
            remaining_monitors = legacy_daemons.get("remaining_monitors") or []
            if remaining_monitors:
                pids = ", ".join(str(item["pid"]) for item in remaining_monitors)
                say(
                    f"Legacy status-monitor daemon(s) under ~/.agent-worktrees still running "
                    f"(PID {pids}); end them manually before pruning legacy runtimes"
                )
            legacy_bridges = legacy_daemons.get("legacy_bridge_pids") or []
            if legacy_bridges:
                pids = ", ".join(str(pid) for pid in legacy_bridges)
                say(
                    f"Co-running legacy agent-bridge daemon(s) detected under ~/.agent-bridge "
                    f"(PID {pids}); left running to preserve hosted sessions — stop after draining "
                    f"live sessions"
                )
        except Exception as error:  # noqa: BLE001 - best-effort legacy daemon reconciliation
            say(f"Legacy daemon reconciliation skipped: {error}")
    try:
        pruned = legacy_runtime_prune.prune_disposable_legacy_runtimes(
            home, selector=footprint,
        )
        if pruned.removed:
            suffix = " (deferred remainder to next run)" if pruned.budget_exhausted else ""
            say(
                f"Pruned {len(pruned.removed)} disposable legacy runtime "
                f"artifact(s){suffix}"
            )
        if pruned.errors:
            sample = "; ".join(
                f"{Path(item['path']).name}: {item['error']}"
                for item in pruned.errors[:3]
            )
            more = (
                f" (+{len(pruned.errors) - 3} more)"
                if len(pruned.errors) > 3
                else ""
            )
            say(
                f"Legacy runtime pruning deferred {len(pruned.errors)} "
                f"path(s) due to filesystem error(s): {sample}{more}"
            )
    except Exception as error:  # noqa: BLE001 - post-update pruning never fails an update
        say(f"Legacy runtime pruning skipped: {error}")


_PostUpdateHandoffOutcome = Literal["completed", "unsupported", "incomplete"]


def _contract(stdout: str | None, action: str) -> dict[str, Any] | None:
    """The child's completion payload: the last stdout line, carrying ``action``."""
    lines = (stdout or "").strip().splitlines()
    try:
        payload = json.loads(lines[-1]) if lines else None
    except ValueError:
        return None
    return payload if isinstance(payload, dict) and payload.get("action") == action else None


def _is_legacy_intro(stdout: str) -> bool:
    """The startup intro an older Manager prints for an unknown command: its header comes first."""
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    return bool(lines) and "Worktree Manager" in lines[0]


def _is_unsupported_reconcile_exit(
    completed: subprocess.CompletedProcess[str], action: str = _POST_UPDATE_RECONCILE_ACTION,
) -> bool:
    """True when the target slot proved it does not implement the delegated subcommand."""
    raw_out = (completed.stdout or "").strip()
    raw_err = (completed.stderr or "").strip().lower()
    if completed.returncode == 0:
        # Older Manager versions fall through unknown subcommands to their startup intro and exit
        # 0. Only that recognizable intro proves nothing ran; any other output may follow work.
        return _contract(raw_out, action) is None and _is_legacy_intro(raw_out)
    if completed.returncode == 2 and not raw_out:
        return any(
            token in raw_err
            for token in ("unknown command", "unrecognized arguments", "invalid choice")
        )
    return False


def run_updated_manager_step(
    root: Path,
    version: str,
    environment: dict[str, str] | None,
    say: Callable[[str], None],
    *,
    subcommand: list[str],
    action: str,
    label: str,
    consequence: str,
    timeout: float,
) -> _PostUpdateHandoffOutcome:
    """Delegate one post-update phase to the newly activated Manager slot.

    Returns:
    - ``"completed"`` when the target slot exited 0 with the explicit JSON
      completion contract (``action``, ``ok: true``, string ``messages``);
    - ``"unsupported"`` only when the target slot confirmed it does not expose
      the subcommand (or could not be launched before execution), making
      outgoing-generation fallback safe;
    - ``"incomplete"`` after potentially partial execution (timeout, runtime
      failure, or any exit-0 output that is neither the contract nor the legacy
      intro) so the outgoing Manager never replays it.
    """
    try:
        argv = _slot_command(root, version, subcommand)
    except (OSError, RuntimeError, ValueError):
        return "unsupported"
    child_env = dict(os.environ if environment is None else environment)
    for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__"):
        child_env.pop(key, None)
    child_env["PYTHONUTF8"] = "1"
    options: dict[str, object] = {
        "env": child_env,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "check": False,
    }
    if os.name == "nt":
        from agent_procutil import no_window_kwargs

        options.update(no_window_kwargs())
    try:
        completed = subprocess.run(argv, **options)  # type: ignore[call-overload]
    except OSError:
        return "unsupported"
    except subprocess.TimeoutExpired:
        say(f"Updated Manager ({version}) {label} timed out after {timeout:.0f}s; {consequence}")
        return "incomplete"
    except subprocess.SubprocessError as error:
        say(f"Updated Manager ({version}) {label} did not complete ({error}); {consequence}")
        return "incomplete"
    if completed.returncode == 0:
        payload = _contract(completed.stdout, action)
        if (
            payload is not None
            and payload.get("ok") is True
            and isinstance(payload.get("messages"), list)
            and all(isinstance(item, str) for item in payload["messages"])
        ):
            for message in payload["messages"]:
                say(message)
            return "completed"
    if _is_unsupported_reconcile_exit(completed, action):
        return "unsupported"
    say(f"Updated Manager ({version}) {label} exited {completed.returncode}; {consequence}")
    return "incomplete"


def _run_updated_manager_post_update_reconcile(
    root: Path,
    version: str,
    environment: dict[str, str] | None,
    say: Callable[[str], None],
    *,
    timeout: float = _POST_UPDATE_RECONCILE_TIMEOUT_S,
) -> _PostUpdateHandoffOutcome:
    """Delegate post-update reconciliation to the newly activated Manager slot."""
    return run_updated_manager_step(
        root, version, environment, say, subcommand=[_POST_UPDATE_RECONCILE_SUBCOMMAND],
        action=_POST_UPDATE_RECONCILE_ACTION, label="post-update reconciliation",
        consequence="preserving newly installed shims and deferring remainder to next run", timeout=timeout,
    )


def run_update_steps(
    rest: list[str], run: UpdateRun, *, version: str, fresh_manager: bool = False,
    environment: dict[str, str] | None = None,
    runtime_source: ResolvedSource | None = None,
) -> int:
    from . import engine_client as ec
    from .self_install import SelfUpdateResult, current_version, default_root, self_update
    from .runtime_source_update import SuitePreparationError, prepare_suite
    from .runtime_source import SourceAcquisitionError

    reexecuted = (
        os.environ.get(SELF_UPDATE_REEXEC_ENV) == "1"
        or (environment or {}).get(SELF_UPDATE_REEXEC_ENV) == "1"
    )
    environment = run.child_environment(environment)
    if not preflight_runtime_source(
        run, suite=not fresh_manager or reexecuted or runtime_source is not None,
    ):
        return 1
    project, forwarded = extract_project(rest)
    import inspect

    prepare_kwargs: dict[str, Any] = {"environment": environment}
    if runtime_source is not None:
        prepare_kwargs["runtime_source"] = runtime_source
    if "include_manager" in inspect.signature(prepare_suite).parameters:
        prepare_kwargs["include_manager"] = not (fresh_manager or reexecuted)
    try:
        prepared = prepare_suite(project, forwarded, **prepare_kwargs)
    except (ec.EngineError, OSError, ValueError, SourceAcquisitionError) as error:
        if (
            not fresh_manager
            and not reexecuted
            and runtime_source is None
            and isinstance(error, (SuitePreparationError, SourceAcquisitionError))
        ):
            from . import runtime_identity

            running_slot = runtime_identity.running_slot()
            running_generation = running_slot.name if running_slot is not None else version
            run.say(
                f"Suite preparation failed on incumbent Manager ({error}); "
                "self-updating worktree-manager and retrying"
            )
            su = self_update(dry_run=False)
            resolved_root = default_root().resolve()
            selected_slot = current_version(resolved_root) or su.version
            if (
                su.action in {"updated", "already-current"}
                and selected_slot
                and selected_slot != running_generation
            ):
                from . import manager_update_check

                manager_update_check.invalidate()
                run.say(
                    f"updated {running_generation} → {selected_slot}; "
                    "re-executing suite update under updated Manager"
                )
                try:
                    return _reexec_updated_manager(
                        resolved_root, selected_slot, rest, environment,
                    )
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as reexec_error:
                    run.say(f"Updated Manager re-exec failed: {reexec_error}", state="failed")
                    run.record_engine_error(str(reexec_error), missing=False)
                    return 1
            if su.action not in {"updated", "already-current"}:
                detail = su.reason or "no diagnostic provided"
                run.say(
                    f"Manager self-update recovery {su.action}: {detail}",
                    state="failed",
                )
        run.say(f"Runtime source: {error}", state="failed")
        run.record_engine_error(str(error), missing=bool(getattr(error, "install_hint", False)))
        return 1

    with prepared:
        with run.self_update_phase():
            su = _run_pinned_self_update(
                prepared,
                version=version,
                fresh_manager=fresh_manager or reexecuted,
                self_update_fn=self_update,
                result_cls=SelfUpdateResult,
            )
            cutover = su.cutover if isinstance(su.cutover, dict) else None
            result = cutover.get("result") if cutover else None
            cutover_failed = bool(
                cutover and (
                    cutover.get("action") == "error"
                    or (isinstance(result, dict) and result.get("ok") is False)
                )
            )
            if su.action == "updated":
                run.say(f"updated {su.previous or '(none)'} → {su.version} "
                        "(active on next run)")
            elif su.action == "already-current":
                run.say(f"already current ({su.version})")
            else:
                try:
                    from update_driver import participant_environment
                except ImportError:
                    pass
                else:
                    participant_environment()
                run.say(f"self-update {su.action}: {su.reason} — continuing")
            if cutover_failed:
                run.say(f"mux-daemon cutover failed: {cutover}", state="failed")
            run.record_self_update(
                su.action, cutover_failed, str(cutover) if cutover_failed else su.reason,
                engine_pending=True,
            )
        from . import manager_update_check

        manager_update_check.invalidate()
        run.say("Updating harness plugins + runtimes via agent-worktrees")
        options: PassthroughOptions = {}
        passthrough_env = dict(environment) if environment is not None else None
        engine_marketplace = prepared.promoted_footprint or prepared.payload_marketplace
        if engine_marketplace is not None:
            from . import promoted_footprint as _pf

            if passthrough_env is None:
                passthrough_env = dict(os.environ)
            caller_had_override = bool(passthrough_env.get(_pf.OVERRIDE_ENV))
            if not caller_had_override:
                passthrough_env[_pf.OVERRIDE_ENV] = str(engine_marketplace)
            if (
                prepared.promoted_footprint is None
                and prepared.payload_marketplace is not None
                and not caller_had_override
                and _scoped_update(forwarded) is None
                and not _is_context_bound(passthrough_env)
            ):
                passthrough_env["COPILOT_EXTENSIONS_STANDING_MAIN_HANDOFF"] = "1"
            else:
                passthrough_env.pop("COPILOT_EXTENSIONS_STANDING_MAIN_HANDOFF", None)
            passthrough_env.pop(_pf.OVERRIDE_DISABLE_ENV, None)
        elif passthrough_env is not None:
            passthrough_env.pop("COPILOT_EXTENSIONS_STANDING_MAIN_HANDOFF", None)
        elif "COPILOT_EXTENSIONS_STANDING_MAIN_HANDOFF" in os.environ:
            passthrough_env = {
                k: v for k, v in os.environ.items() if k != "COPILOT_EXTENSIONS_STANDING_MAIN_HANDOFF"
            }
        if engine_marketplace is None and prepared.mirror_publication_deferred:
            from . import promoted_footprint as _pf

            if passthrough_env is None:
                passthrough_env = dict(os.environ)
            if not passthrough_env.get(_pf.OVERRIDE_ENV):
                passthrough_env[_pf.OVERRIDE_DISABLE_ENV] = "1"
        if passthrough_env is not None:
            options["environment"] = passthrough_env
        if prepared.engine_command is not None:
            options["engine_command"] = prepared.engine_command
        if (
            prepared.verified_inventory is not None
            and "verified_inventory" in inspect.signature(ec.run_engine_passthrough).parameters
        ):
            options["verified_inventory"] = prepared.verified_inventory
        try:
            should_reconcile_bridge = (
                prepared.reused_bridge_slot is not None
                and "--dry-run" not in prepared.arguments
            )
            if prepared.all_runtimes_current:
                run.say("All application runtimes are already current and verified healthy; running post-runtime stages")
                rc = 0
                if should_reconcile_bridge:
                    from ._unchanged_app_reuse import reconcile_reused_bridge

                    assert prepared.reused_bridge_slot is not None
                    run.say("Reconciling reused agent-bridge serving state")
                    bridge_res = reconcile_reused_bridge(
                        prepared.reused_bridge_slot, environment=passthrough_env,
                    )
                    rc = bridge_res.returncode
                    if rc != 0:
                        detail = bridge_res.detail or f"exited {rc}"
                        msg = f"Reused agent-bridge serving reconciliation failed: {detail}"
                        run.say(msg, state="failed")
                        run.record_engine_error(msg, missing=False)
                if rc == 0:
                    phases: list[str] = []
                    if "--no-anchor-sync" not in prepared.arguments:
                        phases.append("anchors")
                    if "--no-prune-pivots" not in prepared.arguments:
                        phases.append("prune")
                    phases.append("integration")
                    for phase_name in phases:
                        rc = ec.run_engine_passthrough(
                            project, ["update", "--no-manager", *prepared.arguments, "--phase", phase_name],
                            **options,
                        )
                        if rc != 0:
                            break
            else:
                rc = ec.run_engine_passthrough(
                    project, ["update", "--no-manager", *prepared.arguments],
                    **options,
                )
                if should_reconcile_bridge:
                    from ._unchanged_app_reuse import reconcile_reused_bridge

                    assert prepared.reused_bridge_slot is not None
                    run.say("Reconciling reused agent-bridge serving state")
                    bridge_res = reconcile_reused_bridge(
                        prepared.reused_bridge_slot, environment=passthrough_env,
                    )
                    if bridge_res.returncode != 0:
                        detail = bridge_res.detail or f"exited {bridge_res.returncode}"
                        msg = f"Reused agent-bridge serving reconciliation failed: {detail}"
                        run.say(msg, state="failed")
                        if rc == 0:
                            run.record_engine_error(msg, missing=False)
                            rc = bridge_res.returncode
        except ec.EngineError as error:
            run.say(str(error), state="failed")
            run.record_engine_error(
                str(error), missing=bool(getattr(error, "install_hint", False)),
                cause=error.__cause__,
            )
            if getattr(error, "install_hint", False):
                run.say("Run `worktree-manager setup --apply` to install the engine first.")
            return 1
    if rc == 0 and not _is_context_bound(environment):
        handoff_outcome: _PostUpdateHandoffOutcome = "unsupported"
        handoff_slot: tuple[Path, str] | None = None
        if su.action in {"updated", "already-current"} and not fresh_manager and not reexecuted:
            from . import runtime_identity

            running_slot = runtime_identity.running_slot()
            running_generation = running_slot.name if running_slot is not None else version
            resolved_root = default_root().resolve()
            selected_slot = current_version(resolved_root) or su.version
            if selected_slot and selected_slot != running_generation:
                handoff_slot = (resolved_root, selected_slot)
                handoff_outcome = _run_updated_manager_post_update_reconcile(
                    resolved_root, selected_slot, environment, run.say,
                )
        if handoff_outcome == "unsupported":
            reconcile_post_update(run.say, environment=environment)
        scoped = _scoped_update(rest)
        if scoped is None:
            _converge_supplementary(run.say, handoff_slot, environment)
        else:
            run.say(f"supplementary: convergence skipped for a {scoped} update")
    if su.action == "auth_required" and rc in (0, 3, 5):
        return 4
    return rc
