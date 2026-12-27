"""Launch-planning helpers for the ``resolve`` command family."""

from __future__ import annotations

import argparse
from collections.abc import Callable
import dataclasses
import os
import secrets
import sys
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, ParamSpec, TypeVar, cast

from . import activity, codename_tracking, git_ops, local_cache_refresh, output, profile_assignment, sessions, tracking, tracking_write
from . import config as cfg
from .launch_preflight import LaunchPreflight
from .resume_seed import (
    RETAINED_HANDOFF_WARNING, cold_start_error, plain_live_open,
    preserve_unconfirmed_seed, seed_for_attempt,
)
from .launch_seed_exec import deferred_command, native_resume_correlation
from .worktree_creation import LaunchSeedStagingFailure
from .worktree_naming import prospective_session_worktree_id

if TYPE_CHECKING:
    from .claims_cli import CoordinationReadinessFailure
    from .creation_allocation import AdmittedAllocation
    from .creation_identity import IdentityMode
    from .receiving_allocation import ReceivingAllocation
    from .state_root import CoordinationReadiness

P = ParamSpec("P")
R = TypeVar("R")


def emit_launch_preflight_error(
    preflight: LaunchPreflight, *, json_output: bool = False
) -> int:
    """Emit a controlled launch error in the caller's established format."""
    message = preflight.error or "launch preflight failed"
    if json_output:
        return output._json_error(message, exit_code=3)
    print(f"  \u2717 {message}", file=sys.stderr)
    _emit_plan({"action": "error", "error": message, "exit_code": 3})
    return 3


def preflight_launch(
    config: cfg.Config, args: argparse.Namespace, work_dir: str,
    *, allocation_source: str | None = None,
) -> LaunchPreflight:
    """Read-only validation before any launch-side mutation."""
    from . import state_root as state_root_mod
    from . import agent_policy
    from repository_policy import AgentHostingError

    try:
        # A New allocation does not exist yet; its source policy is authoritative
        # until the allocated checkout can be checked at the receiving boundary.
        agent_policy.require(allocation_source if allocation_source is not None else work_dir)
    except AgentHostingError as exc:
        return LaunchPreflight(policy_error=str(exc))

    recovery = getattr(args, "recovery", False)
    preflight = LaunchPreflight()
    if allocation_source is not None and not recovery:
        from .launch_preflight import new_authoring_preflight

        preflight = new_authoring_preflight(config, source=allocation_source)
        if preflight.error:
            return preflight
    repo = config.default_repo
    platform_key = config.platform if config.platform != "wsl" else "linux"
    launch_map = repo.launch_recovery if recovery else repo.launch
    config_root = None
    if not recovery and platform_key not in launch_map and repo.setup_hook.get(platform_key):
        config_root = state_root_mod.resolve_config_root(
            config, cwd=work_dir, project=cfg.active_project()
        )
    return dataclasses.replace(preflight, config_root=config_root)


def _core() -> ModuleType:
    from . import __main__ as core

    return core


def _core_helper(name: str, local: Callable[P, R]) -> Callable[P, R]:
    candidate = vars(_core()).get(name)
    if callable(candidate) and candidate is not local:
        return cast(Callable[P, R], candidate)
    return local


def _build_env(
    profile: cfg.CopilotProfile | None, session_env: dict[str, str] | None = None,
    work_dir: str | None = None, *, config: cfg.Config | None = None,
) -> dict[str, str]:
    return _core_helper("_build_env", _build_env)(
        profile, session_env, work_dir, config=config,
    )


def _build_launch_cmd(
    config: cfg.Config, args: argparse.Namespace, work_dir: str,
    profile: cfg.CopilotProfile | None = None, *, preflight: LaunchPreflight | None = None,
    fallback_copilot_path: str | None = None,
    resume_session: str | None = None,
    session_model: object = None,
    acp: bool = False,
) -> list[str]:
    return _core_helper("_build_launch_cmd", _build_launch_cmd)(
        config, args, work_dir, profile, preflight=preflight,
        fallback_copilot_path=fallback_copilot_path,
        resume_session=resume_session,
        session_model=session_model,
        **({"acp": True} if acp else {}),
    )


def _coordination_failure_type() -> type[CoordinationReadinessFailure]:
    return cast(type["CoordinationReadinessFailure"], getattr(_core(), "CoordinationReadinessFailure"))


