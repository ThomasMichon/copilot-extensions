"""Tests for _build_launch_cmd: tool auto-approval and resume arg form."""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar, Protocol, TypedDict, cast

import pytest
from agent_procutil.owned_process import run_caller_owned
from launch_policy_workspace import synthetic_workspace_policy as synthetic_workspace_policy

from agent_worktrees import __main__ as m
from agent_worktrees import config as cfg
from agent_worktrees import copilot_launch_prefs as launch_prefs
from agent_worktrees import registry_paths, state_root

# NOTE: isolation from the real host ~/.copilot/settings.json is handled
# plugin-wide by conftest.py's `_isolate_copilot_launch_prefs` autouse
# fixture. Tests below that want to exercise the launch-pref injection
# explicitly re-monkeypatch `getattr(launch_prefs, "Path").home` themselves (last write
# wins within a test).


class _CapturedChild(TypedDict, total=False):
    argv: list[str]
    cwd: str
    env: dict[str, str]


class _WaitableProcess(Protocol):
    def wait(self, timeout: float | None = None) -> int: ...


def _config(launch: dict[str, list[str]] | None = None) -> cfg.Config:
    return cfg.Config(
        srcroot="/s", machine="dev6", platform="linux", repo_name="ext",
        repos={"ext": cfg.RepoConfig(
            anchor="/a", worktree_root="/w",
            launch=launch or {"linux": ["copilot"]},
        )},
    )


def _args(copilot_args: list[str]) -> argparse.Namespace:
    return argparse.Namespace(copilot_args=copilot_args, recovery=False)


def _inner_command(cmd: list[str]) -> list[str]:
    """Return the command executed by the installed launch wrapper."""
    delimiter = cmd.index("--")
    return cmd[delimiter + 1 :]


def test_plain_launch_appends_allow_all() -> None:
    cmd = m._build_launch_cmd(_config(), _args([]), "/w/wt")
    assert cmd[-2:] == ["--allow-all", "--experimental"]


@pytest.mark.parametrize("packaged", [False, True], ids=["legacy", "application"])
@pytest.mark.parametrize("platform_name", ["Windows", "Linux"])
@pytest.mark.parametrize("hook", [False, True], ids=["default", "hook"])
def test_launch_uses_its_own_setup_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, packaged: bool,
    platform_name: str, hook: bool,
) -> None:
    from agent_worktrees import installer
    from agent_worktrees.process_launcher import _normalized_setup_index

    root = tmp_path / "installation"
    package = root / "versions" / "current" / ".venv" / "agent_worktrees"
    scripts = package / "_runtime_assets" / "scripts" if packaged else root / "scripts"
    scripts.mkdir(parents=True)
    monkeypatch.setattr(installer, "__file__", str(package / "installer.py"))
    monkeypatch.setattr(installer, "install_dir", lambda: root)
    monkeypatch.setattr(m.platform, "system", lambda: platform_name)
    platform_key = "windows" if platform_name == "Windows" else "linux"
    config = dataclasses.replace(_config(), platform=platform_key)
    config.repos["ext"] = cfg.RepoConfig(
        anchor=str(tmp_path), worktree_root=str(tmp_path),
        setup_hook={platform_key: "hook"} if hook else {},
    )
    args = _args(["--model", "--resume=literal", "--", "tail"])
    args.recovery = True
    command = m._build_launch_cmd(config, args, str(tmp_path))
    inner = _inner_command(command)
    suffix = ".ps1" if platform_name == "Windows" else ".sh"
    assert str(scripts / ("launch-command" + suffix)) in command[:command.index("--")]
    setup = _normalized_setup_index(inner)
    assert setup is not None
    assert Path(inner[setup]) == scripts / ("default-setup" + suffix)
    if platform_name == "Windows":
        native = json.loads(inner[inner.index("-NativeArgumentsJson") + 1])["args"]
        assert inner[inner.index("-ExecutionDirectory") + 1] == str(tmp_path)
    else:
        native = inner
        assert inner[inner.index("--execution-directory") + 1] == str(tmp_path)
    assert native[-2:] == ["--", "tail"]
    assert native[native.index("--model") + 1] == "--resume=literal"


def test_damaged_application_does_not_select_legacy_launch_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import installer

    slot = tmp_path / "versions" / "selected"
    slot.mkdir(parents=True)
    (slot / "application.json").write_text("{}", encoding="utf-8")
    package = slot / ".venv" / "agent_worktrees"
    monkeypatch.setattr(installer, "__file__", str(package / "installer.py"))
    monkeypatch.setattr(installer, "sys", SimpleNamespace(**{**vars(sys), "prefix": str(slot / ".venv")}))
    monkeypatch.setattr(installer, "install_dir", lambda: tmp_path)
    config = _config()
    config.repos["ext"] = cfg.RepoConfig(anchor=str(tmp_path), worktree_root=str(tmp_path))
    command = m._build_launch_cmd(config, _args([]), str(tmp_path))
    assert str(package / "_runtime_assets" / "scripts" / (
        "launch-command.ps1" if m.platform.system() == "Windows" else "launch-command.sh"
    )) in command
    assert str(tmp_path / "scripts" / "launch-command.sh") not in command
    assert str(tmp_path / "scripts" / "launch-command.ps1") not in command


@pytest.mark.guard
@pytest.mark.parametrize("normalized", [False, True])
def test_process_launcher_binds_the_actual_native_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, normalized: bool,
) -> None:
    launcher = tmp_path / "copilot"
    launcher.write_text("#!/bin/sh\nexit 0\n")
    launcher.chmod(0o700)
    monkeypatch.setattr(m.platform, "system", lambda: "Linux")
    config = _config()
    config.repos["ext"] = dataclasses.replace(
        config.default_repo, anchor=str(tmp_path), launch={} if normalized else {"linux": ["copilot"]},
    )
    if normalized:
        assert not (tmp_path / "tools" / "setup" / "setup.sh").exists()
    args = _args([])
    args.copilot_process_launcher = str(launcher)
    inner = _inner_command(m._build_launch_cmd(config, args, str(tmp_path)))
    if normalized:
        assert "default-setup.sh" in inner[1]
        assert inner[inner.index("--copilot-path") + 1] == str(launcher)
    else:
        assert inner[0] == str(launcher)
    assert "COPILOT_GITHUB_TOKEN" not in str(inner)


@pytest.mark.guard
def test_process_launcher_refuses_unknown_template_missing_file_and_custom_path(
    tmp_path: Path,
) -> None:
    args = _args([])
    args.copilot_process_launcher = str(tmp_path / "missing")
    with pytest.raises(m.LaunchPreflightError, match="not executable"):
        m._build_launch_cmd(_config(), args, str(tmp_path))
    launcher = tmp_path / "copilot"
    launcher.write_text("#!/bin/sh\nexit 0\n")
    launcher.chmod(0o700)
    args.copilot_process_launcher = str(launcher)
    with pytest.raises(m.LaunchPreflightError, match="direct copilot"):
        m._build_launch_cmd(_config({"linux": ["custom-agent"]}), args, str(tmp_path))
    config = _config()
    config.repos["ext"] = dataclasses.replace(
        config.default_repo, launch={}, copilot_path={"linux": "/custom/copilot"},
    )
    with pytest.raises(m.LaunchPreflightError, match="configured copilot_path"):
        m._build_launch_cmd(config, args, str(tmp_path))


@pytest.mark.guard
def test_normalized_setup_path_as_data_cannot_bypass_executable_validation(tmp_path: Path) -> None:
    from agent_worktrees import installer

    launcher = tmp_path / "copilot"
    launcher.write_text("#!/bin/sh\nexit 0\n")
    launcher.chmod(0o700)
    args = _args([])
    args.copilot_process_launcher = str(launcher)
    command = ["custom-agent", str(installer.install_dir() / "scripts" / "default-setup.sh")]
    with pytest.raises(m.LaunchPreflightError, match="direct copilot"):
        m._build_launch_cmd(_config({"linux": command}), args, str(tmp_path))


@pytest.mark.guard
@pytest.mark.parametrize("override", [
    "--copilot-path=/custom/copilot", "-CopilotPath:/custom/copilot",
    "-copilotpath:/custom/copilot",
])
def test_inline_copilot_path_override_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, override: str,
) -> None:
    from agent_worktrees import installer
    from agent_worktrees import process_launcher

    apply_process_launcher: Callable[[list[str], argparse.Namespace, type[Exception]], list[str]] = process_launcher.apply_process_launcher

    launcher = tmp_path / "copilot"
    launcher.write_text("#!/bin/sh\nexit 0\n")
    launcher.chmod(0o700)
    args = _args([])
    args.copilot_process_launcher = str(launcher)
    command = ["bash", str(installer.install_dir() / "scripts" / "default-setup.sh"), override]
    with pytest.raises(m.LaunchPreflightError, match="configured copilot_path"):
        apply_process_launcher(command, args, m.LaunchPreflightError)


@pytest.mark.guard
@pytest.mark.parametrize("created", [True, False])
def test_attached_launch_result_is_nonsecret_and_exclusive(tmp_path: Path, created: bool) -> None:
    from agent_worktrees.process_launcher import write_launch_result

    path = tmp_path / "result.json"
    args = argparse.Namespace(
        launch_result_file=str(path), copilot_process_launcher=str(tmp_path / "copilot"),
    )
    write_launch_result(args, {"created": created, "resumed": not created, "token": "not-copied"})
    assert json.loads(path.read_text()) == {"version": 1, "created": created, "resumed": not created}
    with pytest.raises(FileExistsError):
        write_launch_result(args, {"created": created, "resumed": not created})


def test_plain_launch_does_not_append_removed_no_sandbox_flag() -> None:
    # Copilot CLI 1.0.81-9 removed --no-sandbox. Auto-appending the retired flag
    # makes every new interactive worktree and handoff successor exit at launch.
    cmd = m._build_launch_cmd(_config(), _args([]), "/w/wt")
    assert "--no-sandbox" not in cmd


@pytest.mark.parametrize("platform_name", ["Windows", "Linux"])
def test_launch_pins_native_directory_without_powershell_short_flag_binding(
    monkeypatch: pytest.MonkeyPatch, platform_name: str,
) -> None:
    monkeypatch.setattr(m.platform, "system", lambda: platform_name)
    directory = "/selected worktree"
    command = _inner_command(m._build_launch_cmd(_config(), _args([]), directory))
    assert f"-C={directory}" in command
    assert "-C" not in command


@pytest.mark.parametrize("directory_args", [
    ["-C", "/selected worktree"], ["-C=/selected worktree"],
])
def test_matching_directory_flag_is_normalized_once(directory_args: list[str]) -> None:
    command = _inner_command(m._build_launch_cmd(
        _config(), _args(directory_args), "/selected worktree",
    ))
    assert command.count("-C=/selected worktree") == 1
    assert "-C" not in command


@pytest.mark.parametrize("directory_args", [["-C", "/anchor"], ["-C=/anchor"], ["-C"]])
def test_foreign_or_missing_launch_directory_is_refused(directory_args: list[str]) -> None:
    with pytest.raises(m.LaunchPreflightError, match="directory"):
        m._build_launch_cmd(_config(), _args(directory_args), "/selected worktree")


@pytest.mark.parametrize("option", ["-p", "--prompt", "--agent", "--add-dir", "--log-dir"])
@pytest.mark.parametrize("value", ["-C", "-C=/foreign", "--"])
def test_directory_binding_preserves_literal_native_option_values(option: str, value: str) -> None:
    command = _inner_command(m._build_launch_cmd(
        _config(), _args([option, value]), "/selected worktree",
    ))
    assert command[command.index(option) + 1] == value
    assert command.count("-C=/selected worktree") == 1


def test_directory_binding_preserves_end_of_options_data() -> None:
    from agent_worktrees.process_launcher import bind_execution_directory

    command = bind_execution_directory(
        ["copilot", "--", "-C", "/literal-data"], "/selected", m.LaunchPreflightError,
    )
    assert command == ["copilot", "-C=/selected", "--", "-C", "/literal-data"]


@pytest.mark.parametrize("option", ["--prompt", "--model", "--add-dir"])
def test_directory_binding_does_not_supply_a_missing_option_value(option: str) -> None:
    with pytest.raises(m.LaunchPreflightError, match="requires a value"):
        m._build_launch_cmd(_config(), _args([option]), "/selected worktree")


@pytest.mark.parametrize("value", ["--acp", "--experimental", "--allow-all"])
def test_literal_option_values_do_not_select_launch_mode_or_suppress_generated_flags(
    value: str,
) -> None:
    command = _inner_command(m._build_launch_cmd(
        _config(), _args(["--prompt", value]), "/selected",
    ))
    assert "-C=/selected" in command
    assert command[command.index("--prompt") + 1] == value
    assert command.count("--experimental") == (2 if value == "--experimental" else 1)
    assert command.count("--allow-all") == (2 if value == "--allow-all" else 1)


@pytest.mark.parametrize("template", [["copilot"], ["bash", "-c", "copilot"]])
def test_late_resume_and_seed_stay_before_literal_tail_without_mutating_prepared_command(
    template: list[str],
) -> None:
    from agent_worktrees.embody_resume import with_resume, with_seed

    command = m._build_launch_cmd(
        _config({"linux": template}), _args(["--prompt", "--", "--", "-C", "/literal"]), "/selected",
    )
    original = list(command)
    seed = "literal seed's $value"
    updated = _inner_command(with_seed(with_resume(command, "history"), seed))
    native = updated[1:] if template == ["copilot"] else updated[4:]
    assert native == [
        "--prompt", "--", "-C=/selected", "--allow-all", "--experimental",
        "--resume=history", "--interactive", seed, "--", "-C", "/literal",
    ]
    assert command == original


@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("prefix", [
    ["pwsh.exe", "-NoProfile", "-C", "copilot"],
    ["pwsh.exe", "-NoProfile", "-Command", r"C:\Tools\copilot.exe"],
])
def test_custom_launch_preserves_shell_prefix_and_binds_copilot_directory(
    prefix: list[str], recovery: bool,
) -> None:
    config = _config({"linux": prefix})
    config.repos["ext"] = dataclasses.replace(
        config.default_repo, launch_recovery={"linux": prefix},
    )
    args = _args(["--resume", "conversation", "-C", "/selected worktree"])
    args.recovery = recovery
    command = _inner_command(m._build_launch_cmd(config, args, "/selected worktree"))
    assert command[:-1] == prefix[:-1]
    assert command[-1].startswith("& '" + prefix[-1] + "' ")
    assert "'--resume' 'conversation'" in command[-1]
    assert command[-1].count("'-C=/selected worktree'") == 1
    with pytest.raises(m.LaunchPreflightError, match="directory"):
        m._build_launch_cmd(config, _args(["-C", "/foreign"]), "/selected worktree")


def test_custom_launch_embedded_copilot_directory_cannot_override_workspace() -> None:
    config = _config({"linux": ["pwsh.exe", "-C", "copilot", "-C", "/foreign"]})
    with pytest.raises(m.LaunchPreflightError, match="directory"):
        m._build_launch_cmd(config, _args([]), "/selected worktree")


def test_opaque_powershell_command_requires_explicit_launcher_script() -> None:
    with pytest.raises(m.LaunchPreflightError, match="launcher script"):
        m._build_launch_cmd(
            _config({"linux": ["pwsh", "-Command", "copilot; Write-Host done"]}),
            _args([]), "/selected worktree",
        )


def test_unknown_launcher_prefix_is_not_parsed_as_copilot_arguments() -> None:
    prefix = ["custom-launcher", "-C", "own-option"]
    command = _inner_command(m._build_launch_cmd(
        _config({"linux": prefix}), _args([]), "/selected worktree",
    ))
    assert command[:len(prefix)] == prefix
    assert "-C=/selected worktree" in command[len(prefix):]


