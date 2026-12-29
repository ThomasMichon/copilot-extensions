"""Compact membership crosses native decoding, durable admission and scalar reads."""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import test_snapshot_batch_observer as batch_fixtures

from agent_pull_requests import repository_native, watch_observer
from agent_pull_requests.filtered_state import Authority
from agent_pull_requests.inventory_query_native import PROTOCOL
from agent_pull_requests.native_command import NativeCommandNotStarted, NativeCommandUnavailable
from agent_pull_requests.repository_passive import PassiveRepositoryView
from agent_pull_requests.repository_projection import RepositoryProjection
from agent_pull_requests.snapshot_batch_state import STATE_FIELD, BatchAdmission, BatchDeferral, scope
from agent_pull_requests.watch_observer import ReplayObserver
from agent_pull_requests.watch_provider import decode_snapshot
from agent_pull_requests.watch_replay_store import ReplayStore

Document = dict[str, Any]
native = batch_fixtures.native


def envelope(numbers: list[int]) -> Document:
    return {
        "schema": "agent-worktrees.pr-inventory-query", "version": 1, "profile": "compact-v1",
        "provider": "github", "api_base": "https://api.github.com",
        "endpoint": "https://api.github.com/graphql", "repo": "owner/repository",
        "outcome": "complete", "numbers": numbers, "pages": 1, "error": "",
        "total_count": len(numbers), "max_pages": 4, "max_pulls": 200, "page_size": 50,
        "quota": {"cost": 1, "remaining": 99, "reset_at": "2099-01-01T00:00:00Z"},
        "backoff": None, "credential_acquisitions": 1, "query_attempts": 1,
        "validated_primary_points": 1,
    }


def store_at(root: Path) -> ReplayStore:
    return ReplayStore(
        root, "test", repository_cache=True, repository_continuing=True,
        repository_activity=True, github_snapshot_batches=True,
    )


def setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
    *, clock: Callable[[], float] = time.time, cooldown: int | None = None,
) -> tuple[ReplayStore, ReplayObserver, RepositoryProjection, Document]:
    selected = replace(batch_fixtures.binding(tmp_path), snapshot_batch=None, inventory_query=PROTOCOL)
    identity = selected.repository_identity
    assert identity
    store = ReplayStore(
        tmp_path, "test", clock=clock, repository_cache=True, repository_continuing=True,
        repository_activity=True, github_snapshot_batches=True,
        stale_pending_cooldown_seconds=cooldown,
    )
    store.provision()
    owner = ReplayObserver(store, bindings=(selected,), native_read_concurrency=1)
    assert isinstance(owner.repositories, RepositoryProjection)
    contract = importlib.import_module("agent_worktrees.providers.github_inventory_query").contract()
    control: Document = {"value": envelope([7, 8]), "queries": 0, "snapshots": [], "contract": contract}

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "--contract" in argv:
            value = {
                "protocol": "agent-worktrees.pr-inventory/v1", "providers": ["github", "gitea"],
                "credential": "observe/per-request", "effects": "none",
                "snapshot_request_budget": 64, "snapshot_capture_bytes": 1_048_584,
                "inventory_query": control["contract"],
            }
        else:
            assert argv[1:4] == ["pr-watch", "inventory", identity.repo]
            assert argv[argv.index("--query-profile") + 1] == "compact-v1"
            for name, expected in (("--page-size", "50"), ("--max-pages", "4"), ("--max-pulls", "200")):
                assert argv[argv.index(name) + 1] == expected
            assert 10 <= int(argv[argv.index("--seconds") + 1]) <= 60
            assert not BatchAdmission(store).allowed(
                scope(identity), query=True, expires_at=int(clock()) + 60,
            )
            control["queries"] += 1
            if during_query := control.get("during_query"):
                during_query()
            if control.get("not_started"):
                raise NativeCommandNotStarted("fixture refused before native launch")
            if control.get("cleanup_delayed"):
                raise NativeCommandUnavailable("native read cleanup was delayed")
            value = control["value"]
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    def scalar(_repo: str, number: int, *_args: Any, **_kwargs: Any) -> Any:
        control["snapshots"].append(number)
        return decode_snapshot(native[0](number), identity.repo, number)

    monkeypatch.setattr(repository_native, "run_command", run)
    monkeypatch.setattr(watch_observer, "fetch_snapshot", scalar)
    monkeypatch.setattr(watch_observer, "fetch_inventory", lambda *_a, **_kw: pytest.fail("REST fallback"))
    return store, owner, owner.repositories, control


