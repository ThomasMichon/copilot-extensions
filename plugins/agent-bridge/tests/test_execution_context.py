"""Current reporter naming remains fresh and independent of saved worktrees."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agent_bridge.app_routes import configure_serving_app
from agent_bridge.db import Database
from agent_bridge.models import ServiceConfig, TopologyProfile
from agent_bridge.routes import execution_context


def client_for(cfg: ServiceConfig) -> TestClient:
    app = configure_serving_app(cfg, "fixture", lifespan=None)
    scheme = "Be" + "arer "
    return TestClient(app, headers={"Authorization": scheme + "fixture"})


def topology(path: Path, guest: str = "guest") -> None:
    path.write_text(
        "machines:\n"
        "  native:\n"
        "    hostname: observed-host\n"
        "    physical_host: host\n"
        "    execution_platform: windows\n"
        f"  {guest}:\n"
        "    hostname: observed-host\n"
        "    physical_host: host\n"
        "    execution_platform: wsl\n",
        encoding="utf-8",
    )


def test_rename_is_visible_on_next_request_without_restarting_or_rewriting_records(tmp_path: Path) -> None:
    path = tmp_path / "machines.yaml"
    topology(path)
    cfg = ServiceConfig(topologies={"example": TopologyProfile(machines_yaml=str(path))})
    client = client_for(cfg)
    params = {"hostname": "observed-host", "environment": "wsl"}
    first = client.get("/api/v1/execution-context", params=params)
    assert first.status_code == 200
    assert first.json()["context"]["execution_machine"] == "guest"
    topology(path, "renamed-guest")
    second = client.get("/api/v1/execution-context", params=params)
    assert second.status_code == 200
    assert second.json()["context"]["execution_machine"] == "renamed-guest"
    native = client.get("/api/v1/execution-context", params={**params, "environment": "windows"})
    assert native.json()["context"]["execution_machine"] == "native"
    path.write_text("machines: [broken]", encoding="utf-8")
    assert client.get("/api/v1/execution-context", params=params).status_code == 503


@pytest.mark.parametrize("environment, expected", [
    ("windows", "new-host"), ("linux", "new-host"), ("wsl", "new-host-wsl"),
])
def test_standalone_uses_shared_unmapped_host_semantics(environment: str, expected: str) -> None:
    response = client_for(ServiceConfig()).get(
        "/api/v1/execution-context", params={"hostname": "new-host", "environment": environment},
    )
    assert response.status_code == 200
    assert response.json() == {
        "schema": execution_context.SCHEMA,
        "context": {
            "hostname": "new-host", "machine": "new-host", "environment": environment,
            "execution_machine": expected, "customization_key": None,
        },
    }


def test_unavailable_or_ambiguous_config_never_uses_the_daemons_cached_roster(tmp_path: Path) -> None:
    path = tmp_path / "machines.yaml"
    cfg = ServiceConfig(topologies={"example": TopologyProfile(machines_yaml=str(path))})
    client = client_for(cfg)
    params = {"hostname": "observed-host", "environment": "wsl"}
    assert client.get("/api/v1/execution-context", params=params).status_code == 503
    topology(path)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(
            "  another-guest:\n    hostname: observed-host\n"
            "    physical_host: host\n    execution_platform: wsl\n",
        )
    assert client.get("/api/v1/execution-context", params=params).status_code == 503
    assert client.get("/api/v1/execution-context", params={**params, "environment": "invalid"}).status_code == 422
    for malformed in (
        "machines: {guest: null}\n",
        "machines: {guest: {hostname: observed-host, execution_platform: wsl, "
        "ssh: {environments: [{alias: guest}]}}}\n",
        "machines: {guest: {ssh: {environments: [null]}}}\n",
        "machines: {guest: {ssh: {environments: broken}}}\n",
    ):
        path.write_text(malformed, encoding="utf-8")
        assert client.get("/api/v1/execution-context", params=params).status_code == 503


def test_current_context_route_retains_bridge_authentication() -> None:
    client = client_for(ServiceConfig())
    client.headers.clear()
    assert client.get(
        "/api/v1/execution-context", params={"hostname": "host", "environment": "linux"},
    ).status_code == 401


def project_topologies(tmp_path: Path) -> ServiceConfig:
    paths = [tmp_path / "first.yaml", tmp_path / "second.yaml"]
    for index, path in enumerate(paths):
        path.write_text(
            "machines:\n  native:\n    hostname: observed-host\n"
            f"    display_name: display-{index}\n    role: role-{index}\n"
            f"    environment: description-{index}\n    description: text-{index}\n"
            f"    capabilities: [capability-{index}]\n    copilot: {str(bool(index)).lower()}\n"
            f"    ssh:\n      ready: {str(bool(index)).lower()}\n      environments:\n"
            f"        - {{name: windows, alias: native, port: {22 + index}, user: user-{index}}}\n"
            f"        - {{name: wsl, alias: native-wsl, port: {2200 + index}, shell: shell-{index}}}\n",
            encoding="utf-8",
        )
    return ServiceConfig(topologies={
        str(index): TopologyProfile(machines_yaml=str(path)) for index, path in enumerate(paths)
    })


@pytest.mark.parametrize("environment, expected", [("windows", "native"), ("wsl", "native-wsl")])
def test_project_connection_and_display_differences_do_not_hide_reporter_identity(
    tmp_path: Path, environment: str, expected: str,
) -> None:
    client = client_for(project_topologies(tmp_path))
    response = client.get(
        "/api/v1/execution-context", params={"hostname": "observed-host", "environment": environment},
    )
    assert response.status_code == 200, response.text
    assert response.json()["context"]["execution_machine"] == expected


def test_reporter_heartbeat_restores_filtered_registration_after_identity_recovers(
    tmp_path: Path, tmp_db: Database,
) -> None:
    from agent_procutil.owned_process import run_caller_owned

    client = client_for(project_topologies(tmp_path))
    app: Any = client.app
    app.state.db = tmp_db
    second = tmp_path / "second.yaml"
    valid = second.read_text(encoding="utf-8")
    second.write_text(valid.replace("observed-host", "other-host"), encoding="utf-8")
    params = {"hostname": "observed-host", "environment": "windows"}
    unavailable = client.get("/api/v1/execution-context", params=params)
    assert unavailable.status_code == 503
    second.write_text(valid, encoding="utf-8")
    recovered = client.get("/api/v1/execution-context", params=params)
    assert recovered.status_code == 200
    responses = [
        {"status": response.status_code, "body": response.json()}
        for response in (unavailable, recovered)
    ]
    node = shutil.which("node")
    assert node is not None, "reporter recovery control requires Node"
    modules = (
        Path(__file__).resolve().parents[3]
        / "libs/copilot-driver-core/src/agent_remote_driver/bridge_extension"
    )
    script = """
