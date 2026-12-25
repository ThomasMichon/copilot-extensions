"""Strictly typed tests for resident FleetPeerController lifecycle and warm remote action forwarding."""

from __future__ import annotations

import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from machine_transport import MachineEntry, SSHEnvironment

from agent_worktrees.fleet_mirror import FleetMirrorError
from agent_worktrees.fleet_mirror_transport import APPLY_ACTION, READ_ACTION, FleetMirrorRuntime
from agent_worktrees.fleet_peer_lifecycle import parse_peer_spec_payload
from agent_worktrees.fleet_peer_transport import PeerSpec
from agent_worktrees.fleet_remote_action import (
    RemoteActionRequest,
    build_remote_action_command,
    build_remote_action_parts,
    build_ssh_action_argv,
    execute_remote_action,
)
from agent_worktrees.worktrees_feed import publication_frames


def _sample_row(wid: str, *, machine: str) -> dict[str, Any]:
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
        "summary": "idle",
    }


class _FakeStreamAdapter:
    """In-memory peer stream emitting one canonical snapshot transaction and holding open until stopped."""

    def __init__(self, rows_by_origin: dict[str, list[dict[str, Any]]]) -> None:
        self._rows_by_origin = rows_by_origin
        self.opened: list[str] = []
        self.closed: list[str] = []

    def open_stream(
        self,
        peer: PeerSpec,
        *,
        after_generation: str | None,
        after_revision: int | None,
        stop_event: threading.Event,
    ) -> Iterator[dict[str, Any]]:
        del after_generation, after_revision
        self.opened.append(peer.origin_env_id)
        rows = self._rows_by_origin.get(peer.origin_env_id, [])
        try:
            yield from publication_frames(
                {
                    "worktrees": rows,
                    "projection": {
                        "generation": "gen-1",
                        "revision": 1,
                        "observed_at": 100.0,
                        "quality": "current",
                    },
                },
            )
            while not stop_event.is_set():
                stop_event.wait(timeout=0.05)
        finally:
            self.closed.append(peer.origin_env_id)


