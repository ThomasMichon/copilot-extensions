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
        app.state.federation_spoke = _FakeSpoke()
        reg = client.post(
            "/api/v1/live-sessions",
            headers=headers,
            json={
                "session_id": "live-pane-1",
                "worktree_id": "wt-pane-9",
                "cwd": str(wt_dir),
                "machine": "host-a",
                "pid": 5151,
                "process_started_at": 1700000100.0,
                "venue": {
                    "kind": "ssh",
                    "target": "host-a",
                    "mux_session_name": "wt-pane-9-real",
                },
            },
        )
        assert reg.status_code == 200

        # Different canonical mux_session_name must NOT touch the registered session.
        wrong_mux = client.post(
            "/api/v1/live-sessions/wt-pane-9/shutdown",
            headers=headers,
            json={
                "worktree_id": "wt-pane-9",
                "worktree_path": str(wt_dir),
                "mux_session": "wt-pane-9-other",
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
