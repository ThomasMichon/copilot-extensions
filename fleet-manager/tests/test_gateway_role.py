"""Clean-room tests for declarative Gateway SSH role setup (#15513)."""

from __future__ import annotations

import base64
import json
import shutil
import struct
import sys
from pathlib import Path
from typing import Any

import pytest
from fleet_manager.__main__ import main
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
from fleet_manager.role_bindings import ProviderInstance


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


@pytest.fixture
def selected_gateway(tmp_path: Path) -> tuple[list[str], Path]:
    registry = tmp_path / "machines.json"
    registry.write_text(json.dumps(_sample_registry()), encoding="utf-8")
    host_key = tmp_path / "host.pub"
    host_key.write_text(_ed25519(99) + "\n", encoding="utf-8")
    config = tmp_path / "fleet.json"
    configured = {
        "implementation": "example-cde", "instance_ref": "manager-a", "target": "manager-host",
        "configuration_ref": "provider-config", "bootstrap_ref": "provider-bootstrap",
    }
    config.write_text(json.dumps({
        "schema": "fleet-manager.config", "version": 1, "fleet_id": "example", "revision": "test",
        "roles": {}, "capacity": {"machine_limit": 4, "execution_hosts": 1},
        "extensions": {"role_bindings": {
            "schema": "fleet-manager.role-bindings", "version": 1, "bindings": {},
            "providers": {"first": configured, "second": {**configured, "instance_ref": "manager-b"}},
        }},
    }), encoding="utf-8")
    state = tmp_path / "state"
    return [
        "--machines", str(registry), "--domain", "fleet-mesh", "--state-dir", str(state),
        "--host-key-file", str(host_key), "--sshd-dropin", str(tmp_path / "sshd.conf"),
        "--fleet-config", str(config), "--provider-implementation", "example-cde",
        "--provider-instance", "manager-b", "--json",
    ], state


@pytest.mark.parametrize(("verb", "options"), [
    ("plan", []),
    ("apply", ["--dry-run"]),
    ("apply", []),
    ("apply", ["--approve-sshd-digest", "not-current"]),
])
def test_gateway_cli_routes_configured_instance_to_the_right_provider_phase(
    selected_gateway: tuple[list[str], Path], capsys: pytest.CaptureFixture[str],
    verb: str, options: list[str],
) -> None:
    selection: list[tuple[str, str, str]] = []
    effects: list[str] = []

    class ObservedAdapter(_FakeProviderAdapter):
        def ensure_session(self) -> dict[str, Any]:
            effects.append("ensure")
            return super().ensure_session()

    def factory(instance: ProviderInstance, controller: str) -> ObservedAdapter:
        selection.append((instance.name, instance.instance_ref, controller))
        return ObservedAdapter()

    args, state = selected_gateway
    status = main(["gateway-ssh-role", verb, *args, *options],
                  gateway_provider_factories={"example-cde": factory})
    assert selection == [("second", "manager-b", "gw-host")]
    output = capsys.readouterr()
    if "--approve-sshd-digest" in options:
        assert status == 2 and "sshd-approval-digest-mismatch" in output.err
        assert effects == [] and not state.exists()
        return
    assert status == 0
    result = json.loads(output.out)
    if verb == "apply" and not options:
        assert effects == ["ensure"] and result["provider"]["session"] == {"authenticated": True}
        directory = json.loads((state / "directory.json").read_text(encoding="utf-8"))
        assert [row["machine"] for row in directory["members"]] == ["node-a", "node-b"]
        assert result["sshd_change_pending"] and not (state.parent / "sshd.conf").exists()
    else:
        assert effects == [] and not state.exists() and "session" not in result["provider"]
    assert result["provider"]["identity"]["machine"] == "gw-host"
    assert result["provider"]["tunnel"]["connected"] is True


@pytest.mark.parametrize(("flag", "replacement", "error"), [
    ("--provider-instance", None, "gateway-provider-selection-incomplete"),
    ("--provider-instance", "first", "gateway-provider-instance-not-configured"),
    ("--provider-implementation", "other", "gateway-provider-instance-not-configured"),
    ("--provider-implementation", "/path/to/script", "must be a bounded identifier"),
    (None, None, "gateway-provider-implementation-unavailable"),
])
def test_gateway_cli_refuses_unbound_instances_without_side_effects(
    selected_gateway: tuple[list[str], Path], capsys: pytest.CaptureFixture[str],
    flag: str | None, replacement: str | None, error: str,
) -> None:
    args, state = selected_gateway
    if flag is not None:
        index = args.index(flag)
        if replacement is None:
            del args[index:index + 2]
        else:
            args[index + 1] = replacement
    assert main(["gateway-ssh-role", "apply", *args]) == 2
    assert error in capsys.readouterr().err and not state.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="disposable Linux Gateway role qualification")
def test_installed_gateway_cli_applies_through_a_provider_owned_launcher(
    wheel: tuple[Path, Path], selected_gateway: tuple[list[str], Path], tmp_path: Path,
) -> None:
    from test_client_distribution import run

    uv = shutil.which("uv")
    assert uv, "installed Gateway proof requires the runner's uv"
    installed = tmp_path / "installed"
    install = run([
        uv, "pip", "install", "--python", sys.executable, "--target", str(installed),
        "--no-index", "--no-deps", "--link-mode", "copy", str(wheel[0]),
    ])
    assert install.returncode == 0, install.stderr
    fixture_launcher = """
from pathlib import Path
import sys
installed = Path(sys.argv.pop(1))
sys.path.insert(0, str(installed))
import fleet_manager
from fleet_manager.__main__ import main
assert Path(fleet_manager.__file__).is_relative_to(installed)

class Adapter:
    def machine_identity(self):
        return {"machine": "gw-host"}
    def tunnel_status(self):
        return {"connected": True}
    def ensure_session(self):
        return {"authenticated": True}

def factory(instance, controller):
    assert (instance.instance_ref, instance.configuration_ref, controller) == (
        "manager-b", "provider-config", "gw-host",
    )
    return Adapter()

raise SystemExit(main(sys.argv[1:], gateway_provider_factories={"example-cde": factory}))
"""
    args, state = selected_gateway
    result = run([
        sys.executable, "-I", "-B", "-c", fixture_launcher, str(installed),
        "gateway-ssh-role", "apply", *args,
    ], cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["provider"]["session"] == {"authenticated": True}
    directory = json.loads((state / "directory.json").read_text(encoding="utf-8"))
    assert directory["controller"] == "gw-host"
    assert not (tmp_path / "sshd.conf").exists()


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
