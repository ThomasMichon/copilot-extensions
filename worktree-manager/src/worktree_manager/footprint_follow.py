"""Follow the move: live processes keep working after a footprint migration.

A session started before ``footprint migrate`` keeps its launch-time
environment, which pins roots of the footprint it started on. Instead of
stopping such sessions, the migration records what it moved:

``<suite>/footprint-migration/selected.json``
    The migration's state-root pairs, published atomically before the
    migration commits the selector, so every selector a reader can observe
    already has its record.

The profile's selector alone decides the direction: while it says ``new``, a
path at or under a legacy root maps to the matching new root; while it says
``legacy`` (after a rollback, or a switch that was reverted), a path under a
new root maps back to its legacy root. Runtime code paths such as version
slots never map. Readers only read two small files and never write.

The migration also raises a write fence from before its copy until the
selector is settled:

``<suite>/footprint-migration/fence``
    ``<pid> <expires-epoch-seconds> <migration-id>``; active while unexpired and
    its owner runs. On Windows a reader can briefly fail to open it while it is
    replaced; readers retry, and one that still cannot read it treats the fence
    as up (``?``) rather than absent.
``<suite>/footprint-migration/fence-waiters/<pid>``
    ``<migration-id> <start>``, registered by a writer while it waits for the
    fence, so the drain does not count it as a holder. ``<start>`` is the
    writer's start time in the census's units (``-`` when unknown); a
    registration counts only for that migration and that process incarnation,
    never for a later process that reuses the PID. Only a writer that has
    written nothing yet and does nothing else while it waits registers (a
    fresh CLI or hook process, never a long-lived one with other threads).
``<suite>/footprint-migration/recovery``
    ``<migration-id>``, left when a failed rollback could not read back the
    selector it reverted. While it exists and the selector is not exactly
    readable, every writer is refused, after the migration's process (and its
    fence) ended; repairing the selector releases them.

A hook resolves its state root from a payload script under a shared
interpreter, so neither its image nor its command line names a migrated root.
Such a writer leases itself before it first reads the fence, and keeps the
lease until it exits:

``<suite>/footprint-writers/<pid>.<start>``
    An empty file naming one process incarnation (``<start>`` as for a fence
    waiter). The migration raises its fence before it reads leases, so a
    writer either sees the fence or its lease is read; the drain counts a
    leased process as a holder (unless it is parked at the fence) even after
    it resolved a root before the fence rose. A process whose lease already
    exists may have resolved a root, so while fenced it writes nothing
    rather than waiting; only its first resolution may park at the fence.
    On Windows the lease is deleted when its process ends, however it ends.

The agent-worktrees resolvers and hooks implement the same contract; files
that do carry ``MARKER``.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import stat
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

MARKER = "footprint-follow: 1"
SCHEMA = "copilot-extensions.footprint-follow"
FENCE_WAIT_SECONDS = 60.0
# A fence being replaced can be briefly unreadable on Windows; reread before failing closed.
_FENCE_READ_ATTEMPTS = 50
_FENCE_READ_PAUSE = 0.01
# Names the migration whose own processes its fence never holds (its lifecycle verbs).
FENCE_OWNER_ENV = "COPILOT_FOOTPRINT_FENCE_OWNER"
# Code, never state: a pin to one footprint's runtime keeps that runtime.
_RUNTIME_NAMES = frozenset({
    "versions", "current-version", "last-known-good", "bin", "scripts", ".venv", "psmux",
    "staging",
})
# Installer-owned application-root scaffolding: activation regenerates it with
# its own root's paths. Only directly under an application root; a project's
# identically named files are ordinary state.
ROOT_SCAFFOLDING = frozenset({
    "snapshots", "tool", "payload-dir", "payload-origin", "stamped-version", "running-version.json",
    "resolve-runtime.ps1", "resolve-runtime.sh", "versioned_runtime.py",
    "versioned_runtime_leases.py", "versioned_runtime_construction.py",
    "versioned_runtime_source.py", "versioned_runtime_publication.py",
    "installation-context.ps1", "installation-context.sh", "guest-environment.ps1",
    "guest-environment.sh", "json-query.awk", "serve-service.ps1", "supervise-service.ps1",
    "supervise-service.sh", "service.ps1", "service.sh", "start-agent-bridge.ps1",
    "logon.ps1", "logon-config.json",
})


def default_home() -> Path:
    return Path(os.environ.get("USERPROFILE") or os.path.expanduser("~"))


def folder(home: Path) -> Path:
    return home / ".copilot-extensions" / "footprint-migration"


def _selector(home: Path) -> str | None:
    """The install-footprint selector, or ``None`` when it is not exactly readable."""
    try:
        with (home / ".copilot-extensions" / "install-footprint").open("rb") as stream:
            value = stream.read(9)
    except FileNotFoundError:
        return "legacy"
    except OSError:
        return None
    for word in ("new", "legacy"):
        if value in (word.encode(), f"{word}\n".encode(), f"{word}\r\n".encode()):
            return word
    return None


def _write(path: Path, data: bytes, *,
           before_replace: Callable[[Path], None] | None = None, attempts: int = 40) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if before_replace is not None:
            before_replace(Path(temporary))
        _replace(temporary, path, attempts)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    # The rename is durable only once its directory entry is.
    _sync_directory(path.parent)


def _replace(source: str, target: Path, attempts: int = 40) -> None:
    """``os.replace``, retried while a reader (a fenced writer polling) holds ``target``.

    Windows refuses to replace a file another process has open; those reads are brief.
    """
    for attempt in range(attempts):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if sys.platform != "win32" or attempt == attempts - 1:
                raise
            time.sleep(0.025)


def _sync_directory(directory: Path) -> None:
    if os.name == "nt":
        return  # NTFS journals the rename; a directory cannot be opened for fsync.
    handle = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


@dataclass(frozen=True)
class Pair:
    """One followed root: paths under ``source`` now live under ``target``."""

    source: Path
    target: Path
    only: frozenset[str] | None = None
    skip: frozenset[str] = frozenset()
    code: frozenset[str] = _RUNTIME_NAMES

    def covers(self, top: str) -> bool:
        """Whether ``top`` belongs to this root, code or state."""
        folded = top.casefold()
        return folded not in self.skip and (self.only is None or folded in self.only)

    def admits(self, top: str) -> bool:
        """Whether ``top`` is state that moved; code never follows."""
        return self.covers(top) and top.casefold() not in self.code

    def whole(self) -> bool:
        """Whether the root itself moved; never a root that still contains its target."""
        return self.only is None and _relative(self.target, self.source) is None


def write_selected(
    home: Path, *, migration_id: str, direction: str, selector: str,
    roots: list[dict[str, Any]],
) -> None:
    """Publish what moved, atomically; ``selector`` is informational.

    Readers take the direction from the profile's selector, so the migration
    publishes before it commits the selector: an interruption at any point
    leaves a record for whichever footprint is selected.
    """
    record = {
        "schema": SCHEMA, "version": 1, "migrationId": migration_id, "direction": direction,
        "selector": selector, "completedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "roots": roots,
    }
    _write(folder(home) / "selected.json", (json.dumps(record, indent=2) + "\n").encode())


def read_selected(home: Path) -> dict[str, Any] | None:
    try:
        record = json.loads((folder(home) / "selected.json").read_text("utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(record, dict) or record.get("schema") != SCHEMA:
        return None
    return record


def _names(value: Any) -> frozenset[str]:
    return frozenset(str(name).casefold() for name in value or ())


def mapping(home: Path | None = None) -> list[Pair]:
    """The active follow pairs, longest source first; empty when nothing moved.

    The selector decides the direction: legacy roots map to new ones while it
    says ``new``, new roots back to legacy ones while it says ``legacy``.
    """
    home = default_home() if home is None else home
    selector = _selector(home)
    if selector is None:
        return []
    record = read_selected(home)
    if record is None:
        return []
    forward = selector == "new"
    pairs = []
    for root in record.get("roots") or ():
        if not isinstance(root, dict):
            continue
        legacy, new = root.get("legacy"), root.get("new")
        if not isinstance(legacy, str) or not isinstance(new, str):
            continue
        only = _names(root["only"]) if forward and "only" in root else None
        code = _RUNTIME_NAMES | (frozenset() if root.get("kind") == "project" else ROOT_SCAFFOLDING)
        source, target = (legacy, new) if forward else (new, legacy)
        pairs.append(Pair(Path(source), Path(target), only, _names(root.get("skip")), code))
    return sorted(pairs, key=lambda pair: len(str(pair.source)), reverse=True)


def _relative(path: Path, root: Path) -> tuple[str, ...] | None:
    left = os.path.normcase(os.path.normpath(str(path)))
    right = os.path.normcase(os.path.normpath(str(root)))
    if left == right:
        return ()
    if not left.startswith(right.rstrip(os.sep) + os.sep):
        return None
    return Path(os.path.normpath(str(path))).parts[len(Path(os.path.normpath(str(root))).parts):]


def _owner(path: Path, pairs: list[Pair]) -> tuple[Pair, tuple[str, ...]] | None:
    """The pair whose root holds ``path``: the deepest root, a restricted root first."""
    for pair in sorted(pairs, key=lambda pair: (-len(pair.source.parts), pair.only is None)):
        rel = _relative(path, pair.source)
        if rel is None:
            continue
        if (pair.whole() if not rel else pair.covers(rel[0])):
            return pair, rel
    return None


def follow_root(path: Path, home: Path | None = None) -> Path:
    """``path`` moved to the selected footprint, or unchanged when it did not move."""
    owner = _owner(path, mapping(home))
    if owner is None:
        return path
    pair, rel = owner
    if not rel:
        return pair.target
    return pair.target.joinpath(*rel) if pair.admits(rel[0]) else path


def unselected(path: Path, home: Path | None = None) -> bool:
    """Whether ``path`` is code or state of the footprint that is no longer selected."""
    return _owner(path, mapping(home)) is not None


def selected_root(path: Path, home: Path | None = None) -> Path | None:
    """The selected counterpart of the unselected root holding ``path``, if any."""
    owner = _owner(path, mapping(home))
    return None if owner is None else owner[0].target


# -- write fence ---------------------------------------------------------------------------

def _clear_waiters(home: Path) -> None:
    # A waiter killed by its hook timeout never removes its registration.
    for pid in waiters(home):
        (folder(home) / "fence-waiters" / str(pid)).unlink(missing_ok=True)


def now() -> float:
    """Wall-clock seconds; fence expiries are epoch seconds other processes compare."""
    return time.time()


def renewal_ticker(renew: Callable[[], None], interval: float) -> Callable[[], None]:
    """Renew now and then at most once per copy interval."""
    renew()
    last = now()

    def tick() -> None:
        nonlocal last
        if now() - last >= interval:
            renew()
            last = now()

    return tick


def raise_fence(home: Path, migration_id: str, seconds: float) -> int:
    _clear_waiters(home)
    expires = int(now() + max(1.0, seconds))
    _publish_fence(home, migration_id, expires)
    return expires


def fence_process_scope() -> str | None:
    identity: tuple[str, ...]
    try:
        if sys.platform.startswith("linux"):
            if os.readlink("/proc/self") != str(os.getpid()):
                return None  # The mounted procfs would resolve PIDs in another namespace.
            identity = (
                Path("/proc/sys/kernel/random/boot_id").read_text("ascii").strip(),
                os.readlink("/proc/self/ns/pid"),
            )
        elif sys.platform == "win32":
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography",
                access=winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
            ) as key:
                identity = (winreg.QueryValueEx(key, "MachineGuid")[0],)
        else:
            return None
    except (OSError, UnicodeError):
        return None
    if not all(isinstance(part, str) and part for part in identity):
        return None
    return hashlib.sha256("\0".join((sys.platform, socket.gethostname(), *identity)).encode()).hexdigest()


def fence_file_id(path: Path) -> tuple[int, int] | None:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or not info.st_ino
            or getattr(info, "st_file_attributes", 0) & 0x400):
        return None
    return info.st_dev, info.st_ino


def same_fence_object(left: Path, right: Path) -> bool:
    try:
        identity = fence_file_id(left)
        return identity is not None and identity == fence_file_id(right)
    except FileNotFoundError:
        return False


def fence_witness_slots(path: Path) -> tuple[Path, Path]:
    return path.with_name(".fence-owner-0"), path.with_name(".fence-owner-1")


def _publish_fence(home: Path, migration_id: str, expires: int, *,
                   before_replace: Callable[[], None] | None = None) -> None:
    fence = folder(home) / "fence"
    pid = os.getpid()
    scope, start = fence_process_scope(), started_token(pid)

    def prepare(staged: Path) -> None:
        if scope is not None and start != "-":
            try:
                file_id = fence_file_id(staged)
                if file_id is not None:
                    first, second = fence_witness_slots(fence)
                    link = second if same_fence_object(first, fence) else first
                    # A hard link pins the identity; retain the current slot until replacement.
                    link.unlink(missing_ok=True)
                    os.link(staged, link)
                    _write(link.with_suffix(".json"), json.dumps({
                        "version": 1, "fileId": list(file_id), "migrationId": migration_id,
                        "pid": pid, "start": start, "scope": scope,
                    }).encode("utf-8"), attempts=1)
            except OSError:
                pass  # The fence still works; unsupported witnesses cannot prove an orphan.
        if before_replace is not None:
            before_replace()

    _write(fence, f"{pid} {expires} {migration_id}\n".encode("ascii"),
           before_replace=prepare, attempts=1 if before_replace else 40)


def extend_fence(home: Path, migration_id: str, seconds: float) -> bool:
    """Keep this migration's fence up for ``seconds`` more; registered waiters stay."""
    fence = read_fence(home)
    if fence is None or fence["migrationId"] != migration_id or fence["pid"] != os.getpid():
        return False
    expires = max(fence["expiresAt"], int(now() + max(1.0, seconds)))
    _publish_fence(home, migration_id, expires)
    return True


