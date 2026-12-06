"""Tests for the durable engine daemon manager (engine/daemon.py) + CLI."""

from __future__ import annotations

import os
import importlib.util
import subprocess
import sys
import time

import pytest
import agent_procutil
import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from agent_index.engine import daemon


@pytest.fixture(autouse=True)
def prepared_runtime_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    """These lifecycle units substitute only managed interpreter admission."""
    monkeypatch.setattr(daemon, "resolve_runtime_python", lambda python, **_kwargs: str(python))


class FakeProc:
    def __init__(self, alive: bool = True, returncode: int | None = None) -> None:
        self.pid = 5150
        self._alive = alive
        self.returncode = returncode

    def poll(self) -> int | None:
        return None if self._alive else self.returncode


# -- path / config resolution -----------------------------------------------


def test_engine_home_default_and_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("AGENT_INDEX_ENGINE_HOME", raising=False)
    assert daemon.engine_home().name == "engine"
    monkeypatch.setenv("AGENT_INDEX_ENGINE_HOME", str(tmp_path))
    assert daemon.engine_home() == tmp_path


@pytest.mark.parametrize("legacy_port", ["", "not-an-integer", "-1", "0", "65536"])
def test_engine_endpoint_defaults_through_empty_or_invalid_legacy_port(
    monkeypatch: pytest.MonkeyPatch, legacy_port: str,
) -> None:
    monkeypatch.setenv("AGENT_INDEX_ENGINE_PORT", "")
    monkeypatch.setenv("AGENT_INDEX_PORT", legacy_port)
    assert daemon.engine_endpoint() == ("127.0.0.1", 8421)


@pytest.mark.parametrize("legacy_port", ["8420", "not-an-integer"])
def test_engine_endpoint_prefers_engine_port_over_legacy_service_port(
    monkeypatch: pytest.MonkeyPatch, legacy_port: str,
) -> None:
    monkeypatch.setenv("AGENT_INDEX_ENGINE_PORT", "19421")
    monkeypatch.setenv("AGENT_INDEX_PORT", legacy_port)
    assert daemon.engine_endpoint() == ("127.0.0.1", 19421)


def test_engine_daemon_import_does_not_evaluate_search_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_INDEX_SEARCH_TIMEOUT_S", "")
    source = Path(__file__).resolve().parents[1] / "src"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(source)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from agent_index.engine.daemon import engine_endpoint; "
            "assert engine_endpoint() == ('127.0.0.1', 8421)",
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(os.name != "nt", reason="actual Windows foreground re-exec contract")
@pytest.mark.parametrize("linked", (False, True))
def test_foreground_parent_home_reaches_real_reservation_before_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: bool) -> None:
    from dataclasses import replace
    from types import SimpleNamespace
    from agent_procutil.daemon_instances import cancel_instance_reservation, reserve_instance

    launch = tmp_path / "launch"
    home = tmp_path / "engine"
    launch.mkdir()
    home.mkdir()
    selected = home
    if linked:
        selected = tmp_path / "linked-engine"
        try:
            selected.symlink_to(home, target_is_directory=True)
        except OSError as error:
            pytest.skip(f"native directory symlink unavailable: {error}")
    python = home / ".venv/Scripts/python.exe"
    python.parent.mkdir(parents=True)
    python.write_bytes(b"private interpreter witness; never executed")
    monkeypatch.chdir(launch)
    monkeypatch.setenv("AGENT_INDEX_ENGINE_HOME", "../" + selected.name)
    reached = []

    def before_model(command: Any, *, instance: Any, **kwargs: Any) -> Any:
        spec = replace(instance, purpose="production", registry_root=tmp_path / "registry")
        receipt = reserve_instance(spec)
        try:
            assert receipt.record_path.is_file()
            assert spec.runtime_root == selected
            assert command[0] == str(selected / ".venv/Scripts/python.exe")
            reached.append(True)
        finally:
            cancel_instance_reservation(receipt, creation_refused=True)
        return SimpleNamespace(wait=lambda: 0)

    monkeypatch.setattr(daemon, "spawn_instance", before_model)
    if linked:
        with pytest.raises((ValueError, OSError)):
            daemon.run_foreground()
        assert reached == []
    else:
        assert daemon.run_foreground() == 0
        assert reached == [True]


def test_engine_venv_python_layout(tmp_path: Path) -> None:
    py = daemon.engine_venv_python(tmp_path)
    assert py.parent.parent == tmp_path / ".venv"
    assert py.name in ("python", "python.exe")


def _completed_engine_slot(home: Path, version: str) -> Path:
    slot = home / "versions" / version
    py = slot / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    py.parent.mkdir(parents=True)
    py.write_bytes(b"")
    (slot / ".install-complete.json").write_text(json.dumps({
        "version": version, "completed_at": "2026-10-01T00:00:00Z",
        "pid": 1, "payload_hash": "a" * 64,
    }))
    return py


