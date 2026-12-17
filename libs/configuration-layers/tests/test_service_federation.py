"""Tests for uniform user-space service federation configuration envelope."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from configuration_layers import ConfigurationError
from configuration_layers.service_federation import (
    DOMAINS,
    MODES,
    ON_UNAVAILABLE,
    SCHEMA,
    VERSION,
    GatewayRoute,
    ServiceFederationConfig,
    read_service_federation,
)


def _gateway(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "origin": "https://example-gateway:8787",
        "conduit_file": "/run/fleet/gateway-conduit.json",
        "ca_file": "/run/fleet/gateway-ca.pem",
        "slot": "vault",
        "path_prefix": "/vault",
    }
    base.update(overrides)
    return base


def _config(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "schema": SCHEMA,
        "version": VERSION,
        "domain": "vault",
        "mode": "federated-read",
        "gateway": _gateway(),
        "on_unavailable": "fail",
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize("domain", sorted(DOMAINS))
def test_all_five_domains_supported_in_local_and_federated_modes(domain: str) -> None:
    local = ServiceFederationConfig.parse({
        "schema": SCHEMA,
        "version": VERSION,
        "domain": domain,
        "mode": "local-only",
        "on_unavailable": "local-fallback",
    })
    assert local.domain == domain
    assert local.gateway is None
    assert ServiceFederationConfig.parse(local.to_dict()) == local

    federated = ServiceFederationConfig.parse({
        "schema": SCHEMA,
        "version": VERSION,
        "domain": domain,
        "mode": "federated-central",
        "gateway": _gateway(slot=domain, path_prefix=f"/{domain}"),
        "on_unavailable": "pause",
    })
    assert federated.domain == domain
    assert federated.gateway is not None
    assert federated.gateway.slot == domain
    assert ServiceFederationConfig.parse(federated.to_dict()) == federated


@pytest.mark.parametrize("mode", sorted(MODES - {"local-only"}))
def test_all_federated_modes_require_single_gateway(mode: str) -> None:
    cfg = ServiceFederationConfig.parse(_config(mode=mode, on_unavailable="pause"))
    assert cfg.mode == mode
    assert isinstance(cfg.gateway, GatewayRoute)

    with pytest.raises(ConfigurationError, match="single-Gateway"):
        ServiceFederationConfig.parse({
            "schema": SCHEMA,
            "version": VERSION,
            "domain": "vault",
            "mode": mode,
            "on_unavailable": "pause",
        })


def test_local_only_forbids_gateway_routing() -> None:
    with pytest.raises(ConfigurationError, match="local-only"):
        ServiceFederationConfig.parse(
            _config(mode="local-only", gateway=_gateway(), on_unavailable="fail"),
        )


def test_dispatch_federated_central_strictly_refuses_local_fallback() -> None:
    with pytest.raises(ConfigurationError, match="refuses local-fallback"):
        ServiceFederationConfig.parse({
            "schema": SCHEMA,
            "version": VERSION,
            "domain": "dispatch",
            "mode": "federated-central",
            "gateway": _gateway(slot="dispatch", path_prefix="/dispatch"),
            "on_unavailable": "local-fallback",
        })

    for allowed_policy in ("pause", "fail"):
        cfg = ServiceFederationConfig.parse({
            "schema": SCHEMA,
            "version": VERSION,
            "domain": "dispatch",
            "mode": "federated-central",
            "gateway": _gateway(slot="dispatch", path_prefix="/dispatch"),
            "on_unavailable": allowed_policy,
        })
        assert cfg.on_unavailable == allowed_policy

    # Other domains may choose local-fallback when explicitly declared.
    index_cfg = ServiceFederationConfig.parse({
        "schema": SCHEMA,
        "version": VERSION,
        "domain": "index",
        "mode": "federated-central",
        "gateway": _gateway(slot="index", path_prefix="/index"),
        "on_unavailable": "local-fallback",
    })
    assert index_cfg.on_unavailable == "local-fallback"


@pytest.mark.parametrize("hint", [True, False])
def test_post_write_refresh_hint_valid_for_pull_requests_direct_write(hint: bool) -> None:
    cfg = ServiceFederationConfig.parse({
        "schema": SCHEMA,
        "version": VERSION,
        "domain": "pull-requests",
        "mode": "federated-read-direct-write",
        "gateway": _gateway(slot="pull-requests", path_prefix="/pr"),
        "on_unavailable": "fail",
        "post_write_refresh_hint": hint,
    })
    assert cfg.post_write_refresh_hint is hint
    assert ServiceFederationConfig.parse(cfg.to_dict()) == cfg


@pytest.mark.parametrize(
    ("domain", "mode"),
    [
        ("pull-requests", "local-only"),
        ("pull-requests", "federated-read"),
        ("pull-requests", "federated-central"),
        ("pull-requests", "credential-custodian"),
        ("vault", "federated-read-direct-write"),
        ("dispatch", "federated-read-direct-write"),
        ("index", "federated-read-direct-write"),
        ("chat", "federated-read-direct-write"),
    ],
)
def test_post_write_refresh_hint_rejected_outside_pull_requests_direct_write(
    domain: str, mode: str,
) -> None:
    payload: dict[str, object] = {
        "schema": SCHEMA,
        "version": VERSION,
        "domain": domain,
        "mode": mode,
        "on_unavailable": "fail",
        "post_write_refresh_hint": True,
    }
    if mode != "local-only":
        payload["gateway"] = _gateway(slot=domain, path_prefix=f"/{domain}")
    with pytest.raises(ConfigurationError, match="post_write_refresh_hint"):
        ServiceFederationConfig.parse(payload)


def test_gateway_route_validates_origin_paths_and_nullable_files() -> None:
    direct = GatewayRoute.parse({
        "origin": "https://example-gateway:8787",
        "conduit_file": None,
        "ca_file": None,
        "slot": "chat",
        "path_prefix": "/chat",
    })
    assert direct.conduit_file is None
    assert direct.ca_file is None

    for bad in (
        {"origin": "http://example-gateway:8787"},
        {"origin": "https://example-gateway:8787/extra"},
        {"conduit_file": "relative/conduit.json"},
        {"ca_file": "/run/fleet/../ca.pem"},
        {"path_prefix": "vault"},
        {"path_prefix": "/vault/../secret"},
        {"slot": ""},
        {"unknown": 1},
    ):
        with pytest.raises(ConfigurationError):
            GatewayRoute.parse(_gateway(**bad))


def test_on_unavailable_required_and_bounded() -> None:
    assert ON_UNAVAILABLE == frozenset({"pause", "fail", "local-fallback"})
    missing = _config()
    del missing["on_unavailable"]
    with pytest.raises(ConfigurationError, match="on_unavailable"):
        ServiceFederationConfig.parse(missing)

    with pytest.raises(ConfigurationError, match="on_unavailable"):
        ServiceFederationConfig.parse(_config(on_unavailable="retry"))


def test_read_service_federation_from_file(tmp_path: Path) -> None:
    path = tmp_path / "service-federation.json"
    expected = ServiceFederationConfig.parse(
        _config(
            domain="pull-requests",
            mode="federated-read-direct-write",
            gateway=_gateway(slot="pull-requests", path_prefix="/pr"),
            post_write_refresh_hint=True,
        ),
    )
    path.write_text(json.dumps(expected.to_dict()), encoding="utf-8")
    assert read_service_federation(path) == expected

    dup = tmp_path / "dup.json"
    dup.write_text(
        '{"schema":"copilot-extensions.service-federation","version":1,'
        '"domain":"vault","domain":"chat","mode":"local-only","on_unavailable":"fail"}',
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError, match="duplicate"):
        read_service_federation(dup)

    with pytest.raises(ConfigurationError, match="absolute"):
        read_service_federation("relative.json")