def _create_worktree_core(
    config: cfg.Config, *, profile: cfg.CopilotProfile | None = None,
    profile_is_explicit: bool = True, no_mux: bool = False,
    kind: tracking.WorktreeKind = "session", owner: str | None = None,
    interface: tracking.WorktreeInterface | None = None,
    origin: tracking.WorktreeOrigin | None = None, name: str | None = None,
    parent_session: str | None = None, inherit_parent_session: bool = True,
    caller_worktree: str | None = None, owner_ref: str | None = None,
    dispatch_attempt: dict[str, object] | None = None,
    launch_preflight: LaunchPreflight | None = None, recovery: bool = False,
    bound_agent: str | None = None, no_pair: bool = False,
    defer_projections: bool = False, pending_seed: str | None = None,
    pending_seed_id: str | None = None, allocation: tuple[str, str] | None = None,
    admitted_allocation: AdmittedAllocation | None = None, creation_key: str | None = None,
    creation_intent: Callable[[dict[str, object]], None] | None = None,
    identity_mode: IdentityMode = "legacy", build_launch_plan: bool = True,
    receiving_allocation: ReceivingAllocation | None = None,
    copilot_args: list[str] | None = None,
) -> dict[str, object]:
    return _core_helper("_create_worktree_core", _create_worktree_core)(
        config, profile=profile, profile_is_explicit=profile_is_explicit, no_mux=no_mux,
        kind=kind, owner=owner, interface=interface, origin=origin, name=name,
        parent_session=parent_session, inherit_parent_session=inherit_parent_session,
        caller_worktree=caller_worktree, owner_ref=owner_ref, dispatch_attempt=dispatch_attempt,
        launch_preflight=launch_preflight, recovery=recovery, bound_agent=bound_agent,
        no_pair=no_pair, defer_projections=defer_projections, pending_seed=pending_seed,
        pending_seed_id=pending_seed_id, allocation=allocation,
        admitted_allocation=admitted_allocation, creation_key=creation_key,
        creation_intent=creation_intent, identity_mode=identity_mode,
        build_launch_plan=build_launch_plan, receiving_allocation=receiving_allocation,
        **({"copilot_args": copilot_args} if copilot_args else {}),
    )


def _emit_coordination_rejection(readiness: CoordinationReadiness, *, json_out: bool) -> int:
    return _core_helper("_emit_coordination_rejection", _emit_coordination_rejection)(
        readiness, json_out=json_out,
    )


def _emit_parent_context_hint(
    record: tracking.WorktreeRecord, *, to_stderr: bool = False,
) -> None:
    _core_helper("_emit_parent_context_hint", _emit_parent_context_hint)(
        record, to_stderr=to_stderr,
    )


def _emit_plan(plan: dict[str, object]) -> None:
    _core_helper("_emit_plan", _emit_plan)(output.with_launch_trace_support(plan))


def _launch_preflight_error(preflight: LaunchPreflight, *, json_output: bool = False) -> int:
    return _core_helper("_launch_preflight_error", _launch_preflight_error)(
        preflight, json_output=json_output,
    )


def _perform_remux(
    *, worktree_id: str | None, session_id: str | None, worktree_path: str | None,
    force_sudo: bool | None, apply_windows: bool, session_ids: list[str] | None = None,
) -> dict[str, object]:
    return _core_helper("_perform_remux", _perform_remux)(
        worktree_id=worktree_id, session_id=session_id, worktree_path=worktree_path,
        force_sudo=force_sudo, apply_windows=apply_windows, session_ids=session_ids,
    )


def _preflight_launch(
    config: cfg.Config, args: argparse.Namespace, work_dir: str, *,
    allocation_source: str | None = None,
) -> LaunchPreflight:
    return _core_helper("_preflight_launch", _preflight_launch)(
        config, args, work_dir, allocation_source=allocation_source,
    )


def _repo_session_env(config: cfg.Config, work_dir: str = "") -> dict[str, str]:
    return _core_helper("_repo_session_env", _repo_session_env)(config, work_dir)


def _worktree_to_dict(
    rec: tracking.WorktreeRecord, *, state_info: git_ops.WorktreeStateInfo | None = None,
    mux_info: sessions.MuxInfo | None = None, session_ctx: sessions.SessionContext | None = None,
    bare_orphan_wts: set[str] | None = None, bridge_live_wts: set[str] | None = None,
    include_profile_assignment_history: bool = False, current_only: bool = False,
    claim_records: dict[tuple[str, str, str], tracking.WorktreeRecord] | None = None,
) -> dict[str, object]:
    return _core_helper("_worktree_to_dict", _worktree_to_dict)(
        rec, state_info=state_info, mux_info=mux_info, session_ctx=session_ctx,
        bare_orphan_wts=bare_orphan_wts, bridge_live_wts=bridge_live_wts,
        include_profile_assignment_history=include_profile_assignment_history,
        current_only=current_only, claim_records=claim_records,
    )


