"""Claim admission and rollback within the lease broker's target exclusion."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import os
import sys
import time
from typing import TYPE_CHECKING, cast

from . import coordination, lease

if TYPE_CHECKING:
    from .lease import Lease

_REMOTE_MUTATION_HOOK: ContextVar[Callable[[], None] | None] = ContextVar(
    "agent_codespaces_remote_mutation_hook", default=None,
)


@contextmanager
def remote_mutation_scope(hook: Callable[[], None] | None) -> Iterator[None]:
    """Bind a callback invoked right before any remote CodeSpace write."""
    token = _REMOTE_MUTATION_HOOK.set(hook)
    try:
        yield
    finally:
        _REMOTE_MUTATION_HOOK.reset(token)


def note_remote_mutation() -> None:
    """Signal that a remote CodeSpace write is about to be attempted."""
    hook = _REMOTE_MUTATION_HOOK.get()
    if hook is not None:
        hook()


@dataclass(frozen=True)
class ClaimReceipt:
    """Receipt for one claim admission, distinguishing fresh vs existing custody."""

    lease: Lease
    created_local: bool
    acquired_l2: bool
    prior_lease: Lease | None = None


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


_ALIAS_VERIFY_TIMEOUT = 10.0


def _check_owner(
    codespace: str,
    held: lease.Lease | None,
    owner: str,
    force: bool,
    active: set[str] | None,
) -> bool:
    if held is None or lease._same_owner(lease._claim_owner(held), owner):
        return False
    from .driving_worktrees import same_worktree_family

    holder = lease._claim_owner(held)
    family = same_worktree_family(holder, owner)
    if lease._worktree_alive(holder, active) and not force and not family:
        raise lease.ClaimConflict(codespace, holder, held.host, held.pid)
    return family


def _can_verify_same_holder_alias(
    held: lease.Lease | None,
    *,
    force: bool,
    coordinate: bool,
    holder_ref: str | None,
) -> bool:
    return bool(
        held is not None
        and not force
        and coordinate
        and holder_ref
        and held.host == lease._this_host()
        and _valid_fencing_token(held.lease_token)
    )


def _owner_matches_holder_ref(owner: str, holder_ref: str) -> bool:
    """Confirm ``owner`` is the authoritative local worktree for ``holder_ref``."""
    parts = holder_ref.split("#", 1)[0].split("/")
    if len(parts) != 3 or any(not part for part in parts):
        return False
    if not os.path.isabs(owner) or not os.path.isdir(owner):
        return False
    resolved_ref = coordination.owner_ref()
    if not lease._same_holder_ref(resolved_ref, holder_ref):
        return False
    resolved_dir = coordination.owner_worktree_dir()
    return lease._same_owner(resolved_dir, owner)


def _renew_verified_same_holder_alias(
    codespace: str,
    held: lease.Lease,
    owner: str,
    holder_ref: str,
) -> str:
    """Confirm via read-only L2 inspect + owner binding, then CAS-renew.

    Runs outside ``_lease_lock()`` (under ``claim_guard``). Only the
    non-mutating ``inspect`` and owner-ref checks use ``_ALIAS_VERIFY_TIMEOUT``;
    the mutating CAS ``renew`` keeps the standard coordination timeout so a
    slow Git-ref push is not truncated mid-rotation.
    """
    holder = lease._claim_owner(held)
    with coordination.bounded_timeout(_ALIAS_VERIFY_TIMEOUT):
        if not _owner_matches_holder_ref(owner, holder_ref):
            raise lease.ClaimConflict(codespace, holder, held.host, held.pid)
        shared = coordination.inspect(codespace)
    if not (
        isinstance(shared, dict)
        and shared.get("state") == "leased"
        and shared.get("live") is True
        and shared.get("token") == held.lease_token
        and lease._same_holder_ref(shared.get("holder"), holder_ref)
    ):
        raise lease.ClaimConflict(codespace, holder, held.host, held.pid)
    res = coordination.renew(codespace, held.lease_token)
    if res.rejected:
        raise lease.CoordinationRejected(res.detail)
    if not res.ok or not _valid_fencing_token(res.token):
        raise lease.ClaimAdmissionRejected(
            f"Shared lease renewal for '{codespace}' could not confirm same-holder "
            f"alias continuation; inspect `agent-worktrees lease inspect codespace "
            f"{codespace}` before reconciling",
        )
    return res.token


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
    return admit_claim_with_receipt(
        codespace, owner, force=force, ttl=ttl, active=active,
        holder_ref=holder_ref, coordinate=coordinate,
        preflight_result=preflight_result, journal=journal,
    ).lease


def admit_claim_with_receipt(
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
) -> ClaimReceipt:
    owner_cwd = owner if owner and os.path.isdir(owner) else None
    with coordination.working_directory(owner_cwd):
        return _admit_claim_with_receipt(
            codespace, owner, force=force, ttl=ttl, active=active,
            holder_ref=holder_ref, coordinate=coordinate,
            preflight_result=preflight_result, journal=journal,
        )


def _admit_claim_with_receipt(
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
) -> ClaimReceipt:
    from .worktrees import validate_context

    validate_context()
    if not codespace:
        raise RuntimeError("claim requires a CodeSpace name")
    if not owner:
        raise RuntimeError("claim requires an owner worktree")
    alias_candidate: lease.Lease | None = None
    with lease._lease_lock():
        hold = _hold(codespace)
        if hold:
            raise _held_error(codespace, hold)
        peek = lease._read_leases().get(codespace)
        live = peek if peek and not lease._is_stale(peek, ttl) else None
        try:
            _check_owner(codespace, live, owner, force, active)
        except lease.ClaimConflict:
            if not _can_verify_same_holder_alias(
                live, force=force, coordinate=coordinate, holder_ref=holder_ref,
            ):
                raise
            alias_candidate = live

    verified_alias = False
    same_owner = bool(peek and lease._same_owner(lease._claim_owner(peek), owner))
    lease_token = ""
    acquired_here = False
    if alias_candidate is not None:
        assert holder_ref is not None
        lease_token = _renew_verified_same_holder_alias(
            codespace, alias_candidate, owner, holder_ref,
        )
        verified_alias = True
        same_owner = True
    elif coordinate and holder_ref:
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
                if held_local is not None and not lease._same_owner(lease._claim_owner(held_local), owner):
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

    created_local = False
    prior_held: lease.Lease | None = None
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
            raw_held = records.get(codespace)
            records = lease._prune(records, ttl)
            held = records.get(codespace)
            prior_held = raw_held if verified_alias else held
            now = time.time()
            if verified_alias:
                if raw_held != alias_candidate:
                    raise lease.ClaimAdmissionRejected(
                        f"Local ownership of '{codespace}' changed during claim verification; "
                        "current claim is retained",
                    )
                assert alias_candidate is not None
                lease.log.info(
                    "Adopting same-holder CodeSpace '%s' claim from '%s' for '%s' "
                    "(verified shared lease)",
                    codespace, lease._claim_owner(alias_candidate), owner,
                )
                acquired_at = alias_candidate.acquired_at
                created_local = False
            else:
                family = _check_owner(codespace, held, owner, force, active)
                existing_live_same = bool(
                    live is not None
                    and raw_held == live
                    and lease._same_owner(lease._claim_owner(live), owner)
                )
                held_same = bool(held and lease._same_owner(lease._claim_owner(held), owner))
                if held and not held_same:
                    lease.log.info(
                        "Taking CodeSpace '%s' claim from '%s' for '%s' (%s)",
                        codespace, lease._claim_owner(held), owner,
                        "forced" if force else "same worktree family" if family else "prior owner gone",
                    )
                acquired_at = (
                    held.acquired_at if held and held_same
                    else live.acquired_at if existing_live_same and live is not None
                    else now
                )
                created_local = (
                    not (existing_live_same and live is not None and bool(live.worktree))
                    and (held is None or not held.worktree)
                )
            claimed = lease.Lease(
                codespace=codespace, effort="", pid=os.getpid(), host=lease._this_host(),
                acquired_at=acquired_at,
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
    receipt = ClaimReceipt(
        lease=claimed,
        created_local=created_local,
        acquired_l2=acquired_here,
        prior_lease=prior_held,
    )
    if journal and holder_ref:
        try:
            coordination.journal_obligation(codespace, holder_ref)
        except BaseException:
            _rollback_fresh_connect_claim_unguarded(
                codespace, receipt, holder_ref,
            )
            raise
    return receipt


@lease._serialized()
def claim_with_receipt(
    codespace: str,
    owner: str,
    *,
    force: bool = False,
    ttl: float = lease.DEFAULT_TTL,
    active: set[str] | None = None,
    holder_ref: str | None = None,
    coordinate: bool = True,
    preflight_result: coordination.PreflightResult | None = None,
    journal: bool = False,
) -> ClaimReceipt:
    """Acquire or refresh an exclusive claim and return its admission receipt."""
    try:
        return admit_claim_with_receipt(
            codespace, owner, force=force, ttl=ttl, active=active,
            holder_ref=holder_ref, coordinate=coordinate,
            preflight_result=preflight_result, journal=journal,
        )
    except lease.CoordinationRejected:
        raise
    except lease.ProviderAdmissionError as error:
        raise lease.ClaimAdmissionRejected(str(error)) from error


def claim_for_connect_with_receipt(
    codespace: str,
    *,
    force: bool = False,
    effort: str | None = None,
    session_id: str | None = None,
) -> tuple[str | None, ClaimReceipt | None]:
    """Resolve the caller's worktree, take the claim, and return a rollback receipt."""
    fence_holder_ref = coordination.owner_ref(session_id=session_id)
    if os.environ.get("AGENT_CODESPACES_DISABLE_CLAIM"):
        return fence_holder_ref, None
    claim_owner = lease.resolve_owner_worktree(explicit=effort, session_id=session_id)
    if not claim_owner:
        if fence_holder_ref:
            readiness = coordination.preflight(fence_holder_ref)
            if readiness.rejected:
                raise lease.CoordinationRejected(
                    f"{readiness.code}: {readiness.detail}"
                )
        return fence_holder_ref, None
    if lease.claim is lease._DEFAULT_CLAIM:
        receipt = claim_with_receipt(
            codespace, claim_owner, force=force,
            active=lease.active_worktree_ids(), holder_ref=fence_holder_ref,
            journal=True,
        )
        return fence_holder_ref, receipt
    lease.claim(
        codespace, claim_owner, force=force,
        active=lease.active_worktree_ids(), holder_ref=fence_holder_ref,
        journal=True,
    )
    return fence_holder_ref, None


