"""Tests for the DB-first fleet mirror store and control-plane push feed."""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees.fleet_mirror import (
    FleetMirrorError,
    FleetMirrorStore,
    MirrorResyncRequired,
)
from agent_worktrees.fleet_mirror_transport import (
    APPLY_ACTION,
    CAPABILITY,
    FEED_ACTION,
    READ_ACTION,
    FleetMirrorRuntime,
)
from agent_worktrees.status_monitor_cutover import ControlServer
from agent_worktrees.worktrees_feed import publication_frames


def _sample_row(
    wid: str,
    *,
    machine: str = "peer-box",
    environment: str = "linux",
    summary: str = "idle",
    follow_up: bool = False,
) -> dict[str, Any]:
    return {
        "id": wid,
        "branch": f"worktree/{wid}",
        "path": f"/srv/worktrees/demo/{wid}",
        "repo": "demo",
        "machine": machine,
        "platform": "linux" if environment == "linux" else environment,
        "machine_identity_version": 1,
        "environment": environment,
        "execution_machine": machine,
        "status": "active",
        "title": f"Worktree {wid}",
        "codename": wid,
        "follow_up": follow_up,
        "summary": summary,
    }


def _send_control(port: int, token: str, action: str, payload: dict[str, Any]) -> dict[str, Any]:
    body = (
        json.dumps({"version": 1, "token": token, "action": action, "payload": payload}, separators=(",", ":"))
        + "\n"
    ).encode("utf-8")
    with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
        sock.sendall(body)
        data = b""
        while not data.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    return json.loads(data.decode("utf-8"))["result"]


def test_snapshot_read_and_cursor_persistence(tmp_path: Path) -> None:
    db = tmp_path / "worktrees-fleet-mirror.sqlite3"
    store = FleetMirrorStore(db, now=lambda: 1000.0)

    seq1 = store.apply_snapshot(
        "peer-a:linux",
        "demo",
        generation="gen-1",
        revision=5,
        observed_at=995.0,
        rows=[_sample_row("wt-1", summary="building"), _sample_row("wt-2", follow_up=True)],
    )
    assert seq1 == 1

    # Fresh store instance against the same SQLite DB preserves cursor and rows.
    reopened = FleetMirrorStore(db)
    cur = reopened.cursor("peer-a:linux", "demo")
    assert cur is not None
    assert cur["origin_generation"] == "gen-1"
    assert cur["origin_revision"] == 5
    assert cur["conn_state"] == "live"
    assert cur["row_count"] == 2

    fleet = reopened.read_fleet(project="demo", origin_env_id="peer-a:linux")
    assert fleet["mirror_seq"] == 1
    assert len(fleet["peers"]) == 1
    assert [item["wt"]["id"] for item in fleet["worktrees"]] == ["wt-1", "wt-2"]
    assert fleet["worktrees"][0]["wt"]["summary"] == "building"
    assert fleet["worktrees"][1]["wt"]["follow_up"] is True


def test_delta_upserts_deletes_and_resync_guard(tmp_path: Path) -> None:
    store = FleetMirrorStore(tmp_path / "mirror.sqlite3", now=lambda: 2000.0)
    store.apply_snapshot(
        "peer-a:linux",
        "demo",
        generation="gen-1",
        revision=10,
        observed_at=1990.0,
        rows=[_sample_row("wt-1", summary="v1"), _sample_row("wt-2", summary="old")],
    )

    seq2 = store.apply_delta(
        "peer-a:linux",
        "demo",
        generation="gen-1",
        base_revision=10,
        revision=11,
        observed_at=1999.0,
        upserts=[_sample_row("wt-1", summary="v2"), _sample_row("wt-3", summary="new")],
        deletes=["wt-2"],
    )
    assert seq2 == 2
    fleet = store.read_fleet()
    assert [item["wt"]["id"] for item in fleet["worktrees"]] == ["wt-1", "wt-3"]
    assert fleet["worktrees"][0]["wt"]["summary"] == "v2"
    assert fleet["peers"][0]["row_count"] == 2

    # Generation mismatch must raise MirrorResyncRequired without altering stored state.
    with pytest.raises(MirrorResyncRequired):
        store.apply_delta(
            "peer-a:linux",
            "demo",
            generation="gen-2",
            base_revision=11,
            revision=12,
            observed_at=2001.0,
            upserts=[_sample_row("wt-9")],
        )
    # Cursor gap must also raise MirrorResyncRequired.
    with pytest.raises(MirrorResyncRequired):
        store.apply_delta(
            "peer-a:linux",
            "demo",
            generation="gen-1",
            base_revision=12,
            revision=13,
            observed_at=2002.0,
            deletes=["wt-1"],
        )
    assert [item["wt"]["id"] for item in store.read_fleet()["worktrees"]] == ["wt-1", "wt-3"]


