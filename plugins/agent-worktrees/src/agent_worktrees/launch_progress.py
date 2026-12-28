"""Honest foreground preparation stages, without contaminating JSON stdout."""

from __future__ import annotations

import contextlib
import os
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from . import activity as activity, creation_diagnostics
from . import output as output

HEARTBEAT_SECONDS = 10
_preview = ContextVar("launch_preview", default=False)
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def verbose_progress_enabled() -> bool:
    """Return True when verbose timestamped launch-phase tracing is opted in."""
    for name in ("WORKTREE_VERBOSE", "AGENT_WORKTREES_LAUNCH_PROGRESS"):
        if os.environ.get(name, "").strip().lower() in _TRUTHY:
            return True
    return False


@contextmanager
def preview_mode(enabled: bool) -> Iterator[None]:
    """Keep preview progress visible without recording launch activity."""
    token = _preview.set(enabled or _preview.get())
    try:
        yield
    finally:
        _preview.reset(token)


@contextmanager
def step(
    label: str, *, enabled: bool = True, worktree_id: str | None = None,
    creation_advisory: bool = False, verbose: bool | None = None,
) -> Iterator[None]:
    started = time.monotonic()
    recording = not _preview.get()
    console_verbose = enabled and (verbose_progress_enabled() if verbose is None else verbose)
    console_wait = enabled
    step_id = uuid.uuid4().hex
    stopped = threading.Event()

    def record(state: str, *, error_type: str | None = None) -> None:
        if not recording:
            return
        activity.log_event(
            "launch_preparation",
            worktree_id=worktree_id,
            phase=label,
            step_id=step_id,
            state=state,
            elapsed_ms=round((time.monotonic() - started) * 1000),
            error_type=error_type,
        )

    def emit_plain(message: str) -> None:
        def write() -> None:
            print(f"[launch] {label}: {message}", file=sys.stderr, flush=True)
        if creation_advisory:
            creation_diagnostics.emit("creation_progress", write, worktree_id=worktree_id)
        else:
            write()

    def report(message: str) -> None:
        if not console_wait:
            return
        if console_verbose and human is not None:
            human.progress(message)
        else:
            emit_plain(message)

    def heartbeat() -> None:
        while not stopped.wait(HEARTBEAT_SECONDS):
            record("waiting")
            if console_wait:
                report("running" if console_verbose and human is not None
                       else f"still working ({time.monotonic() - started:.0f}s elapsed)")

    record("started")
    human_scope = (
        creation_diagnostics.human_operation(
            f"launch/{label}", enabled=True, worktree_id=worktree_id,
        ) if creation_advisory else output.human_operation(f"launch/{label}", enabled=True)
    ) if console_verbose else contextlib.nullcontext()
    with human_scope as human:
        if console_verbose and human is None:
            emit_plain("starting")
        thread = None
        outcome = "finished"
        error_type = None
        try:
            if recording or console_wait:
                thread = threading.Thread(target=heartbeat, name="launch-progress", daemon=True)
                thread.start()
            yield
        except BaseException as exc:
            outcome = "failed"
            error_type = type(exc).__name__
            raise
        finally:
            stopped.set()
            if thread is not None and thread.ident is not None:
                thread.join()
            record(outcome, error_type=error_type)
            if console_verbose:
                if human is not None:
                    human.complete("failed" if outcome == "failed" else "done")
                else:
                    emit_plain(f"{outcome} ({time.monotonic() - started:.1f}s)")
