"""Suite ownership changes leave unrelated maintenance and failures truthful."""

from __future__ import annotations

from contextlib import nullcontext
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from zdd.cutover_lock import CutoverLock

from agent_machines import automatic_update_ownership as ownership
from agent_machines import self_update, self_update_state, self_update_suite
from agent_machines.self_update_types import CommandResult, StepResult


@pytest.fixture(autouse=True)
def isolated_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path / "manager"))
    monkeypatch.setattr(
        self_update, "sweep_repo_paths",
        lambda *args, **kwargs: [StepResult("git-pull", "ok", "sync preserved")],
    )


def write_policy(home: Path, owner: str) -> Path:
    path = ownership.ownership_policy_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": "copilot-extensions.automatic-updates", "version": 1,
        "owner": owner, "provenance": "explicit-user", "user_disabled": owner == "disabled",
        "interval_seconds": 3600, "project": "example" if owner == "manager" else None,
        "external_controller": "example-controller" if owner == "external" else None,
    }
    path.write_text("{}" if owner == "refused" else json.dumps(payload), encoding="utf-8")
    return path


@pytest.mark.parametrize("owner", [None, "manager", "external", "disabled", "refused"])
def test_sweep_preserves_sync_and_restore_when_suite_belongs_elsewhere(
    tmp_path: Path, owner: str | None,
) -> None:
    path = write_policy(tmp_path, owner) if owner is not None else None
    before = path.read_bytes() if path else None
    calls: list[list[str]] = []

    def runner(argv: list[str], **kwargs: Any) -> CommandResult:
        calls.append(argv)
        return CommandResult(argv, 0, "ok")

    result = self_update.run_tier("sweep", opted_in=True, runner=runner, home=tmp_path)
    assert result.steps[0].name == "git-pull"
    assert calls[-1] == [
        "agent-machines", "restore", "--apply", "--all-projects", "--maintenance-safe",
    ]
    assert any(call[0] == "agent-worktrees" for call in calls) is (owner is None)
    assert result.status == ("error" if owner == "refused" else "ok")
    if path:
        assert path.read_bytes() == before
        step = next(step for step in result.steps if step.name == "suite-update-ownership")
        assert step.status == ("error" if owner == "refused" else "skipped")
    if owner == "refused":
        assert result.success_at is None


def test_ownership_is_read_after_the_enrollment_transaction_is_acquired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert ownership.read_update_ownership(tmp_path).state == "standalone"
    real_transaction = ownership.suite_update_transaction

    def enrollment_wins(home: Path | None) -> CutoverLock:
        write_policy(tmp_path, "manager")
        return real_transaction(home)

    monkeypatch.setattr(self_update_suite, "suite_update_transaction", enrollment_wins)
    result = self_update_suite.run_suite_updates(
        ["example"], home=tmp_path,
        runner=lambda *args, **kwargs: pytest.fail("enrollment won; no legacy updater"),
    )
    assert result.status == "ok" and result.steps[0].status == "skipped"


def test_contended_suite_transaction_defers_only_suite_phase(
    tmp_path: Path,
) -> None:
    previous = "2026-01-01T00:00:00+00:00"
    self_update_state.write_status(tmp_path, "sweep", success=previous)
    calls: list[list[str]] = []

    def runner(argv: list[str], **kwargs: Any) -> CommandResult:
        calls.append(argv)
        return CommandResult(argv, 0, "ok")

    with ownership.suite_update_transaction(tmp_path):
        result = self_update.run_tier("sweep", opted_in=True, runner=runner, home=tmp_path)
    assert result.status == "deferred" and result.success_at is None
    assert len(calls) == 1 and calls[0][:2] == ["agent-machines", "restore"]
    assert self_update_state.tier_status(tmp_path, "sweep").last_success == previous


def test_unavailable_transaction_preserves_maintenance_without_claiming_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable(home: Path | None) -> CutoverLock:
        raise PermissionError("fixture transaction is unavailable")

    monkeypatch.setattr(self_update_suite, "suite_update_transaction", unavailable)
    calls: list[list[str]] = []

    def runner(argv: list[str], **kwargs: Any) -> CommandResult:
        calls.append(argv)
        return CommandResult(argv, 0)

    result = self_update.run_tier("sweep", opted_in=True, runner=runner, home=tmp_path)
    assert result.status == "error" and result.success_at is None
    assert len(calls) == 1 and calls[0][:2] == ["agent-machines", "restore"]


