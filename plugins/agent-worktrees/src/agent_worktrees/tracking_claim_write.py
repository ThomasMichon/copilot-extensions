"""``claim_add``/``claim_release``/``claim_settle`` verbs.

``agent-worktrees-authoritative-daemon`` effort, Phase 3 -- the third
migrated call-site cluster: the outbound resource-claim ledger's three
single-worktree write transactions (``claims add``/``release``/``settle``,
previously inline in ``claims_cli.py``). A "closely related cluster"
landed together, per the effort README's own Phase 3 guidance, mirroring
``tracking_followup_write.py``'s own shape exactly.

**Deliberately excludes** ``claims sweep``/``claims reconcile-at-rest``
(multi-worktree batch operations iterating every local ledger under one
sweep, not a single-worktree transaction) and the cross-machine
``owner_ref`` resolution/deferral path (a CLI-level concern resolved
BEFORE a local ``yaml_path`` is even known -- there is nothing to migrate
when the answer is "deferred to the lease mirror, no local write"). Both
stay call-site-level, migrated (if ever) in a later, narrower slice.

**No cross-project trace-scoping concern here either** (unlike
``status_disposition_write``'s ``status_reported`` event): none of
``claim_added``/``claim_released``/``claim_settled`` are stage-mapped in
``activity.HANDOFF_STAGE_MAP``, so ``activity.log_event`` never reaches
``handoff_trace.append_event`` for any of them.

``agent-worktrees-authoritative-daemon`` effort, Phase 3's fifth cluster
(this same PR) reuses ``apply_claim_settle`` for ``handoff_cutover.py``'s
``_settle_predecessor_session_claim`` repair via the ``skip_if_released``
guard above, rather than registering a new verb for it -- both wrap the
identical ``tracking.settle_resource_claim`` transaction, only differing
in whether an already-``released`` claim is a silent no-op (repair) or
resettled to the requested disposition (the public CLI command, which
also supports settling explicitly TO ``released``).
"""

from __future__ import annotations

import logging
import secrets
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from . import activity, claim_history, claims_binding, obligations, tracking, tracking_claims, tracking_write
from . import exact_task_claim_inventory
from .execution_spaces import ExecutionSpaceError, require_project_record_mutation


def _authority_rejection(record: tracking.WorktreeRecord) -> dict[str, Any] | None:
    try:
        require_project_record_mutation(record)
    except ExecutionSpaceError as exc:
        logging.getLogger(__name__).warning(
            "Rejecting claim mutation for %s: %s", record.worktree_id, exc,
        )
        return {"error": "rejected", "message": str(exc)}
    return None


def _enter_claim_record(stack: ExitStack, path: Path) -> dict[str, Any] | None:
    try:
        stack.enter_context(tracking._RecordLock(path, require_sidecar=True))
    except TimeoutError:
        return {
            "error": "rejected",
            "message": "owner worktree is busy; no claim mutation was applied",
        }
    return None


