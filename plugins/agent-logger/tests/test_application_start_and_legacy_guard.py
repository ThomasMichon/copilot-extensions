"""Tests for agent-logger new-footprint __source-start hook and legacy install guards."""

from __future__ import annotations

import ctypes
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import yaml
from agent_procutil import no_window_kwargs, spawn_sync_in_kill_on_close_job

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
        if (
            "Get-ScheduledTask" in script
            and "Register-ScheduledTask" not in script
            and "Unregister-ScheduledTask" not in script
        ):
            out = "null\n" if existing_task is None else json.dumps(existing_task) + "\n"
            return subprocess.CompletedProcess(argv, 0, out, "")
        if "Register-ScheduledTask" in script:
            return subprocess.CompletedProcess(argv, register_rc, "", register_stderr)
        if "Unregister-ScheduledTask" in script:
            return subprocess.CompletedProcess(argv, unregister_rc, "", unregister_stderr)
        raise AssertionError(f"Unexpected PowerShell script: {script}")

    return scripts, runner


def _write_migration_ledger(
    profile: Path, *, task_name: str, command: str,
) -> Path:
    ledger = profile / ".copilot-extensions" / "footprint-migration" / "registrations.json"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    full_name = f"\\{task_name}"
    ledger.write_text(
        json.dumps({
            "schema": "copilot-extensions.footprint-migration-registrations",
            "version": 1,
            "held": {
                f"scheduled-task:{full_name}": {
                    "kind": "scheduled-task",
                    "name": full_name,
                    "command": command,
                    "apps": ["agent-logger"],
                    "side": "legacy",
                    "restoreOn": "legacy",
                    "restore": {},
                    "heldBy": "mig-001",
                },
            },
        }),
        encoding="utf-8",
    )
    return ledger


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
    res = application_start.reconcile_windows_scheduled_task(tmp_path, runner=runner)
    assert res == "preserved"
    assert scripts == []


