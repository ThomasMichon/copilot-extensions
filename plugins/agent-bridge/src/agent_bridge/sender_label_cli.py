"""Resilient automatic sender labels and bare-UUID specialized delivery."""

from __future__ import annotations

import argparse
import os
import re
import socket
import subprocess
import sys
from typing import Any, cast
import uuid

_SAFE_SENDER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]*$")
_DISALLOWED_SENDER_CHARS = re.compile(r"[^A-Za-z0-9._:@-]+")
_MAX_SENDER_LABEL_LENGTH = 128
_FALLBACK_SENDER_LABEL = "unknown-sender"
_UNSET = object()


def sanitize_sender_label(value: object) -> str | None:
    """Return a deterministic valid ASCII display label, or None if unusable."""
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate:
        return None
    if (
        len(candidate) <= _MAX_SENDER_LABEL_LENGTH
        and candidate != "__default__"
        and _SAFE_SENDER_ID.fullmatch(candidate) is not None
    ):
        return candidate
    sanitized = _DISALLOWED_SENDER_CHARS.sub("-", candidate)
    sanitized = sanitized.lstrip("._:@-").rstrip("-")
    if len(sanitized) > _MAX_SENDER_LABEL_LENGTH:
        sanitized = sanitized[:_MAX_SENDER_LABEL_LENGTH].rstrip("-")
    if (
        not sanitized
        or sanitized == "__default__"
        or _SAFE_SENDER_ID.fullmatch(sanitized) is None
    ):
        return None
    return sanitized


def caller_worktree_handle(core: Any) -> str | None:
    wt_dir = core._worktrees_get("worktree-dir")
    if not wt_dir:
        return None
    cleaned = wt_dir.strip().rstrip("/\\")
    if not cleaned or (len(cleaned) == 2 and cleaned[1] == ":"):
        return None
    return re.split(r"[/\\]", cleaned)[-1] or None


def cached_caller_worktree_handle(args: argparse.Namespace, handle_fn: Any) -> str | None:
    cached = getattr(args, "_cached_caller_worktree_handle", _UNSET)
    if cached is not _UNSET:
        return cast(str | None, cached)
    try:
        handle = handle_fn()
    except (OSError, subprocess.SubprocessError, TimeoutError, UnicodeError, RuntimeError):
        handle = None
    try:
        args._cached_caller_worktree_handle = handle
    except (AttributeError, TypeError):
        pass
    return cast(str | None, handle)


def live_reply_to(args: argparse.Namespace, *, core: Any, handle_fn: Any) -> str | None:
    pinned = getattr(args, "_pinned_reply_to", _UNSET)
    if pinned is not _UNSET:
        return cast(str | None, pinned)
    from .live_peer_address import caller_reply_address

    return caller_reply_address(
        args,
        lambda: core._get_client(),
        lambda: cached_caller_worktree_handle(args, handle_fn),
    )


def live_sender_label(args: argparse.Namespace, *, handle_fn: Any) -> str:
    explicit = getattr(args, "sender", None)
    if explicit:
        return cast(str, explicit)
    pinned = getattr(args, "_pinned_sender", None)
    if isinstance(pinned, str) and pinned:
        return pinned
    candidates: list[object] = [
        cached_caller_worktree_handle(args, handle_fn),
        os.environ.get("USER"),
    ]
    try:
        candidates.append(socket.gethostname())
    except OSError:
        pass
    candidates.append(os.environ.get("USERNAME"))
    for raw in candidates:
        label = sanitize_sender_label(raw)
        if label is not None:
            return label
    return _FALLBACK_SENDER_LABEL


