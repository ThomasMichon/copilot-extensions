"""Resident current-roster authority on the monitor's authenticated control plane."""

from __future__ import annotations

import math
import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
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
)
from .worktrees_runtime_contract import (
    _FIELDS as _FIELDS,
    _FRESHNESS_FLOOR_SECONDS as _FRESHNESS_FLOOR_SECONDS,
    CAPABILITY,
    CHARTER_CAPABILITY,
    CONTRACT_VERSION,
    READ_ACTION,
    PublicationEpochChanged,
    affected_projects,
    age_changed_pending,
    epoch_changed,
    freshness_bound_for,
    label_passive_freshness,
    native_write_project,
    owner_generation,
    request_selection,
    set_claim_dependencies,
    settle_unready_tokens,
    untargeted_mid_sweep_changed,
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


_DEMAND_LINGER_SECONDS = 30.0
_CHANGED_PATH_LIMIT = 256
_CHANGED_RETRY_SWEEPS = 3

__all__ = [
    "CAPABILITY",
    "CHARTER_CAPABILITY",
    "CONTRACT_VERSION",
    "READ_ACTION",
    "PublicationEpochChanged",
    "WorktreesRuntime",
    "freshness_bound_for",
    "owner_generation",
    "request_selection",
]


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
        self._unready_tokens: dict[str, set[str]] = {}
        self._attempted_unready: dict[str, set[str]] = {}
        # Monotonic start of each project's last successful publication by this
        # resident. Passive reads compare it with the bound at request time, so
        # a hung sweep loop ages out instead of vouching for an old roster.
        self._refreshed: dict[str, float] = {}
        self._freshness_bound = float(freshness_bound)
        self._changed_paths: set[str] = set()
        self._changed_projects: set[str] = set()
        self._targeted_projects: set[str] = set()
        self._changed_all = False
        self._activation_epoch = 0
        self._publication_epoch = 0
        self._publication_writers = 0
        self._project_epochs: dict[str, int] = {}
        self._project_untargeted_epochs: dict[str, int] = {}
        self._project_writers: dict[str, int] = {}
        self._last_publish_incremental: dict[str, bool] = {}
        self._project_resolver: Callable[[str], str | None] | None = None
        self._config_cache_for_project: Callable[[str], Any] | None = None
        self._active_claimed: dict[str, set[tuple[str, str]]] = {}
        self._project_claim_edges: dict[str, set[tuple[str, str, str]]] = {}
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
        from .fleet_mirror_transport import FleetMirrorRuntime
        from .owner_observation_adapter import OwnerObservationAdapter
        from .owner_observation_native_intake import NativeIntake
        from .terminal_control import TerminalControlRuntime
        from .worktrees_incremental import IncrementalPublicationState
        from .worktrees_refresh import RefreshRequests

        self.agendas = AgendaRuntime(self)
        self.fleet_mirror = FleetMirrorRuntime(
            self.store.db_path.parent / "worktrees-fleet-mirror.sqlite3",
            read_elected=lambda: True if self._read_elected is None else self._read_elected(),
        )
        self.terminal_control = TerminalControlRuntime(admitted=lambda: (self._read_elected is None or self._read_elected()) and (self._elected is None or self._elected()), state_path=self.store.db_path.parent / "terminal-control-state.sqlite3")
        self.observations = OwnerObservationAdapter(self)
        self.native_observations = NativeIntake(self)
        self.refreshes = RefreshRequests()
        self.incremental = IncrementalPublicationState()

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
                self._activation_epoch += 1
                self._publication_epoch += 1
                self._reason = "ready"
                self._error = None
                self._unready_demand.clear(); self._unready_tokens.clear(); self._attempted_unready.clear()
                self._refreshed.clear(); self._last_publish_incremental.clear()
                self._changed_pending.clear(); self._changed_projects.clear(); self._targeted_projects.clear()
                self._active_claimed.clear(); self._project_claim_edges.clear(); self._dependent_projects.clear(); self._project_dependencies.clear()
                self.refreshes.clear()
                self.incremental.clear()
            self.feed.activate(); self.agendas.activate(); self.terminal_control.activate()
            self.fleet_mirror.activate(generation=self.store.generation, authority_check=self._elected)
            self.observations.activate(); self.native_observations.activate()
            if self.hook_facts is not None:
                self.hook_facts.activate()
            if self._wake is not None:
                self._wake.set()

    def close_admission(self, reason: str = "draining") -> None:
        with self._lock:
            self._admitting = False
            self._activation_epoch += 1
            self._publication_epoch += 1
            self._reason = reason
            self._unready_tokens.clear(); self._attempted_unready.clear(); self._last_publish_incremental.clear()
            self._changed_pending.clear(); self._changed_projects.clear(); self._targeted_projects.clear()
            self._active_claimed.clear(); self._project_claim_edges.clear(); self._dependent_projects.clear(); self._project_dependencies.clear()
            self.refreshes.clear()
            self.incremental.clear()
        self.feed.close(reason); self.native_observations.close_admission()
        self.agendas.close(reason); self.fleet_mirror.close(reason); self.terminal_control.close(reason)
        self.observations.close_admission(reason)
        if self.hook_facts is not None:
            self.hook_facts.close()

    def health(self) -> _Document:
        from .worktrees_feed import BOOTSTRAP_CAPABILITY, FEED_CAPABILITY
        from .worktrees_refresh import CAPABILITY as REFRESH_CAPABILITY, PROJECT_REFRESH_CAPABILITY

        with self._lock:
            result: _Document = {
                "capabilities": [
                    CAPABILITY, CHARTER_CAPABILITY, FEED_CAPABILITY, BOOTSTRAP_CAPABILITY, REFRESH_CAPABILITY, PROJECT_REFRESH_CAPABILITY,
                    observations.CAPABILITY, "picker-bootstrap-v1",
                    worktrees_reporting.CAPABILITY,
                    "worktree-agendas-v1", "worktree-agendas-v2", "worktree-agendas-graph-v1",
                    "fleet-mirror-v1", "terminal-control-v1",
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
        return affected_projects(project, self._dependent_projects)

    def _resolve_project(self, path: str | None) -> str | None:
        if path is None:
            return None
        try:
            candidate = self._project_resolver(path) if self._project_resolver is not None else None
        except Exception:
            candidate = None
        return candidate if isinstance(candidate, str) and candidate else self.incremental.root_index.project_for(path)

    def _bump_epochs_locked(
        self, project: str | None, *, targeted: bool = False,
        targeted_parents: Mapping[str, tuple[str, ...]] | None = None,
    ) -> set[str]:
        """Bump the project's (and dependents') epochs, or the global epoch when unknown."""
        if project is None:
            self._publication_epoch += 1
            return set()
        affected = self._affected_projects_locked(project)
        for name in affected:
            if name != project and targeted and targeted_parents is not None and name in targeted_parents:
                if not targeted_parents[name]:
                    continue
                self._project_epochs[name] = self._project_epochs.get(name, 0) + 1
                continue
            next_ep = self._project_epochs.get(name, 0) + 1
            self._project_epochs[name] = next_ep
            if not targeted or name != project:
                self._project_untargeted_epochs[name] = next_ep
        return affected

    def last_publish_was_incremental(self, project: str) -> bool:
        with self._lock:
            return bool(self._last_publish_incremental.get(project, False))

    def _native_write_project(self, payload: _Document) -> str | None:
        return native_write_project(payload, self._project_resolver)

    def native_compute(self, kind: str, payload: _Document) -> _Document:
        project = self._native_write_project(payload)
        affected: set[str] | None = None
        with self._lock:
            if project is not None:
                affected = self._affected_projects_locked(project)
                for name in affected:
                    next_ep = self._project_epochs.get(name, 0) + 1
                    self._project_epochs[name] = next_ep
                    if name != project:
                        self._project_untargeted_epochs[name] = next_ep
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
                        next_ep = self._project_epochs.get(name, 0) + 1
                        self._project_epochs[name] = next_ep
                        if name != project:
                            self._project_untargeted_epochs[name] = next_ep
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
        if action == "terminal-control":
            return self.terminal_control.handle(payload)
        if action in {"fleet-mirror-read", "fleet-mirror-apply"}:
            return self.fleet_mirror.handle(action, payload)
        return self.agendas.publish(payload) if action == "agenda-publish" else self.agendas.read(payload)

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
        elif action == "fleet-mirror-feed":
            reader = cast(_Stream, self.fleet_mirror.stream)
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
            **self.fleet_mirror.counts(server), **self.terminal_control.counts(server),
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
            self._unready_tokens.pop(project, None)
            self._attempted_unready.pop(project, None)
        self._demand[project] = now

    def register_project_demand(
        self, project: str, *, unready: bool = False, worktree_id: str | None = None,
    ) -> None:
        """Renew admitted producer demand, coalescing wakes for unready projects."""
        target_path = (
            self.incremental.worktree_path_for(project, worktree_id)
            if unready and worktree_id else None
        )
        with self._lock:
            if not self._admitting:
                return
            self._record_demand_locked(project)
            token = f"unready:{worktree_id or '*'}"
            already_attempted = token in self._attempted_unready.get(project, ())
            is_new_unready = unready and (
                project not in self._unready_demand
                or (project in self._refreshed and not already_attempted and token not in self._unready_tokens.get(project, ()))
            )
            if is_new_unready:
                self._unready_demand.add(project)
                if project in self._refreshed:
                    if not already_attempted:
                        self._unready_tokens.setdefault(project, set()).add(token)
                    if target_path is not None and not self._changed_all and len(self._changed_paths) < _CHANGED_PATH_LIMIT:
                        self._changed_paths.add(target_path)
                        self._targeted_projects.add(project)
                    else:
                        self._changed_projects.add(project)
                if self._wake is not None:
                    self._wake.set()

    def pending_refresh_ids(self) -> dict[str, set[str]]:
        """Pending point/project refresh IDs plus coalesced cold-observation demand tokens."""
        pending = {proj: set(ids) for proj, ids in self.refreshes.pending_request_ids(now=self._now()).items()}
        with self._lock:
            for proj, tokens in self._unready_tokens.items():
                if tokens:
                    pending.setdefault(proj, set()).update(tokens)
        return pending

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
        from .worktrees_refresh import admit_refresh, attach_refresh_receipt

        with self._lock:
            if not self._admitting:
                return self._failure(
                    self._reason, self._error or "current-roster admission closed"
                )
            if demand:
                self._record_demand_locked(project)
            publication_error = self._publication_errors.get(project)
            refreshed_at = self._refreshed.get(project)
            try:
                refresh_receipt, project_receipt, wake_refresh, pending_msg = admit_refresh(
                    self.refreshes, project, selection, payload, now=self._now(),
                )
            except ProjectionError as exc:
                return self._failure(getattr(exc, "code", "invalid-request"), str(exc))
            if pending_msg is not None:
                if wake_refresh and self._wake is not None:
                    self._wake.set()
                return self._failure("unready", pending_msg)
        try:
            result = self.read_publication(
                project, **selection, contract_version=payload["contract_version"],
                include_charter=bool(payload.get("include_charter", False)),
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
        receipt_err = attach_refresh_receipt(result, refresh_receipt, project_receipt)
        if receipt_err is not None:
            return self._failure("refresh-unavailable", receipt_err)
        if payload["contract_version"] == observations.VERSION:
            result["project"] = project
        if publication_error is not None:
            result["availability"] = {"status": "stale", "reason": publication_error}
        if not demand or refreshed_at is not None:  # demand reads: age only, unlabeled
            self._label_passive_freshness(result, refreshed_at, label=not demand)
        return result

    def _label_passive_freshness(self, result: _Document, refreshed_at: float | None, *, label: bool = True) -> None:
        label_passive_freshness(
            result, refreshed_at, now=self._now(), bound=self._freshness_bound, label=label,
        )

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
            for stale in [p for p in self._unready_tokens if p not in self._demand]:
                self._unready_tokens.pop(stale, None)
            for stale in [p for p in self._attempted_unready if p not in self._demand]:
                self._attempted_unready.pop(stale, None)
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
    ) -> tuple[str, int, int] | tuple[str, int, int, int]:
        with self._lock:
            if project is None:
                return self.store.generation, self._publication_epoch, self._activation_epoch
            return (
                self.store.generation, self._publication_epoch,
                self._project_epochs.get(project, 0), self._activation_epoch,
            )

    def snapshot_project_epochs(self) -> dict[str, int]:
        """Snapshot every project's current epoch before reading cross-project descendants."""
        with self._lock:
            return dict(self._project_epochs)

    def invalidate_publication(self, project: str | None = None) -> None:
        with self._lock:
            self._bump_epochs_locked(project if isinstance(project, str) and project else None)

    def invalidate_targets(
        self, targets: Iterable[str] | None, *, fallback_cwd: str | None = None,
    ) -> None:
        """Invalidate worktrees touched by a hook mutation and their claims-graph blast radius."""
        from . import worktrees_sweep_tiers

        worktrees_sweep_tiers.invalidate_targets(self, targets, fallback_cwd=fallback_cwd)

    @contextmanager
    def refreshing_record(
        self, path: str, *, record_path: Path | None = None,
    ) -> Iterator[Callable[[], None]]:
        from .tracking_save_notifications import observe_writes

        scope = _RefreshScope(path, threading.get_ident())
        token = self._refresh_scope.set(scope)
        project = self._resolve_project(path)  # scope invalidation to the record's project

        def saved(saved_path: Path, record: WorktreeRecord) -> None:
            if record.worktree_path != path:
                return
            with self._lock:
                if saved_path == record_path and threading.get_ident() == scope.thread_id:
                    scope.own_save = True
                else:
                    self._bump_epochs_locked(project)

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
                    self._bump_epochs_locked(project)

    def _epoch_changed_locked(
        self, epoch: tuple[Any, ...], *, project: str | None = None,
        dependency_epochs: dict[str, int] | None = None, new_dependencies: Iterable[str] | None = None,
    ) -> bool:
        return epoch_changed(
            epoch, generation=self.store.generation, publication_epoch=self._publication_epoch,
            activation_epoch=self._activation_epoch, publication_writers=self._publication_writers,
            project_writers=self._project_writers, project_epochs=self._project_epochs, project=project,
            dependency_epochs=dependency_epochs, project_untargeted_epochs=self._project_untargeted_epochs,
            new_dependencies=new_dependencies,
        )

    def _activation_changed_locked(self, epoch: tuple[Any, ...], *, project: str | None = None) -> bool:
        if not self._admitting or epoch[0] != self.store.generation:
            return True
        return len(epoch) == (4 if project is not None else 3) and epoch[-1] != self._activation_epoch

    @contextmanager
    def publication_current(
        self, epoch: tuple[Any, ...], *, project: str | None = None,
        dependency_epochs: dict[str, int] | None = None, new_dependencies: Iterable[str] | None = None,
    ) -> Iterator[bool]:
        """Fence closed/reactivated owners; report mid-sweep changes instead of aborting."""
        with self._lock:
            if self._activation_changed_locked(epoch, project=project):
                raise ProjectionUnavailable("current-roster observation changed before publication")
            yield self._epoch_changed_locked(epoch, project=project, dependency_epochs=dependency_epochs, new_dependencies=new_dependencies)

    def _set_claim_dependencies_locked(self, project: str, claim_dependencies: Iterable[str]) -> None:
        set_claim_dependencies(
            project, claim_dependencies, self._project_dependencies, self._dependent_projects,
        )

    def publish(
        self, project: str, rows: Iterable[_Document], *, observed_at: float,
        record_heads: dict[str, _Document] | None = None,
        collected_from: float | None = None,
        refresh_requests: Iterable[tuple[str, _Document]] = (),
        project_refresh_ids: Iterable[str] = (),
        publication_guard: Callable[[], AbstractContextManager[Any]] | None = None,
        expected_epoch: tuple[str, int] | tuple[str, int, int] | tuple[str, int, int, int] | None = None,
        active_claimed: Iterable[tuple[str, str]] | None = None,
        claim_dependencies: Iterable[str] | None = None,
        claim_edges: Iterable[tuple[str, str, str]] | None = None,
        claim_edges_replaced_owners: Iterable[str] | None = None,
        dependency_epochs: dict[str, int] | None = None,
        incremental: tuple[Iterable[str], int] | None = None,
    ) -> None:
        from . import worktrees_incremental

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
            epoch: tuple[Any, ...] = (
                expected_epoch if expected_epoch is not None else (
                    store.generation, self._publication_epoch,
                    self._project_epochs.get(project, 0), self._activation_epoch,
                )
            )
        prepared = worktrees_incremental.prepare_for_publish(
            store, project, rows, observed_at=observed_at, incremental=incremental,
        )
        with self._lock:
            prior_deps = set(self._project_dependencies.get(project, ()))
            prior_edges = set(self._project_claim_edges.get(project, ()))
        new_deps = ({d for d in claim_dependencies if d and d != project} - prior_deps) if claim_dependencies is not None else set()
        cur_edges = (
            None if claim_edges is None
            else ({e for e in prior_edges if e[0] not in set(claim_edges_replaced_owners)} | set(claim_edges))
            if claim_edges_replaced_owners is not None else set(claim_edges)
        )
        if cur_edges is not None:
            new_deps |= {tp for _w, tp, _tw in (cur_edges - prior_edges) if tp and tp != project}
        mid_sweep_changed = False
        with ExitStack() as publication:
            try:
                # Control transitions take state before activation. Retain activation
                # through bookkeeping, but release state before serializing callbacks.
                with publication_guard() if publication_guard is not None else nullcontext():
                    publication.enter_context(self._activation_lock)
                    publication.enter_context(self.observations.publication(project))
                    with self.publication_current(epoch, project=project, dependency_epochs=dependency_epochs, new_dependencies=new_deps) as changed_during_sweep:
                        mid_sweep_changed = changed_during_sweep
                        if self.store is not store:
                            raise ProjectionUnavailable("current-roster publisher changed")
                        store.publish_prepared(prepared, authority_check=self._elected)
                        if claim_dependencies is not None:
                            self._set_claim_dependencies_locked(project, claim_dependencies)
                        if cur_edges is not None:
                            self._project_claim_edges[project] = cur_edges
                        if active_claimed is not None:
                            self._active_claimed[project] = set(active_claimed)
                self.native_observations.accepted(project)
                self.observations.accepted(project)
                if self.hook_facts is not None:
                    worktrees_incremental.publish_hook_facts(
                        self.hook_facts, store, project, prepared,
                        incremental=incremental, record_heads=record_heads,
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
            wake_for_followup = False
            with self._lock:
                self._publication_errors.pop(project, None)
                self._unready_demand.discard(project)
                settle_unready_tokens(
                    project, self._unready_tokens, self._attempted_unready,
                    is_ready=self.observations.is_ready,
                )
                self._refreshed[project] = started
                self._last_publish_incremental[project] = incremental is not None
                if (
                    mid_sweep_changed or (
                        self._admitting and epoch[0] == self.store.generation
                        and self._epoch_changed_locked(epoch, project=project, dependency_epochs=dependency_epochs, new_dependencies=new_deps)
                    )
                ):
                    mid_sweep_changed = True
                    # Note concurrent changes for the next throttled sweep instead
                    # of discarding this publication and stun-locking updates.
                    self._changed_pending[project] = 0
                    if (
                        untargeted_mid_sweep_changed(
                            epoch, project=project, publication_epoch=self._publication_epoch,
                            publication_writers=self._publication_writers, project_writers=self._project_writers,
                            project_epochs=self._project_epochs, project_untargeted_epochs=self._project_untargeted_epochs,
                            dependency_epochs=dependency_epochs, new_dependencies=new_deps,
                        )
                        or project not in self._targeted_projects
                    ):
                        self._changed_projects.add(project)
                    wake_for_followup = self._admitting
                else:
                    self._changed_pending.pop(project, None)
            self.incremental.clear_targets(project)
            if refresh_requests and not mid_sweep_changed:
                self.refreshes.complete(project, refresh_requests, read=self.read_publication)
            if project_refresh_ids and not mid_sweep_changed and incremental is None:
                if (pub_rev := store.current_revision(project)) is not None:
                    self.refreshes.complete_projects(project, project_refresh_ids, generation=store.generation, revision=pub_rev)
        if wake_for_followup and self._wake is not None:
            self._wake.set()
        self.feed.changed(project)

    def note_handoff_wake(self, worktree_id: Any, *, worktree_path: Any = None) -> None:
        """Route a ``handoffWake`` into a targeted change when uniquely resolvable."""
        if isinstance(worktree_path, str) and worktree_path:
            self.note_changed(worktree_path)
            return
        resolved = self.incremental.unique_worktree_path(worktree_id) if isinstance(worktree_id, str) and worktree_id else None
        self.note_changed(resolved)

    def note_changed(self, path: str | None) -> None:
        """Queue a worktree state-change event for the next sweep's publish set.

        Unlike a read, this records no project demand, so events alone never
        keep an idle resident alive; they only make the next woken sweep
        republish the affected project. ``None`` (or overflow) means "every
        project this resident publishes".
        """
        key = None if path is None else str(path)
        resolved_project = self._resolve_project(key)
        from . import worktrees_sweep_tiers

        parent_targets = worktrees_sweep_tiers.claiming_parent_paths_for_target(
            self.incremental, resolved_project, key,
        ) if key is not None and resolved_project is not None else {}
        with self._lock:
            if not self._admitting:
                return
            # Only a new distinct path past capacity overflows; duplicates are no-ops.
            overflow = key is None or (
                key not in self._changed_paths
                and len(self._changed_paths) >= _CHANGED_PATH_LIMIT
            )
            if overflow:
                self._changed_all = True
                self._changed_paths.clear()
                self._targeted_projects.clear()
            elif not self._changed_all and key is not None:
                self._changed_paths.add(key)
            is_targeted = not overflow and not self._changed_all and resolved_project is not None
            if is_targeted and resolved_project is not None:
                self._targeted_projects.add(resolved_project)
            scope = self._refresh_scope.get()
            if (
                scope is not None and key == scope.path
                and threading.get_ident() == scope.thread_id
                and scope.own_save and not scope.verified
            ):
                scope.own_save = False
                scope.changed = True
            else:
                affected = self._bump_epochs_locked(resolved_project, targeted=is_targeted, targeted_parents=parent_targets if is_targeted else None)
                for target_proj in affected:
                    if target_proj == resolved_project and not (is_targeted and target_proj in parent_targets):
                        continue
                    if not (is_targeted and target_proj in parent_targets):
                        self._changed_projects.add(target_proj)
                        continue
                    for parent_wt in parent_targets[target_proj]:
                        if not self._changed_all and (parent_wt in self._changed_paths or len(self._changed_paths) < _CHANGED_PATH_LIMIT):
                            self._changed_paths.add(parent_wt); self._targeted_projects.add(target_proj)
                        else:
                            self._changed_projects.add(target_proj)
        if self._wake is not None:
            self._wake.set()

    def take_changed_projects(
        self, resolve: Callable[[str], str | None], *, deferred: Iterable[str] = (),
    ) -> set[str]:
        """Return projects with unpublished change events; unresolved paths mean all.

        A changed project stays pending until a publication succeeds, so a
        sweep that fails or defers before publishing (for example a transient
        mux-listing failure) does not lose its event. Retries are bounded to
        ``_CHANGED_RETRY_SWEEPS`` sweeps per event; after that the project
        simply ages to stale like any unrefreshed roster. Projects currently
        held in ``deferred`` (intentional throttle coalescing) do not age out.
        """
        with self._lock:
            paths, everything = self._changed_paths, self._changed_all
            queued_parents = set(self._changed_projects)
            self._changed_paths, self._changed_all = set(), False
            self._changed_projects.clear()
            self._targeted_projects.clear()
            published = set(self._refreshed)
        from . import worktrees_incremental

        projects: set[str] = set()
        targeted: dict[str, set[str]] = {}
        full_projects: set[str] = set()
        if paths or everything or queued_parents:
            published |= self.store.published_projects()
            projects, targeted, full_projects = worktrees_incremental.resolve_changed_targets(
                paths, everything=everything, queued_parents=queued_parents,
                published=published, resolve=self.incremental.root_index.wrap_resolver(resolve),
            )
        deferred_set = set(deferred)
        with self._lock:
            if not self._admitting:
                return set()
            expired, pending = age_changed_pending(
                self._changed_pending, projects, deferred=deferred_set, retry_sweeps=_CHANGED_RETRY_SWEEPS,
            )
        if targeted or full_projects:
            self.incremental.record_targets(targeted, full_projects)
        for project in expired:
            self.incremental.clear_targets(project)
        return pending

    def publication_failed(self, project: str, error: Exception) -> None:
        project = _identity(project, name="project")
        with self._lock:
            self._publication_errors[project] = str(error)[:1024] or type(error).__name__
            self._last_publish_incremental.pop(project, None)
        self.incremental.discard(project)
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
