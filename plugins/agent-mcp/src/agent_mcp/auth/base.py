"""Auth injector protocol and base classes.

An :class:`AuthInjector` knows how to apply credentials to an outgoing request,
in whichever way the transport needs them:

* HTTP transport calls :meth:`headers` and merges the result into request headers.
* stdio transport calls :meth:`child_env` and merges the result into the wrapped
  child process environment.

On an upstream auth failure (e.g. HTTP 401) the bridge calls :meth:`invalidate`
and retries once, so cached tokens can be refreshed.
"""

from __future__ import annotations

import abc
import asyncio
import time
from typing import Any

from ..config import AuthSpec
from . import token_cache
from credential_relay.http_auth import format_token_header

#: How long a failed acquisition is remembered before the credential source is
#: tried again. The HTTP transport is single-flight, so without this every
#: queued request would re-run a failing (possibly 30s-timeout) source in turn.
NEGATIVE_CACHE_SECONDS = 30.0


class CredentialUnavailableError(RuntimeError):
    """A configured credential source produced no credential.

    Raised instead of letting a request go upstream unauthenticated, where the
    real cause (a timed-out or failing credential command) would surface only
    as an opaque ``401``.
    """

    def __init__(self, message: str, *, error: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        #: The locally tagged JSON-RPC ``error`` object, when the failure was
        #: reported as a transport response rather than raised directly.
        self.error = error

    def rpc_error(self) -> dict[str, Any]:
        """The tagged JSON-RPC ``error`` object to answer a client with."""
        if self.error is not None:
            return dict(self.error)
        return {"code": -32603, "message": str(self),
                "data": dict(CREDENTIAL_UNAVAILABLE_DATA)}


#: ``error.data`` stamped on the JSON-RPC error a transport synthesizes locally
#: for a :class:`CredentialUnavailableError`, so a client can tell it apart from
#: an upstream reply and surface the cause instead of treating it as "no data".
CREDENTIAL_UNAVAILABLE_DATA: dict[str, str] = {"agentMcp": "credential-unavailable"}


def is_credential_unavailable(error: object) -> bool:
    """Whether a JSON-RPC ``error`` object is a local credential failure."""
    if not isinstance(error, dict):
        return False
    data = error.get("data")
    marker = CREDENTIAL_UNAVAILABLE_DATA["agentMcp"]
    return isinstance(data, dict) and data.get("agentMcp") == marker


def describe_acquisition_error(exc: BaseException) -> str:
    """A short, non-secret reason for a credential source that raised.

    Keeps only the exception type and, for an ``OSError``, its ``strerror``:
    the message or arguments can carry a secret-bearing command line or path.
    """
    detail = exc.strerror if isinstance(exc, OSError) else None
    name = type(exc).__name__
    return f"credential source raised {name}: {detail}" if detail else (
        f"credential source raised {name}")


class AuthInjector:
    """Applies credentials to outgoing requests for one bridge.

    Plain base with no-op defaults; subclasses override only what they need.
    """

    name: str = "auth"
    #: Short, non-secret reason the most recent acquisition produced nothing
    #: (e.g. ``"auth command timed out (30s): vault"``); None when unknown.
    last_failure: str | None = None

    async def headers(self) -> dict[str, str]:
        """Headers to add to an HTTP upstream request (empty if none)."""
        return {}

    async def child_env(self) -> dict[str, str]:
        """Environment overrides for a stdio child process (empty if none)."""
        return {}

    async def acquire_secret(self) -> str | None:
        """The raw resolved secret string (no header/env formatting), or None.

        Used to interpolate a secret into a non-credential position -- e.g. a
        ``${name}`` placeholder inside ``server.url`` (see
        :mod:`agent_mcp.auth.url_secrets`). The default has no secret; token
        injectors return their acquired token.
        """
        return None

    async def invalidate(self) -> None:
        """Drop any cached credential so the next call re-acquires."""
        return None

    async def prime(self) -> None:
        """Acquire and cache the credential ahead of a deadline-bounded request.

        Lets a caller run credential acquisition under the injector's own
        timeouts (and failure tracking) instead of inside an upstream request
        deadline of the same length, which would cancel a slow source before
        it could time out and record why. No-op when nothing is cacheable.
        """
        return None

    def needs_priming(self) -> bool:
        """Whether :meth:`prime` would do any work right now.

        Lets a transport skip its single-flight priming lock for a warm (or
        negatively cached) credential, so a request queued behind another never
        waits for that lock outside its own deadline. False by default.
        """
        return False


class NoneInjector(AuthInjector):
    """Passthrough -- inject nothing."""

    name = "none"


class CompositeInjector(AuthInjector):
    """Merge several injectors -- e.g. inject two secrets into two env vars.

    :meth:`headers` and :meth:`child_env` union the results of each wrapped
    injector in order, so later entries win on a key collision. :meth:`invalidate`
    fans out to every wrapped injector (so a 401 retry refreshes them all).
    """

    name = "composite"

    def __init__(self, injectors: list[AuthInjector]) -> None:
        self.injectors = injectors

    async def headers(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for inj in self.injectors:
            out.update(await inj.headers())
        return out

    async def child_env(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for inj in self.injectors:
            out.update(await inj.child_env())
        return out

    async def invalidate(self) -> None:
        for inj in self.injectors:
            await inj.invalidate()

    async def prime(self) -> None:
        for inj in self.injectors:
            await inj.prime()

    def needs_priming(self) -> bool:
        return any(inj.needs_priming() for inj in self.injectors)


class TokenInjector(AuthInjector, abc.ABC):
    """Base for single-bearer-token injectors.

    Subclasses implement :meth:`_acquire` to fetch a token string. Header
    placement (name + value template) and the stdio target env var come from the
    :class:`AuthSpec`. Tokens are cached until :meth:`invalidate`; a failed
    acquisition is remembered for :data:`NEGATIVE_CACHE_SECONDS` (unless caching
    is disabled) with its reason in :attr:`last_failure`.
    """

    def __init__(self, spec: AuthSpec) -> None:
        self.spec = spec
        self._cached: str | None = None
        self._failed_at: float | None = None

    @abc.abstractmethod
    async def _acquire(self) -> str | None:
        """Fetch a fresh token (or None on failure)."""

    async def _acquire_tracked(self) -> str | None:
        """:meth:`_acquire`, recording whether (and why) it produced nothing."""
        self.last_failure = None
        try:
            token = await self._acquire()
        except asyncio.CancelledError:
            # A cancelled acquisition (e.g. an enclosing request deadline) also
            # produced nothing: remember it so the next request uses the
            # negative cache instead of immediately re-running the source.
            self._failed_at = time.monotonic()
            if self.last_failure is None:
                self.last_failure = "credential acquisition was cancelled before completing"
            raise
        except Exception as exc:
            # E.g. a credential command that is not executable. Remember it like
            # any other failure, so queued requests and warm-pool admission
            # retries observe the cooldown instead of re-running the source;
            # still raise, so callers keep their own handling (the CLI
            # transport falls back to its ambient environment).
            self._failed_at = time.monotonic()
            if self.last_failure is None:
                self.last_failure = describe_acquisition_error(exc)
            raise
        if token:
            self._failed_at = None
            self.last_failure = None
        else:
            self._failed_at = time.monotonic()
            if self.last_failure is None:
                kind = getattr(self.spec, "kind", None) or self.name
                self.last_failure = f"'{kind}' credential source returned no token"
        return token

    async def _get(self) -> str | None:
        # A TokenInjector used only for raw-secret acquisition may carry no spec.
        cache = getattr(self.spec, "cache", None)
        scope = cache.scope if cache is not None else "memory"
        if scope == "none":
            return await self._acquire_tracked()  # caching disabled entirely
        if self._cached is not None:
            return self._cached
        shared = cache if cache is not None and scope == "shared" else None
        if shared is not None:
            key = self._shared_cache_key(shared.key)
            hit = token_cache.read(key, skew=shared.skew)
            if hit:
                self._cached = hit
                return hit
        if self._cooling_down():
            return None  # recent failure: don't re-run a failing source per request
        self._cached = (await self._acquire_tracked()) or None
        if self._cached and shared is not None:
            token_cache.write(self._shared_cache_key(shared.key), self._cached, ttl=shared.ttl)
        return self._cached

    def _cooling_down(self) -> bool:
        """Whether a recent failed acquisition is still negatively cached."""
        return (self._failed_at is not None
                and time.monotonic() - self._failed_at < NEGATIVE_CACHE_SECONDS)

    def _shared_cache_key(self, explicit_key: str | None) -> str:
        return explicit_key or self._cache_key()

    def _cache_key(self) -> str:
        s = self.spec
        return token_cache.default_key(
            kind=s.normalized_kind, command=s.command, resource=s.resource,
            scope=s.scope, tenant=s.tenant, header=s.header,
        )

    async def acquire_secret(self) -> str | None:
        """The raw acquired token (for URL/secret interpolation, not injection)."""
        return await self._get()

    def needs_priming(self) -> bool:
        cache = getattr(self.spec, "cache", None)
        if cache is not None and cache.scope == "none":
            return False  # uncached: priming would only run the source twice
        # Already primed (or a recent failure is cached): the send-time
        # ``headers()``/``child_env()`` path serves it, including any subclass
        # checks, so priming would only repeat that work.
        return self._cached is None and not self._cooling_down()

    async def prime(self) -> None:
        if self.needs_priming():
            await self._get()

    async def invalidate(self) -> None:
        self._cached = None
        self._failed_at = None
        cache = getattr(self.spec, "cache", None)
        if cache and cache.scope == "shared":
            token_cache.invalidate(self._shared_cache_key(cache.key))

    async def headers(self) -> dict[str, str]:
        token = await self._get()
        if not token:
            return {}
        return format_token_header(self.spec.header, self.spec.format, token)

    async def child_env(self) -> dict[str, str]:
        token = await self._get()
        if not token or not self.spec.target_env:
            return {}
        return {self.spec.target_env: token}
