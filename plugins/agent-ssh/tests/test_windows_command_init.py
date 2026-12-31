from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock

import pytest
from agent_procutil import no_window_kwargs
from test_gateway_native import Provider
from test_gateway_native import key as native_key
from test_gateway_sshd import config as ingress_config

from agent_ssh import gateway_authorization as authorization
from agent_ssh import gateway_native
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
    r"C:\bang!dir\cmd.exe",
    "/bin/sh",
])
def test_validate_shell_rejects_non_cmd_or_unsafe_paths(bad_shell: str) -> None:
    with pytest.raises(ValueError):
        command_init.validate_shell(bad_shell)


@pytest.mark.parametrize("bad_sftp", [
    "",
    "sftp-server.exe",
    r"C:\Program Files\OpenSSH\sshd.exe",
    r"C:\Program Files\%TEMP%\sftp-server.exe",
    r"C:\Program Files\bang!\sftp-server.exe",
])
def test_validate_sftp_server_rejects_invalid_paths(bad_sftp: str) -> None:
    with pytest.raises(ValueError):
        command_init.validate_sftp_server(bad_sftp)


@pytest.mark.skipif(os.name != "nt", reason="Uses native Windows drive-letter tmp_path")
def test_force_command_prefers_console_python_over_pythonw_and_quotes_for_cmd(
    tmp_path: Path,
) -> None:
    console_python = tmp_path / "tools&cache" / "python.exe"
    gui_python = tmp_path / "tools&cache" / "pythonw.exe"
    helper = tmp_path / "tools&cache" / "windows_command_init.py"
    sftp_server = tmp_path / "tools&cache" / "sftp-server.exe"
    console_python.parent.mkdir()
    console_python.write_bytes(b"")
    gui_python.write_bytes(b"")
    helper.write_text("# shim\n", encoding="ascii")
    sftp_server.write_bytes(b"")

    rendered = command_init.force_command(
        r"C:\Windows\System32\cmd.exe",
        executable=gui_python,
        helper=helper,
        sftp_server=sftp_server,
        outer_shell=r"C:\Windows\System32\cmd.exe",
    )
    assert rendered == (
        f'"{console_python}" -I "{helper.absolute()}" '
        r'--shell "C:\Windows\System32\cmd.exe" '
        f'--sftp-server "{sftp_server}"'
    )


