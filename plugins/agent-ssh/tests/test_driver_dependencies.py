from __future__ import annotations

from contextlib import redirect_stdout
import argparse
import importlib.resources
import io
import json
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
from agent_procutil.owned_process import OwnedCleanupError

from agent_ssh import _worktrees, driver, mesh
from agent_ssh import driver_dependencies as dependencies


def test_only_selected_driver_dependencies_are_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    machines = tmp_path / "machines.yaml"
    machines.write_text(
        "machines:\n  first:\n    ssh:\n"
        "      driver: {plugin: example-provider, module: example}\n"
        "  second:\n    ssh:\n"
        "      driver: {plugin: example-provider, module: example}\n"
        "  direct: {hostname: direct}\n",
        encoding="utf-8",
    )
    module = tmp_path / "module.yaml"
    module.write_text(
        "module: example\nruntimeDependencies: [example-provider/runtime.client_v2]\n",
        encoding="utf-8",
    )
    calls: list[driver.Driver] = []

    def find(selected: driver.Driver, cwd: Path) -> Path:
        calls.append(selected)
        return module

    monkeypatch.setattr(driver, "find_module", find)
    assert dependencies.selected_dependencies(tmp_path, machines) == ("example-provider/runtime.client_v2",)
    assert calls == [driver.Driver("example-provider", "example")]


@pytest.mark.parametrize("composed", [False, True])
def test_composite_outbound_selection_is_per_machine_and_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, composed: bool,
) -> None:
    machines = tmp_path / "machines.yaml"
    machines.write_text(
        "machines:\n  first:\n    ssh:\n"
        "      driver: {plugin: example-composer, module: topology}\n"
        "      outbound: []\n"
        "  second:\n    ssh:\n"
        "      driver: {plugin: example-composer, module: topology}\n"
        "      outbound: [{plugin: example-provider, module: example}]\n",
        encoding="utf-8",
    )
    composer = tmp_path / "topology.yaml"
    composer.write_text(
        f"module: topology\ncomposesOutboundDrivers: {str(composed).lower()}\n",
        encoding="utf-8",
    )
    provider = tmp_path / "provider.yaml"
    provider.write_text("module: example\nruntimeDependencies: [example-provider/runtime]\n", encoding="utf-8")
    calls: list[str] = []

    def find(selected: driver.Driver, cwd: Path) -> Path:
        calls.append(selected.label)
        return composer if selected.module == "topology" else provider

    monkeypatch.setattr(driver, "find_module", find)
    assert dependencies.selected_dependencies(tmp_path, machines) == (
        ("example-provider/runtime",) if composed else ()
    )
    assert calls == (
        ["example-composer:topology", "example-provider:example"]
        if composed else ["example-composer:topology"]
    )


def test_composite_cycles_refuse_before_owner_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    machines = tmp_path / "machines.yaml"
    machines.write_text(
        "machines:\n  worker:\n    ssh:\n"
        "      driver: {plugin: example-composer, module: topology}\n"
        "      outbound: [{plugin: example-composer, module: topology}]\n",
        encoding="utf-8",
    )
    module = tmp_path / "module.yaml"
    module.write_text("module: topology\ncomposesOutboundDrivers: true\n", encoding="utf-8")
    monkeypatch.setattr(driver, "find_module", lambda *_: module)
    monkeypatch.setattr(dependencies, "repair_command", lambda: pytest.fail("cyclic selection reached an owner"))
    result = dependencies.maintain(tmp_path, machines=machines, apply=True)
    assert result["state"] == "failed"
    assert "cycle" in result["detail"]


