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

from agent_worktrees.fleet_mirror import MAX_ROWS_PER_PEER, FleetMirrorError, FleetMirrorStore
from agent_worktrees.fleet_mirror_transport import FleetMirrorRuntime
from agent_worktrees.fleet_peer_manager import PeerSubscriptionManager
from agent_worktrees.fleet_peer_transport import (
    PeerSpec,
    PeerTransportError,
    SshFollowTransportAdapter,
    build_remote_follow_command,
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
        self.call_times: list[float] = []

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
            self.call_times.append(time.monotonic())
        if idx >= len(self._attempts):
            stop_event.wait(timeout=2.0)
            return iter(())
        return self._attempts[idx](peer, after_generation, after_revision, stop_event)


def test_peers_from_machines_excludes_local_and_preserves_shell() -> None:
    machines = {
        "workstation": MachineEntry(
            key="workstation",
            display_name="Workstation",
            copilot=True,
            ssh_ready=True,
            ssh_environments=[
                SSHEnvironment(name="windows", alias="workstation", shell="pwsh"),
                SSHEnvironment(name="wsl", alias="workstation-wsl", shell="zsh"),
            ],
        ),
        "compute": MachineEntry(
            key="compute",
            display_name="Compute",
            copilot=True,
            ssh_ready=True,
            ssh_environments=[SSHEnvironment(name="linux", alias="compute", shell="bash")],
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
    assert [(p.origin_env_id, p.ssh_alias, p.platform, p.shell) for p in peers] == [
        ("compute:linux", "compute", "linux", "bash"),
        ("workstation:wsl", "workstation-wsl", "linux", "zsh"),
    ]


def test_ssh_argv_builders_wrap_posix_shell_omit_cache_only_and_validate() -> None:
    posix_peer = PeerSpec(origin_env_id="peer-a:linux", project="demo", ssh_alias="peer-a", platform="linux", shell="zsh")
    follow_argv = build_ssh_follow_argv(posix_peer)
    assert follow_argv[:3] == ["ssh", "-o", "BatchMode=yes"]
    assert "ServerAliveInterval=15" in follow_argv
    assert "--" in follow_argv
    assert follow_argv[-2] == "peer-a"
    assert follow_argv[-1].startswith("zsh -lc ")
    assert "--follow" in follow_argv[-1] and "--current" in follow_argv[-1]
    assert "--cache-only" not in follow_argv[-1]

    # Windows peers must never be wrapped in a POSIX login shell.
    win_peer = PeerSpec(
        origin_env_id="peer-w:windows", project="demo", ssh_alias="peer-w", platform="windows", shell="pwsh"
    )
    win_cmd = build_remote_follow_command(win_peer)
    assert not win_cmd.startswith("bash ") and not win_cmd.startswith("zsh ")
    assert "--cache-only" not in win_cmd

    fwd_argv = build_ssh_port_forward_argv(posix_peer, local_port=41001, remote_port=41002)
    assert "-N" in fwd_argv
    assert "ExitOnForwardFailure=yes" in fwd_argv
    assert "127.0.0.1:41001:127.0.0.1:41002" in fwd_argv

    with pytest.raises(FleetMirrorError):
        PeerSpec(origin_env_id="peer-a:linux", project="demo", ssh_alias="-oProxyCommand=bad")
    with pytest.raises(FleetMirrorError):
        build_ssh_port_forward_argv(posix_peer, local_port=0, remote_port=41002)


def test_peer_manager_live_push_availability_disconnect_and_cutover(tmp_path: Path) -> None:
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

    allow_stale = threading.Event()
    allow_recover = threading.Event()
    allow_drop = threading.Event()
    saw_disconnected = threading.Event()

    def attempt1(
        _peer: PeerSpec, _gen: str | None, _rev: int | None, stop_event: threading.Event
    ) -> Iterator[dict[str, Any]]:
        yield from publication_frames(pub1, previous=None)
        yield {"type": "heartbeat"}
        yield from publication_frames(pub2, previous=pub1)
        allow_stale.wait(timeout=3.0)
        yield {"type": "availability", "status": "stale", "reason": "git refresh timed out"}
        allow_recover.wait(timeout=3.0)
        yield {"type": "availability", "status": "current"}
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
        _wait_until(
            lambda: (
                (cur := runtime.store.cursor("peer-a:linux", "demo")) is not None
                and cur["origin_revision"] == 2
                and cur["conn_state"] == "live"
            )
        )
        # Availability degradation marks mirror stale while retaining rows, then restores live.
        allow_stale.set()
        _wait_until(
            lambda: (
                (cur := runtime.store.cursor("peer-a:linux", "demo")) is not None
                and cur["conn_state"] == "stale"
                and cur["last_error"] == "git refresh timed out"
            )
        )
        assert [w["wt"]["id"] for w in runtime.store.read_fleet()["worktrees"]] == ["wt-1", "wt-2"]

        allow_recover.set()
        _wait_until(
            lambda: (
                (cur := runtime.store.cursor("peer-a:linux", "demo")) is not None
                and cur["conn_state"] == "live"
            )
        )

        # Disconnect retains last-good rows with conn_state=disconnected.
        allow_drop.set()
        _wait_until(
            lambda: (
                (cur := runtime.store.cursor("peer-a:linux", "demo")) is not None
                and cur["conn_state"] == "disconnected"
            )
        )
        assert [w["wt"]["id"] for w in runtime.store.read_fleet()["worktrees"]] == ["wt-1", "wt-2"]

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
    finally:
        manager.stop()

    # Stopping the manager must mark retained peers disconnected rather than leaving them live.
    after_stop = runtime.store.cursor("peer-a:linux", "demo")
    assert after_stop is not None and after_stop["conn_state"] == "disconnected"


def test_resync_forces_fresh_snapshot_cursor_none_and_backs_off_repeated_cutovers(tmp_path: Path) -> None:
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

    def cursor_honoring_attempt(
        _peer: PeerSpec, after_gen: str | None, after_rev: int | None, stop_event: threading.Event
    ) -> Iterator[dict[str, Any]]:
        if after_gen is not None:
            # Adapter that resumes from cursor would emit a delta; resync must pass None/None instead.
            yield from bad_delta
            return
        yield from publication_frames(pub_gap, previous=None)
        stop_event.wait(timeout=3.0)

    def attempt1(
        _peer: PeerSpec, _gen: str | None, _rev: int | None, _stop: threading.Event
    ) -> Iterator[dict[str, Any]]:
        yield from publication_frames(pub1, previous=None)
        yield from bad_delta

    def cutover_fail(
        _peer: PeerSpec, _gen: str | None, _rev: int | None, _stop: threading.Event
    ) -> Iterator[dict[str, Any]]:
        yield {"type": "going-away", "reason": "restarting"}

    adapter = _ScriptedAdapter([attempt1, cutover_fail, cutover_fail, cursor_honoring_attempt])
    manager = PeerSubscriptionManager(
        store,
        adapter,
        initial_backoff_s=0.05,
        max_backoff_s=0.2,
        cutover_delay_s=0.01,
    )
    manager.start([peer])
    try:
        _wait_until(
            lambda: (
                (cur := store.cursor("peer-r:linux", "demo")) is not None
                and cur["origin_revision"] == 5
                and cur["conn_state"] == "live"
            )
        )
        # After MirrorResyncRequired, every subsequent attempt until a snapshot commits must receive None/None.
        assert adapter.calls[1] == ("peer-r:linux", None, None)
        assert adapter.calls[2] == ("peer-r:linux", None, None)
        assert adapter.calls[3] == ("peer-r:linux", None, None)
        # Second consecutive soft retry must back off longer than cutover_delay_s.
        assert (adapter.call_times[3] - adapter.call_times[2]) >= 0.04
    finally:
        manager.stop()


def test_lifecycle_reconcile_before_start_restart_after_stop_and_remove_without_prune(
    tmp_path: Path,
) -> None:
    store = FleetMirrorStore(tmp_path / "mirror.sqlite3")
    peer = PeerSpec(origin_env_id="peer-l:linux", project="demo", ssh_alias="peer-l")
    pub1 = {
        "contract_version": 1,
        "projection": {"schema_version": 1, "generation": "g1", "revision": 1, "observed_at": 100.0},
        "worktrees": [_sample_row("wt-1")],
    }
    pub2 = {
        "contract_version": 1,
        "projection": {"schema_version": 1, "generation": "g1", "revision": 2, "observed_at": 105.0},
        "worktrees": [_sample_row("wt-2")],
    }

    def run_pub(pub: dict[str, Any]) -> Callable[..., Iterator[dict[str, Any]]]:
        def _attempt(
            _peer: PeerSpec, _gen: str | None, _rev: int | None, stop_event: threading.Event
        ) -> Iterator[dict[str, Any]]:
            yield from publication_frames(pub, previous=None)
            stop_event.wait(timeout=3.0)

        return _attempt

    adapter = _ScriptedAdapter([run_pub(pub1), run_pub(pub2)])
    manager = PeerSubscriptionManager(store, adapter, initial_backoff_s=0.02)

    # Reconcile BEFORE start, then start() must launch the already-registered peer.
    manager.reconcile_peers([peer])
    manager.start()
    _wait_until(
        lambda: (cur := store.cursor("peer-l:linux", "demo")) is not None and cur["origin_revision"] == 1
    )
    # Stop then start again must relaunch the stopped peer cleanly.
    manager.stop()
    cur_stopped = store.cursor("peer-l:linux", "demo")
    assert cur_stopped is not None and cur_stopped["conn_state"] == "disconnected"

    manager.start([peer])
    _wait_until(
        lambda: (
            (cur := store.cursor("peer-l:linux", "demo")) is not None
            and cur["origin_revision"] == 2
            and cur["conn_state"] == "live"
        )
    )

    # Removing a peer with prune_removed=False must retain rows but mark conn_state=disconnected.
    manager.reconcile_peers([], prune_removed=False)
    retained = store.cursor("peer-l:linux", "demo")
    assert retained is not None
    assert retained["conn_state"] == "disconnected"
    assert [w["wt"]["id"] for w in store.read_fleet()["worktrees"]] == ["wt-2"]
    manager.stop()


def test_full_roster_replacement_512_rows_delta_succeeds(tmp_path: Path) -> None:
    store = FleetMirrorStore(tmp_path / "mirror.sqlite3")
    peer = PeerSpec(origin_env_id="peer-full:linux", project="demo", ssh_alias="peer-full")
    pub1 = {
        "contract_version": 1,
        "projection": {"schema_version": 1, "generation": "g1", "revision": 1, "observed_at": 100.0},
        "worktrees": [_sample_row(f"old-{i:03d}") for i in range(MAX_ROWS_PER_PEER)],
    }
    pub2 = {
        "contract_version": 1,
        "projection": {"schema_version": 1, "generation": "g1", "revision": 2, "observed_at": 110.0},
        "worktrees": [_sample_row(f"new-{i:03d}") for i in range(MAX_ROWS_PER_PEER)],
    }
    delta_frames = list(publication_frames(pub2, previous=pub1))
    assert len(delta_frames) > MAX_ROWS_PER_PEER + 32

    def attempt1(
        _peer: PeerSpec, _gen: str | None, _rev: int | None, stop_event: threading.Event
    ) -> Iterator[dict[str, Any]]:
        yield from publication_frames(pub1, previous=None)
        yield from delta_frames
        stop_event.wait(timeout=3.0)

    adapter = _ScriptedAdapter([attempt1])
    manager = PeerSubscriptionManager(store, adapter, initial_backoff_s=0.02)
    manager.start([peer])
    try:
        _wait_until(
            lambda: (
                (cur := store.cursor("peer-full:linux", "demo")) is not None
                and cur["origin_revision"] == 2
                and cur["row_count"] == MAX_ROWS_PER_PEER
            ),
            timeout=5.0,
        )
        ids = [w["wt"]["id"] for w in store.read_fleet()["worktrees"]]
        assert ids[0] == "new-000" and ids[-1] == f"new-{MAX_ROWS_PER_PEER - 1:03d}"
    finally:
        manager.stop()


def test_ssh_follow_adapter_drains_heavy_stderr_without_deadlock_and_terminates() -> None:
    pub = {
        "contract_version": 1,
        "projection": {"schema_version": 1, "generation": "g-sub", "revision": 1, "observed_at": 50.0},
        "worktrees": [_sample_row("wt-sub")],
    }
    encoded_lines = [json.dumps(f, separators=(",", ":")) for f in publication_frames(pub, previous=None)]
    # Emit >128 KiB to stderr before stdout (exceeds OS pipe buffer if stderr is not drained concurrently).
    script = (
        "import sys, time\n"
        "sys.stderr.write('E' * (131072))\n"
        "sys.stderr.flush()\n"
        f"for line in {encoded_lines!r}:\n"
        "    print(line, flush=True)\n"
        "time.sleep(10)\n"
    )

    spawned_argv: list[list[str]] = []

    def fake_popen(argv: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        spawned_argv.append(argv)
        return subprocess.Popen([sys.executable, "-c", script], **kwargs)

    adapter = SshFollowTransportAdapter(popen=fake_popen)
    peer = PeerSpec(origin_env_id="peer-sub:linux", project="demo", ssh_alias="peer-sub", shell="bash")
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
