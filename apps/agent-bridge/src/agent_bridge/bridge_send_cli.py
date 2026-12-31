"""Ordinary bridge selection over the existing exact admission owners."""

from __future__ import annotations

import argparse
import http.client
import json
from typing import Any, NoReturn
import uuid


def _is_bare_uuid(value: object) -> bool:
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        return str(uuid.UUID(value)) == value.lower()
    except ValueError:
        return False


def _specialized(args: argparse.Namespace) -> bool:
    return (
        str(getattr(args, "target", "")).startswith("live:")
        or any(getattr(args, name, None) for name in (
            "new", "force", "queue", "full_history", "wait_reply", "wait_delivery",
            "notify", "status_check", "interrupt", "plugin_context_stdin",
            "live_exact_notify", "live_receipt_only", "live_exact", "receipt_only",
            "no_resume", "settle_native_send",
        ))
        or any(getattr(args, name, None) is not None for name in (
            "native_invocation_file", "expected_native_session_id", "expected_session_id",
            "startup_communication_timeout", "startup_process_timeout",
        ))
        or getattr(args, "kind", None) not in (None, "prompt")
        or getattr(args, "delivery", None) not in (None, "steer")
    )


def selected(args: argparse.Namespace) -> bool:
    """Default ordinary parser calls to bridges; retain explicit legacy modes."""
    choice = getattr(args, "bridge", False)
    enabled = not _specialized(args) if choice is None else bool(choice)
    host = getattr(args, "host", None)
    if not enabled and (host is not None or any(
        getattr(args, key, None) for key in ("all_projects", "machine", "namespace")
    )):
        raise SystemExit(
            "--all-projects, --machine, --namespace and --host require exact bridge "
            "selection; omit legacy modes or select --bridge explicitly"
        )
    if host is not None and not host.strip():
        raise SystemExit("--host requires a nonempty configured Bridge host")
    return enabled


def _refuse(args: argparse.Namespace, reason: str, error: str) -> NoReturn:
    from .send_outcome import SendRefused

    raise SendRefused(
        "refused_invalid" if reason == "bridge_send_options" else "refused_unavailable",
        reason=reason,
        error=error,
        retryable=False,
        target=args.target,
    )


def _refuse_selection_error(args: argparse.Namespace, exc: Exception) -> NoReturn:
    from .client import BridgeClientError
    from .send_outcome import SendRefused

    if isinstance(exc, BridgeClientError) and isinstance(exc.detail, dict):
        reason = exc.detail.get("reason")
        if reason == "bridge_not_found":
            raise SendRefused(
                "refused_unavailable",
                reason="bridge_not_found",
                error=f"No bridge conversation matched {args.target!r}",
                retryable=False,
                target=args.target,
            ) from exc
        if reason == "ambiguous_bridge_selector":
            raise SendRefused(
                "refused_conflict",
                reason="ambiguous_bridge_selector",
                error=(
                    f"Target {args.target!r} matched multiple bridge conversations; "
                    "specify --host, --project, or --machine to disambiguate"
                ),
                retryable=False,
                target=args.target,
            ) from exc
        if reason == "bridge_inventory_incomplete":
            raise SendRefused(
                "refused_unavailable",
                reason="bridge_inventory_incomplete",
                error=(
                    f"Target {args.target!r} could not be resolved because "
                    "bridge inventory is incomplete"
                ),
                retryable=True,
                target=args.target,
            ) from exc
    _refuse(args, "bridge_selection_unavailable", str(exc))


