from __future__ import annotations

from argparse import Namespace
import os
from pathlib import Path
from typing import Any

import pytest
from httpx import ReadTimeout
from zdd import routing
from zdd.diagnostics import process_start_time

from agent_dispatch import __main__ as cli, config, coordinator_observation
from agent_dispatch import windows_application_endpoint as endpoint
from agent_dispatch.windows_listener_birth import _snapshot_birth


@pytest.mark.skipif(os.name != "nt", reason="native process census")
def test_snapshot_birth_matches_the_exact_windows_process_token() -> None:
    pid = os.getpid()
    expected = process_start_time(pid)
    assert expected
    assert _snapshot_birth(pid) == expected


@pytest.mark.parametrize("case", [
    "match", "cli_token", "foreign", "reused", "no_birth", "bad_health", "changed", "timeout",
])
def test_restricted_client_requires_listener_birth_and_confirmed_health(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str,
) -> None:
    app = tmp_path / "dispatch"
    raw = routing.Endpoint("127.0.0.1", 9847, 42, "fixture", 7, "100").to_dict()
    table = {"active": raw}
    probes: list[str] = []
    snapshots: list[int] = []
    listeners: list[int] = []
    monkeypatch.setattr(endpoint, "_route_owner_state", lambda _: "unknown")
    monkeypatch.setattr(endpoint, "install_dir", lambda: app)
    monkeypatch.setattr(endpoint, "legacy_install_dir", lambda: tmp_path / "legacy")
    monkeypatch.setattr(config, "_windows_application_discovery", lambda: True)
    monkeypatch.setattr(config, "routing_dir", lambda: app)
    monkeypatch.setattr(config, "run_dir", lambda: app / "run")
    monkeypatch.setattr(config, "client_token", lambda: (
        "unused-ambient-fixture" if case == "cli_token" else "fixture"
    ))
    monkeypatch.delenv("AGENT_DISPATCH_URL", raising=False)

    def owner_pid(_host: str, port: int) -> int:
        listeners.append(port)
        return 43 if case == "foreign" else 42

    def birth(pid: int) -> str | None:
        snapshots.append(pid)
        return {"reused": "101", "no_birth": None}.get(case, "100")

    def read_route(_path: Path, *, strict: bool) -> dict[str, Any]:
        assert strict
        if case == "changed" and probes:
            return {"active": {**raw, "generation": 8}}
        return table

    def health(url: str, *, token: str | None, timeout: float) -> dict[str, Any]:
        assert token == "fixture" and timeout == 1
        probes.append(url)
        if case == "timeout":
            raise ReadTimeout("fixture listener did not answer")
        return {
            "status": "ok", "version": "fixture",
            "slot": {
                "role": "active", "pid": 42, "active": raw,
                "process_start_time": "101" if case == "bad_health" else "100",
            },
        }

    monkeypatch.setattr(endpoint, "_listener_pid", owner_pid)
    monkeypatch.setattr(endpoint, "restricted_listener_birth", birth)
    monkeypatch.setattr(routing, "read_table", read_route)
    monkeypatch.setattr(coordinator_observation, "_local_health", health)
    url = "http://127.0.0.1:9847"
    if case in {"match", "cli_token"}:
        if case == "cli_token":
            assert cli._resolve_client_target(Namespace(local=True, token="fixture")) == (url, "fixture")
        else:
            assert config.client_url() == url
        assert listeners == [9847, 9847] and snapshots == [42, 42]
        assert probes == [url]
        probes.clear()
        snapshots.clear()
        assert "another process or generation" in (config.reconcile_route_error(app) or "")
        monkeypatch.setattr(cli, "_client", lambda *_a, **_kw: pytest.fail("unproven retirement authority"))
        assert cli._cmd_stop_coordinator(Namespace()) == 1
        assert not probes and not snapshots
    elif case == "timeout":
        from agent_dispatch import installation_policy, remote_dispatch

        with pytest.raises(config.CoordinatorStarting, match="health is unavailable"):
            config.has_live_local_coordinator()
        monkeypatch.setattr(cli, "shared_url", lambda: "https://standby.example")
        monkeypatch.setattr(cli, "shared_token", lambda: None)
        monkeypatch.setattr(cli, "failover_machine", lambda: "standby")
        monkeypatch.setattr(remote_dispatch, "is_peer_machine", lambda _: True)
        monkeypatch.setattr(installation_policy, "windows_policy", lambda *a, **k: {
            "start_coordinator": True,
        })
        monkeypatch.setattr(cli, "_spawn_coordinator_process", lambda: pytest.fail("duplicate start"))
        monkeypatch.delenv("AGENT_DISPATCH_TASK_AUTHORITY", raising=False)
        assert cli._resolve_client_target(Namespace())[0] == "https://standby.example"
        assert cli._should_ssh_failover(Namespace()) == "standby"
        assert not cli._lazy_start_coordinator(timeout=0)
    else:
        with pytest.raises(endpoint.OwnerUnresolved):
            config.client_url()
        assert probes == ([url] if case in {"bad_health", "changed"} else [])
        if case == "foreign":
            assert not snapshots
