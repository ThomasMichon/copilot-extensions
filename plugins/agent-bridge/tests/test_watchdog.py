"""Tests for the self-watchdog decision loop (agent_bridge.watchdog, #166).

The watchdog force-exits a daemon that is alive but no longer serving so the
kernel frees the singleton lock. The decision loop is exercised here with
injected signals, a fake clock, and a fake terminal action -- no real server,
sockets, or process exit.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import time
import urllib.request
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from process_telemetry.buffer import BufferedSink

from agent_bridge.watchdog import ServingWatchdog, _probe_host, _watchdog_enabled

WriterFixture = tuple[BufferedSink, threading.Event, threading.Event]


@pytest.fixture
def event_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> Iterator[WriterFixture]:
    from agent_bridge import install_paths, watchdog

    start = threading.Event()
    release = threading.Event()

    def await_start() -> None:
        start.wait()

    # Admit the required offers before the writer starts taking the queue lock.
    monkeypatch.setattr(watchdog, "BufferedSink", partial(BufferedSink, on_start=await_start))
    monkeypatch.setattr(install_paths, "effective_config_dir", lambda: tmp_path)
    monkeypatch.setattr(watchdog, "_diagnostic_writer", None)
    monkeypatch.setattr(watchdog, "_diagnostics_initialized", False)
    writer = watchdog._start_event_writer()
    assert writer is not None
    try:
        yield writer, start, release
    finally:
        writer.close()
        start.set()
        release.set()
        assert writer.join(2), "fixture-owned diagnostic writer did not stop"


def _await_callbacks(writer: BufferedSink, count: int) -> None:
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        stats = writer.stats()
        if stats["delivered"] + stats["sink_failed"] >= count:
            return
        time.sleep(0.005)
    pytest.fail("diagnostic writer did not consume the offered records")


def test_watchdog_offers_probe_and_exit_reason_before_replacement_log_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    event_writer: WriterFixture,
) -> None:
    from agent_bridge import service_process_cli, watchdog

    writer, start, _release = event_writer
    events = tmp_path / "agent-bridge-watchdog.log"
    stderr = tmp_path / "agent-bridge-err.log"
    stderr.write_text("incumbent", encoding="utf-8")
    calls: list[object] = []

    def fail_probe(*args: object, **kwargs: object) -> None:
        raise TimeoutError("synthetic health probe timed out")

    def spawn(**kwargs: object) -> None:
        stderr.write_text("replacement", encoding="utf-8")
        calls.append("spawn")

    monkeypatch.setattr(urllib.request, "urlopen", fail_probe)
    monkeypatch.setattr(os, "_exit", lambda code: calls.append(code))
    monkeypatch.setattr(service_process_cli, "_core", lambda: SimpleNamespace(
        _spawn_watchdog_replacement=spawn,
    ))
    assert watchdog._make_health_probe("127.0.0.1", 1)() is False
    service_process_cli._watchdog_dead("stopped serving for 15s")
    start.set()
    _await_callbacks(writer, 4)
    rows = [json.loads(line) for line in events.read_text().splitlines()]
    assert [row["event"] for row in rows] == [
        "probe-failed", "replacement-requested", "replacement-scheduled", "exit",
    ]
    assert rows[0]["detail"] == "TimeoutError"
    assert rows[-1]["detail"] == "stopped serving for 15s"
    assert all(row["pid"] > 0 and row["time_ns"] > 0 for row in rows)
    assert calls == ["spawn", 70]


def test_unavailable_watchdog_diagnostic_path_does_not_prevent_terminal_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    event_writer: WriterFixture,
) -> None:
    from agent_bridge import install_paths, service_process_cli

    writer, start, _release = event_writer
    monkeypatch.setattr(install_paths, "effective_config_dir", lambda: tmp_path / "absent")
    calls: list[object] = []
    monkeypatch.setattr(service_process_cli, "_core", lambda: SimpleNamespace(
        _spawn_watchdog_replacement=lambda **kwargs: calls.append("spawn"),
    ))
    monkeypatch.setattr(os, "_exit", lambda code: calls.append(code))
    service_process_cli._watchdog_dead("stopped serving")
    start.set()
    _await_callbacks(writer, 3)
    assert calls == ["spawn", 70]
    assert writer.stats()["sink_failed"] == 3
    assert not (tmp_path / "absent").exists()


@pytest.mark.parametrize("blocked_operation", ["resolve", "open", "write"])
def test_stalled_watchdog_storage_does_not_gate_supervision_or_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    event_writer: WriterFixture, blocked_operation: str,
) -> None:
    from agent_bridge import install_paths, service_process_cli, watchdog

    writer, start, release = event_writer
    entered = threading.Event()
    original_open = Path.open
    calls: list[object] = []

    def stall() -> None:
        entered.set()
        assert release.wait(5), "test did not release stalled storage"

    def resolve() -> Path:
        stall()
        return tmp_path

    class StalledStream:
        def __enter__(self) -> StalledStream:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def write(self, _text: str) -> None:
            stall()

    def open_log(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path.name == "agent-bridge-watchdog.log":
            if blocked_operation == "open":
                stall()
            elif blocked_operation == "write":
                return StalledStream()
        return original_open(path, *args, **kwargs)

    if blocked_operation == "resolve":
        monkeypatch.setattr(install_paths, "effective_config_dir", resolve)
    else:
        monkeypatch.setattr(Path, "open", open_log)

    def fail_probe(*_args: object, **_kwargs: object) -> None:
        raise TimeoutError("synthetic failure")

    monkeypatch.setattr(urllib.request, "urlopen", fail_probe)
    monkeypatch.setattr(service_process_cli, "_core", lambda: SimpleNamespace(
        _spawn_watchdog_replacement=lambda **_k: calls.append("spawn"),
    ))
    monkeypatch.setattr(os, "_exit", lambda code: calls.append(code))
    probe = watchdog._make_health_probe("127.0.0.1", 1)
    assert probe() is False
    start.set()
    assert entered.wait(2), "writer did not enter storage"

    def forbidden(*_args: object, **_kwargs: object) -> None:
        pytest.fail("terminal path performed synchronous logging or stderr flush")

    with monkeypatch.context() as terminal_io:
        terminal_io.setattr(watchdog.log, "error", forbidden)
        terminal_io.setattr(sys, "stderr", SimpleNamespace(flush=forbidden))
        wd, _dead, _clock = _make(
            probe_serving=probe, serving_grace=0,
            on_dead=service_process_cli._watchdog_dead,
        )
        watchdog._run_watchdog(wd, writer)
    assert calls == ["spawn", 70]
    assert not release.is_set()
    assert writer.closed
    assert not writer.join(0)
    assert watchdog._start_event_writer() is writer


def test_full_contended_and_closed_watchdog_writer_remains_lossy(
    monkeypatch: pytest.MonkeyPatch,
    event_writer: WriterFixture,
) -> None:
    from agent_bridge import install_paths, service_process_cli, watchdog

    writer, start, release = event_writer
    entered = threading.Event()
    offered: list[dict[str, Any]] = []

    def stalled_root() -> Path:
        entered.set()
        assert release.wait(5)
        raise OSError("synthetic unavailable storage")

    monkeypatch.setattr(install_paths, "effective_config_dir", stalled_root)
    original_sink = cast(Callable[[dict[str, Any]], None], writer._sink)

    def capture(record: dict[str, Any]) -> None:
        offered.append(record)
        original_sink(record)

    writer._sink = capture
    watchdog._record_event("probe-failed", "x" * 10000)
    start.set()
    assert entered.wait(2)
    assert len(offered[0]["detail"]) == 512
    for _ in range(40):
        watchdog._record_event("probe-failed", "failed")
    assert writer.stats()["full"] > 0
    with writer._lock:
        watchdog._record_event("probe-failed", "contended")
    assert writer.stats()["contended"] == 1
    calls: list[object] = []
    monkeypatch.setattr(service_process_cli, "_core", lambda: SimpleNamespace(
        _spawn_watchdog_replacement=lambda **_k: calls.append("spawn"),
    ))
    monkeypatch.setattr(os, "_exit", lambda code: calls.append(code))
    service_process_cli._watchdog_dead("queue full")
    writer.close()
    watchdog._record_event("exit", "closed")
    assert watchdog._start_event_writer() is writer
    assert writer.stats()["inactive"] == 1
    assert calls == ["spawn", 70]


def test_failed_watchdog_writer_initialization_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import service_process_cli, watchdog

    attempts: list[str] = []
    monkeypatch.setattr(watchdog, "_diagnostic_writer", None)
    monkeypatch.setattr(watchdog, "_diagnostics_initialized", False)

    def unavailable(*_args: object, **_kwargs: object) -> None:
        attempts.append("initialize")
        raise RuntimeError("synthetic diagnostic initialization failure")

    monkeypatch.setattr(watchdog, "BufferedSink", unavailable)
    assert watchdog._start_event_writer() is None
    assert watchdog._start_event_writer() is None
    assert attempts == ["initialize"]
    calls: list[object] = []
    monkeypatch.setattr(service_process_cli, "_core", lambda: SimpleNamespace(
        _spawn_watchdog_replacement=lambda **_k: calls.append("spawn"),
    ))
    monkeypatch.setattr(os, "_exit", lambda code: calls.append(code))
    service_process_cli._watchdog_dead("diagnostics unavailable")
    assert calls == ["spawn", 70]


class _Clock:
    """Deterministic monotonic clock advanced by the injected sleep."""

    def __init__(self) -> None:
        self.t = 0.0

    def monotonic(self) -> float:
        return self.t

    def sleep(self, dt: float) -> None:
        self.t += dt


def _make(**overrides: Any) -> tuple[ServingWatchdog, list[str], _Clock]:
    clock = _Clock()
    dead: list[str] = []
    defaults: dict[str, Any] = dict(
        is_started=lambda: True,
        is_shutting_down=lambda: False,
        is_stopped=lambda: False,
        probe_serving=lambda: True,
        on_dead=dead.append,
        interval=15.0,
        startup_grace=120.0,
        serving_grace=60.0,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )
    defaults.update(overrides)
    return ServingWatchdog(**defaults), dead, clock


def test_serving_ok_then_graceful_shutdown_does_not_fire() -> None:
    shutting = {"v": False}
    # Serve fine for a while, then a graceful shutdown is requested.
    calls = {"n": 0}

    def probe() -> bool:
        calls["n"] += 1
        if calls["n"] >= 3:
            shutting["v"] = True
        return True

    wd, dead, _ = _make(
        probe_serving=probe,
        is_shutting_down=lambda: shutting["v"],
        is_stopped=lambda: shutting["v"],
    )
    wd.run()
    assert dead == []  # graceful stop is not a wedge


def test_sustained_serving_failure_fires() -> None:
    wd, dead, _ = _make(probe_serving=lambda: False)
    wd.run()
    assert len(dead) == 1
    assert "stopped serving" in dead[0]


def test_single_transient_failure_is_tolerated() -> None:
    # One failed probe, then healthy forever -> never fires. Bound the loop by
    # flipping to a graceful shutdown after enough healthy probes.
    seq = iter([False] + [True] * 10)
    shutting = {"v": False}
    healthy_seen = {"n": 0}

    def probe() -> bool:
        try:
            ok = next(seq)
        except StopIteration:
            ok = True
        if ok:
            healthy_seen["n"] += 1
            if healthy_seen["n"] >= 5:
                shutting["v"] = True
        return ok

    wd, dead, _ = _make(
        probe_serving=probe,
        is_shutting_down=lambda: shutting["v"],
        is_stopped=lambda: shutting["v"],
        serving_grace=60.0,
        interval=15.0,
    )
    wd.run()
    assert dead == []  # a lone failure inside the grace window never fires


def test_failure_recovers_before_grace_resets_timer() -> None:
    # Fail for < serving_grace, recover, then a graceful stop. Must not fire.
    # interval=15, grace=60 -> 3 consecutive failures (45s) is under grace.
    pattern = [False, False, False, True, True]
    it = iter(pattern)
    shutting = {"v": False}

    def probe() -> bool:
        try:
            return next(it)
        except StopIteration:
            shutting["v"] = True
            return True

    wd, dead, _ = _make(
        probe_serving=probe,
        is_shutting_down=lambda: shutting["v"],
        is_stopped=lambda: shutting["v"],
    )
    wd.run()
    assert dead == []


def test_startup_never_completes_fires() -> None:
    wd, dead, _ = _make(is_started=lambda: False)
    wd.run()
    assert len(dead) == 1
    assert "startup did not complete" in dead[0]


def _declining(dead: list[str]) -> Callable[[str], bool]:
    def on_dead(reason: str) -> bool:
        dead.append(reason)
        return False

    return on_dead


def test_repeated_declined_handoffs_back_off_then_hard_exit() -> None:
    dead: list[str] = []
    exits: list[str] = []
    times: list[float] = []
    wd, _, clock = _make(
        probe_serving=lambda: False, max_declined=3, interval=5.0, serving_grace=15.0,
        on_shutdown_stuck=exits.append,
    )

    def on_dead(reason: str) -> bool:
        times.append(clock.t)
        dead.append(reason)
        return False

    wd._on_dead = on_dead
    wd.run()
    assert len(dead) == 3
    # The wait between attempts doubles: 15s, then 30s, then 60s.
    assert [b - a for a, b in zip(times, times[1:])] == [30.0, 60.0]
    assert len(exits) == 1
    assert "no replacement could be scheduled" in exits[0]


def test_healthy_probe_resets_declined_handoff_budget() -> None:
    # A slow daemon whose replacement is unavailable keeps serving and
    # recovers; each recovery resets the decline budget.
    dead: list[str] = []
    exits: list[str] = []
    # Two wedges separated by a recovery: each declines once, never exhausting
    # a budget of 2, and the loop ends through a graceful stop.
    pattern = [False] * 4 + [True] + [False] * 4 + [True]
    probes = iter(pattern)
    shutting = {"v": False}

    def probe() -> bool:
        try:
            return next(probes)
        except StopIteration:
            shutting["v"] = True
            return True

    wd, _, _ = _make(
        probe_serving=probe, on_dead=_declining(dead), on_shutdown_stuck=exits.append,
        max_declined=2, interval=5.0, serving_grace=15.0,
        is_shutting_down=lambda: shutting["v"], is_stopped=lambda: shutting["v"],
    )
    wd.run()
    assert len(dead) == 2
    assert exits == []


def test_slow_declined_handoff_does_not_consume_retry_wait() -> None:
    # A failed replacement launch that itself takes 30s must not count toward
    # the next wait; retries wait the full doubled grace after it returns.
    dead: list[str] = []
    times: list[float] = []
    wd, _, clock = _make(
        probe_serving=lambda: False, max_declined=3, interval=5.0, serving_grace=15.0,
        on_shutdown_stuck=lambda _reason: None,
    )

    def on_dead(reason: str) -> bool:
        times.append(clock.t)
        dead.append(reason)
        clock.t += 30.0
        return False

    wd._on_dead = on_dead
    wd.run()
    assert [b - a for a, b in zip(times, times[1:])] == [30.0 + 30.0, 30.0 + 60.0]


def test_slow_declined_startup_handoff_does_not_consume_retry_wait() -> None:
    times: list[float] = []
    wd, _, clock = _make(
        is_started=lambda: False, max_declined=2, on_shutdown_stuck=lambda _reason: None,
    )

    def on_dead(reason: str) -> bool:
        times.append(clock.t)
        clock.t += 30.0
        return False

    wd._on_dead = on_dead
    wd.run()
    assert [b - a for a, b in zip(times, times[1:])] == [30.0 + 240.0]


def test_startup_declines_carry_into_serving_budget() -> None:
    # Declines before startup still count: a server that starts after three
    # declined hand-offs but never answers a probe exits on the fourth.
    dead: list[str] = []
    exits: list[str] = []
    wd, _, _ = _make(
        is_started=lambda: len(dead) >= 3, probe_serving=lambda: False,
        on_dead=_declining(dead), on_shutdown_stuck=exits.append, max_declined=4,
    )
    wd.run()
    assert len(dead) == 4
    assert "stopped serving" in dead[-1]
    assert len(exits) == 1


def test_shutdown_during_final_declined_handoff_gets_graceful_wait() -> None:
    # A graceful shutdown that begins during the last declined launch is
    # allowed to finish instead of being cut short by the hard exit.
    dead: list[str] = []
    exits: list[str] = []
    shutting = {"v": False}

    def on_dead(reason: str) -> bool:
        dead.append(reason)
        shutting["v"] = True
        return False

    wd, _, _ = _make(
        probe_serving=lambda: False, on_dead=on_dead, on_shutdown_stuck=exits.append,
        max_declined=1, is_shutting_down=lambda: shutting["v"], is_stopped=lambda: True,
    )
    wd.run()
    assert len(dead) == 1
    assert exits == []


def test_declined_startup_handoff_retries_then_hard_exits() -> None:
    dead: list[str] = []
    exits: list[str] = []
    wd, _, _ = _make(
        is_started=lambda: False, on_dead=_declining(dead),
        on_shutdown_stuck=exits.append, max_declined=2,
    )
    wd.run()
    assert len(dead) == 2
    assert len(exits) == 1 and "startup did not complete" in exits[0]


def test_startup_graceful_shutdown_before_start_is_clean() -> None:
    # Shutdown requested before the server ever started -> clean no-op.
    wd, dead, _ = _make(
        is_started=lambda: False,
        is_shutting_down=lambda: True,
        is_stopped=lambda: True,
    )
    wd.run()
    assert dead == []


def test_stuck_graceful_shutdown_force_exits() -> None:
    serving_dead: list[str] = []
    shutdown_dead: list[str] = []
    wd, dead, _ = _make(
        is_shutting_down=lambda: True,
        is_stopped=lambda: False,
        shutdown_grace=30.0,
        interval=5.0,
        on_dead=serving_dead.append,
        on_shutdown_stuck=shutdown_dead.append,
    )
    wd.run()
    assert dead == []
    assert serving_dead == []
    assert len(shutdown_dead) == 1
    assert "graceful shutdown did not complete" in shutdown_dead[0]


def test_shutdown_requested_during_failed_probe_does_not_spawn_replacement() -> None:
    shutting = {"value": False}
    serving_dead: list[str] = []
    shutdown_dead: list[str] = []
    probes = {"count": 0}

    def probe() -> bool:
        probes["count"] += 1
        if probes["count"] >= 2:
            shutting["value"] = True
        return False

    wd, _dead, _ = _make(
        probe_serving=probe,
        is_shutting_down=lambda: shutting["value"],
        is_stopped=lambda: True,
        on_dead=serving_dead.append,
        on_shutdown_stuck=shutdown_dead.append,
        serving_grace=0,
    )
    wd.run()

    assert serving_dead == []
    assert shutdown_dead == []


def test_startup_completes_late_then_serves() -> None:
    # Not started for the first two checks, then started; serving fine; then a
    # graceful stop bounds the loop.
    started = {"v": False}
    checks = {"n": 0}

    def is_started() -> bool:
        checks["n"] += 1
        if checks["n"] >= 2:
            started["v"] = True
        return started["v"]

    shutting = {"v": False}
    served = {"n": 0}

    def probe() -> bool:
        served["n"] += 1
        if served["n"] >= 2:
            shutting["v"] = True
        return True

    wd, dead, _ = _make(
        is_started=is_started,
        probe_serving=probe,
        is_shutting_down=lambda: shutting["v"],
        is_stopped=lambda: shutting["v"],
    )
    wd.run()
    assert dead == []


@pytest.mark.parametrize(
    ("bind", "expected"),
    [
        ("0.0.0.0", "127.0.0.1"),
        ("::", "127.0.0.1"),
        ("", "127.0.0.1"),
        ("127.0.0.1", "127.0.0.1"),
        ("192.168.1.5", "192.168.1.5"),
    ],
)
def test_probe_host_maps_wildcard_to_loopback(bind: str, expected: str) -> None:
    assert _probe_host(bind) == expected


def test_serving_probe_skips_full_health_observations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from agent_bridge import watchdog
    from agent_bridge.routes import health

    observed: list[str] = []

    def observe_writer() -> dict[str, None]:
        observed.append("writer")
        return {"installation_root": None, "runtime_generation": None}

    def slot(*_args: object, **_kwargs: object) -> dict[str, object]:
        observed.append("slot")
        return {}

    def carriers() -> dict[str, object]:
        observed.append("carriers")
        return {}

    monkeypatch.setattr(health, "observe_worktree_writer", observe_writer)
    monkeypatch.setattr(health, "slot_descriptor", slot)
    monkeypatch.setattr(
        health, "get_default_manager", lambda: SimpleNamespace(carrier_diagnostics=carriers),
    )
    app = FastAPI()
    app.include_router(health.router)
    requested: list[str] = []
    with TestClient(app) as http:
        def urlopen(url: str, timeout: float) -> Any:
            requested.append(url)
            response = http.get(url)
            assert response.json()["probe"] == "liveness"
            return contextlib.nullcontext(SimpleNamespace(status=response.status_code))

        monkeypatch.setattr(urllib.request, "urlopen", urlopen)
        assert watchdog._make_health_probe("0.0.0.0", 1234)() is True
        assert requested == ["http://127.0.0.1:1234/health?probe=liveness"]
        assert observed == []

        full = http.get("/health").json()

    assert full["worktree_record_writer"] == {
        "installation_root": None, "runtime_generation": None,
    }
    assert sorted(observed) == ["carriers", "slot", "writer"]


def test_watchdog_enabled_default_and_disable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_BRIDGE_WATCHDOG", raising=False)
    assert _watchdog_enabled() is True
    for val in ("0", "false", "no", "off", "OFF"):
        monkeypatch.setenv("AGENT_BRIDGE_WATCHDOG", val)
        assert _watchdog_enabled() is False
    monkeypatch.setenv("AGENT_BRIDGE_WATCHDOG", "1")
    assert _watchdog_enabled() is True


def test_arm_uses_supplied_terminal_action(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_bridge import watchdog

    monkeypatch.setenv("AGENT_BRIDGE_WATCHDOG", "1")
    captured: dict[str, Any] = {}

    class FakeThread:
        def __init__(self, *, target: object, name: str, daemon: bool) -> None:
            captured.update(target=target, name=name, daemon=daemon)

        def start(self) -> None:
            pass

    class Server:
        started = True
        should_exit = False

    def terminal(reason: str) -> None:
        return None

    def shutdown_terminal(reason: str) -> None:
        return None

    monkeypatch.setattr(threading, "Thread", FakeThread)
    monkeypatch.setattr(watchdog, "_start_event_writer", lambda: None)
    monkeypatch.setattr(watchdog, "_force_exit", shutdown_terminal)
    thread = watchdog.arm_serving_watchdog(
        Server(),
        bind="127.0.0.1",
        port=1234,
        is_stopped=lambda: False,
        on_dead=terminal,
    )

    assert thread is not None
    assert captured["target"].args[0]._on_dead is terminal
    assert captured["target"].args[0]._on_shutdown_stuck is shutdown_terminal


def test_windows_live_temporarily_unresponsive_timeout_streak_does_not_reap() -> None:
    """Windows keeps 15s grace for listener loss, but a live daemon returning
    consecutive probe timeouts for >21s before recovering must not be reaped."""
    # interval=5s, serving_grace=15s, timeout_serving_grace=60s:
    # 8 consecutive timeouts span 35s (>15s, <60s) and then recover.
    outcomes = iter(["timeout"] * 8 + ["ok", "ok"])
    shutting = {"v": False}

    def probe() -> Any:
        try:
            return next(outcomes)
        except StopIteration:
            shutting["v"] = True
            return "ok"

    wd, dead, _clock = _make(
        probe_serving=probe,
        interval=5.0,
        serving_grace=15.0,
        timeout_serving_grace=60.0,
        is_shutting_down=lambda: shutting["v"],
        is_stopped=lambda: shutting["v"],
    )
    wd.run()
    assert dead == []


def test_windows_sustained_timeout_wedge_still_fires_after_timeout_grace() -> None:
    """A truly deadlocked daemon that times out forever must still trigger
    watchdog replacement/exit once timeout_serving_grace elapses."""
    fired_at: list[float] = []
    dead: list[str] = []
    wd, _, clock = _make(
        probe_serving=lambda: "timeout",
        interval=5.0,
        serving_grace=15.0,
        timeout_serving_grace=60.0,
    )

    def on_dead(reason: str) -> None:
        fired_at.append(clock.t)
        dead.append(reason)

    wd._on_dead = on_dead
    wd.run()
    assert len(dead) == 1
    assert "stopped serving for 60s" in dead[0]
    # First timeout at t=5s, 60s grace elapses at t=65s.
    assert fired_at == [65.0]


def test_windows_listener_loss_and_timeout_escalation_keep_fast_serving_grace() -> None:
    """Hard listener-loss failures and timeouts that escalate into hard failures
    still fire on the fast 15s Windows serving_grace."""
    hard_fired_at: list[float] = []
    wd_hard, hard_dead, hard_clock = _make(
        probe_serving=lambda: "failed",
        interval=5.0,
        serving_grace=15.0,
        timeout_serving_grace=60.0,
    )
    def record_hard(reason: str) -> None:
        hard_fired_at.append(hard_clock.t)
        hard_dead.append(reason)

    wd_hard._on_dead = record_hard
    wd_hard.run()
    assert len(hard_dead) == 1
    assert hard_fired_at == [20.0]

    # Timeouts at t=5, 10, 15 (10s elapsed) then listener dies ("failed") at t=20 (15s elapsed).
    seq = iter(["timeout", "timeout", "timeout", "failed"])
    esc_fired_at: list[float] = []
    wd_esc, esc_dead, esc_clock = _make(
        probe_serving=lambda: next(seq, "failed"),
        interval=5.0,
        serving_grace=15.0,
        timeout_serving_grace=60.0,
    )

    def record_esc(reason: str) -> None:
        esc_fired_at.append(esc_clock.t)
        esc_dead.append(reason)

    wd_esc._on_dead = record_esc
    wd_esc.run()
    assert len(esc_dead) == 1
    assert esc_fired_at == [20.0]


def test_classified_health_probe_distinguishes_live_timeout_from_listener_loss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise real loopback HTTP responses: a slow live server yields 'timeout'
    then 'ok', while non-200 and a closed listener yield 'failed'."""
    import http.server
    import urllib.error

    from agent_bridge import watchdog

    release_slow = threading.Event()
    slow_entered = threading.Event()
    modes = iter(["slow", "ok", "503"])

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            mode = next(modes, "ok")
            if mode == "slow":
                slow_entered.set()
                release_slow.wait(timeout=5.0)
            status = 503 if mode == "503" else 200
            body = b'{"status":"ok","probe":"liveness"}' if status == 200 else b'{"status":"err"}'
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
                pass

        def log_message(self, _format: str, *_args: object) -> None:
            return None

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    probe = watchdog._make_classified_health_probe("127.0.0.1", port, timeout=0.15)
    try:
        assert probe() == "timeout"
        assert slow_entered.is_set()
        release_slow.set()
        assert probe() == "ok"
        assert probe() == "failed"
    finally:
        release_slow.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)

    # Dead listener (connection refused or connect-phase URLError timeout on Windows)
    # must classify as hard failure so Proactor listener loss keeps fast 15s recovery.
    assert probe() == "failed"

    # Connect-phase URLError wrapping TimeoutError also classifies as hard failure.
    def _connect_timeout(*_a: object, **_kw: object) -> Any:
        raise urllib.error.URLError(TimeoutError("connect timed out"))

    monkeypatch.setattr(urllib.request, "urlopen", _connect_timeout)
    assert probe() == "failed"


