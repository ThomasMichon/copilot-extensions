"""Activity admission uses synthetic command results, never a live scheduler."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from agent_machines.scheduler_retirement import RetirementRefused, query_unit_activity


@dataclass
class Outcome:
    argv: list[str]
    returncode: int
    stdout: str
    stderr: str = ""

    @property
    def output(self) -> str:
        return self.stdout + self.stderr


def properties(*, timer: bool = False, **overrides: str) -> dict[str, str]:
    result = {
        "LoadState": "loaded",
        "ActiveState": "active" if timer else "inactive",
        "SubState": "waiting" if timer else "dead",
        "Job": "0",
        "FragmentPath": "/fixture/update.timer" if timer else "/fixture/update.service",
        "DropInPaths": "",
        "NeedDaemonReload": "no",
    }
    if not timer:
        result.update(MainPID="0", ControlPID="0", ControlGroup="")
    return result | overrides


class Runner:
    def __init__(self, values: dict[str, str], *, returncode: int = 0) -> None:
        self.text = "\n".join(f"{key}={value}" for key, value in values.items()) + "\n"
        self.returncode = returncode
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], *, timeout: int = 300) -> Outcome:
        assert timeout == 30
        self.calls.append(argv)
        return Outcome(argv, self.returncode, self.text)


@pytest.mark.parametrize("timer", [False, True])
def test_query_is_bounded_read_only_and_preserves_definition_evidence(timer: bool) -> None:
    values = properties(timer=timer, DropInPaths="/fixture/drop in.conf", NeedDaemonReload="yes")
    runner = Runner(values)
    unit = "update.timer" if timer else "update.service"
    activity = query_unit_activity(unit, runner=runner)
    assert runner.calls == [[
        "systemctl", "--user", "show", unit,
        *[f"--property={key}" for key in values],
    ]]
    assert activity.fragment_path == values["FragmentPath"]
    assert activity.drop_ins == values["DropInPaths"]
    assert activity.need_daemon_reload
    assert activity.in_flight is timer


@pytest.mark.parametrize(
    ("changes", "in_flight"),
    [
        ({}, False),
        ({"ActiveState": "failed", "SubState": "failed"}, False),
        ({"Job": "12"}, True),
        ({"MainPID": "34"}, True),
        ({"ActiveState": "active", "SubState": "running"}, True),
        ({"ActiveState": "activating", "SubState": "start"}, True),
        ({"ActiveState": "reloading", "SubState": "reload"}, True),
        ({"ActiveState": "deactivating", "SubState": "stop"}, True),
    ],
)
def test_activity_never_mistakes_a_job_process_or_lifecycle_for_inactive(
    changes: dict[str, str], in_flight: bool,
) -> None:
    activity = query_unit_activity("update.service", runner=Runner(properties() | changes))
    assert activity.in_flight is in_flight


@pytest.mark.parametrize("timer", [False, True])
@pytest.mark.parametrize("returncode", [0, 1])
@pytest.mark.parametrize("reload", ["yes", "no"])
def test_complete_not_found_evidence_retains_reload_hint(
    timer: bool, returncode: int, reload: str,
) -> None:
    runner = Runner(properties(
        timer=timer, LoadState="not-found", ActiveState="inactive",
        SubState="dead", FragmentPath="", NeedDaemonReload=reload,
    ), returncode=returncode)
    activity = query_unit_activity("update.timer" if timer else "update.service", runner=runner)
    assert activity.load_state == "not-found"
    assert not activity.in_flight
    assert activity.need_daemon_reload is (reload == "yes")


@pytest.mark.parametrize(
    "changes",
    [
        {"ActiveState": "active", "SubState": "running"},
        {"SubState": "waiting"},
        {"Job": "1"},
        {"MainPID": "1"},
        {"ControlPID": "1"},
        {"ControlGroup": "/user.slice/update.service"},
        {"FragmentPath": "/fixture/update.service"},
        {"DropInPaths": "/fixture/override.conf"},
    ],
)
def test_not_found_with_contradictory_evidence_refuses(changes: dict[str, str]) -> None:
    runner = Runner(properties(LoadState="not-found", FragmentPath="") | changes)
    with pytest.raises(RetirementRefused):
        query_unit_activity("update.service", runner=runner)


@pytest.mark.parametrize(
    "changes",
    [
        {"LoadState": "error"},
        {"NeedDaemonReload": ""},
        {"NeedDaemonReload": "unknown"},
        {"ActiveState": "unknown"},
        {"ActiveState": "inactive", "SubState": "waiting"},
        {"ActiveState": "failed", "SubState": "dead"},
        {"Job": "-1"},
        {"Job": "0 extra"},
        {"Job": "\u00b2"},
        {"Job": "9" * 5000},
        {"MainPID": "4294967296"},
        {"MainPID": "\u0661"},
        {"MainPID": ""},
        {"ControlPID": ""},
        {"ControlPID": "4294967296"},
    ],
)
def test_unknown_states_and_unverifiable_numbers_refuse(changes: dict[str, str]) -> None:
    with pytest.raises(RetirementRefused):
        query_unit_activity("update.service", runner=Runner(properties() | changes))


@pytest.mark.parametrize(
    "suffix",
    ["Job=0\n", "Foreign=value\n", "not a property\n", "\n"],
)
def test_duplicate_unexpected_and_malformed_properties_refuse(suffix: str) -> None:
    runner = Runner(properties())
    runner.text += suffix
    with pytest.raises(RetirementRefused, match="invalid"):
        query_unit_activity("update.service", runner=runner)


@pytest.mark.parametrize(
    "missing", ["MainPID", "ControlPID", "ControlGroup", "LoadState", "Job", "NeedDaemonReload"],
)
def test_missing_required_property_refuses(missing: str) -> None:
    values = properties()
    del values[missing]
    with pytest.raises(RetirementRefused, match="incomplete"):
        query_unit_activity("update.service", runner=Runner(values))


def test_failed_loaded_query_does_not_prove_inactivity() -> None:
    with pytest.raises(RetirementRefused):
        query_unit_activity("update.service", runner=Runner(properties(), returncode=1))


def test_fragment_whitespace_is_not_normalized_into_a_different_file() -> None:
    path = "/fixture/update.service "
    activity = query_unit_activity(
        "update.service", runner=Runner(properties(FragmentPath=path)),
    )
    assert activity.fragment_path == path


def test_unsupported_unit_type_is_not_queried_without_process_evidence() -> None:
    runner = Runner(properties(timer=True))
    with pytest.raises(RetirementRefused, match="unsupported"):
        query_unit_activity("update.socket", runner=runner)
    assert runner.calls == []


@pytest.mark.parametrize("timer", [False, True])
@pytest.mark.parametrize("missing", [False, True])
def test_native_empty_job_is_valid_idle_evidence(timer: bool, missing: bool) -> None:
    values = properties(timer=timer, Job="")
    if missing:
        values.update(LoadState="not-found", ActiveState="inactive", SubState="dead", FragmentPath="")
    activity = query_unit_activity(
        "update.timer" if timer else "update.service", runner=Runner(values),
    )
    assert activity.job == 0
    assert activity.in_flight is (timer and not missing)


@pytest.mark.parametrize(
    "changes",
    [
        {"ControlPID": "42", "ControlGroup": ""},
        {"ControlPID": "0", "ControlGroup": "/user.slice/update.service"},
        {
            "ControlPID": "0", "ControlGroup": "/user.slice/update.service",
            "ActiveState": "failed", "SubState": "failed",
        },
    ],
)
def test_surviving_process_evidence_cannot_be_classified_as_inactive(
    changes: dict[str, str],
) -> None:
    activity = query_unit_activity("update.service", runner=Runner(properties() | changes))
    assert activity.main_pid == 0
    assert activity.in_flight
