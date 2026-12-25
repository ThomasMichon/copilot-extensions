"""Tests for multi-footprint relay discovery, auto-ensure, and Owner port sync."""

from __future__ import annotations

import asyncio
import socket
import subprocess
import types
from pathlib import Path
from typing import Any

import pytest

from agent_codespaces import connection_owner as owner
from agent_codespaces import relay_ensure, relay_launch


def _cfg(relay_port: int = 0) -> Any:
    return types.SimpleNamespace(credentials=types.SimpleNamespace(relay_port=relay_port))


def test_published_live_relay_port_honors_install_dir_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.delenv("AGENT_BRIDGE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("AGENT_BRIDGE_INSTALL_DIR", str(tmp_path))
    (tmp_path / "relay-port").write_text("54321", encoding="utf-8")

    assert relay_ensure.published_live_relay_port() == 54321
    assert relay_launch._published_live_relay_port() == 54321


def test_published_live_relay_port_discovers_same_cell_and_sibling_app_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.delenv("AGENT_BRIDGE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_INSTALL_DIR", raising=False)
    monkeypatch.setenv("AGENT_HOME", str(tmp_path / "empty-home"))

    # Sibling application-footprint root (<root>/apps/agent-codespaces -> <root>/apps/agent-bridge)
    apps = tmp_path / "apps"
    cs_app = apps / "agent-codespaces"
    bridge_app = apps / "agent-bridge"
    cs_app.mkdir(parents=True)
    bridge_app.mkdir(parents=True)
    (bridge_app / "relay-port").write_text("55101", encoding="utf-8")
    monkeypatch.setenv("AGENT_CODESPACES_HOME", str(cs_app))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)

    assert relay_ensure.published_live_relay_port() == 55101

    # Same-cell COPILOT_EXTENSIONS_CONTEXT takes priority over sibling app root.
    cell = tmp_path / "cell"
    cell_bridge = cell / "plugins" / "agent-bridge"
    cell_bridge.mkdir(parents=True)
    (cell_bridge / "relay-port").write_text("55202", encoding="utf-8")
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(cell / "receipt.json"))
    monkeypatch.setattr(
        "agent_codespaces.worktrees.validate_context",
        lambda: {"cellRoot": str(cell), "pluginRoot": str(cell / "plugins" / "agent-codespaces")},
    )
    monkeypatch.setattr(relay_launch, "relay_listening", lambda port: port == 55202)

    assert relay_ensure.published_live_relay_port() == 55202


def test_published_live_relay_port_prefers_listening_footprint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.delenv("AGENT_BRIDGE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_INSTALL_DIR", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)

    apps = tmp_path / "apps"
    cs_app = apps / "agent-codespaces"
    bridge_app = apps / "agent-bridge"
    legacy_home = tmp_path / "home"
    legacy_bridge = legacy_home / ".agent-bridge"
    for d in (cs_app, bridge_app, legacy_bridge):
        d.mkdir(parents=True)
    (bridge_app / "relay-port").write_text("51111", encoding="utf-8")
    (legacy_bridge / "relay-port").write_text("52222", encoding="utf-8")
    monkeypatch.setenv("AGENT_CODESPACES_HOME", str(cs_app))
    monkeypatch.setenv("AGENT_HOME", str(legacy_home))

    # Open a real loopback listener on one of the two ports.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        live_port = sock.getsockname()[1]
        (legacy_bridge / "relay-port").write_text(str(live_port), encoding="utf-8")
        assert relay_ensure.published_live_relay_port() == live_port


def test_ensure_bridge_credential_relay_fast_paths_when_listening(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    (tmp_path / "relay-port").write_text("56123", encoding="utf-8")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not spawn when already listening")),
    )

    port, live = relay_ensure.ensure_bridge_credential_relay(
        _cfg(0), listening_fn=lambda p: p == 56123,
    )
    assert (port, live) == (56123, True)


