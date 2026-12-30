"""Scoped ``git fetch`` timeout backoff, reuse, and single-flight coordination.

Separated from :mod:`git_classification_memo` to keep both modules compact and
lock-ordered: ``_fetch_lock`` only guards in-memory fetch coordination state
and is never held while calling filesystem/ref helpers in
:mod:`git_classification_memo` or while spawning Git subprocesses.
"""

from __future__ import annotations

import collections
import contextlib
import contextvars
import dataclasses
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from . import push_timeout

#: Backoff window after a timed-out ``git fetch`` inside background status sweeps.
FETCH_BACKOFF_SECONDS = 300.0
_MAX_ENTRIES = 4096

Key = tuple[Any, ...]
FetchKey = tuple[str, str, str]
WriteKey = tuple[str, str, str]

_INCLUDE_SECTION = re.compile(r"\[\s*include(?:if\b|[^\]\n]*\])", re.IGNORECASE)


@dataclasses.dataclass(frozen=True)
class ScopedFetchOutcome:
    """Result of running or joining a scoped ``git fetch`` for one classification."""

    fetch_failed: bool
    shared_attempt: bool
    wait_expired: bool = False


class _SweepBucket:
    """Hashable per-scope container for sweep-local satisfied fetch keys."""

    __slots__ = ("entries",)

    def __init__(self) -> None:
        self.entries: dict[FetchKey, str | None] = {}


@dataclasses.dataclass
class _InflightFetch:
    event: threading.Event
    fetch_key: FetchKey
    write_key: WriteKey
    sweep_bucket: _SweepBucket | None
    outcome: str = "aborted"


_fetch_lock = threading.Lock()
_fetch_backoff: collections.OrderedDict[FetchKey, float] = collections.OrderedDict()
# FetchKey -> (recorded_monotonic, normalized_common_dir, ref_and_config_fingerprint)
_recent_fetches: collections.OrderedDict[FetchKey, tuple[float, str, Key]] = collections.OrderedDict()
_inflight_fetches: dict[WriteKey, _InflightFetch] = {}
_pending_cleanup: dict[WriteKey, push_timeout.ObservationCleanupError] = {}
_active_sweep_buckets: set[_SweepBucket] = set()
_recent_generation: int = 0

_FETCH_BACKOFF_ACTIVE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "fetch_backoff_active", default=False,
)
_SWEEP_FETCHED: contextvars.ContextVar[_SweepBucket | None] = contextvars.ContextVar(
    "sweep_fetched_keys", default=None,
)
_FETCH_REUSE_SECONDS: contextvars.ContextVar[float] = contextvars.ContextVar(
    "fetch_reuse_seconds", default=0.0,
)


def _memo() -> Any:
    from . import git_classification_memo

    return git_classification_memo


@contextlib.contextmanager
def fetch_backoff_scope(*, reuse_seconds: float = 0.0) -> Iterator[None]:
    """Allow timed-out ``git fetch`` probes to back off and deduplicate sibling
    linked-worktree fetches sharing a repository common dir inside background sweeps.

    When ``reuse_seconds > 0``, a successful fetch for the same ``FetchKey``
    recorded within that window also satisfies sibling worktrees across staggered
    sweep ticks; explicit forced refreshes run outside this scope and always fetch.
    """
    token = _FETCH_BACKOFF_ACTIVE.set(True)
    reuse_token = _FETCH_REUSE_SECONDS.set(max(0.0, float(reuse_seconds)))
    existing = _SWEEP_FETCHED.get()
    created: _SweepBucket | None = None
    fetched_token: contextvars.Token[_SweepBucket | None] | None = None
    if existing is None:
        created = _SweepBucket()
        with _fetch_lock:
            _active_sweep_buckets.add(created)
        fetched_token = _SWEEP_FETCHED.set(created)
    try:
        yield
    finally:
        if fetched_token is not None:
            _SWEEP_FETCHED.reset(fetched_token)
        if created is not None:
            with _fetch_lock:
                _active_sweep_buckets.discard(created)
        _FETCH_REUSE_SECONDS.reset(reuse_token)
        _FETCH_BACKOFF_ACTIVE.reset(token)


