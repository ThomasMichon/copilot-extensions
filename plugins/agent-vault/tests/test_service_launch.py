"""The vault service starts through the shared resident-daemon launch."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import venv
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NoReturn

import agent_procutil
import pytest
from agent_procutil.daemon_instances import INSTANCE_ENV, REGISTRY_ENV, TEST_CONTEXT_ENV

from agent_vault import cli, config, configuration, configuration_scope, launch, service
from agent_vault.cache import CACHE_DIR_ENV
from agent_vault.read_client import ReadSession
from agent_vault.rendezvous import Endpoint


def _cache_args(argv: Sequence[str], root: Path) -> None:
    assert argv == ["-B"]
    assert not (Path(root) / "cache" / "python").exists()


def _startup_response(*, accepting_work: bool = True) -> dict[str, object]:
    return {
        "ok": True, "accepting_work": accepting_work,
        "serving_context": {
            "state": "verified", "context": "windows-interactive", "primary_at_start": "readable",
        },
    }


@pytest.fixture(autouse=True)
def isolate_resident_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launch, "request_interactive_owner", lambda: False)


@pytest.fixture
def recorded_spawns(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []
    monkeypatch.setattr(launch, "spawn_service", lambda args: calls.append(list(args)))
    monkeypatch.setattr(cli, "send_command", lambda *_a, **_k: _startup_response() if calls else None)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    monkeypatch.setattr("agent_vault.configuration.runtime_enabled", lambda: True)
    return calls


@pytest.mark.parametrize("windows", [False, True])
def test_withdrawn_activation_refuses_every_runtime_start_path(
    monkeypatch: pytest.MonkeyPatch, windows: bool, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "IS_WINDOWS", windows)
    monkeypatch.setattr("agent_vault.configuration.runtime_enabled", lambda: False)

    def forbidden(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("withdrawn activation must not touch service or database startup")

    monkeypatch.setattr(config, "resolve_context", forbidden)
    monkeypatch.setattr(cli, "_start_service_systemd", forbidden)
    monkeypatch.setattr(launch, "request_interactive_owner", forbidden)
    monkeypatch.setattr(launch, "spawn_service", forbidden)
    assert cli.start_service() is False
    assert "inactive" in capsys.readouterr().err


@pytest.mark.parametrize("windows", [True, False])
def test_start_service_launches_through_spawn_service(
    monkeypatch: pytest.MonkeyPatch, recorded_spawns: list[list[str]], windows: bool,
) -> None:
    monkeypatch.setattr(cli, "IS_WINDOWS", windows)
    assert cli.start_service(0) is True
    # Always in the foreground: spawn_daemon already detached it, and POSIX's
    # self-daemonize would move it to HOME with its output on /dev/null.
    # Always persistent: managed starts should not exit on 10m inactivity.
    assert recorded_spawns == [["--tcp-port", "0", "--foreground", "--persistent"]]


@pytest.mark.parametrize("configured_port,source,explicit", [
    (19999, "default", None),
    (19999, "global", None),
    (19999, "repo", None),
    (4242, "env", None),
    (4242, "repo", None),
    (19999, "default", 0),
])
def test_daemon_bind_default_always_uses_dynamic_loopback_port(
    monkeypatch: pytest.MonkeyPatch, recorded_spawns: list[list[str]],
    configured_port: int, source: str, explicit: int | None,
) -> None:
    from types import SimpleNamespace

    monkeypatch.delenv(config.BIND_PORT_ENV, raising=False)
    monkeypatch.setattr(
        config, "resolve_context",
        lambda: SimpleNamespace(port=configured_port, sources={"port": source}),
    )
    assert cli.start_service(explicit)
    assert recorded_spawns == [["--tcp-port", "0", "--foreground", "--persistent"]]


@pytest.mark.parametrize("static_port", [1, 4242, 19999])
def test_static_port_args_refuse_before_launch(
    recorded_spawns: list[list[str]], static_port: int,
) -> None:
    with pytest.raises(ValueError, match="Static TCP ports are not supported"):
        cli.start_service(static_port)
    with pytest.raises(ValueError, match="Static TCP ports are not supported"):
        cli.ensure_service(static_port)
    assert recorded_spawns == []


@pytest.mark.parametrize("value", ["-1", "1", "4343", "19999", "65536", "1.5", " 0", "０", ""])
@pytest.mark.parametrize("explicit_port", [None, 0])
def test_invalid_daemon_bind_default_refuses_before_launch(
    monkeypatch: pytest.MonkeyPatch, recorded_spawns: list[list[str]],
    value: str, explicit_port: int | None,
) -> None:
    from types import SimpleNamespace

    monkeypatch.setenv(config.BIND_PORT_ENV, value)
    monkeypatch.setattr(
        config, "resolve_context",
        lambda: SimpleNamespace(port=19999, sources={"port": "default"}),
    )
    with pytest.raises(ValueError, match="AGENT_VAULT_BIND_PORT"):
        cli.start_service(explicit_port)
    assert recorded_spawns == []


def test_invocation_contract_distinguishes_dynamic_loopback_only_capability() -> None:
    from agent_vault.invocation import invocation_contract

    capabilities = set(invocation_contract()["capabilities"])
    assert "dynamic-loopback-only-v1" in capabilities
    assert "daemon-bind-default-v1" in capabilities
    # Older runtimes advertising only daemon-bind-default-v1 must not qualify.
    legacy_capabilities = {"daemon-bind-default-v1"}
    assert "dynamic-loopback-only-v1" not in legacy_capabilities


def test_parse_service_arguments_rejects_static_tcp_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_vault import service_arguments

    monkeypatch.setattr("sys.argv", ["agent-vault-service", "--tcp-port", "0"])
    assert service_arguments.parse_service_arguments().tcp_port == 0
    monkeypatch.setattr("sys.argv", ["agent-vault-service", "--tcp-port", "19999"])
    with pytest.raises(SystemExit) as exc:
        service_arguments.parse_service_arguments()
    assert exc.value.code == 2


def test_start_service_waits_for_credential_work_admission(
    monkeypatch: pytest.MonkeyPatch, recorded_spawns: list[list[str]],
) -> None:
    monkeypatch.setattr(cli, "IS_WINDOWS", True)
    replies = iter((None, _startup_response(accepting_work=False), _startup_response()))
    seen: list[dict[str, object] | None] = []

    def ping(*args: object, **kwargs: object) -> dict[str, object] | None:
        response = next(replies)
        seen.append(response)
        return response

    monkeypatch.setattr(cli, "send_command", ping)
    assert cli.start_service(0)
    assert len(seen) == 3
    assert recorded_spawns == [["--tcp-port", "0", "--foreground", "--persistent"]]


@pytest.mark.parametrize(("host_owned", "attested"), [(True, False), (True, True), (False, False)])
def test_wsl_startup_and_installer_readiness_follow_selected_endpoint(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    host_owned: bool, attested: bool,
) -> None:
    from agent_vault import installer_readiness

    monkeypatch.setattr(cli, "IS_WINDOWS", False)
    monkeypatch.setattr(cli, "IS_WSL", True)
    monkeypatch.setattr(installer_readiness, "IS_WINDOWS", False)
    monkeypatch.setattr(configuration, "runtime_enabled", lambda: True)
    monkeypatch.setattr(
        config, "resolve_context",
        lambda **_kw: config.ResolvedVault(None, "fixture.kdbx", "", 19999, {"port": "default"}),
    )
    endpoint = (
        Endpoint("tcp", "127.0.0.1:10170", source="windows") if host_owned
        else Endpoint("unix", "/fixture/vault.sock", source="local")
    )
    monkeypatch.setattr(cli, "_discover_endpoint", lambda *_a, **_kw: endpoint)
    response = {**_startup_response(), "pid": 42, "cli": "locked", "_host_owned_selection": False}
    if not attested:
        response.pop("serving_context")

    monkeypatch.setattr(cli, "_send_tcp" if host_owned else "_send_socket", lambda *_a, **_kw: dict(response))
    monkeypatch.setattr(launch, "start_serialized", lambda *_a, **_kw: pytest.fail("spawned a new daemon"))
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    ready = not host_owned or attested
    assert cli.ensure_service() is ready
    if host_owned:
        assert cli.start_service(0) is ready
    assert cli.cmd_start(None) == (0 if ready else 1)
    output = capsys.readouterr()
    if not ready:
        assert "has not verified its serving context" in output.err
    assert cli.cmd_installer_readiness(None) == (0 if ready else 1)
    report = json.loads(capsys.readouterr().out)
    assert report["state"] == ("ready" if ready else "failed")


def test_wsl_read_retains_the_attested_windows_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_vault import extensions

    monkeypatch.setattr(cli, "IS_WINDOWS", False)
    monkeypatch.setattr(cli, "IS_WSL", True)
    registry = extensions.ExtensionRegistry()
    registry._loaded = True
    monkeypatch.setattr(extensions, "_REGISTRY", registry)
    endpoints = iter(Endpoint("tcp", f"127.0.0.1:{port}", source="windows") for port in (19071, 19072))
    monkeypatch.setattr(cli, "_discover_endpoint", lambda *_a, **_kw: next(endpoints))
    calls: list[tuple[str, int]] = []

    def send(request: dict[str, Any], _host: str, port: int, _timeout: float | None) -> dict[str, Any]:
        calls.append((request["action"], port))
        if request["action"] == "ping":
            return _startup_response() if port == 19071 else {"ok": True}
        assert port == 19071
        return {"ok": True, "value": "fixture-value"}

    monkeypatch.setattr(cli, "_send_tcp", send)
    context = config.ResolvedVault(None, "fixture.kdbx", "", 19999, {"port": "default"})
    with ReadSession(context=context).activate():
        assert cli.ensure_service()
        response = cli.send_command({"action": "get", "entry": "fixture"})
    assert response is not None and response["value"] == "fixture-value"
    assert calls == [("ping", 19071), ("get", 19071)]


@pytest.mark.parametrize("transport", ["pipe", "tcp"])
def test_native_windows_read_session_drops_unverified_peer(
    monkeypatch: pytest.MonkeyPatch, transport: str,
) -> None:
    from agent_vault import extensions
    from agent_vault.command_transport import use_key_sender
    from agent_vault.identity_key import IdentityKeyError
    from agent_vault.key_client import KeySession

    monkeypatch.setattr(cli, "IS_WINDOWS", True)
    monkeypatch.setattr(cli, "IS_WSL", False)
    registry = extensions.ExtensionRegistry()
    registry._loaded = True
    monkeypatch.setattr(extensions, "_REGISTRY", registry)
    address = r"\\.\pipe\vault-fixture" if transport == "pipe" else "127.0.0.1:19071"
    monkeypatch.setattr(cli, "_discover_endpoint", lambda *_a, **_kw: Endpoint(transport, address))
    responses: list[dict[str, Any]] = [_startup_response(), *({"ok": True} for _ in range(3))]

    def send(request: dict[str, Any], *_args: object) -> dict[str, Any]:
        assert request["action"] == "ping"
        return responses.pop(0)

    monkeypatch.setattr(cli, "pipe_send", lambda _address, request, timeout: send(request, timeout))
    monkeypatch.setattr(cli, "_send_tcp", send)
    context = config.ResolvedVault(None, "fixture.kdbx", "", 19999, {"port": "default"})
    session = ReadSession(context=context)
    with session.activate():
        assert cli._ready_for_work(cli.send_command({"action": "ping"}))
        assert not cli._ready_for_work(cli.send_command({"action": "ping"}))
        assert cli.send_command({"action": "get", "entry": "fixture"}) is None
    key_session = KeySession("identity-key-setup")
    key_session.context = context
    with key_session.activate(), use_key_sender(key_session.send), pytest.raises(
        IdentityKeyError, match="has not verified its serving context",
    ):
        cli.send_command({"action": "ping"}, timeout=5.0, strict_endpoint=True)
    assert not responses


def test_delayed_start_service_acquirer_rechecks_readiness_without_spawning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    monkeypatch.setattr("agent_vault.configuration.runtime_enabled", lambda: True)
    monkeypatch.setattr(cli, "_start_service_systemd", lambda: False)
    spawns: list[list[str]] = []
    monkeypatch.setattr(launch, "spawn_service", lambda args: spawns.append(list(args)))
    # Simulate another starter having completed and released the lock before
    # this delayed start_service() caller acquires it uncontended.
    monkeypatch.setattr(cli, "_startup_ping", _startup_response)

    assert cli.start_service(0) is True
    assert spawns == []


def test_slow_start_preserves_pending_ownership_across_caller_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    monkeypatch.setattr("agent_vault.configuration.runtime_enabled", lambda: True)
    monkeypatch.setattr(cli, "_start_service_systemd", lambda: False)
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    class _SlowChild:
        pid = os.getpid()

        def poll(self) -> None:
            return None

    spawns: list[list[str]] = []

    def fake_spawn(args: Sequence[str]) -> _SlowChild:
        spawns.append(list(args))
        return _SlowChild()

    monkeypatch.setattr(launch, "spawn_service", fake_spawn)

    # First caller's readiness poll expires while the spawned child is still booting.
    monkeypatch.setattr(cli, "_startup_ping", lambda: None)
    assert cli.start_service(0) is False
    assert spawns == [["--tcp-port", "0", "--foreground", "--persistent"]]
    assert (tmp_path / "startup-pending.json").is_file()

    # Second caller arrives before the slow child publishes its endpoint, must not
    # spawn a duplicate, and succeeds once the slow child becomes ready during wait.
    second_polls = iter((None, None, _startup_response()))
    monkeypatch.setattr(
        cli, "_startup_ping",
        lambda: next(second_polls, _startup_response()),
    )
    assert cli.ensure_service(0) is True
    assert len(spawns) == 1
    assert not (tmp_path / "startup-pending.json").exists()


def test_slow_start_retains_pending_record_when_accepting_work_false_times_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    monkeypatch.setattr("agent_vault.configuration.runtime_enabled", lambda: True)
    monkeypatch.setattr(cli, "_start_service_systemd", lambda: False)
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    class _SlowChild:
        pid = os.getpid()

        def poll(self) -> None:
            return None

    spawns: list[list[str]] = []

    def fake_spawn(args: Sequence[str]) -> _SlowChild:
        spawns.append(list(args))
        return _SlowChild()

    monkeypatch.setattr(launch, "spawn_service", fake_spawn)

    # Caller 1 spawns the slow child and times out while no endpoint responds.
    monkeypatch.setattr(cli, "_startup_ping", lambda: None)
    assert cli.start_service(0) is False
    assert len(spawns) == 1
    assert (tmp_path / "startup-pending.json").is_file()

    # Caller 2 sees ok=True with accepting_work=False until its wait expires;
    # the pending child record must remain intact because readiness failed.
    monkeypatch.setattr(cli, "_startup_ping", lambda: _startup_response(accepting_work=False))
    assert cli.start_service(0) is False
    assert len(spawns) == 1
    assert (tmp_path / "startup-pending.json").is_file()

    # Caller 3 sees a transient ping failure, then readiness; it must reuse the
    # live pending child instead of spawning a duplicate.
    caller3_polls = iter((None, None, _startup_response()))
    monkeypatch.setattr(
        cli, "_startup_ping",
        lambda: next(caller3_polls, _startup_response()),
    )
    assert cli.start_service(0) is True
    assert len(spawns) == 1
    assert not (tmp_path / "startup-pending.json").exists()


def test_dead_pending_start_record_is_cleared_so_next_caller_retries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    monkeypatch.setattr("agent_vault.configuration.runtime_enabled", lambda: True)
    monkeypatch.setattr(cli, "_start_service_systemd", lambda: False)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    (tmp_path / "startup-pending.json").write_text(
        json.dumps({"pid": os.getpid(), "birth": "stale-nonmatching-birth", "generation": "1.0.0"}),
        encoding="utf-8",
    )
    (tmp_path / "current-version").write_text("1.0.0\n", encoding="utf-8")

    spawns: list[list[str]] = []
    monkeypatch.setattr(launch, "spawn_service", lambda args: spawns.append(list(args)))
    monkeypatch.setattr(cli, "_startup_ping", lambda: _startup_response() if spawns else None)

    assert cli.start_service(0) is True
    assert spawns == [["--tcp-port", "0", "--foreground", "--persistent"]]
    assert not (tmp_path / "startup-pending.json").exists()


def test_pending_start_from_displaced_generation_does_not_suppress_successor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    monkeypatch.setattr("agent_vault.configuration.runtime_enabled", lambda: True)
    monkeypatch.setattr(cli, "_start_service_systemd", lambda: False)
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    class _AliveChild:
        pid = os.getpid()

        def poll(self) -> None:
            return None

    spawns: list[list[str]] = []

    def fake_spawn(args: Sequence[str]) -> _AliveChild:
        spawns.append(list(args))
        return _AliveChild()

    monkeypatch.setattr(launch, "spawn_service", fake_spawn)

    # Generation A starts, times out, and remains alive without publishing an endpoint.
    (tmp_path / "current-version").write_text("1.0.0\n", encoding="utf-8")
    monkeypatch.setattr(launch, "_launched_generation", lambda: "1.0.0")
    monkeypatch.setattr(cli, "_startup_ping", lambda: None)
    assert cli.start_service(0) is False
    assert len(spawns) == 1
    recorded = json.loads((tmp_path / "startup-pending.json").read_text(encoding="utf-8"))
    assert recorded["generation"] == "1.0.0"

    # An interrupted update selects generation B; B must not be suppressed by A's
    # live pending record, and must spawn and become ready cleanly.
    (tmp_path / "current-version").write_text("2.0.0\n", encoding="utf-8")
    monkeypatch.setattr(launch, "_launched_generation", lambda: "2.0.0")
    monkeypatch.setattr(
        cli, "_startup_ping",
        lambda: _startup_response() if len(spawns) >= 2 else None,
    )
    assert cli.ensure_service(0) is True
    assert len(spawns) == 2
    assert not (tmp_path / "startup-pending.json").exists()


def test_stale_caller_records_launched_generation_not_new_selection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    monkeypatch.setattr("agent_vault.configuration.runtime_enabled", lambda: True)
    monkeypatch.setattr(cli, "_start_service_systemd", lambda: False)
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    class _AliveChild:
        pid = os.getpid()

        def poll(self) -> None:
            return None

    spawns: list[list[str]] = []

    def fake_spawn(args: Sequence[str]) -> _AliveChild:
        spawns.append(list(args))
        return _AliveChild()

    monkeypatch.setattr(launch, "spawn_service", fake_spawn)

    # Selection has already moved to B, but a stale A caller starts with no B pending record.
    (tmp_path / "current-version").write_text("2.0.0\n", encoding="utf-8")
    monkeypatch.setattr(launch, "_launched_generation", lambda: "1.0.0")
    monkeypatch.setattr(cli, "_startup_ping", lambda: None)
    assert cli.start_service(0) is False
    assert len(spawns) == 1
    recorded = json.loads((tmp_path / "startup-pending.json").read_text(encoding="utf-8"))
    assert recorded["generation"] == "1.0.0"

    # A subsequent B caller must NOT treat the stale A child as a pending B launch.
    monkeypatch.setattr(launch, "_launched_generation", lambda: "2.0.0")
    monkeypatch.setattr(
        cli, "_startup_ping",
        lambda: _startup_response() if len(spawns) >= 2 else None,
    )
    assert cli.ensure_service(0) is True
    assert len(spawns) == 2
    assert not (tmp_path / "startup-pending.json").exists()


def test_selection_change_while_waiting_on_startup_lock_reads_new_generation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import threading
    from single_instance_lease.operation import OperationLock

    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    monkeypatch.setattr("agent_vault.configuration.runtime_enabled", lambda: True)
    monkeypatch.setattr(cli, "_start_service_systemd", lambda: False)
    (tmp_path / "current-version").write_text("1.0.0\n", encoding="utf-8")

    # Hold startup.lock while a queued caller waits, then switch current-version
    # to 2.0.0 and record a live pending child for 2.0.0 before releasing.
    holder = OperationLock(tmp_path / "startup.lock")
    holder.acquire()

    spawns: list[list[str]] = []
    monkeypatch.setattr(launch, "spawn_service", lambda args: spawns.append(list(args)))
    polls = iter((None, _startup_response()))
    monkeypatch.setattr(
        cli, "_startup_ping",
        lambda: next(polls, _startup_response()),
    )

    results: list[bool] = []
    errors: list[BaseException] = []

    def waiter() -> None:
        try:
            results.append(cli.start_service(0))
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=waiter)
    thread.start()
    try:
        time.sleep(0.15)
        (tmp_path / "current-version").write_text("2.0.0\n", encoding="utf-8")
        from agent_procutil._daemon_instance_identity import birth_identity

        (tmp_path / "startup-pending.json").write_text(
            json.dumps({
                "pid": os.getpid(),
                "birth": birth_identity(os.getpid()),
                "generation": "2.0.0",
            }),
            encoding="utf-8",
        )
    finally:
        holder.release()
    thread.join(timeout=10)

    assert not errors
    assert results == [True]
    # Waiter re-read generation 2.0.0 after acquiring the lock, matched the live
    # 2.0.0 pending child, and waited for readiness instead of spawning a duplicate.
    assert spawns == []
    assert not (tmp_path / "startup-pending.json").exists()


def test_concurrent_ensure_service_serializes_through_startup_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import threading

    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    monkeypatch.setattr("agent_vault.configuration.runtime_enabled", lambda: True)
    monkeypatch.setattr(cli, "IS_WSL", False)
    monkeypatch.setattr(cli, "_start_service_systemd", lambda: False)

    ready = threading.Event()
    spawns: list[list[str]] = []
    entered = threading.Barrier(4)

    def fake_ping() -> dict[str, object] | None:
        return _startup_response() if ready.is_set() else None

    def fake_spawn(args: Sequence[str]) -> None:
        spawns.append(list(args))
        time.sleep(0.15)
        ready.set()

    monkeypatch.setattr(cli, "_startup_ping", fake_ping)
    monkeypatch.setattr(launch, "spawn_service", fake_spawn)

    results: list[bool] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            entered.wait(timeout=5)
            results.append(cli.ensure_service(0))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not errors
    assert results == [True, True, True, True]
    assert spawns == [["--tcp-port", "0", "--foreground", "--persistent"]]


def test_concurrent_start_service_skips_duplicate_spawn_when_waiter_observes_ready(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import threading

    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    monkeypatch.setattr("agent_vault.configuration.runtime_enabled", lambda: True)
    monkeypatch.setattr(cli, "_start_service_systemd", lambda: False)

    ready = threading.Event()
    spawns: list[list[str]] = []
    entered = threading.Barrier(3)

    def fake_ping() -> dict[str, object] | None:
        return _startup_response() if ready.is_set() else None

    def fake_spawn(args: Sequence[str]) -> None:
        spawns.append(list(args))
        time.sleep(0.15)
        ready.set()

    monkeypatch.setattr(cli, "_startup_ping", fake_ping)
    monkeypatch.setattr(launch, "spawn_service", fake_spawn)

    results: list[bool] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            entered.wait(timeout=5)
            results.append(cli.start_service(0))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not errors
    assert results == [True, True, True]
    assert spawns == [["--tcp-port", "0", "--foreground", "--persistent"]]


@pytest.mark.parametrize("eventually_ready", (True, False))
def test_ensure_waits_for_transition_without_spawning_a_duplicate(
    monkeypatch: pytest.MonkeyPatch, recorded_spawns: list[list[str]], eventually_ready: bool,
) -> None:
    calls = []

    def ping(*args: object, **kwargs: object) -> dict[str, object]:
        calls.append(True)
        return _startup_response(accepting_work=eventually_ready and len(calls) >= 3)

    monkeypatch.setattr(cli, "send_command", ping)
    assert cli.ensure_service(0) is eventually_ready
    assert len(calls) == (3 if eventually_ready else 21)
    assert recorded_spawns == []


def test_app_footprint_skips_legacy_systemd_unit_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded_spawns: list[list[str]],
) -> None:
    import subprocess
    from types import SimpleNamespace

    app_root = tmp_path / ".copilot-extensions" / "apps" / "agent-vault"
    monkeypatch.setenv(config.HOME_ENV, str(app_root))
    monkeypatch.delenv(config.SYSTEMD_UNIT_ENV, raising=False)
    monkeypatch.delenv(config.BIND_PORT_ENV, raising=False)
    monkeypatch.setattr(cli, "IS_WINDOWS", False)
    monkeypatch.setattr(
        config, "resolve_context",
        lambda: SimpleNamespace(port=19999, sources={"port": "default"}),
    )
    systemctl_calls: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: object) -> SimpleNamespace:
        systemctl_calls.append(list(argv))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert cli.start_service() is True
    assert systemctl_calls == []
    assert recorded_spawns == [["--tcp-port", "0", "--foreground", "--persistent"]]


def test_app_footprint_honors_explicit_systemd_unit_and_legacy_keeps_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess
    from types import SimpleNamespace

    systemctl_calls: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: object) -> SimpleNamespace:
        systemctl_calls.append(list(argv))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(cli, "IS_WINDOWS", False)
    monkeypatch.setattr(cli, "_startup_ping", _startup_response)

    # Explicit AGENT_VAULT_SYSTEMD_UNIT still works on the application footprint.
    app_root = tmp_path / ".copilot-extensions" / "apps" / "agent-vault"
    monkeypatch.setenv(config.HOME_ENV, str(app_root))
    monkeypatch.setenv(config.SYSTEMD_UNIT_ENV, "copilot-agent-vault.service")
    assert cli._start_service_systemd() is True
    assert systemctl_calls == [
        ["systemctl", "--user", "is-enabled", "copilot-agent-vault.service"],
        ["systemctl", "--user", "start", "copilot-agent-vault.service"],
    ]

    # Legacy footprint with no env override still falls back to agent-vault.service.
    systemctl_calls.clear()
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path / ".agent-vault"))
    monkeypatch.delenv(config.SYSTEMD_UNIT_ENV, raising=False)
    assert cli._start_service_systemd() is True
    assert systemctl_calls[0] == ["systemctl", "--user", "is-enabled", "agent-vault.service"]



def test_windows_self_daemonize_launches_through_spawn_service(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(launch, "spawn_service", lambda args: calls.append(list(args)))
    service.daemonize_windows(["-m", "agent_vault.service", "--tcp-port", "4242", "-v"])
    assert calls == [["--tcp-port", "4242", "-v", "--foreground"]]


def test_spawn_service_runs_from_the_runtime_root_with_a_log(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    home = tmp_path / "vault-home"
    monkeypatch.setenv(config.HOME_ENV, str(home))
    seen: dict[str, Any] = {}
    process = object()

    def _fake_spawn_daemon(argv: list[str], **kwargs: Any) -> object:
        seen.update(argv=list(argv), **kwargs)
        return process

    monkeypatch.setattr(launch, "spawn_daemon", _fake_spawn_daemon)
    assert launch.spawn_service(["--foreground"]) is process
    root = home.resolve()
    assert root.is_dir()
    _cache_args(seen["argv"][1:2], root)
    assert seen["argv"][2] == "-c"
    assert seen["argv"][4:] == [
        str(Path(launch.__file__).resolve().parent.parent), "--foreground",
        "--configuration-root", str(Path.cwd()),
    ]
    assert seen["cwd"] == root
    assert seen["log_path"] == root / launch.SERVICE_STDIO_LOG
    # The service always ran inside its caller's Job before: keep it running
    # there (logged) when that Job forbids breakaway.
    assert seen["contained_fallback"] is True
    assert seen.get("breakaway", True) is True


def test_spawn_service_is_the_shared_primitive() -> None:
    assert vars(launch)["spawn_daemon"] is agent_procutil.spawn_daemon


@pytest.mark.skipif(os.name != "nt", reason="Windows native start/status fallback")
@pytest.mark.parametrize("action", ["start", "status"])
def test_native_action_uses_active_profile_not_unbuilt_desire(tmp_path: Path, action: str) -> None:
    shell = shutil.which("pwsh") or shutil.which("powershell")
    assert shell, "the selected native control requires PowerShell"
    root = tmp_path / "vault"
    active = root / "versions" / "1.0.0+ssh"
    venv.EnvBuilder(with_pip=False).create(active)
    package = active / "Lib" / "site-packages" / "agent_vault"
    package.mkdir()
    (package / "__init__.py").write_text("")
    probe = (
        "import json,sys\n"
        "print(json.dumps({'arguments':sys.argv[1:],'runtime':sys.prefix}))\n"
    )
    (package / "__main__.py").write_text(probe)
    (package / "service.py").write_text(probe)
    (package / "configuration.py").write_text(
        "def service_configuration_snapshot(project):\n"
        "    return {'root':'fixture','config':'fixture'}\n",
    )
    (root / "current-version").write_text(active.name)
    desire = root / "runtime-profile.json"
    desire.write_text("unbuilt desired profile must not select execution")
    before = {path: path.read_bytes() for path in (desire, root / "current-version")}
    resolver = root / "bin" / "resolve-runtime.ps1"
    resolver.parent.mkdir()
    resolver.write_text(
        "param($TraceMode)\n"
        "if ($TraceMode -cne 'read-only') { throw 'unexpected resolver mutation' }\n"
        f"$AgentRtPy = '{str(active / 'Scripts' / 'python.exe')}'\n",
    )
    runner = tmp_path / "action.ps1"
    runner.write_text(r"""
