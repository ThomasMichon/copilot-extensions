"""Contained native Windows/Linux direct-child binding and dormant v3 sealing."""

from __future__ import annotations

import asyncio
import getpass
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_procutil import no_window_flags
from agent_remote_driver import native_preferences as n
from agent_remote_driver.session_preferences import validate_receipt


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "COPILOT_HOME", "COPILOT_MODEL", "COPILOT_OFFLINE", "COPILOT_PROVIDER_BASE_URL",
        "AGENT_BRIDGE_ACP_MODEL", "AGENT_BRIDGE_ACP_EFFORT", "AGENT_BRIDGE_ACP_CONTEXT",
    ):
        monkeypatch.delenv(key, raising=False)


async def _spawn_inert(
    argv: list[str], cwd: str | None, env: dict[str, str] | None,
) -> asyncio.subprocess.Process:
    merged = {**os.environ, **(env or {})}
    return await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=merged,
        creationflags=no_window_flags(),
    )


def _write_settings(directory: Path, values: dict[str, str]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "settings.json").write_text(json.dumps(values), encoding="utf-8")
    return directory


@pytest.mark.skipif(sys.platform != "win32", reason="Real Windows handle/token/image binding")
@pytest.mark.asyncio
async def test_windows_real_direct_child_binds_unequal_target_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    caller_home = tmp_path / "caller-home"
    _write_settings(caller_home / ".copilot", {"model": "caller-model", "effortLevel": "high"})
    target_copilot = _write_settings(
        tmp_path / "target-copilot",
        {"model": "target-model", "effortLevel": "low", "contextTier": "long_context"},
    )
    monkeypatch.setattr(Path, "home", lambda: caller_home)
    executable = str(Path(sys.executable).resolve())
    declaration = n.NativePreferenceDeclaration(
        platform="windows",
        space="windows-native-fixture",
        user=getpass.getuser(),
        executable=executable,
        mode="defaults",
    )
    argv = [executable, "-c", "import time; time.sleep(30)"]
    env = {"COPILOT_HOME": str(target_copilot)}
    child, receipt = await n.spawn_native_direct(
        declaration, argv, str(tmp_path), env, _spawn_inert,
    )
    try:
        assert receipt["version"] == 3
        assert receipt["child_pid"] == child.pid
        assert receipt["status"] == "resolved"
        assert receipt["values"] == {
            "model": "target-model",
            "reasoning_effort": "low",
            "context": "long_context",
        }
        assert receipt["authority"]["kind"] == n.CONTRACT
        assert receipt["authority"]["platform"] == "windows"
        assert receipt["authority"]["target"] == n.native_target_digest(declaration)
        assert receipt["authority"]["space"]["settings"] == n._path_hash(target_copilot)
        assert receipt["authority"]["space"]["cwd"] == n._path_hash(tmp_path)
        wire = json.dumps(receipt)
        assert "S-1-" not in wire
        assert str(target_copilot) not in wire
        assert str(caller_home) not in wire
        assert validate_receipt(receipt, child.pid) is None
    finally:
        child.kill()
        await child.wait()


@pytest.mark.skipif(sys.platform != "win32", reason="Real Windows handle/token cleanup")
@pytest.mark.asyncio
async def test_windows_wrong_declared_user_refuses_and_reaps_owned_child(
    tmp_path: Path,
) -> None:
    target_copilot = _write_settings(
        tmp_path / "target-copilot", {"model": "target-model", "effortLevel": "medium"},
    )
    executable = str(Path(sys.executable).resolve())
    declaration = n.NativePreferenceDeclaration(
        platform="windows",
        space="windows-native-fixture",
        user="definitely-not-the-executing-user",
        executable=executable,
        mode="defaults",
    )
    spawned: list[asyncio.subprocess.Process] = []

    async def tracked_spawn(
        argv: list[str], cwd: str | None, env: dict[str, str] | None,
    ) -> asyncio.subprocess.Process:
        proc = await _spawn_inert(argv, cwd, env)
        spawned.append(proc)
        return proc

    with pytest.raises(ValueError, match="declared user"):
        await n.spawn_native_direct(
            declaration,
            [executable, "-c", "import time; time.sleep(30)"],
            str(tmp_path),
            {"COPILOT_HOME": str(target_copilot)},
            tracked_spawn,
        )
    assert len(spawned) == 1
    assert spawned[0].returncode is not None


