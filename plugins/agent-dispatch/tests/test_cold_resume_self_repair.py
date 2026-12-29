"""Tests for cold-resume rollback and stranded incomplete cold-resume self-repair."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import Any, cast

import pytest

from agent_dispatch import tracking
from agent_dispatch.client import DispatchClient
from agent_dispatch.client_errors import DispatchError
from agent_dispatch.queue_records import SpawnReservation, SpawnState, Status, TaskError
from agent_dispatch.supervisor import Supervisor
from tests._helpers import TEST_REPO
from tests.test_supervisor import OwnerResultQueue, QueueBackedClient


class _ColdResumeTestClient(QueueBackedClient):
    def __init__(self, queue: OwnerResultQueue, *, guarded_rollback: bool = True) -> None:
        super().__init__(queue)
        self._guarded_rollback = guarded_rollback

    def health(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"status": "ok"}
        if self._guarded_rollback:
            payload["cold_rollback_require_suspended"] = True
        return payload

    def record_cold(
        self,
        key: str,
        *,
        release_exclusive: bool = False,
        startup_revision: int | None = None,
        cooling_token: str | None = None,
        require_suspended: bool = False,
    ) -> dict[str, Any]:
        try:
            return asdict(
                self._q.record_cold(
                    key,
                    release_exclusive=release_exclusive,
                    startup_revision=startup_revision,
                    cooling_token=cooling_token,
                    require_suspended=require_suspended,
                )
            )
        except TaskError as exc:
            raise DispatchError(409, str(exc)) from exc


def _suspended_cold_task(
    tmp_path: Path,
) -> tuple[OwnerResultQueue, DispatchClient, Any, SpawnReservation]:
    queue = OwnerResultQueue(tmp_path / "tasks.db")
    client = cast(DispatchClient, _ColdResumeTestClient(queue))
    task = queue.create("PR review", labels=["review"])
    res, _ = queue.reserve_spawn(task.id)
    queue.record_spawn(
        res.key,
        session_handle="local-body:sess-1",
        worktree="wt-1",
        startup_complete=True,
        startup_revision=res.startup_revision,
    )
    queue.claim_one("host/wt-1", task_id=task.id)
    queue.start(task.id, "host/wt-1")
    queue.suspend(task.id, "host/wt-1", reason="awaiting steer")
    queue.record_cold(res.key, startup_revision=res.startup_revision)
    queue.submit_steer(task.id, fields={"decision": "continue"}, sender="operator")
    loaded = queue.get_reservation(res.key)
    assert loaded is not None
    return queue, client, task, loaded


@pytest.mark.parametrize("failure_mode", ["false", "exception"])
def test_failed_cold_resume_rolls_back_to_cold_when_body_gone(
    tmp_path: Path, failure_mode: str
) -> None:
    queue, client, task, res = _suspended_cold_task(tmp_path)
    calls: list[str] = []

    def resume(sid: str, _prompt: str) -> bool:
        calls.append(sid)
        if len(calls) == 1:
            if failure_mode == "exception":
                raise RuntimeError("transient bridge error")
            return False
        return True

    sup = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn replacement"),
        repo=TEST_REPO,
        labels=["review"],
        local_resume_fn=resume,
        local_body_verdict_fn=lambda _sid: tracking.GONE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert sup.release_resumed_cold_tasks(now=1000.0) == 0
    after_fail = queue.get_reservation(res.key)
    assert after_fail is not None
    assert after_fail.state == SpawnState.COLD
    assert after_fail.startup_complete is True
    assert sup._active_reservations() == []

    # After retry backoff expires, the cold reservation resumes cleanly.
    assert sup.release_resumed_cold_tasks(now=1400.0) == 1
    assert calls == ["sess-1", "sess-1"]
    after_ok = queue.get_reservation(res.key)
    assert after_ok is not None
    assert after_ok.state == SpawnState.SPAWNED
    assert after_ok.startup_complete is True
    updated = queue.get(task.id)
    assert updated is not None
    assert updated.status == "started"


def test_failed_cold_resume_fails_closed_when_verdict_unknown(tmp_path: Path) -> None:
    queue, client, _task, res = _suspended_cold_task(tmp_path)
    sup = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn replacement"),
        repo=TEST_REPO,
        labels=["review"],
        local_resume_fn=lambda _sid, _prompt: False,
        local_body_verdict_fn=lambda _sid: tracking.UNKNOWN,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert sup.release_resumed_cold_tasks(now=1000.0) == 0
    retained = queue.get_reservation(res.key)
    assert retained is not None
    assert retained.state == SpawnState.SPAWNED
    assert retained.startup_complete is False


def test_stranded_incomplete_cold_resume_repairs_after_timeout_when_gone(tmp_path: Path) -> None:
    queue, client, task, res = _suspended_cold_task(tmp_path)
    pending = queue.record_spawn(
        res.key,
        session_handle="local-body:sess-1",
        worktree="wt-1",
        startup_complete=False,
        startup_revision=res.startup_revision,
        now=100.0,
    )
    assert pending.state == SpawnState.SPAWNED
    assert pending.startup_complete is False

    resumed: list[str] = []

    def resume_ok(sid: str, _prompt: str) -> bool:
        resumed.append(sid)
        return True

    sup = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must reuse body"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_body_verdict_fn=lambda _sid: tracking.GONE,
        local_body_target_dir_fn=lambda _sid: None,
        local_resume_fn=resume_ok,
    )
    # Before reserving_timeout, do not interfere with a possibly in-flight resume.
    assert sup.release_resumed_cold_tasks(now=500.0) == 0
    assert resumed == []
    before_timeout = queue.get_reservation(res.key)
    assert before_timeout is not None
    assert before_timeout.startup_complete is False

    # Past reserving_timeout, self-repair returns it to COLD and resumes immediately.
    assert sup.release_resumed_cold_tasks(now=800.0) == 1
    assert resumed == ["sess-1"]
    repaired = queue.get_reservation(res.key)
    assert repaired is not None
    assert repaired.state == SpawnState.SPAWNED
    assert repaired.startup_complete is True
    updated = queue.get(task.id)
    assert updated is not None
    assert updated.status == "started"


def test_stranded_incomplete_cold_resume_finalizes_when_live(tmp_path: Path) -> None:
    queue, client, task, res = _suspended_cold_task(tmp_path)
    queue.record_spawn(
        res.key,
        session_handle="local-body:sess-1",
        worktree="wt-1",
        startup_complete=False,
        startup_revision=res.startup_revision,
        now=100.0,
    )
    sup = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_body_verdict_fn=lambda _sid: tracking.LIVE,
        local_body_target_dir_fn=lambda _sid: None,
        local_resume_fn=lambda *_args: pytest.fail("live body must not be re-resumed"),
    )
    assert sup.release_resumed_cold_tasks(now=800.0) == 1
    repaired = queue.get_reservation(res.key)
    assert repaired is not None
    assert repaired.state == SpawnState.SPAWNED
    assert repaired.startup_complete is True
    updated = queue.get(task.id)
    assert updated is not None
    assert updated.status == "started"


def test_stranded_repair_skips_stale_listing_when_current_revision_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue, client, _task, res = _suspended_cold_task(tmp_path)
    stale = queue.record_spawn(
        res.key,
        session_handle="local-body:sess-1",
        worktree="wt-1",
        startup_complete=False,
        startup_revision=res.startup_revision,
        now=100.0,
    )
    probes: list[str] = []

    def probe_gone(sid: str) -> str:
        probes.append(sid)
        return tracking.GONE

    sup = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_body_verdict_fn=probe_gone,
        local_body_target_dir_fn=lambda _sid: None,
        local_resume_fn=lambda *_args: pytest.fail("must not resume"),
    )
    real_get = client.get_reservation

    def newer_reservation(key: str) -> dict[str, Any]:
        rec = dict(real_get(key))
        rec["startup_revision"] = stale.startup_revision + 1
        rec["updated_at"] = 795.0
        return rec

    monkeypatch.setattr(client, "get_reservation", newer_reservation)
    assert sup.release_resumed_cold_tasks(now=800.0) == 0
    assert probes == []


def test_stranded_repair_backs_off_unknown_verdict(tmp_path: Path) -> None:
    queue, client, _task, res = _suspended_cold_task(tmp_path)
    queue.record_spawn(
        res.key,
        session_handle="local-body:sess-1",
        worktree="wt-1",
        startup_complete=False,
        startup_revision=res.startup_revision,
        now=100.0,
    )
    probes: list[str] = []

    def unknown_probe(sid: str) -> str:
        probes.append(sid)
        return tracking.UNKNOWN

    sup = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_body_verdict_fn=unknown_probe,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert sup.release_resumed_cold_tasks(now=800.0) == 0
    assert probes == ["sess-1"]
    assert sup.release_resumed_cold_tasks(now=810.0) == 0
    assert probes == ["sess-1"]


def test_interrupted_resume_finalization_reconciles_started_incomplete_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_dispatch.client_errors import DispatchError

    queue, client, task, res = _suspended_cold_task(tmp_path)
    real_record_spawn = client.record_spawn
    fail_final_publish = [True]

    def flaky_record_spawn(key: str, **kwargs: Any) -> dict[str, Any]:
        if kwargs.get("startup_complete") is True and fail_final_publish[0]:
            fail_final_publish[0] = False
            raise DispatchError(500, "transient coordinator error after resume")
        return real_record_spawn(key, **kwargs)

    monkeypatch.setattr(client, "record_spawn", flaky_record_spawn)
    sup = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_resume_fn=lambda _sid, _prompt: True,
        local_body_verdict_fn=lambda _sid: tracking.LIVE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    # First attempt: resume() transitions task to STARTED, but final record_spawn fails.
    assert sup.release_resumed_cold_tasks(now=100.0) == 0
    mid_task = queue.get(task.id)
    mid_res = queue.get_reservation(res.key)
    assert mid_task is not None and mid_task.status == "started"
    assert mid_task.resume_requested is False
    assert mid_res is not None and mid_res.state == SpawnState.SPAWNED
    assert mid_res.startup_complete is False

    # Backdate updated_at past reserving_timeout to simulate supervisor restart/retry.
    with queue._connect() as conn:
        conn.execute(
            "UPDATE spawn_reservations SET updated_at = ? WHERE key = ?",
            (100.0, res.key),
        )
        conn.commit()
    sup._resume_retry_after.clear()

    # Repair sweep reconciles the STARTED + startup_complete=False intermediate state.
    assert sup.release_resumed_cold_tasks(now=800.0) == 1
    final_res = queue.get_reservation(res.key)
    assert final_res is not None
    assert final_res.state == SpawnState.SPAWNED
    assert final_res.startup_complete is True


def test_failed_cold_resume_rollback_does_not_cool_concurrently_started_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue, client, task, res = _suspended_cold_task(tmp_path)
    real_record_spawn = client.record_spawn

    def concurrent_resume_during_close(key: str, **kwargs: Any) -> dict[str, Any]:
        result = real_record_spawn(key, **kwargs)
        if kwargs.get("startup_complete") is True:
            # Another controller resumed the task to STARTED before cold publication.
            queue.resume(task.id, "host/wt-1", reuse_session=True)
        return result

    monkeypatch.setattr(client, "record_spawn", concurrent_resume_during_close)
    sup = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        local_resume_fn=lambda _sid, _prompt: False,
        local_body_verdict_fn=lambda _sid: tracking.GONE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert sup.release_resumed_cold_tasks(now=1000.0) == 0
    # Must NEVER produce STARTED + COLD and must leave no durable cooling token.
    final_task = queue.get(task.id)
    final_res = queue.get_reservation(res.key)
    assert final_task is not None and final_task.status == "started"
    assert final_res is not None and final_res.state == SpawnState.SPAWNED
    assert final_res.startup_complete is True
    assert final_res.cooling_token is None


def test_stranded_repair_not_hidden_by_25_newer_healthy_reservations(tmp_path: Path) -> None:
    queue, client, stranded_task, stranded_res = _suspended_cold_task(tmp_path)
    queue.record_spawn(
        stranded_res.key,
        session_handle="local-body:sess-stranded",
        worktree="wt-stranded",
        startup_complete=False,
        startup_revision=stranded_res.startup_revision,
        now=100.0,
    )
    # Create 25 newer healthy completed SPAWNED reservations (listed first).
    for i in range(25):
        t = queue.create(f"Healthy task {i}", labels=["review"])
        r, _ = queue.reserve_spawn(t.id)
        queue.record_spawn(
            r.key,
            session_handle=f"local-body:healthy-{i}",
            worktree=f"wt-h-{i}",
            startup_complete=True,
            startup_revision=r.startup_revision,
            now=200.0 + i,
        )
        queue.claim_one(f"host/wt-h-{i}", task_id=t.id)
        queue.start(t.id, f"host/wt-h-{i}")

    resumed: list[str] = []

    def resume_ok(sid: str, _prompt: str) -> bool:
        resumed.append(sid)
        return True

    sup = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must reuse body"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_body_verdict_fn=lambda _sid: tracking.GONE,
        local_body_target_dir_fn=lambda _sid: None,
        local_resume_fn=resume_ok,
    )
    assert sup.release_resumed_cold_tasks(now=800.0) == 1
    assert resumed == ["sess-stranded"]
    updated = queue.get(stranded_task.id)
    assert updated is not None and updated.status == "started"


def test_guarded_cold_rollback_works_through_resolving_client_and_fails_closed_on_prior_coordinator(
    tmp_path: Path,
) -> None:
    from agent_dispatch.client import ResolvingDispatchClient

    # 1. Through ResolvingDispatchClient proxy (which exposes (*args, **kwargs)):
    queue1 = OwnerResultQueue(tmp_path / "tasks1.db")
    inner = _ColdResumeTestClient(queue1, guarded_rollback=True)
    resolving = cast(DispatchClient, ResolvingDispatchClient(lambda: cast(DispatchClient, inner)))
    task1 = queue1.create("PR review", labels=["review"])
    res1, _ = queue1.reserve_spawn(task1.id)
    queue1.record_spawn(
        res1.key,
        session_handle="local-body:sess-proxy",
        worktree="wt-p",
        startup_complete=True,
        startup_revision=res1.startup_revision,
    )
    queue1.claim_one("host/wt-p", task_id=task1.id)
    queue1.start(task1.id, "host/wt-p")
    queue1.suspend(task1.id, "host/wt-p", reason="awaiting steer")
    queue1.record_cold(res1.key, startup_revision=res1.startup_revision)
    queue1.submit_steer(task1.id, fields={"decision": "continue"}, sender="operator")

    sup1 = Supervisor(
        resolving,
        spawn_fn=lambda _: pytest.fail("no spawn"),
        repo=TEST_REPO,
        labels=["review"],
        local_resume_fn=lambda _sid, _prompt: False,
        local_body_verdict_fn=lambda _sid: tracking.GONE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert sup1.release_resumed_cold_tasks(now=1000.0) == 0
    after1 = queue1.get_reservation(res1.key)
    assert after1 is not None and after1.state == SpawnState.COLD
    assert after1.startup_complete is True

    # 2. Against a prior coordinator that does not advertise cold_rollback_require_suspended:
    queue2 = OwnerResultQueue(tmp_path / "tasks2.db")
    old_client = cast(DispatchClient, _ColdResumeTestClient(queue2, guarded_rollback=False))
    task2 = queue2.create("PR review old", labels=["review"])
    res2, _ = queue2.reserve_spawn(task2.id)
    queue2.record_spawn(
        res2.key,
        session_handle="local-body:sess-old",
        worktree="wt-old",
        startup_complete=True,
        startup_revision=res2.startup_revision,
    )
    queue2.claim_one("host/wt-old", task_id=task2.id)
    queue2.start(task2.id, "host/wt-old")
    queue2.suspend(task2.id, "host/wt-old", reason="awaiting steer")
    queue2.record_cold(res2.key, startup_revision=res2.startup_revision)
    queue2.submit_steer(task2.id, fields={"decision": "continue"}, sender="operator")

    sup2 = Supervisor(
        old_client,
        spawn_fn=lambda _: pytest.fail("no spawn"),
        repo=TEST_REPO,
        labels=["review"],
        local_resume_fn=lambda _sid, _prompt: False,
        local_body_verdict_fn=lambda _sid: tracking.GONE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert sup2.release_resumed_cold_tasks(now=1000.0) == 0
    after2 = queue2.get_reservation(res2.key)
    # Retained untouched instead of issuing an unguarded cold write, with backoff preserved.
    assert after2 is not None and after2.state == SpawnState.SPAWNED
    assert after2.startup_complete is False
    assert sup2._resume_retry_after.get(res2.key, 0.0) > 1000.0


def test_cold_resume_skips_tasks_not_matching_supervisor_pool(tmp_path: Path) -> None:
    queue, client, task, res = _suspended_cold_task(tmp_path)
    # A sibling lane on the same repo rejecting "review" must not touch this COLD task.
    other_lane = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("no spawn"),
        repo=TEST_REPO,
        reject_labels=["review"],
        supervisor_id="host:general-worker",
        local_resume_fn=lambda *_args: pytest.fail("non-matching pool must not resume cold task"),
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert other_lane.release_resumed_cold_tasks(now=1000.0) == 0
    still_cold = queue.get_reservation(res.key)
    assert still_cold is not None and still_cold.state == SpawnState.COLD

    # Conversely, a lane that already owns a reservation keeps accounting and
    # cold-resume ownership even after gaining a reject filter for that label.
    owned_task = queue.create("Already owned", labels=["review"])
    owned_res, _ = queue.reserve_spawn(owned_task.id, reserved_by="host:general-worker")
    queue.record_spawn(
        owned_res.key,
        session_handle="local-body:sess-owned",
        worktree="wt-owned",
        startup_complete=True,
        startup_revision=owned_res.startup_revision,
    )
    queue.claim_one("host/wt-owned", task_id=owned_task.id)
    queue.start(owned_task.id, "host/wt-owned")
    queue.suspend(owned_task.id, "host/wt-owned", reason="awaiting steer")
    queue.record_cold(owned_res.key, startup_revision=owned_res.startup_revision)
    queue.submit_steer(owned_task.id, fields={"decision": "continue"}, sender="operator")
    resumed_sids: list[str] = []

    def _record_resume(sid: str, _prompt: str) -> bool:
        resumed_sids.append(sid)
        return True

    owner_lane = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("no spawn"),
        repo=TEST_REPO,
        reject_labels=["review"],
        supervisor_id="host:general-worker",
        local_resume_fn=_record_resume,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert owner_lane._matches_pool(client.get(owned_task.id))
    assert owner_lane.release_resumed_cold_tasks(now=1000.0) == 1
    assert resumed_sids == ["sess-owned"]


def test_bridge_resume_worker_wakes_dormant_session_on_exit_69(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess
    from agent_dispatch import bridge

    send_calls: list[list[str]] = []
    resume_calls: list[tuple[list[str], float | None]] = []

    monkeypatch.setattr(bridge, "_agent_bridge_launch_prefix", lambda: ["agent-bridge"])

    def fake_run_startup(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        send_calls.append(list(cmd))
        if len(send_calls) == 1:
            return subprocess.CompletedProcess(
                cmd, 69, "", "Session sess-1 is dormant; explicitly resume it before sending"
            )
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    def fake_capture(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        resume_calls.append((list(argv), kwargs.get("timeout")))
        return subprocess.CompletedProcess(argv, 0, '{"session_id":"sess-1","status":"idle"}', "")

    monkeypatch.setattr(bridge, "run_startup", fake_run_startup)
    monkeypatch.setattr("agent_dispatch.procutil.run_background_capture", fake_capture)
    assert bridge.resume_worker("sess-1", "continue") is True
    assert len(send_calls) == 2
    assert resume_calls == [
        (["agent-bridge", "--json", "resume", "sess-1", "--require-agent-hosting", "--strict"], 180.0)
    ]

    # Process ceiling strictly caps the wake timeout even when communication > process.
    send_calls.clear()
    resume_calls.clear()
    assert bridge.resume_worker("sess-1", "continue", timeout=30.0, startup_process=5.0) is True
    assert resume_calls == [
        (["agent-bridge", "--json", "resume", "sess-1", "--require-agent-hosting", "--strict"], 5.0)
    ]

    # Non-dormant exit 69 still fails closed without calling resume.
    resume_calls.clear()
    monkeypatch.setattr(
        bridge,
        "run_startup",
        lambda cmd, **_k: subprocess.CompletedProcess(cmd, 69, "", "unsupported_protocol"),
    )
    with pytest.raises(bridge.BridgeUnavailable):
        bridge.resume_worker("sess-1", "continue")
    assert resume_calls == []


def test_spawn_or_resume_worker_does_not_replace_after_busy_post_wake_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess
    from agent_dispatch import bridge

    send_calls: list[list[str]] = []
    monkeypatch.setattr(bridge, "_agent_bridge_launch_prefix", lambda: ["agent-bridge"])

    def fake_run_startup(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        send_calls.append(list(cmd))
        if len(send_calls) == 1:
            return subprocess.CompletedProcess(
                cmd, 69, "", "Session sess-1 is dormant; explicitly resume it before sending"
            )
        return subprocess.CompletedProcess(cmd, 75, "", "session busy")

    def fake_capture(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, '{"session_id":"sess-1","status":"idle"}', "")

    monkeypatch.setattr(bridge, "run_startup", fake_run_startup)
    monkeypatch.setattr("agent_dispatch.procutil.run_background_capture", fake_capture)
    monkeypatch.setattr(
        bridge,
        "spawn_worker",
        lambda *_a, **_k: pytest.fail("must not spawn replacement after waking dormant session"),
    )
    with pytest.raises(bridge.BridgeUnavailable):
        bridge.spawn_or_resume_worker(
            "task-1",
            worker_id="host/wt-1",
            prompt="continue",
            prior_session_id="sess-1",
            liveness_fn=lambda _sid: "gone",
        )
    assert len(send_calls) == 2


def test_bridge_resume_worker_keyed_wakes_stopped_session_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    import subprocess
    from agent_dispatch import bridge

    send_calls: list[list[str]] = []
    resume_calls: list[tuple[list[str], float | None]] = []
    monkeypatch.setattr(bridge, "_agent_bridge_launch_prefix", lambda: ["agent-bridge"])

    def fake_run_startup(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        send_calls.append(list(cmd))
        if len(send_calls) == 1:
            return subprocess.CompletedProcess(
                cmd, 65, json.dumps({"outcome": "refused_conflict", "reason": "session_stopped"}), "",
            )
        return subprocess.CompletedProcess(
            cmd,
            0,
            json.dumps(
                {
                    "accepted": True,
                    "idempotency_key": "k-1",
                    "outcome": "queued",
                    "delivery_state": "queued",
                }
            ),
            "",
        )

    session_state = ["stopped"]

    def fake_capture(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        resume_calls.append((list(argv), kwargs.get("timeout")))
        if "status" in argv:
            return subprocess.CompletedProcess(
                argv,
                0,
                json.dumps(
                    {
                        "session_id": "sess-1",
                        "status": session_state[0],
                        "client_running": session_state[0] == "idle",
                    }
                ),
                "",
            )
        session_state[0] = "idle"
        return subprocess.CompletedProcess(
            argv, 0, '{"session_id":"sess-1","status":"idle","client_running":true}', ""
        )

    monkeypatch.setattr(bridge, "run_startup", fake_run_startup)
    monkeypatch.setattr("agent_dispatch.procutil.run_background_capture", fake_capture)

    assert bridge.resume_worker("sess-1", "continue", idempotency_key="k-1") is True
    assert len(send_calls) == 2
    assert "--bridge" in send_calls[0] and "--all-projects" in send_calls[0]
    assert "--idempotency-key" in send_calls[0] and "k-1" in send_calls[0]
    assert resume_calls == [
        (["agent-bridge", "--json", "resume", "sess-1", "--require-agent-hosting", "--strict"], 180.0),
        (["agent-bridge", "--json", "status", "sess-1"], 30.0),
    ]

    # First-time queued receipt on Bridge's actual serialized IDLE no-client payload
    # (liveness=None, session_host=unsupported, copilot_child=unknown, client_running=False)
    # wakes the recipient via strict resume before returning True.
    resume_calls.clear()
    monkeypatch.setattr(
        bridge,
        "run_startup",
        lambda cmd, **_k: subprocess.CompletedProcess(
            cmd,
            0,
            json.dumps(
                {
                    "accepted": True,
                    "idempotency_key": "k-1",
                    "outcome": "queued",
                    "delivery_state": "queued",
                }
            ),
            "",
        ),
    )

    def fake_capture_no_client_idle(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        resume_calls.append((list(argv), kw.get("timeout")))
        if "status" in argv:
            return subprocess.CompletedProcess(
                argv,
                0,
                json.dumps(
                    {
                        "session_id": "sess-1",
                        "status": "idle",
                        "at_rest": True,
                        "stopping": False,
                        "resume_queued": False,
                        "client_running": False,
                        "liveness": None,
                        "busy_reasons": [],
                        "inspection": {
                            "layers": {
                                "session_host": {"state": "unsupported", "reason": "provider-has-no-read-only-inspection"},
                                "copilot_child": {"state": "unknown"},
                            }
                        },
                    }
                ),
                "",
            )
        return subprocess.CompletedProcess(
            argv, 0, '{"session_id":"sess-1","status":"idle","client_running":true}', ""
        )

    monkeypatch.setattr(
        "agent_dispatch.procutil.run_background_capture",
        fake_capture_no_client_idle,
    )
    assert bridge.resume_worker("sess-1", "continue", idempotency_key="k-1") is True
    assert [argv for argv, _t in resume_calls] == [
        ["agent-bridge", "--json", "status", "sess-1"],
        ["agent-bridge", "--json", "resume", "sess-1", "--require-agent-hosting", "--strict"],
    ]

    # Older Bridge omitting client_running on an IDLE session with unknown child / unsupported host
    # fails closed instead of treating an unproven no-client session as awake.
    resume_calls.clear()
    monkeypatch.setattr(
        "agent_dispatch.procutil.run_background_capture",
        lambda argv, **_k: subprocess.CompletedProcess(
            argv,
            0,
            json.dumps(
                {
                    "session_id": "sess-1",
                    "status": "idle",
                    "liveness": None,
                    "inspection": {
                        "layers": {
                            "session_host": {"state": "unsupported"},
                            "copilot_child": {"state": "unknown"},
                        }
                    },
                }
            ),
            "",
        ),
    )
    with pytest.raises(bridge.BridgeUnavailable):
        bridge.resume_worker("sess-1", "continue", idempotency_key="k-1")

    # Queued duplicate receipt on a stopped session where Bridge's resume CLI exits 0 with
    # resume_queued=True and stopping=True (HTTP 202) is treated as ambiguous and fails closed.
    resume_calls.clear()
    monkeypatch.setattr(
        bridge,
        "run_startup",
        lambda cmd, **_k: subprocess.CompletedProcess(
            cmd,
            0,
            json.dumps(
                {
                    "accepted": True,
                    "idempotency_key": "k-1",
                    "outcome": "duplicate",
                    "delivery_state": "queued",
                }
            ),
            "",
        ),
    )

    def fake_capture_queued_resume(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        resume_calls.append((list(argv), kw.get("timeout")))
        if "status" in argv:
            return subprocess.CompletedProcess(
                argv, 0, '{"session_id":"sess-1","status":"stopped","client_running":false}', ""
            )
        return subprocess.CompletedProcess(
            argv,
            0,
            json.dumps(
                {
                    "session_id": "sess-1",
                    "status": "idle",
                    "stopping": True,
                    "resume_queued": True,
                    "verb": "resumed",
                }
            ),
            "",
        )

    monkeypatch.setattr("agent_dispatch.procutil.run_background_capture", fake_capture_queued_resume)
    with pytest.raises(bridge.BridgeUnavailable):
        bridge.resume_worker("sess-1", "continue", idempotency_key="k-1")
    assert [argv for argv, _t in resume_calls] == [
        ["agent-bridge", "--json", "status", "sess-1"],
        ["agent-bridge", "--json", "resume", "sess-1", "--require-agent-hosting", "--strict"],
    ]

    # Queued duplicate receipt on a stopped session probes status and wakes before returning True.
    resume_calls.clear()
    session_state[0] = "stopped"
    monkeypatch.setattr("agent_dispatch.procutil.run_background_capture", fake_capture)
    assert bridge.resume_worker("sess-1", "continue", idempotency_key="k-1") is True
    assert [argv for argv, _t in resume_calls] == [
        ["agent-bridge", "--json", "status", "sess-1"],
        ["agent-bridge", "--json", "resume", "sess-1", "--require-agent-hosting", "--strict"],
    ]

    # Committed duplicate on a stopped session also probes status and wakes without replaying.
    resume_calls.clear()
    session_state[0] = "stopped"
    monkeypatch.setattr(
        bridge,
        "run_startup",
        lambda cmd, **_k: subprocess.CompletedProcess(
            cmd,
            0,
            json.dumps(
                {
                    "accepted": True,
                    "idempotency_key": "k-1",
                    "outcome": "duplicate",
                    "delivery_state": "handoff_committed",
                }
            ),
            "",
        ),
    )
    assert bridge.resume_worker("sess-1", "continue", idempotency_key="k-1") is True
    assert [argv for argv, _t in resume_calls] == [
        ["agent-bridge", "--json", "status", "sess-1"],
        ["agent-bridge", "--json", "resume", "sess-1", "--require-agent-hosting", "--strict"],
    ]

    # Committed duplicate on an already-idle session succeeds after status probe without waking.
    resume_calls.clear()

    def fake_capture_idle(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        resume_calls.append((list(argv), kw.get("timeout")))
        return subprocess.CompletedProcess(
            argv, 0, '{"session_id":"sess-1","status":"idle","client_running":true}', ""
        )

    monkeypatch.setattr("agent_dispatch.procutil.run_background_capture", fake_capture_idle)
    assert bridge.resume_worker("sess-1", "continue", idempotency_key="k-1") is True
    assert [argv for argv, _t in resume_calls] == [["agent-bridge", "--json", "status", "sess-1"]]

    # Duplicate receipt while recipient is stopping (projected as idle + busy_reasons=["stopping"]) fails closed.
    resume_calls.clear()
    monkeypatch.setattr(
        "agent_dispatch.procutil.run_background_capture",
        lambda argv, **_k: subprocess.CompletedProcess(
            argv,
            0,
            json.dumps({"session_id": "sess-1", "status": "idle", "busy_reasons": ["stopping"]}),
            "",
        ),
    )
    with pytest.raises(bridge.BridgeUnavailable):
        bridge.resume_worker("sess-1", "continue", idempotency_key="k-1")

    # Duplicate receipt on a disconnected legacy IDLE session wakes it via strict resume.
    resume_calls.clear()

    def fake_capture_disconnected_idle(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        resume_calls.append((list(argv), kw.get("timeout")))
        if "status" in argv:
            return subprocess.CompletedProcess(
                argv,
                0,
                json.dumps(
                    {
                        "session_id": "sess-1",
                        "status": "idle",
                        "inspection": {"layers": {"copilot_child": {"state": "exited"}}},
                    }
                ),
                "",
            )
        return subprocess.CompletedProcess(argv, 0, '{"session_id":"sess-1","status":"idle"}', "")

    monkeypatch.setattr(
        "agent_dispatch.procutil.run_background_capture",
        fake_capture_disconnected_idle,
    )
    assert bridge.resume_worker("sess-1", "continue", idempotency_key="k-1") is True
    assert [argv for argv, _t in resume_calls] == [
        ["agent-bridge", "--json", "status", "sess-1"],
        ["agent-bridge", "--json", "resume", "sess-1", "--require-agent-hosting", "--strict"],
    ]

    # Terminal non-delivery states (removed, target_changed) and incompatible bridges fail closed.
    for bad in (
        subprocess.CompletedProcess(["agent-bridge"], 2, "", "unrecognized arguments: --bridge"),
        subprocess.CompletedProcess(["agent-bridge"], 69, '{"reason":"unsupported_durable_acceptance"}', ""),
        subprocess.CompletedProcess(["agent-bridge"], 0, '{"accepted":false}', ""),
        subprocess.CompletedProcess(
            ["agent-bridge"],
            0,
            json.dumps({"accepted": True, "idempotency_key": "k-1", "outcome": "duplicate", "delivery_state": "removed"}),
            "",
        ),
        subprocess.CompletedProcess(
            ["agent-bridge"],
            0,
            json.dumps({"accepted": True, "idempotency_key": "k-1", "outcome": "duplicate", "delivery_state": "target_changed"}),
            "",
        ),
    ):
        monkeypatch.setattr(bridge, "run_startup", lambda _cmd, _b=bad, **_k: _b)
        with pytest.raises(bridge.BridgeUnavailable):
            bridge.resume_worker("sess-1", "continue", idempotency_key="k-1")


def test_cold_resume_keyed_repair_survives_lost_wake_and_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import subprocess
    from agent_dispatch import bridge

    queue, client, task, res = _suspended_cold_task(tmp_path)
    monkeypatch.setattr(bridge, "_agent_bridge_launch_prefix", lambda: ["agent-bridge"])

    step = ["lost_wake"]
    seen_keys: list[str] = []

    def fake_run_startup(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        idem = cmd[cmd.index("--idempotency-key") + 1]
        seen_keys.append(idem)
        if step[0] == "lost_wake":
            return subprocess.CompletedProcess(
                cmd, 65, json.dumps({"outcome": "refused_conflict", "reason": "session_stopped"}), "",
            )
        return subprocess.CompletedProcess(
            cmd,
            0,
            json.dumps(
                {
                    "accepted": True,
                    "idempotency_key": idem,
                    "outcome": "queued",
                    "delivery_state": "queued",
                }
            ),
            "",
        )

    monkeypatch.setattr(bridge, "run_startup", fake_run_startup)
    monkeypatch.setattr(
        "agent_dispatch.procutil.run_background_capture",
        lambda argv, **_k: (
            None
            if step[0] == "lost_wake"
            else subprocess.CompletedProcess(
                argv, 0, '{"session_id":"sess-1","status":"idle","client_running":true}', ""
            )
        ),
    )

    # Uses default keyed _default_local_resume (local_resume_fn=None).
    sup = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_body_verdict_fn=lambda _sid: tracking.LIVE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert sup.release_resumed_cold_tasks(now=100.0) == 0
    mid_task = queue.get(task.id)
    mid_res = queue.get_reservation(res.key)
    assert mid_task is not None and mid_task.status == Status.SUSPENDED
    assert mid_task.resume_requested is True
    assert mid_res is not None and mid_res.startup_complete is False

    # Recreated supervisor retries after reserving_timeout with the exact same key and finalizes.
    step[0] = "deliver_ok"
    restarted = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_body_verdict_fn=lambda _sid: tracking.LIVE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert restarted.release_resumed_cold_tasks(now=mid_res.updated_at + 700.0) == 1
    assert len(set(seen_keys)) == 1
    assert seen_keys[0].startswith("cold-resume:")
    done_task = queue.get(task.id)
    done_res = queue.get_reservation(res.key)
    assert done_task is not None and done_task.status == Status.STARTED
    assert done_task.resume_requested is False
    assert done_res is not None and done_res.startup_complete is True

    # A subsequent suspend/resume cycle on the same reservation derives a distinct key.
    from agent_dispatch.spawn_cold_resume import _cold_resume_idempotency_key
    next_cycle_key = _cold_resume_idempotency_key(
        res.key,
        {"generation": mid_task.generation, "suspended_at": (mid_task.suspended_at or 0.0) + 10.0},
    )
    assert next_cycle_key != seen_keys[0]


def test_cold_resume_keyed_deduplicates_lost_send_failed_resume_overlap_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import subprocess
    from agent_procutil.startup import StartupExpiry, StartupTimeouts
    from agent_dispatch import bridge
    from agent_dispatch.startup_process import StartupOutcomeUnknown

    queue, client, task, res = _suspended_cold_task(tmp_path)
    monkeypatch.setattr(bridge, "_agent_bridge_launch_prefix", lambda: ["agent-bridge"])

    # Simulated server-side managed_message_receipts deduplication table.
    accepted_prompts: dict[str, str] = {}
    lose_first_response = [True]

    def fake_run_startup(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        idem = cmd[cmd.index("--idempotency-key") + 1]
        already = idem in accepted_prompts
        if not already:
            accepted_prompts[idem] = str(kwargs.get("input_text", ""))
        if lose_first_response[0]:
            lose_first_response[0] = False
            raise StartupOutcomeUnknown(
                StartupExpiry(clock="communication", elapsed=30.0, silence=30.0, phase="send"),
                StartupTimeouts(communication=30.0, process=300.0),
            )
        return subprocess.CompletedProcess(
            cmd,
            0,
            json.dumps(
                {
                    "accepted": True,
                    "idempotency_key": idem,
                    "outcome": "duplicate" if already else "queued",
                    "delivery_state": "queued",
                }
            ),
            "",
        )

    woke_on_stopped_dup: list[list[str]] = []

    def fake_capture_dup(argv: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        if "status" in argv:
            st = "stopped" if not woke_on_stopped_dup else "idle"
            return subprocess.CompletedProcess(
                argv,
                0,
                json.dumps({"session_id": "sess-1", "status": st, "client_running": st == "idle"}),
                "",
            )
        woke_on_stopped_dup.append(list(argv))
        return subprocess.CompletedProcess(
            argv, 0, '{"session_id":"sess-1","status":"idle","client_running":true}', ""
        )

    monkeypatch.setattr(bridge, "run_startup", fake_run_startup)
    monkeypatch.setattr("agent_dispatch.procutil.run_background_capture", fake_capture_dup)

    # 1. Initial send commits server-side, loses response (StartupOutcomeUnknown), then body stops (GONE)
    #    and rolls back to COLD.
    sup1 = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_body_verdict_fn=lambda _sid: tracking.GONE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert sup1.release_resumed_cold_tasks(now=100.0) == 0
    rolled = queue.get_reservation(res.key)
    assert rolled is not None and rolled.state == SpawnState.COLD
    assert len(accepted_prompts) == 1

    # 2. Next COLD pass fails coordinator resume() once, leaving LIVE incomplete reservation.
    real_resume = client.resume
    fail_resume_once = [True]

    def flaky_resume(*args: Any, **kwargs: Any) -> dict[str, Any]:
        if fail_resume_once[0]:
            fail_resume_once[0] = False
            raise DispatchError(500, "transient coordinator error")
        return real_resume(*args, **kwargs)

    monkeypatch.setattr(client, "resume", flaky_resume)
    sup2 = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_body_verdict_fn=lambda _sid: tracking.LIVE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert sup2.release_resumed_cold_tasks(now=500.0) == 0
    assert len(accepted_prompts) == 1

    mid_res2 = queue.get_reservation(res.key)
    assert mid_res2 is not None and mid_res2.startup_complete is False
    later = mid_res2.updated_at + 700.0

    # 3. Two overlapping supervisors repair the same LIVE reservation; server deduplicates to 1 prompt.
    sup3 = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_body_verdict_fn=lambda _sid: tracking.LIVE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    sup4 = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_body_verdict_fn=lambda _sid: tracking.LIVE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert sup3.release_resumed_cold_tasks(now=later) == 1
    assert sup4.release_resumed_cold_tasks(now=later) == 0
    assert len(accepted_prompts) == 1
    assert len(woke_on_stopped_dup) == 1
    done_task = queue.get(task.id)
    done_res = queue.get_reservation(res.key)
    assert done_task is not None and done_task.status == Status.STARTED
    assert done_res is not None and done_res.startup_complete is True


def test_cold_resume_keyed_closes_startup_when_released_during_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import subprocess
    from agent_dispatch import bridge

    queue, client, _task, res = _suspended_cold_task(tmp_path)
    monkeypatch.setattr(bridge, "_agent_bridge_launch_prefix", lambda: ["agent-bridge"])

    def release_mid_send(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        idem = cmd[cmd.index("--idempotency-key") + 1]
        queue.request_spawn_release(res.key, detail="concurrent release")
        return subprocess.CompletedProcess(
            cmd,
            0,
            json.dumps(
                {
                    "accepted": True,
                    "idempotency_key": idem,
                    "outcome": "queued",
                    "delivery_state": "queued",
                }
            ),
            "",
        )

    monkeypatch.setattr(bridge, "run_startup", release_mid_send)
    monkeypatch.setattr(
        "agent_dispatch.procutil.run_background_capture",
        lambda argv, **_k: subprocess.CompletedProcess(
            argv, 0, '{"session_id":"sess-1","status":"idle","client_running":true}', ""
        ),
    )
    sup = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        local_body_verdict_fn=lambda _sid: tracking.LIVE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert sup.release_resumed_cold_tasks(now=100.0) == 0
    final_res = queue.get_reservation(res.key)
    assert final_res is not None and final_res.state == SpawnState.RELEASING
    assert final_res.startup_complete is True


def test_cold_resume_missing_marker_live_reservation_defers_without_losing_or_resending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_dispatch import bridge, spawn_cold_resume

    queue, client, task, res = _suspended_cold_task(tmp_path)
    # 1. Pre-upgrade unkeyed publication (or crash before marker write) leaves LIVE reservation
    #    with no delivery marker: upgraded repair must defer rather than resending OR clearing
    #    resume_requested without proven delivery.
    queue.record_spawn(
        res.key,
        session_handle="local-body:sess-1",
        worktree="wt-1",
        startup_complete=False,
        startup_revision=res.startup_revision,
        now=100.0,
    )
    monkeypatch.setattr(
        bridge,
        "run_startup",
        lambda *_a, **_k: pytest.fail("upgraded supervisor must not resend without a delivery marker"),
    )
    upgraded = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_body_verdict_fn=lambda _sid: tracking.LIVE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert upgraded.release_resumed_cold_tasks(now=800.0) == 0
    still_task = queue.get(task.id)
    still_res = queue.get_reservation(res.key)
    assert still_task is not None and still_task.status == Status.SUSPENDED
    assert still_task.resume_requested is True
    assert still_res is not None and still_res.startup_complete is False
    assert upgraded._resume_retry_after.get(res.key, 0.0) > 800.0

    # 2. Marker write failure after record_spawn while body is LIVE also fails closed on restart
    #    repair instead of silently clearing resume_requested with an undelivered prompt.
    fail_dir = tmp_path / "marker-write-fail"
    fail_dir.mkdir()
    queue2, client2, task2, res2 = _suspended_cold_task(fail_dir)
    monkeypatch.setattr(spawn_cold_resume, "_record_cold_resume_key", lambda *_a, **_k: False)
    sup2 = Supervisor(
        client2,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_body_verdict_fn=lambda _sid: tracking.LIVE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert sup2.release_resumed_cold_tasks(now=100.0) == 0
    mid_res2 = queue2.get_reservation(res2.key)
    assert mid_res2 is not None and mid_res2.startup_complete is False
    monkeypatch.undo()
    monkeypatch.setattr(
        bridge,
        "run_startup",
        lambda *_a, **_k: pytest.fail("must not resend when marker write failed"),
    )
    restarted2 = Supervisor(
        client2,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_body_verdict_fn=lambda _sid: tracking.LIVE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert restarted2.release_resumed_cold_tasks(now=mid_res2.updated_at + 700.0) == 0
    after_task2 = queue2.get(task2.id)
    after_res2 = queue2.get_reservation(res2.key)
    assert after_task2 is not None and after_task2.status == Status.SUSPENDED
    assert after_task2.resume_requested is True
    assert after_res2 is not None and after_res2.startup_complete is False


def test_cold_resume_storage_failures_defer_and_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_dispatch import bridge, spawn_cold_resume

    queue, client, task, res = _suspended_cold_task(tmp_path)

    # 1. Unwritable marker directory defers BEFORE publishing an incomplete reservation or calling bridge.
    monkeypatch.setattr(spawn_cold_resume, "_verify_cold_resume_keys_writable", lambda *_a, **_k: False)
    monkeypatch.setattr(
        bridge,
        "run_startup",
        lambda *_a, **_k: pytest.fail("must defer before bridge call when marker dir is unwritable"),
    )
    sup = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_body_verdict_fn=lambda _sid: tracking.LIVE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert sup.release_resumed_cold_tasks(now=100.0) == 0
    still_cold = queue.get_reservation(res.key)
    assert still_cold is not None and still_cold.state == SpawnState.COLD
    assert sup._resume_retry_after.get(res.key, 0.0) > 100.0

    # 2. Corrupt JSON and invalid UTF-8 markers cause LIVE repair to back off without raising.
    pending = queue.record_spawn(
        res.key,
        session_handle="local-body:sess-1",
        worktree="wt-1",
        startup_complete=False,
        startup_revision=res.startup_revision,
        now=100.0,
    )
    marker_path = spawn_cold_resume._cold_resume_key_path(sup, res.key, pending.startup_revision)
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    for bad_bytes in (b"{corrupt-json", b"\xff\xfe\xfd"):
        marker_path.write_bytes(bad_bytes)
        restarted = Supervisor(
            client,
            spawn_fn=lambda _: pytest.fail("must not spawn"),
            repo=TEST_REPO,
            labels=["review"],
            reserving_timeout=600.0,
            local_body_verdict_fn=lambda _sid: tracking.LIVE,
            local_body_target_dir_fn=lambda _sid: None,
        )
        assert restarted.release_resumed_cold_tasks(now=800.0) == 0
        after_task = queue.get(task.id)
        after_res = queue.get_reservation(res.key)
        assert after_task is not None and after_task.status == Status.SUSPENDED
        assert after_task.resume_requested is True
        assert after_res is not None and after_res.startup_complete is False
        assert restarted._resume_retry_after.get(res.key, 0.0) > 800.0

    # 3. Failed record_spawn writes NO marker (so a subsequent pre-upgrade unkeyed publication at
    #    that revision is never mistaken for keyed delivery) AND never deletes a winner's marker.
    monkeypatch.undo()
    race_dir = tmp_path / "race"
    race_dir.mkdir()
    queue2, client2, task2, res2 = _suspended_cold_task(race_dir)
    next_rev = res2.startup_revision + 1
    sup_race = Supervisor(
        client2,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_body_verdict_fn=lambda _sid: tracking.LIVE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    race_marker = spawn_cold_resume._cold_resume_key_path(sup_race, res2.key, next_rev)

    def _conflict(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise DispatchError(409, "startup revision changed")

    monkeypatch.setattr(client2, "record_spawn", _conflict)
    assert sup_race.release_resumed_cold_tasks(now=100.0) == 0
    assert not race_marker.exists()

    # Pre-upgrade supervisor then publishes next_rev unkeyed and fails finalization;
    # upgraded repair sees absent marker and defers (neither resending nor clearing resume_requested).
    monkeypatch.undo()
    queue2.record_spawn(
        res2.key,
        session_handle="local-body:sess-1",
        worktree="wt-1",
        startup_complete=False,
        startup_revision=res2.startup_revision,
        now=100.0,
    )
    monkeypatch.setattr(
        bridge,
        "run_startup",
        lambda *_a, **_k: pytest.fail("must not resend after pre-upgrade unkeyed publication"),
    )
    upgraded_repair = Supervisor(
        client2,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_body_verdict_fn=lambda _sid: tracking.LIVE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert upgraded_repair.release_resumed_cold_tasks(now=800.0) == 0
    still_t2 = queue2.get(task2.id)
    assert still_t2 is not None and still_t2.status == Status.SUSPENDED
    assert still_t2.resume_requested is True


def test_cold_resume_stale_marker_after_failed_final_publish_preserves_new_suspension_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import subprocess
    from agent_dispatch import bridge

    queue, client, task, res = _suspended_cold_task(tmp_path)
    monkeypatch.setattr(bridge, "_agent_bridge_launch_prefix", lambda: ["agent-bridge"])

    seen_keys: list[str] = []

    def fake_run_startup(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        idem = cmd[cmd.index("--idempotency-key") + 1]
        seen_keys.append(idem)
        return subprocess.CompletedProcess(
            cmd,
            0,
            json.dumps(
                {
                    "accepted": True,
                    "idempotency_key": idem,
                    "outcome": "queued" if len(seen_keys) == 1 else "duplicate",
                    "delivery_state": "queued",
                }
            ),
            "",
        )

    monkeypatch.setattr(bridge, "run_startup", fake_run_startup)
    monkeypatch.setattr(
        "agent_dispatch.procutil.run_background_capture",
        lambda argv, **_k: subprocess.CompletedProcess(
            argv, 0, '{"session_id":"sess-1","status":"idle","client_running":true}', ""
        ),
    )

    real_record_spawn = client.record_spawn
    fail_final_once = [True]

    def flaky_record_spawn(key: str, **kwargs: Any) -> dict[str, Any]:
        if kwargs.get("startup_complete") is True and fail_final_once[0]:
            fail_final_once[0] = False
            raise DispatchError(500, "transient error on final startup_complete=True")
        return real_record_spawn(key, **kwargs)

    monkeypatch.setattr(client, "record_spawn", flaky_record_spawn)

    sup = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_body_verdict_fn=lambda _sid: tracking.LIVE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    # Cycle 1: continuation delivered and client.resume() transitions task to STARTED,
    # but final record_spawn(startup_complete=True) fails, leaving cycle-1 marker on disk.
    assert sup.release_resumed_cold_tasks(now=100.0) == 0
    assert len(seen_keys) == 1
    mid_task = queue.get(task.id)
    mid_res = queue.get_reservation(res.key)
    assert mid_task is not None and mid_task.status == Status.STARTED
    assert mid_res is not None and mid_res.startup_complete is False

    # Worker takes cycle-1 steering, suspends again (cycle 2 with newer suspended_at), and receives new steering.
    queue.take_steer(task.id, "host/wt-1", all_pending=True)
    queue.suspend(task.id, "host/wt-1", reason="awaiting second steer")
    queue.submit_steer(task.id, fields={"decision": "second-round"}, sender="operator")
    cycle2_task = queue.get(task.id)
    assert cycle2_task is not None and cycle2_task.status == Status.SUSPENDED
    assert cycle2_task.resume_requested is True

    # Repair sees stale cycle-1 marker != cycle-2 key: must NOT replay cycle-1 key or clear
    # cycle-2 resume_requested; closes only stale startup_complete=True so cycle 2 remains deliverable.
    restarted = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_body_verdict_fn=lambda _sid: tracking.LIVE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert restarted.release_resumed_cold_tasks(now=mid_res.updated_at + 700.0) == 1
    assert len(seen_keys) == 1
    after_task = queue.get(task.id)
    after_res = queue.get_reservation(res.key)
    assert after_task is not None and after_task.status == Status.SUSPENDED
    assert after_task.resume_requested is True
    assert after_res is not None and after_res.startup_complete is True
