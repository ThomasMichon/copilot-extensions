"""Verify private Vault directories using the Unix installer's real stamp path."""
from __future__ import annotations

import hashlib
import json
import os
import runpy
import shlex
import shutil
import signal
import stat
import struct
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import psutil  # type: ignore[import-untyped]
import pytest

INSTALLER = Path(__file__).resolve().parents[1] / "scripts" / "install.sh"
ENGINE = INSTALLER.parents[3] / "libs" / "installer-engine" / "installer-engine.sh"
pytestmark = pytest.mark.skipif(os.name == "nt", reason="native POSIX installer")


@pytest.fixture
def stamp_home(tmp_path: Path) -> Path:
    home = tmp_path.resolve() / "home"
    home.mkdir(mode=0o700)
    (home / "activation.json").write_text('{"enabled":true}', encoding="utf-8")
    return home


@pytest.fixture
def packaged_installer(stamp_home: Path) -> Path:
    payload = stamp_home / ".copilot" / "installed-plugins" / "test" / "agent-vault"
    scripts = payload / "scripts"
    scripts.mkdir(parents=True)
    shutil.copyfile(INSTALLER.parent.parent / "plugin.json", payload / "plugin.json")
    shutil.copyfile(INSTALLER.parent.parent / "pyproject.toml", payload / "pyproject.toml")
    for name in ("runtime-activation.sh", "source-runtime.sh", "uninstall-runtime.sh", "vault_linux_install_path.py"):
        shutil.copyfile(INSTALLER.with_name(name), scripts / name)
    for name in (ENGINE.name, "bootstrap-uv.sh", "installer-instance-python-version.txt", "installer_engine_stop.py"):
        shutil.copyfile(ENGINE.with_name(name), scripts / name)
    original = INSTALLER.read_text(encoding="utf-8")
    source = '. "$SCRIPT_DIR/../../../libs/installer-engine/installer-engine.sh"'
    assert source in original
    entry = scripts / "install.sh"
    entry.write_text(original.replace(source, '. "$SCRIPT_DIR/installer-engine.sh"'), encoding="utf-8")
    return entry


def _invoke(
    home: Path, *args: str, packaged: Path | None = None, action: str | None = None,
    colliding_stage: bool = False, deadline_variable: str | None = None, tmpdir: Path | None = None,
    home_value: str | None = None, deadline_seconds: int = 1,
) -> subprocess.CompletedProcess[str]:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("POSIX Bash unavailable")
    env = {
        "PATH": os.pathsep.join((str(home / "test-bin"), os.environ.get("PATH", os.defpath))),
        "HOME": str(home) if home_value is None else home_value,
        "XDG_CONFIG_HOME": str(home / ".config"),
        "AGENT_VAULT_CONFIG": str(home / "activation.json"),
        "COPILOT_PLUGIN_INSTALL_LOCK_TIMEOUT_SEC": "1",
        "UV_OFFLINE": "1",
    }
    if "UV_PYTHON_INSTALL_DIR" in os.environ:
        env["UV_PYTHON_INSTALL_DIR"] = os.environ["UV_PYTHON_INSTALL_DIR"]
    if deadline_variable is not None:
        env[deadline_variable] = str(deadline_seconds)
    if tmpdir is not None:
        env["TMPDIR"] = str(tmpdir)
    if packaged is not None and action is None:
        env["COPILOT_PLUGIN_INSTALL_SMOKE"] = "1"
        env["COPILOT_PLUGIN_INSTALL_SMOKE_SLEEP"] = "0"
    command = [str(packaged or INSTALLER), action or ("status" if packaged else "stamp"), *args]
    launch = "umask 002; exec \"$@\""
    if colliding_stage:
        launch = (
            'set -e; umask 002; stage="$HOME/.agent-vault/.install-stage/$(date -u +%Y%m%dT%H%M%S)-$$"; '
            'mkdir -p -m 755 "$stage"; printf "retained" > "$stage/previous"; exec "$@"'
        )
    return subprocess.run(
        [bash, "-c", launch, "_", bash, *command],
        capture_output=True, text=True, timeout=12 if deadline_variable else 120, env=env, cwd=home.parent,
    )


@pytest.mark.parametrize("custom", [False, True])
def test_stamp_creates_private_root_under_group_umask(stamp_home: Path, custom: bool) -> None:
    root = stamp_home.parent / "nested" / "vault" if custom else stamp_home / ".agent-vault"
    args = ("--install-dir", "nested/vault") if custom else ()
    result = _invoke(stamp_home, *args)
    assert result.returncode == 0, result.stdout + result.stderr
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    if custom:
        assert stat.S_IMODE(root.parent.stat().st_mode) == 0o700
    assert (root / "payload-dir").is_file()
    assert stat.S_IMODE((stamp_home / ".local" / "bin").stat().st_mode) == 0o775


@pytest.mark.parametrize("existing_mode", [0o755, 0o775])
def test_stamp_preserves_owned_state(stamp_home: Path, existing_mode: int) -> None:
    root = stamp_home / ".agent-vault"
    root.mkdir()
    root.chmod(existing_mode)
    state = root / "state"
    state.write_text("keep", encoding="utf-8")
    mode = stat.S_IMODE(state.stat().st_mode)

    result = _invoke(stamp_home)
    refused = existing_mode == 0o775
    assert (result.returncode != 0) is refused, result.stdout + result.stderr
    assert ("inspect and recover it explicitly" in result.stderr) is refused
    assert stat.S_IMODE(root.stat().st_mode) == existing_mode
    assert stat.S_IMODE(state.stat().st_mode) == mode
    assert state.read_text(encoding="utf-8") == "keep"
    if refused:
        assert list(root.iterdir()) == [state]


@pytest.mark.parametrize("packaged", [False, True])
def test_refuses_redirected_root_before_writing(
    stamp_home: Path, packaged_installer: Path, packaged: bool,
) -> None:
    outside = stamp_home.parent / "outside"
    outside.mkdir()
    outside.chmod(0o775)
    (stamp_home / ".agent-vault").symlink_to(outside, target_is_directory=True)

    result = _invoke(stamp_home, packaged=packaged_installer if packaged else None)
    assert result.returncode != 0
    assert "unredirected" in result.stdout + result.stderr
    assert stat.S_IMODE(outside.stat().st_mode) == 0o775
    assert not list(outside.iterdir())
    assert not (stamp_home / ".local").exists()


