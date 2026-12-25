"""Cold inventory, local deferral and restart through the observer."""

from __future__ import annotations

import json
import subprocess
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_snapshot_batch_observer import binding, setup
from test_snapshot_batch_observer import native as native

from agent_pull_requests import read_allowance, watch_observer
from agent_pull_requests.read_pacing import READ_DEFERRED
from agent_pull_requests.repository_contract import RepositoryIdentity
from agent_pull_requests.snapshot_batch_state import BatchAdmission, scope
from agent_pull_requests.watch_replay import ObservationTarget


@pytest.fixture(autouse=True)
def isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "TMPDIR"):
        directory = tmp_path / name
        directory.mkdir()
        monkeypatch.setenv(name, str(directory))


def test_cold_rebuild_yields_with_durable_cursor_and_two_inventory_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    store, _, _, batches, control = setup(tmp_path, monkeypatch, native)
    control["missing"] = 1
    config = read_allowance.ReadAllowanceConfig(2)
    github = replace(binding(tmp_path), read_allowance=config)
    gitea_identity = RepositoryIdentity(
        "test", "gitea", "https://forge.invalid", "reader", "fixture/repo",
    )
    gitea = replace(
        github, account=gitea_identity.key, repo=gitea_identity.repo,
        repository_identity=gitea_identity, snapshot_batch=None,
    )
    providers = {github.account: "github", gitea.account: "gitea"}
    assert github.credential_command is not None and gitea.credential_command is not None
    github = replace(github, credential_command=(*github.credential_command, "github"))
    gitea = replace(gitea, credential_command=(*gitea.credential_command, "gitea"))
    now = int(store.clock())
    retry_at = now + 600
    inventory_calls: list[tuple[str, int]] = []
    probes: list[tuple[str, str, int]] = []

    def preview(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        provider, lane = argv[1], argv[3]
        assert argv[2] == "--read-class" and argv[4] == "--preview"
        probes.append((provider, lane, now))
        denied = lane == "rebuild" and now < retry_at and len(batches) > 0
        value = {
            "protocol": read_allowance.PROTOCOL, "allowed": not denied,
            "reason": "allowance_partition" if denied else "",
            "retry_at": retry_at if denied else None,
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    def inventory(
        bound: watch_observer.NativeObservationBinding, **_kwargs: object,
    ) -> dict[str, Any]:
        provider = providers[bound.account]
        assert bound.credential_command is not None
        assert bound.credential_command[-2:] == ("--read-class", "inventory")
        inventory_calls.append((provider, now))
        return {
            "outcome": "complete", "numbers": control["numbers"] if provider == "github" else [],
            "pages": 1, "error": "",
        }

    monkeypatch.setattr(read_allowance, "run_observation_command", preview)
    monkeypatch.setattr(watch_observer, "fetch_inventory", inventory)
    monkeypatch.setattr(store, "clock", lambda: now)

    def observer() -> watch_observer.ReplayObserver:
        return watch_observer.ReplayObserver(
            store, bindings=(github, gitea), native_read_concurrency=1,
        )

    owner = observer()
    initial = now
    for cycle in range(6):
        now = initial + 300 * cycle
        if cycle == 2:
            owner = observer()
        result = owner.cycle(expires_at=now + 60)
        assert inventory_calls[-2:] == [("github", now), ("gitea", now)]
        if cycle == 1:
            assert result["read_deferrals"] == [{
                "provider": "github", "class": "rebuild", "reason": "allowance_partition",
                "retry_at": retry_at,
            }]
            assert batches == [(1, 2), (2,)]
            assert github.repository_identity is not None
            assert BatchAdmission(store).allowed_with_stale_check(
                scope(github.repository_identity), query=False,
                expires_at=now + 60, checkpoint=None,
            )[0]
        if cycle == 2:
            assert (3, 4) in batches
    assert len(inventory_calls) == 12
    assert probes.count(("github", "rebuild", initial + 300)) == 1
    assert json.loads((tmp_path / "read-rebuild-cursor.json").read_bytes())[2] >= 4


def test_scalar_partial_read_cannot_turn_a_local_hold_into_provider_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    store, _, _, _, _ = setup(tmp_path, monkeypatch, native)
    identity = RepositoryIdentity(
        "test", "gitea", "https://forge.invalid", "reader", "fixture/repo",
    )
    selected = replace(
        binding(tmp_path), account=identity.key, repo=identity.repo, repository_identity=identity,
        snapshot_batch=None, read_allowance=read_allowance.ReadAllowanceConfig(2),
    )
    owner = watch_observer.ReplayObserver(store, bindings=(selected,), native_read_concurrency=1)
    expiry = int(store.clock()) + 60
    reads = 0

    def preview(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        value = {
            "protocol": read_allowance.PROTOCOL, "allowed": not reads,
            "reason": "allowance_burst" if reads else "",
            "retry_at": expiry if reads else None,
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    def fail(*_args: object, **_kwargs: object) -> None:
        nonlocal reads
        reads += 1
        raise ValueError("incomplete native read")

    monkeypatch.setattr(read_allowance, "run_observation_command", preview)
    monkeypatch.setattr(watch_observer, "fetch_snapshot", fail)
    for number in (1, 2):
        target = ObservationTarget(identity.key, identity.repo, number, frozenset())
        owner._allowance.cold.add((identity.key, identity.repo, number))
        assert owner._read_with_defer(
            target, selected, stopped=threading.Event(), expires_at=expiry, checkpoint=None,
        ) is READ_DEFERRED
    assert reads == 1 and not owner._is_read_backed_off(selected)
    assert owner._allowance.deferrals()[0]["retry_at"] == expiry
