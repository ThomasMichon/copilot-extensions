from __future__ import annotations

import asyncio
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from test_gateway_receiver import fixture, reached

from agent_ssh import gateway_receiver as receiver
from agent_ssh import gateway_sshd
from agent_ssh import session_admission as admission
from agent_ssh.session_admission import (
    AdmissionDenied,
    AdmissionStalled,
    BoundedAdmissionReader,
    InteractiveSession,
    SessionIdentity,
    WTSInteractiveSessionGate,
    qualifies,
)


def _identity(**overrides: Any) -> SessionIdentity:
    base: dict[str, Any] = {
        "user": r"DOMAIN\person",
        "sid": "S-1-5-21-100-200-300-1001",
        "session": 2,
        "authentication_id": "0:12345",
        "elevated": False,
        "interactive": True,
    }
    base.update(overrides)
    return SessionIdentity(**base)


def test_qualifies_accepts_unique_active_enrolled_interactive_session() -> None:
    enrolled = _identity()
    active = [InteractiveSession(2, enrolled.sid, "active")]
    assert qualifies(enrolled, enrolled, active)
    # Disconnected non-enrolled sessions do not disqualify a unique active enrolled session.
    disconnected = InteractiveSession(3, "S-1-5-21-9", "disconnected")
    assert qualifies(enrolled, enrolled, [*active, disconnected])


@pytest.mark.parametrize("current_patch,sessions", [
    ({"elevated": True}, [InteractiveSession(2, "S-1-5-21-100-200-300-1001", "active")]),
    ({"interactive": False}, [InteractiveSession(2, "S-1-5-21-100-200-300-1001", "active")]),
    ({"session": 0}, [InteractiveSession(0, "S-1-5-21-100-200-300-1001", "active")]),
    ({"sid": "S-1-5-18"}, [InteractiveSession(2, "S-1-5-18", "active")]),
    (
        {"authentication_id": "0:99999"},
        [InteractiveSession(2, "S-1-5-21-100-200-300-1001", "active")],
    ),
    ({}, []),
    ({}, [InteractiveSession(2, "S-1-5-21-100-200-300-1001", "disconnected")]),
    ({}, [
        InteractiveSession(2, "S-1-5-21-100-200-300-1001", "active"),
        InteractiveSession(3, "S-1-5-21-999", "active"),
    ]),
    ({}, [
        InteractiveSession(2, "S-1-5-21-100-200-300-1001", "active"),
        InteractiveSession(3, "", "active"),
    ]),
])
def test_qualifies_rejects_non_qualifying_or_ambiguous_sessions(
    current_patch: dict[str, Any],
    sessions: list[InteractiveSession],
) -> None:
    enrolled = _identity()
    current = _identity(**current_patch)
    assert not qualifies(enrolled, current, sessions)


def test_bounded_admission_reader_prevents_thread_growth_and_escalates_on_stall() -> None:
    release = threading.Event()
    calls = 0

    def stuck_query() -> tuple[SessionIdentity, list[InteractiveSession]]:
        nonlocal calls
        calls += 1
        release.wait(5)
        enrolled = _identity()
        return enrolled, [InteractiveSession(2, enrolled.sid, "active")]

    reader = BoundedAdmissionReader(stuck_query, query_timeout=0.03, stall_timeout=0.30)
    try:
        with pytest.raises(AdmissionDenied, match="deadline"):
            reader.read()
        with pytest.raises(AdmissionDenied, match="unresolved"):
            reader.read()
        assert calls == 1
        assert reader.pending_age() > 0
        time.sleep(0.32)
        with pytest.raises(AdmissionStalled, match="stalled"):
            reader.read()
        assert calls == 1
    finally:
        release.set()


