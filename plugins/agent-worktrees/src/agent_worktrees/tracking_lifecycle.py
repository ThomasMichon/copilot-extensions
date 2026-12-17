from __future__ import annotations

import secrets
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from . import tracking
    from .tracking import HeadTransition, SessionHandoff, WorktreeRecord
    from .receiving_allocation import ReceivingAllocation
    from .worktree_machine_identity import WorktreeMachineIdentity


def _tracking() -> Any:
    from . import tracking as tracking_mod

    return tracking_mod


class SessionLifecycleError(ValueError):
    """Raised when a session transition violates identity or lifecycle authority."""


def yielded_head_session(record: tracking.WorktreeRecord) -> str | None:
    """The latest head when it yielded to a handoff no successor linked here.

    ``resolved_head_session`` hides it so the next registration can claim head,
    but until one does (e.g. the handoff was consumed from another checkout) it
    is still the worktree's resumable session; without it a Resume starts a
    blank session.
    """
    latest = record.replayed_head_transition
    if latest is None or not latest.session_id:
        return None
    entry = record.session_entry(latest.session_id)
    return latest.session_id if entry is not None and entry.state == "yielded" else None


def listing_head_session(record: tracking.WorktreeRecord, row: dict[str, Any]) -> str | None:
    """The head a worktree listing shows: the resolved head, else a yielded one
    (marked ``head_yielded`` on *row*: resumable until a successor registers)."""
    head = getattr(record, "resolved_head_session", None)
    if not head and (head := yielded_head_session(record)):
        row["head_yielded"] = True
    return head


def record_pr_claims_reassigned(
    record: tracking.WorktreeRecord,
    *,
    predecessor_session_id: str,
    successor_session_id: str,
    note: str,
) -> None:
    """Feed an **implicit** PR-claim reassignment into ``claim_history``
    (worktree-claims-transitive-finalization Phase 3b): a context-handoff
    cutover changes "who is actually working this PR right now" for every
    ``pr``-kind claim this worktree holds, without any of ``claim_history``'s
    already-wired explicit claim-verb call sites (``tracking_claim_write.py``
    / ``pr_ops.py`` / ``finalize.py`` / ``claims_cli.py``) ever firing -- the
    claim's ``worktree_id`` never changes, only the acting session does.

    **Call this only after ``record``'s own save is durably confirmed** --
    mirroring every other ``claim_history``-feeding call site
    (``tracking_claim_write.py`` / ``pr_ops.py`` / ``finalize.py``): emitting
    history before a save that could still fail would leave a false
    "reassigned" entry for a handoff link that never actually persisted.
    :func:`link_handoff` calls this itself, right after its own
    ``save_record``, when invoked with its default ``save=True``; a caller
    that instead invokes it with ``save=False`` (deferring the save to its
    own later, single atomic write) owns calling this function itself, once
    that later save has confirmed -- never before.

    Best-effort: never raises, mirroring every other ``claim_history`` caller.
    """
    from . import obligations

    pr_refs = [
        claim.ref for claim in record.resources
        if claim.kind == "pr" and claim.state == obligations.ACTIVE
    ]
    if not pr_refs:
        return
    from . import claim_history

    for ref in pr_refs:
        claim_history.record_event(
            kind="pr",
            ref=ref,
            worktree_id=record.worktree_id,
            machine=record.execution_machine,
            event="reassigned",
            session_id=successor_session_id,
            note=f"{note}: {predecessor_session_id} -> {successor_session_id}",
            project=record.repo,
        )


def _next_lifecycle_revision(
    record: tracking.WorktreeRecord,
    *session_ids: str,
) -> int:
    highest = max((transition.revision for transition in record.head_transitions), default=0)
    record.lifecycle_revision = max(record.lifecycle_revision, highest) + 1
    dirty = set(getattr(record, "_session_projection_dirty", set()))
    for session_id in session_ids:
        entry = record.session_entry(session_id)
        if entry is None:
            continue
        entry.relation_revision = record.lifecycle_revision
        dirty.add(session_id)
    record._session_projection_dirty = dirty
    return record.lifecycle_revision


