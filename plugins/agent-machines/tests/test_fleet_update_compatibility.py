"""Fleet dispatch shares one budget across negotiation and the selected update."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from agent_machines import fleet_update as fleet
from agent_machines import fleet_update_state as state
from agent_machines.fleet_update_lock import TierLock

from ._manager_compatibility_helpers import (
    ManagerProtocol,
    default_policy,
    installed_manager,
)


@dataclass
class Clock:
    now: float = 100.0

    def __call__(self) -> float:
        return self.now


@dataclass
class TimedManager:
    protocol: ManagerProtocol
    clock: Clock
    exhaust_after: int | None = None
    timeouts: list[float] = field(default_factory=list)

    def __call__(self, argv: list[str], *, timeout: float) -> fleet.CommandResult:
        args = self.protocol.installation.arguments(argv)
        self.timeouts.append(timeout)
        result = self.protocol(argv, timeout=3600 if args[0] == "update" else 60)
        self.clock.now += 10
        if len(self.timeouts) == self.exhaust_after:
            self.clock.now = 3700.0
        return result


@pytest.mark.parametrize("guarded", [False, True])
def test_fleet_uses_one_budget_for_old_and_new_receivers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guarded: bool,
) -> None:
    installation = installed_manager(tmp_path, monkeypatch, retained=guarded)
    clock = Clock()
    monkeypatch.setattr(fleet, "monotonic", clock, raising=False)
    runner = TimedManager(ManagerProtocol(installation, guarded), clock)
    result = fleet.run_tier("sweep", opted_in=True, runner=runner, home=installation.home)
    probes = 3 if guarded else 4
    assert result.status == "ok", result.detail
    assert runner.timeouts == [60] * probes + [3600 - 10 * probes]
    assert result.steps[0].status == "changed"
    assert result.steps[0].command == runner.protocol.updates[0]
    assert ("--automatic-trigger" in runner.protocol.updates[0]) is guarded
    assert len(runner.protocol.updates) == 1
    assert result.success_at is not None
    assert state.tier_status(installation.home, "sweep").last_success == result.success_at


@pytest.mark.parametrize(("guarded", "exhaust_after"), [
    (True, 1), (True, 3), (False, 2), (False, 4),
])
def test_exhausted_probe_budget_prevents_any_further_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guarded: bool, exhaust_after: int,
) -> None:
    installation = installed_manager(tmp_path, monkeypatch, retained=guarded)
    clock = Clock()
    monkeypatch.setattr(fleet, "monotonic", clock, raising=False)
    runner = TimedManager(ManagerProtocol(installation, guarded), clock, exhaust_after)
    previous = "2026-01-01T00:00:00+00:00"
    state.write_status(installation.home, "sweep", success=previous)
    result = fleet.run_tier("sweep", opted_in=True, runner=runner, home=installation.home)
    assert result.status == "error"
    assert "deadline exhausted before dispatch" in result.detail
    assert len(runner.timeouts) == exhaust_after
    assert runner.protocol.updates == []
    assert result.success_at is None
    assert state.tier_status(installation.home, "sweep").last_success == previous
    with TierLock(tier="sweep", home=installation.home) as lock:
        assert lock.acquire()[0]


def test_lock_admission_consumes_the_same_budget_before_first_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    installation = installed_manager(tmp_path, monkeypatch)
    clock = Clock()
    monkeypatch.setattr(fleet, "monotonic", clock, raising=False)
    acquire = TierLock.acquire

    def slow_acquire(lock: TierLock) -> tuple[bool, str]:
        result = acquire(lock)
        clock.now += 3600
        return result

    monkeypatch.setattr(TierLock, "acquire", slow_acquire)
    runner = TimedManager(ManagerProtocol(installation, False), clock)
    result = fleet.run_tier("sweep", opted_in=True, runner=runner, home=installation.home)
    assert result.status == "error"
    assert "deadline exhausted before dispatch" in result.detail
    assert runner.timeouts == [] and runner.protocol.calls == []
    assert result.attempted_at is not None and result.success_at is None
    assert not state.lock_path("sweep", installation.home).exists()


def test_fractional_remaining_budget_is_not_rounded_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    installation = installed_manager(tmp_path, monkeypatch, retained=True)
    clock = Clock()
    monkeypatch.setattr(fleet, "monotonic", clock)
    protocol = ManagerProtocol(installation, True, budgeted=True)
    timeouts: list[float] = []

    def run(argv: list[str], *, timeout: float) -> fleet.CommandResult:
        timeouts.append(timeout)
        outcome = protocol(argv, timeout=timeout)
        if installation.arguments(argv) == ["automatic-updates", "ownership", "--json"]:
            clock.now = 3699.75
        return outcome

    result = fleet.run_tier("sweep", opted_in=True, runner=run, home=installation.home)
    assert result.status == "ok", result.detail
    assert timeouts == [60, 60, 60, 0.25]
    assert len(protocol.updates) == 1


def test_missing_selection_never_falls_back_to_an_ambient_manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path / ".worktree-manager"))
    calls: list[list[str]] = []

    def run(argv: list[str], *, timeout: float) -> fleet.CommandResult:
        calls.append(argv)
        return fleet.CommandResult(argv, 0, "an ambient Manager must not run")

    result = fleet.run_tier("sweep", opted_in=True, runner=run, home=tmp_path)
    assert result.status == "error" and calls == []
    assert result.steps[0].command is None
    assert result.success_at is None


@pytest.mark.parametrize("owner", ["manager", "external", "disabled", "malformed"])
def test_declared_owner_or_invalid_policy_never_calls_manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str,
) -> None:
    installation = installed_manager(tmp_path, monkeypatch)
    clock = Clock()
    monkeypatch.setattr(fleet, "monotonic", clock, raising=False)
    policy = {
        **default_policy(), "owner": owner,
        "project": "example" if owner == "manager" else None,
        "external_controller": "example-controller" if owner == "external" else None,
    }
    (installation.root / "automatic-updates.json").write_text(
        "{" if owner == "malformed" else json.dumps(policy), encoding="utf-8",
    )
    previous = "2026-01-01T00:00:00+00:00"
    state.write_status(installation.home, "sweep", success=previous)
    runner = TimedManager(ManagerProtocol(installation, False), clock)
    result = fleet.run_tier("sweep", opted_in=True, runner=runner, home=installation.home)
    assert result.status == ("error" if owner == "malformed" else "deferred")
    assert result.steps[0].status == result.status
    assert result.steps[0].command is None
    assert runner.protocol.calls == []
    assert result.attempted_at is None and result.success_at is None
    assert state.tier_status(installation.home, "sweep").last_attempt is None
    assert state.tier_status(installation.home, "sweep").last_success == previous


@pytest.mark.parametrize("guarded", [False, True])
@pytest.mark.parametrize("failure", ["returned-timeout", "transport", "contention"])
def test_uncertain_or_deferred_update_preserves_command_without_retry_or_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guarded: bool, failure: str,
) -> None:
    installation = installed_manager(tmp_path, monkeypatch, retained=guarded)
    clock = Clock()
    monkeypatch.setattr(fleet, "monotonic", clock, raising=False)

    def update(argv: list[str]) -> fleet.CommandResult:
        if failure == "transport":
            raise subprocess.TimeoutExpired(argv, 3590)
        return fleet.CommandResult(
            argv, 124 if failure == "returned-timeout" else 5, "", "fixture outcome",
        )

    runner = TimedManager(ManagerProtocol(installation, guarded, update=update), clock)
    previous = "2026-01-01T00:00:00+00:00"
    state.write_status(installation.home, "sweep", success=previous)
    result = fleet.run_tier("sweep", opted_in=True, runner=runner, home=installation.home)
    assert result.status == ("deferred" if failure == "contention" else "error")
    assert len(runner.protocol.updates) == 1
    assert result.steps[0].command == runner.protocol.updates[0]
    assert result.steps[0].status == result.status
    if failure != "contention":
        assert "unconfirmed" in result.detail
    assert result.success_at is None
    assert state.tier_status(installation.home, "sweep").last_success == previous
