"""Strictly typed tests for resident fleet-mirror-feed transport and Picker LiveLoader consumer."""

from __future__ import annotations

import os
import json
import socket
import threading
from pathlib import Path
from typing import Any

import pytest

from worktree_manager import fleet_mirror_transport, resident_picker
from worktree_manager.production_picker.picker_tui import data_ssh, loader_current_feed, loader_lazy
from worktree_manager.worktree_feed_contract import FeedUnavailable
from worktree_manager.worktree_reporting_contract import RECEIVER_FIELD


def _sample_reporter(name: str = "node-b", env: str = "linux") -> dict[str, Any]:
    return {
        "version": 1,
        "status": "resolved",
        "hostname": name,
        "machine": name,
        "environment": env,
        "execution_machine": name,
    }


def _start_mock_monitor(
    tmp_path: Path,
    *,
    capabilities: list[str],
    feed_frames: list[dict[str, Any]],
) -> tuple[Path, list[dict[str, Any]], threading.Thread, socket.socket]:
    """Start a real loopback mock status-monitor control server for transport tests."""
    from zdd import routing

    root = tmp_path / "monitor-root"
    root.mkdir(parents=True, exist_ok=True)
    token = "test-control-token-123"
    (root / "status-monitor-control.token").write_text(token + "\n", encoding="utf-8")

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = int(srv.getsockname()[1])
    routing.publish_active(
        root / "status-monitor-routing",
        bind="127.0.0.1",
        port=port,
        pid=os.getpid(),
    )

    received: list[dict[str, Any]] = []

    def _serve() -> None:
        srv.settimeout(2.0)
        for _ in range(4):
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(2.0)
                raw = b""
                while b"\n" not in raw:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    raw += chunk
                if not raw:
                    continue
                req = json.loads(raw.decode("utf-8"))
                received.append(req)
                if req.get("action") == "health":
                    reply = {
                        "version": 1,
                        "result": {"status": "ready", "capabilities": capabilities},
                    }
                    conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))
                elif req.get("action") == "fleet-mirror-feed":
                    for frame in feed_frames:
                        conn.sendall((json.dumps(frame) + "\n").encode("utf-8"))

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    return root, received, thread, srv


def test_fleet_mirror_frames_streams_snapshot_heartbeat_and_going_away(tmp_path: Path) -> None:
    expected_frames = [
        {
            "type": "snapshot",
            "contract_version": 1,
            "mirror_seq": 4,
            "peers": [{"origin_env_id": "node-b:linux", "project": "demo", "conn_state": "live"}],
            "worktrees": [{"origin_env_id": "node-b:linux", "project": "demo", "wt": {"id": "wt-1"}}],
        },
        {"type": "heartbeat", "contract_version": 1, "mirror_seq": 4},
        {"type": "going-away", "contract_version": 1, "reason": "shutdown", "mirror_seq": 4},
    ]
    root, received, thread, srv = _start_mock_monitor(
        tmp_path,
        capabilities=["worktrees-feed-v1", "fleet-mirror-v1"],
        feed_frames=expected_frames,
    )
    try:
        got = list(
            fleet_mirror_transport.fleet_mirror_frames(
                root,
                "demo",
                origin_env_id="node-b:linux",
                alive=lambda: True,
                startup_timeout=2.0,
            )
        )
    finally:
        srv.close()
        thread.join(timeout=2.0)

    assert [f["type"] for f in got] == ["snapshot", "heartbeat", "going-away"]
    assert received[1]["action"] == "fleet-mirror-feed"
    assert received[1]["payload"] == {
        "contract_version": 1,
        "project": "demo",
        "origin_env_id": "node-b:linux",
    }


def test_fleet_mirror_frames_rejects_missing_capability(tmp_path: Path) -> None:
    root, _received, thread, srv = _start_mock_monitor(
        tmp_path,
        capabilities=["worktrees-feed-v1"],
        feed_frames=[],
    )
    try:
        with pytest.raises(FeedUnavailable, match="fleet-mirror-v1"):
            list(
                fleet_mirror_transport.fleet_mirror_frames(
                    root,
                    "demo",
                    origin_env_id="node-b:linux",
                    alive=lambda: True,
                    startup_timeout=2.0,
                )
            )
    finally:
        srv.close()
        thread.join(timeout=2.0)


