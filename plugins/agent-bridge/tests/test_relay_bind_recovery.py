"""Credential relay activation, promotion, and consumer-visible readiness."""

from __future__ import annotations

import asyncio
import errno
import os
import socket
from argparse import Namespace
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from credential_relay import CredentialRelayServer
from credential_relay.http_sources import HttpSourceRegistry
from fastapi import FastAPI
from zdd import breadcrumb, cutover, diagnostics, process_exit, routing

from agent_bridge import (
    __main__ as cli, __version__, adoption_diagnostics, agent_registry, app as app_module,
    auto_adopt, config, daemon_skew, http_provider_sources, relay_recovery, relay_state,
    source_start, venue_cli,
)
from agent_bridge.agent_registry_resolver import AgentResolver
from agent_bridge.app_lifecycle import start_credential_relay
from agent_bridge.models import ServiceConfig
from agent_bridge.protocol import HTTP_PROTOCOL_VERSION
from agent_bridge.relay_activation import RelayOwnershipLost

PORT = 41003
HEALTH_DEGRADED = {
    "credential_relay_expected": True,
    "credential_relay_ready": False,
    "credential_relay_error": "bind_failed:port=41003:errno=10048",
}


def publish(root: Path, *, pid: int | None = None) -> routing.Endpoint:
    endpoint, _ = routing.publish_active_with_previous(
        root, bind="127.0.0.1", port=41002, pid=os.getpid() if pid is None else pid,
        version=__version__, demote_existing=True,
    )
    return endpoint


@pytest.fixture
def owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    app = FastAPI()
    app.state.bound_port = publish(tmp_path).port
    app.state.publish_on_ready = True
    return app


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [10048, errno.EADDRINUSE])
async def test_transient_bind_retries_outside_the_lease_without_repreparing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: FastAPI, code: int,
) -> None:
    import credential_relay

    events: list[str] = []
    delays: list[float] = []
    held = False
    failure = OSError(code, "bind occupied")
    assert getattr(failure, "winerror", None) is None

    @contextmanager
    def lease(root: Path, *, deadline: float) -> Iterator[None]:
        nonlocal held
        assert root == tmp_path and not held
        held = True
        try:
            yield
        finally:
            held = False

    class Relay:
        port = PORT
        running = True

        async def start(self, *, reclaim: bool) -> None:
            assert held and not reclaim
            events.append("bind")
            if events.count("bind") < 3:
                raise failure

        async def stop(self) -> None:
            assert held
            events.append("stop")

    async def sleep(delay: float) -> None:
        assert not held
        delays.append(delay)

    def publish_port(port: int, *, strict: bool) -> None:
        assert held and strict and port == PORT
        events.append("publish")

    def prepare(_builder: object) -> None:
        assert not held
        events.append("prepare")

    builder = SimpleNamespace(empty=False, build=Relay)
    monkeypatch.setattr(credential_relay, "RelayBuilder", lambda: builder)
    monkeypatch.setattr(agent_registry, "register_credential_sources", prepare)
    monkeypatch.setattr(routing, "routing_lock", lease)
    monkeypatch.setattr(relay_recovery, "asyncio", SimpleNamespace(
        sleep=sleep, current_task=asyncio.current_task, create_task=asyncio.create_task,
        shield=asyncio.shield, CancelledError=asyncio.CancelledError,
    ))
    monkeypatch.setattr(relay_state, "set_live_relay_port", publish_port)
    assert await start_credential_relay(owner) is owner.state.credential_relay
    assert events == ["prepare", "bind", "stop", "bind", "stop", "bind", "publish"]
    assert delays == [0.1, 0.2]
    assert owner.state._prepared_relay_builder is builder
    assert owner.state.credential_relay_ready and owner.state.credential_relay_error is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["bind", "publish", "stop", "lease", "shutdown", "reselection"])