@pytest.mark.skipif(sys.platform != "win32", reason="Real Windows handle/exit refusal")
@pytest.mark.asyncio
async def test_windows_missing_defaults_and_early_exit_refuse_without_caller_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    caller_home = tmp_path / "caller-home"
    _write_settings(caller_home / ".copilot", {"model": "caller-model", "effortLevel": "high"})
    monkeypatch.setattr(Path, "home", lambda: caller_home)
    missing_copilot = tmp_path / "missing-copilot"
    executable = str(Path(sys.executable).resolve())
    declaration = n.NativePreferenceDeclaration(
        platform="windows",
        space="windows-native-fixture",
        user=getpass.getuser(),
        executable=executable,
        mode="defaults",
    )
    spawned: list[asyncio.subprocess.Process] = []

    async def tracked_spawn(
        argv: list[str], cwd: str | None, env: dict[str, str] | None,
    ) -> asyncio.subprocess.Process:
        proc = await _spawn_inert(argv, cwd, env)
        spawned.append(proc)
        return proc

    with pytest.raises(ValueError, match="failed verification"):
        await n.spawn_native_direct(
            declaration,
            [executable, "-c", "import time; time.sleep(30)"],
            str(tmp_path),
            {"COPILOT_HOME": str(missing_copilot)},
            tracked_spawn,
        )
    assert len(spawned) == 1 and spawned[0].returncode is not None

    selection_decl = n.NativePreferenceDeclaration(
        platform="windows",
        space="windows-native-fixture",
        user=getpass.getuser(),
        executable=executable,
        mode="selection",
    )
    child, receipt = await n.spawn_native_direct(
        selection_decl,
        [executable, "-c", "import time; time.sleep(30)"],
        str(tmp_path),
        {"COPILOT_HOME": str(missing_copilot)},
        _spawn_inert,
    )
    try:
        assert receipt["status"] == "missing"
        assert receipt["authority"]["mode"] == "selection"
    finally:
        child.kill()
        await child.wait()

    exited = await _spawn_inert([executable, "-c", "pass"], str(tmp_path), None)
    await exited.wait()
    with pytest.raises(ValueError, match="held creation handle"):
        n.build_native_receipt(
            exited, selection_decl, [executable, "-c", "pass"], None, str(tmp_path),
        )

    popen = subprocess.Popen(
        [executable, "-c", "pass"],
        cwd=str(tmp_path),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=no_window_flags(),
    )
    try:
        popen.wait(timeout=10)
        with pytest.raises(ValueError, match="exited before attestation"):
            n.build_native_receipt(
                popen, selection_decl, [executable, "-c", "pass"], None, str(tmp_path),
            )
    finally:
        popen.wait()


