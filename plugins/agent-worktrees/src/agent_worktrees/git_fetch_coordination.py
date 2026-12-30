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
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from . import git_repository_environment, push_timeout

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
    reusable_wave: bool = False
    wave_eligible: bool = False
    config_snapshot: Key | None = None
    pre_config_snapshot: Key | None = None
    completed_seq: int = 0


_fetch_lock = threading.Lock()
_fetch_backoff: collections.OrderedDict[FetchKey, float] = collections.OrderedDict()
# FetchKey -> (recorded_monotonic, normalized_common_dir, ref_and_config_fingerprint)
_recent_fetches: collections.OrderedDict[FetchKey, tuple[float, str, Key]] = collections.OrderedDict()
_inflight_fetches: dict[WriteKey, _InflightFetch] = {}
_pending_cleanup: dict[WriteKey, push_timeout.ObservationCleanupError] = {}
_settling_cleanup: set[int] = set()
_write_seq: dict[WriteKey, int] = {}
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


def _env_value(name: str) -> str:
    if os.name == "nt":
        upper = name.upper()
        for key_name, value in os.environ.items():
            if key_name.upper() == upper:
                return value
        return ""
    return os.environ.get(name, "")


def _effective_write_common_dir(path: Path) -> Path:
    """Resolve the canonical repository common dir Git will fetch into, independent of cache eligibility."""
    memo = _memo()
    if not git_repository_environment.identity_scoped():
        raw_git_dir = _env_value("GIT_DIR").strip()
        raw_common = _env_value("GIT_COMMON_DIR").strip()
        if raw_git_dir:
            git_dir = Path(raw_git_dir)
            if not git_dir.is_absolute():
                git_dir = path / git_dir
            if raw_common:
                common = Path(raw_common)
                return common if common.is_absolute() else (path / common)
            try:
                shared = (git_dir / "commondir").read_text(encoding="utf-8").strip(" \t\r\n")
            except (OSError, UnicodeDecodeError):
                shared = ""
            if shared:
                shared_path = Path(shared)
                return shared_path if shared_path.is_absolute() else (git_dir / shared_path)
            return git_dir
        if raw_common:
            common = Path(raw_common)
            return common if common.is_absolute() else (path / common)
    dirs = memo._git_dirs(path)
    return dirs[1] if dirs is not None else path


def fetch_write_key(path: Path, remote: str, default_branch: str) -> WriteKey:
    """Key in-flight ``git fetch`` write serialization by effective shared git common dir.

    Two checkouts sharing one effective fetch destination update the same
    ``refs/remotes/*`` namespace even when one has a per-worktree
    ``config.worktree`` override, is addressed via a relative path/symlink, or
    runs with inherited Git environment selectors that disable memoization, so
    they must serialize writes while keeping reuse keys separate.
    """
    return (_canonical_dir(_effective_write_common_dir(path)), remote, default_branch)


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


def _config_files_for_fetch(git_dir: Path, common: Path) -> tuple[Path, ...] | None:
    """Return every Git config file that can select remotes, including system config."""
    try:
        home = Path.home()
    except RuntimeError:
        return None
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "git"
    files: list[Path] = [
        common / "config",
        git_dir / "config.worktree",
        xdg / "config",
        Path(os.environ.get("GIT_CONFIG_GLOBAL") or home / ".gitconfig"),
    ]
    nosystem = _env_value("GIT_CONFIG_NOSYSTEM").strip().lower()
    if nosystem not in ("1", "true", "yes", "on"):
        sys_cfg = _env_value("GIT_CONFIG_SYSTEM").strip()
        if sys_cfg:
            files.append(Path(sys_cfg))
        elif os.name != "nt":
            files.append(Path("/etc/gitconfig"))
        else:
            program_data = _env_value("PROGRAMDATA").strip()
            if program_data:
                files.append(Path(program_data) / "Git" / "config")
            git_exe = shutil.which("git")
            if git_exe:
                try:
                    exe_dir = Path(os.path.realpath(git_exe)).parent
                except OSError:
                    exe_dir = Path(git_exe).parent
                for candidate in (
                    exe_dir.parent / "etc" / "gitconfig",
                    exe_dir.parent.parent / "etc" / "gitconfig",
                ):
                    if candidate not in files:
                        files.append(candidate)
    explicit_cfg = _env_value("GIT_CONFIG").strip()
    if explicit_cfg:
        files.append(Path(explicit_cfg))
    return tuple(files)


