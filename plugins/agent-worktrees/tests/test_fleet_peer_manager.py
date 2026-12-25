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
    assert "agent-worktrees --project demo list" in follow_argv[-1]
    assert "--follow" in follow_argv[-1] and "--current" in follow_argv[-1]
    assert "--cache-only" not in follow_argv[-1]

    # Windows peers must never be wrapped in a POSIX login shell.
    win_peer = PeerSpec(
        origin_env_id="peer-w:windows", project="demo", ssh_alias="peer-w", platform="windows", shell="pwsh"
    )
    win_cmd = build_remote_follow_command(win_peer)
    assert win_cmd.startswith("agent-worktrees --project demo list ")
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
        yield {"type": "availability", "availability": {"status": "stale", "reason": "git refresh timed out"}}
        allow_recover.wait(timeout=3.0)
        # Wire format for healthy availability recovery is explicit null (None).
        yield {"type": "availability", "availability": None}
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


def test_retired_worker_delayed_commit_cannot_overwrite_replacement(tmp_path: Path) -> None:
    store = FleetMirrorStore(tmp_path / "mirror.sqlite3")
    peer_v1 = PeerSpec(origin_env_id="peer-race:linux", project="demo", ssh_alias="peer-v1")
    peer_v2 = PeerSpec(origin_env_id="peer-race:linux", project="demo", ssh_alias="peer-v2")
    pub_old = {
        "contract_version": 1,
        "projection": {"schema_version": 1, "generation": "gen-old", "revision": 1, "observed_at": 100.0},
        "worktrees": [_sample_row("wt-old", summary="stale-worker")],
    }
    pub_new = {
        "contract_version": 1,
        "projection": {"schema_version": 1, "generation": "gen-new", "revision": 1, "observed_at": 200.0},
        "worktrees": [_sample_row("wt-new", summary="replacement")],
    }

    old_entered = threading.Event()
    release_old = threading.Event()

    def old_attempt(
        _peer: PeerSpec, _gen: str | None, _rev: int | None, _stop: threading.Event
    ) -> Iterator[dict[str, Any]]:
        frames = list(publication_frames(pub_old, previous=None))
        yield from frames[:-1]
        old_entered.set()
        release_old.wait(timeout=3.0)
        yield frames[-1]

    def new_attempt(
        _peer: PeerSpec, _gen: str | None, _rev: int | None, stop_event: threading.Event
    ) -> Iterator[dict[str, Any]]:
        yield from publication_frames(pub_new, previous=None)
        stop_event.wait(timeout=3.0)

    adapter = _ScriptedAdapter([old_attempt, new_attempt])
    manager = PeerSubscriptionManager(store, adapter, initial_backoff_s=0.02, join_timeout_s=0.05)
    manager.start([peer_v1])
    try:
        assert old_entered.wait(timeout=3.0)
        # Replace peer while old worker is blocked mid-transaction; short join returns before old finishes.
        manager.reconcile_peers([peer_v2])
        _wait_until(
            lambda: (cur := store.cursor("peer-race:linux", "demo")) is not None
            and cur["origin_generation"] == "gen-new"
        )
        # Now release old worker's final frame; incarnation fencing must prevent overwriting gen-new.
        release_old.set()
        time.sleep(0.1)
        cur = store.cursor("peer-race:linux", "demo")
        assert cur is not None and cur["origin_generation"] == "gen-new"
        assert [w["wt"]["id"] for w in store.read_fleet()["worktrees"]] == ["wt-new"]
    finally:
        manager.stop()


