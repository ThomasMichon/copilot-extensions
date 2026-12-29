from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from agent_procutil.daemon_broker import WindowsDaemonProcess

LIB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LIB / "src"))


@pytest.fixture(autouse=True)
def portable_windows_api_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    if os.name != "nt":
        monkeypatch.setattr(ctypes, "get_last_error", lambda: 0, raising=False)


@pytest.fixture(autouse=True)
def isolated_instance_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
) -> None:
    """Library fixtures never create records in the host's production registry."""
    monkeypatch.setenv("COPILOT_EXTENSIONS_DAEMON_REGISTRY", str(tmp_path / "instances"))
    monkeypatch.delenv("COPILOT_EXTENSIONS_DAEMON_INSTANCE", raising=False)
    native_launch_modules = {
        "test_native_daemon.py", "test_native_daemon_cleanup.py",
        "test_spawn_daemon_windows_integration.py",
    }
    if Path(request.node.path).name not in native_launch_modules:
        monkeypatch.delenv("COPILOT_EXTENSIONS_DAEMON_TEST_CONTEXT", raising=False)


@pytest.fixture
def unmanaged_daemon_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_procutil import linux_daemon_scope

    monkeypatch.setattr(linux_daemon_scope, "caller_unit", lambda: None)


@pytest.fixture(autouse=True)
def isolate_legacy_mock_daemon_caller(request: pytest.FixtureRequest) -> None:
    # Legacy application Popen doubles do not model the supervisor's systemd probe.
    fixtures = request.fixturenames
    if "fake_popen" in fixtures and "unmanaged_daemon_caller" not in fixtures:
        request.getfixturevalue("unmanaged_daemon_caller")


@pytest.fixture
def declared_mock_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
    unmanaged_daemon_caller: None,
) -> None:
    """Fake executables declare fixture provenance rather than exercising lookup."""
    import agent_procutil as pu
    from agent_procutil import _daemon_instance_store as store
    from agent_procutil.daemon_instances import DaemonInstanceSpec

    original = pu.spawn_daemon

    def launch(*args: Any, **kwargs: Any) -> subprocess.Popen[Any] | WindowsDaemonProcess:
        if "instance" not in kwargs:
            kwargs["instance"] = DaemonInstanceSpec(
                "mock-daemon", tmp_path, Path(request.node.path).resolve(),
            )
        return original(*args, **kwargs)
    monkeypatch.setattr(pu, "spawn_daemon", launch)
    monkeypatch.setattr(pu, "_resume_suspended_process", lambda pid: True)
    monkeypatch.setattr(store, "bind_process", lambda *_a, **_kw: None)
