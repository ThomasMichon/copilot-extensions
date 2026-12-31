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
import subprocess
import threading
import time

log = logging.getLogger(__name__)

DEFAULT_INITIAL_BACKOFF = 5.0
DEFAULT_MAX_BACKOFF = 60.0

DEFAULT_CLOSE_TIMEOUT = 2.0
#: Extra time close() waits for cleanup another path owns: its identity
#: re-check (a ``ps`` probe can take seconds) plus terminate/kill escalation.
SETTLE_WAIT_MARGIN = 15.0
FETCH_TIMEOUT = 30.0
MAX_FETCH_OUTPUT = 64 * 1024

Fetch = Callable[[str], "tuple[str | None, str | None]"]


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
        self._fetch = fetch or self._owned_fetch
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
        self._child_lock = threading.Lock()
        self._child: subprocess.Popen[str] | None = None
        self._child_token: str | None = None
        self._owner: str | None = None
        self._settled: threading.Event | None = None
        self._closed = False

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
        if cached is not None or self._command is None or self._closed:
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

    def close(self, timeout: float = DEFAULT_CLOSE_TIMEOUT) -> None:
        """Stop fetching and settle an in-flight fetch (application shutdown).

        No new fetch starts afterwards. A running fetch child is terminated
        (then killed) with its whole process tree and reaped before this
        returns -- by this call, or, when the fetch thread already owns its
        timeout cleanup, by waiting (bounded) for that cleanup to finish -- so
        a shutdown or cutover never leaves a credential command running
        unowned. A cached value stays readable.
        """
        if self._command is None:
            return
        with self._child_lock:
            self._closed = True
            child, token, settled = self._child, self._child_token, self._settled
            claimed = child is not None and self._owner is None
            if claimed:
                self._owner = "close"
        if child is not None and settled is not None:
            if claimed:
                self._settle_owned(child, token, timeout)
            else:
                # Another path already owns this child's cleanup; never signal
                # it twice, but do not return before that cleanup finishes.
                settled.wait(timeout + SETTLE_WAIT_MARGIN)
        self.wait_for_fetch(timeout)

    def _owned_fetch(self, command: str) -> tuple[str | None, str | None]:
        """Run the fetch command in an owned, tree-killable process scope.

        The command starts in its own session/process group (POSIX) or a
        windowless tree (Windows) and its pipes are drained by bounded reader
        threads, so neither a hung command nor a descendant that inherited its
        stdout can hold this fetch past :data:`FETCH_TIMEOUT`: on timeout or
        :meth:`close` the whole tree is settled, never just the wrapper.

        Custody: the child is registered from spawn until it is reaped and its
        tree settled. Exactly one path -- this thread or :meth:`close`, first
        to claim -- signals it; the registration (and ``settled``) is released
        only after that cleanup completes.
        """
        import shlex

        from .config import token_from_output
        from .procutil import _process_tree_kwargs, _read_bounded

        try:
            argv = shlex.split(command)
        except ValueError:
            return None, "unparseable command"
        if not argv:
            return None, "empty command"
        # Spawn and register under the lock close() takes, so no spawned child
        # is ever invisible to shutdown -- not even during its identity probe.
        with self._child_lock:
            if self._closed:
                return None, "closed"
            try:
                child = subprocess.Popen(  # noqa: S603 -- fixed argv (shlex.split), no shell
                    argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True, **_process_tree_kwargs(),
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return None, f"could not run ({type(exc).__name__})"
            self._child, self._child_token = child, None
            self._owner, self._settled = None, threading.Event()
        completed = False
        try:
            token = _birth_token(child)
            if not self._attach_token(child, token):
                return None, "closed"
            captured = _read_bounded(child, FETCH_TIMEOUT, MAX_FETCH_OUTPUT)
            if isinstance(captured, tuple):
                completed = True  # exited, reaped, and its pipes reached EOF
                return token_from_output(child.returncode, captured[0])
            return None, "timed out" if captured is None else "produced too much output"
        finally:
            # Unless close() already claimed it: a completed child is released;
            # on timeout, overflow or any error its whole tree (including a
            # descendant still holding its pipes) is settled before release.
            if self._claim(child):
                if completed:
                    self._release(child)
                else:
                    self._settle_owned(child, self._child_token, DEFAULT_CLOSE_TIMEOUT)

    def _claim(self, child: subprocess.Popen[str]) -> bool:
        """Take cleanup ownership of ``child``; ``False`` if another path has it."""
        with self._child_lock:
            if self._child is not child or self._owner is not None:
                return False
            self._owner = "fetch"
            return True

    def _settle_owned(
        self, child: subprocess.Popen[str], token: str | None, grace: float,
    ) -> None:
        """Settle a claimed child's tree, then release its registration."""
        try:
            # ``token`` fences signals against PID reuse. A child claimed during
            # its identity probe has none yet, but is our own never-waited Popen,
            # so its PID/PGID cannot have been reused.
            _settle_tree(child, token, grace)
        finally:
            self._release(child)

    def _release(self, child: subprocess.Popen[str]) -> None:
        with self._child_lock:
            if self._child is not child:
                return
            settled = self._settled
            self._child, self._child_token = None, None
            self._owner, self._settled = None, None
        if settled is not None:
            settled.set()

    def _attach_token(self, child: subprocess.Popen[str], token: str | None) -> bool:
        """Record ``child``'s identity; ``False`` once :meth:`close` claimed it."""
        with self._child_lock:
            if self._child is not child or self._owner is not None:
                return False
            self._child_token = token
            return True

    def _resolve_locked(self) -> str | None:
        command = self._command
        if command is None or self._closed:
            return self.peek()
        cached = self.peek()
        if cached is not None:
            return cached
        if self._retry_at is not None and self._clock() < self._retry_at:
            return None
        value, reason = self._fetch(command)
        if self._closed:
            return None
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


def _birth_token(child: subprocess.Popen[str]) -> str | None:
    """The child's start identity, captured right after spawn (best effort)."""
    from .companion import process_start_token

    try:
        return process_start_token(child.pid)
    except Exception:
        # An indeterminate probe must never strand the just-spawned child
        # without an owner; cleanup then proceeds unfenced (procutil's rule).
        return None


def _settle_tree(child: subprocess.Popen[str], token: str | None, grace: float) -> None:
    """Terminate (then kill) the fetch child and every descendant, and reap it.

    ``token`` fences every signal against a reused PID: a different current
    start identity means the original child is gone and nothing is signaled.
    """
    from .procutil import terminate_process_tree

    terminate_process_tree(child, grace=grace, expected_start_token=token)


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
