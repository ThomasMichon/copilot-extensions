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

    def park_session(self, bridge_session_id: str, *, dedup_key: str, if_quiescent: bool = False) -> None:
        _ = (dedup_key, if_quiescent)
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
    bridge.sessions[att.bridge_session_id] = "idle"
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
                        "INSERT INTO task_events (task_id, ts, from_status, to_status, worker, note) "
                        "VALUES (?, ?, 'suspended', 'queued', 'sup-1', ?)",
                        (ti.id, 16.0 + k, f"closeout_rearmed:attempt={k + 1}"),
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


def test_closeout_redelivery_budget_excludes_initial_delivery_and_bypasses_pause_for_started_worker(
        tmp_path: Path,
) -> None:
        """max_closeout_redeliveries=1 permits one recovery redelivery after the initial delivery,
        and attached started workers still re-arm closeout while the lane is paused or admission-closed."""
        store = TaskStoreV2(tmp_path / "tasks.db")
        bridge = _CloseoutFakeBridge()
        paused_flag = [False]
        admit_flag = [True]
        sup = SupervisorV2(
            store=store,
            bridge=bridge,
            supervisor_id="sup-1",
            repo="org/repo",
            target="reviewer",
            auto_suspend_on_idle=True,
            idle_suspend_grace_seconds=5.0,
            paused=lambda: paused_flag[0],
            task_admission_check=lambda _t: admit_flag[0],
            closeout_retry_cooldown_seconds=60.0,
            max_closeout_redeliveries=1,
        )
        t = store.create_task(repo="org/repo", dedup_key="pr:paused", prompt="review", now=100.0).task
        sup.run_cycle(now=100.0)
        att = store.active_attachment(t.id)
        assert att is not None

        # Seed initial closeout delivery (NOT a recovery re-arm).
        _seed_closeout(store, t.id, created_at=120.0)
        with store._lock:
            store._conn.execute(
                "INSERT INTO task_inbox (task_id, kind, sender, body, created_at, consumed_at, consumed_by) "
                "VALUES (?, 'closeout', 'rel', 'initial', 120.0, 125.0, 'sup-1')",
                (t.id,),
            )
            store._conn.commit()

        # Pause lane AND close new-work admission while the worker goes idle past cooldown.
        paused_flag[0] = True
        admit_flag[0] = False
        bridge.sessions[att.bridge_session_id] = "idle"
        r1 = sup.run_cycle(now=200.0)
        assert r1.rearmed_closeouts == [t.id]
        assert r1.auto_suspended == []
        # Next cycle delivers closeout-only inbox even while paused, without auto-suspending!
        r2 = sup.run_cycle(now=205.0)
        assert r2.delivered_steers == [t.id]
        assert r2.auto_suspended == []

        # Once the 1 recovery redelivery budget is spent, going idle again lets auto-suspend release the slot.
        bridge.sessions[att.bridge_session_id] = "idle"
        r3 = sup.run_cycle(now=400.0)
        assert r3.rearmed_closeouts == []
        assert r3.auto_suspended == [t.id]
        store.close()


