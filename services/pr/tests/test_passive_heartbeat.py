"""Passive heartbeat stays useful through bounded local lock contention."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Coroutine
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal, cast

import pytest

from agent_pull_requests.watch_replay_store import ReplayCallerExpired
from agent_pull_requests_service import passive_heartbeat
from agent_pull_requests_service.readiness import (
    PASSIVE_STATUS_NAME,
    SCHEMA,
    assess_replacement,
    fresh_coverage,
    passive_status,
    ready,
)

if TYPE_CHECKING:
    from agent_pull_requests.watch_service import WatchService


def test_sampling_deadline_preserves_prior_sample_only_until_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [100]
    samples = [0]
    records: list[dict[str, Any]] = []

    def cover() -> list[dict[str, Any]]:
        samples[0] += 1
        if samples[0] > 1:
            raise ReplayCallerExpired("sampling lock deadline")
        return [{"provider": "gitea", "repo": "owner/repo", "complete": False}]

    owner = cast("WatchService", SimpleNamespace(
        passive_view=SimpleNamespace(generation="a" * 32),
        passive_live=lambda: True, passive_connector_ready=lambda: True, passive_coverage=cover,
    ))
    monkeypatch.setattr(passive_heartbeat, "time", SimpleNamespace(
        monotonic=lambda: now[0], time=lambda: now[0],
    ))

    def publish(path: Path, value: dict[str, Any]) -> bool:
        records.append(value)
        path.write_text(json.dumps(value), encoding="utf-8")
        return True

    async def scenario() -> None:
        heartbeat = passive_heartbeat.PassiveHeartbeat(owner, tmp_path / "status.json", publish)
        legacy = {"ready": False, "draining": False}
        heartbeat.tick(legacy, stopping=False, instant=100)
        await heartbeat.close()
        now[0] = 105
        heartbeat.tick(legacy, stopping=False, instant=105)
        assert records[-1]["coverage_observed_at"] == 100
        await heartbeat.close()
        now[0] = 108
        diagnostics = {
            "read_deferrals": [{"provider": "gitea", "class": "inventory", "retry_at": 150}],
            "rebuild_blocked": "cursor_unavailable",
        }
        heartbeat.tick({**legacy, **diagnostics}, stopping=False, instant=108)
        published = passive_status(tmp_path / PASSIVE_STATUS_NAME, now=108)
        assert published is not None
        assert {key: published[key] for key in diagnostics} == diagnostics
        assert records[-1]["serve_ready"] and records[-1]["coverage_observed_at"] == 100
        await heartbeat.close()
        now[0] = 111
        heartbeat.tick(legacy, stopping=False, instant=111)
        assert records[-1]["live"] and not records[-1]["serve_ready"]
        assert records[-1]["coverage"] is None
        await heartbeat.close()

    asyncio.run(scenario())


def test_adoption_ready_immediately_resamples_coverage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100]
    records: list[dict[str, Any]] = []

    def cover() -> list[dict[str, Any]]:
        complete = now[0] >= 102
        return [{
            "provider": "gitea", "repo": "owner/repo", "repository_key": "repo-key",
            "complete": complete, "outcome": "complete" if complete else "unavailable",
            "watermark": 102 if complete else None, "last_success": 102 if complete else None,
        }]

    owner = cast("WatchService", SimpleNamespace(
        passive_view=SimpleNamespace(generation="a" * 32),
        passive_live=lambda: True, passive_connector_ready=lambda: True, passive_coverage=cover,
    ))
    monkeypatch.setattr(passive_heartbeat, "time", SimpleNamespace(
        monotonic=lambda: now[0], time=lambda: now[0],
    ))

    def publish(_path: Path, value: dict[str, Any]) -> bool:
        records.append(value)
        return True

    async def scenario() -> None:
        heartbeat = passive_heartbeat.PassiveHeartbeat(owner, tmp_path / "status.json", publish)
        heartbeat.tick({"ready": False, "draining": False}, stopping=False, instant=100)
        await heartbeat.close()
        now[0] = 102
        heartbeat.tick({"ready": True, "draining": False}, stopping=False, instant=102)
        assert records[-1]["adoption_ready"]
        assert not fresh_coverage(records[-1])
        await heartbeat.close()
        now[0] = 103
        heartbeat.tick({"ready": True, "draining": False}, stopping=False, instant=103)
        assert records[-1]["coverage_observed_at"] == 102
        assert fresh_coverage(records[-1])
        await heartbeat.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["partition", "hard_cap"])
def test_rolling_budget_replacement_publishes_truthful_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: Literal["partition", "hard_cap"],
) -> None:
    source = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(source / "plugins" / "agent-pull-requests" / "tests"))
    run = import_module("test_read_allowance_rolling_window")
    start: int = run.START
    now = 0
    heartbeat: passive_heartbeat.PassiveHeartbeat | None = None
    legacy_path = tmp_path / "service-status.json"
    v2_path = legacy_path.with_name(PASSIVE_STATUS_NAME)
    stages: list[str] = []
    generation: str | None = None
    monkeypatch.setattr(passive_heartbeat, "time", SimpleNamespace(
        monotonic=lambda: now, time=lambda: now,
    ))

    def publish(path: Path, value: dict[str, Any]) -> bool:
        path.write_text(json.dumps(value), encoding="utf-8")
        return True

    async def check(service: WatchService, instant: int, stage: str) -> None:
        nonlocal heartbeat, now, generation
        now = instant
        stages.append(stage)
        if heartbeat is None:
            heartbeat = passive_heartbeat.PassiveHeartbeat(service, legacy_path, publish)
        legacy = service.status()
        publish(legacy_path, {
            **legacy, "schema": SCHEMA, "version": 1, "observed_at": now, "expires_at": now + 3,
        })
        heartbeat.tick(legacy, stopping=False, instant=now)
        await heartbeat.close()
        heartbeat.tick(legacy, stopping=False, instant=now)
        value = passive_status(v2_path, now=now)
        assert value is not None and value["live"] and value["serve_ready"]
        assert value["coverage_observed_at"] == now
        if generation is None:
            generation = value["generation"]
        assert value["generation"] == generation
        assert value["coverage"] == service.passive_coverage()
        assert value["read_deferrals"] == legacy["read_deferrals"]
        covered = stage == "recovered"
        keys = {repo.key for repo in run.identities()}
        assert {row["repository_key"] for row in value["coverage"]} == keys
        if covered:
            assert all(
                row["complete"] and row["outcome"] == "complete" and row["backlog"] == 0
                and row["watermark"] >= start + run.WINDOW
                for row in value["coverage"]
            )
        elif mode == "partition":
            assert all(
                not row["complete"] and row["outcome"] == "partial" and row["backlog"] > 0
                and (
                    row["watermark"] == now and row["last_success"] == now
                    if stage != "pre_retry"
                    else start < row["watermark"] < now and row["last_success"] == row["watermark"]
                )
                for row in value["coverage"]
            )
        else:
            assert all(
                not row["complete"] and row["outcome"] == "unavailable"
                and row["limiting_reason"] == "local_admission"
                and row["next_eligible_at"] == start + run.WINDOW
                and row["watermark"] == start + 15 and row["last_success"] == start + 15
                for row in value["coverage"]
            )
            if stage in ("midpoint", "pre_retry"):
                assert all(
                    row["oldest_age_seconds"] >= now - (start + 15) > 2 * run.INTERVAL
                    for row in value["coverage"]
                )
        assert fresh_coverage(value, expected_repository_keys=keys) is covered
        expected_legacy_ready = covered or mode == "partition"
        assert value["adoption_ready"] is expected_legacy_ready
        assert ready(legacy_path, now=now) is expected_legacy_ready
        assessment = assess_replacement(
            running=value["live"], elapsed_seconds=now - start, warmup_timeout_seconds=3600,
            status_path=legacy_path, passive_status_path=v2_path, expected_repository_keys=keys, now=now,
        )
        assert assessment["coverage_verified"] is covered
        assert (assessment["state"], assessment["reason"]) == (
            ("ready_for_adoption", "fresh_observation_coverage_verified") if covered
            else ("warming_up", "awaiting_fresh_coverage")
        )
        await heartbeat.close()

    # The synthetic providers and actual service lifecycle are shared with the plugin acceptance test.
    exercise: Callable[
        [Path, pytest.MonkeyPatch, str, Callable[[WatchService, int, str], Awaitable[None]]],
        Coroutine[Any, Any, None],
    ] = run.exercise
    cache = tmp_path / "cache"
    cache.mkdir()
    asyncio.run(exercise(cache, monkeypatch, mode, check))
    assert stages == [
        "partition" if mode == "partition" else "exhausted",
        "midpoint",
        "pre_retry",
        "recovered",
    ]
