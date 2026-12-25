"""Reconcile legacy pre-publication policy with a retained exact create result."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import pr_creation_state, tracking

_RECEIPT_LIMIT = 2 * 1024 * 1024


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate creation receipt field")
        result[key] = value
    return result


def original_native_open_machine(
    record: tracking.WorktreeRecord, pr: tracking.PRRecord, head: str, receipt_path: Path,
) -> str:
    """Require both the pre-push plaintext decision and the original numbered result."""
    creation = pr.creation
    if not (
        pr.attribution_mode == "true" and pr.attribution_explicit
        and pr_creation_state._bound(pr) and creation.get("owner") == pr_creation_state.owner(record)
        and creation.get("phase") == "publishing" and creation.get("push_head") == head
        and creation.get("push_binding") == pr_creation_state._publication_binding(pr)
        and record.machine and record.machine == record.execution_machine
    ):
        return ""
    if not receipt_path.is_absolute() or not receipt_path.is_file():
        return ""
    try:
        with receipt_path.open("rb") as stream:
            raw = stream.read(_RECEIPT_LIMIT + 1)
        if len(raw) > _RECEIPT_LIMIT:
            return ""
        original = json.loads(raw, object_pairs_hook=_unique_pairs)
    except (OSError, ValueError, RecursionError):
        return ""
    if not isinstance(original, dict):
        return ""
    if (
        original.get("success") is not True or original.get("pr_opened") is not True
        or original.get("pr_existing") not in (False, None)
        or original.get("dry_run") not in (False, None)
        or original.get("pr_head_observation_error") or original.get("pr_open_error")
        or original.get("provider") != pr.provider or original.get("repo") != pr.repo
        or original.get("worktree_id") != record.worktree_id or original.get("number") != pr.number
        or original.get("url") != pr.url or original.get("branch") != pr.branch
        or original.get("head_sha") != head
    ):
        return ""
    return record.machine
