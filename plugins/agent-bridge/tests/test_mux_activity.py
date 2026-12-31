"""The activity read path never needs a live mux or an installed owner in tests."""

from __future__ import annotations

import asyncio
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any

from agent_procutil.owned_process import OwnedCleanupError
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from agent_bridge._peer_launch import ContextRefused
from agent_bridge.bridge_inventory import project_bridges
from agent_bridge.bridge_merge import merge_rows
from agent_bridge.bridge_native_activity import turn_activity
from agent_bridge.bridge_runtime_activity import annotate_inventory_activity
from agent_bridge.db import Database
from agent_bridge.events import EventLog
from agent_bridge.live_delivery_state import NativeProcess
from agent_bridge.managed_turn_activity import managed_turn_activity
from agent_bridge.mux_activity_observer import LocalMuxActivityObserver
from agent_bridge.mux_turn_state import fold_mux_turn
from agent_bridge.routes import live_sessions
from agent_bridge.session_activity import SessionActivityTracker, SessionQuiescence
from agent_bridge.session_status import SessionStatus
from test_bridge_inventory import sources, workspace
from test_ui_model import _run as run_board_model


def _event(kind: str, stamp: int | float | str, **data: Any) -> dict[str, Any]:
    return {"type": kind, "timestamp": stamp, "data": data}


def test_root_requests_and_tools_survive_turn_end_until_an_actual_boundary() -> None:
    base = [_event("session.resume", 1), _event("session.idle", 2)]
    root = [
        _event("tool.execution_start", 3, toolCallId="root"),
        _event("permission.requested", 4, requestId="p"),
        _event("assistant.turn_end", 5),
    ]
    assert fold_mux_turn(base + root, started=1) == ("input_required", 5)
    nested = [
        _event("session.idle", 6, agentId="child"),
        _event("permission.completed", 7, requestId="p", parentToolCallId="root"),
    ]
    assert fold_mux_turn(base + root + nested, started=1) == ("input_required", 5)
    assert fold_mux_turn(base + nested, started=1) == ("idle", 2)
    resolved = _event("permission.completed", 8, requestId="p")
    assert fold_mux_turn(base + root + [resolved], started=1) == ("busy", 8)
    assert fold_mux_turn(base + root + [_event("session.idle", 9)], started=1) == ("idle", 9)


@pytest.mark.parametrize(("end", "state"), [
    ("session.autopilot_stopped", "autopilot_stopped"), ("session.error", "error"),
    ("session.resume", None), ("session.shutdown", None),
])
def test_native_terminal_and_generation_boundaries(end: str, state: str | None) -> None:
    events = [_event("session.idle", 1), _event("tool.execution_start", 2, toolCallId="a"), _event(end, 3)]
    assert fold_mux_turn(events, started=1) == ((state, 3) if state is not None else None)
    assert fold_mux_turn(events, started=4) is None


def test_input_resolution_and_idle_boundaries_use_parsed_root_utc_evidence() -> None:
    started = 1767312000.0
    pending = [
        _event("session.idle", "2026-01-01T23:59:59Z"),
        _event("permission.requested", "2026-01-01T20:00:01-04:00", requestId="shared"),
        _event("assistant.turn_end", "2026-01-02T00:00:02Z"),
        _event("elicitation.completed", "2026-01-02T00:00:03Z", requestId="shared"),
    ]
    assert fold_mux_turn(pending, started=started) == ("input_required", started + 2)
    done = _event("permission.completed", "2026-01-02T00:00:04Z", requestId="shared")
    assert fold_mux_turn([*pending, done], started=started) == ("busy", started + 4)
    reset = _event("session.reset", "2026-01-02T00:00:05Z")
    assert fold_mux_turn([*pending, reset, done], started=started) is None
    idle = _event("session.idle", "2026-01-02T00:00:05Z")
    assert fold_mux_turn([*pending, idle, done], started=started) == ("idle", started + 5)


