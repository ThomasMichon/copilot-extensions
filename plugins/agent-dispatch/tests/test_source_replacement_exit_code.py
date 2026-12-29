"""Regression tests for source-replacement cutover exit codes."""

from __future__ import annotations

import argparse
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_dispatch import config as dispatch_config, source_start
from agent_dispatch.coordinator_cli import _cmd_cutover


@pytest.mark.parametrize(("incumbent_host", "pin", "mismatch", "accepted", "rollback"), [
    ("192.0.2.17", None, None, True, False),
    ("127.0.0.1", None, None, True, False),
    ("192.0.2.17", "192.0.2.17", None, True, False),
    ("127.0.0.1", "192.0.2.17", None, False, False),
    ("127.0.0.1", None, "database", False, False),
    ("192.0.2.17", None, "birth", False, False),
    ("127.0.0.1", None, None, True, True),
])
def test_windows_source_replacement_preserves_effective_bind_and_incumbent_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, incumbent_host: str, pin: str | None,
    mismatch: str | None, accepted: bool, rollback: bool,
) -> None:
    from agent_dispatch import (
        client, coordinator_cli, cutover_process, install_paths, netinfo, procutil, publication_lease,
        source_coordinator_options,
    )
    from zdd import cutover, diagnostics, routing

    automatic_host = "192.0.2.17"
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_DISPATCH_ROUTING_DIR", str(tmp_path))
    if pin is None:
        monkeypatch.delenv("AGENT_DISPATCH_HOST", raising=False)
        monkeypatch.setattr(netinfo, "resolve_bind_host", lambda **_kw: automatic_host)
    else:
        monkeypatch.setenv("AGENT_DISPATCH_HOST", pin)
        monkeypatch.setattr(netinfo, "resolve_bind_host", lambda **_kw: pytest.fail("explicit host ignored"))
    env = install_paths.capture_service_environment(tmp_path)
    daemon_host = coordinator_cli._resolve_serve_host(
        argparse.Namespace(host=None), dispatch_config.load_config(),
    )
    expected_host = pin or automatic_host
    assert daemon_host == expected_host

    active = routing.Endpoint(incumbent_host, 9847, 42, "fixture", 7, "100")
    table = {"active": active.to_dict()}
    monkeypatch.setattr(routing, "read_table", lambda *_args, **_kwargs: table)
    monkeypatch.setattr(source_coordinator_options, "admit_cutover_route", lambda *_a, **_kw: table)
    monkeypatch.setattr(source_coordinator_options, "acquire_cutover_lock", lambda *_a, **_kw: (
        SimpleNamespace(release=lambda: None)
    ))
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(source_start, "_route_owner_state", lambda _endpoint: "matching")
    monkeypatch.setattr(diagnostics, "process_start_time", lambda _pid: "100")
    incumbent = dispatch_config.Config(
        host=incumbent_host,
        db_path=str(tmp_path / ("wrong.db" if mismatch == "database" else "tasks.db")),
    )

    class Health:
        def __init__(self, url: str, **_kwargs: Any) -> None:
            assert url == f"http://{incumbent_host}:9847"

        def __enter__(self) -> Health:
            return self

        def __exit__(self, *_exc: object) -> None:
            pass

        def health(self) -> dict[str, Any]:
            return {
                "status": "ok",
                "version": "fixture",
                "runtime_config_identity": source_start.config_identity(incumbent),
                "slot": {
                    "role": "active", "pid": 42,
                    "process_start_time": "101" if mismatch == "birth" else "100",
                },
            }

    calls: list[str] = []

    def orchestrator(_root: Path, *, bind: str, expected_old: routing.Endpoint, **_kwargs: Any) -> Any:
        assert expected_old == active
        calls.append(bind)

        def run(**_kw: object) -> SimpleNamespace:
            if not rollback:
                return SimpleNamespace(to_dict=lambda: {"ok": True})
            # The replacement can use the same port on its different interface.
            _kwargs["spawn_passive"](active.port)
            assert _kwargs["predecessor_health_check"](active.client_host, active.port)
            assert _kwargs["health_check"](active.client_host, active.port)
            assert not _kwargs["serving_health_check"](active.client_host, active.port)
            return SimpleNamespace(to_dict=lambda: {"ok": False, "rolled_back": True})

        return SimpleNamespace(run=run)

    monkeypatch.setattr(client, "DispatchClient", Health)
    monkeypatch.setattr(cutover, "CutoverOrchestrator", orchestrator)
    if rollback:
        monkeypatch.setattr(cutover_process, "is_windows", lambda: False)
        monkeypatch.setattr(procutil, "resolve_own_runtime_python", lambda: "fixture")
        monkeypatch.setattr(procutil, "spawn_dispatch_daemon", lambda *_a, **_kw: (
            SimpleNamespace(pid=43, poll=lambda: 1)
        ))
        monkeypatch.setattr(publication_lease, "confirm_rolled_back_exit_and_settle_breadcrumb", lambda *_a, **_kw: True)
    args = argparse.Namespace(json=True, force=False, recover=False, health_timeout=1.0, drain_timeout=1.0)
    if accepted:
        assert _cmd_cutover(args, source_replacement=True, source_environment=env) == (78 if rollback else 0)
        assert calls == [expected_host]
    else:
        with pytest.raises(RuntimeError, match="incumbent effective configuration or native ownership"):
            _cmd_cutover(args, source_replacement=True, source_environment=env)
        assert calls == []


