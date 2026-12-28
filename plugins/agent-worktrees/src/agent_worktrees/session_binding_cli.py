"""Session binding / handoff-note CLI surfaces extracted from ``__main__``."""

from __future__ import annotations

import argparse
from contextlib import nullcontext
import os
from pathlib import Path
import sys
from typing import Any, Callable, ContextManager, cast

from . import activity, launch_native_observation, native_lifecycle_source, output, profile_assignment, sessions, tracking, worktree_identity, worktree_trust
from . import config as cfg, hook_ipc, session_cwd_guard, session_liveness, session_registration_context
from . import retained_record_writer, session_tracking_cli, status_monitor_runtime, status_updater_cli, tracking_session_registration_write as _session_register_write
from .session_title import capture_session_title as _capture_session_title


def _core() -> Any:
    from . import __main__ as core

    return core


def _core_helper(name: str, local: Callable[..., Any]) -> Callable[..., Any]:
    candidate = vars(_core()).get(name)
    if callable(candidate) and candidate is not local:
        return cast(Callable[..., Any], candidate)
    return local


def _note_disposition_snapshot(
    wt_id: str, *, summary: str, kind: str, session_id: str | None,
) -> None:
    """Shared `disposition_history.append` for the bind/handoff bookkeeping
    entries below -- reads the record's actual `paused` (never the
    `append` default, which would misrepresent an already-paused worktree;
    fail-open on an unreadable record)."""
    from . import disposition_history
    try:
        paused = tracking.load_record(cfg.tracking_dir() / f"{wt_id}.yaml").paused
    except Exception:
        paused = False
    disposition_history.append(
        wt_id, at=tracking._now_iso(), summary=summary, title=None,
        follow_up=False, paused=paused, changed=[], kind=kind, session_id=session_id,
    )


def _read_hook_stdin(*args: Any, **kwargs: Any) -> Any:
    return _core()._read_hook_stdin(*args, **kwargs)


def _hook_event_timestamp(*args: Any, **kwargs: Any) -> Any:
    return _core()._hook_event_timestamp(*args, **kwargs)


def _status_monitor_enabled(*args: Any, **kwargs: Any) -> Any:
    return _core_helper("_status_monitor_enabled", status_monitor_runtime._status_monitor_enabled)(*args, **kwargs)


def _ensure_status_monitor(*args: Any, **kwargs: Any) -> Any:
    return _core_helper("_ensure_status_monitor", status_monitor_runtime._ensure_status_monitor)(*args, **kwargs)


def _register_session_for_monitor(*args: Any, **kwargs: Any) -> Any:
    return _core_helper(
        "_register_session_for_monitor", status_monitor_runtime._register_session_for_monitor
    )(*args, **kwargs)


def _activate_project_for_path(*args: Any, **kwargs: Any) -> Any:
    return _core_helper("_activate_project_for_path", status_updater_cli._activate_project_for_path)(*args, **kwargs)


def _resolve_mux_worktree_id(*args: Any, **kwargs: Any) -> Any:
    return _core_helper("_resolve_mux_worktree_id", status_updater_cli._resolve_mux_worktree_id)(*args, **kwargs)


def _activate_project_for_worktree_id(*args: Any, **kwargs: Any) -> Any:
    return _core_helper("_activate_project_for_worktree_id", status_updater_cli._activate_project_for_worktree_id)(*args, **kwargs)


def _emit_register_session_result(*args: Any, **kwargs: Any) -> Any:
    return _core()._emit_register_session_result(*args, **kwargs)


def _spawn_status_updater(*args: Any, **kwargs: Any) -> Any:
    return _core_helper("_spawn_status_updater", status_updater_cli._spawn_status_updater)(*args, **kwargs)


def _maybe_emit_stage_13(*args: Any, **kwargs: Any) -> Any:
    return _core()._maybe_emit_stage_13(*args, **kwargs)


def _resolve_active_project(*args: Any, **kwargs: Any) -> Any:
    return _core()._resolve_active_project(*args, **kwargs)


def _find_tracking_file_by_session(*args: Any, **kwargs: Any) -> Any:
    return _core_helper("_find_tracking_file_by_session", session_tracking_cli._find_tracking_file_by_session)(*args, **kwargs)


def _register_manager_owned_monitor_session(
    worktree_id: str,
    path: str | None,
    *,
    project: str | None,
    session_name: str | None = None,
) -> bool:
    from . import managed_mux_registry

    if not _status_monitor_enabled():
        return False
    managed_session = managed_mux_registry.live_mux_session_name(
        worktree_id, project=project, session_name=session_name
    )
    if not managed_session:
        return False
    if not _ensure_status_monitor():
        activity.log_event(
            "status_monitor_unavailable",
            worktree_id=worktree_id,
            source="manager-owned-session-binding",
            mux_session=managed_session,
        )
    return True


