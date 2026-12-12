"""Resident peer-subscription lifecycle controller for ``FleetMirrorRuntime``."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterable, Mapping
from typing import Any

from machine_transport import MachineEntry

from .fleet_mirror import (
    MAX_PEERS,
    FleetMirrorError,
    FleetMirrorStore,
)
from .fleet_peer_manager import (
    DEFAULT_CUTOVER_DELAY_S,
    DEFAULT_INITIAL_BACKOFF_S,
    DEFAULT_MAX_BACKOFF_S,
    PeerSubscriptionManager,
)
from .fleet_peer_transport import (
    FleetTransportAdapter,
    PeerSpec,
    SshFollowTransportAdapter,
    peers_from_machines,
)

_PEER_SPEC_FIELDS = frozenset({
    "origin_env_id",
    "project",
    "ssh_alias",
    "platform",
    "shell",
    "remote_command",
    "forward_port",
})


def parse_peer_spec_payload(raw: object) -> PeerSpec:
    """Strictly parse a JSON object into a validated :class:`PeerSpec`."""
    if not isinstance(raw, dict):
        raise FleetMirrorError("peer entry must be a JSON object")
    if set(raw) - _PEER_SPEC_FIELDS:
        raise FleetMirrorError("peer entry contains unexpected fields")
    origin_env_id = raw.get("origin_env_id")
    project = raw.get("project")
    ssh_alias = raw.get("ssh_alias")
    if not isinstance(origin_env_id, str) or not isinstance(project, str) or not isinstance(ssh_alias, str):
        raise FleetMirrorError("peer entry requires string origin_env_id, project, and ssh_alias")
    platform = raw.get("platform", "linux")
    if not isinstance(platform, str) or platform not in {"linux", "windows", "wsl", "darwin"}:
        raise FleetMirrorError("invalid peer platform")
    shell = raw.get("shell", "")
    if not isinstance(shell, str):
        raise FleetMirrorError("invalid peer shell")
    raw_cmd = raw.get("remote_command", [])
    if not isinstance(raw_cmd, list) or not all(
        isinstance(part, str) and part and "\x00" not in part for part in raw_cmd
    ):
        raise FleetMirrorError("peer remote_command must be a list of non-empty strings without NUL bytes")
    forward_port = raw.get("forward_port")
    if forward_port is not None and type(forward_port) is not int:
        raise FleetMirrorError("peer forward_port must be an integer or null")
    return PeerSpec(
        origin_env_id=origin_env_id,
        project=project,
        ssh_alias=ssh_alias,
        platform=platform,
        shell=shell,
        remote_command=tuple(raw_cmd),
        forward_port=forward_port,
    )


class FleetPeerController:
    """Opt-in lifecycle wrapper binding ``PeerSubscriptionManager`` to ``FleetMirrorRuntime``.

    Remains completely idle (spawns zero threads and zero SSH children) until
    peers are explicitly reconciled via :meth:`reconcile_peers` or
    :meth:`reconcile_from_machines`.
    """

    def __init__(
        self,
        store: FleetMirrorStore,
        *,
        adapter: FleetTransportAdapter | None = None,
        initial_backoff_s: float = DEFAULT_INITIAL_BACKOFF_S,
        max_backoff_s: float = DEFAULT_MAX_BACKOFF_S,
        cutover_delay_s: float = DEFAULT_CUTOVER_DELAY_S,
        join_timeout_s: float = 3.0,
    ) -> None:
        self._store = store
        self._adapter: FleetTransportAdapter = (
            adapter if adapter is not None else SshFollowTransportAdapter()
        )
        self._manager = PeerSubscriptionManager(
            store,
            self._adapter,
            initial_backoff_s=initial_backoff_s,
            max_backoff_s=max_backoff_s,
            cutover_delay_s=cutover_delay_s,
            join_timeout_s=join_timeout_s,
        )
        self._state_lock = threading.Lock()
        self._reconcile_lock = threading.Lock()
        self._active = False
        self._generation = 0
        self._desired: list[PeerSpec] = []

    def mark_active(self) -> tuple[int, list[PeerSpec]]:
        """Atomically transition controller state to active without waiting on reconciliation."""
        with self._state_lock:
            self._generation += 1
            self._active = True
            return self._generation, list(self._desired)

    def start_if_generation(self, generation: int, desired: list[PeerSpec]) -> None:
        """Start ``desired`` peers only if ``generation`` is still the active incarnation."""
        with self._reconcile_lock:
            with self._state_lock:
                if not self._active or self._generation != generation:
                    return
                current_desired = list(self._desired) if desired else []
            self._manager.start(current_desired)
            with self._state_lock:
                if not self._active or self._generation != generation:
                    self._manager.request_stop()

    def activate(self) -> None:
        """Mark active promptly and start any pre-registered peers off-lock."""
        generation, desired = self.mark_active()
        if desired:
            threading.Thread(
                target=self.start_if_generation,
                args=(generation, desired),
                name="fleet-peer-activate",
                daemon=True,
            ).start()
        else:
            # No pre-registered peers: mark manager ready without blocking on worker joins.
            with self._state_lock:
                still_current = self._active and self._generation == generation
            if still_current:
                self._manager.start([])

    def reconcile_peers(
        self,
        peers: Iterable[PeerSpec],
        *,
        prune_removed: bool = False,
    ) -> dict[str, Any]:
        """Reconcile the supervised peer set; converges onto the latest active generation."""
        peer_list = list(peers)
        if len(peer_list) > MAX_PEERS:
            raise FleetMirrorError("peer subscription count exceeds MAX_PEERS", code="capacity-exceeded")
        with self._reconcile_lock:
            with self._state_lock:
                self._desired = peer_list
            while True:
                with self._state_lock:
                    generation = self._generation
                    active = self._active
                    desired = list(self._desired)
                self._manager.reconcile_peers(desired, prune_removed=prune_removed)
                if active:
                    self._manager.start(desired)
                with self._state_lock:
                    if self._generation == generation:
                        break
                    if not self._active:
                        self._manager.request_stop()
                        break
                    # A newer active generation arrived (e.g. activate() or close()+activate())
                    # while this pass was running; loop to converge onto it.
            return self.status()

    def reconcile_from_machines(
        self,
        machines: Mapping[str, MachineEntry],
        *,
        local_machine: str,
        local_env: str,
        project: str,
        require_ready: bool = True,
        prune_removed: bool = False,
    ) -> dict[str, Any]:
        """Derive remote peers from ``load_machines_yaml`` output and reconcile subscriptions."""
        specs = peers_from_machines(
            machines,
            local_machine=local_machine,
            local_env=local_env,
            project=project,
            require_ready=require_ready,
        )
        return self.reconcile_peers(specs, prune_removed=prune_removed)

    def status(self) -> dict[str, Any]:
        """Return a JSON-safe snapshot of current peer subscription state."""
        with self._state_lock:
            active = self._active
        peers = self._manager.status()
        return {
            "active": active,
            "peer_count": len(peers),
            "peers": peers,
        }

    def request_stop(self) -> None:
        """Signal all peer subscribers to stop without blocking on reconciliation or SQLite."""
        with self._state_lock:
            self._generation += 1
            self._active = False
        self._manager.request_stop()

    def wait_stopped(self, *, timeout: float = 5.0) -> bool:
        """Wait for any in-flight startup/reconciliation, then join stopped peer workers."""
        deadline = time.monotonic() + max(0.05, float(timeout))
        acquired = self._reconcile_lock.acquire(timeout=max(0.0, deadline - time.monotonic()))
        if not acquired:
            return False
        try:
            self._manager.request_stop()
            remaining = max(0.05, deadline - time.monotonic())
            return self._manager.wait_stopped(timeout=remaining)
        finally:
            self._reconcile_lock.release()

    def stop(self, *, timeout: float = 5.0) -> None:
        """Stop all active peer subscribers cleanly on monitor shutdown or demotion."""
        self.request_stop()
        self.wait_stopped(timeout=timeout)