def test_retained_live_rows_marked_stale_while_reconnecting_after_unclean_shutdown(
    tmp_path: Path,
) -> None:
    store = FleetMirrorStore(tmp_path / "mirror.sqlite3")
    # Simulate retained DB rows still marked live after a previous unclean resident exit.
    store.apply_snapshot(
        "peer-boot:linux",
        "demo",
        generation="g-prev",
        revision=3,
        observed_at=50.0,
        rows=[_sample_row("wt-retained")],
    )
    initial_cur = store.cursor("peer-boot:linux", "demo")
    assert initial_cur is not None and initial_cur["conn_state"] == "live"

    allow_publish = threading.Event()
    saw_connecting = threading.Event()
    pub_fresh = {
        "contract_version": 1,
        "projection": {"schema_version": 1, "generation": "g-prev", "revision": 4, "observed_at": 90.0},
        "worktrees": [_sample_row("wt-fresh")],
    }

    def attempt(
        _peer: PeerSpec, _gen: str | None, _rev: int | None, stop_event: threading.Event
    ) -> Iterator[dict[str, Any]]:
        saw_connecting.set()
        allow_publish.wait(timeout=3.0)
        yield from publication_frames(pub_fresh, previous=None)
        stop_event.wait(timeout=3.0)

    adapter = _ScriptedAdapter([attempt])
    manager = PeerSubscriptionManager(store, adapter, initial_backoff_s=0.02)
    manager.start([PeerSpec(origin_env_id="peer-boot:linux", project="demo", ssh_alias="peer-boot")])
    try:
        assert saw_connecting.wait(timeout=3.0)
        cur_wait = store.cursor("peer-boot:linux", "demo")
        assert cur_wait is not None and cur_wait["conn_state"] == "stale"

        allow_publish.set()
        _wait_until(
            lambda: (cur := store.cursor("peer-boot:linux", "demo")) is not None
            and cur["conn_state"] == "live"
            and cur["origin_revision"] == 4
        )
    finally:
        manager.stop()


def test_ssh_stdout_close_without_process_exit_raises_transport_error() -> None:
    import io

    class _HangingExitProc:
        def __init__(self, argv: list[str]) -> None:
            self._argv = argv
            self.stdout = io.BytesIO(b"")
            self.stderr = io.BytesIO(b"")
            self.terminated = False

        def poll(self) -> int | None:
            return 0 if self.terminated else None

        def wait(self, timeout: float | None = None) -> int:
            if not self.terminated:
                raise subprocess.TimeoutExpired(self._argv, timeout or 2.0)
            return 0

        def terminate(self) -> None:
            self.terminated = True

        def kill(self) -> None:
            self.terminated = True

    created: list[_HangingExitProc] = []

    def fake_popen(argv: list[str], **_kwargs: Any) -> Any:
        proc = _HangingExitProc(argv)
        created.append(proc)
        return proc

    adapter = SshFollowTransportAdapter(popen=fake_popen)
    peer = PeerSpec(origin_env_id="peer-hang:linux", project="demo", ssh_alias="peer-hang")
    with pytest.raises(PeerTransportError, match="without exiting"):
        list(adapter.open_stream(peer, after_generation=None, after_revision=None, stop_event=threading.Event()))
    assert len(created) == 1 and created[0].terminated is True


def test_stale_header_commits_atomically_without_intermediate_live_observation(tmp_path: Path) -> None:
    observed_states: list[str] = []
    store = FleetMirrorStore(tmp_path / "mirror.sqlite3", now=lambda: 100.0)

    def _on_change(_seq: int) -> None:
        cur = store.cursor("peer-stale:linux", "demo")
        if cur is not None:
            observed_states.append(str(cur["conn_state"]))

    store.set_change_listener(_on_change)
    pub = {
        "contract_version": 1,
        "availability": {"status": "stale", "reason": "git probe timed out"},
        "projection": {"schema_version": 1, "generation": "g1", "revision": 1, "observed_at": 99.0},
        "worktrees": [_sample_row("wt-1")],
    }
    store.apply_feed_transaction("peer-stale:linux", "demo", list(publication_frames(pub, previous=None)))
    assert observed_states == ["stale"]


