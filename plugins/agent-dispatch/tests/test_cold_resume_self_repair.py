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
    def __init__(
        self,
        queue: OwnerResultQueue,
        *,
        guarded_rollback: bool = True,
        continuation_state: bool = True,
    ) -> None:
        super().__init__(queue)
        self._guarded_rollback = guarded_rollback
        self._continuation_state = continuation_state

    def health(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"status": "ok"}
        if self._guarded_rollback:
            payload["cold_rollback_require_suspended"] = True
        if self._continuation_state:
            payload["cold_continuation_state"] = True
        return payload

    def record_spawn(
        self,
        key: str,
        *,
        session_handle: str | None = None,
        worktree: str | None = None,
        startup_complete: bool | None = None,
        startup_revision: int | None = None,
        cold_continuation_state: str | None = None,
        ordinary_redrive: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            return asdict(
                self._q.record_spawn(
                    key,
                    session_handle=session_handle,
                    worktree=worktree,
                    startup_complete=startup_complete,
                    startup_revision=startup_revision,
                    cold_continuation_state=cold_continuation_state,
                    ordinary_redrive=ordinary_redrive,
                )
            )
        except TaskError as exc:
            raise DispatchError(409, str(exc)) from exc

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
    with pytest.raises(bridge.BridgeContinuationPending):
        bridge.spawn_or_resume_worker(
            "task-1",
            worker_id="host/wt-1",
            prompt="continue",
            prior_session_id="sess-1",
            liveness_fn=lambda _sid: "gone",
        )
    assert len(send_calls) == 2


def test_cold_resume_preserves_pending_continuation_when_wake_response_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    from agent_dispatch import bridge

    queue, client, task, res = _suspended_cold_task(tmp_path)
    monkeypatch.setattr(bridge, "_agent_bridge_launch_prefix", lambda: ["agent-bridge"])

    # Phase 1: send hits dormant 69, resume times out (returns None) while the
    # daemon actually wakes the session, and the immediate retry send fails (75).
    step = ["lost_wake"]
    delivered: list[str] = []

    def fake_run_startup(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if step[0] == "lost_wake":
            if not delivered:
                delivered.append("initial_69")
                return subprocess.CompletedProcess(
                    cmd, 69, "", "Session sess-1 is dormant; explicitly resume it before sending"
                )
            return subprocess.CompletedProcess(cmd, 75, "", "busy starting")
        if step[0] == "still_busy":
            return subprocess.CompletedProcess(cmd, 75, "", "still busy")
        delivered.append(str(kwargs.get("input_text", "")))
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(bridge, "run_startup", fake_run_startup)
    monkeypatch.setattr(
        "agent_dispatch.procutil.run_background_capture",
        lambda _argv, **_k: None,  # lost/timed-out wake response
    )

    sup = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_resume_fn=lambda sid, prompt: bridge.resume_worker(sid, prompt),
        local_body_verdict_fn=lambda _sid: tracking.LIVE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert sup.release_resumed_cold_tasks(now=100.0) == 0
    # Body is LIVE, so reservation stays SPAWNED (startup_complete=False),
    # durable cold_continuation_state stays "pending", and task stays SUSPENDED.
    mid_task = queue.get(task.id)
    mid_res = queue.get_reservation(res.key)
    assert mid_task is not None and mid_task.status == Status.SUSPENDED
    assert mid_task.resume_requested is True
    assert mid_res is not None and mid_res.state == SpawnState.SPAWNED
    assert mid_res.startup_complete is False
    assert mid_res.cold_continuation_state == "pending"

    # Backdate updated_at past reserving_timeout and recreate a fresh Supervisor
    # (simulating process restart or repair by another eligible supervisor).
    with queue._connect() as conn:
        conn.execute(
            "UPDATE spawn_reservations SET updated_at = ? WHERE key = ?",
            (100.0, res.key),
        )
        conn.commit()

    restarted_sup = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_resume_fn=lambda sid, prompt: bridge.resume_worker(sid, prompt),
        local_body_verdict_fn=lambda _sid: tracking.LIVE,
        local_body_target_dir_fn=lambda _sid: None,
    )

    # Phase 2: Recreated supervisor sees durable "pending", MUST NOT clear resume_requested while busy.
    step[0] = "still_busy"
    assert restarted_sup.release_resumed_cold_tasks(now=800.0) == 0
    still_waiting = queue.get(task.id)
    still_res = queue.get_reservation(res.key)
    assert still_waiting is not None and still_waiting.status == Status.SUSPENDED
    assert still_waiting.resume_requested is True
    assert still_res is not None and still_res.cold_continuation_state == "pending"

    # Phase 3: Once delivery succeeds, repair delivers the steering prompt, finalizes, and clears state.
    restarted_sup._resume_retry_after.clear()
    step[0] = "deliver_ok"
    assert restarted_sup.release_resumed_cold_tasks(now=1200.0) == 1
    done_task = queue.get(task.id)
    done_res = queue.get_reservation(res.key)
    assert done_task is not None and done_task.status == Status.STARTED
    assert done_task.resume_requested is False
    assert done_res is not None and done_res.startup_complete is True
    assert done_res.cold_continuation_state is None
    assert any(task.id in text for text in delivered[1:])


def test_cold_resume_does_not_replay_after_unknown_prompt_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    from agent_procutil.startup import StartupExpiry, StartupTimeouts
    from agent_dispatch import bridge
    from agent_dispatch.startup_process import StartupOutcomeUnknown

    queue, client, task, res = _suspended_cold_task(tmp_path)
    monkeypatch.setattr(bridge, "_agent_bridge_launch_prefix", lambda: ["agent-bridge"])

    send_attempts: list[list[str]] = []

    def fake_run_startup(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        send_attempts.append(list(cmd))
        if len(send_attempts) == 1:
            return subprocess.CompletedProcess(
                cmd, 69, "", "Session sess-1 is dormant; explicitly resume it before sending"
            )
        raise StartupOutcomeUnknown(
            StartupExpiry(clock="communication", elapsed=30.0, silence=30.0, phase="send"),
            StartupTimeouts(communication=30.0, process=300.0),
        )

    monkeypatch.setattr(bridge, "run_startup", fake_run_startup)
    monkeypatch.setattr(
        "agent_dispatch.procutil.run_background_capture",
        lambda argv, **_k: subprocess.CompletedProcess(
            argv, 0, '{"session_id":"sess-1","status":"idle"}', ""
        ),
    )

    sup = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_resume_fn=lambda sid, prompt: bridge.resume_worker(sid, prompt),
        local_body_verdict_fn=lambda _sid: tracking.LIVE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert sup.release_resumed_cold_tasks(now=100.0) == 0
    assert len(send_attempts) == 2
    mid_res = queue.get_reservation(res.key)
    mid_task = queue.get(task.id)
    assert mid_res is not None and mid_res.state == SpawnState.SPAWNED
    assert mid_res.startup_complete is False
    assert mid_res.cold_continuation_state == "ambiguous"
    assert mid_task is not None and mid_task.status == Status.SUSPENDED
    assert mid_task.resume_requested is True

    with queue._connect() as conn:
        conn.execute(
            "UPDATE spawn_reservations SET updated_at = ? WHERE key = ?",
            (100.0, res.key),
        )
        conn.commit()

    # Recreated supervisor must NEVER replay the unkeyed prompt or silently clear resume_requested.
    restarted = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_resume_fn=lambda *_args: pytest.fail("must not replay after unknown prompt admission"),
        local_body_verdict_fn=lambda _sid: tracking.LIVE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert restarted.release_resumed_cold_tasks(now=800.0) == 0
    after_res = queue.get_reservation(res.key)
    after_task = queue.get(task.id)
    assert after_res is not None and after_res.cold_continuation_state == "ambiguous"
    assert after_res.startup_complete is False
    assert after_task is not None and after_task.status == Status.SUSPENDED
    assert after_task.resume_requested is True


def test_cold_resume_does_not_resend_when_coordinator_resume_fails_after_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue, client, task, res = _suspended_cold_task(tmp_path)
    sent: list[str] = []
    real_resume = client.resume
    fail_once = [True]

    def flaky_resume(*args: Any, **kwargs: Any) -> dict[str, Any]:
        if fail_once[0]:
            fail_once[0] = False
            raise DispatchError(500, "transient coordinator failure during resume")
        return real_resume(*args, **kwargs)

    monkeypatch.setattr(client, "resume", flaky_resume)

    def _deliver(sid: str, _prompt: str) -> bool:
        sent.append(sid)
        return True

    sup = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_resume_fn=_deliver,
        local_body_verdict_fn=lambda _sid: tracking.LIVE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert sup.release_resumed_cold_tasks(now=100.0) == 0
    assert sent == ["sess-1"]
    mid_res = queue.get_reservation(res.key)
    mid_task = queue.get(task.id)
    assert mid_res is not None and mid_res.startup_complete is False
    assert mid_res.cold_continuation_state == "delivered"
    assert mid_task is not None and mid_task.status == Status.SUSPENDED

    with queue._connect() as conn:
        conn.execute(
            "UPDATE spawn_reservations SET updated_at = ? WHERE key = ?",
            (100.0, res.key),
        )
        conn.commit()

    # Recreated supervisor sees durable "delivered", finalizes WITHOUT resending the prompt.
    restarted = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_resume_fn=lambda *_args: pytest.fail("must not resend after confirmed delivery"),
        local_body_verdict_fn=lambda _sid: tracking.LIVE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert restarted.release_resumed_cold_tasks(now=800.0) == 1
    assert sent == ["sess-1"]
    done_res = queue.get_reservation(res.key)
    done_task = queue.get(task.id)
    assert done_res is not None and done_res.startup_complete is True
    assert done_res.cold_continuation_state is None
    assert done_task is not None and done_task.status == Status.STARTED
    assert done_task.resume_requested is False


def test_cold_resume_defers_when_continuation_state_unsupported(tmp_path: Path) -> None:
    queue = OwnerResultQueue(tmp_path / "tasks.db")
    old_client = cast(DispatchClient, _ColdResumeTestClient(queue, continuation_state=False))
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

    sup = Supervisor(
        old_client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        local_resume_fn=lambda *_args: pytest.fail("must defer before wake when unsupported"),
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert sup.release_resumed_cold_tasks(now=100.0) == 0
    still_cold = queue.get_reservation(res.key)
    assert still_cold is not None and still_cold.state == SpawnState.COLD
    assert sup._resume_retry_after.get(res.key, 0.0) > 100.0


def test_cold_resume_initial_exit_75_stays_pending_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    from agent_dispatch import bridge

    queue, client, task, res = _suspended_cold_task(tmp_path)
    monkeypatch.setattr(bridge, "_agent_bridge_launch_prefix", lambda: ["agent-bridge"])

    step = ["busy"]
    delivered: list[str] = []

    def fake_run_startup(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if step[0] == "busy":
            return subprocess.CompletedProcess(cmd, 75, "", "session busy")
        delivered.append(str(kwargs.get("input_text", "")))
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(bridge, "run_startup", fake_run_startup)

    sup = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_resume_fn=lambda sid, prompt: bridge.resume_worker(sid, prompt),
        local_body_verdict_fn=lambda _sid: tracking.LIVE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert sup.release_resumed_cold_tasks(now=100.0) == 0
    mid_res = queue.get_reservation(res.key)
    assert mid_res is not None and mid_res.startup_complete is False
    assert mid_res.cold_continuation_state == "pending"

    with queue._connect() as conn:
        conn.execute(
            "UPDATE spawn_reservations SET updated_at = ? WHERE key = ?",
            (100.0, res.key),
        )
        conn.commit()

    # Recreated supervisor delivers once the busy turn finishes.
    step[0] = "ok"
    restarted = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        repo=TEST_REPO,
        labels=["review"],
        reserving_timeout=600.0,
        local_resume_fn=lambda sid, prompt: bridge.resume_worker(sid, prompt),
        local_body_verdict_fn=lambda _sid: tracking.LIVE,
        local_body_target_dir_fn=lambda _sid: None,
    )
    assert restarted.release_resumed_cold_tasks(now=800.0) == 1
    done_res = queue.get_reservation(res.key)
    done_task = queue.get(task.id)
    assert done_res is not None and done_res.startup_complete is True
    assert done_res.cold_continuation_state is None
    assert done_task is not None and done_task.status == Status.STARTED
    assert any(task.id in text for text in delivered)
