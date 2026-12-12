"""Process-local memo for branch-level worktree classification.

After its dirty check, ``git_ops._classify_git_state`` spawns up to seven
branch-level probes (``rev-list``, ``merge-base``, ``log``, ``reflog``,
``cherry`` and the tree comparison). Their answer depends on the branch and
upstream commits, the branch reflog and repository-wide history rewrites, so a
long-lived caller such as the resident status monitor used to respawn
identical probes for every idle worktree on every refresh.

The memo key is read from files alone -- ``HEAD``, loose refs, ``packed-refs``,
the reflog's stat and the repository, global and XDG attribute/config files --
so a hit spawns no Git process. Inherited config injection (``GIT_CONFIG_*``)
is ambient like global config and is part of the key. Reuse is also bounded by
``MAX_AGE_SECONDS``. Anything this reader cannot model with certainty (a
``HEAD`` that is detached or not on the keyed branch, symbolic or ambiguous
names, reftable storage, replace refs, grafts or inherited selectors such as
``GIT_DIR`` that redirect repository/history storage) yields no key, which
only means the result is not memoized.

Only settled states are stored; ``ORPHAN`` and ``UNKNOWN`` are always
recomputed, and the caller stores nothing when a probe failed or when
``git cherry`` proved patch equivalence (see :func:`reusable`). ``git cherry``
patch IDs are the only probe output that attributes and diff configuration can
change (the tree comparison reads object IDs with textconv and external diff
disabled), and some attribute sources -- an ignored ``.gitattributes``,
system config, includes -- are invisible to the key. Without stored
equivalence, such a change can only turn a reused ``WIP``/``UNUSED`` answer
into a fresh ``COMPLETED`` one, so a stale hit never claims merged work that
fresh Git would deny.
"""

from __future__ import annotations

import collections
import contextlib
import contextvars
import dataclasses
import functools
import os
import re
import stat
import subprocess
import threading
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .git_repository_environment import _REPOSITORY_CONTEXT_ENV
from .git_state_types import WorktreeState, WorktreeStateInfo

#: Bounded LRU size; sized above multi-project rosters so sweeps do not thrash.
MAX_ENTRIES = 4096
#: Upper bound on reuse, for ambient inputs the key cannot stat.
MAX_AGE_SECONDS = 600.0
#: Backoff window after a capped ``git cherry`` timeout inside display sweeps.
CHERRY_BACKOFF_SECONDS = 300.0
#: Backoff window after a timed-out ``git fetch`` inside background status sweeps.
FETCH_BACKOFF_SECONDS = 300.0

Key = tuple[Any, ...]
FetchKey = tuple[str, str, str]

_MEMOIZABLE = frozenset({
    WorktreeState.COMPLETED, WorktreeState.UNUSED, WorktreeState.WIP, WorktreeState.DIRTY,
})
#: Git's revision-name DWIM order (``ref_rev_parse_rules``).
_RULES = (
    "{}", "refs/{}", "refs/tags/{}", "refs/heads/{}", "refs/remotes/{}", "refs/remotes/{}/HEAD",
)
_PER_WORKTREE = ("refs/bisect/", "refs/worktree/", "refs/rewritten/")
_UNSAFE = ("@{", "..", "^", "~", ":", "?", "*", "[", "\\", " ", "\t")
#: Git trims only ASCII whitespace; ref names may contain Unicode whitespace.
_WS = " \t\r\n"
_OBJECT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_INCLUDE_SECTION = re.compile(r"\[\s*include(?:if\b|[^\]\n]*\])", re.IGNORECASE)
_PACKED_REFS_MAX_CHARS = 2_000_000
_CONFIG_ENV = frozenset({
    "GIT_ATTR_NOSYSTEM", "GIT_CONFIG", "GIT_CONFIG_COUNT", "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_SYSTEM",
})

