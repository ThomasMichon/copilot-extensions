"""Resident current-roster authority on the monitor's authenticated control plane."""

from __future__ import annotations

import math
import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, ExitStack, closing, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from . import config as cfg
from . import worktrees_observation_contract as observations
from . import worktrees_reporting
from .worktrees_projection import WorktreesProjection, _identity
from .worktrees_projection_index import (
    ProjectionError,
    ProjectionOwnershipChanged,
    ProjectionUnavailable,
    Selection,
)

if TYPE_CHECKING:
    from .hook_facts_publication import HookFactsPublisher
    from .status_monitor_cutover import ControlServer
    from .tracking import WorktreeRecord

_Document = dict[str, Any]
_Stream = Callable[[_Document, Callable[[], bool]], Iterator[_Document]]


@dataclass
class _RefreshScope:
    path: str
    thread_id: int
    own_save: bool = False
    changed: bool = False
    verified: bool = False


class PublicationEpochChanged(ProjectionUnavailable):
    """Same-generation publication conflicted with an intervening state change."""


CONTRACT_VERSION = 1
READ_ACTION = "worktrees-read"
CAPABILITY = "worktrees-current-v1"
_DEMAND_LINGER_SECONDS = 30.0
_FRESHNESS_FLOOR_SECONDS = 45.0
_CHANGED_PATH_LIMIT = 256
_CHANGED_RETRY_SWEEPS = 3
_FIELDS = frozenset(
    {
        "contract_version",
        "project",
        "worktree_id",
        "codename",
        "status_filter",
        "platform_filter",
        "include_missing",
        "bootstrap",
        "passive",
        "refresh_id",
    }
)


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
    for flag in ("bootstrap", "passive"):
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
            raise ProjectionError("point refresh requires an exact selection and a valid request ID")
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
                db_path.resolve().as_uri() + "?mode=ro",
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


