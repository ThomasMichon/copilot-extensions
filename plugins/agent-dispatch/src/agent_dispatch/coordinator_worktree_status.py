"""Coordinator HTTP routes for worktree-status relay reads."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict

from .queue_writer_epoch import WriterEpochRefused
from .worktree_status_relay import WorktreeStatusRelayStore


class RelayRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str
    worktree_id: str


def register_worktree_status_routes(
    app: FastAPI,
    relay: WorktreeStatusRelayStore,
) -> None:
    @app.get("/worktree-status-relay")
    def worktree_status_relay(repo: str, worktree_id: str) -> dict[str, Any]:
        try:
            entry = relay.get(repo, worktree_id)
        except WriterEpochRefused as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if entry is None:
            raise HTTPException(status_code=404, detail="no such worktree relay entry")
        return entry

    @app.post("/worktree-status-relays")
    def worktree_status_relays(refs: list[RelayRef]) -> list[dict[str, Any]]:
        try:
            resolved = relay.get_many([(ref.repo, ref.worktree_id) for ref in refs])
        except WriterEpochRefused as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return [
            {
                "repo": ref.repo,
                "worktree_id": ref.worktree_id,
                "entry": resolved.get((ref.repo, ref.worktree_id)),
            }
            for ref in refs
        ]
