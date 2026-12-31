"""Tests for uniform container-to-Gateway conduit contract and Entra token reader."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest
from fleet_manager.container_conduit import (
    CONDUIT_OBSERVATION_SCHEMA,
    CONDUIT_OBSERVATION_VERSION,
    ENV_AUTH_MODE,
    ENV_CA,
    ENV_CONDUIT,
    ENV_ORIGIN,
    SCHEMA,
    VERSION,
    ConduitError,
    ConduitObservation,
    ContainerConduitSpec,
    read_conduit_observation,
    read_pumped_entra_token,
    render_container_env,
    write_conduit_observation,
)


def _internal_spec(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "schema": SCHEMA,
        "version": VERSION,
        "mode": "internal-network",
        "gateway_origin": "https://example-gateway:8787",
        "gateway_ca": "/run/fleet/gateway-ca.pem",
        "auth_mode": "machine-proof",
    }
    base.update(overrides)
    return base


def _proxy_spec(now: float = 1_700_000_000.0, **overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "schema": SCHEMA,
        "version": VERSION,
        "mode": "host-socket-proxy",
        "gateway_origin": "https://example-gateway:8787",
        "gateway_ca": "/run/fleet/gateway-ca.pem",
        "auth_mode": "entra-pumped-token",
        "conduit_file": "/run/fleet/gateway-conduit.json",
        "socket_path": "/run/fleet/gateway.sock",
        "token_file": "/run/fleet/entra-token.json",
        "resource": "api://example-gateway",
        "tenant": "00000000-0000-0000-0000-000000000001",
        "observation": {
            "schema": CONDUIT_OBSERVATION_SCHEMA,
            "version": CONDUIT_OBSERVATION_VERSION,
            "gateway_origin": "https://example-gateway:8787",
            "socket_path": "/run/fleet/gateway.sock",
            "generation": "gen-1",
            "state": "ready",
            "expires_at": now + 8.0,
        },
    }
    base.update(overrides)
    return base


def test_parse_internal_network_and_render_env() -> None:
    spec = ContainerConduitSpec.parse(_internal_spec())
    assert spec.mode == "internal-network"
    assert spec.auth_mode == "machine-proof"
    assert spec.conduit_file is None
    assert spec.observation is None

    env = render_container_env(spec)
    assert set(env) == {ENV_ORIGIN, ENV_CA, ENV_CONDUIT, ENV_AUTH_MODE}
    assert env == {
        ENV_ORIGIN: "https://example-gateway:8787",
        ENV_CA: "/run/fleet/gateway-ca.pem",
        ENV_CONDUIT: "",
        ENV_AUTH_MODE: "machine-proof",
    }
    assert ContainerConduitSpec.parse(spec.to_dict()) == spec


def test_parse_host_socket_proxy_cde_and_wsl_topologies() -> None:
    now = 1_700_000_000.0
    cde = ContainerConduitSpec.parse(_proxy_spec(now=now), now=now)
    assert cde.mode == "host-socket-proxy"
    assert cde.auth_mode == "entra-pumped-token"
    assert cde.observation is not None
    assert cde.observation.socket_path == "/run/fleet/gateway.sock"
    assert render_container_env(cde) == {
        ENV_ORIGIN: "https://example-gateway:8787",
        ENV_CA: "/run/fleet/gateway-ca.pem",
        ENV_CONDUIT: "/run/fleet/gateway-conduit.json",
        ENV_AUTH_MODE: "entra-pumped-token",
    }
    assert "entra-token.json" not in json.dumps(render_container_env(cde))

    wsl = ContainerConduitSpec.parse(
        {
            "schema": SCHEMA,
            "version": VERSION,
            "mode": "host-socket-proxy",
            "gateway_origin": "https://example-gateway:8787",
            "gateway_ca": "/run/fleet/gateway-ca.pem",
            "auth_mode": "machine-proof",
            "conduit_file": "/run/fleet/gateway-conduit.json",
            "observation": {
                "schema": CONDUIT_OBSERVATION_SCHEMA,
                "version": CONDUIT_OBSERVATION_VERSION,
                "gateway_origin": "https://example-gateway:8787",
                "connect_host": "127.0.0.1",
                "connect_port": 18787,
                "generation": "wsl-gen-2",
                "state": "ready",
                "expires_at": now + 10.0,
            },
        },
        now=now,
    )
    assert wsl.observation is not None
    assert wsl.observation.connect_host == "127.0.0.1"
    assert wsl.observation.connect_port == 18787
    assert ContainerConduitSpec.parse(wsl.to_dict(), now=now) == wsl


@pytest.mark.parametrize(
    "bad_origin",
    [
        "http://example-gateway:8787",
        "HTTPS://example-gateway:8787",
        "https://Example-Gateway:8787",
        "https://example-gateway:8787/",
        "https://example-gateway:8787/vault",
        "https://user@example-gateway:8787",
        "https://example-gateway:8787?x=1",
        "https://example-gateway:0",
    ],
)
def test_parse_rejects_noncanonical_gateway_origin(bad_origin: str) -> None:
    with pytest.raises(ConduitError):
        ContainerConduitSpec.parse(_internal_spec(gateway_origin=bad_origin))


@pytest.mark.parametrize(
    "changes",
    [
        {"schema": "wrong"},
        {"version": 2},
        {"version": True},
        {"mode": "direct"},
        {"auth_mode": "cookie"},
        {"gateway_ca": "relative/ca.pem"},
        {"gateway_ca": "/run/fleet/../etc/ca.pem"},
        {"conduit_file": "/run/fleet/gateway-conduit.json"},
        {"socket_path": "/run/fleet/gateway.sock"},
        {"token_file": "/run/fleet/entra-token.json"},
        {"resource": "*"},
        {"tenant": "*"},
        {"extra": "nope"},
    ],
)
def test_parse_rejects_invalid_internal_spec(changes: dict[str, object]) -> None:
    with pytest.raises(ConduitError):
        ContainerConduitSpec.parse(_internal_spec(**changes))


@pytest.mark.parametrize(
    "bad_expiry",
    [
        1_700_000_000.0,
        1_699_999_999.0,
        1_700_000_010.01,
        float("inf"),
        float("nan"),
        True,
    ],
)
def test_parse_enforces_finite_bounded_conduit_expiry(bad_expiry: object) -> None:
    now = 1_700_000_000.0
    spec = _proxy_spec(now=now)
    raw_obs = spec["observation"]
    assert isinstance(raw_obs, dict)
    obs = dict(raw_obs)
    obs["expires_at"] = bad_expiry
    spec["observation"] = obs
    with pytest.raises(ConduitError):
        ContainerConduitSpec.parse(spec, now=now)


@pytest.mark.parametrize(
    "changes",
    [
        {"resource": "*"},
        {"tenant": "*"},
        {"resource": None},
        {"tenant": None},
        {"conduit_file": None},
    ],
)
def test_parse_rejects_wildcards_and_missing_required_proxy_fields(
    changes: dict[str, object],
) -> None:
    now = 1_700_000_000.0
    with pytest.raises(ConduitError):
        ContainerConduitSpec.parse(_proxy_spec(now=now, **changes), now=now)


def test_parse_rejects_socket_mismatch_between_spec_and_observation() -> None:
    now = 1_700_000_000.0
    spec = _proxy_spec(now=now, socket_path="/run/fleet/other.sock")
    with pytest.raises(ConduitError, match="socket-mismatch"):
        ContainerConduitSpec.parse(spec, now=now)


def test_read_conduit_observation_from_file(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    path = tmp_path / "gateway-conduit.json"
    path.write_text(
        json.dumps({
            "schema": CONDUIT_OBSERVATION_SCHEMA,
            "version": CONDUIT_OBSERVATION_VERSION,
            "gateway_origin": "https://example-gateway:8787",
            "connect_host": "127.0.0.1",
            "connect_port": 18787,
            "generation": "g1",
            "state": "ready",
            "expires_at": now + 5.0,
        }),
        encoding="utf-8",
    )
    obs = read_conduit_observation(
        path,
        expected_origin="https://example-gateway:8787",
        now=now,
    )
    assert isinstance(obs, ConduitObservation)
    assert obs.connect_port == 18787

    with pytest.raises(ConduitError):
        read_conduit_observation(
            path,
            expected_origin="https://other-gateway:8787",
            now=now,
        )


def test_read_pumped_entra_token_validates_binding_expiry_and_safety(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    token_path = tmp_path / "entra-token.json"
    token_path.write_text(
        json.dumps({
            "token": "synthetic-entra-jwt-0001",
            "expires_at": now + 600,
            "resource": "api://example-gateway",
            "tenant": "00000000-0000-0000-0000-000000000001",
        }),
        encoding="utf-8",
    )
    if os.name == "posix":
        os.chmod(token_path, 0o600)

    loaded = read_pumped_entra_token(
        token_path,
        now=now,
        expected_resource="api://example-gateway",
        expected_tenant="00000000-0000-0000-0000-000000000001",
    )
    assert loaded.token == "synthetic-entra-jwt-0001"
    assert loaded.expires_at == now + 600
    assert "synthetic-entra-jwt-0001" not in repr(loaded)

    with pytest.raises(ConduitError, match="expired"):
        read_pumped_entra_token(token_path, now=now + 600)
    with pytest.raises(ConduitError, match="resource-mismatch"):
        read_pumped_entra_token(token_path, now=now, expected_resource="api://other")
    with pytest.raises(ConduitError, match="tenant-mismatch"):
        read_pumped_entra_token(
            token_path,
            now=now,
            expected_tenant="00000000-0000-0000-0000-000000000002",
        )
    with pytest.raises(ConduitError, match="wildcard"):
        read_pumped_entra_token(token_path, now=now, expected_resource="*")
    with pytest.raises(ConduitError, match="absolute"):
        read_pumped_entra_token("relative-token.json", now=now)
    with pytest.raises(ConduitError, match="ordinary"):
        read_pumped_entra_token(tmp_path, now=now)

    if os.name == "posix":
        os.chmod(token_path, 0o644)
        with pytest.raises(ConduitError, match="permissions"):
            read_pumped_entra_token(token_path, now=now)
        os.chmod(token_path, 0o600)


def test_read_pumped_entra_token_rejects_wildcards_and_duplicate_keys(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    wild = tmp_path / "wild.json"
    wild.write_text(
        json.dumps({
            "token": "synthetic-entra-jwt-0002",
            "expires_at": now + 300,
            "resource": "*",
            "tenant": "00000000-0000-0000-0000-000000000001",
        }),
        encoding="utf-8",
    )
    if os.name == "posix":
        os.chmod(wild, 0o600)
    with pytest.raises(ConduitError, match="wildcard"):
        read_pumped_entra_token(wild, now=now)

    dup = tmp_path / "dup.json"
    dup.write_text(
        '{"token":"a","token":"b","expires_at":1700000300,"resource":"r","tenant":"t"}',
        encoding="utf-8",
    )
    if os.name == "posix":
        os.chmod(dup, 0o600)
    with pytest.raises(ConduitError, match="duplicate"):
        read_pumped_entra_token(dup, now=now)


def test_write_conduit_observation_round_trip_permissions_and_expiry(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    conduit_path = tmp_path / "run" / "gateway-conduit.json"

    published = write_conduit_observation(
        conduit_path,
        gateway_origin="https://example-gateway:8787",
        connect_host="127.0.0.1",
        connect_port=18787,
        generation="gen-1",
        ttl_seconds=8,
        now=now,
    )
    assert published.expires_at == now + 8.0
    assert list(conduit_path.parent.iterdir()) == [conduit_path]
    if os.name == "posix":
        assert stat.S_IMODE(conduit_path.lstat().st_mode) == 0o600

    loaded = read_conduit_observation(
        conduit_path,
        expected_origin="https://example-gateway:8787",
        now=now + 1.0,
    )
    assert loaded == published

    with pytest.raises(ConduitError, match="expiry"):
        read_conduit_observation(
            conduit_path,
            expected_origin="https://example-gateway:8787",
            now=now + 8.0,
        )

    replaced = write_conduit_observation(
        conduit_path,
        gateway_origin="https://example-gateway:8787",
        socket_path="/run/fleet/gateway.sock",
        generation="gen-2",
        ttl_seconds=10,
        now=now + 2.0,
    )
    assert replaced.generation == "gen-2"
    assert replaced.socket_path == "/run/fleet/gateway.sock"
    assert read_conduit_observation(
        conduit_path,
        expected_origin="https://example-gateway:8787",
        now=now + 3.0,
    ) == replaced
    assert list(conduit_path.parent.iterdir()) == [conduit_path]


@pytest.mark.parametrize("bad_ttl", [0, 0.5, 10.5, 11, True, float("nan"), float("inf")])
def test_write_conduit_observation_rejects_invalid_ttl_and_targets(
    tmp_path: Path, bad_ttl: Any,
) -> None:
    now = 1_700_000_000.0
    with pytest.raises(ConduitError, match="ttl"):
        write_conduit_observation(
            tmp_path / "gateway-conduit.json",
            gateway_origin="https://example-gateway:8787",
            connect_host="127.0.0.1",
            connect_port=18787,
            generation="gen-1",
            ttl_seconds=bad_ttl,
            now=now,
        )
    with pytest.raises(ConduitError, match="absolute"):
        write_conduit_observation(
            "relative-conduit.json",
            gateway_origin="https://example-gateway:8787",
            connect_host="127.0.0.1",
            connect_port=18787,
            generation="gen-1",
            ttl_seconds=5,
            now=now,
        )
    with pytest.raises(ConduitError, match="ordinary"):
        write_conduit_observation(
            tmp_path,
            gateway_origin="https://example-gateway:8787",
            connect_host="127.0.0.1",
            connect_port=18787,
            generation="gen-1",
            ttl_seconds=5,
            now=now,
        )