def apply_claim_add(args: dict[str, Any]) -> dict[str, Any]:
    """Registered as the ``claim_add`` verb. Mirrors the former
    ``claims_cli._claims_add`` transaction (the RecordLock body only -- the
    owner-ref cross-machine resolution/deferral and coordination-readiness
    gate stay in the CLI, resolved before a local ``yaml_path`` is even
    known). Returns ``{"error": "frozen", ...}`` / ``{"error": "rejected",
    ...}`` for an expected rejection -- never raises ``ValueError`` past
    this function, which (2026-09-27 PR review finding) would otherwise be
    swallowed by ``CoalescingServer`` when dispatched via the daemon and
    surface to the CLI as an `AmbiguousWriteOutcome`, turning a
    deterministic, non-mutating validation failure into an apparently
    unknown write outcome."""
    worktree_id = args["worktree_id"]
    yaml_path = Path(args["yaml_path"])
    kind = args["kind"]
    ref = args["ref"]
    note = args.get("note") or ""

    with ExitStack() as stack:
        if rejection := _enter_claim_record(stack, yaml_path):
            return rejection
        record = tracking.load_record(yaml_path)
        if rejection := _authority_rejection(record):
            return rejection
        if record.status in {"finalizing", "orphaned"}:
            return {
                "error": "frozen",
                "message": (
                    f"claims add: owner worktree {worktree_id} is {record.status}; "
                    "creator ownership is frozen and cannot accept new resources"
                ),
            }
        was_finalized = record.status == "finalized"
        claim = tracking_claims.ResourceClaim(
            kind=kind,
            ref=ref,
            created_at=tracking._now_iso(),
            state=obligations.ACTIVE,
            note=note,
        )
        try:
            claim = tracking_claims.add_resource_claim(record, claim, save=False)
        except ValueError as exc:
            # Covers every other rejection `add_resource_claim` itself
            # enforces (e.g. a completed system/bridge record, or a ref
            # collision with a reservation-held claim) -- caught generically
            # rather than duplicating that predicate here, so this verb can
            # never drift from the one place the invariant is enforced.
            return {"error": "rejected", "message": str(exc)}
        if kind == "task":
            try:
                selector = claims_binding.record_selector(record)
            except (OSError, ValueError) as exc:
                return {"error": "rejected", "message": str(exc)}
            if not selector:
                record.creation_nonce = secrets.token_hex(8)
        reopened = was_finalized and record.status == "active"
        # worktree-finality-and-obligations Phase 2: on reopen, surface what
        # the earlier finalize's `release_all_resources` cascade let go --
        # reopening restores the worktree to `active`, never those resources.
        released_by_finalize = list(record.last_finalize_released) if reopened else []
        try:
            binding = claims_binding.for_claim(record, claim)
            tracking.save_record(record, yaml_path)
        except ValueError as exc:
            return {"error": "rejected", "message": str(exc)}

    activity.log_event(
        "claim_added",
        worktree_id=worktree_id,
        kind=kind,
        ref=ref,
        state=obligations.ACTIVE,
        reopened=reopened,
    )
    claim_history.record_event(
        kind=kind, ref=ref, worktree_id=worktree_id, machine=record.execution_machine,
        event="claimed", session_id=args.get("session_id"), project=record.repo,
    )
    return {
        "ok": True,
        "state": obligations.ACTIVE,
        "reopened": reopened,
        "released_by_finalize": [
            {"kind": c.kind, "ref": c.ref, "note": c.note} for c in released_by_finalize
        ],
        **({"claim_binding": binding} if binding else {}),
    }


def _reject_active_deploy_lease_clear(match: tracking_claims.ResourceClaim) -> dict[str, Any] | None:
    if match.kind != "deploy-lease":
        return None
    from plugin_resolve import PromotedLeaseError, active_promoted_footprint_lease

    try:
        active = active_promoted_footprint_lease()
    except (PromotedLeaseError, OSError):
        return {
            "error": "rejected",
            "message": (
                f"cannot clear {match.ref}: unable to verify promoted-footprint lease state; "
                "use `agent-worktrees deploy-lease release`"
            ),
        }
    if active is not None and f"deploy-lease:{active.lease_id}" == match.ref:
        return {
            "error": "rejected",
            "message": (
                f"claim {match.ref} is backed by an active promoted-footprint deploy lease "
                f"(expires {active.expires_at}); run `agent-worktrees deploy-lease release` instead"
            ),
        }
    return None


