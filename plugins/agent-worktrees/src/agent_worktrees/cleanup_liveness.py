"""Distinguish unconfirmed liveness from observed active use during cleanup."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from types import ModuleType
from typing import Any, cast

from . import sessions, tracking


class LivenessRefusalError(ValueError):
    """Structured inactivity refusal carrying its cleanup bucket."""

    def __init__(self, message: str, *, bucket: str) -> None:
        super().__init__(message)
        self.bucket = bucket


@dataclass(frozen=True)
class BatchLivenessSnapshot:
    """One shared mux/bridge liveness snapshot for batch cleanup classification."""

    active_paths: set[str]
    positive_active: set[str]
    mux_sessions: Iterable[str] | None
    bridge_live: set[str]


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


def read_bridge_live_worktrees() -> set[str]:
    """Read live bridge worktree IDs once, degrading best-effort to an empty set."""
    from . import reclaim

    try:
        return set(reclaim.live_bridge_worktrees())
    except Exception:
        return set()


def _hosted_leg_is_active(record: tracking.WorktreeRecord) -> bool:
    leg = tracking.derive_execution_leg(record)
    return leg is not None and leg.state == "active"


def observe_batch_liveness(
    records: list[tracking.WorktreeRecord],
    session_ctx: sessions.SessionContext,
) -> BatchLivenessSnapshot:
    """Build batch ``active_paths`` and ``positive_active`` from one mux/bridge snapshot."""
    from . import __main__ as core
    from . import local_cache_worker

    positive = {
        sessions._normalize_path(p)
        for p, sids in session_ctx.active_sessions.items()
        if sids
    }
    active = set(positive)
    active.update(session_ctx.unavailable_paths)
    for rec in records:
        if not rec.worktree_path:
            continue
        norm = sessions._normalize_path(rec.worktree_path)
        if _hosted_leg_is_active(rec) or local_cache_worker.is_active(rec.worktree_path):
            positive.add(norm)
            active.add(norm)
        elif core._hosted_session_blocks_cleanup(rec):
            active.add(norm)
    mux_sessions = sessions._list_mux_sessions()
    if mux_sessions is not None:
        for rec in records:
            if rec.worktree_path and sessions.mux_session_name(rec.worktree_id) in mux_sessions:
                norm = sessions._normalize_path(rec.worktree_path)
                positive.add(norm)
                active.add(norm)
    else:
        non_windows = cast(ModuleType, getattr(sessions, "platform")).system() != "Windows"
        for rec in records:
            if not rec.worktree_path:
                continue
            hint = core._fresh_mux_live_hint(rec)
            if hint is True or (non_windows and sessions.has_mux_session(rec.worktree_id)):
                norm = sessions._normalize_path(rec.worktree_path)
                positive.add(norm)
                active.add(norm)
    for rec in records:
        if rec.worktree_path and core._fresh_bound_live_hint(rec) is True:
            norm = sessions._normalize_path(rec.worktree_path)
            positive.add(norm)
            active.add(norm)
    bridge_live = read_bridge_live_worktrees()
    if bridge_live:
        for rec in records:
            if rec.worktree_path and rec.worktree_id in bridge_live:
                norm = sessions._normalize_path(rec.worktree_path)
                positive.add(norm)
                active.add(norm)
    return BatchLivenessSnapshot(
        active_paths=active,
        positive_active=positive,
        mux_sessions=mux_sessions,
        bridge_live=bridge_live,
    )


def has_positive_active_signal(
    record: tracking.WorktreeRecord,
    session_ctx: sessions.SessionContext,
    mux_sessions: Iterable[str] | None,
    *,
    bridge_live: Iterable[str] | None = None,
) -> bool:
    """Return True when *record* has a positively observed active signal.

    Excludes ``session_ctx.unavailable_paths`` and unknown/opaque hosted
    bindings so unconfirmed probes are never conflated with positively observed
    active processes.
    """
    from . import __main__ as core
    from . import local_cache_worker

    norm = sessions._normalize_path(record.worktree_path) if record.worktree_path else ""
    if norm and session_ctx.active_sessions.get(norm):
        return True
    if _hosted_leg_is_active(record):
        return True
    if mux_sessions is not None and sessions.mux_session_name(record.worktree_id) in mux_sessions:
        return True
    if record.worktree_path and local_cache_worker.is_active(record.worktree_path):
        return True
    if core._fresh_bound_live_hint(record) is True:
        return True
    live_bridges = read_bridge_live_worktrees() if bridge_live is None else bridge_live
    return record.worktree_id in live_bridges


def unconfirmed_liveness_from_snapshot(
    record: tracking.WorktreeRecord,
    session_ctx: sessions.SessionContext,
    snapshot: BatchLivenessSnapshot,
) -> str | None:
    """Return a refusal message using a precomputed batch snapshot without re-probing."""
    norm = sessions._normalize_path(record.worktree_path) if record.worktree_path else ""
    if not norm or norm not in session_ctx.unavailable_paths or norm in snapshot.positive_active:
        return None
    reasons = session_ctx.unavailable_reasons.get(norm, ())
    return format_unknown_liveness_reason(
        record, reasons, paired=_is_paired_harness(record),
    )


class BatchLivenessState:
    """Mutable per-batch liveness holder avoiding repeated mux/bridge queries."""

    def __init__(self, snapshot: BatchLivenessSnapshot | None) -> None:
        self.snapshot = snapshot
        self._fallback: tuple[Iterable[str] | None, set[str]] | None = None

    def unconfirmed_reason(
        self,
        record: tracking.WorktreeRecord,
        session_ctx: sessions.SessionContext,
    ) -> str | None:
        if self.snapshot is not None:
            return unconfirmed_liveness_from_snapshot(record, session_ctx, self.snapshot)
        if self._fallback is None:
            self._fallback = (sessions._list_mux_sessions(), read_bridge_live_worktrees())
        return unconfirmed_liveness_reason(
            record, session_ctx, self._fallback[0], bridge_live=self._fallback[1],
        )


def capture_batch_active_paths(
    records: list[tracking.WorktreeRecord],
    session_ctx: sessions.SessionContext,
    build_active_paths: Callable[..., set[str]],
) -> tuple[set[str], BatchLivenessState]:
    """Use a single shared mux/bridge snapshot unless ``_build_active_paths`` is stubbed."""
    from . import __main__ as core

    current_builder: Any = getattr(core, "_build_active_paths", None)
    if getattr(current_builder, "__module__", "") == core.__name__ and getattr(current_builder, "__name__", "") == "_build_active_paths":
        snapshot = observe_batch_liveness(records, session_ctx)
        return snapshot.active_paths, BatchLivenessState(snapshot)
    return build_active_paths(records, session_ctx, copilot_only=False), BatchLivenessState(None)


def format_unknown_liveness_reason(
    record: tracking.WorktreeRecord,
    reasons: Sequence[str] = (),
    *,
    paired: bool = False,
    subject: str = "bound-session liveness",
) -> str:
    """Format a fail-closed refusal for unconfirmed liveness with recovery steps."""
    unique = _dedupe(reasons)
    detail = f" ({'; '.join(unique)})" if unique else ""
    prefix = _target_prefix(record)
    wt_id = record.worktree_id
    retry = f"'{prefix} cleanup --worktree-id {wt_id} --paired'" if paired else "cleanup"
    return (
        f"{subject} is unconfirmed (not observed active){detail}; "
        f"cleanup deferred. Next step: run "
        f"'{prefix} list --worktree-id {wt_id} --refresh --json' and "
        f"'{prefix} worktree-status-bundle --worktree {wt_id} --force-refresh --json' "
        f"to reconcile liveness, then retry {retry}."
    )


def unconfirmed_liveness_reason(
    record: tracking.WorktreeRecord,
    session_ctx: sessions.SessionContext,
    mux_sessions: Iterable[str] | None,
    *,
    bridge_live: Iterable[str] | None = None,
) -> str | None:
    """Return a refusal message when liveness is unconfirmed and not positively active."""
    norm = sessions._normalize_path(record.worktree_path) if record.worktree_path else ""
    if not norm or norm not in session_ctx.unavailable_paths:
        return None
    if has_positive_active_signal(record, session_ctx, mux_sessions, bridge_live=bridge_live):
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
    subject = "bound-session liveness" if live.mux_probe_ok else "execution liveness"
    reason = format_unknown_liveness_reason(
        record, reasons, paired=_is_paired_harness(record), subject=subject,
    )
    return f"{record.worktree_id}: {reason}"


def verdict_refusal_error(
    record: tracking.WorktreeRecord,
    live: sessions.LiveVerdict,
) -> LivenessRefusalError:
    """Build a structured refusal error preserving the active/liveness-unknown bucket."""
    bucket = "active" if live.active else "liveness-unknown"
    return LivenessRefusalError(format_verdict_refusal(record, live), bucket=bucket)
