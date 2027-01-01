"""Cross-machine L2 coordination for CodeSpace claims via agent-worktrees leases.

The host-local lease (``lease.py``) gives **same-machine** mutual exclusion
(L1: a JSON file + an exclusive lock). This module adds the **cross-machine L2
authority**: an atomic Git-ref compare-and-swap lease on the CodeSpace, brokered
by ``agent-worktrees lease`` -- agent-codespaces runs in its own venv and never
imports ``agent_worktrees``, so it *shells* the binstub (the same loose-coupling
seam as ``resolve_owner_worktree``).

**Degrade-safe by construction.** When the ``agent-worktrees`` binstub is absent,
older than the versioned coordination preflight, malformed, or otherwise
unavailable, the caller falls back to standalone L1 behavior. A compatible
preflight that explicitly rejects state-root binding blocks before any local
claim or provider work. A definitive lease conflict also blocks.

Holder identity is the qualified ClaimRef (``machine/project/worktree_id
[#session]``) obtained from ``agent-worktrees get owner-ref`` -- the same
identity ``claimant`` liveness resolves, so the fencing token (atomic acquire)
and the holder ref (cross-machine liveness for stale takeover) compose.

New agent-worktrees-owned operations first query the owner's project-scoped
coordination readiness. The lease command then resolves the bound state
repository; an explicit origin can identify that same repository but cannot
bypass a required binding.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import json
import logging
import shutil
import subprocess
from dataclasses import dataclass
from typing import Any

from agent_procutil import no_window_flags

log = logging.getLogger("agent-codespaces")
_RUN_CWD: ContextVar[str | None] = ContextVar("agent_codespaces_coordination_cwd", default=None)
_RUN_TIMEOUT: ContextVar[float | None] = ContextVar(
    "agent_codespaces_coordination_timeout", default=None,
)

#: Exit codes from ``agent-worktrees lease`` (see lease_cli.run_lease).
_EXIT_OK = 0
_EXIT_CONFLICT = 3  # LeaseConflict / LeaseLost
_EXIT_COORDINATION_REJECTED = 5
_PREFLIGHT_VERSION = 1
RELEASED_ONLY_CAPABILITY = "lease-acquire-released-only-v1"
RETURN_PROOF_CAPABILITY = "lease-return-proof-v1"
_PREFLIGHT_REJECTION_CODES = frozenset({
    "knowledge_binding_required",
    "state_root_resolution_failed",
})

#: The resource kind used for CodeSpace leases in the shared namespace.
KIND = "codespace"

#: A SEPARATE git-ref record kind carrying a per-CodeSpace **cleanliness
#: verdict** (venue-pool Phase 3 / codespace-clean-beacon). Distinct from the
#: ``codespace`` exclusion lease so it can describe an **unheld** box (the
#: recycle case): "is all work off-box (nothing uncommitted/unpushed) as of the
#: last agent that left this box?". Published proactively at ssh-disconnect /
#: ``verify`` so the pool can read it **without SSH** and the picker can gate a
#: destructive Recycle on a fresh, known-clean verdict.
KIND_CLEAN = "codespace-clean"

# L2 lease TTL (seconds). Short enough that a crashed holder's grip frees on the
# store's timer without manual cleanup; refreshed by ``heartbeat``. Independent
# of the L1 TTL (which is effort-scoped and much longer).
DEFAULT_L2_TTL = 3600

# Cleanliness-beacon TTL (seconds). Deliberately modest: a stale beacon must NOT
# outlive its trust window and falsely enable a Recycle. A box only becomes
# Recycle-eligible once ``stale`` (unheld + idle past the ~24h threshold), by
# which point a beacon this short has expired -> the pool reads it as ``unknown``
# -> the picker hides Recycle and offers ``Verify`` (a fresh on-demand probe).
# So the passive beacon only auto-enables Recycle for a box retired within this
# window of a clean disconnect; everything else is Verify-gated (safe by
# default). Must stay <= the store's 604800s ceiling.
DEFAULT_CLEAN_TTL = 6 * 3600


@dataclass
class L2Result:
    """Outcome of an L2 (cross-machine) lease operation.

    ``status`` is ``"ok"``, ``"conflict"``, ``"rejected"`` (a compatible
    coordination preflight denied new ownership), or ``"unavailable"``.
    """

    status: str
    token: str = ""
    holder: str = ""
    detail: str = ""
    state: str = ""
    live: bool | None = None

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def conflict(self) -> bool:
        return self.status == "conflict"

    @property
    def unavailable(self) -> bool:
        return self.status == "unavailable"

    @property
    def rejected(self) -> bool:
        return self.status == "rejected"


@dataclass(frozen=True)
class PreflightResult:
    """Versioned optional-peer readiness result."""

    status: str
    code: str = ""
    detail: str = ""
    capabilities: frozenset[str] = frozenset()

    @property
    def ready(self) -> bool:
        return self.status == "ready"

    @property
    def rejected(self) -> bool:
        return self.status == "rejected"

    @property
    def absent(self) -> bool:
        return self.status == "absent"


@dataclass
class L2Lease:
    """A cross-machine L2 lease as seen by a *read-only* pool overlay.

    A projection of one ``agent-worktrees lease`` record onto the fields the
    pool view needs: the CodeSpace ``key``, its cross-machine ``holder``
    (a qualified ClaimRef), whether it is still ``live`` (unexpired, not
    tombstoned), and its ``expires_at`` deadline. Derived, never authoritative
    -- a missing/failed read simply omits the overlay.
    """

    key: str
    holder: str
    live: bool
    expires_at: str = ""
    token: str = ""
    state: str = ""


def _aw() -> str | None:
    return shutil.which("agent-worktrees")  # marketplace-isolation: allow _run uses this only without explicit installation context


def _creationflags() -> int:
    return no_window_flags()


@contextmanager
def working_directory(cwd: str | None) -> Iterator[None]:
    """Scope ``agent-worktrees`` lease/claim probes to an explicit owner checkout."""
    token = _RUN_CWD.set(cwd)
    try:
        yield
    finally:
        _RUN_CWD.reset(token)


@contextmanager
def bounded_timeout(seconds: float | None) -> Iterator[None]:
    """Cap nested ``agent-worktrees`` coordination probes to ``seconds``."""
    token = _RUN_TIMEOUT.set(seconds)
    try:
        yield
    finally:
        _RUN_TIMEOUT.reset(token)


class LeaseTimeoutError(RuntimeError):
    """Raised when a strict lease operation exceeds its subprocess timeout."""


def _run(
    args: list[str], *, timeout: float = 45.0, cwd: str | None = None,
    raise_on_timeout: bool = False,
) -> subprocess.CompletedProcess[str] | None:
    """Run ``agent-worktrees <args>``; return the process, or None if unrunnable."""
    from ._peer_launch import ContextRefused
    from . import worktrees

    effective_cwd = cwd if cwd is not None else _RUN_CWD.get()
    timeout_override = _RUN_TIMEOUT.get()
    effective_timeout = (
        min(timeout, timeout_override) if timeout_override is not None else timeout
    )
    if worktrees.explicit_context():
        try:
            return worktrees.run(*args, timeout=effective_timeout, cwd=effective_cwd)
        except ContextRefused as exc:
            if raise_on_timeout and isinstance(exc.__cause__, subprocess.TimeoutExpired):
                cmd = " ".join(args[:2])
                raise LeaseTimeoutError(
                    f"agent-worktrees {cmd} timed out after {effective_timeout:g}s"
                ) from exc.__cause__
            raise
    aw = _aw()
    if not aw:
        return None
    try:
        return subprocess.run(
            [aw, *args],
            capture_output=True, text=True, timeout=effective_timeout,
            cwd=effective_cwd,
            creationflags=_creationflags(),
        )
    except subprocess.TimeoutExpired as exc:
        log.debug("agent-worktrees %s timed out after %gs", args[:2], effective_timeout)
        if raise_on_timeout:
            cmd = " ".join(args[:2])
            raise LeaseTimeoutError(
                f"agent-worktrees {cmd} timed out after {effective_timeout:g}s"
            ) from exc
        return None
    except Exception as exc:  # binstub vanished / exec error -> unavailable
        log.debug("agent-worktrees %s failed to run: %s", args[:2], exc)
        return None


def owner_worktree_dir(*, session_id: str | None = None) -> str | None:
    """Resolve the authoritative worktree directory for the current scoped cwd."""
    from .worktrees import validate_context

    validate_context()
    args = ["get", "worktree-dir"]
    if session_id:
        args += ["--session-id", session_id]
    proc = _run(args, timeout=10)
    if proc is None or proc.returncode != _EXIT_OK:
        return None
    return proc.stdout.strip() or None


def owner_ref(explicit: str | None = None, session_id: str | None = None) -> str | None:
    """Resolve the qualified ClaimRef holder for the calling worktree.

    Resolution order: an ``explicit`` value wins (e.g. an agent-bridge dispatch
    passing the caller's ref from a daemon); otherwise shell
    ``agent-worktrees get owner-ref`` (cwd-inferred, honoring ``--session-id``).
    Returns None when unresolvable -- the caller then skips L2 (degrade-safe),
    preserving L1-only behavior.
    """
    from .worktrees import validate_context

    validate_context()
    if explicit and explicit.strip():
        return explicit.strip()
    args = ["get", "owner-ref"]
    if session_id:
        args += ["--session-id", session_id]
    proc = _run(args, timeout=10)
    if proc is None or proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _owner_project(holder_ref: str) -> str | None:
    base = (holder_ref or "").split("#", 1)[0]
    parts = base.split("/")
    if len(parts) != 3 or any(not part.strip() for part in parts):
        return None
    return parts[1].strip()


def preflight(holder_ref: str) -> PreflightResult:
    """Query optional agent-worktrees readiness for the owning project."""
    from ._peer_launch import ContextRefused
    from .worktrees import explicit_context, validate_context

    try:
        validate_context()
    except ContextRefused as error:
        return PreflightResult("rejected", code="context-refused", detail=str(error))
    project = _owner_project(holder_ref)
    if not project:
        return PreflightResult("absent", detail="owner project is unavailable")
    try:
        proc = _run(
            ["--project", project, "coordination-readiness"],
            timeout=10,
        )
    except ContextRefused as error:
        return PreflightResult("rejected", code="context-refused", detail=str(error))
    if proc is None:
        return PreflightResult("absent", detail="agent-worktrees is unavailable")
    if explicit_context() and proc.returncode not in (_EXIT_OK, _EXIT_CONFLICT):
        # Older peers may lack this optional command. Only its explicit argparse
        # diagnostic is compatibility evidence, not arbitrary failure output.
        if proc.returncode == 2 and "invalid choice: 'coordination-readiness'" in (proc.stderr or ""):
            return PreflightResult("absent", detail="peer has no coordination-readiness command")
        return PreflightResult(
            "rejected", code="context-refused",
            detail=proc.stderr.strip() or "Same-cell readiness probe failed",
        )
    try:
        payload = json.loads(proc.stdout)
    except (TypeError, ValueError):
        if explicit_context() and proc.returncode != _EXIT_OK:
            return PreflightResult(
                "rejected", code="context-refused", detail="Same-cell readiness probe failed",
            )
        return PreflightResult("absent", detail="preflight output is not JSON")
    if (
        not isinstance(payload, dict)
        or type(payload.get("version")) is not int
        or payload.get("version") != _PREFLIGHT_VERSION
    ):
        if explicit_context() and proc.returncode != _EXIT_OK:
            return PreflightResult(
                "rejected", code="context-refused", detail="Same-cell readiness probe failed",
            )
        return PreflightResult(
            "absent", detail="preflight version is absent or incompatible"
        )
    ready = payload.get("ready")
    code = payload.get("code")
    payload_error = payload.get("error")
    if ready is True and code == "ready" and proc.returncode == _EXIT_OK:
        capabilities = payload.get("capabilities")
        supported = (
            frozenset(capabilities)
            if isinstance(capabilities, list)
            and all(isinstance(value, str) for value in capabilities)
            else frozenset()
        )
        return PreflightResult("ready", code="ready", capabilities=supported)
    if (
        ready is False
        and code in _PREFLIGHT_REJECTION_CODES
        and proc.returncode == _EXIT_CONFLICT
        and isinstance(payload_error, str)
        and payload_error
    ):
        return PreflightResult("rejected", code=code, detail=payload_error)
    if explicit_context() and proc.returncode != _EXIT_OK:
        return PreflightResult(
            "rejected", code="context-refused", detail="Same-cell readiness probe failed",
        )
    return PreflightResult("absent", detail="preflight response is incompatible")


def _bookkeeping_run(args: list[str]) -> subprocess.CompletedProcess[str] | None:
    from ._peer_launch import ContextRefused

    try:
        return _run(args)
    except ContextRefused as error:
        log.warning("Skipping coordination bookkeeping after context refusal: %s", error)
        return None


def _confirmed_bookkeeping(
    proc: subprocess.CompletedProcess[str],
    holder_ref: str,
    ref: str,
    **expected: Any,
) -> bool:
    try:
        payload = json.loads(proc.stdout)
    except (TypeError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    history = payload.get("released_by_earlier_finalize", [])
    if not isinstance(history, list) or any(
        not isinstance(item, dict)
        or not isinstance(item.get("kind"), str) or not item["kind"]
        or not isinstance(item.get("ref"), str) or not item["ref"]
        or not isinstance(item.get("note", ""), str)
        for item in history
    ):
        return False
    parts = holder_ref.split("#", 1)[0].split("/")
    return (
        len(parts) == 3 and all(parts) and not payload.get("deferred")
        and payload.get("worktree_id") == parts[2] and payload.get("ref") == ref
        and all(payload.get(key) == value for key, value in expected.items())
    )


def journal_claim(
    kind: str, ref: str, holder_ref: str | None, *, confirmed: bool = False,
) -> bool:
    """Journal any existing agent-worktrees claim kind onto ``holder_ref``.

    Best-effort + degrade-safe, matching :func:`journal_obligation`: no
    holder-ref, no binstub, a context refusal, or a non-zero `claims add`
    result all degrade to ``False`` without raising. Idempotent because the
    underlying `claims add` verb deduplicates by ref.
    """
    if not kind or not ref or not holder_ref or not holder_ref.strip():
        return False
    proc = _bookkeeping_run(
        ["claims", "add", kind, ref, "--owner-ref", holder_ref.strip(), "--json"],
    )
    if proc is None:
        return False
    if proc.returncode != 0:
        log.debug("claims add %s %s degraded (exit %s): %s",
                  kind, ref, proc.returncode, (proc.stderr or "").strip())
        return False
    return not confirmed or _confirmed_bookkeeping(
        proc, holder_ref, ref, kind=kind, state="active",
    )


def journal_obligation(
    name: str, holder_ref: str | None, *, confirmed: bool = False,
) -> bool:
    """Journal a CodeSpace obligation onto the BORROWING worktree's ledger.

    On borrow, shells ``agent-worktrees claims add codespace <name> --owner-ref
    <holder_ref>`` so the finalize obligation gate can hold the borrowing
    worktree accountable for the CodeSpace (resource-obligation-settlement
    Ph3b-wiring/2). The ``--owner-ref`` (the qualified holder ClaimRef this
    connect already resolved) makes it land on the RIGHT worktree even when the
    caller's cwd is the daemon's, not the borrowing worktree.

    Best-effort + degrade-safe: no holder_ref, no binstub, a cross-machine owner
    (deferred to the lease mirror), or any error -> ``False`` (never raises,
    never blocks the connect). Idempotent (``claims add`` dedups by ref).
    """
    return journal_claim(KIND, name, holder_ref, confirmed=confirmed)


def settle_obligation(
    name: str, holder_ref: str | None, *, released: bool = False, confirmed: bool = False,
) -> bool:
    """Settle the borrowing worktree's CodeSpace obligation to ``at-rest``.

    On a definitive at-rest verdict (see ``cleanliness.at_rest``) at ssh
    disconnect / heartbeat, shells ``agent-worktrees claims settle <name>
    --owner-ref <holder_ref>`` (``--released`` to hand the claim back entirely)
    so the borrowing worktree's finalize gate stops treating the CodeSpace as
    unsettled. Same ``--owner-ref`` resolution + degrade-safety as
    :func:`journal_obligation`. Returns ``True`` only on a confirmed settle.
    """
    if not holder_ref or not holder_ref.strip():
        return False
    args = ["claims", "settle", name, "--owner-ref", holder_ref.strip(), "--json"]
    if released:
        args.append("--released")
    proc = _bookkeeping_run(args)
    if proc is None:
        return False
    if proc.returncode != 0:
        log.debug("claims settle for %s degraded (exit %s): %s",
                  name, proc.returncode, (proc.stderr or "").strip())
        return False
    return not confirmed or _confirmed_bookkeeping(
        proc, holder_ref, name, disposition="released" if released else "at-rest",
    )


def mirror_disposition(
    name: str, disposition: str, token: str | None, *, origin: str | None = None,
) -> bool:
    """Mirror the obligation ``disposition`` onto the CodeSpace's exclusion lease.

    The cross-machine half of settlement (resource-obligation-settlement item 2):
    ``settle_obligation`` flips the borrowing worktree's **local** ledger, but a
    stale obligation on *another* machine (a missed settle, a bridge-driven box
    that never ran ``agent-codespaces ssh``, or simply an owner on a different
    box) can only be reclaimed if the settled disposition is visible **on the
    shared lease**. This shells ``agent-worktrees lease renew codespace <name>
    --token <token> --disposition <disposition>`` so the agent-worktrees reclaim
    sweep reads it generically (``obligations.from_context``) and can settle the
    stale claim, on any machine, without ever learning a CodeSpace convention.

    Needs the L2 fencing ``token`` (from :func:`lease.lease_token_for`); with no
    token the lease can't be renewed and this is a no-op. Fully best-effort +
    degrade-safe: no binstub, no token, L2 not wired, a conflict (someone else
    moved the ref), or any error -> ``False`` (never raises, never perturbs the
    disconnect/release it rides on). Returns ``True`` only on a confirmed mirror.
    """
    if not token or not token.strip():
        return False
    args = ["lease", "renew", KIND, name, "--token", token.strip(),
            "--disposition", disposition]
    if origin:
        args += ["--origin", origin]
    proc = _bookkeeping_run(args)
    if proc is None:
        return False
    if proc.returncode != _EXIT_OK:
        log.debug("disposition mirror for %s degraded (exit %s): %s",
                  name, proc.returncode, (proc.stderr or "").strip())
        return False
    return True


def harness_identity() -> str | None:
    """Resolve THIS harness's identity -- the Git-ref lease store origin URL.

    Shells ``agent-worktrees get lease-origin``: the pushable store repo URL that
    ``lease_config`` derives (the ``AGENT_WORKTREES_LEASE_ORIGIN`` override, else
    the bound control-plane repo's origin, else the project's default remote).
    Because every agent of one harness resolves the **same** origin, it is the
    cross-harness identity for the in-CodeSpace lockfile fence (see ``fence.py``)
    -- a marker written by a *different* harness carries a different origin.

    Returns None when unresolvable / the binstub is absent -- the degrade-safe
    signal the fence uses to switch itself off (no identity -> proceed, never a
    blind block).
    """
    proc = _run(["get", "lease-origin"], timeout=10)
    if proc is None or proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _parse_token(proc: subprocess.CompletedProcess[str]) -> str:
    try:
        data = json.loads(proc.stdout)
    except (ValueError, TypeError):
        return ""
    token = data.get("token") if isinstance(data, dict) else None
    return token if isinstance(token, str) else ""


def inspect(key: str, *, origin: str | None = None) -> dict[str, Any] | None:
    """Return the current lease record for a CodeSpace, or None (absent/unavailable)."""
    args = ["lease", "inspect", KIND, key]
    if origin:
        args += ["--origin", origin]
    proc = _run(args)
    if proc is None or proc.returncode != _EXIT_OK:
        return None
    try:
        data = json.loads(proc.stdout)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or data.get("state") == "absent":
        return None
    return data


def list_leases(
    *, kind: str = KIND, origin: str | None = None, strict: bool = False,
    raise_on_timeout: bool = False,
) -> dict[str, L2Lease] | None:
    """Read every cross-machine L2 lease of a kind, keyed by resource key.

    Shells ``agent-worktrees lease list --kind <kind>`` and projects each record
    onto an :class:`L2Lease`. Returns a ``{key: L2Lease}`` map (possibly empty
    when no leases exist), or **None** when L2 is unavailable / unreadable -- the
    degrade-safe signal a caller uses to simply omit the overlay. When
    ``raise_on_timeout`` is True, a subprocess timeout raises
    :class:`LeaseTimeoutError` instead of collapsing into ``None``.
    """
    args = ["lease", "list", "--kind", kind]
    if origin:
        args += ["--origin", origin]
    proc = _run(args, raise_on_timeout=raise_on_timeout)
    if proc is None or proc.returncode != _EXIT_OK:
        return None
    try:
        data = json.loads(proc.stdout)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, list):
        return None
    result: dict[str, L2Lease] = {}
    for rec in data:
        if not isinstance(rec, dict):
            if strict:
                return None
            continue
        res = rec.get("resource")
        key = str(res.get("key", "")) if isinstance(res, dict) else ""
        if strict and (
            not isinstance(res, dict)
            or not isinstance(res.get("key"), str) or not key or key in result
            or res.get("kind") != kind
            or not isinstance(rec.get("state"), str)
            or rec.get("state") not in {"leased", "released"}
            or type(rec.get("live")) is not bool
            or not isinstance(rec.get("holder"), str) or not rec["holder"]
            or not isinstance(rec.get("token"), str) or not rec["token"]
            or (rec["state"] == "released" and rec["live"])
        ):
            return None
        if not key:
            continue
        result[key] = L2Lease(
            key=key,
            holder=str(rec.get("holder", "")),
            live=bool(rec.get("live", False)),
            expires_at=str(rec.get("expires_at", "")),
            token=str(rec.get("token", "")),
            state=str(rec.get("state", "")),
        )
    return result


def _lease_conflict(
    key: str, proc: subprocess.CompletedProcess[str], origin: str | None,
) -> L2Result:
    record = inspect(key, origin=origin)
    state = str(record.get("state", "")) if record else ""
    raw_live = record.get("live") if record else None
    live = raw_live if isinstance(raw_live, bool) else None
    leased = record if record and state == "leased" else {}
    token = leased.get("token", "")
    if (
        not isinstance(token, str)
        or len(token) not in (40, 64)
        or any(c not in "0123456789abcdef" for c in token)
    ):
        token = ""
    return L2Result(
        "conflict",
        holder=str(leased.get("holder", "")),
        token=token,
        detail=(proc.stderr or "").strip(),
        state=state,
        live=live,
    )


def acquire(
    key: str,
    holder: str,
    *,
    ttl: int | None = DEFAULT_L2_TTL,
    origin: str | None = None,
    released_only: bool = False,
    preflight_result: PreflightResult | None = None,
) -> L2Result:
    """Attempt an atomic cross-machine acquire of the CodeSpace lease.

    Returns ``ok``, ``conflict``, ``rejected`` (binding unavailable), or
    ``unavailable`` (optional peer not wired/reachable).
    """
    if preflight_result is not None and preflight_result.rejected:
        detail = (
            f"{preflight_result.code}: {preflight_result.detail}"
            if preflight_result.code and preflight_result.detail
            else preflight_result.detail or preflight_result.code
        )
        return L2Result("rejected", detail=detail)
    if released_only:
        readiness = preflight_result or preflight(holder)
        if not readiness.ready or RELEASED_ONLY_CAPABILITY not in readiness.capabilities:
            return L2Result(
                "rejected",
                detail=readiness.detail or "Selected lease receiver does not support released-only acquisition",
            )
    args = ["lease", "acquire", KIND, key, "--holder", holder]
    if released_only:
        args.append("--released-only")
    if ttl is not None:
        args += ["--ttl", str(ttl)]
    if origin:
        args += ["--origin", origin]
    proc = _run(args)
    if proc is None:
        return L2Result("unavailable", detail="agent-worktrees lease not available")
    if proc.returncode == _EXIT_OK:
        token = _parse_token(proc)
        if released_only and (
            len(token) not in (40, 64) or any(character not in "0123456789abcdef" for character in token)
        ):
            return L2Result("unavailable", detail="Receiver did not confirm a valid fencing token")
        return L2Result("ok", token=token)
    if proc.returncode == _EXIT_CONFLICT:
        return _lease_conflict(key, proc, origin)
    if proc.returncode == _EXIT_COORDINATION_REJECTED:
        try:
            payload = json.loads(proc.stderr)
        except (TypeError, ValueError):
            payload = {}
        code = str(payload.get("code", "")) if isinstance(payload, dict) else ""
        detail = (
            str(payload.get("error", ""))
            if isinstance(payload, dict)
            else ""
        )
        if code in _PREFLIGHT_REJECTION_CODES and detail:
            return L2Result("rejected", detail=f"{code}: {detail}")
    # config/protocol (2) or git (4) error -> degrade to L1-only.
    log.debug("L2 acquire degraded (exit %s): %s", proc.returncode, (proc.stderr or "").strip())
    return L2Result("unavailable", detail=(proc.stderr or "").strip())


def renew(
    key: str,
    token: str,
    *,
    ttl: int | None = DEFAULT_L2_TTL,
    disposition: str | None = None,
    origin: str | None = None,
    bookkeeping: bool = False,
) -> L2Result:
    """Renew the L2 lease with its current fencing token; best-effort.

    ``bookkeeping`` degrades a context refusal to ``unavailable`` instead of
    raising and skips the conflict-holder lookup, for callers riding on a
    disconnect or release.
    """
    if not token:
        return L2Result("unavailable", detail="no L2 token")
    args = ["lease", "renew", KIND, key, "--token", token]
    if ttl is not None:
        args += ["--ttl", str(ttl)]
    if disposition:
        args += ["--disposition", disposition]
    if origin:
        args += ["--origin", origin]
    proc = _bookkeeping_run(args) if bookkeeping else _run(args)
    if proc is None:
        return L2Result("unavailable")
    if proc.returncode == _EXIT_OK:
        return L2Result("ok", token=_parse_token(proc))
    if proc.returncode == _EXIT_CONFLICT:
        if bookkeeping:
            return L2Result("conflict", detail=(proc.stderr or "").strip())
        return _lease_conflict(key, proc, origin)
    return L2Result("unavailable", detail=(proc.stderr or "").strip())


def release(
    key: str, token: str, *, origin: str | None = None,
    retain_return_proof: bool = False, preflight_result: PreflightResult | None = None,
) -> L2Result:
    """Release (tombstone) the L2 lease with its current token; best-effort."""
    if not token:
        return L2Result("unavailable", detail="no L2 token")
    if retain_return_proof and (
        preflight_result is None or not preflight_result.ready
        or RETURN_PROOF_CAPABILITY not in preflight_result.capabilities
    ):
        return L2Result("rejected", detail="Selected lease receiver has not confirmed return-proof support")
    args = ["lease", "release", KIND, key, "--token", token]
    if retain_return_proof:
        args.append("--retain-return-proof")
    if origin:
        args += ["--origin", origin]
    proc = _run(args)
    if proc is None:
        return L2Result("unavailable")
    if proc.returncode == _EXIT_OK:
        return L2Result("ok")
    if proc.returncode == _EXIT_CONFLICT:
        # Someone else already moved the ref (took over / released); nothing owed.
        return L2Result("conflict", detail=(proc.stderr or "").strip())
    return L2Result("unavailable", detail=(proc.stderr or "").strip())


# --- Cleanliness beacon (per-box git-safety verdict, read without SSH) --------


@dataclass
class CleanRecord:
    """A CodeSpace's last-published git-cleanliness verdict, read from the store.

    A read-only projection of one ``codespace-clean`` git-ref record's free-form
    ``context`` onto the safety fields the pool needs. ``live`` is whether the
    record is still within its TTL (an expired verdict is not trusted). ``known``
    mirrors the probe's own ``known`` (False when the last probe could not
    evaluate the box). ``clean`` is the definitive "all work off-box" verdict
    (nothing uncommitted, nothing unpushed). ``at`` is when it was published;
    ``by`` who published it.
    """

    key: str
    known: bool
    clean: bool
    dirty: bool
    ahead: int
    unpushed_branches: int
    at: str
    by: str
    live: bool

    @property
    def off_box_safe(self) -> bool | None:
        """The pool's tri-state safety verdict: True (safe to delete), False
        (work still on-box), or None (unknown -- no fresh/known verdict).

        Conservative: only a **live** and **known** record yields a definite
        True/False; anything else (expired, unknown, absent) is None so the
        picker hides the destructive Recycle and offers Verify instead."""
        if not (self.live and self.known):
            return None
        return self.clean


def _clean_holder(explicit: str | None = None) -> str:
    """A valid, informative ``--holder`` for a cleanliness publish.

    Prefers the caller's qualified ClaimRef (who is leaving the box), else the
    harness lease-origin identity, else a stable sentinel -- so a publish never
    fails ``validate_holder`` for lack of an identity."""
    if explicit and explicit.strip():
        return explicit.strip()[:256]
    ref = owner_ref()
    if ref:
        return ref[:256]
    return "cleanliness-probe"


def publish_cleanliness(
    name: str,
    *,
    known: bool,
    clean: bool,
    dirty: bool,
    ahead: int,
    unpushed_branches: int,
    holder: str | None = None,
    at: str | None = None,
    ttl: int | None = DEFAULT_CLEAN_TTL,
    origin: str | None = None,
) -> bool:
    """Publish a CodeSpace's git-cleanliness verdict to the ``codespace-clean``
    git-ref store so the pool can read it **without SSH**.

    Shells ``agent-worktrees lease acquire codespace-clean <name> --holder <ref>
    --ttl N --context ...``. Fully **best-effort + degrade-safe**: no binstub,
    L2 not wired, or a still-live prior record (``conflict``) -> ``False`` (the
    existing recent verdict simply stands). Never raises, never blocks a
    disconnect/finalize. Returns ``True`` only on a confirmed write.

    A ``conflict`` is safe to drop: a box is only Recycle-eligible once it is
    ``stale`` (unheld, idle past the ~24h threshold), by which point any prior
    record (TTL << 24h) has expired, so the last writer before staleness wins
    and no live foreign record can pin a falsely-clean verdict onto a
    recycle-eligible box.
    """
    import datetime as _dt

    stamp = at or _dt.datetime.now(_dt.timezone.utc).isoformat()
    context = [
        f"known={'1' if known else '0'}",
        f"clean={'1' if clean else '0'}",
        f"dirty={'1' if dirty else '0'}",
        f"ahead={int(ahead)}",
        f"unpushed_branches={int(unpushed_branches)}",
        f"at={stamp}",
    ]
    args = ["lease", "acquire", KIND_CLEAN, name, "--holder", _clean_holder(holder)]
    if ttl is not None:
        args += ["--ttl", str(ttl)]
    for kv in context:
        args += ["--context", kv]
    if origin:
        args += ["--origin", origin]
    proc = _run(args)
    if proc is None:
        return False
    if proc.returncode == _EXIT_OK:
        return True
    log.debug("cleanliness publish for %s degraded (exit %s): %s",
              name, proc.returncode, (proc.stderr or "").strip())
    return False


def _clean_bool(value: object) -> bool:
    """Coerce a context value (``"1"``/``"0"``/``True``/...) to bool."""
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes"}


def _clean_int(value: object) -> int:
    try:
        return int(str(value).strip())
    except (ValueError, TypeError):
        return 0


def list_cleanliness(*, origin: str | None = None) -> dict[str, CleanRecord] | None:
    """Read every ``codespace-clean`` verdict, keyed by CodeSpace name.

    Shells ``agent-worktrees lease list --kind codespace-clean`` and projects
    each record's free-form ``context`` (+ ``live``) onto a :class:`CleanRecord`.
    Returns a ``{name: CleanRecord}`` map (possibly empty), or **None** when the
    store is unavailable/unreadable -- the degrade-safe signal the pool uses to
    simply omit the overlay (Recycle then stays Verify-gated). Never raises.
    """
    args = ["lease", "list", "--kind", KIND_CLEAN]
    if origin:
        args += ["--origin", origin]
    proc = _run(args)
    if proc is None or proc.returncode != _EXIT_OK:
        return None
    try:
        data = json.loads(proc.stdout)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, list):
        return None
    result: dict[str, CleanRecord] = {}
    for rec in data:
        if not isinstance(rec, dict):
            continue
        res = rec.get("resource")
        key = str(res.get("key", "")) if isinstance(res, dict) else ""
        if not key:
            continue
        raw_ctx = rec.get("context")
        ctx: dict[str, Any] = raw_ctx if isinstance(raw_ctx, dict) else {}
        result[key] = CleanRecord(
            key=key,
            known=_clean_bool(ctx.get("known")),
            clean=_clean_bool(ctx.get("clean")),
            dirty=_clean_bool(ctx.get("dirty")),
            ahead=_clean_int(ctx.get("ahead")),
            unpushed_branches=_clean_int(ctx.get("unpushed_branches")),
            at=str(ctx.get("at", "")),
            by=str(rec.get("holder", "")),
            live=bool(rec.get("live", False)),
        )
    return result
