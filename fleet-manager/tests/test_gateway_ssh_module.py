"""Unit tests for the graduated ``fleet_manager.gateway_ssh`` sub-module."""

from __future__ import annotations

import base64
import struct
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


def _ed25519(seed_byte: int) -> str:
    raw = struct.pack(">I", 11) + b"ssh-ed25519" + struct.pack(">I", 32) + bytes([seed_byte]) * 32
    return "ssh-ed25519 " + base64.b64encode(raw).decode("ascii")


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
