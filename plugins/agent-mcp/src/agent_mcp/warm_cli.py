"""Scoped, on-demand warm MCP server reuse and fast CLI schema discovery.

``agent-mcp call --warm`` and ``agent-mcp tools --warm`` auto-ensure a
short-lived, idle-exiting :class:`~agent_mcp.serve.Server` keyed to an
explicit or session-derived scope (defaulting to ``COPILOT_AGENT_SESSION_ID``).
Each scope binds its own private socket directory under
``$AGENT_MCP_HOME/warm/<hash>/`` with ``publish_control=False``, avoiding both
cross-session identity leakage and global cutover-lock contention.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

from agent_procutil.daemon_instances import daemon_entrypoint

from . import ipc, sockio

log = logging.getLogger("agent-mcp.warm")

_DEFAULT_WARM_TTL = 120.0
_DEFAULT_MAX_LIFETIME = 3600.0
_DEFAULT_ENSURE_TIMEOUT = 5.0
_FALSEY = {"0", "false", "off", "no", ""}


def _env_truthy(name: str) -> bool:
    raw = os.environ.get(name)
    return raw is not None and raw.strip().lower() not in _FALSEY


def _default_ttl() -> float:
    raw = os.environ.get("AGENT_MCP_WARM_TTL", "").strip()
    if raw:
        with contextlib.suppress(ValueError):
            val = float(raw)
            if val > 0:
                return val
    return _DEFAULT_WARM_TTL


def resolve_warm_scope(explicit: str | None = None) -> str:
    """Resolve the warm-host scope: explicit flag > env > session ID > default."""
    if explicit and explicit.strip():
        return explicit.strip()
    env_scope = os.environ.get("AGENT_MCP_WARM_SCOPE", "").strip()
    if env_scope:
        return env_scope
    session_id = os.environ.get("COPILOT_AGENT_SESSION_ID", "").strip()
    if session_id:
        return f"session:{session_id}"
    return "default"


def warm_root(home: Path | None = None) -> Path:
    base = home if home is not None else sockio.default_home_dir()
    return Path(base).resolve() / "warm"


def scope_dir(scope: str, home: Path | None = None) -> Path:
    digest = hashlib.sha256(scope.encode("utf-8")).hexdigest()[:16]
    return warm_root(home) / digest


def warm_socket_path(scope: str, home: Path | None = None) -> Path:
    return scope_dir(scope, home) / "warm.sock"


def _meta_path(socket_path: Path) -> Path:
    return socket_path.parent / "scope.json"


def _write_meta(socket_path: Path, data: dict[str, Any]) -> None:
    path = _meta_path(socket_path)
    tmp = path.with_name(f"scope.json.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    with contextlib.suppress(OSError):
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _read_meta(socket_path: Path) -> dict[str, Any]:
    path = _meta_path(socket_path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _has_warm_handle(socket_path: Path) -> bool:
    """True when an endpoint sidecar or AF_UNIX socket exists, ignoring AGENT_MCP_NO_SERVE."""
    return sockio._read_endpoint(socket_path) is not None or sockio._is_socket_file(socket_path)


def _reap_stale_under_lease(socket_path: Path) -> bool:
    """Remove a dead host's handle and metadata while holding its per-scope lease."""
    from single_instance_lease import AlreadyRunningError, SingleInstance

    lease = SingleInstance(socket_path.parent, service="agent-mcp-warm", logger=log)
    try:
        lease.acquire()
    except AlreadyRunningError:
        return False
    try:
        if _has_warm_handle(socket_path) and _probe_warm(socket_path)[0] != "dead":
            return False
        sockio.discard_stale_handle(str(socket_path))
        with contextlib.suppress(OSError):
            _meta_path(socket_path).unlink(missing_ok=True)
        return True
    finally:
        with contextlib.suppress(Exception):
            lease.release()


