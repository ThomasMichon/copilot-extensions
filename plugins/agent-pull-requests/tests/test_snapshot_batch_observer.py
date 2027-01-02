"""Real scalar serialization crosses batch decoding, projection and replay."""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from single_instance_lease import OperationOwnershipError

from agent_pull_requests import repository_native, snapshot_batch_native, watch_observer
from agent_pull_requests.repository_contract import RepositoryIdentity
from agent_pull_requests.repository_projection import RepositoryProjection
from agent_pull_requests.snapshot_batch_state import PROTOCOL, BatchAdmission, scope
from agent_pull_requests.watch_observer import NativeObservationBinding, ReplayObserver
from agent_pull_requests.watch_replay import ConsumerScope
from agent_pull_requests.watch_replay_store import ReplayStore

Document = dict[str, Any]


@pytest.fixture
def native(monkeypatch: pytest.MonkeyPatch) -> Any:
    root = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(root / "plugins/agent-worktrees/src"))
    serializer = importlib.import_module("agent_worktrees.pr_snapshot_payload")
    snapshots = importlib.import_module("agent_worktrees.pr_snapshot")
    contract = importlib.import_module("agent_worktrees.providers.github_batch_query").contract()
    def payload(number: int, *, closed: bool = False) -> Document:
        snapshot = snapshots.PRSnapshot(
            pr_state="closed" if closed else "open", merged=closed,
            head_sha="a" * 40, base_sha="b" * 40, base_ref="dev",
            checks_state="none", checks_complete=True, reviews_complete=True,
            author="author", title="Example", updated_at="2026-01-01T00:00:00Z",
            reviews=(snapshots.Review(
                4294967301, "APPROVED", "reviewer", "2026-01-01T00:00:00Z", "a" * 40,
            ),),
        )
        return dict(serializer.snapshot_payload(
            snapshot, "owner/repository", number, "github", "https://api.github.com",
        ))
    return payload, contract


def binding(root: Path) -> NativeObservationBinding:
    identity = RepositoryIdentity("test", "github", "https://api.github.com", "reader", "owner/repository")
    return NativeObservationBinding(
        identity.key, identity.repo, sys.executable, (sys.executable,),
        (sys.executable,), identity, str(root / "native.json"), PROTOCOL,
    )


def envelope(payload: Any, numbers: tuple[int, ...], *, missing: int = 0, closed: bool = False) -> Document:
    return {
        "schema": "agent-worktrees.pr-snapshot-batch", "version": 1,
        "provider": "github", "api_base": "https://api.github.com",
        "endpoint": "https://api.github.com/graphql", "repo": "owner/repository",
        "results": [{
            "pr": n, "outcome": "unavailable" if n == missing else "complete",
            "reason": "provider-member-error" if n == missing else "",
            "snapshot": None if n == missing else payload(n, closed=closed),
        } for n in numbers], "quota": {"cost": 1, "remaining": 99, "reset_at": "2099-01-01T00:00:00Z"},
        "backoff": None, "credential_acquisitions": 1, "query_attempts": 1,
        "validated_primary_points": 1, "stop_reason": "",
    }


def setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> tuple[ReplayStore, ReplayObserver, RepositoryProjection, list[tuple[int, ...]], Document]:
    payload, contract = native
    selected = binding(tmp_path)
    store = ReplayStore(
        tmp_path, "test", repository_cache=True, repository_continuing=True,
        repository_activity=True, github_snapshot_batches=True,
    )
    store.provision()
    owner = ReplayObserver(store, bindings=(selected,), native_read_concurrency=2)
    assert isinstance(owner.repositories, RepositoryProjection)
    calls: list[tuple[int, ...]] = []
    control: Document = {"numbers": list(range(1, 41)), "missing": 0, "closed": False, "inventories": 0}
    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "--contract" in argv:
            value = {
                "protocol": "agent-worktrees.pr-inventory/v1", "providers": ["github", "gitea"],
                "credential": "observe/per-request", "effects": "none",
                "snapshot_request_budget": 64, "snapshot_capture_bytes": 1_048_584,
                "snapshot_batch": contract,
            }
        elif argv[1:3] == ["pr-watch", "inventory"]:
            value = {
                "schema": "agent-worktrees.pr-inventory", "version": 1, "provider": "github",
                "api_base": "https://github.com", "repo": "owner/repository",
                "outcome": "complete", "numbers": control["numbers"], "pages": 1,
                "error": "", "max_pages": 4, "max_pulls": 200,
            }
        else:
            assert argv[1:3] == ["pr-watch", "snapshot-batch"]
            numbers = tuple(int(n) for n in argv[4:argv.index("--config")])
            calls.append(numbers)
            value = envelope(payload, numbers, missing=control["missing"], closed=control["closed"])
            if control.get("backoff"):
                value["backoff"] = control["backoff"]
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")
    monkeypatch.setattr(repository_native, "run_command", run)
    def inventory(*_args: Any, **_kwargs: Any) -> Document:
        control["inventories"] += 1
        return {"outcome": "complete", "numbers": control["numbers"], "pages": 1, "error": ""}
    monkeypatch.setattr(watch_observer, "fetch_inventory", inventory)
    monkeypatch.setattr(watch_observer, "fetch_snapshot", lambda *_a, **_kw: pytest.fail("scalar replay"))
    return store, owner, owner.repositories, calls, control


def test_actual_serializer_decoder_fair_selection_projection_and_unchanged_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    store, owner, projection, calls, control = setup(tmp_path, monkeypatch, native)
    expires = int(time.time()) + 60
    assert owner.cycle(expires_at=expires)["observed"] == 32
    assert [len(call) for call in calls] == [10, 10, 10, 2]
    assert [n for call in calls for n in call] == list(range(1, 33))
    identity = binding(tmp_path).repository_identity
    assert identity
    first = projection.query(identity.key, number=1, expires_at=expires)["pulls"][0]
    assert first["facts"]["reviews"][0]["id"] == 4294967301
    assert first["facts"]["reviews"][0]["submitted_at"] == "2026-01-01T00:00:00Z"
    assert first["facts"]["head_sha"] == "a" * 40 and first["member"]
    before = len(json.loads(store.path.read_bytes())["repository_cache"]["events"])
    owner.cycle(expires_at=expires)
    assert [n for call in calls[4:] for n in call][:8] == list(range(33, 41))
    control["numbers"] = [1]
    owner.cycle(expires_at=expires)
    count = len(json.loads(store.path.read_bytes())["repository_cache"]["events"])
    owner.cycle(expires_at=expires)
    assert len(json.loads(store.path.read_bytes())["repository_cache"]["events"]) == count
    assert count > before


def test_partial_results_retain_facts_and_terminal_closes_only_its_registered_watch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    store, owner, projection, calls, control = setup(tmp_path, monkeypatch, native)
    expires = int(time.time()) + 60
    control["numbers"] = [1, 2]
    owner.cycle(expires_at=expires)
    identity = binding(tmp_path).repository_identity
    assert identity
    selected_scope = ConsumerScope("consumer", identity.key, identity.repo)
    for number in (1, 2):
        store.execute(selected_scope, "register", {
            "request_id": str(number), "issued_at": store.clock(), "number": number, "until": ("merged",),
        }, expires_at=expires)
    control.update(missing=2, closed=True)
    assert owner.cycle(expires_at=expires)["unavailable"] == 1
    pulls = projection.query(identity.key, expires_at=expires)["pulls"]
    assert pulls[0]["facts"]["merged"] and not pulls[1]["facts"]["merged"]
    assert pulls[1]["error"] == "snapshot_unavailable"
    events = store.execute(selected_scope, "pending", {}, expires_at=expires)["events"]
    assert len(events) == 1 and events[0]["number"] == 1
    assert calls == [(1, 2), (1, 2)]