@pytest.mark.parametrize("packaged", [False, True])
def test_refuses_double_slash_install_dir_before_writing(
    stamp_home: Path, packaged_installer: Path, packaged: bool,
) -> None:
    if packaged:
        packaged_installer.with_name("runtime-activation.sh").write_text(
            "vault_runtime_activation() { :; }\n"
            f"vault_bootstrap_python() {{ printf '%s\\n' {shlex.quote(sys.executable)}; }}\n",
            encoding="utf-8",
        )
    root = stamp_home / "custom"
    result = _invoke(
        stamp_home, "--install-dir", f"/{root}",
        packaged=packaged_installer if packaged else None, action="stamp",
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "unredirected" in result.stderr and f"/{root}" in result.stderr
    assert not root.exists()
    assert not (stamp_home / ".agent-vault").exists()


def test_stamp_refuses_writable_custom_parent(stamp_home: Path) -> None:
    parent = stamp_home.parent / "nested"
    parent.mkdir()
    parent.chmod(0o775)
    result = _invoke(stamp_home, "--install-dir", "nested/vault")
    assert result.returncode != 0
    assert "inspect and recover it explicitly" in result.stderr
    assert stat.S_IMODE(parent.stat().st_mode) == 0o775
    assert not list(parent.iterdir())
    assert not (stamp_home / ".local").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux directory admission")
@pytest.mark.parametrize(("uid", "mode", "message"), [
    (-1, 0o755, "untrusted owner: /$"),
    (0, 0o777, "group- or world-writable; inspect and recover it explicitly: /$"),
])
def test_linux_filesystem_root_must_be_admissible(
    stamp_home: Path, monkeypatch: pytest.MonkeyPatch, uid: int, mode: int, message: str,
) -> None:
    prepare = runpy.run_path(str(INSTALLER.with_name("vault_linux_install_path.py")))["_prepare"]
    monkeypatch.chdir(stamp_home)
    root_os = SimpleNamespace(
        geteuid=lambda: 1001, getuid=lambda: 1001, chdir=os.chdir,
        stat=lambda _path: SimpleNamespace(st_uid=uid, st_mode=stat.S_IFDIR | mode),
    )
    monkeypatch.setitem(prepare.__globals__, "os", root_os)
    with pytest.raises(ValueError, match=message):
        prepare(str(stamp_home / ".agent-vault"))
    assert not (stamp_home / ".agent-vault").exists()


def test_service_provision_refusal_preserves_selected_profile_and_unit(stamp_home: Path) -> None:
    root = stamp_home / ".agent-vault"
    root.mkdir(mode=0o700)
    run = root / "run"
    run.mkdir(mode=0o500)
    unit = stamp_home / ".config/systemd/user/agent-vault.service"
    unit.parent.mkdir(parents=True)
    incumbent = {
        root / "runtime-profile.json": '{"schema":"agent-vault.runtime-profile","version":1,"profile":"base"}\n',
        root / "current-version": "incumbent\n",
        unit: "[Service]\nExecStart=/fixture/incumbent\n",
    }
    for path, data in incumbent.items():
        path.write_text(data, encoding="utf-8")
    systemctl = stamp_home / "test-bin/systemctl"
    systemctl.parent.mkdir()
    systemctl.write_text('#!/bin/sh\nprintf "%s\\n" "$@" >> "$HOME/systemctl.calls"\nexit 1\n', encoding="utf-8")
    systemctl.chmod(0o700)

    result = _invoke(stamp_home, "--profile", "ssh", action="provision")
    assert result.returncode != 0
    assert "inspect and recover it explicitly" in result.stderr and str(run) in result.stderr
    assert not (stamp_home / "systemctl.calls").exists()
    assert stat.S_IMODE(run.stat().st_mode) == 0o500
    assert {path: path.read_text(encoding="utf-8") for path in incumbent} == incumbent


@pytest.mark.parametrize("action", ["status", "stop"])
def test_shell_only_marketplace_commands_do_not_need_a_stage_or_bootstrap(
    stamp_home: Path, packaged_installer: Path, action: str,
) -> None:
    root = stamp_home / ".agent-vault"
    root.mkdir()
    root.chmod(0o775)
    tools = stamp_home / "test-bin"
    tools.mkdir()
    for name, body in (("uv", "touch \"$HOME/uv-called\"; exit 92"), ("systemctl", "exit 1")):
        tool = tools / name
        tool.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        tool.chmod(0o700)

    result = _invoke(stamp_home, packaged=packaged_installer, action=action)
    assert result.returncode == 0, result.stdout + result.stderr
    assert ("No deploy manifest" if action == "status" else "service not running") in result.stdout
    assert not list(root.iterdir())
    assert not (stamp_home / "uv-called").exists()


def test_stage_free_marketplace_command_preserves_relative_service_identity(
    stamp_home: Path, packaged_installer: Path,
) -> None:
    tools = stamp_home / "test-bin"
    tools.mkdir(mode=0o700)
    systemctl = tools / "systemctl"
    systemctl.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$HOME/systemctl.calls"\n', encoding="utf-8")
    systemctl.chmod(0o700)

    for home in (str(stamp_home), f"{stamp_home.parent}//{stamp_home.name}"):
        result = _invoke(stamp_home, "--install-dir", "custom/vault",
                         packaged=packaged_installer, action="stop", home_value=home)
        assert result.returncode == 0, result.stdout + result.stderr

    active, stop, alias_active, alias_stop = (stamp_home / "systemctl.calls").read_text(
        encoding="utf-8",
    ).splitlines()
    assert active.startswith("--user is-active agent-vault-")
    assert stop == active.replace("is-active", "stop")
    assert (alias_active, alias_stop) == (active, stop)
    assert not (stamp_home / ".agent-vault").exists()


def test_stage_free_marketplace_command_targets_legacy_unit(
    stamp_home: Path, packaged_installer: Path,
) -> None:
    root = stamp_home / "legacy-vault"
    root.mkdir()
    legacy_path = f"/{root}"
    suffix = hashlib.sha256(legacy_path.lower().encode()).hexdigest()[:12]
    unit_name = f"agent-vault-{suffix}.service"
    unit = stamp_home / ".config/systemd/user" / unit_name
    unit.parent.mkdir(parents=True)
    unit.touch()
    tools = stamp_home / "test-bin"
    tools.mkdir(mode=0o700)
    systemctl = tools / "systemctl"
    systemctl.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$HOME/systemctl.calls"\n', encoding="utf-8")
    systemctl.chmod(0o700)

    for action in ("status", "stop"):
        result = _invoke(stamp_home, "--install-dir", legacy_path, packaged=packaged_installer, action=action)
        assert result.returncode == 0, result.stdout + result.stderr

    assert (stamp_home / "systemctl.calls").read_text(encoding="utf-8").splitlines() == [
        f"--user {verb} {unit_name}" for verb in ("is-active", "is-enabled", "is-active", "stop")
    ]
    assert unit.is_file()
    assert not (stamp_home / ".agent-vault").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux ACL preflight and native removal")
@pytest.mark.parametrize("custom", [False, True])
def test_marketplace_uninstall_dispatches_removal_without_managed_bootstrap(
    stamp_home: Path, packaged_installer: Path, custom: bool,
) -> None:
    args: tuple[str, ...]
    if custom:
        parent = stamp_home / "custom"
        parent.mkdir(mode=0o700)
        root = parent / "vault"
        args = ("--install-dir", "custom/vault")
    else:
        root = stamp_home / ".agent-vault"
        args = ()
    root.mkdir(mode=0o700)
    tools = stamp_home / "test-bin"
    tools.mkdir()
    (tools / "python3").symlink_to(sys.executable)
    for name, body in (("uv", "touch \"$HOME/uv-called\"; exit 92"), ("systemctl", 'test "$2" = daemon-reload')):
        tool = tools / name
        tool.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        tool.chmod(0o700)
    # Keep the real selection, staging, and lock, but do not census host processes to test dispatch.
    packaged_installer.with_name("installer_engine_uninstall.py").write_text(
        "import os, pathlib, sys\n"
        "assert pathlib.Path.cwd() == pathlib.Path(os.environ['HOME']).resolve()\n"
        "root = pathlib.Path(sys.argv[sys.argv.index('--root') + 1])\n"
        "with (root / 'removal.calls').open('a') as log:\n"
        "    log.write(sys.argv[-1] + '\\n')\n",
        encoding="utf-8",
    )
    state = root / "state"
    state.write_text("retained", encoding="utf-8")

    result = _invoke(stamp_home, *args, packaged=packaged_installer, action="uninstall")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (stamp_home / ".agent-vault" / ".install-stage").is_dir()
    assert not (stamp_home.parent / "custom").exists()
    assert (root / "removal.calls").read_text(encoding="utf-8").splitlines() == ["--check", "--remove-runtime"]
    assert state.read_text(encoding="utf-8") == "retained"
    assert not (stamp_home / "uv-called").exists()


@pytest.mark.parametrize("layout", ["default", "relative", "legacy-double-slash"])
def test_marketplace_uninstall_preview_does_not_stage_or_change_legacy_home(
    stamp_home: Path, packaged_installer: Path, layout: str,
) -> None:
    root = stamp_home / (".agent-vault" if layout == "default" else "custom/vault")
    root.mkdir(parents=True)
    root_arg = f"/{root}" if layout == "legacy-double-slash" else "custom/vault"
    args = () if layout == "default" else ("--install-dir", root_arg)
    root.chmod(0o775)
    state = root / "state"
    state.write_text("retained", encoding="utf-8")
    tools = stamp_home / "test-bin"
    tools.mkdir(mode=0o700)
    (tools / "python3").symlink_to(sys.executable)
    packaged_installer.with_name("installer_engine_uninstall.py").write_text(
        "import os, pathlib, sys\n"
        "assert pathlib.Path.cwd() == pathlib.Path(os.environ['HOME']).resolve()\n"
        "assert sys.argv[-1] == '--check'\nprint('checked finite removal')\n",
        encoding="utf-8",
    )
    packaged_installer.with_name("installer_engine_stop.py").write_text(
        "import sys\nassert sys.argv[1] in ('capture', 'pids')\n", encoding="utf-8",
    )

    result = _invoke(stamp_home, "--dry-run", *args, packaged=packaged_installer, action="uninstall")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "checked finite removal" in result.stdout
    reported_root = root_arg if layout == "legacy-double-slash" else root
    assert f"state at {reported_root} would be kept" in result.stdout
    assert "dry run complete -- nothing was changed" in result.stdout
    assert list(root.iterdir()) == [state]
    assert stat.S_IMODE(root.stat().st_mode) == 0o775
    assert state.read_text(encoding="utf-8") == "retained"
    assert not (stamp_home.parent / "custom").exists()
    assert not (stamp_home / ".agent-vault" / ".install-stage").exists()


@pytest.mark.parametrize(("action", "deadline_variable"), [
    ("status", "AGENT_VAULT_INSTALL_DEADLINE_SEC"),
    ("stop", "AGENT_VAULT_INSTALL_DEADLINE_SEC"),
    ("uninstall", "COPILOT_PLUGIN_INSTALL_DEADLINE_SEC"),
])
def test_stage_free_marketplace_command_retains_deadline(
    stamp_home: Path, packaged_installer: Path, action: str, deadline_variable: str,
) -> None:
    root = stamp_home / ".agent-vault"
    root.mkdir()
    root.chmod(0o775)
    tools = stamp_home / "test-bin"
    tools.mkdir(mode=0o700)
    (tools / "python3").symlink_to(sys.executable)
    fake_systemctl = tools / "systemctl"
    fake_systemctl.write_text(
        '#!/bin/sh\nprintf started > "$HOME/slow-command"\nexec sleep 30\n', encoding="utf-8",
    )
    fake_systemctl.chmod(0o700)
    unit = stamp_home / ".config/systemd/user/agent-vault.service"
    unit.parent.mkdir(parents=True)
    unit.touch()
    packaged_installer.with_name("installer_engine_uninstall.py").write_text(
        "import os, pathlib, time\n"
        "pathlib.Path(os.environ['HOME'], 'slow-command').write_text('started')\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    args = ("--dry-run",) if action == "uninstall" else ()

    result = _invoke(stamp_home, *args, packaged=packaged_installer, action=action,
                     deadline_variable=deadline_variable)
    assert result.returncode == 124, result.stdout + result.stderr
    assert (stamp_home / "slow-command").read_text(encoding="utf-8") == "started"
    assert not list(root.iterdir())
    assert stat.S_IMODE(root.stat().st_mode) == 0o775


def test_stage_free_marketplace_command_bounds_the_uninstall_python_probe(
    stamp_home: Path, packaged_installer: Path,
) -> None:
    root = stamp_home / ".agent-vault"
    root.mkdir()
    tools = stamp_home / "test-bin"
    tools.mkdir(mode=0o700)
    python = tools / "python3"
    python.write_text('#!/bin/sh\nprintf started > "$HOME/python-probe"\nexec sleep 30\n', encoding="utf-8")
    python.chmod(0o700)

    result = _invoke(
        stamp_home, "--dry-run", packaged=packaged_installer, action="uninstall",
        deadline_variable="AGENT_VAULT_INSTALL_DEADLINE_SEC",
    )
    assert result.returncode == 124, result.stdout + result.stderr
    assert (stamp_home / "python-probe").read_text(encoding="utf-8") == "started"
    assert not list(root.iterdir())


@pytest.mark.parametrize("configured", [False, True])
def test_stage_free_marketplace_command_needs_no_scratch(
    stamp_home: Path, packaged_installer: Path, configured: bool,
) -> None:
    tools = stamp_home / "test-bin"
    tools.mkdir(mode=0o700)
    for name in ("mktemp", "mkfifo", "rm", "rmdir"):
        tool = tools / name
        tool.write_text(
            '#!/bin/sh\nprintf called > "$HOME/scratch-called"\nexit 92\n', encoding="utf-8",
        )
        tool.chmod(0o700)

    tmpdir = stamp_home / "missing temp" if configured else None
    result = _invoke(stamp_home, packaged=packaged_installer, action="status", tmpdir=tmpdir)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "No deploy manifest" in result.stdout
    assert not (stamp_home / "scratch-called").exists()
    assert not (stamp_home / ".agent-vault").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux uses Python for pre-stage ACL admission")
def test_staged_marketplace_uninstall_bounds_pre_stage_python_probe(
    stamp_home: Path, packaged_installer: Path,
) -> None:
    root = stamp_home / ".agent-vault"
    root.mkdir(mode=0o700)
    state = root / "state"
    state.write_text("keep", encoding="utf-8")
    tools = stamp_home / "test-bin"
    tools.mkdir(mode=0o700)
    python = tools / "python3"
    python.write_text('#!/bin/sh\nprintf started > "$HOME/python-probe"\nsleep 4\nexit 1\n', encoding="utf-8")
    python.chmod(0o700)

    result = _invoke(
        stamp_home, packaged=packaged_installer, action="uninstall",
        deadline_variable="AGENT_VAULT_INSTALL_DEADLINE_SEC",
    )
    assert result.returncode == 124, result.stdout + result.stderr
    assert (stamp_home / "python-probe").read_text(encoding="utf-8") == "started"
    assert list(root.iterdir()) == [state]
    assert state.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize(
    ("probe", "blocked_manifest", "expected"),
    [
        ("exit 2", False, 0), ("exit 3", False, 3), ("sleep 4; exit 3", False, 124),
        ("exit 0", False, 1), ("exit 0", True, 124),
    ],
)
def test_linux_marketplace_activation_is_bounded_before_staging(
    stamp_home: Path, packaged_installer: Path, probe: str, blocked_manifest: bool, expected: int,
) -> None:
    if not sys.platform.startswith("linux"):
        pytest.skip("Linux pre-stage admission")
    python = stamp_home / "activation-python"
    python.write_text(
        '#!/bin/sh\n[ "$4" != "-c" ] || exit 0\n'
        'printf "%s\\n" "$PWD" "$7" > "$HOME/activation-probe"\n'
        f"printf 'activation result\\n'\n{probe}\n", encoding="utf-8",
    )
    python.chmod(0o700)
    packaged_installer.with_name("bootstrap-uv.sh").write_text(
        f"resolve_uv_bootstrap_python() {{ printf '%s\\n' {shlex.quote(str(python))}; }}\n",
        encoding="utf-8",
    )
    packaged_installer.with_name("installer-engine.sh").unlink()
    manifest = packaged_installer.parent.parent / "plugin.json"
    manifest.unlink()
    if blocked_manifest:
        os.mkfifo(manifest, mode=0o600)

    result = _invoke(
        stamp_home, packaged=packaged_installer, action="stamp",
        deadline_variable="AGENT_VAULT_INSTALL_DEADLINE_SEC",
        deadline_seconds=1 if expected == 124 else 3,
    )
    assert result.returncode == expected, result.stdout + result.stderr
    assert (stamp_home / "activation-probe").read_text(encoding="utf-8").splitlines() == [str(stamp_home.parent)] * 2
    assert not (stamp_home / ".agent-vault").exists()
    if expected == 0:
        assert "[SKIP] activation result" in result.stdout
    elif expected == 1:
        assert "Vault staging requires the agent-vault plugin identity" in result.stderr


def _assert_exited(pid: int, *, reaped: bool = False) -> None:
    deadline = time.monotonic() + 3
    while True:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE and not reaped:
                return
        except psutil.NoSuchProcess:
            return
        assert time.monotonic() < deadline, f"fixture process {pid} did not {'reap' if reaped else 'exit'}"
        time.sleep(0.05)


@contextmanager
def _full_stderr() -> Iterator[int]:
    if sys.platform == "win32":
        pytest.skip("native POSIX pipe")
    reader, writer = os.pipe()
    try:
        os.set_blocking(writer, False)
        with pytest.raises(BlockingIOError):
            while True:
                os.write(writer, b"x" * 512)
        os.set_blocking(writer, True)
        yield writer
    finally:
        os.close(writer)
        os.close(reader)


def test_stage_free_marketplace_command_bounds_blocked_output(
    stamp_home: Path, packaged_installer: Path,
) -> None:
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(stamp_home),
        "XDG_CONFIG_HOME": str(stamp_home / ".config"),
        "AGENT_VAULT_INSTALL_DEADLINE_SEC": "1",
    }
    with _full_stderr() as full_output:
        result = subprocess.run(
            ["bash", str(packaged_installer), "status"], cwd=stamp_home.parent,
            env=env, stdout=full_output, stderr=full_output, timeout=5,
        )
    assert result.returncode == 124
    assert not (stamp_home / ".agent-vault").exists()


def test_stage_free_marketplace_command_uses_path_when_watchdog_tools_are_not_in_bin(
    stamp_home: Path, packaged_installer: Path,
) -> None:
    tools = stamp_home / "test-bin"
    tools.mkdir(mode=0o700)
    log = stamp_home / "watchdog-tool-calls"
    source = packaged_installer.read_text(encoding="utf-8")
    for tool in ("ps", "sleep"):
        real = shutil.which(tool)
        assert real is not None
        preferred = f"_vault_call_stage_free_tool /bin/{tool}"
        assert preferred in source
        source = source.replace(
            preferred, f"_vault_call_stage_free_tool {shlex.quote(str(stamp_home / 'missing-bin' / tool))}",
        )
        stub = tools / tool
        stub.write_text(
            f"#!/bin/sh\nprintf '%s\\n' {tool} >> {shlex.quote(str(log))}\n"
            f"exec {shlex.quote(real)} \"$@\"\n", encoding="utf-8",
        )
        stub.chmod(0o700)
    packaged_installer.write_text(source, encoding="utf-8")
    systemctl = tools / "systemctl"
    systemctl.write_text("#!/bin/sh\nexec /bin/sleep 30\n", encoding="utf-8")
    systemctl.chmod(0o700)

    result = _invoke(
        stamp_home, packaged=packaged_installer, action="stop",
        deadline_variable="AGENT_VAULT_INSTALL_DEADLINE_SEC", deadline_seconds=2,
    )
    assert result.returncode == 124, result.stdout + result.stderr
    assert set(log.read_text(encoding="utf-8").splitlines()) == {"ps", "sleep"}
    assert not (stamp_home / ".agent-vault").exists()


@pytest.mark.parametrize("scenario", [
    "normal-completion", "join-reporter", "join-lifeline", "join-lifeline-hangup", "timeout", "setup-timeout",
    "prelaunch-timeout", "ignored-usr1-timeout", "ignored-term-timeout",
    "near-deadline-timeout", "late-result-timeout", "forced-timeout",
    "guardian-startup-timeout", "setup-term-success-timeout", "setup-inherited-term-ignore-timeout", "clock-jump-timeout",
    "descendant-timeout", "grace-sleep-error-timeout", "inherited-tmout-timeout", "hangup", "hangup-no-timer",
    "interrupt", "terminate", "startup-probe-timeout", "startup-probe-error", "reporter-probe-error",
    "inflight-probe-timeout", "probe-hangup-no-timer", "startup-tool-timeout", "tool-hangup-no-timer",
    "launch-guardian", "launch-timer",
    "dispatcher-loss", "dispatcher-loss-no-timer",
])
def test_stage_free_marketplace_command_reaps_groups_without_diagnostics(
    stamp_home: Path, packaged_installer: Path, scenario: str,
) -> None:
    if sys.platform == "win32":
        pytest.skip("native POSIX job control")
    tools = stamp_home / "test-bin"
    tools.mkdir(mode=0o700)
    stand_in = (
        "import os, pathlib, select, signal, subprocess, sys\n"
        "name, duration = sys.argv[1:3]\n"
        "lifetime = int(os.environ['FIXTURE_LIFETIME_READER'])\n"
        "if os.environ.get('FIXTURE_IGNORE_TERM'):\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "else:\n"
        "    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))\n"
        "if name == 'setup-probe':\n"
        "    def complete_on_term(*_):\n"
        "        pathlib.Path(os.environ['HOME'], 'setup-term-success').touch()\n"
        "        sys.exit(0)\n"
        "    signal.signal(signal.SIGTERM, complete_on_term)\n"
        "if name == 'systemctl' and os.environ.get('FIXTURE_STUBBORN_DESCENDANT'):\n"
        "    child = 'import os, pathlib, select, signal, sys; signal.signal(signal.SIGTERM, signal.SIG_IGN); ' \\\n"
        "        'pathlib.Path(os.environ[\"HOME\"], \"descendant.pid\").write_text(str(os.getpid())); ' \\\n"
        "        'select.select([int(sys.argv[1])], [], [], 30)'\n"
        "    subprocess.Popen([sys.executable, '-B', '-c', child, str(lifetime)], pass_fds=(lifetime,))\n"
        "pathlib.Path(os.environ['HOME'], name + '.pid').write_text(str(os.getpid()))\n"
        "closed = select.select([lifetime], [], [], float(duration))[0]\n"
        "if closed and name == 'systemctl' and os.environ.get('FIXTURE_FINISH_ON_EOF'):\n"
        "    pathlib.Path(os.environ['HOME'], 'command-finished').touch()\n"
        "raise SystemExit(1 if closed else 0)\n"
    )
    term_during_setup = scenario in ("setup-term-success-timeout", "setup-inherited-term-ignore-timeout")
    guard_startup_timeout = scenario == "guardian-startup-timeout"
    command = "setup-probe" if term_during_setup else "tr" if scenario == "setup-timeout" else "systemctl"
    timed_out = scenario.endswith("timeout")
    without_timer = scenario.endswith("-no-timer")
    near_deadline = scenario == "near-deadline-timeout"
    late_result = scenario == "late-result-timeout"
    prelaunch_timeout = scenario == "prelaunch-timeout"
    normal_completion = scenario == "normal-completion" or scenario.startswith("join-")
    startup_probe = scenario == "startup-probe-timeout"
    startup_lookup = scenario in ("startup-tool-timeout", "tool-hangup-no-timer")
    inflight_probe = scenario in ("inflight-probe-timeout", "probe-hangup-no-timer")
    startup_error = scenario == "startup-probe-error"
    reporter_error = scenario == "reporter-probe-error"
    join_hangup = scenario == "join-lifeline-hangup"
    force_stop = scenario == "forced-timeout"
    grace_sleep_error = scenario == "grace-sleep-error-timeout"
    stubborn_descendant = scenario == "descendant-timeout" or grace_sleep_error
    dispatcher_loss = scenario.startswith("dispatcher-loss")
    cancellation = {
        "hangup": signal.SIGHUP, "hangup-no-timer": signal.SIGHUP,
        "interrupt": signal.SIGINT, "terminate": signal.SIGTERM, "probe-hangup-no-timer": signal.SIGHUP,
        "tool-hangup-no-timer": signal.SIGHUP,
    }.get(scenario)
    tool_names = ("systemctl", "sleep") if command == "systemctl" else ("systemctl", "sleep", command)
    for name in tool_names:
        tool = tools / name
        duration = '"$@"' if name == "sleep" else "30"
        tool.write_text(
            f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -B -c {shlex.quote(stand_in)} {name} {duration}\n",
            encoding="utf-8",
        )
        tool.chmod(0o700)
    if term_during_setup:
        source = packaged_installer.read_text(encoding="utf-8")
        entry = "_vault_initialize_paths() {\n"
        assert entry in source
        packaged_installer.write_text(
            source.replace(entry, entry + '    "$HOME/test-bin/setup-probe"\n'), encoding="utf-8",
        )
    if scenario == "join-reporter":
        source = packaged_installer.read_text(encoding="utf-8")
        report = "    printf 'command:%s\\n' \"$?\"\n"
        assert source.count(report) == 1
        packaged_installer.write_text(
            source.replace(report, report + "    fixture_pause reporter-exit\n"), encoding="utf-8",
        )
    if startup_probe or startup_lookup or inflight_probe or startup_error or reporter_error:
        ps = shutil.which("ps")
        assert ps is not None
        preferred = "_vault_call_stage_free_tool /bin/ps"
        source = packaged_installer.read_text(encoding="utf-8")
        assert preferred in source
        packaged_installer.write_text(
            source.replace(preferred, f"_vault_call_stage_free_tool {shlex.quote(str(stamp_home / 'missing-bin' / 'ps'))}"),
            encoding="utf-8",
        )
        stub = tools / "ps"
        invoke_ps = f"exec {shlex.quote(ps)} \"$@\""
        if reporter_error:
            probe_behavior = (
                'for pid do :; done\n'
                'if [ ! -f "$HOME/systemctl.pid" ] || [ "$pid" != "$(cat "$HOME/reporter.pid")" ]; then '
                f'{invoke_ps}; fi\n'
            )
        elif inflight_probe:
            probe_behavior = f'if [ ! -f "$HOME/systemctl.pid" ]; then {invoke_ps}; fi\n'
        else:
            probe_behavior = ""
        if startup_error or reporter_error:
            probe_behavior += 'printf failed > "$HOME/ps-error"\nexit 2\n'
        else:
            probe_behavior += (
                f"FIXTURE_IGNORE_TERM=1 exec {shlex.quote(sys.executable)} -B -c {shlex.quote(stand_in)} ps 30\n"
            )
        stub.write_text(
            "#!/bin/sh\n" + (invoke_ps + "\n" if startup_lookup else probe_behavior), encoding="utf-8",
        )
        stub.chmod(0o700)
    if grace_sleep_error:
        source = packaged_installer.read_text(encoding="utf-8")
        preferred = "_vault_call_stage_free_tool /bin/sleep"
        assert preferred in source
        packaged_installer.write_text(
            source.replace(preferred, f"_vault_call_stage_free_tool {shlex.quote(str(stamp_home / 'missing-bin' / 'sleep'))}"),
            encoding="utf-8",
        )
        (tools / "sleep").write_text(
            '#!/bin/sh\nif [ "$1" = 1 ]; then printf failed > "$HOME/sleep-error"; exit 1; fi\n'
            'exec /bin/sleep "$@"\n', encoding="utf-8",
        )
    env = {
        "PATH": os.pathsep.join((str(tools), os.environ.get("PATH", os.defpath))),
        "HOME": str(stamp_home),
        "XDG_CONFIG_HOME": str(stamp_home / ".config"),
        "AGENT_VAULT_INSTALL_DEADLINE_SEC": (
            "0" if without_timer else "1" if startup_probe or startup_lookup or scenario == "clock-jump-timeout"
            else "2" if timed_out else "30"
        ),
    }
    if scenario == "inherited-tmout-timeout":
        env["TMOUT"] = "1"
    during_launch = scenario.startswith("launch-")
    debug = stamp_home / "installer-debug.sh"
    debug.write_text(
        "set -T\n"
        "fixture_pause() {\n"
        "    local pid\n"
        "    pid=\"$(exec /bin/sh -c 'printf \"%s\" \"$PPID\"')\"\n"
        "    printf '%s\\n' \"$pid\" > \"$HOME/$1.pid\"\n"
        "    IFS= TMOUT=0 builtin read -r _ <&\"$FIXTURE_PAUSE_FD\" || true\n"
        "}\n"
        "type() {\n"
        "    if [[ \"${1-}:${2-}:$FIXTURE_SLOW_LOOKUP\" == -P:ps:yes ]]; then fixture_pause tool-lookup; fi\n"
        "    builtin type \"$@\"\n"
        "}\n"
        "fixture_event() {\n"
        "    local slot= pid=\n"
        "    case \"$1\" in\n"
        "        'guardian=$!') slot=guardian; pid=$! ;;\n"
        "        'local owner') slot=before-owner ;;\n"
        "        'owner=$!') slot=group-owner; pid=$! ;;\n"
        "        'exec 26< <(_vault_report_stage_free_command \"$@\")') slot=reporter-launch ;;\n"
        "        '_vault_report_stage_free_command \"$@\"') slot=reporter ;;\n"
        "        'IFS= read -r -t 1 record '*|'_vault_stage_free_read 1 outcome '*) slot=timer-start ;;\n"
        "        '_vault_stage_free_child_alive \"$lifeline_pid\" \"$dispatcher_pid\"'|"
        "'_vault_stage_free_dispatcher_alive') slot=lifeline-probe ;;\n"
        "        'IFS= TMOUT=0 read -r _'|'_vault_stage_free_read \"$deadline\" _')\n"
        "            if [[ \"$1\" == '_vault_stage_free_read \"$deadline\" _' ]]; then slot=lifeline-timer; fi\n"
        "            if [[ \"$FIXTURE_PAUSE_SLOT\" == lifeline-exit ]]; then trap 'fixture_pause lifeline-exit' EXIT; fi ;;\n"
        "        'printf '\\''command:%s\\n'\\'''*) slot=command-report ;;\n"
        "    esac\n"
        "    [[ -n \"$slot\" ]] || return 0\n"
        "    [[ -n \"$pid\" ]] || pid=\"$(exec /bin/sh -c 'printf \"%s\" \"$PPID\"')\"\n"
        "    printf '%s\\n' \"$pid\" > \"$HOME/$slot.pid\"\n"
        "    if [[ \"$slot\" == lifeline-probe && \"$FIXTURE_CLOCK_JUMP\" == yes ]]; then SECONDS=1; fi\n"
        "    if [[ \"$slot\" == \"$FIXTURE_HUP_SLOT\" ]]; then kill -HUP \"$$\"; fi\n"
        "    if [[ \"$slot\" == \"$FIXTURE_PAUSE_SLOT\" ]]; then fixture_pause \"$slot\"; fi\n"
        "}\n"
        "trap 'fixture_event \"$BASH_COMMAND\"' DEBUG\n",
        encoding="utf-8",
    )
    env["BASH_ENV"] = str(debug)
    env["FIXTURE_SLOW_LOOKUP"] = "yes" if startup_lookup else "no"
    env["FIXTURE_CLOCK_JUMP"] = "yes" if scenario == "clock-jump-timeout" else "no"
    env["FIXTURE_HUP_SLOT"] = {"launch-guardian": "guardian", "launch-timer": "lifeline-timer"}.get(scenario, "")
    pause_slot = {
        "late-result-timeout": "timer-start", "prelaunch-timeout": "lifeline-probe",
        "guardian-startup-timeout": "before-owner",
        "join-reporter": "reporter-exit", "join-lifeline": "lifeline-exit", "join-lifeline-hangup": "lifeline-exit",
    }.get(scenario, "")
    env["FIXTURE_PAUSE_SLOT"] = pause_slot
    if near_deadline or late_result or normal_completion:
        env["FIXTURE_FINISH_ON_EOF"] = "1"
    if force_stop:
        env["FIXTURE_IGNORE_TERM"] = "1"
    if stubborn_descendant:
        env["FIXTURE_STUBBORN_DESCENDANT"] = "1"
    def fixture_pipe() -> tuple[int, int]:
        reader, writer = os.pipe()
        reserved: list[int] = []
        while reader in (22, 23, 24, 25, 26, 27):
            reserved.append(reader)
            reader = os.dup(reader)
        for fd in reserved:
            os.close(fd)
        return reader, writer

    lifetime_reader, lifetime_writer = fixture_pipe()
    pause_reader, pause_writer = fixture_pipe()
    env["FIXTURE_LIFETIME_READER"] = str(lifetime_reader)
    env["FIXTURE_PAUSE_FD"] = str(pause_reader)
    pids: dict[str, int] = {}
    argv = ["bash", str(packaged_installer), "stop"]
    if scenario in ("ignored-usr1-timeout", "ignored-term-timeout", "setup-inherited-term-ignore-timeout"):
        ignored = "USR1" if scenario == "ignored-usr1-timeout" else "TERM"
        argv = ["bash", "-c", f'trap "" {ignored}; exec "$@"', "bash", *argv]
    if near_deadline or force_stop:
        legacy_read = 'unset BASHPID; BASHPID=1; read() { builtin read "$@" || return 1; }; . "$1" stop'
        argv = ["bash", "-c", legacy_read, "bash", str(packaged_installer)]

    def observe_pid(name: str) -> int:
        until = time.monotonic() + 5
        pid_file = stamp_home / f"{name}.pid"
        while not pid_file.exists() or not (value := pid_file.read_text(encoding="utf-8").strip()):
            assert time.monotonic() < until, f"fixture did not start {name}"
            time.sleep(0.05)
        return int(value)

    try:
        with _full_stderr() as stderr, subprocess.Popen(
            argv, cwd=stamp_home.parent,
            env=env, stdout=subprocess.DEVNULL, stderr=stderr, pass_fds=(lifetime_reader, pause_reader),
            start_new_session=True,
        ) as process:
            try:
                pids["guardian"] = observe_pid("guardian")
                if guard_startup_timeout:
                    observe_pid(pause_slot)
                    time.sleep(2.15)
                    os.close(pause_writer)
                    pause_writer = -1
                pids["group-owner"] = observe_pid("group-owner")
                if during_launch:
                    assert process.wait(timeout=6) == 129
                elif startup_probe or startup_error or startup_lookup:
                    if startup_probe:
                        pids["ps"] = observe_pid("ps")
                    if startup_lookup:
                        pids["tool-lookup"] = observe_pid("tool-lookup")
                elif prelaunch_timeout:
                    observe_pid(pause_slot)
                    time.sleep(2.15)
                    os.close(pause_writer)
                    pause_writer = -1
                elif not guard_startup_timeout:
                    pids["reporter"] = observe_pid("reporter")
                    pids[command] = observe_pid(command)
                    grouped = ["reporter", command]
                    if stubborn_descendant:
                        pids["descendant"] = observe_pid("descendant")
                        grouped.append("descendant")
                    if inflight_probe:
                        pids["ps"] = observe_pid("ps")
                    for name in grouped:
                        assert os.getpgid(pids[name]) == pids["group-owner"]
                    assert os.getpgid(pids["guardian"]) == pids["guardian"]
                if normal_completion:
                    os.close(lifetime_writer)
                    lifetime_writer = -1
                if scenario.startswith("join-"):
                    pids[pause_slot] = observe_pid(pause_slot)
                    with pytest.raises(subprocess.TimeoutExpired):
                        process.wait(timeout=0.25)
                    if join_hangup:
                        process.send_signal(signal.SIGHUP)
                        with pytest.raises(subprocess.TimeoutExpired):
                            process.wait(timeout=0.25)
                    os.close(pause_writer)
                    pause_writer = -1
                if near_deadline:
                    # The group must settle after expiry even with the dispatcher stopped.
                    process.send_signal(signal.SIGSTOP)
                    try:
                        _assert_exited(observe_pid("command-report"), reaped=True)
                        for name in (command, "group-owner"):
                            _assert_exited(pids[name], reaped=True)
                        _assert_exited(pids["guardian"])
                        assert not (stamp_home / "command-finished").exists()
                    finally:
                        process.send_signal(signal.SIGCONT)
                if late_result:
                    observe_pid(pause_slot)
                    time.sleep(2.15)
                    os.close(lifetime_writer)
                    lifetime_writer = -1
                    observe_pid("command-report")
                    assert (stamp_home / "command-finished").exists()
                    os.close(pause_writer)
                    pause_writer = -1
                if cancellation is not None:
                    assert os.getpgid(process.pid) == process.pid
                    guardian = pids["guardian"]
                    os.kill(guardian, signal.SIGSTOP)
                    try:
                        os.killpg(process.pid, cancellation)
                        with pytest.raises(subprocess.TimeoutExpired):
                            process.wait(timeout=0.25)
                    finally:
                        os.kill(guardian, signal.SIGCONT)
                if dispatcher_loss:
                    process.kill()
                    expected = -signal.SIGKILL
                elif cancellation is not None:
                    expected = 128 + cancellation
                elif join_hangup:
                    expected = 129
                elif startup_error or reporter_error:
                    expected = 1
                else:
                    expected = 124 if timed_out else (0 if normal_completion else 129)
                assert process.wait(timeout=6) == expected
                for name, pid in pids.items():
                    reaped = name in ("guardian", "group-owner") or (
                        not force_stop and command != "tr" and name not in ("descendant", "ps", "tool-lookup")
                    )
                    if dispatcher_loss and name == "guardian":
                        reaped = False
                    _assert_exited(pid, reaped=reaped)
                assert not (stamp_home / "sleep.pid").exists()
                if term_during_setup:
                    assert (stamp_home / "setup-term-success").exists()
                if startup_error or reporter_error:
                    assert (stamp_home / "ps-error").exists()
                if grace_sleep_error:
                    assert (stamp_home / "sleep-error").exists()
                if term_during_setup or guard_startup_timeout or scenario in (
                    "setup-timeout", "prelaunch-timeout", "startup-probe-timeout",
                ):
                    assert not (stamp_home / "systemctl.pid").exists()
                if prelaunch_timeout or startup_probe or startup_lookup or startup_error or guard_startup_timeout:
                    assert not (stamp_home / "reporter-launch.pid").exists()
                    assert not (stamp_home / "reporter.pid").exists()
            finally:
                # EOF lets both stand-ins leave even if installer cleanup failed.
                if pause_writer != -1:
                    os.close(pause_writer)
                    pause_writer = -1
                if lifetime_writer != -1:
                    os.close(lifetime_writer)
                    lifetime_writer = -1
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=3)
        assert not (stamp_home / ".agent-vault").exists()
    finally:
        if lifetime_writer != -1:
            os.close(lifetime_writer)
        if pause_writer != -1:
            os.close(pause_writer)
        os.close(lifetime_reader)
        os.close(pause_reader)


