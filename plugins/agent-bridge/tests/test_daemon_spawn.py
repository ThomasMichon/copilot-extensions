"""Bridge daemons launch through the shared ``spawn_daemon`` primitive.

Both the service (``_spawn_detached_argv``) and a deploy's passive generation
start through ``_launch_bridge_daemon``: rooted at the absolute install dir,
stdout in ``agent-bridge.log`` and stderr in ``agent-bridge-err.log``, with a
hidden console for console-subsystem descendants and Job breakaway.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from typing import Any
from unittest.mock import Mock

import pytest

from agent_bridge import __main__ as main, service_process_cli
from agent_bridge.install_paths import CONFIG_DIR_ENV, INSTALL_DIR_ENV


@pytest.fixture()
def recorded_spawn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> list[tuple[list[str], dict[str, Any]]]:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def spawn(argv: list[str], **kwargs: Any) -> Mock:
        calls.append((list(argv), kwargs))
        return Mock(pid=4242)

    monkeypatch.setattr(main, "_INSTALL_DIR", str(tmp_path))
    monkeypatch.setattr(main, "spawn_daemon", spawn)
    monkeypatch.delenv(INSTALL_DIR_ENV, raising=False)
    monkeypatch.delenv(CONFIG_DIR_ENV, raising=False)
    return calls


def test_service_launch_uses_spawn_daemon_with_split_logs(
    recorded_spawn: list[tuple[list[str], dict[str, Any]]], tmp_path: Path,
) -> None:
    service_process_cli._spawn_detached_argv(["py", "-m", "agent_bridge", "start"])

    (argv, kwargs), = recorded_spawn
    assert argv == ["py", "-m", "agent_bridge", "start"]
    assert kwargs["cwd"] == str(tmp_path)
    assert kwargs["log_path"] == os.path.join(str(tmp_path), "agent-bridge.log")
    assert kwargs["stderr_log_path"] == os.path.join(str(tmp_path), "agent-bridge-err.log")
    assert kwargs["console_children"] is True
    assert kwargs.get("breakaway", True) is True
    assert kwargs["env_overrides"] == {}


def test_passive_generation_uses_the_same_launch(
    recorded_spawn: list[tuple[list[str], dict[str, Any]]], tmp_path: Path,
) -> None:
    handle = service_process_cli._launch_bridge_daemon(
        ["py", "-m", "agent_bridge", "start", "--passive"],
        display="agent-bridge passive generation",
        contained_last_resort=False,
    )

    assert handle.pid == 4242
    (_, kwargs), = recorded_spawn
    assert kwargs["cwd"] == str(tmp_path)
    assert kwargs["stderr_log_path"].endswith("agent-bridge-err.log")


def test_relative_install_root_is_anchored(
    recorded_spawn: list[tuple[list[str], dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "rel").mkdir()
    monkeypatch.setattr(main, "_INSTALL_DIR", "rel")
    monkeypatch.setenv(INSTALL_DIR_ENV, "rel")
    monkeypatch.setenv(CONFIG_DIR_ENV, os.path.join("rel", "elevated"))

    service_process_cli._spawn_detached_argv(["py"])

    (_, kwargs), = recorded_spawn
    root = str(tmp_path / "rel")
    assert kwargs["cwd"] == root
    assert kwargs["log_path"] == os.path.join(root, "agent-bridge.log")
    assert kwargs["env_overrides"] == {
        INSTALL_DIR_ENV: root,
        CONFIG_DIR_ENV: os.path.join(root, "elevated"),
    }


def test_missing_install_root_is_created(
    recorded_spawn: list[tuple[list[str], dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    root = tmp_path / "fresh"
    monkeypatch.setattr(main, "_INSTALL_DIR", str(root))
    service_process_cli._spawn_detached_argv(["py"])
    assert root.is_dir()


def test_real_launch_splits_logs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """End to end through the real primitive (with a recording Popen)."""
    seen: list[dict[str, Any]] = []

    def popen(argv: list[str], **kwargs: Any) -> Mock:
        seen.append(kwargs)
        return Mock(pid=1)

    monkeypatch.setattr(main, "_INSTALL_DIR", str(tmp_path))
    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.delenv("COPILOT_EXTENSIONS_TEST_CONTAINED", raising=False)
    monkeypatch.delenv(INSTALL_DIR_ENV, raising=False)
    monkeypatch.delenv(CONFIG_DIR_ENV, raising=False)

    service_process_cli._spawn_detached_argv(["py", "-m", "agent_bridge", "start"])

    (kwargs,) = seen
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"].name == str(tmp_path / "agent-bridge.log")
    assert kwargs["stderr"].name == str(tmp_path / "agent-bridge-err.log")
    assert kwargs["cwd"] == str(tmp_path)
    for name in ("agent-bridge.log", "agent-bridge-err.log"):
        assert "display=agent-bridge service" in (tmp_path / name).read_text(encoding="utf-8")


def test_real_launch_strips_update_driver_witness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """A bridge daemon started during an update must not inherit UPDATE_DRIVER_WITNESS."""
    from agent_procutil import _daemon_instance_store as store, daemon_broker

    seen: list[dict[str, Any]] = []

    def popen(argv: list[str], **kwargs: Any) -> Mock:
        seen.append(kwargs)
        return Mock(pid=2)

    monkeypatch.setattr(main, "_INSTALL_DIR", str(tmp_path))
    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(daemon_broker, "caller_in_job", lambda: False)
    monkeypatch.setattr(store, "bind_process", lambda *_a, **_kw: None)
    monkeypatch.setenv("COPILOT_EXTENSIONS_DAEMON_REGISTRY", str(tmp_path / "instances"))
    monkeypatch.delenv("COPILOT_EXTENSIONS_DAEMON_TEST_CONTEXT", raising=False)
    monkeypatch.setenv("COPILOT_EXTENSIONS_TEST_CONTAINED", "1")
    monkeypatch.setenv("UPDATE_DRIVER_WITNESS", '{"version":1,"request_id":"req-123"}')
    monkeypatch.delenv(INSTALL_DIR_ENV, raising=False)
    monkeypatch.delenv(CONFIG_DIR_ENV, raising=False)

    service_process_cli._launch_bridge_daemon(
        [sys.executable, "-m", "agent_bridge", "start"],
        display="agent-bridge selected source generation",
        contained_last_resort=False,
    )

    (kwargs,) = seen
    assert not any(key.upper() == "UPDATE_DRIVER_WITNESS" for key in kwargs["env"])
