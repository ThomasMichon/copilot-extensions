"""Read-only Git credential helper with opt-in, credential-free diagnostics."""

from __future__ import annotations

import json
import math
import os
import sys
import time
from contextvars import copy_context
from threading import Thread
from typing import Any, Literal

from . import cli, serving_context, winpipe
from .command_transport import CommandRoute
from .gcm import DEFAULT_GCM_TIMEOUT, GCM_TIMEOUT_ENV, RECURSION_GUARD_ENV

Owner = Literal[
    "reachable", "unreachable", "access_denied", "not_accepting_work", "session_refused", "timeout",
]
Reason = Literal[
    "owner_unreachable", "protected_cache_unavailable", "helper_timeout", "host_not_allowed",
    "helper_empty",
]
_CACHE_STATES = frozenset({
    "readable", "empty", "unreadable", "disabled", "policy_unavailable", "unverified",
})
_CACHE_UNAVAILABLE = frozenset({"unreadable", "policy_unavailable", "unverified"})
_IS_WINDOWS = sys.platform == "win32"


def _interactive() -> bool:
    if not _IS_WINDOWS:
        return True
    try:
        return serving_context._windows_interactive()
    except OSError:
        return False


def _positive_number(raw: str, default: float) -> float:
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if math.isfinite(value) and value > 0 else default


def _timeout(allow_prompt: bool) -> float:
    gcm = _positive_number(os.environ.get(GCM_TIMEOUT_ENV, ""), DEFAULT_GCM_TIMEOUT)
    raw = os.environ.get("CE_UPDATE_AUTH_HELPER_TIMEOUT_MS")
    if raw is not None or not allow_prompt:
        router = min(30.0, _positive_number(raw or "", 30000) / 1000)
        # Leave room for the router to receive and forward the helper's diagnostic.
        return min(gcm, max(0.005, router * 0.9))
    return min(gcm, DEFAULT_GCM_TIMEOUT)


def _call(
    request: dict[str, Any], timeout: float, route: CommandRoute,
) -> tuple[dict[str, Any] | None, Owner]:
    outcome: list[tuple[dict[str, Any] | None, Owner]] = []

    def dial() -> None:
        try:
            response = cli.send_command(
                request, timeout=timeout, strict_endpoint=True, require_endpoint=True, _route=route,
            )
        except TimeoutError:
            outcome.append((None, "timeout"))
        except PermissionError:
            outcome.append((None, "access_denied"))
        except serving_context.ServingContextError:
            outcome.append((None, "session_refused"))
        except OSError as error:
            outcome.append((None, winpipe.classify_pipe_error(getattr(error, "winerror", None))))
        except Exception:
            outcome.append((None, "unreachable"))
        else:
            if not isinstance(response, dict):
                outcome.append((None, winpipe.last_pipe_error() or "unreachable"))
            elif response.get("code") in ("session_refused", "context_mismatch"):
                outcome.append((response, "session_refused"))
            elif response.get("accepting_work") is False or response.get("error") == "service_transition":
                outcome.append((response, "not_accepting_work"))
            else:
                outcome.append((response, "reachable"))

    # Native pipe reads may block after the connection succeeds. Bound the CLI
    # wait as well as the transport's connect/read timeouts.
    thread = Thread(target=copy_context().run, args=(dial,), daemon=True)
    thread.start()
    thread.join(timeout)
    return (None, "timeout") if thread.is_alive() else outcome[0]


def _probe(
    deadline: float,
) -> tuple[dict[str, Any] | None, Owner, CommandRoute]:
    probe_deadline = min(time.monotonic() + 1.0, deadline)
    while True:
        # Refresh route selection before each read-only ping so cutover can discover a successor.
        route = CommandRoute()
        reply, owner = _call({"action": "ping"}, max(0.001, probe_deadline - time.monotonic()), route)
        remaining = probe_deadline - time.monotonic()
        if owner != "not_accepting_work" or remaining <= 0.05:
            return reply, owner, route
        time.sleep(0.05)


