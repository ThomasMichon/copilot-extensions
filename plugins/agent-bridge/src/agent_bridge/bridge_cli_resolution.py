"""Shared CLI bridge resolution preserving inferred projectless managed IDs."""

from __future__ import annotations

import argparse
from typing import Any


def project_is_explicit(args: argparse.Namespace, core: Any) -> bool:
    """Return True when the caller explicitly specified --project/-p."""
    return bool(getattr(args, "project", None) or getattr(core, "_PROJECT_OVERRIDE", None))


def resolve_cli_bridge(
    client: Any,
    handle: str,
    *,
    scope: dict[str, Any],
    hosts: list[str] | None = None,
    local_only: bool = False,
    observe_activity: bool = False,
    project_inferred: bool = False,
) -> dict[str, Any]:
    """Resolve one bridge with exact-scope priority and inferred projectless managed fallback."""
    from .bridge_inventory import BridgeSelectionError
    from .client import BridgeClientError

    extra: dict[str, Any] = {}
    if hosts:
        extra["hosts"] = hosts
    elif local_only:
        extra["local_only"] = True
    if observe_activity:
        extra["observe_activity"] = True
    try:
        return dict(client.resolve_bridge(handle, **extra, **scope))
    except BridgeClientError as original_error:
        detail = original_error.detail if isinstance(original_error.detail, dict) else {}
        if not (
            project_inferred
            and not hosts
            and not scope.get("all_projects")
            and original_error.status in (404, 503)
            and detail.get("reason") in ("bridge_not_found", "bridge_inventory_incomplete")
        ):
            raise
        fallback = getattr(client, "resolve_projectless_managed_bridge", None)
        if not callable(fallback):
            raise
        try:
            fallback_kwargs: dict[str, Any] = {
                "machine": scope.get("machine"),
                "namespace": scope.get("namespace"),
            }
            if observe_activity:
                fallback_kwargs["observe_activity"] = True
            matched = fallback(handle, **fallback_kwargs)
        except BridgeSelectionError as conflict:
            raise BridgeClientError(
                conflict.status, {"reason": conflict.reason, "selector": handle},
            ) from conflict
        except BridgeClientError as fallback_error:
            if fallback_error.status == 409:
                raise
            raise original_error from None
        if matched is not None:
            return dict(matched)
        raise


def reject_explicit_project_fallback_replay(
    ledger: Any,
    scope: str,
    clean_key: str,
    args: argparse.Namespace,
    core: Any,
    routing: Any,
    select_identity: Any,
    *,
    release_token: str | None = None,
) -> None:
    """Block explicit --project retries from replaying an inferred-project projectless pin."""
    import json
    import sys
    from collections.abc import Mapping
    from .send_outcome import SendRefused

    if not project_is_explicit(args, core):
        return
    prior_identity = ledger.get_admission_identity(scope, clean_key)
    if not (
        isinstance(prior_identity, Mapping)
        and prior_identity.get("projectless_managed_fallback") is True
    ):
        return
    if release_token is not None:
        ledger.release_uncommitted(scope, clean_key, release_token, preserve_identity=True)
    try:
        select_identity(args, core, routing)
    except SendRefused as refused:
        refused.target = refused.target or str(getattr(args, "target", "") or "")
        print(f"[FAIL] {refused.error}", file=sys.stderr)
        if getattr(args, "json", False):
            print(json.dumps(refused.payload()))
        sys.exit(refused.exit_code)
    err_msg = (
        f"send --key {clean_key!r} with explicit --project cannot reuse an "
        "inferred-project projectless managed session"
    )
    print(f"[FAIL] {err_msg}", file=sys.stderr)
    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "outcome": "refused_unavailable",
                    "target": str(getattr(args, "target", "") or ""),
                    "retryable": False,
                    "reason": "bridge_not_found",
                    "error": err_msg,
                },
                indent=2,
                sort_keys=True,
            )
        )
    sys.exit(69)
