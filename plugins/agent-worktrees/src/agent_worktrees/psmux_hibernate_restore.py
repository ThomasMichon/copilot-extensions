"""Fail-closed Windows PSMux post-hibernation same-head restoration.

Detects real Windows sleep/hibernation resume via the kernel's unbiased
``SleepTimeBias`` counter (``NtQuerySystemInformation(3)``, zero subprocesses
and zero elevation), waits past the observed post-resume teardown window, and
durably restores only verified dead same-head worktree sessions whose PSMux
server vanished unexpectedly.

Safety invariants:
- Never takes over or kills a live orphaned CLI head (preserves surviving
  conversations and in-memory scheduled wakes; Bridge keeps reporting
  ``hosting="cli"`` with ``hosting_reason="mux_server_dead"``).
- Never resurrects intentionally stopped (``ended_at`` / ``end_reason`` set),
  never-embodied, paused/held, finalizing/finalized, system, or non-native
  worktrees, or worktrees with pending handoffs or staged seeds.
- Never spawns when PSMux observation, native session liveness, or Bridge lock
  checks are ``unknown``/unavailable (fail closed).
- Uses per-worktree launch fencing and durable atomic receipts keyed by
  ``(worktree_id, head_session_id, resume_epoch)`` so repeated ticks or monitor
  restarts never create duplicate owners or retry uncertain launches.
- Strictly detached mux restoration only -- never opens terminal tabs (#4564).
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Mapping
from contextlib import ExitStack, nullcontext
from dataclasses import asdict, dataclass
import os
from pathlib import Path
import sys
import time
from typing import Any
from uuid import UUID

from agent_remote_driver.mux_creation import is_psmux
from agent_remote_driver.mux_observation import observe_psmux_many
from agent_remote_driver.mux_observation_types import Observation

from . import (
    activity,
    bridge_acquisition_launch,
    config as cfg,
    dead_pane_recovery,
    embody_resume,
    launch_seed_exec,
    launch_seed_state,
    profile_assignment,
    project_context,
    reclaim,
    session_driver,
    session_model_state,
    sessions,
    status_monitor_runtime,
    tracking,
)
from .psmux_restore_store import (
    ReceiptStoreError as ReceiptStoreError,
    RestoreReceiptStore as RestoreReceiptStore,
    clear_explicit_stop as clear_explicit_stop,
    clear_last_live as clear_last_live,
    has_explicit_stop as has_explicit_stop,
    load_last_live as load_last_live,
    receipt_dir as _receipt_dir,
    record_explicit_stop as record_explicit_stop,
    save_last_live as save_last_live,
)
from .session_liveness import session_liveness

CONTRACT = "agent-worktrees.psmux-hibernate-restore.v1"
_RESTORE_ENV = "AGENT_WORKTREES_PSMUX_RESTORE"
_OFF = frozenset({"0", "false", "no", "off"})
_DEFAULT_SETTLE_DELAY_S = 10.0
_MAX_SNAPSHOT_AGE_S = 86400.0


def restore_enabled() -> bool:
    """Automatic post-resume restoration killswitch (mirrors pane_reaper)."""
    return (
        os.environ.get(_RESTORE_ENV, "").strip().lower() not in _OFF
        and not (_receipt_dir() / "DISABLED").exists()
    )


def read_windows_sleep_bias() -> int | None:
    """Read cumulative kernel sleep/hibernation ticks (100ns) via NtQuerySystemInformation(3)."""
    if sys.platform != "win32":
        return None
    import ctypes

    class _SystemTimeOfDayInfo(ctypes.Structure):
        _fields_ = [
            ("BootTime", ctypes.c_int64),
            ("CurrentTime", ctypes.c_int64),
            ("TimeZoneBias", ctypes.c_int64),
            ("TimeZoneId", ctypes.c_uint32),
            ("Reserved", ctypes.c_uint32),
            ("BootTimeBias", ctypes.c_int64),
            ("SleepTimeBias", ctypes.c_int64),
        ]

    try:
        info = _SystemTimeOfDayInfo()
        ret_len = ctypes.c_ulong(0)
        ntdll = getattr(ctypes, "windll").ntdll
        status = int(ntdll.NtQuerySystemInformation(
            3, ctypes.byref(info), ctypes.sizeof(info), ctypes.byref(ret_len),
        ))
        if status != 0:
            return None
        bias = int(info.SleepTimeBias)
        return bias if bias >= 0 else None
    except (AttributeError, OSError, ValueError):
        return None


@dataclass(frozen=True)
class LiveMuxSnapshot:
    """Pre-resume proof that a worktree held a live PSMux session."""

    worktree_id: str
    project: str
    worktree_path: str
    mux_session: str
    session_incarnation: str
    head_session_id: str
    head_revision: int
    creation_nonce: str
    observed_at: float
    yaml_mtime_ns: int = 0
    yaml_size: int = 0


def _canonical_uuid(value: str | None) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        return str(UUID(value)) == value
    except (ValueError, TypeError, AttributeError):
        return False


def _default_observe_mux(mux_session: str, *, timeout: float = 1.5) -> Observation:
    bounded = min(max(float(timeout), 0.05), 5.0)
    return observe_psmux_many([mux_session], timeout=bounded).get(
        mux_session, Observation("unknown", "mux-observation-unavailable"),
    )


def _default_bound_copilots(
    worktree_id: str, worktree_path: str, session_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    from . import psmux_restore_store

    return psmux_restore_store.strict_bound_copilots_for_worktree(
        worktree_id, worktree_path, session_ids=session_ids,
    )


def _default_live_bridge_worktrees() -> set[str]:
    return reclaim.live_bridge_worktrees(strict=True)


def evaluate_worktree_for_restore(
    record: tracking.WorktreeRecord,
    *,
    yaml_path: Path | None = None,
    snapshot: LiveMuxSnapshot | None = None,
    managed_mux_live: bool = False,
    observe_mux: Callable[..., Observation] = _default_observe_mux,
    observe_with_pid: Callable[[str], Observation] | None = None,
    check_liveness: Callable[[str], str] = session_liveness,
    has_conversation: Callable[[str], bool] = sessions.session_has_conversation_data,
    find_bound_copilots: Callable[..., list[dict[str, Any]]] = _default_bound_copilots,
    find_bridge_worktrees: Callable[[], set[str]] = _default_live_bridge_worktrees,
    checkout_blocker: Callable[[str], str | None] = dead_pane_recovery._default_checkout_blocker,
    allow_dead_pane_recovery: bool = False,
    fast_fenced: bool = False,
    preflight_session_dir_mtime_ns: int | None = None,
    preflight_bridge_revision: int | None = None,
    preflight_state: dict[str, Any] | None = None,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Fail-closed eligibility decision for restoring one worktree's PSMux session."""
    mux_session = sessions.mux_session_name(record.worktree_id)
    base: dict[str, Any] = {
        "contract": CONTRACT,
        "worktree_id": record.worktree_id,
        "mux_session": mux_session,
        "eligible": False,
        "head_session_id": record.resolved_head_session,
    }
    if record.status != "active" or record.completed_at:
        return {**base, "reason": "terminal_worktree"}
    if record.kind in tracking.MANAGED_KINDS:
        return {**base, "reason": "managed_kind_excluded"}
    if record.paused:
        return {**base, "reason": "paused_hold"}
    if record.pending_handoffs:
        return {**base, "reason": "pending_handoff"}
    if record.pending_seed:
        return {**base, "reason": "pending_seed"}
    seed_yaml = yaml_path if yaml_path is not None else record.yaml_path
    try:
        if launch_seed_state.peek(seed_yaml, read_only=True) is not None:
            return {**base, "reason": "pending_seed"}
    except (OSError, ValueError):
        return {**base, "reason": "pending_seed_unverified"}
    if (
        record.execution_leg_opaque
        or record.session_backend_opaque
        or tracking.derive_execution_leg(record) is not None
    ):
        return {**base, "reason": "non_native_execution"}
    if not record.worktree_path or not Path(record.worktree_path).is_dir():
        return {**base, "reason": "missing_worktree_path"}
    head_id = record.resolved_head_session
    if not _canonical_uuid(head_id):
        return {**base, "reason": "no_canonical_native_head"}
    assert head_id is not None
    if snapshot is not None:
        if snapshot.creation_nonce and record.creation_nonce != snapshot.creation_nonce:
            return {**base, "reason": "worktree_incarnation_changed"}
        if snapshot.head_session_id != head_id or snapshot.head_revision != record.head_revision:
            return {**base, "reason": "head_changed"}
    if has_explicit_stop(record.worktree_id, project=record.repo) or (snapshot is None and record.mux_live is False):
        return {**base, "reason": "explicitly_stopped_mux"}
    if not (snapshot is not None or record.mux_live is True or managed_mux_live):
        return {**base, "reason": "no_prior_live_mux_proof"}
    entry = record.session_entry(head_id)
    if entry is None or entry.state != "active" or entry.ended_at is not None:
        return {**base, "reason": "inactive_or_ended_head"}
    latest = max(entry.activations, key=lambda item: item.ordinal, default=None)
    if latest is not None and (latest.ended_at is not None or latest.end_reason is not None):
        return {**base, "reason": "ended_native_activation"}
    if not has_conversation(head_id):
        return {**base, "reason": "missing_native_conversation"}
    try:
        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem <= 0: return {**base, "reason": "mux_observation_unverified"}
            mux_obs = observe_psmux_many([mux_session], timeout=min(rem, 1.5)).get(mux_session, Observation("unknown", "mux-observation-unavailable")) if observe_mux is _default_observe_mux else observe_mux(mux_session)
        else:
            mux_obs = observe_mux(mux_session)
    except Exception:
        return {**base, "reason": "mux_observation_unverified"}
    retire_active, _retire_gen, retire_u_inc, retire_u_panes = dead_pane_recovery.retirement_state(seed_yaml)
    if retire_active: return {**base, "reason": "dead_pane_retirement_in_progress"}
    if retire_u_inc and mux_obs.status == "present" and mux_obs.incarnation == retire_u_inc and (not retire_u_panes or bool({p.pane_id for p in mux_obs.panes} & set(retire_u_panes))):
        return {**base, "reason": "dead_pane_retirement_uncertain"}
    dead_mux_info: dict[str, Any] = {}
    if mux_obs.status == "present":
        present_reason, dead_mux_info = dead_pane_recovery.evaluate_restore_present_mux(
            record, mux_obs, snapshot=snapshot, checkout_blocker=checkout_blocker,
            observe_with_pid=observe_with_pid, allow_dead_pane_recovery=allow_dead_pane_recovery,
            fast_fenced=fast_fenced, preflight_state=preflight_state, deadline=deadline,
        )
        if present_reason is not None: return {**base, "reason": present_reason}
    elif mux_obs.status != "absent": return {**base, "reason": "mux_observation_unverified"}
    liveness = check_liveness(head_id)
    if liveness == "live": return {**base, "reason": "live_orphaned_cli_head"}
    if liveness != "dead": return {**base, "reason": "head_liveness_unverified"}
    if fast_fenced and mux_obs.status == "present" and find_bound_copilots is _default_bound_copilots and find_bridge_worktrees is _default_live_bridge_worktrees:
        scoped_reason = dead_pane_recovery.check_target_session_owners(
            record, head_id, check_liveness=check_liveness,
            preflight_session_dir_mtime_ns=preflight_session_dir_mtime_ns, preflight_bridge_revision=preflight_bridge_revision,
        )
        if scoped_reason is not None:
            reason_map = {"active-copilot-owner": "active_owner_present", "active-bridge-owner": "active_bridge_owner_present", "process-owner-unverified": "process_owner_unverified", "bridge-owner-unverified": "bridge_owner_unverified", "owner-evidence-stale-retry-preflight": "owner_evidence_stale_retry_preflight"}
            return {**base, "reason": reason_map.get(scoped_reason, "process_owner_unverified")}
        return {**base, "eligible": True, "reason": "qualified_for_same_head_restore", "head_session_id": head_id, **dead_mux_info}
    registered_sids = [item.session_id for item in (record.sessions or ()) if item.session_id]
    try:
        bound = (
            _default_bound_copilots(record.worktree_id, record.worktree_path, session_ids=registered_sids or None)
            if find_bound_copilots is _default_bound_copilots
            else find_bound_copilots(record.worktree_id, record.worktree_path)
        )
    except Exception:
        return {**base, "reason": "process_owner_unverified"}
    if bound:
        return {**base, "reason": "active_owner_present"}
    try:
        bridge_live = find_bridge_worktrees()
    except Exception:
        return {**base, "reason": "bridge_owner_unverified"}
    if record.worktree_id in bridge_live:
        return {**base, "reason": "active_bridge_owner_present"}
    return {**base, "eligible": True, "reason": "qualified_for_same_head_restore", "head_session_id": head_id, **dead_mux_info}


