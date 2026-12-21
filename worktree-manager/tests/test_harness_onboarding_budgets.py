"""Regression tests for scaled onboarding preparation/installation budgets and progress."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import time
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pytest

from worktree_manager import (
    application_footprints,
    bootstrap_harness,
    harness_onboarding as onboarding,
    main_marketplace,
    promoted_footprint,
    registered_suite,
    runtime_identity,
)
from worktree_manager.runtime_source_update import _preparation_budget_seconds


def test_harness_onboarding_scales_preparation_and_install_budgets_and_logs_phases(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Multi-app onboarding scales preparation --deadline/timeout using
    _preparation_budget_seconds(len(required)) (well beyond 1800s) and scales
    install_prepared timeout by plan size while emitting phase progress lines."""
    commit = "a" * 40
    origin = "https://github.com/example/suite.git"
    root = tmp_path / "footprint"
    selector_path = tmp_path / "install-footprint"
    selector_path.write_bytes(b"new\n")
    slot = root / "apps" / "worktree-manager" / "versions" / "slot"
    slot.mkdir(parents=True)
    (slot / "runtime-source.json").write_text(
        json.dumps({"source_commit": commit}), encoding="utf-8",
    )
    producer = (
        tmp_path
        / "_runtime_assets"
        / "scripts"
        / "runtime-source-tools"
        / "tools"
        / "bootstrap_manager_release.py"
    )
    producer.parent.mkdir(parents=True)
    producer.write_text("", encoding="utf-8")

    roster = {f"app-{i}": ["control"] for i in range(10)}
    expected_prep_budget = _preparation_budget_seconds(len(roster))
    assert expected_prep_budget > 1800.0

    plan_items = tuple(
        application_footprints.Application(
            name=f"app-{i}",
            version="1.0.0",
            source=tmp_path / f"src-{i}",
            root=root / "apps" / f"app-{i}",
            environment="APP_HOME",
            declaration=b"{}",
            dependencies=(),
        )
        for i in range(10)
    )
    observed_runs: list[tuple[list[str], float]] = []
    observed_install: list[float] = []

    def fake_git(_checkout: Path, *args: str) -> str:
        return origin if args[:2] == ("remote", "get-url") else commit

    def fake_run(argv: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        timeout = float(options.get("timeout", 0.0))
        observed_runs.append((argv, timeout))
        return subprocess.CompletedProcess(argv, 0)

    def fake_install(command: list[str], *, timeout: float = 1800.0) -> int:
        del command
        observed_install.append(timeout)
        return 0

    before = time.monotonic()
    with patch.object(sys, "prefix", str(tmp_path)), \
            patch.object(onboarding, "__file__", str(tmp_path / "harness_onboarding.py")), \
            patch.object(application_footprints, "_selector_path", return_value=selector_path), \
            patch.object(runtime_identity, "running_application_slot", return_value=slot), \
            patch.object(bootstrap_harness, "_anchor", side_effect=lambda path: path), \
            patch.object(bootstrap_harness, "_git", side_effect=fake_git), \
            patch.object(onboarding, "_asset", return_value=ModuleType("writer")), \
            patch.object(registered_suite, "registrations", return_value=("control", {})), \
            patch.object(registered_suite, "required_applications", return_value=roster), \
            patch.object(registered_suite, "registered_plan", return_value=plan_items), \
            patch.object(onboarding, "install_prepared", side_effect=fake_install), \
            patch.object(promoted_footprint, "validate_promoted_commit"), \
            patch.object(main_marketplace, "sync_main_marketplace_from_checkout"), \
            patch.object(subprocess, "run", side_effect=fake_run):
        code = onboarding.main([
            "--root", str(root),
            "--srcroot", str(tmp_path / "src"),
            "--source-checkout", str(tmp_path / "control"),
            "--source-commit", commit,
            "--stage",
        ])

    assert code == 0
    assert len(observed_runs) == 2
    _marketplace_argv, _marketplace_timeout = observed_runs[0]
    suite_argv, suite_timeout = observed_runs[1]
    assert "--deadline" in suite_argv
    passed_deadline = float(suite_argv[suite_argv.index("--deadline") + 1])
    assert passed_deadline >= before + expected_prep_budget - 5.0
    assert suite_timeout >= expected_prep_budget - 10.0
    assert observed_install == [min(5400.0, max(1800.0, 600.0 + 360.0 * len(plan_items)))]

    out = capsys.readouterr().out
    for marker in (
        "[onboarding] phase: marketplace",
        "[onboarding] phase: roster",
        "[onboarding] phase: preparation (10 application(s)",
        "[onboarding] phase: planning",
        "[onboarding] phase: installation (10 application(s))",
    ):
        assert marker in out


def test_install_prepared_forwards_scaled_timeout_to_application_footprints() -> None:
    """install_prepared() passes --timeout <budget> to worktree_manager.application_footprints
    so both the parent wait and the child installation/TrustedRunner deadline match."""
    captured: list[tuple[list[str], float]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append((argv, float(kwargs["timeout"])))
        return subprocess.CompletedProcess(argv, 0)

    with patch.object(subprocess, "run", side_effect=fake_run):
        assert onboarding.install_prepared(["/tmp/fp", "--apply"], timeout=4200.0) == 0

    assert len(captured) == 1
    argv, parent_timeout = captured[0]
    assert parent_timeout == 4200.0
    assert "--timeout" in argv
    assert argv[argv.index("--timeout") + 1] == "4200.0"


def test_post_install_marketplace_sync_gets_fresh_deadline_after_long_prep_and_install(
    tmp_path: Path,
) -> None:
    """When preparation + installation advance past the preparation deadline while
    staying within the 7200s onboarding ceiling, post-install marketplace sync
    receives its own live bounded deadline and overlay refresh still runs."""
    commit = "b" * 40
    origin = "https://github.com/example/suite.git"
    root = tmp_path / "footprint"
    selector_path = tmp_path / "install-footprint"
    selector_path.write_bytes(b"new\n")
    slot = root / "apps" / "worktree-manager" / "versions" / "slot"
    slot.mkdir(parents=True)
    (slot / "runtime-source.json").write_text(
        json.dumps({"source_commit": commit}), encoding="utf-8",
    )
    producer = (
        tmp_path
        / "_runtime_assets"
        / "scripts"
        / "runtime-source-tools"
        / "tools"
        / "bootstrap_manager_release.py"
    )
    producer.parent.mkdir(parents=True)
    producer.write_text("", encoding="utf-8")

    roster = {"agent-worktrees": ["control"], "agent-dispatch": ["control"]}
    plan_items = (
        application_footprints.Application(
            name="agent-worktrees",
            version="1.0.0",
            source=tmp_path / "src-aw",
            root=root / "apps" / "agent-worktrees",
            environment="AGENT_WORKTREES_ROOT",
            declaration=b"{}",
            dependencies=(),
        ),
    )
    clock = [1000.0]
    sync_deadlines: list[float] = []
    refreshed: list[bool] = []

    def fake_git(_checkout: Path, *args: str) -> str:
        return origin if args[:2] == ("remote", "get-url") else commit

    def fake_run(argv: list[str], **_options: Any) -> subprocess.CompletedProcess[str]:
        if "--marketplace" not in argv:
            # Simulate a 2100s preparation phase (near the 2220s 2-app prep budget).
            clock[0] += 2100.0
        return subprocess.CompletedProcess(argv, 0)

    def fake_install(_command: list[str], *, timeout: float = 1800.0) -> int:
        del timeout
        # Simulate a 1500s installation phase, pushing clock to 4600s (well past prep_deadline ~3220s,
        # but well inside onboarding_ceiling = 1000 + 7200 = 8200s).
        clock[0] += 1500.0
        return 0

    def fake_sync(
        _checkout: Path, _commit: str, *, suite_root: Path, deadline: float,
    ) -> None:
        del suite_root
        sync_deadlines.append(deadline)

    def fake_refresh(*_args: Any, **_kwargs: Any) -> None:
        refreshed.append(True)

    with patch.object(time, "monotonic", side_effect=lambda: clock[0]), \
            patch.object(sys, "prefix", str(tmp_path)), \
            patch.object(onboarding, "__file__", str(tmp_path / "harness_onboarding.py")), \
            patch.object(application_footprints, "_selector_path", return_value=selector_path), \
            patch.object(runtime_identity, "running_application_slot", return_value=slot), \
            patch.object(bootstrap_harness, "_anchor", side_effect=lambda path: path), \
            patch.object(bootstrap_harness, "_git", side_effect=fake_git), \
            patch.object(onboarding, "_asset", return_value=ModuleType("writer")), \
            patch.object(registered_suite, "registrations", return_value=("control", {})), \
            patch.object(registered_suite, "required_applications", return_value=roster), \
            patch.object(registered_suite, "registered_plan", return_value=plan_items), \
            patch.object(onboarding, "install_prepared", side_effect=fake_install), \
            patch.object(promoted_footprint, "validate_promoted_commit"), \
            patch.object(promoted_footprint, "resolve_promoted_footprint_override_path", return_value=None), \
            patch.object(main_marketplace, "sync_main_marketplace_from_checkout", side_effect=fake_sync), \
            patch.object(onboarding, "_refresh_onboarded_overlays", side_effect=fake_refresh), \
            patch.object(subprocess, "run", side_effect=fake_run):
        code = onboarding.main([
            "--root", str(root),
            "--srcroot", str(tmp_path / "src"),
            "--source-checkout", str(tmp_path / "control"),
            "--source-commit", commit,
        ])

    assert code == 0
    assert len(sync_deadlines) == 1
    assert sync_deadlines[0] == pytest.approx(clock[0] + onboarding.FINALIZATION_SYNC_BUDGET_S)
    assert sync_deadlines[0] > clock[0]
    assert refreshed == [True]