def _append_head_transition(
    record: tracking.WorktreeRecord,
    session_id: str | None,
    *,
    reason: str,
    handoff_ordinal: int | None = None,
    at: str | None = None,
    related_session_ids: tuple[str, ...] = (),
) -> tracking.HeadTransition:
    tracking = _tracking()
    if session_id is not None and record.session_entry(session_id) is None:
        raise SessionLifecycleError(
            f"session {session_id} is not tracked on worktree {record.worktree_id}"
        )
    prior_head = record.resolved_head_session
    affected = tuple(
        dict.fromkeys(
            session
            for session in (prior_head, session_id, *related_session_ids)
            if session is not None
        )
    )
    transition = tracking.HeadTransition(
        revision=_next_lifecycle_revision(record, *affected),
        session_id=session_id,
        reason=reason,
        at=at or tracking._now_iso(),
        handoff_ordinal=handoff_ordinal,
    )
    record.head_transitions.append(transition)
    record.head_session = session_id
    record.head_revision = transition.revision
    return cast("HeadTransition", transition)


def repair_head_cache(record: tracking.WorktreeRecord) -> bool:
    transition = record.replayed_head_transition
    if transition is None:
        expected = record.resolved_head_session
        if record.head_session is None or record.head_session == expected:
            return False
        _append_head_transition(record, expected, reason="legacy-cache-repair")
        return True
    expected = record.replayed_head_session
    if record.head_session == expected and record.head_revision == transition.revision:
        return False
    record.head_session = expected
    record.head_revision = transition.revision
    return True


def _ensure_head_ledger(record: tracking.WorktreeRecord) -> None:
    if record.head_transitions:
        return
    legacy_head = record.resolved_head_session
    if legacy_head is not None:
        _append_head_transition(record, legacy_head, reason="legacy-import")


def open_handoff(
    record: tracking.WorktreeRecord,
    predecessor_id: str,
    token: str,
    *,
    opened_at: str | None = None,
    save: bool = True,
    live_cutover: bool = False,
) -> tracking.SessionHandoff:
    tracking = _tracking()
    if not token:
        raise SessionLifecycleError("handoff token must not be empty")
    predecessor = record.session_entry(predecessor_id)
    if predecessor is None:
        raise SessionLifecycleError(
            f"predecessor {predecessor_id} is not tracked on worktree {record.worktree_id}"
        )
    for existing in record.handoffs:
        if existing.token != token:
            continue
        if existing.predecessor != predecessor_id:
            raise SessionLifecycleError(
                f"handoff token {token} already belongs to predecessor {existing.predecessor}"
            )
        # A retry may arm live-cutover on an entry first recorded without it
        # (e.g. manual-only, then retried under auto/--force) -- promote
        # False -> True, but never downgrade an already-armed entry.
        if live_cutover and not existing.live_cutover:
            existing.live_cutover = True
            if save:
                tracking.save_record(record)
        return existing
    _ensure_head_ledger(record)
    for existing in record.handoffs:
        if existing.predecessor == predecessor_id and existing.state == "pending":
            existing.state = "cancelled"
    record.handoff_counter = max(
        record.handoff_counter,
        max((handoff.ordinal for handoff in record.handoffs), default=0),
    ) + 1
    handoff = tracking.SessionHandoff(
        ordinal=record.handoff_counter,
        token=token,
        predecessor=predecessor_id,
        state="pending",
        opened_at=opened_at or tracking._now_iso(),
        live_cutover=live_cutover,
    )
    record.handoffs.append(handoff)
    if predecessor.state == "active":
        predecessor.state = "yielded"
    _next_lifecycle_revision(record, predecessor_id)
    if save:
        tracking.save_record(record)
    return cast("SessionHandoff", handoff)