def renew_fence(home: Path, migration_id: str, seconds: float, margin: float = 5.0, *,
                known_expiry: int | None = None,
                report_retry: Callable[[OSError], None] | None = None) -> int | None:
    """Extend this migration's fence only while it still holds with ``margin`` to spare.

    The confirmed expiry, or ``None`` if the fence is lost/about to lapse: writers may
    have resumed, so the caller must stop rather than raise it again.
    """
    wall_limit = known_expiry - margin if known_expiry is not None else None
    deadline = None if wall_limit is None else time.monotonic() + (wall_limit - now())
    delay = 0.05
    first_error: OSError | None = None

    def remaining() -> float:
        if deadline is None or wall_limit is None:
            return 0
        return min(deadline - time.monotonic(), wall_limit - now())

    def check_deadline() -> None:
        if remaining() <= 0:
            raise TimeoutError("write fence reached its renewal safety margin") from first_error

    if deadline is not None and remaining() <= 0:
        return None

    while True:
        try:
            if deadline is not None:
                check_deadline()
            fence = read_fence(home)
            if fence is None or fence["migrationId"] != migration_id or fence["pid"] != os.getpid():
                return None
            observed = now()
            expiry = int(fence["expiresAt"])
            observed_limit = expiry - margin
            wall_limit = observed_limit if wall_limit is None else min(wall_limit, observed_limit)
            bound = time.monotonic() + (wall_limit - observed)
            deadline = bound if deadline is None else min(deadline, bound)
            if remaining() <= 0:
                return None
            expires = max(expiry, int(observed + max(1.0, seconds)))
            _publish_fence(home, migration_id, expires, before_replace=check_deadline)
            return expires
        except InvalidFenceRecord:
            return None
        except OSError as error:
            budget = remaining()
            if budget <= 0:
                raise
            if first_error is None:
                first_error = error
                if report_retry is not None:
                    report_retry(error)
            time.sleep(min(delay, budget))
            delay = min(delay * 2, 1.0)


