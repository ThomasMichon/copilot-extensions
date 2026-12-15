from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from agent_procutil import no_window_kwargs

from agent_ssh import gateway_authorization as authorization
from agent_ssh import gateway_sshd as ingress
from agent_ssh import windows_command_init as command_init


def test_repairs_missing_user_entries_without_reordering_login_path() -> None:
    parent = {
        "Path": r"C:\Windows;C:\Program Files\OpenSSH",
        "C28FC6F98A2C44ABBBD89D6A3037D0D9_POSIX_FD_STATE": "ancestor-handles",
        "OTHER_POSIX_FD_STATE": "keep",
        "SSH_CONNECTION": "keep",
    }
    result = command_init.command_environment(
        parent, r"c:\windows\;C:\Users\person\.local\bin;;C:\Users\person\.LOCAL\bin",
    )
    assert result == {
        "Path": parent["Path"] + r";C:\Users\person\.local\bin",
        "OTHER_POSIX_FD_STATE": "keep",
        "SSH_CONNECTION": "keep",
    }
    assert "C28FC6F98A2C44ABBBD89D6A3037D0D9_POSIX_FD_STATE" in parent
    assert command_init.command_environment(result, r"C:\Users\person\.local\bin") == result


def test_absent_user_path_preserves_existing_path_and_unrelated_environment() -> None:
    parent = {"PATH": r"C:\Windows;", "NAME": "value"}
    assert command_init.command_environment(parent, "") == parent
    assert command_init.command_environment({}, ";;") == {}


@pytest.mark.parametrize("original", [
    r'echo "a & b" & exit /b 17',
    r'"C:\Program Files\Example\tool.exe" "quoted argument"',
    r'echo %USERPROFILE% | findstr /c:"Users"',
])
def test_command_is_a_raw_cmd_string_not_list2cmdline_escaped(original: str) -> None:
    assert command_init.command_line(r"C:\Windows\System32\cmd.exe", original) == (
        r'"C:\Windows\System32\cmd.exe" /d /s /c "' + original + '"'
    )


def test_command_line_without_original_command_starts_shell() -> None:
    assert command_init.command_line(r"C:\Windows\System32\cmd.exe", None) == (
        r'"C:\Windows\System32\cmd.exe" /d'
    )


@pytest.mark.parametrize("bad_shell", [
    "",
    "cmd.exe",
    r"relative\cmd.exe",
    r"C:\Windows\System32\powershell.exe",
    r'C:\Windows\"quoted"\cmd.exe',
    "C:\\Windows\\System32\\cmd.exe\x00",
    "%COMSPEC%",
    "/bin/sh",
])
def test_validate_shell_rejects_non_cmd_or_unsafe_paths(bad_shell: str) -> None:
    with pytest.raises(ValueError):
        command_init.validate_shell(bad_shell)


def test_force_command_prefers_console_python_over_pythonw(tmp_path: Path) -> None:
    console_python = tmp_path / "python.exe"
    gui_python = tmp_path / "pythonw.exe"
    helper = tmp_path / "windows_command_init.py"
    console_python.write_bytes(b"")
    gui_python.write_bytes(b"")
    helper.write_text("# shim\n", encoding="ascii")

    rendered = command_init.force_command(
        r"C:\Windows\System32\cmd.exe", executable=gui_python, helper=helper,
    )
    assert rendered == subprocess.list2cmdline([
        str(console_python), "-I", str(helper.absolute()),
        "--shell", r"C:\Windows\System32\cmd.exe",
    ])


