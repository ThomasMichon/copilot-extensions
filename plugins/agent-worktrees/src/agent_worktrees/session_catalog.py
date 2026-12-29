"""Bounded resident catalog and worktree-record reconciliation."""

from __future__ import annotations

import os
import time
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Protocol

from . import config as cfg
from . import installer
from . import session_dir_cache
from . import session_liveness
from . import session_projection
from . import sessions
from . import tracking

_DEFAULT_RECORD_BUDGET = 16
_DEFAULT_SESSION_BUDGET = 32
_DEFAULT_PROJECTION_BUDGET = 16
_MAX_VERIFIED_PROJECTIONS = 1024
_LIVE_RETRY_STEPS = 4

# fsmonitor reap throttling (see _maybe_reap_fsmonitor): bound how often a
# persistently-dark record re-spawns `git fsmonitor--daemon stop`, and cap the
# per-worktree cooldown map so an ever-growing fleet of worktree_ids across a
# long-lived resident monitor cannot leak memory.
_FSMONITOR_REAP_COOLDOWN_S = 300.0
_MAX_FSMONITOR_REAP_TRACKED = 2048

# Repo-scoped freshness sweep throttling (worktree-finality-and-obligations
# Phase 9; see _maybe_refresh_repo_freshness): bound how often ANY active
# record of the same repo triggers a real `git fetch` for the freshness
# ledger, and cap the per-repo cooldown map the same way the fsmonitor reap
# cooldown map is capped. Callers that need a fresher ledger (`status`,
# `sync`, closure descriptors) still fetch on demand when it is stale.
_REPO_FRESHNESS_SWEEP_COOLDOWN_S = 300.0
_MAX_REPO_FRESHNESS_TRACKED = 512
#: Bound each sweep fetch so one stalled `git fetch` (network down, a slow
#: remote) cannot hang the resident monitor's tick.
_REPO_FRESHNESS_FETCH_TIMEOUT_S = 15.0


class _DirEntryIterator(Protocol):
    def __next__(self) -> os.DirEntry[str]: ...

    def close(self) -> None: ...


def _tracking_api() -> ModuleType:
    """Resolve facade helpers through ``tracking``, where callers patch them."""
    return tracking


