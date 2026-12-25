"""Thin per-session forwarder: the light client half of the #744 multiplexer.

Today every MCP session Copilot opens spawns a full ``agent-mcp bridge``
interpreter -- it parses config, builds credential injectors, constructs the
decorator pipeline, and connects the upstream, all per session. Run at 5-10
concurrent worktree sessions with several servers each, that is dozens of heavy
Python interpreters resident at once (the dominant process-count / RAM
multiplier the effort set out to remove).

This module is the replacement child. When a resident ``agent-mcp serve``
session-host is available it **attaches** a full MCP session there (the host owns
the upstream + decorator pipeline; see :mod:`agent_mcp.serve`) and then does
nothing but **pump bytes**: client->server JSON-RPC from its stdin into the
socket, server->client messages from the socket to its stdout. The happy path
imports only the standard library plus the stdlib-only, *asyncio-free*
:mod:`agent_mcp.sockio` -- crucially **not** ``asyncio`` (~7 MiB) nor the eager
package version (~8 MiB, now lazy) -- so the forwarder child is a ~13 MiB
interpreter versus a ~27 MiB ``agent-mcp bridge``. The heavy bridge tree is
imported **lazily, and only on the fallback path**.

The multiplexer is always **optional with a correct inline fallback**: if no host
is advertised, or the attach is refused, or multiplexing is disabled
(``AGENT_MCP_NO_MULTIPLEX`` / ``AGENT_MCP_NO_SERVE``), the forwarder runs the
exact same in-process :class:`~agent_mcp.bridge.Bridge` a plain
``agent-mcp bridge`` would -- so behaviour is identical whether or not a host is
present. Once a session is *attached*, a mid-session host death is **not** retried
as a fresh direct bridge (the MCP session's ``initialize`` + notification stream
can't be replayed); the forwarder exits and the runtime respawns it, which then
takes the fallback or a fresh attach cleanly.
"""

from __future__ import annotations

from agent_procutil.daemon_instances import DaemonInstanceSpec

import os
import sys
from pathlib import Path
from typing import Any

from . import sockio

_FALSEY = {"0", "false", "off", "no", ""}

# How long to wait for a race-spawned serve host's socket to appear before
# giving up and running the session as a direct in-process bridge.
_ENSURE_SERVE_TIMEOUT = 5.0


def _env_disabled(name: str) -> bool:
    """True when ``name`` is set to a truthy (disabling) value."""
    raw = os.environ.get(name)
    return raw is not None and raw.strip().lower() not in _FALSEY


def _multiplex_enabled() -> bool:
    """Whether to attempt the serve-host attach (else always run direct)."""
    return not _env_disabled("AGENT_MCP_NO_MULTIPLEX")


def _ensure_serve_enabled() -> bool:
    """Whether the forwarder may spawn a serve host on demand when none is up.

    Disabled by ``AGENT_MCP_NO_ENSURE_SERVE`` (only attach to an already-running
    host) or by ``AGENT_MCP_NO_SERVE`` (bypass serve entirely).
    """
    return not (_env_disabled("AGENT_MCP_NO_ENSURE_SERVE")
                or os.environ.get("AGENT_MCP_NO_SERVE"))


def _looks_like_path(ref: str) -> bool:
    """Whether a bridge ref denotes a *file path* rather than a bare name.

    Mirrors :func:`agent_mcp.config.resolve_config_path`: a value is a path when
    it carries an explicit extension or contains a path separator. A bare bridge
    name (no separator, no suffix) is NOT a path -- both ends resolve it the same
    way from ``~/.agent-mcp/bridges`` / plugin roots -- so it must pass through
    untouched even if a same-named file happens to exist in the CWD.
    """
    return bool(Path(ref).suffix) or os.sep in ref or "/" in ref


def _abs_bridge_ref(bridge: str) -> str:
    """Resolve a config *file* ref to an absolute path so the host -- whose CWD
    may differ from ours -- loads the same config. A bare bridge *name* passes
    through unchanged (see :func:`_looks_like_path`).
    """
    if _looks_like_path(bridge):
        try:
            p = Path(bridge)
            if p.exists():
                return str(p.resolve())
        except OSError:
            pass
    return str(bridge)


def _serve_handle(socket_path: str | None) -> str:
    """The socket handle both the forwarder and a spawned host agree on.

    Always absolute: the host runs from ``AGENT_MCP_HOME``, not from this
    forwarder's cwd, so a relative ``--socket``/``AGENT_MCP_SERVE_SOCKET`` (or a
    relative ``AGENT_MCP_HOME``) resolved by the host would bind somewhere
    other than the path this forwarder polls.
    """
    raw = socket_path or str(sockio.default_socket_path())
    return sockio.absolute_handle(raw)