async def test_only_transient_bind_errors_retry_and_ownership_fences_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: FastAPI, failure: str,
) -> None:
    events: list[str] = []
    held = False
    original_lock = routing.routing_lock

    @contextmanager
    def lease(root: Path, *, deadline: float) -> Iterator[None]:
        nonlocal held
        if failure == "lease":
            raise OSError(10048, "lock failure")
        assert not held
        with original_lock(root, deadline=deadline):
            held = True
            try:
                yield
            finally:
                held = False

    class Relay:
        port = PORT

        async def start(self, *, reclaim: bool) -> None:
            assert held and not reclaim
            events.append("bind")
            if failure in {"stop", "reselection"}:
                raise OSError(10048, "bind occupied")
            if failure == "bind":
                raise OSError(errno.EACCES, "private detail must not escape")
            if failure == "shutdown":
                await asyncio.sleep(0)
                owner.state.shutting_down = True

        async def stop(self) -> None:
            assert held
            events.append("stop")
            if failure == "stop":
                raise OSError(10048, "stop failure")

    async def sleep(_delay: float) -> None:
        assert not held and failure == "reselection"
        old = routing.read_active_endpoint(tmp_path, verify_listener=False)
        new = publish(tmp_path)
        assert old is not None and old.pid == new.pid and old.port == new.port
        assert old.generation != new.generation

    def publish_port(_port: int, *, strict: bool) -> None:
        assert held and strict and failure == "publish"
        events.append("publish")
        raise OSError(10048, "publication failure is not a bind failure")

    monkeypatch.setattr(routing, "routing_lock", lease)
    monkeypatch.setattr(relay_recovery, "asyncio", SimpleNamespace(
        sleep=sleep, current_task=asyncio.current_task, create_task=asyncio.create_task,
        shield=asyncio.shield, CancelledError=asyncio.CancelledError,
    ))
    monkeypatch.setattr(relay_state, "set_live_relay_port", publish_port)
    builder = SimpleNamespace(empty=False, build=Relay)
    if failure in {"shutdown", "reselection"}:
        with pytest.raises(RelayOwnershipLost):
            await start_credential_relay(owner, prepared_builder=builder)
    elif failure == "lease":
        assert await start_credential_relay(owner, prepared_builder=builder) is None
        assert owner.state.credential_relay_error == "lease_failed:port=0:errno=10048"
        assert not owner.state.credential_relay_ready
        assert owner.state._relay_needs_probe is False
    elif failure == "stop":
        assert await start_credential_relay(owner, prepared_builder=builder) is None
        assert owner.state.credential_relay_error == f"cleanup_failed:port={PORT}:errno=10048"
        assert not owner.state.credential_relay_ready
        assert owner.state._relay_needs_probe is False
        assert owner.state._relay_activation_blocked is True
        # Subsequent activation attempts are permanently refused after unconfirmed cleanup.
        assert await start_credential_relay(owner, prepared_builder=builder) is None
    else:
        assert await start_credential_relay(owner, prepared_builder=builder) is None
        code = errno.EACCES if failure == "bind" else 10048
        assert owner.state.credential_relay_error == f"{failure}_failed:port={PORT}:errno={code}"
        assert not owner.state.credential_relay_ready
    assert not hasattr(owner.state, "credential_relay")
    assert events == (
        [] if failure == "lease" else
        ["bind", "publish", "stop"] if failure == "publish" else ["bind", "stop"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("shutting_down", [False, True])
async def test_running_relay_fast_path_requires_current_owner(
    tmp_path: Path, owner: FastAPI, shutting_down: bool,
) -> None:
    owner.state.credential_relay = SimpleNamespace(running=True)
    if shutting_down:
        owner.state.shutting_down = True
    else:
        publish(tmp_path, pid=os.getpid() + 1)
    with pytest.raises(RelayOwnershipLost):
        await start_credential_relay(owner)


@pytest.mark.asyncio
async def test_cancelled_activation_holds_lease_until_failed_listener_stops(
    monkeypatch: pytest.MonkeyPatch, owner: FastAPI,
) -> None:
    held = False
    stopping, release_stop = asyncio.Event(), asyncio.Event()

    @contextmanager
    def lease(_root: Path, *, deadline: float) -> Iterator[None]:
        nonlocal held
        held = True
        try:
            yield
        finally:
            held = False

    class Relay:
        port = PORT

        async def start(self, *, reclaim: bool) -> None:
            assert not reclaim
            raise OSError(10048, "occupied")

        async def stop(self) -> None:
            stopping.set()
            await release_stop.wait()
            assert held

    monkeypatch.setattr(routing, "routing_lock", lease)
    builder = SimpleNamespace(empty=False, build=Relay)
    activation = asyncio.create_task(start_credential_relay(owner, prepared_builder=builder))
    try:
        await asyncio.wait_for(stopping.wait(), 2)
        activation.cancel()
        await asyncio.sleep(0)
        assert held and not activation.done()
    finally:
        release_stop.set()
        with pytest.raises(asyncio.CancelledError):
            await activation
    assert not held and not hasattr(owner.state, "credential_relay")


@pytest.mark.asyncio
@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("filesystem")
@pytest.mark.effect("network")
@pytest.mark.parametrize("mode", ["disabled", "empty", "post", "promotion"])
async def test_passive_fixed_port_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    import credential_relay

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_WORKTREES_PROJECTS_YAML", str(tmp_path / "absent-projects.yaml"))
    monkeypatch.setattr(app_module, "daemon_resolver", lambda _: AgentResolver({}, {}))
    monkeypatch.setattr(relay_state, "_live_relay_port", None)
    monkeypatch.setattr(http_provider_sources, "register_http_credential_sources", lambda _: None)
    prepared: list[object] = []
    monkeypatch.setattr(agent_registry, "register_credential_sources", prepared.append)
    predecessor_exited = False
    monkeypatch.setattr(process_exit, "observe_original_exit", lambda *_: predecessor_exited)
    other_pid = os.getpid() + 1
    real_start_time = diagnostics.process_start_time
    monkeypatch.setattr(
        diagnostics, "process_start_time",
        lambda p: "123456" if p == other_pid else real_start_time(p),
    )
    publish(tmp_path, pid=other_pid)
    async def probe_once(app: FastAPI, **kwargs: Any) -> Any:
        kwargs["bind_retry_timeout"] = 0.0
        return await start_credential_relay(app, **kwargs)

    monkeypatch.setattr(app_module, "_start_credential_relay", probe_once)
    cfg = ServiceConfig(db_path=str(tmp_path / "state.db"), enable_credential_relay=False)
    app = app_module.create_app(config=cfg, token="fixture")
    app.state.passive = True
    app.state.configured_enable_credential_relay = mode != "disabled"
    app.state.bound_port = 41002
    with socket.socket() as occupant:
        occupant.bind(("127.0.0.1", 0))
        occupant.listen()
        port = int(occupant.getsockname()[1])
        monkeypatch.setattr(credential_relay, "RelayBuilder", lambda: SimpleNamespace(
            empty=mode == "empty", http_sources=HttpSourceRegistry(),
            build=lambda: CredentialRelayServer(port=port),
        ))
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
            headers={"Authorization": "Bearer " + "fixture"},
        ) as client:
            assert "credential_relay_error" not in (await client.get("/health")).json()
            publish(tmp_path)
            if mode == "promotion":
                pending = (await client.get("/health")).json()
                assert pending["credential_relay_error"] == "adoption_pending"
                predecessor_exited = True

                async def wait_for_error() -> None:
                    while app.state.credential_relay_error is None:
                        await asyncio.sleep(0.02)

                await asyncio.wait_for(wait_for_error(), 6)
            else:
                adopted = (await client.post("/api/v1/relay/adopt")).json()
                if mode in {"disabled", "empty"}:
                    assert adopted == {"adopted": False}
                    assert app.state._relay_recovery_task is None
                    assert "credential_relay_error" not in (await client.get("/health")).json()
                    assert len(prepared) == (1 if mode == "empty" else 0)
                    return
                assert adopted == {
                    "adopted": False, "degraded": True, "reason": app.state.credential_relay_error,
                }
            health = (await client.get("/health")).json()
            assert health["credential_relay_ready"] is False
            assert health["credential_relay_expected"] is True
            assert health["credential_relay_error"].startswith(f"bind_failed:port={port}:errno=")
            assert not (tmp_path / "relay-port").exists()
            task = app.state._relay_recovery_task
            app.state.arm_relay_recovery()
            assert task is not None and task is app.state._relay_recovery_task
            occupant.close()
            await asyncio.wait_for(task, 6)
            health = (await client.get("/health")).json()
            assert health["credential_relay_ready"] is True
            assert "credential_relay_error" not in health and "credential_relay_expected" not in health
            assert app.state.credential_relay_error is None
            assert int((tmp_path / "relay-port").read_text()) == port
            assert app.state.credential_relay.port == port and len(prepared) == 1
            assert (await client.post("/api/v1/relay/adopt")).json() == {"adopted": True}
            await app.state.credential_relay.stop()
            stopped = (await client.get("/health")).json()
            assert stopped["credential_relay_ready"] is False
            assert stopped["credential_relay_expected"] is True
            assert stopped["credential_relay_error"] == "listener_stopped"


def live_health(endpoint: routing.Endpoint) -> dict[str, Any]:
    return {
        "status": "ok", "service": "agent-bridge", "ready": True, "version": __version__,
        "protocol_version": HTTP_PROTOCOL_VERSION,
        "slot": {"pid": endpoint.pid, "role": "active", "active": endpoint.to_dict()},
    }


@pytest.mark.parametrize("degraded", [False, True])
def test_status_reports_relay_condition_separately_from_version_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    degraded: bool,
) -> None:
    endpoint = publish(tmp_path)
    health = live_health(endpoint)
    if degraded:
        health.update(HEALTH_DEGRADED)
    else:
        health["credential_relay_ready"] = False  # Legacy disabled/empty health.
    monkeypatch.setattr(daemon_skew, "_selected_slot_info", lambda *_a, **_kw: (
        __version__, "selected_slot", tmp_path,
    ))
    monkeypatch.setattr(adoption_diagnostics, "inspect_relaunch_selection", lambda **_: {
        "status": "slot-selected", "selected_version": __version__, "install_valid": True,
    })
    identity = daemon_skew.evaluate_serving_identity(health, base=endpoint.base_url)
    assert identity["verdict"] == "match"
    assert identity["adoption"]["state"] == ("degraded" if degraded else "current")
    if degraded:
        assert identity["adoption"]["reason"] == "credential_relay_unavailable"
    daemon_skew.print_status_health(health, base=endpoint.base_url)
    assert ("[WARN] agent-bridge is running (degraded:" in capsys.readouterr().out) is degraded