def _session_bind_project_key() -> str:
    return cast(str, getattr(_core(), "_SESSION_BIND_PROJECT"))


def _session_bind_session_key() -> str:
    return cast(str, getattr(_core(), "_SESSION_BIND_SESSION"))


def _session_bind_worktree_key() -> str:
    return cast(str, getattr(_core(), "_SESSION_BIND_WORKTREE"))


@dataclasses.dataclass(slots=True)
class ResolveLaunchContext:
    """Explicit shared state for ``resolve`` launch sub-flows."""

    config: cfg.Config
    args: argparse.Namespace
    profile: cfg.CopilotProfile | None = None
    profile_is_explicit: bool = True
    record: tracking.WorktreeRecord | None = None
    launch_preflight: LaunchPreflight | None = None


def _resolve_profile(
    config: cfg.Config,
    args: argparse.Namespace,
) -> cfg.CopilotProfile | None:
    """Resolve --profile flag to a CopilotProfile object."""
    requested = getattr(args, "profile", None)
    if not requested:
        return None
    profiles = config.copilot_profiles or [cfg.DEFAULT_PROFILE]
    for profile in profiles:
        if profile.name == requested:
            return profile
    return None


def _picker_profile_choice(
    profiles: list[cfg.CopilotProfile],
    *,
    assignment_armed: bool,
    profile_idx: int,
) -> tuple[cfg.CopilotProfile, cfg.CopilotProfile | None]:
    """Return the ordinary picker profile and any manual authority override."""
    if assignment_armed and profile_idx == 0:
        return profiles[0], None
    selected = profiles[profile_idx - 1 if assignment_armed else profile_idx]
    return selected, selected


def _validate_profile_assignment_config(config: cfg.Config) -> None:
    """Validate authoritative assignment config before launch-class filtering."""
    profile_assignment.validate_policy(
        getattr(config, "profile_assignment", None),
        getattr(config, "copilot_profiles", []),
    )


def _launch_profile_selection(
    config: cfg.Config,
    args: argparse.Namespace,
    record: tracking.WorktreeRecord | None,
    *,
    lane: str,
    generation_key: str,
    ordinary_profile: cfg.CopilotProfile | None = None,
    explicit_profile: cfg.CopilotProfile | None = None,
    resume_session: str | None = None,
    predecessor_session: str | None = None,
    allocate_new: bool = True,
) -> profile_assignment.LaunchProfileSelection:
    """Resolve manual, replayed, or newly allocated launch profile identity."""
    policy = getattr(config, "profile_assignment", None)
    _validate_profile_assignment_config(config)
    if explicit_profile is not None or getattr(args, "profile", None):
        return profile_assignment.LaunchProfileSelection(profile=explicit_profile)
    if getattr(args, "recovery", False) or getattr(args, "emergency", False):
        return profile_assignment.LaunchProfileSelection(profile=ordinary_profile)
    if record is None:
        return profile_assignment.LaunchProfileSelection(profile=ordinary_profile)
    copilot_args = getattr(args, "copilot_args", []) or []
    native_replay = resume_session is not None and resume_session in {
        getattr(args, "native_resume_session", None),
        getattr(args, "bridge_acquisition", None),
    }
    bridge_acp = bool(getattr(args, "bridge", False)) and bool(getattr(args, "json", False))
    if not native_replay and (
        "--acp" in copilot_args
        or bridge_acp
        or getattr(record, "resolved_interface", "cli") != "cli"
    ):
        return profile_assignment.LaunchProfileSelection(profile=ordinary_profile)
    if (
        getattr(record, "resolved_origin", "user") != "user"
        or getattr(record, "kind", "session") != "session"
    ):
        return profile_assignment.LaunchProfileSelection(profile=ordinary_profile)
    if resume_session:
        return profile_assignment.replay(
            profile_assignment.assignment_for_session(record, resume_session),
            getattr(config, "copilot_profiles", []),
            fallback_profile=ordinary_profile,
        )
    if not allocate_new:
        warning = ""
        if getattr(args, "dry_run", False) and policy and policy.armed and lane in policy.eligible_lanes:
            warning = "Random profile assignment is deferred until launch; this preview reserves no profile."
        return profile_assignment.LaunchProfileSelection(profile=ordinary_profile, warning=warning)
    if policy is None:
        return profile_assignment.LaunchProfileSelection(profile=ordinary_profile)
    if not policy.armed:
        return profile_assignment.LaunchProfileSelection(profile=ordinary_profile)
    return profile_assignment.allocate_best_effort(
        policy,
        getattr(config, "copilot_profiles", []),
        fallback_profile=ordinary_profile,
        worktree_id=getattr(record, "worktree_id", generation_key),
        lane=lane,
        generation_key=generation_key,
        predecessor_session_id=predecessor_session,
    )


