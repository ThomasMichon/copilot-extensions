"""Outcome-contract fixtures, not runtime admission or worker-lifetime proof."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_machines import __main__ as cli
from agent_machines import reconcile, resources, self_update, self_update_state
from agent_machines.manifest import load_package
from agent_machines.self_update_types import CommandResult

from ._helpers import base_package, write_package


@pytest.fixture
def restore_inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path / ".copilot"))
    selected = load_package(write_package(
        tmp_path / "repo", "maintenance.yaml", base_package(
            name="example/maintenance", manage={}, resources=[{
                "type": "file", "id": "preserved", "path": "$HOME/preserved.txt",
                "strategy": "enforce", "content": "preserved\n", "maintenance_safe": True,
            }],
        ),
    ), source_repo="example")
    monkeypatch.setattr(cli, "_resolve_machine_identity", lambda args: SimpleNamespace(
        canonical="box-1", raw="box-1", accepted=("box-1",), warnings=(),
    ))
    monkeypatch.setattr(
        cli, "_collect_reconcile_packages", lambda *args: ([selected], "fixture"),
    )
    monkeypatch.setattr(reconcile, "runtime_spot_check_results", lambda **kwargs: [
        resources.ResourceResult(
            "runtime-spot-check", "fixture", False, False, "defer",
            "fixture runtime phase incomplete", deferred_reason="fixture deferral",
        ),
    ])


@pytest.mark.parametrize("as_json", [False, True])
def test_real_restore_cli_keeps_runtime_phase_incomplete(
    tmp_path: Path, restore_inputs: None, capsys: pytest.CaptureFixture[str], as_json: bool,
) -> None:
    argv = ["restore", "--apply", "--maintenance-safe"]
    if as_json:
        argv.append("--json")
    assert cli.main(argv) == 5
    output = capsys.readouterr().out
    if as_json:
        result = json.loads(output)
        assert result["deferred"] and not result["ok"]
    else:
        assert "runtime-spot-check:fixture: deferred" in output
    assert (tmp_path / "preserved.txt").read_bytes() == b"preserved\n"


def test_incomplete_restore_after_successful_suite_does_not_advance_last_success(
    tmp_path: Path, restore_inputs: None, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(self_update, "sweep_repo_paths", lambda *args, **kwargs: [])
    previous = "2026-01-01T00:00:00+00:00"
    self_update_state.write_status(tmp_path, "sweep", success=previous)
    calls: list[list[str]] = []

    def runner(argv: list[str], **kwargs: Any) -> CommandResult:
        calls.append(argv)
        if argv[0] == "agent-worktrees":
            return CommandResult(argv, 0, "suite updated")
        assert argv[:2] == ["agent-machines", "restore"]
        code = cli.main(argv[1:])
        output = capsys.readouterr()
        return CommandResult(argv, code, output.out, output.err)

    result = self_update.run_tier("sweep", opted_in=True, home=tmp_path, runner=runner)
    assert calls[0] == [
        "agent-worktrees", "-p", "copilot-extensions", "update", "--auto", "--no-manager",
    ]
    assert result.status == result.steps[-1].status == "deferred"
    assert result.success_at is None
    assert self_update_state.tier_status(tmp_path, "sweep").last_success == previous
    assert (tmp_path / "preserved.txt").read_bytes() == b"preserved\n"


def test_hard_restore_failure_takes_precedence_over_runtime_deferral(
    restore_inputs: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(resources, "apply_resources", lambda *args, **kwargs: [
        resources.ResourceResult("file", "failed", False, False, "error", "fixture failure"),
    ])
    assert cli.main(["restore", "--apply", "--maintenance-safe", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert not result["ok"] and not result["deferred"]
    assert any(item["status"] == "deferred" for item in result["resources"])


def test_existing_non_runtime_deferral_semantics_are_unchanged(
    restore_inputs: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(reconcile, "runtime_spot_check_results", lambda **kwargs: [])
    monkeypatch.setattr(resources, "apply_resources", lambda *args, **kwargs: [
        resources.ResourceResult(
            "file", "deferred", False, False, "defer", deferred_reason="existing deferral",
        ),
    ])
    assert cli.main(["restore", "--apply", "--maintenance-safe", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] and not result["deferred"]