def test_windows_recovery_does_not_require_a_new_bind_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch import coordinator_cli, netinfo, source_coordinator_options
    from zdd import breadcrumb

    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_DISPATCH_ROUTING_DIR", str(tmp_path))
    monkeypatch.delenv("AGENT_DISPATCH_HOST", raising=False)
    monkeypatch.setattr(netinfo, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(netinfo, "resolve_bind_host", lambda **_kw: pytest.fail("recovery needs no new bind"))
    monkeypatch.setattr(coordinator_cli, "_resolve_cli_module", lambda **_kw: SimpleNamespace(
        _reap_abandoned_passive=lambda _before: {}, _emit=lambda _result: None,
    ))
    monkeypatch.setattr(coordinator_cli, "_client_token_value", lambda: None)
    monkeypatch.setattr(source_coordinator_options, "acquire_cutover_lock", lambda *_a, **_kw: (
        SimpleNamespace(release=lambda: None)
    ))
    monkeypatch.setattr(source_coordinator_options, "admit_cutover_route", lambda *_a, **_kw: None)
    calls: list[Path] = []

    def recover(root: Path, *_a: object, **_kw: object) -> dict[str, bool]:
        calls.append(root)
        return {"recovered": True}

    monkeypatch.setattr(breadcrumb, "recover_stale_cutover", recover)
    assert _cmd_cutover(argparse.Namespace(
        json=True, force=False, recover=True, health_timeout=1.0, drain_timeout=1.0,
    )) == 0
    assert calls == [tmp_path]


def test_source_start_shares_one_resolved_bind_with_supervisor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch import coordinator_cli, install_paths, installation_policy, netinfo, windows_coordinator_owner

    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(tmp_path))
    monkeypatch.delenv("AGENT_DISPATCH_HOST", raising=False)
    monkeypatch.delenv(source_start.DEFER_SUPERVISOR_ENV, raising=False)
    monkeypatch.setattr(netinfo, "sys", SimpleNamespace(platform="win32"))
    hosts = iter(["192.0.2.17"])
    monkeypatch.setattr(netinfo, "resolve_bind_host", lambda **_kw: next(hosts))
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(windows_coordinator_owner, "require_routed_owner", lambda _root: None)
    monkeypatch.setattr(installation_policy, "windows_policy", lambda _root, **_kw: {
        "windows_scheduled_task": "preserve", "start_coordinator": True,
        "start_supervisor": True, "primary_start_supervisor": True,
    })
    monkeypatch.setattr(source_start, "prepare_scheduled_launchers", lambda *_a, **_kw: None)
    monkeypatch.setattr(source_start, "supervisor_plan", lambda _root, **_kw: None)
    expected = source_start.config_identity(dispatch_config.Config(
        host="192.0.2.17", db_path=str(tmp_path / "tasks.db"),
    ))
    calls: list[str] = []

    def cutover(
        _args: argparse.Namespace, *, source_bind_host: str, source_environment: dict[str, str], **_kw: object,
    ) -> int:
        assert source_bind_host == "192.0.2.17"
        assert "AGENT_DISPATCH_HOST" not in source_environment
        calls.append("coordinator")
        return 0

    def ensure(_root: Path, **_kw: object) -> None:
        assert install_paths.coordinator_config_identity(
            tmp_path, load_config_fn=dispatch_config.load_config, config_identity_fn=source_start.config_identity,
        ) == expected
        calls.append("supervisor")

    monkeypatch.setattr(coordinator_cli, "_cmd_cutover", cutover)
    monkeypatch.setattr(source_start, "ensure_supervisor", ensure)
    assert source_start.command(argparse.Namespace(json=True)) == 0
    assert calls == ["coordinator", "supervisor"]


def test_source_start_skips_bind_when_no_service_needs_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch import installation_policy, netinfo

    monkeypatch.delenv(source_start.DEFER_SUPERVISOR_ENV, raising=False)
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(installation_policy, "windows_policy", lambda _root, **_kw: {
        "windows_scheduled_task": "preserve", "start_coordinator": False,
        "start_supervisor": True, "primary_start_supervisor": True,
    })
    monkeypatch.setattr(source_start, "prepare_scheduled_launchers", lambda *_a, **_kw: None)
    monkeypatch.setattr(source_start, "supervisor_plan", lambda _root, **_kw: None)
    monkeypatch.setattr(netinfo, "resolve_coordinator_bind_host", lambda *_a, **_kw: (
        pytest.fail("no service needs a bind")
    ))
    monkeypatch.setattr(source_start, "ensure_supervisor", lambda *_a, **_kw: pytest.fail("unconfigured supervisor"))
    assert source_start.command(argparse.Namespace(json=True)) == 0