def _session_handoff_token() -> str:
    return cast(str, getattr(_core(), "_SESSION_HANDOFF_TOKEN"))


def _session_bind_session_key() -> str:
    return cast(str, getattr(_core(), "_SESSION_BIND_SESSION"))


def _session_bind_worktree_key() -> str:
    return cast(str, getattr(_core(), "_SESSION_BIND_WORKTREE"))


def _session_bind_project_key() -> str:
    return cast(str, getattr(_core(), "_SESSION_BIND_PROJECT"))


def add_parsers(sub: Any) -> None:
    sp = sub.add_parser("register-session", help="Register a Copilot session against a worktree")
    sp.add_argument("--retained-record-writer", help="Qualified executing writer and workspace JSON")
    sp.add_argument(
        "--retained-hosted-activation",
        help="Negotiated accepted-load evidence from the original hosted ACP owner",
    )
    sp.add_argument("--worktree-id", default=None, help="Worktree ID (resolved from --cwd when omitted)")
    sp.add_argument(
        "--session-id",
        default=None,
        help="Copilot session ID (read from --stdin payload when omitted)",
    )
    sp.add_argument("--cwd", default=None, help="Session cwd, used to resolve the worktree when --worktree-id is absent")
    sp.add_argument(
        "--stdin",
        action="store_true",
        help="Read the Copilot sessionStart JSON payload from stdin",
    )
    sp.add_argument(
        "--pid", type=int, default=None, help="PID of the Copilot process (diagnostic only)"
    )
    sp.add_argument("--pane", default=None, help="Mux pane id (defaults to TMUX_PANE/PSMUX_PANE)")
    sp.add_argument(
        "--launch-id",
        dest="launch_id",
        default=None,
        help="Launch-flow correlation id (from WORKTREE_LAUNCH_ID)",
    )
    sp.add_argument(
        "--assignment-token",
        dest="assignment_token",
        default=None,
        help="Profile-assignment launch token (normally from the session environment)",
    )
    sp.add_argument(
        "--emit-context",
        action="store_true",
        help="Emit sessionStart additionalContext for the recovered binding",
    )
    sp.add_argument(
        "--handoff-token",
        default=None,
        help="Exact pending handoff token this session is consuming",
    )
    sp.add_argument(
        "--handoff-candidate-token",
        default=None,
        help="Pending token this newly-created session is a "
        "candidate to consume; associates without takeover",
    )

    sp = sub.add_parser("deregister-session", help="Mark a Copilot session as ended on a worktree")
    sp.add_argument(
        "--worktree-id",
        default=None,
        help="Worktree ID (resolved from cwd or launch binding when omitted)",
    )
    sp.add_argument(
        "--session-id",
        default=None,
        help="Copilot session ID (read from --stdin payload when omitted)",
    )
    sp.add_argument("--cwd", default=None, help="Session cwd from the sessionEnd payload")
    sp.add_argument(
        "--stdin", action="store_true", help="Read the Copilot sessionEnd JSON payload from stdin"
    )
    sp.add_argument(
        "--source-bound", action="store_true",
        help="Require original native source evidence (hook compatibility fence)",
    )
    sp.add_argument(
        "--launch-id",
        dest="launch_id",
        default=None,
        help="Launch-flow correlation id (from WORKTREE_LAUNCH_ID)",
    )

    sp = sub.add_parser(
        "bind-session",
        help="Explicitly bind the current Copilot session to a worktree it declares",
    )
    sp.add_argument("--retained-record-writer", help="Qualified executing writer and workspace JSON")
    sp.add_argument(
        "--worktree-dir",
        dest="worktree_dir",
        default=None,
        help="The worktree checkout dir the session is in (default: cwd)",
    )
    sp.add_argument(
        "--worktree-id", default=None, help="Worktree ID (alternative to --worktree-dir)"
    )
    sp.add_argument(
        "--session-id", default=None, help="Copilot session ID (default: COPILOT_AGENT_SESSION_ID)"
    )
    sp.add_argument("--pane", default=None, help="Mux pane id (defaults to TMUX_PANE/PSMUX_PANE)")
    sp.add_argument(
        "--pid", type=int, default=None, help="PID of the Copilot process (diagnostic only)"
    )
    sp.add_argument(
        "--handoff-token", default=None, help="Exact pending handoff token this successor consumes"
    )
    sp.add_argument(
        "--assignment-token",
        dest="assignment_token",
        default=None,
        help="Profile-assignment launch token (normally from the session environment)",
    )

    sp = sub.add_parser(
        "bind-nudge",
        help="Hook: emit an additionalContext nudge when an active worktree is unbound",
    )
    sp.add_argument(
        "--cwd", default=None, help="The session's working directory (default: process cwd)"
    )
    sp.add_argument(
        "--stdin",
        action="store_true",
        help="Read the Copilot postToolUse JSON payload from stdin (for workingDirectory)",
    )

    sp = sub.add_parser(
        "note-handoff",
        help="Append a handoff reference to this worktree's history (record-first recovery)",
    )
    sp.add_argument(
        "--task",
        default=None,
        help="The agent-dispatch handoff task id (the pointer to the full brief)",
    )
    sp.add_argument("--title", default=None, help="A one-line topic for the handoff")
    sp.add_argument(
        "--worktree-dir",
        dest="worktree_dir",
        default=None,
        help="The worktree checkout dir (default: cwd)",
    )
    sp.add_argument(
        "--worktree-id", default=None, help="Worktree ID (alternative to --worktree-dir)"
    )
    sp.add_argument(
        "--session-id",
        default=None,
        help="Predecessor session ID (default: COPILOT_AGENT_SESSION_ID)",
    )
    sp.add_argument("--live-cutover", action="store_true",
        help="Arm automatic cutover for this handoff (default: off)")


