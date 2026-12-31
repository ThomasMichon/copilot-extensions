"""Tests for reaping advertised-but-dead active routes in _ensure_daemon / _service_start."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from agent_bridge import __main__ as m
from agent_bridge.client_read_budget import ReadDeadlineExpired, command_deadline


def test_ensure_daemon_reaps_dead_active_and_promotes_live_previous(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from zdd import routing

    monkeypatch.delenv("AGENT_BRIDGE_NO_ENSURE", raising=False)
    monkeypatch.setattr(m, "_INSTALL_DIR", str(tmp_path))
    monkeypatch.setattr(m, "_active_endpoint_is_forward", lambda: False)
    monkeypatch.setattr(m, "_reconcile_live_dynamic_daemon", lambda: False)

    calls: list[tuple[str, float | None]] = []
    running = {"live": False}

    def fake_reap(
        config_dir: object,
        *,
        service: str | None = None,
        lock_deadline: float | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        calls.append((f"{config_dir}:{service}", lock_deadline))
        running["live"] = True
        return {
            "reaped": True,
            "reason": "promoted previous",
            "dead_port": 51000,
            "promoted_port": 51001,
        }

    monkeypatch.setattr(routing, "reap_stale_active", fake_reap)
    monkeypatch.setattr(
        routing,
        "read_active_endpoint",
        lambda *_a, **_k: routing.Endpoint(bind="127.0.0.1", port=51001, pid=4001, generation=1),
    )
    monkeypatch.setattr(
        m,
        "_service_health_on_port",
        lambda port, **_k: (
            {"service": "agent-bridge", "status": "ok", "ready": True, "draining": False}
            if port == 51001
            else None
        ),
    )
    monkeypatch.setattr(m, "_service_is_running", lambda: running["live"])
    monkeypatch.setattr(
        m,
        "_spawn_detached_daemon",
        lambda: (_ for _ in ()).throw(AssertionError("must not spawn when previous promoted")),
    )

    assert m._ensure_daemon() is True
    assert len(calls) == 1
    assert calls[0][0] == f"{tmp_path}:agent-bridge"
    assert isinstance(calls[0][1], float) and calls[0][1] > time.monotonic() - 1.0


def test_ensure_daemon_reap_bounds_lock_deadline_and_propagates_command_expiry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from zdd import routing

    monkeypatch.delenv("AGENT_BRIDGE_NO_ENSURE", raising=False)
    monkeypatch.setattr(m, "_INSTALL_DIR", str(tmp_path))
    monkeypatch.setattr(m, "_active_endpoint_is_forward", lambda: False)
    monkeypatch.setattr(m, "_reconcile_live_dynamic_daemon", lambda: False)
    monkeypatch.setattr(m, "_service_is_running", lambda: False)

    seen_deadlines: list[float | None] = []

    def contended_reap(
        config_dir: object,
        *,
        service: str | None = None,
        lock_deadline: float | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        seen_deadlines.append(lock_deadline)
        # Simulate routing-lock wait exhausting the command deadline.
        time.sleep(0.08)
        raise TimeoutError("routing lock timed out")

    monkeypatch.setattr(routing, "reap_stale_active", contended_reap)

    before = time.monotonic()
    with pytest.raises(ReadDeadlineExpired):
        with command_deadline(0.05):
            m._ensure_daemon()

    assert len(seen_deadlines) == 1
    deadline = seen_deadlines[0]
    assert isinstance(deadline, float)
    assert deadline <= before + 0.5


def test_ensure_daemon_undrains_promoted_previous_before_reporting_recovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from zdd import routing

    monkeypatch.delenv("AGENT_BRIDGE_NO_ENSURE", raising=False)
    monkeypatch.setattr(m, "_INSTALL_DIR", str(tmp_path))
    monkeypatch.setattr(m, "_active_endpoint_is_forward", lambda: False)
    monkeypatch.setattr(m, "_reconcile_live_dynamic_daemon", lambda: False)

    state = {"draining": True, "undrained": 0}

    monkeypatch.setattr(
        routing,
        "reap_stale_active",
        lambda *_a, **_k: {
            "reaped": True,
            "reason": "promoted previous",
            "dead_port": 51000,
            "promoted_port": 51002,
        },
    )
    monkeypatch.setattr(
        routing,
        "read_active_endpoint",
        lambda *_a, **_k: routing.Endpoint(bind="127.0.0.1", port=51002, pid=4002, generation=2),
    )
    monkeypatch.setattr(
        m,
        "_service_health_on_port",
        lambda port, **_k: (
            {"service": "agent-bridge", "status": "ok", "ready": True, "draining": state["draining"]}
            if port == 51002
            else None
        ),
    )

    def fake_undrain(port: int) -> bool:
        assert port == 51002
        state["undrained"] += 1
        state["draining"] = False
        return True

    monkeypatch.setattr(m, "_undrain_service_at", fake_undrain)
    running_calls = {"n": 0}

    def fake_running() -> bool:
        running_calls["n"] += 1
        return running_calls["n"] >= 2

    monkeypatch.setattr(m, "_service_is_running", fake_running)
    monkeypatch.setattr(
        m,
        "_spawn_detached_daemon",
        lambda: (_ for _ in ()).throw(AssertionError("must not spawn after undrained promotion")),
    )

    assert m._ensure_daemon() is True
    assert state["undrained"] == 1


def test_service_start_does_not_accept_still_drained_promoted_previous(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from zdd import routing

    monkeypatch.setattr(m, "_INSTALL_DIR", str(tmp_path))
    monkeypatch.setattr(m, "_active_endpoint_is_forward", lambda: False)
    monkeypatch.setattr(m, "_reconcile_live_dynamic_daemon", lambda: False)
    monkeypatch.setattr(m, "_systemd_available", lambda: False)
    monkeypatch.setattr(m, "_win_task_exists", lambda: False)
    monkeypatch.setattr(
        routing,
        "reap_stale_active",
        lambda *_a, **_k: {
            "reaped": True,
            "reason": "promoted previous",
            "dead_port": 51000,
            "promoted_port": 51003,
        },
    )
    monkeypatch.setattr(
        routing,
        "read_active_endpoint",
        lambda *_a, **_k: routing.Endpoint(bind="127.0.0.1", port=51003, pid=4003, generation=3),
    )
    monkeypatch.setattr(
        m,
        "_service_health_on_port",
        lambda port, **_k: (
            {"service": "agent-bridge", "status": "ok", "ready": True, "draining": True}
            if port == 51003
            else None
        ),
    )
    monkeypatch.setattr(m, "_undrain_service_at", lambda _port: False)

    spawned = {"count": 0}
    monkeypatch.setattr(m, "_service_is_running", lambda: False)
    monkeypatch.setattr(
        m,
        "_spawn_detached_daemon",
        lambda: spawned.__setitem__("count", spawned["count"] + 1),
    )
    monkeypatch.setattr(m, "_wait_for_service_start", lambda **_k: True)
    monkeypatch.setattr(m, "_service_port", lambda: 52001)

    m._service_start()

    assert spawned["count"] == 1


def test_service_start_reaps_dead_active_before_spawning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from zdd import routing

    monkeypatch.setattr(m, "_INSTALL_DIR", str(tmp_path))
    monkeypatch.setattr(m, "_active_endpoint_is_forward", lambda: False)
    monkeypatch.setattr(m, "_reconcile_live_dynamic_daemon", lambda: False)
    monkeypatch.setattr(m, "_systemd_available", lambda: False)
    monkeypatch.setattr(m, "_win_task_exists", lambda: False)

    order: list[str] = []
    running = {"live": False}

    def fake_reap(
        config_dir: object, *, service: str | None = None, **_kwargs: Any,
    ) -> dict[str, Any]:
        order.append("reap")
        return {
            "reaped": True,
            "reason": "cleared dead active",
            "dead_port": 51000,
            "promoted_port": None,
        }

    def fake_spawn() -> None:
        order.append("spawn")
        running["live"] = True

    monkeypatch.setattr(routing, "reap_stale_active", fake_reap)
    monkeypatch.setattr(m, "_service_is_running", lambda: running["live"])
    monkeypatch.setattr(m, "_spawn_detached_daemon", fake_spawn)
    monkeypatch.setattr(m, "_wait_for_service_start", lambda **_k: True)
    monkeypatch.setattr(m, "_service_port", lambda: 52000)

    m._service_start()

    assert order == ["reap", "spawn"]
    assert "agent-bridge started (port 52000)" in capsys.readouterr().out


def test_ensure_daemon_reap_refuses_to_undrain_concurrently_replaced_predecessor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from zdd import routing

    monkeypatch.delenv("AGENT_BRIDGE_NO_ENSURE", raising=False)
    monkeypatch.setattr(m, "_INSTALL_DIR", str(tmp_path))
    monkeypatch.setattr(m, "_active_endpoint_is_forward", lambda: False)
    monkeypatch.setattr(m, "_reconcile_live_dynamic_daemon", lambda: False)
    monkeypatch.setattr(
        routing,
        "reap_stale_active",
        lambda *_a, **_k: {
            "reaped": True,
            "reason": "promoted previous",
            "dead_port": 51000,
            "promoted_port": 51002,
        },
    )
    # Concurrent deploy replaced active.json with successor 52999 before undrain.
    reads = {"n": 0}

    def fake_read_active(*_a: Any, **_k: Any) -> Any:
        reads["n"] += 1
        if reads["n"] == 1:
            return routing.Endpoint(bind="127.0.0.1", port=51002, pid=4002, generation=2)
        return routing.Endpoint(bind="127.0.0.1", port=52999, pid=4999, generation=9)

    monkeypatch.setattr(routing, "read_active_endpoint", fake_read_active)
    monkeypatch.setattr(
        m,
        "_service_health_on_port",
        lambda port, **_k: (
            {"service": "agent-bridge", "status": "ok", "ready": True, "draining": True}
            if port == 51002
            else None
        ),
    )
    monkeypatch.setattr(
        m,
        "_undrain_service_at",
        lambda _port: (_ for _ in ()).throw(
            AssertionError("must never undrain a concurrently replaced retiring daemon")
        ),
    )

    from agent_bridge.service_process_state import _reap_stale_active_route

    assert _reap_stale_active_route(m) is False

    # Cleared active.json (None) must also refuse to undrain.
    reads["n"] = 0

    def fake_read_cleared(*_a: Any, **_k: Any) -> Any:
        reads["n"] += 1
        if reads["n"] == 1:
            return routing.Endpoint(bind="127.0.0.1", port=51002, pid=4002, generation=2)
        return None

    monkeypatch.setattr(routing, "read_active_endpoint", fake_read_cleared)
    assert _reap_stale_active_route(m) is False


def test_ensure_daemon_reap_bounds_stalled_health_response_by_command_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import socket
    import threading
    from zdd import routing
    from zdd.cutover_lock import CutoverLock

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]
    accepted: list[socket.socket] = []

    def accept_and_stall() -> None:
        srv.settimeout(2.0)
        try:
            conn, _addr = srv.accept()
            accepted.append(conn)
            time.sleep(2.0)
        except OSError:
            pass

    worker = threading.Thread(target=accept_and_stall, daemon=True)
    worker.start()

    try:
        monkeypatch.setattr(m, "_INSTALL_DIR", str(tmp_path))
        monkeypatch.setattr(
            routing,
            "reap_stale_active",
            lambda *_a, **_k: {
                "reaped": True,
                "reason": "promoted previous",
                "dead_port": 51000,
                "promoted_port": port,
            },
        )
        monkeypatch.setattr(
            routing,
            "read_active_endpoint",
            lambda *_a, **_k: routing.Endpoint(bind="127.0.0.1", port=port, pid=4010, generation=10),
        )

        from agent_bridge.service_process_state import _reap_stale_active_route

        started = time.monotonic()
        with pytest.raises(ReadDeadlineExpired):
            with command_deadline(0.15):
                _reap_stale_active_route(m)
        assert time.monotonic() - started < 1.5

        # CutoverLock must have been released on deadline expiry.
        verify_lock = CutoverLock(tmp_path)
        verify_lock.acquire(timeout=0.0)
        verify_lock.release()
    finally:
        for conn in accepted:
            conn.close()
        srv.close()
        worker.join(timeout=2.0)


def test_ensure_daemon_reap_skips_when_cutover_lock_is_held(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from zdd import routing
    from zdd.cutover_lock import CutoverLock

    monkeypatch.setattr(m, "_INSTALL_DIR", str(tmp_path))
    monkeypatch.setattr(
        routing,
        "reap_stale_active",
        lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("must not reap while CutoverLock is held")
        ),
    )

    from agent_bridge.service_process_state import _reap_stale_active_route

    holder = CutoverLock(tmp_path)
    holder.acquire(timeout=0.0)
    try:
        with pytest.raises(ReadDeadlineExpired):
            with command_deadline(0.05):
                _reap_stale_active_route(m)
    finally:
        holder.release()