@pytest.mark.parametrize("command", ["probe", "adoption", "required"])
def test_degraded_current_reconcile_and_required_cutover_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: str,
) -> None:
    import json

    endpoint = publish(tmp_path)
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    reference = Mock(pid=endpoint.pid, start_time=endpoint.process_start_time)
    reference.wait.return_value = False

    @contextmanager
    def open_process(*_args: object) -> Iterator[Any]:
        yield reference

    monkeypatch.setattr(process_exit, "open_process", open_process)
    monkeypatch.setattr(diagnostics, "process_start_time", lambda _: endpoint.process_start_time)
    monkeypatch.setattr(cli, "_pid_is_agent_bridge", lambda _: True)
    monkeypatch.setattr(cli, "_service_health_on_port", lambda *_a, **_kw: {
        **live_health(endpoint), **HEALTH_DEGRADED,
    })
    monkeypatch.setattr(adoption_diagnostics, "inspect_relaunch_selection", lambda **_: {
        "status": "slot-selected", "selected_version": __version__, "install_valid": True,
    })
    argv = ["--json", "deploy"]
    if command == "required":
        argv.append("--require-live-predecessor")
    else:
        argv.extend(["--reconcile-serving", "--probe-serving"])
        if command == "adoption":
            argv.append("--probe-adoption")
    with pytest.raises(SystemExit) as exc:
        venue_cli._cmd_deploy(cli.build_parser().parse_args(argv))
    assert exc.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False and payload["degraded"] is True
    assert payload["serving_reconcile"] == "degraded" and payload["skipped"] is False
    if command == "adoption":
        assert payload["adoption"]["state"] == "degraded"
        assert payload["adoption"]["reason"] == "credential_relay_unavailable"


