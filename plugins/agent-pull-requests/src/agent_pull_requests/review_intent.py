"""Review intent/receipt data validation; ReplayStore remains the only owner."""

from __future__ import annotations

import copy
import json
import math
import re
from typing import Any, cast

from .review_workspace import _digest, _scope

SCHEMA = "agent-pull-requests.review-intent"
MAX_ACTIONS = 16
MAX_OPERATIONS = 1024
MAX_INTENT_BYTES = 256 * 1024
LEGACY_VERDICTS: tuple[str, ...] = ("APPROVED", "CHANGES_REQUESTED")
EXPANDED_VERDICTS: tuple[str, ...] = (
    "APPROVED_WITH_SUGGESTIONS",
    "NO_VOTE",
    "WAITING_FOR_AUTHOR",
    "REJECTED",
)
SUPPORTED_VERDICTS: tuple[str, ...] = (*LEGACY_VERDICTS, *EXPANDED_VERDICTS)
Document = dict[str, Any]


def uses_expanded_verdicts(selected: Document) -> bool:
    return any(
        action.get("kind") == "verdict" and action.get("verdict") in EXPANDED_VERDICTS
        for action in selected.get("actions", [])
    )


def validate_expanded_verdict_extension(document: Document) -> tuple[str, ...]:
    if "review_verdict_version" not in document:
        return ()
    if type(document["review_verdict_version"]) is not int or document["review_verdict_version"] != 1:
        from .watch_replay_store import ReplayStoreInvalid
        raise ReplayStoreInvalid("unsupported expanded review verdict storage contract")
    return ("review_verdict_version",)


def require_verdict_adoption(document: Document, selected: Document) -> None:
    if uses_expanded_verdicts(selected) and document.get("review_verdict_version") != 1:
        from .watch_replay_store import ReplayStoreInvalid
        raise ReplayStoreInvalid("expanded review verdicts require explicit storage adoption")


def adopt_expanded_verdicts(
    store: Any, *, lifecycle_checkpoint: Any, expires_at: int,
    checkpoint: Any = None,
) -> Document:
    """Explicit orthogonal extension; the existing owner excludes old strict readers."""
    if not callable(lifecycle_checkpoint):
        raise ValueError("actual reader lifecycle checkpoint required")

    def combined_checkpoint() -> None:
        if checkpoint is not None:
            checkpoint()
        lifecycle_checkpoint()

    def adopt(document: Document) -> Document:
        lifecycle_checkpoint()
        status = "already_adopted" if "review_verdict_version" in document else "adopted"
        document["review_verdict_version"] = 1
        store._validate_owner(document)
        lifecycle_checkpoint()
        return {"status": status, "verdicts": list(SUPPORTED_VERDICTS)}

    result: Document = store._review_transaction(
        adopt, expires_at=expires_at, checkpoint=combined_checkpoint,
    )
    return result


def expanded_verdicts_state(
    store: Any, operation_id: str, scope: Document, *, expires_at: int,
    checkpoint: Any = None,
) -> tuple[bool, bool]:
    """Read-only check: (adopted, operation_already_admitted)."""
    canonical = _scope(scope)

    def check(document: Document) -> tuple[bool, bool]:
        adopted = document.get("review_verdict_version") == 1
        exists = any(
            row["intent"]["operation_id"] == operation_id
            and row["intent"]["scope"] == canonical
            and (
                not isinstance(row.get("selection"), dict)
                or row["selection"].get("stage") != "prepared"
            )
            for row in document["reviews"]
        )
        return adopted, exists

    result: tuple[bool, bool] = store._review_transaction(
        check, expires_at=expires_at, checkpoint=checkpoint, persist=False,
    )
    return result


def encoded(value: object) -> bytes:
    return json.dumps(value, allow_nan=False).encode("utf-8")


def text(value: object, limit: int = 256) -> str:
    if not isinstance(value, str) or not value or len(value) > limit or any(ord(c) < 32 for c in value):
        raise ValueError("invalid review identity")
    return value


def identifier(value: object) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError("review requires a full content identity")
    return value


def revision(value: object) -> Document:
    if not isinstance(value, dict) or set(value) != {"head_sha", "common_sha", "iteration"}:
        raise ValueError("invalid review revision")
    for name in ("head_sha", "common_sha"):
        if not isinstance(value[name], str) or re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", value[name]) is None:
            raise ValueError("review requires exact source objects")
    if len(value["head_sha"]) != len(value["common_sha"]) or type(value["iteration"]) is not int or value["iteration"] <= 0:
        raise ValueError("invalid review source iteration")
    return copy.deepcopy(value)


