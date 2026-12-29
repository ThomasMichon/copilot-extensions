"""Promotion-gated functional & invariant tests for ``agent-dispatch`` ``core_v2`` state machine.

Exercises the real SQLite-backed ``TaskStoreV2``, ``SupervisorV2``, ``HttpKeyedBridgeClient``,
``dead_letter_recovery``, and ``closeout_recovery`` in-process so every PR and
``dev -> main`` promotion guards against state-machine, quiescence, and recovery regressions.
"""
from __future__ import annotations

import importlib
import io
import json
from pathlib import Path
import sys
from typing import Any
import urllib.error

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _ensure_plugin_paths() -> None:
    candidates: list[Path] = [ROOT / "plugins/agent-dispatch/src"]
    libs_root = ROOT / "libs"
    if libs_root.is_dir():
        candidates.extend(sorted(p for p in libs_root.glob("*/src") if p.is_dir()))
    for candidate in candidates:
        text = str(candidate)
        if text not in sys.path:
            sys.path.insert(0, text)


def _mod(name: str) -> Any:
    _ensure_plugin_paths()
    return importlib.import_module(name)


class _FakeHttpResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def close(self) -> None:
        return None


class _FakeBridge:
    """In-memory KeyedBridgeClient exercising SupervisorV2 transitions without sockets."""

    def __init__(self, *, model: str | None = None, effort: str | None = None) -> None:
        self._seq = 0
        self._model = model
        self._effort = effort
        self.statuses: dict[str, Any] = {}
        self.receipts: dict[tuple[str, str], dict[str, Any]] = {}
        self.ensure_calls: list[dict[str, Any]] = []
        self.park_calls: list[tuple[str, bool]] = []
        self.resume_calls: list[str] = []
        self.resume_kwargs: list[dict[str, Any]] = []
        self.send_calls: list[tuple[str, str]] = []
        self.stop_calls: list[str] = []
        self.next_ensure_error: Exception | None = None
        self.park_raises_busy = False
        self.send_error_once: Exception | None = None
        self.accept_before_send_error_once: bool = False

    def ensure_session(
        self,
        *,
        dedup_key: str,
        target: str | None,
        worktree_id: str | None,
        prompt: str,
        task_id: str,
    ) -> Any:
        self.ensure_calls.append({"dedup_key": dedup_key, "task_id": task_id, "prompt": prompt})
        if self.next_ensure_error is not None:
            err = self.next_ensure_error
            self.next_ensure_error = None
            raise err
        types_mod = _mod("agent_dispatch.core_v2.supervisor_types")
        self._seq += 1
        sid = f"v2-s-{self._seq}"
        self.statuses[sid] = types_mod.BridgeSessionStatus(
            session_id=sid,
            state="running",
            pending_queue_count=0,
            quiescent=False,
            busy_reasons=("running_turn",),
        )
        return types_mod.BridgeSessionRef(session_id=sid, worktree_id=worktree_id)

    def get_session_status(self, bridge_session_id: str) -> Any:
        return self.statuses.get(bridge_session_id)

    def stop_session(self, bridge_session_id: str, *, dedup_key: str) -> None:
        self.stop_calls.append(bridge_session_id)
        self.statuses.pop(bridge_session_id, None)

    def stop_session_by_dedup_key(self, dedup_key: str, *, stop_dedup_key: str) -> bool:
        return True

    def park_session(
        self,
        bridge_session_id: str,
        *,
        dedup_key: str,
        if_quiescent: bool = False,
    ) -> None:
        models = _mod("agent_dispatch.core_v2.models")
        types_mod = _mod("agent_dispatch.core_v2.supervisor_types")
        self.park_calls.append((bridge_session_id, if_quiescent))
        if self.park_raises_busy:
            raise models.BridgeSessionBusyError(f"session {bridge_session_id} busy")
        self.statuses[bridge_session_id] = types_mod.BridgeSessionStatus(
            session_id=bridge_session_id,
            state="stopped",
            pending_queue_count=0,
            quiescent=False,
        )

    def resume_session(
        self,
        bridge_session_id: str,
        *,
        dedup_key: str | None = None,
        allow_already_active: bool = False,
    ) -> Any:
        types_mod = _mod("agent_dispatch.core_v2.supervisor_types")
        self.resume_calls.append(bridge_session_id)
        self.resume_kwargs.append({"allow_already_active": allow_already_active, "dedup_key": dedup_key})
        self.statuses[bridge_session_id] = types_mod.BridgeSessionStatus(
            session_id=bridge_session_id,
            state="idle",
            pending_queue_count=0,
            quiescent=True,
        )
        return types_mod.BridgeSessionRef(session_id=bridge_session_id, worktree_id=None)

    def get_managed_message_receipt(
        self,
        bridge_session_id: str,
        *,
        idempotency_key: str,
        prompt: str | None = None,
        caller_id: str | None = None,
    ) -> dict[str, Any] | None:
        receipt = self.receipts.get((bridge_session_id, idempotency_key))
        if receipt is None:
            return None
        if prompt is not None:
            import hashlib

            expected = hashlib.sha256(
                json.dumps(
                    {
                        "caller_id": caller_id,
                        "expected_native_session_id": None,
                        "prompt": prompt,
                    },
                    sort_keys=True,
                    ensure_ascii=True,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            if receipt.get("request_digest") != expected:
                models = _mod("agent_dispatch.core_v2.models")
                raise models.BridgeAdapterError("managed_message_key_conflict")
        return receipt

    def submit_prompt(
        self,
        bridge_session_id: str,
        prompt: str,
        *,
        idempotency_key: str | None = None,
        queue: bool = True,
        caller_id: str | None = None,
    ) -> None:
        import hashlib

        types_mod = _mod("agent_dispatch.core_v2.supervisor_types")
        digest = hashlib.sha256(
            json.dumps(
                {
                    "caller_id": caller_id,
                    "expected_native_session_id": None,
                    "prompt": prompt,
                },
                sort_keys=True,
                ensure_ascii=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        if self.send_error_once is not None:
            err = self.send_error_once
            self.send_error_once = None
            if self.accept_before_send_error_once:
                self.accept_before_send_error_once = False
                if idempotency_key is not None:
                    self.receipts[(bridge_session_id, idempotency_key)] = {
                        "session_id": bridge_session_id,
                        "idempotency_key": idempotency_key,
                        "delivery_state": "handoff_committed",
                        "duplicate": True,
                        "request_digest": digest,
                    }
                self.send_calls.append((bridge_session_id, prompt))
                self.statuses[bridge_session_id] = types_mod.BridgeSessionStatus(
                    session_id=bridge_session_id,
                    state="running",
                    pending_queue_count=0,
                    quiescent=False,
                    busy_reasons=("running_turn",),
                )
            raise err
        if idempotency_key is not None:
            self.receipts[(bridge_session_id, idempotency_key)] = {
                "session_id": bridge_session_id,
                "idempotency_key": idempotency_key,
                "delivery_state": "handoff_committed",
                "duplicate": False,
                "request_digest": digest,
            }
        self.send_calls.append((bridge_session_id, prompt))
        self.statuses[bridge_session_id] = types_mod.BridgeSessionStatus(
            session_id=bridge_session_id,
            state="running",
            pending_queue_count=0,
            quiescent=False,
            busy_reasons=("running_turn",),
        )


def test_task_store_lifecycle_transitions_ownership_and_dedup_key_reuse(tmp_path: Path) -> None:
    models = _mod("agent_dispatch.core_v2.models")
    store = _mod("agent_dispatch.core_v2.store").TaskStoreV2(tmp_path / "tasks.db")
    Status = models.TaskStatusV2

    # Active-work dedup converges; request_id with conflicting payload fails explicitly.
    first = store.create_task(
        repo="o/r", prompt="review PR 1", dedup_key="pr:1", request_id="req-1", now=100.0,
    )
    assert first.created is True
    assert first.task.status is Status.QUEUED

    dup_active = store.create_task(repo="o/r", prompt="review PR 1", dedup_key="pr:1", now=101.0)
    assert dup_active.created is False
    assert dup_active.deduplicated_by == "active_work"
    assert dup_active.task.id == first.task.id

    with pytest.raises(models.IdempotencyConflictError):
        store.create_task(
            repo="o/r", prompt="DIFFERENT PROMPT", dedup_key="pr:2", request_id="req-1", now=102.0,
        )

    # Illegal transition: cannot suspend an unattached task.
    claimed = store.claim_next("worker-a", repo="o/r", now=110.0)
    assert claimed is not None and claimed.status is Status.CLAIMED
    with pytest.raises(models.TaskStoreError):
        store.suspend_task(claimed.id, "worker-a", reason="no-attachment", now=110.5)

    started, _att = store.bind_attachment_and_start(
        claimed.id,
        "worker-a",
        expected_attempt=claimed.attempt,
        bridge_session_id="v2-life-1",
        now=111.0,
    )
    assert started.status is Status.STARTED

    # Wrong owner cannot mutate or complete.
    with pytest.raises(models.LeaseOwnershipError):
        store.suspend_task(started.id, "worker-b", reason="wrong", now=112.0)

    # Valid suspend -> restore -> complete.
    suspended = store.suspend_task(started.id, "worker-a", reason="idle_turn", now=115.0)
    assert suspended.status is Status.SUSPENDED
    assert store.restore_suspended_to_started(
        suspended.id, "worker-a", expected_attempt=suspended.attempt, now=116.0,
    )
    restored = store.get_task(suspended.id)
    assert restored is not None and restored.status is Status.STARTED

    completed = store.complete_task(restored.id, worker="worker-a", result={"ok": True}, now=120.0)
    assert completed.status is Status.COMPLETED

    # Terminal task refuses stale worker transitions.
    with pytest.raises(models.TaskStoreError):
        store.suspend_task(completed.id, "worker-a", reason="too-late", now=121.0)

    # Terminal completion releases dedup_key for recurring tasks.
    recurring = store.create_task(repo="o/r", prompt="review PR 1 round 2", dedup_key="pr:1", now=130.0)
    assert recurring.created is True
    assert recurring.task.id != first.task.id


def test_supervisor_quiescence_gating_and_409_busy_restores_started(tmp_path: Path) -> None:
    models = _mod("agent_dispatch.core_v2.models")
    types_mod = _mod("agent_dispatch.core_v2.supervisor_types")
    store = _mod("agent_dispatch.core_v2.store").TaskStoreV2(tmp_path / "tasks.db")
    SupervisorV2 = _mod("agent_dispatch.core_v2.supervisor").SupervisorV2
    Status = models.TaskStatusV2

    bridge = _FakeBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-q",
        repo="o/r",
        auto_suspend_on_idle=True,
        idle_suspend_grace_seconds=5.0,
    )

    out = store.create_task(repo="o/r", prompt="run job", dedup_key="q-1", now=100.0)
    sup.run_cycle(now=101.0)
    t = store.get_task(out.task.id)
    assert t is not None and t.status is Status.STARTED
    sid = f"v2-s-{bridge._seq}"

    # Turn-idle with active async obligation (quiescent=False) MUST NOT auto-suspend.
    bridge.statuses[sid] = types_mod.BridgeSessionStatus(
        session_id=sid,
        state="idle",
        pending_queue_count=0,
        quiescent=False,
        active_background_shells=("sh-1",),
        busy_reasons=("background_shells",),
    )
    sup.run_cycle(now=110.0)
    sup.run_cycle(now=130.0)
    t = store.get_task(out.task.id)
    assert t is not None and t.status is Status.STARTED
    assert bridge.park_calls == []

    # Once quiescent=True, after grace Supervisor calls park_session(..., if_quiescent=True).
    # Simulate TOCTOU race: Bridge raises 409 BridgeSessionBusyError -> task MUST restore to STARTED.
    bridge.statuses[sid] = types_mod.BridgeSessionStatus(
        session_id=sid,
        state="idle",
        pending_queue_count=0,
        quiescent=True,
        busy_reasons=(),
    )
    bridge.park_raises_busy = True
    sup.run_cycle(now=140.0)
    sup.run_cycle(now=150.0)
    assert len(bridge.park_calls) >= 1
    assert all(call == (sid, True) for call in bridge.park_calls)
    t = store.get_task(out.task.id)
    assert t is not None and t.status is Status.STARTED

    # When Bridge accepts conditional park, task transitions to SUSPENDED and session is parked.
    bridge.park_raises_busy = False
    sup.run_cycle(now=160.0)
    sup.run_cycle(now=170.0)
    assert bridge.park_calls[-1] == (sid, True)
    t = store.get_task(out.task.id)
    assert t is not None and t.status is Status.SUSPENDED
    assert bridge.statuses[sid].state == "stopped"


def test_http_bridge_adapter_conditional_park_409_and_mixed_version_fail_closed() -> None:
    adapter = _mod("agent_dispatch.core_v2.bridge_adapter")
    models = _mod("agent_dispatch.core_v2.models")
    recorded: list[tuple[str, str]] = []

    def busy_opener(req: Any, timeout: float) -> _FakeHttpResponse:
        recorded.append((req.get_method(), req.full_url))
        if req.full_url.endswith("/health"):
            return _FakeHttpResponse(200, json.dumps({"capabilities": {"quiescent_stop": 1}}).encode())
        if "/stop?" in req.full_url:
            raise urllib.error.HTTPError(
                req.full_url,
                409,
                "Conflict",
                hdrs={},  # type: ignore[arg-type]
                fp=io.BytesIO(json.dumps({"detail": "session busy"}).encode()),
            )
        raise AssertionError(f"unexpected {req.get_method()} {req.full_url}")

    client = adapter.HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:45865", token="tok", http_opener=busy_opener,
    )
    with pytest.raises(models.BridgeSessionBusyError):
        client.park_session("s1", dedup_key="k1", if_quiescent=True)
    assert recorded[-1] == (
        "POST",
        "http://127.0.0.1:45865/api/v1/sessions/s1/stop?force=false&reap_host=true&if_quiescent=true",
    )

    def old_bridge_opener(req: Any, timeout: float) -> _FakeHttpResponse:
        if req.full_url.endswith("/health"):
            return _FakeHttpResponse(200, json.dumps({"capabilities": {}}).encode())
        raise AssertionError("must not call /stop when Bridge lacks quiescent_stop")

    old_client = adapter.HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:45865", token="tok", http_opener=old_bridge_opener,
    )
    with pytest.raises(models.BridgeSessionBusyError, match="quiescent_stop"):
        old_client.park_session("s1", dedup_key="k2", if_quiescent=True)


def test_preadmission_error_resume_required_dead_letter_supersession_and_stalled_closeout(
    tmp_path: Path,
) -> None:
    models = _mod("agent_dispatch.core_v2.models")
    store = _mod("agent_dispatch.core_v2.store").TaskStoreV2(tmp_path / "tasks.db")
    SupervisorV2 = _mod("agent_dispatch.core_v2.supervisor").SupervisorV2
    dl = _mod("agent_dispatch.core_v2.dead_letter_recovery")
    cr = _mod("agent_dispatch.core_v2.closeout_recovery")
    Status = models.TaskStatusV2

    bridge = _FakeBridge()
    sup = SupervisorV2(
        store=store, bridge=bridge, supervisor_id="sup-r", repo="o/r", steer_retry_base_seconds=0.0,
    )

    # 1. Pre-admission failure releases task to QUEUED with no phantom attachment.
    t_pre = store.create_task(repo="o/r", prompt="launch", dedup_key="pre-1", now=100.0).task
    bridge.next_ensure_error = models.BridgePreAdmissionError("refused before spawn")
    sup.run_cycle(now=101.0)
    after_pre = store.get_task(t_pre.id)
    assert after_pre is not None and after_pre.status is Status.QUEUED
    assert store.active_attachment(t_pre.id) is None

    # 2. Succeeding launch -> suspend -> wake with steer -> send raises ResumeRequired -> resumes & sends.
    sup.run_cycle(now=200.0)
    started = store.get_task(t_pre.id)
    assert started is not None and started.status is Status.STARTED
    sid = f"v2-s-{bridge._seq}"
    store.suspend_task(started.id, started.owner, reason="waiting", now=205.0)
    bridge.statuses[sid] = _mod("agent_dispatch.core_v2.supervisor_types").BridgeSessionStatus(
        session_id=sid, state="stopped", pending_queue_count=0, quiescent=False,
    )
    wake = store.update_or_wake_task(
        repo="o/r", dedup_key="pre-1", steer_body="round 2 steer", sender="tester", now=210.0,
    )
    assert wake is not None and wake.action == "woke_suspended"
    bridge.send_error_once = models.BridgeSessionResumeRequiredError("stopped", state="stopped")
    sup.run_cycle(now=211.0)
    sup.run_cycle(now=230.0)
    assert sid in bridge.resume_calls
    assert any("round 2 steer" in body for _, body in bridge.send_calls)

    # 3. Round timeout at max_attempts transitions to DEAD_LETTER; newer sibling supersedes it.
    t_old = store.create_task(repo="o/r", prompt="old", dedup_key="dl-key", now=300.0).task
    c_old = store.claim_next("sup-r", repo="o/r", now=301.0)
    assert c_old is not None and c_old.id == t_old.id
    s_old, att_old = store.bind_attachment_and_start(
        c_old.id, "sup-r", expected_attempt=c_old.attempt, bridge_session_id="v2-dl-1", now=302.0,
    )
    assert store.reclaim_timed_out_round(
        s_old.id,
        supervisor_id="sup-r",
        expected_attachment_id=att_old.id,
        expected_bridge_session_id="v2-dl-1",
        expected_attempt=s_old.attempt,
        expected_owner="sup-r",
        max_attempts=1,
        now=400.0,
    )
    dl_row = store.get_task(t_old.id)
    assert dl_row is not None and dl_row.status is Status.DEAD_LETTER

    # Create newer sibling with same dedup_key -> reconciler supersedes older DEAD_LETTER.
    t_new = store.create_task(repo="o/r", prompt="new", dedup_key="dl-key", now=405.0).task
    assert t_new.id != t_old.id
    superseded = dl.reconcile_superseded_dead_letters(store, repo="o/r", now=410.0)
    assert t_old.id in superseded
    assert store.get_task(t_old.id).status is Status.ABANDONED

    # 4. Stalled suspended closeout self-heals via bounded re-delivery.
    t_obs = store.create_task(repo="o/obs", prompt="obs", dedup_key="obs-1", now=500.0).task
    c_obs = store.claim_next("sup-r", repo="o/obs", now=501.0)
    assert c_obs is not None and c_obs.id == t_obs.id
    s_obs, att_obs = store.bind_attachment_and_start(
        c_obs.id, "sup-r", expected_attempt=c_obs.attempt, bridge_session_id="v2-obs-1", now=502.0,
    )
    store.suspend_task(s_obs.id, "sup-r", reason="waiting", now=505.0)
    closeout = store.wake_or_abandon_obsolete(
        s_obs.id, reason="pr_merged", closeout_prompt="wrap up", sender="watcher", now=510.0,
    )
    assert closeout.action == "woke_for_closeout"
    assert closeout.inbox_entry is not None
    # Worker claims & resumes the closeout round (consuming its closeout inbox entry),
    # then stalls back into SUSPENDED without acknowledging the relevance closeout.
    c_close = store.claim_next("sup-r", repo="o/obs", now=511.0)
    assert c_close is not None and c_close.id == s_obs.id
    store.start_resumed_task(
        c_close.id,
        "sup-r",
        expected_attempt=c_close.attempt,
        expected_attachment_id=att_obs.id,
        consumed_inbox_ids=(closeout.inbox_entry.id,),
        now=512.0,
    )
    store.suspend_task(s_obs.id, "sup-r", reason="idle_turn", now=520.0)
    with store._lock:
        store._conn.execute(
            "CREATE TABLE IF NOT EXISTS task_steer ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, ts REAL NOT NULL, "
            "fields TEXT NOT NULL, sender TEXT)"
        )
        store._conn.execute(
            "CREATE TABLE IF NOT EXISTS task_relevance_closeouts ("
            "task_id TEXT PRIMARY KEY, request_id TEXT NOT NULL, generation INTEGER NOT NULL, "
            "owner TEXT, owner_session_id TEXT, steer_id INTEGER NOT NULL, created_at REAL NOT NULL, "
            "resource_binding TEXT, readiness TEXT, acknowledgement TEXT)"
        )
        fields = json.dumps({
            "task_relevance": {
                "request_id": f"req-{s_obs.id}",
                "verdict": "obsolete",
                "reason": "The authoritative PR is merged",
                "observation_ref": "pr:o/obs#42:deadbeef",
                "generation": 1,
            }
        })
        cur = store._conn.execute(
            "INSERT INTO task_steer (task_id, ts, fields, sender) VALUES (?, ?, ?, ?)",
            (s_obs.id, 510.0, fields, "watcher"),
        )
        store._conn.execute(
            "INSERT INTO task_relevance_closeouts "
            "(task_id, request_id, generation, owner, owner_session_id, steer_id, created_at, acknowledgement) "
            "VALUES (?, ?, 1, 'sup-r', 'v2-obs-1', ?, 510.0, NULL)",
            (s_obs.id, f"req-{s_obs.id}", int(cur.lastrowid or 0)),
        )
        store._conn.commit()
    rearmed = cr.rearm_stalled_suspended_closeouts(
        store,
        supervisor_id="sup-r",
        repo="o/obs",
        cooldown_seconds=10.0,
        max_redeliveries=3,
        bridge_ready_fn=lambda: True,
        now=600.0,
    )
    assert s_obs.id in rearmed


def test_supervisor_defers_follow_up_delivery_for_overrides_until_idle_verification(
    tmp_path: Path,
) -> None:
    models = _mod("agent_dispatch.core_v2.models")
    store = _mod("agent_dispatch.core_v2.store").TaskStoreV2(tmp_path / "tasks.db")
    sup_mod = _mod("agent_dispatch.core_v2.supervisor")
    types_mod = _mod("agent_dispatch.core_v2.supervisor_types")
    Status = models.TaskStatusV2

    bridge = _FakeBridge(model="gpt-6.2-sol", effort="high")
    sup = sup_mod.SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-pref",
        repo="o/r",
        max_attempts=2,
    )

    task = store.create_task(repo="o/r", prompt="initial review", dedup_key="pr-pref-1", now=100.0).task
    sup.run_cycle(now=101.0)
    assert len(bridge.ensure_calls) == 1
    sid = next(iter(bridge.statuses))

    # Suspend once idle, then wake with a follow-up steer.
    bridge.statuses[sid] = types_mod.BridgeSessionStatus(
        session_id=sid, state="idle", pending_queue_count=0, quiescent=True,
    )
    store.suspend_task(task.id, "sup-pref", reason="awaiting_updates", now=110.0)
    wake = store.update_or_wake_task(
        repo="o/r",
        dedup_key="pr-pref-1",
        steer_body="re-review head abc123",
        sender="watcher",
        now=115.0,
    )
    assert wake is not None and wake.action == "woke_suspended"

    # While session is running or stopping, delivery MUST defer with no send/resume and no attempt loss.
    for busy_state in ("running", "stopping"):
        bridge.statuses[sid] = types_mod.BridgeSessionStatus(
            session_id=sid,
            state=busy_state,
            pending_queue_count=0,
            quiescent=False,
            busy_reasons=(busy_state,),
        )
        sup.run_cycle(now=120.0)
        assert bridge.send_calls == []
        assert bridge.resume_calls == []
        row = store.get_task(task.id)
        assert row is not None and row.status is Status.QUEUED

    # Once idle, SupervisorV2 verifies preferences via resume_session(..., allow_already_active=True)
    # and only then delivers the follow-up prompt. Simulate Bridge accepting the keyed
    # send (worker starts running + receipt recorded) followed by a lost HTTP response!
    bridge.statuses[sid] = types_mod.BridgeSessionStatus(
        session_id=sid, state="idle", pending_queue_count=0, quiescent=True,
    )
    bridge.accept_before_send_error_once = True
    bridge.send_error_once = models.BridgeAdapterError("connection reset after accept")
    sup.run_cycle(now=130.0)
    assert bridge.resume_calls == [sid]
    assert bridge.resume_kwargs == [{"allow_already_active": True, "dedup_key": None}]
    assert len(bridge.send_calls) == 1
    assert bridge.send_calls[0][0] == sid
    assert "re-review head abc123" in bridge.send_calls[0][1]
    # Lost response left task QUEUED/pending_delivery while worker is already running.
    row = store.get_task(task.id)
    assert row is not None and row.status is Status.QUEUED
    assert row.pending_delivery_key is not None
    assert bridge.statuses[sid].state == "running"

    # Next eligible cycle MUST reconcile the existing receipt while worker is running instead
    # of blocking on idle-only preference verification or sending a duplicate prompt.
    sup.run_cycle(now=200.0)
    assert len(bridge.resume_calls) == 1
    assert len(bridge.send_calls) == 1
    row = store.get_task(task.id)
    assert row is not None and row.status is Status.STARTED
    assert row.pending_delivery_key is None