def _emit_handoff_claim_stages(
    wt_id: str, session_id: str, linked_handoff: tracking.SessionHandoff | None,
    *, launch_id: str | None = None,
) -> None:
    from .session_handoff_reporting import emit_claim_stages

    emit_claim_stages(
        wt_id, session_id, linked_handoff,
        launch_id=launch_id, emit_stage_13=_maybe_emit_stage_13,
    )


@retained_record_writer.command
def cmd_register_session(args: argparse.Namespace) -> int:
    """Register a Copilot session against a worktree (hook-invoked)."""
    if retained_record_writer.hosted_activation() is not None:
        try:
            from . import tracking_write

            if not cfg.active_project():
                _activate_project_for_worktree_id(args.worktree_id)
            path = tracking._owning_tracking_dir(args.worktree_id) / f"{args.worktree_id}.yaml"
            result = tracking_write.dispatch(
                "session_register", {
                    "worktree_id": args.worktree_id, "yaml_path": str(path),
                    "session_id": args.session_id, "pid": args.pid, "source": "retained-hosted-acp",
                },
                read_lock_data=lambda: None, ensure_monitor=None,
            )
            if result.get("ok") is not True:
                raise ValueError(result.get("message") or "Hosted activation was not registered")
            from . import session_guidance_refresh
            session_guidance_refresh.refresh_after_register(path, args.session_id, source="resume")
            return 0
        except Exception as exc:
            output.err(f"Failed to register hosted activation: {exc}")
            return 1
    wt_id = getattr(args, "worktree_id", None)
    session_id = getattr(args, "session_id", None)
    cwd = getattr(args, "cwd", None)
    pid = getattr(args, "pid", None)
    event_at = None
    source = getattr(args, "source", None) or "hook"
    resident_environment = getattr(args, "resident_environment", False)
    pane_id = getattr(args, "pane", None)
    if not pane_id and not resident_environment:
        pane_id = os.environ.get("TMUX_PANE") or os.environ.get("PSMUX_PANE") or None
    if isinstance(pane_id, str):
        pane_id = pane_id.strip() or None

    payload = getattr(args, "hook_payload", None)
    if getattr(args, "stdin", False):
        payload = _read_hook_stdin()
    if isinstance(payload, dict) and payload:
        session_id = session_id or payload.get("sessionId")
        cwd = cwd or payload.get("cwd")
        event_at = _hook_event_timestamp(payload)
        hook_source = payload.get("source")
        if source.startswith("hook") and isinstance(hook_source, str) and hook_source.strip():
            source = f"hook:{hook_source.strip()}"

    if not session_id and not resident_environment:
        session_id = os.environ.get("COPILOT_AGENT_SESSION_ID") or None
    if not session_id:
        return 0
    candidate_token = getattr(args, "handoff_candidate_token", None) or (
        None if resident_environment else os.environ.get(_session_handoff_token())
    ) or None
    non_interactive_prompt = (
        source.startswith("hook") and not getattr(args, "handoff_token", None)
        and session_liveness.session_is_non_interactive_prompt(
            session_id, pid=pid, payload=payload, resident=resident_environment,
        )
    )
    selector_kind: session_cwd_guard.SelectorKind = "explicit" if wt_id else "cwd"
    if not wt_id:
        wt_id = _activate_hook_session_binding(session_id, payload, resident=resident_environment, pid=pid)
        if wt_id:
            selector_kind = "env-binding"

    if not wt_id and cwd:
        _activate_project_for_path(cwd, force=True)
        try:
            wt_id = tracking.find_worktree_id_by_cwd(cwd)
        except Exception:
            wt_id = None
        if not wt_id and not non_interactive_prompt:
            try:
                wt_id = _core()._adopt_linked_worktree(cwd, identity_mode="tuple-v1")
            except (OSError, ValueError, RuntimeError) as exc:
                output.err(f"Failed to adopt linked worktree: {exc}")
                return 1

    mux_binding = None
    if non_interactive_prompt and candidate_token:
        from .tracking_session_registration_write import handoff_token_is_pending

        if not wt_id:
            mux_binding, wt_id = _recover_mux_binding(session_id, need_wt=True)
            if wt_id:
                selector_kind = "mux"
        if wt_id and (cfg.active_project() or _activate_project_for_worktree_id(wt_id) or True):
            non_interactive_prompt = not handoff_token_is_pending(wt_id, candidate_token)
    if non_interactive_prompt:
        session_liveness.mark_session_non_interactive_prompt(session_id)
        if getattr(args, "emit_context", False):
            if wt_id and not cfg.active_project():
                _activate_project_for_worktree_id(wt_id)
            _emit_register_session_result(args, session_registration_context.prompt_context(args, wt_id, pane_id=pane_id))
        return 0
    if not retained_record_writer.active() and _status_monitor_enabled():
        _ensure_status_monitor()
    if mux_binding is None and (not wt_id or not pane_id):
        mux_binding, recovered_wt = _recover_mux_binding(session_id, need_wt=not wt_id)
        if not wt_id and recovered_wt:
            wt_id, selector_kind = recovered_wt, "mux"
    if not wt_id:
        if getattr(args, "emit_context", False):
            from . import session_projection

            report = session_projection.recovery_report(session_id, cwd=cwd)
            message = session_projection.render_recovery_context(report)
            _emit_register_session_result(args, {"additionalContext": message} if message else {})
        return 0
    if not cfg.active_project():
        _activate_project_for_worktree_id(wt_id)
    refusal = session_cwd_guard.check_registration_admission(
        session_id=session_id, worktree_id=wt_id, cwd=cwd, selector_kind=selector_kind,
    )
    if refusal is not None:
        if getattr(args, "emit_context", False):
            sys.stderr.write(f"[agent-worktrees] {refusal}\n")
            _emit_register_session_result(args, {})
        else:
            output.err(refusal)
        return 1
    recovered_mux = (
        mux_binding
        if mux_binding
        and sessions.mux_session_name(mux_binding.get("worktree_id") or "")
        == sessions.mux_session_name(wt_id)
        else None
    )
    if recovered_mux:
        pane_id = pane_id or recovered_mux.get("pane_id")
        pid = pid or recovered_mux.get("copilot_pid")

    candidate_associated = False
    candidate_predecessor = None
    linked_handoff = None
    native_witness = native_lifecycle_source.witness(payload, resident=resident_environment)
    source_identity = native_lifecycle_source.start_identity(session_id, native_witness)
    if source_identity is None and payload is None and not resident_environment and isinstance(pid, int) and pid > 0:
        source_identity = native_lifecycle_source.retained_start_identity(session_id, pid)
    pid = session_liveness.session_copilot_pid(
        session_id, pid=pid, payload=payload, resident=resident_environment,
    )
    try:
        linked_handoff = getattr(tracking, "register_session")(
            wt_id,
            session_id,
            pid=pid,
            pane_id=pane_id,
            started_at=event_at,
            source=source,
            handoff_token=getattr(args, "handoff_token", None),
            candidate_token=candidate_token,
            initial_projection=source == "hook:new",
            source_identity=source_identity,
        )
        session_liveness.clear_session_non_interactive_prompt(session_id)
        worktree_trust.ensure_record_trusted(tracking.load_record(tracking._owning_tracking_dir(wt_id) / f"{wt_id}.yaml"))
        if candidate_token:
            yaml_path = cfg.tracking_dir() / f"{wt_id}.yaml"
            with tracking._RecordLock(yaml_path):
                candidate_record = tracking.load_record(yaml_path)
                candidate_handoff = next(
                    (item for item in candidate_record.handoffs if item.token == candidate_token),
                    None,
                )
                if not candidate_handoff or candidate_handoff.state not in {"linked", "cancelled"}:
                    candidate_predecessor = (
                        candidate_handoff.predecessor if candidate_handoff else None
                    )
                    getattr(tracking, "associate_handoff_candidate")(
                        candidate_record, candidate_token, session_id,
                        associated_at=event_at, save=False,
                    )
                    tracking.save_record(candidate_record, yaml_path)
                    candidate_associated = True
    except Exception as e:
        output.err(f"Failed to register session: {e}")
        return 1
    launch_native_observation.observe_registration(
        tracking._owning_tracking_dir(wt_id) / f"{wt_id}.yaml",
        session_id, source_identity, payload=payload, witness=native_witness,
        resident=resident_environment,
    )
    try:
        from . import handoff_diagnostics
        registration_project = cfg.active_project()
        binding_path = cfg.tracking_dir() / f"{wt_id}.yaml"
        with tracking._RecordLock(binding_path, blocking=False, require_sidecar=True) as binding_guard:
            if binding_guard.acquired:
                binding_record = getattr(tracking, "_load_record_uncached")(binding_path)
                handoff_diagnostics.stamp_session_state_worktree_binding(
                    session_id, wt_id, worktree_dir=binding_record.worktree_path,
                    worktree_record=binding_record if binding_record.repo == registration_project else None,
                )
    except Exception:
        pass
    profile_assignment.bind(
        getattr(args, "assignment_token", None)
        or (
            None
            if resident_environment
            else os.environ.get(profile_assignment.ASSIGNMENT_TOKEN_ENV)
        ),
        session_id,
        wt_id,
    )
    profile_assignment.maintain()
    launch_id = getattr(args, "launch_id", None) or (
        None if resident_environment else os.environ.get("WORKTREE_LAUNCH_ID")
    )
    activity.log_event("session_started", worktree_id=wt_id, session_id=session_id, launch_id=launch_id)
    if candidate_associated:
        from . import handoff_diagnostics

        handoff_diagnostics.stamp_session_state_handoff(
            session_id, handoff_token=candidate_token, predecessor_session_id=candidate_predecessor,
        )
        activity.log_event(
            "handoff_successor_session_start_bound",
            worktree_id=wt_id, session_id=session_id, handoff_token=candidate_token,
            predecessor_session_id=candidate_predecessor, launch_id=launch_id,
        )
    _emit_handoff_claim_stages(wt_id, session_id, linked_handoff, launch_id=launch_id)
    record = None
    try:
        rec_path = cfg.tracking_dir() / f"{wt_id}.yaml"
        if rec_path.exists():
            record = tracking.load_record(rec_path)
    except Exception:
        record = None
    upd_path = cwd
    if record is not None and not session_cwd_guard.cwd_within(cwd, record.worktree_path):
        upd_path = record.worktree_path
    if not retained_record_writer.active() and not _register_manager_owned_monitor_session(
        wt_id,
        upd_path,
        project=cfg.active_project(),
        session_name=(recovered_mux or {}).get("session_name"),
    ):
        _spawn_status_updater(wt_id, upd_path)

    if getattr(args, "emit_context", False):
        message = session_registration_context.bound_context(
            args, wt_id, session_id, record, cwd=cwd, pane_id=pane_id,
            mux_session=(recovered_mux.get("session_name") if recovered_mux else None),
        )
        if candidate_associated:
            message += (
                "\n[agent-worktrees] This started session is associated with "
                f"pending handoff token {candidate_token}; the predecessor "
                "remains head until this successor explicitly consumes and "
                "acknowledges the handoff."
            )
        _emit_register_session_result(args, {"additionalContext": message})
    elif getattr(args, "hook_payload", None) is None and not getattr(args, "stdin", False):
        from . import session_guidance_refresh
        session_guidance_refresh.refresh_after_register(
            record, session_id, pane_id=pane_id,
            mux_session=(recovered_mux.get("session_name") if recovered_mux else None),
        )
    return 0