_lock = threading.Lock()
_entries: collections.OrderedDict[Key, tuple[float, WorktreeStateInfo]] = collections.OrderedDict()
_cherry_backoff: collections.OrderedDict[Key, float] = collections.OrderedDict()
_fetch_backoff: collections.OrderedDict[FetchKey, float] = collections.OrderedDict()
# FetchKey -> (recorded_monotonic, normalized_common_dir, ref_and_config_fingerprint)
_recent_fetches: collections.OrderedDict[FetchKey, tuple[float, str, Key]] = collections.OrderedDict()
_GitDirStamp = tuple[int, int, int, int, int]
_git_dirs_cache: collections.OrderedDict[
    str, tuple[bool, _GitDirStamp, _GitDirStamp | None, Path, Path]
] = collections.OrderedDict()
_packed_refs_cache: collections.OrderedDict[
    str, tuple[_GitDirStamp, Mapping[str, str], bool]
] = collections.OrderedDict()
_EMPTY_PACKED_REFS: Mapping[str, str] = MappingProxyType({})
_GIT_DIR_SETTLE_NS, _REAL_TIME_NS = 1_000_000_000, time.time_ns


def _now_ns() -> int: return int(fn()) if callable(fn := getattr(time, "time_ns", None)) else _REAL_TIME_NS()


@dataclasses.dataclass
class Verdict:
    """Whether every probe behind a classification produced reusable output."""

    reusable: bool = True
    provisional_ttl: float | None = None


_VERDICT: contextvars.ContextVar[Verdict | None] = contextvars.ContextVar(
    "classification_reuse_verdict", default=None,
)
_FETCH_BACKOFF_ACTIVE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "fetch_backoff_active", default=False,
)
_SWEEP_FETCHED: contextvars.ContextVar[dict[FetchKey, str | None] | None] = contextvars.ContextVar(
    "sweep_fetched_keys", default=None,
)
_FETCH_REUSE_SECONDS: contextvars.ContextVar[float] = contextvars.ContextVar(
    "fetch_reuse_seconds", default=0.0,
)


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
    fetched = _SWEEP_FETCHED.get()
    fetched_token = _SWEEP_FETCHED.set({}) if fetched is None else None
    try:
        yield
    finally:
        if fetched_token is not None:
            _SWEEP_FETCHED.reset(fetched_token)
        _FETCH_REUSE_SECONDS.reset(reuse_token)
        _FETCH_BACKOFF_ACTIVE.reset(token)


def fetch_backoff_active() -> bool:
    """Whether the current execution scope admits ``git fetch`` timeout backoff."""
    return _FETCH_BACKOFF_ACTIVE.get()


def fetch_scope_key(path: Path, remote: str, default_branch: str) -> FetchKey:
    """Key ``git fetch`` backoff and sweep deduplication by shared git common dir
    when per-worktree ``config.worktree`` cannot override remote configuration."""
    dirs = _git_dirs(path) if _inherited_config() is not None else None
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


def key(path: Path, branch: str, upstream: str, dirty: bool) -> Key | None:
    """File-only fingerprint of every input the branch-level probes read."""
    inherited = _inherited_config()
    if inherited is None:
        return None
    dirs = _git_dirs(path)
    if dirs is None:
        return None
    git_dir, common = dirs
    head_ref = _head(git_dir)
    if head_ref is None:
        return None
    if any((common / name).exists() for name in ("reftable", "info/grafts", "refs/replace")):
        return None
    settings = _settings(git_dir, common)
    if settings is None:
        return None
    packed_entry = _packed_refs_entry(common)
    if packed_entry is None:
        return None
    packed, has_replace = packed_entry
    if has_replace:
        return None
    branch_ref = _resolve(branch, git_dir, common, packed)
    upstream_ref = _resolve(upstream, git_dir, common, packed)
    if branch_ref is None or upstream_ref is None or head_ref != branch_ref[0]:
        return None
    return (
        str(path), branch, upstream, dirty, branch_ref, upstream_ref,
        _stamp(common / "logs" / branch_ref[0]), _stamp(common / "shallow"),
        inherited, settings,
    )


def lookup(memo_key: Key | None, **current: Any) -> WorktreeStateInfo | None:
    """Return a copy of the memoized result with *current* fields applied."""
    if memo_key is None:
        return None
    with _lock:
        entry = _entries.get(memo_key)
        if entry is None:
            return None
        if time.monotonic() - entry[0] >= MAX_AGE_SECONDS:
            del _entries[memo_key]
            return None
        _entries.move_to_end(memo_key)
    return dataclasses.replace(entry[1], **current)


