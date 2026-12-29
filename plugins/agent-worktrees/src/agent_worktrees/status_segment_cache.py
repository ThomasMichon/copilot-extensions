"""The monitor-owned segment cache and its transient observation custody."""

from __future__ import annotations

import copy
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from collections.abc import Callable, Iterator
from typing import Any, Protocol, TypeVar

from . import config as cfg, git_ops, push_timeout, segment_render_observation

_T = TypeVar("_T")


class _WorkRuntime(Protocol):
    def active_work_count(self) -> int: ...


@dataclass(eq=False)
class _ObservationTicket:
    key: tuple[str, str]
    project: str
    path: str | None
    cleanup: push_timeout.ObservationCleanupError | None = None
    settling: bool = False
    additional: list[push_timeout.ObservationCleanupError] = field(default_factory=list)
    revision: int = 0


@dataclass(frozen=True)
class _CompletedSegment:
    project: str
    worktree_id: str
    creation_nonce: str
    value: str


def run_project_roster_observation(
    cleanup_owner: Any,
    project: str,
    publish: Callable[[], int],
    *,
    wait_timeout: float,
    wait_admitted: Callable[[], bool] | None = None,
    before_wait: Callable[[], None] | None = None,
) -> int:
    """Run *publish* under *cleanup_owner* with priority wait over normal busy observations."""
    from . import failure_telemetry
    from .worktrees_projection_index import ProjectionUnavailable

    def _load_anchor() -> str:
        return cfg.load_config(
            cfg.project_dir(project) / "config.yaml", project=project,
        ).default_repo.anchor

    def _check_admitted() -> None:
        if wait_admitted is not None and not wait_admitted():
            raise ProjectionUnavailable("current-roster publication yielded to lifecycle priority")

    run_roster = getattr(cleanup_owner, "run_roster_observation", None)
    if callable(run_roster):
        return int(run_roster(
            project, _load_anchor, publish,
            wait_timeout=wait_timeout,
            should_yield=_check_admitted if wait_admitted is not None else None,
            before_wait=before_wait,
        ))
    if cleanup_owner.observation_blocked(project):
        failure_telemetry.emit_daemon_failure("roster_publish", "project_cleanup_pending")
        raise push_timeout.ObservationCleanupPending("project cleanup pending")
    return int(cleanup_owner.run_observation(project, _load_anchor(), None, publish))


