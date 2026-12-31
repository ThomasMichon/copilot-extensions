"""``session_register`` verb.

Version 3 carries an optional opaque original-source identity. Source rejection
precedes claim acquisition; source-bound interval changes and self-session claim
reactivation remain one canonical transaction.

``agent-worktrees-authoritative-daemon`` effort, Phase 3 -- the seventh
migrated call-site cluster, and the first ever taken from the
sessionStart-hook-critical path: ``tracking_session_registry.register_session``
itself (previously inline). Every earlier cluster deliberately avoided this
exact function -- Phase 2's own plan named it the highest-risk case, and
Phase 3's fourth cluster's design survey again deferred it, both times for
the same reason: any bug here breaks session registration for every single
worktree session, not just one CLI command.

Landed now (operator direction, 2026-09-27) because six clusters already
proved the verb-migration template end-to-end, AND because the alternative
considered first -- extracting only the function's internal ``link_handoff``
call as a narrower verb -- does not actually reduce risk. That call is one
conditional branch inside a single, deeply interdependent transaction
(resource-claim add, session-activation state, conditional handoff-linking
OR head-transition/pending-handoff cancellation, all sharing one
``_RecordLock``, with the function's own return value depending on which
branch fires) -- pulling only the branch out would split one atomic write
into two, which is a real regression, not a simplification. Verb-ifying the
WHOLE transaction, as this module does, keeps the atomicity guarantee intact
and is the same shape every other cluster already uses.

**Latency, not just correctness, is the operative constraint here** (the
reason the call site below passes ``boot_wait_s=0`` rather than the default
4s): a sessionStart hook runs synchronously in the path of every session
launch. ``tracking_write.write_with_boot``'s boot-wait exists to give a
*freshly spawned* daemon a few seconds to come up before falling back --
appropriate for an explicit CLI command a human or agent is already waiting
on, never for a hook that blocks the interactive session itself. Passing
``boot_wait_s=0`` still fires ``ensure_monitor()`` (a non-blocking
``subprocess.Popen`` spawn, warming the daemon for the *next* session) but
never spin-waits for it: an already-warm daemon is dialed immediately (the
overwhelmingly common case, since the resident monitor is normally kept
running continuously once started); a cold/unreachable one falls straight
through to the identical in-process code with no added wait at all,
matching this function's pre-migration latency exactly.

Any ambient-context read the original inline transaction needed (project,
tracking dir) was ALREADY resolved by the caller before entering its own
lock (``tracking._owning_tracking_dir(worktree_id)``, computed once at the
top of the pre-migration function) -- so this migration required no new
caller-side resolution, unlike verbs whose pre-migration call sites read
ambient config from inside their own locked block.
"""

from __future__ import annotations

import dataclasses
import logging
from datetime import datetime, timezone, tzinfo
from pathlib import Path
from typing import Any

from . import config_authority, obligations, retained_record_writer, session_liveness, tracking, tracking_write
from . import tracking_claims as claims, tracking_lifecycle as lifecycle
from .execution_spaces import ExecutionSpaceError
from .tracking_session_activations import activation_token
from .tracking_session_registry import _start_session_activation


def head_is_provably_dead(head_session: str | None) -> bool:
    """True only when ``head_session``'s conversation is on this machine and
    every Copilot that held it is provably gone (``session_liveness``). An
    unreadable lock directory or an unavailable process probe is unknown,
    never dead, so a live head is never displaced on uncertain evidence."""
    try:
        from .session_liveness import session_liveness

        return session_liveness(head_session) == "dead"
    except Exception:
        return False


_DEFAULT_HEAD_IS_PROVABLY_DEAD = head_is_provably_dead


@dataclasses.dataclass(frozen=True, slots=True)
class _ReplacementEvidence:
    """Bounded lock-free head liveness snapshot validated under ``_RecordLock``."""

    head_session: str
    head_revision: int
    provably_dead: bool
    head_probe: session_liveness.SessionLockProbe | None
    switcher_pid: int | None


def _head_entry_ended(entry: tracking.SessionEntry | None) -> bool:
    return (
        entry is not None and entry.ended_at is not None
        and (
            not entry.activations
            or all(activation.ended_at is not None for activation in entry.activations)
        )
    )


