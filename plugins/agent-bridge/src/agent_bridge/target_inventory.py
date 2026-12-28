"""Union existing registration and workspace owners without a target registry."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
from typing import Any

CAPABILITY = "target_inventory"
_ARCHIVE_READ_BUDGET = 30.0
_ARCHIVE_READ_CONCURRENCY = 4
_ARCHIVE_WORKTREE_STATES = frozenset({"archived", "finalized"})
_WORKTREE_STATES = _ARCHIVE_WORKTREE_STATES | {
    "active", "complete", "completed", "pushed", "finalizing", "orphaned",
}


def _owner_document(raw: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if (
        not isinstance(payload, dict)
        or type(payload.get("version", 1)) is not int
        or payload.get("version", 1) != 1
        or payload.get("error") or payload.get("errors") or payload.get("incomplete")
        or ("complete" in payload and payload["complete"] is not True)
        or ("ok" in payload and payload["ok"] is not True)
    ):
        return None
    return payload


_LOCAL_TRANSPORT = ("local", None, None)
_UNRESOLVED: Any = object()


def _archive_transport(
    owner: str, config: Any, resolver: Any, *, local_only: bool,
) -> tuple[str, str | None, str | None] | None:
    """Resolve one owner's read-only transport once, not once per record."""
    from .routes import worktrees

    if not config.project:
        return None
    if not config.host:
        return _LOCAL_TRANSPORT
    try:
        target = resolver.resolve(owner)
        is_local = worktrees._is_local_target(
            target.host, resolver, target.execution_space_key,
        )
    except (KeyError, ValueError, RuntimeError):
        return None
    if is_local:
        return _LOCAL_TRANSPORT
    if local_only:
        return None
    return "ssh", target.host or config.host, target.ssh_shell


async def _read_archive_owner(
    owner: str, config: Any, resolver: Any, args: list[str], *,
    local_only: bool, timeout: float, transport: Any = _UNRESOLVED,
) -> tuple[str | None, str | None]:
    from .routes import worktree_inventory

    if transport is _UNRESOLVED:
        transport = _archive_transport(owner, config, resolver, local_only=local_only)
    if transport is None:
        return None, "unavailable"
    kind, host, shell = transport
    if kind == "local":
        raw, error = await worktree_inventory.read(config.project, args, timeout=timeout)
        return raw, (
            None if raw is not None
            else "timeout" if error == "worktree_owner_timeout"
            else "unavailable"
        )

    from .local_cache_refresh import _run_bounded_result
    from .worktree_owner_operation import owner_ssh_command

    remote = owner_ssh_command(config.project, args, shell)
    result = await _run_bounded_result(
        ["ssh", "-o", "ConnectTimeout=10", "-o", "BatchMode=yes", "-T", host, remote],
        timeout=timeout, retire_group=True,
    )
    if result.status == "completed" and result.returncode == 0:
        return result.stdout, None
    return None, "timeout" if result.status == "timeout" else "unavailable"


