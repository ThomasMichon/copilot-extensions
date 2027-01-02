"""Startup publishes the normal daemon route before slow initialization."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient
import pytest

import agent_bridge.app as app_module
from agent_bridge.app import create_app
from agent_bridge.models import ServiceConfig
from zdd import routing


def _config(tmp_path: Path) -> ServiceConfig:
    return ServiceConfig(
        port=0,
        bind="127.0.0.1",
        db_path=str(tmp_path / "test.db"),
        enable_credential_relay=False,
    )


def _table(root: Path) -> dict[str, Any]:
    table = routing.read_table(root)
    assert table is not None
    return table


def _enroll(root: Path, endpoint: routing.Endpoint, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_procutil._daemon_instance_identity import birth_identity
    from zdd import process_exit

    from agent_bridge import retirement_store
    from agent_bridge.db import Database

    pid = endpoint.pid
    assert pid is not None
    monkeypatch.setattr(retirement_store, "birth_identity", lambda who: f"fixture:{pid}" if who == pid else birth_identity(who))
    observe = process_exit.observe_original_exit
    monkeypatch.setattr(process_exit, "observe_original_exit", lambda who, start: False if who == pid else observe(who, start))
    db = Database(_config(root).db_path)
    try:
        with monkeypatch.context() as native_owner:
            native_owner.setattr("agent_bridge.retirement_store.os.getpid", lambda: pid)
            retirement_store.bind_retirement_store(db, endpoint.port, operations=None)
    finally:
        db.close()


def test_normal_start_publishes_bound_port_before_resolver_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv(
        "AGENT_WORKTREES_PROJECTS_YAML",
        str(tmp_path / "nonexistent-projects.yaml"),
    )
    incumbent = routing.publish_active(
        tmp_path,
        bind="127.0.0.1",
        port=41001,
        pid=os.getpid(),
        version="old",
    )
    _enroll(tmp_path, incumbent, monkeypatch)

    original_resolver = app_module.daemon_resolver
    observed: dict[str, Any] = {}

    def resolver(cfg: ServiceConfig) -> Any:
        table = _table(tmp_path)
        observed["table"] = table
        return original_resolver(cfg)

    monkeypatch.setattr(app_module, "daemon_resolver", resolver)

    app = create_app(config=_config(tmp_path), token="test-token")
    app.state.bound_port = 41002
    app.state.publish_on_ready = True
    app.state.supersession_client_factory = lambda _ep: SimpleNamespace(
        drain=lambda **_kwargs: {"drained": True},
        shutdown=lambda: {"shutting_down": True},
        undrain=lambda: {"draining": False},
    )

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200

    table = observed["table"]
    assert table["active"]["port"] == 41002
    assert table["active"]["pid"] is not None
    assert table["active"]["generation"] == 2
    assert table["previous"]["port"] == 41001


def test_normal_start_replaces_bound_pidless_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import errno
    import socket

    from agent_bridge.db import Database
    from agent_bridge.retirement_store import storage_boundary

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv(
        "AGENT_WORKTREES_PROJECTS_YAML",
        str(tmp_path / "nonexistent-projects.yaml"),
    )
    monkeypatch.setenv("AGENT_BRIDGE_CORE_V2", "0")
    db = Database(_config(tmp_path).db_path)
    db.close()
    routing.publish_active_with_previous_guarded(
        tmp_path, bind="127.0.0.1", port=41011,
        attest_storage=lambda _: storage_boundary(tmp_path, db.db_path),
    )
    connect = socket.create_connection

    def no_listener(address: tuple[str, int], *args: Any, **kwargs: Any) -> socket.socket:
        if address == ("127.0.0.1", 41011):
            raise ConnectionRefusedError(errno.ECONNREFUSED, "fixture: no listener")
        return connect(address, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", no_listener)

    original_resolver = app_module.daemon_resolver
    observed: dict[str, Any] = {}

    def resolver(cfg: ServiceConfig) -> Any:
        observed["table"] = _table(tmp_path)
        return original_resolver(cfg)

    monkeypatch.setattr(app_module, "daemon_resolver", resolver)

    app = create_app(config=_config(tmp_path), token="test-token")
    app.state.bound_port = 41012
    app.state.publish_on_ready = True
    app.state.supersession_client_factory = lambda _ep: SimpleNamespace(
        drain=lambda **_kwargs: {"drained": True},
        shutdown=lambda: {"shutting_down": True},
        undrain=lambda: {"draining": False},
    )

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200

    table = observed["table"]
    assert table["active"]["port"] == 41012
    assert table["previous"]["port"] == 41011


def test_passive_start_does_not_publish_before_resolver_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv(
        "AGENT_WORKTREES_PROJECTS_YAML",
        str(tmp_path / "nonexistent-projects.yaml"),
    )
    old = routing.publish_active(
        tmp_path,
        bind="127.0.0.1",
        port=42001,
        pid=222,
        version="old",
    )

    original_resolver = app_module.daemon_resolver
    observed: dict[str, Any] = {}

    def resolver(cfg: ServiceConfig) -> Any:
        observed["table"] = _table(tmp_path)
        return original_resolver(cfg)

    monkeypatch.setattr(app_module, "daemon_resolver", resolver)

    app = create_app(config=_config(tmp_path), token="test-token")
    app.state.bound_port = 42002
    app.state.publish_on_ready = False
    app.state.supersession_client_factory = lambda _ep: pytest.fail(
        "passive startup must not retire the orchestrator-owned predecessor"
    )

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200

    table = observed["table"]
    assert table["active"]["port"] == 42001
    assert table["active"]["generation"] == old.generation
    assert "previous" not in table


def test_normal_start_without_previous_does_not_start_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv(
        "AGENT_WORKTREES_PROJECTS_YAML",
        str(tmp_path / "nonexistent-projects.yaml"),
    )

    app = create_app(config=_config(tmp_path), token="test-token")
    app.state.bound_port = 42502
    app.state.publish_on_ready = True
    app.state.supersession_client_factory = lambda _ep: pytest.fail(
        "startup without a predecessor must not create a retirement client"
    )

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200

    table = _table(tmp_path)
    assert table["previous"]["port"] == 42502


@pytest.mark.parametrize("confirmed_exit", [False, True])
def test_normal_start_preserves_held_writer_until_native_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, confirmed_exit: bool,
) -> None:
    import time
    from unittest.mock import AsyncMock

    from agent_bridge import retirement_store, source_start
    from agent_bridge.db import Database
    from agent_bridge.runtime_version import RUNNING_VERSION_FILE, write_running_version
    from test_retirement_store import retain_fixture_deletion
    from zdd import diagnostics, process_exit

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_WORKTREES_PROJECTS_YAML", str(tmp_path / "nonexistent-projects.yaml"))
    monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
    monkeypatch.setattr(retirement_store, "birth_identity", lambda pid: f"fixture:{pid}")
    older = routing.publish_active(tmp_path, bind="127.0.0.1", port=41020, pid=300, process_start_time="300")
    original, _ = routing.publish_active_with_previous(
        tmp_path, bind="127.0.0.1", port=41021, pid=301, process_start_time="301", demote_existing=True,
    )
    monkeypatch.setattr(routing, "_listening", lambda _host, port: port == older.port)
    monkeypatch.setattr(process_exit, "open_process", lambda pid, birth: process_exit.ProcessExitReference(
        pid, birth, lambda _timeout: False, lambda: None,
    ))

    def native_exit(pid: int, birth: str) -> bool:
        assert (pid, birth) == (original.pid, original.process_start_time)
        if not confirmed_exit:
            raise PermissionError("fixture: native exit evidence unavailable")
        return True

    monkeypatch.setattr(process_exit, "observe_original_exit", native_exit)
    config = _config(tmp_path)
    if not confirmed_exit:
        config.enable_credential_relay = True
    write_running_version(tmp_path, pid=original.pid, version="incumbent", generation_id="incumbent-generation")
    marker = tmp_path / RUNNING_VERSION_FILE
    original_marker = marker.read_bytes()
    db = Database(config.db_path)
    try:
        db.create_session("held", "held", None, str(tmp_path), "local", "idle", time.time())
        operations = retain_fixture_deletion(db, "held")
        with monkeypatch.context() as native_owner:
            native_owner.setattr("agent_bridge.retirement_store.os.getpid", lambda: original.pid)
            retirement_store.bind_retirement_store(db, original.port, operations=operations)
    finally:
        db.close()
    publish = source_start._publish_selected_route
    observed: dict[str, Any] = {}

    def guarded_publish(*args: Any, **kwargs: Any) -> tuple[routing.Endpoint, routing.Endpoint | None]:
        observed.update(_table(tmp_path))
        return publish(*args, **kwargs)

    monkeypatch.setattr(source_start, "_publish_selected_route", guarded_publish)
    monkeypatch.setattr(app_module, "_retire_previous_daemon", AsyncMock())
    app = create_app(config=config, token="fixture-token")
    app.state.bound_port = 41022
    app.state.publish_on_ready = True
    if confirmed_exit:
        with TestClient(app) as client:
            assert client.get("/health").status_code == 200
            table = routing.read_table(tmp_path)
            assert table is not None and table["previous"] == original.to_dict()
            running = json.loads(marker.read_text(encoding="utf-8"))
            assert running["pid"] == os.getpid()
            assert running["generation_id"] == app.state.session_manager._generation_id
    else:
        with pytest.raises(RuntimeError, match="Cannot start agent-bridge"):
            with TestClient(app):
                pass
        table = routing.read_table(tmp_path)
        assert table is not None and table["active"] == original.to_dict()
        assert marker.read_bytes() == original_marker
    assert observed["active"] == original.to_dict() and observed["previous"] == older.to_dict()


def test_marker_publication_never_overwrites_a_newer_route_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import runtime_version
    from zdd import diagnostics

    monkeypatch.setattr(runtime_version, "install_dir", lambda: tmp_path)
    monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
    stale = routing.publish_active(tmp_path, bind="127.0.0.1", port=41023, pid=301, process_start_time="301")
    routing.publish_active(tmp_path, bind="127.0.0.1", port=41024, pid=302, process_start_time="302")
    runtime_version.write_running_version(tmp_path, pid=302, generation_id="newer-generation")
    marker = tmp_path / runtime_version.RUNNING_VERSION_FILE
    previous = marker.read_bytes()
    runtime_version.record_startup_version(
        SimpleNamespace(_generation_id="stale-generation"), published=stale, stage=False,
        write_without_generation=True,
    )
    assert marker.read_bytes() == previous


def test_startup_failure_restores_previous_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_bridge.runtime_version import RUNNING_VERSION_FILE, write_running_version
    from zdd import diagnostics

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv(
        "AGENT_WORKTREES_PROJECTS_YAML",
        str(tmp_path / "nonexistent-projects.yaml"),
    )
    monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
    monkeypatch.setattr(routing, "_listening", lambda _host, port: port == 43001)
    incumbent_pid = os.getpid() + 1
    incumbent = routing.publish_active(
        tmp_path,
        bind="127.0.0.1",
        port=43001,
        pid=incumbent_pid,
        version="old",
    )
    _enroll(tmp_path, incumbent, monkeypatch)
    write_running_version(tmp_path, pid=incumbent_pid, version="old", generation_id="incumbent-generation")
    marker = tmp_path / RUNNING_VERSION_FILE
    original_marker = marker.read_bytes()

    def fail_resolver(cfg: ServiceConfig) -> None:
        raise RuntimeError("resolver failed")

    monkeypatch.setattr(app_module, "daemon_resolver", fail_resolver)

    app = create_app(config=_config(tmp_path), token="test-token")
    app.state.bound_port = 43002
    app.state.publish_on_ready = True

    with pytest.raises(RuntimeError, match="resolver failed"):
        with TestClient(app):
            pass

    table = _table(tmp_path)
    assert table["active"]["port"] == incumbent.port
    assert table["active"]["pid"] == incumbent.pid
    assert marker.read_bytes() == original_marker


def test_cmd_start_refuses_forward_published_during_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv(
        "AGENT_WORKTREES_PROJECTS_YAML",
        str(tmp_path / "nonexistent-projects.yaml"),
    )

    def publish_forward(_config_dir: Path, *, database: Path) -> None:
        assert database == tmp_path / "test.db"
        (tmp_path / "active.json").write_text(
            '{"active":{"bind":"127.0.0.1","port":62254,"forwarded":true}}',
            encoding="utf-8",
        )

    import agent_bridge.config as bridge_config
    import agent_bridge.lifecycle_hooks as lifecycle_hooks
    import agent_bridge.watchdog as watchdog
    import agent_bridge.winjob as winjob
    from agent_bridge import service_start_cli

    monkeypatch.setattr(lifecycle_hooks, "startup_sweep", publish_forward)
    monkeypatch.setattr(bridge_config, "config_dir", lambda: tmp_path)
    monkeypatch.setattr(bridge_config, "load_config", lambda: _config(tmp_path))
    monkeypatch.setattr(bridge_config, "migrate_config", lambda cfg: cfg)
    monkeypatch.setattr(bridge_config, "write_default_config", lambda _cfg: None)
    monkeypatch.setattr(bridge_config, "load_or_create_auth_token", lambda: "test-token")
    monkeypatch.setattr(service_start_cli._core(), "_INSTALL_DIR", str(tmp_path))
    monkeypatch.setattr(winjob, "setup_kill_on_close_job", lambda: None)
    monkeypatch.setattr(watchdog, "arm_serving_watchdog", lambda *a, **k: None)

    service_start_cli._cmd_start(
        argparse.Namespace(port=0, bind=None, idle_shutdown=None, passive=False)
    )

    assert "SKIP:" in capsys.readouterr().out
    assert routing.read_table(tmp_path) == {
        "active": {"bind": "127.0.0.1", "port": 62254, "forwarded": True}
    }


def test_startup_failure_does_not_overwrite_newer_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv(
        "AGENT_WORKTREES_PROJECTS_YAML",
        str(tmp_path / "nonexistent-projects.yaml"),
    )
    incumbent = routing.publish_active(
        tmp_path,
        bind="127.0.0.1",
        port=43101,
        pid=os.getpid(),
        version="old",
    )
    _enroll(tmp_path, incumbent, monkeypatch)

    def fail_after_successor_publish(cfg: ServiceConfig) -> None:
        routing.publish_active(
            tmp_path,
            bind="127.0.0.1",
            port=43103,
            pid=333,
            version="successor",
            demote_existing=True,
        )
        raise RuntimeError("resolver failed")

    monkeypatch.setattr(
        app_module, "daemon_resolver", fail_after_successor_publish
    )

    app = create_app(config=_config(tmp_path), token="test-token")
    app.state.bound_port = 43102
    app.state.publish_on_ready = True

    with pytest.raises(RuntimeError, match="resolver failed"):
        with TestClient(app):
            pass

    table = _table(tmp_path)
    assert table["active"]["port"] == 43103
    assert table["active"]["pid"] == 333


def test_promoted_passive_daemon_clears_its_route_on_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv(
        "AGENT_WORKTREES_PROJECTS_YAML",
        str(tmp_path / "nonexistent-projects.yaml"),
    )

    app = create_app(config=_config(tmp_path), token="test-token")
    app.state.bound_port = 44002
    app.state.publish_on_ready = False

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        routing.publish_active(
            tmp_path,
            bind="127.0.0.1",
            port=44002,
            pid=os.getpid(),
            version="promoted",
        )

    table = _table(tmp_path)
    assert "active" not in table
    assert table["previous"]["port"] == 44002


def test_promoted_passive_daemon_does_not_clear_newer_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv(
        "AGENT_WORKTREES_PROJECTS_YAML",
        str(tmp_path / "nonexistent-projects.yaml"),
    )

    app = create_app(config=_config(tmp_path), token="test-token")
    app.state.bound_port = 44102
    app.state.publish_on_ready = False

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        routing.publish_active(
            tmp_path,
            bind="127.0.0.1",
            port=44102,
            pid=os.getpid(),
            version="promoted",
        )
        routing.publish_active(
            tmp_path,
            bind="127.0.0.1",
            port=44103,
            pid=444,
            version="successor",
            demote_existing=True,
        )

    table = _table(tmp_path)
    assert table["active"]["port"] == 44103
    assert table["active"]["pid"] == 444
