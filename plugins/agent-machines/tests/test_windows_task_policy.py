"""Tests for per-machine Windows Scheduled Task logon-type policy and resource handler."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agent_machines.manifest import ManifestError, load_package
from agent_machines.resources import ResourceContext, RunOutcome, resolve_resources
from agent_machines.resource_windows_task_policy import WindowsTaskPolicyResourceHandler
from agent_machines.windows_task_policy import (
    POLICY_SCHEMA,
    POLICY_VERSION,
    TaskLogonObservation,
    WindowsTaskPolicyError,
    effective_logon_type,
    find_mismatched_tasks,
    read_windows_task_policy,
    write_windows_task_policy,
)


def _ctx(home: Path, stdout: str = "[]", returncode: int = 0) -> ResourceContext:
    def _runner(_cmd: list[str]) -> RunOutcome:
        return RunOutcome(returncode, stdout, "")

    return ResourceContext(
        home=home,
        repo_paths={},
        platform="windows",
        runner=_runner,
    )


def test_policy_defaults_to_interactive_when_absent(tmp_path: Path) -> None:
    policy = tmp_path / ".copilot-extensions" / "windows-task-policy.json"
    assert read_windows_task_policy(policy) is None
    assert effective_logon_type(policy) == "interactive"


def test_policy_write_and_read_round_trip(tmp_path: Path) -> None:
    policy = tmp_path / ".copilot-extensions" / "windows-task-policy.json"
    written = write_windows_task_policy("S4U", policy)
    assert written == policy
    raw = json.loads(policy.read_text(encoding="utf-8"))
    assert raw == {
        "schema": POLICY_SCHEMA,
        "version": POLICY_VERSION,
        "logon_type": "s4u",
    }
    assert read_windows_task_policy(policy) == "s4u"
    assert effective_logon_type(policy) == "s4u"


@pytest.mark.parametrize(
    "payload",
    [
        {"schema": "wrong", "version": 1, "logon_type": "s4u"},
        {"schema": POLICY_SCHEMA, "version": 2, "logon_type": "s4u"},
        {"schema": POLICY_SCHEMA, "version": 1, "logon_type": "password"},
        {"schema": POLICY_SCHEMA, "version": 1, "logon_type": "s4u", "extra": True},
    ],
)
def test_policy_rejects_invalid_documents(tmp_path: Path, payload: dict[str, Any]) -> None:
    policy = tmp_path / "windows-task-policy.json"
    policy.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(WindowsTaskPolicyError):
        read_windows_task_policy(policy)


def test_handler_returns_structured_error_on_corrupt_policy_file(tmp_path: Path) -> None:
    policy_path = tmp_path / ".copilot-extensions" / "windows-task-policy.json"
    policy_path.parent.mkdir(parents=True)
    policy_path.write_text("{not-json", encoding="utf-8")
    pkg_file = tmp_path / "policy.yaml"
    pkg_file.write_text(
        "schema_version: 3\n"
        "package: repo-a/tasks\n"
        "gate: [host-a]\n"
        "resources:\n"
        "  - type: windows-task-policy\n"
        "    logon_type: s4u\n"
        f"    policy_path: {json.dumps(str(policy_path))}\n",
        encoding="utf-8",
    )
    resolved, findings = resolve_resources([load_package(pkg_file)], "host-a", "windows")
    assert not findings
    handler = WindowsTaskPolicyResourceHandler()
    result = handler.apply(resolved[0], _ctx(tmp_path), dry_run=False)
    assert result.action == "error"
    assert result.status == "error"
    assert "Invalid policy JSON" in result.detail


def test_handler_reports_unavailable_audit_on_query_failure(tmp_path: Path) -> None:
    policy_path = tmp_path / ".copilot-extensions" / "windows-task-policy.json"
    pkg_file = tmp_path / "policy.yaml"
    pkg_file.write_text(
        "schema_version: 3\n"
        "package: repo-a/tasks\n"
        "gate: [host-a]\n"
        "resources:\n"
        "  - type: windows-task-policy\n"
        "    logon_type: s4u\n"
        f"    policy_path: {json.dumps(str(policy_path))}\n",
        encoding="utf-8",
    )
    resolved, _ = resolve_resources([load_package(pkg_file)], "host-a", "windows")
    handler = WindowsTaskPolicyResourceHandler()
    result = handler.apply(resolved[0], _ctx(tmp_path, stdout="", returncode=1), dry_run=True)
    assert "scheduled-task audit unavailable" in result.detail


def test_manifest_validates_windows_task_policy_resource(tmp_path: Path) -> None:
    good = tmp_path / "good.yaml"
    good.write_text(
        "schema_version: 3\n"
        "package: test/windows-task-policy\n"
        "gate: [host-a]\n"
        "resources:\n"
        "  - type: windows-task-policy\n"
        "    logon_type: s4u\n"
        "    platforms: [windows]\n",
        encoding="utf-8",
    )
    pkg = load_package(good)
    assert pkg.resources[0]["type"] == "windows-task-policy"
    assert pkg.resources[0]["logon_type"] == "s4u"

    bad = tmp_path / "bad.yaml"
    bad.write_text(
        "schema_version: 3\n"
        "package: test/bad-task-policy\n"
        "gate: [host-a]\n"
        "resources:\n"
        "  - type: windows-task-policy\n"
        "    logon_type: password\n",
        encoding="utf-8",
    )
    with pytest.raises(ManifestError, match="logon_type"):
        load_package(bad)


def test_handler_applies_on_windows_only() -> None:
    handler = WindowsTaskPolicyResourceHandler()
    decl = {"type": "windows-task-policy", "logon_type": "s4u"}
    assert handler.applies_on(decl, "windows") is True
    assert handler.applies_on(decl, "linux") is False
    assert handler.applies_on(decl, "wsl") is False


def test_handler_detects_conflicting_logon_types(tmp_path: Path) -> None:
    pkg_a = tmp_path / "a.yaml"
    pkg_a.write_text(
        "schema_version: 3\n"
        "package: repo-a/tasks\n"
        "gate: [host-a]\n"
        "resources:\n"
        "  - type: windows-task-policy\n"
        "    logon_type: s4u\n",
        encoding="utf-8",
    )
    pkg_b = tmp_path / "b.yaml"
    pkg_b.write_text(
        "schema_version: 3\n"
        "package: repo-b/tasks\n"
        "gate: [host-a]\n"
        "resources:\n"
        "  - type: windows-task-policy\n"
        "    logon_type: interactive\n",
        encoding="utf-8",
    )
    resolved, findings = resolve_resources(
        [load_package(pkg_a), load_package(pkg_b)],
        "host-a",
        "windows",
    )
    assert resolved
    assert any(f.level == "error" and f.code == "resource-conflict" for f in findings)


def test_handler_dry_run_and_apply_with_task_drift_audit(tmp_path: Path) -> None:
    policy_path = tmp_path / ".copilot-extensions" / "windows-task-policy.json"
    tasks_json = json.dumps(
        [
            {"name": "Agent Bridge", "logon_type": "Interactive", "run_level": "Limited", "state": "Ready"},
            {"name": "agent-dispatch", "logon_type": "S4U", "run_level": "Limited", "state": "Ready"},
            {"name": "AgentVault", "logon_type": "S4U", "run_level": "Limited", "state": "Ready"},
        ]
    )
    pkg_file = tmp_path / "policy.yaml"
    pkg_file.write_text(
        "schema_version: 3\n"
        "package: repo-a/tasks\n"
        "gate: [host-a]\n"
        "resources:\n"
        "  - type: windows-task-policy\n"
        "    logon_type: s4u\n"
        f"    policy_path: {json.dumps(str(policy_path))}\n",
        encoding="utf-8",
    )
    resolved, findings = resolve_resources([load_package(pkg_file)], "host-a", "windows")
    assert not findings
    handler = WindowsTaskPolicyResourceHandler()
    ctx = _ctx(tmp_path, stdout=tasks_json)

    preview = handler.apply(resolved[0], ctx, dry_run=True)
    assert preview.status == "changed"
    assert preview.changed is True
    assert not policy_path.exists()
    assert "Agent Bridge (Interactive -> S4U)" in preview.detail
    assert "limited interactive principal required): AgentVault" in preview.detail

    applied = handler.apply(resolved[0], ctx, dry_run=False)
    assert applied.status == "changed"
    assert applied.changed is True
    assert applied.action == "write"
    assert read_windows_task_policy(policy_path) == "s4u"
    assert "one-time elevated re-registration required" in applied.detail

    # Second run is idempotent on the policy file and reports clean alignment once tasks match.
    aligned_json = json.dumps(
        [
            {"name": "Agent Bridge", "logon_type": "S4U", "run_level": "Limited", "state": "Ready"},
            {"name": "agent-dispatch", "logon_type": "S4U", "run_level": "Limited", "state": "Ready"},
            {"name": "AgentVault", "logon_type": "Interactive", "run_level": "Limited", "state": "Ready"},
        ]
    )
    second = handler.apply(resolved[0], _ctx(tmp_path, stdout=aligned_json), dry_run=False)
    assert second.status == "ok"
    assert second.changed is False
    assert second.action == "none"
    assert "all 3 observed suite task(s) match their applicable principals" in second.detail


def test_find_mismatched_tasks() -> None:
    obs = [
        TaskLogonObservation(name="Agent Bridge", logon_type="Interactive"),
        TaskLogonObservation(name="agent-dispatch", logon_type="S4U"),
        TaskLogonObservation(name="agentvault-slot", logon_type="Interactive", run_level="Highest"),
        TaskLogonObservation(name="AgentVault", logon_type="Interactive", run_level="Limited"),
    ]
    mismatched = find_mismatched_tasks(obs, "s4u")
    assert [m.name for m in mismatched] == ["Agent Bridge", "agentvault-slot"]


def test_default_policy_path_honors_env_override_for_current_home_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_machines.windows_task_policy import default_policy_path

    override = tmp_path / "custom-policy.json"
    monkeypatch.setenv("COPILOT_EXTENSIONS_WINDOWS_TASK_POLICY", str(override))
    assert default_policy_path(None) == override
    assert default_policy_path(Path.home()) == override
    alt_home = tmp_path / "alt-home"
    alt_home.mkdir()
    assert default_policy_path(alt_home) == alt_home / ".copilot-extensions" / "windows-task-policy.json"


def test_windows_registration_script_honors_s4u_policy(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from agent_machines import self_update_tasks
    from agent_machines.self_update_state import TIER_SPECS
    from agent_machines.windows_scheduler_registration import windows_registration_script

    snap = SimpleNamespace(
        present=False,
        task_name=TIER_SPECS["sweep"].task_name,
        task_path="\\",
        observed_user="EXAMPLE\\user",
    )
    default_script = windows_registration_script(
        "self", self_update_tasks, "sweep", snap, home=tmp_path
    )
    assert "-LogonType Interactive" in default_script

    write_windows_task_policy("s4u", tmp_path / ".copilot-extensions" / "windows-task-policy.json")
    s4u_script = windows_registration_script(
        "self", self_update_tasks, "sweep", snap, home=tmp_path
    )
    assert "-LogonType S4U" in s4u_script


def test_health_jobs_xml_honors_s4u_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_machines import health_jobs as jobs

    policy_file = tmp_path / "windows-task-policy.json"
    monkeypatch.setenv("COPILOT_EXTENSIONS_WINDOWS_TASK_POLICY", str(policy_file))
    kwargs = dict(
        platform="win32",
        payload=r"C:\Example Tools\payload",
        store=r"C:\Example Data\store",
        policy_token="a" * 64,
        user_id="S-1-5-21-111-222-333-1001",
        windows_root=r"C:\Windows",
        gui_python=r"C:\Example Python\pythonw.exe",
        runtime_site=r"C:\Example Runtime\Lib\site-packages",
    )
    default_xml = jobs.prepare(**kwargs)["artifacts"]["agent-machines-health.xml"]
    assert "<LogonType>InteractiveToken</LogonType>" in default_xml

    write_windows_task_policy("s4u", policy_file)
    s4u_xml = jobs.prepare(**kwargs)["artifacts"]["agent-machines-health.xml"]
    assert "<LogonType>S4U</LogonType>" in s4u_xml

    # Malformed policy fails closed instead of silently downgrading to Interactive.
    policy_file.write_text("{bad-json", encoding="utf-8")
    with pytest.raises(jobs.JobError, match="invalid-windows-task-policy"):
        jobs.prepare(**kwargs)
    # Explicit historical logon_type overrides live selector for recovery validation.
    recovered_xml = jobs.prepare(**kwargs, logon_type="S4U")["artifacts"]["agent-machines-health.xml"]
    assert "<LogonType>S4U</LogonType>" in recovered_xml


def test_task_definition_matches_triggers_both_mode_transitions(tmp_path: Path) -> None:
    from agent_machines import self_update_tasks
    from agent_machines.scheduler_retirement import windows_definition_owned
    from agent_machines.self_update_state import TIER_SPECS
    from agent_machines.self_update_tasks import ScheduledTaskSnapshot

    spec = TIER_SPECS["sweep"]
    args = self_update_tasks.task_action_arguments("sweep", home=tmp_path)
    def _snap(logon: str) -> ScheduledTaskSnapshot:
        return ScheduledTaskSnapshot(
            present=True,
            task_name=spec.task_name,
            task_path="\\",
            observed_user="EXAMPLE\\user",
            user_id="EXAMPLE\\user",
            execute="conhost.exe",
            arguments=args,
            working_directory=self_update_tasks.task_working_directory(tmp_path),
            description=self_update_tasks.task_description("sweep"),
            logon_type=logon,
            run_level="Limited",
            action_count=1,
            trigger_count=1,
            trigger_kind=spec.schedule_kind,
            trigger_value=spec.schedule_value,
            repetition_seconds=0,
            start_boundary="2026-01-01T03:00:00",
            end_boundary="",
            execution_limit_seconds=0,
            random_delay_seconds=0,
            disallow_start_if_on_batteries=False,
            stop_if_going_on_batteries=False,
            start_when_available=True,
        )

    snap_interactive = _snap("Interactive")
    snap_s4u = _snap("S4U")

    # Under default Interactive policy: both modes are owned, only Interactive is current.
    assert windows_definition_owned(
        "self", self_update_tasks, snap_s4u, "sweep", home=tmp_path, expected_user="EXAMPLE\\user"
    ) is True
    assert self_update_tasks.task_definition_matches(snap_interactive, "sweep", home=tmp_path) is True
    assert self_update_tasks.task_definition_matches(snap_s4u, "sweep", home=tmp_path) is False

    # Under S4U policy: both modes remain owned, only S4U is current.
    write_windows_task_policy("s4u", tmp_path / ".copilot-extensions" / "windows-task-policy.json")
    assert windows_definition_owned(
        "self", self_update_tasks, snap_interactive, "sweep", home=tmp_path, expected_user="EXAMPLE\\user"
    ) is True
    assert self_update_tasks.task_definition_matches(snap_interactive, "sweep", home=tmp_path) is False
    assert self_update_tasks.task_definition_matches(snap_s4u, "sweep", home=tmp_path) is True