def test_compact_inventory_drives_scalar_snapshots_and_retains_partial_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    store, owner, projection, control = setup(tmp_path, monkeypatch, native)
    expires = int(time.time()) + 60
    assert owner.cycle(expires_at=expires)["observed"] == 2
    assert control["queries"] == 1 and control["snapshots"] == [7, 8]
    identity = next(iter(owner.bindings.values())).repository_identity
    assert identity
    assert BatchAdmission(store).allowed(scope(identity), query=True, expires_at=expires)
    control["value"] = envelope([9]) | {"outcome": "partial", "total_count": 3, "error": "page-limit"}
    owner.cycle(expires_at=expires)
    pulls = projection.query(identity.key, expires_at=expires)["pulls"]
    assert {row["number"] for row in pulls if row["member"]} == {7, 8, 9}
    assert control["queries"] == 2


@pytest.mark.parametrize("resource", ["graphql-primary", "shared-secondary"])
def test_query_holds_survive_restart_without_blocking_eligible_scalar_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any, resource: str,
) -> None:
    _store, owner, _projection, control = setup(tmp_path, monkeypatch, native)
    control["value"]["backoff"] = {
        "resource": resource, "not_before": time.time() + 3600, "reason": "limited",
    }
    expires = int(time.time()) + 60
    assert owner.cycle(expires_at=expires)["observed"] == (2 if resource == "graphql-primary" else 0)
    restarted = ReplayObserver(store_at(tmp_path), bindings=tuple(owner.bindings.values()))
    assert restarted.cycle(expires_at=expires)["observed"] == (2 if resource == "graphql-primary" else 0)
    assert control["queries"] == 1
    assert control["snapshots"] == ([7, 8, 7, 8] if resource == "graphql-primary" else [])


@pytest.mark.parametrize("defect", ["foreign", "quota", "missing-page", "unknown-send", "cleanup"])
def test_unknown_query_preserves_original_pending_identity_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any, defect: str,
) -> None:
    store, owner, _projection, control = setup(tmp_path, monkeypatch, native)
    if defect == "foreign":
        control["value"]["repo"] = "other/repository"
    elif defect == "quota":
        control["value"]["quota"] = None
    elif defect == "missing-page":
        control["value"]["pages"] = 0
    elif defect == "unknown-send":
        control["value"].update(
            outcome="partial", error="transport-unavailable", total_count=3,
            query_attempts=2, credential_acquisitions=2,
        )
    else:
        control["cleanup_delayed"] = True
    expires = int(time.time()) + 60
    assert owner.cycle(expires_at=expires)["observed"] == 0
    pending = json.loads(store.path.read_bytes())["github_snapshot_batches"]["scopes"][0]["pending"]
    assert pending
    restarted_store = store_at(tmp_path)
    restarted = ReplayObserver(restarted_store, bindings=tuple(owner.bindings.values()))
    assert restarted.cycle(expires_at=expires)["observed"] == 0
    assert control["queries"] == 1 and control["snapshots"] == []
    assert json.loads(store.path.read_bytes())["github_snapshot_batches"]["scopes"][0]["pending"] == pending


