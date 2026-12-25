"""Clean-room tests for declarative Gateway SSH role setup (#15513)."""

from __future__ import annotations

import base64
import json
import struct
from pathlib import Path
from typing import Any

import pytest
from fleet_manager.gateway_ssh import (
    Enrollment,
    MemoryState,
    Principal,
    Refused,
    apply_gateway_role,
    key_fingerprint,
    load_registry,
    parse_gateway_declaration,
    plan_gateway_role,
    role_cli,
)


def _ed25519(seed_byte: int) -> str:
    body = struct.pack(">I", 11) + b"ssh-ed25519" + struct.pack(">I", 32) + bytes([seed_byte]) * 32
    return "ssh-ed25519 " + base64.b64encode(body).decode("ascii")


class _FakeProviderAdapter:
    def machine_identity(self) -> dict[str, Any]:
        return {"provider": "example-cde", "machine": "gw-host", "reachable": True}

    def tunnel_status(self) -> dict[str, Any]:
        return {"connected": True, "transport": "example-tunnel"}

    def ensure_session(self) -> dict[str, Any]:
        return {"authenticated": True}


def _sample_registry(extra_member: bool = False, runtime: str = "podman") -> dict[str, Any]:
    machines: dict[str, Any] = {
        "gw-host": {"hostname": "gw-host", "environment": "linux"},
        "node-a": {
            "hostname": "node-a",
            "environment": "windows",
            "ssh": {
                "gateway": {
                    "user": "alice",
                    "reverse_port": 24101,
                    "inbound": True,
                    "outbound": True,
                    "public_key": _ed25519(11),
                    "host_key": _ed25519(21),
                }
            },
        },
        "node-b": {
            "hostname": "node-b",
            "environment": "linux",
            "ssh": {
                "gateway": {
                    "user": "bob",
                    "reverse_port": 24102,
                    "inbound": True,
                    "outbound": True,
                    "public_key": _ed25519(12),
                    "host_key": _ed25519(22),
                }
            },
        },
    }
    members = ["node-a", "node-b"]
    if extra_member:
        machines["node-c"] = {
            "hostname": "node-c",
            "environment": "windows",
            "ssh": {
                "gateway": {
                    "user": "carol",
                    "reverse_port": 24103,
                    "inbound": True,
                    "outbound": True,
                    "public_key": _ed25519(13),
                    "host_key": _ed25519(23),
                }
            },
        }
        members.append("node-c")
    return {
        "machines": machines,
        "ssh_domains": {
            "fleet-mesh": {
                "controller": "gw-host",
                "members": members,
                "gateway": {
                    "forwarding_user": "mesh-fwd",
                    "runtime": runtime,
                    "release": "ghcr.io/example/fleet-gateway:1.0.0",
                },
            }
        },
    }