async def _archived_history_targets(
    resolver: Any, *, local_only: bool, project: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from worktree_identity import WorktreeMachineIdentityError, execution_machine_from_fields

    from .bridge_observations import ArchiveEvidence, local_machine
    from .routes.worktree_refresh import DiscoveryReadError, inventory_window, worktree_sources

    owners = [
        (name, config)
        for name, config in worktree_sources(resolver).items()
        if config.project and config.worktree_discovery
        and (project is None or config.project == project)
        and (
            not local_only
            or not config.host
            or resolver._is_local_loopback_agent(config)
        )
    ]
    if not owners:
        return [], {"availability": "unavailable", "reason": "no_worktree_sources"}

    loop = asyncio.get_running_loop()
    deadline = loop.time() + _ARCHIVE_READ_BUDGET
    slots = asyncio.Semaphore(_ARCHIVE_READ_CONCURRENCY)
    local_project_slots: dict[str, asyncio.Lock] = {}
    failures: set[str] = set()
    roster_deadlines: list[float] = []

    async def read_with_permit(
        owner: str, config: Any, args: list[str], transport: Any,
    ) -> str | None:
        async with slots:
            remaining = deadline - loop.time()
            if remaining <= 0:
                failures.add("timeout")
                return None
            try:
                raw, error = await asyncio.wait_for(
                    _read_archive_owner(
                        owner, config, resolver, args,
                        local_only=local_only, timeout=remaining, transport=transport,
                    ),
                    timeout=remaining,
                )
            except asyncio.TimeoutError:
                failures.add("timeout")
                return None
            if raw is None:
                failures.add(error or "unavailable")
            return raw

    async def read(owner: str, config: Any, args: list[str], transport: Any) -> str | None:
        if os.name == "nt" and transport == _LOCAL_TRANSPORT:
            # Queue within this inventory request, before taking its fleet permit.
            slot = local_project_slots.setdefault(config.project, asyncio.Lock())
            async with slot:
                return await read_with_permit(owner, config, args, transport)
        return await read_with_permit(owner, config, args, transport)

    async def read_owner(owner: str, config: Any) -> list[dict[str, Any]]:
        transport = _archive_transport(owner, config, resolver, local_only=local_only)
        read_started = time.monotonic()
        raw = await read(
            owner, config, ["list", "--json", "--passive", "--all"], transport,
        )
        if raw is None:
            return []
        payload = _owner_document(raw)
        if payload is None:
            failures.add("incomplete")
            return []
        records = payload.get("worktrees")
        if not isinstance(records, list):
            failures.add("incomplete")
            return []
        projection = payload.get("projection")
        roster_current = (
            payload.get("ok") is True
            and isinstance(projection, dict)
            and projection.get("quality") == "current"
            and payload.get("availability") is None
        )
        valid_until = None
        try:
            _observed, valid_until = inventory_window(raw, read_started=read_started)
        except DiscoveryReadError:
            roster_current = False
        if valid_until is not None:
            roster_deadlines.append(valid_until)
        if not roster_current:
            failures.add("incomplete")
        pending = iter(enumerate(records))
        batches: list[tuple[int, list[dict[str, Any]]]] = []

        async def read_records() -> None:
            for index, record in pending:
                if loop.time() >= deadline:
                    failures.add("timeout")
                    return
                if (
                    not isinstance(record, dict)
                    or not isinstance(record.get("id"), str)
                    or not record["id"].strip()
                    or not isinstance(record.get("status"), str)
                    or record["status"] not in _WORKTREE_STATES
                ):
                    failures.add("incomplete")
                    continue
                if record["status"] not in _ARCHIVE_WORKTREE_STATES:
                    continue
                worktree_id = record["id"]
                record_raw = await read(
                    owner, config, ["record", "--worktree-id", worktree_id, "--json"], transport,
                )
                if record_raw is None:
                    continue
                document = _owner_document(record_raw)
                exact = document.get("worktree") if document is not None else None
                if (
                    not isinstance(exact, dict)
                    or exact.get("id") != worktree_id
                    or not isinstance(exact.get("status"), str)
                    or exact["status"] not in _ARCHIVE_WORKTREE_STATES
                    or exact.get("sessions_indexed") is not True
                    or not isinstance(exact.get("session_ids"), list)
                ):
                    failures.add("incomplete")
                    continue
                ids = exact["session_ids"]
                identified = list(dict.fromkeys(
                    native for native in ids if isinstance(native, str) and native.strip()
                ))
                count = exact.get("session_count")
                complete = (
                    type(count) is int and count == len(ids)
                    and len(identified) == len(ids)
                )
                if not complete:
                    failures.add("incomplete")
                if not identified:
                    continue
                path = exact.get("path")
                path = path if isinstance(path, str) and path else None
                identity_valid = True
                try:
                    record_machine = execution_machine_from_fields(exact)
                    if not record_machine:
                        record_machine = execution_machine_from_fields(record)
                except WorktreeMachineIdentityError:
                    identity_valid = False
                    record_machine = None
                    complete = False
                    failures.add("incomplete")
                loopback = bool(
                    config.host
                    and getattr(resolver, "_is_local_loopback_agent", lambda _config: False)(config)
                )
                machine = (
                    record_machine if isinstance(record_machine, str) and record_machine
                    else None if not identity_valid
                    else local_machine(resolver) if loopback or not config.host
                    else config.host
                )
                observation = ArchiveEvidence({
                    "completeness": "complete" if complete and roster_current else "incomplete",
                    "freshness": "fresh" if roster_current else "stale",
                }, valid_until)
                metadata = {
                    "id": worktree_id,
                    "path": path,
                    "machine": machine,
                    "kind": record.get("kind"),
                    "archive_record": True,
                    "last_session_id": exact.get("last_session_id"),
                    "session_count": len(identified),
                    "session_lock_live": record.get("session_lock_live"),
                    "session_bound_live": record.get("session_bound_live"),
                    "live_session_ids": record.get("live_session_ids"),
                }
                batch = []
                for native in identified:
                    batch.append({
                        "kind": "managed",
                        "handle": native,
                        "sources": ["worktree_history"],
                        "worktree_observation": observation,
                        "archive_worktree": metadata,
                        "session": {
                            "session_id": None,
                            "acp_session_id": None,
                            "durable_session_id": native,
                            "worktree_id": worktree_id,
                            "project": config.project,
                            "machine": machine,
                            "target_dir": path,
                            "status": "retained",
                            "session_live": None,
                            "read_only": True,
                        },
                    })
                batches.append((index, batch))

        await asyncio.gather(*(
            read_records() for _ in range(min(len(records), _ARCHIVE_READ_CONCURRENCY))
        ))
        return [target for _, batch in sorted(batches, key=lambda item: item[0]) for target in batch]

    owner_results = await asyncio.gather(*(read_owner(name, config) for name, config in owners))
    reason = (
        "owner_read_timeout" if "timeout" in failures
        else "owner_read_incomplete" if failures
        else None
    )
    return [target for batch in owner_results for target in batch], ArchiveEvidence({
        "availability": "available" if reason is None else "unavailable",
        "reason": reason,
    }, min(roster_deadlines) if roster_deadlines else None)


def _expiring_discovery(request: Any, discovery: dict[str, Any]) -> dict[str, Any]:
    """Carry each fresh owner observation's original deadline across archive reads."""
    from .bridge_observations import ArchiveEvidence
    from .routes import worktrees

    refresh = worktrees.cache_for_app(request.app)._refresh
    owners = discovery.get("sources")
    if not isinstance(owners, dict):
        return discovery
    expiring: dict[str, Any] = {}
    deadlines = []
    for name, observation in owners.items():
        if isinstance(observation, dict) and observation.get("freshness") == "fresh":
            deadline = refresh.source_deadline(name, observation.get("generation"))
            deadlines.append(deadline)
            observation = ArchiveEvidence(observation, deadline)
        expiring[name] = observation
    value = {**discovery, "sources": expiring}
    if not deadlines or discovery.get("freshness") != "fresh":
        return value
    return ArchiveEvidence(value, min(deadlines))


def host_observation_key(registration: object) -> tuple[int, str, str] | None:
    if not isinstance(registration, dict):
        return None
    pid = registration.get("host_pid")
    birth = registration.get("host_process_start_time")
    cwd = registration.get("cwd")
    if (
        registration.get("boundary") != "local" or type(pid) is not int or pid <= 0
        or not isinstance(birth, str) or not birth or not isinstance(cwd, str) or not cwd
    ):
        return None
    try:
        return pid, birth, os.path.normcase(os.path.realpath(cwd))
    except (OSError, ValueError):
        return None


def same_host_observation(first: object, second: object) -> bool:
    if not isinstance(first, dict) or not isinstance(second, dict):
        return False
    first_key, second_key = host_observation_key(first), host_observation_key(second)
    if first_key is not None and second_key is not None:
        return first_key == second_key
    instance, pid, birth = (
        first.get("instance_id"), first.get("host_pid"), first.get("host_process_start_time"),
    )
    return bool(
        first.get("boundary") == second.get("boundary") == "local"
        and isinstance(instance, str) and instance and instance == second.get("instance_id")
        and type(pid) is int and pid > 0 and type(second.get("host_pid")) is int
        and pid == second.get("host_pid")
        and isinstance(birth, str) and birth and birth == second.get("host_process_start_time")
    )


async def inventory(
    request: Any, *, refresh: bool = False, local_only: bool = False,
    include_archived: bool = False, archive_project: str | None = None,
    source_freshness: bool = False, transport_free: bool = False, turn_observations: bool = False,
    activity_focus: str | None = None,
) -> dict[str, Any]:
    """Return addressable targets and honest, independent source observations."""
    from .bridge_observations import local_machine
    from .inventory_freshness import Snapshot
    from .live_delivery_state import OBSERVATION_TTL
    from .routes import worktrees
    from .routes.live_sessions import _to_info
    from .registry_inbox_counts import registry_inbox_depths
    from .routes.sessions import _session_info

    manager = request.app.state.session_manager
    resolver = request.app.state.resolver
    started = time.monotonic()
    targets: list[dict[str, Any]] = []
    sources: dict[str, Any] = {}
    snapshots = {
        "managed": 30.0,
        "session_host": 30.0,
        "extension": OBSERVATION_TTL,
    }
    captures: dict[str, Snapshot] = {}

    def start(name: str) -> None:
        if source_freshness:
            captures[name] = Snapshot(snapshots[name])

    def finish(name: str) -> None:
        if name in captures:
            captures[name].finish(sources[name])

    managed: dict[str, dict[str, Any]] = {}
    start("managed")
    for session in manager.list_sessions():
        info = _session_info(session, manager).model_dump(mode="json")
        if info["status"] in {"stopped", "ended", "failed"}:
            continue
        observed = getattr(getattr(session, "client", None), "is_running", None)
        info["session_live"] = observed if type(observed) is bool else None
        item = {
            "kind": "managed", "handle": info["session_id"],
            "sources": ["managed"], "session": info,
        }
        managed[info["session_id"]] = item
        targets.append(item)
    sources["managed"] = {"availability": "available"}
    finish("managed")

    from .session_host.registered_inventory import observe_registered_hosts

    standalone, host_evidence, host_timing = await observe_registered_hosts(request.app.state)
    sources["standalone_session_host"] = host_evidence
    if source_freshness:
        captures["standalone_session_host"] = host_timing
    start("session_host")
    observed_scopes: dict[tuple[int, str], set[str]] = {}
    for item in standalone:
        key = host_observation_key(item["registration"])
        if key is not None:
            observed_scopes.setdefault(key[:2], set()).add(key[2])
    index = getattr(manager, "_host_index", None)
    if index is None:
        sources["session_host"] = {"availability": "unavailable", "reason": "inventory_unavailable"}
    else:
        try:
            hosts = index.locked_inventory()
            sources["session_host"] = {
                "availability": "available" if hosts.storage_complete else "unavailable",
                "reason": None if hosts.storage_complete else "inventory_missing",
            }
            for record in hosts.records:
                if not manager._rec_host_alive(record):
                    continue
                represented = managed.get(record.session_id)
                cwd = record.extra.get("cwd")
                birth = record.extra.get("host_process_start")
                scopes = observed_scopes.get((record.host_pid, birth), set()) if record.boundary == "local" else set()
                if not cwd:
                    if len(scopes) == 1:
                        cwd = next(iter(scopes))
                    elif not scopes and represented is not None:
                        cwd = represented["session"]["target_dir"]
                registration = {
                    "session_id": record.session_id, "cwd": cwd,
                    "host_pid": record.host_pid, "host_process_start_time": birth,
                    "boundary": record.boundary,
                    "liveness": "observed" if record.boundary == "local" else "unverified",
                }
                target_scope = represented["session"]["target_dir"] if represented is not None else None
                same_scope = bool(
                    isinstance(cwd, str) and isinstance(target_scope, str)
                    and os.path.normcase(os.path.realpath(cwd)) == os.path.normcase(os.path.realpath(target_scope))
                )
                if represented is not None and same_scope:
                    represented["sources"].append("session_host")
                    represented["registration"] = registration
                    continue
                item = {
                    "kind": "session_host", "handle": record.session_id,
                    "sources": ["session_host"],
                    "registration": registration,
                }
                targets.append(item)
        except (OSError, ValueError, RuntimeError) as exc:
            sources["session_host"] = {"availability": "unavailable", "reason": type(exc).__name__}
    finish("session_host")

    start("extension")
    raw_registrations: dict[str, dict[str, Any]] = {}
    observed_process_map: dict[str, Any] = {}
    try:
        registrations = manager.db.list_live_sessions(include_dead=False)
        depths = registry_inbox_depths(manager.db, registrations)
        raw_registrations = {row["session_id"]: row for row in registrations}
        delivery_state = getattr(request.app.state, "live_delivery_state", None)
        if delivery_state is not None:
            if hasattr(delivery_state, "observe_native_process_map"):
                observed_process_map = await delivery_state.observe_native_process_map(
                    registrations, local_machine(resolver),
                )
                observed_processes = set(observed_process_map.keys())
            else:
                observed_processes = await delivery_state.observe_native_processes(
                    registrations, local_machine(resolver),
                )
        else:
            observed_processes = set()
        for row in registrations:
            targets.append({
                "kind": "live", "handle": row["session_id"], "sources": ["extension"],
                "registration": _to_info(row, depths.get(row["session_id"])).model_dump(mode="json"),
                **({"native_process_observed": True} if row["session_id"] in observed_processes else {}),
            })
        sources["extension"] = {"availability": "available"}
    except sqlite3.Error as exc:
        sources["extension"] = {"availability": "unavailable", "reason": type(exc).__name__}
    finish("extension")

    for item in standalone:
        registration = item["registration"]
        represented = next((
            target for target in targets
            if same_host_observation(registration, target.get("registration"))
        ), None)
        if represented is not None:
            represented["sources"].extend(item["sources"])
            represented["registration"] = registration
        else:
            targets.append(item)

    # This is the ordinary app-owned discovery cache, with its existing freshness
    # and incomplete-source evidence; listing never hydrates or launches targets.
    if local_only:
        from .bridge_observations import local_worktrees
        workspaces = await local_worktrees(
            request, report_sample=source_freshness, transport_free=transport_free,
        )
    else:
        workspaces = await worktrees.list_worktrees(request, render=False, refresh=refresh)
    sampled_at = workspaces.get("sampled_at", time.monotonic())
    from .routes.worktree_refresh import worktree_sources
    configured_sources = worktree_sources(resolver)
    discovery = workspaces["discovery"]
    if isinstance(discovery, dict) and isinstance(discovery.get("sources"), dict):
        annotated = {
            name: (
                {**obs, "project": configured_sources[name].project}
                if isinstance(obs, dict) and "project" not in obs
                and name in configured_sources
                and isinstance(configured_sources[name].project, str)
                and configured_sources[name].project
                else obs
            )
            for name, obs in discovery["sources"].items()
        }
        discovery = {**discovery, "sources": annotated}
    sources["worktrees"] = discovery
    if include_archived:
        sources["worktrees"] = _expiring_discovery(request, sources["worktrees"])
    for owner, entries in workspaces["groups"].items():
        config = configured_sources.get(owner)
        for entry in entries:
            targets.append({
                "kind": "worktree", "handle": entry["id"], "sources": ["worktrees"],
                "owner": owner if owner in resolver.agents else None,
                "project": config.project if config is not None else None,
                "worktree": entry,
                "observation": sources["worktrees"].get("sources", {}).get(owner, sources["worktrees"]),
            })
    mux_observer = getattr(request.app.state, "mux_hosting_observer", None)
    if mux_observer is not None:
        await mux_observer.observe(
            targets,
            local_host=local_machine(resolver),
            raw_registrations=raw_registrations,
            native_processes=observed_process_map,
        )
    if turn_observations:
        from .bridge_runtime_activity import annotate_inventory_activity

        await annotate_inventory_activity(
            request.app.state, targets, raw_registrations, activity_focus=activity_focus,
        )
    if include_archived:
        history, sources["archived_history"] = await _archived_history_targets(
            resolver, local_only=local_only, project=archive_project,
        )
        targets.extend(history)
    for name, capture in captures.items():
        sources[name] = capture.report(
            sources[name], sampled_at=sampled_at,
            in_flight=not capture.finished,
        )
    return {
        "version": 1, "targets": targets, "sources": sources,
        **({"freshness_sample_offset_s": sampled_at - started} if local_only and source_freshness else {}),
    }