@pytest.mark.parametrize("failure", ["error", "inhibited", "exception"])
def test_attempted_suite_failure_still_prevents_restore(
    tmp_path: Path, failure: str,
) -> None:
    calls: list[list[str]] = []

    def runner(argv: list[str], **kwargs: Any) -> CommandResult:
        calls.append(argv)
        if failure == "exception":
            raise OSError("fixture update outcome unavailable")
        if failure == "inhibited":
            return CommandResult(argv, 3, "automatic-update KillSwitch active; nothing ran")
        return CommandResult(argv, 1, "fixture update failed")

    result = self_update.run_tier("sweep", opted_in=True, runner=runner, home=tmp_path)
    assert result.status == ("noop" if failure == "inhibited" else "error")
    assert result.success_at is None and len(calls) == 1
    assert calls[0][0] == "agent-worktrees"
    assert not any(step.name == "restore" for step in result.steps)
    with ownership.suite_update_transaction(tmp_path):
        pass


def test_watchdog_does_not_read_suite_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(self_update, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(
        self_update_suite, "read_update_ownership",
        lambda *args: pytest.fail("watchdog does not depend on suite ownership"),
    )
    monkeypatch.setattr(
        self_update, "ensure_watchdog",
        lambda **kwargs: [StepResult("dtssh-launcher", "ok")],
    )
    result = self_update.run_tier(
        "watchdog", opted_in=True, home=tmp_path,
        host_healer=lambda: StepResult("dtssh-host-health", "ok"),
        mesh_refresher=lambda: StepResult("mesh", "ok"),
    )
    assert result.ok
    assert [step.name for step in result.steps] == ["dtssh-launcher", "dtssh-host-health", "mesh"]


@pytest.mark.parametrize("error", [OSError, RuntimeError, ValueError])
def test_second_project_exception_retains_the_completed_update_step(
    tmp_path: Path, error: type[Exception],
) -> None:
    def runner(argv: list[str], **kwargs: Any) -> CommandResult:
        if argv[2] == "second":
            raise error("fixture second update outcome unavailable")
        return CommandResult(argv, 0)

    result = self_update_suite.run_suite_updates(
        ["second", "first"], runner=runner, home=tmp_path,
    )
    assert result.status == "error" and result.blocks_restore
    assert [(step.name, step.status) for step in result.steps] == [
        ("update:first", "changed"), ("suite-update", "error"),
    ]


@pytest.mark.parametrize("fault,restore_code,expected,original_detail", [
    ("permission", 5, "error", "fixture admission denied"),
    ("invalid-policy", 5, "error", "policy refused"),
    ("permission", 2, "error", "fixture admission denied"),
    ("contended", 2, "error", "transaction is held"),
    ("contended", 5, "deferred", "transaction is held"),
])
def test_combined_phase_outcome_preserves_errors_and_each_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    fault: str, restore_code: int, expected: str, original_detail: str,
) -> None:
    if fault == "permission":
        def unavailable(home: Path | None) -> CutoverLock:
            raise PermissionError("fixture admission denied")

        monkeypatch.setattr(self_update_suite, "suite_update_transaction", unavailable)
    elif fault == "invalid-policy":
        write_policy(tmp_path, "refused")
    previous = "2026-01-01T00:00:00+00:00"
    self_update_state.write_status(tmp_path, "sweep", success=previous)
    calls: list[list[str]] = []

    def runner(argv: list[str], **kwargs: Any) -> CommandResult:
        calls.append(argv)
        assert argv[:2] == ["agent-machines", "restore"]
        return CommandResult(argv, restore_code, "fixture restore outcome")

    hold = ownership.suite_update_transaction(tmp_path) if fault == "contended" else nullcontext()
    with hold:
        result = self_update.run_tier("sweep", opted_in=True, home=tmp_path, runner=runner)
    assert result.status == expected and result.success_at is None
    assert original_detail in result.detail and "fixture restore outcome" in result.detail
    assert len(calls) == 1
    assert self_update_state.tier_status(tmp_path, "sweep").last_success == previous
