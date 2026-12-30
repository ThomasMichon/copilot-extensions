"""Reproducible slow external-driver preflight measurement and regression tests (#17852)."""

from __future__ import annotations

import asyncio
import io
import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from agent_containers import lifecycle, resolver, runtime_drivers
from agent_containers._preflight_progress import PreflightTimer
from agent_containers.config import ContainersConfig, FleetConfig


def _write_driver_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    delays: dict[str, float] | None = None,
    ssh_transport: bool = False,
) -> tuple[ContainersConfig, Path]:
    drivers_dir = tmp_path / "drivers.d"
    drivers_dir.mkdir(parents=True)
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir(parents=True)
    state_path = runtime_dir / "state.json"
    state_path.write_text(
        json.dumps({
            "members": {
                "example-1": {
                    "id": "a" * 12,
                    "state": "running",
                    "fleet": "example",
                    "instance": "example-1",
                },
                "example-2": {
                    "id": "b" * 12,
                    "state": "running",
                    "fleet": "example",
                    "instance": "example-2",
                },
            },
            "calls": [],
        }),
        encoding="utf-8",
    )
    fake_script = Path(__file__).resolve().parent / "fake_runtime_driver.py"
    extra: list[str] = ["--root", str(runtime_dir)]
    for verb, seconds in (delays or {}).items():
        extra.extend(["--delay", verb, str(seconds)])
    if ssh_transport:
        monkeypatch.setenv("FAKE_DRIVER_CAPS", json.dumps({"ssh_transport": True}))
    else:
        monkeypatch.delenv("FAKE_DRIVER_CAPS", raising=False)
    (drivers_dir / "slow-driver.json").write_text(
        json.dumps({
            "schema_version": 1,
            "name": "slow-driver",
            "command": [sys.executable, str(fake_script), *extra],
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("FAKE_DRIVER_ROOT", str(runtime_dir))
    monkeypatch.setenv("AGENT_CONTAINERS_DRIVERS_DIR", str(drivers_dir))
    monkeypatch.setenv("AGENT_CONTAINERS_STATE_DIR", str(tmp_path / "state"))
    runtime_drivers.clear_bindings()
    config = ContainersConfig(
        fleets={
            "example": FleetConfig(
                driver="slow-driver",
                workspace_folder="/workspaces/example",
                relay_enabled=False,
            ),
        },
    )
    return config, state_path


def _verbs(state_path: Path, since: int = 0) -> list[str]:
    calls: list[dict[str, Any]] = json.loads(state_path.read_text(encoding="utf-8"))["calls"]
    return [str(item["verb"]) for item in calls[since:]]


def test_resolve_live_exec_target_eliminates_duplicate_driver_inspect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, state_path = _write_driver_fixture(tmp_path, monkeypatch, delays={"inspect": 0.15})
    monkeypatch.setattr(
        "agent_containers._docker_availability.local_docker_daemon_unavailable",
        lambda: True,
    )
    monkeypatch.setenv("AGENT_CONTAINERS_PREFLIGHT_PROGRESS", "1")

    started = time.monotonic()
    with caplog.at_level("INFO", logger="agent-containers"):
        target = resolver.resolve_live_exec_target("example-1", config=config)
    elapsed = time.monotonic() - started
    captured = capsys.readouterr()

    assert target.name == "example-1"
    assert target.container_id == f"example-1.{'a' * 12}"
    # Single fresh inspect instead of back-to-back duplicate inspects.
    assert _verbs(state_path) == ["inspect"]
    assert elapsed >= 0.14
    # Production entry point emits bounded stderr progress + timing log without touching stdout.
    assert captured.out == ""
    assert "[agent-containers] preflight exec-resolve example-1: lookup=ok" in captured.err
    assert any(
        "Container preflight timing: op=exec-resolve target=example-1 result=ok" in rec.message
        for rec in caplog.records
    )

    # Validation failure (unready member) logs result=error, never result=ok.
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["members"]["example-1"]["ready"] = False
    state_path.write_text(json.dumps(state), encoding="utf-8")
    caplog.clear()
    with caplog.at_level("INFO", logger="agent-containers"):
        with pytest.raises(RuntimeError, match="is not ready"):
            resolver.resolve_live_exec_target("example-1", config=config)
    assert any(
        "Container preflight timing: op=exec-resolve target=example-1 result=error" in rec.message
        for rec in caplog.records
    )
    assert not any("result=ok" in rec.message for rec in caplog.records)


def test_resolve_spec_ssh_driver_avoids_duplicate_inspect_before_ssh_prepare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, state_path = _write_driver_fixture(tmp_path, monkeypatch, ssh_transport=True)
    monkeypatch.setattr(
        "agent_containers._docker_availability.local_docker_daemon_unavailable",
        lambda: True,
    )
    monkeypatch.setattr(resolver, "load_config", lambda: config)
    from dataclasses import dataclass

    @dataclass
    class _FakeSsh:
        host: str = "127.0.0.1"
        port: int = 2222
        user: str = "vscode"

    monkeypatch.setattr("agent_containers.resolver.prepare_ssh_config", lambda *_a, **_kw: _FakeSsh())

    spec = asyncio.run(resolver.ContainerResolver().resolve_spec("example-1"))
    assert spec["container"]["instance_id"] == "a" * 12
    assert _verbs(state_path) == ["inspect", "capabilities"]


def test_require_ssh_transport_uses_exact_lookup_not_full_fleet_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A slow 60s `list` proves `require_ssh_transport` uses exact `inspect`, never `list`.
    config, state_path = _write_driver_fixture(
        tmp_path, monkeypatch, delays={"list": 60.0}, ssh_transport=False,
    )
    monkeypatch.setattr(
        "agent_containers._docker_availability.local_docker_daemon_unavailable",
        lambda: True,
    )

    with pytest.raises(RuntimeError, match="does not support"):
        runtime_drivers.require_ssh_transport(config, "example-1", "The `copilot` verb")

    verbs = _verbs(state_path)
    assert verbs == ["inspect", "capabilities"]
    assert "list" not in verbs


def test_docker_id_for_name_skips_docker_subprocess_when_local_daemon_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docker_calls: list[list[str]] = []

    def _fail_docker(args: list[str], **_kw: Any) -> Any:
        docker_calls.append(args)
        raise AssertionError("docker subprocess must not spawn when local daemon is absent")

    monkeypatch.setattr(lifecycle, "_docker", _fail_docker)
    monkeypatch.setattr(
        "agent_containers._docker_availability.local_docker_daemon_unavailable",
        lambda: True,
    )
    assert runtime_drivers._docker_id_for_name("example-1") is None
    assert docker_calls == []


def test_persisted_non_default_docker_context_retains_collision_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_containers import _docker_availability

    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.delenv("DOCKER_TLS_VERIFY", raising=False)
    monkeypatch.delenv("DOCKER_CERT_PATH", raising=False)
    docker_cfg = tmp_path / "docker-cfg"
    docker_cfg.mkdir()
    monkeypatch.setenv("DOCKER_CONFIG", str(docker_cfg))

    # DOCKER_TLS_VERIFY / DOCKER_CERT_PATH must retain Docker collision probes.
    monkeypatch.setenv("DOCKER_TLS_VERIFY", "1")
    assert _docker_availability.local_docker_daemon_unavailable() is False
    monkeypatch.delenv("DOCKER_TLS_VERIFY")
    monkeypatch.setenv("DOCKER_CERT_PATH", str(docker_cfg))
    assert _docker_availability.local_docker_daemon_unavailable() is False
    monkeypatch.delenv("DOCKER_CERT_PATH")

    # Non-default persisted context (e.g. colima/desktop-linux) must NOT skip Docker probe.
    (docker_cfg / "config.json").write_text(
        json.dumps({"currentContext": "colima"}), encoding="utf-8",
    )
    assert _docker_availability.local_docker_daemon_unavailable() is False

    # Malformed config.json and invalid UTF-8 both fail safe (retain Docker probe).
    (docker_cfg / "config.json").write_text("{not-json", encoding="utf-8")
    assert _docker_availability.local_docker_daemon_unavailable() is False
    (docker_cfg / "config.json").write_bytes(b"\xff\xfe")
    assert _docker_availability.local_docker_daemon_unavailable() is False

    # PermissionError reading config.json fails safe (retains Docker probe, never aborts).
    orig_read_text = Path.read_text

    def _deny_config(self: Path, *a: Any, **kw: Any) -> str:
        if self == docker_cfg / "config.json":
            raise PermissionError("inaccessible docker config")
        return orig_read_text(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", _deny_config)
    assert _docker_availability.local_docker_daemon_unavailable() is False
    monkeypatch.setattr(Path, "read_text", orig_read_text)

    # Explicit default context permits the local-endpoint absence shortcut.
    (docker_cfg / "config.json").write_text(
        json.dumps({"currentContext": "default"}), encoding="utf-8",
    )
    monkeypatch.setattr("os.path.exists", lambda _p: False)
    monkeypatch.setattr(Path, "exists", lambda _self: False)
    assert _docker_availability.local_docker_daemon_unavailable() is True


def test_preflight_timer_emits_bounded_stderr_progress_without_touching_stdout(
    caplog: pytest.LogCaptureFixture,
) -> None:
    buf = io.StringIO()
    timer = PreflightTimer("example-1", "exec", emit_stderr=True, slow_stage_s=0.0, stream=buf)
    with caplog.at_level("INFO", logger="agent-containers"):
        with timer.stage("lookup"):
            time.sleep(0.01)
        with timer.stage("hosting_policy"):
            time.sleep(0.01)
        timer.log_summary(result="ok")

    output = buf.getvalue()
    assert "[agent-containers] preflight exec example-1: lookup=ok" in output
    assert "[agent-containers] preflight exec example-1: hosting_policy=ok" in output
    assert "lookup" in timer.stages_ms and "hosting_policy" in timer.stages_ms
    assert any("Container preflight timing: op=exec target=example-1" in rec.message for rec in caplog.records)


def test_preflight_timer_does_not_block_on_stalled_pipe_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import stat as stat_mod
    import threading

    from agent_containers import _preflight_progress

    unblock = threading.Event()

    class _StalledPipeStream:
        def fileno(self) -> int:
            return 99

        def write(self, _data: str) -> int:
            unblock.wait(timeout=5.0)
            return len(_data)

        def flush(self) -> None:
            return None

    import os as os_mod

    orig_fstat = os_mod.fstat
    fake_stat = type("_Stat", (), {"st_mode": stat_mod.S_IFIFO | 0o600})()
    monkeypatch.setattr("os.fstat", lambda fd: fake_stat if fd == 99 else orig_fstat(fd))
    monkeypatch.setattr("select.select", lambda _r, _w, _x, _t: ([], [], []))
    monkeypatch.setattr(_preflight_progress, "_PIPE_WRITE_BUDGET_S", 0.05)

    timer = PreflightTimer(
        "example-1",
        "exec",
        emit_stderr=True,
        slow_stage_s=0.0,
        stream=_StalledPipeStream(),  # type: ignore[arg-type]
    )
    t0 = time.monotonic()
    with timer.stage("lookup"):
        pass
    elapsed = time.monotonic() - t0
    unblock.set()
    assert elapsed < 1.0