import {machineLookup} from __LOOKUP__;
import {serializedRegister} from __DELIVERY__;
import {refreshRegistrationMetadata, processIdentity} from __METADATA__;
const responses = __RESPONSES__;
const state = {sessionId: "reporter", registered: false, meta: {
  machine: "old-name", cwd: "/fixture", worktree_id: "reporter-worktree", repo: "example",
}};
const lookup = machineLookup(async (method, path) => {
  if (method !== "GET" || path !== "/api/v1/execution-context?hostname=observed-host&environment=windows") {
    throw new Error("unexpected reporter request");
  }
  const response = responses.shift();
  return {status: response.status, ok: response.status === 200, json: async () => response.body};
}, {observe: async () => ({hostname: "observed-host", environment: "windows"})});
const packets = [];
const register = serializedRegister(state, async (id, metadata) => {
  packets.push({session_id: id, ...processIdentity(), ...metadata});
  return true;
}, () => {}, {prepare: () => refreshRegistrationMetadata(state, lookup)});
await register();
await register();
await register.close();
if (responses.length) throw new Error("reporter did not refresh naming");
console.log(JSON.stringify(packets));
""".replace("__LOOKUP__", json.dumps((modules / "machine-context.mjs").as_uri())).replace(
        "__DELIVERY__", json.dumps((modules / "delivery.mjs").as_uri()),
    ).replace("__METADATA__", json.dumps((modules / "metadata.mjs").as_uri())).replace(
        "__RESPONSES__", json.dumps(responses),
    )
    result = run_caller_owned(
        [node, "--input-type=module", "--eval", script],
        timeout=60, max_stdout_bytes=64 * 1024, max_stderr_bytes=64 * 1024,
    )
    assert result.returncode == 0, result.stderr
    failed, restored = json.loads(result.stdout)
    assert failed["machine"] is None and failed["clear_targeting_metadata"] is True
    assert restored["machine"] == "native"
    assert restored["worktree_id"] == "reporter-worktree"
    assert client.post("/api/v1/live-sessions", json=failed).status_code == 200
    query = {"worktree_id": "reporter-worktree"}
    assert client.get("/api/v1/live-sessions", params=query).json()["live_sessions"] == []
    assert client.post("/api/v1/live-sessions", json=restored).status_code == 200
    listed = client.get("/api/v1/live-sessions", params=query)
    assert listed.status_code == 200
    (row,) = listed.json()["live_sessions"]
    assert (row["session_id"], row["machine"], row["repo"]) == ("reporter", "native", "example")


@pytest.mark.parametrize("field,value", [
    ("hostname", "other-host"),
    ("physical_host", "other-family"),
    ("execution_platform", "linux"),
])
def test_conflicting_reporter_names_across_profiles_remain_unavailable(
    tmp_path: Path, field: str, value: str,
) -> None:
    paths = [tmp_path / "first.yaml", tmp_path / "second.yaml"]
    first = (
        "machines:\n  native:\n    hostname: observed-host\n"
        "    physical_host: host\n    execution_platform: windows\n"
    )
    paths[0].write_text(first, encoding="utf-8")
    original = {"hostname": "observed-host", "physical_host": "host", "execution_platform": "windows"}
    paths[1].write_text(first.replace(f"{field}: {original[field]}", f"{field}: {value}"), encoding="utf-8")
    client = client_for(ServiceConfig(topologies={
        str(index): TopologyProfile(machines_yaml=str(path)) for index, path in enumerate(paths)
    }))
    response = client.get(
        "/api/v1/execution-context", params={"hostname": "observed-host", "environment": "windows"},
    )
    assert response.status_code == 503


@pytest.mark.parametrize("family_sibling", [False, True])
def test_explicit_hostname_conflict_is_not_resolved_by_the_machine_key(
    tmp_path: Path, family_sibling: bool,
) -> None:
    path = tmp_path / "machines.yaml"
    path.write_text(
        "machines:\n  victim:\n    hostname: real-host\n"
        "    physical_host: shared-root\n    execution_platform: linux\n"
        + ("  shared-root:\n    hostname: observed-host\n    physical_host: shared-root\n"
           "    execution_platform: windows\n" if family_sibling else ""),
        encoding="utf-8",
    )
    client = client_for(ServiceConfig(topologies={"example": TopologyProfile(machines_yaml=str(path))}))
    response = client.get(
        "/api/v1/execution-context",
        params={"hostname": "observed-host" if family_sibling else "victim", "environment": "linux"},
    )
    assert response.status_code == 503


@pytest.mark.parametrize("environment, expected", [("windows", "legacy"), ("wsl", "legacy-wsl")])
def test_legacy_profiles_without_ssh_aliases_keep_native_guest_naming(
    tmp_path: Path, environment: str, expected: str,
) -> None:
    path = tmp_path / "machines.yaml"
    path.write_text(
        "machines:\n  legacy:\n    hostname: observed-host\n"
        "    ssh:\n      environments:\n        - {name: windows}\n        - {name: wsl}\n",
        encoding="utf-8",
    )
    client = client_for(ServiceConfig(topologies={"example": TopologyProfile(machines_yaml=str(path))}))
    response = client.get(
        "/api/v1/execution-context", params={"hostname": "observed-host", "environment": environment},
    )
    assert response.status_code == 200
    assert response.json()["context"]["execution_machine"] == expected


def test_machine_rename_rollover_retains_alias_and_cli_claim(tmp_db: Database) -> None:
    from agent_procutil.owned_process import run_caller_owned

    node = shutil.which("node")
    assert node is not None, "execution-context rollover control requires Node"
    modules = (
        Path(__file__).resolve().parents[3]
        / "libs/copilot-driver-core/src/agent_remote_driver/bridge_extension"
    )
    script = """