def _prepare_same_head_restore(
    config: cfg.Config,
    record: tracking.WorktreeRecord,
    head_session_id: str,
    *,
    materialize: bool = True,
) -> tuple[tuple[list[str], dict[str, str]] | None, str | None]:
    """Run read-only launch preflight + arg validation, materializing deferred scripts only on real restore."""
    from . import handoff_cli as cli

    args = argparse.Namespace(
        worktree_id=record.worktree_id, recovery=False, driver=None, profile=None,
        copilot_args=None, copilot_process_launcher=None, bridge_scope_id=None,
    )
    preflight = cli._preflight_launch(config, args, record.worktree_path)
    if preflight.error:
        return None, preflight.error
    persisted_model = session_model_state.record_selection(record, head_session_id)
    selection = profile_assignment.replay(
        profile_assignment.assignment_for_session(record, head_session_id),
        getattr(config, "copilot_profiles", []),
        fallback_profile=None,
    )
    command = embody_resume.with_resume(cli._build_launch_cmd(
        config, args, record.worktree_path, profile=selection.profile,
        preflight=preflight, resume_session=head_session_id,
        **({"session_model": persisted_model} if persisted_model is not None else {}),
    ), head_session_id)
    if arg_err := dead_pane_recovery.check_prepared_native_arguments(command, expected_head=head_session_id):
        return None, arg_err
    env = cli._apply_assignment_env(
        cli._build_env(
            selection.profile, cli._repo_session_env(config, record.worktree_path),
            work_dir=record.worktree_path,
        ),
        selection,
    )
    session_driver.apply_saved(env, record)
    yaml_path = cfg.tracking_dir(record.repo) / f"{record.worktree_id}.yaml"
    if not materialize:
        if not dead_pane_recovery.supports_automatic_restore(command, yaml_path, environment=env, mux=True):
            return None, "automatic_restore_native_setup_unsupported"
        return None, None
    admitted_command = launch_seed_exec.deferred_command(
        command, yaml_path, admission_only=True, native_resume_session=head_session_id,
        automatic_restore=True, environment=env, mux=True,
    )
    return (admitted_command, env), None