@retained_record_writer.command
def cmd_bind_session(args: argparse.Namespace) -> int:
    """Explicitly bind THIS Copilot session to a worktree it declares (JSON out)."""
    session_id = getattr(args, "session_id", None) or (
        os.environ.get("COPILOT_AGENT_SESSION_ID") or None
    )
    if not session_id:
        return output._json_error(
            "could not determine the session id to bind: pass --session-id "
            "(COPILOT_AGENT_SESSION_ID was not set)",
            exit_code=2,
        )

    pane_id = getattr(args, "pane", None) or os.environ.get("TMUX_PANE") or os.environ.get("PSMUX_PANE") or None
    if isinstance(pane_id, str):
        pane_id = pane_id.strip() or None

    explicit_wt_id = getattr(args, "worktree_id", None)
    explicit_wdir = getattr(args, "worktree_dir", None)
    wt_id = explicit_wt_id
    wdir = explicit_wdir or os.getcwd()
    if wt_id:
        if not cfg.active_project() and not _activate_project_for_worktree_id(wt_id):
            return output._json_error(
                f"could not find the adopted project that owns worktree '{wt_id}'", exit_code=3,
            )
        try:
            wt_id = worktree_identity._resolve_worktree_id(wt_id)
        except Exception as e:
            return output._json_error(f"could not resolve worktree '{wt_id}': {e}")
    else:
        _activate_project_for_path(wdir)
        try:
            wt_id = tracking.find_worktree_id_by_cwd(wdir)
        except Exception:
            wt_id = None
    if not wt_id:
        return output._json_error(
            f"'{wdir}' is not inside a tracked worktree; pass --worktree-dir "
            "pointing at the worktree checkout (or --worktree-id)", exit_code=3,
        )
    from . import invocation_project
    admission_cwd = explicit_wdir or invocation_project.pre_routing_cwd() or os.getcwd()
    refusal = session_cwd_guard.check_registration_admission(
        session_id=session_id, worktree_id=wt_id,
        cwd=admission_cwd, selector_kind="env-binding",
    )
    if refusal is not None:
        return output._json_error(refusal, exit_code=3)

    handoff_token = getattr(args, "handoff_token", None)
    candidate_before_ack = None
    if handoff_token:
        try:
            before_record = tracking.load_record(cfg.tracking_dir() / f"{wt_id}.yaml")
            pending = next(
                (item for item in before_record.handoffs if item.token == handoff_token),
                None,
            )
            candidate_before_ack = pending.candidate if pending else None
        except Exception:
            candidate_before_ack = None

    try:
        from . import tracking_write

        pid = session_liveness.session_copilot_pid(session_id, pid=getattr(args, "pid", None))
        linked_handoff = getattr(tracking, "register_session")(
            wt_id,
            session_id,
            pid=pid,
            pane_id=pane_id,
            source="bind",
            handoff_token=handoff_token,
            request_deadline_s=tracking_write.REQUEST_DEADLINE_S,
            source_identity=native_lifecycle_source.start_identity(
                session_id, native_lifecycle_source.witness(None, resident=False),
            ),
        )
        bound_record = tracking.load_record(tracking._owning_tracking_dir(wt_id) / f"{wt_id}.yaml")
        session_liveness.clear_session_non_interactive_prompt(session_id)
        worktree_trust.ensure_record_trusted(bound_record)
        from . import promoted_footprint_overlay

        promoted_footprint_overlay.sync_record_and_pair_overlays(bound_record, ensure_trust=False)
        profile_assignment.bind(
            getattr(args, "assignment_token", None)
            or os.environ.get(profile_assignment.ASSIGNMENT_TOKEN_ENV),
            session_id,
            wt_id,
        )
    except Exception as e:
        return output._json_error(f"failed to bind session: {e}")

    activity.log_event(
        "session_bound",
        worktree_id=wt_id,
        session_id=session_id,
        source="bind-session",
        pane=pane_id,
    )
    _emit_handoff_claim_stages(
        wt_id,
        session_id,
        linked_handoff,
        launch_id=os.environ.get("WORKTREE_LAUNCH_ID"),
    )

    _note_disposition_snapshot(wt_id, summary="", kind="bind", session_id=session_id)

    try:
        rec_path = cfg.tracking_dir() / f"{wt_id}.yaml"
        upd_path = tracking.load_record(rec_path).worktree_path if rec_path.exists() else None
    except Exception:
        upd_path = None
    if not retained_record_writer.active() and not _register_manager_owned_monitor_session(
        wt_id,
        upd_path or wdir,
        project=cfg.active_project(),
    ):
        _spawn_status_updater(wt_id, upd_path or wdir)

    try:
        head = tracking.load_record(cfg.tracking_dir() / f"{wt_id}.yaml").resolved_head_session
    except Exception:
        head = None
    sys.stderr.write(_session_register_write.head_hold_note(session_id, head))
    output._json_output(
        {
            "worktree_id": wt_id,
            "session": session_id,
            "pane": pane_id,
            "bound": True,
            "head_session": head,
            "is_head": head == session_id,
            "handoff_token": handoff_token,
            "candidate_before_ack": candidate_before_ack,
            "candidate_acknowledged": bool(handoff_token and candidate_before_ack == session_id),
        }
    )
    return 0


