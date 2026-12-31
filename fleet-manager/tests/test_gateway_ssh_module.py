"""Unit tests for the graduated ``fleet_manager.gateway_ssh`` sub-module."""

from __future__ import annotations

import base64
import json
import runpy
import struct
import sys
from pathlib import Path
from typing import Any

import pytest

from fleet_manager.gateway_ssh import (
    Credential,
    Enrollment,
    FileEffects,
    FileState,
    FleetDriver,
    MemoryEffects,
    MemoryState,
    Principal,
    PrototypeWire,
    Refused,
    RegisteredTransport,
    UnknownEffect,
    cli,
    driver_module_path,
    initial_state,
    key_fingerprint,
    peer,
    public_key,
    topology,
)
from fleet_manager.gateway_ssh.member_driver import MemberProfilePublication
from fleet_manager.gateway_ssh.member_entrypoint import MemberOwner
from fleet_manager.planning import canonical, digest
from fleet_manager.ssh_directory import DirectoryUpdate


def _ed25519(seed_byte: int) -> str:
    raw = struct.pack(">I", 11) + b"ssh-ed25519" + struct.pack(">I", 32) + bytes([seed_byte]) * 32
    return "ssh-ed25519 " + base64.b64encode(raw).decode("ascii")


def test_packaged_member_entrypoints_observe_and_converge_only_through_the_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    names = [f"node-{index}" for index in range(9)]
    machines: dict[str, Any] = {"controller": {"environment": "linux"}}
    for name in names:
        machines[name] = {"environment": "linux", "ssh": {
            "driver": {"plugin": "fleet-manager", "module": "gateway-ssh"},
            "gateway": {"inbound": True},
        }}
    machines["node-2"]["ssh"]["gateway"]["user"] = "explicit-user"
    machines["node-7"]["ssh"]["gateway"]["via"] = "node-1"
    members = names[:8]
    registry = {"machines": machines, "ssh_domains": {"mesh": {
        "controller": "controller", "members": members, "gateway": {},
    }}}
    path = tmp_path / "machines.json"
    path.write_text(json.dumps(registry), encoding="utf-8")
    policy_rows: list[dict[str, Any]] = [{
        "machine": name, "environment": "linux", "driver": "gateway", "role": "interactive",
        "inbound": True, "outbound": name != "node-7",
        "controller": "controller", "gateway_egress": name != "node-7",
    } for name in names]
    policy_rows[7]["host_hop"] = {"machine": "node-1", "environment": "linux"}
    policy = {
        "schema": "fleet-manager.gateway-ssh-policy", "version": 1, "revision": "fixture",
        "controllers": ["controller"], "machines": policy_rows,
    }
    policy_digest = digest(policy)

    def update(revision: int, count: int, *, peer_login: str = "example") -> DirectoryUpdate:
        return DirectoryUpdate.parse(canonical({
            "schema": "agent-ssh.service-directory", "version": 1, "policy": policy,
            "directory": {
                "schema": "fleet-manager.gateway-ssh-directory", "version": 1,
                "controller": "controller", "revision": revision, "policy_digest": policy_digest,
                "machines": [{
                    "machine": name, "environment": "linux", "alias": name,
                    "user": peer_login if name == "node-1" else "example",
                    "public_key": _ed25519(index + 1), "host_key": _ed25519(index + 21),
                    "reverse_port": 24100 + index,
                } for index, name in enumerate(names[:count])],
            },
        }))

    class FixtureBackend:
        def load(self, selected: Path) -> object:
            return json.loads(selected.read_text(encoding="utf-8"))

    class FixtureDirectory:
        current: DirectoryUpdate | None = None

        async def wait(self, after: int, *, seconds: int) -> DirectoryUpdate | None:
            assert (after, seconds) == (0, 0)
            return self.current

    reader = FixtureDirectory()
    revisions: list[int] = []
    config_d = tmp_path / "ssh" / "config.d"
    config_d.mkdir(parents=True)
    ssh_config = config_d.parent / "config"
    unrelated = config_d / "20-unrelated.conf"
    unrelated.write_text("Host unrelated\n", encoding="utf-8")

    def validate_directory(selected: DirectoryUpdate) -> None:
        if revisions and selected.revision < revisions[-1]:
            raise ValueError("fixture refused an older revision")

    def publish(selected: DirectoryUpdate, profile: MemberProfilePublication) -> None:
        assert profile.fragment.parent == config_d and profile.known_hosts.parent == config_d.parent
        if not revisions:
            assert not profile.fragment.exists() and not profile.known_hosts.exists()
        profile.fragment.write_text(profile.fragment_text, encoding="utf-8")
        profile.known_hosts.write_text(profile.known_hosts_text, encoding="utf-8")
        ssh_config.write_text("Include config.d/*\n", encoding="utf-8")
        revisions.append(selected.revision)

    owner = MemberOwner(
        directory=reader, policy_digest=policy_digest, environment="linux",
        public_key=_ed25519(1), config_d=config_d, gateway_alias="gateway",
        identity_file=tmp_path / "identity", validate_directory=validate_directory,
        profiles_active=lambda: ssh_config.read_text(encoding="utf-8") == "Include config.d/*\n",
        supervisor_healthy=lambda: True, publish=publish,
    )
    saved_main = topology.main
    owners: dict[str, MemberOwner] = {}
    monkeypatch.setattr(topology, "AgentSshBackend", lambda _module: FixtureBackend())
    monkeypatch.setattr(
        topology, "main", lambda *args, **kwargs: saved_main(*args, **kwargs, member_owners=owners),
    )
    module = driver_module_path("gateway-ssh")
    assert module is not None

    def entrypoint(verb: str, *options: str) -> dict[str, Any]:
        script = module.parent / f"{verb}.py"
        monkeypatch.setattr(sys, "argv", [str(script), "--machine", "node-0", "--machines", str(path), *options])
        with pytest.raises(SystemExit) as exited:
            runpy.run_path(str(script), run_name="__main__")
        result: dict[str, Any] = json.loads(capsys.readouterr().out)
        assert exited.value.code == topology.STATE_EXIT[result["state"]]
        return result

    assert "directory unavailable" in entrypoint("status")["detail"]
    owners["mesh"] = owner
    assert "directory unavailable" in entrypoint("setup", "--apply")["detail"]
    reader.current = update(1, 8)
    assert "missing peer profiles" in entrypoint("status")["detail"]
    assert entrypoint("setup")["state"] == "planned" and revisions == []
    assert entrypoint("setup", "--apply")["state"] == "applied"
    assert revisions == [1] and entrypoint("status")["state"] == "ready"
    ssh_config.write_text("# Fixture Include removed\n", encoding="utf-8")
    assert "profiles are not active" in entrypoint("status")["detail"]
    ssh_config.write_text("Include config.d/*\n", encoding="utf-8")
    fragment = config_d / "50-fleet-gateway-mesh.conf"
    def login_line(contents: str, host: str, user: str) -> bool:
        block = contents.split(f"Host {host}\n", 1)[1].split("\nHost ", 1)[0]
        return f"    User {user}" in block.splitlines()

    original = fragment.read_text(encoding="utf-8")
    assert "Host node-7\n" in original and "ProxyJump node-1\n" in original
    assert login_line(original, "node-1", "example")
    assert login_line(original, "node-2", "explicit-user")
    modified = original + "# fixture drift\n"
    fragment.write_text(modified, encoding="utf-8")
    assert "fragment is stale" in entrypoint("status")["detail"]
    assert fragment.read_text(encoding="utf-8") == modified
    fragment.write_text(original, encoding="utf-8")
    pins = (config_d.parent / "known_hosts.fleet-gateway-mesh").read_text(encoding="utf-8")

    members.append("node-8")
    path.write_text(json.dumps(registry), encoding="utf-8")
    assert "unenrolled peers: node-8" in entrypoint("status")["detail"]
    reader.current = update(2, 9)
    assert "missing peer profiles: node-8" in entrypoint("status")["detail"]
    assert entrypoint("setup", "--apply")["state"] == "applied"
    assert entrypoint("status")["state"] == "ready"
    assert all(line in (config_d.parent / "known_hosts.fleet-gateway-mesh").read_text(
        encoding="utf-8",
    ) for line in pins.splitlines())
    assert "Host node-8\n" in fragment.read_text(encoding="utf-8")
    assert unrelated.read_text(encoding="utf-8") == "Host unrelated\n"

    latest = fragment.read_bytes()
    members.remove("node-1")
    path.write_text(json.dumps(registry), encoding="utf-8")
    assert "mediation hop has no managed inbound profile" in entrypoint("status")["detail"]
    assert entrypoint("setup", "--apply")["state"] == "planned"
    assert fragment.read_bytes() == latest and revisions == [1, 2]
    members.insert(1, "node-1")
    machines["node-1"]["ssh"]["gateway"]["inbound"] = False
    path.write_text(json.dumps(registry), encoding="utf-8")
    assert "mediation hop has no managed inbound profile" in entrypoint("status")["detail"]
    assert entrypoint("setup", "--apply")["state"] == "planned"
    assert fragment.read_bytes() == latest and revisions == [1, 2]
    machines["node-1"]["ssh"]["gateway"]["inbound"] = True
    path.write_text(json.dumps(registry), encoding="utf-8")
    reader.current = update(1, 8)
    assert "directory unavailable" in entrypoint("setup", "--apply")["detail"]
    assert revisions == [1, 2]

    reader.current = update(3, 9, peer_login="changed-user")
    assert "fragment is stale" in entrypoint("status")["detail"]
    assert fragment.read_bytes() == latest and revisions == [1, 2]
    assert entrypoint("setup", "--apply")["state"] == "applied"
    refreshed = fragment.read_text(encoding="utf-8")
    assert login_line(refreshed, "node-1", "changed-user")
    assert login_line(refreshed, "node-2", "explicit-user")
    assert entrypoint("status")["state"] == "ready" and revisions == [1, 2, 3]


