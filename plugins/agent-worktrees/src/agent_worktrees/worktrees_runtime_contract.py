"""Contract constants, request validation, and pure helpers for current-roster runtime."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from . import app_footprint, config as cfg
from . import worktrees_observation_contract as observations
from .worktrees_projection import _identity
from .worktrees_projection_index import ProjectionError, ProjectionUnavailable, Selection

_Document = dict[str, Any]


class PublicationEpochChanged(ProjectionUnavailable):
    """Same-generation publication conflicted with an intervening state change."""


CONTRACT_VERSION = 1
READ_ACTION = "worktrees-read"
CAPABILITY = "worktrees-current-v1"
CHARTER_CAPABILITY = "worktrees-charter-v1"
_FRESHNESS_FLOOR_SECONDS = 45.0
_FIELDS = frozenset({
    "contract_version", "project", "worktree_id", "codename",
    "status_filter", "platform_filter", "include_missing",
    "include_charter", "bootstrap", "passive", "refresh_id",
})


def request_selection(payload: _Document) -> tuple[str, _Document]:
    if not isinstance(payload, dict) or set(payload) - _FIELDS:
        raise ProjectionError("invalid current-roster request fields")
    if type(payload.get("contract_version")) is not int:
        raise ProjectionError("missing current-roster contract version")
    if payload["contract_version"] not in (CONTRACT_VERSION, observations.VERSION):
        raise ProjectionError("unsupported current-roster contract version")
    project = _identity(payload.get("project"), name="project")
    if cfg._PROJECT_NAME_RE.fullmatch(project) is None:
        raise ProjectionError("invalid project")
    selection: _Document = {}
    for name in ("worktree_id", "codename", "status_filter", "platform_filter"):
        value = payload.get(name)
        selection[name] = value
    include_missing = payload.get("include_missing", True)
    if type(include_missing) is not bool:
        raise ProjectionError("invalid include_missing")
    selection["include_missing"] = include_missing
    for flag in ("bootstrap", "passive", "include_charter"):
        if flag in payload and type(payload[flag]) is not bool:
            raise ProjectionError(f"invalid {flag}")
    Selection(**selection)
    if selection["worktree_id"] is not None and selection["codename"] is not None:
        raise ProjectionError("current-roster selectors are mutually exclusive")
    if "refresh_id" in payload:
        refresh_id = payload["refresh_id"]
        if (
            not isinstance(refresh_id, str) or len(refresh_id) != 32
            or any(c not in "0123456789abcdef" for c in refresh_id)
            or selection["worktree_id"] is None
            or payload.get("passive") is True or payload.get("bootstrap") is True
        ):
            raise ProjectionError(
                "point refresh requires an exact selection and a valid request ID",
            )
    return project, selection


def freshness_bound_for(interval: float) -> float:
    """How long a project's last publication may prove a passive read current."""
    return max(_FRESHNESS_FLOOR_SECONDS, 3.0 * float(interval))


def owner_generation(db_path: Path) -> str | None:
    """Read one ownership slot, only after the monitor has won election."""
    if not db_path.exists():
        return None
    try:
        with closing(
            sqlite3.connect(
                app_footprint.sqlite_file_uri(db_path, "mode=ro"),
                uri=True,
                timeout=0.1,
            )
        ) as conn:
            row = conn.execute(
                "SELECT generation FROM worktrees_projection_owner WHERE singleton=1",
            ).fetchone()
    except sqlite3.Error as exc:
        raise ProjectionUnavailable(f"current-roster owner unavailable: {exc}") from exc
    if row is None:
        return None
    generation = row[0]
    if (
        not isinstance(generation, str)
        or len(generation) != 32
        or any(c not in "0123456789abcdef" for c in generation)
    ):
        raise ProjectionError("invalid current-roster owner generation")
    return generation


def label_passive_freshness(
    result: _Document,
    refreshed_at: float | None,
    *,
    now: float,
    bound: float,
    label: bool = True,
) -> None:
    """Annotate passive freshness age and mark overdue demand-free reads stale."""
    age = None if refreshed_at is None else max(0.0, now - refreshed_at)
    result["projection"] = {
        **result["projection"],
        "freshness": {
            "refreshed_age_s": None if age is None else round(age, 3),
            "bound_s": bound,
        },
    }
    if not label or "availability" in result:
        return
    if age is None:
        reason = "current roster has not been refreshed by this resident"
    elif age > bound:
        reason = f"current roster refresh overdue ({age:.0f}s > {bound:.0f}s)"
    else:
        return
    result["availability"] = {"status": "stale", "reason": reason}