def store(
    memo_key: Key | None, info: WorktreeStateInfo, *,
    reusable: bool = True, provisional_ttl: float | None = None,
) -> None:
    """Memoize a settled result whose inputs did not move while it was computed.

    A result whose probes were not all :func:`reusable` is never stored, and
    marks the enclosing :func:`reuse_verdict` too (or marks a bounded
    display-only provisional TTL when supplied).
    """
    if not reusable:
        verdict = _VERDICT.get()
        if provisional_ttl is not None and verdict is not None and verdict.reusable:
            verdict.reusable = False
            verdict.provisional_ttl = (
                provisional_ttl if verdict.provisional_ttl is None
                else min(verdict.provisional_ttl, provisional_ttl)
            )
        else:
            refuse()
        return
    if memo_key is None or info.state not in _MEMOIZABLE:
        return
    if key(Path(memo_key[0]), memo_key[1], memo_key[2], memo_key[3]) != memo_key:
        return
    with _lock:
        _entries[memo_key] = (time.monotonic(), dataclasses.replace(info))
        _entries.move_to_end(memo_key)
        while len(_entries) > MAX_ENTRIES:
            _entries.popitem(last=False)


def reusable(args: tuple[str, ...], probe: subprocess.CompletedProcess[str]) -> bool:
    """Whether a branch-level probe's answer may be memoized.

    Failed probes are never reused. A ``git cherry`` that found no unmerged
    (``+``) patch decides ``COMPLETED`` by patch ID, which depends on
    attributes the key cannot fully observe, so it is always recomputed.
    """
    if probe.returncode != 0:
        return False
    return args[0] != "cherry" or any(line.startswith("+") for line in probe.stdout.splitlines())


@contextlib.contextmanager
def reuse_verdict() -> Iterator[Verdict]:
    """Collect, for an outer memo, whether the enclosed classification is reusable.

    The verdict turns ``False`` when the dirty check failed or a branch-level
    probe produced output :func:`reusable` refuses, so callers apply the same
    eligibility as :func:`store` even when this memo had no key.
    """
    verdict = Verdict()
    token = _VERDICT.set(verdict)
    try:
        yield verdict
    finally:
        _VERDICT.reset(token)


def refuse() -> None:
    """Mark the enclosing :func:`reuse_verdict`, if any, as not reusable."""
    verdict = _VERDICT.get()
    if verdict is not None:
        verdict.reusable = False


def note_cherry_timeout(memo_key: Key | None) -> None:
    """Record a capped ``git cherry`` timeout so display sweeps back off on unchanged inputs."""
    if memo_key is None:
        return
    with _lock:
        _cherry_backoff[memo_key] = time.monotonic()
        _cherry_backoff.move_to_end(memo_key)
        while len(_cherry_backoff) > MAX_ENTRIES:
            _cherry_backoff.popitem(last=False)


def cherry_backed_off(memo_key: Key | None) -> bool:
    """Whether ``memo_key`` recently timed out a capped ``git cherry`` probe."""
    if memo_key is None:
        return False
    now = time.monotonic()
    with _lock:
        recorded = _cherry_backoff.get(memo_key)
        if recorded is None:
            return False
        if now - recorded >= CHERRY_BACKOFF_SECONDS:
            del _cherry_backoff[memo_key]
            return False
        _cherry_backoff.move_to_end(memo_key)
        return True


def clear_cherry_backoff(worktree_path: str | None = None) -> None:
    """Forget cherry timeout backoff globally or for one explicitly refreshed checkout."""
    with _lock:
        if worktree_path is None:
            _cherry_backoff.clear()
            return
        for key_entry in [entry for entry in _cherry_backoff if entry and entry[0] == worktree_path]:
            _cherry_backoff.pop(key_entry, None)


def note_fetch_timeout(fetch_key: FetchKey | None) -> None:
    """Record a ``git fetch`` timeout so background status sweeps back off."""
    if fetch_key is None:
        return
    with _lock:
        _recent_fetches.pop(fetch_key, None)
        _fetch_backoff[fetch_key] = time.monotonic()
        _fetch_backoff.move_to_end(fetch_key)
        while len(_fetch_backoff) > MAX_ENTRIES:
            _fetch_backoff.popitem(last=False)