def test_clean_room_gateway_role_setup_uses_podman_and_holds_sshd_until_approved(
    tmp_path: Path,
) -> None:
    host_pub = tmp_path / "ssh_host_ed25519_key.pub"
    host_pub.write_text(_ed25519(99) + " gw-host\n", encoding="utf-8")
    state_dir = tmp_path / "gateway-state"
    sshd_dropin = tmp_path / "sshd_config.d" / "90-fleet-gateway-ssh.conf"
    quadlet_dir = tmp_path / "quadlet"

    decl = parse_gateway_declaration(_sample_registry(), "fleet-mesh")
    plan = plan_gateway_role(
        decl,
        state_dir=state_dir,
        host_key_file=host_pub,
        sshd_dropin=sshd_dropin,
        provider=_FakeProviderAdapter(),
    )
    assert plan["installation_mode"] == "released-artifact"
    assert plan["runtime"] == "podman"
    assert plan["provider"]["identity"]["provider"] == "example-cde"
    assert plan["sshd_change_needed"] is True
    assert "ClientAliveInterval 30" in plan["sshd_dropin_content"]
    assert "PermitOpen 127.0.0.1:24101 127.0.0.1:24102" in plan["sshd_dropin_content"]
    assert "docker" not in (plan["podman_quadlet"] or "").casefold()

    # Apply without sshd approval writes directory, host-keys, authorized_keys, and Podman Quadlet
    # while leaving sshd_config.d untouched.
    unapproved = apply_gateway_role(
        decl,
        state_dir=state_dir,
        host_key_file=host_pub,
        sshd_dropin=sshd_dropin,
        quadlet_dir=quadlet_dir,
        provider=_FakeProviderAdapter(),
    )
    assert unapproved["ok"] is True
    assert unapproved["sshd_applied"] is False
    assert unapproved["sshd_change_pending"] is True
    assert not sshd_dropin.exists()

    directory_doc = json.loads((state_dir / "directory.json").read_text(encoding="utf-8"))
    assert [m["machine"] for m in directory_doc["members"]] == ["node-a", "node-b"]
    host_keys_doc = json.loads((state_dir / "host-keys.json").read_text(encoding="utf-8"))
    assert host_keys_doc["host_key"] == _ed25519(99)
    assert (quadlet_dir / "fleet-gateway-fleet-mesh.container").is_file()
    auth_keys = (state_dir / "authorized_keys.forwarding").read_text(encoding="utf-8")
    assert 'permitlisten="127.0.0.1:24101"' in auth_keys

    # Apply WITH matching sshd approval digest validates and installs the drop-in.
    reloaded: list[bool] = []

    def _reload() -> tuple[bool, str]:
        reloaded.append(True)
        return True, "reloaded"

    approved = apply_gateway_role(
        decl,
        state_dir=state_dir,
        host_key_file=host_pub,
        sshd_dropin=sshd_dropin,
        quadlet_dir=quadlet_dir,
        approve_sshd_digest=plan["sshd_plan_digest"],
        sshd_validator=lambda _p: (True, "ok"),
        sshd_reloader=_reload,
    )
    assert approved["sshd_applied"] is True
    assert approved["sshd_change_pending"] is False
    assert sshd_dropin.is_file()
    assert reloaded == [True]


def test_gateway_role_refuses_docker_runtime() -> None:
    with pytest.raises(Refused, match="docker-runtime-not-supported"):
        parse_gateway_declaration(_sample_registry(runtime="docker"), "fleet-mesh")


def test_gateway_role_rolls_back_sshd_dropin_on_validation_failure(tmp_path: Path) -> None:
    host_pub = tmp_path / "ssh_host_ed25519_key.pub"
    host_pub.write_text(_ed25519(99) + "\n", encoding="utf-8")
    sshd_dropin = tmp_path / "sshd_config.d" / "90-fleet-gateway-ssh.conf"
    sshd_dropin.parent.mkdir(parents=True)
    sshd_dropin.write_text("# previous valid config\n", encoding="utf-8")

    decl = parse_gateway_declaration(_sample_registry(), "fleet-mesh")
    plan = plan_gateway_role(
        decl, state_dir=tmp_path / "state", host_key_file=host_pub, sshd_dropin=sshd_dropin,
    )
    with pytest.raises(Refused, match="sshd-validation-failed"):
        apply_gateway_role(
            decl,
            state_dir=tmp_path / "state",
            host_key_file=host_pub,
            sshd_dropin=sshd_dropin,
            approve_sshd_digest=plan["sshd_plan_digest"],
            sshd_validator=lambda _p: (False, "syntax error"),
        )
    assert sshd_dropin.read_text(encoding="utf-8") == "# previous valid config\n"


