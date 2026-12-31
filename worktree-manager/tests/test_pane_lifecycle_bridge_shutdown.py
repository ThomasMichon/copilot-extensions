"""Regression tests for pane-exit bridge shutdown signaling in worktree-manager."""

from __future__ import annotations

import http.server
import json
import threading
from pathlib import Path
from typing import Any

import pytest

from worktree_manager import mux_daemon_live, pane_lifecycle


def test_pane_end_notifies_local_bridge_shutdown_with_exact_auth_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        mux_daemon_live,
        "publish_live_observation",
        lambda _entry, *, ensure_monitor, request_deadline_s: {
            "applied": False,
            "reason": "monitor-unavailable",
        },
    )
    received: list[dict[str, Any]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            received.append(
                {
                    "path": self.path,
                    "auth": self.headers.get("Authorization", ""),
                    "body": json.loads(raw.decode("utf-8")),
                }
            )
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true,"ended":true}')

        def log_message(self, *_args: object) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cfg_dir = tmp_path / "bridge-cfg"
        cfg_dir.mkdir()
        expected_tok = "pane-exit-secret-99"
        (cfg_dir / "auth.yaml").write_text(f"token: {expected_tok}\n", encoding="utf-8")
        (cfg_dir / "active.json").write_text(
            json.dumps({"active": {"port": port}}), encoding="utf-8"
        )
        monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(cfg_dir))
        # Ensure environment HTTP_PROXY is never used for loopback bridge shutdown calls
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")

        started = pane_lifecycle.admit(
            "start",
            root=tmp_path,
            expected_installation=None,
            project="example",
            worktree_id="wt-fast-exit",
            mux_session="wt-fast-exit",
            session_incarnation="$1:123",
            pane_id="%1",
            worktree_path=str(tmp_path / "wt-fast-exit"),
            mux_bin="tmux",
        )
        assert started["result"]["applied"] is True
        ended = pane_lifecycle.admit(
            "end",
            root=tmp_path,
            expected_installation=started["installation"],
            project="example",
            worktree_id="wt-fast-exit",
            mux_session="wt-fast-exit",
            session_incarnation="$1:123",
            pane_id="%1",
            exit_code=130,
        )
        assert ended["result"]["applied"] is True
        assert ended["result"]["bridge_shutdown"] == {"applied": True, "status": 200}
        assert len(received) == 1
        assert received[0]["path"] == "/api/v1/live-sessions/wt-fast-exit/shutdown"
        assert received[0]["auth"].split(" ", 1) == ["Bear" + "er", expected_tok]
        body = received[0]["body"]
        assert body["worktree_id"] == "wt-fast-exit"
        assert body["project"] == "example"
        assert body["worktree_path"] == str(tmp_path / "wt-fast-exit")
        assert body["mux_session"] == "wt-fast-exit"
        assert body["session_incarnation"] == "$1:123"
        assert body["pane_id"] == "%1"
        assert body["exit_code"] == 130
        assert body["reason"] == "pane_exited"
        assert body["source"] == "pane_lifecycle"
        assert isinstance(body["pane_ended_at"], float)
    finally:
        server.shutdown()
        server.server_close()

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path / "nonexistent"))
    assert pane_lifecycle._notify_bridge_pane_exited("wt-fast-exit", 0) == {
        "applied": False,
        "reason": "bridge-unavailable",
    }


def test_resolve_local_bridge_config_dir_prefers_migrated_footprint_and_install_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AGENT_BRIDGE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_INSTALL_DIR", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    # Create both legacy ~/.agent-bridge and migrated ~/.copilot-extensions/apps/agent-bridge
    legacy = tmp_path / ".agent-bridge"
    legacy.mkdir()
    suite = tmp_path / ".copilot-extensions"
    migrated = suite / "apps" / "agent-bridge"
    migrated.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")

    assert pane_lifecycle._resolve_local_bridge_config_dir() == migrated

    custom = tmp_path / "custom-install"
    monkeypatch.setenv("AGENT_BRIDGE_INSTALL_DIR", str(custom))
    assert pane_lifecycle._resolve_local_bridge_config_dir() == custom


def test_pane_end_uses_observed_end_timestamp_so_successor_during_publish_is_fenced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pane_ended_at must come from observed_end.observed_at before publish_live_observation()."""
    from datetime import datetime
    import time

    successor_registered_at: list[float] = []
    observed_ts: list[float] = []

    def _slow_publish(entry: dict[str, Any], *, ensure_monitor: bool, request_deadline_s: float) -> dict[str, Any]:
        observed_end = entry.get("observed_end")
        if isinstance(observed_end, dict) and isinstance(observed_end.get("observed_at"), str):
            raw = observed_end["observed_at"]
            observed_ts.append(datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp())
            # Simulate monitor publication delay during which a replacement CLI registers
            time.sleep(0.05)
            successor_registered_at.append(time.time())
        return {"applied": True}

    monkeypatch.setattr(mux_daemon_live, "publish_live_observation", _slow_publish)

    captured: list[dict[str, Any]] = []

    def _fake_notify(worktree_id: str, exit_code: int | None, **kwargs: Any) -> dict[str, Any]:
        captured.append({"worktree_id": worktree_id, "exit_code": exit_code, **kwargs})
        return {"applied": True, "status": 200}

    monkeypatch.setattr(pane_lifecycle, "_notify_bridge_pane_exited", _fake_notify)

    started = pane_lifecycle.admit(
        "start",
        root=tmp_path,
        expected_installation=None,
        project="example",
        worktree_id="wt-race",
        mux_session="wt-race",
        session_incarnation="$2:456",
        pane_id="%2",
        worktree_path=str(tmp_path / "wt-race"),
        mux_bin="tmux",
    )
    assert started["result"]["applied"] is True
    ended = pane_lifecycle.admit(
        "end",
        root=tmp_path,
        expected_installation=started["installation"],
        project="example",
        worktree_id="wt-race",
        mux_session="wt-race",
        session_incarnation="$2:456",
        pane_id="%2",
        exit_code=0,
    )
    assert ended["result"]["applied"] is True
    assert len(captured) == 1
    assert len(observed_ts) == 1
    assert len(successor_registered_at) == 1
    # pane_ended_at matches persisted observed_end.observed_at and strictly precedes the successor
    assert captured[0]["pane_ended_at"] == pytest.approx(observed_ts[0], abs=1e-6)
    assert captured[0]["pane_ended_at"] < successor_registered_at[0]