def fetch_backed_off(fetch_key: FetchKey | None) -> bool:
    """Whether ``fetch_key`` recently timed out a ``git fetch`` probe."""
    if fetch_key is None:
        return False
    now = time.monotonic()
    with _lock:
        recorded = _fetch_backoff.get(fetch_key)
        if recorded is None:
            return False
        if now - recorded >= FETCH_BACKOFF_SECONDS:
            del _fetch_backoff[fetch_key]
            return False
        _fetch_backoff.move_to_end(fetch_key)
        return True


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


def _fetch_context(
    worktree_path: str | None, remote: str, default_branch: str,
) -> tuple[str, Key] | None:
    """Return ``(normalized_common_dir, fingerprint)`` for the shared remote ref and config."""
    if not worktree_path:
        return None
    inherited = _inherited_config()
    if inherited is None or _inherited_has_include(inherited):
        return None
    dirs = _git_dirs(Path(worktree_path))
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
    config_stamps = tuple(_stamp(target) for target in config_files)
    if any(
        _config_has_untracked_include(target, stamp)
        for target, stamp in zip(config_files, config_stamps, strict=True)
    ):
        return None
    packed_entry = _packed_refs_entry(common)
    if packed_entry is None:
        return None
    upstream_ref = _resolve(f"{remote}/{default_branch}", git_dir, common, packed_entry[0])
    if upstream_ref is None:
        return None
    common_key = os.path.normcase(os.path.normpath(str(common)))
    return common_key, (inherited, config_stamps, upstream_ref)


def fetch_satisfied_in_scope(
    fetch_key: FetchKey | None, *, worktree_path: str | None = None,
) -> bool:
    """Whether ``fetch_key`` already succeeded in this sweep or its reuse window."""
    if fetch_key is None:
        return False
    fetched = _SWEEP_FETCHED.get()
    if fetched is not None and fetch_key in fetched:
        return True
    reuse_seconds = _FETCH_REUSE_SECONDS.get()
    if reuse_seconds <= 0.0:
        return False
    current = _fetch_context(worktree_path, fetch_key[1], fetch_key[2])
    if current is None:
        return False
    current_common, current_fp = current
    now = time.monotonic()
    with _lock:
        entry = _recent_fetches.get(fetch_key)
        if entry is None:
            return False
        recorded, stored_common, stored_fp = entry
        if (
            not (0.0 <= now - recorded < reuse_seconds)
            or stored_common != current_common
            or stored_fp != current_fp
        ):
            _recent_fetches.pop(fetch_key, None)
            return False
        _recent_fetches.move_to_end(fetch_key)
        return True


def note_fetch_succeeded(
    fetch_key: FetchKey | None, *, worktree_path: str | None = None,
) -> None:
    """Record a successful fetch for this sweep and clear any prior backoff."""
    ctx = (
        _fetch_context(worktree_path, fetch_key[1], fetch_key[2])
        if fetch_key is not None
        else None
    )
    common_key_opt: str | None = ctx[0] if ctx is not None else None
    if common_key_opt is None and worktree_path:
        dirs = _git_dirs(Path(worktree_path))
        if dirs is not None:
            common_key_opt = os.path.normcase(os.path.normpath(str(dirs[1])))
    if fetch_key is not None:
        fetched = _SWEEP_FETCHED.get()
        if fetched is not None:
            if common_key_opt is not None:
                # A conflicting sibling (e.g. different config.worktree remote) shares
                # the repository's refs/remotes/* namespace; evict other keys for it.
                for other in [
                    k for k, v in fetched.items()
                    if k != fetch_key and k[1] == fetch_key[1] and k[2] == fetch_key[2]
                    and v == common_key_opt
                ]:
                    fetched.pop(other, None)
            fetched[fetch_key] = common_key_opt
    now = time.monotonic()
    with _lock:
        if fetch_key is not None:
            _fetch_backoff.pop(fetch_key, None)
            if common_key_opt is not None:
                for other in [
                    k for k, v in _recent_fetches.items()
                    if k != fetch_key and k[1] == fetch_key[1] and k[2] == fetch_key[2]
                    and v[1] == common_key_opt
                ]:
                    _recent_fetches.pop(other, None)
            if ctx is not None:
                common_key, fp = ctx
                _recent_fetches[fetch_key] = (now, common_key, fp)
                _recent_fetches.move_to_end(fetch_key)
                while len(_recent_fetches) > MAX_ENTRIES:
                    _recent_fetches.popitem(last=False)
            else:
                _recent_fetches.pop(fetch_key, None)
        need_scan = worktree_path is not None and bool(_fetch_backoff)
    if not need_scan or worktree_path is None:
        return
    targets = _backoff_targets(worktree_path)
    with _lock:
        for key_entry in [entry for entry in _fetch_backoff if entry and entry[0] in targets]:
            _fetch_backoff.pop(key_entry, None)