class FenceHeartbeat:
    """Keep one migration's fence up from a background thread until it is stopped.

    Activation, verification and compensation have no fixed upper bound short of
    their own deadlines, so once the selector may move the fence is extended every
    ``interval`` seconds instead of sized up front. A fence that was lost (another
    migration's, or none) is reported, never raised again.
    """

    def __init__(self, home: Path, migration_id: str, seconds: float, interval: float) -> None:
        self.home, self.migration_id = home, migration_id
        self.seconds, self.interval = seconds, interval
        self.errors: list[str] = []
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self._thread = threading.Thread(target=self._run, name="footprint-fence", daemon=True)

    def start(self) -> FenceHeartbeat:
        self.beat()
        self._thread.start()
        return self

    def beat(self) -> None:
        with self._lock:
            try:
                fence = read_fence(self.home)
                if fence is not None and now() >= fence["expiresAt"]:
                    self._report(f"fence-lapsed: expired at {fence['expiresAt']}")
                if not extend_fence(self.home, self.migration_id, self.seconds):
                    self._report("fence-lost: no fence of this migration to extend")
            except OSError as error:  # the next beat retries well before it expires
                self._report(f"{type(error).__name__}: {error}")

    def _report(self, error: str) -> None:
        if error not in self.errors[-1:] and len(self.errors) < 20:
            self.errors.append(error)

    def _run(self) -> None:
        while not self._stopping.wait(self.interval):
            self.beat()

    def stop(self) -> list[str]:
        """Stop extending (the fence keeps its last expiry); the errors seen so far."""
        self._stopping.set()
        if self._thread.is_alive():
            self._thread.join()
        return list(self.errors)