def test_gateway_role_dynamically_converges_late_added_member_via_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    host_pub = tmp_path / "ssh_host_ed25519_key.pub"
    host_pub.write_text(_ed25519(99) + "\n", encoding="utf-8")
    reg_file = tmp_path / "machines.json"
    reg_file.write_text(json.dumps(_sample_registry(extra_member=True)), encoding="utf-8")
    state_dir = tmp_path / "state"

    loaded = load_registry(reg_file)
    assert len(loaded["machines"]) == 4

    rc = role_cli.main(
        [
            "gateway-ssh-role",
            "apply",
            "--machines",
            str(reg_file),
            "--domain",
            "fleet-mesh",
            "--state-dir",
            str(state_dir),
            "--host-key-file",
            str(host_pub),
            "--sshd-dropin",
            str(tmp_path / "90-gw.conf"),
            "--json",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["member_count"] == 3
    directory_doc = json.loads((state_dir / "directory.json").read_text(encoding="utf-8"))
    assert [m["machine"] for m in directory_doc["members"]] == ["node-a", "node-b", "node-c"]


def test_enrollment_auto_admits_declared_members_and_refuses_undeclared() -> None:
    req_key = _ed25519(1)
    rec_key = _ed25519(2)
    owner = MemoryState()
    enrollment = Enrollment(
        owner,
        request_public_key=req_key,
        recovery_public_key=rec_key,
        declared_members=frozenset({"node-a", "node-b"}),
    )
    caller = Principal(role="request", fingerprint=key_fingerprint(req_key))

    admitted = enrollment.call(
        "gateway-request",
        {
            "peer": {
                "machine": "node-a",
                "relay_port": 24101,
                "public_key": _ed25519(11),
                "host_key": _ed25519(21),
            }
        },
        caller,
    )
    assert admitted["status"] == "active"
    snap = owner.snapshot()
    assert [p["machine"] for p in snap["peers"]] == ["node-a"]
    assert snap["pending"] == []
    assert snap["audit"][-1]["operation"] == "auto-admit"

    with pytest.raises(Refused, match="machine-not-declared-in-registry"):
        enrollment.call(
            "gateway-request",
            {
                "peer": {
                    "machine": "rogue-node",
                    "relay_port": 24199,
                    "public_key": _ed25519(19),
                    "host_key": _ed25519(29),
                }
            },
            caller,
        )


def test_apply_dry_run_makes_no_filesystem_changes_and_topology_accepts_gateway_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from fleet_manager.gateway_ssh import topology as topo

    reg = _sample_registry()
    reg["machines"]["node-a"]["ssh"]["driver"] = {"plugin": "fleet-manager", "module": "gateway-ssh"}
    parsed = topo.build_plan(reg, "node-a")
    assert parsed.domains[0].name == "fleet-mesh"

    host_pub = tmp_path / "host.pub"
    host_pub.write_text(_ed25519(99) + "\n", encoding="utf-8")
    reg_file = tmp_path / "machines.json"
    reg_file.write_text(json.dumps(reg), encoding="utf-8")
    state_dir = tmp_path / "dry-state"

    rc = role_cli.main(
        [
            "gateway-ssh-role",
            "apply",
            "--dry-run",
            "--machines",
            str(reg_file),
            "--domain",
            "fleet-mesh",
            "--state-dir",
            str(state_dir),
            "--host-key-file",
            str(host_pub),
            "--json",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True
    assert not state_dir.exists()


def test_client_only_domain_renders_permitopen_none_and_restricts_keys(tmp_path: Path) -> None:
    doc = {
        "machines": {
            "gw-host": {"hostname": "gw-host", "environment": "linux"},
            "client-1": {
                "hostname": "client-1",
                "environment": "windows",
                "ssh": {
                    "gateway": {
                        "user": "alice",
                        "inbound": False,
                        "outbound": True,
                        "public_key": _ed25519(41),
                    }
                },
            },
        },
        "ssh_domains": {
            "client-mesh": {
                "controller": "gw-host",
                "members": ["client-1"],
                "gateway": {"forwarding_user": "mesh-fwd", "runtime": "podman"},
            }
        },
    }
    decl = parse_gateway_declaration(doc, "client-mesh")
    host_pub = tmp_path / "host.pub"
    host_pub.write_text(_ed25519(99) + "\n", encoding="utf-8")
    plan = plan_gateway_role(decl, state_dir=tmp_path / "state", host_key_file=host_pub)
    assert "PermitOpen none" in plan["sshd_dropin_content"]
    from fleet_manager.gateway_ssh import render_forwarding_authorized_keys

    ak = render_forwarding_authorized_keys(decl)
    assert ak.startswith("restrict ")
    assert "permitlisten=" not in ak