def test_apply_feed_transaction_matches_worktrees_feed_frames(tmp_path: Path) -> None:
    store = FleetMirrorStore(tmp_path / "mirror.sqlite3", now=lambda: 3000.0)

    pub1 = {
        "contract_version": 1,
        "projection": {"schema_version": 1, "generation": "gen-feed", "revision": 1, "observed_at": 2990.0},
        "worktrees": [_sample_row("wt-a", summary="start"), _sample_row("wt-b", summary="keep")],
    }
    frames1 = list(publication_frames(pub1, previous=None))
    seq1 = store.apply_feed_transaction("peer-b:wsl", "demo", frames1)
    assert seq1 == 1
    assert [w["wt"]["id"] for w in store.read_fleet()["worktrees"]] == ["wt-a", "wt-b"]

    pub2 = {
        "contract_version": 1,
        "projection": {"schema_version": 1, "generation": "gen-feed", "revision": 2, "observed_at": 2999.0},
        "worktrees": [_sample_row("wt-a", summary="updated"), _sample_row("wt-c", summary="added")],
    }
    frames2 = list(publication_frames(pub2, previous=pub1))
    seq2 = store.apply_feed_transaction("peer-b:wsl", "demo", frames2)
    assert seq2 == 2
    fleet = store.read_fleet(origin_env_id="peer-b:wsl")
    assert [(w["wt"]["id"], w["wt"]["summary"]) for w in fleet["worktrees"]] == [
        ("wt-a", "updated"),
        ("wt-c", "added"),
    ]
    assert fleet["peers"][0]["origin_revision"] == 2


def test_disconnect_retains_last_good_rows_and_isolates_peers(tmp_path: Path) -> None:
    store = FleetMirrorStore(tmp_path / "mirror.sqlite3", now=lambda: 4000.0)
    store.apply_snapshot(
        "peer-a:linux", "demo", generation="g1", revision=3, observed_at=3990.0, rows=[_sample_row("wt-1")]
    )
    store.apply_snapshot(
        "peer-b:windows",
        "demo",
        generation="g2",
        revision=7,
        observed_at=3995.0,
        rows=[_sample_row("wt-2", machine="peer-b", environment="windows")],
    )

    store.set_connection_state("peer-a:linux", "demo", "disconnected", error="ssh channel closed")
    fleet = store.read_fleet()
    peers = {p["origin_env_id"]: p for p in fleet["peers"]}
    assert peers["peer-a:linux"]["conn_state"] == "disconnected"
    assert peers["peer-a:linux"]["last_error"] == "ssh channel closed"
    assert peers["peer-a:linux"]["row_count"] == 1
    assert peers["peer-b:windows"]["conn_state"] == "live"
    assert len(fleet["worktrees"]) == 2

    # Unreachable peer never seen live still gets a visible status row.
    store.set_connection_state("peer-c:linux", "demo", "stale", error="timeout")
    assert store.cursor("peer-c:linux", "demo")["conn_state"] == "stale"

    store.remove_peer("peer-a:linux", "demo")
    remaining = store.read_fleet()
    assert {p["origin_env_id"] for p in remaining["peers"]} == {"peer-b:windows", "peer-c:linux"}
    assert [w["wt"]["id"] for w in remaining["worktrees"]] == ["wt-2"]