@pytest.mark.parametrize("legacy", [False, True])
def test_packaged_installer_uses_a_private_stage_without_changing_parent(
    stamp_home: Path, packaged_installer: Path, legacy: bool,
) -> None:
    root = stamp_home / ".agent-vault"
    stage = root / ".install-stage"
    if legacy:
        root.mkdir(mode=0o700)
        stage.mkdir()
        stage.chmod(0o755)
        (stage / "retained").write_text("unchanged", encoding="utf-8")
    result = _invoke(stamp_home, packaged=packaged_installer)
    assert result.returncode == 0, result.stdout + result.stderr
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE(stage.stat().st_mode) == (0o755 if legacy else 0o700)
    smoke = json.loads((root / "smoke.json").read_text(encoding="utf-8"))
    assert smoke["staged"] is True
    assert smoke["staged_from"] == str(packaged_installer.parent.parent)
    invocation = Path(smoke["ran_from"]).parents[1]
    assert invocation.parent == stage
    assert stat.S_IMODE(invocation.stat().st_mode) == 0o700
    if legacy:
        assert (stage / "retained").read_text(encoding="utf-8") == "unchanged"


def test_packaged_installer_does_not_reuse_an_existing_invocation(
    stamp_home: Path, packaged_installer: Path,
) -> None:
    date = stamp_home / "test-bin/date"
    date.parent.mkdir()
    date.write_text("#!/bin/sh\nprintf '%s\\n' 20000101T000000\n", encoding="utf-8")
    date.chmod(0o700)
    root = stamp_home / ".agent-vault"
    root.mkdir(mode=0o700)
    stage = root / ".install-stage"
    stage.mkdir(mode=0o700)

    result = _invoke(stamp_home, packaged=packaged_installer, colliding_stage=True)
    assert result.returncode != 0
    assert "self-stage failed" in result.stderr
    (invocation,) = stage.iterdir()
    assert stat.S_IMODE(invocation.stat().st_mode) == 0o755
    assert list(invocation.iterdir()) == [invocation / "previous"]
    assert (invocation / "previous").read_text(encoding="utf-8") == "retained"
    assert not (root / "smoke.json").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="native Linux staging ACL")