def test_legacy_reservation_prefix_does_not_starve_and_empty_closeouts_never_scan_tasks(
        tmp_path: Path,
) -> None:
        """Active legacy spawn_reservations on core_v2_managed=1 rows never starve later closeouts,
        and candidate selection drives from task_relevance_closeouts without scanning tasks or sorting."""
        store = TaskStoreV2(tmp_path / "tasks.db")
        with store._lock:
            _ensure_relevance_tables(store._conn)
            store._conn.execute(
                "CREATE TABLE IF NOT EXISTS spawn_reservations ("
                "task_id TEXT NOT NULL, state TEXT NOT NULL, native_release_pending INTEGER DEFAULT 0)"
            )
            # Verify query plan drives from task_relevance_closeouts PK without SCAN tasks or temp sort.
            plan = " ".join(
                str(r["detail"])
                for r in store._conn.execute(
                    "EXPLAIN QUERY PLAN "
                    "SELECT c.task_id FROM task_relevance_closeouts c "
                    "CROSS JOIN tasks ON tasks.id = c.task_id "
                    "WHERE c.acknowledgement IS NULL AND c.task_id > '' AND tasks.status = 'suspended' "
                    "ORDER BY c.task_id ASC LIMIT 64"
                ).fetchall()
            )
            assert "SCAN tasks" not in plan
            assert "USE TEMP B-TREE" not in plan

        bridge = _CloseoutFakeBridge()
        sup = SupervisorV2(
            store=store,
            bridge=bridge,
            supervisor_id="sup-1",
            repo="org/repo",
            target="reviewer",
            closeout_retry_cooldown_seconds=60.0,
        )

        # Empty closeouts table with suspended backlog -> fast no-op.
        t_plain = store.create_task(repo="org/repo", dedup_key="pr:plain", prompt="p", now=10.0).task
        with store._lock:
            store._conn.execute("UPDATE tasks SET status='suspended', updated_at=10.0 WHERE id=?", (t_plain.id,))
            store._conn.commit()
        assert sup.run_cycle(now=500.0).rearmed_closeouts == []

        # Create 10 older core_v2_managed=1 rows with active legacy spawn_reservations ahead of 1 eligible task.
        legacy_ids: list[str] = []
        for i in range(10):
            tid = f"000-legacy-{i:02d}"
            legacy_ids.append(tid)
            with store._lock:
                store._conn.execute(
                    "INSERT INTO tasks (id, repo, dedup_key, status, prompt, payload, core_v2_managed, "
                    " created_at, updated_at) VALUES (?, 'org/repo', ?, 'suspended', 'p', '{}', 1, 10.0, 10.0)",
                    (tid, f"pr:leg:{i}"),
                )
                store._conn.execute(
                    "INSERT INTO spawn_reservations (task_id, state, native_release_pending) "
                    "VALUES (?, 'cold', 0)",
                    (tid,),
                )
                store._conn.commit()
            _seed_closeout(store, tid, created_at=10.0)

        elig_id = "zzz-eligible-01"
        with store._lock:
            store._conn.execute(
                "INSERT INTO tasks (id, repo, dedup_key, status, prompt, payload, core_v2_managed, "
                " created_at, updated_at) VALUES (?, 'org/repo', 'pr:elig', 'suspended', 'p', '{}', 1, 20.0, 20.0)",
                (elig_id,),
            )
            store._conn.commit()
        _seed_closeout(store, elig_id, created_at=20.0)

        rep = sup.run_cycle(now=500.0)
        assert rep.rearmed_closeouts == [elig_id]
        for lid in legacy_ids:
            assert store.get_task(lid).status is TaskStatusV2.SUSPENDED  # type: ignore[union-attr]
        store.close()