def test_source_start_does_not_spend_its_cutover_budget_on_network_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch import installation_policy, netinfo, windows_coordinator_owner, windows_wsl_adapter

    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("AGENT_DISPATCH_HOST", raising=False)
    monkeypatch.setattr(netinfo, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(netinfo, "_resolve_bind_host_resilient", lambda *_a, **_kw: (
        pytest.fail("installer callback must not run the startup retry loop")
    ))
    probes: list[float] = []

    def slow_probe(timeout: float) -> tuple[bool, str | None]:
        probes.append(timeout)
        raise windows_wsl_adapter.WslAdapterError("GetAdaptersAddresses timed out after 2s")

    monkeypatch.setattr(netinfo, "query_wsl_adapter", slow_probe)
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(windows_coordinator_owner, "require_routed_owner", lambda _root: None)
    monkeypatch.setattr(installation_policy, "windows_policy", lambda _root, **_kw: {
        "windows_scheduled_task": "preserve", "start_coordinator": True,
        "start_supervisor": False, "primary_start_supervisor": False,
    })
    monkeypatch.setattr(source_start, "prepare_scheduled_launchers", lambda *_a, **_kw: None)
    with pytest.raises(windows_wsl_adapter.WslAdapterError, match="GetAdaptersAddresses timed out after 2s"):
        source_start.command(argparse.Namespace(json=True))
    assert probes == [2.0]


def test_supervisor_successor_uses_captured_windows_profile_without_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch import install_paths, netinfo

    ambient = tmp_path / "ambient"
    captured = tmp_path / "captured"
    for profile, mode in ((ambient, "mirrored"), (captured, "nat")):
        profile.mkdir()
        (profile / ".wslconfig").write_text(f"[wsl2]\nnetworkingMode={mode}\n", encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(ambient))
    monkeypatch.setenv("PATH", str(ambient))
    monkeypatch.setattr(netinfo, "sys", SimpleNamespace(platform="win32"))
    calls: list[float] = []

    def probe(timeout: float) -> tuple[bool, str]:
        calls.append(timeout)
        return True, "192.0.2.17"

    monkeypatch.setattr(netinfo, "query_wsl_adapter", probe)
    successor = install_paths.successor_supervisor_environment(
        tmp_path, load_config_fn=dispatch_config.load_config, config_identity_fn=source_start.config_identity,
        base={"USERPROFILE": str(captured), "AGENT_DISPATCH_INSTALL_DIR": str(tmp_path)},
    )
    expected = source_start.config_identity(dispatch_config.Config(
        host="192.0.2.17", db_path=str(tmp_path / "tasks.db"),
    ))
    assert successor[install_paths.COORDINATOR_CONFIG_IDENTITY_ENV] == expected
    assert calls == [2.0]


def test_supervisor_handoff_retries_bind_preparation_after_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch import install_paths, netinfo, self_update, supervisor_daemon, supervisor_source
    from agent_dispatch.windows_wsl_adapter import WslAdapterError

    version = "fixture"
    monkeypatch.setattr(self_update, "read_current_version", lambda _root: version)
    monkeypatch.setattr(supervisor_daemon, "native_restart_unit", lambda: None)
    monkeypatch.setattr(supervisor_source, "_expected_preparation", lambda _daemon: {"profile_binding": None})
    monkeypatch.setattr(supervisor_source, "_profile_current", lambda _binding: True)
    monkeypatch.setattr(supervisor_source, "_authority", lambda _daemon: "fixture")
    monkeypatch.setattr(supervisor_source, "read_prepared", lambda *_a, **_kw: None)
    monkeypatch.delenv(install_paths.SUPERVISOR_PROFILE_SOURCE_ENV, raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_HOST", raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(netinfo, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(netinfo, "_resolve_bind_host_resilient", lambda *_a, **_kw: (
        pytest.fail("resident handoff must not run the startup retry loop")
    ))
    now = [0.0]
    attempt_times: list[float] = []
    spawn_times: list[float] = []
    daemon = SimpleNamespace(
        _source_handoff=None, _self_update_argv=[], machine=None, env=None,
        _recheck_governance=lambda _phase: None, clock=lambda: now[0], self_update_cooldown=10,
    )

    def probe(timeout: float, **_kw: object) -> tuple[bool, str]:
        assert timeout == 2.0
        attempt_times.append(now[0])
        if len(attempt_times) == 1:
            raise WslAdapterError("GetAdaptersAddresses timed out after 2s")
        return True, "192.0.2.17"

    def spawn(*_a: object, **_kw: object) -> SimpleNamespace:
        spawn_times.append(now[0])
        return SimpleNamespace(instance_receipt=object())

    monkeypatch.setattr(netinfo, "query_wsl_adapter", probe)
    monkeypatch.setattr(supervisor_source, "spawn_candidate", spawn)
    for tick in (0.0, 5.0, 10.0):
        now[0] = tick
        assert not supervisor_source.advance_handoff(daemon, tmp_path, version, tmp_path / "py")
        if tick < 10:
            assert daemon._source_handoff is None
    assert attempt_times == [0.0, 10.0]
    assert spawn_times == [10.0]
    assert daemon._source_handoff["phase"] == "preparing"