def test_inventory_reports_pending_and_recovery_cooldown_without_launching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    now = float(int(time.time()))
    clock = [now]
    store, owner, projection, control = setup(
        tmp_path, monkeypatch, native, clock=lambda: clock[0], cooldown=300,
    )
    identity = next(iter(owner.bindings.values())).repository_identity
    assert identity is not None
    def passive() -> PassiveRepositoryView:
        return PassiveRepositoryView(
            projection, interval=300, batch_keys=frozenset({identity.key}),
        )

    owner.passive_view = passive()
    authority: Authority = {"expires_at": int(now) + 1000, "checkpoint": None}
    assert BatchAdmission(store).begin(scope(identity), **authority) is not None

    for elapsed, reason, limit, retry_at in (
        (10, "native-admission-pending", "unsettled_native_admission", None),
        (301, "native-admission-recovery-cooldown", "native_recovery_cooldown", int(now) + 361),
        (330, "native-admission-recovery-cooldown", "native_recovery_cooldown", int(now) + 361),
    ):
        clock[0] = now + elapsed
        assert owner.cycle(**authority)["unavailable"] == 1
        assert projection.query(identity.key, **authority)["inventory"]["error"] == reason
        coverage, = owner.passive_view.coverage(**authority)
        assert not coverage["complete"]
        assert (coverage["limiting_reason"], coverage["next_eligible_at"]) == (limit, retry_at)
        assert control["queries"] == 0
        recovered, = passive().coverage(**authority)
        assert (recovered["limiting_reason"], recovered["next_eligible_at"]) == (limit, retry_at)

    clock[0] = now + 361
    def check_while_pending() -> None:
        current, = passive().coverage(**authority)
        assert (current["limiting_reason"], current["next_eligible_at"]) == (
            "unsettled_native_admission", None,
        )

    control["during_query"] = check_while_pending
    assert owner.cycle(**authority)["observed"] == 2
    assert control["queries"] == 1
    coverage, = owner.passive_view.coverage(**authority)
    assert coverage["complete"] and coverage["next_eligible_at"] is None

    clock[0] = now + 362
    operation = BatchAdmission(store).begin(scope(identity), **authority)
    assert operation is not None
    BatchAdmission(store).finish(
        scope(identity), operation,
        {"resource": "shared-secondary", "not_before": now + 500, "reason": "secondary"},
        **authority,
    )
    later, = passive().coverage(**authority)
    assert (later["limiting_reason"], later["next_eligible_at"]) == (
        "provider_throttle", int(now) + 500,
    )


def test_repeated_unknown_inventory_exhausts_recovery_slots_without_losing_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    clock = [float(int(time.time()))]
    store, owner, projection, control = setup(
        tmp_path, monkeypatch, native, clock=lambda: clock[0], cooldown=300,
    )
    identity = next(iter(owner.bindings.values())).repository_identity
    assert identity is not None
    key = scope(identity)
    other_scope = scope(replace(identity, account="other-account"))
    owner.passive_view = PassiveRepositoryView(
        projection, interval=300, batch_keys=frozenset({identity.key}),
    )
    admission = BatchAdmission(store)
    unknown = envelope([7, 8]) | {
        "outcome": "partial", "error": "transport-unavailable", "total_count": 3,
        "query_attempts": 2, "credential_acquisitions": 2,
    }

    def cycle() -> Document:
        return owner.cycle(expires_at=int(clock[0]) + 60)

    def batch() -> Document:
        document: dict[str, Document] = json.loads(store.path.read_bytes())
        return document[STATE_FIELD]

    pending_tokens = []
    for count in range(65):
        control["cleanup_delayed"] = count % 2 == 0
        control["value"] = unknown
        assert cycle()["observed"] == 0
        assert control["queries"] == count + 1 and not control["snapshots"]
        row, = batch()["scopes"]
        assert row["key"] == key and row["pending"]
        pending_tokens.append(row["pending"])
        if count >= 63:
            expires = int(clock[0]) + 60
            coverage, = owner.passive_view.coverage(expires_at=expires, checkpoint=None)
            assert coverage["snapshot_recovery_slots_remaining"] == 64 - count
            assert not coverage["complete"] and coverage["next_eligible_at"] is None
            if count == 64:
                assert coverage["limiting_reason"] == "snapshot_recovery_capacity"
            before = (store.path.stat().st_ino, store.path.read_bytes())
            assert admission.begin_outcome(other_scope, expires_at=expires) == BatchDeferral(
                "native-admission-recovery-capacity",
            )
            assert (store.path.stat().st_ino, store.path.read_bytes()) == before
            assert admission.allowed(other_scope, query=False, expires_at=expires)
            assert not admission.allowed(other_scope, query=True, expires_at=expires)
        if count < 64:
            clock[0] += 301
            assert cycle()["observed"] == 0
            assert control["queries"] == count + 1
            assert [r["pending"] for r in batch()["recoveries"]] == pending_tokens
            clock[0] += 60

    assert len(set(pending_tokens)) == 65
    state = batch()
    recovery_ids = [r["recovery_id"] for r in state["recoveries"]]
    assert len(set(recovery_ids)) == 64
    assert [r["pending"] for r in state["recoveries"]] == pending_tokens[:64]
    assert {r["disposition"] for r in state["recoveries"]} == {"outcome-unknown"}

    # Past cooldown on the 65th unknown inventory, automatic stale-pending recovery
    # archives all 64 prior receipts to generation 1 and restores 63 active slots.
    from agent_pull_requests import snapshot_batch_recovery as recovery
    clock[0] += 301
    assert cycle()["observed"] == 0
    assert control["queries"] == 65 and not control["snapshots"]
    assert (tmp_path / recovery.RECOVERY_ARCHIVE_FILE).is_file()
    archived = json.loads((tmp_path / recovery.RECOVERY_ARCHIVE_FILE).read_bytes())
    assert [r["pending"] for r in archived["recoveries"]] == pending_tokens[:64]
    after_rotate = batch()
    assert [r["pending"] for r in after_rotate["recoveries"]] == [pending_tokens[64]]
    assert projection.query(identity.key, expires_at=int(clock[0]) + 60)["inventory"]["error"] == (
        "native-admission-recovery-cooldown"
    )
    coverage, = owner.passive_view.coverage(expires_at=int(clock[0]) + 60, checkpoint=None)
    assert coverage["snapshot_recovery_slots_remaining"] == 63

    # After the 60s post-recovery backoff elapses, observation resumes automatically.
    clock[0] += 60
    assert cycle()["observed"] == 0
    assert control["queries"] == 66 and not control["snapshots"]