def set_claim_dependencies(
    project: str,
    claim_dependencies: Iterable[str],
    project_dependencies: dict[str, set[str]],
    dependent_projects: dict[str, set[str]],
) -> None:
    """Update forward and reverse cross-project claim dependency edges."""
    new_deps = {dep for dep in claim_dependencies if dep and dep != project}
    old_deps = project_dependencies.get(project, set())
    for removed in old_deps - new_deps:
        parents = dependent_projects.get(removed)
        if parents is not None:
            parents.discard(project)
            if not parents:
                dependent_projects.pop(removed, None)
    for added in new_deps - old_deps:
        dependent_projects.setdefault(added, set()).add(project)
    if new_deps:
        project_dependencies[project] = new_deps
    else:
        project_dependencies.pop(project, None)


def affected_projects(project: str, dependent_projects: dict[str, set[str]]) -> set[str]:
    """Return ``project`` plus every transitive dependent project."""
    affected = {project}
    stack = [project]
    while stack:
        current = stack.pop()
        for parent in dependent_projects.get(current, ()):
            if parent not in affected:
                affected.add(parent)
                stack.append(parent)
    return affected


def epoch_changed(
    epoch: tuple[Any, ...],
    *,
    generation: str,
    publication_epoch: int,
    activation_epoch: int,
    publication_writers: int,
    project_writers: dict[str, int],
    project_epochs: dict[str, int],
    project: str | None = None,
    dependency_epochs: dict[str, int] | None = None,
    project_untargeted_epochs: dict[str, int] | None = None,
    new_dependencies: Iterable[str] | None = None,
) -> bool:
    """True if state changed since *epoch* was captured (while still admitted)."""
    if publication_writers or (project is not None and project_writers.get(project, 0)):
        return True
    if project is not None:
        current: tuple[Any, ...] = (
            (generation, publication_epoch, project_epochs.get(project, 0), activation_epoch)
            if len(epoch) == 4
            else (generation, publication_epoch, project_epochs.get(project, 0))
        )
    else:
        current = (
            (generation, publication_epoch, activation_epoch)
            if len(epoch) == 3
            else (generation, publication_epoch)
        )
    if epoch != current:
        return True
    if dependency_epochs:
        new_deps = set(new_dependencies or ())
        for dep, dep_epoch in dependency_epochs.items():
            if project_writers.get(dep, 0):
                return True
            if project_untargeted_epochs is None or dep in new_deps:
                if project_epochs.get(dep, 0) != dep_epoch:
                    return True
            elif project_untargeted_epochs.get(dep, 0) > dep_epoch:
                return True
    return False


def untargeted_mid_sweep_changed(
    epoch: tuple[Any, ...],
    *,
    project: str,
    publication_epoch: int,
    publication_writers: int,
    project_writers: dict[str, int],
    project_epochs: dict[str, int],
    project_untargeted_epochs: dict[str, int],
    dependency_epochs: dict[str, int] | None,
    new_dependencies: Iterable[str] | None = None,
) -> bool:
    """True when an untargeted invalidation or active writer overlapped ``epoch``."""
    if publication_writers or project_writers.get(project, 0):
        return True
    if publication_epoch != epoch[1]:
        return True
    if len(epoch) >= 3 and project_untargeted_epochs.get(project, 0) > epoch[2]:
        return True
    if dependency_epochs:
        new_deps = set(new_dependencies or ())
        for dep, dep_ep in dependency_epochs.items():
            if project_writers.get(dep, 0):
                return True
            if dep in new_deps:
                if project_epochs.get(dep, 0) != dep_ep:
                    return True
            elif project_untargeted_epochs.get(dep, 0) > dep_ep:
                return True
    return False


def age_changed_pending(
    changed_pending: dict[str, int],
    projects: set[str],
    *,
    deferred: set[str],
    retry_sweeps: int,
) -> tuple[list[str], set[str]]:
    """Advance retry counters for non-deferred pending projects and return ``(expired, pending)``."""
    for project in projects:
        changed_pending[project] = 0
    expired = [p for p, s in changed_pending.items() if s >= retry_sweeps and p not in deferred]
    for project in expired:
        del changed_pending[project]
    for project in changed_pending:
        if project not in deferred:
            changed_pending[project] += 1
    return expired, set(changed_pending)