def _backoff_targets(worktree_path: str) -> set[str]:
    targets = {worktree_path, os.path.normcase(os.path.normpath(worktree_path))}
    dirs = _git_dirs(Path(worktree_path)) if _inherited_config() is not None else None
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
        with _lock:
            _fetch_backoff.clear()
        return
    with _lock:
        if not _fetch_backoff:
            return
    targets = _backoff_targets(worktree_path)
    with _lock:
        for key_entry in [entry for entry in _fetch_backoff if entry and entry[0] in targets]:
            _fetch_backoff.pop(key_entry, None)


def clear() -> None:
    with _lock:
        _entries.clear()
        _cherry_backoff.clear()
        _fetch_backoff.clear()
        _recent_fetches.clear()
        _git_dirs_cache.clear()
        _packed_refs_cache.clear()
    _cached_packed_refs.cache_clear()


def _inherited_config() -> tuple[tuple[str, str], ...] | None:
    """Inherited config injection, or ``None`` when probes would inherit a
    storage selector (``GIT_DIR``, ``GIT_SHALLOW_FILE``, ...) this reader ignores."""
    config: list[tuple[str, str]] = []
    for name, value in os.environ.items():
        upper = name.upper()
        if upper in _CONFIG_ENV or upper.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")):
            config.append((upper, value))
        elif upper in _REPOSITORY_CONTEXT_ENV or upper == "GIT_ATTR_SOURCE":
            return None
    return tuple(sorted(config))


def _settings(git_dir: Path, common: Path) -> tuple[Any, ...] | None:
    """Stamps of the attribute and config files that can change patch IDs."""
    try:
        home = Path.home()
    except RuntimeError:
        return None
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "git"
    files = (
        common / "info" / "attributes", common / "config", git_dir / "config.worktree",
        xdg / "attributes", xdg / "config",
        Path(os.environ.get("GIT_CONFIG_GLOBAL") or home / ".gitconfig"),
    )
    return tuple((str(target), _stamp(target)) for target in files)


def _head(git_dir: Path) -> str | None:
    """The branch ``HEAD`` symbolically names, or ``None`` when detached/unreadable."""
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip(_WS)
    except (OSError, UnicodeDecodeError):
        return None
    return head[len("ref:"):].strip(_WS) if head.startswith("ref:") else None