@pytest.mark.parametrize(("opened", "unrelated"), [
    ("user_input", "elicitation"), ("elicitation", "user_input"),
])
def test_mux_input_settlement_cannot_cross_request_families(opened: str, unrelated: str) -> None:
    pending = [
        _event("assistant.turn_start", 2),
        _event(f"{opened}.requested", 3, requestId="shared"),
        _event(f"{unrelated}.completed", 4, requestId="shared"),
    ]
    assert fold_mux_turn(pending, started=1) == ("input_required", 3)
    closed = _event(f"{opened}.completed", 5, requestId="shared")
    assert fold_mux_turn([*pending, closed], started=1) == ("busy", 5)


def test_registry_idle_ingestion_cannot_clear_exact_pending_mux_input() -> None:
    registry = {"turn_state": "idle", "turn_state_source": "registry", "last_activity_at": 25}
    pending = {"turn_state": "input_required", "turn_state_source": "mux", "last_activity_at": 20}
    assert turn_activity(registry, pending) == {
        "turn_state": "input_required", "turn_state_source": "mux",
        "last_activity_at": "1970-01-01T00:00:20Z", "waiting": None,
    }
    managed = {**registry, "turn_state_source": "managed", "last_activity_at": 30}
    assert turn_activity(registry, pending, managed)["turn_state_source"] == "managed"
    assert turn_activity(registry, {**pending, "last_activity_at": None})["turn_state"] == "idle"


def test_unknown_turn_remains_unknown_when_only_process_liveness_is_positive() -> None:
    observed_only = {"live": True, "active": True, "liveness": "active", "updated_at": 2_000_000_000}
    assert fold_mux_turn([_event("assistant.turn_end", 2)], started=1) is None
    assert turn_activity(observed_only)["turn_state"] is None
    current = {
        "turn_state": "idle", "turn_state_source": "mux", "last_activity_at": "2026-01-01T20:00:01-04:00",
    }
    older = {
        "turn_state": "running", "turn_state_source": "registry", "last_activity_at": 1767312000.0,
    }
    assert turn_activity(observed_only, current, older) == {
        "turn_state": "idle", "turn_state_source": "mux", "last_activity_at": "2026-01-02T00:00:01Z",
        "waiting": None,
    }


def _owner_rows(requests: list[dict[str, Any]], *, reuse: bool = False) -> dict[str, Any]:
    return {"version": 1, "rows": [
        {
            "session_id": item["session_id"], "worktree_id": item["worktree_id"],
            "binding": {
                "worktree_id": item["worktree_id"], "session_incarnation": "$1:1",
                "session_name": f"wt-{item['worktree_id']}", "pane_id": "%1",
                "copilot_pid": 2, "copilot_start_time": "201", "pane_pid": 1, "pane_start_time": "101",
            },
            "fingerprint": [1, 2, 50, 10, 10],
            "events": None if reuse else [_event("session.resume", 1), _event("session.idle", 5)],
        }
        for item in requests
    ]}


def _observer(
    read: Callable[[list[dict[str, Any]]], object],
    *,
    birth: Callable[[], float | None] = lambda: 1.0,
    clock: Callable[[], float] = lambda: 1.0,
) -> LocalMuxActivityObserver:
    return LocalMuxActivityObserver(
        read=read, process_birth=lambda _: birth(),
        registration_birth=lambda pid, started: NativeProcess(started, pid, 1.0), clock=clock,
    )


@pytest.mark.asyncio
async def test_mux_batch_coalesces_readers_and_reuses_only_verified_fingerprints() -> None:
    requests = []
    now = [1.0]
    incarnation: float | None = 1.0
    key = ("native-a", "wt-a")
    peer = ("native-b", "wt-b")

    def read(batch: list[dict[str, Any]]) -> dict[str, Any]:
        requests.append(batch)
        return _owner_rows(batch, reuse=len(requests) > 1)

    observer = _observer(read, birth=lambda: incarnation, clock=lambda: now[0])
    first, second = await asyncio.gather(
        observer.observe({key, peer}, registrations={}),
        observer.observe({key}, registrations={key: (2, 1.0)}),
    )
    assert set(first) == {key, peer} and second[key] == first[key]
    assert len(requests) == 1 and len(requests[0]) == 2
    now[0] += 3.0
    assert (await observer.observe({key}, registrations={}))[key] is first[key]
    assert "prior" in requests[1][0]
    incarnation = 4.0
    now[0] += 3.0
    assert not await observer.observe({key}, registrations={})