def _apply_assignment_env(
    env: dict[str, str],
    selection: profile_assignment.LaunchProfileSelection,
) -> dict[str, str]:
    """Add the durable assignment token to the launched session environment."""
    if not selection.launch_token:
        return env
    merged = dict(env)
    merged[profile_assignment.ASSIGNMENT_TOKEN_ENV] = selection.launch_token
    return merged


def _reflect_assignment(
    record: tracking.WorktreeRecord,
    selection: profile_assignment.LaunchProfileSelection,
) -> None:
    """Reflect a just-persisted assignment in an already-loaded record object."""
    assignment = selection.assignment
    if assignment is None:
        return
    identity = (
        assignment.policy,
        assignment.bag_generation,
        assignment.bag_position,
        assignment.assigned_at,
    )
    record.profile_assignments = [
        item
        for item in record.profile_assignments
        if (
            item.policy,
            item.bag_generation,
            item.bag_position,
            item.assigned_at,
        )
        != identity
    ]
    record.profile_assignments.append(assignment)


def _dispatch_validate_profile_assignment_config(config: cfg.Config) -> None:
    return _core_helper(
        "_validate_profile_assignment_config", _validate_profile_assignment_config
    )(config)


def _dispatch_launch_profile_selection(
    config: cfg.Config, args: argparse.Namespace, record: tracking.WorktreeRecord | None,
    *, lane: str, generation_key: str, ordinary_profile: cfg.CopilotProfile | None = None,
    explicit_profile: cfg.CopilotProfile | None = None, resume_session: str | None = None,
    predecessor_session: str | None = None, allocate_new: bool = True,
) -> profile_assignment.LaunchProfileSelection:
    return _core_helper("_launch_profile_selection", _launch_profile_selection)(
        config, args, record, lane=lane, generation_key=generation_key,
        ordinary_profile=ordinary_profile, explicit_profile=explicit_profile,
        resume_session=resume_session, predecessor_session=predecessor_session,
        allocate_new=allocate_new,
    )


def _dispatch_reflect_assignment(
    record: tracking.WorktreeRecord,
    selection: profile_assignment.LaunchProfileSelection,
) -> None:
    return _core_helper("_reflect_assignment", _reflect_assignment)(record, selection)


def _dispatch_apply_assignment_env(
    env: dict[str, str],
    selection: profile_assignment.LaunchProfileSelection,
) -> dict[str, str]:
    return _core_helper("_apply_assignment_env", _apply_assignment_env)(env, selection)


def prepare_base_admitted_launch(
    work_dir: str,
    args: argparse.Namespace,
    config: cfg.Config,
    *,
    checked_profile: str | None = None,
) -> str | None:
    """Run ``prepare_admitted_launch`` for base/anchor mode, honoring break-glass/recovery."""
    try:
        dry_run = bool(getattr(args, "dry_run", False))
        defer_proj = bool(getattr(args, "defer_projections", False))
        if checked_profile is not None:
            local_cache_refresh.prepare_admitted_launch(
                work_dir,
                dry_run=dry_run,
                defer_projections=defer_proj,
                config=config,
                checked_profile=checked_profile,
            )
        else:
            local_cache_refresh.prepare_admitted_launch(
                work_dir,
                dry_run=dry_run,
                defer_projections=defer_proj,
                config=config,
            )
        return None
    except local_cache_refresh.ToolRosterAdmissionError as exc:
        from agent_killswitch import breakglass_active

        if not (getattr(args, "recovery", False) or breakglass_active()):
            return str(exc)
        output.warn(f"Break-glass/recovery anchor launch proceeding despite failure: {exc}")
        return None
    except Exception as exc:
        from agent_killswitch import breakglass_active

        if not (getattr(args, "recovery", False) or breakglass_active()):
            raise
        output.warn(f"Break-glass/recovery anchor launch proceeding despite failure: {exc}")
        return None