def fetch_backoff_active() -> bool:
    """Whether the current execution scope admits ``git fetch`` timeout backoff."""
    return _FETCH_BACKOFF_ACTIVE.get()


def fetch_scope_key(path: Path, remote: str, default_branch: str) -> FetchKey:
    """Key ``git fetch`` backoff and sweep deduplication by shared git common dir
    when per-worktree ``config.worktree`` cannot override remote configuration."""
    memo = _memo()
    dirs = memo._git_dirs(path) if memo._inherited_config() is not None else None
    scope_path: Path = path
    if dirs is not None:
        git_dir, common = dirs
        try:
            has_worktree_config = (git_dir / "config.worktree").exists()
        except OSError:
            has_worktree_config = True
        if not has_worktree_config:
            scope_path = common
    scope = os.path.normcase(os.path.normpath(str(scope_path)))
    return (scope, remote, default_branch)


def _canonical_dir(target: Path) -> str:
    """Resolve relative paths, symlinks, and junctions to one canonical directory key."""
    try:
        resolved = Path(os.path.realpath(str(target)))
    except OSError:
        resolved = target
    return os.path.normcase(os.path.normpath(str(resolved)))


def fetch_write_key(path: Path, remote: str, default_branch: str) -> WriteKey:
    """Key in-flight ``git fetch`` write serialization by canonical shared git common dir.

    Two checkouts sharing one common dir update the same ``refs/remotes/*``
    namespace even when one has a per-worktree ``config.worktree`` override or
    is addressed via a relative path, symlink, or junction, so they must
    serialize writes while keeping reuse keys separate.
    """
    memo = _memo()
    dirs = memo._git_dirs(path) if memo._inherited_config() is not None else None
    target = dirs[1] if dirs is not None else path
    return (_canonical_dir(target), remote, default_branch)


def _fetch_backed_off_locked(fetch_key: FetchKey, now: float) -> bool:
    recorded = _fetch_backoff.get(fetch_key)
    if recorded is None:
        return False
    if now - recorded >= FETCH_BACKOFF_SECONDS:
        del _fetch_backoff[fetch_key]
        return False
    _fetch_backoff.move_to_end(fetch_key)
    return True


def note_fetch_timeout(fetch_key: FetchKey | None) -> None:
    """Record a ``git fetch`` timeout so background status sweeps back off."""
    global _recent_generation
    if fetch_key is None:
        return
    with _fetch_lock:
        if _recent_fetches.pop(fetch_key, None) is not None:
            _recent_generation += 1
        _fetch_backoff[fetch_key] = time.monotonic()
        _fetch_backoff.move_to_end(fetch_key)
        while len(_fetch_backoff) > _MAX_ENTRIES:
            _fetch_backoff.popitem(last=False)


def fetch_backed_off(fetch_key: FetchKey | None) -> bool:
    """Whether ``fetch_key`` recently timed out a ``git fetch`` probe."""
    if fetch_key is None:
        return False
    now = time.monotonic()
    with _fetch_lock:
        return _fetch_backed_off_locked(fetch_key, now)


def _config_has_untracked_include(path: Path, stamp: Any) -> bool:
    """True when an existing Git config file contains ``include``/``includeIf`` or cannot be read."""
    if stamp is None:
        return False
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True
    return any(
        _INCLUDE_SECTION.search(line) is not None
        for line in text.splitlines()
        if not line.lstrip().startswith(("#", ";"))
    )


def _inherited_has_include(inherited: tuple[tuple[str, str], ...]) -> bool:
    for name, value in inherited:
        lower = value.lower()
        if name == "GIT_CONFIG_PARAMETERS" and "include" in lower:
            return True
        if name.startswith("GIT_CONFIG_KEY_") and lower.startswith(("include.", "includeif.")):
            return True
    return False


