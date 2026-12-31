"""Prepared-only admission at the hosted server interpreter boundary."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest
from agent_procutil import SyncProcessLaunchError
from agent_procutil.owned_process import OutputLimitExceeded, OwnedCleanupError

from agent_index import __main__ as cli
from agent_index import transport


@pytest.fixture
def selected_server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    python = tmp_path / "server environment" / "python"
    monkeypatch.setattr(cli, "host_runtime_python", lambda: python)
    monkeypatch.setattr(transport, "plan_route", lambda: ("host", None))
    monkeypatch.setattr(transport, "maybe_delegate", lambda *_args: None)
    monkeypatch.setattr(cli, "_validate_cell_start_authority", lambda **_kwargs: None)
    monkeypatch.setattr(
        cli, "serve", lambda *_a, **_kw: pytest.fail("unadmitted server started"),
    )
    return python


def test_handoff_admits_selected_server_once_before_original_spawn(
    selected_server: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    events: list[str] = []
    binding = str(tmp_path / "bound UV")
    monkeypatch.setenv("AGENT_INDEX_UV", binding)
    monkeypatch.setenv("PYTHONPATH", "foreign imports")
    monkeypatch.setenv("PYTHONHOME", "foreign home")
    monkeypatch.setattr(cli, "install_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "python_cache_args", lambda *_a, **_kw: ["-B"])
    inherited = dict(os.environ)

    def select() -> Path:
        events.append("select")
        return selected_server

    def admit(python: Path, *, uv: str | None = None) -> str:
        assert python == selected_server and uv == binding
        events.append("admit")
        return str(python)

    def spawn(command: list[str], **kwargs: Any) -> Any:
        events.append("spawn")
        assert command == [
            str(selected_server), "-I", "-B", "-X", "utf8", "-m", "agent_index",
            "start", "--host", "127.0.0.1", "--port", "8123", "--passive",
        ]
        assert kwargs["cwd"] == str(tmp_path)
        assert kwargs["env"] == {
            key: value for key, value in inherited.items()
            if key not in {"PYTHONPATH", "PYTHONHOME"}
        }
        assert kwargs.keys() == {"cwd", "env"}
        return SimpleNamespace(wait=lambda: 17)

    monkeypatch.setattr(cli, "host_runtime_python", select)
    monkeypatch.setattr(cli, "resolve_runtime_python", admit)
    monkeypatch.setattr(subprocess, "Popen", spawn)
    assert cli._dispatch_to_server_venv(
        argparse.Namespace(host="127.0.0.1", port=8123, passive=True), "start",
    ) == 17
    assert events == ["select", "admit", "spawn"]
    assert dict(os.environ) == inherited


def test_complete_current_runtime_needs_no_admission_or_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        cli, "host_runtime_python", lambda: Path(os.path.abspath(sys.executable)),
    )
    monkeypatch.setattr(
        cli, "resolve_runtime_python", lambda *_a, **_kw: pytest.fail("unneeded lookup"),
    )
    monkeypatch.setattr(
        subprocess, "Popen", lambda *_a, **_kw: pytest.fail("unneeded child"),
    )
    assert cli._dispatch_to_server_venv(argparse.Namespace(), "start") is None


@pytest.mark.parametrize("command", ["start", "__cell-start", "search"])
@pytest.mark.parametrize(
    "failure", ["missing", "different", "deadline", "output", "decode", "os", "native-launch"],
)
def test_hosted_commands_report_admission_refusal_without_spawn_or_retry(
    selected_server: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], command: str, failure: str,
) -> None:
    errors = {
        "missing": FileNotFoundError("UV is unavailable; use explicit installation management."),
        "different": RuntimeError("different selected runtime; use explicit installation management."),
        "deadline": subprocess.TimeoutExpired("uv", 10),
        "output": OutputLimitExceeded("stdout", 65536),
        "decode": UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid"),
        "os": OSError(8, "invalid executable"),
        "native-launch": SyncProcessLaunchError(OSError(13, "execution refused")),
    }
    attempts: list[Path] = []

    def refuse(python: Path, **_kwargs: Any) -> str:
        attempts.append(python)
        raise errors[failure]

    monkeypatch.setattr(cli, "resolve_runtime_python", refuse)
    monkeypatch.setattr(
        subprocess, "Popen", lambda *_a, **_kw: pytest.fail("unadmitted child"),
    )
    args = [command, "needle"] if command == "search" else [command]
    assert cli.main(args) == 1
    diagnostic = json.loads(capsys.readouterr().out)
    assert "explicit installation management" in diagnostic["error"]
    assert diagnostic["hits"] == []
    assert attempts == [selected_server]


@pytest.mark.parametrize("command", ["start", "__cell-start", "search"])
def test_unconfirmed_lookup_cleanup_propagates_original_custody(
    selected_server: Path, monkeypatch: pytest.MonkeyPatch, command: str,
) -> None:
    process = SimpleNamespace(pid=123, returncode=None)
    job = object()
    resource = object()
    original = OwnedCleanupError(
        process, job, cleanup_resources=(("test", resource),), phase="test",
    )
    attempts: list[Path] = []

    def refuse(python: Path, **_kwargs: Any) -> str:
        attempts.append(python)
        raise original

    monkeypatch.setattr(cli, "resolve_runtime_python", refuse)
    monkeypatch.setattr(
        subprocess, "Popen", lambda *_a, **_kw: pytest.fail("unadmitted child"),
    )
    args = [command, "needle"] if command == "search" else [command]
    with pytest.raises(OwnedCleanupError) as caught:
        cli.main(args)
    assert caught.value is original
    assert original.process is process and original.job is job
    assert original.cleanup_resources == (("test", resource),)
    assert attempts == [selected_server]


def test_handoff_does_not_hide_programming_errors(
    selected_server: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> str:
        raise TypeError("invalid application call")

    monkeypatch.setattr(cli, "resolve_runtime_python", broken)
    with pytest.raises(TypeError, match="invalid application call"):
        cli._dispatch_to_server_venv(argparse.Namespace(), "start")


def test_stop_without_client_url_keeps_normal_not_running_result(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "client_url", lambda: None)
    monkeypatch.setattr(cli, "_routing_endpoint", lambda **_kw: None)
    monkeypatch.setattr(cli, "discovered_endpoint", lambda: None)
    assert cli.cmd_stop(argparse.Namespace()) == 0
    assert json.loads(capsys.readouterr().out) == {"stopped": False, "reason": "not-running"}


def test_cmd_stop_falls_back_to_live_routed_endpoint_when_role_is_unconfigured(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """E28: stop succeeds outside an opted-in repo when a local ZDD daemon is listening."""
    routed = SimpleNamespace(base_url="http://127.0.0.1:45678", pid=4242)
    shutdown_calls: list[str] = []
    alive = {"4242": True}

    class FakeClient:
        def shutdown(self) -> None:
            shutdown_calls.append("shutdown")
            alive["4242"] = False

    monkeypatch.setattr(cli, "client_url", lambda: None)
    monkeypatch.setattr(cli, "_routing_endpoint", lambda *, verify_listener=False: routed)
    monkeypatch.setattr(
        cli, "_owned_service_client",
        lambda url, **_kw: (
            ({"pid": 4242}, FakeClient()) if url == routed.base_url else pytest.fail(url)
        ),
    )
    monkeypatch.setattr(cli, "_pid_exists", lambda pid: alive.get(str(pid), False))

    assert cli.cmd_stop(argparse.Namespace()) == 0
    assert shutdown_calls == ["shutdown"]
    assert json.loads(capsys.readouterr().out) == {"stopped": True, "pid": 4242}


def test_cmd_stop_ignores_stale_routed_endpoint_when_listener_is_dead(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    stale = SimpleNamespace(base_url="http://127.0.0.1:45679", pid=4243)
    monkeypatch.setattr(cli, "client_url", lambda: None)
    monkeypatch.setattr(
        cli, "_routing_endpoint",
        lambda *, verify_listener=False: None if verify_listener else stale,
    )
    monkeypatch.setattr(cli, "discovered_endpoint", lambda: None)
    assert cli.cmd_stop(argparse.Namespace()) == 0
    assert json.loads(capsys.readouterr().out) == {"stopped": False, "reason": "not-running"}


def test_cmd_deploy_spawn_passive_strips_maintenance_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """E28: detached daemon spawned on restart never inherits the maintenance token."""
    from zdd import breadcrumb
    from zdd import cutover as zdd_cutover

    monkeypatch.setenv("COPILOT_EXTENSIONS_MAINTENANCE_TOKEN", "secret-token-" + "x" * 32)
    monkeypatch.setattr(cli, "install_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "routing_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "host_runtime_python", lambda: Path(sys.executable))
    monkeypatch.setattr(cli, "resolve_runtime_python", lambda p, **_kw: str(p))
    monkeypatch.setattr(cli, "python_cache_args", lambda *_a, **_kw: ["-B"])
    monkeypatch.setattr(cli, "_routing_endpoint", lambda **_kw: None)
    monkeypatch.setattr(
        breadcrumb, "recover_stale_cutover",
        lambda *_a, **_kw: {"recovered": False, "action": "none", "detail": ""},
    )
    captured_env: dict[str, str] = {}

    def fake_spawn_daemon(cmd: list[str], **kwargs: Any) -> Any:
        captured_env.update(kwargs["env"])
        return SimpleNamespace(pid=9999)

    monkeypatch.setattr(cli, "spawn_daemon", fake_spawn_daemon)

    class StubOrchestrator:
        def __init__(self, *_a: Any, spawn_passive: Any, **_kw: Any) -> None:
            self._spawn_passive = spawn_passive

        def run(self, **_kw: Any) -> Any:
            self._spawn_passive(45680)
            return SimpleNamespace(
                ok=False, rolled_back=False, error="stub-stop", steps=[], new_port=None,
                to_dict=lambda: {"ok": False},
            )

    monkeypatch.setattr(zdd_cutover, "CutoverOrchestrator", StubOrchestrator)
    cli.cmd_deploy(argparse.Namespace(
        health_timeout=5.0, drain_timeout=5.0, force=False, recover=False, json=True,
    ))
    assert captured_env
    assert "COPILOT_EXTENSIONS_MAINTENANCE_TOKEN" not in captured_env


def test_cmd_stop_during_maintenance_targets_local_active_json_not_remote_client_url(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """E28: maintenance stop on a role=client machine drains only its local daemon, never remote."""
    routed = SimpleNamespace(base_url="http://127.0.0.1:45681", pid=5252)
    alive = {"5252": True}
    seen_urls: list[str] = []

    class FakeClient:
        def shutdown(self) -> None:
            alive["5252"] = False

    def fake_owned(url: str, **_kw: Any) -> tuple[dict[str, int], FakeClient]:
        seen_urls.append(url)
        return {"pid": 5252}, FakeClient()

    monkeypatch.setenv("COPILOT_EXTENSIONS_MAINTENANCE_TOKEN", "e" * 32)
    monkeypatch.setattr(cli, "client_url", lambda: "http://remote-indexer.example:49999")
    monkeypatch.setattr(cli, "_routing_endpoint", lambda *, verify_listener=False: routed)
    monkeypatch.setattr(cli, "_owned_service_client", fake_owned)
    monkeypatch.setattr(cli, "_pid_exists", lambda pid: alive.get(str(pid), False))

    assert cli.cmd_stop(argparse.Namespace()) == 0
    assert seen_urls == ["http://127.0.0.1:45681"]
    assert json.loads(capsys.readouterr().out) == {"stopped": True, "pid": 5252}