def _stage_engine_resolver(home: Path) -> None:
    source = Path(__file__).resolve().parents[3] / "libs/versioned-runtime/versioned_runtime.py"
    for member in source.parent.glob("versioned_runtime*.py"):
        shutil.copyfile(member, home / member.name)


def test_engine_selection_requires_completion_and_preserves_last_good(tmp_path: Path) -> None:
    _stage_engine_resolver(tmp_path)
    good = _completed_engine_slot(tmp_path, "1.0.0")
    broken = tmp_path / "versions/2.0.0" / good.relative_to(tmp_path / "versions/1.0.0")
    broken.parent.mkdir(parents=True)
    broken.write_bytes(b"")
    (tmp_path / "current-version").write_text("2.0.0\n")
    (tmp_path / "last-known-good").write_text("1.0.0\n")
    assert daemon.engine_venv_python(tmp_path) == good


def test_engine_selection_does_not_fall_back_to_legacy_after_migration(tmp_path: Path) -> None:
    legacy = daemon.engine_venv_python(tmp_path)
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"")
    _stage_engine_resolver(tmp_path)
    (tmp_path / "current-version").write_text("2.0.0\n")
    with pytest.raises(FileNotFoundError, match="No completed"):
        daemon.engine_venv_python(tmp_path)


def test_failed_first_engine_construction_does_not_retire_legacy(tmp_path: Path) -> None:
    legacy = daemon.engine_venv_python(tmp_path)
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"")
    (tmp_path / "versions/2.0.0").mkdir(parents=True)
    assert daemon.engine_venv_python(tmp_path) == legacy


@pytest.mark.parametrize("candidate_complete", [False, True])
def test_first_engine_migration_keeps_legacy_until_activation(tmp_path: Path, candidate_complete: bool) -> None:
    legacy = daemon.engine_venv_python(tmp_path)
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"legacy")
    _stage_engine_resolver(tmp_path)
    if candidate_complete:
        _completed_engine_slot(tmp_path, "2.0.0")
    assert daemon.engine_venv_python(tmp_path) == legacy
    assert legacy.read_bytes() == b"legacy"


def test_failed_first_engine_activation_preserves_legacy_selection(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    legacy = daemon.engine_venv_python(tmp_path)
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"legacy")
    _stage_engine_resolver(tmp_path)
    candidate = _completed_engine_slot(tmp_path, "2.0.0")
    spec = importlib.util.spec_from_file_location(
        "failed_engine_activation", tmp_path / "versioned_runtime.py",
    )
    assert spec and spec.loader
    runtime = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runtime)

    publication = runtime._runtime_component("versioned_runtime_publication")
    replace = publication.replace_selector

    def deny_selector(source: Path, destination: Path) -> Any:
        if Path(destination).name == "current-version" and Path(destination).parent.samefile(tmp_path):
            raise PermissionError("selector publication denied")
        return replace(source, destination)

    monkeypatch.setattr(publication, "replace_selector", deny_selector)
    with pytest.raises(PermissionError, match="selector publication denied"):
        runtime.activate(tmp_path, "2.0.0", link_free=True)
    assert not (tmp_path / "current-version").exists()
    assert not (tmp_path / "last-known-good").exists()
    assert daemon.engine_venv_python(tmp_path) == legacy
    assert candidate.exists()
    assert legacy.read_bytes() == b"legacy"


@pytest.mark.parametrize("selector", ["current-version", "last-known-good"])
def test_first_engine_migration_uses_published_selector(tmp_path: Path, selector: str) -> None:
    legacy = daemon.engine_venv_python(tmp_path)
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"legacy")
    _stage_engine_resolver(tmp_path)
    candidate = _completed_engine_slot(tmp_path, "2.0.0")
    (tmp_path / selector).write_text("2.0.0\n")
    assert daemon.engine_venv_python(tmp_path) == candidate
    assert legacy.read_bytes() == b"legacy"


def _manager_apps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An apps root whose running agent-index slot carries Manager's bootstrap resolver."""
    apps = tmp_path / "apps"
    slot = apps / "agent-index/versions/1.0.0"
    bootstrap = slot / ".runtime-bootstrap"
    bootstrap.mkdir(parents=True)
    (slot / ".venv").mkdir()
    (slot / "application.json").write_text(json.dumps({"name": "agent-index"}))
    _stage_engine_resolver(bootstrap)
    monkeypatch.setattr(sys, "prefix", str(slot / ".venv"))
    monkeypatch.delenv("AGENT_INDEX_ENGINE_HOME", raising=False)
    monkeypatch.delenv("AGENT_INDEX_ENGINE_HOST", raising=False)
    return apps


