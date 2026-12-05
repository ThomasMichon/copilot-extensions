"""Automatic runtime repair cannot escape the owner while other maintenance proceeds."""

from __future__ import annotations

import json
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest
from zdd.cutover_lock import CutoverLock, CutoverLockedError

from agent_machines import automatic_update_ownership as ownership
from agent_machines import reconcile, resources
from agent_machines.manifest import load_package

from ._helpers import base_package, write_package
from ._manager_compatibility_helpers import default_policy


@pytest.mark.parametrize("case", [
    "standalone", "manager", "external", "disabled", "refused", "held", "handover", "repair_failure",
])
def test_restore_runtime_repairs_require_fresh_ownership_and_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    root = tmp_path / "manager"
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(root))
    payload = tmp_path / ".copilot/installed-plugins/copilot-extensions/example-runtime"
    (payload / "scripts").mkdir(parents=True)
    (payload / "plugin.json").write_text(json.dumps({
        "name": "example-runtime", "runtimeScope": "machine-gated",
        "installerReadiness": "installer-readiness.json",
    }), encoding="utf-8")
    (payload / "scripts/install.sh").write_text("# inert fixture, never executed\n", encoding="utf-8")
    package = load_package(write_package(
        tmp_path / "requirements", "package.yaml",
        base_package(manage={}, resources=[{
            "type": "file", "id": "maintenance",
            "path": str(tmp_path / "maintenance-preserved.txt"), "strategy": "ensure-present",
            "content": "maintained\n", "maintenance_safe": True,
        }]),
    ))

    def policy(owner: str) -> None:
        root.mkdir(exist_ok=True)
        value = {
            **default_policy(), "owner": owner, "provenance": "explicit-user",
            "project": "example" if owner == "manager" else None,
            "external_controller": "example-controller" if owner == "external" else None,
            "user_disabled": owner == "disabled",
        }
        (root / "automatic-updates.json").write_text(
            "not JSON" if owner == "refused" else json.dumps(value), encoding="utf-8",
        )

    if case in {"manager", "external", "disabled", "refused"}:
        policy(case)
    transaction = ownership.suite_update_transaction
    if case == "handover":
        def enrolling(home: Path | None) -> CutoverLock:
            policy("manager")
            return transaction(home)
        monkeypatch.setattr(ownership, "suite_update_transaction", enrolling)
    calls: list[list[str]] = []
    healthy = False

    def runner(argv: list[str], *, timeout: int) -> resources.RunOutcome:
        nonlocal healthy
        calls.append(argv)
        if argv == ["example-runtime", "installer-readiness"]:
            return resources.RunOutcome(0 if healthy else 1, "", "unready" if not healthy else "")
        assert argv == ["bash", str(payload / "scripts/install.sh"), "update"]
        if case in {"standalone", "repair_failure"}:
            with pytest.raises(CutoverLockedError):
                with transaction(tmp_path):
                    pass
        if case == "repair_failure":
            raise OSError("controlled repair startup failure")
        healthy = True
        return resources.RunOutcome(0, "", "")

    implementation = reconcile.runtime_spot_check_results

    def check_runtime(**kwargs: Any) -> list[resources.ResourceResult]:
        return implementation(**kwargs, runner=runner)

    monkeypatch.setattr(reconcile, "runtime_spot_check_results", check_runtime)
    with transaction(tmp_path) if case == "held" else nullcontext():
        result = reconcile.restore(
            [package], "box-1", plat="linux", home=tmp_path,
            dry_run=False, maintenance_safe=True,
        )
    assert (tmp_path / "maintenance-preserved.txt").read_text() == "maintained\n"
    runtime = next(item for item in result.resource_results if item.type == "runtime-spot-check")
    repairs = [argv for argv in calls if argv[0] == "bash"]
    if case in {"standalone", "repair_failure"}:
        assert len(repairs) == 1
        assert runtime.changed
        assert runtime.status == ("changed" if case == "standalone" else "error")
    else:
        assert repairs == []
        assert not runtime.changed
        assert runtime.status == ("error" if case == "refused" else "deferred" if case == "held" else "blocked")
        if case in {"manager", "external", "disabled", "refused", "handover"}:
            assert "automatic runtime repair withheld by update ownership" in runtime.detail
        if runtime.blocked_reason is not None:
            assert "automatic runtime repair withheld by update ownership" in runtime.blocked_reason


@pytest.mark.parametrize("disabled", [False, True])
def test_runtime_repair_plan_never_acquires_or_mutates_the_update_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disabled: bool,
) -> None:
    root = tmp_path / "manager"
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(root))
    payload = tmp_path / ".copilot/installed-plugins/copilot-extensions/example-runtime"
    (payload / "scripts").mkdir(parents=True)
    (payload / "plugin.json").write_text(json.dumps({
        "name": "example-runtime", "runtimeScope": "machine-gated",
    }), encoding="utf-8")
    (payload / "scripts/install.sh").write_text("# inert fixture\n", encoding="utf-8")
    if disabled:
        root.mkdir()
        (root / "automatic-updates.json").write_text(
            json.dumps({**default_policy(), "user_disabled": True}), encoding="utf-8",
        )

    def unexpected_transaction(home: Path | None) -> CutoverLock:
        pytest.fail("a dry-run must not acquire or create the update transaction")

    monkeypatch.setattr(ownership, "suite_update_transaction", unexpected_transaction)
    calls: list[list[str]] = []

    def runner(argv: list[str], *, timeout: int) -> resources.RunOutcome:
        calls.append(argv)
        assert argv == ["example-runtime", "version"]
        return resources.RunOutcome(1, "", "unready")

    result = reconcile.runtime_spot_check_results(
        home=tmp_path, plat="linux", dry_run=True, runner=runner,
    )
    assert len(calls) == 1
    assert result[0].dry_run
    assert result[0].action == ("blocked" if disabled else "repair")
    assert not (root / "automatic-updates").exists()