def test_inventory_slides_archive_window_past_max_archive_generations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    """When MAX_ARCHIVE_GENERATIONS is reached, automatic recovery slides the window
    to the next generation, prunes superseded generation 1, and resumes observation."""
    from agent_pull_requests import snapshot_batch_recovery as recovery

    monkeypatch.setattr(recovery, "MAX_RECOVERIES", 1)
    monkeypatch.setattr(recovery, "MAX_ARCHIVE_GENERATIONS", 1)
    clock = [float(int(time.time()))]
    store, owner, projection, control = setup(
        tmp_path, monkeypatch, native, clock=lambda: clock[0], cooldown=300,
    )
    identity = next(iter(owner.bindings.values())).repository_identity
    assert identity is not None
    unknown = envelope([7, 8]) | {
        "outcome": "partial", "error": "transport-unavailable", "total_count": 3,
        "query_attempts": 2, "credential_acquisitions": 2,
    }
    control["value"] = unknown

    def cycle() -> Document:
        return owner.cycle(expires_at=int(clock[0]) + 60)

    # 1st unknown -> fills active ledger (1/1) after cooldown.
    assert cycle()["observed"] == 0
    clock[0] += 301
    assert cycle()["observed"] == 0
    clock[0] += 60
    # 2nd unknown -> archives generation 1 (1/1 archive cap) after cooldown.
    assert cycle()["observed"] == 0
    clock[0] += 301
    assert cycle()["observed"] == 0
    assert (tmp_path / recovery.RECOVERY_ARCHIVE_FILE).is_file()
    clock[0] += 60
    # 3rd unknown -> slides past MAX_ARCHIVE_GENERATIONS=1 to generation 2, prunes gen 1.
    assert cycle()["observed"] == 0
    assert control["queries"] == 3 and not control["snapshots"]
    clock[0] += 301
    assert cycle()["observed"] == 0
    assert control["queries"] == 3 and not control["snapshots"]
    assert not (tmp_path / recovery.RECOVERY_ARCHIVE_FILE).exists()
    assert recovery.archive_path_for_generation(tmp_path, 2).is_file()
    assert projection.query(
        identity.key, expires_at=int(clock[0]) + 60,
    )["inventory"]["error"] == "native-admission-recovery-cooldown"
    clock[0] += 60
    assert cycle()["observed"] == 0
    assert control["queries"] == 4 and not control["snapshots"]