def test_resolve_async_refreshes_providers_off_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Provider manifest refresh inside resolve_async must run off the event loop
    so concurrent liveness coroutines are never stalled."""
    import asyncio

    from agent_bridge.agent_registry_common import AgentConfig
    from agent_bridge.agent_registry_discovery import DiscoveryResult
    from agent_bridge.agent_registry_resolver import AgentResolver

    resolver = AgentResolver({"demo": AgentConfig(name="demo", project="demo", cwd=".")}, {})
    resolver._provider_scan_ts = 0.0
    resolver._provider_scan_ttl = 60.0

    scan_entered = threading.Event()
    release_scan = threading.Event()
    scan_thread: list[threading.Thread] = []
    loop_thread = threading.current_thread()

    def slow_scan(*, force: bool = False) -> DiscoveryResult:
        scan_thread.append(threading.current_thread())
        scan_entered.set()
        assert release_scan.wait(timeout=5.0)
        return DiscoveryResult(ok=True)

    monkeypatch.setattr(resolver, "_scan_provider_report", slow_scan)

    async def exercise() -> tuple[bool, str | None]:
        resolve_task = asyncio.create_task(resolver.resolve_async("demo"))
        # Wait on the event loop while the worker thread is blocked in slow_scan:
        # if resolve_async ran synchronously on the loop, this sibling coroutine could never run.
        for _ in range(200):
            if scan_entered.is_set():
                break
            await asyncio.sleep(0.01)
        sibling_ran_while_scanning = scan_entered.is_set() and not resolve_task.done()
        release_scan.set()
        target = await resolve_task
        return sibling_ran_while_scanning, target.project

    sibling_ok, project = asyncio.run(exercise())
    assert sibling_ok is True
    assert project == "demo"
    assert scan_thread and scan_thread[0] is not loop_thread


def test_cached_resolve_async_bypasses_occupied_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Within the provider scan TTL, cached/static resolve_async returns on the
    event loop without waiting for a worker from an occupied default executor."""
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    from agent_bridge.agent_registry_common import AgentConfig
    from agent_bridge.agent_registry_resolver import AgentResolver

    resolver = AgentResolver({"demo": AgentConfig(name="demo", project="demo", cwd=".")}, {})
    resolver._provider_scan_ts = time.monotonic()
    resolver._provider_scan_ttl = 60.0

    def forbidden_scan(*, force: bool = False) -> Any:
        pytest.fail("TTL fast path should not invoke _scan_provider_report")

    monkeypatch.setattr(resolver, "_scan_provider_report", forbidden_scan)

    worker_started = threading.Event()
    release_worker = threading.Event()

    def occupy_worker() -> None:
        worker_started.set()
        release_worker.wait(timeout=5.0)

    async def exercise() -> str | None:
        loop = asyncio.get_running_loop()
        with ThreadPoolExecutor(max_workers=1) as single_worker:
            loop.set_default_executor(single_worker)
            blocker = loop.run_in_executor(None, occupy_worker)
            for _ in range(200):
                if worker_started.is_set():
                    break
                await asyncio.sleep(0.01)
            assert worker_started.is_set()
            try:
                target = await asyncio.wait_for(resolver.resolve_async("demo"), timeout=1.0)
                return target.project
            finally:
                release_worker.set()
                await blocker

    assert asyncio.run(exercise()) == "demo"