def _wait_until(predicate: Any, *, timeout_s: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_parse_peer_spec_payload_validation() -> None:
    spec = parse_peer_spec_payload({
        "origin_env_id": "node-b:linux",
        "project": "demo",
        "ssh_alias": "node-b",
        "platform": "linux",
        "shell": "bash",
    })
    assert spec.origin_env_id == "node-b:linux"
    assert spec.ssh_alias == "node-b"

    with pytest.raises(FleetMirrorError, match="unexpected fields"):
        parse_peer_spec_payload({
            "origin_env_id": "node-b:linux",
            "project": "demo",
            "ssh_alias": "node-b",
            "extra": True,
        })
    with pytest.raises(FleetMirrorError, match="invalid peer platform"):
        parse_peer_spec_payload({
            "origin_env_id": "node-b:linux",
            "project": "demo",
            "ssh_alias": "node-b",
            "platform": "plan9",
        })
    with pytest.raises(FleetMirrorError, match="NUL"):
        parse_peer_spec_payload({
            "origin_env_id": "node-b:linux",
            "project": "demo",
            "ssh_alias": "node-b",
            "remote_command": ["agent-worktrees", "bad\x00arg"],
        })
    with pytest.raises(FleetMirrorError, match="invalid peer remote_command"):
        PeerSpec(
            origin_env_id="node-b:linux",
            project="demo",
            ssh_alias="node-b",
            remote_command=("agent-worktrees", "bad\x00arg"),
        )


def test_fleet_mirror_runtime_peer_lifecycle_and_shutdown(tmp_path: Path) -> None:
    adapter = _FakeStreamAdapter({
        "node-b:linux": [_sample_row("wt-b1", machine="node-b")],
        "node-c:linux": [_sample_row("wt-c1", machine="node-c")],
    })
    runtime = FleetMirrorRuntime(tmp_path / "fleet-mirror.sqlite3", peer_adapter=adapter)
    assert runtime.activate(generation="host-gen-1") is True

    # Opt-in: activating without peers spawns zero subscribers.
    initial = runtime.handle(APPLY_ACTION, {"contract_version": 1, "op": "peers_status"})
    assert initial["ok"] is True
    assert initial["active"] is True
    assert initial["peer_count"] == 0
    assert adapter.opened == []

    # Reconciling two peers via control-plane op starts both and populates the mirror.
    rec = runtime.handle(
        APPLY_ACTION,
        {
            "contract_version": 1,
            "op": "reconcile_peers",
            "peers": [
                {"origin_env_id": "node-b:linux", "project": "demo", "ssh_alias": "node-b"},
                {"origin_env_id": "node-c:linux", "project": "demo", "ssh_alias": "node-c"},
            ],
        },
    )
    assert rec["ok"] is True
    assert rec["peer_count"] == 2

    assert _wait_until(
        lambda: len(runtime.handle(READ_ACTION, {"contract_version": 1, "project": "demo"})["worktrees"]) == 2
    )

    # Removing node-c with prune_removed=True stops its worker and removes its mirrored rows.
    pruned = runtime.handle(
        APPLY_ACTION,
        {
            "contract_version": 1,
            "op": "reconcile_peers",
            "prune_removed": True,
            "peers": [
                {"origin_env_id": "node-b:linux", "project": "demo", "ssh_alias": "node-b"},
            ],
        },
    )
    assert pruned["ok"] is True
    assert pruned["peer_count"] == 1
    assert "node-c:linux" in adapter.closed
    remaining = runtime.handle(READ_ACTION, {"contract_version": 1, "project": "demo"})
    assert [entry["wt"]["id"] for entry in remaining["worktrees"]] == ["wt-b1"]

    # Closing runtime signals stop non-blockingly; wait_closed joins workers cleanly.
    runtime.close("shutdown")
    assert runtime.wait_closed(timeout=3.0) is True
    assert "node-b:linux" in adapter.closed
    assert runtime.peer_controller.status()["active"] is False


def test_fleet_mirror_runtime_close_is_nonblocking_and_serialized_with_activate(tmp_path: Path) -> None:
    release_stream = threading.Event()
    entered_stream = threading.Event()

    class _SlowStopAdapter:
        def open_stream(
            self,
            peer: PeerSpec,
            *,
            after_generation: str | None,
            after_revision: int | None,
            stop_event: threading.Event,
        ) -> Iterator[dict[str, Any]]:
            del peer, after_generation, after_revision
            entered_stream.set()
            stop_event.wait(timeout=2.0)
            release_stream.wait(timeout=2.0)
            return iter(())

    runtime = FleetMirrorRuntime(tmp_path / "fleet-slow.sqlite3", peer_adapter=_SlowStopAdapter())
    assert runtime.activate(generation="host-gen-slow") is True
    runtime.handle(
        APPLY_ACTION,
        {
            "contract_version": 1,
            "op": "reconcile_peers",
            "peers": [{"origin_env_id": "node-b:linux", "project": "demo", "ssh_alias": "node-b"}],
        },
    )
    assert entered_stream.wait(timeout=2.0)

    # close() must return immediately without joining the slow worker thread.
    t0 = time.monotonic()
    runtime.close("shutdown")
    assert time.monotonic() - t0 < 0.25
    assert runtime.peer_controller.status()["active"] is False

    release_stream.set()
    assert runtime.wait_closed(timeout=3.0) is True

    # Interleaving activate() and close() across threads must never leave active peers after close.
    for idx in range(5):
        threads = [
            threading.Thread(target=runtime.activate, kwargs={"generation": f"gen-{idx}"}),
            threading.Thread(target=runtime.close, args=("shutdown",)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=2.0)
        runtime.close("final-shutdown")
        assert runtime.wait_closed(timeout=2.0) is True
        assert runtime.peer_controller.status()["active"] is False


def test_reconcile_from_machines_excludes_local_and_starts_remote(tmp_path: Path) -> None:
    adapter = _FakeStreamAdapter({"node-b:linux": []})
    runtime = FleetMirrorRuntime(tmp_path / "fleet-mirror.sqlite3", peer_adapter=adapter)
    assert runtime.activate(generation="host-gen-2") is True
    machines = {
        "node-a": MachineEntry(
            key="node-a",
            display_name="Node A",
            copilot=True,
            ssh_ready=True,
            ssh_environments=[SSHEnvironment(name="windows", alias="node-a", shell="pwsh")],
        ),
        "node-b": MachineEntry(
            key="node-b",
            display_name="Node B",
            copilot=True,
            ssh_ready=True,
            ssh_environments=[SSHEnvironment(name="linux", alias="node-b", shell="bash")],
        ),
    }
    try:
        summary = runtime.peer_controller.reconcile_from_machines(
            machines,
            local_machine="node-a",
            local_env="windows",
            project="demo",
        )
        assert summary["peer_count"] == 1
        assert _wait_until(lambda: "node-b:linux" in adapter.opened)
    finally:
        runtime.close("test-done")


def test_remote_action_validation_and_command_building() -> None:
    linux_peer = PeerSpec(
        origin_env_id="node-b:linux",
        project="demo",
        ssh_alias="node-b",
        platform="linux",
        shell="bash",
    )
    win_peer = PeerSpec(
        origin_env_id="node-w:windows",
        project="demo",
        ssh_alias="node-w",
        platform="windows",
        shell="pwsh",
    )

    embody_req = RemoteActionRequest(peer=linux_peer, action="embody", worktree_id="wt-1", fresh=True)
    assert build_remote_action_parts(embody_req) == [
        "agent-worktrees", "--project", "demo", "embody", "--worktree-id", "wt-1", "--json", "--fresh",
    ]

    resume_req = RemoteActionRequest(peer=linux_peer, action="resume", worktree_id="wt-1")
    assert build_remote_action_parts(resume_req) == [
        "agent-worktrees", "--project", "demo", "embody", "--worktree-id", "wt-1", "--resume-head", "--json",
    ]

    stop_req = RemoteActionRequest(peer=linux_peer, action="stop", worktree_id="wt-1", grace_seconds=15)
    assert build_remote_action_parts(stop_req) == [
        "agent-worktrees", "--project", "demo", "restart", "wt-1", "--json", "--settle-timeout", "15",
    ]

    policy_req = RemoteActionRequest(
        peer=win_peer, action="set-startup-policy", worktree_id="wt-2", startup_policy="auto-embody"
    )
    win_cmd = build_remote_action_command(policy_req)
    assert "--startup-policy auto-embody" in win_cmd

    argv = build_ssh_action_argv(
        resume_req,
        control_path="/tmp/aw-ssh-%C",
        control_persist="5m",
        connect_timeout_s=8,
    )
    assert "ControlMaster=auto" in argv
    assert "ControlPersist=5m" in argv
    assert "ControlPath=/tmp/aw-ssh-%C" in argv
    assert "BatchMode=yes" in argv
    assert "--" in argv

    # Invalid action, option-like worktree_id, or mismatched params are rejected.
    with pytest.raises(FleetMirrorError, match="unsupported remote action"):
        RemoteActionRequest(peer=linux_peer, action="rm-rf", worktree_id="wt-1")  # type: ignore[arg-type]
    with pytest.raises(FleetMirrorError, match="invalid worktree_id"):
        RemoteActionRequest(peer=linux_peer, action="stop", worktree_id="-oProxyCommand=evil")
    with pytest.raises(FleetMirrorError, match="set-startup-policy requires"):
        RemoteActionRequest(peer=linux_peer, action="set-startup-policy", worktree_id="wt-1", startup_policy="always")
    with pytest.raises(FleetMirrorError, match="invalid ssh control_path"):
        build_ssh_action_argv(resume_req, control_path="-oBad=1")


def test_remote_action_parts_parse_against_real_cli_parser() -> None:
    """Every forwarded remote action must parse cleanly against the real agent-worktrees CLI parser."""
    from agent_worktrees import __main__ as aw_main

    aw_main._load_full_command_surface()
    parser = aw_main.build_parser()
    peer = PeerSpec(origin_env_id="node-b:linux", project="demo", ssh_alias="node-b")

    cases = [
        RemoteActionRequest(peer=peer, action="embody", worktree_id="wt-1", fresh=True),
        RemoteActionRequest(peer=peer, action="resume", worktree_id="wt-1"),
        RemoteActionRequest(peer=peer, action="stop", worktree_id="wt-1", grace_seconds=12),
        RemoteActionRequest(
            peer=peer, action="set-startup-policy", worktree_id="wt-1", startup_policy="auto-embody"
        ),
    ]
    for req in cases:
        parts = build_remote_action_parts(req)
        # Strip leading binary + top-level --project <name> flags handled before subcommand parsing.
        assert parts[:3] == ["agent-worktrees", "--project", "demo"]
        parsed = parser.parse_args(parts[3:])
        if req.action == "embody":
            assert parsed.command == "embody" and parsed.worktree_id == "wt-1" and parsed.fresh is True
        elif req.action == "resume":
            assert parsed.command == "embody" and parsed.worktree_id == "wt-1" and parsed.resume_head is True
        elif req.action == "stop":
            assert parsed.command == "restart" and parsed.worktree_id == "wt-1" and parsed.settle_timeout == 12.0
        elif req.action == "set-startup-policy":
            assert parsed.command == "status" and parsed.worktree_id == "wt-1" and parsed.startup_policy == "auto-embody"


def test_execute_remote_action_success_failure_and_timeout() -> None:
    peer = PeerSpec(origin_env_id="node-b:linux", project="demo", ssh_alias="node-b")
    req = RemoteActionRequest(peer=peer, action="resume", worktree_id="wt-1")

    seen_argv: list[list[str]] = []

    def _ok_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
        seen_argv.append(argv)
        return 0, '{"ok": true, "worktree_id": "wt-1"}\n', ""

    res = execute_remote_action(req, control_path="/tmp/ssh-mux-%C", runner=_ok_runner)
    assert res.ok is True
    assert res.exit_code == 0
    assert res.payload == {"ok": True, "worktree_id": "wt-1"}
    assert "ControlMaster=auto" in seen_argv[0]

    # Non-zero exit or ok=false JSON reports structured failure.
    fail = execute_remote_action(
        req,
        runner=lambda _argv, _t: (1, '{"ok": false, "error": "session already live"}', ""),
    )
    assert fail.ok is False
    assert fail.detail == "session already live"

    # Timeout translates to exit_code 124 without raising.
    def _timeout_runner(argv: list[str], timeout: float) -> tuple[int, str, str]:
        raise subprocess.TimeoutExpired(argv, timeout)

    timed_out = execute_remote_action(req, timeout_s=5.0, runner=_timeout_runner)
    assert timed_out.ok is False
    assert timed_out.exit_code == 124
    assert "timed out" in timed_out.detail


def test_remote_action_capability_gating_older_provider_and_devnull_stdin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import fleet_remote_action

    peer = PeerSpec(origin_env_id="node-b:linux", project="demo", ssh_alias="node-b")

    # Cached peer capabilities omitting startup-policy-v1 fail fast without spawning SSH.
    spawned = False

    def _never_run(_argv: list[str], _timeout: float) -> tuple[int, str, str]:
        nonlocal spawned
        spawned = True
        return 0, "{}", ""

    cap_req = RemoteActionRequest(
        peer=peer,
        action="set-startup-policy",
        worktree_id="wt-1",
        startup_policy="auto-embody",
        peer_capabilities=frozenset({"fleet-mirror-v1"}),
    )
    cap_res = execute_remote_action(cap_req, runner=_never_run)
    assert cap_res.ok is False and cap_res.unsupported is True and spawned is False

    # Older remote rejecting --startup-policy with exit 2 maps to unsupported=True.
    old_req = RemoteActionRequest(
        peer=peer,
        action="set-startup-policy",
        worktree_id="wt-1",
        startup_policy="auto-embody",
    )
    old_res = execute_remote_action(
        old_req,
        runner=lambda _argv, _t: (2, "", "agent-worktrees status: error: unrecognized arguments: --startup-policy"),
    )
    assert old_res.ok is False and old_res.unsupported is True and "unsupported-remote-operation" in old_res.detail

    # Default runner disconnects stdin with subprocess.DEVNULL.
    seen_kwargs: dict[str, Any] = {}

    class _FakeProc:
        returncode = 0
        stdout = '{"ok": true}'
        stderr = ""

    def _fake_subprocess_run(_argv: list[str], **kwargs: Any) -> _FakeProc:
        seen_kwargs.update(kwargs)
        return _FakeProc()

    monkeypatch.setattr(subprocess, "run", _fake_subprocess_run)
    rc, _out, _err = fleet_remote_action._default_runner(["ssh", "node-b", "true"], 5.0)
    assert rc == 0
    assert seen_kwargs.get("stdin") == subprocess.DEVNULL

    # Oversized (>4096 char) JSON output is parsed in full before truncating diagnostic text.
    big_json = '{"ok": false, "error": "remote refused", "padding": "' + ("x" * 5000) + '"}'
    big_res = execute_remote_action(
        old_req,
        runner=lambda _argv, _t: (0, big_json, ""),
    )
    assert big_res.ok is False
    assert big_res.detail == "remote refused"
    assert big_res.payload is not None and big_res.payload["ok"] is False
    assert len(big_res.stdout) == fleet_remote_action.MAX_ACTION_OUTPUT_CHARS


def test_request_stop_does_not_block_on_concurrent_reconcile(tmp_path: Path) -> None:
    release_old = threading.Event()
    entered_old = threading.Event()

    class _SlowReplaceAdapter:
        def open_stream(
            self,
            peer: PeerSpec,
            *,
            after_generation: str | None,
            after_revision: int | None,
            stop_event: threading.Event,
        ) -> Iterator[dict[str, Any]]:
            del peer, after_generation, after_revision
            entered_old.set()
            stop_event.wait(timeout=2.0)
            release_old.wait(timeout=2.0)
            return iter(())

    runtime = FleetMirrorRuntime(tmp_path / "fleet-concurrent.sqlite3", peer_adapter=_SlowReplaceAdapter())
    assert runtime.activate(generation="host-gen-c") is True
    runtime.peer_controller.reconcile_peers(
        [PeerSpec(origin_env_id="node-b:linux", project="demo", ssh_alias="node-b")]
    )
    assert entered_old.wait(timeout=2.0)

    # Start a reconcile that blocks joining the slow worker while removing node-b.
    reconcile_thread = threading.Thread(
        target=runtime.peer_controller.reconcile_peers,
        args=([],),
        kwargs={"prune_removed": True},
        daemon=True,
    )
    reconcile_thread.start()
    time.sleep(0.05)

    # Concurrent activate() and close()/request_stop() must return promptly without waiting on reconcile_peers().
    t0 = time.monotonic()
    assert runtime.activate(generation="host-gen-c2") is True
    runtime.close("shutdown")
    assert time.monotonic() - t0 < 0.25
    assert runtime.peer_controller.status()["active"] is False

    release_old.set()
    reconcile_thread.join(timeout=3.0)
    assert runtime.wait_closed(timeout=3.0) is True


def test_wait_stopped_does_not_report_true_while_start_if_generation_is_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = _FakeStreamAdapter({"node-b:linux": []})
    runtime = FleetMirrorRuntime(tmp_path / "fleet-start-boundary.sqlite3", peer_adapter=adapter)
    peer = PeerSpec(origin_env_id="node-b:linux", project="demo", ssh_alias="node-b")
    runtime.peer_controller.reconcile_peers([peer])

    entered_start = threading.Event()
    release_start = threading.Event()
    real_start = runtime.peer_controller._manager.start

    def _paused_start(peers: Any = None) -> None:
        entered_start.set()
        release_start.wait(timeout=3.0)
        real_start(peers)

    monkeypatch.setattr(runtime.peer_controller._manager, "start", _paused_start)
    assert runtime.activate(generation="host-gen-pause") is True
    assert entered_start.wait(timeout=2.0)

    # close() is non-blocking, but wait_closed() must NOT report True while start_if_generation is paused.
    t0 = time.monotonic()
    runtime.close("shutdown")
    assert time.monotonic() - t0 < 0.25
    assert runtime.wait_closed(timeout=0.08) is False

    # Releasing start_if_generation allows settlement to complete with zero active workers remaining.
    release_start.set()
    assert runtime.wait_closed(timeout=3.0) is True
    assert all(p["state"] == "stopped" for p in runtime.peer_controller.status()["peers"])


def test_first_reconcile_overlapping_activation_and_close_reactivate_converges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = _FakeStreamAdapter({"node-b:linux": [_sample_row("wt-b1", machine="node-b")]})
    runtime = FleetMirrorRuntime(tmp_path / "fleet-overlap-activate.sqlite3", peer_adapter=adapter)
    peer = PeerSpec(origin_env_id="node-b:linux", project="demo", ssh_alias="node-b")

    entered_reconcile = threading.Event()
    release_reconcile = threading.Event()
    real_reconcile = runtime.peer_controller._manager.reconcile_peers
    paused_once = False

    def _paused_first_reconcile(peers: Any, *, prune_removed: bool = False) -> None:
        nonlocal paused_once
        if not paused_once:
            paused_once = True
            entered_reconcile.set()
            release_reconcile.wait(timeout=3.0)
        real_reconcile(peers, prune_removed=prune_removed)

    monkeypatch.setattr(runtime.peer_controller._manager, "reconcile_peers", _paused_first_reconcile)

    # Start the first reconcile BEFORE activation, pause it mid-flight, then activate -> close -> reactivate.
    rec_thread = threading.Thread(
        target=runtime.peer_controller.reconcile_peers,
        args=([peer],),
        daemon=True,
    )
    rec_thread.start()
    assert entered_reconcile.wait(timeout=2.0)

    assert runtime.activate(generation="host-gen-1") is True
    runtime.close("transient-close")
    assert runtime.activate(generation="host-gen-2") is True

    release_reconcile.set()
    rec_thread.join(timeout=3.0)

    # Controller must converge onto the latest active generation and populate mirrored rows.
    assert _wait_until(
        lambda: len(runtime.handle(READ_ACTION, {"contract_version": 1, "project": "demo"})["worktrees"]) == 1
    )
    assert runtime.peer_controller.status()["active"] is True

    runtime.close("final-shutdown")
    assert runtime.wait_closed(timeout=3.0) is True