def _legacy_health(legacy: Path, pid: int) -> dict[str, object]:
    return {"status": "ok", "pid": pid, "python_executable": str(legacy / "venv/bin/python")}


def _manager_engine_slot(root: Path, version: str) -> Path:
    slot = root / "versions" / version
    py = slot / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    py.parent.mkdir(parents=True)
    py.write_bytes(b"")
    (slot / ".install-complete.json").write_text(json.dumps({
        "version": version, "completed_at": "2026-12-01T00:00:00Z",
        "pid": 1, "payload_hash": "b" * 64,
    }))
    (root / "current-version").write_text(version + "\n")
    return py


def test_manager_recorded_engine_slot_is_preferred(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    apps = _manager_apps(tmp_path, monkeypatch)
    root = apps / daemon.ENGINE_APPLICATION
    selected = _manager_engine_slot(root, "0.1.0")
    monkeypatch.setattr(daemon, "health", lambda host, port: {"status": "unreachable"})
    assert not (root / "versioned_runtime.py").exists()
    assert daemon.engine_home() == root
    assert daemon.engine_venv_python() == selected
    report = daemon.status()
    assert report["engine_home"] == str(root)
    assert report["venv_python"] == str(selected)
    assert report["provisioned"] is True


def test_selected_engine_without_resolver_fails_fast(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    apps = _manager_apps(tmp_path, monkeypatch)
    (apps / "agent-index/versions/1.0.0/.runtime-bootstrap/versioned_runtime.py").unlink()
    root = apps / daemon.ENGINE_APPLICATION
    _manager_engine_slot(root, "0.1.0")
    with pytest.raises(FileNotFoundError, match="resolver is unavailable") as missing:
        daemon.engine_venv_python(root)
    assert str(root / "versioned_runtime.py") in str(missing.value)
    assert str(apps / "agent-index/versions/1.0.0/.runtime-bootstrap/versioned_runtime.py") in str(missing.value)


def test_selector_directory_does_not_record_manager_engine(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    apps = _manager_apps(tmp_path, monkeypatch)
    (apps / daemon.ENGINE_APPLICATION / "current-version").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    assert daemon.manager_engine_home() is None
    assert daemon.engine_home() == tmp_path / "home/.agent-index/engine"


def test_stop_and_status_find_live_legacy_engine_after_manager_selection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    apps = _manager_apps(tmp_path, monkeypatch)
    root = apps / daemon.ENGINE_APPLICATION
    _manager_engine_slot(root, "0.1.0")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    legacy = tmp_path / "home/.agent-index/engine"
    daemon._write_pid(4242, legacy)
    live = {4242}
    monkeypatch.setattr(daemon, "_pid_alive", lambda pid: pid in live)
    probes: list[object] = []

    def observe(host: str, port: int) -> dict[str, object]:
        probes.append(host)
        return _legacy_health(legacy, 4242) if live else {}

    monkeypatch.setattr(daemon, "health", observe)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: live.clear())
    monkeypatch.setattr(os, "kill", lambda _pid, _sig: live.clear())
    assert daemon.engine_home() == root
    report = daemon.status()
    assert report["engine_home"] == str(root)
    assert (report["pid"], report["pid_alive"]) == (4242, True)
    assert len(probes) == 1
    assert daemon.stop() == "stopped (pid 4242)"
    assert not live and not daemon._pid_file(legacy).exists()
    assert daemon.stop() == "not running"


@pytest.mark.parametrize("served", [
    {"status": "ok", "pid": 9999, "python_executable": "LEGACY"},
    {"status": "unreachable"},
    {"status": "ok", "pid": 4242},
    {"status": "ok", "pid": 4242, "python_executable": "/elsewhere/venv/bin/python"},
])
def test_legacy_pid_not_serving_endpoint_is_never_adopted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, served: dict[str, object],
) -> None:
    apps = _manager_apps(tmp_path, monkeypatch)
    _manager_engine_slot(apps / daemon.ENGINE_APPLICATION, "0.1.0")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    legacy = tmp_path / "home/.agent-index/engine"
    daemon._write_pid(4242, legacy)
    if served.get("python_executable") == "LEGACY":
        served = _legacy_health(legacy, 9999)
    killed: list[object] = []
    monkeypatch.setattr(daemon, "_pid_alive", lambda pid: pid == 4242)
    monkeypatch.setattr(daemon, "health", lambda host, port: served)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: killed.append(a))
    monkeypatch.setattr(os, "kill", lambda *a: killed.append(a))
    assert daemon.status()["pid"] is None
    assert daemon.stop() == "not running"
    assert not killed and daemon._pid_file(legacy).exists()