def lower_fence(home: Path, migration_id: str) -> bool:
    """Remove this migration's fence; another migration's fence is left alone."""
    fence = read_fence(home)
    if fence is None or fence["migrationId"] != migration_id:
        return False
    path = folder(home) / "fence"
    path.unlink(missing_ok=True)
    for link in fence_witness_slots(path):
        for sidecar in (link, link.with_suffix(".json")):
            try:
                sidecar.unlink(missing_ok=True)
            except OSError:
                pass
    _clear_waiters(home)
    # A migration that stopped before copying leaves no trace of its fence.
    for empty in (folder(home) / "fence-waiters", folder(home)):
        try:
            empty.rmdir()
        except OSError:
            pass
    return True


def recovery_path(home: Path) -> Path:
    return folder(home) / "recovery"


def reconciliation_hold_path(home: Path) -> Path:
    return folder(home) / "reconciliation-hold"


def reconciliation_held(home: Path) -> bool:
    try:
        reconciliation_hold_path(home).lstat()
    except FileNotFoundError:
        return False
    except OSError:
        pass
    return True


def hold_recovery(home: Path, migration_id: str) -> None:
    """Hold every writer while a failed rollback leaves the selector unreadable.

    The fence ends with the migration's process; this hold outlives it and binds
    only while the selector cannot be read, so repairing the selector ends it.
    """
    _write(recovery_path(home), f"{migration_id}\n".encode("ascii"))


