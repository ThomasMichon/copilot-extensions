"""Prune-safety triage for worktrees.

Answers one question per worktree, with evidence: **is it safe to prune?**
i.e. is all of its work already on the default branch (or does it hold nothing
worth keeping), so removing the worktree + branch loses no data?

The verdict reconciles three signal sources, in descending order of trust:

1. **Live PR merged-state** (authoritative) -- a ``merged`` PR's content is on
   the default branch by definition.  The local tracking record can go *stale*
   (e.g. an external squash-merge by an automated reviewer leaves a recorded PR
   reading ``open``), so :func:`reconcile_pr_states` refreshes it from the
   provider before assessment.
2. **Git content-on-master** (squash-merge aware) -- ``classify_worktree``
   already proves content landed via ``git cherry``/blob comparison for
   branches that still carry commits.
3. **Session activity** -- a worktree with no commits is only *truly* unused
   when its session held **zero** conversation turns; one that asked a question
   or captured an idea is preserved by default.

This module is intentionally free of I/O for the core assessment
(:func:`assess` is pure); the live lookup is injected as a callable so callers
wire the concrete provider and the assessment stays unit-testable.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
from typing import Callable, Optional

from . import git_ops, tracking
from .retirement_safety import retirement_blocker
from .tracking_claims import ResourceClaim, effective_open_follow_up_count, parse_claim_ref

log = logging.getLogger(__name__)

# A claimant-liveness probe: given a resource's qualified ``owner_ref``, report
# whether the owning worktree is still alive. Tri-state on purpose:
#   * True  -- claimant confirmed alive           -> spare an IN-FLIGHT resource
#   * None  -- claimant liveness UNCONFIRMED       -> spare an IN-FLIGHT resource
#              (absence of a *local* owner is NOT proof of no owner)
#   * False -- claimant confirmed GONE             -> fall through to git/PR state
# A FINISHED resource (its status ``finalized``, or content on the default
# branch via a merged PR / git-COMPLETED) is collectable even when this probe
# reports alive/unconfirmed; the gate only protects a live
# owner's still-in-flight resources.
# Injected (not called inline) so the pure assessment stays unit-testable and a
# caller wires the concrete same-machine / cross-fabric resolver.
ClaimantAliveProbe = Callable[[str], Optional[bool]]

# A paired-sibling-final probe (citadel #957): given a PAIRED worktree record,
# report whether its -harness/-knowledge sibling is finalized so the pair is safe
# to prune. Tri-state, mirroring ClaimantAliveProbe:
#   * True  -- nothing to wait on (anchor pairing, or the sibling is finalized)
#              -> the BOTH-finalized gate is satisfied
#   * False -- the sibling worktree exists but is NOT yet finalized -> hold
#   * None  -- the sibling has no local record (cross-machine / not yet carved)
#              -> unknown; the caller spares the worktree (safe direction)
# Injected (not called inline) so the pure assessment stays unit-testable.
PairedSiblingFinalProbe = Callable[[tracking.WorktreeRecord], bool | None]

# --- Verdict categories -----------------------------------------------------
#
# safe == True  (pruning loses nothing):
#   "merged"            -- a tracked PR is merged; work is on the default branch
#   "completed-local"   -- git verified content-on-master (no PRs / direct path)
#   "empty"             -- no commits and no conversation turns
#
# safe == False (pruning would lose work or interrupt a flow):
#   "open-pr"           -- a tracked PR is still live (in review / recoverable)
#   "conversation-only" -- no commits, but the session held >0 turns
#   "unmerged"          -- WIP/dirty/orphan: content not on the default branch
#   "active"            -- a live Copilot session owns the worktree
#
# needs a human look (safe == False, but distinct from "unmerged"):
#   "closed-unmerged"   -- every tracked PR is terminal and none merged; the
#                          content is not confirmed on the default branch
#   "gone"              -- worktree directory is missing (caller verifies the
#                          branch is merged before deleting)
#   "claimed"           -- an IN-FLIGHT outbound resource of another worktree
#                          whose claimant is alive or not-confirmed-gone
#                          (agent-fabric `claimed-resource-not-reclaimed`). A
#                          FINISHED resource is NOT "claimed" -- it stays
#                          merged/completed-local and is collectable even under a
#                          live claimant.

CATEGORY_SAFE = {"merged", "completed-local", "empty"}


@dataclass
class PruneVerdict:
    """The prune-safety assessment for one worktree."""

    safe: bool
    category: str
    reason: str
    turn_count: int = 0


def assess(
    rec: tracking.WorktreeRecord,
    info: git_ops.WorktreeStateInfo,
    *,
    turn_count: int = 0,
    claimant_alive: ClaimantAliveProbe | None = None,
) -> PruneVerdict:
    """Classify a worktree's prune-safety from its record, git state, and turns.

    ``rec`` should already be reconciled against the provider (see
    :func:`reconcile_pr_states`) so that ``rec.prs`` reflects *live* PR state;
    a stale ``open`` here yields a (false) ``open-pr`` verdict, which is the
    safe failure direction.

    When ``claimant_alive`` is injected and this worktree carries an
    ``owner_ref`` (it was created as another worktree's outbound resource), the
    claimant-safety rule spares it while a live -- or not-confirmed-gone --
    claimant may still be using it, so a machine-local sweep can't mistake an
    actively-owned cross-repo resource for an orphan. NARROWED so that the
    spare applies only while the resource is still
    IN-FLIGHT; a FINISHED resource (its own status ``finalized``, or content on
    the default branch via a merged PR / git-COMPLETED) is collectable even
    under a live claimant, because a finished child of a long-open host is
    garbage, not in-use. A claimant *confirmed gone* frees even an in-flight one.
    """
    state = info.state
    S = git_ops.WorktreeState

    # A live session owns it -- never prune, regardless of anything else.
    if state == S.ACTIVE:
        return PruneVerdict(False, "active", "live Copilot session in use",
                            turn_count)

    # A dehydrated checkout is held (branch + agency preserved), never garbage.
    from .checkout_hydration_catalog import is_dehydrated
    if state == S.DEHYDRATED or is_dehydrated(rec):
        return PruneVerdict(False, "dehydrated", "checkout is dehydrated; rehydrate first", turn_count)

    # Directory missing -- the caller must verify the branch is merged before
    # deleting; surface it distinctly rather than guessing.
    if state == S.GONE:
        return PruneVerdict(False, "gone", "worktree directory missing",
                            turn_count)

    # Claimed-resource safety (agent-fabric `claimed-resource-not-reclaimed`),
    # NARROWED so a finished resource is collectable: this worktree is another
    # worktree's outbound resource. Compute the content verdict first, then spare
    # it while its claimant is alive / not-confirmed-gone -- UNLESS the owner has
    # demonstrably moved on, i.e. the resource is already FINISHED (its own status
    # is ``finalized``, or its content is proven on the default branch via a
    # merged PR / git-COMPLETED). A finished resource is collectable garbage even
    # under a live claimant, so a host session kept open for days never pins its
    # merged children forever. IN-FLIGHT owned resources (dirty / wip / orphan /
    # open-pr / closed-unmerged / empty / conversation-only) are still spared: the
    # owner may resume, is mid-review, or (empty) is a just-created scaffold. A
    # claimant *confirmed gone* (probe returns ``False``) lets even those fall
    # through.
    verdict = _content_verdict(rec, info, turn_count)
    owner_moved_on = (verdict.category in _OWNER_MOVED_ON
                      or rec.status == "finalized")
    if rec.owner_ref and claimant_alive is not None and not owner_moved_on:
        alive = claimant_alive(rec.owner_ref)
        if alive is not False:
            why = "claimant alive" if alive else "claimant liveness unconfirmed"
            return PruneVerdict(False, "claimed",
                                f"owned as a resource by {rec.owner_ref} "
                                f"({why})", turn_count)
    return verdict


# Content-verdict categories that prove the owner has FINISHED with a resource,
# so it is collectable even while its claimant is alive. NOT
# "empty" (a live owner's just-created scaffold) nor "open-pr"/"unmerged"
# (in-flight); those keep the claimed-resource protection.
_OWNER_MOVED_ON = frozenset({"merged", "completed-local"})


def _content_verdict(
    rec: tracking.WorktreeRecord,
    info: git_ops.WorktreeStateInfo,
    turn_count: int,
) -> PruneVerdict:
    """The prune verdict from git/PR/session content alone (ownership-agnostic).

    Split out of :func:`assess` so the claimed-resource gate can decide, from the
    resulting category, whether an owned resource is still in-flight (spare) or
    finished (collectable even under a live claimant). Assumes the caller already
    handled ACTIVE / GONE.
    """
    state = info.state
    S = git_ops.WorktreeState

    # Uncommitted changes in the working tree -- unsafe to remove.
    if state == S.DIRTY:
        return PruneVerdict(False, "unmerged",
                            f"{info.dirty} uncommitted change(s)", turn_count)

    # No merge base with upstream -- cannot prove anything landed.
    if state == S.ORPHAN:
        return PruneVerdict(False, "unmerged", "no merge base with upstream",
                            turn_count)

    # --- PR-aware path (PR mode) --------------------------------------------
    # In PR mode the worktree/ branch is reset to the upstream tip, so git sees
    # no unique commits and the *real* merge state lives on the PR(s).  Trust
    # the (reconciled) PR records over git heuristics here.
    if rec.prs:
        blocker = retirement_blocker(rec)
        if blocker is not None and blocker.bucket == "open-pr":
            return PruneVerdict(False, blocker.bucket, blocker.reason, turn_count)
        merged = [p.number for p in rec.prs if p.state == "merged"]
        if merged:
            nums = ", ".join(f"#{n}" for n in merged if n is not None) or "?"
            return PruneVerdict(True, "merged", f"PR {nums} merged", turn_count)
        # All PRs terminal, none merged.  Content may still have landed via a
        # sibling/duplicate PR or a direct path -- trust git if it proved so.
        if state == S.COMPLETED:
            return PruneVerdict(True, "completed-local",
                                "PR closed unmerged, but content is on the "
                                "default branch", turn_count)
        closed = ", ".join(f"#{p.number}" for p in rec.prs
                           if p.number is not None) or "?"
        return PruneVerdict(False, "closed-unmerged",
                            f"PR {closed} closed without merging; content not "
                            "confirmed on the default branch", turn_count)

    # --- No PRs: rely on git state + session activity -----------------------
    if state == S.COMPLETED:
        return PruneVerdict(True, "completed-local",
                            "content is on the default branch", turn_count)

    if state == S.WIP:
        return PruneVerdict(False, "unmerged",
                            "branch has content not on the default branch",
                            turn_count)

    if state == S.UNUSED:
        if turn_count > 0:
            return PruneVerdict(False, "conversation-only",
                                f"no commits, but the session held "
                                f"{turn_count} turn(s)", turn_count)
        return PruneVerdict(True, "empty",
                            "no commits and no conversation", turn_count)

    return PruneVerdict(False, "unmerged",
                        f"unclassified git state: {state.value}", turn_count)


@dataclass
class CleanupDisposition:
    """How cleanup should treat a worktree, derived from its verdict."""

    cleanable: bool
    bucket: str   # clean | active | unused | conversation | follow-up |
    #               held-claims | held-claims-cross-machine | open-pr |
    #               closed-unmerged | dirty | wip | unmerged
    reason: str


def _count_cross_machine_worktree_claims(
    held_claims: list[ResourceClaim],
    this_machine: str,
    *,
    record: tracking.WorktreeRecord | None = None,
) -> int:
    """How many of ``held_claims`` (outbound claims THIS record holds) are
    ``worktree``-kind claims whose qualified ref names a worktree hosted on
    a DIFFERENT machine than ``this_machine`` -- i.e. the claim's TARGET
    lives remotely, not this record itself.

    This proves only that the target is remote, nothing about its state:
    an ``active`` claim here may be a genuinely busy remote worktree, not
    an idle/settled one -- this count never implies the target is safe,
    settled, or self-resolving. Nothing today actually sweeps/settles this
    kind of claim either way (``sweep.gone_of``/``safe_of`` both spare an
    unjudgeable cross-machine ref, and ``worktree`` isn't in
    ``sweep._LEASEABLE_KINDS``). See the ``cross_machine_claims`` doc on
    :func:`assemble_closure_descriptor` for what this does and doesn't claim.

    ``this_machine`` falsy/unknown (a legacy record with an empty
    ``machine``, ``tracking.py``) means we cannot tell local from remote at
    all -- never guess cross-machine from an unknown identity; this always
    returns ``0`` in that case, keeping the conservative generic bucket.
    """
    if not this_machine:
        return 0
    count = 0
    for claim in held_claims:
        if claim.kind != "worktree":
            continue
        parsed = parse_claim_ref(claim.ref)
        if parsed is None or not parsed.is_qualified:
            continue
        if parsed.machine != this_machine:
            if record is not None:
                from . import closeout_reconcile

                if closeout_reconcile.target_worktree_is_proven_local(parsed, record):
                    continue
            count += 1
    return count


def cross_machine_claim_count(rec: tracking.WorktreeRecord) -> int:
    """How many of ``rec``'s own LIVE claims are cross-machine
    ``worktree``-kind claims -- the one count every
    :func:`assemble_closure_descriptor` caller shares.
    """
    return _count_cross_machine_worktree_claims(
        [c for c in rec.resources if c.is_live or c.is_unsettled],
        rec.execution_machine,
        record=rec,
    )


def cleanup_disposition(
    rec: tracking.WorktreeRecord,
    info: git_ops.WorktreeStateInfo,
    *,
    turn_count: int = 0,
    include_unused: bool = False,
    include_conversations: bool = False,
    claimant_alive: ClaimantAliveProbe | None = None,
    paired_sibling_final: PairedSiblingFinalProbe | None = None,
) -> CleanupDisposition:
    """Map a prune verdict onto a cleanup action + bucket.

    The GONE state is intentionally **not** handled here: a missing worktree
    needs a git branch-merged check the caller owns.  Everything else flows
    from :func:`assess`.

    Safety invariant: a ``finalized`` worktree (or one git proves COMPLETED)
    is cleanable **provided its working tree carries no uncommitted content**
    (``info.dirty == 0``) and it has no open PR or held resource obligations.
    A stale open PR conservatively holds cleanup until ``--reconcile-prs``
    confirms settlement. A worktree finalized earlier and modified afterward
    (``info.dirty > 0``, whether classified ``DIRTY`` or an ``ORPHAN`` that
    still carries a dirty count) is excluded from this shortcut regardless of
    ``rec.status`` -- see the ``info.dirty > 0`` guard below.

    Beyond the dirty exclusion, the other exception is an IN-FLIGHT claimed
    resource (agent-fabric `claimed-resource-not-reclaimed`): when
    ``claimant_alive`` is injected and the claimant is alive /
    not-confirmed-gone, a still-in-flight resource is spared because its
    owner may still be using it. A FINISHED claimed resource (finalized /
    merged / git-COMPLETED) is NOT spared -- it is collectable even under a
    live claimant, so a host kept open for days does not pin its merged
    children.
    """
    v = assess(rec, info, turn_count=turn_count, claimant_alive=claimant_alive)
    S = git_ops.WorktreeState

    if info.state == S.ACTIVE:
        return CleanupDisposition(False, "active", v.reason)
    if v.category == "dehydrated":
        return CleanupDisposition(False, "dehydrated", v.reason)

    if v.category == "open-pr":
        return CleanupDisposition(False, v.category, v.reason)

    # Claimed-resource safety spares an IN-FLIGHT owned resource while its
    # claimant is alive/unconfirmed. A FINISHED resource never reaches here as
    # "claimed" (assess returns merged/completed-local, or its status is
    # finalized), so it flows to the finalized/COMPLETED clean path below and is
    # collected even under a live claimant.
    if v.category == "claimed":
        return CleanupDisposition(False, "claimed", v.reason)

    # worktree-finality-and-obligations (effort): a HELD outbound resource
    # claim (``active`` or ``at-rest`` -- see ``ResourceClaim.is_live``)
    # overrides a would-be SAFE verdict, mirroring the follow-up gate below.
    # Since a finalized owner can now accept a new claim (finalize is not
    # terminal; see ``tracking.add_resource_claim``), cleanup must not treat
    # ``status == finalized`` as proof the worktree is claim-free -- only
    # ``finalize`` itself re-validates and releases at-rest claims. A
    # ``released``/``abandoned`` claim is not held and does not block.
    #
    # This is also why Phase 8's ``kind="session"`` claim needs no
    # userPromptSubmit-driven reopen mechanism for cleanup safety: a session
    # claim only ever becomes ``released`` via a genuine ``sessionEnd``
    # (process exit), never while the process is still running -- so a
    # still-live session settled to ``at-rest`` by a mid-conversation
    # ``finalize`` call is STILL ``is_live`` here and still blocks pruning,
    # exactly like an ``active`` one. An earlier design (built, then
    # reverted -- see PR history around #3349) added a per-prompt hook to
    # flip such a claim's own state back to ``active``; tracing
    # ``add_resource_claim``'s reopen path showed that flip never even
    # changes ``rec.status`` (an already-live claim never triggers
    # ``reopen_finalized_owner``), so it had no effect on this check either
    # -- purely cosmetic, not worth a subprocess spawn on every submitted
    # prompt.
    from . import session_lease
    held_claims = session_lease.effective_held_claims(rec)
    if held_claims and (
        rec.status == "finalized" or info.state == S.COMPLETED
        or v.category in ("merged", "empty", "conversation-only")
    ):
        # When EVERY held claim targets a worktree on a different machine,
        # this isn't a LOCAL blocker -- it's an outbound claim ON a worktree
        # hosted remotely, not something held locally. NOT a claim this is
        # known to self-clear: today nothing actually sweeps/settles this
        # kind of claim (see _count_cross_machine_worktree_claims's
        # docstring) -- this bucket only names WHERE the target lives, not
        # that it needs no further look.
        xm = _count_cross_machine_worktree_claims(held_claims, rec.execution_machine, record=rec)
        if xm == len(held_claims):
            return CleanupDisposition(
                False, "held-claims-cross-machine",
                f"{v.reason} · {len(held_claims)} cross-machine claim(s) "
                "(target worktree hosted elsewhere)")
        return CleanupDisposition(
            False, "held-claims",
            f"{v.reason} · {len(held_claims)} held resource claim(s) pending")

    # worktree-status-core: an agent-asserted follow-up overrides a would-be
    # SAFE verdict. A finalized/merged/completed worktree with actionable
    # follow-ups (un-pushed change, undeployed merge, leftover temp state) is
    # REVIEW -- never auto-pruned SAFE. Only downgrades the clean/SAFE path; a
    # dirty/wip/open-pr worktree is already non-cleanable, so this adds nothing
    # there. worktree-finality-and-obligations Phase 3: counts the itemized
    # `follow_ups` ledger (open/pending-transfer items), falling back to the
    # legacy boolean when the ledger is empty -- see
    # `tracking.effective_open_follow_up_count`. Validation Plan "Blocker
    # precedence": also applies to UNUSED (``empty``)/CONVO
    # (``conversation-only``), mirroring the held-claims override above.
    open_follow_ups = effective_open_follow_up_count(rec)
    if open_follow_ups and (
        rec.status == "finalized" or info.state == S.COMPLETED
        or v.category in ("merged", "empty", "conversation-only")
    ):
        return CleanupDisposition(
            False, "follow-up",
            f"{v.reason} · {open_follow_ups} open follow-up(s) pending")

    # citadel paired-worktree BOTH-gate (#957): a paired -harness/-knowledge
    # worktree is prunable only once BOTH halves are finalized. When the
    # sibling-final probe is injected and the sibling is not yet finalized
    # (False) or its state is unknown (None), hold a would-be-SAFE worktree so
    # cleanup never prunes one half of a live pair, orphaning the other. Mirrors
    # the follow-up override: only downgrades the clean/SAFE path (a dirty / wip
    # / open-pr worktree is already non-cleanable, so the gate adds nothing
    # there). A satisfied probe (True) flows through normally.
    if rec.is_paired and paired_sibling_final is not None and (
        rec.status == "finalized" or info.state == S.COMPLETED
        or v.category in ("merged", "empty")
    ):
        sib_final = paired_sibling_final(rec)
        if sib_final is not True:
            why = ("sibling not yet finalized" if sib_final is False
                   else "paired sibling state unknown")
            return CleanupDisposition(
                False, "paired-pending",
                f"{v.reason} · held until BOTH paired worktrees finalized "
                f"({why})")

    # (#2635-class ordering fix, extended by the cleanup-toctou-revalidation
    # effort): WIP and un-included conversation-only must be checked BEFORE
    # the finalized/COMPLETED shortcut below -- a record whose tracking
    # status is "finalized" (or whose git state reads COMPLETED) can still
    # gain a committed WIP change or a fresh conversation turn since that
    # status was set. Trusting the shortcut first would let a stale
    # "finalized" status silently mask fresh unsafe content, mirroring the
    # `dirty` ordering bug PR #2635 already fixed one check below. When
    # `include_conversations` is set, conversation-only content is meant to
    # be cleanable, so it is intentionally left to fall through to its later
    # category check rather than being blocked here.
    if info.state == S.WIP:
        return CleanupDisposition(False, "wip", v.reason)
    if v.category == "conversation-only" and not include_conversations:
        return CleanupDisposition(False, "conversation", v.reason)

    # Safety invariant (mirrors worktree_git_facts.apply_tracking_override): any
    # uncommitted content must never be treated as cleanable via the raw
    # rec.status == "finalized" shortcut below. A worktree finalized earlier
    # and modified afterward still carries a tracking status of "finalized",
    # but that status describes work already verified safe on the default
    # branch at finalize time -- it says nothing about content added since.
    # Checked two ways so neither a missing count nor a stale state label
    # slips through: info.state == S.DIRTY is kept as an explicit fallback
    # because some callers (e.g. __main__._classify_from_cache) reconstruct
    # a WorktreeStateInfo from a cached git_state string without
    # repopulating `dirty`, so state == DIRTY, dirty == 0 can reach here;
    # info.dirty > 0 is needed separately because an ORPHAN classification
    # (no merge base) can also carry a nonzero dirty count with state !=
    # DIRTY. Neither check alone covers both gaps.
    if info.state == S.DIRTY or info.dirty > 0:
        return CleanupDisposition(False, "dirty", v.reason)

    from .checkout_data import preservation_hint
    if rec.checkout_managed and rec.worktree_path:
        if reason := preservation_hint(rec.worktree_path):
            return CleanupDisposition(False, "retained-data", reason)

    if rec.status == "finalized" or info.state == S.COMPLETED:
        return CleanupDisposition(True, "clean", v.reason)

    if v.category == "closed-unmerged":
        return CleanupDisposition(False, "closed-unmerged", v.reason)
    if v.category == "merged":
        return CleanupDisposition(True, "clean", v.reason)
    if v.category == "empty":
        return CleanupDisposition(
            include_unused or include_conversations, "unused", v.reason)
    if v.category == "conversation-only":
        return CleanupDisposition(include_conversations, "conversation", v.reason)
    return CleanupDisposition(False, "unmerged", v.reason)


# ── Canonical closure descriptor ─────────────────────────────────────────
# Split into closure_descriptor.py (module-size cap); re-exported here so
# every existing prune.X call site keeps working unchanged.
from .closure_descriptor import (  # noqa: E402,F401
    BLOCKER_CODES,
    DESCRIPTOR_VERSION,
    FACT_NAMES,
    ClosureDescriptor,
    assemble_closure_descriptor,
    interpret_descriptor_payload,
)

def default_paired_sibling_final(
    rec: tracking.WorktreeRecord,
) -> bool | None:
    """Default :data:`PairedSiblingFinalProbe` for the paired-worktree gate.

    Loads the sibling of a paired -harness/-knowledge worktree from the local
    tracking dir and reports whether the BOTH-finalized gate is satisfied
    (citadel #957):

    * ``True``  -- no sibling to wait on: the record is unpaired, or paired at a
      knowledge **anchor** (a non-worktree-class repo has no sibling worktree),
      or the sibling worktree's record is ``finalized``.
    * ``False`` -- the sibling worktree exists but is not yet ``finalized``.
    * ``None``  -- the sibling has no local record (cross-machine / not yet
      carved) -- unknown; the caller spares the worktree (safe direction).

    Fail-safe: any error resolves to ``None`` (spare).
    """
    try:
        if not rec.is_paired:
            return True
        if rec.pair_kind == "anchor":
            return True
        from . import paired_claims
        sibling = paired_claims.reciprocal_sibling(rec)
        if sibling is None:
            return None
        return sibling.status == "finalized"
    except Exception:
        return None


def reconcile_pr_states(
    rec: tracking.WorktreeRecord,
    lookup: Callable[[str, int], "object | None"],
    *,
    only_live: bool = True,
) -> list[tuple[int, str, str]]:
    """Refresh tracked PR states from the provider; return the changes.

    ``lookup(repo, number)`` returns a provider ``PullResult`` (or None when the
    PR can't be looked up).  For each candidate PR, if the live result reports
    ``merged`` the local state becomes ``"merged"``; otherwise a live state of
    ``"closed"`` becomes ``"closed"``.  A live ``open`` is left as-is.

    With ``only_live`` (the default), records already explicitly ``merged``
    or ``closed`` are skipped; everything else -- including an unconfirmed
    or ``unknown`` PR state that :func:`retirement_safety.retirement_blocker`
    still treats as pending -- is re-queried so reconciliation can clear
    that guard once the provider confirms real settlement.  Pass
    ``only_live=False`` to re-verify explicitly-terminal records too.

    Mutates ``rec.prs`` in place and returns ``(number, old_state, new_state)``
    tuples for every record that changed.  The caller persists ``rec`` if it
    wants the healed state on disk.
    """
    changes: list[tuple[int, str, str]] = []
    for pr in rec.prs:
        if pr.number is None:
            continue
        if only_live and pr.state in ("merged", "closed"):
            # Consistent with retirement_safety.retirement_blocker's pending
            # definition: an unconfirmed/unknown state still blocks cleanup,
            # so it must still be re-queried here rather than skipped as
            # tracking._pr_is_terminal() would (it treats unknown as terminal).
            continue
        repo = pr.repo or rec.repo
        try:
            result = lookup(repo, pr.number)
        except Exception:
            result = None
        if result is None:
            continue
        new_state = pr.state
        if getattr(result, "merged", False):
            new_state = "merged"
        elif str(getattr(result, "state", "")) == "closed":
            new_state = "closed"
        if new_state != pr.state:
            changes.append((pr.number, pr.state, new_state))
            pr.state = new_state
    return changes


def reconcile_and_persist_best_effort(
    rec: tracking.WorktreeRecord,
    lookup: Callable[[str, int], "object | None"],
    *,
    rec_path: Path | None = None,
) -> list[tuple[int, str, str]]:
    """Reconcile PR states from the provider, then persist without lost updates.

    Used by the status-render sweeps (``reap_one`` / ``cleanup``) whose ``rec``
    was loaded -- and threaded across git/network work -- long before this call.
    Persisting that stale-base snapshot directly would clobber any concurrent
    foreground update, even though the write itself is atomic. So this:

    1. runs :func:`reconcile_pr_states` on ``rec`` UNLOCKED (the provider lookup
       is the only I/O, and it must never happen under the lock), mutating
       ``rec`` in place so the caller's in-memory assessment sees the healed
       state; then
    2. re-applies just the reconciled ``(number -> new_state)`` deltas onto a
       FRESHLY reloaded snapshot **inside a best-effort** ``_RecordLock`` and
       saves that -- so a concurrent writer's other fields are preserved.

    Best-effort: on lock contention (a foreground verb holds it) or an OS write
    error the persist is skipped; the reconcile is idempotent and self-heals on
    the next sweep. Returns the change list (possibly empty).
    """
    changes = reconcile_pr_states(rec, lookup)
    if not changes:
        return changes
    path = rec_path if rec_path is not None else rec.yaml_path
    if path is None:
        return changes
    from .execution_spaces import ExecutionSpaceError, require_project_record_mutation

    try:
        with tracking._RecordLock(path, blocking=False) as lk:
            if not lk.acquired:
                return changes  # contended -- skip; self-heals next sweep
            fresh = tracking.load_record(path)
            require_project_record_mutation(fresh)
            by_number = {p.number: p for p in fresh.prs if p.number is not None}
            for number, _old_state, new_state in changes:
                target = by_number.get(number)
                if target is not None:
                    target.state = new_state
            tracking.save_record(fresh, path)
    except ExecutionSpaceError as exc:
        log.warning("PR reconciliation did not persist %s: %s", rec.worktree_id, exc)
    except OSError:
        pass
    return changes