def test_multipage_other_machine_and_acknowledged_history_advances_cursor_to_eligible_task(
    tmp_path: Path,
) -> None:
    """140 other-machine/acknowledged closeouts across 3 raw 64-row pages must advance the
    cursor across cycles without resetting, waking the eligible local task on page 3."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    with store._lock:
        _ensure_relevance_tables(store._conn)
        for i in range(140):
            tid = f"000-skip-{i:04d}"
            acked = '{"ok":true}' if i < 10 else None
            store._conn.execute(
                "INSERT INTO tasks (id, repo, dedup_key, status, prompt, payload, target_machine, "
                " core_v2_managed, created_at, updated_at) "
                "VALUES (?, 'org/repo', ?, 'suspended', 'p', '{}', 'other-host', 1, 10.0, 10.0)",
                (tid, f"pr:skip:{i}"),
            )
            store._conn.execute(
                "INSERT INTO task_relevance_closeouts "
                "(task_id, request_id, generation, owner, owner_session_id, steer_id, created_at, acknowledgement) "
                "VALUES (?, ?, 1, 'sup-other', 'v2-o', 0, 10.0, ?)",
                (tid, f"req-{tid}", acked),
            )
        elig_id = "zzz-local-elig"
        store._conn.execute(
            "INSERT INTO tasks (id, repo, dedup_key, status, prompt, payload, target_machine, "
            " core_v2_managed, created_at, updated_at) "
            "VALUES (?, 'org/repo', 'pr:local', 'suspended', 'p', '{}', 'local-host', 1, 20.0, 20.0)",
            (elig_id,),
        )
        store._conn.commit()
    _seed_closeout(store, elig_id, created_at=20.0)

    bridge = _CloseoutFakeBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-local",
        repo="org/repo",
        target="reviewer",
        machine="local-host",
        closeout_retry_cooldown_seconds=60.0,
    )
    # Page 1 (rows 0..63) and page 2 (rows 64..127) advance the cursor without resetting;
    # page 3 (rows 128..140) reaches and wakes zzz-local-elig!
    r1 = sup.run_cycle(now=500.0)
    assert r1.rearmed_closeouts == []
    assert sup._closeout_scan_cursor == "000-skip-0063"
    r2 = sup.run_cycle(now=505.0)
    assert r2.rearmed_closeouts == []
    assert sup._closeout_scan_cursor == "000-skip-0127"
    r3 = sup.run_cycle(now=510.0)
    assert r3.rearmed_closeouts == [elig_id]
    store.close()


def test_suspended_stalled_closeout_rearms_owned_task_after_reject_label_restart_and_skips_unrelated(
    tmp_path: Path,
) -> None:
    """After restart adds ``reject_labels``, suspended closeout recovery must still re-arm the
    supervisor's own previously owned task while skipping another supervisor's rejected task."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _CloseoutFakeBridge()

    sup_own = SupervisorV2(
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
    sup_other = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-other",
        repo="org/repo",
        target="reviewer",
        auto_suspend_on_idle=True,
        closeout_retry_cooldown_seconds=120.0,
        max_closeout_redeliveries=3,
        cli_authority_flag="--local",
    )

    t_own = store.create_task(
        repo="org/repo", dedup_key="pr:own", prompt="own", labels=["recipe:reviewer"], now=100.0
    ).task
    sup_own.run_cycle(now=100.0)
    att_own = store.active_attachment(t_own.id)
    assert att_own is not None
    bridge.sessions[att_own.bridge_session_id] = "idle"
    store.suspend_task(t_own.id, "sup-1", reason="idle_turn", now=150.0)
    sup_own.run_cycle(now=155.0)

    t_other = store.create_task(
        repo="org/repo", dedup_key="pr:other", prompt="other", labels=["recipe:reviewer"], now=160.0
    ).task
    sup_other.run_cycle(now=160.0)
    att_other = store.active_attachment(t_other.id)
    assert att_other is not None
    bridge.sessions[att_other.bridge_session_id] = "idle"
    store.suspend_task(t_other.id, "sup-other", reason="idle_turn", now=170.0)
    sup_other.run_cycle(now=175.0)

    for tid, owner_name in ((t_own.id, "sup-1"), (t_other.id, "sup-other")):
        _seed_closeout(store, tid, created_at=180.0)
        with store._lock:
            store._conn.execute(
                "INSERT INTO task_inbox (task_id, kind, sender, body, created_at, consumed_at, consumed_by) "
                "VALUES (?, 'closeout', 'registration:review-source', 'consumed closeout', 180.0, 185.0, ?)",
                (tid, owner_name),
            )
            store._conn.commit()

    # Restart sup-1 with reject_labels=["recipe:reviewer"]: must re-arm & resume t_own, never t_other!
    sup_restarted = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        target="reviewer",
        reject_labels=["recipe:reviewer"],
        auto_suspend_on_idle=True,
        closeout_retry_cooldown_seconds=120.0,
        max_closeout_redeliveries=3,
        cli_authority_flag="--local",
    )
    rep = sup_restarted.run_cycle(now=400.0)
    assert rep.rearmed_closeouts == [t_own.id]
    assert rep.resumed_tasks == [t_own.id]
    own_after = store.get_task(t_own.id)
    other_after = store.get_task(t_other.id)
    assert own_after is not None and own_after.status is TaskStatusV2.STARTED
    assert other_after is not None and other_after.status is TaskStatusV2.SUSPENDED
    store.close()