def test_wts_gate_captures_enrolled_identity_and_denies_disconnect_and_errors() -> None:
    enrolled = _identity()
    state: dict[str, Any] = {
        "current": enrolled,
        "sessions": [InteractiveSession(2, enrolled.sid, "active")],
        "fail": False,
    }

    def fake_query() -> tuple[SessionIdentity, list[InteractiveSession]]:
        if state["fail"]:
            raise OSError("wts unavailable")
        return state["current"], list(state["sessions"])

    gate = WTSInteractiveSessionGate(query=fake_query)
    gate.check()
    assert gate.enrolled == enrolled

    # Disconnect revokes access.
    state["sessions"] = []
    with pytest.raises(AdmissionDenied, match="WTSActive"):
        gate.check()

    # Query error fails closed.
    state["fail"] = True
    with pytest.raises(AdmissionDenied, match="wts unavailable"):
        gate.check()

    # Reconnect of the same enrolled interactive session restores access.
    state["fail"] = False
    state["sessions"] = [InteractiveSession(2, enrolled.sid, "active")]
    gate.check()


def test_native_receiver_revokes_on_denial_and_readmits_on_reconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    admitted_flag = False
    checks = 0

    class ToggleGate:
        def check(self) -> None:
            nonlocal checks
            checks += 1
            if not admitted_flag:
                raise AdmissionDenied("session disconnected")

    selected = fixture(
        tmp_path, monkeypatch,
        admission_gate=ToggleGate(),
        admission_interval=0.01,
    )

    async def exercise() -> None:
        nonlocal admitted_flag
        stop = asyncio.Event()
        running = asyncio.create_task(selected.owner.run(stop))
        try:
            # 1. Initially denied: neither listener nor forward starts.
            await reached(lambda: checks >= 3)
            assert not selected.owner.admitted
            assert selected.owner.last_denial_reason == "session disconnected"
            assert not selected.owner.started.is_set()
            assert selected.events == []

            # 2. User becomes active: listener and reverse forward start.
            admitted_flag = True
            await reached(lambda: selected.owner.started.is_set())
            assert selected.owner.admitted
            assert selected.owner.last_denial_reason is None
            assert selected.events[:2] == ["listener-start", "forward-start"]

            # 3. Disconnect: listener Job closes BEFORE awaiting forward cleanup.
            admitted_flag = False
            await reached(lambda: "forward-stop" in selected.events)
            assert not selected.owner.admitted
            assert not selected.owner.started.is_set()
            close_idx = selected.events.index("listener-close")
            stop_idx = selected.events.index("forward-stop")
            assert close_idx < stop_idx

            # 4. Re-login: receiver cleanly restarts listener and forward.
            admitted_flag = True
            await reached(lambda: selected.events.count("forward-start") >= 2)
            assert selected.owner.started.is_set()
            assert selected.owner.admitted
        finally:
            stop.set()
            await running

    asyncio.run(exercise())


def test_native_receiver_propagates_admission_stalled_after_revoking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stalled = False

    class StallingGate:
        def check(self) -> None:
            if stalled:
                raise AdmissionStalled("native WTS query stalled")

    selected = fixture(
        tmp_path, monkeypatch,
        admission_gate=StallingGate(),
        admission_interval=0.01,
    )

    async def exercise() -> None:
        nonlocal stalled
        stop = asyncio.Event()
        running = asyncio.create_task(selected.owner.run(stop))
        await reached(lambda: selected.owner.started.is_set())
        stalled = True
        with pytest.raises(AdmissionStalled, match="stalled"):
            await running
        assert "forward-stop" in selected.events
        assert "listener-close" in selected.events
        assert not selected.owner.running

    asyncio.run(exercise())


