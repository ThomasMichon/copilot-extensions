"""Tests for worktree-level "slow chat" steering cards across queue, HTTP, client, and CLI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from agent_dispatch import __main__ as cli_main
from agent_dispatch import steering
from agent_dispatch.client import DispatchClient, DispatchError
from agent_dispatch.coordinator import create_app
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_records import TaskError
from agent_dispatch.queue_worktree_steering import WorktreeSteerStore


def _sample_card() -> dict[str, Any]:
    fields = steering.parse_request_input(
        "scope:choice[full,web-only],targets:multichoice[web,tui],"
        "rationale:textarea?scope=web-only,ticket:text"
    )
    return steering.build_card(
        title="Approve rollout scope",
        status="Ready for operator decision",
        link="https://example.invalid/pr/42",
        body="Choose which surfaces to include in the rollout.",
        request_input=fields,
    )


def test_worktree_steer_cardinality_postures_drafts_cas_and_idempotency(tmp_path: Path) -> None:
    queue = WorktreeSteerStore(tmp_path / "worktree-steers.sqlite3")
    card = _sample_card()

    # Invalid posture rejected
    with pytest.raises(TaskError, match="invalid posture"):
        queue.post_worktree_steer("wt-alpha", card=card, posture="unknown")

    # Post active card with suspended_idle posture
    posted = queue.post_worktree_steer(
        "wt-alpha",
        card=card,
        posture="suspended_idle",
        machine="host-a",
        repo="https://github.com/AcmeOrg/DemoRepo.git",
        sender="worker-a",
    )
    assert posted["status"] == "awaiting_steer"
    assert posted["posture"] == "suspended_idle"
    assert posted["repo"] == "github.com/AcmeOrg/DemoRepo"
    assert posted["card_draft_revision"] == 0

    # At-most-one active steering request per (machine, worktree_id)
    with pytest.raises(TaskError, match="already has an active steering request"):
        queue.post_worktree_steer("wt-alpha", card=card, machine="host-a")

    # Different machine or worktree is independent
    other_host = queue.post_worktree_steer(
        "wt-alpha",
        card=card,
        posture="background_working",
        machine="host-b",
    )
    assert other_host["posture"] == "background_working"

    # Supersede atomically retires previous active card and posts the new one
    superseded_new = queue.post_worktree_steer(
        "wt-alpha",
        card={**card, "title": "Updated rollout scope"},
        posture="background_working",
        machine="host-a",
        repo="github.com/AcmeOrg/DemoRepo",
        supersede=True,
    )
    assert superseded_new["id"] != posted["id"]
    assert superseded_new["status"] == "awaiting_steer"
    old_row = queue.get_worktree_steer("wt-alpha", machine="host-a", steer_id=posted["id"])
    assert old_row is not None
    assert old_row["status"] == "superseded"

    # Guarded draft save & clear fenced by (steering_revision, card_draft_revision)
    rev = superseded_new["steering_revision"]
    draft1 = queue.save_worktree_steer_draft(
        "wt-alpha",
        machine="host-a",
        fields={"scope": "web-only"},
        expected_revision=rev,
        expected_draft_revision=0,
    )
    assert draft1["card_draft"] == {"scope": "web-only"}
    assert draft1["card_draft_revision"] == 1

    # Stale draft revision rejected
    with pytest.raises(TaskError, match="card_draft_revision changed"):
        queue.save_worktree_steer_draft(
            "wt-alpha",
            machine="host-a",
            fields={"scope": "full"},
            expected_revision=rev,
            expected_draft_revision=0,
        )

    # Stale steering_revision rejected
    with pytest.raises(TaskError, match="steering_revision changed"):
        queue.save_worktree_steer_draft(
            "wt-alpha",
            machine="host-a",
            fields={"scope": "full"},
            expected_revision="stale-rev",
            expected_draft_revision=1,
        )

    cleared = queue.clear_worktree_steer_draft(
        "wt-alpha",
        machine="host-a",
        expected_revision=rev,
        expected_draft_revision=1,
    )
    assert cleared["card_draft"] is None
    assert cleared["card_draft_revision"] == 2

    # Conditional show_when validation catches invalid hidden field submission
    with pytest.raises(TaskError, match="only valid when"):
        queue.submit_worktree_steer(
            "wt-alpha",
            machine="host-a",
            fields={"scope": "full", "rationale": "should not be valid when scope=full"},
            expected_revision=rev,
            sender="operator",
        )

    # Stale steering_revision submit rejected
    with pytest.raises(TaskError, match="steering_revision changed"):
        queue.submit_worktree_steer(
            "wt-alpha",
            machine="host-a",
            fields={"scope": "web-only", "rationale": "staged rollout"},
            expected_revision="wrong-rev",
            sender="operator",
        )

    # Valid submit transitions to answered and supports idempotent replay
    submitted = queue.submit_worktree_steer(
        "wt-alpha",
        machine="host-a",
        fields={
            "scope": "web-only",
            "targets": json.dumps(["web"]),
            "rationale": "staged rollout",
            "ticket": "T-12",
        },
        expected_revision=rev,
        sender="operator",
        request_id="req-001",
    )
    assert submitted["status"] == "answered"
    assert submitted["idempotent_replay"] is False
    assert submitted["steering_revision"] != rev

    replay = queue.submit_worktree_steer(
        "wt-alpha",
        machine="host-a",
        fields={
            "scope": "web-only",
            "targets": json.dumps(["web"]),
            "rationale": "staged rollout",
            "ticket": "T-12",
        },
        expected_revision=rev,
        sender="operator",
        request_id="req-001",
    )
    assert replay["idempotent_replay"] is True
    assert replay["id"] == submitted["id"]

    # Reusing request_id with different payload is rejected
    with pytest.raises(TaskError, match="already used for a different submission"):
        queue.submit_worktree_steer(
            "wt-alpha",
            machine="host-a",
            fields={"scope": "full"},
            expected_revision=rev,
            sender="operator",
            request_id="req-001",
        )

    # Agent consumes answered steering response
    consumed = queue.take_worktree_steer("wt-alpha", machine="host-a", consumer="worker-a")
    assert consumed["status"] == "consumed"
    assert consumed["consumed_by"] == "worker-a"
    assert consumed["answer"]["scope"] == "web-only"

    # Second take fails cleanly
    with pytest.raises(TaskError, match="no answered steering response"):
        queue.take_worktree_steer("wt-alpha", machine="host-a", consumer="worker-a")

    # Withdraw respects optional expected_revision
    with pytest.raises(TaskError, match="steering_revision changed"):
        queue.withdraw_worktree_steer(
            "wt-alpha",
            machine="host-b",
            expected_revision="bad-rev",
        )
    withdrawn = queue.withdraw_worktree_steer(
        "wt-alpha",
        machine="host-b",
        expected_revision=other_host["steering_revision"],
        reason="operator handled out-of-band",
    )
    assert withdrawn["status"] == "withdrawn"
    assert withdrawn["withdraw_reason"] == "operator handled out-of-band"


def test_worktree_steer_coordinator_http_client_and_events(tmp_path: Path) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    app = create_app(queue, token="api-secret", control_token="ctrl-secret")
    events: list[dict[str, Any]] = []
    orig_publish = app.state.bus.publish

    def _capture_publish(event: dict[str, Any]) -> None:
        events.append(event)
        orig_publish(event)

    app.state.bus.publish = _capture_publish

    with TestClient(app) as tc:
        # Unauthenticated request rejected
        resp_unauth = tc.get("/worktree-steers")
        assert resp_unauth.status_code == 401

        auth_headers = {"Authorization": "Bear" + "er " + "api-secret"}

        # Missing worktree returns 404
        assert tc.get("/worktree-steers/missing-wt", headers=auth_headers).status_code == 404

        class _TestClientTransport(httpx.BaseTransport):
            def handle_request(self, request: httpx.Request) -> httpx.Response:
                r = tc.request(
                    request.method,
                    str(request.url.copy_with(scheme="", netloc=b"")),
                    headers=dict(request.headers),
                    content=request.content,
                )
                return httpx.Response(
                    status_code=r.status_code,
                    headers=dict(r.headers),
                    content=r.content,
                    request=request,
                )

        with DispatchClient(
            "http://testserver",
            token="api-secret",
            transport=_TestClientTransport(),
        ) as client:
            card = _sample_card()
            posted = client.post_worktree_steer(
                "wt-http-1",
                card=card,
                posture="suspended_idle",
                machine="host-1",
                repo="github.com/AcmeOrg/DemoRepo",
                sender="agent-1",
            )
            assert posted["status"] == "awaiting_steer"

            # Duplicate active post returns HTTP 409
            with pytest.raises(DispatchError) as exc_dup:
                client.post_worktree_steer("wt-http-1", card=card, machine="host-1")
            assert exc_dup.value.status_code == 409

            listed = client.list_worktree_steers(machine="host-1")
            assert len(listed) == 1
            assert listed[0]["id"] == posted["id"]

            fetched = client.get_worktree_steer("wt-http-1", machine="host-1")
            assert fetched["id"] == posted["id"]

            draft = client.save_worktree_steer_draft(
                "wt-http-1",
                machine="host-1",
                fields={"scope": "full"},
                expected_revision=posted["steering_revision"],
                expected_draft_revision=0,
            )
            assert draft["card_draft_revision"] == 1

            # Stale draft clear returns HTTP 409
            with pytest.raises(DispatchError) as exc_draft:
                client.clear_worktree_steer_draft(
                    "wt-http-1",
                    machine="host-1",
                    expected_revision=posted["steering_revision"],
                    expected_draft_revision=0,
                )
            assert exc_draft.value.status_code == 409

            cleared = client.clear_worktree_steer_draft(
                "wt-http-1",
                machine="host-1",
                expected_revision=posted["steering_revision"],
                expected_draft_revision=1,
            )
            assert cleared["card_draft"] is None

            answered = client.submit_worktree_steer(
                "wt-http-1",
                machine="host-1",
                fields={"scope": "full", "ticket": "T-99"},
                expected_revision=posted["steering_revision"],
                sender="operator",
                request_id="http-req-1",
            )
            assert answered["status"] == "answered"

            taken = client.take_worktree_steer("wt-http-1", machine="host-1", consumer="agent-1")
            assert taken["status"] == "consumed"

            # Post another and withdraw it
            posted2 = client.post_worktree_steer(
                "wt-http-1",
                card=card,
                posture="background_working",
                machine="host-1",
            )
            withdrawn = client.withdraw_worktree_steer(
                "wt-http-1",
                machine="host-1",
                expected_revision=posted2["steering_revision"],
                reason="no longer needed",
            )
            assert withdrawn["status"] == "withdrawn"

    event_types = [ev.get("type") for ev in events]
    assert "worktree_steer.posted" in event_types
    assert "worktree_steer.draft_saved" in event_types
    assert "worktree_steer.draft_cleared" in event_types
    assert "worktree_steer.submitted" in event_types
    assert "worktree_steer.consumed" in event_types
    assert "worktree_steer.withdrawn" in event_types


def test_worktree_steer_cli_subcommands_roundtrip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    app = create_app(queue)

    with TestClient(app) as tc:
        class _CliTransport(httpx.BaseTransport):
            def handle_request(self, request: httpx.Request) -> httpx.Response:
                r = tc.request(
                    request.method,
                    str(request.url.copy_with(scheme="", netloc=b"")),
                    headers=dict(request.headers),
                    content=request.content,
                )
                return httpx.Response(
                    status_code=r.status_code,
                    headers=dict(r.headers),
                    content=r.content,
                    request=request,
                )

        monkeypatch.setattr(
            cli_main,
            "_client",
            lambda _args: DispatchClient("http://testserver", transport=_CliTransport()),
        )

        rc = cli_main.main(
            [
                "worktree-steer",
                "post",
                "wt-cli-1",
                "--title",
                "CLI Slow Chat",
                "--body",
                "Pick one",
                "--request-input",
                "choice_a:choice[yes,no]",
                "--posture",
                "background_working",
                "--machine",
                "box-1",
            ]
        )
        assert rc == 0
        posted = json.loads(capsys.readouterr().out)
        assert posted["status"] == "awaiting_steer"
        assert posted["posture"] == "background_working"

        rc = cli_main.main(["worktree-steer", "list", "--machine", "box-1"])
        assert rc == 0
        listed = json.loads(capsys.readouterr().out)
        assert len(listed) == 1

        rc = cli_main.main(
            [
                "worktree-steer",
                "draft-save",
                "wt-cli-1",
                "--machine",
                "box-1",
                "--expected-revision",
                posted["steering_revision"],
                "--expected-draft-revision",
                "0",
                "--field",
                "choice_a=yes",
            ]
        )
        assert rc == 0
        drafted = json.loads(capsys.readouterr().out)
        assert drafted["card_draft_revision"] == 1

        rc = cli_main.main(
            [
                "worktree-steer",
                "submit",
                "wt-cli-1",
                "--machine",
                "box-1",
                "--expected-revision",
                posted["steering_revision"],
                "--field",
                "choice_a=yes",
                "--request-id",
                "cli-req-1",
            ]
        )
        assert rc == 0
        submitted = json.loads(capsys.readouterr().out)
        assert submitted["status"] == "answered"

        rc = cli_main.main(
            ["worktree-steer", "take", "wt-cli-1", "--machine", "box-1", "--consumer", "agent-cli"]
        )
        assert rc == 0
        taken = json.loads(capsys.readouterr().out)
        assert taken["status"] == "consumed"
        assert taken["answer"] == {"choice_a": "yes"}