@pytest.mark.parametrize("access_acl", [False, True])
def test_packaged_installer_refuses_a_stage_with_linux_acl(
    stamp_home: Path, packaged_installer: Path, access_acl: bool,
) -> None:
    stage = stamp_home / ".agent-vault" / ".install-stage"
    stage.parent.mkdir(mode=0o700)
    stage.mkdir(mode=0o700)
    if sys.platform == "linux":
        # Linux's ACL xattr format keeps this native test independent of setfacl.
        entries = [(1, 7, 0xFFFFFFFF), (4, 0, 0xFFFFFFFF), (32, 0, 0xFFFFFFFF)]
        if access_acl:
            entries[1:1] = [(2, 5, 65534)]
            entries.insert(3, (16, 5, 0xFFFFFFFF))
        acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)
        name = "system.posix_acl_access" if access_acl else "system.posix_acl_default"
        os.setxattr(stage, name, acl)
    else:
        pytest.skip("native ACL fixture requires Linux or macOS")

    result = _invoke(stamp_home, packaged=packaged_installer)
    assert result.returncode != 0
    assert "unverifiable access control entries" in result.stderr
    assert not list(stage.iterdir())


@pytest.mark.skipif(sys.platform != "darwin", reason="native macOS staging ACL")
def test_packaged_installer_refuses_a_stage_with_unexpected_macos_acl(
    stamp_home: Path, packaged_installer: Path,
) -> None:
    stage = stamp_home / ".agent-vault" / ".install-stage"
    stage.parent.mkdir(mode=0o700)
    stage.mkdir(mode=0o700)
    with _macos_fixture_acl(stage, "everyone deny writeextattr"):
        result = _invoke(stamp_home, packaged=packaged_installer)
        assert result.returncode != 0
        assert "unverifiable access control entries" in result.stderr
        assert not list(stage.iterdir())


