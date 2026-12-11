"""Tests for FleetTransportAdapter, SSH peer transport, and PeerSubscriptionManager."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from machine_transport import MachineEntry, SSHEnvironment

from agent_worktrees.fleet_mirror import FleetMirrorError, FleetMirrorStore
from agent_worktrees.fleet_mirror_transport import FleetMirrorRuntime
from agent_worktrees.fleet_peer_manager import PeerSubscriptionManager
from agent_worktrees.fleet_peer_transport import (
    PeerSpec,
    PeerTransportError,
    SshFollowTransportAdapter,
    build_ssh_follow_argv,
    build_ssh_port_forward_argv,
    peers_from_machines,
)
from agent_worktrees.worktrees_feed import publication_frames


def _sample_row(wid: str, *, machine: str = "peer-box", summary: str = "idle") -> dict[str, Any]:
    return {
        "id": wid,
        "branch": f"worktree/{wid}",
        "path": f"/srv/worktrees/demo/{wid}",
        "repo": "demo",
        "machine": machine,
        "platform": "linux",
        "machine_identity_version": 1,
        "environment": "linux",
        "execution_machine": machine,
        "status": "active",
        "title": f"Worktree {wid}",
        "codename": wid,
        "follow_up": False,
        "summary": summary,
    }


def _wait_until(predicate: Callable[[], bool], *, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    assert predicate()


class _ScriptedAdapter:
    """Deterministic multi-attempt transport adapter for testing reconnects and cutovers."""

    def __init__(
        self,
        attempts: list[Callable[[PeerSpec, str | None, int | None, threading.Event], Iterator[dict[str, Any]]]],
    ) -> None:
        self._attempts = attempts
        self._lock = threading.Lock()
        self.calls: list[tuple[str, str | None, int | None]] = []

    def open_stream(
        self,
        peer: PeerSpec,
        *,
        after_generation: str | None,
        after_revision: int | None,
        stop_event: threading.Event,
    ) -> Iterator[dict[str, Any]]:
        with self._lock:
            idx = len(self.calls)
            self.calls.append((peer.origin_env_id, after_generation, after_revision))
        if idx >= len(self._attempts):
            stop_event.wait(timeout=2.0)
            return iter(())
        return self._attempts[idx](peer, after_generation, after_revision, stop_event)


def test_peers_from_machines_excludes_local_and_non_copilot() -> None:
    machines = {
        "workstation": MachineEntry(
            key="workstation",
            display_name="Workstation",
            copilot=True,
            ssh_ready=True,
            ssh_environments=[
                SSHEnvironment(name="windows", alias="workstation"),
                SSHEnvironment(name="wsl", alias="workstation-wsl"),
            ],
        ),
        "compute": MachineEntry(
            key="compute",
            display_name="Compute",
            copilot=True,
            ssh_ready=True,
            ssh_environments=[SSHEnvironment(name="linux", alias="compute")],
        ),
        "appliance": MachineEntry(
            key="appliance",
            display_name="Appliance",
            copilot=False,
            ssh_ready=True,
            ssh_environments=[SSHEnvironment(name="linux", alias="appliance")],
        ),
        "roaming": MachineEntry(
            key="roaming",
            display_name="Roaming",
            copilot=True,
            ssh_ready=False,
            ssh_environments=[SSHEnvironment(name="windows", alias="roaming")],
        ),
    }
    peers = peers_from_machines(
        machines,
        local_machine="workstation",
        local_env="windows",
        project="demo",
    )
    assert [(p.origin_env_id, p.ssh_alias, p.platform) for p in peers] == [
        ("compute:linux", "compute", "linux"),
        ("workstation:wsl", "workstation-wsl", "linux"),
    ]


def test_ssh_argv_builders_and_validation() -> None:
    peer = PeerSpec(origin_env_id="peer-a:linux", project="demo", ssh_alias="peer-a")
    follow_argv = build_ssh_follow_argv(peer)
    assert follow_argv[:3] == ["ssh", "-o", "BatchMode=yes"]
    assert "ServerAliveInterval=15" in follow_argv
    assert "--" in follow_argv
    assert follow_argv[-2] == "peer-a"
    assert "--follow" in follow_argv[-1] and "--current" in follow_argv[-1]

    fwd_argv = build_ssh_port_forward_argv(peer, local_port=41001, remote_port=41002)
    assert "-N" in fwd_argv
    assert "ExitOnForwardFailure=yes" in fwd_argv
    assert "127.0.0.1:41001:127.0.0.1:41002" in fwd_argv

    with pytest.raises(FleetMirrorError):
        PeerSpec(origin_env_id="peer-a:linux", project="demo", ssh_alias="-oProxyCommand=bad")
    with pytest.raises(FleetMirrorError):
        build_ssh_port_forward_argv(peer, local_port=0, remote_port=41002)


def test_peer_manager_live_push_disconnect_retention_and_cutover_reconnect(tmp_path: Path) -> None:
    runtime = FleetMirrorRuntime(tmp_path / "worktrees-fleet-mirror.sqlite3")
    runtime.activate(generation="local-gen")
    peer = PeerSpec(origin_env_id="peer-a:linux", project="demo", ssh_alias="peer-a")

    pub1 = {
        "contract_version": 1,
        "projection": {"schema_version": 1, "generation": "g1", "revision": 1, "observed_at": 100.0},
        "worktrees": [_sample_row("wt-1", summary="initial")],
    }
    pub2 = {
        "contract_version": 1,
        "projection": {"schema_version": 1, "generation": "g1", "revision": 2, "observed_at": 105.0},
        "worktrees": [_sample_row("wt-1", summary="updated"), _sample_row("wt-2", summary="added")],
    }
    pub3 = {
        "contract_version": 1,
        "projection": {"schema_version": 1, "generation": "g2", "revision": 1, "observed_at": 120.0},
        "worktrees": [_sample_row("wt-2", summary="after-cutover")],
    }

    allow_drop = threading.Event()
    saw_disconnected = threading.Event()

    def attempt1(
        _peer: PeerSpec, _gen: str | None, _rev: int | None, stop_event: threading.Event
    ) -> Iterator[dict[str, Any]]:
        yield from publication_frames(pub1, previous=None)
        yield {"type": "heartbeat"}
        yield from publication_frames(pub2, previous=pub1)
        allow_drop.wait(timeout=3.0)
        if not stop_event.is_set():
            raise PeerTransportError("ssh connection reset")

    def attempt2(
        _peer: PeerSpec, _gen: str | None, _rev: int | None, _stop_event: threading.Event
    ) -> Iterator[dict[str, Any]]:
        saw_disconnected.wait(timeout=3.0)
        yield {"type": "going-away", "reason": "superseded", "generation": "g1", "cursor": 2}

    def attempt3(
        _peer: PeerSpec, _gen: str | None, _rev: int | None, stop_event: threading.Event
    ) -> Iterator[dict[str, Any]]:
        yield from publication_frames(pub3, previous=None)
        stop_event.wait(timeout=3.0)

    adapter = _ScriptedAdapter([attempt1, attempt2, attempt3])
    manager = PeerSubscriptionManager(
        runtime.store,
        adapter,
        initial_backoff_s=0.02,
        max_backoff_s=0.05,
        cutover_delay_s=0.01,
    )
    manager.start([peer])
    try:
        # Wait for snapshot + delta to commit live.
        _wait_until(
            lambda: (
                (cur := runtime.store.cursor("peer-a:linux", "demo")) is not None
                and cur["origin_revision"] == 2
                and cur["conn_state"] == "live"
            )
        )
        assert [w["wt"]["id"] for w in runtime.store.read_fleet()["worktrees"]] == ["wt-1", "wt-2"]

        # Trigger disconnect; verify last-good rows stay intact while conn_state transitions to disconnected.
        allow_drop.set()
        _wait_until(
            lambda: (
                (cur := runtime.store.cursor("peer-a:linux", "demo")) is not None
                and cur["conn_state"] == "disconnected"
            )
        )
        assert [w["wt"]["id"] for w in runtime.store.read_fleet()["worktrees"]] == ["wt-1", "wt-2"]

        # Release attempt2 (going-away cutover) -> attempt3 (g2 snapshot) restores live state.
        saw_disconnected.set()
        _wait_until(
            lambda: (
                (cur := runtime.store.cursor("peer-a:linux", "demo")) is not None
                and cur["origin_generation"] == "g2"
                and cur["conn_state"] == "live"
            )
        )
        fleet = runtime.store.read_fleet()
        assert [(w["wt"]["id"], w["wt"]["summary"]) for w in fleet["worktrees"]] == [
            ("wt-2", "after-cutover")
        ]
        # Verify persisted cursor was passed to reconnect attempts.
        assert adapter.calls[0] == ("peer-a:linux", None, None)
        assert adapter.calls[1] == ("peer-a:linux", "g1", 2)
    finally:
        manager.stop()


def test_peer_manager_resync_and_reconcile_peers(tmp_path: Path) -> None:
    store = FleetMirrorStore(tmp_path / "mirror.sqlite3")
    peer = PeerSpec(origin_env_id="peer-r:linux", project="demo", ssh_alias="peer-r")
    pub1 = {
        "contract_version": 1,
        "projection": {"schema_version": 1, "generation": "g1", "revision": 1, "observed_at": 100.0},
        "worktrees": [_sample_row("wt-1")],
    }
    pub_gap = {
        "contract_version": 1,
        "projection": {"schema_version": 1, "generation": "g1", "revision": 5, "observed_at": 110.0},
        "worktrees": [_sample_row("wt-1"), _sample_row("wt-5")],
    }
    # Build a delta whose base_cursor is 4 (missing revisions 2..4 -> triggers MirrorResyncRequired).
    bad_delta = list(
        publication_frames(
            pub_gap,
            previous={
                "contract_version": 1,
                "projection": {"schema_version": 1, "generation": "g1", "revision": 4, "observed_at": 108.0},
                "worktrees": [_sample_row("wt-1")],
            },
        )
    )

    def attempt1(
        _peer: PeerSpec, _gen: str | None, _rev: int | None, _stop: threading.Event
    ) -> Iterator[dict[str, Any]]:
        yield from publication_frames(pub1, previous=None)
        yield from bad_delta

    def attempt2(
        _peer: PeerSpec, _gen: str | None, _rev: int | None, stop_event: threading.Event
    ) -> Iterator[dict[str, Any]]:
        yield from publication_frames(pub_gap, previous=None)
        stop_event.wait(timeout=3.0)

    adapter = _ScriptedAdapter([attempt1, attempt2])
    manager = PeerSubscriptionManager(store, adapter, initial_backoff_s=0.02, cutover_delay_s=0.01)
    manager.start([peer])
    try:
        _wait_until(
            lambda: (
                (cur := store.cursor("peer-r:linux", "demo")) is not None
                and cur["origin_revision"] == 5
                and cur["conn_state"] == "live"
            )
        )
        statuses = manager.status()
        assert len(statuses) == 1
        assert statuses[0]["resyncs"] == 1
        assert statuses[0]["transactions_applied"] == 2

        # Reconcile to empty peer set with prune_removed=True cleans up the removed peer.
        manager.reconcile_peers([], prune_removed=True)
        assert manager.status() == []
        assert store.cursor("peer-r:linux", "demo") is None
    finally:
        manager.stop()


def test_ssh_follow_adapter_streams_json_lines_and_terminates_cleanly() -> None:
    pub = {
        "contract_version": 1,
        "projection": {"schema_version": 1, "generation": "g-sub", "revision": 1, "observed_at": 50.0},
        "worktrees": [_sample_row("wt-sub")],
    }
    encoded_lines = [json.dumps(f, separators=(",", ":")) for f in publication_frames(pub, previous=None)]
    script = (
        "import sys, time\n"
        f"for line in {encoded_lines!r}:\n"
        "    print(line, flush=True)\n"
        "time.sleep(10)\n"
    )

    spawned_argv: list[list[str]] = []

    def fake_popen(argv: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        spawned_argv.append(argv)
        return subprocess.Popen([sys.executable, "-c", script], **kwargs)

    adapter = SshFollowTransportAdapter(popen=fake_popen)
    peer = PeerSpec(origin_env_id="peer-sub:linux", project="demo", ssh_alias="peer-sub")
    stop = threading.Event()
    frames: list[dict[str, Any]] = []
    for frame in adapter.open_stream(peer, after_generation=None, after_revision=None, stop_event=stop):
        frames.append(frame)
        if frame.get("type") == "done":
            stop.set()
            break

    assert len(spawned_argv) == 1
    assert spawned_argv[0][0] == "ssh"
    assert frames[0]["type"] == "begin"
    assert frames[-1]["type"] == "done"
