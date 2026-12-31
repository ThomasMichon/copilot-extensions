"""Fixture-only tests for read-only Windows new-footprint autostart verification."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

import pytest

from worktree_manager import footprint_convergence as convergence
from worktree_manager import footprint_migration_registration_backends as backends
from worktree_manager import footprint_migration_registrations as regs
from worktree_manager import footprint_windows_autostart as win_auto
from worktree_manager import windows_logon_startup as logon


class FakeWinreg:
    """In-memory HKCU registry double supporting exact error injection."""

    HKEY_CURRENT_USER = 1
    KEY_READ = 1
    KEY_SET_VALUE = 2
    REG_SZ = 1
    REG_BINARY = 3

    def __init__(self) -> None:
        self.keys: dict[str, dict[str, tuple[Any, int]]] = {}
        self.open_errors: dict[str, Exception] = {}
        self.enum_errors: dict[str, Exception] = {}
        self.writes = 0

    class _Handle:
        def __init__(self, path: str, store: dict[str, tuple[Any, int]]) -> None:
            self.path = path
            self.store = store

        def __enter__(self) -> FakeWinreg._Handle:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    def OpenKey(self, _hive: int, path: str, _res: int, _access: int) -> FakeWinreg._Handle:
        if path in self.open_errors:
            raise self.open_errors[path]
        if path not in self.keys:
            raise FileNotFoundError(path)
        return self._Handle(path, self.keys[path])

    def CreateKeyEx(self, _hive: int, path: str, _res: int, _access: int) -> FakeWinreg._Handle:
        self.writes += 1
        return self._Handle(path, self.keys.setdefault(path, {}))

    def EnumValue(self, handle: FakeWinreg._Handle, index: int) -> tuple[str, Any, int]:
        if handle.path in self.enum_errors:
            raise self.enum_errors[handle.path]
        items = list(handle.store.items())
        if index >= len(items):
            raise OSError("no more values")
        name, (data, kind) = items[index]
        return name, data, kind

    def SetValueEx(
        self, handle: FakeWinreg._Handle, name: str, _res: int, kind: int, data: Any,
    ) -> None:
        self.writes += 1
        handle.store[name] = (data, kind)


class FakeTasks:
    """In-memory Scheduled Task query double with optional failure injection."""

    def __init__(
        self,
        tasks: list[dict[str, Any]] | None = None,
        *,
        returncode: int = 0,
        stderr: str = "",
    ) -> None:
        self.tasks = list(tasks or [])
        self.returncode = returncode
        self.stderr = stderr
        self.mutations = 0

    def __call__(self, script: str, _env: Any) -> tuple[int, str, str]:
        if "Get-ScheduledTask" in script:
            return self.returncode, json.dumps(self.tasks), self.stderr
        self.mutations += 1
        return 1, "", "unexpected mutation"


def _setup_slot(
    app_root: Path,
    version: str,
    *,
    write_current: bool = True,
    write_lkg: bool = True,
    write_complete: bool = True,
    write_receipt: bool = True,
    write_python: bool = True,
) -> Path:
    slot = app_root / "versions" / version
    py = slot / ".venv" / "Scripts" / "python.exe"
    py.parent.mkdir(parents=True, exist_ok=True)
    if write_python:
        py.write_bytes(b"fake-python")
    if write_complete:
        (slot / ".install-complete.json").write_text(
            json.dumps({"version": version, "completed_at": "2026-12-30T00:00:00Z", "pid": 1}),
            encoding="utf-8",
        )
    if write_receipt:
        (slot / "install-success.json").write_text(
            json.dumps({"state": "installed", "version": version}, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    if write_current:
        (app_root / "current-version").write_text(version + "\n", encoding="utf-8")
    if write_lkg:
        (app_root / "last-known-good").write_text(version + "\n", encoding="utf-8")
    return slot


def _setup_new_home(tmp_path: Path) -> tuple[Path, FakeWinreg]:
    home = tmp_path / "u"
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    reg = FakeWinreg()
    run_store = reg.keys.setdefault(backends.RUN_KEY, {})
    for spec in logon.RESIDENT_SERVICES:
        app_root = suite / "apps" / spec.app
        _setup_slot(app_root, "0.25.25-dev1")
        script = app_root / logon.LOGON_SCRIPT_NAME
        script.write_bytes(logon.render_logon_script(spec).encode("utf-8"))
        cmd = (
            "conhost.exe --headless powershell.exe -NoProfile -ExecutionPolicy Bypass "
            f'-WindowStyle Hidden -File "{script}"'
        )
        run_store[spec.run_name] = (cmd, FakeWinreg.REG_SZ)
    return home, reg


def _by_app(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["application"]: row for row in report["applications"]}


def test_verified_new_footprint_supersedes_disabled_legacy_bridge_task(tmp_path: Path) -> None:
    home, reg = _setup_new_home(tmp_path)
    legacy_cmd = f'powershell.exe -File "{home}\\.agent-bridge\\start-agent-bridge.ps1"'
    tasks = FakeTasks([
        {
            "path": "\\", "name": "Agent Bridge", "state": "Disabled", "enabled": False,
            "actions": [{"execute": "powershell.exe", "arguments": f'-File "{home}\\.agent-bridge\\start-agent-bridge.ps1"'}],
        },
        {
            "path": "\\", "name": "Agent Vault", "state": "Disabled", "enabled": False,
            "actions": [{"execute": "powershell.exe", "arguments": f'-File "{home}\\.agent-vault\\start-agent-vault.ps1"'}],
        },
    ])
    # Ledger holds Agent Bridge exactly, while Agent Vault was disabled outside the ledger.
    regs._write_ledger(home, {
        "scheduled-task:\\Agent Bridge": {
            "kind": backends.TASK,
            "name": "\\Agent Bridge",
            "command": legacy_cmd,
            "apps": ["agent-bridge"],
            "side": regs.LEGACY,
            "restoreOn": regs.LEGACY,
            "restore": {},
            "heldBy": "mig-1",
        },
    })
    backend = backends.WindowsBackend(powershell=tasks, registry=reg)
    report = win_auto.inspect(home, backend=backend, enforce_length_limit=False)

    assert report["mode"] == "read-only"
    assert report["scope"] == "relaunch-selection-only"
    assert report["live_serving_inspected"] is False
    assert report["state"] == "verified"
    assert reg.writes == 0 and tasks.mutations == 0

    apps = _by_app(report)
    bridge = apps["agent-bridge"]
    assert bridge["relaunch_selection"] == "verified"
    assert bridge["authoritative_launcher"]["value_name"] == "copilot-extensions-agent-bridge"
    assert bridge["authoritative_launcher"]["enabled"] is True
    assert bridge["authoritative_launcher"]["script_state"] == "matches-canonical"
    assert bridge["slot"]["state"] == "complete"
    assert bridge["slot"]["effective_selector"] == "current-version"
    assert bridge["slot"]["bridge_callback_admits"] is True
    assert bridge["slot"]["current_version"]["install_success_matches"] is True
    assert bridge["legacy_registrations"] == [{
        "kind": backends.TASK,
        "name": "\\Agent Bridge",
        "enabled": False,
        "side": regs.LEGACY,
        "state": "disabled-superseded",
        "ledger_provenance": "migration-held",
        "held_in_ledger": True,
        "proves_new_relaunch": False,
    }]
    # Unledgered disabled task is never mislabeled as migration-held.
    vault_leg = apps["agent-vault"]["legacy_registrations"][0]
    assert vault_leg["state"] == "disabled-superseded"
    assert vault_leg["ledger_provenance"] == "unledgered-disabled"
    assert vault_leg["held_in_ledger"] is False


def test_enabled_legacy_bridge_task_reports_legacy_conflict(tmp_path: Path) -> None:
    home, reg = _setup_new_home(tmp_path)
    tasks = FakeTasks([
        {
            "path": "\\", "name": "Agent Bridge", "state": "Ready", "enabled": True,
            "actions": [{"execute": "powershell.exe", "arguments": f'-File "{home}\\.agent-bridge\\start-agent-bridge.ps1"'}],
        },
    ])
    report = win_auto.inspect(
        home, backend=backends.WindowsBackend(powershell=tasks, registry=reg),
        enforce_length_limit=False,
    )
    assert report["state"] == "attention-needed"
    bridge = _by_app(report)["agent-bridge"]
    assert bridge["relaunch_selection"] == "legacy-conflict"
    assert bridge["legacy_registrations"][0]["state"] == "active-conflict"


def test_case_insensitive_operator_disable_and_malformed_approval_fail_closed(tmp_path: Path) -> None:
    home, reg = _setup_new_home(tmp_path)
    # Operator disabled Bridge in Task Manager using different casing in StartupApproved.
    reg.keys[backends.APPROVED_KEY] = {
        "COPILOT-EXTENSIONS-AGENT-BRIDGE": (b"\x03" + b"\x00" * 11, FakeWinreg.REG_BINARY),
        # Malformed StartupApproved data for Dispatch must fail closed to unknown, never enabled.
        "copilot-extensions-agent-dispatch": (b"\x04\x00", FakeWinreg.REG_BINARY),
    }
    report = win_auto.inspect(
        home, backend=backends.WindowsBackend(powershell=FakeTasks(), registry=reg),
        enforce_length_limit=False,
    )
    apps = _by_app(report)
    assert apps["agent-bridge"]["relaunch_selection"] == "disabled-by-operator"
    assert apps["agent-bridge"]["authoritative_launcher"]["enabled"] is False
    assert apps["agent-dispatch"]["relaunch_selection"] == "unknown"
    assert apps["agent-dispatch"]["authoritative_launcher"]["approval_state"] == "malformed"
    assert apps["agent-vault"]["relaunch_selection"] == "verified"


def test_bridge_lkg_fallback_is_not_verified_because_callback_requires_current_version(
    tmp_path: Path,
) -> None:
    home, reg = _setup_new_home(tmp_path)
    bridge_root = home / ".copilot-extensions" / "apps" / "agent-bridge"
    # Break current-version slot while keeping an older complete last-known-good slot.
    _setup_slot(bridge_root, "0.25.24-dev1", write_current=False, write_lkg=True)
    (bridge_root / "versions" / "0.25.25-dev1" / ".install-complete.json").unlink()
    report = win_auto.inspect(
        home, backend=backends.WindowsBackend(powershell=FakeTasks(), registry=reg),
        enforce_length_limit=False,
    )
    bridge = _by_app(report)["agent-bridge"]
    assert bridge["slot"]["effective_selector"] == "last-known-good"
    assert bridge["slot"]["state"] == "lkg-fallback-rejected-by-callback"
    assert bridge["slot"]["bridge_callback_admits"] is False
    assert bridge["relaunch_selection"] == "slot-unusable"


def test_missing_launcher_script_tamper_holds_and_scan_errors(tmp_path: Path) -> None:
    home, reg = _setup_new_home(tmp_path)
    # Tamper Bridge logon.ps1 and remove Vault Run value.
    (home / ".copilot-extensions" / "apps" / "agent-bridge" / "logon.ps1").write_text(
        "# tampered\n", encoding="utf-8",
    )
    del reg.keys[backends.RUN_KEY]["copilot-extensions-agent-vault"]
    report = win_auto.inspect(
        home, backend=backends.WindowsBackend(powershell=FakeTasks(), registry=reg),
        enforce_length_limit=False,
    )
    apps = _by_app(report)
    assert apps["agent-bridge"]["relaunch_selection"] == "script-invalid"
    assert apps["agent-vault"]["relaunch_selection"] == "launcher-missing"

    # Active maintenance hold causes otherwise valid Dispatch launcher to report held.
    (home / ".copilot-extensions" / "maintenance.json").write_text(
        json.dumps({"version": 1, "status": "active", "ownerSessionId": "s", "startedAt": "t", "summary": "m"}),
        encoding="utf-8",
    )
    held_report = win_auto.inspect(
        home, backend=backends.WindowsBackend(powershell=FakeTasks(), registry=reg),
        enforce_length_limit=False,
    )
    assert _by_app(held_report)["agent-dispatch"]["relaunch_selection"] == "held"
    assert "maintenance-active" in held_report["holds"]

    # Registry enumeration permission error fails closed to unknown (never empty EOF).
    reg.enum_errors[backends.RUN_KEY] = PermissionError("access denied")
    err_report = win_auto.inspect(
        home, backend=backends.WindowsBackend(powershell=FakeTasks(), registry=reg),
        enforce_length_limit=False,
    )
    assert err_report["state"] == "unknown"
    assert any("hkcu-run" in err for err in err_report["scan_errors"])
    assert all(row["relaunch_selection"] == "unknown" for row in err_report["applications"])


def test_legacy_selector_and_convergence_integration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "u"
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    legacy_report = win_auto.inspect(
        home, backend=backends.WindowsBackend(powershell=FakeTasks(), registry=FakeWinreg()),
    )
    assert legacy_report["state"] == "unavailable"
    assert legacy_report["reason"] == "install-footprint=legacy"

    # Convergence omits windows_autostart by default and gates on Windows + new selector.
    plain = convergence.plan(home, home / ".copilot", None, enumerate_processes=list)
    assert "windows_autostart" not in plain
    gated = convergence.plan(
        home, home / ".copilot", None, enumerate_processes=list, inspect_windows_autostart=True,
    )
    assert gated["windows_autostart"]["state"] == "unavailable"
    assert gated["windows_autostart"]["reason"] in (
        "requires-windows-new-footprint", "install-footprint=legacy",
    )

    # Malformed selector bytes (lone CR) are rejected without raising.
    (suite / "install-footprint").write_bytes(b"new\r")
    cr_report = win_auto.inspect(
        home, backend=backends.WindowsBackend(powershell=FakeTasks(), registry=FakeWinreg()),
    )
    assert cr_report["state"] == "unavailable"
    assert cr_report["reason"] == "install-footprint=invalid"

    (suite / "install-footprint").write_bytes(b"new\n")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        win_auto, "inspect", lambda _h: {"state": "verified", "applications": []},
    )
    wired = convergence.plan(
        home, home / ".copilot", None, enumerate_processes=list, inspect_windows_autostart=True,
    )
    assert wired["windows_autostart"] == {"state": "verified", "applications": []}


@pytest.mark.parametrize("raw_output", [
    "",
    "{}",
    "null",
    '[{"name":"only"}]',
    '[{"path":"\\\\","name":"T","enabled":true}]',
    '[{"path":"\\\\","name":"T","enabled":true,"actions":null}]',
    '[{"path":"\\\\","name":"T","enabled":true,"actions":[{}]}]',
])
def test_malformed_task_scan_output_and_ledger_fail_closed(
    tmp_path: Path, raw_output: str,
) -> None:
    home, reg = _setup_new_home(tmp_path)

    def bad_ps(_script: str, _env: Any) -> tuple[int, str, str]:
        return 0, raw_output, ""

    report = win_auto.inspect(
        home, backend=backends.WindowsBackend(powershell=bad_ps, registry=reg),
        enforce_length_limit=False,
    )
    assert report["state"] == "unknown"
    assert any("scheduled-tasks" in err for err in report["scan_errors"])
    assert all(row["relaunch_selection"] == "unknown" for row in report["applications"])

    # An explicit empty actions list for an actionless task is still accepted.
    actionless = FakeTasks([{"path": "\\", "name": "NoOp", "enabled": True, "actions": []}])
    ok_report = win_auto.inspect(
        home, backend=backends.WindowsBackend(powershell=actionless, registry=reg),
        enforce_length_limit=False,
    )
    assert ok_report["state"] == "verified"

    # Array-valued ledger must fail closed instead of raising AttributeError.
    ledger = regs.ledger_path(home)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text("[]", encoding="utf-8")
    ledger_report = win_auto.inspect(
        home, backend=backends.WindowsBackend(powershell=FakeTasks(), registry=reg),
        enforce_length_limit=False,
    )
    assert ledger_report["state"] == "unknown"
    assert any("registration-ledger" in err for err in ledger_report["scan_errors"])


def test_dispatch_opt_out_action_controls_and_vault_missing_config_root_block_verified(
    tmp_path: Path,
) -> None:
    home, reg = _setup_new_home(tmp_path)
    dispatch_root = home / ".copilot-extensions" / "apps" / "agent-dispatch"
    # Even when installation.json is absent, action-controls.json inhibiting
    # automatic-runtime-reconcile blocks Dispatch admission.
    (dispatch_root / "action-controls.json").write_text(
        json.dumps({"automatic-runtime-reconcile": {"disabled": True, "reason": "paused"}}),
        encoding="utf-8",
    )
    inhibited_report = win_auto.inspect(
        home, backend=backends.WindowsBackend(powershell=FakeTasks(), registry=reg),
        enforce_length_limit=False,
    )
    assert _by_app(inhibited_report)["agent-dispatch"]["relaunch_selection"] == "admission-blocked"

    # Malformed action-controls.json also fails closed to admission-blocked.
    (dispatch_root / "action-controls.json").write_text("{broken", encoding="utf-8")
    bad_ctrl_report = win_auto.inspect(
        home, backend=backends.WindowsBackend(powershell=FakeTasks(), registry=reg),
        enforce_length_limit=False,
    )
    assert _by_app(bad_ctrl_report)["agent-dispatch"]["relaunch_selection"] == "admission-blocked"
    (dispatch_root / "action-controls.json").unlink()

    (dispatch_root / "installation.json").write_text(
        json.dumps({"version": 1, "installation": {"local": {"windows_scheduled_task": "absent"}}}),
        encoding="utf-8",
    )
    vault_root = home / ".copilot-extensions" / "apps" / "agent-vault"
    (vault_root / logon.LOGON_CONFIG_NAME).write_text(
        json.dumps({
            "schema": logon.LOGON_CONFIG_SCHEMA,
            "version": 1,
            "configuration_root": str(tmp_path / "missing-vault-root"),
        }),
        encoding="utf-8",
    )
    report = win_auto.inspect(
        home, backend=backends.WindowsBackend(powershell=FakeTasks(), registry=reg),
        enforce_length_limit=False,
    )
    apps = _by_app(report)
    assert apps["agent-bridge"]["relaunch_selection"] == "verified"
    assert apps["agent-dispatch"]["relaunch_selection"] == "opted-out"
    assert apps["agent-vault"]["relaunch_selection"] == "admission-blocked"
    assert report["state"] == "attention-needed"


def test_unexpired_fence_checks_owner_liveness(tmp_path: Path) -> None:
    home, reg = _setup_new_home(tmp_path)
    fence = home / ".copilot-extensions" / "footprint-migration" / "fence"
    fence.parent.mkdir(parents=True, exist_ok=True)
    fence.write_text("424242 9999999999 mig-fence\n", encoding="utf-8")
    backend = backends.WindowsBackend(powershell=FakeTasks(), registry=reg)

    dead = win_auto.inspect(
        home, backend=backend, enforce_length_limit=False, pid_alive=lambda _pid: False,
    )
    assert dead["holds"] == []
    assert dead["state"] == "verified"

    live = win_auto.inspect(
        home, backend=backend, enforce_length_limit=False, pid_alive=lambda _pid: True,
    )
    assert "migration-fence" in live["holds"]
    assert _by_app(live)["agent-bridge"]["relaunch_selection"] == "held"

    unknown = win_auto.inspect(
        home, backend=backend, enforce_length_limit=False, pid_alive=lambda _pid: None,
    )
    assert "migration-fence-unverified" in unknown["holds"]
    assert _by_app(unknown)["agent-bridge"]["relaunch_selection"] == "held"


def test_admitted_lkg_fallback_for_dispatch_vault_and_receipt_enforcement(tmp_path: Path) -> None:
    home, reg = _setup_new_home(tmp_path)
    apps_root = home / ".copilot-extensions" / "apps"
    backend = backends.WindowsBackend(powershell=FakeTasks(), registry=reg)

    # Dispatch and Vault admit a complete, receipted last-known-good fallback.
    for app in ("agent-dispatch", "agent-vault"):
        _setup_slot(apps_root / app, "0.25.24-dev1", write_current=False, write_lkg=True)
        (apps_root / app / "versions" / "0.25.25-dev1" / ".install-complete.json").unlink()
    lkg_report = win_auto.inspect(home, backend=backend, enforce_length_limit=False)
    lkg_apps = _by_app(lkg_report)
    assert lkg_apps["agent-dispatch"]["slot"]["state"] == "lkg-fallback"
    assert lkg_apps["agent-dispatch"]["relaunch_selection"] == "verified"
    assert lkg_apps["agent-vault"]["slot"]["state"] == "lkg-fallback"
    assert lkg_apps["agent-vault"]["relaunch_selection"] == "verified"
    assert lkg_apps["agent-bridge"]["relaunch_selection"] == "verified"

    # Missing or mismatched install-success.json prevents verified status.
    bridge_receipt = apps_root / "agent-bridge" / "versions" / "0.25.25-dev1" / "install-success.json"
    bridge_receipt.unlink()
    missing_report = win_auto.inspect(home, backend=backend, enforce_length_limit=False)
    assert _by_app(missing_report)["agent-bridge"]["relaunch_selection"] == "install-receipt-missing"

    bridge_receipt.write_text(
        json.dumps({"state": "installed", "version": "0.25.24-dev1"}), encoding="utf-8",
    )
    mismatch_report = win_auto.inspect(home, backend=backend, enforce_length_limit=False)
    assert _by_app(mismatch_report)["agent-bridge"]["relaunch_selection"] == "install-receipt-mismatch"


def test_bridge_adoption_diagnostics_canonical_logon_script_matches_renderer() -> None:
    from agent_bridge import adoption_diagnostics as bridge_diag

    bridge_spec = next(spec for spec in logon.RESIDENT_SERVICES if spec.app == "agent-bridge")
    assert (
        bridge_diag._CANONICAL_WINDOWS_BRIDGE_LOGON_BYTES
        == logon.render_logon_script(bridge_spec).encode("utf-8")
    )


def test_mixed_task_and_chained_run_conflicts_target_only_legacy_apps(tmp_path: Path) -> None:
    home, reg = _setup_new_home(tmp_path)
    # Multi-action Scheduled Task mixing legacy agent-bridge + new agent-vault.
    # Only agent-bridge should be flagged as legacy-conflict; agent-vault stays verified.
    tasks = FakeTasks([
        {
            "path": "\\",
            "name": "Mixed Bridge Task",
            "state": "Ready",
            "enabled": True,
            "actions": [
                {
                    "execute": "powershell.exe",
                    "arguments": f'-File "{home}\\.agent-bridge\\start-agent-bridge.ps1"',
                },
                {
                    "execute": "powershell.exe",
                    "arguments": f'-File "{home}\\.copilot-extensions\\apps\\agent-vault\\logon.ps1"',
                },
            ],
        },
    ])
    # Chained Run command mixing legacy agent-dispatch + new agent-vault.
    reg.keys[backends.RUN_KEY]["mixed-chained-run"] = (
        f'cmd.exe /c "{home}\\.agent-dispatch\\serve-service.ps1" && '
        f'"{home}\\.copilot-extensions\\apps\\agent-vault\\logon.ps1"',
        FakeWinreg.REG_SZ,
    )
    report = win_auto.inspect(
        home, backend=backends.WindowsBackend(powershell=tasks, registry=reg),
        enforce_length_limit=False,
    )
    apps = _by_app(report)
    assert apps["agent-bridge"]["relaunch_selection"] == "legacy-conflict"
    assert apps["agent-bridge"]["legacy_registrations"][0]["side"] == regs.MIXED
    assert apps["agent-dispatch"]["relaunch_selection"] == "legacy-conflict"
    assert apps["agent-dispatch"]["legacy_registrations"][0]["side"] == regs.MIXED
    assert apps["agent-vault"]["relaunch_selection"] == "verified"
    assert apps["agent-vault"]["legacy_registrations"] == []