def _spawn_serve_host(handle: str) -> None:
    """Spawn a detached ``agent-mcp serve`` host bound to ``handle``.

    Fully detached (its own session/process group, and on Windows broken away
    from any kill-on-close Job around this forwarder) so that it normally
    **outlives** this forwarder and serves later sessions too; the host
    installs no parent-death watchdog, and its single-instance lease collapses
    concurrent spawns from racing forwarders into exactly one live host.
    Survival is conditional on breakaway being permitted: when the
    forwarder's Job forbids breakaway, the host is started *inside* that Job
    instead (``contained_fallback``, logged as a warning and in
    ``serve.log``) and dies when the Job closes, and contained test mode
    (``COPILOT_EXTENSIONS_TEST_CONTAINED=1``) never requests breakaway at
    all. Launched through the shared resident-daemon primitive
    ``agent_procutil.spawn_daemon``: no console
    window, the stable ``AGENT_MCP_HOME`` directory as its cwd (never this
    forwarder's cwd, which may be a worktree that is later removed), and its
    stdout/stderr appended to ``$AGENT_MCP_HOME/serve.log`` rather than
    discarded. Best-effort: a failure to spawn just leaves the caller to fall
    back to a direct bridge.
    """
    from agent_procutil import spawn_daemon, windowless_python, windowless_python_env

    python = sys.executable
    handle = sockio.absolute_handle(handle)
    cmd = [windowless_python(python), "-m", "agent_mcp", "serve", "--socket", handle]
    home = sockio.default_home_dir().resolve()
    home.mkdir(parents=True, exist_ok=True)
    env_overrides = sockio.daemon_env_overrides(home)
    env_overrides.update(windowless_python_env(python))
    from .path_env import _trusted_fallback_path, sanitize_inherited_path

    clean_path = sanitize_inherited_path(os.environ.get("PATH"), workspace_roots=(Path.cwd(),))
    env_overrides["PATH"] = clean_path if clean_path else _trusted_fallback_path()
    # contained_fallback: before adopting spawn_daemon this host always ran
    # inside the forwarder's Job; if that Job forbids breakaway, a host with
    # the forwarder's lifetime still beats losing the multiplexer entirely.
    # That host does NOT outlive the Job; spawn_daemon logs the fallback.
    spawn_daemon(cmd, cwd=home, log_path=home / "serve.log",
                 instance=DaemonInstanceSpec(
                     "agent-mcp", Path(handle).parent, Path(__file__).resolve(),
                 ),
                 env_overrides=env_overrides,
                 contained_fallback=True, display="agent_mcp serve")


def _ensure_serve(socket_path: str | None) -> Path | str | None:
    """Return a live serve handle, spawning a host on demand; ``None`` on failure.

    Idempotent under concurrency: if a host is already advertised it is returned
    immediately; otherwise a detached host is spawned and we wait (bounded) for
    its socket to appear. Racing forwarders may each spawn -- the host lease
    guarantees only one wins and all of them converge on its socket.
    """
    import time

    # Path resolution here (and in the spawn's environment) can fail on a
    # symlink loop with RuntimeError rather than OSError; any such failure
    # must still fall back to the direct bridge rather than abort forwarding.
    try:
        handle = _serve_handle(socket_path)
    except (OSError, RuntimeError, ValueError):
        return None
    existing = sockio.serve_socket_if_available(handle)
    if existing is not None:
        return existing
    from . import incoming
    if incoming.launch_generation() is not None:
        try:
            incoming.ensure_current(handle)
            return handle
        except OSError:
            return None
    try:
        _spawn_serve_host(handle)
    except (OSError, RuntimeError, ValueError):
        return None
    deadline = time.monotonic() + _ENSURE_SERVE_TIMEOUT
    while time.monotonic() < deadline:
        sock = sockio.serve_socket_if_available(handle)
        if sock is not None:
            return sock
        time.sleep(0.05)
    return None


def run(bridge: str, socket_path: str | None = None) -> int:
    """Forward one session through a resident serve host, or fall back to direct.

    Returns a process exit code. The direct fallback is taken (with the heavy
    bridge tree imported lazily) whenever multiplexing is disabled, no host can
    be reached or spawned, or a live host refuses the attach.
    """
    if not _multiplex_enabled():
        return _run_direct(bridge)
    conn = _attach_or_spawn(bridge, socket_path)
    if conn is None:
        return _run_direct(bridge)
    sockio.pump(conn)
    return 0


def _attach_or_spawn(bridge: str, socket_path: str | None) -> Any:
    """Return a live attached socket, resurrecting a dead host; ``None`` to fall back.

    The order of events:

    1. If a host handle is advertised, try to attach. A successful attach returns
       the live socket.
    2. If that attach fails because the host is **unreachable** -- a crashed host
       left a stale handle behind -- reclaim the orphaned handle and fall through
       to spawn a fresh host, instead of degrading to the in-process path forever. If a *live* host merely **refuses** the attach, return ``None`` so
       the caller falls back without disturbing it.
    3. Spawn (or converge on a racing spawn of) a resident host and attach to it.
       Any failure here yields ``None`` -> direct fallback.
    """
    bref = _abs_bridge_ref(bridge)
    from . import incoming
    handle: Path | str | None = sockio.serve_socket_if_available(socket_path)
    if handle is not None:
        try:
            return incoming.attach(handle, bref)  # type: ignore[no-untyped-call]
        except sockio.HostUnreachableError:
            # The advertised host is gone but left its handle behind; reclaim it
            # so _ensure_serve spawns a fresh host below.
            sockio.discard_stale_handle(str(handle))
        except OSError:
            # A live host refused this attach -> fall back, do not respawn.
            return None
    if not _ensure_serve_enabled():
        return None
    handle = _ensure_serve(socket_path)
    if handle is None:
        return None
    try:
        return incoming.attach(handle, bref)  # type: ignore[no-untyped-call]
    except OSError:
        return None


def _run_direct(bridge: str) -> int:
    """The inline fallback: run the full in-process bridge (lazy heavy import)."""
    import asyncio
    from . import incoming

    try:
        incoming.require_selected()  # type: ignore[no-untyped-call]
    except incoming.AdmissionRefused as exc:
        print(f"agent-mcp: direct execution refused: {exc}", file=sys.stderr)
        return 1

    from .bridge import Bridge
    from .config import ConfigError, load_config

    try:
        cfg = load_config(bridge)
    except ConfigError as exc:
        print(f"agent-mcp: {exc}", file=sys.stderr)
        return 1
    return asyncio.run(Bridge(cfg).run())