def _stat_stamp(path: Path) -> tuple[os.stat_result, _GitDirStamp] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st, (st.st_ino, st.st_dev, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _git_dirs(path: Path) -> tuple[Path, Path] | None:
    dot_git = path / ".git"
    dot_stat = _stat_stamp(dot_git)
    if dot_stat is None:
        return None
    st, dot_stamp = dot_stat
    is_dir = stat.S_ISDIR(st.st_mode)
    cache_key = os.path.normcase(str(path))
    now_ns = _now_ns()
    dot_settled = now_ns - st.st_mtime_ns >= _GIT_DIR_SETTLE_NS
    if dot_settled:
        with _lock:
            cached = _git_dirs_cache.get(cache_key)
        if cached is not None and cached[0] == is_dir and cached[1] == dot_stamp:
            _, _, cached_common_stamp, cached_git_dir, cached_common = cached
            cm_stat = _stat_stamp(cached_git_dir / "commondir")
            if cached_common_stamp is None and cm_stat is None:
                with _lock:
                    if cache_key in _git_dirs_cache:
                        _git_dirs_cache.move_to_end(cache_key)
                return cached_git_dir, cached_common
            if (
                cached_common_stamp is not None
                and cm_stat is not None
                and cm_stat[1] == cached_common_stamp
                and now_ns - cm_stat[0].st_mtime_ns >= _GIT_DIR_SETTLE_NS
            ):
                with _lock:
                    if cache_key in _git_dirs_cache:
                        _git_dirs_cache.move_to_end(cache_key)
                return cached_git_dir, cached_common

    try:
        if is_dir:
            git_dir = dot_git
        else:
            pointer = dot_git.read_text(encoding="utf-8").strip(_WS)
            if not pointer.startswith("gitdir:"):
                return None
            git_dir = Path(pointer[len("gitdir:"):].strip(_WS))
            if not git_dir.is_absolute():
                git_dir = path / git_dir
        commondir_path = git_dir / "commondir"
        cm_before = _stat_stamp(commondir_path)
        try:
            shared = commondir_path.read_text(encoding="utf-8").strip(_WS)
        except FileNotFoundError:
            shared = ""
            cm_before = None
    except (OSError, UnicodeDecodeError):
        return None
    common = git_dir
    if shared:
        common = Path(shared) if Path(shared).is_absolute() else git_dir / shared

    after_dot = _stat_stamp(dot_git)
    after_cm = _stat_stamp(commondir_path)
    end_ns = _now_ns()
    if (
        after_dot is not None
        and stat.S_ISDIR(after_dot[0].st_mode) == is_dir
        and after_dot[1] == dot_stamp
        and end_ns - after_dot[0].st_mtime_ns >= _GIT_DIR_SETTLE_NS
        and (
            (cm_before is None and after_cm is None)
            or (
                cm_before is not None
                and after_cm is not None
                and after_cm[1] == cm_before[1]
                and end_ns - after_cm[0].st_mtime_ns >= _GIT_DIR_SETTLE_NS
            )
        )
    ):
        with _lock:
            _git_dirs_cache[cache_key] = (
                is_dir,
                dot_stamp,
                cm_before[1] if cm_before is not None else None,
                git_dir,
                common,
            )
            _git_dirs_cache.move_to_end(cache_key)
            while len(_git_dirs_cache) > MAX_ENTRIES:
                _git_dirs_cache.popitem(last=False)
    else:
        with _lock:
            _git_dirs_cache.pop(cache_key, None)
    return git_dir, common


def _packed_refs_entry(common: Path) -> tuple[Mapping[str, str], bool] | None:
    packed_path = common / "packed-refs"
    cache_key = os.path.normcase(str(packed_path))
    use_stat_cache = os.name != "nt"
    if use_stat_cache:
        pre_now_ns = _now_ns()
        st_info = _stat_stamp(packed_path)
        if st_info is None:
            with _lock:
                _packed_refs_cache.pop(cache_key, None)
            if not packed_path.exists():
                return _EMPTY_PACKED_REFS, False
            return None
        st, stamp = st_info
        if (
            stat.S_ISREG(st.st_mode)
            and pre_now_ns - max(st.st_mtime_ns, st.st_ctime_ns) >= _GIT_DIR_SETTLE_NS
        ):
            with _lock:
                cached = _packed_refs_cache.get(cache_key)
                if cached is not None and cached[0] == stamp:
                    _packed_refs_cache.move_to_end(cache_key)
                    return cached[1], cached[2]
    read_now_ns = _now_ns()
    try:
        with open(packed_path, "rb") as handle:
            fst = os.fstat(handle.fileno())
            raw = handle.read()
        text = raw.decode("utf-8")
    except FileNotFoundError:
        with _lock:
            _packed_refs_cache.pop(cache_key, None)
        return _EMPTY_PACKED_REFS, False
    except (OSError, UnicodeDecodeError):
        return None
    if len(text) > _PACKED_REFS_MAX_CHARS:
        refs_map, has_replace = _parse_packed_refs_entry(text)
        return refs_map, has_replace
    refs_map, has_replace = _cached_packed_refs(text)
    if (
        use_stat_cache
        and stat.S_ISREG(fst.st_mode)
        and read_now_ns - max(fst.st_mtime_ns, fst.st_ctime_ns) >= _GIT_DIR_SETTLE_NS
    ):
        fstamp: _GitDirStamp = (
            fst.st_ino, fst.st_dev, fst.st_size, fst.st_mtime_ns, fst.st_ctime_ns,
        )
        with _lock:
            _packed_refs_cache[cache_key] = (fstamp, refs_map, has_replace)
            _packed_refs_cache.move_to_end(cache_key)
            while len(_packed_refs_cache) > MAX_ENTRIES:
                _packed_refs_cache.popitem(last=False)
    elif use_stat_cache:
        with _lock:
            _packed_refs_cache.pop(cache_key, None)
    return refs_map, has_replace


def _packed_refs(common: Path) -> dict[str, str] | None:
    try:
        text = (common / "packed-refs").read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError):
        return None
    if len(text) > _PACKED_REFS_MAX_CHARS:
        return _parse_packed_refs(text)
    refs_map, _ = _cached_packed_refs(text)
    return dict(refs_map)