def _fetch_config_snapshot(worktree_path: str | None) -> tuple[Key, bool] | None:
    """Return ``(config_snapshot, has_untracked_include)`` independent of ``upstream_ref``."""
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
    config_files = _config_files_for_fetch(git_dir, common)
    if config_files is None:
        return None
    stamps = tuple(memo._stamp(target) for target in config_files)
    has_include = _inherited_has_include(inherited) or any(
        _config_has_untracked_include(target, stamp)
        for target, stamp in zip(config_files, stamps, strict=True)
    )
    return (inherited, stamps), has_include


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
    config_files = _config_files_for_fetch(git_dir, common)
    if config_files is None:
        return None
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
    ctx = (
        _fetch_context(worktree_path, fetch_key[1], fetch_key[2])
        if fetch_key is not None and publish_reusable
        else None
    )
    common_key_opt: str | None = ctx[0] if ctx is not None else None
    if common_key_opt is None and worktree_path:
        common_key_opt = _canonical_dir(_effective_write_common_dir(Path(worktree_path)))
    bucket = _SWEEP_FETCHED.get()
    now = time.monotonic()
    with _fetch_lock:
        if fetch_key is not None:
            _fetch_backoff.pop(fetch_key, None)
            if common_key_opt is not None:
                _evict_conflicting_locked(fetch_key, common_key_opt)
                wk: WriteKey = (common_key_opt, fetch_key[1], fetch_key[2])
                _write_seq[wk] = _write_seq.get(wk, 0) + 1
            else:
                _write_seq[fetch_key] = _write_seq.get(fetch_key, 0) + 1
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
                for active_bucket in _active_sweep_buckets:
                    active_bucket.entries.pop(fetch_key, None)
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
    """Return an unsettled cleanup error for ``write_key``, or ``None`` once settled.

    Uses a per-error non-blocking guard (complementing ``ObservationCleanupError
    .try_settle()``'s own lock) so concurrent callers never invoke ``try_settle()``
    simultaneously on the same error and native cleanup runs outside ``_fetch_lock``.
    """
    with _fetch_lock:
        pending = _pending_cleanup.get(write_key)
        if pending is None:
            return None
        if getattr(pending, "_settled", False):
            del _pending_cleanup[write_key]
            return None
        err_id = id(pending)
        if err_id in _settling_cleanup:
            return pending
        _settling_cleanup.add(err_id)
    settled = False
    try:
        settled = pending.try_settle() is True
    except Exception:
        settled = False
    finally:
        with _fetch_lock:
            _settling_cleanup.discard(err_id)
            if settled and _pending_cleanup.get(write_key) is pending:
                del _pending_cleanup[write_key]
    return None if settled else pending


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


def _reserve_writer_locked(
    write_key: WriteKey, fetch_key: FetchKey, sweep_bucket: _SweepBucket | None,
) -> _InflightFetch:
    """Reserve ``write_key`` under ``_fetch_lock`` and invalidate conflicting cached reuse."""
    global _recent_generation
    _write_seq[write_key] = _write_seq.get(write_key, 0) + 1
    _evict_conflicting_locked(fetch_key, write_key[0])
    if sweep_bucket is None:
        # Forced refreshes overwrite the shared ref even for the same FetchKey.
        for active_bucket in _active_sweep_buckets:
            active_bucket.entries.pop(fetch_key, None)
        if _recent_fetches.pop(fetch_key, None) is not None:
            _recent_generation += 1
    flight = _InflightFetch(
        event=threading.Event(),
        fetch_key=fetch_key,
        write_key=write_key,
        sweep_bucket=sweep_bucket,
    )
    _inflight_fetches[write_key] = flight
    return flight


