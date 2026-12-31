"""The JSON view joins Bridge's flat turn evidence without deriving it from liveness."""

from __future__ import annotations

import json
import subprocess
import time
from argparse import Namespace
from pathlib import Path
from typing import Any

import pytest

from agent_procutil.owned_budget import OwnedExecutionBudget
from agent_procutil.owned_process import OwnedCleanupError
from agent_worktrees import (
    _peer_launch, bridge_turn_evidence as turns, config, list_views_cli as fleet,
    list_cache, list_inventory, peer_launch_adapter, session_tracking_cli, tracking,
    worktrees_client, worktrees_projection, worktrees_reporting,
)
from worktree_identity import WorktreeMachineIdentity

_STAMP = "2026-12-27T21:56:01.125Z"
_FIELDS = ("turn_state", "last_activity_at", "undelivered_inbox_depth", "turn_state_source")
_REPORTER = {
    "version": 1, "status": "resolved", "hostname": "lab-wsl",
    "machine": "lab", "environment": "wsl", "execution_machine": "lab-wsl",
}
_FAILED_REPORTER = {"version": 1, "status": "unavailable"}
_FAILED_MACHINE = {"status": "unavailable", "reason": "invalid-machine-registry"}


def _roster_row(machine: str, environment: str, native: str) -> dict[str, Any]:
    physical = machine.removesuffix("-wsl")
    return {
        "id": "same-wt", "repo": "example", "state": "active",
        **WorktreeMachineIdentity(physical, environment, machine).to_record_fields(),
        "reciprocal_relation": {"binding": {"state": "bound-here", "session_id": native}},
    }


def _bridge_row(machine: str, native: str, **extra: Any) -> dict[str, Any]:
    return {
        "handle": "same-wt", "project": "example", "machine": machine,
        "worktree_id": "same-wt", "session_id": native, "live": True,
        "turn_state": "idle", "turn_state_source": "registration",
        "last_activity_at": _STAMP, "undelivered_inbox_depth": 0,
        **extra,
    }


def _fields(row: dict[str, Any]) -> tuple[object, ...]:
    return tuple(row[field] for field in _FIELDS)


def _fake_peer(
    monkeypatch: pytest.MonkeyPatch, report: object,
) -> list[tuple[list[str], dict[str, Any]]]:
    calls: list[tuple[list[str], dict[str, Any]]] = []
    monkeypatch.setattr(turns, "_selected_bridge", lambda _budget: (["selected"], {"AGENT_BRIDGE_NO_ENSURE": "1"}))

    def capture(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, json.dumps(report), "")

    monkeypatch.setattr(turns, "run_caller_owned", capture)
    return calls