@pytest.mark.parametrize(
    "apply,completion,required_satisfied,expected",
    [
        (False, "ready", True, "planned"),
        (True, "ready", True, "applied"),
        (True, "optional-incomplete", True, "applied"),
        (True, "incomplete", False, "failed"),
        (True, "optional-incomplete", False, "failed"),
        (True, "ready", False, "failed"),
    ],
)
def test_selected_dependencies_use_bound_owner_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    apply: bool, completion: str, required_satisfied: bool, expected: str,
) -> None:
    monkeypatch.setattr(dependencies, "selected_dependencies", lambda *_: ("example-provider/runtime",))
    monkeypatch.setattr(dependencies, "repair_command", lambda: (["python", "-m", "agent_machines"], {}))
    calls: list[list[str]] = []

    def request(
        command: list[str], environment: dict[str, str], cwd: Path, arguments: list[str],
    ) -> dict[str, Any]:
        calls.append(arguments)
        if "-c" in arguments:
            return {"schema": "copilot-extensions.installation-repair", "version": 1, "refresh": 1}
        if "--apply" in arguments:
            return {
                "status": completion,
                "requiredSatisfied": required_satisfied,
                "interrupted": False,
                "outcomes": [
                    {
                        "module": "example-market::example-provider/runtime",
                        "classification": "required",
                        "observedBefore": {"state": "ready", "reason": "validated-owner-readiness"},
                        "observedAfter": {"state": "ready", "reason": "validated-owner-readiness"},
                        "installer": {"status": "exited", "exitCode": 0},
                        "blockedBy": [],
                        "restartRequired": False,
                    },
                    {
                        "module": "example-market::example-provider/optional",
                        "classification": "optional",
                        "observedBefore": {
                            "state": "unknown",
                            "reason": "ordinary-legacy-ownership-unresolved",
                        },
                        "observedAfter": None,
                        "installer": None,
                        "blockedBy": [],
                        "restartRequired": False,
                    },
                ],
            }
        return {
            "schema": "copilot-extensions.installation-repair", "version": 1,
            "available": ["example-market::example-provider/runtime"],
            "selected": ["example-market::example-provider/runtime"], "planDigest": "bound-plan",
            "outcomes": [{"restart": "none"}],
        }

    monkeypatch.setattr(dependencies, "_request", request)
    result = dependencies.maintain(tmp_path, apply=apply)
    assert result["state"] == expected
    assert any("--apply" in call for call in calls) is apply
    if apply:
        assert calls[-1][-4:] == ["--apply", "--refresh", "--expected-plan-digest", "bound-plan"]
        assert calls[-1][calls[-1].index("--module") + 1] == "example-market::example-provider/runtime"
    if apply and completion == "optional-incomplete" and required_satisfied:
        assert "example-market::example-provider/optional" in result["detail"]
        assert "unknown: ordinary-legacy-ownership-unresolved" in result["detail"]
        assert "example-market::example-provider/runtime" not in result["detail"]


def test_optional_incomplete_warning_filters_satisfied_configuration_empty_and_keeps_failing_state() -> None:
    report = {
        "status": "optional-incomplete",
        "requiredSatisfied": True,
        "interrupted": False,
        "outcomes": [
            {
                "module": "market::pkg/opt-empty-owner-flag",
                "classification": "optional",
                "configurationEmpty": "satisfied",
                "observedBefore": {"state": "configuration-empty", "reason": "validated-owner-readiness"},
                "observedAfter": None,
                "installer": None,
                "blockedBy": [],
                "restartRequired": False,
                "satisfied": True,
            },
            {
                "module": "market::pkg/opt-empty-policy-fallback",
                "classification": "optional",
                "configurationEmpty": "satisfied",
                "observedBefore": {"state": "configuration-empty", "reason": "validated-owner-readiness"},
                "observedAfter": None,
                "installer": None,
                "blockedBy": [],
                "restartRequired": False,
            },
            {
                "module": "market::pkg/opt-empty-unsatisfied",
                "classification": "optional",
                "configurationEmpty": "missing",
                "observedBefore": {"state": "configuration-empty", "reason": "validated-owner-readiness"},
                "observedAfter": None,
                "installer": None,
                "blockedBy": [],
                "restartRequired": False,
                "satisfied": False,
            },
            {
                "module": "market::pkg/opt-not-ready",
                "classification": "optional",
                "observedBefore": {"state": "missing", "reason": "validated-owner-readiness"},
                "observedAfter": {"state": "not-ready", "reason": "validated-owner-readiness"},
                "installer": {"status": "exited", "exitCode": 0},
                "blockedBy": [],
                "restartRequired": False,
                "satisfied": False,
            },
        ],
    }
    warning = dependencies._optional_incomplete_warning(report)
    assert "opt-empty-owner-flag" not in warning
    assert "opt-empty-policy-fallback" not in warning
    assert "market::pkg/opt-empty-unsatisfied (configuration-empty: validated-owner-readiness)" in warning
    assert "market::pkg/opt-not-ready (not-ready: validated-owner-readiness)" in warning