def test_stalled_handoff_warns_without_arming_cooldown_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from agent_dispatch import install_paths, netinfo, self_update, supervisor_daemon, supervisor_source
    from agent_dispatch import windows_wsl_adapter as native

    version = "fixture"
    monkeypatch.setattr(self_update, "read_current_version", lambda _root: version)
    monkeypatch.setattr(supervisor_daemon, "native_restart_unit", lambda: None)
    monkeypatch.setattr(supervisor_source, "_expected_preparation", lambda _daemon: {"profile_binding": None})
    monkeypatch.setattr(supervisor_source, "read_prepared", lambda *_a, **_kw: None)
    monkeypatch.setattr(supervisor_source, "_authority", lambda _daemon: "fixture")
    monkeypatch.delenv(install_paths.SUPERVISOR_PROFILE_SOURCE_ENV, raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_HOST", raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(netinfo, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(native, "_pending", None)
    release = threading.Event()
    probes: list[str] = []
    spawns: list[float] = []
    now = [0.0]
    daemon = SimpleNamespace(
        _source_handoff=None, _self_update_argv=[], machine=None, env=None,
        _recheck_governance=lambda _phase: None, clock=lambda: now[0], self_update_cooldown=900,
    )

    def blocked() -> native._AdapterSnapshot:
        probes.append("native")
        release.wait(5)
        return native._AdapterSnapshot(time.monotonic(), (True, "192.0.2.17"))

    def query(timeout: float, *, poller: native.WslAdapterPoller | None = None) -> tuple[bool, str | None]:
        return native.query_wsl_adapter(timeout if release.is_set() else 0.02, poller=poller)

    def spawn(*_a: object, **_kw: object) -> SimpleNamespace:
        spawns.append(now[0])
        return SimpleNamespace(instance_receipt=object())

    monkeypatch.setattr(native, "_read_adapters", blocked)
    monkeypatch.setattr(netinfo, "query_wsl_adapter", query)
    monkeypatch.setattr(supervisor_source, "spawn_candidate", spawn)
    try:
        for tick in (0.0, 5.0, 61.0):
            now[0] = tick
            assert not supervisor_source.advance_handoff(daemon, tmp_path, version, tmp_path / "py")
            assert getattr(daemon, "_self_update_last_spawn", None) is None
        assert caplog.text.count("WSL adapter lookup pending; successor launch deferred") == 2
        assert spawns == []
    finally:
        release.set()
        pending = native._pending
        assert pending is not None and pending.done.wait(1)
    now[0] = 62.0
    assert not supervisor_source.advance_handoff(daemon, tmp_path, version, tmp_path / "py")
    assert spawns == [62.0]
    assert probes == ["native"]
    assert daemon._self_update_last_spawn == 62.0


@pytest.mark.parametrize(("state", "listener", "bind", "receipt_at", "accepted"), [
    ("dead", 43, "127.0.0.1", None, True),
    ("reused", 42, "127.0.0.1", "2025-12-31T23:59:59+00:00", True),
    ("reused", 42, "0.0.0.0", "2025-12-31T23:59:59+00:00", True),
    ("reused", 42, "::", "2025-12-31T23:59:59+00:00", True),
    ("reused", 42, "127.0.0.1", "2026-01-01T00:00:00+00:00", False),
    ("reused", 42, "127.0.0.1", "2040-01-01T00:00:00+00:00", False),
    ("unknown", 43, "127.0.0.1", None, False),
])
def test_source_replacement_only_admits_an_occupied_stale_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, listener: int, bind: str,
    receipt_at: str | None, accepted: bool,
) -> None:
    from agent_dispatch import rendezvous, windows_application_endpoint as discovery, windows_coordinator_owner
    from zdd import diagnostics, routing

    active = routing.Endpoint(bind, 9847, 42, "fixture", 7, "100")
    table = {"active": active.to_dict()}
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_DISPATCH_ROUTING_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_DISPATCH_HOST", bind)
    monkeypatch.setattr(dispatch_config, "load_config", dispatch_config.Config)
    monkeypatch.setattr(dispatch_config, "_windows_application_discovery", lambda: True)
    monkeypatch.setattr(discovery, "_listener_pid", lambda *_args: listener)
    monkeypatch.setattr(discovery, "_route_owner_state", lambda _endpoint: state)
    monkeypatch.setattr(routing, "read_table", lambda *_args, **_kwargs: table)
    monkeypatch.setattr(windows_coordinator_owner, "is_windows", lambda: True)
    monkeypatch.setattr(windows_coordinator_owner, "require_same_owner", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(dispatch_config, "run_dir", lambda: tmp_path / "run")
    if receipt_at is not None:
        path = rendezvous.endpoint_file(tmp_path / "run")
        path.parent.mkdir(parents=True)
        path.write_text("fixture", encoding="utf-8")
        monkeypatch.setattr(rendezvous, "read_endpoint", lambda _: rendezvous.Endpoint(
            "tcp", routing.format_authority(bind, 9847), pid=42, started_at=receipt_at,
        ))
        monkeypatch.setattr(rendezvous, "pid_alive", lambda _: True)
        elapsed = (
            datetime.fromisoformat("2026-01-01T00:00:00.750000+00:00")
            - datetime.fromisoformat("1601-01-01T00:00:00+00:00")
        )
        ticks = ((elapsed.days * 86400 + elapsed.seconds) * 1_000_000 + elapsed.microseconds) * 10
        monkeypatch.setattr(diagnostics, "process_start_time", lambda _: str(ticks))
    assert "another process or generation" in (dispatch_config.reconcile_route_error(tmp_path) or "")
    entered: list[object] = []

    def run_selected(*_args: object, **kwargs: object) -> dict[str, object]:
        entered.append(kwargs.get("expected_table"))
        return {"ok": True}

    monkeypatch.setattr(source_start, "run_coordinator", run_selected)
    args = argparse.Namespace(json=True, force=False, recover=False, health_timeout=1.0, drain_timeout=1.0)
    result = _cmd_cutover(
        args, source_replacement=True, source_environment={
            "AGENT_DISPATCH_INSTALL_DIR": str(tmp_path), "AGENT_DISPATCH_HOST": bind,
        },
    )
    assert (result == 0) is accepted
    assert entered == ([table] if accepted else [])


@pytest.mark.parametrize(
    ("source_result", "expected_rc"),
    [
        ({"ok": True}, 0),
        ({"ok": False, "rolled_back": True, "successor_exit_confirmed": True, "error": "new daemon unhealthy"}, 78),
        ({"ok": False, "rolled_back": True, "successor_exit_confirmed": False, "error": "termination failed"}, 1),
        ({"ok": False, "rolled_back": True, "error": "missing confirmation"}, 1),
        ({"ok": False, "rolled_back": False, "error": "uncertain"}, 1),
    ],
)
def test_source_replacement_cutover_maps_confirmed_rollback_to_exit_78(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    source_result: dict[str, object], expected_rc: int,
) -> None:
    root = tmp_path / "dispatch"
    root.mkdir()
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(root))
    monkeypatch.setenv("AGENT_DISPATCH_HOME", str(root))
    monkeypatch.setenv("AGENT_DISPATCH_ROUTING_DIR", str(root))
    monkeypatch.setenv("AGENT_DISPATCH_HOST", "127.0.0.1")
    monkeypatch.setattr(source_start, "require_selected_source", lambda: root)
    monkeypatch.setattr(source_start, "run_coordinator", lambda *_a, **_kw: dict(source_result))
    monkeypatch.setattr(dispatch_config, "load_config", lambda: dispatch_config.Config())
    args = argparse.Namespace(
        json=True, force=False, recover=False, health_timeout=1.0, drain_timeout=1.0,
    )
    assert _cmd_cutover(
        args, source_replacement=True,
        source_environment={"AGENT_DISPATCH_INSTALL_DIR": str(root), "AGENT_DISPATCH_HOST": "127.0.0.1"},
    ) == expected_rc


