"""Shared passive-read ensure policy and structured unavailable-state rendering."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
from collections.abc import Iterator
from contextvars import ContextVar
from typing import Any

from .client import BridgeConnectionError

_PASSIVE_CLIENT_POLICY: ContextVar[bool] = ContextVar("_PASSIVE_CLIENT_POLICY", default=False)
_COMMAND_ENSURED: ContextVar[bool | None] = ContextVar("_COMMAND_ENSURED", default=None)
_PARSED_ENSURE_OVERRIDE: ContextVar[bool | None] = ContextVar("_PARSED_ENSURE_OVERRIDE", default=None)
_LAST_CLIENT_ENDPOINT: ContextVar[tuple[str | None, bool]] = ContextVar(
    "_LAST_CLIENT_ENDPOINT", default=(None, False),
)
_NOT_FOUND_RE = re.compile(r"\bnot\s+found\b", re.IGNORECASE)


class BridgeUnavailableError(BridgeConnectionError):
    """Typed transport/configuration unavailability carrying a machine-readable reason."""

    def __init__(self, message: str, *, reason: str = "not_running") -> None:
        self.reason = reason
        super().__init__(message)


@contextlib.contextmanager
def passive_client_policy() -> Iterator[None]:
    """Signal ``BridgeClient.from_config()`` to fail fast without exiting on missing auth."""
    token = _PASSIVE_CLIENT_POLICY.set(True)
    try:
        yield
    finally:
        _PASSIVE_CLIENT_POLICY.reset(token)


def in_passive_client_policy() -> bool:
    return _PASSIVE_CLIENT_POLICY.get()


def reset_command_ensured() -> None:
    _COMMAND_ENSURED.set(None)
    _PARSED_ENSURE_OVERRIDE.set(None)
    _LAST_CLIENT_ENDPOINT.set((None, False))


def set_command_ensured(value: bool) -> None:
    _COMMAND_ENSURED.set(value)


def current_command_ensured() -> bool | None:
    return _COMMAND_ENSURED.get()


def set_parsed_ensure_override(value: bool | None) -> None:
    _PARSED_ENSURE_OVERRIDE.set(value)


def parsed_ensure_override() -> bool | None:
    return _PARSED_ENSURE_OVERRIDE.get()


def record_client_endpoint(endpoint: str | None, *, forwarded: bool = False) -> None:
    normalized = endpoint.strip() if isinstance(endpoint, str) and endpoint.strip() else None
    _LAST_CLIENT_ENDPOINT.set((normalized, bool(forwarded)))


def last_client_endpoint() -> tuple[str | None, bool]:
    return _LAST_CLIENT_ENDPOINT.get()


class _FlagRecordAction(argparse.Action):
    """Record flag presence on a dedicated attribute without overwriting its counterpart."""

    def __init__(
        self,
        option_strings: list[str],
        dest: str,
        default: Any = argparse.SUPPRESS,
        help: str | None = None,
    ) -> None:
        super().__init__(option_strings=option_strings, dest=dest, nargs=0, default=default, help=help)

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        setattr(namespace, self.dest, True)


def add_ensure_arguments(
    parser: argparse.ArgumentParser, *, suppress_default: bool = False,
) -> None:
    """Register ``--ensure`` and ``--no-ensure`` while allowing cross-position conflict checks."""
    default: Any = argparse.SUPPRESS if suppress_default else False
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--ensure",
        dest="ensure_requested",
        action=_FlagRecordAction,
        default=default,
        help="Start the local agent-bridge daemon if it is not running (unless AGENT_BRIDGE_NO_ENSURE=1)",
    )
    group.add_argument(
        "--no-ensure",
        dest="no_ensure_requested",
        action=_FlagRecordAction,
        default=default,
        help="Do not implicitly start the local agent-bridge daemon when it is not running",
    )


def validate_ensure_flags(args: argparse.Namespace) -> None:
    """Reject contradictory ``--ensure``/``--no-ensure`` and invalid explicit-lifecycle opt-outs."""
    ensure_req = bool(getattr(args, "ensure_requested", False))
    no_ensure_req = bool(getattr(args, "no_ensure_requested", False))
    if ensure_req and no_ensure_req:
        print("[FAIL] --ensure and --no-ensure are mutually exclusive", file=sys.stderr)
        sys.exit(2)

    if no_ensure_req:
        cmd = getattr(args, "command", None)
        svc_act = getattr(args, "service_action", None)
        elev_act = getattr(args, "elevated_action", None)
        if (
            cmd in {"start", "deploy"}
            or (cmd == "service" and svc_act in {"start", "restart"})
            or (cmd == "elevated" and elev_act == "start")
        ):
            print(
                f"[FAIL] --no-ensure cannot be combined with explicit lifecycle command '{cmd}'",
                file=sys.stderr,
            )
            sys.exit(2)

    if no_ensure_req:
        set_parsed_ensure_override(False)
    elif ensure_req:
        set_parsed_ensure_override(True)
    else:
        set_parsed_ensure_override(None)


def resolve_ensure(
    args: argparse.Namespace | None,
    *,
    default: bool,
    force_passive: bool = False,
) -> bool:
    """Resolve effective implicit-startup policy with explicit precedence.

    Precedence:
      1. ``force_passive`` (e.g. ``service status``) -> ``False``
      2. ``AGENT_BRIDGE_NO_ENSURE=1`` -> ``False`` (hard caller/hook veto)
      3. ``--no-ensure`` -> ``False``
      4. ``--ensure`` -> ``True``
      5. ``default`` (verb policy: ``False`` for passive reads, ``True`` for lifecycle verbs)
    """
    validate_ensure_flags(args) if args is not None else None
    if force_passive or os.environ.get("AGENT_BRIDGE_NO_ENSURE") == "1":
        resolved = False
    elif args is not None and getattr(args, "no_ensure_requested", False):
        resolved = False
    elif args is not None and getattr(args, "ensure_requested", False):
        resolved = True
    else:
        resolved = bool(default)
    set_command_ensured(resolved)
    return resolved


def sanitize_unavailable_detail(exc: BaseException) -> str:
    """Remove phrases like 'not found' from transport errors so probes don't confuse them with 404."""
    text = str(exc).strip() or type(exc).__name__
    return _NOT_FOUND_RE.sub("unavailable", text)


