"""Project-wide and scoped ``claims sweep`` CLI execution (partial-skip safe)."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from . import (
    activity,
    claim_history,
    config as cfg,
    obligations,
    output,
    session_lease,
    sweep as sweep_mod,
    terminal_claim_reconcile,
    tracking,
    tracking_claims,
)
from .execution_spaces import (
    ExecutionSpaceError,
    OwnedChildParentUnprovenError,
    require_record_mutation,
)

#: Claim kinds that are self-contained and safe to settle on a local linked
#: child worktree whose parent provenance cannot be proven from the current cwd
#: (provably-merged PRs and expired self-session leases).
_CHILD_SELF_CONTAINED_KINDS: frozenset[str] = frozenset({"pr", "session"})


def _history_stat_sig() -> tuple[int, int, int, int] | None:
    try:
        st = claim_history.history_path().stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _local_child_yaml_path(ref: str, config: cfg.Config) -> Path | None:
    from . import legacy_wsl_record_locality

    parsed = tracking_claims.parse_claim_ref(ref)
    if parsed is None:
        return None
    if parsed.machine and parsed.machine != config.machine:
        return legacy_wsl_record_locality.resolve_legacy_wsl_owner_ref(parsed, config)
    if parsed.machine and parsed.project:
        return cfg.project_dir(parsed.project) / "worktrees" / f"{parsed.worktree_id}.yaml"
    return cfg.tracking_dir() / f"{parsed.worktree_id}.yaml"


def _child_anchor_path(ref: str, config: cfg.Config) -> str | None:
    parsed = tracking_claims.parse_claim_ref(ref)
    if parsed is None:
        return None
    repo = sweep_mod.repo_for_project(parsed.project, config)
    if repo is None:
        return None
    return str(repo.anchor) if repo.anchor else None


def _record_flipped_history(
    rec: tracking.WorktreeRecord,
    flipped: list[tracking_claims.ResourceClaim],
) -> None:
    for c in flipped:
        claim_history.record_event(
            kind=c.kind,
            ref=c.ref,
            worktree_id=rec.worktree_id,
            machine=rec.execution_machine,
            event="released",
            note=(
                "abandoned"
                if c.state != obligations.RELEASED
                else "lease-expired"
                if c.kind == "session"
                else "merged"
            ),
            project=rec.repo,
        )


def _sweep_record_claims(
    rec: tracking.WorktreeRecord,
    *,
    gone_of: Callable[[tracking_claims.ResourceClaim], bool | None],
    safe_of: Callable[[tracking_claims.ResourceClaim], bool | None],
    allowed_kinds: frozenset[str] | None = None,
) -> list[tracking_claims.ResourceClaim]:
    """Run ``sweep_abandoned_obligations`` + cached terminal PR release in memory."""

    def _filtered_gone(claim: tracking_claims.ResourceClaim) -> bool | None:
        if allowed_kinds is not None and claim.kind not in allowed_kinds:
            return None
        return gone_of(claim)

    def _filtered_safe(claim: tracking_claims.ResourceClaim) -> bool | None:
        if allowed_kinds is not None and claim.kind not in allowed_kinds:
            return None
        return safe_of(claim)

    flipped = tracking_claims.sweep_abandoned_obligations(
        rec,
        gone_of=_filtered_gone,
        safe_of=_filtered_safe,
        save=False,
    )
    if allowed_kinds is None or "pr" in allowed_kinds:
        cached_pr_refs = terminal_claim_reconcile.release_cached_terminal_pr_claims(rec)
        if cached_pr_refs:
            seen_refs = {c.ref for c in flipped}
            for claim in rec.resources:
                if claim.ref in cached_pr_refs and claim.ref not in seen_refs:
                    flipped.append(claim)
    return flipped


def _has_other_sweepable_claims(
    rec: tracking.WorktreeRecord,
    *,
    gone_of: Callable[[tracking_claims.ResourceClaim], bool | None],
    safe_of: Callable[[tracking_claims.ResourceClaim], bool | None],
    excluded_kinds: frozenset[str],
) -> bool:
    """True when ``rec`` still carries non-self-contained claims that would have swept."""
    for claim in rec.resources:
        if claim.kind in excluded_kinds:
            continue
        if claim.has_producer or claim.kind == "derived":
            continue
        if not claim.is_unsettled or tracking_claims.claim_handoff_reservation(rec, claim):
            continue
        try:
            g = gone_of(claim)
            s = safe_of(claim)
        except Exception:
            continue
        if obligations.should_abandon(gone=g, safe=s):
            return True
    return False


def claims_sweep(
    args: argparse.Namespace,
    *,
    records: Iterable[tracking.WorktreeRecord] | None = None,
) -> int:
    """Never-wedge reclaim sweep over local ledgers (partial-skip safe).

    When ``--apply`` encounters a record that fails ``require_record_mutation``:
    - If it is a local linked child record whose only missing proof is parent
      provenance from the current cwd (:class:`OwnedChildParentUnprovenError`),
      safely settle its provably-merged ``pr`` and expired ``session`` claims
      while sparing (and reporting as skipped if sweepable) all other claim
      kinds.
    - For any other :class:`ExecutionSpaceError` (foreign execution space or
      platform, relocation in progress, corrupt receiving allocation), record a
      per-record skipped diagnostic and continue applying all remaining
      eligible records in the sweep rather than aborting on the first refusal.

    Accepts an optional pre-selected ``records`` iterable so scoped
    ``--worktree-id`` sweeps compose directly on top of this implementation.
    """
    config = cfg.load_config()
    apply = bool(getattr(args, "apply", False))

    gone_of, safe_of = sweep_mod.make_resolvers(config)

    def _judge(claim: tracking_claims.ResourceClaim) -> tuple[bool | None, bool | None]:
        try:
            gone = gone_of(claim)
        except Exception:
            gone = None
        try:
            safe = safe_of(claim)
        except Exception:
            safe = None
        return gone, safe

    def _key(claim: tracking_claims.ResourceClaim) -> tuple[str, str, str]:
        return claim.ref, claim.state, claim.claim_nonce

    reclaimed: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []
    checked_ok = 0
    tdir: Path = cfg.tracking_dir()
    cohort = list(records) if records is not None else tracking.list_records(tdir)

    for rec in cohort:
        rec_path = tdir / f"{rec.worktree_id}.yaml"
        # Pre-lock verdicts apply only to the claim state they judged; a
        # session lease is local, so it is re-judged against the record and
        # activity seen at commit time, never from a stale pre-lock read.
        from . import sweep_worktree
        verdicts: dict[tuple[str, str, str], tuple[bool | None, bool | None]] = {}
        anchor_snaps_before: dict[str, Any] = {}
        worktree_guards: dict[
            tuple[str, str, str],
            tuple[
                Path | None,
                bool,
                tuple[int, int, int, int] | None,
                str | None,
                str | None,
                Any,
            ],
        ] = {}
        for claim in rec.resources:
            if (
                claim.kind == "session"
                or (
                    not claim.is_unsettled
                    and not session_lease.expired_finalized_self_claim(rec, claim)
                )
                or tracking_claims.claim_handoff_reservation(rec, claim)
            ):
                continue
            key = _key(claim)
            if claim.kind == "worktree":
                child_path = _local_child_yaml_path(claim.ref, config)
                child_existed = bool(child_path is not None and child_path.exists())
                hist_before = _history_stat_sig()
                anchor_path = _child_anchor_path(claim.ref, config)
                parsed_child = tracking_claims.parse_claim_ref(claim.ref)
                child_wid = parsed_child.worktree_id if parsed_child is not None else None
                # Collect HEAD snapshots ONCE per anchor OUTSIDE the record lock.
                if anchor_path and anchor_path not in anchor_snaps_before:
                    anchor_snaps_before[anchor_path] = (
                        sweep_worktree.collect_anchor_head_snapshots(anchor_path)
                    )
                branch_ref_sig_before = (
                    sweep_worktree.child_branch_ref_sig(anchor_path, child_wid)
                    if anchor_path and child_wid else None
                )
                verdicts[key] = _judge(claim)
                worktree_guards[key] = (
                    child_path,
                    child_existed,
                    hist_before,
                    anchor_path,
                    child_wid,
                    branch_ref_sig_before,
                )
            else:
                verdicts[key] = _judge(claim)
        fresh: dict[tuple[str, str, str], tuple[bool | None, bool | None]] = {}
        validated_worktrees: dict[tuple[str, str, str], tuple[bool | None, bool | None]] = {}
        anchor_unchanged_cache: dict[str, bool] = {}

        def _verdict(claim: tracking_claims.ResourceClaim) -> tuple[bool | None, bool | None]:
            key = _key(claim)
            if claim.kind != "session":
                verdict = verdicts.get(key, (None, None))
                if apply and claim.kind == "worktree" and verdict == (True, True):
                    if key in validated_worktrees:
                        return validated_worktrees[key]
                    guard = worktree_guards.get(key)
                    checked = verdict
                    if guard is not None:
                        (
                            child_path,
                            child_existed,
                            hist_before,
                            anchor_path,
                            child_wid,
                            branch_ref_sig_before,
                        ) = guard
                        # Revalidate via pre-collected targeted stat() only (zero Git
                        # and zero directory walks under the parent lock), memoized
                        # once per anchor and once per claim.
                        if (
                            not child_existed
                            and child_path is not None
                            and child_path.exists()
                        ):
                            checked = (None, None)
                        elif _history_stat_sig() != hist_before:
                            checked = (None, None)
                        elif (
                            anchor_path
                            and child_wid
                            and sweep_worktree.child_branch_ref_sig(anchor_path, child_wid)
                            != branch_ref_sig_before
                        ):
                            checked = (None, None)
                        elif anchor_path:
                            if anchor_path not in anchor_unchanged_cache:
                                anchor_unchanged_cache[anchor_path] = (
                                    sweep_worktree.anchor_head_snapshots_unchanged(
                                        anchor_path,
                                        anchor_snaps_before.get(anchor_path),
                                    )
                                )
                            if not anchor_unchanged_cache[anchor_path]:
                                checked = (None, None)
                    validated_worktrees[key] = checked
                    return checked
                return verdict
            if key not in fresh:
                fresh[key] = _judge(claim)
            return fresh[key]

        def _gone(claim: tracking_claims.ResourceClaim) -> bool | None:
            return _verdict(claim)[0]

        def _safe(claim: tracking_claims.ResourceClaim) -> bool | None:
            return _verdict(claim)[1]

        flipped: list[tracking_claims.ResourceClaim] = []
        if apply:
            with tracking._RecordLock(rec_path, require_sidecar=True):
                rec = tracking.load_record(rec_path)
                allowed_kinds: frozenset[str] | None = None
                child_refusal_reason: str | None = None
                try:
                    require_record_mutation(rec, config)
                except OwnedChildParentUnprovenError as exc:
                    allowed_kinds = _CHILD_SELF_CONTAINED_KINDS
                    child_refusal_reason = str(exc)
                except ExecutionSpaceError as exc:
                    skipped.append({
                        "worktree_id": rec.worktree_id,
                        "reason": str(exc),
                    })
                    continue

                flipped = _sweep_record_claims(
                    rec,
                    gone_of=_gone,
                    safe_of=_safe,
                    allowed_kinds=allowed_kinds,
                )
                has_other = (
                    child_refusal_reason is not None
                    and _has_other_sweepable_claims(
                        rec,
                        gone_of=_gone,
                        safe_of=_safe,
                        excluded_kinds=_CHILD_SELF_CONTAINED_KINDS,
                    )
                )
                if flipped:
                    tracking.save_record(rec, rec_path)
                    _record_flipped_history(rec, flipped)
                if has_other and child_refusal_reason is not None:
                    skipped.append({
                        "worktree_id": rec.worktree_id,
                        "reason": child_refusal_reason,
                    })
                else:
                    checked_ok += 1
        else:
            before = [(c, c.state) for c in rec.resources]
            flipped = _sweep_record_claims(rec, gone_of=_gone, safe_of=_safe)
            for claim_obj, prev_state in before:
                claim_obj.state = prev_state
            checked_ok += 1

        for c in flipped:
            reclaimed.append({"owner": rec.worktree_id, "kind": c.kind, "ref": c.ref})

    if apply:
        for r in reclaimed:
            activity.log_event(
                "claim_abandoned",
                worktree_id=r["owner"],
                kind=r["kind"],
                ref=r["ref"],
            )

    all_refused = bool(skipped and checked_ok == 0 and not reclaimed)
    if getattr(args, "json", False):
        payload: dict[str, Any] = {
            "applied": apply,
            "reclaimed": reclaimed,
            "count": len(reclaimed),
            "skipped": skipped,
            "skipped_count": len(skipped),
        }
        if all_refused:
            payload["error"] = (
                skipped[0]["reason"]
                if len(skipped) == 1
                else f"{len(skipped)} record(s) skipped: {skipped[0]['reason']}"
            )
        output._json_output(payload)
        return 1 if all_refused else 0

    if not reclaimed and not skipped:
        print("claims sweep: no abandonable obligations found.")
        return 0
    if reclaimed:
        verb = "Abandoned" if apply else "Would abandon (dry-run; pass --apply)"
        print(f"{verb} {len(reclaimed)} obligation(s):")
        for r in reclaimed:
            print(f"  · {r['owner']}: {r['kind']} {r['ref']}")
    if skipped:
        output.err(f"Skipped {len(skipped)} record(s) requiring a different mutation context:")
        for s in skipped:
            output.err(f"  · {s['worktree_id']}: {s['reason']}")
    return 1 if all_refused else 0
