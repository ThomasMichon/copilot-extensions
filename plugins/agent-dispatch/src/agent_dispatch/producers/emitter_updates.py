"""Idempotent update-steering for deduplicated command-emitter tasks."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..identity import canonicalize_remote
from ..steering import logical_candidate_digest

_UPDATE_STEER_KEYS = frozenset({"fields", "idempotency_key", "message", "sender", "wake"})
_ASSIGNED_STEERABLE_STATUSES = frozenset({"claimed", "started", "suspended"})


def _is_assigned_steerable(matched: Mapping[str, Any]) -> bool:
    status = matched.get("status")
    if status in _ASSIGNED_STEERABLE_STATUSES:
        return True
    return bool(status == "queued" and int(matched.get("attempts") or 0) > 0)


def _matches_exact_ref_and_prompt(
    matched: Mapping[str, Any], fields: Mapping[str, Any],
) -> bool:
    """Treat matching explicit payload_ref + normalized prompt (with no inline payload) as unchanged."""
    ref = fields.get("payload_ref")
    if fields.get("payload_inline") is not None or not isinstance(ref, str) or not ref:
        return False
    if matched.get("payload_inline") is not None or matched.get("payload_ref") != ref:
        return False
    return (matched.get("prompt") or "") == (fields.get("prompt") or "")


def validate_update_steer(row: dict[str, Any], *, error_cls: type[ValueError]) -> None:
    """Validate optional ``update_steer`` block on an emitted JSON task spec."""
    steer = row.get("update_steer")
    if steer is None:
        return
    if not isinstance(steer, dict):
        raise error_cls("emitted task 'update_steer' must be a JSON object")
    extra = set(steer) - _UPDATE_STEER_KEYS
    if extra:
        raise error_cls(f"emitted task 'update_steer' has unknown key(s): {sorted(extra)}")
    if not isinstance(row.get("dedup_key"), str) or not row["dedup_key"].strip():
        raise error_cls("emitted task 'update_steer' requires a non-empty 'dedup_key'")
    if not isinstance(steer.get("fields"), dict):
        raise error_cls("emitted task 'update_steer.fields' must be a JSON object")
    idem = steer.get("idempotency_key")
    if not isinstance(idem, str) or not idem.strip():
        raise error_cls("emitted task 'update_steer.idempotency_key' must be a non-empty string")
    msg = steer.get("message")
    if msg is not None and not isinstance(msg, str):
        raise error_cls("emitted task 'update_steer.message' must be a string")
    sender = steer.get("sender")
    if sender is not None and (not isinstance(sender, str) or not sender.strip()):
        raise error_cls("emitted task 'update_steer.sender' must be a non-empty string")
    wake = steer.get("wake", True)
    if wake is not True:
        raise error_cls("emitted task 'update_steer.wake' must be true")


def matches_emitter_scope(matched: Mapping[str, Any], fields: Mapping[str, Any]) -> bool:
    """True only when ``matched`` belongs to the emitter's exact ``(repo, source, origin_ref, dedup_key)``."""
    dedup_key = fields.get("dedup_key")
    if not isinstance(dedup_key, str) or not dedup_key or matched.get("dedup_key") != dedup_key:
        return False
    if matched.get("source") != fields["source"] or matched.get("origin_ref") != fields["origin_ref"]:
        return False
    raw_repo = fields.get("repo")
    expected_repo = canonicalize_remote(raw_repo) if isinstance(raw_repo, str) else raw_repo
    return bool(matched.get("repo") == expected_repo)


def maybe_apply_update_steer(
    client: Any,
    spec: Mapping[str, Any],
    *,
    fields: Mapping[str, Any],
    matched: dict[str, Any],
    update_steer: Mapping[str, Any] | None,
    error_cls: type[ValueError],
) -> dict[str, Any]:
    """Idempotently deliver an updated candidate on an explicit dedup hit via ``emitter_steer``."""
    if update_steer is None:
        return matched
    if spec.get("managed_producer") is not None:
        raise error_cls("update_steer is not supported for managed_producer emitters")
    task_id = matched.get("id")
    if not isinstance(task_id, str) or not task_id:
        return matched
    disposition = matched.get("create_disposition")
    if disposition in ("created", "replayed"):
        return matched
    if disposition != "deduplicated":
        raise error_cls(
            "coordinator did not return create_disposition on task create response; "
            "refusing emitter update_steer against an unsupported coordinator"
        )
    if matched.get("observation_already_recorded"):
        return matched
    if not _is_assigned_steerable(matched):
        return matched
    if matched.get("awaiting_steer") or matched.get("hold_reason") is not None:
        return matched
    if not matches_emitter_scope(matched, fields):
        return matched
    current_digest = matched.get("candidate_digest")
    if current_digest is None and _matches_exact_ref_and_prompt(matched, fields):
        return matched
    if matched.get("candidate_digest_unavailable"):
        raise error_cls(
            "existing task's legacy payload blob is unavailable; refusing emitter update_steer"
        )
    if not isinstance(current_digest, str) or not current_digest:
        raise error_cls(
            "coordinator did not return candidate_digest on deduplicated task response; "
            "refusing emitter update_steer against an unsupported coordinator"
        )
    current_revision = matched.get("candidate_revision")
    if isinstance(current_revision, bool) or not isinstance(current_revision, int) or current_revision < 0:
        raise error_cls(
            "coordinator did not return candidate_revision on deduplicated task response; "
            "refusing emitter update_steer against an unsupported coordinator"
        )
    digest = logical_candidate_digest(
        payload_inline=fields.get("payload_inline"),
        payload_ref=fields.get("payload_ref"),
        prompt=fields.get("prompt"),
    )
    if current_digest == digest:
        return matched
    emitter_steer_fn = getattr(client, "emitter_steer", None)
    if not callable(emitter_steer_fn):
        raise error_cls("emitter task author does not support guarded emitter_steer")
    emitter_id = str(spec["id"])
    steered = emitter_steer_fn(
        task_id,
        fields=update_steer["fields"],
        idempotency_key=str(update_steer["idempotency_key"]).strip(),
        expected_candidate_digest=current_digest,
        expected_candidate_revision=current_revision,
        expected_repo=str(fields["repo"]),
        expected_source=str(fields["source"]),
        expected_origin_ref=str(fields["origin_ref"]),
        expected_dedup_key=str(fields["dedup_key"]),
        sender=update_steer.get("sender") or f"emitter:{emitter_id}",
        message=update_steer.get("message"),
        prompt=fields.get("prompt"),
        payload_inline=fields.get("payload_inline"),
        payload_ref=fields.get("payload_ref"),
    )
    if not isinstance(steered, dict):
        raise error_cls("emitter update_steer returned a non-object task response")
    return steered