def intent(
    value: object, *, persisted: bool = False, versions: tuple[int, ...] = (1,),
    expanded_verdicts: bool = True,
) -> Document:
    """Validate selected data, not authority or evidence that it was reviewed."""
    if not isinstance(value, dict) or set(value) != {
        "schema", "version", "operation_id", "scope", "generation_id", "source_id", "revision", "actions",
    } or value["schema"] != SCHEMA or type(value["version"]) is not int or (
        value["version"] not in (1, 2) or value["version"] not in versions
    ):
        raise ValueError("invalid review intent")
    result = copy.deepcopy(value)
    text(result["operation_id"], 128)
    result["scope"] = _scope(result["scope"])
    identifier(result["generation_id"])
    identifier(result["source_id"])
    result["revision"] = revision(result["revision"])
    actions = result["actions"]
    if not isinstance(actions, list) or not 1 <= len(actions) <= MAX_ACTIONS:
        raise ValueError("review requires bounded selected actions")
    identities = set()
    prepared_comments = set()
    prepared_writes = set()
    for action in actions:
        if not isinstance(action, dict):
            raise ValueError("invalid selected review action")
        identity = text(action.get("id"), 128)
        if identity in identities:
            raise ValueError("duplicate review action identity")
        identities.add(identity)
        kind = action.get("kind")
        fields = {
            "comment": {"id", "kind", "body"},
            "reply": {"id", "kind", "body", "thread_id"},
            "edit_owned_comment": {"id", "kind", "body", "thread_id", "comment_id", "expected_content_id"},
            "verdict": {"id", "kind", "verdict"},
        }
        if result["version"] == 2:
            for name in ("comment", "reply", "edit_owned_comment"):
                fields[name].add("preparation")
        if not isinstance(kind, str) or kind not in fields or set(action) != fields[kind]:
            raise ValueError("unsupported or malformed review action")
        if "body" in action and (
            not isinstance(action["body"], str) or not action["body"].strip()
            or len(action["body"].encode("utf-8")) > 64 * 1024 or "\0" in action["body"]
        ):
            raise ValueError("invalid selected review body")
        if result["version"] == 2 and "body" in action:
            from .review_preparation import validate
            action["preparation"] = validate(action["preparation"], action["body"])
            prepared = action["preparation"]["identity"]
            if prepared["comment_id"] in prepared_comments or prepared["write_id"] in prepared_writes:
                raise ValueError("prepared actions require distinct comment and write identities")
            prepared_comments.add(prepared["comment_id"])
            prepared_writes.add(prepared["write_id"])
        for name in ("thread_id", "comment_id"):
            if name in action and (type(action[name]) is not int or action[name] <= 0):
                raise ValueError("review requires a positive native identity")
        if "expected_content_id" in action:
            identifier(action["expected_content_id"])
        allowed_votes = SUPPORTED_VERDICTS if expanded_verdicts else LEGACY_VERDICTS
        votes = (
            (*allowed_votes, "COMMENTED")
            if persisted and result["version"] == 1 else allowed_votes
        )
        if kind == "verdict" and action["verdict"] not in votes:
            raise ValueError("review requires a supported explicit vote; COMMENTED has no vote action")
    if len(encoded(result)) > MAX_INTENT_BYTES:
        raise ValueError("review intent exceeds its byte limit")
    return result


def receipt(value: object, *, operation: Document, action: Document, limit: int) -> Document:
    if not isinstance(value, dict) or set(value) != {"origin", "platform_ids", "proof"}:
        raise ValueError("invalid action receipt")
    if value["origin"] not in ("response", "attributable_readback", "no_send"):
        raise ValueError("unsupported receipt origin")
    ids = value["platform_ids"]
    if not isinstance(ids, dict) or len(ids) > 8:
        raise ValueError("invalid native receipt identities")
    for name, identity in ids.items():
        text(name, 64)
        if not (type(identity) is int and 0 < identity <= 2**63 - 1):
            text(identity)
    if value["origin"] != "no_send" and not ids:
        raise ValueError("confirmation requires native identities")
    if value["origin"] == "no_send" and ids:
        raise ValueError("no-send evidence cannot claim native effects")
    if value["origin"] == "attributable_readback":
        if not ({"event_id", "action_marker"} & set(ids)):
            raise ValueError("current value or reviewer identity is not effect attribution")
        if value["proof"] != {
            "operation_id": operation["intent"]["operation_id"], "action_id": action["id"],
            "scope_id": _digest(operation["intent"]["scope"]), "intent_id": operation["intent_id"],
        }:
            raise ValueError("receipt attribution does not match the selected intent")
    elif value["proof"] is not None:
        raise ValueError("unexpected receipt proof")
    if len(encoded(value)) > limit:
        raise ValueError("native receipt exceeds its reserved shape")
    return copy.deepcopy(value)


def confirms(value: Document, selected: Document, scope: Document) -> bool:
    """Native target consistency, not authentication of the effect owner."""
    if value["origin"] == "no_send":
        return False
    ids = value["platform_ids"]
    if selected["kind"] in ("comment", "reply", "edit_owned_comment"):
        if not all(type(ids.get(name)) is int and ids[name] > 0 for name in ("thread_id", "comment_id")):
            return False
        return all(ids[name] == selected[name] for name in ("thread_id", "comment_id") if name in selected)
    return cast(bool, selected["verdict"] != "COMMENTED" and ids.get("reviewer_id") == scope["principal_id"])