@pytest.mark.asyncio
@pytest.mark.parametrize("first_failed", [False, True])
async def test_focused_reader_gets_a_bounded_batch_after_an_unrelated_owner_read(
    first_failed: bool,
) -> None:
    first, focused = ("native-a", "tree-a"), ("native-b", "tree-b")
    entered, release = Event(), Event()
    batches: list[list[tuple[str, str]]] = []

    def read(batch: list[dict[str, Any]]) -> dict[str, Any] | None:
        batches.append([(row["session_id"], row["worktree_id"]) for row in batch])
        if len(batches) == 1:
            entered.set()
            assert release.wait(3)
            if first_failed:
                return None
        return _owner_rows(batch)

    observer = _observer(read)
    broad = asyncio.create_task(observer.observe({first}, registrations={}))
    exact = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        exact = asyncio.create_task(observer.observe({focused}, registrations={}, focused=True))
        await asyncio.sleep(0)
        assert not exact.done() and batches == [[first]]
    finally:
        release.set()
    assert exact is not None
    broad_result, exact_result = await asyncio.wait_for(asyncio.gather(broad, exact), 3)
    assert set(broad_result) == (set() if first_failed else {first})
    assert set(exact_result) == (set() if first_failed else {focused})
    assert batches == ([[first]] if first_failed else [[first], [focused]])


@pytest.mark.asyncio
async def test_owner_refusal_backs_off_without_falling_back_to_expired_success() -> None:
    calls = []
    now = [1.0]
    key = ("native-a", "wt-a")

    def read(batch: list[dict[str, Any]]) -> dict[str, Any]:
        calls.append(batch)
        if len(calls) == 2:
            raise ContextRefused("selected owner no longer matches")
        return _owner_rows(batch)

    observer = _observer(read, clock=lambda: now[0])
    assert await observer.observe({key}, registrations={})
    now[0] += 3.0
    assert not await observer.observe({key}, registrations={})
    assert not await observer.observe({key}, registrations={})
    assert len(calls) == 2
    now[0] += 13.0
    assert await observer.observe({key}, registrations={})
    assert "prior" not in calls[2][0]


@pytest.mark.asyncio
async def test_no_focused_or_broad_read_launches_before_exact_owner_cleanup_settles() -> None:
    now, launches, cleanups = [1.0], [], []
    key = ("native-a", "tree-a")
    peer = ("native-b", "tree-b")

    def retry(deadline: float) -> None:
        assert 0 < deadline - time.monotonic() <= 1.0
        cleanups.append(deadline)
        if len(cleanups) == 1:
            raise TimeoutError("still owned")

    retained = OwnedCleanupError(None, cleanup_retry=retry)

    def read(batch: list[dict[str, Any]]) -> dict[str, Any]:
        launches.append(batch)
        if len(launches) == 1:
            raise retained
        return _owner_rows(batch)

    observer = _observer(read, clock=lambda: now[0])
    assert not await observer.observe({key}, registrations={})
    now[0] += 13
    assert not await observer.observe({peer}, registrations={}, focused=True)
    assert len(launches) == 1 and len(cleanups) == 1
    now[0] += 13
    assert await observer.observe({peer}, registrations={})
    assert len(launches) == 2 and len(cleanups) == 2


