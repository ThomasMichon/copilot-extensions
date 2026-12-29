"""Opt-in exact bridge stop over the negotiated local managed or CLI/mux stop provider."""

from __future__ import annotations

import argparse
from http.client import HTTPException
import sys
from typing import Any, NoReturn

_STOP_TIMEOUT_SECONDS = 30.0
_CURRENT_SELECTOR_KEYS = (
    "handle",
    "worktree_id",
    "session_id",
    "managed_session_id",
    "registered_session_id",
)


def _matches_current_identity(row: dict[str, Any], target: str) -> bool:
    return any(row.get(key) == target for key in _CURRENT_SELECTOR_KEYS)


def _is_represented_cli(row: dict[str, Any], native: str) -> bool:
    registered = row.get("registered_session_id")
    if isinstance(registered, str) and registered:
        return registered == native
    return row.get("control") == "registered"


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
        getattr(args, "reap_host", False)
        or getattr(args, "grace", None) is not None
    ):
        raise argparse.ArgumentTypeError(
            "--bridge stop does not support --grace or --reap-host; "
            "use legacy stop without --bridge for cooperative or host-reclaiming teardown",
        )
    return enabled


def stop(args: argparse.Namespace) -> None:
    """Resolve one exact local bridge and submit one negotiated exact stop."""
    from . import __main__ as core
    from .bridge_listing_cli import _scope
    from .client import BridgeClientError, BridgeConnectionError
    from .client_read_budget import ReadDeadlineExpired, command_deadline, remaining

    target = args.session_id
    force = bool(getattr(args, "force", False))
    dry_run = bool(getattr(args, "dry_run", False))
    identity: dict[str, Any] = {"requested_target": target}

    def fail(reason: str, detail: Any, *, exit_code: int = 1) -> NoReturn:
        if getattr(args, "json", False):
            core._json_out({**identity, "reason": reason, "error": detail})
        else:
            print(f"[FAIL] Could not stop {target}: {detail}", file=sys.stderr)
        raise SystemExit(exit_code)

    try:
        scope = _scope(args)
        with command_deadline(_STOP_TIMEOUT_SECONDS):
            client = core._get_client(propagate_errors=True)
            row = client.resolve_bridge(target, local_only=True, **scope)["bridge"]
            if not _matches_current_identity(row, target):
                fail(
                    "expected_native_mismatch",
                    "Selected target is a retired or historical alias, not the current conversation identity",
                )
            native = row.get("session_id")
            managed = row.get("managed_session_id")
            if not isinstance(native, str) or not native:
                fail(
                    "bridge_stop_unavailable",
                    "Selected bridge has no exact native conversation identity",
                )
            identity["native_session_id"] = native
            if isinstance(managed, str) and managed:
                identity["session_id"] = managed
                if force:
                    fail(
                        "bridge_stop_force_unsupported",
                        "--bridge stop does not support --force for managed ACP sessions; "
                        "use legacy stop without --bridge for forced teardown",
                        exit_code=2,
                    )
                if dry_run:
                    fail(
                        "bridge_stop_dry_run_unsupported",
                        "--bridge stop --dry-run is not supported for managed ACP sessions",
                    )
                result = client.stop_managed_exact(
                    managed, native, request_timeout=remaining(),
                )
            elif _is_represented_cli(row, native):
                identity["session_id"] = native
                worktree_id = row.get("worktree_id")
                if not isinstance(worktree_id, str) or not worktree_id:
                    fail(
                        "native_stop_owner_unsupported",
                        "Selected CLI session has no local worktree mux owner",
                    )
                identity["worktree_id"] = worktree_id
                result = client.stop_live_exact(
                    native,
                    worktree_id,
                    force=force,
                    dry_run=dry_run,
                    request_timeout=remaining(),
                )
            else:
                fail(
                    "bridge_stop_unavailable",
                    "Selected bridge has no local managed or registered CLI/mux stop owner",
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
    elif result.get("dry_run"):
        action = (
            "already gone (no-op)"
            if result.get("already_gone")
            else f"would stop ({result.get('method') or 'graceful'})"
        )
        print(
            f"[DRY-RUN] Session {result['session_id']} "
            f"(native {result['native_session_id']}): {action}",
        )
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