def test_concurrent_expired_ttl_resolve_async_coalesces_single_scan_across_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent expired-TTL callers share one in-flight provider scan, do not
    mark the TTL fresh early, and survive one caller cancelling its wait."""
    import asyncio

    from agent_bridge.agent_registry_common import AgentConfig
    from agent_bridge.agent_registry_discovery import DiscoveryResult
    from agent_bridge.agent_registry_resolver import AgentResolver

    resolver = AgentResolver({"demo": AgentConfig(name="demo", project="demo", cwd=".")}, {})
    resolver._provider_scan_ts = 0.0
    resolver._provider_scan_ttl = 60.0

    scan_entered = threading.Event()
    release_scan = threading.Event()
    scan_calls = 0

    def slow_scan(*, force: bool = False) -> DiscoveryResult:
        nonlocal scan_calls
        scan_calls += 1
        scan_entered.set()
        assert release_scan.wait(timeout=5.0)
        resolver._provider_scan_ts = time.monotonic()
        return DiscoveryResult(ok=True)

    monkeypatch.setattr(resolver, "_scan_provider_report", slow_scan)

    async def exercise() -> tuple[int, list[str | None]]:
        first = asyncio.create_task(resolver.resolve_async("demo"))
        for _ in range(200):
            if scan_entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert scan_entered.is_set()
        # TTL must still be expired while the scan is in flight.
        assert resolver._provider_scan_ts == 0.0

        second = asyncio.create_task(resolver.resolve_async("demo"))
        third = asyncio.create_task(resolver.resolve_async("demo"))
        await asyncio.sleep(0.02)

        # Cancelling the first waiter must not cancel the shared scan for peers.
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        release_scan.set()
        results = await asyncio.gather(second, third)
        return scan_calls, [target.project for target in results]

    calls, projects = asyncio.run(exercise())
    assert calls == 1
    assert projects == ["demo", "demo"]
    assert resolver._provider_refresh_state is not None
    assert resolver._provider_refresh_state.task is None


def test_hung_provider_scan_abandons_after_timeout_recovers_and_rejects_late_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hung provider scan times out cleanly for waiters, releases its slot so a
    subsequent caller recovers with a fresh scan, and discards any late report."""
    import asyncio

    from agent_bridge.agent_registry_common import AgentConfig
    from agent_bridge.agent_registry_discovery import DiscoveryResult
    from agent_bridge.agent_registry_resolver import AgentResolver

    resolver = AgentResolver({"demo": AgentConfig(name="demo", project="demo", cwd=".")}, {})
    resolver._provider_scan_ts = 0.0
    resolver._provider_scan_ttl = 60.0
    resolver._provider_refresh_timeout = 0.1  # type: ignore[attr-defined]

    first_started = threading.Event()
    release_first = threading.Event()
    applied_reports: list[object] = []
    scan_number = 0

    def scan(*, force: bool = False) -> tuple[object, int]:
        nonlocal scan_number
        scan_number += 1
        current = scan_number
        if current == 1:
            first_started.set()
            assert release_first.wait(timeout=5.0)
            return ("stale-report-1", 0)
        return ("fresh-report-2", 0)

    def apply_report(report: object, _gen: int) -> DiscoveryResult:
        applied_reports.append(report)
        resolver._provider_scan_ts = time.monotonic()
        return DiscoveryResult(ok=True)

    monkeypatch.setattr(resolver, "_scan_provider_report", scan)
    monkeypatch.setattr(resolver, "_apply_provider_report", apply_report)

    async def exercise() -> tuple[DiscoveryResult, DiscoveryResult, str | None]:
        # First refresh hangs and returns a bounded failure after _provider_refresh_timeout.
        first_result = await resolver.refresh_provider_resolvers_async()
        assert first_started.is_set()
        assert first_result.ok is False and first_result.raised is True
        assert resolver._provider_refresh_state.task is None

        # Second caller recovers immediately while the first scan is still blocked.
        second_result = await resolver.refresh_provider_resolvers_async()
        target = await resolver.resolve_async("demo")

        # Unblock the abandoned first scan and let its late callback run; its report must be rejected.
        release_first.set()
        await asyncio.sleep(0.05)
        return first_result, second_result, target.project

    first_res, second_res, project = asyncio.run(exercise())
    assert first_res == DiscoveryResult(ok=False, raised=True)
    assert second_res == DiscoveryResult(ok=True)
    assert project == "demo"
    assert applied_reports == ["fresh-report-2"]
