"""Isolated agent-pull-requests tests for gen-4 native ADO assigned.groups storage and gateway."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from fleet_manager.gateway_service_handler import BoundedServiceResponse, ServiceResponse
from fleet_manager.local_service_handler import LocalCallerContext, LocalServiceRequest
from pr_filters import PROTOCOL, Expression
from pr_filters.acquisition import PROTOCOL_V2 as ACQ_V2

from agent_pull_requests.filtered_native import population as native_population
from agent_pull_requests.filtered_native import qualify
from agent_pull_requests.filtered_projection import FilteredProjection
from agent_pull_requests.filtered_state import facts as validate_facts
from agent_pull_requests.filtered_state import validate as validate_filtered_state
from agent_pull_requests.filtered_subscriptions import (
    PROTOCOL as POP_PROTOCOL,
    FilteredSubscriptions,
    contract as filtered_contract,
)
from agent_pull_requests.repository_contract import RepositoryIdentity
from agent_pull_requests.repository_native import RepositoryNativeUnsupported
from agent_pull_requests.watch_gateway import WatchGateway, WatchScopeBinding
from agent_pull_requests.watch_observer import NativeObservationBinding
from agent_pull_requests.watch_replay import ConsumerScope
from agent_pull_requests.watch_replay_store import ReplayStore

U2 = "22222222-2222-2222-2222-222222222222"
G1 = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"

PROVIDERS_V3_ADO: dict[str, Any] = {
    "protocol": PROTOCOL,
    "fields": ["repo", "from", "assigned", "age", "tags", "publication"],
    "groups": ["assigned"],
    "age_fields": ["created"],
    "assigned_semantics": "native individual reviewer user IDs",
    "assigned_groups_semantics": "native-container-ids/v1",
    "identity_semantics": "canonical lowercase IdentityRef.id UUID",
    "tags_semantics": "native PR labels; separate bounded read",
    "acquisition": {
        "protocol": ACQ_V2,
        "user_ids": "uuid-lowercase",
        "group_ids": "uuid-lowercase",
        "query_fields": {"from": "creatorId", "assigned": "reviewerId"},
        "query_group_fields": {"assigned": "reviewerId"},
        "max_query_branches": 20,
    },
}


def test_gen4_group_only_retained_pr_enters_survives_partial_and_departs_on_complete(
    tmp_path: Path,
) -> None:
    now = 1_700_000_000
    store = ReplayStore(
        tmp_path / "gen4", "ns-g4", clock=lambda: now,
        repository_cache=True, repository_continuing=True,
        repository_filtered=True, repository_filtered_groups=True,
    )
    store.provision()
    identity = RepositoryIdentity(
        "ns-g4", "azure-devops", "https://dev.azure.com/example", "ado", "Project/repository",
    )
    caps = {identity.key: PROVIDERS_V3_ADO}
    projection = FilteredProjection(store, (identity,), capabilities=caps)
    subs = FilteredSubscriptions(projection)
    assert filtered_contract(native_groups=True)["storage"] == "repository_cache_version:4"

    group_filter = {"protocol": PROTOCOL, "where": {"assigned": {"groups": [G1]}}}
    sub = subs.execute(
        identity.key, "consumer-1", "subscribe",
        {"request_id": "req-1", "ttl": 3600, "filter": group_filter},
        expires_at=now + 300,
    )
    reg_id = sub["subscription"]["registration_id"]
    demands = projection.demands(expires_at=now + 300)
    demand = demands[identity.key]

    # 1. Group-only PR #500 enters via native assigned_groups on a 12-page complete scan.
    pr_facts = {
        "repo": identity.repo, "from": [U2], "assigned": [], "assigned_groups": [G1],
        "created_at": now - 10, "activity_at": None, "tags": None, "publication": "published",
    }
    projection.apply(
        identity.key, demand,
        {"outcome": "complete", "pages": 12, "error": "", "pulls": [{"number": 500, "facts": pr_facts}]},
        observed_at=now, expires_at=now + 300,
    )
    q1 = subs.execute(
        identity.key, "consumer-1", "query", {"registration_id": reg_id}, expires_at=now + 300,
    )
    assert [p["number"] for p in q1["baseline"]["pulls"]] == [500]

    # Verify persisted gen-4 state validates under version=4 and fails under version=3!
    raw_doc = json.loads(store.path.read_text(encoding="utf-8"))
    assert raw_doc["repository_cache_version"] == 4
    validate_filtered_state(raw_doc["repository_cache"], "ns-g4", version=4)
    with pytest.raises(ValueError):
        validate_filtered_state(raw_doc["repository_cache"], "ns-g4", version=3)

    # 2. Capped/partial scan missing #500 retains #500 (never false departure!).
    projection.apply(
        identity.key, demand,
        {"outcome": "partial", "pages": 20, "error": "page_limit", "pulls": []},
        observed_at=now, expires_at=now + 300,
    )
    q2 = subs.execute(
        identity.key, "consumer-1", "query", {"registration_id": reg_id}, expires_at=now + 300,
    )
    assert [p["number"] for p in q2["baseline"]["pulls"]] == [500]

    # 3. Complete scan without #500 (group removed or PR closed) proves departure!
    projection.apply(
        identity.key, demand,
        {"outcome": "complete", "pages": 8, "error": "", "pulls": []},
        observed_at=now, expires_at=now + 300,
    )
    q3 = subs.execute(
        identity.key, "consumer-1", "query", {"registration_id": reg_id}, expires_at=now + 300,
    )
    assert q3["baseline"]["pulls"] == []

    # Malformed non-UUID assigned_groups is rejected by filtered_state validation.
    with pytest.raises(ValueError):
        validate_facts(
            {
                "repo": identity.repo, "from": [U2], "assigned": [],
                "assigned_groups": ["not-a-uuid"], "created_at": 100,
                "activity_at": None, "tags": None, "publication": "published",
            },
            identity,
            native_groups=True,
        )


def test_old_service_new_provider_and_gen4_provider_rollback_refusal(tmp_path: Path) -> None:
    script, control = tmp_path / "native.py", tmp_path / "control.json"
    script.write_text(
        """
