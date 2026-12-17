"""Tests for immediate live-session shutdown signaling and federation notification (Slice 1.4)."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from agent_bridge.app import create_app
from agent_bridge.federation_config import build_federation_auth_headers
from agent_bridge.models import ServiceConfig


def test_shutdown_live_session_emits_session_ended_notifies_federation_and_guards_pid(
    tmp_path: Any,
) -> None:
    token = "test-shutdown-tok"  # noqa: S105
    headers = build_federation_auth_headers(token)
    cfg = ServiceConfig(db_path=str(tmp_path / "bridge.db"))
    app = create_app(config=cfg, token=token)

    notified: list[dict[str, Any]] = []

    class _FakeSpoke:
        def notify_live_session_ended(self, session_id: str, **kwargs: Any) -> None:
            notified.append({"session_id": session_id, **kwargs})

    with TestClient(app) as client:
        app.state.federation_spoke = _FakeSpoke()
        reg = client.post(
            "/api/v1/live-sessions",
            headers=headers,
            json={
                "session_id": "live-s1",
                "worktree_id": "wt-instant",
                "machine": "host-a",
                "pid": 4242,
                "process_started_at": 1700000000.0,
            },
        )
        assert reg.status_code == 200

        # Ensure live event log exists before shutdown
        log = app.state.live_event_store.get_or_create("live-s1", worktree_id="wt-instant")
        log.append("user_message", {"content": "hi"})

        # Wrong PID must NOT terminate the live session or notify federation
        wrong = client.post(
            "/api/v1/live-sessions/live-s1/shutdown",
            headers=headers,
            json={"pid": 9999, "process_started_at": 1700000000.0, "reason": "stale"},
        )
        assert wrong.status_code == 200
        assert wrong.json()["ended"] is False
        assert notified == []
        assert client.get("/api/v1/live-sessions/live-s1", headers=headers).status_code == 200

        # Matching PID terminates immediately, appends terminal session_ended, and notifies spoke
        ok = client.post(
            "/api/v1/live-sessions/live-s1/shutdown",
            headers=headers,
            json={
                "pid": 4242,
                "process_started_at": 1700000000.0,
                "reason": "session_shutdown",
                "exit_code": 0,
                "source": "extension",
            },
        )
        assert ok.status_code == 200
        assert ok.json() == {"ok": True, "session_id": "live-s1", "ended": True}
        assert client.get("/api/v1/live-sessions/live-s1", headers=headers).status_code == 404
        events = log.get_events(after=0)
        assert events[-1].event == "session_ended"
        assert events[-1].data["reason"] == "session_shutdown"
        assert events[-1].data["exit_code"] == 0
        assert len(notified) == 1
        assert notified[0]["session_id"] == "live-s1"
        assert notified[0]["worktree_id"] == "wt-instant"
        assert notified[0]["seq"] == events[-1].id

        # Duplicate/idempotent shutdown is a safe no-op
        dup = client.post(
            "/api/v1/live-sessions/live-s1/shutdown",
            headers=headers,
            json={"reason": "duplicate"},
        )
        assert dup.status_code == 200
        assert dup.json()["ended"] is False
        assert len(notified) == 1


def test_shutdown_live_session_by_worktree_handle_from_pane_lifecycle(tmp_path: Any) -> None:
    import threading
    import time

    token = "test-pane-tok"  # noqa: S105
    headers = build_federation_auth_headers(token)
    cfg = ServiceConfig(db_path=str(tmp_path / "bridge.db"))
    app = create_app(config=cfg, token=token)

    notified: list[dict[str, Any]] = []

    class _FakeSpoke:
        def notify_live_session_ended(self, session_id: str, **kwargs: Any) -> None:
            notified.append({"session_id": session_id, **kwargs})

    wt_dir = tmp_path / "proj-a" / "wt-pane-9"
    wt_dir.mkdir(parents=True)
    other_dir = tmp_path / "proj-b" / "wt-pane-9"
    other_dir.mkdir(parents=True)

    with TestClient(app) as client:
        import os
        import subprocess
        import sys

        import psutil

        from agent_bridge.placement_locality import sync_resolver_locality

        def _dead_pid() -> int:
            proc = subprocess.Popen([sys.executable, "-c", "pass"])
            proc.wait(timeout=10)
            return proc.pid

        dead_pid_1 = _dead_pid()
        dead_pid_2 = _dead_pid()
        # Extension registers Date.now()/1000 - process.uptime(), which drifts from psutil.create_time()
        # by milliseconds/seconds; verify live CLIs with extension-style drifted start times stay intact.
        extension_style_live_start = float(psutil.Process(os.getpid()).create_time()) + 0.5

        app.state.federation_spoke = _FakeSpoke()
        local_machine = sync_resolver_locality(app.state.db, getattr(app.state, "resolver", None))

        # Register a remote CLI row with the exact same worktree_id and cwd (no mux venue).
        # Even after the local CLI deregisters, a local pane-exit notification must NEVER delete it.
        remote_reg = client.post(
            "/api/v1/live-sessions",
            headers=headers,
            json={
                "session_id": "remote-pane-row",
                "worktree_id": "wt-pane-9",
                "cwd": str(wt_dir),
                "machine": "remote-other-host",
                "pid": dead_pid_1,
                "process_started_at": 1700000100.0,
            },
        )
        assert remote_reg.status_code == 200
        remote_only = client.post(
            "/api/v1/live-sessions/wt-pane-9/shutdown",
            headers=headers,
            json={
                "worktree_id": "wt-pane-9",
                "worktree_path": str(wt_dir),
                "exit_code": 0,
                "reason": "pane_exited",
                "source": "pane_lifecycle",
                "pane_ended_at": time.time() + 10.0,
            },
        )
        assert remote_only.status_code == 200
        assert remote_only.json()["ended"] is False
        assert app.state.db.get_live_session("remote-pane-row") is not None

        # Register a still-running unrelated local CLI in the same worktree (venue=None, live PID).
        # After the exiting pane's CLI deregisters cleanly first, a subsequent pane_lifecycle
        # shutdown notification must leave the unrelated live local CLI completely untouched.
        unrelated_reg = client.post(
            "/api/v1/live-sessions",
            headers=headers,
            json={
                "session_id": "unrelated-live-cli",
                "worktree_id": "wt-pane-9",
                "cwd": str(wt_dir),
                "machine": local_machine,
                "pid": os.getpid(),
                "process_started_at": extension_style_live_start,
            },
        )
        assert unrelated_reg.status_code == 200
        unrelated_only = client.post(
            "/api/v1/live-sessions/wt-pane-9/shutdown",
            headers=headers,
            json={
                "worktree_id": "wt-pane-9",
                "worktree_path": str(wt_dir),
                "mux_session": "wt-pane-9",
                "exit_code": 0,
                "reason": "pane_exited",
                "source": "pane_lifecycle",
                "pane_ended_at": time.time() + 10.0,
            },
        )
        assert unrelated_only.status_code == 200
        assert unrelated_only.json()["ended"] is False
        assert app.state.db.get_live_session("unrelated-live-cli") is not None

        # Register a dead local session (simulating a crashed/SIGKILLed pane CLI) alongside the live one.
        reg = client.post(
            "/api/v1/live-sessions",
            headers=headers,
            json={
                "session_id": "live-pane-1",
                "worktree_id": "wt-pane-9",
                "cwd": str(wt_dir),
                "machine": local_machine,
                "pid": dead_pid_1,
                "process_started_at": 1700000100.0,
            },
        )
        assert reg.status_code == 200

        # A remote-venue registration on a different canonical mux_session_name is also rejected.
        venue_reg = client.post(
            "/api/v1/live-sessions",
            headers=headers,
            json={
                "session_id": "venue-pane-1",
                "worktree_id": "wt-venue-9",
                "cwd": str(wt_dir),
                "machine": "remote-venue-host",
                "pid": 7171,
                "process_started_at": 1700000100.0,
                "venue": {
                    "kind": "ssh",
                    "target": "remote-venue-host",
                    "mux_session_name": "wt-venue-9-real",
                },
            },
        )
        assert venue_reg.status_code == 200
        wrong_mux = client.post(
            "/api/v1/live-sessions/wt-venue-9/shutdown",
            headers=headers,
            json={
                "worktree_id": "wt-venue-9",
                "machine": "remote-venue-host",
                "worktree_path": str(wt_dir),
                "mux_session": "wt-venue-9-other",
                "exit_code": 0,
                "reason": "pane_exited",
                "source": "pane_lifecycle",
                "pane_ended_at": time.time() + 10.0,
            },
        )
        assert wrong_mux.status_code == 200
        assert wrong_mux.json()["ended"] is False

        # Cross-project worktree_path mismatch must NOT touch proj-a's live session.
        cross = client.post(
            "/api/v1/live-sessions/wt-pane-9/shutdown",
            headers=headers,
            json={
                "worktree_id": "wt-pane-9",
                "worktree_path": str(other_dir),
                "exit_code": 0,
                "reason": "pane_exited",
                "source": "pane_lifecycle",
                "pane_ended_at": time.time() + 10.0,
            },
        )
        assert cross.status_code == 200
        assert cross.json()["ended"] is False

        # Delayed pane_ended_at predating registration must NOT touch replacement session.
        delayed = client.post(
            "/api/v1/live-sessions/wt-pane-9/shutdown",
            headers=headers,
            json={
                "worktree_id": "wt-pane-9",
                "worktree_path": str(wt_dir),
                "exit_code": 0,
                "reason": "pane_exited",
                "source": "pane_lifecycle",
                "pane_ended_at": 100.0,
            },
        )
        assert delayed.status_code == 200
        assert delayed.json()["ended"] is False

        # Active SSE stream receives session_ended and reaches EOF cleanly.
        sse_chunks: list[str] = []

        def _read_sse() -> None:
            with client.stream(
                "GET", "/api/v1/live-sessions/live-pane-1/events", headers=headers
            ) as stream:
                for chunk in stream.iter_text():
                    sse_chunks.append(chunk)

        t = threading.Thread(target=_read_sse)
        t.start()
        time.sleep(0.15)

        resp = client.post(
            "/api/v1/live-sessions/wt-pane-9/shutdown",
            headers=headers,
            json={
                "worktree_id": "wt-pane-9",
                "worktree_path": str(wt_dir),
                "mux_session": "wt-pane-9-real",
                "exit_code": 130,
                "reason": "pane_exited",
                "source": "pane_lifecycle",
                "pane_ended_at": time.time() + 10.0,
            },
        )
        assert resp.status_code == 200
        assert resp.json() == {"ok": True, "session_id": "live-pane-1", "ended": True}
        t.join(timeout=5.0)
        assert not t.is_alive()
        assert "event: session_ended" in "".join(sse_chunks)
        assert len(notified) == 1
        assert notified[0]["session_id"] == "live-pane-1"
        assert notified[0]["exit_code"] == 130
        assert notified[0]["source"] == "pane_lifecycle"
        # Remote row and unrelated live local CLI must remain untouched after dead pane shutdown.
        assert app.state.db.get_live_session("remote-pane-row") is not None
        assert app.state.db.get_live_session("unrelated-live-cli") is not None

        # Implicit-local pane shutdown must match a dead local row stored under the OS hostname
        # even when the resolver advertises a different logical machine key.
        import socket
        from types import SimpleNamespace

        os_host = socket.gethostname()
        app.state.resolver = SimpleNamespace(
            _local_machine=SimpleNamespace(key="logical-workstation-key"),
            machines={
                "logical-workstation-key": SimpleNamespace(key="logical-workstation-key"),
                "remote-other-host": SimpleNamespace(key="remote-other-host"),
            },
        )
        alias_dir = tmp_path / "proj-alias" / "wt-alias-1"
        alias_dir.mkdir(parents=True)
        alias_reg = client.post(
            "/api/v1/live-sessions",
            headers=headers,
            json={
                "session_id": "live-os-alias",
                "worktree_id": "wt-alias-1",
                "cwd": str(alias_dir),
                "machine": os_host,
                "pid": dead_pid_2,
                "process_started_at": 1700000200.0,
            },
        )
        assert alias_reg.status_code == 200
        alias_resp = client.post(
            "/api/v1/live-sessions/wt-alias-1/shutdown",
            headers=headers,
            json={
                "worktree_id": "wt-alias-1",
                "worktree_path": str(alias_dir),
                "exit_code": 0,
                "reason": "pane_exited",
                "source": "pane_lifecycle",
                "pane_ended_at": time.time() + 10.0,
            },
        )
        assert alias_resp.status_code == 200
        assert alias_resp.json() == {"ok": True, "session_id": "live-os-alias", "ended": True}

        # Windows branch regression: when db_core.local_pid_alive returns None (Windows),
        # _is_local_process_exited must still reap an exited CLI via psutil while leaving
        # a live unrelated CLI untouched.
        from unittest.mock import patch

        win_dir = tmp_path / "proj-win" / "wt-win-1"
        win_dir.mkdir(parents=True)
        win_dead_pid = _dead_pid()
        win_reg = client.post(
            "/api/v1/live-sessions",
            headers=headers,
            json={
                "session_id": "live-win-crashed",
                "worktree_id": "wt-win-1",
                "cwd": str(win_dir),
                "machine": os_host,
                "pid": win_dead_pid,
                "process_started_at": 1700000300.0,
            },
        )
        assert win_reg.status_code == 200
        win_live_reg = client.post(
            "/api/v1/live-sessions",
            headers=headers,
            json={
                "session_id": "live-win-running",
                "worktree_id": "wt-win-1",
                "cwd": str(win_dir),
                "machine": os_host,
                "pid": os.getpid(),
                "process_started_at": extension_style_live_start,
            },
        )
        assert win_live_reg.status_code == 200
        with patch("agent_bridge.db_core.local_pid_alive", return_value=None):
            win_resp = client.post(
                "/api/v1/live-sessions/wt-win-1/shutdown",
                headers=headers,
                json={
                    "worktree_id": "wt-win-1",
                    "worktree_path": str(win_dir),
                    "exit_code": 1,
                    "reason": "pane_exited",
                    "source": "pane_lifecycle",
                    "pane_ended_at": time.time() + 10.0,
                },
            )
        assert win_resp.status_code == 200
        assert win_resp.json() == {"ok": True, "session_id": "live-win-crashed", "ended": True}
        assert app.state.db.get_live_session("live-win-running") is not None