@contextmanager
def _macos_fixture_acl(path: Path, entry: str) -> Iterator[None]:
    configured = subprocess.run(
        ["chmod", "+a", entry, str(path)], capture_output=True, text=True, timeout=10,
    )
    assert configured.returncode == 0, configured.stderr
    try:
        yield
    finally:
        restored = subprocess.run(
            ["chmod", "-a", entry, str(path)], capture_output=True, text=True, timeout=10,
        )
        assert restored.returncode == 0, restored.stderr


@pytest.mark.skipif(sys.platform != "darwin", reason="native macOS home directory ACL")
def test_packaged_installer_accepts_standard_macos_ancestor_acl(
    stamp_home: Path, packaged_installer: Path,
) -> None:
    with _macos_fixture_acl(stamp_home, "everyone deny delete"):
        listing = ["/bin/ls", "-lde", str(stamp_home)]
        acl = subprocess.check_output(listing, text=True, timeout=10).splitlines()[1:]
        assert len(acl) == 1 and acl[0].endswith("everyone deny delete")

        result = _invoke(stamp_home, packaged=packaged_installer)
        assert result.returncode == 0, result.stdout + result.stderr
        assert subprocess.check_output(listing, text=True, timeout=10).splitlines()[1:] == acl


@pytest.mark.skipif(sys.platform != "darwin", reason="native macOS directory admission")
def test_packaged_installer_rejects_unsafe_macos_root(stamp_home: Path, packaged_installer: Path) -> None:
    fake_stat = stamp_home / "test-bin/stat"
    fake_stat.parent.mkdir(mode=0o700)
    fake_stat.write_text(
        "#!/bin/sh\n"
        "if [ \"$(pwd -P)\" = / ]; then\n"
        "    [ \"$1\" = -f ] || exit 1\n"
        "    printf '0 777\\n'\n"
        "else\n"
        "    exec /usr/bin/stat \"$@\"\n"
        "fi\n",
        encoding="utf-8",
    )
    fake_stat.chmod(0o700)

    result = _invoke(stamp_home, packaged=packaged_installer)
    assert result.returncode != 0
    assert "group- or world-writable; inspect and recover it explicitly: /\n" in result.stderr
    assert not (stamp_home / ".agent-vault").exists()