class SnapshotRootIndex:
    """Cached lexical + canonical worktree-root index refreshed off ``state_lock``."""

    _ALIAS_CACHE_LIMIT = 512
    _DEFAULT_ALIAS_TTL_S = 30.0

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        alias_ttl: float = _DEFAULT_ALIAS_TTL_S,
    ) -> None:
        self._clock = clock
        self._alias_ttl = max(0.0, float(alias_ttl))
        self._lock = threading.Lock()
        self._project_paths: dict[str, tuple[str, ...]] = {}
        self._root_projects: dict[str, str | None] = {}
        self._root_real_cache: dict[str, str] = {}
        self._norm_roots: tuple[tuple[str, str], ...] = ()
        self._real_roots: tuple[tuple[str, str], ...] = ()
        self._alias_cache: dict[str, tuple[str | None, float]] = {}

    def _rebuild_locked(self) -> None:
        norm_roots: list[tuple[str, str]] = []
        real_roots: list[tuple[str, str]] = []
        seen_norm: set[str] = set()
        seen_real: set[str] = set()
        active_raw: set[str] = set()
        identity_owners: dict[str, set[str]] = {}
        raw_identities: dict[str, set[str]] = {}
        for proj, paths in self._project_paths.items():
            for raw in paths:
                active_raw.add(raw)
                norm = os.path.normcase(os.path.normpath(raw)).rstrip("/\\")
                real = self._root_real_cache.get(raw)
                ids = raw_identities.setdefault(raw, set())
                if norm:
                    ids.add(norm)
                    identity_owners.setdefault(norm, set()).add(proj)
                    if norm not in seen_norm:
                        seen_norm.add(norm)
                        norm_roots.append((norm, raw))
                if real:
                    ids.add(real)
                    identity_owners.setdefault(real, set()).add(proj)
                    if real not in seen_real:
                        seen_real.add(real)
                        real_roots.append((real, raw))
        for stale in [k for k in self._root_real_cache if k not in active_raw]:
            self._root_real_cache.pop(stale, None)
        norm_roots.sort(key=lambda item: len(item[0]), reverse=True)
        real_roots.sort(key=lambda item: len(item[0]), reverse=True)
        self._norm_roots = tuple(norm_roots)
        self._real_roots = tuple(real_roots)
        self._root_projects = {}
        for raw, ids in raw_identities.items():
            owners: set[str] = set()
            for ident in ids:
                owners.update(identity_owners.get(ident, ()))
            self._root_projects[raw] = next(iter(owners)) if len(owners) == 1 else None
        self._alias_cache.clear()

    def set_project(
        self, project: str, record_heads: dict[str, dict[str, Any]],
        *, refresh_canonical: bool = False,
    ) -> None:
        raw_paths = tuple(
            str(h["workspace"]) for h in record_heads.values() if h.get("workspace")
        )
        with self._lock:
            if not refresh_canonical and self._project_paths.get(project) == raw_paths:
                return
            to_resolve = list(raw_paths) if refresh_canonical else [
                p for p in raw_paths if p not in self._root_real_cache
            ]
        resolved: dict[str, str] = {}
        for raw in to_resolve:
            try:
                r_norm = os.path.normcase(os.path.realpath(raw)).rstrip("/\\")
            except OSError:
                r_norm = ""
            if r_norm:
                resolved[raw] = r_norm
        with self._lock:
            if refresh_canonical:
                for raw in raw_paths:
                    if raw in resolved:
                        self._root_real_cache[raw] = resolved[raw]
                    else:
                        self._root_real_cache.pop(raw, None)
            else:
                self._root_real_cache.update(resolved)
            self._project_paths[project] = raw_paths
            self._rebuild_locked()

    def remove_project(self, project: str) -> None:
        with self._lock:
            if project in self._project_paths:
                del self._project_paths[project]
                self._rebuild_locked()

    def clear(self) -> None:
        with self._lock:
            self._project_paths.clear()
            self._root_projects.clear()
            self._root_real_cache.clear()
            self._norm_roots = ()
            self._real_roots = ()
            self._alias_cache.clear()

    def project_for(self, path: str | None) -> str | None:
        """Resolve ``path`` to its unique owning project from published worktree roots."""
        if not path:
            return None
        matched, ok = self.match((path,))
        if not ok or len(matched) != 1:
            return None
        with self._lock:
            return self._root_projects.get(matched[0])

    def wrap_resolver(
        self, resolve: Callable[[str], str | None],
    ) -> Callable[[str], str | None]:
        """Fall back to published snapshot worktree roots when ``resolve`` returns None."""
        def _wrapped(path: str) -> str | None:
            try:
                candidate = resolve(path)
            except Exception:
                candidate = None
            if isinstance(candidate, str) and candidate:
                return candidate
            return self.project_for(path)

        return _wrapped

    @staticmethod
    def _prefix_match(target_norm: str, roots: tuple[tuple[str, str], ...]) -> str | None:
        sep = os.sep
        for root_norm, root_raw in roots:
            if target_norm == root_norm or target_norm.startswith(root_norm + sep):
                return root_raw
        return None

    def match(
        self, paths: Iterable[str], *, fallback_cwd: str | None = None,
    ) -> tuple[tuple[str, ...], bool]:
        with self._lock:
            norm_roots = self._norm_roots
            real_roots = self._real_roots
        if not norm_roots:
            return (), False
        now = self._clock()
        matched: list[str] = []
        matched_seen: set[str] = set()
        all_matched = True
        any_path = False
        for raw in paths:
            if not raw:
                continue
            any_path = True
            candidate = os.path.join(fallback_cwd, raw) if (fallback_cwd and not os.path.isabs(raw)) else raw
            norm = os.path.normcase(os.path.normpath(candidate)).rstrip("/\\")
            hit = self._prefix_match(norm, norm_roots)
            if hit is None and real_roots:
                cached_entry: tuple[str | None, float] | None = None
                with self._lock:
                    if self._norm_roots is norm_roots:
                        cached_entry = self._alias_cache.get(norm)
                if cached_entry is not None and now < cached_entry[1]:
                    hit = cached_entry[0]
                else:
                    try:
                        cand_real = os.path.normcase(os.path.realpath(candidate)).rstrip("/\\")
                    except OSError:
                        cand_real = ""
                    hit = self._prefix_match(cand_real, real_roots) if cand_real else None
                    if self._alias_ttl > 0:
                        with self._lock:
                            if self._norm_roots is norm_roots:
                                if len(self._alias_cache) >= self._ALIAS_CACHE_LIMIT:
                                    self._alias_cache.clear()
                                self._alias_cache[norm] = (hit, now + self._alias_ttl)
            if hit is None:
                all_matched = False
            elif hit not in matched_seen:
                matched_seen.add(hit)
                matched.append(hit)
        return tuple(matched), (any_path and all_matched)