@pytest.mark.asyncio
async def test_worktree_activity_requires_current_exact_owner_even_with_a_warm_pane(tmp_db: Database) -> None:
    ws = workspace()
    ws["worktree"].update(session_lock_live=True, live_session_ids=["native-a"])
    ws["observation"] = {"observation_valid": True}
    calls = []

    def read(batch: list[dict[str, Any]]) -> dict[str, Any]:
        calls.append(batch)
        return _owner_rows(batch)

    state = SimpleNamespace(
        db=tmp_db, mux_activity_observer=_observer(read),
        resolver=SimpleNamespace(_local_machine=SimpleNamespace(key="host-a")),
    )
    await annotate_inventory_activity(state, [ws], {})
    row = project_bridges([ws], sources())["bridges"][0]
    assert row["turn_state"] == "idle" and row["turn_state_source"] == "mux"
    assert row["waiting"] is None

    cold = workspace()
    cold["worktree"].update(session_lock_live=True, live_session_ids=["native-a"])
    cold["observation"] = {"freshness": "stale", "completeness": "complete"}
    await annotate_inventory_activity(state, [cold], {})
    assert len(calls) == 1 and "mux_activity" not in cold


@pytest.mark.asyncio
async def test_cold_managed_alias_selects_only_its_durable_native_conversation(tmp_db: Database) -> None:
    calls = []

    def read(batch: list[dict[str, Any]]) -> dict[str, Any]:
        calls.append([row["session_id"] for row in batch])
        return _owner_rows(batch)

    state = SimpleNamespace(
        db=tmp_db, mux_activity_observer=_observer(read),
        resolver=SimpleNamespace(_local_machine=SimpleNamespace(key="host-a")),
    )
    selected = workspace("wt-a")
    other = workspace("wt-b")
    for target, sid in ((selected, "native-a"), (other, "native-b")):
        target["worktree"].update(session_lock_live=True, live_session_ids=[sid])
        target["observation"] = {"observation_valid": True}
    alias = {
        "kind": "managed", "handle": "control-a",
        "session": {"session_id": "control-a", "durable_session_id": "native-a"},
    }
    await annotate_inventory_activity(state, [selected, other, alias], {}, activity_focus="control-a")
    assert calls == [["native-a"]]
    assert selected["mux_activity"]["session_id"] == "native-a"
    assert "mux_activity" not in other


def test_live_reads_share_batch_and_report_only_the_registered_watcher(tmp_db: Database) -> None:
    now = time.time()
    for name in ("native-a", "native-b"):
        tmp_db.register_live_session(
            name, machine="host-a", cwd="/test", worktree_id=f"wt-{name}",
            repo="test", branch=None, pid=2, process_started_at=1.0, role=None, now=now,
        )
    tmp_db.execute_write(
        "INSERT INTO bridge_status_subscriptions (id,generation,watcher,selection,acked,unread) "
        "VALUES ('sub','gen','native-a','{}',0,0)",
    )
    calls = []

    def read(batch: list[dict[str, Any]]) -> dict[str, Any]:
        calls.append(batch)
        return _owner_rows(batch)

    app = FastAPI()
    app.state.db = tmp_db
    app.state.resolver = SimpleNamespace(_local_machine=SimpleNamespace(key="host-a"))
    app.state.mux_activity_observer = _observer(read)
    app.include_router(live_sessions.router)
    with TestClient(app) as client:
        roster = client.get("/api/v1/live-sessions").json()["live_sessions"]
        exact = client.get("/api/v1/live-sessions/native-a").json()
    by_id = {row["session_id"]: row for row in roster}
    assert len(calls) == 1 and len(calls[0]) == 2
    assert exact == by_id["native-a"]
    assert (exact["turn_state"], exact["turn_state_source"], exact["waiting"]) == ("idle", "mux", True)
    assert by_id["native-b"]["waiting"] is None


