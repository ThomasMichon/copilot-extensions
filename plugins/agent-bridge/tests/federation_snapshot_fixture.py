from __future__ import annotations

from typing import Any

from fastapi import FastAPI

from agent_bridge.federation_wire import CollectionStatus


async def agents(app: FastAPI) -> list[dict[str, Any]]:
    return list(app.state.snapshot_fixture["agents"])


async def worktrees(app: FastAPI) -> tuple[list[dict[str, Any]], CollectionStatus]:
    return [
        {**entry, "agent": owner}
        for owner, entries in app.state.snapshot_fixture["worktrees"].items()
        for entry in entries
    ], "complete"
