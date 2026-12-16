"""Tests for UAC-free Session-0 supervisor retirement and per-machine S4U policy."""

from __future__ import annotations

from collections.abc import Iterable
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_dispatch import supervisor_processes
from agent_dispatch.supervisor import Supervisor
from agent_dispatch.supervisor_processes import (
    WindowsProcess,
    retire_windows_supervisor_generations,
)
from agent_dispatch.supervisor_retire_signal import (
    clear_retire_request,
    is_retire_requested,
    request_graceful_retirement,
    retire_signal_path,
    write_retire_request,
)
from agent_dispatch.supervisor_source import wait_or_handoff


def test_retire_signal_round_trip_and_expiry(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    birth = "windows:134000000000000001"
    assert is_retire_requested(run_dir, pid=4242, expected_birth=birth) is False

    # Birthless requests are refused so a recycled PID can never be targeted.
    assert write_retire_request(run_dir, 4242, target_birth="", reason="update") is None

    written = write_retire_request(
        run_dir, 4242, target_birth=birth, reason="update", now=1000.0
    )
    assert written == retire_signal_path(run_dir, 4242)
    assert is_retire_requested(run_dir, pid=4242, expected_birth=birth, now=1010.0) is True
    assert is_retire_requested(run_dir, pid=9999, expected_birth=birth, now=1010.0) is False

    # Stale requests expire and self-clean so recycled PIDs are never wedged.
    assert (
        is_retire_requested(
            run_dir, pid=4242, expected_birth=birth, now=5000.0, max_age_s=60.0
        )
        is False
    )
    assert not retire_signal_path(run_dir, 4242).exists()

    # A forged birthless file on disk is rejected and cleared.
    retire_signal_path(run_dir, 4242).write_text(
        json.dumps(
            {
                "schema": "agent-dispatch.supervisor-retire",
                "version": 1,
                "pid": 4242,
                "requested_at": 1000.0,
            }
        ),
        encoding="utf-8",
    )
    assert is_retire_requested(run_dir, pid=4242, expected_birth=birth, now=1005.0) is False
    assert not retire_signal_path(run_dir, 4242).exists()

    write_retire_request(run_dir, 4242, target_birth=birth, reason="update", now=1000.0)
    clear_retire_request(run_dir, 4242)
    assert not retire_signal_path(run_dir, 4242).exists()


def test_retire_signal_rejects_mismatched_birth_on_reused_pid(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    write_retire_request(
        run_dir,
        4242,
        target_birth="windows:134000000000000001",
        reason="update",
        now=1000.0,
    )
    assert (
        is_retire_requested(
            run_dir,
            pid=4242,
            expected_birth="windows:134000000000000001",
            now=1005.0,
        )
        is True
    )
    # A replacement supervisor reusing PID 4242 has a different birth identity
    # and must ignore and clear the stale sentinel rather than exiting.
    assert (
        is_retire_requested(
            run_dir,
            pid=4242,
            expected_birth="windows:134000000000099999",
            now=1005.0,
        )
        is False
    )
    assert not retire_signal_path(run_dir, 4242).exists()


def test_request_graceful_retirement_cleans_up_exited_and_timed_out_sentinels(
    tmp_path: Path,
) -> None:
    run_dir = tmp_path / "run"
    alive_state = {5001: 2, 5002: 999}
    now = [0.0]

    def _is_alive(pid: int) -> bool:
        alive_state[pid] -= 1
        return alive_state[pid] > 0

    def _monotonic() -> float:
        return now[0]

    def _sleep(dt: float) -> None:
        now[0] += dt

    exited = request_graceful_retirement(
        run_dir,
        [5001, 5002, 5003],
        is_alive=_is_alive,
        target_births={
            5001: "windows:134000000000000001",
            5002: "windows:134000000000000002",
        },
        timeout_s=0.5,
        poll_s=0.1,
        monotonic=_monotonic,
        sleep=_sleep,
    )
    assert exited == {5001}
    assert not retire_signal_path(run_dir, 5001).exists()
    assert not retire_signal_path(run_dir, 5002).exists()
    # 5003 had no captured birth identity so no sentinel was ever written.
    assert not retire_signal_path(run_dir, 5003).exists()


def test_retire_prefers_graceful_sentinel_before_terminate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_dir = tmp_path / "dispatch"
    install_dir.mkdir()
    py = str(install_dir / "versions" / "1.0.0" / "Scripts" / "python.exe")
    proc_a = WindowsProcess(pid=7001, parent_pid=100, executable=py, command_line=f'"{py}" -m agent_dispatch supervise')
    proc_b = WindowsProcess(pid=7002, parent_pid=100, executable=py, command_line=f'"{py}" -m agent_dispatch supervise')

    remaining = [proc_a, proc_b]
    terminated: list[int] = []

    monkeypatch.setattr(supervisor_processes, "_registered_supervisor_roots", lambda _p, _r: set())

    def _list() -> list[WindowsProcess]:
        return list(remaining)

    def _graceful(_run_dir: Path, pids: Iterable[int]) -> set[int]:
        assert set(pids) == {7001, 7002}
        remaining[:] = [p for p in remaining if p.pid != 7001]
        return {7001}

    def _terminate(pid: int) -> bool:
        terminated.append(pid)
        remaining[:] = [p for p in remaining if p.pid != pid]
        return True

    result = retire_windows_supervisor_generations(
        install_dir,
        list_processes=_list,
        graceful_retire=_graceful,
        terminate=_terminate,
        platform_name="nt",
        run_dir=install_dir / "run",
    )
    assert result.ok
    assert set(result.retired) == {7001, 7002}
    # 7001 self-exited via sentinel and never needed cross-session TerminateProcess.
    assert terminated == [7002]


def test_registered_supervisor_roots_discovers_opaque_session0_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_dir = tmp_path / "dispatch"
    install_dir.mkdir()

    import agent_procutil._daemon_instance_identity as identity_mod
    import agent_procutil._daemon_instance_io as io_mod
    import agent_procutil.daemon_instances as inst_mod

    monkeypatch.setattr(io_mod, "expanded_path", lambda p: Path(p))
    monkeypatch.setattr(identity_mod, "path_identity", lambda _p: ("dev1", "ino1"))
    monkeypatch.setattr(identity_mod, "identity_state", lambda _pid, _birth: "matching")
    monkeypatch.setattr(
        inst_mod,
        "inspect_instances",
        lambda: [
            {
                "pid": "9101",
                "service": "agent-dispatch-supervisor",
                "purpose": "production",
                "lifecycle": "resident",
                "state": "running",
                "protected": "0",
                "runtime_root": str(install_dir),
                "runtime_device": "dev1",
                "runtime_inode": "ino1",
                "birth": "windows:134000000000000000",
            }
        ],
    )

    opaque = WindowsProcess(pid=9101, parent_pid=9000, executable="", command_line="", start_time="")
    roots = supervisor_processes._registered_supervisor_roots([opaque], install_dir)
    assert roots == {9101}


def test_opaque_coordinator_is_excluded_from_supervisor_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_dir = tmp_path / "dispatch"
    install_dir.mkdir()

    import agent_procutil._daemon_instance_identity as identity_mod
    import agent_procutil._daemon_instance_io as io_mod
    import agent_procutil.daemon_instances as inst_mod

    monkeypatch.setattr(io_mod, "expanded_path", lambda p: Path(p))
    monkeypatch.setattr(identity_mod, "path_identity", lambda _p: ("dev1", "ino1"))
    monkeypatch.setattr(identity_mod, "identity_state", lambda _pid, _birth: "matching")
    monkeypatch.setattr(
        inst_mod,
        "inspect_instances",
        lambda: [
            {
                "pid": "9201",
                "service": "agent-dispatch",
                "display": "agent_dispatch serve",
                "purpose": "production",
                "lifecycle": "resident",
                "state": "running",
                "protected": "0",
                "runtime_root": str(install_dir),
                "runtime_device": "dev1",
                "runtime_inode": "ino1",
                "birth": "windows:134000000000000000",
            },
            {
                "pid": "9202",
                "service": "agent-dispatch",
                "display": "agent_dispatch supervise serve",
                "purpose": "production",
                "lifecycle": "resident",
                "state": "running",
                "protected": "0",
                "runtime_root": str(install_dir),
                "runtime_device": "dev1",
                "runtime_inode": "ino1",
                "birth": "windows:134000000000000009",
            },
        ],
    )

    opaque_coord = WindowsProcess(
        pid=9201, parent_pid=9000, executable="", command_line="", start_time=""
    )
    opaque_legacy_sup = WindowsProcess(
        pid=9202, parent_pid=9000, executable="", command_line="", start_time=""
    )
    verified, _, coop = supervisor_processes._discover_registered_supervisors(
        [opaque_coord, opaque_legacy_sup], install_dir
    )
    assert verified == {9202}
    assert coop == {}


def test_unverified_opaque_supervisor_uses_cooperative_sentinel_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_dir = tmp_path / "dispatch"
    install_dir.mkdir()

    import agent_procutil._daemon_instance_identity as identity_mod
    import agent_procutil._daemon_instance_io as io_mod
    import agent_procutil.daemon_instances as inst_mod

    monkeypatch.setattr(io_mod, "expanded_path", lambda p: Path(p))
    monkeypatch.setattr(identity_mod, "path_identity", lambda _p: ("dev1", "ino1"))
    monkeypatch.setattr(identity_mod, "identity_state", lambda _pid, _birth: "unavailable")
    monkeypatch.setattr(
        inst_mod,
        "inspect_instances",
        lambda: [
            {
                "pid": "9301",
                "service": "agent-dispatch-supervisor",
                "purpose": "production",
                "lifecycle": "resident",
                "state": "running",
                "protected": "0",
                "runtime_root": str(install_dir),
                "runtime_device": "dev1",
                "runtime_inode": "ino1",
                "birth": "windows:134000000000000055",
            }
        ],
    )

    opaque = WindowsProcess(
        pid=9301, parent_pid=9000, executable="", command_line="", start_time=""
    )
    terminated: list[int] = []
    sent_to: list[int] = []

    def _graceful(_run_dir: Path, pids: Iterable[int]) -> set[int]:
        sent_to.extend(pids)
        return set()  # simulate timeout; must NOT escalate to forceful terminate

    def _record_terminate(pid: int) -> bool:
        terminated.append(pid)
        return True

    result = retire_windows_supervisor_generations(
        install_dir,
        list_processes=lambda: [opaque],
        graceful_retire=_graceful,
        terminate=_record_terminate,
        platform_name="nt",
        run_dir=install_dir / "run",
    )
    assert sent_to == [9301]
    assert terminated == []
    assert not result.ok
    assert any("unverified opaque pid=9301" in err for err in result.errors)


def test_event_backed_wait_exits_on_retirement_without_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    monkeypatch.setenv("AGENT_DISPATCH_RUN_DIR", str(run_dir))
    from agent_dispatch import supervisor_retire_signal

    birth = "windows:134000000000000111"
    monkeypatch.setattr(supervisor_retire_signal, "_current_birth_identity", lambda _pid: birth)

    waits: list[float] = []

    class _FakeWake:
        def wait(self, timeout: float) -> bool:
            waits.append(timeout)
            if len(waits) == 1:
                write_retire_request(run_dir, os.getpid(), target_birth=birth, reason="update")
            return False

    sup = Supervisor.__new__(Supervisor)
    sup.event_wake = _FakeWake()  # type: ignore[assignment]
    with pytest.raises(KeyboardInterrupt, match="retirement requested"):
        sup.wait_for_turn_end(30.0)
    assert waits == [1.0]
    clear_retire_request(run_dir, os.getpid())


def test_wait_or_handoff_honors_retirement_when_self_update_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    monkeypatch.setenv("AGENT_DISPATCH_RUN_DIR", str(run_dir))
    from agent_dispatch import supervisor_retire_signal

    birth = "windows:134000000000000222"
    monkeypatch.setattr(supervisor_retire_signal, "_current_birth_identity", lambda _pid: birth)

    sleeps: list[float] = []

    def _sleep(step: float) -> None:
        sleeps.append(step)
        if len(sleeps) == 1:
            write_retire_request(run_dir, os.getpid(), target_birth=birth, reason="update")

    fake_daemon = SimpleNamespace(
        _source_handoff=None,
        self_update_enabled=False,
        _managed_uncertain=False,
        sleep=_sleep,
    )
    with pytest.raises(KeyboardInterrupt, match="retirement requested"):
        wait_or_handoff(fake_daemon, 30.0)
    assert len(sleeps) == 1
    assert sleeps[0] <= 1.0
    clear_retire_request(run_dir, os.getpid())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell scheduling helper test")
def test_windows_scheduling_reads_per_machine_s4u_policy(tmp_path: Path) -> None:
    script_path = (
        Path(__file__).resolve().parents[1] / "src" / "agent_dispatch" / "windows-scheduling.ps1"
    )
    policy_file = tmp_path / "windows-task-policy.json"

    def _run(env_path: Path | None) -> subprocess.CompletedProcess[str]:
        ps = (
            f". '{script_path}'; "
            "$v = Get-DispatchWindowsTaskLogonType; "
            "if ($null -eq $v) { Write-Output 'NULL' } else { Write-Output $v }"
        )
        env = dict(**{"COPILOT_EXTENSIONS_WINDOWS_TASK_POLICY": str(env_path) if env_path else ""})
        return subprocess.run(
            ["powershell", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True,
            text=True,
            env={**__import__("os").environ, **env},
            check=False,
        )

    absent = _run(tmp_path / "missing.json")
    assert absent.returncode == 0
    assert absent.stdout.strip() == "NULL"

    policy_file.write_text(
        json.dumps(
            {
                "schema": "copilot-extensions.windows-task-policy",
                "version": 1,
                "logon_type": "s4u",
            }
        ),
        encoding="utf-8",
    )
    s4u = _run(policy_file)
    assert s4u.returncode == 0
    assert s4u.stdout.strip() == "S4U"

    policy_file.write_text(
        json.dumps(
            {
                "schema": "copilot-extensions.windows-task-policy",
                "version": 1,
                "logon_type": "interactive",
            }
        ),
        encoding="utf-8",
    )
    interactive = _run(policy_file)
    assert interactive.returncode == 0
    assert interactive.stdout.strip() == "Interactive"