def _run_leader_fetch(
    flight: _InflightFetch,
    path: Path,
    remote: str,
    default_branch: str,
    *,
    run_fetch: Callable[[], subprocess.CompletedProcess[str]],
    fetch_started: Callable[[], bool],
    in_backoff_scope: bool,
) -> ScopedFetchOutcome:
    """Execute one reserved ``git fetch`` while keeping the ``WriteKey`` protected."""
    worktree_path = str(path)
    fetch_key = flight.fetch_key
    write_key = flight.write_key
    leader_outcome = "aborted"
    cleanup_error: push_timeout.ObservationCleanupError | None = None
    reusable_wave = False
    wave_eligible = False
    wave_config: Key | None = None
    pre_config: Key | None = None
    try:
        pre_snap = _fetch_config_snapshot(worktree_path)
        if pre_snap is not None and not pre_snap[1]:
            wave_eligible = True
            pre_config = pre_snap[0]
        fetch_r = run_fetch()
        if fetch_r.returncode == 0:
            post_key = fetch_scope_key(path, remote, default_branch)
            post_snap = _fetch_config_snapshot(worktree_path)
            config_stable = (
                post_key == fetch_key
                and pre_snap is not None
                and post_snap is not None
                and not pre_snap[1]
                and not post_snap[1]
                and post_snap[0] == pre_snap[0]
            )
            note_fetch_succeeded(
                post_key,
                worktree_path=worktree_path,
                publish_reusable=config_stable,
            )
            leader_outcome = "succeeded"
            if config_stable and post_snap is not None and not post_snap[1]:
                reusable_wave = True
                wave_config = post_snap[0]
            return ScopedFetchOutcome(fetch_failed=False, shared_attempt=False)
        leader_outcome = "failed"
        return ScopedFetchOutcome(fetch_failed=True, shared_attempt=False)
    except subprocess.TimeoutExpired:
        if fetch_started():
            if in_backoff_scope:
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
            flight.reusable_wave = reusable_wave
            flight.wave_eligible = wave_eligible
            flight.config_snapshot = wave_config
            flight.pre_config_snapshot = pre_config
            flight.completed_seq = _write_seq.get(write_key, 0)
            if cleanup_error is not None and not getattr(cleanup_error, "_settled", False):
                _pending_cleanup[write_key] = cleanup_error
            if _inflight_fetches.get(write_key) is flight:
                del _inflight_fetches[write_key]
        flight.event.set()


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
    """Run ``git fetch`` with single-flight coordination and shared ``WriteKey`` serialization.

    Outside ``fetch_backoff_scope`` (explicit / forced refreshes), still
    serializes on ``WriteKey`` and respects unsettled cleanup reservations so a
    forced refresh cannot race a scoped leader writing the same shared ref,
    while always performing its own real ``git fetch`` (never reusing backoff,
    sweep, or recent-fetch cache entries).
    """
    worktree_path = str(path)
    deadline_at = (
        wait_deadline if wait_deadline is not None else time.monotonic() + default_wait_timeout
    )
    if not fetch_backoff_active():
        while True:
            fetch_key = fetch_scope_key(path, remote, default_branch)
            write_key = fetch_write_key(path, remote, default_branch)
            if _try_clear_pending_cleanup(write_key) is not None:
                return ScopedFetchOutcome(fetch_failed=True, shared_attempt=False)
            is_leader = False
            flight: _InflightFetch | None = None
            retry_check = False
            with _fetch_lock:
                if write_key in _pending_cleanup:
                    retry_check = True
                else:
                    existing = _inflight_fetches.get(write_key)
                    if existing is None:
                        flight = _reserve_writer_locked(write_key, fetch_key, None)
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
                        fetch_failed=True, shared_attempt=False, wait_expired=True,
                    )
                continue
            return _run_leader_fetch(
                flight, path, remote, default_branch,
                run_fetch=run_fetch, fetch_started=fetch_started, in_backoff_scope=False,
            )

    bucket = _SWEEP_FETCHED.get()
    reuse_seconds = _FETCH_REUSE_SECONDS.get()

    while True:
        fetch_key = fetch_scope_key(path, remote, default_branch)
        write_key = fetch_write_key(path, remote, default_branch)

        now = time.monotonic()
        with _fetch_lock:
            writer_clear = (
                write_key not in _pending_cleanup and write_key not in _inflight_fetches
            )
            if writer_clear:
                if _fetch_backed_off_locked(fetch_key, now):
                    return ScopedFetchOutcome(fetch_failed=True, shared_attempt=True)
                if bucket is not None and fetch_key in bucket.entries:
                    return ScopedFetchOutcome(fetch_failed=False, shared_attempt=True)
            has_recent = (
                writer_clear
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
        flight = None
        retry_check = False
        with _fetch_lock:
            writer_clear = (
                write_key not in _pending_cleanup and write_key not in _inflight_fetches
            )
            if writer_clear:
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
                        flight = _reserve_writer_locked(write_key, fetch_key, bucket)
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
                reusable_wave = flight.reusable_wave
                wave_eligible = flight.wave_eligible
                wave_config = flight.config_snapshot
                pre_wave_config = flight.pre_config_snapshot
                wave_seq = flight.completed_seq
            if outcome == "aborted":
                continue
            if outcome == "cleanup_pending":
                return ScopedFetchOutcome(fetch_failed=True, shared_attempt=True)
            after_key = fetch_scope_key(path, remote, default_branch)
            if flight.fetch_key != after_key:
                continue
            same_sweep = bucket is not None and bucket is flight.sweep_bucket
            if outcome in ("timeout", "failed"):
                if (same_sweep or reuse_seconds > 0.0) and wave_eligible and pre_wave_config is not None:
                    waiter_snap = _fetch_config_snapshot(worktree_path)
                    if waiter_snap is not None and not waiter_snap[1] and waiter_snap[0] == pre_wave_config:
                        return ScopedFetchOutcome(fetch_failed=True, shared_attempt=True)
                continue
            if outcome == "succeeded":
                if bucket is not None and bucket is flight.sweep_bucket:
                    with _fetch_lock:
                        if (
                            after_key in bucket.entries
                            and write_key not in _pending_cleanup
                            and write_key not in _inflight_fetches
                            and _write_seq.get(write_key, 0) == wave_seq
                        ):
                            return ScopedFetchOutcome(fetch_failed=False, shared_attempt=True)
                elif reuse_seconds > 0.0 and reusable_wave and wave_config is not None:
                    waiter_snap = _fetch_config_snapshot(worktree_path)
                    if waiter_snap is not None and not waiter_snap[1] and waiter_snap[0] == wave_config:
                        with _fetch_lock:
                            if (
                                write_key not in _pending_cleanup
                                and write_key not in _inflight_fetches
                                and _write_seq.get(write_key, 0) == wave_seq
                            ):
                                return ScopedFetchOutcome(fetch_failed=False, shared_attempt=True)
                continue
            continue

        return _run_leader_fetch(
            flight, path, remote, default_branch,
            run_fetch=run_fetch, fetch_started=fetch_started, in_backoff_scope=True,
        )