def recovery_hold(home: Path) -> str | None:
    """The migration whose failed recovery holds writers, while the selector is unreadable."""
    try:
        held = recovery_path(home).read_text("ascii").strip() or "?"
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, UnicodeError):
        held = "?"
    return held if _selector(home) is None else None


class InvalidFenceRecord(OSError):
    """A numeric fence field that cannot be used for a safe owner probe."""


def _max_fence_pid() -> int:
    return (1 << (32 if sys.platform == "win32" else 31)) - 1


def read_fence(home: Path) -> dict[str, Any] | None:
    """The fence, or ``None`` when there is none.

    Raises :class:`OSError` when the fence exists but stays unreadable: callers
    must not take a fence they could not read for no fence.
    """
    path = folder(home) / "fence"
    for attempt in range(_FENCE_READ_ATTEMPTS):
        try:
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                raise IsADirectoryError("fence path is a directory")
            if (not stat.S_ISREG(info.st_mode) or info.st_size > 4096
                    or getattr(info, "st_file_attributes", 0) & 0x400):
                raise InvalidFenceRecord("fence is not a small ordinary file")
            text = path.read_text("ascii")
            if any(char not in "\t\r\n" and not " " <= char <= "~" for char in text):
                raise InvalidFenceRecord("invalid characters in fence")
            parts = text.split()
            break
        except FileNotFoundError:
            return None
        except UnicodeError as error:
            raise InvalidFenceRecord("fence is not ASCII") from error
        except (InvalidFenceRecord, IsADirectoryError):
            raise
        except OSError:  # being replaced (a sharing violation on Windows)
            if attempt + 1 >= _FENCE_READ_ATTEMPTS:
                raise
            time.sleep(_FENCE_READ_PAUSE)
    if len(parts) != 3 or not parts[0].isdigit() or not parts[1].isdigit():
        raise InvalidFenceRecord("invalid fence fields")
    if len(parts[0]) > 10 or not 0 < (pid := int(parts[0])) <= _max_fence_pid():
        raise InvalidFenceRecord("unsupported fence owner PID")
    if len(parts[1]) > 19 or (expires := int(parts[1])) > (1 << 63) - 1:
        raise InvalidFenceRecord("unsupported fence expiry")
    return {"pid": pid, "expiresAt": expires, "migrationId": parts[2]}


