"""Regression tests for coordinator access logging, exponential crash-loop backoff, and pool desired reuse."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agent_dispatch import server as server_mod
from agent_dispatch.supervisor_daemon import SupervisorDaemon
from agent_dispatch.supervisor_registration import ManagedUnit


class _Clock:
    def __init__(self, t: float = 0.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class _Proc:
    def __init__(self) -> None:
        self.rc: int | None = None
        self.terminated = False

    def poll(self) -> int | None:
        return self.rc

    def terminate(self) -> None:
        self.terminated = True
        self.rc = 0

    def wait(self, timeout: float | None = None) -> int:
        self.rc = 0 if self.rc is None else self.rc
        return self.rc

    def crash(self) -> None:
        self.rc = 1


class _Launcher:
    def __init__(self) -> None:
        self.procs: dict[str, list[_Proc]] = {}

    def launch(self, registration: dict[str, Any], spec_dir: Path) -> _Proc:
        p = _Proc()
        self.procs.setdefault(registration["id"], []).append(p)
        return p

    def latest(self, rid: str) -> _Proc:
        return self.procs[rid][-1]


class _Client:
    def __init__(self, regs: list[dict[str, Any]]) -> None:
        self._regs = regs
        self.list_calls = 0

    def list_registrations(self, **kwargs: Any) -> list[dict[str, Any]]:
        self.list_calls += 1
        return list(self._regs)


def _reg(rid: str) -> dict[str, Any]:
    return {
        "id": rid,
        "kind": "supervised-lane",
        "repo": "owner/repo",
        "label": "lbl",
        "machine": "host",
        "env": "default",
        "status": "active",
        "spec": {"repo": "owner/repo", "label": "lbl", "max_concurrent": 1, "max_attempts": 3},
    }


def test_rapid_crash_loop_applies_exponential_backoff_and_resets_after_healthy_uptime(
    tmp_path: Path,
) -> None:
    clock = _Clock(0.0)
    client = _Client([_reg("a")])
    launcher = _Launcher()
    daemon = SupervisorDaemon(
        client=client,
        launcher=launcher,  # type: ignore[arg-type]
        machine="host",
        env="default",
        clock=clock,
        restart_backoff=5.0,
        max_restarts=None,
    )

    # Initial launch at t=0
    s0 = daemon.reconcile_once()
    assert s0.started == ["a"]
    launcher.latest("a").crash()

    # 1st rapid crash at t=1 -> revived immediately, next backoff = 5s (until t=6)
    clock.t = 1.0
    s1 = daemon.reconcile_once()
    assert s1.revived == ["a"]
    launcher.latest("a").crash()

    # Observed crashed at t=2 (still in backoff until t=6)
    clock.t = 2.0
    assert daemon.reconcile_once().revived == []

    # 2nd rapid crash revived at t=6 -> next backoff = 10s (until t=16)
    clock.t = 6.0
    assert daemon.reconcile_once().revived == ["a"]
    launcher.latest("a").crash()

    # Observed crashed at t=7 (uptime = 1s), still backing off at t=15
    clock.t = 7.0
    assert daemon.reconcile_once().revived == []
    clock.t = 15.0
    assert daemon.reconcile_once().revived == []

    # 3rd rapid crash revived at t=16 -> next backoff = 20s (until t=36)
    clock.t = 16.0
    assert daemon.reconcile_once().revived == ["a"]
    launcher.latest("a").crash()

    # Keep escalating through 40s -> 80s -> 160s -> 300s cap (backoff wait must NOT reset!)
    for expected_delay, revive_t in [(40.0, 36.0), (80.0, 76.0), (160.0, 156.0), (300.0, 316.0), (300.0, 616.0)]:
        clock.t = revive_t - 1.0
        assert daemon.reconcile_once().revived == []
        clock.t = revive_t
        assert daemon.reconcile_once().revived == ["a"]
        unit = daemon._units["a"]
        assert isinstance(unit, ManagedUnit)
        assert unit.restart_after == pytest.approx(revive_t + expected_delay)
        launcher.latest("a").crash()
        # Observe exit 1s after start so crashed_at records actual ~1s uptime.
        clock.t = revive_t + 1.0
        assert daemon.reconcile_once().revived == []

    # Now let a revived unit survive >= 60s before crashing: backoff resets to base 5s!
    clock.t = 916.0
    assert daemon.reconcile_once().revived == ["a"]
    clock.t = 980.0
    launcher.latest("a").crash()
    assert daemon.reconcile_once().revived == ["a"]
    assert daemon._units["a"].rapid_crashes == 1
    assert daemon._units["a"].restart_after == pytest.approx(980.0 + 5.0)


def test_rapid_crash_loop_reaches_300s_ceiling_for_sub_default_base() -> None:
    clock = _Clock(0.0)
    client = _Client([_reg("a")])
    launcher = _Launcher()
    daemon = SupervisorDaemon(
        client=client,
        launcher=launcher,  # type: ignore[arg-type]
        machine="host",
        env="default",
        clock=clock,
        restart_backoff=1.0,
        max_restarts=None,
    )
    assert daemon.reconcile_once().started == ["a"]
    launcher.latest("a").crash()

    expected_delays = [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 64.0, 128.0, 256.0, 300.0, 300.0]
    t = 0.0
    for expected_delay in expected_delays:
        clock.t = t
        assert daemon.reconcile_once().revived == ["a"]
        unit = daemon._units["a"]
        assert unit.restart_after == pytest.approx(t + expected_delay)
        launcher.latest("a").crash()
        clock.t = t + 0.5
        assert daemon.reconcile_once().revived == []
        t += expected_delay


def test_uvicorn_access_log_defaults_off_and_honors_env_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENT_DISPATCH_ACCESS_LOG", raising=False)
    assert server_mod._uvicorn_access_log_enabled() is False
    monkeypatch.setenv("AGENT_DISPATCH_ACCESS_LOG", "1")
    assert server_mod._uvicorn_access_log_enabled() is True
    monkeypatch.setenv("AGENT_DISPATCH_ACCESS_LOG", "false")
    assert server_mod._uvicorn_access_log_enabled() is False
