"""Strictly typed regression tests for az-login / get-azure-token in GatewayAccountSource and GatewayAccountFetch."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from fleet_manager.gateway_account_source import (
    AccountSourceGrant,
    AccountSourceHandler,
)
from fleet_manager.gateway_controller_services import ConnectedService
from fleet_manager.gateway_service_handler import (
    CallerContext,
    RequestLifetime,
    ServiceRequest,
    ServiceResponse,
)
from fleet_manager.gateway_vault_available import NORMAL_FETCH_CONTRACT
from fleet_manager.gateway_vault_fetch import (
    AccountFetchGrant,
    AccountSourcePin,
    _ControllerProvider,
)

RESOURCE = "499b84ac-1321-427f-aa17-267ca6975798"
TENANT = "72f988bf-86f1-41af-91ab-2d7cd011db47"
LONG_TOKEN = "eyJ0eXAiOiJKV1QiLCJhbGciOiJSUzI1NiJ9." + ("b" * 3100) + ".sig"
CAPABILITY = "capability-for-gateway-azure-test-0123456789"


class _StubAccountSource:
    def __init__(self, reply: str | None) -> None:
        self.reply = reply
        self.calls: list[tuple[dict[str, str], str, bool]] = []

    async def resolve(
        self, fields: dict[str, str], capability: str, *, source_lease: bool = False,
    ) -> str | None:
        self.calls.append((dict(fields), capability, source_lease))
        return self.reply


def _request(target: str, body: dict[str, Any], *, installation: str = "inst-1") -> ServiceRequest:
    ctx = CallerContext(
        fleet="fleet-a",
        gateway="gateway-a",
        slot="account-source",
        principal="caller-a",
        expires_at=int(time.time()) + 300,
    )
    return ServiceRequest(
        method="POST",
        target=target,
        headers=(("x-agent-index-installation-id", installation),),
        body=json.dumps(body, separators=(",", ":")).encode("utf-8"),
        context=ctx,
        lifetime=RequestLifetime(),
    )


@pytest.mark.asyncio
async def test_account_source_handler_relays_long_azure_token_with_real_expiry_and_rejects_legacy_route() -> None:
    future_expiry = int(time.time()) + 1800
    grant = AccountSourceGrant(
        principal="caller-a",
        source="ado:org",
        account="user@example.com",
        recipient="pr-watch",
        host="dev.azure.com",
        action="get-azure-token",
        resource=RESOURCE,
        tenant=TENANT,
    )
    reply = (
        f"protocol=https\nhost=dev.azure.com\nusername=user@example.com\n"
        f"token={LONG_TOKEN}\nexpires_on={future_expiry}\n"
        f"resource={RESOURCE}\ntenant={TENANT}\n\n"
    )
    source = _StubAccountSource(reply)
    handler = AccountSourceHandler(
        source,
        fleet="fleet-a",
        gateway="gateway-a",
        slot="account-source",
        installation="inst-1",
        grants=(grant,),
    )

    # Legacy /source-credentials refuses Azure grants before touching source.
    legacy_resp = await handler.handle(
        _request("/source-credentials", {**grant.fields(), "capability": CAPABILITY})
    )
    assert legacy_resp.status == 409
    assert source.calls == []

    # Normal /token-fetch returns long bearer + real integer token_expires_at + resource/tenant.
    resp = await handler.handle(
        _request(
            "/token-fetch",
            {
                **grant.fields(),
                "capability": CAPABILITY,
                "installationId": "inst-1",
                "fetch_contract": NORMAL_FETCH_CONTRACT,
            },
        )
    )
    assert resp.status == 200
    payload = json.loads(resp.body.decode("utf-8"))
    assert payload["token"] == LONG_TOKEN
    assert payload["token_expires_at"] == future_expiry
    assert payload["resource"] == RESOURCE
    assert payload["tenant"] == TENANT


@pytest.mark.asyncio
async def test_controller_provider_enforces_azure_expiry_and_audience_binding() -> None:
    future_expiry = int(time.time()) + 1800
    pin = AccountSourcePin(controller="ctrl-1", source="ado:org", installation="inst-1")
    grant = AccountFetchGrant(
        principal="caller-a",
        binding="ado-binding",
        account="user@example.com",
        recipient="pr-watch",
        host="dev.azure.com",
        sources=(pin,),
        action="get-azure-token",
        resource=RESOURCE,
        tenant=TENANT,
    )
    assert grant.key().provider == "az-login"
    assert grant.key().resource == RESOURCE
    assert grant.key().tenant == TENANT

    offer = ConnectedService(
        controller="ctrl-1",
        principal="ctrl-principal",
        connection="conn-1",
        generation="gen-1",
        service="vault-normal-fetch-v1",
        prefix="/api",
    )

    class _FakeLocal:
        def __init__(self, body: dict[str, Any]) -> None:
            self._body = body

        async def call_service(
            self, _offer: ConnectedService, *, target: str, timeout: float, body: bytes,
        ) -> ServiceResponse:
            return ServiceResponse(
                200,
                (("content-type", "application/json"),),
                json.dumps(self._body, separators=(",", ":")).encode("utf-8"),
            )

    base_reply = {
        **grant.fields(pin),
        "fetch_contract": NORMAL_FETCH_CONTRACT,
        "installationId": "inst-1",
        "acquisition": "normal-fetch",
        "token": LONG_TOKEN,
        "token_expires_at": future_expiry,
        "resource": RESOURCE,
        "tenant": TENANT,
    }
    provider = _ControllerProvider(
        local=_FakeLocal(base_reply),  # type: ignore[arg-type]
        offer=offer,
        grant=grant,
        pin=pin,
        capability=CAPABILITY,
    )
    ok = await provider.fetch_normal(grant.key(), deadline=time.monotonic() + 30)
    assert ok.state == "fetched" and ok.token is not None
    assert ok.token.value == LONG_TOKEN
    assert ok.token.expires_at == future_expiry

    # Null expiry, expired timestamp, wrong resource, or oversized (>16384) token must fail closed.
    for bad_override in (
        {"token_expires_at": None},
        {"token_expires_at": int(time.time()) - 5},
        {"resource": "00000000-0000-0000-0000-000000000000"},
        {"token": "b" * 16385},
    ):
        bad_provider = _ControllerProvider(
            local=_FakeLocal({**base_reply, **bad_override}),  # type: ignore[arg-type]
            offer=offer,
            grant=grant,
            pin=pin,
            capability=CAPABILITY,
        )
        res = await bad_provider.fetch_normal(grant.key(), deadline=time.monotonic() + 30)
        assert res.state == "uncertain"


def test_account_source_handler_rejects_ambiguous_duplicate_azure_selectors() -> None:
    grant_a = AccountSourceGrant(
        principal="caller-a",
        source="ado:org",
        account="user@example.com",
        recipient="pr-watch",
        host="dev.azure.com",
        action="get-azure-token",
        resource=RESOURCE,
        tenant=TENANT,
    )
    grant_b = AccountSourceGrant(
        principal="caller-a",
        source="ado:org",
        account="user@example.com",
        recipient="pr-watch",
        host="dev.azure.com",
        action="get-azure-token",
        resource="00000000-0000-0000-0000-000000000000",
        tenant=TENANT,
    )
    with pytest.raises(ValueError, match="invalid-account-source-binding"):
        AccountSourceHandler(
            _StubAccountSource(None),
            fleet="fleet-a",
            gateway="gateway-a",
            slot="account-source",
            installation="inst-1",
            grants=(grant_a, grant_b),
        )