import hashlib, json, sys
from pathlib import Path
control = Path(sys.argv[1])
args = sys.argv[2:]
settings = json.loads(control.read_text())
if "--contract" in args:
    base = {
        "protocol": "agent-worktrees.pr-population/v1",
        "filter_protocol": "agent-pull-requests.filters/v1",
        "result_versions": [1, 2] if settings.get("old_provider") else [1, 2, 3],
        "providers": {"azure-devops": {
            "protocol": "agent-pull-requests.filters/v1",
            "fields": ["repo", "from", "assigned", "age", "tags", "publication"],
            "groups": [], "age_fields": ["created"],
            "acquisition": {
                "protocol": "agent-pull-requests.filter-acquisition/v1",
                "user_ids": "uuid-lowercase",
                "query_fields": {"from": "creatorId", "assigned": "reviewerId"},
                "max_query_branches": 64,
            },
        }},
        "credential": "observe/per-request", "effects": "read-only",
        "max_pages": 20, "max_pulls": 1000, "max_requests": 64, "max_seconds": 60,
        "max_capture_bytes": 1048584, "max_json_bytes": 1048576, "query_rotation": "offset/v1",
    }
    if not settings.get("old_provider"):
        base["providers_v3"] = {"azure-devops": {
            "protocol": "agent-pull-requests.filters/v1",
            "fields": ["repo", "from", "assigned", "age", "tags", "publication"],
            "groups": ["assigned"], "age_fields": ["created"],
            "assigned_groups_semantics": "native-container-ids/v1",
            "acquisition": {
                "protocol": (
                    "agent-pull-requests.filter-acquisition/v1"
                    if settings.get("bad_acq")
                    else "agent-pull-requests.filter-acquisition/v2"
                ),
                "user_ids": "uuid-lowercase",
                **({} if settings.get("bad_acq") else {
                    "group_ids": "uuid-lowercase",
                    "query_group_fields": {"assigned": "reviewerId"},
                }),
                "query_fields": {"from": "creatorId", "assigned": "reviewerId"},
                "max_query_branches": 20,
            },
        }}
    print(json.dumps(base))
else:
    rv = int(args[args.index("--result-version") + 1]) if "--result-version" in args else 1
    mp = int(args[args.index("--max-pages") + 1])
    raw = Path(args[args.index("--filter-file") + 1]).read_bytes()
    rev = hashlib.sha256(raw).hexdigest()
    facts = {
        "repo": "Project/repository", "from": ["22222222-2222-2222-2222-222222222222"],
        "assigned": [], "created_at": 100, "activity_at": None, "tags": None, "publication": "published",
    }
    if rv == 3:
        facts["assigned_groups"] = ["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"]
    res = {
        "schema": "agent-worktrees.pr-population", "version": rv, "provider": "azure-devops",
        "api_base": "https://dev.azure.com/example", "repo": "Project/repository",
        "filter_revision": rev, "outcome": "complete", "pages": 1, "max_pages": mp,
        "max_pulls": 200, "error": "", "pulls": [{"number": 9, "facts": facts, "match": "match"}],
    }
    if rv >= 2:
        res["retry_after_seconds"] = None
    print(json.dumps(res))
