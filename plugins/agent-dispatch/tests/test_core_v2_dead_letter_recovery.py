"""Tests for pre-admission refusal handling and self-healing dead-letter recovery in ``core_v2``."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from agent_dispatch.core_v2 import (
    BridgeAdapterError,
    BridgePreAdmissionError,
    BridgeSessionRef,
    BridgeSessionStatus,
    HttpKeyedBridgeClient,
    SupervisorV2,
    TaskStatusV2,
    TaskStoreV2,
)


class _FakeHttpResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def close(self) -> None:
        return None


class _RecoverableFakeBridge:
    def __init__(self) -> None:
        self.healthy = True
        self.fail_ensure_with: Exception | None = None
        self.sessions: dict[str, str] = {}
        self.ensure_calls = 0

    def check_health(self) -> bool:
        return self.healthy

    def ensure_session(
        self,
        *,
        dedup_key: str,
        target: str | None,
        worktree_id: str | None,
        prompt: str,
        task_id: str,
    ) -> BridgeSessionRef:
        self.ensure_calls += 1
        if self.fail_ensure_with is not None:
            raise self.fail_ensure_with
        sid = f"v2-sess-{self.ensure_calls}"
        self.sessions[sid] = "running"
        return BridgeSessionRef(session_id=sid, worktree_id=worktree_id)

    def get_session_status(self, bridge_session_id: str) -> BridgeSessionStatus | None:
        st = self.sessions.get(bridge_session_id)
        if st is None:
            return None
        return BridgeSessionStatus(session_id=bridge_session_id, state=st)

    def stop_session(self, bridge_session_id: str, *, dedup_key: str) -> None:
        self.sessions[bridge_session_id] = "ended"

    def stop_session_by_dedup_key(self, dedup_key: str, *, stop_dedup_key: str) -> bool:
        return True


@pytest.mark.parametrize(
    ("code", "payload"),
    [
        (422, {"detail": {"code": "local_launch_preparation_failed", "effect": "not_started"}}),
        (409, {"detail": {"code": "creation_preparation_failed", "effect": "not_started"}}),
        (503, {"detail": "agent-bridge is draining"}),
    ],
)
def test_http_bridge_client_classifies_pre_admission_errors(
    code: int, payload: dict[str, Any]
) -> None:
    def opener(req: urllib.request.Request, _timeout: float) -> _FakeHttpResponse:
        if req.full_url.endswith("/health"):
            return _FakeHttpResponse(
                200,
                json.dumps({"protocol_version": 40, "min_protocol_version": 1}).encode(),
            )
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            "Refused",
            {},  # type: ignore[arg-type]
            io.BytesIO(json.dumps(payload).encode()),
        )

    client = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:45865",
        token="tok",
        http_opener=opener,
    )
    with pytest.raises(BridgePreAdmissionError):
        client.ensure_session(
            dedup_key="dispatch:t1:attempt:1",
            target="reviewer",
            worktree_id="wt-1",
            prompt="review",
            task_id="t1",
        )


def test_pre_admission_failures_release_slot_cleanly_and_self_heal(tmp_path: Path) -> None:
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _RecoverableFakeBridge()
    bridge.fail_ensure_with = BridgePreAdmissionError("422 local_launch_preparation_failed")
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        target="reviewer",
        max_attempts=2,
        dead_letter_recovery_cooldown_seconds=300.0,
    )
    t = store.create_task(repo="org/repo", dedup_key="pr:10233", prompt="review", now=100.0).task

    # Attempt 1 backs off with pending_launch_attempted cleared (no wedged slot).
    sup.run_cycle(now=100.0)
    r1 = store.get_task(t.id)
    assert r1 is not None and r1.status is TaskStatusV2.QUEUED and r1.pending_launch_attempted is False

    # Attempt 2 hits max_attempts=2 -> dead_letter with ZERO blocking session cleanups.
    sup.run_cycle(now=120.0)
    r2 = store.get_task(t.id)
    assert r2 is not None and r2.status is TaskStatusV2.DEAD_LETTER
    assert store.list_session_cleanups(repo="org/repo") == []

    # Once Bridge recovers and cooldown elapses, the task self-heals out of dead_letter and starts!
    bridge.fail_ensure_with = None
    rep = sup.run_cycle(now=425.0)
    assert rep.recovered_dead_letters == [t.id]
    assert rep.dispatched == [t.id]
    final = store.get_task(t.id)
    assert final is not None and final.status is TaskStatusV2.STARTED
    store.close()


def test_superseded_dead_letter_reconciles_to_abandoned(tmp_path: Path) -> None:
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _RecoverableFakeBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        target="reviewer",
        labels=("intelligence-dampener-review",),
        max_attempts=2,
    )
    t_old = store.create_task(
        repo="org/repo",
        dedup_key="review-dispatch:org/repo:10184",
        prompt="old",
        labels=("intelligence-dampener-review",),
        now=100.0,
    ).task
    with store._lock:
        store._conn.execute(
            "UPDATE tasks SET status = 'dead_letter', updated_at = 120.0 WHERE id = ?",
            (t_old.id,),
        )
        store._conn.commit()

    # A newer task for the same PR completes -> old dead_letter auto-reconciles to abandoned.
    t_new = store.create_task(
        repo="org/repo",
        dedup_key="review-dispatch:org/repo:10184",
        prompt="new",
        labels=("intelligence-dampener-review",),
        now=200.0,
    ).task
    store.claim_next("sup-1", repo="org/repo", labels=("intelligence-dampener-review",), now=201.0)
    store.complete_task(t_new.id, worker="sup-1", now=210.0)

    rep = sup.run_cycle(now=220.0)
    assert rep.superseded_dead_letters == [t_old.id]
    old_rec = store.get_task(t_old.id)
    assert old_rec is not None and old_rec.status is TaskStatusV2.ABANDONED
    store.close()


def test_dead_letter_self_heals_after_cooldown_when_bridge_healthy(tmp_path: Path) -> None:
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _RecoverableFakeBridge()
    bridge.fail_ensure_with = BridgeAdapterError("500 transient boom")
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        target="reviewer",
        max_attempts=2,
        dead_letter_recovery_cooldown_seconds=300.0,
        max_dead_letter_recoveries=2,
    )
    t = store.create_task(repo="org/repo", dedup_key="pr:50", prompt="review", now=1000.0).task

    # Two non-pre-admission 500s exhaust max_attempts=2 and transition to dead_letter.
    sup.run_cycle(now=1000.0)
    sup.run_cycle(now=1030.0)
    rec = store.get_task(t.id)
    assert rec is not None and rec.status is TaskStatusV2.DEAD_LETTER

    # Before cooldown elapses: stays dead_letter.
    rep_early = sup.run_cycle(now=1200.0)
    assert rep_early.recovered_dead_letters == []
    assert store.get_task(t.id).status is TaskStatusV2.DEAD_LETTER  # type: ignore[union-attr]

    # Past cooldown while Bridge is still unhealthy: defers recovery.
    bridge.healthy = False
    rep_unhealthy = sup.run_cycle(now=1400.0)
    assert rep_unhealthy.recovered_dead_letters == []
    assert store.get_task(t.id).status is TaskStatusV2.DEAD_LETTER  # type: ignore[union-attr]

    # Once Bridge is healthy again past cooldown + health-probe backoff: self-heals and dispatches!
    bridge.healthy = True
    bridge.fail_ensure_with = None
    rep_heal = sup.run_cycle(now=1420.0)
    assert rep_heal.recovered_dead_letters == [t.id]
    assert rep_heal.dispatched == [t.id]
    healed = store.get_task(t.id)
    assert healed is not None
    assert healed.status is TaskStatusV2.STARTED
    assert healed.failure_count == 0
    store.close()


def test_dead_letter_self_heal_preserves_retained_rejection_and_holds(tmp_path: Path) -> None:
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _RecoverableFakeBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        target="reviewer",
        dead_letter_recovery_cooldown_seconds=60.0,
    )
    t_rej = store.create_task(repo="org/repo", dedup_key="pr:rej", prompt="p", now=100.0).task
    t_hold = store.create_task(repo="org/repo", dedup_key="pr:hold", prompt="p", now=100.0).task
    with store._lock:
        store._conn.execute(
            "UPDATE tasks SET status = 'dead_letter', updated_at = 110.0 WHERE id = ?",
            (t_rej.id,),
        )
        store._conn.execute(
            "INSERT INTO task_events (task_id, ts, from_status, to_status, worker, note) "
            "VALUES (?, 110.0, 'submitted', 'dead_letter', 'sup-1', "
            "'review_timeout:rejected_submission_preserved:retained_worktree=wt-keep')",
            (t_rej.id,),
        )
        store._conn.execute(
            "UPDATE tasks SET status = 'dead_letter', hold_reason = 'operator_hold', updated_at = 110.0 "
            "WHERE id = ?",
            (t_hold.id,),
        )
        store._conn.commit()

    rep = sup.run_cycle(now=500.0)
    assert rep.recovered_dead_letters == []
    assert store.get_task(t_rej.id).status is TaskStatusV2.DEAD_LETTER  # type: ignore[union-attr]
    assert store.get_task(t_hold.id).status is TaskStatusV2.DEAD_LETTER  # type: ignore[union-attr]
    store.close()


def test_http_bridge_client_retries_workspace_creation_on_dynamic_port_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ConnectionRefusedError on a stale discovered dynamic port rediscovers active.json and retries once."""
    (tmp_path / "auth.yaml").write_text("token: tok-1\n", encoding="utf-8")
    active_port = [45001]
    seen_urls: list[str] = []

    def fake_discover(_cfg_dir: Path, **_kwargs: Any) -> tuple[str, str]:
        return f"http://127.0.0.1:{active_port[0]}", "tok-1"

    monkeypatch.setattr(
        "agent_dispatch.core_v2.bridge_adapter._discover_bridge_connection", fake_discover
    )

    def opener(req: urllib.request.Request, _timeout: float) -> _FakeHttpResponse:
        seen_urls.append(req.full_url)
        if req.full_url.endswith("/health"):
            return _FakeHttpResponse(
                200, json.dumps({"protocol_version": 40, "min_protocol_version": 1}).encode()
            )
        if ":45001/" in req.full_url:
            active_port[0] = 45002
            raise urllib.error.URLError(ConnectionRefusedError("old port closed"))
        return _FakeHttpResponse(201, json.dumps({"session_id": "v2-after-restart"}).encode())

    client = HttpKeyedBridgeClient(config_dir=tmp_path, http_opener=opener)
    ref = client.ensure_session(
        dedup_key="dispatch:t-dyn:attempt:1",
        target="reviewer",
        worktree_id="wt-dyn",
        prompt="review",
        task_id="t-dyn",
    )
    assert ref.session_id == "v2-after-restart"
    assert any(":45001/api/v1/sessions/workspace-creations" in u for u in seen_urls)
    assert any(":45002/api/v1/sessions/workspace-creations" in u for u in seen_urls)


