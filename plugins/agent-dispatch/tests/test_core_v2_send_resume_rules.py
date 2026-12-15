"""Focused tests for Rule 3: agent-dispatch reactive resume-wait-send on 409 stopped/stopping."""

from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from agent_dispatch.core_v2.bridge_adapter import HttpKeyedBridgeClient
from agent_dispatch.core_v2.models import (
    BridgeAdapterError,
    BridgeSessionResumeRequiredError,
    TaskStatusV2,
)
from agent_dispatch.core_v2.store import TaskStoreV2
from agent_dispatch.core_v2.supervisor import SupervisorV2
from agent_dispatch.core_v2.supervisor_types import BridgeSessionRef, BridgeSessionStatus


class _FakeHTTPResponse:
    def __init__(self, status: int, payload: Any) -> None:
        self.status = status
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def close(self) -> None:
        return None


def _http_error(code: int, payload: Any) -> urllib.error.HTTPError:
    raw = json.dumps(payload).encode("utf-8")
    return urllib.error.HTTPError(
        url="http://bridge/api/v1/sessions/s-1/messages",
        code=code,
        msg="Conflict",
        hdrs=None,  # type: ignore[arg-type]
        fp=io.BytesIO(raw),
    )


@pytest.mark.parametrize(
    ("path_kind", "detail", "expected_state"),
    [
        ("messages", {"code": "session_stopped", "requires_resume": True, "status": "stopped"}, "stopped"),
        ("messages", {"code": "session_stopping", "requires_resume": True, "status": "stopping"}, "stopping"),
        ("turns", "session_stopped: Session s-1 is stopped; resume it first", "stopped"),
        ("turns", "session_stopping: Session s-1 is stopping; resume it first", "stopping"),
        ("turns", "session_not_running: Session s-1 has no running client", "disconnected"),
    ],
)
def test_http_bridge_client_classifies_resume_required_409(
    path_kind: str,
    detail: Any,
    expected_state: str,
) -> None:
    def opener(req: Any, _timeout: float) -> Any:
        if req.full_url.endswith("/health"):
            return _FakeHTTPResponse(
                200,
                {"protocol_version": 34, "min_protocol_version": 1, "capabilities": {"durable_managed_messages": 1}},
            )
        raise _http_error(409, {"detail": detail})

    client = HttpKeyedBridgeClient(base_url="http://bridge", token="tok", http_opener=opener)
    with pytest.raises(BridgeSessionResumeRequiredError) as exc_info:
        if path_kind == "messages":
            client.submit_prompt("s-1", "hello", idempotency_key="k-1")
        else:
            client.submit_prompt("s-1", "hello", queue=True)
    assert exc_info.value.state == expected_state


def test_http_bridge_client_keeps_other_409_as_generic_adapter_error() -> None:
    def opener(req: Any, _timeout: float) -> Any:
        if req.full_url.endswith("/health"):
            return _FakeHTTPResponse(
                200,
                {"protocol_version": 34, "min_protocol_version": 1, "capabilities": {"durable_managed_messages": 1}},
            )
        raise _http_error(409, {"detail": {"code": "managed_message_key_conflict"}})

    client = HttpKeyedBridgeClient(base_url="http://bridge", token="tok", http_opener=opener)
    with pytest.raises(BridgeAdapterError) as exc_info:
        client.submit_prompt("s-1", "hello", idempotency_key="k-1")
    assert not isinstance(exc_info.value, BridgeSessionResumeRequiredError)


def test_http_bridge_client_resume_parses_queued_202() -> None:
    def opener(req: Any, _timeout: float) -> Any:
        assert req.full_url.endswith("/api/v1/sessions/s-1/resume")
        return _FakeHTTPResponse(
            202,
            {"session_id": "s-1", "status": "idle", "stopping": True, "resume_queued": True},
        )

    client = HttpKeyedBridgeClient(base_url="http://bridge", token="tok", http_opener=opener)
    ref = client.resume_session("s-1")
    assert ref.session_id == "s-1"
    assert ref.resume_queued is True
    assert ref.state == "stopping"


