"""Execute read-only query scripts against inert ScheduledTasks evidence."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from agent_procutil import no_window_kwargs

from agent_machines import fleet_update_tasks, self_update_tasks
from agent_machines import scheduler_retirement as retirement
from agent_machines.fleet_update_state import TIER_SPECS as FLEET_TIERS
from agent_machines.self_update_state import TIER_SPECS
from agent_machines.windows_scheduler_query import (
    windows_task_lookup_script,
    windows_task_query_script,
)

from ._scheduler_safety_helpers import powershell_task_provider


@pytest.fixture(scope="module")
def powershell() -> str:
    host = shutil.which("pwsh")
    if host is None:
        pytest.skip("PowerShell is required for isolated task-query contracts")
    return host


def run_query(
    host: str, provider: str, task_name: str, *,
    ambiguity_error: str = "multiple same-name tasks aren't supported",
) -> subprocess.CompletedProcess[str]:
    script = windows_task_query_script(task_name, ambiguity_error=ambiguity_error)
    return subprocess.run(
        [host, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", provider + script],
        capture_output=True, encoding="utf-8", timeout=10, **no_window_kwargs(),
    )


@pytest.mark.parametrize("tasks", [fleet_update_tasks, self_update_tasks], ids=["fleet", "self"])
@pytest.mark.parametrize("case", [
    "valid", "absent", "denied", "unrelated_not_found", "ambiguous", "foreign_path",
    "empty_actions", "empty_triggers", "multiple_actions", "multiple_triggers",
    "null_actions", "null_triggers",
])
def test_query_retains_named_lookup_and_definition_evidence(
    tmp_path: Path, powershell: str, tasks: ModuleType, case: str,
) -> None:
    name = tasks.TIER_SPECS["sweep"].task_name
    result = run_query(
        powershell, powershell_task_provider(tasks, tmp_path, case=case), name,
    )
    assert result.stderr.startswith(f"queried={name}\n")
    if case in {"absent", "denied", "unrelated_not_found", "ambiguous"}:
        assert result.returncode != 0
        expected = (
            "absence cannot be verified" if case == "absent"
            else "multiple same-name" if case == "ambiguous"
            else "controlled task-query failure"
        )
        assert expected in result.stderr
        return
    assert result.returncode == 0, result.stderr
    evidence = json.loads(result.stdout)
    assert evidence["task_name"] == name
    assert evidence["present"] is True
    assert evidence["task_path"] == ("\\Foreign\\" if case == "foreign_path" else "\\")
    if case.startswith(("empty_", "null_", "multiple_")):
        field = "action_count" if case.endswith("actions") else "trigger_count"
        assert evidence[field] == (2 if case.startswith("multiple_") else 0)
        assert "execute" not in evidence
    else:
        assert evidence["execute"] == "conhost.exe"
        assert evidence["arguments"] == tasks.task_action_arguments("sweep", home=tmp_path)
        assert evidence["working_directory"] == tasks.task_working_directory(tmp_path)
        assert evidence["trigger_kind"] == "daily"
        assert evidence["trigger_value"] == 1


@pytest.mark.parametrize("provider_error", [False, True])
def test_not_found_query_cannot_supply_absence_evidence(
    tmp_path: Path, powershell: str, provider_error: bool,
) -> None:
    provider = (
        powershell_task_provider(self_update_tasks, tmp_path, case="absent")
        if provider_error else
        "function Get-ScheduledTask { [CmdletBinding()] param([string]$TaskName) }\n"
    )
    result = run_query(
        powershell, provider, TIER_SPECS["sweep"].task_name,
    )
    assert result.returncode != 0
    assert "absence cannot be verified" in result.stderr
    assert not result.stdout.strip()


@pytest.mark.parametrize("case", ["valid", "multiple_actions"])
@pytest.mark.parametrize("returned_name", [None, "", "foreign-task", 42, False])
def test_query_refuses_missing_or_foreign_returned_names(
    tmp_path: Path, powershell: str, case: str, returned_name: object,
) -> None:
    provider = powershell_task_provider(
        self_update_tasks, tmp_path, case=case, returned_name=returned_name,
        omit_task_name=returned_name is None,
    )
    result = run_query(powershell, provider, TIER_SPECS["sweep"].task_name)
    assert result.returncode != 0
    assert "different or unknown task name" in result.stderr
    assert not result.stdout.strip()


@pytest.mark.parametrize("case", ["valid", "multiple_actions"])
def test_query_retains_requested_spelling_after_case_insensitive_identity_check(
    tmp_path: Path, powershell: str, case: str,
) -> None:
    name = TIER_SPECS["sweep"].task_name
    provider = powershell_task_provider(
        self_update_tasks, tmp_path, case=case, returned_name=name.upper(),
    )
    result = run_query(powershell, provider, name)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["task_name"] == name


@pytest.mark.parametrize("kind,days,interval,expected_kind,expected_value", [
    ("daily", 1, None, "daily", 1),
    ("daily", 2, None, "daily", 2),
    ("daily", 1, "PT1H", None, None),
    ("time", 1, "PT1H", "hourly", 1),
    ("time", 1, "PT60M", "hourly", 1),
    ("time", 1, "PT5M", None, None),
    ("time", 1, "PT2H", None, None),
    ("time", 1, "invalid", None, None),
    ("event", 1, "PT1H", None, None),
])
def test_query_reports_actual_trigger_kind_and_cadence(
    tmp_path: Path, powershell: str, kind: str, days: int, interval: str | None,
    expected_kind: str | None, expected_value: int | None,
) -> None:
    tasks = self_update_tasks
    provider = powershell_task_provider(
        tasks, tmp_path, tier="watchdog", trigger_type=kind,
        days_interval=days, repetition_interval=interval,
    )
    result = run_query(powershell, provider, TIER_SPECS["watchdog"].task_name)
    assert result.returncode == 0, result.stderr
    evidence = json.loads(result.stdout)
    assert evidence["trigger_kind"] == expected_kind
    assert evidence["trigger_value"] == expected_value


@pytest.mark.parametrize("user_id", [r"EXAMPLE\User", "S-1-5-21-1-2-3-1001", None])
def test_query_retains_user_identity(
    tmp_path: Path, powershell: str, user_id: str | None,
) -> None:
    provider = powershell_task_provider(self_update_tasks, tmp_path, user_id=user_id)
    result = run_query(powershell, provider, TIER_SPECS["sweep"].task_name)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["user_id"] == (user_id or "")


@pytest.mark.parametrize(("kind", "duration", "seconds"), [
    ("daily", None, 0), ("time", "P3650D", 315360000),
    ("time", "PT87600H", 315360000), ("time", "PT5M", 300),
    ("time", None, None), ("time", "invalid", None), ("time", "PT0.5S", None),
])
def test_query_reports_repetition_duration(
    tmp_path: Path, powershell: str, kind: str, duration: str | None, seconds: int | None,
) -> None:
    provider = powershell_task_provider(
        self_update_tasks, tmp_path, trigger_type=kind,
        repetition_interval="PT1H" if kind == "time" else None,
        repetition_duration=duration,
    )
    result = run_query(powershell, provider, TIER_SPECS["sweep"].task_name)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["repetition_seconds"] == seconds


@pytest.mark.parametrize("start_boundary", ["2026-01-02T03:00:00", "2030-07-08T12:00:00", None])
def test_query_retains_start_boundary(
    tmp_path: Path, powershell: str, start_boundary: str | None,
) -> None:
    provider = powershell_task_provider(self_update_tasks, tmp_path, start_boundary=start_boundary)
    result = run_query(powershell, provider, TIER_SPECS["sweep"].task_name)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["start_boundary"] == (start_boundary or "")


@pytest.mark.parametrize(
    ("limit", "seconds"), [("PT0S", 0), ("PT1M", 60), ("PT0.5S", None), ("invalid", None), (None, None)],
)
def test_query_retains_execution_settings(
    tmp_path: Path, powershell: str, limit: str | None, seconds: int | None,
) -> None:
    provider = powershell_task_provider(
        fleet_update_tasks, tmp_path, execution_time_limit=limit,
        disallow_start_if_on_batteries=True, stop_if_going_on_batteries=None,
        start_when_available=False,
    )
    result = run_query(powershell, provider, FLEET_TIERS["sweep"].task_name)
    assert result.returncode == 0, result.stderr
    evidence = json.loads(result.stdout)
    assert evidence["execution_limit_seconds"] == seconds
    assert evidence["disallow_start_if_on_batteries"] is True
    assert evidence["stop_if_going_on_batteries"] is None
    assert evidence["start_when_available"] is False


@pytest.mark.parametrize("end_boundary", [None, "", "2020-01-02T03:00:00"])
def test_query_retains_trigger_expiry(
    tmp_path: Path, powershell: str, end_boundary: str | None,
) -> None:
    provider = powershell_task_provider(self_update_tasks, tmp_path, end_boundary=end_boundary)
    result = run_query(powershell, provider, TIER_SPECS["sweep"].task_name)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["end_boundary"] == (end_boundary or "")


@pytest.mark.parametrize(
    ("case", "delay", "seconds"),
    [
        ("valid", None, 0), ("valid", "PT0S", 0), ("valid", "PT1M", 60),
        ("valid", "invalid", None), ("valid", "PT0.5S", None), ("missing_delay", None, None),
    ],
)
def test_query_reports_actual_random_delay(
    tmp_path: Path, powershell: str, case: str, delay: str | None, seconds: int | None,
) -> None:
    provider = powershell_task_provider(
        self_update_tasks, tmp_path, random_delay=delay, case=case, strict_mode=False,
    )
    result = run_query(powershell, provider, TIER_SPECS["sweep"].task_name)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["random_delay_seconds"] == seconds


@pytest.mark.parametrize("case", [
    "valid", "missing_end", "missing_delay", "missing_repetition", "missing_interval",
    "missing_duration", "null_repetition",
])
def test_query_does_not_infer_missing_definition_properties(
    powershell: str, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    home = Path("C:/Users/Example User")
    monkeypatch.setattr(self_update_tasks, "sys", SimpleNamespace(platform="win32"))
    provider = powershell_task_provider(
        self_update_tasks, home, case=case, strict_mode=False, start_boundary="2026-01-02T03:00:00",
    )
    name = TIER_SPECS["sweep"].task_name
    result = run_query(powershell, provider, name)
    assert result.returncode == 0, result.stderr
    evidence = json.loads(result.stdout)
    if case == "missing_end":
        assert evidence["end_boundary"] is None
    elif case == "missing_delay":
        assert evidence["random_delay_seconds"] is None
    elif case.startswith("missing_"):
        assert evidence["repetition_seconds"] is None
    snapshot = retirement.windows_task_snapshot(SimpleNamespace, name, evidence)
    assert retirement.windows_definition_owned(
        "self", self_update_tasks, snapshot, "sweep", home=home, expected_user=r"EXAMPLE\User",
    ) is (case in {"valid", "null_repetition"})


@pytest.mark.parametrize("name", [
    "Example's task", "Example\u2018s task", "Example\u2019s task",
    "Example\u201as task", "Example\u201bs task", "Example\u2018's\u2019 task",
])
def test_query_quotes_the_named_identity_without_enumeration(
    tmp_path: Path, powershell: str, name: str,
) -> None:
    result = run_query(
        powershell, powershell_task_provider(fleet_update_tasks, tmp_path), name,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == f"queried={name}\n"
    evidence = json.loads(result.stdout)
    assert evidence["present"] is True
    assert evidence["task_name"] == name


@pytest.mark.parametrize("compiler", [windows_task_lookup_script, windows_task_query_script])
@pytest.mark.parametrize("name", [
    "", "Example*", "Example?", "Example[0]", "Example]", "Example`Other",
])
def test_query_refuses_empty_or_wildcard_identities(
    name: str, compiler: Callable[..., str],
) -> None:
    with pytest.raises(ValueError, match="nonempty literal without wildcard syntax"):
        compiler(name, ambiguity_error="multiple same-name tasks")


def test_query_preserves_typographic_quotes_in_ambiguity_errors(
    tmp_path: Path, powershell: str,
) -> None:
    message = "multiple same-name tasks aren\u2019t supported"
    result = run_query(
        powershell, powershell_task_provider(fleet_update_tasks, tmp_path, case="ambiguous"),
        "Example task", ambiguity_error=message,
    )
    assert result.returncode != 0
    assert message in result.stderr
