"""Opt-in exact bridge stop over the negotiated local managed stop provider."""

from __future__ import annotations

import argparse
from http.client import HTTPException
import sys
from typing import Any, NoReturn

_STOP_TIMEOUT_SECONDS = 30.0


def selected(args: argparse.Namespace) -> bool:
    """Enable exact stop only on explicit ``--bridge`` while production stop writes stay gated."""
    enabled = bool(getattr(args, "bridge", False))
    if not enabled and any(
        getattr(args, name, None) for name in ("all_projects", "machine", "namespace")
    ):
        raise argparse.ArgumentTypeError(
            "--all-projects, --machine and --namespace require explicit --bridge selection",
        )
    if enabled and (
        getattr(args, "force", False)
        or getattr(args, "reap_host", False)
        or getattr(args, "grace", None) is not None
    ):
        raise argparse.ArgumentTypeError(
            "--bridge stop does not support --force, --grace or --reap-host; "
            "use legacy stop without --bridge for cooperative or forced teardown",
        )
    return enabled


def stop(args: argparse.Namespace) -> None:
    """Resolve one exact local managed bridge and submit one negotiated exact stop."""
    from . import __main__ as core
    from .bridge_listing_cli import _scope
    from .client import BridgeClientError, BridgeConnectionError
    from .client_read_budget import ReadDeadlineExpired, command_deadline, remaining

    target = args.session_id
    identity: dict[str, Any] = {"requested_target": target}

    def fail(reason: str, detail: Any) -> NoReturn:
        if getattr(args, "json", False):
            core._json_out({**identity, "reason": reason, "error": detail})
        else:
            print(f"[FAIL] Could not stop {target}: {detail}", file=sys.stderr)
        raise SystemExit(1)

    try:
        scope = _scope(args)
        with command_deadline(_STOP_TIMEOUT_SECONDS):
            client = core._get_client(ensure=False, propagate_errors=True)
            row = client.resolve_bridge(target, local_only=True, **scope)["bridge"]
            native = row.get("session_id")
            managed = row.get("managed_session_id")
            if not isinstance(native, str) or not native:
                fail(
                    "bridge_stop_unavailable",
                    "Selected bridge has no exact native conversation identity",
                )
            identity["native_session_id"] = native
            if not isinstance(managed, str) or not managed:
                fail(
                    "bridge_stop_unavailable",
                    "Selected bridge has no local managed stop owner "
                    "(CLI/mux sessions are not managed-stopped)",
                )
            identity["session_id"] = managed
            result = client.stop_managed_exact(
                managed, native, request_timeout=remaining(),
            )
    except BridgeClientError as exc:
        detail = exc.detail
        reason = (
            detail.get("reason") or detail.get("code")
            if isinstance(detail, dict) else None
        )
        fail(reason or "bridge_stop_unavailable", detail)
    except (BridgeConnectionError, ReadDeadlineExpired, OSError, HTTPException, ValueError) as exc:
        fail("bridge_stop_unavailable", str(exc))
    if getattr(args, "json", False):
        core._json_out(result)
    else:
        print(
            f"[OK] Session {result['session_id']} "
            f"(native {result['native_session_id']}) stopped",
        )


def register(parser: argparse.ArgumentParser) -> None:
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--bridge", action="store_true", default=False,
        help=(
            "Resolve via the exact project-scoped bridge selector and call "
            "the negotiated exact stop provider"
        ),
    )
    selection.add_argument(
        "--legacy-selector", action="store_false", dest="bridge",
        help=(
            "Use the original managed session stop selector "
            "(default while exact stop writes are gated)"
        ),
    )
    parser.add_argument(
        "--all-projects", action="store_true",
        help="Select across projects (requires --bridge)",
    )
    parser.add_argument(
        "--machine", help="Filter the conversation's machine (requires --bridge)",
    )
    parser.add_argument(
        "--namespace", help="Filter the conversation's namespace (requires --bridge)",
    )
