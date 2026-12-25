"""Opted-in maintenance through the selected existing protected-cache service."""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

from .cache_maintenance import FAILURE_MESSAGES, protection_failure
from .cache_write import WRITE_REASON_MESSAGES, CacheWriteReason, CacheWriteStage
from .command_transport import CommandRoute

CONTRACT = "agent-vault.cache-maintenance"
SUPPORTED_VERSION = 1


def _failure(message: str) -> int:
    print(f"Error: {message}", file=sys.stderr)
    return 1


def _supported(response: object, operation: str) -> bool:
    if not isinstance(response, dict) or response.get("ok") is not True:
        return False
    metadata = response.get("cache_maintenance")
    return bool(
        response.get("accepting_work") is True
        and isinstance(metadata, dict)
        and metadata.get("contract") == CONTRACT
        and type(metadata.get("version")) is int and metadata["version"] == SUPPORTED_VERSION
        and metadata.get("owner") == "selected-service"
        and metadata.get("returns_credentials") is False
        and isinstance(metadata.get("operations"), list)
        and operation in metadata["operations"]
    )


def _result(response: object) -> bool:
    return bool(
        isinstance(response, dict) and response.get("ok") is True
        and response.get("contract") == CONTRACT
        and type(response.get("version")) is int and response["version"] == SUPPORTED_VERSION
        and response.get("owner") == "selected-service"
        and type(response.get("present")) is bool
    )


def _write_failure(response: object) -> str | None:
    if not isinstance(response, dict) or response.get("ok") is not False:
        return None
    code = response.get("code")
    stage = response.get("write_stage")
    reason = response.get("write_reason")
    if (
        code in ("cache_unavailable", "cache_primary_unreadable", "cache_replica_unavailable")
        and stage == CacheWriteStage.READBACK.value
    ):
        return f"{FAILURE_MESSAGES[code]} ({code}); write_stage=readback"
    if code != "cache_write_failed":
        return None
    message = "selected service could not verify its protected cache write (cache_write_failed)"
    if isinstance(stage, str):
        try:
            message = f"{message}; write_stage={CacheWriteStage(stage).value}"
        except ValueError:
            pass
    if isinstance(reason, str):
        try:
            resolved_reason = CacheWriteReason(reason)
            message = (
                f"{message}; write_reason={resolved_reason.value} "
                f"({WRITE_REASON_MESSAGES[resolved_reason]})"
            )
        except ValueError:
            pass
    return message


def command(args: Any, entries: list[tuple[str, str]], operation: str) -> int:
    from . import cli, config
    from .serving_context import unverified_provider

    if operation == "populate" and (
        getattr(args, "prompt", False) or getattr(args, "verify", False)
    ):
        return _failure(
            "selected-service maintenance does not unlock or check backend existence; "
            "unlock separately, or use cache-verify to inspect protected records",
        )
    request_operation = "populate" if operation == "populate" else "verify"
    try:
        context = config.resolve_context()
        route = CommandRoute()
        provider = cli.send_command(
            {"action": "ping", **({"inspect_cache_protection": True} if operation == "status" else {})},
            timeout=5.0, strict_endpoint=True, require_endpoint=True,
            _context=context, _route=route,
        )
        serving = provider.get("serving_context") if provider else None
        protection = provider.get("cache_protection") if provider else None
        if provider and provider.get("ok") and unverified_provider(
            provider, is_windows=config.IS_WINDOWS, delegated_core=route.delegated_core,
            host_owned_selection=route.host_owned_selection,
        ):
            return _failure(FAILURE_MESSAGES["context_mismatch"])
        if not _supported(provider, request_operation):
            return _failure(
                "selected running service does not advertise the required cache-maintenance contract",
            )
        if route.sender is None:
            return _failure("selected service qualification did not retain a transport")
        if isinstance(protection, dict) and (code := protection_failure(protection)):
            if getattr(args, "json", False):
                print(json.dumps({
                    "owner": "selected-service", "state": "unavailable", "code": code,
                    "serving_context": serving, "cache_protection": protection,
                }, sort_keys=True))
                return 1
            return _failure(FAILURE_MESSAGES[code])
        present = 0
        missing: list[str] = []
        for entry, field in entries:
            response = cli.send_command({
                "action": "cache-maintenance", "operation": request_operation,
                "entry": entry, "field": field,
            }, timeout=15.0, strict_endpoint=True, require_endpoint=True, _context=context, _route=route)
            if not _result(response):
                code = response.get("code") if isinstance(response, dict) else None
                if isinstance(response, dict) and response.get("needs_unlock") is True:
                    code = "needs_unlock"
                diagnostic = _write_failure(response) if operation == "populate" and code != "needs_unlock" else None
                message = (
                    diagnostic or (FAILURE_MESSAGES.get(code) if isinstance(code, str) else None)
                ) or "selected service cache maintenance was not confirmed"
                return _failure(f"{message}; verified {present}/{len(entries)} protected records")
            assert response is not None
            if response["present"]:
                present += 1
            elif operation == "populate":
                return _failure("selected service did not verify its protected cache write")
            else:
                missing.append(f"{entry} [{field}]")
    except (OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError):
        return _failure("selected service is unavailable; no local cache fallback was attempted")

    if operation == "status":
        owner_check = serving if isinstance(serving, dict) else {"state": "unverified"}
        cache_health = protection if isinstance(protection, dict) else {"primary": "unverified"}
        payload = {
            "owner": "selected-service", "configured_target_count": len(entries),
            "present": present, "missing": missing,
            "state": "inspected" if entries else "no-targets",
            "serving_context": owner_check, "cache_protection": cache_health,
        }
        if getattr(args, "json", False):
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(f"owner: selected-service\nconfigured targets: {len(entries)}")
            print(f"protected present: {present}/{len(entries)}")
            print(f"serving context: {owner_check.get('context', 'unverified')}")
            print(f"primary protected cache: {cache_health.get('primary', 'unverified')}")
            print(f"machine replica: {cache_health.get('replica', 'unverified')}")
        return 0
    if operation == "verify":
        if getattr(args, "json", False):
            print(json.dumps({"present": present, "total": len(entries), "missing": missing}, indent=2))
        else:
            print(f"Cached: {present}/{len(entries)}")
            for entry in missing:
                print(f"  missing: {entry}", file=sys.stderr)
        return 2 if missing else 0
    print(f"Cached {present} credential(s), 0 failed")
    return 0