def apply_claim_release(args: dict[str, Any]) -> dict[str, Any]:
    """Registered as the ``claim_release`` verb."""
    worktree_id = args["worktree_id"]
    yaml_path = Path(args["yaml_path"])
    ref = args["ref"]
    remove = bool(args.get("remove"))

    with ExitStack() as stack:
        if rejection := _enter_claim_record(stack, yaml_path):
            return rejection
        record = tracking.load_record(yaml_path)
        if rejection := _authority_rejection(record):
            return rejection
        match = next((c for c in record.resources if c.ref == ref), None)
        if match is None:
            return {"error": "not_found"}
        if match.has_producer:
            return {"error": "rejected", "message": "producer claims require verified close or accepted handoff"}
        if rejection := _reject_active_deploy_lease_clear(match):
            return rejection
        from . import paired_claims
        try:
            paired_claims.require_clearable(record, ref)
        except ValueError as exc:
            return {"error": "rejected", "message": str(exc)}
        reservation = tracking_claims.claim_handoff_reservation(record, match)
        if reservation:
            return {
                "error": "reserved",
                "message": (
                    f"claim {ref} is reserved by offered handoff bundle "
                    f"{reservation}; accept, decline, or cancel it first"
                ),
            }
        kind = match.kind
        if remove:
            from .resource_producer import task_claim_removal
            stack.enter_context(task_claim_removal(record, ref, yaml_path))
            record.resources = [c for c in record.resources if c.ref != ref]
            action = "removed"
        else:
            match.state = "released"
            action = "released"
        try:
            tracking.save_record(record, yaml_path)
        except ValueError as exc:
            return {"error": "rejected", "message": str(exc)}

    activity.log_event(
        "claim_released", worktree_id=worktree_id, kind=kind, ref=ref, action=action
    )
    claim_history.record_event(
        kind=kind, ref=ref, worktree_id=worktree_id, machine=record.execution_machine,
        event=action, session_id=args.get("session_id"), project=record.repo,
    )
    return {"ok": True, "action": action}


def apply_claim_settle(args: dict[str, Any]) -> dict[str, Any]:
    """Registered as the ``claim_settle`` verb.

    ``skip_if_released`` (default ``False``, preserving the public ``claims
    settle`` CLI command's existing behavior unchanged) is an opt-in guard
    for a best-effort repair caller (``handoff_cutover.py``'s
    ``_settle_predecessor_session_claim``): when set and the matched claim
    is already ``released``, this returns a silent ``{"ok": True, "skipped":
    "released"}`` no-op instead of settling it, so a ``deregister_session``
    that raced ahead and released the claim first is never resurrected back
    to another disposition (mirrors ``finalize.py``'s
    ``_settle_current_session_claim`` guard). Checked BEFORE the
    reservation check below (2026-09-27 PR review finding) so a released
    claim that still carries a stale reservation still silently no-ops --
    the old inline repair never reached a reservation check once a claim
    was already released, and reordering this after it would surface a
    spurious ``{"error": "reserved"}`` instead. Must run inside this same
    locked transaction, not at the caller -- checking then dispatching as
    two separate steps would reopen exactly the race this guards against.

    Always hard-requires the sidecar (2026-09-27 PR review findings): the
    pre-migration inline repair's own OUTER ``_RecordLock`` degraded on
    contention, but its final ``tracking.save_record`` call already
    hard-required the sidecar internally (``save_record`` never accepted a
    softer policy) -- so on real contention the old code's net effect was
    ALWAYS to fail the write and let it fall through to this repair's own
    best-effort ``contextlib.suppress(Exception)``, never to persist a
    stale in-memory snapshot without cross-process exclusion. Matching
    that net effect here (rather than genuinely degrading) avoids silently
    resurrecting an already-``released`` claim if a concurrent
    ``deregister_session`` released it between this verb's own load and
    save.
    """
    worktree_id = args["worktree_id"]
    yaml_path = Path(args["yaml_path"])
    ref = args["ref"]
    disposition = args["disposition"]
    skip_if_released = bool(args.get("skip_if_released"))
    release_if_held = args.get("release_if_held", False)
    if type(release_if_held) is not bool:
        return {"error": "rejected", "message": "conditional release selection must be boolean"}

    with ExitStack() as stack:
        if rejection := _enter_claim_record(stack, yaml_path):
            return rejection
        record = tracking.load_record(yaml_path)
        if rejection := _authority_rejection(record):
            return rejection
        match = next((c for c in record.resources if c.ref == ref), None)
        pins = tuple(args.get(key) for key in (
            "expected_record_nonce", "expected_claim_nonce", "expected_kind",
        ))
        if release_if_held and (
            not all(pins) or pins[2] != "task" or disposition != obligations.RELEASED
            or not exact_task_claim_inventory.is_waiter_ref(ref)
        ):
            return {"error": "rejected", "message": "conditional release requires exact waiter pins"}
        if any(pin is not None for pin in pins):
            try:
                selector = claims_binding.record_selector(record)
            except (OSError, ValueError) as exc:
                return {"error": "rejected", "message": str(exc)}
            if (
                not all(isinstance(pin, str) and pin for pin in pins)
                or selector != pins[0]
                or match is None or match.claim_nonce != pins[1] or match.kind != pins[2]
                or match.metadata_opaque
            ):
                return {"error": "rejected", "message": "creator claim binding no longer matches"}
            if pins[2] == "task" and any(
                handoff.token == ref and handoff.state == "pending" and handoff.candidate is not None
                for handoff in record.handoffs
            ):
                return {"error": "rejected", "message": "creator handoff has an associated successor candidate"}
        if match is not None and match.has_producer:
            return {"error": "rejected", "message": "producer claims require verified close or accepted handoff"}
        if release_if_held and match is not None:
            if match.state == obligations.RELEASED:
                return {"ok": True, "skipped": "released"}
            if match.state not in {obligations.ACTIVE, obligations.AT_REST}:
                return {"error": "rejected", "message": "exact task claim is no longer held"}
        if match is not None and disposition != obligations.ACTIVE:
            if rejection := _reject_active_deploy_lease_clear(match):
                return rejection
        if skip_if_released and match is not None and match.state == "released":
            return {"ok": True, "skipped": "released"}
        reservation = (
            tracking_claims.claim_handoff_reservation(record, match) if match is not None else ""
        )
        if reservation:
            return {
                "error": "reserved",
                "message": (
                    f"claim {ref} is reserved by offered handoff bundle "
                    f"{reservation}; accept, decline, or cancel it first"
                ),
            }
        try:
            settled = tracking_claims.settle_resource_claim(record, ref, disposition, save=False)
        except ValueError as exc:
            return {"error": "rejected", "message": str(exc)}
        if settled is None:
            return {"error": "not_found"}
        if release_if_held:
            stack.enter_context(exact_task_claim_inventory.require_unique_on_save(yaml_path, ref))
        try:
            tracking.save_record(record, yaml_path)
        except ValueError as exc:
            return {"error": "rejected", "message": str(exc)}

    activity.log_event(
        "claim_settled", worktree_id=worktree_id, kind=settled.kind, ref=ref,
        disposition=disposition,
    )
    claim_history.record_event(
        kind=settled.kind, ref=ref, worktree_id=worktree_id, machine=record.execution_machine,
        event="settled", note=disposition, session_id=args.get("session_id"),
        project=record.repo,
    )
    return {"ok": True, "kind": settled.kind, "disposition": disposition}


