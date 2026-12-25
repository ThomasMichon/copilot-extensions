"""Fixture-only tests for Windows new-footprint user-logon startup (#2674).

Never touches the real Windows registry, real Scheduled Tasks, or live daemons.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import venv
from typing import Any

import pytest

from worktree_manager import footprint_follow as follow
from worktree_manager import footprint_migration_registration_backends as backends
from worktree_manager import footprint_migration_registrations as regs
from worktree_manager import update_orchestration
from worktree_manager import windows_logon_startup as logon

PWSH = shutil.which("pwsh") or shutil.which("powershell")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class FakeWinreg:
    """In-memory HKCU registry supporting REG_SZ and REG_BINARY without real winreg."""

    HKEY_CURRENT_USER = 1
    KEY_READ = 1
    KEY_SET_VALUE = 2
    REG_SZ = 1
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


class FakeTasks:
    """In-memory Scheduled Task store backing WindowsBackend.powershell."""

    def __init__(self, tasks: list[dict[str, Any]] | None = None) -> None:
        self.tasks: list[dict[str, Any]] = list(tasks or [])

    def __call__(self, script: str, env: Any) -> tuple[int, str, str]:
        if "Get-ScheduledTask" in script:
            return 0, json.dumps(self.tasks), ""
        verb = "Disable" if "Disable-ScheduledTask" in script else "Enable"
        path = env.get("FM_TASK_PATH", "\\")
        name = env.get("FM_TASK_NAME", "")
        for task in self.tasks:
            if task["path"] == path and task["name"] == name:
                task["enabled"] = verb == "Enable"
                task["state"] = "Ready" if task["enabled"] else "Disabled"
                return 0, "", ""
        return 1, "", f"task not found: {path}{name}"


def _write_selector(home: Path, value: str) -> None:
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True, exist_ok=True)
    (suite / "install-footprint").write_text(f"{value}\n", encoding="ascii")


def _make_app_slot(
    home: Path,
    app: str,
    version: str = "1.0.0-dev1",
    *,
    complete: bool = True,
    real_venv: bool = False,
    stub_module: str | None = None,
) -> Path:
    app_root = home / ".copilot-extensions" / "apps" / app
    slot = app_root / "versions" / version
    venv_dir = slot / ".venv"
    if real_venv:
        venv.EnvBuilder(with_pip=False, symlinks=False).create(venv_dir)
        py_path = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if stub_module is not None:
            site = venv_dir / ("Lib/site-packages" if os.name == "nt" else f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages")
            pkg = site / stub_module
            pkg.mkdir(parents=True, exist_ok=True)
            (pkg / "__init__.py").write_text("", encoding="utf-8")
            if stub_module == "agent_dispatch":
                (pkg / "action_controls.py").write_text(
                    "import os\n"
                    "from types import SimpleNamespace\n"
                    "def action_decision(action: str, *, automatic: bool = False):\n"
                    "    inhibited = os.environ.get('LOGON_TEST_INHIBIT_DISPATCH') == '1'\n"
                    "    return SimpleNamespace(inhibited=inhibited, error=False)\n",
                    encoding="utf-8",
                )
            (pkg / "__main__.py").write_text(
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "out = Path(os.environ['LOGON_TEST_OUT'])\n"
                "with out.open('a', encoding='utf-8') as fh:\n"
                "    fh.write(json.dumps({\n"
                f"        'module': {stub_module!r},\n"
                "        'argv': sys.argv[1:],\n"
                "        'exe': sys.executable,\n"
                "        'AGENT_RT_ROOT': os.environ.get('AGENT_RT_ROOT'),\n"
                "        'AGENT_DISPATCH_INSTALL_DIR': os.environ.get('AGENT_DISPATCH_INSTALL_DIR'),\n"
                "        'AGENT_VAULT_HOME': os.environ.get('AGENT_VAULT_HOME'),\n"
                "        'AGENT_BRIDGE_INSTALL_DIR': os.environ.get('AGENT_BRIDGE_INSTALL_DIR'),\n"
                "    }) + '\\n')\n",
                encoding="utf-8",
            )
    else:
        py_path = venv_dir / "Scripts" / "python.exe"
        py_path.parent.mkdir(parents=True, exist_ok=True)
        py_path.write_text("", encoding="utf-8")
    (app_root / "current-version").write_text(f"{version}\n", encoding="utf-8")
    if complete:
        (slot / ".install-complete.json").write_text(
            json.dumps({
                "version": version,
                "completed_at": "2026-12-23T00:00:00Z",
                "pid": 123,
            }),
            encoding="utf-8",
        )
    return app_root


def _run_map(reg: FakeWinreg) -> dict[str, str]:
    return {k: str(v) for k, (v, _kind) in reg.keys.get(backends.RUN_KEY, {}).items()}


def _is_run_enabled(reg: FakeWinreg, name: str) -> bool:
    approval = reg.keys.get(backends.APPROVED_KEY, {}).get(name)
    if approval is None:
        return True
    return backends._approved(approval[0])


def test_reconcile_registers_three_resident_apps_and_holds_stale_legacy_dispatch_run(
    tmp_path: Path,
) -> None:
    home = tmp_path / "h"
    _write_selector(home, "new")
    for app in ("agent-dispatch", "agent-vault", "agent-bridge"):
        _make_app_slot(home, app)

    fake_reg = FakeWinreg()
    legacy_dispatch_cmd = (
        f'conhost.exe --headless powershell.exe -File "{home}\\.agent-dispatch\\serve-service.ps1"'
    )
    ssh_cmd = f'pwsh.exe -File "{home}\\.agent-ssh\\carrier.ps1"'
    foreign_cmd = r'C:\Program Files\Other\tool.exe --tray'
    fake_reg.keys[backends.RUN_KEY] = {
        "agent-dispatch": (legacy_dispatch_cmd, FakeWinreg.REG_SZ),
        "agent-ssh": (ssh_cmd, FakeWinreg.REG_SZ),
        "OtherApp": (foreign_cmd, FakeWinreg.REG_SZ),
    }
    backend = backends.WindowsBackend(powershell=FakeTasks(), registry=fake_reg)

    first = logon.reconcile(home, backend=backend, migration_id="m-1", enforce_length_limit=False)
    assert first["status"] == "ok"
    assert first["registered"] == ["agent-dispatch", "agent-vault", "agent-bridge"]
    assert first["unchanged"] == []
    assert first["heldLegacyRun"] == ["run-value:agent-dispatch"]
    assert first["errors"] == []

    # New-footprint HKCU Run entries point to apps/<app>/logon.ps1 and are enabled.
    runs = _run_map(fake_reg)
    for app in ("agent-dispatch", "agent-vault", "agent-bridge"):
        run_name = f"copilot-extensions-{app}"
        expected_script = home / ".copilot-extensions" / "apps" / app / "logon.ps1"
        assert expected_script.is_file()
        assert str(expected_script) in runs[run_name]
        assert _is_run_enabled(fake_reg, run_name)

    # Stale legacy HKCU Run\agent-dispatch is disabled via StartupApproved (command intact for rollback).
    assert runs["agent-dispatch"] == legacy_dispatch_cmd
    assert not _is_run_enabled(fake_reg, "agent-dispatch")

    # SSH carrier and foreign Run values are untouched and remain enabled.
    assert runs["agent-ssh"] == ssh_cmd and _is_run_enabled(fake_reg, "agent-ssh")
    assert runs["OtherApp"] == foreign_cmd and _is_run_enabled(fake_reg, "OtherApp")

    # Second reconcile is a clean idempotent no-op.
    second = logon.reconcile(home, backend=backend, migration_id="m-1", enforce_length_limit=False)
    assert second["status"] == "ok"
    assert second["registered"] == []
    assert second["unchanged"] == ["agent-dispatch", "agent-vault", "agent-bridge"]
    assert second["heldLegacyRun"] == []


def test_rollback_and_reapply_preserve_legacy_run_and_toggle_new_footprint_entries(
    tmp_path: Path,
) -> None:
    home = tmp_path / "h"
    _write_selector(home, "new")
    for app in ("agent-dispatch", "agent-vault", "agent-bridge"):
        _make_app_slot(home, app)

    fake_reg = FakeWinreg()
    legacy_dispatch_cmd = (
        f'conhost.exe --headless powershell.exe -File "{home}\\.agent-dispatch\\serve-service.ps1"'
    )
    fake_reg.keys[backends.RUN_KEY] = {
        "agent-dispatch": (legacy_dispatch_cmd, FakeWinreg.REG_SZ),
    }
    fake_tasks = FakeTasks([
        {
            "path": "\\",
            "name": "Agent Bridge",
            "state": "Ready",
            "enabled": True,
            "modifiable": True,
            "unmodifiableReason": None,
            "actions": [{"execute": "pwsh.exe", "arguments": f'-File "{home}\\.agent-bridge\\start.ps1"', "directory": ""}],
        },
        {
            "path": "\\",
            "name": "AgentVault",
            "state": "Ready",
            "enabled": True,
            "modifiable": True,
            "unmodifiableReason": None,
            "actions": [{"execute": "pwsh.exe", "arguments": f'-File "{home}\\.agent-vault\\start.ps1"', "directory": ""}],
        },
    ])
    backend = backends.WindowsBackend(powershell=fake_tasks, registry=fake_reg)
    manager = regs.Registrations(home, backend, windows=True)

    # 1. Forward migration holds legacy tasks & Run\agent-dispatch, aligns to new, then reconciles new logon.
    manager.hold("m-apply-1", regs.LEGACY)
    align_new, errors = manager.align("m-apply-1", regs.NEW)
    assert errors == []
    rep = logon.reconcile(home, backend=backend, migration_id="m-apply-1", enforce_length_limit=False)
    assert rep["registered"] == ["agent-dispatch", "agent-vault", "agent-bridge"]
    assert not _is_run_enabled(fake_reg, "agent-dispatch")
    assert all(not t["enabled"] for t in fake_tasks.tasks)
    assert all(_is_run_enabled(fake_reg, f"copilot-extensions-{a}") for a in ("agent-dispatch", "agent-vault", "agent-bridge"))

    # 2. Rollback holds new-footprint Run entries and restores legacy Scheduled Tasks + legacy Run\agent-dispatch verbatim.
    _write_selector(home, "legacy")
    manager.hold("m-rollback-1", regs.NEW)
    align_legacy, errors = manager.align("m-rollback-1", regs.LEGACY)
    assert errors == []
    assert align_legacy["changed"] == []
    assert _is_run_enabled(fake_reg, "agent-dispatch")
    assert _run_map(fake_reg)["agent-dispatch"] == legacy_dispatch_cmd
    assert all(t["enabled"] for t in fake_tasks.tasks)
    assert all(not _is_run_enabled(fake_reg, f"copilot-extensions-{a}") for a in ("agent-dispatch", "agent-vault", "agent-bridge"))

    # 3. Re-applying forward migration re-holds legacy and re-enables all 3 new-footprint entries cleanly.
    _write_selector(home, "new")
    manager.hold("m-apply-2", regs.LEGACY)
    align_new_2, errors = manager.align("m-apply-2", regs.NEW)
    assert errors == []
    assert sorted(align_new_2["enabled"]) == [
        "run-value:copilot-extensions-agent-bridge",
        "run-value:copilot-extensions-agent-dispatch",
        "run-value:copilot-extensions-agent-vault",
    ]
    assert not _is_run_enabled(fake_reg, "agent-dispatch")
    assert all(not t["enabled"] for t in fake_tasks.tasks)
    assert all(_is_run_enabled(fake_reg, f"copilot-extensions-{a}") for a in ("agent-dispatch", "agent-vault", "agent-bridge"))


def test_reconcile_skips_legacy_footprint_incomplete_slots_opt_outs_and_foreign_values(
    tmp_path: Path,
) -> None:
    home = tmp_path / "h"
    _write_selector(home, "legacy")
    _make_app_slot(home, "agent-dispatch")
    fake_reg = FakeWinreg()
    backend = backends.WindowsBackend(powershell=FakeTasks(), registry=fake_reg)

    # Legacy footprint -> complete no-op.
    skipped_legacy = logon.reconcile(home, backend=backend, enforce_length_limit=False)
    assert skipped_legacy["status"] == "skipped"
    assert fake_reg.keys == {}

    # Switch to new: dispatch opted out via installation.json, vault incomplete,
    # bridge has a case-different foreign Run value name, and a substring lookalike is also foreign.
    _write_selector(home, "new")
    dispatch_root = home / ".copilot-extensions" / "apps" / "agent-dispatch"
    (dispatch_root / "installation.json").write_text(
        json.dumps({
            "version": 1,
            "installation": {
                "root": str(dispatch_root),
                "local": {"start_coordinator": False, "start_supervisor": False},
            },
        }),
        encoding="utf-8",
    )
    _make_app_slot(home, "agent-vault", complete=False)
    bridge_root = _make_app_slot(home, "agent-bridge", complete=True)
    lookalike_cmd = f'powershell.exe -File "{bridge_root / "logon.ps1"}.custom"'
    fake_reg.keys[backends.RUN_KEY] = {
        "Copilot-Extensions-Agent-Bridge": (lookalike_cmd, FakeWinreg.REG_SZ),
    }

    report = logon.reconcile(home, backend=backend, enforce_length_limit=False)
    assert report["status"] == "ok"
    assert report["registered"] == []
    assert {item["app"]: item["reason"] for item in report["skipped"]} == {
        "agent-dispatch": "opted-out-by-installation-policy",
        "agent-vault": "no-complete-slot",
        "agent-bridge": "foreign-run-value",
    }
    assert _run_map(fake_reg) == {"Copilot-Extensions-Agent-Bridge": lookalike_cmd}


def test_post_update_recovers_vault_configuration_root_from_applied_journal_and_refreshes_rewritten_legacy_run(
    tmp_path: Path,
) -> None:
    home = tmp_path / "h"
    _write_selector(home, "new")
    _make_app_slot(home, "agent-vault")
    vault_cfg = tmp_path / "persisted-vault-cfg"
    vault_cfg.mkdir()

    # Persist an applied forward migration journal with Vault restartOptions.
    mig_dir = home / ".copilot-extensions" / "footprint-migration" / "m-applied-1"
    mig_dir.mkdir(parents=True)
    (mig_dir / "journal.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.footprint-migration-journal",
            "version": 1,
            "migrationId": "m-applied-1",
            "direction": "legacy-to-new",
            "state": "applied",
            "startedAt": "2026-12-23T00:00:00Z",
            "restartOptions": {"agent-vault": ["--configuration-root", str(vault_cfg)]},
        }),
        encoding="utf-8",
    )

    # Seed an old held ledger record for Run\agent-dispatch, then rewrite and re-enable the legacy Run value.
    old_legacy_cmd = f'powershell.exe -File "{home}\\.agent-dispatch\\old-serve.ps1"'
    new_legacy_cmd = f'conhost.exe --headless powershell.exe -File "{home}\\.agent-dispatch\\serve-service.ps1"'
    (home / ".copilot-extensions" / "footprint-migration" / "registrations.json").write_text(
        json.dumps({
            "schema": regs.LEDGER_SCHEMA,
            "version": 1,
            "held": {
                "run-value:agent-dispatch": {
                    "kind": backends.RUN_VALUE,
                    "name": "agent-dispatch",
                    "command": old_legacy_cmd,
                    "apps": ["agent-dispatch"],
                    "side": regs.LEGACY,
                    "restoreOn": regs.LEGACY,
                    "restore": {"approval": None},
                    "heldBy": "m-applied-1",
                }
            },
        }),
        encoding="utf-8",
    )
    fake_reg = FakeWinreg()
    fake_reg.keys[backends.RUN_KEY] = {"agent-dispatch": (new_legacy_cmd, FakeWinreg.REG_SZ)}
    backend = backends.WindowsBackend(powershell=FakeTasks(), registry=fake_reg)

    # Post-update reconcile passes no explicit vault_options -> recovers from journal & refreshes legacy Run ledger.
    report = logon.reconcile(home, backend=backend, enforce_length_limit=False)
    assert report["status"] == "ok"
    assert report["registered"] == ["agent-vault"]
    assert report["heldLegacyRun"] == ["run-value:agent-dispatch"]
    assert not _is_run_enabled(fake_reg, "agent-dispatch")

    cfg_doc = json.loads((home / ".copilot-extensions" / "apps" / "agent-vault" / "logon-config.json").read_text(encoding="utf-8"))
    assert cfg_doc["configuration_root"] == str(vault_cfg)

    # Rollback now sees the refreshed command and restores legacy Run\agent-dispatch cleanly.
    _write_selector(home, "legacy")
    align_legacy, errors = regs.Registrations(home, backend, windows=True).align("m-rb", regs.LEGACY)
    assert errors == []
    assert align_legacy["changed"] == []
    assert "run-value:agent-dispatch" in align_legacy["enabled"]
    assert _is_run_enabled(fake_reg, "agent-dispatch")


def test_reconcile_persists_unavailable_vault_root_and_respects_unledgered_legacy_disable(
    tmp_path: Path,
) -> None:
    home = tmp_path / "h"
    _write_selector(home, "new")
    dispatch_root = _make_app_slot(home, "agent-dispatch")
    _make_app_slot(home, "agent-vault")
    offline_vault_cfg = tmp_path / "not-yet-mounted-vault-cfg"
    assert not offline_vault_cfg.exists()

    # Legacy Run\agent-dispatch was manually disabled in Task Manager (no ledger entry).
    fake_reg = FakeWinreg()
    legacy_cmd = f'conhost.exe --headless powershell.exe -File "{home}\\.agent-dispatch\\serve-service.ps1"'
    fake_reg.keys[backends.RUN_KEY] = {"agent-dispatch": (legacy_cmd, FakeWinreg.REG_SZ)}
    fake_reg.keys[backends.APPROVED_KEY] = {
        "agent-dispatch": (backends._disabled_approval(), FakeWinreg.REG_BINARY),
    }
    backend = backends.WindowsBackend(powershell=FakeTasks(), registry=fake_reg)

    report = logon.reconcile(
        home,
        backend=backend,
        vault_options=("--configuration-root", str(offline_vault_cfg)),
        enforce_length_limit=False,
    )
    assert report["status"] == "ok"
    # 1. Unavailable explicit Vault configuration root is persisted so logon suppresses startup until available.
    cfg_doc = json.loads((home / ".copilot-extensions" / "apps" / "agent-vault" / "logon-config.json").read_text(encoding="utf-8"))
    assert cfg_doc["configuration_root"] == str(offline_vault_cfg)
    assert _is_run_enabled(fake_reg, "copilot-extensions-agent-vault")

    # 2. Under default preserve, an unledgered manually-disabled legacy Run\agent-dispatch is NOT consent.
    assert "copilot-extensions-agent-dispatch" not in _run_map(fake_reg)
    assert {"app": "agent-dispatch", "reason": "no-prior-autostart-consent"} in report["skipped"]

    # 3. Even if windows_scheduled_task='enabled' is later set, the unledgered legacy disable carries forward.
    (dispatch_root / "installation.json").write_text(
        json.dumps({
            "version": 1,
            "installation": {
                "root": str(dispatch_root),
                "local": {"windows_scheduled_task": "enabled", "start_coordinator": True},
            },
        }),
        encoding="utf-8",
    )
    report2 = logon.reconcile(home, backend=backend, enforce_length_limit=False)
    assert report2["registered"] == ["agent-dispatch"]
    assert not _is_run_enabled(fake_reg, "copilot-extensions-agent-dispatch")
    assert regs.read_ledger(home) == {}


def test_dispatch_preserve_policy_requires_enabled_or_held_consent_and_retires_on_absent(
    tmp_path: Path,
) -> None:
    """Under default windows_scheduled_task='preserve', only enabled or migration-held
    legacy Dispatch registrations count as consent (never an unledgered disabled task);
    transitioning to windows_scheduled_task='absent' retires the owned Run entry."""
    home = tmp_path / "h"
    _write_selector(home, "new")
    dispatch_root = _make_app_slot(home, "agent-dispatch")
    fake_reg = FakeWinreg()
    backend = backends.WindowsBackend(powershell=FakeTasks(), registry=fake_reg)

    # 1. Default preserve + no prior legacy autostart -> skipped with no-prior-autostart-consent.
    r1 = logon.reconcile(home, backend=backend, enforce_length_limit=False)
    assert r1["status"] == "ok"
    assert r1["registered"] == []
    assert {"app": "agent-dispatch", "reason": "no-prior-autostart-consent"} in r1["skipped"]
    assert "copilot-extensions-agent-dispatch" not in _run_map(fake_reg)

    # 2. Default preserve + unledgered manually-disabled legacy Scheduled Task -> NOT consent!
    disabled_legacy_task = FakeTasks([
        {
            "path": "\\",
            "name": "agent-dispatch",
            "state": "Disabled",
            "enabled": False,
            "modifiable": True,
            "unmodifiableReason": None,
            "actions": [{"execute": "conhost.exe", "arguments": f'-File "{home}\\.agent-dispatch\\serve-service.ps1"', "directory": ""}],
        }
    ])
    backend_disabled = backends.WindowsBackend(powershell=disabled_legacy_task, registry=fake_reg)
    r2 = logon.reconcile(home, backend=backend_disabled, enforce_length_limit=False)
    assert r2["registered"] == []
    assert {"app": "agent-dispatch", "reason": "no-prior-autostart-consent"} in r2["skipped"]
    assert "copilot-extensions-agent-dispatch" not in _run_map(fake_reg)

    # 3. Migration-held legacy Scheduled Task in registrations.json -> consents and registers replacement.
    mig_root = home / ".copilot-extensions" / "footprint-migration"
    mig_root.mkdir(parents=True, exist_ok=True)
    (mig_root / "registrations.json").write_text(
        json.dumps({
            "schema": regs.LEDGER_SCHEMA,
            "version": 1,
            "held": {
                "scheduled-task:\\agent-dispatch": {
                    "kind": backends.TASK,
                    "name": "\\agent-dispatch",
                    "command": f'conhost.exe -File "{home}\\.agent-dispatch\\serve-service.ps1"',
                    "apps": ["agent-dispatch"],
                    "side": regs.LEGACY,
                    "restoreOn": regs.LEGACY,
                    "restore": {},
                    "heldBy": "m-1",
                }
            },
        }),
        encoding="utf-8",
    )
    r3 = logon.reconcile(home, backend=backend_disabled, enforce_length_limit=False)
    assert r3["registered"] == ["agent-dispatch"]
    assert _is_run_enabled(fake_reg, "copilot-extensions-agent-dispatch")

    # 4. Transitioning windows_scheduled_task to 'absent' retires the owned Run entry cleanly.
    (dispatch_root / "installation.json").write_text(
        json.dumps({
            "version": 1,
            "installation": {
                "root": str(dispatch_root),
                "local": {"windows_scheduled_task": "absent", "start_coordinator": True},
            },
        }),
        encoding="utf-8",
    )
    r4 = logon.reconcile(home, backend=backend_disabled, enforce_length_limit=False)
    assert r4["retired"] == ["agent-dispatch"]
    assert {"app": "agent-dispatch", "reason": "opted-out-by-installation-policy"} in r4["skipped"]
    assert "copilot-extensions-agent-dispatch" not in _run_map(fake_reg)

    # 5. Explicit windows_scheduled_task='enabled' with no prior legacy autostart -> consents.
    fake_reg2 = FakeWinreg()
    backend_no_legacy = backends.WindowsBackend(powershell=FakeTasks(), registry=fake_reg2)
    (dispatch_root / "installation.json").write_text(
        json.dumps({
            "version": 1,
            "installation": {
                "root": str(dispatch_root),
                "local": {"windows_scheduled_task": "enabled", "start_coordinator": True},
            },
        }),
        encoding="utf-8",
    )
    r5 = logon.reconcile(home, backend=backend_no_legacy, enforce_length_limit=False)
    assert r5["registered"] == ["agent-dispatch"]
    assert _is_run_enabled(fake_reg2, "copilot-extensions-agent-dispatch")


def test_reconcile_preserves_manual_operator_disable_and_enforces_260_unit_limit(
    tmp_path: Path,
) -> None:
    home = tmp_path / "h"
    _write_selector(home, "new")
    _make_app_slot(home, "agent-bridge")
    fake_reg = FakeWinreg()
    backend = backends.WindowsBackend(powershell=FakeTasks(), registry=fake_reg)

    first = logon.reconcile(home, backend=backend, enforce_length_limit=False)
    assert first["registered"] == ["agent-bridge"]

    # Operator manually disables the Run entry in Task Manager (no ledger entry).
    fake_reg.keys.setdefault(backends.APPROVED_KEY, {})["copilot-extensions-agent-bridge"] = (
        backends._disabled_approval(), FakeWinreg.REG_BINARY,
    )
    second = logon.reconcile(home, backend=backend, enforce_length_limit=False)
    assert second["unchanged"] == ["agent-bridge"]
    assert not _is_run_enabled(fake_reg, "copilot-extensions-agent-bridge")

    # 260 UTF-16 code-unit Run command guard rejects overlong paths.
    overlong = tmp_path / ("a" * 200) / "logon.ps1"
    with pytest.raises(ValueError, match="maximum is 260"):
        logon.run_command(overlong)


def test_logon_scaffolding_excluded_from_state_migration() -> None:
    assert logon.LOGON_SCRIPT_NAME in follow.ROOT_SCAFFOLDING
    assert logon.LOGON_CONFIG_NAME in follow.ROOT_SCAFFOLDING


@pytest.mark.skipif(os.name != "nt" or not PWSH, reason="Windows PowerShell logon script execution test")
def test_generated_logon_ps1_launches_all_three_services_and_fails_closed_on_holds(
    tmp_path: Path,
) -> None:
    """Exercise the real generated logon.ps1 in pwsh for Dispatch, locked Vault, and Bridge,
    and verify fail-closed exit-0 behavior on legacy selector, active fence, recovery, and maintenance."""
    home = tmp_path / "h"
    _write_selector(home, "new")
    vault_cfg_dir = tmp_path / "vault-cfg"
    vault_cfg_dir.mkdir()
    out_log = tmp_path / "invocations.jsonl"

    app_roots: dict[str, Path] = {}
    for spec in logon.RESIDENT_SERVICES:
        app_roots[spec.app] = _make_app_slot(
            home, spec.app, version="2.0.0-dev1", complete=True, real_venv=True, stub_module=spec.module,
        )

    fake_reg = FakeWinreg()
    fake_reg.keys[backends.RUN_KEY] = {
        "agent-dispatch": (
            f'conhost.exe --headless powershell.exe -File "{home}\\.agent-dispatch\\serve-service.ps1"',
            FakeWinreg.REG_SZ,
        ),
    }
    backend = backends.WindowsBackend(powershell=FakeTasks(), registry=fake_reg)
    report = logon.reconcile(
        home,
        backend=backend,
        vault_options=("--configuration-root", str(vault_cfg_dir)),
        enforce_length_limit=False,
    )
    assert report["registered"] == ["agent-dispatch", "agent-vault", "agent-bridge"]

    def _run_script(app: str, *, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = {
            k: v for k, v in os.environ.items()
            if k.upper() not in {
                "PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV", "AGENT_RT_ROOT",
                "AGENT_DISPATCH_INSTALL_DIR", "AGENT_VAULT_HOME", "AGENT_BRIDGE_INSTALL_DIR",
                "LOGON_TEST_INHIBIT_DISPATCH",
            }
        }
        env["LOGON_TEST_OUT"] = str(out_log)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [
                str(PWSH), "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(app_roots[app] / logon.LOGON_SCRIPT_NAME),
            ],
            cwd=tmp_path,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            creationflags=_NO_WINDOW,
            check=False,
        )

    # 1. Normal install-footprint=new logon launches all 3 services via __source-start.
    for spec in logon.RESIDENT_SERVICES:
        res = _run_script(spec.app)
        assert res.returncode == 0, f"{spec.app}: {res.stderr}"

    calls = [json.loads(line) for line in out_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(calls) == 3
    by_mod = {call["module"]: call for call in calls}
    assert by_mod["agent_dispatch"]["argv"] == ["__source-start"]
    assert by_mod["agent_dispatch"]["AGENT_DISPATCH_INSTALL_DIR"] == str(app_roots["agent-dispatch"])
    assert by_mod["agent_vault"]["argv"] == ["--configuration-root", str(vault_cfg_dir), "__source-start"]
    assert by_mod["agent_vault"]["AGENT_VAULT_HOME"] == str(app_roots["agent-vault"])
    assert by_mod["agent_bridge"]["argv"] == ["__source-start"]
    assert by_mod["agent_bridge"]["AGENT_BRIDGE_INSTALL_DIR"] == str(app_roots["agent-bridge"])

    # 2. Dispatch automatic admission inhibition exits 3 without invoking __source-start,
    #    and windows_scheduled_task='absent' exits 0 without invoking __source-start.
    out_log.unlink()
    inhibited = _run_script("agent-dispatch", extra_env={"LOGON_TEST_INHIBIT_DISPATCH": "1"})
    assert inhibited.returncode == 3
    assert not out_log.exists()

    dispatch_policy = app_roots["agent-dispatch"] / "installation.json"
    dispatch_policy.write_text(
        json.dumps({
            "version": 1,
            "installation": {
                "root": str(app_roots["agent-dispatch"]),
                "local": {"windows_scheduled_task": "absent", "start_coordinator": True},
            },
        }),
        encoding="utf-8",
    )
    assert _run_script("agent-dispatch").returncode == 0
    assert not out_log.exists()
    dispatch_policy.unlink()

    # 3. Fail closed on legacy selector, active fence, unresolved recovery (corrupt selector),
    #    canonical enter_maintenance() marker/sidecar, and active maintenance notice.
    _write_selector(home, "legacy")
    assert _run_script("agent-dispatch").returncode == 0
    assert not out_log.exists()

    _write_selector(home, "new")
    mig_dir = home / ".copilot-extensions" / "footprint-migration"
    mig_dir.mkdir(parents=True, exist_ok=True)
    fence = mig_dir / "fence"
    fence.write_text(f"{os.getpid()} {int(time.time()) + 600} m-1\n", encoding="ascii")
    assert _run_script("agent-bridge").returncode == 0
    assert not out_log.exists()
    fence.unlink()

    # Unresolved recovery (corrupt selector) blocks; once selector is repaired to 'new',
    # a leftover recovery marker does NOT suppress startup.
    recovery = mig_dir / "recovery"
    recovery.write_text("m-1\n", encoding="ascii")
    _write_selector(home, "corrupt")
    assert _run_script("agent-vault").returncode == 0
    assert not out_log.exists()
    _write_selector(home, "new")
    assert _run_script("agent-bridge").returncode == 0
    assert out_log.is_file()
    out_log.unlink()
    recovery.unlink()

    # Canonical enter_maintenance() marker + sidecar (no 'status' field).
    suite = home / ".copilot-extensions"
    maint_marker = suite / "maintenance"
    maint_sidecar = suite / "maintenance.json"
    maint_marker.write_text("", encoding="utf-8")
    maint_sidecar.write_text(
        json.dumps({
            "schema": "copilot-extensions.installation-maintenance",
            "version": 1,
            "owner": "test",
            "pid": os.getpid(),
            "reason": "migration",
        }),
        encoding="utf-8",
    )
    assert _run_script("agent-dispatch").returncode == 0
    assert not out_log.exists()
    maint_marker.unlink()
    # Sidecar alone with canonical schema also holds.
    assert _run_script("agent-dispatch").returncode == 0
    assert not out_log.exists()
    maint_sidecar.unlink()

    # Vault fails closed when logon-config.json is corrupt or its configuration_root disappears.
    cfg_file = app_roots["agent-vault"] / logon.LOGON_CONFIG_NAME
    vault_cfg_dir.rmdir()
    assert _run_script("agent-vault").returncode == 0
    assert not out_log.exists()
    cfg_file.write_text("{broken-json", encoding="utf-8")
    assert _run_script("agent-vault").returncode == 0
    assert not out_log.exists()


def test_reconcile_post_update_invokes_windows_logon_reconcile_on_new_footprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Path] = []
    messages: list[str] = []

    monkeypatch.setattr(update_orchestration, "_is_context_bound", lambda _env: False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(sys, "platform", "win32")

    from worktree_manager import application_footprints, footprint_migration_monitor, footprint_migration_shims, legacy_runtime_prune

    monkeypatch.setattr(application_footprints, "install_footprint", lambda: "new")
    monkeypatch.setattr(footprint_migration_shims, "install", lambda _h: None)
    monkeypatch.setattr(footprint_migration_monitor, "reconcile_post_update_legacy_daemons", lambda _h: {})
    monkeypatch.setattr(
        legacy_runtime_prune,
        "prune_disposable_legacy_runtimes",
        lambda _h, selector: type("_P", (), {"removed": [], "errors": [], "budget_exhausted": False})(),
    )

    def fake_reconcile(home: Path) -> dict[str, Any]:
        calls.append(home)
        return {
            "status": "ok",
            "registered": ["agent-dispatch", "agent-vault", "agent-bridge"],
            "unchanged": [],
            "heldLegacyRun": ["run-value:agent-dispatch"],
            "skipped": [],
            "errors": [],
        }

    monkeypatch.setattr(logon, "reconcile", fake_reconcile)
    update_orchestration.reconcile_post_update(messages.append)
    assert calls == [tmp_path]
    assert any("Reconciled Windows new-footprint logon startup" in msg for msg in messages)
    assert any("Held stale legacy HKCU Run entry(s): run-value:agent-dispatch" in msg for msg in messages)


def test_receiver_steps_reconcile_windows_logon_runs_only_for_new_windows_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from worktree_manager import footprint_migration_receivers as receivers

    home = tmp_path / "h"
    _write_selector(home, "new")
    for app in ("agent-dispatch", "agent-vault", "agent-bridge"):
        _make_app_slot(home, app)
    vault_cfg = tmp_path / "vcfg"
    vault_cfg.mkdir()

    fake_reg = FakeWinreg()
    legacy_cmd = f'conhost.exe --headless powershell.exe -File "{home}\\.agent-dispatch\\serve-service.ps1"'
    fake_reg.keys[backends.RUN_KEY] = {"agent-dispatch": (legacy_cmd, FakeWinreg.REG_SZ)}
    backend = backends.WindowsBackend(powershell=FakeTasks(), registry=fake_reg)
    steps = receivers.ReceiverSteps(registrations=backend)
    steps.service_options["agent-vault"] = ("--configuration-root", str(vault_cfg))
    ctx = SimpleNamespace(home=home, migration_id="m-recv")

    # Legacy incoming -> no-op.
    assert steps._reconcile_windows_logon(ctx, regs.LEGACY) is None  # type: ignore[arg-type]

    # New incoming with WindowsBackend -> registers all 3 and holds stale legacy Run\agent-dispatch.
    real_reconcile = logon.reconcile
    monkeypatch.setattr(
        logon,
        "reconcile",
        lambda *a, **kw: real_reconcile(*a, enforce_length_limit=False, **kw),
    )
    report = steps._reconcile_windows_logon(ctx, regs.NEW)  # type: ignore[arg-type]
    assert report is not None
    assert report["status"] == "ok"
    assert report["registered"] == ["agent-dispatch", "agent-vault", "agent-bridge"]
    assert report["heldLegacyRun"] == ["run-value:agent-dispatch"]
    assert (home / ".copilot-extensions" / "apps" / "agent-vault" / "logon-config.json").is_file()
