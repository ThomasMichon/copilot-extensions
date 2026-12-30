"""``session_conclude``/``session_link_succession`` verbs.

``agent-worktrees-authoritative-daemon`` effort, Phase 3 -- the fourth
migrated call-site cluster: the two dedicated ground-layer session-
lifecycle write commands (``conclude-session``/``link-succession``,
previously inline in ``session_tracking_cli.py``). Both are clean,
single-worktree, single-lock transactions with no ``activity.log_event``
and no ambient-context reads -- the simplest cluster yet, deliberately
picked over the same module's (``tracking_lifecycle.py``) riskier call
sites still embedded in bigger orchestrated flows:

- ``terminal_conclusion.py``'s ``_save_session_conclusion`` -- one step
  inside the disposable-worktree conclusion cascade's own single lock, not
  a standalone transaction of its own.
- ``register_session``'s own internal ``link_handoff`` call
  (``tracking_session_registry.py``) -- embedded in the sessionStart-hook-
  critical path, the same risk class the effort's original guidance told
  this migration to avoid for an early verb.

See the effort README's own Journal for the full survey.

The fifth cluster (this same PR) reuses ``apply_session_conclude`` for
``handoff_cutover.py``'s ``_conclude_retired_predecessor`` repair via the
``only_if_active`` guard above, rather than registering a new verb for it
-- both wrap the identical ``tracking.conclude_session`` transaction, only
differing in whether an already-non-active entry is a silent no-op
(repair) or unconditionally reasserted (the public CLI command).

Both commands locate records across projects (``_find_tracking_file`` searches
every project, since a caller's CWD is unrelated to the target worktree).
Every verb resolves the record's own project authority inside the required
sidecar lock; the caller's identity cannot authorize that write.
"""

from __future__ import annotations

import dataclasses
import logging
from pathlib import Path
from typing import Any

from . import (
    retained_record_writer,
    sessions,
    tracking,
    tracking_lifecycle,
    tracking_write,
)
from .execution_spaces import ExecutionSpaceError, require_project_record_mutation


def _conclude_session_result(
    record: tracking.WorktreeRecord, raw_worktree_id: str, session_id: str,
) -> dict[str, Any]:
    entry = record.session_entry(session_id)
    return {
        "worktree_id": record.worktree_id or raw_worktree_id,
        "session": session_id,
        "state": entry.state if entry is not None else None,
        "head_session": record.resolved_head_session,
        "head_revision": record.head_revision,
        "pending_handoffs": [dataclasses.asdict(h) for h in record.pending_handoffs],
    }


def apply_session_conclude(args: dict[str, Any]) -> dict[str, Any]:
    """Registered as the ``session_conclude`` verb. Mirrors the former
    ``session_tracking_cli.cmd_conclude_session`` transaction exactly
    (including its post-save reload, kept for behavior parity). Returns
    ``{"error": "lifecycle", "message": ...}`` for a
    ``tracking.SessionLifecycleError`` rejection (an unknown session or
    invalid state). Explicit conclusion can also recover an exact at-rest
    self-session claim on a finalized, confirmed inactive worktree.
    Execution-space authority is resolved on the receiving side
    against the fresh, sidecar-locked record before any lifecycle mutation.

    ``only_if_active`` (default ``False``) is an
    opt-in guard for a best-effort repair caller
    (``handoff_cutover.py``'s ``_conclude_retired_predecessor``): when set
    and the session's current ``SessionEntry.state`` is not ``"active"``,
    this returns a silent ``{"ok": True, "skipped": "not_active"}`` no-op
    instead of concluding it, so a predecessor already concluded/handed-off
    by some other path is never re-processed. Must run inside this same
    locked transaction, not at the caller -- checking then dispatching as
    two separate steps would reopen the same race this guards against.
    """
    worktree_id = args["worktree_id"]
    yaml_path = Path(args["yaml_path"])
    session_id = args["session_id"]
    state = args.get("state", "handed-off")
    handoff_token = args.get("handoff_token")
    only_if_active = bool(args.get("only_if_active"))

    from . import fast_launch_guard

    with fast_launch_guard.worktree_launch_fence(yaml_path), tracking._RecordLock(yaml_path, require_sidecar=True):
        record = tracking.load_record(yaml_path)
        try:
            require_project_record_mutation(record)
        except ExecutionSpaceError as exc:
            logging.getLogger(__name__).warning(
                "Rejecting session conclusion for %s: %s", worktree_id, exc,
            )
            return {"error": "execution_space", "message": str(exc)}
        if only_if_active:
            entry = record.session_entry(session_id)
            if entry is None or entry.state != "active":
                return {"ok": True, "skipped": "not_active"}
        session_ref = tracking.format_claim_ref(
            record.execution_machine, record.repo, record.worktree_id, session=session_id,
        )
        matching_claims = [claim for claim in record.resources if claim.ref == session_ref]
        recover_claim = (
            state == "concluded" and not only_if_active and record.status == "finalized"
            and any(
                claim.kind == "session" and claim.is_at_rest for claim in matching_claims
            )
        )
        if recover_claim:
            if len(matching_claims) != 1:
                return {
                    "error": "lifecycle",
                    "message": "Session claim recovery requires an unambiguous exact claim.",
                }
            verdict = sessions.verify_worktree_active(record, strict=True)
            if not verdict.probes_ok or verdict.active:
                return {
                    "error": "lifecycle",
                    "message": "Session claim recovery requires confirmed inactive liveness.",
                }
        try:
            if recover_claim and tracking.release_resource_claim(
                record, session_ref, save=False,
            ) is None:
                return {
                    "error": "lifecycle",
                    "message": "Session claim recovery refused: claim release is reserved or unverified.",
                }
            tracking_lifecycle.conclude_session(
                record, session_id, state=state, handoff_token=handoff_token, save=False,
            )
        except (tracking_lifecycle.SessionLifecycleError, ValueError) as exc:
            return {"error": "lifecycle", "message": str(exc)}
        tracking.save_record(record, yaml_path)

    record = tracking.load_record(yaml_path)
    return {"ok": True, **_conclude_session_result(record, worktree_id, session_id)}