def _is_confirmed_dead_error(exc: BaseException) -> bool:
    """True only when a connect failure proves no listener exists on the handle."""
    cause = exc.__cause__ if isinstance(exc, sockio.HostUnreachableError) else exc
    if isinstance(cause, (ConnectionRefusedError, FileNotFoundError)):
        return True
    if isinstance(exc, sockio.HostUnreachableError) and cause is None:
        # Missing sidecar on Windows ("no serve endpoint for ...").
        return "no serve endpoint" in str(exc)
    return False


def _probe_warm(socket_path: Path, *, timeout: float = 1.5) -> tuple[str, dict[str, Any] | None]:
    """Classify a warm host handle as ``alive``, ``dead``, or ``inconclusive``.

    Applies ``timeout`` to both connection establishment and reply reading, and
    returns ``dead`` only on confirmed refused/absent endpoints so transient
    timeouts or permission errors never unlink a live host's handle.
    """
    deadline = time.monotonic() + timeout
    try:
        conn, token = sockio._connect(str(socket_path), timeout=timeout)
    except OSError as exc:
        return ("dead", None) if _is_confirmed_dead_error(exc) else ("inconclusive", None)
    try:
        remaining = max(0.05, deadline - time.monotonic())
        conn.settimeout(remaining)
        req: dict[str, Any] = {"op": "ping"}
        if token is not None:
            req["token"] = token
        conn.sendall((json.dumps(req) + "\n").encode("utf-8"))
        line = sockio._read_ack_line(conn, deadline=deadline)
        reply = json.loads(line) if line else None
        if isinstance(reply, dict) and reply.get("ok") is True:
            return "alive", reply
        return "inconclusive", None
    except (TimeoutError, OSError, ValueError):
        return "inconclusive", None
    finally:
        sockio._close(conn)


def _ping_warm(socket_path: Path, *, timeout: float = 1.5) -> dict[str, Any] | None:
    state, reply = _probe_warm(socket_path, timeout=timeout)
    return reply if state == "alive" else None


def _host_matches_generation(reply: dict[str, Any]) -> bool:
    """Confirm a live scoped warm host matches the currently selected runtime slot."""
    from . import incoming

    if incoming.launch_generation() is None:
        return True
    layout = incoming.require_selected()
    if layout is None:
        return True
    return (
        reply.get("version") == layout[0]
        and isinstance(reply.get("runtime_root"), str)
        and Path(reply["runtime_root"]).resolve() == layout[2].resolve()
        and reply.get("ready") is True
        and not reply.get("draining")
    )


def _shutdown_warm(socket_path: Path, *, timeout: float = 2.0) -> bool:
    """Send a clean shutdown op to a warm host with bounded connect and I/O."""
    deadline = time.monotonic() + timeout
    try:
        conn, token = sockio._connect(str(socket_path), timeout=timeout)
    except OSError:
        return False
    try:
        remaining = max(0.05, deadline - time.monotonic())
        conn.settimeout(remaining)
        req: dict[str, Any] = {"op": "shutdown"}
        if token is not None:
            req["token"] = token
        conn.sendall((json.dumps(req) + "\n").encode("utf-8"))
        line = sockio._read_ack_line(conn, deadline=deadline)
        reply = json.loads(line) if line else None
        return isinstance(reply, dict) and reply.get("ok") is True
    except (TimeoutError, OSError, ValueError):
        return False
    finally:
        sockio._close(conn)


