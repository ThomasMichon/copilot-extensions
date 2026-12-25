"""Durable task metadata selecting, but never authorizing, creator settlement."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from .handoff_claim_release import handoff_worktree, is_handoff_task
from .queue_common import Task
from .queue_records import TaskError

if TYPE_CHECKING:
    from .queue import TaskQueue

CONTRACT = "context-handoff-creator-claim/v1"
FIELDS = ("machine", "project", "worktree_id", "creation_nonce", "claim_nonce", "kind", "ref")
_SELECTOR_RE = re.compile(r"[A-Za-z0-9_.:@-]{1,256}")


def validated_binding(
    binding: object, task: dict[str, Any], *, allow_legacy_machine: bool = False,
) -> dict[str, str]:
    """Check the selector's shape and target, not the provider's historical proof."""
    if not isinstance(binding, dict) or binding.get("contract") != CONTRACT:
        raise TaskError("unsupported or missing creator claim binding contract")
    if any(
        not isinstance(binding.get(key), str) or not _SELECTOR_RE.fullmatch(binding[key])
        for key in FIELDS
    ):
        raise TaskError("invalid creator claim binding")
    raw_legacy = binding.get("legacy_machine")
    if raw_legacy is not None and (
        not isinstance(raw_legacy, str) or not _SELECTOR_RE.fullmatch(raw_legacy)
    ):
        raise TaskError("invalid creator claim binding")
    if (
        not is_handoff_task(task) or binding["kind"] != "task"
        or binding["ref"] != task.get("id")
        or binding["worktree_id"] != handoff_worktree(task)
    ):
        raise TaskError("creator claim binding does not match the handoff target")
    target = task.get("target_machine")
    machine = binding["machine"].casefold()
    selected = {"contract": CONTRACT, **{key: binding[key] for key in FIELDS}}
    if raw_legacy is not None:
        if (
            not allow_legacy_machine or not target or raw_legacy.casefold() != str(target).casefold()
            or raw_legacy.casefold() == machine
        ):
            raise TaskError("creator claim binding does not match the handoff target")
        selected["legacy_machine"] = raw_legacy
    elif target and machine != str(target).casefold():
        raise TaskError("creator claim binding does not match the handoff target")
    return selected


def is_canonicalized_incarnation(existing: dict[str, str], candidate: dict[str, str]) -> bool:
    """True iff candidate keeps the exact same incarnation while canonicalizing a legacy machine."""
    return (
        "legacy_machine" not in existing
        and "legacy_machine" in candidate
        and candidate["legacy_machine"].casefold() == existing["machine"].casefold()
        and all(
            candidate[key] == existing[key]
            for key in ("project", "worktree_id", "creation_nonce", "claim_nonce", "kind", "ref")
        )
    )


def bind_claim(
    queue: TaskQueue, task_id: str, binding: object, *, legacy_machine_verified: bool = False,
) -> Task:
    """Bind once, including a terminal creation race, without changing task custody."""
    from dataclasses import asdict

    with queue._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        task = queue._fetch(conn, task_id)
        if task is None:
            raise TaskError(f"no such task: {task_id}")
        task_data = asdict(task)
        selected = validated_binding(binding, task_data, allow_legacy_machine=legacy_machine_verified)
        canonicalized = False
        if task.handoff_claim is not None:
            existing = validated_binding(task.handoff_claim, task_data, allow_legacy_machine=True)
            if existing == selected:
                return task
            if not (legacy_machine_verified and is_canonicalized_incarnation(existing, selected)):
                raise TaskError("creator claim is already bound to another incarnation")
            canonicalized = True
        ts = queue._now(None)
        conn.execute(
            "UPDATE tasks SET handoff_claim=?,updated_at=? WHERE id=?",
            (json.dumps(selected, sort_keys=True), ts, task_id),
        )
        note = "exact creator claim binding recorded"
        if "legacy_machine" in selected:
            verb = "canonicalized" if canonicalized else "recorded"
            note = (
                f"provider-qualified historical creator claim binding {verb} "
                f"(legacy_machine={selected['legacy_machine']}, machine={selected['machine']})"
            )
        queue._audit(
            conn, task_id, ts=ts, from_status=task.status, to_status=task.status,
            note=note,
        )
        bound = queue._fetch(conn, task_id)
        assert bound is not None
        return bound
