"""One negotiated exact end/stop attempt bound to a local represented CLI/mux session."""

from __future__ import annotations

import http.client
import json
import re
from typing import Any, Literal
from urllib.parse import quote

from .client_read_budget import ReadDeadlineExpired, command_deadline, remaining
from .live_exact_end import CAPABILITY, STOP_CAPABILITY

_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")


def _retire(
    client: Any,
    session_id: str,
    worktree_id: str,
    *,
    verb: Literal["end", "stop"],
    if_idle: bool = False,
    force: bool = False,
    dry_run: bool = False,
    request_timeout: float | None = None,
) -> dict[str, Any]:
    from .client import BridgeClientError, BridgeConnectionError
    from .client_protocol_floor import protocol_floored_request
    from .protocol import WORKTREE_NATIVE_RESUME_PROTOCOL_VERSION

    if not isinstance(session_id, str) or _ID_PATTERN.fullmatch(session_id) is None:
        raise ValueError(f"exact live {verb} requires an exact native session ID")
    if not isinstance(worktree_id, str) or _ID_PATTERN.fullmatch(worktree_id) is None:
        raise ValueError(f"exact live {verb} requires an exact worktree ID")

    capability = CAPABILITY if verb == "end" else STOP_CAPABILITY
    unconfirmed_code = "native_end_unconfirmed" if verb == "end" else "native_stop_unconfirmed"
    attempted = False

    def mark_attempt() -> None:
        nonlocal attempted
        attempted = True

    def unknown() -> BridgeClientError:
        return BridgeClientError(502, {
            "code": unconfirmed_code,
            "session_id": session_id,
            "native_session_id": session_id,
            "worktree_id": worktree_id,
            "message": f"{verb.capitalize()} outcome is unconfirmed; inspect this conversation before retrying",
            "reconnectable": False,
        })

    body: dict[str, Any] = {
        "worktree_id": worktree_id,
        "force": bool(force),
        "dry_run": bool(dry_run),
    }
    if verb == "end":
        body["if_idle"] = bool(if_idle)

    expected_status = "dry_run" if dry_run else ("ended" if verb == "end" else "stopped")

    try:
        with command_deadline(request_timeout):
            send = protocol_floored_request(
                client, WORKTREE_NATIVE_RESUME_PROTOCOL_VERSION, capabilities={capability: 1},
            )
            result = send(
                "POST",
                f"/api/v1/live-sessions/{quote(session_id, safe='')}/{verb}/exact",
                body,
                allow_retry=False,
                request_timeout=remaining(),
                _on_request=mark_attempt,
            )
            remaining()
            if (
                not isinstance(result, dict)
                or result.get("session_id") != session_id
                or result.get("native_session_id") != session_id
                or result.get("worktree_id") != worktree_id
                or result.get("status") != expected_status
                or result.get("history_preserved") is not True
                or bool(result.get("dry_run")) is not bool(dry_run)
            ):
                raise unknown()
            if verb == "end" and not dry_run and result.get("assignment_released") is not True:
                raise unknown()
            if verb == "stop" and result.get("host_reclaimed") is not False:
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


def end(
    client: Any,
    session_id: str,
    worktree_id: str,
    *,
    if_idle: bool = False,
    force: bool = False,
    dry_run: bool = False,
    request_timeout: float | None = None,
) -> dict[str, Any]:
    """End one exact local represented CLI/mux session without retry or fallback."""
    return _retire(
        client,
        session_id,
        worktree_id,
        verb="end",
        if_idle=if_idle,
        force=force,
        dry_run=dry_run,
        request_timeout=request_timeout,
    )


def stop(
    client: Any,
    session_id: str,
    worktree_id: str,
    *,
    force: bool = False,
    dry_run: bool = False,
    request_timeout: float | None = None,
) -> dict[str, Any]:
    """Stop one exact local represented CLI/mux session without retry or fallback."""
    return _retire(
        client,
        session_id,
        worktree_id,
        verb="stop",
        force=force,
        dry_run=dry_run,
        request_timeout=request_timeout,
    )