def test_stop_revalidates_legacy_endpoint_before_terminating(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    apps = _manager_apps(tmp_path, monkeypatch)
    _manager_engine_slot(apps / daemon.ENGINE_APPLICATION, "0.1.0")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    legacy = tmp_path / "home/.agent-index/engine"
    daemon._write_pid(4242, legacy)
    answers = iter([_legacy_health(legacy, 4242), _legacy_health(legacy, 9999)])
    killed: list[object] = []
    monkeypatch.setattr(daemon, "_pid_alive", lambda pid: pid == 4242)
    monkeypatch.setattr(daemon, "health", lambda host, port: next(answers))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: killed.append(a))
    monkeypatch.setattr(os, "kill", lambda *a: killed.append(a))
    assert daemon.stop() == "not running"
    assert not killed and daemon._pid_file(legacy).exists()


def test_remote_endpoint_pid_collision_never_adopts_legacy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    apps = _manager_apps(tmp_path, monkeypatch)
    _manager_engine_slot(apps / daemon.ENGINE_APPLICATION, "0.1.0")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("AGENT_INDEX_ENGINE_HOST", "host.docker.internal")
    legacy = tmp_path / "home/.agent-index/engine"
    daemon._write_pid(4242, legacy)
    killed: list[object] = []
    monkeypatch.setattr(daemon, "_pid_alive", lambda pid: pid == 4242)
    monkeypatch.setattr(daemon, "health", lambda host, port: _legacy_health(legacy, 4242))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: killed.append(a))
    monkeypatch.setattr(os, "kill", lambda *a: killed.append(a))
    assert daemon.status()["pid"] is None
    assert daemon.stop() == "not running"
    assert not killed and daemon._pid_file(legacy).exists()


def test_explicit_engine_home_overrides_manager_slot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    apps = _manager_apps(tmp_path, monkeypatch)
    _manager_engine_slot(apps / daemon.ENGINE_APPLICATION, "0.1.0")
    monkeypatch.setenv("AGENT_INDEX_ENGINE_HOME", str(tmp_path / "explicit"))
    assert daemon.engine_home() == tmp_path / "explicit"


def test_unrecorded_manager_engine_falls_back_to_legacy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    apps = _manager_apps(tmp_path, monkeypatch)
    (apps / daemon.ENGINE_APPLICATION / "versions/0.1.0").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    assert daemon.manager_engine_home() is None
    assert daemon.engine_home() == tmp_path / "home/.agent-index/engine"


def test_missing_manager_and_legacy_engine_keeps_provisioning_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _manager_apps(tmp_path, monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setattr(daemon, "is_healthy", lambda host, port: False)
    with pytest.raises(FileNotFoundError, match="durable engine venv not found"):
        daemon.start()


def test_engine_endpoint_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_INDEX_ENGINE_HOST", " 10.1.2.3 ")
    monkeypatch.setenv("AGENT_INDEX_ENGINE_PORT", "9001")
    assert daemon.engine_endpoint() == ("10.1.2.3", 9001)
    monkeypatch.setenv("AGENT_INDEX_ENGINE_HOST", " \t ")
    monkeypatch.setenv("AGENT_INDEX_HOST", " 10.1.2.4 ")
    assert daemon.engine_endpoint() == ("10.1.2.4", 9001)


def test_engine_command_targets_durable_venv(tmp_path: Path) -> None:
    cmd = daemon.engine_command(tmp_path)
    assert cmd[1:5] == ["-I", "-B", "-X", "utf8"]
    assert not (tmp_path / "cache").exists()
    assert cmd[5:] == ["-m", "agent_index_engine.app", "--host",
                      daemon.engine_endpoint()[0], "--port", str(daemon.engine_endpoint()[1])]
    assert str(tmp_path) in cmd[0]


def test_engine_command_admits_selected_generation_before_windowless_mapping(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    selected = tmp_path / "completed engine" / "bin" / "python"
    admitted = []
    monkeypatch.setattr(daemon, "engine_venv_python", lambda home: selected)

    def admission(python: Path, **_kwargs: Any) -> str:
        assert python == selected
        admitted.append(python)
        return str(python)

    def windowless(python: str) -> str:
        assert admitted == [selected]
        assert python == str(selected)
        return python

    monkeypatch.setattr(daemon, "resolve_runtime_python", admission)
    monkeypatch.setattr(daemon, "windowless_python", windowless)
    assert daemon.engine_command(tmp_path)[0] == str(selected)
    assert admitted == [selected]


@pytest.mark.parametrize("reason", ["missing-uv", "invalid-uv", "failed", "different"])
def test_engine_refusal_precedes_foreground_instance_creation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str], reason: str,
) -> None:
    from agent_index import __main__ as cli

    monkeypatch.setattr(daemon, "engine_home", lambda: tmp_path)
    calls = []

    def refused(python: Any, **_kwargs: Any) -> Any:
        calls.append(python)
        error = FileNotFoundError if reason.endswith("-uv") else RuntimeError
        raise error(f"unprepared runtime: {reason}; use explicit installation management")

    monkeypatch.setattr(daemon, "resolve_runtime_python", refused)
    monkeypatch.setattr(
        daemon, "spawn_instance", lambda *a, **k: pytest.fail("application created"),
    )
    assert cli.main(["engine", "run"]) == 1
    diagnostic = capsys.readouterr().err
    assert diagnostic.startswith("[FAIL] unprepared runtime: " + reason)
    assert "explicit installation management" in diagnostic
    assert "Traceback" not in diagnostic
    assert len(calls) == 1