_BIND_NUDGE_COOLDOWN_S = 90


def _bind_nudge_should_fire(record: tracking.WorktreeRecord | None) -> bool:
    """Whether an active agent in this worktree looks UNBOUND and should be nudged."""
    if record is None:
        return False
    try:
        return record.resolved_head_session is None
    except Exception:
        return False


def cmd_note_handoff(args: argparse.Namespace) -> int:
    """Append a session-tagged ``handoff`` entry to this worktree's history."""
    session_id = getattr(args, "session_id", None) or (
        os.environ.get("COPILOT_AGENT_SESSION_ID") or None
    )
    wt_id = getattr(args, "worktree_id", None)
    wdir = getattr(args, "worktree_dir", None) or os.getcwd()
    if wt_id:
        wt_id = worktree_identity._resolve_worktree_id(wt_id)
    else:
        _activate_project_for_path(wdir)
        try:
            wt_id = tracking.find_worktree_id_by_cwd(wdir)
        except Exception:
            wt_id = None
    if not wt_id:
        output._json_output({"noted": False, "reason": "not a tracked worktree"})
        return 0

    task = (getattr(args, "task", None) or "").strip()
    title = (getattr(args, "title", None) or "").strip()
    parts = []
    if title:
        parts.append(title)
    if task:
        parts.append(f"handoff task {task}")
    summary = " -- ".join(parts) if parts else "handoff stored"

    handoff_ordinal = None
    if task and session_id:
        try:
            yaml_path = cfg.tracking_dir() / f"{wt_id}.yaml"
            existing = tracking.load_record(yaml_path)
            if existing.session_entry(session_id) is None:
                getattr(tracking, "register_session")(
                    wt_id,
                    session_id,
                    source="handoff",
                )
            with tracking._RecordLock(yaml_path):
                record = tracking.load_record(yaml_path)
                handoff = getattr(tracking, "open_handoff")(
                    record, session_id, task, save=False,
                    live_cutover=bool(getattr(args, "live_cutover", False)),
                )
                tracking.save_record(record, yaml_path)
                handoff_ordinal = handoff.ordinal
        except Exception:
            handoff_ordinal = None

    _note_disposition_snapshot(wt_id, summary=summary, kind="handoff", session_id=session_id)
    hook_ipc.send_best_effort("handoffWake", {"worktree_id": wt_id})
    output._json_output(
        {
            "noted": True,
            "worktree_id": wt_id,
            "session": session_id,
            "task": task or None,
            "handoff_ordinal": handoff_ordinal,
            "live_cutover": bool(getattr(args, "live_cutover", False)),
        }
    )
    return 0


