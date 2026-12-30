"""Cross-process advisory locks that serialize SSH access to a target.

``agent-codespaces ssh`` runs as a separate OS process per invocation, and the
agent-bridge daemon spawns one for every CodeSpace dispatch. Because all access
to a given CodeSpace funnels through a single credential-relay reverse-forward
(one relay port per host), two concurrent invocations against the **same**
target collide on that port and tear each other's SSH connection down -- a live
dispatch can be collapsed by an ad-hoc diagnostic ``ssh --remote-cmd`` to the
same CodeSpace.

A per-target cross-process lock makes that race deterministic: the first
invocation holds the lock for the lifetime of its SSH operation, and any later
invocation either

* **fails fast** with an actionable :class:`TargetBusyError` naming the
  in-flight holder (pid / op / age), or
* **takes over** when ``force=True`` -- terminating the prior holder and
  reclaiming the lock.

The lock is a small JSON file under ``~/.ssh-manager/locks/<target>.lock`` whose
contents identify the holder. A holder whose pid is no longer alive is treated
as **stale** and reclaimed automatically, so a crashed process never wedges a
target permanently.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import atexit
import json
import logging
import math
import os
import secrets
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("ssh-manager")
_PENDING_LOCK = threading.Lock()
_ACQUIRE_SEQ = 0
_ACTIVE_GENERATIONS: dict[Path, int] = {}
_DRAIN_BACKOFF_BASE = 0.25
_DRAIN_BACKOFF_MAX = 30.0
_DRAIN_INLINE_BUDGET = 0.05


@dataclass
class _PendingRelease:
    lock: TargetLock
    generation: int
    owned_stat: os.stat_result | None = None
    failures: int = 0
    next_attempt_at: float = 0.0


_PENDING_RELEASES: dict[Path, _PendingRelease] = {}

# Windows GetExitCodeProcess sentinel for a process that is still running.
_STILL_ACTIVE = 259

# Shared-daemon lock operations that --force must never terminate.
PROTECTED_LOCK_OPS: frozenset[str] = frozenset({"session-host"})

# Single-operation CLI lock operations that --force is allowed to evict.
EVICTABLE_LOCK_OPS: frozenset[str] = frozenset({
    "ssh",
    "stdio",
    "remote-cmd",
    "interactive",
    "exec",
    "copilot",
    "codespace-lifecycle",
    "session-sync",
    "codespace-capture",
})


def locks_dir() -> Path:
    """Directory holding per-target lock files."""
    return Path.home() / ".ssh-manager" / "locks"


def _sanitize(target: str) -> str:
    """Map an arbitrary target name to a filesystem-safe lock key."""
    safe = "".join(c if (c.isalnum() or c in "-_.") else "-" for c in target)
    return safe[:80] or "target"


def pid_alive(pid: int) -> bool:
    """Return True if a local process with ``pid`` currently exists.

    Cross-platform and side-effect free. On Windows, ``os.kill(pid, 0)`` would
    *terminate* the process (Windows maps any signal to TerminateProcess), so we
    query the process handle via the Win32 API instead.
    """
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        # PROCESS_QUERY_LIMITED_INFORMATION -- minimal rights, works across
        # integrity levels for processes we own.
        access = 0x1000
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(access, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            if not ok:
                return True  # exists but couldn't read state -- assume alive
            return exit_code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    except OSError:
        return False
    return True


def process_identity(pid: int) -> str | None:
    """Return a stable birth-identity token for ``pid`` while it remains live."""
    if pid <= 0 or not pid_alive(pid):
        return None
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        access = 0x1000
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        kernel32.GetProcessTimes.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(access, False, pid)
        if not handle:
            return None
        try:
            creation = wintypes.FILETIME()
            exit_ = wintypes.FILETIME()
            kernel = wintypes.FILETIME()
            user = wintypes.FILETIME()
            ok = kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_),
                ctypes.byref(kernel),
                ctypes.byref(user),
            )
            if not ok:
                return None
            ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
            return f"windows-filetime:{ticks}"
        finally:
            kernel32.CloseHandle(handle)
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        tail = raw.rsplit(")", 1)[1].split()
        if tail and tail[0] == "Z":
            return None
        return f"proc-start:{boot_id}:{tail[19]}"
    except (IndexError, OSError, UnicodeError):
        pass
    try:
        result = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError:
        return None
    started = result.stdout.strip()
    return f"ps-start:{started}" if result.returncode == 0 and started else None


def _terminate(pid: int, *, grace: float = 3.0) -> None:
    """Best-effort terminate a local process tree and wait briefly for exit."""
    if pid <= 0 or not pid_alive(pid):
        return
    if sys.platform == "win32":
        try:
            subprocess.run(  # noqa: S603, S607
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except OSError:
            import ctypes

            PROCESS_TERMINATE = 0x0001
            handle = ctypes.windll.kernel32.OpenProcess(
                PROCESS_TERMINATE, False, pid
            )
            if handle:
                try:
                    ctypes.windll.kernel32.TerminateProcess(handle, 1)
                finally:
                    ctypes.windll.kernel32.CloseHandle(handle)
    else:
        import signal

        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return
        time.sleep(0.1)
    # Hard kill if still alive after the grace period.
    if pid_alive(pid) and sys.platform != "win32":
        import signal

        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


@dataclass
class LockHolder:
    """Identity of the process currently holding a target lock."""

    pid: int
    op: str
    target: str
    started_at: float
    host: str = ""
    protected: bool = False
    ambiguous: bool = False

    @property
    def age_seconds(self) -> float:
        return max(0.0, time.time() - self.started_at)

    def to_json_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "pid": self.pid, "op": self.op, "target": self.target,
            "started_at": self.started_at, "host": self.host,
        }
        if self.protected:
            payload["protected"] = True
        return payload

    @classmethod
    def from_json(cls, raw: str) -> LockHolder | None:
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        raw_pid = data.get("pid")
        pid: int | None = None
        if type(raw_pid) is int:
            pid = raw_pid
        elif isinstance(raw_pid, float) and math.isfinite(raw_pid) and raw_pid.is_integer():
            pid = int(raw_pid)
        elif isinstance(raw_pid, str):
            try:
                pid = int(raw_pid)
            except ValueError:
                pid = None
        if pid is None or pid <= 0:
            pid = -1
        raw_op = data.get("op")
        op = raw_op.strip() if isinstance(raw_op, str) else ""
        target = data["target"] if isinstance(data.get("target"), str) else ""
        host = data["host"] if isinstance(data.get("host"), str) else ""
        raw_started = data.get("started_at")
        started_at = (
            float(raw_started)
            if isinstance(raw_started, (int, float))
            and not isinstance(raw_started, bool)
            and math.isfinite(float(raw_started))
            else 0.0
        )
        protected = False
        ambiguous = pid <= 0
        if "protected" in data:
            if type(data["protected"]) is bool:
                protected = data["protected"]
            else:
                ambiguous = True
        return cls(pid, op, target, started_at, host, protected, ambiguous)


def eviction_refusal_reason(holder: LockHolder) -> str | None:
    """Return why ``--force`` must refuse eviction, or None if evictable."""
    if holder.protected or holder.op in PROTECTED_LOCK_OPS:
        return "protected"
    if holder.ambiguous or holder.op not in EVICTABLE_LOCK_OPS:
        return "ambiguous"
    return None


class TargetBusyError(RuntimeError):
    """Raised when a target lock is held by another live process."""

    def __init__(
        self, target: str, holder: LockHolder, *, force_refused: bool = False,
    ) -> None:
        self.target = target
        self.holder = holder
        self.force_refused = force_refused
        self.refusal_reason = eviction_refusal_reason(holder)
        op = holder.op or "unknown"
        if force_refused and self.refusal_reason in ("protected", "ambiguous"):
            kind = "protected shared" if self.refusal_reason == "protected" else "ambiguous"
            detail = (
                f"Refusing --force eviction on SSH target '{target}': "
                f"held by {kind} holder pid {holder.pid} (op={op}, age={holder.age_seconds:.0f}s)"
            )
        else:
            detail = (
                f"SSH target '{target}' is busy: held by pid {holder.pid} "
                f"(op={op}, age={holder.age_seconds:.0f}s)"
            )
        super().__init__(detail)

    def user_message(self) -> str:
        """A multi-line, actionable message for a CLI/agent caller."""
        h = self.holder
        op = h.op or "unknown"
        if self.refusal_reason == "protected":
            return (
                f"[BUSY] Refusing to evict protected shared SSH lock holder on '{self.target}'.\n"
                f"  holder: pid {h.pid}, op={op}, running for {h.age_seconds:.0f}s\n"
                "  Held by a protected shared daemon (such as agent-bridge); --force will not terminate it.\n"
                "  Wait or ask the owning service to release its hold on this target."
            )
        if self.refusal_reason == "ambiguous":
            return (
                f"[BUSY] Refusing to evict ambiguous SSH lock holder on '{self.target}'.\n"
                f"  holder: pid {h.pid}, op={op}, running for {h.age_seconds:.0f}s\n"
                "  Lock metadata does not positively identify an evictable CLI process; --force refuses.\n"
                "  Inspect the holder PID and lock file before manual recovery."
            )
        return (
            f"[BUSY] An SSH operation is already in progress against '{self.target}'.\n"
            f"  holder: pid {h.pid}, op={op}, running for {h.age_seconds:.0f}s\n"
            "  This is usually a live agent-bridge dispatch. A second connection would collide on "
            "the credential relay and can collapse the in-flight session.\n"
            "  Decide:\n"
            "    - WAIT / OBSERVE: monitor it (e.g. 'agent-bridge read <id>') instead of opening a second SSH.\n"
            "    - TAKE OVER: re-run with --force to terminate the in-flight operation and reclaim the target."
        )


class TargetLock:
    """A cross-process advisory lock keyed by SSH target name."""

    def __init__(
        self, target: str, *, op: str = "ssh", directory: Path | None = None,
    ) -> None:
        self.target = target
        self.op = op
        self._dir = Path(os.path.realpath(directory or locks_dir()))
        self._held = False
        self._owned_stat: os.stat_result | None = None
        self._generation = 0

    @property
    def path(self) -> Path:
        return self._dir / f"{_sanitize(self.target)}.lock"

    @property
    def _guard_path(self) -> Path:
        return self._dir / f".{_sanitize(self.target)}.lock.guard"

    @contextmanager
    def _mutation_guard(self, *, timeout: float = 5.0) -> Iterator[None]:
        self._dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._guard_path, os.O_CREAT | os.O_RDWR, 0o600)
        locked = False
        try:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    if sys.platform == "win32":
                        import msvcrt

                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)
            yield
        finally:
            if locked:
                try:
                    if sys.platform == "win32":
                        import msvcrt

                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            os.close(fd)

    def read_holder(self) -> LockHolder | None:
        """Return the current holder, or None if unheld/unreadable."""
        holder, _, _ = self._read_lock_state()
        return holder

    def _read_lock_state(
        self, *, raise_on_error: bool = False,
    ) -> tuple[LockHolder | None, os.stat_result | None, str | None]:
        try:
            info = self.path.lstat()
            raw = self.path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return None, None, None
        except OSError:
            if raise_on_error:
                raise
            return None, None, None
        return LockHolder.from_json(raw), info, raw

    def _publish_self(self) -> os.stat_result | None:
        holder = LockHolder(
            os.getpid(), self.op, self.target, time.time(), "",
            self.op in PROTECTED_LOCK_OPS,
        )
        temp = self._dir / f".{self.path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
        fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(json.dumps(holder.to_json_dict()))
            stat = temp.lstat()
            try:
                os.link(temp, self.path)
            except FileExistsError:
                return None
            return stat
        finally:
            try:
                temp.unlink()
            except OSError:
                pass

    def _unlink_if_same(
        self,
        expected_stat: os.stat_result | None,
        expected_holder: LockHolder | None,
        *,
        raise_on_read_error: bool = False,
    ) -> None:
        current, current_stat, _ = self._read_lock_state(raise_on_error=raise_on_read_error)
        if current_stat is None:
            return
        if expected_stat is not None and (
            current_stat.st_dev != expected_stat.st_dev or current_stat.st_ino != expected_stat.st_ino
        ):
            return
        if expected_holder is None:
            if current is not None:
                return
        elif current is None or current.pid != expected_holder.pid or current.op != expected_holder.op:
            return
        self._force_unlink()

    def _claim_generation(self, owned_stat: os.stat_result | None) -> None:
        global _ACQUIRE_SEQ
        with _PENDING_LOCK:
            _ACQUIRE_SEQ += 1
            generation = _ACQUIRE_SEQ
            _ACTIVE_GENERATIONS[self.path] = generation
            _PENDING_RELEASES.pop(self.path, None)
            self._owned_stat = owned_stat
            self._generation = generation
            self._held = True

    def acquire(self, *, force: bool = False) -> TargetLock:
        """Acquire the lock, refusing ``--force`` eviction of protected/ambiguous holders."""
        drain_pending_releases()
        self._dir.mkdir(parents=True, exist_ok=True)
        incomplete_waits = 0
        for _ in range(50):
            evict_holder: LockHolder | None = None
            evict_stat: os.stat_result | None = None
            incomplete_reservation = False
            with self._mutation_guard():
                published_stat = self._publish_self()
                if published_stat is not None:
                    self._claim_generation(published_stat)
                    return self
                holder, holder_stat, raw = self._read_lock_state()
                if holder_stat is None:
                    continue
                if holder is None:
                    if raw is not None and (raw.strip() == "" or raw.lstrip().startswith("{")):
                        # Preserve an in-progress legacy O_EXCL empty or partial-JSON reservation.
                        incomplete_reservation = True
                    else:
                        self._unlink_if_same(holder_stat, None)
                        continue
                elif holder.pid <= 0:
                    raise TargetBusyError(self.target, holder, force_refused=force) from None
                elif holder.pid == os.getpid():
                    self._claim_generation(holder_stat)
                    return self
                elif not pid_alive(holder.pid):
                    log.info("Reclaiming stale SSH lock on %s (dead pid %d)", self.target, holder.pid)
                    self._unlink_if_same(holder_stat, holder)
                    continue
                elif force:
                    refusal = eviction_refusal_reason(holder)
                    if refusal is not None:
                        log.warning(
                            "Refusing --force eviction of %s SSH lock holder pid %d (op=%s) on %s",
                            refusal, holder.pid, holder.op or "unknown", self.target,
                        )
                        raise TargetBusyError(self.target, holder, force_refused=True) from None
                    evict_holder, evict_stat = holder, holder_stat
                else:
                    raise TargetBusyError(self.target, holder) from None
            if incomplete_reservation:
                incomplete_waits += 1
                if incomplete_waits >= 5:
                    pending = LockHolder(-1, "", self.target, time.time(), ambiguous=True)
                    raise TargetBusyError(self.target, pending, force_refused=force)
                time.sleep(0.05)
                continue
            if evict_holder is not None:
                log.warning("Force-evicting SSH lock holder pid %d on %s", evict_holder.pid, self.target)
                _terminate(evict_holder.pid)
                with self._mutation_guard():
                    self._unlink_if_same(evict_stat, evict_holder)
                continue
        holder = self.read_holder() or LockHolder(-1, "unknown", self.target, time.time())
        raise TargetBusyError(self.target, holder, force_refused=force)

    def _force_unlink(self) -> None:
        try:
            self.path.unlink()
        except OSError:
            pass

    def release(
        self,
        *,
        _draining: bool = False,
        _guard_timeout: float | None = None,
        _pending_entry: _PendingRelease | None = None,
    ) -> None:
        """Release the lock if this process holds it."""
        with _PENDING_LOCK:
            if _draining and _pending_entry is not None:
                if _PENDING_RELEASES.get(self.path) is not _pending_entry:
                    return
                target_gen = _pending_entry.generation
                target_stat = _pending_entry.owned_stat
            else:
                if not self._held:
                    return
                target_gen = self._generation
                target_stat = self._owned_stat
        if not _draining:
            drain_pending_releases(exclude=self.path)
        attempts = 1 if _draining else 3
        guard_timeout = (0.0 if _draining else 5.0) if _guard_timeout is None else _guard_timeout
        last_error: OSError | None = None
        for attempt in range(attempts):
            try:
                with self._mutation_guard(timeout=guard_timeout):
                    with _PENDING_LOCK:
                        if _draining:
                            pending = _PENDING_RELEASES.get(self.path)
                            if pending is None or (
                                pending is not _pending_entry
                                if _pending_entry is not None
                                else pending.lock is not self or pending.generation != target_gen
                            ):
                                return
                        if _ACTIVE_GENERATIONS.get(self.path) != target_gen:
                            if not _draining and self._generation == target_gen:
                                self._held = False
                                self._owned_stat = None
                            return
                    holder, holder_stat, _ = self._read_lock_state(raise_on_error=True)
                    same_inode = (
                        holder_stat is not None
                        and (
                            target_stat is None
                            or (
                                holder_stat.st_dev == target_stat.st_dev
                                and holder_stat.st_ino == target_stat.st_ino
                            )
                        )
                    )
                    if holder is not None and holder.pid == os.getpid() and same_inode:
                        self._unlink_if_same(holder_stat, holder, raise_on_read_error=True)
                    remaining, remaining_stat, _ = self._read_lock_state(raise_on_error=True)
                    still_owned = (
                        remaining is not None
                        and remaining.pid == os.getpid()
                        and remaining_stat is not None
                        and (
                            target_stat is None
                            or (
                                remaining_stat.st_dev == target_stat.st_dev
                                and remaining_stat.st_ino == target_stat.st_ino
                            )
                        )
                    )
                    if not still_owned:
                        with _PENDING_LOCK:
                            if self._generation == target_gen:
                                self._held = False
                                self._owned_stat = None
                            if _ACTIVE_GENERATIONS.get(self.path) == target_gen:
                                _ACTIVE_GENERATIONS.pop(self.path, None)
                            pending = _PENDING_RELEASES.get(self.path)
                            if pending is not None and (
                                pending is _pending_entry
                                if _draining and _pending_entry is not None
                                else pending.generation == target_gen
                            ):
                                _PENDING_RELEASES.pop(self.path, None)
                        return
            except OSError as exc:
                last_error = exc
            with _PENDING_LOCK:
                if _ACTIVE_GENERATIONS.get(self.path) != target_gen:
                    if not _draining and self._generation == target_gen:
                        self._held = False
                        self._owned_stat = None
                    return
            if attempt < attempts - 1:
                time.sleep(0.05)
        if not _draining:
            with _PENDING_LOCK:
                if _ACTIVE_GENERATIONS.get(self.path) == target_gen:
                    _PENDING_RELEASES[self.path] = _PendingRelease(
                        self, generation=target_gen, owned_stat=target_stat,
                    )
                elif self._generation == target_gen:
                    self._held = False
                    self._owned_stat = None
        if last_error is not None:
            raise last_error

    def __enter__(self) -> TargetLock:
        return self.acquire()

    def __exit__(self, *exc: object) -> None:
        self.release()


def drain_pending_releases(
    *,
    exclude: Path | None = None,
    guard_timeout: float = 0.0,
    max_inline_budget: float = _DRAIN_INLINE_BUDGET,
    ignore_backoff: bool = False,
) -> None:
    """Bounded, backed-off retry for previously failed guarded releases in this process."""
    now = time.monotonic()
    exclude_key = Path(os.path.realpath(exclude)) if exclude is not None else None
    with _PENDING_LOCK:
        ready = [
            (path, entry)
            for path, entry in list(_PENDING_RELEASES.items())
            if path != exclude_key and (ignore_backoff or now >= entry.next_attempt_at)
        ]
    if not ready:
        return
    deadline = now + max_inline_budget
    for idx, (path, entry) in enumerate(ready):
        remaining_budget = deadline - time.monotonic()
        if idx > 0 and remaining_budget <= 0.0:
            break
        item_timeout = min(guard_timeout, max(0.0, remaining_budget)) if guard_timeout > 0.0 else 0.0
        try:
            entry.lock.release(
                _draining=True,
                _guard_timeout=item_timeout,
                _pending_entry=entry,
            )
        except OSError:
            pass
        with _PENDING_LOCK:
            if _PENDING_RELEASES.get(path) is entry:
                entry.failures += 1
                delay = min(
                    _DRAIN_BACKOFF_MAX,
                    _DRAIN_BACKOFF_BASE * (2 ** min(entry.failures - 1, 7)),
                )
                entry.next_attempt_at = time.monotonic() + delay


atexit.register(
    drain_pending_releases,
    guard_timeout=0.5,
    max_inline_budget=0.5,
    ignore_backoff=True,
)
