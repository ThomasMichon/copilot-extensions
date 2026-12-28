"""Subprocess launch and retryable tree-cleanup helpers for ``live_exact_end``."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
import threading
from typing import Any

from agent_procutil import no_window_kwargs, spawn_in_kill_on_close_job

from .live_exact_end_state import live_end_fence_scope

log = logging.getLogger("agent-bridge")

_DEFERRED_CLEANUP_TASKS: set[asyncio.Task[None]] = set()
_UNRESOLVED_CLEANUPS: dict[tuple[str, str], dict[str, Any]] = {}
_SETTLE_WORKER_LOCK = threading.Lock()
_SETTLE_WORKER_THREAD: threading.Thread | None = None
_SETTLE_WAKE = threading.Event()


def _settlement_worker_loop() -> None:
    global _SETTLE_WORKER_THREAD
    try:
        while True:
            if not _UNRESOLVED_CLEANUPS:
                with _SETTLE_WORKER_LOCK:
                    if not _UNRESOLVED_CLEANUPS:
                        _SETTLE_WORKER_THREAD = None
                        return
            settle_unresolved_cleanups()
            if not _UNRESOLVED_CLEANUPS:
                continue
            _SETTLE_WAKE.wait(timeout=0.5)
            _SETTLE_WAKE.clear()
    finally:
        with _SETTLE_WORKER_LOCK:
            if _SETTLE_WORKER_THREAD is threading.current_thread():
                _SETTLE_WORKER_THREAD = None


def _ensure_settlement_worker() -> None:
    global _SETTLE_WORKER_THREAD
    with _SETTLE_WORKER_LOCK:
        if _SETTLE_WORKER_THREAD is not None and _SETTLE_WORKER_THREAD.is_alive():
            _SETTLE_WAKE.set()
            return
        t = threading.Thread(
            target=_settlement_worker_loop,
            name="live-exact-end-settle",
            daemon=True,
        )
        _SETTLE_WORKER_THREAD = t
        t.start()


def _decrement_active_acquisitions(
    manager: Any, loop: asyncio.AbstractEventLoop | None = None,
) -> None:
    """Decrement ``manager._active_acquisitions`` on the owning event loop when live."""
    if manager is None:
        return

    def _dec() -> None:
        manager._active_acquisitions = max(0, getattr(manager, "_active_acquisitions", 1) - 1)

    if loop is not None and not loop.is_closed():
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not loop:
            try:
                loop.call_soon_threadsafe(_dec)
                return
            except RuntimeError:
                pass
    _dec()


def _persist_unresolved_cleanup(
    session_id: str,
    worktree_id: str,
    proc: asyncio.subprocess.Process,
    *,
    job: Any = None,
    cleanup_state: dict[str, Any] | None = None,
    job_settled: bool = False,
    owned_pgid: int | None,
    leader_start: str | None,
    fence_cm: Any = None,
    manager: Any = None,
    loop: asyncio.AbstractEventLoop | None = None,
) -> None:
    """Transfer unresolved helper cleanup (fence + drain count) to durable lifecycle ownership."""
    pid = getattr(proc, "pid", None)
    state_obj: dict[str, Any] = (
        cleanup_state
        if cleanup_state is not None
        else {"job_settled": bool(job_settled), "lock": threading.Lock()}
    )
    entry_lock = state_obj.get("lock")
    if entry_lock is None:
        entry_lock = threading.Lock()
        state_obj["lock"] = entry_lock
    _UNRESOLVED_CLEANUPS[(session_id, worktree_id)] = {
        "session_id": session_id,
        "worktree_id": worktree_id,
        "proc": proc,
        "job": job,
        "cleanup_state": state_obj,
        "job_settled": bool(state_obj.get("job_settled", job_settled)),
        "pid": pid if isinstance(pid, int) else None,
        "owned_pgid": owned_pgid,
        "leader_start": leader_start,
        "fence_cm": fence_cm,
        "manager": manager,
        "loop": loop,
        "lock": entry_lock,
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
    _ensure_settlement_worker()


def _signal_owned_posix_group(
    owned_pgid: int, leader_start: str, *, leader_reaped: bool = False,
) -> bool:
    """Terminate an owned POSIX process group and confirm it is empty.

    Uses ``kill_pinned_group`` while the leader is alive. Only when we have
    positively reaped our direct child (``leader_reaped=True``) AND
    ``os.kill(owned_pgid, 0)`` raises ``ProcessLookupError`` (proving PID
    ``owned_pgid`` is neither a live unreadable leader nor reused) while
    ``group_gone`` is still ``False`` (kernel keeps a non-empty PGID from being
    reused), send ``os.killpg(owned_pgid, SIGKILL)`` to surviving descendants.
    """
    from .hosted_cleanup_pending import group_gone
    from .procgroup import kill_pinned_group

    signaled = bool(kill_pinned_group(owned_pgid, leader_start))
    if not signaled:
        return False
    if group_gone(owned_pgid, leader_start):
        return True
    if leader_reaped:
        pid_absent = False
        try:
            os.kill(owned_pgid, 0)
        except ProcessLookupError:
            pid_absent = True
        except OSError:
            pid_absent = False
        if pid_absent:
            getpgrp = getattr(os, "getpgrp", None)
            killpg = getattr(os, "killpg", None)
            if callable(getpgrp) and callable(killpg) and owned_pgid != getpgrp():
                with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                    killpg(owned_pgid, getattr(signal, "SIGKILL", 9))
    return bool(group_gone(owned_pgid, leader_start))


def _posix_group_confirmed_gone(owned_pgid: int, leader_start: str | None) -> bool:
    """Return True only when the POSIX process group is positively confirmed empty."""
    if isinstance(leader_start, str) and leader_start:
        from .hosted_cleanup_pending import group_gone

        return bool(group_gone(owned_pgid, leader_start))
    killpg = getattr(os, "killpg", None)
    if not callable(killpg):
        return False
    try:
        killpg(owned_pgid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def settle_unresolved_cleanups(
    *, session_id: str | None = None, worktree_id: str | None = None,
) -> int:
    """Observe unresolved deferred cleanups and release fences once helpers are confirmed gone."""
    if not _UNRESOLVED_CLEANUPS:
        return 0
    settled = 0
    for key, entry in list(_UNRESOLVED_CLEANUPS.items()):
        sid, wid = key
        if session_id is not None and sid != session_id:
            continue
        if worktree_id is not None and wid != worktree_id:
            continue
        entry_lock = entry.get("lock")
        lock_cm: Any = entry_lock if entry_lock is not None else contextlib.nullcontext()
        with lock_cm:
            if _UNRESOLVED_CLEANUPS.get(key) is not entry:
                continue
            proc = entry.get("proc")
            owned_pgid = entry.get("owned_pgid")
            leader_start = entry.get("leader_start")
            # On Windows, retry owned-Job termination BEFORE checking proc.returncode so a
            # hung helper whose Job becomes terminable after retry exhaustion can be terminated
            # and reaped instead of keeping fences and drain accounting held indefinitely.
            if sys.platform == "win32":
                cstate = entry.get("cleanup_state")
                settled_now = bool(
                    (cstate.get("job_settled", False) if isinstance(cstate, dict) else False)
                    or entry.get("job_settled", False)
                )
                if not settled_now:
                    job = entry.get("job")
                    if job is None:
                        continue
                    terminate_wait = getattr(job, "terminate_and_wait", None)
                    if not callable(terminate_wait):
                        continue
                    try:
                        terminate_wait(0.05)
                    except (TimeoutError, OSError, RuntimeError):
                        continue
                    entry["job_settled"] = True
                    if isinstance(cstate, dict):
                        cstate["job_settled"] = True
                if proc is not None and getattr(proc, "returncode", None) is None:
                    continue
            else:
                # On POSIX, retry identity-pinned group termination BEFORE checking
                # proc.returncode so a hung helper whose group becomes terminable after
                # deferred retry exhaustion/cancellation does not keep fences held forever.
                if isinstance(owned_pgid, int) and owned_pgid > 1:
                    if not _posix_group_confirmed_gone(owned_pgid, leader_start):
                        if isinstance(leader_start, str) and leader_start:
                            with contextlib.suppress(Exception):
                                _signal_owned_posix_group(
                                    owned_pgid,
                                    leader_start,
                                    leader_reaped=(
                                        proc is not None and getattr(proc, "returncode", None) is not None
                                    ),
                                )
                        if not _posix_group_confirmed_gone(owned_pgid, leader_start):
                            continue
                if proc is not None and getattr(proc, "returncode", None) is None:
                    continue
            removed = _UNRESOLVED_CLEANUPS.pop(key, None)
            if removed is None:
                continue
            if (
                sys.platform != "win32"
                and isinstance(owned_pgid, int)
                and owned_pgid > 1
                and isinstance(leader_start, str)
                and leader_start
            ):
                with contextlib.suppress(Exception):
                    from . import hosted_cleanup_pending

                    hosted_cleanup_pending.release(sid, f"live-end-{owned_pgid}")
            mgr = removed.get("manager")
            _decrement_active_acquisitions(mgr, removed.get("loop"))
            fence_cm = removed.get("fence_cm")
            if fence_cm is not None:
                with contextlib.suppress(Exception):
                    fence_cm.__exit__(None, None, None)
            settled += 1
    return settled


async def cleanup_end_subprocess(
    proc: asyncio.subprocess.Process,
    job: Any,
    *,
    owned_pgid: int | None = None,
    leader_start: str | None = None,
    grace: float = 2.0,
    cleanup_state: dict[str, Any] | None = None,
) -> bool:
    """Terminate and reap an owned ``end-session`` subprocess tree.

    Returns ``True`` only when both the process group (on POSIX) / Job Object
    (on Windows, confirmed empty via ``terminate_and_wait``) and the direct
    child process are positively confirmed exited. ``cleanup_state`` preserves
    ``job_settled=True`` and shares a ``threading.Lock`` across retries and
    off-loop settlement even if the caller is cancelled mid-``terminate_and_wait``.
    """
    state: dict[str, Any] = (
        cleanup_state
        if cleanup_state is not None
        else {"job_settled": False, "lock": threading.Lock()}
    )
    state_lock = state.get("lock")
    if state_lock is None:
        state_lock = threading.Lock()
        state["lock"] = state_lock
    try:
        if sys.platform == "win32":
            if not state.get("job_settled", False):
                if job is None:
                    # Without kill-on-close Job containment we cannot prove descendants exited.
                    return False
                terminate_wait = getattr(job, "terminate_and_wait", None)
                if not callable(terminate_wait):
                    return False

                def _run_job_terminate_locked() -> None:
                    with state_lock:
                        if state.get("job_settled", False):
                            return
                        terminate_wait(max(0.05, grace))
                        # Record settlement inside the worker under state_lock so even if
                        # the caller's await is cancelled mid-call, settlement sees True.
                        state["job_settled"] = True

                try:
                    await asyncio.to_thread(_run_job_terminate_locked)
                except (TimeoutError, OSError, RuntimeError):
                    return False
        else:
            if job is not None:
                with contextlib.suppress(Exception):
                    job.close()
            if isinstance(owned_pgid, int) and owned_pgid > 1:
                if isinstance(leader_start, str) and leader_start:
                    cleaned = False
                    for attempt in range(3):
                        if await asyncio.to_thread(
                            _signal_owned_posix_group,
                            owned_pgid,
                            leader_start,
                            leader_reaped=(proc.returncode is not None),
                        ):
                            cleaned = True
                            break
                        if attempt < 2:
                            await asyncio.sleep(0.1)
                    if not cleaned:
                        return False
                else:
                    # Without a leader birth token we must NOT blind-signal the PGID,
                    # and we must NOT report success while the group still has live members.
                    if not await asyncio.to_thread(_posix_group_confirmed_gone, owned_pgid, None):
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
    cleanup_state: dict[str, Any] | None = None,
    extra_session_ids: tuple[str, ...] = (),
) -> None:
    """Hold the retirement fence and drain count continuously while retrying tree cleanup.

    If retry attempts exhaust or the task is cancelled before cleanup is confirmed,
    ownership is transferred to durable/persistent unresolved-cleanup custody and
    the retirement fence remains held so no overlapping lifecycle mutation can race.
    """
    fence_cm = live_end_fence_scope(
        session_id, worktree_id, extra_session_ids=extra_session_ids,
    )
    fence_cm.__enter__()
    if manager is not None:
        manager._active_acquisitions = getattr(manager, "_active_acquisitions", 0) + 1

    resolved_flag = [False]
    state: dict[str, Any] = (
        cleanup_state
        if cleanup_state is not None
        else {"job_settled": False, "lock": threading.Lock()}
    )
    if state.get("lock") is None:
        state["lock"] = threading.Lock()

    async def _runner() -> None:
        try:
            for _ in range(max_attempts):
                await asyncio.sleep(retry_interval)
                if await cleanup_end_subprocess(
                    proc, job, owned_pgid=owned_pgid, leader_start=leader_start,
                    cleanup_state=state,
                ):
                    resolved_flag[0] = True
                    _UNRESOLVED_CLEANUPS.pop((session_id, worktree_id), None)
                    return
        except asyncio.CancelledError:
            raise

    owning_loop: asyncio.AbstractEventLoop | None = None
    with contextlib.suppress(RuntimeError):
        owning_loop = asyncio.get_running_loop()

    def _on_done(done_task: asyncio.Task[None]) -> None:
        _DEFERRED_CLEANUP_TASKS.discard(done_task)
        if not resolved_flag[0]:
            _persist_unresolved_cleanup(
                session_id,
                worktree_id,
                proc,
                job=job,
                cleanup_state=state,
                job_settled=bool(state.get("job_settled", False)),
                owned_pgid=owned_pgid,
                leader_start=leader_start,
                fence_cm=fence_cm,
                manager=manager,
                loop=owning_loop,
            )
            return
        if job is not None:
            with contextlib.suppress(Exception):
                job.close()
        _decrement_active_acquisitions(manager, owning_loop)
        fence_cm.__exit__(None, None, None)

    task = asyncio.create_task(_runner())
    _DEFERRED_CLEANUP_TASKS.add(task)
    task.add_done_callback(_on_done)


def receiver_process_confirmed_gone(
    pid: int | None, started_at: float | None,
) -> tuple[bool, str | None]:
    """Return ``(True, None)`` only when the registered receiver PID is positively gone."""
    if pid is None:
        return False, "Registered receiver PID is unavailable; cannot confirm receiver exit"
    try:
        import psutil

        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return True, None
        if started_at is not None:
            observed = float(proc.create_time())
            if abs(observed - started_at) >= 2.0:
                return True, None
        return False, f"Registered receiver process PID {pid} is still running"
    except Exception as exc:
        if type(exc).__name__ == "NoSuchProcess":
            return True, None
        return False, f"Could not verify exit of registered receiver PID {pid}: {exc}"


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
    expected_pid: int | None = None,
    expected_started_at: float | None = None,
    absent_only: bool = False,
    known_aliases: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Run local ``agent-worktrees end-session`` under one single absolute deadline."""
    from .session_lifecycle_cli import (
        _agent_worktrees_environment,
        _agent_worktrees_launch_prefix,
    )

    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.05, timeout)

    rem = deadline - loop.time()
    if rem <= 0:
        return {
            "ok": False,
            "code": "native_end_lifecycle_busy",
            "error": "Request deadline expired before resolving agent-worktrees runtime",
        }
    try:
        prefix, env = await asyncio.wait_for(
            asyncio.to_thread(
                lambda: (_agent_worktrees_launch_prefix(), _agent_worktrees_environment()),
            ),
            timeout=rem,
        )
    except (TimeoutError, asyncio.TimeoutError):
        return {
            "ok": False,
            "code": "native_end_lifecycle_busy",
            "error": "Timed out resolving local agent-worktrees runtime",
        }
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
    if isinstance(expected_pid, int) and expected_pid > 0:
        argv += ["--expected-pid", str(expected_pid)]
    if isinstance(expected_started_at, (int, float)):
        argv += ["--expected-started-at", f"{float(expected_started_at):.6f}"]
    if absent_only:
        argv.append("--absent-only")
    if dry_run:
        argv.append("--dry-run")
    if force:
        argv.append("--force")

    rem = deadline - loop.time()
    if rem <= 0:
        return {
            "ok": False,
            "code": "native_end_lifecycle_busy",
            "error": "Request deadline expired before spawning agent-worktrees helper",
        }

    spawn_fn = spawner if spawner is not None else spawn_in_kill_on_close_job
    spawn_task: asyncio.Task[tuple[asyncio.subprocess.Process, Any]] = asyncio.create_task(
        spawn_fn(
            *argv,
            require_job=True,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            env=env,
            **no_window_kwargs(),
        )
    )

    def _handoff_pending_spawn() -> None:
        # Acquire replacement fence + drain count BEFORE caller exits its scope so
        # there is zero gap while spawn_task is still pending or cleaning up.
        pending_fence = live_end_fence_scope(
            session_id, worktree_id, extra_session_ids=known_aliases,
        )
        pending_fence.__enter__()
        if manager is not None:
            manager._active_acquisitions = getattr(manager, "_active_acquisitions", 0) + 1

        def _cleanup_late_spawn(
            done_spawn: asyncio.Task[tuple[asyncio.subprocess.Process, Any]],
        ) -> None:
            try:
                if not done_spawn.cancelled() and done_spawn.exception() is None:
                    late_proc, late_job = done_spawn.result()
                    late_pgid: int | None = None
                    late_birth: str | None = None
                    if (
                        sys.platform != "win32"
                        and isinstance(getattr(late_proc, "pid", None), int)
                        and late_proc.pid > 0
                    ):
                        with contextlib.suppress(Exception):
                            from zdd.diagnostics import process_start_time as _late_start

                            late_pgid = int(late_proc.pid)
                            late_birth = _late_start(late_pgid)
                    # Enter deferred cleanup's own fence + drain count BEFORE releasing pending_fence.
                    schedule_deferred_cleanup(
                        session_id,
                        worktree_id,
                        late_proc,
                        late_job,
                        owned_pgid=late_pgid,
                        leader_start=late_birth,
                        manager=manager,
                        retry_interval=0.05,
                        extra_session_ids=known_aliases,
                    )
            finally:
                if manager is not None:
                    manager._active_acquisitions = max(
                        0, getattr(manager, "_active_acquisitions", 1) - 1,
                    )
                pending_fence.__exit__(None, None, None)

        if spawn_task.done():
            _cleanup_late_spawn(spawn_task)
        else:
            spawn_task.add_done_callback(_cleanup_late_spawn)

    try:
        proc, job = await asyncio.wait_for(asyncio.shield(spawn_task), timeout=rem)
    except (TimeoutError, asyncio.TimeoutError):
        _handoff_pending_spawn()
        return {
            "ok": False,
            "code": "native_end_unconfirmed",
            "error": "Timed out spawning local agent-worktrees end-session helper",
        }
    except asyncio.CancelledError:
        _handoff_pending_spawn()
        raise
    except (OSError, RuntimeError) as exc:
        return {
            "ok": False,
            "code": "native_end_owner_unavailable",
            "error": f"Could not launch Job-contained agent-worktrees helper: {exc}",
        }

    owned_pgid: int | None = None
    leader_start: str | None = None
    if sys.platform != "win32" and isinstance(getattr(proc, "pid", None), int) and proc.pid > 0:
        from zdd.diagnostics import process_start_time as _zdd_start_time

        owned_pgid = int(proc.pid)
        leader_start = _zdd_start_time(owned_pgid)
    cleanup_state: dict[str, Any] = {"job_settled": False, "lock": threading.Lock()}
    deferred = False

    async def _run_cleanup_safely() -> None:
        nonlocal deferred
        cleanup_task: asyncio.Task[bool] = asyncio.create_task(
            cleanup_end_subprocess(
                proc,
                job,
                owned_pgid=owned_pgid,
                leader_start=leader_start,
                cleanup_state=cleanup_state,
            )
        )
        try:
            cleaned = await asyncio.shield(cleanup_task)
        except asyncio.CancelledError:
            # Caller was cancelled while cleanup_task is still running: NEVER let our
            # finally block close job concurrently or release fence/drain count early!
            deferred = True
            pending_fence = live_end_fence_scope(
                session_id, worktree_id, extra_session_ids=known_aliases,
            )
            pending_fence.__enter__()
            if manager is not None:
                manager._active_acquisitions = getattr(manager, "_active_acquisitions", 0) + 1

            def _on_cleanup_done(done_cleanup: asyncio.Task[bool]) -> None:
                try:
                    ok = (
                        not done_cleanup.cancelled()
                        and done_cleanup.exception() is None
                        and bool(done_cleanup.result())
                    )
                    if ok:
                        if job is not None:
                            with contextlib.suppress(Exception):
                                job.close()
                    else:
                        schedule_deferred_cleanup(
                            session_id,
                            worktree_id,
                            proc,
                            job,
                            owned_pgid=owned_pgid,
                            leader_start=leader_start,
                            manager=manager,
                            cleanup_state=cleanup_state,
                            extra_session_ids=known_aliases,
                        )
                finally:
                    _decrement_active_acquisitions(manager, loop)
                    pending_fence.__exit__(None, None, None)

            if cleanup_task.done():
                _on_cleanup_done(cleanup_task)
            else:
                cleanup_task.add_done_callback(_on_cleanup_done)
            raise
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
                cleanup_state=cleanup_state,
                extra_session_ids=known_aliases,
            )

    comm_rem = deadline - loop.time()
    try:
        if comm_rem <= 0:
            raise TimeoutError("Request deadline expired immediately after helper spawn")
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=comm_rem)
    except (TimeoutError, asyncio.TimeoutError, OSError):
        await _run_cleanup_safely()
        return {
            "ok": False,
            "code": "native_end_unconfirmed",
            "error": "Owning agent-worktrees end-session timed out or failed I/O; outcome is unconfirmed",
        }
    except asyncio.CancelledError:
        await _run_cleanup_safely()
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
