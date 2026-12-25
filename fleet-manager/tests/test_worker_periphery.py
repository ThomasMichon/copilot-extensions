"""Unit tests for worker Komodo Periphery renderer and Komodo Core server enrollment."""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fleet_manager.__main__ import main
from fleet_manager.planning import PlanError
from fleet_manager.worker_periphery import (
    WorkerPeripherySpec,
    enroll_komodo_server,
    normalize_periphery_public_key,
    render_authorized_keys_entry,
    render_worker_periphery_units,
    write_worker_periphery_units,
)

_IMAGE = "ghcr.io/moghtech/komodo-periphery@sha256:" + "a" * 64
_PUBKEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockWorkerKeyMaterialForUnitTests123456 worker@host"


def _spec(**overrides: Any) -> WorkerPeripherySpec:
    defaults: dict[str, Any] = {
        "server_name": "worker-cde-2",
        "controller_host": "10.201.33.121",
        "controller_ssh_user": "operator",
        "service_user": "operator",
        "service_uid": 1002,
        "service_gid": 1003,
        "linger_enabled": True,
        "state_root": "/home/operator/.local/share/fleet-bootstrap",
        "periphery_image": _IMAGE,
        "periphery_env_file": "/home/operator/.local/share/fleet-bootstrap/env/periphery.env",
        "ssh_identity_file": "/home/operator/.local/share/fleet-bootstrap/ssh/komodo_tunnel_ed25519",
        "ssh_known_hosts_file": "/home/operator/.local/share/fleet-bootstrap/ssh/known_hosts",
        "ssh_public_key": _PUBKEY,
        "local_core_port": 9121,
        "remote_core_port": 9121,
    }
    defaults.update(overrides)
    return WorkerPeripherySpec(**defaults)