def link_handoff(
    record: tracking.WorktreeRecord,
    token: str,
    successor_id: str,
    *,
    linked_at: str | None = None,
    save: bool = True,
) -> tracking.SessionHandoff:
    tracking = _tracking()
    successor = record.session_entry(successor_id)
    if successor is None:
        raise SessionLifecycleError(
            f"successor {successor_id} is not tracked on worktree {record.worktree_id}"
        )
    if successor.state in tracking._CONCLUDED_SESSION_STATES:
        raise SessionLifecycleError(
            f"successor {successor_id} is already {successor.state}"
        )
    handoff = next((candidate for candidate in record.handoffs if candidate.token == token), None)
    if handoff is None:
        raise SessionLifecycleError(
            f"handoff token {token} is not tracked on worktree {record.worktree_id}"
        )
    if handoff.state == "linked":
        if handoff.successor != successor_id:
            raise SessionLifecycleError(
                f"handoff token {token} is already linked to {handoff.successor}"
            )
        return handoff
    if handoff.state != "pending":
        raise SessionLifecycleError(f"handoff token {token} is {handoff.state}, not pending")
    if handoff.candidate and handoff.candidate != successor_id:
        raise SessionLifecycleError(
            f"handoff token {token} is associated with candidate {handoff.candidate}, not {successor_id}"
        )
    predecessor = record.session_entry(handoff.predecessor)
    if predecessor is None:
        raise SessionLifecycleError(
            f"handoff predecessor {handoff.predecessor} is not tracked on worktree {record.worktree_id}"
        )
    if predecessor.state == "concluded":
        raise SessionLifecycleError(
            f"handoff predecessor {predecessor.session_id} was explicitly concluded"
        )
    if predecessor.successor is not None and predecessor.successor != successor_id:
        raise SessionLifecycleError(
            f"handoff predecessor {predecessor.session_id} already links to {predecessor.successor}"
        )
    if successor.predecessor is not None and successor.predecessor != predecessor.session_id:
        raise SessionLifecycleError(
            f"handoff successor {successor_id} already follows {successor.predecessor}"
        )
    predecessor.state = "handed-off"
    predecessor.successor = successor_id
    successor.state = "active"
    successor.predecessor = predecessor.session_id
    handoff.state = "linked"
    handoff.successor = successor_id
    handoff.linked_at = linked_at or tracking._now_iso()
    _append_head_transition(
        record,
        successor_id,
        reason="handoff-linked",
        handoff_ordinal=handoff.ordinal,
        at=handoff.linked_at,
        related_session_ids=(predecessor.session_id,),
    )
    if save:
        tracking.save_record(record)
        # Safe here only because THIS save just succeeded; a save=False
        # caller must call record_pr_claims_reassigned() itself after its
        # own save confirms (see that function's docstring).
        record_pr_claims_reassigned(
            record,
            predecessor_session_id=predecessor.session_id,
            successor_session_id=successor_id,
            note="context-handoff linked",
        )
    return handoff


def associate_handoff_candidate(
    record: tracking.WorktreeRecord,
    token: str,
    session_id: str,
    *,
    associated_at: str | None = None,
    save: bool = True,
) -> tracking.SessionHandoff:
    tracking = _tracking()
    successor = record.session_entry(session_id)
    if successor is None:
        raise SessionLifecycleError(
            f"candidate {session_id} is not tracked on worktree {record.worktree_id}"
        )
    handoff = next((candidate for candidate in record.handoffs if candidate.token == token), None)
    if handoff is None:
        raise SessionLifecycleError(
            f"handoff token {token} is not tracked on worktree {record.worktree_id}"
        )
    if handoff.state == "linked":
        if handoff.successor != session_id:
            raise SessionLifecycleError(
                f"handoff token {token} is already linked to {handoff.successor}"
            )
        return handoff
    if handoff.state != "pending":
        raise SessionLifecycleError(f"handoff token {token} is {handoff.state}, not pending")
    if handoff.candidate and handoff.candidate != session_id:
        raise SessionLifecycleError(
            f"handoff token {token} already has candidate {handoff.candidate}"
        )
    if handoff.candidate != session_id:
        handoff.candidate = session_id
        handoff.candidate_at = associated_at or tracking._now_iso()
        _next_lifecycle_revision(record)
    if save:
        tracking.save_record(record)
    return handoff


def _cancel_pending_handoffs(record: tracking.WorktreeRecord) -> bool:
    changed = False
    for handoff in record.handoffs:
        if handoff.state == "pending":
            handoff.state = "cancelled"
            changed = True
    return changed


