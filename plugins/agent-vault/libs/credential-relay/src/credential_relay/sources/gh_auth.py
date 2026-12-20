"""GitHub CLI auth token source.

Returns ``gh auth token`` output for GitHub hosts. Handles the
``get-github-token`` relay action, returning the token in
git-credential-protocol key=value format for uniform framing.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import subprocess
import sys
import time

log = logging.getLogger("agent-codespaces.relay.gh-auth")

_SUBPROCESS_FLAGS: int = getattr(subprocess, "CREATE_NO_WINDOW") if sys.platform == "win32" else 0
_DEFAULT_GITHUB_HOSTS = frozenset({"github.com"})
DEFAULT_GH_CACHE_TTL_SECONDS = 240.0


def _normalize_host(host: str | None) -> str:
    return (host or "github.com").strip().lower()


class GhAuthSource:
    """Resolves GitHub auth tokens via ``gh auth token``.

    Supports the ``get-github-token`` action for allowed GitHub hosts. Returns
    the token in key=value format::

        protocol=https
        host=github.com
        token=gho_xxxxx

    """

    def __init__(
        self,
        *,
        account: str | None = None,
        github_hosts: list[str] | tuple[str, ...] | None = None,
        cache_ttl_seconds: float = DEFAULT_GH_CACHE_TTL_SECONDS,
    ) -> None:
        if (
            isinstance(cache_ttl_seconds, bool)
            or not isinstance(cache_ttl_seconds, (int, float))
            or not math.isfinite(float(cache_ttl_seconds))
            or float(cache_ttl_seconds) < 0.0
        ):
            raise ValueError("cache_ttl_seconds must be a finite non-negative number")
        self._account = (account or "").strip() or None
        self._github_hosts = frozenset(
            _normalize_host(host) for host in (github_hosts or _DEFAULT_GITHUB_HOSTS)
        )
        self._cache_ttl_seconds = float(cache_ttl_seconds)
        # {host: (response_text, monotonic_expiry)}
        self._cache: dict[str, tuple[str, float]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    @property
    def name(self) -> str:
        return "gh-auth"

    def supports(self, action: str, fields: dict[str, str]) -> bool:
        """Supports GitHub token requests only."""
        return (
            action == "get-github-token"
            and _normalize_host(fields.get("host")) in self._github_hosts
        )

    async def resolve(
        self, action: str, fields: dict[str, str], *, timeout: float = 10.0,
    ) -> str | None:
        """Resolve a GitHub token via ``gh auth token`` with bounded TTL caching."""
        if not self.supports(action, fields):
            return None
        host = _normalize_host(fields.get("host"))
        # Only cache when host/account is explicitly pinned so ambient GH_HOST
        # or default CLI selection cannot alias with an explicit github.com entry.
        pin_host = bool(self._account or fields.get("host"))
        cacheable = self._cache_ttl_seconds > 0.0 and pin_host
        if cacheable:
            cached = self._cache.get(host)
            if cached is not None:
                response_text, expiry = cached
                if time.monotonic() < expiry:
                    log.info(
                        "Cache hit for gh-auth host=%s (expires in %ds)",
                        host,
                        max(0, int(expiry - time.monotonic())),
                    )
                    return response_text
                self._cache.pop(host, None)

        deadline = time.monotonic() + timeout
        lock_key = host if pin_host else "__ambient__"
        lock = self._locks.setdefault(lock_key, asyncio.Lock())
        remaining_lock = deadline - time.monotonic()
        if remaining_lock <= 0.0:
            log.error("gh auth token timed out before lock acquisition (%.0fs)", timeout)
            return None
        try:
            await asyncio.wait_for(lock.acquire(), timeout=remaining_lock)
        except (TimeoutError, asyncio.TimeoutError):
            log.error("gh auth token timed out waiting for single-flight lock (%.0fs)", timeout)
            return None
        try:
            if cacheable:
                cached = self._cache.get(host)
                if cached is not None:
                    response_text, expiry = cached
                    if time.monotonic() < expiry:
                        return response_text
                    self._cache.pop(host, None)

            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                log.error("gh auth token timed out (%.0fs)", timeout)
                return None

            argv = ["gh", "auth", "token"]
            # Pin the host only when the request names one or an account is bound;
            # an unbound hostless request keeps gh's own GH_HOST/default behavior.
            if pin_host:
                argv += ["--hostname", host]
            if self._account:
                argv += ["--user", self._account]
            proc = None
            try:
                proc = await asyncio.wait_for(
                    asyncio.create_subprocess_exec(
                        *argv,
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        creationflags=_SUBPROCESS_FLAGS,
                        env=(
                            {key: value for key, value in os.environ.items()
                             if key.upper() not in {
                                 "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN",
                                 "GITHUB_ENTERPRISE_TOKEN", "GH_HOST",
                             }}
                            if self._account else None
                        ),
                    ),
                    timeout=remaining,
                )
                comm_remaining = deadline - time.monotonic()
                if comm_remaining <= 0.0:
                    raise asyncio.TimeoutError
                stdout, stderr = await asyncio.wait_for(
                    proc.communicate(), timeout=comm_remaining,
                )
            except (TimeoutError, asyncio.TimeoutError):
                if proc is not None and proc.returncode is None:
                    proc.kill()
                    await proc.communicate()
                log.error("gh auth token timed out (%.0fs)", timeout)
                return None
            except FileNotFoundError:
                log.error("gh CLI not found on PATH")
                return None
            except asyncio.CancelledError:
                if proc is not None and proc.returncode is None:
                    proc.kill()
                    await proc.communicate()
                raise

            if proc.returncode != 0:
                log.error("gh auth token failed (exit %d)", proc.returncode)
                return None

            token = stdout.decode(errors="replace").strip()
            if not token:
                log.error("gh auth token returned empty output")
                return None

            username = f"username={self._account}\n" if self._account else ""
            response_text = f"protocol=https\nhost={host}\n{username}token={token}\n\n"
            if cacheable:
                self._cache[host] = (response_text, time.monotonic() + self._cache_ttl_seconds)
                log.info(
                    "Cached gh-auth token for host=%s (ttl=%ds)",
                    host,
                    int(self._cache_ttl_seconds),
                )
            return response_text
        finally:
            lock.release()