def settle_unready_tokens(
    project: str,
    unready_tokens: dict[str, set[str]],
    attempted_unready: dict[str, set[str]],
    *,
    is_ready: Callable[[str, str], bool],
) -> None:
    """Move still-unresolved observation tokens to cooldown tracking and clear ready ones."""
    tokens = unready_tokens.pop(project, None)
    attempted = attempted_unready.get(project)
    if attempted is not None:
        for tok in list(attempted):
            wid = tok.removeprefix("unready:")
            if wid != "*" and is_ready(project, wid):
                attempted.discard(tok)
        if not attempted:
            attempted_unready.pop(project, None)
    if tokens:
        unresolved = {
            tok for tok in tokens
            if (wid := tok.removeprefix("unready:")) == "*" or not is_ready(project, wid)
        }
        if unresolved:
            attempted_unready.setdefault(project, set()).update(unresolved)


def native_write_project(
    payload: _Document,
    project_resolver: Callable[[str], str | None] | None,
) -> str | None:
    """Infer the target project for a scoped native tracking write."""
    verb = payload.get("verb") if isinstance(payload, dict) else None
    if not isinstance(verb, str) or not verb:
        return None
    if not verb.startswith(
        (
            "status_disposition_", "follow_up_", "effort_", "session_", "launch_",
            "claim_", "resource_", "worktree_allocation",
        ),
    ):
        return None
    args = payload.get("args")
    if not isinstance(args, dict):
        return None
    for key in ("project", "repo"):
        candidate = args.get(key)
        if isinstance(candidate, str) and candidate and cfg._PROJECT_NAME_RE.fullmatch(candidate):
            return candidate
    if project_resolver is not None:
        for key in ("yaml_path", "worktree_path", "path"):
            raw = args.get(key)
            if isinstance(raw, str) and raw:
                try:
                    resolved = project_resolver(raw)
                    if isinstance(resolved, str) and resolved:
                        return resolved
                except Exception:
                    pass
    yaml_path = args.get("yaml_path")
    if isinstance(yaml_path, str) and yaml_path:
        # Tracking files live at <projects_root>/<project>/worktrees/<id>.yaml.
        parts = Path(yaml_path).parts
        if len(parts) >= 3 and parts[-2] == "worktrees":
            candidate = parts[-3]
            if cfg._PROJECT_NAME_RE.fullmatch(candidate):
                try:
                    expected_dir = (cfg.project_dir(candidate) / "worktrees").resolve()
                    if Path(yaml_path).parent.resolve() == expected_dir:
                        return candidate
                except Exception:
                    pass
    return None


