"""Tests for agent-logger new-footprint __source-start scheduling hook and legacy install.ps1 guard."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest
import yaml

from agent_logger import __main__ as main_mod
from agent_logger import application_start

PLUGIN = Path(__file__).resolve().parents[1]
REPO_ROOT = PLUGIN.parents[1]


def _make_fake_ps_runner(
    *,
    existing_task: dict[str, Any] | None = None,
    register_rc: int = 0,
    register_stderr: str = "",
    unregister_rc: int = 0,
    unregister_stderr: str = "",
) -> tuple[list[str], Any]:
    scripts: list[str] = []

    def runner(
        argv: list[str], **_kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        script = argv[-1]
        scripts.append(script)
        if "Get-ScheduledTask" in script and "Register-ScheduledTask" not in script and "Unregister-ScheduledTask" not in script:
            out = "null\n" if existing_task is None else json.dumps(existing_task) + "\n"
            return subprocess.CompletedProcess(argv, 0, out, "")
        if "Register-ScheduledTask" in script:
            return subprocess.CompletedProcess(argv, register_rc, "", register_stderr)
        if "Unregister-ScheduledTask" in script:
            return subprocess.CompletedProcess(argv, unregister_rc, "", unregister_stderr)
        raise AssertionError(f"Unexpected PowerShell script: {script}")

    return scripts, runner


def test_pyproject_declares_source_start_and_cli_registers_receiver() -> None:
    import importlib

    toml_mod: Any = importlib.import_module(
        "tomllib" if sys.version_info >= (3, 11) else "tomli",
    )
    metadata = toml_mod.loads((PLUGIN / "pyproject.toml").read_text(encoding="utf-8"))
    app = metadata["tool"]["copilot-extensions"]["application"]
    assert app == {"setup": [], "start": ["__source-start"]}

    parser = main_mod.build_parser()
    parsed = parser.parse_args(["__source-start"])
    assert parsed.command == "__source-start"
    assert callable(parsed.func)


def test_reconcile_preserve_does_not_touch_task_scheduler(tmp_path: Path) -> None:
    scripts, runner = _make_fake_ps_runner()
    assert application_start.reconcile_windows_scheduled_task(tmp_path, runner=runner) == "preserved"
    assert scripts == []


def test_reconcile_enabled_registers_and_migrates_disabled_legacy_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = tmp_path / "profile"
    home = profile / ".copilot-extensions" / "apps" / "agent-logger"
    legacy = profile / ".agent-logger"
    slot_scripts = home / "versions" / "0.8.50-dev1" / ".venv" / "Scripts"
    slot_scripts.mkdir(parents=True)
    pythonw = slot_scripts / "pythonw.exe"
    pythonw.write_bytes(b"")
    (home / "current-version").write_text("0.8.50-dev1\n", encoding="utf-8")
    (home / "config.yaml").write_text(
        yaml.safe_dump({"windows_scheduled_task": "enabled"}), encoding="utf-8",
    )
    monkeypatch.setenv("USERPROFILE", str(profile))
    monkeypatch.delenv("COPILOT_EXTENSIONS_WINDOWS_TASK_POLICY", raising=False)

    # 1. Missing task -> registers new-footprint launcher with pythonw.exe.
    scripts, runner = _make_fake_ps_runner(existing_task=None)
    assert application_start.reconcile_windows_scheduled_task(home, runner=runner) == "registered"
    launcher = home / "bin" / "session-sync-task.py"
    assert launcher.is_file()
    assert len(scripts) == 2
    assert str(pythonw) in scripts[1]
    assert str(launcher) in scripts[1]
    assert "'Interactive'" in scripts[1]

    # 2. Disabled legacy task (left behind by footprint migration) -> re-enabled and migrated!
    legacy_task = {
        "task_name": "Agent Logger Session Sync",
        "task_path": "\\",
        "state": "Disabled",
        "enabled": False,
        "logon_type": "Interactive",
        "actions": [{
            "execute": str(legacy / "bin" / "bootstrap-capture.exe"),
            "arguments": (
                f'--task 1515000 15000 "{legacy / "logs" / "session-sync.log"}" '
                f'"{legacy}" "C:\\Program Files\\PowerShell\\7\\pwsh.exe" '
                f'-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{legacy / "bin" / "session-sync-task.ps1"}"'
            ),
        }],
    }
    scripts, runner = _make_fake_ps_runner(existing_task=legacy_task)
    assert application_start.reconcile_windows_scheduled_task(home, runner=runner) == "updated"
    assert len(scripts) == 2
    assert "Register-ScheduledTask" in scripts[1]

    # 3. Already-current enabled new-footprint task -> idempotent no-op.
    current_task = {
        "task_name": "Agent Logger Session Sync",
        "task_path": "\\",
        "state": "Ready",
        "enabled": True,
        "logon_type": "Interactive",
        "actions": [{
            "execute": str(pythonw),
            "arguments": f'-I -B -X utf8 "{launcher}"',
        }],
    }
    scripts, runner = _make_fake_ps_runner(existing_task=current_task)
    assert application_start.reconcile_windows_scheduled_task(home, runner=runner) == "unchanged"
    assert len(scripts) == 1

    # 4. S4U policy respected when windows-task-policy.json opts in.
    policy_file = profile / ".copilot-extensions" / "windows-task-policy.json"
    policy_file.write_text(
        json.dumps({
            "schema": "copilot-extensions.windows-task-policy",
            "version": 1,
            "logon_type": "s4u",
        }),
        encoding="utf-8",
    )
    scripts, runner = _make_fake_ps_runner(existing_task=current_task)
    assert application_start.reconcile_windows_scheduled_task(home, runner=runner) == "updated"
    assert "'S4U'" in scripts[1]


def test_reconcile_preserves_foreign_task_and_handles_access_denied_and_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "custom-logger"
    home.mkdir()
    (home / "config.yaml").write_text("windows_scheduled_task: enabled\n", encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "profile"))
    monkeypatch.delenv("COPILOT_EXTENSIONS_WINDOWS_TASK_POLICY", raising=False)

    foreign_task = {
        "task_name": application_start.task_name_for_root(home),
        "task_path": "\\",
        "state": "Ready",
        "enabled": True,
        "logon_type": "Interactive",
        "actions": [{"execute": r"C:\custom\sync.exe", "arguments": "--custom"}],
    }
    scripts, runner = _make_fake_ps_runner(existing_task=foreign_task)
    assert application_start.reconcile_windows_scheduled_task(home, runner=runner) == "foreign-preserved"
    assert len(scripts) == 1
    assert "foreign action" in capsys.readouterr().err

    # Access denied is non-fatal and prints elevated recovery guidance.
    scripts, runner = _make_fake_ps_runner(
        existing_task=None, register_rc=1, register_stderr="Access is denied (0x80070005)",
    )
    assert application_start.reconcile_windows_scheduled_task(home, runner=runner) == "access-denied"
    assert "schtasks /Delete" in capsys.readouterr().err

    # Policy absent unregisters owned enabled task, refuses disabled task.
    (home / "config.yaml").write_text("windows_scheduled_task: absent\n", encoding="utf-8")
    launcher = home / "bin" / "session-sync-task.py"
    owned_enabled = {
        "task_name": application_start.task_name_for_root(home),
        "task_path": "\\",
        "state": "Ready",
        "enabled": True,
        "logon_type": "Interactive",
        "actions": [{"execute": r"C:\slot\.venv\Scripts\pythonw.exe", "arguments": f'-I -B -X utf8 "{launcher}"'}],
    }
    scripts, runner = _make_fake_ps_runner(existing_task=owned_enabled)
    assert application_start.reconcile_windows_scheduled_task(home, runner=runner) == "removed"
    assert "Unregister-ScheduledTask" in scripts[1]

    owned_disabled = {**owned_enabled, "state": "Disabled", "enabled": False}
    _scripts, runner = _make_fake_ps_runner(existing_task=owned_disabled)
    with pytest.raises(RuntimeError, match="disabled"):
        application_start.reconcile_windows_scheduled_task(home, runner=runner)


def test_generated_launcher_resolves_current_version_slot(tmp_path: Path) -> None:
    home = tmp_path / "logger-root"
    slot_dir = home / "versions" / "1.2.3-dev1" / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    slot_dir.mkdir(parents=True)
    fake_py = slot_dir / ("python.exe" if os.name == "nt" else "python")
    fake_py.write_bytes(b"")
    (home / "current-version").write_text("1.2.3-dev1\n", encoding="utf-8")

    launcher = application_start.write_sync_task_launcher(home)
    ns: dict[str, Any] = {"__file__": str(launcher), "__name__": "not_main"}
    exec(compile(launcher.read_text(encoding="utf-8"), str(launcher), "exec"), ns)
    assert ns["_resolve_python"](home) == fake_py


@pytest.mark.skipif(os.name != "nt" or shutil.which("pwsh") is None, reason="Windows PowerShell required")
@pytest.mark.parametrize("mode", ["explicit-apps-path", "explicit-slot-json", "default-new-footprint"])
def test_legacy_install_ps1_refuses_new_footprint_without_overwriting_current_version(
    tmp_path: Path, mode: str,
) -> None:
    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    profile = tmp_path / "home"
    apps_root = profile / ".copilot-extensions" / "apps" / "agent-logger"
    version_value = "0.8.49-dev1+source.deadbeef"

    if mode == "explicit-apps-path":
        target = apps_root
        target.mkdir(parents=True)
        (target / "current-version").write_text(version_value + "\n", encoding="utf-8")
        args = ["install", "-InstallDir", str(target)]
    elif mode == "explicit-slot-json":
        target = tmp_path / "custom-app-root"
        slot = target / "versions" / version_value
        slot.mkdir(parents=True)
        (slot / "application.json").write_text('{"name":"agent-logger"}\n', encoding="utf-8")
        (target / "current-version").write_text(version_value + "\n", encoding="utf-8")
        args = ["update", "-InstallDir", str(target)]
    else:
        apps_root.mkdir(parents=True)
        (apps_root / "current-version").write_text(version_value + "\n", encoding="utf-8")
        (profile / ".copilot-extensions" / "install-footprint").write_text("new\n", encoding="utf-8")
        target = apps_root
        args = ["install"]

    env = {
        **os.environ,
        "USERPROFILE": str(profile),
        "HOME": str(profile),
    }
    for key in tuple(env):
        if key.startswith(("COPILOT_PLUGIN_", "COPILOT_EXTENSIONS_CONTEXT", "COPILOT_EXTENSIONS_COMMAND_")):
            env.pop(key)

    result = subprocess.run(
        [pwsh, "-NoProfile", "-NonInteractive", "-File", str(PLUGIN / "scripts" / "install.ps1"), *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "Refusing to run legacy agent-logger install.ps1" in (result.stderr + result.stdout)
    assert (target / "current-version").read_text(encoding="utf-8") == version_value + "\n"
