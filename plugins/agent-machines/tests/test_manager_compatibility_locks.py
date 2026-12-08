"""Compatibility fallback retains cross-process custody without double locking."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from agent_procutil import no_window_kwargs

from agent_machines import manager_compatibility, self_update_suite
from agent_machines.automatic_update_ownership import suite_update_transaction
from agent_machines.fleet_update import CommandResult
from agent_machines.self_update_types import CommandResult as SuiteCommandResult

from ._manager_compatibility_helpers import ManagerProtocol, installed_manager


def competing_lock_exit(root: Path) -> int:
    code = (
        "import sys\n"
        "from zdd.cutover_lock import CutoverLock, CutoverLockedError\n"
        "try:\n"
        "    with CutoverLock(sys.argv[1]):\n"
        "        sys.exit(0)\n"
        "except CutoverLockedError:\n"
        "    sys.exit(75)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code, str(root / "automatic-updates/update-transaction")],
        capture_output=True, text=True, timeout=10, **no_window_kwargs(),
    )
    assert result.returncode in {0, 75}, result.stderr
    return result.returncode


@pytest.mark.parametrize("guarded", [False, True])
def test_real_crossprocess_custody_is_held_only_for_the_legacy_receiver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guarded: bool,
) -> None:
    installation = installed_manager(tmp_path, monkeypatch, retained=guarded)

    def update(argv: list[str]) -> CommandResult:
        assert competing_lock_exit(installation.root) == (0 if guarded else 75)
        return CommandResult(argv, 0, "simulated update")

    runner = ManagerProtocol(installation, guarded, update=update)
    result = manager_compatibility.run_compatible_manager_update(
        runner=runner, home=installation.home,
    )
    assert result.status == "ok", result.detail
    assert len(runner.updates) == 1
    assert competing_lock_exit(installation.root) == 0


def test_new_guard_after_legacy_probe_defers_without_installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    installation = installed_manager(tmp_path, monkeypatch)
    installations: list[list[str]] = []

    def replacement_guard(argv: list[str]) -> CommandResult:
        assert "--automatic-trigger" not in argv
        (installation.slot / "src/worktree_manager/__main__.py").write_text(
            "# replacement now owns canonical update admission\n", encoding="utf-8",
        )
        locked = competing_lock_exit(installation.root) == 75
        if not locked:
            installations.append(argv)
        return CommandResult(argv, 5 if locked else 0, "transaction held")

    runner = ManagerProtocol(installation, False, update=replacement_guard)
    result = manager_compatibility.run_compatible_manager_update(
        runner=runner, home=installation.home,
    )
    assert result.status == "deferred" and result.returncode == 5
    assert installations == [] and len(runner.updates) == 1


def test_competing_legacy_transaction_defers_before_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    installation = installed_manager(tmp_path, monkeypatch)
    runner = ManagerProtocol(installation, False)
    with suite_update_transaction(installation.home):
        result = manager_compatibility.run_compatible_manager_update(
            runner=runner, home=installation.home,
        )
    assert result.status == "deferred" and runner.updates == []
    assert competing_lock_exit(installation.root) == 0


def test_corrupt_policy_never_queries_or_updates_manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    installation = installed_manager(tmp_path, monkeypatch)
    (installation.root / "automatic-updates.json").write_text("malformed", encoding="utf-8")
    runner = ManagerProtocol(installation, False)
    result = manager_compatibility.run_compatible_manager_update(
        runner=runner, home=installation.home,
    )
    assert result.status == "error" and runner.calls == []


def test_self_sweep_uses_the_same_crossprocess_transaction_and_releases_before_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "manager"
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(root))
    calls: list[list[str]] = []

    def runner(argv: list[str], *, timeout: int) -> SuiteCommandResult:
        assert competing_lock_exit(root) == 75
        calls.append(argv)
        return SuiteCommandResult(argv, 0)

    result = self_update_suite.run_suite_updates(
        ["example"], runner=runner, home=tmp_path,
    )
    assert result.status == "ok"
    assert calls == [["agent-worktrees", "-p", "example", "update", "--auto", "--no-manager"]]
    assert competing_lock_exit(root) == 0
