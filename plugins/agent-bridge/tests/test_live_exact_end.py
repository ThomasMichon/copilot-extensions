"""Exact local CLI/mux end & stop provider, client, fence, and CLI tests (#17558)."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge import __main__ as cli
from agent_bridge import live_exact_end as live_end
from agent_bridge import live_exact_end_state as live_state
from agent_bridge.client import BridgeClient, BridgeClientError, BridgeConnectionError
from agent_bridge.db import Database
from agent_bridge.live_delivery_state import DeliveryStateObservation, LiveDeliveryState
from agent_bridge.live_representation import LiveEventStore
from agent_bridge.protocol import HTTP_PROTOCOL_VERSION
from agent_bridge.routes import health as health_routes
from agent_bridge.routes import live_sessions as live_routes

pytestmark = pytest.mark.contract(
    "agent_bridge.live_exact_end",
    "agent_bridge.live_exact_end_state",
    "agent_bridge.client_live_exact_end",
    "agent_bridge.bridge_end_cli",
    "agent_bridge.bridge_stop_cli",
)


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COPILOT_SESSION_STATE_DIR", str(tmp_path / "session-state"))
    monkeypatch.setattr(live_end, "_observe_matching_standalone_hosts", lambda *_a: ([], True))
    monkeypatch.setattr(live_end, "sync_resolver_locality", lambda *_a: "box-local")
    live_state._ACTIVE_SUBAGENTS.clear()


def _make_app(tmp_db: Database) -> FastAPI:
    app = FastAPI()
    app.state.db = tmp_db
    app.state.live_event_store = LiveEventStore(telemetry_legacy=True)
    app.state.live_delivery_state = LiveDeliveryState()
    app.include_router(live_end.router)
    app.include_router(live_routes.router)
    app.include_router(health_routes.router)
    return app


def _register_live(
    tmp_db: Database,
    *,
    session_id: str = "cli-native-1",
    worktree_id: str = "wt-cli-1",
    cwd: str = "/tmp/wt-cli-1",
    machine: str = "box-local",
    pid: int | None = 12345,
    started_at: float | None = 1700000000.0,
    turn_state: str | None = "idle",
    status: str = "live",
    venue: str | None = None,
    age_seconds: float = 0.0,
) -> None:
    now = time.time() - age_seconds
    res = tmp_db.register_live_session(
        session_id,
        machine=machine,
        cwd=cwd,
        worktree_id=worktree_id,
        repo="example",
        branch=f"worktree/{worktree_id}",
        pid=pid,
        role="worker",
        now=now,
        venue=venue,
        process_started_at=started_at,
    )
    assert res == "live"
    if turn_state is not None:
        tmp_db.update_live_turn_state(session_id, turn_state=turn_state, last_activity_at=now)
    if status != "live":
        tmp_db.execute_write(
            "UPDATE live_sessions SET status=?, updated_at=? WHERE session_id=?",
            (status, now, session_id),
        )


def test_health_advertises_live_exact_end_and_stop_without_breaking_managed(
    tmp_db: Database,
) -> None:
    with TestClient(_make_app(tmp_db)) as api:
        resp = api.get("/health")
    assert resp.status_code == 200
    caps = resp.json()["capabilities"]
    assert caps["managed_exact_end"] == 1
    assert caps["managed_exact_stop_reader"] == 1
    assert "managed_exact_stop" not in caps
    assert caps["live_exact_end"] == 1
    assert caps["live_exact_stop"] == 1


def test_live_exact_end_releases_assignment_and_reservation_while_preserving_others(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = time.time()
    _register_live(tmp_db, session_id="cli-native-1", worktree_id="wt-cli-1")
    _register_live(tmp_db, session_id="cli-other", worktree_id="wt-other")
    res_id = tmp_db.create_cli_mode_reservation("wt-cli-1", now=now)
    assert res_id is not None
    assert tmp_db.claim_cli_mode_reservation("wt-cli-1", "cli-native-1", now=now) is True

    calls: list[dict[str, Any]] = []

    async def fake_wt(**kw: Any) -> dict[str, Any]:
        calls.append(kw)
        return {
            "ok": True,
            "dry_run": kw["dry_run"],
            "ended": not kw["dry_run"],
            "already_gone": False,
            "worktree_id": kw["worktree_id"],
            "session_id": kw["session_id"],
            "method": "graceful",
        }

    monkeypatch.setattr(live_end, "_invoke_worktrees_end_session", fake_wt)

    with TestClient(_make_app(tmp_db)) as api:
        resp = api.post(
            "/api/v1/live-sessions/cli-native-1/end/exact",
            json={"worktree_id": "wt-cli-1", "if_idle": True},
        )
    assert resp.status_code == 200
    assert resp.json() == {
        "session_id": "cli-native-1",
        "native_session_id": "cli-native-1",
        "worktree_id": "wt-cli-1",
        "status": "ended",
        "assignment_released": True,
        "history_preserved": True,
        "dry_run": False,
        "would_end": None,
        "already_gone": False,
        "method": "graceful",
    }
    assert len(calls) == 1 and calls[0]["session_id"] == "cli-native-1"
    row = live_state.get_live_session_exact(tmp_db, "cli-native-1")
    assert row is not None and row["status"] == "taken-over"
    assert tmp_db.get_cli_mode_reservation("wt-cli-1") is None
    assignments = tmp_db.execute_read(
        "SELECT session_id FROM cli_placement_assignments WHERE worktree_id=?",
        ("wt-cli-1",),
    )
    assert assignments == []
    # Unrelated session stays completely untouched.
    other = live_state.get_live_session_exact(tmp_db, "cli-other")
    assert other is not None and other["status"] == "live"


def test_live_exact_stop_preserves_placement_assignment_and_reservation(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = time.time()
    _register_live(tmp_db, session_id="cli-native-1", worktree_id="wt-cli-1")
    res_id = tmp_db.create_cli_mode_reservation("wt-cli-1", now=now)
    assert res_id is not None
    assert tmp_db.claim_cli_mode_reservation("wt-cli-1", "cli-native-1", now=now) is True

    monkeypatch.setattr(
        live_end,
        "_invoke_worktrees_end_session",
        AsyncMock(return_value={
            "ok": True, "dry_run": False, "ended": True, "already_gone": False, "method": "graceful",
        }),
    )

    with TestClient(_make_app(tmp_db)) as api:
        resp = api.post(
            "/api/v1/live-sessions/cli-native-1/stop/exact",
            json={"worktree_id": "wt-cli-1"},
        )
        assert resp.status_code == 200
        assert resp.json() == {
            "session_id": "cli-native-1",
            "native_session_id": "cli-native-1",
            "worktree_id": "wt-cli-1",
            "status": "stopped",
            "host_reclaimed": False,
            "history_preserved": True,
            "dry_run": False,
            "would_stop": None,
            "already_gone": False,
            "method": "graceful",
        }
        assert live_state.get_live_session_exact(tmp_db, "cli-native-1") is None
        assignments = tmp_db.execute_read(
            "SELECT session_id FROM cli_placement_assignments WHERE worktree_id=?",
            ("wt-cli-1",),
        )
        assert [r["session_id"] for r in assignments] == ["cli-native-1"]
        assert tmp_db.get_cli_mode_reservation("wt-cli-1") is not None

        # Delayed registration from the SAME stopped incarnation is rejected (409 taken-over).
        late_same = api.post(
            "/api/v1/live-sessions",
            json={
                "session_id": "cli-native-1",
                "worktree_id": "wt-cli-1",
                "pid": 12345,
                "process_started_at": 1700000000.0,
            },
        )
        assert late_same.status_code == 409
        assert late_same.json()["detail"]["reason"] == "taken-over"
        assert live_state.get_live_session_exact(tmp_db, "cli-native-1") is None

        # A rejected distinct-PID resume (e.g. worktree reserved by ACP) must NOT erase
        # the stopped-incarnation marker so the original stopped PID still cannot revive later.
        tmp_db.create_session("acp-temp", "temp", None, "/tmp/wt-cli-1", "local", "idle", time.time())
        assert tmp_db.reserve_worktree_ownership("wt-cli-1", "acp-temp", now=time.time(), reclaim=True)
        rejected_resume = api.post(
            "/api/v1/live-sessions",
            json={
                "session_id": "cli-native-1",
                "worktree_id": "wt-cli-1",
                "pid": 88888,
                "process_started_at": 1700000800.0,
            },
        )
        assert rejected_resume.status_code == 409
        assert rejected_resume.json()["detail"]["reason"] == "reserved"
        tmp_db.release_worktree_ownership(worktree_id="wt-cli-1", session_id="acp-temp")
        late_after_rejected = api.post(
            "/api/v1/live-sessions",
            json={
                "session_id": "cli-native-1",
                "worktree_id": "wt-cli-1",
                "pid": 12345,
                "process_started_at": 1700000000.0,
            },
        )
        assert late_after_rejected.status_code == 409
        assert late_after_rejected.json()["detail"]["reason"] == "taken-over"

        # A genuinely new resumed process incarnation is allowed to resume normally.
        resumed = api.post(
            "/api/v1/live-sessions",
            json={
                "session_id": "cli-native-1",
                "worktree_id": "wt-cli-1",
                "pid": 99999,
                "process_started_at": 1700000900.0,
            },
        )
        assert resumed.status_code == 200
        resumed_row = live_state.get_live_session_exact(tmp_db, "cli-native-1")
        assert resumed_row is not None and resumed_row["status"] == "live" and resumed_row["pid"] == 99999


def test_live_exact_end_clears_assignment_even_if_cli_deregistered_during_graceful_exit(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register_live(tmp_db, session_id="cli-native-1", worktree_id="wt-cli-1")

    async def exit_and_deregister(**_kw: Any) -> dict[str, Any]:
        # Simulate CLI's own clean exit hook deregistering live_sessions mid-grace.
        tmp_db.deregister_live_session("cli-native-1", pid=12345, process_started_at=1700000000.0)
        return {"ok": True, "dry_run": False, "ended": True, "already_gone": False, "method": "graceful"}

    monkeypatch.setattr(live_end, "_invoke_worktrees_end_session", exit_and_deregister)

    with TestClient(_make_app(tmp_db)) as api:
        resp = api.post(
            "/api/v1/live-sessions/cli-native-1/end/exact",
            json={"worktree_id": "wt-cli-1", "if_idle": True},
        )
        assert resp.status_code == 200
        assert resp.json()["assignment_released"] is True
        assert tmp_db.execute_read(
            "SELECT session_id FROM cli_placement_assignments WHERE worktree_id=?",
            ("wt-cli-1",),
        ) == []
        # Late DELETE / shutdown must NOT remove the terminal taken-over tombstone.
        late_del = api.delete("/api/v1/live-sessions/cli-native-1")
        assert late_del.status_code == 200
        assert late_del.json()["ended"] is False
        # Delayed registration after fence release must be rejected with 409 taken-over.
        late_reg = api.post(
            "/api/v1/live-sessions",
            json={"session_id": "cli-native-1", "worktree_id": "wt-cli-1", "pid": 12345, "process_started_at": 1700000000.0},
        )
        assert late_reg.status_code == 409
        assert late_reg.json()["detail"]["reason"] == "taken-over"


@pytest.mark.parametrize("force", [False, True])
def test_live_exact_end_refuses_busy_subagents_pending_input_stale_and_custody_even_with_force(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch, force: bool,
) -> None:
    wt_mock = AsyncMock(side_effect=AssertionError("must refuse before invoking agent-worktrees"))
    monkeypatch.setattr(live_end, "_invoke_worktrees_end_session", wt_mock)
    app = _make_app(tmp_db)

    with TestClient(app) as api:
        # 1. Active running turn -> refused.
        _register_live(tmp_db, session_id="s-running", worktree_id="wt-run", turn_state="running")
        r = api.post(
            "/api/v1/live-sessions/s-running/end/exact",
            json={"worktree_id": "wt-run", "force": force},
        )
        assert r.status_code == 409 and r.json()["detail"]["code"] == "native_end_busy"

        # 2. Active background sub-agent tracked from ingested events -> refused; clears on completion.
        _register_live(tmp_db, session_id="s-sub", worktree_id="wt-sub", turn_state="idle")
        live_state.record_live_subagent_events(
            "s-sub", [{"type": "subagent.started", "agentId": "bg-1"}],
        )
        r = api.post(
            "/api/v1/live-sessions/s-sub/end/exact",
            json={"worktree_id": "wt-sub", "force": force},
        )
        assert r.status_code == 409 and r.json()["detail"]["code"] == "native_end_busy"
        live_state.record_live_subagent_events(
            "s-sub", [{"type": "subagent.completed", "agentId": "bg-1"}],
        )

        # 3. Pending native question in live_delivery_state -> refused (but muted alone is NOT busy).
        _register_live(tmp_db, session_id="s-q", worktree_id="wt-q", turn_state="idle")
        app.state.live_delivery_state.publish(
            "s-q",
            DeliveryStateObservation(
                pid=12345,
                process_started_at=1700000000.0,
                generation="g1",
                complete=True,
                muted=False,
                pending=["question"],
            ),
        )
        r = api.post(
            "/api/v1/live-sessions/s-q/end/exact",
            json={"worktree_id": "wt-q", "force": force},
        )
        assert r.status_code == 409 and r.json()["detail"]["code"] == "native_end_busy"

        # 4. Wedged status -> refused even with force.
        _register_live(tmp_db, session_id="s-wedged", worktree_id="wt-w", status="wedged")
        r = api.post(
            "/api/v1/live-sessions/s-wedged/end/exact",
            json={"worktree_id": "wt-w", "force": force},
        )
        assert r.status_code == 409 and r.json()["detail"]["code"] == "native_end_not_idle"

        # 5. Active managed ACP worktree ownership -> custody refused even with force.
        _register_live(tmp_db, session_id="s-own", worktree_id="wt-own", turn_state="idle")
        tmp_db.create_session("managed-1", "m", None, "/tmp/wt-own", "local", "idle", time.time())
        assert tmp_db.reserve_worktree_ownership("wt-own", "managed-1", now=time.time(), reclaim=True)
        r = api.post(
            "/api/v1/live-sessions/s-own/end/exact",
            json={"worktree_id": "wt-own", "force": force},
        )
        assert r.status_code == 409 and r.json()["detail"]["code"] == "native_end_custody_held"

        # 6. Active unclaimed CLI-mode reservation -> custody refused even with force.
        _register_live(tmp_db, session_id="s-res", worktree_id="wt-res", turn_state="idle")
        assert tmp_db.create_cli_mode_reservation("wt-res", now=time.time()) is not None
        r = api.post(
            "/api/v1/live-sessions/s-res/end/exact",
            json={"worktree_id": "wt-res", "force": force},
        )
        assert r.status_code == 409 and r.json()["detail"]["code"] == "native_end_custody_held"

        # 7. Queued pending inbox prompt under if_idle -> refused.
        _register_live(tmp_db, session_id="s-pend", worktree_id="wt-pend", turn_state="idle")
        tmp_db.enqueue_live_message("s-pend", sender="peer", body="hello", now=time.time())
        r = api.post(
            "/api/v1/live-sessions/s-pend/end/exact",
            json={"worktree_id": "wt-pend", "if_idle": True, "force": force},
        )
        assert r.status_code == 409 and r.json()["detail"]["code"] == "native_end_pending_prompts"

        # 8. In-flight delivered inbox prompt -> refused even without if_idle and even with force.
        tmp_db.execute_write(
            "UPDATE live_messages SET delivered_at=? WHERE session_id=?",
            (time.time(), "s-pend"),
        )
        r = api.post(
            "/api/v1/live-sessions/s-pend/end/exact",
            json={"worktree_id": "wt-pend", "if_idle": False, "force": force},
        )
        assert r.status_code == 409 and r.json()["detail"]["code"] == "native_end_busy"

        # 9. Remote venue -> refused.
        _register_live(
            tmp_db,
            session_id="s-rem",
            worktree_id="wt-rem",
            turn_state="idle",
            venue=json.dumps({"kind": "ssh", "target": "remote-box"}),
        )
        r = api.post(
            "/api/v1/live-sessions/s-rem/end/exact",
            json={"worktree_id": "wt-rem", "force": force},
        )
        assert r.status_code == 409 and r.json()["detail"]["code"] == "native_end_owner_unsupported"

        # 10. Mismatched worktree_id -> refused.
        r = api.post(
            "/api/v1/live-sessions/s-sub/end/exact",
            json={"worktree_id": "wt-different", "force": force},
        )
        assert r.status_code == 409 and r.json()["detail"]["code"] == "expected_native_mismatch"

        # 11. Local transcript corroborating busy turn -> refused even when DB turn_state is idle.
        _register_live(tmp_db, session_id="s-tx", worktree_id="wt-tx", turn_state="idle")
        tx_dir = tmp_path / "session-state" / "s-tx"
        tx_dir.mkdir(parents=True, exist_ok=True)
        (tx_dir / "events.jsonl").write_text(
            json.dumps({"type": "session.start"}) + "\n"
            + json.dumps({"type": "assistant.turn_start"}) + "\n",
            encoding="utf-8",
        )
        r = api.post(
            "/api/v1/live-sessions/s-tx/end/exact",
            json={"worktree_id": "wt-tx", "force": force},
        )
        assert r.status_code == 409 and r.json()["detail"]["code"] == "native_end_busy"


def test_live_exact_end_never_follows_retired_alias_and_checks_standalone_hosts(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register_live(tmp_db, session_id="sess-successor", worktree_id="wt-alias", turn_state="idle")
    tmp_db.execute_write(
        "INSERT INTO live_session_aliases(alias_session_id, target_session_id, created_at) VALUES (?,?,?)",
        ("sess-retired", "sess-successor", time.time()),
    )
    app = _make_app(tmp_db)
    with TestClient(app) as api:
        # Retired alias returns 404, leaving successor intact.
        alias_resp = api.post(
            "/api/v1/live-sessions/sess-retired/end/exact",
            json={"worktree_id": "wt-alias"},
        )
        assert alias_resp.status_code == 404
        succ = live_state.get_live_session_exact(tmp_db, "sess-successor")
        assert succ is not None and succ["status"] == "live"

        # Standalone Host still alive when mux reports already_gone -> refused as unsupported.
        monkeypatch.setattr(
            live_end, "_observe_matching_standalone_hosts", lambda *_a: ([(7777, "b7777")], True),
        )
        monkeypatch.setattr(
            live_end,
            "_invoke_worktrees_end_session",
            AsyncMock(return_value={"ok": True, "dry_run": False, "ended": True, "already_gone": True, "method": "already_gone"}),
        )
        host_resp = api.post(
            "/api/v1/live-sessions/sess-successor/end/exact",
            json={"worktree_id": "wt-alias"},
        )
        assert host_resp.status_code == 409
        assert host_resp.json()["detail"]["code"] == "native_end_owner_unsupported"


def test_live_exact_end_fences_register_enqueue_reservation_and_poll_during_retirement(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register_live(tmp_db, session_id="s-race", worktree_id="wt-race", turn_state="idle")
    app = _make_app(tmp_db)
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_wt(**_kw: Any) -> dict[str, Any]:
        entered.set()
        await release.wait()
        return {"ok": True, "dry_run": False, "ended": True, "already_gone": False, "method": "graceful"}

    monkeypatch.setattr(live_end, "_invoke_worktrees_end_session", slow_wt)

    async def exercise() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://fixture",
        ) as api:
            ending = asyncio.create_task(
                api.post(
                    "/api/v1/live-sessions/s-race/end/exact",
                    json={"worktree_id": "wt-race", "if_idle": True},
                )
            )
            try:
                await asyncio.wait_for(entered.wait(), 2.0)
                reg = await api.post(
                    "/api/v1/live-sessions",
                    json={"session_id": "s-race", "worktree_id": "wt-race"},
                )
                assert reg.status_code == 409
                assert reg.json()["detail"]["code"] == "session_teardown_active"

                msg = await api.post(
                    "/api/v1/live-sessions/s-race/messages",
                    json={"sender": "peer", "body": "late message"},
                )
                assert msg.status_code == 409
                assert msg.json()["detail"]["code"] == "session_teardown_active"

                res = await api.post(
                    "/api/v1/live-sessions/cli-mode-reservations/wt-race",
                    json={"worktree_id": "wt-race"},
                )
                assert res.status_code == 409
                assert res.json()["detail"]["code"] == "session_teardown_active"

                polled = await api.get("/api/v1/live-sessions/s-race/messages")
                assert polled.status_code == 200
                assert polled.json()["messages"] == []
            finally:
                release.set()
            done = await asyncio.wait_for(ending, 2.0)
            assert done.status_code == 200
            assert done.json()["status"] == "ended"

    asyncio.run(exercise())


def test_cli_end_and_stop_bridge_support_cli_mux_dry_run_force_and_reject_retired_alias(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    _register_live(tmp_db, session_id="cli-native-1", worktree_id="wt-cli-1", turn_state="idle")
    monkeypatch.setattr(
        live_end,
        "_invoke_worktrees_end_session",
        AsyncMock(side_effect=lambda **kw: {
            "ok": True,
            "dry_run": kw["dry_run"],
            "would_end": True if kw["dry_run"] else None,
            "ended": not kw["dry_run"],
            "already_gone": False,
            "worktree_id": kw["worktree_id"],
            "session_id": kw["session_id"],
            "method": "hard" if kw["force"] else "graceful",
        }),
    )

    client = BridgeClient("http://fixture", token="fixture")
    app = _make_app(tmp_db)

    with TestClient(app) as api:
        def request(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
            if path == "/health":
                return {
                    "protocol_version": HTTP_PROTOCOL_VERSION,
                    "min_protocol_version": 1,
                    "capabilities": {
                        "bridge_inventory": 2,
                        "managed_exact_end": 1,
                        "live_exact_end": 1,
                        "live_exact_stop": 1,
                    },
                }
            if path == "/api/v1/bridges":
                return {
                    "version": 1,
                    "complete": True,
                    "sources": {},
                    "bridges": [{
                        "handle": "wt-cli-1",
                        "worktree_id": "wt-cli-1",
                        "session_id": "cli-native-1",
                        "registered_session_id": "cli-native-1",
                        "managed_session_id": None,
                        "identity_aliases": ["cli-retired-alias"],
                        "status": "running",
                        "hosting": "session_host",
                        "control": "registered",
                    }],
                }
            resp = api.request(method, path, json=body)
            if resp.status_code >= 400:
                raise BridgeClientError(resp.status_code, resp.json().get("detail"))
            return resp.json()

        monkeypatch.setattr(cli, "_get_client", lambda **_kw: client)
        monkeypatch.setattr(cli, "_PROJECT_OVERRIDE", None)
        monkeypatch.setattr(cli, "_PROJECT_ROUTED", False)
        monkeypatch.setattr(client, "_request", request)
        monkeypatch.delenv("AGENT_WORKTREES_PROJECT_ROUTED", raising=False)

        # Retired alias is refused before any POST!
        with pytest.raises(SystemExit) as bad_alias:
            cli.main(["--json", "end", "--bridge", "--all-projects", "cli-retired-alias"])
        assert bad_alias.value.code == 1
        assert json.loads(capsys.readouterr().out)["reason"] == "expected_native_mismatch"

        # --bridge --dry-run runs real read-only eligibility check (not generic DryRunPlan).
        cli.main(["--json", "end", "--bridge", "--all-projects", "--if-idle", "--dry-run", "cli-native-1"])
        preview = json.loads(capsys.readouterr().out)
        assert preview["status"] == "dry_run"
        assert preview["dry_run"] is True
        assert preview["would_end"] is True
        assert preview["assignment_released"] is False
        live_row = live_state.get_live_session_exact(tmp_db, "cli-native-1")
        assert live_row is not None and live_row["status"] == "live"

        # stop --bridge --dry-run parity on CLI/mux target.
        cli.main(["--json", "stop", "--bridge", "--all-projects", "--dry-run", "cli-native-1"])
        stop_preview = json.loads(capsys.readouterr().out)
        assert stop_preview["status"] == "dry_run"
        assert stop_preview["would_stop"] is True

        # Actual end --bridge --all-projects --if-idle on hosting=session_host, control=registered.
        cli.main(["--json", "end", "--bridge", "--all-projects", "--if-idle", "cli-native-1"])
        ended = json.loads(capsys.readouterr().out)
        assert ended["status"] == "ended"
        assert ended["assignment_released"] is True
        assert ended["method"] == "graceful"

    # Legacy end --dry-run (without --bridge) keeps generic DryRunPlan unchanged.
    cli.main(["end", "--dry-run", "legacy-1"])
    legacy_plan = json.loads(capsys.readouterr().out)
    assert legacy_plan["action"] == "agent-bridge end"
    assert legacy_plan["target"] == "legacy-1"


def test_client_live_exact_end_negotiates_capability_and_normalizes_post_attempt_drop() -> None:
    client = BridgeClient("http://fixture", token="fixture")
    calls: list[tuple[str, str]] = []

    def request_no_cap(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        calls.append((method, path))
        return {
            "protocol_version": HTTP_PROTOCOL_VERSION,
            "min_protocol_version": 1,
            "capabilities": {"managed_exact_end": 1},
        }

    client._request = request_no_cap  # type: ignore[method-assign]
    with pytest.raises(BridgeClientError) as no_cap:
        client.end_live_exact("cli-native-1", "wt-cli-1")
    assert no_cap.value.status == 426
    assert calls == [("GET", "/health")]

    def request_drop(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": 1,
                "capabilities": {"live_exact_end": 1},
            }
        on_req = kwargs.get("_on_request")
        if callable(on_req):
            on_req()
        raise BridgeConnectionError("connection reset after POST")

    client._request = request_drop  # type: ignore[method-assign]
    with pytest.raises(BridgeClientError) as dropped:
        client.end_live_exact("cli-native-1", "wt-cli-1")
    assert dropped.value.status == 502
    assert dropped.value.detail["code"] == "native_end_unconfirmed"


def test_subagent_tracker_deduplicates_redelivered_event_ids_and_streaming_transcript_fold(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register_live(tmp_db, session_id="s-dedup", worktree_id="wt-dedup", turn_state="idle")
    monkeypatch.setattr(
        live_end,
        "_invoke_worktrees_end_session",
        AsyncMock(return_value={"ok": True, "dry_run": True, "would_end": True, "already_gone": False, "method": "graceful"}),
    )
    app = _make_app(tmp_db)
    with TestClient(app) as api:
        # Ingest started -> completed -> redelivered started with same SDK event id.
        r1 = api.post(
            "/api/v1/live-sessions/s-dedup/events",
            json={"events": [{"id": "ev-start-1", "type": "subagent.started", "agentId": "sub-1"}]},
        )
        assert r1.status_code == 200
        assert live_state.active_live_subagents("s-dedup") == ["sub-1"]

        r2 = api.post(
            "/api/v1/live-sessions/s-dedup/events",
            json={"events": [{"id": "ev-done-1", "type": "subagent.completed", "agentId": "sub-1"}]},
        )
        assert r2.status_code == 200
        assert live_state.active_live_subagents("s-dedup") == []

        r3 = api.post(
            "/api/v1/live-sessions/s-dedup/events",
            json={"events": [{"id": "ev-start-1", "type": "subagent.started", "agentId": "sub-1"}]},
        )
        assert r3.status_code == 200
        assert live_state.active_live_subagents("s-dedup") == []

        # Dry-run succeeds (not permanently stuck busy!).
        preview = api.post(
            "/api/v1/live-sessions/s-dedup/end/exact",
            json={"worktree_id": "wt-dedup", "if_idle": True, "dry_run": True},
        )
        assert preview.status_code == 200

    # Streaming transcript fold catches a sub-agent started >256 KiB before EOF (e.g., after restart)
    # and ignores nested sub-agent shutdown/idle events.
    tx_dir = tmp_path / "session-state" / "s-dedup"
    tx_dir.mkdir(parents=True, exist_ok=True)
    padding = json.dumps({"type": "assistant.message", "data": {"content": "y" * 2048}})
    (tx_dir / "events.jsonl").write_text(
        "\n".join([
            json.dumps({"type": "session.start"}),
            json.dumps({"type": "subagent.started", "agentId": "old-sub"}),
            *(padding for _ in range(160)),
            json.dumps({"type": "assistant.turn_end"}),
            json.dumps({"type": "session.shutdown", "agentId": "nested-sub"}),
        ]) + "\n",
        encoding="utf-8",
    )
    assert live_state.transcript_busy_reason("s-dedup") == "active background sub-agent in transcript"


def test_invoke_worktrees_end_session_cleans_up_delayed_child_on_timeout_and_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_procutil
    import psutil
    import sys

    spawned_pids: list[int] = []
    real_spawn = agent_procutil.spawn_in_kill_on_close_job

    async def recording_spawn(*args: Any, **kwargs: Any) -> tuple[Any, Any]:
        proc, job = await real_spawn(*args, **kwargs)
        spawned_pids.append(proc.pid)
        return proc, job

    monkeypatch.setattr("agent_bridge.live_exact_end.spawn_in_kill_on_close_job", recording_spawn)
    monkeypatch.setattr(
        "agent_bridge.session_lifecycle_cli._agent_worktrees_launch_prefix",
        lambda: [sys.executable, "-c", "import time; time.sleep(30)"],
    )

    async def exercise() -> None:
        # 1. Timeout terminates & reaps child before returning unconfirmed.
        res = await live_end._invoke_worktrees_end_session(
            project=None,
            worktree_id="wt-timeout",
            session_id="s-timeout",
            dry_run=False,
            force=False,
            timeout=0.5,
        )
        assert res["ok"] is False
        assert res["code"] == "native_end_unconfirmed"
        assert len(spawned_pids) == 1
        assert not psutil.pid_exists(spawned_pids[0])

        # 2. Cancellation terminates & reaps child before propagating CancelledError.
        task = asyncio.create_task(
            live_end._invoke_worktrees_end_session(
                project=None,
                worktree_id="wt-cancel",
                session_id="s-cancel",
                dry_run=False,
                force=False,
                timeout=10.0,
            )
        )
        while len(spawned_pids) < 2:
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not psutil.pid_exists(spawned_pids[1])

    asyncio.run(exercise())


def test_long_poll_wakeup_and_inflight_poll_coordinate_with_retirement_fence(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    from agent_bridge.routes import live_inbox as inbox_routes

    _register_live(tmp_db, session_id="s-poll", worktree_id="wt-poll", turn_state="idle")
    app = _make_app(tmp_db)
    app.state.ready = True
    app.state.shutting_down = False
    app.include_router(inbox_routes.router)

    # 1. An already-running poll holding live_inbox_custody_guard completes its custody write
    # before retirement's custody check runs, so retirement refuses rather than stranding input.
    poll_entered = threading.Event()
    release_poll = threading.Event()
    wt_called = False

    async def fail_if_wt(**_kw: Any) -> dict[str, Any]:
        nonlocal wt_called
        wt_called = True
        return {"ok": True, "dry_run": False, "ended": True, "already_gone": False, "method": "graceful"}

    monkeypatch.setattr(live_end, "_invoke_worktrees_end_session", fail_if_wt)

    def simulated_inflight_poll() -> None:
        with live_state.live_inbox_custody_guard("s-poll"):
            poll_entered.set()
            release_poll.wait(2.0)
            tmp_db.enqueue_live_message("s-poll", sender="peer", body="claimed", now=time.time())
            tmp_db.execute_write(
                "UPDATE live_messages SET claimed_at=? WHERE session_id=?",
                (time.time(), "s-poll"),
            )

    async def exercise_inflight() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://fixture",
        ) as api:
            poller = threading.Thread(target=simulated_inflight_poll, daemon=True)
            poller.start()
            assert poll_entered.wait(2.0)
            ending = asyncio.create_task(
                api.post(
                    "/api/v1/live-sessions/s-poll/end/exact",
                    json={"worktree_id": "wt-poll", "if_idle": False, "force": True},
                )
            )
            await asyncio.sleep(0.05)
            release_poll.set()
            poller.join(2.0)
            resp = await asyncio.wait_for(ending, 2.0)
            assert resp.status_code == 409
            assert resp.json()["detail"]["code"] == "native_end_busy"
            assert wt_called is False

    asyncio.run(exercise_inflight())

    # 2. A waking long-poll sees the retirement fence inside _run_poll and returns empty messages.
    _register_live(tmp_db, session_id="s-wake", worktree_id="wt-wake", turn_state="idle")
    wake_event = asyncio.Event()
    poll_calls = [0]

    class _FakeWakeup:
        def snapshot(self, _sid: str) -> int:
            return 0

        async def wait(self, _sid: str, *, since: int, timeout: float) -> None:
            await wake_event.wait()

        def notify_all(self) -> None:
            return None

    tmp_db.live_inbox_wakeup = _FakeWakeup()  # type: ignore[assignment]
    monkeypatch.setattr(inbox_routes, "_native_receiving", lambda _req, _body: True)
    monkeypatch.setattr(inbox_routes, "_compatible_binding", lambda _body: None)
    monkeypatch.setattr(inbox_routes, "_consumer", lambda _sid, _body: object())

    def fake_compat_poll(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        poll_calls[0] += 1
        return []

    from agent_bridge import compatible_inbox

    monkeypatch.setattr(compatible_inbox, "poll", fake_compat_poll)
    monkeypatch.setattr(
        compatible_inbox,
        "session_has_pending_readiness_controls",
        lambda _db, _sid: False,
    )

    async def exercise_wakeup() -> None:
        from agent_bridge.live_inbox_models import InboxBindingInfo, InboxConsumerInfo, InboxPollRequest

        body = InboxPollRequest(
            contract="retained-inbox-v1",
            binding=InboxBindingInfo(installation="native-sdk-v1", epoch=1),
            consumer=InboxConsumerInfo(
                session_id="s-wake", pid=12345, process_started_at=1700000000.0, incarnation="inc-1",
            ),
            wait_ms=5000,
        )
        req = httpx.Request("POST", "http://127.0.0.1/api/v1/live-sessions/s-wake/retained-inbox/poll")
        _ = req

        class _FakeReq:
            def __init__(self) -> None:
                self.app = app
                self.client = type("C", (), {"host": "127.0.0.1"})()
                self.headers: dict[str, str] = {}

        app.state.config = type("Cfg", (), {"bind": "127.0.0.1"})()
        poller = asyncio.create_task(inbox_routes.poll("s-wake", body, _FakeReq()))  # type: ignore[arg-type]
        await asyncio.sleep(0.05)
        assert poll_calls[0] == 1
        with live_state.live_end_fence_scope("s-wake", "wt-wake"):
            wake_event.set()
            result = await asyncio.wait_for(poller, 2.0)
        assert result.messages == []
        # Second _run_poll short-circuited on the retirement fence without calling compatible_inbox.poll again!
        assert poll_calls[0] == 1

    asyncio.run(exercise_wakeup())


def test_admitted_registration_waits_and_refuses_when_retirement_fence_activates(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    _register_live(tmp_db, session_id="s-reg", worktree_id="wt-reg", turn_state="idle")
    app = _make_app(tmp_db)
    monkeypatch.setattr(
        live_end,
        "_invoke_worktrees_end_session",
        AsyncMock(return_value={"ok": True, "dry_run": False, "ended": True, "already_gone": False, "method": "graceful"}),
    )

    # An already-admitted registration thread holding live_registration_guard drains before stop
    # reads the snapshot, and any registration arriving after fence activation is refused with 409
    # without recreating the stopped row.
    reg_entered = threading.Event()
    release_reg = threading.Event()
    real_register = tmp_db.register_live_session

    def delayed_register(sid: str, **kw: Any) -> str:
        reg_entered.set()
        release_reg.wait(2.0)
        return real_register(sid, **kw)

    monkeypatch.setattr(tmp_db, "register_live_session", delayed_register)

    async def exercise() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://fixture",
        ) as api:
            reg_task = asyncio.create_task(
                api.post(
                    "/api/v1/live-sessions",
                    json={"session_id": "s-reg", "worktree_id": "wt-reg", "pid": 12345, "process_started_at": 1700000000.0},
                )
            )
            while not reg_entered.is_set():
                await asyncio.sleep(0.01)
            stop_task = asyncio.create_task(
                api.post(
                    "/api/v1/live-sessions/s-reg/stop/exact",
                    json={"worktree_id": "wt-reg"},
                )
            )
            await asyncio.sleep(0.05)
            # While stop is active/draining, a second registration attempt must fail with 409.
            raced_reg = await api.post(
                "/api/v1/live-sessions",
                json={"session_id": "s-reg", "worktree_id": "wt-reg"},
            )
            assert raced_reg.status_code == 409
            assert raced_reg.json()["detail"]["code"] == "session_teardown_active"

            release_reg.set()
            reg_resp = await asyncio.wait_for(reg_task, 2.0)
            assert reg_resp.status_code == 200
            stop_resp = await asyncio.wait_for(stop_task, 2.0)
            assert stop_resp.status_code == 200
            assert stop_resp.json()["status"] == "stopped"
            assert live_state.get_live_session_exact(tmp_db, "s-reg") is None

    asyncio.run(exercise())


def test_subagent_tracker_skips_unrelated_events_clears_on_shutdown_and_root_idle_clears_permission(
    tmp_path: Path, tmp_db: Database,
) -> None:
    _register_live(tmp_db, session_id="s-mem", worktree_id="wt-mem", turn_state="idle")
    app = _make_app(tmp_db)
    with TestClient(app) as api:
        # Ordinary non-subagent events do not allocate per-session seen-ID buffers.
        api.post(
            "/api/v1/live-sessions/s-mem/events",
            json={"events": [{"id": "ord-1", "type": "assistant.message", "data": {"content": "hi"}}]},
        )
        assert "s-mem" not in live_state._SEEN_SUBAGENT_EVENT_IDS

        # Sub-agent event is tracked, then cleared completely on ordinary /shutdown deregistration.
        api.post(
            "/api/v1/live-sessions/s-mem/events",
            json={"events": [{"id": "sub-ev-1", "type": "subagent.started", "agentId": "bg-mem"}]},
        )
        assert live_state.active_live_subagents("s-mem") == ["bg-mem"]
        shut = api.post("/api/v1/live-sessions/s-mem/shutdown", json={})
        assert shut.status_code == 200
        assert live_state.active_live_subagents("s-mem") == []
        assert "s-mem" not in live_state._SEEN_SUBAGENT_EVENT_IDS

    # Root session.idle clears pending permission while turn_end and nested idle preserve it.
    tx_dir = tmp_path / "session-state" / "s-mem"
    tx_dir.mkdir(parents=True, exist_ok=True)
    events_path = tx_dir / "events.jsonl"
    events_path.write_text(
        "\n".join([
            json.dumps({"type": "session.start"}),
            json.dumps({"type": "permission.requested", "data": {"requestId": "perm-2"}}),
            json.dumps({"type": "assistant.turn_end"}),
            json.dumps({"type": "assistant.idle", "agentId": "nested-sub"}),
        ]) + "\n",
        encoding="utf-8",
    )
    assert live_state.transcript_busy_reason("s-mem") == "unanswered permission or user input in transcript"
    with events_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"type": "assistant.idle"}) + "\n")
    assert live_state.transcript_busy_reason("s-mem") is None


def test_hosts_still_alive_fails_closed_when_birth_query_unavailable_and_distinguishes_exit_or_reuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import psutil

    # 1. Birth query fails (None) while PID is still running -> conservatively alive (True).
    monkeypatch.setattr(
        "agent_remote_driver.session_host.osutil.process_start_time", lambda _pid: None,
    )

    class _AliveProc:
        def __init__(self, _pid: int) -> None:
            pass

        def is_running(self) -> bool:
            return True

        def status(self) -> str:
            return psutil.STATUS_RUNNING

    monkeypatch.setattr(psutil, "Process", _AliveProc)
    assert live_end._hosts_still_alive([(9001, "birth-orig")]) is True

    # 2. Birth query returns None and PID no longer exists -> confirmed exited (False).
    def _missing_proc(pid: int) -> Any:
        raise psutil.NoSuchProcess(pid)

    monkeypatch.setattr(psutil, "Process", _missing_proc)
    assert live_end._hosts_still_alive([(9001, "birth-orig")]) is False

    # 3. Birth query returns a different token -> PID reused by newer process (False).
    monkeypatch.setattr(
        "agent_remote_driver.session_host.osutil.process_start_time", lambda _pid: "birth-new",
    )
    assert live_end._hosts_still_alive([(9001, "birth-orig")]) is False


def test_cleanup_end_subprocess_uses_identity_bound_kill_pinned_group_and_refuses_reused_pgid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from agent_bridge import live_exact_end_exec as live_exec

    pinned_calls: list[tuple[int, str]] = []
    monkeypatch.setattr("agent_bridge.live_exact_end_exec.sys.platform", "linux")

    def _record_pinned(pgid: int, leader_start: str) -> bool:
        pinned_calls.append((pgid, leader_start))
        return True

    monkeypatch.setattr("agent_bridge.procgroup.kill_pinned_group", _record_pinned)
    monkeypatch.setattr("agent_bridge.hosted_cleanup_pending.group_gone", lambda _pgid, _birth: True)
    job_closed = [False]

    class _FakeJob:
        def close(self) -> None:
            job_closed[0] = True

    exited_proc = SimpleNamespace(pid=5555, returncode=0, kill=lambda: None)
    # 1. With captured leader_start and group_gone=True, identity-bound kill_pinned_group succeeds.
    assert asyncio.run(
        live_exec.cleanup_end_subprocess(
            exited_proc, _FakeJob(), owned_pgid=5555, leader_start="birth-5555",  # type: ignore[arg-type]
        )
    ) is True
    assert job_closed[0] is True
    assert pinned_calls == [(5555, "birth-5555")]

    # 1b. Exited leader with surviving descendant (group_gone=False):
    # - When leader is still live (or PID 5555 exists with unreadable identity -> os.kill(5555, 0)
    #   does NOT raise ProcessLookupError), MUST NOT send unpinned os.killpg!
    # - When leader is positively reaped (returncode is not None) AND os.kill(5555, 0) raises
    #   ProcessLookupError (PID absent, not reused), os.killpg safely terminates surviving descendants!
    monkeypatch.setattr("agent_bridge.hosted_cleanup_pending.group_gone", lambda _pgid, _birth: False)
    monkeypatch.setattr("agent_bridge.live_exact_end_exec.os.getpgrp", lambda: 1, raising=False)
    killpg_hits: list[int] = []

    def _surviving_killpg(pgid: int, _sig: int) -> None:
        killpg_hits.append(pgid)

    monkeypatch.setattr("agent_bridge.live_exact_end_exec.os.killpg", _surviving_killpg, raising=False)
    # Live / unreadable-identity leader (os.kill returns None -> PID exists): refuse to signal!
    monkeypatch.setattr("agent_bridge.live_exact_end_exec.os.kill", lambda _pid, _sig: None)
    unreadable_live = SimpleNamespace(pid=5555, returncode=None, kill=lambda: None)
    assert asyncio.run(
        live_exec.cleanup_end_subprocess(
            unreadable_live, _FakeJob(), owned_pgid=5555, leader_start="birth-5555",  # type: ignore[arg-type]
        )
    ) is False
    assert killpg_hits == []

    # Reaped leader AND os.kill(5555, 0) -> ProcessLookupError (PID absent, PGID still pinned by child):
    def _pid_absent(_pid: int, _sig: int) -> None:
        raise ProcessLookupError()

    monkeypatch.setattr("agent_bridge.live_exact_end_exec.os.kill", _pid_absent)
    assert asyncio.run(
        live_exec.cleanup_end_subprocess(
            exited_proc, _FakeJob(), owned_pgid=5555, leader_start="birth-5555",  # type: ignore[arg-type]
        )
    ) is False
    assert 5555 in killpg_hits  # Safely signaled surviving descendants after confirmed leader exit!

    # Now let killpg clear the surviving descendant so group_gone flips True on next check!
    descendant_alive = [True]

    def _clearing_killpg(pgid: int, _sig: int) -> None:
        if pgid == 5555:
            descendant_alive[0] = False

    monkeypatch.setattr("agent_bridge.live_exact_end_exec.os.killpg", _clearing_killpg, raising=False)
    monkeypatch.setattr("agent_bridge.hosted_cleanup_pending.group_gone", lambda _pgid, _birth: not descendant_alive[0])
    assert asyncio.run(
        live_exec.cleanup_end_subprocess(
            exited_proc, _FakeJob(), owned_pgid=5555, leader_start="birth-5555",  # type: ignore[arg-type]
        )
    ) is True
    monkeypatch.setattr("agent_bridge.hosted_cleanup_pending.group_gone", lambda _pgid, _birth: True)

    # 1c. Still-running child whose wait() times out must return False (never report cleanup success).
    async def hang_wait() -> int:
        raise TimeoutError("wait timed out")

    stuck_proc = SimpleNamespace(pid=5556, returncode=None, kill=lambda: None, wait=hang_wait)
    assert asyncio.run(
        live_exec.cleanup_end_subprocess(
            stuck_proc, _FakeJob(), owned_pgid=5556, leader_start="birth-5556", grace=0.05,  # type: ignore[arg-type]
        )
    ) is False

    # 2. Without a verified leader_start (e.g. birth query failed) and a still-live group,
    # no blind group kill runs AND cleanup returns False (retaining fence ownership!).
    pinned_calls.clear()
    monkeypatch.setattr("agent_bridge.live_exact_end_exec.os.killpg", lambda _pgid, _sig: None, raising=False)
    assert asyncio.run(
        live_exec.cleanup_end_subprocess(
            exited_proc, _FakeJob(), owned_pgid=5555, leader_start=None,  # type: ignore[arg-type]
        )
    ) is False
    assert pinned_calls == []
    # Once os.killpg(5555, 0) raises ProcessLookupError (group confirmed gone), cleanup succeeds.
    def _gone_killpg(_pgid: int, _sig: int) -> None:
        raise ProcessLookupError()

    monkeypatch.setattr("agent_bridge.live_exact_end_exec.os.killpg", _gone_killpg, raising=False)
    assert asyncio.run(
        live_exec.cleanup_end_subprocess(
            exited_proc, _FakeJob(), owned_pgid=5555, leader_start=None,  # type: ignore[arg-type]
        )
    ) is True

    # 2b. On Windows, require_job=True failure returns native_end_owner_unavailable without resuming helper.
    monkeypatch.setattr("agent_bridge.live_exact_end_exec.sys.platform", "win32")
    saw_require_job: list[bool] = []

    async def failing_job_spawn(*_args: Any, **kwargs: Any) -> tuple[Any, Any]:
        saw_require_job.append(bool(kwargs.get("require_job")))
        raise OSError("AssignProcessToJobObject failed")

    monkeypatch.setattr(
        "agent_bridge.session_lifecycle_cli._agent_worktrees_launch_prefix",
        lambda: ["agent-worktrees"],
    )
    job_fail = asyncio.run(
        live_exec.invoke_worktrees_end_session(
            project=None,
            worktree_id="wt-job",
            session_id="s-job",
            dry_run=False,
            force=False,
            timeout=5.0,
            spawner=failing_job_spawn,
        )
    )
    assert job_fail["ok"] is False
    assert job_fail["code"] == "native_end_owner_unavailable"
    assert saw_require_job == [True]

    # 2c. On Windows, an exited leader with an unsettled descendant (job.terminate_and_wait times out)
    # returns False and retains the Job handle until terminate_and_wait succeeds!
    job_wait_calls = [0]

    class _SettlingJob:
        def __init__(self) -> None:
            self.closed = False

        def terminate_and_wait(self, _timeout: float) -> None:
            job_wait_calls[0] += 1
            if job_wait_calls[0] == 1:
                raise TimeoutError("descendant still running in job")
            self.closed = True

        def close(self) -> None:
            self.closed = True

    win_job = _SettlingJob()
    assert asyncio.run(
        live_exec.cleanup_end_subprocess(exited_proc, win_job, grace=0.05)  # type: ignore[arg-type]
    ) is False
    assert win_job.closed is False  # Handle retained for retry!
    assert asyncio.run(
        live_exec.cleanup_end_subprocess(exited_proc, win_job, grace=0.05)  # type: ignore[arg-type]
    ) is True
    assert win_job.closed is True

    # 2d. Job terminate_and_wait succeeds & closes handle, then child wait times out ->
    # cleanup_state preserves job_settled=True so retry/settlement does NOT re-call closed Job!
    class _SingleCloseJob:
        def __init__(self) -> None:
            self.calls = 0
            self.closed = False

        def terminate_and_wait(self, _timeout: float) -> None:
            if self.closed:
                raise RuntimeError("JobHandle already closed")
            self.calls += 1
            self.closed = True

        def close(self) -> None:
            self.closed = True

    single_job = _SingleCloseJob()
    slow_child: Any = SimpleNamespace(pid=5557, returncode=None, kill=lambda: None, wait=hang_wait)
    c_state: dict[str, Any] = {"job_settled": False}
    assert asyncio.run(
        live_exec.cleanup_end_subprocess(slow_child, single_job, grace=0.05, cleanup_state=c_state)
    ) is False
    assert c_state["job_settled"] is True
    assert single_job.calls == 1
    # Once child exits, retry succeeds WITHOUT calling terminate_and_wait on the already-closed Job!
    slow_child.returncode = -9
    assert asyncio.run(
        live_exec.cleanup_end_subprocess(slow_child, single_job, grace=0.05, cleanup_state=c_state)
    ) is True
    assert single_job.calls == 1

    # 2d-b. Simultaneous settlement worker + request retry on the same unresolved Windows Job entry
    # serialize per entry so terminate_and_wait and custody release run strictly once!
    import threading as _th

    race_entered = _th.Event()
    race_release = _th.Event()
    race_calls = [0]

    class _SerializedJob:
        def terminate_and_wait(self, _timeout: float) -> None:
            race_calls[0] += 1
            race_entered.set()
            race_release.wait(1.0)

        def close(self) -> None:
            pass

    race_mgr = SimpleNamespace(_active_acquisitions=1)
    race_fence = live_state.live_end_fence_scope("s-ser", "wt-ser")
    race_fence.__enter__()
    live_exec._UNRESOLVED_CLEANUPS[("s-ser", "wt-ser")] = {
        "session_id": "s-ser",
        "worktree_id": "wt-ser",
        "proc": SimpleNamespace(pid=5559, returncode=0),
        "job": _SerializedJob(),
        "job_settled": False,
        "pid": 5559,
        "owned_pgid": None,
        "leader_start": None,
        "fence_cm": race_fence,
        "manager": race_mgr,
        "lock": _th.Lock(),
    }
    results_ser: list[int] = []

    def _run_settle() -> None:
        results_ser.append(live_exec.settle_unresolved_cleanups(session_id="s-ser"))

    t_a = _th.Thread(target=_run_settle)
    t_b = _th.Thread(target=_run_settle)
    t_a.start()
    assert race_entered.wait(2.0)
    t_b.start()
    time.sleep(0.05)
    race_release.set()
    t_a.join(2.0)
    t_b.join(2.0)
    assert race_calls[0] == 1
    assert sorted(results_ser) == [0, 1]
    assert race_mgr._active_acquisitions == 0
    assert live_state.live_end_fence_active("s-ser") is False

    # 2d-c. Hung Windows helper (proc.returncode is None) whose Job becomes terminable after
    # retry exhaustion: settle_unresolved_cleanups retries Job termination BEFORE checking
    # proc.returncode, terminating the Job and releasing custody once the child exits!
    hung_proc: Any = SimpleNamespace(pid=5560, returncode=None)
    hung_mgr = SimpleNamespace(_active_acquisitions=1)
    hung_fence = live_state.live_end_fence_scope("s-hung", "wt-hung")
    hung_fence.__enter__()
    hung_term_calls = [0]

    class _LateTerminableJob:
        def terminate_and_wait(self, _timeout: float) -> None:
            hung_term_calls[0] += 1
            if hung_term_calls[0] == 1:
                raise TimeoutError("transient termination failure")
            hung_proc.returncode = -9

        def close(self) -> None:
            pass

    live_exec._UNRESOLVED_CLEANUPS[("s-hung", "wt-hung")] = {
        "session_id": "s-hung",
        "worktree_id": "wt-hung",
        "proc": hung_proc,
        "job": _LateTerminableJob(),
        "job_settled": False,
        "pid": 5560,
        "owned_pgid": None,
        "leader_start": None,
        "fence_cm": hung_fence,
        "manager": hung_mgr,
        "lock": _th.Lock(),
    }
    assert live_exec.settle_unresolved_cleanups(session_id="s-hung") == 0
    assert live_state.live_end_fence_active("s-hung") is True
    assert hung_term_calls[0] == 1
    assert live_exec.settle_unresolved_cleanups(session_id="s-hung") == 1
    assert hung_term_calls[0] == 2
    assert live_state.live_end_fence_active("s-hung") is False
    assert hung_mgr._active_acquisitions == 0

    # 2e. Delayed spawn exceeding the single request deadline holds fence + drain count
    # IMMEDIATELY on timeout (zero gap) and releases cleanly on late completion or spawn error!
    spawn_started = asyncio.Event()
    release_spawn = asyncio.Event()
    late_job = _SingleCloseJob()
    late_proc: Any = SimpleNamespace(pid=5558, returncode=0, kill=lambda: None)
    spawn_mgr = SimpleNamespace(_active_acquisitions=0)

    async def slow_spawn(*_args: Any, **_kwargs: Any) -> tuple[Any, Any]:
        spawn_started.set()
        await release_spawn.wait()
        return late_proc, late_job

    async def exercise_slow_spawn() -> None:
        res_slow = await live_exec.invoke_worktrees_end_session(
            project=None,
            worktree_id="wt-slowspawn",
            session_id="s-slowspawn",
            dry_run=False,
            force=False,
            timeout=0.08,
            manager=spawn_mgr,
            spawner=slow_spawn,
        )
        assert res_slow["ok"] is False
        assert res_slow["code"] == "native_end_unconfirmed"
        # Fence and drain count MUST already be held while spawn_task is still pending!
        assert live_state.live_end_fence_active("s-slowspawn") is True
        assert spawn_mgr._active_acquisitions == 1
        release_spawn.set()
        for _ in range(50):
            if late_job.closed and not live_state.live_end_fence_active("s-slowspawn"):
                break
            await asyncio.sleep(0.02)
        assert late_job.closed is True
        assert live_state.live_end_fence_active("s-slowspawn") is False
        assert spawn_mgr._active_acquisitions == 0

        # If a slow spawn later fails with OSError, pending fence + drain count still release!
        release_err = asyncio.Event()

        async def slow_fail_spawn(*_args: Any, **_kwargs: Any) -> tuple[Any, Any]:
            await release_err.wait()
            raise OSError("spawn failed late")

        res_err = await live_exec.invoke_worktrees_end_session(
            project=None,
            worktree_id="wt-slowerr",
            session_id="s-slowerr",
            dry_run=False,
            force=False,
            timeout=0.08,
            manager=spawn_mgr,
            spawner=slow_fail_spawn,
        )
        assert res_err["ok"] is False
        assert live_state.live_end_fence_active("s-slowerr") is True
        assert spawn_mgr._active_acquisitions == 1
        release_err.set()
        for _ in range(50):
            if not live_state.live_end_fence_active("s-slowerr"):
                break
            await asyncio.sleep(0.02)
        assert live_state.live_end_fence_active("s-slowerr") is False
        assert spawn_mgr._active_acquisitions == 0

        # 2f. Cancellation DURING timeout cleanup must NOT close Job early or drop fence/drain count!
        cleanup_entered = asyncio.Event()
        release_cleanup = asyncio.Event()
        mid_job = _SingleCloseJob()

        async def hang_comm() -> tuple[bytes, bytes]:
            await asyncio.sleep(30)
            return b"", b""

        mid_proc: Any = SimpleNamespace(pid=5561, returncode=None, communicate=hang_comm, kill=lambda: None)

        async def mid_spawn(*_a: Any, **_kw: Any) -> tuple[Any, Any]:
            return mid_proc, mid_job

        real_cleanup = live_exec.cleanup_end_subprocess

        async def slow_cleanup(*_a: Any, **_kw: Any) -> bool:
            cleanup_entered.set()
            await release_cleanup.wait()
            return True

        monkeypatch.setattr(live_exec, "cleanup_end_subprocess", slow_cleanup)
        try:
            mid_task = asyncio.create_task(
                live_exec.invoke_worktrees_end_session(
                    project=None,
                    worktree_id="wt-midcan",
                    session_id="s-midcan",
                    dry_run=False,
                    force=False,
                    timeout=0.05,
                    manager=spawn_mgr,
                    spawner=mid_spawn,
                )
            )
            await asyncio.wait_for(cleanup_entered.wait(), 2.0)
            mid_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await mid_task
            # Job must NOT be closed yet and fence + drain count MUST remain held!
            assert mid_job.closed is False
            assert live_state.live_end_fence_active("s-midcan") is True
            assert spawn_mgr._active_acquisitions == 1
            release_cleanup.set()
            for _ in range(50):
                if not live_state.live_end_fence_active("s-midcan"):
                    break
                await asyncio.sleep(0.02)
            assert mid_job.closed is True
            assert live_state.live_end_fence_active("s-midcan") is False
            assert spawn_mgr._active_acquisitions == 0
        finally:
            monkeypatch.setattr(live_exec, "cleanup_end_subprocess", real_cleanup)

        # 2g. Off-loop settlement marshals _active_acquisitions decrement back to the owning loop,
        # so a concurrent event-loop increment is never overwritten with zero!
        loop_mgr = SimpleNamespace(_active_acquisitions=1)
        loop_fence = live_state.live_end_fence_scope("s-loopdec", "wt-ld")
        loop_fence.__enter__()
        live_exec._UNRESOLVED_CLEANUPS[("s-loopdec", "wt-ld")] = {
            "session_id": "s-loopdec",
            "worktree_id": "wt-ld",
            "proc": SimpleNamespace(pid=5562, returncode=0),
            "job": _SingleCloseJob(),
            "job_settled": True,
            "pid": 5562,
            "owned_pgid": None,
            "leader_start": None,
            "fence_cm": loop_fence,
            "manager": loop_mgr,
            "loop": asyncio.get_running_loop(),
            "lock": _th.Lock(),
        }
        # Simulate another helper starting on the event loop concurrently with off-loop settlement.
        loop_mgr._active_acquisitions += 1
        await asyncio.to_thread(live_exec.settle_unresolved_cleanups, session_id="s-loopdec")
        await asyncio.sleep(0)  # Let call_soon_threadsafe callback run on the event loop.
        assert loop_mgr._active_acquisitions == 1
        assert live_state.live_end_fence_active("s-loopdec") is False

        # 2h. OSError from proc.communicate() routes through _run_cleanup_safely() and returns unconfirmed!
        oserr_job = _SingleCloseJob()

        async def broken_pipe_comm() -> tuple[bytes, bytes]:
            raise OSError("broken pipe")

        oserr_proc: Any = SimpleNamespace(
            pid=5563, returncode=0, communicate=broken_pipe_comm, kill=lambda: None,
        )

        async def oserr_spawn(*_a: Any, **_kw: Any) -> tuple[Any, Any]:
            return oserr_proc, oserr_job

        res_oserr = await live_exec.invoke_worktrees_end_session(
            project=None,
            worktree_id="wt-oserr",
            session_id="s-oserr",
            dry_run=False,
            force=False,
            timeout=2.0,
            spawner=oserr_spawn,
        )
        assert res_oserr["ok"] is False
        assert res_oserr["code"] == "native_end_unconfirmed"
        assert oserr_job.closed is True

        # 2i. Cancelling a deferred retry task DURING job.terminate_and_wait() preserves
        # job_settled=True once the in-flight worker completes, so settle_unresolved_cleanups
        # never calls terminate_and_wait on the already-closed Job handle!
        term_entered = _th.Event()
        term_release = _th.Event()
        mid_term_calls = [0]

        class _MidCancelJob:
            def __init__(self) -> None:
                self.closed = False

            def terminate_and_wait(self, _timeout: float) -> None:
                if self.closed:
                    raise RuntimeError("JobHandle already closed")
                mid_term_calls[0] += 1
                term_entered.set()
                term_release.wait(2.0)
                self.closed = True

            def close(self) -> None:
                self.closed = True

        mc_job = _MidCancelJob()
        mc_proc: Any = SimpleNamespace(pid=5564, returncode=None, kill=lambda: None, wait=hang_wait)
        mc_mgr = SimpleNamespace(_active_acquisitions=0)
        before_mc = set(live_exec._DEFERRED_CLEANUP_TASKS)
        live_exec.schedule_deferred_cleanup(
            "s-midterm",
            "wt-mt",
            mc_proc,
            mc_job,
            owned_pgid=None,
            leader_start=None,
            manager=mc_mgr,
            retry_interval=0.01,
            max_attempts=5,
        )
        mc_tasks = live_exec._DEFERRED_CLEANUP_TASKS - before_mc
        assert len(mc_tasks) == 1
        t_mc = next(iter(mc_tasks))
        # Wait until the worker thread is actively inside job.terminate_and_wait!
        for _ in range(100):
            if term_entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert term_entered.is_set()
        t_mc.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_mc
        # Release the worker -> it closes the Job and records job_settled=True under shared lock!
        term_release.set()
        mc_proc.returncode = -9
        await asyncio.to_thread(live_exec.settle_unresolved_cleanups, session_id="s-midterm")
        await asyncio.sleep(0)
        assert mid_term_calls[0] == 1  # Never re-called on closed JobHandle!
        assert live_state.live_end_fence_active("s-midterm") is False
        assert mc_mgr._active_acquisitions == 0

    asyncio.run(exercise_slow_spawn())
    monkeypatch.setattr("agent_bridge.live_exact_end_exec.sys.platform", "linux")

    # 3. When kill_pinned_group returns False, do NOT kill the leader alone and keep the fence held
    # via schedule_deferred_cleanup until a subsequent retry succeeds!
    leader_killed = [False]
    attempts = [0]

    def fail_then_succeed(pgid: int, leader_start: str) -> bool:
        attempts[0] += 1
        return attempts[0] >= 5  # Fails all 3 initial attempts, succeeds on 2nd deferred retry

    monkeypatch.setattr("agent_bridge.procgroup.kill_pinned_group", fail_then_succeed)
    class _LiveProc:
        def __init__(self, pid: int) -> None:
            self.pid = pid
            self.returncode: int | None = None

        def kill(self) -> None:
            leader_killed[0] = True

        async def wait(self) -> int:
            self.returncode = -9
            return -9

    live_proc = _LiveProc(6666)

    async def exercise_deferred() -> None:
        ok = await live_exec.cleanup_end_subprocess(
            live_proc, _FakeJob(), owned_pgid=6666, leader_start="birth-6666",
        )
        assert ok is False
        assert leader_killed[0] is False
        live_exec.schedule_deferred_cleanup(
            "s-def",
            "wt-def",
            live_proc,
            _FakeJob(),
            owned_pgid=6666,
            leader_start="birth-6666",
            retry_interval=0.02,
            max_attempts=10,
        )
        assert live_state.live_end_fence_active("s-def") is True
        # Wait for deferred retry task to succeed and release the fence.
        for _ in range(50):
            if not live_state.live_end_fence_active("s-def"):
                break
            await asyncio.sleep(0.02)
        assert live_state.live_end_fence_active("s-def") is False
        assert leader_killed[0] is True

        # 4. Retry exhaustion transfers ownership (fence + drain count) to _UNRESOLVED_CLEANUPS,
        # blocks a new end/stop helper and keeps SessionManager.drain() reporting drained=False
        # until the helper and group later exit!
        monkeypatch.setattr("agent_bridge.procgroup.kill_pinned_group", lambda _p, _b: False)
        monkeypatch.setattr("agent_bridge.hosted_cleanup_pending.hold", lambda *_a, **_kw: None)
        released_nonces: list[tuple[str, str]] = []

        def _record_release(sid: str, nonce: str) -> bool:
            released_nonces.append((sid, nonce))
            return True

        monkeypatch.setattr("agent_bridge.hosted_cleanup_pending.release", _record_release)
        fake_mgr = SimpleNamespace(_active_acquisitions=0)
        exhaust_proc: Any = SimpleNamespace(pid=7777, returncode=None, kill=lambda: None, wait=hang_wait)
        live_exec.schedule_deferred_cleanup(
            "s-exh",
            "wt-exh",
            exhaust_proc,
            _FakeJob(),
            owned_pgid=7777,
            leader_start="birth-7777",
            manager=fake_mgr,
            retry_interval=0.01,
            max_attempts=1,
        )
        for _ in range(50):
            if ("s-exh", "wt-exh") in live_exec._UNRESOLVED_CLEANUPS:
                break
            await asyncio.sleep(0.02)
        assert ("s-exh", "wt-exh") in live_exec._UNRESOLVED_CLEANUPS
        assert live_state.live_end_fence_active("s-exh") is True
        assert fake_mgr._active_acquisitions == 1  # Drain accounting stays active while unresolved!
        # Now simulate the helper exiting later: off-loop settlement worker releases fence + drain count!
        exhaust_proc.returncode = -9
        live_exec._SETTLE_WAKE.set()
        for _ in range(50):
            if not live_state.live_end_fence_active("s-exh"):
                break
            await asyncio.sleep(0.02)
        assert live_state.live_end_fence_active("s-exh") is False
        assert ("s-exh", "wt-exh") not in live_exec._UNRESOLVED_CLEANUPS
        assert fake_mgr._active_acquisitions == 0
        assert released_nonces == [("s-exh", "live-end-7777")]

        # 5. Task cancellation also transfers ownership to _UNRESOLVED_CLEANUPS and keeps fence held!
        cancel_proc: Any = SimpleNamespace(pid=8888, returncode=None, kill=lambda: None, wait=hang_wait)
        before_tasks = set(live_exec._DEFERRED_CLEANUP_TASKS)
        live_exec.schedule_deferred_cleanup(
            "s-can",
            "wt-can",
            cancel_proc,
            _FakeJob(),
            owned_pgid=8888,
            leader_start="birth-8888",
            manager=fake_mgr,
            retry_interval=5.0,
            max_attempts=10,
        )
        new_tasks = live_exec._DEFERRED_CLEANUP_TASKS - before_tasks
        assert len(new_tasks) == 1
        t_can = next(iter(new_tasks))
        t_can.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_can
        assert ("s-can", "wt-can") in live_exec._UNRESOLVED_CLEANUPS
        assert live_state.live_end_fence_active("s-can") is True
        assert fake_mgr._active_acquisitions == 1
        # Simulate eventual helper exit -> off-loop worker settles and releases fence & drain count.
        cancel_proc.returncode = -9
        live_exec._SETTLE_WAKE.set()
        for _ in range(50):
            if not live_state.live_end_fence_active("s-can"):
                break
            await asyncio.sleep(0.02)
        assert live_state.live_end_fence_active("s-can") is False
        assert fake_mgr._active_acquisitions == 0

    asyncio.run(exercise_deferred())


def test_startup_readiness_waiter_refused_after_retirement_fence_activates(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register_live(tmp_db, session_id="s-ready", worktree_id="wt-ready", turn_state="idle")
    app = _make_app(tmp_db)
    readiness_entered = asyncio.Event()
    release_readiness = asyncio.Event()

    async def slow_startup_message(*_a: Any, **_kw: Any) -> tuple[str, str | None]:
        readiness_entered.set()
        await release_readiness.wait()
        return "startup:prompt:ready", "s-ready"

    monkeypatch.setattr(
        "agent_bridge.routes.live_startup_controls.startup_message", slow_startup_message,
    )

    async def exercise() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://fixture",
        ) as api:
            send_task = asyncio.create_task(
                api.post(
                    "/api/v1/live-sessions/s-ready/messages",
                    json={
                        "sender": "peer",
                        "body": "post-readiness prompt",
                        "plugin_readiness": {"owner": "bridge", "plugins": []},
                    },
                )
            )
            await asyncio.wait_for(readiness_entered.wait(), 2.0)
            with live_state.live_end_fence_scope("s-ready", "wt-ready"):
                release_readiness.set()
                resp = await asyncio.wait_for(send_task, 2.0)
            assert resp.status_code == 409
            assert resp.json()["detail"]["code"] == "session_teardown_active"
            assert live_state.count_exact_pending_live_messages(tmp_db, "s-ready") == 0

    asyncio.run(exercise())


def test_incarnation_change_clears_stale_subagents_while_heartbeat_preserves_them_and_preflight_protects_host_and_budget(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Crash/resume incarnation change clears stale _ACTIVE_SUBAGENTS; same-PID heartbeat keeps them.
    _register_live(
        tmp_db, session_id="s-crash", worktree_id="wt-crash",
        pid=1001, started_at=1700000000.0, turn_state="idle",
    )
    live_state.record_live_subagent_events(
        "s-crash", [{"id": "sub-c1", "type": "subagent.started", "agentId": "orphan-sub"}],
    )
    assert live_state.active_live_subagents("s-crash") == ["orphan-sub"]
    # Ordinary heartbeat with same pid/start preserves active subagent.
    assert live_state.register_live_session_fenced(
        tmp_db, "s-crash", machine="box-local", cwd="/tmp/wt-crash", worktree_id="wt-crash",
        repo="example", branch="worktree/wt-crash", pid=1001, role="worker",
        now=time.time(), process_started_at=1700000000.0,
    ) == "live"
    assert live_state.active_live_subagents("s-crash") == ["orphan-sub"]
    # Simulate dead prior process (expired) resumed under a new process incarnation (pid=2002).
    tmp_db.execute_write("UPDATE live_sessions SET status='expired' WHERE session_id='s-crash'")
    assert live_state.register_live_session_fenced(
        tmp_db, "s-crash", machine="box-local", cwd="/tmp/wt-crash", worktree_id="wt-crash",
        repo="example", branch="worktree/wt-crash", pid=2002, role="worker",
        now=time.time(), process_started_at=1700000500.0,
    ) == "live"
    assert live_state.active_live_subagents("s-crash") == []

    # 2. Standalone Host + absent mux refuses via dry_run=True preflight without invoking mutating end-session.
    _register_live(tmp_db, session_id="s-host", worktree_id="wt-host", turn_state="idle")
    monkeypatch.setattr(
        live_end, "_observe_matching_standalone_hosts", lambda *_a: ([(8888, "b8888")], True),
    )
    invocations: list[bool] = []

    async def record_wt(**kw: Any) -> dict[str, Any]:
        invocations.append(bool(kw["dry_run"]))
        return {"ok": True, "dry_run": kw["dry_run"], "already_gone": True, "method": "already_gone"}

    monkeypatch.setattr(live_end, "_invoke_worktrees_end_session", record_wt)
    with TestClient(_make_app(tmp_db)) as api:
        r = api.post("/api/v1/live-sessions/s-host/end/exact", json={"worktree_id": "wt-host"})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "native_end_owner_unsupported"
    assert invocations == [True]  # Only read-only preflight ran; mutating dry_run=False never ran!

    # 3. Exhausted request deadline refuses before invoking agent-worktrees.
    monkeypatch.setattr(live_end, "_observe_matching_standalone_hosts", lambda *_a: ([], True))
    monkeypatch.setattr(live_end, "_LIVE_END_TIMEOUT_SECONDS", 0.0)
    monkeypatch.setattr(
        live_end,
        "_invoke_worktrees_end_session",
        AsyncMock(side_effect=AssertionError("must not invoke end-session after deadline expired")),
    )
    with TestClient(_make_app(tmp_db)) as api:
        expired = api.post("/api/v1/live-sessions/s-host/end/exact", json={"worktree_id": "wt-host"})
    assert expired.status_code == 409
    assert expired.json()["detail"]["code"] == "native_end_lifecycle_busy"

    # 4. Transcript OSError fails closed in live_exact_end_state.
    tx = tmp_path / "session-state" / "s-err"
    tx.mkdir(parents=True, exist_ok=True)
    (tx / "events.jsonl").write_text(json.dumps({"type": "session.start"}) + "\n", encoding="utf-8")
    monkeypatch.setattr(Path, "open", lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("locked")))
    assert live_state.transcript_busy_reason("s-err") == "transcript unreadable"


def test_live_exact_end_is_counted_in_session_manager_drain_accounting(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.session_manager import SessionManager

    _register_live(tmp_db, session_id="s-drain", worktree_id="wt-drain", turn_state="idle")
    app = _make_app(tmp_db)
    manager = SessionManager(tmp_db)
    manager._host_index = None
    app.state.session_manager = manager

    async def exercise() -> None:
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow_wt(**_kw: Any) -> dict[str, Any]:
            entered.set()
            await release.wait()
            return {"ok": True, "dry_run": False, "ended": True, "already_gone": False, "method": "graceful"}

        monkeypatch.setattr(live_end, "_invoke_worktrees_end_session", slow_wt)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://fixture",
        ) as api:
            ending = asyncio.create_task(
                api.post("/api/v1/live-sessions/s-drain/end/exact", json={"worktree_id": "wt-drain"})
            )
            await asyncio.wait_for(entered.wait(), 2.0)
            # While end-session is active, SessionManager.drain() must NOT report drained=True!
            mid = await manager.drain(timeout=0.05, poll=0.01)
            assert mid["drained"] is False
            release.set()
            resp = await asyncio.wait_for(ending, 2.0)
            assert resp.status_code == 200
            # After end-session finishes and releases its count, drain completes cleanly.
            after = await manager.drain(timeout=0.2, poll=0.01)
            assert after["drained"] is True

    asyncio.run(exercise())


def test_exact_stop_refuses_queued_prompts_and_aliases_stay_protected_after_end_and_stop(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Exact stop refuses when a queued undelivered inbox prompt exists and preserves it.
    _register_live(tmp_db, session_id="s-qstop", worktree_id="wt-qstop", turn_state="idle")
    tmp_db.enqueue_live_message("s-qstop", sender="peer", body="preserve me", now=time.time())
    wt_mock = AsyncMock(side_effect=AssertionError("stop must refuse before calling worktrees"))
    monkeypatch.setattr(live_end, "_invoke_worktrees_end_session", wt_mock)
    with TestClient(_make_app(tmp_db)) as api:
        r = api.post("/api/v1/live-sessions/s-qstop/stop/exact", json={"worktree_id": "wt-qstop"})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "native_stop_pending_prompts"
    assert live_state.count_exact_pending_live_messages(tmp_db, "s-qstop") == 1

    # 2. Retired alias stays rejected after exact stop (same incarnation).
    _register_live(tmp_db, session_id="s-cur-stop", worktree_id="wt-astop", turn_state="idle")
    tmp_db.execute_write(
        "INSERT INTO live_session_aliases(alias_session_id, target_session_id, created_at) VALUES (?,?,?)",
        ("s-old-stop", "s-cur-stop", time.time()),
    )
    monkeypatch.setattr(
        live_end,
        "_invoke_worktrees_end_session",
        AsyncMock(return_value={"ok": True, "dry_run": False, "ended": True, "already_gone": False, "method": "graceful"}),
    )
    with TestClient(_make_app(tmp_db)) as api:
        stopped = api.post("/api/v1/live-sessions/s-cur-stop/stop/exact", json={"worktree_id": "wt-astop"})
        assert stopped.status_code == 200
        late_alias_stop = api.post(
            "/api/v1/live-sessions",
            json={"session_id": "s-old-stop", "worktree_id": "wt-astop", "pid": 12345, "process_started_at": 1700000000.0},
        )
        assert late_alias_stop.status_code == 409
        assert late_alias_stop.json()["detail"]["reason"] == "taken-over"

    # 3. Retired alias stays rejected after exact end even when CLI deregistered during graceful exit.
    _register_live(tmp_db, session_id="s-cur-end", worktree_id="wt-aend", turn_state="idle")
    tmp_db.execute_write(
        "INSERT INTO live_session_aliases(alias_session_id, target_session_id, created_at) VALUES (?,?,?)",
        ("s-old-end", "s-cur-end", time.time()),
    )
    # Undelivered exact_session=1 message on retired alias must be cleaned up on end without --if-idle
    # even when the current row self-deregisters during graceful exit!
    alias_msg_id = tmp_db.enqueue_live_message("s-old-end", sender="peer", body="stale-alias-msg", now=time.time())
    tmp_db.execute_write("UPDATE live_messages SET exact_session=1 WHERE id=?", (alias_msg_id,))

    async def deregister_during_end(**_kw: Any) -> dict[str, Any]:
        tmp_db.deregister_live_session("s-cur-end", pid=12345, process_started_at=1700000000.0)
        # Even after graceful deregistration drops live_session_aliases, retired alias s-old-end
        # MUST remain fenced through retirement commit so an id-only heartbeat cannot revive it!
        assert live_state.live_end_fence_active("s-old-end") is True
        return {"ok": True, "dry_run": False, "ended": True, "already_gone": False, "method": "graceful"}

    monkeypatch.setattr(live_end, "_invoke_worktrees_end_session", deregister_during_end)
    with TestClient(_make_app(tmp_db)) as api:
        ended = api.post("/api/v1/live-sessions/s-cur-end/end/exact", json={"worktree_id": "wt-aend"})
        assert ended.status_code == 200
        assert tmp_db.execute_read("SELECT id FROM live_messages WHERE id=?", (alias_msg_id,)) == []
        late_alias_end = api.post(
            "/api/v1/live-sessions",
            json={"session_id": "s-old-end", "worktree_id": "wt-aend", "pid": 12345, "process_started_at": 1700000000.0},
        )
        assert late_alias_end.status_code == 409
        assert late_alias_end.json()["detail"]["reason"] == "taken-over"

    # 4. Malformed interior JSON record in events.jsonl fails closed in transcript_busy_reason!
    bad_tx = Path(tmp_db.db_path).parent / "state-bad-tx"
    (bad_tx / "s-bad-tx").mkdir(parents=True)
    (bad_tx / "s-bad-tx" / "events.jsonl").write_text(
        json.dumps({"type": "session.idle"}) + "\n{bad json\n" + json.dumps({"type": "assistant.idle", "agentId": "sub"}) + "\n",
        encoding="utf-8",
    )
    assert live_state.transcript_busy_reason("s-bad-tx", state_dir=bad_tx) == "malformed transcript record"

    # 5. Non-detached async background shell stays busy across session.idle until completion!
    (bad_tx / "s-bgshell").mkdir(parents=True)
    bg_path = bad_tx / "s-bgshell" / "events.jsonl"
    bg_events = [
        {"type": "tool.execution_start", "data": {"toolCallId": "tc-1", "toolName": "bash", "arguments": {"command": "make", "mode": "async"}}},
        {"type": "tool.execution_complete", "data": {"toolCallId": "tc-1", "success": True, "result": {"content": "Command started in background with shellId: build-1"}}},
        {"type": "session.idle"},
    ]
    bg_path.write_text("\n".join(json.dumps(e) for e in bg_events) + "\n", encoding="utf-8")
    assert live_state.transcript_busy_reason("s-bgshell", state_dir=bad_tx) == "active background shell in transcript"
    # Once read_bash reports completion, transcript clears cleanly.
    bg_events.extend([
        {"type": "tool.execution_start", "data": {"toolCallId": "tc-2", "toolName": "read_bash", "arguments": {"shellId": "build-1"}}},
        {"type": "tool.execution_complete", "data": {"toolCallId": "tc-2", "success": True, "result": {"content": "<shellId: build-1 completed with exit code 0>"}}},
        {"type": "session.idle"},
    ])
    bg_path.write_text("\n".join(json.dumps(e) for e in bg_events) + "\n", encoding="utf-8")
    assert live_state.transcript_busy_reason("s-bgshell", state_dir=bad_tx) is None

    # 6. Armed manage_schedule prompt blocks across session.idle until stopped!
    (bad_tx / "s-sched").mkdir(parents=True)
    sc_path = bad_tx / "s-sched" / "events.jsonl"
    sc_events = [
        {"type": "tool.execution_start", "data": {"toolCallId": "sc-1", "toolName": "manage_schedule", "arguments": {"action": "create", "interval": "5m", "prompt": "check"}}},
        {"type": "tool.execution_complete", "data": {"toolCallId": "sc-1", "success": True, "result": {"content": "Created schedule id: 7"}}},
        {"type": "session.idle"},
    ]
    sc_path.write_text("\n".join(json.dumps(e) for e in sc_events) + "\n", encoding="utf-8")
    assert live_state.transcript_busy_reason("s-sched", state_dir=bad_tx) == "active scheduled prompt in transcript"
    sc_events.extend([
        {"type": "tool.execution_start", "data": {"toolCallId": "sc-2", "toolName": "manage_schedule", "arguments": {"action": "stop", "id": 7}}},
        {"type": "tool.execution_complete", "data": {"toolCallId": "sc-2", "success": True, "result": {"content": "Stopped schedule 7"}}},
        {"type": "session.idle"},
    ])
    sc_path.write_text("\n".join(json.dumps(e) for e in sc_events) + "\n", encoding="utf-8")
    assert live_state.transcript_busy_reason("s-sched", state_dir=bad_tx) is None


def test_pending_queue_reconcile_fenced_and_events_during_discovery_refuse_before_helper(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. pending-queue/reconcile refuses with 409 session_teardown_active while retirement is fenced.
    _register_live(tmp_db, session_id="s-rec", worktree_id="wt-rec", turn_state="idle")
    app = _make_app(tmp_db)
    app.state.ready = True
    app.state.shutting_down = False
    app.state.config = type("Cfg", (), {"bind": "127.0.0.1"})()
    with TestClient(app, client=("127.0.0.1", 50000)) as api:
        with live_state.live_end_fence_scope("s-rec", "wt-rec"):
            rec_resp = api.post(
                "/api/v1/live-sessions/s-rec/pending-queue/reconcile",
                json={"contract_version": 1, "worktree_id": "wt-rec", "consumer_incarnation": "inc-1"},
            )
    assert rec_resp.status_code == 409
    assert rec_resp.json()["detail"]["code"] == "session_teardown_active"

    # 2. A running turn or sub-agent ingested during Host discovery/project lookup refuses before helper!
    _register_live(tmp_db, session_id="s-disc", worktree_id="wt-disc", turn_state="idle")

    def mark_busy_during_host_discovery(_sid: str, _cwd: str | None) -> tuple[list[tuple[int, str]], bool]:
        tmp_db.update_live_turn_state("s-disc", turn_state="running", last_activity_at=time.time())
        return [], True

    monkeypatch.setattr(live_end, "_observe_matching_standalone_hosts", mark_busy_during_host_discovery)
    monkeypatch.setattr(
        live_end,
        "_invoke_worktrees_end_session",
        AsyncMock(side_effect=AssertionError("must not invoke helper after turn became running during discovery")),
    )
    with TestClient(_make_app(tmp_db)) as api:
        r = api.post(
            "/api/v1/live-sessions/s-disc/end/exact",
            json={"worktree_id": "wt-disc", "force": True},
        )
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "native_end_busy"

    # 3b. A subsequent end/stop request while an existing cleanup fence is held refuses
    # with native_end_lifecycle_busy without spawning a second helper, and dry-run skips settlement!
    _register_live(tmp_db, session_id="s-fenced-retry", worktree_id="wt-fr", turn_state="idle")
    settle_called = [0]

    def _count_settle(**_kw: Any) -> int:
        settle_called[0] += 1
        return 0

    monkeypatch.setattr("agent_bridge.live_exact_end_exec.settle_unresolved_cleanups", _count_settle)
    with TestClient(_make_app(tmp_db)) as api:
        with live_state.live_end_fence_scope("s-fenced-retry", "wt-fr"):
            r_dry = api.post(
                "/api/v1/live-sessions/s-fenced-retry/end/exact",
                json={"worktree_id": "wt-fr", "dry_run": True},
            )
            assert r_dry.status_code == 409
            assert r_dry.json()["detail"]["code"] == "native_end_lifecycle_busy"
            assert settle_called[0] == 0  # Dry-run MUST NOT mutate or settle unresolved cleanup!
            r_retry = api.post(
                "/api/v1/live-sessions/s-fenced-retry/end/exact",
                json={"worktree_id": "wt-fr", "force": True},
            )
    assert r_retry.status_code == 409
    assert r_retry.json()["detail"]["code"] == "native_end_lifecycle_busy"
    assert settle_called[0] == 1

    # 3. A busy event ingested DURING the final transcript scan is caught synchronously before helper!
    _register_live(tmp_db, session_id="s-txrace", worktree_id="wt-txrace", turn_state="idle")
    monkeypatch.setattr(live_end, "_observe_matching_standalone_hosts", lambda *_a: ([], True))
    scan_calls = [0]

    def busy_during_final_transcript_scan(sid: str) -> str | None:
        scan_calls[0] += 1
        if sid == "s-txrace" and scan_calls[0] == 2:
            live_state.record_live_subagent_events(
                "s-txrace", [{"id": "late-sub-ev", "type": "subagent.started", "agentId": "sub-late"}],
            )
        return None

    monkeypatch.setattr(live_end, "transcript_busy_reason", busy_during_final_transcript_scan)
    with TestClient(_make_app(tmp_db)) as api:
        r_tx = api.post(
            "/api/v1/live-sessions/s-txrace/end/exact",
            json={"worktree_id": "wt-txrace", "force": True},
        )
    assert r_tx.status_code == 409
    assert r_tx.json()["detail"]["code"] == "native_end_busy"
    assert scan_calls[0] == 2


def test_stalled_registration_or_custody_guard_respects_request_deadline_and_releases_fence(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    from agent_bridge.session_manager import SessionManager

    _register_live(tmp_db, session_id="s-stall-reg", worktree_id="wt-sreg", turn_state="idle")
    _register_live(tmp_db, session_id="s-stall-cust", worktree_id="wt-scust", turn_state="idle")
    app = _make_app(tmp_db)
    manager = SessionManager(tmp_db)
    manager._host_index = None
    app.state.session_manager = manager
    monkeypatch.setattr(live_end, "_LIVE_END_TIMEOUT_SECONDS", 0.15)

    # 1. Stalled registration guard returns 409 native_end_lifecycle_busy and releases fence & drain count.
    reg_held = threading.Event()
    release_reg = threading.Event()

    def hold_reg_guard() -> None:
        with live_state.live_registration_guard("s-stall-reg", "wt-sreg"):
            reg_held.set()
            release_reg.wait(2.0)

    t1 = threading.Thread(target=hold_reg_guard, daemon=True)
    t1.start()
    assert reg_held.wait(2.0)
    try:
        with TestClient(app) as api:
            r1 = api.post("/api/v1/live-sessions/s-stall-reg/end/exact", json={"worktree_id": "wt-sreg"})
        assert r1.status_code == 409
        assert r1.json()["detail"]["code"] == "native_end_lifecycle_busy"
        assert live_state.live_end_fence_active("s-stall-reg") is False
        assert getattr(manager, "_active_acquisitions", 0) == 0
    finally:
        release_reg.set()
        t1.join(2.0)

    # 2. Stalled inbox custody guard returns 409 native_end_lifecycle_busy and releases fence & drain count.
    cust_held = threading.Event()
    release_cust = threading.Event()

    def hold_cust_guard() -> None:
        with live_state.live_inbox_custody_guard("s-stall-cust"):
            cust_held.set()
            release_cust.wait(2.0)

    t2 = threading.Thread(target=hold_cust_guard, daemon=True)
    t2.start()
    assert cust_held.wait(2.0)
    try:
        with TestClient(app) as api:
            r2 = api.post("/api/v1/live-sessions/s-stall-cust/end/exact", json={"worktree_id": "wt-scust"})
        assert r2.status_code == 409
        assert r2.json()["detail"]["code"] == "native_end_lifecycle_busy"
        assert live_state.live_end_fence_active("s-stall-cust") is False
        assert getattr(manager, "_active_acquisitions", 0) == 0
    finally:
        release_cust.set()
        t2.join(2.0)


def test_subagent_rollover_transfer_and_started_control_disposition_fencing(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.routes import live_inbox as inbox_routes

    # 1. Same-process session-ID rollover transfers active & seen sub-agent bookkeeping.
    tmp_db.create_cli_mode_reservation("wt-roll", now=time.time())
    _register_live(
        tmp_db, session_id="s-roll-old", worktree_id="wt-roll", cwd="/tmp/wt-roll",
        pid=5050, started_at=1700001000.0, turn_state="idle",
    )
    live_state.record_live_subagent_events(
        "s-roll-old", [{"id": "ev-roll-1", "type": "subagent.started", "agentId": "sub-roll"}],
    )
    assert live_state.register_live_session_fenced(
        tmp_db, "s-roll-new", machine="box-local", cwd="/tmp/wt-roll", worktree_id="wt-roll",
        repo="example", branch="worktree/wt-roll", pid=5050, role="worker",
        now=time.time(), process_started_at=1700001000.0, local_machine="box-local",
    ) == "live"
    tmp_db.update_live_turn_state("s-roll-new", turn_state="idle", last_activity_at=time.time())
    assert live_state.active_live_subagents("s-roll-new") == ["sub-roll"]

    app = _make_app(tmp_db)
    app.state.ready = True
    app.state.shutting_down = False
    app.state.config = type("Cfg", (), {"bind": "127.0.0.1"})()
    app.include_router(inbox_routes.router)
    monkeypatch.setattr(
        live_end,
        "_invoke_worktrees_end_session",
        AsyncMock(return_value={"ok": True, "dry_run": True, "would_end": True, "already_gone": False, "method": "graceful"}),
    )
    with TestClient(app, client=("127.0.0.1", 50000)) as api:
        # Busy under rolled-over ID until subagent completes.
        busy = api.post(
            "/api/v1/live-sessions/s-roll-new/end/exact",
            json={"worktree_id": "wt-roll", "force": True, "dry_run": True},
        )
        assert busy.status_code == 409
        assert busy.json()["detail"]["code"] == "native_end_busy"

        live_state.record_live_subagent_events(
            "s-roll-new", [{"id": "ev-roll-2", "type": "subagent.completed", "agentId": "sub-roll"}],
        )
        # Redelivered old start ID after rollover stays deduplicated!
        live_state.record_live_subagent_events(
            "s-roll-new", [{"id": "ev-roll-1", "type": "subagent.started", "agentId": "sub-roll"}],
        )
        assert live_state.active_live_subagents("s-roll-new") == []
        ok = api.post(
            "/api/v1/live-sessions/s-roll-new/end/exact",
            json={"worktree_id": "wt-roll", "if_idle": True, "dry_run": True},
        )
        assert ok.status_code == 200

        # 2. A retained control with disposition_json.state='started' refuses end/stop as native_end_busy.
        _register_live(tmp_db, session_id="s-ctrl", worktree_id="wt-ctrl", turn_state="idle")
        msg_id = tmp_db.enqueue_live_message(
            "s-ctrl", sender="peer", body="mode", kind="control:set-mode", now=time.time(),
        )
        tmp_db.execute_write(
            "UPDATE live_messages SET disposition_json=? WHERE id=?",
            (json.dumps({"state": "started"}), msg_id),
        )
        ctrl_busy = api.post(
            "/api/v1/live-sessions/s-ctrl/end/exact",
            json={"worktree_id": "wt-ctrl", "force": True},
        )
        assert ctrl_busy.status_code == 409
        assert ctrl_busy.json()["detail"]["code"] == "native_end_busy"

        # 3. /retained-inbox/disposition with state='started' refuses 409 session_teardown_active while fenced.
        with live_state.live_end_fence_scope("s-ctrl", "wt-ctrl"):
            disp_resp = api.post(
                "/api/v1/live-sessions/s-ctrl/retained-inbox/disposition",
                json={
                    "contract": "retained-inbox-v1",
                    "binding": {"installation": "native-sdk-v1", "epoch": 1},
                    "consumer": {
                        "session_id": "s-ctrl",
                        "pid": 12345,
                        "process_started_at": 1700000000.0,
                        "incarnation": "inc-1",
                    },
                    "message_id": msg_id,
                    "state": "started",
                    "code": "mode_change",
                    "reason": "starting control",
                },
            )
        assert disp_resp.status_code == 409
        assert disp_resp.json()["detail"]["code"] == "session_teardown_active"


def test_predecessor_alias_custody_legacy_claimed_controls_and_nonblocking_enqueue(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    # 1. Retained handoff custody on a predecessor alias after rollover blocks end on current ID.
    tmp_db.create_cli_mode_reservation("wt-rcust", now=time.time())
    _register_live(
        tmp_db, session_id="s-rcust-old", worktree_id="wt-rcust", cwd="/tmp/wt-rcust",
        pid=6060, started_at=1700002000.0, turn_state="idle",
    )
    msg_old = tmp_db.enqueue_live_message("s-rcust-old", sender="peer", body="retained", now=time.time())
    tmp_db.execute_write(
        "UPDATE live_messages SET handoff_json=? WHERE id=?",
        (json.dumps({"handoff_id": "h-old"}), msg_old),
    )
    assert live_state.register_live_session_fenced(
        tmp_db, "s-rcust-new", machine="box-local", cwd="/tmp/wt-rcust", worktree_id="wt-rcust",
        repo="example", branch="worktree/wt-rcust", pid=6060, role="worker",
        now=time.time(), process_started_at=1700002000.0, local_machine="box-local",
    ) == "live"
    tmp_db.update_live_turn_state("s-rcust-new", turn_state="idle", last_activity_at=time.time())

    app = _make_app(tmp_db)
    with TestClient(app) as api:
        r_alias = api.post(
            "/api/v1/live-sessions/s-rcust-new/end/exact",
            json={"worktree_id": "wt-rcust", "force": True},
        )
        assert r_alias.status_code == 409
        assert r_alias.json()["detail"]["code"] == "native_end_custody_held"

        # 1b. Queued plain prompt retained under predecessor alias blocks end --if-idle and stop.
        tmp_db.create_cli_mode_reservation("wt-rpend", now=time.time())
        _register_live(
            tmp_db, session_id="s-rpend-old", worktree_id="wt-rpend", cwd="/tmp/wt-rpend",
            pid=6061, started_at=1700002010.0, turn_state="idle",
        )
        p_id = tmp_db.enqueue_live_message("s-rpend-old", sender="peer", body="queued", now=time.time())
        tmp_db.execute_write("UPDATE live_messages SET exact_session=1 WHERE id=?", (p_id,))
        assert live_state.register_live_session_fenced(
            tmp_db, "s-rpend-new", machine="box-local", cwd="/tmp/wt-rpend", worktree_id="wt-rpend",
            repo="example", branch="worktree/wt-rpend", pid=6061, role="worker",
            now=time.time(), process_started_at=1700002010.0, local_machine="box-local",
        ) == "live"
        tmp_db.update_live_turn_state("s-rpend-new", turn_state="idle", last_activity_at=time.time())
        r_p_end = api.post(
            "/api/v1/live-sessions/s-rpend-new/end/exact",
            json={"worktree_id": "wt-rpend", "if_idle": True},
        )
        assert r_p_end.status_code == 409
        assert r_p_end.json()["detail"]["code"] == "native_end_pending_prompts"
        r_p_stop = api.post(
            "/api/v1/live-sessions/s-rpend-new/stop/exact",
            json={"worktree_id": "wt-rpend"},
        )
        assert r_p_stop.status_code == 409
        assert r_p_stop.json()["detail"]["code"] == "native_stop_pending_prompts"

        # 2. Claimed legacy control with unknown outcome blocks end, and /controls returns [] while fenced.
        _register_live(tmp_db, session_id="s-lctrl", worktree_id="wt-lctrl", turn_state="idle")
        c_id = tmp_db.enqueue_live_message(
            "s-lctrl", sender="peer", body="mode", kind="control:set-mode", now=time.time(),
        )
        with live_state.live_end_fence_scope("s-lctrl", "wt-lctrl"):
            fenced_ctrl = api.get("/api/v1/live-sessions/s-lctrl/controls")
            assert fenced_ctrl.status_code == 200
            assert fenced_ctrl.json()["messages"] == []
        # Rollover alias control claim must also check the canonical successor's fence!
        tmp_db.enqueue_live_message(
            "s-rpend-new", sender="peer", body="mode-roll", kind="control:set-mode", now=time.time(),
        )
        with live_state.live_end_fence_scope("s-rpend-new", "wt-rpend"):
            assert live_state.claim_live_controls_fenced(
                tmp_db, "s-rpend-old", time.time(), 60.0,
            ) == []
            # Enqueue under old alias while rolled-over successor is fenced must retry under
            # successor's guard and refuse with 409 session_teardown_active!
            r_enq_alias = api.post(
                "/api/v1/live-sessions/s-rpend-old/messages",
                json={"sender": "peer", "body": "late prompt after rollover"},
            )
            assert r_enq_alias.status_code == 409
            assert r_enq_alias.json()["detail"]["code"] == "session_teardown_active"

            # ID-only registration for retired alias with clear_targeting_metadata=True while
            # canonical successor is fenced must ALSO refuse 409 without clearing its worktree!
            r_reg_alias = api.post(
                "/api/v1/live-sessions",
                json={"session_id": "s-rpend-old", "clear_targeting_metadata": True},
            )
            assert r_reg_alias.status_code == 409
            assert r_reg_alias.json()["detail"]["code"] == "session_teardown_active"
            still_bound = live_state.get_live_session_exact(tmp_db, "s-rpend-new")
            assert still_bound is not None and still_bound["worktree_id"] == "wt-rpend"

            # /mode producer AND status_notices.deliver_notice MUST also respect the retirement fence!
            r_mode_fenced = api.post(
                "/api/v1/live-sessions/s-rpend-new/mode",
                json={"mode": "autopilot", "sender": "peer"},
            )
            assert r_mode_fenced.status_code == 409
            assert r_mode_fenced.json()["detail"]["code"] == "session_teardown_active"

            from agent_bridge import status_notices

            tmp_db.execute_write(
                "INSERT INTO bridge_status_subscriptions "
                "(id, generation, watcher, selection, acked, unread, notice_epoch, notice_id, notice_error) "
                "VALUES (?, 'g1', ?, '{}', 0, 1, 1, NULL, NULL)",
                ("sub-fenced-1", "s-rpend-new"),
            )
            assert status_notices.deliver_notice(tmp_db, "sub-fenced-1") is None
            sub_check = tmp_db.execute_read(
                "SELECT notice_id FROM bridge_status_subscriptions WHERE id=?", ("sub-fenced-1",),
            )
            assert sub_check and sub_check[0]["notice_id"] is None

        # Contended custody guard on another thread makes deliver_notice return None immediately
        # (non-blocking) without stalling Bridge's event loop!
        held_notice = threading.Event()
        rel_notice = threading.Event()

        def hold_notice_guard() -> None:
            with live_state.live_inbox_custody_guard("s-rpend-new"):
                held_notice.set()
                rel_notice.wait(2.0)

        t_ng = threading.Thread(target=hold_notice_guard, daemon=True)
        t_ng.start()
        assert held_notice.wait(2.0)
        try:
            t0_n = time.monotonic()
            assert status_notices.deliver_notice(tmp_db, "sub-fenced-1") is None
            assert (time.monotonic() - t0_n) < 0.25
        finally:
            rel_notice.set()
            t_ng.join(2.0)
        # Keyed retry through old alias preserves original target identity (no idempotency_conflict!).
        r_key1 = api.post(
            "/api/v1/live-sessions/s-rpend-old/messages",
            json={"sender": "peer", "body": "idemp-retry", "idempotency_key": "k-alias-1"},
        )
        assert r_key1.status_code == 200
        r_key2 = api.post(
            "/api/v1/live-sessions/s-rpend-old/messages",
            json={"sender": "peer", "body": "idemp-retry", "idempotency_key": "k-alias-1"},
        )
        assert r_key2.status_code == 200
        assert r_key2.json()["message_id"] == r_key1.json()["message_id"]
        tmp_db.execute_write(
            "UPDATE live_messages SET claimed_at=? WHERE id=?", (time.time(), c_id),
        )
        r_ctrl = api.post(
            "/api/v1/live-sessions/s-lctrl/end/exact",
            json={"worktree_id": "wt-lctrl", "force": True},
        )
        assert r_ctrl.status_code == 409
        assert r_ctrl.json()["detail"]["code"] == "native_end_busy"

    # 3. Contended custody lock during POST /messages does not block unrelated GET /health on the event loop.
    _register_live(tmp_db, session_id="s-nonblock", worktree_id="wt-nb", turn_state="idle")
    held = threading.Event()
    release = threading.Event()

    def hold_lock() -> None:
        with live_state.live_inbox_custody_guard("s-nonblock"):
            held.set()
            release.wait(2.0)

    t = threading.Thread(target=hold_lock, daemon=True)
    t.start()
    assert held.wait(2.0)

    async def exercise_nonblocking() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://fixture",
        ) as api:
            send_task = asyncio.create_task(
                api.post("/api/v1/live-sessions/s-nonblock/messages", json={"sender": "peer", "body": "hi"})
            )
            await asyncio.sleep(0.05)
            # Event loop remains responsive: GET /health returns immediately while send_task waits off-loop.
            health_resp = await asyncio.wait_for(api.get("/health"), 0.5)
            assert health_resp.status_code == 200
            release.set()
            send_resp = await asyncio.wait_for(send_task, 2.0)
            assert send_resp.status_code == 200

    try:
        asyncio.run(exercise_nonblocking())
    finally:
        release.set()
        t.join(2.0)


def test_retirement_shares_worktree_resume_lock_and_forwards_expected_incarnation_to_helper(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.live_delivery_state import NativeProcess
    from agent_bridge.routes import worktrees as wt_routes

    # 1. Both end and stop resolve the native Copilot ancestor PID (distinct from extension host PID!)
    # and forward the Copilot incarnation to worktrees while retaining registration PID for DB commit.
    seen_kwargs: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "agent_bridge.live_delivery_state.local_copilot_process",
        lambda pid, started: NativeProcess(receiver_started=started, pid=88001, started=1700004000.25)
        if pid == 43210
        else None,
    )

    async def capture_helper(**kw: Any) -> dict[str, Any]:
        seen_kwargs.append(dict(kw))
        return {"ok": False, "code": "expected_native_mismatch", "error": "PID replaced before first pin"}

    monkeypatch.setattr(live_end, "_invoke_worktrees_end_session", capture_helper)
    for verb, sid, wid in (("end", "s-inc-end", "wt-ie"), ("stop", "s-inc-stop", "wt-is")):
        _register_live(
            tmp_db, session_id=sid, worktree_id=wid, pid=43210, started_at=1700004321.5, turn_state="idle",
        )
        with TestClient(_make_app(tmp_db)) as api:
            r = api.post(f"/api/v1/live-sessions/{sid}/{verb}/exact", json={"worktree_id": wid})
        assert r.status_code == 409
        assert r.json()["detail"]["code"] == f"native_{verb}_mismatch" or r.json()["detail"]["code"] == "expected_native_mismatch"
    assert len(seen_kwargs) == 2
    assert all(
        k["expected_pid"] == 88001
        and k["expected_started_at"] == 1700004000.25
        and k["absent_only"] is False
        for k in seen_kwargs
    )

    # 1b. Stale registration (local_copilot_process returns None):
    # - When the registered receiver PID is confirmed exited -> passes absent_only=True.
    # - When the registered receiver PID is STILL ALIVE -> refuses 409 native_end_owner_unsupported
    #   BEFORE invoking helper or releasing assignment!
    seen_kwargs.clear()
    monkeypatch.setattr(live_end, "_receiver_process_confirmed_gone", lambda _p, _s: (True, None))
    _register_live(
        tmp_db, session_id="s-stale-reg", worktree_id="wt-sr", pid=99991, started_at=1700009999.0, turn_state="idle",
    )
    with TestClient(_make_app(tmp_db)) as api:
        r_sr = api.post("/api/v1/live-sessions/s-stale-reg/end/exact", json={"worktree_id": "wt-sr", "force": True})
    assert r_sr.status_code == 409
    assert len(seen_kwargs) == 1
    assert seen_kwargs[0]["absent_only"] is True
    assert seen_kwargs[0]["expected_pid"] is None

    # Live registered receiver PID with failed ancestor lookup refuses without calling helper!
    seen_kwargs.clear()
    monkeypatch.setattr(
        live_end,
        "_receiver_process_confirmed_gone",
        lambda pid, _s: (False, f"Registered receiver process PID {pid} is still running"),
    )
    with TestClient(_make_app(tmp_db)) as api:
        r_live_rcv = api.post("/api/v1/live-sessions/s-stale-reg/end/exact", json={"worktree_id": "wt-sr", "force": True})
    assert r_live_rcv.status_code == 409
    assert r_live_rcv.json()["detail"]["code"] == "native_end_owner_unsupported"
    assert seen_kwargs == []

    # 1b-2. Missing pid OR missing process_started_at ALSO enforces absent_only=True (when receiver gone)!
    monkeypatch.setattr(live_end, "_receiver_process_confirmed_gone", lambda _p, _s: (True, None))
    for sid_m, wid_m, p_m, s_m in (
        ("s-nopid", "wt-np", None, 1700009999.0),
        ("s-nostart", "wt-ns", 43210, None),
    ):
        seen_kwargs.clear()
        _register_live(tmp_db, session_id=sid_m, worktree_id=wid_m, pid=p_m, started_at=s_m, turn_state="idle")
        with TestClient(_make_app(tmp_db)) as api:
            r_m = api.post(f"/api/v1/live-sessions/{sid_m}/end/exact", json={"worktree_id": wid_m, "force": True})
        assert r_m.status_code == 409
        assert len(seen_kwargs) == 1
        assert seen_kwargs[0]["absent_only"] is True
        assert seen_kwargs[0]["expected_pid"] is None

    # 1c. POSIX unresolved entry retries kill_pinned_group BEFORE checking proc.returncode!
    from types import SimpleNamespace
    from agent_bridge import live_exact_end_exec as live_exec
    import threading as _th

    monkeypatch.setattr("agent_bridge.live_exact_end_exec.sys.platform", "linux")
    posix_proc: Any = SimpleNamespace(pid=7788, returncode=None)
    posix_mgr = SimpleNamespace(_active_acquisitions=1)
    posix_fence = live_state.live_end_fence_scope("s-posix-hung", "wt-ph")
    posix_fence.__enter__()
    kill_calls = [0]
    gone_flag = [False]

    def retry_kill_group(_pgid: int, _birth: str) -> bool:
        kill_calls[0] += 1
        if kill_calls[0] >= 2:
            gone_flag[0] = True
            posix_proc.returncode = -9
            return True
        return False

    monkeypatch.setattr("agent_bridge.procgroup.kill_pinned_group", retry_kill_group)
    monkeypatch.setattr("agent_bridge.hosted_cleanup_pending.group_gone", lambda _p, _b: gone_flag[0])
    monkeypatch.setattr("agent_bridge.hosted_cleanup_pending.release", lambda *_a, **_kw: True)
    live_exec._UNRESOLVED_CLEANUPS[("s-posix-hung", "wt-ph")] = {
        "session_id": "s-posix-hung",
        "worktree_id": "wt-ph",
        "proc": posix_proc,
        "job": None,
        "job_settled": False,
        "pid": 7788,
        "owned_pgid": 7788,
        "leader_start": "birth-7788",
        "fence_cm": posix_fence,
        "manager": posix_mgr,
        "lock": _th.Lock(),
    }
    assert live_exec.settle_unresolved_cleanups(session_id="s-posix-hung") == 0
    assert kill_calls[0] == 1
    assert live_state.live_end_fence_active("s-posix-hung") is True
    assert live_exec.settle_unresolved_cleanups(session_id="s-posix-hung") == 1
    assert kill_calls[0] == 2
    assert live_state.live_end_fence_active("s-posix-hung") is False
    assert posix_mgr._active_acquisitions == 0

    # 2. Retirement acquires wt_routes._fresh_start_locks[worktree_id] so native resume cannot
    # race in the post-helper / pre-commit interval!
    _register_live(tmp_db, session_id="s-lockshare", worktree_id="wt-ls", turn_state="idle")
    app = _make_app(tmp_db)
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold_helper(**_kw: Any) -> dict[str, Any]:
        entered.set()
        await release.wait()
        return {"ok": True, "dry_run": False, "ended": True, "already_gone": False, "method": "graceful"}

    monkeypatch.setattr(live_end, "_invoke_worktrees_end_session", hold_helper)

    async def exercise_shared_lock() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://fixture",
        ) as api:
            ending = asyncio.create_task(
                api.post("/api/v1/live-sessions/s-lockshare/end/exact", json={"worktree_id": "wt-ls"})
            )
            await asyncio.wait_for(entered.wait(), 2.0)
            shared_lock = wt_routes._fresh_start_locks.get("wt-ls")
            assert shared_lock is not None and shared_lock.locked() is True
            release.set()
            resp = await asyncio.wait_for(ending, 2.0)
            assert resp.status_code == 200
            assert shared_lock.locked() is False

    asyncio.run(exercise_shared_lock())
