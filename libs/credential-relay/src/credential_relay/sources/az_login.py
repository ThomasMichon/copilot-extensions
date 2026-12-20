"""Azure CLI token source.

Returns Azure access tokens via ``az account get-access-token``.
Handles the ``get-azure-token`` relay action, returning the token in
git-credential-protocol key=value format for uniform framing.

This is a HIGH-TRUST credential source. It must be explicitly enabled
and configured with an exact-match resource allowlist. Tokens are
bearer credentials that grant cloud control equivalent to the host's
``az login`` session.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import shutil
import subprocess
import sys
import time
from typing import Any

from agent_procutil import JobHandle, spawn_in_kill_on_close_job

from ..server import ACCESS_DENIED_RESPONSE

log = logging.getLogger("credential-relay.az-login")

_SUBPROCESS_FLAGS: int = getattr(subprocess, "CREATE_NO_WINDOW") if sys.platform == "win32" else 0

# Safety margin: expire cached tokens 5 minutes early
_EXPIRY_SAFETY_MARGIN = 300

# A bare AAD *resource* -- an app GUID (e.g. the Azure DevOps resource
# ``499b84ac-1321-427f-aa17-267ca6975798``) -- must be turned into a v2 *scope*
# by appending ``/.default`` before calling ``az ... --scope``. The
# azure-auth-helper broker contract nominally sends a scope, but callers (e.g.
# ado-auth-helper ``get-access-token "<resource>"``) routinely pass a bare
# resource, and ``az account get-access-token --scope <bare-resource>`` fails
# with "Please explicitly log in with: az login --scope <resource>".
# Normalizing to ``<resource>/.default`` is what actually lets a logged-in host
# mint the token (verified live). See #77.
_GUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

# Substrings marking an ``az account get-access-token`` failure as a genuine
# *host not logged in / needs consent* condition. az conflates a bad --scope and
# a real sign-in gap into the same "please explicitly log in" message, so AFTER
# scope normalization this reliably means the host must run ``az login``.
_NEEDS_LOGIN_MARKERS = (
    "please explicitly log in",
    "az login",
    "status_incorrectconfiguration",
    "no subscription found",
    "refresh token has expired",
    "aadsts",
    "please run 'az login'",
)


async def _settle_process(
    proc: asyncio.subprocess.Process, job: JobHandle | None, *, drain: bool,
) -> None:
    try:
        if job is not None:
            job.close()
    finally:
        if drain:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
            await proc.communicate()


async def _finish_process(
    proc: asyncio.subprocess.Process, job: JobHandle | None, *, drain: bool,
) -> None:
    cleanup = asyncio.create_task(_settle_process(proc, job, drain=drain))
    cancelled = False
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            cancelled = True
    await cleanup
    if cancelled:
        raise asyncio.CancelledError


def _to_scope(target: str) -> str:
    """Canonicalize an AAD resource/scope to a valid ``--scope`` value.

    A bare *resource* (an app GUID like the Azure DevOps resource, or a resource
    URI such as ``https://storage.azure.com`` / ``api://<guid>`` with no scope
    path) is turned into its default scope ``<resource>/.default``. A value that
    already carries a scope suffix (``.../.default`` or an explicit
    ``.../user_impersonation``-style path) is returned unchanged.
    """
    t = (target or "").strip()
    if not t or t.endswith("/.default"):
        return t
    core = t.rstrip("/")
    if _GUID_RE.match(core):
        return core + "/.default"
    if "://" in core:
        after = core.split("://", 1)[1]
        # scheme://host with no path segment == a bare resource URI
        if "/" not in after:
            return core + "/.default"
        return t
    # bare token, no scheme and no scope suffix (e.g. an app-id URI host) --
    # treat as a resource and request its default scope.
    if "/" not in core:
        return core + "/.default"
    return t


def _az_argv(rest: list[str]) -> list[str] | None:
    """Build an argv that can launch the Azure CLI cross-platform.

    On Windows ``az`` is ``az.cmd``; ``create_subprocess_exec`` cannot launch a
    ``.cmd``/``.bat`` directly (CreateProcess needs ``cmd.exe``), so resolve the
    real path via ``shutil.which`` and route batch wrappers through ``cmd /c``.
    Returns None if the CLI is not found.
    """
    az = shutil.which("az")
    if not az:
        return None
    if sys.platform == "win32" and az.lower().endswith((".cmd", ".bat")):
        return ["cmd", "/c", az, *rest]
    return [az, *rest]


class AzLoginSource:
    """Resolves Azure access tokens via ``az account get-access-token``.

    Supports the ``get-azure-token`` action only. Returns tokens in
    key=value format::

        protocol=https
        host=management.azure.com
        token=eyJ0eXAi...
        expires_on=1700000000

    Security:
    - Disabled by default -- must be explicitly enabled in the adopting
      repo's .agent-*/config.yaml (e.g. .agent-codespaces/config.yaml)
    - Exact-match resource allowlist -- no globbing
    - Tokens are cached until 5 minutes before expiry
    - Token values are never logged (only resource/tenant metadata)
    - Requests for unlisted resources are denied with a clear message
    """

    def __init__(
        self,
        allowed_resources: list[str] | None = None,
        cache_ttl_override: float | None = None,
    ) -> None:
        self._allowed_resources = frozenset(allowed_resources or [])
        self._cache_ttl_override = cache_ttl_override
        # {(resource, tenant): (response_text, expiry_time)}
        self._cache: dict[tuple[str, str], tuple[str, float]] = {}
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}

    @property
    def name(self) -> str:
        return "az-login"

    def supports(self, action: str, fields: dict[str, str]) -> bool:
        """Supports ``get-azure-token`` action only."""
        return action == "get-azure-token"

    @staticmethod
    def _normalize(target: str) -> str:
        """Canonicalize a resource/scope for allowlist matching.

        Treats the resource form (``https://storage.azure.com/``) and the scope
        form (``https://storage.azure.com/.default``) as equivalent, ignoring a
        trailing slash, so an allowlist entry in either form matches a request
        in either form.
        """
        t = target.strip()
        if t.endswith("/.default"):
            t = t[: -len("/.default")]
        return t.rstrip("/")

    def _is_allowed(self, target: str) -> bool:
        """Whether a resource/scope may be minted (``*`` = any)."""
        if "*" in self._allowed_resources:
            return True
        norm = self._normalize(target)
        return any(self._normalize(a) == norm for a in self._allowed_resources)

    async def resolve(
        self, action: str, fields: dict[str, str], *, timeout: float = 30.0,
    ) -> str | None:
        """Resolve an Azure access token via ``az account get-access-token``.

        Accepts either a ``scope`` field (an AAD scope like
        ``https://storage.azure.com/.default``, passed to ``az ... --scope``) or
        a ``resource`` field (``https://storage.azure.com/``, ``--resource``).
        The official ``azure-auth-helper get-access-token "<scope>"`` contract
        sends a scope.
        """
        scope = fields.get("scope", "")
        resource = fields.get("resource", "")
        tenant = fields.get("tenant", "")
        target = scope or resource

        if not target:
            log.warning("get-azure-token request missing 'scope'/'resource' field")
            return None

        # Policy: allowlist (exact, normalized) unless any-scope ("*").
        if not self._is_allowed(target):
            log.warning(
                "Denied get-azure-token for '%s' "
                "(not in allowed_resources: %s)",
                target,
                sorted(self._allowed_resources),
            )
            # Return an explicit, wire-visible denial (#4367) rather than
            # None: a bare closed connection with zero bytes is
            # indistinguishable, to a caller, from an unreachable relay or an
            # internal error -- the exact failure class this response line
            # exists to rule out. Never echoes the allowlist itself (which
            # would leak configured-resource details to the requesting
            # client); the reason a caller needs is "not allowed", not which
            # other resources are.
            return ACCESS_DENIED_RESPONSE

        # Check cache
        cache_key = (target, tenant)
        cached = self._cache.get(cache_key)
        if cached is not None:
            response_text, expiry = cached
            if time.time() < expiry:
                log.info(
                    "Cache hit for target=%s (expires in %ds)",
                    target,
                    int(expiry - time.time()),
                )
                return response_text
            self._cache.pop(cache_key, None)

        # Single-flight per (target, tenant) within one per-request deadline.
        deadline = time.monotonic() + timeout
        lock = self._locks.setdefault(cache_key, asyncio.Lock())
        remaining_lock = deadline - time.monotonic()
        if remaining_lock <= 0.0:
            log.error("az account get-access-token timed out before lock acquisition (%.0fs)", timeout)
            return None
        try:
            await asyncio.wait_for(lock.acquire(), timeout=remaining_lock)
        except (TimeoutError, asyncio.TimeoutError):
            log.error("az account get-access-token timed out waiting for lock (%.0fs)", timeout)
            return None
        try:
            cached = self._cache.get(cache_key)
            if cached is not None:
                response_text, expiry = cached
                if time.time() < expiry:
                    log.info(
                        "Cache hit for target=%s (expires in %ds)",
                        target,
                        int(expiry - time.time()),
                    )
                    return response_text
                self._cache.pop(cache_key, None)

            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                log.error("az account get-access-token timed out (%.0fs) for target=%s", timeout, target)
                return None

            # Call az CLI
            result = await self._run_az_get_token(
                resource=resource, scope=scope, tenant=tenant, timeout=remaining,
            )
            if result is None:
                return None

            token_data, response_text = result

            # Cache with TTL from token expiry (minus safety margin)
            expiry_time = self._compute_cache_expiry(token_data)
            if expiry_time > time.time():
                self._cache[cache_key] = (response_text, expiry_time)
                log.info(
                    "Cached token for target=%s tenant=%s (expires in %ds)",
                    target,
                    token_data.get("tenant", "default"),
                    int(expiry_time - time.time()),
                )

            return response_text
        finally:
            lock.release()

    def _compute_cache_expiry(self, token_data: dict[str, Any]) -> float:
        """Compute cache expiry from Azure CLI token response."""
        if self._cache_ttl_override is not None:
            return time.time() + self._cache_ttl_override

        # Azure CLI returns expiresOn (ISO 8601) or expires_on (epoch)
        expires_on = token_data.get("expires_on") or token_data.get("expiresOn")
        if expires_on is not None:
            try:
                # Try epoch timestamp first
                expiry = float(expires_on)
                return expiry - _EXPIRY_SAFETY_MARGIN
            except (ValueError, TypeError):
                pass

            # Try ISO 8601 datetime
            try:
                from datetime import datetime, timezone

                # Handle both "2024-01-15 12:00:00.000000" and ISO formats
                dt_str = str(expires_on).replace(" ", "T")
                if dt_str.endswith("Z"):
                    dt_str = dt_str[:-1] + "+00:00"
                dt = datetime.fromisoformat(dt_str)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp() - _EXPIRY_SAFETY_MARGIN
            except (ValueError, TypeError):
                log.warning("Could not parse token expiry: %s", expires_on)

        # Fallback: 1 hour cache
        return time.time() + 3600 - _EXPIRY_SAFETY_MARGIN

    async def _run_az_get_token(
        self,
        resource: str = "",
        *,
        scope: str = "",
        tenant: str = "",
        timeout: float = 30.0,
    ) -> tuple[dict[str, Any], str] | None:
        """Run ``az account get-access-token`` and return (parsed_json, response_text).

        Prefers ``--scope`` when a scope is given (the official
        ``azure-auth-helper`` contract sends an AAD scope like
        ``https://storage.azure.com/.default``); otherwise ``--resource``.
        """
        target = scope or resource
        scope_arg = _to_scope(target)
        cred_args = ["--scope", scope_arg] if scope_arg else ["--resource", resource]
        args = _az_argv([
            "account", "get-access-token",
            *cred_args,
            "--output", "json",
            *(["--tenant", tenant] if tenant else []),
        ])
        if args is None:
            log.error("az CLI not found on PATH")
            return None

        log.info(
            "Requesting Azure token for target=%s tenant=%s",
            target,
            tenant or "default",
        )

        proc, job, communicated = None, None, False
        deadline = time.monotonic() + timeout
        try:
            launch_remaining = deadline - time.monotonic()
            if launch_remaining <= 0.0:
                raise asyncio.TimeoutError
            proc, job = await asyncio.wait_for(
                spawn_in_kill_on_close_job(
                    *args,
                    require_job=True,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    creationflags=_SUBPROCESS_FLAGS,
                ),
                timeout=launch_remaining,
            )
            comm_remaining = deadline - time.monotonic()
            if comm_remaining <= 0.0:
                raise asyncio.TimeoutError
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=comm_remaining,
            )
            communicated = True
        except (TimeoutError, asyncio.TimeoutError):
            log.error(
                "az account get-access-token timed out (%.0fs) for target=%s",
                timeout,
                target,
            )
            return None
        except FileNotFoundError:
            log.error("az CLI not found on PATH")
            return None
        except RuntimeError:
            log.error("az CLI could not start with required process-tree containment")
            return None
        finally:
            if proc is not None:
                await _finish_process(proc, job, drain=not communicated)

        if proc.returncode != 0:
            err = stderr.decode(errors="replace").strip()
            if any(m in err.lower() for m in _NEEDS_LOGIN_MARKERS):
                # Loud, actionable: the host az identity cannot mint this token.
                # After scope normalization this means the host is not signed in
                # (or lacks consent) for the resource -- the relay cannot serve
                # an ADO/Azure REST bearer until a human signs in on the host.
                log.error(
                    "az account get-access-token: HOST NOT LOGGED IN for %s -- "
                    "the relay cannot mint an ADO/Azure REST bearer until the "
                    "host signs in. Run on the HOST:  az login --scope %s  "
                    "(#77). az said: %s",
                    target, scope_arg, err,
                )
            else:
                log.error(
                    "az account get-access-token failed (exit %d) for "
                    "target=%s: %s",
                    proc.returncode, target, err,
                )
            return None

        raw = stdout.decode(errors="replace")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            log.error("Invalid JSON from az CLI: %s", exc)
            return None

        token = data.get("accessToken", "")
        if not token:
            log.error("az CLI returned empty accessToken for target=%s", target)
            return None

        # Build response in key=value format (never log the token)
        host = target.rstrip("/").split("//", 1)[-1] if "//" in target else target
        parts = [
            "protocol=https",
            f"host={host}",
            f"token={token}",
        ]
        if "tenant" in data:
            parts.append(f"tenant={data['tenant']}")
        expires_on = data.get("expires_on") or data.get("expiresOn")
        if expires_on is not None:
            parts.append(f"expires_on={expires_on}")

        response_text = "\n".join(parts) + "\n\n"
        return data, response_text
