"""Coordinator/service CLI commands extracted from ``__main__.py``.

This is the per-host coordinator command family: serve/cutover/deploy,
federation, and read-only coordinator introspection surfaces. ``__main__.py``
re-exports every moved symbol for backward compatibility, and this module
routes monkeypatch-sensitive cross-calls back through the live
``agent_dispatch.__main__`` module when tests patch that surface.
"""

from __future__ import annotations

from agent_procutil.daemon_instances import daemon_entrypoint

import argparse
import json as _json
import math
import os
import socket as _socket
import sys
import time
import urllib.request as _urllib
from pathlib import Path
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TypeVar, cast

if TYPE_CHECKING:
    from zdd.conditional import ConditionalCutover

from . import __version__
from . import config as _config
from .client import DispatchClient
from .config import has_live_local_coordinator
from .control_authority import ControlAuthority
from .loop_commands import _resolve_cli_module


def _proxy(name: str) -> Callable[..., Any]:
    """Delegate to ``agent_dispatch.__main__.<name>`` via ``_resolve_cli_module``."""

    def _fn(*args: Any, **kwargs: Any) -> Any:
        return getattr(_resolve_cli_module(required=name), name)(*args, **kwargs)

    return _fn


_emit = cast(Callable[..., int], _proxy("_emit"))
_ORIGINAL_CLIENT_TOKEN = _config.client_token
_ORIGINAL_CONFIG_CLASS = _config.Config
_T = TypeVar("_T")


def _live_local_coordinator(**kwargs: Any) -> bool:
    """Honor ``agent_dispatch.__main__.has_live_local_coordinator`` monkeypatches."""

    cli = _resolve_cli_module()
    probe = getattr(cli, "has_live_local_coordinator", has_live_local_coordinator)
    return bool(probe(**kwargs))


def _core_helper(name: str, local: _T) -> _T:
    """Prefer a monkeypatched ``agent_dispatch.__main__`` helper when present."""

    candidate = getattr(_resolve_cli_module(), name, None)
    if callable(candidate) and candidate is not local:
        return cast(_T, candidate)
    return local


def _client_token_value() -> str | None:
    """Honor both config-level and ``__main__``-level client-token patches."""

    cli = _resolve_cli_module()
    provider = getattr(cli, "client_token", None)
    if (
        callable(provider)
        and provider is not _ORIGINAL_CLIENT_TOKEN
        and provider is not _config.client_token
    ):
        return cast(str | None, provider())
    return _config.client_token()


def _control_authority_from_env() -> ControlAuthority:
    """Configured control authority, resolved on demand (never at startup)."""
    return ControlAuthority.from_env()


def _config_class() -> type[_config.Config]:
    """Honor an explicit ``agent_dispatch.__main__.Config`` compatibility patch."""

    cli = _resolve_cli_module()
    candidate = getattr(cli, "Config", None)
    if (
        callable(candidate)
        and candidate is not _ORIGINAL_CONFIG_CLASS
        and candidate is not _config.Config
    ):
        return cast(type[_config.Config], candidate)
    return _config.Config