def test_reconcile_enabled_registers_migrates_held_legacy_task_and_preserves_selectors(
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

    # 2. Migration-held disabled legacy task with custom config & registry paths ->
    #    re-enabled, migrated, and preserves AGENT_LOGGER_REPO_CONFIG / AGENT_WORKTREES_REPOS_YAML!
    legacy_ps1 = legacy / "bin" / "session-sync-task.ps1"
    legacy_ps1.parent.mkdir(parents=True)
    custom_cfg = r"C:\Team's Config\agent-logger.yaml"
    custom_repos = r"C:\Data\repos.yaml"
    legacy_ps1.write_text(
        "# legacy launcher\n"
        f"$env:AGENT_LOGGER_REPO_CONFIG = '{custom_cfg.replace(chr(39), chr(39) * 2)}'\n"
        f"$env:AGENT_WORKTREES_REPOS_YAML = '{custom_repos}'\n",
        encoding="utf-8-sig",
    )
    legacy_exec = str(legacy / "bin" / "bootstrap-capture.exe")
    legacy_args = (
        f'--task 1515000 15000 "{legacy / "logs" / "session-sync.log"}" '
        f'"{legacy}" "C:\\Program Files\\PowerShell\\7\\pwsh.exe" '
        f'-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{legacy_ps1}"'
    )
    legacy_task = {
        "task_name": "Agent Logger Session Sync",
        "task_path": "\\",
        "state": "Disabled",
        "enabled": False,
        "logon_type": "Interactive",
        "actions": [{"execute": legacy_exec, "arguments": legacy_args, "directory": ""}],
    }
    _write_migration_ledger(
        profile,
        task_name="Agent Logger Session Sync",
        command=f"{legacy_exec} {legacy_args}",
    )
    scripts, runner = _make_fake_ps_runner(existing_task=legacy_task)
    assert application_start.reconcile_windows_scheduled_task(home, runner=runner) == "updated"
    assert len(scripts) == 2
    assert "Register-ScheduledTask" in scripts[1]
    extracted = application_start.extract_preserved_env_from_launcher(launcher)
    assert extracted == {
        "AGENT_LOGGER_REPO_CONFIG": custom_cfg,
        "AGENT_WORKTREES_REPOS_YAML": custom_repos,
    }

    # 3. Already-current enabled new-footprint task -> idempotent no-op, refreshes launcher
    #    while keeping previously preserved selectors intact!
    current_task = {
        "task_name": "Agent Logger Session Sync",
        "task_path": "\\",
        "state": "Ready",
        "enabled": True,
        "logon_type": "Interactive",
        "actions": [{
            "execute": str(pythonw),
            "arguments": f'-I -B -X utf8 "{launcher}"',
            "directory": "",
        }],
    }
    launcher.write_text(
        launcher.read_text(encoding="utf-8") + "\n# stale marker\n", encoding="utf-8",
    )
    scripts, runner = _make_fake_ps_runner(existing_task=current_task)
    assert application_start.reconcile_windows_scheduled_task(home, runner=runner) == "unchanged"
    assert len(scripts) == 1
    assert "# stale marker" not in launcher.read_text(encoding="utf-8")
    assert application_start.extract_preserved_env_from_launcher(launcher) == {
        "AGENT_LOGGER_REPO_CONFIG": custom_cfg,
        "AGENT_WORKTREES_REPOS_YAML": custom_repos,
    }

    # 4. UTF-8 BOM policy file (as written by Windows PowerShell 5.1) accepted cleanly.
    policy_file = profile / ".copilot-extensions" / "windows-task-policy.json"
    policy_file.write_bytes(
        b"\xef\xbb\xbf"
        + json.dumps({
            "schema": "copilot-extensions.windows-task-policy",
            "version": 1,
            "logon_type": "s4u",
        }).encode("utf-8")
    )
    scripts, runner = _make_fake_ps_runner(existing_task=current_task)
    assert application_start.reconcile_windows_scheduled_task(home, runner=runner) == "updated"
    assert "'S4U'" in scripts[1]


def test_reconcile_preserves_independently_disabled_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    profile = tmp_path / "profile"
    home = profile / ".copilot-extensions" / "apps" / "agent-logger"
    legacy = profile / ".agent-logger"
    home.mkdir(parents=True)
    (home / "config.yaml").write_text("windows_scheduled_task: enabled\n", encoding="utf-8")
    launcher = home / "bin" / "session-sync-task.py"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("# sentinel launcher\n", encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(profile))
    monkeypatch.delenv("COPILOT_EXTENSIONS_WINDOWS_TASK_POLICY", raising=False)

    # 1. Independently disabled legacy task (no migration ledger) -> preserved, launcher untouched.
    legacy_exec = str(legacy / "bin" / "bootstrap-capture.exe")
    legacy_ps1 = legacy / "bin" / "session-sync-task.ps1"
    legacy_args = (
        f'--task 1515000 15000 "{legacy / "logs" / "session-sync.log"}" '
        f'"{legacy}" "C:\\Program Files\\PowerShell\\7\\pwsh.exe" '
        f'-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{legacy_ps1}"'
    )
    disabled_legacy = {
        "task_name": "Agent Logger Session Sync",
        "task_path": "\\",
        "state": "Disabled",
        "enabled": False,
        "logon_type": "Interactive",
        "actions": [{"execute": legacy_exec, "arguments": legacy_args, "directory": ""}],
    }
    scripts, runner = _make_fake_ps_runner(existing_task=disabled_legacy)
    res = application_start.reconcile_windows_scheduled_task(home, runner=runner)
    assert res == "disabled-preserved"
    assert len(scripts) == 1
    assert launcher.read_text(encoding="utf-8") == "# sentinel launcher\n"
    assert "independent hold" in capsys.readouterr().err

    # 2. Independently disabled current new-footprint task (even with legacy ledger entry) ->
    #    preserved, launcher untouched!
    _write_migration_ledger(
        profile,
        task_name="Agent Logger Session Sync",
        command=f"{legacy_exec} {legacy_args}",
    )
    disabled_current = {
        "task_name": "Agent Logger Session Sync",
        "task_path": "\\",
        "state": "Disabled",
        "enabled": False,
        "logon_type": "Interactive",
        "actions": [{
            "execute": str(home / "versions" / "1.0" / ".venv" / "Scripts" / "pythonw.exe"),
            "arguments": f'-I -B -X utf8 "{launcher}"',
            "directory": "",
        }],
    }
    scripts, runner = _make_fake_ps_runner(existing_task=disabled_current)
    res = application_start.reconcile_windows_scheduled_task(home, runner=runner)
    assert res == "disabled-preserved"
    assert len(scripts) == 1
    assert launcher.read_text(encoding="utf-8") == "# sentinel launcher\n"
    assert "independent hold" in capsys.readouterr().err


def test_reconcile_preserves_foreign_task_without_overwriting_launcher_and_handles_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "custom-logger"
    home.mkdir()
    (home / "config.yaml").write_text("windows_scheduled_task: enabled\n", encoding="utf-8")
    launcher = home / "bin" / "session-sync-task.py"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("# operator custom launcher\n", encoding="utf-8")
    slot_pythonw = str(home / "versions" / "1.0" / ".venv" / "Scripts" / "pythonw.exe")
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "profile"))
    monkeypatch.delenv("COPILOT_EXTENSIONS_WINDOWS_TASK_POLICY", raising=False)

    # Foreign task reusing session-sync-task.py with extra arguments -> must not overwrite it.
    foreign_task = {
        "task_name": application_start.task_name_for_root(home),
        "task_path": "\\",
        "state": "Ready",
        "enabled": True,
        "logon_type": "Interactive",
        "actions": [{
            "execute": slot_pythonw,
            "arguments": f'-I -B -X utf8 "{launcher}" --extra-flag',
            "directory": "",
        }],
    }
    scripts, runner = _make_fake_ps_runner(existing_task=foreign_task)
    res = application_start.reconcile_windows_scheduled_task(home, runner=runner)
    assert res == "foreign-preserved"
    assert len(scripts) == 1
    assert launcher.read_text(encoding="utf-8") == "# operator custom launcher\n"
    assert "foreign action" in capsys.readouterr().err

    # Access denied is non-fatal and prints elevated recovery guidance.
    scripts, runner = _make_fake_ps_runner(
        existing_task=None, register_rc=1, register_stderr="Access is denied (0x80070005)",
    )
    res = application_start.reconcile_windows_scheduled_task(home, runner=runner)
    assert res == "access-denied"
    assert "schtasks /Delete" in capsys.readouterr().err

    # Policy absent unregisters owned enabled task, refuses disabled task.
    (home / "config.yaml").write_text("windows_scheduled_task: absent\n", encoding="utf-8")
    owned_enabled = {
        "task_name": application_start.task_name_for_root(home),
        "task_path": "\\",
        "state": "Ready",
        "enabled": True,
        "logon_type": "Interactive",
        "actions": [{
            "execute": slot_pythonw,
            "arguments": f'-I -B -X utf8 "{launcher}"',
            "directory": "",
        }],
    }
    scripts, runner = _make_fake_ps_runner(existing_task=owned_enabled)
    assert application_start.reconcile_windows_scheduled_task(home, runner=runner) == "removed"
    assert "Unregister-ScheduledTask" in scripts[1]

    owned_disabled = {**owned_enabled, "state": "Disabled", "enabled": False}
    _scripts, runner = _make_fake_ps_runner(existing_task=owned_disabled)
    with pytest.raises(RuntimeError, match="disabled"):
        application_start.reconcile_windows_scheduled_task(home, runner=runner)


