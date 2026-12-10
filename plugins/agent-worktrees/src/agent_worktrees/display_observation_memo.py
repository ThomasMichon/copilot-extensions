"""Tiered reuse of roster git observations inside one resident publication.

The resident producer republishes every registered worktree's git disposition
on each sweep. Without reuse, every sweep spawns ``rev-parse`` and
``status --porcelain`` (plus the branch probes the classification memo cannot
reuse) for every worktree -- including long-finalized ones nobody is looking
at -- and ``status --porcelain=v2`` for each finalized checkout.

Inside :func:`display_scope`, the producer's classifications and finalized
checkout snapshots are reused while file-only stamps are unchanged:

* ``ACTIVE`` answers depend only on the checked-out ``HEAD``.
* Other answers are keyed by ``HEAD``, the branch ref, its reflog, the index
  stat, the checkout root's directory mtime, ignore and config files and
  inherited Git configuration. A changed stamp is always a miss.
* What stamps cannot see -- an in-place edit of a tracked file or an untracked
  file created below the root -- is bounded by the record's tier: a reused
  non-``ACTIVE`` answer re-runs one ``git status --porcelain`` every
  ``dirty_ttl`` seconds and is dropped when the dirty count differs.
* A moved upstream ref (``<remote>/<default branch>``) is tolerated for the
  tier's ``upstream_grace``; every entry expires after ``max_age``.

Tiers follow demand: a live or unobservable session, an attached multiplexer
client or recent activity is ``HOT`` (60-second dirty backstop, no upstream
grace); idle records cool to ``WARM`` and ``DORMANT``. Point-refreshed
records bypass reuse and discard their entries before recomputing, and anything this reader
cannot model (corrupt or ambiguous names, detached checkouts whose recorded
branch cannot be unambiguously resolved, reftable, replace refs, grafts,
inherited repository selectors) is simply not memoized. Failed probes are
never stored; patch-ID-only ``COMPLETED`` and capped ``git cherry`` fallbacks
remain refused by the authoritative branch memo and are stored here only as
bounded provisional display entries.

Validating a stored answer re-reads each common directory's ``packed-refs``.
Inside one scope that read is shared across worktrees while the file's
identity (inode, device, size and modification and change times) is
unchanged; every validation re-stats it, and Git replaces the file by
renaming a lock file, which changes that identity. Recomputation and the
stamps taken around it still read the file directly, and nothing is shared
after the scope exits.

This is a display memo for the advisory roster only. Lifecycle gates --
finalize, cleanup, closeout and readiness -- call the classifier and
:func:`finalized_checkout.snapshot` outside any scope and always observe Git
directly.
"""

from __future__ import annotations

import collections
import contextlib
import contextvars
import dataclasses
import os
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol, TypeVar, cast

from . import git_classification_memo as _refs
from . import git_ops, push_timeout, sessions_messages
from .git_state_types import WorktreeState, WorktreeStateInfo, _GitProbeOptions

_T = TypeVar("_T")

MAX_ENTRIES = 4096
#: Activity newer than this keeps an idle record ``HOT``.
RECENT_SECONDS = 900.0
#: Activity newer than this (but not recent) makes a record ``WARM``.
WARM_SECONDS = 86400.0


@dataclasses.dataclass(frozen=True)
class Tier:
    name: str
    #: Seconds a reused non-ACTIVE answer may go without a ``git status`` recheck.
    dirty_ttl: float
    #: Seconds a stored answer may outlive a moved upstream ref.
    upstream_grace: float
    #: Hard bound on any reuse.
    max_age: float


HOT = Tier("hot", 60.0, 0.0, 600.0)
WARM = Tier("warm", 900.0, 1800.0, 7200.0)
DORMANT = Tier("dormant", 3600.0, 21600.0, 21600.0)

_DORMANT_STATUSES = frozenset({"finalized", "archived"})
_STORABLE = frozenset({
    WorktreeState.ACTIVE, WorktreeState.COMPLETED, WorktreeState.UNUSED,
    WorktreeState.WIP, WorktreeState.DIRTY,
})
_HEADS = "refs/heads/"
#: Marks a symbolic ``HEAD`` outside ``refs/heads``, whose answers are not stored.
_UNMODELLED = object()

