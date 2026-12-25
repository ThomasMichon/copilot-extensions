"""Task-scoped HTTP observation of durable worker progress."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractContextManager, suppress
from threading import BoundedSemaphore
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.types import Receive, Scope, Send

from .indexing.task_store import TERMINAL

_POLL_SECONDS = 1.0
_HEARTBEAT_SECONDS = 10.0
_STREAM_SECONDS = 60.0
_SHUTDOWN_POLL_SECONDS = 0.1
_MAX_STREAMS = 16
_NO_STORE = {"Cache-Control": "no-store"}


class _TaskStream(Response):
    def __init__(
        self, read: Callable[[], dict[str, Any]], slots: BoundedSemaphore,
        closing: asyncio.Event, shutting_down: Callable[[], bool],
    ) -> None:
        super().__init__(media_type="text/event-stream")
        self._read = read
        self._slots = slots
        self._closing = closing
        self._shutting_down = shutting_down

    async def _wait_for_shutdown(self) -> None:
        while not self._shutting_down():
            try:
                await asyncio.wait_for(self._closing.wait(), _SHUTDOWN_POLL_SECONDS)
                return
            except asyncio.TimeoutError:
                continue

    async def _respond(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            initial = await asyncio.to_thread(self._read)
        except HTTPException as exc:
            await JSONResponse(
                {"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers,
            )(scope, receive, send)
            return
        await StreamingResponse(
            _events(initial, self._read), media_type="text/event-stream", headers=_NO_STORE,
        )(scope, receive, send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self._closing.is_set() or self._shutting_down() or not self._slots.acquire(blocking=False):
            unavailable = JSONResponse(
                {"detail": "task progress streams unavailable"}, status_code=503,
                headers={"Retry-After": "1"},
            )
            with suppress(asyncio.TimeoutError, OSError):
                await asyncio.wait_for(unavailable(scope, receive, send), 0.2)
            return
        started = finished = False

        async def send_and_track(message: Any) -> None:
            nonlocal started, finished
            await send(message)
            if message["type"] == "http.response.start":
                started = True
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                finished = True

        response = asyncio.create_task(self._respond(scope, receive, send_and_track))
        closing = asyncio.create_task(self._wait_for_shutdown())
        try:
            done, _ = await asyncio.wait(
                (response, closing), timeout=_STREAM_SECONDS, return_when=asyncio.FIRST_COMPLETED,
            )
            if response in done:
                await response
            else:
                response.cancel()
                await asyncio.gather(response, return_exceptions=True)
                with suppress(asyncio.TimeoutError, OSError):
                    if started and not finished:
                        await asyncio.wait_for(send({"type": "http.response.body", "body": b""}), 0.2)
                    elif not started:
                        unavailable = JSONResponse(
                            {"detail": "task progress stream interrupted"}, status_code=503,
                            headers={"Retry-After": "1"},
                        )
                        await asyncio.wait_for(unavailable(scope, receive, send), 0.2)
        finally:
            response.cancel()
            closing.cancel()
            self._slots.release()
            await asyncio.gather(response, closing, return_exceptions=True)


async def _events(
    initial: dict[str, Any], read: Callable[[], dict[str, Any]],
) -> AsyncIterator[str]:
    clock = asyncio.get_running_loop().time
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
        await asyncio.sleep(_POLL_SECONDS)
        try:
            snapshot = await asyncio.to_thread(read)
        except HTTPException:
            return
        if snapshot == previous and clock() - last_output >= _HEARTBEAT_SECONDS:
            yield ": keepalive\n\n"
            last_output = clock()


def register_task_progress(
    app: FastAPI, *, track_read: Callable[[Request], AbstractContextManager[None]],
) -> Callable[[], None]:
    slots = BoundedSemaphore(_MAX_STREAMS)
    readers = BoundedSemaphore(_MAX_STREAMS)
    closing = asyncio.Event()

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
    def events(task_id: str, request: Request) -> Response:
        def shutting_down() -> bool:
            server = getattr(request.app.state, "uvicorn_server", None)
            return bool(server is not None and server.should_exit)

        def stream_read() -> dict[str, Any]:
            # A cancelled await does not stop SQLite in its worker thread.
            if not readers.acquire(blocking=False):
                raise HTTPException(
                    status_code=503, detail="indexing task readers busy",
                    headers={"Retry-After": "1"},
                )
            try:
                return read(request, task_id)
            finally:
                readers.release()

        return _TaskStream(stream_read, slots, closing, shutting_down)

    return closing.set
