"""Read-only query and target-resolution mixin for FederationHubStore."""

from __future__ import annotations

import time
from dataclasses import replace
from threading import Lock
from typing import Any

from .events import EventLog
from .federation_bridge_projection import project_hub_bridges_report
from .federation_store_models import (
    AmbiguousTargetError,
    SpokeRecord,
    StreamKey,
    _annotate,
    _split_qualified_agent,
)


class _FederationHubQueriesMixin:
    """Thread-safe read queries and target resolution over hub spoke state."""

    _lock: Lock
    _spokes: dict[str, SpokeRecord]
    _session_logs: dict[StreamKey, EventLog]
    _live_logs: dict[StreamKey, EventLog]
    _session_owner: dict[str, str]
    _live_owner: dict[str, str]
    _worktree_owner: dict[str, str]
    _agent_owners: dict[str, list[str]]
    hub_id: str
    hub_epoch: str
    fleet_event_log: EventLog

    def list_spokes(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                spoke.to_summary()
                for spoke in sorted(self._spokes.values(), key=lambda s: s.spoke_id)
            ]

    def summary_counts(self) -> dict[str, int]:
        with self._lock:
            connected = sum(1 for s in self._spokes.values() if s.status == "connected")
            stale = sum(1 for s in self._spokes.values() if s.status == "stale")
            disconnected = sum(1 for s in self._spokes.values() if s.status == "disconnected")
            return {
                "connected_spokes": connected,
                "stale_spokes": stale,
                "disconnected_spokes": disconnected,
                "total_spokes": len(self._spokes),
            }

    def list_agents(self, *, project: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            rows: list[dict[str, Any]] = []
            for spoke in sorted(self._spokes.values(), key=lambda s: s.spoke_id):
                for name in sorted(spoke.agents):
                    item = spoke.agents[name]
                    if project is not None and item.get("project") not in (None, "", project):
                        continue
                    rows.append(_annotate(item, spoke))
            return rows

    def _resolve_agent_target_locked(
        self, agent_name: str, *, spoke_id: str | None = None
    ) -> tuple[str | None, str]:
        if spoke_id is not None:
            return self._resolve_agent_spoke_locked(agent_name, spoke_id=spoke_id), agent_name
        # Prefer exact matches first so namespaced agent names containing ':'
        # (e.g. 'ssh:host-a') resolve directly before falling back to '<spoke>:<agent>'.
        if agent_name in self._agent_owners:
            return self._resolve_agent_spoke_locked(agent_name, spoke_id=None), agent_name
        parsed_spoke, bare_name = _split_qualified_agent(agent_name, None)
        if parsed_spoke is not None:
            return self._resolve_agent_spoke_locked(bare_name, spoke_id=parsed_spoke), bare_name
        return None, agent_name

    def get_agent(self, agent_name: str, *, spoke_id: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            resolved_spoke, resolved_name = self._resolve_agent_target_locked(
                agent_name, spoke_id=spoke_id
            )
            if resolved_spoke is None:
                return None
            spoke = self._spokes.get(resolved_spoke)
            if spoke is None or resolved_name not in spoke.agents:
                return None
            return _annotate(spoke.agents[resolved_name], spoke)

    def _resolve_agent_spoke_locked(
        self, agent_name: str, *, spoke_id: str | None = None
    ) -> str | None:
        if spoke_id is not None:
            spoke = self._spokes.get(spoke_id)
            if spoke is not None and agent_name in spoke.agents:
                return spoke_id
            return None
        owners = self._agent_owners.get(agent_name, [])
        if not owners:
            return None
        if len(owners) == 1:
            return owners[0]
        # Prefer connected spokes when resolving; raise if multiple spokes share the top tier.
        top_status = self._spokes[owners[0]].status
        top_owners = [sid for sid in owners if self._spokes[sid].status == top_status]
        if len(top_owners) == 1:
            return top_owners[0]
        raise AmbiguousTargetError(agent_name, top_owners)

    def list_worktrees(self, *, agent: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            rows: list[dict[str, Any]] = []
            for spoke in sorted(self._spokes.values(), key=lambda s: s.spoke_id):
                for wt_id in sorted(spoke.worktrees):
                    item = spoke.worktrees[wt_id]
                    if (
                        agent is not None
                        and item.get("agent_name") != agent
                        and item.get("agent") != agent
                    ):
                        continue
                    rows.append(_annotate(item, spoke))
            return rows

    def list_sessions(
        self, *, status: str | None = None, worktree_id: str | None = None
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows: list[dict[str, Any]] = []
            for spoke in sorted(self._spokes.values(), key=lambda s: s.spoke_id):
                for sid in sorted(spoke.sessions):
                    item = spoke.sessions[sid]
                    if status is not None and str(item.get("status", "")).lower() != status.lower():
                        continue
                    if worktree_id is not None and item.get("worktree_id") != worktree_id:
                        continue
                    rows.append(_annotate(item, spoke))
            return rows

    def get_session(
        self, session_id: str, *, spoke_id: str | None = None
    ) -> dict[str, Any] | None:
        with self._lock:
            target_spoke = spoke_id or self._session_owner.get(session_id)
            if target_spoke is None:
                return None
            spoke = self._spokes.get(target_spoke)
            if spoke is None:
                return None
            if session_id in spoke.sessions:
                return _annotate(spoke.sessions[session_id], spoke)
            for row in spoke.sessions.values():
                if row.get("acp_session_id") == session_id:
                    return _annotate(row, spoke)
            return None

    def list_live_sessions(
        self, *, worktree_id: str | None = None, include_dead: bool = False
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows: list[dict[str, Any]] = []
            for spoke in sorted(self._spokes.values(), key=lambda s: s.spoke_id):
                for sid in sorted(spoke.live_sessions):
                    item = spoke.live_sessions[sid]
                    item_status = str(item.get("status") or "live").lower()
                    if not include_dead and item_status in {"expired", "taken-over", "ended"}:
                        continue
                    if worktree_id is not None and item.get("worktree_id") != worktree_id:
                        continue
                    rows.append(_annotate(item, spoke))
            return rows

    def get_live_session(
        self, session_id: str, *, spoke_id: str | None = None
    ) -> dict[str, Any] | None:
        with self._lock:
            target_spoke = spoke_id or self._live_owner.get(session_id)
            if target_spoke is None:
                return None
            spoke = self._spokes.get(target_spoke)
            if spoke is None or session_id not in spoke.live_sessions:
                return None
            return _annotate(spoke.live_sessions[session_id], spoke)

    def resolve_live_session(self, handle: str) -> dict[str, Any] | None:
        """Resolve an exact live session_id or worktree_id across all spokes."""
        exact = self.get_live_session(handle)
        if exact is not None:
            return exact
        matches = self.list_live_sessions(worktree_id=handle, include_dead=False)
        if not matches:
            return None
        return max(matches, key=lambda r: float(r.get("updated_at") or 0.0))

    def get_session_event_log(
        self, session_id: str, *, spoke_id: str | None = None
    ) -> EventLog | None:
        with self._lock:
            target_spoke = spoke_id if spoke_id is not None else self._session_owner.get(session_id)
            if target_spoke is not None:
                log = self._session_logs.get((target_spoke, session_id))
                if log is not None:
                    return log
                # Resolve acp_session_id alias to its canonical session_id on the owning spoke.
                spoke = self._spokes.get(target_spoke)
                if spoke is not None:
                    for canonical_id, row in spoke.sessions.items():
                        if row.get("acp_session_id") == session_id:
                            return self._session_logs.get((target_spoke, canonical_id))
                return None
            # Only search retired logs when no active owner is known.
            for (_s_id, sid), log in reversed(self._session_logs.items()):
                if sid == session_id:
                    return log
            return None

    def get_live_event_log(
        self, session_id: str, *, spoke_id: str | None = None
    ) -> EventLog | None:
        with self._lock:
            target_spoke = spoke_id if spoke_id is not None else self._live_owner.get(session_id)
            if target_spoke is not None:
                return self._live_logs.get((target_spoke, session_id))
            for (_s_id, sid), log in reversed(self._live_logs.items()):
                if sid == session_id:
                    return log
            return None

    def is_represented_live_session(
        self, session_id: str, *, spoke_id: str | None = None
    ) -> bool:
        with self._lock:
            if spoke_id is not None:
                spoke = self._spokes.get(spoke_id)
                if spoke is not None and session_id in spoke.live_sessions:
                    return True
                return (spoke_id, session_id) in self._live_logs
            if session_id in self._live_owner:
                return True
            return any(sid == session_id for _s_id, sid in self._live_logs)

    def resolve_spoke_for_session(self, session_id: str) -> str | None:
        with self._lock:
            owner = self._session_owner.get(session_id)
            if owner is not None:
                return owner
            for s_id, sid in reversed(self._session_logs):
                if sid == session_id:
                    return s_id
            return None

    def resolve_spoke_for_live_session(self, handle: str) -> str | None:
        """Resolve owning spoke consistently with resolve_live_session()."""
        resolved = self.resolve_live_session(handle)
        if resolved is not None:
            owner = resolved.get("spoke_id")
            if isinstance(owner, str) and owner:
                return owner
        with self._lock:
            for s_id, sid in reversed(self._live_logs):
                if sid == handle:
                    return s_id
        return None

    def resolve_spoke_for_worktree(self, worktree_id: str) -> str | None:
        with self._lock:
            owner = self._worktree_owner.get(worktree_id)
            if owner is not None:
                return owner
        resolved_live = self.resolve_live_session(worktree_id)
        if resolved_live is not None:
            owner = resolved_live.get("spoke_id")
            if isinstance(owner, str) and owner:
                return owner
        with self._lock:
            for spoke in self._spokes.values():
                for row in spoke.sessions.values():
                    if row.get("worktree_id") == worktree_id:
                        return spoke.spoke_id
            return None

    def resolve_spoke_for_agent(
        self, agent_name: str, *, spoke_id: str | None = None
    ) -> str | None:
        with self._lock:
            resolved_spoke, _ = self._resolve_agent_target_locked(agent_name, spoke_id=spoke_id)
            return resolved_spoke

    def is_spoke_connected(self, spoke_id: str) -> bool:
        with self._lock:
            spoke = self._spokes.get(spoke_id)
            return spoke is not None and spoke.status == "connected"

    def has_active_epoch(self, spoke_id: str, epoch: str) -> bool:
        with self._lock:
            spoke = self._spokes.get(spoke_id)
            return spoke is not None and spoke.epoch == epoch and spoke.status != "disconnected"

    def project_bridges_fleet(
        self,
        *,
        project: str | None = None,
        machine: str | None = None,
        namespace: str | None = None,
        status: str | None = None,
        live: bool = False,
        active: bool = False,
        excluded_hosts: tuple[str, ...] | list[str] = (),
        exclude_spoke_id: str | None = None,
        expected_hosts: tuple[str, ...] | list[str] = (),
        only_hosts: tuple[str, ...] | list[str] | None = None,
        report_coverage: bool = True,
        now_mono: float | None = None,
        now_wall: float | None = None,
    ) -> dict[str, Any]:
        """Atomically capture pushed spoke bridge inventory and its matching SSE cursor."""
        with self._lock:
            mono = time.monotonic() if now_mono is None else now_mono
            wall = time.time() if now_wall is None else now_wall
            cursor = self.fleet_event_log.latest_id
            hub_id = self.hub_id
            hub_epoch = self.hub_epoch
            spokes = [
                replace(
                    spoke,
                    bridge_inventory=replace(spoke.bridge_inventory),
                )
                for spoke in self._spokes.values()
            ]
        return project_hub_bridges_report(
            spokes,
            hub_id=hub_id,
            hub_epoch=hub_epoch,
            cursor=cursor,
            now_mono=mono,
            now_wall=wall,
            project=project,
            machine=machine,
            namespace=namespace,
            status=status,
            live=live,
            active=active,
            excluded_hosts=excluded_hosts,
            exclude_spoke_id=exclude_spoke_id,
            expected_hosts=expected_hosts,
            only_hosts=only_hosts,
            report_coverage=report_coverage,
        )


__all__ = ["_FederationHubQueriesMixin"]
