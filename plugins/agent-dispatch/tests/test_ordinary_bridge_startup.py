"""Ordinary bridge agents are stored before their first model prompt."""

from __future__ import annotations

import json
import subprocess
from dataclasses import asdict
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest

from agent_dispatch import bridge, ordinary_bridge
from agent_dispatch.procutil import no_window_kwargs
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_records import TaskError
from tests._hosting_owner import admission_owner as admission_owner

pytestmark = pytest.mark.contract("agent_dispatch.ordinary_bridge")


@pytest.fixture
def startup(tmp_path: Any, monkeypatch: Any, admission_owner: Any) -> Any:
    queue: Any = TaskQueue(tmp_path / "tasks.db")
    task = queue.create(title="Assigned work", repo="example")
    reservation, _ = queue.reserve_spawn(task.id, reserved_by="supervisor", driver="ordinary-bridge")
    snapshot = {**asdict(task), "spawn_reservation_key": reservation.key}
    calls: list[Any] = []

    class Client:
        def get(self, task_id: Any) -> Any:
            return asdict(queue.get(task_id))

        def get_reservation(self, key: Any) -> Any:
            return asdict(queue.get_reservation(key))

        def record_spawn_allocation(self, key: Any, project: Any) -> Any:
            return asdict(queue.record_spawn_allocation(key, project))

        def record_created_agent(self, key: Any, **facts: Any) -> Any:
            calls.append(("store", facts))
            return asdict(ordinary_bridge.record_created_agent(queue, key, **facts))

    def run(argv: Any, **kwargs: Any) -> Any:
        assert argv[1] == "--json"
        command = argv[2]
        calls.append(("receipt" if "--receipt-only" in argv else command, argv, kwargs))
        if command == "create":
            assert kwargs.get("input") is None
            assert "--prompt-file" not in argv
            assert "--charter" in argv and snapshot.get("_expected_charter", "reviewer") in argv
            assert argv[3] == "example@local"
            assert argv[argv.index("--creation-key") + 1] == queue.get_reservation(snapshot["spawn_reservation_key"]).creation_key
            replayed = sum(call[0] == "create" for call in calls) > 1
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "session_id": "bridge-a", "ready": True,
                "status": "awaiting_first_prompt",
                "creation": {
                    "status": "complete",
                    "replayed": replayed,
                    "worktree": {
                        "id": "worktree-a",
                        "creation_nonce": "original-allocation",
                        "execution_machine": "host-a",
                    },
                },
                "connection": {
                    "worktree_id": "worktree-a", "repo": "example",
                    "native_session_id": "native-a",
                    "target_dir": "synthetic-worktree-a",
                },
            }), "")
        if command == "send":
            invocation = json.loads(kwargs["input"])
            assert "--native-invocation-file" in argv
            assert invocation["version"] == 1
            assert invocation["binding"]["task_id"] == task.id
            assert invocation["binding"]["admission_generation"] == 0
            if "--receipt-only" in argv:
                return subprocess.CompletedProcess(argv, 69, json.dumps({
                    "outcome": "refused_unavailable", "reason": "native_receipt_missing",
                }), "")
            assert argv[argv.index("--expected-native-session-id") + 1] == "native-a"
            saved = queue.latest_reservation(task.id)
            assert saved.state == "reserving"
            assert saved.session_handle == "local-body:bridge-a"
            assert saved.worktree == "worktree-a"
            assert saved.agent_info["status"] == "awaiting_first_prompt"
            scope = snapshot.get("prompt")
            if snapshot.get("_canonical_seed"):
                assert f"Task {task.id}" in invocation["prompt"]
                assert "--repo example" in invocation["prompt"]
            else:
                expected = f"{scope}\n\nassigned task\n\n" if scope else "assigned task\n\n"
                assert invocation["prompt"].startswith(expected)
            assert "--owner-session-id native-a" in invocation["prompt"]
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "session_id": "bridge-a", "outcome": "delivered",
                "turn_index": 0, "native_session_id": "native-a", "version": 1,
                "invocation_key": invocation["invocation_key"],
                "queued": False, "admission": "accepted",
            }), "")
        if command == "status":
            if "--full" in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps({
                    "session_id": "bridge-a", "acp_session_id": "native-a",
                    "durable_session_id": "native-a", "worktree_id": "worktree-a",
                    "project": "example", "target_dir": "synthetic-worktree-a",
                    "status": "idle", "read_only": False, "at_rest": True, "liveness": None,
                }), "")
            return subprocess.CompletedProcess(argv, 0, '{"status":"stopped"}', "")
        assert command == "resume" and "--strict" in argv
        return subprocess.CompletedProcess(argv, 0, '{"session_id":"bridge-a"}', "")

    monkeypatch.setattr(ordinary_bridge, "agent_bridge_launch_prefix", lambda: ["bridge"])
    monkeypatch.setattr(ordinary_bridge, "subprocess", SimpleNamespace(
        run=run, TimeoutExpired=subprocess.TimeoutExpired,
    ))
    monkeypatch.setattr(bridge, "registered_agent_project", lambda *args, **kw: None)
    return queue, snapshot, Client(), calls


def test_create_store_send_order_and_readable_identity(startup: Any) -> None:
    queue, task, client, calls = startup
    result = ordinary_bridge.start(task, client=client, agent="local", project="example",
                                   charter="reviewer", prompt="assigned task")
    assert result["session"] == "local-body:bridge-a"
    assert result["native_session_id"] == "native-a"
    assert [call[0] for call in calls] == ["create", "store", "store", "send"]
    stored = asdict(queue.get_reservation(task["spawn_reservation_key"]))
    assert stored["agent_info"]["session_id"] == "bridge-a"
    assert stored["driver"] == "ordinary-bridge"
    assert queue.get(task["id"]).status == "queued"


def test_lost_baseline_create_reply_cannot_gain_origin_on_retry(startup: Any, monkeypatch: Any) -> None:
    queue, task, client, calls = startup
    original = ordinary_bridge.subprocess.run

    def lose_reply(argv: Any, **kwargs: Any) -> Any:
        result = original(argv, **kwargs)
        if argv[2] == "create":
            assert queue.get_reservation(task["spawn_reservation_key"]).session_origin_transport == "baseline"
            raise subprocess.TimeoutExpired(argv, 180)
        return result

    monkeypatch.setattr(ordinary_bridge.subprocess, "run", lose_reply)
    with pytest.raises(ordinary_bridge.CreatedAgentUnrecorded):
        ordinary_bridge.start(
            task, client=client, agent="local", project="example",
            charter="reviewer", prompt="assigned task",
        )
    assert [call[0] for call in calls] == ["create"]
    first = queue.get_reservation(task["spawn_reservation_key"])
    queue.defer_spawn(first.key, detail="keyed create reply lost")
    restarted = TaskQueue(queue.db_path)
    retry, _ = restarted.reserve_spawn(task["id"], driver="ordinary-bridge")
    assert retry.creation_key == first.creation_key
    assert retry.session_origin_transport == "baseline"
    with pytest.raises(TaskError, match="cannot change"):
        restarted.reserve_spawn(task["id"], session_origin_transport="origin-v1")
    assert len(calls) == 1


