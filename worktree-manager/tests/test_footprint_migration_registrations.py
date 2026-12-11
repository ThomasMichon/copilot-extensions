"""Tests for footprint migrate OS autostart registration hold and alignment (#15967).

Every test runs in an isolated HOME with fake registration backends (never real
scheduled tasks, HKCU Run keys, or systemd user units).
"""
from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from _footprint_migration_fixtures import isolate_home, run, write
from test_footprint_migration_receivers import (
    DISPATCH,
    FakeFootprints,
    World,
    dispatch_profile,
)

from worktree_manager import footprint_migration as migration
from worktree_manager import footprint_migration_registration_backends as backends
from worktree_manager import footprint_migration_registrations as regs
from worktree_manager.footprint_migration_processes import ProcessInfo
from worktree_manager.footprint_migration_registration_backends import (
    RUN_VALUE,
    SYSTEMD_UNIT,
    TASK,
    Registration,
    RegistrationError,
)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return isolate_home(tmp_path, monkeypatch)


class FakeBackend:
    """In-memory registration backend for isolated unit and integration tests."""

    def __init__(self, items: Sequence[Registration] = ()) -> None:
        self.items: dict[str, Registration] = {item.key: item for item in items}
        self.events: list[tuple[str, str]] = []
        self.scan_error: Exception | None = None
        self.disable_errors: dict[str, Exception] = {}
        self.enable_errors: dict[str, Exception] = {}

    def add(self, item: Registration) -> None:
        self.items[item.key] = item

    def scan(self) -> list[Registration]:
        if self.scan_error is not None:
            raise self.scan_error
        return list(self.items.values())

    def capture(self, registration: Registration) -> dict[str, Any]:
        return {"captured": registration.key}

    def disable(self, registration: Registration, restore: Mapping[str, Any]) -> None:
        self.events.append(("disable", registration.key))
        if registration.key in self.disable_errors:
            raise self.disable_errors[registration.key]
        current = self.items[registration.key]
        self.items[registration.key] = Registration(
            current.kind, current.name, current.command, enabled=False, running=False,
        )

    def enable(self, registration: Registration, restore: Mapping[str, Any]) -> None:
        self.events.append(("enable", registration.key))
        if registration.key in self.enable_errors:
            raise self.enable_errors[registration.key]
        current = self.items[registration.key]
        self.items[registration.key] = Registration(
            current.kind, current.name, current.command, enabled=True, running=current.running,
        )


class FakeWinreg:
    """Minimal in-memory winreg stand-in for HKCU Run and StartupApproved."""

    HKEY_CURRENT_USER = 1
    KEY_READ = 1
    KEY_SET_VALUE = 2
    REG_BINARY = 3

    def __init__(self) -> None:
        self.keys: dict[str, dict[str, tuple[Any, int]]] = {}

    class _Handle:
        def __init__(self, store: dict[str, tuple[Any, int]]) -> None:
            self.store = store

        def __enter__(self) -> FakeWinreg._Handle:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    def OpenKey(self, _hive: int, path: str, _res: int, _access: int) -> FakeWinreg._Handle:
        if path not in self.keys:
            raise FileNotFoundError(path)
        return self._Handle(self.keys[path])

    def CreateKeyEx(self, _hive: int, path: str, _res: int, _access: int) -> FakeWinreg._Handle:
        return self._Handle(self.keys.setdefault(path, {}))

    def EnumValue(self, handle: FakeWinreg._Handle, index: int) -> tuple[str, Any, int]:
        items = list(handle.store.items())
        if index >= len(items):
            raise OSError("no more values")
        name, (data, kind) = items[index]
        return name, data, kind

    def SetValueEx(
        self, handle: FakeWinreg._Handle, name: str, _res: int, kind: int, data: Any,
    ) -> None:
        handle.store[name] = (data, kind)

    def DeleteValue(self, handle: FakeWinreg._Handle, name: str) -> None:
        if name not in handle.store:
            raise FileNotFoundError(name)
        del handle.store[name]


# -- Matcher ------------------------------------------------------------------


