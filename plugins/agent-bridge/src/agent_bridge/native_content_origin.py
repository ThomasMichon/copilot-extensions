"""Completed-result provenance, independent of native transport enrollment."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .acp_client import AcpClient
    from .session_manager import Session


@dataclass(frozen=True)
class NativeContentSource:
    """The actual client and conversation retained at ordinary turn admission."""

    client: AcpClient
    native_session_id: str

    def matches(self, session: Session) -> bool:
        """Require the admitted client still to serve the admitted conversation."""
        return (
            session.client is self.client
            and session.acp_session_id == self.native_session_id
            and self.client.acp_session_id == self.native_session_id
        )


def capture_source(session: Session) -> NativeContentSource | None:
    """Capture only matching, concrete ACP identities; never enroll a transport."""
    client = session.client
    native_id = session.acp_session_id
    if (
        client is None
        or not isinstance(native_id, str)
        or not native_id
        or client.acp_session_id != native_id
    ):
        return None
    return NativeContentSource(client, native_id)


def _digest(
    session_id: str, turn_index: int, native_session_id: str,
    response_text: str, stop_reason: str | None, completed_at: float,
) -> str:
    content = json.dumps(
        [session_id, turn_index, native_session_id, response_text, stop_reason, completed_at],
        ensure_ascii=True, separators=(",", ":"), allow_nan=False,
    )
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def completed_origin(
    *, session_id: str, turn_index: int, native_session_id: str,
    response_text: str, stop_reason: str | None, completed_at: float,
) -> str:
    """Bind the completed response bytes to their original native conversation."""
    return json.dumps({
        "version": 1,
        "native_session_id": native_session_id,
        "content_sha256": _digest(
            session_id, turn_index, native_session_id, response_text, stop_reason, completed_at,
        ),
    }, separators=(",", ":"))


def has_completed_origin(row: dict[str, Any], native_session_id: str | None) -> bool:
    """Refuse old, malformed, replaced or subsequently rewritten result content."""
    raw = row.get("native_content_origin_json")
    if not isinstance(raw, str) or not native_session_id:
        return False
    try:
        origin = json.loads(raw)
        if (
            not isinstance(origin, dict)
            or type(origin.get("version")) is not int
            or origin["version"] != 1
            or origin.get("native_session_id") != native_session_id
            or not isinstance(row.get("session_id"), str)
            or type(row.get("turn_index")) is not int
            or not isinstance(row.get("response_text"), str)
            or row.get("stop_reason") is not None and not isinstance(row["stop_reason"], str)
            or type(row.get("completed_at")) not in (int, float)
        ):
            return False
        return origin.get("content_sha256") == _digest(
            row["session_id"], row["turn_index"], native_session_id,
            row["response_text"], row.get("stop_reason"), row["completed_at"],
        )
    except (ValueError, TypeError, OverflowError):
        return False