def _pid_is_alive(pid: int) -> bool:
    if sys.platform == "win32":
        kernel32: Any = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return bool(code.value == 259)  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def test_run_ps_enforces_utf8_encoding_for_non_ascii_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = tmp_path / "Jos\u00e9"
    home = profile / ".copilot-extensions" / "apps" / "agent-logger"
    slot_scripts = home / "versions" / "1.0.0" / ".venv" / "Scripts"
    slot_scripts.mkdir(parents=True)
    pythonw = slot_scripts / "pythonw.exe"
    pythonw.write_bytes(b"")
    (home / "current-version").write_text("1.0.0\n", encoding="utf-8")
    (home / "config.yaml").write_text("windows_scheduled_task: enabled\n", encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(profile))
    monkeypatch.delenv("COPILOT_EXTENSIONS_WINDOWS_TASK_POLICY", raising=False)

    launcher = home / "bin" / "session-sync-task.py"
    observed_kwargs: list[dict[str, Any]] = []
    observed_scripts: list[str] = []

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        observed_scripts.append(argv[-1])
        observed_kwargs.append(kwargs)
        payload = {
            "task_name": "Agent Logger Session Sync",
            "task_path": "\\",
            "state": "Ready",
            "enabled": True,
            "logon_type": "Interactive",
            "actions": [{
                "execute": str(pythonw),
                "arguments": f'-I -B -X utf8 "{launcher}"',
                "directory": "",
            }],
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload) + "\n", "")

    res = application_start.reconcile_windows_scheduled_task(home, runner=runner)
    assert res == "unchanged"
    assert len(observed_scripts) == 1
    assert "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)" in (
        observed_scripts[0]
    )
    assert observed_kwargs[0].get("encoding") == "utf-8"
    assert observed_kwargs[0].get("errors") == "replace"