def apply_claim_bind(args: dict[str, Any]) -> dict[str, Any]:
    """Explicitly qualify one existing task claim without reactivating it."""
    path = Path(args["yaml_path"])
    with ExitStack() as stack:
        if rejection := _enter_claim_record(stack, path):
            return rejection
        record = tracking.load_record(path)
        if rejection := _authority_rejection(record):
            return rejection
        claim = next((claim for claim in record.resources if claim.ref == args["ref"]), None)
        if (
            claim is None or claim.kind != "task" or claim.has_producer or claim.metadata_opaque
            or tracking_claims.claim_handoff_reservation(record, claim)
            or record.status in {"finalizing", "orphaned"}
        ):
            return {"error": "rejected", "message": "creator task claim cannot be qualified"}
        try:
            selector = claims_binding.record_selector(record)
        except (OSError, ValueError) as exc:
            return {"error": "rejected", "message": str(exc)}
        if not selector:
            record.creation_nonce = secrets.token_hex(8)
        claim.claim_nonce = claim.claim_nonce or secrets.token_hex(16)
        try:
            binding = claims_binding.for_claim(record, claim)
            tracking.save_record(record, path)
        except ValueError as exc:
            return {"error": "rejected", "message": str(exc)}
        return {"ok": True, "claim_binding": binding}


tracking_write.register_verb("claim_bind", apply_claim_bind)
tracking_write.register_verb("claim_add", apply_claim_add, version=6)
tracking_write.register_verb("claim_release", apply_claim_release, version=6)
tracking_write.register_verb("claim_settle", apply_claim_settle, version=7)