def _launch_same_head_restore(
    config: cfg.Config,
    record: tracking.WorktreeRecord,
    head_session_id: str,
) -> dict[str, Any]:
    prepared, error = _prepare_same_head_restore(config, record, head_session_id)
    if error is not None or prepared is None:
        return {"ok": False, "created": False, "error": error or "launch_preflight_failed"}
    admitted_command, env = prepared
    return sessions.mux_new_session(
        record.worktree_id, record.worktree_path, admitted_command, env,
    )


def _default_mux_binding(head_session_id: str, mux_session: str) -> dict[str, Any] | None:
    return sessions.mux_binding_for_session(
        head_session_id, expected_session_name=mux_session,
    )


def _confirm_native_head_started(
    mux_session: str,
    head_session_id: str,
    *,
    observe_mux: Callable[[str], Observation],
    check_liveness: Callable[[str], str],
    check_mux_binding: Callable[[str, str], dict[str, Any] | None] = _default_mux_binding,
    timeout_s: float = 5.0,
    poll_s: float = 0.25,
) -> tuple[bool, str]:
    """Wait briefly for ``head_session_id`` to be live AND hosted in a live target pane."""
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    saw_unhosted_live = False
    while True:
        obs: Observation | None = None
        try:
            obs = observe_mux(mux_session)
            if obs.status == "absent":
                return False, "pane_exited_before_native_start"
            if obs.status == "present" and obs.panes and all(pane.dead for pane in obs.panes):
                return False, "pane_failed_before_native_start"
        except Exception:
            obs = None
        if (
            obs is not None
            and obs.status == "present"
            and check_liveness(head_session_id) == "live"
        ):
            live_pane_ids = {pane.pane_id for pane in obs.panes if not pane.dead}
            try:
                binding = check_mux_binding(head_session_id, mux_session)
            except Exception:
                binding = None
            if (
                isinstance(binding, dict)
                and binding.get("session_name") == mux_session
                and isinstance(binding.get("pane_id"), str)
                and binding["pane_id"] in live_pane_ids
            ):
                return True, "restored"
            saw_unhosted_live = True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return (
                False,
                "native_head_not_hosted_in_target_pane"
                if saw_unhosted_live
                else "native_launch_unconfirmed",
            )
        time.sleep(min(poll_s, remaining))


