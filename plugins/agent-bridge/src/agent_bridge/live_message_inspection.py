"""Bounded original-body inspection for one exact admitted live message."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel

from .live_message_models import LiveMessageReceipt

if TYPE_CHECKING:
    from .db import Database

LIVE_MESSAGE_INSPECTION_CAPABILITY = "live_message_inspection"
LIVE_MESSAGE_INSPECTION_CAPABILITY_VERSION = 1
DEFAULT_MAX_BODY_CHARS = 4000
MAX_INSPECTION_BODY_CHARS = 20000
__all__ = [
    "DEFAULT_MAX_BODY_CHARS", "LIVE_MESSAGE_INSPECTION_CAPABILITY",
    "LIVE_MESSAGE_INSPECTION_CAPABILITY_VERSION", "LiveMessageInspection",
    "MAX_INSPECTION_BODY_CHARS", "inspect",
]


class LiveMessageInspection(BaseModel):
    """The original attributed body plus its unchanged receipt; never a reply."""

    session_id: str
    message_id: int
    sender: str
    kind: str
    delivery: str
    availability: Literal["available", "withheld_control"]
    body: str | None = None
    body_chars: int | None = None
    returned_chars: int = 0
    truncated: bool = False
    max_body_chars: int
    receipt: LiveMessageReceipt


def inspect(
    db: Database, session_id: str, message_id: int,
    max_body_chars: int = DEFAULT_MAX_BODY_CHARS,
) -> LiveMessageInspection:
    """Read without following aliases, moving a cursor, or changing custody."""
    row = db.live_message_inspection(session_id, message_id, max_body_chars)
    if row is None:
        raise LookupError(
            "no retained message evidence for this id in this exact session; "
            "this does not show that the message was not admitted"
        )
    body = row["body"]
    control = body is None
    returned = 0 if control else len(body)
    return LiveMessageInspection(
        session_id=session_id, message_id=message_id,
        sender=row["sender"], kind=row["kind"], delivery=row["delivery"],
        availability="withheld_control" if control else "available",
        body=body, body_chars=row["body_chars"], returned_chars=returned,
        truncated=not control and returned < (row["body_chars"] or 0),
        max_body_chars=max_body_chars,
        receipt=LiveMessageReceipt(**row["receipt"]),
    )
