"""A crash-safe, cross-platform **single-instance lock** for the supervisor daemon.

The singleton supervisor must be *exactly one process per machine-and-environment*,
and -- critically -- a daemon that **crashes without cleaning up must not
permanently block its own restart**. A store lease (pin-not-failover) can't give
that: a random per-process holder that never releases would lock the scope
forever. An **OS advisory lock on a lock file** does exactly the right thing: the
kernel releases it automatically when the holding process dies, so a restart
reacquires cleanly, while a *live* second daemon is refused.

``SingleInstance.acquire`` takes a non-blocking exclusive lock (``fcntl.flock`` on
POSIX, ``msvcrt.locking`` on Windows). :func:`is_locked` is a cheap liveness probe
-- it tries the OS lock on an existing lock file and immediately unlocks, without
creating or writing anything, so ``supervise daemon-status`` / ``--ensure`` can ask
"is a daemon already holding this scope?" without disturbing a starting daemon.
"""

from __future__ import annotations

import os
import re
import sys
import time
from _thread import RLock
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

_STARTUP_LOCK_WAIT_SECONDS = 1.0
_STARTUP_LOCK_POLL_SECONDS = 0.02


def acquire_with_startup_wait(acquire: Callable[[], bool]) -> bool:
    """Retry a one-shot startup lock acquisition across momentary probes.

    A readiness probe may hold the OS lock for a moment; only a holder that
    persists for the whole startup window wins the election.
    """
    deadline = time.monotonic() + _STARTUP_LOCK_WAIT_SECONDS
    while not acquire():
        if time.monotonic() >= deadline:
            return False
        time.sleep(_STARTUP_LOCK_POLL_SECONDS)
    return True


class SingletonAdmissionError(RuntimeError):
    """The original process acquisition is no longer held."""


def lock_path_for(run_dir: Path, scope: str) -> Path:
    """The lock-file path for a supervisor ``scope`` under ``run_dir``."""
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", scope).strip("-") or "supervisor"
    return Path(run_dir) / f"{slug}.lock"


class SingleInstance:
    """A non-blocking exclusive lock over a lock file (OS-released on crash)."""

    def __init__(self, lock_path: str | Path):
        self.lock_path = Path(lock_path)
        self._fd: int | None = None
        self._holder_pid: int | None = None
        self._acquisition: str | None = None
        # Guards release() itself (not acquire()): a holder may legitimately
        # be released from two threads racing the same handoff (e.g. serve()'s
        # readiness poller vs. its own bounded-join fallback) -- without this,
        # both could observe the same fd and the second os.close() could close
        # a descriptor already reused elsewhere (review follow-up on
        # ThomasMichon/copilot-extensions#3066).
        self._release_lock = RLock()
        self._mutex_pid = os.getpid()

    def _process_mutex(self) -> RLock:
        pid = os.getpid()
        if self._mutex_pid != pid:
            # Only the fork caller survives; another thread may own the inherited mutex.
            self._release_lock = RLock()
            self._mutex_pid = pid
        return self._release_lock

    @property
    def acquisition(self) -> str | None:
        """An opaque incarnation of this process's actual lock acquisition."""
        with self._process_mutex():
            return self._acquisition if self._fd is not None and self._holder_pid == os.getpid() else None

    @contextmanager
    def _guard_mutex(self, deadline: float | None) -> Iterator[None]:
        mutex = self._process_mutex()
        acquired = mutex.acquire() if deadline is None else mutex.acquire(
            timeout=max(0.0, deadline - time.monotonic()),
        )
        if not acquired:
            raise SingletonAdmissionError("supervisor singleton acquisition mutex deadline exhausted")
        try:
            if deadline is not None and time.monotonic() >= deadline:
                raise SingletonAdmissionError("supervisor singleton acquisition deadline exhausted")
            yield
        finally:
            mutex.release()

    @contextmanager
    def guard_acquisition(self, acquisition: str, *, deadline: float | None = None) -> Iterator[None]:
        """Keep release serialized with a bounded, locally admitted operation."""
        with self._guard_mutex(deadline):
            if not acquisition or self.acquisition != acquisition:
                raise SingletonAdmissionError("supervisor singleton acquisition is not current")
            yield
            if self.acquisition != acquisition:
                raise SingletonAdmissionError("supervisor singleton acquisition changed during operation")

    @contextmanager
    def guard_current_acquisition(self, *, deadline: float) -> Iterator[str]:
        """Obtain the actual incarnation only after a deadline-bound mutex wait."""
        with self._guard_mutex(deadline):
            acquisition = self.acquisition
            if acquisition is None:
                raise SingletonAdmissionError("supervisor singleton acquisition is not current")
            yield acquisition
            if self.acquisition != acquisition:
                raise SingletonAdmissionError("supervisor singleton acquisition changed during operation")

    @property
    def _owner_path(self) -> Path:
        """An unlocked side-car recording the current holder's pid.

        Windows' ``msvcrt.locking`` is *mandatory*, not merely advisory: it
        blocks even a read of the locked byte range from another handle, so a
        non-holder can't read the pid this class writes into ``lock_path``
        itself while the lock is held. This side-car is a plain, never-locked
        file another process can always read (see :func:`read_holder_pid`).
        """
        return self.lock_path.with_suffix(self.lock_path.suffix + ".owner")

    def acquire(self) -> bool:
        """Try to take the lock. Returns ``True`` if acquired, ``False`` if another
        live process already holds it. Idempotent for the holding instance."""
        with self._process_mutex():
            return self._acquire()

    def _acquire(self) -> bool:
        if self._fd is not None and self._holder_pid == os.getpid():
            return True
        if self._fd is not None:
            # A fork inherits the descriptor, not its parent's admission.
            os.close(self._fd)
            self._fd = None
            self._acquisition = None
            self._holder_pid = None
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            _lock(fd)
        except OSError:
            os.close(fd)
            return False
        self._fd = fd
        self._holder_pid = os.getpid()
        self._acquisition = uuid4().hex
        try:
            os.ftruncate(fd, 0)
            os.write(fd, str(os.getpid()).encode("ascii"))
            os.fsync(fd)
        except OSError:
            pass
        try:
            self._owner_path.write_text(str(os.getpid()), encoding="ascii")
        except OSError:
            pass
        return True

    def release(self) -> None:
        """Release the lock (best-effort, thread-safe/one-shot). The OS would
        release it on process exit anyway; this makes a clean shutdown
        immediate."""
        with self._process_mutex():
            fd = self._fd
            if fd is None:
                return
            self._fd = None
            holder_pid = self._holder_pid
            self._holder_pid = None
            self._acquisition = None
            if holder_pid != os.getpid():
                os.close(fd)
                return
            # Remove the side-car *before* unlocking: unlocking is the moment
            # another process can acquire and write its own pid into it, so
            # removing it after would delete that new holder's record instead
            # of this (now-stale) one (review follow-up on
            # ThomasMichon/copilot-extensions#3066).
            try:
                self._owner_path.unlink()
            except OSError:
                pass
            try:
                _unlock(fd)
            except OSError:
                pass
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *exc: object) -> None:
        self.release()