def test_matcher_classifies_legacy_new_mixed_and_excludes_ssh_carriers(home: Path) -> None:
    win = regs.Matcher(home, windows=True)
    posix = regs.Matcher(home, windows=False)

    m_task = win.match(r"pwsh.exe -File %USERPROFILE%\.agent-bridge\start-agent-bridge.ps1")
    assert m_task == regs.Match(regs.LEGACY, ("agent-bridge",))

    m_run = win.match(r"powershell.exe -File $env:USERPROFILE\.agent-dispatch\serve-service.ps1")
    assert m_run == regs.Match(regs.LEGACY, ("agent-dispatch",))

    m_new = win.match(rf'pwsh.exe -File "{home}\.copilot-extensions\apps\agent-bridge\start.ps1"')
    assert m_new == regs.Match(regs.NEW, ("agent-bridge",))

    m_mixed = win.match(
        r"cmd /c %USERPROFILE%\.agent-bridge\a.ps1 && %USERPROFILE%\.copilot-extensions\apps\agent-bridge\b.ps1",
    )
    assert m_mixed == regs.Match(regs.MIXED, ("agent-bridge",))

    m_systemd = posix.match("ExecStart=%h/.agent-vault/current/agent-vault start")
    assert m_systemd == regs.Match(regs.LEGACY, ("agent-vault",))

    m_tilde = posix.match("ExecStart=~/.agent-index/bin/serve")
    assert m_tilde == regs.Match(regs.LEGACY, ("agent-index",))

    # SSH carriers and unrelated paths are never matched.
    assert win.match(r"pwsh.exe -File %USERPROFILE%\.agent-ssh\carrier.ps1") is None
    assert posix.match("ExecStart=$HOME/.agent-ssh-service/run.sh") is None
    assert win.match(r"pwsh.exe -File %USERPROFILE%\.agent-bridge-extra\run.ps1") is None
    assert win.match(r"C:\Program Files\Other\app.exe") is None


# -- WindowsBackend -----------------------------------------------------------


def test_windows_backend_scans_and_toggles_tasks_and_run_values() -> None:
    winreg = FakeWinreg()
    winreg.keys[backends.RUN_KEY] = {
        "agent-dispatch": (r'pwsh.exe -File "%USERPROFILE%\.agent-dispatch\serve.ps1"', 1),
        "disabled-app": (r'pwsh.exe -File "%USERPROFILE%\.agent-vault\serve.ps1"', 1),
    }
    winreg.keys[backends.APPROVED_KEY] = {
        "disabled-app": (b"\x03" + b"\x00" * 11, winreg.REG_BINARY),
    }
    task_state = {"\\Agent Bridge": "Ready"}
    ps_calls: list[tuple[str, dict[str, str]]] = []

    def fake_ps(script: str, env: Mapping[str, str]) -> tuple[int, str, str]:
        ps_calls.append((script, dict(env)))
        if "Get-ScheduledTask" in script:
            payload = [{
                "path": "\\", "name": "Agent Bridge", "state": task_state["\\Agent Bridge"],
                "actions": [{"execute": "pwsh.exe",
                             "arguments": r"-File %USERPROFILE%\.agent-bridge\start.ps1",
                             "directory": ""}],
            }]
            return 0, json.dumps(payload), ""
        if "Disable-ScheduledTask" in script:
            task_state[f"{env['FM_TASK_PATH']}{env['FM_TASK_NAME']}"] = "Disabled"
            return 0, "", ""
        if "Enable-ScheduledTask" in script:
            task_state[f"{env['FM_TASK_PATH']}{env['FM_TASK_NAME']}"] = "Ready"
            return 0, "", ""
        return 1, "", "unexpected"

    backend = backends.WindowsBackend(powershell=fake_ps, registry=winreg)
    scanned = {item.key: item for item in backend.scan()}
    assert scanned["scheduled-task:\\Agent Bridge"].enabled is True
    assert scanned["run-value:agent-dispatch"].enabled is True
    assert scanned["run-value:disabled-app"].enabled is False

    # Disable and re-enable scheduled task.
    task = scanned["scheduled-task:\\Agent Bridge"]
    task_restore = backend.capture(task)
    backend.disable(task, task_restore)
    assert task_state["\\Agent Bridge"] == "Disabled"
    backend.enable(task, task_restore)
    assert task_state["\\Agent Bridge"] == "Ready"

    # Disable and re-enable Run value without deleting the Run entry.
    run_val = scanned["run-value:agent-dispatch"]
    run_restore = backend.capture(run_val)
    assert run_restore == {"approval": None}
    backend.disable(run_val, run_restore)
    assert "agent-dispatch" in winreg.keys[backends.RUN_KEY]
    assert {item.key: item for item in backend.scan()}["run-value:agent-dispatch"].enabled is False
    backend.enable(run_val, run_restore)
    assert {item.key: item for item in backend.scan()}["run-value:agent-dispatch"].enabled is True
    assert "agent-dispatch" not in winreg.keys[backends.APPROVED_KEY]


def test_windows_backend_task_access_denied_includes_schtasks_hint() -> None:
    def denied_ps(script: str, env: Mapping[str, str]) -> tuple[int, str, str]:
        return 1, "", "Access is denied."

    backend = backends.WindowsBackend(powershell=denied_ps, registry=FakeWinreg())
    task = Registration(TASK, "\\Agent Bridge", "pwsh.exe", enabled=True)
    with pytest.raises(RegistrationError, match=r"schtasks /Change /TN"):
        backend.disable(task, {})


# -- SystemdBackend -----------------------------------------------------------