@pytest.mark.parametrize("change", ["missing", "foreign", "duplicate", "quota", "incomplete"])
def test_malformed_native_envelope_remains_unresolved_without_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any, change: str,
) -> None:
    store, owner, _projection, _calls, control = setup(tmp_path, monkeypatch, native)
    control["numbers"] = [1, 2]
    value = envelope(native[0], (1, 2))
    if change == "missing":
        value["results"].pop()
    elif change == "foreign":
        value["results"][0]["snapshot"]["api_base"] = "https://foreign.example"
    elif change == "duplicate":
        value["results"][1]["pr"] = 1
    elif change == "quota":
        value["backoff"] = {"resource": "shared-secondary", "not_before": True, "reason": "throttled"}
    else:
        value["results"][0]["snapshot"]["checks_complete"] = False
    def invoke(*_args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        kwargs["on_admitted"]()
        return subprocess.CompletedProcess([], 0, json.dumps(value), "")
    monkeypatch.setattr(snapshot_batch_native, "_invoke", invoke)
    assert owner.cycle(expires_at=int(time.time()) + 60)["observed"] == 0
    identity = binding(tmp_path).repository_identity
    assert identity
    assert not BatchAdmission(store).allowed(scope(identity), query=False, expires_at=int(time.time()) + 60)


def test_selected_old_provider_refuses_before_inventory_or_acquisition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    _store, owner, _projection, _calls, _control = setup(tmp_path, monkeypatch, native)
    native[1].pop("protocol")
    monkeypatch.setattr(watch_observer, "fetch_inventory", lambda *_a, **_kw: pytest.fail("inventory"))
    with pytest.raises(repository_native.RepositoryNativeUnsupported):
        owner.cycle(expires_at=int(time.time()) + 60)
    assert replace(binding(tmp_path), snapshot_batch=None).snapshot_batch is None


def test_batch_metadata_cannot_admit_an_unqualified_scalar_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    store, _owner, _projection, _calls, _control = setup(tmp_path, monkeypatch, native)
    legacy = NativeObservationBinding("reader", "owner/repository", sys.executable)
    with pytest.raises(ValueError, match="full identities"):
        ReplayObserver(store, bindings=(legacy,))


def test_provider_without_shared_config_origin_support_refuses_before_acquisition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    _store, owner, _projection, _calls, _control = setup(tmp_path, monkeypatch, native)
    native[1].pop("source_config_api_bases")
    monkeypatch.setattr(watch_observer, "fetch_inventory", lambda *_a, **_kw: pytest.fail("inventory"))
    with pytest.raises(repository_native.RepositoryNativeUnsupported):
        owner.cycle(expires_at=int(time.time()) + 60)


@pytest.mark.parametrize("replacement", [None, "", "legacy-rollup/v0", 1])
def test_provider_without_app_free_check_identity_refuses_before_acquisition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any, replacement: object,
) -> None:
    store, owner, _projection, _calls, control = setup(tmp_path, monkeypatch, native)
    if replacement is None:
        native[1].pop("check_identity")
    else:
        native[1]["check_identity"] = replacement
    monkeypatch.setattr(watch_observer, "fetch_inventory", lambda *_a, **_kw: pytest.fail("inventory"))
    with pytest.raises(repository_native.RepositoryNativeUnsupported):
        owner.cycle(expires_at=int(time.time()) + 60)
    # Scalar rollback still works against an older provider lacking check_identity.
    control["numbers"] = [1]
    scalar_calls: list[int] = []
    def scalar(_repo: str, number: int, *_args: Any, **_kwargs: Any) -> Any:
        from agent_pull_requests.watch_provider import decode_snapshot
        scalar_calls.append(number)
        return decode_snapshot(native[0](number) | {"api_base": "https://github.com"}, "owner/repository", number)
    monkeypatch.setattr(watch_observer, "fetch_inventory", lambda *_a, **_kw: {
        "outcome": "complete", "numbers": [1], "pages": 1, "error": "",
    })
    monkeypatch.setattr(watch_observer, "fetch_snapshot", scalar)
    rolled_back = ReplayObserver(store, bindings=(replace(binding(tmp_path), snapshot_batch=None),))
    assert rolled_back.cycle(expires_at=int(time.time()) + 60)["observed"] == 1
    assert scalar_calls == [1]


def test_stop_retains_actual_join_and_unresolved_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from agent_pull_requests.watch_replay_store import ReplayCallerExpired
    store, owner, _projection, _calls, control = setup(tmp_path, monkeypatch, native)
    control["numbers"] = [1, 2]
    entered, release, stop = threading.Event(), threading.Event(), threading.Event()
    def acquire(*_args: Any, **kwargs: Any) -> Any:
        kwargs["on_admitted"](kwargs["deadline"] - 3)
        entered.set()
        assert release.wait(5)
        kwargs["checkpoint"]()
    monkeypatch.setattr(snapshot_batch_native, "acquire_outcome", acquire)
    def check() -> None:
        if stop.is_set():
            raise ReplayCallerExpired("withdrawn")
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(owner.cycle, expires_at=int(time.time()) + 60, checkpoint=check)
        assert entered.wait(5)
        stop.set()
        assert not result.done()
        release.set()
        with pytest.raises(ReplayCallerExpired):
            result.result(5)
    identity = binding(tmp_path).repository_identity
    assert identity
    assert not BatchAdmission(store).allowed(scope(identity), query=False, expires_at=int(time.time()) + 60)


@pytest.mark.parametrize("resource", ["graphql-primary", "shared-secondary"])
def test_observer_enforces_persisted_resource_scope_and_rollback_without_erasing_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any, resource: str,
) -> None:
    store, owner, projection, calls, control = setup(tmp_path, monkeypatch, native)
    control["numbers"] = [1, 2]
    expires = int(time.time()) + 60
    control["backoff"] = {"resource": resource, "not_before": time.time() + 3600, "reason": "limited"}
    assert owner.cycle(expires_at=expires)["observed"] == 2
    identity = binding(tmp_path).repository_identity
    assert identity
    before = projection.query(identity.key, number=1, expires_at=expires)["pulls"][0]["facts"]
    assert owner.cycle(expires_at=expires)["observed"] == 0
    assert len(calls) == 1
    assert control["inventories"] == (2 if resource == "graphql-primary" else 1)
    assert projection.query(identity.key, number=1, expires_at=expires)["pulls"][0]["facts"] == before
    scalar_calls: list[int] = []
    def scalar(_repo: str, number: int, *_args: Any, **_kwargs: Any) -> Any:
        from agent_pull_requests.watch_provider import decode_snapshot
        scalar_calls.append(number)
        return decode_snapshot(native[0](number) | {"api_base": "https://github.com"}, identity.repo, number)
    monkeypatch.setattr(watch_observer, "fetch_snapshot", scalar)
    rolled_back = ReplayObserver(store, bindings=(replace(binding(tmp_path), snapshot_batch=None),))
    result = rolled_back.cycle(expires_at=expires)
    assert result["observed"] == (2 if resource == "graphql-primary" else 0)
    assert scalar_calls == ([1, 2] if resource == "graphql-primary" else [])


def test_mixed_bindings_keep_batch_and_scalar_evidence_separate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    store, _owner, _projection, calls, control = setup(tmp_path, monkeypatch, native)
    control["numbers"] = [1, 2]
    github = binding(tmp_path)
    identity = RepositoryIdentity("test", "gitea", "https://forge.example", "other", github.repo)
    gitea = NativeObservationBinding(
        identity.key, identity.repo, sys.executable, (sys.executable,),
        (sys.executable,), identity, str(tmp_path / "gitea.json"),
    )
    scalar_calls: list[str] = []
    def scalar(_repo: str, number: int, *_args: Any, **kwargs: Any) -> Any:
        from agent_pull_requests.watch_provider import decode_snapshot
        scalar_calls.append(kwargs["config_file"])
        payload = native[0](number) | {"provider": "gitea", "api_base": identity.endpoint}
        return decode_snapshot(payload, identity.repo, number)
    monkeypatch.setattr(watch_observer, "fetch_snapshot", scalar)
    owner = ReplayObserver(store, bindings=(github, gitea))
    assert owner.cycle(expires_at=int(time.time()) + 60)["observed"] == 4
    assert calls == [(1, 2)] and scalar_calls == [gitea.inventory_config] * 2


def test_selected_members_pack_across_scalar_departures_without_changing_fair_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    store, _owner, _projection, calls, control = setup(tmp_path, monkeypatch, native)
    github = binding(tmp_path)
    identity = RepositoryIdentity("test", "gitea", "https://forge.example", "other", github.repo)
    gitea = NativeObservationBinding(
        identity.key, identity.repo, sys.executable, (sys.executable,),
        (sys.executable,), identity, str(tmp_path / "gitea.json"),
    )
    departures = [101, 102, 103, 104]
    scalar_calls: list[int] = []

    def inventory(selected: NativeObservationBinding, **_kwargs: Any) -> Document:
        return {
            "outcome": "complete", "numbers": control["numbers"] if selected == github else departures,
            "pages": 1, "error": "",
        }

    def scalar(_repo: str, number: int, *_args: Any, **_kwargs: Any) -> Any:
        from agent_pull_requests.watch_provider import decode_snapshot
        scalar_calls.append(number)
        payload = native[0](number) | {"provider": "gitea", "api_base": identity.endpoint}
        return decode_snapshot(payload, identity.repo, number)

    monkeypatch.setattr(watch_observer, "fetch_inventory", inventory)
    monkeypatch.setattr(watch_observer, "fetch_snapshot", scalar)
    owner = ReplayObserver(store, bindings=(github, gitea), native_read_concurrency=1)
    expires = int(time.time()) + 60
    owner.cycle(expires_at=expires)
    assert scalar_calls == departures
    departures = []
    calls.clear()
    scalar_calls.clear()
    start = owner._repository_cursor % 40
    rotated = control["numbers"][start:] + control["numbers"][:start]
    assert owner.cycle(expires_at=expires)["observed"] == 32
    assert [len(call) for call in calls] == [10, 10, 8]
    assert [n for call in calls for n in call] == rotated[:28]
    assert scalar_calls == [101, 102, 103, 104]
    assert owner._repository_cursor == start + 28
    assert owner._repository_reconcile_cursor == 4
    assert isinstance(owner.repositories, RepositoryProjection) and github.repository_identity
    assert owner.repositories.members(expires_at=expires) == {
        (github.account, github.repo, number) for number in control["numbers"]
    }


