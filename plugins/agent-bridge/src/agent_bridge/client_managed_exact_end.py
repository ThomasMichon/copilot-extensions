"""One negotiated exact end attempt bound to the selected managed native conversation."""

from __future__ import annotations

import http.client
import json
import re
from typing import Any
from urllib.parse import quote

from .client_read_budget import ReadDeadlineExpired, command_deadline, remaining
from .managed_exact_end import CAPABILITY

_NATIVE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")


def end(
    client: Any,
    session_id: str,
    native_session_id: str,
    *,
    if_idle: bool = False,
    request_timeout: float | None = None,
) -> dict[str, Any]:
    """End only the selected local managed native conversation, without retry or fallback."""
    from .client import BridgeClientError, BridgeConnectionError
    from .client_protocol_floor import protocol_floored_request
    from .protocol import WORKTREE_NATIVE_RESUME_PROTOCOL_VERSION

    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("exact managed end requires an exact managed session ID")
    if (
        not isinstance(native_session_id, str)
        or _NATIVE_ID_PATTERN.fullmatch(native_session_id) is None
    ):
        raise ValueError("exact managed end requires an exact native session ID")
    attempted = False

    def mark_attempt() -> None:
        nonlocal attempted
        attempted = True

    def unknown() -> BridgeClientError:
        return BridgeClientError(502, {
            "code": "native_end_unconfirmed",
            "session_id": session_id,
            "native_session_id": native_session_id,
            "message": "End outcome is unconfirmed; inspect this conversation before retrying",
            "reconnectable": False,
        })

    try:
        with command_deadline(request_timeout):
            send = protocol_floored_request(
                client, WORKTREE_NATIVE_RESUME_PROTOCOL_VERSION, capabilities={CAPABILITY: 1},
            )
            result = send(
                "POST",
                f"/api/v1/sessions/{quote(session_id, safe='')}/end/exact",
                {"native_session_id": native_session_id, "if_idle": bool(if_idle)},
                allow_retry=False,
                request_timeout=remaining(),
                _on_request=mark_attempt,
            )
            remaining()
            if (
                not isinstance(result, dict)
                or result.get("session_id") != session_id
                or result.get("native_session_id") != native_session_id
                or result.get("status") != "ended"
                or result.get("assignment_released") is not True
                or result.get("history_preserved") is not True
            ):
                raise unknown()
            return result
    except BridgeClientError as exc:
        if attempted and exc.status >= 500:
            detail = exc.detail
            if not (
                isinstance(detail, dict)
                and isinstance(detail.get("code"), str)
                and detail["code"]
            ):
                raise unknown() from exc
        raise
    except (
        BridgeConnectionError, OSError, http.client.HTTPException, UnicodeError,
        json.JSONDecodeError, ReadDeadlineExpired, KeyboardInterrupt,
    ) as exc:
        if attempted:
            raise unknown() from exc
        raise