def test_systemd_backend_scans_disables_and_enables_unit_and_timer(tmp_path: Path) -> None:
    unit_dir = tmp_path / "systemd-user"
    wants = unit_dir / "default.target.wants"
    wants.mkdir(parents=True)
    svc = write(
        unit_dir / "agent-bridge.service",
        "[Service]\nExecStart=%h/.agent-bridge/bin/agent-bridge start\n",
    )
    timer = write(
        unit_dir / "agent-logger.timer",
        "[Timer]\nOnCalendar=hourly\nUnit=agent-logger.service\n",
    )
    write(
        unit_dir / "agent-logger.service",
        "[Service]\nExecStart=%h/.agent-logger/bin/agent-logger sync\n",
    )
    try:
        os.symlink(str(svc), wants / "agent-bridge.service")
        os.symlink(str(timer), wants / "agent-logger.timer")
    except OSError as error:
        pytest.skip(f"symlinks unavailable on this host: {error}")

    calls: list[list[str]] = []
    active = {"agent-bridge.service": "active", "agent-logger.timer": "active",
              "agent-logger.service": "inactive"}

    def fake_systemctl(args: Sequence[str]) -> tuple[int, str]:
        calls.append(list(args))
        if args[0] == "is-active":
            return 0, "\n".join(active.get(name, "inactive") for name in args[1:]) + "\n"
        if args[0] == "stop":
            active[args[1]] = "inactive"
            return 0, ""
        if args[0] == "start":
            active[args[1]] = "active"
            return 0, ""
        return 0, ""

    backend = backends.SystemdBackend(unit_dir, systemctl=fake_systemctl)
    scanned = {item.key: item for item in backend.scan()}
    assert scanned["systemd-unit:agent-bridge.service"].enabled is True
    assert scanned["systemd-unit:agent-bridge.service"].running is True
    assert scanned["systemd-unit:agent-logger.timer"].enabled is True
    assert "agent-logger" in scanned["systemd-unit:agent-logger.timer"].command

    # Disable unlinks .wants symlink (keeps unit file) and stops active timer.
    timer_reg = scanned["systemd-unit:agent-logger.timer"]
    restore = backend.capture(timer_reg)
    backend.disable(timer_reg, restore)
    assert timer.exists()
    assert not (wants / "agent-logger.timer").exists()
    assert ["stop", "agent-logger.timer"] in calls

    # Enable restores symlink and restarts timer.
    backend.enable(timer_reg, restore)
    assert (wants / "agent-logger.timer").is_symlink()
    assert ["start", "agent-logger.timer"] in calls


def test_systemd_socket_service_key_and_oneshot_activating_substate(home: Path) -> None:
    unit_dir = home / ".config" / "systemd" / "user"
    write(
        unit_dir / "custom-bridge.socket",
        "[Socket]\nListenStream=%t/custom.sock\nService=legacy-worker.service\n",
    )
    write(
        unit_dir / "legacy-worker.service",
        f"[Service]\nExecStart={home.as_posix()}/.agent-bridge/bin/agent-bridge start\n",
    )
    write(
        unit_dir / "agent-logger.service",
        f"[Service]\nType=oneshot\nExecStart={home.as_posix()}/.agent-logger/bin/agent-logger sync\n",
    )
    write(
        unit_dir / "agent-dispatch.service",
        f"[Service]\nRestart=on-failure\n"
        f"ExecStart={home.as_posix()}/.agent-dispatch/bin/agent-dispatch serve\n",
    )
    active = {
        "custom-bridge.socket": "active",
        "legacy-worker.service": "inactive",
        "agent-logger.service": "activating",
        "agent-dispatch.service": "activating",
    }
    substates = {
        "agent-logger.service": "start",
        "agent-dispatch.service": "auto-restart",
    }
    calls: list[list[str]] = []

    def fake_systemctl(args: Sequence[str]) -> tuple[int, str]:
        calls.append(list(args))
        if args[0] == "is-active":
            return 0, "\n".join(active.get(name, "inactive") for name in args[1:]) + "\n"
        if args[:3] == ["show", "--property=SubState", "--value"]:
            return 0, "\n".join(substates.get(name, "dead") for name in args[3:]) + "\n"
        if args[0] == "stop":
            active[args[1]] = "inactive"
            return 0, ""
        return 0, ""

    backend = backends.SystemdBackend(unit_dir, systemctl=fake_systemctl)
    scanned = {item.key: item for item in backend.scan()}

    # Socket follows Service= (not Unit=) so it resolves legacy-worker.service's ExecStart.
    sock = scanned["systemd-unit:custom-bridge.socket"]
    assert "Service=legacy-worker.service" in sock.command
    assert ".agent-bridge" in sock.command
    assert sock.hold_active is True

    # Executing Type=oneshot (activating/start) must NOT be stopped by autostart hold.
    logger_svc = scanned["systemd-unit:agent-logger.service"]
    assert logger_svc.hold_active is False

    # Pending restart backoff (activating/auto-restart) IS stopped by autostart hold.
    dispatch_svc = scanned["systemd-unit:agent-dispatch.service"]
    assert dispatch_svc.hold_active is True

    manager = regs.Registrations(home, backend, windows=False)
    held = manager.hold("m-substate", regs.LEGACY)["held"]
    assert "systemd-unit:custom-bridge.socket" in held
    assert "systemd-unit:agent-dispatch.service" in held
    assert "systemd-unit:agent-logger.service" not in held
    assert ["stop", "custom-bridge.socket"] in calls
    assert ["stop", "agent-dispatch.service"] in calls
    assert ["stop", "agent-logger.service"] not in calls


