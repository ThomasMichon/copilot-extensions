"""Tests for retained-inbox long-poll wakeup and read-first idle fast paths."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import threading
import time
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from agent_bridge import compatible_inbox
from agent_bridge.db import Database
from agent_bridge.inbox_custody import InboxConsumer
from agent_bridge.live_inbox_wakeup import LiveInboxWakeup
from test_live_inbox_runtime import (
    PREFIX, current, native_enroll, serving as serving,
)
from test_loop_governance_custody import installation as installation

Serving = tuple[FastAPI, TestClient, Database, InboxConsumer]


def test_wakeup_immediate_lost_race_and_notify_all() -> None:
    wakeup = LiveInboxWakeup()

    async def _run() -> None:
        # 1. Notify between snapshot() and wait() never loses the wakeup.
        seq = wakeup.snapshot("s1")
        wakeup.notify("s1")
        t0 = time.monotonic()
        assert await wakeup.wait("s1", since=seq, timeout=2.0) is True
        assert time.monotonic() - t0 < 0.2

        # 2. Concurrent notify from another thread wakes wait() immediately.
        seq2 = wakeup.snapshot("s1")
        timer = threading.Timer(0.05, wakeup.notify, args=("s1",))
        timer.start()
        try:
            t1 = time.monotonic()
            assert await wakeup.wait("s1", since=seq2, timeout=2.0) is True
            assert time.monotonic() - t1 < 0.5
        finally:
            timer.cancel()

        # 3. Timeout returns False cleanly.
        seq3 = wakeup.snapshot("s1")
        assert await wakeup.wait("s1", since=seq3, timeout=0.03) is False

        # 4. notify_all() wakes all sessions and prevents further blocking until reopen().
        seq4 = wakeup.snapshot("s2")
        timer2 = threading.Timer(0.05, wakeup.notify_all)
        timer2.start()
        try:
            assert await wakeup.wait("s2", since=seq4, timeout=2.0) is True
        finally:
            timer2.cancel()
        assert wakeup.snapshot("s2") == -1
        wakeup.reopen()
        assert wakeup.snapshot("s2") >= 0

    asyncio.run(_run())


def test_idle_controls_and_compatible_poll_avoid_write_transactions(
    serving: Serving, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _app, client, db, consumer = serving
    native_enroll(client, replace(consumer, message_base=1))

    write_tx_calls = 0
    orig_rt = db._runtime_transaction

    def spy_rt(*, write: bool, **kw: Any) -> Any:
        nonlocal write_tx_calls
        if write:
            write_tx_calls += 1
        return orig_rt(write=write, **kw)

    monkeypatch.setattr(db, "_runtime_transaction", spy_rt)

    # Idle compatible_inbox.poll must stay strictly read-only.
    rows = compatible_inbox.poll(
        db, replace(consumer, message_base=1), now=time.time(), limit=1, native_only=False,
    )
    assert rows == []
    assert write_tx_calls == 0

    # Idle claim_live_controls must not acquire _write_lock.
    lock_entered = False
    orig_lock = db._write_lock

    class _SpyLock:
        def __enter__(self) -> bool:
            nonlocal lock_entered
            lock_entered = True
            return orig_lock.__enter__()

        def __exit__(self, *a: Any) -> Any:
            return orig_lock.__exit__(*a)

    monkeypatch.setattr(db, "_write_lock", _SpyLock())
    assert db.claim_live_controls(consumer.session_id, time.time(), 60.0, readiness_only=True) == []
    assert lock_entered is False

    # Once a readiness control exists, claim_live_controls still claims it normally.
    db.enqueue_live_message(
        consumer.session_id, "bridge", "{}", time.time(), kind="control:plugin-readiness",
    )
    claimed = db.claim_live_controls(consumer.session_id, time.time(), 60.0, readiness_only=True)
    assert len(claimed) == 1
    assert lock_entered is True


def test_long_poll_wakes_on_message_and_readiness_control_and_preserves_wire_compat(
    serving: Serving,
) -> None:
    app, client, db, consumer = serving
    body = current(native_enroll(client, replace(consumer, message_base=1)))

    # 1. /health advertises retained_inbox_long_poll capability.
    health = client.get("/health").json()
    assert health["capabilities"]["retained_inbox_long_poll"] == 1

    # 2. Legacy poll without wait_ms omits readiness_controls_pending.
    legacy = client.post(PREFIX + "/poll", json={**body, "limit": 1}).json()
    assert legacy["messages"] == []
    assert "readiness_controls_pending" not in legacy

    # 3. Poll with wait_ms=0 includes readiness_controls_pending: False.
    hinted = client.post(PREFIX + "/poll", json={**body, "limit": 1, "wait_ms": 0}).json()
    assert hinted["messages"] == []
    assert hinted["readiness_controls_pending"] is False

    # 4. Async long-poll wakes immediately (< 1.5s vs 5s wait_ms) when a message is enqueued.
    async def _test_async() -> None:
        transport = httpx.ASGITransport(app=app)
        headers = dict(client.headers)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1", headers=headers) as ac:
            async def _enqueue_msg() -> None:
                await asyncio.sleep(0.05)
                db.enqueue_live_message(consumer.session_id, "peer", "wake-me", time.time())

            t0 = time.monotonic()
            task = asyncio.create_task(_enqueue_msg())
            resp = await ac.post(PREFIX + "/poll", json={**body, "limit": 1, "wait_ms": 5_000})
            await task
            assert resp.status_code == 200
            data = resp.json()
            assert len(data["messages"]) == 1
            assert data["messages"][0]["body"] == "wake-me"
            assert data["readiness_controls_pending"] is False
            assert time.monotonic() - t0 < 1.5

            # Consume/settle first message so next poll is idle again, then enqueue readiness control.
            db.execute_write(
                "UPDATE live_messages SET consumed_at=?, delivered_at=? WHERE id=?",
                (time.time(), time.time(), data["messages"][0]["id"]),
            )

            async def _enqueue_readiness() -> None:
                await asyncio.sleep(0.05)
                db.enqueue_live_message(
                    consumer.session_id, "bridge", "{}", time.time(), kind="control:plugin-readiness",
                )

            t1 = time.monotonic()
            task2 = asyncio.create_task(_enqueue_readiness())
            resp2 = await ac.post(PREFIX + "/poll", json={**body, "limit": 1, "wait_ms": 5_000})
            await task2
            assert resp2.status_code == 200
            data2 = resp2.json()
            assert data2["messages"] == []
            assert data2["readiness_controls_pending"] is True
            assert time.monotonic() - t1 < 1.5

            # 5. Rejected /drain validation must NOT close live_inbox_wakeup; real drain-gate transitions do.
            bad_drain = await ac.post("/api/v1/drain", content=b"{invalid json")
            assert bad_drain.status_code == 422
            assert db.live_inbox_wakeup.snapshot(consumer.session_id) >= 0

            from agent_bridge.session_manager import SessionManager

            real_mgr = SessionManager(db)
            real_mgr.set_draining(True, reason="test-drain", source="test")
            assert db.live_inbox_wakeup.snapshot(consumer.session_id) == -1
            real_mgr.set_draining(False, source="test-undrain")
            assert db.live_inbox_wakeup.snapshot(consumer.session_id) >= 0
            real_mgr.set_private_draining(True)
            assert db.live_inbox_wakeup.snapshot(consumer.session_id) == -1
            real_mgr.set_private_draining(False)
            assert db.live_inbox_wakeup.snapshot(consumer.session_id) >= 0

    asyncio.run(_test_async())