class _DummyLoader(loader_current_feed.CurrentFeedMixin):
    def __init__(self, source: data_ssh.Source) -> None:
        self._lock = threading.Lock()
        self._cancelled = threading.Event()
        self._gen: dict[str, int] = {source.cache_key: 1}
        self._records: dict[str, list[dict[str, Any]]] = {}
        self._state: dict[str, str] = {}
        self._error: dict[str, Any] = {}
        self._feed_complete: dict[str, Any] = {}
        self._feed_backoff: dict[str, float] = {}
        self._all_sources = [source]
        self._pinged_only: set[str] = set()
        self._stream_incomplete: dict[str, int] = {}
        self.spawned_ssh = False

    def _spawn_stream(self, _argv: list[str]) -> Any:
        self.spawned_ssh = True
        raise FeedUnavailable("fallback-ssh-invoked", retry=False)

    def _untrack(self, _proc: Any) -> None:
        pass


def _remote_source() -> Any:
    source_cls: Any = data_ssh.Source
    return source_cls(
        "node-b",
        "Linux",
        ["ssh", "node-b", "agent-worktrees list"],
        local=False,
        alias="node-b",
        shell="bash",
    )


def test_loader_consumes_local_fleet_mirror_without_spawning_ssh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _remote_source()
    loader = _DummyLoader(source)
    monkeypatch.setattr(data_ssh, "_project", lambda: "demo")
    monkeypatch.setattr(resident_picker, "root_for", lambda _proj: tmp_path)

    sample_wt = {
        "id": "wt-b1",
        "branch": "worktree/wt-b1",
        "path": "/srv/demo/wt-b1",
        "repo": "demo",
        "machine": "node-b",
        "platform": "linux",
        "status": "active",
        "title": "Remote worktree",
        "codename": "wt-b1",
    }

    def _fake_mirror_frames(
        _root: Path, _project: str, *, origin_env_id: str, alive: Any, startup_timeout: float
    ) -> Any:
        del alive, startup_timeout
        assert origin_env_id == "node-b:linux"
        reporter = _sample_reporter("node-b-renamed", "linux")
        yield {
            "type": "snapshot",
            "peers": [
                {
                    "origin_env_id": "node-b:linux",
                    "project": "demo",
                    "conn_state": "live",
                    "reporting_context": reporter,
                }
            ],
            "worktrees": [{"origin_env_id": "node-b:linux", "project": "demo", "wt": sample_wt}],
        }
        yield {
            "type": "snapshot",
            "peers": [
                {
                    "origin_env_id": "node-b:linux",
                    "project": "demo",
                    "conn_state": "disconnected",
                    "last_error": "ssh timeout",
                    "reporting_context": reporter,
                }
            ],
            "worktrees": [{"origin_env_id": "node-b:linux", "project": "demo", "wt": sample_wt}],
        }
        yield {"type": "going-away", "reason": "shutdown"}

    monkeypatch.setattr(fleet_mirror_transport, "fleet_mirror_frames", _fake_mirror_frames)
    reason = loader._feed_once(source, 1)
    assert "going away" in reason
    assert loader.spawned_ssh is False
    assert loader._state[source.cache_key] == "ready"
    assert [r["id"] for r in loader._records[source.cache_key]] == ["wt-b1"]
    assert loader._records[source.cache_key][0]["raw"][RECEIVER_FIELD]["machine"] == "node-b-renamed"
    assert "ssh timeout" in str(loader._error[source.cache_key])


def test_loader_falls_back_to_direct_ssh_when_peer_unsubscribed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _remote_source()
    loader = _DummyLoader(source)
    monkeypatch.setattr(data_ssh, "_project", lambda: "demo")
    monkeypatch.setattr(resident_picker, "root_for", lambda _proj: tmp_path)

    def _empty_mirror_frames(
        _root: Path, _project: str, *, origin_env_id: str, alive: Any, startup_timeout: float
    ) -> Any:
        del origin_env_id, alive, startup_timeout
        yield {"type": "snapshot", "peers": [], "worktrees": []}

    monkeypatch.setattr(fleet_mirror_transport, "fleet_mirror_frames", _empty_mirror_frames)
    with pytest.raises(FeedUnavailable, match="fallback-ssh-invoked"):
        loader._feed_once(source, 1)
    assert loader.spawned_ssh is True


