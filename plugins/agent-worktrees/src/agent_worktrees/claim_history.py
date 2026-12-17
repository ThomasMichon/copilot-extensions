"""Append-only, timestamped ownership-history ledger for a claimed resource.

Current-owner claim state (``ResourceClaim.state``) only ever answers "who
holds this NOW" -- a single PR can be picked up by multiple
worktrees/sessions over its life (errors, redrives, rebinds), and nothing
preserves *who else ever touched it, in what order, when*. This module is
that durable, append-only record, scoped today to ``pr``-kind claims and
fed from every known persisted mutation path for a ``pr``-kind claim:
``tracking_claim_write.py``'s three single-worktree claim verbs
(add/release/settle), ``pr_ops.py``'s own direct create/merge-driven
claim/release calls, ``finalize.py``'s bulk release-on-finalize, and
``claims_cli.py``'s ``sweep --apply``/``reconcile-at-rest --apply`` batch
release paths. Every call site records history only AFTER its own save is
durably confirmed -- never before, or a save failure could leave a false
event for a mutation that never actually persisted.

``worktree run``'s own PR-claim persistence path (``worktree_ops_cli.py``)
is also wired (worktree-claims-transitive-finalization Phase 3b,
2026-10-03): tracing its save semantics found **two** distinct append+save
sites for a produced ``pr``-kind claim -- ``cmd_run``'s own
``_finish_pending`` closure (the actual live site: it replaces the
pending-``workdir`` placeholder with the real claim once the inner command
returns) and ``_journal_run_claim`` (a separately-tested pure helper not
currently called from ``cmd_run``'s own live flow, but sharing the exact
same append+save shape, so left wired for parity rather than silently
missing the ledger if it's ever reconnected or reused). Both record an
``event="claimed"`` entry only after their own save is durably confirmed,
and both follow the same idempotency contract ``pr_ops._ensure_pr_claim``
established: a ref already an active ``pr`` claim before the mutation is
a no-op reconciliation, not a fresh transition, so a repeat ``run``
re-observing the same already-claimed PR never feeds a duplicate event.

**Claim-handoff bundle transitions are wired**
(worktree-claims-transitive-finalization Phase 3b, 2026-10-03):
``claim_handoffs.py``'s own accept flow -- an explicit, deliberate transfer
of a resource claim from one worktree to another, distinct from the
implicit reassignment cases below -- feeds this ledger at its two genuine
mutation sites: ``accept_source()`` (an ``event="released"`` entry on the
SOURCE worktree, once its own claim removal is saved) and
``_finish_accept_consumer_side()`` (an ``event="claimed"`` entry on the
CONSUMER worktree, once its own claim addition is saved). Both carry a
``note`` identifying the bundle id and the other side, so a bundle-driven
transfer is distinguishable in the history from an ordinary claim/release.
Only ``pr``-kind claims in a bundle feed this ledger (``claim_history`` is
``pr``-kind only); a ``worktree``/``codespace``/``container``/``task``
claim transferred by the same bundle is untouched. Gated on the actual
transition happening (``accept_source`` short-circuits before its own
save on an already-``accepted`` retry; the consumer side only records for
refs genuinely newly added this call, matching every other idempotency
guard in this module), so a retried/idempotent accept never double-records.
Declining or cancelling a bundle is NOT fed here -- it only clears the
source claim's reservation (``handoff_bundle``), the claim itself never
changes worktree, so there is no reassignment to record.

**Explicitly NOT yet covered by this slice** (tracked as a remaining
follow-up, not silently dropped):

- **Implicit** reassignment: an agent-dispatch task redrive/reassignment
  after an error, or an agent-bridge session rebind to a worktree, both
  change "who is actually working this PR right now" without ever calling
  any of this plugin's own claim verbs. The agent-bridge session-rebind
  half is wired (worktree-claims-transitive-finalization Phase 3b,
  2026-10-02): every context-handoff cutover
  (``tracking_lifecycle.link_handoff()``) now feeds an
  ``event="reassigned"`` entry for every still-ACTIVE ``pr``-kind claim the
  worktree holds, right alongside that function's own existing
  predecessor/successor audit trail (``record.handoffs``) -- see
  ``tracking_lifecycle.record_pr_claims_reassigned()``. The agent-dispatch
  task-redrive half was investigated and found to have no live code path
  to hook today (``dispatch_attempt`` is write-once at worktree creation;
  the one related check, ``worktree_attribution.foreign_task_id``, is a
  defensive reject of a stale carried worktree id, never an active
  reassignment) -- still unstarted, and tracked only in the consuming
  deployment's own private effort tracker, not here.

**Remote-mirroring is wired** (worktree-claims-transitive-finalization
Phase 3b, 2026-10-03): this ledger is still local-write-only (unchanged
above), but :mod:`claim_history_mirror` can push any locally-recorded event
to its own append-only ref on the same shared store repo
:mod:`lease_store` already uses for cross-machine lease coordination --
opt-in, via ``agent-worktrees gc --mirror-claim-history`` (never
synchronous with a live claim mutation; see that module's own docstring
for why). ``agent-worktrees claims history <ref> --remote`` merges a
ref's local events with its mirrored ones for display.

**Concurrent writers.** Multiple independent processes can append a claim
event at once (the CLI, a resident daemon dispatch, ``pr_ops``'s own
reconcile path). A plain ``O_APPEND`` write is not a documented
cross-platform atomicity guarantee, so every append here takes the same
real cross-process advisory lock ``handoff_trace.py`` already established
for this exact problem (``fcntl``/``msvcrt``), rather than relying on
filesystem append semantics alone.

**Ordering is best-effort, not a total order.** Every write-path caller
appends immediately after confirming ITS OWN record save succeeded (never
batched/deferred across multiple records), and the append lock itself
guarantees no two appends interleave mid-line. What is NOT guaranteed:
two genuinely concurrent transitions on the SAME ref, saved under two
different record locks milliseconds apart, could still append in an order
that does not exactly match which save committed to disk first -- there is
no single lock spanning "save a record" and "append its history entry"
across every caller. Treat this ledger as "every real transition gets
recorded, each one truthfully after its own save succeeded" rather than
"a strictly serialized timeline safe to diff for exact interleavings."
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config as cfg
from . import handoff_trace

log = logging.getLogger("agent-worktrees")

#: Count of record_event() calls that failed to write, for observability
#: without breaking the never-raise contract -- mirrors
#: ``activity.log_event_failure_count()``.
_write_failures = 0


def write_failure_count() -> int:
    """Return how many :func:`record_event` calls have failed to write in
    this process -- a failed append is never raised, but must still be
    detectable rather than silently and permanently lost."""
    return _write_failures


#: Claim kinds this ledger records. Any other kind is a silent no-op in
#: :func:`record_event`, so callers never need to pre-filter kind
#: themselves before calling it unconditionally from a claim write path.
SUPPORTED_KINDS = frozenset({"pr"})


def history_path() -> Path:
    """Return the machine-local, append-only claim-history ledger path.

    Deliberately separate from ``activity.jsonl`` -- that log is a rolling,
    size-pruned diagnostic trace (``activity.RETENTION_DAYS``), not a
    durable ownership record; this ledger is never pruned.
    """
    return cfg.install_dir() / "logs" / "claim-history.jsonl"


def _append_entry(
    *,
    kind: str,
    ref: str,
    worktree_id: str,
    machine: str,
    event: str,
    session_id: str | None = None,
    note: str = "",
    project: str | None = None,
    extra: dict[str, object] | None = None,
    raise_on_error: bool = False,
) -> None:
    if session_id is None:
        session_id = current_session_id()
    try:
        path = history_path()
        lock_path = path.with_suffix(path.suffix + ".lock")
        entry: dict[str, object] = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "kind": kind,
            "ref": ref,
            "worktree_id": worktree_id,
            "machine": machine,
            "session_id": session_id,
            "event": event,
        }
        if note:
            entry["note"] = note
        if extra:
            entry.update(extra)
        resolved_project = project or current_project_name()
        if resolved_project:
            entry["project"] = resolved_project
        line = json.dumps(entry, ensure_ascii=True)
        with handoff_trace._append_lock(lock_path):
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                _rotate_ledger_id_sidecar()
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
    except Exception as exc:
        global _write_failures
        _write_failures += 1
        log.debug("claim_history.record_event(%r, ref=%r) failed to write: %s",
                  event, ref, exc)
        if raise_on_error:
            raise


def record_event(
    *,
    kind: str,
    ref: str,
    worktree_id: str,
    machine: str,
    event: str,
    session_id: str | None = None,
    note: str = "",
    project: str | None = None,
) -> None:
    """Append one ownership-history entry for a claimed resource.

    ``session_id`` defaults to :func:`current_session_id` when omitted, so
    most call sites never pass it explicitly.

    ``project`` should be the OWNING worktree's own tracking record
    (``WorktreeRecord.repo``) whenever one is available to the caller --
    never the ambient/current-process project, which can genuinely differ
    from the record actually being mutated (e.g. an ``--owner-ref``
    cross-project write, or a daemon dispatch invocation with no project
    context of its own). Falls back to :func:`current_project_name`
    (ambient config) only when the caller has no record-derived project to
    pass -- correct for the common same-project case, but never trusted
    over an explicit, more specific value.

    Best-effort and silently a no-op for any ``kind`` outside
    :data:`SUPPORTED_KINDS` or on any write failure (disk full,
    permissions, ...) -- a diagnostic/history record must never perturb
    the claim-lifecycle operation it observes, mirroring
    ``activity.log_event``'s own never-raises contract. A write failure is
    never silently *invisible* though -- it bumps :func:`write_failure_count`
    and logs a debug line, exactly like ``activity.log_event_failure_count``.
    """
    if kind not in SUPPORTED_KINDS:
        return
    _append_entry(
        kind=kind,
        ref=ref,
        worktree_id=worktree_id,
        machine=machine,
        event=event,
        session_id=session_id,
        note=note,
        project=project,
    )


def _finalized_marker_path(ref: str) -> Path:
    """O(1) per-ref marker directory beside the claim-history ledger."""
    digest = hashlib.sha256(ref.encode("utf-8")).hexdigest()
    return history_path().parent / "worktree-finalized" / f"{digest}.json"


def record_worktree_finalized(
    ref: str,
    *,
    worktree_id: str,
    machine: str,
    project: str | None = None,
    session_id: str | None = None,
    worktree_path: str | None = None,
    branch: str | None = None,
) -> None:
    """Persist durable local proof that a child worktree completed finalization.

    Writes the O(1) per-ref invalidation marker BEFORE appending to the
    append-only ledger so no ``finalized`` entry exists without a marker that
    reactivation/recreation can check in O(1) without scanning the ledger.
    Includes the child's actual ``worktree_path`` and ``branch`` so the sweep
    can verify checkout absence even if the checkout lived outside
    ``worktree_root`` or used a non-canonical/detached branch.
    """
    if not ref:
        return
    marker = _finalized_marker_path(ref)
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(
            json.dumps(
                {
                    "ref": ref,
                    "worktree_id": worktree_id,
                    "machine": machine,
                    "project": project or "",
                    "worktree_path": worktree_path or "",
                    "branch": branch or "",
                },
                ensure_ascii=True,
            ),
            encoding="utf-8",
        )
    except Exception as exc:
        global _write_failures
        _write_failures += 1
        log.debug("claim_history.record_worktree_finalized(%r) marker write failed: %s", ref, exc)
        return
    extra: dict[str, object] = {}
    if worktree_path:
        extra["worktree_path"] = worktree_path
    if branch:
        extra["branch"] = branch
    _append_entry(
        kind="worktree",
        ref=ref,
        worktree_id=worktree_id,
        machine=machine,
        event="finalized",
        session_id=session_id,
        note="finalized",
        project=project,
        extra=extra or None,
    )


def invalidate_worktree_finalized(
    ref: str,
    *,
    worktree_id: str,
    machine: str,
    project: str | None = None,
    session_id: str | None = None,
) -> None:
    """Durably invalidate prior child-finalization proof in O(1) before reuse.

    Checks only the per-ref marker (never scanning the machine-wide ledger
    under record locks). Raises on write/unlink failure so reactivation or
    recreation never admits reuse while leaving a stale ``finalized`` proof.
    """
    if not ref:
        return
    marker = _finalized_marker_path(ref)
    if not marker.exists():
        return
    _append_entry(
        kind="worktree",
        ref=ref,
        worktree_id=worktree_id,
        machine=machine,
        event="reactivated",
        session_id=session_id,
        note="reactivated",
        project=project,
        raise_on_error=True,
    )
    marker.unlink(missing_ok=True)


def _ledger_id_sidecar_path() -> Path:
    """Path of the mirror's own ledger-incarnation-id sidecar. Defined
    here (not in ``claim_history_mirror.py``, which already imports this
    module) purely so :func:`record_event` can invalidate it at the one
    moment that matters -- recreating the ledger file -- without a
    circular import; the mirror module's own ``_ledger_id_path()``
    delegates back to this."""
    return history_path().with_name("claim-history.ledger-id")


def _rotate_ledger_id_sidecar() -> None:
    """Best-effort: drop a stale ledger-incarnation-id sidecar so the next
    read mints a fresh one for this genuinely new ledger incarnation.
    Never raises -- a write/sync failure here must never block the
    ledger append itself. If outright deletion fails (not merely
    "already absent"), fall back to truncating its content to empty --
    never leave a FULLY-VALID-LOOKING stale id in place, since
    ``_ledger_id()``'s own existing-content check only trusts a non-empty
    read; an emptied file forces it to mint fresh exactly like an absent
    one would."""
    path = _ledger_id_sidecar_path()
    try:
        path.unlink(missing_ok=True)
        return
    except OSError:
        pass
    try:
        path.write_text("", encoding="utf-8")
    except OSError:
        pass


def current_project_name() -> str | None:
    """Best-effort AMBIENT current project name -- the fallback
    :func:`record_event` uses only when a caller has no record-derived
    ``project`` of its own to pass explicitly (see that function's own
    docstring for why ambient config is not always correct). Never
    raises; an unresolvable config simply leaves new entries without a
    project stamp (the mirror sweep then falls back to its own
    live-tracking-record heuristic for them)."""
    try:
        return cfg.load_config().repo_name or None
    except Exception:
        return None


def record_claim_released(
    claim: Any, *, worktree_id: str, machine: str, note: str = "", project: str | None = None,
) -> None:
    """Convenience: record_event("released") for a duck-typed claim object
    (``.kind``/``.ref``) -- shrinks a batch-release call site (e.g.
    ``finalize.py``'s release-all-resources loop) to one line."""
    record_event(
        kind=claim.kind, ref=claim.ref, worktree_id=worktree_id, machine=machine,
        event="released", note=note, project=project,
    )


def record_pr_event(
    ref: str, *, worktree_id: str, machine: str, event: str, note: str = "",
    project: str | None = None,
) -> None:
    """Convenience: record_event(kind="pr", ...) for the common ``pr_ops.py``
    call-site shape, shrinking three call sites to one line each."""
    record_event(
        kind="pr", ref=ref, worktree_id=worktree_id, machine=machine,
        event=event, note=note, project=project,
    )


def record_bundle_transfer(
    snapshot: dict[str, str], *, event: str, worktree_id: str, machine: str,
    bundle_id: str, direction: str, counterpart: str, project: str | None = None,
) -> None:
    """Convenience: ``record_pr_event`` for a claim-handoff bundle's own
    transfer (worktree-claims-transitive-finalization Phase 3b) -- a
    non-``pr`` claim transferred by the same bundle is a silent no-op."""
    if snapshot.get("kind") != "pr":
        return
    note = f"transferred via claim-handoff bundle {bundle_id} {direction} {counterpart}"
    record_pr_event(snapshot["ref"], worktree_id=worktree_id, machine=machine,
                    event=event, note=note, project=project)


def current_session_id() -> str | None:
    """Best-effort invoking-session id, the same env var ``finalize.py``'s
    own session-claim settlement reads. When a write is actually dispatched
    through the coalescing daemon rather than run in-process, this reads
    the DAEMON's environment, not the originating CLI call's -- the same
    known limitation ``finalize._settle_current_session_claim`` documents
    for its own env read; a wrong/missing session_id here degrades to a
    thinner history entry, never a failure.
    """
    return os.environ.get("COPILOT_AGENT_SESSION_ID") or None


def history_for_ref(ref: str) -> list[dict[str, Any]]:
    """Return every recorded event for ``ref``, oldest first.

    Never raises -- a missing file, an unreadable file, or an unparseable
    line is simply skipped/absent rather than surfaced as an error.
    """
    path = history_path()
    out: list[dict[str, Any]] = []
    if not path.exists():
        return out
    try:
        # errors="replace" (matching handoff_trace.read_trace) so one
        # damaged/invalid-UTF-8 byte downgrades to an unparseable (and thus
        # skipped) line instead of raising UnicodeDecodeError and aborting
        # the whole read -- later valid lines remain readable.
        with open(path, encoding="utf-8", errors="replace") as handle:
            for raw in handle:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    entry = json.loads(raw)
                except Exception:
                    continue
                if not isinstance(entry, dict):
                    continue
                if entry.get("ref") == ref:
                    out.append(entry)
    except OSError:
        return out
    return out