_clock: Callable[[], float] = time.monotonic


class _Record(Protocol):
    @property
    def worktree_id(self) -> str: ...
    @property
    def worktree_path(self) -> str: ...
    @property
    def status(self) -> str: ...
    @property
    def started_at(self) -> str: ...
    @property
    def last_resumed_at(self) -> str: ...


class _PackedReads:
    """Repository-level ref/settings reads shared by one scope's stamp validations."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reads: dict[str, tuple[tuple[int, ...], dict[str, str], bool]] = {}
        self._upstream: dict[
            tuple[str, str],
            tuple[dict[str, str], tuple[str, str] | None, tuple[tuple[int, ...] | None, ...]],
        ] = {}
        self._common_settings: dict[str, tuple[Any, ...]] = {}
        self._common_guards: dict[str, bool] = {}
        self._common_ignores: dict[str, tuple[tuple[int, int] | None, tuple[int, int] | None]] = {}
        self._dir_exists: dict[str, bool] = {}
        self._checkout_cache: dict[
            str,
            tuple[
                tuple[Path, Path, dict[str, str], str],
                tuple[Any, ...] | None,
                dict[str, tuple[str, str] | None],
            ],
        ] = {}
        self._closed = False

    def get(self, common: Path) -> dict[str, str] | None:
        """``_refs._packed_refs(common)``, reusing a read while the file is unchanged."""
        read = self.shared(common)
        return None if read is None else dict(read[0])

    def shared(self, common: Path) -> tuple[dict[str, str], bool] | None:
        """The read-only shared map and whether it names any ``refs/replace/`` ref.

        The replace-ref scan runs once per stable read rather than once per
        stamp validation; callers must not mutate the returned map.
        """
        target = common / "packed-refs"
        key = os.path.normcase(os.path.normpath(target))
        before = _file_identity(target)
        with self._lock:
            reusable = None if self._closed or before is None else self._reads.get(key)
        if reusable is not None and reusable[0] == before:
            return reusable[1], reusable[2]
        packed = _refs._packed_refs(common)
        if packed is None:
            return None
        replaced = _has_replace_refs(packed)
        if before is not None and _file_identity(target) == before:
            with self._lock:
                if not self._closed:
                    self._reads[key] = (before, packed, replaced)
        return packed, replaced

    def resolve_upstream(
        self, name: str, git_dir: Path, common: Path, packed: dict[str, str],
    ) -> tuple[str, str] | None:
        """Resolve an upstream ref once per common dir inside one display sweep."""
        if (
            not name or name.startswith("-") or _refs._is_object_id(name)
            or any(token in name for token in _refs._UNSAFE)
        ):
            return None
        if not name.startswith("refs/") and (git_dir / name).exists():
            return None
        cache_key = (os.path.normcase(os.path.normpath(common)), name)
        before = tuple(_file_identity(common / rule.format(name)) for rule in _refs._RULES)
        with self._lock:
            cached = None if self._closed else self._upstream.get(cache_key)
        if cached is not None and cached[0] is packed and cached[2] == before:
            return cached[1]
        resolved = _refs._resolve(name, git_dir, common, packed)
        after = tuple(_file_identity(common / rule.format(name)) for rule in _refs._RULES)
        if after == before:
            with self._lock:
                if not self._closed:
                    self._upstream[cache_key] = (packed, resolved, before)
        return resolved

    def shared_settings(self, git_dir: Path, common: Path) -> tuple[Any, ...] | None:
        """``_refs._settings(git_dir, common)``, sharing repo/user-global stats per sweep."""
        common_key = os.path.normcase(os.path.normpath(common))
        with self._lock:
            cached = None if self._closed else self._common_settings.get(common_key)
        if cached is None:
            try:
                home = Path.home()
            except RuntimeError:
                return None
            xdg = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "git"
            xdg_attr = xdg / "attributes"
            xdg_cfg = xdg / "config"
            global_cfg = Path(os.environ.get("GIT_CONFIG_GLOBAL") or home / ".gitconfig")
            cached = (
                _refs._stamp(common / "info" / "attributes"),
                _refs._stamp(common / "config"),
                (str(xdg_attr), _refs._stamp(xdg_attr)),
                (str(xdg_cfg), _refs._stamp(xdg_cfg)),
                (str(global_cfg), _refs._stamp(global_cfg)),
            )
            with self._lock:
                if not self._closed:
                    self._common_settings[common_key] = cached
        wt_cfg = git_dir / "config.worktree"
        return (
            (str(common / "info" / "attributes"), cached[0]),
            (str(common / "config"), cached[1]),
            (str(wt_cfg), _refs._stamp(wt_cfg)),
            cached[2],
            cached[3],
            cached[4],
        )

    def common_guards_ok(self, common: Path) -> bool:
        """True when ``reftable``, ``info/grafts`` and ``refs/replace`` are all absent."""
        key = os.path.normcase(os.path.normpath(common))
        with self._lock:
            cached = None if self._closed else self._common_guards.get(key)
        if cached is not None:
            return cached
        ok = not any((common / name).exists() for name in ("reftable", "info/grafts", "refs/replace"))
        with self._lock:
            if not self._closed:
                self._common_guards[key] = ok
        return ok

    def shared_ignores(
        self, common: Path,
    ) -> tuple[tuple[int, int] | None, tuple[int, int] | None] | None:
        """Share repo ``info/exclude`` and user XDG ignore stamps per common dir in one sweep."""
        key = os.path.normcase(os.path.normpath(common))
        with self._lock:
            cached = None if self._closed else self._common_ignores.get(key)
        if cached is not None:
            return cached
        try:
            home = Path.home()
        except RuntimeError:
            return None
        xdg_ignore = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "git" / "ignore"
        stamps = (_refs._stamp(common / "info" / "exclude"), _refs._stamp(xdg_ignore))
        with self._lock:
            if not self._closed:
                self._common_ignores[key] = stamps
        return stamps

    def _dir_present(self, directory: Path) -> bool:
        key = os.path.normcase(os.path.normpath(directory))
        with self._lock:
            cached = None if self._closed else self._dir_exists.get(key)
        if cached is not None:
            return cached
        present = directory.is_dir()
        with self._lock:
            if not self._closed:
                self._dir_exists[key] = present
        return present

    def resolve_ref(
        self, name: str, git_dir: Path, common: Path, packed: dict[str, str],
    ) -> tuple[str, str] | None:
        """``_refs._resolve`` skipping loose-file opens whose parent dir is absent in this sweep."""
        if not name or name.startswith("-") or _refs._is_object_id(name) or any(
            token in name for token in _refs._UNSAFE
        ):
            return None
        found: list[tuple[str, str]] = []
        for rule in _refs._RULES:
            refname = rule.format(name)
            if not refname.startswith("refs/") or refname.startswith(_refs._PER_WORKTREE):
                if any((base / refname).exists() for base in (git_dir, common)) or refname in packed:
                    return None
                continue
            loose = common / refname
            value: str | None = None
            if self._dir_present(loose.parent):
                try:
                    value = None if loose.is_dir() else loose.read_text(encoding="utf-8").strip(_refs._WS)
                except (FileNotFoundError, NotADirectoryError):
                    value = None
                except (OSError, UnicodeDecodeError):
                    return None
            if value is None:
                value = packed.get(refname)
            if value is None:
                continue
            if not _refs._is_object_id(value):
                return None
            found.append((refname, value))
        return found[0] if len(found) == 1 else None

    def cached_checkout(
        self, path: Path,
    ) -> tuple[
        tuple[Path, Path, dict[str, str], str],
        tuple[Any, ...] | None,
        dict[str, tuple[str, str] | None],
    ] | None:
        key = os.path.normcase(os.path.normpath(path))
        with self._lock:
            return None if self._closed else self._checkout_cache.get(key)

    def store_checkout(
        self,
        path: Path,
        layout: tuple[Path, Path, dict[str, str], str],
        content: tuple[Any, ...] | None,
        resolved_refs: dict[str, tuple[str, str] | None],
    ) -> None:
        key = os.path.normcase(os.path.normpath(path))
        with self._lock:
            if not self._closed:
                self._checkout_cache[key] = (layout, content, resolved_refs)

    def invalidate_checkout(self, path: Path) -> None:
        key = os.path.normcase(os.path.normpath(path))
        with self._lock:
            self._checkout_cache.pop(key, None)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._reads.clear()
            self._upstream.clear()
            self._common_settings.clear()
            self._common_guards.clear()
            self._common_ignores.clear()
            self._dir_exists.clear()
            self._checkout_cache.clear()


@dataclasses.dataclass(frozen=True)
class _Scope:
    tiers: Mapping[str, Tier]
    fresh: frozenset[str]
    packed: _PackedReads = dataclasses.field(default_factory=_PackedReads)
    catalogs: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True)
class _Stamp:
    local: tuple[Any, ...]
    upstream: tuple[str, str] | None
    #: Short branch name ``HEAD`` names, ``None`` when detached.
    short: object


@dataclasses.dataclass
class _Entry:
    stamp: _Stamp
    value: Any
    stored_at: float
    verified_at: float
    provisional_ttl: float | None = None


_SCOPE: contextvars.ContextVar[_Scope | None] = contextvars.ContextVar(
    "display_observation_scope", default=None,
)
_lock = threading.Lock()
_entries: collections.OrderedDict[tuple[Any, ...], _Entry] = collections.OrderedDict()


def _active_claimed_ids(records: Iterable[Any], active_ids: set[str]) -> set[str]:
    """Return same-project, same-machine worktree IDs owned by unsettled claims of active records."""
    if not active_ids:
        return set()
    from . import tracking

    claimed: set[str] = set()
    for record in records:
        if record.worktree_id not in active_ids:
            continue
        record_repo = getattr(record, "repo", None)
        record_machine = getattr(record, "execution_machine", None)
        for claim in getattr(record, "resources", ()) or ():
            if getattr(claim, "kind", None) != "worktree" or not getattr(claim, "is_unsettled", False):
                continue
            parsed = tracking.parse_claim_ref(getattr(claim, "ref", ""))
            if parsed is None or not parsed.worktree_id:
                continue
            if parsed.project and record_repo and parsed.project != record_repo:
                continue
            if parsed.machine and record_machine and parsed.machine != record_machine:
                continue
            claimed.add(parsed.worktree_id)
    return claimed


def tiers(
    records: Iterable[_Record],
    session_ctx: Any,
    mux_map: Mapping[str, Any] | None,
    *,
    now: datetime | None = None,
    bridge_live_wts: Iterable[str] = (),
    bare_orphan_wts: Iterable[str] = (),
    claimed_worktree_ids: Iterable[str] = (),
    unobserved_mux_ids: Iterable[str] = (),
) -> dict[str, Tier]:
    """Assign each record the reuse tier its current demand warrants.

    Active worktrees (live mux, live session/pid-lock, live ACP/bridge, or
    unobservable session path) plus worktrees owned as unsettled ``worktree``
    claims of active worktrees are ``HOT``. Worktrees whose mux observation
    was individually unavailable also stay ``HOT``. Everything else cools to
    ``WARM`` or ``DORMANT`` so cold worktrees do not continuously re-run Git
    probes.

    ``mux_map`` is ``None`` when attachment could not be observed; every
    record is then ``HOT``.
    """
    current = now or datetime.now(timezone.utc)
    record_list = list(records)
    bridge_live = set(bridge_live_wts)
    bare_orphans = set(bare_orphan_wts)
    unobserved_mux = set(unobserved_mux_ids)
    active_ids: set[str] = set()
    for record in record_list:
        path = (record.worktree_path or "").rstrip("/\\")
        mux = None if mux_map is None else mux_map.get(record.worktree_id)
        if (
            mux_map is None
            or session_ctx.active_sessions.get(path)
            or path in session_ctx.unavailable_paths
            or record.worktree_id in bridge_live
            or record.worktree_id in bare_orphans
            or (mux is not None and mux.exists and mux.clients != 0)
        ):
            active_ids.add(record.worktree_id)
    hot_ids = (
        active_ids | unobserved_mux | set(claimed_worktree_ids)
        | _active_claimed_ids(record_list, active_ids)
    )

    result: dict[str, Tier] = {}
    for record in record_list:
        path = (record.worktree_path or "").rstrip("/\\")
        if record.worktree_id in hot_ids:
            result[record.worktree_id] = HOT
            continue
        if record.status in _DORMANT_STATUSES:
            result[record.worktree_id] = DORMANT
            continue
        instants = [
            sessions_messages.timestamp(value) for value in (
                session_ctx.last_activity.get(path), session_ctx.last_message_at.get(path),
                record.last_resumed_at, record.started_at,
            )
        ]
        latest = max((instant for instant in instants if instant is not None), default=None)
        if latest is None:
            result[record.worktree_id] = HOT
            continue
        age = (current - latest).total_seconds()
        result[record.worktree_id] = (
            HOT if age < RECENT_SECONDS else WARM if age < WARM_SECONDS else DORMANT
        )
    return result


@contextlib.contextmanager
def display_scope(
    record_tiers: Mapping[str, Tier], *, fresh: Iterable[str] = (),
) -> Iterator[None]:
    """Enable reuse for the enclosed roster publication only."""
    scope = _Scope(dict(record_tiers), frozenset(fresh))
    token = _SCOPE.set(scope)
    try:
        yield
    finally:
        _SCOPE.reset(token)
        scope.packed.close()
        scope.catalogs.clear()


def active() -> bool:
    """Whether the caller is inside a :func:`display_scope`."""
    return _SCOPE.get() is not None


def shared_catalog_index(key: str, loader: Callable[[], _T]) -> _T:
    """Share one dehydration catalog index per root within a display sweep."""
    scope = _SCOPE.get()
    if scope is None:
        return loader()
    if key not in scope.catalogs:
        scope.catalogs[key] = loader()
    return cast(_T, scope.catalogs[key])


def shared_packed_refs(worktree_id: str) -> Callable[[Path], dict[str, str] | None] | None:
    """The scope's shared ``packed-refs`` lookup for a reusable record, else ``None``.

    Point refreshes and records outside a scope or its tiers read directly.
    """
    scope = _SCOPE.get()
    if scope is None or worktree_id in scope.fresh or worktree_id not in scope.tiers:
        return None
    return scope.packed.get


def classifier(worktree_id: str, *, fetch: bool) -> Callable[..., WorktreeStateInfo]:
    """``git_ops.classify_worktree`` or, inside a scope, a memoizing equivalent."""
    scope = _SCOPE.get()
    tier = None if scope is None or fetch else scope.tiers.get(worktree_id)
    if scope is None or tier is None:
        return git_ops.classify_worktree
    fresh = worktree_id in scope.fresh
    selected = tier
    packed_reads = scope.packed

    def classify(
        worktree_path: str,
        branch: str,
        *,
        fetch: bool,
        remote: str,
        default_branch: str,
        active_paths: set[str] | None,
        **options: Any,
    ) -> WorktreeStateInfo:
        def compute() -> WorktreeStateInfo:
            return git_ops.classify_worktree(
                worktree_path, branch, fetch=fetch, remote=remote,
                default_branch=default_branch, active_paths=active_paths, **options,
            )

        if fetch:
            return compute()
        path = Path(worktree_path)
        active = _is_active(worktree_path, active_paths)
        upstream = f"{remote}/{default_branch}"
        memo_key = ("classify", worktree_path, branch, remote, default_branch, active)
        if fresh:
            _refs.clear_cherry_backoff(worktree_path)
        else:
            hit = _lookup(
                memo_key, selected,
                lambda: _classify_stamp(path, active, upstream, packed_reads, branch=branch),
                dirty_count=None if active else (
                    lambda: _dirty_count(path, options.get("observation_deadline"))
                ),
            )
            if isinstance(hit, WorktreeStateInfo):
                return dataclasses.replace(hit)
        packed_reads.invalidate_checkout(path)
        _discard(memo_key)
        before = _classify_stamp(path, active, upstream, branch=branch)
        with _refs.reuse_verdict() as verdict:
            info = compute()
        if (
            (verdict.reusable or verdict.provisional_ttl is not None)
            and before is not None and info.state in _STORABLE
            and before.short is not _UNMODELLED and info.current_branch == before.short
            and _classify_stamp(path, active, upstream, branch=branch) == before
        ):
            _store(
                memo_key, before, dataclasses.replace(info),
                provisional_ttl=None if verdict.reusable else verdict.provisional_ttl,
            )
        return info

    return classify


def _provisional_max_age(tier: Tier, provisional_ttl: float | None) -> float | None:
    """Reuse bound for a display fallback whose capped probe did not finish.

    The fallback must survive at least the tier's dirty-recheck window.
    Otherwise a roster pass longer than the probe backoff expires every
    fallback before the next pass, and each pass repeats its slow probes.
    Lookups apply the current tier, so a tier change rebounds the entry.
    """
    if provisional_ttl is None:
        return None
    return max(provisional_ttl, tier.dirty_ttl)


def snapshot(path: str, worktree_id: str, compute: Callable[[str], dict[str, str]]) -> dict[str, str]:
    """``compute(path)``, reused inside a scope while its stamp is unchanged.

    Reuse never outlasts the tier's ``dirty_ttl``. Successful snapshots and
    uncommitted-content refusals (``ValueError``) are reused; transient Git
    failures are always recomputed.
    """
    scope = _SCOPE.get()
    tier = None if scope is None else scope.tiers.get(worktree_id)
    if scope is None or tier is None:
        return compute(path)
    memo_key = ("snapshot", path)
    checkout = Path(path)
    if worktree_id not in scope.fresh:
        # Without a cheap recheck, the dirty backstop bounds snapshot reuse.
        hit = _lookup(
            memo_key, tier, lambda: _snapshot_stamp(checkout, scope.packed),
            max_age=min(tier.max_age, tier.dirty_ttl),
        )
        if isinstance(hit, ValueError):
            raise ValueError(*hit.args)
        if isinstance(hit, dict):
            return dict(hit)
    scope.packed.invalidate_checkout(checkout)
    _discard(memo_key)
    before = _snapshot_stamp(checkout)
    try:
        result = compute(path)
    except ValueError as refusal:
        if before is not None and _snapshot_stamp(checkout) == before:
            _store(memo_key, before, ValueError(*refusal.args))
        raise
    if before is not None and _snapshot_stamp(checkout) == before:
        _store(memo_key, before, dict(result))
    return result


def clear() -> None:
    with _lock:
        _entries.clear()


def _lookup(
    memo_key: tuple[Any, ...],
    tier: Tier,
    stamp: Callable[[], _Stamp | None],
    *,
    dirty_count: Callable[[], int | None] | None = None,
    max_age: float | None = None,
) -> Any:
    now = _clock()
    with _lock:
        entry = _entries.get(memo_key)
        if entry is None:
            return None
        effective_max = tier.max_age if max_age is None else max_age
        provisional_max_age = _provisional_max_age(tier, entry.provisional_ttl)
        if provisional_max_age is not None:
            effective_max = min(effective_max, provisional_max_age)
        if now - entry.stored_at >= effective_max:
            del _entries[memo_key]
            return None
    current = stamp()
    if current is None or current.local != entry.stamp.local:
        _drop(memo_key, entry)
        return None
    if current.upstream != entry.stamp.upstream and (
        entry.provisional_ttl is not None or now - entry.stored_at >= tier.upstream_grace
    ):
        _drop(memo_key, entry)
        return None
    if dirty_count is not None and now - entry.verified_at >= tier.dirty_ttl:
        if dirty_count() != entry.value.dirty:
            _drop(memo_key, entry)
            return None
        entry.verified_at = now
    with _lock:
        if _entries.get(memo_key) is entry:
            _entries.move_to_end(memo_key)
    return entry.value


def _store(
    memo_key: tuple[Any, ...], stamp: _Stamp, value: Any,
    *, provisional_ttl: float | None = None,
) -> None:
    now = _clock()
    with _lock:
        _entries[memo_key] = _Entry(stamp, value, now, now, provisional_ttl=provisional_ttl)
        _entries.move_to_end(memo_key)
        while len(_entries) > MAX_ENTRIES:
            _entries.popitem(last=False)


def _discard(memo_key: tuple[Any, ...]) -> None:
    """Forget ``memo_key`` before recomputing, so only a new answer can replace it."""
    with _lock:
        _entries.pop(memo_key, None)


def _drop(memo_key: tuple[Any, ...], entry: _Entry) -> None:
    with _lock:
        if _entries.get(memo_key) is entry:
            del _entries[memo_key]


def _is_active(worktree_path: str, active_paths: set[str] | None) -> bool:
    if active_paths is None:
        return False
    norm = worktree_path.rstrip("/\\")
    if git_ops._windows_observation():
        return any(norm.lower() == candidate.lower() for candidate in active_paths)
    return norm in active_paths


def _has_replace_refs(packed: dict[str, str]) -> bool:
    return any(name.startswith("refs/replace/") for name in packed)


def _file_identity(target: Path) -> tuple[int, ...] | None:
    try:
        stat = os.stat(target)
    except OSError:
        return None
    return stat.st_ino, stat.st_dev, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _layout(
    path: Path,
    packed_reads: _PackedReads | None = None,
    *,
    require_branch: bool = False,
) -> tuple[Path, Path, dict[str, str], str] | None:
    """Git dirs, packed refs and raw ``HEAD`` when the layout is modelable."""
    dirs = _refs._git_dirs(path)
    if dirs is None:
        return None
    git_dir, common = dirs
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip(_refs._WS)
    except (OSError, UnicodeDecodeError):
        return None
    short = _short(head)
    if short is _UNMODELLED or (require_branch and not isinstance(short, str)):
        return None
    if packed_reads is None:
        if any((common / name).exists() for name in ("reftable", "info/grafts", "refs/replace")):
            return None
        packed = _refs._packed_refs(common)
        if packed is None or _has_replace_refs(packed):
            return None
    else:
        if not packed_reads.common_guards_ok(common):
            return None
        read = packed_reads.shared(common)
        if read is None or read[1]:
            return None
        packed = read[0]
    return git_dir, common, packed, head


def _short(head: str) -> object:
    if not head.startswith("ref:"):
        return None if _refs._is_object_id(head) else _UNMODELLED
    refname = head[len("ref:"):].strip(_refs._WS)
    return refname[len(_HEADS):] if refname.startswith(_HEADS) else _UNMODELLED


def _content(
    path: Path, git_dir: Path, common: Path, packed_reads: _PackedReads | None = None,
) -> tuple[Any, ...] | None:
    """Stamps of the files ``git status`` reads before walking the tree."""
    settings = (
        packed_reads.shared_settings(git_dir, common)
        if packed_reads is not None
        else _refs._settings(git_dir, common)
    )
    if settings is None:
        return None
    try:
        index = (git_dir / "index").stat()
        index_stamp: tuple[int, int, int] | None = (index.st_mtime_ns, index.st_size, index.st_ino)
    except FileNotFoundError:
        index_stamp = None
    except OSError:
        return None
    try:
        root = path.stat().st_mtime_ns
    except OSError:
        return None
    if packed_reads is not None:
        ignores = packed_reads.shared_ignores(common)
        if ignores is None:
            return None
        exclude_stamp, xdg_ignore_stamp = ignores
    else:
        try:
            home = Path.home()
        except RuntimeError:
            return None
        xdg_ignore = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "git" / "ignore"
        exclude_stamp = _refs._stamp(common / "info" / "exclude")
        xdg_ignore_stamp = _refs._stamp(xdg_ignore)
    return (
        index_stamp, root, settings, _refs._stamp(path / ".gitignore"),
        exclude_stamp, xdg_ignore_stamp,
    )


def _classify_stamp(
    path: Path,
    active: bool,
    upstream: str,
    packed_reads: _PackedReads | None = None,
    *,
    branch: str | None = None,
) -> _Stamp | None:
    inherited = _refs._inherited_config()
    layout = (
        _layout(path, packed_reads, require_branch=not active and not branch)
        if inherited is not None else None
    )
    if layout is None:
        return None
    git_dir, common, packed, head = layout
    short = _short(head)
    if active:
        return _Stamp((head, inherited), None, short)
    target_branch = short if isinstance(short, str) else branch
    if not isinstance(target_branch, str) or not target_branch:
        return None
    # Probes name the branch by its short name, so it must resolve as Git would.
    resolved_branch = (
        packed_reads.resolve_ref(target_branch, git_dir, common, packed)
        if packed_reads is not None
        else _refs._resolve(target_branch, git_dir, common, packed)
    )
    content = _content(path, git_dir, common, packed_reads)
    if resolved_branch is None or resolved_branch[0] != _HEADS + target_branch or content is None:
        return None
    if packed_reads is not None:
        packed_reads.store_checkout(path, layout, content, {target_branch: resolved_branch})
    # An ambiguous or missing upstream resolves to nothing, so its moves would
    # be invisible to the stamp.
    resolved_upstream = (
        packed_reads.resolve_upstream(upstream, git_dir, common, packed)
        if packed_reads is not None
        else _refs._resolve(upstream, git_dir, common, packed)
    )
    if resolved_upstream is None:
        return None
    local = (
        head, inherited, resolved_branch, _refs._stamp(common / "logs" / resolved_branch[0]),
        _refs._stamp(common / "shallow"), content,
    )
    return _Stamp(local, resolved_upstream, short)


def _snapshot_stamp(path: Path, packed_reads: _PackedReads | None = None) -> _Stamp | None:
    inherited = _refs._inherited_config()
    if inherited is None:
        return None
    cached = packed_reads.cached_checkout(path) if packed_reads is not None else None
    if cached is not None:
        c_layout, content, resolved_refs = cached
        git_dir, common, packed, head = c_layout
        short = _short(head)
        if short is _UNMODELLED:
            return None
        branch = None
        if isinstance(short, str):
            full_name = _HEADS + short
            if full_name in resolved_refs:
                branch = resolved_refs[full_name]
            else:
                branch = packed_reads.resolve_ref(full_name, git_dir, common, packed) if packed_reads is not None else _refs._resolve(full_name, git_dir, common, packed)
                resolved_refs[full_name] = branch
            if branch is None:
                return None
        if content is None:
            content = _content(path, git_dir, common, packed_reads)
        if content is None:
            return None
        return _Stamp((head, inherited, branch, content), None, short)
    layout = _layout(path, packed_reads)
    if layout is None:
        return None
    git_dir, common, packed, head = layout
    short = _short(head)
    if short is _UNMODELLED:
        return None
    branch = None
    if isinstance(short, str):
        branch = (
            packed_reads.resolve_ref(_HEADS + short, git_dir, common, packed)
            if packed_reads is not None
            else _refs._resolve(_HEADS + short, git_dir, common, packed)
        )
        if branch is None:
            return None
    content = _content(path, git_dir, common, packed_reads)
    if content is None:
        return None
    return _Stamp((head, inherited, branch, content), None, short)


def _dirty_count(path: Path, observation_deadline: float | None) -> int | None:
    """The classifier's own dirty count, or ``None`` when it cannot be read."""
    try:
        options: _GitProbeOptions = (
            cast(_GitProbeOptions, git_ops._observation_options(
                git_ops._observation_deadline(observation_deadline),
            )) if git_ops._windows_observation()
            else {"timeout": git_ops._CLASSIFY_GIT_TIMEOUT}
        )
        result = git_ops.git("status", "--porcelain", cwd=path, check=False, **options)
    except (subprocess.TimeoutExpired, push_timeout.ObservationUnavailable, git_ops.GitError, OSError):
        return None
    if result.returncode != 0:
        return None
    return sum(1 for line in result.stdout.splitlines() if line.strip())