# -- Registrations ledger -----------------------------------------------------


def test_hold_rolls_back_disabled_registrations_on_partial_failure(home: Path) -> None:
    first = Registration(TASK, "\\Agent Bridge", str(home / ".agent-bridge" / "start.ps1"), True)
    second = Registration(RUN_VALUE, "agent-dispatch", str(home / ".agent-dispatch" / "s.ps1"), True)
    backend = FakeBackend([first, second])
    backend.disable_errors[second.key] = RegistrationError("boom")
    manager = regs.Registrations(home, backend)

    with pytest.raises(RegistrationError, match="boom"):
        manager.hold("m1", regs.LEGACY)

    # First registration was re-enabled and ledger is clean.
    assert backend.items[first.key].enabled is True
    assert regs.read_ledger(home) == {}


def test_align_skips_changed_command_drops_missing_and_keeps_going(home: Path) -> None:
    r1 = Registration(TASK, "\\Bridge", str(home / ".agent-bridge" / "start.ps1"), True)
    r2 = Registration(RUN_VALUE, "dispatch", str(home / ".agent-dispatch" / "serve.ps1"), True)
    r3 = Registration(SYSTEMD_UNIT, "agent-vault.service", str(home / ".agent-vault" / "v"), True)
    backend = FakeBackend([r1, r2, r3])
    manager = regs.Registrations(home, backend)
    manager.hold("m1", regs.LEGACY)

    # Mutate r1's command, delete r2, fail enabling r3.
    backend.items[r1.key] = Registration(
        r1.kind, r1.name, str(home / ".agent-bridge" / "other.ps1"), False,
    )
    del backend.items[r2.key]
    backend.enable_errors[r3.key] = RegistrationError("still locked")

    result, errors = manager.align("m2", regs.LEGACY)
    assert result["changed"] == [r1.key]
    assert result["missing"] == [r2.key]
    assert len(errors) == 1 and r3.key in errors[0]
    ledger = regs.read_ledger(home)
    assert r1.key in ledger and r3.key in ledger and r2.key not in ledger


# -- End-to-end footprint migrate integration ---------------------------------


def _legacy_registrations(home: Path) -> FakeBackend:
    return FakeBackend([
        Registration(
            TASK, "\\Agent Bridge",
            str(home / ".agent-bridge" / "start-agent-bridge.ps1"),
            enabled=True, running=True,
        ),
        Registration(
            RUN_VALUE, "agent-dispatch",
            str(home / ".agent-dispatch" / "serve-service.ps1"),
            enabled=True, running=None,
        ),
        Registration(
            SYSTEMD_UNIT, "agent-vault.service",
            f"ExecStart={home}/.agent-vault/bin/agent-vault start",
            enabled=True, running=False,
        ),
        Registration(
            TASK, "\\Agent SSH",
            str(home / ".agent-ssh" / "carrier.ps1"),
            enabled=True, running=True,
        ),
        Registration(
            RUN_VALUE, "unrelated",
            r"C:\Program Files\Other\app.exe",
            enabled=True, running=None,
        ),
    ])


def test_plan_reports_matching_registrations_and_refuses_scan_error(home: Path) -> None:
    dispatch_profile(home)
    backend = _legacy_registrations(home)
    world = World(home)
    footprints = FakeFootprints(home, DISPATCH)
    steps = world.steps(footprints)
    steps.registrations = backend

    planned = run(migration.plan, home, steps, enumerator=world.enumerate)
    assert planned["ready"] is True, planned
    names = {item["name"] for item in planned["registrations"]}
    assert names == {"\\Agent Bridge", "agent-dispatch", "agent-vault.service"}
    assert "\\Agent SSH" not in names
    assert "unrelated" not in names

    backend.scan_error = RegistrationError("scheduler unavailable")
    broken = run(migration.plan, home, steps, enumerator=world.enumerate)
    assert broken["ready"] is False
    assert any(refusal["reason"] == "registration-scan-failed" for refusal in broken["refusals"])
    assert "scheduler unavailable" in broken["registrationScanError"]