def test_force_command_fails_closed_when_runtime_files_missing(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        command_init.force_command(
            r"C:\Windows\System32\cmd.exe",
            executable=tmp_path / "missing-python.exe",
            helper=tmp_path / "missing-helper.py",
        )


def test_gateway_sshd_start_omits_force_command_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "sshd_config"
    target.write_text("# cfg\n", encoding="ascii")
    selected = {
        "sshd": tmp_path / "sshd.exe",
        "state_dir": tmp_path,
        "port": 24107,
    }
    monkeypatch.setattr(ingress, "require_foreground_support", lambda: None)
    monkeypatch.setattr(ingress, "_check_endpoint", lambda _cfg: None)
    monkeypatch.setattr(ingress, "prepare", lambda _cfg: target)
    spawn = Mock(return_value=(Mock(), Mock()))
    monkeypatch.setattr(ingress, "spawn_sync_in_kill_on_close_job", spawn)

    ingress.start(selected)

    argv = spawn.call_args.args[0]
    assert argv == [str(selected["sshd"]), "-D", "-e", "-f", str(target)]


def test_gateway_sshd_start_passes_force_command_when_opted_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "sshd_config"
    target.write_text("# cfg\n", encoding="ascii")
    fake_cmd = tmp_path / "cmd.exe"
    fake_cmd.write_bytes(b"")
    selected = {
        "sshd": tmp_path / "sshd.exe",
        "state_dir": tmp_path,
        "port": 24107,
    }
    monkeypatch.setattr(ingress, "require_foreground_support", lambda: None)
    monkeypatch.setattr(ingress, "_check_endpoint", lambda _cfg: None)
    monkeypatch.setattr(ingress, "prepare", lambda _cfg: target)
    monkeypatch.setattr(ingress, "_executable", lambda _path: None)
    monkeypatch.setattr(command_init, "validate_shell", lambda s: str(s))
    monkeypatch.setattr(command_init, "force_command", lambda s: f"init --shell {s}")
    spawn = Mock(return_value=(Mock(), Mock()))
    monkeypatch.setattr(ingress, "spawn_sync_in_kill_on_close_job", spawn)

    ingress.start(selected, command_shell=fake_cmd)

    argv = spawn.call_args.args[0]
    assert argv == [
        str(selected["sshd"]), "-D", "-e", "-f", str(target),
        "-o", f"ForceCommand=init --shell {fake_cmd}",
    ]


def test_gateway_sshd_load_rejects_command_shell_on_non_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_path = tmp_path / "ingress.json"
    doc = {
        "schema": "agent-ssh.gateway-native-ingress",
        "version": 1,
        "policy": str(tmp_path / "policy.json"),
        "directory": str(tmp_path / "directory.json"),
        "machine": "worker-a",
        "environment": "linux",
        "public_key_file": str(tmp_path / "identity.pub"),
        "host_key_file": str(tmp_path / "host"),
        "state_dir": str(tmp_path / "state"),
        "sshd": str(tmp_path / "sshd"),
        "ssh_keygen": str(tmp_path / "ssh-keygen"),
        "port": 24107,
        "command_shell": r"C:\Windows\System32\cmd.exe",
    }
    cfg_path.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr(authorization, "_private", lambda *_a, **_kw: None)
    monkeypatch.setattr(ingress, "_environment", lambda: "linux")

    with pytest.raises(ValueError, match="Windows"):
        ingress.load(cfg_path)


@pytest.mark.skipif(os.name != "nt", reason="Native Windows config load check")
def test_gateway_sshd_load_accepts_optional_command_shell_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_path = tmp_path / "ingress.json"
    comspec = os.environ["COMSPEC"]
    doc = {
        "schema": "agent-ssh.gateway-native-ingress",
        "version": 1,
        "policy": str(tmp_path / "policy.json"),
        "directory": str(tmp_path / "directory.json"),
        "machine": "worker-a",
        "environment": "windows",
        "public_key_file": str(tmp_path / "identity.pub"),
        "host_key_file": str(tmp_path / "host"),
        "state_dir": str(tmp_path / "state"),
        "sshd": str(tmp_path / "sshd.exe"),
        "ssh_keygen": str(tmp_path / "ssh-keygen.exe"),
        "port": 24107,
        "command_shell": comspec,
    }
    cfg_path.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr(authorization, "_private", lambda *_a, **_kw: None)

    loaded = ingress.load(cfg_path)
    assert loaded["command_shell"] == Path(comspec)


@pytest.mark.skipif(os.name != "nt", reason="Native inherited Windows handle contract")
@pytest.mark.parametrize("payload", [b"\x00\xff\n\r\"<&|", b"x" * 131073], ids=["binary", "large"])
def test_native_command_preserves_binary_stdin_stdout_and_exit_code(payload: bytes) -> None:
    descriptor = "c28fc6f98a2c44abbbd89d6a3037d0d9_posix_fd_state"
    child_script = (
        "import os,sys; "
        f"assert not any(k.lower() == '{descriptor}' for k in os.environ); "
        "assert os.environ['WINDOWS_COMMAND_INIT_SENTINEL'] == 'keep'; "
        "data=sys.stdin.buffer.read(); "
        "sys.stdout.buffer.write(data); "
        "sys.stderr.buffer.write(b'child-stderr'); "
        "sys.exit(17)"
    )
    command = subprocess.list2cmdline([sys.executable, "-c", child_script])
    environment = {
        **os.environ,
        "SSH_ORIGINAL_COMMAND": command,
        "C28FC6F98A2C44ABBBD89D6A3037D0D9_POSIX_FD_STATE": "synthetic-ancestor-state",
        "WINDOWS_COMMAND_INIT_SENTINEL": "keep",
    }
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-I", str(Path(command_init.__file__)), "--shell", os.environ["COMSPEC"]],
        input=payload, capture_output=True, env=environment, timeout=15, check=False,
        **no_window_kwargs(),
    )
    assert result.returncode == 17, result.stderr
    assert result.stdout == payload
    assert result.stderr == b"child-stderr"


@pytest.mark.skipif(os.name != "nt", reason="Native cmd quoting contract")
def test_native_command_retains_quoted_metacharacters_and_empty_arguments() -> None:
    child_script = (
        "import sys; assert sys.argv[1:] == ['a&b', 'two words', '']; print('arguments-ok')"
    )
    quoted_args = ' "a&b" "two words" ""'
    command = subprocess.list2cmdline([sys.executable, "-c", child_script]) + quoted_args
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-I", str(Path(command_init.__file__)), "--shell", os.environ["COMSPEC"]],
        env={**os.environ, "SSH_ORIGINAL_COMMAND": command},
        input=b"", capture_output=True, timeout=15, check=False,
        **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == b"arguments-ok"
    assert result.stderr == b""


@pytest.mark.skipif(os.name != "nt", reason="Native non-PTY shell request")
def test_native_shell_request_accepts_stdin_and_returns_shell_exit_code() -> None:
    environment = {
        key: value for key, value in os.environ.items() if key != "SSH_ORIGINAL_COMMAND"
    }
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-I", str(Path(command_init.__file__)), "--shell", os.environ["COMSPEC"]],
        env=environment, input=b"@echo shell-request-ok\r\n@exit /b 19\r\n",
        capture_output=True, timeout=15, check=False,
        **no_window_kwargs(),
    )
    assert result.returncode == 19, result.stderr
    assert b"shell-request-ok" in result.stdout
    assert result.stderr == b""