def _collect_replacement_evidence(
    yaml_path: Path, session_id: str, *, pid: int | None, pane_id: str | None,
) -> _ReplacementEvidence | None:
    """Gather bounded single-scan liveness evidence before acquiring ``_RecordLock``."""
    try:
        snapshot = tracking.load_record(yaml_path)
    except Exception:
        return None
    head = snapshot.resolved_head_session
    if not head or head == session_id:
        return None
    head_revision = snapshot.lifecycle_revision
    head_probe: session_liveness.SessionLockProbe | None = None
    if head_is_provably_dead is not _DEFAULT_HEAD_IS_PROVABLY_DEAD:
        provably_dead = head_is_provably_dead(head)
    else:
        head_probe = session_liveness.probe_session_locks(head)
        provably_dead = head_probe.liveness() == "dead"
    if provably_dead:
        return _ReplacementEvidence(head, head_revision, True, head_probe, None)
    incoming_probe = session_liveness.probe_session_locks(session_id)
    switcher_pid = session_liveness.verified_switcher_pid(
        session_id, pid=pid, probe=incoming_probe,
    )
    head_entry = snapshot.session_entry(head)
    same_pane_ended = (
        isinstance(pane_id, str) and bool(pane_id)
        and head_entry is not None and head_entry.pane_id == pane_id
        and _head_entry_ended(head_entry)
    )
    if head_probe is None and (switcher_pid is not None or same_pane_ended):
        head_probe = session_liveness.probe_session_locks(head)
    return _ReplacementEvidence(head, head_revision, False, head_probe, switcher_pid)


def _local_tz() -> tzinfo:
    return datetime.now().astimezone().tzinfo or timezone.utc