def test_apply_holds_legacy_registrations_and_rollback_reenables_them(home: Path) -> None:
    dispatch_profile(home)
    backend = _legacy_registrations(home)
    world = World(home)
    world.start("agent-dispatch", "legacy")
    footprints = FakeFootprints(home, DISPATCH)
    steps = world.steps(footprints)
    steps.registrations = backend

    applied = run(migration.apply, home, steps, enumerator=world.enumerate)
    assert applied["outcome"] == "applied", applied

    # All three legacy migrated registrations are disabled & journaled; SSH + unrelated untouched.
    assert backend.items["scheduled-task:\\Agent Bridge"].enabled is False
    assert backend.items["run-value:agent-dispatch"].enabled is False
    assert backend.items["systemd-unit:agent-vault.service"].enabled is False
    assert backend.items["scheduled-task:\\Agent SSH"].enabled is True
    assert backend.items["run-value:unrelated"].enabled is True
    assert set(regs.read_ledger(home)) == {
        "scheduled-task:\\Agent Bridge",
        "run-value:agent-dispatch",
        "systemd-unit:agent-vault.service",
    }

    # Add a new-footprint registration before rollback to prove rollback disables it too.
    new_reg = Registration(
        TASK, "\\Agent Bridge New",
        str(home / ".copilot-extensions" / "apps" / "agent-bridge" / "start.ps1"),
        enabled=True, running=False,
    )
    backend.add(new_reg)

    rb_steps = world.steps(footprints)
    rb_steps.registrations = backend
    rolled = run(migration.rollback, home, rb_steps, enumerator=world.enumerate)
    assert rolled["outcome"] == "rolled-back", rolled

    # Legacy registrations are back; the new-footprint one is now held.
    assert backend.items["scheduled-task:\\Agent Bridge"].enabled is True
    assert backend.items["run-value:agent-dispatch"].enabled is True
    assert backend.items["systemd-unit:agent-vault.service"].enabled is True
    assert backend.items[new_reg.key].enabled is False
    assert set(regs.read_ledger(home)) == {new_reg.key}


def test_failed_switch_unswitch_and_resume_reenable_legacy_registrations(home: Path) -> None:
    dispatch_profile(home)
    backend = _legacy_registrations(home)
    world = World(home)
    world.start("agent-dispatch", "legacy")
    world.failures[("agent-dispatch", "_ensure-coordinator")] = 9
    footprints = FakeFootprints(home, DISPATCH)
    steps = world.steps(footprints)
    steps.registrations = backend

    failed = run(migration.apply, home, steps, enumerator=world.enumerate)
    assert failed["outcome"] == "failed", failed
    assert migration.read_selector(home) == "legacy"

    # Unswitch + resume restored legacy autostart.
    assert backend.items["scheduled-task:\\Agent Bridge"].enabled is True
    assert backend.items["run-value:agent-dispatch"].enabled is True
    assert backend.items["systemd-unit:agent-vault.service"].enabled is True
    assert regs.read_ledger(home) == {}


def test_pre_switch_drain_stop_resumes_held_legacy_registrations(home: Path) -> None:
    dispatch_profile(home)
    backend = _legacy_registrations(home)
    world = World(home)
    world.start("agent-dispatch", "legacy")
    # Unmanaged holder prevents drain from finishing, stopping before copy/switch.
    world.running["other"] = ProcessInfo(
        pid=99999, parent=1, exe=str(home / ".agent-dispatch" / "python.exe"),
        cmdline=f'"{home / ".agent-dispatch" / "python.exe"}" worker.py',
    )
    footprints = FakeFootprints(home, DISPATCH)
    steps = world.steps(footprints)
    steps.registrations = backend

    stopped = run(migration.apply, home, steps, enumerator=world.enumerate)
    assert stopped["outcome"] == "stopped-before-copy", stopped
    assert backend.items["scheduled-task:\\Agent Bridge"].enabled is True
    assert backend.items["run-value:agent-dispatch"].enabled is True
    assert backend.items["systemd-unit:agent-vault.service"].enabled is True
    assert regs.read_ledger(home) == {}