def _resolve_base_repo(
    config: cfg.Config,
    args: argparse.Namespace,
    profile: cfg.CopilotProfile | None = None,
) -> int:
    """Resolve launch plan for base repo mode."""
    try:
        _dispatch_validate_profile_assignment_config(config)
    except profile_assignment.ProfileAssignmentError as exc:
        output.err(str(exc))
        _emit_plan({"action": "error", "error": str(exc), "exit_code": 3})
        return 3
    repo = config.default_repo
    new_authoring = getattr(args, "new_worktree", False) or getattr(args, "auto", False)
    launch_preflight = _preflight_launch(
        config, args, repo.anchor,
        **({"allocation_source": repo.anchor} if new_authoring else {}),
    )
    if launch_preflight.error:
        return _launch_preflight_error(launch_preflight)
    print()
    print("📂 Base Repo Mode -- No Worktree")
    print(f"   Path: {repo.anchor}")
    print()
    output.warn("Commits will go directly to the current branch.")
    print()

    # Even an informational status scan can refresh the Git index.
    dirty = git_ops.get_dirty_files(repo.anchor) if not args.dry_run and sys.stdin.isatty() else []
    if dirty:
        output.warn(f"Anchor repo has {len(dirty)} uncommitted change(s):")
        for path in dirty[:5]:
            print(f"     {path}")
        if len(dirty) > 5:
            print(f"     ... and {len(dirty) - 5} more")
        print()

    launch_cmd = _build_launch_cmd(
        config,
        args,
        repo.anchor,
        profile=profile,
        preflight=launch_preflight,
    )
    merged_env = _build_env(profile, _repo_session_env(config, repo.anchor), work_dir=repo.anchor)
    if args.dry_run:
        output.dry_run(f"Would launch: {' '.join(launch_cmd)}")
        if merged_env:
            env_str = ", ".join(f"{key}={value}" for key, value in merged_env.items())
            output.dry_run(f"Would set env: {env_str}")
        _emit_plan({"action": "none", "exit_code": 0})
        return 0

    raw_checked = getattr(launch_preflight, "checked_profile", None)
    checked_profile = raw_checked if isinstance(raw_checked, str) else None
    if prep_err := prepare_base_admitted_launch(
        repo.anchor, args, config, checked_profile=checked_profile
    ):
        output.err(prep_err)
        _emit_plan({"action": "error", "error": prep_err, "exit_code": 3})
        return 3
    _emit_plan(
        {
            "action": "exec",
            "work_dir": repo.anchor,
            "cmd": launch_cmd,
            "env": merged_env,
            "worktree_id": None,
            "post_exit": False,
            "no_mux": getattr(args, "no_mux", False),
        }
    )
    return 0


def _resolve_resume(
    record: tracking.WorktreeRecord,
    config: cfg.Config,
    args: argparse.Namespace,
    profile: cfg.CopilotProfile | None = None,
    profile_is_explicit: bool = True,
    launch_preflight: LaunchPreflight | None = None,
) -> int:
    """Resolve launch plan for resuming an existing worktree."""
    return _resolve_resume_context(
        ResolveLaunchContext(
            config=config,
            args=args,
            profile=profile,
            profile_is_explicit=profile_is_explicit,
            record=record,
            launch_preflight=launch_preflight,
        )
    )