@pytest.mark.parametrize("mode", ["off", "on", "invalid", "sink-error"])
def test_launch_debug_preserves_real_boundary_contract(startup: Any, monkeypatch: Any, tmp_path: Any, mode: Any) -> None:
    queue, task, client, calls = startup
    root = tmp_path / "debug-install"
    root.mkdir()
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(root))
    monkeypatch.delenv("AGENT_DISPATCH_BRIDGE_CLI_TRACE", raising=False)
    config = root / "launch-debug.json"
    config.write_text("{" if mode == "invalid" else json.dumps({"bridge_cli_trace": mode != "off"}))
    if mode == "sink-error":
        (root / "logs").write_text("not a directory")
    result = ordinary_bridge.start(
        task, client=client, agent="local", project="example",
        charter="reviewer", prompt="assigned task",
    )
    assert result["session"] == "local-body:bridge-a"
    assert result["session_info"]["outcome"] == "delivered"
    assert [call[0] for call in calls] == ["create", "store", "store", "send"]
    for call in (calls[0], calls[-1]):
        assert call[2] == {
            "input": None if call[0] == "create" else calls[-1][2]["input"],
            "capture_output": True, "text": True, "encoding": "utf-8",
            "check": False, "timeout": 360.0 if call[0] == "create" else 180,
            **no_window_kwargs(),
        }
    assert queue.get(task["id"]).status == "queued"
    traces = list((root / "logs" / "bridge-cli").glob("*.jsonl")) if mode != "sink-error" else []
    assert len(traces) == (2 if mode == "on" else 0)
    if traces:
        rows = [json.loads(line) for file in traces for line in file.read_text().splitlines()]
        assert sum(row["event"] == "finished" for row in rows) == 2
        assert "assigned task" not in json.dumps(rows)


def test_launch_debug_timeout_keeps_original_exception_and_no_replay(startup: Any, monkeypatch: Any, tmp_path: Any) -> None:
    queue, task, client, calls = startup
    root = tmp_path / "trace-install"
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(root))
    monkeypatch.setenv("AGENT_DISPATCH_BRIDGE_CLI_TRACE", "1")
    original = ordinary_bridge.subprocess.run
    interruption = subprocess.TimeoutExpired(["bridge"], 180, output=b"opaque", stderr=b"timed out")

    def interrupted(argv: Any, **kwargs: Any) -> Any:
        if argv[2] == "send":
            calls.append(("interrupted-send", argv, kwargs))
            raise interruption
        return original(argv, **kwargs)

    monkeypatch.setattr(ordinary_bridge.subprocess, "run", interrupted)
    with pytest.raises(bridge.BridgeCarriedSessionBusy) as caught:
        ordinary_bridge.start(
            task, client=client, agent="local", project="example",
            charter="reviewer", prompt="assigned task",
        )
    assert caught.value.__cause__ is interruption
    assert [call[0] for call in calls] == ["create", "store", "store", "interrupted-send"]
    assert queue.get(task["id"]).status == "queued"
    assert queue.get_reservation(task["spawn_reservation_key"]).session_handle == "local-body:bridge-a"
    rows = [json.loads(line) for file in (root / "logs" / "bridge-cli").glob("*.jsonl")
            for line in file.read_text().splitlines()]
    assert any(row.get("outcome") == "unknown_timeout" and row["returncode"] is None for row in rows)


def test_assigned_scope_precedes_generic_worker_seed(startup: Any) -> None:
    _, task, client, calls = startup
    task["prompt"] = "Read the trusted named identity and rubric before claiming."
    ordinary_bridge.start(task, client=client, agent="local", project="example",
                          charter="reviewer", prompt="assigned task")
    assert calls[-1][0] == "send"
    assert json.loads(calls[-1][2]["input"])["prompt"].startswith(task["prompt"] + "\n\nassigned task")


def test_invalid_assigned_scope_never_creates(startup: Any) -> None:
    _, task, client, calls = startup
    task["prompt"] = {"unexpected": "object"}
    with pytest.raises(bridge.BridgeUnavailable, match="task prompt must be a string"):
        ordinary_bridge.start(task, client=client, agent="local", project="example",
                              charter="reviewer", prompt="assigned task")
    assert not calls


def test_failed_store_never_sends_or_discards_created_identity(startup: Any) -> None:
    _, task, client, calls = startup

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise TaskError("coordinator write refused")

    client.record_created_agent = fail
    with pytest.raises(ordinary_bridge.CreatedAgentUnrecorded, match="bridge-a"):
        ordinary_bridge.start(task, client=client, agent="local", project="example",
                              charter="reviewer", prompt="assigned task")
    assert [call[0] for call in calls] == ["create"]


def test_interrupted_send_retries_retained_handle_without_create(startup: Any, monkeypatch: Any) -> None:
    queue, task, client, calls = startup
    original = ordinary_bridge.subprocess.run

    def interrupted(argv: Any, **kwargs: Any) -> Any:
        if argv[2] == "send":
            raise subprocess.TimeoutExpired(argv, 1)
        return original(argv, **kwargs)

    monkeypatch.setattr(ordinary_bridge.subprocess, "run", interrupted)
    with pytest.raises(bridge.BridgeCarriedSessionBusy):
        ordinary_bridge.start(task, client=client, agent="local", project="example",
                              charter="reviewer", prompt="assigned task")
    assert queue.get_reservation(task["spawn_reservation_key"]).session_handle == "local-body:bridge-a"
    monkeypatch.setattr(ordinary_bridge.subprocess, "run", original)
    ordinary_bridge.start(task, client=client, agent="local", project="example",
                          charter="reviewer", prompt="assigned task")
    assert [call[0] for call in calls] == [
        "create", "store", "store", "receipt", "status",
        "store", "resume", "status", "store", "send",
    ]


@pytest.mark.parametrize("change", [
    {"ready": False}, {"status": "running"}, {"session_id": ""},
    {"connection": {"repo": "other", "worktree_id": "worktree-a"}},
])
def test_unproven_creation_never_sends(startup: Any, monkeypatch: Any, change: Any) -> None:
    _, task, client, calls = startup

    def invalid(argv: Any, **kwargs: Any) -> Any:
        calls.append(("create",))
        return subprocess.CompletedProcess(argv, 0, json.dumps({
            "session_id": "bridge-a", "ready": True, "status": "awaiting_first_prompt",
            "connection": {"repo": "example", "worktree_id": "worktree-a",
                           "native_session_id": "native-a"},
            **change,
        }), "")

    monkeypatch.setattr(ordinary_bridge.subprocess, "run", invalid)
    with pytest.raises(ordinary_bridge.CreatedAgentUnrecorded):
        ordinary_bridge.start(task, client=client, agent="local", project="example",
                              charter="reviewer", prompt="assigned task")
    assert [call[0] for call in calls] == ["create"]


