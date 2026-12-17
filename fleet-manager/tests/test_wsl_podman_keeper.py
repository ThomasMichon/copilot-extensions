"""Unit tests for Windows <host>-wsl cold-boot Podman keeper contract and eligibility gate."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from agent_procutil.daemon_instances import admit_daemon_instance, inspect_instances
from fleet_manager import wsl_podman_keeper as keeper_mod
from fleet_manager.planning import PlanError
from fleet_manager.wsl_podman_keeper import (
    DEFAULT_KEEPER_MODULE,
    KEEPER_DAEMON_SERVICE,
    KEEPER_SCHEMA,
    WslPodmanKeeperSpec,
    WslPodmanKeeperStatus,
    check_mdb_wsl_eligibility,
    main,
    render_keeper_task_spec,
    render_keeper_task_xml,
    run_keeper,
)

NOW = 1_800_000_000


def _keeper_spec(**overrides: Any) -> WslPodmanKeeperSpec:
    base = WslPodmanKeeperSpec(
        machine="example-mdb2-wsl",
        distro="Ubuntu-24.04",
        wsl_user="svc-example",
        wsl_uid=1000,
        principal=r"EXAMPLEHOST\svc-example",
    )
    return replace(base, **overrides) if overrides else base


def _healthy_status(**overrides: Any) -> WslPodmanKeeperStatus:
    base = WslPodmanKeeperStatus(
        machine="example-mdb2-wsl",
        installed=True,
        cold_boot_verified=True,
        podman_socket_ready=True,
        periphery_connected=True,
        last_verified_at=NOW - 60,
        trigger="AtStartup",
        logon_type="S4U",
    )
    return replace(base, **overrides) if overrides else base


def test_render_keeper_task_spec_pythonw_and_conhost_headless() -> None:
    spec_py = _keeper_spec(wrapper_mode="pythonw", trigger="AtStartup", logon_type="S4U")
    rendered = render_keeper_task_spec(spec_py)
    assert rendered == render_keeper_task_spec(spec_py)
    assert rendered["schema"] == KEEPER_SCHEMA
    assert rendered["cold_boot_capable"] is True
    assert rendered["action"]["executable"].lower().endswith("pythonw.exe")
    assert rendered["action"]["arguments"][:3] == ["-I", "-m", DEFAULT_KEEPER_MODULE]
    assert rendered["action"]["bare_wsl_forbidden"] is True
    assert rendered["action"]["daemon_service"] == KEEPER_DAEMON_SERVICE
    assert rendered["settings"]["execution_time_limit"] == "PT0S"
    assert rendered["settings"]["restart_count"] == 3
    assert rendered["settings"]["hidden"] is True
    assert rendered["principal"]["logon_type"] == "S4U"
    assert "AtStartup + S4U" in rendered["principal"]["logon_semantics"]

    xml = render_keeper_task_xml(spec_py)
    assert "<BootTrigger><Enabled>true</Enabled></BootTrigger>" in xml
    assert "<LogonType>S4U</LogonType>" in xml
    assert "<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>" in xml
    assert "<Hidden>true</Hidden>" in xml
    assert "pythonw.exe" in xml
    assert f"-I -m {DEFAULT_KEEPER_MODULE}" in xml

    # conhost-headless wrapper mode routes through the admitted keeper entrypoint (never raw wsl.exe)
    spec_conhost = _keeper_spec(wrapper_mode="conhost-headless")
    rendered_ch = render_keeper_task_spec(spec_conhost)
    assert rendered_ch["action"]["executable"].lower().endswith("conhost.exe")
    assert rendered_ch["action"]["arguments"][0] == "--headless"
    assert rendered_ch["action"]["arguments"][1].lower().endswith("pythonw.exe")
    assert rendered_ch["action"]["arguments"][2:5] == ["-I", "-m", DEFAULT_KEEPER_MODULE]
    assert rendered_ch["action"]["daemon_service"] == KEEPER_DAEMON_SERVICE

    # conhost-headless also permits console python.exe (since conhost --headless suppresses console)
    spec_conhost_py = _keeper_spec(
        wrapper_mode="conhost-headless",
        pythonw_path=r"C:\Program Files\Python311\python.exe",
    )
    rendered_ch_py = render_keeper_task_spec(spec_conhost_py)
    assert rendered_ch_py["action"]["arguments"][1].lower().endswith("python.exe")
    assert rendered_ch_py["action"]["arguments"][2:5] == ["-I", "-m", DEFAULT_KEEPER_MODULE]

    # AtLogon + InteractiveToken explicitly marked NOT cold-boot capable
    spec_logon = _keeper_spec(trigger="AtLogon", logon_type="InteractiveToken")
    rendered_logon = render_keeper_task_spec(spec_logon)
    assert rendered_logon["cold_boot_capable"] is False
    assert "AtLogon" in rendered_logon["principal"]["logon_semantics"]
    xml_logon = render_keeper_task_xml(spec_logon)
    assert "<LogonTrigger><Enabled>true</Enabled></LogonTrigger>" in xml_logon


def test_keeper_entrypoint_main_dry_run_and_headless_spawn(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    registry_root = tmp_path / "daemon-registry"
    cli_args = [
        "--distro", "Ubuntu-24.04",
        "--user", "svc-example",
        "--wsl-exe", r"C:\Windows\System32\wsl.exe",
        "--podman-socket", "/run/user/1000/podman/podman.sock",
        "--periphery-unit", "komodo-periphery.service",
    ]
    assert main([*cli_args, "--dry-run"], registry_root=registry_root) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == KEEPER_SCHEMA
    assert payload["service"] == KEEPER_DAEMON_SERVICE
    assert payload["headless"] is True
    assert payload["argv"][0].lower().endswith("wsl.exe")
    assert payload["argv"][1:5] == ["-d", "Ubuntu-24.04", "--user", "svc-example"]
    # Dry-run must not admit a resident daemon instance
    assert not registry_root.exists()

    captured: list[tuple[list[str], dict[str, Any]]] = []
    observed_during_run: list[list[dict[str, str]]] = []

    def fake_runner(cmd: list[str], kwargs: dict[str, Any]) -> int:
        captured.append((cmd, kwargs))
        observed_during_run.append(inspect_instances(registry_root))
        return 0

    assert main(cli_args, runner=fake_runner, registry_root=registry_root) == 0
    assert len(captured) == 1
    if os.name == "nt":
        assert "creationflags" in captured[0][1]

    # Instance was admitted before spawning and remained live during runner execution
    assert len(observed_during_run) == 1
    live_rows = [
        row for row in observed_during_run[0]
        if row["service"] == KEEPER_DAEMON_SERVICE
    ]
    assert len(live_rows) == 1
    assert live_rows[0]["state"] == "running"
    assert live_rows[0]["pid"] == str(os.getpid())

    # Guard was cleanly closed after runner exited
    after_rows = [
        row for row in inspect_instances(registry_root)
        if row["service"] == KEEPER_DAEMON_SERVICE
    ]
    assert len(after_rows) == 1
    assert after_rows[0]["state"] == "finished"

    with pytest.raises(PlanError, match="non-root"):
        main([
            "--distro", "Ubuntu-24.04",
            "--user", "root",
            "--podman-socket", "/run/user/1000/podman/podman.sock",
            "--dry-run",
        ])
    with pytest.raises(PlanError, match="Docker or rootful"):
        main([
            "--distro", "Ubuntu-24.04",
            "--user", "svc-example",
            "--podman-socket", "/var/run/docker.sock",
            "--dry-run",
        ])


def test_keeper_admits_before_spawn_retains_guard_and_terminates_child_on_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry_root = tmp_path / "daemon-registry"
    events: list[str] = []
    real_admit = admit_daemon_instance

    def wrapped_admit(*args: Any, **kwargs: Any) -> Any:
        events.append("admit")
        guard = real_admit(*args, **kwargs)
        orig_close = guard.close

        def tracked_close() -> None:
            events.append("guard-close")
            orig_close()

        monkeypatch.setattr(guard, "close", tracked_close)
        return guard

    class _FakeProc:
        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            events.append("popen")
            self.cmd = cmd
            self.kwargs = kwargs
            self.alive = True
            self.terminated = False
            self.killed = False
            live = inspect_instances(registry_root)
            assert any(
                row["service"] == KEEPER_DAEMON_SERVICE and row["state"] == "running"
                for row in live
            )

        def poll(self) -> int | None:
            return None if self.alive else 0

        def wait(self, timeout: float | None = None) -> int:
            if timeout is None:
                events.append("wait")
                raise KeyboardInterrupt("stop keeper")
            if self.terminated and not self.killed:
                events.append("terminate-timeout")
                raise subprocess.TimeoutExpired(self.cmd, timeout)
            self.alive = False
            return 0

        def terminate(self) -> None:
            events.append("terminate")
            self.terminated = True

        def kill(self) -> None:
            events.append("kill")
            self.killed = True
            self.alive = False

    class _FakeJob:
        def close(self) -> None:
            events.append("job-close")

    def fake_bind_job(proc: Any, *, suspended: bool) -> Any:
        assert isinstance(proc, _FakeProc)
        assert suspended is True
        events.append("job-bind")
        return _FakeJob()

    monkeypatch.setattr(keeper_mod, "admit_daemon_instance", wrapped_admit)
    monkeypatch.setattr(keeper_mod, "_bind_child_to_kill_on_close_job", fake_bind_job)
    monkeypatch.setattr(subprocess, "Popen", _FakeProc)

    with pytest.raises(KeyboardInterrupt, match="stop keeper"):
        run_keeper(
            distro="Ubuntu-24.04",
            user="svc-example",
            wsl_exe=r"C:\Windows\System32\wsl.exe",
            podman_socket="/run/user/1000/podman/podman.sock",
            periphery_unit="komodo-periphery.service",
            registry_root=registry_root,
        )

    expected_events = (
        ["admit", "popen", "job-bind", "wait", "terminate", "terminate-timeout", "kill", "job-close", "guard-close"]
        if sys.platform == "win32"
        else ["admit", "popen", "wait", "terminate", "terminate-timeout", "kill", "guard-close"]
    )
    assert events == expected_events
    rows = inspect_instances(registry_root)
    assert len(rows) == 1
    assert rows[0]["service"] == KEEPER_DAEMON_SERVICE
    assert rows[0]["state"] == "finished"


def test_keeper_fails_closed_and_terminates_child_when_windows_job_bind_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry_root = tmp_path / "daemon-registry"
    events: list[str] = []

    class _FakeProc:
        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            events.append("popen")
            self.alive = True

        def poll(self) -> int | None:
            return None if self.alive else 0

        def terminate(self) -> None:
            events.append("terminate")
            self.alive = False

        def wait(self, timeout: float | None = None) -> int:
            self.alive = False
            return 0

        def kill(self) -> None:
            events.append("kill")
            self.alive = False

    def failing_bind(proc: Any, *, suspended: bool) -> Any:
        events.append("job-bind-fail")
        raise OSError("AssignProcessToJobObject refused")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(keeper_mod, "_bind_child_to_kill_on_close_job", failing_bind)
    monkeypatch.setattr(subprocess, "Popen", _FakeProc)

    with pytest.raises(OSError, match="AssignProcessToJobObject refused"):
        run_keeper(
            distro="Ubuntu-24.04",
            user="svc-example",
            wsl_exe=r"C:\Windows\System32\wsl.exe",
            podman_socket="/run/user/1000/podman/podman.sock",
            periphery_unit="komodo-periphery.service",
            registry_root=registry_root,
        )

    assert events == ["popen", "job-bind-fail", "terminate"]
    rows = inspect_instances(registry_root)
    assert len(rows) == 1
    assert rows[0]["state"] == "finished"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows kill-on-close Job Object regression")
def test_windows_forced_keeper_termination_cleans_up_child_via_job(tmp_path: Path) -> None:
    """Forcibly terminating the keeper (TerminateProcess) must kill its child via the Job Object."""
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes

    from agent_procutil import no_window_kwargs

    pid_file = tmp_path / "grandchild.pid"
    tmp_pid_file = tmp_path / "grandchild.pid.tmp"
    grandchild_script = (
        "import os, pathlib, time\n"
        f"tmp = pathlib.Path({str(tmp_pid_file)!r})\n"
        f"dst = pathlib.Path({str(pid_file)!r})\n"
        "tmp.write_text(str(os.getpid()), encoding='utf-8')\n"
        "tmp.replace(dst)\n"
        "time.sleep(60)\n"
    )
    keeper_script = (
        "import sys\n"
        "from agent_procutil import no_window_kwargs\n"
        "from fleet_manager.wsl_podman_keeper import _run_child_keepalive\n"
        f"_run_child_keepalive([sys.executable, '-c', {grandchild_script!r}], no_window_kwargs())\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([p for p in sys.path if p])

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    SYNCHRONIZE = 0x00100000
    PROCESS_TERMINATE = 0x0001
    WAIT_OBJECT_0 = 0x00000000
    WAIT_TIMEOUT = 0x00000102

    keeper_proc = subprocess.Popen(
        [sys.executable, "-c", keeper_script],
        env=env,
        **no_window_kwargs(),
    )
    grandchild_handle: int = 0
    try:
        deadline = time.monotonic() + 10.0
        while not pid_file.exists():
            assert keeper_proc.poll() is None, "keeper exited before grandchild recorded its PID"
            assert time.monotonic() < deadline, "timed out waiting for grandchild PID file"
            time.sleep(0.05)

        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        assert grandchild_pid > 0 and grandchild_pid != keeper_proc.pid

        grandchild_handle = int(
            kernel32.OpenProcess(SYNCHRONIZE | PROCESS_TERMINATE, False, grandchild_pid),
        )
        assert grandchild_handle != 0, "expected live grandchild process handle before forced keeper kill"
        assert kernel32.WaitForSingleObject(wintypes.HANDLE(grandchild_handle), 0) == WAIT_TIMEOUT

        # Forcibly terminate the keeper (TerminateProcess), bypassing signal handlers and finally.
        keeper_proc.kill()
        keeper_proc.wait(timeout=5)

        # Kernel closes the keeper's KILL_ON_JOB_CLOSE Job handle, terminating the grandchild immediately.
        wait_result = kernel32.WaitForSingleObject(wintypes.HANDLE(grandchild_handle), 5000)
        assert wait_result == WAIT_OBJECT_0, (
            f"grandchild PID {grandchild_pid} survived forced keeper termination (wait={wait_result:#x})"
        )
    finally:
        if keeper_proc.poll() is None:
            keeper_proc.kill()
            keeper_proc.wait(timeout=5)
        if grandchild_handle:
            if kernel32.WaitForSingleObject(wintypes.HANDLE(grandchild_handle), 0) == WAIT_TIMEOUT:
                kernel32.TerminateProcess(wintypes.HANDLE(grandchild_handle), 1)
                kernel32.WaitForSingleObject(wintypes.HANDLE(grandchild_handle), 5000)
            kernel32.CloseHandle(wintypes.HANDLE(grandchild_handle))


def test_keeper_spec_refuses_bare_console_and_invalid_combinations() -> None:
    # AtStartup cannot use InteractiveToken
    with pytest.raises(PlanError, match="InteractiveToken"):
        _keeper_spec(trigger="AtStartup", logon_type="InteractiveToken")

    # pythonw wrapper refuses console python.exe or bare wsl.exe
    with pytest.raises(PlanError, match="pythonw.exe"):
        _keeper_spec(pythonw_path=r"C:\Program Files\Python311\python.exe")
    with pytest.raises(PlanError, match="pythonw.exe"):
        _keeper_spec(pythonw_path=r"C:\Windows\System32\wsl.exe")

    # conhost-headless refuses bare wsl.exe as executable or wrapped child
    with pytest.raises(PlanError, match="conhost.exe"):
        _keeper_spec(wrapper_mode="conhost-headless", conhost_path=r"C:\Windows\System32\wsl.exe")
    with pytest.raises(PlanError, match="admitted keeper entrypoint"):
        _keeper_spec(wrapper_mode="conhost-headless", pythonw_path=r"C:\Windows\System32\wsl.exe")

    # ExecutionTimeLimit must stay PT0S
    with pytest.raises(PlanError, match="PT0S"):
        _keeper_spec(execution_time_limit="PT72H")

    # Non-root WSL user & matching UID socket enforced
    with pytest.raises(PlanError, match="non-root"):
        _keeper_spec(wsl_user="root")
    with pytest.raises(PlanError, match="socket"):
        _keeper_spec(podman_socket="/var/run/docker.sock")
    with pytest.raises(PlanError, match="match wsl_uid"):
        _keeper_spec(podman_socket="/run/user/2000/podman/podman.sock")


def test_check_mdb_wsl_eligibility_passes_when_all_proofs_are_fresh() -> None:
    status = _healthy_status()
    verdict = check_mdb_wsl_eligibility("example-mdb2-wsl", status, now=NOW)
    assert verdict.eligible is True
    assert verdict.reason_code == "eligible"
    assert verdict.blockers == ()

    # Dict payload with ALL explicit fields accepted
    verdict_dict = check_mdb_wsl_eligibility(
        "example-mdb2-wsl",
        {
            "machine": "example-mdb2-wsl",
            "installed": True,
            "cold_boot_verified": True,
            "podman_socket_ready": True,
            "periphery_connected": True,
            "last_verified_at": NOW - 10,
            "trigger": "AtStartup",
            "logon_type": "S4U",
        },
        now=NOW,
    )
    assert verdict_dict.eligible is True


@pytest.mark.parametrize(
    "payload,expected_reason",
    [
        (None, "keeper-status-missing"),
        ({"installed": True}, "keeper-status-incomplete"),
        # Missing machine, trigger, or logon_type must NEVER default to passing!
        (
            {
                "installed": True,
                "cold_boot_verified": True,
                "podman_socket_ready": True,
                "periphery_connected": True,
                "last_verified_at": NOW - 10,
                "trigger": "AtStartup",
                "logon_type": "S4U",
            },
            "keeper-status-incomplete",
        ),
        (
            {
                "machine": "example-mdb2-wsl",
                "installed": True,
                "cold_boot_verified": True,
                "podman_socket_ready": True,
                "periphery_connected": True,
                "last_verified_at": NOW - 10,
                "logon_type": "S4U",
            },
            "keeper-status-incomplete",
        ),
        (
            {
                "machine": "example-mdb2-wsl",
                "installed": True,
                "cold_boot_verified": True,
                "podman_socket_ready": True,
                "periphery_connected": True,
                "last_verified_at": NOW - 10,
                "trigger": "AtStartup",
            },
            "keeper-status-incomplete",
        ),
        ("invalid", "keeper-status-invalid"),
        (_healthy_status(machine="example-other-wsl"), "keeper-machine-mismatch"),
        (_healthy_status(installed=False), "keeper-not-installed"),
        (_healthy_status(trigger="AtLogon", logon_type="InteractiveToken"), "keeper-not-cold-boot-trigger"),
        (_healthy_status(trigger="AtStartup", logon_type="Password"), "keeper-not-cold-boot-trigger"),
        (_healthy_status(cold_boot_verified=False), "cold-boot-unverified"),
        (_healthy_status(podman_socket_ready=False), "podman-socket-not-ready"),
        (_healthy_status(periphery_connected=False), "periphery-not-connected"),
        (_healthy_status(last_verified_at=0), "verification-timestamp-missing"),
        (_healthy_status(last_verified_at=NOW + 120), "verification-timestamp-in-future"),
        (_healthy_status(last_verified_at=NOW - 901), "verification-stale"),
    ],
)
def test_check_mdb_wsl_eligibility_fail_closed_matrix(
    payload: Any, expected_reason: str,
) -> None:
    verdict = check_mdb_wsl_eligibility("example-mdb2-wsl", payload, now=NOW, max_age_seconds=900)
    assert verdict.eligible is False
    assert verdict.reason_code == expected_reason
    assert expected_reason in verdict.blockers
