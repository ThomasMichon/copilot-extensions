"""Cache-first credential reads and authoritative cache reconciliation."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
import os
import subprocess
import sys
from typing import Any, TypedDict

from . import config
from .cache_dpapi import CacheDecryptionUnavailable
from .credential_fields import attribute_name, canonical_field

CACHE_DECRYPTION_WARNING = (
    "cache_decryption_unavailable; protected cache retained; service-only read"
)


@dataclass(frozen=True)
class CredentialRead:
    code: int
    value: str | None = None
    error: str | None = None
    source: str = "service"
    warning: str | None = None


class _CacheOptions(TypedDict, total=False):
    strict: bool
    legacy_entry: str | None


class _EndpointOptions(TypedDict, total=False):
    strict_endpoint: bool
    require_endpoint: bool


def legacy_cache_entry(entry: str, normalized: str) -> str | None:
    if config.PINNED_CONTEXT_ENV in os.environ or normalized != config.normalize_entry(entry, ""):
        return None
    return entry


def read_credential(args: Any, *, non_persisting: bool = False) -> CredentialRead:
    from .cache import get_cache

    entry = args.entry
    field = canonical_field(args.field or "password")
    try:
        context = config.resolve_context()
        cache_entry = config.normalize_entry(entry, context.group)
    except (RuntimeError, ValueError, OSError) as exc:
        if not isinstance(exc, RuntimeError) and not getattr(args, "strict_cache", False):
            raise
        return CredentialRead(
            1, error="context_invalid; repair configured or pinned vault selection and retry",
            source="none",
        )
    refresh = getattr(args, "refresh", False)
    cache_only = getattr(args, "cache_only", False)
    max_cache_age = getattr(args, "max_cache_age", None)
    pinned = config.PINNED_CONTEXT_ENV in os.environ
    if cache_only and pinned and os.environ.get(config.HOME_ENV):
        from pathlib import Path
        from .identity_context import identity_cache_digest, validate_payload_cache

        try:
            cache_dir_env = os.environ.get("AGENT_VAULT_CACHE_DIR", "")
            if os.environ.get("AGENT_VAULT_ENFORCE_PAYLOAD_CACHE_SCOPE") == "1":
                validate_payload_cache(
                    os.environ.get(config.PINNED_CONTEXT_ENV, ""),
                    os.environ.get("AGENT_VAULT_CACHE", ""),
                    cache_dir_env,
                    os.environ.get(config.HOME_ENV, ""),
                    os.environ.get(config.INSTALLATION_ID_ENV, ""),
                    str(config.home_dir().resolve()),
                    config.installation_id() or "",
                )
            elif cache_dir_env:
                if not context.kpdb:
                    raise RuntimeError("Pinned vault context requires a database path")
                expected_digest = identity_cache_digest(
                    context.kpdb, str(config.home_dir()), config.installation_id() or "",
                )
                selected_parts = Path(cache_dir_env).resolve().parts
                if len(selected_parts) < 2 or selected_parts[-2:] != ("identity", expected_digest):
                    raise RuntimeError("Identity cache pin does not match pinned database/home digest")
        except (OSError, RuntimeError, ValueError):
            return CredentialRead(
                1,
                error="context_invalid; repair configured or pinned vault selection and retry",
                source="none",
            )
    cache = get_cache()
    legacy_entry = legacy_cache_entry(entry, cache_entry)
    strict_cache = getattr(args, "strict_cache", False)
    require_running = non_persisting or getattr(args, "require_running", False)
    readonly_cache = non_persisting or pinned or strict_cache or cache_only
    cache_decryption_failed = False
    cache_warning = None

    if cache.enabled and (not refresh or strict_cache):
        try:
            cached = cache.get(
                cache_entry,
                field,
                max_age_seconds=max_cache_age,
                legacy_entry=legacy_entry,
                legacy_field=attribute_name(field),
                **({"readonly": True} if readonly_cache else {}),
            )
        except CacheDecryptionUnavailable:
            cache_decryption_failed = True
            cache_warning = CACHE_DECRYPTION_WARNING
            cached = None
            if cache_only:
                return CredentialRead(
                    1, error="cache_decryption_unavailable; selected protected cache is unreadable",
                    source="cache",
                )
        except (OSError, RuntimeError, ValueError):
            if not pinned:
                raise
            return CredentialRead(
                1, error="cache_read_failed; selected protected cache could not be read",
                source="cache",
            )
        if cached is not None and not refresh:
            return CredentialRead(0, value=cached, source="cache")
    if cache_only:
        if pinned:
            code = "cache_missing" if cache.enabled else "cache_unavailable"
            error = f"{code}; selected entry is not available in the protected cache"
        else:
            error = f"{entry} [{field}] not in cache"
        return CredentialRead(1, error=error, source="cache")

    from . import cli
    from .read_client import ReadSession

    session = ReadSession(context=context)
    try:
        with session.activate():
            if require_running:
                running = cli.send_command(
                    {"action": "ping"}, timeout=5.0, strict_endpoint=True, require_endpoint=True,
                )
                ready = cli._ready_for_work(running)
            else:
                ready = cli.ensure_service()
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError):
        if not (strict_cache or require_running):
            raise
        return CredentialRead(
            1, error="service_unavailable; vault service could not be reached",
            warning=cache_warning,
        )
    if not ready:
        error = (
            "service_unavailable; selected vault service must already be running"
            if require_running else "could not start vault service"
        )
        return CredentialRead(1, error=error, warning=cache_warning)

    request = {
        "action": "get-readonly" if non_persisting else "get",
        "entry": entry,
        "field": field,
    }
    if not non_persisting:
        request["refresh"] = refresh or max_cache_age is not None
    if not non_persisting and getattr(args, "prompt", False):
        request["allow_prompt"] = True
    authoritative = not non_persisting and (refresh or max_cache_age is not None)
    read_lock = (
        cache.replacement_lock()
        if authoritative and not cache_decryption_failed else contextlib.nullcontext()
    )
    succeeded = False
    reconciliation_failed = False
    cache_options: _CacheOptions = (
        {"strict": True, "legacy_entry": legacy_entry} if strict_cache else {}
    )
    endpoint_options: _EndpointOptions = (
        {"strict_endpoint": True, "require_endpoint": True} if require_running else {}
    )
    with read_lock, session.activate():
        try:
            resp = cli.send_command(
                request, timeout=10.0 if non_persisting else None,
                **endpoint_options,
            )
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError):
            if not (strict_cache or require_running):
                raise
            return CredentialRead(
                1, error="service_read_failed; vault service request did not complete",
                warning=cache_warning,
            )
        cache_warning = "; ".join(
            warning for warning in (cache_warning, session.warning) if warning
        ) or None
        if resp is not None and (
            not isinstance(resp, dict)
            or type(resp.get("ok")) is not bool
            or (resp["ok"] and not isinstance(resp.get("value"), str))
            or (
                resp.get("generation") is not None
                and type(resp["generation"]) is not int
            )
        ):
            return CredentialRead(
                1, error="service_response_invalid; vault service returned an invalid response",
                warning=cache_warning,
            )
        if resp and resp.get("ok"):
            value = resp["value"]
            succeeded = True
            if not non_persisting and cache.enabled and not cache_decryption_failed:
                generation = resp.get("generation")
                if authoritative:
                    reconciliation_failed = not cache.reconcile_authoritative(
                        cache_entry,
                        field,
                        value,
                        int(generation) if generation is not None else None,
                        **cache_options,
                    )
                else:
                    cached_ok = cache.put(
                        cache_entry, field, value,
                        *(() if generation is None else (int(generation),)),
                        **cache_options,
                    )
                    reconciliation_failed = strict_cache and not cached_ok
    if reconciliation_failed or (succeeded and authoritative and cache_decryption_failed):
        return CredentialRead(
            2, error="credential was read, but the persistent cache could not be reconciled",
            warning=cache_warning,
        )
    if succeeded:
        return CredentialRead(
            0, value=value,
            warning=cache_warning,
        )

    error = resp.get("error", "unknown") if resp else "service unreachable"
    return CredentialRead(1, error=error, warning=cache_warning)


def cmd_get(args: Any) -> int:
    result = read_credential(args)
    if result.warning:
        print(f"Warning: {result.warning}", file=sys.stderr)
    if result.code == 0:
        print(result.value)
    else:
        print(f"Error: {result.error}", file=sys.stderr)
    return result.code