def classify_unavailable_reason(
    exc: BaseException, *, endpoint: str | None = None, forwarded: bool = False,
) -> str:
    if isinstance(exc, BridgeUnavailableError):
        return exc.reason
    if forwarded or (isinstance(endpoint, str) and bool(endpoint.strip())):
        return "unreachable"
    return "not_running"


def load_client_auth_token(auth_path: Any, reader: Any) -> tuple[str, bool]:
    """Load auth token from *auth_path*, raising ``BridgeUnavailableError`` when passive."""
    passive = in_passive_client_policy()
    if not auth_path.exists():
        if passive:
            raise BridgeUnavailableError(
                f"Bridge auth token unavailable at {auth_path}",
                reason="not_provisioned",
            )
        print(
            "[FAIL] Auth token not found at %s\n"
            "       Is agent-bridge running? Start it with: agent-bridge start"
            % auth_path,
            file=sys.stderr,
        )
        sys.exit(1)
    try:
        auth_data = reader(auth_path)
        token = auth_data.get("token")
        if not token:
            raise ValueError("Empty token")
    except Exception as exc:
        if passive:
            raise BridgeUnavailableError(
                f"Bridge auth token unreadable at {auth_path}: {exc}",
                reason="not_provisioned",
            ) from exc
        print(
            "[FAIL] Could not read auth token from %s: %s" % (auth_path, exc),
            file=sys.stderr,
        )
        sys.exit(1)
    return str(token), passive


PASSIVE_HEALTH_PROBE_TIMEOUT_S = 5.0


def configure_passive_client(client: Any, *, timeout: int | float) -> Any:
    """Attach a bounded initial health-probe timeout without shortening stream lifetimes."""
    client._passive_probe_timeout = min(float(timeout), PASSIVE_HEALTH_PROBE_TIMEOUT_S)
    return client


def passive_health_probe(client: Any) -> dict[str, Any]:
    """Run ``GET /health`` with bounded passive timeout and typed timeout translation."""
    probe_timeout = getattr(client, "_passive_probe_timeout", None)
    if probe_timeout is None:
        return client._request("GET", "/health") or {}
    try:
        return client._request("GET", "/health", request_timeout=probe_timeout) or {}
    except BridgeConnectionError:
        raise
    except (TimeoutError, OSError) as exc:
        base = getattr(client, "_base", "") or "agent-bridge"
        raise BridgeUnavailableError(
            f"Health probe timed out at {base}: {exc}",
            reason="unreachable",
        ) from exc


def emit_unavailable(
    exc: BaseException,
    *,
    as_json: bool = False,
    out_format: str | None = None,
    command: str | None = None,
    ensured: bool = False,
    endpoint: str | None = None,
    forwarded: bool = False,
    include_ready: bool = False,
) -> None:
    """Emit structured unavailable state (JSON/JSONL or text) and exit 1."""
    reason = classify_unavailable_reason(exc, endpoint=endpoint, forwarded=forwarded)
    detail = sanitize_unavailable_detail(exc)

    payload: dict[str, Any] = {
        "status": "unavailable",
        "reason": reason,
        "service": "agent-bridge",
        "ensured": ensured,
        "error": detail,
    }
    if include_ready:
        payload["ready"] = False
        payload["endpoint"] = endpoint or None
    if command:
        payload["command"] = command

    if out_format == "jsonl":
        print(json.dumps(payload, separators=(",", ":"), default=str))
        sys.exit(1)
    if out_format == "json" or (out_format is None and as_json):
        print(json.dumps(payload, indent=2, default=str))
        sys.exit(1)

    target = f" at {endpoint}" if endpoint else ""
    if ensured:
        print(
            f"[FAIL] agent-bridge is unavailable{target} ({reason}): {detail}",
            file=sys.stderr,
        )
    else:
        print(
            f"[UNAVAILABLE] agent-bridge is not running{target} ({reason}; daemon was not started).\n"
            "              Run 'agent-bridge service start' or pass '--ensure' to start it.\n"
            f"              Detail: {detail}",
            file=sys.stderr,
        )
    sys.exit(1)
