"""Reader for the marketplace overlay ownership ledger.

Packaged alongside ``knowledge_overlay.py`` in ``worktree-manager``'s standalone
``knowledge_composition`` assets so composition can identify generated marketplace
entries without importing the full ``agent_worktrees`` runtime.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any

from plugin_resolve import PROMOTED_MARKETPLACE_NAME

LEDGER_FILE_NAME = "promoted-footprint-overlays.json"
LEDGER_SCHEMA = "copilot-extensions.promoted-footprint-overlays"
LEDGER_VERSION = 1

_READ_RETRY_ATTEMPTS = 5
_READ_RETRY_SLEEP_SECONDS = 0.02
_LOCK_POLL_SLEEP_SECONDS = 0.05
_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.RLock] = {}
_THREAD_LOCK_STATE = threading.local()


class PromotedFootprintOverlayError(RuntimeError):
    """Raised when a promoted-footprint settings overlay cannot be safely managed."""


def default_suite_root() -> Path:
    """Return the default suite state root (strictly outside ``~/.copilot``)."""
    return Path.home() / ".copilot-extensions"


def _effective_default_suite_root() -> Path:
    if __package__:
        sibling = sys.modules.get(f"{__package__}.promoted_footprint_overlay")
        resolver = getattr(sibling, "default_suite_root", None)
        if callable(resolver):
            resolved = resolver()
            if isinstance(resolved, Path):
                return resolved
    return default_suite_root()


def ledger_path(suite_root: Path | None = None) -> Path:
    """Return the ownership ledger path under ``~/.copilot-extensions/agent-worktrees``."""
    base = _effective_default_suite_root() if suite_root is None else Path(suite_root)
    return base / "agent-worktrees" / LEDGER_FILE_NAME


def _normalize_key(path: Path) -> str:
    return os.path.normcase(os.path.normpath(str(path.resolve())))


def redirect_key_prefix(settings_path: Path) -> str:
    # Legacy keys are absolute paths. Quote the path to delimit it from the alias.
    return f"redirect:{json.dumps(_normalize_key(settings_path))}:"


def redirect_records(
    entries: Mapping[str, dict[str, Any]], prefix: str,
) -> dict[str, dict[str, Any]]:
    return {
        key[len(prefix):]: record
        for key, record in entries.items()
        if key.startswith(prefix) and record.get("marketplace") == key[len(prefix):]
    }


class OverlayLedgerSnapshot(dict[str, dict[str, Any]]):
    """Shared sweep snapshot with per-checkout redirect receipts indexed once."""

    def __init__(self, entries: Mapping[str, dict[str, Any]]) -> None:
        super().__init__(entries)
        self.redirects: dict[str, dict[str, dict[str, Any]]] = {}
        decoder = json.JSONDecoder()
        start = len("redirect:")
        for key, record in entries.items():
            if not key.startswith('redirect:"'):
                continue
            try:
                _, end = decoder.raw_decode(key, start)
            except ValueError:
                continue
            alias = key[end + 1:]
            if key[end:end + 1] == ":" and record.get("marketplace") == alias:
                self.redirects.setdefault(key[:end + 1], {})[alias] = record


def _check_ordinary_file(path: Path) -> None:
    for candidate in reversed((path, *path.parents)):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise PromotedFootprintOverlayError(
                f"Refusing linked overlay ledger path: {candidate}"
            )


def _path_rlock(path: Path) -> threading.RLock:
    key = os.path.normcase(os.path.abspath(str(path)))
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


def _thread_sidecar_counts() -> dict[str, int]:
    counts: dict[str, int] | None = getattr(_THREAD_LOCK_STATE, "counts", None)
    if counts is None:
        counts = {}
        _THREAD_LOCK_STATE.counts = counts
    return counts


def _try_lock_fd(fd: int) -> str | None:
    if sys.platform == "win32":
        import msvcrt

        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return "windows"
        except OSError:
            return None
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return "posix"
    except (OSError, BlockingIOError):
        return None


def _unlock_fd(fd: int, backend: str) -> None:
    if backend == "windows" and sys.platform == "win32":
        import msvcrt

        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    elif backend == "posix" and sys.platform != "win32":
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass


@contextmanager
def _standalone_sidecar_lock(path: Path, *, timeout: float = 10.0) -> Iterator[None]:
    """Acquire the same ``.lock`` sidecar as ``tracking._RecordLock``."""
    lock_path = path.with_suffix(".lock")
    _check_ordinary_file(lock_path)
    key = os.path.normcase(os.path.abspath(str(path)))
    plock = _path_rlock(path)
    if not plock.acquire(timeout=max(0.0, timeout)):
        raise TimeoutError(f"timed out acquiring in-process lock {path}")
    counts = _thread_sidecar_counts()
    fd: int | None = None
    held: str | None = None
    nested = False
    try:
        if counts.get(key, 0) > 0:
            counts[key] += 1
            nested = True
            yield
            return
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            held = _try_lock_fd(fd)
            if held is not None:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(f"timed out acquiring cross-process lock {lock_path}")
            time.sleep(_LOCK_POLL_SLEEP_SECONDS)
        counts[key] = counts.get(key, 0) + 1
        yield
    finally:
        if nested:
            depth = counts.get(key, 0)
            if depth <= 1:
                counts.pop(key, None)
            else:
                counts[key] = depth - 1
        elif fd is not None:
            try:
                if held is not None:
                    _unlock_fd(fd, held)
                os.close(fd)
            finally:
                if held is not None:
                    depth = counts.get(key, 0)
                    if depth <= 1:
                        counts.pop(key, None)
                    else:
                        counts[key] = depth - 1
        plock.release()


def _default_lock(path: Path) -> AbstractContextManager[Any]:
    if __package__:
        sibling = sys.modules.get(f"{__package__}.promoted_footprint_overlay")
        factory = getattr(sibling, "_default_ledger_lock", None)
        if callable(factory):
            return factory(path)  # type: ignore[no-any-return]
    return _standalone_sidecar_lock(path, timeout=10.0)


def _read_text_with_replace_retry(path: Path) -> str | None:
    for attempt in range(_READ_RETRY_ATTEMPTS):
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except PermissionError:
            if attempt + 1 >= _READ_RETRY_ATTEMPTS:
                raise
            time.sleep(_READ_RETRY_SLEEP_SECONDS)
    return None


def _load_ledger_unlocked(path: Path) -> dict[str, dict[str, Any]]:
    from . import knowledge_overlay as overlay

    _check_ordinary_file(path)
    if not path.is_file():
        return {}
    try:
        raw = _read_text_with_replace_retry(path)
        if raw is None:
            return {}
        parsed = json.loads(raw, object_pairs_hook=overlay.unique_json_object)
    except (OSError, ValueError) as exc:
        raise PromotedFootprintOverlayError(
            f"Cannot read promoted-footprint overlay ledger {path}: {exc}"
        ) from exc
    if (
        not isinstance(parsed, dict)
        or parsed.get("schema") != LEDGER_SCHEMA
        or parsed.get("version") != LEDGER_VERSION
        or not isinstance(parsed.get("entries"), dict)
    ):
        raise PromotedFootprintOverlayError(
            f"Unsupported promoted-footprint overlay ledger format: {path}"
        )
    entries: dict[str, dict[str, Any]] = {}
    for key, value in parsed["entries"].items():
        if isinstance(key, str) and isinstance(value, dict):
            entries[key] = dict(value)
    return entries


def matching_redirect_receipts(
    settings_path: Path, marketplaces: dict[str, Any],
) -> set[str]:
    """Identify exact redirected values so they are not exported as personal settings."""
    from .knowledge_overlay import same_json_value

    if not marketplaces:
        return set()
    path = ledger_path()
    if not os.path.lexists(path):
        return set()
    records = redirect_records(_load_ledger_unlocked(path), redirect_key_prefix(settings_path))
    return {
        alias
        for alias, receipt in records.items()
        if alias in marketplaces and same_json_value(marketplaces[alias], receipt.get("value"))
    }


def is_ledger_owned_marketplace(
    settings_local_path: Path,
    marketplace: str,
    current_value: Any,
    *,
    suite_root: Path | None = None,
    lock_factory: Callable[[Path], AbstractContextManager[Any]] | None = None,
) -> bool:
    """True when ``settings_local_path``'s ``marketplace`` entry matches our ledger record."""
    if marketplace != PROMOTED_MARKETPLACE_NAME or current_value is None:
        return False
    from . import knowledge_overlay as overlay

    path = ledger_path(suite_root)
    try:
        if not path.is_file():
            return False
        lock_cm: AbstractContextManager[Any] = (
            lock_factory(path) if lock_factory is not None else _default_lock(path)
        )
        with lock_cm:
            entries = _load_ledger_unlocked(path)
    except (OSError, TimeoutError, PromotedFootprintOverlayError):
        return False
    record = entries.get(_normalize_key(settings_local_path))
    if not isinstance(record, dict) or record.get("marketplace") != marketplace:
        return False
    return overlay.same_json_value(current_value, record.get("value"))
