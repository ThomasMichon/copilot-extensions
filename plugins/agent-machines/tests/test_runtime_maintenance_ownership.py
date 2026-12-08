"""Real restore routing cannot reopen suite installation after suite admission."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from zdd.cutover_lock import CutoverLock, CutoverLockedError

from agent_machines import automatic_update_ownership as ownership
from agent_machines import reconcile, resources
from agent_machines.manifest import RequirementPackage, load_package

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