def test_validation_rejects_bad_origin_and_undeclared_row_fields(tmp_path: Path) -> None:
    store = FleetMirrorStore(tmp_path / "mirror.sqlite3")
    with pytest.raises(FleetMirrorError):
        store.apply_snapshot("../escape", "demo", generation="g1", revision=1, observed_at=1.0, rows=[])
    with pytest.raises(FleetMirrorError):
        store.apply_snapshot(
            "peer-a:linux",
            "demo",
            generation="g1",
            revision=1,
            observed_at=1.0,
            rows=[{**_sample_row("wt-1"), "unknown_field": "bad"}],
        )


def test_control_server_read_apply_and_reactive_feed_wakeup(tmp_path: Path) -> None:
    runtime = FleetMirrorRuntime(tmp_path / "worktrees-fleet-mirror.sqlite3")
    runtime.activate()
    token = "test-fleet-token"
    server = ControlServer(
        lambda action, payload: runtime.handle(action, payload),
        port=0,
        token=token,
        stream_handle=lambda action, payload, disconnected: runtime.stream(payload, disconnected),
    )
    server.start()
    try:
        empty = _send_control(server.port, token, READ_ACTION, {"contract_version": 1})
        assert empty["ok"] is True
        assert empty["capability"] == CAPABILITY
        assert empty["mirror_seq"] == 0

        received: list[dict[str, Any]] = []
        ready = threading.Event()

        def _subscribe() -> None:
            req = (
                json.dumps(
                    {
                        "version": 1,
                        "token": token,
                        "action": FEED_ACTION,
                        "payload": {"contract_version": 1, "project": "demo"},
                    },
                    separators=(",", ":"),
                )
                + "\n"
            ).encode("utf-8")
            with socket.create_connection(("127.0.0.1", server.port), timeout=5.0) as sock:
                sock.sendall(req)
                buf = b""
                while len(received) < 3:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, _, buf = buf.partition(b"\n")
                        frame = json.loads(line.decode("utf-8"))
                        if frame.get("type") == "heartbeat":
                            continue
                        received.append(frame)
                        if len(received) == 1:
                            ready.set()
                        if frame.get("type") == "going-away":
                            return

        thread = threading.Thread(target=_subscribe, daemon=True)
        thread.start()
        assert ready.wait(timeout=3.0)
        assert received[0]["type"] == "snapshot"
        assert received[0]["mirror_seq"] == 0

        t0 = time.monotonic()
        applied = _send_control(
            server.port,
            token,
            APPLY_ACTION,
            {
                "contract_version": 1,
                "op": "snapshot",
                "origin_env_id": "peer-live:linux",
                "project": "demo",
                "generation": "g-live",
                "revision": 4,
                "observed_at": 5000.0,
                "rows": [_sample_row("wt-push", summary="pushed")],
            },
        )
        assert applied == {"ok": True, "contract_version": 1, "mirror_seq": 1}

        # Close admission so the subscriber receives going-away and exits cleanly.
        deadline = time.monotonic() + 3.0
        while len(received) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        wakeup_elapsed = time.monotonic() - t0
        assert len(received) >= 2
        assert wakeup_elapsed < 1.5
        assert received[1]["type"] == "snapshot"
        assert received[1]["mirror_seq"] == 1
        assert received[1]["worktrees"][0]["wt"]["id"] == "wt-push"

        runtime.close("draining")
        thread.join(timeout=3.0)
        assert not thread.is_alive()
        assert any(f.get("type") == "going-away" and f.get("reason") == "draining" for f in received)
    finally:
        server.close()
