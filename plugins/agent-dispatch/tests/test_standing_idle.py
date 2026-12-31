"""The coordinator parks an accepted standing pairing without touching a process."""

from dataclasses import asdict
from types import SimpleNamespace
from typing import Any

import pytest

from agent_dispatch import standing_idle
from agent_dispatch.assignment_local_standing import LocalStandingRelationshipWriter
from agent_dispatch.core_v2.models import BridgeAdapterError
from agent_dispatch.overrides import StandingAttachmentSelector, set_standing_attachment_deny
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task
from agent_dispatch.standing_idle import StandingIdleFence, set_idle_posture
from tests.test_local_standing_admission import grant_recovery
from tests.test_local_standing_admission import local as local
from tests.test_standing_admission import admission as admission
from tests.test_standing_admission import materialization as materialization
from tests.test_standing_charter_exposure import CONTROL, DATA, app


def request(task: Task, fixture: SimpleNamespace, posture: str = "parked") -> dict[str, Any]:
    return {
        "posture": posture,
        "workspace": asdict(fixture.workspace),
        "expected_revision": task.standing_revision,
        "expected_generation": task.generation,
        "owner_session_id": task.owner_session_id,
        "expected_head_revision": fixture.head["revision"],
    }


def observe_idle(
    fixture: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, fault: str = ""
) -> None:
    def route() -> object:
        if fault == "unknown":
            raise BridgeAdapterError("no active local endpoint")
        return SimpleNamespace(base_url="http://fixture.invalid")

    def observe(
        method: str,
        path: str,
        **kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        assert method == "GET" and kwargs["retry_on_conn_refresh"] is False
        if path == "/health":
            return 200, {
                "service": "agent-bridge",
                "ready": True,
                "draining": False,
                "capabilities": {"retained_workspace_creation_writer_inspection": 1},
            }
        assert path == "/api/v1/sessions/original-bridge?worktree_writer=true"
        relationship = fixture.queue.task_relationship(fixture.task.id)
        participant = relationship["native_participant"]
        if fault == "hold-race":
            fixture.queue.set_hold(fixture.task.id, reason="operator hold", actor="operator")
        elif fault == "policy-race":
            declaration = fixture.declaration
            set_standing_attachment_deny(
                fixture.config.overrides_path,
                StandingAttachmentSelector(
                    declaration.namespace,
                    declaration.charter_key,
                    declaration.lane_key,
                ),
                reason="operator hold",
            )
        return 200, {
            "session_id": "original-bridge",
            "acp_session_id": fixture.head["session_id"],
            "project": fixture.workspace.project,
            "worktree_id": fixture.workspace.worktree,
            "target_dir": fixture.workspace.path,
            "status": "idle",
            "at_rest": False,
            "quiescent": fault != "busy",
            "stopping": False,
            "target_type": "local",
            "pid": 42,
            "worktree_writer_observation": {
                "key_digest": participant["journal_key"],
                "worktree_writer": participant["writer_requirement"],
                "bridge_instance": {"installation_root": participant["bridge_installation"]},
                "automatic_recovery_stopped": False,
            },
        }

    monkeypatch.setattr(
        standing_idle,
        "HttpKeyedBridgeClient",
        lambda **_: SimpleNamespace(_connection=route, _request_json=observe),
    )


def test_idle_posture_is_durable_and_retains_the_exact_pairing(
    local: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paired: Task = grant_recovery(local)  # type: ignore[no-untyped-call]
    retained = local.queue.task_relationship(paired.id)
    observe_idle(local, monkeypatch)
    path = f"/tasks/{paired.id}/standing/idle-posture"
    with app(local.queue) as api:
        assert api.put(path, json=request(paired, local), headers=DATA).status_code == 403
        response = api.put(path, json=request(paired, local), headers=CONTROL)
        assert response.status_code == 200, response.text
        assert api.put(path, json=request(paired, local), headers=CONTROL).status_code == 409

    restarted = TaskQueue(local.queue.db_path)
    restarted._standing_relationship_writer = LocalStandingRelationshipWriter(restarted)
    parked = restarted.get(paired.id)
    assert parked is not None and parked.standing_charter is not None
    binding = parked.standing_charter["idle_park"]["binding"]
    assert binding["owner_session_id"] == paired.owner_session_id
    assert parked.status == paired.status
    assert (parked.owner, parked.owner_session_id, parked.generation) == (
        paired.owner,
        paired.owner_session_id,
        paired.generation,
    )
    assert restarted.task_relationship(paired.id) == retained
    with app(restarted) as api:
        response = api.put(path, json=request(parked, local, "active"), headers=CONTROL)
        assert response.status_code == 200, response.text
        assert "idle_park" not in response.json()["standing_charter"]
    assert restarted.standing_recovery_authority(paired.id)["attempts"] == 0
    assert not any("resume" in command or "stop" in command for command in local.calls)


@pytest.mark.parametrize(
    "fault",
    ["busy", "hold-race", "policy-race", "stale-head", "successor", "unknown"],
)
def test_idle_park_fails_closed_without_losing_original_custody(
    local: SimpleNamespace,
    fault: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paired: Task = grant_recovery(local)  # type: ignore[no-untyped-call]
    observe_idle(local, monkeypatch, fault)
    expected = request(paired, local)
    retained = local.queue.task_relationship(paired.id)
    if fault == "stale-head":
        expected["expected_head_revision"] += 1
    elif fault == "successor":
        local.head.update(
            session_id="native-successor",
            revision=local.head["revision"] + 1,
            predecessor_session_id=paired.owner_session_id,
        )
        local.record_head = local.head["session_id"]
    elif fault == "unknown":
        local.bridge_unavailable = True
    bridge_calls = len([call for call in local.calls if call[0] == "selected-bridge"])

    with app(local.queue) as api:
        response = api.put(
            f"/tasks/{paired.id}/standing/idle-posture", json=expected, headers=CONTROL
        )
        assert response.status_code == 409, response.text
        if fault == "policy-race":
            assert "denied locally" in response.text
        if fault == "unknown":
            assert "already-running Bridge owner" in response.text
            assert (
                len([call for call in local.calls if call[0] == "selected-bridge"]) == bridge_calls
            )
    current = local.queue.get(paired.id)
    assert current.standing_revision == paired.standing_revision
    assert current.standing_charter == paired.standing_charter
    assert local.queue.task_relationship(paired.id) == retained
    assert not local.recovery_calls


def test_idle_posture_does_not_change_pooled_connection_timeout(
    local: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paired: Task = grant_recovery(local)  # type: ignore[no-untyped-call]
    assert paired.owner_session_id is not None
    observe_idle(local, monkeypatch)
    queue: TaskQueue = local.queue
    with queue._connect() as before:
        timeout = before.execute("PRAGMA busy_timeout").fetchone()[0]
    set_idle_posture(
        queue,
        paired.id,
        local.workspace,
        fence=StandingIdleFence(
            paired.standing_revision,
            paired.generation,
            paired.owner_session_id,
            local.head["revision"],
        ),
        parked=True,
    )
    with queue._connect() as after:
        assert after is before
        assert after.execute("PRAGMA busy_timeout").fetchone()[0] == timeout