def test_legacy_owner_omitting_policy_evidence_does_not_misreport_configuration_empty() -> None:
    legacy_empty_outcome: dict[str, Any] = {
        "module": "market::pkg/opt-legacy-empty",
        "classification": "optional",
        "observedBefore": {"state": "configuration-empty", "reason": "validated-owner-readiness"},
        "observedAfter": None,
        "installer": None,
        "blockedBy": [],
        "restartRequired": False,
    }
    mixed_report: dict[str, Any] = {
        "status": "optional-incomplete",
        "requiredSatisfied": True,
        "interrupted": False,
        "outcomes": [
            legacy_empty_outcome,
            {
                "module": "market::pkg/opt-legacy-failed",
                "classification": "optional",
                "observedBefore": {"state": "unknown", "reason": "ordinary-legacy-ownership-unresolved"},
                "observedAfter": None,
                "installer": None,
                "blockedBy": [],
                "restartRequired": False,
            },
        ],
    }
    mixed_warning = dependencies._optional_incomplete_warning(mixed_report)
    assert "opt-legacy-empty" not in mixed_warning
    assert "market::pkg/opt-legacy-failed (unknown: ordinary-legacy-ownership-unresolved)" in mixed_warning

    only_empty_report: dict[str, Any] = {
        "status": "optional-incomplete",
        "requiredSatisfied": True,
        "interrupted": False,
        "outcomes": [legacy_empty_outcome],
    }
    only_empty_warning = dependencies._optional_incomplete_warning(only_empty_report)
    assert "market::pkg/opt-legacy-empty (configuration-empty; satisfaction policy unknown)" in only_empty_warning


def test_oversized_and_multi_context_optional_warnings_stay_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    report = {
        "status": "optional-incomplete",
        "requiredSatisfied": True,
        "interrupted": False,
        "outcomes": [
            {
                "module": f"example-market::{'a' * 200}/opt-{index:03d}",
                "classification": "optional",
                "observedBefore": {
                    "state": "unknown",
                    "reason": "ordinary-legacy-ownership-unresolved",
                },
                "observedAfter": None,
                "installer": None,
                "blockedBy": [],
                "restartRequired": False,
                "satisfied": False,
            }
            for index in range(256)
        ],
    }
    single_warning = dependencies._optional_incomplete_warning(report)
    assert len(single_warning.encode("utf-8")) <= driver.MAX_TEXT
    assert "more)" in single_warning

    roots = [tmp_path / f"repo-{index}" for index in range(20)]
    monkeypatch.setattr(
        dependencies, "_maintain",
        lambda cwd, **kwargs: (
            driver.make_result(
                "applied",
                f"selected required driver runtime dependencies converged; warning: {single_warning}"[:driver.MAX_TEXT],
            ),
            True,
        ),
    )
    args = argparse.Namespace(project_root=roots, machines=None, apply=True, json=True)
    assert dependencies.command(args) == 0
    captured = capsys.readouterr()
    assert len(captured.err.encode("utf-8")) < 65536
    assert len(captured.err.encode("utf-8")) <= driver.MAX_TEXT + 128
    payload = json.loads(captured.out)
    assert payload["state"] == "applied"
    assert len(payload["detail"].encode("utf-8")) <= driver.MAX_TEXT


