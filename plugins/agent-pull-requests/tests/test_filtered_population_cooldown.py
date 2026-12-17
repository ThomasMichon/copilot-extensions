"""Strictly typed tests for negotiated v1/v2 population wire contracts and cross-repo cooldown."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from pr_filters import PROTOCOL, Expression
from pr_filters.acquisition import PROTOCOL as ACQUISITION_PROTOCOL

from agent_pull_requests.filtered_native import population, qualify
from agent_pull_requests.filtered_projection import FilteredProjection
from agent_pull_requests.filtered_subscriptions import FilteredSubscriptions
from agent_pull_requests.repository_contract import RepositoryIdentity
from agent_pull_requests.watch_observer import NativeObservationBinding, ReplayObserver
from agent_pull_requests.watch_replay_store import ReplayStore

ENDPOINT = "https://dev.azure.com/example"
USER = "11111111-1111-1111-1111-111111111111"

SUPPORT: dict[str, Any] = {
    "protocol": PROTOCOL,
    "fields": ["repo", "from", "age", "publication", "assigned", "tags"],
    "groups": [],
    "age_fields": ["created"],
    "acquisition": {
        "protocol": ACQUISITION_PROTOCOL,
        "user_ids": "uuid-lowercase",
        "query_fields": {"from": "creatorId", "assigned": "reviewerId"},
        "max_query_branches": 64,
    },
}


def _make_native_script(tmp_path: Path) -> tuple[Path, Path, Path]:
    script = tmp_path / "native_v2.py"
    log = tmp_path / "calls.jsonl"
    control = tmp_path / "control.json"
    control.write_text("{}", encoding="utf-8")
    script.write_text(
        '''
import hashlib, json, sys
from pathlib import Path
log, control = map(Path, sys.argv[1:3])
args = sys.argv[3:]
settings = json.loads(control.read_text())
with log.open("a") as stream:
    stream.write(json.dumps(args) + "\\n")
if "--contract" in args:
    value = {
        "protocol": "agent-worktrees.pr-population/v1",
        "filter_protocol": "agent-pull-requests.filters/v1",
        "providers": {"azure-devops": {
            "protocol": "agent-pull-requests.filters/v1",
            "fields": ["repo", "from", "age", "publication", "assigned", "tags"],
            "groups": [],
            "age_fields": ["created"],
            "acquisition": {
                "protocol": "agent-pull-requests.filter-acquisition/v1",
                "user_ids": "uuid-lowercase",
                "query_fields": {"from": "creatorId", "assigned": "reviewerId"},
                "max_query_branches": 64,
            },
        }},
        "credential": "observe/per-request",
        "effects": "read-only",
        "max_pages": 20,
        "max_pulls": 1000,
        "max_requests": 64,
        "max_seconds": 60,
        "max_capture_bytes": 1048584,
        "max_json_bytes": 1048576,
        "query_rotation": "offset/v1",
    }
    if settings.get("v2", True):
        value["result_versions"] = [1, 2]
else:
    repo = args[2]
    path = Path(args[args.index("--filter-file") + 1])
    revision = hashlib.sha256(path.read_bytes()).hexdigest()
    ver = int(args[args.index("--result-version") + 1]) if "--result-version" in args else 1
    value = {
        "schema": "agent-worktrees.pr-population",
        "version": ver,
        "provider": "azure-devops",
        "api_base": "https://dev.azure.com/example",
        "repo": repo,
        "filter_revision": revision,
        "outcome": "complete",
        "pages": 1,
        "max_pages": 4,
        "max_pulls": 200,
        "error": "",
        "pulls": [{
            "number": 7,
            "facts": {
                "repo": repo, "from": ["''' + USER + '''"], "assigned": [],
                "created_at": 95, "activity_at": None, "tags": None, "publication": "published",
            },
            "match": "match",
        }],
    }
    if ver == 2:
        value["retry_after_seconds"] = settings.get("retry_after_seconds")
    if settings.get("cancel_marker"):
        Path(settings["cancel_marker"]).write_text("ran", encoding="utf-8")
print(json.dumps(value))
''',
        encoding="utf-8",
    )
    return script, log, control


def test_negotiates_v2_when_advertised_and_falls_back_to_v1_for_legacy_binary(
    tmp_path: Path,
) -> None:
    script, log, control = _make_native_script(tmp_path)
    identity = RepositoryIdentity("test", "azure-devops", ENDPOINT, "reader-a", "Project/repo-a")
    binding = NativeObservationBinding(
        identity.key,
        identity.repo,
        sys.executable,
        (sys.executable, "-I", str(script), str(log), str(control)),
        (sys.executable, "-I", "cred"),
        identity,
        str(tmp_path / "native.yaml"),
    )
    expr = Expression.parse({"protocol": PROTOCOL, "where": {"repo": [identity.repo]}})

    # Legacy binary without result_versions -> v1, no --result-version flag.
    control.write_text(json.dumps({"v2": False}), encoding="utf-8")
    assert qualify(binding, checkpoint=lambda: None) == SUPPORT
    res_v1 = population(binding, expr, root=tmp_path, checkpoint=lambda: None)
    assert res_v1["version"] == 1 and "retry_after_seconds" not in res_v1
    last_v1_call = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
    assert "--result-version" not in last_v1_call

    # New binary with result_versions [1, 2] -> --result-version 2 and retry_after callback fired.
    control.write_text(json.dumps({"v2": True, "retry_after_seconds": 33}), encoding="utf-8")
    recorded: list[int] = []
    res_v2 = population(
        binding,
        expr,
        root=tmp_path,
        checkpoint=lambda: None,
        on_retry_after=recorded.append,
    )
    assert res_v2["version"] == 2 and res_v2["retry_after_seconds"] == 33
    assert recorded == [33]
    last_v2_call = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
    assert last_v2_call[last_v2_call.index("--result-version") + 1] == "2"


def test_cooldown_applies_across_same_endpoint_repos_even_if_subscriber_withdraws_mid_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    script, log, control = _make_native_script(tmp_path)
    id_a = RepositoryIdentity("ns", "azure-devops", ENDPOINT, "reader-a", "Project/repo-a")
    id_b = RepositoryIdentity("ns", "azure-devops", ENDPOINT, "reader-b", "Project/repo-b")
    prefix = (sys.executable, "-I", str(script), str(log), str(control))
    bind_a = NativeObservationBinding(
        id_a.key, id_a.repo, sys.executable, prefix, (sys.executable, "-I", "cred"),
        id_a, str(tmp_path / "native.yaml"),
    )
    bind_b = NativeObservationBinding(
        id_b.key, id_b.repo, sys.executable, prefix, (sys.executable, "-I", "cred"),
        id_b, str(tmp_path / "native.yaml"),
    )
    now_wall = 1_700_000_000
    mono = [1000.0]
    monkeypatch.setattr("agent_pull_requests.watch_observer.time.monotonic", lambda: mono[0])

    store = ReplayStore(
        tmp_path.resolve(), "ns", clock=lambda: now_wall,
        repository_cache=True, repository_continuing=True, repository_filtered=True,
    )
    store.provision()
    observer = ReplayObserver(store, bindings=(bind_a, bind_b))
    projection = FilteredProjection(
        store, (id_a, id_b), capabilities={id_a.key: SUPPORT, id_b.key: SUPPORT},
    )
    observer.repositories = projection
    subs = FilteredSubscriptions(projection)
    first_id, second_id = sorted((id_a, id_b), key=lambda item: item.key)
    reg_first = subs.execute(
        first_id.key, "consumer-a", "subscribe",
        {"request_id": "r1", "ttl": 3600, "filter": {"protocol": PROTOCOL, "where": {"repo": [first_id.repo]}}},
        expires_at=now_wall + 600,
    )["subscription"]["registration_id"]
    subs.execute(
        second_id.key, "consumer-b", "subscribe",
        {"request_id": "r2", "ttl": 3600, "filter": {"protocol": PROTOCOL, "where": {"repo": [second_id.repo]}}},
        expires_at=now_wall + 600,
    )

    # First repo receives HTTP 200 + Retry-After=120 AND its subscriber cancels right as the read settles.
    cancel_marker = tmp_path / "ran.marker"
    control.write_text(
        json.dumps({"v2": True, "retry_after_seconds": 120, "cancel_marker": str(cancel_marker)}),
        encoding="utf-8",
    )
    orig_demands = projection.demands
    cancelled_once = False

    def cancelling_demands(*args: Any, **kwargs: Any) -> Any:
        nonlocal cancelled_once
        if not cancelled_once and cancel_marker.exists():
            cancelled_once = True
            subs.execute(
                first_id.key, "consumer-a", "cancel",
                {"registration_id": reg_first}, expires_at=now_wall + 600,
            )
        return orig_demands(*args, **kwargs)

    monkeypatch.setattr(projection, "demands", cancelling_demands)
    result = observer.cycle(expires_at=now_wall + 300)
    assert cancelled_once is True
    assert result["unavailable"] == 0
    # Only first_id was invoked; second_id was skipped because endpoint cooldown fired BEFORE withdrawal check!
    pop_calls = [
        json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
        if "--contract" not in json.loads(line)
    ]
    assert len(pop_calls) == 1 and pop_calls[0][2] == first_id.repo
    assert observer._query_cursors.get(second_id.key, 0) == 0

    # Advancing monotonic clock past 120s resumes second_id cleanly.
    mono[0] += 125.0
    control.write_text(json.dumps({"v2": True, "retry_after_seconds": None}), encoding="utf-8")
    result2 = observer.cycle(expires_at=now_wall + 300)
    assert result2["observed"] == 1
    pop_calls_after = [
        json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
        if "--contract" not in json.loads(line)
    ]
    assert len(pop_calls_after) == 2 and pop_calls_after[1][2] == second_id.repo


def test_cooldown_bucket_normalizes_default_https_port_and_preserves_path_case() -> None:
    plain = RepositoryIdentity("ns", "azure-devops", "https://dev.azure.com/ExampleOrg", "a", "Project/repo-a")
    explicit_port = RepositoryIdentity(
        "ns", "azure-devops", "https://DEV.AZURE.COM:443/ExampleOrg", "b", "Project/repo-b",
    )
    other_case_path = RepositoryIdentity(
        "ns", "azure-devops", "https://dev.azure.com/exampleorg", "c", "Project/repo-c",
    )
    assert (
        ReplayObserver._population_cooldown_bucket(plain)
        == ReplayObserver._population_cooldown_bucket(explicit_port)
    )
    assert (
        ReplayObserver._population_cooldown_bucket(plain)
        != ReplayObserver._population_cooldown_bucket(other_case_path)
    )


def test_foreign_api_base_result_does_not_trigger_cooldown_callback(tmp_path: Path) -> None:
    from agent_pull_requests.repository_native import RepositoryNativeUnavailable

    script, log, control = _make_native_script(tmp_path)
    foreign_identity = RepositoryIdentity(
        "test", "azure-devops", "https://dev.azure.com/other-org", "reader-a", "Project/repo-a",
    )
    binding = NativeObservationBinding(
        foreign_identity.key,
        foreign_identity.repo,
        sys.executable,
        (sys.executable, "-I", str(script), str(log), str(control)),
        (sys.executable, "-I", "cred"),
        foreign_identity,
        str(tmp_path / "native.yaml"),
    )
    control.write_text(json.dumps({"v2": True, "retry_after_seconds": 600}), encoding="utf-8")
    expr = Expression.parse({"protocol": PROTOCOL, "where": {"repo": [foreign_identity.repo]}})
    recorded: list[int] = []
    with pytest.raises(RepositoryNativeUnavailable):
        population(
            binding, expr, root=tmp_path, checkpoint=lambda: None, on_retry_after=recorded.append,
        )
    assert recorded == []
