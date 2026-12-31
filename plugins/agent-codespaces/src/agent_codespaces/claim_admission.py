"""Claim admission and rollback within the lease broker's target exclusion."""
from __future__ import annotations

import os
import time
from typing import cast

from . import coordination, lease


def _hold(codespace: str) -> lease.DeployHold | None:
    return cast(
        "lease.DeployHold | None",
        lease._read_live_records(
            lease._DEPLOY_HOLDS_FILE, lease.DeployHold, lease.DEPLOY_HOLD_TTL,
        ).get(codespace),
    )


def _held_error(codespace: str, hold: lease.DeployHold) -> lease.ClaimAdmissionRejected:
    return lease.ClaimAdmissionRejected(
        f"CodeSpace '{codespace}' is unavailable while provider "
        f"{hold.operation} is in progress",
    )


def _valid_fencing_token(token: str) -> bool:
    return (
        len(token) in (40, 64)
        and all(character in "0123456789abcdef" for character in token)
    )


def _own_claim_conflict_detail(
    codespace: str, res: coordination.L2Result, holder_ref: str,
) -> str:
    inspect_hint = f"agent-worktrees lease inspect codespace {codespace}"
    if res.state == "leased" and res.live is False:
        if lease._same_holder_ref(res.holder, holder_ref):
            return (
                f"Shared lease for '{codespace}' expired under the same holder with a "
                f"mismatched fencing token; inspect `{inspect_hint}` before reconciling"
            )
        if res.holder:
            return (
                f"Shared lease for '{codespace}' expired under another holder "
                f"('{res.holder}'); inspect `{inspect_hint}` before reconciling"
            )
        return (
            f"Shared lease for '{codespace}' expired and its owner could not be confirmed; "
            f"inspect `{inspect_hint}` before reconciling"
        )
    if res.state == "released":
        return (
            f"Shared lease for '{codespace}' was already released while this local claim "
            f"remained active; inspect `{inspect_hint}` before reconciling"
        )
    return (
        f"Shared lease renewal for '{codespace}' conflicted and current shared ownership "
        f"could not be confirmed; inspect `{inspect_hint}` before reconciling"
    )


def _check_owner(
    codespace: str,
    held: lease.Lease | None,
    owner: str,
    force: bool,
    active: set[str] | None,
) -> bool:
    if held is None or lease._claim_owner(held) == owner:
        return False
    from .driving_worktrees import same_worktree_family

    holder = lease._claim_owner(held)
    family = same_worktree_family(holder, owner)
    if lease._worktree_alive(holder, active) and not force and not family:
        raise lease.ClaimConflict(codespace, holder, held.host, held.pid)
    return family


def admit_claim(
    codespace: str,
    owner: str,
    *,
    force: bool,
    ttl: float,
    active: set[str] | None,
    holder_ref: str | None,
    coordinate: bool,
    preflight_result: coordination.PreflightResult | None,
    journal: bool,
) -> lease.Lease:
    owner_cwd = owner if owner and os.path.isdir(owner) else None
    with coordination.working_directory(owner_cwd):
        return _admit_claim(
            codespace, owner, force=force, ttl=ttl, active=active,
            holder_ref=holder_ref, coordinate=coordinate,
            preflight_result=preflight_result, journal=journal,
        )


