"""Best-effort bridge from a ``tracking_write`` verb handler (running inside
the resident status-monitor process) to that same process's live
segment-cache/wake-event, for an immediate (push) status-bar refresh instead
of waiting up to ``--interval`` seconds for the next periodic sweep.

``cmd_status_monitor`` (``status_monitor_cli.py``) calls :func:`bind` once at
startup with its own ``segment_cache``/wake ``threading.Event``. A verb
handler that runs IN-PROCESS inside the daemon when it serves a request (e.g.
``tracking_disposition_write.py``'s ``apply_status_disposition``, invoked via
``tracking_write.dispatch``) calls :func:`notify` after a successful write so
OTHER sessions' status bars refresh on the monitor's very next loop iteration
instead of waiting out the full backstop interval. A no-op before
:func:`bind` runs (e.g. the in-process fallback path with no resident daemon
reachable, or a bare unit test) -- always best-effort, never raises.
"""

from __future__ import annotations

import contextlib
import os
import threading
from collections.abc import Callable, Iterable
from typing import Any, cast

_wake_event: threading.Event | None = None
_segment_cache: Any = None
_changed: Callable[[str | None], None] | None = None


def bind(
    wake_event: threading.Event, segment_cache: Any,
    changed: Callable[[str | None], None] | None = None,
) -> None:
    """Register this process's resident monitor state (called once, at
    ``cmd_status_monitor`` startup). ``changed`` receives every notified path
    (``None`` meaning "all") so the resident can republish the affected
    project's current roster on its next sweep."""
    global _wake_event, _segment_cache, _changed
    _wake_event = wake_event
    _segment_cache = segment_cache
    _changed = changed


def reset() -> None:
    """Clear any bound state (test isolation; also safe as a defensive
    no-op if a future shutdown path wants to un-bind explicitly)."""
    global _wake_event, _segment_cache, _changed
    _wake_event = None
    _segment_cache = None
    _changed = None


def notify_local(path: str | None) -> bool:
    """Deliver to this process's bound owner without a loopback round trip."""
    if _changed is None:
        return False
    notify(path)
    return True


def notify(path: str | None) -> None:
    """Invalidate ``path``'s cached segment and wake the sweep loop early.

    Best-effort; a no-op when unbound. Never raises -- a verb transaction's
    own success must never depend on this purely-advisory side effect.
    """
    try:
        if path and _segment_cache is not None:
            _segment_cache.invalidate(path)
    except Exception:
        pass
    try:
        if _changed is not None:
            _changed(path or None)
    except Exception:
        pass
    try:
        if _wake_event is not None:
            _wake_event.set()
    except Exception:
        pass


def notify_ended(registry: dict[str, str], sessions: Iterable[str], live: Iterable[str]) -> None:
    """:func:`notify` each registered worktree whose mux session left ``live``.

    The sweep calls this before pruning ``sessions`` from ``registry``, so a
    mux deactivation republishes its project's roster without waiting for
    demand. A session still live (handed to the manager) has not ended.
    """
    for sess in sessions:
        path = registry.get(sess)
        if path and sess not in live:
            notify(path)


def changed_path_project(
    path: str, *, session_projects: dict[str, str], segment_cache: Any,
) -> str | None:
    """Map a notified worktree path to its project without changing the active one.

    Uses only in-memory caches and the projects registry (no Git), so a state
    change event never spawns work or touches Windows observation custody.
    ``None`` means unresolved; the runtime then republishes every project it
    serves rather than dropping the event.
    """
    from pathlib import Path

    from . import status_updater_cli

    project = session_projects.get(os.path.normcase(os.path.realpath(path)))
    if project:
        return project
    lookup = getattr(segment_cache, "project_for_observation_path", None)
    project = lookup(path) if lookup is not None else None
    if project:
        return cast(str, project)
    candidate = Path(path)
    anchors = [candidate]
    suffix = ".worktrees"
    if candidate.parent.name.endswith(suffix) and len(candidate.parent.name) > len(suffix):
        anchors.insert(0, candidate.parent.with_name(candidate.parent.name[: -len(suffix)]))
    for anchor in anchors:
        project = status_updater_cli._reverse_lookup_project(anchor)
        if project:
            return cast(str, project)
    return None


def project_resolver(
    session_projects: dict[str, str], segment_cache: Any,
) -> Callable[[str], str | None]:
    """Resolver for ``WorktreesRuntime.take_changed_projects`` in the sweep loop.

    State-change events republish their project on the next sweep without
    recording demand, so they never hold off idle retirement.
    """
    return lambda path: changed_path_project(
        path, session_projects=session_projects, segment_cache=segment_cache,
    )