def _bind_nudge_decision(cwd: str, *, deadline: float | None = None, scope: ContextManager[Callable[[Path], Path | None] | None] | None = None) -> dict[str, Any]:
    """Return the advisory bind reminder without importing a CLI subprocess."""
    import time as _time

    try:
        with scope if scope is not None else nullcontext(None) as follow:
            _activate_project_for_path(cwd)
            directory = cfg.tracking_dir() if scope is None else follow(cfg.tracking_dir()) if follow else None
            if directory is None:
                return {}
            wt_id = tracking.find_worktree_id_by_cwd(cwd) if scope is None else tracking.find_worktree_id_by_cwd(cwd, directory=directory)
            if not wt_id:
                return {}
            yaml_path = directory / f"{wt_id}.yaml"
            if not yaml_path.exists():
                return {}
            record = tracking.load_record(yaml_path)
            if not _bind_nudge_should_fire(record):
                return {}

            stamp = yaml_path.with_suffix(".bind-nudge-at")
            now = _time.time()
            try:
                if stamp.exists() and (now - stamp.stat().st_mtime) < _BIND_NUDGE_COOLDOWN_S:
                    return {}
            except Exception:
                pass

            wdir = record.worktree_path or cwd
            msg = (
                "[agent-worktrees] This worktree has no session bound on record, but "
                "you are working in it -- so its live tracking (status bar, picker) is "
                "inactive. If you started here (or changed directory in) without being "
                "registered, restore the binding by running:\n"
                f"    agent-worktrees bind-session --worktree-dir={wdir}\n"
                "This is a one-time declaration; once bound, this reminder stops."
            )
            if deadline is not None and _time.time() >= deadline:
                return {}
            try:
                stamp.write_text(str(now), encoding="utf-8")
            except Exception:
                pass
            return {"additionalContext": msg}
    except Exception:
        return {}