@pytest.mark.parametrize("recovers", [False, True])
def test_source_start_waits_for_relay_without_qualifying_for_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], recovers: bool,
) -> None:
    endpoint = publish(tmp_path)
    monkeypatch.setattr(source_start, "_check_selection", lambda *_: None)
    monkeypatch.setattr(cli, "_active_endpoint_is_forward", lambda: False)
    monkeypatch.setattr(cli, "_active_endpoint", lambda: endpoint)
    monkeypatch.setattr(diagnostics, "process_start_time", lambda _: endpoint.process_start_time)
    monkeypatch.setattr(source_start, "start_installed_slot", lambda *, definite_exit_holder: (
        source_start.start_selected_source(
            timeout=0.8, selection_root=tmp_path, definite_exit_holder=definite_exit_holder,
        )
    ))
    reads: list[float | None] = []

    def read_health(_port: int, *, host: str, timeout: float | None = None) -> dict[str, Any]:
        assert host == endpoint.client_host
        reads.append(timeout)
        relay = {"credential_relay_ready": True} if recovers and len(reads) > 1 else HEALTH_DEGRADED
        return {**live_health(endpoint), **relay}

    monkeypatch.setattr(cli, "_service_health_on_port", read_health)
    assert source_start.start_installed_slot_exit_code() == (0 if recovers else 1)
    assert len(reads) >= 2
    assert ("degraded credential relay" in capsys.readouterr().err) is not recovers