def test_native_receiver_stop_during_blocked_denial_cleanup_does_not_hang_or_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    admitted_flag = True

    class ToggleGate:
        def check(self) -> None:
            if not admitted_flag:
                raise AdmissionDenied("disconnected")

    selected = fixture(
        tmp_path, monkeypatch,
        admission_gate=ToggleGate(),
        admission_interval=0.01,
    )
    in_stop = asyncio.Event()
    release_stop = asyncio.Event()
    original_stop = selected.owner.forward.stop

    async def slow_stop() -> None:
        in_stop.set()
        await release_stop.wait()
        await original_stop()

    selected.owner.forward.stop = slow_stop

    async def exercise() -> None:
        nonlocal admitted_flag
        stop = asyncio.Event()
        running = asyncio.create_task(selected.owner.run(stop))
        await reached(lambda: selected.owner.started.is_set())
        admitted_flag = False
        await asyncio.wait_for(in_stop.wait(), 3)
        # Listener Job MUST already be closed before forward.stop() finishes.
        assert "listener-close" in selected.events
        # Re-enable admission AND request stop while denial cleanup is blocked.
        admitted_flag = True
        stop.set()
        await asyncio.sleep(0.03)
        release_stop.set()
        await asyncio.wait_for(running, 3)
        assert not selected.owner.running
        assert selected.events.count("listener-start") == 1
        assert selected.events.count("forward-start") == 1
        assert "listener-close" in selected.events

    asyncio.run(exercise())


def test_native_receiver_revokes_during_blocked_membership_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    admitted_flag = True
    in_refresh = asyncio.Event()
    release_refresh = asyncio.Event()
    calls = 0

    class ToggleGate:
        def check(self) -> None:
            if not admitted_flag:
                raise AdmissionDenied("disconnected during refresh")

    selected = fixture(
        tmp_path, monkeypatch,
        admission_gate=ToggleGate(),
        admission_interval=0.01,
    )
    base_observe = selected.owner.observe

    async def blocking_observe() -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            in_refresh.set()
            await release_refresh.wait()
        return await base_observe()

    selected.owner.observe = blocking_observe

    async def exercise() -> None:
        nonlocal admitted_flag
        stop = asyncio.Event()
        running = asyncio.create_task(selected.owner.run(stop))
        try:
            await asyncio.wait_for(in_refresh.wait(), 3)
            admitted_flag = False
            await reached(lambda: "listener-close" in selected.events)
            assert not selected.owner.admitted
            assert not selected.owner.started.is_set()
            # Re-admission still recovers cleanly after the interrupted refresh.
            admitted_flag = True
            await reached(lambda: selected.events.count("forward-start") >= 2)
        finally:
            release_refresh.set()
            stop.set()
            await asyncio.wait_for(running, 3)

    asyncio.run(exercise())


def test_native_receiver_revokes_during_blocked_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    admitted_flag = True
    in_prepare = threading.Event()
    cancelled_seen = threading.Event()

    class ToggleGate:
        def check(self) -> None:
            if not admitted_flag:
                raise AdmissionDenied("disconnected during preparation")

    selected = fixture(
        tmp_path, monkeypatch,
        admission_gate=ToggleGate(),
        admission_interval=0.01,
    )

    def blocking_prepare(_cfg: Any, _update: Any, *, preparation: Any = None) -> None:
        in_prepare.set()
        assert preparation is not None
        if preparation.cancelled.wait(5):
            cancelled_seen.set()
            raise gateway_sshd.PreparationCancelled("cancelled")

    monkeypatch.setattr(gateway_sshd, "prepare_update", blocking_prepare)

    async def exercise() -> None:
        nonlocal admitted_flag
        stop = asyncio.Event()
        running = asyncio.create_task(selected.owner.run(stop))
        try:
            await reached(in_prepare.is_set)
            admitted_flag = False
            await reached(lambda: "listener-close" in selected.events)
            assert cancelled_seen.is_set()
            assert not selected.owner.admitted
        finally:
            stop.set()
            await asyncio.wait_for(running, 3)

    asyncio.run(exercise())