def cancel_handoff(record: tracking.WorktreeRecord, token: str) -> bool:
    """Cancel ONE pending handoff by its exact token (the handoff/task id a
    caller already knows), unlike `_cancel_pending_handoffs`'s
    cancel-everything-pending sweep (a side effect of a NEW session
    registering). This is the targeted primitive an explicit external
    cancellation (context-handoff's `abort`) needs: retiring a handoff before
    consumption must also close ITS OWN ledger entry, not every pending entry
    on the worktree, or a genuinely different in-flight handoff would be
    silently cancelled too. A no-op (returns False) when the token isn't
    found, isn't `pending` (already linked/cancelled), or already has a
    `candidate` associated -- `associate_handoff_candidate()` leaves state
    `pending` while a successor is mid-cutover, so `pending` alone does not
    mean pickup hasn't started; a caller retrying an already-cancelled (or
    already-claimed) abort should see a clean, idempotent no-op, not an
    error, and never a false "cancelled" over an in-flight successor."""
    for handoff in record.handoffs:
        if handoff.token == token and handoff.state == "pending" and handoff.candidate is None:
            handoff.state = "cancelled"
            predecessor = record.session_entry(handoff.predecessor)
            # open_handoff() moved an active predecessor to "yielded" when
            # this handoff was opened. In the normal pre-consumption abort
            # case no successor has taken over, so leaving it "yielded"
            # would strand the worktree permanently headless even though
            # the predecessor is still alive/resumable. Restore it to
            # "active" and record a head transition -- but ONLY when the
            # worktree is genuinely headless right now (no successor since
            # claimed head some other way); never clobber a legitimate
            # newer head.
            #
            # `resolved_head_session is None` alone is not enough:
            # resolved_head_session deliberately hides YIELDED sessions too,
            # so a genuinely newer head that has since yielded its own
            # pending handoff would also read as "no head" -- restoring
            # THIS predecessor would silently overwrite that newer lineage.
            # Require the raw latest head transition to still name this
            # exact predecessor (or that no transition exists at all).
            latest_transition = record.head_transitions[-1] if record.head_transitions else None
            predecessor_is_latest_head = (
                latest_transition is None or latest_transition.session_id == handoff.predecessor
            )
            if (
                predecessor is not None
                and predecessor.state == "yielded"
                and record.resolved_head_session is None
                and predecessor_is_latest_head
            ):
                predecessor.state = "active"
                _append_head_transition(
                    record, handoff.predecessor, reason="handoff-cancelled",
                    handoff_ordinal=handoff.ordinal,
                )
            else:
                # Advance lifecycle_revision (matching open_handoff and the
                # other existing cancellation paths) -- save_record()'s
                # optimistic-concurrency check only preserves newer
                # session/handoff data when the revision increases, so
                # skipping this would let an unrelated writer holding a
                # pre-cancellation snapshot later save with the same
                # revision and silently restore this handoff to pending.
                _next_lifecycle_revision(record, handoff.predecessor)
            return True
    return False


def _handoff_state(record: tracking.WorktreeRecord, token: str) -> str | None:
    handoff = next((handoff for handoff in record.handoffs if handoff.token == token), None)
    return handoff.state if handoff is not None else None


def _pending_handoffs_all_from_yielded(record: tracking.WorktreeRecord) -> bool:
    for handoff in record.pending_handoffs:
        predecessor = record.session_entry(handoff.predecessor)
        if predecessor is None or predecessor.state != "yielded":
            return False
    return True


def set_head_session(
    record: tracking.WorktreeRecord,
    session_id: str,
    *,
    save: bool = True,
) -> None:
    tracking = _tracking()
    entry = record.session_entry(session_id)
    if entry is None or entry.state != "active":
        raise SessionLifecycleError(
            f"session {session_id} is not active; use explicit lifecycle recovery"
        )
    _ensure_head_ledger(record)
    if record.resolved_head_session != session_id:
        _append_head_transition(record, session_id, reason="adopted")
    if save:
        tracking.save_record(record)


def conclude_session(
    record: tracking.WorktreeRecord,
    session_id: str,
    *,
    state: tracking.SessionState = "concluded",
    handoff_token: str | None = None,
    save: bool = True,
) -> None:
    tracking = _tracking()
    if state not in tracking._CONCLUDED_SESSION_STATES:
        raise SessionLifecycleError(
            f"conclude state must be one of {tracking._CONCLUDED_SESSION_STATES}, got {state!r}"
        )
    entry = record.session_entry(session_id)
    if entry is None:
        raise SessionLifecycleError(
            f"session {session_id} is not tracked on worktree {record.worktree_id}"
        )
    current = record.resolved_head_session
    # A yielded head is hidden from resolved_head_session but still owns the
    # latest transition; concluding it must fence that lineage with a
    # null-head transition just like an active head.
    ending_head = current == session_id or yielded_head_session(record) == session_id
    prior_state = entry.state
    _ensure_head_ledger(record)
    entry.state = state
    if state == "handed-off" and handoff_token and not any(
        handoff.predecessor == session_id and handoff.state in ("pending", "linked")
        for handoff in record.handoffs
    ):
        open_handoff(record, session_id, handoff_token, save=False)
    if ending_head:
        pending = next(
            (
                handoff
                for handoff in reversed(record.handoffs)
                if handoff.predecessor == session_id and handoff.state == "pending"
            ),
            None,
        )
        _append_head_transition(
            record,
            None,
            reason=state,
            handoff_ordinal=pending.ordinal if pending else None,
            related_session_ids=(session_id,),
        )
    elif prior_state != state:
        _next_lifecycle_revision(record, session_id)
    if save:
        tracking.save_record(record)