def test_core_v2_cooperative_refresh_invariants(tmp_path: Path) -> None:
    """Promotion-gated invariants for MonitorKind.UPDATE, park-before-sync, steering barrier,
    exclusive-key claim blocking, and capacity-gated atomic resume."""
    store_mod = _mod("agent_dispatch.core_v2.store")
    sup_mod = _mod("agent_dispatch.core_v2.supervisor")
    types_mod = _mod("agent_dispatch.core_v2.supervisor_types")
    sync_mod = _mod("agent_dispatch.core_v2.bridge_sync")
    monitors_mod = _mod("agent_dispatch.monitors")
    Status = store_mod.TaskStatusV2

    assert monitors_mod.MonitorKind.UPDATE.value == "update"
    assert monitors_mod.is_resolved(monitors_mod.UpdateMonitor(refresh_id="p1"), now=1e12) is False

    class _SyncWorkspaces:
        def __init__(self) -> None:
            self.sync_calls: list[str] = []

        def ensure_workspace(self, *, repo: str, task_id: str, dedup_key: str) -> str:
            _ = (repo, dedup_key)
            return f"wt-{task_id}"

        def sync_workspace(self, worktree_id: str, *, repo: str | None = None) -> dict[str, Any]:
            _ = repo
            self.sync_calls.append(worktree_id)
            return {"ok": True, "updated": True, "reason": "updated", "detail": "", "paired": True}

        def release_workspace(self, worktree_id: str, *, task_id: str) -> bool:
            _ = (worktree_id, task_id)
            return True

        def release_workspace_by_dedup_key(self, dedup_key: str, *, task_id: str) -> bool:
            _ = (dedup_key, task_id)
            return True

    store = store_mod.TaskStoreV2(tmp_path / "refresh.db")
    bridge = _FakeBridge()
    workspaces = _SyncWorkspaces()
    sup = sup_mod.SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id="sup-refresh-gate",
        repo="org/repo",
        max_concurrent=1,
        auto_suspend_on_idle=True,
        idle_suspend_grace_seconds=0.0,
    )
    task = store.create_task(
        repo="org/repo", prompt="Review PR", exclusive_key="pr:42", now=100.0
    ).task
    sup.run_cycle(now=101.0)
    att = store.active_attachment(task.id)
    assert att is not None
    sid = att.bridge_session_id
    bridge.statuses[sid] = types_mod.BridgeSessionStatus(
        session_id=sid, state="idle", pending_queue_count=0, quiescent=True,
    )

    req = store.request_cooperative_refresh(task.id, request_id="promo-r1", grace_seconds=60.0, now=105.0)
    sup.run_cycle(now=106.0)
    # Auto-suspend must stay suppressed while refresh nudge is outstanding.
    assert store.get_task(task.id).status is Status.STARTED
    assert store.get_refresh_request(task.id).phase == "nudge_sent"

    store.acknowledge_refresh_update(task.id, "worker", refresh_id=req.request_id, now=108.0)
    # Park-before-sync: busy 409 must block workspace sync.
    bridge.park_raises_busy = True
    sup.run_cycle(now=109.0)
    assert workspaces.sync_calls == []
    assert store.get_refresh_request(task.id).phase == "awaiting_park"

    # Exclusive key must block V2 claim_next() while parked for sync, and concurrent steer
    # must stay retained without waking prematurely out of monitor_kind='update'.
    bridge.park_raises_busy = False
    store.mark_refresh_parked(task.id, request_id=req.request_id, now=110.0)
    store.create_task(repo="org/repo", prompt="Competing PR work", exclusive_key="pr:42", now=110.5)
    assert store.claim_next("sup-other", repo="org/repo", now=111.0) is None
    with store._lock:
        store._conn.execute("BEGIN IMMEDIATE")
        sync_mod.enqueue_core_v2_inbox_and_wake(
            store._conn, task.id, body="Steer while parked", kind="steer",
            sender="observer", ts=111.5, wake_suspended=True,
        )
        store._conn.execute("COMMIT")
    assert store.get_task(task.id).status is Status.SUSPENDED
    assert store.get_task(task.id).monitor_kind == "update"

    # Within the 15s backoff window (109 + 15 = 124), supervisor defers probing.
    bridge.statuses[sid] = types_mod.BridgeSessionStatus(
        session_id=sid, state="stopped", pending_queue_count=0, quiescent=True,
    )
    sup.run_cycle(now=115.0)
    assert workspaces.sync_calls == []

    # After backoff elapses, Bridge confirms stopped, sync runs once, and task wakes for resume.
    rep = sup.run_cycle(now=130.0)
    assert workspaces.sync_calls == [f"wt-{task.id}"]
    assert rep.refreshed_tasks == [task.id]
    assert rep.resumed_tasks == [task.id]
    final_task = store.get_task(task.id)
    assert final_task is not None and final_task.status is Status.STARTED
    assert final_task.monitor_kind is None
    assert store.get_refresh_request(task.id).phase == "completed"
    assert "Steer while parked" in bridge.send_calls[-1][1]
    store.close()