def _peer(name: str, port: int, seed_base: int) -> dict[str, Any]:
    return {
        "machine": name,
        "public_key": _ed25519(seed_base),
        "host_key": _ed25519(seed_base + 1),
        "relay_port": port,
    }


def test_protocol_reuses_provider_key_validation_and_rejects_conflicts() -> None:
    valid = _ed25519(1)
    assert public_key(valid) == valid
    assert key_fingerprint(valid).startswith("SHA256:")

    with pytest.raises(Refused, match="invalid-public-key"):
        public_key("ssh-rsa AAAA")

    with pytest.raises(Refused, match="authentication-host-key-conflict"):
        peer({
            "machine": "node-a",
            "public_key": valid,
            "host_key": valid,
            "relay_port": 23001,
        })


def test_enrollment_and_durable_file_state_lifecycle(tmp_path: Path) -> None:
    req_key = _ed25519(10)
    rec_key = _ed25519(11)
    node_a = _peer("node-a", 23001, 20)
    node_b = _peer("node-b", 23002, 30)

    state = FileState.initialize(
        tmp_path / "domain",
        request_public_key=req_key,
        recovery_public_key=rec_key,
        state=initial_state([node_a]),
    )
    api = Enrollment(state, request_public_key=req_key, recovery_public_key=rec_key)

    pending = api.call(
        "gateway-request",
        {"peer": node_b},
        Principal(role="request", fingerprint=key_fingerprint(req_key)),
    )
    assert pending["status"] == "pending"

    approved = api.call(
        "gateway-peer",
        {
            "operation": "approve",
            "request_id": pending["request_id"],
            "fingerprint": pending["fingerprint"],
        },
        Principal(
            role="peer",
            fingerprint=key_fingerprint(node_a["public_key"]),
            machine="node-a",
        ),
    )
    assert approved["status"] == "active"
    assert [p["machine"] for p in state.snapshot()["peers"]] == ["node-a", "node-b"]

    # Re-open from SQLite to confirm durability.
    reopened = FileState(
        tmp_path / "domain",
        request_public_key=req_key,
        recovery_public_key=rec_key,
    )
    assert [p["machine"] for p in reopened.snapshot()["peers"]] == ["node-a", "node-b"]