@functools.lru_cache(maxsize=2)
def _cached_packed_refs(text: str) -> tuple[Mapping[str, str], bool]:
    # Cache only the pure parse; MappingProxyType keeps internal callers read-only without copying.
    return _parse_packed_refs_entry(text)


def _parse_packed_refs_entry(text: str) -> tuple[Mapping[str, str], bool]:
    refs = _parse_packed_refs(text)
    has_replace = any(name.startswith("refs/replace/") for name in refs)
    return MappingProxyType(refs), has_replace


def _parse_packed_refs(text: str) -> dict[str, str]:
    refs: dict[str, str] = {}
    for line in text.split("\n"):
        oid, _, name = line.partition(" ")
        if _is_object_id(oid) and name:
            refs[name] = oid
    return refs


def _loose_ref_is_oid(common: Path, refname: str) -> bool | None:
    """True when loose ``refname`` is a regular OID file, False if absent, None on symref/symlink/error."""
    loose = common / refname
    try:
        lst = os.lstat(loose)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return None
    if stat.S_ISDIR(lst.st_mode):
        return False
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        return None
    try:
        value = loose.read_text(encoding="utf-8").strip(_WS)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except (OSError, UnicodeDecodeError):
        return None
    return True if _is_object_id(value) else None


def read_current_branch(path: Path) -> tuple[bool, str | None]:
    """Read the checked-out branch from ``.git/HEAD`` without spawning ``git``.

    Returns ``(True, branch)`` for an unambiguous born branch or ``(True, None)``
    for a detached OID HEAD. Returns ``(False, None)`` whenever environment
    overrides, reftable storage, symlink HEADs, branch/tag name collisions,
    unborn/symbolic chains, or I/O errors require falling back to
    ``git rev-parse --abbrev-ref HEAD``.
    """
    if _inherited_config() is None:
        return False, None
    dirs = _git_dirs(path)
    if dirs is None:
        return False, None
    git_dir, common = dirs
    if (common / "reftable").exists():
        return False, None
    head_path = git_dir / "HEAD"
    try:
        head_st = os.lstat(head_path)
    except OSError:
        return False, None
    if stat.S_ISLNK(head_st.st_mode) or not stat.S_ISREG(head_st.st_mode):
        return False, None
    try:
        head = head_path.read_text(encoding="utf-8").strip(_WS)
    except (OSError, UnicodeDecodeError):
        return False, None
    if head.startswith("ref:"):
        target = head[len("ref:"):].strip(_WS)
        if not target.startswith("refs/heads/") or any(tok in target for tok in _UNSAFE):
            return False, None
        branch = target[len("refs/heads/"):]
        if not branch:
            return False, None
        entry = _packed_refs_entry(common)
        if entry is None:
            return False, None
        resolved = _resolve(branch, git_dir, common, entry[0])
        if resolved is not None and resolved[0] == target:
            return True, branch
        return False, None
    if _is_object_id(head):
        return True, None
    return False, None


