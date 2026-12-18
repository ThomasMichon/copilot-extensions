"""Persistent headless JSON-RPC client for Copilot Decision Models (`decisions.ask`)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
import time
from collections import deque
from typing import Any

from agent_procutil import no_window_kwargs

from .decision_config import DecisionRouterConfig
from .procgroup import terminate_windows_tree
from .transport import _wrap_batch_for_windows

log = logging.getLogger("agent-bridge")

_RETRYABLE_KINDS = frozenset({"rateLimited", "timeout", "unavailable", "overloaded"})
_FALLBACK_KINDS = frozenset({"noModel", "unavailable", "overloaded", "rateLimited", "timeout"})
_MAX_RETRY_SLEEP_S = 5.0
_CLOSE_TIMEOUT_S = 5.0


class DecisionRpcError(RuntimeError):
    """Structured error raised when a `decisions.ask` or `models.list` RPC fails."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "unavailable",
        status_code: int | None = None,
        retry_after_ms: int | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code
        self.retry_after_ms = retry_after_ms
        self.data = data or {}


class PersistentDecisionClient:
    """Async Content-Length framed JSON-RPC 2.0 client over `copilot --headless --stdio`.

    Lazy-starts one resident subprocess per daemon, drains stderr continuously
    so pipe buffers never stall, serializes RPC exchanges safely, honors
    `retryAfterMs` backpressure, and falls back across configured models.
    """

    def __init__(self, config: DecisionRouterConfig) -> None:
        self._config = config
        self._proc: asyncio.subprocess.Process | None = None
        self._proc_pgid: int | None = None
        self._proc_start_time: float | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._cleanup_task: asyncio.Task[None] | None = None
        self._single_attempts: set[asyncio.Task[dict[str, Any]]] = set()
        self._stderr_tail: deque[str] = deque(maxlen=32)
        self._io_lock = asyncio.Lock()
        self._next_id = 0
        self._closed = False

    @property
    def config(self) -> DecisionRouterConfig:
        return self._config

    @property
    def running(self) -> bool:
        return (
            self._cleanup_task is None and self._proc is not None
            and self._proc.returncode is None
        )

    async def _ensure_started_locked(self) -> asyncio.subprocess.Process:
        if self._closed:
            raise DecisionRpcError("Decision client is closed", kind="unavailable")
        if not self._config.enabled:
            raise DecisionRpcError(
                "Decision router is disabled by configuration", kind="notEnabled"
            )
        if self._cleanup_task is not None:
            await self._cleanup_process_locked()
        if self._proc is not None and self._proc.returncode is None:
            return self._proc
        await self._cleanup_process_locked()
        env = dict(os.environ)
        cmd = _wrap_batch_for_windows(list(self._config.copilot_command), env)
        try:
            spawn_kwargs: dict[str, Any] = dict(no_window_kwargs())
            if sys.platform != "win32":
                spawn_kwargs["start_new_session"] = True
            proc = await asyncio.create_subprocess_exec(
                cmd[0],
                *cmd[1:],
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                **spawn_kwargs,
            )
        except OSError as exc:
            raise DecisionRpcError(
                f"Failed to spawn headless decision server ({cmd[0]}): {exc}",
                kind="unavailable",
            ) from exc
        self._proc = proc
        self._proc_pgid = None
        self._proc_start_time = None
        if sys.platform != "win32" and proc.pid:
            try:
                pgid = os.getpgid(proc.pid)
                if pgid == proc.pid and pgid != os.getpgrp():
                    self._proc_pgid = pgid
                    self._proc_start_time = self._read_proc_start_time(proc.pid)
            except OSError:
                self._proc_pgid = None
                self._proc_start_time = None
        self._stderr_tail.clear()
        if proc.stderr is not None:
            self._stderr_task = asyncio.create_task(
                self._drain_stderr(proc.stderr),
                name="bridge-decision-stderr-drain",
            )
        return proc

    async def _drain_stderr(self, stream: asyncio.StreamReader) -> None:
        """Continuously drain stderr in bounded chunks so long lines never stall the pipe."""
        carry = ""
        try:
            while True:
                chunk = await stream.read(4096)
                if not chunk:
                    if carry.strip():
                        self._stderr_tail.append(carry.strip()[:400])
                    break
                text = carry + chunk.decode("utf-8", errors="replace")
                lines = text.splitlines()
                if text.endswith(("\n", "\r")):
                    carry = ""
                else:
                    carry = lines.pop()[-400:] if lines else text[-400:]
                for line in lines:
                    stripped = line.strip()
                    if stripped:
                        self._stderr_tail.append(stripped[:400])
        except asyncio.CancelledError:
            raise
        except Exception:
            log.debug("Decision server stderr drain stopped", exc_info=True)

    @staticmethod
    def _read_linux_proc_stat(pid: int) -> tuple[str | None, float | None]:
        """Read ``(state, start_ticks)`` from Linux ``/proc/<pid>/stat``."""
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
                stat_text = fh.read()
            rparen = stat_text.rfind(")")
            if rparen != -1:
                fields = stat_text[rparen + 2 :].split()
                if len(fields) > 19:
                    return fields[0], float(fields[19])
        except OSError:
            pass
        return None, None

    @classmethod
    def _read_proc_start_time(cls, pid: int) -> float | None:
        """Read an immutable process start-time stamp (Linux /proc ticks or psutil)."""
        if sys.platform == "win32" or pid <= 0:
            return None
        _, linux_start = cls._read_linux_proc_stat(pid)
        if linux_start is not None:
            return linux_start
        try:
            import psutil

            return float(psutil.Process(pid).create_time())
        except Exception:
            return None

    @classmethod
    def _find_owned_pgrp_members(
        cls,
        pgid: int,
        leader_start: float | None,
    ) -> list[tuple[int, float]]:
        """Return identity-verified live members of ``pgid`` owned by our spawned leader.

        Refuses and returns ``[]`` if ``pgid`` equals our own group, if no
        baseline ``leader_start`` identity was captured, or if ``pid == pgid``
        currently exists with a DIFFERENT start time (proving PGID reuse).
        Excludes zombie (``Z``) and dead (``X``/``x``) processes so already-exited
        unreaped children never cause false teardown timeouts.
        """
        if sys.platform == "win32" or pgid <= 0 or leader_start is None:
            return []
        try:
            if pgid == os.getpgrp():
                return []
        except OSError:
            return []
        # If a process currently holds pid == pgid with a different start time,
        # the numeric PGID has been reused by an unrelated process group.
        current_leader_start = cls._read_proc_start_time(pgid)
        if current_leader_start is not None and current_leader_start != leader_start:
            return []

        members: list[tuple[int, float]] = []
        proc_dir = "/proc"
        if os.path.isdir(proc_dir):
            try:
                entries = os.listdir(proc_dir)
            except OSError:
                entries = []
            for name in entries:
                if not name.isdigit():
                    continue
                pid = int(name)
                try:
                    if os.getpgid(pid) != pgid:
                        continue
                except OSError:
                    continue
                state, start = cls._read_linux_proc_stat(pid)
                if state in ("Z", "X", "x"):
                    continue
                if start is not None and start >= leader_start:
                    members.append((pid, start))
            return members

        try:
            import psutil

            for p in psutil.process_iter(["pid", "create_time", "status"]):
                pid = int(p.info["pid"])
                status = str(p.info.get("status") or "").lower()
                if status in ("zombie", "dead"):
                    continue
                try:
                    if os.getpgid(pid) != pgid:
                        continue
                except OSError:
                    continue
                ct = p.info.get("create_time")
                if isinstance(ct, (int, float)) and float(ct) >= leader_start:
                    members.append((pid, float(ct)))
        except Exception:
            return []
        return members

    @classmethod
    def _signal_verified_member(cls, pid: int, expected_start: float, sig: int) -> bool:
        """Send ``sig`` to ``pid`` only after confirming its start time matches."""
        if sys.platform == "win32" or pid <= 0:
            return False
        pidfd_open = getattr(os, "pidfd_open", None)
        pidfd_send = getattr(signal, "pidfd_send_signal", None)
        if callable(pidfd_open) and callable(pidfd_send):
            fd: int | None = None
            try:
                fd = int(pidfd_open(pid, 0))
                if cls._read_proc_start_time(pid) != expected_start:
                    return False
                pidfd_send(fd, sig)
                return True
            except OSError:
                return False
            finally:
                if fd is not None:
                    with contextlib.suppress(OSError):
                        os.close(fd)
        if cls._read_proc_start_time(pid) != expected_start:
            return False
        try:
            os.kill(pid, sig)
            return True
        except OSError:
            return False

    def _start_cleanup_locked(self) -> asyncio.Task[None] | None:
        task = self._cleanup_task
        if task is None or (task.done() and (task.cancelled() or task.exception() is not None)):
            if self._proc is None:
                self._cleanup_task = None
                return None
            task = asyncio.create_task(self._settle_process(), name="bridge-decision-cleanup")
            # A request cancellation may leave the cleanup awaiting the child.
            # Observe any failure even if no other request comes to collect it.
            task.add_done_callback(lambda completed: None if completed.cancelled() else completed.exception())
            self._cleanup_task = task
        return task

    async def _cleanup_process_locked(self) -> None:
        task = self._start_cleanup_locked()
        if task is None:
            return
        await asyncio.shield(task)
        self._cleanup_task = None

    def _signal_owned_group(self, pgid: int, leader_start: float, sig: int) -> bool:
        members = self._find_owned_pgrp_members(pgid, leader_start)
        for pid, start in members:
            self._signal_verified_member(pid, start, sig)
        return bool(members)

    async def _settle_process(self) -> None:
        proc = self._proc
        owned_pgid = self._proc_pgid
        leader_start = self._proc_start_time
        stderr_task = self._stderr_task
        self._stderr_task = None
        try:
            if proc is not None:
                pgid = owned_pgid or 0
                if proc.returncode is None:
                    if sys.platform == "win32":
                        with contextlib.suppress(Exception):
                            await terminate_windows_tree(proc)
                    elif pgid and leader_start is not None:
                        # Always use identity-verified signaling on POSIX: asyncio's
                        # child watcher can reap the leader before updating
                        # ``proc.returncode``, allowing numeric PID/PGID reuse.
                        await asyncio.to_thread(
                            self._signal_owned_group, pgid, leader_start, signal.SIGTERM,
                        )
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=_CLOSE_TIMEOUT_S)
                    except (asyncio.TimeoutError, TimeoutError):
                        if sys.platform == "win32":
                            with contextlib.suppress(Exception):
                                await terminate_windows_tree(proc)
                            with contextlib.suppress(ProcessLookupError):
                                proc.kill()
                        elif pgid and leader_start is not None:
                            await asyncio.to_thread(
                                self._signal_owned_group, pgid, leader_start, signal.SIGKILL,
                            )
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(proc.wait(), timeout=2.0)
                if proc.returncode is None:
                    raise DecisionRpcError("Decision server child exit is unconfirmed", kind="unavailable")

                # Identity-verified descendant sweep on POSIX: never signal an
                # unverified numeric PGID (protects against PGID reuse after an
                # idle child exits and is reaped by asyncio).
                if sys.platform != "win32" and pgid and leader_start is not None:
                    if await asyncio.to_thread(
                        self._signal_owned_group, pgid, leader_start, signal.SIGKILL,
                    ):
                        settle_deadline = time.monotonic() + 2.0
                        while time.monotonic() < settle_deadline:
                            remaining = await asyncio.to_thread(
                                self._find_owned_pgrp_members, pgid, leader_start,
                            )
                            if not remaining:
                                break
                            await asyncio.sleep(0.05)
                        if await asyncio.to_thread(
                            self._find_owned_pgrp_members, pgid, leader_start,
                        ):
                            raise DecisionRpcError(
                                f"Decision server pgrp {pgid} did not terminate after SIGKILL",
                                kind="unavailable",
                            )
                self._proc = None
                self._proc_pgid = None
                self._proc_start_time = None
        finally:
            if stderr_task is not None:
                stderr_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await stderr_task

    async def close(self) -> None:
        """Terminate the resident decision subprocess cleanly on daemon shutdown."""
        async with self._io_lock:
            self._closed = True
            await self._cleanup_process_locked()

    async def _read_frame_locked(
        self,
        stdout: asyncio.StreamReader,
        *,
        deadline: float,
    ) -> dict[str, Any]:
        headers: dict[str, str] = {}
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                raise DecisionRpcError(
                    "Decision RPC timed out waiting for headers", kind="timeout"
                )
            try:
                line = await asyncio.wait_for(stdout.readline(), timeout=remaining)
            except (asyncio.TimeoutError, TimeoutError) as exc:
                raise DecisionRpcError(
                    "Decision RPC timed out waiting for headers", kind="timeout"
                ) from exc
            if not line:
                tail = " | ".join(list(self._stderr_tail)[-4:])
                raise DecisionRpcError(
                    f"Headless decision server closed stdout unexpectedly ({tail or 'EOF'})",
                    kind="unavailable",
                )
            decoded = line.decode("ascii", errors="replace").strip()
            if not decoded:
                break
            if ":" in decoded:
                key, val = decoded.split(":", 1)
                headers[key.strip().lower()] = val.strip()
        raw_len = headers.get("content-length")
        if raw_len is None or not raw_len.isdigit():
            raise DecisionRpcError(
                "Malformed Content-Length from decision server", kind="upstreamProtocol"
            )
        length = int(raw_len)
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            raise DecisionRpcError("Decision RPC timed out reading body", kind="timeout")
        try:
            body = await asyncio.wait_for(stdout.readexactly(length), timeout=remaining)
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise DecisionRpcError("Decision RPC timed out reading body", kind="timeout") from exc
        except asyncio.IncompleteReadError as exc:
            raise DecisionRpcError(
                "Incomplete JSON-RPC frame from decision server", kind="unavailable"
            ) from exc
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DecisionRpcError(
                f"Invalid JSON from decision server: {exc}", kind="upstreamProtocol"
            ) from exc
        if not isinstance(parsed, dict):
            raise DecisionRpcError(
                "Non-object JSON-RPC message from decision server", kind="upstreamProtocol"
            )
        return parsed

    async def _send_once_locked(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout_s: float,
        admission_deadline: float | None = None,
    ) -> dict[str, Any]:
        def remaining() -> float:
            if admission_deadline is None:
                return timeout_s
            seconds = admission_deadline - time.monotonic()
            if seconds <= 0.0:
                raise DecisionRpcError("Single-attempt decision exceeded its deadline", kind="timeout")
            return seconds

        async def settle() -> None:
            if admission_deadline is None:
                await self._cleanup_process_locked()
            else:
                self._start_cleanup_locked()

        remaining()
        proc = await self._ensure_started_locked()
        if proc.stdin is None or proc.stdout is None:
            raise DecisionRpcError("Decision server stdio pipes unavailable", kind="unavailable")
        self._next_id += 1
        req_id = self._next_id
        payload = json.dumps(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        ).encode("utf-8")
        frame = f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii") + payload
        write_budget = remaining()
        try:
            proc.stdin.write(frame)
            await asyncio.wait_for(proc.stdin.drain(), timeout=min(5.0, write_budget))
        except asyncio.CancelledError:
            await settle()
            raise
        except (OSError, asyncio.TimeoutError, TimeoutError) as exc:
            await settle()
            raise DecisionRpcError(
                f"Failed writing to decision server: {exc}", kind="unavailable"
            ) from exc

        deadline = (
            time.monotonic() + timeout_s if admission_deadline is None else admission_deadline
        )
        try:
            while True:
                if time.monotonic() >= deadline:
                    raise DecisionRpcError(
                        "Decision RPC timed out waiting for matching response",
                        kind="timeout",
                    )
                msg = await self._read_frame_locked(proc.stdout, deadline=deadline)
                if msg.get("id") != req_id:
                    continue
                if "error" in msg:
                    err_obj = msg["error"]
                    err: dict[str, Any] = err_obj if isinstance(err_obj, dict) else {}
                    raw_data = err.get("data")
                    data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
                    kind = str(data.get("kind") or "unavailable")
                    status_raw = data.get("statusCode")
                    retry_raw = data.get("retryAfterMs")
                    raise DecisionRpcError(
                        str(err.get("message") or f"Decision RPC error ({kind})"),
                        kind=kind,
                        status_code=int(status_raw) if isinstance(status_raw, int) else None,
                        retry_after_ms=int(retry_raw) if isinstance(retry_raw, int) else None,
                        data=data,
                    )
                result = msg.get("result")
                if not isinstance(result, dict):
                    raise DecisionRpcError(
                        "Decision RPC returned non-object result", kind="upstreamProtocol"
                    )
                return result
        except (DecisionRpcError, asyncio.CancelledError) as exc:
            # Any stream read failure, timeout, protocol desync, or cancellation
            # may leave unread body bytes in stdout; reset the child process so
            # subsequent requests never inherit corrupted framing state.
            if isinstance(exc, asyncio.CancelledError) or exc.kind in {
                "timeout",
                "unavailable",
                "upstreamProtocol",
            }:
                await settle()
            raise

    async def call_rpc(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Execute one JSON-RPC call with bounded backoff on retryable errors."""
        effective_timeout = timeout_s if timeout_s is not None else self._config.rpc_timeout_s
        last_exc: DecisionRpcError | None = None
        for attempt in range(self._config.max_retries + 1):
            async with self._io_lock:
                try:
                    return await self._send_once_locked(
                        method,
                        params,
                        timeout_s=effective_timeout,
                    )
                except DecisionRpcError as exc:
                    last_exc = exc
            if last_exc.kind not in _RETRYABLE_KINDS or attempt >= self._config.max_retries:
                raise last_exc
            if last_exc.retry_after_ms is not None:
                requested_s = max(last_exc.retry_after_ms / 1000.0, 0.0)
                if requested_s > _MAX_RETRY_SLEEP_S:
                    # Honor server retry-after: do not retry early when the
                    # requested wait exceeds our local interactive budget.
                    raise last_exc
                sleep_s = max(requested_s, 0.05)
            else:
                sleep_s = min(0.5 * (attempt + 1), _MAX_RETRY_SLEEP_S)
            await asyncio.sleep(sleep_s)
        if last_exc is not None:
            raise last_exc
        raise DecisionRpcError(f"Decision RPC {method} exhausted retries", kind="unavailable")

    async def list_decision_models(self) -> list[dict[str, Any]]:
        """Discover available decision models and limits via `models.list`."""
        result = await self.call_rpc("models.list", {})
        models = result.get("decisionModels")
        return [m for m in models if isinstance(m, dict)] if isinstance(models, list) else []

    async def ask_once(
        self, *, context: dict[str, Any], questions: list[dict[str, Any]],
        model: str | None = None, timeout_ms: int,
    ) -> dict[str, Any]:
        """Use exactly one resident RPC attempt, including time spent waiting for its lock."""
        timeout_s = timeout_ms / 1000
        deadline = time.monotonic() + timeout_s
        params = {
            "model": model or self._config.primary_model,
            "context": context, "questions": questions, "timeoutMs": timeout_ms,
        }

        async def send() -> dict[str, Any]:
            async with self._io_lock:
                return await self._send_once_locked(
                    "decisions.ask", params, timeout_s=timeout_s, admission_deadline=deadline,
                )

        task = asyncio.create_task(send(), name="bridge-single-decision")
        self._single_attempts.add(task)

        def settled(completed: asyncio.Task[dict[str, Any]]) -> None:
            self._single_attempts.discard(completed)
            if not completed.cancelled():
                completed.exception()

        task.add_done_callback(settled)
        try:
            done, _ = await asyncio.wait((task,), timeout=max(0.0, deadline - time.monotonic()))
            if not done or time.monotonic() >= deadline:
                raise DecisionRpcError("Single-attempt decision exceeded its deadline", kind="timeout")
            return task.result()
        finally:
            if not task.done():
                # The task still owns the I/O lock or has registered its
                # shielded cleanup. The caller's deadline does not wait on it.
                task.cancel()

    async def ask(
        self,
        *,
        context: dict[str, Any],
        questions: list[dict[str, Any]],
        model: str | None = None,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        """Invoke `decisions.ask`, falling back to `fallback_model` when configured."""
        effective_timeout_ms = (
            timeout_ms if timeout_ms is not None else int(self._config.rpc_timeout_s * 1000)
        )
        effective_timeout_ms = max(250, min(effective_timeout_ms, 30_000))
        requested_model = model or self._config.primary_model
        candidates = [requested_model]
        if (
            model is None
            and self._config.fallback_model
            and self._config.fallback_model not in candidates
        ):
            candidates.append(self._config.fallback_model)

        last_exc: DecisionRpcError | None = None
        for idx, candidate in enumerate(candidates):
            params: dict[str, Any] = {
                "model": candidate,
                "context": context,
                "questions": questions,
                "timeoutMs": effective_timeout_ms,
            }
            try:
                return await self.call_rpc(
                    "decisions.ask",
                    params,
                    timeout_s=(effective_timeout_ms / 1000.0) + 2.0,
                )
            except DecisionRpcError as exc:
                last_exc = exc
                if exc.kind not in _FALLBACK_KINDS or idx + 1 >= len(candidates):
                    raise
                log.warning(
                    "Decision model %s failed (%s); falling back to %s",
                    candidate,
                    exc.kind,
                    candidates[idx + 1],
                )
        if last_exc is not None:
            raise last_exc
        raise DecisionRpcError("Decision ask exhausted model candidates", kind="unavailable")
