"""Real restore routing cannot reopen suite installation after suite admission."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import partial
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from zdd.cutover_lock import CutoverLock, CutoverLockedError

from agent_machines import automatic_update_ownership as ownership
from agent_machines import __main__ as cli
from agent_machines import reconcile, resources, self_update, self_update_state
from agent_machines.manifest import RequirementPackage, load_package
from agent_machines.self_update_types import CommandResult

from ._helpers import base_package, write_package
from .test_self_update_suite import write_policy


@dataclass
class RuntimeFixture:
    home: Path
    payload: Path
    calls: list[list[str]] = field(default_factory=list)
    healthy: bool = False

    def run(self, argv: list[str], *, timeout: int) -> resources.RunOutcome:
        self.calls.append(argv)
        if argv == ["example-runtime", "installer-readiness"]:
            return resources.RunOutcome(0 if self.healthy else 1)
        if argv == ["bash", str(self.payload / "scripts/init.sh")]:
            with pytest.raises(CutoverLockedError):
                with ownership.suite_update_transaction(self.home):
                    pass
            self.healthy = True
            return resources.RunOutcome(0)
        raise AssertionError(argv)


@pytest.fixture
def runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RuntimeFixture:
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path / "manager"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path / ".copilot"))
    payload = tmp_path / ".copilot/installed-plugins/copilot-extensions/example-runtime"
    (payload / "scripts").mkdir(parents=True)
    (payload / "plugin.json").write_text(
        '{"name":"example-runtime","runtimeScope":"machine-gated",'
        '"installerReadiness":"installer-readiness.json"}',
        encoding="utf-8",
    )
    (payload / "scripts/init.sh").write_bytes(b"# fixture; never executed\n")
    result = RuntimeFixture(tmp_path, payload)
    monkeypatch.setattr(
        reconcile, "runtime_spot_check_results",
        partial(reconcile.runtime_spot_check_results, runner=result.run),
    )
    return result


def package(home: Path) -> RequirementPackage:
    data: dict[str, Any] = base_package(
        name="example/maintenance",
        manage={
            "copilot.settings": {
                "disposition": "enforce", "values": {"model": "example-model"},
            },
        },
        resources=[{
            "type": "file", "id": "preserved", "path": "$HOME/preserved.txt",
            "strategy": "enforce", "content": "preserved\n", "maintenance_safe": True,
        }],
    )
    return load_package(
        write_package(home / "repo", "maintenance.yaml", data), source_repo="example",
    )


@pytest.mark.parametrize("owner", ["manager", "external", "disabled", "refused"])
def test_failed_readiness_cannot_install_under_another_owner_or_invalid_policy(
    tmp_path: Path, runtime: RuntimeFixture, owner: str,
) -> None:
    policy = write_policy(tmp_path, owner)
    before = policy.read_bytes()
    result = reconcile.restore(
        [package(tmp_path)], "box-1", dry_run=False, plat="linux",
        home=tmp_path, maintenance_safe=True,
    )
    assert runtime.calls == [] and not runtime.healthy
    phase = next(item for item in result.resource_results if item.type == "runtime-spot-check")
    assert phase.status == ("error" if owner == "refused" else "skipped")
    assert result.ok is (owner != "refused")
    assert (tmp_path / "preserved.txt").read_bytes() == b"preserved\n"
    assert any(item.surface == "copilot.settings" and item.changed for item in result.surface_results)
    assert policy.read_bytes() == before


def test_contended_runtime_phase_preserves_other_restore_work(
    tmp_path: Path, runtime: RuntimeFixture,
) -> None:
    with ownership.suite_update_transaction(tmp_path):
        result = reconcile.restore(
            [package(tmp_path)], "box-1", dry_run=False, plat="linux",
            home=tmp_path, maintenance_safe=True,
        )
    assert runtime.calls == [] and not runtime.healthy
    phase = next(item for item in result.resource_results if item.type == "runtime-spot-check")
    assert phase.status == "deferred" and not phase.changed
    assert result.deferred and not result.ok
    assert (tmp_path / "preserved.txt").read_bytes() == b"preserved\n"
    assert any(item.changed for item in result.surface_results)


def test_standalone_failed_readiness_repair_holds_the_canonical_transaction(
    tmp_path: Path, runtime: RuntimeFixture,
) -> None:
    result = reconcile.restore(
        [package(tmp_path)], "box-1", dry_run=False, plat="linux",
        home=tmp_path, maintenance_safe=True,
    )
    assert result.ok and runtime.healthy
    assert runtime.calls == [
        ["example-runtime", "installer-readiness"],
        ["bash", str(runtime.payload / "scripts/init.sh")],
        ["example-runtime", "installer-readiness"],
    ]
    assert (tmp_path / "preserved.txt").read_bytes() == b"preserved\n"
    with ownership.suite_update_transaction(tmp_path):
        pass


def test_preview_does_not_create_transaction_or_run_installer(
    tmp_path: Path, runtime: RuntimeFixture,
) -> None:
    result = reconcile.restore(
        [package(tmp_path)], "box-1", dry_run=True, plat="linux",
        home=tmp_path, maintenance_safe=True,
    )
    assert result.ok and runtime.calls == [["example-runtime", "installer-readiness"]]
    assert not (tmp_path / "manager").exists()
    assert not (tmp_path / "preserved.txt").exists()


def test_ordinary_restore_does_not_acquire_automatic_suite_admission(
    tmp_path: Path, runtime: RuntimeFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden(home: Path | None) -> CutoverLock:
        pytest.fail("ordinary restore must not acquire automatic runtime admission")

    monkeypatch.setattr(reconcile, "suite_update_transaction", forbidden)
    result = reconcile.restore(
        [package(tmp_path)], "box-1", dry_run=False, plat="linux", home=tmp_path,
    )
    assert result.ok and runtime.calls == []
    assert (tmp_path / "preserved.txt").read_bytes() == b"preserved\n"


def test_policy_is_checked_after_runtime_transaction_acquisition(
    tmp_path: Path, runtime: RuntimeFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_transaction = ownership.suite_update_transaction

    def enrollment_wins(home: Path | None) -> CutoverLock:
        write_policy(tmp_path, "manager")
        return real_transaction(home)

    monkeypatch.setattr(reconcile, "suite_update_transaction", enrollment_wins)
    result = reconcile.restore(
        [package(tmp_path)], "box-1", dry_run=False, plat="linux",
        home=tmp_path, maintenance_safe=True,
    )
    assert result.ok and runtime.calls == []
    assert (tmp_path / "preserved.txt").read_bytes() == b"preserved\n"


def test_unavailable_runtime_admission_preserves_unrelated_restore_work(
    tmp_path: Path, runtime: RuntimeFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable(home: Path | None) -> CutoverLock:
        raise PermissionError("fixture runtime transaction is unavailable")

    monkeypatch.setattr(reconcile, "suite_update_transaction", unavailable)
    result = reconcile.restore(
        [package(tmp_path)], "box-1", dry_run=False, plat="linux",
        home=tmp_path, maintenance_safe=True,
    )
    assert not result.ok and runtime.calls == []
    phase = next(item for item in result.resource_results if item.type == "runtime-spot-check")
    assert phase.status == "error" and "admission failed" in phase.detail
    assert (tmp_path / "preserved.txt").read_bytes() == b"preserved\n"


def install_cli_inputs(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    selected = package(home)
    monkeypatch.setattr(cli, "_resolve_machine_identity", lambda args: SimpleNamespace(
        canonical="box-1", raw="box-1", accepted=("box-1",), warnings=(),
    ))
    monkeypatch.setattr(
        cli, "_collect_reconcile_packages", lambda *args: ([selected], "fixture"),
    )


@pytest.mark.parametrize("as_json", [False, True])
def test_restore_cli_reports_incomplete_runtime_phase(
    tmp_path: Path, runtime: RuntimeFixture, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], as_json: bool,
) -> None:
    install_cli_inputs(tmp_path, monkeypatch)
    argv = ["restore", "--apply", "--maintenance-safe"]
    if as_json:
        argv.append("--json")
    with ownership.suite_update_transaction(tmp_path):
        assert cli.main(argv) == 5
    output = capsys.readouterr().out
    if as_json:
        result = json.loads(output)
        assert result["deferred"] and not result["ok"]
    else:
        assert "runtime-spot-check:suite: deferred" in output
    assert (tmp_path / "preserved.txt").read_bytes() == b"preserved\n"


def test_contention_after_successful_suite_does_not_advance_sweep_success(
    tmp_path: Path, runtime: RuntimeFixture, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    install_cli_inputs(tmp_path, monkeypatch)
    monkeypatch.setattr(self_update, "sweep_repo_paths", lambda *args, **kwargs: [])
    previous = "2026-01-01T00:00:00+00:00"
    self_update_state.write_status(tmp_path, "sweep", success=previous)
    calls: list[list[str]] = []

    def runner(argv: list[str], **kwargs: Any) -> CommandResult:
        calls.append(argv)
        if argv[0] == "agent-worktrees":
            return CommandResult(argv, 0, "suite updated")
        assert argv[:2] == ["agent-machines", "restore"]
        with ownership.suite_update_transaction(tmp_path):
            code = cli.main(argv[1:])
        output = capsys.readouterr()
        return CommandResult(argv, code, output.out, output.err)

    result = self_update.run_tier("sweep", opted_in=True, home=tmp_path, runner=runner)
    assert calls[0][0] == "agent-worktrees" and calls[1][0] == "agent-machines"
    assert result.status == result.steps[-1].status == "deferred"
    assert result.success_at is None and runtime.calls == []
    assert self_update_state.tier_status(tmp_path, "sweep").last_success == previous
    assert (tmp_path / "preserved.txt").read_bytes() == b"preserved\n"


def test_independent_restore_failure_takes_precedence_over_runtime_deferral(
    tmp_path: Path, runtime: RuntimeFixture, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    install_cli_inputs(tmp_path, monkeypatch)
    monkeypatch.setattr(resources, "apply_resources", lambda *args, **kwargs: [
        resources.ResourceResult("file", "failed", False, False, "error", "fixture failure"),
    ])
    with ownership.suite_update_transaction(tmp_path):
        assert cli.main(["restore", "--apply", "--maintenance-safe", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert not result["ok"] and not result["deferred"]
    assert any(item["status"] == "deferred" for item in result["resources"])
    assert runtime.calls == []
