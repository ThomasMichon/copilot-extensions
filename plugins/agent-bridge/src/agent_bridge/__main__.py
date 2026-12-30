"""CLI entry point for agent-bridge.

Server commands:  start, status, version
Client commands:  agents, machines, sessions, session-usage, send, wait, stop, end, resume, handoff-request
Agent mode:       agent (run as ACP agent on stdio)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
from datetime import datetime
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, cast

from agent_procutil import (
    no_window_kwargs as _no_window_kwargs,
    spawn_daemon as _spawn_daemon,
    windowless_daemon_kwargs as _windowless_daemon_kwargs,
)

from .install_paths import (
    effective_config_dir,
    install_dir as _install_dir,
    scheduled_task_name,
    systemd_unit_name,
)

if TYPE_CHECKING:
    from .client import BridgeClient
    from .models import PhasedTimeouts
    from .render import StreamRenderer

no_window_kwargs = _no_window_kwargs
spawn_daemon = _spawn_daemon
windowless_daemon_kwargs = _windowless_daemon_kwargs
install_dir = _install_dir

if __name__ == "__main__":
    sys.modules.setdefault("agent_bridge.__main__", sys.modules[__name__])


def _json_out(data: Any) -> None:
    print(json.dumps(data, indent=2, default=str))


def _exit_bridge_outage(exc: Exception, *, args: argparse.Namespace | None = None) -> None:
    if args is not None:
        from .cli_ensure import current_command_ensured, emit_unavailable, last_client_endpoint

        if current_command_ensured() is False:
            endpoint, forwarded = last_client_endpoint()
            as_json = bool(getattr(args, "json", False)) or (
                getattr(args, "command", None) == "status"
                and bool(getattr(args, "session_id", None))
                and bool(getattr(args, "full", False))
            )
            emit_unavailable(
                exc,
                as_json=as_json,
                out_format=getattr(args, "out_format", None),
                command=getattr(args, "command", None),
                ensured=False,
                endpoint=endpoint,
                forwarded=forwarded,
            )
    print(
        "[RETRY] agent-bridge is unavailable after the restart grace; it may "
        "still be restarting or updating.\n"
        "        This command did not complete. Hosted sessions are preserved "
        "and resumable; re-run it shortly.\n"
        f"        Detail: {exc}",
        file=sys.stderr,
    )
    sys.exit(1)


def _connection_identity(client: BridgeClient, session_id: str) -> dict[str, Any]:
    ident: dict[str, Any] = {"session_id": session_id}
    try:
        s = client.get_session(session_id)
    except Exception:
        return ident
    venue_type = s.get("target_type") or "local"
    host = s.get("target_host") or ""
    ident["agent"] = s.get("agent_name")
    ident["repo"] = s.get("project")
    ident["venue"] = f"{venue_type}:{host}" if host else venue_type
    ident["worktree_id"] = s.get("worktree_id")
    return ident


def _print_connection_identity(ident: dict[str, Any]) -> None:
    parts = [f"session={ident.get('session_id')}"]
    if ident.get("agent"):
        parts.append(f"agent={ident['agent']}")
    if ident.get("repo"):
        parts.append(f"repo={ident['repo']}")
    if ident.get("venue"):
        parts.append(f"venue={ident['venue']}")
    if ident.get("worktree_id"):
        parts.append(f"worktree={ident['worktree_id']}")
    print(f"[i] Connected: {'  '.join(parts)}")


def _table(rows: list[dict[str, Any]], columns: list[tuple[str, str, int]]) -> None:
    if not rows:
        print("(none)")
        return
    widths = []
    for key, hdr, min_w in columns:
        data_w = max((len(str(row.get(key, ""))) for row in rows), default=0)
        widths.append(max(min_w, len(hdr), data_w))
    header = "  ".join(h.ljust(w) for (_, h, _), w in zip(columns, widths))
    print(header)
    print("-" * len(header))
    for row in rows:
        print("  ".join(str(row.get(key, "")).ljust(width) for (key, _, _), width in zip(columns, widths)))


def _short_dt(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso)
        return dt.astimezone().strftime("%H:%M:%S")
    except Exception:
        return str(iso)[:19]


def _age_str(iso: str | None) -> str:
    if not iso:
        return "?"
    try:
        from datetime import timezone as _tz

        dt = datetime.fromisoformat(iso)
        secs = (datetime.now(_tz.utc) - dt.astimezone(_tz.utc)).total_seconds()
    except Exception:
        return "?"
    secs = max(0, int(secs))
    if secs < 90:
        return f"{secs}s"
    if secs < 5400:
        return f"{secs // 60}m"
    return f"{secs // 3600}h{(secs % 3600) // 60}m"


def _liveness_line(s: dict[str, Any]) -> str | None:
    liveness = s.get("liveness")
    if not liveness:
        return None
    out_age = _age_str(s.get("last_output_at"))
    if liveness == "active":
        return f"active - last output {out_age} ago"
    if liveness == "stalled":
        return f"STALLED - no output for {out_age} (channel alive)"
    if liveness == "disconnected":
        return "DISCONNECTED - transport down"
    return cast(str, liveness)


def _get_client(
    *, ensure: bool = True, require_available: bool = False, propagate_errors: bool = False,
) -> BridgeClient:
    import os

    from .cli_ensure import (
        parsed_ensure_override,
        passive_client_policy,
        record_client_endpoint,
        set_command_ensured,
    )
    from .client import BridgeClient, BridgeClientError, BridgeConnectionError

    override = parsed_ensure_override()
    if os.environ.get("AGENT_BRIDGE_NO_ENSURE") == "1" or override is False:
        effective_ensure = False
    else:
        effective_ensure = bool(ensure)
    set_command_ensured(effective_ensure)
    if effective_ensure:
        if (globals().get("_ensure_daemon") or __getattr__("_ensure_daemon"))() is False and require_available:
            raise BridgeConnectionError("Bridge is unavailable before native prompt submission")
    elif ensure and require_available:
        is_running = globals().get("_service_is_running") or __getattr__("_service_is_running")
        if is_running() is False:
            raise BridgeConnectionError("Bridge is unavailable before native prompt submission")
    from .daemon_skew import in_status_health_probe

    if effective_ensure:
        client = BridgeClient.from_config()
    else:
        with passive_client_policy():
            client = BridgeClient.from_config()
    base = getattr(client, "_base", "")
    forwarded = bool(base) and getattr(client, "_forwarded_endpoint", None) == base.rstrip("/")
    record_client_endpoint(base or None, forwarded=forwarded)
    if in_status_health_probe():
        return client
    try:
        client.assert_client_supported()
    except BridgeClientError as exc:
        if propagate_errors:
            raise
        print(f"[FAIL] {exc.detail}", file=sys.stderr)
        sys.exit(3)
    except BridgeConnectionError:
        if require_available or propagate_errors or not effective_ensure:
            raise
    return client


def _add_stream_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--caller",
        metavar="ID",
        help="Caller identity keying the delivery cursor (defaults to the current worktree via `agent-worktrees get worktree-dir`, else a shared per-session cursor)",
    )
    p.add_argument(
        "--expand",
        action="append",
        choices=["thoughts", "tools", "all"],
        help="Expand collapsed content in the feed (repeatable). By default chain-of-thought and tool calls collapse to one-line markers.",
    )
    p.add_argument("--no-color", action="store_true", help="Disable ANSI color/dim in the rendered feed")


_WORKTREES_LOOKUP_TIMEOUT_S = 8.0


def _worktrees_get_probe(
    key: str,
    *,
    timeout: float | None = None,
) -> tuple[str, str | None]:
    """Run ``agent-worktrees get <key>`` distinguishing absent from probe failure."""
    from .startup_observation import current
    observation = current()
    if observation is not None:
        observation.local_phase("caller-discovery")
        observation.check()
    exe = shutil.which("agent-worktrees")  # marketplace-isolation: allow agent-worktrees-management
    if not exe:
        return ("absent", None)
    from .provider_process import run_captured

    effective_timeout = _WORKTREES_LOOKUP_TIMEOUT_S if timeout is None else timeout
    try:
        r = run_captured([exe, "get", key], timeout=effective_timeout)
    except (OSError, subprocess.SubprocessError, TimeoutError, UnicodeError, RuntimeError) as exc:
        logging.getLogger(__name__).warning(
            "Worktree lookup failed (%s): %s", key, type(exc).__name__,
        )
        return ("error", type(exc).__name__)
    if observation is not None:
        observation.received(event="caller-discovery-response")
        observation.check()
    if r.returncode != 0:
        logging.getLogger(__name__).warning(
            "Worktree lookup failed (%s): exit %s", key, r.returncode,
        )
        return ("error", f"exit-{r.returncode}")
    val = (r.stdout or "").strip()
    return ("ok", val) if val else ("absent", None)


_ORIGINAL_WORKTREES_GET_PROBE = _worktrees_get_probe


def _worktrees_get(key: str) -> str | None:
    status, val = _worktrees_get_probe(key)
    return val if status == "ok" else None


_ORIGINAL_WORKTREES_GET = _worktrees_get


_PROJECT_OVERRIDE: str | None = None
_PROJECT_ROUTED = False


def _set_project_override(project: str | None) -> None:
    global _PROJECT_OVERRIDE
    _PROJECT_OVERRIDE = project.strip() if project and project.strip() else None


_PROJECT_CONSUMING_VERBS = frozenset({
    "agents", "agent-show", "create", "machines", "send", "list", "show",
    "observe-session", "session-observation-history", "observe-owner", "potential-targets",
})


def _guard_project_scope(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    global _PROJECT_ROUTED
    routed = os.environ.pop("AGENT_WORKTREES_PROJECT_ROUTED", None) == "1"
    _PROJECT_ROUTED = routed
    if getattr(args, "project", None) is None or routed:
        return
    command = getattr(args, "command", None)
    if command in _PROJECT_CONSUMING_VERBS:
        return
    if command in {"read", "wait"}:
        from .bridge_observation_cli import selected

        if selected(args):
            return
    if command == "resume":
        from .bridge_resume_cli import selected as resume_selected

        try:
            if resume_selected(args):
                return
        except argparse.ArgumentTypeError as error:
            parser.error(str(error))
    if command == "stop":
        from .bridge_stop_cli import selected as stop_selected

        try:
            if stop_selected(args):
                return
        except argparse.ArgumentTypeError as error:
            parser.error(str(error))
    if command == "end":
        from .bridge_end_cli import selected as end_selected

        try:
            if end_selected(args):
                return
        except argparse.ArgumentTypeError as error:
            parser.error(str(error))
    parser.error(
        f"--project {args.project!r} is not meaningful for '{command or '(no command)'}': "
        f"it scopes only the project-addressed verbs ({'/'.join(sorted(_PROJECT_CONSUMING_VERBS))}). Remove --project, or use one of those verbs."
    )


def _get_caller_id() -> str | None:
    return _worktrees_get("worktree-dir")


def _get_caller_session_id() -> str | None:
    from .caller_session import caller_session_id_from_env

    return caller_session_id_from_env()


def _verify_caller_custody() -> str | None:
    from .caller_project import CallerProjectContextError, owning_project
    from .send_outcome import SendRefused, current_send_target

    try:
        return owning_project()
    except CallerProjectContextError as exc:
        send_target = current_send_target()
        if send_target is not None and exc.reason == "custody_lookup_timeout":
            raise SendRefused(
                "refused_unavailable",
                reason=exc.reason,
                error=str(exc),
                retryable=True,
                target=send_target or None,
            ) from exc
        print(f"[FAIL] {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


def _sender_repo() -> str | None:
    if _PROJECT_OVERRIDE:
        return _PROJECT_OVERRIDE
    project = _verify_caller_custody()
    if project:
        return project
    return _worktrees_get("project")


_UNSET_CALLER = object()


def _caller_id_for(args: argparse.Namespace) -> str | None:
    pinned = getattr(args, "_pinned_caller_id", _UNSET_CALLER)
    if pinned is not _UNSET_CALLER:
        return cast(str | None, pinned)
    explicit = getattr(args, "caller", None)
    if explicit:
        return cast(str, explicit)
    return _get_caller_id()


def _phased_timeouts() -> PhasedTimeouts:
    from .models import PhasedTimeouts

    try:
        from .config import load_config

        return load_config().timeouts
    except Exception:
        return PhasedTimeouts()


def _startup_request_timeout(*, resume: bool = False, fresh_fallback: bool = False) -> float:
    from .startup_observation import current
    observation = current()
    if observation is not None:
        if observation.clock.ready:
            return observation.clock.policy.communication
        observation.check()
        return observation.clock.process_remaining()
    from .session_manager import _MAX_RESUME_ROUNDS

    timeouts = _phased_timeouts()
    one_round = max(timeouts.codespace_boot, timeouts.ssh_connect, timeouts.session_host_ready) + timeouts.session_start + timeouts.session_new + 30.0
    rounds = _MAX_RESUME_ROUNDS if resume else 1
    if fresh_fallback:
        rounds += 1
    return one_round * rounds


def _make_renderer(args: argparse.Namespace) -> StreamRenderer:
    from .render import StreamRenderer

    expand = set(getattr(args, "expand", None) or [])
    color = sys.stdout.isatty() and not getattr(args, "no_color", False)
    return StreamRenderer(
        expand_thoughts=("thoughts" in expand or "all" in expand),
        expand_tools=("tools" in expand or "all" in expand),
        color=color,
    )


_INSTALL_DIR = os.fspath(effective_config_dir())
_PID_FILE = os.path.join(_INSTALL_DIR, "agent-bridge.pid")
_WIN_TASK_NAME = scheduled_task_name()
_SYSTEMD_UNIT = systemd_unit_name()
_SERVICE_START_TIMEOUT_S = 120
_SERVICE_LAUNCH_GRACE_S = 15
_ENSURE_BACKOFF_S = 30.0
_ENSURE_LOCK = os.path.join(_INSTALL_DIR, ".ensure.lock")
_ENSURE_MARKER = os.path.join(_INSTALL_DIR, ".ensure-attempt")
_PROGRESS_INTERVAL = 20.0
_RECONNECT_BACKOFF = 1.0
_STREAM_404_GRACE_S = 30.0
from .send_outcome import SEND_BUSY_EXIT as _SEND_BUSY_EXIT  # noqa: E402, F401
from .send_outcome import SEND_UNAVAILABLE_EXIT as _SEND_UNAVAILABLE_EXIT  # noqa: E402, F401
_REUSABLE_SESSION_STATES = ("created", "starting", "running", "idle", "stopped")
_COMING_UP_STATES = ("created", "starting")
_COMING_UP_SETTLE_TIMEOUT = 180.0
_COMING_UP_POLL_INTERVAL = 2.0


_LAZY_SUBMODULES: dict[str, tuple[str, str | None]] = {
    "_peer_launch": ("_peer_launch", None),
    "_kill_pid": ("service_process_cli", "_kill_pid"),
    **{name: ("config_cli", name) for name in (
        "_cmd_config_adopt", "_cmd_config_migrate", "_cmd_config_remove",
        "_cmd_config_show", "_cmd_config_validate", "_cmd_doctor",
        "_print_registry_findings", "register_config_commands",
    )},
    **{name: ("inventory_cli", name) for name in (
        "_cmd_agent_show", "_cmd_agents", "_cmd_live_sessions", "_cmd_machines",
        "_launch_cli_mode_session", "_listing_project", "_live_session_summary_line",
        "_report_topology_errors", "register_inventory_commands",
    )},
    **{name: ("service_process_cli", name) for name in (
        "_acquire_ensure_lock", "_cmd_service", "_daemon_launch_argv", "_ensure_daemon",
        "_ensure_retired_daemon_exited", "_force_kill_agent_bridge_tree",
        "_launch_bridge_daemon", "_pid_from_lock", "_pid_is_agent_bridge",
        "_pid_on_port", "_print_reconcile_status", "_reap_abandoned_passive",
        "_reconcile_service_marker", "_release_ensure_lock", "_service_start",
        "_service_stop", "_spawn_detached_argv", "_spawn_detached_daemon",
        "_spawn_watchdog_replacement", "_systemd_available", "_wait_for_ensure_owner",
        "_watchdog_dead", "_win_task_exists", "register_service_control_commands",
    )},
    **{name: ("service_process_state", name) for name in (
        "_active_endpoint", "_active_endpoint_is_forward", "_active_endpoint_port",
        "_active_route", "_configured_port", "_listening_ports_for_pid",
        "_matching_routed_version", "_read_pid_file", "_reconcile_live_dynamic_daemon",
        "_same_endpoint", "_service_health_on_port", "_service_is_running",
        "_service_pid", "_service_port", "_service_process_is_live",
        "_undrain_service_at", "_wait_for_service_start",
    )},
    **{name: ("service_start_cli", name) for name in (
        "_ask_user_fields", "_bind_listen_socket", "_cmd_acp_connect", "_cmd_carrier",
        "_cmd_elevated", "_cmd_installer_readiness", "_cmd_remote",
        "_cmd_session_host_agent", "_cmd_session_status", "_cmd_start", "_cmd_status",
        "_cmd_token", "_cmd_version", "_dynamic_bind_requested",
        "register_service_start_commands",
    )},
    **{name: ("session_lifecycle_cli", name) for name in (
        "_agent_bridge_owner_root", "_agent_worktrees_launch_prefix", "_cmd_agent",
        "_cmd_answer", "_cmd_end", "_cmd_handoff", "_cmd_handoff_check",
        "_cmd_handoff_request", "_cmd_resume", "_cmd_stop",
        "register_session_lifecycle_commands",
    )},
    **{name: ("session_maintenance_cli", name) for name in (
        "_cmd_drain", "_cmd_gc", "_cmd_peek", "_cmd_session_usage", "_cmd_sessions",
        "_cmd_undrain", "_peek_iso", "register_session_maintenance_commands",
    )},
    **{name: ("session_start_cli", name) for name in (
        "_await_coming_up_settled", "_conflict_session_id", "_find_caller_session",
        "_render_head_guard_refusal", "_report_unavailable_read_target",
        "_resolve_read_target", "_resolve_read_worktree_session", "_reuse_existing",
        "_session_failure_detail", "_session_status_name", "_start_agent_session",
        "_wait_for_idle", "_wait_for_worktree_read_target",
    )},
    **{name: ("session_streaming_cli", name) for name in (
        "_cmd_attention_wait", "_cmd_read", "_cmd_result", "_cmd_wait",
        "_contract_changed_result", "_render_attention_result", "_stream_feed",
        "_turn_settled", "register_session_streaming_commands",
    )},
    **{name: ("session_targeting_cli", name) for name in (
        "_AgentSessionConflict", "_busy_session_message", "_caller_worktree_handle",
        "_cmd_create", "_cmd_send", "_deliver_to_live_session",
        "_live_message_delivery", "_live_message_kind", "_live_reply_to",
        "_live_sender_label", "_mark_resume_if_behind", "_match_agents",
        "_read_prompt_from_file", "_resolve_prompt", "_resolve_target",
        "_submit_and_stream", "_write_session_id_file",
        "register_session_targeting_commands",
    )},
    **{name: ("venue_cli", name) for name in (
        "_cmd_deploy", "_cmd_parity", "_fault_frontend_restart_hostindex_loss",
        "register_venue_commands",
    )},
}


def __getattr__(name: str) -> Any:
    entry = _LAZY_SUBMODULES.get(name)
    if entry is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    module_name, attr_name = entry
    module = importlib.import_module(f".{module_name}", __package__)
    value = module if attr_name is None else getattr(module, attr_name)
    globals()[name] = value
    return value


class _LazyVersionAction(argparse.Action):
    """Defer ``__version__`` resolution until ``--version`` is actually
    passed, instead of eagerly formatting it into every parser build
    (argparse's own ``action="version"`` requires the finished string up
    front, forcing the ``importlib.metadata`` lookup on every invocation
    regardless of subcommand)."""

    def __init__(
        self, option_strings: Sequence[str], dest: str = argparse.SUPPRESS,
        default: Any = argparse.SUPPRESS, help: str | None = None,
    ) -> None:
        super().__init__(
            option_strings=option_strings, dest=dest, default=default,
            nargs=0, help=help,
        )

    def __call__(
        self, parser: argparse.ArgumentParser, namespace: argparse.Namespace,
        values: str | Sequence[Any] | None, option_string: str | None = None,
    ) -> None:
        from . import __version__

        parser._print_message(f"{parser.prog} {__version__}\n", sys.stdout)
        parser.exit()


def _base_parser() -> tuple[argparse.ArgumentParser, argparse._SubParsersAction[Any]]:
    from .cli_ensure import add_ensure_arguments

    parser = argparse.ArgumentParser(prog="agent-bridge", description="Persistent inter-agent communication service")
    parser.add_argument(
        "--version",
        action=_LazyVersionAction,
        help="show program's version number and exit",
    )
    parser.add_argument("--json", action="store_true", default=False, help="Output in JSON format")
    add_ensure_arguments(parser)
    parser.add_argument(
        "--project",
        "-p",
        dest="project",
        default=None,
        metavar="REPO",
        help="Scope project-addressed verbs to REPO instead of the caller's cwd project. For send/create the remote worktree resolve targets REPO; for agents/machines the displayed catalog is filtered to REPO. Injected by the `<repo> <slug>` router.",
    )
    return parser, parser.add_subparsers(dest="command")


def _select_fast_read_verb(tokens: Sequence[str]) -> str | None:
    """Return the read-only verb when argv can use a lean subparser."""
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if tok in ("-h", "--help", "--version"):
            return None
        if tok in ("--project", "-p"):
            idx += 2
            continue
        if tok.startswith("--project=") or tok in ("--json", "--ensure", "--no-ensure"):
            idx += 1
            continue
        if tok.startswith("-"):
            return None
        return tok if tok in ("list", "show", "potential-targets", "sessions", "status", "version") else None
    return None


def _build_fast_read_parser(verb: str) -> argparse.ArgumentParser:
    parser, sub = _base_parser()
    if verb in ("list", "show", "potential-targets"):
        from .bridge_listing_cli import register as register_bridge_listing

        register_bridge_listing(sub)
        return parser
    if verb == "sessions":
        from .cli_convergence import augment_bridge_parser
        from .session_maintenance_cli import register_session_maintenance_commands

        register_session_maintenance_commands(sub)
        augment_bridge_parser(sub)
        return parser
    from .service_start_cli import register_service_start_commands

    register_service_start_commands(sub)
    return parser


def build_parser() -> argparse.ArgumentParser:
    parser, sub = _base_parser()
    from . import attention_cli, owner_membership_cli, pending_queue_cli, session_observation_cli
    attention_cli.register_attention_commands(sub)
    pending_queue_cli.register_commands(sub)
    session_observation_cli.register_commands(sub)
    owner_membership_cli.register_commands(sub)
    __getattr__("register_service_start_commands")(sub)
    __getattr__("register_config_commands")(sub)
    __getattr__("register_venue_commands")(sub)
    __getattr__("register_service_control_commands")(sub)
    __getattr__("register_inventory_commands")(sub)
    from .bridge_listing_cli import register as register_bridge_listing
    register_bridge_listing(sub)
    __getattr__("register_session_maintenance_commands")(sub)
    __getattr__("register_session_targeting_commands")(sub)
    __getattr__("register_session_streaming_commands")(sub)
    __getattr__("register_session_lifecycle_commands")(sub)
    from .acquisition_cli import register as register_acquisition
    register_acquisition(sub)
    from .relationship_cli import register as register_relationship
    register_relationship(sub)
    from .receiving_cli import register as register_receiving_support
    register_receiving_support(sub)
    from .cli_convergence import augment_bridge_parser
    augment_bridge_parser(sub)
    return parser


_DEFAULT_BUILD_PARSER = build_parser


def main(argv: list[str] | None = None) -> None:
    from .cli_convergence import maybe_handle_dry_run, rewrite_legacy_argv
    from .posix_fd_state import scrub_posix_fd_state

    # An SSH-hosted carrier/daemon must not pass sshd's descriptor carrier on.
    scrub_posix_fd_state()
    argv = rewrite_legacy_argv(argv)
    effective_tokens = sys.argv[1:] if argv is None else argv
    fast_verb = _select_fast_read_verb(effective_tokens) if build_parser is _DEFAULT_BUILD_PARSER else None
    parser = _build_fast_read_parser(fast_verb) if fast_verb is not None else build_parser()
    from .cli_ensure import reset_command_ensured, validate_ensure_flags

    reset_command_ensured()
    args = parser.parse_args(argv)
    validate_ensure_flags(args)
    _set_project_override(getattr(args, "project", None))
    _guard_project_scope(parser, args)
    if maybe_handle_dry_run(args):
        return

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")

    if hasattr(args, "func"):
        from .client import BridgeClientError, BridgeConnectionError

        try:
            args.func(args)
        except BridgeConnectionError as exc:
            _exit_bridge_outage(exc, args=args)
        except BridgeClientError as exc:
            print(f"[FAIL] agent-bridge request failed ({exc}).", file=sys.stderr)
            sys.exit(1)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