def _fetch_config_snapshot(worktree_path: str | None) -> Key | None:
    """Snapshot config stamps and inherited config independent of ``upstream_ref``."""
    if not worktree_path:
        return None
    memo = _memo()
    inherited = memo._inherited_config()
    if inherited is None:
        return None
    dirs = memo._git_dirs(Path(worktree_path))
    if dirs is None:
        return None
    git_dir, common = dirs
    try:
        home = Path.home()
    except RuntimeError:
        return None
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "git"
    config_files = (
        common / "config",
        git_dir / "config.worktree",
        xdg / "config",
        Path(os.environ.get("GIT_CONFIG_GLOBAL") or home / ".gitconfig"),
    )
    return (inherited, tuple(memo._stamp(target) for target in config_files))


def _fetch_context(
    worktree_path: str | None, remote: str, default_branch: str,
) -> tuple[str, Key] | None:
    """Return ``(normalized_common_dir, fingerprint)`` for the shared remote ref and config."""
    if not worktree_path:
        return None
    memo = _memo()
    inherited = memo._inherited_config()
    if inherited is None or _inherited_has_include(inherited):
        return None
    dirs = memo._git_dirs(Path(worktree_path))
    if dirs is None:
        return None
    git_dir, common = dirs
    if (common / "reftable").exists():
        return None
    try:
        home = Path.home()
    except RuntimeError:
        return None
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "git"
    config_files = (
        common / "config",
        git_dir / "config.worktree",
        xdg / "config",
        Path(os.environ.get("GIT_CONFIG_GLOBAL") or home / ".gitconfig"),
    )
    config_stamps = tuple(memo._stamp(target) for target in config_files)
    if any(
        _config_has_untracked_include(target, stamp)
        for target, stamp in zip(config_files, config_stamps, strict=True)
    ):
        return None
    packed_entry = memo._packed_refs_entry(common)
    if packed_entry is None:
        return None
    upstream_ref = memo._resolve(f"{remote}/{default_branch}", git_dir, common, packed_entry[0])
    if upstream_ref is None:
        return None
    common_key = _canonical_dir(common)
    return common_key, (inherited, config_stamps, upstream_ref)


def _check_recent_fetch_locked(
    fetch_key: FetchKey,
    *,
    now: float,
    reuse_seconds: float,
    sampled_ctx: tuple[str, Key] | None,
    sampled_gen: int,
) -> str:
    """Check ``_recent_fetches`` under ``_fetch_lock``.

    Returns ``"hit"``, ``"miss"``, or ``"retry"`` (when a fresh entry arrived
    concurrently after ``sampled_ctx`` was read outside the lock).
    """
    global _recent_generation
    entry = _recent_fetches.get(fetch_key)
    if entry is None:
        return "miss"
    recorded, stored_common, stored_fp = entry
    if not (0.0 <= now - recorded < reuse_seconds):
        _recent_fetches.pop(fetch_key, None)
        _recent_generation += 1
        return "miss"
    if sampled_gen != _recent_generation:
        return "retry"
    if sampled_ctx is None:
        return "miss"
    current_common, current_fp = sampled_ctx
    if stored_common != current_common or stored_fp != current_fp:
        _recent_fetches.pop(fetch_key, None)
        _recent_generation += 1
        return "miss"
    _recent_fetches.move_to_end(fetch_key)
    return "hit"


def fetch_satisfied_in_scope(
    fetch_key: FetchKey | None, *, worktree_path: str | None = None,
) -> bool:
    """Whether ``fetch_key`` already succeeded in this sweep or its reuse window."""
    if fetch_key is None:
        return False
    bucket = _SWEEP_FETCHED.get()
    reuse_seconds = _FETCH_REUSE_SECONDS.get()
    for _ in range(2):
        with _fetch_lock:
            if bucket is not None and fetch_key in bucket.entries:
                return True
            if reuse_seconds <= 0.0 or fetch_key not in _recent_fetches:
                return False
            sampled_gen = _recent_generation
        sampled_ctx = _fetch_context(worktree_path, fetch_key[1], fetch_key[2])
        if sampled_ctx is None:
            return False
        now = time.monotonic()
        with _fetch_lock:
            if bucket is not None and fetch_key in bucket.entries:
                return True
            status = _check_recent_fetch_locked(
                fetch_key,
                now=now,
                reuse_seconds=reuse_seconds,
                sampled_ctx=sampled_ctx,
                sampled_gen=sampled_gen,
            )
            if status == "hit":
                return True
            if status == "miss":
                return False
    return False


