"""Subprocess launch and retryable tree-cleanup helpers for ``live_exact_end``."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
from typing import Any

from agent_procutil import no_window_kwargs, spawn_in_kill_on_close_job

from .live_exact_end_state import live_end_fence_scope

log = logging.getLogger("agent-bridge")

_DEFERRED_CLEANUP_TASKS: set[asyncio.Task[None]] = set()
_UNRESOLVED_CLEANUPS: dict[tuple[str, str], dict[str, Any]] = {}


def _persist_unresolved_cleanup(
    session_id: str,
    worktree_id: str,
    proc: asyncio.subprocess.Process,
    *,
    owned_pgid: int | None,
    leader_start: str | None,
    fence_cm: Any = None,
) -> None:
    """Transfer unresolved helper cleanup to durable lifecycle ownership."""
    pid = getattr(proc, "pid", None)
    _UNRESOLVED_CLEANUPS[(session_id, worktree_id)] = {
        "session_id": session_id,
        "worktree_id": worktree_id,
        "pid": pid if isinstance(pid, int) else None,
        "owned_pgid": owned_pgid,
        "leader_start": leader_start,
        "fence_cm": fence_cm,
    }
    if (
        sys.platform != "win32"
        and isinstance(owned_pgid, int)
        and owned_pgid > 1
        and isinstance(leader_start, str)
        and leader_start
    ):
        with contextlib.suppress(Exception):
            from . import hosted_cleanup_pending

            hosted_cleanup_pending.hold(
                session_id,
                f"live-end-{owned_pgid}",
                processes=[(owned_pgid, leader_start)],
                groups=[(owned_pgid, leader_start)],
            )


async def cleanup_end_subprocess(
    proc: asyncio.subprocess.Process,
    job: Any,
    *,
    owned_pgid: int | None = None,
    leader_start: str | None = None,
    grace: float = 2.0,
) -> bool:
    """Terminate and reap an owned ``end-session`` subprocess tree.

    Returns ``True`` only when both the process group (on POSIX) and the
    direct child process are positively confirmed exited. Returns ``False``
    when ``kill_pinned_group`` refuses, ``group_gone`` is still ``False``, or
    reaping the direct child fails/times out.
    """
    from .hosted_cleanup_pending import group_gone
    from .procgroup import kill_pinned_group
    from .routes._worktree_exec_cleanup import kill_windows_process_tree

    try:
        if job is not None:
            with contextlib.suppress(Exception):
                job.close()
        pid = getattr(proc, "pid", None)
        if sys.platform == "win32":
            if proc.returncode is None and isinstance(pid, int) and pid > 0:
                await asyncio.to_thread(kill_windows_process_tree, pid)
        else:
            # Identity-bound POSIX group teardown: kill_pinned_group verifies
            # process_start_time(owned_pgid) == leader_start and refuses reused PGIDs.
            # When kill_pinned_group returns False OR group_gone is still False, do NOT
            # kill the leader alone (that would orphan surviving descendants); return False
            # so deferred retry retains fence ownership until the entire group is gone.
            if (
                isinstance(owned_pgid, int)
                and owned_pgid > 1
                and isinstance(leader_start, str)
                and leader_start
            ):
                cleaned = False
                for attempt in range(3):
                    signaled = bool(await asyncio.to_thread(kill_pinned_group, owned_pgid, leader_start))
                    gone = bool(await asyncio.to_thread(group_gone, owned_pgid, leader_start)) if signaled else False
                    if signaled and gone:
                        cleaned = True
                        break
                    if attempt < 2:
                        await asyncio.sleep(0.1)
                if not cleaned:
                    return False
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            except OSError:
                return False
            try:
                await asyncio.wait_for(proc.wait(), timeout=grace)
            except (TimeoutError, asyncio.TimeoutError, OSError):
                return False
            if proc.returncode is None:
                return False
        return True
    except Exception:
        log.debug("Failed cleaning up end-session subprocess", exc_info=True)
        return False


def schedule_deferred_cleanup(
    session_id: str,
    worktree_id: str,
    proc: asyncio.subprocess.Process,
    job: Any,
    *,
    owned_pgid: int | None,
    leader_start: str | None,
    manager: Any = None,
    retry_interval: float = 0.25,
    max_attempts: int = 120,
) -> None:
    """Hold the retirement fence and drain count continuously while retrying tree cleanup.

    If retry attempts exhaust or the task is cancelled before cleanup is confirmed,
    ownership is transferred to durable/persistent unresolved-cleanup custody and
    the retirement fence remains held so no overlapping lifecycle mutation can race.
    """
    fence_cm = live_end_fence_scope(session_id, worktree_id)
    fence_cm.__enter__()
    if manager is not None:
        manager._active_acquisitions = getattr(manager, "_active_acquisitions", 0) + 1

    resolved_flag = [False]

    async def _runner() -> None:
        try:
            for _ in range(max_attempts):
                await asyncio.sleep(retry_interval)
                if await cleanup_end_subprocess(
                    proc, job, owned_pgid=owned_pgid, leader_start=leader_start,
                ):
                    resolved_flag[0] = True
                    _UNRESOLVED_CLEANUPS.pop((session_id, worktree_id), None)
                    return
        except asyncio.CancelledError:
            raise

    def _on_done(done_task: asyncio.Task[None]) -> None:
        _DEFERRED_CLEANUP_TASKS.discard(done_task)
        if not resolved_flag[0]:
            _persist_unresolved_cleanup(
                session_id,
                worktree_id,
                proc,
                owned_pgid=owned_pgid,
                leader_start=leader_start,
                fence_cm=fence_cm,
            )
        if job is not None and resolved_flag[0]:
            with contextlib.suppress(Exception):
                job.close()
        if manager is not None:
            manager._active_acquisitions = max(0, getattr(manager, "_active_acquisitions", 1) - 1)
        if resolved_flag[0]:
            fence_cm.__exit__(None, None, None)

    task = asyncio.create_task(_runner())
    _DEFERRED_CLEANUP_TASKS.add(task)
    task.add_done_callback(_on_done)


async def invoke_worktrees_end_session(
    *,
    project: str | None,
    worktree_id: str,
    session_id: str,
    dry_run: bool,
    force: bool,
    timeout: float,
    manager: Any = None,
    spawner: Any = None,
) -> dict[str, Any]:
    """Run local ``agent-worktrees end-session`` and return its parsed JSON payload."""
    from .session_lifecycle_cli import (
        _agent_worktrees_environment,
        _agent_worktrees_launch_prefix,
    )

    try:
        prefix = _agent_worktrees_launch_prefix()
    except Exception as exc:
        return {"ok": False, "code": "native_end_owner_unavailable", "error": str(exc)}
    if not prefix:
        return {
            "ok": False,
            "code": "native_end_owner_unavailable",
            "error": "Local agent-worktrees runtime is unavailable",
        }
    argv = [*prefix]
    if project:
        argv += ["--project", project]
    argv += ["end-session", worktree_id, "--session-id", session_id, "--json"]
    if dry_run:
        argv.append("--dry-run")
    if force:
        argv.append("--force")
    spawn_fn = spawner if spawner is not None else spawn_in_kill_on_close_job
    proc, job = await spawn_fn(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
        env=_agent_worktrees_environment(),
        **no_window_kwargs(),
    )
    owned_pgid: int | None = None
    leader_start: str | None = None
    if sys.platform != "win32" and isinstance(getattr(proc, "pid", None), int) and proc.pid > 0:
        from zdd.diagnostics import process_start_time as _zdd_start_time

        owned_pgid = int(proc.pid)
        leader_start = _zdd_start_time(owned_pgid)
    deferred = False
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=max(0.05, timeout))
    except (TimeoutError, asyncio.TimeoutError):
        cleaned = await asyncio.shield(
            cleanup_end_subprocess(proc, job, owned_pgid=owned_pgid, leader_start=leader_start),
        )
        if not cleaned:
            deferred = True
            schedule_deferred_cleanup(
                session_id,
                worktree_id,
                proc,
                job,
                owned_pgid=owned_pgid,
                leader_start=leader_start,
                manager=manager,
            )
        return {
            "ok": False,
            "code": "native_end_unconfirmed",
            "error": "Owning agent-worktrees end-session timed out; outcome is unconfirmed",
        }
    except asyncio.CancelledError:
        cleaned = await asyncio.shield(
            cleanup_end_subprocess(proc, job, owned_pgid=owned_pgid, leader_start=leader_start),
        )
        if not cleaned:
            deferred = True
            schedule_deferred_cleanup(
                session_id,
                worktree_id,
                proc,
                job,
                owned_pgid=owned_pgid,
                leader_start=leader_start,
                manager=manager,
            )
        raise
    finally:
        if job is not None and not deferred:
            with contextlib.suppress(Exception):
                job.close()
    stdout = (stdout_b or b"").decode("utf-8", errors="replace").strip()
    stderr = (stderr_b or b"").decode("utf-8", errors="replace").strip()
    if stdout:
        try:
            parsed = json.loads(stdout)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    lowered = stderr.lower()
    if proc.returncode != 0 and (
        "invalid choice" in lowered
        or "unrecognized arguments" in lowered
        or "unknown command" in lowered
    ):
        return {
            "ok": False,
            "code": "native_end_owner_unsupported",
            "error": "Owning agent-worktrees runtime does not support identity-pinned CLI/mux end-session",
        }
    return {
        "ok": False,
        "code": "native_end_unconfirmed",
        "error": stderr or f"agent-worktrees end-session exited {proc.returncode} without valid JSON",
    }