@pytest.mark.skipif(os.name != "nt", reason="Uses native Windows drive-letter tmp_path")
def test_force_command_fails_closed_when_runtime_files_missing(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        command_init.force_command(
            r"C:\Windows\System32\cmd.exe",
            executable=tmp_path / "missing-python.exe",
            helper=tmp_path / "missing-helper.py",
        )


def test_force_command_renders_for_cmd_powershell_and_rejects_unsupported_outer_shell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_gui = Path(r"C:\tools&cache\pythonw.exe")
    fake_console = Path(r"C:\tools&cache\python.exe")
    fake_helper = Path(r"C:\tools&cache\windows_command_init.py")
    fake_sftp = Path(r"C:\Program Files\OpenSSH\sftp-server.exe")
    monkeypatch.setattr(Path, "is_file", lambda _self: True)
    monkeypatch.setattr(Path, "absolute", lambda self: self)

    cmd_rendered = command_init.force_command(
        r"C:\Windows\System32\cmd.exe",
        executable=fake_gui,
        helper=fake_helper,
        sftp_server=fake_sftp,
        outer_shell=r"C:\Windows\System32\cmd.exe",
    )
    assert cmd_rendered == (
        f'"{fake_console}" -I "{fake_helper}" '
        r'--shell "C:\Windows\System32\cmd.exe" '
        f'--sftp-server "{fake_sftp}"'
    )

    ps_rendered = command_init.force_command(
        r"C:\Windows\System32\cmd.exe",
        executable=fake_gui,
        helper=fake_helper,
        sftp_server=fake_sftp,
        outer_shell=r"C:\Program Files\PowerShell\7\pwsh.exe",
    )
    assert ps_rendered == (
        f"& '{fake_console}' -I '{fake_helper}' "
        r"--shell 'C:\Windows\System32\cmd.exe' "
        f"--sftp-server '{fake_sftp}'; exit $LASTEXITCODE"
    )

    with pytest.raises(ValueError, match="Unsupported OpenSSH DefaultShell"):
        command_init.force_command(
            r"C:\Windows\System32\cmd.exe",
            executable=fake_gui,
            helper=fake_helper,
            outer_shell=r"C:\Program Files\Git\bin\bash.exe",
        )

    monkeypatch.setattr(Path, "is_file", lambda _self: False)
    with pytest.raises(OSError):
        command_init.force_command(
            r"C:\Windows\System32\cmd.exe",
            executable=fake_console,
            helper=fake_helper,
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


def test_gateway_sshd_start_passes_force_command_and_sibling_sftp_when_opted_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "sshd_config"
    target.write_text("# cfg\n", encoding="ascii")
    fake_cmd = tmp_path / "cmd.exe"
    fake_cmd.write_bytes(b"")
    fake_sftp = tmp_path / "sftp-server.exe"
    fake_sftp.write_bytes(b"")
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
    monkeypatch.setattr(command_init, "validate_sftp_server", lambda s: str(s))
    monkeypatch.setattr(
        command_init, "force_command",
        lambda s, *, sftp_server=None: f"init --shell {s} --sftp {sftp_server}",
    )
    spawn = Mock(return_value=(Mock(), Mock()))
    monkeypatch.setattr(ingress, "spawn_sync_in_kill_on_close_job", spawn)

    ingress.start(selected, command_shell=fake_cmd)

    argv = spawn.call_args.args[0]
    assert argv == [
        str(selected["sshd"]), "-D", "-e", "-f", str(target),
        "-o", f"ForceCommand=init --shell {fake_cmd} --sftp {fake_sftp}",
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


@pytest.mark.skipif(os.name != "nt", reason="Native Windows cmd.exe ForceCommand boundary")
def test_native_force_command_survives_cmd_metacharacter_runtime_path(tmp_path: Path) -> None:
    helper_dir = tmp_path / "tools&cache"
    helper_dir.mkdir()
    helper_copy = helper_dir / "windows_command_init.py"
    helper_copy.write_bytes(Path(command_init.__file__).read_bytes())
    rendered = command_init.force_command(
        os.environ["COMSPEC"],
        helper=helper_copy,
        outer_shell=os.environ["COMSPEC"],
    )
    child_script = "print('metachar-path-ok')"
    original = subprocess.list2cmdline([sys.executable, "-c", child_script])
    result = subprocess.run(  # noqa: S603
        f'"{os.environ["COMSPEC"]}" /c "{rendered}"',
        env={**os.environ, "SSH_ORIGINAL_COMMAND": original},
        input=b"", capture_output=True, timeout=15, check=False,
        **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == b"metachar-path-ok"


@pytest.mark.skipif(os.name != "nt", reason="Native Windows PowerShell DefaultShell boundary")
def test_native_force_command_survives_powershell_default_shell_with_metachar_path(
    tmp_path: Path,
) -> None:
    shell_exe = shutil.which("pwsh") or shutil.which("powershell")
    if shell_exe is None:
        pytest.skip("PowerShell executable is required")
    helper_dir = tmp_path / "tools&cache"
    helper_dir.mkdir()
    helper_copy = helper_dir / "windows_command_init.py"
    helper_copy.write_bytes(Path(command_init.__file__).read_bytes())
    rendered = command_init.force_command(
        os.environ["COMSPEC"],
        helper=helper_copy,
        outer_shell=shell_exe,
    )
    child_script = "import sys; print('ps-outer-shell-ok'); sys.exit(17)"
    original = subprocess.list2cmdline([sys.executable, "-c", child_script])
    result = subprocess.run(  # noqa: S603
        [shell_exe, "-NoProfile", "-Command", rendered],
        env={**os.environ, "SSH_ORIGINAL_COMMAND": original},
        input=b"", capture_output=True, timeout=20, check=False,
        **no_window_kwargs(),
    )
    assert result.returncode == 17, result.stderr
    assert result.stdout.strip() == b"ps-outer-shell-ok"


@pytest.mark.skipif(os.name != "nt", reason="Native Windows SFTP fail-closed check")
def test_native_internal_sftp_without_sftp_server_fails_closed() -> None:
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-I", str(Path(command_init.__file__)), "--shell", os.environ["COMSPEC"]],
        env={**os.environ, "SSH_ORIGINAL_COMMAND": "internal-sftp"},
        input=b"", capture_output=True, timeout=15, check=False,
        **no_window_kwargs(),
    )
    assert result.returncode == 126
    assert b"windows-command-init" in result.stderr


@pytest.mark.skipif(os.name != "nt", reason="Native Windows sshd ForceCommand SFTP round-trip")
@pytest.mark.timeout(90)
def test_native_opted_in_sshd_preserves_sftp_round_trip_and_cleans_env(
    native_target_root: Path,
) -> None:
    sshd, keygen, ssh, sftp = (
        shutil.which(name) for name in ("sshd", "ssh-keygen", "ssh", "sftp")
    )
    if sshd is None or keygen is None or ssh is None or sftp is None:
        pytest.skip("Native OpenSSH sshd, ssh-keygen, ssh, and sftp are required")
    sftp_server = Path(sshd).with_name("sftp-server.exe")
    if not sftp_server.is_file():
        pytest.skip("Sibling sftp-server.exe is required")

    root = native_target_root / "force-command-sftp"
    authorization._windows_create_directory(root)
    for name in ("host", "local", "peer"):
        subprocess.run(  # noqa: S603
            [keygen, "-q", "-t", "ed25519", "-N", "", "-f", str(root / name)],
            check=True, capture_output=True, timeout=10, **no_window_kwargs(),
        )
    data = (root / "host").read_bytes()
    (root / "host").unlink()
    (root / "host").write_bytes(data)

    def public(name: str) -> str:
        return " ".join((root / (name + ".pub")).read_text(encoding="ascii").split()[:2])

    (root / "identity.pub").write_text(public("local"), encoding="ascii")
    provider = Provider()
    provider.peers = [
        {
            "machine": "receiver", "user": ingress._account(),
            "public_key": public("local"), "host_key": public("host"),
        },
        {
            "machine": "controller", "user": "owner",
            "public_key": public("peer"), "host_key": native_key(12),
        },
    ]
    gateway = gateway_native.NativeGateway(provider, provider.descriptor)
    initial = gateway.inspect()
    selected = ingress_config(root)
    selected.pop("policy")
    selected.pop("directory")
    with socket.socket() as choice:
        choice.bind(("127.0.0.1", 0))
        port = choice.getsockname()[1]
    selected.update(
        version=2, machine="receiver", native_gateway=provider.descriptor,
        environment="windows", sshd=Path(sshd), ssh_keygen=Path(keygen), port=port,
    )
    client_config, known_hosts = root / "client_config", root / "known_hosts"
    client_config.write_text("", encoding="ascii")
    known_hosts.write_text("fc-sftp " + public("host") + "\n", encoding="ascii")
    payload_src = root / "sample.bin"
    payload_dst = root / "downloaded.bin"
    payload_src.write_bytes(b"sftp-roundtrip-payload\n")

    owner = ingress.start(selected, update=initial, command_shell=os.environ["COMSPEC"])
    try:
        deadline = time.monotonic() + 10
        while not owner.ready():
            assert owner.process.poll() is None, "sshd exited during startup"
            assert time.monotonic() < deadline, "sshd did not become ready"
            time.sleep(0.05)

        common_opts = [
            "-F", str(client_config),
            "-i", str(root / "peer"),
            "-o", "HostKeyAlias=fc-sftp",
            "-o", "StrictHostKeyChecking=yes",
            "-o", 'UserKnownHostsFile="' + str(known_hosts) + '"',
            "-o", "GlobalKnownHostsFile=none",
            "-o", "IdentitiesOnly=yes",
            "-o", "IdentityAgent=none",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=5",
        ]
        # 1. Ordinary remote command succeeds through ForceCommand.
        clean_env = ingress._process_environment()
        cmd_res = subprocess.run(  # noqa: S603
            [ssh, *common_opts, "-p", str(port), f"{ingress._account()}@127.0.0.1", "echo fc-ok"],
            stdin=subprocess.DEVNULL, env=clean_env,
            capture_output=True, timeout=30, check=False, **no_window_kwargs(),
        )
        assert cmd_res.returncode == 0, cmd_res.stderr
        assert b"fc-ok" in cmd_res.stdout

        # 2. Opted-in SFTP round-trip succeeds via sibling sftp-server.exe.
        src_posix = "/" + payload_src.as_posix()
        sftp_res = subprocess.run(  # noqa: S603
            [
                sftp, *common_opts, "-P", str(port), "-b", "-",
                f"{ingress._account()}@127.0.0.1",
            ],
            input=f'get "{src_posix}" "{payload_dst}"\n'.encode(),
            env=clean_env, capture_output=True, timeout=30, check=False, **no_window_kwargs(),
        )
        assert sftp_res.returncode == 0, sftp_res.stderr
        assert payload_dst.read_bytes() == b"sftp-roundtrip-payload\n"
    finally:
        owner.close()