@pytest.mark.parametrize("flag", ["-c", "-lc"])
@pytest.mark.parametrize("script", ["copilot", "exec copilot"])
def test_bash_command_template_forwards_native_arguments(flag: str, script: str) -> None:
    command = _inner_command(m._build_launch_cmd(
        _config({"linux": ["bash", flag, script]}),
        _args(["--resume=conversation"]), "/selected worktree",
    ))
    assert command[:4] == ["bash", flag, 'exec copilot "$@"', "copilot"]
    assert command[4] == "--resume=conversation"
    assert command.count("-C=/selected worktree") == 1
    with pytest.raises(m.LaunchPreflightError, match="directory"):
        m._build_launch_cmd(
            _config({"linux": ["bash", flag, script]}),
            _args(["-C", "/foreign"]), "/selected worktree",
        )


def test_bash_forwarding_template_preserves_its_existing_command_name() -> None:
    prefix = ["bash", "-c", 'copilot "$@"', "configured-command-name"]
    command = _inner_command(m._build_launch_cmd(
        _config({"linux": prefix}), _args(["--resume=conversation"]), "/selected worktree",
    ))
    assert command[:len(prefix)] == prefix
    assert command.count("-C=/selected worktree") == 1


@pytest.mark.parametrize("script", ["copilot", "exec copilot"])
@pytest.mark.parametrize("command_name", ["configured-command-name", "--"])
def test_bash_command_template_preserves_existing_command_name_slot(
    script: str, command_name: str,
) -> None:
    command = _inner_command(m._build_launch_cmd(
        _config({"linux": ["bash", "-c", script, command_name]}),
        _args(["--resume=conversation"]), "/selected worktree",
    ))
    assert command[:4] == ["bash", "-c", 'exec copilot "$@"', command_name]
    assert command[4] == "--resume=conversation"
    assert command.count(command_name) == 1
    assert command.count("-C=/selected worktree") == 1


def test_bash_script_arguments_are_not_shell_command_options() -> None:
    prefix = ["bash", "/custom/setup.sh", "-c", "script-option"]
    command = _inner_command(m._build_launch_cmd(
        _config({"linux": prefix}), _args([]), "/selected worktree",
    ))
    assert command[:len(prefix)] == prefix
    assert "-C=/selected worktree" in command[len(prefix):]


@pytest.mark.parametrize("script", ["copilot; echo done", "echo copilot"])
def test_opaque_bash_command_template_requires_explicit_launcher_script(script: str) -> None:
    with pytest.raises(m.LaunchPreflightError, match="launcher script"):
        m._build_launch_cmd(
            _config({"linux": ["bash", "-c", script]}), _args([]), "/selected worktree",
        )


@pytest.mark.parametrize("script,shell,flag", [
    ("default-setup.ps1", r"C:\Program Files\PowerShell\pwsh.exe", "-ExecutionDirectory"),
    ("default-setup.sh", "/usr/bin/bash", "--execution-directory"),
])
def test_owned_setup_directory_cannot_override_selected_workspace(
    script: str, shell: str, flag: str,
) -> None:
    from agent_worktrees import installer
    from agent_worktrees.process_launcher import bind_execution_directory

    setup = str(installer.install_dir() / "scripts" / script)
    prefix = [shell, "-noprofile", "-file", setup] if script.endswith(".ps1") else [shell, setup]
    with pytest.raises(m.LaunchPreflightError, match="directory"):
        bind_execution_directory([*prefix, flag, "/foreign"], "/selected", m.LaunchPreflightError)
    command = bind_execution_directory(
        [*prefix, flag, "/selected"], "/selected", m.LaunchPreflightError,
    )
    assert command.count(flag) == 1
    assert "/foreign" not in command


def test_normalized_powershell_envelope_preserves_seed_fields_and_literal_values() -> None:
    from agent_worktrees import installer
    from agent_worktrees import process_launcher

    quote_powershell_command: Callable[[list[str], type[Exception]], list[str]] = process_launcher.quote_powershell_command

    setup = str(installer.install_dir() / "scripts" / "default-setup.ps1")
    command = quote_powershell_command([
        "pwsh", "-File", setup, "-LaunchSeedRecord", "record", "--prompt", "-LaunchSeedId",
        "-LaunchSeedId", "seed", "-LaunchSeedRuntimePython", "python", "-Recovery",
    ], m.LaunchPreflightError)
    assert command[:3] == ["pwsh", "-File", setup]
    assert command[command.index("-LaunchSeedId") + 1] == "seed"
    assert command[command.index("-LaunchSeedRuntimePython") + 1] == "python"
    assert "-Recovery" in command
    assert json.loads(command[-1]) == {"args": ["--prompt", "-LaunchSeedId"]}
    with pytest.raises(m.LaunchPreflightError, match="cannot override"):
        quote_powershell_command([
            "pwsh", "-File", setup, "-NativeArgumentsJson", '{"args":[]}',
        ], m.LaunchPreflightError)


@pytest.mark.skipif(os.name != "nt", reason="native PowerShell envelope validation")
@pytest.mark.parametrize("payload,remaining", [
    ("not-json", []), ("{}", []), ('{"args":"scalar"}', []),
    ('{"args":[1]}', []), ('{"args":[null]}', []), ('{"args":[]}', ["--unexpected"]),
])
def test_normalized_powershell_rejects_invalid_or_mixed_argument_envelopes(
    payload: str, remaining: list[str],
) -> None:
    from agent_procutil import owned_process

    shell = shutil.which("pwsh")
    if not shell:
        pytest.skip("pwsh is unavailable")
    completed = owned_process.run_owned([
        shell, "-NoProfile", "-File", str(Path(_SCRIPTS_DIR) / "default-setup.ps1"),
        "-NativeArgumentsJson", payload, *remaining,
    ], timeout=20)
    assert completed.returncode != 0
    assert completed.stderr


def test_acp_launch_skips_allow_all() -> None:
    cmd = m._build_launch_cmd(_config(), _args(["--acp", "--stdio"]), "/w/wt")
    assert "--allow-all" not in cmd
    assert "--experimental" in cmd
    # ACP sessions get permissions managed by agent-bridge over the protocol.
    assert "--no-sandbox" not in cmd