def test_old_acquisition_marker_requires_explicit_migration(startup: Any) -> None:
    queue, task, client, calls = startup
    from agent_dispatch.acquisition_receipts import ensure
    with queue._connect() as conn:
        ensure(conn)
        conn.execute("INSERT INTO acquisition_markers VALUES (?)",
                     (task["spawn_reservation_key"],))
    with pytest.raises(TaskError, match="legacy acquisition"):
        ordinary_bridge.record_created_agent(
            queue, task["spawn_reservation_key"], task_generation=task["generation"],
            agent_info={"session_id": "bridge-a", "status": "awaiting_first_prompt",
                        "ready": True, "connection": {"worktree_id": "worktree-a",
                        "repo": "example", "native_session_id": "native-a",
                        "target_dir": "synthetic-worktree-a"}},
        )
    assert not calls


def test_created_agent_storage_fences_changed_task_and_release(startup: Any) -> None:
    queue, task, client, calls = startup
    queue.set_hold(task["id"], reason="operator", actor="operator")
    with pytest.raises(ordinary_bridge.CreatedAgentUnrecorded):
        ordinary_bridge.start(task, client=client, agent="local", project="example",
                              charter="reviewer", prompt="assigned task")
    assert [call[0] for call in calls] == ["create", "store"]


def test_retry_reservation_carries_agent_without_exclusive_key(startup: Any) -> None:
    queue, task, client, calls = startup
    ordinary_bridge.start(task, client=client, agent="local", project="example",
                          charter="reviewer", prompt="assigned task")
    queue.defer_spawn(task["spawn_reservation_key"], detail="transport interrupted")
    retry, admitted = queue.reserve_spawn(
        task["id"], reserved_by="supervisor", driver="ordinary-bridge")
    assert admitted and retry.agent_info["session_id"] == "bridge-a"
    assert retry.session_handle == "local-body:bridge-a"
    assert retry.worktree == "worktree-a"

@pytest.mark.parametrize("released_origin", [False, True])
def test_lost_create_response_replays_key_after_restart_and_routing_change(
    startup: Any, monkeypatch: Any, released_origin: Any,
) -> None:
    queue, task, client, calls = startup
    original = ordinary_bridge.subprocess.run
    lost = True

    def run(argv: Any, **kwargs: Any) -> Any:
        nonlocal lost
        result = original(argv, **kwargs)
        if argv[2] == "create" and lost:
            lost = False
            raise subprocess.TimeoutExpired(argv, 1)
        return result

    monkeypatch.setattr(ordinary_bridge.subprocess, "run", run)
    with pytest.raises(ordinary_bridge.CreatedAgentUnrecorded):
        ordinary_bridge.start(task, client=client, agent="local", project="example",
                              charter="reviewer", prompt="assigned task")
    first = queue.get_reservation(task["spawn_reservation_key"])
    assert first.allocation_project == "example"
    assert first.agent_info is None
    queue.defer_spawn(first.key, detail="lost create response")
    restarted = TaskQueue(queue.db_path)
    retry, admitted = restarted.reserve_spawn(task["id"], driver="ordinary-bridge")
    assert admitted and retry.creation_key == first.creation_key
    monkeypatch.setattr(bridge, "registered_agent_project", lambda *_a, **_kw: "changed-routing")
    result = ordinary_bridge.start(
        {**task, "spawn_reservation_key": retry.key}, client=client,
        agent="local", project="changed-routing", charter="reviewer", prompt="assigned task",
    )
    assert result["session"] == "local-body:bridge-a"
    creates = [call[1] for call in calls if call[0] == "create"]
    assert len(creates) == 2 and creates[0] == creates[1]
    stored = queue.get_reservation(retry.key)
    assert stored.worktree_path == "synthetic-worktree-a"
    assert stored.worktree_ownership == "created"
    assert stored.creating_host == "host-a"
    assert [call[0] for call in calls].count("send") == 1
    queue.defer_spawn(retry.key, detail="later turn on the replayed allocation")
    third, admitted = restarted.reserve_spawn(task["id"], driver="ordinary-bridge")
    assert admitted and third.allocation_reservation_key == first.key
    assert third.creation_key == first.creation_key
    assert third.worktree == queue.get_reservation(retry.key).worktree == "worktree-a"
    assert queue.get_reservation(first.key).worktree is None
    if released_origin:
        with queue._connect() as conn:
            conn.execute("UPDATE spawn_reservations SET state='failed',release_requested=1 WHERE key=?",
                         (first.key,))
        with pytest.raises(bridge.BridgeCarriedSessionBusy, match="no proven native"):
            ordinary_bridge.start(
                {**task, "spawn_reservation_key": third.key}, client=client,
                agent="local", project="changed-routing", charter="reviewer", prompt="assigned task",
            )
    else:
        ordinary_bridge.start(
            {**task, "spawn_reservation_key": third.key}, client=client,
            agent="local", project="changed-routing", charter="reviewer", prompt="assigned task",
        )
    assert [call[0] for call in calls].count("create") == 2
    assert [call[0] for call in calls].count("send") == (1 if released_origin else 2)


def test_unrecorded_keyed_creation_reconciles_without_liveness_guess(startup: Any) -> None:
    queue, task, _, _ = startup
    import types
    key = task["spawn_reservation_key"]
    queue.record_spawn_allocation(key, "example")
    supervisor = types.SimpleNamespace(
        supervisor_id="supervisor", reserving_timeout=0,
        local_body_verdict_fn=lambda _: pytest.fail("no recorded native handle to probe"),
        client=types.SimpleNamespace(defer_spawn=queue.defer_spawn),
    )
    assert ordinary_bridge.reconcile_created(
        supervisor, asdict(queue.get_reservation(key)), task,
    ) == 1
    retry, admitted = queue.reserve_spawn(task["id"], driver="ordinary-bridge")
    assert admitted and retry.creation_key == queue.get_reservation(key).creation_key


def test_replacement_revision_never_recovers_disposed_ordinary_agent(startup: Any) -> None:
    queue, task, client, _ = startup
    ordinary_bridge.start(task, client=client, agent="local", project="example",
                          charter="reviewer", prompt="assigned task")
    first = queue.get_reservation(task["spawn_reservation_key"])
    queue.fail_spawn(first.key, conclusion_state="complete",
                     conclusion_detail=json.dumps({"action": "removed"}))
    replacement, _ = queue.reserve_spawn(task["id"], driver="ordinary-bridge", allocation_revision=2)
    queue.record_spawn_allocation(replacement.key, "example")
    queue.fail_spawn(replacement.key, detail="lost replacement response")
    retry, _ = queue.reserve_spawn(task["id"], driver="ordinary-bridge")
    assert retry.allocation_revision == 2
    assert retry.creation_key == replacement.creation_key != first.creation_key
    assert retry.agent_info is None and retry.worktree is None and retry.session_handle is None