@pytest.mark.parametrize("engine", ["legacy", "core_v2"])
def test_managed_controller_reports_independent_waits_only_for_exact_attached_session(engine: str) -> None:
    tracker = SessionActivityTracker(lambda *_: None)
    tracker.complete_waiter_history = True
    log = EventLog()
    log.append("session_state_changed", {"status": "idle"})
    client = SimpleNamespace(acp_session_id="exact", is_running=True, _activity=tracker)
    session = SimpleNamespace(
        acp_session_id="exact", engine_kind=engine, client=client,
        launch_id="launch", state=SimpleNamespace(value="idle"), event_log=log,
    )
    q = SessionQuiescence(quiescent=True, subscriptions_known=True)
    idle = managed_turn_activity(session, SessionStatus.IDLE, q, stopping=False)
    assert (idle["turn_state"], idle["turn_state_source"], idle["waiting"]) == ("idle", "managed", False)
    assert idle["last_activity_at"].endswith("Z")
    tracker.scan_settled_tool(
        "tool", ["Agent started in background with agent_id: review-watch."], None,
        tool_title="task", raw_input={"timeout": 0}, tool_status="completed",
    )
    assert managed_turn_activity(session, SessionStatus.IDLE, q, stopping=False)["waiting"] is True
    tracker.scan_settled_tool(
        "read", ["agent_id: review-watch\nstatus: completed"],
        {"agent_id": "review-watch", "status": "completed"},
        tool_title="read_agent", raw_input={"agent_id": "review-watch"}, tool_status="completed",
    )
    assert managed_turn_activity(session, SessionStatus.IDLE, q, stopping=False)["waiting"] is False
    assert managed_turn_activity(session, SessionStatus.RUNNING, q, stopping=True) == {}
    client.acp_session_id = "replaced"
    assert managed_turn_activity(session, SessionStatus.RUNNING, q, stopping=False) == {}


def test_teardown_prose_does_not_establish_public_waiting() -> None:
    tracker = SessionActivityTracker(lambda *_: None)
    tracker.complete_waiter_history = True
    tracker.scan_settled_tool(
        "view", ["Agent started in background with agent_id: example."], None,
        tool_title="view", raw_input={"path": "docs.txt"}, tool_status="completed",
    )
    assert tracker.has_any_active  # Preserve conservative teardown behavior.
    assert tracker.armed_waiting is None


def test_dotted_task_wait_clears_only_on_exact_structured_completion() -> None:
    events = []
    tracker = SessionActivityTracker(lambda kind, data: events.append((kind, data)))
    tracker.complete_waiter_history = True
    tracker.scan_settled_tool(
        "launch", ["Agent started in background with agent_id: review.watch."], None,
        tool_title="task", raw_input={"timeout": 0}, tool_status="completed",
    )
    assert tracker.active_background_tasks == ["review.watch"]
    assert tracker.armed_waiting is True
    tracker.scan_settled_tool(
        "wrong", None, {"agent_id": "review", "status": "completed"},
        tool_title="read_agent", raw_input={"agent_id": "review.watch"}, tool_status="completed",
    )
    assert tracker.armed_waiting is True
    tracker.scan_settled_tool(
        "done", None, {"agent_id": "review.watch", "status": "completed"},
        tool_title="read_agent", raw_input={"agent_id": "review.watch"}, tool_status="completed",
    )
    assert tracker.armed_waiting is False and tracker.active_background_tasks == []
    assert [(kind, data["agent_id"]) for kind, data in events] == [
        ("background_task_started", "review.watch"), ("background_task_finished", "review.watch"),
    ]