def native_write_target(
    payload: _Document,
    project: str | None,
    worktree_path_for: Callable[[str, str], str | None],
) -> tuple[str | None, str | None]:
    """Return ``(target_path, target_worktree_id)`` for a scoped native tracking write."""
    if not project or not isinstance(payload, dict):
        return None, None
    args = payload.get("args")
    if not isinstance(args, dict):
        return None, None
    target_wid = args.get("worktree_id")
    wid = target_wid if isinstance(target_wid, str) and target_wid else None
    for key in ("worktree_path", "path"):
        raw = args.get(key)
        if isinstance(raw, str) and raw:
            return raw, wid
    yaml_path = args.get("yaml_path")
    if isinstance(yaml_path, str) and yaml_path:
        if wid is None and yaml_path.endswith(".yaml"):
            stem = Path(yaml_path).stem
            if stem and "/" not in stem and "\\" not in stem:
                wid = stem
        return yaml_path, wid
    if wid is not None:
        return worktree_path_for(project, wid), wid
    return None, None


_SAVED_IDENTITIES_LOCAL = threading.local()
_SAVED_IDENTITIES_LIMIT = 64
_NATIVE_WRITE_PARENTS: ContextVar[
    tuple[str, frozenset[str], str | None, dict[str, tuple[str, ...]] | None] | None
] = ContextVar("worktrees_native_write_parents", default=None)


def _norm_target_path(path: str) -> str:
    return os.path.normcase(os.path.normpath(path)).rstrip("/\\")


def note_saved_worktree_identity(path: str | None, worktree_id: str | None) -> None:
    """Record ``path -> worktree_id`` on the saving thread for its upcoming ``note_changed`` wake."""
    if not isinstance(path, str) or not path:
        return
    from . import resident_push

    if resident_push._changed is None:
        return
    wid = worktree_id if isinstance(worktree_id, str) and worktree_id else None
    norm = _norm_target_path(path)
    mapping: dict[str, str | None] | None = getattr(_SAVED_IDENTITIES_LOCAL, "map", None)
    if mapping is None:
        mapping = {}
        _SAVED_IDENTITIES_LOCAL.map = mapping
    if norm in mapping:
        if mapping[norm] != wid:
            mapping[norm] = None
    else:
        if len(mapping) >= _SAVED_IDENTITIES_LIMIT:
            mapping.clear()
        mapping[norm] = wid


def _pop_saved_worktree_identity(norm_key: str) -> str | None:
    mapping: dict[str, str | None] | None = getattr(_SAVED_IDENTITIES_LOCAL, "map", None)
    if not mapping:
        return None
    return mapping.pop(norm_key, None)