def test_http_bridge_client_preserves_pre_admission_when_rediscovery_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed endpoint rediscovery after ConnectionRefusedError still raises BridgePreAdmissionError."""
    (tmp_path / "auth.yaml").write_text("token: tok-1\n", encoding="utf-8")
    calls = {"discover": 0}

    def fake_discover(_cfg_dir: Path, **_kwargs: Any) -> tuple[str, str]:
        calls["discover"] += 1
        if calls["discover"] == 1:
            return "http://127.0.0.1:45011", "tok-1"
        raise BridgeAdapterError("agent-bridge has no active local endpoint")

    monkeypatch.setattr(
        "agent_dispatch.core_v2.bridge_adapter._discover_bridge_connection", fake_discover
    )

    def opener(req: urllib.request.Request, _timeout: float) -> _FakeHttpResponse:
        if req.full_url.endswith("/health"):
            return _FakeHttpResponse(
                200, json.dumps({"protocol_version": 40, "min_protocol_version": 1}).encode()
            )
        raise urllib.error.URLError(ConnectionRefusedError("bridge restarting"))

    client = HttpKeyedBridgeClient(config_dir=tmp_path, http_opener=opener)
    with pytest.raises(BridgePreAdmissionError):
        client.ensure_session(
            dedup_key="dispatch:t-fail:attempt:1",
            target="reviewer",
            worktree_id="wt-fail",
            prompt="review",
            task_id="t-fail",
        )


def test_proposed_sibling_blocks_recovery_and_older_completed_allows_recurring_recovery(
    tmp_path: Path,
) -> None:
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _RecoverableFakeBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        target="reviewer",
        dead_letter_recovery_cooldown_seconds=60.0,
    )

    # Case 1: older proposed sibling occupies the unique (repo, dedup_key) index -> must NOT
    # raise IntegrityError when a dead_letter task exists with the same key.
    t_dl_prop = store.create_task(
        repo="org/repo", dedup_key="pr:prop", prompt="dl", now=100.0
    ).task
    with store._lock:
        store._conn.execute(
            "UPDATE tasks SET status = 'dead_letter', updated_at = 110.0 WHERE id = ?",
            (t_dl_prop.id,),
        )
        store._conn.execute(
            "INSERT INTO tasks (id, repo, dedup_key, status, prompt, payload, created_at, updated_at) "
            "VALUES ('t-proposed-sib', 'org/repo', 'pr:prop', 'proposed', 'p', '{}', 50.0, 50.0)"
        )
        store._conn.commit()

    # Case 2: older completed task released the recurring dedup_key -> newer dead_letter MUST recover.
    t_older_done = store.create_task(
        repo="org/repo", dedup_key="recurring:job", prompt="run1", now=10.0
    ).task
    store.claim_next("sup-1", repo="org/repo", now=11.0)
    store.complete_task(t_older_done.id, worker="sup-1", now=20.0)

    t_newer_dl = store.create_task(
        repo="org/repo", dedup_key="recurring:job", prompt="run2", now=100.0
    ).task
    with store._lock:
        store._conn.execute(
            "UPDATE tasks SET status = 'dead_letter', updated_at = 110.0 WHERE id = ?",
            (t_newer_dl.id,),
        )
        store._conn.commit()

    rep = sup.run_cycle(now=250.0)
    assert t_dl_prop.id not in rep.recovered_dead_letters
    assert store.get_task(t_dl_prop.id).status is TaskStatusV2.DEAD_LETTER  # type: ignore[union-attr]
    assert t_newer_dl.id in rep.recovered_dead_letters
    assert t_newer_dl.id in rep.dispatched
    store.close()


def test_recovery_rechecks_cooldown_inside_transaction_after_health_probe(tmp_path: Path) -> None:
    store = TaskStoreV2(tmp_path / "tasks.db")
    t = store.create_task(repo="org/repo", dedup_key="pr:race", prompt="p", now=100.0).task
    with store._lock:
        store._conn.execute(
            "UPDATE tasks SET status = 'dead_letter', updated_at = 110.0 WHERE id = ?",
            (t.id,),
        )
        store._conn.commit()

    class _RacyBridge(_RecoverableFakeBridge):
        def check_health(self) -> bool:
            # Simulate another supervisor recovering and failing again while probe ran.
            with store._lock:
                store._conn.execute(
                    "UPDATE tasks SET updated_at = 490.0 WHERE id = ?",
                    (t.id,),
                )
                store._conn.execute(
                    "INSERT INTO task_events (task_id, ts, from_status, to_status, worker, note) "
                    "VALUES (?, 480.0, 'dead_letter', 'queued', 'other-sup', "
                    "'self_heal_dead_letter:recovery=1')",
                    (t.id,),
                )
                store._conn.commit()
            return True

    sup = SupervisorV2(
        store=store,
        bridge=_RacyBridge(),
        supervisor_id="sup-1",
        repo="org/repo",
        target="reviewer",
        dead_letter_recovery_cooldown_seconds=300.0,
    )
    rep = sup.run_cycle(now=500.0)
    assert rep.recovered_dead_letters == []
    assert store.get_task(t.id).status is TaskStatusV2.DEAD_LETTER  # type: ignore[union-attr]
    store.close()


def test_http_bridge_client_revalidates_successor_capabilities_after_port_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After port rotation, an unsupported successor daemon is refused BEFORE replaying POST."""
    (tmp_path / "auth.yaml").write_text("token: tok-1\n", encoding="utf-8")
    active_port = [45021]
    posts_on_new_port: list[str] = []

    def fake_discover(_cfg_dir: Path, **_kwargs: Any) -> tuple[str, str]:
        return f"http://127.0.0.1:{active_port[0]}", "tok-1"

    monkeypatch.setattr(
        "agent_dispatch.core_v2.bridge_adapter._discover_bridge_connection", fake_discover
    )

    def opener(req: urllib.request.Request, _timeout: float) -> _FakeHttpResponse:
        if req.full_url.endswith("/health"):
            if ":45021/" in req.full_url:
                return _FakeHttpResponse(
                    200,
                    json.dumps({
                        "protocol_version": 40,
                        "min_protocol_version": 1,
                        "capabilities": {"directory_keyed_creation": 1},
                    }).encode(),
                )
            # Rolled-back successor lacks protocol 34!
            return _FakeHttpResponse(
                200,
                json.dumps({"protocol_version": 30, "min_protocol_version": 1}).encode(),
            )
        if ":45021/" in req.full_url:
            active_port[0] = 45022
            raise urllib.error.URLError(ConnectionRefusedError("old port closed"))
        posts_on_new_port.append(req.full_url)
        return _FakeHttpResponse(201, json.dumps({"session_id": "should-never-post"}).encode())

    client = HttpKeyedBridgeClient(config_dir=tmp_path, http_opener=opener)
    with pytest.raises(BridgePreAdmissionError, match="protocol 34"):
        client.ensure_session(
            dedup_key="dispatch:t-rot:attempt:1",
            target="reviewer",
            worktree_id="wt-rot",
            prompt="review",
            task_id="t-rot",
        )
    assert posts_on_new_port == []