def _admit_claim(
    codespace: str,
    owner: str,
    *,
    force: bool,
    ttl: float,
    active: set[str] | None,
    holder_ref: str | None,
    coordinate: bool,
    preflight_result: coordination.PreflightResult | None,
    journal: bool,
) -> lease.Lease:
    from .worktrees import validate_context

    validate_context()
    if not codespace:
        raise RuntimeError("claim requires a CodeSpace name")
    if not owner:
        raise RuntimeError("claim requires an owner worktree")
    with lease._lease_lock():
        hold = _hold(codespace)
        if hold:
            raise _held_error(codespace, hold)
        peek = lease._read_leases().get(codespace)
        live = peek if peek and not lease._is_stale(peek, ttl) else None
        _check_owner(codespace, live, owner, force, active)

    same_owner = bool(peek and lease._claim_owner(peek) == owner)
    lease_token = ""
    acquired_here = False
    if coordinate and holder_ref:
        prior_token = peek.lease_token if same_owner and peek else ""
        lease_token = prior_token
        renewing = bool(same_owner and prior_token)
        reacquired_expired = False
        if renewing:
            res = coordination.renew(codespace, prior_token)
            if (
                res.conflict
                and res.state == "leased"
                and res.live is False
                and lease._same_holder_ref(res.holder, holder_ref)
                and res.token == prior_token
            ):
                readiness = preflight_result or coordination.preflight(holder_ref)
                if readiness.rejected:
                    raise lease.CoordinationRejected(f"{readiness.code}: {readiness.detail}")
                lease.log.info(
                    "Shared lease for '%s' held by '%s' expired without replacement; "
                    "re-acquiring for the matching owner.",
                    codespace, owner,
                )
                res = coordination.acquire(codespace, holder_ref)
                renewing = False
                reacquired_expired = True
        else:
            readiness = preflight_result or coordination.preflight(holder_ref)
            if readiness.rejected:
                raise lease.CoordinationRejected(f"{readiness.code}: {readiness.detail}")
            res = coordination.acquire(codespace, holder_ref)
        if res.ok:
            if reacquired_expired and not _valid_fencing_token(res.token):
                raise lease.ClaimAdmissionRejected(
                    f"Shared lease for '{codespace}' expired and re-acquisition did not "
                    f"confirm a valid fencing token; inspect "
                    f"`agent-worktrees lease inspect codespace {codespace}` before reconciling"
                )
            lease_token = res.token
            acquired_here = not renewing
        elif res.rejected:
            raise lease.CoordinationRejected(res.detail)
        elif reacquired_expired and res.unavailable:
            raise lease.ClaimAdmissionRejected(
                f"Shared lease for '{codespace}' expired and re-acquisition could not be "
                f"confirmed ({res.detail or 'unavailable'}); inspect "
                f"`agent-worktrees lease inspect codespace {codespace}` before retrying"
            )
        elif res.conflict:
            if res.live is not False and lease._same_holder_ref(res.holder, holder_ref):
                lease.log.info(
                    "Re-entrant claim on '%s' by its own owner '%s'; adopting the existing lease.",
                    codespace, owner,
                )
                lease_token = res.token or prior_token
            elif not force:
                held_local = lease._read_leases().get(codespace)
                if held_local is not None and lease._claim_owner(held_local) != owner:
                    raise lease.ClaimConflict(
                        codespace, lease._claim_owner(held_local), held_local.host, held_local.pid,
                    )
                if res.holder and not lease._same_holder_ref(res.holder, holder_ref) and res.live is not False:
                    raise lease.ClaimConflict(
                        codespace, res.holder, "(cross-machine)", 0,
                    )
                if same_owner:
                    raise lease.ClaimAdmissionRejected(
                        _own_claim_conflict_detail(codespace, res, holder_ref),
                    )
                raise lease.ClaimConflict(
                    codespace, res.holder or "(cross-machine)", "(cross-machine)", 0,
                )
            else:
                lease.log.warning(
                    "Forced claim on '%s' over a cross-machine lease conflict (holder='%s'); "
                    "proceeding without the L2 lease.", codespace, res.holder or "?",
                )
                lease_token = ""

    try:
        with lease._lease_lock():
            hold = _hold(codespace)
            records = lease._read_leases()
            if hold:
                # Preserve a rotated original token even if an older writer
                # introduced a hold without joining this target exclusion.
                current = records.get(codespace)
                if (
                    not acquired_here and same_owner and current == peek
                    and current is not None and lease_token
                    and current.lease_token != lease_token
                ):
                    current.lease_token = lease_token
                    lease._write_leases(records)
                raise _held_error(codespace, hold)
            records = lease._prune(records, ttl)
            held = records.get(codespace)
            family = _check_owner(codespace, held, owner, force, active)
            if held and lease._claim_owner(held) != owner:
                lease.log.info(
                    "Taking CodeSpace '%s' claim from '%s' for '%s' (%s)",
                    codespace, lease._claim_owner(held), owner,
                    "forced" if force else "same worktree family" if family else "prior owner gone",
                )
            now = time.time()
            claimed = lease.Lease(
                codespace=codespace, effort="", pid=os.getpid(), host=lease._this_host(),
                acquired_at=held.acquired_at if held and lease._claim_owner(held) == owner else now,
                heartbeat_at=now, worktree=owner, lease_token=lease_token,
            )
            records[codespace] = claimed
            lease._write_leases(records)
    except (lease.ProviderAdmissionError, lease.ClaimConflict) as error:
        if acquired_here and lease_token:
            try:
                returned = coordination.release(codespace, lease_token)
                confirmed = returned is not None and returned.ok
            except Exception:
                confirmed = False
            if not confirmed:
                raise lease.ClaimAdmissionRejected(
                    f"Admission of '{codespace}' was rejected and return of its newly acquired "
                    "shared lease is unconfirmed; reconcile the original acquisition",
                ) from error
        raise
    if journal and holder_ref:
        coordination.journal_obligation(codespace, holder_ref)
    return claimed