def send_bare_uuid_specialized(
    client: Any,
    args: argparse.Namespace,
    target: str,
    prompt: str,
    *,
    core: Any,
    deliver_live: Any,
) -> None:
    """Resolve a bare UUID through scoped inventory before specialized delivery."""
    from .bridge_send_cli import resolve_send_target
    from .send_outcome import SendRefused

    if getattr(args, "force", False) or getattr(args, "queue", False):
        raise SendRefused(
            "refused_invalid",
            reason="bridge_send_options",
            retryable=False,
            target=target,
            error="bare session UUID targets do not support --force replacement or --queue fallback",
        )
    if getattr(args, "plugin_context_stdin", False):
        raise SendRefused(
            "refused_unavailable",
            reason="startup_target",
            retryable=False,
            target=target,
            error="prepared startup cannot use bare UUID inventory resolution",
        )
    pinned_row = getattr(args, "_pinned_bridge_row", None)
    if isinstance(pinned_row, dict):
        row: dict[str, Any] = dict(pinned_row)
        effective_host: str | None = (
            getattr(args, "_pinned_resolved_host")
            if hasattr(args, "_pinned_resolved_host")
            else getattr(args, "host", None)
        )
    else:
        row, effective_host = resolve_send_target(client, args, core=core)
    native = row.get("session_id")
    if not isinstance(native, str) or not native:
        raise SendRefused(
            "refused_unavailable",
            reason="bridge_send_unavailable",
            retryable=False,
            target=target,
            error="selected bridge has no existing conversation",
        )
    expected_session_id = getattr(args, "expected_session_id", None)
    if expected_session_id and expected_session_id.lower() != native.lower():
        raise SendRefused(
            "refused_unavailable",
            reason="expected_mismatch",
            retryable=False,
            target=target,
            error=(
                f"Target {target!r} resolves to session {native!r}, "
                f"not expected session {expected_session_id!r}."
            ),
        )
    has_live_flags = (
        any(
            getattr(args, name, None)
            for name in ("wait_reply", "wait_delivery", "notify", "status_check", "interrupt")
        )
        or getattr(args, "kind", None) not in (None, "prompt")
        or getattr(args, "delivery", None) not in (None, "steer")
    )
    if effective_host:
        if (
            has_live_flags
            or getattr(args, "expand", None)
            or getattr(args, "require_agent_hosting", False)
        ):
            raise SendRefused(
                "refused_invalid",
                reason="bridge_send_options",
                retryable=False,
                target=target,
                error="remote bare-UUID sends support ordinary prompts only; omit specialized delivery flags",
            )
        from .bridge_remote_send_cli import send as send_remote

        if row.get("status") != "running":
            raise SendRefused(
                "refused_unavailable",
                reason="bridge_send_unavailable",
                retryable=False,
                target=target,
                error="selected bridge has no running conversation",
            )
        if (row.get("route") or {}).get("host") != effective_host:
            raise SendRefused(
                "refused_unavailable",
                reason="bridge_selection_unavailable",
                retryable=False,
                target=target,
                error="selected Bridge host changed",
            )
        remote_args = argparse.Namespace(**vars(args))
        remote_args.host = effective_host
        try:
            send_remote(client, remote_args, row, prompt)
        finally:
            if hasattr(remote_args, "_bridge_send_identity"):
                args._bridge_send_identity = remote_args._bridge_send_identity
            if getattr(remote_args, "idempotency_key", None) is not None:
                args.idempotency_key = remote_args.idempotency_key
        return

    registered = row.get("registered_session_id")
    if isinstance(registered, str) and registered == native:
        expected_session_id = getattr(args, "expected_session_id", None)
        if expected_session_id and expected_session_id.lower() != registered.lower():
            raise SendRefused(
                "refused_unavailable",
                reason="expected_mismatch",
                retryable=False,
                target=target,
                error=(
                    f"Target {target!r} resolves to session {registered!r}, "
                    f"not expected session {expected_session_id!r}."
                ),
            )
        if not prompt.strip():
            print(
                "[FAIL] Refusing to deliver an empty message to a live session "
                "(did the --prompt-file input arrive?).",
                file=sys.stderr,
            )
            sys.exit(2)
        bound = argparse.Namespace(**vars(args))
        bound.expected_session_id = registered
        bound.exact_session = True
        args._bridge_send_identity = {
            "session_id": native,
            "managed_session_id": None,
            "registered_session_id": registered,
        }
        try:
            deliver_live(client, bound, registered, prompt)
        finally:
            if getattr(bound, "idempotency_key", None) is not None:
                args.idempotency_key = bound.idempotency_key
        return

    if getattr(args, "wait_delivery", False):
        raise SendRefused(
            "refused_unavailable",
            reason="delivery_wait_target",
            retryable=False,
            target=target,
            error="--wait requires a registered live session; no message sent",
        )
    managed = row.get("managed_session_id")
    if isinstance(managed, str) and managed:
        if has_live_flags:
            raise SendRefused(
                "refused_invalid",
                reason="bridge_send_options",
                retryable=False,
                target=target,
                error="managed bare-UUID targets do not support live-inbox delivery flags",
            )
        if getattr(args, "idempotency_key", None) is not None or getattr(args, "idem_key", None) is not None:
            from .bridge_send_cli import _unknown
            from .client import BridgeClientError, BridgeConnectionError
            from .managed_message_cli import send as send_managed
            import http.client
            import json

            args._bridge_send_identity = {
                "session_id": native,
                "managed_session_id": managed,
                "registered_session_id": None,
            }
            try:
                send_managed(client, args, managed, native, prompt)
            except SendRefused:
                raise
            except (
                BridgeClientError,
                BridgeConnectionError,
                OSError,
                http.client.HTTPException,
                UnicodeError,
                json.JSONDecodeError,
            ) as exc:
                _unknown(exc)
            return
        bound = argparse.Namespace(**vars(args))
        bound.expected_native_session_id = native
        bound.no_resume = True
        bound.idempotency_key = uuid.uuid4().hex
        args._bridge_send_identity = {
            "session_id": native,
            "managed_session_id": managed,
            "registered_session_id": None,
        }
        core._submit_and_stream(
            client, bound, managed, prompt, caller_id=core._caller_id_for(args),
        )
        return

    raise SendRefused(
        "refused_unavailable",
        reason="bridge_send_unavailable",
        retryable=False,
        target=target,
        error="selected bridge has no running admission owner; bare UUID resolution does not launch or resume sessions",
    )
