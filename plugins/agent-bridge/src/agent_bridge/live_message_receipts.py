"""Inbox receipt evidence derived from the existing durable message rows."""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING, Any

from .models import LiveMessageReceipt, ResultField

if TYPE_CHECKING:
    from .db import Database
    from .result_snapshot import _TextBudget

_LEADING_AGENT_MESSAGE_TAG = re.compile(
    r"^(?:\s*<current_datetime>[^<]*</current_datetime>)*\s*<agent-message(?=\s|>)([^>]*)>",
    re.DOTALL,
)
_ATTR_RE = re.compile(r'(?:^|\s)([a-zA-Z0-9_-]+)="([^"]*)"(?=\s|$)')


def _root_bridge_envelope(event: dict[str, Any]) -> str | None:
    data = event.get("data") or {}
    if (
        event.get("type") != "user.message"
        or event.get("agentId")
        or data.get("agentId")
        or data.get("parentToolCallId")
        or data.get("source") != "agent-bridge"
    ):
        return None
    text = data.get("transformedContent")
    if text is None:
        text = data.get("content")
    return text if isinstance(text, str) else None


def consumed_message_id(event: dict[str, Any]) -> int | None:
    text = _root_bridge_envelope(event)
    if text is None:
        return None
    tag = _LEADING_AGENT_MESSAGE_TAG.match(text)
    if tag is None:
        return None
    ids = [value for key, value in _ATTR_RE.findall(tag.group(1)) if key == "msg-id"]
    return int(ids[0]) if len(ids) == 1 and re.fullmatch(r"[0-9]+", ids[0]) else None


def consumed_retained_handoff(
    event: dict[str, Any],
) -> tuple[int, str, str, str] | None:
    """Extract ``(message_id, retained_session, retained_consumer, retained_handoff)``
    only from the leading root ``agent-bridge`` envelope (never quoted prose)."""
    text = _root_bridge_envelope(event)
    if text is None:
        return None
    tag = _LEADING_AGENT_MESSAGE_TAG.match(text)
    if tag is None:
        return None
    attrs = dict(_ATTR_RE.findall(tag.group(1)))
    mid = attrs.get("msg-id")
    rsess = attrs.get("retained-session")
    rcons = attrs.get("retained-consumer")
    rhand = attrs.get("retained-handoff")
    if not (mid and mid.isdigit() and rsess and rcons and rhand):
        return None
    return int(mid), rsess, rcons, rhand


def record_consumption(db: Database, session_id: str, events: list[dict[str, Any]]) -> None:
    now = time.time()
    for event in events:
        message_id = consumed_message_id(event)
        if message_id is not None:
            updated = db.consume_live_message(session_id, message_id, now)
            if not updated:
                retained = consumed_retained_handoff(event)
                if retained is not None and hasattr(db, "consume_matched_retained_handoff"):
                    mid, rsess, rcons, rhand = retained
                    db.consume_matched_retained_handoff(
                        session_id,
                        mid,
                        retained_session=rsess,
                        retained_consumer=rcons,
                        retained_handoff=rhand,
                        now=now,
                    )
            observed = db.live_message_receipt(session_id, message_id)
            if observed is not None and observed["consumed_at"] is not None:
                generated = db.execute_read(
                    "SELECT 1 FROM live_messages WHERE id=? AND sender='bridge-status' "
                    "AND idempotency_key LIKE 'status-notice:%'", (message_id,),
                )
                if generated:
                    # Notice consumption remains a receipt, not feed ACK or a
                    # new transition that could recursively notify watchers.
                    continue
                from .status_store import StatusStore
                StatusStore(db).publish(
                    session_id, "message_consumed", f"consumed:{session_id}:{message_id}",
                    observed_at=observed["consumed_at"], evidence="root_model_facing",
                )


def receipt(db: Database, session_id: str, message_id: int) -> LiveMessageReceipt:
    row = db.live_message_receipt(session_id, message_id)
    if row is None:
        raise LookupError("live-message receipt is no longer available")
    return LiveMessageReceipt(**row)


def admission_evidence(
    db: Database, session_id: str, message_id: int, now: float, duplicate: bool,
) -> tuple[LiveMessageReceipt | None, bool]:
    """Retirement cannot revoke an already-committed admission result."""
    row = db.live_message_receipt(session_id, message_id)
    if row is not None:
        return LiveMessageReceipt(**row), True
    if duplicate:
        return None, False
    return LiveMessageReceipt(
        session_id=session_id, message_id=message_id, stage="admitted", admitted_at=now
    ), False


def project_inbox(inbox: list[dict[str, Any]] | None, max_items: int, budget: _TextBudget) -> ResultField:
    """Bound metadata using the snapshot's existing shared text budget."""
    if inbox is None:
        return ResultField(availability="unsupported_for_target", reason="inbox evidence was not supplied")
    messages = []
    for row in inbox[:max_items]:
        sender, sender_cut, _ = budget.clip(row.get("sender"), field_limit=128)
        kind, kind_cut, _ = budget.clip(row.get("kind"), field_limit=64)
        messages.append({
            "message_id": row["message_id"], "sender": sender, "kind": kind,
            "delivery": row["delivery"], "admitted_at": row["admitted_at"],
            "sdk_accepted_at": row["sdk_accepted_at"],
            "stage": "sdk_accepted" if row["sdk_accepted_at"] is not None else "admitted",
            "truncated": sender_cut or kind_cut,
        })
    return ResultField(
        availability="available", value=messages,
        reason="more pending messages omitted" if len(inbox) > max_items else None,
    )
