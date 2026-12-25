"""Use disposable Dispatch state; no Worktrees or waiter process is contacted."""

from __future__ import annotations

from argparse import Namespace
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from agent_dispatch import __main__ as cli
from agent_dispatch.client import DispatchClient
from agent_dispatch.client_errors import DispatchError
from agent_dispatch.coordinator import create_app
from agent_dispatch.legacy_waiter_preview import OriginalWaiterClaim
from agent_dispatch.queue_task_recovery import _captured
from agent_dispatch.task_recovery_cli import _cmd_legacy_waiter_preview
from tests._helpers import RepoDefaultingQueue as TaskQueue
from tests.test_task_scope_auth import CONTROL_TOKEN, TOKEN, _auth

OWNER = "host-a/project-a/workspace+adopted"
WORKER = "headless-real-owner"
HOST = "Host-A"
WORKSPACE = f"{HOST}/workspace+adopted"


def _retired(queue: TaskQueue, *, armed: bool) -> tuple[str, OriginalWaiterClaim]:
    task = queue.create("fixture")
    queue.claim_one(WORKER, task_id=task.id)
    queue.start(task.id, WORKER, owner_session_id="original-session")
    queue.suspend(task.id, WORKER, reason="fixture")
    if armed:
        waiter = queue.register_run_waiter(
            task.id, pid=101, host=HOST, start_token="original-start",
            resume_worktree=WORKSPACE, command=["fixture"],
        )
        queue.recover_dead_run_waiter(
            task.id, generation=1, reason="fixture", message="original prompt", sender="fixture",
        )
    else:
        waiter = queue.prepare_run_waiter(
            task.id, worker_id=WORKER, host=HOST, reason="fixture",
            resume_worktree=WORKSPACE, command=["fixture"],
        )
        queue.cancel_preparing_run_waiter(task.id, generation=1, reason="fixture")
    queue.complete(task.id, WORKER, result_ref="fixture result")
    assert queue.claim_due_run_waiter_wake() is None
    binding = {
        "ref": f"{task.id}:1", "kind": "task", "worktree_id": "workspace+adopted",
        "machine": "host-a", "project": "project-a", "creation_nonce": "record-1",
        "claim_nonce": "claim-1", "contract": "context-handoff-creator-claim/v1",
    }
    original = OriginalWaiterClaim.from_launch({
        "detached": True, "pid": 101, "resume_worktree": WORKSPACE,
        "waiter": {**waiter, "state": "preparing"},
        "suspended": {
            "generation": waiter["task_generation"], "waiter_generation": 1,
            "owner_session_id": "original-session", "claim_key": binding["ref"],
            "claim": {**binding, "state": "active", "claim_binding": binding},
        },
        "argv": ["not passed to the coordinator"],
    })
    return task.id, original


def _state(queue: TaskQueue, task: str) -> dict[str, Any]:
    with queue._connect() as conn:
        return _captured(queue, conn, task)