class _StatusSegmentCache:
    def __init__(self, ttl: float = 60.0) -> None:
        self.ttl = max(15.0, float(ttl))
        self._entries: dict[str, tuple[float, str]] = {}
        self._completed: dict[str, _CompletedSegment] = {}
        self._aliases: dict[str, str] = {}
        self._entry_projects: dict[str, str] = {}
        self._lock = threading.RLock()
        self._observation_changed = threading.Condition(self._lock)
        self._observations: dict[tuple[str, str], _ObservationTicket] = {}
        self._project_scopes: dict[str, set[tuple[str, str]]] = {}
        self._priority_waiters: dict[str, int] = {}
        self._priority_waiter_keys: dict[tuple[str, str], int] = {}
        self._closing_observations = False
        self._cancellation: BaseException | None = None
        self._invalidated: set[str] = set()

    @staticmethod
    def _key(path: str) -> str:
        return os.path.normcase(os.path.realpath(path))

    @staticmethod
    def pending_segment() -> str:
        return "UNKNOWN (cleanup pending)"

    def pending_segment_for_path(self, path: str, *, project: str | None = None) -> str:
        project = project if project is not None else self.project_for_observation_path(path) or ""
        with self._lock:
            if self._blocked(project, path, cleanup_only=True):
                return self.pending_segment()
            if self._closing_observations:
                return "UNKNOWN (observation retiring)"
            if self._blocked(project, path):
                return "UNKNOWN (Git observation busy)"
            return "UNKNOWN (Git observation unavailable)"

    def _blocked(
        self, project: str, path: str | None = None, *, cleanup_only: bool = False,
    ) -> bool:
        if self._closing_observations and not cleanup_only:
            return True
        keys = self._project_scopes.get(project, set())
        target = self._key(path) if path else None
        for ticket in self._observations.values():
            if cleanup_only and ticket.cleanup is None:
                continue
            if ticket.project == project or ticket.key in keys:
                return True
            candidates = [ticket.path]
            if ticket.key[0] == "anchor":
                candidates.append(ticket.key[1])
            for candidate in candidates:
                if target is not None and candidate:
                    try:
                        common = os.path.commonpath((target, candidate))
                        if common in (target, candidate):
                            return True
                    except ValueError:
                        pass
        return False

    def _has_priority_waiter(
        self, project: str, key: tuple[str, str] | None = None,
    ) -> bool:
        if self._priority_waiters.get(project, 0) > 0:
            return True
        if key is not None and self._priority_waiter_keys.get(key, 0) > 0:
            return True
        return any(
            self._priority_waiter_keys.get(scope, 0) > 0
            for scope in self._project_scopes.get(project, ())
        )

    def cleanup_blocked(self, project: str, path: str | None = None) -> bool:
        """True only when retained cleanup blocks *project* (never normal busy)."""
        if not git_ops._windows_observation():
            return False
        with self._lock:
            return self._blocked(project, path, cleanup_only=True)

    def observation_blocked(self, project: str, path: str | None = None) -> bool:
        if not git_ops._windows_observation():
            return False
        with self._lock:
            return self._blocked(project, path) or self._has_priority_waiter(project)

    @contextmanager
    def observation_scope(self, project: str) -> Iterator[bool]:
        """Linearize short cache mutations with admission and retained custody."""
        with self._lock:
            yield git_ops._windows_observation() and self._blocked(project)

    def project_for_observation_path(self, path: str) -> str | None:
        target = self._key(path)
        with self._lock:
            candidates: list[tuple[str | None, str]] = list(self._entry_projects.items())
            for ticket in self._observations.values():
                candidates.append((ticket.path, ticket.project))
            for project, scopes in self._project_scopes.items():
                for kind, anchor in scopes:
                    if kind == "anchor":
                        candidates.extend((value, project) for value in (
                            anchor, self._key(cfg.derive_worktree_root(anchor)),
                        ))
            matches = set()
            for candidate, project in candidates:
                if candidate:
                    try:
                        if os.path.commonpath((target, candidate)) == candidate:
                            matches.add(project)
                    except ValueError:
                        pass
            return next(iter(matches)) if len(matches) == 1 else None

    def activate_hook_project(self, path: str, activate: Callable[..., object]) -> None:
        if not git_ops._windows_observation():
            activate(path, force=True)
            return
        project = self.project_for_observation_path(path)
        if project is None:
            from . import installer

            target = self._key(path)
            matches = set()
            for name, entry in installer.read_projects_registry().get("projects", {}).items():
                if not isinstance(entry, dict) or not entry.get("anchor"):
                    continue
                anchor = entry["anchor"]
                for root in (anchor, entry.get("worktree_root") or cfg.derive_worktree_root(anchor)):
                    try:
                        if os.path.commonpath((target, self._key(root))) == self._key(root):
                            matches.add(name)
                    except ValueError:
                        continue
            project = next(iter(matches)) if len(matches) == 1 else None
        cfg.set_active_project(project)

    def begin_observation(
        self,
        project: str,
        anchor: str | None,
        path: str | None,
        *,
        wait_timeout: float = 0.0,
        should_yield: Callable[[], None] | None = None,
        before_wait: Callable[[], None] | None = None,
        priority: bool = False,
    ) -> _ObservationTicket:
        key = ("anchor", self._key(anchor)) if anchor else ("project", project)
        with self._observation_changed:
            self._project_scopes.setdefault(project, set()).add(key)
            if self._blocked(project, path, cleanup_only=True):
                raise push_timeout.ObservationCleanupPending("project cleanup pending")
            if self._closing_observations:
                raise push_timeout.ObservationCleanupPending("observation scope is not settled")
            if not (
                self._blocked(project, path)
                or key in self._observations
                or (not priority and self._has_priority_waiter(project, key))
            ):
                ticket = _ObservationTicket(key, project, self._key(path) if path else None)
                self._observations[key] = ticket
                return ticket
            if wait_timeout <= 0:
                raise push_timeout.ObservationCleanupPending("observation scope is not settled")
            deadline = time.monotonic() + wait_timeout
            if priority:
                self._priority_waiters[project] = self._priority_waiters.get(project, 0) + 1
                self._priority_waiter_keys[key] = self._priority_waiter_keys.get(key, 0) + 1
        try:
            if before_wait is not None:
                before_wait()
            while True:
                if should_yield is not None:
                    should_yield()
                with self._observation_changed:
                    if self._blocked(project, path, cleanup_only=True):
                        raise push_timeout.ObservationCleanupPending("project cleanup pending")
                    if self._closing_observations:
                        raise push_timeout.ObservationCleanupPending(
                            "observation scope is not settled",
                        )
                    if not (
                        self._blocked(project, path)
                        or key in self._observations
                        or (not priority and self._has_priority_waiter(project, key))
                    ):
                        ticket = _ObservationTicket(key, project, self._key(path) if path else None)
                        self._observations[key] = ticket
                        return ticket
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise push_timeout.ObservationCleanupPending("Git observation busy")
                    wait_slice = min(remaining, 0.25) if should_yield is not None else remaining
                    self._observation_changed.wait(timeout=wait_slice)
        finally:
            if priority:
                with self._observation_changed:
                    remaining_proj = self._priority_waiters.get(project, 0) - 1
                    if remaining_proj > 0:
                        self._priority_waiters[project] = remaining_proj
                    else:
                        self._priority_waiters.pop(project, None)
                    remaining_key = self._priority_waiter_keys.get(key, 0) - 1
                    if remaining_key > 0:
                        self._priority_waiter_keys[key] = remaining_key
                    else:
                        self._priority_waiter_keys.pop(key, None)
                    self._observation_changed.notify_all()

    def retain_cleanup(
        self, ticket: _ObservationTicket, error: push_timeout.ObservationCleanupError,
    ) -> None:
        with self._lock:
            if self._observations.get(ticket.key) is not ticket:
                raise RuntimeError("observation custody ticket changed") from error
            if ticket.cleanup is None:
                ticket.cleanup = error
            elif ticket.cleanup is not error and all(item is not error for item in ticket.additional):
                ticket.additional.append(error)
            cause = getattr(error, "operation_error", None)
            if self._cancellation is None and isinstance(cause, (KeyboardInterrupt, SystemExit)):
                self._cancellation = cause
            ticket.revision += 1
            observation_path: str | None = getattr(error, "observation_path", None)
            if ticket.path is None and observation_path:
                ticket.path = self._key(observation_path)
            self._observation_changed.notify_all()

    def retain_unclaimed_cleanup(
        self, project: str, path: str | None, error: push_timeout.ObservationCleanupError,
    ) -> None:
        try:
            with self._lock:
                if getattr(error, "_settled", False):
                    return
                for ticket in self._observations.values():
                    if ticket.cleanup is error or any(item is error for item in ticket.additional):
                        return
                selected = next(
                    (item for item in self._observations.values() if item.project == project), None,
                )
                if selected is None:
                    key = ("project", project)
                    selected = _ObservationTicket(key, project, self._key(path) if path else None)
                    self._observations[key] = selected
                self.retain_cleanup(selected, error)
        finally:
            self._raise_pending_cancellation()

    def finish_observation(self, ticket: _ObservationTicket) -> None:
        with self._lock:
            if self._observations.get(ticket.key) is ticket and ticket.cleanup is None:
                self._observations.pop(ticket.key)
                self._observation_changed.notify_all()

    def run_observation(
        self,
        project: str,
        anchor: str | None,
        path: str | None,
        compute: Callable[[], _T],
        *,
        wait_timeout: float = 0.0,
        should_yield: Callable[[], None] | None = None,
        before_wait: Callable[[], None] | None = None,
        priority: bool = False,
    ) -> _T:
        if not git_ops._windows_observation():
            return compute()
        ticket = self.begin_observation(
            project, anchor, path,
            wait_timeout=wait_timeout,
            should_yield=should_yield,
            before_wait=before_wait,
            priority=priority,
        )
        try:
            return compute()
        except push_timeout.ObservationCleanupError as error:
            self.retain_cleanup(ticket, error)
            self._raise_pending_cancellation()
            raise
        finally:
            self.finish_observation(ticket)

    def run_priority_observation(
        self,
        project: str,
        anchor: str | None,
        path: str | None,
        compute: Callable[[], _T],
        *,
        wait_timeout: float = 0.0,
        should_yield: Callable[[], None] | None = None,
        before_wait: Callable[[], None] | None = None,
    ) -> _T:
        """Acquire a project observation slot with priority over background sweeps."""
        return self.run_observation(
            project, anchor, path, compute,
            wait_timeout=wait_timeout,
            should_yield=should_yield,
            before_wait=before_wait,
            priority=True,
        )

    def run_roster_observation(
        self,
        project: str,
        load_anchor: Callable[[], str | None],
        publish: Callable[[], _T],
        *,
        wait_timeout: float,
        should_yield: Callable[[], None] | None = None,
        before_wait: Callable[[], None] | None = None,
    ) -> _T:
        """Run roster publication with priority wait over normal busy observations."""
        from . import failure_telemetry

        if self.cleanup_blocked(project):
            failure_telemetry.emit_daemon_failure("roster_publish", "project_cleanup_pending")
            raise push_timeout.ObservationCleanupPending("project cleanup pending")
        anchor = load_anchor()
        try:
            return self.run_priority_observation(
                project, anchor, None, publish,
                wait_timeout=wait_timeout,
                should_yield=should_yield,
                before_wait=before_wait,
            )
        except push_timeout.ObservationCleanupPending as exc:
            reason = (
                "project_cleanup_pending"
                if str(exc) == "project cleanup pending"
                else "lock_busy"
            )
            failure_telemetry.emit_daemon_failure("roster_publish", reason)
            raise

    def _raise_pending_cancellation(self) -> None:
        with self._lock:
            if (self._cancellation is not None and not self._closing_observations
                    and threading.current_thread() is threading.main_thread()):
                raise self._cancellation

    def settle_pending_once(self) -> int:
        self._raise_pending_cancellation()
        with self._lock:
            pending = list(self._observations.values())
        for ticket in pending:
            with self._lock:
                if (self._observations.get(ticket.key) is not ticket
                        or ticket.cleanup is None or ticket.settling):
                    continue
                revision = ticket.revision
                errors = (ticket.cleanup, *ticket.additional)
                ticket.settling = True
            settled = False
            try:
                results = []
                for error in errors:
                    try:
                        results.append(error.try_settle() is True)
                    except Exception:
                        results.append(False)
                settled = all(results)
            finally:
                with self._lock:
                    ticket.settling = False
                    if settled and ticket.revision == revision and self._observations.get(ticket.key) is ticket:
                        self._observations.pop(ticket.key)
                        self._observation_changed.notify_all()
        return self.observation_counts()[1]

    def observation_counts(self) -> tuple[int, int]:
        with self._lock:
            pending = sum(ticket.cleanup is not None for ticket in self._observations.values())
            return len(self._observations) - pending, pending

    def close_observation_admission(self) -> None:
        with self._lock:
            self._closing_observations = True
            self._observation_changed.notify_all()

    def open_observation_admission(self) -> None:
        with self._lock:
            self._closing_observations = False

    def custody_observations(self, runtime: _WorkRuntime | None = None) -> dict[str, int]:
        if not git_ops._windows_observation():
            return {}
        active, pending = self.observation_counts()
        return {
            "observation": active, "observation-cleanup": pending,
            "worktree-status-compute": runtime.active_work_count() if runtime is not None else 0,
        }

    def custody_busy_reasons(self, runtime: _WorkRuntime | None = None) -> list[str]:
        return [name for name, count in self.custody_observations(runtime).items() if count]

    def observation_busy(self, runtime: _WorkRuntime | None = None) -> bool:
        return any(self.custody_observations(runtime).values())

    def finish_custody(self, runtime: _WorkRuntime | None, wait: Callable[[], None]) -> None:
        if not git_ops._windows_observation():
            return
        self.close_observation_admission()
        while self.observation_busy(runtime):
            self.settle_pending_once()
            if self.observation_busy(runtime):
                wait()

    def degraded_bundle(
        self, project: str, worktree_id: str, previous: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(previous, dict) or (
            previous.get("project") != project or previous.get("worktree_id") != worktree_id
        ):
            previous = None
        bundle: dict[str, Any] = copy.deepcopy(previous) if previous is not None else {
            "project": project, "worktree_id": worktree_id, "machine": "",
            "started_at": 0.0, "as_of": 0.0,
            "facts": {
                name: {"value": None, "confirmed": False, "observed_at": 0.0}
                for name in ("git_state", "lineage", "session_length", "liveness", "claims", "disposition")
            },
        }
        for fact in bundle.get("facts", {}).values():
            if isinstance(fact, dict):
                fact["confirmed"] = False
        with self._lock:
            if self._blocked(project, cleanup_only=True):
                reason = "project cleanup pending"
            elif self._closing_observations:
                reason = "Git observation retiring"
            elif self._blocked(project):
                reason = "Git observation busy"
            else:
                reason = "Git observation unavailable"
        bundle["availability"] = {"status": "pending", "reason": reason}
        return bundle

    def get_cached(self, path: str) -> str | None:
        """Read completed, fresh bytes without observation or project activation."""
        input_key = self._key(path)
        with self._lock:
            key = self._aliases.get(input_key, input_key)
            if key in self._invalidated or self._closing_observations:
                return None
            project = self._entry_projects.get(key)
            if project is None:
                project = self.project_for_observation_path(path) or ""
            if self._blocked(project, path, cleanup_only=True):
                return None
            cached = self._entries.get(key)
            if cached and time.monotonic() - cached[0] < self.ttl:
                return cached[1]
            return None

    def snapshot(self, path: str) -> str | None:
        cached = self.get_cached(path)
        if cached is not None:
            return cached
        project = self.project_for_observation_path(path) or ""
        if self.observation_blocked(project, path) or self.observation_busy():
            return self.pending_segment_for_path(path)
        return None

    def get_advisory(
        self, project: str, path: str, worktree_id: str, creation_nonce: str | None = None,
    ) -> str | None:
        """Retain subject-bound presentation, never fresh observation evidence."""
        key = self._key(path)
        with self._lock:
            if self._closing_observations or self._blocked(project, path, cleanup_only=True):
                return None
            completed = self._completed.get(key)
            if (
                completed is None or completed.project != project
                or completed.worktree_id != worktree_id
                or completed.creation_nonce != (creation_nonce or "")
            ):
                return None
            return completed.value + " #[fg=colour244](stale)#[default]"

    def get(self, path: str) -> str:
        from . import __main__ as core
        from . import status_bar_cli

        if git_ops._windows_observation():
            completed = self.get_cached(path)
            if completed is not None:
                return completed
        project = cfg.project_name() if git_ops._windows_observation() else ""
        subject_project = cfg.active_project() or project
        input_key = self._key(path)
        with self._lock:
            if self.observation_blocked(project, path):
                return self.pending_segment_for_path(path, project=project)
            self._invalidate_keys(self._invalidated)
            now = time.monotonic()
            key = self._aliases.get(input_key, input_key)
            cached = self._entries.get(key)
            if cached and now - cached[0] < self.ttl:
                return cached[1]
        finder = core._self_override("_find_record_for_path", status_bar_cli._find_record_for_path)
        default_finder = getattr(status_bar_cli, "_DEFAULT_FIND_RECORD_FOR_PATH", None)
        record = (
            status_bar_cli._find_record_for_path(path, copy_result=False)
            if default_finder is not None and finder is default_finder
            else finder(path)
        )
        target = record.worktree_path if record and record.worktree_path else path
        key = self._key(target)
        with self._lock:
            if self.observation_blocked(project, target):
                return self.pending_segment_for_path(target, project=project)
            self._invalidate_keys(self._invalidated)
            cached = self._entries.get(key)
            if cached and time.monotonic() - cached[0] < self.ttl:
                self._aliases[input_key] = key
                return cached[1]
        try:
            render: Callable[..., str] = core._self_override(
                "_render_status_segment", status_bar_cli._render_status_segment,
            )
            anchor = None
            if git_ops._windows_observation():
                try:
                    anchor = cfg.load_config(include_control_plane_related_pr=False).default_repo.anchor
                except Exception:
                    pass
            with segment_render_observation.capture_render() as capture:
                value = self.run_observation(
                    project, anchor, target,
                    lambda: render(
                        target, fetch=False, plain=False, no_title=False, persist_title=True,
                    ),
                )
        except push_timeout.ObservationCleanupError as error:
            self.retain_unclaimed_cleanup(project, target, error)
            return self.pending_segment_for_path(target, project=project)
        except push_timeout.ObservationCleanupPending:
            return self.pending_segment_for_path(target, project=project)
        with self._lock:
            if self.observation_blocked(project, target):
                return self.pending_segment_for_path(target, project=project)
            self._aliases[input_key] = key
            self._entries[key] = (time.monotonic(), value)
            self._entry_projects[key] = project
            observed = capture.completed
            if (
                observed is not None and value and observed.value == value
                and observed.subject.project == subject_project
                and observed.subject.path == key
            ):
                self._completed[key] = _CompletedSegment(
                    observed.subject.project, observed.subject.worktree_id,
                    observed.subject.creation_nonce, value,
                )
            else:
                self._completed.pop(key, None)
        return value

    def _invalidate_keys(self, keys: set[str]) -> None:
        removed = set()
        for key in set(keys):
            if self.observation_blocked(self._entry_projects.get(key, ""), key):
                self._invalidated.add(key)
                continue
            self._entries.pop(key, None)
            self._entry_projects.pop(key, None)
            self._invalidated.discard(key)
            removed.add(key)
        for alias, key in list(self._aliases.items()):
            if key in removed:
                self._aliases.pop(alias, None)

    def invalidate(self, cwd: str | None) -> None:
        if not cwd:
            return
        target = self._key(cwd)
        with self._lock:
            keys = set()
            paths = [(key, key) for key in self._entries]
            paths.extend(self._aliases.items())
            for path, key in paths:
                try:
                    common = os.path.commonpath((target, path))
                except ValueError:
                    continue
                if common in (path, target):
                    keys.add(key)
            self._invalidate_keys(keys)

    def invalidate_all(self) -> None:
        with self._lock:
            self._invalidate_keys(set(self._entries) | set(self._aliases.values()))