def link_succession(
    record: tracking.WorktreeRecord,
    predecessor_id: str,
    successor_id: str,
    *,
    predecessor_state: tracking.SessionState = "handed-off",
    handoff_token: str | None = None,
    save: bool = True,
) -> None:
    tracking = _tracking()
    pred = record.session_entry(predecessor_id)
    succ = record.session_entry(successor_id)
    if pred is None:
        raise SessionLifecycleError(
            f"predecessor {predecessor_id} is not tracked on worktree {record.worktree_id}"
        )
    if succ is None:
        raise SessionLifecycleError(
            f"successor {successor_id} is not tracked on worktree {record.worktree_id}"
        )
    if predecessor_state == "handed-off":
        token = handoff_token or f"manual-{record.handoff_counter + 1}"
        handoff = open_handoff(record, predecessor_id, token, save=False)
        link_handoff(record, handoff.token, successor_id, save=False)
    else:
        if succ.state in tracking._CONCLUDED_SESSION_STATES:
            # Mirrors `link_handoff`'s equivalent guard: a terminal successor
            # (explicitly handed-off or concluded) must never be resurrected
            # and handed head just because a manual-repair caller named it.
            raise SessionLifecycleError(
                f"successor {successor_id} is already {succ.state}"
            )
        pred.successor = successor_id
        pred.state = predecessor_state
        succ.predecessor = predecessor_id
        if succ.state == "yielded":
            # The successor's own still-pending handoff (the one that made
            # it "yielded") must not survive becoming head here -- an active
            # head that still reports a pending handoff blocks terminal
            # cleanup and could let a later token consumer link a handoff
            # this succession already supersedes.
            _cancel_pending_handoffs(record)
        succ.state = "active"
        _ensure_head_ledger(record)
        _append_head_transition(
            record,
            successor_id,
            reason="succession-linked",
            related_session_ids=(pred.session_id,),
        )
    if save:
        tracking.save_record(record)


