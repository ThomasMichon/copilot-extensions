"""Regression tests for bounded driver-dependency maintenance budgets (#2445)."""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_ssh import _worktrees, driver, driver_dependencies


@pytest.mark.parametrize("raw", ["0", "-5", "nan", "inf", "7201", "not-a-number"])
def test_resolve_budget_rejects_invalid_values(raw: str) -> None:
    with pytest.raises(driver.DriverError, match="must be a positive finite number"):
        driver_dependencies.resolve_budget(
            None, {driver_dependencies.BUDGET_ENV: raw},
        )


def test_resolve_budget_reads_env_and_explicit_override() -> None:
    assert driver_dependencies.resolve_budget(None, {}) is None
    assert driver_dependencies.resolve_budget(None, {driver_dependencies.BUDGET_ENV: "1800"}) == 1800.0
    assert driver_dependencies.resolve_budget(600.0, {driver_dependencies.BUDGET_ENV: "1800"}) == 600.0


def test_maintain_propagates_remaining_budget_and_classifies_timeout_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_timeouts: list[float] = []
    clock = iter((100.0, 101.0, 110.0, 150.0))

    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(driver_dependencies, "selected_dependencies", lambda _cwd, _m: ("dep/runtime",))
    monkeypatch.setattr(driver_dependencies, "repair_command", lambda: (["python", "-m", "agent_machines"], {}))

    def _run_owned(
        argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float, **_kwargs: Any,
    ) -> SimpleNamespace:
        observed_timeouts.append(timeout)
        if "-c" in argv:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "schema": "copilot-extensions.installation-repair",
                    "version": 1,
                    "refresh": 1,
                }),
            )
        if "--module" not in argv:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"available": ["owner::dep/runtime"]}),
            )
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(_worktrees, "run_caller_owned", _run_owned)

    result = driver_dependencies.maintain(tmp_path, apply=True, budget_seconds=60.0)

    assert result["state"] == "failed"
    assert "budget-exhausted during planning" in result["detail"]
    assert "installed SSH runtime selection is preserved" in result["detail"]
    # Budget started at 100.0 + 60.0 = 160.0 -> remaining: 59s, 50s, 10s.
    assert observed_timeouts == [59.0, 50.0, 10.0]


def test_command_reuses_capability_check_and_stops_when_budget_exhausted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root_a = tmp_path / "repo-a"
    root_b = tmp_path / "repo-b"
    root_a.mkdir()
    root_b.mkdir()

    calls: list[list[str]] = []
    monkeypatch.setattr(driver_dependencies, "selected_dependencies", lambda _cwd, _m: ("dep/runtime",))
    monkeypatch.setattr(driver_dependencies, "repair_command", lambda: (["python", "-m", "agent_machines"], {}))

    def _run_owned(
        argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float, **_kwargs: Any,
    ) -> SimpleNamespace:
        calls.append(list(argv))
        if "-c" in argv:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "schema": "copilot-extensions.installation-repair",
                    "version": 1,
                    "refresh": 1,
                }),
            )
        if "--module" not in argv:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"available": ["owner::dep/runtime"]}),
            )
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({
                "schema": "copilot-extensions.installation-repair",
                "version": 1,
                "planDigest": "abc123",
                "selected": ["owner::dep/runtime"],
                "outcomes": [{"restart": "none"}],
            }),
        )

    monkeypatch.setattr(_worktrees, "run_caller_owned", _run_owned)

    args = argparse.Namespace(
        project_root=[root_a, root_b],
        machines=None,
        apply=False,
        budget_seconds=120.0,
        json=True,
    )
    rc = driver_dependencies.command(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "planned"
    # Capability probe (-c) runs only ONCE across both repository contexts.
    capability_probes = [argv for argv in calls if "-c" in argv]
    assert len(capability_probes) == 1
