"""Passive heartbeat stays useful through bounded local lock contention."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from agent_pull_requests.watch_replay_store import ReplayCallerExpired
from agent_pull_requests_service import passive_heartbeat
from agent_pull_requests_service.readiness import PASSIVE_STATUS_NAME, fresh_coverage, passive_status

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