def _resolve_resume_context(context: ResolveLaunchContext) -> int:
    config = context.config
    args = context.args
    record = context.record
    assert record is not None

    from . import checkout_hydration_auto

    if hydration_error := checkout_hydration_auto.entry_refusal(
        record, config, preview=bool(getattr(args, "dry_run", False)),
    ):
        output.err(hydration_error)
        _emit_plan({"action": "error", "error": hydration_error, "exit_code": 3})
        return 3
    admission = _preflight_launch(config, args, record.worktree_path)
    if admission.error:
        return _launch_preflight_error(admission)

    from .execution_spaces import ExecutionSpaceError, require_record_mutation
    try:
        require_record_mutation(record, config)
    except ExecutionSpaceError as exc:
        output.err(str(exc))
        _emit_plan({"action": "error", "error": str(exc), "exit_code": 3})
        return 3
    try:
        _dispatch_validate_profile_assignment_config(config)
    except profile_assignment.ProfileAssignmentError as exc:
        output.err(str(exc))
        _emit_plan({"action": "error", "error": str(exc), "exit_code": 3})
        return 3
    print()
    print(f"🌳 Resuming worktree: {record.worktree_id}")
    print(f"   Path: {record.worktree_path}")

    interactive = not getattr(args, "json", False) and not getattr(args, "base", False)
    verdict = None
    if not args.dry_run:
        try:
            verdict = sessions.verify_worktree_active(record)
        except Exception:
            verdict = None
    try:
        staged_seed = seed_for_attempt(record.yaml_path, record, args, verdict=verdict)
    except (ValueError, OSError, TimeoutError, tracking_write.AmbiguousWriteOutcome, tracking_write.ResidentRecoveryHeld) as exc:
        error = f"Could not stage launch prompt: {exc}"
        output.err(error)
        _emit_plan({"action": "error", "error": error, "exit_code": 3})
        return 3
    native_resume = getattr(args, "native_resume_session", None)
    retain_seed = preserve_unconfirmed_seed(args, staged_seed)
    preserve_seed = retain_seed or bool(native_resume and staged_seed)
    if (interactive and not args.dry_run) or staged_seed:
        if args.dry_run:
            try:
                verdict = sessions.verify_worktree_active(record)
            except Exception:
                verdict = None
        if staged_seed is not None and plain_live_open(args, verdict):
            staged_seed = None
        if staged_seed is not None:
            seed_error = cold_start_error(verdict, staged_seed.kind, preserving=retain_seed)
            if not seed_error and staged_seed.handoff_id and not preserve_seed:
                seed_error = (
                    "Previous launch-prompt handoff is unconfirmed; the seed is retained "
                    "but will not be automatically submitted twice."
                )
            if seed_error:
                output.err(seed_error)
                _emit_plan({"action": "error", "error": seed_error, "exit_code": 3})
                return 3
        if verdict is not None and verdict.mux_live:
            if getattr(args, "no_mux", False) or getattr(args, "bare_resume", False):
                print(
                    "   ↻ Live mux session found -- reattaching it "
                    "(overriding the requested launch mode)."
                )
            args.no_mux = False
            args.bare_resume = False

    if retain_seed or (preserve_seed and staged_seed is not None and staged_seed.handoff_id):
        print(f"   {RETAINED_HANDOFF_WARNING}", file=sys.stderr)
    bare_resume = getattr(args, "bare_resume", False)
    plan_work_dir = os.path.expanduser("~") if bare_resume else record.worktree_path
    launch_preflight = context.launch_preflight or _preflight_launch(config, args, plan_work_dir)
    if launch_preflight.error:
        return _launch_preflight_error(launch_preflight)

    if args.dry_run and getattr(args, "restore", False):
        message = "--restore preview is unsupported; no session was restored"
        output.err(message)
        _emit_plan({"action": "error", "error": message, "exit_code": 3})
        return 3
    if not args.dry_run:
        try:
            with tracking._RecordLock(record.yaml_path, require_sidecar=True):
                fresh = tracking.load_record(record.yaml_path)
                require_record_mutation(fresh, config)
                tracking.mark_resumed(fresh, save=False)
                tracking.save_record(fresh)
        except ExecutionSpaceError as exc:
            output.err(str(exc))
            _emit_plan({"action": "error", "error": str(exc), "exit_code": 3})
            return 3
        except TimeoutError as exc:
            message = f"Cannot resume {record.worktree_id}: contended by another process ({exc})"
            output.err(message)
            _emit_plan({"action": "error", "error": message, "exit_code": 3})
            return 3
        record.resume_count = fresh.resume_count
        record.last_resumed_at = fresh.last_resumed_at
        if hasattr(fresh, "codename") and not fresh.codename:
            try:
                fresh = codename_tracking.ensure_codename(
                    fresh,
                    cfg.tracking_dir(),
                    codename_tracking.wordlist_for_repo(config),
                    **codename_tracking.allocation_policy_kwargs_for_repo(config),
                )
            except codename_tracking.CodenameAttributionPolicyError as exc:
                output.err(str(exc))
                _emit_plan({"action": "error", "error": str(exc), "exit_code": 3})
                return 3
            record.codename = fresh.codename
            record.codename_source = fresh.codename_source
        activity.log_event(
            "worktree_resumed",
            worktree_id=record.worktree_id,
            branch=record.branch,
            resume_count=record.resume_count,
        )
        if verdict is not None:
            try:
                tracking.stamp_mux_live(record.worktree_id, verdict.mux_live, refresh=True)
                tracking.stamp_bound_live(
                    record.worktree_id, bool(verdict.live_session_ids), refresh=True
                )
            except Exception:
                pass

    resume_target = None
    if not getattr(args, "no_resume", False):
        resume_target = sessions.resolve_resume_target(record)
    try:
        selection = _dispatch_launch_profile_selection(
            config,
            args,
            record,
            lane="new",
            generation_key=f"new:{record.worktree_id}",
            ordinary_profile=context.profile,
            explicit_profile=context.profile if context.profile_is_explicit else None,
            resume_session=native_resume or resume_target,
            allocate_new=(not native_resume and not args.dry_run and not bool(verdict and verdict.mux_live)),
        )
    except profile_assignment.ProfileAssignmentError as exc:
        output.err(str(exc))
        _emit_plan({"action": "error", "error": str(exc), "exit_code": 3})
        return 3
    _dispatch_reflect_assignment(record, selection)
    if args.dry_run and (warning := getattr(selection, "warning", "")):
        output.warn(warning)

    from . import session_model_state

    effective_resume = native_resume or (None if bare_resume else resume_target)
    persisted_model = session_model_state.record_selection(record, effective_resume)
    launch_cmd = _build_launch_cmd(
        config,
        args,
        record.worktree_path,
        profile=selection.profile,
        preflight=launch_preflight,
        resume_session=effective_resume,
        session_model=persisted_model,
    )
    merged_env = _dispatch_apply_assignment_env(
        _build_env(
            selection.profile,
            _repo_session_env(config, record.worktree_path),
            work_dir=record.worktree_path,
        ),
        selection,
    )

    if bare_resume:
        launch_cmd = _build_launch_cmd(
            config,
            args,
            plan_work_dir,
            profile=selection.profile,
            preflight=launch_preflight,
        )
        merged_env = _dispatch_apply_assignment_env(
            _build_env(
                selection.profile,
                _repo_session_env(config, plan_work_dir),
                work_dir=plan_work_dir,
            ),
            selection,
        )

    no_resume = getattr(args, "no_resume", False) or bare_resume
    if not no_resume:
        if resume_target:
            from .native_arguments import append_native_arguments
            launch_cmd = append_native_arguments(launch_cmd, [f"--resume={resume_target}"])
            print(f"   Resuming session: {resume_target[:12]}…")
        else:
            _emit_parent_context_hint(record)
    elif bare_resume:
        print(
            f"   Bare resume: launching Copilot in {plan_work_dir} "
            f"(no auto-resume, dodges the worktree-cwd start bug)."
        )
        if resume_target:
            print(f"   Inside Copilot, run:  /resume {resume_target}")

    if bare_resume and resume_target:
        merged_env = dict(merged_env)
        merged_env[_session_bind_project_key()] = config.repo_name
        merged_env[_session_bind_worktree_key()] = record.worktree_id
        merged_env[_session_bind_session_key()] = resume_target

    seed_pending = bool(staged_seed and not bare_resume and not preserve_seed)
    merged_env["WORKTREE_NO_PROVISION"] = "0" if getattr(args, "first_launch", False) else "1"
    if native_resume and (seed_pending or not no_resume):
        return output._json_error("Native ACP resume cannot consume a launch seed or select CLI history", exit_code=3)
    if not args.dry_run:
        from . import permissions, worktree_trust

        try:
            worktree_trust.prepare_for_launch(
                record, config, defer_projections=getattr(args, "defer_projections", False),
            )
        except (permissions.FolderTrustError, ExecutionSpaceError, local_cache_refresh.ToolRosterAdmissionError) as exc:
            output.err(str(exc))
            _emit_plan({"action": "error", "error": str(exc), "exit_code": 3})
            return 3
    if seed_pending:
        assert staged_seed is not None
        launch_cmd = deferred_command(
            launch_cmd, record.yaml_path, seed_id=staged_seed.seed_id, prepare_native=not args.dry_run,
            environment=merged_env,
            mux=not getattr(args, "no_mux", False),
        )
        print("   Launch prompt staged until Copilot handoff.")
    else:
        launch_cmd = deferred_command(
            launch_cmd, record.yaml_path, admission_only=True, prepare_native=not args.dry_run,
            preserve_seed_id=staged_seed.seed_id if staged_seed else None,
            native_resume_session=native_resume,
            correlation=native_resume_correlation(record.yaml_path, record, args),
            environment=merged_env,
            mux=not getattr(args, "no_mux", False),
        )

    print()

    if args.dry_run:
        output.dry_run(f"Would launch: {' '.join(launch_cmd)}")
        if merged_env:
            env_str = ", ".join(f"{key}={value}" for key, value in merged_env.items())
            output.dry_run(f"Would set env: {env_str}")
        _emit_plan({"action": "none", "exit_code": 0})
        return 0

    plan = {
        "action": "exec",
        "work_dir": plan_work_dir,
        "status_path": record.worktree_path,
        "cmd": launch_cmd,
        "env": merged_env,
        "worktree_id": record.worktree_id,
        "record_path": str(record.yaml_path),
        "pane_shell_version": 1,
        "post_exit": True,
        "no_mux": getattr(args, "no_mux", False),
        "mux_join_existing": bool(verdict and verdict.mux_probe_ok and verdict.mux_live),
        "seed_claimed": False,
        "seed_pending": seed_pending,
        "seed_id": staged_seed.seed_id if seed_pending and staged_seed is not None else None,
        "seed_kind": staged_seed.kind if seed_pending and staged_seed is not None else None,
        "project": config.repo_name,
    }
    if selection.assignment is not None:
        plan["profile_assignment"] = profile_assignment.metadata(selection.assignment)
    if preserve_seed and staged_seed is not None:
        plan["seed_preserved_id"] = staged_seed.seed_id
        plan["seed_preservation_version"] = 1
    _emit_plan(plan)
    return 0