def test_native_receiver_revokes_during_blocked_forward_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    admitted_flag = True
    in_forward_start = asyncio.Event()

    class ToggleGate:
        def check(self) -> None:
            if not admitted_flag:
                raise AdmissionDenied("disconnected during forward start")

    selected = fixture(
        tmp_path, monkeypatch,
        admission_gate=ToggleGate(),
        admission_interval=0.01,
    )

    async def blocked_start() -> None:
        in_forward_start.set()
        await asyncio.sleep(30)

    selected.owner.forward.start = blocked_start

    async def exercise() -> None:
        nonlocal admitted_flag
        stop = asyncio.Event()
        running = asyncio.create_task(selected.owner.run(stop))
        try:
            await asyncio.wait_for(in_forward_start.wait(), 3)
            admitted_flag = False
            await reached(lambda: "listener-close" in selected.events)
            assert not selected.owner.started.is_set()
            assert not selected.owner.admitted
        finally:
            stop.set()
            await asyncio.wait_for(running, 3)

    asyncio.run(exercise())


def test_native_receiver_revokes_transport_immediately_while_preparation_is_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    admitted_flag = True
    in_prepare = threading.Event()
    release_prepare = threading.Event()

    class ToggleGate:
        def check(self) -> None:
            if not admitted_flag:
                raise AdmissionDenied("disconnected while ingress.lock held")

    selected = fixture(
        tmp_path, monkeypatch,
        admission_gate=ToggleGate(),
        admission_interval=0.01,
    )

    def locked_prepare(_cfg: Any, _update: Any, *, preparation: Any = None) -> None:
        in_prepare.set()
        # Simulate a synchronous lock wait that ignores preparation.cancelled until released.
        release_prepare.wait(5)

    monkeypatch.setattr(gateway_sshd, "prepare_update", locked_prepare)

    async def exercise() -> None:
        nonlocal admitted_flag
        stop = asyncio.Event()
        running = asyncio.create_task(selected.owner.run(stop))
        try:
            await reached(in_prepare.is_set)
            admitted_flag = False
            # Forward and listener close immediately even while prepare_update stays blocked.
            await reached(lambda: "forward-stop" in selected.events)
            assert "listener-close" in selected.events
            assert selected.events.index("listener-close") < selected.events.index("forward-stop")
            assert not selected.owner.admitted
            # Re-admission MUST NOT start a new listener until the blocked writer settles.
            admitted_flag = True
            await asyncio.sleep(0.05)
            assert selected.events.count("listener-start") == 1
            release_prepare.set()
            await reached(lambda: selected.events.count("forward-start") >= 2)
        finally:
            release_prepare.set()
            stop.set()
            await asyncio.wait_for(running, 3)

    asyncio.run(exercise())


def test_native_receiver_handles_reconnect_only_denial_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    deny_next = False

    class OneShotDenyGate:
        def check(self) -> None:
            nonlocal deny_next
            if deny_next:
                deny_next = False
                raise AdmissionDenied("transient reconnect denial")

    selected = fixture(
        tmp_path, monkeypatch,
        admission_gate=OneShotDenyGate(),
        admission_interval=5.0,
    )

    async def exercise() -> None:
        nonlocal deny_next
        stop = asyncio.Event()
        running = asyncio.create_task(selected.owner.run(stop))
        try:
            await reached(lambda: selected.owner.started.is_set())
            reconnect_gate = selected.forwards[0][2]["reconnect_gate"]
            deny_next = True
            # Only the reconnect callback sees the transient denial; watchdog sleep is 5s.
            assert await reconnect_gate() is False
            # Supervisor wakes immediately on the reconnect signal and revokes access.
            await reached(lambda: "listener-close" in selected.events)
            assert not selected.owner.admitted
            assert not selected.owner.started.is_set()
        finally:
            stop.set()
            await asyncio.wait_for(running, 3)

    asyncio.run(exercise())