def test_http_bridge_client_mixed_version_stopping_and_legacy_compat() -> None:
    # Direction 1 (new Bridge + new Dispatch): additive stopping=True projects state="stopping",
    # while raw status stays "idle" (in older supervisors' _LIVE_SESSION_STATES).
    new_bridge_payload = {"session_id": "s-new", "status": "idle", "stopping": True}
    old_supervisor_live_states = frozenset({"created", "starting", "idle", "running", "disconnected"})
    assert new_bridge_payload["status"] in old_supervisor_live_states

    new_client = HttpKeyedBridgeClient(
        base_url="http://bridge",
        token="tok",
        http_opener=lambda _req, _t: _FakeHTTPResponse(200, new_bridge_payload),
    )
    st_new = new_client.get_session_status("s-new")
    assert st_new is not None and st_new.state == "stopping"

    # Direction 2 (old Bridge without stopping/resume_queued fields + new Dispatch):
    # defaults cleanly to legacy status and resume_queued=False.
    old_bridge_payload = {"session_id": "s-old", "status": "idle"}
    old_client = HttpKeyedBridgeClient(
        base_url="http://bridge",
        token="tok",
        http_opener=lambda _req, _t: _FakeHTTPResponse(200, old_bridge_payload),
    )
    st_old = old_client.get_session_status("s-old")
    assert st_old is not None and st_old.state == "idle"
    ref_old = old_client.resume_session("s-old")
    assert ref_old.session_id == "s-old" and ref_old.resume_queued is False and ref_old.state == "idle"