def _load_durable_snapshot(worktree_id: str, *, project: str | None) -> LiveMuxSnapshot | None:
    raw = load_last_live(worktree_id, project=project)
    if raw is None:
        return None
    try:
        return LiveMuxSnapshot(
            worktree_id=str(raw["worktree_id"]), project=str(raw["project"]),
            worktree_path=str(raw["worktree_path"]), mux_session=str(raw["mux_session"]),
            session_incarnation=str(raw.get("session_incarnation") or ""),
            head_session_id=str(raw["head_session_id"]), head_revision=int(raw["head_revision"]),
            creation_nonce=str(raw.get("creation_nonce") or ""),
            observed_at=float(raw.get("observed_at") or 0.0),
            yaml_mtime_ns=int(raw.get("yaml_mtime_ns") or 0), yaml_size=int(raw.get("yaml_size") or 0),
        )
    except (KeyError, TypeError, ValueError):
        return None


def restore_worktree_mux(
    worktree_id: str,
    *,
    resume_epoch: int,
    project: str | None = None,
    dry_run: bool = False,
    snapshot: LiveMuxSnapshot | None = None,
    managed_mux_live: bool = False,
    receipts: RestoreReceiptStore | None = None,
    observe_mux: Callable[..., Observation] = _default_observe_mux,
    observe_with_pid: Callable[[str], Observation] | None = None,
    check_liveness: Callable[[str], str] = session_liveness,
    has_conversation: Callable[[str], bool] = sessions.session_has_conversation_data,
    find_bound_copilots: Callable[..., list[dict[str, Any]]] = _default_bound_copilots,
    find_bridge_worktrees: Callable[[], set[str]] = _default_live_bridge_worktrees,
    checkout_blocker: Callable[[str], str | None] = dead_pane_recovery._default_checkout_blocker,
    kill_dead_pane: Callable[..., bool] | None = None,
    allow_dead_pane_recovery: bool = False,
    launcher: Callable[[cfg.Config, tracking.WorktreeRecord, str], dict[str, Any]] = _launch_same_head_restore,
    confirm_native_start: Callable[[str, str], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    """Evaluate and (unless dry_run) durably restore one worktree's lost PSMux session."""
    store = receipts if receipts is not None else RestoreReceiptStore()
    effective_project = project or (snapshot.project if snapshot is not None and snapshot.project else None)
    scope = project_context.project_scope(effective_project) if effective_project else nullcontext()
    with scope:
        yaml_path = cfg.tracking_dir(effective_project) / f"{worktree_id}.yaml"
        if not yaml_path.is_file():
            return {
                "contract": CONTRACT, "ok": False, "restored": False, "dry_run": dry_run,
                "worktree_id": worktree_id, "reason": "missing_worktree_record",
            }
        for _attempt in range(2):
            try:
                record = tracking.load_record(yaml_path)
            except FileNotFoundError:
                return {"contract": CONTRACT, "ok": False, "restored": False, "dry_run": dry_run, "worktree_id": worktree_id, "reason": "missing_worktree_record"}
            effective_snapshot = snapshot if snapshot is not None else _load_durable_snapshot(worktree_id, project=effective_project or record.repo)
            preflight_mtime = dead_pane_recovery.snapshot_session_state_mtime_ns()
            preflight_bridge_rev = dead_pane_recovery.snapshot_worktree_bridge_revision(record.worktree_id)
            preflight_state: dict[str, Any] = {}
            decision = evaluate_worktree_for_restore(
                record, yaml_path=yaml_path, snapshot=effective_snapshot,
                managed_mux_live=managed_mux_live, observe_mux=observe_mux,
                observe_with_pid=observe_with_pid, check_liveness=check_liveness,
                has_conversation=has_conversation, find_bound_copilots=find_bound_copilots,
                find_bridge_worktrees=find_bridge_worktrees, checkout_blocker=checkout_blocker,
                allow_dead_pane_recovery=allow_dead_pane_recovery, preflight_state=preflight_state,
            )
            preflight_at = time.monotonic()
            head_id = decision.get("head_session_id")
            if not decision["eligible"] or not isinstance(head_id, str):
                return {**decision, "ok": False, "restored": False, "dry_run": dry_run, "resume_epoch": resume_epoch}
            try:
                prior = store.get(worktree_id, head_id, resume_epoch)
            except ReceiptStoreError:
                return {**decision, "ok": False, "restored": False, "dry_run": dry_run, "resume_epoch": resume_epoch, "reason": "receipt_store_unavailable"}
            prior_reclaimable = (
                not dry_run and prior is not None and prior.get("state") == "uncertain"
                and (prior.get("detail") == "pre-retire-reserved" or (prior.get("detail") in {"retire-dispatched", "retire-uncertain"} and not decision.get("dead_mux_panes")))
            )
            if prior is not None and not prior_reclaimable:
                return dead_pane_recovery.already_attempted_result(decision, prior.get("state"), dry_run=dry_run, resume_epoch=resume_epoch)
            use_default_launcher = launcher is _launch_same_head_restore
            config: cfg.Config | None = None
            prepared: tuple[list[str], dict[str, str]] | None = None
            if use_default_launcher and (not dry_run or decision.get("dead_mux_panes")):
                config = cfg.load_config(project=effective_project) if effective_project else cfg.load_config()
                try: prepared, prep_err = _prepare_same_head_restore(config, record, head_id, materialize=not dry_run)
                except Exception as exc: return {**decision, "ok": False, "restored": False, "dry_run": dry_run, "resume_epoch": resume_epoch, "reason": f"launch_preflight_failed:{exc}"}
                if prep_err is not None or (not dry_run and prepared is None):
                    return {**decision, "ok": False, "restored": False, "dry_run": dry_run, "resume_epoch": resume_epoch, "reason": prep_err or "launch_preflight_failed"}
            if dry_run: return {**decision, "ok": True, "restored": False, "dry_run": True, "resume_epoch": resume_epoch}
            if config is None: config = cfg.load_config(project=effective_project) if effective_project else cfg.load_config()
            repo = tracking._repo_for_record(config, record)
            if repo is None: return {**decision, "ok": False, "restored": False, "dry_run": False, "resume_epoch": resume_epoch, "reason": "missing_repository_config"}
            try:
                deadline_box: list[float | None] = [None]
                with bridge_acquisition_launch.launch_fence(repo, yaml_path, include_launch_admission=False), ExitStack() as hold_stack:
                    fresh, recheck, prepared_out, early = dead_pane_recovery.prepare_restore_under_admission(
                        worktree_id, yaml_path, head_id, resume_epoch,
                        store=store, receipt_error_cls=ReceiptStoreError,
                        evaluate=lambda rec: evaluate_worktree_for_restore(
                            rec, yaml_path=yaml_path, snapshot=effective_snapshot,
                            managed_mux_live=managed_mux_live, observe_mux=observe_mux,
                            observe_with_pid=observe_with_pid, check_liveness=check_liveness,
                            has_conversation=has_conversation, find_bound_copilots=find_bound_copilots,
                            find_bridge_worktrees=find_bridge_worktrees, checkout_blocker=checkout_blocker,
                            allow_dead_pane_recovery=allow_dead_pane_recovery, fast_fenced=True,
                            preflight_session_dir_mtime_ns=preflight_mtime, preflight_bridge_revision=preflight_bridge_rev,
                            preflight_state=preflight_state, deadline=deadline_box[0],
                        ),
                        observe_mux=observe_mux, kill_pane=kill_dead_pane,
                        expected_record=record if use_default_launcher else None,
                        expected_dead_incarnation=decision.get("dead_mux_incarnation"),
                        expected_dead_panes=decision.get("dead_mux_panes"),
                        preflight_monotonic=preflight_at, prepared=prepared, deadline_box=deadline_box,
                        hold_stack=hold_stack, hold_launch_admission=use_default_launcher,
                    )
                    if early is not None and early.get("reason") == "owner_evidence_stale_retry_preflight" and _attempt == 0:
                        continue
                    if early is not None or fresh is None:
                        return {"contract": CONTRACT, **(early or {**recheck, "ok": False, "restored": False, "dry_run": False, "resume_epoch": resume_epoch})}
                    try:
                        if use_default_launcher and prepared_out is not None:
                            admitted_command, env = prepared_out
                            launch_result = sessions.mux_new_session(fresh.worktree_id, fresh.worktree_path, admitted_command, env)
                        else:
                            launch_result = launcher(config, fresh, head_id)
                    except Exception as exc:
                        return {**recheck, "ok": False, "restored": False, "dry_run": False, "resume_epoch": resume_epoch, "reason": f"launch_uncertain:{exc}"}
                break
            except TimeoutError:
                return {**decision, "ok": False, "restored": False, "dry_run": False, "resume_epoch": resume_epoch, "reason": "lifecycle_fence_timeout"}
            except ValueError as exc:
                return {**decision, "ok": False, "restored": False, "dry_run": False, "resume_epoch": resume_epoch, "reason": f"lifecycle_fence_refused:{exc}"}
        # Release parent launch_fence BEFORE confirming native startup so the
        # deferred setup/admission child inside the new pane can acquire
        # launch_admission.guard() without colliding with this caller.
        assert isinstance(head_id, str)
        if launch_result.get("ok") is True and launch_result.get("created") is not False:
            if confirm_native_start is not None:
                confirmed, confirm_reason = confirm_native_start(recheck["mux_session"], head_id)
            else:
                confirmed, confirm_reason = _confirm_native_head_started(
                    recheck["mux_session"],
                    head_id,
                    observe_mux=observe_mux,
                    check_liveness=check_liveness,
                )
            if not confirmed:
                return {
                    **recheck, "ok": False, "restored": False, "pane_created": True,
                    "dry_run": False, "resume_epoch": resume_epoch,
                    "reason": confirm_reason, "launch": launch_result,
                }
            try:
                store.mark_restored(
                    worktree_id, head_id, resume_epoch,
                    detail=str(launch_result.get("session") or ""),
                )
            except ReceiptStoreError:
                pass
            try:
                activity.log_event(
                    "psmux_hibernate_restored",
                    worktree_id=worktree_id,
                    session_id=head_id,
                    mux_session=recheck["mux_session"],
                    resume_epoch=resume_epoch,
                )
            except Exception:
                pass
            return {
                **recheck, "ok": True, "restored": True, "dry_run": False,
                "resume_epoch": resume_epoch, "reason": "restored",
                "launch": launch_result,
            }
        return {
            **recheck, "ok": False, "restored": False, "dry_run": False,
            "resume_epoch": resume_epoch,
            "reason": str(launch_result.get("error") or "launch_unconfirmed"),
            "launch": launch_result,
        }


def _managed_mux_entries(managed_mux_cache: Any) -> list[Mapping[str, Any]]:
    if managed_mux_cache is None:
        return []
    snapshot = getattr(managed_mux_cache, "snapshot", None)
    if callable(snapshot):
        items = snapshot()
    else:
        reader = getattr(managed_mux_cache, "entries", None)
        items = reader() if callable(reader) else managed_mux_cache
    values: Iterable[Any]
    if isinstance(items, Mapping):
        values = items.values()
    elif isinstance(items, (list, tuple, set)):
        values = items
    else:
        return []
    return [entry for entry in values if isinstance(entry, Mapping)]


def _managed_mux_live_for(
    managed_mux_cache: Any, worktree_id: str,
) -> bool:
    return any(
        entry.get("worktree_id") == worktree_id and entry.get("live") is True
        for entry in _managed_mux_entries(managed_mux_cache)
    )


@dataclass(frozen=True)
class DueRestoreCandidate:
    """Snapshot popped under state_lock and executed outside it."""

    snapshot: LiveMuxSnapshot
    resume_epoch: int
    managed_mux_live: bool


class ResidentPsmuxResumeRestorer:
    """Resident monitor hook: restores dead same-head PSMux sessions after Windows resume."""

    def __init__(
        self,
        *,
        sleep_bias_reader: Callable[[], int | None] = read_windows_sleep_bias,
        clock: Callable[[], float] = time.monotonic,
        settle_delay_s: float = _DEFAULT_SETTLE_DELAY_S,
        receipts: RestoreReceiptStore | None = None,
        restore_fn: Callable[..., dict[str, Any]] = restore_worktree_mux,
    ) -> None:
        self._sleep_bias_reader = sleep_bias_reader
        self._clock = clock
        self._settle_delay_s = max(0.0, float(settle_delay_s))
        self._receipts = receipts if receipts is not None else RestoreReceiptStore()
        self._restore_fn = restore_fn
        self._last_sleep_bias: int | None = None
        self._tracked_live: dict[str, LiveMuxSnapshot] = {}
        self._pending_epoch: int | None = None
        self._pending_settle_until: float = 0.0
        self._pending_queue: list[LiveMuxSnapshot] = []
        self._post_resume_unresolved: set[str] = set()
        self._busy_retries: dict[tuple[str, int], int] = {}
        self._retry_not_before: dict[str, float] = {}

    def observe_live_mux(
        self,
        live_sessions: Iterable[str],
        *,
        managed_mux_cache: Any = None,
        session_projects: Mapping[str, str] | None = None,
        session_paths: Mapping[str, str] | None = None,
        project_resolver: Callable[[str], str | None] | None = None,
    ) -> None:
        """Record verified live Windows PSMux ``wt-*`` sessions from native sweep data.

        Resolves unmanaged sessions from cached session-to-path metadata and the
        monitor's path-keyed ``session_projects`` / ``project_resolver``, and
        invalidates cached snapshots whenever the tracking YAML stat signature
        changes (for example after a same-incarnation handoff).
        """
        if not restore_enabled():
            return
        now = self._clock()
        wt_live = {name for name in live_sessions if isinstance(name, str) and name.startswith("wt-")}
        bias = self._sleep_bias_reader()
        normal_pre_resume = (
            self._pending_epoch is None
            and bias is not None
            and self._last_sleep_bias is not None
            and bias == self._last_sleep_bias
        )
        if normal_pre_resume:
            # Prune sessions that disappeared on a confirmed non-resume sweep so
            # intentionally stopped worktrees cannot be queued on a later wake.
            # Preserve durable last-live evidence for unresolved post-resume
            # losses and whenever the sleep counter read is temporarily unavailable.
            for wt_key in [
                key for key, snap in self._tracked_live.items()
                if snap.mux_session not in wt_live
            ]:
                pruned = self._tracked_live.pop(wt_key, None)
                if pruned is not None and wt_key not in self._post_resume_unresolved:
                    clear_last_live(pruned.worktree_id, project=pruned.project)
        if not wt_live:
            return
        by_mux: dict[str, Mapping[str, Any]] = {}
        for entry in _managed_mux_entries(managed_mux_cache):
            mux_name = entry.get("mux_session")
            if isinstance(mux_name, str) and mux_name in wt_live and entry.get("live") is True:
                by_mux[mux_name] = entry

        unmanaged_paths: Mapping[str, str] | None = session_paths
        if unmanaged_paths is None and any(name not in by_mux for name in wt_live):
            try:
                from . import __main__ as core

                unmanaged_paths = core._read_monitor_registry(
                    status_monitor_runtime._monitor_registry_dir(),
                )
            except Exception:
                unmanaged_paths = {}

        for mux_session in sorted(wt_live):
            matched: Mapping[str, Any] | None = by_mux.get(mux_session)
            project = ""
            wt_id = ""
            incarnation = ""
            if matched is not None:
                project = str(matched.get("project") or "")
                wt_id = str(matched.get("worktree_id") or "")
                incarnation = str(matched.get("session_incarnation") or "")
            if not project:
                path_hint = ""
                if unmanaged_paths:
                    path_hint = str(unmanaged_paths.get(mux_session) or "")
                if path_hint:
                    if project_resolver is not None:
                        project = str(project_resolver(path_hint) or "")
                    if not project and session_projects:
                        norm_path = sessions._normalize_path(path_hint)
                        project = str(
                            session_projects.get(norm_path)
                            or session_projects.get(os.path.normcase(os.path.abspath(path_hint)))
                            or session_projects.get(path_hint)
                            or ""
                        )
            if not project:
                continue
            try:
                tracking_root = cfg.tracking_dir(project)
                resolved_wt = wt_id or sessions.worktree_id_from_mux_session(mux_session)
                yaml_path = tracking_root / f"{resolved_wt}.yaml"
                if not yaml_path.is_file():
                    stems = [item.stem for item in tracking_root.glob("*.yaml")]
                    resolved_wt = sessions.worktree_id_from_mux_session(mux_session, stems)
                    yaml_path = tracking_root / f"{resolved_wt}.yaml"
                    if not yaml_path.is_file():
                        continue
                yaml_stat = yaml_path.stat()
                mtime_ns = int(yaml_stat.st_mtime_ns)
                size = int(yaml_stat.st_size)
                existing = self._tracked_live.get(resolved_wt)
                if (
                    existing is not None
                    and existing.project == project
                    and existing.mux_session == mux_session
                    and (not incarnation or existing.session_incarnation == incarnation)
                    and existing.yaml_mtime_ns == mtime_ns
                    and existing.yaml_size == size
                ):
                    self._tracked_live[resolved_wt] = LiveMuxSnapshot(
                        worktree_id=existing.worktree_id,
                        project=existing.project,
                        worktree_path=existing.worktree_path,
                        mux_session=existing.mux_session,
                        session_incarnation=incarnation or existing.session_incarnation,
                        head_session_id=existing.head_session_id,
                        head_revision=existing.head_revision,
                        creation_nonce=existing.creation_nonce,
                        observed_at=now,
                        yaml_mtime_ns=mtime_ns,
                        yaml_size=size,
                    )
                    continue
                record = tracking.load_record(yaml_path)
                head_id = record.resolved_head_session
                if record.status != "active" or not _canonical_uuid(head_id):
                    self._tracked_live.pop(resolved_wt, None)
                    continue
                assert head_id is not None
                snap = LiveMuxSnapshot(
                    worktree_id=resolved_wt,
                    project=project,
                    worktree_path=record.worktree_path,
                    mux_session=mux_session,
                    session_incarnation=incarnation,
                    head_session_id=head_id,
                    head_revision=record.head_revision,
                    creation_nonce=record.creation_nonce,
                    observed_at=now,
                    yaml_mtime_ns=mtime_ns,
                    yaml_size=size,
                )
                self._tracked_live[resolved_wt] = snap
                self._post_resume_unresolved.discard(resolved_wt)
                key_fields = ("worktree_id", "project", "worktree_path", "mux_session", "session_incarnation", "head_session_id", "head_revision", "creation_nonce")
                if existing is None or any(getattr(existing, f) != getattr(snap, f) for f in key_fields):
                    save_last_live(asdict(snap))
            except Exception:
                continue

    def take_due_candidate(
        self, mux_bin: str | None, *, managed_mux_cache: Any = None,
    ) -> DueRestoreCandidate | None:
        """Non-blocking check under state_lock; pops at most one due candidate."""
        if not mux_bin or not is_psmux(mux_bin) or not restore_enabled():
            return None
        now = self._clock()
        bias = self._sleep_bias_reader()
        if bias is not None:
            if self._last_sleep_bias is None:
                self._last_sleep_bias = bias
            elif bias > self._last_sleep_bias:
                sleep_delta_s = max(0.0, (bias - self._last_sleep_bias) / 10_000_000.0)
                self._last_sleep_bias = bias
                self._pending_epoch = bias
                self._pending_settle_until = now + self._settle_delay_s
                self._busy_retries.clear()
                self._retry_not_before.clear()
                self._pending_queue = [
                    snap for snap in self._tracked_live.values()
                    if max(0.0, (now - snap.observed_at) - sleep_delta_s) <= _MAX_SNAPSHOT_AGE_S
                ]
                self._post_resume_unresolved.update(
                    snap.worktree_id for snap in self._pending_queue
                )
        if self._pending_epoch is None or not self._pending_queue:
            self._pending_epoch = None
            return None
        if now < self._pending_settle_until:
            return None
        ready_idx = next(
            (i for i, snap in enumerate(self._pending_queue) if now >= self._retry_not_before.get(snap.worktree_id, 0.0)),
            None,
        )
        if ready_idx is None:
            return None
        snapshot = self._pending_queue.pop(ready_idx)
        self._retry_not_before.pop(snapshot.worktree_id, None)
        epoch = self._pending_epoch
        if not self._pending_queue:
            self._pending_epoch = None
        return DueRestoreCandidate(
            snapshot=snapshot,
            resume_epoch=epoch,
            managed_mux_live=_managed_mux_live_for(managed_mux_cache, snapshot.worktree_id),
        )

    @property
    def has_demand(self) -> bool:
        """True while a post-resume recovery queue is settling or pending."""
        return bool(self._pending_epoch is not None and self._pending_queue)

    def requeue_candidate(self, due: DueRestoreCandidate, *, delay_s: float = 0.0) -> None:
        """Return a deferred/busy candidate with per-candidate backoff so ready peers proceed."""
        if not any(item.worktree_id == due.snapshot.worktree_id for item in self._pending_queue):
            self._pending_queue.append(due.snapshot) if delay_s > 0 else self._pending_queue.insert(0, due.snapshot)
        if self._pending_epoch is None or self._pending_epoch < due.resume_epoch:
            self._pending_epoch = due.resume_epoch
        if delay_s > 0:
            self._retry_not_before[due.snapshot.worktree_id] = self._clock() + delay_s
        else:
            self._retry_not_before.pop(due.snapshot.worktree_id, None)
            self._pending_settle_until = 0.0

    def execute_candidate(self, due: DueRestoreCandidate) -> dict[str, Any] | None:
        """Run probes, fencing, and launch OUTSIDE state_lock with explicit project context."""
        try:
            outcome = self._restore_fn(
                due.snapshot.worktree_id,
                resume_epoch=due.resume_epoch,
                project=due.snapshot.project,
                dry_run=False,
                snapshot=due.snapshot,
                managed_mux_live=due.managed_mux_live,
                receipts=self._receipts,
                allow_dead_pane_recovery=False,
            )
            key = (due.snapshot.worktree_id, due.resume_epoch)
            if isinstance(outcome, dict) and outcome.get("reason") == "launch_admission_busy":
                attempts = self._busy_retries.get(key, 0) + 1
                self._busy_retries[key] = attempts
                if attempts <= 3:
                    self.requeue_candidate(due, delay_s=2.0)
                else:
                    self._busy_retries.pop(key, None)
                    self._retry_not_before.pop(due.snapshot.worktree_id, None)
            else:
                self._busy_retries.pop(key, None)
                self._retry_not_before.pop(due.snapshot.worktree_id, None)
                if isinstance(outcome, dict) and outcome.get("restored") is True:
                    self._post_resume_unresolved.discard(due.snapshot.worktree_id)
            return outcome
        except Exception:
            return None

    def step(
        self, mux_bin: str | None, *, managed_mux_cache: Any = None,
    ) -> dict[str, Any] | None:
        """Convenience wrapper for direct/test invocation (take + execute)."""
        due = self.take_due_candidate(mux_bin, managed_mux_cache=managed_mux_cache)
        if due is None:
            return None
        return self.execute_candidate(due)


def create_monitor_restorer(mux: str | None) -> ResidentPsmuxResumeRestorer | None:
    """Create a resident restorer only on Windows PSMux hosts."""
    if sys.platform == "win32" and mux == "psmux":
        return ResidentPsmuxResumeRestorer()
    return None


def monitor_catalog_observer(
    base_observer: Callable[[set[str]], object],
    resume_restorer: ResidentPsmuxResumeRestorer | None,
    *,
    managed_mux_cache: Any,
    session_projects: Mapping[str, str],
    project_resolver: Callable[[str], str | None] | None = None,
) -> Callable[[set[str]], None]:
    """Compose native mux catalog observation with zero overhead off Windows/PSMux."""
    if resume_restorer is None:
        def _base_only(names: set[str]) -> None:
            base_observer(names)

        return _base_only

    def _observe(names: set[str]) -> None:
        base_observer(names)
        resume_restorer.observe_live_mux(
            names,
            managed_mux_cache=managed_mux_cache,
            session_projects=session_projects,
            project_resolver=project_resolver,
        )

    return _observe


def run_resident_reconcile_steps(
    *,
    reconciler: Any,
    pane_reconciler: Any,
    resume_restorer: ResidentPsmuxResumeRestorer | None,
    mux_bin: str | None,
    governance: Any,
    managed_mux_cache: Any,
    deferred_exc: type[BaseException],
) -> DueRestoreCandidate | None:
    """Run in-lock session/pane steps and pop at most one due restore candidate."""
    from . import loop_governance

    steps: tuple[tuple[str, Callable[[], object]], ...] = (
        ("pre-mutation:reconcile-sessions", lambda: reconciler.step()),
        ("pre-mutation:reap-panes", lambda: pane_reconciler.step(mux_bin)),
    )
    for checkpoint, action in steps:
        try:
            loop_governance.recheck_status_monitor(governance, checkpoint)
            action()
        except deferred_exc:
            raise
        except Exception:
            pass
    if resume_restorer is None:
        return None
    try:
        return resume_restorer.take_due_candidate(mux_bin, managed_mux_cache=managed_mux_cache)
    except Exception:
        return None


def run_due_restore_step(
    *,
    resume_restorer: ResidentPsmuxResumeRestorer,
    due: DueRestoreCandidate,
    governance: Any,
    deferred_exc: type[BaseException],
) -> dict[str, Any] | None:
    """Execute a due restore candidate outside state_lock under loop governance."""
    from . import loop_governance

    try:
        loop_governance.recheck_status_monitor(governance, "pre-mutation:restore-psmux")
        return resume_restorer.execute_candidate(due)
    except deferred_exc:
        resume_restorer.requeue_candidate(due)
        raise
    except Exception:
        return None
