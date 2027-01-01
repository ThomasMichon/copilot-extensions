"""Regression tests for container SSH broker renewal and session-host-ssh."""

from __future__ import annotations

import argparse
import json
import socket
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from ssh_manager import SSHConfig

from agent_containers import docker_proxy
from agent_containers import session_host_ssh
from agent_containers import ssh_transport as transport
from agent_containers.session_host_context import TrustedContext

_CID_A = "a" * 64
_CID_B = "b" * 64


def _wait_for(predicate: Any, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out waiting for condition"
        time.sleep(0.01)


def _ping_control(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.0) as conn:
            conn.sendall(b"ping\n")
            return docker_proxy._recv_line(conn) == b"pong\n"
    except OSError:
        return False


def test_docker_proxy_control_ping_renews_idle_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    endpoint = tmp_path / "proxy" / "endpoint.json"
    monkeypatch.setattr(docker_proxy, "_IDLE_EXIT_SECONDS", 0.35)
    monkeypatch.setattr(
        docker_proxy,
        "_docker_command",
        lambda _: [sys.executable, "-c", "pass"],
    )
    results: list[Any] = []
    done = threading.Event()

    def _run() -> None:
        try:
            results.append(docker_proxy.serve(_CID_A, _CID_A, endpoint))
        finally:
            done.set()

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    try:
        _wait_for(lambda: endpoint.exists() or done.is_set())
        assert endpoint.exists(), results
        record = json.loads(endpoint.read_text(encoding="utf-8"))
        control_port = int(record["control_port"])

        # Ping repeatedly past the initial 0.35s idle window so we prove control
        # health checks extend the data-idle timer for an imminent dial.
        for _ in range(4):
            time.sleep(0.15)
            assert not done.is_set()
            assert _ping_control(control_port) is True

        # Once pings stop, the broker still idles out cleanly.
        assert done.wait(5.0), "broker did not exit after idle period"
        assert results == [0]
        assert not endpoint.exists()
    finally:
        thread.join(5.0)


def test_prepare_ssh_config_pins_windows_broker_to_container_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    seen_broker: list[tuple[str, str, Path]] = []

    def fake_broker(container: str, container_id: str, endpoint_file: Path) -> int:
        seen_broker.append((container, container_id, endpoint_file))
        return 54321

    monkeypatch.setattr(transport, "_SSH_DIR", tmp_path)
    monkeypatch.setattr(
        transport,
        "_ensure_host_key",
        lambda: (tmp_path / "id_ed25519", "ssh-ed25519 AAAA"),
    )
    monkeypatch.setattr(transport, "_install_authorized_key", lambda *args: None)
    monkeypatch.setattr(transport, "_container_id", lambda name: _CID_A)
    monkeypatch.setattr(transport, "_is_windows", lambda: True)
    monkeypatch.setattr(docker_proxy, "ensure_broker", fake_broker)

    config = transport.prepare_ssh_config("repo-1", "vscode")

    assert seen_broker == [(_CID_A, _CID_A, tmp_path / f"{_CID_A}.proxy.json")]
    assert config.host_alias == f"agent-container-repo-1-{_CID_A[:12]}"
    assert config.config_file == str(tmp_path / "repo-1.config")
    text = Path(config.config_file).read_text(encoding="utf-8")
    assert "Port 54321" in text
    assert f"HostKeyAlias agent-container-repo-1-{_CID_A[:12]}" in text


def test_refresh_ssh_config_renews_port_without_reprojecting_keys(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    key_path = tmp_path / "id_ed25519"
    key_path.write_text("dummy-private-key", encoding="utf-8")
    config_path = tmp_path / "repo-1.config"
    config_path.write_text("Host agent-container-repo-1-aaaaaaaaaaaa\n    Port 11111\n", encoding="utf-8")

    seen_broker: list[tuple[str, str, Path]] = []

    def fake_broker(container: str, container_id: str, endpoint_file: Path) -> int:
        seen_broker.append((container, container_id, endpoint_file))
        return 55678

    def fail_if_called(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("fast broker refresh must not re-run key projection")

    sshd_checks: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> Any:
        sshd_checks.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(transport, "_SSH_DIR", tmp_path)
    monkeypatch.setattr(transport, "_ensure_host_key", fail_if_called)
    monkeypatch.setattr(transport, "_install_authorized_key", fail_if_called)
    monkeypatch.setattr(transport, "_run", fake_run)
    monkeypatch.setattr(transport, "_is_windows", lambda: True)
    monkeypatch.setattr(docker_proxy, "ensure_broker", fake_broker)

    alias = f"agent-container-repo-1-{_CID_A[:12]}"
    config = transport.refresh_ssh_config(
        _CID_A,
        _CID_A,
        "vscode",
        expected_host_alias=alias,
    )

    assert seen_broker == [(_CID_A, _CID_A, tmp_path / f"{_CID_A}.proxy.json")]
    # Restores ephemeral /run/sshd after a container restart without re-projecting keys.
    assert len(sshd_checks) == 1
    assert sshd_checks[0][:5] == ["docker", "exec", "-u", "root", _CID_A]
    assert "/run/sshd" in sshd_checks[0][-1]
    assert config.host_alias == alias
    assert config.config_file == str(config_path)
    assert config.proxy_command is None
    text = config_path.read_text(encoding="utf-8")
    assert "Port 55678" in text
    assert "Port 11111" not in text
    assert f"HostKeyAlias {alias}" in text


def test_refresh_ssh_config_repairs_missing_config_using_immutable_exec_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    installed: list[tuple[str, str, str]] = []
    key_path = tmp_path / "id_ed25519"

    def fake_host_key() -> tuple[Path, str]:
        key_path.write_text("dummy-private-key", encoding="utf-8")
        return key_path, "ssh-ed25519 AAAA"

    monkeypatch.setattr(transport, "_SSH_DIR", tmp_path)
    monkeypatch.setattr(transport, "_ensure_host_key", fake_host_key)
    monkeypatch.setattr(
        transport,
        "_install_authorized_key",
        lambda container, user, pub: installed.append((container, user, pub)),
    )
    monkeypatch.setattr(transport, "_is_windows", lambda: True)
    monkeypatch.setattr(docker_proxy, "ensure_broker", lambda *args: 58901)

    alias = f"agent-container-repo-1-{_CID_A[:12]}"
    config = transport.refresh_ssh_config(
        _CID_A,
        _CID_A,
        "vscode",
        expected_host_alias=alias,
    )

    assert installed == [(_CID_A, "vscode", "ssh-ed25519 AAAA")]
    assert config.host_alias == alias
    assert config.config_file == str(tmp_path / "repo-1.config")
    assert "Port 58901" in Path(config.config_file).read_text(encoding="utf-8")


def test_session_host_ssh_emits_refreshed_ssh_and_pins_immutable_target(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    seen: dict[str, Any] = {}
    ctx = TrustedContext(
        config=SimpleNamespace(),  # type: ignore[arg-type]
        fleet=SimpleNamespace(),  # type: ignore[arg-type]
        user="vscode",
        workspace="/workspaces/repo",
        instance_id=_CID_A,
        handle="",
    )

    def fake_resolve(name: str, config: Any, expected_instance: str | None) -> TrustedContext:
        seen["resolve"] = (name, expected_instance)
        return ctx

    def fake_refresh(
        exec_target: str,
        container_id: str,
        user: str,
        *,
        profile_name: str | None = None,
        expected_host_alias: str | None = None,
    ) -> Any:
        seen["refresh"] = (exec_target, container_id, user, profile_name, expected_host_alias)
        return SSHConfig(
            host_alias=expected_host_alias or f"agent-container-repo-1-{_CID_A[:12]}",
            user=user,
            identity_file="C:/ssh/id_ed25519",
            config_file="C:/ssh/repo-1.config",
            proxy_command=None,
        )

    monkeypatch.setattr(session_host_ssh, "resolve_context", fake_resolve)
    monkeypatch.setattr(session_host_ssh, "refresh_ssh_config", fake_refresh)
    drivers = SimpleNamespace(runtime_identity=lambda name: "docker")

    alias = f"agent-container-repo-1-{_CID_A[:12]}"
    args = argparse.Namespace(
        name="repo-1",
        expected_instance=_CID_A,
        expected_runtime="docker",
        expected_container_id_prefix=None,
        host_alias=alias,
    )
    assert session_host_ssh.run(args, drivers, SimpleNamespace()) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["name"] == "repo-1"
    assert payload["container_id"] == _CID_A
    assert payload["ssh"]["host_alias"] == alias
    assert seen["resolve"] == ("repo-1", _CID_A)
    assert seen["refresh"] == (_CID_A, _CID_A, "vscode", _CID_A, alias)


def test_session_host_ssh_refuses_same_name_replacement_before_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A same-name container recreated with _CID_B must fail closed on prefix/alias
    # verification before refresh_ssh_config or any broker dial is attempted.
    replacement_ctx = TrustedContext(
        config=SimpleNamespace(),  # type: ignore[arg-type]
        fleet=SimpleNamespace(),  # type: ignore[arg-type]
        user="vscode",
        workspace="/workspaces/repo",
        instance_id=_CID_B,
        handle="",
    )
    refresh_called = False

    def fail_refresh(*args: Any, **kwargs: Any) -> Any:
        nonlocal refresh_called
        refresh_called = True
        raise AssertionError("replacement container must never be refreshed")

    monkeypatch.setattr(session_host_ssh, "resolve_context", lambda *a: replacement_ctx)
    monkeypatch.setattr(session_host_ssh, "refresh_ssh_config", fail_refresh)
    drivers = SimpleNamespace(runtime_identity=lambda name: "docker")

    args = argparse.Namespace(
        name="repo-1",
        expected_instance=None,
        expected_runtime=None,
        expected_container_id_prefix=_CID_A[:12],
        host_alias=f"agent-container-repo-1-{_CID_A[:12]}",
    )
    with pytest.raises(RuntimeError, match="does not match expected prefix"):
        session_host_ssh.run(args, drivers, SimpleNamespace())
    assert refresh_called is False


def test_session_host_ssh_rejects_conflicting_pins_and_runtime_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    drivers = SimpleNamespace(runtime_identity=lambda name: "driver:other")
    conflicting = argparse.Namespace(
        name="repo-1",
        expected_instance=_CID_A,
        expected_runtime=None,
        expected_container_id_prefix=_CID_B[:12],
        host_alias=None,
    )
    with pytest.raises(RuntimeError, match="Conflicting container identity pins"):
        session_host_ssh.run(conflicting, drivers, SimpleNamespace())

    conflicting_alias = argparse.Namespace(
        name="repo-1",
        expected_instance=_CID_A,
        expected_runtime=None,
        expected_container_id_prefix=None,
        host_alias=f"agent-container-repo-1-{_CID_B[:12]}",
    )
    with pytest.raises(RuntimeError, match="Conflicting container identity pins"):
        session_host_ssh.run(conflicting_alias, drivers, SimpleNamespace())

    ctx = TrustedContext(
        config=SimpleNamespace(),  # type: ignore[arg-type]
        fleet=SimpleNamespace(),  # type: ignore[arg-type]
        user="vscode",
        workspace="/workspaces/repo",
        instance_id=_CID_A,
        handle="",
    )
    monkeypatch.setattr(session_host_ssh, "resolve_context", lambda *a: ctx)
    runtime_mismatch = argparse.Namespace(
        name="repo-1",
        expected_instance=_CID_A,
        expected_runtime="docker",
        expected_container_id_prefix=None,
        host_alias=f"agent-container-repo-1-{_CID_A[:12]}",
    )
    with pytest.raises(RuntimeError, match="runtime identity changed"):
        session_host_ssh.run(runtime_mismatch, drivers, SimpleNamespace())


def test_windows_broker_startup_serializes_by_immutable_container_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    locks_held: list[str] = []
    real_lock = transport._prepare_lock

    def tracking_lock(name: str, *args: Any, **kwargs: Any) -> Any:
        locks_held.append(name)
        return real_lock(name, *args, **kwargs)

    key_path = tmp_path / "id_ed25519"
    key_path.write_text("dummy", encoding="utf-8")
    (tmp_path / "repo-1.config").write_text("Host x\n", encoding="utf-8")

    monkeypatch.setattr(transport, "_SSH_DIR", tmp_path)
    monkeypatch.setattr(transport, "_prepare_lock", tracking_lock)
    monkeypatch.setattr(
        transport,
        "_run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    monkeypatch.setattr(transport, "_is_windows", lambda: True)
    monkeypatch.setattr(docker_proxy, "ensure_broker", lambda *args: 54321)

    transport.refresh_ssh_config(
        _CID_A,
        _CID_A,
        "vscode",
        expected_host_alias=f"agent-container-repo-1-{_CID_A[:12]}",
    )
    assert f"__broker-{_CID_A}__" in locks_held


def test_refresh_ssh_config_fails_closed_when_sshd_runtime_dir_cannot_be_restored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    (tmp_path / "id_ed25519").write_text("dummy", encoding="utf-8")
    (tmp_path / "repo-1.config").write_text("Host x\n", encoding="utf-8")
    broker_called = False

    def fail_broker(*args: Any) -> int:
        nonlocal broker_called
        broker_called = True
        return 54321

    monkeypatch.setattr(transport, "_SSH_DIR", tmp_path)
    monkeypatch.setattr(
        transport,
        "_run",
        lambda *a, **kw: SimpleNamespace(returncode=1, stdout="", stderr="sshd missing"),
    )
    monkeypatch.setattr(transport, "_is_windows", lambda: True)
    monkeypatch.setattr(docker_proxy, "ensure_broker", fail_broker)

    with pytest.raises(RuntimeError, match="could not restore /run/sshd"):
        transport.refresh_ssh_config(
            _CID_A,
            _CID_A,
            "vscode",
            expected_host_alias=f"agent-container-repo-1-{_CID_A[:12]}",
        )
    assert broker_called is False
