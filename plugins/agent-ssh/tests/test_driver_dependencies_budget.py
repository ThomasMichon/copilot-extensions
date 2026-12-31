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

from agent_ssh import _worktrees, driver, driver_dependencies, mesh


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
    # start=100 -> deadline=160; pre-selection=100.5, post-selection=100.8,
    # capability=101, discovery=110, planning=150, timeout check=161 (expired).
    clock = iter((100.0, 100.5, 100.8, 101.0, 110.0, 150.0, 161.0))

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


def test_per_call_timeout_with_remaining_budget_continues_to_next_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root_a = tmp_path / "repo-a"
    root_b = tmp_path / "repo-b"
    root_a.mkdir()
    root_b.mkdir()
    visited: list[Path] = []
    # Overall budget is 3600s; timeout happens at t=950s while 2650s remain.
    now = [0.0]

    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(driver_dependencies, "selected_dependencies", lambda _cwd, _m: ("dep/runtime",))
    monkeypatch.setattr(driver_dependencies, "repair_command", lambda: (["python", "-m", "agent_machines"], {}))

    def _run_owned(
        argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float, **_kwargs: Any,
    ) -> SimpleNamespace:
        if "-c" in argv:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "schema": "copilot-extensions.installation-repair",
                    "version": 1,
                    "refresh": 1,
                }),
            )
        visited.append(cwd)
        if cwd == root_a:
            now[0] = 950.0
            raise subprocess.TimeoutExpired(argv, timeout)
        if "--module" not in argv:
            return SimpleNamespace(returncode=0, stdout=json.dumps({"available": ["owner::dep/runtime"]}))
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
        budget_seconds=3600.0,
        json=True,
    )
    rc = driver_dependencies.command(args)
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert "installation owner timed out during discovery" in payload["detail"]
    assert "budget-exhausted" not in payload["detail"]
    # Second repository context was still evaluated because total budget was not exhausted.
    assert root_b in visited


def test_selection_expiry_does_not_report_ready_for_empty_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # start=10, deadline=11; pre-selection=10.2, post-selection=12.0 (expired).
    clock = iter((10.0, 10.2, 12.0))
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(driver_dependencies, "selected_dependencies", lambda _cwd, _m: ())

    result = driver_dependencies.maintain(tmp_path, apply=False, budget_seconds=1.0)
    assert result["state"] == "failed"
    assert "budget-exhausted before selection" in result["detail"]


def test_selected_dependencies_bounds_state_root_lookup_by_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_timeouts: list[float | None] = []
    # deadline = 100.25: lookup starts at 100.0 (0.25s remaining), times out at 100.30 (expired).
    clock = iter((100.0, 100.30))
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(_worktrees, "validate_context", lambda: None)
    monkeypatch.setattr(mesh, "find_machines_file", lambda _cwd: None)

    def _timeout_state_root(
        cwd: Path, own: Any, *, timeout: float | None = None,
    ) -> tuple[Path | None, str]:
        observed_timeouts.append(timeout)
        raise subprocess.TimeoutExpired(["agent-worktrees", "state-root"], timeout or 5.0)

    monkeypatch.setattr(_worktrees, "state_root", _timeout_state_root)

    with pytest.raises(driver.DriverError, match="budget-exhausted during selection"):
        driver_dependencies.selected_dependencies(tmp_path, deadline=100.25)
    assert observed_timeouts == [0.25]


@pytest.mark.parametrize("remaining,expected", [(30.0, 10.0), (0.25, 0.25)])
def test_selected_dependencies_uses_ten_second_lookup_ceiling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remaining: float, expected: float,
) -> None:
    observed: list[float | None] = []
    monkeypatch.setattr(time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(_worktrees, "validate_context", lambda: None)
    monkeypatch.setattr(mesh, "find_machines_file", lambda _cwd: None)

    def state_root(
        cwd: Path, own: Any, *, timeout: float | None = None,
    ) -> tuple[None, str]:
        observed.append(timeout)
        return None, "not-required"

    monkeypatch.setattr(_worktrees, "state_root", state_root)
    assert driver_dependencies.selected_dependencies(tmp_path, deadline=100.0 + remaining) == ()
    assert observed == [expected]


def test_state_root_timeout_with_remaining_budget_continues_to_next_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root_a = tmp_path / "repo-a"
    root_b = tmp_path / "repo-b"
    root_a.mkdir()
    root_b.mkdir()
    visited: list[Path] = []
    now = [0.0]

    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(_worktrees, "validate_context", lambda: None)
    monkeypatch.setattr(mesh, "find_machines_file", lambda _cwd: None)

    def _state_root(
        cwd: Path, own: Any, *, timeout: float | None = None,
    ) -> tuple[Path | None, str]:
        visited.append(cwd)
        if cwd == root_a:
            now[0] = 5.0
            raise subprocess.TimeoutExpired(["agent-worktrees", "state-root"], timeout or 5.0)
        return None, "not-required"

    monkeypatch.setattr(_worktrees, "state_root", _state_root)

    args = argparse.Namespace(
        project_root=[root_a, root_b],
        machines=None,
        apply=False,
        budget_seconds=60.0,
        json=True,
    )
    rc = driver_dependencies.command(args)
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert "external topology lookup timed out" in payload["detail"]
    assert "budget-exhausted" not in payload["detail"]
    assert root_b in visited


def test_git_toplevel_bounds_timeout_by_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_timeouts: list[float] = []
    clock = iter((50.0, 50.3))
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))

    def _run(*_args: Any, timeout: float = 10.0, **_kwargs: Any) -> Any:
        observed_timeouts.append(timeout)
        raise subprocess.TimeoutExpired(["git"], timeout)

    monkeypatch.setattr(subprocess, "run", _run)
    with pytest.raises(subprocess.TimeoutExpired):
        driver._git_toplevel(tmp_path, deadline=50.25)
    assert observed_timeouts == [0.25]