def _federation_rendezvous(args: argparse.Namespace) -> Any:
    """Resolve the rendezvous a federation command targets: an explicit ``--url``,
    else the hosted (shared) coordinator. Errors loudly when neither exists."""
    from .federation_runner import build_rendezvous, hosted_rendezvous

    url = getattr(args, "url", None)
    if url:
        return build_rendezvous(url, token=getattr(args, "token", None) or _client_token_value())
    rv = hosted_rendezvous()
    if rv is None:
        print(
            "no hosted coordinator configured -- set AGENT_DISPATCH_SHARED_URL (the "
            "hosted-coordinator endpoint) or pass --url",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return rv


def _cmd_federation_run(args: argparse.Namespace) -> int:
    from .federation_runner import FederationRunner

    rendezvous = _core_helper("_federation_rendezvous", _federation_rendezvous)
    role = args.role or _config.federation_role() or "peer"
    instance = args.instance or _config.federation_instance()
    if not instance:
        print(
            "no instance id -- pass --instance or set AGENT_DISPATCH_FEDERATION_INSTANCE",
            file=sys.stderr,
        )
        return 2
    rv = rendezvous(args)
    runner = FederationRunner(rv, instance, role=role, machine=instance, lease_ttl=args.lease_ttl)
    if args.once:
        return _emit(runner.tick())
    interval = args.interval if args.interval is not None else _config.federation_interval()
    try:
        runner.run(interval=interval)
    except KeyboardInterrupt:
        pass
    finally:
        runner.resign()
    return 0


def _cmd_federation_status(args: argparse.Namespace) -> int:
    """Discovered coordinator + peers, plus a ``self`` role/instance/gate_state
    section (see :func:`agent_dispatch.federation_runner.satellite_self_status`)."""
    from .federation_runner import satellite_self_status

    rendezvous = _core_helper("_federation_rendezvous", _federation_rendezvous)
    rv = rendezvous(args)
    role = getattr(args, "role", None) or _config.federation_role()
    instance = getattr(args, "instance", None) or _config.federation_instance()
    self_info = satellite_self_status(role, instance)
    return _emit(
        {"coordinator": rv.discover_coordinator(), "peers": rv.discover_peers(), "self": self_info}
    )


def _cmd_installer_readiness(args: argparse.Namespace) -> int:
    from .installer_readiness import emit, evaluate

    def probe() -> dict[str, Any]:
        with _resolve_cli_module()._client(args, ensure=False) as client:
            return cast(dict[str, Any], client.health())

    return emit(evaluate(probe))


def _cmd_health(args: argparse.Namespace) -> int:
    return _emit(_resolve_cli_module()._client(args, ensure=False).health())


def _cmd_control_readiness(args: argparse.Namespace) -> int:
    """Explicit, read-only, redacted control-authority readiness probe."""
    from .client_authority import client_authority
    from .control_readiness import (
        CONTROL_READINESS_PATH,
        _auth_headers,
        _result,
        emit,
        evaluate_control_readiness,
        resolve_control_source,
    )

    cli = _resolve_cli_module()
    authority = client_authority(args)
    explicit_url = getattr(args, "url", None)
    explicit_token = getattr(args, "token", None)
    shared_flag = bool(getattr(args, "shared", False))
    use_shared_control = False

    if explicit_url:
        url = str(explicit_url)
        data_token = explicit_token or _config.client_token()
        use_shared_control = shared_flag or authority == "central"
    elif authority == "local":
        url = _config.client_url(local=True)
        data_token = explicit_token or _config.client_token()
    elif authority == "central" or shared_flag:
        surl = _config.shared_url()
        use_shared_control = True
        if not surl:
            probe = resolve_control_source(args, shared=True)
            return emit(
                _result(
                    probe,
                    ready=False,
                    authorized=False,
                    server_control_configured=None,
                    status="coordinator_unreachable",
                    retryable=False,
                    diagnostic="no shared coordinator URL configured",
                )
            )
        url = surl
        # Control-only central probes do not require an ordinary shared data
        # bearer because GET /control-readiness accepts the control bearer alone.
        data_token = explicit_token or _config.shared_token()
    else:
        surl = _config.shared_url()
        if surl and not _config.primary_responsive(_live_local_coordinator):
            url = surl
            data_token = explicit_token or _config.shared_token()
            use_shared_control = True
        else:
            url = _config.client_url()
            data_token = explicit_token or _config.client_token()

    probe = resolve_control_source(args, shared=use_shared_control)
    if data_token and not (
        data_token.isascii() and "\r" not in data_token and "\n" not in data_token
    ):
        data_token = None
    with cli.DispatchClient(url, token=data_token, control_token=None) as client:
        def request_probe(control_token: str | None) -> Any:
            headers = _auth_headers(control_token) if control_token is not None else None
            return client._http.get(CONTROL_READINESS_PATH, headers=headers)

        result = evaluate_control_readiness(
            probe,
            request_probe=request_probe,
            has_data_token=bool(data_token),
        )
    return emit(result)


def _cmd_print_endpoint(args: argparse.Namespace) -> int:
    """Print this machine's local coordinator base URL (``http://host:port``).

    A peer resolves this over SSH (``ssh <alias> agent-dispatch print-endpoint``)
    to discover the dynamic loopback port to port-forward to for SSH failover.
    Local-only: it reports *this* host's coordinator, never a failover target.
    """
    print(_resolve_cli_module().client_url())
    return 0


@daemon_entrypoint("agent-dispatch-coordinator", source=__file__, purpose="production")
def _cmd_serve(args: argparse.Namespace) -> int:
    from .logging_setup import configure_coordinator_logging
    from .server import CoordinatorAlreadyLiveError, serve

    # This daemon normally runs headless (pythonw.exe, no console) -- without
    # this, every log.info/log.warning/log.exception call across the package
    # is silently dropped. See logging_setup's module docstring
    # (copilot-extensions#4978).
    configure_coordinator_logging()

    passive = bool(getattr(args, "passive", False))
    force = bool(getattr(args, "force", False))
    base = _config.load_config()
    effective_token = args.token or base.token
    if not passive and not force and _live_local_coordinator(token=effective_token):
        print(
            "agent-dispatch: a coordinator is already live and answering on this "
            "host; refusing to start a second one non-passively (it would seize "
            "the active route without draining the running one -- see "
            "ThomasMichon/copilot-extensions#3066). Use `agent-dispatch deploy` "
            "for a graceful, zero-downtime cutover onto new code, or pass "
            "--force if you intend a deliberate, unmanaged manual restart.",
            file=sys.stderr,
        )
        return 2
    _reroot_serve_cwd()
    cfg = _config_class()(
        host=_resolve_serve_host(args, base),
        port=args.port or base.port,
        db_path=args.db or base.db_path,
        token=effective_token,
        control_token=getattr(args, "control_token", None) or _control_authority_from_env(),
        sweep_interval=base.sweep_interval,
        orphan_grace=base.orphan_grace,
        handoff_fallback_enabled=base.handoff_fallback_enabled,
        handoff_fallback_grace=base.handoff_fallback_grace,
        pool_publication_enabled=base.pool_publication_enabled,
        relationship_admission=base.relationship_admission,
        relationship_authority=base.relationship_authority,
    )
    try:
        serve(cfg, passive=passive, force=force)
    except CoordinatorAlreadyLiveError as exc:
        if force:
            print(
                f"agent-dispatch: {exc} (ThomasMichon/copilot-extensions#3066). "
                "--force does not bypass this lock -- retry once the other "
                "process finishes, or terminate it if it's genuinely wedged.",
                file=sys.stderr,
            )
        else:
            print(
                f"agent-dispatch: {exc} (ThomasMichon/copilot-extensions#3066). Use "
                "`agent-dispatch deploy` for a graceful, zero-downtime cutover onto "
                "new code, or pass --force if you intend a deliberate, unmanaged "
                "manual restart.",
                file=sys.stderr,
            )
        return 2
    return 0


def _reroot_serve_cwd() -> None:
    # The coordinator must not keep the plugin payload as cwd (#621); on Windows
    # the process cwd locks that directory and blocks payload replacement.
    try:
        from .runtime_version import install_dir

        target = install_dir()
    except Exception as exc:
        print(
            f"agent-dispatch: warning: could not resolve runtime cwd; using home: {exc}",
            file=sys.stderr,
        )
        from pathlib import Path

        target = Path.home()
    try:
        target.mkdir(parents=True, exist_ok=True)
        os.chdir(target)
    except Exception as exc:
        print(
            f"agent-dispatch: warning: could not switch runtime cwd to {target}: {exc}",
            file=sys.stderr,
        )


def _reap_superseded_coordinators(result: Any) -> None:
    try:
        from zdd.routing import read_table

        from .reap import reap_superseded_coordinators

        new_port = getattr(result, "new_port", None)
        table = read_table(_config.routing_dir()) or {}
        active = table.get("active") if isinstance(table, dict) else None
        keep = {os.getpid()}
        if (
            isinstance(active, dict)
            and new_port
            and active.get("port") == new_port
            and active.get("pid")
        ):
            keep.add(int(active["pid"]))
            from .cutover_process import is_windows, verified_pair

            if is_windows():
                keep.update(verified_pair(int(active["pid"]), active.get("process_start_time")))
        else:
            result.steps.append(
                "reap skipped: could not confirm the promoted coordinator "
                "against the routing table"
            )
            return
        reap = reap_superseded_coordinators(keep_pids=keep)
        if reap.reaped:
            result.steps.append(
                f"reaped {len(reap.reaped)} superseded coordinator(s): {reap.reaped}"
            )
        for err in reap.errors:
            result.steps.append(f"reap: {err}")
    except Exception as exc:  # best-effort: reap must never fail a cutover
        try:
            result.steps.append(f"reap skipped: {exc}")
        except Exception:
            pass


def _reap_abandoned_passive_impl(
    record: dict[str, Any] | None, *, grace_seconds: float | None = None,
) -> dict[str, Any]:
    """Retire a passive daemon stranded by an abandoned cutover (#5195)."""
    from .reap import reap_abandoned_passive_backstop

    return reap_abandoned_passive_backstop(
        _config.routing_dir(), record=record, grace_seconds=grace_seconds,
    )


def _reap_abandoned_passive(
    record: dict[str, Any] | None, *, grace_seconds: float | None = None,
) -> dict[str, Any]:
    return _reap_abandoned_passive_impl(record, grace_seconds=grace_seconds)


def _add_cutover_flags(p: argparse.ArgumentParser) -> None:
    """Flags shared by the ``deploy`` and ``_cutover`` subparsers."""
    p.add_argument(
        "--health-timeout",
        type=float,
        default=60.0,
        help="seconds to wait for the new coordinator's /health to "
        "report ready before rolling back",
    )
    p.add_argument(
        "--drain-timeout",
        type=float,
        default=300.0,
        help="seconds to wait for the old coordinator's in-flight "
        "claim to settle before giving up on a graceful drain",
    )
    p.add_argument(
        "--force", action="store_true", help="flip and retire even if the drain timeout elapses"
    )
    p.add_argument(
        "--recover",
        action="store_true",
        help="only heal a prior aborted cutover left in a drained "
        "state, then exit (does not start a new cutover)",
    )
    p.add_argument("--json", action="store_true", help="emit JSON.")


def _cmd_cutover(
    args: argparse.Namespace, *, conditional: ConditionalCutover | None = None,
    routing_dir: Path | None = None, install_root: Path | None = None,
    source_replacement: bool = False,
    source_environment: dict[str, str] | None = None,
    reconcile_existing: bool = False,
    result_sink: Callable[[dict[str, Any]], None] | None = None,
) -> int:
    """Zero-downtime graceful cutover -- shared by ``deploy`` and ``_cutover``."""
    from zdd import breadcrumb, routing
    from zdd.cutover import CutoverOrchestrator
    from .action_controls import action_decision
    from .install_paths import INSTALL_DIR_ENV, install_dir
    if source_replacement and reconcile_existing:
        raise ValueError("coordinator replacement modes cannot be combined")
    if source_replacement:
        from .source_start import require_selected_source

        require_selected_source()
        if (
            conditional is not None or install_root is not None or routing_dir is not None
            or getattr(args, "force", False) or getattr(args, "recover", False)
        ):
            raise ValueError("Source startup cannot force or redirect replacement")
    if reconcile_existing:
        from .source_start import require_selected_generation

        require_selected_generation()
        if (
            conditional is not None or install_root is not None or routing_dir is not None
            or getattr(args, "force", False) or getattr(args, "recover", False)
            or not isinstance(source_environment, dict) or not callable(result_sink)
            or any(
                not isinstance(key, str) or not isinstance(value, str)
                or key.upper() in {"UPDATE_DRIVER_WITNESS", "AGENT_WORKTREES_INTERNAL_PROJECT_CONTROLLER"}
                for key, value in source_environment.items()
            )
            or type(args.health_timeout) not in (int, float)
            or not math.isfinite(args.health_timeout) or not 0 < args.health_timeout <= 600
        ):
            raise ValueError("serving reconcile cannot force or redirect replacement")

    def refusal(message: str) -> int:
        print(f"[FAIL] {message}", file=sys.stderr)
        if getattr(args, "json", False):
            _emit({
                "ok": False, "error": message, "action": "coordinator-replacement",
                "retryable": True,
            })
        return 3

    if conditional is not None:
        if install_root is None:
            return refusal("conditional cutover requires its captured installation policy root")
        policy_root = install_root
    else:
        if install_root is not None:
            raise ValueError("an explicit installation root requires captured conditional context")
        policy_root = install_dir()

    def admitted() -> bool:
        decision = action_decision("coordinator-replacement", root=policy_root)
        if not decision.inhibited:
            return True
        message = (
            f"coordinator-replacement inhibited: scope={decision.scope} "
            f"source={decision.source} reason={decision.reason or '(none)'}"
            f"{'; ' + decision.error if decision.error else ''}"
        )
        refusal(message)
        return False

    if not admitted():
        return 3

    if conditional is not None:
        from zdd.conditional import run_conditional_cutover

        if routing_dir is None:
            raise ValueError("conditional deployment requires the observed routing directory")
        if getattr(args, "force", False) or getattr(args, "recover", False):
            raise ValueError("conditional deployment cannot force retirement or run legacy recovery")
        result = run_conditional_cutover(
            routing_dir, version=__version__, request=conditional,
            health_timeout=args.health_timeout, drain_timeout=args.drain_timeout,
            lock_timeout=getattr(args, "lock_timeout", None),
        )
        if getattr(args, "json", False):
            _emit(result.to_dict())
        else:
            for step in result.steps:
                print(f"  - {step}", file=sys.stderr)
            if not result.ok:
                print(f"[FAIL] Conditional cutover refused or failed: {result.error}", file=sys.stderr)
        return 0 if result.ok else 1

    cli = _resolve_cli_module()
    core_time = getattr(cli, "time", time)
    reap_abandoned = _core_helper("_reap_abandoned_passive", _reap_abandoned_passive)
    reap_superseded = _core_helper("_reap_superseded_coordinators", _reap_superseded_coordinators)
    # Validate the installed service.env snapshot before publishing it into this
    # process or deriving cutover configuration, so a durable host/port (or
    # control-token) pin set only in service.env -- not in the triggering
    # process's own ambient environment -- is honored for the cutover/health-
    # check bind, not just for the replacement process's own spawn below.
    from .install_paths import coordinator_service_environment
    runtime_root = policy_root
    captured_routing_dir = _config.routing_dir()
    effective_env = dict(os.environ if source_environment is None else source_environment)
    if source_environment is None:
        effective_env = coordinator_service_environment(effective_env, runtime_root)
    proposed_root = effective_env.get(INSTALL_DIR_ENV)
    if proposed_root != os.environ.get(INSTALL_DIR_ENV) and (
        not proposed_root or Path(proposed_root).expanduser() != policy_root
    ):
        return refusal(
            "service.env cannot redirect the selected cutover installation; "
            "select the target installation before retrying"
        )
    context_key = "COPILOT_EXTENSIONS_CONTEXT"
    if effective_env.get(context_key, "").strip() != os.environ.get(context_key, "").strip():
        return refusal("service.env cannot change the selected cutover installation context")
    routing_key = _config.ROUTING_DIR_ENV
    if effective_env.get(routing_key) != os.environ.get(routing_key) and (
        Path(effective_env.get(routing_key) or policy_root).expanduser() != captured_routing_dir
    ):
        return refusal("service.env cannot redirect the selected cutover routing directory")
    effective_env[INSTALL_DIR_ENV] = str(policy_root)
    effective_env[routing_key] = str(captured_routing_dir)
    os.environ.update(effective_env)
    cfg = _config.load_config()
    token = _client_token_value()
    wildcard_v4 = ".".join(("0", "0", "0", "0"))
    host = cfg.host if cfg.host not in (wildcard_v4, "", "::", "[::]") else "127.0.0.1"
    if cfg.host in ("::", "[::]"):
        host = "::1"
    if reconcile_existing:
        from .coordinator_observation import _loopback

        host = _loopback(host)
    routing_bind = "::" if cfg.host == "[::]" else cfg.host
    spawned: dict[int, Any] = {}

    def pick_free_port() -> int:
        family = _socket.AF_INET6 if ":" in host else _socket.AF_INET
        with _socket.socket(family, _socket.SOCK_STREAM) as sock:
            sock.bind((host, 0))
            return int(sock.getsockname()[1])

    def spawn_passive(port: int) -> Any:
        from .procutil import resolve_own_runtime_python, spawn_dispatch_daemon

        # Never bare `_sys.executable`: a self-relaunch site must target the
        # canonically-resolved current-version slot, not whatever interpreter
        # happened to be running this process -- see
        # resolve_own_runtime_python's own docstring for the production
        # incident this exact divergence already caused (a live coordinator
        # parenting a full duplicate tree under the system Python instead of
        # the versioned slot). A detached child inherits whatever its parent
        # resolved, so this divergence compounds down the whole spawn tree.
        python = resolve_own_runtime_python()
        cmd = [
            python,
            "-m",
            "agent_dispatch",
            "serve",
            "--host",
            cfg.host,
            "--port",
            str(port),
            "--passive",
        ]
        # Built from the SAME service.env overlay already captured onto
        # os.environ above -- not a fresh re-read here. Re-reading the file
        # at spawn time (which can happen seconds into a cutover) would risk
        # a TOCTOU split: an operator/installer edit landing between the
        # overlay above (which `cfg`/`token`/health-check config were already
        # derived from) and a second read here could start the replacement
        # on a different token/database than the orchestration around it is
        # using, while the rest of this cutover keeps using the first
        # snapshot.
        child_env = dict(effective_env)
        # AGENT_DISPATCH_PORT must be set *after* the overlay snapshot above:
        # the orchestrator already selected this specific free `port` for the
        # passive process to bind (and passes it explicitly via `--port`
        # above), and a stale port pin captured in that snapshot must never
        # override the fresh selection -- `server._server_bind_port()` reads
        # the env var, not the CLI flag.
        child_env["AGENT_DISPATCH_PORT"] = str(port)
        # Console children: this coordinator keeps shelling out to
        # `agent-worktrees` etc., which must inherit one hidden console rather
        # than each allocating a visible window (see
        # docs/patterns/windows-background-process-launch.md).
        launcher = spawn_dispatch_daemon(
            cmd,
            log_name="logs/coordinator-generation.log",
            env=child_env,
            cwd=Path(os.path.abspath(runtime_root)),
        )
        from .cutover_process import CoordinatorProcess, is_windows

        handle = (
            CoordinatorProcess(launcher, require_same_token=source_replacement or reconcile_existing)
            if is_windows() else launcher
        )
        spawned[port] = handle
        return handle

    def health_check(check_host: str, port: int) -> bool:
        try:
            req = _urllib.Request(f"http://{check_host}:{port}/health")
            if token:
                req.add_header("Authorization", f"Bearer {token}")
            with _urllib.urlopen(req, timeout=2) as resp:  # noqa: S310 -- loopback
                if resp.status != 200:
                    return False
                payload = _json.loads(resp.read().decode("utf-8"))
                if payload.get("status") == "draining":
                    return False
                handle = spawned.get(port)
                accept = getattr(handle, "accept_health", None)
                return bool(accept(payload)) if accept is not None else True
        except Exception:
            return False

    def make_client(base_url: str) -> DispatchClient:
        return DispatchClient(base_url, token=token, timeout=float(args.drain_timeout) + 60.0)

    def liveness_check(check_host: str, port: int) -> bool:
        try:
            req = _urllib.Request(f"http://{check_host}:{port}/health")
            if token:
                req.add_header("Authorization", f"Bearer {token}")
            with _urllib.urlopen(req, timeout=2) as resp:  # noqa: S310 -- loopback
                return bool(resp.status == 200)
        except Exception:
            return False

    from .single_instance import SingleInstance, read_holder_pid

    routing_lock_path = _config.coordinator_start_lock_path(captured_routing_dir)
    routing_lock = SingleInstance(routing_lock_path)
    acquired = routing_lock.acquire()
    wait_budget = min(30.0, args.health_timeout) if reconcile_existing else 30.0
    if not acquired:
        deadline = core_time.monotonic() + wait_budget
        while (remaining := deadline - core_time.monotonic()) > 0:
            core_time.sleep(min(0.5, remaining))
            acquired = routing_lock.acquire()
            if acquired:
                break
    if not acquired:
        holder_pid = read_holder_pid(routing_lock_path)
        holder_note = f" (held by pid {holder_pid})" if holder_pid else ""
        print(
            "agent-dispatch: another process is concurrently starting or "
            f"cutting over a coordinator on this host{holder_note}; refusing "
            f"to race it for the active route after waiting {wait_budget:g}s for it to "
            "finish. Retry once it finishes, or -- if that process is "
            "genuinely wedged, not just slow -- terminate it externally "
            "first.",
            file=sys.stderr,
        )
        return 2
    try:
        if not admitted():
            return 3
        ordinary = not (source_replacement or reconcile_existing)
        admitted_table = None
        if not ordinary:
            from .windows_coordinator_owner import CoordinatorTokenContextError, require_routed_owner

            try:
                admitted_table = require_routed_owner(captured_routing_dir)
            except CoordinatorTokenContextError as token_error:
                return refusal(str(token_error))
        if not getattr(args, "recover", False) and (error := _config.reconcile_route_error(captured_routing_dir, recover_empty=ordinary)):
            return refusal(error)
        if source_replacement or reconcile_existing:
            from .source_start import run_coordinator

            options: dict[str, Any] = (
                {} if admitted_table is None else {"expected_table": admitted_table}
            )
            if reconcile_existing:
                from .coordinator_observation import observe
                from .source_start import require_selected_generation

                expected_table = routing.read_table(captured_routing_dir, strict=True) or {}
                if admitted_table is not None and expected_table != admitted_table:
                    return refusal("coordinator route changed after Windows token admission")
                observe(
                    cfg, captured_routing_dir, run_dir=_config.run_dir(), token=token,
                    environment=effective_env, timeout=args.health_timeout, require_behavior=False,
                )
                if (routing.read_table(captured_routing_dir, strict=True) or {}) != expected_table:
                    raise RuntimeError("coordinator preflight route changed")

                def confirm_inactive(_table: dict[str, Any]) -> bool:
                    return observe(
                        cfg, captured_routing_dir, run_dir=_config.run_dir(), token=token,
                        environment=effective_env, timeout=args.health_timeout, require_behavior=False,
                    ) == {"state": "inactive", "generation": None}

                options = {
                    "verify_selected": require_selected_generation, "start_if_missing": False,
                    "confirm_inactive": confirm_inactive, "expected_table": expected_table,
                }
            run_selected = cast(Callable[..., dict[str, Any]], run_coordinator)
            source_result = run_selected(
                cfg, captured_routing_dir, token=token,
                spawn_passive=spawn_passive, pick_free_port=pick_free_port,
                timeout=args.health_timeout, **options,
            )
            if result_sink is None:
                _emit(source_result)
            else:
                result_sink(source_result)
            if source_result.get("ok") is True:
                return 0
            if (
                source_replacement
                and source_result.get("rolled_back") is True
                and source_result.get("successor_exit_confirmed") is True
            ):
                return 78
            return 1
        _pre_recovery_breadcrumb = breadcrumb.read_breadcrumb(captured_routing_dir)
        recovery = breadcrumb.recover_stale_cutover(
            captured_routing_dir, make_client, health_check=liveness_check
        )
        if recovery.get("refused"):
            reason = breadcrumb.refusal_reason(recovery)
            if getattr(args, "json", False):
                _emit({"ok": False, "error": reason, "recovery": recovery})
            else:
                print(f"[FAIL] {reason}", file=sys.stderr)
            return 1
        passive_reap = reap_abandoned(_pre_recovery_breadcrumb)
        if passive_reap.get("refused"):
            reason = breadcrumb.refusal_reason(passive_reap)
            if getattr(args, "json", False):
                _emit({"ok": False, "error": reason, "passive_reap": passive_reap})
            else:
                print(f"[FAIL] {reason}", file=sys.stderr)
            return 1
        if getattr(args, "recover", False):
            recovery["passive_reap"] = passive_reap
            _emit(recovery)
            return 0
        if recovery.get("recovered"):
            print(f"[>] Recovered a prior aborted cutover: {recovery.get('reason')}", file=sys.stderr)
        if passive_reap.get("reaped"):
            print(
                f"[>] Reaped an abandoned never-promoted passive (pid={passive_reap.get('pid')})",
                file=sys.stderr,
            )

        from .publication_lease import ordinary_coordinated_routing
        orch = CutoverOrchestrator(
            captured_routing_dir, bind=routing_bind, version=__version__,
            spawn_passive=spawn_passive, health_check=health_check,
            make_client=make_client, pick_free_port=pick_free_port,
            routing_mod=ordinary_coordinated_routing(routing, policy_root, __version__),
        )
        result = orch.run(
            health_timeout=args.health_timeout,
            drain_timeout=args.drain_timeout,
            force=args.force,
        )
        if result.ok:
            reap_superseded(result)
    finally:
        routing_lock.release()
    if getattr(args, "json", False):
        _emit(result.to_dict())
    else:
        for step in result.steps:
            print(f"  - {step}", file=sys.stderr)
        if result.ok:
            print(f"Cutover complete: coordinator now on port {result.new_port}.", file=sys.stderr)
        elif result.rolled_back:
            print(f"[WARN] Cutover rolled back: {result.error}", file=sys.stderr)
        else:
            print(f"[FAIL] Cutover failed: {result.error}", file=sys.stderr)
    return 0 if result.ok else 1


def _resolve_serve_host(args: argparse.Namespace, base: _config.Config) -> str:
    """The host the coordinator binds when ``agent-dispatch serve`` runs."""
    if args.host:
        return cast(str, args.host)
    if "AGENT_DISPATCH_HOST" in os.environ:
        return base.host
    if sys.platform == "win32":
        from .netinfo import resolve_bind_host

        return _resolve_bind_host_resilient(resolve_bind_host)
    return base.host


def _resolve_bind_host_resilient(
    resolver: Callable[[], str],
    *,
    retries: int | None = None,
    delay: float | None = None,
    sleep: Callable[[float], None] | None = None,
    log: Callable[[str], None] | None = None,
) -> str:
    """Resolve the Windows bind host, tolerating a logon-before-WSL race (#2889)."""
    if retries is None:
        retries = int(os.environ.get("AGENT_DISPATCH_BIND_RETRIES", "20"))
    if delay is None:
        delay = float(os.environ.get("AGENT_DISPATCH_BIND_RETRY_DELAY", "3"))
    if sleep is None:
        sleep = time.sleep
    if log is None:

        def log(msg: str) -> None:
            print(msg, file=sys.stderr, flush=True)

    retries = max(1, retries)
    last_err: RuntimeError | None = None
    for attempt in range(1, retries + 1):
        try:
            return resolver()
        except RuntimeError as exc:
            last_err = exc
            log(
                "agent-dispatch: bind host not resolvable yet "
                f"(attempt {attempt}/{retries}): {exc}"
            )
            if attempt < retries:
                sleep(delay)
    raise last_err  # type: ignore[misc]


def _cmd_retire_supervisors(args: argparse.Namespace) -> int:
    """Internal Windows installer seam: retire every supervisor generation."""
    from .supervisor_processes import retire_windows_supervisor_generations
    from pathlib import Path
    from .supervisor_lifecycle import Invocation, audit
    invocation = Invocation.create("retirement-cli", "retire")
    audit(Path(args.install_dir), "retire", "windows-generation-inventory",
          invocation=invocation, outcome="begin" if os.name == "nt" else "skipped")
    result = retire_windows_supervisor_generations(args.install_dir)
    if os.name == "nt":
        audit(Path(args.install_dir), "retire", "windows-generation-inventory",
              invocation=invocation, outcome="ok" if result.ok else "fail",
              selected_pids=result.selected, retired_pids=result.retired)
    payload = {
        "ok": result.ok,
        "selected": result.selected,
        "retired": result.retired,
        "errors": result.errors,
    }
    _emit(payload)
    return 0 if result.ok else 1


def register_coordinator_commands(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    p = sub.add_parser("serve", help="run the per-host coordinator")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--db")
    p.add_argument(
        "--passive",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="start even if a coordinator is already live and answering on this "
        "host (bypasses the #3066 guard); the running one is left undrained -- "
        "prefer `agent-dispatch deploy` for a graceful cutover instead",
    )
    p.set_defaults(func=_cmd_serve)

    p = sub.add_parser("_cutover", help=argparse.SUPPRESS)
    _add_cutover_flags(p)
    p.set_defaults(func=_cmd_cutover)

    p = sub.add_parser(
        "deploy",
        help="zero-downtime redeploy to the currently installed code",
        description=(
            "Cut over to the code installed in this interpreter's venv: spawns "
            "a new coordinator on a fresh port, waits for it to report healthy, "
            "flips the routing table so clients follow it, drains the old "
            "coordinator's in-flight claim, then retires it. Run this after "
            "installing new code (e.g. `install.ps1 update` on Windows / "
            "`install.sh update` on POSIX) -- either by hand, "
            "or it is invoked automatically by a running coordinator's own "
            "self-update loop once it notices a newer version has been "
            "published (default-on; opt out with AGENT_DISPATCH_SELF_UPDATE=0)."
        ),
    )
    _add_cutover_flags(p)
    p.set_defaults(func=_cmd_cutover)

    p = sub.add_parser("_retire-supervisors", help=argparse.SUPPRESS)
    p.add_argument("--install-dir", required=True)
    p.set_defaults(func=_cmd_retire_supervisors)

    p = sub.add_parser(
        "federation",
        help="federation runtime: register presence + drive the fenced-epoch "
        "coordinator lease over the rendezvous directory (hosted backend)",
    )
    fed_sub = p.add_subparsers(dest="federation_command", required=True)
    sp = fed_sub.add_parser(
        "run",
        help="run the federation loop (presence + lease) until stopped",
    )
    sp.add_argument(
        "--role",
        choices=sorted(_config.FEDERATION_ROLES),
        help="this node's role (default: AGENT_DISPATCH_FEDERATION_ROLE or peer)",
    )
    sp.add_argument(
        "--instance",
        help="stable directory id (default: AGENT_DISPATCH_FEDERATION_INSTANCE or the machine id)",
    )
    sp.add_argument(
        "--url",
        help="rendezvous coordinator URL (default: the hosted coordinator / "
        "AGENT_DISPATCH_SHARED_URL)",
    )
    sp.add_argument("--token", help="bearer token for --url")
    sp.add_argument(
        "--interval",
        type=float,
        help="seconds between ticks (default: AGENT_DISPATCH_FEDERATION_INTERVAL)",
    )
    sp.add_argument(
        "--lease-ttl",
        type=float,
        dest="lease_ttl",
        help="staleness threshold before a standby fails over (lease-eligible roles)",
    )
    sp.add_argument(
        "--once",
        action="store_true",
        help="run a single tick and exit (print the resulting state)",
    )
    sp.set_defaults(func=_cmd_federation_run)
    sp = fed_sub.add_parser(
        "status", help="coordinator + peers, plus this node's own role/gate state"
    )
    sp.add_argument("--url", help="rendezvous coordinator URL (default: the hosted coordinator)")
    sp.add_argument("--token", help="bearer token for --url")
    sp.add_argument(
        "--role", choices=sorted(_config.FEDERATION_ROLES), help="this node's role, for self.gate_state"
    )
    sp.add_argument("--instance", help="this node's directory id, for self.instance")
    sp.set_defaults(func=_cmd_federation_status)

    p = sub.add_parser("health", help="check coordinator health")
    p.set_defaults(func=_cmd_health)

    p = sub.add_parser(
        "control-readiness",
        help="verify configured control authority against the read-only control probe",
    )
    p.set_defaults(func=_cmd_control_readiness)

    p = sub.add_parser(
        "installer-readiness",
        help="emit the plugin-owned installer/readiness contract state as JSON",
    )
    p.set_defaults(func=_cmd_installer_readiness)

    pe = sub.add_parser(
        "print-endpoint",
        help="print this machine's local coordinator base URL (for SSH-failover peer discovery)",
    )
    pe.set_defaults(func=_cmd_print_endpoint)
