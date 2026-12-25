"""Separate transfer and usage-accounting pass outcomes for ``session-sync``.

Keeps transfer leg health (``sync-meta.json["sync_legs"]``) decoupled from the
overall pass outcome and usage-accounting breakdown so a successful transfer
never masks an accounting failure, and an accounting failure is never mistaken
for a transfer failure.
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from agent_logger.sync.meta import MAX_META_FIELD_CHARS, status_text as _status_text

if TYPE_CHECKING:
    from agent_logger.sync.targets.base import Target
    from agent_logger.usage_capture import SyncAccountingOutcome

VALID_PASS_STATUSES = frozenset({"ok", "partial", "deferred", "incomplete", "failed"})
VALID_TRANSFER_STATUSES = frozenset({"ok", "partial", "failed"})
VALID_ACCOUNTING_STATUSES = frozenset({"ok", "deferred", "incomplete", "failed", "disabled"})
_ACCOUNTING_INT_FIELDS = (
    "updated_sessions",
    "deferred_count",
    "missing_transcript_count",
    "row_budget_exceeded_count",
    "time_budget_exceeded_count",
    "budget_exceeded_count",
    "failure_count",
    "other_failure_count",
    "gap_count",
    "rebuilt_count",
)
_ACCOUNTING_BOOL_FIELDS = ("complete", "missing_store", "missing_source")


def _parse_utc(value: object) -> datetime:
    if not isinstance(value, str) or len(value) != 20:
        raise OSError("invalid pass_outcome timestamp")
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise OSError("invalid pass_outcome timestamp") from exc


def derive_pass_status(
    *,
    transfer_status: str,
    accounting_status: str,
    process_logs_failed: bool,
    worktree_state_failed: bool,
    exit_code: int,
) -> str:
    """Derive the overall pass status from distinct phase outcomes."""
    if (
        exit_code != 0
        or transfer_status == "failed"
        or accounting_status == "failed"
        or process_logs_failed
        or worktree_state_failed
    ):
        return "failed"
    if transfer_status == "partial":
        return "partial"
    if accounting_status == "incomplete":
        return "incomplete"
    if accounting_status == "deferred":
        return "deferred"
    return "ok"


def build_pass_outcome(
    *,
    transfer_status: str,
    accounting_status: str,
    process_logs_failed: bool,
    worktree_state_failed: bool,
    exit_code: int,
    transfer_detail: str | None = None,
    recorded_utc: str | None = None,
) -> dict[str, Any]:
    """Build a bounded, metadata-only ``pass_outcome`` block for ``sync-meta.json``."""
    effective_transfer = "ok" if transfer_status == "unchanged" else transfer_status
    status = derive_pass_status(
        transfer_status=effective_transfer,
        accounting_status=accounting_status,
        process_logs_failed=process_logs_failed,
        worktree_state_failed=worktree_state_failed,
        exit_code=exit_code,
    )
    payload: dict[str, Any] = {
        "status": status,
        "exit_code": int(exit_code),
        "recorded_utc": recorded_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "transfer_status": transfer_status,
        "accounting_status": accounting_status,
        "process_logs_failed": bool(process_logs_failed),
        "worktree_state_failed": bool(worktree_state_failed),
    }
    if transfer_detail:
        payload["transfer_detail"] = _status_text(
            transfer_detail, default="", limit=MAX_META_FIELD_CHARS
        )
        if not payload["transfer_detail"]:
            del payload["transfer_detail"]
    return payload


def validate_pass_outcome(
    metadata: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Validate optional ``pass_outcome`` and ``accounting`` blocks fail-closed."""
    has_po = "pass_outcome" in metadata
    has_acc = "accounting" in metadata
    if not has_po and not has_acc:
        return None, None
    if has_po != has_acc:
        raise OSError("incomplete pass_outcome metadata")

    po = metadata["pass_outcome"]
    acc = metadata["accounting"]
    if not isinstance(po, dict) or not isinstance(acc, dict):
        raise OSError("invalid pass_outcome metadata type")

    status = po.get("status")
    transfer_status = po.get("transfer_status")
    accounting_status = po.get("accounting_status")
    exit_code = po.get("exit_code")
    process_logs_failed = po.get("process_logs_failed")
    worktree_state_failed = po.get("worktree_state_failed")
    if (
        not isinstance(status, str)
        or status not in VALID_PASS_STATUSES
        or not isinstance(transfer_status, str)
        or transfer_status not in VALID_TRANSFER_STATUSES
        or not isinstance(accounting_status, str)
        or accounting_status not in VALID_ACCOUNTING_STATUSES
        or type(exit_code) is not int
        or exit_code < 0
        or type(process_logs_failed) is not bool
        or type(worktree_state_failed) is not bool
    ):
        raise OSError("invalid pass_outcome fields")
    _parse_utc(po.get("recorded_utc"))
    detail = po.get("transfer_detail")
    if detail is not None and (not isinstance(detail, str) or len(detail) > MAX_META_FIELD_CHARS):
        raise OSError("invalid pass_outcome transfer_detail")

    expected = derive_pass_status(
        transfer_status=transfer_status,
        accounting_status=accounting_status,
        process_logs_failed=process_logs_failed,
        worktree_state_failed=worktree_state_failed,
        exit_code=exit_code,
    )
    if status != expected:
        raise OSError("inconsistent pass_outcome status")
    if status == "failed" and exit_code == 0:
        raise OSError("inconsistent pass_outcome exit_code")

    if acc.get("status") != accounting_status:
        raise OSError("inconsistent accounting status")
    for key in _ACCOUNTING_BOOL_FIELDS:
        if type(acc.get(key)) is not bool:
            raise OSError(f"invalid accounting boolean field: {key}")
    for key in _ACCOUNTING_INT_FIELDS:
        val = acc.get(key)
        if type(val) is not int or val < 0:
            raise OSError(f"invalid accounting integer field: {key}")
    if acc["complete"] != (accounting_status in {"ok", "disabled"}):
        raise OSError("inconsistent accounting complete flag")
    if acc["budget_exceeded_count"] != (
        acc["row_budget_exceeded_count"] + acc["time_budget_exceeded_count"]
    ):
        raise OSError("inconsistent accounting budget count")
    if acc["failure_count"] != (acc["budget_exceeded_count"] + acc["other_failure_count"]):
        raise OSError("inconsistent accounting failure count")
    min_gaps = (
        acc["missing_transcript_count"]
        + int(acc["missing_store"])
        + int(acc["missing_source"])
    )
    if acc["gap_count"] < min_gaps:
        raise OSError("inconsistent accounting gap count")
    if (accounting_status == "failed") != (acc["failure_count"] > 0):
        raise OSError("inconsistent accounting failed status")
    if accounting_status == "incomplete" and not (
        acc["failure_count"] == 0 and acc["gap_count"] > 0
    ):
        raise OSError("inconsistent accounting incomplete status")
    if accounting_status == "deferred" and not (
        acc["failure_count"] == 0 and acc["gap_count"] == 0 and acc["deferred_count"] > 0
    ):
        raise OSError("inconsistent accounting deferred status")
    if accounting_status in {"ok", "disabled"} and (
        acc["failure_count"] != 0 or acc["gap_count"] != 0 or acc["deferred_count"] != 0
    ):
        raise OSError("inconsistent accounting clean status")

    return po, acc