@pytest.mark.parametrize(("poll_result", "expected_confirmed"), [(1, True), (None, False)])
def test_run_coordinator_confirms_successor_exit_without_incumbent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    poll_result: int | None, expected_confirmed: bool,
) -> None:
    import zdd.cutover as zdd_cutover

    root = tmp_path / "dispatch"
    root.mkdir()
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(root))
    monkeypatch.setattr(source_start, "require_selected_source", lambda: root)

    class _FakeOrchestrator:
        def __init__(self, *_args: object, spawn_passive: object = None, **_kwargs: object) -> None:
            self._spawn_passive = spawn_passive

        def run(self, **_kwargs: object) -> SimpleNamespace:
            assert callable(self._spawn_passive)
            self._spawn_passive(43210)
            return SimpleNamespace(
                to_dict=lambda: {"ok": False, "rolled_back": True, "error": "unhealthy"},
            )

    monkeypatch.setattr(zdd_cutover, "CutoverOrchestrator", _FakeOrchestrator)
    handle = SimpleNamespace(pid=99999, poll=lambda: poll_result)
    outcome = source_start.run_coordinator(
        dispatch_config.Config(), root, token=None,
        spawn_passive=lambda _port: handle,
        pick_free_port=lambda: 43210,
        timeout=1.0,
    )
    assert outcome["rolled_back"] is True
    assert outcome["successor_exit_confirmed"] is expected_confirmed


