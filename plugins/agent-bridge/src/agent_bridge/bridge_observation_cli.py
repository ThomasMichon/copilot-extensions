"""Ordinary exact, cursor-neutral observations of an existing bridge."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
import sys
from typing import Any


@dataclass(frozen=True)
class _Target:
    session_id: str
    represented: bool
    native_session_id: str
    host: str | None = None


def selected(args: argparse.Namespace) -> bool:
    """Keep explicit history, receipt and attention operations on their owners."""
    choice = getattr(args, "bridge", False)
    legacy = (
        os.environ.get("AGENT_BRIDGE_LEGACY_OBSERVATION") == "1"
        or any(getattr(args, key, None) is not None for key in (
            "range", "event", "since", "tail", "message_id", "position", "expand",
        ))
        or any(getattr(args, key, None) for key in (
            "attention", "all_attention", "no_follow",
        ))
    )
    enabled = not legacy if choice is None else bool(choice)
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


def _resolve(client: Any, args: argparse.Namespace) -> _Target:
    from .bridge_listing_cli import _scope
    from .client import BridgeClientError

    host = getattr(args, "host", None)
    scope = _scope(args)
    if callable(getattr(client, "resolve_projectless_managed_bridge", None)):
        from . import __main__ as core
        from .bridge_cli_resolution import project_is_explicit, resolve_cli_bridge

        row = resolve_cli_bridge(
            client,
            args.session_id,
            scope=scope,
            hosts=[host] if host else None,
            local_only=not host,
            project_inferred=not scope.get("all_projects")
            and not project_is_explicit(args, core),
        )["bridge"]
    else:
        location: dict[str, Any] = {"hosts": [host]} if host else {"local_only": True}
        row = client.resolve_bridge(args.session_id, **location, **scope)["bridge"]
    if host and (row.get("route") or {}).get("host") != host:
        raise BridgeClientError(409, "bridge_observation_host_changed")
    native = row.get("session_id")
    if not isinstance(native, str) or not native:
        raise BridgeClientError(409, "bridge_observation_unavailable")
    managed = row.get("managed_session_id")
    represented = row.get("registered_session_id")
    retained = row.get("retained_managed_session_id")
    for session_id, is_represented in ((managed, False), (represented, True), (retained, False)):
        if isinstance(session_id, str) and session_id:
            return _Target(session_id, is_represented, native, host)
    raise BridgeClientError(409, "bridge_observation_unavailable")


def _snapshot(client: Any, target: _Target, **bounds: Any) -> dict[str, Any]:
    from .client import BridgeClientError

    if target.host:
        payload: dict[str, Any] = client.get_remote_result_snapshot(
            target.host,
            session_id=target.session_id,
            native_session_id=target.native_session_id,
            represented=target.represented,
            **bounds,
        )
    else:
        method = client.get_live_result_snapshot if target.represented else client.get_result_snapshot
        payload = method(
            target.session_id,
            require_native_identity=True,
            **bounds,
        )
    identity = payload.get("identity") or {}
    if (
        identity.get("snapshot_session_id") != target.session_id
        or identity.get("native_session_id") != target.native_session_id
    ):
        raise BridgeClientError(409, "bridge_observation_identity_changed")
    return payload


def read(client: Any, args: argparse.Namespace) -> None:
    """Read the selected conversation without hydration or delivery-cursor changes."""
    from . import __main__ as core
    from .client import BridgeClientError
    from .client_read_budget import ReadDeadlineExpired
    from .session_streaming_cli import _render_result_snapshot

    if any(getattr(args, key, None) is not None for key in ("range", "event", "since")):
        raise SystemExit(
            "exact bridge reads use bounded snapshots, not ACP event ranges; "
            "use --legacy-selector for event reads"
        )
    if getattr(args, "message_id", None) is not None:
        raise SystemExit(
            "--bridge does not inspect message receipts; use the existing receipt command"
        )
    target = _resolve(client, args)
    tail = getattr(args, "tail", None)
    try:
        payload = _snapshot(
            client,
            target,
            max_items=tail if tail is not None else getattr(args, "max_items", None),
            max_text_chars=getattr(args, "max_text_chars", None),
        )
    except ReadDeadlineExpired as exc:
        raise BridgeClientError(504, "bridge_observation_timeout") from exc
    if args.json:
        core._json_out(payload)
    else:
        _render_result_snapshot(payload, args.session_id)


def wait(args: argparse.Namespace) -> None:
    """Observe idle or terminal state without sending, resuming or following a successor."""
    from . import __main__ as core
    from .client import BridgeClientError, BridgeConnectionError
    from .client_read_budget import ReadDeadlineExpired, command_deadline, pause, remaining

    if any(getattr(args, key, None) for key in ("attention", "all_attention", "position")):
        raise SystemExit(
            "exact bridge selection supports turn-only observation; "
            "use --legacy-selector for owned-session attention waits"
        )
    timeout = core._phased_timeouts().command
    payload: dict[str, Any] | None = None
    with command_deadline(timeout):
        try:
            from .cli_ensure import resolve_ensure

            client = core._get_client(ensure=resolve_ensure(args, default=False))
            remaining()
            target = _resolve(client, args)
            while True:
                remaining()
                observed = _snapshot(client, target, max_items=1, max_text_chars=256)
                remaining()
                registration = None
                if target.represented:
                    registration = (
                        client.resolve_remote_live_session(target.host, target.session_id)
                        if target.host else client.get_live_session(target.session_id)
                    )
                remaining()
                if (
                    registration is not None
                    and registration.get("session_id") != target.session_id
                ):
                    raise BridgeClientError(409, "bridge_observation_identity_changed")
                payload = observed
                identity = payload["identity"]
                state = payload["state"]
                status = (registration or {}).get("status") or state["session_status"]
                if (
                    identity.get("successor_id")
                    or identity.get("current_session_id") != target.session_id
                ):
                    reason = "identity_changed"
                elif status in {"stopped", "ended", "failed", "expired", "taken-over"}:
                    reason = str(status)
                elif (
                    state.get("at_rest") is True
                    and state["session_status"] == "idle"
                    and (
                        registration is None
                        or (
                            registration.get("status") == "live"
                            and registration.get("turn_state") not in ("running", "busy", "input_required")
                        )
                    )
                ):
                    reason = "idle"
                else:
                    pause(core._RECONNECT_BACKOFF)
                    continue
                break
        except ReadDeadlineExpired:
            reason = "timeout"
        except (OSError, BridgeClientError, BridgeConnectionError):
            try:
                remaining()
            except ReadDeadlineExpired:
                reason = "timeout"
            else:
                raise
    result = {"settled": reason != "timeout", "reason": reason, "snapshot": payload}
    if args.json:
        core._json_out(result)
    else:
        print(f"[>] Bridge {args.session_id}: {reason}", file=sys.stdout)


def register(parser: argparse.ArgumentParser) -> None:
    """Expose the exact default while retaining explicitly selected legacy forms."""
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--bridge",
        action="store_true",
        default=None,
        help="Require exact bridge identity and bounded observations (the ordinary default; "
        "requires bridge_inventory: 2 and native-result support)",
    )
    selection.add_argument(
        "--legacy-selector",
        dest="bridge",
        action="store_false",
        help="Use the prior session selector and delivery cursor; explicit history, receipt "
        "and attention options retain their existing owners automatically",
    )
    parser.add_argument("--all-projects", action="store_true")
    parser.add_argument("--machine", help="Filter the exact conversation's machine")
    parser.add_argument("--namespace", help="Filter the exact conversation's namespace")
    parser.add_argument(
        "--host",
        help="Observe only this configured Bridge host (requires remote_native_result: 1)",
    )