def new_operation(
    selected: Document, *, created_at: float, receipt_bytes: int, mappings: bool = False,
) -> Document:
    """Reserve one final intent and its eventual attempt/receipt growth."""
    operation: Document = {
        "intent": copy.deepcopy(selected), "intent_id": _digest(selected), "created_at": created_at,
        "actions": [{"id": action["id"], "state": "unattempted", "attempt_id": None, "receipt": None}
                    for action in selected["actions"]],
    }
    operation["reserved_bytes"] = (
        len(encoded(operation)) + len(selected["actions"]) * (receipt_bytes + 512) + 1024
    )
    if mappings:
        from .review_comment_mapping import reserve
        reserve(operation)
    return operation


def validate_operations(
    operations: object, *, receipt_bytes: int, review_bytes: int, versions: tuple[int, ...] = (1,),
    selections: bool = False, mappings: bool = False, retained_active: bool = False,
    expanded_verdicts: bool = False,
) -> None:
    if not isinstance(operations, list) or len(operations) > MAX_OPERATIONS:
        raise ValueError("invalid persisted review operations")
    identities = set()
    write_ids = set()
    for operation in operations:
        names = {"intent", "intent_id", "reserved_bytes", "created_at", "actions"}
        if isinstance(operation, dict) and "recovery_only" in operation:
            if not retained_active or operation["recovery_only"] is not True:
                raise ValueError("unsupported retained active review operation")
            names.add("recovery_only")
        if mappings and isinstance(operation, dict) and "comment_observations" in operation:
            names.add("comment_observations")
        selection = operation.get("selection") if isinstance(operation, dict) else None
        if selections and isinstance(operation, dict) and "selection" in operation:
            names.add("selection")
            if not isinstance(selection, dict) or set(selection) != {"input_id", "stage"}:
                raise ValueError("invalid retained review selection")
            identifier(selection["input_id"])
            if selection["stage"] not in ("prepared", "admitted"):
                raise ValueError("invalid retained review selection stage")
        if not isinstance(operation, dict) or set(operation) != names:
            raise ValueError("invalid persisted review operation")
        selected = intent(
            operation["intent"], persisted=True, versions=versions,
            expanded_verdicts=expanded_verdicts,
        )
        if "recovery_only" in operation and (
            selected["version"] != 1 or selection is not None
            or "comment_observations" in operation
        ):
            raise ValueError("retained active recovery requires the original version-one operation")
        if selection is not None and selected["version"] != 2:
            raise ValueError("retained selection requires prepared intent")
        identity = selected["operation_id"]
        if identity in identities or operation["intent_id"] != _digest(selected):
            raise ValueError("persisted review intent identity mismatch")
        identities.add(identity)
        if selected["version"] == 2:
            for action in selected["actions"]:
                if "preparation" in action:
                    write = action["preparation"]["identity"]["write_id"]
                    if write in write_ids:
                        raise ValueError("prepared write identity already belongs to another action")
                    write_ids.add(write)
        if type(operation["created_at"]) not in (int, float) or not math.isfinite(operation["created_at"]):
            raise ValueError("invalid review creation time")
        actions = operation["actions"]
        if not isinstance(actions, list) or len(actions) != len(selected["actions"]):
            raise ValueError("persisted review actions are incomplete")
        for state, chosen in zip(actions, selected["actions"]):
            if not isinstance(state, dict) or set(state) != {"id", "state", "attempt_id", "receipt"}:
                raise ValueError("invalid persisted action state")
            if state["id"] != chosen["id"] or state["state"] not in ("unattempted", "unknown", "confirmed"):
                raise ValueError("persisted review action mismatch")
            if selection is not None and selection["stage"] == "prepared" and state["state"] != "unattempted":
                raise ValueError("pre-approval selection cannot contain an execution attempt")
            if state["state"] == "unattempted":
                if state["attempt_id"] is not None or state["receipt"] is not None:
                    raise ValueError("unattempted review action has an effect")
            else:
                text(state["attempt_id"], 128)
                if state["receipt"] is not None:
                    receipt(state["receipt"], operation=operation, action=state, limit=receipt_bytes)
                if state["state"] == "confirmed" and (
                    state["receipt"] is None or not confirms(state["receipt"], chosen, selected["scope"])
                ):
                    raise ValueError("confirmed review action lacks a native receipt")
        # Recovery-only metadata uses the original fixed overhead, not a new receipt reservation.
        reserved = {"intent": selected, "intent_id": _digest(selected), "created_at": operation["created_at"],
                    "actions": [{"id": a["id"], "state": "unattempted", "attempt_id": None, "receipt": None}
                                for a in selected["actions"]]}
        if selection is not None:
            reserved["selection"] = selection
        required = len(encoded(reserved)) + len(actions) * (receipt_bytes + 512) + 1024
        if mappings:
            from .review_comment_mapping import validate
            required += validate(operation, enabled=True)
        if type(operation["reserved_bytes"]) is not int or operation["reserved_bytes"] < required:
            raise ValueError("review operation lost its receipt reservation")
        if len(encoded(operation)) > operation["reserved_bytes"]:
            raise ValueError("review outcome exceeds its admitted reservation")
    if 1024 + sum(operation["reserved_bytes"] for operation in operations) > review_bytes:
        raise ValueError("review reservations exceed owner capacity")