def test_supervisor_v2_reject_labels_excludes_rejected_tasks_and_cleanups(
    tmp_path: Path,
) -> None:
    """Promotion-gated invariant: SupervisorV2 with reject_labels never claims, counts, or cleans rejected tasks."""
    store_mod = _mod("agent_dispatch.core_v2.store")
    sup_mod = _mod("agent_dispatch.core_v2.supervisor")
    Status = store_mod.TaskStatusV2

    class _SimpleWorkspaces:
        def ensure_workspace(self, *, repo: str, task_id: str, dedup_key: str) -> str:
            _ = (repo, dedup_key)
            return f"wt-{task_id}"

        def release_workspace(self, worktree_id: str, *, task_id: str) -> bool:
            _ = (worktree_id, task_id)
            return True

        def release_workspace_by_dedup_key(self, dedup_key: str, *, task_id: str) -> bool:
            _ = (dedup_key, task_id)
            return True

    store = store_mod.TaskStoreV2(tmp_path / "reject.db")
    bridge = _FakeBridge()
    workspaces = _SimpleWorkspaces()
    repo = "forge.example/org/app"

    t_rev = store.create_task(
        repo=repo, prompt="Review PR", labels=["review-lane", "recipe:reviewer"], now=10.0
    ).task
    t_gen = store.create_task(
        repo=repo, prompt="Manual work", labels=["manual-work"], now=11.0
    ).task
    store.enqueue_workspace_cleanup("wt-rev-owned", task_id=t_rev.id, repo=repo, now=12.0)

    sup = sup_mod.SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id="general-task-worker",
        repo=repo,
        reject_labels=("host-health", "host-maintenance", "recipe:reviewer"),
        max_concurrent=2,
    )
    rep = sup.run_cycle(now=15.0)
    assert rep.dispatched == [t_gen.id]
    assert rep.cleaned_attachments == []
    rev_cur = store.get_task(t_rev.id)
    assert rev_cur is not None and rev_cur.status is Status.QUEUED
    assert rev_cur.attempt == 0
    assert store.list_workspace_cleanups(repo=repo) == [("wt-rev-owned", t_rev.id)]
    store.close()


