"""Regression test proving WatchService._adopt() qualifies ADO population_filter bindings."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from pr_filters import PROTOCOL as FILTER_PROTOCOL, Expression

from agent_pull_requests.repository_contract import RepositoryIdentity
from agent_pull_requests.watch_gateway import WatchScopeBinding
from agent_pull_requests.watch_observer import NativeObservationBinding
from agent_pull_requests.watch_replay import ConsumerScope
from agent_pull_requests.watch_replay_store import ReplayStore
from agent_pull_requests.watch_service import WatchService

ENDPOINT = "https://dev.azure.com/example"
REPO = "Project/repository"
USER_A = "11111111-1111-1111-1111-111111111111"
GROUP_A = "33333333-3333-3333-3333-333333333333"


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