@pytest.mark.parametrize("driver", [None, "cli", "fleet"])
def test_non_bridge_retry_does_not_inherit_ordinary_agent(
    startup: tuple[Any, ...], driver: str | None,
) -> None:
    queue, task, client, _ = startup
    ordinary_bridge.start(task, client=client, agent="local", project="example",
                          charter="reviewer", prompt="assigned task")
    queue.defer_spawn(task["spawn_reservation_key"], detail="transport interrupted")
    retry, admitted = queue.reserve_spawn(
        task["id"], reserved_by="supervisor", driver=driver)
    assert admitted
    assert retry.driver == driver
    assert retry.agent_info is None
    assert retry.session_handle is None
    assert retry.worktree is None


def test_ordinary_start_checks_native_identity_without_acquisition_receipt(startup: Any) -> None:
    queue, task, client, _ = startup
    ordinary_bridge.start(task, client=client, agent="local", project="example",
                          charter="reviewer", prompt="assigned task")
    from agent_dispatch.acquisition_receipts import start_authority, validate_start
    assert start_authority(queue, task["id"]) is None
    with queue._connect() as conn:
        validate_start(conn, queue.get(task["id"]), "native-a", None)
        with pytest.raises(TaskError, match="ordinary created-agent"):
            validate_start(conn, queue.get(task["id"]), "native-other", None)


@pytest.mark.parametrize("charter", ["reviewer", "task-worker"])
def test_reviewer_and_worker_use_identical_factory_path(startup: Any, monkeypatch: Any, charter: Any) -> None:
    _, task, client, calls = startup
    from agent_dispatch.spawn_factories import make_headless_spawn, make_label_routed_spawn
    task.update(_canonical_seed=True, _expected_charter=charter)
    selected = make_headless_spawn(agent="local", charter=charter)
    routed: Any = make_label_routed_spawn(lambda _: (False, {}), overrides={"review": selected})
    snapshot = {**task, "_spawn_client": client, "labels": ["review"]}
    assert routed.ordinary_bridge_for(snapshot)
    ok, handle = routed(snapshot)
    assert ok and handle["session"] == "local-body:bridge-a"
    assert [call[0] for call in calls] == ["create", "store", "store", "send"]


def test_one_shot_uses_no_dispatch_allocation(startup: Any, monkeypatch: Any) -> None:
    _, task, client, calls = startup
    import argparse
    from agent_dispatch import create_cli, embody
    monkeypatch.setattr(embody, "prepare_reusable_worktree",
                        lambda *a, **kw: pytest.fail("Dispatch must not allocate ACP worktrees"))
    args = argparse.Namespace(spawn_backend="bridge", spawn_agent="local", spawn_charter="reviewer", run_async=True)
    task["_canonical_seed"] = True
    result, _, handle = cast(Any, create_cli._do_spawn(args, {**task, "_spawn_client": client}))
    assert result.returncode == 0 and handle["session"] == "local-body:bridge-a"
    assert [call[0] for call in calls] == ["create", "store", "store", "send"]
    wire = json.loads(next(call[2]["input"] for call in calls if call[0] == "send"))
    assert "--worker " not in wire["prompt"]
    assert "no owner argument" in wire["prompt"]
    assert f"`agent-dispatch start {task['id']}`" in wire["prompt"]


@pytest.mark.parametrize("receipt_exists", [False, True])
def test_actual_start_reads_g0_after_real_g1_claim_without_readiness_write(
    startup: Any, monkeypatch: Any, receipt_exists: Any,
) -> None:
    queue, task, client, calls = startup
    first = ordinary_bridge.start(task, client=client, agent="local", project="example",
                                  charter="reviewer", prompt="assigned task")
    original = json.loads(next(call[2]["input"] for call in calls if call[0] == "send"))
    claimed = queue.claim_one("worker", task_id=task["id"])
    assert claimed.generation == 1
    before = asdict(queue.get_reservation(task["spawn_reservation_key"]))
    calls.clear()

    def forbidden(*_a: Any, **_kw: Any) -> Any:
        pytest.fail("historical receipt read must not perform a readiness/allocation write")

    monkeypatch.setattr(client, "record_created_agent", forbidden)
    monkeypatch.setattr(client, "record_spawn_allocation", forbidden)

    def receipt(argv: Any, **kwargs: Any) -> Any:
        assert "--receipt-only" in argv
        calls.append(("receipt", argv, kwargs))
        invocation = json.loads(kwargs["input"])
        assert invocation == original
        assert invocation["binding"]["admission_generation"] == 0
        body = first["session_info"] if receipt_exists else {
            "outcome": "refused_unavailable", "reason": "native_receipt_missing",
        }
        return subprocess.CompletedProcess(argv, 0 if receipt_exists else 69, json.dumps(body), "")

    monkeypatch.setattr(ordinary_bridge.subprocess, "run", receipt)
    snapshot = {**asdict(claimed), "spawn_reservation_key": task["spawn_reservation_key"]}
    if receipt_exists:
        recovered = ordinary_bridge.start(snapshot, client=client, agent="local", project="example",
                                          charter="reviewer", prompt="assigned task")
        assert recovered["session_info"] == first["session_info"]
    else:
        with pytest.raises(bridge.BridgeCarriedSessionBusy):
            ordinary_bridge.start(snapshot, client=client, agent="local", project="example",
                                  charter="reviewer", prompt="assigned task")
    assert [call[0] for call in calls] == ["receipt"]
    assert asdict(queue.get_reservation(task["spawn_reservation_key"])) == before
    assert queue.get(task["id"]).generation == 1


def test_real_one_shot_then_supervisor_retry_has_identical_frozen_seed(startup: Any, monkeypatch: Any) -> None:
    import argparse
    from agent_dispatch import create_cli
    from agent_dispatch.spawn_factories import make_headless_spawn
    queue, task, client, calls = startup
    task["_canonical_seed"] = True
    args = argparse.Namespace(spawn_backend="bridge", spawn_agent="local",
                              spawn_charter="reviewer", run_async=True)
    result, _, first = cast(Any, create_cli._do_spawn(args, {**task, "_spawn_client": client}))
    assert result.returncode == 0
    first_wire = json.loads(next(call[2]["input"] for call in calls if call[0] == "send"))
    queue.defer_spawn(task["spawn_reservation_key"])
    retry, admitted = queue.reserve_spawn(task["id"], reserved_by="supervisor", driver="ordinary-bridge")
    assert admitted and retry.key != task["spawn_reservation_key"]
    calls.clear()

    def receipt(argv: Any, **kwargs: Any) -> Any:
        assert "--receipt-only" in argv
        calls.append(("receipt", argv, kwargs))
        assert json.loads(kwargs["input"]) == first_wire
        return subprocess.CompletedProcess(argv, 0, json.dumps(first["session_info"]), "")

    monkeypatch.setattr(ordinary_bridge.subprocess, "run", receipt)
    snapshot = {**asdict(queue.get(task["id"])), "spawn_reservation_key": retry.key,
                "_spawn_client": client}
    ok, second = make_headless_spawn(agent="local", charter="reviewer")(snapshot)
    assert ok and second["session_info"] == first["session_info"]
    assert f"dispatch-{task['spawn_reservation_key']}" in first_wire["prompt"]
    assert f"dispatch-{retry.key}" not in first_wire["prompt"]
    assert "--repo example" in first_wire["prompt"]
    assert [call[0] for call in calls] == ["receipt"]