def describe_fence(home: Path) -> dict[str, Any]:
    """Report fence evidence without releasing, replacing, or raising a fence."""
    path = folder(home) / "fence"
    try:
        fence = read_fence(home)
    except InvalidFenceRecord as error:
        return {"state": "invalid", "path": str(path), "error": str(error)}
    except OSError as error:
        return {"state": "unreadable", "path": str(path),
                "error": f"{type(error).__name__}: {error.strerror or error}"}
    if fence is None:
        return {"state": "invalid", "path": str(path)} if os.path.lexists(path) else {"state": "absent"}
    owner_alive = _alive(fence["pid"])
    active = now() < fence["expiresAt"] and owner_alive
    return {"state": "active" if active else "inactive", "path": str(path),
            "ownerAlive": owner_alive, **fence}


def _alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return bool(ctypes.get_last_error() == 5)  # access denied: it exists
        try:
            code = wintypes.DWORD()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def fence_active(home: Path, at: float | None = None) -> bool:
    """Whether a fence holds writers; one that cannot be read does."""
    try:
        fence = read_fence(home)
    except OSError:
        return True
    return (
        fence is not None and (now() if at is None else at) < fence["expiresAt"]
        and _alive(fence["pid"])
    )


def waiters(home: Path, migration_id: str | None = None) -> dict[int, str]:
    """Registered fence waiters, by PID, with the start time each recorded; read-only.

    With ``migration_id``, only registrations made at that migration's fence. A
    start of ``-`` (unknowable on this platform) never matches a process.
    """
    directory = folder(home) / "fence-waiters"
    try:
        names = os.listdir(directory)
    except OSError:
        return {}
    found: dict[int, str] = {}
    for name in names:
        if not name.isdigit():
            continue
        try:
            fields = (directory / name).read_text("ascii").split()
        except (OSError, UnicodeError):
            fields = []
        if len(fields) != 2:
            fields = ["", "-"]
        registered, start = fields
        if migration_id is None or registered == migration_id:
            found[int(name)] = start
    return found


def writers_folder(home: Path) -> Path:
    return home / ".copilot-extensions" / "footprint-writers"


class WriterLeaseScanError(RuntimeError):
    """The migration cannot establish which processes have writer leases."""


def writer_leases(home: Path, *, prune: bool = False) -> set[tuple[int, str]]:
    """Leased state writers as ``(pid, start)`` process incarnations.

    A start of ``-`` (unknowable on this platform) leases the PID itself, so the
    drain errs toward waiting. ``prune`` removes leases whose incarnation has
    exited; a lease names its incarnation, so pruning never removes a later
    process's lease for a reused PID. Only a migration holding the maintenance
    record prunes.
    """
    directory = writers_folder(home)
    try:
        names = os.listdir(directory)
    except FileNotFoundError:
        return set()
    except OSError as error:
        raise WriterLeaseScanError(f"Cannot read footprint writer leases: {error}") from error
    found: set[tuple[int, str]] = set()
    for name in names:
        pid_text, _, start = name.partition(".")
        if not pid_text.isdigit() or not (start == "-" or start.isdigit()):
            continue
        pid = int(pid_text)
        if prune and (not _alive(pid) or start != "-" and started_token(pid) not in ("-", start)):
            try:
                (directory / name).unlink(missing_ok=True)
            except OSError:
                pass
            continue
        found.add((pid, start))
    return found