def test_loader_retains_direct_ssh_for_pwsh_all_platform_windows_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_cls: Any = data_ssh.Source
    win_source = source_cls(
        "win-box",
        "Win",
        ["ssh", "win-box", "agent-worktrees list"],
        local=False,
        alias="win-box",
        shell="pwsh",
    )
    assert (
        fleet_mirror_transport.origin_env_id_for_source(
            win_source, machine_ssh_kind=data_ssh.SOURCE_KIND_MACHINE_SSH
        )
        is None
    )
    loader = _DummyLoader(win_source)
    monkeypatch.setattr(data_ssh, "_project", lambda: "demo")
    monkeypatch.setattr(resident_picker, "root_for", lambda _proj: tmp_path)
    mirror_called = False

    def _should_not_call(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal mirror_called
        mirror_called = True
        return iter(())

    monkeypatch.setattr(fleet_mirror_transport, "fleet_mirror_frames", _should_not_call)
    with pytest.raises(FeedUnavailable, match="fallback-ssh-invoked"):
        loader._feed_once(win_source, 1)
    assert mirror_called is False
    assert loader.spawned_ssh is True


@pytest.mark.parametrize("exc", [OSError("missing token"), ValueError("oversized frame")])
def test_loader_falls_back_to_direct_ssh_on_mirror_io_or_framing_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: Exception
) -> None:
    source = _remote_source()
    loader = _DummyLoader(source)
    monkeypatch.setattr(data_ssh, "_project", lambda: "demo")
    monkeypatch.setattr(resident_picker, "root_for", lambda _proj: tmp_path)

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise exc

    monkeypatch.setattr(fleet_mirror_transport, "fleet_mirror_frames", _boom)
    with pytest.raises(FeedUnavailable, match="fallback-ssh-invoked"):
        loader._feed_once(source, 1)
    assert loader.spawned_ssh is True


def test_loader_retains_direct_ssh_when_mirror_rows_lack_reporting_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _remote_source()
    loader = _DummyLoader(source)
    monkeypatch.setattr(data_ssh, "_project", lambda: "demo")
    monkeypatch.setattr(resident_picker, "root_for", lambda _proj: tmp_path)

    def _bare_mirror_frames(
        _root: Path, _project: str, *, origin_env_id: str, alive: Any, startup_timeout: float
    ) -> Any:
        del origin_env_id, alive, startup_timeout
        yield {
            "type": "snapshot",
            "peers": [{"origin_env_id": "node-b:linux", "project": "demo", "conn_state": "live"}],
            "worktrees": [{"origin_env_id": "node-b:linux", "project": "demo", "wt": {"id": "wt-bare"}}],
        }

    monkeypatch.setattr(fleet_mirror_transport, "fleet_mirror_frames", _bare_mirror_frames)
    with pytest.raises(FeedUnavailable, match="fallback-ssh-invoked"):
        loader._feed_once(source, 1)
    assert loader.spawned_ssh is True


def test_loader_marks_retained_rows_stale_before_ssh_fallback_after_live_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _remote_source()
    observed_before_ssh: list[tuple[str, dict[str, Any]]] = []

    class _ObservingLoader(_DummyLoader):
        def _spawn_stream(self, _argv: list[str]) -> Any:
            self.spawned_ssh = True
            row = self._records[source.cache_key][0]
            observed_before_ssh.append((str(self._error[source.cache_key]), dict(row["raw"]["_availability"])))
            raise FeedUnavailable("ssh-stalled", retry=False)

    loader = _ObservingLoader(source)
    monkeypatch.setattr(data_ssh, "_project", lambda: "demo")
    monkeypatch.setattr(resident_picker, "root_for", lambda _proj: tmp_path)
    sample_wt = {
        "id": "wt-live-1",
        "branch": "worktree/wt-live-1",
        "path": "/srv/demo/wt-live-1",
        "repo": "demo",
        "machine": "node-b",
        "platform": "linux",
        "status": "active",
        "title": "Live worktree",
        "codename": "wt-live-1",
    }

    def _disconnect_after_live(
        _root: Path, _project: str, *, origin_env_id: str, alive: Any, startup_timeout: float
    ) -> Any:
        del origin_env_id, alive, startup_timeout
        yield {
            "type": "snapshot",
            "peers": [
                {
                    "origin_env_id": "node-b:linux",
                    "project": "demo",
                    "conn_state": "live",
                    "reporting_context": _sample_reporter(),
                }
            ],
            "worktrees": [{"origin_env_id": "node-b:linux", "project": "demo", "wt": sample_wt}],
        }
        raise FeedUnavailable("mirror heartbeat missed", connected=True)

    monkeypatch.setattr(fleet_mirror_transport, "fleet_mirror_frames", _disconnect_after_live)
    with pytest.raises(FeedUnavailable, match="ssh-stalled"):
        loader._feed_once(source, 1)
    assert loader.spawned_ssh is True
    assert len(observed_before_ssh) == 1
    err_text, avail = observed_before_ssh[0]
    assert "mirror heartbeat missed" in err_text
    assert avail["status"] == "stale"
    assert "mirror heartbeat missed" in avail["reason"]