import {serializedRegister, adoptSessionId} from __DELIVERY__;
import {refreshRegistrationMetadata, processIdentity} from __METADATA__;
let machine = "old-machine";
const state = {sessionId: "predecessor", registered: false, meta: {
  machine, cwd: "/fixture", worktree_id: "rollover-worktree", repo: "example",
  branch: null, role: null,
}};
const packets = [];
const register = serializedRegister(state, async (id, metadata) => {
  packets.push({session_id: id, ...processIdentity(), ...metadata});
  if (id === "predecessor" && machine === "renamed-machine") machine = "changed-again";
  return true;
}, () => {}, {prepare: () => refreshRegistrationMetadata(state, async () => machine)});
await register();
machine = "renamed-machine";
adoptSessionId(state, "successor");
await register();
await register.close();
console.log(JSON.stringify(packets));
""".replace("__DELIVERY__", json.dumps((modules / "delivery.mjs").as_uri())).replace(
        "__METADATA__", json.dumps((modules / "metadata.mjs").as_uri()),
    )
    result = run_caller_owned(
        [node, "--input-type=module", "--eval", script],
        timeout=60, max_stdout_bytes=64 * 1024, max_stderr_bytes=64 * 1024,
    )
    assert result.returncode == 0, result.stderr
    packets = json.loads(result.stdout)
    assert [packet["session_id"] for packet in packets] == ["predecessor", "predecessor", "successor"]
    assert [packet["machine"] for packet in packets] == ["old-machine", "renamed-machine", "renamed-machine"]
    now = time.time()
    tmp_db.create_cli_mode_reservation("rollover-worktree", now=now)
    for offset, packet in enumerate(packets, 1):
        assert tmp_db.register_live_session(**packet, now=now + offset) == "live"
    successor = tmp_db.get_live_session("predecessor")
    assert successor is not None and successor["session_id"] == "successor"
    reservation = tmp_db.get_cli_mode_reservation("rollover-worktree")
    assert reservation is not None and reservation["claimed_by_session_id"] == "successor"