def resolve_send_target(
    client: Any,
    args: argparse.Namespace,
    *,
    core: Any,
) -> tuple[dict[str, Any], str | None]:
    """Resolve the exact bridge row and effective remote host (None for local)."""
    from .bridge_listing_cli import _scope
    from .client import BridgeClientError, BridgeConnectionError

    host = getattr(args, "host", None)
    if _is_bare_uuid(args.target):
        if not getattr(args, "_custody_verified", False):
            verify_custody = getattr(core, "_verify_caller_custody", None)
            if callable(verify_custody):
                verify_custody()
            args._custody_verified = True
        explicit_project = (
            None
            if getattr(args, "all_projects", False)
            else (
                getattr(core, "_PROJECT_OVERRIDE", None)
                or getattr(args, "project", None)
            )
        )
        resolver = getattr(client, "resolve_uuid_bridge", None)
        try:
            if callable(resolver):
                result = resolver(
                    args.target,
                    project=explicit_project,
                    machine=getattr(args, "machine", None),
                    namespace=getattr(args, "namespace", None),
                    host=host,
                )
            else:
                location: dict[str, Any] = {"hosts": [host]} if host else {"local_only": True}
                result = client.resolve_bridge(
                    args.target,
                    **location,
                    project=explicit_project,
                    machine=getattr(args, "machine", None),
                    namespace=getattr(args, "namespace", None),
                    all_projects=explicit_project is None,
                )
        except (BridgeClientError, BridgeConnectionError) as exc:
            _refuse_selection_error(args, exc)
        row = result["bridge"]
        if result.get("local") is True:
            effective_host: str | None = None
        elif host:
            effective_host = host
        elif result.get("local") is False:
            resolved_host = result.get("resolved_host") or (row.get("route") or {}).get("host")
            effective_host = resolved_host if isinstance(resolved_host, str) and resolved_host else None
        else:
            effective_host = None
        return row, effective_host

    scope = _scope(args)
    try:
        if callable(getattr(client, "resolve_projectless_managed_bridge", None)):
            from .bridge_cli_resolution import project_is_explicit, resolve_cli_bridge

            row = resolve_cli_bridge(
                client,
                args.target,
                scope=scope,
                hosts=[host] if host else None,
                local_only=not host,
                project_inferred=not scope.get("all_projects")
                and not project_is_explicit(args, core),
            )["bridge"]
        else:
            location = {"hosts": [host]} if host else {"local_only": True}
            row = client.resolve_bridge(args.target, **location, **scope)["bridge"]
    except (BridgeClientError, BridgeConnectionError) as exc:
        _refuse_selection_error(args, exc)
    return row, host


def send(args: argparse.Namespace) -> None:
    """Submit one ordinary prompt without legacy resolution, resume or creation."""
    from . import __main__ as core
    from .client import BridgeClientError, BridgeConnectionError
    from .client_protocol_floor import hold_protocol_floor
    from .hosting_admission_cli import configure_client
    from .send_outcome import SendRefused
    from .session_targeting_cli import (
        _deliver_to_live_session,
        _resolve_prompt,
    )

    if (
        _specialized(args)
        or getattr(args, "idempotency_key", None) == ""
        or getattr(args, "host", None) is not None and getattr(args, "expand", None)
        or getattr(args, "host", None) is not None and getattr(args, "require_agent_hosting", False)
    ):
        _refuse(
            args,
            "bridge_send_options",
            "--bridge sends ordinary prompts only; creation, resume, delivery controls "
            "and receipt/settlement modes require their existing commands; "
            "--host supports neither an expandable event feed nor end-to-end "
            "--require-agent-hosting enforcement",
        )
    prompt = _resolve_prompt(args, required=True)
    if prompt is None or not prompt.strip():
        _refuse(args, "bridge_send_options", "--bridge requires a nonempty prompt")
    host = getattr(args, "host", None)
    pinned_row = getattr(args, "_pinned_bridge_row", None)
    try:
        client = core._get_client(propagate_errors=True)
        configure_client(client, args)
        if floor := getattr(args, "min_daemon_protocol", None):
            hold_protocol_floor(client, floor)
    except (BridgeClientError, BridgeConnectionError) as exc:
        _refuse(args, "bridge_selection_unavailable", str(exc))
    if isinstance(pinned_row, dict):
        row: dict[str, Any] = dict(pinned_row)
        effective_host: str | None = (
            getattr(args, "_pinned_resolved_host")
            if hasattr(args, "_pinned_resolved_host")
            else host
        )
    else:
        row, effective_host = resolve_send_target(client, args, core=core)
    native = row.get("session_id")
    if not isinstance(native, str) or not native:
        _refuse(args, "bridge_send_unavailable", "selected bridge has no existing conversation")
    if effective_host:
        from .bridge_remote_send_cli import send as send_remote

        if getattr(args, "expand", None) or getattr(args, "require_agent_hosting", False):
            _refuse(
                args,
                "bridge_send_options",
                "remote host sends support neither an expandable event feed nor end-to-end "
                "--require-agent-hosting enforcement",
            )
        if row.get("status") != "running":
            _refuse(args, "bridge_send_unavailable", "selected bridge has no running conversation")
        if (row.get("route") or {}).get("host") != effective_host:
            _refuse(args, "bridge_selection_unavailable", "selected Bridge host changed")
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
    managed = row.get("managed_session_id")
    registered = row.get("registered_session_id")
    if not managed and registered != native:
        managed = row.get("retained_managed_session_id")
    bound = argparse.Namespace(**vars(args))
    owned = isinstance(managed, str) and bool(managed)
    if owned:
        if any(getattr(args, name, None) for name in ("sender", "reply_to")):
            _refuse(
                args,
                "bridge_send_options",
                "--sender and --reply-to require a registered-session inbox",
            )
    else:
        if not isinstance(registered, str) or registered != native:
            _refuse(
                args, "bridge_send_unavailable", "selected bridge has no exact admission owner"
            )
        bound.expected_session_id = native
        bound.exact_session = True
    args._bridge_send_identity = {
        "session_id": native,
        "managed_session_id": managed if owned else None,
        "registered_session_id": None if owned else native,
    }
    try:
        if owned:
            from .managed_message_cli import send as send_managed

            assert isinstance(managed, str)
            send_managed(client, args, managed, native, prompt)
        else:
            _deliver_to_live_session(client, bound, native, prompt)
    except SendRefused as exc:
        if (
            exc.reason == "native_admission_unproven"
            or (
                owned
                and exc.reason in {"native_admission_refused", "busy"}
                and not _proven_managed_refusal(exc, str(managed))
            )
            or (
                not owned
                and exc.reason == "not_found"
                and getattr(exc.__cause__, "detail", None) != "live session not found"
            )
        ):
            _unknown(exc)
        raise
    except BridgeClientError as exc:
        _unknown(exc)
    except (
        BridgeConnectionError,
        OSError,
        http.client.HTTPException,
        UnicodeError,
        json.JSONDecodeError,
    ) as exc:
        _unknown(exc)


