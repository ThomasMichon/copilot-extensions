"""Tests for self-healing re-delivery of stalled ``core_v2`` relevance closeouts."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from agent_dispatch.core_v2 import (
    BridgeSessionRef,
    BridgeSessionStatus,
    SupervisorV2,
    TaskStatusV2,
    TaskStoreV2,
)
from agent_dispatch.core_v2.bridge_sync import flush_deferred_core_v2_closeout


def _ensure_relevance_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS task_steer ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, ts REAL NOT NULL, "
        "fields TEXT NOT NULL, sender TEXT)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS task_relevance_closeouts ("
        "task_id TEXT PRIMARY KEY, request_id TEXT NOT NULL, generation INTEGER NOT NULL, "
        "owner TEXT, owner_session_id TEXT, steer_id INTEGER NOT NULL, created_at REAL NOT NULL, "
        "resource_binding TEXT, readiness TEXT, acknowledgement TEXT)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS task_relevance_finalize_first ("
        "task_id TEXT PRIMARY KEY, generation INTEGER NOT NULL, token TEXT NOT NULL, "
        "state TEXT NOT NULL, phase TEXT NOT NULL, reservation_key TEXT NOT NULL, "
        "supervisor_id TEXT NOT NULL, updated_at REAL NOT NULL, expires_at REAL NOT NULL, detail TEXT)"
    )
    conn.commit()


def _seed_closeout(
    store: TaskStoreV2,
    task_id: str,
    *,
    reason: str = "The authoritative PR is merged",
    obs_ref: str = "gitea-pr:org/repo#10237:abc",
    sender: str = "registration:review-source",
    created_at: float = 100.0,
    acknowledgement: str | None = None,
) -> None:
    with store._lock:
        _ensure_relevance_tables(store._conn)
        fields = json.dumps({
            "task_relevance": {
                "request_id": f"req-{task_id}",
                "verdict": "obsolete",
                "reason": reason,
                "observation_ref": obs_ref,
                "generation": 1,
            }
        })
        cur = store._conn.execute(
            "INSERT INTO task_steer (task_id, ts, fields, sender) VALUES (?, ?, ?, ?)",
            (task_id, created_at, fields, sender),
        )
        steer_id = int(cur.lastrowid or 0)
        store._conn.execute(
            "INSERT INTO task_relevance_closeouts "
            "(task_id, request_id, generation, owner, owner_session_id, steer_id, created_at, acknowledgement) "
            "VALUES (?, ?, 1, 'sup-1', 'v2-s1', ?, ?, ?)",
            (task_id, f"req-{task_id}", steer_id, created_at, acknowledgement),
        )
        store._conn.commit()


class _CloseoutFakeBridge:
    def __init__(self) -> None:
        self.healthy = True
        self.sessions: dict[str, str] = {}
        self.submitted_prompts: list[tuple[str, str, str | None]] = []
        self.resumed: list[str] = []
        self.parked: list[str] = []
        self.ensure_n = 0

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
        self.ensure_n += 1
        sid = f"v2-s{self.ensure_n}"
        self.sessions[sid] = "running"
        return BridgeSessionRef(session_id=sid, worktree_id=worktree_id)

    def get_session_status(self, bridge_session_id: str) -> BridgeSessionStatus | None:
        st = self.sessions.get(bridge_session_id)
        if st is None:
            return None
        return BridgeSessionStatus(session_id=bridge_session_id, state=st, pending_queue_count=0)

    def resume_session(
        self, bridge_session_id: str, *, allow_already_active: bool = False
    ) -> BridgeSessionRef:
        self.resumed.append(bridge_session_id)
        self.sessions[bridge_session_id] = "running"
        return BridgeSessionRef(session_id=bridge_session_id)

    def park_session(self, bridge_session_id: str, *, dedup_key: str) -> None:
        self.parked.append(bridge_session_id)
        self.sessions[bridge_session_id] = "stopped"

    def submit_prompt(
        self,
        bridge_session_id: str,
        prompt: str,
        *,
        queue: bool = True,
        caller_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self.submitted_prompts.append((bridge_session_id, prompt, idempotency_key))
        self.sessions[bridge_session_id] = "running"
        return {"session_id": bridge_session_id, "queued": queue, "delivery_state": "accepted"}

    def stop_session(self, bridge_session_id: str, *, dedup_key: str) -> None:
        self.sessions[bridge_session_id] = "ended"

    def stop_session_by_dedup_key(self, dedup_key: str, *, stop_dedup_key: str) -> bool:
        return True


def test_started_idle_task_with_unacknowledged_closeout_rearms_instead_of_auto_suspending(
    tmp_path: Path,
) -> None:
    """An obsolete started task whose closeout turn went idle must re-deliver closeout,
    not auto-suspend silently as idle_turn."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _CloseoutFakeBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        target="reviewer",
        auto_suspend_on_idle=True,
        idle_suspend_grace_seconds=10.0,
        closeout_retry_cooldown_seconds=120.0,
        max_closeout_redeliveries=3,
        cli_authority_flag="--local",
    )
    t = store.create_task(repo="org/repo", dedup_key="pr:10237", prompt="review", now=100.0).task
    sup.run_cycle(now=100.0)
    att = store.active_attachment(t.id)
    assert att is not None

    # Simulate an earlier closeout inbox message that was consumed before a Bridge ZDD interruption.
    _seed_closeout(store, t.id, created_at=150.0)
    with store._lock:
        store._conn.execute(
            "INSERT INTO task_inbox (task_id, kind, sender, body, created_at, consumed_at, consumed_by) "
            "VALUES (?, 'closeout', 'registration:review-source', 'first closeout', 150.0, 155.0, 'sup-1')",
            (t.id,),
        )
        store._conn.commit()

    # Session goes idle 20s later (past idle_suspend_grace_seconds=10, before closeout cooldown=120):
    # MUST NOT auto-suspend as idle_turn!
    bridge.sessions[att.bridge_session_id] = "idle"
    r_wait = sup.run_cycle(now=175.0)
    assert r_wait.auto_suspended == []
    assert r_wait.rearmed_closeouts == []
    assert store.get_task(t.id).status is TaskStatusV2.STARTED  # type: ignore[union-attr]

    # Once closeout cooldown (120s past 155.0 = 275.0) elapses: re-enqueues fresh closeout prompt!
    r_rearm = sup.run_cycle(now=280.0)
    assert r_rearm.auto_suspended == []
    assert r_rearm.rearmed_closeouts == [t.id]
    assert store.get_task(t.id).status is TaskStatusV2.STARTED  # type: ignore[union-attr]

    # Next cycle delivers that closeout prompt straight to the session with PR-merged details!
    r_deliver = sup.run_cycle(now=285.0)
    assert r_deliver.delivered_steers == [t.id]
    assert any(
        "The authoritative PR is merged" in p and "agent-dispatch --local complete" in p
        for _, p, _ in bridge.submitted_prompts
    )
    store.close()