def test_real_no_incumbent_failed_cutover_clears_breadcrumb_for_restored_slot_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed no-incumbent cutover settles its owned terminal breadcrumb so a retry can start."""
    from zdd import breadcrumb

    root = tmp_path / "dispatch"
    root.mkdir()
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(root))
    monkeypatch.setenv("AGENT_DISPATCH_ROUTING_DIR", str(root))
    monkeypatch.setattr(source_start, "require_selected_source", lambda: root)

    class _DyingHandle:
        def __init__(self, pid: int) -> None:
            self.pid = pid
            self._rc: int | None = None

        def poll(self) -> int | None:
            return self._rc

        def terminate(self) -> None:
            self._rc = 1

        def kill(self) -> None:
            self._rc = 1

        def wait(self, timeout: float | None = None) -> int:
            self._rc = 1
            return 1

    attempt = 0

    def spawn_dying(_port: int) -> _DyingHandle:
        nonlocal attempt
        attempt += 1
        h = _DyingHandle(50000 + attempt)
        h._rc = 1
        return h

    first = source_start.run_coordinator(
        dispatch_config.Config(), root, token=None,
        spawn_passive=spawn_dying,
        pick_free_port=lambda: 43211,
        timeout=0.5,
    )
    assert first["ok"] is False
    assert first["rolled_back"] is True
    assert first["successor_exit_confirmed"] is True
    assert breadcrumb.read_breadcrumb(root) is None

    # A subsequent retry (e.g. after restoring last-known-good) must NOT fail on a leftover breadcrumb.
    second = source_start.run_coordinator(
        dispatch_config.Config(), root, token=None,
        spawn_passive=spawn_dying,
        pick_free_port=lambda: 43212,
        timeout=0.5,
    )
    assert second["rolled_back"] is True
    assert second["successor_exit_confirmed"] is True
    assert breadcrumb.read_breadcrumb(root) is None


def test_dispatch_route_publication_serializes_with_publication_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rollback restoring current-version under the publication lease blocks Dispatch publish."""
    import os
    from collections.abc import Iterator
    from contextlib import contextmanager
    from zdd import routing
    from agent_dispatch import __version__ as dispatch_version
    from agent_dispatch import publication_lease
    from agent_dispatch import server as dispatch_server

    install_root = tmp_path / "install"
    routing_root = tmp_path / "routing"
    install_root.mkdir()
    routing_root.mkdir()
    (install_root / "current-version").write_text(dispatch_version + "\n", encoding="utf-8")
    routing.publish_active(routing_root, bind="127.0.0.1", port=41000, pid=os.getpid(), version="old")
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(install_root))
    monkeypatch.setenv("AGENT_DISPATCH_ROUTING_DIR", str(routing_root))

    entered: list[Path] = []

    @contextmanager
    def rollback_wins_lease(root: Path) -> Iterator[None]:
        entered.append(root)
        (root / "current-version").write_text("old\n", encoding="utf-8")
        yield

    monkeypatch.setattr(publication_lease, "publication_lease_for", rollback_wins_lease)
    advertised: list[bool] = []
    with pytest.raises(dispatch_server.CoordinatorDeselectedError):
        dispatch_server._publish_routing(
            dispatch_config.Config(), 41001, passive=False,
            advertise_fn=lambda: advertised.append(True),
        )
    assert entered == [install_root]
    assert advertised == []
    assert (routing.read_table(routing_root) or {})["active"]["version"] == "old"

    # Full serve() path aborts cleanly without advertising or writing running-version.
    (install_root / "current-version").write_text(dispatch_version + "\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_DISPATCH_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    monkeypatch.setattr(dispatch_server, "has_live_local_coordinator", lambda **_kw: False)
    monkeypatch.setattr(dispatch_server, "advertise_endpoint", lambda *_a, **_kw: advertised.append(True))
    wrote_version: list[bool] = []
    from agent_dispatch import runtime_version as dispatch_rv
    monkeypatch.setattr(dispatch_rv, "write_running_version", lambda *_a, **_kw: wrote_version.append(True))
    with pytest.raises(dispatch_server.CoordinatorDeselectedError):
        dispatch_server.serve(
            dispatch_config.Config(
                host="127.0.0.1", port=0, db_path=str(tmp_path / "home" / "dispatch.db"),
            ),
            passive=False, force=True,
        )
    assert advertised == []
    assert wrote_version == []
    assert (routing.read_table(routing_root) or {})["active"]["version"] == "old"

    # Cutover routing wrapper also verifies selection inside the publication lease.
    calls: list[str] = []

    def verify() -> Path:
        calls.append("verify")
        if (install_root / "current-version").read_text(encoding="utf-8").strip() != dispatch_version:
            raise RuntimeError("selected runtime changed")
        return install_root

    (install_root / "current-version").write_text(dispatch_version + "\n", encoding="utf-8")
    wrapped = publication_lease.LeaseCoordinatedRouting(routing, verify)
    with pytest.raises(RuntimeError, match="selected runtime changed"):
        wrapped.publish_active_with_previous_guarded(
            routing_root, bind="127.0.0.1", port=41002, pid=202, version=dispatch_version,
        )
    assert (routing.read_table(routing_root) or {})["active"]["version"] == "old"

    # Canonical ordinary selection accepts PEP 440 normalized dev spelling and LKG fallback,
    # including when current slot has corrupt marker or missing interpreter, and fails closed
    # on invalid-UTF-8 current-version.
    lkg_slot = install_root / "versions" / "0.4.1-dev3"
    lkg_python = lkg_slot / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    lkg_python.parent.mkdir(parents=True)
    lkg_python.write_bytes(b"")
    (lkg_slot / ".install-complete.json").write_text(
        '{"version": "0.4.1-dev3"}', encoding="utf-8",
    )
    (install_root / "current-version").write_text("0.4.1-dev3\n", encoding="utf-8")
    assert publication_lease.ordinary_selection_matches(install_root, "0.4.1.dev3") == (True, "0.4.1-dev3")
    corrupt_slot = install_root / "versions" / "0.4.2-dev1"
    corrupt_slot.mkdir(parents=True)
    (corrupt_slot / ".install-complete.json").write_text("{bad-json", encoding="utf-8")
    (install_root / "current-version").write_text("0.4.2-dev1\n", encoding="utf-8")
    (install_root / "last-known-good").write_text("0.4.1-dev3\n", encoding="utf-8")
    assert publication_lease.ordinary_selection_matches(install_root, "0.4.1.dev3") == (True, "0.4.1-dev3")
    assert publication_lease.ordinary_selection_matches(install_root, "0.4.0.dev9") == (False, "0.4.1-dev3")
    (install_root / "current-version").write_bytes(b"\xff\xfe")
    assert publication_lease.ordinary_selection_matches(install_root, "0.4.1.dev3")[0] is False

    # Canonical versioned_runtime.py returning slot_python() -> None falls back to LKG
    # cleanly instead of raising AttributeError.
    scripts_dir = install_root / "scripts"
    scripts_dir.mkdir(exist_ok=True)
    (scripts_dir / "versioned_runtime.py").write_text(
        "from pathlib import Path\n"
        "def is_complete(root, name):\n"
        "    return name in ('0.4.2-dev1', '0.4.1-dev3')\n"
        "def slot_python(root, name):\n"
        f"    return Path({str(lkg_python)!r}) if name == '0.4.1-dev3' else None\n",
        encoding="utf-8",
    )
    (install_root / "current-version").write_text("0.4.2-dev1\n", encoding="utf-8")
    (install_root / "last-known-good").write_text("0.4.1-dev3\n", encoding="utf-8")
    assert publication_lease._slot_is_usable(install_root, "0.4.2-dev1") is False
    assert publication_lease._slot_is_usable(install_root, "0.4.1-dev3") is True
    assert publication_lease.ordinary_selection_matches(install_root, "0.4.1.dev3") == (True, "0.4.1-dev3")

    # Unreadable completion marker (OSError from is_complete) + rc PEP 440 alias falls back to LKG cleanly.
    (scripts_dir / "versioned_runtime.py").write_text(
        "from pathlib import Path\n"
        "def is_complete(root, name):\n"
        "    if name == '0.4.2-rc1':\n"
        "        raise PermissionError('unreadable marker')\n"
        "    return name == '0.4.1-rc1'\n"
        "def slot_python(root, name):\n"
        f"    return Path({str(lkg_python)!r})\n",
        encoding="utf-8",
    )
    (install_root / "current-version").write_text("0.4.2-rc1\n", encoding="utf-8")
    (install_root / "last-known-good").write_text("0.4.1-rc1\n", encoding="utf-8")
    assert publication_lease._slot_is_usable(install_root, "0.4.2-rc1") is False
    assert publication_lease.ordinary_selection_matches(install_root, "0.4.1rc1") == (True, "0.4.1-rc1")


def test_ordinary_deploy_cutover_coordinates_route_publication_under_publication_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ordinary deploy/_cutover wraps CutoverOrchestrator routing with LeaseCoordinatedRouting."""
    from collections.abc import Iterator
    from contextlib import contextmanager
    from types import SimpleNamespace
    import zdd.breadcrumb as zdd_breadcrumb
    import zdd.cutover as zdd_cutover
    from zdd import routing
    from agent_dispatch import __version__ as dispatch_version
    from agent_dispatch import publication_lease

    install_root = tmp_path / "install"
    routing_root = tmp_path / "routing"
    install_root.mkdir()
    routing_root.mkdir()
    (install_root / "current-version").write_text(dispatch_version + "\n", encoding="utf-8")
    routing.publish_active(routing_root, bind="127.0.0.1", port=41000, pid=101, version="old")
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(install_root))
    monkeypatch.setenv("AGENT_DISPATCH_HOME", str(install_root))
    monkeypatch.setenv("AGENT_DISPATCH_ROUTING_DIR", str(routing_root))
    monkeypatch.setattr(dispatch_config, "client_token", lambda: None)
    monkeypatch.setattr(zdd_breadcrumb, "recover_stale_cutover", lambda *a, **k: {"recovered": False})
    monkeypatch.setattr(zdd_breadcrumb, "read_breadcrumb", lambda *a, **k: None)

    entered: list[Path] = []

    @contextmanager
    def rollback_wins_lease(root: Path) -> Iterator[None]:
        entered.append(root)
        (root / "current-version").write_text("old\n", encoding="utf-8")
        yield

    monkeypatch.setattr(publication_lease, "publication_lease_for", rollback_wins_lease)
    captured: dict[str, object] = {}

    class _FakeOrchestrator:
        def __init__(self, *_a: object, routing_mod: object = None, **_kw: object) -> None:
            captured["routing_mod"] = routing_mod

        def run(self, **_kw: object) -> SimpleNamespace:
            mod = captured["routing_mod"]
            assert isinstance(mod, publication_lease.LeaseCoordinatedRouting)
            with pytest.raises(RuntimeError, match="no longer selected"):
                mod.publish_active(
                    routing_root, bind="127.0.0.1", port=41005, pid=205, version=dispatch_version,
                )
            return SimpleNamespace(
                ok=False, new_port=None, error="deselected", rolled_back=True,
                steps=[], to_dict=lambda: {"ok": False, "error": "deselected"},
            )

    monkeypatch.setattr(zdd_cutover, "CutoverOrchestrator", _FakeOrchestrator)
    args = argparse.Namespace(
        json=True, force=False, recover=False, health_timeout=1.0, drain_timeout=1.0,
    )
    assert _cmd_cutover(args) == 1
    assert entered == [install_root]
    assert (routing.read_table(routing_root) or {})["active"]["version"] == "old"


def test_publish_routing_propagates_publication_lease_and_selection_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lease acquisition or selection helper errors abort startup rather than degrading silently."""
    from collections.abc import Iterator
    from contextlib import contextmanager
    from agent_dispatch import publication_lease
    from agent_dispatch import server as dispatch_server

    install_root = tmp_path / "install"
    routing_root = tmp_path / "routing"
    install_root.mkdir()
    routing_root.mkdir()
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(install_root))
    monkeypatch.setenv("AGENT_DISPATCH_ROUTING_DIR", str(routing_root))

    @contextmanager
    def failing_lease(_root: Path) -> Iterator[None]:
        raise TimeoutError("publication lease timed out")
        yield

    monkeypatch.setattr(publication_lease, "publication_lease_for", failing_lease)
    advertised: list[bool] = []
    with pytest.raises(dispatch_server.CoordinatorDeselectedError, match="publication lease unavailable"):
        dispatch_server._publish_routing(
            dispatch_config.Config(), 41009, passive=False,
            advertise_fn=lambda: advertised.append(True),
        )
    assert advertised == []


