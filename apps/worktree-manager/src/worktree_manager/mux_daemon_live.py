"""Manager-owned managed-mux live-observation publishing.

Split out of :mod:`worktree_manager.mux_daemon` so the resident-daemon module
can grow a graceful-cutover control surface without crossing the module-size
guard. This file owns only the Status Monitor-facing ``mux-live-v1`` link and
the small registry helpers that immediately publish live/tombstone
observations after register/remove.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from work_coalescing_singleton import client as wcs_client

from . import mux_discovery
from .mux_mapping_registry import (
    LIVE_MAPPING_BACKSTOP_INTERVAL_S,
    MuxMappingRegistry,
    get_mapping,
    register_next_mapping,
    remove_mapping,
)

LIVE_KIND = "mux-live-v1"
LIVE_REQUEST_DEADLINE_S = 2.0
LIVE_BOOT_WAIT_S = 6.0
_SESSION_CREDENTIAL_ENV_KEYS = {"GH_TOKEN", "GITHUB_TOKEN", "AGENT_WORKTREES_AHP_AUTH_TOKEN"}


def read_lock_data(path: Path) -> dict[str, Any] | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _agent_worktrees_root() -> Path | None:
    from . import agent_plugin_runtime

    slot = agent_plugin_runtime.resolve_installed_plugin_slot(
        "agent-worktrees", allow_shared_application=True,
    )
    if slot is None:
        return None
    return slot.parent.parent


def status_monitor_lock_path() -> Path | None:
    root = _agent_worktrees_root()
    return None if root is None else root / "status-monitor.lock"


STATUS_MONITOR_LOCK_TTL_S = 60.0
STATUS_MONITOR_LOCK_MISS_TTL_S = 10.0


class StatusMonitorLockCache:
    """Resident-loop memo of :func:`status_monitor_lock_path`.

    Resolving the installed agent-worktrees slot evaluates installation
    policy, reads version markers and probes every candidate slot, so a
    once-per-second poll must not repeat it on every tick. The lock lives in
    the plugin root, which a version cutover does not move; a TTL bounds
    staleness for rarer root moves, and a vanished root directory forces an
    early re-resolve. A missing status-monitor lock file is an ordinary
    "monitor not running" state and deliberately does not invalidate.
    """

    def __init__(
        self,
        resolve: Callable[[], Path | None] = status_monitor_lock_path,
        *,
        ttl_s: float = STATUS_MONITOR_LOCK_TTL_S,
        miss_ttl_s: float = STATUS_MONITOR_LOCK_MISS_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._resolve = resolve
        self._ttl_s = ttl_s
        self._miss_ttl_s = miss_ttl_s
        self._clock = clock
        self._path: Path | None = None
        self._resolved_at: float | None = None

    def __call__(self) -> Path | None:
        now = self._clock()
        if self._resolved_at is not None:
            path = self._path
            ttl = self._miss_ttl_s if path is None else self._ttl_s
            if now - self._resolved_at < ttl and (path is None or path.parent.is_dir()):
                return path
        self._path = self._resolve()
        self._resolved_at = now
        return self._path


def status_monitor_generation(data: dict[str, Any] | None) -> str | None:
    if not isinstance(data, dict):
        return None
    generation = data.get("managed_mux_generation")
    return generation if isinstance(generation, str) and generation else None


def _status_monitor_endpoint_from_rendezvous(data: dict[str, Any] | None) -> tuple[str, int, str] | None:
    if not isinstance(data, dict):
        return None
    endpoint = data.get("managed_mux_endpoint")
    token = data.get("managed_mux_token")
    if not isinstance(endpoint, str) or not isinstance(token, str) or not token:
        return None
    host, _, port_s = endpoint.partition(":")
    if not host or not port_s:
        return None
    try:
        port = int(port_s)
    except ValueError:
        return None
    if not 0 < port < 65536:
        return None
    return host, port, token


def _scrub_session_credentials(env: dict[str, str]) -> dict[str, str]:
    return {
        key: value
        for key, value in env.items()
        if key.upper() not in _SESSION_CREDENTIAL_ENV_KEYS
    }


def ensure_status_monitor_running() -> bool:
    from . import engine_client
    from .manager_config import automatic_maintenance_enabled

    if not automatic_maintenance_enabled():
        return False
    try:
        base = engine_client.engine_base_command()
    except engine_client.EngineError:  # e.g. held past a footprint migration's fence
        return False
    if not base:
        return False
    env = _scrub_session_credentials(engine_client._engine_environment())
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "timeout": 30,
        "check": False,
        "env": env,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run([*base, "status-monitor-restart"], **kwargs)  # noqa: S603
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def live_push_key(payload: dict[str, Any]) -> str:
    project = payload.get("project")
    worktree_id = payload.get("worktree_id")
    revision = payload.get("mapping_revision")
    if not isinstance(project, str) or not project:
        raise ValueError("mux-live-v1 payload missing 'project'")
    if not isinstance(worktree_id, str) or not worktree_id:
        raise ValueError("mux-live-v1 payload missing 'worktree_id'")
    if isinstance(revision, bool) or not isinstance(revision, int):
        raise ValueError("mux-live-v1 payload missing 'mapping_revision'")
    return f"{len(project)}:{project}:{len(worktree_id)}:{worktree_id}:{revision}"


def mux_live_via_daemon(
    lock_data: dict[str, Any] | None,
    *,
    payload: dict[str, Any],
    fallback: Callable[[], dict[str, Any]],
    request_deadline_s: float = LIVE_REQUEST_DEADLINE_S,
) -> dict[str, Any]:
    endpoint = _status_monitor_endpoint_from_rendezvous(lock_data)
    if endpoint is None:
        return fallback()
    key = live_push_key(payload)
    host, port, token = endpoint
    client_id = wcs_client.new_client_id()
    try:
        return wcs_client.request(
            host,
            port,
            token,
            kind=LIVE_KIND,
            key=key,
            payload=payload,
            request_deadline_s=request_deadline_s,
            client_id=client_id,
        )
    except wcs_client.DaemonUnavailable:
        return fallback()
    finally:
        wcs_client.release(host, port, token, client_id, timeout=request_deadline_s)


def mux_live_with_boot(
    *,
    read_lock_data: Callable[[], dict[str, Any] | None],
    ensure_monitor: Callable[[], bool] | None,
    payload: dict[str, Any],
    fallback: Callable[[], dict[str, Any]],
    request_deadline_s: float = LIVE_REQUEST_DEADLINE_S,
    boot_wait_s: float = LIVE_BOOT_WAIT_S,
    poll_interval_s: float = 0.1,
) -> dict[str, Any]:
    started = time.time()

    def _dial() -> tuple[str, int, str] | None:
        return _status_monitor_endpoint_from_rendezvous(read_lock_data())

    endpoint = _dial()
    if endpoint is None and ensure_monitor is not None:
        ensure_monitor()
        while endpoint is None and time.time() - started < boot_wait_s:
            time.sleep(poll_interval_s)
            endpoint = _dial()
    if endpoint is None:
        return fallback()

    host, port, token = endpoint
    client_id = wcs_client.new_client_id()
    try:
        return wcs_client.request(
            host,
            port,
            token,
            kind=LIVE_KIND,
            key=live_push_key(payload),
            payload=payload,
            request_deadline_s=request_deadline_s,
            client_id=client_id,
        )
    except wcs_client.DaemonUnavailable:
        return fallback()
    finally:
        wcs_client.release(host, port, token, client_id, timeout=request_deadline_s)


def _mapping_to_observation(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "project": entry["project"],
        "worktree_id": entry["worktree_id"],
        "worktree_path": entry.get("worktree_path"),
        "mux_session": entry["mux_session"],
        "session_incarnation": entry.get("session_incarnation") or "",
        "panes": list(entry.get("panes") or []),
        "attached_clients": int(entry.get("attached_clients") or 0),
        "live": bool(entry.get("live", True)),
        "mapping_revision": int(entry["mapping_revision"]),
        "observed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def _monitor_unavailable() -> dict[str, Any]:
    return {"applied": False, "reason": "monitor-unavailable"}


def is_settled_publish_result(result: Any) -> bool:
    """Return True when a ``mux-live-v1`` publish needs no immediate retry.

    Applied deliveries and per-entry ``stale_revision`` rejections both come
    from a reachable monitor whose revision fence has already settled that
    ``(project, worktree_id, mapping_revision)`` observation. Transport or
    monitor outages (``monitor-unavailable``, ``closed``) and unclassified
    non-applied responses return False so the caller retries them.
    """
    if not isinstance(result, dict):
        return False
    if result.get("applied"):
        return True
    return result.get("applied") is False and result.get("reason") == "stale_revision"


def publish_live_observation(
    entry: dict[str, Any],
    *,
    ensure_monitor: bool = True,
    request_deadline_s: float = LIVE_REQUEST_DEADLINE_S,
    boot_wait_s: float = LIVE_BOOT_WAIT_S,
) -> dict[str, Any]:
    lock = status_monitor_lock_path()
    if lock is None:
        return _monitor_unavailable()
    return mux_live_with_boot(
        read_lock_data=lambda: read_lock_data(lock),
        ensure_monitor=ensure_status_monitor_running if ensure_monitor else None,
        payload=_mapping_to_observation(entry),
        fallback=_monitor_unavailable,
        request_deadline_s=request_deadline_s,
        boot_wait_s=boot_wait_s,
    )


def register_managed_mapping(
    payload: dict[str, Any],
    *,
    root: Path | None,
    ensure_daemon_running: Callable[[Path | None], bool],
) -> dict[str, Any]:
    ensure_daemon_running(root)
    result = register_next_mapping(payload, root=root)
    project = payload.get("project")
    worktree_id = payload.get("worktree_id")
    if result.get("applied") and isinstance(project, str) and isinstance(worktree_id, str):
        entry = get_mapping(project, worktree_id, root=root)
        if entry is not None:
            publish_live_observation(entry, ensure_monitor=True)
    return result


def remove_managed_mapping(
    project: str,
    worktree_id: str,
    *,
    mapping_revision: int | None = None,
    mux_session: str | None = None,
    session_incarnation: str | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    result = remove_mapping(
        project,
        worktree_id,
        mapping_revision=mapping_revision,
        mux_session=mux_session,
        session_incarnation=session_incarnation,
        root=root,
    )
    if result.get("applied"):
        entry = get_mapping(project, worktree_id, root=root)
        if entry is not None:
            publish_live_observation(entry, ensure_monitor=True)
    return result


_EntryIdentity = tuple[int, str, str, str]


def _entry_identity(entry: dict[str, Any]) -> _EntryIdentity:
    return (
        int(entry["mapping_revision"]),
        str(entry["mux_session"]),
        str(entry.get("session_incarnation") or ""),
        str(entry["mux_bin"]),
    )


def _same_published_identity(current: dict[str, Any], expected: dict[str, Any]) -> bool:
    return (
        current["mapping_revision"] == expected["mapping_revision"]
        and current["mux_session"] == expected["mux_session"]
        and current.get("session_incarnation") == expected.get("session_incarnation")
        and current.get("mux_bin") == expected.get("mux_bin")
    )


def _registry_file_signature(registry: MuxMappingRegistry) -> tuple[int, int, int, int] | None:
    path = getattr(registry, "_path", None)
    if not isinstance(path, Path):
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)


def _enumerate_by_mux_bin(
    live_entries: list[dict[str, Any]],
    enumerate_sessions: Callable[[str], dict[str, str | None] | None],
) -> dict[str, dict[str, str | None] | None]:
    enumerated: dict[str, dict[str, str | None] | None] = {}
    psmux_cache: tuple[dict[str, str | None] | None] | None = None
    for entry in live_entries:
        mux_bin = entry["mux_bin"]
        if mux_bin in enumerated:
            continue
        if (
            enumerate_sessions is mux_discovery.list_live_sessions
            and not mux_discovery.passive_cli_supported(mux_bin)
        ):
            if psmux_cache is None:
                psmux_cache = (enumerate_sessions(mux_bin),)
            enumerated[mux_bin] = psmux_cache[0]
        else:
            enumerated[mux_bin] = enumerate_sessions(mux_bin)
    return enumerated


class LiveMappingRepublisher:
    """Periodic live-mapping verification and tombstone retry state.

    Verification keeps its own per-identity cadence independent of monitor
    publication failures so a monitor outage does not trigger batch mux
    enumeration on every 1-second poll tick. Failed tombstone deliveries are
    retained and retried on subsequent passes even after no live mappings
    remain in ``mux-mapping.json``.
    """

    def __init__(
        self,
        *,
        verify_interval_s: float = LIVE_MAPPING_BACKSTOP_INTERVAL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._verify_interval_s = verify_interval_s
        self._clock = clock
        self._verified: dict[tuple[str, str], tuple[_EntryIdentity, float]] = {}
        self._pending_tombstones: dict[tuple[str, str], dict[str, Any]] = {}

    @property
    def has_pending_tombstones(self) -> bool:
        return bool(self._pending_tombstones)

    def has_pending_work(self, registry: MuxMappingRegistry) -> bool:
        return bool(self._pending_tombstones) or registry.has_any_live()

    def _retry_pending_tombstones(
        self,
        snapshot: dict[tuple[str, str], dict[str, Any]],
        *,
        ensure_monitor: bool,
        publish: Callable[..., dict[str, Any]],
    ) -> bool:
        all_delivered = True
        for key, tombstone in list(self._pending_tombstones.items()):
            current = snapshot.get(key)
            if (
                current is None
                or current.get("live")
                or not _same_published_identity(current, tombstone)
            ):
                self._pending_tombstones.pop(key, None)
                continue
            result = publish(current, ensure_monitor=ensure_monitor)
            if is_settled_publish_result(result):
                self._pending_tombstones.pop(key, None)
            else:
                all_delivered = False
        return all_delivered

    def republish(
        self,
        registry: MuxMappingRegistry,
        *,
        ensure_monitor: bool,
        publish: Callable[..., dict[str, Any]] | None = None,
        enumerate_sessions: Callable[[str], dict[str, str | None] | None] | None = None,
    ) -> bool:
        publish = publish if publish is not None else publish_live_observation
        enumerate_fn = (
            enumerate_sessions
            if enumerate_sessions is not None
            else mux_discovery.list_live_sessions
        )
        before_sig = _registry_file_signature(registry)
        snapshot = registry.snapshot()
        tombstone_delivery_failed = not self._retry_pending_tombstones(
            snapshot, ensure_monitor=ensure_monitor, publish=publish,
        )

        live_items = [
            (key, entry) for key, entry in snapshot.items() if entry.get("live")
        ]
        live_keys = {key for key, _ in live_items}
        for key in list(self._verified):
            if key not in live_keys:
                self._verified.pop(key, None)
        if not live_items:
            return not tombstone_delivery_failed

        now = self._clock()
        to_verify: list[tuple[tuple[str, str], dict[str, Any]]] = []
        still_live: list[tuple[tuple[str, str], dict[str, Any]]] = []
        for key, entry in live_items:
            cached = self._verified.get(key)
            if (
                cached is not None
                and cached[0] == _entry_identity(entry)
                and now - cached[1] < self._verify_interval_s
            ):
                still_live.append((key, entry))
            else:
                to_verify.append((key, entry))

        if to_verify:
            live_by_bin = _enumerate_by_mux_bin(
                [entry for _, entry in to_verify], enumerate_fn,
            )
            verified_at = self._clock()
            for key, entry in to_verify:
                observed = live_by_bin[entry["mux_bin"]]
                if observed is not None and mux_discovery.mapping_confirmed_absent(entry, observed):
                    self._verified.pop(key, None)
                    tombstone, published = mux_discovery.retire_missing_mapping_with_status(
                        registry, entry, publish=publish, ensure_monitor=ensure_monitor,
                    )
                    if tombstone is not None and not published:
                        self._pending_tombstones[key] = tombstone
                        tombstone_delivery_failed = True
                else:
                    self._verified[key] = (_entry_identity(entry), verified_at)
                    still_live.append((key, entry))

        after_sig = _registry_file_signature(registry)
        if still_live and (before_sig is None or after_sig != before_sig):
            latest = registry.snapshot()
            refreshed_live: list[tuple[tuple[str, str], dict[str, Any]]] = []
            for key, entry in still_live:
                current = latest.get(key)
                if (
                    current is not None
                    and current.get("live")
                    and _same_published_identity(current, entry)
                ):
                    refreshed_live.append((key, current))
                else:
                    self._verified.pop(key, None)
            still_live = refreshed_live
        for _, entry in still_live:
            result = publish(entry, ensure_monitor=ensure_monitor)
            if not is_settled_publish_result(result):
                return False
        return not tombstone_delivery_failed


def republish_live_mappings(
    registry: MuxMappingRegistry,
    *,
    ensure_monitor: bool,
    publish: Callable[..., dict[str, Any]] | None = None,
    enumerate_sessions: Callable[[str], dict[str, str | None] | None] | None = None,
) -> bool:
    return LiveMappingRepublisher().republish(
        registry,
        ensure_monitor=ensure_monitor,
        publish=publish,
        enumerate_sessions=enumerate_sessions,
    )