def _start_ticks(pid: int) -> int | None:
    # Standard library only: the runtime-admission toolkit and every hook load
    # this module, so it must not import the process census or its adapters.
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        kernel.GetProcessTimes.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return None
        try:
            times = [wintypes.FILETIME() for _ in range(4)]
            if not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
                return None
            return int(times[0].dwHighDateTime) << 32 | int(times[0].dwLowDateTime)
        finally:
            kernel.CloseHandle(handle)
    if sys.platform == "darwin":
        import ctypes

        class BSDInfo(ctypes.Structure):
            _fields_ = [
                ("prefix", ctypes.c_uint32 * 3), ("pid", ctypes.c_uint32),
                ("rest", ctypes.c_uint32 * 8), ("names", ctypes.c_char * 48),
                ("trailer", ctypes.c_uint32 * 6),
                ("start_seconds", ctypes.c_uint64), ("start_microseconds", ctypes.c_uint64),
            ]

        try:
            query = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_pidinfo
            query.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
            query.restype = ctypes.c_int
            info = BSDInfo()
            size = ctypes.sizeof(info)
            if (
                query(pid, 3, 0, ctypes.byref(info), size) == size and info.pid == pid
                and info.start_seconds and info.start_microseconds < 1_000_000
            ):
                return int(info.start_seconds) * 1_000_000 + int(info.start_microseconds)
        except (OSError, AttributeError):
            pass
        return None
    if not sys.platform.startswith("linux"):
        return None
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        return int(text[text.rindex(")") + 2:].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def started_token(pid: int | None = None) -> str:
    """``pid``'s (default: this process's) start time in census units, or ``-``."""
    ticks = _start_ticks(os.getpid() if pid is None else pid)
    return "-" if ticks is None else str(ticks)


def wait_for_fence(home: Path, timeout: float = FENCE_WAIT_SECONDS,
                   interval: float = 0.25, *, register: bool = False) -> bool:
    """Wait until no fence is active; ``False`` on timeout.

    ``register`` lists this process as a waiter, which excuses it from the
    migration's drain; only a process that has written nothing yet and does
    nothing else while it waits (a fresh CLI invocation) may register. A
    long-lived process's other threads may still be writing. The fence's own
    migration (``FENCE_OWNER_ENV``) never waits for it.
    """
    if not fence_active(home):
        return True
    try:
        fence = read_fence(home)
    except OSError:
        fence = {"migrationId": "?"}
    if fence is None:
        return True
    if fence["migrationId"] != "?" and os.environ.get(FENCE_OWNER_ENV) == fence["migrationId"]:
        return True
    marker = (folder(home) / "fence-waiters" / str(os.getpid())
              if register and fence["migrationId"] != "?" else None)
    if marker is not None:
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(f"{fence['migrationId']} {started_token()}\n", "ascii")
        except OSError:
            pass
    try:
        deadline = time.monotonic() + max(0.0, min(timeout, FENCE_WAIT_SECONDS))
        while fence_active(home):
            if time.monotonic() >= deadline:
                return False
            time.sleep(interval)
        return True
    finally:
        if marker is not None:
            marker.unlink(missing_ok=True)


class FenceRefused(RuntimeError):
    """A write fence outlasted a writer's bounded wait; nothing was written."""


def admit(home: Path | None = None, timeout: float | None = None, *,
          register: bool = False) -> None:
    """Hold a state writer at an active fence, then let it resolve its roots.

    Callers resolve roots only after this returns, so a writer held across the
    copy follows the selector the migration settled on. Raises
    :class:`FenceRefused` when the fence outlasts ``timeout`` (default
    ``FENCE_WAIT_SECONDS``); the fence's own migration is never held. Only
    :func:`admit_command` registers its process as a waiter (see
    :func:`wait_for_fence`). After a failed rollback left the selector
    unreadable, writers are refused until it is repaired (:func:`recovery_hold`),
    including a writer that was already waiting when the hold was published.
    """
    target = default_home() if home is None else home
    _refuse_recovery(target)
    if not wait_for_fence(target, FENCE_WAIT_SECONDS if timeout is None else timeout,
                          register=register):
        try:
            fence = read_fence(target) or {"migrationId": "?"}
        except OSError as error:
            raise FenceRefused(
                "footprint migration write fence is unreadable or invalid; "
                "inspect with 'worktree-manager footprint migrate --status'") from error
        raise FenceRefused(
            f"footprint migration {fence['migrationId']} is copying state; "
            "retry once it finishes")
    # The failed compensation publishes its hold before it lowers the fence.
    _refuse_recovery(target)


def _refuse_recovery(home: Path) -> None:
    if reconciliation_held(home):
        raise FenceRefused(
            "footprint migration reconciliation holds writers until the pending exchange is settled")
    held = recovery_hold(home)
    if held is not None:
        raise FenceRefused(
            f"footprint migration {held} left the install-footprint selector unreadable; "
            "writers are held until it is repaired")


def admit_command(args: list[str], prog: str) -> int | None:
    """Hold a fresh CLI invocation at the fence before it resolves any root.

    Returns ``75`` (after telling the caller why) when still fenced. The
    ``footprint`` verbs (the migration itself and its observers) and
    version/help and the explicitly read-only footprint doctor never write
    state, so they are never held.
    """
    if args and args[0] in ("footprint", "--version", "-V", "--help", "-h"):
        return None
    if args[:1] == ["doctor"] and "--footprint-convergence" in args[1:]:
        # Doctor parses this mode separately and refuses mutation options.
        return None
    try:
        admit(register=True)
    except FenceRefused as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 75
    return None