@pytest.mark.parametrize("selected", [False, True])
def test_membership_hint_is_omitted_for_ordinary_calls_and_scalar_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any, selected: bool,
) -> None:
    from agent_pull_requests import snapshot_batch_observer
    store, _owner, _projection, _calls, _control = setup(tmp_path, monkeypatch, native)
    configured = binding(tmp_path)
    if not selected:
        configured = replace(configured, snapshot_batch=None)
    owner = ReplayObserver(store, bindings=(configured,))
    kwargs_seen: list[Document] = []

    def consume(*_args: Any, **kwargs: Any) -> Document:
        kwargs_seen.append(kwargs)
        return {"status": "observed", "observed": 0, "unavailable": 0, "unbound": 0}

    monkeypatch.setattr(snapshot_batch_observer, "consume", consume)
    expires = int(time.time()) + 60
    owner._consume([], expires_at=expires, checkpoint=None)
    members = {(configured.account, configured.repo, 1)}
    owner._consume([], member_keys=members, cache_keys=members, expires_at=expires, checkpoint=None)
    assert "member_keys" not in kwargs_seen[0]
    assert ("member_keys" in kwargs_seen[1]) is selected
    if selected:
        assert kwargs_seen[1]["member_keys"] == members


def test_withdrawn_registration_cannot_be_revived_or_replaced_by_completed_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    store, owner, _projection, _calls, control = setup(tmp_path, monkeypatch, native)
    control["numbers"] = [1]
    expires = int(time.time()) + 60
    identity = binding(tmp_path).repository_identity
    assert identity
    selected_scope = ConsumerScope("consumer", identity.key, identity.repo)
    original = {"request_id": "original", "issued_at": store.clock(), "number": 1, "until": ("merged",)}
    receipt = store.execute(selected_scope, "register", original, expires_at=expires)
    def acquire(selected: NativeObservationBinding, numbers: tuple[int, ...], **_kwargs: Any) -> Any:
        _kwargs["on_admitted"](_kwargs["deadline"] - 3)
        store.execute(selected_scope, "cancel", {
            "request_id": original["request_id"], "issued_at": original["issued_at"],
            "registration_id": receipt["registration_id"],
        }, expires_at=expires)
        store.execute(selected_scope, "register", {
            "request_id": "replacement", "issued_at": store.clock(), "number": 1, "until": ("merged",),
        }, expires_at=expires)
        return (
            *snapshot_batch_native.decode(
                json.dumps(envelope(native[0], numbers, closed=True)), selected, numbers,
            ),
            False,
        )
    monkeypatch.setattr(snapshot_batch_native, "acquire_outcome", acquire)
    owner.cycle(expires_at=expires)
    assert store.execute(selected_scope, "pending", {}, expires_at=expires)["events"] == []


def test_actual_native_process_prefix_carries_batch_into_existing_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    from agent_pull_requests.native_command import run_observation_command
    store, _owner, _projection, _calls, control = setup(tmp_path, monkeypatch, native)
    control["numbers"] = [1, 2]
    script, packet, log = (tmp_path / name for name in ("native.py", "packet.json", "calls.json"))
    packet.write_text(json.dumps({
        "contract": native[1], "result": envelope(native[0], (1, 2)),
    }))
    script.write_text('''import json,sys
from pathlib import Path
packet=json.loads(Path(sys.argv[1]).read_text());args=sys.argv[3:]
if args==["pr-watch","inventory","--contract","--json"]:
 print(json.dumps({"protocol":"agent-worktrees.pr-inventory/v1","providers":["github"],
  "credential":"observe/per-request","effects":"none","snapshot_request_budget":64,
  "snapshot_capture_bytes":1048584,"snapshot_batch":packet["contract"]}))
elif args[:3]==["pr-watch","inventory","owner/repository"]:
 print(json.dumps({"schema":"agent-worktrees.pr-inventory","version":1,"provider":"github",
  "api_base":"https://github.com","repo":"owner/repository","outcome":"complete",
  "numbers":[1,2],"pages":1,"error":"","max_pages":4,"max_pulls":200}))
else:
 assert args[:5]==["pr-watch","snapshot-batch","owner/repository","1","2"]
 assert "--config" in args and "--credential-command" in args and args[-1]=="--json"
 assert 1<=int(args[args.index("--seconds")+1])<=60
 assert args[args.index("--max-credential-requests")+1]=="64"
 Path(sys.argv[2]).write_text(json.dumps(args))
 print(json.dumps(packet["result"]))
''')
    selected = replace(binding(tmp_path), prefix=(sys.executable, str(script), str(packet), str(log)))
    monkeypatch.setattr(repository_native, "run_command", run_observation_command)
    monkeypatch.setattr(watch_observer, "fetch_inventory", repository_native.inventory)
    owner = ReplayObserver(store, bindings=(selected,))
    assert owner.cycle(expires_at=int(time.time()) + 60)["observed"] == 2
    assert json.loads(log.read_bytes())[3:5] == ["1", "2"]
    assert isinstance(owner.repositories, RepositoryProjection) and selected.repository_identity
    pulls = owner.repositories.query(
        selected.repository_identity.key, expires_at=int(time.time()) + 60,
    )["pulls"]
    assert [row["number"] for row in pulls if row["facts"] is not None] == [1, 2]


def test_snapshot_batch_can_publish_its_result_after_waiting_for_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    now = 100.0
    deadline = 160.0

    def admitted(_cutoff: float) -> None:
        nonlocal now
        now += 5.0

    def child(argv: list[str], *, timeout: float, budget: Any) -> subprocess.CompletedProcess[str]:
        child_seconds = int(argv[argv.index("--seconds") + 1])
        outer_stop = min(now + timeout, budget.execution_deadline)
        # The child starts its clock after startup and then has to emit the result.
        if now + 1.5 + child_seconds >= outer_stop:
            raise subprocess.TimeoutExpired(argv, timeout)
        assert argv[argv.index("--max-credential-requests") + 1] == "64"
        assert budget.deadline == deadline - 1 and budget.cleanup_reserve == 2
        return subprocess.CompletedProcess(argv, 0, json.dumps(envelope(native[0], (1,))), "")

    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(snapshot_batch_native, "time", clock)
    monkeypatch.setattr(repository_native, "time", clock)
    monkeypatch.setattr(repository_native, "run_command", child)
    snapshots, backoff, settled, deferred = snapshot_batch_native.acquire_outcome(
        binding(tmp_path), (1,), checkpoint=lambda: None, deadline=deadline, on_admitted=admitted,
    )
    assert snapshots[1] is not None and backoff is None and settled and not deferred


def test_unrepresentable_pr_does_not_poison_valid_siblings_or_reserve_unknown_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    store, owner, _projection, calls, control = setup(tmp_path, monkeypatch, native)
    control["numbers"] = [1, 2_147_483_648]
    expires = int(time.time()) + 60
    assert owner.cycle(expires_at=expires)["observed"] == 1
    assert calls == [(1,)]
    identity = binding(tmp_path).repository_identity
    assert identity
    assert BatchAdmission(store).allowed(scope(identity), query=True, expires_at=expires)


@pytest.mark.parametrize("seconds", [1, 4, 20, snapshot_batch_native.MINIMUM_QUERY_SECONDS + 2])
def test_expired_local_budget_never_leaves_a_pending_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any, seconds: int,
) -> None:
    from agent_pull_requests.snapshot_batch_observer import _read
    from agent_pull_requests.watch_replay import ObservationTarget
    store, owner, _projection, calls, _control = setup(tmp_path, monkeypatch, native)
    selected = binding(tmp_path)
    target = ObservationTarget(selected.account, selected.repo, 1, frozenset())
    assert _read(
        owner, (target,), selected, stopped=threading.Event(),
        expires_at=int(time.time()) + 60, checkpoint=None, deadline=time.monotonic() + seconds,
    ) == [(target, None)]
    assert not calls and selected.repository_identity
    assert BatchAdmission(store).allowed(
        scope(selected.repository_identity), query=True, expires_at=int(time.time()) + 60,
    )