def _resolve_new(
    config: cfg.Config,
    args: argparse.Namespace,
    profile: cfg.CopilotProfile | None = None,
    profile_is_explicit: bool = True,
) -> int:
    """Resolve launch plan for creating a new worktree."""
    return _resolve_new_context(
        ResolveLaunchContext(
            config=config,
            args=args,
            profile=profile,
            profile_is_explicit=profile_is_explicit,
        )
    )


def _resolve_new_context(context: ResolveLaunchContext) -> int:
    config = context.config
    args = context.args

    try:
        _dispatch_validate_profile_assignment_config(config)
    except profile_assignment.ProfileAssignmentError as exc:
        output.err(str(exc))
        _emit_plan({"action": "error", "error": str(exc), "exit_code": 3})
        return 3
    repo = config.default_repo
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    suffix = secrets.token_hex(2)
    from .creation_identity import new_machine_identity

    try:
        identity = new_machine_identity(config, "tuple-v1")
        assert identity is not None
        worktree_id = prospective_session_worktree_id(identity, timestamp, suffix)
    except (ValueError, RuntimeError) as exc:
        output.err(str(exc))
        _emit_plan({"action": "error", "error": str(exc), "exit_code": 3})
        return 3
    branch = f"worktree/{worktree_id}"
    worktree_path = str(Path(repo.worktree_root) / worktree_id)

    print()
    print(f"🌳 {config.repo_name.replace('-', ' ').title()} -- New Worktree")
    print(f"   Worktree: {worktree_id}")
    print(f"   Path:     {worktree_path}")
    print()

    launch_preflight = _preflight_launch(
        config, args, worktree_path, allocation_source=repo.anchor,
    )
    if launch_preflight.error:
        return _launch_preflight_error(launch_preflight)

    if args.dry_run:
        output.dry_run(f"Would fetch from {repo.remote}")
        output.dry_run(f"Would create worktree at {worktree_path} on branch {branch}")
        output.dry_run("Would write tracking YAML")
        output.dry_run("Would clone permissions")
        output.dry_run("Would add worktree path to trustedFolders")
        launch_cmd = _build_launch_cmd(
            config,
            args,
            worktree_path,
            profile=context.profile,
            preflight=launch_preflight,
        )
        merged_env = _build_env(
            context.profile,
            _repo_session_env(config, worktree_path),
            work_dir=worktree_path,
        )
        output.dry_run(f"Would launch: {' '.join(launch_cmd)}")
        if merged_env:
            env_str = ", ".join(f"{key}={value}" for key, value in merged_env.items())
            output.dry_run(f"Would set env: {env_str}")
        print()
        output.ok("Dry run complete -- no changes made")
        _emit_plan({"action": "none", "exit_code": 0})
        return 0

    from .copilot_launch_prefs import non_json_bridge_interface

    bridge_flag = bool(getattr(args, "bridge", False))
    copilot_args = getattr(args, "copilot_args", None) or []
    bridge_interface = non_json_bridge_interface(config, args, context.profile) if bridge_flag else None
    try:
        result = _create_worktree_core(
            config,
            profile=context.profile,
            profile_is_explicit=context.profile_is_explicit,
            no_mux=getattr(args, "no_mux", False),
            kind="bridge" if bridge_flag else "session",
            interface=bridge_interface,
            parent_session=getattr(args, "parent_session", None),
            caller_worktree=getattr(args, "caller_worktree", None),
            owner_ref=getattr(args, "owner_ref", None),
            launch_preflight=launch_preflight,
            recovery=getattr(args, "recovery", False),
            pending_seed=getattr(args, "seed", None),
            defer_projections=getattr(args, "defer_projections", False),
            identity_mode="tuple-v1",
            copilot_args=copilot_args or None,
        )
    except LaunchSeedStagingFailure as exc:
        output.err(str(exc))
        _emit_plan({"action": "error", **exc.payload(), "exit_code": 3})
        return 3
    except _coordination_failure_type() as exc:
        _emit_coordination_rejection(exc.readiness, json_out=False)
        _emit_plan(
            {
                "action": "error",
                "error": exc.readiness.error,
                "code": exc.readiness.code,
                "exit_code": 3,
            }
        )
        return 3
    except profile_assignment.ProfileAssignmentError as exc:
        output.err(str(exc))
        _emit_plan({"action": "error", "error": str(exc), "exit_code": 3})
        return 3
    except (ValueError, RuntimeError) as exc:
        output.err(str(exc))
        _emit_plan({"action": "error", "error": str(exc), "exit_code": 3})
        return 3
    _emit_plan(
        {
            "action": "exec",
            **cast(dict[str, object], result["launch"]),
        }
    )
    return 0
