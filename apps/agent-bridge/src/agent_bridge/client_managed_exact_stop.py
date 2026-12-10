"""One negotiated exact stop attempt bound to the selected managed native conversation."""

from __future__ import annotations

import http.client
import json
import re
from typing import Any
from urllib.parse import quote

from .client_read_budget import ReadDeadlineExpired, command_deadline, remaining
from .managed_exact_stop import CAPABILITY

_NATIVE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")


def stop(
    client: Any,
    session_id: str,
    native_session_id: str,
    *,
    request_timeout: float | None = None,
) -> dict[str, Any]:
    """Stop only the selected local managed native conversation, without retry or fallback."""
    from .client import BridgeClientError, BridgeConnectionError
    from .client_protocol_floor import protocol_floored_request
    from .protocol import WORKTREE_NATIVE_RESUME_PROTOCOL_VERSION

    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("exact managed stop requires an exact managed session ID")
    if (
        not isinstance(native_session_id, str)
        or _NATIVE_ID_PATTERN.fullmatch(native_session_id) is None
    ):
        raise ValueError("exact managed stop requires an exact native session ID")
    attempted = False

    def mark_attempt() -> None:
        nonlocal attempted
        attempted = True

    def unknown() -> BridgeClientError:
        return BridgeClientError(502, {
            "code": "native_stop_unconfirmed",
            "session_id": session_id,
            "native_session_id": native_session_id,
            "message": "Stop outcome is unconfirmed; inspect this conversation before retrying",
            "reconnectable": False,
        })

    try:
        with command_deadline(request_timeout):
            send = protocol_floored_request(
                client, WORKTREE_NATIVE_RESUME_PROTOCOL_VERSION, capabilities={CAPABILITY: 1},
            )
            result = send(
                "POST",
                f"/api/v1/sessions/{quote(session_id, safe='')}/stop/exact",
                {"native_session_id": native_session_id},
                allow_retry=False,
                request_timeout=request_timeout,
                _on_request=mark_attempt,
            )
            remaining()
            if (
                not isinstance(result, dict)
                or result.get("session_id") != session_id
                or result.get("native_session_id") != native_session_id
                or result.get("status") != "stopped"
                or result.get("host_reclaimed") is not False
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