def resolve_remote_default_branch_local(
    path: Path,
    remote: str,
    *,
    config_default: str | None = None,
    check_candidates: bool = True,
) -> tuple[bool, str | None]:
    """Resolve a remote's default branch from local Git refs without spawning ``git``.

    Returns ``(True, branch)`` only on a positive local match in exact parity
    with ``_resolve_remote_default_branch`` (1. ``config_default``, 2. direct
    non-chained ``refs/remotes/<remote>/HEAD``, 4. ``main``/``master`` when
    ``check_candidates`` is True). Any ambiguity, chained/symlink symbolic ref,
    reftable, env override, or miss returns ``(False, None)`` so the caller
    falls back to ``git``.
    """
    if (
        not remote or remote.startswith("-")
        or any(tok in remote for tok in _UNSAFE) or "/" in remote or "\\" in remote
        or _inherited_config() is None
    ):
        return False, None
    dirs = _git_dirs(path)
    if dirs is None:
        return False, None
    _git_dir, common = dirs
    if (common / "reftable").exists():
        return False, None
    packed_loaded = False
    packed_map: Mapping[str, str] | None = None

    def _direct_ref_exists(refname: str) -> bool | None:
        nonlocal packed_loaded, packed_map
        loose_ok = _loose_ref_is_oid(common, refname)
        if loose_ok is True:
            return True
        if loose_ok is None:
            return None
        if not packed_loaded:
            entry = _packed_refs_entry(common)
            packed_map = None if entry is None else entry[0]
            packed_loaded = True
        if packed_map is None:
            return None
        return refname in packed_map

    def _has_remote_ref(branch: str) -> bool | None:
        if (
            not branch or branch.startswith("-")
            or any(tok in branch for tok in _UNSAFE) or "\\" in branch
        ):
            return None
        return _direct_ref_exists(f"refs/remotes/{remote}/{branch}")

    if config_default:
        hit = _has_remote_ref(config_default)
        if hit is True:
            return True, config_default
        if hit is None:
            return False, None

    head_path = common / "refs" / "remotes" / remote / "HEAD"
    head_text: str | None = None
    try:
        head_st = os.lstat(head_path)
    except (FileNotFoundError, NotADirectoryError):
        head_st = None
    except OSError:
        return False, None
    if head_st is not None:
        if stat.S_ISLNK(head_st.st_mode) or not stat.S_ISREG(head_st.st_mode):
            return False, None
        try:
            head_text = head_path.read_text(encoding="utf-8").strip(_WS)
        except (FileNotFoundError, NotADirectoryError):
            head_text = None
        except (OSError, UnicodeDecodeError):
            return False, None
    if head_text is not None:
        if not head_text.startswith("ref:"):
            return False, None
        target = head_text[len("ref:"):].strip(_WS)
        if target.startswith("refs/") and not any(tok in target for tok in _UNSAFE):
            # Defer chained symbolic refs or symlinked targets to git symbolic-ref.
            if _direct_ref_exists(target) is True:
                resolved = target.rsplit("/", 1)[-1]
                if resolved:
                    return True, resolved
        return False, None

    if check_candidates:
        for cand in ("main", "master"):
            hit = _has_remote_ref(cand)
            if hit is True:
                return True, cand
            if hit is None:
                return False, None
    return False, None


def _resolve(
    name: str, git_dir: Path, common: Path, packed: Mapping[str, str],
) -> tuple[str, str] | None:
    """``(refname, oid)`` for an unambiguous direct ref, else ``None``."""
    if not name or name.startswith("-") or _is_object_id(name) or any(
        token in name for token in _UNSAFE
    ):
        return None
    found: list[tuple[str, str]] = []
    for rule in _RULES:
        refname = rule.format(name)
        if not refname.startswith("refs/") or refname.startswith(_PER_WORKTREE):
            # Root refs, other-worktree and per-worktree names are not modelled.
            if any((base / refname).exists() for base in (git_dir, common)) or refname in packed:
                return None
            continue
        loose = common / refname
        try:
            lst = os.lstat(loose)
        except (FileNotFoundError, NotADirectoryError):
            lst = None
        except OSError:
            return None
        if lst is not None:
            if stat.S_ISDIR(lst.st_mode):
                value: str | None = None
            elif stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
                return None
            else:
                try:
                    value = loose.read_text(encoding="utf-8").strip(_WS)
                except (FileNotFoundError, NotADirectoryError):
                    value = None
                except (OSError, UnicodeDecodeError):
                    return None
        else:
            value = None
        if value is None:
            value = packed.get(refname)
        if value is None:
            continue
        if not _is_object_id(value):
            return None
        found.append((refname, value))
    return found[0] if len(found) == 1 else None


def _stamp(target: Path) -> tuple[int, int] | None:
    try:
        stat = target.stat()
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


def _is_object_id(value: str) -> bool:
    return _OBJECT_ID.fullmatch(value) is not None
