"""Tests for ADO population_filter observation, cooldown propagation, and open-PR deselection."""

from __future__ import annotations

import copy
import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from pr_filters import PROTOCOL as FILTER_PROTOCOL, Expression

from agent_pull_requests import repository_reviewer
from agent_pull_requests.population_inventory_observer import (
    inventory as population_inventory,
    qualify as qualify_population_binding,
)
from agent_pull_requests.repository_contract import MAX_PULLS, RepositoryIdentity
from agent_pull_requests.repository_native import RepositoryNativeUnsupported
from agent_pull_requests.repository_projection import RepositoryProjection
from agent_pull_requests.review_workspace import _digest, build_generation
from agent_pull_requests.watch_contract import PRSnapshot
from agent_pull_requests.watch_observer import NativeObservationBinding, ReplayObserver
from agent_pull_requests.watch_provider import decode_snapshot
from agent_pull_requests.watch_replay_store import ReplayStore

ENDPOINT = "https://dev.azure.com/example"
REPO = "Project/repository"
USER_A = "11111111-1111-1111-1111-111111111111"
USER_B = "22222222-2222-2222-2222-222222222222"
GROUP_A = "33333333-3333-3333-3333-333333333333"
AUTHOR = "44444444-4444-4444-4444-444444444444"


def _ado_filter(*, user: str = USER_A, group: str = GROUP_A) -> Expression:
    return Expression.parse({
        "protocol": FILTER_PROTOCOL,
        "where": {
            "all": [
                {"repo": [REPO]},
                {
                    "any": [
                        {"assigned": {"users": [user]}},
                        {"assigned": {"groups": [group]}},
                    ]
                },
            ]
        },
    })


def _make_native_script(tmp_path: Path) -> tuple[Path, Path, Path]:
    script = tmp_path / "native_ado.py"
    log = tmp_path / "calls.jsonl"
    control = tmp_path / "control.json"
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
    providers_v3 = {
        "azure-devops": {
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
    }
    doc = {
        "protocol": "agent-worktrees.pr-population/v1",
        "filter_protocol": "agent-pull-requests.filters/v1",
        "result_versions": settings.get("result_versions", [1, 2, 3]),
        "providers": {"azure-devops": providers_v3["azure-devops"]},
        "providers_v3": settings.get("providers_v3", providers_v3),
        "credential": "observe/per-request",
        "effects": "read-only",
        "max_pages": 20,
        "max_pulls": 1000,
        "max_requests": 64,
        "max_seconds": 60,
        "max_capture_bytes": 1048584,
        "max_json_bytes": 1048576,
        "query_rotation": settings.get("query_rotation", "offset/v1"),
    }
    print(json.dumps(doc))
    sys.exit(0)

if args[:3] == ["pr-watch", "inventory", "--contract"]:
    doc = {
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
            "providers": settings.get("snapshot_providers", ["github", "gitea", "azure-devops"]),
        },
    }
    print(json.dumps(doc))
    sys.exit(0)

if args[:2] == ["pr-watch", "population"]:
    repo = args[2]
    filter_path = Path(args[args.index("--filter-file") + 1])
    revision = hashlib.sha256(filter_path.read_bytes()).hexdigest()
    ver = int(args[args.index("--result-version") + 1])
    pulls = settings.get("pulls", [])
    doc = {
        "schema": "agent-worktrees.pr-population",
        "version": ver,
        "provider": "azure-devops",
        "api_base": "https://dev.azure.com/example",
        "repo": repo,
        "filter_revision": revision,
        "outcome": settings.get("outcome", "complete"),
        "pages": settings.get("pages", 1),
        "max_pages": 20,
        "max_pulls": 200,
        "error": settings.get("error", ""),
        "retry_after_seconds": settings.get("retry_after_seconds"),
        "pulls": pulls,
    }
    print(json.dumps(doc))
    sys.exit(0)

if args[:2] == ["pr-watch", "snapshot"]:
    repo = args[2]
    number = int(args[3])
    scripted = settings.get("snapshot_sequence", {}).get(str(number))
    if isinstance(scripted, list) and scripted:
        counter_path = control.with_name(f"snap_counter_{number}.txt")
        idx = int(counter_path.read_text(encoding="utf-8")) if counter_path.exists() else 0
        counter_path.write_text(str(idx + 1), encoding="utf-8")
        step = scripted[min(idx, len(scripted) - 1)]
        if step.get("fail"):
            sys.exit(1)
        pr_state = step.get("pr_state", "open")
        merged = step.get("merged", False)
    else:
        pr_state = settings.get("pr_state", "open")
        merged = settings.get("merged", False)
    doc = {
        "schema": "agent-worktrees.pr-snapshot",
        "version": 1,
        "provider": "azure-devops",
        "api_base": "https://dev.azure.com/example",
        "repo": repo,
        "pr": number,
        "pr_state": pr_state,
        "merged": merged,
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
    }
    print(json.dumps(doc))
    sys.exit(0)

