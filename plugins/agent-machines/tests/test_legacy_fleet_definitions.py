"""Historical action recognition never substitutes for scheduler ownership proof."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import cast

import pytest

from agent_machines import fleet_update_tasks, scheduler_retirement
from agent_machines import legacy_fleet_definitions as definitions


def tasks_for(platform: str) -> SimpleNamespace:
    return SimpleNamespace(
        sys=SimpleNamespace(platform=platform),
        _systemd_quote=fleet_update_tasks._systemd_quote,
        _linux_exec_start=lambda tier, *, home: "/prepared/agent-machines fleet-update run",
        task_action_arguments=lambda tier, *, home: (
            r"--headless cmd.exe /c C:\Prepared\agent-machines.cmd fleet-update run --tier sweep"
        ),
    )


def linux_home(text: str) -> Path:
    """Use a virtual POSIX home without requiring a POSIX filesystem host."""
    return cast(Path, PurePosixPath(text))


@pytest.mark.parametrize("marked", [False, True])
@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_historical_manager_uses_addressed_home_not_path(
    platform: str, marked: bool,
) -> None:
    home = Path("C:/Users/Example User") if platform == "win32" else linux_home("/home/example user")
    expected = (
        r"C:\Users\Example User\.local\bin\worktree-manager.cmd"
        if platform == "win32"
        else "/home/example user/.local/bin/worktree-manager"
    )
    parts = definitions.historical_manager_parts(tasks_for(platform), home=home, marked=marked)
    assert parts == [expected, "update"] + (
        ["--automatic-trigger", "legacy-agent-machines"] if marked else []
    )


def test_historical_home_default_is_resolved_without_creating_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "absent"
    monkeypatch.setattr(Path, "home", lambda: home)
    assert definitions.historical_manager_parts(tasks_for("linux"), home=None, marked=False) == [
        str(home / ".local/bin/worktree-manager"), "update",
    ]
    assert not home.exists()


def test_historical_windows_quotes_spaced_home_and_preserves_marker() -> None:
    arguments = definitions.historical_windows_arguments(
        tasks_for("win32"), home=Path("C:/Users/Example User"),
    )
    baseline = r'--headless cmd.exe /c "C:\Users\Example User\.local\bin\worktree-manager.cmd" update'
    assert arguments == (
        baseline,
        baseline + " --automatic-trigger legacy-agent-machines",
        baseline + " --auto",
        baseline + ' "--auto"',
    )


@pytest.mark.parametrize("marked", [False, True])
@pytest.mark.parametrize("with_path", [False, True])
def test_historical_linux_recognizes_each_complete_body(
    marked: bool, with_path: bool,
) -> None:
    tasks = tasks_for("linux")
    home = linux_home("/home/example user")
    environment = (
        'Environment="PATH=/home/example user/.local/bin:/usr/local/sbin:/usr/local/bin:'
        '/usr/sbin:/usr/bin:/sbin:/bin"\n' if with_path else ""
    )
    marker = " --automatic-trigger legacy-agent-machines" if marked else ""
    body = (
        "[Unit]\nDescription=agent-machines unattended fleet-update sweep "
        "(daily worktree-manager update)\n\n[Service]\nType=oneshot\n"
        f"WorkingDirectory=/home/example user/.agent-machines\n{environment}"
        f'ExecStart="/home/example user/.local/bin/worktree-manager" update{marker}\n'
    )
    bodies = definitions.historical_linux_bodies(tasks, home=home)
    assert len(bodies) == 6
    assert body in bodies
    assert definitions.classify_fleet_trigger(tasks, body, home=home, windows=False) == (
        "direct-manager-marked" if marked else "direct-manager-preflag"
    )


@pytest.mark.parametrize("marked", [False, True])
def test_windows_action_classification_normalizes_only_executable_case(marked: bool) -> None:
    tasks = tasks_for("win32")
    home = Path("C:/Users/Example")
    arguments = definitions.historical_windows_arguments(tasks, home=home)[int(marked)]
    assert definitions.classify_fleet_trigger(
        tasks, arguments.replace(r"C:\Users\Example", r"c:\USERS\EXAMPLE"), home=home, windows=True,
    ) == ("direct-manager-marked" if marked else "direct-manager-preflag")


@pytest.mark.parametrize("windows", [False, True])
def test_current_action_is_supplied_by_scheduler_owner(windows: bool) -> None:
    tasks = tasks_for("win32" if windows else "linux")
    action = (
        r"--headless CMD.EXE /c c:\PREPARED\AGENT-MACHINES.CMD fleet-update run --tier sweep" if windows
        else "ExecStart=/prepared/agent-machines fleet-update run\n"
    )
    assert definitions.classify_fleet_trigger(tasks, action, home=None, windows=windows) == "am-wrapper"


@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize("change", ["other-home", "extra-arg", "extra-command", "missing-action"])
def test_unknown_action_does_not_match(windows: bool, change: str) -> None:
    tasks = tasks_for("win32" if windows else "linux")
    home = Path("C:/Users/Example") if windows else linux_home("/home/example")
    action = (
        definitions.historical_windows_arguments(tasks, home=home)[0] if windows
        else f"ExecStart={home}/.local/bin/worktree-manager update\n"
    )
    if change == "other-home":
        action = action.replace("Example" if windows else "example", "Other" if windows else "other")
    elif change == "extra-arg":
        action = action.rstrip("\n") + " --unknown\n"
    elif change == "extra-command":
        action = action.rstrip("\n") + " && foreign-command\n"
    else:
        action = ""
    assert definitions.classify_fleet_trigger(tasks, action, home=home, windows=windows) is None


@pytest.mark.parametrize("second", ["", "/foreign", "/home/example/.local/bin/worktree-manager update"])
def test_linux_duplicate_execstart_is_ambiguous(second: str) -> None:
    content = f"ExecStart=/home/example/.local/bin/worktree-manager update\nExecStart={second}\n"
    assert definitions.classify_fleet_trigger(
        tasks_for("linux"), content, home=linux_home("/home/example"), windows=False,
    ) is None


def test_linux_action_classification_does_not_attest_full_unit() -> None:
    content = "[Service]\nExecStart=/home/example/.local/bin/worktree-manager update\nUser=foreign\n"
    assert definitions.classify_fleet_trigger(
        tasks_for("linux"), content, home=linux_home("/home/example"), windows=False,
    ) == "direct-manager-preflag"
    assert content not in definitions.historical_linux_bodies(
        tasks_for("linux"), home=linux_home("/home/example"),
    )


@pytest.mark.parametrize(
    "original,replacement",
    [
        ("update", "UPDATE"),
        ("--automatic-trigger", "--AUTOMATIC-TRIGGER"),
        ("legacy-agent-machines", "LEGACY-AGENT-MACHINES"),
    ],
)
def test_windows_historical_arguments_preserve_case(original: str, replacement: str) -> None:
    tasks = tasks_for("win32")
    home = Path("C:/Users/Example")
    action = definitions.historical_windows_arguments(tasks, home=home)[1]
    assert definitions.classify_fleet_trigger(
        tasks, action.replace(original, replacement), home=home, windows=True,
    ) is None


@pytest.mark.parametrize("argument", ["fleet-update", "run", "--tier", "sweep"])
def test_windows_current_arguments_preserve_case(argument: str) -> None:
    tasks = tasks_for("win32")
    action = tasks.task_action_arguments("sweep", home=None)
    assert definitions.classify_fleet_trigger(
        tasks, action.replace(argument, argument.upper()), home=None, windows=True,
    ) is None


@pytest.mark.parametrize("flag", ["--auto", '"--auto"'])
def test_preceding_windows_auto_writer_remains_recognized(flag: str) -> None:
    tasks = tasks_for("win32")
    home = Path("C:/Users/Example User")
    action = (
        r'--headless cmd.exe /c "C:\Users\Example User\.local\bin\worktree-manager.cmd"'
        f" update {flag}"
    )
    assert definitions.classify_fleet_trigger(
        tasks, action, home=home, windows=True,
    ) == "direct-manager-auto"
    assert action in scheduler_retirement.owned_windows_arguments(
        "fleet", tasks, "sweep", home=home,
    )
    for suffix in (" --unknown", " && foreign-command"):
        assert definitions.classify_fleet_trigger(
            tasks, action + suffix, home=home, windows=True,
        ) is None


@pytest.mark.parametrize("with_path", [False, True])
def test_preceding_linux_auto_writer_requires_complete_body(with_path: bool) -> None:
    tasks = tasks_for("linux")
    home = linux_home("/home/example user")
    environment = (
        'Environment="PATH=/home/example user/.local/bin:/usr/local/sbin:/usr/local/bin:'
        '/usr/sbin:/usr/bin:/sbin:/bin"\n' if with_path else ""
    )
    body = (
        "[Unit]\nDescription=agent-machines unattended fleet-update sweep "
        "(daily worktree-manager update)\n\n[Service]\nType=oneshot\n"
        f"WorkingDirectory=/home/example user/.agent-machines\n{environment}"
        'ExecStart="/home/example user/.local/bin/worktree-manager" update --auto\n'
    )
    assert definitions.classify_fleet_trigger(
        tasks, body, home=home, windows=False,
    ) == "direct-manager-auto"
    bodies = definitions.historical_linux_bodies(tasks, home=home)
    assert body in bodies
    assert body + "User=foreign\n" not in bodies
    assert body.replace(" --auto", " --auto --unknown") not in bodies