def test_ineligible_backlog_prefix_does_not_starve_supersession_or_recovery(
    tmp_path: Path,
) -> None:
    """40 retained/exhausted dead-letters ahead of eligible rows must never starve them."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _RecoverableFakeBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        target="reviewer",
        dead_letter_recovery_cooldown_seconds=60.0,
        max_dead_letter_recoveries=1,
    )

    # Create 40 older ineligible dead-letters (20 retained-rejection with newer siblings +
    # 20 recovery-exhausted) so they exceed both the 32-row supersession and 32-row recovery slices.
    for i in range(40):
        t_in = store.create_task(
            repo="org/repo", dedup_key=f"inelig:{i}", prompt="old", now=10.0 + i
        ).task
        with store._lock:
            store._conn.execute(
                "UPDATE tasks SET status = 'dead_letter', updated_at = ? WHERE id = ?",
                (20.0 + i, t_in.id),
            )
            if i < 20:
                store._conn.execute(
                    "INSERT INTO task_events (task_id, ts, from_status, to_status, worker, note) "
                    "VALUES (?, ?, 'submitted', 'dead_letter', 'sup-1', "
                    "'review_timeout:rejected_submission_preserved:retained_worktree=wt-keep')",
                    (t_in.id, 20.0 + i),
                )
            else:
                store._conn.execute(
                    "INSERT INTO task_events (task_id, ts, from_status, to_status, worker, note) "
                    "VALUES (?, ?, 'dead_letter', 'queued', 'sup-1', 'self_heal_dead_letter:recovery=1')",
                    (t_in.id, 15.0 + i),
                )
            store._conn.commit()
        if i < 20:
            t_sib = store.create_task(
                repo="org/repo", dedup_key=f"inelig:{i}", prompt="sib", now=100.0 + i
            ).task
            store.claim_next("sup-1", repo="org/repo", now=101.0 + i)
            store.complete_task(t_sib.id, worker="sup-1", now=102.0 + i)

    # Add 1 eligible superseded dead-letter and 1 eligible recoverable dead-letter AFTER the 40.
    t_sup_elig = store.create_task(
        repo="org/repo", dedup_key="elig:sup", prompt="old", now=200.0
    ).task
    with store._lock:
        store._conn.execute(
            "UPDATE tasks SET status = 'dead_letter', updated_at = 210.0 WHERE id = ?",
            (t_sup_elig.id,),
        )
        store._conn.commit()
    t_sup_new = store.create_task(
        repo="org/repo", dedup_key="elig:sup", prompt="new", now=220.0
    ).task
    store.claim_next("sup-1", repo="org/repo", now=221.0)
    store.complete_task(t_sup_new.id, worker="sup-1", now=222.0)

    t_rec_elig = store.create_task(
        repo="org/repo", dedup_key="elig:rec", prompt="recover-me", now=230.0
    ).task
    with store._lock:
        store._conn.execute(
            "UPDATE tasks SET status = 'dead_letter', updated_at = 240.0 WHERE id = ?",
            (t_rec_elig.id,),
        )
        store._conn.commit()

    rep = sup.run_cycle(now=500.0)
    assert t_sup_elig.id in rep.superseded_dead_letters
    assert store.get_task(t_sup_elig.id).status is TaskStatusV2.ABANDONED  # type: ignore[union-attr]
    assert t_rec_elig.id in rep.recovered_dead_letters
    assert t_rec_elig.id in rep.dispatched
    store.close()


def test_empty_string_dedup_key_occupant_blocks_recovery_and_events_index_exists(
    tmp_path: Path,
) -> None:
    """Empty-string dedup_key='' participates in the unique index and must block recovery,
    and standalone TaskStoreV2 DBs index task_events(task_id, id) for recovery scans."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _RecoverableFakeBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        target="reviewer",
        dead_letter_recovery_cooldown_seconds=60.0,
    )

    # Verify standalone V2 schema creates idx_task_events_task and SQLite uses it.
    plan_rows = store._conn.execute(
        "EXPLAIN QUERY PLAN "
        "SELECT 1 FROM task_events WHERE task_id = 't-1' AND note LIKE '%retained_worktree=%'"
    ).fetchall()
    plan_text = " ".join(str(r["detail"]) for r in plan_rows)
    assert "idx_task_events_task" in plan_text

    # Older queued sibling + newer dead_letter task both with dedup_key="" must not IntegrityError.
    t_dl = store.create_task(repo="org/repo", dedup_key="", prompt="dl", now=200.0).task
    with store._lock:
        store._conn.execute(
            "UPDATE tasks SET status = 'dead_letter', updated_at = 210.0 WHERE id = ?",
            (t_dl.id,),
        )
        store._conn.execute(
            "INSERT INTO tasks (id, repo, dedup_key, status, prompt, payload, created_at, updated_at) "
            "VALUES ('t-empty-queued', 'org/repo', '', 'queued', 'q', '{}', 50.0, 50.0)"
        )
        store._conn.commit()

    rep = sup.run_cycle(now=500.0)
    assert t_dl.id not in rep.recovered_dead_letters
    assert store.get_task(t_dl.id).status is TaskStatusV2.DEAD_LETTER  # type: ignore[union-attr]
    assert "t-empty-queued" in rep.dispatched
    store.close()