sys.exit(2)
''',
        encoding="utf-8",
    )
    return script, log, control


def _pull_fact(number: int, match: str) -> dict[str, Any]:
    return {
        "number": number,
        "facts": {
            "repo": REPO,
            "from": [AUTHOR],
            "assigned": [USER_A] if match == "match" else [],
            "assigned_groups": [],
            "created_at": 100,
            "activity_at": None,
            "tags": None,
            "publication": "published",
        },
        "match": match,
    }


def _binding(
    tmp_path: Path,
    script: Path,
    log: Path,
    control: Path,
    *,
    account: str = "ado-reader",
    expr: Expression | None = None,
) -> tuple[RepositoryIdentity, NativeObservationBinding]:
    identity = RepositoryIdentity("ns-ado", "azure-devops", ENDPOINT, account, REPO)
    prefix = (sys.executable, "-I", str(script), str(log), str(control))
    binding = NativeObservationBinding(
        identity.key,
        identity.repo,
        sys.executable,
        prefix,
        (sys.executable, "-I", "cred"),
        identity,
        str(tmp_path / "native.yaml"),
        population_filter=expr if expr is not None else _ado_filter(),
    )
    return identity, binding


def _snapshot(
    identity: RepositoryIdentity, number: int, *, pr_state: str = "open", merged: bool = False,
) -> PRSnapshot:
    return decode_snapshot(
        {
            "schema": "agent-worktrees.pr-snapshot",
            "version": 1,
            "provider": identity.provider,
            "api_base": identity.endpoint,
            "repo": identity.repo,
            "pr": number,
            "pr_state": pr_state,
            "merged": merged,
            "head_sha": f"{number:040x}",
            "base_ref": "main",
            "base_sha": "b" * 40,
            "mergeable": True,
            "checks_state": "success",
            "checks_complete": True,
            "title": f"PR {number}",
            "draft": False,
            "author": AUTHOR,
            "reviews": [],
            "reviews_complete": True,
            "updated_at": "2026-12-16T10:00:00Z",
        },
        identity.repo,
        number,
    )


def test_qualification_ordering_succeeds_for_ado_v3_and_fails_closed_without_v3(
    tmp_path: Path,
) -> None:
    script, log, control = _make_native_script(tmp_path)
    _identity, binding = _binding(tmp_path, script, log, control)

    # Succeeds even though inventory --contract providers is strictly ["github", "gitea"].
    qualify_population_binding(binding, checkpoint=lambda: None)
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert calls[0][:3] == ["pr-watch", "population", "--contract"]
    assert calls[1][:3] == ["pr-watch", "inventory", "--contract"]

    # Fails closed when result_versions omits 3 (never downgrades to v2).
    control.write_text(json.dumps({"result_versions": [1, 2]}), encoding="utf-8")
    with pytest.raises(RepositoryNativeUnsupported):
        qualify_population_binding(binding, checkpoint=lambda: None)

    # Fails closed when snapshot_explicit_binding omits azure-devops.
    control.write_text(json.dumps({"snapshot_providers": ["github", "gitea"]}), encoding="utf-8")
    with pytest.raises(RepositoryNativeUnsupported):
        qualify_population_binding(binding, checkpoint=lambda: None)


def test_query_rotation_cursor_match_inclusion_and_partial_scan_non_eviction(
    tmp_path: Path,
) -> None:
    script, log, control = _make_native_script(tmp_path)
    identity, binding = _binding(tmp_path, script, log, control)
    now = [1_797_418_800.0]
    store = ReplayStore(
        tmp_path / "store",
        "ns-ado",
        clock=lambda: now[0],
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
    )
    store.provision()
    observer = ReplayObserver(store, bindings=(binding,))

    # Cycle 1: complete scan with match + nonmatch; only matched PR #10 is admitted.
    control.write_text(
        json.dumps({"outcome": "complete", "pulls": [_pull_fact(10, "match"), _pull_fact(11, "nonmatch")]}),
        encoding="utf-8",
    )
    res1 = observer.cycle(expires_at=int(now[0]) + 120)
    assert res1["status"] == "observed"
    assert isinstance(observer.repositories, RepositoryProjection)
    assert observer.repositories.members(expires_at=int(now[0]) + 120) == frozenset({
        (identity.key, identity.repo, 10),
    })

    # Cycle 2: partial scan omits PR #10 and includes an "unknown" PR #12 + matched PR #13.
    # PR #10 MUST stay a member (partial scan never infers departure), and #12 ("unknown") MUST NOT enter!
    now[0] += 10
    control.write_text(
        json.dumps({
            "outcome": "partial",
            "error": "page_limit",
            "pages": 20,
            "pulls": [_pull_fact(12, "unknown"), _pull_fact(13, "match")],
        }),
        encoding="utf-8",
    )
    observer.cycle(expires_at=int(now[0]) + 120)
    members_after_partial = observer.repositories.members(expires_at=int(now[0]) + 120)
    assert members_after_partial == frozenset({
        (identity.key, identity.repo, 10),
        (identity.key, identity.repo, 13),
    })

    # Verify query_offset rotated 0 -> 1 across the two population calls.
    pop_calls = [
        json.loads(line)
        for line in log.read_text(encoding="utf-8").splitlines()
        if json.loads(line)[:2] == ["pr-watch", "population"] and "--contract" not in json.loads(line)
    ]
    offsets = [int(call[call.index("--query-offset") + 1]) for call in pop_calls]
    assert offsets == [0, 1]

    # Direct check: even if a buggy caller returns outcome="complete" with match="unknown",
    # population_inventory downgrades to partial and excludes the unknown pull.
    control.write_text(
        json.dumps({"outcome": "complete", "pulls": [_pull_fact(14, "unknown"), _pull_fact(15, "match")]}),
        encoding="utf-8",
    )
    inv = population_inventory(observer, binding, expires_at=int(now[0]) + 120, checkpoint=None)
    assert inv["outcome"] == "partial"
    assert inv["numbers"] == [15]


def test_ado_retry_after_cooldown_blocks_snapshot_and_refresh_hint_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    script, log, control = _make_native_script(tmp_path)
    identity, binding = _binding(tmp_path, script, log, control, account="ado-account-a")
    other_id, other_binding = _binding(tmp_path, script, log, control, account="ado-account-b")
    now = [1_797_418_800.0]
    mono = [1000.0]
    monkeypatch.setattr("agent_pull_requests.watch_observer.time.monotonic", lambda: mono[0])

    store = ReplayStore(
        tmp_path / "store",
        "ns-ado",
        clock=lambda: now[0],
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
    )
    store.provision()
    observer = ReplayObserver(store, bindings=(binding, other_binding))

    # Cycle 1: HTTP-200 population returns PR #42 WITH Retry-After=90s.
    # Queue a refresh-hint for PR #42 as well — neither periodic nor hinted ADO snapshot may fire!
    control.write_text(
        json.dumps({
            "outcome": "complete",
            "retry_after_seconds": 90,
            "pulls": [_pull_fact(42, "match")],
        }),
        encoding="utf-8",
    )
    observer.enqueue_refresh_hint(identity.key, 42)
    observer.cycle(expires_at=int(now[0]) + 120)

    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    snap_calls_c1 = [c for c in calls if c[:2] == ["pr-watch", "snapshot"]]
    # Account A (cooled down by its own population call) must have ZERO snapshot calls!
    assert len(snap_calls_c1) == 0
    assert observer.has_pending_refresh_hints() is True
    assert observer.last_cycle_needs_hint_followup is False

    # Cycle 2 (still inside 90s cooldown): account-a skips both population AND snapshot;
    # once account-b's cooldown is cleared separately, only account-b runs.
    mono[0] += 30.0
    now[0] += 30.0
    # Clear only account-b's cooldown bucket to verify per-(provider, endpoint, account) scoping.
    observer._ado_cooldown_not_before.pop(observer._ado_cooldown_bucket(other_id), None)
    control.write_text(
        json.dumps({"outcome": "complete", "retry_after_seconds": None, "pulls": [_pull_fact(42, "match")]}),
        encoding="utf-8",
    )
    observer.cycle(expires_at=int(now[0]) + 120)
    calls2 = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    snap_calls_c2 = [c for c in calls2 if c[:2] == ["pr-watch", "snapshot"]]
    # Exactly 1 snapshot (for account-b); account-a is still cooled down so its hint stays pending.
    assert len(snap_calls_c2) == 1
    assert observer.has_pending_refresh_hints() is True

    # Cycle 3 (past 90s cooldown): account-a runs population + snapshot and clears its hint.
    mono[0] += 70.0
    now[0] += 70.0
    observer.cycle(expires_at=int(now[0]) + 120)
    assert observer.has_pending_refresh_hints() is False
    assert observer.last_cycle_hints_completed == 1


def test_open_pr_deselection_skips_reviewer_actions_and_refresh_hint_never_restores_membership(
    tmp_path: Path,
) -> None:
    script, log, control = _make_native_script(tmp_path)
    identity, binding = _binding(tmp_path, script, log, control)
    now = [1_797_418_800.0]
    store = ReplayStore(
        tmp_path / "store",
        "ns-ado",
        clock=lambda: now[0],
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
    )
    store.provision()
    observer = ReplayObserver(store, bindings=(binding,))

    # Cycle 1: PR #77 matches filter -> member=True, reviewer_actions emits initial_verdict.
    control.write_text(
        json.dumps({"outcome": "complete", "pulls": [_pull_fact(77, "match")]}),
        encoding="utf-8",
    )
    observer.cycle(expires_at=int(now[0]) + 120)
    state = store._review_transaction(lambda d: d["repository_cache"], expires_at=int(now[0]) + 120)
    _proj1, actions1 = repository_reviewer.projection(
        state, identity, "consumer-1", reviewer=USER_A, now=int(now[0]) + 5,
    )
    assert [a["pr"] for a in actions1] == [77]

    # Cycle 2: PR #77 is reassigned away while STILL OPEN -> complete filtered scan omits it.
    now[0] += 20
    control.write_text(
        json.dumps({"outcome": "complete", "pulls": [], "pr_state": "open"}),
        encoding="utf-8",
    )
    observer.cycle(expires_at=int(now[0]) + 120)
    state2 = store._review_transaction(lambda d: d["repository_cache"], expires_at=int(now[0]) + 120)
    _proj2, actions2 = repository_reviewer.projection(
        state2, identity, "consumer-1", reviewer=USER_A, now=int(now[0]) + 5,
    )
    assert actions2 == []
    pull77 = state2["repositories"][0]["pulls"][0]
    assert pull77["member"] is False and pull77["facts"]["pr_state"] == "open"

    # Cycle 3: refresh-hint on retained nonmember #77 refreshes facts WITHOUT restoring member=True!
    now[0] += 20
    observer.enqueue_refresh_hint(identity.key, 77)
    observer.cycle(expires_at=int(now[0]) + 120)
    assert observer.last_cycle_hints_completed == 1
    state3 = store._review_transaction(lambda d: d["repository_cache"], expires_at=int(now[0]) + 120)
    _proj3, actions3 = repository_reviewer.projection(
        state3, identity, "consumer-1", reviewer=USER_A, now=int(now[0]) + 5,
    )
    assert actions3 == []
    pull77_after = state3["repositories"][0]["pulls"][0]
    assert pull77_after["member"] is False


def test_open_nonmember_churn_does_not_exhaust_400_row_cap_and_protects_active_reviews(
    tmp_path: Path,
) -> None:
    now = [int(time.time())]
    store = ReplayStore(
        tmp_path / "store",
        "ns-ado",
        clock=lambda: float(now[0]),
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
    )
    store.provision()
    identity = RepositoryIdentity("ns-ado", "azure-devops", ENDPOINT, "ado-reader", REPO)
    projection = RepositoryProjection(
        store, (identity,), filtered_inventory_keys=(identity.key,),
    )

    # Admit an active (unsettled) review operation holding PR #1 so eviction must protect it!
    root = Path(__file__).resolve().parents[3]
    evidence = json.loads(
        (root / "plugins" / "agent-pull-requests" / "docs" / "review-evidence.example.json")
        .read_text(encoding="utf-8")
    )
    evidence["sections"]["pull_request"]["data"]["pullRequestId"] = 1
    evidence["scope"]["endpoint"] = ENDPOINT
    evidence["scope"]["number"] = 1
    evidence["sections"]["discussions"] = {
        "observed_from": "2026-10-30T00:00:03Z",
        "observed_to": "2026-10-30T00:00:04Z",
        "data": [],
        "complete": True,
        "errors": [],
    }
    evidence["sections"]["changes"]["data"] = []
    generation = build_generation(evidence)["generation"]
    scope = generation["scope"]
    source: dict[str, Any] = {
        "schema": "agent-pull-requests.local-source",
        "version": 1,
        "scope": copy.deepcopy(scope),
        "revision": copy.deepcopy(generation["revision"]),
        "complete": True,
        "errors": [],
        "files": [],
        "workspace_id": "synthetic-source",
    }
    source["id"] = _digest(source)
    store.admit_review(
        {
            "schema": "agent-pull-requests.review-intent",
            "version": 1,
            "operation_id": "active-op-pr-1",
            "scope": copy.deepcopy(scope),
            "generation_id": generation["id"],
            "source_id": source["id"],
            "revision": {k: generation["revision"][k] for k in ("head_sha", "common_sha", "iteration")},
            "actions": [{"id": "v1", "kind": "verdict", "verdict": "APPROVED"}],
        },
        expires_at=now[0] + 600,
    )

    cap = MAX_PULLS * 2
    # Batch 1: 200 open PRs (#1..#200).
    batch1 = list(range(1, MAX_PULLS + 1))
    projection.apply(
        {identity.key: {"outcome": "complete", "numbers": batch1, "pages": 1, "error": ""}},
        {(identity.key, identity.repo, n): _snapshot(identity, n) for n in batch1},
        expires_at=now[0] + 600,
    )
    # Batch 2: 200 new open PRs (#201..#400); batch1 departs while STILL OPEN (deselected!).
    now[0] += 10
    batch2 = list(range(MAX_PULLS + 1, cap + 1))
    projection.apply(
        {identity.key: {"outcome": "complete", "numbers": batch2, "pages": 1, "error": ""}},
        {(identity.key, identity.repo, n): _snapshot(identity, n) for n in batch2},
        expires_at=now[0] + 600,
    )
    # Batch 3: 50 more open PRs (#401..#450) — must NOT raise RepositoryBackpressure!
    # Oldest deselected nonmembers (#2..#51) are evicted, while PR #1 (held by active review!) is protected!
    now[0] += 10
    batch3 = list(range(cap + 1, cap + 51))
    projection.apply(
        {
            identity.key: {
                "outcome": "complete",
                "numbers": [*batch2[50:], *batch3],
                "pages": 1,
                "error": "",
            }
        },
        {(identity.key, identity.repo, n): _snapshot(identity, n) for n in batch3},
        expires_at=now[0] + 600,
    )
    # PR #1 protected; PR #2 evicted; PR #450 admitted.
    assert [p["number"] for p in projection.query(identity.key, number=1, expires_at=now[0] + 600)["pulls"]] == [1]
    assert projection.query(identity.key, number=2, expires_at=now[0] + 600)["pulls"] == []
    assert [p["number"] for p in projection.query(identity.key, number=450, expires_at=now[0] + 600)["pulls"]] == [450]
    # Before post-departure reconciliation, deselected PR #100 is still eligible once;
    # after one post-departure open snapshot succeeds, plans() stops polling #100
    # while keeping active-review PR #1 eligible.
    planned_before = projection.plans(
        {identity.key: {"outcome": "complete", "numbers": [*batch2[50:], *batch3]}},
        expires_at=now[0] + 600,
    )
    assert (identity.key, identity.repo, 1) in planned_before
    assert (identity.key, identity.repo, 100) in planned_before
    now[0] += 5
    projection.apply(
        {},
        {(identity.key, identity.repo, 100): _snapshot(identity, 100, pr_state="open")},
        expires_at=now[0] + 600,
    )
    planned = projection.plans(
        {identity.key: {"outcome": "complete", "numbers": [*batch2[50:], *batch3]}},
        expires_at=now[0] + 600,
    )
    assert (identity.key, identity.repo, 1) in planned
    assert (identity.key, identity.repo, 100) not in planned


def test_complete_scan_after_two_partial_scans_fills_400_rows_evicts_before_admitting(
    tmp_path: Path,
) -> None:
    now = [int(time.time())]
    store = ReplayStore(
        tmp_path / "store-partial-to-complete",
        "ns-ado",
        clock=lambda: float(now[0]),
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
    )
    store.provision()
    identity = RepositoryIdentity("ns-ado", "azure-devops", ENDPOINT, "ado-reader", REPO)
    expr = _ado_filter()
    projection = RepositoryProjection(
        store,
        (identity,),
        filtered_inventory_revisions={identity.key: expr.revision},
    )

    # Protect PR #1 via an active review operation.
    root = Path(__file__).resolve().parents[3]
    evidence = json.loads(
        (root / "plugins" / "agent-pull-requests" / "docs" / "review-evidence.example.json")
        .read_text(encoding="utf-8")
    )
    evidence["sections"]["pull_request"]["data"]["pullRequestId"] = 1
    evidence["scope"]["endpoint"] = ENDPOINT
    evidence["scope"]["number"] = 1
    evidence["sections"]["discussions"] = {
        "observed_from": "2026-10-30T00:00:03Z",
        "observed_to": "2026-10-30T00:00:04Z",
        "data": [],
        "complete": True,
        "errors": [],
    }
    evidence["sections"]["changes"]["data"] = []
    generation = build_generation(evidence)["generation"]
    scope = generation["scope"]
    source: dict[str, Any] = {
        "schema": "agent-pull-requests.local-source",
        "version": 1,
        "scope": copy.deepcopy(scope),
        "revision": copy.deepcopy(generation["revision"]),
        "complete": True,
        "errors": [],
        "files": [],
        "workspace_id": "synthetic-source",
    }
    source["id"] = _digest(source)
    store.admit_review(
        {
            "schema": "agent-pull-requests.review-intent",
            "version": 1,
            "operation_id": "active-op-pr-1-partial",
            "scope": copy.deepcopy(scope),
            "generation_id": generation["id"],
            "source_id": source["id"],
            "revision": {k: generation["revision"][k] for k in ("head_sha", "common_sha", "iteration")},
            "actions": [{"id": "v1", "kind": "verdict", "verdict": "APPROVED"}],
        },
        expires_at=now[0] + 600,
    )

    cap = MAX_PULLS * 2
    # Two partial scans fill all 400 rows with member=True!
    batch1 = list(range(1, MAX_PULLS + 1))
    projection.apply(
        {
            identity.key: {
                "outcome": "partial",
                "numbers": batch1,
                "pages": 20,
                "error": "page_limit",
                "filter_revision": expr.revision,
            }
        },
        {(identity.key, identity.repo, n): _snapshot(identity, n) for n in batch1},
        expires_at=now[0] + 600,
    )
    now[0] += 10
    batch2 = list(range(MAX_PULLS + 1, cap + 1))
    projection.apply(
        {
            identity.key: {
                "outcome": "partial",
                "numbers": batch2,
                "pages": 20,
                "error": "page_limit",
                "filter_revision": expr.revision,
            }
        },
        {(identity.key, identity.repo, n): _snapshot(identity, n) for n in batch2},
        expires_at=now[0] + 600,
    )
    assert len(projection.members(expires_at=now[0] + 600)) == cap

    # Subsequent complete scan drops all 400 old members and admits #401, #402 cleanly!
    now[0] += 10
    projection.apply(
        {
            identity.key: {
                "outcome": "complete",
                "numbers": [cap + 1, cap + 2],
                "pages": 1,
                "error": "",
                "filter_revision": expr.revision,
            }
        },
        {
            (identity.key, identity.repo, cap + 1): _snapshot(identity, cap + 1),
            (identity.key, identity.repo, cap + 2): _snapshot(identity, cap + 2),
        },
        expires_at=now[0] + 600,
    )
    assert projection.members(expires_at=now[0] + 600) == frozenset({
        (identity.key, identity.repo, cap + 1),
        (identity.key, identity.repo, cap + 2),
    })
    # Active-review PR #1 was protected while unprotected #2 and #3 were evicted.
    assert [p["number"] for p in projection.query(identity.key, number=1, expires_at=now[0] + 600)["pulls"]] == [1]
    assert projection.query(identity.key, number=2, expires_at=now[0] + 600)["pulls"] == []
    assert projection.query(identity.key, number=3, expires_at=now[0] + 600)["pulls"] == []


def test_filter_revision_change_and_reload_invalidates_stale_complete_coverage(
    tmp_path: Path,
) -> None:
    from agent_pull_requests.repository_audit import audit as repository_audit

    script, log, control = _make_native_script(tmp_path)
    expr_a = _ado_filter(user=USER_A, group=GROUP_A)
    expr_b = _ado_filter(user=USER_B, group=GROUP_A)
    assert expr_a.revision != expr_b.revision

    identity, binding_a = _binding(tmp_path, script, log, control, expr=expr_a)
    now = [1_797_418_800.0]
    store_root = tmp_path / "store-rev"
    store1 = ReplayStore(
        store_root,
        "ns-ado",
        clock=lambda: now[0],
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
    )
    store1.provision()
    observer1 = ReplayObserver(store1, bindings=(binding_a,))

    # Run complete cycle under filter revision A -> PR #10 is active member with filter_revision=rev_A.
    control.write_text(
        json.dumps({"outcome": "complete", "pulls": [_pull_fact(10, "match")]}),
        encoding="utf-8",
    )
    observer1.cycle(expires_at=int(now[0]) + 120)
    state_a = store1._review_transaction(lambda d: d["repository_cache"], expires_at=int(now[0]) + 120)
    audit_a = repository_audit(
        state_a, identity, "consumer-1", now=int(now[0]) + 5, number=10, activity=True,
    )
    assert audit_a["inventory"]["outcome"] == "complete"
    assert audit_a["inventory"]["filter_revision"] == expr_a.revision
    assert audit_a["inventory"]["last_complete_at"] is not None
    assert audit_a["pull"]["member"] is True

    # Reload ReplayStore with edited filter revision B.
    now[0] += 30
    store2 = ReplayStore(
        store_root,
        "ns-ado",
        clock=lambda: now[0],
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
    )
    _, binding_b = _binding(tmp_path, script, log, control, expr=expr_b)
    observer2 = ReplayObserver(store2, bindings=(binding_b,))
    assert isinstance(observer2.repositories, RepositoryProjection)

    # First, reconcile_filter_revisions invalidates stale rev-A complete coverage & members!
    assert observer2.repositories.reconcile_filter_revisions(expires_at=int(now[0]) + 120) is True
    state_inv = store2._review_transaction(lambda d: d["repository_cache"], expires_at=int(now[0]) + 120)
    inv_doc = state_inv["repositories"][0]["inventory"]
    assert inv_doc["outcome"] == "unavailable"
    assert inv_doc["error"] == "filter_revision_changed"
    assert inv_doc["last_complete_at"] is None
    assert inv_doc["filter_revision"] == expr_b.revision
    assert observer2.repositories.members(expires_at=int(now[0]) + 120) == frozenset()
    _proj_inv, actions_inv = repository_reviewer.projection(
        state_inv, identity, "consumer-1", reviewer=USER_B, now=int(now[0]) + 5,
    )
    assert actions_inv == []

    # A partial scan for rev B does NOT restore complete coverage or stale PR #10!
    now[0] += 15
    control.write_text(
        json.dumps({"outcome": "partial", "error": "page_limit", "pages": 20, "pulls": []}),
        encoding="utf-8",
    )
    observer2.cycle(expires_at=int(now[0]) + 120)
    state_part = store2._review_transaction(lambda d: d["repository_cache"], expires_at=int(now[0]) + 120)
    assert state_part["repositories"][0]["inventory"]["outcome"] == "partial"
    assert state_part["repositories"][0]["inventory"]["last_complete_at"] is None
    assert state_part["repositories"][0]["inventory"]["filter_revision"] == expr_b.revision
    assert observer2.repositories.members(expires_at=int(now[0]) + 120) == frozenset()

    # Once a fresh complete scan for rev B commits with PR #20, complete coverage is restored.
    now[0] += 15
    control.write_text(
        json.dumps({"outcome": "complete", "pulls": [_pull_fact(20, "match")]}),
        encoding="utf-8",
    )
    observer2.cycle(expires_at=int(now[0]) + 120)
    state_b = store2._review_transaction(lambda d: d["repository_cache"], expires_at=int(now[0]) + 120)
    inv_b = state_b["repositories"][0]["inventory"]
    assert inv_b["outcome"] == "complete"
    assert inv_b["error"] == ""
    assert inv_b["last_complete_at"] is not None
    assert inv_b["filter_revision"] == expr_b.revision
    assert observer2.repositories.members(expires_at=int(now[0]) + 120) == frozenset({
        (identity.key, identity.repo, 20),
    })


def test_filtered_reentry_unconfirmed_nonmember_is_evicted_at_capacity(tmp_path: Path) -> None:
    now = [int(time.time())]
    store = ReplayStore(
        tmp_path / "store-reentry",
        "ns-ado",
        clock=lambda: float(now[0]),
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
    )
    store.provision()
    identity = RepositoryIdentity("ns-ado", "azure-devops", ENDPOINT, "ado-reader", REPO)
    expr = _ado_filter()
    projection = RepositoryProjection(
        store, (identity,), filtered_inventory_revisions={identity.key: expr.revision},
    )
    cap = MAX_PULLS * 2
    batch1 = list(range(1, MAX_PULLS + 1))
    projection.apply(
        {
            identity.key: {
                "outcome": "complete", "numbers": batch1, "pages": 1, "error": "",
                "filter_revision": expr.revision,
            }
        },
        {(identity.key, identity.repo, n): _snapshot(identity, n) for n in batch1},
        expires_at=now[0] + 600,
    )
    # Depart batch1, then re-enter PR #1 with a failed snapshot (leaving selection_reentry_unconfirmed),
    # then depart PR #1 again on a complete scan while filling all 400 rows.
    now[0] += 10
    batch2 = list(range(MAX_PULLS + 1, cap + 1))
    projection.apply(
        {
            identity.key: {
                "outcome": "complete", "numbers": batch2, "pages": 1, "error": "",
                "filter_revision": expr.revision,
            }
        },
        {(identity.key, identity.repo, n): _snapshot(identity, n) for n in batch2},
        expires_at=now[0] + 600,
    )
    now[0] += 10
    projection.apply(
        {
            identity.key: {
                "outcome": "complete", "numbers": [1, *batch2[1:]], "pages": 1, "error": "",
                "filter_revision": expr.revision,
            }
        },
        {(identity.key, identity.repo, 1): None},
        expires_at=now[0] + 600,
    )
    now[0] += 10
    projection.apply(
        {
            identity.key: {
                "outcome": "complete", "numbers": batch2, "pages": 1, "error": "",
                "filter_revision": expr.revision,
            }
        },
        {},
        expires_at=now[0] + 600,
    )
    pull1 = projection.query(identity.key, number=1, expires_at=now[0] + 600)["pulls"][0]
    assert pull1["member"] is False and pull1["error"] == "selection_reentry_unconfirmed"

    # Evict 200 deselected PRs including PR #1 (selection_reentry_unconfirmed non-member) by admitting 200 new PRs.
    now[0] += 10
    batch3 = list(range(cap + 1, cap + MAX_PULLS + 1))
    projection.apply(
        {
            identity.key: {
                "outcome": "complete", "numbers": batch3, "pages": 1, "error": "",
                "filter_revision": expr.revision,
            }
        },
        {(identity.key, identity.repo, n): _snapshot(identity, n) for n in batch3},
        expires_at=now[0] + 600,
    )
    assert projection.query(identity.key, number=1, expires_at=now[0] + 600)["pulls"] == []
    assert [p["number"] for p in projection.query(identity.key, number=cap + 1, expires_at=now[0] + 600)["pulls"]] == [cap + 1]


def test_reconcile_filter_revisions_skips_disk_write_when_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import watch_replay_store

    now = [int(time.time())]
    store = ReplayStore(
        tmp_path / "store-writes",
        "ns-ado",
        clock=lambda: float(now[0]),
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
    )
    store.provision()
    identity = RepositoryIdentity("ns-ado", "azure-devops", ENDPOINT, "ado-reader", REPO)
    expr_a = _ado_filter(user=USER_A, group=GROUP_A)
    expr_b = _ado_filter(user=USER_B, group=GROUP_A)
    proj_a = RepositoryProjection(
        store, (identity,), filtered_inventory_revisions={identity.key: expr_a.revision},
    )
    proj_a.apply(
        {
            identity.key: {
                "outcome": "complete", "numbers": [10], "pages": 1, "error": "",
                "filter_revision": expr_a.revision,
            }
        },
        {(identity.key, identity.repo, 10): _snapshot(identity, 10)},
        expires_at=now[0] + 600,
    )

    writes = 0
    orig_write = watch_replay_store._atomic_write_json

    def counting_write(*args: Any, **kwargs: Any) -> Any:
        nonlocal writes
        writes += 1
        return orig_write(*args, **kwargs)

    monkeypatch.setattr(watch_replay_store, "_atomic_write_json", counting_write)

    # Steady-state poll with unchanged filter_revision -> 0 disk writes!
    assert proj_a.reconcile_filter_revisions(expires_at=now[0] + 600) is False
    assert writes == 0

    # Changed filter_revision -> 1 disk write, then 0 writes on subsequent calls!
    proj_b = RepositoryProjection(
        store, (identity,), filtered_inventory_revisions={identity.key: expr_b.revision},
    )
    assert proj_b.reconcile_filter_revisions(expires_at=now[0] + 600) is True
    assert writes == 1
    assert proj_b.reconcile_filter_revisions(expires_at=now[0] + 600) is False
    assert writes == 1


def test_qualification_cache_reuses_contract_and_cooldown_skips_qualification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    script, log, control = _make_native_script(tmp_path)
    _identity, binding = _binding(tmp_path, script, log, control)
    now = [1_797_418_800.0]
    mono = [1000.0]
    monkeypatch.setattr("agent_pull_requests.watch_observer.time.monotonic", lambda: mono[0])
    monkeypatch.setattr(
        "agent_pull_requests.population_inventory_observer.time.monotonic", lambda: mono[0],
    )
    store = ReplayStore(
        tmp_path / "store-qcache",
        "ns-ado",
        clock=lambda: now[0],
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
    )
    store.provision()
    observer = ReplayObserver(store, bindings=(binding,))

    def _read_calls() -> list[list[str]]:
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

    # Cycle 1 (cold cache): 2 --contract calls + 1 population call (reuses qualified_support!).
    control.write_text(json.dumps({"outcome": "complete", "pulls": []}), encoding="utf-8")
    observer.cycle(expires_at=int(now[0]) + 120)
    c1 = _read_calls()
    assert len([c for c in c1 if "--contract" in c]) == 2
    assert len([c for c in c1 if c[:2] == ["pr-watch", "population"] and "--contract" not in c]) == 1

    # Cycle 2 (warm cache, within 300s TTL): 0 new --contract calls + 1 population call (with Retry-After=90)!
    mono[0] += 10.0
    now[0] += 10.0
    control.write_text(
        json.dumps({"outcome": "complete", "retry_after_seconds": 90, "pulls": []}),
        encoding="utf-8",
    )
    observer.cycle(expires_at=int(now[0]) + 120)
    c2 = _read_calls()[len(c1):]
    assert len([c for c in c2 if "--contract" in c]) == 0
    assert len([c for c in c2 if c[:2] == ["pr-watch", "population"] and "--contract" not in c]) == 1

    # Cycle 3 (inside Retry-After cooldown): 0 subprocesses total (neither qualification nor population)!
    mono[0] += 20.0
    now[0] += 20.0
    observer.cycle(expires_at=int(now[0]) + 120)
    c3 = _read_calls()[len(c1) + len(c2):]
    assert c3 == []

    # Cycle 4 (past both 90s cooldown and 300s qualification TTL): re-qualifies once (2 --contract + 1 pop).
    mono[0] += 400.0
    now[0] += 400.0
    control.write_text(json.dumps({"outcome": "complete", "pulls": []}), encoding="utf-8")
    observer.cycle(expires_at=int(now[0]) + 120)
    c4 = _read_calls()[len(c1) + len(c2) + len(c3):]
    assert len([c for c in c4 if "--contract" in c]) == 2
    assert len([c for c in c4 if c[:2] == ["pr-watch", "population"] and "--contract" not in c]) == 1


def test_reconcile_filter_revisions_succeeds_under_protected_full_event_ring(
    tmp_path: Path,
) -> None:
    from agent_pull_requests.repository_audit import audit as repository_audit
    from agent_pull_requests.repository_contract import MAX_EVENTS
    from agent_pull_requests.repository_subscriptions import (
        RepositoryHistoryGap,
        RepositorySubscriptions,
    )

    now = [int(time.time())]
    store = ReplayStore(
        tmp_path / "store-full-ring",
        "ns-ado",
        clock=lambda: float(now[0]),
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
    )
    store.provision()
    identity = RepositoryIdentity("ns-ado", "azure-devops", ENDPOINT, "ado-reader", REPO)
    expr_a = _ado_filter(user=USER_A, group=GROUP_A)
    expr_b = _ado_filter(user=USER_B, group=GROUP_A)
    proj_a = RepositoryProjection(
        store, (identity,), filtered_inventory_revisions={identity.key: expr_a.revision},
    )
    proj_a.apply(
        {
            identity.key: {
                "outcome": "complete", "numbers": [10], "pages": 1, "error": "",
                "filter_revision": expr_a.revision,
            }
        },
        {(identity.key, identity.repo, 10): _snapshot(identity, 10)},
        expires_at=now[0] + 600,
    )

    # Register an active unacknowledged subscription protecting sequence >= 1,
    # then fill the event ring to MAX_EVENTS so any _event() call hits RepositoryBackpressure.
    subs = RepositorySubscriptions(proj_a)
    sub_reply = subs.execute(
        identity.key, "consumer-1", "subscribe",
        {"request_id": "req-full", "ttl": 3600, "after": 0},
        expires_at=now[0] + 600,
    )
    reg_id = sub_reply["subscription"]["registration_id"]
    delivered = subs.execute(
        identity.key, "consumer-1", "events",
        {"registration_id": reg_id, "limit": 1},
        expires_at=now[0] + 600,
    )
    first_event_id = delivered["events"][0]["event_id"]
    cancelled_reply = subs.execute(
        identity.key, "consumer-2", "subscribe",
        {"request_id": "req-cancelled", "ttl": 3600, "after": 0},
        expires_at=now[0] + 600,
    )
    cancelled_reg_id = cancelled_reply["subscription"]["registration_id"]
    subs.execute(
        identity.key, "consumer-2", "events",
        {"registration_id": cancelled_reg_id, "limit": 1},
        expires_at=now[0] + 600,
    )
    subs.execute(
        identity.key, "consumer-2", "cancel",
        {"registration_id": cancelled_reg_id},
        expires_at=now[0] + 600,
    )

    def _fill_ring(doc: dict[str, Any]) -> None:
        state = doc["repository_cache"]
        while len(state["events"]) < MAX_EVENTS:
            seq = state["next_sequence"]
            state["events"].append({
                "sequence": seq,
                "event_id": f"{seq:032x}",
                "target": identity.key,
                "number": 10,
                "kind": "entry",
                "facts": None,
            })
            state["next_sequence"] = seq + 1

    store._review_transaction(_fill_ring, expires_at=now[0] + 600, persist=True)

    # Reload with a new filter_revision: invalidation MUST succeed despite protected full ring,
    # AND force affected subscribers to rebaseline via RepositoryHistoryGap!
    proj_b = RepositoryProjection(
        store, (identity,), filtered_inventory_revisions={identity.key: expr_b.revision},
    )
    assert proj_b.reconcile_filter_revisions(expires_at=now[0] + 600) is True
    state = store._review_transaction(lambda d: d["repository_cache"], expires_at=now[0] + 600)
    inv = state["repositories"][0]["inventory"]
    assert inv["outcome"] == "unavailable"
    assert inv["error"] == "filter_revision_changed"
    assert inv["last_complete_at"] is None
    assert inv["filter_revision"] == expr_b.revision
    assert isinstance(inv.get("history_floor"), int)
    assert proj_b.members(expires_at=now[0] + 600) == frozenset()

    # Affected subscriber gets RepositoryHistoryGap on both events and acknowledge, and audit reports gap=True!
    subs_b = RepositorySubscriptions(proj_b)
    with pytest.raises(RepositoryHistoryGap):
        subs_b.execute(
            identity.key, "consumer-1", "events",
            {"registration_id": reg_id},
            expires_at=now[0] + 600,
        )
    with pytest.raises(RepositoryHistoryGap):
        subs_b.execute(
            identity.key, "consumer-1", "acknowledge",
            {"registration_id": reg_id, "event_id": first_event_id},
            expires_at=now[0] + 600,
        )
    audit_doc = repository_audit(
        state, identity, "consumer-1", now=now[0], activity=True,
    )
    assert audit_doc["registrations"][0]["gap"] is True

    # Rebaselining via query() returns a fresh cursor >= history_floor that succeeds on subscribe!
    fresh_query = proj_b.query(identity.key, expires_at=now[0] + 600)
    rebased = subs_b.execute(
        identity.key, "consumer-1", "subscribe",
        {"request_id": "req-rebased", "ttl": 3600, "after": fresh_query["cursor"]},
        expires_at=now[0] + 600,
    )
    assert rebased["status"] == "active"
    rebased_reg_id = rebased["subscription"]["registration_id"]

    # Obsolete delivery protection from the old gapped subscription MUST be released so
    # subsequent inventory publication succeeds on the full ring without RepositoryBackpressure!
    now[0] += 10
    proj_b.apply(
        {
            identity.key: {
                "outcome": "complete", "numbers": [20], "pages": 1, "error": "",
                "filter_revision": expr_b.revision,
            }
        },
        {(identity.key, identity.repo, 20): _snapshot(identity, 20)},
        expires_at=now[0] + 600,
    )
    assert proj_b.members(expires_at=now[0] + 600) == frozenset({
        (identity.key, identity.repo, 20),
    })

    # Rebased subscriber receives the newly published events after rebaselining.
    rebased_events = subs_b.execute(
        identity.key, "consumer-1", "events",
        {"registration_id": rebased_reg_id, "limit": 16},
        expires_at=now[0] + 600,
    )
    assert any(ev["number"] == 20 for ev in rebased_events["events"])

    # Old gapped subscriber STILL receives RepositoryHistoryGap (on events, acknowledge, and stream)
    # even after subsequent inventory updates evicted its obsolete delivered event!
    with pytest.raises(RepositoryHistoryGap):
        subs_b.execute(
            identity.key, "consumer-1", "events",
            {"registration_id": reg_id},
            expires_at=now[0] + 600,
        )
    with pytest.raises(RepositoryHistoryGap):
        subs_b.execute(
            identity.key, "consumer-1", "acknowledge",
            {"registration_id": reg_id, "event_id": first_event_id},
            expires_at=now[0] + 600,
        )
    with pytest.raises(RepositoryHistoryGap):
        subs_b.execute(
            identity.key, "consumer-2", "acknowledge",
            {"registration_id": cancelled_reg_id, "event_id": first_event_id},
            expires_at=now[0] + 600,
        )
    from agent_pull_requests.repository_stream import RepositoryStream
    old_stream = RepositoryStream(
        subs_b, identity.key, "consumer-1",
        {"registration_id": reg_id, "reviewer": USER_B},
        last_event_id=None,
    )
    with pytest.raises(RepositoryHistoryGap):
        old_stream.sample(expires_at=now[0] + 600)
    state_after = store._review_transaction(lambda d: d["repository_cache"], expires_at=now[0] + 600)
    audit_after = repository_audit(
        state_after, identity, "consumer-1", now=now[0], activity=True,
    )
    assert any(r["gap"] is True for r in audit_after["registrations"])
    assert any(r["gap"] is False for r in audit_after["registrations"])


def test_six_simultaneous_filtered_departures_reconcile_across_cycles_and_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    script, log, control = _make_native_script(tmp_path)
    identity, binding = _binding(tmp_path, script, log, control)
    now = [1_797_418_800.0]
    mono = [1000.0]
    monkeypatch.setattr("agent_pull_requests.watch_observer.time.monotonic", lambda: mono[0])
    monkeypatch.setattr(
        "agent_pull_requests.population_inventory_observer.time.monotonic", lambda: mono[0],
    )
    store = ReplayStore(
        tmp_path / "store-six-dep",
        "ns-ado",
        clock=lambda: now[0],
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
    )
    store.provision()
    observer = ReplayObserver(store, bindings=(binding,))
    assert isinstance(observer.repositories, RepositoryProjection)
    expr = _ado_filter()

    # Pre-populate 394 already-reconciled deselected open non-members (#1..#394) + 6 active open
    # members (#501..#506) so the ring is at exact 400-row capacity!
    old_batch_a = list(range(1, 201))
    old_batch_b = list(range(201, 395))
    six = [501, 502, 503, 504, 505, 506]
    observer.repositories.apply(
        {
            identity.key: {
                "outcome": "complete", "numbers": old_batch_a, "pages": 1, "error": "",
                "filter_revision": expr.revision,
            }
        },
        {(identity.key, identity.repo, n): _snapshot(identity, n) for n in old_batch_a},
        expires_at=int(now[0]) + 600,
    )
    now[0] += 5
    observer.repositories.apply(
        {
            identity.key: {
                "outcome": "complete", "numbers": [*old_batch_b, *six], "pages": 1, "error": "",
                "filter_revision": expr.revision,
            }
        },
        {(identity.key, identity.repo, n): _snapshot(identity, n) for n in [*old_batch_b, *six]},
        expires_at=int(now[0]) + 600,
    )
    # Post-scan reconciliation of departed old_batch_a.
    now[0] += 5
    observer.repositories.apply(
        {},
        {(identity.key, identity.repo, n): _snapshot(identity, n) for n in old_batch_a},
        expires_at=int(now[0]) + 600,
    )
    # Depart old_batch_b and confirm their post-departure open snapshots so #1..#394 are all
    # already-reconciled deselected open non-members while #501..#506 are active members.
    now[0] += 5
    observer.repositories.apply(
        {
            identity.key: {
                "outcome": "complete", "numbers": six, "pages": 1, "error": "",
                "filter_revision": expr.revision,
            }
        },
        {},
        expires_at=int(now[0]) + 600,
    )
    now[0] += 5
    observer.repositories.apply(
        {},
        {(identity.key, identity.repo, n): _snapshot(identity, n) for n in old_batch_b},
        expires_at=int(now[0]) + 600,
    )

    # Cycle 1: Complete scan drops all 6 (#501..#506) simultaneously and admits 6 new PRs (#601..#606).
    # All 6 newly departed PRs (#501..#506) MUST be protected from eviction (old reconciled #1..#6 evicted),
    # and _MAX_READS=4 reconciles 4 of them in Cycle 1 (#501..#504), leaving #505..#506 reconcile_pending!
    now[0] += 10
    mono[0] += 10.0
    new_six = [601, 602, 603, 604, 605, 606]
    control.write_text(
        json.dumps({
            "outcome": "complete",
            "pulls": [_pull_fact(n, "match") for n in new_six],
            "pr_state": "open",
            "merged": False,
        }),
        encoding="utf-8",
    )
    observer.cycle(expires_at=int(now[0]) + 600)
    # Already-reconciled #1..#6 were evicted, while all 6 newly departed #501..#506 survived!
    for evicted in range(1, 7):
        assert observer.repositories.query(identity.key, number=evicted, expires_at=int(now[0]) + 600)["pulls"] == []
    pending_after_c1 = [
        n for n in six
        if observer.repositories.query(identity.key, number=n, expires_at=int(now[0]) + 600)["pulls"][0].get("reconcile_pending") is True
    ]
    assert len(pending_after_c1) == 2
    from agent_pull_requests.repository_audit import audit as repository_audit
    state_c1 = store._review_transaction(lambda d: d["repository_cache"], expires_at=int(now[0]) + 600)
    audit_pending = repository_audit(
        state_c1, identity, "consumer-1", now=int(now[0]), number=pending_after_c1[0], activity=True,
    )
    assert audit_pending["pull"]["reconcile_pending"] is True

    # Cycle 2: ADO cooldown defers reads — remaining 2 departures MUST keep reconcile_pending=True!
    now[0] += 10
    mono[0] += 10.0
    observer._record_ado_cooldown(identity, 60)
    observer.cycle(expires_at=int(now[0]) + 600)
    pending_after_c2 = [
        n for n in six
        if observer.repositories.query(identity.key, number=n, expires_at=int(now[0]) + 600)["pulls"][0].get("reconcile_pending") is True
    ]
    assert pending_after_c2 == pending_after_c1

    # Cycle 3: After cooldown expires, the remaining 2 departed PRs reconcile and confirm merged=True!
    now[0] += 70
    mono[0] += 70.0
    control.write_text(
        json.dumps({
            "outcome": "complete",
            "pulls": [_pull_fact(n, "match") for n in new_six],
            "pr_state": "closed",
            "merged": True,
        }),
        encoding="utf-8",
    )
    observer.cycle(expires_at=int(now[0]) + 600)
    for n in pending_after_c1:
        row = observer.repositories.query(identity.key, number=n, expires_at=int(now[0]) + 600)["pulls"][0]
        assert row["facts"]["merged"] is True
        assert row.get("reconcile_pending") is None

    # Cycle 4: plans() no longer schedules any of the 6 already-reconciled departures!
    planned_after = observer.repositories.plans(
        {identity.key: {"outcome": "complete", "numbers": new_six}},
        expires_at=int(now[0]) + 600,
    )
    for n in six:
        assert (identity.key, identity.repo, n) not in planned_after


def test_evicted_pending_departures_after_400_row_partial_scans_preserve_reconciliation(
    tmp_path: Path,
) -> None:
    from agent_pull_requests.repository_audit import audit as repository_audit
    from agent_pull_requests.repository_contract import MAX_PENDING_RECONCILIATIONS
    from agent_pull_requests.repository_state import validate as validate_state

    now = [int(time.time())]
    store = ReplayStore(
        tmp_path / "store-pending-overflow",
        "ns-ado",
        clock=lambda: float(now[0]),
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
    )
    store.provision()
    identity = RepositoryIdentity("ns-ado", "azure-devops", ENDPOINT, "ado-reader", REPO)
    expr = _ado_filter()
    projection = RepositoryProjection(
        store, (identity,), filtered_inventory_revisions={identity.key: expr.revision},
    )

    cap = MAX_PULLS * 2
    # Two partial scans fill all 400 rows with member=True.
    batch1 = list(range(1, MAX_PULLS + 1))
    projection.apply(
        {
            identity.key: {
                "outcome": "partial", "numbers": batch1, "pages": 20, "error": "page_limit",
                "filter_revision": expr.revision,
            }
        },
        {(identity.key, identity.repo, n): _snapshot(identity, n) for n in batch1},
        expires_at=now[0] + 600,
    )
    now[0] += 10
    batch2 = list(range(MAX_PULLS + 1, cap + 1))
    projection.apply(
        {
            identity.key: {
                "outcome": "partial", "numbers": batch2, "pages": 20, "error": "page_limit",
                "filter_revision": expr.revision,
            }
        },
        {(identity.key, identity.repo, n): _snapshot(identity, n) for n in batch2},
        expires_at=now[0] + 600,
    )
    assert len(projection.members(expires_at=now[0] + 600)) == cap

    # Complete scan drops all 400 old members (marking them reconcile_pending=True) and admits
    # 3 new members (#401, #402, #403) without admission deadlock. Oldest pending #1, #2, #3
    # overflow from row["pulls"] into pending_reconciliations.
    now[0] += 10
    new_members = [cap + 1, cap + 2, cap + 3]
    projection.apply(
        {
            identity.key: {
                "outcome": "complete", "numbers": new_members, "pages": 1, "error": "",
                "filter_revision": expr.revision,
            }
        },
        {(identity.key, identity.repo, n): _snapshot(identity, n) for n in new_members},
        expires_at=now[0] + 600,
    )
    assert projection.members(expires_at=now[0] + 600) == frozenset(
        (identity.key, identity.repo, n) for n in new_members
    )

    # Evicted pending PRs (#1, #2, #3) MUST NOT return not_observed on audit!
    state = store._review_transaction(lambda d: d["repository_cache"], expires_at=now[0] + 600)
    validate_state(state, "ns-ado", version=2, activity=True)
    for num in (1, 2, 3):
        audit_doc = repository_audit(state, identity, "consumer-1", now=now[0], number=num, activity=True)
        assert audit_doc["pull"] == {
            "number": num,
            "outcome": "reconcile_pending",
            "member": False,
            "reconcile_pending": True,
        }
        q_doc = projection.query(identity.key, number=num, expires_at=now[0] + 600)
        assert q_doc["pulls"] == []
        assert q_doc["pending_reconciliations"] == [num]

    # plans() still schedules evicted pending PRs (#1, #2, #3) alongside new members!
    planned = projection.plans(
        {identity.key: {"outcome": "complete", "numbers": new_members}},
        expires_at=now[0] + 600,
    )
    for num in (1, 2, 3, *new_members):
        assert (identity.key, identity.repo, num) in planned

    # Failed snapshot (None) keeps PR #1 pending (still NOT not_observed).
    now[0] += 5
    projection.apply({}, {(identity.key, identity.repo, 1): None}, expires_at=now[0] + 600)
    state_fail = store._review_transaction(lambda d: d["repository_cache"], expires_at=now[0] + 600)
    assert repository_audit(
        state_fail, identity, "consumer-1", now=now[0], number=1, activity=True,
    )["pull"]["outcome"] == "reconcile_pending"

    # Reconciling PR #1 as merged restores its terminal summary so audit confirms the merge;
    # reconciling PR #2 as merged preserves PR #1's terminal summary too!
    now[0] += 5
    projection.apply(
        {},
        {(identity.key, identity.repo, 1): _snapshot(identity, 1, pr_state="closed", merged=True)},
        expires_at=now[0] + 600,
    )
    now[0] += 5
    projection.apply(
        {},
        {(identity.key, identity.repo, 2): _snapshot(identity, 2, pr_state="closed", merged=True)},
        expires_at=now[0] + 600,
    )
    state_merged = store._review_transaction(lambda d: d["repository_cache"], expires_at=now[0] + 600)
    for num in (1, 2):
        merged_audit = repository_audit(
            state_merged, identity, "consumer-1", now=now[0], number=num, activity=True,
        )
        assert merged_audit["pull"]["outcome"] == "observed"
        assert merged_audit["pull"]["member"] is False
        assert merged_audit["pull"]["facts"]["merged"] is True
        assert merged_audit["pull"].get("reconcile_pending") is None

    # Reconciling PR #3 as still open clears it from pending_reconciliations and retains a
    # bounded confirmed-deselection summary so audit() confirms deselection (NOT not_observed)!
    now[0] += 5
    snap3 = _snapshot(identity, 3, pr_state="open", merged=False)
    assert snap3.native_snapshot is not None
    projection.apply(
        {},
        {(identity.key, identity.repo, 3): snap3},
        expires_at=now[0] + 600,
    )
    state_open = store._review_transaction(lambda d: d["repository_cache"], expires_at=now[0] + 600)
    validate_state(state_open, "ns-ado", version=2, activity=True)
    audit_open = repository_audit(
        state_open, identity, "consumer-1", now=now[0], number=3, activity=True,
    )["pull"]
    assert audit_open == {
        "number": 3,
        "outcome": "deselected",
        "member": False,
        "observed_at": now[0],
        "error": "",
        "facts": {
            "pr_state": "open",
            "merged": False,
            "head_sha": snap3.native_snapshot["head_sha"],
            "base_sha": snap3.native_snapshot["base_sha"],
        },
    }
    q_deselected = projection.query(identity.key, number=3, expires_at=now[0] + 600)
    assert q_deselected["pulls"] == []
    assert q_deselected["deselected_reconciliations"] == [{
        "number": 3,
        "observed_at": now[0],
        "head_sha": snap3.native_snapshot["head_sha"],
        "base_sha": snap3.native_snapshot["base_sha"],
    }]
    assert (identity.key, identity.repo, 3) in projection.cached_keys(expires_at=now[0] + 600)
    assert (identity.key, identity.repo, 3) not in projection.reconcile_pending_keys(expires_at=now[0] + 600)
    planned_done = projection.plans(
        {identity.key: {"outcome": "complete", "numbers": new_members}},
        expires_at=now[0] + 600,
    )
    for num in (1, 2, 3):
        assert (identity.key, identity.repo, num) not in planned_done

    # Schema validation rejects malformed pending_reconciliations (empty, unsorted, overlapping, oversize).
    for bad_pending in (
        [],
        [5, 4],
        [new_members[0]],
        list(range(10_000, 10_000 + MAX_PENDING_RECONCILIATIONS + 1)),
    ):
        corrupted = copy.deepcopy(state_open)
        corrupted["repositories"][0]["pending_reconciliations"] = bad_pending
        with pytest.raises(ValueError, match="pending_reconciliations"):
            validate_state(corrupted, "ns-ado", version=2, activity=True)

    # Schema validation rejects malformed deselected_reconciliations (empty, unsorted, overlapping
    # pulls or pending_reconciliations, oversize, invalid sha).
    pending_overlap = state_open["repositories"][0]["pending_reconciliations"][0]
    for bad_deselected in (
        [],
        [
            {"number": 9001, "observed_at": now[0], "head_sha": "a" * 40, "base_sha": "b" * 40},
            {"number": 9000, "observed_at": now[0], "head_sha": "a" * 40, "base_sha": "b" * 40},
        ],
        [{"number": new_members[0], "observed_at": now[0], "head_sha": "a" * 40, "base_sha": "b" * 40}],
        [{"number": pending_overlap, "observed_at": now[0], "head_sha": "a" * 40, "base_sha": "b" * 40}],
        [
            {"number": 10_000 + i, "observed_at": now[0], "head_sha": "a" * 40, "base_sha": "b" * 40}
            for i in range(MAX_PENDING_RECONCILIATIONS + 1)
        ],
        [{"number": 9000, "observed_at": now[0], "head_sha": "a" * 257, "base_sha": "b" * 40}],
    ):
        corrupted = copy.deepcopy(state_open)
        corrupted["repositories"][0]["deselected_reconciliations"] = bad_deselected
        with pytest.raises(ValueError, match="deselected_reconciliations"):
            validate_state(corrupted, "ns-ado", version=2, activity=True)

    # A failed refresh hint on a PR already in deselected_reconciliations must invalidate
    # its stale open summary (moving it to pending_reconciliations when capacity allows,
    # or dropping the stale summary when pending_reconciliations is full) so audit never
    # reports confirmed deselection from stale facts.
    now[0] += 5
    projection.apply({}, {(identity.key, identity.repo, 3): None}, expires_at=now[0] + 600)
    state_failed_deselected = store._review_transaction(
        lambda d: d["repository_cache"], expires_at=now[0] + 600,
    )
    validate_state(state_failed_deselected, "ns-ado", version=2, activity=True)
    assert repository_audit(
        state_failed_deselected, identity, "consumer-1", now=now[0], number=3, activity=True,
    )["pull"] == {
        "number": 3,
        "outcome": "reconcile_pending",
        "member": False,
        "reconcile_pending": True,
    }
    assert "deselected_reconciliations" not in state_failed_deselected["repositories"][0]

    # Reconcile PR #3 back to deselected_reconciliations, fill pending_reconciliations to
    # MAX_PENDING_RECONCILIATIONS, and verify a failed refresh still clears the stale open
    # summary without raising RepositoryBackpressure (audit returns not_observed -> unknown).
    now[0] += 5
    projection.apply(
        {},
        {(identity.key, identity.repo, 3): _snapshot(identity, 3, pr_state="open", merged=False)},
        expires_at=now[0] + 600,
    )
    def _fill_pending_queue(doc: dict[str, Any]) -> None:
        repo_row = doc["repository_cache"]["repositories"][0]
        pending = list(repo_row.get("pending_reconciliations", ()))
        next_num = 20_000
        while len(pending) < MAX_PENDING_RECONCILIATIONS:
            pending.append(next_num)
            next_num += 1
        pending.sort()
        repo_row["pending_reconciliations"] = pending
    store._review_transaction(_fill_pending_queue, expires_at=now[0] + 600, persist=True)
    now[0] += 5
    projection.apply({}, {(identity.key, identity.repo, 3): None}, expires_at=now[0] + 600)
    state_full_pending = store._review_transaction(
        lambda d: d["repository_cache"], expires_at=now[0] + 600,
    )
    validate_state(state_full_pending, "ns-ado", version=2, activity=True)
    assert repository_audit(
        state_full_pending, identity, "consumer-1", now=now[0], number=3, activity=True,
    )["pull"] == {"number": 3, "outcome": "not_observed"}
    assert "deselected_reconciliations" not in state_full_pending["repositories"][0]

    # Restore PR #3 to deselected_reconciliations before testing re-admission cleanup.
    snap3_native = snap3.native_snapshot
    assert snap3_native is not None
    def _trim_pending_queue(doc: dict[str, Any]) -> None:
        repo_row = doc["repository_cache"]["repositories"][0]
        repo_row["pending_reconciliations"] = [
            n for n in repo_row.get("pending_reconciliations", ()) if n < 20_000
        ]
        if not repo_row["pending_reconciliations"]:
            repo_row.pop("pending_reconciliations", None)
        repo_row["deselected_reconciliations"] = [{
            "number": 3,
            "observed_at": now[0],
            "head_sha": snap3_native["head_sha"],
            "base_sha": snap3_native["base_sha"],
        }]
    store._review_transaction(_trim_pending_queue, expires_at=now[0] + 600, persist=True)

    # Re-admitting PR #3 into row["pulls"] clears its stale deselected_reconciliations summary.
    now[0] += 5
    projection.apply(
        {
            identity.key: {
                "outcome": "complete", "numbers": [*new_members, 3], "pages": 1, "error": "",
                "filter_revision": expr.revision,
            }
        },
        {(identity.key, identity.repo, 3): _snapshot(identity, 3, pr_state="open", merged=False)},
        expires_at=now[0] + 600,
    )
    state_reentered = store._review_transaction(lambda d: d["repository_cache"], expires_at=now[0] + 600)
    validate_state(state_reentered, "ns-ado", version=2, activity=True)
    assert "deselected_reconciliations" not in state_reentered["repositories"][0]
    audit_reentered = repository_audit(
        state_reentered, identity, "consumer-1", now=now[0], number=3, activity=True,
    )["pull"]
    assert audit_reentered["outcome"] == "observed"
    assert audit_reentered["member"] is True


def test_filter_revision_invalidation_keeps_open_and_unknown_entries_reconcile_pending(
    tmp_path: Path,
) -> None:
    from agent_pull_requests.repository_audit import audit as repository_audit

    now = [int(time.time())]
    store = ReplayStore(
        tmp_path / "store-inv-pending",
        "ns-ado",
        clock=lambda: float(now[0]),
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
    )
    store.provision()
    identity = RepositoryIdentity("ns-ado", "azure-devops", ENDPOINT, "ado-reader", REPO)
    expr_a = _ado_filter(user=USER_A, group=GROUP_A)
    expr_b = _ado_filter(user=USER_B, group=GROUP_A)
    proj_a = RepositoryProjection(
        store, (identity,), filtered_inventory_revisions={identity.key: expr_a.revision},
    )

    # Admit 3 active members under rev A: #10 open, #11 unknown (facts=None), #12 confirmed merged.
    proj_a.apply(
        {
            identity.key: {
                "outcome": "complete", "numbers": [10, 11, 12], "pages": 1, "error": "",
                "filter_revision": expr_a.revision,
            }
        },
        {
            (identity.key, identity.repo, 10): _snapshot(identity, 10, pr_state="open", merged=False),
            (identity.key, identity.repo, 11): None,
            (identity.key, identity.repo, 12): _snapshot(identity, 12, pr_state="closed", merged=True),
        },
        expires_at=now[0] + 600,
    )

    # Filter revision changes (rev A -> rev B): open #10 and unknown #11 MUST become
    # reconcile_pending=True, while already-confirmed-terminal #12 clears reconcile_pending.
    now[0] += 10
    proj_b = RepositoryProjection(
        store, (identity,), filtered_inventory_revisions={identity.key: expr_b.revision},
    )
    assert proj_b.reconcile_filter_revisions(expires_at=now[0] + 600) is True
    state_inv = store._review_transaction(lambda d: d["repository_cache"], expires_at=now[0] + 600)
    assert repository_audit(state_inv, identity, "c", now=now[0], number=10, activity=True)["pull"]["reconcile_pending"] is True
    assert repository_audit(state_inv, identity, "c", now=now[0], number=11, activity=True)["pull"]["reconcile_pending"] is True
    assert repository_audit(state_inv, identity, "c", now=now[0], number=12, activity=True)["pull"].get("reconcile_pending") is None

    # plans() keeps #10 and #11 scheduled for post-invalidation reconciliation, not #12.
    planned_inv = proj_b.plans(
        {identity.key: {"outcome": "complete", "numbers": [20]}},
        expires_at=now[0] + 600,
    )
    assert (identity.key, identity.repo, 10) in planned_inv
    assert (identity.key, identity.repo, 11) in planned_inv
    assert (identity.key, identity.repo, 12) not in planned_inv

    # Even after a fresh complete scan for rev B excludes #10 and #11, they STAY reconcile_pending=True
    # until a snapshot succeeds!
    now[0] += 10
    proj_b.apply(
        {
            identity.key: {
                "outcome": "complete", "numbers": [20], "pages": 1, "error": "",
                "filter_revision": expr_b.revision,
            }
        },
        {(identity.key, identity.repo, 20): _snapshot(identity, 20)},
        expires_at=now[0] + 600,
    )
    state_complete = store._review_transaction(lambda d: d["repository_cache"], expires_at=now[0] + 600)
    assert repository_audit(state_complete, identity, "c", now=now[0], number=10, activity=True)["pull"]["reconcile_pending"] is True
    assert repository_audit(state_complete, identity, "c", now=now[0], number=11, activity=True)["pull"]["reconcile_pending"] is True

    # Once snapshots succeed (#10 merged while service was stopped; #11 still open),
    # reconcile_pending clears and plans() stops polling both.
    now[0] += 10
    proj_b.apply(
        {},
        {
            (identity.key, identity.repo, 10): _snapshot(identity, 10, pr_state="closed", merged=True),
            (identity.key, identity.repo, 11): _snapshot(identity, 11, pr_state="open", merged=False),
        },
        expires_at=now[0] + 600,
    )
    state_reconciled = store._review_transaction(lambda d: d["repository_cache"], expires_at=now[0] + 600)
    audit10 = repository_audit(state_reconciled, identity, "c", now=now[0], number=10, activity=True)["pull"]
    audit11 = repository_audit(state_reconciled, identity, "c", now=now[0], number=11, activity=True)["pull"]
    assert audit10["facts"]["merged"] is True and audit10.get("reconcile_pending") is None
    assert audit11["facts"]["pr_state"] == "open" and audit11.get("reconcile_pending") is None
    planned_after = proj_b.plans(
        {identity.key: {"outcome": "complete", "numbers": [20]}},
        expires_at=now[0] + 600,
    )
    assert (identity.key, identity.repo, 10) not in planned_after
    assert (identity.key, identity.repo, 11) not in planned_after


def test_pre_inventory_waiting_read_does_not_clear_reconcile_pending_or_suppress_merge_read(
    tmp_path: Path,
) -> None:
    from agent_pull_requests.repository_audit import audit as repository_audit
    from agent_pull_requests.watch_replay import ConsumerScope

    script, log, control = _make_native_script(tmp_path)
    identity, binding = _binding(tmp_path, script, log, control)
    now = [1_797_418_800.0]
    store = ReplayStore(
        tmp_path / "store-waiting-race",
        "ns-ado",
        clock=lambda: now[0],
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
    )
    store.provision()
    observer = ReplayObserver(store, bindings=(binding,))
    assert isinstance(observer.repositories, RepositoryProjection)

    # Cycle 1: Complete scan admits PR #42 and PR #43 as open active members.
    control.write_text(
        json.dumps({
            "outcome": "complete",
            "pulls": [_pull_fact(42, "match"), _pull_fact(43, "match")],
            "pr_state": "open",
            "merged": False,
        }),
        encoding="utf-8",
    )
    observer.cycle(expires_at=int(now[0]) + 600)
    assert observer.repositories.members(expires_at=int(now[0]) + 600) == frozenset({
        (identity.key, identity.repo, 42),
        (identity.key, identity.repo, 43),
    })

    # Register waiting replay consumers for PR #42 and PR #43 so _observe() executes
    # pre-inventory waiting reads for both BEFORE population discovery.
    wait_scope = ConsumerScope("consumer-wait", identity.key, identity.repo)
    for num in (42, 43):
        store.execute(
            wait_scope,
            "register",
            {
                "request_id": f"wait-{num}",
                "issued_at": now[0],
                "number": num,
                "until": ("merged",),
            },
            expires_at=int(now[0]) + 600,
        )

    # Cycle 2: Both PR #42 and PR #43 return open during pre-inventory waiting reads, then both
    # merge BEFORE population discovery (pulls=[]). Post-scan reconciliation MUST NOT be cleared
    # by the pre-scan waiting reads and MUST NOT be suppressed by `seen`:
    # - PR #42's post-scan read succeeds and records merged=True (clearing reconcile_pending).
    # - PR #43's post-scan read fails, so PR #43 stays reconcile_pending=True and stays in plans().
    log.write_text("", encoding="utf-8")
    now[0] += 10
    control.write_text(
        json.dumps({
            "outcome": "complete",
            "pulls": [],
            "snapshot_sequence": {
                "42": [
                    {"pr_state": "open", "merged": False},
                    {"pr_state": "closed", "merged": True},
                ],
                "43": [
                    {"pr_state": "open", "merged": False},
                    {"fail": True},
                    {"pr_state": "closed", "merged": True},
                ],
            },
        }),
        encoding="utf-8",
    )
    observer.cycle(expires_at=int(now[0]) + 600)

    calls_c2 = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    pop_idx = next(
        i for i, c in enumerate(calls_c2)
        if c[:2] == ["pr-watch", "population"] and "--contract" not in c
    )
    pre_snaps = {int(c[3]) for c in calls_c2[:pop_idx] if c[:2] == ["pr-watch", "snapshot"]}
    post_snaps = {int(c[3]) for c in calls_c2[pop_idx + 1:] if c[:2] == ["pr-watch", "snapshot"]}
    assert pre_snaps == {42, 43}
    assert post_snaps == {42, 43}

    state_c2 = store._review_transaction(
        lambda d: d["repository_cache"], expires_at=int(now[0]) + 600,
    )
    audit42 = repository_audit(
        state_c2, identity, "consumer-1", now=int(now[0]), number=42, activity=True,
    )["pull"]
    assert audit42["member"] is False
    assert audit42["facts"]["merged"] is True
    assert audit42.get("reconcile_pending") is None

    audit43 = repository_audit(
        state_c2, identity, "consumer-1", now=int(now[0]), number=43, activity=True,
    )["pull"]
    assert audit43["member"] is False
    assert audit43["reconcile_pending"] is True
    planned_after_c2 = observer.repositories.plans(
        {identity.key: {"outcome": "complete", "numbers": []}},
        expires_at=int(now[0]) + 600,
    )
    assert (identity.key, identity.repo, 42) not in planned_after_c2
    assert (identity.key, identity.repo, 43) in planned_after_c2

    # Cycle 3: PR #43's follow-up post-scan read succeeds and confirms merged=True.
    now[0] += 10
    observer.cycle(expires_at=int(now[0]) + 600)
    state_c3 = store._review_transaction(
        lambda d: d["repository_cache"], expires_at=int(now[0]) + 600,
    )
    audit43_c3 = repository_audit(
        state_c3, identity, "consumer-1", now=int(now[0]), number=43, activity=True,
    )["pull"]
    assert audit43_c3["facts"]["merged"] is True
    assert audit43_c3.get("reconcile_pending") is None


def test_inventory_backpressure_drains_full_pending_reconciliation_queue_and_admits_population(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import watch_observer as observation
    from agent_pull_requests.repository_audit import audit as repository_audit
    from agent_pull_requests.repository_contract import (
        MAX_PENDING_RECONCILIATIONS,
        RepositoryBackpressure,
    )
    from agent_pull_requests.repository_state import validate as validate_state

    script, log, control = _make_native_script(tmp_path)
    expr = _ado_filter()
    identity, binding = _binding(tmp_path, script, log, control, expr=expr)
    now = [1_797_418_800.0]
    mono = [1000.0]
    monkeypatch.setattr("agent_pull_requests.watch_observer.time.monotonic", lambda: mono[0])
    monkeypatch.setattr(
        "agent_pull_requests.population_inventory_observer.time.monotonic", lambda: mono[0],
    )
    store = ReplayStore(
        tmp_path / "store-overflow-recovery",
        "ns-ado",
        clock=lambda: now[0],
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
    )
    store.provision()
    observer = ReplayObserver(store, bindings=(binding,))
    assert isinstance(observer.repositories, RepositoryProjection)

    # Fill row["pulls"] (400 rows: 200 active #1001..#1200 + 200 reconcile_pending #801..#1000)
    # AND fill pending_reconciliations to MAX_PENDING_RECONCILIATIONS (800 entries: #1..#800)
    # with zero waiting-request reads.
    for batch_idx in range(6):
        start = batch_idx * MAX_PULLS + 1
        nums = list(range(start, start + MAX_PULLS))
        outcome = "partial" if batch_idx < 2 else "complete"
        observer.repositories.apply(
            {
                identity.key: {
                    "outcome": outcome,
                    "numbers": nums,
                    "pages": 1,
                    "error": "" if outcome == "complete" else "page_limit",
                    "filter_revision": expr.revision,
                }
            },
            {(identity.key, identity.repo, n): _snapshot(identity, n) for n in nums},
            expires_at=int(now[0]) + 600,
        )
        now[0] += 5

    state_full = store._review_transaction(
        lambda d: d["repository_cache"], expires_at=int(now[0]) + 600,
    )
    validate_state(state_full, "ns-ado", version=2, activity=True)
    assert len(state_full["repositories"][0]["pulls"]) == MAX_PULLS * 2
    assert len(state_full["repositories"][0]["pending_reconciliations"]) == MAX_PENDING_RECONCILIATIONS

    # Confirm direct inventory admission raises RepositoryBackpressure when queue is full.
    new_six = list(range(2001, 2007))
    with pytest.raises(RepositoryBackpressure, match="retained repository summary capacity"):
        observer.repositories.apply(
            {
                identity.key: {
                    "outcome": "complete",
                    "numbers": new_six,
                    "pages": 1,
                    "error": "",
                    "filter_revision": expr.revision,
                }
            },
            {},
            expires_at=int(now[0]) + 600,
        )

    # First check Retry-After cooldown during inventory backpressure: zero snapshot reads
    # are executed during cooldown and RepositoryBackpressure still propagates cleanly.
    log.write_text("", encoding="utf-8")
    now[0] += 10
    mono[0] += 10.0
    control.write_text(
        json.dumps({
            "outcome": "complete",
            "retry_after_seconds": 60,
            "pulls": [_pull_fact(n, "match") for n in new_six],
            "pr_state": "open",
            "merged": False,
        }),
        encoding="utf-8",
    )
    with pytest.raises(RepositoryBackpressure):
        observer.cycle(expires_at=int(now[0]) + 600)
    cooldown_calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [c for c in cooldown_calls if c[:2] == ["pr-watch", "snapshot"]] == []

    # After cooldown expires, observer.cycle() drains bounded pending reconciliations under
    # inventory backpressure, retries admission, and admits new_six without dropping any
    # unresolved departures (and within the single-cycle _MAX_REPOSITORY_READS read budget).
    log.write_text("", encoding="utf-8")
    now[0] += 70
    mono[0] += 70.0
    control.write_text(
        json.dumps({
            "outcome": "complete",
            "pulls": [_pull_fact(n, "match") for n in new_six],
            "pr_state": "open",
            "merged": False,
            "snapshot_sequence": {
                "1": [{"pr_state": "closed", "merged": True}],
                "2": [{"pr_state": "open", "merged": False}],
            },
        }),
        encoding="utf-8",
    )
    res_c1 = observer.cycle(expires_at=int(now[0]) + 600)
    assert res_c1["status"] == "observed"
    c1_calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    c1_snaps = [int(c[3]) for c in c1_calls if c[:2] == ["pr-watch", "snapshot"]]
    assert len(c1_snaps) <= observation._MAX_REPOSITORY_READS
    assert observer.repositories.members(expires_at=int(now[0]) + 600) == frozenset(
        (identity.key, identity.repo, n) for n in new_six
    )
    state_c1 = store._review_transaction(
        lambda d: d["repository_cache"], expires_at=int(now[0]) + 600,
    )
    validate_state(state_c1, "ns-ado", version=2, activity=True)
    # Reconciled PR #2 is retained as confirmed deselected, and no unresolved departure was dropped:
    # every PR in #1..#1200 is either reconciled or still reconcile_pending.
    assert repository_audit(
        state_c1, identity, "consumer-1", now=int(now[0]), number=2, activity=True,
    )["pull"]["outcome"] == "deselected"
    pending_c1 = observer.repositories.reconcile_pending_keys(expires_at=int(now[0]) + 600)
    pending_nums_c1 = {k[2] for k in pending_c1}
    # All newly departed active members (#1001..#1200) remain preserved as reconcile_pending.
    assert set(range(1001, 1201)) <= pending_nums_c1
    # All 6 newly admitted PRs already received snapshots within the same cycle's remaining budget.
    for n in new_six:
        pull_row = observer.repositories.query(
            identity.key, number=n, expires_at=int(now[0]) + 600,
        )["pulls"][0]
        assert pull_row["facts"] is not None


def test_inventory_backpressure_recovers_across_multiple_bounded_cycles_for_terminal_overflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import watch_observer as observation
    from agent_pull_requests.repository_audit import audit as repository_audit
    from agent_pull_requests.repository_contract import MAX_PENDING_RECONCILIATIONS
    from agent_pull_requests.repository_state import validate as validate_state

    script, log, control = _make_native_script(tmp_path)
    expr = _ado_filter()
    identity, binding = _binding(tmp_path, script, log, control, expr=expr)
    now = [1_797_418_800.0]
    store = ReplayStore(
        tmp_path / "store-overflow-multicycle",
        "ns-ado",
        clock=lambda: now[0],
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
    )
    store.provision()
    observer = ReplayObserver(store, bindings=(binding,))
    assert isinstance(observer.repositories, RepositoryProjection)

    # 5 batches fill 600 pending + 200 active (#801..#1000) + 200 reconcile_pending (#601..#800);
    # 6th batch as a partial scan overflows #601..#800 to 800 pending and leaves 400 active members!
    for batch_idx in range(6):
        start = batch_idx * MAX_PULLS + 1
        nums = list(range(start, start + MAX_PULLS))
        outcome = "partial" if batch_idx in (0, 1, 5) else "complete"
        observer.repositories.apply(
            {
                identity.key: {
                    "outcome": outcome,
                    "numbers": nums,
                    "pages": 1,
                    "error": "" if outcome == "complete" else "page_limit",
                    "filter_revision": expr.revision,
                }
            },
            {(identity.key, identity.repo, n): _snapshot(identity, n) for n in nums},
            expires_at=int(now[0]) + 600,
        )
        now[0] += 5
    state_full = store._review_transaction(
        lambda d: d["repository_cache"], expires_at=int(now[0]) + 600,
    )
    assert len(observer.repositories.members(expires_at=int(now[0]) + 600)) == MAX_PULLS * 2
    assert len(state_full["repositories"][0]["pending_reconciliations"]) == MAX_PENDING_RECONCILIATIONS

    new_forty = list(range(3001, 3041))
    control.write_text(
        json.dumps({
            "outcome": "complete",
            "pulls": [_pull_fact(n, "match") for n in new_forty],
        }),
        encoding="utf-8",
    )
    snaps_read: list[int] = []

    def _fast_snapshot(repo: str, number: int, *_args: Any, **_kwargs: Any) -> PRSnapshot:
        snaps_read.append(number)
        if number >= 3001:
            return _snapshot(identity, number, pr_state="open", merged=False)
        return _snapshot(identity, number, pr_state="closed", merged=True)

    monkeypatch.setattr(observation, "fetch_snapshot", _fast_snapshot)

    # Cycle 1 drains 32 terminal entries (bounded by _MAX_REPOSITORY_READS) cleanly without raising.
    now[0] += 10
    r1 = observer.cycle(expires_at=int(now[0]) + 600)
    assert r1["status"] == "observed"
    m1_snaps = list(snaps_read)
    assert len(m1_snaps) == observation._MAX_REPOSITORY_READS
    state_c1 = store._review_transaction(
        lambda d: d["repository_cache"], expires_at=int(now[0]) + 600,
    )
    validate_state(state_c1, "ns-ado", version=2, activity=True)
    assert (
        len(state_c1["repositories"][0]["pending_reconciliations"])
        == MAX_PENDING_RECONCILIATIONS - observation._MAX_REPOSITORY_READS
    )
    terminal_nums = {
        ev["number"] for ev in state_c1["events"] if ev["kind"] == "terminal"
    }
    assert set(m1_snaps) <= terminal_nums
    # Even with all 400 active members retained in row["pulls"], drained terminal overflow PRs
    # preserve audit-readable terminal merge facts instead of auditing as not_observed!
    first_drained = m1_snaps[0]
    audit_c1 = repository_audit(
        state_c1, identity, "consumer-1", now=int(now[0]), number=first_drained, activity=True,
    )
    assert audit_c1["pull"]["outcome"] == "terminal"
    assert audit_c1["pull"]["member"] is False
    assert audit_c1["pull"]["facts"]["pr_state"] == "closed"
    assert audit_c1["pull"]["facts"]["merged"] is True
    q_c1 = observer.repositories.query(
        identity.key, number=first_drained, expires_at=int(now[0]) + 600,
    )
    assert q_c1["terminal_reconciliations"][0]["number"] == first_drained
    assert q_c1["terminal_reconciliations"][0]["merged"] is True

    # Cycle 2 drains 8 more (total 40 >= len(new_forty)), retries admission, and admits all 40!
    snaps_read.clear()
    now[0] += 10
    r2 = observer.cycle(expires_at=int(now[0]) + 600)
    assert r2["status"] == "observed"
    m2_snaps = list(snaps_read)
    assert len(m2_snaps) <= observation._MAX_REPOSITORY_READS
    assert observer.repositories.members(expires_at=int(now[0]) + 600) == frozenset(
        (identity.key, identity.repo, n) for n in new_forty
    )
    state_c2 = store._review_transaction(
        lambda d: d["repository_cache"], expires_at=int(now[0]) + 600,
    )
    validate_state(state_c2, "ns-ado", version=2, activity=True)
    pending_c2 = {
        k[2] for k in observer.repositories.reconcile_pending_keys(expires_at=int(now[0]) + 600)
    }
    # All 400 newly departed old members (#801..#1200) were preserved without dropping any
    # (except any already reconciled during Cycle 2's remaining post-inventory budget).
    assert (set(range(801, 1201)) - set(m2_snaps)) <= pending_c2

    # Audited terminal overflow PR preserves merged=True facts after inventory completes too
    # (never regresses to not_observed), and re-admission clears terminal_reconciliations.
    audit_c2 = repository_audit(
        state_c2, identity, "consumer-1", now=int(now[0]), number=first_drained, activity=True,
    )
    assert audit_c2["pull"]["outcome"] == "terminal"
    assert audit_c2["pull"]["member"] is False
    assert audit_c2["pull"]["facts"]["pr_state"] == "closed"
    assert audit_c2["pull"]["facts"]["merged"] is True

    # Schema validation rejects malformed terminal_reconciliations (empty, unsorted, overlapping,
    # non-terminal state, oversize, invalid sha).
    pending_overlap = state_c2["repositories"][0]["pending_reconciliations"][0]
    for bad_terminal in (
        [],
        [
            {"number": 9001, "observed_at": int(now[0]), "pr_state": "closed", "merged": True, "head_sha": "a" * 40, "base_sha": "b" * 40},
            {"number": 9000, "observed_at": int(now[0]), "pr_state": "closed", "merged": True, "head_sha": "a" * 40, "base_sha": "b" * 40},
        ],
        [{"number": new_forty[0], "observed_at": int(now[0]), "pr_state": "closed", "merged": True, "head_sha": "a" * 40, "base_sha": "b" * 40}],
        [{"number": pending_overlap, "observed_at": int(now[0]), "pr_state": "closed", "merged": True, "head_sha": "a" * 40, "base_sha": "b" * 40}],
        [{"number": 9000, "observed_at": int(now[0]), "pr_state": "open", "merged": False, "head_sha": "a" * 40, "base_sha": "b" * 40}],
        [
            {"number": 10_000 + i, "observed_at": int(now[0]), "pr_state": "closed", "merged": True, "head_sha": "a" * 40, "base_sha": "b" * 40}
            for i in range(MAX_PENDING_RECONCILIATIONS + 1)
        ],
        [{"number": 9000, "observed_at": int(now[0]), "pr_state": "closed", "merged": True, "head_sha": "a" * 257, "base_sha": "b" * 40}],
    ):
        corrupted = copy.deepcopy(state_c2)
        corrupted["repositories"][0]["terminal_reconciliations"] = bad_terminal
        with pytest.raises(ValueError, match="terminal_reconciliations"):
            validate_state(corrupted, "ns-ado", version=2, activity=True)


def test_plans_retains_full_1200_reconciliation_set_for_fair_cursor_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import watch_observer as observation
    from agent_pull_requests.repository_audit import audit as repository_audit
    from agent_pull_requests.repository_contract import MAX_PENDING_RECONCILIATIONS
    from agent_pull_requests.repository_state import validate as validate_state

    script, log, control = _make_native_script(tmp_path)
    expr = _ado_filter()
    identity, binding = _binding(tmp_path, script, log, control, expr=expr)
    now = [1_797_418_800.0]
    store = ReplayStore(
        tmp_path / "store-fair-1200",
        "ns-ado",
        clock=lambda: now[0],
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
    )
    store.provision()
    observer = ReplayObserver(store, bindings=(binding,))
    assert isinstance(observer.repositories, RepositoryProjection)

    # Seed 400 retained departures (#801..#1200, all reconcile_pending=True in row["pulls"])
    # PLUS 800 overflow entries (#1..#800 in pending_reconciliations) = 1,200 reconciliation PRs!
    for batch_idx in range(6):
        start = batch_idx * MAX_PULLS + 1
        nums = list(range(start, start + MAX_PULLS))
        outcome = "partial" if batch_idx in (0, 1, 5) else "complete"
        observer.repositories.apply(
            {
                identity.key: {
                    "outcome": outcome,
                    "numbers": nums,
                    "pages": 1,
                    "error": "" if outcome == "complete" else "page_limit",
                    "filter_revision": expr.revision,
                }
            },
            {(identity.key, identity.repo, n): _snapshot(identity, n) for n in nums},
            expires_at=int(now[0]) + 600,
        )
        now[0] += 5
    # Complete empty scan departs all 400 retained members (#801..#1200) without inventory backpressure.
    observer.repositories.apply(
        {
            identity.key: {
                "outcome": "complete",
                "numbers": [],
                "pages": 1,
                "error": "",
                "filter_revision": expr.revision,
            }
        },
        {},
        expires_at=int(now[0]) + 600,
    )
    state_seeded = store._review_transaction(
        lambda d: d["repository_cache"], expires_at=int(now[0]) + 600,
    )
    validate_state(state_seeded, "ns-ado", version=2, activity=True)
    repo_row = state_seeded["repositories"][0]
    assert len(repo_row["pulls"]) == MAX_PULLS * 2
    assert all(p.get("reconcile_pending") is True for p in repo_row["pulls"])
    assert len(repo_row["pending_reconciliations"]) == MAX_PENDING_RECONCILIATIONS

    # plans() MUST include ALL 1,200 reconciliation entries — including higher-numbered departures > 800!
    planned = observer.repositories.plans(
        {identity.key: {"outcome": "complete", "numbers": []}},
        expires_at=int(now[0]) + 600,
    )
    planned_nums = {key[2] for key in planned}
    assert len(planned_nums) == MAX_PULLS * 2 + MAX_PENDING_RECONCILIATIONS
    assert 1 in planned_nums and 800 in planned_nums
    assert 801 in planned_nums and 1200 in planned_nums

    # Even when PRs #1..#800 persistently return unavailable snapshots (None), fair cursor rotation
    # reaches and reconciles higher-numbered departures (>800) across bounded cycles!
    control.write_text(json.dumps({"outcome": "complete", "pulls": []}), encoding="utf-8")
    attempted_high: list[int] = []

    def _failing_low_ok_high(
        repo: str, number: int, *_args: Any, **_kwargs: Any,
    ) -> PRSnapshot | None:
        if number <= MAX_PENDING_RECONCILIATIONS:
            return None
        attempted_high.append(number)
        return _snapshot(identity, number, pr_state="closed", merged=True)

    monkeypatch.setattr(observation, "fetch_snapshot", _failing_low_ok_high)
    # Place cursor near the 800 boundary and run two bounded cycles: Cycle 1 hits unavailable
    # snapshots on #797..#800 and advances the cursor, and Cycle 2 rotates cleanly into
    # higher-numbered retained departures (#801..#804) without truncating >800 out of the ring!
    observer._repository_reconcile_cursor = MAX_PENDING_RECONCILIATIONS - 4
    now[0] += 10
    res1 = observer.cycle(expires_at=int(now[0]) + 600)
    assert res1["status"] == "observed"
    assert attempted_high == []
    now[0] += 10
    res2 = observer.cycle(expires_at=int(now[0]) + 600)
    assert res2["status"] == "observed"
    assert any(num > MAX_PENDING_RECONCILIATIONS for num in attempted_high)
    assert 801 in attempted_high

    state_after = store._review_transaction(
        lambda d: d["repository_cache"], expires_at=int(now[0]) + 600,
    )
    audit_801 = repository_audit(
        state_after, identity, "consumer-1", now=int(now[0]), number=801, activity=True,
    )["pull"]
    assert audit_801["outcome"] == "observed"
    assert audit_801["facts"]["merged"] is True
    assert audit_801.get("reconcile_pending") is None