@pytest.mark.parametrize("recovers", [False, True])
def test_deploy_records_post_cutover_relay_outcome_without_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recovers: bool,
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    endpoint = publish(tmp_path)
    monkeypatch.setattr(cli, "_active_endpoint_is_forward", lambda: False)
    monkeypatch.setattr(cli, "_reap_abandoned_passive", lambda *_: {})
    monkeypatch.setattr(cli, "_reconcile_service_marker", lambda *_: None)
    output: list[dict[str, Any]] = []
    monkeypatch.setattr(cli, "_json_out", output.append)
    monkeypatch.setattr(config, "load_config", lambda: ServiceConfig(
        bind="127.0.0.1", db_path=str(tmp_path / "bridge.db"),
    ))
    monkeypatch.setattr(config, "load_or_create_auth_token", lambda: "fixture")
    monkeypatch.setattr(breadcrumb, "recover_stale_cutover", lambda *_a, **_kw: {})
    result = cutover.CutoverResult(ok=True, committed=True, new_port=endpoint.port)
    monkeypatch.setattr(cutover, "CutoverOrchestrator", lambda *_a, **_kw: SimpleNamespace(
        run=lambda **_: result,
    ))
    client = Mock()
    client._request.return_value = {}
    from agent_bridge import client as bridge_client

    monkeypatch.setattr(bridge_client, "BridgeClient", lambda *_a, **_kw: client)
    health = {**live_health(endpoint), **HEALTH_DEGRADED}
    first = True

    def read_health(_port: int, *, host: str, timeout: float) -> dict[str, Any]:
        nonlocal first
        assert host == endpoint.client_host and 0 < timeout <= 0.8
        if first or not recovers:
            first = False
            return health
        return {**live_health(endpoint), "credential_relay_ready": True}

    monkeypatch.setattr(cli, "_service_health_on_port", read_health)
    args = Namespace(json=True, health_timeout=0.8, drain_timeout=1, force=False)
    with pytest.raises(SystemExit) as exc:
        venue_cli._cmd_deploy(args, auto_adopt_request={
            "attempt_id": "fixture", "config_root": str(tmp_path), "target_version": __version__,
            "incumbent_pid": 101,
        })
    assert exc.value.code == (0 if recovers else 1)
    assert result.committed and not result.rolled_back
    assert routing.read_active_endpoint(tmp_path, verify_listener=False) == endpoint
    payload, = output
    assert payload["ok"] is recovers and payload["rolled_back"] is False
    outcome = auto_adopt.read_last_auto_adopt_outcome(tmp_path)
    assert outcome is not None and outcome["outcome"] == ("succeeded" if recovers else "degraded")
    assert outcome["successor_pid"] == endpoint.pid
    if not recovers:
        assert payload["degraded"] is True
        assert payload["degraded_reason"] == outcome["reason"] == "credential_relay_unavailable"
        assert result.steps[-1].startswith("credential relay degraded:")