def test_ordinary_coordinated_routing_preserves_publication_witness_for_interrupted_recovery(
    tmp_path: Path,
) -> None:
    """CutoverOrchestrator captures a real publication_witness through ordinary_coordinated_routing."""
    from types import SimpleNamespace
    from zdd import breadcrumb, routing
    from zdd.cutover import CutoverOrchestrator
    from agent_dispatch import __version__ as dispatch_version
    from agent_dispatch.publication_lease import ordinary_coordinated_routing

    install_root = tmp_path / "install"
    routing_root = tmp_path / "routing"
    install_root.mkdir()
    routing_root.mkdir()
    (install_root / "current-version").write_text(dispatch_version + "\n", encoding="utf-8")

    class _InterruptedCutover(BaseException):
        pass

    class _LiveChild:
        pid = 54321

        def poll(self) -> int | None:
            return None

        def terminate(self) -> None:
            pass

        def wait(self, timeout: float | None = None) -> int:
            return 0

    orch = CutoverOrchestrator(
        routing_root,
        bind="127.0.0.1",
        version=dispatch_version,
        spawn_passive=lambda _port: _LiveChild(),
        health_check=lambda _h, _p: (_ for _ in ()).throw(_InterruptedCutover()),
        make_client=lambda _u: SimpleNamespace(),
        pick_free_port=lambda: 41010,
        routing_mod=ordinary_coordinated_routing(routing, install_root, dispatch_version),
    )
    with pytest.raises(_InterruptedCutover):
        orch.run(health_timeout=1.0, drain_timeout=1.0)
    record = breadcrumb.read_breadcrumb(routing_root)
    assert record is not None
    assert isinstance(record.get("publication_witness"), str) and len(record["publication_witness"]) >= 16