def test_engine_command_prefers_pythonw_to_avoid_console_reexec_window(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(daemon, "os", SimpleNamespace(name="nt", path=os.path, environ=os.environ))
    monkeypatch.setattr(agent_procutil, "_is_windows", lambda: True)
    scripts = tmp_path / ".venv" / "Scripts"
    scripts.mkdir(parents=True)
    (scripts / "python.exe").write_bytes(b"")
    (scripts / "pythonw.exe").write_bytes(b"")

    cmd = daemon.engine_command(tmp_path)

    # The console python.exe launcher re-execs the base interpreter as a
    # visible-console child even under CREATE_NO_WINDOW; pythonw.exe never
    # allocates a console at all, and this single long-lived server has no
    # recurring console descendants that would need a console interpreter.
    assert cmd[0] == str(scripts / "pythonw.exe")


def test_engine_command_falls_back_to_console_python_without_pythonw_sibling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(daemon, "os", SimpleNamespace(name="nt", path=os.path, environ=os.environ))
    monkeypatch.setattr(agent_procutil, "_is_windows", lambda: True)
    scripts = tmp_path / ".venv" / "Scripts"
    scripts.mkdir(parents=True)
    (scripts / "python.exe").write_bytes(b"")

    cmd = daemon.engine_command(tmp_path)

    assert cmd[0] == str(scripts / "python.exe")


# -- health ------------------------------------------------------------------


def test_is_healthy_true(monkeypatch: pytest.MonkeyPatch) -> None:
    class R:
        status_code = 200

    monkeypatch.setattr("httpx.get", lambda *a, **k: R())
    assert daemon.is_healthy("127.0.0.1", 8421) is True


def test_is_healthy_false_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    def boom(*a: Any, **k: Any) -> Any:
        raise httpx.ConnectError("down")

    monkeypatch.setattr("httpx.get", boom)
    assert daemon.is_healthy("127.0.0.1", 8421) is False


def test_health_reports_unreachable_details(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    def boom(*_a: Any, **_k: Any) -> Any:
        raise httpx.ConnectError("down")

    monkeypatch.setattr("httpx.get", boom)
    assert daemon.health("127.0.0.1", 8421) == {
        "status": "unreachable",
        "generation": None,
        "gpu_deps_installed": False,
        "model_loaded": False,
        "model_name": None,
        "device": None,
        "cuda_available": None,
        "python_executable": None,
        "detail": "Engine not reachable at http://127.0.0.1:8421",
    }


# -- start / stop / status ---------------------------------------------------


def test_start_noop_when_already_healthy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(daemon, "is_healthy", lambda *a, **k: True)
    out = daemon.start(tmp_path)
    assert "already running" in out


def test_start_raises_when_venv_missing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(daemon, "is_healthy", lambda *a, **k: False)
    with pytest.raises(FileNotFoundError, match="durable engine venv"):
        daemon.start(tmp_path)


def _prepare_venv(tmp_path: Path) -> Path:
    py = daemon.engine_venv_python(tmp_path)
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_text("", encoding="ascii")
    return py


def test_start_default_wait_timeout_is_300_seconds(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A cold torch + embedding-model import (before uvicorn even starts
    listening) has been observed to take upwards of two minutes -- the
    default wait must be generous enough to tolerate that, not the old 90s
    that gave up while the engine was still loading."""
    monkeypatch.delenv("AGENT_INDEX_ENGINE_START_TIMEOUT", raising=False)
    _prepare_venv(tmp_path)
    monkeypatch.setattr(daemon, "is_healthy", lambda *a, **k: False)
    monkeypatch.setattr(daemon, "_spawn", lambda cmd, **_k: FakeProc(alive=True))
    monkeypatch.setattr(daemon, "_write_pid", lambda *a, **k: None)

    clock = {"t": 0.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])

    def advancing_sleep(_seconds: float) -> None:
        clock["t"] += 1.0

    monkeypatch.setattr(time, "sleep", advancing_sleep)

    with pytest.raises(TimeoutError, match="within 300s"):
        daemon.start(tmp_path)
    assert clock["t"] >= 300.0


def test_start_wait_timeout_is_overridable_via_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AGENT_INDEX_ENGINE_START_TIMEOUT", "5")
    _prepare_venv(tmp_path)
    monkeypatch.setattr(daemon, "is_healthy", lambda *a, **k: False)
    monkeypatch.setattr(daemon, "_spawn", lambda cmd, **_k: FakeProc(alive=True))
    monkeypatch.setattr(daemon, "_write_pid", lambda *a, **k: None)

    clock = {"t": 0.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])

    def advancing_sleep(_seconds: float) -> None:
        clock["t"] += 1.0

    monkeypatch.setattr(time, "sleep", advancing_sleep)

    with pytest.raises(TimeoutError, match="within 5s"):
        daemon.start(tmp_path)
    assert 5.0 <= clock["t"] < 300.0


def test_start_spawns_and_waits_for_health(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Make the durable venv python "exist".
    py = daemon.engine_venv_python(tmp_path)
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_text("", encoding="ascii")

    calls = {"n": 0}

    def health(*_a: Any, **_k: Any) -> bool:
        calls["n"] += 1
        return calls["n"] >= 2  # unhealthy at the guard, healthy while waiting

    monkeypatch.setattr(daemon, "is_healthy", health)
    monkeypatch.setattr(daemon, "_spawn", lambda cmd, **_k: FakeProc())
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    out = daemon.start(tmp_path)
    assert "started" in out and "5150" in out
    assert daemon._read_pid(tmp_path) == 5150


@pytest.mark.parametrize("strict", [False, True])
def test_strict_start_never_falls_back_inside_the_callers_job(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, strict: bool) -> None:
    py = daemon.engine_venv_python(tmp_path)
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_text("", encoding="ascii")
    health = iter([False, True])
    seen: dict[str, Any] = {}
    monkeypatch.setattr(daemon, "is_healthy", lambda *_a, **_k: next(health, True))
    monkeypatch.setattr(
        daemon, "_spawn",
        lambda cmd, *, python, home, contained_fallback: seen.update(cf=contained_fallback)
        or FakeProc(),
    )
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    daemon.start(tmp_path, strict=strict)

    assert seen["cf"] is (not strict)


def test_spawn_strict_reaches_spawn_daemon(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}
    monkeypatch.setattr(
        daemon, "spawn_daemon",
        lambda cmd, **kwargs: captured.update(kwargs=kwargs) or FakeProc(),
    )
    daemon._spawn(["py", "-m", "agent_index_engine.app"], python="py", home=tmp_path,
                  contained_fallback=False)
    assert captured["kwargs"]["contained_fallback"] is False


def test_cli_engine_start_strict_reports_a_denied_breakaway(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import agent_procutil

    from agent_index import __main__ as cli

    seen: dict[str, Any] = {}

    def start(*, strict: bool=False) -> Any:
        seen["strict"] = strict
        raise agent_procutil.DaemonSpawnError("the caller's Job object forbids breakaway")

    monkeypatch.setattr(daemon, "start", start)

    assert cli.main(["engine", "start", "--strict"]) == 1
    assert seen == {"strict": True}
    assert "forbids breakaway" in capsys.readouterr().err


@pytest.mark.parametrize("action", ["start", "run"])
@pytest.mark.parametrize("failure", ["timeout", "output", "decode", "decode-subclass", "cleanup"])
def test_cli_engine_reports_bounded_uv_failure_without_launch_or_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str], action: str, failure: str,
) -> None:
    from agent_index import __main__ as cli
    from agent_procutil.owned_process import OutputLimitExceeded, OwnedCleanupError

    custodian = SimpleNamespace(pid=123, returncode=None)
    errors = {
        "timeout": subprocess.TimeoutExpired(["uv", "python", "find"], 10),
        "output": OutputLimitExceeded("stdout", 65536),
        "decode": UnicodeError("native output is not valid UTF-8"),
        "decode-subclass": UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid"),
        "cleanup": OwnedCleanupError(custodian),
    }
    original = errors[failure]
    monkeypatch.setenv("AGENT_INDEX_ENGINE_HOME", str(tmp_path))
    _prepare_venv(tmp_path)
    monkeypatch.setattr(daemon, "is_healthy", lambda *_a, **_k: False)
    calls = []

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        calls.append(True)
        raise original

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("Failed UV admission must not launch an engine")

    monkeypatch.setattr(daemon, "resolve_runtime_python", refuse)
    monkeypatch.setattr(daemon, "_spawn", forbidden)
    monkeypatch.setattr(daemon, "spawn_instance", forbidden)
    monkeypatch.setattr(os, "execv", forbidden)
    assert cli.main(["engine", action]) == 1
    diagnostic = capsys.readouterr().err
    assert diagnostic.startswith("[FAIL] ")
    assert "explicit installation management" in diagnostic
    assert "Traceback" not in diagnostic
    assert calls == [True]
    if failure == "cleanup":
        assert "cleanup is unconfirmed" in diagnostic
    with pytest.raises(daemon.EngineRuntimeAdmissionError) as caught:
        daemon.engine_command(tmp_path)
    assert caught.value.operation_error is original
    assert caught.value.__cause__ is original
    if isinstance(original, OwnedCleanupError):
        assert original.process is custodian


def test_engine_admission_does_not_hide_programming_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise TypeError("invalid application call")

    monkeypatch.setattr(daemon, "resolve_runtime_python", broken)
    with pytest.raises(TypeError, match="invalid application call"):
        daemon.engine_command(tmp_path)


def test_spawn_launches_through_spawn_daemon(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}
    monkeypatch.delenv(daemon.ENGINE_LOG_LEVEL_ENV, raising=False)
    monkeypatch.setenv("AGENT_INDEX_PORT", "")
    monkeypatch.setenv("AGENT_INDEX_ENGINE_PORT", "")
    monkeypatch.setattr(
        daemon,
        "spawn_daemon",
        lambda cmd, **kwargs: captured.update(cmd=cmd, kwargs=kwargs) or FakeProc(),
    )

    daemon._spawn(
        ["pythonw.exe", "-m", "agent_index_engine.app"], python="python.exe", home=tmp_path
    )

    kwargs = captured["kwargs"]
    # Launched through the log-level bootstrap, not `-m` directly.
    assert captured["cmd"][:2] == ["pythonw.exe", "-c"]
    # Never the caller's ambient cwd -- this is a long-lived, detached
    # daemon rooted at its own durable engine home instead.
    assert kwargs["cwd"] == tmp_path
    assert kwargs["log_path"] == tmp_path / "logs" / "engine-stdio.log"
    assert kwargs["console_children"] is True
    # It used to start inside a caller's Job; that stays the fallback.
    assert kwargs["contained_fallback"] is True
    # One stdio log line per embedding request would grow without bound.
    assert kwargs["env"][daemon.ENGINE_LOG_LEVEL_ENV] == "warning"
    assert kwargs["env"]["AGENT_INDEX_ENGINE_PORT"] == "8421"
    assert kwargs["env"]["AGENT_INDEX_PORT"] == "8421"


def test_spawn_keeps_an_explicit_engine_log_level(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}
    monkeypatch.setenv(daemon.ENGINE_LOG_LEVEL_ENV, "debug")
    monkeypatch.setattr(
        daemon, "spawn_daemon", lambda cmd, **kwargs: captured.update(kwargs) or FakeProc()
    )
    daemon._spawn(["pythonw.exe"], python="python.exe", home=tmp_path)
    assert captured["env"][daemon.ENGINE_LOG_LEVEL_ENV] == "debug"


_OLD_ENGINE_APP = """\
import sys

def main():
    import uvicorn
    # An engine app from before AGENT_INDEX_ENGINE_LOG_LEVEL: hard-coded info.
    uvicorn.run("app", host=sys.argv[sys.argv.index("--host") + 1], log_level="info")

if __name__ == "__main__":
    main()
"""
_FAKE_UVICORN = """\
import sys

def run(app, **kwargs):
    print("LEVEL=" + kwargs["log_level"])
    print("ARGS=" + " ".join(sys.argv[1:]))
"""


@pytest.mark.parametrize(("level", "expected"), [("warning", "warning"), (None, "info")])
@pytest.mark.parametrize("external_cache", [False, True, "no-write"])
def test_bootstrap_applies_the_log_level_to_a_preserved_older_engine(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, level: str | None, expected: str, external_cache: bool | str,
) -> None:
    """The durable engine venv survives service updates, so its app may hard-code
    ``info``; the launch bootstrap still applies the level without a rebuild."""
    import subprocess
    import sys
    from agent_procutil import no_window_kwargs, python_cache_args

    pkg = tmp_path / "agent_index_engine"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "app.py").write_text(_OLD_ENGINE_APP, encoding="utf-8")
    (tmp_path / "uvicorn.py").write_text(_FAKE_UVICORN, encoding="utf-8")
    cache_args = ["-B"] if external_cache == "no-write" else (
        python_cache_args(tmp_path) if external_cache else []
    )
    prefix = [sys.executable, *cache_args]
    cmd = daemon._with_log_level_bootstrap(
        [*prefix, "-m", "agent_index_engine.app", "--host", "127.0.0.1", "--port", "1"]
    )
    assert cmd[:len(prefix)] == prefix and cmd[len(prefix)] == "-c"
    env = {**os.environ, "PYTHONPATH": str(tmp_path)}
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    env.pop(daemon.ENGINE_LOG_LEVEL_ENV, None)
    if level:
        env[daemon.ENGINE_LOG_LEVEL_ENV] = level
    previous = None
    for _cycle in range(2 if external_cache else 1):
        result = subprocess.run(
            cmd, capture_output=True, text=True, env=env, timeout=60, **no_window_kwargs(),
        )
        assert result.returncode == 0, result.stderr
        assert f"LEVEL={expected}" in result.stdout
        assert "ARGS=--host 127.0.0.1 --port 1" in result.stdout
        if external_cache == "no-write":
            assert not list(pkg.rglob("*.pyc"))
            assert not (tmp_path / "cache").exists()
        elif external_cache:
            assert not list(pkg.rglob("*.pyc"))
            cache_root = Path(prefix[2].partition("=")[2])
            caches = list(cache_root.rglob("*.pyc"))
            assert caches
            current = {str(path): (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino)
                       for path in caches}
            if previous is not None:
                assert current == previous
            previous = current


def test_start_raises_on_early_exit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    py = daemon.engine_venv_python(tmp_path)
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_text("", encoding="ascii")
    monkeypatch.setattr(daemon, "is_healthy", lambda *a, **k: False)
    monkeypatch.setattr(
        daemon, "_spawn", lambda cmd, **_k: FakeProc(alive=False, returncode=1)
    )
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    with pytest.raises(RuntimeError, match="exited early"):
        daemon.start(tmp_path)


def test_stop_not_running(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert daemon.stop(tmp_path) == "not running"


def test_stop_terminates(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    daemon._write_pid(4242, tmp_path)
    monkeypatch.setattr(daemon, "_pid_alive", lambda _p: True)
    killed = {}
    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **k: killed.update({"ran": True}))
    monkeypatch.setattr(os, "kill", lambda _pid, _sig: killed.update({"killed": True}))
    out = daemon.stop(tmp_path)
    assert "stopped" in out and "4242" in out
    assert not daemon._pid_file(tmp_path).exists()


def test_status_shape(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    resolve = daemon.engine_venv_python
    resolutions = []

    def resolve_once(home: Path) -> Path:
        resolutions.append(home)
        return resolve(home)

    monkeypatch.setattr(daemon, "engine_venv_python", resolve_once)
    monkeypatch.setattr(
        daemon,
        "health",
        lambda *a, **k: {
            "status": "ok",
            "generation": "engine-v1",
            "gpu_deps_installed": True,
            "model_loaded": False,
            "model_name": "example-model",
            "device": "cpu",
            "cuda_available": False,
            "python_executable": "python",
            "detail": None,
        },
    )
    st = daemon.status(tmp_path)
    assert set(st) == {
        "healthy", "host", "port", "pid", "pid_alive",
        "engine_home", "venv_python", "provisioned", "generation",
        "observed_generation", "gpu_deps_installed", "model_loaded",
        "cuda_available", "python_executable", "detail",
    }
    assert st["provisioned"] is False
    assert st["healthy"] is True
    assert st["observed_generation"] == "engine-v1"
    assert resolutions == [tmp_path]


@pytest.mark.parametrize("selector", ["current-version", "last-known-good"])
@pytest.mark.parametrize("resolver_present", [False, True])
def test_status_retains_diagnostics_when_migrated_interpreter_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selector: str, resolver_present: bool,
) -> None:
    legacy = daemon.engine_venv_python(tmp_path)
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"legacy")
    if resolver_present:
        _stage_engine_resolver(tmp_path)
    (tmp_path / selector).write_text("missing-slot\n")
    daemon._pid_file(tmp_path).write_text("4242\n")
    monkeypatch.setattr(daemon, "_pid_alive", lambda pid: pid == 4242)
    monkeypatch.setattr(daemon, "health", lambda *_a, **_k: {
        "status": "ok", "generation": "observed", "detail": "fixture-health",
    })
    report = daemon.status(tmp_path)
    assert report["venv_python"] is None and report["provisioned"] is False
    assert report["pid"] == 4242 and report["pid_alive"] is True
    assert report["healthy"] is True and report["observed_generation"] == "observed"
    assert report["detail"] == "fixture-health" and legacy.read_bytes() == b"legacy"
    with pytest.raises(FileNotFoundError):
        daemon.engine_command(tmp_path)


# -- CLI ---------------------------------------------------------------------


def test_cli_engine_status(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from agent_index.__main__ import main

    monkeypatch.setattr(daemon, "is_healthy", lambda *a, **k: False)
    rc = main(["engine", "status"])
    assert rc == 0
    assert "provisioned" in capsys.readouterr().out


def test_cli_engine_start_failure(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from agent_index.__main__ import main

    def boom(*_a: Any, **_k: Any) -> Any:
        raise FileNotFoundError("durable engine venv not found")

    monkeypatch.setattr(daemon, "start", boom)
    rc = main(["engine", "start"])
    assert rc == 1
    assert "FAIL" in capsys.readouterr().err