def test_unchanged_connection_state_does_not_bump_mirror_seq(tmp_path: Path) -> None:
    store = FleetMirrorStore(tmp_path / "mirror.sqlite3", now=lambda: 200.0)
    seq1 = store.set_connection_state("peer-off:linux", "demo", "disconnected", error="connection refused")
    seq2 = store.set_connection_state("peer-off:linux", "demo", "disconnected", error="connection refused")
    assert seq1 == 1
    assert seq2 == 1
    assert store.current_seq() == 1
    seq3 = store.set_connection_state("peer-off:linux", "demo", "disconnected", error="timeout")
    assert seq3 == 2


def test_stream_generator_closed_before_backoff_and_retiring_workers_tracked(tmp_path: Path) -> None:
    store = FleetMirrorStore(tmp_path / "mirror.sqlite3")
    closed_at: list[float] = []
    attempt2_at: list[float] = []

    def gen_attempt1(
        _peer: PeerSpec, _gen: str | None, _rev: int | None, _stop: threading.Event
    ) -> Iterator[dict[str, Any]]:
        try:
            yield {"type": "going-away", "reason": "restart"}
            yield {"type": "heartbeat"}
        finally:
            closed_at.append(time.monotonic())

    def gen_attempt2(
        _peer: PeerSpec, _gen: str | None, _rev: int | None, stop_event: threading.Event
    ) -> Iterator[dict[str, Any]]:
        attempt2_at.append(time.monotonic())
        stop_event.wait(timeout=3.0)
        return iter(())

    adapter = _ScriptedAdapter([gen_attempt1, gen_attempt2])
    manager = PeerSubscriptionManager(store, adapter, initial_backoff_s=0.05, cutover_delay_s=0.06)
    manager.start([PeerSpec(origin_env_id="peer-close:linux", project="demo", ssh_alias="peer-close")])
    try:
        _wait_until(lambda: len(attempt2_at) == 1)
        assert len(closed_at) == 1
        assert closed_at[0] < attempt2_at[0]
    finally:
        manager.stop()

    # Retiring workers that outlive join_timeout_s stay visible in status().
    stuck_entered = threading.Event()
    release_stuck = threading.Event()

    def stuck_attempt(
        _peer: PeerSpec, _gen: str | None, _rev: int | None, _stop: threading.Event
    ) -> Iterator[dict[str, Any]]:
        stuck_entered.set()
        release_stuck.wait(timeout=3.0)
        return iter(())

    mgr2 = PeerSubscriptionManager(store, _ScriptedAdapter([stuck_attempt]), join_timeout_s=0.05)
    mgr2.start([PeerSpec(origin_env_id="peer-stuck:linux", project="demo", ssh_alias="peer-stuck")])
    try:
        assert stuck_entered.wait(timeout=3.0)
        mgr2.reconcile_peers([])
        statuses = mgr2.status()
        assert any(s["origin_env_id"] == "peer-stuck:linux" and s["retiring"] is True for s in statuses)
    finally:
        release_stuck.set()
        mgr2.stop()