class WorktreesRuntime:
    """No request callback loads records or waits for the owner's state lock."""

    @classmethod
    def for_monitor(
        cls, wake: threading.Event, admitted: Callable[[], bool], context: _Document | None,
        *, interval: float = 30.0,
    ) -> WorktreesRuntime:
        import os

        from . import status_monitor_cutover, status_monitor_runtime
        from .app_footprint import projection_path
        from .hook_facts_publication import HookFactsPublisher
        from .runtime_identity import PROCESS_GENERATION

        root = status_monitor_runtime._aw_runtime_home()
        return cls(
            projection_path(root), wake=wake, admitted=admitted,
            elected=lambda: status_monitor_cutover.active_generation_for_pid(os.getpid()) is not None,
            hook_facts=HookFactsPublisher(
                root, PROCESS_GENERATION, project_root=cfg.project_dir, context=context,
            ),
            freshness_bound=freshness_bound_for(interval),
        )

    def __init__(
        self, db_path: Path, *, wake: threading.Event | None = None,
        now: Callable[[], float] = time.monotonic, elected: Callable[[], bool] | None = None,
        admitted: Callable[[], bool] | None = None, hook_facts: HookFactsPublisher | None = None,
        freshness_bound: float = freshness_bound_for(30.0),
    ) -> None:
        from .worktrees_feed import WorktreesFeed

        self.store = WorktreesProjection(db_path, wire_platform=cfg.detect_platform())
        self._lock = threading.Lock()
        self._activation_lock = threading.Lock()
        self._terminated = False
        self._admitting = False
        self._reason = "unready"
        self._error: str | None = None
        self._publication_errors: dict[str, str] = {}
        self._demand: dict[str, float] = {}
        self._unready_demand: set[str] = set()
        # Monotonic start of each project's last successful publication by this
        # resident. Passive reads compare it with the bound at request time, so
        # a hung sweep loop ages out instead of vouching for an old roster.
        self._refreshed: dict[str, float] = {}
        self._freshness_bound = float(freshness_bound)
        self._changed_paths: set[str] = set()
        self._changed_projects: set[str] = set()
        self._changed_all = False
        self._publication_epoch = 0
        self._publication_writers = 0
        self._project_epochs: dict[str, int] = {}
        self._project_writers: dict[str, int] = {}
        self._project_resolver: Callable[[str], str | None] | None = None
        self._config_cache_for_project: Callable[[str], Any] | None = None
        self._active_claimed: dict[str, set[tuple[str, str]]] = {}
        self._dependent_projects: dict[str, set[str]] = {}
        self._project_dependencies: dict[str, set[str]] = {}
        self._refresh_scope: ContextVar[_RefreshScope | None] = ContextVar(
            "roster_refresh_scope", default=None,
        )
        # Changed projects awaiting a successful publication -> sweeps taken.
        self._changed_pending: dict[str, int] = {}
        self._wake = wake
        self._now = now
        self._elected = elected
        self._admitted = admitted
        self.hook_facts = hook_facts
        self.feed = WorktreesFeed(self)
        from .agenda_runtime import AgendaRuntime

        self.agendas = AgendaRuntime(self)
        from .owner_observation_adapter import OwnerObservationAdapter

        self.observations = OwnerObservationAdapter(self)
        from .owner_observation_native_intake import NativeIntake

        self.native_observations = NativeIntake(self)
        from .worktrees_refresh import RefreshRequests

        self.refreshes = RefreshRequests()

    @property
    def _read_elected(self) -> Callable[[], bool] | None:
        return self._elected if self._admitted is None else self._admitted

    def activate(self) -> None:
        with self._activation_lock:
            if self._terminated:
                raise ProjectionUnavailable("current-roster runtime is closed")
            try:
                for attempt in range(2):
                    try:
                        self.store.activate(
                            expected_generation=owner_generation(self.store.db_path),
                            authority_check=self._elected,
                        )
                        break
                    except ProjectionOwnershipChanged:
                        if attempt:
                            raise
                    except ProjectionUnavailable:
                        if (
                            attempt or not self.store.superseded
                            or self._elected is None or not self._elected()
                        ):
                            raise
                        self.close_admission("superseded")
                        # Rollback elects the resident again, not its fenced writer.
                        self.store = WorktreesProjection(
                            self.store.db_path, wire_platform=self.store.wire_platform,
                        )
            except (ProjectionError, ProjectionUnavailable, sqlite3.Error, OSError) as exc:
                with self._lock:
                    self._admitting = False
                    self._error = str(exc)
                    self._reason = "unavailable"
                self.close_admission("unavailable")
                if isinstance(exc, (sqlite3.Error, OSError)):
                    raise ProjectionUnavailable(str(exc)) from exc
                raise
            with self._lock:
                self._admitting = True
                self._publication_epoch += 1
                self._reason = "ready"
                self._error = None
                self._unready_demand.clear()
                # A (re)elected resident proves freshness only by its own publishes.
                self._refreshed.clear()
                self._changed_pending.clear()
                self._changed_projects.clear()
                self._active_claimed.clear()
                self._dependent_projects.clear()
                self._project_dependencies.clear()
                self.refreshes.clear()
            self.feed.activate()
            self.agendas.activate()
            self.observations.activate()
            self.native_observations.activate()
            if self.hook_facts is not None:
                self.hook_facts.activate()
            if self._wake is not None:
                self._wake.set()

    def close_admission(self, reason: str = "draining") -> None:
        with self._lock:
            self._admitting = False
            self._publication_epoch += 1
            self._reason = reason
            self._changed_pending.clear()
            self._changed_projects.clear()
            self._active_claimed.clear()
            self._dependent_projects.clear()
            self._project_dependencies.clear()
            self.refreshes.clear()
        self.feed.close(reason)
        self.native_observations.close_admission()
        self.agendas.close(reason)
        self.observations.close_admission(reason)
        if self.hook_facts is not None:
            self.hook_facts.close()

    def health(self) -> _Document:
        from .worktrees_feed import BOOTSTRAP_CAPABILITY, FEED_CAPABILITY
        from .worktrees_refresh import CAPABILITY as REFRESH_CAPABILITY

        with self._lock:
            result: _Document = {
                "capabilities": [
                    CAPABILITY, FEED_CAPABILITY, BOOTSTRAP_CAPABILITY, REFRESH_CAPABILITY,
                    observations.CAPABILITY, "picker-bootstrap-v1",
                    worktrees_reporting.CAPABILITY,
                    "worktree-agendas-v1",
                    "worktree-agendas-v2",
                    "worktree-agendas-graph-v1",
                ],
                "worktrees": {
                    "contract_version": CONTRACT_VERSION,
                    "status": self._reason,
                    "generation": self.store.generation,
                    "error": self._error,
                },
            }
        result["capabilities"].extend(self.observations.capabilities())
        result["worktree_observations"] = self.observation_status()
        result["worktree_observations"]["native_receipts"] = self.native_observations.status()
        if self.hook_facts is not None:
            result["worktrees"]["hook_facts"] = {
                "version": 2, "generation": self.hook_facts.generation,
                "quality": "advisory", "error": self.hook_facts.error,
            }
        return result

    def observation_read(self, payload: _Document) -> _Document:
        return self.observations.point(payload)

    def observation_history(self, payload: _Document) -> _Document:
        return self.observations.point(payload, history=True)

    def observation_status(self) -> _Document:
        return self.observations.status()

    def set_project_resolver(
        self,
        resolver: Callable[[str], str | None] | None,
        *,
        config_cache_for_project: Callable[[str], Any] | None = None,
    ) -> None:
        with self._lock:
            self._project_resolver = resolver
            if config_cache_for_project is not None:
                self._config_cache_for_project = config_cache_for_project

    def active_claimed_worktrees(self, project: str) -> set[str]:
        with self._lock:
            return {
                wid
                for pairs in self._active_claimed.values()
                for target_project, wid in pairs
                if target_project == project
            }

    def active_claimed_projects(self) -> set[str]:
        """Projects with nonempty active claim sets plus their claim targets."""
        with self._lock:
            projects: set[str] = set()
            for source_project, pairs in self._active_claimed.items():
                if not pairs:
                    continue
                projects.add(source_project)
                for target_project, _wid in pairs:
                    if target_project:
                        projects.add(target_project)
            return projects

    def _affected_projects_locked(self, project: str) -> set[str]:
        affected = {project}
        stack = [project]
        while stack:
            current = stack.pop()
            for parent in self._dependent_projects.get(current, ()):
                if parent not in affected:
                    affected.add(parent)
                    stack.append(parent)
        return affected

    def _native_write_project(self, payload: _Document) -> str | None:
        verb = payload.get("verb") if isinstance(payload, dict) else None
        if not isinstance(verb, str) or not verb:
            return None
        if not (
            verb.startswith(("status_disposition_", "follow_up_", "effort_", "session_", "launch_"))
        ):
            return None
        args = payload.get("args")
        if not isinstance(args, dict):
            return None
        for key in ("project", "repo"):
            candidate = args.get(key)
            if isinstance(candidate, str) and candidate and cfg._PROJECT_NAME_RE.fullmatch(candidate):
                return candidate
        resolver = self._project_resolver
        if resolver is not None:
            for key in ("yaml_path", "worktree_path", "path"):
                raw = args.get(key)
                if isinstance(raw, str) and raw:
                    try:
                        resolved = resolver(raw)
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

    def native_compute(self, kind: str, payload: _Document) -> _Document:
        project = self._native_write_project(payload)
        affected: set[str] | None = None
        with self._lock:
            if project is not None:
                affected = self._affected_projects_locked(project)
                for name in affected:
                    self._project_epochs[name] = self._project_epochs.get(name, 0) + 1
                    self._project_writers[name] = self._project_writers.get(name, 0) + 1
            else:
                self._publication_epoch += 1
                self._publication_writers += 1
        try:
            return self.native_observations.compute(kind, payload)
        finally:
            with self._lock:
                if affected is not None:
                    for name in affected:
                        self._project_epochs[name] = self._project_epochs.get(name, 0) + 1
                        remaining = self._project_writers.get(name, 1) - 1
                        if remaining <= 0:
                            self._project_writers.pop(name, None)
                        else:
                            self._project_writers[name] = remaining
                else:
                    self._publication_epoch += 1
                    self._publication_writers -= 1

    def observation_counts(self, server: ControlServer) -> dict[str, int]:
        from .owner_observation_transport import FEED_ACTION, HISTORY_ACTION, READ_ACTION

        counts = self.observations.counts()
        return {
            FEED_ACTION: counts["streams"],
            READ_ACTION: server.current_read_count(READ_ACTION),
            HISTORY_ACTION: server.current_read_count(HISTORY_ACTION),
            "worktree-observations-call": counts["readers"],
            "worktree-observations-producer": counts["producer"],
            "worktree-observations-publication": counts["publication"],
            "worktree-observations-demand": counts["demand"],
            **self.native_observations.counts(),
        }

    def observation_busy(self, server: ControlServer) -> list[str]:
        return [key for key, count in self.observation_counts(server).items() if count]

    def observation_wait_closed(self, timeout: float) -> None:
        from .owner_observation_contract import ObservationError

        deadline = time.monotonic() + timeout
        if not self.observations.wait_closed(timeout) or not self.native_observations.wait_closed(
            max(0.0, deadline - time.monotonic()),
        ):
            raise ObservationError("observation requests have not settled", "unavailable")

    def agenda_handle(self, action: str, payload: _Document) -> _Document:
        return (
            self.agendas.publish(payload) if action == "agenda-publish"
            else self.agendas.read(payload)
        )

    def stream(
        self, action: str, payload: _Document, disconnected: Callable[[], bool],
    ) -> Iterator[_Document]:
        from .owner_observation_contract import error
        from .owner_observation_transport import FEED_ACTION

        if action == FEED_ACTION:
            return self.observations.stream(payload, disconnected)
        reader: _Stream
        if action == "agenda-feed":
            reader = cast(_Stream, self.agendas.stream)
        elif action == "worktrees-feed":
            reader = cast(_Stream, self.feed.stream)
        else:
            return iter((error("unsupported-action", "action is not a held observation feed"),))
        return reader(payload, disconnected)

    def agenda_counts(self, server: ControlServer) -> dict[str, int]:
        return {
            "agenda-feed": self.agendas.feed.active_count(),
            "agenda-read": server.current_read_count("agenda-read"),
            "agenda-publish": server.current_read_count("agenda-publish"),
        }

    def agenda_busy(self, server: ControlServer) -> list[str]:
        return [key for key, value in self.agenda_counts(server).items() if value]

    def picker_bootstrap(self, payload: _Document) -> _Document:
        from . import picker_bootstrap_runtime
        from .execution_spaces import ExecutionSpaceError

        if self._read_elected is not None and not self._read_elected():
            self.close_admission("superseded")
        with self._lock:
            if not self._admitting:
                return self._failure(self._reason, "resident bootstrap admission closed")
            generation = self.store.generation
        try:
            result = picker_bootstrap_runtime.build(payload)
        except (
            ExecutionSpaceError, OSError, ValueError, KeyError, subprocess.SubprocessError,
        ) as error:
            return self._failure("unavailable", str(error))
        if self._read_elected is not None and not self._read_elected():
            self.close_admission("superseded")
        with self._lock:
            if not self._admitting or self.store.generation != generation:
                return self._failure("superseded", "resident changed during bootstrap")
            self._demand[payload["project"]] = self._now()
        if self._wake is not None:
            self._wake.set()
        return {
            "ok": True, "contract_version": 1, "generation": generation,
            "runtime_root": str(cfg.install_dir()), **result,
        }

    def _record_demand_locked(self, project: str) -> None:
        now = self._now()
        previous = self._demand.get(project)
        if previous is None or previous < now - _DEMAND_LINGER_SECONDS:
            self._unready_demand.discard(project)
        self._demand[project] = now

    def register_project_demand(self, project: str, *, unready: bool = False) -> None:
        """Renew admitted producer demand, coalescing wakes for unpublished projects."""
        with self._lock:
            if not self._admitting:
                return
            self._record_demand_locked(project)
            if unready and project not in self._unready_demand:
                self._unready_demand.add(project)
                if self._wake is not None:
                    self._wake.set()

    def handle(self, payload: _Document) -> _Document:
        try:
            project, selection = request_selection(payload)
        except ProjectionError as exc:
            return self._failure("invalid-request", str(exc))
        # A passive read neither renews producer demand nor wakes the producer,
        # so unattended sweeps cannot start scans or hold off idle retirement.
        demand = payload.get("passive") is not True
        if self._read_elected is not None and not self._read_elected():
            self.close_admission("superseded")
        with self._lock:
            if not self._admitting:
                return self._failure(
                    self._reason, self._error or "current-roster admission closed"
                )
            if demand:
                self._record_demand_locked(project)
            publication_error = self._publication_errors.get(project)
            refreshed_at = self._refreshed.get(project)
            refresh_receipt = None
            if "refresh_id" in payload:
                try:
                    refresh_receipt = self.refreshes.request(
                        project, Selection(**selection), payload["refresh_id"],
                    )
                except ProjectionError as exc:
                    return self._failure(getattr(exc, "code", "invalid-request"), str(exc))
                if refresh_receipt is None:
                    if self._wake is not None:
                        self._wake.set()
                    return self._failure("unready", "requested point refresh is awaiting publication")
        try:
            result = self.read_publication(
                project, **selection, contract_version=payload["contract_version"],
            )
        except ProjectionUnavailable as exc:
            if demand:
                self.register_project_demand(project, unready=True)
            return self._failure(
                "unavailable" if publication_error else "unready", publication_error or str(exc),
            )
        except ProjectionError as exc:
            return self._failure("invalid-request", str(exc))
        from . import config_cache

        with config_cache.project_scope(self._config_cache_for_project, project):
            reporting = worktrees_reporting.current(project)
        result = {
            "ok": True, "contract_version": payload["contract_version"], **result,
            "reporting_context": reporting,
        }
        if refresh_receipt is not None:
            from .worktrees_refresh import receipt_matches

            if not receipt_matches(refresh_receipt, result):
                return self._failure(
                    "refresh-unavailable", "Point-refresh receipt does not match the selected record",
                )
            result["point_refresh"] = refresh_receipt
        if payload["contract_version"] == observations.VERSION:
            result["project"] = project
        if publication_error is not None:
            result["availability"] = {"status": "stale", "reason": publication_error}
        if not demand or refreshed_at is not None:  # demand reads: age only, unlabeled
            self._label_passive_freshness(result, refreshed_at, label=not demand)
        return result

    def _label_passive_freshness(self, result: _Document, refreshed_at: float | None, *, label: bool = True) -> None:
        """Prove a demand-free read current only from this resident's recent publish.

        Passive readers renew no demand, so a project whose demand lapsed (or
        whose producer hung after publishing) keeps serving its last rows. The
        age is measured here, on the reader's thread, so it grows even when the
        sweep loop makes no progress.
        """
        bound = self._freshness_bound
        age = None if refreshed_at is None else max(0.0, self._now() - refreshed_at)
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

    def read_publication(self, project: str, **selection: Any) -> _Document:
        return worktrees_reporting.read_publication(
            self.store.read, project, platform=self.store.wire_platform, **selection,
        )

    def _failure(self, code: str, message: str) -> _Document:
        return {
            "ok": False,
            "contract_version": CONTRACT_VERSION,
            "error": {"code": code, "message": message},
            "generation": self.store.generation,
        }

    def demand_projects(self, *, linger: float = _DEMAND_LINGER_SECONDS) -> set[str]:
        with self._lock:
            cutoff = self._now() - linger
            self._demand = {p: at for p, at in self._demand.items() if at >= cutoff}
            self._unready_demand.intersection_update(self._demand)
            projects = set(self._demand)
        return (
            projects | self.feed.projects() | self.agendas.feed.projects()
            | self.observations.projects()
        )

    def clock(self) -> float:
        """This runtime's monotonic clock, for a producer to mark when it
        starts collecting the facts it will :meth:`publish`."""
        return self._now()

    def publication_epoch(
        self, project: str | None = None,
    ) -> tuple[str, int] | tuple[str, int, int]:
        with self._lock:
            if project is None:
                return self.store.generation, self._publication_epoch
            return self.store.generation, self._publication_epoch, self._project_epochs.get(project, 0)

    def snapshot_project_epochs(self) -> dict[str, int]:
        """Snapshot every project's current epoch before reading cross-project descendants."""
        with self._lock:
            return dict(self._project_epochs)

    def invalidate_publication(self, project: str | None = None) -> None:
        with self._lock:
            if isinstance(project, str) and project:
                for name in self._affected_projects_locked(project):
                    self._project_epochs[name] = self._project_epochs.get(name, 0) + 1
            else:
                self._publication_epoch += 1

    def invalidate_targets(
        self, targets: Iterable[str] | None, *, fallback_cwd: str | None = None,
    ) -> None:
        """Invalidate every project touched by a hook mutation, or globally when unknown."""
        if targets is None:
            self.invalidate_publication()
            return
        paths = [str(p) for p in targets if p]
        if fallback_cwd:
            paths.append(str(fallback_cwd))
        resolver = self._project_resolver
        if not paths or resolver is None:
            self.invalidate_publication()
            return
        projects: set[str] = set()
        for path in paths:
            try:
                resolved = resolver(path)
            except Exception:
                resolved = None
            if not isinstance(resolved, str) or not resolved:
                self.invalidate_publication()
                return
            projects.add(resolved)
        for project in projects:
            self.invalidate_publication(project=project)

    @contextmanager
    def refreshing_record(
        self, path: str, *, record_path: Path | None = None,
    ) -> Iterator[Callable[[], None]]:
        from .tracking_save_notifications import observe_writes

        scope = _RefreshScope(path, threading.get_ident())
        token = self._refresh_scope.set(scope)
        project: str | None = None
        resolver = self._project_resolver
        if resolver is not None:
            try:
                candidate = resolver(path)
                if isinstance(candidate, str) and candidate:
                    project = candidate
            except Exception:
                project = None

        def invalidate_locked() -> None:
            # Scope the invalidation to the record's project (and its dependents),
            # falling back to a global bump only when the project is unknown.
            if project is not None:
                for name in self._affected_projects_locked(project):
                    self._project_epochs[name] = self._project_epochs.get(name, 0) + 1
            else:
                self._publication_epoch += 1

        def saved(saved_path: Path, record: WorktreeRecord) -> None:
            if record.worktree_path != path:
                return
            with self._lock:
                if saved_path == record_path and threading.get_ident() == scope.thread_id:
                    scope.own_save = True
                else:
                    invalidate_locked()

        def incorporated() -> None:
            with self._lock:
                scope.verified = True

        unsubscribe = None
        try:
            unsubscribe = observe_writes(saved)
            yield incorporated
        except BaseException:
            scope.verified = False
            raise
        finally:
            if unsubscribe is not None:
                unsubscribe()
            self._refresh_scope.reset(token)
            with self._lock:
                if scope.changed and not scope.verified:
                    invalidate_locked()

    @contextmanager
    def publication_current(
        self, epoch: tuple[str, int] | tuple[str, int, int], *, project: str | None = None,
        dependency_epochs: dict[str, int] | None = None,
    ) -> Iterator[None]:
        with self._lock:
            if not self._admitting or epoch[0] != self.store.generation:
                raise ProjectionUnavailable("current-roster observation changed before publication")
            if self._publication_writers or (project is not None and self._project_writers.get(project, 0)):
                raise PublicationEpochChanged("current-roster observation changed before publication")
            if project is not None:
                current: tuple[str, int] | tuple[str, int, int] = (
                    self.store.generation, self._publication_epoch,
                    self._project_epochs.get(project, 0),
                )
            else:
                current = (self.store.generation, self._publication_epoch)
            if epoch != current:
                raise PublicationEpochChanged("current-roster observation changed before publication")
            if dependency_epochs:
                for dep, dep_epoch in dependency_epochs.items():
                    if self._project_writers.get(dep, 0) or self._project_epochs.get(dep, 0) != dep_epoch:
                        raise PublicationEpochChanged("current-roster observation changed before publication")
            yield

    def _set_claim_dependencies_locked(self, project: str, claim_dependencies: Iterable[str]) -> None:
        new_deps = {dep for dep in claim_dependencies if dep and dep != project}
        old_deps = self._project_dependencies.get(project, set())
        for removed in old_deps - new_deps:
            parents = self._dependent_projects.get(removed)
            if parents is not None:
                parents.discard(project)
                if not parents:
                    self._dependent_projects.pop(removed, None)
        for added in new_deps - old_deps:
            self._dependent_projects.setdefault(added, set()).add(project)
        if new_deps:
            self._project_dependencies[project] = new_deps
        else:
            self._project_dependencies.pop(project, None)

    def publish(
        self, project: str, rows: Iterable[_Document], *, observed_at: float,
        record_heads: dict[str, _Document] | None = None,
        collected_from: float | None = None,
        refresh_requests: Iterable[tuple[str, _Document]] = (),
        publication_guard: Callable[[], AbstractContextManager[Any]] | None = None,
        expected_epoch: tuple[str, int] | tuple[str, int, int] | None = None,
        active_claimed: Iterable[tuple[str, str]] | None = None,
        claim_dependencies: Iterable[str] | None = None,
        dependency_epochs: dict[str, int] | None = None,
    ) -> None:
        project = _identity(project, name="project")
        started = self._now()
        if collected_from is not None:
            # Freshness ages from when collection began (a :meth:`clock`
            # reading), so a stalled collection cannot publish at age zero.
            if type(collected_from) not in (int, float) or not math.isfinite(collected_from):
                raise ValueError("collected_from must be a finite clock reading")
            started = min(started, collected_from)
        with self._lock:
            store = self.store
            epoch: tuple[str, int] | tuple[str, int, int] = (
                expected_epoch if expected_epoch is not None else (
                    store.generation, self._publication_epoch, self._project_epochs.get(project, 0),
                )
            )
        prepared = store.prepare(
            project, (worktrees_reporting.publication_row(row) for row in rows),
            observed_at=observed_at,
        )
        with ExitStack() as publication:
            try:
                # Control transitions take state before activation. Retain activation
                # through bookkeeping, but release state before serializing callbacks.
                with publication_guard() if publication_guard is not None else nullcontext():
                    publication.enter_context(self._activation_lock)
                    publication.enter_context(self.observations.publication(project))
                    with self.publication_current(
                        epoch, project=project, dependency_epochs=dependency_epochs,
                    ):
                        if self.store is not store:
                            raise ProjectionUnavailable("current-roster publisher changed")
                        store.publish_prepared(prepared, authority_check=self._elected)
                        if claim_dependencies is not None:
                            self._set_claim_dependencies_locked(project, claim_dependencies)
                        if active_claimed is not None:
                            self._active_claimed[project] = set(active_claimed)
                self.native_observations.accepted(project)
                self.observations.accepted(project)
                if self.hook_facts is not None:
                    self.hook_facts.publish(
                        project, store.read(project, contract_version=2),
                        record_heads=record_heads,
                    )
                self.agendas.roster_changed(project)
            except ProjectionUnavailable as exc:
                if store.superseded:
                    self.close_admission("superseded")
                    with self._lock:
                        self._error = str(exc)
                    if self._wake is not None:
                        self._wake.set()
                raise
            # Still under the activation lock: a re-election that clears the
            # freshness map cannot interleave with this publication's mark.
            with self._lock:
                self._publication_errors.pop(project, None)
                self._unready_demand.discard(project)
                self._refreshed[project] = started
                self._changed_pending.pop(project, None)
            if refresh_requests:
                self.refreshes.complete(project, refresh_requests, read=self.read_publication)
        self.feed.changed(project)

    def note_changed(self, path: str | None) -> None:
        """Queue a worktree state-change event for the next sweep's publish set.

        Unlike a read, this records no project demand, so events alone never
        keep an idle resident alive; they only make the next woken sweep
        republish the affected project. ``None`` (or overflow) means "every
        project this resident publishes".
        """
        key = None if path is None else str(path)
        resolver = self._project_resolver
        resolved_project: str | None = None
        if key is not None and resolver is not None:
            try:
                candidate = resolver(key)
                if isinstance(candidate, str) and candidate:
                    resolved_project = candidate
            except Exception:
                resolved_project = None
        with self._lock:
            if not self._admitting:
                return
            scope = self._refresh_scope.get()
            if (
                scope is not None and key == scope.path
                and threading.get_ident() == scope.thread_id
                and scope.own_save and not scope.verified
            ):
                scope.own_save = False
                scope.changed = True
            elif resolved_project is not None:
                affected = self._affected_projects_locked(resolved_project)
                for name in affected:
                    self._project_epochs[name] = self._project_epochs.get(name, 0) + 1
                self._changed_projects.update(affected - {resolved_project})
            else:
                self._publication_epoch += 1
            # Only a new distinct path past capacity overflows; duplicates are no-ops.
            if key is None or (
                key not in self._changed_paths
                and len(self._changed_paths) >= _CHANGED_PATH_LIMIT
            ):
                self._changed_all = True
                self._changed_paths.clear()
            elif not self._changed_all:
                self._changed_paths.add(key)
        if self._wake is not None:
            self._wake.set()

    def take_changed_projects(self, resolve: Callable[[str], str | None]) -> set[str]:
        """Return projects with unpublished change events; unresolved paths mean all.

        A changed project stays pending until a publication succeeds, so a
        sweep that fails or defers before publishing (for example a transient
        mux-listing failure) does not lose its event. Retries are bounded to
        ``_CHANGED_RETRY_SWEEPS`` sweeps per event; after that the project
        simply ages to stale like any unrefreshed roster.
        """
        with self._lock:
            paths, everything = self._changed_paths, self._changed_all
            queued_parents = set(self._changed_projects)
            self._changed_paths, self._changed_all = set(), False
            self._changed_projects.clear()
            published = set(self._refreshed)
        projects: set[str] = set()
        if paths or everything or queued_parents:
            published |= self.store.published_projects()
            projects |= queued_parents & published
            unresolved = everything
            for path in () if everything else paths:
                try:
                    project = resolve(path)
                except Exception:
                    project = None
                if isinstance(project, str) and project:
                    projects.add(project)
                else:
                    unresolved = True
            if unresolved:
                projects |= published
        with self._lock:
            if not self._admitting:
                return set()
            for project in projects:
                self._changed_pending[project] = 0
            for project, sweeps in list(self._changed_pending.items()):
                if sweeps >= _CHANGED_RETRY_SWEEPS:
                    del self._changed_pending[project]
                else:
                    self._changed_pending[project] = sweeps + 1
            return set(self._changed_pending)

    def publication_failed(self, project: str, error: Exception) -> None:
        project = _identity(project, name="project")
        with self._lock:
            self._publication_errors[project] = str(error)[:1024] or type(error).__name__
        self.observations.publication_failed(project, error)
        if self.hook_facts is not None:
            self.hook_facts.withdraw(project)
        self.feed.changed(project)

    def producer_failed(self, error: Exception) -> None:
        for project in self.store.published_projects() | self.demand_projects():
            self.publication_failed(project, error)

    def shutdown(self) -> None:
        with self._activation_lock:
            self._terminated = True
            self.close_admission("closed")
            self.observations.shutdown()
            self.store.close()
