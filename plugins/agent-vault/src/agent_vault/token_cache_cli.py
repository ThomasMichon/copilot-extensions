"""CLI and programmatic client for ``agent-vault token-cache`` cross-process token reuse."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any

from .token_cache import (
    DEFAULT_MAX_TTL_S,
    TOKEN_CACHE_DIR_ENV,
    TokenCacheStore,
    azure_config_dir,
    azure_profile_fingerprint,
    is_token_cache_disabled,
)

SERVICE_IPC_TIMEOUT_S = 30.0
SERVICE_PUT_IPC_TIMEOUT_S = 5.0
SERVICE_INVALIDATE_TIMEOUT_S = 2.0
SERVICE_TOKEN_TIMEOUT_S = SERVICE_IPC_TIMEOUT_S


def _has_explicit_cache_dir(cache_dir: Path | None) -> bool:
    """Return True when caller selected an explicit token-cache dir (arg or env override)."""
    return cache_dir is not None or bool(os.environ.get(TOKEN_CACHE_DIR_ENV, "").strip())


def _is_retryable_service_unavailable(resp: dict[str, Any]) -> bool:
    if resp.get("ok") is not False:
        return False
    err = str(resp.get("error") or "").strip().lower()
    return (
        err in {"service_transition", "token_cache_requires_owner_ipc"}
        or resp.get("accepting_work") is False
        or resp.get("retryable") is True
        or "unknown" in err
    )


def _service_ipc_supported() -> bool:
    """Return True only on platforms with owner-gated service IPC (0600 AF_UNIX)."""
    return sys.platform != "win32"


def _try_service(
    request: dict[str, Any], *, timeout: float = SERVICE_IPC_TIMEOUT_S,
) -> dict[str, Any] | None:
    """Send a token-cache request to a running VaultService over owner-gated Unix IPC."""
    if not _service_ipc_supported():
        return None
    from . import cli
    from .command_transport import CommandRoute

    try:
        resp = cli.send_command(
            request, timeout=timeout, _route=CommandRoute(native_local_only=True),
        )
    except Exception:
        return None
    if not isinstance(resp, dict):
        return None
    if _is_retryable_service_unavailable(resp):
        return None
    return resp


def _validate_positive_timeout(value: float) -> float | None:
    if type(value) is bool or not math.isfinite(float(value)) or float(value) <= 0:
        return None
    return float(value)


def acquire_token(
    provider: str,
    resource: str,
    *,
    force_refresh: bool = False,
    use_service: bool = True,
    cache_dir: Path | None = None,
    ipc_timeout: float = SERVICE_IPC_TIMEOUT_S,
) -> dict[str, Any]:
    """Acquire a short-lived token across processes via VaultService or protected disk cache."""
    prov = provider.strip().lower()
    valid_timeout = _validate_positive_timeout(ipc_timeout)
    if valid_timeout is None:
        return {
            "ok": False,
            "provider": prov,
            "resource": resource,
            "error": "ipc_timeout must be a finite positive number",
            "transport": "none",
        }
    az_dir = azure_config_dir() if prov == "az" else None
    profile_fp = azure_profile_fingerprint(az_dir) if prov == "az" else ""
    if use_service and not _has_explicit_cache_dir(cache_dir) and not is_token_cache_disabled():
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
        resp = _try_service(req, timeout=valid_timeout)
        if resp is not None and resp.get("code") != "az_profile_mismatch":
            return {**resp, "transport": "service"}
    store = TokenCacheStore(cache_dir=cache_dir)
    result = store.get_or_mint(
        prov, resource, force_refresh=force_refresh, az_dir=az_dir,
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
    ipc_timeout: float = SERVICE_PUT_IPC_TIMEOUT_S,
) -> dict[str, Any]:
    """Store a caller-supplied short-lived token in the cross-process cache."""
    prov = provider.strip().lower()
    if (
        type(ttl_seconds) is bool
        or not math.isfinite(float(ttl_seconds))
        or float(ttl_seconds) <= 0
    ):
        return {
            "ok": False,
            "provider": prov,
            "resource": resource,
            "error": "ttl_seconds must be a finite positive number",
            "transport": "none",
        }
    valid_timeout = _validate_positive_timeout(ipc_timeout)
    if valid_timeout is None:
        return {
            "ok": False,
            "provider": prov,
            "resource": resource,
            "error": "ipc_timeout must be a finite positive number",
            "transport": "none",
        }
    az_dir = azure_config_dir() if prov == "az" else None
    profile_fp = azure_profile_fingerprint(az_dir) if prov == "az" else ""
    if use_service and not _has_explicit_cache_dir(cache_dir) and not is_token_cache_disabled():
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
        resp = _try_service(req, timeout=valid_timeout)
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
    ipc_timeout: float = SERVICE_INVALIDATE_TIMEOUT_S,
) -> dict[str, Any]:
    """Invalidate a cached short-lived token (disk first, then running VaultService)."""
    prov = provider.strip().lower()
    valid_timeout = _validate_positive_timeout(ipc_timeout)
    if valid_timeout is None:
        return {
            "ok": False,
            "provider": prov,
            "resource": resource,
            "removed": False,
            "error": "ipc_timeout must be a finite positive number",
        }
    az_dir = azure_config_dir() if prov == "az" else None
    profile_fp = azure_profile_fingerprint(az_dir) if prov == "az" else ""
    # Always delete the protected disk entry before waiting on service IPC so a
    # slow/wedged daemon can never leave a rejected token behind on disk.
    disk_removed, disk_err = TokenCacheStore(cache_dir=cache_dir).invalidate_with_status(
        prov, resource, profile_fp=profile_fp, az_dir=az_dir,
    )
    service_removed = False
    service_err = ""
    if use_service and not _has_explicit_cache_dir(cache_dir):
        req: dict[str, Any] = {
            "action": "token-cache",
            "op": "invalidate",
            "provider": prov,
            "resource": resource,
            "profile_fp": profile_fp,
        }
        if az_dir is not None:
            req["az_config_dir"] = str(az_dir)
        resp = _try_service(req, timeout=valid_timeout)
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
        ipc_timeout=float(args.ipc_timeout),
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
        ipc_timeout=float(args.ipc_timeout),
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
        ipc_timeout=float(args.ipc_timeout),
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

    p_get = tc_sub.add_parser(
        "get", help="Return a cached token or mint a fresh one for supported providers",
    )
    p_get.add_argument("--provider", required=True, help="Token provider name (e.g. az)")
    p_get.add_argument("--resource", required=True, help="Target resource/audience/scope")
    p_get.add_argument(
        "--refresh", action="store_true", help="Force a fresh mint instead of returning cache",
    )
    p_get.add_argument(
        "--no-service", action="store_true", help="Use protected on-disk cache directly",
    )
    p_get.add_argument(
        "--ipc-timeout",
        type=float,
        default=SERVICE_IPC_TIMEOUT_S,
        help="Bounded service IPC timeout in seconds before disk fallback",
    )
    p_get.add_argument(
        "--json", action="store_true", help="Emit JSON result including expiry and revision",
    )
    p_get.set_defaults(func=_cmd_get)

    p_put = tc_sub.add_parser(
        "put", help="Store a short-lived token read from stdin into the shared cache",
    )
    p_put.add_argument("--provider", required=True, help="Token provider name")
    p_put.add_argument("--resource", required=True, help="Target resource/audience/scope")
    p_put.add_argument(
        "--ttl", type=float, default=DEFAULT_MAX_TTL_S, help="Lifetime in seconds (capped)",
    )
    p_put.add_argument(
        "--no-service", action="store_true", help="Use protected on-disk cache directly",
    )
    p_put.add_argument(
        "--ipc-timeout",
        type=float,
        default=SERVICE_PUT_IPC_TIMEOUT_S,
        help="Bounded service IPC timeout in seconds before disk fallback",
    )
    p_put.add_argument("--json", action="store_true", help="Emit JSON result")
    p_put.set_defaults(func=_cmd_put)

    p_inv = tc_sub.add_parser("invalidate", help="Invalidate a cached short-lived token")
    p_inv.add_argument("--provider", required=True, help="Token provider name")
    p_inv.add_argument("--resource", required=True, help="Target resource/audience/scope")
    p_inv.add_argument(
        "--no-service", action="store_true", help="Invalidate on-disk cache directly",
    )
    p_inv.add_argument(
        "--ipc-timeout",
        type=float,
        default=SERVICE_INVALIDATE_TIMEOUT_S,
        help="Bounded service IPC timeout in seconds",
    )
    p_inv.add_argument("--json", action="store_true", help="Emit JSON result")
    p_inv.set_defaults(func=_cmd_invalidate)


__all__ = [
    "SERVICE_INVALIDATE_TIMEOUT_S",
    "SERVICE_IPC_TIMEOUT_S",
    "SERVICE_PUT_IPC_TIMEOUT_S",
    "SERVICE_TOKEN_TIMEOUT_S",
    "acquire_token",
    "invalidate_token",
    "register",
    "store_token",
]
