"""Exact native question admission and durable outcomes through real HTTP."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge.auth import BearerAuthMiddleware
from agent_bridge.client import BridgeClient, BridgeClientError
from agent_bridge.db import Database
from agent_bridge.live_questions import CAPABILITY, LiveQuestions
from agent_bridge.models import DelegatedResultSnapshot
from agent_bridge.routes.live_questions import router


@pytest.fixture
def api(tmp_db: Database) -> Iterator[SimpleNamespace]:
    tmp_db.register_live_session(
        "native-1", machine=None, cwd=None, worktree_id=None, repo=None, branch=None,
        pid=123, process_started_at=1.0, role=None, now=time.time(),
    )
    app = FastAPI()
    app.state.db = tmp_db
    app.state.live_questions = LiveQuestions()
    app.add_middleware(BearerAuthMiddleware, token="synthetic-secret")
    app.include_router(router)
    scheme = "Bear" + "er "
    headers = {"Authorization": scheme + "synthetic-secret"}
    assert headers["Authorization"].endswith("synthetic-secret")
    with TestClient(app, headers=headers) as client:
        yield SimpleNamespace(client=client, db=tmp_db, state=app.state)


def observation(family: str = "elicitation") -> dict[str, Any]:
    return {
        "generation": "extension-1", "pid": 123, "process_started_at": 1.0,
        "requests": [{
            "request_id": "question-1", "tool_call_id": "tool-1", "family": family,
            "message": "Choose", "answerable": True,
            "requested_schema": {"type": "object", "properties": {"color": {"type": "string"}}},
        }],
    }


def answer(family: str = "elicitation") -> dict[str, Any]:
    return {
        "request_id": "question-1", "generation": "extension-1", "family": family,
        "sender": "delegated-controller", "content": (
            {"answer": "blue"} if family == "user_input" else {"color": "blue"}
        ), "wait_timeout": 0,
    }


BASE = "/api/v1/live-sessions/native-1/questions"


def test_live_question_provider_advertises_actual_capability(
    api: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.app_routes import configure_serving_app
    from agent_bridge.models import ServiceConfig

    app = configure_serving_app(
        ServiceConfig(db_path=str(api.db.db_path)), "synthetic-secret", lifespan=None,
    )
    app.state.db = api.db
    app.state.session_manager = SimpleNamespace(is_draining=False)
    monkeypatch.setattr("agent_bridge.routes.health.observe_worktree_writer", lambda: {})
    with TestClient(app, headers=api.client.headers) as client:
        assert client.get("/health").json()["capabilities"][CAPABILITY] == 1
        assert client.get(BASE).json()["availability"] == "unavailable"


@pytest.mark.parametrize("family,length,limit,included", [
    ("elicitation", 512, 256, False),
    ("user_input", 50, 256, False),
    ("elicitation", 4, 256, True),
    ("user_input", 512, 6000, True),
])
def test_passive_native_correlation_is_exact_and_charged_to_its_budget(
    family: str, length: int, limit: int, included: bool,
) -> None:
    from agent_bridge.events import EventLog
    from agent_bridge.result_snapshot import build_represented_result_snapshot

    def snapshot(correlated: bool) -> DelegatedResultSnapshot:
        events = EventLog()
        data = {"tool_call_id": "tool", "message": "Q", "read_only": True}
        if correlated:
            data.update(request_id="r" * length, request_family=family)
        events.append("ask_user_request", data)
        return build_represented_result_snapshot(
            registration={"session_id": "native-budget", "status": "live", "turn_state": "running"},
            event_log=events, requested_ref="native-budget", position=None,
            max_text_chars=limit,
        )

    baseline = snapshot(False)
    current = snapshot(True)
    assert current.state.pending_input.value is not None
    pending = current.state.pending_input.value[0]
    assert current.limits.used_text_chars <= limit
    if included:
        assert pending["request_id"] == "r" * length
        assert pending["request_family"] == family
        assert current.limits.used_text_chars - baseline.limits.used_text_chars == length + len(family)
    else:
        assert "request_id" not in pending and "request_family" not in pending
        assert current.limits.used_text_chars == baseline.limits.used_text_chars


@pytest.mark.parametrize("family", ["elicitation", "user_input"])
def test_current_native_roundtrip_and_durable_outcome(api: SimpleNamespace, family: str) -> None:
    assert api.client.get(BASE).json()["availability"] == "unavailable"
    assert api.client.post(BASE + "/poll", json=observation(family)).status_code == 200
    current = api.client.get(BASE).json()
    assert current["generation"] == "extension-1"
    assert current["requests"][0]["request_id"] == "question-1"
    admitted = api.client.post(BASE + "/answers", json=answer(family))
    assert admitted.status_code == 200
    result = admitted.json()
    assert result["accepted"] is None and result["state"] == "in_flight"
    control_id = result["answer_id"]
    # Neither a message consumer nor the generic mode consumer can take this answer.
    assert api.db.list_pending_live_messages("native-1") == []
    assert api.db.claim_live_controls("native-1", time.time(), 130) == []
    controls = api.client.post(BASE + "/poll", json=observation(family)).json()["controls"]
    assert len(controls) == 1 and controls[0]["id"] == control_id
    assert controls[0]["sender"] == "delegated-controller"
    assert controls[0]["body"]["session_id"] == "native-1"
    assert api.client.post(BASE + "/poll", json=observation(family)).json()["controls"] == []
    assert api.db.ack_live_messages(
        "native-1", [control_id], time.time(), controls=True,
    ) == 0
    ack = {
        "generation": "extension-1", "request_id": "question-1",
        "state": "accepted", "detail": "SDK accepted",
    }
    assert api.client.post(BASE + f"/answers/{control_id}/ack", json=ack).json() == {"acked": 1}
    assert api.client.get(BASE + f"/answers/{control_id}").json()["accepted"] is True
    assert api.client.post(BASE + f"/answers/{control_id}/ack", json=ack).json() == {"acked": 0}
    api.state.live_questions = LiveQuestions()
    assert api.client.get(BASE).json()["availability"] == "unavailable"
    assert api.client.get(BASE + f"/answers/{control_id}").json()["accepted"] is True
    api.db.get_live_session = lambda _: {"session_id": "native-successor"}
    assert api.client.get(BASE + f"/answers/{control_id}").json()["accepted"] is True
    assert api.client.get(
        "/api/v1/live-sessions/native-successor/questions/answers/" + str(control_id),
    ).status_code == 404


def test_authentication_mismatch_and_single_use_refusals(api: SimpleNamespace) -> None:
    assert api.client.post(BASE + "/poll", json=observation()).status_code == 200
    assert api.client.post(
        BASE + "/answers", json=answer(), headers={"Authorization": "invalid"},
    ).status_code == 401
    for fields in (
        {"generation": "old"}, {"request_id": "other"}, {"family": "permission"},
        {"content": {"color": {"nested": "invalid"}}}, {"action": "cancel", "content": {"x": 1}},
        {"content": {"unknown": "invalid"}},
    ):
        response = api.client.post(BASE + "/answers", json={**answer(), **fields})
        assert response.status_code in {409, 422}, response.text
    assert api.db.execute_read("SELECT id FROM live_messages") == []
    first = api.client.post(BASE + "/answers", json=answer()).json()
    duplicate = api.client.post(BASE + "/answers", json=answer())
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"]["answer_id"] == first["answer_id"]
    assert len(api.db.execute_read("SELECT id FROM live_messages")) == 1
    wrong = {"generation": "old", "request_id": "question-1", "state": "accepted"}
    assert api.client.post(
        BASE + f"/answers/{first['answer_id']}/ack", json=wrong,
    ).status_code == 409
    # An unclaimed answer cannot acquire an outcome through acknowledgment.
    wrong["generation"] = "extension-1"
    assert api.client.post(
        BASE + f"/answers/{first['answer_id']}/ack", json=wrong,
    ).json()["acked"] == 0


def test_terminal_completion_restart_and_process_replacement_revoke_observation(api: SimpleNamespace) -> None:
    api.client.post(BASE + "/poll", json=observation())
    empty = {**observation(), "requests": []}
    api.client.post(BASE + "/poll", json=empty)
    assert api.client.post(BASE + "/answers", json=answer()).status_code == 409
    api.client.post(BASE + "/poll", json=observation())
    snapshot = api.state.live_questions._snapshots["native-1"]
    api.state.live_questions._snapshots["native-1"] = type(snapshot)(
        snapshot.observation, snapshot.observed_at - 16,
    )
    assert api.client.post(BASE + "/answers", json=answer()).status_code == 409
    assert api.client.post(
        BASE + "/poll", json={**observation(), "pid": 999},
    ).status_code == 409
    api.state.live_questions = LiveQuestions()
    assert api.client.post(BASE + "/answers", json=answer()).status_code == 409
    # A still-current extension can republish actual in-memory requests after a bridge restart.
    api.client.post(BASE + "/poll", json=observation())
    assert api.client.post(BASE + "/answers", json=answer()).status_code == 200


def test_question_answers_do_not_follow_session_aliases(api: SimpleNamespace) -> None:
    api.db.get_live_session = lambda _: {"session_id": "native-successor"}
    assert api.client.get(BASE).status_code == 409
    assert api.client.post(BASE + "/answers", json=answer()).status_code == 409


@pytest.mark.parametrize("state,accepted", [("rejected", False), ("unknown", None)])
def test_native_rejection_and_uncertainty_are_not_acceptance(
    api: SimpleNamespace, state: str, accepted: bool | None,
) -> None:
    api.client.post(BASE + "/poll", json=observation())
    admitted = api.client.post(BASE + "/answers", json=answer()).json()
    api.client.post(BASE + "/poll", json=observation())
    result = api.client.post(BASE + f"/answers/{admitted['answer_id']}/ack", json={
        "generation": "extension-1", "request_id": "question-1", "state": state,
    })
    assert result.json()["acked"] == 1
    result = api.client.get(BASE + f"/answers/{admitted['answer_id']}").json()
    assert result["state"] == state and result["accepted"] is accepted


def test_wait_timeout_keeps_answer_queued_and_missing_required_field_refuses(api: SimpleNamespace) -> None:
    snapshot = observation()
    snapshot["requests"][0]["requested_schema"]["required"] = ["color"]
    api.client.post(BASE + "/poll", json=snapshot)
    assert api.client.post(BASE + "/answers", json={**answer(), "content": {}}).status_code == 422
    result = api.client.post(BASE + "/answers", json={**answer(), "wait_timeout": 0.001}).json()
    assert result["state"] == "in_flight" and result["accepted"] is None
    controls = api.client.post(BASE + "/poll", json=snapshot).json()["controls"]
    assert [control["id"] for control in controls] == [result["answer_id"]]


@pytest.mark.parametrize("cleanup", ["deregister", "expired", "wedged", "takeover"])
def test_accepted_answer_survives_registration_cleanup_and_database_reopen(
    api: SimpleNamespace, cleanup: str,
) -> None:
    from agent_bridge.db import Database

    api.client.post(BASE + "/poll", json=observation())
    admitted = api.client.post(BASE + "/answers", json=answer()).json()
    answer_id = admitted["answer_id"]
    original = dict(api.db.execute_read("SELECT * FROM live_messages")[0])
    registration = api.db.get_live_session_exact("native-1")
    assert registration is not None and registration["status"] == "live"
    if cleanup == "deregister":
        assert api.db.deregister_live_session("native-1")
    elif cleanup == "takeover":
        api.db.execute_write("UPDATE live_sessions SET worktree_id='synthetic-worktree'")
        assert api.db.expire_live_sessions_for_worktree("synthetic-worktree", now=time.time()) == 1
    else:
        if cleanup == "wedged":
            api.db.execute_write("UPDATE live_sessions SET status='wedged'")
        api.db.reap_stale_live_sessions(
            now=time.time() + 1000, stale_seconds=1, purge_seconds=1,
            pid_alive=lambda _: False,
        )
    after_cleanup = api.db.get_live_session_exact("native-1")
    if cleanup == "deregister":
        assert after_cleanup is None
    elif cleanup == "takeover":
        assert after_cleanup is not None and after_cleanup["status"] == "taken-over"
    elif cleanup == "wedged":
        assert after_cleanup is not None and after_cleanup["status"] == "expired"
    else:
        assert after_cleanup is None
    assert dict(api.db.execute_read("SELECT * FROM live_messages")[0]) == original
    reopened = Database(api.db.db_path)
    api.state.db = reopened
    api.state.live_questions = LiveQuestions()
    try:
        assert reopened.get_live_session_exact("native-1") == after_cleanup
        assert dict(reopened.execute_read("SELECT * FROM live_messages")[0]) == original
        outcome = api.client.get(BASE + f"/answers/{answer_id}").json()
        assert outcome["answer_id"] == answer_id and outcome["state"] == "in_flight"
    finally:
        api.state.db = api.db
        reopened.close()


@pytest.mark.parametrize("stage", ["queued", "claimed", "accepted"])
def test_inspection_expires_only_overdue_unclaimed_answers(
    api: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    api.client.post(BASE + "/poll", json=observation())
    admitted = api.client.post(BASE + "/answers", json=answer()).json()
    answer_id = admitted["answer_id"]
    if stage != "queued":
        api.client.post(BASE + "/poll", json=observation())
    if stage == "accepted":
        api.client.post(BASE + f"/answers/{answer_id}/ack", json={
            "generation": "extension-1", "request_id": "question-1", "state": "accepted",
        })
    original = dict(api.db.execute_read("SELECT * FROM live_messages")[0])
    deadline = json.loads(original["body"])["expires_at"]
    writes = MagicMock(wraps=api.db.execute_write)
    monkeypatch.setattr(api.db, "execute_write", writes)
    api.client.get(BASE + f"/answers/{answer_id}")
    writes.assert_not_called()
    monkeypatch.setattr("agent_bridge.routes.live_questions.time.time", lambda: deadline + 1)
    outcome = api.client.get(BASE + f"/answers/{answer_id}").json()
    expected = {"queued": "expired", "claimed": "in_flight", "accepted": "accepted"}[stage]
    assert outcome["state"] == expected
    assert outcome["accepted"] is ({"queued": False, "claimed": None, "accepted": True}[stage])
    assert api.client.get(BASE + f"/answers/{answer_id}").json() == outcome
    assert writes.call_count == (1 if stage == "queued" else 0)
    stored = dict(api.db.execute_read("SELECT * FROM live_messages")[0])
    if stage == "queued":
        assert stored["id"] == original["id"] and stored["body"] == original["body"]
        assert stored["claimed_at"] is None and stored["outcome"] == "expired"
    else:
        assert stored == original


def test_old_provider_refuses_before_mutation_and_new_provider_gets_pinned_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = BridgeClient("http://127.0.0.1:1", "synthetic-secret")
    sent: list[tuple[str, str, dict[str, Any]]] = []
    capable = False

    def request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if path == "/health":
            return {"protocol_version": 52, "min_protocol_version": 1,
                    "capabilities": {CAPABILITY: 1} if capable else {}}
        sent.append((method, path, kwargs))
        return {"accepted": True, "state": "accepted", "answer_id": 1}

    monkeypatch.setattr(client, "_request", request)
    with pytest.raises(BridgeClientError, match=CAPABILITY):
        client.answer_live_question(
            "native-1", "question-1", "extension-1", {"color": "blue"},
            family="elicitation", sender="delegated-controller",
        )
    assert sent == []
    capable = True
    assert client.answer_live_question(
        "native-1", "question-1", "extension-1", {"color": "blue"},
        family="elicitation", sender="delegated-controller",
    )["accepted"] is True
    assert sent[-1][2]["allow_retry"] is False
    assert sent[-1][2]["body"]["request_id"] == "question-1"
    capable = False
    with pytest.raises(BridgeClientError):
        client.live_questions("native-1")
    assert len(sent) == 1


def test_cli_live_branch_preserves_owned_answer_and_permission_boundaries(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_bridge import __main__ as core
    from agent_bridge.session_lifecycle_cli import _cmd_answer

    client = MagicMock()
    client.live_questions.return_value = {
        "generation": "extension-1", "requests": [{"request_id": "question-1", "family": "elicitation"}],
    }
    client.answer_live_question.return_value = {"accepted": True, "state": "accepted"}
    def selected(**kwargs: Any) -> MagicMock:
        assert kwargs == {"ensure": False}
        return client
    monkeypatch.setattr(core, "_get_client", selected)
    monkeypatch.setattr(core, "_caller_id_for", lambda _: "controller")
    monkeypatch.setattr(core, "_live_sender_label", lambda _: "delegated-controller")
    args = core.build_parser().parse_args([
        "answer", "native-1", "--request-id", "question-1",
        "--generation", "extension-1", "--field", "color=blue",
    ])
    _cmd_answer(args)
    assert json.loads(capsys.readouterr().out)["accepted"] is True
    client.answer_ask_user.assert_not_called()
    client.answer_permission.assert_not_called()
    client.get_session_status.assert_not_called()
    args.option_id = "approve"
    with pytest.raises(SystemExit) as exc:
        _cmd_answer(args)
    assert exc.value.code == 2


def test_question_poll_triggers_history_backfill_after_bridge_restart(api: SimpleNamespace) -> None:
    from agent_bridge.live_backfill import HistoryBackfill, REPLAY_HISTORY_CONTROL
    from agent_bridge.live_representation import LiveEventStore

    api.state.live_event_store = LiveEventStore()
    api.state.history_backfill = HistoryBackfill(started_at=time.time() + 10.0)
    assert api.client.post(BASE + "/poll", json=observation()).status_code == 200
    rows = api.db.execute_read(
        "SELECT kind FROM live_messages WHERE session_id=? AND kind=?",
        ("native-1", REPLAY_HISTORY_CONTROL),
    )
    assert len(rows) == 1


def test_cli_answer_routes_tool_call_id_to_exact_live_session_after_owned_404(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_bridge import __main__ as core
    from agent_bridge.session_lifecycle_cli import _cmd_answer

    client = MagicMock()
    client.answer_ask_user.side_effect = BridgeClientError(404, "Session native-1 not found")
    client.live_questions.return_value = {
        "session_id": "native-1",
        "availability": "available",
        "generation": "extension-2",
        "requests": [{
            "request_id": "req-live-1",
            "tool_call_id": "call-live-1",
            "family": "elicitation",
            "answerable": True,
        }],
    }
    client.answer_live_question.return_value = {"accepted": True, "state": "accepted", "answer_id": 42}
    monkeypatch.setattr(core, "_get_client", lambda **_: client)
    monkeypatch.setattr(core, "_caller_id_for", lambda _: "controller")
    monkeypatch.setattr(core, "_live_sender_label", lambda _: "fleet-steward")
    args = core.build_parser().parse_args([
        "answer", "native-1", "--tool-call-id", "call-live-1", "--field", "color=blue",
    ])
    _cmd_answer(args)
    out = json.loads(capsys.readouterr().out)
    assert out["accepted"] is True
    client.answer_live_question.assert_called_once_with(
        "native-1",
        "req-live-1",
        "extension-2",
        {"color": "blue"},
        family="elicitation",
        sender="fleet-steward",
        action="accept",
    )


def test_live_question_snapshot_recovers_attention_after_bridge_restart(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a bridge restart clears in-memory history, a fresh native question
    poll immediately restores input_required/available on attention/current."""
    from agent_bridge.app import create_app
    from agent_bridge.models import ServiceConfig

    monkeypatch.setenv("AGENT_WORKTREES_PROJECTS_YAML", str(tmp_path / "nonexistent-projects.yaml"))
    app = create_app(
        config=ServiceConfig(port=0, bind="127.0.0.1", db_path=str(tmp_path / "test.db")),
        token="synthetic-secret",
    )
    scheme = "Bear" + "er "
    with TestClient(app, headers={"Authorization": scheme + "synthetic-secret"}) as client:
        reg = client.post("/api/v1/live-sessions", json={
            "session_id": "live-1", "machine": "host", "cwd": "/wt", "worktree_id": "wt-live",
            "repo": "example/repo", "branch": "main", "pid": 123, "process_started_at": 1.0,
        })
        assert reg.status_code == 200
        app.state.live_event_store = type(app.state.live_event_store)()
        before = client.get("/api/v1/sessions/live-1/attention/current").json()
        assert before["availability"] == "unknown_after_restart"
        poll = client.post("/api/v1/live-sessions/live-1/questions/poll", json={
            "generation": "ext-gen-2",
            "pid": 123,
            "process_started_at": 1.0,
            "requests": [{
                "family": "elicitation",
                "request_id": "req-after-restart",
                "tool_call_id": "ask-1",
                "message": "Continue after restart?",
                "answerable": True,
            }],
        })
        assert poll.status_code == 200
        recovered = client.get("/api/v1/sessions/live-1/attention/current").json()
        assert (recovered["reason"], recovered["availability"], recovered["detail"]) == (
            "input_required", "available", "Continue after restart?",
        )
        # Also surfaces input_required if replayed history tail has no open ask_user.
        ingest = client.post("/api/v1/live-sessions/live-1/events", json={
            "events": [{"id": "1", "type": "user.message", "data": {"content": "hello"}}],
        })
        assert ingest.status_code == 200
        with_log = client.get("/api/v1/sessions/live-1/attention/current").json()
        assert (with_log["reason"], with_log["availability"], with_log["detail"]) == (
            "input_required", "available", "Continue after restart?",
        )