def test_failed_switch_keep_keeps_legacy_held_and_enables_incoming(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import footprint_migration_services as services

    dispatch_profile(home)
    backend = _legacy_registrations(home)
    new_reg = Registration(
        TASK, "\\Agent Bridge New",
        str(home / ".copilot-extensions" / "apps" / "agent-bridge" / "start.ps1"),
        enabled=True, running=False,
    )
    backend.add(new_reg)
    world = World(home)
    world.start("agent-dispatch", "legacy")
    # Incoming activates whole; first service start fails, then unswitch fails on
    # launcher restore so compensation falls into keep() on the incoming footprint.
    world.once[("agent-dispatch", "_ensure-coordinator")] = 4
    footprints = FakeFootprints(home, DISPATCH)
    steps = world.steps(footprints)
    steps.registrations = backend
    restore = services.restore
    tripped = False

    def locked_restore(
        target: Path, record: dict[str, Any], directory: Path,
    ) -> dict[str, Any]:
        nonlocal tripped
        if tripped:
            return dict(restore(target, record, directory))
        tripped = True
        raise PermissionError(13, "launcher in use")

    monkeypatch.setattr(services, "restore", locked_restore)
    kept = run(migration.apply, home, steps, enumerator=world.enumerate)
    assert kept["outcome"] == "failed", kept
    assert migration.read_selector(home) == "new"
    # Legacy registrations stay disabled; new-side registration is enabled.
    assert backend.items["scheduled-task:\\Agent Bridge"].enabled is False
    assert backend.items["run-value:agent-dispatch"].enabled is False
    assert backend.items[new_reg.key].enabled is True


def test_windows_backend_timeout_and_disabled_running_task(home: Path) -> None:
    def timed_out(_script: str, _env: Mapping[str, str]) -> tuple[int, str, str]:
        raise subprocess.TimeoutExpired(cmd="powershell", timeout=30)

    backend = backends.WindowsBackend(powershell=timed_out, registry=FakeWinreg())
    with pytest.raises(RegistrationError, match="listing scheduled tasks failed"):
        backend.scan()
    described = regs.Registrations(home, backend, windows=True).describe()
    assert "registrationScanError" in described

    tasks = [{
        "path": "\\", "name": "Agent Bridge", "state": "Running", "enabled": False,
        "actions": [{"execute": "powershell.exe", "arguments": str(home / ".agent-bridge")}],
    }]

    def fake_ps(_script: str, _env: Mapping[str, str]) -> tuple[int, str, str]:
        return 0, json.dumps(tasks), ""

    scanned = backends.WindowsBackend(powershell=fake_ps, registry=FakeWinreg()).scan()
    assert len(scanned) == 1
    assert scanned[0].enabled is False
    assert scanned[0].running is True


def test_systemd_backend_active_query_failure_raises_registration_error(home: Path) -> None:
    unit_dir = home / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True)
    write(unit_dir / "agent-logger.timer", "[Timer]\nOnBootSec=1m\n")

    def timed_out(_args: Sequence[str]) -> tuple[int, str]:
        raise subprocess.TimeoutExpired(cmd="systemctl", timeout=30)

    with pytest.raises(RegistrationError, match="is-active failed"):
        backends.SystemdBackend(unit_dir, systemctl=timed_out).scan()

    def truncated(_args: Sequence[str]) -> tuple[int, str]:
        return 1, ""

    with pytest.raises(RegistrationError, match="returned 0 states for 1 units"):
        backends.SystemdBackend(unit_dir, systemctl=truncated).scan()


def test_active_boot_disabled_systemd_timer_held_and_retried_after_start_failure(
    home: Path,
) -> None:
    unit_dir = home / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True)
    write(
        unit_dir / "agent-logger.service",
        f"[Service]\nExecStart={home.as_posix()}/.agent-logger/venv/bin/python\n",
    )
    write(unit_dir / "agent-logger.timer", "[Timer]\nOnBootSec=1m\nUnit=agent-logger.service\n")
    active = {"agent-logger.timer": True, "agent-logger.service": False}
    fail_start = {"once": True}
    calls: list[list[str]] = []

    def fake_systemctl(args: Sequence[str]) -> tuple[int, str]:
        calls.append(list(args))
        if args[0] == "is-active":
            return 0, "\n".join("active" if active.get(n) else "inactive" for n in args[1:])
        if args[0] == "stop":
            active[args[1]] = False
            return 0, ""
        if args[0] == "start":
            if fail_start["once"]:
                fail_start["once"] = False
                return 1, "transient start failure"
            active[args[1]] = True
            return 0, ""
        return 0, ""

    backend = backends.SystemdBackend(unit_dir, systemctl=fake_systemctl)
    controller = regs.Registrations(home, backend, windows=False)
    # Boot-disabled (no wants symlink) but active timer must still be held and stopped.
    held = controller.hold("m1", "legacy")
    assert held["held"] == ["systemd-unit:agent-logger.timer"]
    assert active["agent-logger.timer"] is False
    # First align tries to restart the timer and fails -> ledger entry must stay!
    _result, errors = controller.align("m1", "legacy")
    assert len(errors) == 1
    assert "systemd-unit:agent-logger.timer" in regs.read_ledger(home)
    # Second align retries because active obligation is still unmet -> succeeds and clears ledger.
    result2, errors2 = controller.align("m1", "legacy")
    assert errors2 == []
    assert result2["enabled"] == ["systemd-unit:agent-logger.timer"]
    assert active["agent-logger.timer"] is True
    assert regs.read_ledger(home) == {}
    # Boot enablement was NOT changed (no symlink created).
    assert not (unit_dir / "timers.target.wants").exists()


