"""Unit tests for irreducible bootstrap-ring rootless Podman Quadlets."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from fleet_manager.bootstrap_quadlets import (
    BOOTSTRAP_RING_SCHEMA,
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

    # All container Quadlets map host UID/GID via UserNS=keep-id for rootless socket/state access
    for unit_name in (
        "fleet-gateway.container",
        "komodo-mongo.container",
        "komodo-core.container",
        "komodo-periphery.container",
    ):
        assert "User=1000:1000" in first[unit_name]
        assert "UserNS=keep-id:uid=1000,gid=1000" in first[unit_name]

    # Gateway unit stays independent of Komodo/Vault relays
    gw = first["fleet-gateway.container"]
    assert "EnvironmentFile=/var/lib/fleet-bootstrap/env/gateway.env" in gw
    assert "ReadOnly=true" in gw
    assert "NoNewPrivileges=true" in gw
    assert "komodo" not in gw.lower()

    # Mongo unit has no host PublishPort and mounts secrets via Podman Secret=
    mongo = first["komodo-mongo.container"]
    assert "Network=fleet-bootstrap.network" in mongo
    assert "PublishPort=" not in mongo
    assert "Secret=fleet-komodo-database-password,type=mount,target=/run/secrets/database_password" in mongo

    # Core unit binds strictly to loopback and uses Secret=/EnvironmentFile=
    core = first["komodo-core.container"]
    assert "PublishPort=127.0.0.1:9120:9120" in core
    assert "0.0.0.0" not in core
    assert "EnvironmentFile=/var/lib/fleet-bootstrap/env/core.env" in core
    assert "Secret=fleet-komodo-jwt-secret,type=mount,target=/run/secrets/jwt_secret" in core
    assert "Environment=KOMODO_JWT_SECRET_FILE=/run/secrets/jwt_secret" in core

    # Periphery points at rootless podman.sock with keep-id UID mapping
    periphery = first["komodo-periphery.container"]
    assert "Requires=podman.socket" in periphery
    assert "Volume=/run/user/1000/podman/podman.sock:/var/run/docker.sock:Z" in periphery
    assert "EnvironmentFile=/var/lib/fleet-bootstrap/env/periphery.env" in periphery
    assert "UserNS=keep-id:uid=1000,gid=1000" in periphery


def test_verify_bootstrap_ring_spec_enforces_preconditions() -> None:
    # Linger precondition must be enabled
    with pytest.raises(PlanError, match="loginctl enable-linger"):
        render_bootstrap_ring_quadlets(_spec(linger_enabled=False))

    # Root user or UID 0 refused
    with pytest.raises(PlanError, match="non-root"):
        verify_bootstrap_ring_spec(_spec(service_user="root"))
    with pytest.raises(PlanError, match="service_uid"):
        verify_bootstrap_ring_spec(_spec(service_uid=0))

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