class _ReactiveBridgeFake:
    """Fake bridge whose send fails with 409 session_stopping, queues resume, transitions to starting, then accepts."""

    def __init__(self, *, initial_send_error_state: str, states_after_resume: list[str]) -> None:
        self._initial_error_state = initial_send_error_state
        self._fail_once = initial_send_error_state
        self._states = list(states_after_resume)
        self.events: list[str] = []
        self.delivered_keys: list[str] = []

    def ensure_session(self, **_kw: Any) -> BridgeSessionRef:
        return BridgeSessionRef(session_id="bs-1")

    def get_session_status(self, bridge_session_id: str) -> BridgeSessionStatus:
        state = self._states.pop(0) if len(self._states) > 1 else self._states[0]
        self.events.append(f"status:{state}")
        return BridgeSessionStatus(session_id=bridge_session_id, state=state, pending_queue_count=0)

    def stop_session(self, bridge_session_id: str, *, dedup_key: str) -> None:
        return None

    def stop_session_by_dedup_key(self, dedup_key: str, *, stop_dedup_key: str) -> bool:
        return True

    def resume_session(
        self,
        bridge_session_id: str,
        *,
        allow_already_active: bool = False,
    ) -> BridgeSessionRef:
        self.events.append(f"resume:allow_active={allow_already_active}")
        if self._initial_error_state == "stopping":
            return BridgeSessionRef(
                session_id=bridge_session_id,
                resume_queued=True,
                state="stopping",
            )
        return BridgeSessionRef(
            session_id=bridge_session_id,
            resume_queued=False,
            state="starting",
        )

    def submit_prompt(
        self,
        bridge_session_id: str,
        prompt: str,
        *,
        queue: bool = True,
        caller_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self.events.append(f"send:{idempotency_key}")
        if self._fail_once:
            state = self._fail_once
            self._fail_once = ""
            raise BridgeSessionResumeRequiredError(f"session is {state}", state=state)
        assert idempotency_key is not None
        self.delivered_keys.append(idempotency_key)
        return {
            "session_id": bridge_session_id,
            "queue_id": 1,
            "idempotency_key": idempotency_key,
            "queued": True,
            "duplicate": False,
            "delivery_state": "queued",
            "turn_index": None,
        }


@pytest.mark.parametrize(
    ("error_state", "status_sequence"),
    [
        ("stopping", ["stopping", "starting"]),
        ("stopped", ["idle"]),
    ],
)
def test_supervisor_reacts_to_failed_send_by_resuming_waiting_and_retrying_same_key(
    tmp_path: Path,
    error_state: str,
    status_sequence: list[str],
) -> None:
    store = TaskStoreV2(tmp_path / "tasks.db")
    try:
        # First status in run_cycle sees "running" (a stop races right before send!).
        bridge = _ReactiveBridgeFake(
            initial_send_error_state=error_state,
            states_after_resume=["running", *status_sequence],
        )
        sup = SupervisorV2(
            store=store,
            bridge=bridge,
            supervisor_id="sup-1",
            repo="owner/repo",
            max_concurrent=2,
            auto_suspend_on_idle=False,
        )

        created = store.create_task(repo="owner/repo", prompt="initial")
        sup.run_cycle(now=100.0)
        bridge.events.clear()
        store.post_inbox(created.task.id, kind="steer", sender="op", body="please continue", now=101.0)

        if error_state == "stopping":
            # Cycle 1: send rejected with 409 session_stopping -> queues Resume and yields
            # IMMEDIATELY without sleeping or recording an error, preserving pending_delivery_key.
            r1 = sup.run_cycle(now=102.0)
            assert r1.delivered_steers == []
            assert r1.errors == []
            mid = store.get_task(created.task.id)
            assert mid is not None and mid.pending_delivery_key is not None
            saved_key = mid.pending_delivery_key
            # Cycle 2: status still "stopping" -> defers again cleanly without blocking or failing.
            r2 = sup.run_cycle(now=103.0)
            assert r2.delivered_steers == []
            assert r2.errors == []
            # Cycle 3: status is now "starting" -> sends cleanly with exact same idempotency_key!
            report = sup.run_cycle(now=104.0)
            assert bridge.delivered_keys == [saved_key]
        else:
            # Immediate STOPPED resume returns state="starting" (resume_queued=False), so
            # send retries right away in the same cycle with exact same idempotency_key!
            report = sup.run_cycle(now=102.0)

        assert report.delivered_steers == [created.task.id]
        assert report.errors == []
        assert len(bridge.delivered_keys) == 1
        key = bridge.delivered_keys[0]
        assert bridge.events.count(f"send:{key}") == 2
        assert "resume:allow_active=False" in bridge.events
        if error_state == "stopping":
            idx_resume = bridge.events.index("resume:allow_active=False")
            idx_starting = bridge.events.index("status:starting", idx_resume)
            idx_second_send = len(bridge.events) - 1 - bridge.events[::-1].index(f"send:{key}")
            assert idx_resume < idx_starting < idx_second_send
        # Inbox entry is consumed and pending delivery cleared.
        refreshed = store.get_task(created.task.id)
        assert refreshed is not None
        assert refreshed.status is TaskStatusV2.STARTED
        assert refreshed.pending_delivery_key is None
        assert store.peek_unconsumed_inbox(created.task.id) == []
    finally:
        store.close()


def test_supervisor_proactive_stopping_state_queues_resume_and_waits_before_sending(
    tmp_path: Path,
) -> None:
    store = TaskStoreV2(tmp_path / "tasks.db")
    try:
        # Session is ALREADY in "stopping" when probed for wake/resume delivery!
        bridge = _ReactiveBridgeFake(
            initial_send_error_state="",
            states_after_resume=["stopping", "stopping", "starting"],
        )

        def _queued_resume(
            bridge_session_id: str,
            *,
            allow_already_active: bool = False,
        ) -> BridgeSessionRef:
            bridge.events.append(f"resume:queued:{allow_already_active}")
            return BridgeSessionRef(
                session_id=bridge_session_id,
                resume_queued=True,
                state="stopping",
            )

        bridge.resume_session = _queued_resume  # type: ignore[method-assign]

        sup = SupervisorV2(
            store=store,
            bridge=bridge,
            supervisor_id="sup-1",
            repo="owner/repo",
            max_concurrent=2,
            auto_suspend_on_idle=False,
        )

        created = store.create_task(repo="owner/repo", prompt="initial", dedup_key="dk-wake-1")
        sup.run_cycle(now=100.0)
        bridge.events.clear()
        started = store.get_task(created.task.id)
        assert started is not None
        store.suspend_task(started.id, "sup-1", reason="wait", expected_attempt=started.attempt, now=101.0)
        store.update_or_wake_task(
            repo="owner/repo",
            dedup_key="dk-wake-1",
            steer_body="wake up now",
            sender="evaluator",
            now=102.0,
        )

        # Cycle 1 & 2: stopping -> queues resume and defers without blocking or counting failure.
        r1 = sup.run_cycle(now=103.0)
        assert r1.resumed_tasks == [] and r1.errors == []
        mid = store.get_task(created.task.id)
        assert mid is not None and mid.failure_count == 0 and mid.pending_delivery_key is not None
        r2 = sup.run_cycle(now=104.0)
        assert r2.resumed_tasks == [] and r2.errors == []
        # Cycle 3: status transitions to "starting" -> delivers cleanly!
        report = sup.run_cycle(now=105.0)

        assert report.resumed_tasks == [created.task.id]
        assert report.errors == []
        assert len(bridge.delivered_keys) == 1
        assert "resume:queued:False" in bridge.events
        assert bridge.events.index("resume:queued:False") < bridge.events.index("status:starting")
        assert bridge.events.index("status:starting") < bridge.events.index(f"send:{bridge.delivered_keys[0]}")
    finally:
        store.close()


def test_supervisor_started_task_in_stopping_state_retains_attachment_and_delivers_steer(
    tmp_path: Path,
) -> None:
    store = TaskStoreV2(tmp_path / "tasks.db")
    try:
        # Probe returns "stopping" on a STARTED task with a pending steer.
        # Supervisor MUST retain the attachment (not detach as lost), queue resume
        # non-blockingly, and deliver on the next cycle once status becomes "starting".
        bridge = _ReactiveBridgeFake(
            initial_send_error_state="",
            states_after_resume=["stopping", "starting"],
        )

        def _queued_resume(
            bridge_session_id: str,
            *,
            allow_already_active: bool = False,
        ) -> BridgeSessionRef:
            bridge.events.append(f"resume:queued:{allow_already_active}")
            return BridgeSessionRef(
                session_id=bridge_session_id,
                resume_queued=True,
                state="stopping",
            )

        bridge.resume_session = _queued_resume  # type: ignore[method-assign]

        sup = SupervisorV2(
            store=store,
            bridge=bridge,
            supervisor_id="sup-1",
            repo="owner/repo",
            max_concurrent=2,
            auto_suspend_on_idle=False,
        )

        created = store.create_task(repo="owner/repo", prompt="initial")
        sup.run_cycle(now=100.0)
        bridge.events.clear()
        store.post_inbox(
            created.task.id, kind="steer", sender="op", body="steer while stopping", now=101.0
        )

        # Cycle 1: stopping -> retains attachment, queues resume, yields without blocking or error.
        r1 = sup.run_cycle(now=102.0)
        assert r1.requeued_lost_sessions == []
        assert r1.delivered_steers == []
        assert r1.errors == []
        # Cycle 2: starting -> delivers persisted steer cleanly!
        report = sup.run_cycle(now=103.0)

        assert report.requeued_lost_sessions == []
        assert report.delivered_steers == [created.task.id]
        assert report.errors == []
        assert len(bridge.delivered_keys) == 1
        att = store.active_attachment(created.task.id)
        assert att is not None and att.bridge_session_id == "bs-1"
        assert store.peek_unconsumed_inbox(created.task.id) == []
    finally:
        store.close()