def test_file_effects_fences_unknown_outcome_until_reconciled(tmp_path: Path) -> None:
    effects = FileEffects(tmp_path / "effects", "binding-v1")
    assert effects.blocked is False

    def _boom() -> bool:
        raise RuntimeError("transport dropped")

    with pytest.raises(UnknownEffect):
        effects.execute("profiles-apply", _boom)

    assert effects.blocked is True
    pending = effects.pending()
    assert pending is not None
    assert pending["status"] == "unknown"

    with pytest.raises(UnknownEffect):
        effects.execute("profiles-apply", lambda: True)

    effects.reconcile(pending, lambda: True)
    assert effects.blocked is False


def test_fleet_driver_restore_and_prototype_wire() -> None:
    req_key = _ed25519(40)
    rec_key = _ed25519(41)
    node_a = _peer("node-a", 23001, 50)
    node_b = _peer("node-b", 23002, 60)

    mem_state = MemoryState(initial_state([node_a, node_b]))
    enrollment = Enrollment(mem_state, req_key, rec_key)

    def _call(cap: str, payload: dict[str, Any], cred: Credential) -> dict[str, Any]:
        return enrollment.call(
            cap,
            payload,
            Principal(role="peer", fingerprint=key_fingerprint(cred.public_key), machine="node-a"),
        )

    class _Profiles:
        def __init__(self) -> None:
            self.applied: list[dict[str, Any]] = []

        def apply(self, directory: dict[str, Any]) -> bool:
            self.applied.append(directory)
            return True

    class _Lifecycle:
        def ready(self) -> bool:
            return True

        def prove(self, own: dict[str, Any], _cred: Credential) -> dict[str, Any]:
            return {k: own[k] for k in ("machine", "public_key", "host_key")}

        def finalize(self, _directory: dict[str, Any]) -> bool:
            return True

    profiles = _Profiles()
    driver = FleetDriver(
        RegisteredTransport("example", "route-1", lambda: True, _call),
        lambda _role: Credential(node_a["public_key"], object()),
        profiles,
        _Lifecycle(),
        MemoryEffects(),
    )
    out = driver.restore(node_a, [node_a, node_b])
    assert out["status"] == "ready"
    assert out["ready"] is True
    assert len(profiles.applied) == 1

    wire = PrototypeWire({"node-a": {"user": "dev", "relay_port": 23001}})
    wire_peer = wire.to_wire(node_a)
    assert wire_peer["user"] == "dev"
    assert wire.from_wire(wire_peer) == node_a


