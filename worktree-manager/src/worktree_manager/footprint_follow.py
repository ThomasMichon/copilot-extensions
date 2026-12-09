"""Follow the move: live processes keep working after a footprint migration.

A session started before ``footprint migrate`` keeps its launch-time
environment, which pins roots of the footprint it started on. Instead of
stopping such sessions, the migration records what it moved:

``<suite>/footprint-migration/follow``
    One word, the selector the record applies to (``new`` or ``legacy``).
``<suite>/footprint-migration/selected.json``
    The migration's state-root pairs.

While the profile's selector equals ``follow``, a path at or under a root of
the unselected footprint maps to the matching selected root (legacy to new
after an apply, new to legacy after a rollback); runtime code paths such as
version slots never map. Readers only read two small files and never write.

The migration also raises a short write fence around its copy window:

``<suite>/footprint-migration/fence``
    ``<pid> <expires-epoch-seconds> <migration-id>``; active while unexpired and
    its owner runs.
``<suite>/footprint-migration/fence-waiters/<pid>``
    Registered by a writer while it waits for the fence, so the drain does not
    count it as a holder.

The agent-worktrees resolvers and hooks implement the same contract; files
that do carry ``MARKER``.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MARKER = "footprint-follow: 1"
SCHEMA = "copilot-extensions.footprint-follow"
FENCE_WAIT_SECONDS = 60.0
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
    "snapshots", "payload-dir", "payload-origin", "stamped-version", "running-version.json",
    "resolve-runtime.ps1", "resolve-runtime.sh", "versioned_runtime.py",
    "versioned_runtime_leases.py", "versioned_runtime_construction.py",
    "versioned_runtime_source.py", "versioned_runtime_publication.py",
    "installation-context.ps1", "installation-context.sh", "guest-environment.ps1",
    "guest-environment.sh", "json-query.awk", "serve-service.ps1", "supervise-service.ps1",
    "supervise-service.sh", "service.ps1", "service.sh", "start-agent-bridge.ps1",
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


def _word(path: Path) -> str | None:
    try:
        value = path.read_bytes()[:16].strip()
    except OSError:
        return None
    return value.decode("ascii", "replace") if value in (b"new", b"legacy") else None


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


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
    """Publish what moved; ``follow`` is written last so readers see a whole record."""
    record = {
        "schema": SCHEMA, "version": 1, "migrationId": migration_id, "direction": direction,
        "selector": selector, "completedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "roots": roots,
    }
    _write(folder(home) / "selected.json", (json.dumps(record, indent=2) + "\n").encode())
    _write(folder(home) / "follow", f"{selector}\n".encode("ascii"))


_RECORD = ("selected.json", "follow")


def capture(home: Path) -> dict[str, bytes | None]:
    """The record's bytes, so a reverted switch can put back what readers saw."""
    captured: dict[str, bytes | None] = {}
    for name in _RECORD:
        try:
            captured[name] = (folder(home) / name).read_bytes()
        except FileNotFoundError:
            captured[name] = None
    return captured


def restore(home: Path, captured: dict[str, bytes | None]) -> None:
    """Put back a captured record; ``follow`` first, so readers never see a mismatch."""
    for name in reversed(_RECORD):
        data = captured.get(name)
        if data is None:
            (folder(home) / name).unlink(missing_ok=True)
        else:
            _write(folder(home) / name, data)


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
    """The active follow pairs, longest source first; empty when nothing moved."""
    home = default_home() if home is None else home
    selector = _selector(home)
    if selector is None or _word(folder(home) / "follow") != selector:
        return []
    record = read_selected(home)
    if record is None or record.get("selector") != selector:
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
    # A waiter killed by its hook timeout never removes its registration, and a
    # leaked one would exempt an unrelated process that reuses its PID.
    for pid in waiters(home):
        (folder(home) / "fence-waiters" / str(pid)).unlink(missing_ok=True)


def raise_fence(home: Path, migration_id: str, seconds: float) -> None:
    _clear_waiters(home)
    expires = int(time.time() + max(1.0, seconds))
    _write(folder(home) / "fence", f"{os.getpid()} {expires} {migration_id}\n".encode("ascii"))


def lower_fence(home: Path, migration_id: str) -> bool:
    """Remove this migration's fence; another migration's fence is left alone."""
    fence = read_fence(home)
    if fence is None or fence["migrationId"] != migration_id:
        return False
    (folder(home) / "fence").unlink(missing_ok=True)
    _clear_waiters(home)
    # A migration that stopped before copying leaves no trace of its fence.
    for empty in (folder(home) / "fence-waiters", folder(home)):
        try:
            empty.rmdir()
        except OSError:
            pass
    return True


def read_fence(home: Path) -> dict[str, Any] | None:
    try:
        parts = (folder(home) / "fence").read_text("ascii").split()
    except (OSError, UnicodeError):
        return None
    if len(parts) != 3 or not parts[0].isdigit() or not parts[1].isdigit():
        return None
    return {"pid": int(parts[0]), "expiresAt": int(parts[1]), "migrationId": parts[2]}


def _alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return bool(ctypes.get_last_error() == 5)  # access denied: it exists
        try:
            code = ctypes.c_ulong()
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


def fence_active(home: Path, now: float | None = None) -> bool:
    fence = read_fence(home)
    return (
        fence is not None and (time.time() if now is None else now) < fence["expiresAt"]
        and _alive(fence["pid"])
    )


def waiters(home: Path) -> set[int]:
    """Processes registered as waiting for the fence; read-only."""
    try:
        names = os.listdir(folder(home) / "fence-waiters")
    except OSError:
        return set()
    return {int(name) for name in names if name.isdigit()}


def wait_for_fence(home: Path, timeout: float = FENCE_WAIT_SECONDS,
                   interval: float = 0.25) -> bool:
    """Wait, registered as a waiter, until no fence is active; ``False`` on timeout.

    The fence's own migration (``FENCE_OWNER_ENV``) never waits for it.
    """
    if not fence_active(home):
        return True
    fence = read_fence(home)
    if fence is not None and os.environ.get(FENCE_OWNER_ENV) == fence["migrationId"]:
        return True
    marker = folder(home) / "fence-waiters" / str(os.getpid())
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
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
        marker.unlink(missing_ok=True)
