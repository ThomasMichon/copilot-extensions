"""Unit tests for irreducible bootstrap-ring rootless Podman Quadlets."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from fleet_manager.bootstrap_quadlets import (
    BOOTSTRAP_RING_SCHEMA,
    DEFAULT_GATEWAY_CONTAINER_GID,
    DEFAULT_GATEWAY_CONTAINER_UID,
    BootstrapRingSpec,
    _assert_no_plaintext_secret_env,
    bootstrap_ring_digest,
    render_bootstrap_ring_quadlets,
    verify_bootstrap_ring_spec,
)
from fleet_manager.planning import PlanError


def _spec(**overrides: Any) -> BootstrapRingSpec:
    base = BootstrapRingSpec(
        domain="example-domain",
        controller="example-linux1",
        service_user="fleet-svc",
        service_uid=1000,
        service_gid=1000,
        linger_enabled=True,
        state_root="/var/lib/fleet-bootstrap",
        gateway_image="example.invalid/fleet-gateway@sha256:" + "a" * 64,
        mongo_image="example.invalid/mongo@sha256:" + "b" * 64,
        core_image="example.invalid/komodo-core@sha256:" + "c" * 64,
        periphery_image="example.invalid/komodo-periphery@sha256:" + "d" * 64,
        gateway_env_file="/var/lib/fleet-bootstrap/env/gateway.env",
        core_env_file="/var/lib/fleet-bootstrap/env/core.env",
        periphery_env_file="/var/lib/fleet-bootstrap/env/periphery.env",
    )
    return replace(base, **overrides) if overrides else base


def test_render_bootstrap_ring_quadlets_is_deterministic_and_complete() -> None:
    spec = _spec()
    summary = verify_bootstrap_ring_spec(spec)
    assert summary["schema"] == BOOTSTRAP_RING_SCHEMA
    assert summary["linger_verified"] is True
    assert summary["linger_command"] == "loginctl enable-linger fleet-svc"
    assert summary["podman_socket"] == "/run/user/1000/podman/podman.sock"
    assert summary["gateway_container_uid"] == DEFAULT_GATEWAY_CONTAINER_UID == 10001
    assert summary["gateway_container_gid"] == DEFAULT_GATEWAY_CONTAINER_GID == 10001

    first = render_bootstrap_ring_quadlets(spec)
    second = render_bootstrap_ring_quadlets(spec)
    assert first == second
    assert bootstrap_ring_digest(spec) == bootstrap_ring_digest(spec)
    assert list(first.keys()) == [
        "fleet-bootstrap.network",
        "fleet-gateway.container",
        "komodo-core.container",
        "komodo-mongo.container",
        "komodo-periphery.container",
    ]

    # Network unit
    net = first["fleet-bootstrap.network"]
    assert "[Network]" in net
    assert "NetworkName=fleet-bootstrap" in net

    # Gateway Quadlet maps host rootless user to the Gateway image's real passwd UID/GID (10001:10001)
    gw = first["fleet-gateway.container"]
    assert "User=10001:10001" in gw
    assert "UserNS=keep-id:uid=10001,gid=10001" in gw
    assert "User=1000:1000" not in gw
    assert "UserNS=keep-id:uid=1000,gid=1000" not in gw

    # Komodo container Quadlets map host UID/GID via UserNS=keep-id for rootless socket/state access
    for unit_name in (
        "komodo-mongo.container",
        "komodo-core.container",
        "komodo-periphery.container",
    ):
        assert "User=1000:1000" in first[unit_name]
        assert "UserNS=keep-id:uid=1000,gid=1000" in first[unit_name]

    # Custom Gateway container UID/GID override maps keep-id to the matching image account
    custom_gw = render_bootstrap_ring_quadlets(
        _spec(gateway_container_uid=20001, gateway_container_gid=20002)
    )["fleet-gateway.container"]
    assert "User=20001:20002" in custom_gw
    assert "UserNS=keep-id:uid=20001,gid=20002" in custom_gw

    # Gateway unit matches shipped Dockerfile contract (/config ro, /state rw; no /var/lib/fleet-gateway)
    assert "EnvironmentFile=/var/lib/fleet-bootstrap/env/gateway.env" in gw
    assert "Volume=/var/lib/fleet-bootstrap/gateway/config:/config:ro,Z" in gw
    assert "Volume=/var/lib/fleet-bootstrap/gateway/state:/state:Z" in gw
    assert "/var/lib/fleet-gateway" not in gw
    assert "/run/tls" not in gw
    assert "ReadOnly=true" in gw
    assert "NoNewPrivileges=true" in gw
    assert "Label=komodo.skip=true" in gw
    assert "komodo-periphery" not in gw.lower()
    assert "komodo-core" not in gw.lower()
    assert "komodo-mongo" not in gw.lower()

    # Optional TLS directory mounts read-only at /run/tls
    gw_with_tls = render_bootstrap_ring_quadlets(
        _spec(gateway_tls_dir="/var/lib/fleet-bootstrap/gateway/tls")
    )["fleet-gateway.container"]
    assert "Volume=/var/lib/fleet-bootstrap/gateway/tls:/run/tls:ro,Z" in gw_with_tls

    # Mongo unit has no host PublishPort and mounts secrets via Podman Secret=
    mongo = first["komodo-mongo.container"]
    assert "Network=fleet-bootstrap.network" in mongo
    assert "PublishPort=" not in mongo
    assert "Volume=/var/lib/fleet-bootstrap/komodo/mongo-data:/data/db:Z" in mongo
    assert "Secret=fleet-komodo-database-password,type=mount,target=/run/secrets/database_password" in mongo

    # Core unit binds strictly to loopback, uses shared :z for shared keys dir, private :Z for backups
    core = first["komodo-core.container"]
    assert "PublishPort=127.0.0.1:9120:9120" in core
    assert "0.0.0.0" not in core
    assert "EnvironmentFile=/var/lib/fleet-bootstrap/env/core.env" in core
    assert "Volume=/var/lib/fleet-bootstrap/komodo/keys:/config/keys:z" in core
    assert "Volume=/var/lib/fleet-bootstrap/komodo/backups:/backups:Z" in core
    assert "Secret=fleet-komodo-jwt-secret,type=mount,target=/run/secrets/jwt_secret" in core
    assert "Environment=KOMODO_JWT_SECRET_FILE=/run/secrets/jwt_secret" in core

    # Periphery shares keys with :z, mounts podman.sock WITHOUT :Z/:z, and sets SecurityLabelDisable=true
    periphery = first["komodo-periphery.container"]
    assert "Requires=podman.socket" in periphery
    assert "Volume=/var/lib/fleet-bootstrap/komodo/keys:/config/keys:z" in periphery
    assert "Volume=/var/lib/fleet-bootstrap/komodo/periphery:/var/lib/fleet-bootstrap/komodo/periphery:Z" in periphery
    assert "Volume=/run/user/1000/podman/podman.sock:/var/run/docker.sock\n" in periphery
    assert "podman.sock:/var/run/docker.sock:Z" not in periphery
    assert "podman.sock:/var/run/docker.sock:z" not in periphery
    assert "SecurityLabelDisable=true" in periphery
    assert "EnvironmentFile=/var/lib/fleet-bootstrap/env/periphery.env" in periphery
    assert "UserNS=keep-id:uid=1000,gid=1000" in periphery

    # selinux_label="none" omits SELinux relabeling suffixes on both shared and private mounts
    no_selinux = render_bootstrap_ring_quadlets(_spec(selinux_label="none"))
    assert "Volume=/var/lib/fleet-bootstrap/komodo/keys:/config/keys\n" in no_selinux["komodo-core.container"]
    assert "Volume=/var/lib/fleet-bootstrap/gateway/config:/config:ro\n" in no_selinux["fleet-gateway.container"]
    assert "Volume=/var/lib/fleet-bootstrap/gateway/state:/state\n" in no_selinux["fleet-gateway.container"]
    assert "SecurityLabelDisable=true" in no_selinux["komodo-periphery.container"]


def test_verify_bootstrap_ring_spec_enforces_preconditions() -> None:
    # Linger precondition must be enabled
    with pytest.raises(PlanError, match="loginctl enable-linger"):
        render_bootstrap_ring_quadlets(_spec(linger_enabled=False))

    # Root user or UID 0 refused (for both host service identity and gateway container identity)
    with pytest.raises(PlanError, match="non-root"):
        verify_bootstrap_ring_spec(_spec(service_user="root"))
    with pytest.raises(PlanError, match="service_uid"):
        verify_bootstrap_ring_spec(_spec(service_uid=0))
    with pytest.raises(PlanError, match="gateway_container_uid"):
        verify_bootstrap_ring_spec(_spec(gateway_container_uid=0))
    with pytest.raises(PlanError, match="gateway_container_gid"):
        verify_bootstrap_ring_spec(_spec(gateway_container_gid=999))

    # Rootful Docker/Podman sockets or mismatched UID refused
    for bad_sock in (
        "/var/run/docker.sock",
        "/run/podman/podman.sock",
        "/run/user/0/podman/podman.sock",
        "/run/user/2000/podman/podman.sock",
    ):
        with pytest.raises(PlanError):
            verify_bootstrap_ring_spec(_spec(podman_socket=bad_sock))

    # Mutable image tag refused
    with pytest.raises(PlanError, match="@sha256"):
        verify_bootstrap_ring_spec(_spec(core_image="example.invalid/komodo-core:latest"))

    # Duplicate EnvironmentFile paths refused
    with pytest.raises(PlanError, match="distinct"):
        verify_bootstrap_ring_spec(
            _spec(core_env_file="/var/lib/fleet-bootstrap/env/gateway.env")
        )

    # Overlapping gateway config/state/tls directories refused
    with pytest.raises(PlanError, match="disjoint"):
        verify_bootstrap_ring_spec(
            _spec(
                gateway_config_dir="/var/lib/fleet-bootstrap/gateway/state/config",
                gateway_state_dir="/var/lib/fleet-bootstrap/gateway/state",
            )
        )

    # Systemd '%' specifiers refused in all configured Quadlet paths
    for field_name, bad_path in (
        ("state_root", "/var/lib/%h/fleet-bootstrap"),
        ("gateway_env_file", "/var/lib/fleet-bootstrap/%t/gateway.env"),
        ("gateway_config_dir", "/var/lib/fleet-bootstrap/%h/config"),
        ("gateway_state_dir", "/var/lib/fleet-bootstrap/%U/state"),
        ("gateway_tls_dir", "/var/lib/fleet-bootstrap/%t/tls"),
        ("core_env_file", "/var/lib/fleet-bootstrap/%h/core.env"),
        ("periphery_env_file", "/var/lib/fleet-bootstrap/%h/periphery.env"),
        ("podman_socket", "/run/user/%U/podman/podman.sock"),
    ):
        with pytest.raises(PlanError):
            verify_bootstrap_ring_spec(_spec(**{field_name: bad_path}))


    # Trailing slashes cannot bypass directory-overlap protection
    with pytest.raises(PlanError, match="trailing slash"):
        verify_bootstrap_ring_spec(_spec(
            gateway_state_dir="/srv/gateway/",
            gateway_config_dir="/srv/gateway/config",
        ))
    with pytest.raises(PlanError, match="trailing slash"):
        verify_bootstrap_ring_spec(_spec(state_root="/var/lib/fleet-bootstrap/"))


def test_plaintext_secret_env_guard_blocks_leaks_and_allows_file_refs() -> None:
    safe_unit = (
        "[Container]\n"
        "Environment=KOMODO_JWT_SECRET_FILE=/run/secrets/jwt_secret\n"
        "Environment=PERIPHERY_PRIVATE_KEY=file:/config/keys/periphery.key\n"
        "Environment=KOMODO_LOCAL_AUTH=true"
    )
    _assert_no_plaintext_secret_env("komodo-core.container", safe_unit)

    leaked_unit = "[Container]\nEnvironment=KOMODO_JWT_SECRET=plaintext-value"
    with pytest.raises(PlanError, match="plaintext secret"):
        _assert_no_plaintext_secret_env("komodo-core.container", leaked_unit)