def _unknown(exc: Exception) -> NoReturn:
    from .startup_observation import StartupObservationError

    raise StartupObservationError(
        None,
        "bridge-prompt-admission",
        0.0,
        reason="admission_unknown",
    ) from exc


def _proven_managed_refusal(exc: Exception, session_id: str) -> bool:
    cause = exc.__cause__
    status: object = getattr(cause, "status", None)
    detail: object = getattr(cause, "detail", None)
    if isinstance(detail, dict):
        detail = detail.get("code")
    if not isinstance(detail, str):
        return False
    return (
        status == 404
        and detail == f"Session {session_id} not found"
        or status == 409
        and (
            detail in {"session_stopped", "session_stopping"}
            or detail.startswith(
                (
                    "expected_native_mismatch:", "session_stopped:", "session_stopping:",
                    "session_not_running:", "exact_stop_requires_resume:",
                )
            )
            or detail.startswith(f"Session {session_id} is ")
            and detail.endswith(", not idle")
        )
    )


def register(parser: argparse.ArgumentParser) -> None:
    """Expose the exact default and an explicit legacy-selector escape path."""
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--bridge",
        action="store_true",
        default=None,
        help="Require exact bridge selection (the ordinary prompt default); never resume or replace "
        "(requires bridge_inventory: 2 and the selected owner's native admission contract)",
    )
    selection.add_argument(
        "--legacy-selector",
        dest="bridge",
        action="store_false",
        help="Use the prior agent/profile selector and its existing resume behavior; "
        "specialized delivery and receipt modes retain that selector automatically",
    )
    parser.add_argument("--all-projects", action="store_true")
    parser.add_argument("--machine", help="Filter the exact conversation's machine")
    parser.add_argument("--namespace", help="Filter the exact conversation's namespace")
    parser.add_argument(
        "--host",
        help="Select one configured Bridge host; requires remote_native_prompt: 1 "
        "for managed sends or remote_exact_live_prompt: 1 for registered inboxes. "
        "Managed text sends wait for a bounded completed result; inbox sends report admission only",
    )