@pytest.mark.parametrize("change", [{"agent": "different"}, {"charter": "different"}])
def test_changed_requested_selection_refuses_before_receipt_or_send(startup: Any, change: Any) -> None:
    _, task, client, calls = startup
    ordinary_bridge.start(task, client=client, agent="local", project="example",
                          charter="reviewer", prompt="assigned task")
    calls.clear()
    with pytest.raises(bridge.BridgeCarriedSessionBusy, match="selection changed"):
        ordinary_bridge.start(task, client=client, project="example", prompt="assigned task",
                              **({"agent": "local", "charter": "reviewer"} | change))
    assert calls == []


def test_authenticated_storage_task_info_and_native_start(startup: Any) -> None:
    queue, task, client, _ = startup
    handle = ordinary_bridge.start(task, client=client, agent="local", project="example",
                                   charter="reviewer", prompt="assigned task")
    from fastapi.testclient import TestClient
    from agent_dispatch.coordinator import create_app
    api = TestClient(create_app(queue, token="synthetic-worker", enable_mcp=False))
    key = task["spawn_reservation_key"]
    facts = queue.get_reservation(key).agent_info
    payload = {"task_generation": task["generation"], "agent_info": facts,
               "startup_invocation": facts["startup_invocation"]}
    assert api.post(f"/spawn-reservations/{key}/created-agent", json=payload).status_code == 401
    scheme = "Bear" + "er "
    headers = {"Authorization": scheme + "synthetic-worker"}
    assert headers["Authorization"].endswith("synthetic-worker")
    assert api.post(f"/spawn-reservations/{key}/created-agent", json=payload, headers=headers).status_code == 200
    shown = api.get(f"/tasks/{task['id']}", headers=headers).json()
    assert shown["spawn_reservation"]["agent_info"]["session_id"] == "bridge-a"
    assert shown["status"] == "queued"
    response = api.post(f"/spawn-reservations/{key}/spawned", headers=headers, json={
        "session_handle": "local-body:bridge-a", "worktree": "worktree-a",
        "session_info": handle["session_info"],
    })
    assert response.status_code == 200
    assert queue.get_reservation(key).agent_info["last_send"]["turn_index"] == 0
    queue.claim_one("dispatch-worker", task_id=task["id"])
    queue.start(task["id"], "dispatch-worker", owner_session_id="native-a")
    assert queue.get(task["id"]).owner_session_id == "native-a"


def test_supervisor_restart_retains_unprompted_agent_and_unrecorded_creation(startup: Any) -> None:
    queue, task, client, _ = startup
    import types
    supervisor = types.SimpleNamespace(
        supervisor_id="supervisor", reserving_timeout=0,
        local_body_verdict_fn=lambda _: "gone", local_body_activity_fn=lambda _: "IDLE",
        client=types.SimpleNamespace(defer_spawn=queue.defer_spawn),
    )
    res = asdict(queue.get_reservation(task["spawn_reservation_key"]))
    assert ordinary_bridge.reconcile_created(supervisor, res, task) == 0
    assert queue.get_reservation(res["key"]).state == "reserving"
    ordinary_bridge.start(task, client=client, agent="local", project="example",
                          charter="reviewer", prompt="assigned task")
    res = asdict(queue.get_reservation(res["key"]))
    assert ordinary_bridge.reconcile_created(supervisor, res, task) == 1
    retry, admitted = queue.reserve_spawn(task["id"], reserved_by="supervisor", driver="ordinary-bridge")
    assert admitted and retry.session_handle == "local-body:bridge-a"
    assert retry.agent_info["connection"]["native_session_id"] == "native-a"


def test_supervisor_preparation_does_not_allocate_and_label_route_keeps_client(startup: Any, monkeypatch: Any) -> None:
    _, task, client, _ = startup
    from agent_dispatch import embody
    from agent_dispatch.supervisor import Supervisor
    from agent_dispatch.spawn_factories import make_headless_spawn, make_label_routed_spawn
    monkeypatch.setattr(embody, "prepare_reusable_worktree",
                        lambda *a, **kw: pytest.fail("Bridge owns first allocation"))
    routed = make_label_routed_spawn(lambda _: (False, {}), overrides={
        "review": make_headless_spawn(agent="local", charter="reviewer"),
    })
    supervisor = Supervisor(client, spawn_fn=routed, repo="example")
    snapshot = supervisor._prepare_spawn_task({**task, "labels": ["review"]}, {
        "key": task["spawn_reservation_key"],
    })
    assert snapshot["_spawn_client"] is client
    assert "spawn_worktree" not in snapshot


@pytest.mark.parametrize("failure", ["exit", "timeout", "malformed"])
def test_create_failure_retains_reservation_without_prompt(startup: Any, monkeypatch: Any, failure: Any) -> None:
    queue, task, client, calls = startup

    def fail(argv: Any, **kwargs: Any) -> Any:
        calls.append(("create",))
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, 1)
        return subprocess.CompletedProcess(argv, 1 if failure == "exit" else 0, "invalid", "creation refused")

    monkeypatch.setattr(ordinary_bridge.subprocess, "run", fail)
    with pytest.raises(ordinary_bridge.CreatedAgentUnrecorded):
        ordinary_bridge.start(task, client=client, agent="local", project="example",
                              charter="reviewer", prompt="assigned task")
    assert [call[0] for call in calls] == ["create"]
    assert queue.get_reservation(task["spawn_reservation_key"]).state == "reserving"


