"""Tests for transcript tail support and single-flight read coalescing."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge.agent_registry import AgentConfig
from agent_bridge.routes import worktrees as wt_routes
from agent_bridge.routes.transcript_cache import TranscriptReadCoalescer
from agent_bridge.routes.worktree_entry import WorktreeEntry


@pytest.mark.asyncio
async def test_coalescer_shares_inflight_and_caches_only_cacheable() -> None:
    coalescer = TranscriptReadCoalescer(ttl_seconds=5.0, max_entries=8)
    calls = 0

    async def _loader() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.03)
        return {"events": [{"seq": calls}]}

    r1, r2 = await asyncio.gather(
        coalescer.get_or_fetch(("wt-1", "sid-1", 10), _loader, cacheable=True),
        coalescer.get_or_fetch(("wt-1", "sid-1", 10), _loader, cacheable=True),
    )
    r3 = await coalescer.get_or_fetch(("wt-1", "sid-1", 10), _loader, cacheable=True)
    assert calls == 1
    assert r1 == r2 == r3 == {"events": [{"seq": 1}]}

    # Non-cacheable (full transcript) coalesces concurrently but re-fetches sequentially.
    u1, u2 = await asyncio.gather(
        coalescer.get_or_fetch(("wt-1", "sid-1", None), _loader, cacheable=False),
        coalescer.get_or_fetch(("wt-1", "sid-1", None), _loader, cacheable=False),
    )
    u3 = await coalescer.get_or_fetch(("wt-1", "sid-1", None), _loader, cacheable=False)
    assert calls == 3
    assert u1 == u2 == {"events": [{"seq": 2}]}
    assert u3 == {"events": [{"seq": 3}]}


def _build_worktree_transcript_app(wt_id: str) -> FastAPI:
    app = FastAPI()
    app.include_router(wt_routes.router)
    cache = wt_routes.cache_for_app(app)
    cache._cache = {
        "example-agent": [
            WorktreeEntry(
                id=wt_id,
                agent_name="example-agent",
                machine="example-host",
                branch=f"worktree/{wt_id}",
                path="/wt/example",
                status="active",
            )
        ]
    }

    class _FakeResolver:
        def __init__(self) -> None:
            self.agents = {
                "example-agent": AgentConfig(name="example-agent", project="example-proj")
            }

        def get_agent(self, name: str) -> AgentConfig:
            return self.agents[name]

        def list_agents(self) -> list[str]:
            return list(self.agents)

    class _FakeSessionManager:
        async def fetch_cold_store_session(self, _sid: str) -> None:
            return None

    app.state.resolver = _FakeResolver()
    app.state.session_manager = _FakeSessionManager()
    return app


def test_worktree_transcript_route_passes_tail_caches_and_falls_back() -> None:
    wt_id = "example-wt-1"
    app = _build_worktree_transcript_app(wt_id)
    client = TestClient(app)

    payload = json.dumps(
        {
            "session_id": "s1",
            "events": [
                {"type": "user.message", "id": 1},
                {"type": "assistant.message", "id": 2},
                {"type": "assistant.message", "id": 3},
            ],
        }
    )

    with patch(
        "agent_bridge.routes.worktrees._run_for_agent_ex",
        new=AsyncMock(return_value=(payload, "")),
    ) as mock_run_ex:
        r1 = client.get(f"/api/v1/worktrees/{wt_id}/sessions/s1/transcript?tail=2")
        r2 = client.get(f"/api/v1/worktrees/{wt_id}/sessions/s1/transcript?tail=2")

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert [e["id"] for e in r1.json()["events"]] == [2, 3]
    # Bounded tail read was served from short-TTL cache on second request.
    assert mock_run_ex.await_count == 1
    assert mock_run_ex.call_args.args[-1] == [
        "session-transcript",
        "s1",
        "--tail",
        "2",
        "--json",
    ]

    # Legacy remote binary explicitly rejecting --tail falls back to unbounded read + slice.
    fallback_cmds: list[list[str]] = []

    async def _fallback_run(_agent: str, _cfg: Any, _res: Any, cmd: list[str]) -> str | None:
        fallback_cmds.append(list(cmd))
        return payload

    with (
        patch(
            "agent_bridge.routes.worktrees._run_for_agent_ex",
            new=AsyncMock(return_value=(None, "error: unrecognized arguments: --tail 2")),
        ),
        patch(
            "agent_bridge.routes.worktrees._run_for_agent",
            new=AsyncMock(side_effect=_fallback_run),
        ),
    ):
        r3 = client.get(f"/api/v1/worktrees/{wt_id}/sessions/s2/transcript?tail=2")

    assert r3.status_code == 200
    assert [e["id"] for e in r3.json()["events"]] == [2, 3]
    assert fallback_cmds == [["session-transcript", "s2", "--json"]]

    # Non-option failures (e.g. SSH error / timeout) must NOT retry unbounded.
    with (
        patch(
            "agent_bridge.routes.worktrees._run_for_agent_ex",
            new=AsyncMock(return_value=(None, "ssh: connect to host example timed out")),
        ),
        patch(
            "agent_bridge.routes.worktrees._run_for_agent",
            new=AsyncMock(return_value=payload),
        ) as mock_unbounded,
    ):
        r4 = client.get(f"/api/v1/worktrees/{wt_id}/sessions/s3/transcript?tail=2")

    assert r4.status_code == 502
    assert mock_unbounded.await_count == 0


@pytest.mark.asyncio
async def test_coalescer_isolates_caller_cancel_and_cancels_on_close() -> None:
    coalescer = TranscriptReadCoalescer(ttl_seconds=5.0, max_entries=8)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def _blocking_loader() -> dict[str, Any]:
        started.set()
        try:
            await asyncio.sleep(60.0)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return {"events": []}

    caller = asyncio.create_task(
        coalescer.get_or_fetch(("wt-1", "sid-cancel", 10), _blocking_loader, cacheable=True)
    )
    await started.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    # Cancelling one waiting caller leaves the shielded loader alive for siblings.
    assert not cancelled.is_set()

    # Shutdown close() cancels and awaits the outstanding loader cleanly.
    await coalescer.close()
    assert cancelled.is_set()
    assert coalescer._inflight == {}