def _evict_conflicting_locked(fetch_key: FetchKey, common_key: str) -> None:
    global _recent_generation
    # A conflicting sibling (e.g. different config.worktree remote) shares the
    # repository's refs/remotes/* namespace; evict other keys across all active
    # sweep buckets and the cross-tick reuse cache.
    for active_bucket in _active_sweep_buckets:
        for other in [
            k for k, v in active_bucket.entries.items()
            if k != fetch_key and k[1] == fetch_key[1] and k[2] == fetch_key[2]
            and v == common_key
        ]:
            active_bucket.entries.pop(other, None)
    evicted_recent = False
    for other in [
        k for k, v in _recent_fetches.items()
        if k != fetch_key and k[1] == fetch_key[1] and k[2] == fetch_key[2]
        and v[1] == common_key
    ]:
        _recent_fetches.pop(other, None)
        evicted_recent = True
    if evicted_recent:
        _recent_generation += 1


def note_fetch_succeeded(
    fetch_key: FetchKey | None,
    *,
    worktree_path: str | None = None,
    publish_reusable: bool = True,
) -> None:
    """Record a successful fetch for this sweep and clear any prior backoff."""
    global _recent_generation
    memo = _memo()
    ctx = (
        _fetch_context(worktree_path, fetch_key[1], fetch_key[2])
        if fetch_key is not None and publish_reusable
        else None
    )
    common_key_opt: str | None = ctx[0] if ctx is not None else None
    if common_key_opt is None and worktree_path:
        dirs = memo._git_dirs(Path(worktree_path))
        if dirs is not None:
            common_key_opt = _canonical_dir(dirs[1])
    bucket = _SWEEP_FETCHED.get()
    now = time.monotonic()
    with _fetch_lock:
        if fetch_key is not None:
            _fetch_backoff.pop(fetch_key, None)
            if common_key_opt is not None:
                _evict_conflicting_locked(fetch_key, common_key_opt)
            if publish_reusable:
                if bucket is not None:
                    bucket.entries[fetch_key] = common_key_opt
                if ctx is not None:
                    common_key, fp = ctx
                    _recent_fetches[fetch_key] = (now, common_key, fp)
                    _recent_fetches.move_to_end(fetch_key)
                    while len(_recent_fetches) > _MAX_ENTRIES:
                        _recent_fetches.popitem(last=False)
                    _recent_generation += 1
                elif _recent_fetches.pop(fetch_key, None) is not None:
                    _recent_generation += 1
            else:
                if bucket is not None:
                    bucket.entries.pop(fetch_key, None)
                if _recent_fetches.pop(fetch_key, None) is not None:
                    _recent_generation += 1
        need_scan = worktree_path is not None and bool(_fetch_backoff)
    if not need_scan or worktree_path is None:
        return
    targets = _backoff_targets(worktree_path)
    with _fetch_lock:
        for key_entry in [entry for entry in _fetch_backoff if entry and entry[0] in targets]:
            _fetch_backoff.pop(key_entry, None)


def _backoff_targets(worktree_path: str) -> set[str]:
    memo = _memo()
    targets = {worktree_path, os.path.normcase(os.path.normpath(worktree_path))}
    dirs = memo._git_dirs(Path(worktree_path)) if memo._inherited_config() is not None else None
    if dirs is not None:
        git_dir, common = dirs
        try:
            has_worktree_config = (git_dir / "config.worktree").exists()
        except OSError:
            has_worktree_config = True
        if not has_worktree_config:
            targets.add(os.path.normcase(os.path.normpath(str(common))))
    return targets


def clear_fetch_backoff(worktree_path: str | None = None) -> None:
    """Forget fetch timeout backoff globally or for one explicitly refreshed checkout."""
    if worktree_path is None:
        with _fetch_lock:
            _fetch_backoff.clear()
        return
    with _fetch_lock:
        if not _fetch_backoff:
            return
    targets = _backoff_targets(worktree_path)
    with _fetch_lock:
        for key_entry in [entry for entry in _fetch_backoff if entry and entry[0] in targets]:
            _fetch_backoff.pop(key_entry, None)


