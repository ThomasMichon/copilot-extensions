"""Server/entry commands for ``agent-bridge`` CLI."""

from __future__ import annotations

from agent_procutil.daemon_instances import daemon_entrypoint

import argparse
import json
import importlib
import logging
import os
import socket
import sys
import urllib.error
from typing import TYPE_CHECKING, Any, Callable, Protocol, TypeVar, cast

_CallableT = TypeVar("_CallableT", bound=Callable[..., Any])


def __getattr__(name: str) -> Any:
    if name not in ("uvicorn", "asyncio"):
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return globals().setdefault(name, importlib.import_module(name))


class _DaemonDecorator(Protocol):
    def __call__(self, function: _CallableT, /) -> _CallableT: ...

if TYPE_CHECKING:
    daemon_entrypoint = cast(Callable[..., _DaemonDecorator], daemon_entrypoint)


def _core() -> Any:
    from . import __main__ as core

    return core


def _cmd_acp_connect(args: argparse.Namespace) -> None:
    from .acp_connect import cmd_acp_connect

    cmd_acp_connect(args)


def _cmd_elevated(args: argparse.Namespace) -> None:
    from . import elevated

    action = getattr(args, "elevated_action", None) or "status"
    if action == "start":
        try:
            tok = elevated.ensure_running()
        except Exception as exc:
            print(f"Failed to start elevated sub-daemon: {exc}")
            sys.exit(1)
        port = elevated.discovered_port()
        print(f"Elevated sub-daemon up on 127.0.0.1:{port}")
        print(f"Token:  configured in {elevated.elevated_dir() / 'auth.yaml'}" if tok else "Token:  missing")
        print(f"ACP WS: ws://127.0.0.1:{port}/acp/<agent>")
    elif action == "stop":
        elevated.stop(deregister=bool(getattr(args, "deregister", False)))
        if getattr(args, "deregister", False):
            print("Elevated sub-daemon stopped and task deregistered")
        else:
            print("Elevated sub-daemon stopped (task kept for headless restart)")
    else:
        print(json.dumps(elevated.status(), indent=2))


def _cmd_session_host_agent(args: argparse.Namespace) -> None:
    from .session_host.agent_runner import run_agent_session_host
    try:
        (globals().get("asyncio") or importlib.import_module("asyncio")).run(
            run_agent_session_host(
                args.agent,
                port=args.port,
                state_file=args.state_file,
                cwd=args.cwd,
            )
        )
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print(f"Far-side runner failed for agent '{args.agent}': {exc}")
        sys.exit(1)


def _dynamic_bind_requested(cfg_port: int, explicit_port: bool) -> bool:
    env = os.environ.get("AGENT_BRIDGE_DYNAMIC_PORT", "").strip().lower()
    if env in ("0", "false", "no", "off"):
        return False
    if env in ("1", "true", "yes", "on"):
        return True
    return not (explicit_port or cfg_port > 0)


def _bind_listen_socket(host: str, port: int) -> socket.socket:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    family, socktype, proto, _canon, sockaddr = infos[0]
    sock = socket.socket(family, socktype, proto)
    try:
        if sys.platform == "win32":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(sockaddr)
        sock.listen(socket.SOMAXCONN)
    except OSError:
        sock.close()
        raise
    return sock


def _held_daemon_lease(lock_dir: Any, *, own_lock_name: str) -> str | None:
    """Name another daemon lease in *lock_dir* that a live process holds.

    The singleton is port-scoped, so owning this start's lease does not rule
    out an incumbent on a different (explicit) port. Each existing lease file
    is probed read-only (see :func:`_lease_is_held`), never rewriting its
    recorded owner pid.
    """
    from pathlib import Path

    root = Path(lock_dir)
    candidates = [root / "agent-bridge.lock", *sorted(root.glob("agent-bridge.*.lock"))]
    for path in candidates:
        if path.name != own_lock_name and _lease_is_held(path):
            return path.name
    return None


# Must match single_instance_lease's Windows lock byte (disjoint from the pid record).
_WIN_LEASE_LOCK_OFFSET = 1 << 30