def _to_utc(raw: str, *, naive_domain: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return None
    if parsed.tzinfo is not None:
        return parsed.astimezone(timezone.utc)
    if naive_domain == "utc":
        return parsed.replace(tzinfo=timezone.utc)
    local_utc = parsed.replace(tzinfo=_local_tz()).astimezone(timezone.utc)
    if naive_domain == "local":
        return local_utc
    return min(parsed.replace(tzinfo=timezone.utc), local_utc)


def _utc_iso(raw: str, *, naive_domain: str) -> str:
    resolved = _to_utc(raw, naive_domain=naive_domain)
    return resolved.strftime("%Y-%m-%dT%H:%M:%SZ") if resolved is not None else raw


def _activation_domain(act: tracking.SessionActivation | None, stamp: str) -> str:
    if act is None or act.start_source == "legacy":
        return "ambiguous"
    if act.start_source.startswith("hook"):
        if act.started_at == stamp and act.started_at != act.start_recorded_at:
            return "utc"
        return "ambiguous"
    return "local"


def _head_boundary_utc(
    record: tracking.WorktreeRecord, current_head: str,
) -> datetime | None:
    transition = record.replayed_head_transition
    head_entry = record.session_entry(current_head)
    latest_act = (
        max(head_entry.activations, key=lambda item: item.ordinal, default=None)
        if head_entry is not None else None
    )
    boundaries: list[datetime] = []
    if (
        transition is not None
        and transition.session_id == current_head
        and transition.reason != "legacy-import"
    ):
        head_at = transition.at
        domain = (
            _activation_domain(latest_act, head_at)
            if latest_act is not None and latest_act.started_at == head_at
            else (
                "local"
                if latest_act is not None and latest_act.start_source != "legacy"
                and not latest_act.start_source.startswith("hook")
                else "ambiguous"
            )
        )
        t_utc = _to_utc(head_at, naive_domain=domain)
        if t_utc is not None:
            boundaries.append(t_utc)
    if latest_act is not None and latest_act.started_at:
        a_utc = _to_utc(
            latest_act.started_at,
            naive_domain=_activation_domain(latest_act, latest_act.started_at),
        )
        if a_utc is not None:
            boundaries.append(a_utc)
    elif head_entry is not None and head_entry.started_at:
        s_utc = _to_utc(head_entry.started_at, naive_domain="ambiguous")
        if s_utc is not None:
            boundaries.append(s_utc)
    return max(boundaries) if boundaries else None


def _event_not_older_than_head(
    record: tracking.WorktreeRecord,
    current_head: str,
    event_at: str | None,
    *,
    started_at_explicit: bool,
    source: str,
) -> bool:
    if not event_at:
        return True
    head_utc = _head_boundary_utc(record, current_head)
    if head_utc is None:
        return True
    incoming_domain = "utc" if started_at_explicit and source.startswith("hook") else "local"
    incoming_utc = _to_utc(event_at, naive_domain=incoming_domain)
    if incoming_utc is None:
        return True
    return incoming_utc >= head_utc


def _head_is_replaced(
    record: tracking.WorktreeRecord, current_head: str | None, session_id: str, *,
    pane_id: str | None = None,
    evidence: _ReplacementEvidence | None = None,
    source: str = "hook",
    activation_added: bool = True,
    event_at: str | None = None,
    started_at_explicit: bool = False,
) -> bool:
    if (
        not current_head or current_head == session_id
        or evidence is None
        or evidence.head_session != current_head
    ):
        return False
    if evidence.provably_dead:
        return True
    head_probe = evidence.head_probe
    switcher = evidence.switcher_pid
    if (
        switcher is not None and head_probe is not None
        and switcher in head_probe.live_pids
        and head_probe.liveness(exclude_pids=(switcher,)) == "dead"
        and (
            source == "bind"
            or (
                activation_added
                and _event_not_older_than_head(
                    record, current_head, event_at,
                    started_at_explicit=started_at_explicit, source=source,
                )
            )
        )
    ):
        return True
    if isinstance(pane_id, str) and pane_id and head_probe is not None:
        head_entry = record.session_entry(current_head)
        if (
            head_entry is not None and head_entry.pane_id == pane_id
            and _head_entry_ended(head_entry)
        ):
            exclude = (switcher,) if switcher is not None else ()
            return head_probe.liveness(exclude_pids=exclude) != "live"
    return False


def handoff_token_is_pending(worktree_id: str, token: str) -> bool:
    """An inherited token exempts a prompt only while its handoff is pending."""
    try:
        directory = tracking._owning_tracking_dir(worktree_id)
        record = tracking.load_record(directory / f"{worktree_id}.yaml")
        return lifecycle._handoff_state(record, token) == "pending"
    except Exception:
        return False


def head_hold_note(session_id: str, head: str | None) -> str:
    """A bind-session stderr note when ``session_id`` didn't become the head
    (never silent about who still holds it); empty when it did."""
    if not head or head == session_id:
        return ""
    from .session_liveness import session_liveness

    why = {
        "live": " (its Copilot is still running)",
        "unknown": " (whether its Copilot is running can't be confirmed on this machine)",
    }.get(session_liveness(head), "")
    return f"bind-session: {session_id} is bound but NOT the head; the head is still {head}{why}.\n"


def apply_session_register(args: dict[str, Any]) -> dict[str, Any]:
    """Registered as the ``session_register`` verb. Delegates to
    :func:`_apply_session_register_locked` for the actual transaction and
    translates a cross-process lock-contention ``TimeoutError`` (the
    required sidecar lock timing out) into the same structured
    ``{"error": "execution_space", ...}`` shape an authority rejection
    already returns, so a competing writer never silently wins a race
    against a stale local read -- registration fails closed and reports
    contention rather than raising an unhandled exception into the
    sessionStart hook."""
    try:
        return _apply_session_register_locked(args)
    except TimeoutError as exc:
        worktree_id = args.get("worktree_id")
        logging.getLogger(__name__).warning(
            "Registration contended for %s: %s", worktree_id, exc,
        )
        return {
            "error": "execution_space",
            "message": f"contended by another process: {exc}",
        }


def _apply_session_register_locked(args: dict[str, Any]) -> dict[str, Any]:
    """Register a session and decide whether it claims head under the record lock. Returns
    ``{"error": "lifecycle", "message": ...}`` for a
    ``tracking.SessionLifecycleError`` rejection (a terminal/managed
    worktree, or an invalid handoff-link state), never raising -- the
    caller (``register_session``) re-raises it, matching the pre-migration
    contract of letting this exception propagate synchronously to every
    existing call site's own broad exception handling."""
    worktree_id = args["worktree_id"]
    yaml_path = Path(args["yaml_path"])
    session_id = args["session_id"]
    pid = args.get("pid")
    pane_id = args.get("pane_id")
    started_at = args.get("started_at")
    source = args.get("source", "hook")
    recorded_at = args.get("recorded_at")
    handoff_token = args.get("handoff_token")
    candidate_token = args.get("candidate_token")
    initial_projection = bool(args.get("initial_projection"))
    try:
        source_identity = activation_token(
            args.get("source_identity"), field="source_identity",
        )
    except ValueError as exc:
        logging.getLogger(__name__).warning("Invalid session start evidence: %s", exc)
        return {"error": "lifecycle", "message": str(exc)}

    for attempt in range(2):
        evidence = _collect_replacement_evidence(
            yaml_path, session_id, pid=pid, pane_id=pane_id,
        )
        from . import fast_launch_guard

        with fast_launch_guard.worktree_launch_fence(yaml_path), tracking._RecordLock(yaml_path, require_sidecar=True):
            record = tracking.load_record(yaml_path)
            try:
                retained_record_writer.require_record(record)
                config_authority.require_registration_record_mutation(record)
            except ExecutionSpaceError as exc:
                logging.getLogger(__name__).warning(
                    "Rejecting session registration for %s: %s", worktree_id, exc,
                )
                return {"error": "execution_space", "message": str(exc)}
            if (
                record.kind in tracking.MANAGED_KINDS
                and record.status in {"complete", "completed", "finalized"}
            ):
                return {
                    "error": "lifecycle",
                    "message": (
                        f"worktree {worktree_id} is terminal and managed; "
                        "refusing new session activation"
                    ),
                }
            locked_head = record.resolved_head_session
            evidence_matches = (
                evidence is not None
                and evidence.head_session == locked_head
                and evidence.head_revision == record.lifecycle_revision
            )
            if (
                attempt == 0
                and locked_head is not None
                and locked_head != session_id
                and not evidence_matches
            ):
                continue
            return _commit_session_register_locked(
                record,
                yaml_path=yaml_path,
                session_id=session_id,
                pid=pid,
                pane_id=pane_id,
                started_at=started_at,
                source=source,
                recorded_at=recorded_at,
                handoff_token=handoff_token,
                candidate_token=candidate_token,
                initial_projection=initial_projection,
                source_identity=source_identity,
                evidence=evidence if evidence_matches else None,
            )
    return {"error": "lifecycle", "message": "Session registration could not stabilize"}


def _commit_session_register_locked(
    record: tracking.WorktreeRecord,
    *,
    yaml_path: Path,
    session_id: str,
    pid: int | None,
    pane_id: str | None,
    started_at: str | None,
    source: str,
    recorded_at: str | None,
    handoff_token: str | None,
    candidate_token: str | None,
    initial_projection: bool,
    source_identity: str | None,
    evidence: _ReplacementEvidence | None,
) -> dict[str, Any]:
    if True:
        if record.sessions is None:
            record.sessions = []
        if (
            candidate_token
            and lifecycle._handoff_state(record, candidate_token) in {"linked", "cancelled"}
        ):
            candidate_token = None
        existing = record.session_entry(session_id)
        hosted = retained_record_writer.hosted_activation()
        if hosted is not None:
            from .retained_hosted_activation import source_identity as hosted_source

            try:
                if source_identity is not None or any((
                    handoff_token, candidate_token, initial_projection, pane_id, started_at,
                )):
                    raise ValueError("Hosted activation cannot carry hook or handoff evidence")
                source_identity = hosted_source(record, session_id, pid, hosted)
                source = "retained-hosted-acp"
                assert existing is not None
                hosted_latest = max(existing.activations, key=lambda item: item.ordinal)
                if hosted_latest.ended_at is None:
                    return {"ok": True, "linked_handoff": None, "lifecycle": "duplicate"}
            except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
                return {"error": "lifecycle", "message": str(exc)}
        if existing is not None:
            latest = max(existing.activations, key=lambda item: item.ordinal, default=None)
            if (
                source_identity in existing.pruned_sources
                and (latest is None or latest.source_identity != source_identity)
                or existing.source_history_saturated
                or source_identity is None and existing.pruned_sources
            ):
                message = "Registration source history is pruned or saturated; refusing activation"
                logging.getLogger(__name__).warning("%s for %s", message, session_id)
                return {"error": "lifecycle", "message": message}
            if (
                source_identity is None and retained_record_writer.active()
                and latest is not None and latest.source_identity is not None
                and latest.ended_at is not None
            ):
                from .native_lifecycle_source import retained_start_identity

                fresh_source = retained_start_identity(session_id, pid)
                if (
                    record.resolved_head_session != session_id
                    or fresh_source is None or fresh_source in existing.pruned_sources
                    or any(item.source_identity == fresh_source for item in existing.activations)
                ):
                    return {
                        "error": "lifecycle",
                        "message": "Fresh retained native activation is unconfirmed",
                    }
                source_identity = fresh_source
                source = "retained-native"
            if (
                source_identity is not None and started_at is not None
                and source.startswith("hook")
                and any(
                    item.source_identity == source_identity and item.started_at == started_at
                    and item.ended_at is not None
                    for item in existing.activations
                )
            ):
                return {"ok": True, "linked_handoff": None, "lifecycle": "duplicate"}
            if source_identity is not None and source.startswith("hook") and any(
                item.source_identity == source_identity and item.ended_at is not None
                for item in existing.activations
            ):
                try:
                    if not isinstance(started_at, str):
                        raise TypeError("Hook timestamp is unavailable")
                    datetime.fromisoformat(started_at)
                except (TypeError, ValueError):
                    message = "Hook reactivation timestamp is unavailable; possible Start replay"
                    logging.getLogger(__name__).warning("%s for %s", message, session_id)
                    return {"error": "lifecycle", "message": message}
            if any(item.source_identity for item in existing.activations):
                stale_source = source_identity is not None and any(
                    item.source_identity == source_identity
                    and (latest is None or latest.source_identity != source_identity)
                    for item in existing.activations
                )
                # A qualified retained writer runs outside the native's process
                # ancestry, so it can only attach to the still-open activation.
                retained_attach = (
                    source_identity is None and retained_record_writer.active()
                    and latest is not None and latest.source_identity is not None
                    and latest.ended_at is None
                )
                if (source_identity is None and not retained_attach) or stale_source:
                    message = "Registration source is unavailable or superseded"
                    logging.getLogger(__name__).warning("%s for %s", message, session_id)
                    return {"error": "lifecycle", "message": message}
        event_at = started_at or tracking._now_iso()
        transition_at = _utc_iso(
            event_at,
            naive_domain="utc" if started_at is not None and source.startswith("hook") else "local",
        )
        observed_at = recorded_at or tracking._now_iso()
        lifecycle._ensure_head_ledger(record)
        self_session_ref = claims.format_claim_ref(
            record.execution_machine, record.repo, record.worktree_id, session=session_id
        )
        if existing is not None:
            from .session_self_claims import self_claims

            original_claims = self_claims(record, session_id)
            if len(original_claims) == 1:
                self_session_ref = original_claims[0].ref
        claims.add_resource_claim(
            record,
            claims.ResourceClaim(
                kind="session",
                ref=self_session_ref,
                created_at=event_at,
                # Finalize latches: a resumed or continuing session records
                # activity at rest instead of reopening the finalized record.
                state=obligations.AT_REST if record.status == "finalized" else obligations.ACTIVE,
                note="live Copilot session",
            ),
            save=False,
        )

        def _link_if_fresh() -> tracking.SessionHandoff | None:
            assert handoff_token is not None
            prior = next(
                (h for h in record.handoffs if h.token == handoff_token), None,
            )
            already_linked = (
                prior is not None
                and prior.state == "linked"
                and prior.successor == session_id
            )
            linked = lifecycle.link_handoff(
                record, handoff_token, session_id, linked_at=event_at, save=False,
            )
            return None if already_linked else linked

        for entry in record.sessions:
            if entry.session_id != session_id:
                continue
            activation_added = _start_session_activation(
                entry, event_at=event_at, recorded_at=observed_at, source=source,
                source_identity=source_identity,
            )
            if pid:
                entry.pid = pid
            if pane_id:
                entry.pane_id = pane_id
            if handoff_token and lifecycle._handoff_state(record, handoff_token) == "cancelled":
                handoff_token = None
            if handoff_token:
                try:
                    linked_handoff = _link_if_fresh()
                except lifecycle.SessionLifecycleError as exc:
                    if activation_added:
                        lifecycle._next_lifecycle_revision(record, session_id)
                    tracking.save_record(record, yaml_path)
                    return {"error": "lifecycle", "message": str(exc)}
                if activation_added and linked_handoff is None:
                    lifecycle._next_lifecycle_revision(record, session_id)
                tracking.save_record(record, yaml_path)
                session_liveness.clear_session_non_interactive_prompt(session_id)
                if linked_handoff is not None:
                    assert linked_handoff.successor is not None
                    lifecycle.record_pr_claims_reassigned(
                        record,
                        predecessor_session_id=linked_handoff.predecessor,
                        successor_session_id=linked_handoff.successor,
                        note="context-handoff linked",
                    )
                return {
                    "ok": True,
                    "linked_handoff": (
                        dataclasses.asdict(linked_handoff)
                        if linked_handoff is not None else None
                    ),
                }
            current_head = record.resolved_head_session
            vacant_claim = current_head is None and (
                entry.state == "active"
                or (
                    entry.state == "yielded"
                    and (
                        not record.head_transitions
                        or record.head_transitions[-1].session_id == session_id
                    )
                )
            )
            reclaim_claim = (
                current_head is not None
                and current_head != session_id
                and (
                    entry.state in ("active", "yielded", "handed-off")
                    or source in ("bind", "hook:resume")
                )
                and _head_is_replaced(
                    record, current_head, session_id, pane_id=pane_id, evidence=evidence,
                    source=source, activation_added=activation_added, event_at=event_at,
                    started_at_explicit=started_at is not None,
                )
            )
            if (
                not candidate_token
                and (vacant_claim or reclaim_claim)
                and (
                    source == "bind"
                    or lifecycle._pending_handoffs_all_from_yielded(record)
                )
            ):
                # A session reclaiming its OWN prior "yielded" state (it opened
                # a handoff that was never formally linked to a successor) is
                # a supported recovery, not a bug: flip it back to "active" as
                # part of the same rebind that cancels its stale pending
                # handoff(s). This loop only ever reaches the entry matching
                # `session_id` (the registering session itself), so this can
                # never let an unrelated session reclaim another session's
                # yielded state. The raw-latest-head-transition check mirrors
                # `cancel_handoff`'s `predecessor_is_latest_head` guard: without
                # it, an OLDER yielded session could steal head back from a
                # NEWER yielded lineage -- `resolved_head_session` deliberately
                # hides every yielded session, so a genuinely newer head that
                # has since yielded its own handoff would also read as "no
                # head" here. That guard doesn't apply to a replaced head.
                if entry.state != "active":
                    entry.state = "active"
                lifecycle._cancel_pending_handoffs(record)
                lifecycle._append_head_transition(
                    record, session_id,
                    reason="reclaim" if reclaim_claim and not vacant_claim else "rebind",
                    at=transition_at,
                )
            elif activation_added:
                lifecycle._next_lifecycle_revision(record, session_id)
            tracking.save_record(record, yaml_path)
            session_liveness.clear_session_non_interactive_prompt(session_id)
            return {"ok": True, "linked_handoff": None}

        current_head = record.resolved_head_session
        replaced_head = _head_is_replaced(
            record, current_head, session_id, pane_id=pane_id, evidence=evidence,
            source=source, activation_added=True, event_at=event_at,
            started_at_explicit=started_at is not None,
        )
        had_active_head = current_head is not None and not replaced_head
        new_entry = tracking.SessionEntry(
            session_id=session_id,
            started_at=event_at,
            pid=pid,
            pane_id=pane_id,
            activations=[
                tracking.SessionActivation(
                    ordinal=1,
                    started_at=event_at,
                    start_recorded_at=observed_at,
                    start_source=source,
                    source_identity=source_identity,
                )
            ],
        )
        record.sessions.append(new_entry)
        lifecycle._next_lifecycle_revision(record, session_id)
        if initial_projection and record.controller_for_session(session_id) is None:
            initial_sessions = set(
                getattr(record, "_session_projection_initial_registration", set())
            )
            initial_sessions.add(session_id)
            setattr(record, "_session_projection_initial_registration", initial_sessions)
        linked_handoff = None
        if handoff_token and lifecycle._handoff_state(record, handoff_token) == "cancelled":
            handoff_token = None
        if handoff_token:
            try:
                linked_handoff = _link_if_fresh()
            except lifecycle.SessionLifecycleError as exc:
                tracking.save_record(record, yaml_path)
                return {"error": "lifecycle", "message": str(exc)}
        elif not candidate_token and not had_active_head and (
            source == "bind" or lifecycle._pending_handoffs_all_from_yielded(record)
        ):
            lifecycle._cancel_pending_handoffs(record)
            lifecycle._append_head_transition(
                record,
                session_id,
                reason=(
                    "reclaim" if replaced_head
                    else "rebind" if source == "bind" else "initial"
                ),
                at=transition_at,
            )
        tracking.save_record(record, yaml_path)
        session_liveness.clear_session_non_interactive_prompt(session_id)
        if linked_handoff is not None:
            assert linked_handoff.successor is not None
            lifecycle.record_pr_claims_reassigned(
                record,
                predecessor_session_id=linked_handoff.predecessor,
                successor_session_id=linked_handoff.successor,
                note="context-handoff linked",
            )
        return {
            "ok": True,
            "linked_handoff": (
                dataclasses.asdict(linked_handoff) if linked_handoff is not None else None
            ),
        }


tracking_write.register_verb("session_register", apply_session_register, version=3)