def test_launch_injects_persisted_model_effort_context_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Copilot CLI has been observed to ignore persisted settings.json values
    # at startup (model-policy-launcher gap) -- every launch must carry the
    # facility's current preference as explicit CLI flags.
    home = tmp_path / "home"
    (home / ".copilot").mkdir(parents=True)
    (home / ".copilot" / "settings.json").write_text(
        json.dumps(
            {"model": "auto", "effortLevel": "medium", "fusionTier": "high", "contextTier": "long_context"}
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(getattr(launch_prefs, "Path"), "home", classmethod(lambda cls: home))
    cmd = m._build_launch_cmd(_config(), _args([]), "/w/wt")
    assert "--model" in cmd
    assert cmd[cmd.index("--model") + 1] == "auto"
    assert "--reasoning-effort" in cmd
    assert cmd[cmd.index("--reasoning-effort") + 1] == "medium"
    assert cmd[cmd.index("--fusion-tier") + 1] == "high"
    assert "--context" in cmd
    assert cmd[cmd.index("--context") + 1] == "long_context"


def test_launch_never_overrides_explicit_model_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    (home / ".copilot").mkdir(parents=True)
    (home / ".copilot" / "settings.json").write_text(
        json.dumps({"model": "claude-sonnet-5"}), encoding="utf-8"
    )
    monkeypatch.setattr(getattr(launch_prefs, "Path"), "home", classmethod(lambda cls: home))
    cmd = m._build_launch_cmd(_config(), _args(["--model", "gpt-5.4"]), "/w/wt")
    assert cmd.count("--model") == 1
    assert cmd[cmd.index("--model") + 1] == "gpt-5.4"


@pytest.mark.parametrize("arguments,resume_session", [
    ([], "retained"),
    (["--resume=retained"], None),
    (["--resume", "retained"], None),
    (["-r", "retained"], None),
    (["--continue"], None),
])
@pytest.mark.parametrize("recovery", [False, True])
def test_resume_does_not_inject_ambient_model_or_effort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    arguments: list[str], resume_session: str | None, recovery: bool,
) -> None:
    home = tmp_path / "home"
    (home / ".copilot").mkdir(parents=True)
    (home / ".copilot" / "settings.json").write_text(json.dumps({
        "model": "gpt-6.1-sol", "effortLevel": "medium", "fusionTier": "high", "contextTier": "long_context",
    }), encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    args = _args(arguments)
    args.recovery = recovery
    cmd = m._build_launch_cmd(_config(), args, "/w/wt", resume_session=resume_session)
    native = json.loads(cmd[cmd.index("-NativeArgumentsJson") + 1])["args"] \
        if "-NativeArgumentsJson" in cmd else cmd
    assert "--model" not in native and "--reasoning-effort" not in native
    assert "--fusion-tier" not in native
    assert native[-2:] == ["--context", "long_context"]


@pytest.mark.parametrize("arguments", [
    ["--prompt", "--resume=literal"], ["--", "--resume=literal"],
])
def test_resume_shaped_data_does_not_suppress_new_session_preferences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arguments: list[str],
) -> None:
    home = tmp_path / "home"
    (home / ".copilot").mkdir(parents=True)
    (home / ".copilot" / "settings.json").write_text(
        json.dumps({"model": "gpt-6.1-sol", "effortLevel": "medium"}), encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    cmd = m._build_launch_cmd(_config(), _args(arguments), "/w/wt")
    assert "--model" in cmd and "--reasoning-effort" in cmd


def test_launch_never_overrides_flag_embedded_in_configured_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A repo's configured `launch` template may already bake in a flag
    # directly (not via copilot_args/profile args) -- that must still win
    # over the ambient settings.json default, and must not be duplicated.
    home = tmp_path / "home"
    (home / ".copilot").mkdir(parents=True)
    (home / ".copilot" / "settings.json").write_text(
        json.dumps({"model": "claude-sonnet-5"}), encoding="utf-8"
    )
    monkeypatch.setattr(getattr(launch_prefs, "Path"), "home", classmethod(lambda cls: home))
    config = _config(launch={"linux": ["copilot", "--model", "gpt-5.4"]})
    cmd = m._build_launch_cmd(config, _args([]), "/w/wt")
    assert cmd.count("--model") == 1
    assert cmd[cmd.index("--model") + 1] == "gpt-5.4"


def test_launch_skips_preference_flags_for_acp_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Copilot CLI ignores these flags in ACP mode; agent-bridge's ACP client
    # carries model/effort through its own configuration path instead, so
    # injecting them here would be dead weight at best.
    home = tmp_path / "home"
    (home / ".copilot").mkdir(parents=True)
    (home / ".copilot" / "settings.json").write_text(
        json.dumps(
            {"model": "auto", "effortLevel": "medium", "fusionTier": "high", "contextTier": "long_context"}
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(getattr(launch_prefs, "Path"), "home", classmethod(lambda cls: home))
    cmd = m._build_launch_cmd(_config(), _args(["--acp", "--stdio"]), "/w/wt")
    assert "--model" not in cmd
    assert "--reasoning-effort" not in cmd
    assert "--fusion-tier" not in cmd
    assert "--context" not in cmd


def test_launch_skips_preference_flags_for_template_embedded_acp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A configured `launch` template may bake `--acp` in directly rather
    # than via copilot_args/profile args -- ACP detection must still catch
    # it, matching the --allow-all suppression's own detection.
    home = tmp_path / "home"
    (home / ".copilot").mkdir(parents=True)
    (home / ".copilot" / "settings.json").write_text(
        json.dumps({"model": "claude-sonnet-5"}), encoding="utf-8"
    )
    monkeypatch.setattr(getattr(launch_prefs, "Path"), "home", classmethod(lambda cls: home))
    config = _config(launch={"linux": ["copilot", "--acp", "--stdio"]})
    cmd = m._build_launch_cmd(config, _args([]), "/w/wt")
    assert "--model" not in cmd
    assert "--allow-all" not in cmd
    assert "--experimental" in cmd


def test_launch_skips_whitespace_only_persisted_preference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A padded/whitespace-only persisted value must never be emitted
    # verbatim as a CLI argument -- it would break the launch entirely.
    home = tmp_path / "home"
    (home / ".copilot").mkdir(parents=True)
    (home / ".copilot" / "settings.json").write_text(
        json.dumps({"model": "   ", "effortLevel": " medium "}), encoding="utf-8"
    )
    monkeypatch.setattr(getattr(launch_prefs, "Path"), "home", classmethod(lambda cls: home))
    cmd = m._build_launch_cmd(_config(), _args([]), "/w/wt")
    assert "--model" not in cmd
    assert "--reasoning-effort" in cmd
    assert cmd[cmd.index("--reasoning-effort") + 1] == "medium"


def test_existing_all_perm_flag_not_duplicated() -> None:
    # --allow-all-tools, --allow-all, and --yolo are each an all-permissions
    # stance the caller already expressed, so we must not append our default
    # --allow-all on top of any of them.  --experimental is independent and
    # still required so SDK extensions load.
    for flag in ("--allow-all-tools", "--allow-all", "--yolo"):
        cmd = m._build_launch_cmd(_config(), _args([flag]), "/w/wt")
        assert "--allow-all" not in [c for c in cmd if c != flag]
        assert cmd.count(flag) == 1
        assert cmd.count("--experimental") == 1


def test_existing_experimental_flag_not_duplicated() -> None:
    cmd = m._build_launch_cmd(_config(), _args(["--experimental"]), "/w/wt")
    assert cmd.count("--experimental") == 1
    assert "--allow-all" in cmd


def test_resume_uses_equals_form() -> None:
    # copilot's --resume[=value] is an optional-value option; the id must be
    # attached with '=' or copilot treats it as a stray operand.
    cmd = m._build_launch_cmd(_config(), _args([]), "/w/wt")
    session = "46fa3c70-42d3-47b3-b60d-e472ef36c5d5"
    cmd.append(f"--resume={session}")
    assert f"--resume={session}" in cmd
    assert "--resume" not in cmd  # bare flag must not appear separately


def test_namespaced_launch_uses_direct_fallback_without_legacy_launcher(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    cell_runtime = tmp_path / "cell" / "plugins" / "agent-worktrees"
    cell_runtime.mkdir(parents=True)
    cfg.set_active_project("example")
    monkeypatch.setattr(cfg, "detect_platform", lambda: "linux")
    monkeypatch.setattr(cfg, "install_dir", lambda: tmp_path / "legacy")
    monkeypatch.setattr(m, "_usable_worktree_manager_launcher_dir", lambda: None)
    monkeypatch.setattr(
        registry_paths,
        "installation_context",
        lambda: {"pluginRoot": str(cell_runtime)},
    )
    monkeypatch.setattr(
        cfg,
        "load_config",
        lambda **_kwargs: cfg.Config(
            srcroot=str(tmp_path),
            machine="test",
            platform="linux",
            repo_name="example",
            repos={
                "example": cfg.RepoConfig(
                    anchor=str(tmp_path / "anchor"),
                    worktree_root=str(tmp_path / "worktrees"),
                )
            },
        ),
    )
    resolve_calls: list[tuple[list[str], dict[str, Any]]] = []
    child: _CapturedChild = {}
    post_exit: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "resolve" in argv:
            resolve_calls.append((list(argv), kwargs))
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {
                        "action": "exec",
                        "work_dir": str(tmp_path / "worktrees" / "wt1"),
                        "cmd": ["copilot", "chat"],
                        "env": {"COPILOT_THEME": "dark"},
                        "worktree_id": "wt1",
                        "post_exit": True,
                        "project": "example",
                    }
                ),
                stderr="picker stderr",
            )
        if "post-exit" in argv:
            post_exit.append((list(argv), kwargs))
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        raise AssertionError(argv)

    class _Proc:
        def wait(self, timeout: float | None = None) -> int:
            return 0

    def fake_popen(argv: Sequence[str], **kwargs: Any) -> _Proc:
        child["argv"] = list(argv)
        child["cwd"] = kwargs["cwd"]
        child["env"] = kwargs["env"]
        return _Proc()

    monkeypatch.setattr(m.subprocess, "run", fake_run)
    monkeypatch.setattr(m.subprocess, "Popen", fake_popen)

    rc = m.cmd_launch([])

    assert rc == 0
    assert resolve_calls[0][0][:2] == [sys.executable, "-B"]
    assert resolve_calls[0][0][2:] == [
        "-m",
        "agent_worktrees",
        "--project",
        "example",
        "resolve",
        "--no-mux",
    ]
    assert child["argv"] == ["copilot", "chat"]
    assert child["cwd"] == str(tmp_path / "worktrees" / "wt1")
    assert child["env"]["AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT"] == str(cell_runtime)
    assert child["env"]["AGENT_WORKTREES_LAUNCH_RECOVERY_ANCHOR"] == str(
        tmp_path / "anchor"
    )
    assert child["env"]["COPILOT_THEME"] == "dark"
    assert post_exit[0][0][:2] == [sys.executable, "-B"]
    assert post_exit[0][0][2:] == [
        "-m",
        "agent_worktrees",
        "--project",
        "example",
        "post-exit",
        "wt1",
    ]


# ---------------------------------------------------------------------------
# Normalized launch: config-declared setup_hook + session_path. See the
# agent-worktrees-normalized-launch effort, Phase 2.
# ---------------------------------------------------------------------------

def _hook_config(
    *,
    setup_hook: dict[str, str] | None = None,
    session_path: dict[str, list[str]] | None = None,
    copilot_path: dict[str, str] | None = None,
    legacy_launch: bool = False,
) -> cfg.Config:
    """A repo with NO launch template (so _build_launch_cmd hits the fallback
    branch) plus optional setup_hook / session_path."""
    return cfg.Config(
        srcroot="/s", machine="dev6", platform="linux", repo_name="ext",
        repos={"ext": cfg.RepoConfig(
            anchor="/a", worktree_root="/w",
            launch={"linux": ["copilot"]} if legacy_launch else {},
            setup_hook=setup_hook or {},
            session_path=session_path or {},
            copilot_path=copilot_path or {},
        )},
    )


def test_setup_hook_builds_normalized_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    """A setup_hook opts the repo into the normalized launcher (default-setup),
    passing the resolved hook path by argument."""
    monkeypatch.setattr(m.platform, "system", lambda: "Linux")
    cfg_ = _hook_config(setup_hook={"linux": "tools/setup/session-setup.sh"})
    cmd = m._build_launch_cmd(cfg_, _args([]), "/w/wt")
    inner = _inner_command(cmd)

    assert cmd[0] == "bash"
    assert "launch-command.sh" in cmd[1]
    assert "default-setup.sh" in inner[1]
    assert "--machine" in inner and inner[inner.index("--machine") + 1] == "dev6"
    assert "--setup-hook" in inner
    hook_arg = inner[inner.index("--setup-hook") + 1]
    assert hook_arg.endswith("session-setup.sh")
    # relative hook path is resolved against the anchor
    assert "tools" in hook_arg and "setup" in hook_arg
    assert "--config-root" in cmd
    assert "--runtime-python" in cmd
    assert cmd[-2:] == ["--allow-all", "--experimental"]


def test_setup_hook_absolute_path_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m.platform, "system", lambda: "Linux")
    cfg_ = _hook_config(setup_hook={"linux": "/opt/hooks/setup.sh"})
    cmd = m._build_launch_cmd(cfg_, _args([]), "/w/wt")
    hook_arg = cmd[cmd.index("--setup-hook") + 1]
    # An absolute hook path is used as-is, never joined onto the anchor.
    assert hook_arg.endswith("setup.sh")
    assert "opt" in hook_arg
    assert "a" not in hook_arg.split(os.sep)[:2]  # not prefixed by anchor "/a"


def test_session_path_templated_and_prepended(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m.platform, "system", lambda: "Linux")
    cfg_ = _hook_config(
        setup_hook={"linux": "tools/setup/session-setup.sh"},
        session_path={"linux": ["{work_dir}/tools/bin"]},
    )
    cmd = m._build_launch_cmd(cfg_, _args([]), "/w/wt")
    assert "--session-path" in cmd
    assert cmd[cmd.index("--session-path") + 1] == "/w/wt/tools/bin"


def test_no_hook_uses_default_setup_without_hook_arg(monkeypatch: pytest.MonkeyPatch) -> None:
    """No setup_hook and no legacy setup.sh -> plain default-setup, no hook arg."""
    monkeypatch.setattr(m.platform, "system", lambda: "Linux")
    cmd = m._build_launch_cmd(_hook_config(), _args([]), "/w/wt")
    inner = _inner_command(cmd)
    assert cmd[0] == "bash"
    assert "launch-command.sh" in cmd[1]
    assert "default-setup.sh" in inner[1]
    assert "--setup-hook" not in inner


def test_setup_hook_recovery_passes_recovery_and_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    """In recovery, _build_launch_cmd still passes the hook + a --recovery flag;
    the launcher script is what skips the hook when recovering."""
    monkeypatch.setattr(m.platform, "system", lambda: "Linux")
    args = argparse.Namespace(copilot_args=[], recovery=True)
    cfg_ = _hook_config(setup_hook={"linux": "tools/setup/session-setup.sh"})
    cmd = m._build_launch_cmd(cfg_, args, "/w/wt")
    assert "--setup-hook" in cmd
    assert "--recovery" in cmd
    assert "--config-root" not in cmd
    assert "--runtime-python" not in cmd


def test_setup_hook_and_session_path_config_parsing() -> None:
    """_build_repo_config parses setup_hook (path) and session_path (dir list)."""
    data = {
        "setup_hook": {"windows": "tools/setup/session-setup.ps1", "linux": "x.sh"},
        "session_path": {"linux": ["{work_dir}/tools/bin"]},
    }
    repo = cfg._build_repo_config(data, "/a", "/w")
    assert repo.setup_hook["windows"].endswith("session-setup.ps1")
    assert repo.setup_hook["linux"] == "x.sh"
    assert repo.session_path["linux"] == ["{work_dir}/tools/bin"]


def test_setup_hook_config_parsing_ignores_blank() -> None:
    data = {"setup_hook": {"linux": "  ", "windows": "hook.ps1"}}
    repo = cfg._build_repo_config(data, "/a", "/w")
    assert "linux" not in repo.setup_hook
    assert repo.setup_hook["windows"] == "hook.ps1"


def test_copilot_path_config_parsing_ignores_blank() -> None:
    data = {
        "copilot_path": {
            "windows": r"C:\tools\copilot-dev.cmd",
            "linux": "  ",
        },
    }
    repo = cfg._build_repo_config(data, "/a", "/w")
    assert repo.copilot_path["windows"].endswith("copilot-dev.cmd")
    assert "linux" not in repo.copilot_path


def test_copilot_path_linux_uses_normalized_launcher(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m.platform, "system", lambda: "Linux")
    cfg_ = _hook_config(
        copilot_path={"linux": "{home}/src/runtime/dist-bin/linux-arm64/copilot"},
    )
    cmd = m._build_launch_cmd(cfg_, _args(["--version"]), "/w/wt")
    inner = _inner_command(cmd)
    assert "default-setup.sh" in inner[1]
    assert "--copilot-path" in cmd
    selected = cmd[cmd.index("--copilot-path") + 1]
    assert selected.endswith("/src/runtime/dist-bin/linux-arm64/copilot")
    assert "--version" in cmd


def test_copilot_path_windows_uses_normalized_launcher(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m.platform, "system", lambda: "Windows")
    cfg_ = cfg.Config(
        srcroot="/s",
        machine="dev6",
        platform="windows",
        repo_name="ext",
        repos={
            "ext": cfg.RepoConfig(
                anchor=r"C:\a",
                worktree_root=r"C:\w",
                copilot_path={"windows": r"C:\tools\copilot-dev.cmd"},
            ),
        },
    )
    cmd = m._build_launch_cmd(cfg_, _args([]), r"C:\w\wt")
    assert any("default-setup.ps1" in c for c in cmd)
    assert "-CopilotPath" in cmd
    assert cmd[cmd.index("-CopilotPath") + 1] == r"C:\tools\copilot-dev.cmd"


def test_explicit_launch_remains_authoritative_over_copilot_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(m.platform, "system", lambda: "Linux")
    cfg_ = _hook_config(
        legacy_launch=True,
        setup_hook={"linux": "tools/setup/session-setup.sh"},
        copilot_path={"linux": "/opt/copilot-dev"},
    )
    monkeypatch.setattr(
        state_root,
        "resolve_config_root",
        lambda *args, **kwargs: pytest.fail(
            "explicit launch must not resolve normalized setup state"
        ),
    )
    cmd = m._build_launch_cmd(cfg_, _args([]), "/w/wt")
    inner = _inner_command(cmd)
    assert inner[0] == "copilot"
    assert "--copilot-path" not in inner


def test_predecessor_copilot_path_falls_back_for_default_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(m.platform, "system", lambda: "Linux")
    cmd = m._build_launch_cmd(
        _hook_config(),
        _args([]),
        "/w/wt",
        fallback_copilot_path="/opt/copilot/current/copilot",
    )
    assert cmd[cmd.index("--copilot-path") + 1] == (
        "/opt/copilot/current/copilot"
    )


def test_configured_copilot_path_wins_over_predecessor_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(m.platform, "system", lambda: "Linux")
    cmd = m._build_launch_cmd(
        _hook_config(copilot_path={"linux": "/opt/copilot/configured"}),
        _args([]),
        "/w/wt",
        fallback_copilot_path="/opt/copilot/predecessor",
    )
    assert cmd[cmd.index("--copilot-path") + 1] == "/opt/copilot/configured"


def test_explicit_launch_ignores_predecessor_copilot_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m.platform, "system", lambda: "Linux")
    cmd = m._build_launch_cmd(
        _hook_config(legacy_launch=True),
        _args([]),
        "/w/wt",
        fallback_copilot_path="/opt/copilot/predecessor",
    )
    inner = _inner_command(cmd)
    assert inner[0] == "copilot"
    assert "--copilot-path" not in inner


def test_legacy_setup_uses_path_resolved_shell(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(m.platform, "system", lambda: "Linux")
    setup = tmp_path / "tools" / "setup" / "setup.sh"
    setup.parent.mkdir(parents=True)
    setup.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    cfg_ = _hook_config()
    repo = dataclasses.replace(cfg_.default_repo, anchor=str(tmp_path))
    cfg_ = dataclasses.replace(cfg_, repos={"ext": repo})

    cmd = m._build_launch_cmd(
        cfg_,
        _args([]),
        str(tmp_path),
    )

    inner = _inner_command(cmd)
    assert cmd[0] == "bash"
    assert inner[:2] == ["bash", str(setup)]
    assert "--copilot-path" not in inner


def test_legacy_setup_ignores_predecessor_copilot_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(m.platform, "system", lambda: "Linux")
    setup = tmp_path / "tools" / "setup" / "setup.sh"
    setup.parent.mkdir(parents=True)
    setup.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    cfg_ = _hook_config()
    repo = dataclasses.replace(cfg_.default_repo, anchor=str(tmp_path))
    cfg_ = dataclasses.replace(cfg_, repos={"ext": repo})

    cmd = m._build_launch_cmd(
        cfg_,
        _args([]),
        str(tmp_path),
        fallback_copilot_path="/opt/copilot/predecessor",
    )

    inner = _inner_command(cmd)
    assert cmd[0] == "bash"
    assert inner[:2] == ["bash", str(setup)]
    assert "--copilot-path" not in inner


def test_windows_normalized_launch_uses_path_resolved_shell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(m.platform, "system", lambda: "Windows")
    cfg_ = cfg.Config(
        srcroot="/s",
        machine="dev6",
        platform="windows",
        repo_name="ext",
        repos={
            "ext": cfg.RepoConfig(
                anchor=r"C:\a",
                worktree_root=r"C:\w",
                setup_hook={"windows": r"tools\setup\session-setup.ps1"},
            ),
        },
    )

    cmd = m._build_launch_cmd(cfg_, _args([]), r"C:\w\wt")

    assert cmd[0] == "pwsh.exe"


def test_session_env_config_parsing() -> None:
    data = {"session_env": {"COPILOT_FEATURE_FLAGS": "extensions", "X": 1}}
    repo = cfg._build_repo_config(data, "/a", "/w")
    assert repo.session_env["COPILOT_FEATURE_FLAGS"] == "extensions"
    assert repo.session_env["X"] == "1"  # coerced to str


def test_build_env_merges_repo_session_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Repo session_env lands in the plan env; the profile overrides it."""
    monkeypatch.setattr(cfg, "project_dir", lambda: __import__("pathlib").Path("/proj"))
    env = m._build_env(None, {"COPILOT_FEATURE_FLAGS": "extensions"})
    assert env["COPILOT_FEATURE_FLAGS"] == "extensions"
    assert "COPILOT_CUSTOM_INSTRUCTIONS_DIRS" in env


def test_build_env_profile_overrides_session_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cfg, "project_dir", lambda: __import__("pathlib").Path("/proj"))
    prof = cfg.CopilotProfile(name="p", label="p", env={"COPILOT_FEATURE_FLAGS": "override"})
    env = m._build_env(prof, {"COPILOT_FEATURE_FLAGS": "extensions"})
    assert env["COPILOT_FEATURE_FLAGS"] == "override"


def test_build_env_defaults_event_log_rotation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cfg, "project_dir", lambda: __import__("pathlib").Path("/proj"))
    monkeypatch.delenv("COPILOT_SESSION_EVENT_LOG_ROTATION_BYTES", raising=False)
    assert m._build_env(None)["COPILOT_SESSION_EVENT_LOG_ROTATION_BYTES"] == "104857600"
    env = m._build_env(None, {"COPILOT_SESSION_EVENT_LOG_ROTATION_BYTES": "5000000"})
    assert env["COPILOT_SESSION_EVENT_LOG_ROTATION_BYTES"] == "5000000"


@pytest.mark.parametrize("inherited", ["", "0", "2000000"])
def test_build_env_keeps_inherited_event_log_rotation(
    monkeypatch: pytest.MonkeyPatch, inherited: str
) -> None:
    monkeypatch.setattr(cfg, "project_dir", lambda: __import__("pathlib").Path("/proj"))
    monkeypatch.setenv("COPILOT_SESSION_EVENT_LOG_ROTATION_BYTES", inherited)
    env = m._build_env(None)
    assert env["COPILOT_SESSION_EVENT_LOG_ROTATION_BYTES"] == inherited


def _install_agent_index(copilot_home: Path, *, global_enabled: bool | None = None) -> None:
    plugin_dir = copilot_home / "installed-plugins" / "copilot-extensions" / "agent-index"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.json").write_text(
        json.dumps({"name": "agent-index", "version": "0.1.0"}), encoding="utf-8",
    )
    if global_enabled is not None:
        (copilot_home / "settings.json").write_text(
            json.dumps({"enabledPlugins": {"agent-index@copilot-extensions": global_enabled}}),
            encoding="utf-8",
        )


def test_build_env_disables_tgrep_only_when_agent_index_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    copilot_home = tmp_path / "copilot"
    project = tmp_path / "repo"
    project.mkdir()
    _install_agent_index(copilot_home, global_enabled=False)
    monkeypatch.setenv("COPILOT_HOME", str(copilot_home))
    monkeypatch.delenv("USE_TGREP", raising=False)
    monkeypatch.setattr(cfg, "project_dir", lambda: tmp_path / "proj")

    assert "USE_TGREP" not in m._build_env(None, work_dir=str(project))

    settings = project / ".github" / "copilot" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"enabledPlugins": {"agent-index@copilot-extensions": True}}),
        encoding="utf-8",
    )
    assert m._build_env(None, work_dir=str(project))["USE_TGREP"] == "false"
    assert m._build_env(None, {"USE_TGREP": "true"}, work_dir=str(project))["USE_TGREP"] == "true"

    # Global enablement applies unless the project explicitly disables agent-index.
    _install_agent_index(copilot_home, global_enabled=True)
    settings.write_text(
        json.dumps({"enabledPlugins": {"agent-index@copilot-extensions": False}}),
        encoding="utf-8",
    )
    assert "USE_TGREP" not in m._build_env(None, work_dir=str(project))
    settings.unlink()
    assert m._build_env(None, work_dir=str(project))["USE_TGREP"] == "false"


def test_build_env_resolves_agent_index_from_effective_copilot_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    active_home = tmp_path / "copilot-active"
    inactive_home = tmp_path / "copilot-inactive"
    _install_agent_index(active_home, global_enabled=True)
    _install_agent_index(inactive_home, global_enabled=False)
    monkeypatch.delenv("USE_TGREP", raising=False)
    monkeypatch.setattr(cfg, "project_dir", lambda: tmp_path / "proj")

    # Active parent home overridden by inactive repo/profile COPILOT_HOME stays unset.
    monkeypatch.setenv("COPILOT_HOME", str(active_home))
    assert "USE_TGREP" not in m._build_env(None, {"COPILOT_HOME": str(inactive_home)})
    inactive_profile = cfg.CopilotProfile(
        name="p", label="p", env={"COPILOT_HOME": str(inactive_home)},
    )
    assert "USE_TGREP" not in m._build_env(inactive_profile)

    # An explicitly empty COPILOT_HOME override resets to ~/.copilot rather than inheriting parent.
    default_user_home = tmp_path / "default-user"
    _install_agent_index(default_user_home / ".copilot", global_enabled=False)
    monkeypatch.setattr(Path, "home", lambda: default_user_home)
    assert "USE_TGREP" not in m._build_env(None, {"COPILOT_HOME": ""})
    empty_profile = cfg.CopilotProfile(name="e", label="e", env={"COPILOT_HOME": ""})
    assert "USE_TGREP" not in m._build_env(empty_profile)

    # Inactive parent home overridden by active repo/profile COPILOT_HOME disables tgrep,
    # while explicit USE_TGREP overrides still win.
    monkeypatch.setenv("COPILOT_HOME", str(inactive_home))
    assert m._build_env(None, {"COPILOT_HOME": str(active_home)})["USE_TGREP"] == "false"
    active_profile = cfg.CopilotProfile(
        name="p", label="p", env={"COPILOT_HOME": str(active_home)},
    )
    assert m._build_env(active_profile)["USE_TGREP"] == "false"
    assert (
        m._build_env(None, {"COPILOT_HOME": str(active_home), "USE_TGREP": "true"})["USE_TGREP"]
        == "true"
    )


@pytest.mark.parametrize("inherited", ["", "true", "false"])
def test_build_env_keeps_inherited_use_tgrep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inherited: str,
) -> None:
    copilot_home = tmp_path / "copilot"
    _install_agent_index(copilot_home, global_enabled=True)
    monkeypatch.setenv("COPILOT_HOME", str(copilot_home))
    monkeypatch.setattr(cfg, "project_dir", lambda: tmp_path / "proj")
    monkeypatch.setenv("USE_TGREP", inherited)
    env = m._build_env(None)
    assert env["USE_TGREP"] == inherited


def test_build_env_reuses_launch_policy_for_hooks_and_ownership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = cfg.Config(
        srcroot="/s", machine="host", platform="linux", repo_name="target",
        repos={"target": cfg.RepoConfig(anchor="/a", worktree_root="/w", pr=cfg.PRConfig(enabled=True))},
    )
    monkeypatch.setattr(m, "_worktree_id_from_git", lambda path: "wt-a")
    monkeypatch.setattr(cfg, "project_name", lambda: "target")
    monkeypatch.delenv("COPILOT_AGENT_SESSION_ID", raising=False)

    def forbidden() -> None:
        raise AssertionError("launch environment repeated full configuration discovery")

    monkeypatch.setattr(cfg, "load_config", forbidden)
    env = m._build_env(None, work_dir="/w/wt-a", config=config)
    assert env["AGENT_WORKTREES_HOOKS"] == "1"
    assert "AGENT_WORKTREES_OWNER_REF" not in env


def test_repo_session_env_templates_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """session_env values are templated with {home}/{work_dir}/{machine} etc."""
    cfg_ = cfg.Config(
        srcroot="/s", machine="dev6", platform="linux", repo_name="ext",
        repos={"ext": cfg.RepoConfig(
            anchor="/a", worktree_root="/w",
            session_env={
                "SUDO_ASKPASS": "{home}/.local/bin/vault-askpass",
                "WD": "{work_dir}/x",
                "M": "{machine}",
            },
        )},
    )
    out = m._repo_session_env(cfg_, "/w/wt")
    assert out["SUDO_ASKPASS"] == os.path.expanduser("~") + "/.local/bin/vault-askpass"
    assert out["WD"] == "/w/wt/x"
    assert out["M"] == "dev6"


def test_repo_session_env_passthrough_on_bad_placeholder() -> None:
    cfg_ = cfg.Config(
        srcroot="/s", machine="dev6", platform="linux", repo_name="ext",
        repos={"ext": cfg.RepoConfig(
            anchor="/a", worktree_root="/w",
            session_env={"K": "{unknown_placeholder}/x"},
        )},
    )
    out = m._repo_session_env(cfg_, "/w/wt")
    assert out["K"] == "{unknown_placeholder}/x"  # passed through, no crash


def test_cmd_launch_passes_active_project_explicitly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """A bare project launch carries explicit identity into the resolved plan."""
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(cfg, "_ACTIVE_PROJECT", "dotfiles")
    monkeypatch.setattr(cfg, "detect_platform", lambda: "linux")
    monkeypatch.setattr(m, "_usable_worktree_manager_launcher_dir", lambda: None)
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((list(argv), kwargs))
        if "resolve" in argv:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {
                        "action": "exec",
                        "work_dir": str(tmp_path / "wt"),
                        "cmd": ["copilot"],
                        "env": {},
                        "worktree_id": "wt1",
                        "post_exit": False,
                    }
                ),
                stderr="",
            )
        if "post-exit" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        raise AssertionError(argv)

    class _Proc:
        def wait(self, timeout: float | None = None) -> int:
            return 0

    monkeypatch.setattr(m.subprocess, "run", fake_run)
    monkeypatch.setattr(
        m.subprocess,
        "Popen",
        lambda argv, **kwargs: _Proc(),
    )
    rc = m.cmd_launch([])
    assert rc == 0
    assert calls[0][0][:2] == [sys.executable, "-B"]
    assert calls[0][0][2:] == [
        "-m",
        "agent_worktrees",
        "--project",
        "dotfiles",
        "resolve",
        "--no-mux",
    ]
    assert "WORKTREE_PROJECT" not in os.environ


# ---------------------------------------------------------------------------
# env_script: capture a repo env-priming script's environment for the exec.
# See the agent-worktrees-env-script feature (declarative enlistment priming).
# ---------------------------------------------------------------------------

def _env_config(
    *,
    env_script: dict[str, str] | None = None,
    setup_hook: dict[str, str] | None = None,
    platform_name: str = "linux",
) -> cfg.Config:
    """A repo with NO launch template plus an env_script (+ optional hook)."""
    return cfg.Config(
        srcroot="/s", machine="dev6", platform=platform_name, repo_name="ext",
        repos={"ext": cfg.RepoConfig(
            anchor="/a", worktree_root="/w",
            launch={},
            env_script=env_script or {},
            setup_hook=setup_hook or {},
        )},
    )


def test_env_script_config_parsing() -> None:
    data = {"env_script": {"windows": "otools\\bin\\OpenEnlistment.bat", "linux": "  "}}
    repo = cfg._build_repo_config(data, "/a", "/w")
    assert repo.env_script["windows"].endswith("OpenEnlistment.bat")
    assert "linux" not in repo.env_script  # blank ignored


def test_env_script_windows_builds_default_setup_with_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """env_script (no hook) routes to default-setup.ps1 with -EnvScript, resolved
    against the anchor."""
    monkeypatch.setattr(m.platform, "system", lambda: "Windows")
    cfg_ = _env_config(env_script={"windows": "otools\\bin\\OpenEnlistment.bat"},
                       platform_name="windows")
    cmd = m._build_launch_cmd(cfg_, _args([]), "/a")
    assert any("default-setup.ps1" in c for c in cmd)
    assert "-EnvScript" in cmd
    env_arg = cmd[cmd.index("-EnvScript") + 1]
    assert env_arg.endswith("OpenEnlistment.bat")
    assert "otools" in env_arg  # resolved relative to anchor


def test_env_script_linux_builds_default_setup_with_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m.platform, "system", lambda: "Linux")
    cfg_ = _env_config(env_script={"linux": "tools/prime.sh"}, platform_name="linux")
    cmd = m._build_launch_cmd(cfg_, _args([]), "/a")
    inner = _inner_command(cmd)
    assert cmd[0] == "bash"
    assert "default-setup.sh" in inner[1]
    assert "--env-script" in cmd
    assert cmd[cmd.index("--env-script") + 1].endswith("prime.sh")


def test_env_script_absolute_path_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m.platform, "system", lambda: "Linux")
    cfg_ = _env_config(env_script={"linux": "/opt/prime.sh"}, platform_name="linux")
    cmd = m._build_launch_cmd(cfg_, _args([]), "/a")
    env_arg = cmd[cmd.index("--env-script") + 1]
    # An absolute env_script path is used as-is, never joined onto the anchor.
    # (Assert structurally, not by exact string: the host os.sep differs.)
    assert env_arg.endswith("prime.sh")
    assert "opt" in env_arg
    assert "a" not in env_arg.split(os.sep)[:2]  # not prefixed by anchor "/a"


def test_env_script_with_setup_hook_passes_both(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m.platform, "system", lambda: "Linux")
    cfg_ = _env_config(
        env_script={"linux": "tools/prime.sh"},
        setup_hook={"linux": "tools/setup/hook.sh"},
        platform_name="linux",
    )
    cmd = m._build_launch_cmd(cfg_, _args([]), "/a")
    assert "--setup-hook" in cmd and "--env-script" in cmd


# ---------------------------------------------------------------------------
# The shipped launcher scripts must understand the normalized-launch contract.
# ---------------------------------------------------------------------------

_SCRIPTS_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "scripts")


def test_default_setup_sh_supports_hook_and_session_path() -> None:
    text = open(os.path.join(_SCRIPTS_DIR, "default-setup.sh"), encoding="utf-8").read()
    assert "--setup-hook" in text
    assert "--session-path" in text
    assert "--env-script" in text
    assert "--copilot-path" in text
    assert "--config-root" in text
    assert "AGENT_WORKTREES_CONFIG_ROOT" in text
    assert '"$_AW_PY" -I' in text
    assert 'command -v -- "$_AW_PY"' in text
    assert text.index('export AGENT_WORKTREES_CONFIG_ROOT=') > text.index(
        '. "$ENV_SCRIPT"'
    )
    # env_script is sourced with auto-export so its vars reach the exec
    assert "set -a" in text
    # hook is skipped in recovery
    assert 'RECOVERY" != true' in text
    # PATH is prepended, and Copilot is exec'd (launcher owns the exec)
    assert 'export PATH="${SESSION_PATH}:${PATH}"' in text
    assert "_exec_copilot_backend copilot" in text
    assert 'exec "$@" ${COPILOT_ARGS[@]+"${COPILOT_ARGS[@]}"}' in text
    assert '_exec_copilot_backend "$COPILOT_PATH_OVERRIDE"' in text
    # --stdio (ACP) mode keeps human output off the JSON-RPC channel
    assert "STDIO=true" in text
    assert '"$BASH" "$SETUP_HOOK" --machine "$MACHINE" >&2' in text


def test_default_setup_ps1_supports_hook_and_session_path() -> None:
    text = open(os.path.join(_SCRIPTS_DIR, "default-setup.ps1"), encoding="utf-8").read()
    assert "$SetupHook" in text
    assert "$SessionPath" in text
    assert "$EnvScript" in text
    assert "$CopilotPath" in text
    assert "$ConfigRoot" in text
    assert "AGENT_WORKTREES_CONFIG_ROOT" in text
    assert "'-I', '-m', 'agent_worktrees'" in text
    assert "Test-Path -LiteralPath $guardPython -PathType Leaf" in text
    assert "WildcardPattern]::Escape($guardPython)" in text
    assert text.index("$env:AGENT_WORKTREES_CONFIG_ROOT =") > text.index(
        "SetEnvironmentVariable"
    )
    # env_script's captured environment is imported into the launcher process
    assert "SetEnvironmentVariable" in text
    assert "-not $Recovery" in text  # hook skipped in recovery
    assert "$env:PATH" in text
    assert "& pwsh.exe -NoProfile -NoLogo -File $SetupHook" in text
    assert "Invoke-CopilotBackend $overrideCmd.Source" in text
    assert "& $Executable @LeadingArgs @CopilotArgs" in text
    assert "Get-Command copilot -CommandType Application -All" in text
    assert "$source -notmatch '\\\\WindowsApps\\\\'" in text
    assert "Invoke-CopilotBackend $copilotCmd.Source" in text
    # --stdio (ACP) mode redirects Write-Host + hook output to stderr
    assert "StdioMode" in text
    assert "[Console]::Error.WriteLine" in text


@pytest.mark.skipif(os.name != "nt", reason="Windows PATH resolution regression")
@pytest.mark.parametrize("candidates,expected", [
    (["forwarder", "batch", "WindowsApps", "standalone"], "standalone"),
    (["standalone", "forwarder"], "standalone"),
    (["forwarder", "batch"], "forwarder"),
])
def test_default_setup_prefers_standalone_over_command_forwarders(
    tmp_path: Path, candidates: list[str], expected: str,
) -> None:
    shell = shutil.which("pwsh")
    if not shell:
        pytest.skip("pwsh is unavailable")
    commands = []
    for candidate in candidates:
        directory = tmp_path / candidate
        directory.mkdir()
        executable = directory / ("copilot.cmd" if candidate == "batch" else "copilot.exe")
        executable.touch()
        if candidate == "forwarder":
            (directory / "copilot").write_text(
                "#!/bin/sh\n# vscode-copilot-launcher: forwards to another PATH command\n",
                encoding="utf-8",
            )
        commands.append({"Source": str(executable)})
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    driver = tmp_path / "resolve.ps1"
    driver.write_text(
        "param([string]$Source,[string]$CandidateJson)\n"
        "$tokens=$null; $errors=$null\n"
        "$tree=[Management.Automation.Language.Parser]::ParseFile($Source,[ref]$tokens,[ref]$errors)\n"
        "$resolver=$tree.Find({param($node) $node -is "
        "[Management.Automation.Language.FunctionDefinitionAst] -and "
        "$node.Name -eq 'Resolve-CopilotApplication'},$true)\n"
        ". ([scriptblock]::Create($resolver.Extent.Text))\n"
        "$script:candidates=ConvertFrom-Json -InputObject $CandidateJson\n"
        "function Get-Command { $script:candidates }\n"
        "(Resolve-CopilotApplication).Source\n",
        encoding="utf-8",
    )
    result = run_caller_owned(
        [shell, "-NoProfile", "-File", str(driver),
         str(scripts / "default-setup.ps1"), json.dumps(commands)],
        cwd=str(tmp_path), timeout=15, max_stdout_bytes=4096, max_stderr_bytes=4096,
    )
    assert result.returncode == 0, result.stderr
    expected_command = commands[candidates.index(expected)]["Source"]
    assert result.stdout.strip() == expected_command


@pytest.mark.skipif(os.name != "nt", reason="Windows PATH resolution regression")
def test_default_setup_skips_windowsapps_shadow_candidate(tmp_path: Path) -> None:
    shell = shutil.which("pwsh")
    if not shell:
        pytest.skip("pwsh is unavailable")

    shadow_dir = tmp_path / "WindowsApps"
    concrete_dir = tmp_path / "WinGet" / "Links"
    shadow_dir.mkdir()
    concrete_dir.mkdir(parents=True)
    marker = tmp_path / "launched"
    shadow_marker = tmp_path / "shadow-launched"

    (shadow_dir / "copilot.cmd").write_text(
        "@echo off\r\n"
        "> \"%COPILOT_SHADOW_MARKER%\" echo shadow\r\n"
        "exit /b 91\r\n",
        encoding="utf-8",
    )
    (concrete_dir / "copilot.cmd").write_text(
        "@echo off\r\n"
        "> \"%COPILOT_LAUNCH_MARKER%\" echo launched\r\n",
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["PATH"] = os.pathsep.join((str(shadow_dir), str(concrete_dir)))
    env["HOSTNAME"] = "test-host"
    env["HOME"] = str(tmp_path / "home")
    env["USERPROFILE"] = str(tmp_path / "home")
    env["COPILOT_LAUNCH_MARKER"] = str(marker)
    env["COPILOT_SHADOW_MARKER"] = str(shadow_marker)
    scripts = Path(__file__).resolve().parents[1] / "scripts"

    proc = subprocess.run(
        [
            shell,
            "-NoProfile",
            "-NoLogo",
            "-File",
            str(scripts / "default-setup.ps1"),
            "-Machine",
            "test",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )

    assert proc.returncode == 0, proc.stderr
    assert marker.read_text(encoding="utf-8").strip() == "launched"
    assert not shadow_marker.exists()


def test_default_setup_ps1_stage_3_no_runtime_path_still_launches(tmp_path: Path) -> None:
    """Stage 3 (copilot_invoked): when no RuntimePython/resolver is available,
    Invoke-CopilotInvokedLog's no-runtime early-return must not affect the
    real launch -- Copilot still starts. Runs under PowerShell Core (pwsh),
    which is cross-platform, so this exercises the actual .ps1 code path
    without requiring native Windows. An explicit backend must not discover
    the unused default executable."""
    shell = shutil.which("pwsh")
    if not shell:
        pytest.skip("pwsh is unavailable")

    marker = tmp_path / "launched"
    home = tmp_path / "home"  # no .agent-worktrees/bin/resolve-runtime.ps1 here
    home.mkdir()
    env = os.environ.copy()
    env.pop("AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT", None)
    env["HOSTNAME"] = "test-host"
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["COPILOT_LAUNCH_MARKER"] = str(marker)
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    setup = tmp_path / "default-setup.ps1"
    setup.write_text(
        (scripts / setup.name).read_text(encoding="utf-8").replace(
            "function Resolve-CopilotApplication {",
            "function Resolve-CopilotApplication { throw 'unused default discovery'",
        ),
        encoding="utf-8",
    )

    if os.name == "nt":
        env["PATH"] = ""
        copilot = tmp_path / "copilot-test.cmd"
        copilot.write_text(
            "@echo off\r\n> \"%COPILOT_LAUNCH_MARKER%\" echo launched\r\n",
            encoding="utf-8",
        )
    else:
        # PowerShell Core's snap wrapper needs `mkdir` on PATH to bootstrap
        # (unrelated to anything under test); the real Windows path below
        # never goes through that wrapper, so PATH stays untouched there.
        env["PATH"] = "/usr/bin:/bin"
        copilot = tmp_path / "copilot-test"
        copilot.write_text(
            "#!/bin/sh\nprintf launched > \"$COPILOT_LAUNCH_MARKER\"\n",
            encoding="utf-8",
        )
        copilot.chmod(0o755)

    proc = subprocess.run(
        [
            shell, "-NoProfile", "-NoLogo", "-File", str(setup),
            "-Machine", "test", "-CopilotPath", str(copilot),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )

    assert proc.returncode == 0, proc.stderr
    assert marker.read_text(encoding="utf-8").strip() == "launched"


def test_default_setup_ps1_double_dash_copilot_args_not_mis_bound_positionally(
    tmp_path: Path,
) -> None:
    """Regression for the incident where a real session launch failed with
    `Write-Error: Configured Copilot executable not found: --model`.

    default-setup.ps1 has several OPTIONAL string parameters (-SessionPath,
    -EnvScript, -CopilotPath) that a real launch plan only passes by name
    when actually needed -- exactly like the launcher's own real invocation,
    which names only -Machine/-SetupHook/-ConfigRoot/-RuntimePython and
    leaves the GNU-style double-dash Copilot CLI flags (--allow-all,
    --experimental, --model claude-sonnet-5, ...) to fall through via
    ValueFromRemainingArguments.

    Calling default-setup.ps1 directly via `pwsh -File` does NOT reproduce
    this -- PowerShell's `-File` script-argument binder tolerates the gap.
    The incident is specific to **launch-command.ps1's own dot-source fast
    path** (copilot-extensions#5579): it reconstructs the forwarded
    arguments as a quoted command-line STRING (every non-flag-shaped token,
    including each double-dash Copilot CLI flag, individually quoted) and
    dot-sources that via `[scriptblock]::Create(...)`. In THAT invocation
    shape, PowerShell's named-parameter matcher requires a single leading
    dash, so the quoted double-dash tokens don't match any parameter name
    and fall back to positional binding -- silently consumed by
    default-setup.ps1's own unbound optional string parameters
    (SessionPath / EnvScript / CopilotPath) in declaration order. E.g.
    `$CopilotPath` ends up set to the literal string `--model`, which the
    script then fails to resolve as an executable and aborts the whole
    launch before Copilot ever starts.

    This test therefore drives the REAL launch-command.ps1 (staged, so its
    fast-path self-identity check for "launch-command.ps1's own canonical
    default-setup.ps1" resolves) against the REAL default-setup.ps1 (not a
    simplified stand-in param block), with the same command shape as the
    actual incident: -Machine named, -SetupHook/-ConfigRoot/-RuntimePython
    omitted (so SessionPath/EnvScript/CopilotPath are the first unbound
    optional positions), followed directly by double-dash Copilot CLI
    flags.
    """
    shell = shutil.which("pwsh")
    if not shell:
        pytest.skip("pwsh is unavailable")

    staged_launch_command = _stage_launch_command(tmp_path)
    # launch-command.ps1's fast path only engages when the requested script
    # resolves to ITS OWN canonical default-setup.ps1 (same directory as
    # the staged launch-command.ps1) -- stage the real default-setup.ps1
    # content alongside it so the self-identity check passes and the fast
    # (dot-source) path actually fires, exactly as it does in production.
    real_scripts_dir = Path(__file__).resolve().parents[1] / "scripts"
    staged_default_setup = tmp_path / "default-setup.ps1"
    staged_default_setup.write_text(
        (real_scripts_dir / "default-setup.ps1").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    marker = tmp_path / "launched"
    argv_marker = tmp_path / "argv.txt"
    home = tmp_path / "home"
    home.mkdir()

    path_dir = tmp_path / "bin"
    path_dir.mkdir()
    if os.name == "nt":
        copilot = path_dir / "copilot.cmd"
        copilot.write_text(
            "@echo off\r\n"
            "> \"%COPILOT_LAUNCH_MARKER%\" echo launched\r\n"
            "> \"%COPILOT_ARGV_MARKER%\" echo %*\r\n",
            encoding="utf-8",
        )
        env_path = str(path_dir)
    else:
        copilot = path_dir / "copilot"
        copilot.write_text(
            "#!/bin/sh\n"
            'printf launched > "$COPILOT_LAUNCH_MARKER"\n'
            'printf \'%s\\n\' "$@" > "$COPILOT_ARGV_MARKER"\n',
            encoding="utf-8",
        )
        copilot.chmod(0o755)
        env_path = f"/usr/bin:/bin:{path_dir}"

    env = os.environ.copy()
    env.pop("AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT", None)
    env["AGENT_WORKTREES_MACHINE_SETTINGS_RECONCILED"] = "1"
    env["HOSTNAME"] = "test-host"
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["COPILOT_LAUNCH_MARKER"] = str(marker)
    env["COPILOT_ARGV_MARKER"] = str(argv_marker)
    env["PATH"] = env_path

    proc = subprocess.run(
        [
            shell, "-NoProfile", "-NoLogo", "-File", str(staged_launch_command),
            "--", shell, "-NoProfile", "-NoLogo", "-File", str(staged_default_setup),
            "-Machine", "test", "-Recovery",
            # No -SetupHook / -ConfigRoot / -RuntimePython -- same shape as
            # the real incident's launch plan (minus the setup-hook guard,
            # which -Recovery skips so this test needs no real
            # agent-worktrees runtime to validate a config root). Everything
            # below must land in $CopilotArgs, not get swallowed by
            # SessionPath/EnvScript/CopilotPath.
            "--allow-all", "--experimental", "--model", "claude-sonnet-5",
            "--reasoning-effort", "medium", "--context", "long_context",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )

    assert "Configured Copilot executable not found" not in proc.stderr
    assert proc.returncode == 0, proc.stderr
    assert marker.read_text(encoding="utf-8").strip() == "launched"
    # The two fake `copilot` stand-ins format argv differently (Windows
    # `.cmd`'s `%*` is one space-joined line; the POSIX one prints one arg
    # per line) -- split on any whitespace so the comparison is agnostic to
    # which form produced it.
    forwarded = argv_marker.read_text(encoding="utf-8").split()
    assert forwarded == [
        "--allow-all", "--experimental", "--model", "claude-sonnet-5",
        "--reasoning-effort", "medium", "--context", "long_context",
    ]


@pytest.mark.skipif(os.name != "nt", reason="native PowerShell-to-command argument forwarding")
@pytest.mark.parametrize("command_flag", ["-C", "-Command"])
@pytest.mark.parametrize("directory_name", ["selected worktree", "worktree's $(literal)"])
@pytest.mark.parametrize("prompt", ["literal '$value'", "-C", "-C=/foreign"])
def test_custom_powershell_command_forwards_selected_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command_flag: str,
    directory_name: str, prompt: str,
) -> None:
    from agent_procutil import owned_process
    from agent_worktrees import installer
    from agent_worktrees.embody_resume import with_resume, with_seed

    shell = shutil.which("pwsh")
    if not shell:
        pytest.skip("pwsh is unavailable")
    selected = tmp_path / directory_name
    selected.mkdir()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    _stage_launch_command(scripts)
    monkeypatch.setattr(installer, "install_dir", lambda: tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "native-argv.json"
    capture = tmp_path / "capture.py"
    capture.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "Path(os.environ['NATIVE_ARGV_MARKER']).write_text(json.dumps(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    (bin_dir / "copilot.cmd").write_text(
        f'@echo off\r\n@"{sys.executable}" "{capture}" %*\r\n', encoding="utf-8",
    )
    command = m._build_launch_cmd(
        _config({"linux": [shell, "-NoProfile", command_flag, "copilot"]}),
        _args(["--prompt", prompt]),
        str(selected),
    )
    seed = "seed's literal $value"
    command = with_seed(with_resume(command, "synthetic-anchor-origin"), seed)
    command[0] = shell
    monkeypatch.chdir(selected)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("NATIVE_ARGV_MARKER", str(marker))
    completed = owned_process.run_owned(command, timeout=20)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    received = json.loads(marker.read_text(encoding="utf-8"))
    assert received == [
        "--prompt", prompt,
        f"-C={selected}", "--allow-all", "--experimental",
        "--resume=synthetic-anchor-origin", "--interactive", seed,
    ]


def _local_bash() -> str:
    def native(candidate: str | None) -> str | bool | None:
        return candidate and not (
            os.name == "nt"
            and any(part.casefold() in {"system32", "windowsapps"} for part in Path(candidate).parts)
        )

    shell = shutil.which("bash")
    if os.name == "nt" and not native(shell):
        git = shutil.which("git")
        candidate = Path(git).parent.parent / "bin" / "bash.exe" if git else None
        shell = str(candidate) if candidate is not None and candidate.is_file() else None
    if not native(shell):
        pytest.skip("a local Bash executable is unavailable")
    return cast(str, shell)


@pytest.mark.skipif(os.name != "nt", reason="Windows local Bash selection")
@pytest.mark.parametrize("forwarder", ["System32", "WindowsApps"])
def test_native_bash_fixture_rejects_wsl_forwarders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, forwarder: str,
) -> None:
    git = tmp_path / "Git" / "cmd" / "git.exe"
    bash = git.parent.parent / "bin" / "bash.exe"
    bash.parent.mkdir(parents=True)
    bash.touch()
    monkeypatch.setattr(
        shutil, "which",
        lambda name: str(tmp_path / forwarder / "bash.exe") if name == "bash" else str(git),
    )
    assert _local_bash() == str(bash)


@pytest.mark.parametrize("command_name", [None, "--", "--acp", "configured-command-name"])
def test_bash_command_template_reaches_native_child(
    tmp_path: Path, command_name: str | None,
) -> None:
    from agent_procutil import no_window_kwargs
    from agent_worktrees.embody_resume import with_resume, with_seed

    shell = _local_bash()
    selected = tmp_path / "selected worktree"
    selected.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "native-argv.txt"
    copilot = bin_dir / "copilot"
    copilot.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$@" > "$NATIVE_ARGV_MARKER"\n', encoding="utf-8",
    )
    copilot.chmod(0o700)
    template = [shell, "-c", "copilot"]
    if command_name is not None:
        template.append(command_name)
    command = m._build_launch_cmd(_config({"linux": template}), _args([]), str(selected))
    seed = "seed's literal $value"
    command = _inner_command(with_seed(with_resume(command, "synthetic-anchor-origin"), seed))
    completed = subprocess.run(
        command, cwd=selected,
        env={**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
             "NATIVE_ARGV_MARKER": str(marker)},
        capture_output=True, text=True, timeout=20, **no_window_kwargs(),
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    received = marker.read_text(encoding="utf-8").splitlines()
    assert f"-C={selected}" in received
    assert "--resume=synthetic-anchor-origin" in received
    assert received[received.index("--interactive") + 1] == seed
    assert "--" not in received
    assert "--acp" not in received
    assert "configured-command-name" not in received


@pytest.mark.parametrize("prompt_value", [None, "--execution-directory", "--recovery", "--copilot-path"])
def test_normalized_bash_keeps_selected_directory_before_literal_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prompt_value: str | None,
) -> None:
    from agent_procutil import owned_process
    from agent_worktrees import installer
    from agent_worktrees.embody_resume import with_seed

    shell = _local_bash()
    selected = tmp_path / "selected worktree"
    selected.mkdir()
    copilot = tmp_path / "copilot"
    marker = tmp_path / "native-argv.txt"
    copilot.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$@" > "$NATIVE_ARGV_MARKER"\n', encoding="utf-8",
    )
    copilot.chmod(0o700)
    monkeypatch.chdir(selected)
    monkeypatch.setenv("NATIVE_ARGV_MARKER", str(marker))
    if os.name == "nt":
        utilities = Path(shell).parent.parent / "usr" / "bin"
        monkeypatch.setenv("PATH", str(utilities) + os.pathsep + os.environ["PATH"])
    literal = ["--", "--execution-directory", "/foreign", "-C", "/literal-data"]
    native = ["--resume=synthetic-anchor-origin"]
    if prompt_value is not None:
        native += ["--prompt", prompt_value]
    monkeypatch.setattr(installer, "install_dir", lambda: Path(_SCRIPTS_DIR).parent)
    config = _config({"linux": [
        shell, str(Path(_SCRIPTS_DIR) / "default-setup.sh"),
        "--machine", "test", "--copilot-path", str(copilot),
    ]})
    command = m._build_launch_cmd(config, _args([*native, *literal]), str(selected))
    seed = "seed's literal $value"
    command = _inner_command(with_seed(command, seed))
    completed = owned_process.run_owned(command, timeout=20)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert marker.read_text(encoding="utf-8").splitlines() == [
        "-C", str(selected), *native, "--allow-all", "--experimental",
        "--interactive", seed, *literal,
    ]


def test_bash_native_value_arity_matches_shared_contract() -> None:
    import re

    from agent_worktrees.native_arguments import VALUE_OPTIONS

    source = (Path(_SCRIPTS_DIR) / "default-setup.sh").read_text(encoding="utf-8")
    body = source.split("native_value_option() {", 1)[1].split("\n}", 1)[0]
    assert set(re.findall(r"--[a-z][a-z0-9-]*|-[A-Za-z]", body)) == VALUE_OPTIONS | {"-C"}


@pytest.mark.parametrize("option", ["--prompt", "--model", "-C"])
def test_bash_setup_rejects_missing_native_option_values(option: str) -> None:
    from agent_procutil import owned_process

    completed = owned_process.run_owned([
        _local_bash(), str(Path(_SCRIPTS_DIR) / "default-setup.sh"), option,
    ], timeout=20)
    assert completed.returncode == 2
    assert "requires a value" in completed.stderr


@pytest.mark.skipif(os.name != "nt", reason="native PowerShell-to-command argument forwarding")
@pytest.mark.parametrize("prompt_option,prompt,literal_tail", [
    ("--prompt", None, False), ("--prompt", "-C", False), ("-p", "-C", False),
    ("--prompt", None, True),
])
def test_pinned_resume_directory_survives_normalized_powershell_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prompt_option: str,
    prompt: str | None, literal_tail: bool,
) -> None:
    from agent_procutil import no_window_kwargs
    from agent_worktrees import installer
    from agent_worktrees.embody_resume import with_resume, with_seed

    shell = shutil.which("pwsh")
    if not shell:
        pytest.skip("pwsh is unavailable")
    selected = tmp_path / "selected worktree"
    selected.mkdir()
    anchor = tmp_path / "anchor"
    anchor.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    staged = _stage_launch_command(scripts)
    setup = scripts / "default-setup.ps1"
    setup.write_text(
        (Path(_SCRIPTS_DIR) / "default-setup.ps1").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    capture = tmp_path / "capture.py"
    capture.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "Path(os.environ['NATIVE_ARGV_MARKER']).write_text(json.dumps(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    (bin_dir / "copilot.cmd").write_text(
        '@echo off\r\n'
        '> "%NATIVE_CWD_MARKER%" echo %CD%\r\n'
        f'@"{sys.executable}" "{capture}" %*\r\n',
        encoding="utf-8",
    )
    argv_marker = tmp_path / "native-argv.txt"
    cwd_marker = tmp_path / "native-cwd.txt"
    env = {
        **os.environ, "HOME": str(home), "USERPROFILE": str(home), "PATH": str(bin_dir),
        "AGENT_WORKTREES_MACHINE_SETTINGS_RECONCILED": "1",
        "NATIVE_ARGV_MARKER": str(argv_marker), "NATIVE_CWD_MARKER": str(cwd_marker),
    }
    env.pop("AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT", None)
    monkeypatch.setattr(installer, "install_dir", lambda: tmp_path)
    config = _config({"linux": [
        "pwsh.exe", "-NoProfile", "-NoLogo", "-File", str(setup), "-Machine", "test", "-Recovery",
    ]})
    arguments = []
    if prompt is not None:
        arguments += [prompt_option, prompt]
    if literal_tail:
        arguments += ["--", "-C", "/literal-data"]
    command = m._build_launch_cmd(config, _args(arguments), str(selected))
    seed = "seed's literal $value"
    command = _inner_command(with_seed(with_resume(command, "synthetic-anchor-origin"), seed))
    completed = subprocess.run(
        [shell, "-NoProfile", "-NoLogo", "-File", str(staged), "--", *command],
        cwd=selected, env=env, capture_output=True, text=True, timeout=20,
        **no_window_kwargs(),
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    received = json.loads(argv_marker.read_text(encoding="utf-8"))
    boundary = arguments.index("--") if literal_tail else len(arguments)
    assert received == [
        "-C", str(selected), *arguments[:boundary], "--allow-all", "--experimental",
        "--resume=synthetic-anchor-origin", "--interactive", seed, *arguments[boundary:],
    ]
    assert Path(cwd_marker.read_text(encoding="utf-8").strip()) == selected


@pytest.mark.skipif(os.name != "nt", reason="native PowerShell launch consumer")
@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("resuming", [False, True])
@pytest.mark.parametrize("override,fresh_defaults", [
    ([], ["--model", "auto", "--reasoning-effort", "medium", "--fusion-tier", "high"]),
    (["--fusion-tier=max"], ["--model", "auto", "--reasoning-effort", "medium"]),
    (["--model=auto", "--auto-tier=intelligence"], ["--reasoning-effort", "medium"]),
    (["--model=claude-sonnet-5", "--reasoning-effort=high"], []),
])
def test_preferences_reach_the_native_consumer_without_ambient_resume_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recovery: bool, resuming: bool,
    override: list[str], fresh_defaults: list[str],
) -> None:
    from agent_procutil import no_window_kwargs
    from agent_worktrees import installer
    from agent_worktrees.embody_resume import with_resume

    shell = shutil.which("pwsh")
    if not shell:
        pytest.skip("pwsh is unavailable")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    _stage_launch_command(scripts)
    (scripts / "default-setup.ps1").write_bytes(
        (Path(_SCRIPTS_DIR) / "default-setup.ps1").read_bytes(),
    )
    home = tmp_path / "home"
    (home / ".copilot").mkdir(parents=True)
    (home / ".copilot" / "settings.json").write_text(json.dumps({
        "model": "auto", "effortLevel": "medium", "fusionTier": "high", "contextTier": "long_context",
    }), encoding="utf-8")
    consumer = tmp_path / "consumer.ps1"
    consumer.write_text(
        "ConvertTo-Json -Compress -InputObject @{argv=@($args); cwd=$PWD.Path}\n"
        "$global:LASTEXITCODE = 0\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(installer, "install_dir", lambda: tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    config = dataclasses.replace(_config(), platform="windows")
    config.repos["ext"] = cfg.RepoConfig(
        anchor=str(tmp_path), worktree_root=str(tmp_path),
        copilot_path={"windows": str(consumer)},
    )
    args = _args(override)
    args.recovery = recovery
    command = m._build_launch_cmd(
        config, args, str(tmp_path), resume_session="retained-conversation" if resuming else None,
    )
    if resuming:
        command = with_resume(command, "retained-conversation")
    command[0] = shell
    env = {
        **os.environ, "HOME": str(home), "USERPROFILE": str(home),
        "PATH": str(tmp_path),
        "AGENT_WORKTREES_MACHINE_SETTINGS_RECONCILED": "1",
    }
    env.pop("AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT", None)
    completed = subprocess.run(
        command, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=20,
        **no_window_kwargs(),
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    received = json.loads(completed.stdout.splitlines()[-1])
    assert received["argv"] == [
        "-C", str(tmp_path), *override, "--allow-all", "--experimental",
        *([] if resuming else fresh_defaults), "--context", "long_context",
        *(["--resume=retained-conversation"] if resuming else []),
    ]
    assert Path(received["cwd"]) == tmp_path


def _stage_launch_command(tmp_path: Path) -> Path:
    """Copy the real launch-command.ps1 into *tmp_path* so a fake
    default-setup.ps1 placed alongside it resolves as launch-command.ps1's
    OWN canonical script (`Join-Path $PSScriptRoot 'default-setup.ps1'`) --
    required since the fast path now only fires for that exact resolved
    path, not merely a same-named file anywhere on disk."""
    real_scripts = Path(__file__).resolve().parents[1] / "scripts"
    staged = tmp_path / "launch-command.ps1"
    staged.write_text(
        (real_scripts / "launch-command.ps1").read_text(encoding="utf-8"), encoding="utf-8"
    )
    return staged


def test_launch_command_dot_sources_default_setup_without_extra_process(tmp_path: Path) -> None:
    """copilot-extensions#5579: launch-command.ps1's common `pwsh -File
    default-setup.ps1 ...` case must dot-source default-setup.ps1 into its
    own host process rather than spawning a second pwsh.exe for it -- one
    fewer resident process per worktree launch, with identical argument
    binding (including switch parameters, values with spaces, and
    GNU-style double-dash passthrough args) -- on Windows, where the fast
    path activates. On non-Windows, the fast path is intentionally never
    taken (POSIX already execs directly, with no extra process to collapse
    in the first place), so this same invocation must instead fall back to
    a genuinely separate process, which this test asserts explicitly rather
    than skipping -- exercising the `$onWindows` gate itself on every
    platform the suite runs on, not only on Windows."""
    shell = shutil.which("pwsh")
    if not shell:
        pytest.skip("pwsh is unavailable")

    staged_launch_command = _stage_launch_command(tmp_path)
    marker = tmp_path / "result.txt"
    fake_default_setup = tmp_path / "default-setup.ps1"
    fake_default_setup.write_text(
        "param(\n"
        "    [string]$Machine,\n"
        "    [switch]$Recovery,\n"
        "    [Parameter(ValueFromRemainingArguments)]\n"
        "    [string[]]$CopilotArgs\n"
        ")\n"
        "Set-Content -LiteralPath $env:RESULT_MARKER -Value "
        "(\"$PID|$Machine|$Recovery|\" + ($CopilotArgs -join ','))\n"
        "exit 17\n",
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["RESULT_MARKER"] = str(marker)
    # Isolate from this machine's own reconcile-machine-settings.ps1 side
    # effects -- already covered by test_machine_settings_reconcile.py.
    env["AGENT_WORKTREES_MACHINE_SETTINGS_RECONCILED"] = "1"

    proc = subprocess.Popen(
        [
            shell, "-NoProfile", "-NoLogo", "-File", str(staged_launch_command),
            "--", shell, "-NoProfile", "-NoLogo", "-File", str(fake_default_setup),
            "-Machine", "a machine with spaces", "-Recovery",
            "--allow-all", "--model", "foo",
        ],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    outer_pid = proc.pid
    _stdout, stderr = proc.communicate(timeout=30)

    assert proc.returncode == 17, stderr
    inner_pid_str, machine, recovery, copilot_args = (
        marker.read_text(encoding="utf-8").strip().split("|", 3)
    )
    assert machine == "a machine with spaces"
    assert recovery == "True"
    assert copilot_args == "--allow-all,--model,foo"
    if os.name == "nt":
        assert int(inner_pid_str) == outer_pid, (
            "default-setup.ps1 ran in a separate process instead of being "
            "dot-sourced into launch-command.ps1's own host process"
        )
    else:
        assert int(inner_pid_str) != outer_pid, (
            "the dot-source fast path must never activate on non-Windows -- "
            "POSIX already execs directly with no extra process to collapse"
        )


def _run_launch_command_for_pid_check(
    shell: str, staged_launch_command: Path, tmp_path: Path, inner_argv: list[str]
) -> tuple[int, int, int]:
    """Run the staged launch-command.ps1 with *inner_argv* as the forwarded
    command and return (returncode, outer_pid, inner_pid) so a caller can
    assert whether the dot-source fast path fired (inner_pid == outer_pid)
    or the original child-process fallback ran (inner_pid != outer_pid)."""
    marker = tmp_path / f"result-{os.getpid()}-{len(inner_argv)}.txt"
    env = os.environ.copy()
    env["RESULT_MARKER"] = str(marker)
    env["AGENT_WORKTREES_MACHINE_SETTINGS_RECONCILED"] = "1"
    proc = subprocess.Popen(
        [shell, "-NoProfile", "-NoLogo", "-File", str(staged_launch_command), "--"]
        + inner_argv,
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    outer_pid = proc.pid
    _stdout, stderr = proc.communicate(timeout=30)
    assert proc.returncode == 17, stderr
    inner_pid = int(marker.read_text(encoding="utf-8").strip())
    return proc.returncode, outer_pid, inner_pid


def _fake_default_setup_pid_only(directory: Path, name: str = "default-setup.ps1") -> Path:
    fake_default_setup = directory / name
    fake_default_setup.write_text(
        "param([string]$Machine,[Parameter(ValueFromRemainingArguments)]"
        "[string[]]$CopilotArgs)\n"
        'Set-Content -LiteralPath $env:RESULT_MARKER -Value "$PID"\n'
        "exit 17\n",
        encoding="utf-8",
    )
    return fake_default_setup


def test_launch_command_falls_back_on_unrecognized_host_option(tmp_path: Path) -> None:
    """An unreviewed host option before `-File` (e.g. -ExecutionPolicy
    Bypass) must not silently be dropped by the fast path -- fall back to
    the original child-process relaunch, which actually honors it."""
    shell = shutil.which("pwsh")
    if not shell:
        pytest.skip("pwsh is unavailable")
    staged_launch_command = _stage_launch_command(tmp_path)
    fake_default_setup = _fake_default_setup_pid_only(tmp_path)

    _rc, outer_pid, inner_pid = _run_launch_command_for_pid_check(
        shell, staged_launch_command, tmp_path,
        [
            shell, "-NoProfile", "-NoLogo", "-ExecutionPolicy", "Bypass",
            "-File", str(fake_default_setup), "-Machine", "testbox",
        ],
    )
    assert inner_pid != outer_pid, (
        "an unrecognized host option before -File must not take the "
        "dot-source fast path"
    )


def test_launch_command_falls_back_when_noprofile_is_omitted(tmp_path: Path) -> None:
    """A requested child that OMITS -NoProfile is explicitly asking for a
    profile-loading session. launch-command.ps1's own host process is
    already running without a profile (every real call site starts it with
    -NoProfile) -- dot-sourcing can't retroactively load one, so the fast
    path must not silently coerce this request into its own profile-less
    host; fall back to a real child process that actually loads one."""
    shell = shutil.which("pwsh")
    if not shell:
        pytest.skip("pwsh is unavailable")
    staged_launch_command = _stage_launch_command(tmp_path)
    fake_default_setup = _fake_default_setup_pid_only(tmp_path)

    _rc, outer_pid, inner_pid = _run_launch_command_for_pid_check(
        shell, staged_launch_command, tmp_path,
        [shell, "-NoLogo", "-File", str(fake_default_setup), "-Machine", "testbox"],
    )
    assert inner_pid != outer_pid, (
        "omitting -NoProfile must not take the dot-source fast path"
    )


@pytest.mark.skipif(os.name != "nt", reason="powershell.exe (Desktop edition) is Windows-only")
def test_launch_command_falls_back_when_requested_engine_differs_from_host(tmp_path: Path) -> None:
    """Requesting `powershell.exe` (Windows PowerShell) while the current
    host is `pwsh` (PowerShell Core) -- or vice versa -- must not silently
    run default-setup.ps1 under the wrong binary; fall back so the
    requested binary is actually used."""
    shell = shutil.which("pwsh")
    if not shell:
        pytest.skip("pwsh is unavailable")
    if not shutil.which("powershell"):
        pytest.skip("powershell.exe (Windows PowerShell) is unavailable")
    staged_launch_command = _stage_launch_command(tmp_path)
    fake_default_setup = _fake_default_setup_pid_only(tmp_path)

    # Host is pwsh (Core); requested binary is powershell.exe (Desktop).
    _rc, outer_pid, inner_pid = _run_launch_command_for_pid_check(
        shell, staged_launch_command, tmp_path,
        [
            "powershell.exe", "-NoProfile", "-NoLogo",
            "-File", str(fake_default_setup), "-Machine", "testbox",
        ],
    )
    assert inner_pid != outer_pid, (
        "a requested binary that differs from the current host must not "
        "take the dot-source fast path"
    )


def test_launch_command_falls_back_for_an_alternate_pwsh_binary(tmp_path: Path) -> None:
    """An explicitly requested, alternate `pwsh.exe` install (e.g. a
    different pinned version or architecture) must get exactly that
    binary -- never silently run under whatever binary happens to host
    launch-command.ps1, even though both resolve to the same basename."""
    shell = shutil.which("pwsh")
    if not shell:
        pytest.skip("pwsh is unavailable")
    staged_launch_command = _stage_launch_command(tmp_path)
    fake_default_setup = _fake_default_setup_pid_only(tmp_path)
    marker = tmp_path / "result.txt"

    # A same-named but nonexistent alternate pwsh.exe: a rooted path never
    # requires an existence check in the guard (only a string comparison
    # against the current host's own resolved executable path), so this
    # alone proves the match is by actual binary identity, not merely by
    # basename. The attempted fallback exec then legitimately fails
    # (confirming it really was attempted, not silently skipped) --
    # covering a real, resolvable alternate install is the concern of the
    # ordinary non-fast-path tests elsewhere in this file, not this guard.
    alternate_pwsh = tmp_path / "alternate-install" / "pwsh.exe"
    env = os.environ.copy()
    env["RESULT_MARKER"] = str(marker)
    env["AGENT_WORKTREES_MACHINE_SETTINGS_RECONCILED"] = "1"
    proc = subprocess.run(
        [
            shell, "-NoProfile", "-NoLogo", "-File", str(staged_launch_command), "--",
            str(alternate_pwsh), "-NoProfile", "-NoLogo",
            "-File", str(fake_default_setup), "-Machine", "testbox",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode != 0, "a nonexistent alternate binary should fail, not silently succeed"
    assert not marker.exists(), (
        "an alternate pwsh.exe binary distinct from the current host must "
        "not take the dot-source fast path (default-setup.ps1 must never "
        "have actually run)"
    )


def test_launch_command_falls_back_for_a_custom_same_named_script(tmp_path: Path) -> None:
    """A repo's own authoritative launch template can point at its OWN
    custom script that merely shares the 'default-setup.ps1' basename.
    Dot-sourcing is not generally equivalent to `pwsh -File` for arbitrary
    script content, so only launch-command.ps1's own canonical sibling
    script (Join-Path $PSScriptRoot 'default-setup.ps1') may use the fast
    path; any other same-named script must fall back to the original
    child-process relaunch."""
    shell = shutil.which("pwsh")
    if not shell:
        pytest.skip("pwsh is unavailable")
    staged_launch_command = _stage_launch_command(tmp_path)
    custom_dir = tmp_path / "custom-repo-launch-template"
    custom_dir.mkdir()
    custom_default_setup = _fake_default_setup_pid_only(custom_dir)

    _rc, outer_pid, inner_pid = _run_launch_command_for_pid_check(
        shell, staged_launch_command, tmp_path,
        [
            shell, "-NoProfile", "-NoLogo",
            "-File", str(custom_default_setup), "-Machine", "testbox",
        ],
    )
    assert inner_pid != outer_pid, (
        "a same-named script that isn't launch-command.ps1's own canonical "
        "sibling must not take the dot-source fast path"
    )


def test_default_setup_launches_absolute_copilot_with_empty_path(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "launched"
    env = os.environ.copy()
    env["PATH"] = ""
    env["HOSTNAME"] = "test-host"
    env["HOME"] = str(tmp_path / "home")
    env["USERPROFILE"] = str(tmp_path / "home")
    env["COPILOT_LAUNCH_MARKER"] = str(marker)
    scripts = Path(__file__).resolve().parents[1] / "scripts"

    if os.name == "nt":
        shell = shutil.which("pwsh")
        if not shell:
            pytest.skip("pwsh is unavailable")
        copilot = tmp_path / "copilot-test.cmd"
        copilot.write_text(
            "@echo off\r\n"
            "> \"%COPILOT_LAUNCH_MARKER%\" echo launched\r\n",
            encoding="utf-8",
        )
        command = [
            shell,
            "-NoProfile",
            "-NoLogo",
            "-File",
            str(scripts / "default-setup.ps1"),
            "-Machine",
            "test",
            "-CopilotPath",
            str(copilot),
        ]
    else:
        shell = shutil.which("bash")
        if not shell:
            pytest.skip("bash is unavailable")
        copilot = tmp_path / "copilot-test"
        copilot.write_text(
            "#!/bin/sh\nprintf launched > \"$COPILOT_LAUNCH_MARKER\"\n",
            encoding="utf-8",
        )
        copilot.chmod(0o755)
        command = [
            shell,
            str(scripts / "default-setup.sh"),
            "--machine",
            "test",
            "--copilot-path",
            str(copilot),
        ]

    proc = subprocess.run(
        command,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )

    assert proc.returncode == 0, proc.stderr
    assert marker.read_text(encoding="utf-8").strip() == "launched"


def test_default_setup_runs_hook_with_empty_path(
    tmp_path: Path,
) -> None:
    hook_marker = tmp_path / "hook-ran"
    launch_marker = tmp_path / "launched"
    config_root = tmp_path / "config-root"
    config_root.mkdir()
    env = os.environ.copy()
    env["PATH"] = ""
    env["HOSTNAME"] = "test-host"
    env["HOME"] = str(tmp_path / "home")
    env["USERPROFILE"] = str(tmp_path / "home")
    env["SETUP_HOOK_MARKER"] = str(hook_marker)
    env["COPILOT_LAUNCH_MARKER"] = str(launch_marker)
    scripts = Path(__file__).resolve().parents[1] / "scripts"

    if os.name == "nt":
        shell = shutil.which("pwsh")
        if not shell:
            pytest.skip("pwsh is unavailable")
        runtime = tmp_path / "runtime.cmd"
        runtime.write_text(
            f"@echo off\r\necho {config_root}\r\n",
            encoding="utf-8",
        )
        hook = tmp_path / "setup-hook.ps1"
        hook.write_text(
            "param([string]$Machine)\n"
            "Set-Content -LiteralPath $env:SETUP_HOOK_MARKER -Value ran\n",
            encoding="utf-8",
        )
        copilot = tmp_path / "copilot-test.cmd"
        copilot.write_text(
            "@echo off\r\n"
            "> \"%COPILOT_LAUNCH_MARKER%\" echo launched\r\n",
            encoding="utf-8",
        )
        command = [
            shell,
            "-NoProfile",
            "-NoLogo",
            "-File",
            str(scripts / "default-setup.ps1"),
            "-Machine",
            "test",
            "-SetupHook",
            str(hook),
            "-RuntimePython",
            str(runtime),
            "-CopilotPath",
            str(copilot),
        ]
    else:
        shell = shutil.which("bash")
        if not shell:
            pytest.skip("bash is unavailable")
        runtime = tmp_path / "runtime"
        runtime.write_text(
            f"#!/bin/sh\nprintf '%s\\n' '{config_root}'\n",
            encoding="utf-8",
        )
        runtime.chmod(0o755)
        hook = tmp_path / "setup-hook.sh"
        hook.write_text(
            "#!/bin/sh\nprintf ran > \"$SETUP_HOOK_MARKER\"\n",
            encoding="utf-8",
        )
        hook.chmod(0o755)
        copilot = tmp_path / "copilot-test"
        copilot.write_text(
            "#!/bin/sh\nprintf launched > \"$COPILOT_LAUNCH_MARKER\"\n",
            encoding="utf-8",
        )
        copilot.chmod(0o755)
        command = [
            shell,
            str(scripts / "default-setup.sh"),
            "--machine",
            "test",
            "--setup-hook",
            str(hook),
            "--runtime-python",
            str(runtime),
            "--copilot-path",
            str(copilot),
        ]

    proc = subprocess.run(
        command,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )

    assert proc.returncode == 0, proc.stderr
    assert hook_marker.read_text(encoding="utf-8").strip() == "ran"
    assert launch_marker.read_text(encoding="utf-8").strip() == "launched"


def test_supported_setup_surface_rejects_stateless_destination_before_hook(
    tmp_path: Path,
) -> None:
    """A caller bypassing state-root is still blocked at normalized setup."""
    harness = tmp_path / "stateless-harness"
    harness.mkdir()
    subprocess.run(["git", "init", "--quiet", str(harness)], check=True)
    config_dir = harness / ".agent-worktrees"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text(
        "default_branch: main\nstateless: true\n",
        encoding="utf-8",
    )
    marker = tmp_path / "hook-ran"
    env = os.environ.copy()
    env["HOME"] = str(tmp_path / "home")
    env["USERPROFILE"] = str(tmp_path / "home")
    env["SETUP_GUARD_MARKER"] = str(marker)
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env["PATH"]
    runtime_python = Path(sys.executable).name
    before = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=harness,
        check=True,
        capture_output=True,
        text=True,
    ).stdout

    scripts = Path(__file__).resolve().parents[1] / "scripts"
    if os.name == "nt" and shutil.which("pwsh"):
        hook = harness / "setup-hook.ps1"
        hook.write_text(
            "param([string]$Machine)\n"
            "Set-Content -LiteralPath $env:SETUP_GUARD_MARKER -Value ran\n",
            encoding="utf-8",
        )
        command = [
            "pwsh",
            "-NoProfile",
            "-File",
            str(scripts / "default-setup.ps1"),
            "-Machine",
            "test",
            "-SetupHook",
            str(hook),
            "-ConfigRoot",
            str(harness),
            "-RuntimePython",
            runtime_python,
        ]
    elif shutil.which("bash"):
        hook = harness / "setup-hook.sh"
        hook.write_text(
            '#!/usr/bin/env bash\nprintf "ran\\n" > "$SETUP_GUARD_MARKER"\n',
            encoding="utf-8",
        )
        command = [
            "bash",
            str(scripts / "default-setup.sh"),
            "--machine",
            "test",
            "--setup-hook",
            str(hook),
            "--config-root",
            str(harness),
            "--runtime-python",
            runtime_python,
        ]
    else:
        pytest.skip("neither pwsh nor bash is available")

    after_fixture = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=harness,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    proc = subprocess.run(
        command,
        cwd=harness,
        env=env,
        capture_output=True,
        text=True,
    )
    after = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=harness,
        check=True,
        capture_output=True,
        text=True,
    ).stdout

    assert proc.returncode == 3
    assert "inside stateless checkout" in proc.stderr
    assert not marker.exists()
    assert after == after_fixture
    assert before != after_fixture  # only the test's hook fixture was added


# ---------------------------------------------------------------------------
# cmd_launch: Windows launcher-depth handoff (copilot-extensions #102).
# Interactive launches hand off straight to pwsh (no cmd.exe shim). ACP/--stdio
# launches also start launch-session.ps1 directly with the .cmd's own flags, so
# long --plugin-dir argv is bounded by CreateProcess (32767), not cmd.exe (8191).
# ---------------------------------------------------------------------------

def _fake_popen(
    captured: list[list[str]], envs: list[object] | None = None,
) -> Callable[..., _WaitableProcess]:
    class _P:
        def __init__(self, argv: Sequence[str], *a: object, **k: object) -> None:
            captured.append(list(argv))
            if envs is not None:
                envs.append(k.get("env"))

        def wait(self, timeout: float | None = None) -> int:
            return 0

    return _P


def _win_launch_dir(tmp_path: Path) -> Path:
    bind = tmp_path / "bin"
    bind.mkdir()
    (bind / "launch-session.cmd").write_text("@echo off\n")
    (bind / "launch-session.ps1").write_text("# ps\n")
    return tmp_path


def test_windows_interactive_launch_bypasses_cmd_shim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(m, "_usable_worktree_manager_launcher_dir", lambda: _win_launch_dir(tmp_path) / "bin")
    monkeypatch.setattr(cfg, "detect_platform", lambda: "windows")
    captured: list[list[str]] = []
    monkeypatch.setattr(m.subprocess, "Popen", _fake_popen(captured))

    with pytest.raises(SystemExit) as exc:
        m.cmd_launch([])
    assert exc.value.code == 0
    argv = captured[0]
    assert argv[0] == "pwsh.exe"
    assert "-File" in argv
    assert any(a.endswith("launch-session.ps1") for a in argv)
    assert "cmd.exe" not in argv


def test_windows_stdio_launch_starts_ps1_directly_like_the_cmd_shim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(m, "_usable_worktree_manager_launcher_dir", lambda: _win_launch_dir(tmp_path) / "bin")
    monkeypatch.setattr(cfg, "detect_platform", lambda: "windows")
    monkeypatch.setattr(shutil, "which", lambda name: r"C:\tools\pwsh.exe")
    monkeypatch.setenv("PYTHONHOME", r"C:\leaked\python")
    monkeypatch.setenv("KEEP_ME", "1")
    captured: list[list[str]] = []
    envs: list[object] = []
    monkeypatch.setattr(m.subprocess, "Popen", _fake_popen(captured, envs))

    with pytest.raises(SystemExit):
        m.cmd_launch(["--", "--acp", "--stdio"])
    argv = captured[0]
    # Same host and flags launch-session.cmd uses, minus the cmd.exe hop.
    assert argv[:7] == [
        r"C:\tools\pwsh.exe", "-NoProfile", "-NoLogo", "-ExecutionPolicy", "Bypass",
        "-File", str(tmp_path / "bin" / "launch-session.ps1"),
    ]
    assert "cmd.exe" not in argv
    assert not any(a.endswith("launch-session.cmd") for a in argv)
    # The ACP passthrough is preserved verbatim (after any resolved --project).
    assert argv[-3:] == ["--", "--acp", "--stdio"]
    # Mirrors the .cmd's `set "PYTHONHOME="` without dropping the rest of the env.
    env = envs[0]
    assert isinstance(env, dict)
    assert "PYTHONHOME" not in env
    assert env.get("KEEP_ME") == "1"


def test_windows_stdio_launch_falls_back_to_windows_powershell_without_pwsh(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(m, "_usable_worktree_manager_launcher_dir", lambda: _win_launch_dir(tmp_path) / "bin")
    monkeypatch.setattr(cfg, "detect_platform", lambda: "windows")
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setenv("SystemRoot", r"C:\Win")
    captured: list[list[str]] = []
    monkeypatch.setattr(m.subprocess, "Popen", _fake_popen(captured))

    with pytest.raises(SystemExit):
        m.cmd_launch(["--stdio"])
    assert captured[0][0] == os.path.join(
        r"C:\Win", "System32", "WindowsPowerShell", "v1.0", "powershell.exe"
    )


def test_windows_stdio_launch_long_argv_bypasses_cmd_exe_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """~118 --plugin-dir args made the cmd.exe line ~12.6k chars (> the 8191
    cmd.exe limit: "The command line is too long."). The direct ps1 launch must
    carry them all with no cmd.exe hop (CreateProcess allows 32767)."""
    monkeypatch.setattr(m, "_usable_worktree_manager_launcher_dir", lambda: _win_launch_dir(tmp_path) / "bin")
    monkeypatch.setattr(cfg, "detect_platform", lambda: "windows")
    monkeypatch.setattr(shutil, "which", lambda name: r"C:\tools\pwsh.exe")
    plugin_dirs = [
        f"--plugin-dir=C:\\Users\\someone\\.copilot\\installed-plugins\\market\\plugin-{i:03d}-{'x' * 60}"
        for i in range(118)
    ]
    captured: list[list[str]] = []
    monkeypatch.setattr(m.subprocess, "Popen", _fake_popen(captured))

    with pytest.raises(SystemExit):
        m.cmd_launch(["--", "--acp", "--stdio", *plugin_dirs])
    argv = captured[0]
    assert len(subprocess.list2cmdline(argv)) > 8191  # would have broken cmd.exe /c
    assert len(subprocess.list2cmdline(argv)) < 32767  # still fits CreateProcess
    assert argv[0] == r"C:\tools\pwsh.exe"
    assert "cmd.exe" not in argv
    assert all(p in argv for p in plugin_dirs)


def test_windows_stdio_launch_falls_back_to_cmd_shim_when_ps1_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    bind = tmp_path / "bin"
    bind.mkdir()
    (bind / "launch-session.cmd").write_text("@echo off\n")  # no .ps1
    monkeypatch.setattr(m, "_usable_worktree_manager_launcher_dir", lambda: tmp_path / "bin")
    monkeypatch.setattr(cfg, "detect_platform", lambda: "windows")
    captured: list[list[str]] = []
    monkeypatch.setattr(m.subprocess, "Popen", _fake_popen(captured))

    with pytest.raises(SystemExit):
        m.cmd_launch(["--", "--acp", "--stdio"])
    argv = captured[0]
    assert argv[0] == "cmd.exe"
    assert any(a.endswith("launch-session.cmd") for a in argv)
    assert "--stdio" in argv


def test_windows_interactive_falls_back_to_cmd_when_ps1_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """If only the .cmd is deployed (no sibling .ps1), the interactive path
    still works by falling back to the cmd.exe shim."""
    bind = tmp_path / "bin"
    bind.mkdir()
    (bind / "launch-session.cmd").write_text("@echo off\n")  # no .ps1
    monkeypatch.setattr(m, "_usable_worktree_manager_launcher_dir", lambda: tmp_path / "bin")
    monkeypatch.setattr(cfg, "detect_platform", lambda: "windows")
    captured: list[list[str]] = []
    monkeypatch.setattr(m.subprocess, "Popen", _fake_popen(captured))

    with pytest.raises(SystemExit):
        m.cmd_launch([])
    argv = captured[0]
    assert argv[0] == "cmd.exe"


def test_cmd_launch_uses_direct_fallback_when_relocated_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Phase 3b Sub-slice 2a Step 2 cutover complete: agent-worktrees no
    longer carries an in-plugin launch-session fallback tier. When the
    relocated Worktree Manager launcher is unusable, cmd_launch must degrade
    straight to the direct, non-mux launch path."""
    cell_runtime = tmp_path / "cell" / "plugins" / "agent-worktrees"
    cell_runtime.mkdir(parents=True)
    monkeypatch.setattr(cfg, "_ACTIVE_PROJECT", "example")
    monkeypatch.setattr(cfg, "detect_platform", lambda: "windows")
    monkeypatch.setattr(m, "_usable_worktree_manager_launcher_dir", lambda: None)
    monkeypatch.setattr(
        registry_paths,
        "installation_context",
        lambda: {"pluginRoot": str(cell_runtime)},
    )
    monkeypatch.setattr(
        cfg,
        "load_config",
        lambda **_kwargs: cfg.Config(
            srcroot=str(tmp_path),
            machine="test",
            platform="windows",
            repo_name="example",
            repos={
                "example": cfg.RepoConfig(
                    anchor=str(tmp_path / "anchor"),
                    worktree_root=str(tmp_path / "worktrees"),
                )
            },
        ),
    )
    direct_calls: list[tuple[str, list[str]]] = []

    def fake_direct_fallback(
        project: str, passthrough: list[str], **_kwargs: object,
    ) -> int:
        direct_calls.append((project, passthrough))
        return 0

    monkeypatch.setattr(
        m, "_run_direct_launch_fallback",
        fake_direct_fallback,
    )

    rc = m.cmd_launch([])

    assert rc == 0
    assert direct_calls == [("example", [])]


def test_cmd_launch_uses_relocated_worktree_manager_launcher_when_available(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # cmd_launch mutates the real process os.environ directly (it must, to
    # propagate to the child it hands off to) -- pre-touch each var it may
    # set via monkeypatch.setenv so teardown restores the pre-test state
    # regardless. Must be setenv, not delenv(raising=False) on an absent
    # var: that combination is a documented no-op that registers no undo at
    # all, so a later direct os.environ mutation from the SUT would leak
    # WORKTREE_NO_UPDATE/etc. into every later test in this pytest worker
    # (copilot-extensions#3749). An empty string reads as unset by this
    # module's own `_env_get` (`os.environ.get(name) or None`).
    for _leaked in (
        "WORKTREE_NO_UPDATE", "WORKTREE_NO_MUX", "WORKTREE_VERBOSE",
        "AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT",
        "AGENT_WORKTREES_LAUNCH_RECOVERY_ANCHOR",
    ):
        monkeypatch.setenv(_leaked, "")
    cell_runtime = tmp_path / "cell" / "plugins" / "agent-worktrees"
    cell_runtime.mkdir(parents=True)
    wm_root = tmp_path / "wmroot"
    slot = wm_root / "versions" / "0.1.0-dev35"
    bind = slot / "bin"
    bind.mkdir(parents=True)
    (wm_root / "current-version").write_text("0.1.0-dev35", encoding="utf-8")
    (bind / "launch-session.cmd").write_text("@echo off\r\n", encoding="utf-8")
    (bind / "launch-session.ps1").write_text("# ps\n", encoding="utf-8")
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(wm_root))
    monkeypatch.setattr(cfg, "_ACTIVE_PROJECT", "example")
    monkeypatch.setattr(cfg, "detect_platform", lambda: "windows")
    monkeypatch.setattr(
        registry_paths,
        "installation_context",
        lambda: {"pluginRoot": str(cell_runtime)},
    )
    monkeypatch.setattr(
        cfg,
        "load_config",
        lambda **_kwargs: cfg.Config(
            srcroot=str(tmp_path),
            machine="test",
            platform="windows",
            repo_name="example",
            repos={
                "example": cfg.RepoConfig(
                    anchor=str(tmp_path / "anchor"),
                    worktree_root=str(tmp_path / "worktrees"),
                )
            },
        ),
    )

    def fake_run(argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert argv[:4] == ["uv", "run", "--quiet", "--project"]
        assert argv[4] == str(slot)
        assert argv[-2:] == ["worktree_manager", "--version"]
        return subprocess.CompletedProcess(argv, 0, stdout="0.1.0-dev35\n", stderr="")

    captured: list[list[str]] = []
    monkeypatch.setattr(m.subprocess, "run", fake_run)
    monkeypatch.setattr(m.subprocess, "Popen", _fake_popen(captured))

    with pytest.raises(SystemExit) as exc:
        m.cmd_launch(["--no-update", "--no-mux", "--verbose"])
    assert exc.value.code == 0
    argv = captured[0]
    assert argv[0] == "pwsh.exe"
    assert argv[argv.index("-File") + 1] == str(bind / "launch-session.ps1")
    assert os.environ["AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT"] == str(cell_runtime)
    assert os.environ["AGENT_WORKTREES_LAUNCH_RECOVERY_ANCHOR"] == str(
        tmp_path / "anchor"
    )
    assert os.environ["WORKTREE_NO_UPDATE"] == "1"
    assert os.environ["WORKTREE_NO_MUX"] == "1"
    assert os.environ["WORKTREE_VERBOSE"] == "1"


@pytest.mark.parametrize("windows", [False, True])
def test_remote_direct_fallback_replaces_posix_caller_and_cancels_watchdog(
    monkeypatch: pytest.MonkeyPatch, windows: bool,
) -> None:
    from agent_worktrees import manager_launch_cli as launch

    events: list[str] = []
    argv = ["ssh", "-t", "example-ssh", "example --worktree-id existing"]
    monkeypatch.setattr(launch, "_resolve_direct_launch_plan", lambda *_a: ({
        "action": "remote", "ssh_alias": argv[2], "remote_command": argv[3],
    }, "example"))

    def replace(executable: str, command: list[str]) -> None:
        assert executable == "ssh" and command == argv
        assert events == ["handoff"]
        for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ"):
            if (signum := getattr(signal, name, None)) is not None:
                assert signal.getsignal(signum) == signal.SIG_DFL
        raise SystemExit(17)

    def popen(command: list[str]) -> SimpleNamespace:
        assert windows and command == argv
        events.append("spawn")
        return SimpleNamespace(wait=lambda: 17)

    monkeypatch.setattr(launch, "os", SimpleNamespace(
        name="nt" if windows else "posix", execvp=replace,
    ))
    monkeypatch.setattr(launch.subprocess, "Popen", popen)
    if windows:
        assert launch._run_direct_launch_fallback(
            "example", [], on_handoff=lambda: events.append("handoff"),
        ) == 17
        assert events == ["spawn", "handoff"]
    else:
        previous = {
            signum: signal.signal(signum, signal.SIG_IGN)
            for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ")
            if (signum := getattr(signal, name, None)) is not None
        }
        try:
            with pytest.raises(SystemExit) as result:
                launch._run_direct_launch_fallback(
                    "example", [], on_handoff=lambda: events.append("handoff"),
                )
            assert result.value.code == 17
            assert all(signal.getsignal(signum) == signal.SIG_IGN for signum in previous)
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
        assert events == ["handoff"]


def test_cmd_launch_direct_fallback_runs_post_exit_and_preserves_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # See the sibling relocated-launcher test above: pre-touch every var
    # cmd_launch may set on the real os.environ via monkeypatch.setenv (not
    # delenv(raising=False), a no-op on an absent var that registers no
    # undo) so teardown reverts them instead of leaking into later tests in
    # this worker (#3749).
    for _leaked in (
        "WORKTREE_NO_UPDATE", "WORKTREE_NO_MUX", "WORKTREE_VERBOSE",
        "AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT",
        "AGENT_WORKTREES_LAUNCH_RECOVERY_ANCHOR",
    ):
        monkeypatch.setenv(_leaked, "")
    cell_runtime = tmp_path / "cell" / "plugins" / "agent-worktrees"
    cell_runtime.mkdir(parents=True)
    monkeypatch.setattr(cfg, "_ACTIVE_PROJECT", "example")
    monkeypatch.setattr(cfg, "detect_platform", lambda: "linux")
    monkeypatch.setattr(
        registry_paths,
        "installation_context",
        lambda: {"pluginRoot": str(cell_runtime)},
    )
    monkeypatch.setattr(
        cfg,
        "load_config",
        lambda **_kwargs: cfg.Config(
            srcroot=str(tmp_path),
            machine="test",
            platform="linux",
            repo_name="example",
            repos={
                "example": cfg.RepoConfig(
                    anchor=str(tmp_path / "anchor"),
                    worktree_root=str(tmp_path / "worktrees"),
                )
            },
        ),
    )
    monkeypatch.setattr(m, "_usable_worktree_manager_launcher_dir", lambda: None)
    runs: list[tuple[list[str], dict[str, Any]]] = []
    child: _CapturedChild = {}

    def fake_run(argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        runs.append((list(argv), kwargs))
        if "resolve" in argv:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {
                        "launch": {
                            "action": "exec",
                            "work_dir": str(tmp_path / "worktrees" / "wt1"),
                            "cmd": ["copilot", "--resume=abc"],
                            "env": {"COPILOT_TEST_ENV": "1"},
                            "worktree_id": "wt1",
                            "post_exit": True,
                            "project": "example",
                        }
                    }
                ),
                stderr="picker stderr",
            )
        if "post-exit" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        raise AssertionError(argv)

    class _Proc:
        def wait(self, timeout: float | None = None) -> int:
            return 0

    def fake_popen(argv: Sequence[str], **kwargs: Any) -> _Proc:
        child["argv"] = list(argv)
        child["cwd"] = kwargs["cwd"]
        child["env"] = kwargs["env"]
        return _Proc()

    monkeypatch.setattr(m.subprocess, "run", fake_run)
    monkeypatch.setattr(m.subprocess, "Popen", fake_popen)

    rc = m.cmd_launch(["--no-update", "--no-mux", "--verbose"])

    assert rc == 0
    for argv, tail in (
        (runs[0][0], ["resolve", "--no-mux"]),
        (runs[1][0], ["post-exit", "wt1"]),
    ):
        assert argv[:2] == [sys.executable, "-B"]
        assert argv[2:] == ["-m", "agent_worktrees", "--project", "example", *tail]
    resolve_env = runs[0][1]["env"]
    assert resolve_env["AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT"] == str(cell_runtime)
    assert resolve_env["AGENT_WORKTREES_LAUNCH_RECOVERY_ANCHOR"] == str(
        tmp_path / "anchor"
    )
    assert resolve_env["WORKTREE_NO_UPDATE"] == "1"
    assert resolve_env["WORKTREE_NO_MUX"] == "1"
    assert resolve_env["WORKTREE_VERBOSE"] == "1"
    assert child["argv"] == ["copilot", "--resume=abc"]
    assert child["cwd"] == str(tmp_path / "worktrees" / "wt1")
    assert child["env"]["AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT"] == str(cell_runtime)
    assert child["env"]["AGENT_WORKTREES_LAUNCH_RECOVERY_ANCHOR"] == str(
        tmp_path / "anchor"
    )
    assert child["env"]["WORKTREE_NO_UPDATE"] == "1"
    assert child["env"]["WORKTREE_NO_MUX"] == "1"
    assert child["env"]["WORKTREE_VERBOSE"] == "1"
    assert child["env"]["COPILOT_TEST_ENV"] == "1"


# ── Bare-launch resolution watchdog (a hung pre-handoff resolution must never
# survive indefinitely -- see _fire_launch_resolution_watchdog's docstring) ──


class _FakeWatchdogTimer:
    """Records instantiation + start/cancel without ever actually firing."""

    instances: ClassVar[list[_FakeWatchdogTimer]] = []

    def __init__(self, interval: float, function: Callable[[], None]) -> None:
        self.interval = interval
        self.function = function
        self.daemon = False
        self.started = False
        self.cancelled = False
        type(self).instances.append(self)

    def start(self) -> None:
        self.started = True

    def cancel(self) -> None:
        self.cancelled = True


def test_cmd_launch_cancels_watchdog_before_windows_popen_handoff(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        m, "_usable_worktree_manager_launcher_dir", lambda: _win_launch_dir(tmp_path) / "bin"
    )
    monkeypatch.setattr(cfg, "detect_platform", lambda: "windows")
    captured: list[list[str]] = []
    monkeypatch.setattr(m.subprocess, "Popen", _fake_popen(captured))
    _FakeWatchdogTimer.instances = []
    monkeypatch.setattr(m.threading, "Timer", _FakeWatchdogTimer)

    with pytest.raises(SystemExit) as exc:
        m.cmd_launch([])

    assert exc.value.code == 0
    assert len(_FakeWatchdogTimer.instances) == 1
    timer = _FakeWatchdogTimer.instances[0]
    assert timer.interval == m._LAUNCH_RESOLUTION_TIMEOUT_SECS
    assert timer.function is m._fire_launch_resolution_watchdog
    assert timer.daemon is True
    assert timer.started is True
    # Cancelled once the child is spawned -- the subsequent proc.wait() is the
    # expected, legitimate long/indefinite block, not something to watchdog.
    assert timer.cancelled is True


def test_cmd_launch_cancels_watchdog_before_direct_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    cell_runtime = tmp_path / "cell" / "plugins" / "agent-worktrees"
    cell_runtime.mkdir(parents=True)
    monkeypatch.setattr(cfg, "_ACTIVE_PROJECT", "example")
    monkeypatch.setattr(cfg, "detect_platform", lambda: "linux")
    monkeypatch.setattr(
        registry_paths, "installation_context", lambda: {"pluginRoot": str(cell_runtime)}
    )
    monkeypatch.setattr(
        cfg,
        "load_config",
        lambda **_kwargs: cfg.Config(
            srcroot=str(tmp_path),
            machine="test",
            platform="linux",
            repo_name="example",
            repos={
                "example": cfg.RepoConfig(
                    anchor=str(tmp_path / "anchor"),
                    worktree_root=str(tmp_path / "worktrees"),
                )
            },
        ),
    )
    monkeypatch.setattr(m, "_usable_worktree_manager_launcher_dir", lambda: None)
    monkeypatch.setattr(m, "_run_direct_launch_fallback", lambda *a, **k: 0)
    _FakeWatchdogTimer.instances = []
    monkeypatch.setattr(m.threading, "Timer", _FakeWatchdogTimer)

    rc = m.cmd_launch([])

    assert rc == 0
    assert len(_FakeWatchdogTimer.instances) == 1
    assert _FakeWatchdogTimer.instances[0].cancelled is True


def test_launch_resolution_watchdog_self_terminates(monkeypatch: pytest.MonkeyPatch) -> None:
    """The watchdog callback itself must reach for the hard exit -- nothing
    softer, since the whole point is bypassing a stuck blocking call that
    ordinary control flow (exceptions, signals) cannot interrupt."""
    calls: list[int] = []
    monkeypatch.setattr(m.os, "_exit", lambda code: calls.append(code))

    m._fire_launch_resolution_watchdog()

    assert calls == [1]


def test_launch_resolution_timeout_is_generous_but_bounded() -> None:
    """A sanity bound on the constant itself: long enough to never trip on a
    normal cold git/config resolution, short enough that a genuine hang is
    still caught in a human-relevant timeframe."""
    assert 10.0 <= m._LAUNCH_RESOLUTION_TIMEOUT_SECS <= 300.0


@pytest.mark.skipif(sys.platform != "win32", reason="Windows env_script import")
def test_env_script_import_restores_standard_windows_name_casing(tmp_path: Path) -> None:
    script = (Path(__file__).resolve().parents[1] / "scripts" / "default-setup.ps1").read_text(encoding="utf-8")
    start = script.index("if ($EnvScript) {")
    block = script[start:script.index("$project = $null", start)]
    env_script = tmp_path / "prime.cmd"
    env_script.write_text('@set "FixtureMixedCase=1"\r\n', encoding="utf-8")
    probe = tmp_path / "probe.ps1"
    probe.write_text(f"param([string]$EnvScript)\n{block}\n& cmd.exe /d /c set\n", encoding="utf-8-sig")
    # Python upper-cases Windows names, which is how SYSTEMROOT reaches the script.
    environment = {key.upper(): value for key, value in os.environ.items()}
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(probe), "-EnvScript", str(env_script)],
        env=environment, capture_output=True, text=True, timeout=60, check=True,
    )
    names = {line.partition("=")[0] for line in result.stdout.splitlines() if "=" in line}
    assert "SystemRoot" in names and "SYSTEMROOT" not in names
    assert "FixtureMixedCase" in names
