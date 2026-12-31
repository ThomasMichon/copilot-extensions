"""Exercise the selected-unit reader without contacting a native manager."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from zdd.native_passive_unit import NativePreparationError, read_native_unit

UNIT = "agent-dispatch.service"
PYTHON = "/fixture/install/versions/1.2.3/bin/python"
COMMAND = f"path={PYTHON} ; argv[]={PYTHON} -I -B -m agent_dispatch serve ; ignore_errors=no"
FIELDS = {
    "Id": UNIT, "Type": "simple", "Restart": "on-failure", "RestartForceExitStatus": "",
    "LoadState": "loaded", "UnitFileState": "enabled", "NeedDaemonReload": "no",
    "ActiveState": "inactive", "SubState": "dead", "MainPID": "0", "ControlGroup": "",
    "InvocationID": "", "FragmentPath": "/fixture/units/agent-dispatch.service",
    "WorkingDirectory": "/fixture/install", "Job": "", "NRestarts": "2",
    "Result": "success", "ExecMainPID": "0", "ExecMainCode": "0", "ExecMainStatus": "0",
    "ExecStart": f"{{ {COMMAND} ; pid=0 }}",
}


def _reply(data: dict[str, str]) -> subprocess.CompletedProcess[bytes]:
    result = "".join(f"{key}={value}\n" for key, value in data.items())
    return subprocess.CompletedProcess([], 0, result.encode(), b"")


def test_read_native_unit_distinguishes_inactive_running_and_exact_clean_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    running = _reply({
        **FIELDS, "ActiveState": "active", "SubState": "running", "MainPID": "42",
        "ControlGroup": "/fixture.slice/agent-dispatch.service", "InvocationID": "1" * 32,
        "ExecStart": f"{{ {COMMAND} ; pid=42 }}",
    })
    exited = _reply({**FIELDS, "ExecMainPID": "42", "ExecMainCode": "1"})
    process = Mock(side_effect=[_reply(FIELDS), running, exited])
    monkeypatch.setattr(subprocess, "run", process)
    idle, active, terminal = (read_native_unit(UNIT, 10) for _ in range(3))
    assert idle.main_pid == 0 and idle.job == 0 and not idle.clean_exit_of(active)
    assert active.main_pid == 42 and active.invocation == "1" * 32
    assert active.entrypoint == idle.entrypoint == (PYTHON, "-I", "-B", "-m", "agent_dispatch", "serve")
    assert active.working_directory == Path("/fixture/install") and terminal.clean_exit_of(active)
    assert all(call.args[0][:4] == ["systemctl", "--user", "show", "--all"] for call in process.call_args_list)
    assert all(call.kwargs["timeout"] == 3 for call in process.call_args_list)


@pytest.mark.parametrize("start", [
    "", f"{{ {COMMAND} ; pid=0 }} {{ {COMMAND} ; pid=0 }}",
    f"{{ {COMMAND.replace('ignore_errors=no', 'ignore_errors=yes')} ; pid=0 }}",
    f"{{ {COMMAND.replace('argv[]=', 'argv[]=/some-wrapper ')} ; pid=0 }}",
])
def test_ambiguous_loaded_start_is_not_pinnable(monkeypatch: pytest.MonkeyPatch, start: str) -> None:
    monkeypatch.setattr(subprocess, "run", Mock(return_value=_reply({**FIELDS, "ExecStart": start})))
    assert read_native_unit(UNIT, 1).entrypoint is None


@pytest.mark.parametrize("changes", [
    {"Job": "unknown"}, {"NRestarts": "-1"}, {"ExecMainCode": None},
    {"Restart": "always"}, {"RestartForceExitStatus": "78"},
    {"NeedDaemonReload": "yes"}, {"UnitFileState": "disabled"},
])
def test_read_native_unit_refuses_incomplete_or_incompatible_manager_state(
    monkeypatch: pytest.MonkeyPatch, changes: dict[str, str | None],
) -> None:
    fields = {key: value for key, value in {**FIELDS, **changes}.items() if value is not None}
    monkeypatch.setattr(subprocess, "run", Mock(return_value=_reply(fields)))
    with pytest.raises(NativePreparationError) as refusal:
        read_native_unit(UNIT, 1)
    assert refusal.value.report()["reason"] == "native-manager-evidence-unavailable"


def test_read_native_unit_timeout_is_a_typed_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=subprocess.TimeoutExpired("fixture", 1)))
    with pytest.raises(NativePreparationError) as refusal:
        read_native_unit(UNIT, 1)
    assert refusal.value.report()["reason"] == "native-manager-evidence-unavailable"