def _try_clear_pending_cleanup(
    write_key: WriteKey,
) -> push_timeout.ObservationCleanupError | None:
    """Return an unsettled cleanup error for ``write_key``, or ``None`` once settled."""
    with _fetch_lock:
        pending = _pending_cleanup.get(write_key)
    if pending is None:
        return None
    if getattr(pending, "_settled", False):
        with _fetch_lock:
            if _pending_cleanup.get(write_key) is pending:
                del _pending_cleanup[write_key]
        return None
    try:
        settled = pending.try_settle() is True
    except Exception:
        settled = False
    if settled:
        with _fetch_lock:
            if _pending_cleanup.get(write_key) is pending:
                del _pending_cleanup[write_key]
        return None
    return pending


def clear() -> None:
    """Clear fetch backoff and reuse caches without removing live or unsettled reservations."""
    global _recent_generation
    with _fetch_lock:
        _fetch_backoff.clear()
        _recent_fetches.clear()
        for key_entry in [
            k for k, err in _pending_cleanup.items() if getattr(err, "_settled", False)
        ]:
            _pending_cleanup.pop(key_entry, None)
        for active_bucket in _active_sweep_buckets:
            active_bucket.entries.clear()
        _recent_generation += 1


def run_scoped_fetch(
    path: Path,
    remote: str,
    default_branch: str,
    *,
    run_fetch: Callable[[], subprocess.CompletedProcess[str]],
    fetch_started: Callable[[], bool],
    wait_deadline: float | None = None,
    default_wait_timeout: float = 15.0,
) -> ScopedFetchOutcome:
    """Run ``git fetch`` with single-flight coordination inside ``fetch_backoff_scope``.

    Outside ``fetch_backoff_scope`` (explicit / forced refreshes), runs
    ``run_fetch`` directly and still invalidates conflicting sibling reuse
    entries on success. Inside ``fetch_backoff_scope``, serializes concurrent
    writers by canonical shared common dir while keeping reuse/backoff keyed
    by ``FetchKey`` and bounding waiter waits by ``wait_deadline``.
    """
    worktree_path = str(path)
    if not fetch_backoff_active():
        fetch_key = fetch_scope_key(path, remote, default_branch)
        fetch_r = run_fetch()
        if fetch_r.returncode == 0:
            note_fetch_succeeded(fetch_key, worktree_path=worktree_path)
            return ScopedFetchOutcome(fetch_failed=False, shared_attempt=False)
        return ScopedFetchOutcome(fetch_failed=True, shared_attempt=False)

    deadline_at = (
        wait_deadline if wait_deadline is not None else time.monotonic() + default_wait_timeout
    )
    bucket = _SWEEP_FETCHED.get()
    reuse_seconds = _FETCH_REUSE_SECONDS.get()

    while True:
        fetch_key = fetch_scope_key(path, remote, default_branch)
        write_key = fetch_write_key(path, remote, default_branch)

        now = time.monotonic()
        with _fetch_lock:
            if write_key not in _pending_cleanup:
                if _fetch_backed_off_locked(fetch_key, now):
                    return ScopedFetchOutcome(fetch_failed=True, shared_attempt=True)
                if bucket is not None and fetch_key in bucket.entries:
                    return ScopedFetchOutcome(fetch_failed=False, shared_attempt=True)
            has_recent = (
                write_key not in _pending_cleanup
                and reuse_seconds > 0.0
                and fetch_key in _recent_fetches
            )
            sampled_gen = _recent_generation if has_recent else -1

        if _try_clear_pending_cleanup(write_key) is not None:
            return ScopedFetchOutcome(fetch_failed=True, shared_attempt=True)

        sampled_ctx: tuple[str, Key] | None = None
        if has_recent:
            sampled_ctx = _fetch_context(worktree_path, remote, default_branch)

        now = time.monotonic()
        is_leader = False
        flight: _InflightFetch | None = None
        retry_check = False
        with _fetch_lock:
            if _fetch_backed_off_locked(fetch_key, now):
                return ScopedFetchOutcome(fetch_failed=True, shared_attempt=True)
            if bucket is not None and fetch_key in bucket.entries:
                return ScopedFetchOutcome(fetch_failed=False, shared_attempt=True)
            if reuse_seconds > 0.0 and fetch_key in _recent_fetches:
                if sampled_gen == -1:
                    retry_check = True
                else:
                    recent_status = _check_recent_fetch_locked(
                        fetch_key,
                        now=now,
                        reuse_seconds=reuse_seconds,
                        sampled_ctx=sampled_ctx,
                        sampled_gen=sampled_gen,
                    )
                    if recent_status == "hit":
                        return ScopedFetchOutcome(fetch_failed=False, shared_attempt=True)
                    if recent_status == "retry":
                        retry_check = True
            if not retry_check:
                if write_key in _pending_cleanup:
                    retry_check = True
                else:
                    existing = _inflight_fetches.get(write_key)
                    if existing is None:
                        flight = _InflightFetch(
                            event=threading.Event(),
                            fetch_key=fetch_key,
                            write_key=write_key,
                            sweep_bucket=bucket,
                        )
                        _inflight_fetches[write_key] = flight
                        is_leader = True
                    else:
                        flight = existing

        if retry_check:
            continue

        assert flight is not None
        if not is_leader:
            remaining = deadline_at - time.monotonic()
            if remaining <= 0.0 or not flight.event.wait(timeout=remaining):
                return ScopedFetchOutcome(
                    fetch_failed=True, shared_attempt=True, wait_expired=True,
                )
            with _fetch_lock:
                outcome = flight.outcome
            if outcome == "aborted":
                continue
            if outcome == "cleanup_pending":
                return ScopedFetchOutcome(fetch_failed=True, shared_attempt=True)
            after_key = fetch_scope_key(path, remote, default_branch)
            if flight.fetch_key != after_key:
                continue
            if outcome in ("timeout", "failed"):
                return ScopedFetchOutcome(fetch_failed=True, shared_attempt=True)
            if outcome == "succeeded":
                if bucket is not None and bucket is flight.sweep_bucket:
                    with _fetch_lock:
                        if after_key in bucket.entries:
                            return ScopedFetchOutcome(fetch_failed=False, shared_attempt=True)
                continue
            continue

        pre_config = _fetch_config_snapshot(worktree_path)
        leader_outcome = "aborted"
        cleanup_error: push_timeout.ObservationCleanupError | None = None
        try:
            fetch_r = run_fetch()
            if fetch_r.returncode == 0:
                post_key = fetch_scope_key(path, remote, default_branch)
                post_config = _fetch_config_snapshot(worktree_path)
                config_stable = (
                    post_key == fetch_key
                    and pre_config is not None
                    and post_config == pre_config
                )
                note_fetch_succeeded(
                    post_key, worktree_path=worktree_path, publish_reusable=config_stable,
                )
                leader_outcome = "succeeded"
                return ScopedFetchOutcome(fetch_failed=False, shared_attempt=False)
            leader_outcome = "failed"
            return ScopedFetchOutcome(fetch_failed=True, shared_attempt=False)
        except subprocess.TimeoutExpired:
            if fetch_started():
                note_fetch_timeout(fetch_key)
                leader_outcome = "timeout"
            else:
                leader_outcome = "aborted"
            raise
        except BaseException as exc:
            if isinstance(exc, push_timeout.ObservationCleanupError):
                leader_outcome = "cleanup_pending"
                cleanup_error = exc
            elif fetch_started():
                leader_outcome = "failed"
            else:
                leader_outcome = "aborted"
            raise
        finally:
            with _fetch_lock:
                flight.outcome = leader_outcome
                if cleanup_error is not None and not getattr(cleanup_error, "_settled", False):
                    _pending_cleanup[write_key] = cleanup_error
                if _inflight_fetches.get(write_key) is flight:
                    del _inflight_fetches[write_key]
            flight.event.set()
