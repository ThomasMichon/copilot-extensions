"""Stock-PowerShell receiver controls; not cold installer qualification."""

from __future__ import annotations

import base64
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Protocol, cast
import zipfile

import pytest

from test_caller_owned_native import installed_console as installed_console
from test_caller_owned_native import PinnedProcess

pytestmark = [
    pytest.mark.real_installer_processes,
    pytest.mark.skipif(os.name != "nt", reason="stock Windows PowerShell native receiver"),
]


class NativePin(Protocol):
    def gone(self) -> bool: ...
    def kill(self) -> None: ...
    def close(self) -> None: ...


pin_process = cast(Callable[[dict[str, int]], NativePin], PinnedProcess)


def literal(value: object) -> str:
    return "'" + str(value).replace("'", "''") + "'"


@pytest.fixture
def receiver(tmp_path: Path, installed_console: tuple[Path, Path, Path]) -> Path:
    candidate = installed_console[2] / "Lib" / "site-packages" / "agent_procutil"
    directory = tmp_path / "receiver"
    directory.mkdir()
    for name in (
        "daemon_instance_bootstrap.ps1", "_daemon_instance_bootstrap_io.ps1",
        "_daemon_instance_bootstrap_guard.ps1", "private_paths.ps1", "daemon_instances.ps1",
        "daemon_instance_runtime.pyz", "native_bootstrap_launch.ps1", "_native_bootstrap_entry.ps1",
    ):
        source = candidate / name
        assert source.is_file(), f"candidate wheel is missing {name}"
        shutil.copyfile(source, directory / name)
    return directory / "daemon_instance_bootstrap.ps1"


def rewrite_contract(receiver: Path, line_ending: bytes | None) -> None:
    archive_path = receiver.with_name("daemon_instance_runtime.pyz")
    with zipfile.ZipFile(archive_path) as archive:
        members = {entry.filename: archive.read(entry) for entry in archive.infolist()}
    name = "agent_procutil/_daemon_instance_bootstrap_contract.py"
    if line_ending is None:
        members.pop(name)
    else:
        members[name] = members[name].replace(b"\r\n", b"\n").replace(b"\n", line_ending)
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, content in members.items():
            archive.writestr(name, content)


