"""Suite ownership does not disable independent machine maintenance."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agent_procutil.owned_process import OwnedCleanupError

from agent_machines import __main__ as machines_cli
from agent_machines import automatic_update_ownership as ownership
from agent_machines import runtime_repair, self_update, self_update_state, self_update_suite
from agent_machines import self_update_types
from agent_machines import reconcile, resources
from agent_machines.manifest import RequirementPackage
from agent_machines.discover import USER_SCOPE_NAME, user_package_root
from agent_machines.self_update_types import CommandResult, RunResult, StepResult
from agent_machines.self_update import sweep_repo_paths as real_sweep_repo_paths


@pytest.fixture(autouse=True)
def isolated_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path / "manager"))
    monkeypatch.setattr(
        self_update, "sweep_repo_paths",
        lambda *args, **kwargs: [StepResult("git-pull", "ok", "sync preserved")],
    )


def _write_policy(home: Path, owner: str) -> Path:
    path = ownership.ownership_policy_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}" if owner == "refused" else json.dumps({
        "schema": "copilot-extensions.automatic-updates", "version": 1,
        "owner": owner, "provenance": "explicit-user", "user_disabled": owner == "disabled",
        "interval_seconds": 3600, "project": "example" if owner == "manager" else None,
        "external_controller": "example-controller" if owner == "external" else None,
    }), encoding="utf-8")
    return path


@pytest.mark.parametrize("owner", [None, "manager", "external", "disabled", "refused"])
def test_sweep_keeps_sync_and_restore_independent(
    tmp_path: Path, owner: str | None,
) -> None:
    path = _write_policy(tmp_path, owner) if owner else None
    before = path.read_bytes() if path else None
    calls: list[list[str]] = []

    def runner(argv: list[str], **kwargs: Any) -> CommandResult:
        calls.append(argv)
        return CommandResult(argv, 0, "ok")

    result = self_update.run_tier("sweep", opted_in=True, home=tmp_path, runner=runner)
    assert result.steps[0].name == "git-pull"
    assert calls[-1][:2] == ["agent-machines", "restore"]
    assert any(call[0] == "agent-worktrees" for call in calls) is (owner is None)
    assert result.status == ("error" if owner == "refused" else "ok")
    if path:
        assert path.read_bytes() == before
        step = next(step for step in result.steps if step.name == "suite-update-ownership")
        assert step.status == ("error" if owner == "refused" else "skipped")
    if owner == "refused":
        assert result.success_at is None


@pytest.mark.parametrize("case", ["undeclared", "external", "malformed-selector"])
def test_daily_sweep_cli_preserves_maintenance_with_application_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str,
) -> None:
    suite = tmp_path / ".copilot-extensions"
    root = suite / "apps" / "worktree-manager"
    root.mkdir(parents=True)
    selector = suite / "install-footprint"
    selector.write_text("unknown\n" if case == "malformed-selector" else "new\n", encoding="utf-8")
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    if case != "undeclared":
        monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(root))
        _write_policy(tmp_path, "external")
    monkeypatch.delenv("WORKTREE_MANAGER_ROOT", raising=False)
    calls: list[list[str]] = []

    def runner(argv: list[str], **kwargs: object) -> CommandResult:
        calls.append(argv)
        return CommandResult(argv, 0, "0\t1" if argv[:2] == ["git", "rev-list"] else "")

    original = self_update.run_tier

    def run(
        tier: str, *, opted_in: bool, machine: str, discovered_repos: list[object],
    ) -> RunResult:
        return original(
            tier, opted_in=opted_in, machine=machine, discovered_repos=discovered_repos,
            runner=runner, home=tmp_path,
        )

    identity = SimpleNamespace(accepted=("example-host",))
    monkeypatch.setattr(
        machines_cli, "_resolve_self_update_resources", lambda args: (identity, "example-host", {}),
    )
    repo = SimpleNamespace(name="example", path=tmp_path / "example")
    monkeypatch.setattr(machines_cli._discover, "discover", lambda *args, **kwargs: [repo])
    monkeypatch.setattr(self_update_state, "tier_enabled", lambda resource: True)
    monkeypatch.setattr(self_update, "sweep_repo_paths", real_sweep_repo_paths)
    monkeypatch.setattr(self_update, "run_tier", run)
    code = machines_cli._cmd_self_update_run(argparse.Namespace(tier="sweep", json=True))
    assert code == (2 if case == "malformed-selector" else 0)
    result = json.loads(capsys.readouterr().out)
    assert (result["steps"][0]["name"], result["steps"][0]["status"]) == ("git-pull", "changed")
    assert calls[5] == ["git", "pull", "--ff-only", "--no-rebase", "--quiet"]
    calls = calls[6:]
    if case != "undeclared":
        step = result["steps"][1]
        refused = case == "malformed-selector"
        assert (step["name"], step["status"]) == (
            "suite-update-ownership", "error" if refused else "skipped",
        )
        assert step["path"] == str(selector if refused else root / "automatic-updates.json")
    else:
        assert calls.pop(0) == [
            "agent-worktrees", "-p", "example", "update", "--auto", "--no-manager",
        ]
    assert calls == [[
        "agent-machines", "restore", "--apply", "--all-projects", "--maintenance-safe",
        "--machine", "example-host",
    ]]


@pytest.mark.parametrize("restore_code", [0, 5, 2])
def test_invalid_policy_error_survives_restore_result(
    tmp_path: Path, restore_code: int,
) -> None:
    _write_policy(tmp_path, "refused")
    previous = "2026-01-01T00:00:00+00:00"
    self_update_state.write_status(tmp_path, "sweep", success=previous)

    def runner(argv: list[str], **kwargs: Any) -> CommandResult:
        assert argv[:2] == ["agent-machines", "restore"]
        return CommandResult(argv, restore_code, "fixture restore outcome")

    result = self_update.run_tier("sweep", opted_in=True, home=tmp_path, runner=runner)
    assert result.status == "error" and result.success_at is None
    assert "policy refused" in result.detail
    if restore_code:
        assert "fixture restore outcome" in result.detail
    assert self_update_state.tier_status(tmp_path, "sweep").last_success == previous


@pytest.mark.parametrize("failure", ["error", "inhibited", "exception"])
def test_attempted_suite_failure_stops_restore(tmp_path: Path, failure: str) -> None:
    calls: list[list[str]] = []

    def runner(argv: list[str], **kwargs: Any) -> CommandResult:
        calls.append(argv)
        if failure == "exception":
            raise OSError("fixture outcome unavailable")
        if failure == "inhibited":
            return CommandResult(argv, 3, "automatic-update KillSwitch active; nothing ran")
        return CommandResult(argv, 3, "invalid ownership; nothing ran")

    result = self_update.run_tier("sweep", opted_in=True, home=tmp_path, runner=runner)
    assert result.status == ("noop" if failure == "inhibited" else "error")
    assert result.success_at is None and len(calls) == 1
    assert not any(step.name == "restore" for step in result.steps)


def test_later_exception_keeps_completed_project_steps(tmp_path: Path) -> None:
    def runner(argv: list[str], **kwargs: Any) -> CommandResult:
        if argv[2] == "second":
            raise RuntimeError("fixture later outcome unavailable")
        return CommandResult(argv, 0)

    result = self_update_suite.run_suite_updates(
        ["second", "first"], runner=runner, home=tmp_path,
    )
    assert result.status == "error" and result.blocks_restore
    assert [(step.name, step.status) for step in result.steps] == [
        ("update:first", "changed"), ("suite-update", "error"),
    ]


def _inventory(selection: runtime_repair.EngineSelection) -> str:
    return json.dumps({
        "contract": 1, "execution_source": str(selection.root),
        "automatic_update_capabilities": sorted(runtime_repair.REQUIRED_CAPABILITIES),
        "project_controller_delegation": {
            "schema": runtime_repair.DELEGATION_SCHEMA, "version": 1, "isolated_runtime_phase": True,
        },
    })


@pytest.mark.parametrize("outcome", ["success", "unsupported", "timeout", "new-owner"])
def test_production_automatic_transport_qualifies_and_retains_receiver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    selected = runtime_repair.EngineSelection(
        ["retained-engine"], tmp_path / "engine", {"SELECTED": "receiver"},
    )
    monkeypatch.setattr(runtime_repair, "select_engine", lambda home: selected)
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        assert kwargs["env"] == selected.environment
        assert kwargs["cwd"] == tmp_path
        if "--inventory" in argv:
            return subprocess.CompletedProcess(
                argv, 0, "{}" if outcome == "unsupported" else _inventory(selected), "",
            )
        assert argv == [
            "retained-engine", "-p", "example", "update", "--auto", "--no-manager",
        ]
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if outcome == "new-owner":
            return subprocess.CompletedProcess(
                argv, 3, "", "automatic suite updates belong to the manager owner; nothing ran",
            )
        return subprocess.CompletedProcess(argv, 0, "updated", "")

    monkeypatch.setattr(runtime_repair, "run_caller_owned", run)
    monkeypatch.setattr(shutil, "which", lambda *args: pytest.fail("no PATH receiver selection"))
    logical = ["agent-worktrees", "-p", "example", "update", "--auto", "--no-manager"]
    result = self_update_types.default_command_runner(logical, cwd=tmp_path, timeout=10)
    assert result.argv == logical
    assert len(calls) == (1 if outcome == "unsupported" else 2)
    assert result.dispatch_attempted is (outcome != "unsupported")
    assert result.returncode == {
        "success": 0, "unsupported": 1, "timeout": 124, "new-owner": 3,
    }[outcome]
    if outcome == "timeout":
        assert "outcome unconfirmed" in result.stderr


def test_predispatch_refusal_keeps_independent_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected = runtime_repair.EngineSelection(["retained"], tmp_path / "engine", {})
    monkeypatch.setattr(runtime_repair, "select_engine", lambda home: selected)
    monkeypatch.setattr(runtime_repair, "run_caller_owned", lambda argv, **kwargs:
                        subprocess.CompletedProcess(argv, 0, "{}", ""))
    calls: list[list[str]] = []

    def runner(argv: list[str], **kwargs: Any) -> CommandResult:
        calls.append(argv)
        if argv[0] == "agent-worktrees":
            return self_update_types.default_command_runner(argv, **kwargs)
        assert argv[:2] == ["agent-machines", "restore"]
        return CommandResult(argv, 0, "restore preserved")

    result = self_update.run_tier("sweep", opted_in=True, home=tmp_path, runner=runner)
    assert result.status == "error" and result.success_at is None
    assert len(calls) == 2 and calls[-1][:2] == ["agent-machines", "restore"]


@pytest.mark.parametrize("phase", ["selection", "inventory", "dispatch"])
def test_unsettled_cleanup_propagates_through_sweep_without_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str,
) -> None:
    attempts: list[float] = []

    def unsettled(deadline: float) -> None:
        attempts.append(deadline)
        raise RuntimeError("fixture cleanup remains unsettled")

    retained = OwnedCleanupError(None, cleanup_retry=unsettled)
    selected = runtime_repair.EngineSelection(["retained"], tmp_path / "engine", {})

    def select(home: Path) -> runtime_repair.EngineSelection:
        if phase == "selection":
            raise ValueError("translated resolver error") from retained
        return selected

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if ("--inventory" in argv) == (phase == "inventory"):
            raise retained
        return subprocess.CompletedProcess(argv, 0, _inventory(selected), "")

    monkeypatch.setattr(runtime_repair, "select_engine", select)
    monkeypatch.setattr(runtime_repair, "run_caller_owned", run)
    with pytest.raises(OwnedCleanupError) as caught:
        self_update.run_tier(
            "sweep", opted_in=True, home=tmp_path,
            runner=self_update_types.default_command_runner,
        )
    assert caught.value is retained and len(attempts) == 1


def test_watchdog_does_not_consult_suite_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        self_update_suite, "read_update_ownership",
        lambda *args: pytest.fail("watchdog does not depend on suite ownership"),
    )
    monkeypatch.setattr(
        self_update, "ensure_watchdog", lambda **kwargs: [StepResult("dtssh-launcher", "ok")],
    )
    result = self_update.run_tier(
        "watchdog", opted_in=True, home=tmp_path,
        process_lister=lambda: [], launcher_starter=lambda config: False,
        host_healer=lambda: StepResult("dtssh-host-health", "ok"),
        mesh_refresher=lambda: StepResult("mesh", "ok"),
    )
    assert result.ok


def test_manual_update_keeps_existing_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime_repair, "select_engine", lambda home:
                        pytest.fail("manual updates do not depend on automatic support"))
    calls: list[list[str]] = []

    def spawn(argv: list[str], **kwargs: Any) -> tuple[SimpleNamespace, None]:
        calls.append(argv)
        return SimpleNamespace(
            returncode=0, communicate=lambda **kwargs: ("manual result", ""),
        ), None

    monkeypatch.setattr(shutil, "which", lambda binary: None)
    monkeypatch.setattr(self_update_types, "spawn_sync_in_kill_on_close_job", spawn)
    command = ["agent-worktrees", "-p", "example", "update", "--no-manager"]
    result = self_update_types.default_command_runner(command)
    assert calls == [command] and result.stdout == "manual result"
    assert result.dispatch_attempted is None


@pytest.mark.parametrize("expires", [False, True])
def test_qualification_consumes_execution_budget_before_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expires: bool,
) -> None:
    clock = {"now": 100.0}
    monkeypatch.setattr(self_update_suite, "monotonic", lambda: clock["now"])
    selected = runtime_repair.EngineSelection(["retained"], tmp_path / "engine", {})

    def select(home: Path) -> runtime_repair.EngineSelection:
        clock["now"] += 2
        return selected

    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if "--inventory" in argv:
            assert kwargs["timeout"] == 8
            clock["now"] += 9 if expires else 3
            return subprocess.CompletedProcess(argv, 0, _inventory(selected), "")
        assert not expires and kwargs["timeout"] == 5
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(runtime_repair, "select_engine", select)
    monkeypatch.setattr(runtime_repair, "run_caller_owned", run)
    result = self_update_types.default_command_runner(
        ["agent-worktrees", "update", "--auto"], timeout=10,
    )
    assert len(calls) == (1 if expires else 2)
    assert result.returncode == (124 if expires else 0)
    assert result.dispatch_attempted is (not expires)


@pytest.mark.parametrize("selector", ["-p", "--project"])
def test_qualification_carries_project_from_neutral_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selector: str,
) -> None:
    neutral = tmp_path / "scheduled-task"
    neutral.mkdir()
    monkeypatch.chdir(neutral)
    selected = runtime_repair.EngineSelection(["retained"], tmp_path / "engine", {})
    monkeypatch.setattr(runtime_repair, "select_engine", lambda home: selected)
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if "--inventory" in argv:
            assert argv == ["retained", "-p", "example", "update", "--inventory", "--json"]
            return subprocess.CompletedProcess(argv, 0, _inventory(selected), "")
        assert argv == ["retained", selector, "example", "update", "--auto", "--no-manager"]
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(runtime_repair, "run_caller_owned", run)
    result = self_update_types.default_command_runner(
        ["agent-worktrees", selector, "example", "update", "--auto", "--no-manager"],
    )
    assert result.returncode == 0 and len(calls) == 2


@pytest.mark.parametrize("names,expected", [
    (["example"], "example"), ([USER_SCOPE_NAME, "zzz"], "zzz"), ([USER_SCOPE_NAME], None),
])
def test_restore_passes_repository_not_synthetic_user_project_to_runtime_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, names: list[str], expected: str | None,
) -> None:
    projects: list[str | None] = []
    packages = [
        RequirementPackage(
            f"{name}/maintenance", 1, {}, source_repo=name,
            source_anchor=user_package_root(tmp_path) if name == USER_SCOPE_NAME else tmp_path / name,
        )
        for name in names
    ]

    def checks(**kwargs: Any) -> list[resources.ResourceResult]:
        projects.append(kwargs["project"])
        return []

    monkeypatch.setattr(reconcile, "runtime_spot_check_results", checks)
    result = reconcile.restore(
        packages, "box-1", plat="linux", home=tmp_path, dry_run=True, maintenance_safe=True,
    )
    assert result.ok and projects == [expected]


@pytest.mark.parametrize("binary", [False, True])
def test_dispatch_timeout_retains_request_and_log_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binary: bool,
) -> None:
    selected = runtime_repair.EngineSelection(["retained"], tmp_path / "engine", {})
    monkeypatch.setattr(runtime_repair, "select_engine", lambda home: selected)
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if "--inventory" in argv:
            return subprocess.CompletedProcess(argv, 0, _inventory(selected), "")
        raise subprocess.TimeoutExpired(
            argv, kwargs["timeout"],
            output=b"request-42 accepted\n" if binary else "request-42 accepted\n",
            stderr=b"progress: fixture.log\n\xff" if binary else "progress: fixture.log\n",
        )

    monkeypatch.setattr(runtime_repair, "run_caller_owned", run)
    result = self_update_types.default_command_runner(
        ["agent-worktrees", "-p", "example", "update", "--auto"],
    )
    assert result.returncode == 124 and result.dispatch_attempted is True
    assert result.stdout == "request-42 accepted\n"
    assert "progress: fixture.log" in result.stderr and "outcome unconfirmed" in result.stderr
    assert len(calls) == 2


@pytest.mark.skipif(os.name == "nt", reason="POSIX supervisor timeout-stream regression")
def test_real_posix_dispatch_timeout_preserves_inner_process_streams(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected = runtime_repair.EngineSelection([], tmp_path / "engine", {})
    script = (
        "import sys, time\n"
        "if '--inventory' in sys.argv:\n"
        f"    print({_inventory(selected)!r}, flush=True)\n"
        "else:\n"
        "    print('request-42 accepted', flush=True)\n"
        "    print('progress: fixture.log', file=sys.stderr, flush=True)\n"
        "    time.sleep(60)\n"
    )
    selected.prefix.extend([sys.executable, "-I", "-u", "-c", script])
    monkeypatch.setattr(runtime_repair, "select_engine", lambda home: selected)
    result = self_update_types.default_command_runner(
        ["agent-worktrees", "-p", "example", "update", "--auto"], timeout=6,
    )
    assert result.returncode == 124 and result.dispatch_attempted is True
    assert result.stdout == "request-42 accepted\n"
    assert "progress: fixture.log" in result.stderr
    assert "outcome unconfirmed" in result.stderr


@pytest.mark.parametrize("names,expected", [
    ([USER_SCOPE_NAME], []), ([USER_SCOPE_NAME, "example"], ["example"]),
])
def test_sweep_never_updates_synthetic_user_source_as_project(
    tmp_path: Path, names: list[str], expected: list[str],
) -> None:
    calls: list[list[str]] = []

    def runner(argv: list[str], **kwargs: Any) -> CommandResult:
        calls.append(argv)
        return CommandResult(argv, 0)

    result = self_update.run_tier(
        "sweep", opted_in=True, home=tmp_path, runner=runner,
        discovered_repos=[SimpleNamespace(
            name=name, path=user_package_root(tmp_path) if name == USER_SCOPE_NAME else tmp_path / name,
        ) for name in names],
    )
    assert result.ok
    assert [argv[2] for argv in calls if argv[0] == "agent-worktrees"] == expected
    assert calls[-1][:2] == ["agent-machines", "restore"]
    if not expected:
        assert any(
            step.name == "suite-update" and step.status == "skipped" for step in result.steps
        )


@pytest.mark.parametrize("owner", ["manager", "refused"])
@pytest.mark.parametrize("addressed", [False, True])
def test_cell_suite_does_not_consult_unaddressed_legacy_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str, addressed: bool,
) -> None:
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", "fixture-cell")
    if not addressed:
        monkeypatch.delenv("WORKTREE_MANAGER_ROOT", raising=False)
    _write_policy(tmp_path, owner)
    calls: list[list[str]] = []

    def runner(argv: list[str], **kwargs: Any) -> CommandResult:
        calls.append(argv)
        return CommandResult(argv, 0)

    result = self_update_suite.run_suite_updates(["example"], home=tmp_path, runner=runner)
    assert bool(calls) is (not addressed)
    assert result.status == ("error" if addressed and owner == "refused" else "ok")


def test_real_repository_named_user_is_not_synthetic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    anchor = tmp_path / "user-repository"
    package = RequirementPackage(
        "example/maintenance", 1, {}, source_repo=USER_SCOPE_NAME, source_anchor=anchor,
    )
    projects: list[str | None] = []

    def checks(**kwargs: Any) -> list[resources.ResourceResult]:
        projects.append(kwargs["project"])
        return []

    monkeypatch.setattr(reconcile, "runtime_spot_check_results", checks)
    assert reconcile.restore(
        [package], "box-1", plat="linux", home=tmp_path, dry_run=True, maintenance_safe=True,
    ).ok
    assert projects == [USER_SCOPE_NAME]
    calls: list[list[str]] = []

    def runner(argv: list[str], **kwargs: Any) -> CommandResult:
        calls.append(argv)
        return CommandResult(argv, 0)

    assert self_update.run_tier(
        "sweep", opted_in=True, home=tmp_path, runner=runner,
        discovered_repos=[SimpleNamespace(name=USER_SCOPE_NAME, path=anchor)],
    ).ok
    assert calls[0][:3] == ["agent-worktrees", "-p", USER_SCOPE_NAME]


@pytest.mark.parametrize("with_repository", [False, True])
def test_synthetic_source_is_removed_before_actual_synchronization_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_repository: bool,
) -> None:
    user = user_package_root(tmp_path)
    user.mkdir(parents=True)
    repository = tmp_path / "repository"
    repository.mkdir()
    synchronized: list[Path] = []
    monkeypatch.setattr(self_update, "sweep_repo_paths", real_sweep_repo_paths)

    def synchronize(path: Path, **kwargs: Any) -> StepResult:
        assert path != user, "the user configuration directory is not a Git repository"
        synchronized.append(path)
        return StepResult("git-pull", "ok", path=str(path))

    monkeypatch.setattr(self_update, "fast_forward_repo", synchronize)
    calls: list[list[str]] = []

    def runner(argv: list[str], **kwargs: Any) -> CommandResult:
        calls.append(argv)
        return CommandResult(argv, 0)

    selected = [SimpleNamespace(name=USER_SCOPE_NAME, path=user)]
    if with_repository:
        selected.append(SimpleNamespace(name="example", path=repository))
    result = self_update.run_tier(
        "sweep", opted_in=True, home=tmp_path, runner=runner, discovered_repos=selected,
    )
    assert result.ok and synchronized == ([repository] if with_repository else [])
    assert calls[-1][:2] == ["agent-machines", "restore"]
