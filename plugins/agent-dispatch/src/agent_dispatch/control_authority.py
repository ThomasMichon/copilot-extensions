"""On-demand coordinator control authority.

Separates "control authority is *configured*" (a direct value or a fetch
command exists) from "the secret is *currently available*". The coordinator
validates features and advertises capabilities from :attr:`configured` and
resolves the secret only when a request or check actually needs it, so a
credential store that is briefly unavailable at startup never disables a
feature or crashes the server: it fails the affected requests as retryable
until the fetch succeeds, then recovers without a restart.
"""
from __future__ import annotations

from collections.abc import Callable
import logging
import os
import secrets
import threading
import time

log = logging.getLogger(__name__)

DEFAULT_INITIAL_BACKOFF = 5.0
DEFAULT_MAX_BACKOFF = 60.0

Fetch = Callable[[str], "tuple[str | None, str | None]"]


def _default_fetch(command: str) -> tuple[str | None, str | None]:
    from .config import run_token_command_detailed

    return run_token_command_detailed(command)


class ControlAuthority:
    """A control bearer resolved from a direct value or, lazily, a command.

    A successful fetch is cached; a failure never is. After a failure the
    command is not re-run until a bounded, doubling backoff elapses. Fetches
    never run on the caller's thread: they are single-flight daemon background
    fetches, and every caller without a cached value is told "unavailable"
    immediately, so no request ever waits on (or outlives its client's
    timeout because of) a credential fetch.
    Token material is never logged or included in ``repr``.
    """

    def __init__(
        self,
        value: str | None = None,
        *,
        command: str | None = None,
        fetch: Fetch | None = None,
        clock: Callable[[], float] = time.monotonic,
        initial_backoff: float = DEFAULT_INITIAL_BACKOFF,
        max_backoff: float = DEFAULT_MAX_BACKOFF,
        label: str = "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND",
    ) -> None:
        self._value = value or None
        self._command = None if self._value else (command or None)
        self._fetch = fetch or _default_fetch
        self._clock = clock
        self._initial_backoff = initial_backoff
        self._max_backoff = max_backoff
        self._label = label
        self._lock = threading.Lock()
        self._rejected: str | None = None
        self._backoff = 0.0
        self._retry_at: float | None = None
        self._failing = False
        self._fetcher: threading.Thread | None = None

    @classmethod
    def from_env(
        cls,
        direct_var: str = "AGENT_DISPATCH_CONTROL_TOKEN",
        command_var: str = "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND",
    ) -> ControlAuthority:
        """Describe the environment's control authority without fetching it."""
        return cls(
            os.environ.get(direct_var) or None,
            command=os.environ.get(command_var) or None,
            label=command_var,
        )

    def __repr__(self) -> str:
        source = "value" if self._value else "command" if self._command else "none"
        return f"ControlAuthority(source={source}, available={self.peek() is not None})"

    @property
    def configured(self) -> bool:
        """Whether a direct value or fetch command exists (never fetches)."""
        return self._value is not None or self._command is not None

    @property
    def direct_value(self) -> str | None:
        """The statically known value, if any (never fetches)."""
        return self._value

    def reject_value(self, forbidden: str | None) -> None:
        """Refuse a resolved value equal to ``forbidden`` (the data token)."""
        self._rejected = forbidden or None

    def peek(self) -> str | None:
        """The cached value without fetching."""
        value = self._value
        if value is not None and self._rejected is not None and secrets.compare_digest(
            value, self._rejected
        ):
            return None
        return value

    def current(self) -> str | None:
        """The cached value; never fetches on the calling thread.

        Safe on any request-serving path. When nothing is cached and an
        attempt is due (no fetch in flight, backoff elapsed), a single daemon
        background fetch is started so a later call can succeed; this call
        still returns ``None`` immediately, which callers surface as a
        retryable "temporarily unavailable".
        """
        cached = self.peek()
        if cached is not None or self._command is None:
            return cached
        if self._retry_at is not None and self._clock() < self._retry_at:
            return None
        if not self._lock.acquire(blocking=False):
            return None

        def _run() -> None:
            try:
                self._resolve_locked()
            finally:
                self._lock.release()

        try:
            thread = threading.Thread(
                target=_run, name="control-authority-fetch", daemon=True,
            )
            self._fetcher = thread
            thread.start()
        except BaseException:
            self._lock.release()
            raise
        return None

    def wait_for_fetch(self, timeout: float | None = None) -> bool:
        """Wait for an in-flight background fetch (tests and diagnostics only).

        Never call from a request-serving path. ``True`` when no fetch is
        still running afterwards.
        """
        thread = self._fetcher
        if thread is not None:
            thread.join(timeout)
            return not thread.is_alive()
        return True

    def _resolve_locked(self) -> str | None:
        command = self._command
        if command is None:
            return self.peek()
        cached = self.peek()
        if cached is not None:
            return cached
        if self._retry_at is not None and self._clock() < self._retry_at:
            return None
        value, reason = self._fetch(command)
        if value is not None and self._rejected is not None and secrets.compare_digest(
            value, self._rejected
        ):
            value, reason = None, "resolved value equals AGENT_DISPATCH_TOKEN"
            log.error(
                "%s resolved to the data bearer token; control authority must "
                "differ from AGENT_DISPATCH_TOKEN", self._label,
            )
        if value is None:
            self._backoff = (
                self._initial_backoff if self._backoff <= 0
                else min(self._backoff * 2, self._max_backoff)
            )
            self._retry_at = self._clock() + self._backoff
            if not self._failing:
                log.warning(
                    "control authority temporarily unavailable: %s %s; "
                    "control-authorized requests return 503 until it resolves "
                    "(next attempt in %.0fs)", self._label, reason, self._backoff,
                )
            self._failing = True
            return None
        if self._failing:
            log.info("control authority recovered: %s resolved", self._label)
        self._value = value
        self._failing = False
        self._backoff = 0.0
        self._retry_at = None
        return value


UNCONFIGURED = ControlAuthority()


def as_control_authority(
    value: str | ControlAuthority | None,
) -> ControlAuthority:
    """Normalize a raw token, ``None`` or an authority to an authority."""
    if isinstance(value, ControlAuthority):
        return value
    return ControlAuthority(value) if value else UNCONFIGURED


#: What coordinator route registrars accept: a raw token, ``None`` or an authority.
ControlTokenLike = str | ControlAuthority | None