def test_failed_health_probe_backs_off_and_uses_short_timeout_budget(tmp_path: Path) -> None:
    """Repeated unhealthy cycles must back off instead of re-probing Bridge every cycle,
    and HttpKeyedBridgeClient health probes must use a short <= 2s timeout."""
    from agent_dispatch.core_v2.dead_letter_recovery import bridge_is_healthy

    seen_timeouts: list[float] = []

    def slow_opener(_req: urllib.request.Request, timeout: float) -> _FakeHttpResponse:
        seen_timeouts.append(timeout)
        raise TimeoutError("bridge unresponsive")

    http_client = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:45865",
        token="tok",
        timeout_s=30.0,
        http_opener=slow_opener,
    )
    assert bridge_is_healthy(http_client) is False
    assert len(seen_timeouts) == 1
    assert seen_timeouts[0] <= 2.0

    store = TaskStoreV2(tmp_path / "tasks.db")
    probe_calls = {"n": 0}

    class _CountingUnhealthyBridge(_RecoverableFakeBridge):
        def check_health(self) -> bool:
            probe_calls["n"] += 1
            return self.healthy

    bridge = _CountingUnhealthyBridge()
    bridge.healthy = False
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        target="reviewer",
        dead_letter_recovery_cooldown_seconds=60.0,
    )
    t = store.create_task(repo="org/repo", dedup_key="pr:bo", prompt="p", now=100.0).task
    with store._lock:
        store._conn.execute(
            "UPDATE tasks SET status = 'dead_letter', updated_at = 110.0 WHERE id = ?",
            (t.id,),
        )
        store._conn.commit()

    # Cycle at t=200 probes once and fails -> sets 15s backoff (until t=215).
    sup.run_cycle(now=200.0)
    assert probe_calls["n"] == 1
    # Cycles within backoff window do NOT re-probe Bridge!
    sup.run_cycle(now=205.0)
    sup.run_cycle(now=210.0)
    assert probe_calls["n"] == 1
    # Cycle after backoff elapses probes again (and now fails -> 30s backoff until t=246).
    sup.run_cycle(now=216.0)
    assert probe_calls["n"] == 2
    sup.run_cycle(now=230.0)
    assert probe_calls["n"] == 2
    # Once healthy and past backoff, recovers cleanly.
    bridge.healthy = True
    rep = sup.run_cycle(now=250.0)
    assert probe_calls["n"] == 3
    assert rep.recovered_dead_letters == [t.id]
    store.close()