def acquire_connect_claim(
    codespace: str,
    *,
    force: bool = False,
    effort: str | None = None,
    session_id: str | None = None,
    busy_exit: int = 75,
    coordination_exit: int = 78,
) -> tuple[int | None, str | None, ClaimReceipt | None]:
    """Run ``claim_for_connect`` with standard telemetry and CLI error reporting."""
    from . import consumer_telemetry as ct
    from ._peer_launch import ContextRefused

    started = ct.clock()
    holder_ref = None
    receipt = None
    try:
        if lease.claim_for_connect is lease._DEFAULT_CLAIM_FOR_CONNECT:
            holder_ref, receipt = claim_for_connect_with_receipt(
                codespace, force=force, effort=effort, session_id=session_id,
            )
        else:
            holder_ref = lease.claim_for_connect(
                codespace, force=force, effort=effort, session_id=session_id,
            )
    except lease.ClaimConflict as exc:
        ct.note("claim", "failure", "claim_busy", started=started)
        print(
            f"[BUSY] {exc}\n"
            f"       A CodeSpace is fronted by a single bridge, so a second "
            f"worktree cannot drive it concurrently. Options:\n"
            f"       - let the owner finish, or dispatch to a different "
            f"CodeSpace; or\n"
            f"       - take over with --force-claim (evicts the current "
            f"owner's claim -- its in-flight work may be disrupted).",
            file=sys.stderr,
        )
        return busy_exit, None, None
    except (lease.CoordinationRejected, ContextRefused) as exc:
        ct.note(
            "claim", "failure",
            "lease_conflict" if isinstance(exc, lease.CoordinationRejected) else "other",
            started=started,
        )
        print(
            f"[BLOCKED] CodeSpace claim requires durable coordination: {exc}",
            file=sys.stderr,
        )
        return coordination_exit, None, None
    except RuntimeError as exc:
        ct.note("claim", "failure", "other", started=started)
        print(f"[WARN] CodeSpace claim skipped: {exc}", file=sys.stderr)
        return None, None, None
    ct.note("claim", "success", "force_claimed" if force else "none", started=started)
    return None, holder_ref, receipt