def test_generated_launcher_resolves_slot_streams_output_and_cleans_descendants_on_timeout(
    tmp_path: Path,
) -> None:
    home = tmp_path / "logger-root"
    bin_dir = "Scripts" if os.name == "nt" else "bin"
    slot_dir = home / "versions" / "1.2.3-dev1" / ".venv" / bin_dir
    slot_dir.mkdir(parents=True)
    fake_py = slot_dir / ("python.exe" if os.name == "nt" else "python")
    fake_py.write_bytes(b"")
    (home / "current-version").write_text("1.2.3-dev1\n", encoding="utf-8")

    launcher = application_start.write_sync_task_launcher(
        home,
        preserved_env={"AGENT_LOGGER_REPO_CONFIG": "/cfg/a.yaml"},
    )
    spec = importlib.util.spec_from_file_location("test_session_sync_task", launcher)
    assert spec is not None and spec.loader is not None
    mod: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod._resolve_python(home) == fake_py
    assert mod._WORK_TIMEOUT_SECONDS == 25 * 60
    assert mod._CLEANUP_RESERVE_SECONDS == 15.0
    assert mod._PRESERVED_ENV == {"AGENT_LOGGER_REPO_CONFIG": "/cfg/a.yaml"}

    # Verify production interpreter flags (-I -B -u -X utf8) stream an ordinary print()
    # without flush=True AND that timeout terminates descendants via the Job/process group.
    grandchild_pid_file = tmp_path / "grandchild.pid"
    captured_argv: list[str] = []
    captured_env: dict[str, str] = {}
    child_code = (
        "import pathlib, subprocess, sys, time; "
        "p = subprocess.Popen("
        "[sys.executable, '-c', 'import time; time.sleep(60)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        f"pathlib.Path({str(grandchild_pid_file)!r}).write_text(str(p.pid), encoding='utf-8'); "
        "print('streamed-before-timeout'); "
        "time.sleep(30)"
    )

    def slow_spawn(argv: list[str], **kwargs: Any) -> Any:
        captured_argv.extend(argv)
        captured_env.update(kwargs.get("env") or {})
        # Keep the exact production interpreter flags (everything between exe and '-m').
        m_idx = argv.index("-m")
        flags = argv[1:m_idx]
        return spawn_sync_in_kill_on_close_job(
            [sys.executable, *flags, "-c", child_code],
            **kwargs,
        )

    mod._WORK_TIMEOUT_SECONDS = 2.5
    mod._CLEANUP_RESERVE_SECONDS = 5.0
    mod.spawn_sync_in_kill_on_close_job = slow_spawn
    rc = mod.main()
    assert rc == 124
    assert "-I" in captured_argv and "-u" in captured_argv
    assert captured_env.get("AGENT_LOGGER_REPO_CONFIG") == "/cfg/a.yaml"
    log_text = (home / "logs" / "session-sync.log").read_text(encoding="utf-8")
    assert "streamed-before-timeout" in log_text
    assert "timeout after 2.5s" in log_text
    assert "exit=124" in log_text

    assert grandchild_pid_file.is_file(), "child did not spawn grandchild before timeout"
    grandchild_pid = int(grandchild_pid_file.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 3.0
    while _pid_is_alive(grandchild_pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _pid_is_alive(grandchild_pid), f"grandchild {grandchild_pid} survived timeout"


_GUARD_MODES = ["explicit-apps-path", "explicit-slot-json", "default-new-footprint"]
_STRIP_ENV_PREFIXES = (
    "COPILOT_PLUGIN_",
    "COPILOT_EXTENSIONS_CONTEXT",
    "COPILOT_EXTENSIONS_COMMAND_",
)


@pytest.mark.skipif(
    os.name != "nt" or shutil.which("pwsh") is None,
    reason="Windows PowerShell required",
)
@pytest.mark.parametrize("mode", _GUARD_MODES)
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
        selector = profile / ".copilot-extensions" / "install-footprint"
        selector.write_text("new\n", encoding="utf-8")
        target = apps_root
        args = ["install"]

    env = {
        **os.environ,
        "USERPROFILE": str(profile),
        "HOME": str(profile),
    }
    for key in tuple(env):
        if key.startswith(_STRIP_ENV_PREFIXES):
            env.pop(key)

    script = str(PLUGIN / "scripts" / "install.ps1")
    result = subprocess.run(
        [pwsh, "-NoProfile", "-NonInteractive", "-File", script, *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        **no_window_kwargs(),
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "Refusing to run legacy agent-logger install.ps1" in (result.stderr + result.stdout)
    assert (target / "current-version").read_text(encoding="utf-8") == version_value + "\n"


@pytest.mark.skipif(
    os.name != "posix" or shutil.which("bash") is None,
    reason="POSIX bash required",
)
@pytest.mark.parametrize("mode", _GUARD_MODES)
def test_legacy_install_sh_refuses_new_footprint_without_overwriting_current_version(
    tmp_path: Path, mode: str,
) -> None:
    bash = shutil.which("bash")
    assert bash is not None
    profile = tmp_path / "home"
    apps_root = profile / ".copilot-extensions" / "apps" / "agent-logger"
    version_value = "0.8.49-dev1+source.deadbeef"

    if mode == "explicit-apps-path":
        target = apps_root
        target.mkdir(parents=True)
        (target / "current-version").write_text(version_value + "\n", encoding="utf-8")
        args = ["install", "--install-dir", str(target)]
    elif mode == "explicit-slot-json":
        target = tmp_path / "custom-app-root"
        slot = target / "versions" / version_value
        slot.mkdir(parents=True)
        (slot / "application.json").write_text('{"name":"agent-logger"}\n', encoding="utf-8")
        (target / "current-version").write_text(version_value + "\n", encoding="utf-8")
        args = ["update", "--install-dir", str(target)]
    else:
        apps_root.mkdir(parents=True)
        (apps_root / "current-version").write_text(version_value + "\n", encoding="utf-8")
        selector = profile / ".copilot-extensions" / "install-footprint"
        selector.write_text("new\n", encoding="utf-8")
        target = apps_root
        args = ["install"]

    env = {
        **os.environ,
        "HOME": str(profile),
    }
    for key in tuple(env):
        if key.startswith(_STRIP_ENV_PREFIXES):
            env.pop(key)

    result = subprocess.run(
        [bash, str(PLUGIN / "scripts" / "install.sh"), *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "Refusing to run legacy agent-logger install.sh" in (result.stderr + result.stdout)
    assert (target / "current-version").read_text(encoding="utf-8") == version_value + "\n"