def test_recovery_queries_use_dedup_and_events_indexes_over_large_history(tmp_path: Path) -> None:
    """Sibling and audit-history subqueries use indexes instead of scanning repository history."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    with store._lock:
        for i in range(250):
            store._conn.execute(
                "INSERT INTO tasks (id, repo, dedup_key, status, prompt, payload, created_at, updated_at) "
                "VALUES (?, 'org/repo', ?, 'completed', 'p', '{}', ?, ?)",
                (f"hist-{i}", f"pr:hist:{i}", float(i), float(i)),
            )
            store._conn.execute(
                "INSERT INTO task_events (task_id, ts, from_status, to_status, worker, note) "
                "VALUES (?, ?, 'started', 'completed', 'sup-1', 'done')",
                (f"hist-{i}", float(i)),
            )
        store._conn.commit()

    sib_plan = " ".join(
        str(r["detail"])
        for r in store._conn.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT id FROM tasks WHERE repo = 'org/repo' AND dedup_key = 'pr:hist:10' "
            "AND id != 'x' AND status IN ('completed') AND created_at > 5.0"
        ).fetchall()
    )
    assert "idx_tasks_repo_dedup_created" in sib_plan
    assert "SCAN tasks" not in sib_plan

    ev_plan = " ".join(
        str(r["detail"])
        for r in store._conn.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT COUNT(*) FROM task_events WHERE task_id = 'hist-10' "
            "AND note LIKE 'self_heal_dead_letter:%'"
        ).fetchall()
    )
    assert "idx_task_events_task" in ev_plan
    assert "SCAN task_events" not in ev_plan
    store.close()


def test_newer_abandoned_and_duplicate_dead_letters_supersede_older_dead_letters(
    tmp_path: Path,
) -> None:
    """Newer abandoned siblings retire older dead-letters without resurrection, and
    duplicate dead-letters collapse so only the newest row self-heals."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _RecoverableFakeBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        target="reviewer",
        dead_letter_recovery_cooldown_seconds=60.0,
    )

    # Case 1: older dead_letter behind a newer abandoned task (e.g. merged/closed PR)
    # must reconcile to abandoned and NEVER be resurrected.
    t_old_closed = store.create_task(
        repo="org/repo", dedup_key="pr:closed", prompt="old", now=100.0
    ).task
    with store._lock:
        store._conn.execute(
            "UPDATE tasks SET status = 'dead_letter', updated_at = 110.0 WHERE id = ?",
            (t_old_closed.id,),
        )
        store._conn.commit()
    t_abandoned_newer = store.create_task(
        repo="org/repo", dedup_key="pr:closed", prompt="newer", now=200.0
    ).task
    store.abandon_task(t_abandoned_newer.id, note="pr_merged", now=210.0)

    # Case 2: two dead_letter rows for the same open PR -> older duplicate retires to abandoned
    # and ONLY the newest dead_letter row self-heals and dispatches.
    t_dup_old = store.create_task(
        repo="org/repo", dedup_key="pr:dup", prompt="stale-head", now=100.0
    ).task
    with store._lock:
        store._conn.execute(
            "UPDATE tasks SET status = 'dead_letter', updated_at = 110.0 WHERE id = ?",
            (t_dup_old.id,),
        )
        store._conn.commit()
    t_dup_new = store.create_task(
        repo="org/repo", dedup_key="pr:dup", prompt="latest-head", now=200.0
    ).task
    with store._lock:
        store._conn.execute(
            "UPDATE tasks SET status = 'dead_letter', updated_at = 210.0 WHERE id = ?",
            (t_dup_new.id,),
        )
        store._conn.commit()

    rep = sup.run_cycle(now=500.0)
    assert t_old_closed.id in rep.superseded_dead_letters
    assert store.get_task(t_old_closed.id).status is TaskStatusV2.ABANDONED  # type: ignore[union-attr]
    assert t_old_closed.id not in rep.recovered_dead_letters
    assert t_dup_old.id in rep.superseded_dead_letters
    assert store.get_task(t_dup_old.id).status is TaskStatusV2.ABANDONED  # type: ignore[union-attr]
    assert rep.recovered_dead_letters == [t_dup_new.id]
    assert rep.dispatched == [t_dup_new.id]
    store.close()