@pytest.mark.parametrize(
    "initial",
    ["none", "slot_mismatch", "missing_slot", "missing_relay_ready", "not_ready", "draining"],
)
@pytest.mark.parametrize("recovers", [False, True])
def test_deploy_retries_unverified_initial_health_and_stays_degraded_if_unconfirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initial: str, recovers: bool,
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    endpoint = publish(tmp_path)
    monkeypatch.setattr(cli, "_active_endpoint_is_forward", lambda: False)
    monkeypatch.setattr(cli, "_reap_abandoned_passive", lambda *_: {})
    monkeypatch.setattr(cli, "_reconcile_service_marker", lambda *_: None)
    output: list[dict[str, Any]] = []
    monkeypatch.setattr(cli, "_json_out", output.append)
    monkeypatch.setattr(config, "load_config", lambda: ServiceConfig(
        bind="127.0.0.1", db_path=str(tmp_path / "bridge.db"),
    ))
    monkeypatch.setattr(config, "load_or_create_auth_token", lambda: "fixture")
    monkeypatch.setattr(breadcrumb, "recover_stale_cutover", lambda *_a, **_kw: {})
    result = cutover.CutoverResult(ok=True, committed=True, new_port=endpoint.port)
    monkeypatch.setattr(cutover, "CutoverOrchestrator", lambda *_a, **_kw: SimpleNamespace(
        run=lambda **_: result,
    ))
    client = Mock()
    client._request.return_value = {}
    from agent_bridge import client as bridge_client

    monkeypatch.setattr(bridge_client, "BridgeClient", lambda *_a, **_kw: client)
    mismatched_health = {
        **live_health(endpoint),
        "credential_relay_ready": True,
        "slot": {"pid": (endpoint.pid or 0) + 999, "role": "active", "active": endpoint.to_dict()},
    }
    missing_slot_health = {
        k: v for k, v in {**live_health(endpoint), "credential_relay_ready": True}.items()
        if k != "slot"
    }
    missing_relay_health = dict(live_health(endpoint))
    not_ready_health = {**live_health(endpoint), "ready": False, "credential_relay_ready": True}
    draining_health = {**live_health(endpoint), "draining": True, "credential_relay_ready": True}
    bad_responses: dict[str, dict[str, Any] | None] = {
        "none": None,
        "slot_mismatch": mismatched_health,
        "missing_slot": missing_slot_health,
        "missing_relay_ready": missing_relay_health,
        "not_ready": not_ready_health,
        "draining": draining_health,
    }
    calls = 0

    def read_health(_port: int, *, host: str, timeout: float) -> dict[str, Any] | None:
        nonlocal calls
        calls += 1
        assert host == endpoint.client_host and 0 < timeout <= 0.6
        if calls == 1 or not recovers:
            return bad_responses[initial]
        return {**live_health(endpoint), "credential_relay_ready": True}

    monkeypatch.setattr(cli, "_service_health_on_port", read_health)
    args = Namespace(json=True, health_timeout=0.6, drain_timeout=1, force=False)
    with pytest.raises(SystemExit) as exc:
        venue_cli._cmd_deploy(args, auto_adopt_request={
            "attempt_id": "fixture", "config_root": str(tmp_path), "target_version": __version__,
            "incumbent_pid": 101,
        })
    assert calls >= 2
    assert exc.value.code == (0 if recovers else 1)
    payload, = output
    assert payload["ok"] is recovers and payload["rolled_back"] is False
    outcome = auto_adopt.read_last_auto_adopt_outcome(tmp_path)
    assert outcome is not None and outcome["outcome"] == ("succeeded" if recovers else "degraded")
    if not recovers:
        assert payload["degraded"] is True
        assert payload["degraded_reason"] == "credential_relay_unavailable"
        assert "health_unverified" in result.steps[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["lease", "corrupt_table", "cleanup", "verify_cleanup", "reselected"],
)
async def test_background_readiness_records_terminal_relay_failure_without_retrying_topology(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    import credential_relay

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_WORKTREES_PROJECTS_YAML", str(tmp_path / "absent-projects.yaml"))
    monkeypatch.setattr(relay_state, "_live_relay_port", None)

    def register_sources(_builder: object) -> None:
        if failure == "reselected":
            publish(tmp_path)

    monkeypatch.setattr(agent_registry, "register_credential_sources", register_sources)
    resolver_calls = 0

    def counting_resolver(_cfg: ServiceConfig) -> AgentResolver:
        nonlocal resolver_calls
        resolver_calls += 1
        if failure == "corrupt_table":
            routing.routing_table_path(tmp_path).write_text("{broken", encoding="utf-8")
        return AgentResolver({}, {})

    monkeypatch.setattr(app_module, "daemon_resolver", counting_resolver)
    endpoint = publish(tmp_path)
    bind_calls = 0

    class FailingRelay:
        port = PORT
        running = False

        async def start(self, *, reclaim: bool) -> None:
            nonlocal bind_calls
            bind_calls += 1
            if failure == "verify_cleanup":
                routing.routing_table_path(tmp_path).write_text("{broken", encoding="utf-8")
                return
            raise OSError(10048, "bind occupied")

        async def stop(self) -> None:
            if failure in ("cleanup", "verify_cleanup"):
                raise OSError(errno.EIO, "cleanup failed")

    original_lock = routing.routing_lock

    @contextmanager
    def maybe_fail_lock(root: Path, *, deadline: float) -> Iterator[None]:
        if failure == "lease":
            raise OSError(errno.EACCES, "lock failed")
        with original_lock(root, deadline=deadline):
            yield

    monkeypatch.setattr(routing, "routing_lock", maybe_fail_lock)
    monkeypatch.setattr(credential_relay, "RelayBuilder", lambda: SimpleNamespace(
        empty=False, http_sources=HttpSourceRegistry(), build=FailingRelay,
    ))
    cfg = ServiceConfig(db_path=str(tmp_path / "bg.db"), enable_credential_relay=True)
    app = app_module.create_app(config=cfg, token="fixture")
    app.state.background_readiness = True
    app.state.publish_on_ready = True
    app.state.bound_port = endpoint.port
    monkeypatch.setattr(source_start, "_publish_selected_route", lambda *_a, **_kw: (endpoint, None))
    monkeypatch.setattr(source_start, "_check_ordinary_selection", lambda *_a, **_kw: None)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        headers={"Authorization": "Bearer " + "fixture"},
    ) as client:
        async def wait_ready() -> None:
            while not app.state.ready:
                await asyncio.sleep(0.02)

        await asyncio.wait_for(wait_ready(), 5)
        await asyncio.sleep(0.1)
        assert resolver_calls == 1
        health = (await client.get("/health")).json()
        assert health["ready"] is True
        assert health["credential_relay_ready"] is False
        assert app.state._relay_recovery_task is None
        if failure == "reselected":
            assert bind_calls == 0
            return
        assert health["credential_relay_expected"] is True
        expected_prefix = (
            "lease_failed:" if failure in ("lease", "corrupt_table") else "cleanup_failed:"
        )
        assert health["credential_relay_error"].startswith(expected_prefix)
        if failure in ("cleanup", "verify_cleanup"):
            assert app.state._relay_activation_blocked is True
            assert bind_calls == 1
            adopt = (await client.post("/api/v1/relay/adopt")).json()
            assert adopt["adopted"] is False and adopt["degraded"] is True
            assert bind_calls == 1