@pytest.mark.parametrize("wrapped", [False, True])
def test_attached_shell_wait_accepts_final_receipt_and_exact_structured_completion(wrapped: bool) -> None:
    events = []
    tracker = SessionActivityTracker(lambda kind, data: events.append((kind, data)))
    tracker.complete_waiter_history = True
    trailer = "stdout\nCommand started in background with shellId: sh-42"
    tracker.scan_settled_tool(
        "launch", None, {"content": trailer} if wrapped else trailer, tool_title="bash",
        raw_input={"command": "fixture", "mode": "async"}, tool_status="completed",
    )
    assert tracker.active_background_shells == ["sh-42"]
    assert tracker.armed_waiting is True
    tracker.scan_settled_tool(
        "wrong", None, {"shellId": "sh-other", "status": "exited"},
        tool_title="read_bash", raw_input={"shellId": "sh-42"}, tool_status="completed",
    )
    assert tracker.armed_waiting is True
    tracker.scan_settled_tool(
        "done", None, {"shellId": "sh-42", "status": "exited"},
        tool_title="read_bash", raw_input={"shellId": "sh-42"}, tool_status="completed",
    )
    assert tracker.armed_waiting is False and tracker.active_background_shells == []
    assert [(kind, data["shell_id"]) for kind, data in events] == [
        ("background_shell_started", "sh-42"), ("background_shell_finished", "sh-42"),
    ]


def test_waiter_launch_ignores_interior_stdout_and_detached_shells() -> None:
    tracker = SessionActivityTracker(lambda *_: None)
    tracker.complete_waiter_history = True
    trailer = "Command started in background with shellId: sh-example"
    tracker.scan_settled_tool(
        "detached", None, trailer, tool_title="bash",
        raw_input={"command": "fixture", "mode": "async", "detach": True}, tool_status="completed",
    )
    assert tracker.armed_waiting is False and tracker.active_background_shells == []
    tracker.scan_settled_tool(
        "stdout", None, f"{trailer}\nmore output", tool_title="bash",
        raw_input={"command": "fixture", "mode": "async"}, tool_status="completed",
    )
    assert tracker.armed_waiting is None and tracker.active_background_shells == []


def _roster_app(
    monkeypatch: pytest.MonkeyPatch, read: Callable[[list[dict[str, Any]]], object],
    *, count: int,
) -> FastAPI:
    from agent_bridge import target_inventory
    from agent_bridge.protocol import HTTP_PROTOCOL_MIN_SUPPORTED, HTTP_PROTOCOL_VERSION
    from agent_bridge.worktree_native_resume import router

    app = FastAPI()
    app.state.resolver = SimpleNamespace(_local_machine=SimpleNamespace(key="host-a"), agents={})
    app.state.session_manager = SimpleNamespace(list_sessions=lambda: [])
    app.state.mux_activity_observer = _observer(read)
    app.include_router(router)

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "protocol_version": HTTP_PROTOCOL_VERSION, "min_protocol_version": HTTP_PROTOCOL_MIN_SUPPORTED,
            "capabilities": {"bridge_inventory": 3},
        }

    async def catalog(
        _request: Any, *, turn_observations: bool, activity_focus: str | None = None, **_options: Any,
    ) -> dict[str, Any]:
        targets = []
        for index in range(count):
            target = workspace(f"tree-{index:02d}")
            target["worktree"].update(session_lock_live=True, live_session_ids=[f"native-{index:02d}"])
            target["observation"] = {"observation_valid": True}
            targets.append(target)
        if turn_observations:
            await annotate_inventory_activity(app.state, targets, {}, activity_focus=activity_focus)
        return {"targets": targets, "sources": sources(), "freshness_sample_offset_s": 0.0}

    monkeypatch.setattr(target_inventory, "inventory", catalog)
    return app


def test_cold_exact_show_probes_selected_conversation_even_past_batch_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_bridge.client import BridgeClient

    calls = []

    def read(batch: list[dict[str, Any]]) -> dict[str, Any]:
        calls.append([row["session_id"] for row in batch])
        return _owner_rows(batch)

    app = _roster_app(monkeypatch, read, count=25)
    with TestClient(app) as http:
        client = BridgeClient("http://testserver", "fixture")

        def request(method: str, path: str, **kwargs: Any) -> Any:
            return http.request(method, path, params=kwargs.get("params")).raise_for_status().json()

        monkeypatch.setattr(client, "_request", request)
        roster = client.list_bridges(project="demo", local_only=True)
        last = next(row for row in roster["bridges"] if row["worktree_id"] == "tree-24")
        assert last["turn_state"] is None and len(calls[0]) == 24
        app.state.mux_activity_observer = _observer(read)  # Cold exact reader.
        shown = client.resolve_bridge(
            "tree-24", project="demo", local_only=True, observe_activity=True,
        )["bridge"]
        assert (shown["session_id"], shown["turn_state"]) == ("native-24", "idle")
        assert calls[1:] == [["native-24"]]


