"""CLI and programmatic client for ``agent-vault token-cache`` cross-process token reuse."""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path
from typing import Any

from .token_cache import (
    DEFAULT_MAX_TTL_S,
    TokenCacheStore,
    azure_config_dir,
    azure_profile_fingerprint,
    is_token_cache_disabled,
)

SERVICE_TOKEN_TIMEOUT_S = 35.0


def _try_service(request: dict[str, Any], *, timeout: float = SERVICE_TOKEN_TIMEOUT_S) -> dict[str, Any] | None:
    """Send a token-cache request to an already-running VaultService without forcing unlock/start."""
    from . import cli

    try:
        resp = cli.send_command(request, timeout=timeout)
    except Exception:
        return None
    if not isinstance(resp, dict):
        return None
    # Older daemons without token-cache support return ok=False with an unknown-action error.
    if resp.get("ok") is False and "unknown" in str(resp.get("error") or "").lower():
        return None
    return resp


def acquire_token(
    provider: str,
    resource: str,
    *,
    force_refresh: bool = False,
    use_service: bool = True,
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Acquire a short-lived token across processes via VaultService or protected disk cache."""
    prov = provider.strip().lower()
    az_dir = azure_config_dir() if prov == "az" else None
    profile_fp = azure_profile_fingerprint(az_dir) if prov == "az" else ""
    if use_service and cache_dir is None and not is_token_cache_disabled():
        req: dict[str, Any] = {
            "action": "token-cache",
            "op": "get",
            "provider": prov,
            "resource": resource,
            "refresh": bool(force_refresh),
            "profile_fp": profile_fp,
        }
        if az_dir is not None:
            req["az_config_dir"] = str(az_dir)
        resp = _try_service(req)
        if resp is not None and resp.get("code") != "az_profile_mismatch":
            return {**resp, "transport": "service"}
    store = TokenCacheStore(cache_dir=cache_dir)
    result = store.get_or_mint(
        prov, resource, force_refresh=force_refresh, profile_fp=profile_fp, az_dir=az_dir,
    )
    return {**result, "transport": "disk"}


def store_token(
    provider: str,
    resource: str,
    token: str,
    *,
    ttl_seconds: float = DEFAULT_MAX_TTL_S,
    use_service: bool = True,
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Store a caller-supplied short-lived token in the cross-process cache."""
    prov = provider.strip().lower()
    if type(ttl_seconds) is bool or not math.isfinite(float(ttl_seconds)) or float(ttl_seconds) <= 0:
        return {
            "ok": False,
            "provider": prov,
            "resource": resource,
            "error": "ttl_seconds must be a finite positive number",
            "transport": "none",
        }
    az_dir = azure_config_dir() if prov == "az" else None
    profile_fp = azure_profile_fingerprint(az_dir) if prov == "az" else ""
    if use_service and cache_dir is None and not is_token_cache_disabled():
        req: dict[str, Any] = {
            "action": "token-cache",
            "op": "put",
            "provider": prov,
            "resource": resource,
            "access_token": token,
            "ttl_seconds": float(ttl_seconds),
            "profile_fp": profile_fp,
        }
        if az_dir is not None:
            req["az_config_dir"] = str(az_dir)
        resp = _try_service(req, timeout=5.0)
        if resp is not None:
            return {**resp, "transport": "service"}
    store = TokenCacheStore(cache_dir=cache_dir)
    now = time.time()
    stored = store.put(
        prov,
        resource,
        token,
        now + float(ttl_seconds),
        profile_fp=profile_fp,
        az_dir=az_dir,
        now=now,
        require_persist=True,
    )
    if stored is None:
        return {
            "ok": False,
            "provider": prov,
            "resource": resource,
            "error": "token cache disabled, unwritable, or token already expired",
            "transport": "disk",
        }
    return {
        "ok": True,
        "provider": prov,
        "resource": resource,
        "valid_until": stored,
        "transport": "disk",
    }


def invalidate_token(
    provider: str,
    resource: str,
    *,
    use_service: bool = True,
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Invalidate a cached short-lived token (disk first, then running VaultService)."""
    prov = provider.strip().lower()
    az_dir = azure_config_dir() if prov == "az" else None
    profile_fp = azure_profile_fingerprint(az_dir) if prov == "az" else ""
    # Always delete the protected disk entry before waiting on service IPC so a
    # slow/wedged daemon can never leave a rejected token behind on disk.
    disk_removed, disk_err = TokenCacheStore(cache_dir=cache_dir).invalidate_with_status(
        prov, resource, profile_fp=profile_fp, az_dir=az_dir,
    )
    service_removed = False
    service_err = ""
    if use_service and cache_dir is None:
        req: dict[str, Any] = {
            "action": "token-cache",
            "op": "invalidate",
            "provider": prov,
            "resource": resource,
            "profile_fp": profile_fp,
        }
        if az_dir is not None:
            req["az_config_dir"] = str(az_dir)
        resp = _try_service(req, timeout=2.0)
        if resp is not None:
            if resp.get("ok"):
                service_removed = bool(resp.get("removed", False))
            elif resp.get("error"):
                service_err = str(resp["error"])
    combined_err = "; ".join(e for e in (disk_err, service_err) if e)
    if combined_err:
        return {
            "ok": False,
            "provider": prov,
            "resource": resource,
            "removed": service_removed or disk_removed,
            "error": combined_err,
        }
    return {
        "ok": True,
        "provider": prov,
        "resource": resource,
        "removed": service_removed or disk_removed,
    }


def _cmd_get(args: argparse.Namespace) -> int:
    result = acquire_token(
        args.provider,
        args.resource,
        force_refresh=bool(args.refresh),
        use_service=not bool(args.no_service),
    )
    if args.json:
        print(json.dumps(result, sort_keys=True))
    elif result.get("ok"):
        sys.stdout.write(str(result["access_token"]))
        if sys.stdout.isatty():
            sys.stdout.write("\n")
    else:
        print(f"Error: {result.get('error', 'token unavailable')}", file=sys.stderr)
    return 0 if result.get("ok") else 1


def _cmd_put(args: argparse.Namespace) -> int:
    token = sys.stdin.read().strip()
    if not token:
        err = {"ok": False, "error": "empty token on stdin"}
        if args.json:
            print(json.dumps(err, sort_keys=True))
        else:
            print("Error: empty token on stdin", file=sys.stderr)
        return 1
    result = store_token(
        args.provider,
        args.resource,
        token,
        ttl_seconds=float(args.ttl),
        use_service=not bool(args.no_service),
    )
    if args.json:
        print(json.dumps(result, sort_keys=True))
    elif not result.get("ok"):
        print(f"Error: {result.get('error', 'token store failed')}", file=sys.stderr)
    return 0 if result.get("ok") else 1


def _cmd_invalidate(args: argparse.Namespace) -> int:
    result = invalidate_token(
        args.provider,
        args.resource,
        use_service=not bool(args.no_service),
    )
    if args.json:
        print(json.dumps(result, sort_keys=True))
    return 0 if result.get("ok") else 1


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``agent-vault token-cache {get,put,invalidate}`` subcommands."""
    parser = subparsers.add_parser(
        "token-cache",
        help="Cross-process cache for short-lived minted provider tokens (e.g. Azure CLI AAD)",
    )
    tc_sub = parser.add_subparsers(dest="token_cache_command", required=True)

    p_get = tc_sub.add_parser("get", help="Return a cached token or mint a fresh one for supported providers")
    p_get.add_argument("--provider", required=True, help="Token provider name (e.g. az)")
    p_get.add_argument("--resource", required=True, help="Target resource/audience/scope identifier")
    p_get.add_argument("--refresh", action="store_true", help="Force a fresh mint instead of returning cache")
    p_get.add_argument("--no-service", action="store_true", help="Use protected on-disk cache directly")
    p_get.add_argument("--json", action="store_true", help="Emit JSON result including expiry and cache-hit state")
    p_get.set_defaults(func=_cmd_get)

    p_put = tc_sub.add_parser("put", help="Store a short-lived token read from stdin into the shared cache")
    p_put.add_argument("--provider", required=True, help="Token provider name")
    p_put.add_argument("--resource", required=True, help="Target resource/audience/scope identifier")
    p_put.add_argument("--ttl", type=float, default=DEFAULT_MAX_TTL_S, help="Lifetime in seconds (capped)")
    p_put.add_argument("--no-service", action="store_true", help="Use protected on-disk cache directly")
    p_put.add_argument("--json", action="store_true", help="Emit JSON result")
    p_put.set_defaults(func=_cmd_put)

    p_inv = tc_sub.add_parser("invalidate", help="Invalidate a cached short-lived token")
    p_inv.add_argument("--provider", required=True, help="Token provider name")
    p_inv.add_argument("--resource", required=True, help="Target resource/audience/scope identifier")
    p_inv.add_argument("--no-service", action="store_true", help="Invalidate on-disk cache directly")
    p_inv.add_argument("--json", action="store_true", help="Emit JSON result")
    p_inv.set_defaults(func=_cmd_invalidate)


__all__ = [
    "acquire_token",
    "invalidate_token",
    "register",
    "store_token",
]