@pytest.mark.asyncio
async def test_cancellation_with_cleanup_failure_preserves_cancellation_and_blocks_adoption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: FastAPI,
) -> None:
    started = asyncio.Event()
    release_stop = asyncio.Event()
    held = False
    builds = 0
    original_lock = routing.routing_lock

    @contextmanager
    def observe_lock(root: Path, *, deadline: float) -> Iterator[None]:
        nonlocal held
        with original_lock(root, deadline=deadline):
            held = True
            try:
                yield
            finally:
                held = False

    class Relay:
        port = PORT

        async def start(self, *, reclaim: bool) -> None:
            assert held and not reclaim
            started.set()
            await asyncio.Future()

        async def stop(self) -> None:
            assert held
            await release_stop.wait()
            assert held
            raise OSError(errno.EIO, "stop failed during cancellation")

    def build() -> Relay:
        nonlocal builds
        builds += 1
        return Relay()

    monkeypatch.setattr(routing, "routing_lock", observe_lock)
    builder = SimpleNamespace(empty=False, build=build)
    task = asyncio.create_task(start_credential_relay(owner, prepared_builder=builder))
    await started.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert held and not task.done()
    release_stop.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not held
    assert owner.state.credential_relay_ready is False
    assert owner.state.credential_relay_error == f"cleanup_failed:port={PORT}:errno={errno.EIO}"
    assert owner.state._relay_needs_probe is False
    assert owner.state._relay_activation_blocked is True
    assert builds == 1
    assert await start_credential_relay(owner, prepared_builder=builder) is None
    assert builds == 1