def test_lazy_ping_consults_local_mirror_for_offline_peer_without_spawning_ssh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _remote_source()
    loaded_event = threading.Event()

    class _LazyAndFeedLoader(_DummyLoader, loader_lazy.LazyLoadMixin):
        def __init__(self, src: Any) -> None:
            super().__init__(src)
            self._sources = [src]
            self._pinged_only = {src.cache_key}
            self._procs_by_source: dict[str, Any] = {}
            self._procs_lock = threading.Lock()
            self._active_source = threading.local()
            self.ssh_ping_spawned = False

        def _spawn(self, _argv: list[str], _timeout: float) -> Any:
            self.ssh_ping_spawned = True
            raise AssertionError("SSH ping should not spawn for a mirrored peer")

        def _load_one(self, src: Any, gen: int) -> None:
            self._feed_once(src, gen)
            loaded_event.set()

    loader = _LazyAndFeedLoader(source)
    monkeypatch.setattr(data_ssh, "_project", lambda: "demo")
    monkeypatch.setattr(resident_picker, "root_for", lambda _proj: tmp_path)
    monkeypatch.setattr(resident_picker, "wait_for_local", lambda _proj, _cancel: True)
    monkeypatch.setattr(
        fleet_mirror_transport,
        "probe_mirror_peer",
        lambda _root, _proj, *, origin_env_id, timeout=0.5: {
            "origin_env_id": origin_env_id,
            "conn_state": "disconnected",
            "last_error": "host offline",
            "reporting_context": _sample_reporter(),
        },
    )

    sample_wt = {
        "id": "wt-cached-1",
        "branch": "worktree/wt-cached-1",
        "path": "/srv/demo/wt-cached-1",
        "repo": "demo",
        "machine": "node-b",
        "platform": "linux",
        "status": "active",
        "title": "Cached worktree",
        "codename": "wt-cached-1",
    }

    def _offline_cached_frames(
        _root: Path, _project: str, *, origin_env_id: str, alive: Any, startup_timeout: float
    ) -> Any:
        del origin_env_id, alive, startup_timeout
        yield {
            "type": "snapshot",
            "peers": [
                {
                    "origin_env_id": "node-b:linux",
                    "project": "demo",
                    "conn_state": "disconnected",
                    "last_error": "host offline",
                    "reporting_context": _sample_reporter(),
                }
            ],
            "worktrees": [{"origin_env_id": "node-b:linux", "project": "demo", "wt": sample_wt}],
        }
        yield {"type": "going-away", "reason": "done"}

    monkeypatch.setattr(fleet_mirror_transport, "fleet_mirror_frames", _offline_cached_frames)

    # 1. Lazy ping uses local mirror without spawning SSH and keeps the peer promotable.
    loader._ping_one(source, gen=1)
    assert loader.ssh_ping_spawned is False
    assert source.cache_key in loader._pinged_only
    assert loader._state[source.cache_key] == "ready"

    # 2. Navigating onto the tab promotes directly to the local mirror and surfaces cached stale rows.
    assert loader.ensure_loaded(source.key) is True
    assert loaded_event.wait(timeout=3.0)
    assert loader.spawned_ssh is False
    assert [r["id"] for r in loader._records[source.cache_key]] == ["wt-cached-1"]
    assert "host offline" in str(loader._error[source.cache_key])


def test_probe_mirror_peer_accepts_large_mirror_response_above_80kib(tmp_path: Path) -> None:
    from zdd import routing

    root = tmp_path / "monitor-large"
    root.mkdir(parents=True, exist_ok=True)
    (root / "status-monitor-control.token").write_text("tok-large\n", encoding="utf-8")

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = int(srv.getsockname()[1])
    routing.publish_active(root / "status-monitor-routing", bind="127.0.0.1", port=port, pid=os.getpid())

    # Build a ~100 KiB fleet-mirror-read payload (above 80 KiB health limit, within 256 KiB mirror limit).
    large_rows = [
        {"origin_env_id": "node-b:linux", "project": "demo", "wt": {"id": f"wt-{i}", "summary": "x" * 2000}}
        for i in range(48)
    ]
    mirror_reply = {
        "version": 1,
        "result": {
            "ok": True,
            "peers": [
                {
                    "origin_env_id": "node-b:linux",
                    "project": "demo",
                    "conn_state": "live",
                    "reporting_context": _sample_reporter(),
                }
            ],
            "worktrees": large_rows,
        },
    }
    encoded_reply = (json.dumps(mirror_reply) + "\n").encode("utf-8")
    assert 80 * 1024 < len(encoded_reply) < 256 * 1024

    def _serve() -> None:
        srv.settimeout(2.0)
        for _ in range(4):
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(2.0)
                raw = b""
                while b"\n" not in raw:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    raw += chunk
                if not raw:
                    continue
                req = json.loads(raw.decode("utf-8"))
                if req.get("action") == "health":
                    reply = {"version": 1, "result": {"status": "ready", "capabilities": ["fleet-mirror-v1"]}}
                    conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))
                elif req.get("action") == "fleet-mirror-read":
                    conn.sendall(encoded_reply)

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        peer = fleet_mirror_transport.probe_mirror_peer(
            root, "demo", origin_env_id="node-b:linux", timeout=2.0
        )
    finally:
        srv.close()
        thread.join(timeout=2.0)

    assert peer is not None
    assert peer["origin_env_id"] == "node-b:linux"


