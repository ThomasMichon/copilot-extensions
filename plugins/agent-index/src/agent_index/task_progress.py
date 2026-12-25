"""Task-scoped HTTP observation of durable worker progress."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractContextManager
from threading import BoundedSemaphore
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.types import Receive, Scope, Send

from .indexing.task_store import TERMINAL

_POLL_SECONDS = 1.0
_HEARTBEAT_SECONDS = 10.0
_STREAM_SECONDS = 60.0
_MAX_STREAMS = 16
_NO_STORE = {"Cache-Control": "no-store"}


def task_progress_contract() -> dict[str, Any]:
    return {"version": 1, "transport": "poll", "stream_transport": "sse"}


class _TaskStream(StreamingResponse):
    def __init__(self, events: AsyncIterator[str], slots: BoundedSemaphore) -> None:
        super().__init__(events, media_type="text/event-stream", headers=_NO_STORE)
        self._slots = slots

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self._slots.acquire(blocking=False):
            await JSONResponse(
                {"detail": "task progress streams are busy"}, status_code=503,
                headers={"Retry-After": "1"},
            )(scope, receive, send)
            return
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._slots.release()


async def _events(
    initial: dict[str, Any], read: Callable[[], dict[str, Any]],
) -> AsyncIterator[str]:
    clock = asyncio.get_running_loop().time
    deadline = clock() + _STREAM_SECONDS
    last_output = clock()
    previous: dict[str, Any] | None = None
    snapshot = initial
    while True:
        if snapshot != previous:
            yield f"event: task_progress\ndata: {json.dumps(snapshot, separators=(',', ':'))}\n\n"
            previous = snapshot
            last_output = clock()
        if snapshot["status"] in TERMINAL:
            return
        remaining = deadline - clock()
        if remaining <= 0:
            return
        await asyncio.sleep(min(remaining, _POLL_SECONDS))
        if clock() >= deadline:
            return
        try:
            snapshot = await asyncio.to_thread(read)
        except HTTPException:
            return
        if snapshot == previous and clock() - last_output >= _HEARTBEAT_SECONDS:
            yield ": keepalive\n\n"
            last_output = clock()


def register_task_progress(
    app: FastAPI, *, track_read: Callable[[Request], AbstractContextManager[None]],
) -> None:
    slots = BoundedSemaphore(_MAX_STREAMS)

    def read(request: Request, task_id: str) -> dict[str, Any]:
        with track_read(request):
            store = request.app.state.task_store
            unavailable = HTTPException(
                status_code=503, detail="indexing task store unavailable",
                headers={"Retry-After": "1"},
            )
            if store is None:
                raise unavailable
            try:
                task = store.get_task(task_id)
            except sqlite3.OperationalError as exc:
                raise unavailable from exc
            if task is None:
                raise HTTPException(status_code=404, detail="task not found")
            return {
                "id": task.id,
                "status": task.status,
                "progress": {"stage": task.progress_stage, "percent": round(task.progress_pct, 1)},
                "attempt_count": task.attempt_count,
                "updated_at": task.updated_at,
            }

    @app.get("/tasks/{task_id}")
    def task_progress(task_id: str, request: Request, response: Response) -> dict[str, Any]:
        snapshot = read(request, task_id)
        response.headers.update(_NO_STORE)
        return snapshot

    @app.get("/tasks/{task_id}/events", response_class=StreamingResponse)
    def events(task_id: str, request: Request) -> StreamingResponse:
        initial = read(request, task_id)
        return _TaskStream(_events(initial, lambda: read(request, task_id)), slots)
