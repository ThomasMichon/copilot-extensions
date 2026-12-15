"""Execute the root-task COM query against inert managed method boundaries."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest
from agent_procutil import no_window_kwargs

from agent_machines.windows_scheduler_query import (
    _ps_literal,
    windows_root_task_presence_script,
)


_PROVIDER = r"""
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition @'
using System;
using System.IO;
using System.Runtime.InteropServices;
public class TaskPresenceFixture {
    public string Stage;
    public string Failure;
    public string ReturnedPath;
    public string TaskPath;
    public string Path {
        get {
            Fail("path");
            return ReturnedPath;
        }
    }
    void Fail(string stage) {
        Console.Error.WriteLine(stage);
        if (Stage != stage) return;
        if (Failure == "marshaled_not_found")
            throw new FileNotFoundException("controlled COM-marshaled absence");
        if (Failure == "managed_file")
            throw new FileNotFoundException("controlled managed file failure", "missing.dll");
        if (Failure == "managed_io")
            throw new IOException("controlled managed IO failure");
        throw new COMException("controlled COM failure", Int32.Parse(Failure));
    }
    public void Connect() { Fail("connect"); }
    public TaskPresenceFixture GetFolder(string path) {
        Fail("folder");
        if (path != "\\") throw new Exception("wrong folder");
        return new TaskPresenceFixture {
            Stage = Stage, Failure = Failure, TaskPath = ReturnedPath,
            ReturnedPath = Failure == "foreign_root" ? "\\Foreign\\" : "\\"
        };
    }
    public TaskPresenceFixture GetTask(string name) {
        Fail("task");
        Console.Error.WriteLine("queried=" + name);
        if (Failure == "null") return null;
        return new TaskPresenceFixture {
            Stage = Stage, Failure = Failure,
            ReturnedPath = TaskPath == "\\" ? "\\" + name : TaskPath
        };
    }
}
'@
function New-Object {
  [CmdletBinding()]
  param([string]$ComObject)
  if ($ComObject -cne 'Schedule.Service') { throw 'unexpected COM class' }
  [Console]::Error.WriteLine('activate')
  if ($stage -eq 'activate') {
    throw [System.Runtime.InteropServices.COMException]::new(
      'controlled activation failure', [int]$failure)
  }
  $service = [TaskPresenceFixture]::new()
  $service.Stage = $stage
  $service.Failure = $failure
  $service.ReturnedPath = $returnedPath
  return $service
}
"""


@pytest.fixture(scope="module")
def powershell() -> str:
    host = shutil.which("pwsh")
    if host is None:
        pytest.skip("PowerShell is required for isolated task-presence contracts")
    return host


def run_presence(
    powershell: str, *, name: str = "Example task", stage: str = "",
    failure: str = "", returned_path: str = "\\",
) -> subprocess.CompletedProcess[str]:
    script = (
        _PROVIDER
        + f"\n$stage = {_ps_literal(stage)}"
        + f"\n$failure = {_ps_literal(failure)}"
        + f"\n$returnedPath = {_ps_literal(returned_path)}\n"
        + windows_root_task_presence_script(name)
    )
    return subprocess.run(
        [powershell, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, encoding="utf-8", timeout=10, **no_window_kwargs(),
    )


@pytest.mark.parametrize("failure", ["-2147024894", "marshaled_not_found"])
def test_only_exact_task_file_not_found_reports_absence(
    powershell: str, failure: str,
) -> None:
    result = run_presence(powershell, stage="task", failure=failure)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "present": False, "task_name": "Example task", "task_path": "\\",
    }
    calls = result.stderr.splitlines()
    assert calls.count("connect") == calls.count("folder") == calls.count("task") == 1


@pytest.mark.parametrize(("stage", "failure"), [
    ("activate", "-2147024894"), ("connect", "-2147024894"),
    ("folder", "-2147024894"), ("path", "-2147024894"),
    ("connect", "marshaled_not_found"), ("folder", "marshaled_not_found"),
    ("path", "marshaled_not_found"),
    ("task", "-2147024891"), ("task", "-2147024893"),
    ("task", "-2147024773"), ("task", "-2147467259"),
    ("task", "managed_file"), ("task", "managed_io"),
])
def test_other_failures_never_report_absence(
    powershell: str, stage: str, failure: str,
) -> None:
    result = run_presence(powershell, stage=stage, failure=failure)
    assert result.returncode != 0
    assert not result.stdout.strip()
    expected = "did not return the root folder" if stage == "path" else "controlled"
    assert expected in result.stderr


@pytest.mark.parametrize(("name", "returned_path"), [
    ("Example task", "\\example TASK"), ("Example's task", "\\"),
    ("Example\u2019s task", "\\"),
])
def test_presence_preserves_literal_root_identity(
    powershell: str, name: str, returned_path: str,
) -> None:
    result = run_presence(powershell, name=name, returned_path=returned_path)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "present": True, "task_name": name, "task_path": "\\",
    }
    assert result.stderr.splitlines().count(f"queried={name}") == 1


@pytest.mark.parametrize(("failure", "returned_path"), [
    ("null", "\\"), ("", "\\Foreign\\Example task"), ("", "\\Other task"), ("", ""),
])
def test_unusable_or_foreign_task_result_refuses(
    powershell: str, failure: str, returned_path: str,
) -> None:
    result = run_presence(powershell, failure=failure, returned_path=returned_path)
    assert result.returncode != 0
    assert not result.stdout.strip()
    assert "different or unknown task path" in result.stderr


def test_foreign_root_folder_refuses_before_task_lookup(powershell: str) -> None:
    result = run_presence(powershell, failure="foreign_root")
    assert result.returncode != 0
    assert not result.stdout.strip()
    assert "did not return the root folder" in result.stderr
    assert "task" not in result.stderr.splitlines()


@pytest.mark.parametrize("name", [
    "", ".", "..", "\\Example", "Folder\\Example", "Folder/Example", "Example*",
    "Example?", "Example[0]", "Example]", "Example`Other", "Example\nOther",
    " Example", "Example ", "Example.", 'Example"Other', "Example:Other",
])
def test_presence_refuses_nonliteral_or_nonleaf_identity(name: str) -> None:
    with pytest.raises(ValueError, match="nonempty literal root-task leaf"):
        windows_root_task_presence_script(name)