def apply_session_link_succession(args: dict[str, Any]) -> dict[str, Any]:
    """Registered as the ``session_link_succession`` verb. Mirrors the
    former ``session_tracking_cli.cmd_link_succession`` transaction
    exactly (including its post-save reload, kept for behavior parity)."""
    worktree_id = args["worktree_id"]
    yaml_path = Path(args["yaml_path"])
    predecessor_id = args["predecessor"]
    successor_id = args["successor"]
    predecessor_state = args.get("predecessor_state", "handed-off")
    handoff_token = args.get("handoff_token")

    from . import fast_launch_guard

    with fast_launch_guard.worktree_launch_fence(yaml_path), tracking._RecordLock(yaml_path, require_sidecar=True):
        record = tracking.load_record(yaml_path)
        try:
            retained_record_writer.require_record(record)
            require_project_record_mutation(record)
        except ExecutionSpaceError as exc:
            logging.getLogger(__name__).warning(
                "Rejecting session succession for %s: %s", worktree_id, exc,
            )
            return {"error": "execution_space", "message": str(exc)}
        # Idempotency + attribution: base this on the pre-call ownership
        # head, not on whatever lineage metadata (handoff tokens,
        # predecessor/successor fields) happens to already be in place --
        # this is also a manual REPAIR surface, so those fields can lag or
        # disagree with who actually, currently holds head. Only a head
        # that genuinely changes (prior_head != successor_id) is a real
        # reassignment; a replay that leaves the same session as head is
        # always a no-op, however the lineage fields read. Falls back to
        # the declared predecessor only when there was no prior head at all
        # (a cold-start link); otherwise names whoever ACTUALLY held head
        # before this call -- which may differ from the declared
        # `predecessor_id` if head had already moved elsewhere by some
        # other mechanism.
        prior_head = record.resolved_head_session
        try:
            tracking_lifecycle.link_succession(
                record,
                predecessor_id,
                successor_id,
                predecessor_state=predecessor_state,
                handoff_token=handoff_token,
                save=False,
            )
        except tracking_lifecycle.SessionLifecycleError as exc:
            return {"error": "lifecycle", "message": str(exc)}
        tracking.save_record(record, yaml_path)
        if prior_head != successor_id:
            tracking_lifecycle.record_pr_claims_reassigned(
                record,
                predecessor_session_id=prior_head or predecessor_id,
                successor_session_id=successor_id,
                note="manual link-succession",
            )

    record = tracking.load_record(yaml_path)
    pred = record.session_entry(predecessor_id)
    return {
        "ok": True,
        "worktree_id": record.worktree_id or worktree_id,
        "predecessor": predecessor_id,
        "successor": successor_id,
        "predecessor_state": pred.state if pred is not None else None,
        "head_session": record.resolved_head_session,
        "head_revision": record.head_revision,
    }


tracking_write.register_verb("session_conclude", apply_session_conclude, version=2)
tracking_write.register_verb("session_link_succession", apply_session_link_succession, version=2)


