"""Distinguish unconfirmed liveness from observed active use during cleanup."""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from . import sessions, tracking


def _dedupe(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        text = item.strip()
        if text and text not in seen:
            seen.add(text)
            ordered.append(text)
    return ordered


def note_unavailable(items: list[str], detail: str) -> None:
    text = detail.strip()
    if text and text not in items:
        items.append(text)


def record_unavailable(ctx: sessions.SessionContext, norm_path: str, reason: str) -> None:
    ctx.unavailable_paths.add(norm_path)
    note_unavailable(ctx.unavailable_reasons.setdefault(norm_path, []), reason)


def _target_prefix(record: tracking.WorktreeRecord) -> str:
    return f"agent-worktrees -p {record.repo}" if record.repo else "agent-worktrees"


def _is_paired_harness(record: tracking.WorktreeRecord) -> bool:
    return record.pair_kind == "worktree" and record.pair_role == "harness"


def has_positive_active_signal(
    record: tracking.WorktreeRecord,
    session_ctx: sessions.SessionContext,
    mux_sessions: Iterable[str] | None,
) -> bool:
    """Return True when *record* has a positively observed active signal.

    Excludes ``session_ctx.unavailable_paths`` so unconfirmed bound-session
    probes are never conflated with positively observed active processes.
    """
    from . import __main__ as core
    from . import local_cache_worker, reclaim

    norm = sessions._normalize_path(record.worktree_path) if record.worktree_path else ""
    if norm and session_ctx.active_sessions.get(norm):
        return True
    if mux_sessions is not None and sessions.mux_session_name(record.worktree_id) in mux_sessions:
        return True
    if record.worktree_path and local_cache_worker.is_active(record.worktree_path):
        return True
    if core._fresh_bound_live_hint(record) is True:
        return True
    try:
        bridge_live = reclaim.live_bridge_worktrees()
    except Exception:
        bridge_live = set()
    return record.worktree_id in bridge_live


def format_unknown_liveness_reason(
    record: tracking.WorktreeRecord,
    reasons: Sequence[str] = (),
    *,
    paired: bool = False,
) -> str:
    """Format a fail-closed refusal for unconfirmed liveness with recovery steps."""
    unique = _dedupe(reasons)
    detail = f" ({'; '.join(unique)})" if unique else ""
    prefix = _target_prefix(record)
    wt_id = record.worktree_id
    retry = f"'{prefix} cleanup --worktree-id {wt_id} --paired'" if paired else "cleanup"
    return (
        f"bound-session liveness is unconfirmed (not observed active){detail}; "
        f"cleanup deferred. Next step: run "
        f"'{prefix} list --worktree-id {wt_id} --refresh --json' and "
        f"'{prefix} worktree-status-bundle --worktree {wt_id} --force-refresh --json' "
        f"to reconcile liveness, then retry {retry}."
    )


def unconfirmed_liveness_reason(
    record: tracking.WorktreeRecord,
    session_ctx: sessions.SessionContext,
    mux_sessions: Iterable[str] | None,
) -> str | None:
    """Return a refusal message when liveness is unconfirmed and not positively active."""
    norm = sessions._normalize_path(record.worktree_path) if record.worktree_path else ""
    if not norm or norm not in session_ctx.unavailable_paths:
        return None
    if has_positive_active_signal(record, session_ctx, mux_sessions):
        return None
    reasons = session_ctx.unavailable_reasons.get(norm, ())
    return format_unknown_liveness_reason(
        record, reasons, paired=_is_paired_harness(record),
    )


def format_verdict_refusal(
    record: tracking.WorktreeRecord,
    live: sessions.LiveVerdict,
) -> str:
    """Format a paired-cleanup inactivity refusal distinguishing live vs unknown."""
    if live.active:
        return f"{record.worktree_id}: active execution observed"
    reasons = list(live.unavailable_observations)
    if not reasons and not live.mux_probe_ok:
        reasons.append("mux presence observation is unavailable")
    reason = format_unknown_liveness_reason(
        record, reasons, paired=_is_paired_harness(record),
    )
    return f"{record.worktree_id}: {reason}"
