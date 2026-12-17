"""stdio upstream transport -- wrap a child-process MCP server.

Spawns the configured ``server.command`` as a child MCP server, injects auth via
the child environment (``server.env`` plus the :class:`AuthInjector`'s
``child_env``), and pumps JSON-RPC line-delimited messages in both directions.

This is the "bridge wrapper around another MCP" case: e.g. wrap a third-party
``npx`` MCP and feed it a host-acquired token by env var.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any

from .._exec import no_window_creationflags, resolve_argv
from .._reaper import TreeReaper
from ..auth.base import AuthInjector
from ..config import BridgeConfig
from ..runner import resolve_npm_command
from .base import Transport

log = logging.getLogger("agent-mcp.stdio")

# asyncio's StreamReader defaults to a 64 KiB line buffer (``_DEFAULT_LIMIT``).
# A single JSON-RPC line from an upstream MCP can be far larger than that -- e.g.
# a ``tools/list`` catalog with dozens of fully-schema'd tools is easily 70-100+
# KiB on one line. At the default limit ``readline()`` raises ``LimitOverrunError``
# and the response is silently lost. Give the child streams a generous limit so
# realistic MCP payloads round-trip; ``storage``/``transform`` decorators exist
# for anything genuinely huge.
_STREAM_LIMIT = 32 * 1024 * 1024  # 32 MiB


class StdioTransport(Transport):
    """Wrap a child-process MCP server over its stdio."""

    def __init__(self, cfg: BridgeConfig, injector: AuthInjector) -> None:
        super().__init__(cfg, injector)
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._reaper: TreeReaper | None = None
        self._connected = False
        self._closing = False
        self._disconnect_emitted = False

    @property
    def is_connected(self) -> bool:
        return (
            self._connected
            and self._proc is not None
            and self._proc.returncode is None
            and self._proc.stdin is not None
            and not self._proc.stdin.is_closing()
        )

    async def start(self) -> None:
        from pathlib import Path

        from ..execution_context import inherited_environment
        from ..home import default_home_dir
        from ..path_env import build_child_env, resolve_execution_cwd

        self._closing = False
        self._disconnect_emitted = False
        env = build_child_env(
            inherited_environment(self.cfg),
            caller_path=self.cfg.inherited_path,
            owner_repo=self.cfg.owner_repo,
            owner_repo_root=self.cfg.owner_repo_root,
            workspace_roots=(Path.cwd(),),
        )
        env.update(self.cfg.server.env)
        env.update(await self.injector.child_env())

        argv = self.cfg.server.command
        if not argv and self.cfg.server.npm:
            # ``server.npm`` names a package; pick the fastest available runner
            # (bunx -> npx) at spawn time against the sanitized child PATH.
            from .._exec import _which

            sanitized_path = env.get("PATH")
            try:
                argv = resolve_npm_command(
                    self.cfg.server.npm,
                    self.cfg.server.npm_args,
                    which=lambda binary: _which(binary, path=sanitized_path),
                    env=env,
                )
            except TypeError:
                argv = resolve_npm_command(self.cfg.server.npm, self.cfg.server.npm_args)
        if not argv:
            raise ValueError("stdio transport requires server.command or server.npm")
        # Resolve argv[0] so .cmd/.bat shims (e.g. npx.cmd) spawn on Windows --
        # create_subprocess_exec only auto-appends .exe, not PATHEXT.
        argv = resolve_argv(argv, path=env.get("PATH"))
        child_cwd: str | None = None
        if self.cfg.owner_repo is not None or self.cfg.source_path is not None:
            child_cwd = resolve_execution_cwd(
                self.cfg.owner_repo, self.cfg.owner_repo_root, default_home_dir(),
            )
        log.info("spawning upstream MCP: %s", " ".join(argv))
        # ``server.reap: tree`` -- govern the whole spawned tree so a launcher's
        # grandchildren (npx -> node ...) can't leak. On POSIX this needs the
        # child in its own session/group at spawn time; on Windows the job is
        # assigned right after spawn (below). Default ``child`` / ``none`` add
        # nothing here.
        spawn_extra: dict[str, Any] = {}
        reaper: TreeReaper | None = None
        if self.cfg.server.reap == "tree":
            reaper = TreeReaper()
            spawn_extra = reaper.spawn_kwargs()
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=None,  # inherit -- child diagnostics go to our stderr
                env=env,
                cwd=child_cwd,
                limit=_STREAM_LIMIT,  # raise the 64 KiB default so large lines survive
                # Windows: spawn the upstream with no console window (a bridge spawns
                # one upstream per session; without this each flashes a cmd/python
                # window). No-op on POSIX.
                creationflags=no_window_creationflags(),
                **spawn_extra,
            )
            if reaper is not None:
                # Bind the child (and its future descendants) to a kill-on-close job
                # (Windows) / record its process group (POSIX) for teardown.
                reaper.track(self._proc.pid)
        except BaseException:
            if reaper is not None:
                reaper.close()
            raise
        self._reaper = reaper
        self._connected = True
        self._reader_task = asyncio.create_task(self._pump_stdout())

    async def _pump_stdout(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            while True:
                try:
                    line = await proc.stdout.readline()
                except asyncio.LimitOverrunError as exc:
                    # A single line exceeded _STREAM_LIMIT. Don't die silently -- log
                    # loudly so the dropped response is diagnosable, and skip past the
                    # oversized frame rather than spinning on it.
                    log.error(
                        "upstream line exceeded stream limit (%d bytes); dropping frame: %s",
                        _STREAM_LIMIT,
                        exc,
                    )
                    try:
                        await proc.stdout.readexactly(exc.consumed)
                    except Exception:
                        break
                    continue
                except ValueError as exc:
                    # e.g. "Separator is not found, and chunk exceed the limit"
                    log.error("upstream stdout read failed: %s", exc)
                    break
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    obj = json.loads(text)
                except json.JSONDecodeError:
                    log.warning("non-JSON line from upstream child: %s", text[:200])
                    continue
                await self._emit_message(obj)
        finally:
            if self._proc is proc:
                self._connected = False
                if not self._closing and not self._disconnect_emitted:
                    if proc.returncode is None:
                        with contextlib.suppress(TimeoutError, asyncio.TimeoutError, OSError):
                            await asyncio.wait_for(proc.wait(), timeout=1.0)
                    if not self._closing and not self._disconnect_emitted:
                        self._disconnect_emitted = True
                        reason = f"upstream stdio exited (returncode={proc.returncode})"
                        log.info("%s", reason)
                        await self._emit_disconnect(reason)

    async def send(self, msg: dict[str, Any]) -> None:
        if not self.is_connected or self._proc is None or self._proc.stdin is None:
            raise RuntimeError("stdio transport not connected")
        data = (json.dumps(msg) + "\n").encode("utf-8")
        self._proc.stdin.write(data)
        await self._proc.stdin.drain()

    async def end_input(self) -> None:
        # Propagate client stdin EOF to the child so it can finish, then let any
        # buffered server output drain via the reader task before we close.
        self._closing = True
        if self._proc and self._proc.stdin and not self._proc.stdin.is_closing():
            self._proc.stdin.close()
        if self._reader_task:
            try:
                await asyncio.wait_for(asyncio.shield(self._reader_task), timeout=5.0)
            except (TimeoutError, asyncio.TimeoutError):
                pass

    async def aclose(self) -> None:
        proc = self._proc
        should_emit = proc is not None and not self._disconnect_emitted
        already_exited = proc is not None and (not self._connected or proc.returncode is not None)
        self._closing = True
        self._connected = False
        if should_emit and proc is not None:
            self._disconnect_emitted = True
            reason = (
                f"upstream stdio exited (returncode={proc.returncode})"
                if already_exited
                else "upstream stdio closed"
            )
            await self._emit_disconnect(reason)
        reader = self._reader_task
        reaper = self._reaper
        self._reader_task = None

        if reader and not reader.done():
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader
        if proc and proc.stdin and not proc.stdin.is_closing():
            with contextlib.suppress(OSError):
                proc.stdin.close()
        # Reap mode governs how the upstream is torn down:
        #   ``none`` -- leave it alone (a self-managed singleton daemon, e.g.
        #               Agency's -- killing it would reap a shared process);
        #   ``tree`` -- kill the whole spawned tree (job close / killpg) so a
        #               launcher's grandchildren die too;
        #   ``child`` (default) -- terminate only the direct child.
        reap = self.cfg.server.reap
        if reap == "none":
            self._proc = None
            self._reaper = None
            return
        try:
            if reaper is not None:  # reap == "tree"
                reaper.close()
            if proc and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except (TimeoutError, asyncio.TimeoutError):
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    with contextlib.suppress(
                        TimeoutError, asyncio.TimeoutError, ProcessLookupError
                    ):
                        await asyncio.wait_for(proc.wait(), timeout=1.0)
                except asyncio.CancelledError:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    raise
        finally:
            if self._proc is proc and (proc is None or proc.returncode is not None):
                self._proc = None
            if self._reaper is reaper:
                self._reaper = None
