"""Passive heartbeat stays useful through bounded local lock contention."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from agent_pull_requests.watch_replay_store import ReplayCallerExpired
from agent_pull_requests_service import passive_heartbeat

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

    def publish(_path: Path, value: dict[str, Any]) -> bool:
        records.append(value)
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
        heartbeat.tick(legacy, stopping=False, instant=108)
        assert records[-1]["serve_ready"] and records[-1]["coverage_observed_at"] == 100
        await heartbeat.close()
        now[0] = 111
        heartbeat.tick(legacy, stopping=False, instant=111)
        assert records[-1]["live"] and not records[-1]["serve_ready"]
        assert records[-1]["coverage"] is None
        await heartbeat.close()

    asyncio.run(scenario())