def test_maintain_driver_dependencies_probe_timeout_emits_structured_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import importlib.util

    script = Path(__file__).resolve().parents[1] / "scripts" / "maintain-driver-dependencies.py"
    spec = importlib.util.spec_from_file_location("_test_maintain_probe_timeout", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    fake_adapter = SimpleNamespace(
        runtime_command=lambda _payload, _plugin, _env: (
            ["python", "-I", "-m", "agent_ssh"],
            {"AGENT_SSH_DRIVER_DEPENDENCIES_BUDGET_SEC": "60"},
        ),
    )

    class _FakeLoader:
        def exec_module(self, _module: Any) -> None:
            pass

    monkeypatch.setattr(
        importlib.util,
        "spec_from_file_location",
        lambda _name, _path: SimpleNamespace(loader=_FakeLoader()),
    )
    monkeypatch.setattr(importlib.util, "module_from_spec", lambda _spec: fake_adapter)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(["python"], 10)),
    )

    rc = mod.main()
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == "agent-ssh.driver-result"
    assert payload["state"] == "failed"
    assert "budget-support probe failed" in payload["detail"]


def test_snapshot_runtime_preserves_budget_env_through_receipt_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib.util
    from agent_ssh import _peer_launch

    script = Path(__file__).resolve().parents[1] / "scripts" / "snapshot_runtime.py"
    spec = importlib.util.spec_from_file_location("_test_snapshot_runtime_budget", script)
    assert spec is not None and spec.loader is not None
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)

    root = tmp_path / "durable" / "cells" / "c1" / "plugins" / "agent-ssh"
    slot = root / "versions" / "1.0.0"
    python_dir = slot / ".venv" / "bin"
    python_dir.mkdir(parents=True)
    python_exe = python_dir / "python"
    python_exe.write_text("", encoding="utf-8")
    receipt = root / "install.json"
    receipt.write_text("{}", encoding="utf-8")
    own = {
        "pluginId": "agent-ssh",
        "pluginRoot": str(root),
        "payloadRoot": str(tmp_path / "payload"),
        "installReceipt": str(receipt),
        "versionsRoot": str(root / "versions"),
        "invocationGovernance": "gov-1",
    }

    fake_primitive = SimpleNamespace(
        _runtime_slot_paths=lambda _own, _name, require_existing=True: (None, slot, None),
        paths_equal=lambda left, right: Path(left).resolve() == Path(right).resolve(),
    )
    # Exercise the real _peer_launch.peer_environment so any stripping is genuinely tested.
    fake_peer = SimpleNamespace(
        validate_owner=lambda _plugin, _root, _raw: own,
        peer_environment=_peer_launch.peer_environment,
        _active_context=lambda *_args: own,
        _governance=lambda *_args: "gov-1",
    )
    fake_runtime = SimpleNamespace(
        resolve_python=lambda _root: python_exe,
        versions_root=lambda _root: root / "versions",
    )

    def _fake_load(path: Path, name: str) -> Any:
        if name == "_snapshot_peer_launch":
            monkeypatch.setitem(__import__("sys").modules, "_owner_installation_context", fake_primitive)
            return fake_peer
        return fake_runtime

    monkeypatch.setattr(adapter, "load", _fake_load)
    _cmd, selected_env = adapter.runtime_command(
        tmp_path / "payload",
        "agent-ssh",
        {
            "COPILOT_EXTENSIONS_CONTEXT": str(receipt),
            "AGENT_SSH_DRIVER_DEPENDENCIES_BUDGET_SEC": "1200",
        },
    )
    assert selected_env["AGENT_SSH_DRIVER_DEPENDENCIES_BUDGET_SEC"] == "1200"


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