def create_new_record(
    worktree_id: str,
    branch: str,
    worktree_path: str,
    repo: str,
    machine: str,
    platform_name: str,
    tracking_path: Path,
    *,
    kind: tracking.WorktreeKind = "session",
    owner: str | None = None,
    interface: tracking.WorktreeInterface | None = None,
    origin: tracking.WorktreeOrigin | None = None,
    dispatch_attempt: tracking.DispatchAttempt | None = None,
    parent_session: str | None = None,
    caller_worktree: str | None = None,
    owner_ref: str | None = None,
    pair_id: str | None = None,
    pair_role: str | None = None,
    pair_ref: str | None = None,
    pair_kind: str | None = None,
    codename: str | None = None,
    codename_source: str | None = None,
    bound_agent: str | None = None,
    sparse_mode: str | None = None,
    sparse_paths: list[str] | None = None,
    model_selection: Any = None,
    pending_seed: str | None = None,
    machine_identity: WorktreeMachineIdentity | None = None,
    receiving_allocation: ReceivingAllocation | None = None,
    creation_nonce: str | None = None,
) -> tracking.WorktreeRecord:
    tracking = _tracking()
    from .tracking_controller_relations import (
        _derive_initial_controller_relations,
        _mark_controller_projection_dirty,
    )

    now = tracking._now_iso()
    normalized_parent_session = parent_session or None
    normalized_caller_worktree = caller_worktree or None
    normalized_owner_ref = owner_ref or None
    normalized_bound_agent = bound_agent if bound_agent and bound_agent.strip() else None
    try:
        controllers, controller_revision = _derive_initial_controller_relations(
            machine=machine_identity.execution_machine if machine_identity is not None else machine,
            project=repo,
            owner_ref=normalized_owner_ref,
            caller_worktree=normalized_caller_worktree,
            parent_session=normalized_parent_session,
            created_at=now,
        )
    except tracking.ControllerRelationError:
        controllers, controller_revision = [], 0
    record = tracking.WorktreeRecord(
        worktree_id=worktree_id,
        branch=branch,
        worktree_path=worktree_path,
        repo=repo,
        machine=machine,
        platform=platform_name,
        machine_identity=machine_identity,
        started_at=now,
        last_resumed_at=now,
        resume_count=0,
        title=None,
        status="active",
        completed_at=None,
        sessions=[],
        kind=kind,
        owner=owner,
        interface=interface,
        origin=origin,
        dispatch_attempt=dispatch_attempt,
        parent_session=normalized_parent_session,
        controller_revision=controller_revision,
        controllers=controllers,
        caller_worktree=normalized_caller_worktree,
        owner_ref=normalized_owner_ref,
        pair_id=pair_id or None,
        pair_role=pair_role or None,
        pair_ref=pair_ref or None,
        pair_kind=pair_kind or None,
        codename=codename or None,
        codename_source=codename_source or None,
        bound_agent=normalized_bound_agent,
        sparse_mode=(sparse_mode.strip() if sparse_mode and sparse_mode.strip() else None),
        sparse_paths=list(sparse_paths) if sparse_paths else [],
        model_selection=model_selection,
        pending_seed=pending_seed or None,
        creation_nonce=creation_nonce if creation_nonce is not None else secrets.token_hex(8),
    )
    _mark_controller_projection_dirty(
        record, *(relation.controller_session_id for relation in controllers)
    )
    from . import claim_history as _reactivated_history
    _reactivated_history.invalidate_worktree_finalized(
        tracking.format_claim_ref(record.execution_machine, repo, worktree_id),
        worktree_id=worktree_id, machine=record.execution_machine, project=repo,
    )
    path = tracking_path / f"{worktree_id}.yaml"
    if receiving_allocation is not None:
        from .execution_spaces import project_record_config
        from .receiving_allocation import ReceivingAllocation, require_record, transaction

        if not isinstance(receiving_allocation, ReceivingAllocation):
            raise ValueError("receiving creation requires an admitted allocation")
        record.receiving_allocation = receiving_allocation.receipt(record)
        record.receiving_allocation_present = True
        require_record(record, project_record_config(record))
        with transaction(path):
            tracking.save_record(record, path)
    else:
        tracking.save_record(record, path)
    return cast("WorktreeRecord", record)


def create_new_record_if_absent(
    worktree_id: str,
    branch: str,
    worktree_path: str,
    repo: str,
    machine: str,
    platform_name: str,
    tracking_path: Path,
    *,
    kind: tracking.WorktreeKind = "session",
    owner: str | None = None,
    interface: tracking.WorktreeInterface | None = None,
    origin: tracking.WorktreeOrigin | None = None,
    checkout_managed: bool = True,
    machine_identity: WorktreeMachineIdentity | None = None,
    machine_identity_factory: Callable[[], WorktreeMachineIdentity | None] | None = None,
    pair_kind: str | None = None,
) -> tuple[tracking.WorktreeRecord, bool]:
    tracking = _tracking()
    path = tracking_path / f"{worktree_id}.yaml"
    tracking_path.mkdir(parents=True, exist_ok=True)
    with tracking._RecordLock(path, require_sidecar=True):
        if path.exists():
            return tracking.load_record(path), False
        if machine_identity_factory is not None:
            if machine_identity is not None:
                raise ValueError("new record identity requires either a value or a factory, not both")
            machine_identity = machine_identity_factory()
            if machine_identity is not None:
                machine = machine_identity.machine
        now = tracking._now_iso()
        record = tracking.WorktreeRecord(
            worktree_id=worktree_id,
            branch=branch,
            worktree_path=worktree_path,
            repo=repo,
            machine=machine,
            platform=platform_name,
            machine_identity=machine_identity,
            started_at=now,
            last_resumed_at=now,
            resume_count=0,
            title=None,
            status="active",
            completed_at=None,
            sessions=[],
            kind=kind,
            owner=owner,
            interface=interface,
            origin=origin,
            checkout_managed=checkout_managed,
            pair_kind=pair_kind or None,
            creation_nonce=secrets.token_hex(8),
        )
        from . import claim_history as _reactivated_history
        _reactivated_history.invalidate_worktree_finalized(
            tracking.format_claim_ref(record.execution_machine, repo, worktree_id),
            worktree_id=worktree_id, machine=record.execution_machine, project=repo,
        )
        tracking._save_record_unlocked(record, path)
    record._loaded_from = path
    tracking._flush_session_projections(record)
    return record, True