def transfer_status_for_push(result: Any) -> str:
    """Classify a completed :class:`PushResult` for ``pass_outcome``."""
    if not result.ok:
        return "failed"
    if result.deferred_sessions or result.index_deferred or result.deferred_files:
        return "partial"
    if result.detail == "no session changes detected":
        return "unchanged"
    return "ok"


def prior_session_partial_streak(target: Target, machine: str) -> int:
    """Return the recorded ``session-state`` partial streak before a transfer pass."""
    status = target.sync_status(machine)
    if not status.supported or status.error or not isinstance(status.metadata, dict):
        return 0
    legs = status.metadata.get("sync_legs")
    if isinstance(legs, dict) and isinstance(legs.get("session-state"), dict):
        val = legs["session-state"].get("consecutive_partial_count")
        if type(val) is int and val >= 0:
            return val
    legacy = status.metadata.get("consecutive_partial_count")
    if type(legacy) is int and legacy >= 0:
        return legacy
    return 0


def session_deferrals_for_push(result: Any) -> tuple[str, ...] | None:
    """Return deferred session-transfer paths when *result* had deferrals, else ``None``."""
    if not result.ok:
        return None
    if result.deferred_files:
        return tuple(dict.fromkeys(str(path) for path in result.deferred_files))
    fallback = [f"session-state/{sid}" for sid in result.deferred_sessions]
    if result.index_deferred:
        fallback.append("session-store.db")
    return tuple(dict.fromkeys(fallback)) if fallback else None


def format_pass_summary(
    pass_outcome: dict[str, Any], accounting: SyncAccountingOutcome,
) -> str:
    """Format the single-line closeout summary separating transfer & accounting."""
    parts = [
        f"pass={_status_text(pass_outcome.get('status'))}",
        f"transfer={_status_text(pass_outcome.get('transfer_status'))}",
        f"accounting={accounting.format_summary()}",
    ]
    if pass_outcome.get("process_logs_failed"):
        parts.append("process_logs=failed")
    if pass_outcome.get("worktree_state_failed"):
        parts.append("worktree_state=failed")
    return "session-sync: summary " + " ".join(parts)