def test_native_receiver_serializes_overlapping_admission_gate_evaluations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    enrolled = _identity()
    active_queries = 0
    max_concurrent = 0
    lock = threading.Lock()

    def slow_healthy_query() -> tuple[SessionIdentity, list[InteractiveSession]]:
        nonlocal active_queries, max_concurrent
        with lock:
            active_queries += 1
            max_concurrent = max(max_concurrent, active_queries)
        try:
            time.sleep(0.04)
            return enrolled, [InteractiveSession(2, enrolled.sid, "active")]
        finally:
            with lock:
                active_queries -= 1

    gate = WTSInteractiveSessionGate(
        enrolled=enrolled, query=slow_healthy_query, query_timeout=0.5, stall_timeout=5.0,
    )
    selected = fixture(
        tmp_path, monkeypatch,
        admission_gate=gate,
        admission_interval=0.05,
    )

    async def exercise() -> None:
        await asyncio.gather(
            selected.owner._check_admission(),
            selected.owner._check_admission(),
            selected.owner._forward_reconnect_allowed(),
        )
        assert max_concurrent == 1
        assert selected.owner.admitted

    asyncio.run(exercise())


def test_native_receiver_retains_listener_handle_when_denial_close_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    admitted_flag = True

    class ToggleGate:
        def check(self) -> None:
            if not admitted_flag:
                raise AdmissionDenied("disconnected")

    selected = fixture(
        tmp_path, monkeypatch,
        admission_gate=ToggleGate(),
        admission_interval=0.01,
    )
    attempts = 0

    def flaky_close() -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("temporary Job close refusal")
        selected.events.append("listener-close")

    selected.listener.close.side_effect = flaky_close

    async def exercise() -> None:
        nonlocal admitted_flag
        stop = asyncio.Event()
        running = asyncio.create_task(selected.owner.run(stop))
        await reached(lambda: selected.owner.started.is_set())
        admitted_flag = False
        # First close fails inside denial revocation; run()'s final close() retries and succeeds.
        with pytest.raises(OSError, match="temporary Job close refusal"):
            await asyncio.wait_for(running, 3)
        assert attempts >= 2
        assert "listener-close" in selected.events
        assert selected.owner.listener is None

    asyncio.run(exercise())


def test_native_receiver_revokes_transport_immediately_on_stall_while_preparation_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stalled = False
    in_prepare = threading.Event()
    release_prepare = threading.Event()

    class StallingGate:
        def check(self) -> None:
            if stalled:
                raise AdmissionStalled("native WTS query stalled")

    selected = fixture(
        tmp_path, monkeypatch,
        admission_gate=StallingGate(),
        admission_interval=0.01,
    )

    def locked_prepare(_cfg: Any, _update: Any, *, preparation: Any = None) -> None:
        in_prepare.set()
        release_prepare.wait(5)

    monkeypatch.setattr(gateway_sshd, "prepare_update", locked_prepare)

    async def exercise() -> None:
        nonlocal stalled
        stop = asyncio.Event()
        running = asyncio.create_task(selected.owner.run(stop))
        try:
            await reached(in_prepare.is_set)
            stalled = True
            # Transport must close before locked_prepare is released.
            await reached(lambda: "listener-close" in selected.events)
            assert "forward-stop" in selected.events
            assert not selected.owner.admitted
            release_prepare.set()
            with pytest.raises(AdmissionStalled, match="stalled"):
                await asyncio.wait_for(running, 3)
        finally:
            release_prepare.set()
            stop.set()
            await asyncio.gather(running, return_exceptions=True)

    asyncio.run(exercise())


def test_qualifies_rejects_replacement_logon_reusing_same_sid_and_session_id() -> None:
    enrolled = _identity(logon_time=1000)
    current = _identity()
    assert qualifies(enrolled, current, [InteractiveSession(2, enrolled.sid, "active", 1000)])
    # A new desktop logon reusing session 2 with the same SID has a new logon_time.
    assert not qualifies(enrolled, current, [InteractiveSession(2, enrolled.sid, "active", 2000)])
    assert not qualifies(enrolled, current, [InteractiveSession(2, enrolled.sid, "active", None)])