def is_locked(lock_path: str | Path) -> bool:
    """Whether a live process currently holds the lock at ``lock_path``.

    A non-creating, non-mutating probe: it opens an existing lock file only,
    tries the OS lock and immediately unlocks on success. It never creates the
    lock file, never writes its pid or the ``.owner`` side-car, so a stale lock
    file left by a dead holder (e.g. after a reboot) stays byte-identical and a
    concurrently starting daemon only ever races a momentary OS lock. A missing
    file means unlocked.
    """
    try:
        fd = os.open(str(lock_path), os.O_RDWR)
    except FileNotFoundError:
        return False
    try:
        try:
            _lock(fd)
        except OSError:
            return True
        try:
            _unlock(fd)
        except OSError:
            pass
        return False
    finally:
        os.close(fd)


def read_holder_pid(lock_path: str | Path) -> int | None:
    """Best-effort: the pid the current lock holder recorded on ``acquire()``.

    A genuinely stuck-but-alive lock holder (e.g. a coordinator wedged before
    it ever answers ``/health``) cannot be recovered by this lock itself --
    the OS only releases an advisory lock when its holding process actually
    dies, so a live-but-hung holder legitimately keeps blocking every later
    ``serve``/``deploy`` attempt (including ``--force``, which still must
    acquire this same lock) until something terminates it. This does not
    perform that termination -- it's out of scope for a lock primitive, and
    the same class of problem this repo's watchdog/supervisor tooling already
    handles externally -- but surfacing the recorded pid in a refusal message
    gives an operator or that external tooling the concrete, actionable next
    step instead of a dead end (review follow-up on
    ThomasMichon/copilot-extensions#3066).

    Reads the unlocked ``.owner`` side-car, not ``lock_path`` itself: Windows'
    mandatory byte-range locking would otherwise block this read entirely
    while another process holds the lock -- exactly the case this needs to
    handle.
    """
    owner_path = Path(lock_path).with_suffix(Path(lock_path).suffix + ".owner")
    try:
        raw = owner_path.read_text(encoding="ascii").strip()
        return int(raw) if raw else None
    except (OSError, ValueError):
        return None


if sys.platform == "win32":  # pragma: no cover -- exercised on Windows only
    import msvcrt

    def _lock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)