def test_suspended_task_with_stalled_closeout_wakes_and_redelivers_to_agent(tmp_path: Path) -> None:
    """Reproduces PR #10237: a suspended task with an unacknowledged closeout and no
    unconsumed closeout inbox entry is woken back to queued and delivered to the agent."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _CloseoutFakeBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        target="reviewer",
        auto_suspend_on_idle=True,
        closeout_retry_cooldown_seconds=120.0,
        max_closeout_redeliveries=3,
        cli_authority_flag="--local",
    )
    t = store.create_task(repo="org/repo", dedup_key="pr:10237", prompt="review", now=100.0).task
    sup.run_cycle(now=100.0)
    att = store.active_attachment(t.id)
    assert att is not None

    # Suspend + park the session (matching PR #10237's post-idle_turn state).
    store.suspend_task(t.id, "sup-1", reason="idle_turn", now=200.0)
    sup.run_cycle(now=205.0)
    assert bridge.sessions[att.bridge_session_id] == "stopped"

    _seed_closeout(store, t.id, created_at=180.0)
    with store._lock:
        store._conn.execute(
            "INSERT INTO task_inbox (task_id, kind, sender, body, created_at, consumed_at, consumed_by) "
            "VALUES (?, 'closeout', 'registration:review-source', 'lost closeout', 180.0, 185.0, 'sup-1')",
            (t.id,),
        )
        store._conn.commit()

    # Before cooldown past updated_at=205.0: stays suspended.
    r_early = sup.run_cycle(now=250.0)
    assert r_early.rearmed_closeouts == []
    assert store.get_task(t.id).status is TaskStatusV2.SUSPENDED  # type: ignore[union-attr]

    # When Bridge is unhealthy past cooldown: defers without waking.
    bridge.healthy = False
    r_down = sup.run_cycle(now=400.0)
    assert r_down.rearmed_closeouts == []
    assert store.get_task(t.id).status is TaskStatusV2.SUSPENDED  # type: ignore[union-attr]

    # Once Bridge is healthy past health-probe backoff (15s): wakes suspended -> queued -> started
    # and delivers the closeout prompt so the agent can finalize and call complete!
    bridge.healthy = True
    r_wake = sup.run_cycle(now=420.0)
    assert r_wake.rearmed_closeouts == [t.id]
    assert r_wake.resumed_tasks == [t.id]
    assert store.get_task(t.id).status is TaskStatusV2.STARTED  # type: ignore[union-attr]
    assert any("The authoritative PR is merged" in p for _, p, _ in bridge.submitted_prompts)
    store.close()


def test_closeout_rearm_respects_holds_fences_acks_and_backlog_pagination_and_index(
    tmp_path: Path,
) -> None:
    """Held, fenced, acknowledged, or max-exhausted rows are skipped without starving later tasks,
    and task_inbox lookups use idx_task_inbox_task_kind."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _CloseoutFakeBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        target="reviewer",
        closeout_retry_cooldown_seconds=60.0,
        max_closeout_redeliveries=2,
    )

    # Verify idx_task_inbox_task_kind exists and is used by SQLite.
    plan = " ".join(
        str(r["detail"])
        for r in store._conn.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT COUNT(*) FROM task_inbox WHERE task_id = 'x' AND kind = 'closeout' AND consumed_at IS NULL"
        ).fetchall()
    )
    assert "idx_task_inbox_task_kind" in plan
    assert "SCAN task_inbox" not in plan

    # Seed 36 ineligible suspended closeout tasks (20 exhausted, 8 held, 4 fenced, 4 acknowledged)
    # ahead of 1 eligible task so pagination must advance past the entire ineligible prefix.
    ineligible_ids: list[str] = []
    for i in range(36):
        ti = store.create_task(repo="org/repo", dedup_key=f"inelig:{i}", prompt="p", now=10.0 + i).task
        ineligible_ids.append(ti.id)
        with store._lock:
            store._conn.execute(
                "UPDATE tasks SET status = 'suspended', updated_at = ?, hold_reason = ? WHERE id = ?",
                (20.0 + i, "op_hold" if 20 <= i < 28 else None, ti.id),
            )
            store._conn.commit()
        _seed_closeout(
            store,
            ti.id,
            created_at=15.0 + i,
            acknowledgement='{"status":"acked"}' if i >= 32 else None,
        )
        with store._lock:
            if i < 20:
                for k in range(2):
                    store._conn.execute(
                        "INSERT INTO task_inbox (task_id, kind, sender, body, created_at, consumed_at) "
                        "VALUES (?, 'closeout', 'rel', 'old', ?, ?)",
                        (ti.id, 16.0 + k, 17.0 + k),
                    )
            elif 28 <= i < 32:
                store._conn.execute(
                    "INSERT INTO task_relevance_finalize_first "
                    "(task_id, generation, token, state, phase, reservation_key, supervisor_id, "
                    " updated_at, expires_at, detail) "
                    "VALUES (?, 1, 'tok', 'fenced', 'cold', 'rk', 'sup-1', 20.0, 9999.0, 'fenced')",
                    (ti.id,),
                )
            store._conn.commit()

    # Add 1 eligible suspended closeout task AFTER the 36 ineligible rows.
    t_elig = store.create_task(repo="org/repo", dedup_key="elig:closeout", prompt="p", now=100.0).task
    with store._lock:
        store._conn.execute(
            "UPDATE tasks SET status = 'suspended', updated_at = 110.0 WHERE id = ?",
            (t_elig.id,),
        )
        store._conn.commit()
    _seed_closeout(store, t_elig.id, created_at=105.0)

    rep = sup.run_cycle(now=500.0)
    assert rep.rearmed_closeouts == [t_elig.id]
    for iid in ineligible_ids:
        assert store.get_task(iid).status is TaskStatusV2.SUSPENDED  # type: ignore[union-attr]
    store.close()


def test_flush_deferred_core_v2_closeout_reads_task_relevance_key(tmp_path: Path) -> None:
    store = TaskStoreV2(tmp_path / "tasks.db")
    t = store.create_task(repo="org/repo", dedup_key="pr:held", prompt="p", now=10.0).task
    _seed_closeout(store, t.id, reason="The authoritative PR is merged", obs_ref="gitea-pr:org/repo#99:sha")
    with store._lock:
        inbox_id = flush_deferred_core_v2_closeout(store._conn, t.id, ts=50.0)
        store._conn.commit()
        assert inbox_id is not None
        row = store._conn.execute("SELECT body FROM task_inbox WHERE id = ?", (inbox_id,)).fetchone()
        assert row is not None
        assert "The authoritative PR is merged" in row["body"]
        assert "gitea-pr:org/repo#99:sha" in row["body"]
    store.close()