def test_fleet_mirror_transport_accepts_large_snapshot_over_256kib(tmp_path: Path) -> None:
    from zdd import routing

    root = tmp_path / "monitor-very-large"
    root.mkdir(parents=True, exist_ok=True)
    (root / "status-monitor-control.token").write_text("tok-very-large\n", encoding="utf-8")

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    port = int(srv.getsockname()[1])
    routing.publish_active(root / "status-monitor-routing", bind="127.0.0.1", port=port, pid=os.getpid())

    # Build a >300 KiB mirrored peer snapshot (above 256 KiB, within 16 MiB bound).
    large_rows = [
        {"origin_env_id": "node-b:linux", "project": "demo", "wt": {"id": f"wt-{i:04d}", "summary": "x" * 2400}}
        for i in range(140)
    ]
    peer_meta = {
        "origin_env_id": "node-b:linux",
        "project": "demo",
        "conn_state": "live",
        "reporting_context": _sample_reporter(),
    }
    read_reply = (
        json.dumps({"version": 1, "result": {"ok": True, "peers": [peer_meta], "worktrees": large_rows}}) + "\n"
    ).encode("utf-8")
    feed_snapshot = (
        json.dumps({"type": "snapshot", "contract_version": 1, "mirror_seq": 9, "peers": [peer_meta], "worktrees": large_rows}) + "\n"
    ).encode("utf-8")
    feed_bye = (json.dumps({"type": "going-away", "reason": "done"}) + "\n").encode("utf-8")
    assert len(read_reply) > 256 * 1024
    assert len(feed_snapshot) > 256 * 1024

    def _serve() -> None:
        srv.settimeout(3.0)
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(3.0)
                raw = b""
                while b"\n" not in raw:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    raw += chunk
                if not raw:
                    continue
                req = json.loads(raw.decode("utf-8"))
                action = req.get("action")
                if action == "health":
                    conn.sendall((json.dumps({"version": 1, "result": {"status": "ready", "capabilities": ["fleet-mirror-v1"]}}) + "\n").encode("utf-8"))
                elif action == "fleet-mirror-read":
                    conn.sendall(read_reply)
                elif action == "fleet-mirror-feed":
                    conn.sendall(feed_snapshot)
                    conn.sendall(feed_bye)

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        peer = fleet_mirror_transport.probe_mirror_peer(
            root, "demo", origin_env_id="node-b:linux", timeout=3.0
        )
        frames = list(
            fleet_mirror_transport.fleet_mirror_frames(
                root, "demo", origin_env_id="node-b:linux", alive=lambda: True, startup_timeout=3.0
            )
        )
    finally:
        srv.close()
        thread.join(timeout=3.0)

    assert peer is not None and peer["origin_env_id"] == "node-b:linux"
    assert len(frames) == 2
    assert frames[0]["type"] == "snapshot"
    assert len(frames[0]["worktrees"]) == 140


def test_fleet_mirror_frames_rejects_oversized_non_snapshot_frame(tmp_path: Path) -> None:
    oversized_heartbeat = {
        "type": "heartbeat",
        "contract_version": 1,
        "mirror_seq": 10,
        "pad": "z" * (270 * 1024),
    }
    root, _received, thread, srv = _start_mock_monitor(
        tmp_path,
        capabilities=["fleet-mirror-v1"],
        feed_frames=[oversized_heartbeat],
    )
    try:
        with pytest.raises(ValueError, match="frame bound"):
            list(
                fleet_mirror_transport.fleet_mirror_frames(
                    root, "demo", origin_env_id="node-b:linux", alive=lambda: True, startup_timeout=2.0
                )
            )
    finally:
        srv.close()
        thread.join(timeout=2.0)