def test_pending_restart_systemd_service_held_stopped_and_restored(home: Path) -> None:
    """A .service in activating (Restart=on-failure / RestartSec) is stopped on hold and restored."""
    unit_dir = home / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True)
    write(
        unit_dir / "agent-dispatch.service",
        f"[Service]\nRestart=on-failure\nRestartSec=10\n"
        f"ExecStart={home.as_posix()}/.agent-dispatch/bin/agent-dispatch serve\n",
    )
    state = {"agent-dispatch.service": "activating"}
    calls: list[list[str]] = []

    def fake_systemctl(args: Sequence[str]) -> tuple[int, str]:
        calls.append(list(args))
        if args[0] == "is-active":
            return 0, "\n".join(state.get(n, "inactive") for n in args[1:])
        if args[:3] == ["show", "--property=SubState", "--value"]:
            return 0, "\n".join("auto-restart" for _ in args[3:])
        if args[0] == "stop":
            state[args[1]] = "inactive"
            return 0, ""
        if args[0] == "start":
            state[args[1]] = "active"
            return 0, ""
        return 0, ""

    backend = backends.SystemdBackend(unit_dir, systemctl=fake_systemctl)
    controller = regs.Registrations(home, backend, windows=False)
    held = controller.hold("m1", "legacy")
    assert held["held"] == ["systemd-unit:agent-dispatch.service"]
    assert ["stop", "agent-dispatch.service"] in calls
    assert state["agent-dispatch.service"] == "inactive"

    restored, errors = controller.align("m1", "legacy")
    assert errors == []
    assert restored["enabled"] == ["systemd-unit:agent-dispatch.service"]
    assert ["start", "agent-dispatch.service"] in calls
    assert state["agent-dispatch.service"] == "active"
    assert regs.read_ledger(home) == {}