def test_render_and_write_worker_periphery_units_and_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = _spec()
    units = render_worker_periphery_units(spec)
    assert set(units) == {
        "komodo-core-tunnel.service",
        "komodo-periphery.container",
        "controller-authorized-keys.line",
        "controller-sshd-local-forward.conf",
    }
    tunnel = units["komodo-core-tunnel.service"]
    assert "-L 127.0.0.1:9121:127.0.0.1:9121 operator@10.201.33.121" in tunnel
    assert "BatchMode=yes" in tunnel
    assert "ExitOnForwardFailure=yes" in tunnel

    quadlet = units["komodo-periphery.container"]
    assert "Requires=podman.socket komodo-core-tunnel.service" in quadlet
    assert "User=1002:1003" in quadlet
    assert "UserNS=keep-id:uid=1002,gid=1003" in quadlet
    assert "PERIPHERY_CONNECT_AS=worker-cde-2" in quadlet
    assert "PERIPHERY_CORE_ADDRESS=ws://127.0.0.1:9121" in quadlet
    assert "PERIPHERY_DISABLE_TERMINALS=true" in quadlet
    assert "Label=komodo.skip=true" in quadlet

    auth_line = units["controller-authorized-keys.line"]
    assert auth_line.startswith(
        'restrict,port-forwarding,permitopen="127.0.0.1:9121",command="/bin/false" ssh-ed25519 '
    )
    assert "permitlisten" not in auth_line
    assert "AllowTcpForwarding local" in units["controller-sshd-local-forward.conf"]

    written = write_worker_periphery_units(
        spec,
        systemd_user_dir=tmp_path / "systemd",
        quadlet_dir=tmp_path / "quadlets",
    )
    assert Path(written["files"]["tunnel_service"]).is_file()
    assert Path(written["files"]["periphery_quadlet"]).is_file()

    # CLI round-trip
    rc = main(
        [
            "render-worker-periphery",
            "--server-name",
            "worker-cde-2",
            "--controller-host",
            "10.201.33.121",
            "--controller-ssh-user",
            "operator",
            "--service-user",
            "operator",
            "--service-uid",
            "1002",
            "--service-gid",
            "1003",
            "--linger-enabled",
            "--state-root",
            "/home/operator/.local/share/fleet-bootstrap",
            "--periphery-image",
            _IMAGE,
            "--periphery-env-file",
            "/home/operator/.local/share/fleet-bootstrap/env/periphery.env",
            "--ssh-identity-file",
            "/home/operator/.local/share/fleet-bootstrap/ssh/id",
            "--ssh-known-hosts-file",
            "/home/operator/.local/share/fleet-bootstrap/ssh/known_hosts",
            "--ssh-public-key",
            _PUBKEY,
            "--local-core-port",
            "9121",
            "--remote-core-port",
            "9121",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["server_name"] == "worker-cde-2"
    assert "komodo-core-tunnel.service" in out["units"]


def test_worker_periphery_fail_closed_preconditions() -> None:
    with pytest.raises(PlanError, match="linger"):
        render_worker_periphery_units(_spec(linger_enabled=False))
    with pytest.raises(PlanError, match="non-root"):
        render_worker_periphery_units(_spec(service_user="root"))
    with pytest.raises(PlanError, match="immutable"):
        render_worker_periphery_units(_spec(periphery_image="ghcr.io/moghtech/komodo-periphery:latest"))
    with pytest.raises(PlanError, match="UID"):
        render_worker_periphery_units(_spec(podman_socket="/run/user/9999/podman/podman.sock"))
    with pytest.raises(PlanError, match="OpenSSH public key"):
        render_authorized_keys_entry("command=\"id\" " + _PUBKEY, remote_core_port=9121)
    with pytest.raises(PlanError, match="OpenSSH public key"):
        render_authorized_keys_entry(_PUBKEY + "\nssh-ed25519 injected", remote_core_port=9121)
    # Paths with whitespace or quotes unsafe for systemd/SSH are refused
    with pytest.raises(PlanError, match="unsafe for systemd/SSH"):
        render_worker_periphery_units(_spec(ssh_identity_file="/home/operator/Team Keys/id"))


def test_enroll_komodo_server_spki_pem_base64_dry_run_and_limit_zero() -> None:
    x25519_pub = X25519PrivateKey.generate().public_key()
    pem_pub = x25519_pub.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode("ascii")
    b64_pub = base64.b64encode(
        x25519_pub.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    ).decode("ascii")
    assert normalize_periphery_public_key(pem_pub) == b64_pub
    assert normalize_periphery_public_key(b64_pub) == b64_pub
    # Wrong algorithm (Ed25519 instead of Komodo 2.3.4 X25519) is rejected
    ed_pem = (
        Ed25519PrivateKey.generate()
        .public_key()
        .public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
        .decode("ascii")
    )
    with pytest.raises(PlanError, match="X25519"):
        normalize_periphery_public_key(ed_pem)
    with pytest.raises(PlanError, match="public identity"):
        normalize_periphery_public_key("not-a-valid-spki-key-at-all")

    # Non-positive max_polls rejected before any HTTP call
    with pytest.raises(PlanError, match="max_polls"):
        enroll_komodo_server(
            komodo_url="http://127.0.0.1:9121",
            server_name="worker-cde-2",
            periphery_public_key=pem_pub,
            admin_username="admin",
            admin_password="secret",
            max_polls=0,
            http_post=lambda _p, _b, _j: (_ for _ in ()).throw(AssertionError("should not call HTTP")),
        )

    calls: list[tuple[str, dict[str, Any]]] = []
    servers: dict[str, str] = {}
    state_seq = ["NotOk", "Ok"]

    def fake_post(path: str, body: Mapping[str, Any], jwt: str | None) -> Any:
        calls.append((path, dict(body)))
        if path == "/auth/login/LoginLocalUser":
            return {"data": {"jwt": "jwt-1"}}
        assert jwt == "jwt-1"
        if path == "/read/ListServers":
            assert body == {"limit": 0}
            return [{"name": name, "id": sid} for name, sid in servers.items()]
        if path == "/write/CreateServer":
            sid = f"srv-{body['name']}"
            servers[body["name"]] = sid
            return {"_id": {"$oid": sid}}
        if path == "/write/UpdateServerPublicKey":
            assert body["public_key"] == b64_pub
            return {"ok": True}
        if path == "/read/GetServerState":
            return {"status": state_seq.pop(0) if state_seq else "Ok"}
        raise AssertionError(path)

    # --dry-run performs no writes
    dry = enroll_komodo_server(
        komodo_url="http://127.0.0.1:9121",
        server_name="worker-cde-2",
        periphery_public_key=pem_pub,
        admin_username="admin",
        admin_password="secret",
        dry_run=True,
        http_post=fake_post,
    )
    assert dry["dry_run"] is True and dry["would_create"] is True
    assert not any(p.startswith("/write/") for p, _ in calls)

    calls.clear()
    first = enroll_komodo_server(
        komodo_url="http://127.0.0.1:9121",
        server_name="worker-cde-2",
        periphery_public_key=pem_pub,
        region="westus2",
        admin_username="admin",
        admin_password="secret",
        http_post=fake_post,
        sleep=lambda _: None,
    )
    assert first["created"] is True
    assert first["server_id"] == "srv-worker-cde-2"
    assert first["state"] == "Ok"

    # Second call is idempotent (does not call CreateServer again)
    calls.clear()
    second = enroll_komodo_server(
        komodo_url="http://127.0.0.1:9121",
        server_name="worker-cde-2",
        periphery_public_key=b64_pub,
        admin_username="admin",
        admin_password="secret",
        http_post=fake_post,
        sleep=lambda _: None,
    )
    assert second["created"] is False
    assert not any(path == "/write/CreateServer" for path, _ in calls)

    # Server stuck NotOk fails closed
    with pytest.raises(PlanError, match="did not reach Ok"):
        enroll_komodo_server(
            komodo_url="http://127.0.0.1:9121",
            server_name="worker-cde-2",
            periphery_public_key=b64_pub,
            admin_username="admin",
            admin_password="secret",
            max_polls=2,
            http_post=lambda p, b, j: (
                {"status": "NotOk"} if p == "/read/GetServerState" else fake_post(p, b, j)
            ),
            sleep=lambda _: None,
        )