def _spawn_warm_host(
    socket_path: Path,
    scope: str,
    *,
    idle_timeout: float,
    max_lifetime: float,
    owner_pid: int | None,
    home: Path,
    host_cwd: str | Path | None = None,
) -> None:
    from agent_procutil import spawn_daemon, windowless_python, windowless_python_env
    from agent_procutil.daemon_instances import DaemonInstanceSpec

    socket_path.parent.mkdir(parents=True, exist_ok=True)
    python = sys.executable
    cmd = [
        windowless_python(python), "-m", "agent_mcp", "warm", "_host",
        "--socket", str(socket_path),
        "--scope", scope,
        "--idle-timeout", str(idle_timeout),
        "--max-lifetime", str(max_lifetime),
    ]
    if owner_pid and owner_pid > 0:
        cmd.extend(["--owner-pid", str(owner_pid)])
    if host_cwd is not None:
        cmd.extend(["--cwd", str(host_cwd)])
    env_overrides = sockio.daemon_env_overrides(home)
    env_overrides.update(windowless_python_env(python))
    # Keep the detached host's physical process CWD in durable MCP state so
    # Windows never holds an open directory handle on a caller's worktree;
    # caller CWD is carried explicitly via --cwd for execution-context checks.
    spawn_daemon(
        cmd,
        cwd=home,
        log_path=socket_path.parent / "warm.log",
        instance=DaemonInstanceSpec(
            "agent-mcp-warm", socket_path.parent, Path(__file__).resolve(),
        ),
        env_overrides=env_overrides,
        contained_fallback=True,
        display=f"agent_mcp warm ({scope})",
    )


def _effective_scope(scope: str, caller_cwd: Path | None) -> tuple[str, str]:
    """Bind scoped hosts to caller CWD, plus generation and root when installed.

    Including CWD in both standalone and installed socket keys ensures callers
    in different directories sharing a scope each get warm reuse without
    colliding on execution-context validation.
    """
    from . import incoming

    raw_cwd = str(caller_cwd) if caller_cwd is not None else os.getcwd()
    resolved_cwd = Path(raw_cwd).resolve()
    if incoming.launch_generation() is None:
        return f"{scope}|cwd:{resolved_cwd}", raw_cwd
    layout = incoming.require_selected()
    gen_tag = f"|gen:{layout[0]}|root:{layout[2].resolve()}" if layout is not None else ""
    return f"{scope}{gen_tag}|cwd:{resolved_cwd}", raw_cwd


