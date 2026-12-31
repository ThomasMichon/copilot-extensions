"""Fail-closed Windows PSMux dead-pane occupancy inspection and same-head recovery.

When a Windows PSMux session (``wt-<worktree-id>``) remains present under
``remain-on-exit failed`` with only positively dead pane(s) and no live CLI,
Bridge, checkout-process, or attached-client incumbent, ordinary ``embody``
presence checks would otherwise treat the name as a live incumbent and report
``reuse`` without starting a process.

Safety invariants:
- Never disturbs any live pane, attached client, live native CLI, bound Copilot,
  live Bridge owner, or surviving non-Copilot process using the checkout.
- Fails closed on any unknown, unavailable, malformed, or empty pane observation.
- Fails closed on any unresolved launch seed (unclaimed or ``handoff_id`` set,
  never inferring terminal disposition from file age/mtime); only absent seed
  state or an explicit qualified terminal disposition (``finished: true`` or
  superseded ``pending_seed_revision > seed.revision``) passes.
- Targets only exact ``<session_name>:<pane_id>`` pairs after re-verifying server
  incarnation, pane set, deadness, and zero clients immediately before each kill,
  and confirms ``obs.status == "absent"`` before admitting a replacement spawn.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import platform
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from agent_procutil import no_window_kwargs
from agent_remote_driver.mux_observation import observe_psmux
from agent_remote_driver.mux_observation_types import Observation, Pane

from . import launch_seed_state, locks, procs, reap_audit, reclaim, sessions, tracking
from .session_liveness import session_liveness

OccupancyStatus = Literal["absent", "live", "all-dead", "unknown", "not-applicable"]
_INCARNATION_RE = re.compile(r"^\$[0-9]{1,20}:[0-9]{1,20}$")
_PANE_ID_RE = re.compile(r"^%[0-9]{1,20}$")


def _has_mux_session_is_patched() -> bool:
    fn = sessions.has_mux_session
    return (
        getattr(fn, "__module__", None) != sessions.__name__
        or getattr(fn, "__name__", None) != "has_mux_session"
    )


@dataclass(frozen=True)
class PaneOccupancy:
    status: OccupancyStatus
    reason: str = ""
    incarnation: str = ""
    clients: int | None = None
    panes: tuple[Pane, ...] = ()

    @property
    def pane_ids(self) -> tuple[str, ...]:
        return tuple(pane.pane_id for pane in self.panes)


def _canonical_uuid(value: str | None) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        return str(UUID(value)) == value
    except (ValueError, TypeError, AttributeError):
        return False


def _valid_incarnation(value: str) -> bool:
    return isinstance(value, str) and bool(_INCARNATION_RE.fullmatch(value))


def classify_observation(observed: Observation) -> PaneOccupancy:
    """Classify one native PSMux observation without guessing on missing fields."""
    if observed.status == "absent":
        return PaneOccupancy(status="absent")
    if observed.status != "present":
        return PaneOccupancy(
            status="unknown",
            reason=observed.reason or "mux-observation-unavailable",
        )
    if not observed.panes:
        return PaneOccupancy(
            status="unknown",
            reason="empty-pane-observation",
            incarnation=observed.incarnation,
            clients=observed.clients,
        )
    if any(not pane.dead for pane in observed.panes):
        return PaneOccupancy(
            status="live",
            incarnation=observed.incarnation,
            clients=observed.clients,
            panes=observed.panes,
        )
    pane_ids = [pane.pane_id for pane in observed.panes]
    if (
        not _valid_incarnation(observed.incarnation)
        or len(set(pane_ids)) != len(pane_ids)
        or any(not _PANE_ID_RE.fullmatch(pane_id) for pane_id in pane_ids)
    ):
        return PaneOccupancy(
            status="unknown",
            reason="unverified-dead-pane-identity",
            incarnation=observed.incarnation,
            clients=observed.clients,
            panes=observed.panes,
        )
    return PaneOccupancy(
        status="all-dead",
        incarnation=observed.incarnation,
        clients=observed.clients,
        panes=observed.panes,
    )


def inspect_windows_psmux_occupancy(
    worktree_id: str,
    *,
    observe_mux: Callable[[str], Observation] | None = None,
    timeout: float = 2.0,
) -> PaneOccupancy:
    """Observe exact Windows PSMux session pane liveness (fail-closed)."""
    if observe_mux is None and platform.system() != "Windows":
        return PaneOccupancy(status="not-applicable")
    session_name = sessions.mux_session_name(worktree_id)
    try:
        observed = (
            observe_mux(session_name)
            if observe_mux is not None
            else observe_psmux(session_name, timeout=min(max(timeout, 0.2), 5.0))
        )
    except Exception:
        return PaneOccupancy(status="unknown", reason="mux-observation-unavailable")
    return classify_observation(observed)


def embody_mux_occupancy(
    worktree_id: str,
    *,
    observe_mux: Callable[[str], Observation] | None = None,
) -> PaneOccupancy:
    """Return mux occupancy for ``embody`` while preserving test stubs on ``has_mux_session``."""
    if observe_mux is None:
        if _has_mux_session_is_patched() or platform.system() != "Windows":
            return PaneOccupancy(status="live" if sessions.has_mux_session(worktree_id) else "absent")
    return inspect_windows_psmux_occupancy(worktree_id, observe_mux=observe_mux)


def _default_bound_copilots(
    worktree_id: str,
    worktree_path: str,
    session_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    from . import psmux_restore_store

    return psmux_restore_store.strict_bound_copilots_for_worktree(
        worktree_id, worktree_path, session_ids=session_ids,
    )


def _default_bridge_worktrees() -> set[str]:
    return reclaim.live_bridge_worktrees(strict=True)


def _default_checkout_blocker(worktree_path: str) -> str | None:
    return procs.checkout_retirement_blocker(worktree_path)


def check_unresolved_launch_seed(
    record: tracking.WorktreeRecord,
    yaml_path: Path,
) -> str | None:
    """Fail closed on any unresolved launch seed; never infer terminal state from age."""
    if getattr(record, "pending_seed", None):
        return "unresolved-launch-seed"
    try:
        staged = launch_seed_state.peek(yaml_path, read_only=True)
    except (OSError, ValueError):
        return "launch-seed-unverified"
    if staged is not None:
        return "unresolved-launch-seed"
    return None


def check_dead_pane_recovery_safety(
    record: tracking.WorktreeRecord,
    *,
    yaml_path: Path,
    resume_target: str | None,
    occupancy: PaneOccupancy,
    check_liveness: Callable[[str], str] | None = None,
    has_conversation: Callable[[str], bool] | None = None,
    find_bound_copilots: Callable[..., list[dict[str, Any]]] | None = None,
    find_bridge_worktrees: Callable[[], set[str]] | None = None,
    checkout_blocker: Callable[[str], str | None] | None = None,
) -> str | None:
    """Return ``None`` only when retiring a dead occupying PSMux pane is strictly safe."""
    liveness_fn = check_liveness if check_liveness is not None else session_liveness
    has_conv_fn = has_conversation if has_conversation is not None else sessions.session_has_conversation_data
    bound_fn = find_bound_copilots
    bridge_fn = find_bridge_worktrees if find_bridge_worktrees is not None else _default_bridge_worktrees
    blocker_fn = checkout_blocker if checkout_blocker is not None else _default_checkout_blocker
    if occupancy.status == "live":
        return "live-pane-present"
    if occupancy.status != "all-dead":
        return occupancy.reason or "pane-liveness-unknown"
    if not _valid_incarnation(occupancy.incarnation) or not occupancy.panes:
        return "unverified-dead-pane-identity"
    if occupancy.clients is None:
        return "pane-clients-unknown"
    if occupancy.clients > 0:
        return "attached-client-present"
    if getattr(record, "pending_handoffs", None):
        return "pending-handoff"
    if seed_reason := check_unresolved_launch_seed(record, yaml_path):
        return seed_reason
    retained_head = getattr(record, "resolved_head_session", None)
    if not _canonical_uuid(resume_target) or resume_target != retained_head:
        return "no-retained-canonical-head"
    assert resume_target is not None
    if not has_conv_fn(resume_target):
        return "missing-native-conversation"
    liveness = liveness_fn(resume_target)
    if liveness == "live":
        return "live-native-head"
    if liveness != "dead":
        return "head-liveness-unverified"
    for pane in occupancy.panes:
        if isinstance(pane.pid, int) and pane.pid > 0 and locks.pid_alive(pane.pid):
            return "pane-process-alive"
    registered_sids = [
        item.session_id for item in (getattr(record, "sessions", None) or ()) if item.session_id
    ]
    try:
        if bound_fn is None or bound_fn is _default_bound_copilots:
            bound = _default_bound_copilots(
                record.worktree_id, record.worktree_path, session_ids=registered_sids or None,
            )
        else:
            bound = bound_fn(record.worktree_id, record.worktree_path)
    except Exception:
        return "process-owner-unverified"
    if bound:
        return "active-copilot-owner"
    try:
        bridge_live = bridge_fn()
    except Exception:
        return "bridge-owner-unverified"
    if record.worktree_id in bridge_live:
        return "active-bridge-owner"
    worktree_path = getattr(record, "worktree_path", "")
    if not worktree_path or not Path(worktree_path).is_dir():
        return "missing-worktree-path"
    try:
        blocker = blocker_fn(worktree_path)
    except Exception:
        return "checkout-process-unverified"
    if blocker:
        return "active-checkout-process"
    return None


def _default_kill_pane(session_name: str, pane_id: str, *, mux: str = "psmux") -> bool:
    """Kill one exact ``<session_name>:<pane_id>`` target on Windows PSMux."""
    target = f"{session_name}:{pane_id}"
    try:
        result = subprocess.run(
            [mux, "kill-pane", "-t", target],
            capture_output=True,
            text=True,
            timeout=5,
            stdin=subprocess.DEVNULL,
            **no_window_kwargs(),
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def retire_dead_psmux_session(
    worktree_id: str,
    *,
    expected_incarnation: str,
    expected_pane_ids: frozenset[str],
    observe_mux: Callable[[str], Observation] | None = None,
    kill_pane: Callable[[str, str], bool] = _default_kill_pane,
    confirm_timeout_s: float = 2.5,
    poll_s: float = 0.05,
) -> tuple[bool, str]:
    """Re-verify exact incarnation/deadness/zero-clients before each pane kill, then confirm absence.

    Callers MUST hold both the worktree lifecycle fence and launch-admission guard.
    """
    if not _valid_incarnation(expected_incarnation) or not expected_pane_ids:
        return False, "unverified-dead-pane-identity"
    if any(not _PANE_ID_RE.fullmatch(pane_id) for pane_id in expected_pane_ids):
        return False, "unverified-dead-pane-identity"
    session_name = sessions.mux_session_name(worktree_id)
    remaining_expected = set(expected_pane_ids)

    def _observe() -> PaneOccupancy:
        return inspect_windows_psmux_occupancy(worktree_id, observe_mux=observe_mux)

    while remaining_expected:
        current = _observe()
        if current.status == "absent":
            return True, "already-absent"
        if current.status == "live":
            return False, "pane-became-live"
        if current.status != "all-dead":
            return False, current.reason or "pane-liveness-unknown"
        if current.incarnation != expected_incarnation:
            return False, "mux-incarnation-changed"
        if current.clients is None:
            return False, "pane-clients-unknown"
        if current.clients > 0:
            return False, "attached-client-present"
        current_ids = set(current.pane_ids)
        if not current_ids.issubset(remaining_expected):
            return False, "mux-panes-changed"
        pane_id = sorted(current_ids)[0]
        killed = kill_pane(session_name, pane_id)
        try:
            reap_audit.record(
                "dead-mux-pane",
                f"{session_name}:{pane_id}",
                reason="same-head-dead-pane-recovery",
                killed=killed,
                worktree_id=worktree_id,
            )
        except Exception:
            pass
        if not killed:
            return False, "kill-pane-failed"
        remaining_expected.discard(pane_id)
        if not remaining_expected:
            break

    deadline = time.monotonic() + max(0.0, float(confirm_timeout_s))
    while True:
        after = _observe()
        if after.status == "absent":
            return True, "retired"
        if time.monotonic() >= deadline:
            return False, (
                "pane-became-live-after-retire"
                if after.status == "live"
                else "post-retire-unconfirmed"
            )
        time.sleep(min(poll_s, max(0.0, deadline - time.monotonic())))


def embody_dead_pane_intent_error(
    wt_id: str,
    *,
    make_new: bool,
    anchor_mode: bool,
    fresh: bool,
    seed: object,
    acquisition: object,
    extra: object = None,
) -> str | None:
    """Restrict dead-pane replacement in ``embody`` to seedless same-head recovery."""
    if make_new or anchor_mode or fresh or seed or acquisition or extra:
        return (
            f"positively dead PSMux pane occupies wt-{wt_id}; automatic dead-pane "
            "replacement is restricted to seedless same-head recovery"
        )
    return None


def embody_unknown_occupancy_error(wt_id: str, occupancy: PaneOccupancy) -> str:
    return (
        f"cannot verify Windows PSMux pane liveness for wt-{wt_id} "
        f"({occupancy.reason or 'unknown'}); refusing to reuse or replace"
    )


def evaluate_restore_present_mux(
    record: tracking.WorktreeRecord,
    mux_obs: Observation,
    *,
    snapshot: Any,
    checkout_blocker: Callable[[str], str | None] = _default_checkout_blocker,
) -> tuple[str | None, dict[str, Any]]:
    """Classify a ``present`` PSMux observation for ``restore-mux`` (fail-closed)."""
    occupancy = classify_observation(mux_obs)
    if occupancy.status == "live":
        return "mux_already_live", {}
    if occupancy.status != "all-dead" or occupancy.clients is None:
        return "mux_observation_unverified", {}
    if occupancy.clients > 0:
        return "mux_dead_pane_attached", {}
    snap_inc = getattr(snapshot, "session_incarnation", "") if snapshot is not None else ""
    if not snap_inc or snap_inc != occupancy.incarnation:
        return "mux_dead_pane_unverified_provenance", {}
    for pane in occupancy.panes:
        if isinstance(pane.pid, int) and pane.pid > 0 and locks.pid_alive(pane.pid):
            return "active_owner_present", {}
    try:
        blocker = checkout_blocker(record.worktree_path)
    except Exception:
        return "process_owner_unverified", {}
    if blocker:
        return "active_owner_present", {}
    return None, {
        "dead_mux_incarnation": occupancy.incarnation,
        "dead_mux_panes": list(occupancy.pane_ids),
    }


def check_embody_occupancy_gate(
    wt_id: str,
    *,
    make_new: bool,
    anchor_mode: bool,
    fresh: bool,
    seed: object,
    acquisition: object,
    extra: object = None,
) -> tuple[PaneOccupancy, str | None]:
    """Inspect ``embody`` mux occupancy and reject unknown or ineligible dead-pane intents."""
    occ = embody_mux_occupancy(wt_id)
    if occ.status == "unknown":
        return occ, embody_unknown_occupancy_error(wt_id, occ)
    if occ.status == "all-dead":
        return occ, embody_dead_pane_intent_error(
            wt_id, make_new=make_new, anchor_mode=anchor_mode, fresh=fresh,
            seed=seed, acquisition=acquisition, extra=extra,
        )
    return occ, None


def prepare_restore_under_admission(
    worktree_id: str,
    yaml_path: Path,
    head_id: str,
    resume_epoch: int,
    *,
    store: Any,
    receipt_error_cls: type[Exception],
    evaluate: Callable[[tracking.WorktreeRecord], dict[str, Any]],
    observe_mux: Callable[[str], Observation],
    kill_pane: Callable[[str, str], bool],
) -> tuple[tracking.WorktreeRecord | None, dict[str, Any], dict[str, Any] | None]:
    """Hold ``launch_admission.guard`` across restore recheck, receipt check, and dead-pane retirement."""
    from . import launch_admission

    with launch_admission.guard(yaml_path):
        fresh = tracking.load_record(yaml_path)
        recheck = evaluate(fresh)
        if not recheck["eligible"] or recheck.get("head_session_id") != head_id:
            return None, recheck, {
                **recheck, "ok": False, "restored": False, "dry_run": False,
                "resume_epoch": resume_epoch,
            }
        try:
            existing = store.get(worktree_id, head_id, resume_epoch)
        except receipt_error_cls:
            return None, recheck, {
                **recheck, "ok": False, "restored": False, "dry_run": False,
                "resume_epoch": resume_epoch, "reason": "receipt_store_unavailable",
            }
        if existing is not None:
            return None, recheck, {
                **recheck,
                "ok": existing.get("state") == "restored",
                "restored": existing.get("state") == "restored",
                "already_attempted": True,
                "prior_state": existing.get("state"),
                "dry_run": False,
                "resume_epoch": resume_epoch,
                "reason": "already_attempted",
            }
        dead_panes = recheck.get("dead_mux_panes")
        dead_incarnation = recheck.get("dead_mux_incarnation")
        if isinstance(dead_panes, list) and dead_panes and isinstance(dead_incarnation, str):
            retired, retire_reason = retire_dead_psmux_session(
                worktree_id,
                expected_incarnation=dead_incarnation,
                expected_pane_ids=frozenset(str(p) for p in dead_panes),
                observe_mux=observe_mux,
                kill_pane=kill_pane,
            )
            if not retired:
                return None, recheck, {
                    **recheck, "ok": False, "restored": False, "dry_run": False,
                    "resume_epoch": resume_epoch,
                    "reason": f"dead_pane_retire_failed:{retire_reason}",
                }
        return fresh, recheck, None