def test_supervisor_v2_workspace_creation_pending_vs_terminal_and_launched_cleanup_invariants(
    tmp_path: Path,
) -> None:
    """Socket-free promotion-gate invariants for WorkspaceCreationPendingError vs
    WorkspaceCreationTerminalError transitions and already-attempted launch cleanup retention."""
    store_mod = _mod("agent_dispatch.core_v2.store")
    sup_mod = _mod("agent_dispatch.core_v2.supervisor")
    wa_mod = _mod("agent_dispatch.core_v2.worktree_adapter")
    Status = store_mod.TaskStatusV2

    class _ControlledWorkspaces:
        def __init__(self) -> None:
            self.behavior: str = "pending"
            self.seen_keys: list[str] = []

        def ensure_workspace(self, *, repo: str, task_id: str, dedup_key: str) -> str:
            _ = (repo, task_id)
            self.seen_keys.append(dedup_key)
            if self.behavior == "pending":
                raise wa_mod.WorkspaceCreationPendingError("still pending", worktree_id="wt-orig-1")
            if self.behavior == "terminal":
                raise wa_mod.WorkspaceCreationTerminalError("retired", worktree_id="wt-dead-1")
            return f"wt-ok-{len(self.seen_keys)}"

        def release_workspace(self, worktree_id: str, *, task_id: str) -> bool:
            _ = (worktree_id, task_id)
            return True

        def release_workspace_by_dedup_key(self, dedup_key: str, *, task_id: str) -> bool:
            _ = (dedup_key, task_id)
            return False

    store = store_mod.TaskStoreV2(tmp_path / "ws_states.db")
    bridge = _FakeBridge()
    workspaces = _ControlledWorkspaces()
    repo = "forge.example/org/app"
    sup = sup_mod.SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id="sup-ws-sm",
        repo=repo,
        target="worker-a",
        max_concurrent=2,
        max_attempts=3,
    )

    # 1. Pending preserves pending_dedup_key without prematurely setting pending_worktree_id or
    #    queuing keyed cleanup; subsequent recovery reuses the exact preserved dedup_key.
    t_pend = store.create_task(repo=repo, prompt="pending ws", target="worker-a", now=10.0).task
    workspaces.behavior = "pending"
    sup.run_cycle(now=10.0)
    r_pend = store.get_task(t_pend.id)
    assert r_pend is not None and r_pend.status is Status.QUEUED
    assert r_pend.pending_dedup_key is not None and r_pend.pending_worktree_id is None
    assert store.list_workspace_key_cleanups(repo=repo) == []
    saved_key = r_pend.pending_dedup_key

    workspaces.behavior = "ok"
    rep_rec = sup.run_cycle(now=100.0)
    assert rep_rec.dispatched == [t_pend.id]
    assert workspaces.seen_keys[-1] == saved_key
    store.complete_task(t_pend.id, worker="sup-ws-sm", now=105.0)
    sup.run_cycle(now=110.0)

    # 2. Unlaunched terminal creation immediately reclaims without keyed cleanup and gives the
    #    next attempt a fresh dedup_key!
    t_term = store.create_task(repo=repo, prompt="terminal ws", target="worker-a", now=200.0).task
    workspaces.behavior = "terminal"
    rep_term = sup.run_cycle(now=200.0)
    assert rep_term.timed_out_rounds == [t_term.id]
    r_term = store.get_task(t_term.id)
    assert r_term is not None and r_term.status is Status.QUEUED
    assert r_term.pending_dedup_key is None
    assert store.list_workspace_key_cleanups(repo=repo) == []
    dead_key = workspaces.seen_keys[-1]

    workspaces.behavior = "ok"
    rep_next = sup.run_cycle(now=230.0)
    assert rep_next.dispatched == [t_term.id]
    assert workspaces.seen_keys[-1] != dead_key
    store.complete_task(t_term.id, worker="sup-ws-sm", now=235.0)
    sup.run_cycle(now=240.0)

    # 3. Already-attempted launch (pending_launch_attempted=1) retains BOTH session and keyed
    #    workspace cleanup obligations even if a subsequent workspace lookup returns terminal!
    t_launched = store.create_task(repo=repo, prompt="launched ws", target="worker-a", now=300.0).task
    claimed = store.claim_next("sup-ws-sm", repo=repo, target="worker-a", now=300.0)
    assert claimed is not None and claimed.id == t_launched.id
    store.yield_claimed_attempt(
        t_launched.id,
        "sup-ws-sm",
        expected_attempt=claimed.attempt,
        retry_after=0.0,
        preserve_pending=True,
        launch_attempted=True,
        note="bridge_timeout",
        now=301.0,
    )
    t_la_row = store.get_task(t_launched.id)
    assert t_la_row is not None and t_la_row.pending_launch_attempted and t_la_row.pending_dedup_key
    launched_key = t_la_row.pending_dedup_key
    # Exhaust retries while launched=True and ensure_workspace returns terminal -> cleanup MUST be retained!
    workspaces.behavior = "terminal"
    sup_exhaust = sup_mod.SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id="sup-ws-sm",
        repo=repo,
        target="worker-a",
        max_concurrent=2,
        max_attempts=1,
    )
    rep_la = sup_exhaust.run_cycle(now=310.0)
    assert rep_la.timed_out_rounds == [t_launched.id]
    assert any(dk == launched_key for dk, _tid in store.list_workspace_key_cleanups(repo=repo))
    store.close()

