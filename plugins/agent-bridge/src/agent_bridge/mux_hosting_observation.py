"""Validate local mux hosting liveness without mutating registrations or spawning replacements."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable
import os
from pathlib import PurePath
import time
from typing import Any, Literal

import psutil

from .live_delivery_state import NativeProcess, local_copilot_process

MuxServerPaneState = Literal["live", "dead_pane", "dead", "unknown"]
MuxAncestorState = Literal["live", "orphaned", "unknown"]
MuxHostingState = Literal["live", "orphaned", "dead", "unknown"]

_MUX_HOST_IMAGES = frozenset({"psmux.exe", "pmux.exe", "tmux.exe", "psmux", "tmux"})
_MAX_HOST_ANCESTORS = 12
_PROCESS_START_TOLERANCE = 2.0
_MUX_OBSERVE_BUDGET = 1.0
_ANCESTOR_PROBE_BUDGET = 0.25
_CACHE_TTL_SECONDS = 10.0
_UNAVAILABLE_BACKOFF_SECONDS = 15.0
_MAX_CACHE_ENTRIES = 1024


def mux_session_name_for_worktree(worktree_id: str) -> str:
    """Canonical mux session name matching ``agent_worktrees.sessions.mux_session_name``."""
    return "wt-" + (worktree_id or "base").replace(".", "_")


def _same_machine(value: object, local_host: str | None) -> bool:
    return (
        isinstance(value, str)
        and isinstance(local_host, str)
        and bool(value)
        and bool(local_host)
        and value.casefold() == local_host.casefold()
    )


def local_mux_ancestor_state(
    copilot_pid: int, copilot_started: float,
) -> MuxAncestorState:
    """Check whether a verified local Copilot process still sits under a live mux server."""
    try:
        current = psutil.Process(copilot_pid)
        if not current.is_running() or current.status() == psutil.STATUS_ZOMBIE:
            return "unknown"
        if abs(current.create_time() - copilot_started) > _PROCESS_START_TOLERANCE:
            return "unknown"
    except (OSError, psutil.Error):
        return "unknown"

    visited = {current.pid}
    for _ in range(_MAX_HOST_ANCESTORS):
        try:
            child_created = current.create_time()
            ppid = current.ppid()
        except (OSError, psutil.Error):
            return "unknown"
        if not isinstance(ppid, int) or ppid <= 0 or ppid in visited:
            return "orphaned"
        try:
            parent = psutil.Process(ppid)
            if not parent.is_running() or parent.status() == psutil.STATUS_ZOMBIE:
                return "orphaned"
            parent_created = parent.create_time()
        except psutil.NoSuchProcess:
            return "orphaned"
        except (OSError, psutil.Error):
            return "unknown"
        if parent_created > child_created:
            return "orphaned"
        try:
            image = PurePath(parent.exe()).name.casefold()
        except (OSError, psutil.Error):
            return "unknown"
        if image in _MUX_HOST_IMAGES:
            return "live"
        visited.add(parent.pid)
        current = parent
    return "unknown"


def observe_psmux_hosting(
    session_names: list[str], *, timeout: float = _MUX_OBSERVE_BUDGET,
) -> dict[str, MuxServerPaneState]:
    """Validate local Windows PSMux servers and non-dead panes via direct wire observation."""
    names = list(dict.fromkeys(name for name in session_names if isinstance(name, str) and name))
    if not names:
        return {}
    try:
        from agent_remote_driver.mux_observation import observe_psmux_many
        from agent_remote_driver.mux_observation_types import ObservationUnavailable

        observations = observe_psmux_many(names, timeout=min(timeout, _MUX_OBSERVE_BUDGET))
    except (OSError, ValueError, ImportError):
        return {name: "unknown" for name in names}
    except Exception as exc:
        if type(exc).__name__ == "ObservationUnavailable":
            return {name: "unknown" for name in names}
        return {name: "unknown" for name in names}

    result: dict[str, MuxServerPaneState] = {}
    for name in names:
        obs = observations.get(name)
        if obs is None:
            result[name] = "unknown"
        elif obs.status == "present":
            has_live_pane = any(not pane.dead for pane in obs.panes)
            result[name] = "live" if has_live_pane else "dead_pane"
        elif obs.status == "absent":
            result[name] = "dead"
        else:
            result[name] = "unknown"
    _ = ObservationUnavailable  # keep import bound for explicit error type clarity
    return result


def classify_mux_hosting(
    mux_session: str,
    server_pane: MuxServerPaneState,
    ancestor: MuxAncestorState | None,
    *,
    is_live_registration: bool,
) -> dict[str, Any]:
    """Combine live server/pane verification and hosting-process ancestry fail-closed."""
    if server_pane == "dead":
        return {
            "state": "orphaned" if is_live_registration else "dead",
            "reason": "mux_server_dead",
            "mux_session": mux_session,
        }
    if server_pane == "dead_pane":
        return {
            "state": "orphaned" if is_live_registration else "dead",
            "reason": "mux_pane_dead",
            "mux_session": mux_session,
        }
    if ancestor == "orphaned":
        return {
            "state": "orphaned",
            "reason": "mux_host_process_missing",
            "mux_session": mux_session,
        }
    if server_pane == "live":
        if ancestor == "unknown" or (is_live_registration and ancestor is None):
            return {
                "state": "unknown",
                "reason": "mux_host_process_unverified",
                "mux_session": mux_session,
            }
        return {
            "state": "live",
            "reason": None,
            "mux_session": mux_session,
        }
    return {
        "state": "unknown",
        "reason": "mux_verification_unavailable",
        "mux_session": mux_session,
    }


def _expected_local_mux_name(
    target: dict[str, Any],
    *,
    local_host: str | None,
    worktree_mux_names: dict[str, str],
) -> str | None:
    kind = target.get("kind")
    if kind == "worktree":
        worktree = target.get("worktree")
        if not isinstance(worktree, dict):
            return None
        if not _same_machine(worktree.get("machine"), local_host):
            return None
        wid = worktree.get("id")
        if worktree.get("mux_session") is True and isinstance(wid, str) and wid:
            return mux_session_name_for_worktree(wid)
        return None
    if kind == "live":
        reg = target.get("registration")
        if not isinstance(reg, dict):
            return None
        if not _same_machine(reg.get("machine"), local_host):
            return None
        venue = reg.get("venue")
        if isinstance(venue, dict):
            venue_kind = venue.get("kind")
            if venue_kind not in (None, "", "local"):
                return None
            explicit = venue.get("mux_session_name")
            if isinstance(explicit, str) and explicit:
                return explicit
        wid = reg.get("worktree_id")
        if isinstance(wid, str) and wid:
            if wid in worktree_mux_names:
                return worktree_mux_names[wid]
            if reg.get("cli_mode") is True:
                return mux_session_name_for_worktree(wid)
    return None


class LocalMuxHostingObserver:
    """Bounded read-only local mux hosting validator for Bridge inventory."""

    def __init__(
        self,
        *,
        mux_probe: Callable[[list[str]], dict[str, MuxServerPaneState]] | None = None,
        ancestor_probe: Callable[[int, float], MuxAncestorState] | None = None,
        copilot_probe: Callable[[int, float], NativeProcess | None] | None = None,
        enabled: bool | None = None,
        cache_ttl: float = _CACHE_TTL_SECONDS,
        unavailable_backoff: float = _UNAVAILABLE_BACKOFF_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._mux_probe = mux_probe or observe_psmux_hosting
        self._ancestor_probe = ancestor_probe or local_mux_ancestor_state
        self._copilot_probe = copilot_probe or local_copilot_process
        self._enabled = (os.name == "nt") if enabled is None else enabled
        self._cache_ttl = max(0.0, cache_ttl)
        self._unavailable_backoff = max(0.0, unavailable_backoff)
        self._clock = clock or time.monotonic
        self._mux_cache: OrderedDict[str, tuple[MuxServerPaneState, float]] = OrderedDict()
        self._ancestor_cache: OrderedDict[
            tuple[str, int, float], tuple[MuxAncestorState, float]
        ] = OrderedDict()
        self._inflight_mux: dict[str, asyncio.Future[MuxServerPaneState]] = {}
        self._inflight_ancestor: dict[
            tuple[str, int, float], asyncio.Future[MuxAncestorState]
        ] = {}

    def _get_cached_mux(self, name: str, now: float) -> MuxServerPaneState | None:
        entry = self._mux_cache.get(name)
        if entry is None:
            return None
        state, expires_at = entry
        if now < expires_at:
            self._mux_cache.move_to_end(name)
            return state
        del self._mux_cache[name]
        return None

    def _put_cached_mux(self, name: str, state: MuxServerPaneState, now: float) -> None:
        ttl = self._unavailable_backoff if state == "unknown" else self._cache_ttl
        if ttl <= 0:
            self._mux_cache.pop(name, None)
            return
        self._mux_cache[name] = (state, now + ttl)
        self._mux_cache.move_to_end(name)
        while len(self._mux_cache) > _MAX_CACHE_ENTRIES:
            self._mux_cache.popitem(last=False)

    def _get_cached_ancestor(
        self, key: tuple[str, int, float], now: float,
    ) -> MuxAncestorState | None:
        entry = self._ancestor_cache.get(key)
        if entry is None:
            return None
        state, expires_at = entry
        if now < expires_at:
            self._ancestor_cache.move_to_end(key)
            return state
        del self._ancestor_cache[key]
        return None

    def _put_cached_ancestor(
        self, key: tuple[str, int, float], state: MuxAncestorState, now: float,
    ) -> None:
        ttl = self._unavailable_backoff if state == "unknown" else self._cache_ttl
        if ttl <= 0:
            self._ancestor_cache.pop(key, None)
            return
        self._ancestor_cache[key] = (state, now + ttl)
        self._ancestor_cache.move_to_end(key)
        while len(self._ancestor_cache) > _MAX_CACHE_ENTRIES:
            self._ancestor_cache.popitem(last=False)

    async def observe(
        self,
        targets: list[dict[str, Any]],
        *,
        local_host: str | None,
        raw_registrations: dict[str, dict[str, Any]] | None = None,
        native_processes: dict[str, NativeProcess] | None = None,
    ) -> None:
        if not self._enabled or not local_host:
            return
        worktree_mux_names: dict[str, str] = {}
        for target in targets:
            if target.get("kind") != "worktree":
                continue
            worktree = target.get("worktree")
            if (
                isinstance(worktree, dict)
                and _same_machine(worktree.get("machine"), local_host)
                and worktree.get("mux_session") is True
                and isinstance(worktree.get("id"), str)
                and worktree["id"]
            ):
                worktree_mux_names[worktree["id"]] = mux_session_name_for_worktree(worktree["id"])

        matched: list[tuple[dict[str, Any], str]] = []
        for target in targets:
            mux_name = _expected_local_mux_name(
                target, local_host=local_host, worktree_mux_names=worktree_mux_names,
            )
            if mux_name is not None:
                matched.append((target, mux_name))
        if not matched:
            return

        loop = asyncio.get_running_loop()
        now = self._clock()
        names = list(dict.fromkeys(mux_name for _, mux_name in matched))
        raw_map = raw_registrations or {}
        proc_map = native_processes or {}

        mux_states: dict[str, MuxServerPaneState] = {}
        wait_mux: dict[str, asyncio.Future[MuxServerPaneState]] = {}
        probe_mux: list[str] = []
        for name in names:
            cached = self._get_cached_mux(name, now)
            if cached is not None:
                mux_states[name] = cached
                continue
            existing = self._inflight_mux.get(name)
            if existing is not None and not existing.done() and existing.get_loop() is loop:
                wait_mux[name] = existing
                continue
            probe_mux.append(name)

        # Build exact per-registration identity keys so a restarted/reincarnated
        # process invalidates cached ancestry immediately.
        ancestor_states: dict[str, MuxAncestorState] = {}
        wait_ancestor: dict[str, asyncio.Future[MuxAncestorState]] = {}
        probe_ancestors: list[
            tuple[str, tuple[str, int, float], NativeProcess | None, tuple[int, float] | None]
        ] = []
        seen_sids: set[str] = set()
        for target, _mux_name in matched:
            if target.get("kind") != "live":
                continue
            reg = target.get("registration")
            if not isinstance(reg, dict):
                continue
            sid = reg.get("session_id")
            if not isinstance(sid, str) or not sid or sid in seen_sids:
                continue
            seen_sids.add(sid)
            native = proc_map.get(sid)
            raw_key: tuple[int, float] | None = None
            if native is not None:
                cache_key = (sid, native.pid, native.started)
            else:
                raw = raw_map.get(sid, reg)
                pid = raw.get("pid")
                started = raw.get("process_started_at")
                if type(pid) is int and pid > 0 and isinstance(started, (int, float)):
                    raw_key = (pid, float(started))
                    cache_key = (sid, pid, float(started))
                else:
                    ancestor_states[sid] = "unknown"
                    continue
            cached_anc = self._get_cached_ancestor(cache_key, now)
            if cached_anc is not None:
                ancestor_states[sid] = cached_anc
                continue
            existing_anc = self._inflight_ancestor.get(cache_key)
            if (
                existing_anc is not None
                and not existing_anc.done()
                and existing_anc.get_loop() is loop
            ):
                wait_ancestor[sid] = existing_anc
                continue
            probe_ancestors.append((sid, cache_key, native, raw_key))

        if probe_mux or probe_ancestors:
            owned_mux: dict[str, asyncio.Future[MuxServerPaneState]] = {}
            owned_anc: dict[tuple[str, int, float], asyncio.Future[MuxAncestorState]] = {}
            for name in probe_mux:
                fut: asyncio.Future[MuxServerPaneState] = loop.create_future()
                self._inflight_mux[name] = fut
                owned_mux[name] = fut
            for _sid, cache_key, _native, _raw_key in probe_ancestors:
                if cache_key not in owned_anc:
                    afut: asyncio.Future[MuxAncestorState] = loop.create_future()
                    self._inflight_ancestor[cache_key] = afut
                    owned_anc[cache_key] = afut

            def _probe_batch() -> tuple[
                dict[str, MuxServerPaneState], dict[tuple[str, int, float], MuxAncestorState],
            ]:
                batch_mux = self._mux_probe(probe_mux) if probe_mux else {}
                batch_anc: dict[tuple[str, int, float], MuxAncestorState] = {}
                deadline = time.monotonic() + _ANCESTOR_PROBE_BUDGET
                checked_native: dict[tuple[int, float], NativeProcess | None] = {}
                checked_ancestor: dict[tuple[int, float], MuxAncestorState] = {}
                for _sid, cache_key, native, raw_key in probe_ancestors:
                    if cache_key in batch_anc:
                        continue
                    resolved = native
                    if resolved is None and raw_key is not None:
                        if raw_key not in checked_native:
                            if time.monotonic() >= deadline:
                                batch_anc[cache_key] = "unknown"
                                continue
                            checked_native[raw_key] = self._copilot_probe(*raw_key)
                        resolved = checked_native[raw_key]
                    if resolved is None:
                        batch_anc[cache_key] = "unknown"
                        continue
                    anc_key = (resolved.pid, resolved.started)
                    if anc_key not in checked_ancestor:
                        if time.monotonic() >= deadline:
                            batch_anc[cache_key] = "unknown"
                            continue
                        checked_ancestor[anc_key] = self._ancestor_probe(*anc_key)
                    batch_anc[cache_key] = checked_ancestor[anc_key]
                return batch_mux, batch_anc

            try:
                batch_mux, batch_anc = await asyncio.to_thread(_probe_batch)
                done_at = self._clock()
                for name, fut in owned_mux.items():
                    state: MuxServerPaneState = batch_mux.get(name, "unknown")
                    self._put_cached_mux(name, state, done_at)
                    mux_states[name] = state
                    if not fut.done():
                        fut.set_result(state)
                for sid, cache_key, _native, _raw_key in probe_ancestors:
                    astate: MuxAncestorState = batch_anc.get(cache_key, "unknown")
                    self._put_cached_ancestor(cache_key, astate, done_at)
                    ancestor_states[sid] = astate
                for cache_key, afut in owned_anc.items():
                    if not afut.done():
                        afut.set_result(batch_anc.get(cache_key, "unknown"))
            except BaseException:
                for name, fut in owned_mux.items():
                    if not fut.done():
                        fut.set_result("unknown")
                for cache_key, afut in owned_anc.items():
                    if not afut.done():
                        afut.set_result("unknown")
                raise
            finally:
                for name, fut in owned_mux.items():
                    if self._inflight_mux.get(name) is fut:
                        del self._inflight_mux[name]
                for cache_key, afut in owned_anc.items():
                    if self._inflight_ancestor.get(cache_key) is afut:
                        del self._inflight_ancestor[cache_key]

        for name, fut in wait_mux.items():
            try:
                mux_states[name] = await asyncio.shield(fut)
            except Exception:
                mux_states[name] = "unknown"
        for sid, afut in wait_ancestor.items():
            try:
                ancestor_states[sid] = await asyncio.shield(afut)
            except Exception:
                ancestor_states[sid] = "unknown"

        for target, mux_name in matched:
            is_live_reg = target.get("kind") == "live"
            ancestor: MuxAncestorState | None = None
            if is_live_reg:
                reg = target.get("registration")
                sid = reg.get("session_id") if isinstance(reg, dict) else None
                if isinstance(sid, str):
                    ancestor = ancestor_states.get(sid, "unknown")
            target["mux_hosting"] = classify_mux_hosting(
                mux_name,
                mux_states.get(mux_name, "unknown"),
                ancestor,
                is_live_registration=is_live_reg,
            )