def run_receiver(
    receiver: Path, directory: Path, body: str, *, lifecycle: dict[str, str] | None = None,
    caller_owned: bool = False,
) -> subprocess.CompletedProcess[str]:
    host = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    context = "$env:COPILOT_EXTENSIONS_DAEMON_TEST_CONTEXT=$null; " if lifecycle is None else ""
    script = (
        "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; Set-StrictMode -Version 2; "
        f"$env:PATH={literal(directory)}; "
        "$env:COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON=$null; "
        f"{context}. {literal(receiver)}; " + body
    )
    if caller_owned:
        script += "; [Console]::Out.Flush(); [Threading.Thread]::Sleep(60000)"
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NO_WINDOW
    command = [str(host), "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]
    if caller_owned:
        from agent_procutil import _windows_caller_owned as native

        process, job = native.spawn(
            command, command_deadline=time.monotonic() + 25,
            cleanup_deadline=time.monotonic() + 30,
            env={**os.environ, **(lifecycle or {})},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        settled = False
        try:
            with ThreadPoolExecutor(max_workers=2) as readers:
                output = readers.submit(process.stdout.readline)
                errors = readers.submit(process.stderr.read)
                try:
                    line = output.result(timeout=25)
                    assert line and process.poll() is None, "launch caller exited before actual Job closure"
                finally:
                    process.retire_job(job, 3)
                    settled = True
                    process.wait(timeout=3)
                return subprocess.CompletedProcess(
                    command, 0, line.decode("utf-8-sig"), errors.result(timeout=3).decode("utf-8-sig"),
                )
        finally:
            if not settled:
                process.retire_job(job, 3)
                process.wait(timeout=3)
            for stream in (process.stdout, process.stderr):
                stream.close()
            process.close()
    return subprocess.run(
        command,
        capture_output=True, text=True, timeout=30, creationflags=flags,
        env={**os.environ, **(lifecycle or {})},
    )


@pytest.mark.parametrize("line_ending", [b"\n", b"\r\n"], ids=["lf", "crlf"])
def test_native_reservation_and_refused_creation_match_canonical_inventory_without_python(
    receiver: Path, tmp_path: Path, line_ending: bytes,
) -> None:
    rewrite_contract(receiver, line_ending)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    registry = tmp_path / "registry"
    before = time.perf_counter()
    result = run_receiver(receiver, tmp_path, (
        "$support=Get-CENativeBootstrapCapabilities; "
        f"$r=New-CENativeBootstrapReservation -Service fixture -RuntimeRoot {literal(runtime)} "
        f"-Source {literal(receiver)} -RegistryRoot {literal(registry)} -BudgetSeconds 20; "
        "$path=[IO.Path]::Combine($r.registry_root,$r.instance_id+'.instance'); "
        "$record=Read-CENativeBootstrapRecord $path $r.instance_id; "
        "$settled=Complete-CENativeBootstrapFailedLaunch $r -CreationRefused; "
        "@{support=$support;record=$record;settled=$settled;exists=[IO.File]::Exists($path);"
        "python=[bool](Get-Command python -ErrorAction SilentlyContinue)} | ConvertTo-Json -Depth 6 -Compress"
    ))
    after = time.perf_counter()
    assert result.returncode == 0, result.stdout + result.stderr
    details = json.loads(result.stdout)
    assert details["support"]["supported"] and details["settled"] and not details["exists"]
    assert not details["python"]
    record = details["record"]
    assert before <= float(record["bootstrap_started_monotonic"]) <= after
    from agent_procutil._daemon_instance_bootstrap_identity import ntfs_identity

    assert (record["runtime_device"], record["runtime_inode"]) == ntfs_identity(runtime)
    assert record["state"] == "reserved" and record["source"] == str(receiver)
    assert list(registry.glob("*.lock")) and not list(registry.glob("*.instance"))


def test_native_guard_retires_its_original_process_without_an_interpreter(
    receiver: Path, tmp_path: Path,
) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    retained = runtime / "retained.txt"
    retained.write_text("application state", encoding="utf-8")
    result = run_receiver(receiver, tmp_path, (
        f"$r=New-CENativeBootstrapReservation -Service fixture -RuntimeRoot {literal(runtime)} "
        f"-Source {literal(receiver)} -RegistryRoot {literal(tmp_path / 'registry')} -BudgetSeconds 3; "
        "$self=[Diagnostics.Process]::GetCurrentProcess(); "
        "Set-CENativeBootstrapProcess $r $self; "
        "$guard=Enter-CENativeBootstrapGuard $r; "
        "[Console]::Out.WriteLine('native-guard-admitted'); "
        "[Threading.Thread]::Sleep(15000); throw 'original hard bound was not enforced'"
    ))
    assert result.returncode != 0
    assert "native-guard-admitted" in result.stdout, result.stdout + result.stderr
    assert "original hard bound was not enforced" not in result.stderr
    from agent_procutil._daemon_instance_store import inspect

    records = inspect(tmp_path / "registry")
    assert len(records) == 1 and records[0]["state"] == "running"
    from agent_procutil.daemon_instances import DaemonInstanceReceipt, cleanup_instance

    receipt = DaemonInstanceReceipt(records[0]["instance_id"], tmp_path / "registry")
    outcome = cleanup_instance(receipt, terminate=False)
    assert outcome.status == "settled" and not receipt.record_path.exists()
    assert retained.read_text(encoding="utf-8") == "application state"


@pytest.mark.parametrize("contained", [False, True], ids=["durable", "contained"])
def test_native_launch_factory_enters_custody_without_python_and_settles_normal_exit(
    receiver: Path, tmp_path: Path, contained: bool,
) -> None:
    from agent_procutil.daemon_instances import DaemonLeasePolicy, daemon_test_lifecycle

    registry = tmp_path / "registry"
    output = tmp_path / "target.json"
    target = tmp_path / "target.ps1"
    target.write_text(
        "$g=[AppDomain]::CurrentDomain.GetData('copilot-native-bootstrap-v1'); "
        "@{pid=$PID;instance=$g.receipt.instance_id;python=[bool](Get-Command python "
        "-ErrorAction SilentlyContinue);marker=$env:CE_BOOTSTRAP_FIXTURE;"
        "cwd=[Environment]::CurrentDirectory;compiled=[bool]('CopilotExtensions.NativeDaemonAdmission' "
        f"-as [type])}} | ConvertTo-Json -Compress | Set-Content -LiteralPath {literal(output)}; "
        "exit 7",
        encoding="utf-8",
    )
    log = tmp_path / "private" / "launch.log"
    with daemon_test_lifecycle(
        owner="native-bootstrap-launch-factory", registry_root=registry,
        lease=DaemonLeasePolicy(ttl_seconds=10, max_lifetime_seconds=30),
    ) as lifecycle:
        result = run_receiver(receiver, tmp_path, (
            f". {literal(receiver.with_name('native_bootstrap_launch.ps1'))}; "
            f"$env:COPILOT_EXTENSIONS_TEST_CONTAINED={literal('1' if contained else '0')}; "
            "$env:CE_BOOTSTRAP_FIXTURE='explicit-child-environment'; "
            f"$p=Start-CENativeBootstrapProcess -Script {literal(target)} -Arguments @() "
            f"-WorkingDirectory {literal(tmp_path)} -LogPath {literal(log)} -BudgetSeconds 20; "
            "try { if (-not $p.WaitForExit(10000)) { throw 'native child did not finish' }; "
            "$rows=@(Get-ChildItem -LiteralPath "
            f"{literal(registry)} -Filter '*.instance'); "
            "$row=Read-CENativeBootstrapRecord $rows[0].FullName $rows[0].BaseName; "
            "@{pid=$p.Id;exit=$p.ExitCode;state=$row.state;instance=$row.instance_id} "
            "| ConvertTo-Json -Compress } finally { $p.Dispose() }"
        ), lifecycle=lifecycle)
        assert result.returncode == 0, result.stdout + result.stderr + (
            log.read_text(encoding="utf-8") if log.exists() else ""
        )
        details = json.loads(result.stdout)
        actual = json.loads(output.read_text(encoding="utf-8-sig"))
        assert details["pid"] == actual["pid"] and details["instance"] == actual["instance"]
        assert details["exit"] == 7 and details["state"] == "finished", (
            details, log.read_text(encoding="utf-8"),
        )
        assert actual["python"] is False and actual["compiled"] is False
        assert actual["marker"] == "explicit-child-environment"
        assert actual["cwd"] == str(tmp_path)
    assert not list(registry.glob("*.instance"))


@pytest.mark.parametrize("contained", [False, True], ids=["durable", "contained"])
def test_native_launch_factory_honors_real_caller_job_loss_and_console_settlement(
    receiver: Path, tmp_path: Path, contained: bool,
) -> None:
    from agent_procutil.daemon_instances import DaemonLeasePolicy, daemon_test_lifecycle

    registry = tmp_path / "registry"
    completed = tmp_path / "completed.txt"
    target = tmp_path / "target.ps1"
    target.write_text(
        f"[Threading.Thread]::Sleep(4000); [IO.File]::WriteAllText({literal(completed)},'done'); exit 0",
        encoding="utf-8",
    )
    log = tmp_path / "private" / "launch.log"
    with daemon_test_lifecycle(
        owner="native-bootstrap-caller-loss", registry_root=registry,
        lease=DaemonLeasePolicy(ttl_seconds=10, max_lifetime_seconds=30),
    ) as lifecycle:
        result = run_receiver(receiver, tmp_path, (
            f". {literal(receiver.with_name('native_bootstrap_launch.ps1'))}; "
            f"$env:COPILOT_EXTENSIONS_TEST_CONTAINED={literal('1' if contained else '0')}; "
            f"$p=Start-CENativeBootstrapProcess -Script {literal(target)} -Arguments @() "
            f"-WorkingDirectory {literal(tmp_path)} -LogPath {literal(log)} -BudgetSeconds 20; "
            "try { $identity=Get-CENativeBootstrapProcess $p; "
            "$row=Get-CimInstance -ClassName Win32_Process -Filter ('ProcessId='+$p.Id); "
            "$hostIdentity=$null; "
            f"if ({literal('1' if contained else '0')} -ceq '0') {{ "
            "$console=[Diagnostics.Process]::GetProcessById([int]$row.ParentProcessId); "
            "try { $hostIdentity=Get-CENativeBootstrapProcess $console } finally { $console.Dispose() } }; "
            "@{process=$identity;console=$hostIdentity} | ConvertTo-Json -Compress "
            "} finally { $p.Dispose() }"
        ), lifecycle=lifecycle, caller_owned=True)
        assert result.returncode == 0, result.stdout + result.stderr + (
            log.read_text(encoding="utf-8") if log.exists() else ""
        )
        details = json.loads(result.stdout)
        from agent_procutil._daemon_instance_identity import identity_state

        identity = details["process"]
        if contained:
            assert identity_state(int(identity["pid"]), identity["birth"]) in {"dead", "reused"}
            assert not completed.exists()
        else:
            pins = []
            try:
                for identity in (details["process"], details["console"]):
                    pin = pin_process({
                        "pid": int(identity["pid"]), "birth": int(identity["birth"].split(":")[1]),
                    })
                    pins.append(pin)
                    assert not pin.gone(), "durable cold owner died with the caller's actual Job"
                deadline = time.monotonic() + 8
                while not all(pin.gone() for pin in pins):
                    assert time.monotonic() < deadline, "cold process or headless console did not settle"
                    time.sleep(.025)
                assert completed.read_text(encoding="utf-8") == "done"
            finally:
                for pin in reversed(pins):
                    pin.kill()
                    pin.close()
    assert not list(registry.glob("*.instance"))


@pytest.mark.parametrize("stage", ["prebind", "monitor-start"])
def test_native_launch_factory_cannot_run_target_without_its_startup_guard(
    receiver: Path, tmp_path: Path, stage: str,
) -> None:
    from agent_procutil.daemon_instances import DaemonLeasePolicy, daemon_test_lifecycle

    if stage == "prebind":
        path = receiver.with_name("_daemon_instance_bootstrap_guard.ps1")
        source = path.read_text(encoding="utf-8")
        marker = "$key = 'copilot-native-bootstrap-v1'"
        assert source.count(marker) == 2
        path.write_text(
            source.replace(marker, "[Threading.Thread]::Sleep(60000); " + marker, 1),
            encoding="utf-8",
        )
    else:
        path = receiver.with_name("_native_bootstrap_entry.ps1")
        source = path.read_text(encoding="utf-8")
        marker = "$startup.invocation=$startup.shell.BeginInvoke()"
        assert source.count(marker) == 1
        path.write_text(source.replace(marker, "throw 'injected startup failure'"), encoding="utf-8")
    target = tmp_path / "target.ps1"
    completed = tmp_path / "should-not-exist"
    target.write_text(
        f"[IO.File]::WriteAllText({literal(completed)},'unguarded target ran')",
        encoding="utf-8",
    )
    registry = tmp_path / "registry"
    with daemon_test_lifecycle(
        owner="native-bootstrap-startup-fault", registry_root=registry,
        lease=DaemonLeasePolicy(ttl_seconds=10, max_lifetime_seconds=20),
    ) as lifecycle:
        started = time.monotonic()
        result = run_receiver(receiver, tmp_path, (
            f". {literal(receiver.with_name('native_bootstrap_launch.ps1'))}; "
            "$env:COPILOT_EXTENSIONS_TEST_CONTAINED='1'; "
            f"try {{ $p=Start-CENativeBootstrapProcess -Script {literal(target)} -Arguments @() "
            f"-WorkingDirectory {literal(tmp_path)} -LogPath {literal(tmp_path / 'private/launch.log')} "
            "-BudgetSeconds 5; $p.Dispose(); throw 'unguarded launch succeeded' } "
            "catch { [Console]::Out.WriteLine($_.Exception.Message) }"
        ), lifecycle=lifecycle)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "unguarded launch succeeded" not in result.stdout
        assert not completed.exists()
        assert time.monotonic() - started < 10, result.stdout + result.stderr
    assert not list(registry.glob("*.instance"))


@pytest.mark.parametrize("stage", ["publication", "creation", "startup"])
def test_native_guard_startup_failure_cannot_leave_an_unguarded_running_process(
    receiver: Path, tmp_path: Path, stage: str,
) -> None:
    guard = receiver.with_name("_daemon_instance_bootstrap_guard.ps1")
    source = guard.read_text(encoding="utf-8")
    target = {
        "publication": "Write-CENativeBootstrapRecord $path $row",
        "creation": "$shell = [PowerShell]::Create()",
        "startup": "$state.invocation = $shell.BeginInvoke()",
    }[stage]
    assert source.count(target) == 1
    guard.write_text(
        source.replace(target, target + "; throw 'injected startup failure'" if stage == "publication"
                       else "throw 'injected startup failure'"),
        encoding="utf-8",
    )
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    registry = tmp_path / "registry"
    result = run_receiver(receiver, tmp_path, (
        f"$r=New-CENativeBootstrapReservation -Service fixture -RuntimeRoot {literal(runtime)} "
        f"-Source {literal(receiver)} -RegistryRoot {literal(registry)} -BudgetSeconds 3; "
        "$self=[Diagnostics.Process]::GetCurrentProcess(); Set-CENativeBootstrapProcess $r $self; "
        "[Console]::Out.WriteLine('guard-startup-attempted'); [Console]::Out.Flush(); "
        "try { $null=Enter-CENativeBootstrapGuard $r } "
        "catch { [Console]::Out.WriteLine('unguarded startup returned to caller') }; "
        "[Threading.Thread]::Sleep(4000); throw 'unguarded process survived startup failure'"
    ))
    assert result.returncode != 0
    assert "guard-startup-attempted" in result.stdout, result.stdout + result.stderr
    assert "unguarded startup returned to caller" not in result.stdout
    assert "unguarded process survived startup failure" not in result.stderr
    from agent_procutil.daemon_instances import DaemonInstanceReceipt, cleanup_instance, inspect_instances

    record, = inspect_instances(registry)
    assert record["state"] == "running"
    receipt = DaemonInstanceReceipt(record["instance_id"], registry)
    assert cleanup_instance(receipt, terminate=False).status == "settled"
    assert not receipt.record_path.exists()


@pytest.mark.parametrize("stage", [
    "matching", "console-command-mismatch", "console-exited-pin",
    "child-command-mismatch", "child-parent-mismatch", "child-exited-pin",
])
def test_native_launch_factory_cleanup_requires_the_original_verified_process_handles(
    receiver: Path, tmp_path: Path, stage: str,
) -> None:
    from agent_procutil.daemon_instances import DaemonLeasePolicy, daemon_test_lifecycle

    factory = receiver.with_name("native_bootstrap_launch.ps1")
    source = factory.read_text(encoding="utf-8")
    for variable, kind in (("$process", "child"), ("$hostProcess", "console")):
        marker = variable + ".Kill()"
        assert source.count(marker) == 1
        source = source.replace(
            marker, f"Invoke-IdentityFixtureKill -Kind {kind} -Process {variable}",
        )
    factory.write_text(source, encoding="utf-8")
    fixture = Path(__file__).with_name("fixture_native_bootstrap_launch_identity.ps1")
    registry = tmp_path / "registry"
    with daemon_test_lifecycle(
        owner="native-bootstrap-identity-cleanup", registry_root=registry,
        lease=DaemonLeasePolicy(ttl_seconds=10, max_lifetime_seconds=30),
    ) as lifecycle:
        result = run_receiver(receiver, tmp_path, (
            f"& {literal(fixture)} -Receiver {literal(receiver)} "
            f"-Directory {literal(tmp_path)} -Stage {literal(stage)}"
        ), lifecycle=lifecycle)
        assert result.returncode == 0, result.stdout + result.stderr
        details = json.loads(result.stdout)
        assert details["control_alive"] is True and details["admission"] is False
        assert details["creation_flags"] & 0x01000000
        assert details["creation_flags"] & 0x00000008
        if stage == "matching":
            assert details["failure"] == "injected binding failure after identity verification"
            assert details["settled"] is True and details["record"] is None
            assert details["kills"] == [
                f"child:{details['child_pid']}", f"console:{details['host_pid']}",
            ]
            assert not details["child_alive"] and not details["host_alive"]
        else:
            assert "identity is unconfirmed" in details["failure"]
            assert details["settled"] is False and details["record"]["state"] == "reserved"
            if stage.startswith("console-"):
                assert details["kills"] == [] and details["child_alive"]
                assert details["host_alive"] == (stage != "console-exited-pin")
            else:
                assert details["kills"] == [f"console:{details['host_pid']}"]
                assert not details["host_alive"]
                assert details["child_alive"] == (stage != "child-exited-pin")
    assert not list(registry.glob("*.instance"))


def test_native_launch_factory_accepts_normal_exit_after_its_running_snapshot(
    receiver: Path, tmp_path: Path,
) -> None:
    from agent_procutil.daemon_instances import (
        DaemonLeasePolicy, daemon_test_lifecycle, inspect_instances,
    )

    release = tmp_path / "release"
    completed = tmp_path / "completed"
    target = tmp_path / "target.ps1"
    target.write_text(
        "$deadline=[Diagnostics.Stopwatch]::StartNew(); "
        f"while (-not [IO.File]::Exists({literal(release)})) {{ "
        "if ($deadline.ElapsedMilliseconds -gt 10000) { throw 'release not received' }; "
        "[Threading.Thread]::Sleep(10) }; "
        f"[IO.File]::WriteAllText({literal(completed)},'normal'); exit 0",
        encoding="utf-8",
    )
    factory = receiver.with_name("native_bootstrap_launch.ps1")
    source = factory.read_text(encoding="utf-8")
    marker = "$identity = Get-CENativeBootstrapProcess $process"
    assert source.count(marker) == 1
    source = source.replace(marker, (
        "if ($record.state -ceq 'running') { "
        f"[IO.File]::WriteAllText({literal(release)},'release'); "
        "if (-not $process.WaitForExit(5000)) { throw 'normal fixture did not exit' } }; "
        + marker
    ))
    factory.write_text(source, encoding="utf-8")
    registry = tmp_path / "registry"
    with daemon_test_lifecycle(
        owner="native-bootstrap-completion-snapshot", registry_root=registry,
        lease=DaemonLeasePolicy(ttl_seconds=10, max_lifetime_seconds=30),
    ) as lifecycle:
        result = run_receiver(receiver, tmp_path, (
            f". {literal(factory)}; $env:COPILOT_EXTENSIONS_TEST_CONTAINED='1'; "
            f"$p=Start-CENativeBootstrapProcess -Script {literal(target)} -Arguments @() "
            f"-WorkingDirectory {literal(tmp_path)} -LogPath {literal(tmp_path / 'private/launch.log')} "
            "-BudgetSeconds 20; "
            "try { if (-not $p.WaitForExit(3000)) { throw 'returned process did not exit' }; "
            "@{code=$p.ExitCode} | ConvertTo-Json -Compress "
            "} finally { $p.Dispose() }"
        ), lifecycle=lifecycle)
        assert result.returncode == 0, result.stdout + result.stderr
        details = json.loads(result.stdout)
        assert details["code"] == 0 and completed.read_text() == "normal"
        record, = inspect_instances(registry)
        assert record["state"] == "finished" and "spawn_failure" not in record
    assert not list(registry.glob("*.instance"))


@pytest.mark.parametrize("mode", [
    "reserved-exited", "bound-exited", "bound-live", "bound-mismatch", "bound-admission",
])
def test_native_failed_launch_requires_retained_exited_process_and_preserves_possible_effects(
    receiver: Path, tmp_path: Path, mode: str,
) -> None:
    registry = tmp_path / "registry"
    result = run_receiver(receiver, tmp_path, (
        f"$r=New-CENativeBootstrapReservation -Service fixture -RuntimeRoot {literal(tmp_path)} "
        f"-Source {literal(receiver)} -RegistryRoot {literal(registry)} -BudgetSeconds 20; "
        "$start=[Diagnostics.ProcessStartInfo]::new(); "
        "$start.FileName=Join-Path $PSHOME 'powershell.exe'; "
        "$start.Arguments='-NoLogo -NoProfile -NonInteractive -Command [Console]::In.ReadLine()'; "
        "$start.CreateNoWindow=$true; $start.UseShellExecute=$false; "
        "$start.RedirectStandardInput=$true; $start.RedirectStandardOutput=$true; "
        "$start.RedirectStandardError=$true; $child=[Diagnostics.Process]::Start($start); "
        "$output=$child.StandardOutput.ReadToEndAsync(); $errors=$child.StandardError.ReadToEndAsync(); "
        "try { "
        "$identity=Get-CENativeBootstrapProcess $child; "
        f"if ({literal(mode)} -cne 'reserved-exited') {{ Set-CENativeBootstrapProcess $r $child }}; "
        f"if ({literal(mode)} -cne 'bound-live') {{ "
        "$child.StandardInput.WriteLine('exit'); $child.StandardInput.Close(); "
        "if (-not $child.WaitForExit(3000)) { throw 'fixture child did not exit' } }; "
        f"if ({literal(mode)} -ceq 'bound-mismatch') {{ "
        "Invoke-CENativeBootstrapRecord $r { param($path); "
        "$row=Read-CENativeBootstrapRecord $path $r.instance_id; $row.birth='windows:1'; "
        "Write-CENativeBootstrapRecord $path $row } }; "
        "$before=[Convert]::ToBase64String([IO.File]::ReadAllBytes($r.record_path)); "
        "$failure=$null; $settled=$null; "
        "try { $settled=Complete-CENativeBootstrapFailedLaunch $r -Process $child "
        f"-AdmissionPossible:({literal(mode)} -ceq 'bound-admission') }} "
        "catch { $failure=$_.Exception.Message }; "
        "$exists=[IO.File]::Exists($r.record_path); $after=$null; $record=$null; "
        "if ($exists) { $after=[Convert]::ToBase64String([IO.File]::ReadAllBytes($r.record_path)); "
        "$record=Read-CENativeBootstrapRecord $r.record_path $r.instance_id }; "
        "@{settled=$settled;failure=$failure;exists=$exists;before=$before;after=$after;record=$record} "
        "| ConvertTo-Json -Depth 6 -Compress "
        "} finally { "
        "if (-not $child.HasExited) { $child.StandardInput.WriteLine('exit'); "
        "$child.StandardInput.Close(); "
        "if (-not $child.WaitForExit(3000)) { $child.Kill(); "
        "if (-not $child.WaitForExit(3000)) { throw 'fixture child settlement unconfirmed' } } }; "
        "$null=$output.GetAwaiter().GetResult(); $null=$errors.GetAwaiter().GetResult(); "
        "$child.Dispose() }"
    ))
    assert result.returncode == 0, result.stdout + result.stderr
    details = json.loads(result.stdout)
    if mode in {"reserved-exited", "bound-exited"}:
        assert details["settled"] is True and not details["exists"] and details["failure"] is None
    elif mode == "bound-admission":
        assert details["settled"] is False and details["exists"] and details["failure"] is None
        assert details["record"]["state"] == "finished"
        assert details["record"]["spawn_failure"] == "exit-confirmed-effects-held"
    else:
        assert "original exited process custody" in details["failure"]
        assert details["before"] == details["after"] and details["exists"]


def test_native_prepared_handoff_retains_original_process_instance_and_deadline(
    receiver: Path, tmp_path: Path,
) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    result = run_receiver(receiver, tmp_path, (
        f"$r=New-CENativeBootstrapReservation -Service fixture -RuntimeRoot {literal(runtime)} "
        f"-Source {literal(receiver)} -RegistryRoot {literal(tmp_path / 'registry')} -BudgetSeconds 25; "
        "$self=[Diagnostics.Process]::GetCurrentProcess(); Set-CENativeBootstrapProcess $r $self; "
        "$guard=Enter-CENativeBootstrapGuard $r; "
        "$before=$guard.record.Clone(); "
        f"$prepared=Complete-CENativeBootstrapGuard -Python {literal(sys.executable)}; "
        "$path=[IO.Path]::Combine($r.registry_root,$r.instance_id+'.instance'); "
        "$after=Read-CENativeBootstrapRecord $path $r.instance_id; "
        "Exit-CENativeBootstrapGuard; "
        "@{before=$before;after=$after;prepared=$prepared;pid=$PID;"
        "python=[bool](Get-Command python -ErrorAction SilentlyContinue)} "
        "| ConvertTo-Json -Depth 6 -Compress"
    ))
    assert result.returncode == 0, result.stdout + result.stderr
    if not result.stdout:
        from agent_procutil._daemon_instance_store import inspect

        pytest.fail(f"{result.stderr}\nRetained records: {inspect(tmp_path / 'registry')}")
    details = json.loads(result.stdout)
    assert not details["python"]
    before, after = details["before"], details["after"]
    assert before["bootstrap_phase"] == "native" and after["bootstrap_phase"] == "prepared"
    assert before["instance_id"] == after["instance_id"] == details["prepared"]["instance_id"]
    assert before["pid"] == after["pid"] == str(details["pid"])
    assert before["birth"] == after["birth"]
    assert before["bootstrap_deadline_monotonic"] == after["bootstrap_deadline_monotonic"]


@pytest.mark.parametrize("field", ["bootstrap_deadline_monotonic", "hard_deadline"])
def test_native_handoff_checks_original_custody_before_releasing_its_monitor(
    receiver: Path, tmp_path: Path, field: str,
) -> None:
    from agent_procutil.daemon_instances import DaemonLeasePolicy, daemon_test_lifecycle

    registry = tmp_path / "registry"
    with daemon_test_lifecycle(
        owner="native-bootstrap-handoff-policy", registry_root=registry,
        lease=DaemonLeasePolicy(ttl_seconds=10, max_lifetime_seconds=30),
    ) as lifecycle:
        result = run_receiver(receiver, tmp_path, (
            f"$r=New-CENativeBootstrapReservation -Service fixture -RuntimeRoot {literal(tmp_path)} "
            f"-Source {literal(receiver)} -RegistryRoot {literal(registry)} -BudgetSeconds 20; "
            "$self=[Diagnostics.Process]::GetCurrentProcess(); Set-CENativeBootstrapProcess $r $self; "
            "$row=Read-CENativeBootstrapRecord $r.record_path $r.instance_id; $row.state='running'; "
            "Write-CENativeBootstrapRecord $r.record_path $row; "
            "$state=@{receipt=$r;record=$row.Clone();closed=$false;prepared=$null;prepared_python=$null}; "
            "[AppDomain]::CurrentDomain.SetData('copilot-native-bootstrap-v1',$state); "
            "function Invoke-DaemonInstanceRequest { param([hashtable]$Request); "
            "if ($Request.command -ceq 'native-bootstrap-contract') { "
            "return @{version=1;same_process=$true;absolute_clock=$true;clock='windows-qpc-v1'} }; "
            "$changed=Read-CENativeBootstrapRecord $r.record_path $r.instance_id; "
            "$changed.bootstrap_phase='prepared'; "
            f"$changed[{literal(field)}]=ConvertTo-CENativeBootstrapNumber "
            f"((Read-CENativeBootstrapNumber $changed {literal(field)})+10); "
            "Write-CENativeBootstrapRecord $r.record_path $changed; "
            "return @{instance_id=$r.instance_id;registry_root=$r.registry_root;"
            "guard_token='correlated-fixture';job_scopes='fixture-scopes'} }; "
            "function Close-CENativeBootstrapMonitor { throw 'unvalidated handoff released monitor' }; "
            f"try {{ $null=Complete-CENativeBootstrapGuard -Python {literal(sys.executable)}; "
            "throw 'unexpected handoff success' } catch { [Console]::Out.WriteLine($_.Exception.Message) } "
            "finally { [AppDomain]::CurrentDomain.SetData('copilot-native-bootstrap-v1',$null); "
            "$self.Dispose() }"
        ), lifecycle=lifecycle)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Native bootstrap immutable custody changed." in result.stdout, result.stdout + result.stderr
        assert "unvalidated handoff released monitor" not in result.stdout
    assert not list(registry.glob("*.instance"))


def test_native_guard_uses_the_canonical_renewing_test_owner_without_product_python(
    receiver: Path, tmp_path: Path, record_testsuite_property: Callable[[str, object], None],
) -> None:
    from agent_procutil.daemon_instances import DaemonLeasePolicy, daemon_test_lifecycle

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    registry = tmp_path / "registry"
    with daemon_test_lifecycle(
        owner="native-bootstrap-renewal", registry_root=registry,
        lease=DaemonLeasePolicy(ttl_seconds=1.5, max_lifetime_seconds=8),
    ) as lifecycle:
        result = run_receiver(receiver, tmp_path, (
            "$admission=[Diagnostics.Stopwatch]::StartNew(); "
            f"$r=New-CENativeBootstrapReservation -Service fixture -RuntimeRoot {literal(runtime)} "
            f"-Source {literal(receiver)} -RegistryRoot {literal(registry)} -BudgetSeconds 10; "
            "$self=[Diagnostics.Process]::GetCurrentProcess(); Set-CENativeBootstrapProcess $r $self; "
            "$guard=Enter-CENativeBootstrapGuard $r; $admission.Stop(); $before=$guard.record.Clone(); "
            "$warm=[Diagnostics.Stopwatch]::StartNew(); $support=Get-CENativeBootstrapCapabilities; $warm.Stop(); "
            "$self.Refresh(); $cpu=$self.TotalProcessorTime.TotalSeconds; "
            "[Threading.Thread]::Sleep(3500); "
            "$self.Refresh(); $monitorCpu=$self.TotalProcessorTime.TotalSeconds-$cpu; "
            "$path=[IO.Path]::Combine($r.registry_root,$r.instance_id+'.instance'); "
            "$after=Read-CENativeBootstrapRecord $path $r.instance_id; "
            "Exit-CENativeBootstrapGuard; "
            "@{before=$before;after=$after;admission_ms=$admission.Elapsed.TotalMilliseconds;"
            "warm_capability_ms=$warm.Elapsed.TotalMilliseconds;supported=$support.supported;"
            "monitor_cpu_seconds=$monitorCpu} | ConvertTo-Json -Depth 6 -Compress"
        ), lifecycle=lifecycle)
        assert result.returncode == 0 and result.stdout, result.stdout + result.stderr
        details = json.loads(result.stdout)
        before, after = details["before"], details["after"]
        assert float(after["bootstrap_lease_deadline_monotonic"]) > float(
            before["bootstrap_lease_deadline_monotonic"],
        )
        assert before["bootstrap_lease_hard_monotonic"] == after["bootstrap_lease_hard_monotonic"]
        assert before["instance_id"] == after["instance_id"]
        assert details["supported"]
        record_testsuite_property("native_bootstrap_admission_ms", details["admission_ms"])
        record_testsuite_property("native_bootstrap_warm_capability_ms", details["warm_capability_ms"])
        record_testsuite_property("native_bootstrap_monitor_cpu_seconds_3_5s", details["monitor_cpu_seconds"])
    assert not list(registry.glob("*.instance"))


@pytest.mark.parametrize("missing", [True, False], ids=["missing", "bare-cr"])
def test_partial_prepared_archive_refuses_before_native_reservation(
    receiver: Path, tmp_path: Path, missing: bool,
) -> None:
    rewrite_contract(receiver, None if missing else b"\r")
    registry = tmp_path / "registry"
    result = run_receiver(receiver, tmp_path, (
        f"New-CENativeBootstrapReservation -Service fixture -RuntimeRoot {literal(tmp_path)} "
        f"-Source {literal(receiver)} -RegistryRoot {literal(registry)} -BudgetSeconds 20"
    ))
    expected = "unavailable" if missing else "unsupported"
    assert result.returncode != 0 and "receiver contract is " + expected in result.stderr
    assert not registry.exists()


def test_busy_native_record_cannot_extend_the_last_observed_test_lease(
    receiver: Path, tmp_path: Path,
) -> None:
    from agent_procutil.daemon_instances import DaemonLeasePolicy, daemon_test_lifecycle

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    registry = tmp_path / "registry"
    with daemon_test_lifecycle(
        owner="native-bootstrap-busy-record", registry_root=registry,
        lease=DaemonLeasePolicy(ttl_seconds=3, max_lifetime_seconds=15),
    ) as lifecycle:
        result = run_receiver(receiver, tmp_path, (
            f"$r=New-CENativeBootstrapReservation -Service fixture -RuntimeRoot {literal(runtime)} "
            f"-Source {literal(receiver)} -RegistryRoot {literal(registry)} -BudgetSeconds 20; "
            "$self=[Diagnostics.Process]::GetCurrentProcess(); Set-CENativeBootstrapProcess $r $self; "
            "$guard=Enter-CENativeBootstrapGuard $r; "
            "$held=Open-CEPrivateFile ([IO.Path]::ChangeExtension($r.record_path,'.lock')) -TokenOwner; "
            "$held.Lock(1073741824,1); "
            "$record=Read-CENativeBootstrapRecord $r.record_path $r.instance_id; "
            "@{lease=$record.bootstrap_lease_deadline_monotonic} | ConvertTo-Json -Compress; "
            "[Console]::Out.Flush(); [Threading.Thread]::Sleep(20000); "
            "throw 'busy record extended the original test lease'"
        ), lifecycle=lifecycle)
        finished = time.perf_counter()
        assert result.returncode != 0 and result.stdout, result.stdout + result.stderr
        details = json.loads(result.stdout)
        assert finished <= float(details["lease"]) + 3
        assert "busy record extended the original test lease" not in result.stderr
    assert not list(registry.glob("*.instance"))


@pytest.mark.parametrize("failure", ["record-lock", "access-denied"])
def test_busy_native_record_honors_wall_expiry_before_monotonic_expiry(
    receiver: Path, tmp_path: Path, failure: str,
) -> None:
    from agent_procutil.daemon_instances import DaemonLeasePolicy, daemon_test_lifecycle

    advance = tmp_path / "advance-fixture-clock"
    clock = receiver.with_name("_daemon_instance_bootstrap_io.ps1")
    source = clock.read_text(encoding="utf-8")
    target = "return [double][DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000"
    assert source.count(target) == 1
    clock.write_text(source.replace(target, (
        "$wall=[double][DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000; "
        f"if ([IO.File]::Exists({literal(advance)})) {{ return $wall+3600 }}; return $wall"
    )), encoding="utf-8")
    if failure == "access-denied":
        monitor = receiver.with_name("_daemon_instance_bootstrap_guard.ps1")
        source = monitor.read_text(encoding="utf-8")
        target = "Read-CENativeBootstrapRecord $path $State.receipt.instance_id"
        assert source.count(target) == 1
        monitor.write_text(source.replace(
            target, "throw [UnauthorizedAccessException]::new('fixture record unavailable')",
        ), encoding="utf-8")
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    registry = tmp_path / "registry"
    with daemon_test_lifecycle(
        owner="native-bootstrap-busy-wall", registry_root=registry,
        lease=DaemonLeasePolicy(ttl_seconds=10, max_lifetime_seconds=20),
    ) as lifecycle:
        result = run_receiver(receiver, tmp_path, (
            f"$r=New-CENativeBootstrapReservation -Service fixture -RuntimeRoot {literal(runtime)} "
            f"-Source {literal(receiver)} -RegistryRoot {literal(registry)} -BudgetSeconds 20; "
            "$self=[Diagnostics.Process]::GetCurrentProcess(); Set-CENativeBootstrapProcess $r $self; "
            "$guard=Enter-CENativeBootstrapGuard $r; "
            "$held=Open-CEPrivateFile ([IO.Path]::ChangeExtension($r.record_path,'.lock')) -TokenOwner; "
            "$held.Lock(1073741824,1); "
            "$record=Read-CENativeBootstrapRecord $r.record_path $r.instance_id; "
            "@{lease=$record.bootstrap_lease_deadline_monotonic;started=(Get-CENativeBootstrapMonotonic)} "
            "| ConvertTo-Json -Compress; [Console]::Out.Flush(); "
            f"[IO.File]::WriteAllText({literal(advance)},'advance'); "
            "[Threading.Thread]::Sleep(5000); throw 'busy record ignored earlier wall expiry'"
        ), lifecycle=lifecycle)
        finished = time.perf_counter()
        assert result.returncode != 0 and result.stdout, result.stdout + result.stderr
        details = json.loads(result.stdout)
        assert advance.read_text(encoding="utf-8") == "advance"
        assert finished <= float(details["started"]) + 3
        assert finished < float(details["lease"])
        assert "busy record ignored earlier wall expiry" not in result.stderr
    assert not list(registry.glob("*.instance"))


def test_changed_runtime_anchor_refuses_before_native_guard_admission(
    receiver: Path, tmp_path: Path,
) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    result = run_receiver(receiver, tmp_path, (
        f"$r=New-CENativeBootstrapReservation -Service fixture -RuntimeRoot {literal(runtime)} "
        f"-Source {literal(receiver)} -RegistryRoot {literal(tmp_path / 'registry')} -BudgetSeconds 20; "
        "$self=[Diagnostics.Process]::GetCurrentProcess(); Set-CENativeBootstrapProcess $r $self; "
        f"[IO.Directory]::Move({literal(runtime)},{literal(tmp_path / 'original-runtime')}); "
        f"$null=[IO.Directory]::CreateDirectory({literal(runtime)}); "
        "$failure=$null; try { $null=Enter-CENativeBootstrapGuard $r } catch {$failure=$_.Exception.Message}; "
        "$record=Read-CENativeBootstrapRecord $r.record_path $r.instance_id; "
        "@{failure=$failure;state=$record.state;"
        "guard=[bool][AppDomain]::CurrentDomain.GetData('copilot-native-bootstrap-v1')} "
        "| ConvertTo-Json -Compress"
    ))
    assert result.returncode == 0, result.stdout + result.stderr
    details = json.loads(result.stdout)
    assert "runtime identity changed" in details["failure"]
    assert details["state"] == "bound" and details["guard"] is False


def test_prepared_guard_keeps_original_deadline_and_settles_its_bounded_child(
    receiver: Path, tmp_path: Path,
) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    result = run_receiver(receiver, tmp_path, (
        f"$r=New-CENativeBootstrapReservation -Service fixture -RuntimeRoot {literal(runtime)} "
        f"-Source {literal(receiver)} -RegistryRoot {literal(tmp_path / 'registry')} -BudgetSeconds 6; "
        "$self=[Diagnostics.Process]::GetCurrentProcess(); Set-CENativeBootstrapProcess $r $self; "
        "$guard=Enter-CENativeBootstrapGuard $r; "
        f"$prepared=Complete-CENativeBootstrapGuard -Python {literal(sys.executable)}; "
        "$start=[Diagnostics.ProcessStartInfo]::new(); "
        "$start.FileName=Join-Path $PSHOME 'powershell.exe'; "
        "$start.Arguments='-NoLogo -NoProfile -NonInteractive -Command [Threading.Thread]::Sleep(15000)'; "
        "$start.CreateNoWindow=$true; $start.UseShellExecute=$false; "
        "$child=[Diagnostics.Process]::Start($start); "
        "$identity=Get-CENativeBootstrapProcess $child; "
        "@{child=$identity;instance=$r.instance_id;phase='prepared';"
        "deadline=$guard.record.bootstrap_deadline_monotonic} | ConvertTo-Json -Compress; "
        "[Console]::Out.Flush(); [Threading.Thread]::Sleep(15000); "
        "throw 'prepared handoff reset the original bound'"
    ))
    assert result.stdout, result.stderr
    details = json.loads(result.stdout)
    assert time.perf_counter() <= float(details["deadline"]) + 3
    assert details["phase"] == "prepared"
    assert "prepared handoff reset the original bound" not in result.stderr
    from agent_procutil._daemon_instance_identity import identity_state

    assert identity_state(int(details["child"]["pid"]), details["child"]["birth"]) in {"dead", "reused"}