""",
        encoding="utf-8",
    )
    identity = RepositoryIdentity(
        "ns-compat", "azure-devops", "https://dev.azure.com/example", "ado", "Project/repository",
    )
    cfg = tmp_path / "inv.yaml"
    cfg.write_text("{}", encoding="utf-8")
    binding = NativeObservationBinding(
        identity.key, identity.repo, sys.executable,
        (sys.executable, "-I", str(script), str(control)),
        (sys.executable, "-I", "cred"),
        identity, str(cfg),
    )

    # 1. Old service (native_groups=False) qualifies new provider cleanly (gets v2, 4 pages).
    control.write_text(json.dumps({"old_provider": False}), encoding="utf-8")
    sup_v2 = qualify(binding, checkpoint=lambda: None, native_groups=False)
    assert getattr(sup_v2, "result_version") == 2
    assert sup_v2["groups"] == []

    # 2. Gen-4 service (native_groups=True) qualifies new provider as v3 and executes 20-page v3 read.
    sup_v3 = qualify(binding, checkpoint=lambda: None, native_groups=True)
    assert getattr(sup_v3, "result_version") == 3
    assert sup_v3["acquisition"]["protocol"] == ACQ_V2
    expr = Expression.parse({"protocol": PROTOCOL, "where": {"assigned": {"groups": [G1]}}})
    res_v3 = native_population(
        binding, expr, root=tmp_path, checkpoint=lambda: None, native_groups=True,
    )
    assert res_v3["version"] == 3 and res_v3["max_pages"] == 20
    assert res_v3["pulls"][0]["facts"]["assigned_groups"] == [G1]

    # 3. Gen-4 refuses acquisition-v1 descriptor on providers_v3 and rolled-back providers.
    control.write_text(json.dumps({"old_provider": False, "bad_acq": True}), encoding="utf-8")
    with pytest.raises(RepositoryNativeUnsupported):
        qualify(binding, checkpoint=lambda: None, native_groups=True)
    control.write_text(json.dumps({"old_provider": True}), encoding="utf-8")
    with pytest.raises(RepositoryNativeUnsupported):
        qualify(binding, checkpoint=lambda: None, native_groups=True)
    with pytest.raises(RepositoryNativeUnsupported):
        native_population(
            binding, expr, root=tmp_path, checkpoint=lambda: None, native_groups=True,
        )


def test_gen4_gateway_storage_discriminator_enforcement(tmp_path: Path) -> None:
    async def scenario() -> None:
        now = 1_700_000_000
        store4 = ReplayStore(
            tmp_path / "g4", "ns-gw", clock=lambda: now,
            repository_cache=True, repository_continuing=True,
            repository_filtered=True, repository_filtered_groups=True,
        )
        store4.provision()
        identity = RepositoryIdentity(
            "ns-gw", "azure-devops", "https://dev.azure.com/example", "ado", "Project/repository",
        )
        proj4 = FilteredProjection(store4, (identity,), capabilities={identity.key: PROVIDERS_V3_ADO})
        scope = ConsumerScope("consumer-1", identity.key, identity.repo)
        gw4 = WatchGateway(
            store4, fleet=None, gateway=None, slot=None,
            bindings=(WatchScopeBinding("local-1000", "proj", scope),),
            local=True, repositories=proj4,
        )

        cap_req = LocalServiceRequest(
            LocalCallerContext("ns-gw", "local-1000", now + 60),
            "GET", "/v1/populations/proj/capabilities", (), b"",
        )
        cap_resp = await gw4.handle_local(cap_req)
        assert isinstance(cap_resp, (ServiceResponse, BoundedServiceResponse))
        cap_doc = json.loads(cap_resp.body)
        assert cap_doc["storage"] == "repository_cache_version:4"
        assert cap_doc["assigned_groups"] == "native-container-ids/v1"

        sub_req_body = {
            "request_id": "req-g4",
            "ttl": 3600,
            "filter": {"protocol": PROTOCOL, "where": {"assigned": {"groups": [G1]}}},
        }
        # Missing or wrong storage discriminator on gen-4 POST -> 409 before mutation!
        for bad_env in (
            {
                "protocol": POP_PROTOCOL, "namespace": "ns-gw",
                "repository_key": identity.key, "request": sub_req_body,
            },
            {
                "protocol": POP_PROTOCOL, "namespace": "ns-gw",
                "repository_key": identity.key, "storage": "repository_cache_version:3",
                "request": sub_req_body,
            },
        ):
            resp = await gw4.handle_local(LocalServiceRequest(
                LocalCallerContext("ns-gw", "local-1000", now + 60),
                "POST", "/v1/populations/proj/subscribe",
                (("content-type", "application/json"),),
                json.dumps(bad_env).encode("utf-8"),
            ))
            assert isinstance(resp, (ServiceResponse, BoundedServiceResponse))
            assert resp.status == 409
            assert json.loads(resp.body)["error"] == "repository_binding_mismatch"

        # Valid storage v4 discriminator succeeds!
        ok_resp = await gw4.handle_local(LocalServiceRequest(
            LocalCallerContext("ns-gw", "local-1000", now + 60),
            "POST", "/v1/populations/proj/subscribe",
            (("content-type", "application/json"),),
            json.dumps({
                "protocol": POP_PROTOCOL, "namespace": "ns-gw",
                "repository_key": identity.key, "storage": "repository_cache_version:4",
                "request": sub_req_body,
            }).encode("utf-8"),
        ))
        assert isinstance(ok_resp, (ServiceResponse, BoundedServiceResponse))
        assert ok_resp.status == 200

    asyncio.run(scenario())


def test_running_gen4_observer_handles_provider_rollback_without_stopping_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests.watch_observer import ReplayObserver

    now = 1_700_000_000
    store = ReplayStore(
        tmp_path / "rb", "ns-rb", clock=lambda: now,
        repository_cache=True, repository_continuing=True,
        repository_filtered=True, repository_filtered_groups=True,
    )
    store.provision()
    identity = RepositoryIdentity(
        "ns-rb", "azure-devops", "https://dev.azure.com/example", "ado", "Project/repository",
    )
    cfg = tmp_path / "inv.yaml"
    cfg.write_text("{}", encoding="utf-8")
    binding = NativeObservationBinding(
        identity.key, identity.repo, sys.executable,
        credential_command=(sys.executable,),
        repository_identity=identity, inventory_config=str(cfg),
    )
    observer = ReplayObserver(store, bindings=(binding,))
    assert isinstance(observer.repositories, FilteredProjection)
    observer.repositories.capabilities[identity.key] = PROVIDERS_V3_ADO
    subs = FilteredSubscriptions(observer.repositories)
    sub = subs.execute(
        identity.key, "consumer-1", "subscribe",
        {"request_id": "req-rb", "ttl": 3600, "filter": {"protocol": PROTOCOL, "where": {"assigned": {"groups": [G1]}}}},
        expires_at=now + 300,
    )
    reg_id = sub["subscription"]["registration_id"]
    demand = observer.repositories.demands(expires_at=now + 300)[identity.key]
    pr_facts = {
        "repo": identity.repo, "from": [U2], "assigned": [], "assigned_groups": [G1],
        "created_at": now - 10, "activity_at": None, "tags": None, "publication": "published",
    }
    observer.repositories.apply(
        identity.key, demand,
        {"outcome": "complete", "pages": 2, "error": "", "pulls": [{"number": 501, "facts": pr_facts}]},
        observed_at=now, expires_at=now + 300,
    )

    def raise_unsupported(*_a: Any, **_k: Any) -> Any:
        raise RepositoryNativeUnsupported("provider rolled back")

    monkeypatch.setattr("agent_pull_requests.filtered_native.population", raise_unsupported)
    res = observer.cycle(expires_at=now + 300)
    assert res["status"] == "observed" and res["unavailable"] == 1
    q = subs.execute(
        identity.key, "consumer-1", "query", {"registration_id": reg_id}, expires_at=now + 300,
    )
    # Retained membership survives rollback with unavailable/population_unsupported coverage.
    assert [p["number"] for p in q["baseline"]["pulls"]] == [501]
    assert q["baseline"]["inventory"]["outcome"] == "unavailable"
    assert q["baseline"]["inventory"]["error"] == "population_unsupported"