def test_prepare_ssh_relay_port_auto_ensures_dead_bridge_and_discovers_ephemeral_port(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("AGENT_BRIDGE_NO_ENSURE", raising=False)
    monkeypatch.delenv("AGENT_CODESPACES_NO_BRIDGE_ENSURE", raising=False)

    invoked: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> Any:
        invoked.append(list(argv))
        (tmp_path / "relay-port").write_text("57890", encoding="utf-8")
        return types.SimpleNamespace(returncode=0, stdout="[OK]", stderr="")

    monkeypatch.setattr(relay_ensure, "_bridge_cli_command", lambda: (["agent-bridge"], {}))
    monkeypatch.setattr(subprocess, "run", fake_run)

    notes: list[tuple[Any, ...]] = []
    port = relay_ensure.prepare_ssh_relay_port(
        _cfg(0),
        "cs-demo",
        no_relay=False,
        effective_port_fn=relay_launch.effective_relay_port,
        listening_fn=lambda p: p == 57890,
        warn_fn=relay_launch.warn_if_relay_unavailable,
        telemetry_note=lambda *a: notes.append(a),
    )

    assert invoked == [["agent-bridge", "service", "start"]]
    assert port == 57890
    assert notes == []
    assert capsys.readouterr().err == ""


def test_prepare_ssh_relay_port_warns_without_hardcoded_9857_when_dynamic_ensure_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_BRIDGE_NO_ENSURE", "1")

    notes: list[tuple[Any, ...]] = []
    port = relay_ensure.prepare_ssh_relay_port(
        _cfg(0),
        "cs-demo",
        no_relay=False,
        effective_port_fn=relay_launch.effective_relay_port,
        listening_fn=lambda _p: False,
        warn_fn=relay_launch.warn_if_relay_unavailable,
        telemetry_note=lambda *a: notes.append(a),
    )

    assert port == relay_launch.LEGACY_RELAY_PORT
    assert notes == [("credential_relay", "failure", "relay_not_listening")]
    err = capsys.readouterr().err
    assert "no live relay port published by agent-bridge" in err
    assert "127.0.0.1:9857" not in err


def test_prepare_ssh_relay_port_reports_explicit_pinned_port_when_ensure_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_BRIDGE_NO_ENSURE", "1")

    port = relay_ensure.prepare_ssh_relay_port(
        _cfg(9600),
        "cs-demo",
        no_relay=False,
        effective_port_fn=relay_launch.effective_relay_port,
        listening_fn=lambda _p: False,
        warn_fn=relay_launch.warn_if_relay_unavailable,
        telemetry_note=lambda *_a: None,
    )

    assert port == 9600
    err = capsys.readouterr().err
    assert "127.0.0.1:9600" in err


def test_owner_liveness_round_trips_active_relay_ports(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(owner, "OWNER_FILE", tmp_path / "connection-owner.json")
    monkeypatch.setattr(owner, "_LOCK_FILE", tmp_path / "connection-owner.lock")
    monkeypatch.setattr(owner, "LIVE_FILE", tmp_path / "connection-owner.live.json")
    monkeypatch.setattr(owner, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(owner, "ensure_runtime_dir", lambda: None)

    owner._write_liveness(
        15.0,
        active={"cs-a"},
        active_relay_ports={"cs-a": 54123},
        state="active",
    )

    live = owner.read_liveness()
    assert live is not None
    assert live.active_relay_ports == {"cs-a": 54123}
    assert owner.owner_relay_port("cs-a") == 54123
    assert owner.owner_relay_port("cs-other") is None


def test_connection_owner_ensure_reestablishes_when_host_relay_port_drifts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(owner, "OWNER_FILE", tmp_path / "connection-owner.json")
    monkeypatch.setattr(owner, "_LOCK_FILE", tmp_path / "connection-owner.lock")
    monkeypatch.setattr(owner, "LIVE_FILE", tmp_path / "connection-owner.live.json")
    monkeypatch.setattr(owner, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(owner, "ensure_runtime_dir", lambda: None)

    current_host_port = {"port": 51001}

    class _FakeChannel:
        def __init__(self) -> None:
            self._relay_port = 51001
            self._established_host_port: int | None = None
            self.alive = False
            self.starts = 0
            self.stops = 0

        @property
        def is_alive(self) -> bool:
            return self.alive

        def _resolve_host_port(self) -> int:
            return current_host_port["port"]

        async def start(self) -> None:
            self.starts += 1
            self.alive = True
            self._established_host_port = self._resolve_host_port()

        async def stop(self) -> None:
            self.stops += 1
            self.alive = False

    channel = _FakeChannel()
    co = owner.ConnectionOwner(lambda _cs: channel)
    owner.hold("cs-drift", "t1")

    asyncio.run(co.ensure("cs-drift"))
    assert channel.starts == 1
    assert channel.stops == 0
    assert channel._established_host_port == 51001
    assert co.active_relay_ports() == {"cs-drift": 51001}

    # No drift -> no restart.
    asyncio.run(co.ensure("cs-drift"))
    assert channel.starts == 1
    assert channel.stops == 0

    # agent-bridge restarts on a new dynamic ephemeral port -> immediate re-establish.
    current_host_port["port"] = 52002
    asyncio.run(co.ensure("cs-drift"))
    assert channel.stops == 1
    assert channel.starts == 2
    assert channel._established_host_port == 52002
    assert co.active_relay_ports() == {"cs-drift": 51001}


def test_explicit_context_stays_bound_to_same_cell_bridge_over_listening_legacy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.delenv("AGENT_BRIDGE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_INSTALL_DIR", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_NO_ENSURE", raising=False)
    monkeypatch.delenv("AGENT_CODESPACES_NO_BRIDGE_ENSURE", raising=False)

    legacy_home = tmp_path / "home"
    legacy_bridge = legacy_home / ".agent-bridge"
    legacy_bridge.mkdir(parents=True)
    cell = tmp_path / "cell"
    cell_bridge = cell / "plugins" / "agent-bridge"
    cell_bridge.mkdir(parents=True)
    monkeypatch.setenv("AGENT_HOME", str(legacy_home))
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(cell / "receipt.json"))
    monkeypatch.setattr(
        "agent_codespaces.worktrees.validate_context",
        lambda: {"cellRoot": str(cell), "pluginRoot": str(cell / "plugins" / "agent-codespaces")},
    )

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        legacy_port = sock.getsockname()[1]
        (legacy_bridge / "relay-port").write_text(str(legacy_port), encoding="utf-8")

        # Same-cell Bridge is stopped (no relay-port); must NOT pick up legacy Bridge.
        assert relay_ensure.bridge_config_dirs() == [cell_bridge]
        assert relay_ensure.published_live_relay_port() is None

        invoked: list[list[str]] = []

        def fake_run(argv: list[str], **_kwargs: Any) -> Any:
            invoked.append(list(argv))
            (cell_bridge / "relay-port").write_text("58123", encoding="utf-8")
            return types.SimpleNamespace(returncode=0, stdout="[OK]", stderr="")

        monkeypatch.setattr(subprocess, "run", fake_run)
        port, live = relay_ensure.ensure_bridge_credential_relay(
            _cfg(0), listening_fn=lambda p: p == 58123,
        )
        assert port == 58123
        assert live is True
        assert len(invoked) == 1
        assert invoked[0][-2:] == ["service", "start"]


def test_explicit_context_refuses_conflicting_bridge_override_launch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    cell = tmp_path / "cell"
    cell_bridge = cell / "plugins" / "agent-bridge"
    other_bridge = tmp_path / "other-bridge"
    cell_bridge.mkdir(parents=True)
    other_bridge.mkdir(parents=True)

    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(cell / "receipt.json"))
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(other_bridge))
    monkeypatch.delenv("AGENT_BRIDGE_NO_ENSURE", raising=False)
    monkeypatch.delenv("AGENT_CODESPACES_NO_BRIDGE_ENSURE", raising=False)
    monkeypatch.setattr(
        "agent_codespaces.worktrees.validate_context",
        lambda: {"cellRoot": str(cell), "pluginRoot": str(cell / "plugins" / "agent-codespaces")},
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("conflicting override must not launch same-cell peer")),
    )

    assert relay_ensure._bridge_cli_command() is None
    port, live = relay_ensure.ensure_bridge_credential_relay(
        _cfg(0), poll_after=0.0, listening_fn=lambda _p: False,
    )
    assert (port, live) == (None, False)


def test_bridge_cli_command_prefers_root_local_interpreter_over_mismatched_path_shim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import os

    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    selected = tmp_path / "selected-bridge"
    rel = Path("Scripts") / "python.exe" if os.name == "nt" else Path("bin") / "python"
    slot_py = selected / "versions" / "1.0.0" / ".venv" / rel
    slot_py.parent.mkdir(parents=True)
    slot_py.write_text("", encoding="utf-8")
    (selected / "current-version").write_text("1.0.0\n", encoding="utf-8")

    # Point override at /elevated under selected; discovery & child env normalize to parent.
    elevated = selected / "elevated"
    elevated.mkdir()
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(elevated))
    monkeypatch.delenv("AGENT_BRIDGE_INSTALL_DIR", raising=False)

    # Even if PATH contains a shim pointing elsewhere, the selected root's interpreter wins.
    other_bin = tmp_path / "bin"
    other_bin.mkdir()
    shim = other_bin / ("agent-bridge.ps1" if os.name == "nt" else "agent-bridge")
    shim.write_text('$_root = "/somewhere/else"\n_root="/somewhere/else"\n', encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda name: str(shim) if name == "agent-bridge" else None)

    resolved = relay_ensure._bridge_cli_command()
    assert resolved is not None
    prefix, env = resolved
    assert prefix == [str(slot_py), "-I", "-m", "agent_bridge"]
    assert Path(env["AGENT_BRIDGE_CONFIG_DIR"]) == selected
    assert Path(env["AGENT_BRIDGE_INSTALL_DIR"]) == selected