def test_offline_cli_evaluate_and_packaged_driver_modules() -> None:
    req_key = _ed25519(70)
    rec_key = _ed25519(71)
    node_a = _peer("node-a", 23001, 80)

    out = cli.evaluate({
        "mode": "offline-transition",
        "state": initial_state(),
        "authorities": {"request_public_key": req_key, "recovery_public_key": rec_key},
        "principal": {"role": "request", "fingerprint": key_fingerprint(req_key), "machine": ""},
        "capability": "gateway-request",
        "payload": {"peer": node_a},
    })
    assert out["result"]["status"] == "pending"
    assert out["ready"] is False
    assert out["effects"] == "none"

    canonical = driver_module_path("gateway-ssh")
    compat = driver_module_path("topology")
    assert canonical is not None and canonical.is_file()
    assert compat is not None and compat.is_file()
    assert driver_module_path("unknown") is None


def test_topology_build_plan_and_execute_accepts_canonical_and_compat_labels(
    tmp_path: Path,
) -> None:
    script = tmp_path / "scripts" / "domain.py"
    script.parent.mkdir()
    script.write_text("raise SystemExit(0)\n", encoding="utf-8")
    machines_path = tmp_path / "machines.yaml"

    class _FakeBackend:
        def __init__(self, doc: dict[str, Any]) -> None:
            self.doc = doc
            self.ran_drivers: list[str] = []
            self.ran_commands: list[list[str]] = []

        def load(self, _path: Path) -> Any:
            return self.doc

        def run_driver(
            self,
            ref: topology.DriverRef,
            *,
            verb: str,
            machine: str,
            machines: Path,
            apply: bool,
            timeout: float,
        ) -> tuple[dict[str, Any], Path]:
            self.ran_drivers.append(f"{ref.label}:{verb}:{apply}")
            return topology.make_result("planned", "would converge"), tmp_path

        def run_command(self, argv: list[str], *, cwd: Path, timeout: float) -> topology.Completed:
            self.ran_commands.append(argv)
            return topology.Completed(0, b"", b"")

        def agent_ssh_argv(self) -> list[str]:
            return ["agent-ssh"]

    for plugin, module in (("fleet-manager", "gateway-ssh"), ("gateway-ssh", "topology")):
        doc: dict[str, Any] = {
            "machines": {
                "box-a": {
                    "ssh": {
                        "driver": {"plugin": plugin, "module": module},
                        "outbound": [{"plugin": "example-provider", "module": "direct"}],
                        "inbound": {"domain": "gateway"},
                    }
                }
            },
            "ssh_domains": {
                "gateway": {
                    "members": ["box-a"],
                    "setup": {"apply": ["{python}", "scripts/domain.py"]},
                }
            },
        }
        backend = _FakeBackend(doc)
        plan = topology.build_plan(doc, "box-a")
        assert plan.driver_label == f"{plugin}:{module}"
        res = topology.execute(
            plan,
            verb="setup",
            apply=False,
            machines=machines_path,
            backend=backend,
        )
        assert res["state"] == "planned"
        assert backend.ran_drivers == ["example-provider:direct:setup:False"]
        assert "would run scripts/domain.py" in res["detail"]