@pytest.mark.parametrize("armed", [True, False])
def test_preview_matches_only_historical_evidence_and_never_mutates(
    tmp_path: Path, armed: bool,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task, original = _retired(queue, armed=armed)
    before = _state(queue, task)
    route = f"/tasks/{task}/legacy-waiter-preview/1"
    body = {"owner_ref": OWNER, "original": original.model_dump()}
    with TestClient(create_app(queue, token=TOKEN, control_token=CONTROL_TOKEN)) as client:
        assert client.post(route, json=body, headers=_auth(TOKEN)).status_code == 403
        response = client.post(route, json=body, headers=_auth(CONTROL_TOKEN))
        assert response.status_code == 200, response.text
        matched = response.json()
        assert matched["retained_waiter_fields_match"]
        assert matched["original_claim_binding"] == "unverified"
        assert matched["execution_custody"] == "not_recorded"
        assert matched["process_evidence"] == (
            "pid_matches_incarnation_unverified" if armed else "never_armed"
        )
        with queue._connect() as conn:
            identity = conn.execute("SELECT identity FROM workspace_queue_identity").fetchone()
        assert matched["queue_identity"] == identity["identity"]
        assert matched["workspace_claim"] == "unobserved" and not matched["dispatch_refusals"]
        assert not {"revision", "settled", "eligible", "argv"} & matched.keys()
        assert len(matched["wake_history"]) == int(armed)
        for owner, receipt in (
            (OWNER, None), ("host-a/other-project/workspace+adopted", original.model_dump()),
        ):
            refused = client.post(
                route, json={"owner_ref": owner, "original": receipt},
                headers=_auth(CONTROL_TOKEN),
            ).json()
            assert not refused["retained_waiter_fields_match"] and refused["dispatch_refusals"]
            assert refused["original_claim_binding"] == "unverified"
            assert refused["process_evidence"] == "unavailable"
            assert refused["retained_host"] == HOST
            assert refused["retained_resume_worktree"] == WORKSPACE
    assert _state(queue, task) == before


def test_preview_does_not_interpret_pending_or_unqualified_settlement_as_a_receipt(
    tmp_path: Path,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task, original = _retired(queue, armed=True)
    route = f"/tasks/{task}/legacy-waiter-preview/1"
    body = {"owner_ref": OWNER, "original": original.model_dump()}
    with queue._connect() as conn:
        for index in range(101):
            queue._audit(
                conn, task, ts=float(index), from_status="completed", to_status="completed",
                worker=WORKER, note="unrelated history",
            )
        conn.execute(
            "UPDATE task_events SET task_relationship='{}' WHERE task_id=?", (task,),
        )
    with TestClient(create_app(queue, token=TOKEN, control_token=CONTROL_TOKEN)) as client:
        for state in ("pending", "not_sent"):
            with queue._connect() as conn:
                conn.execute(
                    "UPDATE run_waiter_wakes SET execution_send_state=?, execution_send='{}'"
                    " WHERE task_id=?", (state, task),
                )
            response = client.post(route, json=body, headers=_auth(CONTROL_TOKEN))
            assert response.status_code == 200, response.text
            result = response.json()
            assert result["execution_custody"] == "recorded_unverified"
            assert result["wake_history"][0]["recorded_send_state"] == state
            assert "recorded execution custody must be verified" in result["dispatch_refusals"][0]


@pytest.mark.parametrize("authority", ["central", "pinned", "legacy-override", "shared-override"])
def test_control_only_cli_uses_same_authority_for_discovery_and_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    authority: str,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task, _original = _retired(queue, armed=True)
    shared = "http://central.invalid"
    override = "http://127.0.0.1:19847"
    endpoints = {
        "central": shared, "pinned": override, "legacy-override": override,
        "shared-override": shared,
    }
    expected_url = endpoints[authority]
    monkeypatch.setattr(cli, "shared_url", lambda: shared)
    if authority in {"legacy-override", "shared-override"}:
        monkeypatch.setenv("AGENT_DISPATCH_URL", expected_url + "/")
        expected_url += "/"
    monkeypatch.setattr(cli, "shared_token", lambda: pytest.fail("ordinary data token fetched"))
    monkeypatch.setattr(
        cli, "has_live_local_coordinator", lambda: pytest.fail("ordinary local health probe used"),
    )
    if authority == "shared-override":
        monkeypatch.setattr(cli, "shared_control_token", lambda: CONTROL_TOKEN)
        monkeypatch.setattr(
            cli, "client_control_token", lambda: pytest.fail("local control credential fetched"),
        )
    with TestClient(create_app(queue, token=TOKEN, control_token=CONTROL_TOKEN)) as server:
        authority_env = "central" if authority == "central" else ""
        monkeypatch.setenv("AGENT_DISPATCH_TASK_AUTHORITY", authority_env)

        def send(request: httpx.Request) -> httpx.Response:
            return server.request(
                request.method, str(request.url), headers=request.headers, content=request.content,
            )

        def client(url: str, **kwargs: Any) -> DispatchClient:
            assert url == expected_url
            assert kwargs["token"] is None
            kwargs.pop("transport").close()
            return DispatchClient(url, transport=httpx.MockTransport(send), **kwargs)

        monkeypatch.setattr(cli, "DispatchClient", client)
        if authority == "legacy-override":
            with pytest.raises(DispatchError, match="pinned preview URL"):
                _cmd_legacy_waiter_preview(Namespace(
                    task_id=task, generation=1, owner_ref=OWNER, original_receipt=None,
                ))
        assert _cmd_legacy_waiter_preview(Namespace(
            task_id=task, generation=1, owner_ref=OWNER, original_receipt=None,
            control_token=None if authority == "shared-override" else CONTROL_TOKEN,
            url=override if authority == "pinned" else None,
        )) == 0
        with pytest.raises(DispatchError) as rejected:
            _cmd_legacy_waiter_preview(Namespace(
                task_id=task, generation=1, owner_ref=OWNER, original_receipt=None,
                control_token="wrong-control",
                url=override if authority == "pinned" else None,
            ))
        assert rejected.value.status_code == 401
    assert '"execution_custody": "not_recorded"' in capsys.readouterr().out


@pytest.mark.parametrize("local", [False, True])
def test_preview_never_discovers_or_uses_implicit_local_endpoint(
    monkeypatch: pytest.MonkeyPatch, local: bool,
) -> None:
    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("preview resolved credentials or opened a client for an untrusted target")

    monkeypatch.delenv("AGENT_DISPATCH_URL", raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_ENDPOINT", "tcp://127.0.0.1:9847")
    monkeypatch.setattr(cli, "client_url", forbidden)
    monkeypatch.setattr(cli, "client_control_token", forbidden)
    monkeypatch.setattr(cli, "DispatchClient", forbidden)
    with pytest.raises(DispatchError, match="explicit coordinator URL"):
        _cmd_legacy_waiter_preview(Namespace(
            task_id="a" * 32, generation=1, owner_ref=OWNER, original_receipt=None, local=local,
        ))


@pytest.mark.parametrize("task,generation", [("invalid/id", 1), ("a" * 32, 0), ("a" * 32, True)])
def test_invalid_preview_subject_never_uses_control_credentials_or_transport(
    task: str, generation: int,
) -> None:
    def forbidden(*_args: Any) -> Any:
        pytest.fail("invalid preview reached credential resolution or transport")

    with DispatchClient(
        "http://testserver", control_token=forbidden, transport=httpx.MockTransport(forbidden),
    ) as client, pytest.raises(ValueError):
        client.legacy_waiter_preview(task, generation, OWNER)


def test_preview_does_not_send_an_unprojected_receipt_or_use_missing_control(
    tmp_path: Path,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task, original = _retired(queue, armed=True)
    calls = []

    def forbidden(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        pytest.fail("unvalidated preview reached transport")

    with DispatchClient(
        "http://testserver", token=TOKEN, transport=httpx.MockTransport(forbidden),
    ) as client:
        with pytest.raises(ValueError, match="normalized original"):
            client.legacy_waiter_preview(
                task, 1, OWNER, original={**original.model_dump(), "argv": ["not forwarded"]},
            )
        with pytest.raises(DispatchError, match="configured control credentials"):
            client.legacy_waiter_preview(task, 1, OWNER, original=original.model_dump())
    assert not calls


def test_preview_checks_control_authorization_before_uploading_receipt(tmp_path: Path) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task, original = _retired(queue, armed=True)
    with TestClient(create_app(queue, token=TOKEN, control_token=CONTROL_TOKEN)) as server:
        def send(request: httpx.Request) -> httpx.Response:
            assert request.method == "GET" and request.url.path == "/control-readiness"
            assert not request.content
            return server.request(request.method, str(request.url), headers=request.headers)

        with DispatchClient(
            "http://testserver", control_token=TOKEN, transport=httpx.MockTransport(send),
        ) as client, pytest.raises(DispatchError) as rejected:
            client.legacy_waiter_preview(task, 1, OWNER, original=original.model_dump())
        assert rejected.value.status_code == 403


@pytest.mark.parametrize(("code", "expected"), [(404, 426), (200, 502)])
def test_preview_rejects_missing_or_malformed_control_readiness(code: int, expected: int) -> None:
    def readiness(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and request.url.path == "/control-readiness"
        return httpx.Response(code, text="not a readiness receipt")

    with DispatchClient(
        "http://testserver", control_token=CONTROL_TOKEN,
        transport=httpx.MockTransport(readiness),
    ) as client, pytest.raises(DispatchError) as rejected:
        client.legacy_waiter_preview("a" * 32, 1, OWNER)
    assert rejected.value.status_code == expected


def test_preview_rejects_default_transport_before_resolving_control_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden() -> str:
        pytest.fail("preview resolved credentials for an implicit transport")

    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid")
    with DispatchClient("http://testserver", control_token=forbidden) as client:
        with pytest.raises(DispatchError, match="explicit proxy-free transport"):
            client.legacy_waiter_preview("a" * 32, 1, OWNER)
