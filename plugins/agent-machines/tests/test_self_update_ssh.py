"""Unit tests for driver-based SSH self-maintenance (``ssh`` tier and ``sweep``)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_machines import (
    self_update,
    self_update_dtssh,
    self_update_ssh,
    self_update_state,
    self_update_types,
)
from agent_machines.manifest import load_package
from agent_machines.self_update_types import CommandResult, StepResult

from ._helpers import base_package, write_package


def _driver_json(
    state: str, detail: str, auth_requests: list[dict[str, Any]] | None = None,
) -> str:
    return json.dumps(
        {
            "schema": "agent-ssh.driver-result",
            "version": 1,
            "state": state,
            "detail": detail,
            "auth_requests": list(auth_requests or []),
        }
    )


def test_manifest_accepts_ssh_self_update_tier(tmp_path: Path) -> None:
    data = base_package(
        name="acme/ssh-maintenance",
        schema_version=4,
        gate=["node-1"],
        manage={},
        resources=[{"type": "self-update", "tier": "ssh"}],
    )
    path = write_package(tmp_path / "pkg", "pkg.yaml", data)
    pkg = load_package(path, source_repo="acme")
    assert pkg.resources[0]["tier"] == "ssh"
    desc = self_update.task_description("ssh")
    assert desc.startswith("agent-machines unattended self-update ssh")


def test_converge_ssh_driver_skips_when_agent_ssh_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(self_update_ssh, "_agent_ssh_argv_prefix", lambda: None)
    step = self_update_ssh.converge_ssh_driver(
        runner=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not invoke runner")),
    )
    assert step.status == "skipped"
    assert "agent-ssh is not installed" in step.detail


def test_converge_ssh_driver_ok_when_status_is_ready(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    repo = tmp_path / "config-repo"
    repo.mkdir()
    (repo / "machines.yaml").write_text("machines: {}\n", encoding="utf-8")
    monkeypatch.setattr(self_update_ssh, "_agent_ssh_argv_prefix", lambda: ["agent-ssh"])
    calls: list[tuple[list[str], Path | None]] = []

    def runner(
        argv: list[str], *, cwd: Path | None = None, timeout: float = 0,
    ) -> CommandResult:
        _ = timeout
        calls.append((list(argv), cwd))
        return CommandResult(list(argv), 0, _driver_json("ready", "Gateway SSH converged"), "")

    step = self_update_ssh.converge_ssh_driver(
        discovered_repos=[SimpleNamespace(name="config-repo", path=repo)],
        machine="node-1",
        runner=runner,
    )
    assert step.status == "ok"
    assert calls == [(["agent-ssh", "status", "--machine", "node-1", "--json"], repo.resolve())]


def test_converge_ssh_driver_applies_on_planned_drift_and_converges_new_peer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    harness = tmp_path / "harness"
    config_repo = tmp_path / "config-repo"
    harness.mkdir()
    config_repo.mkdir()
    (config_repo / "machines.yaml").write_text("machines: {}\n", encoding="utf-8")
    monkeypatch.setattr(self_update_ssh, "_agent_ssh_argv_prefix", lambda: ["agent-ssh"])
    calls: list[tuple[list[str], Path | None]] = []

    def runner(
        argv: list[str], *, cwd: Path | None = None, timeout: float = 0,
    ) -> CommandResult:
        _ = timeout
        calls.append((list(argv), cwd))
        if argv[1] == "status":
            body = _driver_json("planned", "missing profile for newly declared peer")
            return CommandResult(list(argv), 0, body, "")
        if argv[1] == "setup":
            assert "--apply" in argv
            assert "--interactive" not in argv
            body = _driver_json("applied", "emitted profile for newly declared peer")
            return CommandResult(list(argv), 0, body, "")
        raise AssertionError(f"unexpected argv: {argv}")

    step = self_update_ssh.converge_ssh_driver(
        discovered_repos=[
            SimpleNamespace(name="harness", path=harness),
            SimpleNamespace(name="config-repo", path=config_repo),
        ],
        machine="node-1",
        runner=runner,
    )
    assert step.status == "changed"
    assert "newly declared peer" in step.detail
    assert len(calls) == 2
    assert calls[0][1] == config_repo.resolve()
    assert calls[1][1] == config_repo.resolve()


def test_converge_ssh_driver_defers_without_apply_when_operator_action_required(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    repo = tmp_path / "config-repo"
    repo.mkdir()
    (repo / "machines.yaml").write_text("machines: {}\n", encoding="utf-8")
    monkeypatch.setattr(self_update_ssh, "_agent_ssh_argv_prefix", lambda: ["agent-ssh"])
    calls: list[list[str]] = []

    def runner(
        argv: list[str], *, cwd: Path | None = None, timeout: float = 0,
    ) -> CommandResult:
        _ = cwd, timeout
        calls.append(list(argv))
        payload = _driver_json(
            "operator-action-required",
            "provider login expired",
            auth_requests=[
                {
                    "key": "provider-auth",
                    "driver": "fleet-manager:gateway-ssh",
                    "machine": "node-1",
                    "reason": "sign in",
                    "command": ["provider", "login"],
                }
            ],
        )
        return CommandResult(list(argv), 2, payload, "")

    step = self_update_ssh.converge_ssh_driver(
        discovered_repos=[SimpleNamespace(name="config-repo", path=repo)],
        machine="node-1",
        runner=runner,
    )
    assert step.status == "deferred"
    assert len(calls) == 1


def test_converge_ssh_driver_skips_when_no_machines_yaml(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(self_update_ssh, "_agent_ssh_argv_prefix", lambda: ["agent-ssh"])

    def runner(
        argv: list[str], *, cwd: Path | None = None, timeout: float = 0,
    ) -> CommandResult:
        _ = cwd, timeout
        msg = "no machines.yaml in the calling repo or its state root (unbound)"
        return CommandResult(list(argv), 1, _driver_json("failed", msg), "")

    step = self_update_ssh.converge_ssh_driver(runner=runner)
    assert step.status == "skipped"


def test_run_tier_ssh_records_success_on_converged_drift(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    repo = tmp_path / "config-repo"
    repo.mkdir()
    (repo / "machines.yaml").write_text("machines: {}\n", encoding="utf-8")
    monkeypatch.setattr(self_update_dtssh, "_agent_ssh_argv_prefix", lambda: ["agent-ssh"])
    monkeypatch.setattr(self_update_ssh, "_agent_ssh_argv_prefix", lambda: ["agent-ssh"])

    def runner(
        argv: list[str], *, cwd: Path | None = None, timeout: float = 0,
    ) -> CommandResult:
        _ = cwd, timeout
        if argv[1] == "status":
            return CommandResult(list(argv), 0, _driver_json("planned", "drift detected"), "")
        return CommandResult(list(argv), 0, _driver_json("applied", "converged"), "")

    result = self_update.run_tier(
        "ssh",
        opted_in=True,
        machine="node-1",
        discovered_repos=[SimpleNamespace(name="config-repo", path=repo)],
        runner=runner,
        home=tmp_path,
    )
    assert result.ok is True
    assert result.status == "ok"
    assert [step.name for step in result.steps] == ["ssh-driver"]
    assert result.steps[0].status == "changed"
    assert self_update_state.tier_status(tmp_path, "ssh").last_success == result.success_at


def test_sweep_converges_ssh_driver_when_discovered_repo_has_machines_yaml(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path / "manager"))
    config_repo = tmp_path / "config-repo"
    config_repo.mkdir()
    (config_repo / "machines.yaml").write_text("machines: {}\n", encoding="utf-8")
    monkeypatch.setattr(
        self_update,
        "sweep_repo_paths",
        lambda *_a, **_kw: [StepResult("git-pull", "changed", "pulled new peer")],
    )
    monkeypatch.setattr(self_update_ssh, "_agent_ssh_argv_prefix", lambda: ["agent-ssh"])
    monkeypatch.setattr(shutil, "which", lambda _name: "agent-ssh")
    calls: list[list[str]] = []

    def runner(
        argv: list[str], *, cwd: Path | None = None, timeout: float = 0,
    ) -> self_update_types.CommandResult:
        _ = cwd, timeout
        calls.append(list(argv))
        if argv[:2] == ["agent-ssh", "status"]:
            return CommandResult(list(argv), 0, _driver_json("planned", "new peer missing"), "")
        if argv[:2] == ["agent-ssh", "setup"]:
            return CommandResult(list(argv), 0, _driver_json("applied", "converged new peer"), "")
        return CommandResult(list(argv), 0, "ok", "")

    result = self_update.run_tier(
        "sweep",
        opted_in=True,
        machine="node-1",
        discovered_repos=[SimpleNamespace(name="config-repo", path=config_repo)],
        runner=runner,
        home=tmp_path,
    )
    assert result.ok is True
    assert result.steps[-1].name == "ssh-driver"
    assert result.steps[-1].status == "changed"
    assert any(call[:2] == ["agent-ssh", "status"] for call in calls)
    assert any(call[:3] == ["agent-ssh", "setup", "--apply"] for call in calls)


def test_sweep_converges_harness_only_repo_using_bound_state_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path / "manager"))
    harness_repo = tmp_path / "harness-checkout"
    (harness_repo / ".agent-worktrees").mkdir(parents=True)
    (harness_repo / ".agent-worktrees" / "config.yaml").write_text(
        "state_root:\n  requires_external: true\n", encoding="utf-8",
    )
    monkeypatch.setattr(
        self_update,
        "sweep_repo_paths",
        lambda *_a, **_kw: [StepResult("git-pull", "ok", "up to date")],
    )
    monkeypatch.setattr(self_update_ssh, "_agent_ssh_argv_prefix", lambda: ["agent-ssh"])
    monkeypatch.setattr(shutil, "which", lambda _name: "agent-ssh")
    ssh_cwds: list[Path | None] = []

    def runner(
        argv: list[str], *, cwd: Path | None = None, timeout: float = 0,
    ) -> self_update_types.CommandResult:
        _ = timeout
        if argv[:2] == ["agent-ssh", "status"]:
            ssh_cwds.append(cwd)
            body = _driver_json("planned", "new peer in state root")
            return CommandResult(list(argv), 0, body, "")
        if argv[:2] == ["agent-ssh", "setup"]:
            ssh_cwds.append(cwd)
            return CommandResult(list(argv), 0, _driver_json("applied", "converged"), "")
        return CommandResult(list(argv), 0, "ok", "")

    result = self_update.run_tier(
        "sweep",
        opted_in=True,
        machine="node-1",
        discovered_repos=[SimpleNamespace(name="harness", path=harness_repo)],
        runner=runner,
        home=tmp_path,
    )
    assert result.ok is True
    assert result.steps[-1].name == "ssh-driver"
    assert result.steps[-1].status == "changed"
    assert ssh_cwds == [harness_repo.resolve(), harness_repo.resolve()]


@pytest.mark.parametrize("phase", ["status", "setup"])
def test_ssh_tier_rejects_timeout_exit_code_with_success_shaped_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, phase: str,
) -> None:
    repo = tmp_path / "config-repo"
    repo.mkdir()
    (repo / "machines.yaml").write_text("machines: {}\n", encoding="utf-8")
    monkeypatch.setattr(self_update_ssh, "_agent_ssh_argv_prefix", lambda: ["agent-ssh"])

    def runner(
        argv: list[str], *, cwd: Path | None = None, timeout: float = 0,
    ) -> CommandResult:
        _ = cwd, timeout
        if argv[1] == "status":
            if phase == "status":
                return CommandResult(list(argv), 124, _driver_json("ready", "timed out"), "")
            return CommandResult(list(argv), 0, _driver_json("planned", "drift"), "")
        return CommandResult(list(argv), 124, _driver_json("applied", "timed out"), "")

    result = self_update.run_tier(
        "ssh",
        opted_in=True,
        machine="node-1",
        discovered_repos=[SimpleNamespace(name="config-repo", path=repo)],
        runner=runner,
        home=tmp_path,
    )
    assert result.ok is False
    assert result.status == "error"
    assert "124" in result.detail
    assert self_update_state.tier_status(tmp_path, "ssh").last_success is None


def test_converge_ssh_driver_detects_canonical_worktrees_config_and_skips_unrelated_registry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    unrelated = tmp_path / "unrelated-repo"
    unrelated.mkdir()
    (unrelated / "machines.yaml").write_text("machines: {}\n", encoding="utf-8")

    canonical_harness = tmp_path / "canonical-harness"
    (canonical_harness / ".copilot-extensions" / "agent-worktrees").mkdir(parents=True)
    (canonical_harness / ".copilot-extensions" / "agent-worktrees" / "config.yaml").write_text(
        "state_root:\n  requires_external: true\n", encoding="utf-8",
    )
    assert self_update_ssh.has_ssh_topology([SimpleNamespace(path=canonical_harness)]) is True

    monkeypatch.setattr(self_update_ssh, "_agent_ssh_argv_prefix", lambda: ["agent-ssh"])
    seen_cwds: list[Path | None] = []

    def runner(
        argv: list[str], *, cwd: Path | None = None, timeout: float = 0,
    ) -> CommandResult:
        _ = timeout
        seen_cwds.append(cwd)
        if cwd == unrelated.resolve():
            msg = "machine 'node-1' is not declared in machines.yaml"
            return CommandResult(list(argv), 1, _driver_json("failed", msg), "")
        if argv[1] == "status":
            return CommandResult(list(argv), 0, _driver_json("planned", "peer missing"), "")
        return CommandResult(list(argv), 0, _driver_json("applied", "peer converged"), "")

    step = self_update_ssh.converge_ssh_driver(
        discovered_repos=[
            SimpleNamespace(name="unrelated", path=unrelated),
            SimpleNamespace(name="harness", path=canonical_harness),
        ],
        machine="node-1",
        runner=runner,
    )
    assert step.status == "changed"
    assert seen_cwds == [
        unrelated.resolve(),
        canonical_harness.resolve(),
        canonical_harness.resolve(),
    ]
