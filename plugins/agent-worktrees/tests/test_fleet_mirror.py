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
    MirrorOwnershipSuperseded,
    MirrorResyncRequired,
)
from agent_worktrees.fleet_mirror_transport import (
    APPLY_ACTION,
    CAPABILITY,
    FEED_ACTION,
    FRAME_BYTES,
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
    envelope = json.loads(data.decode("utf-8"))
    assert isinstance(envelope, dict)
    result = envelope.get("result")
    assert isinstance(result, dict)
    return result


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


def test_apply_feed_transaction_v1_interoperability_and_v2_rejection(tmp_path: Path) -> None:
    store = FleetMirrorStore(tmp_path / "mirror.sqlite3", now=lambda: 3000.0)

    pub1 = {
        "contract_version": 1,
        "projection": {"schema_version": 1, "generation": "gen-feed", "revision": 1, "observed_at": 2990.0},
        "worktrees": [_sample_row("wt-a", summary="start"), _sample_row("wt-b", summary="keep")],
    }
    frames1 = list(publication_frames(pub1, previous=None))
    assert store.apply_feed_transaction("peer-b:wsl", "demo", frames1) == 1
    assert [w["wt"]["id"] for w in store.read_fleet()["worktrees"]] == ["wt-a", "wt-b"]

    pub2 = {
        "contract_version": 1,
        "projection": {"schema_version": 1, "generation": "gen-feed", "revision": 2, "observed_at": 2999.0},
        "worktrees": [_sample_row("wt-a", summary="updated"), _sample_row("wt-c", summary="added")],
    }
    frames2 = list(publication_frames(pub2, previous=pub1))
    assert store.apply_feed_transaction("peer-b:wsl", "demo", frames2) == 2
    fleet = store.read_fleet(origin_env_id="peer-b:wsl")
    assert [(w["wt"]["id"], w["wt"]["summary"]) for w in fleet["worktrees"]] == [
        ("wt-a", "updated"),
        ("wt-c", "added"),
    ]
    assert fleet["peers"][0]["origin_revision"] == 2

    # Negotiated v2 publication frames must fail explicitly with unsupported-contract.
    pub_v2 = {
        "contract_version": 2,
        "project": "demo",
        "projection": {"schema_version": 1, "generation": "gen-v2", "revision": 1, "observed_at": 3005.0},
        "worktrees": [{**_sample_row("wt-v2"), "semantic_revision": 1}],
        "observations": [{"id": "wt-v2", "facts": {}}],
    }
    frames_v2 = list(publication_frames(pub_v2, previous=None))
    with pytest.raises(FleetMirrorError) as exc_info:
        store.apply_feed_transaction("peer-v2:linux", "demo", frames_v2)
    assert exc_info.value.code == "unsupported-contract"
    assert store.cursor("peer-v2:linux", "demo") is None


def test_incomplete_feed_transactions_leave_last_good_roster_unchanged(tmp_path: Path) -> None:
    store = FleetMirrorStore(tmp_path / "mirror.sqlite3", now=lambda: 3100.0)
    pub1 = {
        "contract_version": 1,
        "projection": {"schema_version": 1, "generation": "gen-1", "revision": 1, "observed_at": 3090.0},
        "worktrees": [_sample_row("wt-1", summary="good-1"), _sample_row("wt-2", summary="good-2")],
    }
    store.apply_feed_transaction("peer-a:linux", "demo", list(publication_frames(pub1, previous=None)))

    # Truncated begin transaction advertising 2 rows but supplying only 1 must fail without replacing rows.
    pub_bad = {
        "contract_version": 1,
        "projection": {"schema_version": 1, "generation": "gen-1", "revision": 2, "observed_at": 3095.0},
        "worktrees": [_sample_row("wt-1", summary="new-1"), _sample_row("wt-3", summary="new-3")],
    }
    truncated_begin = list(publication_frames(pub_bad, previous=None))
    truncated_begin.pop(2)  # drop wt-3 worktree frame
    with pytest.raises(FleetMirrorError, match="incomplete snapshot"):
        store.apply_feed_transaction("peer-a:linux", "demo", truncated_begin)

    # Delta with missing delete (resulting count != selected_count) must roll back cleanly.
    truncated_delta = list(publication_frames(pub_bad, previous=pub1))
    truncated_delta = [f for f in truncated_delta if f.get("type") != "delete"]
    with pytest.raises(FleetMirrorError, match="incomplete delta"):
        store.apply_feed_transaction("peer-a:linux", "demo", truncated_delta)

    # Tail projection mismatch must also be rejected.
    bad_tail = list(publication_frames(pub_bad, previous=pub1))
    bad_tail[-1] = {
        **bad_tail[-1],
        "projection": {**bad_tail[-1]["projection"], "generation": "wrong-gen"},
    }
    with pytest.raises(FleetMirrorError, match="tail projection"):
        store.apply_feed_transaction("peer-a:linux", "demo", bad_tail)

    cur = store.cursor("peer-a:linux", "demo")
    assert cur is not None
    assert cur["origin_revision"] == 1
    assert [(w["wt"]["id"], w["wt"]["summary"]) for w in store.read_fleet()["worktrees"]] == [
        ("wt-1", "good-1"),
        ("wt-2", "good-2"),
    ]


def test_overlapping_resident_handover_fences_predecessor_writes(tmp_path: Path) -> None:
    db = tmp_path / "worktrees-fleet-mirror.sqlite3"
    pred_elected = True
    pred = FleetMirrorRuntime(db, read_elected=lambda: pred_elected)
    pred.activate(generation="gen-old", authority_check=lambda: pred_elected)
    pred.store.apply_snapshot(
        "peer-a:linux", "demo", generation="p1", revision=1, observed_at=100.0, rows=[_sample_row("wt-1")]
    )

    # Incoming successor claims elected ownership on the shared SQLite mirror before predecessor drains.
    succ = FleetMirrorRuntime(db, read_elected=lambda: True)
    succ.activate(generation="gen-new", authority_check=lambda: True)
    succ.store.apply_snapshot(
        "peer-a:linux", "demo", generation="p1", revision=2, observed_at=105.0, rows=[_sample_row("wt-new")]
    )

    # Even if the predecessor's local flag has not closed yet, its write/remove must be fenced at the DB.
    with pytest.raises(MirrorOwnershipSuperseded):
        pred.store.apply_snapshot(
            "peer-a:linux", "demo", generation="p1", revision=3, observed_at=110.0, rows=[_sample_row("wt-stale")]
        )
    with pytest.raises(MirrorOwnershipSuperseded):
        pred.store.remove_peer("peer-a:linux", "demo")

    # Control-plane handle also returns superseded and leaves successor data untouched.
    resp = pred.handle(
        APPLY_ACTION,
        {"contract_version": 1, "op": "remove_peer", "origin_env_id": "peer-a:linux", "project": "demo"},
    )
    assert resp["ok"] is False
    assert resp["error"]["code"] == "superseded"

    fleet = succ.store.read_fleet()
    assert [w["wt"]["id"] for w in fleet["worktrees"]] == ["wt-new"]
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

    store.set_connection_state("peer-c:linux", "demo", "stale", error="timeout")
    peer_c = store.cursor("peer-c:linux", "demo")
    assert peer_c is not None
    assert peer_c["conn_state"] == "stale"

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


def test_chunked_large_roster_exceeding_control_frame_limit(tmp_path: Path) -> None:
    runtime = FleetMirrorRuntime(tmp_path / "worktrees-fleet-mirror.sqlite3")
    runtime.activate(generation="gen-chunk")
    token = "test-chunk-token"
    server = ControlServer(
        lambda action, payload: runtime.handle(action, payload),
        port=0,
        token=token,
    )
    server.start()
    try:
        # Build a roster whose single-request JSON size exceeds the 256-KiB control frame cap.
        rows = [
            _sample_row(f"wt-{idx:03d}", summary=("x" * 2000))
            for idx in range(180)
        ]
        total_bytes = len(json.dumps(rows).encode("utf-8"))
        assert total_bytes > FRAME_BYTES

        stage_id = "stage-large-001"
        begin_resp = _send_control(
            server.port,
            token,
            APPLY_ACTION,
            {
                "contract_version": 1,
                "op": "snapshot_begin",
                "stage_id": stage_id,
                "origin_env_id": "peer-large:linux",
                "project": "demo",
                "generation": "g-large",
                "revision": 9,
                "observed_at": 6000.0,
                "expected_count": len(rows),
            },
        )
        assert begin_resp == {"ok": True, "contract_version": 1, "stage_id": stage_id}

        # Prior to commit, live fleet remains empty (atomic staging).
        assert _send_control(server.port, token, READ_ACTION, {"contract_version": 1})["worktrees"] == []

        chunk_size = 30
        for start in range(0, len(rows), chunk_size):
            chunk = rows[start : start + chunk_size]
            chunk_resp = _send_control(
                server.port,
                token,
                APPLY_ACTION,
                {
                    "contract_version": 1,
                    "op": "snapshot_chunk",
                    "stage_id": stage_id,
                    "rows": chunk,
                },
            )
            assert chunk_resp["ok"] is True
            assert chunk_resp["staged_count"] == start + len(chunk)

        commit_resp = _send_control(
            server.port,
            token,
            APPLY_ACTION,
            {"contract_version": 1, "op": "snapshot_commit", "stage_id": stage_id},
        )
        assert commit_resp == {"ok": True, "contract_version": 1, "mirror_seq": 1}

        # Verify committed roster is intact via store (response JSON itself is larger than one line).
        fleet = runtime.store.read_fleet(origin_env_id="peer-large:linux", project="demo")
        assert fleet["peers"][0]["row_count"] == len(rows)
        assert len(fleet["worktrees"]) == len(rows)
    finally:
        server.close()


def test_control_server_read_apply_and_reactive_feed_wakeup(tmp_path: Path) -> None:
    runtime = FleetMirrorRuntime(tmp_path / "worktrees-fleet-mirror.sqlite3")
    runtime.activate(generation="gen-feed-live")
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


def test_stale_same_generation_snapshot_and_staged_commit_rejected(tmp_path: Path) -> None:
    store = FleetMirrorStore(tmp_path / "mirror.sqlite3", now=lambda: 7000.0)
    store.apply_snapshot(
        "peer-a:linux", "demo", generation="gen-1", revision=2, observed_at=6990.0, rows=[_sample_row("wt-2")]
    )
    store.apply_delta(
        "peer-a:linux",
        "demo",
        generation="gen-1",
        base_revision=2,
        revision=3,
        observed_at=6995.0,
        upserts=[_sample_row("wt-3", summary="newest")],
    )

    with pytest.raises(FleetMirrorError) as exc_direct:
        store.apply_snapshot(
            "peer-a:linux", "demo", generation="gen-1", revision=2, observed_at=6991.0, rows=[_sample_row("wt-old")]
        )
    assert exc_direct.value.code == "stale-snapshot"

    store.stage_snapshot_begin(
        "stage-stale",
        "peer-a:linux",
        "demo",
        generation="gen-1",
        revision=2,
        observed_at=6991.0,
        expected_count=1,
    )
    store.stage_snapshot_chunk("stage-stale", [_sample_row("wt-old")])
    with pytest.raises(FleetMirrorError) as exc_staged:
        store.stage_snapshot_commit("stage-stale")
    assert exc_staged.value.code == "stale-snapshot"

    cur = store.cursor("peer-a:linux", "demo")
    assert cur is not None and cur["origin_revision"] == 3
    assert [w["wt"]["id"] for w in store.read_fleet()["worktrees"]] == ["wt-2", "wt-3"]


def test_corrupt_mirror_db_degrades_cleanly_without_aborting_activation(tmp_path: Path) -> None:
    bad_db = tmp_path / "worktrees-fleet-mirror.sqlite3"
    bad_db.write_bytes(b"not a valid sqlite database file at all")
    runtime = FleetMirrorRuntime(bad_db)

    assert runtime.activate(generation="gen-bad") is False
    resp = runtime.handle(READ_ACTION, {"contract_version": 1})
    assert resp["ok"] is False
    assert resp["error"]["code"] == "unavailable"


def test_abandoned_stages_reclaimed_by_ttl_and_explicit_abort(tmp_path: Path) -> None:
    clock = [1000.0]
    store = FleetMirrorStore(tmp_path / "mirror.sqlite3", now=lambda: clock[0])
    for idx in range(16):
        store.stage_snapshot_begin(
            f"abandoned-{idx}",
            "peer-a:linux",
            "demo",
            generation="gen-1",
            revision=1,
            observed_at=999.0,
            expected_count=1,
        )
    with pytest.raises(FleetMirrorError) as cap_exc:
        store.stage_snapshot_begin(
            "stage-17", "peer-a:linux", "demo", generation="gen-1", revision=1, observed_at=999.0, expected_count=1
        )
    assert cap_exc.value.code == "capacity-exceeded"

    # Explicit abort frees a slot immediately.
    assert store.stage_snapshot_abort("abandoned-0") is True
    store.stage_snapshot_begin(
        "stage-17", "peer-a:linux", "demo", generation="gen-1", revision=1, observed_at=999.0, expected_count=1
    )

    # Advancing clock past STAGE_TTL_SECONDS reclaims all expired stages automatically.
    clock[0] += 301.0
    store.stage_snapshot_begin(
        "stage-fresh", "peer-a:linux", "demo", generation="gen-1", revision=1, observed_at=1300.0, expected_count=1
    )
    store.stage_snapshot_chunk("stage-fresh", [_sample_row("wt-ok")])
    assert store.stage_snapshot_commit("stage-fresh") == 1


def test_idempotent_chunk_retry_and_conflicting_payload_rejection(tmp_path: Path) -> None:
    store = FleetMirrorStore(tmp_path / "mirror.sqlite3", now=lambda: 8000.0)
    store.stage_snapshot_begin(
        "stage-retry",
        "peer-a:linux",
        "demo",
        generation="gen-1",
        revision=1,
        observed_at=7990.0,
        expected_count=2,
    )
    chunk = [_sample_row("wt-1", summary="same"), _sample_row("wt-2", summary="same")]
    assert store.stage_snapshot_chunk("stage-retry", chunk) == 2
    # Lost acknowledgement replay of identical chunk must succeed idempotently.
    assert store.stage_snapshot_chunk("stage-retry", chunk) == 2
    # Conflicting payload for an already-staged identity must still fail.
    with pytest.raises(FleetMirrorError, match="conflicting payload"):
        store.stage_snapshot_chunk("stage-retry", [_sample_row("wt-1", summary="different")])
    assert store.stage_snapshot_commit("stage-retry") == 1


def test_going_away_reports_last_delivered_sequence_not_undelivered_commits(tmp_path: Path) -> None:
    runtime = FleetMirrorRuntime(tmp_path / "mirror.sqlite3")
    runtime.activate(generation="gen-seq")
    runtime.store.apply_snapshot(
        "peer-a:linux", "demo", generation="g1", revision=1, observed_at=100.0, rows=[_sample_row("wt-1")]
    )
    gen = runtime.stream({"contract_version": 1, "after_seq": 0}, lambda: False)
    first = next(gen)
    assert first["type"] == "snapshot"
    assert first["mirror_seq"] == 1

    # Commit seq 2 and immediately close before subscriber consumes seq 2; going-away must report 1 (delivered).
    runtime.store.apply_snapshot(
        "peer-a:linux", "demo", generation="g1", revision=2, observed_at=105.0, rows=[_sample_row("wt-2")]
    )
    runtime.close("draining")
    closing_frame = next(gen)
    assert closing_frame["type"] == "going-away"
    assert closing_frame["mirror_seq"] == 1


def test_staged_snapshot_invalidated_by_intervening_newer_generation(tmp_path: Path) -> None:
    store = FleetMirrorStore(tmp_path / "mirror.sqlite3", now=lambda: 9000.0)
    store.stage_snapshot_begin(
        "stage-old-gen",
        "peer-a:linux",
        "demo",
        generation="gen-old",
        revision=5,
        observed_at=8990.0,
        expected_count=1,
    )
    store.stage_snapshot_chunk("stage-old-gen", [_sample_row("wt-old", summary="old-gen")])

    # Intervening snapshot from a newer generation replaces the peer roster before stage-old-gen commits.
    store.apply_snapshot(
        "peer-a:linux",
        "demo",
        generation="gen-new",
        revision=1,
        observed_at=8999.0,
        rows=[_sample_row("wt-new", summary="new-gen")],
    )

    with pytest.raises(FleetMirrorError) as exc_info:
        store.stage_snapshot_commit("stage-old-gen")
    assert exc_info.value.code == "stale-snapshot"

    cur = store.cursor("peer-a:linux", "demo")
    assert cur is not None
    assert cur["origin_generation"] == "gen-new"
    assert cur["origin_revision"] == 1
    assert [w["wt"]["id"] for w in store.read_fleet()["worktrees"]] == ["wt-new"]


def test_feed_transaction_persists_reporting_context_and_migrates_legacy_db(tmp_path: Path) -> None:
    import sqlite3

    db_path = tmp_path / "legacy-mirror.sqlite3"
    # Pre-seed an older database missing the reporting_context_json column.
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE fleet_mirror_meta (singleton INTEGER PRIMARY KEY CHECK (singleton = 1), schema_version INTEGER NOT NULL, mirror_seq INTEGER NOT NULL);
            CREATE TABLE fleet_mirror_owner (singleton INTEGER PRIMARY KEY CHECK (singleton = 1), generation TEXT NOT NULL, writer_id TEXT NOT NULL);
            CREATE TABLE fleet_mirror_peer (
                origin_env_id TEXT NOT NULL, project TEXT NOT NULL, origin_generation TEXT NOT NULL,
                origin_revision INTEGER NOT NULL, conn_state TEXT NOT NULL, observed_at REAL NOT NULL,
                last_seen_at REAL NOT NULL, last_error TEXT, row_count INTEGER NOT NULL,
                PRIMARY KEY (origin_env_id, project)
            );
            CREATE TABLE fleet_mirror_row (origin_env_id TEXT NOT NULL, project TEXT NOT NULL, worktree_id TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY (origin_env_id, project, worktree_id));
            CREATE TABLE fleet_mirror_stage (stage_id TEXT PRIMARY KEY, origin_env_id TEXT NOT NULL, project TEXT NOT NULL, origin_generation TEXT NOT NULL, origin_revision INTEGER NOT NULL, observed_at REAL NOT NULL, expected_count INTEGER NOT NULL, base_generation TEXT NOT NULL, base_revision INTEGER NOT NULL, created_at REAL NOT NULL);
            CREATE TABLE fleet_mirror_stage_row (stage_id TEXT NOT NULL, worktree_id TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY (stage_id, worktree_id));
            INSERT INTO fleet_mirror_meta (singleton, schema_version, mirror_seq) VALUES (1, 1, 0);
            """
        )
        conn.commit()
    finally:
        conn.close()

    store = FleetMirrorStore(db_path, now=lambda: 10000.0)
    resolved_ctx = {
        "version": 1,
        "status": "resolved",
        "hostname": "node-b",
        "machine": "node-b",
        "environment": "linux",
        "execution_machine": "node-b",
    }
    proj1 = {"generation": "gen-rc", "revision": 1, "observed_at": 9990.0}
    store.apply_feed_transaction(
        "node-b:linux",
        "demo",
        [
            {
                "type": "begin",
                "contract_version": 1,
                "projection": proj1,
                "cursor": 1,
                "selected_count": 1,
                "reporting_context": resolved_ctx,
            },
            {"type": "worktree", "projection": proj1, "wt": _sample_row("wt-rc-1")},
            {"type": "done", "projection": proj1, "cursor": 1},
        ],
    )
    snap1 = store.read_fleet(project="demo", origin_env_id="node-b:linux")
    assert snap1["peers"][0]["reporting_context"] == resolved_ctx

    # Delta omitting reporting_context preserves the persisted context.
    proj2 = {"generation": "gen-rc", "revision": 2, "observed_at": 9995.0}
    store.apply_feed_transaction(
        "node-b:linux",
        "demo",
        [
            {
                "type": "update",
                "contract_version": 1,
                "projection": proj2,
                "cursor": 2,
                "base_cursor": 1,
                "selected_count": 1,
            },
            {"type": "worktree", "projection": proj2, "wt": _sample_row("wt-rc-1", summary="updated")},
            {"type": "commit", "projection": proj2, "cursor": 2},
        ],
    )
    snap2 = store.read_fleet(project="demo", origin_env_id="node-b:linux")
    assert snap2["peers"][0]["reporting_context"] == resolved_ctx

    # Delta with explicit unavailable reporting_context updates it.
    unavail_ctx = {"version": 1, "status": "unavailable"}
    proj3 = {"generation": "gen-rc", "revision": 3, "observed_at": 9999.0}
    store.apply_feed_transaction(
        "node-b:linux",
        "demo",
        [
            {
                "type": "update",
                "contract_version": 1,
                "projection": proj3,
                "cursor": 3,
                "base_cursor": 2,
                "selected_count": 1,
                "reporting_context": unavail_ctx,
            },
            {"type": "commit", "projection": proj3, "cursor": 3},
        ],
    )
    snap3 = store.read_fleet(project="demo", origin_env_id="node-b:linux")
    assert snap3["peers"][0]["reporting_context"] == unavail_ctx

    # Peer without reporting_context omits the key entirely to preserve legacy absence semantics.
    store.apply_snapshot(
        "legacy:linux", "demo", generation="gen-leg", revision=1, observed_at=9990.0, rows=[_sample_row("wt-leg")]
    )
    snap_leg = store.read_fleet(project="demo", origin_env_id="legacy:linux")
    assert "reporting_context" not in snap_leg["peers"][0]

    # Legacy staged snapshot replacement clears prior reporting_context just like apply_snapshot().
    store.stage_snapshot_begin(
        "stage-clear-ctx",
        "node-b:linux",
        "demo",
        generation="gen-staged",
        revision=1,
        observed_at=10010.0,
        expected_count=1,
    )
    store.stage_snapshot_chunk("stage-clear-ctx", [_sample_row("wt-staged")])
    store.stage_snapshot_commit("stage-clear-ctx")
    snap_staged = store.read_fleet(project="demo", origin_env_id="node-b:linux")
    assert "reporting_context" not in snap_staged["peers"][0]

    # Malformed reporting_context is rejected cleanly.
    with pytest.raises(FleetMirrorError):
        store.apply_feed_transaction(
            "bad:linux",
            "demo",
            [
                {
                    "type": "begin",
                    "contract_version": 1,
                    "projection": proj1,
                    "cursor": 1,
                    "selected_count": 0,
                    "reporting_context": None,
                },
                {"type": "done", "projection": proj1, "cursor": 1},
            ],
        )