def test_wts_gate_pins_desktop_logon_time_and_rejects_reused_session_id() -> None:
    enrolled = _identity()
    state: dict[str, Any] = {
        "sessions": [InteractiveSession(2, enrolled.sid, "active", logon_time=5555)],
    }

    gate = WTSInteractiveSessionGate(query=lambda: (enrolled, list(state["sessions"])))
    gate.check()
    assert gate.enrolled is not None and gate.enrolled.logon_time == 5555

    # Replacement logon with same SID + same session ID but new logon_time is denied.
    state["sessions"] = [InteractiveSession(2, enrolled.sid, "active", logon_time=6666)]
    with pytest.raises(AdmissionDenied, match="WTSActive"):
        gate.check()

    # Explicitly passed enrolled identity without logon_time also pins on first check.
    explicit_state: dict[str, Any] = {
        "sessions": [InteractiveSession(2, enrolled.sid, "active", logon_time=7777)],
    }
    explicit_gate = WTSInteractiveSessionGate(
        enrolled=enrolled, query=lambda: (enrolled, list(explicit_state["sessions"])),
    )
    explicit_gate.check()
    assert explicit_gate.enrolled is not None and explicit_gate.enrolled.logon_time == 7777
    explicit_state["sessions"] = [InteractiveSession(2, enrolled.sid, "active", logon_time=8888)]
    with pytest.raises(AdmissionDenied, match="WTSActive"):
        explicit_gate.check()


def test_native_receiver_revokes_when_default_executor_is_saturated_by_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    admitted_flag = True
    in_prepare = threading.Event()
    release_prepare = threading.Event()

    class ToggleGate:
        def check(self) -> None:
            if not admitted_flag:
                raise AdmissionDenied("disconnected under executor saturation")

    selected = fixture(
        tmp_path, monkeypatch,
        admission_gate=ToggleGate(),
        admission_interval=0.01,
    )

    def blocking_prepare(_cfg: Any, _update: Any, *, preparation: Any = None) -> None:
        in_prepare.set()
        release_prepare.wait(5)

    monkeypatch.setattr(gateway_sshd, "prepare_update", blocking_prepare)

    async def exercise() -> None:
        nonlocal admitted_flag
        loop = asyncio.get_running_loop()
        tiny_default = ThreadPoolExecutor(max_workers=1, thread_name_prefix="saturated-default")
        loop.set_default_executor(tiny_default)
        stop = asyncio.Event()
        running = asyncio.create_task(selected.owner.run(stop))
        try:
            await reached(in_prepare.is_set)
            # Sole default-executor worker is blocked in prepare_update; denial still revokes.
            admitted_flag = False
            await reached(lambda: "listener-close" in selected.events)
            assert not selected.owner.admitted
        finally:
            release_prepare.set()
            stop.set()
            await asyncio.wait_for(running, 3)
            tiny_default.shutdown(wait=False)

    asyncio.run(exercise())


def test_native_receiver_advertises_admission_gate_capability() -> None:
    assert receiver.ADMISSION_GATE_CAPABILITY == "gateway-native-receiver-admission-gate-v1"


@pytest.mark.skipif(sys.platform != "win32", reason="Live Windows ctypes token/WTS query")
def test_windows_ctypes_identity_and_sessions_smoke() -> None:
    ident = admission.windows_identity()
    assert "\\" in ident.user
    assert ident.sid.startswith("S-1-")
    assert isinstance(ident.session, int)
    assert isinstance(ident.elevated, bool)
    assert isinstance(ident.interactive, bool)

    sessions = admission.windows_active_sessions()
    assert all(
        item.state == "active"
        and item.session > 0
        and item.sid.startswith("S-1-")
        and isinstance(item.logon_time, int)
        and item.logon_time > 0
        for item in sessions
    )
