"""Opt-in exact bridge end over the negotiated local managed end provider."""

from __future__ import annotations

import argparse
from http.client import HTTPException
import sys
from typing import Any, NoReturn

_END_TIMEOUT_SECONDS = 30.0


def selected(args: argparse.Namespace) -> bool:
    """Enable exact end only on explicit ``--bridge`` so legacy callers keep their contract."""
    enabled = bool(getattr(args, "bridge", False))
    if not enabled and any(
        getattr(args, name, None) for name in ("all_projects", "machine", "namespace")
    ):
        raise argparse.ArgumentTypeError(
            "--all-projects, --machine and --namespace require explicit --bridge selection",
        )
    if enabled and getattr(args, "force", False):
        raise argparse.ArgumentTypeError(
            "--bridge end does not support --force; "
            "use legacy end without --bridge for forced teardown",
        )
    return enabled


def end(args: argparse.Namespace) -> None:
    """Resolve one exact local managed bridge and submit one negotiated exact end."""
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
            print(f"[FAIL] Could not end {target}: {detail}", file=sys.stderr)
        raise SystemExit(1)

    try:
        scope = _scope(args)
        with command_deadline(_END_TIMEOUT_SECONDS):
            client = core._get_client(ensure=False, propagate_errors=True)
            row = client.resolve_bridge(target, local_only=True, **scope)["bridge"]
            native = row.get("session_id")
            managed = row.get("managed_session_id")
            if not isinstance(native, str) or not native:
                fail(
                    "bridge_end_unavailable",
                    "Selected bridge has no exact native conversation identity",
                )
            identity["native_session_id"] = native
            if not isinstance(managed, str) or not managed:
                fail(
                    "bridge_end_unavailable",
                    "Selected bridge has no local managed end owner "
                    "(CLI/mux sessions are not managed-ended)",
                )
            identity["session_id"] = managed
            result = client.end_managed_exact(
                managed,
                native,
                if_idle=bool(getattr(args, "if_idle", False)),
                request_timeout=remaining(),
            )
    except BridgeClientError as exc:
        detail = exc.detail
        reason = (
            detail.get("reason") or detail.get("code")
            if isinstance(detail, dict) else None
        )
        fail(reason or "bridge_end_unavailable", detail)
    except (BridgeConnectionError, ReadDeadlineExpired, OSError, HTTPException, ValueError) as exc:
        fail("bridge_end_unavailable", str(exc))
    if getattr(args, "json", False):
        core._json_out(result)
    else:
        print(
            f"[OK] Session {result['session_id']} "
            f"(native {result['native_session_id']}) ended",
        )


def register(parser: argparse.ArgumentParser) -> None:
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--bridge", action="store_true", default=False,
        help=(
            "Resolve via the exact project-scoped bridge selector and call "
            "the negotiated exact end provider"
        ),
    )
    selection.add_argument(
        "--legacy-selector", action="store_false", dest="bridge",
        help="Use the original managed session end selector",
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