def apply_resolve_handoff_successor(args: dict[str, Any]) -> dict[str, Any]:
    """Registered as the ``session_resolve_handoff_successor`` verb --
    the retroactive-registration repair for issue #4557: a terminal
    (``kind`` in ``tracking.MANAGED_KINDS``, ``status`` finalized/complete/
    completed) worktree whose pending handoff was actually consumed by a
    real successor session that was never ``register-session``'d (a
    crash/race in that step), leaving the record wedged forever in gc's
    ``recheck-record-changed`` bucket (``pending_handoffs``/
    ``resolved_head_session`` never clear).

    Deliberately its OWN verb rather than relaxing ``session_register``'s
    terminal-and-managed gate: that gate protects the sessionStart-hook-
    critical path shared by every live session launch, and this is a
    one-shot closing/reconciling edit on an already-dead worktree, not a
    new activation. Scoped tightly to that exact class -- refuses on a
    non-terminal or non-managed record (the ordinary ``register-session``/
    ``link-succession`` path already covers those) and on anything but a
    still-``pending`` handoff naming an already-tracked predecessor and a
    NOT-yet-tracked successor (an already-tracked successor is exactly what
    ``link-succession`` is for).

    The caller (``handoff_successor_repair_cli.cmd_resolve_handoff_successor``)
    is responsible for the on-disk evidence check (a real, non-detached
    session transcript whose recorded cwd matches this worktree) BEFORE
    calling this verb -- this transaction only re-validates the tracking-
    record-side invariants under the lock, since the evidence check reads a
    different store (session-state) that this record lock does not cover.
    ``expected_worktree_path`` is the ``record.worktree_path`` the caller's
    cwd check actually verified against; re-checked here under the lock so a
    concurrent record repair/move between that unlocked read and this
    dispatch can't register/conclude a session against a worktree_path that
    has since changed out from under the verified evidence.
    """
    worktree_id = args["worktree_id"]
    yaml_path = Path(args["yaml_path"])
    handoff_token = args["handoff_token"]
    successor_id = args["successor_id"]
    linked_at = args.get("linked_at")
    expected_worktree_path = args.get("expected_worktree_path")

    from . import fast_launch_guard

    with fast_launch_guard.worktree_launch_fence(yaml_path), tracking._RecordLock(yaml_path, require_sidecar=True):
        record = tracking.load_record(yaml_path)
        try:
            require_project_record_mutation(record)
        except ExecutionSpaceError as exc:
            logging.getLogger(__name__).warning(
                "Rejecting handoff-successor repair for %s: %s", worktree_id, exc,
            )
            return {"error": "execution_space", "message": str(exc)}
        if record.kind not in tracking.MANAGED_KINDS or record.status not in (
            "complete", "completed", "finalized",
        ):
            return {
                "error": "lifecycle",
                "message": (
                    f"worktree {worktree_id} is not a terminal managed "
                    "worktree; use register-session/link-succession instead"
                ),
            }
        if (
            expected_worktree_path is not None
            and record.worktree_path != expected_worktree_path
        ):
            return {
                "error": "lifecycle",
                "message": (
                    f"worktree {worktree_id}'s worktree_path changed since "
                    "the successor's cwd was verified against it -- refusing "
                    "a possibly-stale evidence match"
                ),
            }
        handoff = next(
            (h for h in record.handoffs if h.token == handoff_token), None,
        )
        if handoff is None:
            return {
                "error": "lifecycle",
                "message": f"handoff token {handoff_token} is not tracked on worktree {worktree_id}",
            }
        if handoff.state != "pending":
            return {
                "error": "lifecycle",
                "message": f"handoff token {handoff_token} is {handoff.state}, not pending",
            }
        if record.session_entry(successor_id) is not None:
            return {
                "error": "lifecycle",
                "message": (
                    f"successor {successor_id} is already tracked on worktree "
                    f"{worktree_id}; use link-succession instead"
                ),
            }
        event_at = linked_at or tracking._now_iso()
        record.sessions = record.sessions or []
        record.sessions.append(
            tracking.SessionEntry(
                session_id=successor_id,
                started_at=event_at,
                activations=[
                    tracking.SessionActivation(
                        ordinal=1,
                        started_at=event_at,
                        start_recorded_at=event_at,
                        start_source="retroactive-repair",
                    )
                ],
            )
        )
        try:
            tracking_lifecycle.link_handoff(
                record, handoff_token, successor_id, linked_at=event_at, save=False,
            )
            tracking_lifecycle.conclude_session(
                record, successor_id, state="concluded", save=False,
            )
        except tracking_lifecycle.SessionLifecycleError as exc:
            return {"error": "lifecycle", "message": str(exc)}
        tracking.save_record(record, yaml_path)
        # Deliberately NOT tracking.record_pr_claims_reassigned() here: this
        # verb links the handoff only to immediately conclude that same
        # successor in the same transaction (a historical registration gap
        # being closed out on an already-terminal worktree, never a live
        # "someone is now actively working this" transition) -- recording a
        # reassignment to a session simultaneously marked concluded would
        # misrepresent the ledger, not inform it.

    record = tracking.load_record(yaml_path)
    return {
        "ok": True,
        "worktree_id": record.worktree_id or worktree_id,
        "handoff_token": handoff_token,
        "successor": successor_id,
        "pending_handoffs": [dataclasses.asdict(h) for h in record.pending_handoffs],
        "resolved_head_session": record.resolved_head_session,
    }


tracking_write.register_verb(
    "session_resolve_handoff_successor", apply_resolve_handoff_successor, version=2,
)
