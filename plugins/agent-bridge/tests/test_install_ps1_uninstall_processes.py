"""Windows uninstall guard: which live processes count as this user's Bridge daemon."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest

from test_install_ps1_forwarded_route import _extract_function

_PWSH = shutil.which("pwsh")

pytestmark = [
    pytest.mark.skipif(os.name != "nt", reason="Windows process-identity guard"),
    pytest.mark.skipif(_PWSH is None, reason="pwsh is not available"),
]

_ACTIVE_PORT = 62254
_UV_PYTHON = r"C:\uv\python\cpython-3.11.18-windows-x86_64-none\python.exe"
_LAUNCH = "0123456789abcdef0123456789abcdef"
_DAEMON = f'"{_UV_PYTHON}" -X utf8 -m agent_bridge start --port {_ACTIVE_PORT} --passive --serving-launch-id {_LAUNCH}'

_HARNESS = r"""
Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'
$InstallDir = '__INSTALL_DIR__'
$PidFile = '__PID_FILE__'
$RelayPort = 9857
$Fixture = Get-Content -LiteralPath '__FIXTURE__' -Raw | ConvertFrom-Json
$mySid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
function Invoke-FiniteRuntimeUninstall { param($InstallRoot, [switch]$Check) }
function Test-ActiveIsForward { $false }
function Get-ActiveEndpoint { [pscustomobject]@{ Port = __PORT__ } }
function Get-CimInstance {
    [CmdletBinding()] param([Parameter(Position = 0)]$ClassName)
    foreach ($row in @($Fixture.rows)) {
        $row | Add-Member -NotePropertyName CreationDate -NotePropertyValue ([datetime]::FromFileTimeUtc([int64]$row.Born)) -PassThru
    }
}
function Invoke-CimMethod {
    [CmdletBinding()] param($InputObject, $MethodName)
    [pscustomobject]@{ ReturnValue = 0; Sid = $(if ($InputObject.Sid -eq 'SELF') { $mySid } else { $InputObject.Sid }) }
}
function Get-NetTCPConnection {
    [CmdletBinding()] param($LocalPort)
    @($Fixture.listeners | Where-Object { $_.LocalPort -eq $LocalPort })
}
__FUNCTION__
try {
    $owned = @(Get-BridgeUninstallProcesses)
    'OWNED:' + (($owned | ForEach-Object { $_.ProcessId }) -join ',')
} catch {
    'THROW:' + $_.Exception.Message
}
"""


def _born(pid: int) -> int:
    """A Windows FILETIME creation stamp, as zdd.diagnostics.process_start_time records it."""
    return 133_800_000_000_000_000 + pid


def _row(pid: int, parent: int, name: str, image: str, command: str, sid: str = "SELF") -> dict[str, object]:
    return {"ProcessId": pid, "ParentProcessId": parent, "Name": name,
            "ExecutablePath": image, "CommandLine": command, "Sid": sid, "Born": _born(pid)}


def _proof(pid: int, start: int | None = None) -> dict[str, object]:
    return {"pid": pid, "process_start_time": str(_born(pid) if start is None else start)}


def _listener(pid: int) -> dict[str, object]:
    return {"LocalPort": _ACTIVE_PORT, "State": "Listen", "OwningProcess": pid}


def _classify(tmp_path: Path, rows: list[dict[str, object]], *, receipt: int | None = None,
              listeners: list[dict[str, object]] | None = None, active: Mapping[str, object] | None = None,
              launch: Mapping[str, object] | None = None) -> str:
    install_dir = tmp_path / "agent-bridge"
    install_dir.mkdir()
    pid_file = install_dir / "agent-bridge.pid"
    if receipt is not None:
        pid_file.write_text(str(receipt), encoding="utf-8")
    if listeners or active is not None:
        (install_dir / "active.json").write_text(json.dumps(active or {}), encoding="utf-8")
    if launch is not None:
        (install_dir / f"serving-launch-{_LAUNCH}.json").write_text(json.dumps(launch), encoding="utf-8")
    fixture = tmp_path / "fixture.json"
    fixture.write_text(json.dumps({"rows": rows, "listeners": listeners or []}), encoding="utf-8")
    harness = tmp_path / "harness.ps1"
    harness.write_text(
        _HARNESS.replace("__INSTALL_DIR__", str(install_dir)).replace("__PID_FILE__", str(pid_file))
        .replace("__FIXTURE__", str(fixture)).replace("__PORT__", str(_ACTIVE_PORT))
        .replace("__FUNCTION__", _extract_function("Get-BridgeUninstallProcesses")),
        encoding="utf-8",
    )
    assert _PWSH is not None
    result = subprocess.run(
        [_PWSH, "-NoProfile", "-NonInteractive", "-File", str(harness)],
        capture_output=True, text=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    lines = [line for line in result.stdout.splitlines() if line.startswith(("OWNED:", "THROW:"))]
    assert len(lines) == 1, result.stdout + result.stderr
    return lines[0]


# (active.json, serving-launch receipt) that names the daemon as this root's.
_ROOT_PROOFS: dict[str, tuple[Mapping[str, object] | None, Mapping[str, object] | None]] = {
    "active": ({"active": _proof(4100)}, None),
    "previous": ({"active": _proof(4999), "previous": _proof(4100)}, None),
    "serving-launch": (None, {"launch_id": _LAUNCH, **_proof(4100)}),
}


@pytest.mark.parametrize("proof", sorted(_ROOT_PROOFS))
@pytest.mark.parametrize("source", ["pid-receipt", "endpoint-listener"])
def test_uv_store_daemon_named_by_a_root_receipt_is_admitted(tmp_path: Path, source: str, proof: str) -> None:
    rows = [_row(4100, 1, "python.exe", _UV_PYTHON, _DAEMON)]
    active, launch = _ROOT_PROOFS[proof]
    outcome = _classify(
        tmp_path, rows,
        receipt=4100 if source == "pid-receipt" else None,
        listeners=[_listener(4100)] if source == "endpoint-listener" else None,
        active=active, launch=launch,
    )
    assert outcome == "OWNED:4100"


@pytest.mark.parametrize("options", [
    r'--source-worktree "C:\repos\source tree" --serving-launch-id ' + _LAUNCH,
    r'--source-worktree="C:\repos\source tree" --serving-launch-id ' + _LAUNCH,
    f"--port={_ACTIVE_PORT} --serving-launch-id={_LAUNCH}",
    f'--passive --serving-launch-id "{_LAUNCH}"',
], ids=["quoted-value", "quoted-equals-value", "equals-values", "quoted-launch-id"])
def test_quoted_and_equals_daemon_options_are_admitted(tmp_path: Path, options: str) -> None:
    rows = [_row(4100, 1, "python.exe", _UV_PYTHON, f'"{_UV_PYTHON}" -m agent_bridge start {options}')]
    launch = {"launch_id": _LAUNCH, **_proof(4100)}
    assert _classify(tmp_path, rows, receipt=4100, launch=launch) == "OWNED:4100"


@pytest.mark.parametrize("source", ["pid-receipt", "endpoint-listener"])
@pytest.mark.parametrize("active, launch", [
    ({}, None),
    ({"active": _proof(4999)}, None),
    ({"active": _proof(4100, start=_born(4100) + 11)}, None),
    (None, {"launch_id": _LAUNCH, **_proof(4100, start=_born(4100) + 11)}),
], ids=["no-receipt", "other-root-daemon", "recycled-pid", "stale-launch-receipt"])
def test_same_user_daemon_of_another_install_root_blocks_uninstall(
    tmp_path: Path, source: str, active: Mapping[str, object] | None, launch: Mapping[str, object] | None,
) -> None:
    rows = [_row(4100, 1, "python.exe", _UV_PYTHON, _DAEMON)]
    outcome = _classify(
        tmp_path, rows,
        receipt=4100 if source == "pid-receipt" else None,
        listeners=[_listener(4100)] if source == "endpoint-listener" else None,
        active=active, launch=launch,
    )
    assert outcome == "THROW:Bridge process does not belong to this install root (pid=4100)"


_DRAINING = {"active": _proof(4100), "previous": _proof(4300)}


def test_draining_previous_generation_is_discovered_from_active_json(tmp_path: Path) -> None:
    rows = [_row(4100, 1, "python.exe", _UV_PYTHON, _DAEMON),
            _row(4300, 1, "python.exe", _UV_PYTHON, _DAEMON)]
    assert _classify(tmp_path, rows, receipt=4100, active=_DRAINING) == "OWNED:4100,4300"


@pytest.mark.parametrize("name", ["ssh.exe", "copilot.exe"])
def test_draining_previous_generation_child_blocks_uninstall(tmp_path: Path, name: str) -> None:
    rows = [_row(4100, 1, "python.exe", _UV_PYTHON, _DAEMON),
            _row(4300, 1, "python.exe", _UV_PYTHON, _DAEMON),
            _row(4400, 4300, name, rf"C:\tools\{name}", name)]
    outcome = _classify(tmp_path, rows, receipt=4100, active=_DRAINING)
    assert outcome.startswith("THROW:Bridge still owns a live child/transport (pid=4400)")


_INCUMBENT = f'"{_UV_PYTHON}" -X utf8 -m agent_bridge start --port {_ACTIVE_PORT}'


def _incumbent_and_successor(tmp_path: Path, extra: list[dict[str, object]]) -> str:
    """Only serving-launch-<id>.json names successor 4300; the PID receipt and listener name incumbent 4100."""
    rows = [_row(4100, 1, "python.exe", _UV_PYTHON, _INCUMBENT),
            _row(4300, 1, "python.exe", _UV_PYTHON, _DAEMON), *extra]
    return _classify(tmp_path, rows, receipt=4100, listeners=[_listener(4100)],
                     active={"active": _proof(4100)}, launch={"launch_id": _LAUNCH, **_proof(4300)})


def test_passive_successor_named_only_by_its_serving_launch_receipt_is_discovered(tmp_path: Path) -> None:
    assert _incumbent_and_successor(tmp_path, []) == "OWNED:4100,4300"


def test_passive_successor_child_blocks_uninstall_before_the_incumbent_stops(tmp_path: Path) -> None:
    outcome = _incumbent_and_successor(tmp_path, [_row(4400, 4300, "ssh.exe", r"C:\tools\ssh.exe", "ssh.exe")])
    assert outcome.startswith("THROW:Bridge still owns a live child/transport (pid=4400)")


def test_recycled_previous_pid_is_ignored(tmp_path: Path) -> None:
    rows = [_row(4100, 1, "python.exe", _UV_PYTHON, _DAEMON),
            _row(4300, 1, "notepad.exe", r"C:\Windows\notepad.exe", "notepad.exe")]
    active = {"active": _proof(4100), "previous": _proof(4300, start=_born(4300) - 5000)}
    assert _classify(tmp_path, rows, receipt=4100, active=active) == "OWNED:4100"


def test_daemon_own_console_host_child_is_exempt(tmp_path: Path) -> None:
    rows = [_row(4100, 1, "python.exe", _UV_PYTHON, _DAEMON),
            _row(4200, 4100, "conhost.exe", r"C:\Windows\System32\conhost.exe", r"\??\C:\Windows\system32\conhost.exe 0x4")]
    assert _classify(tmp_path, rows, receipt=4100, active={"active": _proof(4100)}) == "OWNED:4100"


@pytest.mark.parametrize("name, sid", [("ssh.exe", "SELF"), ("copilot.exe", "SELF"), ("conhost.exe", "S-1-5-21-222")])
def test_any_other_child_of_the_daemon_still_blocks_uninstall(tmp_path: Path, name: str, sid: str) -> None:
    rows = [_row(4100, 1, "python.exe", _UV_PYTHON, _DAEMON),
            _row(4200, 4100, name, rf"C:\tools\{name}", name, sid)]
    outcome = _classify(tmp_path, rows, receipt=4100, active={"active": _proof(4100)})
    assert outcome.startswith("THROW:Bridge still owns a live child/transport (pid=4200)")


@pytest.mark.parametrize("source", ["pid-receipt", "endpoint-listener"])
@pytest.mark.parametrize("command, sid, message", [
    (_DAEMON, "S-1-5-21-222", "user ownership cannot be validated"),
    ("notepad.exe", "SELF", "unclassified process (pid=5000)"),
    (f'python.exe -m agent_bridge status --port {_ACTIVE_PORT}', "SELF", "unclassified process (pid=5000)"),
    ("python.exe -m agent_bridge start extra-arg", "SELF", "unclassified process (pid=5000)"),
    (r'python.exe -m agent_bridge start --source-worktree "C:\repos\unclosed', "SELF", "unclassified process (pid=5000)"),
])
def test_foreign_or_non_daemon_process_on_the_bridge_identity_blocks_uninstall(
    tmp_path: Path, source: str, command: str, sid: str, message: str,
) -> None:
    rows = [_row(5000, 1, "python.exe", _UV_PYTHON, command, sid)]
    outcome = _classify(
        tmp_path, rows,
        receipt=5000 if source == "pid-receipt" else None,
        listeners=[_listener(5000)] if source == "endpoint-listener" else None,
    )
    assert outcome.startswith("THROW:") and message in outcome


def test_extended_length_image_path_under_the_install_root_is_matched(tmp_path: Path) -> None:
    image = "\\\\?\\" + str(tmp_path / "agent-bridge" / "venv" / "Scripts" / "python.exe")
    rows = [_row(4100, 1, "python.exe", image, "python.exe -m agent_bridge service start --direct")]
    assert _classify(tmp_path, rows) == "OWNED:4100"