class CachedProjectResolver:
    """Lock-safe in-memory project prefix resolver refreshed outside hot locks.

    Never reads registries or calls ``realpath`` on the hot path; unresolved
    paths return ``None`` so callers fall back to global invalidation.
    Refresh caches the prefix snapshot behind a TTL plus registry stat
    invalidation, with backoff on failed reads.
    """

    def __init__(
        self, session_projects: dict[str, str], segment_cache: Any,
        *, ttl: float = 60.0, retry_backoff: float = 15.0,
    ) -> None:
        self._session_projects = session_projects
        self._segment_cache = segment_cache
        self._ttl = float(ttl)
        self._retry_backoff = float(retry_backoff)
        self._lock = threading.Lock()
        self._prefixes: tuple[tuple[str, str], ...] = ()
        self._session_exact: dict[str, str] = {}
        self._session_prefixes: tuple[tuple[str, str], ...] = ()
        self._loaded = False
        self._last_refresh = 0.0
        self._last_stat: tuple[tuple[int, int] | None, tuple[int, int] | None] | None = None
        self._retry_after = 0.0
        self.refresh_sessions()

    @staticmethod
    def _norm(path: str) -> str:
        return os.path.normcase(os.path.abspath(path)).rstrip("/\\")

    def refresh_sessions(self) -> None:
        """Snapshot live ``session_projects`` on the sweep thread for lock-safe reads."""
        exact: dict[str, str] = {}
        pairs: list[tuple[str, str]] = []
        for sess_path, sess_proj in list(self._session_projects.items()):
            if (
                not isinstance(sess_path, str) or not sess_path
                or not isinstance(sess_proj, str) or not sess_proj
            ):
                continue
            sess_norm = self._norm(sess_path)
            if not sess_norm:
                continue
            exact[sess_norm] = sess_proj
            pairs.append((sess_norm, sess_proj))
        pairs.sort(key=lambda item: len(item[0]), reverse=True)
        with self._lock:
            self._session_exact = exact
            self._session_prefixes = tuple(pairs)

    @staticmethod
    def _file_sig(path: Any) -> tuple[int, int] | None:
        try:
            st = path.stat()
            return (st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            return None

    @staticmethod
    def _config_worktree_roots(
        project_name: str,
        cfg_mod: Any,
        *,
        repo_registry: Any = None,
        platform: str = "",
        project_anchor: str | None = None,
    ) -> list[str]:
        """Read the effective/default repo's anchor and worktree_root from ``config.yaml``."""
        try:
            config_path = cfg_mod.project_dir(project_name) / "config.yaml"
            if not config_path.is_file():
                return []
            import yaml

            raw = yaml.load(
                config_path.read_text(encoding="utf-8"),
                Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader),
            )
        except Exception:
            return []
        if not isinstance(raw, dict):
            return []
        machine_repos = raw.get("repos")
        if not isinstance(machine_repos, dict):
            machine_repos = {}
        default_name = project_name
        names = [n for n in machine_repos if isinstance(n, str) and isinstance(machine_repos[n], dict)]
        if default_name and default_name not in names:
            names.append(default_name)
        reg_repos = getattr(repo_registry, "repos", None)
        if not isinstance(reg_repos, dict):
            reg_repos = {}
        resolved: dict[str, tuple[str, str]] = {}
        for name in names:
            entry = machine_repos.get(name)
            entry_dict = entry if isinstance(entry, dict) else {}
            anchor = entry_dict.get("anchor")
            if (not isinstance(anchor, str) or not anchor) and name in reg_repos:
                anchor = reg_repos[name].local_path(platform)
            if (
                (not isinstance(anchor, str) or not anchor)
                and name == default_name
                and project_anchor
                and (default_name in machine_repos or not machine_repos)
            ):
                anchor = project_anchor
            if not isinstance(anchor, str) or not anchor:
                continue
            wr = entry_dict.get("worktree_root")
            resolved[name] = (
                anchor,
                wr if isinstance(wr, str) and wr else cfg_mod.derive_worktree_root(anchor),
            )
        selected = resolved.get(default_name)
        if selected is None and len(resolved) == 1:
            selected = next(iter(resolved.values()))
        if selected is not None:
            return [selected[0], selected[1]]
        if not machine_repos:
            top_root = raw.get("worktree_root")
            if isinstance(top_root, str) and top_root:
                return [top_root]
        return []

    def refresh(self) -> None:
        import time
        from . import config as cfg, installer, repos

        self.refresh_sessions()
        now = time.monotonic()
        if now < self._retry_after:
            return
        try:
            stat_sig = (
                self._file_sig(installer.projects_yaml_path()),
                self._file_sig(repos._repos_yaml_path()),
            )
        except Exception:
            self._retry_after = now + self._retry_backoff
            return
        if self._loaded and stat_sig == self._last_stat and (now - self._last_refresh) < self._ttl:
            return
        try:
            projects_data = installer.read_projects_registry(strict=True)
            projects = projects_data.get("projects", {}) if isinstance(projects_data, dict) else None
            repo_registry = repos.read_registry(strict=True)
            selected_platform = cfg.detect_platform()
        except Exception:
            self._retry_after = now + self._retry_backoff
            return
        if not isinstance(projects, dict):
            self._retry_after = now + self._retry_backoff
            return
        pairs: list[tuple[str, str]] = []
        seen_names: set[str] = set()
        for name, entry in projects.items():
            if not isinstance(name, str) or not name or not isinstance(entry, dict):
                continue
            seen_names.add(name)
            anchor = entry.get("anchor")
            if (not isinstance(anchor, str) or not anchor) and name in repo_registry.repos:
                anchor = repo_registry.repos[name].local_path(selected_platform)
            roots: list[str] = []
            if isinstance(anchor, str) and anchor:
                roots.extend((anchor, entry.get("worktree_root") or cfg.derive_worktree_root(anchor)))
            roots.extend(self._config_worktree_roots(
                name, cfg, repo_registry=repo_registry, platform=selected_platform,
                project_anchor=anchor if isinstance(anchor, str) and anchor else None,
            ))
            try:
                roots.append(str(cfg.tracking_dir(name)))
            except Exception:
                pass
            for root in roots:
                if isinstance(root, str) and root:
                    for candidate in {os.path.abspath(root), os.path.realpath(root)}:
                        norm = os.path.normcase(candidate).rstrip("/\\")
                        if norm:
                            pairs.append((norm, name))
        for name, repo_entry in repo_registry.repos.items():
            if not isinstance(name, str) or not name or name in seen_names:
                continue
            anchor = repo_entry.local_path(selected_platform)
            roots = []
            if isinstance(anchor, str) and anchor:
                roots.extend((anchor, cfg.derive_worktree_root(anchor)))
            roots.extend(self._config_worktree_roots(
                name, cfg, repo_registry=repo_registry, platform=selected_platform,
                project_anchor=anchor if isinstance(anchor, str) and anchor else None,
            ))
            try:
                roots.append(str(cfg.tracking_dir(name)))
            except Exception:
                pass
            for root in roots:
                if isinstance(root, str) and root:
                    for candidate in {os.path.abspath(root), os.path.realpath(root)}:
                        norm = os.path.normcase(candidate).rstrip("/\\")
                        if norm:
                            pairs.append((norm, name))
        cache_obj = self._segment_cache
        if cache_obj is not None:
            try:
                lock = getattr(cache_obj, "_lock", None)
                with lock if lock is not None else contextlib.nullcontext():
                    entry_projects = list(getattr(cache_obj, "_entry_projects", {}).items())
                    project_scopes = [
                        (proj, list(scopes))
                        for proj, scopes in getattr(cache_obj, "_project_scopes", {}).items()
                    ]
                for obs_path, proj in entry_projects:
                    if isinstance(obs_path, str) and obs_path and isinstance(proj, str) and proj:
                        pairs.append((self._norm(obs_path), proj))
                for proj, scopes in project_scopes:
                    if not isinstance(proj, str) or not proj:
                        continue
                    for kind, scope_path in scopes:
                        if kind == "anchor" and isinstance(scope_path, str) and scope_path:
                            for root in (scope_path, cfg.derive_worktree_root(scope_path)):
                                pairs.append((self._norm(root), proj))
            except Exception:
                pass
        pairs = list(dict.fromkeys(pairs))
        pairs.sort(key=lambda item: len(item[0]), reverse=True)
        with self._lock:
            self._prefixes = tuple(pairs)
        self._loaded = True
        self._last_stat = stat_sig
        self._last_refresh = now
        self._retry_after = 0.0

    def __call__(self, path: str) -> str | None:
        if not path:
            return None
        norm = self._norm(path)
        with self._lock:
            session_exact = self._session_exact
            session_prefixes = self._session_prefixes
            prefixes = self._prefixes
        project = session_exact.get(norm)
        if project:
            return project
        best_len = -1
        matches: set[str] = set()
        sep = os.sep
        for sess_norm, sess_proj in session_prefixes:
            if best_len >= 0 and len(sess_norm) < best_len:
                break
            if norm == sess_norm or norm.startswith(sess_norm + sep):
                if len(sess_norm) > best_len:
                    best_len = len(sess_norm)
                    matches = {sess_proj}
                elif len(sess_norm) == best_len:
                    matches.add(sess_proj)
        for prefix, name in prefixes:
            if best_len >= 0 and len(prefix) < best_len:
                break
            if norm == prefix or norm.startswith(prefix + sep):
                if len(prefix) > best_len:
                    best_len = len(prefix)
                    matches = {name}
                elif len(prefix) == best_len:
                    matches.add(name)
        return next(iter(matches)) if len(matches) == 1 else None