def cmd_bind_nudge(args: argparse.Namespace) -> int:
    """postToolUse hook: nudge an unbound-but-active session to bind (JSON out)."""
    import json as _json

    def _emit(obj: object) -> int:
        try:
            sys.stdout.write(_json.dumps(obj))
        except Exception:
            pass
        return 0

    try:
        cwd = getattr(args, "cwd", None)
        if not cwd and getattr(args, "stdin", False):
            payload = _read_hook_stdin()
            if payload:
                cwd = payload.get("workingDirectory") or payload.get("cwd")
        return _emit(_bind_nudge_decision(cwd or os.getcwd()))
    except Exception:
        return _emit({})


def _recover_mux_binding(session_id: str, *, need_wt: bool) -> tuple[dict[str, Any] | None, str | None]:
    try:
        mux_binding = sessions.mux_binding_for_session(session_id)
    except Exception:
        return None, None
    if not mux_binding or not need_wt:
        return mux_binding, None
    candidate = _resolve_mux_worktree_id(mux_binding.get("worktree_id")) or mux_binding.get("worktree_id")
    return mux_binding, candidate if candidate and _activate_project_for_worktree_id(candidate) else None


def _activate_hook_session_binding(
    session_id: str, payload: object, *, resident: bool, pid: int | None = None,
) -> str | None:
    hook_payload = payload if isinstance(payload, dict) else None
    if not resident:
        return _activate_session_binding(session_id, payload=hook_payload, resident=False, pid=pid)
    metadata = hook_payload.get("_agentWorktrees") if hook_payload else None
    env = metadata.get("environment") if isinstance(metadata, dict) else None
    return _activate_session_binding(session_id, environment=env if isinstance(env, dict) else {}, payload=hook_payload, resident=True, pid=pid)