@pytest.mark.parametrize(
    "returncode,arguments,payload,should_accept",
    [
        (2, ["installation-repair", "--apply"], {"status": "optional-incomplete", "requiredSatisfied": True, "interrupted": False}, True),
        (2, ["installation-repair", "--apply"], {"status": "incomplete", "requiredSatisfied": False, "interrupted": False}, False),
        (2, ["installation-repair", "--apply"], {"status": "optional-incomplete", "requiredSatisfied": False, "interrupted": False}, False),
        (2, ["installation-repair", "--apply"], {"status": "optional-incomplete", "requiredSatisfied": True, "interrupted": True}, False),
        (1, ["installation-repair", "--apply"], {"status": "optional-incomplete", "requiredSatisfied": True, "interrupted": False}, False),
        (2, ["installation-repair"], {"status": "optional-incomplete", "requiredSatisfied": True, "interrupted": False}, False),
    ],
)
def test_request_accepts_exit_two_only_for_apply_optional_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    returncode: int, arguments: list[str], payload: dict[str, Any], should_accept: bool,
) -> None:
    completed = subprocess.CompletedProcess(
        args=["python", *arguments], returncode=returncode,
        stdout=json.dumps(payload), stderr="",
    )
    monkeypatch.setattr(_worktrees, "run_caller_owned", lambda *a, **k: completed)
    if should_accept:
        assert dependencies._request(["python"], {}, tmp_path, arguments) == payload
    else:
        with pytest.raises(driver.DriverError, match="refused dependency maintenance"):
            dependencies._request(["python"], {}, tmp_path, arguments)


def test_command_preserves_optional_incomplete_warning_and_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    warning_detail = (
        "selected required driver runtime dependencies converged; "
        "warning: skipped/incomplete optional module(s): "
        "example-market::example-provider/opt (ordinary-legacy-ownership-unresolved)"
    )
    monkeypatch.setattr(
        dependencies, "_maintain",
        lambda cwd, **kwargs: (driver.make_result("applied", warning_detail), True),
    )
    args = argparse.Namespace(project_root=[tmp_path], machines=None, apply=True, json=True)
    assert dependencies.command(args) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["state"] == "applied"
    assert "example-market::example-provider/opt" in payload["detail"]
    assert "ordinary-legacy-ownership-unresolved" in payload["detail"]
    assert "example-market::example-provider/opt" in captured.err
    assert "ordinary-legacy-ownership-unresolved" in captured.err


def test_no_selected_dependency_never_resolves_or_executes_an_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dependencies, "selected_dependencies", lambda *_: ())
    monkeypatch.setattr(dependencies, "repair_command", lambda: pytest.fail("unselected owner"))
    assert dependencies.maintain(tmp_path, apply=True)["state"] == "ready"


def test_owner_failure_is_not_reported_as_convergence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dependencies, "selected_dependencies", lambda *_: ("example-provider/runtime",))
    monkeypatch.setattr(dependencies, "repair_command", lambda: (_ for _ in ()).throw(
        RuntimeError("owner-unavailable")
    ))
    result = dependencies.maintain(tmp_path, apply=True)
    assert result["state"] == "failed"
    assert "owner-unavailable" in result["detail"]


@pytest.mark.parametrize("restart", ["session", "machine"])
def test_restart_bearing_closure_refuses_before_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restart: str,
) -> None:
    monkeypatch.setattr(dependencies, "selected_dependencies", lambda *_: ("example-provider/runtime",))
    monkeypatch.setattr(dependencies, "repair_command", lambda: (["python", "-m", "agent_machines"], {}))
    calls: list[list[str]] = []

    def request(
        command: list[str], environment: dict[str, str], cwd: Path, arguments: list[str],
    ) -> dict[str, Any]:
        calls.append(arguments)
        if "-c" in arguments:
            return {"schema": "copilot-extensions.installation-repair", "version": 1, "refresh": 1}
        return {
            "schema": "copilot-extensions.installation-repair", "version": 1,
            "available": ["example-market::example-provider/runtime"],
            "selected": ["example-market::example-provider/runtime"], "planDigest": "bound-plan",
            "outcomes": [{"restart": restart}, {"restart": "none"}],
        }

    monkeypatch.setattr(dependencies, "_request", request)
    result = dependencies.maintain(tmp_path, apply=True)
    assert result["state"] == "failed"
    assert "restart-free closures" in result["detail"]
    assert not any("--apply" in call for call in calls)