def test_local_machine_alias_resolution_and_windows_shell_quoting() -> None:
    machines = {
        "host-1": MachineEntry(
            key="host-1",
            display_name="Host One",
            alias="workstation-alias",
            copilot=True,
            ssh_ready=True,
            ssh_environments=[
                SSHEnvironment(name="windows", alias="host-1", shell="pwsh"),
                SSHEnvironment(name="wsl", alias="host-1-wsl", shell="bash"),
            ],
        ),
    }
    peers = peers_from_machines(
        machines,
        local_machine="workstation-alias",
        local_env="windows",
        project="demo",
    )
    assert [(p.origin_env_id, p.ssh_alias) for p in peers] == [("host-1:wsl", "host-1-wsl")]

    # Normalized Windows/WSL split entries (from load_machines_yaml) must exclude local WSL peer.
    normalized = {
        "host": MachineEntry(
            key="host",
            display_name="Host",
            execution_platform="windows",
            physical_host="host",
            copilot=True,
            ssh_ready=True,
            ssh_environments=[SSHEnvironment(name="windows", alias="host", shell="pwsh")],
        ),
        "host-wsl": MachineEntry(
            key="host-wsl",
            display_name="Host (WSL)",
            execution_platform="wsl",
            physical_host="host",
            copilot=True,
            ssh_ready=True,
            ssh_environments=[SSHEnvironment(name="wsl", alias="host-wsl", shell="bash")],
        ),
    }
    wsl_peers = peers_from_machines(normalized, local_machine="host", local_env="wsl", project="demo")
    assert [(p.origin_env_id, p.ssh_alias) for p in wsl_peers] == [("host:windows", "host")]

    pwsh_peer = PeerSpec(
        origin_env_id="win-1:windows",
        project="demo",
        ssh_alias="win-1",
        platform="windows",
        shell="pwsh",
        remote_command=(r"C:\Program Files\Agent Tool\agent-worktrees.exe", "--project", "demo", "list"),
    )
    pwsh_cmd = build_remote_follow_command(pwsh_peer)
    assert pwsh_cmd.startswith("& 'C:\\Program Files\\Agent Tool\\agent-worktrees.exe' ")

    cmd_peer = PeerSpec(
        origin_env_id="win-2:windows",
        project="demo",
        ssh_alias="win-2",
        platform="windows",
        shell="cmd",
        remote_command=(r"C:\Program Files\Agent Tool\agent-worktrees.exe", "--project", "demo", "list"),
    )
    cmd_str = build_remote_follow_command(cmd_peer)
    assert cmd_str.startswith('"C:\\Program Files\\Agent Tool\\agent-worktrees.exe" ')


def test_retiring_worker_deduplicated_across_timed_out_stop_and_restart(tmp_path: Path) -> None:
    store = FleetMirrorStore(tmp_path / "mirror.sqlite3")
    stuck_entered = threading.Event()
    release_stuck = threading.Event()

    def stuck_attempt(
        _peer: PeerSpec, _gen: str | None, _rev: int | None, _stop: threading.Event
    ) -> Iterator[dict[str, Any]]:
        stuck_entered.set()
        release_stuck.wait(timeout=3.0)
        return iter(())

    def idle_attempt(
        _peer: PeerSpec, _gen: str | None, _rev: int | None, stop_event: threading.Event
    ) -> Iterator[dict[str, Any]]:
        stop_event.wait(timeout=3.0)
        return iter(())

    peer = PeerSpec(origin_env_id="peer-dedup:linux", project="demo", ssh_alias="peer-dedup")
    mgr = PeerSubscriptionManager(store, _ScriptedAdapter([stuck_attempt, idle_attempt]), join_timeout_s=0.05)
    mgr.start([peer])
    try:
        assert stuck_entered.wait(timeout=3.0)
        mgr.stop(timeout=0.05)
        mgr.start([peer])
        retiring_rows = [s for s in mgr.status() if s["retiring"] is True]
        assert len(retiring_rows) == 1
    finally:
        release_stuck.set()
        mgr.stop()