@contextmanager
def native_write_parents_scope(
    project: str | None,
    payload: _Document,
    incremental: Any,
    parent_targets: dict[str, tuple[str, ...]] | None,
) -> Iterator[None]:
    """Share resolved ``parent_targets`` and child identity from ``native_compute`` to ``note_changed``."""
    if project is None or parent_targets is None:
        yield
        return
    t_path, t_wid = native_write_target(payload, project, incremental.worktree_path_for)
    known: set[str] = set()
    args = payload.get("args") if isinstance(payload, dict) else None
    if isinstance(args, dict):
        for key in ("worktree_path", "path", "yaml_path"):
            raw = args.get(key)
            if isinstance(raw, str) and raw:
                known.add(_norm_target_path(raw))
    if t_path:
        known.add(_norm_target_path(t_path))
    if t_wid:
        snap_ws = incremental.worktree_path_for(project, t_wid)
        if snap_ws:
            known.add(_norm_target_path(snap_ws))
    token = _NATIVE_WRITE_PARENTS.set((project, frozenset(known), t_wid, parent_targets))
    try:
        yield
    finally:
        _NATIVE_WRITE_PARENTS.reset(token)


def resolve_note_changed_parents(
    incremental: Any,
    resolved_project: str | None,
    key: str | None,
) -> dict[str, tuple[str, ...]]:
    """Resolve claiming parents for ``note_changed``, reusing in-flight native-write scope when matched."""
    if key is None or resolved_project is None:
        return {}
    norm_key = _norm_target_path(key)
    wid = _pop_saved_worktree_identity(norm_key)
    native = _NATIVE_WRITE_PARENTS.get()
    if native is not None and native[0] == resolved_project and native[3] is not None:
        if (wid is not None and native[2] is not None and wid == native[2]) or norm_key in native[1]:
            return native[3]
    from . import worktrees_sweep_tiers

    return worktrees_sweep_tiers.claiming_parent_paths_for_target(
        incremental, resolved_project, key, target_worktree_id=wid,
    )


def resolve_native_compute_parents(
    payload: _Document, project: str | None, incremental: Any,
) -> dict[str, tuple[str, ...]] | None:
    """Resolve claiming parent worktree paths for a scoped native tracking write."""
    if project is None:
        return None
    t_path, t_wid = native_write_target(payload, project, incremental.worktree_path_for)
    if not (t_path or t_wid):
        return None
    from . import worktrees_sweep_tiers

    return worktrees_sweep_tiers.claiming_parent_paths_for_target(
        incremental, project, t_path, target_worktree_id=t_wid,
    )


def enter_native_compute_epochs(
    project: str,
    affected: Iterable[str],
    parent_targets: dict[str, tuple[str, ...]] | None,
    project_epochs: dict[str, int],
    project_untargeted_epochs: dict[str, int],
    project_writers: dict[str, int],
) -> list[tuple[str, bool]]:
    """Bump per-project epochs/writers for a native write, avoiding spurious parent full-sweeps."""
    touched: list[tuple[str, bool]] = []
    for name in affected:
        if name != project and parent_targets is not None and name in parent_targets:
            if not parent_targets[name]:
                continue
            project_epochs[name] = project_epochs.get(name, 0) + 1
            project_writers[name] = project_writers.get(name, 0) + 1
            touched.append((name, False))
            continue
        next_ep = project_epochs.get(name, 0) + 1
        project_epochs[name] = next_ep
        untargeted = name != project
        if untargeted:
            project_untargeted_epochs[name] = next_ep
        project_writers[name] = project_writers.get(name, 0) + 1
        touched.append((name, untargeted))
    return touched


def exit_native_compute_epochs(
    project: str,
    touched: Iterable[tuple[str, bool]],
    parent_targets: dict[str, tuple[str, ...]] | None,
    project_epochs: dict[str, int],
    project_untargeted_epochs: dict[str, int],
    project_writers: dict[str, int],
    *,
    succeeded: bool,
    changed_all: bool,
    changed_paths: set[str],
    changed_projects: set[str],
    targeted_projects: set[str],
    path_limit: int,
) -> None:
    """Release per-project writers and queue targeted claiming-parent paths on success."""
    for name, untargeted in touched:
        next_ep = project_epochs.get(name, 0) + 1
        project_epochs[name] = next_ep
        if untargeted:
            project_untargeted_epochs[name] = next_ep
        remaining = project_writers.get(name, 1) - 1
        if remaining <= 0:
            project_writers.pop(name, None)
        else:
            project_writers[name] = remaining
        if succeeded and not untargeted and name != project and parent_targets:
            for parent_wt in parent_targets.get(name, ()):
                if not changed_all and (parent_wt in changed_paths or len(changed_paths) < path_limit):
                    changed_paths.add(parent_wt)
                    targeted_projects.add(name)
                else:
                    changed_projects.add(name)
