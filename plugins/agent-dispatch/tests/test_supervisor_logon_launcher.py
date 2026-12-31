"""Execute the installer's embedded Python without starting a service."""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Callable, cast

import pytest


INSTALLER = Path(__file__).resolve().parents[1] / "scripts" / "install.ps1"


def _bootstrap() -> str:
    source = INSTALLER.read_text(encoding="utf-8-sig")
    start = source.index("function Start-DispatchDetachedLogonLauncher {")
    body = source[start:source.index("\nfunction ", start + 1)]
    return body.split("$spawn = @'\n", 1)[1].split("\n'@", 1)[0]


def _fixture(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    marker: bool = True,
    payload: dict[str, Any] | None = None,
    returncode: int = 0,
    launch_mode: str = "launch",
    pending_supported: bool = True,
) -> tuple[
    Path, list[str], dict[str, Any],
    list[tuple[Any, ...]], list[tuple[Any, ...]], list[tuple[Any, ...]],
]:
    runtime = tmp_path / "runtime with spaces"
    runtime.mkdir()
    launcher = runtime / "supervise-service.ps1"
    launcher.write_text("# agent-dispatch-supervisor-launch-v1\n" if marker else "# legacy\n")
    profile = runtime / "profile's environment.env"
    profile.write_text("AGENT_DISPATCH_SUPERVISE_LABELS=fixture\n")
    command = ["powershell.exe", "-NoProfile", "-File", str(launcher),
               "-EnvFile", str(profile)]
    description = {"version": 1, "executable": sys.executable,
                   "arguments": ["-m", "agent_dispatch", "supervise", "serve", "--legacy-env"],
                   "log_path": str(runtime / "supervise-service.log")}
    if payload is not None:
        description.update(payload)
    calls: list[tuple[Any, ...]] = []
    preflight: list[tuple[Any, ...]] = []
    ensure_calls: list[tuple[Any, ...]] = []
    module = ModuleType("agent_procutil")
    setattr(module, "spawn_daemon", lambda *args, **kwargs: calls.append((args, kwargs)))
    owned = ModuleType("agent_procutil.owned_process")
    def describe(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        preflight.append((argv, kwargs))
        return SimpleNamespace(returncode=returncode, stderr="fixture description refused",
                               stdout=base64.b64encode(json.dumps(description).encode()).decode("ascii"))
    setattr(owned, "run_caller_owned", describe)
    monkeypatch.setitem(sys.modules, "agent_procutil", module)
    monkeypatch.setitem(sys.modules, "agent_procutil.owned_process", owned)
    dispatch = ModuleType("agent_dispatch")
    setattr(dispatch, "__path__", [])
    lane = ModuleType("agent_dispatch.supervisor_lane_status")
    if pending_supported:
        def ensure_pending(
            root: Path, selected_profile: Path, arguments: list[str], *,
            generation: str, pending_on_timeout: bool = False,
        ) -> dict[str, str]:
            ensure_calls.append((root, selected_profile, arguments, generation, pending_on_timeout))
            return {"status": "first-cycle-pending"}
    else:
        def ensure_legacy(
            root: Path, selected_profile: Path, arguments: list[str], *, generation: str,
        ) -> dict[str, str]:
            ensure_calls.append((root, selected_profile, arguments, generation))
            return {"status": "ready"}
    setattr(lane, "ensure", ensure_pending if pending_supported else ensure_legacy)
    monkeypatch.setitem(sys.modules, "agent_dispatch", dispatch)
    monkeypatch.setitem(sys.modules, "agent_dispatch.supervisor_lane_status", lane)
    monkeypatch.setattr(sys, "argv", ["-c", str(runtime), launch_mode, *command])
    return runtime, command, description, calls, preflight, ensure_calls


def test_logon_launcher_preserves_argv_and_uses_durable_logged_spawn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    runtime, command, description, calls, preflight, _ = _fixture(monkeypatch, tmp_path)
    exec(compile(_bootstrap(), str(INSTALLER), "exec"), {})
    assert preflight == [([*command, "-DescribeLaunch"], {
        "cwd": str(runtime), "timeout": 30, "max_stdout_bytes": 512 * 1024,
        "max_stderr_bytes": 65536,
    })]
    assert calls == [(([sys.executable, "-X", "agent_dispatch_install_dir=" + str(runtime),
                        *description["arguments"]],), {
        "cwd": str(runtime), "log_path": description["log_path"],
        "env_overrides": {"PYTHONUTF8": "1", "AGENT_DISPATCH_INSTALL_DIR": str(runtime)},
        "console_children": True,
    })]


@pytest.mark.parametrize("payload", [
    {"version": True}, {"executable": "python.exe"}, {"arguments": "not argv"},
    {"arguments": [123]}, {"log_path": None}, {"unexpected": 1},
])
def test_logon_launcher_refuses_invalid_description(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, payload: dict[str, Any],
) -> None:
    _, _, _, calls, _, _ = _fixture(monkeypatch, tmp_path, payload=payload)
    with pytest.raises(ValueError, match="Invalid supervisor launch description"):
        exec(compile(_bootstrap(), str(INSTALLER), "exec"), {})
    assert calls == []


@pytest.mark.parametrize("failure", ["legacy", "preflight", "spawn"])
def test_logon_launcher_does_not_hide_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str,
) -> None:
    _, _, _, calls, preflight, _ = _fixture(
        monkeypatch, tmp_path, marker=failure != "legacy",
        returncode=78 if failure == "preflight" else 0,
    )
    error = RuntimeError("fixture daemon lifetime could not be established")
    if failure == "spawn":
        def refuse(*args: Any, **kwargs: Any) -> None:
            raise error
        setattr(sys.modules["agent_procutil"], "spawn_daemon", refuse)
    with pytest.raises((ValueError, RuntimeError)) as caught:
        exec(compile(_bootstrap(), str(INSTALLER), "exec"), {})
    if failure == "spawn":
        assert caught.value is error
    if failure == "preflight":
        assert "fixture description refused" in str(caught.value)
    if failure == "legacy":
        assert preflight == [], "legacy launcher must not be executed"
    assert calls == []