@pytest.mark.parametrize("reason", [
    "credential-or-transport-unavailable", "invalid-provider-evidence",
    "provider-unavailable", "operation-budget-exhausted", "synthetic-private-detail",
])
def test_valid_failure_envelope_cannot_clear_an_unknown_provider_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any, reason: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, owner, _projection, _calls, control = setup(tmp_path, monkeypatch, native)
    control["numbers"] = [1, 2]
    value = envelope(native[0], (1, 2), missing=2)
    value["stop_reason"] = reason
    def invoke(*_args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        kwargs["on_admitted"]()
        return subprocess.CompletedProcess([], 0, json.dumps(value), "")
    monkeypatch.setattr(snapshot_batch_native, "_invoke", invoke)
    assert owner.cycle(expires_at=int(time.time()) + 60)["observed"] == 1
    identity = binding(tmp_path).repository_identity
    assert identity
    assert not BatchAdmission(store).allowed(
        scope(identity), query=False, expires_at=int(time.time()) + 60,
    )
    expected = "unclassified" if reason == "synthetic-private-detail" else reason
    assert f"stage=native-result reason={expected} attempts=1" in caplog.text
    assert "synthetic-private-detail" not in caplog.text


@pytest.mark.parametrize(("failure", "expected"), [
    ("timeout", "stage=native-process reason=native-wall-timeout"),
    ("exit", "stage=native-result reason=child-nonzero"),
    ("decode", "stage=native-result reason=invalid-envelope"),
    ("settlement", "stage=settlement reason=not-confirmed"),
    ("ownership", "stage=settlement reason=not-confirmed"),
])
def test_batch_failure_reports_its_boundary_without_disclosing_child_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any, failure: str, expected: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, owner, _projection, _calls, control = setup(tmp_path, monkeypatch, native)
    control["numbers"] = [1, 2]
    original = cast(
        Callable[..., subprocess.CompletedProcess[str]], getattr(repository_native, "run_command"),
    )
    settlement_error = {
        "settlement": OSError, "ownership": OperationOwnershipError,
    }.get(failure)

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "snapshot-batch" not in argv or settlement_error is not None:
            return original(argv, **kwargs)
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, 60, stderr="synthetic-private-detail")
        return subprocess.CompletedProcess(
            argv, int(failure == "exit"), "synthetic-private-detail", "synthetic-private-detail",
        )

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        assert settlement_error is not None
        raise settlement_error("synthetic-private-detail")

    monkeypatch.setattr(repository_native, "run_command", run)
    if settlement_error is not None:
        monkeypatch.setattr(BatchAdmission, "finish", refuse)
        with pytest.raises(settlement_error):
            owner.cycle(expires_at=int(time.time()) + 60)
    else:
        assert owner.cycle(expires_at=int(time.time()) + 60)["unavailable"] == 2
    identity = binding(tmp_path).repository_identity
    assert identity is not None
    assert not BatchAdmission(store).allowed(
        scope(identity), query=True, expires_at=int(time.time()) + 60,
    )
    assert expected in caplog.text and "synthetic-private-detail" not in caplog.text


@pytest.mark.parametrize("endpoint", ["https://github.com", "https://api.github.com"])
def test_native_inventory_web_origin_reaches_batch_projection_without_rekeying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any, endpoint: str,
) -> None:
    store, _owner, _projection, calls, control = setup(tmp_path, monkeypatch, native)
    control["numbers"] = [1, 2]
    selected = binding(tmp_path)
    assert selected.repository_identity
    identity = replace(selected.repository_identity, endpoint=endpoint)
    selected = replace(selected, account=identity.key, repository_identity=identity)
    monkeypatch.setattr(watch_observer, "fetch_inventory", repository_native.inventory)
    owner = ReplayObserver(store, bindings=(selected,))
    assert owner.cycle(expires_at=int(time.time()) + 60)["observed"] == 2
    assert isinstance(owner.repositories, RepositoryProjection)
    result = owner.repositories.query(identity.key, expires_at=int(time.time()) + 60)
    assert result["inventory"]["outcome"] == "complete"
    assert [row["number"] for row in result["pulls"] if row["member"] and row["facts"]] == [1, 2]
    assert calls == [(1, 2)]


# The second case leaves a positive budget that is still below the launch floor.
@pytest.mark.parametrize("advance", [1, -10])
def test_native_cutoff_is_rechecked_after_actual_replay_lock_contention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any, advance: int,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from agent_pull_requests import snapshot_batch_state
    from agent_pull_requests.snapshot_batch_observer import _read
    from agent_pull_requests.watch_replay import ObservationTarget
    store, owner, _projection, calls, _control = setup(tmp_path, monkeypatch, native)
    selected = binding(tmp_path)
    target = ObservationTarget(selected.account, selected.repo, 1, frozenset())
    deadline = time.monotonic() + 35
    native_clock = [time.monotonic()]
    monkeypatch.setattr(snapshot_batch_state, "monotonic", lambda: native_clock[0])
    attempted = threading.Event()
    original_lock = store._lock
    def contended_lock() -> Any:
        attempted.set()
        return original_lock()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with original_lock():
            monkeypatch.setattr(store, "_lock", contended_lock)
            future = pool.submit(
                _read, owner, (target,), selected, stopped=threading.Event(),
                expires_at=int(time.time()) + 60, checkpoint=None, deadline=deadline,
            )
            assert attempted.wait(5)
            native_clock[0] = deadline + advance
        assert future.result(5) == [(target, None)]
    assert not calls
    assert json.loads(store.path.read_bytes())["github_snapshot_batches"]["scopes"] == []


@pytest.mark.parametrize("refusal", ["proven-prelaunch", "admission-commit-delay", "opaque-sdk-timeout"])
def test_only_proven_local_prelaunch_refusal_releases_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any, refusal: str,
) -> None:
    from agent_pull_requests import native_command
    from agent_pull_requests.snapshot_batch_observer import _read
    from agent_pull_requests.watch_replay import ObservationTarget
    store, owner, _projection, _calls, _control = setup(tmp_path, monkeypatch, native)
    selected = binding(tmp_path)
    target = ObservationTarget(selected.account, selected.repo, 1, frozenset())
    deadline = time.monotonic() + 35
    entered: list[bool] = []
    def sdk(*_args: Any, **_kwargs: Any) -> Any:
        entered.append(True)
        raise subprocess.TimeoutExpired([], 30)
    monkeypatch.setattr(native_command, "run_caller_owned", sdk)
    monkeypatch.setattr(repository_native, "run_command", native_command.run_observation_command)
    if refusal == "proven-prelaunch":
        monkeypatch.setattr(native_command, "time", SimpleNamespace(monotonic=lambda: deadline + 1))
    elif refusal == "admission-commit-delay":
        begin = BatchAdmission.begin

        def reserve_then_age(self: BatchAdmission, *args: Any, **kwargs: Any) -> str | None:
            operation = begin(self, *args, **kwargs)
            assert operation is not None
            monkeypatch.setattr(
                snapshot_batch_native, "time",
                SimpleNamespace(monotonic=lambda: deadline - 3 - snapshot_batch_native.MINIMUM_QUERY_SECONDS),
            )
            return operation

        monkeypatch.setattr(BatchAdmission, "begin", reserve_then_age)
    assert _read(
        owner, (target,), selected, stopped=threading.Event(),
        expires_at=int(time.time()) + 60, checkpoint=None, deadline=deadline,
    ) == [(target, None)]
    assert entered == ([True] if refusal == "opaque-sdk-timeout" else [])
    assert selected.repository_identity
    assert BatchAdmission(store).allowed(
        scope(selected.repository_identity), query=False, expires_at=int(time.time()) + 60,
    ) == (refusal != "opaque-sdk-timeout")