@pytest.mark.asyncio
async def test_periodic_coverage_does_not_schedule_caller_only_mux_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_bridge.bridge_inventory import inventory
    from agent_bridge.federation_freshness_publisher import _observe

    calls = []

    def read(batch: list[dict[str, Any]]) -> dict[str, Any]:
        calls.append(batch)
        return _owner_rows(batch)

    app = _roster_app(monkeypatch, read, count=1)
    await _observe(app, 1)
    assert calls == []
    report = await inventory(SimpleNamespace(app=app), local_only=True)
    assert report["bridges"][0]["turn_state"] == "idle" and len(calls) == 1


def test_fleet_uses_instants_and_does_not_borrow_a_replaced_identity() -> None:
    common = {"project": "demo", "machine": "host-a", "handle": "a", "worktree_id": "a", "live": True}
    first = common | {
        "route": {"host": "a"}, "session_id": "native-a", "turn_state_source": "managed",
        "turn_state": "idle", "last_activity_at": "2026-12-27T19:00:00+05:00", "waiting": False,
    }
    second = common | {
        "route": {"host": "b"}, "session_id": "native-a", "turn_state_source": "mux",
        "turn_state": "busy", "last_activity_at": "2026-12-27T16:00:00Z",
    }
    merged, conflict = merge_rows([first, second])
    assert not conflict and merged["turn_state"] == "busy" and merged["waiting"] is False
    merged, conflict = merge_rows([first, second | {"session_id": "replacement"}])
    assert conflict and merged["turn_state"] is None and merged["waiting"] is None


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_board_handles_registry_and_mux_activity_without_inferring_unknown(tmp_path: Path) -> None:
    now = 1_790_400_000
    out = run_board_model(tmp_path, f"""
      const base = {{ status: "live", latest_progress: {{ts: {now - 300}, phase: "blocked"}} }};
      const numeric = {now - 15};
      const iso = new Date(numeric * 1000).toISOString();
      const registry = {{...base, turn_state: "running", last_activity_at: numeric}};
      const mux = {{...base, turn_state: "busy", turn_state_source: "mux", last_activity_at: iso, liveness: null}};
      const muxNoRecentTime = {{...mux, last_activity_at: null, latest_progress: null}};
      const unknown = {{...mux, turn_state: null, last_activity_at: "unavailable", latest_progress: null}};
      return [registry, mux, muxNoRecentTime, unknown].map(
        (s) => [m.sessionBucket(s, {now}), m.milestoneStale(s, {now})]);
    """)
    assert out == [["working", True], ["working", True], ["working", False], ["idle", False]]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_board_exact_mux_state_precedes_recency_and_input_needs_operator(tmp_path: Path) -> None:
    now = 1_790_400_000
    result = run_board_model(tmp_path, f"""
      const base = {{status: "live", turn_state_source: "mux", liveness: "active",
        last_activity_at: new Date(({now} - 10) * 1000).toISOString()}};
      const pending = {{...base, turn_state: "input_required", latest_progress: {{phase: "done"}}}};
      const ended = ["idle", "error", "autopilot_stopped"].map(turn_state => ({{...base, turn_state}}));
      const coarse = {{...base, turn_state: "idle", turn_state_source: "registry", liveness: null}};
      return [
        m.sessionBucket(pending, {now}), m.sessionBucket(pending, {now} + 300),
        ...ended.map(s => m.sessionBucket(s, {now})), m.sessionBucket(coarse, {now}),
      ];
    """)
    assert result == ["needs", "needs", "idle", "idle", "idle", "working"]