@pytest.mark.parametrize("pending_supported", [False, True])
def test_logon_launcher_supports_selected_runtime_readiness_versions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    pending_supported: bool,
) -> None:
    _, _, _, calls, _, ensure_calls = _fixture(
        monkeypatch, tmp_path, launch_mode="ensure", pending_supported=pending_supported,
    )
    with pytest.raises(SystemExit) as exited:
        exec(compile(_bootstrap(), str(INSTALLER), "exec"), {})
    assert exited.value.code == 0
    assert calls == []
    assert len(ensure_calls) == 1
    if pending_supported:
        assert ensure_calls[0][-1] is True
        captured = capsys.readouterr()
        assert "first cycle is not complete yet" in captured.err
        assert captured.out == ""
    else:
        assert len(ensure_calls[0]) == 4
        assert capsys.readouterr().out == ""


@pytest.mark.parametrize("observation", ["matching", "reused", "lookup-failed"])
def test_native_fixture_rejects_unverified_cleanup_handles(observation: str) -> None:
    from .test_supervisor_logon_lifetime_native import _pin_process

    closed: list[Any] = []
    kernel = SimpleNamespace(
        OpenProcess=lambda *args: "fixture-handle",
        CloseHandle=closed.append,
    )

    def birth(api: Any, handle: Any) -> int:
        assert api is kernel
        assert handle == "fixture-handle"
        if observation == "lookup-failed":
            raise OSError("fixture creation-time lookup failed")
        return 456 if observation == "matching" else 789

    record = {"pid": 123, "birth": 456}
    pin_process = cast(Callable[..., Any], _pin_process)
    if observation == "matching":
        assert pin_process(kernel, record, birth) == "fixture-handle"
        assert closed == []
    else:
        with pytest.raises((AssertionError, OSError)):
            pin_process(kernel, record, birth)
        assert closed == ["fixture-handle"]