def _failure(owner: Owner, cache: str, reason: Reason) -> int:
    if os.environ.get("CE_UPDATE_AUTH_DIAGNOSTICS") == "1":
        diagnostic = {"owner_reachability": owner, "protected_cache": cache, "reason": reason}
        print("ce-update-auth-vault: " + json.dumps(diagnostic, separators=(",", ":")), file=sys.stderr)
    return 0


def command(operation: str) -> int:
    if operation != "get" or os.environ.get(RECURSION_GUARD_ENV) == "1":
        return 0
    fields: dict[str, str] = {}
    for line in sys.stdin:
        line = line.rstrip("\r\n")
        if not line:
            break
        key, separator, value = line.partition("=")
        if separator:
            fields[key.strip()] = value.strip()
    if not fields.get("host"):
        return 0

    interactive = _interactive()
    allow_prompt = (
        interactive
        and os.environ.get("GIT_TERMINAL_PROMPT") != "0"
        and os.environ.get("GCM_INTERACTIVE", "").casefold() != "never"
        and "VAULT_NONINTERACTIVE" not in os.environ
    )
    budget = _timeout(allow_prompt)
    deadline = time.monotonic() + budget
    ping, owner, route = _probe(deadline)
    if interactive and owner == "unreachable":
        try:
            ready = cli.ensure_service(quiet=True)
        except serving_context.ServingContextError:
            return _failure("session_refused", "unknown", "owner_unreachable")
        except (OSError, RuntimeError, ValueError):
            ready = False
        if ready:
            deadline = time.monotonic() + budget
            ping, owner, route = _probe(deadline)

    context = ping.get("serving_context") if ping else None
    primary = context.get("primary_at_start") if isinstance(context, dict) else None
    cache = primary if isinstance(primary, str) and primary in _CACHE_STATES else "unknown"
    if owner == "timeout":
        return _failure(owner, cache, "helper_timeout")
    if owner != "reachable" or not ping or not ping.get("ok"):
        return _failure(owner if owner != "reachable" else "unreachable", cache, "owner_unreachable")
    qualified = route.qualify_health(ping)
    if serving_context.unverified_provider(
        qualified,
        is_windows=_IS_WINDOWS,
        delegated_core=qualified.get("_delegated_core") is True,
        host_owned_selection=qualified.get("_host_owned_selection") is True,
    ):
        reason: Reason = (
            "protected_cache_unavailable" if cache in _CACHE_UNAVAILABLE else "owner_unreachable"
        )
        return _failure("session_refused", cache, reason)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return _failure(owner, cache, "helper_timeout")

    request = {
        "action": "git-credential", "protocol": fields.get("protocol", "https"),
        "host": fields["host"], "path": fields.get("path", ""),
        "username": fields.get("username", ""), "allow_prompt": allow_prompt,
    }
    response, lookup_owner = _call(request, remaining, route)
    if lookup_owner != "reachable":
        return _failure(
            lookup_owner, cache, "helper_timeout" if lookup_owner == "timeout" else "owner_unreachable",
        )
    if response:
        username, password = response.get("username"), response.get("password")
        if response.get("ok") and isinstance(username, str) and username and isinstance(password, str) and password:
            print(f"protocol={response.get('protocol', request['protocol'])}")
            print(f"host={response.get('host', request['host'])}")
            print(f"username={username}")
            print(f"password={password}")
            return 0
        if response.get("code") == "helper_timeout":
            return _failure(owner, cache, "helper_timeout")
        error = response.get("error")
        if response.get("code") == "host_not_allowed" or (
            isinstance(error, str) and error.startswith("Host not in GCM allowlist:")
        ):
            return _failure(owner, cache, "host_not_allowed")
    return _failure(
        owner, cache, "protected_cache_unavailable" if cache in _CACHE_UNAVAILABLE else "helper_empty",
    )