@pytest.mark.parametrize("damage", ["none", "ordinary-failure", "attempt", "quota", "completed"])
def test_selected_prefix_can_report_proven_no_start_without_inventing_provider_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any, damage: str,
) -> None:
    store, owner, _projection, _calls, control = setup(tmp_path, monkeypatch, native)
    control["numbers"] = [1, 2]
    value = envelope(native[0], (1, 2))
    for row in value["results"]:
        row.update(outcome="unavailable", reason="owner-allowance-denied", snapshot=None)
    value.update(
        stop_reason="owner-prelaunch-refused", quota=None, backoff=None,
        credential_acquisitions=0, query_attempts=0, validated_primary_points=0,
    )
    if damage == "ordinary-failure":
        value["stop_reason"] = "operation-budget-exhausted"
    elif damage == "attempt":
        value["query_attempts"] = 1
    elif damage == "quota":
        value["quota"] = {"cost": 1, "remaining": 99, "reset_at": "2099-01-01T00:00:00Z"}
    elif damage == "completed":
        value["results"][0].update(outcome="complete", reason="", snapshot=native[0](1))
    reads: list[bool] = []
    def invoke(*_args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        kwargs["on_admitted"]()
        reads.append(True)
        return subprocess.CompletedProcess([], 0, json.dumps(value), "")
    monkeypatch.setattr(snapshot_batch_native, "_invoke", invoke)
    expires = int(time.time()) + 60
    owner.cycle(expires_at=expires)
    assert reads == [True]
    identity = binding(tmp_path).repository_identity
    assert identity
    assert BatchAdmission(store).allowed(scope(identity), query=False, expires_at=expires) == (damage == "none")
    if damage == "none":
        owner.cycle(expires_at=expires)
        assert reads == [True, True]


def test_prelaunch_refusal_preserves_cached_facts_stops_scope_tail_and_resumes_fair_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    store, owner, projection, _calls, control = setup(tmp_path, monkeypatch, native)
    control["numbers"] = list(range(1, 26))
    identity = binding(tmp_path).repository_identity
    assert identity
    expires = int(time.time()) + 60
    # Cycle 1 succeeds on all 25 members so every member has clean cached facts.
    assert owner.cycle(expires_at=expires)["observed"] == 25
    assert all(row["error"] == "" for row in projection.query(identity.key, expires_at=expires)["pulls"])

    # Cycle 2: first batch (1..10) succeeds, second batch (11..20) gets owner-prelaunch-refused.
    # Third batch (21..25) must not even be invoked in Cycle 2; 11..25 keep error == ""
    # and Cycle 3 resumes cleanly at 11 without skipping 11..25.
    batches_seen: list[tuple[int, ...]] = []
    refuse_second = [True]

    def invoke(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        kwargs["on_admitted"]()
        nums = tuple(int(n) for n in argv[4:argv.index("--config")])
        batches_seen.append(nums)
        if refuse_second[0] and len(batches_seen) == 2:
            value = envelope(native[0], nums)
            for row in value["results"]:
                row.update(outcome="unavailable", reason="owner-allowance-denied", snapshot=None)
            value.update(
                stop_reason="owner-prelaunch-refused", quota=None, backoff=None,
                credential_acquisitions=0, query_attempts=0, validated_primary_points=0,
            )
        else:
            value = envelope(native[0], nums)
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    monkeypatch.setattr(snapshot_batch_native, "_invoke", invoke)
    assert owner.cycle(expires_at=expires)["observed"] == 10
    # Batch 3 (21..25) was skipped cleanly after batch 2's prelaunch refusal.
    assert batches_seen == [tuple(range(1, 11)), tuple(range(11, 21))]
    pulls = {
        row["number"]: row
        for after in (0, 16)
        for row in projection.query(identity.key, after=after, limit=16, expires_at=expires)["pulls"]
    }
    assert all(pulls[n]["error"] == "" and pulls[n]["facts"] is not None for n in range(1, 26))
    # Cycle 3 must resume right at PR #11 (the first deferred member), never skipping 11..25.
    refuse_second[0] = False
    batches_seen.clear()
    assert owner.cycle(expires_at=expires)["observed"] == 25
    assert batches_seen[0] == tuple(range(11, 21))
    assert batches_seen[1] == (21, 22, 23, 24, 25, 1, 2, 3, 4, 5)
    assert batches_seen[2] == (6, 7, 8, 9, 10)


def test_first_batch_prelaunch_refusal_does_not_skip_first_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    store, owner, _projection, _calls, control = setup(tmp_path, monkeypatch, native)
    control["numbers"] = list(range(1, 16))
    expires = int(time.time()) + 60
    refuse = [True]
    seen: list[tuple[int, ...]] = []

    def invoke(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        kwargs["on_admitted"]()
        nums = tuple(int(n) for n in argv[4:argv.index("--config")])
        seen.append(nums)
        value = envelope(native[0], nums)
        if refuse[0]:
            for row in value["results"]:
                row.update(outcome="unavailable", reason="owner-allowance-denied", snapshot=None)
            value.update(
                stop_reason="owner-prelaunch-refused", quota=None, backoff=None,
                credential_acquisitions=0, query_attempts=0, validated_primary_points=0,
            )
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    monkeypatch.setattr(snapshot_batch_native, "_invoke", invoke)
    assert owner.cycle(expires_at=expires)["observed"] == 0
    assert seen == [tuple(range(1, 11))]
    refuse[0] = False
    seen.clear()
    assert owner.cycle(expires_at=expires)["observed"] == 15
    assert seen == [tuple(range(1, 11)), (11, 12, 13, 14, 15)]


def test_watched_prelaunch_refusal_shares_cycle_deferral_and_keeps_scalar_same_scope_eligible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    store, _owner, _projection, _calls, _control = setup(tmp_path, monkeypatch, native)
    batch_a = binding(tmp_path)
    assert batch_a.repository_identity
    id_b = RepositoryIdentity("test", "github", "https://api.github.com", "reader", "owner/other-batch")
    batch_b = NativeObservationBinding(
        id_b.key, id_b.repo, sys.executable, (sys.executable,),
        (sys.executable,), id_b, str(tmp_path / "b.json"), PROTOCOL,
    )
    id_scalar = RepositoryIdentity("test", "github", "https://api.github.com", "reader", "owner/scalar-repo")
    scalar_gh = NativeObservationBinding(
        id_scalar.key, id_scalar.repo, sys.executable, (sys.executable,),
        (sys.executable,), id_scalar, str(tmp_path / "s.json"), None,
    )
    owner = ReplayObserver(store, bindings=(batch_a, batch_b, scalar_gh), native_read_concurrency=1)
    expires = int(time.time()) + 60
    # Register a watch on batch_a PR #1 so it runs in the watched pass first.
    watch_scope = ConsumerScope("consumer", batch_a.account, batch_a.repo)
    store.execute(watch_scope, "register", {
        "request_id": "w1", "issued_at": store.clock(), "number": 1, "until": ("merged",),
    }, expires_at=expires)
    # Also persist a GraphQL-primary hold in one sub-test? First verify prelaunch refusal on watched PR #1
    # suppresses batch_a's repository pass AND batch_b (same GitHub scope), while scalar_gh still runs.
    monkeypatch.setattr(watch_observer, "fetch_inventory", lambda b, **_kw: {
        "outcome": "complete", "numbers": [1, 2], "pages": 1, "error": "",
    })
    batch_invokes: list[tuple[str, tuple[int, ...]]] = []

    def invoke(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        kwargs["on_admitted"]()
        repo = argv[3]
        nums = tuple(int(n) for n in argv[4:argv.index("--config")])
        batch_invokes.append((repo, nums))
        value = envelope(native[0], nums) | {"repo": repo}
        for row in value["results"]:
            row.update(outcome="unavailable", reason="owner-allowance-denied", snapshot=None)
        value.update(
            stop_reason="owner-prelaunch-refused", quota=None, backoff=None,
            credential_acquisitions=0, query_attempts=0, validated_primary_points=0,
        )
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    scalar_reads: list[tuple[str, int]] = []

    def scalar(repo: str, number: int, *_args: Any, **_kwargs: Any) -> Any:
        from agent_pull_requests.watch_provider import decode_snapshot
        scalar_reads.append((repo, number))
        return decode_snapshot(
            native[0](number) | {"repo": repo, "api_base": "https://github.com"}, repo, number,
        )

    monkeypatch.setattr(snapshot_batch_native, "_invoke", invoke)
    monkeypatch.setattr(watch_observer, "fetch_snapshot", scalar)
    assert owner.cycle(expires_at=expires)["observed"] == 2
    # Watched PR #1 refused once; neither batch_a repo pass nor batch_b retried in this cycle.
    assert batch_invokes == [("owner/repository", (1,))]
    # Scalar binding sharing the exact same GitHub account/API scope was NOT skipped.
    assert scalar_reads == [("owner/scalar-repo", 1), ("owner/scalar-repo", 2)]

    # Verify a GraphQL-primary hold withholding batch_a still permits scalar_gh in the same cycle.
    batch_invokes.clear()
    scalar_reads.clear()
    admission = BatchAdmission(store)
    scope_key = scope(batch_a.repository_identity)
    op = admission.begin(scope_key, expires_at=expires, checkpoint=None, native_deadline=time.monotonic() + 30)
    assert op is not None
    admission.finish(
        scope_key, op, {"resource": "graphql-primary", "not_before": time.time() + 3600, "reason": "primary"},
        expires_at=expires, checkpoint=None,
    )
    assert owner.cycle(expires_at=expires)["observed"] == 2
    assert batch_invokes == []
    assert scalar_reads == [("owner/scalar-repo", 1), ("owner/scalar-repo", 2)]


def test_repeated_deferred_scope_does_not_starve_other_scopes_beyond_member_or_reconcile_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    store, _owner, _projection, _calls, _control = setup(tmp_path, monkeypatch, native)
    github = binding(tmp_path)
    gitea_id = next(
        candidate
        for idx in range(100)
        if (candidate := RepositoryIdentity("test", "gitea", "https://forge.example", f"other-{idx}", "owner/gitea-repo")).key
        > github.account
    )
    gitea = NativeObservationBinding(
        gitea_id.key, gitea_id.repo, sys.executable, (sys.executable,),
        (sys.executable,), gitea_id, str(tmp_path / "gitea.json"), None,
    )
    # Ensure github sorts BEFORE gitea so github fills the initial 32-member and 4-reconcile windows.
    assert github.account < gitea.account
    owner = ReplayObserver(store, bindings=(github, gitea), native_read_concurrency=1)
    expires = int(time.time()) + 60

    inv_numbers: dict[str, list[int]] = {
        github.repo: list(range(1, 41)),  # 40 > 32 member window
        gitea.repo: [101, 102, 103, 104, 105],
    }
    monkeypatch.setattr(watch_observer, "fetch_inventory", lambda b, **_kw: {
        "outcome": "complete", "numbers": list(inv_numbers[b.repo]), "pages": 1, "error": "",
    })
    refuse_github = [True]
    github_seen: list[tuple[int, ...]] = []
    gitea_seen: list[int] = []

    def invoke(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        kwargs["on_admitted"]()
        nums = tuple(int(n) for n in argv[4:argv.index("--config")])
        github_seen.append(nums)
        value = envelope(native[0], nums)
        if refuse_github[0]:
            for row in value["results"]:
                row.update(outcome="unavailable", reason="owner-allowance-denied", snapshot=None)
            value.update(
                stop_reason="owner-prelaunch-refused", quota=None, backoff=None,
                credential_acquisitions=0, query_attempts=0, validated_primary_points=0,
            )
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    def scalar(repo: str, number: int, *_args: Any, **_kwargs: Any) -> Any:
        from agent_pull_requests.watch_provider import decode_snapshot
        gitea_seen.append(number)
        closed = number not in inv_numbers[repo]
        payload = native[0](number, closed=closed) | {
            "provider": "gitea", "api_base": gitea_id.endpoint, "repo": repo,
        }
        return decode_snapshot(payload, repo, number)

    monkeypatch.setattr(snapshot_batch_native, "_invoke", invoke)
    monkeypatch.setattr(watch_observer, "fetch_snapshot", scalar)

    # Cycle 1: github fills 32-member window and defers at PR #1.
    assert owner.cycle(expires_at=expires)["observed"] == 0
    assert github_seen == [tuple(range(1, 11))]
    assert gitea_seen == []
    # Cycle 2: even while github stays deferred, cursor advances to gitea so gitea is NOT starved!
    github_seen.clear()
    assert owner.cycle(expires_at=expires)["observed"] == 5
    assert gitea_seen == [101, 102, 103, 104, 105]
    assert github_seen == [tuple(range(1, 11))]

    # Now verify reconcile window (>4): depart 6 github PRs and 3 gitea PRs while github stays deferred.
    inv_numbers[github.repo] = list(range(7, 41))
    inv_numbers[gitea.repo] = [104, 105]
    gitea_seen.clear()
    # Within two cycles, all 3 departed gitea PRs (101, 102, 103) must reconcile despite github deferring.
    owner.cycle(expires_at=expires)
    owner.cycle(expires_at=expires)
    assert {101, 102, 103}.issubset(set(gitea_seen))

    # When github recovers, it resumes at its saved deferred members without starving.
    refuse_github[0] = False
    github_seen.clear()
    assert owner.cycle(expires_at=expires)["observed"] > 0
    assert any(7 in batch for batch in github_seen)


def test_caller_expiry_after_first_batch_deferral_preserves_retry_position(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    from agent_pull_requests.watch_replay_store import ReplayCallerExpired

    store, owner, _projection, _calls, control = setup(tmp_path, monkeypatch, native)
    control["numbers"] = list(range(1, 16))
    expires = int(time.time()) + 60
    refuse = [True]
    expire_after_deferral = [False]
    seen: list[tuple[int, ...]] = []

    def invoke(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        kwargs["on_admitted"]()
        nums = tuple(int(n) for n in argv[4:argv.index("--config")])
        seen.append(nums)
        value = envelope(native[0], nums)
        if refuse[0]:
            for row in value["results"]:
                row.update(outcome="unavailable", reason="owner-allowance-denied", snapshot=None)
            value.update(
                stop_reason="owner-prelaunch-refused", quota=None, backoff=None,
                credential_acquisitions=0, query_attempts=0, validated_primary_points=0,
            )
            expire_after_deferral[0] = True
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    original_sweep = store.sweep_timeouts

    def sweep_after_deferral(*args: Any, **kwargs: Any) -> Any:
        if expire_after_deferral[0]:
            raise ReplayCallerExpired("expired after deferral")
        return original_sweep(*args, **kwargs)

    monkeypatch.setattr(snapshot_batch_native, "_invoke", invoke)
    monkeypatch.setattr(store, "sweep_timeouts", sweep_after_deferral)
    with pytest.raises(ReplayCallerExpired):
        owner.cycle(expires_at=expires)
    assert seen == [tuple(range(1, 11))]

    # Retained observer must resume at PR #1, not advance to PR #2.
    refuse[0] = False
    expire_after_deferral[0] = False
    seen.clear()
    assert owner.cycle(expires_at=expires)["observed"] == 15
    assert seen == [tuple(range(1, 11)), (11, 12, 13, 14, 15)]


def test_caller_expiry_during_withheld_admission_preserves_first_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    from agent_pull_requests.watch_replay_store import ReplayCallerExpired

    store, owner, _projection, calls, control = setup(tmp_path, monkeypatch, native)
    control["numbers"] = list(range(1, 16))
    expires = int(time.time()) + 60
    identity = binding(tmp_path).repository_identity
    assert identity
    # Place a primary hold so admission.begin() returns None (_AdmissionWithheld),
    # then raise ReplayCallerExpired inside _read_outcome's post-withhold check().
    admission = BatchAdmission(store)
    scope_key = scope(identity)
    op = admission.begin(scope_key, expires_at=expires, checkpoint=None, native_deadline=time.monotonic() + 30)
    assert op is not None
    admission.finish(
        scope_key, op, {"resource": "graphql-primary", "not_before": time.time() + 3600, "reason": "primary"},
        expires_at=expires, checkpoint=None,
    )
    expire_now = [False]
    orig_begin = BatchAdmission.begin

    def begin_then_expire(self: BatchAdmission, *args: Any, **kwargs: Any) -> Any:
        out = orig_begin(self, *args, **kwargs)
        if out is None:
            expire_now[0] = True
        return out

    monkeypatch.setattr(BatchAdmission, "begin", begin_then_expire)
    with pytest.raises(ReplayCallerExpired):
        owner.cycle(
            expires_at=expires,
            checkpoint=lambda: (_ for _ in ()).throw(ReplayCallerExpired("expired")) if expire_now[0] else None,
        )
    # Clear primary hold for the next cycle (advance clock past not_before).
    expire_now[0] = False
    calls.clear()
    future_now = int(time.time()) + 7200
    monkeypatch.setattr(store, "clock", lambda: future_now)
    assert owner.cycle(expires_at=future_now + 60)["observed"] == 15
    assert calls == [tuple(range(1, 11)), (11, 12, 13, 14, 15)]


def test_interrupted_resumed_retry_cycle_preserves_first_unfinished_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    from agent_pull_requests.watch_replay_store import ReplayCallerExpired

    store, owner, _projection, _calls, control = setup(tmp_path, monkeypatch, native)
    control["numbers"] = list(range(1, 65))
    expires = int(time.time()) + 60
    mode = ["defer_second"]
    seen: list[tuple[int, ...]] = []
    interrupt_after_first_batch = [False]

    def invoke(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        kwargs["on_admitted"]()
        nums = tuple(int(n) for n in argv[4:argv.index("--config")])
        seen.append(nums)
        value = envelope(native[0], nums)
        if mode[0] == "defer_second" and len(seen) == 2:
            for row in value["results"]:
                row.update(outcome="unavailable", reason="owner-allowance-denied", snapshot=None)
            value.update(
                stop_reason="owner-prelaunch-refused", quota=None, backoff=None,
                credential_acquisitions=0, query_attempts=0, validated_primary_points=0,
            )
        elif mode[0] == "interrupt_after_first" and len(seen) == 1:
            interrupt_after_first_batch[0] = True
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    original_sweep = store.sweep_timeouts

    def sweep(*args: Any, **kwargs: Any) -> Any:
        if interrupt_after_first_batch[0]:
            raise ReplayCallerExpired("interrupted after first resumed batch")
        return original_sweep(*args, **kwargs)

    monkeypatch.setattr(snapshot_batch_native, "_invoke", invoke)
    monkeypatch.setattr(store, "sweep_timeouts", sweep)

    # Cycle 1: #1..10 succeed, #11..20 defer -> saves resume at #11.
    assert owner.cycle(expires_at=expires)["observed"] == 10
    assert seen == [tuple(range(1, 11)), tuple(range(11, 21))]

    # Cycle 2 (resumed from #11 with 32-member window #11..42):
    # #11..20 complete, then ReplayCallerExpired interrupts before #21..42 run.
    mode[0] = "interrupt_after_first"
    seen.clear()
    with pytest.raises(ReplayCallerExpired):
        owner.cycle(expires_at=expires)
    assert seen == [tuple(range(11, 21))]

    # Cycle 3 must resume at #21 (first unfinished), NOT skip to #43!
    mode[0] = "normal"
    interrupt_after_first_batch[0] = False
    seen.clear()
    assert owner.cycle(expires_at=expires)["observed"] == 32
    assert seen[0] == tuple(range(21, 31))
    assert seen[1] == tuple(range(31, 41))


def test_transient_value_error_recovers_after_opt_in_cooldown_and_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    payload, contract = native
    clock = [1000.]
    selected = binding(tmp_path)
    store = ReplayStore(
        tmp_path, "test", clock=lambda: clock[0], repository_cache=True,
        repository_continuing=True, repository_activity=True,
        github_snapshot_batches=True, stale_pending_cooldown_seconds=300,
    )
    store.provision()
    owner = ReplayObserver(store, bindings=(selected,), native_read_concurrency=1)
    fail_once = [True]
    batch_calls: list[tuple[int, ...]] = []

    def invoke(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "--contract" in argv:
            value: Document = {
                "protocol": "agent-worktrees.pr-inventory/v1", "providers": ["github", "gitea"],
                "credential": "observe/per-request", "effects": "none",
                "snapshot_request_budget": 64, "snapshot_capture_bytes": 1_048_584,
                "snapshot_batch": contract,
            }
        elif argv[1:3] == ["pr-watch", "inventory"]:
            value = {
                "schema": "agent-worktrees.pr-inventory", "version": 1, "provider": "github",
                "api_base": "https://github.com", "repo": "owner/repository",
                "outcome": "complete", "numbers": [1], "pages": 1,
                "error": "", "max_pages": 4, "max_pulls": 200,
            }
        else:
            assert argv[1:3] == ["pr-watch", "snapshot-batch"]
            numbers = tuple(int(n) for n in argv[4:argv.index("--config")])
            batch_calls.append(numbers)
            if fail_once[0]:
                fail_once[0] = False
                return subprocess.CompletedProcess(argv, 0, "truncated-not-json", "")
            value = envelope(payload, numbers)
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    monkeypatch.setattr(repository_native, "run_command", invoke)

    # Cycle 1 at t=1000: transient ValueError leaves pending fence in place.
    assert owner.cycle(expires_at=5000)["observed"] == 0
    assert batch_calls == [(1,)]
    doc = json.loads(store.path.read_bytes())
    assert doc["github_snapshot_batches_version"] == 1
    assert doc["github_snapshot_batches"]["scopes"][0]["pending"] is not None

    # Cycle 2 at t=1299 (before cooldown): still fenced, no re-probe.
    clock[0] = 1299.
    assert owner.cycle(expires_at=5000)["observed"] == 0
    assert batch_calls == [(1,)]

    # Cycle 3 at t=1300 (cooldown reached): recovers fence to v2 with outcome-unknown
    # and enforces 60s secondary_until backoff, so cycle 3 itself still withholds probing.
    clock[0] = 1300.
    assert owner.cycle(expires_at=5000)["observed"] == 0
    assert batch_calls == [(1,)]
    doc = json.loads(store.path.read_bytes())
    assert doc["github_snapshot_batches_version"] == 2
    assert len(doc["github_snapshot_batches"]["recoveries"]) == 1
    assert doc["github_snapshot_batches"]["recoveries"][0]["disposition"] == "outcome-unknown"
    assert doc["github_snapshot_batches"]["scopes"][0]["pending"] is None
    assert doc["github_snapshot_batches"]["scopes"][0]["secondary_until"] == 1360.

    # Cycle 4 at t=1360 (after backoff): re-probes and observes PR #1 cleanly.
    clock[0] = 1360.
    assert owner.cycle(expires_at=5000)["observed"] == 1
    assert batch_calls == [(1,), (1,)]

    # Cycle 5 at t=1400 with full active ledger (MAX_RECOVERIES=1): a second transient
    # error leaves a pending fence; past cooldown, the observer automatically archives
    # the full ledger to snapshot-query-recoveries.json and restores observation after backoff.
    from agent_pull_requests import snapshot_batch_recovery
    monkeypatch.setattr(snapshot_batch_recovery, "MAX_RECOVERIES", 1)
    fail_once[0] = True
    clock[0] = 1400.
    assert owner.cycle(expires_at=5000)["observed"] == 0
    assert batch_calls == [(1,), (1,), (1,)]

    # Cycle 6 at t=1700 (cooldown reached on full active ledger): archives gen 1 & applies backoff.
    clock[0] = 1700.
    assert owner.cycle(expires_at=5000)["observed"] == 0
    assert batch_calls == [(1,), (1,), (1,)]
    assert (tmp_path / snapshot_batch_recovery.RECOVERY_ARCHIVE_FILE).is_file()
    doc2 = json.loads(store.path.read_bytes())
    assert len(doc2["github_snapshot_batches"]["recoveries"]) == 1
    assert doc2["github_snapshot_batches"]["scopes"][0]["pending"] is None
    assert doc2["github_snapshot_batches"]["scopes"][0]["secondary_until"] == 1760.

    # Cycle 7 at t=1760 (after backoff): observation resumes automatically without manual stop.
    clock[0] = 1760.
    assert owner.cycle(expires_at=5000)["observed"] == 1
    assert batch_calls == [(1,), (1,), (1,), (1,)]


def test_encoded_sizes_and_facts_upper_bound_preserve_exact_limits() -> None:
    from agent_pull_requests.repository_state import encoded_sizes
    from agent_pull_requests.repository_state import facts as validate_facts

    state = {
        "repositories": [],
        "registrations": [{"registration_id": "r1", "consumer": "c", "target": "t"}],
        "events": [{"sequence": 1, "kind": "change"}],
        "next_sequence": 2,
    }
    total, payload = encoded_sizes(state)
    expected_total = len(json.dumps(state, allow_nan=False).encode())
    expected_payload = len(json.dumps({**state, "registrations": []}, allow_nan=False).encode())
    assert (total, payload) == (expected_total, expected_payload)

    base_facts = {
        "provider": "github",
        "pr_state": "open",
        "merged": False,
        "head_sha": "a" * 40,
        "base_ref": "main",
        "base_sha": "b" * 40,
        "mergeable": True,
        "checks_state": "success",
        "checks_complete": True,
        "title": "normal title",
        "draft": False,
        "author": "alice",
        "reviews": [],
        "check_failures": [],
        "fingerprints": None,
    }
    validate_facts(base_facts)
    oversized = {**base_facts, "title": "x" * 66_000}
    with pytest.raises(ValueError, match="byte bound"):
        validate_facts(oversized)
    # Non-BMP characters encode to 12 bytes (\uXXXX\uXXXX) under default json.dumps.
    emoji_oversized = {**base_facts, "title": "\U0001f680" * 6_000}
    with pytest.raises(ValueError, match="byte bound"):
        validate_facts(emoji_oversized)
    # Unbounded integer review IDs can push serialized facts past 65,536 bytes.
    huge_id_review = {
        "id": 10**66_000, "state": "APPROVED", "user": "bob",
        "commit_id": "a" * 40, "dismissed": False,
    }
    with pytest.raises(ValueError):
        validate_facts({**base_facts, "reviews": [huge_id_review]})
    # Moderate multi-thousand-digit review IDs (within Python's str limit) must
    # still trigger exact validation and fail when combined size > 65,536 bytes.
    many_big_reviews = [
        {
            "id": 10**4000, "state": "APPROVED", "user": "bob",
            "commit_id": "a" * 40, "dismissed": False,
        }
        for _ in range(18)
    ]
    with pytest.raises(ValueError, match="byte bound"):
        validate_facts({**base_facts, "reviews": many_big_reviews})


def test_snapshot_batch_commits_multi_pr_group_in_single_apply_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    payload, contract = native
    clock = [1000.0]
    selected = binding(tmp_path)
    store = ReplayStore(
        tmp_path, "test", clock=lambda: clock[0],
        repository_cache=True, repository_continuing=True, repository_activity=True,
        github_snapshot_batches=True,
    )
    store.provision()
    owner = ReplayObserver(store, bindings=(selected,), native_read_concurrency=1)

    def invoke(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "--contract" in argv:
            value: Document = {
                "protocol": "agent-worktrees.pr-inventory/v1", "providers": ["github", "gitea"],
                "credential": "observe/per-request", "effects": "none",
                "snapshot_request_budget": 64, "snapshot_capture_bytes": 1_048_584,
                "snapshot_batch": contract,
            }
        elif argv[1:3] == ["pr-watch", "inventory"]:
            value = {
                "schema": "agent-worktrees.pr-inventory", "version": 1, "provider": "github",
                "api_base": "https://github.com", "repo": "owner/repository",
                "outcome": "complete", "numbers": [1, 2, 3, 4, 5], "pages": 1,
                "error": "", "max_pages": 4, "max_pulls": 200,
            }
        else:
            assert argv[1:3] == ["pr-watch", "snapshot-batch"]
            numbers = tuple(int(n) for n in argv[4:argv.index("--config")])
            value = envelope(payload, numbers)
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    monkeypatch.setattr(repository_native, "run_command", invoke)
    apply_snapshot_counts: list[int] = []
    from agent_pull_requests.repository_projection import RepositoryProjection

    assert isinstance(owner.repositories, RepositoryProjection)
    real_apply = owner.repositories.apply_facts

    def counted_apply(inventories: Any, snapshots: Any, **kw: Any) -> Any:
        if snapshots:
            apply_snapshot_counts.append(len(snapshots))
        return real_apply(inventories, snapshots, **kw)

    monkeypatch.setattr(owner.repositories, "apply_facts", counted_apply)
    result = owner.cycle(expires_at=5000)
    assert result["observed"] == 5
    # All 5 PRs returned in one batch must commit in ONE apply_facts call, not 5.
    assert apply_snapshot_counts == [5]


def test_snapshot_batch_falls_back_to_per_pr_commits_on_backpressure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    from agent_pull_requests.repository_contract import RepositoryBackpressure
    from agent_pull_requests.repository_projection import RepositoryProjection

    payload, contract = native
    clock = [1000.0]
    selected = binding(tmp_path)
    store = ReplayStore(
        tmp_path, "test", clock=lambda: clock[0],
        repository_cache=True, repository_continuing=True, repository_activity=True,
        github_snapshot_batches=True,
    )
    store.provision()
    owner = ReplayObserver(store, bindings=(selected,), native_read_concurrency=1)

    def invoke(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "--contract" in argv:
            value: Document = {
                "protocol": "agent-worktrees.pr-inventory/v1", "providers": ["github", "gitea"],
                "credential": "observe/per-request", "effects": "none",
                "snapshot_request_budget": 64, "snapshot_capture_bytes": 1_048_584,
                "snapshot_batch": contract,
            }
        elif argv[1:3] == ["pr-watch", "inventory"]:
            value = {
                "schema": "agent-worktrees.pr-inventory", "version": 1, "provider": "github",
                "api_base": "https://github.com", "repo": "owner/repository",
                "outcome": "complete", "numbers": [1, 2, 3], "pages": 1,
                "error": "", "max_pages": 4, "max_pulls": 200,
            }
        else:
            assert argv[1:3] == ["pr-watch", "snapshot-batch"]
            numbers = tuple(int(n) for n in argv[4:argv.index("--config")])
            value = envelope(payload, numbers)
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    monkeypatch.setattr(repository_native, "run_command", invoke)
    assert isinstance(owner.repositories, RepositoryProjection)
    real_apply = owner.repositories.apply_facts
    apply_snapshot_counts: list[int] = []

    def backpressured_batch_apply(inventories: Any, snapshots: Any, **kw: Any) -> Any:
        if snapshots:
            apply_snapshot_counts.append(len(snapshots))
            if len(snapshots) > 1:
                raise RepositoryBackpressure("batch exceeds remaining cache headroom")
        return real_apply(inventories, snapshots, **kw)

    monkeypatch.setattr(owner.repositories, "apply_facts", backpressured_batch_apply)
    result = owner.cycle(expires_at=5000)
    assert result["observed"] == 3
    assert apply_snapshot_counts == [3, 1, 1, 1]


def test_snapshot_batch_partial_fallback_failure_advances_cursor_only_past_committed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    from agent_pull_requests.repository_contract import RepositoryBackpressure
    from agent_pull_requests.repository_projection import RepositoryProjection

    payload, contract = native
    clock = [1000.0]
    selected = binding(tmp_path)
    store = ReplayStore(
        tmp_path, "test", clock=lambda: clock[0],
        repository_cache=True, repository_continuing=True, repository_activity=True,
        github_snapshot_batches=True,
    )
    store.provision()
    owner = ReplayObserver(store, bindings=(selected,), native_read_concurrency=1)

    def invoke(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "--contract" in argv:
            value: Document = {
                "protocol": "agent-worktrees.pr-inventory/v1", "providers": ["github", "gitea"],
                "credential": "observe/per-request", "effects": "none",
                "snapshot_request_budget": 64, "snapshot_capture_bytes": 1_048_584,
                "snapshot_batch": contract,
            }
        elif argv[1:3] == ["pr-watch", "inventory"]:
            value = {
                "schema": "agent-worktrees.pr-inventory", "version": 1, "provider": "github",
                "api_base": "https://github.com", "repo": "owner/repository",
                "outcome": "complete", "numbers": [1, 2, 3, 4], "pages": 1,
                "error": "", "max_pages": 4, "max_pulls": 200,
            }
        else:
            assert argv[1:3] == ["pr-watch", "snapshot-batch"]
            numbers = tuple(int(n) for n in argv[4:argv.index("--config")])
            value = envelope(payload, numbers)
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    monkeypatch.setattr(repository_native, "run_command", invoke)
    assert isinstance(owner.repositories, RepositoryProjection)
    real_apply = owner.repositories.apply_facts

    def fail_after_first_fallback(inventories: Any, snapshots: Any, **kw: Any) -> Any:
        if snapshots:
            if len(snapshots) > 1:
                raise RepositoryBackpressure("batch too large")
            sole_key = next(iter(snapshots))
            if sole_key[2] == 2:
                raise RepositoryBackpressure("PR #2 still exceeds headroom")
        return real_apply(inventories, snapshots, **kw)

    monkeypatch.setattr(owner.repositories, "apply_facts", fail_after_first_fallback)
    with pytest.raises(RepositoryBackpressure, match="PR #2"):
        owner.cycle(expires_at=5000)
    # Only PR #1 committed before PR #2 failed, so rotation must advance by 1
    # (pointing directly at PR #2 on the next cycle, not past PRs #2..#4).
    assert owner._repository_cursor == 1


def test_no_query_launched_settles_fence_preserves_holds_and_records_local_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    now = 2000.0
    clock = [now]
    selected = binding(tmp_path)
    store = ReplayStore(
        tmp_path, "test", clock=lambda: clock[0],
        repository_cache=True, repository_continuing=True, repository_activity=True,
        github_snapshot_batches=True, stale_pending_cooldown_seconds=300,
    )
    store.provision()
    owner = ReplayObserver(store, bindings=(selected,), native_read_concurrency=1)
    identity = selected.repository_identity
    assert identity is not None
    scope_key = scope(identity)

    # Pre-seed an expired secondary_until hold to verify settlement preserves prior holds.
    admission = BatchAdmission(store)
    op = admission.begin(scope_key, expires_at=5000)
    assert op is not None
    admission.finish(
        scope_key, op,
        {"resource": "shared-secondary", "not_before": now - 5.0, "reason": "provider-throttled"},
        expires_at=5000,
    )

    no_query_env: Document = {
        "schema": "agent-worktrees.pr-snapshot-batch", "version": 1,
        "provider": "github", "api_base": "https://api.github.com",
        "endpoint": "https://api.github.com/graphql", "repo": "owner/repository",
        "results": [
            {"pr": 1, "outcome": "unavailable", "reason": "no-query-launched", "snapshot": None},
            {"pr": 2, "outcome": "unavailable", "reason": "no-query-launched", "snapshot": None},
        ],
        "quota": None, "backoff": None,
        "credential_acquisitions": 1, "query_attempts": 1,
        "validated_primary_points": 0, "stop_reason": "no-query-launched",
    }

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "--contract" in argv:
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "protocol": "agent-worktrees.pr-inventory/v1", "providers": ["github", "gitea"],
                "credential": "observe/per-request", "effects": "none",
                "snapshot_request_budget": 64, "snapshot_capture_bytes": 1_048_584,
                "snapshot_batch": native[1],
            }), "")
        if argv[1:3] == ["pr-watch", "inventory"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "schema": "agent-worktrees.pr-inventory", "version": 1, "provider": "github",
                "api_base": "https://github.com", "repo": "owner/repository",
                "outcome": "complete", "numbers": [1, 2], "pages": 1,
                "error": "", "max_pages": 4, "max_pulls": 200,
            }), "")
        assert argv[1:3] == ["pr-watch", "snapshot-batch"]
        return subprocess.CompletedProcess(argv, 0, json.dumps(no_query_env), "")

    monkeypatch.setattr(repository_native, "run_command", fake_run)
    recorded_outcomes: list[bool] = []
    real_record = owner._record_read_outcome

    def spy_record(b: NativeObservationBinding, *, succeeded: bool, pr_keys: Any = ()) -> None:
        recorded_outcomes.append(succeeded)
        real_record(b, succeeded=succeeded, pr_keys=pr_keys)

    monkeypatch.setattr(owner, "_record_read_outcome", spy_record)

    result = owner.cycle(expires_at=5000)
    assert result["observed"] == 0
    assert BatchAdmission(store).allowed(scope_key, query=True, expires_at=5000)
    doc = json.loads(store.path.read_text(encoding="utf-8"))
    state = doc["github_snapshot_batches"]
    row = next(r for r in state["scopes"] if r["key"] == scope_key)
    assert row["pending"] is None
    assert row["secondary_until"] == now - 5.0
    assert "recoveries" not in state
    assert recorded_outcomes == [False]


@pytest.mark.parametrize("mutation", [
    {"quota": {"cost": 1, "remaining": 99, "reset_at": "2099-01-01T00:00:00Z"}},
    {"backoff": {"resource": "shared-secondary", "not_before": 9999999999.0, "reason": "retry-after"}},
    {"validated_primary_points": 1},
    {"query_attempts": 0, "credential_acquisitions": 0},
    {"query_attempts": 2},
    {"complete_first": True},
])
def test_no_query_launched_contradictory_evidence_keeps_pending_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any, mutation: dict[str, Any],
) -> None:
    store, owner, _projection, _calls, control = setup(tmp_path, monkeypatch, native)
    control["numbers"] = [1, 2]
    mut = dict(mutation)
    complete_first = mut.pop("complete_first", False)
    value: Document = {
        "schema": "agent-worktrees.pr-snapshot-batch", "version": 1,
        "provider": "github", "api_base": "https://api.github.com",
        "endpoint": "https://api.github.com/graphql", "repo": "owner/repository",
        "results": [
            {
                "pr": 1,
                "outcome": "complete" if complete_first else "unavailable",
                "reason": "" if complete_first else "no-query-launched",
                "snapshot": native[0](1) if complete_first else None,
            },
            {"pr": 2, "outcome": "unavailable", "reason": "no-query-launched", "snapshot": None},
        ],
        "quota": None, "backoff": None,
        "credential_acquisitions": 1, "query_attempts": 1,
        "validated_primary_points": 0, "stop_reason": "no-query-launched",
    }
    value.update(mut)

    def invoke(*_args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        kwargs["on_admitted"]()
        return subprocess.CompletedProcess([], 0, json.dumps(value), "")

    monkeypatch.setattr(snapshot_batch_native, "_invoke", invoke)
    assert owner.cycle(expires_at=int(time.time()) + 60)["observed"] == 0
    identity = binding(tmp_path).repository_identity
    assert identity is not None
    assert not BatchAdmission(store).allowed(
        scope(identity), query=False, expires_at=int(time.time()) + 60,
    )