def test_e25_plan_refuses_unmodifiable_enabled_windows_tasks_upfront(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E25: --plan refuses enabled admin-owned/Highest scheduled tasks with exact schtasks commands."""
    dispatch_profile(home)
    world = World(home)
    footprints = FakeFootprints(tmp_path / "fp", DISPATCH)
    bridge_cmd = rf'pwsh.exe -File "{home}\.agent-bridge\start.ps1"'
    dispatch_cmd = rf'pwsh.exe -File "{home}\.agent-dispatch\serve.ps1"'
    codespaces_cmd = rf'pwsh.exe -File "{home}\.agent-codespaces\owner.ps1"'
    ssh_cmd = rf'pwsh.exe -File "{home}\.agent-ssh\carrier.ps1"'
    backend = FakeBackend([
        Registration(
            TASK, r"\Agent Bridge", bridge_cmd, enabled=True,
            modifiable=False, unmodifiable_reason="requires-elevation",
        ),
        Registration(
            TASK, r"\Agent Dispatch", dispatch_cmd, enabled=True,
            modifiable=False, unmodifiable_reason="requires-elevation",
        ),
        # Already disabled by hand -> must NOT block plan!
        Registration(
            TASK, r"\Agent Codespaces", codespaces_cmd, enabled=False,
            modifiable=False, unmodifiable_reason="requires-elevation",
        ),
        # SSH carrier -> excluded by matcher, must NOT block plan!
        Registration(
            TASK, r"\Agent SSH", ssh_cmd, enabled=True,
            modifiable=False, unmodifiable_reason="requires-elevation",
        ),
    ])
    steps = world.steps(footprints)
    steps.registrations = backend
    real_matcher = regs.Matcher
    monkeypatch.setattr(regs, "Matcher", lambda h, **_kw: real_matcher(h, windows=True))

    planned = run(migration.plan, home, steps, enumerator=world.enumerate)
    assert planned["ready"] is False
    refusals = [r for r in planned["refusals"] if r["reason"] == "registration-access-denied"]
    assert len(refusals) == 1
    refusal = refusals[0]
    assert refusal["step"] == "quiesce"
    assert refusal["registrations"] == [r"\Agent Bridge", r"\Agent Dispatch"]
    assert refusal["commands"] == [
        r'schtasks /Change /TN "\Agent Bridge" /DISABLE',
        r'schtasks /Change /TN "\Agent Dispatch" /DISABLE',
    ]
    assert r'schtasks /Change /TN "\Agent Bridge" /DISABLE' in refusal["detail"]
    assert r'schtasks /Change /TN "\Agent Dispatch" /DISABLE' in refusal["detail"]
    assert backend.events == []  # strictly read-only

    # After operator disables both tasks from an elevated prompt, plan becomes ready.
    backend.items[f"{TASK}:\\Agent Bridge"] = Registration(
        TASK, r"\Agent Bridge", bridge_cmd, enabled=False,
        modifiable=False, unmodifiable_reason="requires-elevation",
    )
    backend.items[f"{TASK}:\\Agent Dispatch"] = Registration(
        TASK, r"\Agent Dispatch", dispatch_cmd, enabled=False,
        modifiable=False, unmodifiable_reason="requires-elevation",
    )
    planned_after = run(migration.plan, home, steps, enumerator=world.enumerate)
    assert planned_after["ready"] is True, planned_after

    # Rollback preflight: a held unmodifiable task with unchanged command refuses switch with
    # elevated-retry guidance (no /ENABLE command); a reconfigured task is skipped like align().
    held_ledger = {
        f"{TASK}:\\Agent Bridge": {
            "kind": TASK, "name": r"\Agent Bridge", "command": bridge_cmd,
            "apps": ["agent-bridge"], "side": "legacy", "restoreOn": "legacy",
            "restore": {}, "heldBy": "m-prev",
        },
        f"{TASK}:\\Agent Dispatch": {
            "kind": TASK, "name": r"\Agent Dispatch", "command": dispatch_cmd + " --old-arg",
            "apps": ["agent-dispatch"], "side": "legacy", "restoreOn": "legacy",
            "restore": {}, "heldBy": "m-prev",
        },
    }
    regs._write_ledger(home, held_ledger)
    rb_refusals = regs.Registrations(home, backend, windows=True).preflight_refusals("legacy")
    assert len(rb_refusals) == 1
    assert rb_refusals[0]["step"] == "switch"
    assert rb_refusals[0]["reason"] == "registration-access-denied"
    assert rb_refusals[0]["registrations"] == [r"\Agent Bridge"]
    assert "commands" not in rb_refusals[0]
    assert "/ENABLE" not in rb_refusals[0]["detail"]
    assert "elevated prompt" in rb_refusals[0]["detail"]


def test_e25_windows_backend_parses_modifiable_fields_from_task_json(home: Path) -> None:
    """WindowsBackend._tasks() propagates modifiable/unmodifiableReason while staying compatible with minimal JSON."""
    payload = [
        {
            "path": "\\", "name": "Agent Bridge", "state": "Ready", "enabled": True,
            "modifiable": False, "unmodifiableReason": "requires-elevation",
            "actions": [{"execute": "pwsh.exe", "arguments": str(home / ".agent-bridge")}],
        },
        {
            "path": "\\", "name": "Agent Dispatch", "state": "Ready", "enabled": True,
            "modifiable": True, "unmodifiableReason": None,
            "actions": [{"execute": "pwsh.exe", "arguments": str(home / ".agent-dispatch")}],
        },
        {
            "path": "\\", "name": "Legacy Mock", "state": "Ready", "enabled": True,
            "actions": [{"execute": "pwsh.exe", "arguments": str(home / ".agent-index")}],
        },
    ]
    backend = backends.WindowsBackend(
        powershell=lambda _s, _e: (0, json.dumps(payload), ""),
        registry=FakeWinreg(),
    )
    found = {item.name: item for item in backend.scan()}
    assert found[r"\Agent Bridge"].modifiable is False
    assert found[r"\Agent Bridge"].unmodifiable_reason == "requires-elevation"
    assert found[r"\Agent Dispatch"].modifiable is True
    assert found[r"\Agent Dispatch"].unmodifiable_reason is None
    assert found[r"\Legacy Mock"].modifiable is None
    assert found[r"\Legacy Mock"].unmodifiable_reason is None



def test_active_bridge_systemd_service_suspends_autostart_without_stopping_live_service(
    home: Path,
) -> None:
    """Holding an active agent-bridge.service unlinks .wants/ but never calls systemctl stop."""
    unit_dir = home / ".config" / "systemd" / "user"
    wants = unit_dir / "default.target.wants"
    wants.mkdir(parents=True)
    svc = write(
        unit_dir / "agent-bridge.service",
        f"[Service]\nExecStart={home.as_posix()}/.agent-bridge/bin/agent-bridge start\n",
    )
    try:
        os.symlink(str(svc), wants / "agent-bridge.service")
    except OSError as error:
        pytest.skip(f"symlinks unavailable on this host: {error}")

    state = {"agent-bridge.service": "active"}
    calls: list[list[str]] = []

    def fake_systemctl(args: Sequence[str]) -> tuple[int, str]:
        calls.append(list(args))
        if args[0] == "is-active":
            return 0, "\n".join(state.get(n, "inactive") for n in args[1:])
        if args[0] == "stop":
            state[args[1]] = "inactive"
            return 0, ""
        if args[0] == "start":
            state[args[1]] = "active"
            return 0, ""
        return 0, ""

    backend = backends.SystemdBackend(unit_dir, systemctl=fake_systemctl)
    controller = regs.Registrations(home, backend, windows=False)
    held = controller.hold("m1", "legacy")
    assert held["held"] == ["systemd-unit:agent-bridge.service"]
    assert not (wants / "agent-bridge.service").exists()
    assert ["stop", "agent-bridge.service"] not in calls
    assert state["agent-bridge.service"] == "active"

    restored, errors = controller.align("m1", "legacy")
    assert errors == []
    assert restored["enabled"] == ["systemd-unit:agent-bridge.service"]
    assert (wants / "agent-bridge.service").is_symlink()
    assert ["start", "agent-bridge.service"] not in calls
    assert regs.read_ledger(home) == {}