def test_direct_python_launch_isolates_from_checkout_local_agent_bridge_shadow(
    tmp_path: Path,
) -> None:
    """``-I`` prevents a checkout-local ``agent_bridge.py`` in cwd from shadowing."""
    import sys

    (tmp_path / "agent_bridge.py").write_text(
        "raise SystemExit(42)\n", encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-I", "-m", "agent_bridge"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode != 42


def test_shim_pinned_root_parses_shell_escaped_install_sh_formats(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    selected = tmp_path / "selected-bridge"
    selected.mkdir()
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(selected))
    monkeypatch.delenv("AGENT_BRIDGE_INSTALL_DIR", raising=False)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    # Unquoted bash printf %q format emitted by install.sh
    unquoted = bin_dir / "agent-bridge-unquoted"
    unquoted.write_text("#!/usr/bin/env bash\n_root=/other/install/.agent-bridge\n", encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda name: str(unquoted) if name == "agent-bridge" else None)
    assert relay_ensure._bridge_cli_command() is None

    # Backslash-escaped space format emitted by bash printf %q
    escaped = bin_dir / "agent-bridge-escaped"
    escaped.write_text("#!/usr/bin/env bash\n_root=/other/my\\ dir/.agent-bridge\n", encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda name: str(escaped) if name == "agent-bridge" else None)
    assert relay_ensure._bridge_cli_command() is None

    # Unresolvable dynamic root assignment fails closed
    dynamic = bin_dir / "agent-bridge-dynamic"
    dynamic.write_text("#!/usr/bin/env bash\n_root=$OTHER_VAR/.agent-bridge\n", encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda name: str(dynamic) if name == "agent-bridge" else None)
    assert relay_ensure._bridge_cli_command() is None

    # Matching unquoted POSIX root is accepted
    matching = bin_dir / "agent-bridge-matching"
    matching.write_text(f"#!/usr/bin/env bash\n_root={selected.as_posix()}\n", encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda name: str(matching) if name == "agent-bridge" else None)
    resolved = relay_ensure._bridge_cli_command()
    assert resolved is not None
    assert resolved[0] == [str(matching)]

    # Windows .cmd wrapper delegating to a sibling .ps1 shim pointing elsewhere is rejected
    cmd_wrapper = bin_dir / "agent-bridge.cmd"
    ps1_target = bin_dir / "agent-bridge.ps1"
    cmd_wrapper.write_text('@echo off\npowershell -File "%~dp0agent-bridge.ps1" %*\n', encoding="utf-8")
    ps1_target.write_text("$_root = 'C:\\other\\bridge-root'\n", encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda name: str(cmd_wrapper) if name == "agent-bridge" else None)
    assert relay_ensure._bridge_cli_command() is None


def test_ensure_async_cancellation_terminates_wrapper_and_child_tree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Cancelling async ensure kills both wrapper and its non-detached child."""
    import os
    import sys
    import time

    child_pid_file = tmp_path / "child.pid"
    wrapper_code = (
        "import subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(child_pid_file)!r}, 'w', encoding='utf-8').write(str(p.pid))\n"
        "p.wait()\n"
    )
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("AGENT_BRIDGE_NO_ENSURE", raising=False)
    monkeypatch.delenv("AGENT_CODESPACES_NO_BRIDGE_ENSURE", raising=False)
    monkeypatch.setattr(
        relay_ensure,
        "_bridge_cli_command",
        lambda: ([sys.executable, "-c", wrapper_code], dict(os.environ)),
    )

    async def run_and_cancel() -> None:
        task = asyncio.create_task(
            relay_ensure.ensure_bridge_credential_relay_async(
                _cfg(0), timeout=30.0, poll_after=0.0, listening_fn=lambda _p: False,
            )
        )
        deadline = time.monotonic() + 10.0
        while not child_pid_file.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert child_pid_file.exists(), "wrapper never spawned child"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run_and_cancel())
    child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())

    def _pid_running(pid: int) -> bool:
        if sys.platform == "win32":
            import ctypes

            kernel32 = getattr(ctypes, "windll").kernel32
            handle = kernel32.OpenProcess(0x00100000, False, pid)
            if not handle:
                return False
            try:
                return bool(kernel32.WaitForSingleObject(handle, 0) == 0x102)
            finally:
                kernel32.CloseHandle(handle)
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    deadline = time.monotonic() + 5.0
    while _pid_running(child_pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _pid_running(child_pid), f"child pid {child_pid} survived cancellation"


def test_bridge_cli_command_refuses_mismatched_path_shim_and_normalizes_elevated_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import os

    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    selected = tmp_path / "selected-bridge"
    elevated = selected / "elevated"
    elevated.mkdir(parents=True)
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(elevated))
    monkeypatch.delenv("AGENT_BRIDGE_INSTALL_DIR", raising=False)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    mismatched = bin_dir / ("agent-bridge.ps1" if os.name == "nt" else "agent-bridge")
    mismatched.write_text('_root="/different/bridge/root"\n', encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda name: str(mismatched) if name == "agent-bridge" else None)

    assert relay_ensure._bridge_cli_command() is None

    # An environment-preserving entrypoint (no hardcoded root) gets normalized parent overrides.
    generic = bin_dir / "agent-bridge-generic"
    generic.write_text("#!/bin/sh\nexec python -m agent_bridge \"$@\"\n", encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda name: str(generic) if name == "agent-bridge" else None)

    resolved = relay_ensure._bridge_cli_command()
    assert resolved is not None
    prefix, env = resolved
    assert prefix == [str(generic)]
    assert Path(env["AGENT_BRIDGE_CONFIG_DIR"]) == selected
    assert Path(env["AGENT_BRIDGE_INSTALL_DIR"]) == selected


def test_build_relay_launch_env_checks_host_relay_port_separately_from_remote_port(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("agent_codespaces.config.load_merged_config", lambda *a, **k: _cfg(0))
    monkeypatch.setattr("agent_codespaces.relay_token.token_for", lambda name, **kw: "tok")
    monkeypatch.setattr("agent_codespaces.gh_account.fast_credential_account_for_codespace", lambda name: None)

    checked: list[int] = []

    def fake_listening(port: int, timeout: float = 0.5) -> bool:
        checked.append(port)
        return port == 52222

    monkeypatch.setattr(relay_launch, "relay_listening", fake_listening)

    prelude, port = relay_launch.build_relay_launch_env(
        "cs-owner", relay_port=51111, host_relay_port=52222,
    )
    assert port == 51111
    assert "export LC_GIT_CREDENTIAL_RELAY=51111;" in prelude
    assert checked == [52222]
    assert capsys.readouterr().err == ""
