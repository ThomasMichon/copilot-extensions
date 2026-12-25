"""Regression test proving WatchService._adopt() qualifies ADO population_filter bindings."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, cast

from fleet_manager.gateway_service_handler import BoundedServiceResponse
from fleet_manager.local_service_handler import LocalCallerContext, LocalServiceRequest
from pr_filters import PROTOCOL as FILTER_PROTOCOL, Expression

from agent_pull_requests.repository_contract import PROTOCOL as REPOSITORY_PROTOCOL, RepositoryIdentity
from agent_pull_requests.watch_gateway import WatchScopeBinding
from agent_pull_requests.watch_observer import NativeObservationBinding
from agent_pull_requests.watch_replay import ConsumerScope
from agent_pull_requests.watch_replay_store import ReplayStore
from agent_pull_requests.watch_service import WatchService

ENDPOINT = "https://dev.azure.com/example"
REPO = "Project/repository"
USER_A = "11111111-1111-1111-1111-111111111111"
USER_B = "22222222-2222-2222-2222-222222222222"
GROUP_A = "33333333-3333-3333-3333-333333333333"
AUTHOR = "44444444-4444-4444-4444-444444444444"


def _make_native_script(tmp_path: Path) -> tuple[Path, Path]:
    script = tmp_path / "native_ado_service.py"
    log = tmp_path / "calls.jsonl"
    script.write_text(
        '''
import hashlib, json, sys
from pathlib import Path
log = Path(sys.argv[1])
args = sys.argv[2:]
with log.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(args) + "\\n")

if args[:3] == ["pr-watch", "population", "--contract"]:
    support = {
        "protocol": "agent-pull-requests.filters/v1",
        "fields": ["repo", "from", "assigned", "age", "tags", "publication"],
        "groups": ["assigned"],
        "age_fields": ["created"],
        "assigned_groups_semantics": "native-container-ids/v1",
        "acquisition": {
            "protocol": "agent-pull-requests.filter-acquisition/v2",
            "user_ids": "uuid-lowercase",
            "group_ids": "uuid-lowercase",
            "query_fields": {"from": "creatorId", "assigned": "reviewerId"},
            "query_group_fields": {"assigned": "reviewerId"},
            "max_query_branches": 20,
        },
    }
    print(json.dumps({
        "protocol": "agent-worktrees.pr-population/v1",
        "filter_protocol": "agent-pull-requests.filters/v1",
        "result_versions": [1, 2, 3],
        "providers": {"azure-devops": support},
        "providers_v3": {"azure-devops": support},
        "credential": "observe/per-request",
        "effects": "read-only",
        "max_pages": 20,
        "max_pulls": 1000,
        "max_requests": 64,
        "max_seconds": 60,
        "max_capture_bytes": 1048584,
        "max_json_bytes": 1048576,
        "query_rotation": "offset/v1",
    }))
    sys.exit(0)

if args[:3] == ["pr-watch", "inventory", "--contract"]:
    print(json.dumps({
        "protocol": "agent-worktrees.pr-inventory/v1",
        "providers": ["github", "gitea"],
        "credential": "observe/per-request",
        "effects": "none",
        "snapshot_request_budget": 16,
        "snapshot_capture_bytes": 1048584,
        "snapshot_explicit_binding": {
            "version": 1,
            "scope": "selected-file",
            "local_checkout": "not-required",
            "providers": ["github", "gitea", "azure-devops"],
        },
    }))
    sys.exit(0)

if args[:2] == ["pr-watch", "population"]:
    repo = args[2]
    filter_path = Path(args[args.index("--filter-file") + 1])
    revision = hashlib.sha256(filter_path.read_bytes()).hexdigest()
    ver = int(args[args.index("--result-version") + 1])
    print(json.dumps({
        "schema": "agent-worktrees.pr-population",
        "version": ver,
        "provider": "azure-devops",
        "api_base": "https://dev.azure.com/example",
        "repo": repo,
        "filter_revision": revision,
        "outcome": "complete",
        "pages": 1,
        "max_pages": 20,
        "max_pulls": 200,
        "error": "",
        "retry_after_seconds": None,
        "pulls": [],
    }))
    sys.exit(0)

sys.exit(2)
''',
        encoding="utf-8",
    )
    return script, log


def test_watch_service_adopt_qualifies_ado_population_filter_and_warms_cache(
    tmp_path: Path, monkeypatch: Any,
) -> None:
    from agent_pull_requests import watch_local

    class _StubIngress:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def run(self, stop: asyncio.Event) -> None:
            await stop.wait()

        async def close(self, *, timeout: float = 5.0) -> None:
            _ = timeout

        def status(self) -> dict[str, Any]:
            return {"connected": False}

    monkeypatch.setattr(watch_local, "LocalIngress", _StubIngress)
    script, log = _make_native_script(tmp_path)
    now = 1_797_418_800
    store = ReplayStore(
        tmp_path / "store",
        "ns-ado-svc",
        clock=lambda: float(now),
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
    )
    store.provision()
    identity = RepositoryIdentity("ns-ado-svc", "azure-devops", ENDPOINT, "ado-reader", REPO)
    expr = Expression.parse({
        "protocol": FILTER_PROTOCOL,
        "where": {
            "all": [
                {"repo": [REPO]},
                {
                    "any": [
                        {"assigned": {"users": [USER_A]}},
                        {"assigned": {"groups": [GROUP_A]}},
                    ]
                },
            ]
        },
    })
    prefix = (sys.executable, "-I", str(script), str(log))
    obs = NativeObservationBinding(
        identity.key,
        identity.repo,
        sys.executable,
        prefix,
        (sys.executable, "-I", "cred"),
        identity,
        str(tmp_path / "native.yaml"),
        population_filter=expr,
    )
    binding = WatchScopeBinding(
        "reader", "ado-target", ConsumerScope("consumer-1", identity.key, identity.repo),
    )

    service = WatchService(
        store,
        fleet=None,
        gateway=None,
        slot=None,
        bindings=(binding,),
        observations=(obs,),
        gateway_origin=None,
        access_token_callback=None,
        proof_key=None,
        authority=lambda: now + 300,
        checkpoint=lambda: None,
        local_socket=tmp_path / "local.sock",
        local_peers=((1000, "reader"),),
    )

    async def _idle_observe() -> None:
        await service._stop.wait()

    monkeypatch.setattr(service, "_observe", _idle_observe)

    async def _run() -> dict[str, Any]:
        service._lease.acquire()
        try:
            await service._adopt(stop=None)
            return service.observer.cycle(expires_at=now + 300)
        finally:
            await service.close(timeout=5.0)

    cycle_result = asyncio.run(_run())
    assert cycle_result["status"] == "observed"
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    # _adopt() ran population --contract + inventory --contract once and warmed the cache;
    # the subsequent observer.cycle() ran ONLY population (zero redundant --contract calls!).
    contract_calls = [c for c in calls if "--contract" in c]
    pop_calls = [c for c in calls if c[:2] == ["pr-watch", "population"] and "--contract" not in c]
    assert len(contract_calls) == 2
    assert contract_calls[0][:3] == ["pr-watch", "population", "--contract"]
    assert contract_calls[1][:3] == ["pr-watch", "inventory", "--contract"]
    assert len(pop_calls) == 1


def _make_controlled_native_script(tmp_path: Path) -> tuple[Path, Path, Path]:
    script = tmp_path / "native_ado_restart.py"
    log = tmp_path / "restart_calls.jsonl"
    control = tmp_path / "restart_control.json"
    control.write_text("{}", encoding="utf-8")
    script.write_text(
        '''
import hashlib, json, sys
from pathlib import Path
log, control = map(Path, sys.argv[1:3])
args = sys.argv[3:]
settings = json.loads(control.read_text(encoding="utf-8"))
with log.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(args) + "\\n")

if args[:3] == ["pr-watch", "population", "--contract"]:
    support = {
        "protocol": "agent-pull-requests.filters/v1",
        "fields": ["repo", "from", "assigned", "age", "tags", "publication"],
        "groups": ["assigned"],
        "age_fields": ["created"],
        "assigned_groups_semantics": "native-container-ids/v1",
        "acquisition": {
            "protocol": "agent-pull-requests.filter-acquisition/v2",
            "user_ids": "uuid-lowercase",
            "group_ids": "uuid-lowercase",
            "query_fields": {"from": "creatorId", "assigned": "reviewerId"},
            "query_group_fields": {"assigned": "reviewerId"},
            "max_query_branches": 20,
        },
    }
    print(json.dumps({
        "protocol": "agent-worktrees.pr-population/v1",
        "filter_protocol": "agent-pull-requests.filters/v1",
        "result_versions": [1, 2, 3],
        "providers": {"azure-devops": support},
        "providers_v3": {"azure-devops": support},
        "credential": "observe/per-request",
        "effects": "read-only",
        "max_pages": 20,
        "max_pulls": 1000,
        "max_requests": 64,
        "max_seconds": 60,
        "max_capture_bytes": 1048584,
        "max_json_bytes": 1048576,
        "query_rotation": "offset/v1",
    }))
    sys.exit(0)

if args[:3] == ["pr-watch", "inventory", "--contract"]:
    print(json.dumps({
        "protocol": "agent-worktrees.pr-inventory/v1",
        "providers": ["github", "gitea"],
        "credential": "observe/per-request",
        "effects": "none",
        "snapshot_request_budget": 16,
        "snapshot_capture_bytes": 1048584,
        "snapshot_explicit_binding": {
            "version": 1,
            "scope": "selected-file",
            "local_checkout": "not-required",
            "providers": ["github", "gitea", "azure-devops"],
        },
    }))
    sys.exit(0)

if args[:2] == ["pr-watch", "population"]:
    repo = args[2]
    filter_path = Path(args[args.index("--filter-file") + 1])
    revision = hashlib.sha256(filter_path.read_bytes()).hexdigest()
    ver = int(args[args.index("--result-version") + 1])
    print(json.dumps({
        "schema": "agent-worktrees.pr-population",
        "version": ver,
        "provider": "azure-devops",
        "api_base": "https://dev.azure.com/example",
        "repo": repo,
        "filter_revision": revision,
        "outcome": settings.get("outcome", "complete"),
        "pages": 1,
        "max_pages": 20,
        "max_pulls": 200,
        "error": settings.get("error", ""),
        "retry_after_seconds": None,
        "pulls": settings.get("pulls", []),
    }))
    sys.exit(0)

if args[:2] == ["pr-watch", "snapshot"]:
    repo = args[2]
    number = int(args[3])
    print(json.dumps({
        "schema": "agent-worktrees.pr-snapshot",
        "version": 1,
        "provider": "azure-devops",
        "api_base": "https://dev.azure.com/example",
        "repo": repo,
        "pr": number,
        "pr_state": "open",
        "merged": False,
        "head_sha": f"{number:040x}",
        "base_ref": "main",
        "base_sha": "b" * 40,
        "mergeable": True,
        "checks_state": "success",
        "checks_complete": True,
        "title": f"PR {number}",
        "draft": False,
        "author": "44444444-4444-4444-4444-444444444444",
        "reviews": [],
        "reviews_complete": True,
        "check_failures": [],
        "updated_at": "2026-12-16T10:00:00Z",
    }))
    sys.exit(0)

sys.exit(2)
''',
        encoding="utf-8",
    )
    return script, log, control


def _pull_fact(number: int, user: str) -> dict[str, Any]:
    return {
        "number": number,
        "facts": {
            "repo": REPO,
            "from": [AUTHOR],
            "assigned": [user],
            "assigned_groups": [],
            "created_at": 100,
            "activity_at": None,
            "tags": None,
            "publication": "published",
        },
        "match": "match",
    }


def _filter_expr(user: str) -> Expression:
    return Expression.parse({
        "protocol": FILTER_PROTOCOL,
        "where": {
            "all": [
                {"repo": [REPO]},
                {
                    "any": [
                        {"assigned": {"users": [user]}},
                        {"assigned": {"groups": [GROUP_A]}},
                    ]
                },
            ]
        },
    })


async def _local_call(
    service: WatchService,
    identity: RepositoryIdentity,
    operation: str,
    payload: dict[str, Any],
    *,
    expires_at: int,
) -> dict[str, Any]:
    body = {
        "protocol": REPOSITORY_PROTOCOL,
        "namespace": identity.namespace,
        "repository_key": identity.key,
        "request": payload,
    }
    request = LocalServiceRequest(
        LocalCallerContext(identity.namespace, "reader", expires_at),
        "POST",
        f"/v1/repositories/ado-target/{operation}",
        (("content-type", "application/json"),),
        json.dumps(body).encode("utf-8"),
    )
    resp = await service.gateway.handle_local(request)
    assert isinstance(resp, BoundedServiceResponse)
    assert resp.status == 200, resp.body.decode("utf-8")
    return cast(dict[str, Any], json.loads(resp.body.decode("utf-8")))


def test_watch_service_restart_invalidates_stale_population_filter_before_ingress(
    tmp_path: Path, monkeypatch: Any,
) -> None:
    from agent_pull_requests import watch_local

    class _StubIngress:
        def __init__(self, **_kwargs: Any) -> None:
            self.connected = asyncio.Event()

        async def run(self, stop: asyncio.Event) -> None:
            self.connected.set()
            await stop.wait()

        async def close(self, *, timeout: float = 5.0) -> None:
            _ = timeout

        def status(self) -> dict[str, Any]:
            return {"connected": self.connected.is_set()}

    monkeypatch.setattr(watch_local, "LocalIngress", _StubIngress)
    script, log, control = _make_controlled_native_script(tmp_path)
    store_root = tmp_path / "store"
    now = [1_797_418_800]
    identity = RepositoryIdentity("ns-ado-restart", "azure-devops", ENDPOINT, "ado-reader", REPO)
    expr_a = _filter_expr(USER_A)
    expr_b = _filter_expr(USER_B)
    assert expr_a.revision != expr_b.revision

    def make_service(expr: Expression, *, provision: bool = False) -> WatchService:
        store = ReplayStore(
            store_root,
            "ns-ado-restart",
            clock=lambda: float(now[0]),
            repository_cache=True,
            repository_continuing=True,
            repository_activity=True,
        )
        if provision:
            store.provision()
        prefix = (sys.executable, "-I", str(script), str(log), str(control))
        obs = NativeObservationBinding(
            identity.key,
            identity.repo,
            sys.executable,
            prefix,
            (sys.executable, "-I", "cred"),
            identity,
            str(tmp_path / "native.yaml"),
            population_filter=expr,
        )
        binding = WatchScopeBinding(
            "reader", "ado-target", ConsumerScope("consumer-1", identity.key, identity.repo),
        )
        return WatchService(
            store,
            fleet=None,
            gateway=None,
            slot=None,
            bindings=(binding,),
            observations=(obs,),
            gateway_origin=None,
            access_token_callback=None,
            proof_key=None,
            authority=lambda: now[0] + 300,
            checkpoint=lambda: None,
            local_socket=tmp_path / "local.sock",
            local_peers=((1000, "reader"),),
            interval=60.0,
        )

    async def _scenario() -> None:
        # Step 1: Persist complete inventory coverage under filter revision A with active member PR #10.
        control.write_text(
            json.dumps({"outcome": "complete", "pulls": [_pull_fact(10, USER_A)]}),
            encoding="utf-8",
        )
        service1 = make_service(expr_a, provision=True)

        async def _idle_observe() -> None:
            await service1._stop.wait()

        monkeypatch.setattr(service1, "_observe", _idle_observe)
        await service1.start()
        try:
            cycle_a = service1.observer.cycle(expires_at=now[0] + 300)
            assert cycle_a["status"] == "observed"
            audit_before = await _local_call(
                service1, identity, "audit", {"number": 10}, expires_at=now[0] + 300,
            )
            assert audit_before["result"]["inventory"]["outcome"] == "complete"
            assert audit_before["result"]["inventory"]["filter_revision"] == expr_a.revision
            assert audit_before["result"]["pull"]["member"] is True
            actions_before = await _local_call(
                service1, identity, "next-actions", {"reviewer": USER_A}, expires_at=now[0] + 300,
            )
            assert [item["pr"] for item in actions_before["result"]["next_actions"]] == [10]
        finally:
            await service1.close(timeout=5.0)

        # Step 2: Restart with changed filter revision B while delaying observation.
        now[0] += 30
        control.write_text(
            json.dumps({"outcome": "complete", "pulls": [_pull_fact(20, USER_B)]}),
            encoding="utf-8",
        )
        service2 = make_service(expr_b, provision=False)
        release_observe = asyncio.Event()
        cycle_started = asyncio.Event()
        cycle_done = asyncio.Event()
        orig_observe = service2._observe

        async def _delayed_observe() -> None:
            await release_observe.wait()
            if service2._stop.is_set():
                return
            cycle_started.set()
            orig_cycle = service2.observer.cycle

            def _wrapped_cycle(*, expires_at: int, checkpoint: Any = None) -> dict[str, Any]:
                res = orig_cycle(expires_at=expires_at, checkpoint=checkpoint)
                assert service2._loop is not None
                service2._loop.call_soon_threadsafe(cycle_done.set)
                return res

            monkeypatch.setattr(service2.observer, "cycle", _wrapped_cycle)
            await orig_observe()

        monkeypatch.setattr(service2, "_observe", _delayed_observe)
        await service2.start()
        try:
            # Ingress is live while observation is still delayed/blocked.
            await asyncio.wait_for(service2.connector.connected.wait(), timeout=2.0)
            assert not cycle_started.is_set()

            # Immediate ingress reads must already see invalidated coverage and no old members/actions.
            audit_after = await _local_call(
                service2, identity, "audit", {"number": 10}, expires_at=now[0] + 300,
            )
            inv_after = audit_after["result"]["inventory"]
            assert inv_after["outcome"] == "unavailable"
            assert inv_after["error"] == "filter_revision_changed"
            assert inv_after["last_complete_at"] is None
            assert inv_after["filter_revision"] == expr_b.revision
            assert audit_after["result"]["pull"]["member"] is False

            query_after = await _local_call(
                service2, identity, "query", {}, expires_at=now[0] + 300,
            )
            assert query_after["result"]["inventory"]["outcome"] == "unavailable"
            assert query_after["result"]["inventory"]["error"] == "filter_revision_changed"
            assert [p for p in query_after["result"]["pulls"] if p["member"]] == []

            actions_after = await _local_call(
                service2, identity, "next-actions", {"reviewer": USER_A}, expires_at=now[0] + 300,
            )
            assert actions_after["result"]["next_actions"] == []

            # Persisted state confirms PR #10 was cleared and marked reconcile_pending=True.
            state_inv = service2.store._review_transaction(
                lambda doc: doc["repository_cache"], expires_at=now[0] + 300,
            )
            pull_10 = next(
                p for p in state_inv["repositories"][0]["pulls"] if p["number"] == 10
            )
            assert pull_10["member"] is False
            assert pull_10["reconcile_pending"] is True

            # Step 3: Unblock observation and verify subsequent observer cycle is idempotent
            # and restores complete coverage for filter revision B with PR #20.
            release_observe.set()
            await asyncio.wait_for(cycle_done.wait(), timeout=5.0)
            query_b = await _local_call(
                service2, identity, "query", {}, expires_at=now[0] + 300,
            )
            assert query_b["result"]["inventory"]["outcome"] == "complete"
            assert query_b["result"]["inventory"]["filter_revision"] == expr_b.revision
            assert [p["number"] for p in query_b["result"]["pulls"] if p["member"]] == [20]
        finally:
            release_observe.set()
            await service2.close(timeout=5.0)

    asyncio.run(_scenario())