def test_legacy_missing_descriptor_reports_unsupported_before_any_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dependencies, "selected_dependencies", lambda *_: ("example-provider/runtime",))
    monkeypatch.setattr(dependencies, "repair_command", lambda: (["python", "-m", "agent_machines"], {}))
    calls: list[list[str]] = []

    def request(
        command: list[str], environment: dict[str, str], cwd: Path, arguments: list[str],
    ) -> dict[str, Any]:
        calls.append(arguments)
        assert "-c" in arguments
        output = io.StringIO()
        with monkeypatch.context() as patch:
            patch.setattr(importlib.resources, "files", lambda _: tmp_path)
            with redirect_stdout(output):
                exec(arguments[1], {})
        return cast(dict[str, Any], json.loads(output.getvalue()))

    monkeypatch.setattr(dependencies, "_request", request)
    result = dependencies.maintain(tmp_path, apply=True)
    assert result["state"] == "failed"
    assert "update its owning installation" in result["detail"]
    assert len(calls) == 1


@pytest.mark.parametrize("attempted", [False, True])
def test_multiple_repositories_continue_only_after_preapply_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], attempted: bool,
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    calls: list[Path] = []

    def maintain(
        cwd: Path, *, machines: Path | None = None, apply: bool = False,
    ) -> tuple[dict[str, Any], bool]:
        calls.append(cwd)
        if cwd == first:
            return driver.make_result("failed", "owner unavailable"), attempted
        return driver.make_result("applied", "dependency converged"), True

    monkeypatch.setattr(dependencies, "_maintain", maintain)
    args = argparse.Namespace(project_root=[first, second], machines=None, apply=True, json=True)
    assert dependencies.command(args) == 1
    assert json.loads(capsys.readouterr().out)["state"] == "failed"
    assert calls == ([first] if attempted else [first, second])


def test_unconfirmed_native_cleanup_is_not_downgraded_to_a_preapply_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    failure = OwnedCleanupError(None)

    def select(*_: Any) -> tuple[str, ...]:
        raise failure

    monkeypatch.setattr(dependencies, "selected_dependencies", select)
    with pytest.raises(OwnedCleanupError) as caught:
        dependencies.maintain(tmp_path, apply=True)
    assert caught.value is failure


@pytest.mark.parametrize("status", ["not-required", "unavailable", "unbound", "error"])
def test_missing_local_topology_requires_a_successful_external_scope_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str,
) -> None:
    calls: list[Path] = []
    monkeypatch.setattr(_worktrees, "validate_context", lambda: None)
    monkeypatch.setattr(mesh, "find_machines_file", lambda _: None)

    def state_root(cwd: Path, own: object) -> tuple[None, str]:
        calls.append(cwd)
        return None, status

    monkeypatch.setattr(_worktrees, "state_root", state_root)
    monkeypatch.setattr(dependencies, "repair_command", lambda: pytest.fail("unknown topology reached installation"))
    result = dependencies.maintain(tmp_path, apply=True)
    assert result["state"] == ("ready" if status == "not-required" else "failed")
    assert calls == [tmp_path]


def test_external_lookup_retains_unconfirmed_native_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    failure = OwnedCleanupError(None)

    def run(*args: object, **kwargs: object) -> object:
        raise failure

    monkeypatch.setattr(_worktrees, "run_caller_owned", run)
    with pytest.raises(OwnedCleanupError) as caught:
        _worktrees._read_state_root(["owner"], {}, tmp_path, None)
    assert caught.value is failure


def test_external_lookup_timeout_through_the_real_reader_is_not_an_empty_fleet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(_worktrees, "validate_context", lambda: None)
    monkeypatch.setattr(mesh, "find_machines_file", lambda _: None)

    def run(argv: list[str], **kwargs: object) -> object:
        calls.append(argv)
        raise subprocess.TimeoutExpired(argv, 5)

    monkeypatch.setattr(_worktrees, "run_caller_owned", run)
    monkeypatch.setattr(dependencies, "repair_command", lambda: pytest.fail("failed lookup reached installation"))
    result = dependencies.maintain(tmp_path, apply=True)
    assert result["state"] == "failed"
    assert "unavailable" in result["detail"]
    assert len(calls) == 1
