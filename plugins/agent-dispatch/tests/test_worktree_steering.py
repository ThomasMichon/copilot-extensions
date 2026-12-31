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
from agent_dispatch.client import DispatchClient, DispatchError, DispatchUpgradeRequired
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
    repo = "github.com/AcmeOrg/DemoRepo"

    # Invalid posture rejected
    with pytest.raises(TaskError, match="invalid posture"):
        queue.post_worktree_steer(
            "wt-alpha", repo=repo, machine="host-a", card=card, posture="unknown"
        )

    # Missing repo or machine rejected
    with pytest.raises(TaskError, match="repo"):
        queue.post_worktree_steer("wt-alpha", repo="", machine="host-a", card=card)
    with pytest.raises(TaskError, match="machine"):
        queue.post_worktree_steer("wt-alpha", repo=repo, machine="", card=card)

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
    assert posted["repo"] == repo
    assert posted["card_draft_revision"] == 0

    # At-most-one active steering request per (repo, machine, worktree_id)
    with pytest.raises(TaskError, match="already has an active steering request"):
        queue.post_worktree_steer("wt-alpha", repo=repo, card=card, machine="host-a")

    # Different machine or worktree is independent
    other_host = queue.post_worktree_steer(
        "wt-alpha",
        repo=repo,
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
        repo=repo,
        supersede=True,
    )
    assert superseded_new["id"] != posted["id"]
    assert superseded_new["status"] == "awaiting_steer"
    old_row = queue.get_worktree_steer(
        "wt-alpha", repo=repo, machine="host-a", steer_id=posted["id"]
    )
    assert old_row is not None
    assert old_row["status"] == "superseded"

    # Guarded draft save & clear fenced by (steering_revision, card_draft_revision)
    rev = superseded_new["steering_revision"]
    draft1 = queue.save_worktree_steer_draft(
        "wt-alpha",
        repo=repo,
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
            repo=repo,
            machine="host-a",
            fields={"scope": "full"},
            expected_revision=rev,
            expected_draft_revision=0,
        )

    # Stale steering_revision rejected
    with pytest.raises(TaskError, match="steering_revision changed"):
        queue.save_worktree_steer_draft(
            "wt-alpha",
            repo=repo,
            machine="host-a",
            fields={"scope": "full"},
            expected_revision="stale-rev",
            expected_draft_revision=1,
        )

    cleared = queue.clear_worktree_steer_draft(
        "wt-alpha",
        repo=repo,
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
            repo=repo,
            machine="host-a",
            fields={"scope": "full", "rationale": "should not be valid when scope=full"},
            expected_revision=rev,
            sender="operator",
        )

    # Stale steering_revision submit rejected
    with pytest.raises(TaskError, match="steering_revision changed"):
        queue.submit_worktree_steer(
            "wt-alpha",
            repo=repo,
            machine="host-a",
            fields={"scope": "web-only", "rationale": "staged rollout"},
            expected_revision="wrong-rev",
            sender="operator",
        )

    # Valid submit transitions to answered and supports idempotent replay
    submitted = queue.submit_worktree_steer(
        "wt-alpha",
        repo=repo,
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
        repo=repo,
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
            repo=repo,
            machine="host-a",
            fields={"scope": "full"},
            expected_revision=rev,
            sender="operator",
            request_id="req-001",
        )

    # Agent consumes answered steering response
    consumed = queue.take_worktree_steer(
        "wt-alpha", repo=repo, machine="host-a", consumer="worker-a"
    )
    assert consumed["status"] == "consumed"
    assert consumed["consumed_by"] == "worker-a"
    assert consumed["answer"]["scope"] == "web-only"

    # Second take fails cleanly
    with pytest.raises(TaskError, match="no answered steering response"):
        queue.take_worktree_steer("wt-alpha", repo=repo, machine="host-a", consumer="worker-a")

    # Withdraw requires matching expected_revision
    with pytest.raises(TaskError, match="steering_revision changed"):
        queue.withdraw_worktree_steer(
            "wt-alpha",
            repo=repo,
            machine="host-b",
            expected_revision="bad-rev",
        )
    withdrawn = queue.withdraw_worktree_steer(
        "wt-alpha",
        repo=repo,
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
        assert (
            tc.get(
                "/worktree-steers/missing-wt",
                params={"repo": "github.com/AcmeOrg/DemoRepo", "machine": "host-1"},
                headers=auth_headers,
            ).status_code
            == 404
        )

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
            repo = "github.com/AcmeOrg/DemoRepo"
            posted = client.post_worktree_steer(
                "wt-http-1",
                repo=repo,
                card=card,
                posture="suspended_idle",
                machine="host-1",
                sender="agent-1",
            )
            assert posted["status"] == "awaiting_steer"

            # Duplicate active post returns HTTP 409
            with pytest.raises(DispatchError) as exc_dup:
                client.post_worktree_steer("wt-http-1", repo=repo, card=card, machine="host-1")
            assert exc_dup.value.status_code == 409

            listed = client.list_worktree_steers(machine="host-1")
            assert len(listed) == 1
            assert listed[0]["id"] == posted["id"]

            fetched = client.get_worktree_steer("wt-http-1", repo=repo, machine="host-1")
            assert fetched["id"] == posted["id"]

            draft = client.save_worktree_steer_draft(
                "wt-http-1",
                repo=repo,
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
                    repo=repo,
                    machine="host-1",
                    expected_revision=posted["steering_revision"],
                    expected_draft_revision=0,
                )
            assert exc_draft.value.status_code == 409

            cleared = client.clear_worktree_steer_draft(
                "wt-http-1",
                repo=repo,
                machine="host-1",
                expected_revision=posted["steering_revision"],
                expected_draft_revision=1,
            )
            assert cleared["card_draft"] is None

            answered = client.submit_worktree_steer(
                "wt-http-1",
                repo=repo,
                machine="host-1",
                fields={"scope": "full", "ticket": "T-99"},
                expected_revision=posted["steering_revision"],
                sender="operator",
                request_id="http-req-1",
            )
            assert answered["status"] == "answered"

            taken = client.take_worktree_steer(
                "wt-http-1", repo=repo, machine="host-1", consumer="agent-1"
            )
            assert taken["status"] == "consumed"

            # Post another and withdraw it
            posted2 = client.post_worktree_steer(
                "wt-http-1",
                repo=repo,
                card=card,
                posture="background_working",
                machine="host-1",
            )
            withdrawn = client.withdraw_worktree_steer(
                "wt-http-1",
                repo=repo,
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


def test_exact_take_does_not_post_to_an_older_coordinator() -> None:
    calls: list[tuple[str, str]] = []

    def send(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json={"worktree_steering": 1})

    with DispatchClient("http://legacy.test", transport=httpx.MockTransport(send)) as client:
        with pytest.raises(DispatchUpgradeRequired, match="exact worktree steering take"):
            client.take_worktree_steer(
                "wt-original", repo="owner/repo", machine="host",
                steer_id="wsteer-original", expected_revision="original-revision",
                request_id="original-invocation",
            )
    assert calls == [("GET", "/health")]


@pytest.mark.parametrize("exact", [False, True])
def test_worktree_steer_cli_subcommands_roundtrip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exact: bool,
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
                "--repo",
                "github.com/AcmeOrg/DemoRepo",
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
                "--repo",
                "github.com/AcmeOrg/DemoRepo",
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
                "--repo",
                "github.com/AcmeOrg/DemoRepo",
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
            [
                "worktree-steer",
                "take",
                "wt-cli-1",
                "--repo",
                "github.com/AcmeOrg/DemoRepo",
                "--machine",
                "box-1",
                "--consumer",
                "agent-cli",
                *(
                    [
                        "--steer-id", posted["id"],
                        "--expected-revision", submitted["steering_revision"],
                        "--request-id", "cli-take-1",
                    ] if exact else []
                ),
            ]
        )
        assert rc == 0
        taken = json.loads(capsys.readouterr().out)
        assert taken["status"] == "consumed"
        assert taken["answer"] == {"choice_a": "yes"}


def test_worktree_steer_idempotent_post_take_wake_status_list_all_upgrade_and_dry_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = WorktreeSteerStore(tmp_path / "worktree-steers.sqlite3")
    card = _sample_card()
    repo = "github.com/AcmeOrg/DemoRepo"

    # 1. Retry-safe post(..., supersede=True, request_id=...) preserves intervening draft
    first = store.post_worktree_steer(
        "wt-retry",
        repo=repo,
        card=card,
        posture="suspended_idle",
        machine="m1",
        supersede=True,
        request_id="post-req-1",
    )
    assert first["idempotent_replay"] is False
    drafted = store.save_worktree_steer_draft(
        "wt-retry",
        repo=repo,
        machine="m1",
        fields={"scope": "web-only"},
        expected_revision=first["steering_revision"],
        expected_draft_revision=0,
    )
    assert drafted["card_draft"] == {"scope": "web-only"}

    # Simulated retry after lost HTTP response does NOT supersede or strand the draft
    replayed_post = store.post_worktree_steer(
        "wt-retry",
        repo=repo,
        card=card,
        posture="suspended_idle",
        machine="m1",
        supersede=True,
        request_id="post-req-1",
    )
    assert replayed_post["idempotent_replay"] is True
    assert replayed_post["id"] == first["id"]
    assert replayed_post["status"] == "awaiting_steer"
    assert replayed_post["card_draft"] == {"scope": "web-only"}
    assert replayed_post["card_draft_revision"] == 1

    # Conflicting payload with same post request_id is rejected
    with pytest.raises(TaskError, match="already used for a different post"):
        store.post_worktree_steer(
            "wt-retry",
            repo=repo,
            card={**card, "title": "Different title"},
            posture="suspended_idle",
            machine="m1",
            supersede=True,
            request_id="post-req-1",
        )

    # 2. Honest wake_status reporting (wake=True -> unsupported; wake=False -> skipped)
    ans1 = store.submit_worktree_steer(
        "wt-retry",
        repo=repo,
        machine="m1",
        fields={"scope": "full"},
        expected_revision=first["steering_revision"],
        sender="op",
        request_id="sub-1",
        wake=True,
    )
    assert ans1["woken"] is False
    assert ans1["wake_status"] == "unsupported"
    assert ans1["wake_requested"] is True

    # Post and answer a second card so two answered cards exist on (repo, m1, wt-retry)
    second = store.post_worktree_steer(
        "wt-retry",
        repo=repo,
        card={**card, "title": "Second question"},
        posture="background_working",
        machine="m1",
        request_id="post-req-2",
    )
    ans2 = store.submit_worktree_steer(
        "wt-retry",
        repo=repo,
        machine="m1",
        fields={"scope": "web-only", "rationale": "second"},
        expected_revision=second["steering_revision"],
        sender="op",
        request_id="sub-2",
        wake=False,
    )
    assert ans2["woken"] is False
    assert ans2["wake_status"] == "skipped"
    assert ans2["wake_requested"] is False

    # 3. Retry-safe take with request_id returns exact first consumed card without
    #    consuming the other answered card or returning 404
    t1 = store.take_worktree_steer(
        "wt-retry", repo=repo, machine="m1", consumer="agent-1", request_id="take-req-1"
    )
    assert t1["idempotent_replay"] is False
    assert t1["status"] == "consumed"

    t1_retry = store.take_worktree_steer(
        "wt-retry", repo=repo, machine="m1", consumer="agent-1", request_id="take-req-1"
    )
    assert t1_retry["idempotent_replay"] is True
    assert t1_retry["id"] == t1["id"]

    # The other answered card is still unconsumed and available for a fresh request_id
    remaining = store.list_worktree_steers(
        status="answered", repo=repo, machine="m1", worktree_id="wt-retry"
    )
    assert len(remaining) == 1
    assert remaining[0]["id"] != t1["id"]

    with pytest.raises(TaskError, match="already used for a different take"):
        store.take_worktree_steer(
            "wt-retry", repo=repo, machine="m1", consumer="other-agent", request_id="take-req-1"
        )

    # 4. Client list_worktree_steers(status=None) sends status=all (returns history)
    queue = TaskQueue(tmp_path / "tasks.db")
    app = create_app(queue)
    with TestClient(app) as tc:
        class _TcTransport(httpx.BaseTransport):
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

        with DispatchClient("http://testserver", transport=_TcTransport()) as client:
            c1 = client.post_worktree_steer("wt-hist", repo=repo, card=card, machine="m2")
            client.withdraw_worktree_steer(
                "wt-hist", repo=repo, machine="m2", expected_revision=c1["steering_revision"]
            )
            c2 = client.post_worktree_steer("wt-hist", repo=repo, card=card, machine="m2")
            assert len(client.list_worktree_steers(machine="m2")) == 1
            all_rows = client.list_worktree_steers(status=None, machine="m2")
            assert {r["id"] for r in all_rows} == {c1["id"], c2["id"]}

    # 5. Mixed-version upgrade check: older coordinator lacking health.worktree_steering
    #    raises DispatchUpgradeRequired before invoking /worktree-steers*
    seen_paths: list[str] = []

    class _OldCoordinatorTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            seen_paths.append(request.url.path)
            if request.url.path == "/health":
                return httpx.Response(
                    200,
                    json={"ok": True, "steering_request_context": 1},
                    request=request,
                )
            return httpx.Response(404, json={"detail": "Not Found"}, request=request)

    with DispatchClient("http://old-coord", transport=_OldCoordinatorTransport()) as old_client:
        with pytest.raises(DispatchUpgradeRequired, match="worktree_steering"):
            old_client.post_worktree_steer("wt-old", repo=repo, machine="m1", card=card)
        with pytest.raises(DispatchUpgradeRequired, match="worktree_steering"):
            old_client.list_worktree_steers()
    assert seen_paths == ["/health", "/health"]

    # 6. CLI --dry-run / -n previews never open _client or autostart a coordinator
    def _forbid_client(_args: Any) -> Any:
        raise AssertionError("dry-run must not open a client or autostart a coordinator")

    monkeypatch.setattr(cli_main, "_client", _forbid_client)
    from agent_dispatch import identity

    monkeypatch.setattr(identity, "resolve_machine", lambda: "dry-host")
    dry_run_invocations = [
        [
            "worktree-steer", "post", "wt-dry", "--repo", repo, "--title", "Dry",
            "--supersede", "--request-id", "p1", "--dry-run",
        ],
        [
            "worktree-steer", "draft-save", "wt-dry", "--repo", repo, "--expected-revision", "r1",
            "--expected-draft-revision", "0", "--field", "k=v", "-n",
        ],
        [
            "worktree-steer", "draft-clear", "wt-dry", "--repo", repo, "--expected-revision", "r1",
            "--expected-draft-revision", "1", "--dry-run",
        ],
        [
            "worktree-steer", "submit", "wt-dry", "--repo", repo, "--expected-revision", "r1",
            "--field", "k=v", "--dry-run",
        ],
        ["worktree-steer", "take", "wt-dry", "--repo", repo, "--request-id", "t1", "-n"],
        [
            "worktree-steer", "withdraw", "wt-dry", "--repo", repo,
            "--expected-revision", "r1", "--request-id", "w1", "--dry-run",
        ],
    ]
    for argv in dry_run_invocations:
        rc = cli_main.main(argv)
        assert rc == 0
        preview = json.loads(capsys.readouterr().out)
        assert preview["dry_run"] is True
        assert preview["worktree_id"] == "wt-dry"
        assert preview["repo"] == repo
        assert preview["machine"] == "dry-host"


def test_worktree_steer_project_isolation_and_withdrawal_retry_fencing(tmp_path: Path) -> None:
    store = WorktreeSteerStore(tmp_path / "worktree-steers.sqlite3")
    card = _sample_card()
    repo_a = "github.com/AcmeOrg/RepoA"
    repo_b = "github.com/AcmeOrg/RepoB"

    # Two repositories sharing the exact same worktree_id on the same host stay isolated
    card_a = store.post_worktree_steer(
        "wt-shared-1234",
        repo=repo_a,
        card={**card, "title": "RepoA prompt"},
        machine="host-1",
    )
    card_b = store.post_worktree_steer(
        "wt-shared-1234",
        repo=repo_b,
        card={**card, "title": "RepoB prompt"},
        machine="host-1",
    )
    assert card_a["id"] != card_b["id"]

    # Superseding RepoB never affects RepoA
    card_b2 = store.post_worktree_steer(
        "wt-shared-1234",
        repo=repo_b,
        card={**card, "title": "RepoB v2"},
        machine="host-1",
        supersede=True,
    )
    got_a = store.get_worktree_steer("wt-shared-1234", repo=repo_a, machine="host-1")
    got_b = store.get_worktree_steer("wt-shared-1234", repo=repo_b, machine="host-1")
    assert got_a is not None and got_a["id"] == card_a["id"]
    assert got_a["status"] == "awaiting_steer"
    assert got_b is not None and got_b["id"] == card_b2["id"]

    # Answering and taking RepoA leaves RepoB untouched
    store.submit_worktree_steer(
        "wt-shared-1234",
        repo=repo_a,
        machine="host-1",
        fields={"scope": "full"},
        expected_revision=card_a["steering_revision"],
    )
    taken_a = store.take_worktree_steer("wt-shared-1234", repo=repo_a, machine="host-1")
    assert taken_a["id"] == card_a["id"]
    still_b = store.get_worktree_steer("wt-shared-1234", repo=repo_b, machine="host-1")
    assert still_b is not None and still_b["status"] == "awaiting_steer"

    # Replacement-between-retries withdrawal fencing:
    # Withdraw card_b2 (request_id='wd-1'), post replacement card_b3, then repeat withdraw
    wd_first = store.withdraw_worktree_steer(
        "wt-shared-1234",
        repo=repo_b,
        machine="host-1",
        expected_revision=card_b2["steering_revision"],
        reason="cancelled",
        request_id="wd-1",
    )
    assert wd_first["status"] == "withdrawn"
    assert wd_first["idempotent_replay"] is False

    card_b3 = store.post_worktree_steer(
        "wt-shared-1234",
        repo=repo_b,
        card={**card, "title": "Replacement card B3"},
        machine="host-1",
    )
    assert card_b3["status"] == "awaiting_steer"

    # Retrying identical withdraw with request_id replays card_b2 without cancelling card_b3
    wd_retry = store.withdraw_worktree_steer(
        "wt-shared-1234",
        repo=repo_b,
        machine="host-1",
        expected_revision=card_b2["steering_revision"],
        reason="cancelled",
        request_id="wd-1",
    )
    assert wd_retry["idempotent_replay"] is True
    assert wd_retry["id"] == card_b2["id"]
    active_b3 = store.get_worktree_steer("wt-shared-1234", repo=repo_b, machine="host-1")
    assert active_b3 is not None and active_b3["id"] == card_b3["id"]
    assert active_b3["status"] == "awaiting_steer"

    # Retrying without request_id using card_b2's revision is refused (409), preserving card_b3
    with pytest.raises(TaskError, match="steering_revision changed"):
        store.withdraw_worktree_steer(
            "wt-shared-1234",
            repo=repo_b,
            machine="host-1",
            expected_revision=card_b2["steering_revision"],
            reason="cancelled",
        )
    active_b3_after = store.get_worktree_steer("wt-shared-1234", repo=repo_b, machine="host-1")
    assert active_b3_after is not None and active_b3_after["status"] == "awaiting_steer"


def test_worktree_steer_cli_resolves_machine_identity_for_two_hosts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import identity

    queue = TaskQueue(tmp_path / "tasks.db")
    app = create_app(queue)
    repo = "github.com/AcmeOrg/DemoRepo"

    with TestClient(app) as tc:
        class _HostTransport(httpx.BaseTransport):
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
            lambda _args: DispatchClient("http://testserver", transport=_HostTransport()),
        )

        # Unresolvable machine fails closed with exit 2 when --machine is omitted
        monkeypatch.setattr(identity, "resolve_machine", lambda: None)
        rc_fail = cli_main.main(
            ["worktree-steer", "post", "wt-same", "--repo", repo, "--title", "Fail closed"]
        )
        assert rc_fail == 2
        assert "resolve machine identity" in capsys.readouterr().err

        # Host alpha posts without --machine -> isolated to host-alpha
        monkeypatch.setattr(identity, "resolve_machine", lambda: "host-alpha")
        rc1 = cli_main.main(
            ["worktree-steer", "post", "wt-same", "--repo", repo, "--title", "Alpha card"]
        )
        assert rc1 == 0
        c_alpha = json.loads(capsys.readouterr().out)
        assert c_alpha["machine"] == "host-alpha"

        # Host beta posts with --supersede without --machine -> isolated to host-beta;
        # host-alpha's active card is NOT superseded
        monkeypatch.setattr(identity, "resolve_machine", lambda: "host-beta")
        rc2 = cli_main.main(
            [
                "worktree-steer", "post", "wt-same", "--repo", repo,
                "--title", "Beta card", "--supersede",
            ]
        )
        assert rc2 == 0
        c_beta = json.loads(capsys.readouterr().out)
        assert c_beta["machine"] == "host-beta"
        assert c_beta["id"] != c_alpha["id"]

        # Verify host-alpha's card is still awaiting_steer
        monkeypatch.setattr(identity, "resolve_machine", lambda: "host-alpha")
        rc_show = cli_main.main(["worktree-steer", "show", "wt-same", "--repo", repo])
        assert rc_show == 0
        shown_alpha = json.loads(capsys.readouterr().out)
        assert shown_alpha["id"] == c_alpha["id"]
        assert shown_alpha["status"] == "awaiting_steer"