def test_heartbeat_updates_reporting_context_for_rename_and_unavailable_without_delta(
    tmp_path: Path,
) -> None:
    clock = [5000.0]
    notified: list[int] = []
    store = FleetMirrorStore(tmp_path / "mirror.sqlite3", now=lambda: clock[0], on_change=notified.append)
    peer = PeerSpec(origin_env_id="peer-hb:linux", project="demo", ssh_alias="peer-hb")

    ctx_initial = {
        "version": 1,
        "status": "resolved",
        "hostname": "peer-hb",
        "machine": "peer-hb",
        "environment": "linux",
        "execution_machine": "peer-hb",
    }
    ctx_renamed = {
        "version": 1,
        "status": "resolved",
        "hostname": "peer-hb-renamed",
        "machine": "peer-hb-renamed",
        "environment": "linux",
        "execution_machine": "peer-hb-renamed",
    }
    ctx_unavail = {"version": 1, "status": "unavailable"}

    pub = {
        "contract_version": 1,
        "reporting_context": ctx_initial,
        "projection": {"schema_version": 1, "generation": "g-hb", "revision": 7, "observed_at": 4990.0},
        "worktrees": [_sample_row("wt-hb-1")],
    }
    step_events = [threading.Event(), threading.Event(), threading.Event(), threading.Event()]

    def attempt(
        _peer: PeerSpec, _gen: str | None, _rev: int | None, stop_event: threading.Event
    ) -> Iterator[dict[str, Any]]:
        yield from publication_frames(pub, previous=None)
        step_events[0].wait(timeout=3.0)
        # 1. Identical heartbeat (including reordered keys): must be a no-op (no seq bump, no notify).
        yield {"type": "heartbeat", "generation": "g-hb", "cursor": 7, "reporting_context": ctx_initial}
        yield {
            "type": "heartbeat",
            "generation": "g-hb",
            "cursor": 7,
            "reporting_context": {
                "execution_machine": "peer-hb",
                "environment": "linux",
                "machine": "peer-hb",
                "hostname": "peer-hb",
                "status": "resolved",
                "version": 1,
            },
        }
        # 2. Mismatched generation/cursor heartbeat: must be ignored.
        yield {"type": "heartbeat", "generation": "g-other", "cursor": 7, "reporting_context": ctx_renamed}
        yield {"type": "heartbeat", "generation": "g-hb", "cursor": 8, "reporting_context": ctx_renamed}
        step_events[1].wait(timeout=3.0)
        # 3. Matching rename heartbeat without any delta.
        yield {"type": "heartbeat", "generation": "g-hb", "cursor": 7, "reporting_context": ctx_renamed}
        step_events[2].wait(timeout=3.0)
        # 4. Matching unavailable heartbeat without any delta.
        yield {"type": "heartbeat", "generation": "g-hb", "cursor": 7, "reporting_context": ctx_unavail}
        step_events[3].wait(timeout=3.0)
        stop_event.wait(timeout=3.0)

    manager = PeerSubscriptionManager(store, _ScriptedAdapter([attempt]), initial_backoff_s=0.02)
    manager.start([peer])
    try:
        _wait_until(lambda: (c := store.cursor("peer-hb:linux", "demo")) is not None and c["origin_revision"] == 7)
        snap0 = store.read_fleet(project="demo", origin_env_id="peer-hb:linux")
        p0 = snap0["peers"][0]
        assert p0["reporting_context"] == ctx_initial
        seq0 = store.current_seq()
        notified_count0 = len(notified)

        # Advance clock before heartbeats to verify observed_at/last_seen_at/origin_revision stay unchanged.
        clock[0] = 5500.0
        step_events[0].set()
        time.sleep(0.08)
        assert store.current_seq() == seq0
        assert len(notified) == notified_count0
        assert store.read_fleet(project="demo", origin_env_id="peer-hb:linux")["peers"][0]["reporting_context"] == ctx_initial

        # Rename via heartbeat alone.
        step_events[1].set()
        _wait_until(
            lambda: store.read_fleet(project="demo", origin_env_id="peer-hb:linux")["peers"][0].get("reporting_context")
            == ctx_renamed
        )
        p1 = store.read_fleet(project="demo", origin_env_id="peer-hb:linux")["peers"][0]
        assert p1["origin_revision"] == 7
        assert p1["observed_at"] == p0["observed_at"]
        assert p1["last_seen_at"] == p0["last_seen_at"]
        assert len(notified) == notified_count0 + 1

        # Unavailable transition via heartbeat alone.
        clock[0] = 6000.0
        step_events[2].set()
        _wait_until(
            lambda: store.read_fleet(project="demo", origin_env_id="peer-hb:linux")["peers"][0].get("reporting_context")
            == ctx_unavail
        )
        p2 = store.read_fleet(project="demo", origin_env_id="peer-hb:linux")["peers"][0]
        assert p2["origin_revision"] == 7
        assert p2["observed_at"] == p0["observed_at"]
        assert p2["last_seen_at"] == p0["last_seen_at"]
        assert len(notified) == notified_count0 + 2
    finally:
        for ev in step_events:
            ev.set()
        manager.stop()