def persist_pass_outcome(
    target: Target,
    machine: str,
    *,
    transfer_status: str,
    accounting: SyncAccountingOutcome,
    process_logs_failed: bool,
    worktree_state_failed: bool,
    exit_code: int,
    transfer_detail: str | None = None,
    session_deferrals: tuple[str, ...] | None = None,
    prior_session_streak: int | None = None,
) -> dict[str, Any]:
    """Persist ``pass_outcome``/``accounting`` to target metadata and return resolved outcome."""
    outcome = build_pass_outcome(
        transfer_status=transfer_status,
        accounting_status=accounting.status,
        process_logs_failed=process_logs_failed,
        worktree_state_failed=worktree_state_failed,
        exit_code=exit_code,
        transfer_detail=transfer_detail,
    )
    accounting_meta = accounting.to_metadata()
    resolved = target.record_pass_outcome(
        machine,
        outcome,
        accounting_meta,
        session_deferrals=session_deferrals,
        prior_session_streak=prior_session_streak,
    )
    if resolved.get("transfer_status") == "unchanged":
        resolved = build_pass_outcome(
            transfer_status="ok",
            accounting_status=accounting.status,
            process_logs_failed=process_logs_failed,
            worktree_state_failed=worktree_state_failed,
            exit_code=exit_code,
            transfer_detail=transfer_detail,
            recorded_utc=resolved.get("recorded_utc"),
        )
    return resolved


def print_pass_summary(
    resolved: dict[str, Any], accounting: SyncAccountingOutcome, exit_code: int,
) -> None:
    """Emit the single-line pass closeout summary."""
    stream = sys.stderr if exit_code != 0 else sys.stdout
    print(format_pass_summary(resolved, accounting), file=stream)


def record_and_print_pass_summary(
    target: Target,
    machine: str,
    *,
    transfer_status: str,
    accounting: SyncAccountingOutcome,
    process_logs_failed: bool,
    worktree_state_failed: bool,
    exit_code: int,
    transfer_detail: str | None = None,
    session_deferrals: tuple[str, ...] | None = None,
    prior_session_streak: int | None = None,
) -> dict[str, Any]:
    """Persist ``pass_outcome``/``accounting`` to target metadata and print summary."""
    resolved = persist_pass_outcome(
        target,
        machine,
        transfer_status=transfer_status,
        accounting=accounting,
        process_logs_failed=process_logs_failed,
        worktree_state_failed=worktree_state_failed,
        exit_code=exit_code,
        transfer_detail=transfer_detail,
        session_deferrals=session_deferrals,
        prior_session_streak=prior_session_streak,
    )
    print_pass_summary(resolved, accounting, exit_code)
    return resolved


def print_pass_outcome_status(metadata: dict[str, Any]) -> None:
    """Render ``latest_status``, ``transfer_status``, and ``accounting`` for ``do_status``."""
    raw_po = metadata.get("pass_outcome")
    raw_acc = metadata.get("accounting")
    if raw_po is None and raw_acc is None:
        print(f"latest_status:  {_status_text(metadata.get('status'))}")
        print(f"transfer_status: {_status_text(metadata.get('status'))}")
        return
    if not isinstance(raw_po, dict):
        print(f"latest_status:  {_status_text(metadata.get('status'))}")
        print("pass_outcome:   (invalid pass_outcome metadata)")
        return

    print(f"latest_status:  {_status_text(raw_po.get('status'))}")
    t_status = _status_text(raw_po.get("transfer_status"))
    t_detail = raw_po.get("transfer_detail")
    if isinstance(t_detail, str) and t_detail:
        print(f"transfer_status: {t_status} ({_status_text(t_detail, limit=MAX_META_FIELD_CHARS)})")
    else:
        print(f"transfer_status: {t_status}")
    if raw_po.get("process_logs_failed") is True:
        print("process_logs:   failed")
    if raw_po.get("worktree_state_failed") is True:
        print("worktree_state: failed")

    if not isinstance(raw_acc, dict):
        print("accounting:     (invalid accounting metadata)")
        return
    print(f"accounting:     {_status_text(raw_acc.get('status'))}")
    for label, key in (
        ("updated", "updated_sessions"),
        ("deferred", "deferred_count"),
        ("missing_transcript", "missing_transcript_count"),
        ("row_budget_exceeded", "row_budget_exceeded_count"),
        ("time_budget_exceeded", "time_budget_exceeded_count"),
        ("other_failures", "other_failure_count"),
    ):
        print(f"  {label}: {_status_text(raw_acc.get(key, 0))}")
    if raw_acc.get("missing_store") is True:
        print("  missing_store: true")
    if raw_acc.get("missing_source") is True:
        print("  missing_source: true")