def ensure_warm_host(
    scope: str,
    *,
    idle_timeout: float | None = None,
    max_lifetime: float = _DEFAULT_MAX_LIFETIME,
    owner_pid: int | None = None,
    startup_timeout: float = _DEFAULT_ENSURE_TIMEOUT,
    home: Path | None = None,
    caller_cwd: Path | None = None,
) -> Path | None:
    """Return a live, generation-matched scoped warm socket, spawning on demand."""
    from . import incoming

    if incoming.launch_generation() is not None:
        incoming.require_selected()
    resolved_home = (home if home is not None else sockio.default_home_dir()).resolve()
    ttl = _default_ttl() if idle_timeout is None else idle_timeout
    effective_scope, host_cwd = _effective_scope(scope, caller_cwd)
    sock = warm_socket_path(effective_scope, resolved_home)
    existing = sockio.serve_socket_if_available(str(sock))
    if existing is not None:
        state, reply = _probe_warm(sock)
        if state == "alive" and reply is not None:
            if _host_matches_generation(reply):
                return sock
            # Never force-shutdown a live host from another generation that may
            # still be finishing an accepted call; fall back cold instead.
            return None
        elif state == "dead":
            # Leave socket/sidecar replacement to the spawned lease winner so
            # two racing callers can never unlink a freshly bound replacement.
            pass
        else:
            # Inconclusive probe (e.g., busy host timed out): preserve handle
            # and let the caller fall back to a cold one-shot safely.
            return None
    try:
        _spawn_warm_host(
            sock, scope, idle_timeout=ttl, max_lifetime=max_lifetime,
            owner_pid=owner_pid, home=resolved_home, host_cwd=host_cwd,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        log.warning("warm host spawn failed for scope %r: %s", scope, exc)
        return None
    deadline = time.monotonic() + startup_timeout
    while time.monotonic() < deadline:
        if sockio.serve_socket_if_available(str(sock)) is not None:
            state, reply = _probe_warm(sock)
            if state == "alive" and reply is not None and _host_matches_generation(reply):
                return sock
        time.sleep(0.05)
    return None


def _pid_probe(pid: int) -> tuple[Any, Any]:
    """Return ``(alive_fn, close_fn)`` tracking whether ``pid`` is still alive."""
    if sys.platform == "win32":  # pragma: no cover - platform-specific
        from .watchdog import _SYNCHRONIZE, _WAIT_TIMEOUT, _kernel32

        k: Any = _kernel32()  # type: ignore[no-untyped-call]
        handle = k.OpenProcess(_SYNCHRONIZE, False, pid)
        if not handle:
            return (lambda: False), (lambda: None)
        return (
            lambda: k.WaitForSingleObject(handle, 0) == _WAIT_TIMEOUT,
            lambda: k.CloseHandle(handle),
        )

    def _posix_alive() -> bool:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    return _posix_alive, (lambda: None)


def _install_owner_watchdog(
    owner_pid: int, on_death: Any, *, interval: float = 2.0, grace: float = 10.0,
) -> tuple[threading.Event, Any]:
    stop_event = threading.Event()
    alive, close_probe = _pid_probe(owner_pid)

    def _watch() -> None:
        try:
            while not stop_event.wait(interval):
                if alive():
                    continue
                log.info("warm host: owner pid %d gone; stopping host", owner_pid)
                with contextlib.suppress(Exception):
                    on_death()
                if grace > 0 and not stop_event.wait(grace):
                    log.warning("warm host: shutdown exceeded %.1fs; forcing exit", grace)
                    os._exit(0)
                return
        finally:
            with contextlib.suppress(Exception):
                close_probe()

    threading.Thread(target=_watch, name="agent-mcp-warm-owner", daemon=True).start()
    return stop_event, close_probe


@daemon_entrypoint(
    "agent-mcp-warm", source=__file__, purpose="production",
    runtime_root=lambda args: os.path.dirname(os.path.abspath(args.socket)),
)
def run_warm_host(args: argparse.Namespace) -> int:
    """Internal entrypoint for a scoped, idle-exiting warm host."""
    from . import __version__
    from .serve import Server

    sock = Path(args.socket).resolve()
    home_dir = sockio.default_home_dir().resolve()
    home_dir.mkdir(parents=True, exist_ok=True)
    os.environ["AGENT_MCP_HOME"] = str(home_dir)
    # Keep physical process CWD in durable MCP state so Windows never retains a
    # directory handle on a caller's worktree; validate caller CWD logically.
    os.chdir(home_dir)
    context_cwd = str(args.cwd) if getattr(args, "cwd", None) else None

    watch_stop: list[threading.Event] = []
    exit_timers: list[threading.Timer] = []

    def _on_ready() -> None:
        # Runs only inside the winning host after acquiring its singleton lease
        # and binding its socket, inside the active asyncio event loop.
        _write_meta(sock, {
            "scope": args.scope,
            "pid": os.getpid(),
            "owner_pid": args.owner_pid,
            "idle_timeout": args.idle_timeout,
            "max_lifetime": args.max_lifetime,
            "started_at": time.time(),
            "socket": str(sock),
        })
        if args.owner_pid and args.owner_pid > 0:
            loop = asyncio.get_running_loop()
            grace = server._close_grace + server.pool.close_budget() + 5.0
            ev, _ = _install_owner_watchdog(
                args.owner_pid,
                lambda: loop.call_soon_threadsafe(server.stop),
                grace=grace,
            )
            watch_stop.append(ev)

    def _on_closed() -> None:
        # Owned connections, pool sessions, transports, and endpoint handles are
        # already closed here. Arm a short daemon exit backstop so a cancelled
        # to_thread() HTTP worker cannot hang asyncio.run() executor shutdown.
        with contextlib.suppress(OSError):
            meta = _read_meta(sock)
            if meta.get("pid") == os.getpid():
                _meta_path(sock).unlink(missing_ok=True)
        timer = threading.Timer(5.0, lambda: os._exit(0))
        timer.daemon = True
        timer.start()
        exit_timers.append(timer)

    server = Server(
        sock,
        idle_timeout=args.idle_timeout,
        lease_service="agent-mcp-warm",
        publish_control=False,
        close_grace=5.0,
        max_lifetime=args.max_lifetime,
        on_ready=_on_ready,
        on_closed=_on_closed,
        context_cwd=context_cwd,
        version=__version__,
    )
    try:
        asyncio.run(server.serve_forever())
    except KeyboardInterrupt:
        pass
    finally:
        for timer in exit_timers:
            timer.cancel()
        for ev in watch_stop:
            ev.set()
    return 0


def _abs_bridge_ref(bridge_ref: str) -> str:
    try:
        p = Path(bridge_ref)
        if p.exists():
            return str(p.resolve())
    except OSError:
        pass
    return bridge_ref


def warm_requested(args: argparse.Namespace) -> bool:
    return bool(
        getattr(args, "warm", False)
        or getattr(args, "warm_scope", None)
        or _env_truthy("AGENT_MCP_CALL_WARM")
    )


def resolve_socket_for_cli(args: argparse.Namespace) -> tuple[Path | None, bool]:
    """Return ``(socket_path, skip_admission)`` for ``call`` / ``tools``.

    When ``--warm`` / ``--warm-scope`` is requested and scoped host startup
    fails, returns ``(None, False)`` (cold fallback) rather than routing an
    isolated scope into the unscoped global ``serve`` daemon.
    """
    if getattr(args, "no_serve", False):
        return None, False
    if warm_requested(args):
        scope = resolve_warm_scope(getattr(args, "warm_scope", None))
        sock = ensure_warm_host(
            scope,
            idle_timeout=getattr(args, "warm_ttl", None),
            owner_pid=getattr(args, "owner_pid", None),
        )
        return (sock, True) if sock is not None else (None, False)
    global_sock = ipc.serve_socket_if_available()
    return (Path(global_sock), False) if global_sock is not None else (None, False)


def try_serve_call(
    bridge_ref: str,
    tool: str,
    arguments: dict[str, Any],
    *,
    args: argparse.Namespace,
    emit_output: Any,
) -> int | None:
    """Invoke ``tool`` via a scoped warm host or running ``serve`` daemon."""
    from . import incoming
    from .config import ConfigError

    try:
        sock, skip_admission = resolve_socket_for_cli(args)
    except incoming.AdmissionRefused as exc:
        print(f"agent-mcp call: {exc}", file=sys.stderr)
        return 1
    if sock is None:
        return None
    ref = _abs_bridge_ref(bridge_ref)
    try:
        if skip_admission:
            resp = asyncio.run(
                ipc.call_via_socket(sock, ref, tool, arguments, skip_admission=True)
            )
        else:
            resp = asyncio.run(ipc.call_via_socket(sock, ref, tool, arguments))
    except (incoming.AdmissionRefused, incoming.OutcomeUnknown) as exc:
        print(f"agent-mcp call: {exc}", file=sys.stderr)
        return 1
    except (OSError, ConfigError):
        return None
    if not resp.get("ok"):
        print(f"agent-mcp call: {resp.get('error', 'serve error')}", file=sys.stderr)
        return 1
    return int(emit_output(
        resp.get("content") or "", resp.get("structured"), bool(resp.get("isError")), tool=tool,
    ))


def cmd_tools(args: argparse.Namespace) -> int:
    """List or describe visible upstream tools over a warm host or cold session."""
    from . import incoming
    from .client import OneShotSession, UpstreamError, filter_tools
    from .config import ConfigError, load_config

    tools: list[dict[str, Any]] | None = None
    try:
        sock, skip_admission = resolve_socket_for_cli(args)
    except incoming.AdmissionRefused as exc:
        print(f"agent-mcp tools: {exc}", file=sys.stderr)
        return 1
    if sock is not None:
        ref = _abs_bridge_ref(args.bridge)
        try:
            if skip_admission:
                resp = asyncio.run(
                    ipc.list_tools_via_socket(sock, ref, skip_admission=True)
                )
            else:
                resp = asyncio.run(ipc.list_tools_via_socket(sock, ref))
            if isinstance(resp, dict) and resp.get("ok") and isinstance(resp.get("tools"), list):
                tools = resp["tools"]
        except incoming.AdmissionRefused as exc:
            print(f"agent-mcp tools: {exc}", file=sys.stderr)
            return 1
        except (OSError, ConfigError):
            tools = None
    if tools is None:
        try:
            incoming.require_selected()
            cfg = load_config(args.bridge)
        except (ConfigError, incoming.AdmissionRefused) as exc:
            print(f"agent-mcp tools: {exc}", file=sys.stderr)
            return 1

        async def _cold_list() -> list[dict[str, Any]]:
            async with OneShotSession(cfg) as sess:
                return filter_tools(await sess.list_tools(), cfg.tools)

        try:
            tools = asyncio.run(_cold_list())
        except (UpstreamError, incoming.AdmissionRefused) as exc:
            print(f"agent-mcp tools: {exc}", file=sys.stderr)
            return 1

    if args.tool:
        match = next((t for t in tools if t.get("name") == args.tool), None)
        if match is None:
            print(f"agent-mcp tools: tool '{args.tool}' not found in '{args.bridge}'",
                  file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps({"bridge": args.bridge, "tool": match}))
        else:
            print(f"{match.get('name')}: {match.get('description', '').strip()}")
            print(json.dumps(match.get("inputSchema") or {}, indent=2))
        return 0

    if args.json:
        print(json.dumps({"bridge": args.bridge, "tools": tools}))
    else:
        for entry in tools:
            desc = (entry.get("description") or "").splitlines()[0] if entry.get("description") else ""
            print(f"{entry.get('name')}\t{desc}" if desc else str(entry.get("name")))
    return 0


def _collect_warm_entries(scope_filter: str | None = None, *, home: Path | None = None) -> list[dict[str, Any]]:
    root = warm_root(home)
    if not root.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        sock = child / "warm.sock"
        has_handle = _has_warm_handle(sock)
        has_meta = _meta_path(sock).exists()
        if not has_handle and not has_meta:
            continue
        meta = _read_meta(sock)
        scope = str(meta.get("scope") or child.name)
        if scope_filter and scope != scope_filter:
            continue
        state, ping = _probe_warm(sock) if has_handle else ("dead", None)
        entries.append({
            "scope": scope,
            "alive": state == "alive",
            "state": state,
            "pid": (ping or {}).get("pid") or meta.get("pid"),
            "sessions": (ping or {}).get("sessions", 0),
            "idle_timeout": meta.get("idle_timeout"),
            "owner_pid": meta.get("owner_pid"),
            "socket": str(sock),
            "stale": (has_handle or has_meta) and state == "dead",
        })
    return entries


def cmd_warm(args: argparse.Namespace) -> int:
    """Manage scoped CLI warm hosts (``status``, ``stop``, internal ``_host``)."""
    if args.warm_action == "_host":
        return run_warm_host(args)
    if args.warm_action == "status":
        entries = _collect_warm_entries(args.scope)
        if args.json:
            print(json.dumps({"hosts": entries}))
        elif not entries:
            print("No scoped warm MCP hosts found.")
        else:
            for e in entries:
                label = "alive" if e["alive"] else ("stale" if e["stale"] else "unknown")
                print(f"{e['scope']}\t{label}\tpid={e['pid']}\tsessions={e['sessions']}\t{e['socket']}")
        return 0
    if args.warm_action == "stop":
        scope_filter = None if args.all else resolve_warm_scope(args.scope)
        entries = _collect_warm_entries(scope_filter)
        stopped: list[dict[str, Any]] = []
        for e in entries:
            sock = Path(e["socket"])
            was_stopped = _shutdown_warm(sock) if e["alive"] else False
            cleaned = False
            if was_stopped:
                # Let the shutting-down host remove its own handle cleanly.
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    if not _has_warm_handle(sock):
                        cleaned = True
                        break
                    time.sleep(0.05)
                if not cleaned:
                    cleaned = _reap_stale_under_lease(sock)
            elif e["stale"]:
                cleaned = _reap_stale_under_lease(sock)
            failed = not was_stopped and not cleaned
            stopped.append({
                "scope": e["scope"],
                "stopped": was_stopped,
                "cleaned": cleaned,
                "failed": failed,
            })
        any_failed = any(row["failed"] for row in stopped)
        if args.json:
            print(json.dumps({"stopped": stopped}))
        elif not stopped:
            print("No matching warm MCP hosts to stop.")
        else:
            for row in stopped:
                if row["stopped"]:
                    label = "stopped"
                elif row["cleaned"]:
                    label = "cleaned stale"
                else:
                    label = "failed to stop"
                print(f"{label}: {row['scope']}")
        return 1 if any_failed else 0
    return 2


def register_cli(sub: Any, p_call: argparse.ArgumentParser) -> None:
    """Add ``--warm`` flags to ``call`` and register ``tools`` and ``warm`` verbs."""
    for p in (p_call,):
        p.add_argument("--warm", action="store_true",
                       help="auto-ensure and reuse a scoped idle-exiting warm MCP host")
        p.add_argument("--warm-scope",
                       help="isolate the warm host to this scope key "
                            "(default: COPILOT_AGENT_SESSION_ID or 'default')")
        p.add_argument("--warm-ttl", type=float, default=None,
                       help="idle eviction timeout in seconds for a spawned warm host "
                            "(default: 120)")
        p.add_argument("--owner-pid", type=int, default=None,
                       help="optional owning process PID; warm host stops when it exits")

    p_tools = sub.add_parser(
        "tools", help="list or inspect visible tools on a bridge without writing a shim farm",
    )
    p_tools.add_argument("bridge", help="bridge name or path to a config file")
    p_tools.add_argument("--tool", help="show full description and inputSchema for one tool")
    p_tools.add_argument("--json", action="store_true", help="emit JSON on stdout")
    p_tools.add_argument("--warm", action="store_true",
                         help="auto-ensure and reuse a scoped idle-exiting warm MCP host")
    p_tools.add_argument("--warm-scope", help="warm host scope key")
    p_tools.add_argument("--warm-ttl", type=float, default=None,
                         help="idle eviction timeout in seconds for a spawned warm host")
    p_tools.add_argument("--owner-pid", type=int, default=None,
                         help="optional owning process PID for a spawned warm host")
    p_tools.add_argument("--no-serve", action="store_true",
                         help="bypass warm/serve hosts and query cold")
    p_tools.set_defaults(func=cmd_tools)

    p_warm = sub.add_parser("warm", help="inspect or stop scoped CLI warm MCP hosts")
    wsub = p_warm.add_subparsers(dest="warm_action", required=True)

    p_ws = wsub.add_parser("status", help="list scoped warm MCP hosts")
    p_ws.add_argument("--scope", help="filter to one scope key")
    p_ws.add_argument("--json", action="store_true", help="emit JSON on stdout")
    p_ws.set_defaults(func=cmd_warm)

    p_wstop = wsub.add_parser("stop", help="stop one or all scoped warm MCP hosts")
    p_wstop.add_argument("--scope", help="scope key to stop (default: current session scope)")
    p_wstop.add_argument("--all", action="store_true", help="stop every scoped warm host")
    p_wstop.add_argument("--json", action="store_true", help="emit JSON on stdout")
    p_wstop.set_defaults(func=cmd_warm)

    p_wh = wsub.add_parser("_host", help=argparse.SUPPRESS)
    p_wh.add_argument("--socket", required=True)
    p_wh.add_argument("--scope", required=True)
    p_wh.add_argument("--idle-timeout", type=float, default=_DEFAULT_WARM_TTL)
    p_wh.add_argument("--max-lifetime", type=float, default=_DEFAULT_MAX_LIFETIME)
    p_wh.add_argument("--owner-pid", type=int, default=None)
    p_wh.add_argument("--cwd", default=None)
    p_wh.set_defaults(func=cmd_warm)