@pytest.mark.parametrize("code", ["creation_conflict", "creation_terminal"])
def test_terminal_create_refusal_holds_task_and_stops_reconcile(startup: Any, monkeypatch: Any, code: Any) -> None:
    queue, task, client, _ = startup
    holds = []

    def set_hold(task_id: Any, **kwargs: Any) -> Any:
        holds.append(kwargs)
        return queue.set_hold(task_id, **kwargs)

    client.set_hold = set_hold
    detail = json.dumps({"detail": {"code": code, "message": "creation key is bound to different embodiment facts"}})
    monkeypatch.setattr(ordinary_bridge.subprocess, "run",
                        lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", f"HTTP 409: {detail}"))
    with pytest.raises(ordinary_bridge.CreatedAgentUnrecorded):
        ordinary_bridge.start(task, client=client, agent="local", project="example",
                              charter="reviewer", prompt="assigned task")
    assert len(holds) == 1 and holds[0]["actor"] == "ordinary-bridge" and code in holds[0]["reason"]
    held = asdict(queue.get(task["id"]))
    assert held["hold_reason"]
    deferred = []
    supervisor = SimpleNamespace(
        supervisor_id="supervisor", reserving_timeout=0,
        local_body_verdict_fn=lambda _: "gone", local_body_activity_fn=lambda _: "IDLE",
        client=SimpleNamespace(defer_spawn=lambda key, **kw: deferred.append(key)),
    )
    res = asdict(queue.get_reservation(task["spawn_reservation_key"]))
    assert ordinary_bridge.reconcile_created(supervisor, res, held) == 0
    assert deferred == []
    # Without the hold the same reservation would be deferred and retried forever.
    assert ordinary_bridge.reconcile_created(supervisor, res, {**held, "hold_reason": None}) == 1


def _refuse_create(monkeypatch: Any, before: Any = None) -> None:
    detail = json.dumps({"detail": {"code": "creation_conflict", "message": "different embodiment facts"}})

    def refuse(argv: Any, **kw: Any) -> Any:
        if before:
            before()
        return subprocess.CompletedProcess(argv, 1, "", f"HTTP 409: {detail}")

    monkeypatch.setattr(ordinary_bridge.subprocess, "run", refuse)


@pytest.mark.parametrize("failure", [
    httpx.ConnectError("fixture coordinator unreachable"),
    json.JSONDecodeError("fixture malformed coordinator reply", "not-json", 0),
])
def test_hold_transport_failure_does_not_mask_terminal_create_refusal(
    startup: Any, monkeypatch: Any, failure: Exception,
) -> None:
    queue, task, client, _ = startup

    def unreachable(*a: Any, **kw: Any) -> Any:
        raise failure

    client.set_hold = unreachable
    _refuse_create(monkeypatch)
    with pytest.raises(ordinary_bridge.CreatedAgentUnrecorded, match="creation_conflict"):
        ordinary_bridge.start(task, client=client, agent="local", project="example",
                              charter="reviewer", prompt="assigned task")
    assert queue.get(task["id"]).hold_reason is None


@pytest.mark.parametrize("change", ["operator", "claimed", "generation", "deferred"])
def test_terminal_create_refusal_hold_is_fenced_atomically(startup: Any, monkeypatch: Any, change: str) -> None:
    queue, task, client, _ = startup
    holds: list[Any] = []

    def set_hold(task_id: Any, **kwargs: Any) -> Any:
        holds.append(kwargs)
        return queue.set_hold(task_id, **kwargs)

    def concurrent() -> None:
        # Runs while bridge create is in flight, after the task snapshot was taken.
        if change == "operator":
            queue.set_hold(task["id"], reason="operator pause", actor="operator")
        elif change == "claimed":
            queue.claim_one("other-owner", task_id=task["id"])
        elif change == "generation":
            with queue._connect() as conn:
                conn.execute("UPDATE tasks SET generation=generation+1 WHERE id=?", (task["id"],))
        else:
            queue.defer_spawn(task["spawn_reservation_key"], detail="settled during create")

    client.set_hold = set_hold
    _refuse_create(monkeypatch, concurrent)
    with pytest.raises(ordinary_bridge.CreatedAgentUnrecorded):
        ordinary_bridge.start(task, client=client, agent="local", project="example",
                              charter="reviewer", prompt="assigned task")
    assert len(holds) == 1 and holds[0]["preserve_existing"] is True
    assert holds[0]["expected_status"] == "queued"
    assert holds[0]["expected_generation"] == task["generation"]
    assert holds[0]["expected_reservation_key"] == task["spawn_reservation_key"]
    current = queue.get(task["id"])
    if change == "operator":
        assert (current.hold_reason, current.hold_actor) == ("operator pause", "operator")
    else:
        assert current.hold_reason is None


def test_fenced_hold_refuses_legacy_coordinator_before_post(startup: Any) -> None:
    from agent_dispatch.client import DispatchClient
    from agent_dispatch.client_errors import DispatchError, DispatchUpgradeRequired
    queue, task, _, _ = startup
    requests: list[tuple[str, str, Any]] = []
    advertised: dict[str, Any] = {"status": "ok"}
    legacy_fields = ("reason", "actor", "expected_status")

    def coordinator(request: httpx.Request) -> httpx.Response:
        body: Any = json.loads(request.content) if request.content else None
        requests.append((request.method, request.url.path, body))
        if request.url.path == "/health":
            return httpx.Response(200, json=advertised)
        # A legacy coordinator applies only the original fields and ignores the fences.
        fields = body if advertised.get("fenced_hold") == 1 else {k: body[k] for k in legacy_fields}
        held = queue.set_hold(task["id"], **fields)
        return httpx.Response(200, json={"id": held.id, "hold_reason": held.hold_reason})

    queue.set_hold(task["id"], reason="operator pause", actor="operator")
    hold_path = f"/tasks/{task['id']}/hold"
    fences = {"expected_generation": task["generation"],
              "expected_reservation_key": task["spawn_reservation_key"], "preserve_existing": True}
    with DispatchClient("http://coordinator", transport=httpx.MockTransport(coordinator)) as client:
        # (a) Legacy coordinator + fenced hold: refused before any POST.
        with pytest.raises(DispatchUpgradeRequired) as refused:
            client.set_hold(task["id"], reason="bridge refusal", actor="ordinary-bridge", preserve_existing=True)
        assert isinstance(refused.value, DispatchError)
        assert [(method, path) for method, path, _ in requests] == [("GET", "/health")]
        assert queue.get(task["id"]).hold_reason == "operator pause"
        # (b) Legacy coordinator + plain hold: no capability probe, original payload.
        requests.clear()
        client.set_hold(task["id"], reason="operator pause 2", actor="operator")
        assert requests == [("POST", hold_path, {
            "reason": "operator pause 2", "actor": "operator", "expected_status": None,
        })]
        # (c) Upgraded coordinator + fenced hold: probes, then posts the fences.
        requests.clear()
        advertised["fenced_hold"] = 1
        client.set_hold(task["id"], reason="bridge refusal", actor="ordinary-bridge", **fences)
        assert [(method, path) for method, path, _ in requests] == [("GET", "/health"), ("POST", hold_path)]
        assert requests[1][2] == {
            "reason": "bridge refusal", "actor": "ordinary-bridge", "expected_status": None, **fences,
        }
    current = queue.get(task["id"])
    assert (current.hold_reason, current.hold_actor) == ("operator pause 2", "operator")


def test_bare_409_create_replay_stays_retryable_without_hold(startup: Any, monkeypatch: Any) -> None:
    queue, task, client, _ = startup
    client.set_hold = lambda *a, **kw: pytest.fail("pending keyed replay must stay retryable")
    stderr = "HTTP 409: bridge did not prove keyed embodiment; retain the original creation key"
    monkeypatch.setattr(ordinary_bridge.subprocess, "run",
                        lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", stderr))
    with pytest.raises(ordinary_bridge.CreatedAgentUnrecorded):
        ordinary_bridge.start(task, client=client, agent="local", project="example",
                              charter="reviewer", prompt="assigned task")
    assert queue.get(task["id"]).hold_reason is None


@pytest.mark.parametrize(("create_timeout", "expected"), [(None, 360.0), (90.0, 90.0)])
def test_bridge_create_uses_create_timeout_and_send_keeps_timeout(startup: Any, create_timeout: Any, expected: Any) -> None:
    _, task, client, calls = startup
    ordinary_bridge.start(task, client=client, agent="local", project="example", charter="reviewer",
                          prompt="assigned task", create_timeout=create_timeout)
    timeouts = {call[0]: call[2]["timeout"] for call in calls if call[0] in {"create", "send"}}
    assert timeouts == {"create": expected, "send": 180}


def test_create_timeout_killswitch_restores_shared_timeout(startup: Any, monkeypatch: Any, tmp_path: Any) -> None:
    _, task, client, calls = startup
    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(tmp_path / "killswitch.json"))
    monkeypatch.setenv("CE_KILLSWITCH", ordinary_bridge.CREATE_TIMEOUT_KILLSWITCH_GUID)
    ordinary_bridge.start(task, client=client, agent="local", project="example", charter="reviewer",
                          prompt="assigned task")
    timeouts = {call[0]: call[2]["timeout"] for call in calls if call[0] in {"create", "send"}}
    assert timeouts == {"create": 180, "send": 180}


@pytest.mark.parametrize("code", ["creation_conflict", "creation_terminal"])
def test_terminal_hold_killswitch_skips_hold(startup: Any, monkeypatch: Any, tmp_path: Any, code: str) -> None:
    queue, task, client, _ = startup
    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(tmp_path / "killswitch.json"))
    monkeypatch.setenv("CE_KILLSWITCH", ordinary_bridge.TERMINAL_HOLD_KILLSWITCH_GUID)
    client.set_hold = lambda *a, **kw: pytest.fail("a tripped terminal hold must not contact the coordinator")
    detail = json.dumps({"detail": {"code": code, "message": "creation key is bound to different embodiment facts"}})
    monkeypatch.setattr(ordinary_bridge.subprocess, "run",
                        lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", f"HTTP 409: {detail}"))
    with pytest.raises(ordinary_bridge.CreatedAgentUnrecorded):
        ordinary_bridge.start(task, client=client, agent="local", project="example",
                              charter="reviewer", prompt="assigned task")
    assert queue.get(task["id"]).hold_reason is None


def test_supervisor_poll_reserves_creates_stores_sends_and_records(startup: Any, monkeypatch: Any) -> None:
    queue, task, _, calls = startup
    from agent_dispatch.supervisor import Supervisor
    from agent_dispatch.spawn_factories import make_headless_spawn
    from tests.test_supervisor import QueueBackedClient
    queue.defer_spawn(task["spawn_reservation_key"], detail="test setup has not created an agent")

    class Client(QueueBackedClient):
        def reserve_spawn(self, task_id: Any, *, reserved_by: Any = None, coordinator_launch: Any = False, driver: Any = None,
                          allow_suspended_reembodiment: Any = False, allocation_revision: Any = None) -> Any:
            res, ok = queue.reserve_spawn(task_id, reserved_by=reserved_by, driver=driver)
            assert res.driver == "ordinary-bridge"
            return {"reserved": ok, "reservation": asdict(res)}

        def get_reservation(self, key: Any) -> Any:
            return asdict(queue.get_reservation(key))

        def record_created_agent(self, key: Any, **facts: Any) -> Any:
            calls.append(("store", facts))
            return asdict(ordinary_bridge.record_created_agent(queue, key, **facts))

        def record_spawn(self, key: Any, *, session_handle: Any = None, worktree: Any = None, session_info: Any = None,
                         startup_complete: Any = None, startup_revision: Any = None, ordinary_redrive: Any = None) -> Any:
            assert session_info["session_id"] == "bridge-a"
            ordinary_bridge.record_session_info(queue, key, session_info)
            calls.append(("record",))
            return asdict(queue.record_spawn(
                key, session_handle=session_handle, worktree=worktree,
                startup_complete=startup_complete,
                startup_revision=startup_revision,
            ))

    original = ordinary_bridge.start
    monkeypatch.setattr(ordinary_bridge, "start", lambda snapshot, **kw:
                        original(snapshot, **{**kw, "prompt": "assigned task"}))
    supervisor = Supervisor(cast(Any, Client(queue)), spawn_fn=make_headless_spawn(agent="local", charter="reviewer"),
                            repo="example", machine="host-a")
    assert supervisor.poll_once() == [task["id"]]
    assert [call[0] for call in calls] == ["create", "store", "store", "send", "record"]
    res = queue.latest_reservation(task["id"])
    assert res.agent_info["last_send"]["outcome"] == "delivered"
    assert res.worktree_ownership == "created" and res.driver == "ordinary-bridge"


def test_retained_idle_agent_sends_without_invalid_strict_resume(startup: Any, monkeypatch: Any) -> None:
    queue, task, client, calls = startup
    ordinary_bridge.start(task, client=client, agent="local", project="example",
                          charter="reviewer", prompt="assigned task")
    calls.clear()
    original = ordinary_bridge.subprocess.run

    def idle(argv: Any, **kwargs: Any) -> Any:
        if argv[2] == "resume":
            pytest.fail("strict resume only accepts stopped sessions")
        if argv[2] == "status":
            calls.append(("status",))
            return subprocess.CompletedProcess(argv, 0, '{"status":"idle"}', "")
        return original(argv, **kwargs)

    monkeypatch.setattr(ordinary_bridge.subprocess, "run", idle)
    ordinary_bridge.start(task, client=client, agent="local", project="example",
                          charter="reviewer", prompt="assigned task")
    assert [call[0] for call in calls] == ["receipt", "status", "store", "store", "send"]
    assert queue.get_reservation(task["spawn_reservation_key"]).session_handle == "local-body:bridge-a"


@pytest.mark.parametrize("change", ["hold", "owner", "generation", "release", "retirement"])
def test_retained_admission_rechecks_changes_during_resume(startup: Any, monkeypatch: Any, change: Any) -> None:
    queue, task, client, calls = startup
    ordinary_bridge.start(task, client=client, agent="local", project="example",
                          charter="reviewer", prompt="assigned task")
    calls.clear()
    original = ordinary_bridge.subprocess.run

    def changed(argv: Any, **kwargs: Any) -> Any:
        result = original(argv, **kwargs)
        if argv[2] == "resume":
            if change == "hold":
                queue.set_hold(task["id"], reason="operator", actor="operator")
            elif change == "owner":
                queue.claim_one("other-owner", task_id=task["id"])
            else:
                with queue._connect() as conn:
                    if change == "generation":
                        conn.execute("UPDATE tasks SET generation=generation+1 WHERE id=?", (task["id"],))
                    else:
                        field = "release_requested" if change == "release" else "conversation_retired"
                        conn.execute(f"UPDATE spawn_reservations SET {field}=1 WHERE key=?",
                                     (task["spawn_reservation_key"],))
        return result

    monkeypatch.setattr(ordinary_bridge.subprocess, "run", changed)
    with pytest.raises(bridge.BridgeCarriedSessionBusy, match="admission fence"):
        ordinary_bridge.start(task, client=client, agent="local", project="example",
                              charter="reviewer", prompt="assigned task")
    assert "send" not in [call[0] for call in calls]


@pytest.mark.parametrize("failure", ["retained", "preparation"])
def test_retained_failure_consumes_same_poll_capacity(startup: Any, monkeypatch: Any, failure: Any) -> None:
    queue, task, _, _ = startup
    from agent_dispatch.spawn_factories import SpawnPreparationRetained
    from agent_dispatch.supervisor import Supervisor
    from tests.test_supervisor import QueueBackedClient
    queue.defer_spawn(task["spawn_reservation_key"], detail="no agent created")
    second = queue.create(title="Second work", repo="example")
    attempts = []

    def spawn(snapshot: Any) -> Any:
        attempts.append(snapshot["id"])
        return False, {"retained": True, "error": "ambiguous creation"}

    supervisor = Supervisor(cast(Any, QueueBackedClient(queue)), spawn_fn=spawn, repo="example",
                            max_concurrent=1)
    if failure == "preparation":
        def prepare(snapshot: Any, reservation: Any) -> Any:
            attempts.append(snapshot["id"])
            raise SpawnPreparationRetained("created identity not recorded")
        monkeypatch.setattr(supervisor, "_prepare_spawn_task", prepare)
    assert supervisor.poll_once() == []
    assert len(attempts) == 1
    assert len(queue.list_reservations(state="reserving")) == 1
    untouched = second.id if attempts[0] == task["id"] else task["id"]
    assert queue.latest_reservation(untouched) is None or queue.latest_reservation(untouched).state == "failed"


@pytest.mark.parametrize("exit_code", [0, 69])
def test_send_diagnostics_preserve_literal_failure(startup: Any, monkeypatch: Any, exit_code: Any) -> None:
    queue, task, client, calls = startup
    original = ordinary_bridge.subprocess.run

    def fail_send(argv: Any, **kwargs: Any) -> Any:
        if argv[2] == "send":
            return subprocess.CompletedProcess(argv, exit_code, "not-json", "fixture native admission refused")
        return original(argv, **kwargs)

    monkeypatch.setattr(ordinary_bridge.subprocess, "run", fail_send)
    with pytest.raises(bridge.BridgeCarriedSessionBusy, match="fixture native admission refused"):
        ordinary_bridge.start(task, client=client, agent="local", project="example",
                              charter="reviewer", prompt="assigned task")
    assert queue.get_reservation(task["spawn_reservation_key"]).agent_info["session_id"] == "bridge-a"


def test_legacy_bound_is_read_only_after_queue_migration(startup: Any, monkeypatch: Any) -> None:
    from contextlib import contextmanager
    queue, task, _, _ = startup
    original = queue._connect

    @contextmanager
    def read_only() -> Any:
        with original() as conn:
            conn.execute("PRAGMA query_only=ON")
            yield conn

    monkeypatch.setattr(queue, "_connect", read_only)
    assert ordinary_bridge.legacy_bound(queue, task["id"], None) is False


@pytest.mark.parametrize("failure", ["bookkeeping", "retained", "deferred", "unavailable"])
def test_one_shot_spawn_failure_exits_nonzero_without_success_emission(
    startup: Any, monkeypatch: Any, capsys: Any, failure: Any,
) -> None:
    import argparse
    from agent_dispatch import __main__ as core, create_cli
    from agent_dispatch.client import DispatchError
    queue, task, client, _ = startup
    args = argparse.Namespace(run_async=True)
    reservation = {"key": task["spawn_reservation_key"]}

    def fail_record(*a: Any, **kw: Any) -> Any:
        raise DispatchError(503, "fixture coordinator refused spawn publication")

    client.record_spawn = fail_record
    client.fail_spawn = queue.fail_spawn
    client.defer_spawn = queue.defer_spawn
    if failure == "unavailable":
        spawned = None
    elif failure in ("retained", "deferred"):
        spawned = (subprocess.CompletedProcess([], 1, "", "fixture spawn unavailable"),
                   "agent-bridge", {failure: True})
    else:
        handle = ordinary_bridge.start(task, client=client, agent="local", project="example",
                                       charter="reviewer", prompt="assigned task")
        spawned = (subprocess.CompletedProcess([], 0, "", ""), "agent-bridge", handle)
    monkeypatch.setattr(core, "_do_spawn", lambda *a, **kw: spawned)
    with pytest.raises(SystemExit) as raised:
        create_cli._spawn_ordinary_worker(args, task, reservation, client, route="")
    assert raised.value.code != 0
    output = capsys.readouterr()
    assert not output.out
    assert "reservation" in output.err
    retained = queue.get_reservation(task["spawn_reservation_key"])
    expected = {"deferred": "deferred", "unavailable": "failed"}.get(failure, "reserving")
    assert retained.state == expected
    if failure == "bookkeeping":
        assert retained.agent_info["session_id"] == "bridge-a"


def test_one_shot_reservation_failure_is_nonzero_and_does_not_spawn(startup: Any, monkeypatch: Any) -> None:
    import argparse
    from contextlib import nullcontext
    from agent_dispatch import __main__ as core, create_cli
    from agent_dispatch.client import DispatchError
    queue, task, client, _ = startup

    def fail_reserve(*a: Any, **kw: Any) -> Any:
        raise DispatchError(503, "fixture reservation unavailable")

    client.reserve_spawn = fail_reserve
    monkeypatch.setattr(core, "_spawn_route", lambda _: "")
    monkeypatch.setattr(core, "_client", lambda _: nullcontext(client))
    monkeypatch.setattr(core, "_do_spawn", lambda *a, **kw: pytest.fail("no admitted reservation"))
    with pytest.raises(SystemExit) as raised:
        create_cli._spawn_worker_for(argparse.Namespace(spawn_backend="bridge"), task)
    assert raised.value.code == 1
    assert queue.get(task["id"]).status == "queued"