def test_fleet_snapshot_joins_one_batch_for_mirrored_and_probed_rows(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(config, "load_config", lambda: None)
    monkeypatch.setattr(config, "project_name", lambda: "example")
    monkeypatch.setattr(fleet, "_fleet_targets", lambda _cfg: [
        ("lab", "windows", "lab", "pwsh", False), ("lab", "wsl", "lab-wsl", "bash", True),
        ("stale", "linux", "stale", "bash", False),
    ])
    monkeypatch.setattr(fleet, "_read_local_fleet_mirror", lambda *_a, **_kw: {})
    monkeypatch.setattr(fleet, "_mirror_peer_index", lambda *_a, **_kw: ({"lab:windows": {}}, {}, 1))

    def host(machine: str, env: str, native: str) -> dict[str, Any]:
        return {
            "machine": machine.removesuffix("-wsl"), "env": env, "reachable": True,
            fleet.PROBE_STARTED_KEY: time.monotonic(),
            "projection": {
                "quality": "current", "roster_count": 1, "selected_count": 1,
                "freshness": {"refreshed_age_s": 1.0, "bound_s": 120.0},
            },
            "worktrees": [_roster_row(machine, env, native)],
        }

    mirrored = host("lab", "windows", "win-head")
    probed = [host("lab-wsl", "wsl", "wsl-head"), host("stale", "linux", "stale-head")]
    probed[1]["availability"] = {"status": "stale"}
    monkeypatch.setattr(fleet, "_mirror_host_row", lambda *_a, **_kw: mirrored)
    monkeypatch.setattr(fleet, "_probe_targets", lambda *_a, **_kw: probed)
    calls = _fake_peer(monkeypatch, {
        "version": 1, "complete": False,
        "sources": {"hosts": {
            "lab": {"availability": "available"}, "lab-wsl": {"availability": "available"},
            "stale": {"availability": "available"}, "offline": {"availability": "unavailable"},
        }},
        "bridges": [
            _bridge_row("lab", "win-head", route={"host": "lab"}),
            _bridge_row("lab-wsl", "wsl-head", route={"host": "lab-wsl"}, turn_state="busy",
                        turn_state_source="mux", undelivered_inbox_depth=None),
            _bridge_row("lab-wsl", "predecessor", route={"host": "lab-wsl"}, turn_state="error"),
            _bridge_row("stale", "stale-head", route={"host": "stale"}, turn_state="input_required"),
        ],
    })
    assert fleet.run_fleet(["--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    win, wsl, stale = [host_row["worktrees"][0] for host_row in payload["hosts"]]
    assert _fields(win) == ("idle", _STAMP, 0, "registration")
    assert _fields(wsl) == ("busy", _STAMP, None, "mux")
    assert _fields(stale) == (None, None, None, None)
    assert win["state"] == wsl["state"] == "active"
    [(argv, options)] = calls
    assert argv == ["selected", "--project", "example", "list", "--json", "--fleet"]
    assert options["env"]["AGENT_BRIDGE_NO_ENSURE"] == "1"
    assert 0 < options["budget"].deadline - time.monotonic() <= 20


def test_fleet_evidence_rejects_unavailable_hosts_duplicates_and_foreign_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        _roster_row("lab-wsl", "wsl", name)
        for name in ("unavailable", "duplicate", "foreign", "old", "malformed")
    ]
    report = {"version": 1, "sources": {"hosts": {
        "online": {"availability": "available"}, "offline": {"availability": "unavailable"},
    }}, "bridges": [
        _bridge_row("lab-wsl", "unavailable", route={"host": "offline"}),
        _bridge_row("lab-wsl", "duplicate", route={"host": "online"}),
        _bridge_row("lab-wsl", "duplicate", route={"host": "online"}, turn_state="error"),
        _bridge_row("lab", "foreign", route={"host": "online"}),
        _bridge_row("lab-wsl", "foreign", project="elsewhere", route={"host": "online"}),
        _bridge_row("lab-wsl", "foreign", worktree_id="elsewhere", route={"host": "online"}),
        {"machine": "lab-wsl", "session_id": "old", "project": "example",
         "worktree_id": "same-wt", "live": True, "route": {"host": "online"}},
        _bridge_row("lab-wsl", "malformed", route={"host": "online"},
                    turn_state="running", undelivered_inbox_depth=False,
                    last_activity_at="2026-02-31T10:00:00Z"),
    ]}
    _fake_peer(monkeypatch, report)
    turns.annotate_fleet([{
        "reachable": True, "worktrees": rows, fleet.PROBE_STARTED_KEY: time.monotonic(),
        "projection": {"quality": "current", "freshness": {"refreshed_age_s": 0, "bound_s": 60}},
    }], "example", 1)
    assert [_fields(row) for row in rows] == [(None, None, None, None)] * len(rows)


def test_fleet_preserves_native_registry_fields_from_the_delivered_bridge_shape(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    cases = ("running", "no-turn", "unregistered", "older", "unavailable", "malformed")
    monkeypatch.setattr(config, "load_config", lambda: None)
    monkeypatch.setattr(config, "project_name", lambda: "example")
    monkeypatch.setattr(fleet, "_fleet_targets", lambda _cfg: [
        (name, "wsl", name, "bash", False) for name in cases
    ])

    def host(name: str) -> dict[str, Any]:
        record = _roster_row(f"{name}-wsl", "wsl", f"{name}-head")
        return {
            "machine": name, "env": "wsl", "reachable": True,
            fleet.PROBE_STARTED_KEY: time.monotonic(),
            "reporting_context": {"version": 1, "status": "unavailable"} if name == "unavailable"
            else {**_REPORTER, "machine": name, "execution_machine": f"{name}-wsl"},
            "projection": {
                "quality": "current", "roster_count": 1, "selected_count": 1,
                "freshness": {"refreshed_age_s": 1, "bound_s": 120},
            },
            "worktrees": [worktrees_reporting.publication_row({**record, "status": "active"})],
        }

    monkeypatch.setattr(fleet, "_probe_targets", lambda *_a, **_kw: [host(name) for name in cases])
    observed = {
        "turn_state": "running", "turn_state_source": "registry",
        "last_activity_at": 1798419265.125, "liveness": "active",
        "registered_at": 1798419200, "updated_at": 1798419265.25, "undelivered_inbox_depth": 0,
    }
    unknown = dict.fromkeys(observed)
    evidence = {
        "running": observed, "no-turn": {**observed, "turn_state": None, "last_activity_at": None},
        "unregistered": unknown,
        "older": {key: value for key, value in observed.items() if key != "turn_state_source"},
        "unavailable": observed,
        "malformed": {"turn_state_source": "registry", "turn_state": "busy", "liveness": False,
                      "last_activity_at": True, "registered_at": float("inf"),
                      "updated_at": _STAMP, "undelivered_inbox_depth": False},
    }
    calls = _fake_peer(monkeypatch, {
        "version": 1, "complete": True,
        "sources": {"hosts": {f"{name}-wsl": {"availability": "available"} for name in cases}},
        "bridges": [
            {
                "machine": f"{name}-wsl", "project": "example", "worktree_id": "same-wt",
                "session_id": f"{name}-head", "route": {"host": f"{name}-wsl"},
                "live": True, "status": "running", **evidence[name],
            }
            for name in cases
        ],
    })
    assert fleet.run_fleet(["--json", "--refresh"]) == 0
    by_host = {row["machine"]: row["worktrees"][0] for row in json.loads(capsys.readouterr().out)["hosts"]}
    assert len(calls) == 1
    assert {key: by_host["running"][key] for key in observed} == observed
    assert {key: by_host["no-turn"][key] for key in observed} == evidence["no-turn"]
    for name in ("unregistered", "older", "unavailable"):
        assert {key: by_host[name][key] for key in observed} == unknown
    assert {key: by_host["malformed"][key] for key in observed} == {**unknown, "turn_state_source": "registry"}
    wid, encoded = worktrees_projection._encode_row(by_host["running"])
    assert wid == "same-wt" and {key: json.loads(encoded)[key] for key in observed} == observed
    assert all(row["status"] == "active" for row in by_host.values())


def test_current_list_does_not_reenter_bridge_for_reciprocal_reads(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    source = worktrees_reporting.publication_row(_roster_row("lab-wsl", "wsl", "head"))
    monkeypatch.setattr(worktrees_client, "read_current", lambda *_a, **_kw: {
        "worktrees": [source], "reporting_context": _REPORTER,
    })
    monkeypatch.setattr(config, "project_name", lambda: "example")
    monkeypatch.setattr(list_cache, "cache_key", lambda *_a, **_kw: "not-cached")
    monkeypatch.setattr(list_cache, "note_demand", lambda *_a, **_kw: None)
    calls = _fake_peer(monkeypatch, {
        "version": 1, "sources": {}, "bridges": [_bridge_row("lab-wsl", "head")],
    })
    assert worktrees_client.emit_current(Namespace(tracking_status="all", json=True)) == 0
    emitted = json.loads(capfd.readouterr().out)["worktrees"][0]
    assert _fields(emitted) == ("idle", _STAMP, 0, "registration")
    assert "machine" not in emitted
    wid, encoded = worktrees_projection._encode_row(emitted)
    assert wid == "same-wt" and _fields(json.loads(encoded)) == _fields(emitted)
    for flag in ("passive", "mux_details", "cache_only"):
        assert worktrees_client.emit_current(Namespace(tracking_status="all", json=True, **{flag: True})) == 0
        assert not set(_FIELDS).intersection(json.loads(capfd.readouterr().out)["worktrees"][0])
    assert len(calls) == 1
    assert "turn_state" not in source


def test_cross_project_view_qualifies_identity_by_each_projects_reporter(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(list_inventory, "discover_worktree_projects", lambda: ["example", "other"])
    source = _roster_row("lab-wsl", "wsl", "head")

    def read(request: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        if request["project"] == "example":
            return {"worktrees": [worktrees_reporting.publication_row(source)], "reporting_context": _REPORTER}
        return {
            "worktrees": [{**source, "repo": "other"}], "reporting_context": _FAILED_REPORTER,
        }

    monkeypatch.setattr(worktrees_client, "read_current", read)
    _fake_peer(monkeypatch, {"version": 1, "sources": {}, "bridges": [
        _bridge_row("lab-wsl", "head"),
        _bridge_row("lab-wsl", "head", project="other", turn_state="busy"),
    ]})
    assert list_inventory.cmd_list_all_projects(Namespace(all_projects=True, json=True)) == 0
    by_repo = {row["repo"]: row for row in json.loads(capfd.readouterr().out)["worktrees"]}
    assert _fields(by_repo["example"]) == ("idle", _STAMP, 0, "registration")
    assert _fields(by_repo["other"]) == (None, None, None, None)


def test_explicitly_unavailable_machine_context_never_joins_fallback_hostname(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _roster_row("lab-wsl", "wsl", "head")
    row["machine_context"] = _FAILED_MACHINE
    calls = _fake_peer(monkeypatch, {
        "version": 1, "sources": {}, "bridges": [_bridge_row("lab-wsl", "head")],
    })
    turns.annotate_list([row], Namespace())
    assert not set(_FIELDS).intersection(row)
    assert calls == []


def test_current_view_preserves_legacy_shape_when_bridge_has_no_turn_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _roster_row("lab-wsl", "wsl", "head")
    original = dict(row)
    _fake_peer(monkeypatch, {"version": 1, "sources": {}, "bridges": [{
        key: value for key, value in _bridge_row("lab-wsl", "head").items() if key not in _FIELDS
    }]})
    turns.annotate_list([row], Namespace())
    assert row == original


def test_session_view_uses_each_native_id_and_refuses_conflicting_ownership(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import profile_assignment, sessions

    records = [
        tracking.WorktreeRecord(
            worktree_id=wid, repo="example", branch=wid, worktree_path=f"/{wid}",
            machine="lab-wsl", platform="wsl", status="active", started_at=_STAMP,
            last_resumed_at=_STAMP, resume_count=0, title=None, completed_at=None,
        ) for wid in ("same-wt", "other-wt", "fallback-wt")
    ]
    monkeypatch.setattr(tracking.WorktreeRecord, "machine_fields", property(
        lambda record: {"machine": "lab-wsl", **(
            {"machine_context": _FAILED_MACHINE} if record.worktree_id == "fallback-wt" else {}
        )},
    ))
    monkeypatch.setattr(config, "tracking_dir", lambda: None)
    monkeypatch.setattr(tracking, "list_records", lambda _path: records)
    monkeypatch.setattr(sessions, "list_worktree_sessions", lambda record: (
        [{"id": "prior"}, {"id": "head", "is_head": True}, {"id": "collision"}]
        if record.worktree_id == "same-wt" else
        [{"id": "collision"}] if record.worktree_id == "other-wt" else [{"id": "fallback"}]
    ))
    monkeypatch.setattr(profile_assignment, "assignment_for_session", lambda *_a: None)
    calls = _fake_peer(monkeypatch, {"version": 1, "sources": {}, "bridges": [
        _bridge_row("lab-wsl", "head", turn_state="autopilot_stopped", undelivered_inbox_depth=2),
        _bridge_row("lab-wsl", "prior", turn_state="input_required", turn_state_source="managed"),
        _bridge_row("lab-wsl", "collision", turn_state="busy"),
        _bridge_row("lab-wsl", "fallback", worktree_id="fallback-wt", turn_state="busy"),
    ]})
    assert session_tracking_cli.cmd_list_sessions(Namespace()) == 0
    by_id = {row["id"]: row for row in json.loads(capfd.readouterr().out)["sessions"]}
    assert _fields(by_id["head"]) == ("autopilot_stopped", _STAMP, 2, "registration")
    assert _fields(by_id["prior"]) == ("input_required", _STAMP, 0, "managed")
    assert _fields(by_id["collision"]) == (None, None, None, None)
    assert _fields(by_id["fallback"]) == (None, None, None, None)
    assert len(calls) == 1


def test_same_cell_adds_no_ensure_only_to_the_validated_peer_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", "owner-receipt")
    monkeypatch.setenv("AGENT_BRIDGE_INSTALL_DIR", "caller")
    monkeypatch.setattr(peer_launch_adapter, "context_reference", lambda: (Path("owner"), "receipt"))

    def resolve(
        owner: str, root: Path, context: str, plugin: str, *, allow_native: bool,
    ) -> tuple[dict[str, str], dict[str, str], Path]:
        assert (owner, root, context, plugin, allow_native) == (
            "agent-worktrees", Path("owner"), "receipt", "agent-bridge", False,
        )
        return {"pluginRoot": "peer"}, {"AGENT_BRIDGE_INSTALL_DIR": "peer"}, Path("python")

    monkeypatch.setattr(_peer_launch, "_resolve_peer", resolve)
    monkeypatch.setattr(_peer_launch, "retained_runtime_identity", lambda *_a: "installed-slot")
    monkeypatch.setattr(
        _peer_launch, "retained_runtime_prefix",
        lambda root, python, module, *, runtime_identity: [str(root), str(python), module, runtime_identity],
    )
    prefix, environment = turns._selected_bridge(OwnedExecutionBudget.from_timeout(1, cleanup_reserve=0.1))
    assert prefix == ["peer", "python", "agent_bridge", "installed-slot"]
    assert environment["AGENT_BRIDGE_NO_ENSURE"] == "1"
    assert environment["AGENT_BRIDGE_INSTALL_DIR"] == "peer"


def test_unconfirmed_bridge_child_cleanup_preserves_custody(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _roster_row("lab-wsl", "wsl", "head")
    job = object()
    retained = OwnedCleanupError(None, job=job)
    _fake_peer(monkeypatch, None)

    def fail(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise retained

    monkeypatch.setattr(turns, "run_caller_owned", fail)
    with pytest.raises(OwnedCleanupError) as error:
        turns.annotate_list([row], Namespace())
    assert error.value is retained and error.value.job is job
    assert not set(_FIELDS).intersection(row)


def test_observe_reads_local_bridge_loopback_http_without_spawning_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import http.server
    import threading

    received: list[tuple[str, str | None]] = []
    report = {
        "version": 1,
        "complete": True,
        "sources": {"hosts": {"lab-wsl": {"availability": "available"}}},
        "bridges": [
            _bridge_row(
                "lab-wsl", "head", route={"host": "lab-wsl"}, status="live", control="live",
                turn_state="busy", turn_state_source="mux",
            )
        ],
    }

    class _Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:  # noqa: N802
            received.append((self.path, self.headers.get("Authorization")))
            if self.path == "/health":
                payload = json.dumps({
                    "service": "agent-bridge",
                    "protocol_version": 53,
                    "min_protocol_version": 1,
                    "capabilities": {
                        "bridge_inventory": 3,
                        "bridge_fleet": 1,
                        "bridge_fleet_transport": 1,
                    },
                    "federation": {
                        "enabled": True,
                        "connected": True,
                        "fleet_bridge_reflection": {"enabled": True, "state": "ready"},
                    },
                }).encode("utf-8")
            else:
                payload = json.dumps({
                    **report,
                    "federation_feed": {"state": "ready", "ssh_probes": 0},
                }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        (tmp_path / "active.json").write_text(
            json.dumps({"active": {"bind": "127.0.0.1", "port": port, "pid": 123, "generation": 1}}),
            encoding="utf-8",
        )
        (tmp_path / "auth.yaml").write_text('token: "loopback-test-tok"\n', encoding="utf-8")
        monkeypatch.setattr(
            turns,
            "_selected_bridge",
            lambda _budget: (
                ["should-not-run"],
                {"AGENT_BRIDGE_NO_ENSURE": "1", "AGENT_BRIDGE_CONFIG_DIR": str(tmp_path)},
            ),
        )

        def forbid_spawn(*_a: Any, **_kw: Any) -> subprocess.CompletedProcess[str]:
            raise AssertionError("subprocess fallback must not run when loopback HTTP succeeds")

        monkeypatch.setattr(turns, "run_caller_owned", forbid_spawn)

        row = _roster_row("lab-wsl", "wsl", "head")
        turns.annotate_fleet([{
            "reachable": True, "worktrees": [row], fleet.PROBE_STARTED_KEY: time.monotonic(),
            "projection": {"quality": "current", "freshness": {"refreshed_age_s": 0, "bound_s": 60}},
        }], "example", 2.0)

        assert _fields(row) == ("busy", _STAMP, 0, "mux")
        assert len(received) == 2
        assert received[0][0] == "/health"
        assert received[1][0] == "/api/v1/bridges?project=example&fleet=true&transport=federation"
        assert received[1][1] == "Bear" + "er loopback-test-tok"
    finally:
        server.shutdown()
        server.server_close()


def test_observe_falls_back_on_non_loopback_bind_unconfirmed_rows_and_http_budget_overrun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import http.server
    import threading

    # 1) Non-loopback bind is rejected without sending the bearer token.
    (tmp_path / "active.json").write_text(
        json.dumps({"active": {"bind": "0.0.0.0", "port": 9280, "pid": 123, "generation": 1}}),
        encoding="utf-8",
    )
    (tmp_path / "auth.yaml").write_text('token: "secret-tok"\n', encoding="utf-8")
    assert turns._loopback_bridge_endpoint({"AGENT_BRIDGE_CONFIG_DIR": str(tmp_path)}) is None

    # 2) Unconfirmed row, trickling body overrun, and unenrolled fleet all fall back cleanly with budget left.
    mode = {"kind": "unconfirmed"}
    bridge_paths: list[str] = []

    class _FallbackHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health":
                caps: dict[str, int] = {"bridge_inventory": 3, "bridge_fleet": 1, "bridge_fleet_transport": 1}
                health_body: dict[str, Any] = {
                    "service": "agent-bridge",
                    "protocol_version": 53,
                    "min_protocol_version": 1,
                    "capabilities": caps,
                }
                if mode["kind"] == "old_protocol":
                    health_body["protocol_version"] = 43
                elif mode["kind"] == "future_protocol":
                    health_body["protocol_version"] = 54
                    health_body["min_protocol_version"] = 54
                elif mode["kind"] == "missing_protocol":
                    health_body.pop("protocol_version")
                payload = json.dumps(health_body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            bridge_paths.append(self.path)
            if mode["kind"] == "trickle":
                # Trickle 1 byte every 25ms for >1s to prove total wall-clock deadline aborts read.
                body = b'{"version":1,"complete":true,"sources":{},"bridges":[]}' + (b" " * 100)
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    for idx in range(len(body)):
                        self.wfile.write(body[idx:idx + 1])
                        self.wfile.flush()
                        time.sleep(0.025)
                except OSError:
                    pass
                return
            payload = json.dumps({
                "version": 1, "complete": True, "sources": {},
                "bridges": [_bridge_row("lab-wsl", "head")],  # missing status & control
            }).encode("utf-8")
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except OSError:
                pass

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FallbackHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        (tmp_path / "active.json").write_text(
            json.dumps({"active": {"bind": "127.0.0.1", "port": port, "pid": 123, "generation": 1}}),
            encoding="utf-8",
        )
        monkeypatch.setattr(
            turns,
            "_selected_bridge",
            lambda _budget: (
                ["selected"],
                {"AGENT_BRIDGE_NO_ENSURE": "1", "AGENT_BRIDGE_CONFIG_DIR": str(tmp_path)},
            ),
        )
        fallback_calls: list[tuple[list[str], float]] = []

        def fake_spawn(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            fallback_calls.append((argv, kw["budget"].deadline - time.monotonic()))
            return subprocess.CompletedProcess(
                argv, 0, json.dumps({"version": 1, "sources": {"hosts": {"lab-wsl": {"availability": "available"}}}, "bridges": [_bridge_row("lab-wsl", "head", route={"host": "lab-wsl"})]}), "",
            )

        monkeypatch.setattr(turns, "run_caller_owned", fake_spawn)

        row1 = _roster_row("lab-wsl", "wsl", "head")
        turns.annotate_list([row1], Namespace(), deadline=time.monotonic() + 2.0)
        assert _fields(row1) == ("idle", _STAMP, 0, "registration")

        mode["kind"] = "trickle"
        row2 = _roster_row("lab-wsl", "wsl", "head")
        turns.annotate_list([row2], Namespace(), deadline=time.monotonic() + 1.0)
        assert _fields(row2) == ("idle", _STAMP, 0, "registration")
        assert len(fallback_calls) == 2
        assert fallback_calls[1][1] > 0.25

        # Unenrolled daemon advertising both capabilities must NOT hit /api/v1/bridges on fleet=True.
        mode["kind"] = "unenrolled"
        paths_before = len(bridge_paths)
        row3 = _roster_row("lab-wsl", "wsl", "head")
        turns.annotate_fleet([{
            "reachable": True, "worktrees": [row3], fleet.PROBE_STARTED_KEY: time.monotonic(),
            "projection": {"quality": "current", "freshness": {"refreshed_age_s": 0, "bound_s": 60}},
        }], "example", 2.0)
        assert _fields(row3) == ("idle", _STAMP, 0, "registration")
        assert len(bridge_paths) == paths_before

        # Missing or incompatible HTTP protocol metadata must fall back before requesting inventory.
        for proto_mode in ("old_protocol", "future_protocol", "missing_protocol"):
            mode["kind"] = proto_mode
            paths_before = len(bridge_paths)
            row_p = _roster_row("lab-wsl", "wsl", "head")
            turns.annotate_list([row_p], Namespace(), deadline=time.monotonic() + 2.0)
            assert _fields(row_p) == ("idle", _STAMP, 0, "registration")
            assert len(bridge_paths) == paths_before
    finally:
        server.shutdown()
        server.server_close()