def is_rollback_eligible(receipt: ClaimReceipt | None) -> bool:
    """True when ``receipt`` proves fresh custody eligible for pre-remote rollback."""
    if receipt is None or not receipt.created_local:
        return False
    if receipt.lease.lease_token and not receipt.acquired_l2:
        return False
    return True


def _tokenless_obligation_cleared(codespace: str, holder_ref: str) -> bool:
    """Confirm a tokenless obligation is settled, released, or absent on the ledger."""
    if coordination.settle_obligation(
        codespace, holder_ref, released=True, confirmed=True,
    ):
        return True
    from .driving_worktrees import _qualified_claim_states

    try:
        states = _qualified_claim_states(holder_ref)
    except Exception:
        return False
    return states.get(codespace) not in ("active", "at-rest")


def _rollback_fresh_connect_claim_unguarded(
    codespace: str,
    receipt: ClaimReceipt | None,
    holder_ref: str | None = None,
    *,
    timeout: float = 10.0,
) -> bool:
    """Roll back eligible fresh custody when ``claim_guard(codespace)`` is already held."""
    if not is_rollback_eligible(receipt):
        return False
    assert receipt is not None
    from . import claim_return

    owner = receipt.lease.worktree
    try:
        with coordination.bounded_timeout(timeout):
            if not receipt.lease.lease_token and holder_ref:
                with lease._lease_lock():
                    current = lease._read_records(
                        lease.LEASE_FILE, lease.Lease, fail_closed=True,
                    ).get(codespace)
                if current != receipt.lease:
                    return False
                if not _tokenless_obligation_cleared(codespace, holder_ref):
                    lease.log.warning(
                        "Could not confirm obligation settlement for fresh claim on '%s'; "
                        "retaining local custody for retry",
                        codespace,
                    )
                    return False
            released = claim_return._release_claim(
                codespace, owner, receipt.lease,
            )
            if (
                released
                and receipt.prior_lease is not None
                and not receipt.prior_lease.worktree
            ):
                with lease._lease_lock():
                    records = lease._read_records(
                        lease.LEASE_FILE, lease.Lease, fail_closed=True,
                    )
                    if codespace not in records:
                        records[codespace] = receipt.prior_lease
                        lease._write_leases(records)
            return released
    except Exception as exc:
        lease.log.warning(
            "Could not roll back freshly acquired claim on '%s'; retaining custody: %s",
            codespace, exc,
        )
        return False


def rollback_fresh_connect_claim(
    codespace: str,
    receipt: ClaimReceipt | None,
    holder_ref: str | None = None,
    *,
    timeout: float = 10.0,
) -> bool:
    """Roll back only a provably fresh claim acquired before remote setup began.

    Never releases a pre-existing exclusive claim or an adopted shared L2 lease.
    Holds the per-CodeSpace ``claim_guard`` across return, tokenless ledger
    settlement, and optional prior-advisory-borrow restoration so no concurrent
    successor can interleave. Best-effort and timeout-bounded.
    """
    if not is_rollback_eligible(receipt):
        return False
    assert receipt is not None
    from .claim_guard import claim_guard

    owner = receipt.lease.worktree
    owner_cwd = owner if owner and os.path.isdir(owner) else None
    try:
        with (
            claim_guard(codespace),
            coordination.working_directory(owner_cwd),
        ):
            return _rollback_fresh_connect_claim_unguarded(
                codespace, receipt, holder_ref, timeout=timeout,
            )
    except Exception as exc:
        lease.log.warning(
            "Could not roll back freshly acquired claim on '%s'; retaining custody: %s",
            codespace, exc,
        )
        return False