def _path_key(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def _read_lock_pids_checked(entry: Path) -> tuple[list[int], bool]:
    try:
        with os.scandir(entry) as items:
            names = [
                norm for item in items
                if (norm := os.path.normcase(item.name)).startswith("inuse.") and norm.endswith(".lock")
            ]
    except OSError:
        return [], False
    pids: list[int] = []
    for name in names:
        parts = name[:-5].split(".")
        if len(parts) < 2:
            continue
        try:
            pids.append(int(parts[1]))
        except ValueError:
            continue
    return pids, True


def _session_live_pid(entry: Path) -> int | None:
    try:
        pids = session_dir_cache.read_lock_pids_cached(entry, _read_lock_pids_checked)
    except Exception:
        return None
    for pid in pids:
        try:
            if sessions._call_is_copilot_process(pid, lock_path=entry / f"inuse.{pid}.lock"):
                return pid
        except Exception:
            continue
    return None


def _canonical_timestamp(value: object) -> str:
    if value is None:
        return ""
    try:
        text = value.isoformat() if hasattr(value, "isoformat") else str(value)
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone().replace(tzinfo=None)
        return parsed.strftime("%Y-%m-%dT%H:%M:%S")
    except (ValueError, TypeError, OverflowError):
        return ""


def _session_observation(entry: Path) -> dict[str, Any] | None:
    try:
        if not entry.is_dir() or sessions._is_detached_session(entry):
            return None
        if not (entry / "session.db").exists() and not (entry / "events.jsonl").exists():
            return None
        ws_file = entry / "workspace.yaml"
        if not ws_file.is_file():
            return None
        meta = session_dir_cache.read_workspace_metadata(ws_file)
    except Exception:
        return None
    if meta is None or not meta.has_mapping or not meta.cwd.strip():
        return None
    return {
        "session_id": entry.name,
        "cwd": meta.cwd,
        "started_at": _canonical_timestamp(meta.started_at_raw or None),
        "summary": meta.raw_summary,
        "entry": entry,
    }


class ResidentSessionReconciler:
    """Incrementally catalog sessions and reconcile records within fixed budgets."""

    def __init__(
        self,
        *,
        record_budget: int = _DEFAULT_RECORD_BUDGET,
        session_budget: int = _DEFAULT_SESSION_BUDGET,
        projection_budget: int = _DEFAULT_PROJECTION_BUDGET,
        register_monitor_session: Callable[[str, str | None], bool] | None = None,
        mux_max_age: float = 45.0,
    ) -> None:
        self.record_budget = max(1, record_budget)
        self.session_budget = max(1, session_budget)
        self.projection_budget = max(1, projection_budget)
        self.register_monitor_session = register_monitor_session
        self.mux_max_age = mux_max_age
        self._projects: list[str] = []
        self._project_cursor = 0
        self._record_project: str | None = None
        self._record_iter: _DirEntryIterator | None = None
        self._project_path_keys: dict[str, set[str]] = {}
        self._pending_paths: dict[str, dict[str, tuple[str, str, Path, str]]] = {}
        self._paths: dict[str, tuple[str, str, Path, str]] = {}
        self._project_head_keys: dict[str, set[tuple[str, str]]] = {}
        self._pending_heads: dict[tuple[str, str], str | None] = {}
        self._heads: dict[tuple[str, str], str | None] = {}
        self._session_iter: _DirEntryIterator | None = None
        self._live_mux: set[str] | None = None
        self._live_mux_at: float | None = None
        self._projection_queue: dict[
            tuple[str, str, str], tuple[Path, int, int, int]
        ] = {}
        self._projection_verified: dict[
            tuple[str, str, str], tuple[int, int, int]
        ] = {}
        self._projection_cooldown: dict[tuple[str, str, str], int] = {}
        self._step_number = 0
        self._fsmonitor_reap_checked: dict[str, float] = {}
        self._repo_freshness_checked: dict[str, float] = {}

    def observe_mux(self, session_names: set[str]) -> None:
        """Publish a successful full mux observation for later record stamps."""
        self._live_mux = set(session_names)
        self._live_mux_at = time.monotonic()

    @property
    def has_live_worktree_mux(self) -> bool:
        """Whether the latest successful mux catalog contains any ``wt-*`` root."""
        return bool(
            self._live_mux is not None
            and any(name.startswith("wt-") for name in self._live_mux)
        )

    @property
    def has_mux_observation(self) -> bool:
        """Whether a successful mux catalog is available for dark proof."""
        return self._live_mux is not None

    def _fresh_live_mux(self) -> set[str] | None:
        """The latest mux catalog while it is fresh enough for dark proof."""
        if (
            self._live_mux is None
            or self._live_mux_at is None
            or time.monotonic() - self._live_mux_at > self.mux_max_age
        ):
            return None
        return self._live_mux

    def _refresh_projects(self) -> None:
        try:
            raw = installer.read_projects_registry().get("projects", {})
        except Exception:
            raw = {}
        names = sorted(
            name for name in raw
            if isinstance(name, str) and name and name != "agent-worktrees"
        )
        if names == self._projects:
            return
        removed = set(self._projects) - set(names)
        for project in removed:
            for path_key in self._project_path_keys.pop(project, set()):
                self._paths.pop(path_key, None)
            for head_key in self._project_head_keys.pop(project, set()):
                self._heads.pop(head_key, None)
        self._projects = names
        self._project_cursor = 0
        self._close_record_iter()

    def _close_record_iter(self, *, commit: bool = False) -> None:
        project = self._record_project
        if self._record_iter is not None:
            try:
                self._record_iter.close()
            except Exception:
                pass
        if project is not None:
            pending = self._pending_paths.pop(project, {})
            if commit:
                for path_key in self._project_path_keys.pop(project, set()):
                    self._paths.pop(path_key, None)
                self._project_path_keys[project] = set(pending)
                self._paths.update(pending)
                for head_key in self._project_head_keys.pop(project, set()):
                    self._heads.pop(head_key, None)
                head_keys = {
                    key for key in self._pending_heads if key[0] == project}
                self._project_head_keys[project] = head_keys
                for head_key in head_keys:
                    self._heads[head_key] = self._pending_heads.pop(head_key)
            else:
                for head_key in [
                    key for key in self._pending_heads if key[0] == project
                ]:
                    self._pending_heads.pop(head_key, None)
        self._record_iter = None
        self._record_project = None

    def _open_next_project(self) -> bool:
        if not self._projects:
            return False
        project = self._projects[self._project_cursor % len(self._projects)]
        self._project_cursor = (self._project_cursor + 1) % len(self._projects)
        try:
            cfg.set_active_project(project)
            tracking_dir = cfg.tracking_dir()
            iterator = os.scandir(tracking_dir)
        except Exception:
            return False
        self._pending_paths[project] = {}
        self._record_project = project
        self._record_iter = iterator
        return True

    def _repair_head(self, record: tracking.WorktreeRecord) -> bool:
        return bool(_tracking_api().repair_head_cache(record))

    def _queue_projection_repairs(
        self,
        project: str,
        yaml_path: Path,
        record: tracking.WorktreeRecord,
    ) -> None:
        limit = self.projection_budget * 4
        added = 0
        revisions = (
            record.lifecycle_revision,
            record.head_revision,
            record.controller_revision,
        )
        for entry in record.sessions or ():
            if (
                len(self._projection_queue) >= limit
                or added >= self.projection_budget
            ):
                break
            key = (project, entry.session_id, "bound")
            if self._projection_cooldown.get(key, 0) > self._step_number:
                continue
            if self._projection_verified.get(key) == revisions:
                continue
            self._projection_queue[key] = (yaml_path, *revisions)
            added += 1
        for relation in record.controllers:
            session_id = relation.controller_session_id
            if (
                len(self._projection_queue) >= limit
                or added >= self.projection_budget
            ):
                break
            if not session_id:
                continue
            key = (project, session_id, "controller")
            if self._projection_cooldown.get(key, 0) > self._step_number:
                continue
            if self._projection_verified.get(key) == revisions:
                continue
            self._projection_queue[key] = (yaml_path, *revisions)
            added += 1

    def _record_dark_state(
        self,
        record: tracking.WorktreeRecord,
    ) -> str:
        live_mux = self._fresh_live_mux()
        if live_mux is None:
            return "unknown"
        if sessions.mux_session_name(record.worktree_id) in live_mux:
            return "live"
        return (
            "live"
            if sessions.worktree_has_live_session(record)
            else "dark"
        )

    def _remember_projection_verified(
        self,
        key: tuple[str, str, str],
        revisions: tuple[int, int, int],
    ) -> None:
        self._projection_verified.pop(key, None)
        self._projection_verified[key] = revisions
        while len(self._projection_verified) > _MAX_VERIFIED_PROJECTIONS:
            self._projection_verified.pop(next(iter(self._projection_verified)))

    def _cooldown_projection(
        self,
        key: tuple[str, str, str],
    ) -> None:
        self._projection_cooldown.pop(key, None)
        self._projection_cooldown[key] = (
            self._step_number + _LIVE_RETRY_STEPS
        )
        while len(self._projection_cooldown) > _MAX_VERIFIED_PROJECTIONS:
            self._projection_cooldown.pop(next(iter(self._projection_cooldown)))

    def _scan_projections(self) -> dict[str, int]:
        result = {
            "projection_checked": 0,
            "projection_written": 0,
            "projection_current": 0,
            "projection_blocked": 0,
            "projection_deferred": 0,
            "projection_live_conflicts": 0,
            "projection_liveness_unknown": 0,
            "projection_revision_conflicts": 0,
        }
        for key in list(self._projection_queue)[: self.projection_budget]:
            project, session_id, role = key
            yaml_path, lifecycle_revision, head_revision, controller_revision = (
                self._projection_queue.pop(key)
            )
            result["projection_checked"] += 1
            try:
                cfg.set_active_project(project)
                with tracking._RecordLock(yaml_path, blocking=False) as lock:
                    if not lock.acquired:
                        result["projection_deferred"] += 1
                        continue
                    record = tracking.load_record(yaml_path)
                    if (
                        record.lifecycle_revision != lifecycle_revision
                        or record.head_revision != head_revision
                        or record.controller_revision != controller_revision
                    ):
                        result["projection_revision_conflicts"] += 1
                        continue
                    dark_state = self._record_dark_state(record)
                    if dark_state != "dark":
                        if dark_state == "unknown":
                            result["projection_liveness_unknown"] += 1
                        else:
                            result["projection_live_conflicts"] += 1
                        self._cooldown_projection(key)
                        continue
                    if role == "bound":
                        outcome = session_projection.sync_bound(
                            record, session_id, blocking=False
                        )
                    else:
                        outcome = session_projection.sync_controller(
                            record, session_id, blocking=False
                        )
            except Exception:
                outcome = "deferred"
            result[f"projection_{outcome}"] += 1
            if outcome in {"written", "current", "blocked"}:
                self._remember_projection_verified(
                    key,
                    (
                        lifecycle_revision,
                        head_revision,
                        controller_revision,
                    ),
                )
        return result

    def _maybe_reap_fsmonitor(
        self, record: tracking.WorktreeRecord, live: bool,
    ) -> None:
        """Best-effort, cooldown-throttled fsmonitor reap for a dark worktree.

        **Level-triggered, not edge-triggered**: acts on whatever the
        CURRENT fresh mux observation says, not on whether it *changed*
        since the last tick. An edge-only check (this reconciler's first cut,
        #2270) misses every worktree that was *already* dark before the
        reconciler ever started watching it -- overwhelmingly the common
        case: a `finalized` worktree deliberately keeps its directory (see
        `ephemeral-process-reaping.md`), and `core.fsmonitor=true` means any
        later *incidental* git command against that path (an unrelated
        doctor/status probe, a stray `git -C <path> ...`) quietly restarts
        its daemon with nothing left watching for that worktree ever again
        (confirmed live: a worktree finalized 2026-08-28 still had its daemon
        running under the edge-triggered version). Runs for every record
        status -- unlike the rest of `_index_record`'s active-only
        bookkeeping -- since a finalized record is exactly the case this
        must still catch.

        Corroborates with `sessions.worktree_has_live_session` (a real PID
        check) before reaping, and throttles via `_fsmonitor_reap_checked` so
        a persistently-dark record costs one `git` invocation per cooldown
        window, not one per tick.
        """
        if live:
            return
        now = time.monotonic()
        last = self._fsmonitor_reap_checked.get(record.worktree_id)
        if last is not None and now - last < _FSMONITOR_REAP_COOLDOWN_S:
            return
        self._fsmonitor_reap_checked[record.worktree_id] = now
        while len(self._fsmonitor_reap_checked) > _MAX_FSMONITOR_REAP_TRACKED:
            self._fsmonitor_reap_checked.pop(
                next(iter(self._fsmonitor_reap_checked)))
        if sessions.worktree_has_live_session(record):
            return
        _tracking_api().stop_fsmonitor_daemon(record.worktree_path)

    def _maybe_refresh_repo_freshness(
        self, record: tracking.WorktreeRecord,
    ) -> None:
        """Best-effort, cooldown-throttled per-repo freshness-ledger sweep
        (worktree-finality-and-obligations Phase 9).

        Complements the ad hoc writer wired into `__main__.py`'s
        closure-descriptor call sites (a fetch that happens to occur there
        because a caller asked for `--fetch`) with an ACTIVE sweep: this
        resident monitor proactively fetches once per repo per cooldown
        window while the repo has an active worktree, so its
        `upstream_containment` freshness is refreshed for every one of its
        worktrees even when none of them ever pass `--fetch` themselves (the
        default `status-interval` poll never does). Repos whose worktrees are
        all finalized or archived are not fetched; on-demand callers still
        refresh a stale ledger. An addition to the existing resident
        accelerator's own tick, not a second daemon or thread.

        Unlike `_maybe_reap_fsmonitor`, this does NOT gate on mux liveness --
        git-fetch freshness has nothing to do with session liveness, and
        gating it the same way would silently stop sweeping whenever a mux
        observation goes stale, defeating the point of an ACTIVE sweep.
        Throttled per-REPO (not per-worktree-id, unlike the fsmonitor reap
        cooldown) via `_repo_freshness_checked`, so N worktrees of the same
        repo cost one `git fetch` per cooldown window, not N. Skips the
        fetch entirely when the ledger is already fresh (another sweep tick,
        or a `__main__.py` call, beat this one to it), so this never adds a
        redundant fetch on top of one that already happened moments ago.
        Never raises -- a missing/timed-out git, a removed directory, or a
        failed fetch are all silently fine outcomes; the ledger entry simply
        stays (or goes) stale until a later successful attempt.
        """
        repo = record.repo
        if not repo or not record.worktree_path:
            return
        now = time.monotonic()
        last = self._repo_freshness_checked.get(repo)
        if last is not None and now - last < _REPO_FRESHNESS_SWEEP_COOLDOWN_S:
            return
        # A still-fresh ledger does not start a new window: re-check on the
        # scan's next visit to this repo so the fetch lands soon after the
        # ledger lapses instead of a whole cooldown later.
        if _tracking_api().is_repo_fetch_fresh(repo):
            return
        self._repo_freshness_checked[repo] = now
        while len(self._repo_freshness_checked) > _MAX_REPO_FRESHNESS_TRACKED:
            self._repo_freshness_checked.pop(
                next(iter(self._repo_freshness_checked)))
        if not os.path.isdir(record.worktree_path):
            return
        from . import git_ops
        try:
            result = git_ops.git(
                "fetch", "origin", "--quiet",
                cwd=record.worktree_path, check=False, capture=True,
                timeout=_REPO_FRESHNESS_FETCH_TIMEOUT_S, unattended=True,
            )
        except Exception:
            return
        if result.returncode == 0:
            _tracking_api().record_repo_fetch_confirmed(repo)

    def _index_record(self, project: str, yaml_path: Path) -> dict[str, int]:
        result = {"records": 0, "heads": 0, "mux": 0, "registered_mux": 0}
        try:
            record = tracking.load_record(yaml_path)
        except Exception:
            return result
        if record.platform != cfg.detect_platform() or not record.worktree_path:
            return result

        live_mux = self._fresh_live_mux()
        live = False
        if live_mux is not None:
            live = sessions.mux_session_name(record.worktree_id) in live_mux
            # Runs regardless of record.status -- see docstring.
            self._maybe_reap_fsmonitor(record, live)

        if record.status != "active":
            return result

        # Phase 9: not mux-gated (see the method's own docstring for why), but
        # only active records demand the per-repo freshness sweep.
        self._maybe_refresh_repo_freshness(record)
        # A fetch can outlast the mux window; re-check before stamping.
        live_mux = self._fresh_live_mux()
        if live_mux is not None:
            live = sessions.mux_session_name(record.worktree_id) in live_mux
        result["records"] = 1
        key = _path_key(record.worktree_path)
        self._pending_paths.setdefault(project, {})[key] = (
            project, record.worktree_id, yaml_path, record.worktree_path)
        self._pending_heads[(project, record.worktree_id)] = (
            record.resolved_head_session)
        self._queue_projection_repairs(project, yaml_path, record)

        if self._repair_head(record):
            try:
                with tracking._RecordLock(yaml_path, blocking=False) as lock:
                    if lock.acquired:
                        fresh = tracking.load_record(yaml_path)
                        if self._repair_head(fresh):
                            tracking.save_record(fresh, yaml_path)
                            result["heads"] = 1
            except Exception:
                pass

        if live_mux is not None:
            tracking.stamp_mux_live(
                record.worktree_id, live, refresh=live, sync=True)
            result["mux"] = 1
            if live and self.register_monitor_session is not None:
                if self.register_monitor_session(
                    sessions.mux_session_name(record.worktree_id),
                    record.worktree_path,
                ):
                    result["registered_mux"] = 1
        return result

    def _scan_records(self) -> dict[str, int]:
        totals = {"records": 0, "heads": 0, "mux": 0, "registered_mux": 0}
        consumed = 0
        opened = 0
        while consumed < self.record_budget:
            iterator = self._record_iter
            if iterator is None:
                if opened >= max(1, len(self._projects)):
                    break
                opened += 1
                if not self._open_next_project():
                    continue
                iterator = self._record_iter
                if iterator is None:
                    continue
            try:
                entry = next(iterator)
            except StopIteration:
                self._close_record_iter(commit=True)
                continue
            except OSError:
                self._close_record_iter()
                break
            consumed += 1
            try:
                is_record = entry.is_file() and entry.name.endswith(".yaml")
            except Exception:
                continue
            if not is_record:
                continue
            project = self._record_project
            if project is None:
                continue
            cfg.set_active_project(project)
            result = self._index_record(project, Path(entry.path))
            for key in totals:
                totals[key] += result[key]
        return totals

    def _match_worktree(self, cwd: str) -> tuple[str, str, Path, str] | None:
        current = _path_key(cwd)
        while current:
            match = self._paths.get(current)
            if match is not None:
                return match
            parent = os.path.dirname(current)
            if parent == current:
                break
            current = parent
        return None

    @staticmethod
    def _insert_session(
        entries: list[tracking.SessionEntry],
        new_entry: tracking.SessionEntry,
    ) -> None:
        if not new_entry.started_at:
            entries.insert(0, new_entry)
            return
        for index, entry in enumerate(entries):
            if entry.started_at and entry.started_at > new_entry.started_at:
                entries.insert(index, new_entry)
                return
        entries.append(new_entry)

    def _reconcile_session(self, observation: dict[str, Any]) -> dict[str, int]:
        result = {"sessions": 0, "registered": 0, "pids": 0, "heads": 0}
        match = self._match_worktree(observation["cwd"])
        if match is None:
            return result
        project, worktree_id, yaml_path, _worktree_path = match
        cfg.set_active_project(project)
        entry_dir = observation["entry"]
        live_pid = _session_live_pid(entry_dir)
        marked_non_interactive = session_liveness.is_marked_non_interactive_prompt(entry_dir)
        authorized_prompt = session_liveness.is_authorized_prompt_session(entry_dir)
        live_non_interactive = (
            not marked_non_interactive
            and not authorized_prompt
            and live_pid is not None
            and session_liveness.pid_is_non_interactive_prompt(live_pid)
        )
        try:
            with tracking._RecordLock(yaml_path, blocking=False) as lock:
                if not lock.acquired:
                    return result
                record = tracking.load_record(yaml_path)
                if record.status != "active":
                    return result
                if record.sessions is None:
                    record.sessions = []
                result["sessions"] = 1
                if self._repair_head(record):
                    result["heads"] = 1
                    changed = True
                else:
                    changed = False
                # Preserve authority read under this lock, never an earlier
                # catalog-cycle head that may have yielded or been replaced.
                protected_head = record.resolved_head_session
                entry = record.session_entry(observation["session_id"])
                if entry is None:
                    if marked_non_interactive or live_non_interactive:
                        if live_non_interactive:
                            session_liveness.mark_session_non_interactive_prompt(
                                observation["session_id"],
                            )
                        if changed:
                            tracking.save_record(record, yaml_path)
                        return result
                    observed_at = observation["started_at"] or _canonical_timestamp(
                        datetime.now()
                    )
                    entry = tracking.SessionEntry(
                        session_id=observation["session_id"],
                        started_at=observed_at,
                        pid=live_pid,
                        activations=[tracking.SessionActivation(
                            ordinal=1,
                            started_at=observed_at,
                            start_recorded_at=_canonical_timestamp(datetime.now()),
                            start_source="reconciled",
                        )],
                    )
                    self._insert_session(record.sessions, entry)
                    _tracking_api()._next_lifecycle_revision(
                        record, observation["session_id"])
                    result["registered"] = 1
                    changed = True
                else:
                    if live_pid is not None and (
                        entry.pid != live_pid or entry.ended_at is not None
                    ):
                        entry.pid = live_pid
                        activation_added = _tracking_api()._start_session_activation(
                            entry,
                            event_at=observation["started_at"] or _canonical_timestamp(
                                datetime.now()
                            ),
                            recorded_at=_canonical_timestamp(datetime.now()),
                            source="reconciled",
                        )
                        if activation_added:
                            _tracking_api()._next_lifecycle_revision(
                                record, observation["session_id"])
                        result["pids"] = 1
                        changed = True
                if (protected_head is not None
                        and record.resolved_head_session != protected_head):
                    _tracking_api().set_head_session(
                        record, protected_head, save=False,
                    )
                    result["heads"] = 1
                    changed = True
                if changed:
                    tracking.save_record(record, yaml_path)
        except Exception:
            return result
        return result

    def _scan_sessions(self) -> dict[str, int]:
        totals = {
            "scanned_sessions": 0,
            "matched_sessions": 0,
            "registered": 0,
            "pids": 0,
            "heads": 0,
            "cycle_complete": False,
        }
        session_dir = sessions._session_state_dir()
        if not session_dir.exists():
            return totals
        iterator = self._session_iter
        if iterator is None:
            try:
                iterator = os.scandir(session_dir)
            except OSError:
                return totals
            self._session_iter = iterator
        while totals["scanned_sessions"] < self.session_budget:
            try:
                entry = next(iterator)
            except StopIteration:
                try:
                    iterator.close()
                except Exception:
                    pass
                self._session_iter = None
                totals["cycle_complete"] = True
                break
            except OSError:
                try:
                    iterator.close()
                except Exception:
                    pass
                self._session_iter = None
                break
            totals["scanned_sessions"] += 1
            try:
                is_session = entry.is_dir()
            except Exception:
                continue
            if not is_session:
                continue
            observation = _session_observation(Path(entry.path))
            if observation is None:
                continue
            result = self._reconcile_session(observation)
            if result["sessions"]:
                totals["matched_sessions"] += 1
            for key in ("registered", "pids", "heads"):
                totals[key] += result[key]
        return totals

    def step(self) -> dict[str, int]:
        """Advance both cursors by one bounded batch and return repair counts."""
        prior = cfg.active_project()
        try:
            self._step_number += 1
            self._refresh_projects()
            result = self._scan_records()
            projection_result = self._scan_projections()
            session_result = self._scan_sessions()
            for key, value in {**projection_result, **session_result}.items():
                if key in result and isinstance(value, int):
                    result[key] += value
                else:
                    result[key] = value
            return result
        finally:
            cfg.set_active_project(prior)