def _lease_is_held(path: Any) -> bool:
    """True when a live process holds the lease lock on *path*.

    Opens the existing regular file read-only (no create, no symlink follow)
    and tries the same non-blocking exclusive lock the lease uses, releasing
    it immediately; the file's contents are never written.
    """
    import stat as _stat

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return False
    try:
        opened = os.fstat(fd)
        current = os.lstat(str(path))
        if not _stat.S_ISREG(current.st_mode) or not os.path.samestat(opened, current):
            return False
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, _WIN_LEASE_LOCK_OFFSET, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError:
                return True
            os.lseek(fd, _WIN_LEASE_LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            return False
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except OSError:
        return False
    finally:
        os.close(fd)


def _cmd_source_start(_args: argparse.Namespace) -> None:
    from .source_start import start_installed_slot_exit_code

    if rc := start_installed_slot_exit_code():
        raise SystemExit(rc)


@daemon_entrypoint("agent-bridge", source=__file__, purpose="production")
def _cmd_start(
    args: argparse.Namespace, *,
    required_runtime_environment: tuple[str, ...] | None = None,
) -> None:
    from .diagnostic_logs import close_file_logging, configure_file_logging

    handler = None

    def initialize_logging() -> None:
        nonlocal handler
        try:
            handler = configure_file_logging()
        except Exception:
            try:
                print("agent-bridge: application diagnostics unavailable; startup continues", file=sys.stderr)
            except Exception:
                pass
    try:
        _run_start(
            args, required_runtime_environment=required_runtime_environment,
            logging_initializer=initialize_logging,
        )
    finally:
        from . import telemetry

        telemetry.close_configured_retained_sink()
        if handler is not None:
            try:
                close_file_logging(handler)
            except Exception:
                pass  # diagnostic cleanup must not replace the primary outcome


def _run_start(
    args: argparse.Namespace, *,
    required_runtime_environment: tuple[str, ...] | None = None,
    logging_initializer: Callable[[], None] | None = None,
) -> None:
    from .app import create_app
    from .config import (
        config_dir,
        load_config,
        load_or_create_auth_token,
        migrate_config,
        write_default_config,
    )
    from .models import default_port
    from .singleton import AlreadyRunningError, SingleInstance
    from .watchdog import (
        _WINDOWS_INTERVAL,
        _WINDOWS_SERVING_GRACE,
        arm_serving_watchdog,
    )
    from agent_remote_driver.winjob import setup_kill_on_close_job

    core = _core()
    launch_id = getattr(args, "serving_launch_id", None)
    passive = bool(getattr(args, "passive", False))
    if launch_id and not passive:
        raise ValueError("a serving launch identity requires passive startup")
    cfg = load_config()
    source = getattr(args, "source_worktree", None)
    source_root = None
    if source:
        from pathlib import Path
        from .execution_identity import source_repository

        source_path = Path(source).expanduser()
        if not source_path.is_absolute():
            raise ValueError(f"Captured source worktree must be absolute: {source!r}")
        source_root = source_repository(source_path)
        if source_root is None:
            raise ValueError(
                f"Captured source repository {str(source_path)!r} is unavailable; rebind before starting"
            )
    cfg = migrate_config(cfg)
    if source_root is not None:
        cfg._source_worktree = source_root
    runtime_origins = None
    if required_runtime_environment is not None:
        from .launch_runtime import record_launch_origins

        runtime_origins = record_launch_origins(
            cfg, required_environment=required_runtime_environment,
        )
    write_default_config(cfg)
    if launch_id:
        from .serving_reconcile import existing_auth_token

        token = existing_auth_token(config_dir())
    else:
        token = load_or_create_auth_token()

    try:
        neutral = config_dir()
        neutral.mkdir(parents=True, exist_ok=True)
        os.chdir(neutral)
    except OSError:
        pass
    logging.getLogger("agent-bridge").info("Daemon working directory: %s", os.getcwd())
    setup_kill_on_close_job()

    explicit_port = bool(args.port)
    if args.port:
        cfg.port = args.port
    if args.bind:
        cfg.bind = args.bind
    idle = getattr(args, "idle_shutdown", None)
    if idle is not None:
        cfg.idle_shutdown_seconds = idle

    stale_forward: dict[str, Any] | None = None
    reason = ""
    if passive:
        cfg.enable_credential_relay = False
    elif core._active_endpoint_is_forward():
        from .routing_state import (
            FORWARD_LIVE, FORWARD_PENDING, active_route, assess_forwarded_route,
            set_aside_stale_forward,
        )

        forward = active_route(core._INSTALL_DIR)
        state, reason = assess_forwarded_route(core._INSTALL_DIR, forward)
        if state == FORWARD_LIVE:
            message = (
                "[agent-bridge] SKIP: this machine reaches a host bridge through "
                "a forward (active.json); not publishing or starting a local daemon "
                "over it."
            )
            print(message)
            logging.getLogger("agent-bridge").info(message)
            return
        if state == FORWARD_PENDING or forward is None:
            message = (
                "[agent-bridge] WAIT: active.json names a forwarded host bridge "
                f"that is not answering yet ({reason}); exiting non-zero so the "
                "supervisor retries."
            )
            print(message, file=sys.stderr)
            logging.getLogger("agent-bridge").warning(message)
            sys.exit(1)
        stale_forward = forward

    singleton = SingleInstance(config_dir(), port=cfg.port)
    try:
        singleton.acquire()
    except AlreadyRunningError as exc:
        holder = f" (pid {exc.holder_pid})" if exc.holder_pid else ""
        if stale_forward is not None:
            # The stale forward stays in place: removing it here would leave
            # the running daemon's (possibly dynamic) port unpublished while
            # this start reported success.
            message = (
                "[agent-bridge] WAIT: active.json names a forwarded host bridge "
                f"that is not live, but another daemon is already running{holder}; "
                "not reclaiming the route, exiting non-zero so the supervisor retries."
            )
            print(message, file=sys.stderr)
            logging.getLogger("agent-bridge").warning(message)
            sys.exit(1)
        print(
            f"[agent-bridge] Another daemon is already running{holder} for "
            f"{config_dir()} port {cfg.port} -- not starting a duplicate.",
            file=sys.stderr,
        )
        logging.getLogger("agent-bridge").info("Singleton guard: %s -- exiting", exc)
        return

    if stale_forward is not None:
        incumbent = _held_daemon_lease(
            config_dir(), own_lock_name=f"agent-bridge.{cfg.port}.lock",
        )
        if incumbent is not None:
            singleton.release()
            message = (
                "[agent-bridge] WAIT: active.json names a forwarded host bridge "
                f"that is not live, but another daemon holds {incumbent}; not "
                "reclaiming the route, exiting non-zero so the supervisor retries."
            )
            print(message, file=sys.stderr)
            logging.getLogger("agent-bridge").warning(message)
            sys.exit(1)
        if not set_aside_stale_forward(core._INSTALL_DIR, stale_forward):
            singleton.release()
            message = (
                "[agent-bridge] WAIT: the stale forwarded route in active.json "
                "changed while being reclaimed; exiting non-zero so the "
                "supervisor retries."
            )
            print(message, file=sys.stderr)
            logging.getLogger("agent-bridge").warning(message)
            sys.exit(1)
        message = (
            "[agent-bridge] RECLAIM: active.json named a forwarded host bridge "
            f"that is not live ({reason}); moved it aside to "
            "active.json.stale-forward and starting a local daemon."
        )
        print(message, file=sys.stderr)
        logging.getLogger("agent-bridge").warning(message)

    app = create_app(config=cfg, token=token)
    if runtime_origins is not None:
        app.state.runtime_origins = runtime_origins
    app.state.single_instance = singleton
    app.state.background_readiness = True
    app.state.publish_on_ready = not passive
    from . import __version__
    from .source_build import is_source_build_version

    app.state.independent_runtime_start = not passive and is_source_build_version(__version__)
    # Explicit passive marker (distinct from publish_on_ready, which a
    # create_app()-only caller -- every non-CLI test harness -- never sets
    # at all; defaulting *that* absence to "treat as passive" broke the
    # startup reattach scan for every such test, PR #4543 review). Absent
    # (False) means "run the normal startup reattach scan" -- the safe
    # default for anything that isn't this CLI's own --passive cutover spawn.
    app.state.passive = passive
    if launch_id:
        from .serving_candidate import record_worker

        record_worker(config_dir(), launch_id)

    dynamic_port = _dynamic_bind_requested(cfg.port, explicit_port)
    requested_port = 0 if dynamic_port else (cfg.port if cfg.port > 0 else default_port())
    try:
        listen_sock = _bind_listen_socket(cfg.bind, requested_port)
    except OSError as exc:
        singleton.release()
        logging.getLogger("agent-bridge").error(
            "failed to reserve serving port %s:%s: %s",
            cfg.bind,
            requested_port or "dynamic",
            exc,
        )
        raise
    bound_port = listen_sock.getsockname()[1]
    app.state.bound_port = bound_port

    print(f"[agent-bridge] Starting on {cfg.bind}:{bound_port}")
    print("[agent-bridge] Auth token: configured")
    print(f"[agent-bridge] DB: {cfg.db_path}")
    if cfg.idle_shutdown_seconds and cfg.idle_shutdown_seconds > 0:
        print(f"[agent-bridge] Idle shutdown after {cfg.idle_shutdown_seconds}s")

    # Access lines go to the unrotated stdout capture (#8377) and grow without bound; debug only.
    access_log = str(cfg.log_level).lower() == "debug"
    config_kwargs: dict[str, Any] = {
        "log_level": cfg.log_level, "ws": "wsproto", "access_log": access_log,
    }
    if sys.platform == "win32":
        from .windows_proactor import resilient_loop_factory

        config_kwargs["loop"] = resilient_loop_factory
    uv_mod = globals().get("uvicorn") or importlib.import_module("uvicorn")
    config = uv_mod.Config(app, **config_kwargs)
    # Uvicorn's dictConfig closes existing handlers, so adopt the bounded
    # application writer only after that real configuration boundary.
    if logging_initializer is not None:
        logging_initializer()
    server = uv_mod.Server(config)
    app.state.uvicorn_server = server

    watchdog_kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        watchdog_kwargs = {
            "interval": _WINDOWS_INTERVAL,
            "serving_grace": _WINDOWS_SERVING_GRACE,
            "on_dead": lambda reason: core._watchdog_dead(
                reason,
                active_port=(bound_port if core._active_endpoint_port() == bound_port else None),
            ),
        }
    import threading

    server_stopped = threading.Event()
    arm_serving_watchdog(
        server,
        bind=cfg.bind,
        port=bound_port,
        is_stopped=server_stopped.is_set,
        **watchdog_kwargs,
    )
    try:
        server.run(sockets=[listen_sock])
    except SystemExit:
        if getattr(app.state, "forwarded_skip", None):
            return
        raise
    finally:
        server_stopped.set()
        singleton.release()
        listen_sock.close()


def _cmd_status(args: argparse.Namespace) -> None:
    core = _core()
    recovery_operation = getattr(args, "recovery_operation", None)
    if recovery_operation is not None:
        if not getattr(args, "session_id", None) or not getattr(args, "json", False):
            print("[FAIL] --recovery-operation requires an exact session ID and --json", file=sys.stderr)
            raise SystemExit(2)
        core._json_out(core._get_client(ensure=False).inspect_retained_recovery(
            args.session_id, recovery_operation,
        ))
        return
    if getattr(args, "worktree_writer", False) and (
        not getattr(args, "session_id", None) or not getattr(args, "full", False)
    ):
        print("[FAIL] status --worktree-writer requires a session ID and --full", file=sys.stderr)
        sys.exit(2)
    if getattr(args, "session_id", None):
        core._cmd_session_status(args)
        return
    if getattr(args, "full", False):
        print("[FAIL] status --full requires a session ID", file=sys.stderr)
        sys.exit(2)
    from .daemon_skew import print_status_health, status_health_probe

    with status_health_probe():
        client = core._get_client(ensure=not getattr(args, "_service_status_probe", False))
    try:
        info = client.health()
        base = getattr(client, "_base", "")
        if getattr(args, "json", False):
            core._json_out(info)
            return
        forwarded = bool(base) and getattr(client, "_forwarded_endpoint", None) == base.rstrip("/")
        print_status_health(info, base=base, forwarded=forwarded)
    except SystemExit:
        raise
    except Exception as exc:
        base = getattr(client, "_base", "")
        detail = f": {exc}" if (getattr(args, "json", False) or not base) else ""
        print(f"[FAIL] agent-bridge is not responding{f' at {base}' if base else ''}{detail}", file=sys.stderr)
        sys.exit(1)


def _cmd_installer_readiness(_args: argparse.Namespace | None) -> None:
    from .installer_readiness import emit, evaluate

    core = _core()
    exit_code = emit(evaluate(core._service_is_running()))
    if exit_code:
        sys.exit(exit_code)


def _cmd_session_status(args: argparse.Namespace) -> None:
    from .client import BridgeClientError

    core = _core()
    client = core._get_client()
    sid = args.session_id
    try:
        if getattr(args, "full", False):
            if getattr(args, "worktree_writer", False):
                core._json_out(client.get_session(sid, worktree_writer=True))
            else:
                core._json_out(client.get_session(sid))
            return
        st = client.get_session_status(sid, caller_id=core._caller_id_for(args))
    except BridgeClientError as exc:
        if exc.status == 404 and getattr(args, "json", False) and getattr(args, "full", False):
            core._json_out({
                "outcome": "refused_unavailable", "reason": "native_session_unavailable",
                "target": sid,
            })
            sys.exit(1)
        if exc.status == 404:
            print(f"[FAIL] Session {sid} not found", file=sys.stderr)
        else:
            print(f"[FAIL] {exc.detail}", file=sys.stderr)
        sys.exit(1)

    if getattr(args, "command", None) == "inspect" and "inspection" not in st:
        st = {**st, "inspection": {
            "contract": "agent-bridge.session-inspection", "version": 1,
            "state": "unsupported", "reason": "serving-daemon-has-no-inspection",
        }}
    if getattr(args, "json", False):
        core._json_out(st)
        return

    print(f"  {sid}  ({st.get('name', '')})  [{st.get('status', '')}]")
    print(f"    Agent:   {st.get('agent_name') or '(none)'}")
    if st.get("usage_model"):
        print(f"    Model:   {st['usage_model']}")
    if st.get("caller_id"):
        print(f"    Caller:  {st['caller_id']}")
    print(f"    Turns:   {st.get('turn_count', 0)}    Updated: {core._short_dt(st.get('updated_at'))}")
    live = core._liveness_line(st)
    if live:
        print(f"    Liveness: {live}")
    pct = st.get("context_pct")
    if pct is not None:
        print(f"    Context: {round(pct)}%")

    head = st.get("head_id", 0)
    acked = st.get("last_acked_id", 0)
    behind = st.get("behind", 0)
    if behind:
        hint = min(behind, 50)
        print(f"    Cursor:  {acked}/{head}  ({behind} new -- `read {sid} --tail {hint}` to view, `read {sid}` to consume)")
    else:
        print(f"    Cursor:  {acked}/{head}  (caught up)")

    active = st.get("active_tool")
    if active:
        elapsed = active.get("elapsed_s")
        el = f" ({round(elapsed)}s)" if elapsed is not None else ""
        print(f"    Running: {active.get('title') or 'tool'}{el}")
        if active.get("command"):
            print(f"             {active['command']}")
    else:
        print("    Running: (idle -- no tool in flight)")

    progress = st.get("progress") or {}
    if progress:
        markers = "  ".join(f"{k}={v}" for k, v in progress.items())
        print(f"    Progress: {markers}")

    pending = st.get("pending_ask_user") or []
    for q in pending:
        msg = (q.get("message") or "").strip().replace("\n", " ")
        if len(msg) > 200:
            msg = msg[:197] + "..."
        print(f"    ASK:     {msg}")
        fields = _ask_user_fields(q.get("requested_schema"))
        if fields:
            print(f"             fields: {fields}")
        tcid = q.get("tool_call_id") or ""
        print(
            f"             answer: `agent-bridge answer {sid} --field <key>=<value> …"
            + (
                f" --request-id {q['request_id']}" if q.get("request_id")
                else (f" (--tool-call-id {tcid})" if len(pending) > 1 else "")
            )
            + "`"
        )

    k = getattr(args, "steps", 0) or 0
    if k > 0 and head:
        events = client.read_range(sid, start=max(1, head - k + 1), end=head)
        out = core._make_renderer(args).render_events(events)
        if out and out.strip():
            print("    Recent:")
            for line in out.rstrip().splitlines():
                print(f"      {line}")


def _ask_user_fields(schema: Any) -> str:
    try:
        props = (schema or {}).get("properties") or {}
        required = set((schema or {}).get("required") or [])
    except Exception:
        return ""
    parts: list[str] = []
    for key, spec in props.items():
        spec = spec if isinstance(spec, dict) else {}
        typ = spec.get("type", "string")
        star = "*" if key in required else ""
        choices = spec.get("enum")
        if not choices and isinstance(spec.get("items"), dict):
            choices = spec["items"].get("enum")
        if choices:
            parts.append(f"{key}{star}={'|'.join(str(c) for c in choices)}")
        else:
            parts.append(f"{key}{star}({typ})")
    return "  ".join(parts)


def _cmd_version(args: argparse.Namespace) -> None:
    from . import __version__

    if getattr(args, "contracts_json", False):
        from .resume_cli_contract import cli_contracts

        print(json.dumps(cli_contracts(), indent=2))
        return
    print(f"agent-bridge {__version__}")


def _cmd_carrier(args: argparse.Namespace) -> None:
    if not args.stdio:
        raise SystemExit("carrier currently requires --stdio")
    from .carrier import cmd_carrier_stdio

    try:
        cmd_carrier_stdio()
    except KeyboardInterrupt:
        pass


def _cmd_remote(args: argparse.Namespace) -> None:
    import time

    from .client import BridgeClientError, BridgeConnectionError

    core = _core()
    client = core._get_client()
    try:
        if args.remote_action == "status":
            result = client.get_remote_session_status(
                args.host, args.session_id, caller_id=args.caller_id
            )
            if getattr(args, "json", False):
                core._json_out(result)
            else:
                print(
                    f"{result.get('session_id', args.session_id)} "
                    f"[{result.get('status', 'unknown')}] "
                    f"cursor={result.get('last_acked_id', 0)}/{result.get('head_id', 0)}"
                )
            return
        if args.remote_action == "live-session":
            result = client.resolve_remote_live_session(args.host, args.session_id)
            if getattr(args, "json", False):
                core._json_out(result)
            else:
                print(f"{result.get('session_id', args.session_id)} [{result.get('status', 'unknown')}]")
            return
        if args.remote_action != "events":
            raise SystemExit("remote requires status, live-session, or events")

        after = args.after
        continuity_id = args.continuity_id
        backoff = 0.25
        while True:
            stream = None
            try:
                stream = client.stream_remote_events(
                    args.host,
                    args.session_id,
                    caller_id=args.caller_id,
                    after=after,
                    continuity_id=continuity_id,
                )
                continuity_id = continuity_id or getattr(stream, "headers", {}).get(
                    "X-Agent-Bridge-Continuity"
                )
                for event in stream:
                    event_name = str(event.get("event") or "")
                    if event_name in {"_heartbeat", "tool_progress"}:
                        continue
                    if event_name == "bridge_control":
                        core._json_out({"control": event.get("data") or {}})
                        raise SystemExit(2)
                    event_id = int(event.get("id") or 0)
                    event_continuity = event.get("continuity_id")
                    if isinstance(event_continuity, str):
                        continuity_id = event_continuity
                    if getattr(args, "json", False):
                        core._json_out(event)
                    else:
                        print(
                            f"{event_id} {event_name} "
                            f"{json.dumps(event.get('data') or {}, separators=(',', ':'))}"
                        )
                    sys.stdout.flush()
                    if event_id:
                        if not continuity_id:
                            core._json_out(
                                {
                                    "control": {
                                        "code": "cursor_invalidated",
                                        "message": "event continuity is unavailable",
                                        "action": "full_reconcile",
                                    }
                                }
                            )
                            raise SystemExit(2)
                        try:
                            after = client.ack_remote_cursor(
                                args.host,
                                args.session_id,
                                event_id,
                                caller_id=args.caller_id,
                                continuity_id=continuity_id,
                            )
                        except (BridgeConnectionError, OSError, urllib.error.URLError):
                            after = None
                            raise
                        except BridgeClientError as exc:
                            if exc.status == 409:
                                control = (
                                    exc.detail
                                    if isinstance(exc.detail, dict)
                                    else {
                                        "code": "cursor_invalidated",
                                        "message": str(exc.detail),
                                        "action": "full_reconcile",
                                    }
                                )
                                core._json_out({"control": control})
                                raise SystemExit(2) from exc
                            if exc.status not in {503, 504}:
                                raise
                            after = None
                            raise BridgeConnectionError(
                                "remote acknowledgement outcome is ambiguous"
                            ) from exc
                        backoff = 0.25
            except BridgeClientError as exc:
                if exc.status == 409:
                    control = (
                        exc.detail
                        if isinstance(exc.detail, dict)
                        else {
                            "code": "cursor_invalidated",
                            "message": str(exc.detail),
                            "action": "full_reconcile",
                        }
                    )
                    core._json_out({"control": control})
                    raise SystemExit(2) from exc
                if exc.status not in {503, 504}:
                    raise
            except BrokenPipeError:
                raise
            except (BridgeConnectionError, OSError, urllib.error.URLError):
                pass
            finally:
                if stream is not None:
                    stream.close()
            client.refresh_endpoint()
            time.sleep(backoff)
            backoff = min(backoff * 2, 5.0)
    except BridgeClientError as exc:
        detail = exc.detail
        if isinstance(detail, dict):
            core._json_out({"error": detail})
        else:
            print(f"[FAIL] {detail}", file=sys.stderr)
        raise SystemExit(1) from exc


def _cmd_token(args: argparse.Namespace) -> None:
    from .config import config_dir, load_or_create_auth_token

    core = _core()
    token = load_or_create_auth_token()
    if getattr(args, "verbose", False):
        port = core._service_port()
        print(f"Token:     {token}")
        print(f"Source:    {config_dir() / 'auth.yaml'}")
        print(f"Status UX: http://127.0.0.1:{port}/ui")
        print(f"ACP WS:    ws://127.0.0.1:{port}/acp/<agent>")
        print("Header:    Authorization: ******")
    else:
        print(token)


def _cmd_ui(args: argparse.Namespace) -> None:
    """Open the built-in status/observe UI, signed in (``--print-url``: print the link).

    Starts the daemon if needed, then mints a one-time login code (single use,
    60 s) and puts only that in the URL fragment; the page trades it for the
    bearer token. The token itself never enters a URL -- browsers record
    visited URLs, fragment included, in history, which may sync.
    """
    import webbrowser

    core = _core()
    client = core._get_client()
    base = f"http://127.0.0.1:{core._service_port()}/ui"
    try:
        code = (client._request("POST", "/api/v1/ui/login-codes") or {}).get("code")
    except Exception:  # an older daemon: fall back to pasting the token once
        code = None
    url = f"{base}#code={code}" if code else base
    hint = "" if code else " -- paste the output of `agent-bridge token` into the page once"
    if getattr(args, "print_url", False):
        print(url + ("   (one-time link, valid 60s)" if code else hint))
        return
    if webbrowser.open(url):
        print(f"Opened {base}{' (signed in)' if code else hint}.")
    else:
        print(f"Could not open a browser; visit {url}{hint}")


def register_service_start_commands(sub: argparse._SubParsersAction[Any]) -> None:
    from .diagnostic_logs import register_log_commands
    from .federation_hub_cli import register_hub_command

    register_log_commands(sub)
    register_hub_command(sub)
    core = _core()

    sub.add_parser("__source-start", help=argparse.SUPPRESS).set_defaults(func=_cmd_source_start)

    start_p = sub.add_parser("start", help="Start the agent-bridge server")
    start_p.add_argument("--port", type=int, help="Port to listen on")
    start_p.add_argument("--bind", type=str, help="Address to bind to")
    start_p.add_argument(
        "--idle-shutdown",
        type=int,
        default=None,
        metavar="SECONDS",
        help="Exit after this many seconds with no active sessions (0 = never). Used by the elevated sub-daemon.",
    )
    start_p.add_argument(
        "--passive",
        action="store_true",
        help="Start as a passive cutover instance: do NOT self-publish the routing table (the deploy orchestrator flips it after a health check) and do NOT bind the credential relay (the active daemon owns it until cutover completes).",
    )
    start_p.add_argument("--serving-launch-id", help=argparse.SUPPRESS)
    start_p.add_argument("--source-worktree", help=argparse.SUPPRESS)
    start_p.set_defaults(func=_cmd_start)

    acp_connect_p = sub.add_parser(
        "acp-connect",
        help="Relay stdio <-> a remote bridge's ACP-over-WebSocket endpoint",
    )
    _uh = "ws(s):// URL, e.g. "
    _uh += "ws://127.0.0.1:9281/acp/<agent>"  # marketplace-isolation: allow doc-example
    acp_connect_p.add_argument("url", help=_uh)
    acp_connect_p.add_argument("--token", default=None, help="****** (default: this machine's bridge token)")
    acp_connect_p.add_argument("--no-token", action="store_true", help="Connect without a bearer token")
    acp_connect_p.add_argument(
        "--stdio",
        action="store_true",
        help="Bridge over stdin/stdout (default; accepted for symmetry with 'copilot --acp --stdio')",
    )
    acp_connect_p.set_defaults(func=_cmd_acp_connect)

    sha_p = sub.add_parser(
        "session-host-agent",
        help="Resolve an agent locally and run it inside a Session Host (far-side runner for elevation / ssh / CodeSpace)",
    )
    sha_p.add_argument("agent", help="Agent name to resolve and host")
    sha_p.add_argument("--port", type=int, default=0, help="Loopback port to serve on (0 = auto)")
    sha_p.add_argument("--state-file", default=None, help="Path to write the pid/child_pid/port state JSON")
    sha_p.add_argument("--cwd", default=None, help="Override the resolved working directory")
    sha_p.set_defaults(func=_cmd_session_host_agent)

    elev_p = sub.add_parser("elevated", help="Manage the elevated sub-daemon (Windows)")
    elev_sub = elev_p.add_subparsers(dest="elevated_action")
    elev_sub.add_parser("start", help="Start the elevated sub-daemon (one UAC on first use, then headless)")
    elev_stop = elev_sub.add_parser("stop", help="Stop the elevated sub-daemon (headless; keeps the task)")
    elev_stop.add_argument("--deregister", action="store_true", help="Also delete the scheduled task (one UAC) -- full teardown")
    elev_sub.add_parser("status", help="Show elevated sub-daemon status")
    elev_p.set_defaults(func=_cmd_elevated)

    status_p = sub.add_parser(
        "status", aliases=["inspect"],
        help="Check if agent-bridge is running, or show a session's read-only status"
    )
    status_p.add_argument(
        "session_id",
        nargs="?",
        help="Session ID -- show that dispatch's compact status (state, in-flight tool + elapsed, cursor lag) instead of service health",
    )
    status_p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    status_p.add_argument(
        "--full",
        action="store_true",
        help="Emit the exact session's full SessionInfo as JSON instead of compact status",
    )
    status_p.add_argument(
        "--worktree-writer",
        action="store_true",
        help="With an exact session ID and --full, requalify its original keyed-creation writer",
    )
    status_p.add_argument("--recovery-operation", metavar="ID", help="Read one original retained recovery without replay; requires exact session and --json")
    status_p.add_argument(
        "--steps",
        type=int,
        default=0,
        metavar="K",
        help="Also show the last K collapsed steps (cursor-neutral; default 0)",
    )
    core._add_stream_args(status_p)
    status_p.set_defaults(func=_cmd_status)

    readiness_p = sub.add_parser(
        "installer-readiness",
        help="Emit the plugin-owned installer/readiness contract state as JSON",
    )
    readiness_p.set_defaults(func=_cmd_installer_readiness)

    ver_p = sub.add_parser("version", help="Print version")
    ver_p.add_argument("--contracts-json", action="store_true", help="Emit this executing CLI's local contract support as JSON; no daemon request")
    ver_p.set_defaults(func=_cmd_version)

    carrier_p = sub.add_parser("carrier", help="Run the framed remote Agent Bridge carrier endpoint")
    carrier_p.add_argument("--stdio", action="store_true", help="Serve the carrier protocol on stdin/stdout")
    carrier_p.set_defaults(func=_cmd_carrier)

    remote_p = sub.add_parser("remote", help="Proxy exact remote Bridge reads and event subscriptions")
    remote_sub = remote_p.add_subparsers(dest="remote_action")
    remote_status_p = remote_sub.add_parser("status", help="Read one exact remote session status")
    remote_status_p.add_argument("host", help="Topology machine key or SSH alias")
    remote_status_p.add_argument("session_id", help="Exact hosting-Bridge session id")
    remote_status_p.add_argument("--caller-id", required=True, help="Stable identity unique to this event consumer")
    remote_status_p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output in JSON format")
    remote_status_p.set_defaults(func=_cmd_remote)
    remote_live_p = remote_sub.add_parser("live-session", help="Resolve one exact represented session on the hosting Bridge")
    remote_live_p.add_argument("host", help="Topology machine key or SSH alias")
    remote_live_p.add_argument("session_id", help="Exact live session id")
    remote_live_p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output in JSON format")
    remote_live_p.set_defaults(func=_cmd_remote)
    remote_events_p = remote_sub.add_parser("events", help="Subscribe to exact durable remote session events")
    remote_events_p.add_argument("host", help="Topology machine key or SSH alias")
    remote_events_p.add_argument("session_id", help="Exact hosting-Bridge session id")
    remote_events_p.add_argument("--caller-id", required=True, help="Stable identity unique to this event consumer")
    remote_events_p.add_argument("--after", type=int, default=None, help="Expected durable caller cursor (must match the hosting Bridge)")
    remote_events_p.add_argument("--continuity-id", default=None, help="Expected event-log continuity returned by a prior subscription")
    remote_events_p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output in JSON format")
    remote_events_p.set_defaults(func=_cmd_remote)

    token_p = sub.add_parser(
        "token",
        help="Print the bearer token for external ACP clients (acp-ui, /ui)",
    )
    token_p.add_argument("-v", "--verbose", action="store_true", help="Also print the token source path and connect URLs")
    token_p.set_defaults(func=_cmd_token)
    ui_p = sub.add_parser("ui", help="Open the built-in status/observe UI (live sessions: watch their activity and message them) in a browser")
    ui_p.add_argument("--print-url", dest="print_url", action="store_true", help="Print a one-time signed-in UI link instead of opening a browser (the token itself is never printed)")
    ui_p.set_defaults(func=_cmd_ui)