@pytest.mark.parametrize("refusal", ["local", "prefix", "credential"])
def test_known_prelaunch_refusal_releases_only_its_unsent_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any, refusal: str,
) -> None:
    store, owner, _projection, control = setup(tmp_path, monkeypatch, native)
    if refusal == "local":
        control["not_started"] = True
    else:
        acquisition = int(refusal == "credential")
        control["value"].update(
            outcome="unavailable",
            error="no-query-launched" if acquisition else "owner-prelaunch-refused",
            numbers=[], pages=0, total_count=None, quota=None,
            credential_acquisitions=acquisition, query_attempts=acquisition,
            validated_primary_points=0,
        )
    expires = int(time.time()) + 60
    assert owner.cycle(expires_at=expires)["observed"] == 0
    identity = next(iter(owner.bindings.values())).repository_identity
    assert identity
    assert BatchAdmission(store).allowed(scope(identity), query=True, expires_at=expires)
    assert control["queries"] == 1


def test_old_provider_refuses_optional_syntax_before_query_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    store, owner, _projection, control = setup(tmp_path, monkeypatch, native)
    control["contract"] = None
    with pytest.raises(repository_native.RepositoryNativeUnsupported):
        owner.cycle(expires_at=int(time.time()) + 60)
    assert control["queries"] == 0 and control["snapshots"] == []
    assert json.loads(store.path.read_bytes())["github_snapshot_batches"]["scopes"] == []


def test_compact_selection_requires_the_unfiltered_persistent_owner(tmp_path: Path) -> None:
    selected = replace(batch_fixtures.binding(tmp_path), snapshot_batch=None, inventory_query=PROTOCOL)
    with pytest.raises(ValueError, match="persistent owner"):
        ReplayObserver(ReplayStore(tmp_path, "test", repository_cache=True), bindings=(selected,))
    store = store_at(tmp_path)
    store.repository_filtered = True
    with pytest.raises(ValueError, match="unfiltered"):
        ReplayObserver(store, bindings=(selected,))


def test_short_cycle_refuses_before_creating_a_pending_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    store, owner, _projection, control = setup(tmp_path, monkeypatch, native)
    assert owner.cycle(expires_at=int(time.time()) + 5)["observed"] == 0
    assert control["queries"] == 0
    assert json.loads(store.path.read_bytes())["github_snapshot_batches"]["scopes"] == []


def test_actual_native_child_observes_admission_and_fixed_compact_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    from agent_pull_requests.native_command import run_observation_command
    store, owner, projection, control = setup(tmp_path, monkeypatch, native)
    child = tmp_path / "inventory.py"
    child.write_text(
        'import json,sys\nfrom pathlib import Path\n'
        'state, contract, value = sys.argv[1:4]\nargs=sys.argv[4:]\n'
        'assert args[:2] == ["pr-watch", "inventory"]\n'
        'if "--contract" in args:\n'
        ' print(json.dumps({"protocol":"agent-worktrees.pr-inventory/v1",'
        '"providers":["github"],"credential":"observe/per-request","effects":"none",'
        '"snapshot_request_budget":64,"snapshot_capture_bytes":1048584,'
        '"inventory_query":json.loads(contract)}))\n'
        'else:\n'
        ' assert args[2] == "owner/repository"\n'
        ' assert args[args.index("--query-profile")+1] == "compact-v1"\n'
        ' assert args[args.index("--page-size")+1] == "50"\n'
        ' assert args[args.index("--max-pages")+1] == "4"\n'
        ' assert args[args.index("--max-pulls")+1] == "200"\n'
        ' assert json.loads(Path(state).read_bytes())["github_snapshot_batches"]["scopes"][0]["pending"]\n'
        ' print(value)\n'
    )
    selected = replace(next(iter(owner.bindings.values())), prefix=(
        sys.executable, str(child), str(store.path), json.dumps(control["contract"]),
        json.dumps(control["value"]),
    ))
    monkeypatch.setattr(repository_native, "run_command", run_observation_command)
    actual = ReplayObserver(store, bindings=(selected,))
    expires = int(time.time()) + 60
    assert actual.cycle(expires_at=expires)["observed"] == 2
    assert projection.query(selected.account, expires_at=expires)["inventory"]["outcome"] == "complete"
    assert control["snapshots"] == [7, 8]
    assert json.loads(store.path.read_bytes())["github_snapshot_batches"]["scopes"][0]["pending"] is None