@pytest.mark.skipif(sys.platform != "win32", reason="Real Windows image substitution refusal")
@pytest.mark.asyncio
async def test_windows_substituted_image_refuses_and_reaps_child(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    target_copilot = _write_settings(
        tmp_path / "target-copilot", {"model": "target-model", "effortLevel": "medium"},
    )
    other_exe = tmp_path / "other.exe"
    other_exe.write_bytes(b"not-the-declared-binary")
    executable = str(Path(sys.executable).resolve())
    declaration = n.NativePreferenceDeclaration(
        platform="windows",
        space="windows-native-fixture",
        user=getpass.getuser(),
        executable=executable,
        mode="defaults",
    )
    original_facts = n._windows_child_facts

    def spoofed_image(handle: int, pid: int) -> tuple[str, str, str, set[str], str]:
        start, _image, child_sid, aliases, host_sid = original_facts(handle, pid)
        return start, str(other_exe), child_sid, aliases, host_sid

    monkeypatch.setattr(n, "_windows_child_facts", spoofed_image)
    spawned: list[asyncio.subprocess.Process] = []

    async def tracked_spawn(
        argv: list[str], cwd: str | None, env: dict[str, str] | None,
    ) -> asyncio.subprocess.Process:
        proc = await _spawn_inert(argv, cwd, env)
        spawned.append(proc)
        return proc

    with pytest.raises(ValueError, match="declared executable"):
        await n.spawn_native_direct(
            declaration,
            [executable, "-c", "import time; time.sleep(30)"],
            str(tmp_path),
            {"COPILOT_HOME": str(target_copilot)},
            tracked_spawn,
        )
    assert len(spawned) == 1 and spawned[0].returncode is not None


_UNSUPPORTED_OS = sys.platform != "win32" and not sys.platform.startswith("linux")


@pytest.mark.skipif(_UNSUPPORTED_OS, reason="Native preference authority supports Windows and Linux only")
@pytest.mark.parametrize("bad_name", ["wrapper.bat", "wrapper.cmd", "wrapper.ps1", "wsl.exe", "cmd.exe"])
@pytest.mark.asyncio
async def test_shell_batch_and_carrier_launchers_refuse_before_spawn(
    tmp_path: Path, bad_name: str,
) -> None:
    launcher = tmp_path / bad_name
    launcher.write_text("stub", encoding="utf-8")
    platform = "windows" if sys.platform == "win32" else "linux"
    declaration = n.NativePreferenceDeclaration(
        platform=platform, space="space", user="user", executable=str(launcher),
    )
    spawn = AsyncMock()
    with pytest.raises(ValueError, match="shell, batch, or carrier"):
        await n.spawn_native_direct(declaration, [str(launcher)], str(tmp_path), None, spawn)
    spawn.assert_not_awaited()


@pytest.mark.skipif(_UNSUPPORTED_OS, reason="Native preference authority supports Windows and Linux only")
@pytest.mark.asyncio
async def test_extensionless_shebang_wrapper_refuses_before_spawn(tmp_path: Path) -> None:
    wrapper = tmp_path / "copilot-wrapper"
    wrapper.write_bytes(b"#!/bin/sh\nexec /bin/true\n")
    platform = "windows" if sys.platform == "win32" else "linux"
    declaration = n.NativePreferenceDeclaration(
        platform=platform, space="space", user="user", executable=str(wrapper),
    )
    spawn = AsyncMock()
    with pytest.raises(ValueError, match="shebang script wrappers"):
        await n.spawn_native_direct(declaration, [str(wrapper)], str(tmp_path), None, spawn)
    spawn.assert_not_awaited()


@pytest.mark.skipif(_UNSUPPORTED_OS, reason="Native preference authority supports Windows and Linux only")
@pytest.mark.asyncio
async def test_home_override_and_wrong_platform_refuse_before_spawn(tmp_path: Path) -> None:
    executable = str(Path(sys.executable).resolve())
    platform = "windows" if sys.platform == "win32" else "linux"
    wrong_platform = "linux" if platform == "windows" else "windows"
    spawn = AsyncMock()
    with pytest.raises(ValueError, match="does not match executing OS"):
        await n.spawn_native_direct(
            n.NativePreferenceDeclaration(
                platform=wrong_platform, space="space", user="user", executable=executable,
            ),
            [executable], str(tmp_path), None, spawn,
        )
    home_key = "USERPROFILE" if platform == "windows" else "HOME"
    with pytest.raises(ValueError, match="home environment overrides"):
        await n.spawn_native_direct(
            n.NativePreferenceDeclaration(
                platform=platform, space="space", user="user", executable=executable,
            ),
            [executable], str(tmp_path), {home_key: str(tmp_path / "spoof")}, spawn,
        )
    spawn.assert_not_awaited()


@pytest.mark.asyncio
async def test_unsupported_os_refuses_before_spawn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    executable = str(Path(sys.executable).resolve())
    monkeypatch.setattr(sys, "platform", "darwin")
    spawn = AsyncMock()
    with pytest.raises(ValueError, match="requires Windows or Linux"):
        await n.spawn_native_direct(
            n.NativePreferenceDeclaration(
                platform="linux", space="space", user="user", executable=executable,
            ),
            [executable], str(tmp_path), None, spawn,
        )
    spawn.assert_not_awaited()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows case-insensitive env normalization")
@pytest.mark.asyncio
async def test_windows_mixed_case_env_normalization_and_collision_refusal(
    tmp_path: Path,
) -> None:
    target_copilot = _write_settings(
        tmp_path / "target-copilot", {"model": "mixed-case-model", "effortLevel": "low"},
    )
    executable = str(Path(sys.executable).resolve())
    declaration = n.NativePreferenceDeclaration(
        platform="windows",
        space="windows-native-fixture",
        user=getpass.getuser(),
        executable=executable,
        mode="defaults",
    )
    spawn = AsyncMock()
    with pytest.raises(ValueError, match="home environment overrides"):
        await n.spawn_native_direct(
            declaration, [executable], str(tmp_path), {"UserProfile": str(tmp_path / "spoof")}, spawn,
        )
    with pytest.raises(ValueError, match="case-colliding"):
        await n.spawn_native_direct(
            declaration,
            [executable],
            str(tmp_path),
            {"COPILOT_HOME": str(target_copilot), "copilot_home": str(tmp_path / "other")},
            spawn,
        )
    spawn.assert_not_awaited()

    seen_env: list[dict[str, str] | None] = []

    async def recording_spawn(
        argv: list[str], cwd: str | None, env: dict[str, str] | None,
    ) -> asyncio.subprocess.Process:
        seen_env.append(env)
        return await _spawn_inert(argv, cwd, env)

    child, receipt = await n.spawn_native_direct(
        declaration,
        [executable, "-c", "import time; time.sleep(30)"],
        str(tmp_path),
        {"copilot_home": str(target_copilot)},
        recording_spawn,
    )
    try:
        assert seen_env == [{"COPILOT_HOME": str(target_copilot)}]
        assert receipt["values"] == {"model": "mixed-case-model", "reasoning_effort": "low"}
        assert receipt["authority"]["space"]["settings"] == n._path_hash(target_copilot)
    finally:
        child.kill()
        await child.wait()


@pytest.mark.skipif(sys.platform != "win32", reason="Real Windows pre-spawn snapshot binding")
@pytest.mark.asyncio
async def test_windows_executable_replacement_during_spawn_refuses_and_reaps(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    target_copilot = _write_settings(
        tmp_path / "target-copilot", {"model": "target-model", "effortLevel": "medium"},
    )
    executable = str(Path(sys.executable).resolve())
    declaration = n.NativePreferenceDeclaration(
        platform="windows",
        space="windows-native-fixture",
        user=getpass.getuser(),
        executable=executable,
        mode="defaults",
    )
    replaced = False
    original_identity = n._file_identity

    def replacing_identity(path: Path) -> tuple[str, str]:
        if replaced and path.resolve() == Path(executable):
            return ("replaced-vol", "replaced-id")
        return original_identity(path)

    monkeypatch.setattr(n, "_file_identity", replacing_identity)
    spawned: list[asyncio.subprocess.Process] = []

    async def spawn_with_replacement(
        argv: list[str], cwd: str | None, env: dict[str, str] | None,
    ) -> asyncio.subprocess.Process:
        nonlocal replaced
        proc = await _spawn_inert(argv, cwd, env)
        spawned.append(proc)
        replaced = True
        return proc

    with pytest.raises(ValueError, match="declared executable"):
        await n.spawn_native_direct(
            declaration,
            [executable, "-c", "import time; time.sleep(30)"],
            str(tmp_path),
            {"COPILOT_HOME": str(target_copilot)},
            spawn_with_replacement,
        )
    assert len(spawned) == 1 and spawned[0].returncode is not None


@pytest.mark.skipif(_UNSUPPORTED_OS, reason="Native preference authority supports Windows and Linux only")
@pytest.mark.asyncio
async def test_spawn_uses_captured_resolved_workspace_even_if_symlink_retargets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    real_ws = tmp_path / "real-workspace"
    real_ws.mkdir()
    other_ws = tmp_path / "retargeted-workspace"
    other_ws.mkdir()
    link_ws = tmp_path / "link-workspace"
    link_ws.mkdir()
    target_copilot = _write_settings(
        tmp_path / "target-copilot", {"model": "ws-model", "effortLevel": "medium"},
    )
    executable = str(Path(sys.executable).resolve())
    platform = "windows" if sys.platform == "win32" else "linux"
    current_target = real_ws
    original_resolve = Path.resolve

    def resolving(self: Path, strict: bool = False) -> Path:
        if self == link_ws:
            return current_target
        return original_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolving)
    seen_cwd: list[str | None] = []
    seen_argv: list[list[str]] = []

    async def recording_spawn(
        argv: list[str], cwd: str | None, env: dict[str, str] | None,
    ) -> SimpleNamespace:
        nonlocal current_target
        current_target = other_ws
        seen_argv.append(argv)
        seen_cwd.append(cwd)
        return SimpleNamespace(pid=777)

    if platform == "windows":
        monkeypatch.setattr(
            n, "_observe_windows_child",
            lambda _c, _d, _id, _e, ws: (
                "12345",
                {
                    "user": "a" * 64, "home": "b" * 64,
                    "settings": n._path_hash(target_copilot), "cwd": n._path_hash(ws),
                },
            ),
        )
    else:
        monkeypatch.setattr(
            n, "_observe_linux_child",
            lambda _c, _d, _id, _e, ws: (
                "12345",
                {
                    "uid": 1000, "namespace": "a" * 64, "home": "b" * 64,
                    "settings": n._path_hash(target_copilot), "cwd": n._path_hash(ws),
                },
            ),
        )

    declaration = n.NativePreferenceDeclaration(
        platform=platform, space="native-space", user="user", executable=executable,
    )
    _child, receipt = await n.spawn_native_direct(
        declaration,
        [executable, "--flag"],
        str(link_ws),
        {"COPILOT_HOME": str(target_copilot)},
        recording_spawn,
    )
    assert seen_cwd == [str(real_ws)]
    assert seen_argv == [[executable, "--flag"]]
    assert receipt["authority"]["space"]["cwd"] == n._path_hash(real_ws)
    assert receipt["authority"]["space"]["cwd"] != n._path_hash(other_ws)


def test_linux_native_adapter_binds_uid_namespace_and_executable_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    fake_exe = tmp_path / "copilot-bin"
    fake_exe.write_bytes(b"elf")
    other_exe = tmp_path / "other-bin"
    other_exe.write_bytes(b"other")
    target_copilot = _write_settings(
        tmp_path / "target-copilot", {"model": "linux-target", "effortLevel": "medium"},
    )
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr("agent_remote_driver.preference_attestation.user_uid", lambda _u: 1000)
    monkeypatch.setattr(
        "agent_remote_driver.session_host.host_custody._is_unreaped_child", lambda pid: pid == 456,
    )
    file_ids = {fake_exe.resolve(): ("1", "10"), other_exe.resolve(): ("1", "20")}
    monkeypatch.setattr(n, "_file_identity", lambda p: file_ids.get(p.resolve(), ("1", "10")))
    ns_hash = "a" * 64
    monkeypatch.setattr(
        n, "_linux_child_facts", lambda _pid: ("789", (1000, 1000, 1000, 1000), ns_hash, fake_exe),
    )

    declaration = n.NativePreferenceDeclaration(
        platform="linux", space="wsl-guest-space", user="1000", executable=str(fake_exe),
    )
    child = SimpleNamespace(pid=456)
    receipt = n.build_native_receipt(
        child, declaration, [str(fake_exe)], {"COPILOT_HOME": str(target_copilot)}, str(tmp_path),
    )
    assert receipt["version"] == 3
    assert receipt["values"] == {"model": "linux-target", "reasoning_effort": "medium"}
    assert receipt["authority"]["platform"] == "linux"
    assert receipt["authority"]["space"]["uid"] == 1000
    assert receipt["authority"]["space"]["namespace"] == ns_hash
    assert validate_receipt(receipt, 456) is None

    # Setuid/cross-UID shift must fail closed.
    monkeypatch.setattr(
        n, "_linux_child_facts", lambda _pid: ("789", (1000, 0, 1000, 1000), ns_hash, fake_exe),
    )
    with pytest.raises(ValueError, match="UID does not match"):
        n.build_native_receipt(
            child, declaration, [str(fake_exe)], {"COPILOT_HOME": str(target_copilot)}, str(tmp_path),
        )

    # Substituted /proc/<pid>/exe must fail closed.
    monkeypatch.setattr(
        n, "_linux_child_facts", lambda _pid: ("789", (1000, 1000, 1000, 1000), ns_hash, other_exe),
    )
    with pytest.raises(ValueError, match="declared image"):
        n.build_native_receipt(
            child, declaration, [str(fake_exe)], {"COPILOT_HOME": str(target_copilot)}, str(tmp_path),
        )

    # Child reaped mid-observation (ownership disappears before reads finish) must fail closed.
    owned = True

    def disappearing_facts(_pid: int) -> tuple[str, tuple[int, ...], str, Path]:
        nonlocal owned
        owned = False
        return ("789", (1000, 1000, 1000, 1000), ns_hash, fake_exe)

    monkeypatch.setattr(
        "agent_remote_driver.session_host.host_custody._is_unreaped_child",
        lambda pid: pid == 456 and owned,
    )
    monkeypatch.setattr(n, "_linux_child_facts", disappearing_facts)
    with pytest.raises(ValueError, match="ownership ended during observation"):
        n.build_native_receipt(
            child, declaration, [str(fake_exe)], {"COPILOT_HOME": str(target_copilot)}, str(tmp_path),
        )