param($Source, $Root, $Action)
$tokens=$null; $errors=$null
$ast=[Management.Automation.Language.Parser]::ParseFile($Source,[ref]$tokens,[ref]$errors)
foreach($name in @('Get-VaultServiceConfiguration','Get-ActiveVaultPython','Invoke-Start','Invoke-Status')) {
    $node=$ast.FindAll({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst]},$true) |
        Where-Object Name -eq $name | Select-Object -First 1
    if (-not $node) { throw "missing native function $name" }
    Invoke-Expression $node.Extent.Text
}
function Get-ScheduledTask {}
function Test-KeePassXCCli { return $false }
function Write-Ok($message) { Write-Output $message }
function Write-Fail($message) { throw $message }
function Write-Skip($message) {}
function Write-Warn($message) {}
$InstallDir=$Root
$LinkPython=Join-Path $Root 'versions\unbuilt\Scripts\python.exe'
$Binstub=$BinstubPs1=$BinstubCmd=Join-Path $Root 'absent-binstub'
$TaskName='fixture'
$env:AGENT_RT_ROOT='retained-root'
[void](Get-ActiveVaultPython)
if ($env:AGENT_RT_ROOT -cne 'retained-root') { throw 'resolver changed caller context' }
if ($Action -eq 'start') { Invoke-Start } else { Invoke-Status }
""", encoding="utf-8")
    result = subprocess.run(
        [shell, "-NoLogo", "-NoProfile", "-File", str(runner),
         str(Path(__file__).resolve().parents[1] / "scripts" / "install.ps1"),
         str(root), action],
        capture_output=True, text=True, timeout=20, **agent_procutil.no_window_kwargs(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    observed = json.loads(next(line for line in result.stdout.splitlines() if line.startswith("{")))
    assert observed == {
        "arguments": (
            ["--ensure-selected", "--configuration-root", "fixture"]
            if action == "start" else ["--ping"]
        ),
        "runtime": str(active),
    }
    assert {path: path.read_bytes() for path in before} == before


@pytest.mark.parametrize("linked", ["home", "parent"])
def test_linked_home_refuses_before_any_launch_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: str,
) -> None:
    target = tmp_path / "selected-target"
    target.mkdir()
    alias = tmp_path / "vault-home"
    try:
        alias.symlink_to(target, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"native directory symlink unavailable: {error}")
    selected = alias if linked == "home" else alias / "runtime"
    monkeypatch.setenv(config.HOME_ENV, str(selected))
    monkeypatch.setenv(REGISTRY_ENV, str(tmp_path / "registry"))
    monkeypatch.delenv(INSTANCE_ENV, raising=False)
    monkeypatch.delenv(TEST_CONTEXT_ENV, raising=False)
    monkeypatch.setattr(
        subprocess, "Popen", lambda *_a, **_k: pytest.fail("redirected home reached process creation"),
    )
    with pytest.raises(OSError, match="redirected"):
        launch.spawn_service(["--foreground"])
    assert config.home_dir() == selected
    assert not list(target.iterdir())


@pytest.mark.parametrize("shadowed", [False, True])
def test_vendored_service_imports_its_own_package_from_runtime_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, shadowed: bool,
) -> None:
    packages = tmp_path / "vendored packages"
    package = packages / "agent_vault"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "service.py").write_text(
        "import json, os, sys\n"
        "print(json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd(), "
        "'module': __file__, 'cached': __cached__, 'cache': sys.pycache_prefix}))\n",
        encoding="utf-8",
    )
    home = tmp_path / "runtime home"
    home.mkdir()
    if shadowed:
        shadow = home / "agent_vault"
        shadow.mkdir()
        (shadow / "__init__.py").write_text(
            "raise RuntimeError('runtime cwd must not select the service package')\n",
            encoding="utf-8",
        )
    caller = tmp_path / "foreign caller"
    caller.mkdir()
    monkeypatch.chdir(caller)
    monkeypatch.setenv(config.HOME_ENV, str(home))
    monkeypatch.setattr(launch, "__file__", str(package / "launch.py"))
    command: list[str] = []
    overrides: dict[str, str] = {}

    def capture(
        argv: list[str], *, env_overrides: dict[str, str], **_kwargs: object,
    ) -> None:
        command.extend(argv)
        overrides.update(env_overrides)

    monkeypatch.setattr(launch, "spawn_daemon", capture)
    args = ["--foreground", "--probe-value", "value with spaces"]
    launch.spawn_service(args)
    _cache_args(command[1:2], home)
    env = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith("PYTHON")
    }
    env.update(overrides)
    before = {path: path.read_bytes() for path in package.rglob("*") if path.is_file()}
    for _ in range(2):
        result = subprocess.run(
            [command[0], "-S", *command[1:]], cwd=home, env=env,
            capture_output=True, text=True, timeout=10,
            **agent_procutil.no_window_kwargs(),
        )
        assert result.returncode == 0, result.stderr
        observed = json.loads(result.stdout)
        assert observed["argv"] == [*args, "--configuration-root", str(caller)]
        assert Path(observed["cwd"]) == home.resolve()
        assert Path(observed["module"]).resolve() == (package / "service.py").resolve()
        assert {path: path.read_bytes() for path in package.rglob("*") if path.is_file()} == before
        assert observed["cache"] is None
        cached = Path(observed["cached"])
        assert not cached.exists()
        assert not (home / "cache").exists()


@pytest.mark.skipif(os.name != "nt", reason="Actual Windows service launcher template")
@pytest.mark.parametrize("supports_context", [False, True])
@pytest.mark.parametrize("shell", ["pwsh", "powershell"])
def test_generated_task_launcher_routes_late_imports_outside_the_slot(
    tmp_path: Path, supports_context: bool, shell: str,
) -> None:
    root = tmp_path / "vault home-\u03bb"
    slot = root / "versions/1.0.0"
    uv = shutil.which("uv")
    assert uv, "native Windows service controls require prepared uv"
    prepared = subprocess.run(
        [uv, "python", "find", "--no-project", "--system", "--managed-python",
         "--no-python-downloads", "cpython@3.12.16"],
        capture_output=True, text=True, timeout=15, **agent_procutil.no_window_kwargs(),
    )
    assert prepared.returncode == 0, prepared.stderr
    subprocess.run(
        [uv, "venv", "--no-project", "--python", prepared.stdout.strip(),
         "--no-python-downloads", str(slot)],
        check=True, capture_output=True, text=True, timeout=15,
        **agent_procutil.no_window_kwargs(),
    )
    (root / "bin").mkdir()
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    for name in ("bootstrap-uv.ps1", "bootstrap-capture.ps1", "bootstrap-capture.exe"):
        shutil.copyfile(scripts / name, root / "bin" / name)
    site = slot / "Lib/site-packages"
    for name in ("agent_vault", "zdd"):
        package = site / name
        package.mkdir()
        (package / "__init__.py").write_text("", encoding="utf-8")
    (site / "zdd/private_peer.py").write_text("VALUE = 42\n", encoding="utf-8")
    if supports_context:
        (site / "agent_vault/service_arguments.py").write_text("", encoding="utf-8")
    (site / "agent_vault/service.py").write_text(
        "import json,os,sys\nfrom zdd import private_peer\n"
        "print(json.dumps({'args':sys.argv[1:],'cache':sys.pycache_prefix,"
        "'cached':private_peer.__cached__,'value':private_peer.VALUE,"
        "'config':os.environ.get('AGENT_VAULT_CONFIG')}))\n",
        encoding="utf-8",
    )
    source = (Path(__file__).resolve().parents[1] / "scripts/install.ps1").read_text(encoding="utf-8")
    start = source.index(
        '$launcherBody = @"',
        source.index("function Publish-VaultServiceLauncher"),
    )
    ending = 'Publish-RuntimeHelperFile -Content $launcherBody -Destination $TaskLauncher'
    body_end = source.index('\n"@\n', start) + len('\n"@\n')
    emission = source[start:body_end] + ending
    publisher_start = source.index("function Get-VaultLauncherBytes {")
    publisher = source[publisher_start:source.index("\nfunction Publish-VaultServiceLauncher")]
    values = {
        "InstallDir": root, "RunDir": root / "run", "SocketPath": root / "run/socket",
        "PipePath": "fixture-pipe", "PidFile": root / "run/pid", "LogFile": root / "logs/service.log",
        "TaskName": "FixtureVault", "installationId": "", "portDirective": "",
        "TaskLauncher": root / "service.ps1", "LinkPython": slot / "Scripts/python.exe",
        "missingResolver": "$_py = '" + str(slot / "Scripts/python.exe").replace("'", "''") + "'",
        "resolverMode": "",
        "requireAppRoot": "",
        "serviceConfigurationRoot": tmp_path / "configuration-\u03bb",
        "serviceConfigurationPath": tmp_path / "selected-\u03bb.json",
        "uv": uv,
    }
    harness = tmp_path / "publish-service.ps1"
    harness.write_text(
        "$ErrorActionPreference='Stop'\n$utf8NoBom=[Text.UTF8Encoding]::new($false)\n"
        + "\n".join(
            "$" + name + "='" + str(value).replace("'", "''") + "'"
            for name, value in values.items()
        )
        + "\n" + publisher + "\n" + emission + "\n& $TaskLauncher --cache-probe\nexit $LASTEXITCODE\n",
        encoding="utf-8-sig",
    )
    host = shutil.which(shell)
    assert host, "native PowerShell is required"
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("PYTHON")}
    before = {path: path.read_bytes() for path in slot.rglob("*") if path.is_file()}
    for _ in range(2):
        result = subprocess.run(
            [host, "-NoProfile", "-File", str(harness)], env=env,
            capture_output=True, text=True, timeout=15, **agent_procutil.no_window_kwargs(),
        )
        assert result.returncode == 0, result.stderr
        observed = json.loads(result.stdout)
        assert observed["args"] == [
            "--foreground", "--persistent",
            *(["--configuration-root", str(tmp_path / "configuration-\u03bb")] if supports_context else []),
            "--cache-probe",
        ]
        assert observed["value"] == 42
        assert observed["config"] == str(tmp_path / "selected-\u03bb.json")
        assert {path: path.read_bytes() for path in slot.rglob("*") if path.is_file()} == before
        assert observed["cache"] is None
        cached = Path(observed["cached"])
        assert not cached.exists()
        assert not (root / "cache").exists()
    module = site / "zdd/private_peer.py"
    module_stat = module.stat()
    module.write_text("VALUE = 84\n", encoding="utf-8")
    os.utime(module, ns=(module_stat.st_atime_ns, module_stat.st_mtime_ns))
    result = subprocess.run(
        [host, "-NoProfile", "-File", str(harness)], env=env,
        capture_output=True, text=True, timeout=15, **agent_procutil.no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout)
    assert observed["value"] == 84 and not Path(observed["cached"]).exists()

    helper = site / "agent_procutil"
    shutil.copytree(
        Path(agent_procutil.__file__).parent, helper, ignore=shutil.ignore_patterns("__pycache__"),
    )
    (slot / ".install-complete.json").write_text(json.dumps({
        "version": slot.name, "completed_at": "fixture", "pid": 0, "payload_hash": "a" * 64,
    }), encoding="utf-8")
    record = site / "fixture.dist-info" / "RECORD"
    record.parent.mkdir()
    record.write_text("fixture.py,sha256=" + "a" * 43 + ",1\n", encoding="utf-8")
    cache_base = tmp_path / "user-cache"
    env["LOCALAPPDATA"] = str(cache_base)
    caches = []
    for _ in range(2):
        result = subprocess.run(
            [host, "-NoProfile", "-File", str(harness)], env=env,
            capture_output=True, text=True, timeout=15, **agent_procutil.no_window_kwargs(),
        )
        assert result.returncode == 0, result.stderr
        observed = json.loads(result.stdout)
        cached = Path(observed["cached"])
        assert cached.is_relative_to(Path("\\\\?\\" + str(cache_base)))
        assert cached.is_file()
        caches.append(cached)
    assert caches[0] == caches[1]
    assert not (root / "cache").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux systemd service entrypoint")
@pytest.mark.parametrize("provider", ["absent", "legacy", "managed"])
def test_posix_service_entrypoint_consumes_complete_cache_policy(tmp_path: Path, provider: str) -> None:
    root = tmp_path / "vault root"
    slot = root / "versions" / "1.0.0"
    venv.EnvBuilder(with_pip=False).create(slot)
    python = slot / "bin" / "python"
    site = slot / f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
    package = site / "agent_vault"
    package.mkdir()
    (package / "__init__.py").write_text("VALUE = 42\n", encoding="utf-8")
    (package / "service.py").write_text(
        "import agent_vault, json, sys\n"
        "print(json.dumps([agent_vault.VALUE, agent_vault.__cached__, "
        "sys.dont_write_bytecode, sys.argv[1:]]))\n"
        "raise SystemExit(19)\n", encoding="utf-8",
    )
    if provider != "absent":
        helper = site / "agent_procutil"
        shutil.copytree(
            Path(agent_procutil.__file__).parent, helper,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        if provider == "legacy":
            (helper / "python_cache.py").write_text(
                "def cache_arguments(*args, **kwargs):\n"
                "    raise AssertionError('legacy allocation must not run')\n", encoding="utf-8",
            )
    (slot / ".install-complete.json").write_text(json.dumps({
        "version": slot.name, "completed_at": "fixture", "pid": 0, "payload_hash": "a" * 64,
    }), encoding="utf-8")
    record = site / "fixture.dist-info" / "RECORD"
    record.parent.mkdir()
    record.write_text("fixture.py,sha256=" + "a" * 43 + ",1\n", encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    cache_base = home / "Library" / "Caches" if sys.platform == "darwin" else tmp_path / "user cache"
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("PYTHON")}
    env.update(HOME=str(home), USERPROFILE=str(home), XDG_CACHE_HOME=str(cache_base))
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    support = root / "bin"
    support.mkdir()
    for name in (
        "vault-service.sh", "vault-cache-service.sh", "bootstrap-uv.sh",
        "native_owned.sh", "daemon_instance_runtime.pyz",
    ):
        shutil.copyfile(scripts / name, support / name)
    uv = tmp_path / "fixture-uv"
    expected_uv = shlex.quote(
        "python find --no-project --managed-python --no-python-downloads " + str(python)
    )
    uv.write_text(
        "#!/bin/sh\n"
        f'test "$*" = {expected_uv} || exit 91\n'
        f"printf '%s\\n' {shlex.quote(str(python))}\n", encoding="utf-8",
    )
    uv.chmod(0o755)
    (support / "vault-service-uv").write_text(str(uv), encoding="utf-8")
    launcher = support / "vault-service.sh"
    caches = []
    for _ in range(2):
        result = subprocess.run(
            ["/bin/sh", str(launcher), str(python), str(root), "argument with spaces"],
            cwd=root, env=env, capture_output=True, text=True, timeout=15,
        )
        assert result.returncode == 19, result.stderr
        value, cached, readonly, arguments = json.loads(result.stdout)
        assert value == 42 and arguments == ["argument with spaces"]
        assert readonly is (provider != "managed")
        cache = Path(cached)
        assert not (root / "cache").exists()
        if provider == "managed":
            assert cache.is_file() and cache.is_relative_to(cache_base)
            caches.append(cache)
        else:
            assert not cache.exists() and not cache_base.exists()
    if caches:
        assert caches[0] == caches[1]
    assert not list(package.rglob("*.pyc"))


def test_relative_home_override_is_passed_resolved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # The service runs from its root: a relative override inherited as-is
    # would resolve to <home>/<home> there, apart from the clients' copy.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(config.HOME_ENV, "state")
    seen: dict[str, Any] = {}
    monkeypatch.setattr(launch, "spawn_daemon", lambda argv, **kw: seen.update(kw))
    launch.spawn_service(["--foreground"])
    root = (tmp_path / "state").resolve()
    assert seen["cwd"] == root
    assert seen["env_overrides"][config.HOME_ENV] == str(root)


def test_service_launch_captures_qualified_discovery_before_changing_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = tmp_path / "base"
    caller = base / "worktree"
    caller.mkdir(parents=True)
    home = tmp_path / "state"
    monkeypatch.chdir(caller)
    monkeypatch.setenv(config.HOME_ENV, str(home))
    monkeypatch.setattr(configuration, "owner_report", lambda root: {
        "schema": "agent-worktrees.configuration", "version": 1,
        "context": {
            "repository_id": "fixture", "execution_machine": "fixture",
            "installation_cell": "fixture", "binding": "unbound", "base_root": str(base),
        },
    })
    seen: dict[str, Any] = {}
    monkeypatch.setattr(launch, "spawn_daemon", lambda argv, **kwargs: seen.update(argv=argv, **kwargs))
    launch.spawn_service(["--foreground"])
    assert seen["cwd"] == home
    assert seen["argv"][-2:] == ["--configuration-root", str(caller)]


def test_service_snapshot_preserves_relative_selected_config_and_unicode_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "configuration-\u03bb"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setattr(configuration, "owner_report", lambda root: None)
    monkeypatch.setenv(config.CONFIG_ENV, "selected.json")
    assert configuration.service_configuration_snapshot(str(root)) == {
        "root": str(root), "config": str(root / "selected.json"),
    }


def test_bound_service_uses_persisted_nondefault_activation_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    caller, discovery, state = (tmp_path / name for name in ("caller", "discovery", "state"))
    caller.mkdir()
    discovery.mkdir()
    state.mkdir()
    selected = caller / "selected.json"
    selected.write_text('{"enabled":true}', encoding="utf-8")
    monkeypatch.setattr(configuration, "owner_report", lambda root: None)
    monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", None)
    monkeypatch.setenv(config.CONFIG_ENV, "selected.json")
    monkeypatch.chdir(caller)
    snapshot = configuration.service_configuration_snapshot(str(discovery))
    assert snapshot == {"root": str(discovery), "config": str(selected)}
    monkeypatch.setenv(config.CONFIG_ENV, snapshot["config"])
    config.bind_service_configuration(snapshot["root"])
    monkeypatch.chdir(state)
    assert configuration.runtime_enabled() is True
    selected.write_text('{"enabled":false}', encoding="utf-8")
    assert configuration.runtime_enabled() is False


@pytest.mark.parametrize("root", ["relative", "absent"])
def test_service_configuration_binding_rejects_invalid_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root: str,
) -> None:
    monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", None)
    selected = root if root == "relative" else str(tmp_path / "absent")
    with pytest.raises(ValueError, match="existing absolute directory"):
        config.bind_service_configuration(selected)


def test_bound_service_configuration_survives_state_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    base, state = tmp_path / "base", tmp_path / "state"
    base.mkdir()
    state.mkdir()
    (base / ".agent-vault.json").write_text('{"enabled":true,"group":"configured"}')
    monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", None)
    monkeypatch.setattr(configuration, "owner_report", lambda root: None)
    monkeypatch.setenv(config.CONFIG_ENV, str(tmp_path / "absent.json"))
    config.bind_service_configuration(str(base))
    monkeypatch.chdir(state)
    assert configuration.runtime_enabled() is True
    assert config.resolve_context(strict=True).group == "configured"
    (base / ".agent-vault.json").write_text('{"enabled":false}')
    assert configuration.runtime_enabled() is False
    (base / ".agent-vault.json").write_text('{"enabled":"invalid"}')
    with pytest.raises(RuntimeError, match="enabled must be a boolean"):
        configuration.runtime_enabled()


@pytest.mark.parametrize("current", ["rebound", "refused", "foreign"])
def test_resident_binding_requeries_same_cell_inherited_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, current: str,
) -> None:
    base, old, new, state = (tmp_path / name for name in ("base", "old", "new", "state"))
    for root in (base, old, new, state):
        root.mkdir()
    (old / ".agent-vault.json").write_text('{"enabled":true}', encoding="utf-8")
    (new / ".agent-vault.json").write_text('{"enabled":false}', encoding="utf-8")
    cell = tmp_path / "marketplaces" / "fixture"
    own = cell / "plugins" / "agent-vault"
    (cell / "plugins" / "agent-worktrees").mkdir(parents=True)
    report = {
        "schema": "agent-worktrees.configuration", "version": 1,
        "context": {
            "repository_id": "fixture", "execution_machine": "fixture",
            "installation_cell": str(cell), "binding": "bound",
            "base_root": str(base), "knowledge_root": str(old),
        },
    }
    fresh = json.loads(json.dumps(report))
    fresh["context"]["knowledge_root"] = str(new)
    if current == "foreign":
        fresh["context"]["installation_cell"] = str(tmp_path / "foreign")
    monkeypatch.setenv("AGENT_RT_ROOT", str(own))
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(own / "install.json"))
    monkeypatch.setenv("AGENT_CONFIGURATION_CONTEXT", json.dumps(report))
    monkeypatch.setenv(config.CONFIG_ENV, str(tmp_path / "absent.json"))
    monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", None)
    monkeypatch.setattr(configuration._peer_launch, "validate_owner", lambda *args: {
        "cellRoot": str(cell), "pluginRoot": str(own),
    })
    monkeypatch.setattr(configuration._peer_launch, "launch_prefix", lambda *args: ["qualified-peer"])
    calls = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        assert argv == ["qualified-peer", "state-root", "--configuration", "--json"]
        assert kwargs["cwd"] == base
        assert "AGENT_CONFIGURATION_CONTEXT" not in kwargs["env"]
        calls.append(argv)
        return subprocess.CompletedProcess(
            argv, 126 if current == "refused" else 0,
            json.dumps(fresh).encode("utf-8"), b"",
        )

    monkeypatch.setattr(subprocess, "run", run)
    assert configuration.runtime_enabled(str(base)) is True
    assert calls == []
    config.bind_service_configuration(str(base))
    monkeypatch.chdir(state)
    if current == "rebound":
        assert configuration.runtime_enabled() is False
    else:
        with pytest.raises(ValueError):
            configuration.runtime_enabled()
    assert len(calls) == 1


def test_extension_source_keeps_unbound_default_and_uses_bound_service_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_vault import extensions

    calls = []

    class Registry:
        def collect_config(self, cwd: str | None) -> dict[str, object]:
            calls.append(cwd)
            return {}

    monkeypatch.setattr(extensions, "get_registry", lambda: Registry())
    monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", None)
    config._ext_config(None)
    config.bind_service_configuration(str(tmp_path))
    config._ext_config(None)
    config._ext_config("explicit")
    assert calls == [None, str(tmp_path), "explicit"]


def test_unset_home_override_stays_unset(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Its presence selects the cache location, so legacy mode must not gain it.
    monkeypatch.delenv(config.HOME_ENV, raising=False)
    monkeypatch.setattr(launch, "service_root", lambda: tmp_path)
    seen: dict[str, Any] = {}
    monkeypatch.setattr(launch, "spawn_daemon", lambda argv, **kw: seen.update(kw))
    launch.spawn_service(["--foreground"])
    assert config.HOME_ENV not in seen["env_overrides"]


def test_relative_path_overrides_are_passed_resolved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(launch, "service_root", lambda: tmp_path / "root")
    relative = {
        config.CONFIG_ENV: "settings.json", config.RUN_DIR_ENV: "run",
        config.PID_ENV: "vault.pid", config.LOG_ENV: "vault.log", config.SOCKET_ENV: "vault.sock",
        CACHE_DIR_ENV: "cache", "KPDB": "vault.kdbx", "AGENT_VAULT_KEK_DIR": "keys",
        "AGENT_VAULT_WINDOWS_RUN_DIR": "winrun", "AGENT_VAULT_CORE_RUN_DIR": "corerun",
    }
    for name, value in relative.items():
        monkeypatch.setenv(name, value)
    seen: dict[str, Any] = {}
    monkeypatch.setattr(launch, "spawn_daemon", lambda argv, **kw: seen.update(kw))
    launch.spawn_service(["--foreground"])
    for name, value in relative.items():
        assert seen["env_overrides"][name] == str(tmp_path / value)


def test_unset_path_overrides_stay_unset(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in launch._PATH_OVERRIDES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(launch, "service_root", lambda: tmp_path)
    seen: dict[str, Any] = {}
    monkeypatch.setattr(launch, "spawn_daemon", lambda argv, **kw: seen.update(kw))
    launch.spawn_service(["--foreground"])
    assert not set(launch._PATH_OVERRIDES) & set(seen["env_overrides"])


def test_relative_database_path_is_absolute_before_any_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # Requests carry the client's kpdb; the service resolves it from its own
    # runtime root, so a relative one must already be absolute.
    monkeypatch.chdir(tmp_path)
    assert config._expand_kpdb("vault.kdbx") == str(tmp_path / "vault.kdbx")
    assert config._expand_kpdb("db/vault.kdbx", base_dir=tmp_path / "repo") == str(
        tmp_path / "repo" / "db" / "vault.kdbx"
    )


@pytest.mark.parametrize("value", ["~/vault.kdbx", "$VAULT_TEST_ROOT/vault.kdbx"])
def test_path_overrides_are_expanded_before_they_are_resolved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: str,
) -> None:
    # `abspath("~/x")` would name `<caller>/~/x`: expand as the readers do first.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("VAULT_TEST_ROOT", str(tmp_path / "home"))
    monkeypatch.setenv("KPDB", value)
    monkeypatch.setattr(launch, "service_root", lambda: tmp_path / "root")
    seen: dict[str, Any] = {}
    monkeypatch.setattr(launch, "spawn_daemon", lambda argv, **kw: seen.update(kw))
    launch.spawn_service(["--foreground"])
    assert seen["env_overrides"]["KPDB"] == str(tmp_path / "home" / "vault.kdbx")


@pytest.mark.parametrize("value", ["~/cache", "$VAULT_TEST_ROOT/cache"])
def test_non_database_overrides_are_resolved_raw_like_their_readers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: str,
) -> None:
    # The cache reader takes the raw path (`<caller>/~/cache`); expanding it for
    # the service alone would split the client and service credential caches.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("VAULT_TEST_ROOT", str(tmp_path / "home"))
    monkeypatch.setenv(CACHE_DIR_ENV, value)
    monkeypatch.setattr(launch, "service_root", lambda: tmp_path / "root")
    seen: dict[str, Any] = {}
    monkeypatch.setattr(launch, "spawn_daemon", lambda argv, **kw: seen.update(kw))
    launch.spawn_service(["--foreground"])
    client_view = str(Path(os.environ[CACHE_DIR_ENV]).absolute())
    assert seen["env_overrides"][CACHE_DIR_ENV] == client_view
    assert client_view == str(tmp_path / value)


@pytest.mark.parametrize("layout", ["flat", "registry"])
def test_global_config_relative_database_survives_the_service_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, layout: str,
) -> None:
    # A request that omits kpdb makes the service resolve the configured
    # default from its own runtime root; it must name the client's database.
    settings = tmp_path / "settings" / "config.json"
    settings.parent.mkdir()
    data: dict[str, Any] = (
        {"kpdb": "vault.kdbx"} if layout == "flat"
        else {"vaults": {"main": {"kpdb": "vault.kdbx"}}, "default_vault": "main"}
    )
    settings.write_text(json.dumps(data), encoding="utf-8")
    for name in ("KPDB", "AGENT_VAULT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(config.CONFIG_ENV, str(settings))
    monkeypatch.setattr(config, "_ext_config", lambda cwd: {})
    expected = str(tmp_path / "settings" / "vault.kdbx")
    for cwd in ("client", "service-root"):
        (tmp_path / cwd).mkdir()
        monkeypatch.chdir(tmp_path / cwd)
        assert config.resolve_kpdb(required=False) == expected


@pytest.mark.parametrize("given", ["vault.kdbx", "~/vault.kdbx"])
def test_vault_add_keeps_a_relative_database_at_the_callers_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, given: str,
) -> None:
    # Settings resolve relative paths against their own directory, so `vault
    # add` anchors a relative path at the caller's cwd before saving it; a
    # home-relative path is stored as given and expanded on read.
    settings = tmp_path / "settings" / "config.json"
    settings.parent.mkdir()
    (tmp_path / "caller").mkdir()
    (tmp_path / "elsewhere").mkdir()
    for name in ("KPDB", "AGENT_VAULT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(config.CONFIG_ENV, str(settings))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setattr(config, "_ext_config", lambda cwd: {})
    monkeypatch.chdir(tmp_path / "caller")
    args = type("Args", (), {"name": "example", "kpdb": given, "group": None, "port": None})()
    assert cli.cmd_vault_add(args) == 0
    monkeypatch.chdir(tmp_path / "elsewhere")
    expected = tmp_path / ("caller" if given == "vault.kdbx" else "home") / "vault.kdbx"
    assert config.resolve_kpdb(required=False) == str(expected)