def _activate_session_binding(
    session_id: str | None, *, environment: dict[str, Any] | None = None,
    payload: dict[str, Any] | None = None, resident: bool = False, pid: int | None = None,
) -> str | None:
    """Activate and return a scoped bare-resume worktree binding."""
    binding_environment = os.environ if environment is None else environment
    bound_session = binding_environment.get(_session_bind_session_key())
    worktree_id = binding_environment.get(_session_bind_worktree_key())
    project = binding_environment.get(_session_bind_project_key())
    if not session_id or not bound_session or not worktree_id or not project:
        return None
    try:
        resolved, _anchor = _resolve_active_project(project)
        if not resolved:
            return None
        if bound_session != session_id:
            return session_liveness.activate_switched_session_binding(
                resolved, worktree_id, bound_session, session_id,
                pid=pid, payload=payload, resident=resident,
            )
        cfg.set_active_project(resolved)
    except Exception:
        return None
    return worktree_id


def cmd_deregister_session(args: argparse.Namespace) -> int:
    """Mark a Copilot session as ended on a worktree (hook-invoked)."""
    wt_id = getattr(args, "worktree_id", None)
    session_id = getattr(args, "session_id", None)
    cwd = getattr(args, "cwd", None)
    event_at = None
    source = "hook"
    payload = getattr(args, "hook_payload", None)
    resident_environment = getattr(args, "resident_environment", False)
    if getattr(args, "stdin", False):
        payload = _read_hook_stdin()
    end_reason = None
    if isinstance(payload, dict) and payload:
        session_id = session_id or payload.get("sessionId")
        cwd = cwd or payload.get("cwd")
        event_at = _hook_event_timestamp(payload)
        hook_source = payload.get("source")
        if isinstance(hook_source, str) and hook_source.strip():
            source = f"hook:{hook_source.strip()}"
        reason = payload.get("reason")
        if reason in ("complete", "error", "abort", "timeout", "user_exit"):
            end_reason = reason
        elif reason is not None:
            output.err("Native session end reason is unrecognized; closure cause is unconfirmed.")
    if not session_id and not resident_environment:
        session_id = os.environ.get("COPILOT_AGENT_SESSION_ID") or None
    if not session_id:
        return 0
    if not wt_id:
        wt_id = _activate_hook_session_binding(
            session_id, payload, resident=resident_environment,
        )
    if not wt_id and cwd:
        _activate_project_for_path(cwd)
        try:
            wt_id = tracking.find_worktree_id_by_cwd(cwd)
        except Exception:
            wt_id = None
    if not wt_id:
        yaml_path = _find_tracking_file_by_session(session_id)
        if yaml_path is not None:
            try:
                wt_id = tracking.load_record(yaml_path).worktree_id
                _activate_project_for_worktree_id(wt_id)
            except Exception:
                wt_id = None
    if wt_id:
        if not cfg.active_project():
            _activate_project_for_worktree_id(wt_id)
        try:
            wt_id = worktree_identity._resolve_worktree_id(wt_id)
        except Exception:
            return 0
    if not wt_id:
        return 0
    try:
        record = tracking.load_record(cfg.tracking_dir() / f"{wt_id}.yaml")
        source_identity = native_lifecycle_source.end_identity(
            session_id,
            native_lifecycle_source.witness(payload, resident=resident_environment),
            record.session_entry(session_id),
        )
        result = getattr(tracking, "deregister_session")(
            wt_id, session_id, ended_at=event_at, source=source,
            source_identity=source_identity, end_reason=end_reason,
        )
        lifecycle = (result or {}).get("lifecycle")
        if lifecycle in (None, "ended"):
            _capture_session_title(
                wt_id, session_id, ended_activation=(result or {}).get("activation"),
            )
        holder = getattr(args, "result_holder", None)
        if isinstance(holder, list):
            holder.append(result or {})
    except Exception as e:
        output.err(f"Failed to deregister session: {e}")
        return 1
    activity.log_event(
        "session_ended" if lifecycle in (None, "ended") else "session_end_observed",
        worktree_id=wt_id,
        session_id=session_id,
        launch_id=getattr(args, "launch_id", None) or (
            None if resident_environment else os.environ.get("WORKTREE_LAUNCH_ID")
        ),
    )
    return 0