def test_deploy_marks_degraded_when_post_cutover_route_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "_active_endpoint_is_forward", lambda: False)
    monkeypatch.setattr(cli, "_reap_abandoned_passive", lambda *_: {})
    monkeypatch.setattr(cli, "_reconcile_service_marker", lambda *_: None)
    output: list[dict[str, Any]] = []
    monkeypatch.setattr(cli, "_json_out", output.append)
    monkeypatch.setattr(config, "load_config", lambda: ServiceConfig(
        bind="127.0.0.1", db_path=str(tmp_path / "bridge.db"),
    ))
    monkeypatch.setattr(config, "load_or_create_auth_token", lambda: "fixture")
    monkeypatch.setattr(breadcrumb, "recover_stale_cutover", lambda *_a, **_kw: {})
    result = cutover.CutoverResult(ok=True, committed=True, new_port=41002)
    monkeypatch.setattr(cutover, "CutoverOrchestrator", lambda *_a, **_kw: SimpleNamespace(
        run=lambda **_: result,
    ))
    args = Namespace(json=True, health_timeout=0.5, drain_timeout=1, force=False)
    with pytest.raises(SystemExit) as exc:
        venue_cli._cmd_deploy(args, auto_adopt_request={
            "attempt_id": "fixture", "config_root": str(tmp_path), "target_version": __version__,
            "incumbent_pid": 101,
        })
    assert exc.value.code == 1
    payload, = output
    assert payload["ok"] is False and payload["degraded"] is True
    assert payload["degraded_reason"] == "credential_relay_unavailable"
    assert "health_unverified" in result.steps[-1]
    outcome = auto_adopt.read_last_auto_adopt_outcome(tmp_path)
    assert outcome is not None and outcome["outcome"] == "degraded"
    assert outcome["reason"] == "credential_relay_unavailable"
    assert outcome["successor_pid"] is None




