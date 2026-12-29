"""CLI entry point for agent-dispatch.

Two modes:
  * ``agent-dispatch serve`` runs the per-host coordinator (uvicorn).
  * every other subcommand is a thin client that talks to a coordinator
    (``--url`` / ``AGENT_DISPATCH_URL``; ``--token`` / ``AGENT_DISPATCH_TOKEN``).

Output is JSON on stdout so the CLI composes with other tooling.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path as Path  # noqa: F401 -- compatibility export for tests
from typing import Any, cast

if __name__ == "__main__":
    from .early_cli import dispatch

    if (result := dispatch(sys.argv[1:])) is not None:
        raise SystemExit(result)

import httpx

from . import __version__
from .client import DispatchClient, DispatchError
from .client_control import control_token_source
from .config import Config as Config  # noqa: F401 -- compatibility export for callers/tests
from .config import producer_capability as producer_capability_value  # noqa: F401 -- compatibility export
from .config import (
    client_control_token,
    client_token,
    client_url,
    failover_machine,
    has_live_local_coordinator,
    primary_responsive,
    shared_control_token,
    shared_token,
    shared_url,
)
# Re-exported for backward compatibility: repository-issue-loop commands
# live in loop_commands.py, reviewer-loop ones in reviewer_loop_commands.py;
# build_parser/tests below still reference them by this attribute path.
from .loop_commands import (  # noqa: F401 -- re-exported for existing call sites/tests
    _cmd_repository_issue_loop,
    _repository_issue_loop_declarations,
    _repository_issue_loop_health_path,
    _repository_issue_loop_registrations,
    _repository_issue_loop_setup,
    _repository_issue_loop_status,
    _spawn_attempt_projection,
)
from .reviewer_loop_commands import (  # noqa: F401 -- re-exported for existing call sites/tests
    _cmd_reviewer_loop,
    _reviewer_loop_declarations,
    _reviewer_loop_registrations,
    _reviewer_loop_setup,
    _reviewer_loop_status,
)
from .producers_cli import (  # noqa: F401 -- re-exported for existing call sites/tests
    _cmd_emitter,
    _cmd_reservations,
    _cmd_schedule,
    _cmd_webhook,
    _parse_label_max_attempts,
    register_producer_commands,
    register_reservations_command,
    register_webhook_command,
)

# Re-exported for backward compatibility: the recipes-family CLI commands
# live in recipes_cli.py now (see that module's docstring), but
# build_parser's set_defaults(), _DashDashParser, and tests below still
# reference them by their agent_dispatch.__main__ attribute path.
from .recipes_cli import (  # noqa: F401 -- re-exported for existing call sites/tests
    _cmd_recipes_describe,
    _cmd_recipes_drive,
    _cmd_recipes_kick,
    _cmd_recipes_list,
    _cmd_recipes_render,
    _parse_recipe_params,
    _recipe_create_namespace,
    _recipe_dedup_key,
    _recipe_param_dicts,
    register_recipes_commands,
)
from .registrations import RegistrationKind  # noqa: F401 -- compatibility export for callers/tests
# Re-exported for backward compatibility: the supervise-family CLI commands
# live in supervise_cli.py now (see that module's docstring), but
# build_parser's set_defaults() and tests below still reference them by
# their agent_dispatch.__main__ attribute path.
from .supervise_cli import (  # noqa: F401 -- re-exported for existing call sites/tests
    _build_registration_spec,
    _cmd_supervise,
    _read_supervisor_runtime_status,
    _spawn_supervisor_daemon_detached,
)
from .supervisor_registration import registration_scope as _registration_scope  # noqa: F401 -- compatibility export
from .supervisor_status_io import runtime_status_path as _supervisor_runtime_status_path  # noqa: F401 -- compatibility export
from .coordinator_cli import (  # noqa: F401 -- re-exported for existing call sites/tests
    _add_cutover_flags,
    _cmd_control_readiness,
    _cmd_cutover,
    _cmd_federation_run,
    _cmd_federation_status,
    _cmd_health,
    _cmd_installer_readiness,
    _cmd_print_endpoint,
    _cmd_retire_supervisors,
    _cmd_serve,
    _federation_rendezvous,
    _reap_abandoned_passive,
    _reap_superseded_coordinators,
    _reroot_serve_cwd,
    _resolve_bind_host_resilient,
    _resolve_serve_host,
    register_coordinator_commands,
)
from .create_cli import (  # noqa: F401 -- re-exported for existing call sites/tests
    _cmd_create,
    _cmd_producer_fence,
    _cmd_propose,
    _create_args_parent,
    _dispatch_cross_machine,
    _do_spawn,
    _embody_handle,
    _read_payload_file,
    _release_failed_created_spawn,
    _report_spawn_result,
    _spawn_route,
    _spawn_worker_for,
    register_create_commands,
)

from .task_query_cli import (  # noqa: F401 -- re-exported for existing call sites/tests
    _BOARD_ACTIVITY_TTL_SECONDS,
    _BOARD_GROUPS,
    _BOARD_TERMINAL,
    _board_activity,
    _board_group,
    _board_keep,
    _board_sort_key,
    _browse_peer,
    _cmd_consume as _cmd_consume,
    _cmd_doctor,
    _cmd_find,
    _cmd_inbox,
    _cmd_list,
    register_doctor_command,
    register_list_command,
    _cmd_lookup,
    _cmd_mcp,
    _cmd_payload,
    _cmd_result,
    _cmd_sweep,
    _cmd_watch,
    _consume_already_spent,
    _consume_retired,
)
from .steering_cli import (  # noqa: F401 -- re-exported for existing call sites/tests
    _cmd_card_draft_clear,
    _cmd_card_draft_save,
    _cmd_card_set,
    _cmd_card_show,
    _cmd_steer,
    _cmd_steer_take,
    register_steering_commands,
)

from .attention_cli import register_attention_commands
from .execution_registration_cli import register_execution_commands
from .declaration_loops_cli import register_declaration_loop_commands
from .registrar_parser_cli import register_registrar_commands
from .supervise_registration_cli import register_supervise_commands
from .workers_config_cli import (  # noqa: F401 -- re-exported for existing call sites/tests
    _cmd_workers_config_section,
    register_workers_commands,
)

from .task_lifecycle_registration_cli import register_task_lifecycle_commands
from .task_lifecycle_cli import (  # noqa: F401 -- re-exported for existing call sites/tests
    _cmd_abandon,
    _cmd_claim,
    _cmd_claim_status,
    _cmd_claimant,
    _cmd_complete,
    _cmd_confirm,
    _cmd_embody_interactive,
    _cmd_focus,
    _cmd_force_stop,
    _cmd_pause,
    _cmd_progress,
    _cmd_reattach,
    _cmd_refresh,
    _cmd_release,
    _cmd_reopen,
    _cmd_resume,
    _cmd_show,
    _cmd_start,
    _cmd_suspend,
    _cmd_unexclude,
    _cmd_unpause,
    _cmd_worktree_status,
    _cmd_yield,
)
from .task_recovery_cli import (  # noqa: F401 -- CLI registration and compatibility exports
    _cmd_detach_agent,
    _cmd_reconcile_wake,
    _cmd_reset,
    _cmd_task_diagnostics,
    register_task_recovery_commands,
)

from .execution_cli import (  # noqa: F401 -- re-exported for existing call sites/tests
    _cmd_charter_show,
    _cmd_evaluate,
    _cmd_resolve,
    _cmd_run,
    _cmd_verify_submitted,
    _register_run_waiter,
    _run_resolution_step,
    _spawn_detached_waiter,
    _suspend_for_detached_wait,
)
from .bridge_namespace_cli import (
    _cmd_namespace_ensure_ready,
    _cmd_namespace_list,
    _cmd_namespace_resolve,
)
from .registrar_runtime_cli import (  # noqa: F401 -- re-exported for existing call sites/tests
    _WORKTREE_PARENT_SUFFIX,
    _cmd_registrar,
    _declaration_summary,
    _reject_worktree_checkout_as_repo_root,
)
from .shared_cli import (  # noqa: F401 -- re-exported for existing call sites/tests
    _DashDashParser,
    _hold_actor,
    _owner_from_identity,
    _read_result,
    _resolve_owner,
    _simple,
    _split_owner,
)


def _emit(value: Any) -> int:
    json.dump(value, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0


def _resolve_client_target(args: argparse.Namespace, *, read_only: bool = False) -> tuple[str, str | None]:
    """Resolve the ordinary fleet client's coordinator and bearer.

    Explicit local/central authority never changes with reachability.
    Unconfigured callers retain local-first discovery and its shared fallback.
    Task-only workers bypass this resolution entirely.
    """
    from .client_authority import client_authority, default_authority

    authority = client_authority(args)
    if read_only and authority == "legacy":
        raise DispatchError(409, "read-only policy requires an explicit task authority")
    url = getattr(args, "url", None)
    token = getattr(args, "token", None)
    discovery = {"token": token} if token else {}
    if url:
        return url, (token or client_token())
    if authority == "local":
        return client_url(local=True, **discovery), (token or client_token())
    if authority == "central":
        surl = shared_url()
        if not surl:
            print(
                "no shared coordinator configured -- set AGENT_DISPATCH_SHARED_URL "
                "(the hosted-coordinator endpoint) or pass --url",
                file=sys.stderr,
            )
            raise SystemExit(2)
        bearer = token or (
            os.environ.get("AGENT_DISPATCH_SHARED_TOKEN") if read_only else shared_token()
        )
        if default_authority() == "central" and not bearer:
            raise DispatchError(403, "central task authority requires a shared coordinator bearer")
        return surl, bearer
    # Default local path, with opt-in failover to the shared coordinator: only
    # probe (and only fall back) when a shared URL is configured, so the common
    # single-machine case pays nothing and behaves exactly as before.
    surl = shared_url()
    if surl and not primary_responsive(lambda: has_live_local_coordinator(**discovery)):
        return surl, (token or shared_token())
    return client_url(**discovery), (token or client_token())


def _should_ssh_failover(args: argparse.Namespace) -> str | None:
    """The peer machine to SSH-failover to for this command, or ``None``.

    Applies only on the **default local path** (no explicit ``--url``/``--shared``)
    when ``AGENT_DISPATCH_FAILOVER_MACHINE`` names a real *peer* and the local
    coordinator is not live. Preferred over the hosted ``AGENT_DISPATCH_SHARED_URL``
    HTTP fallback (per-machine SSH identity, no shared secret). Returns the peer
    machine name, or ``None`` when failover does not apply.
    """
    from .client_authority import client_authority

    if client_authority(args) != "legacy":
        return None
    machine = failover_machine()
    if not machine:
        return None
    from . import remote_dispatch

    if not remote_dispatch.is_peer_machine(machine):
        return None
    token = getattr(args, "token", None)
    if primary_responsive(lambda: has_live_local_coordinator(**({"token": token} if token else {}))):
        return None
    return machine


def _client(
    args: argparse.Namespace, *, ensure: bool = True,
    allow_ssh_failover: bool = True, read_only: bool = False,
) -> DispatchClient:
    from .client_authority import client_authority
    from .client_control import local_control_transport_for_args
    from .task_worker_cli import task_worker

    worker = task_worker(args)
    if worker is not None:
        return worker.client()
    authority = client_authority(args)
    eligible_local_ipc = (not read_only) and authority in {"local", "legacy"}
    if eligible_local_ipc and (lt := local_control_transport_for_args(args, use_shared_control=False)) is not None:
        return DispatchClient("http://localhost", token=None, control_token=None, transport=lt)
    if ensure and not read_only:
        _ensure_local_coordinator(args)
        if eligible_local_ipc and (lt := local_control_transport_for_args(args, use_shared_control=False)) is not None:
            return DispatchClient("http://localhost", token=None, control_token=None, transport=lt)
    # SSH-transport failover: local coordinator down + a peer configured -> open
    # an SSH port-forward to the peer's loopback coordinator (per-machine key =
    # identity, tokenless) and run this command against it, keeping local context.
    peer = _should_ssh_failover(args) if allow_ssh_failover and not read_only else None
    if peer is not None:
        from . import ssh_tunnel

        try:
            tunnel = ssh_tunnel.open_coordinator_tunnel(peer)
        except ssh_tunnel.TunnelUnavailable as exc:
            print(
                f"agent-dispatch: local coordinator down and SSH failover to "
                f"{peer!r} unavailable ({exc})",
                file=sys.stderr,
            )
            raise SystemExit(2) from exc
        return DispatchClient(
            tunnel.base_url,
            token=None,
            control_token=control_token_source(args, client_control_token),
            tunnel=tunnel,
        )
    url, token = (
        _resolve_client_target(args, read_only=True) if read_only else _resolve_client_target(args)
    )
    use_shared_control = bool(getattr(args, "shared", False)) or authority == "central" or (
        authority == "legacy" and shared_url() is not None and url == shared_url()
    )
    control = None if read_only else control_token_source(
        args, shared_control_token if use_shared_control else client_control_token,
        shared=use_shared_control,
    )
    return DispatchClient(url, token=token, control_token=control)


_AUTOSTART_ENV_OPT_OUT = "AGENT_DISPATCH_NO_AUTOSTART"


def _spawn_coordinator_process() -> None:
    """Launch the local coordinator **detached** (best effort, no wait).

    Runs the coordinator directly as ``<python> -m agent_dispatch serve`` under
    ``DETACHED_PROCESS`` (Windows) / a new session (POSIX) so it outlives this CLI
    process -- a later session then finds it already up. It appends output to
    ``serve-service.log`` and honors ``service.env`` (token / host-port pins) for
    parity with the installed launcher.

    NB: this deliberately does NOT shell out to ``serve-service.ps1`` via
    ``conhost``/``powershell``. That indirection, launched detached from Python,
    proved flaky on Windows (the wrapper exited before ``serve`` bound a listener,
    so no rendezvous was written and discovery never converged). Running the
    interpreter directly is the reliable path.

    On Windows the coordinator keeps a hidden console (``CREATE_NO_WINDOW``,
    not ``DETACHED_PROCESS``/``pythonw.exe``): this daemon has RECURRING
    console-subsystem descendants (it repeatedly shells out to
    `agent-worktrees` etc. for repo/worktree-status queries). A
    `DETACHED_PROCESS` root has no console for those children to inherit, so
    each one allocates its own fresh, visible Default Terminal window
    (confirmed via a live controlled comparison -- see
    docs/patterns/windows-background-process-launch.md and
    efforts/active/windows-launch-hardening/README.md).
    """
    from .install_paths import install_dir as runtime_install_dir

    install_dir = runtime_install_dir()
    from .install_paths import coordinator_service_environment
    from .procutil import resolve_own_runtime_python, spawn_dispatch_daemon

    # Always the canonically-resolved current-version slot (never sys.executable
    # directly, and never a legacy `.venv` path -- see resolve_own_runtime_python's
    # docstring for the production incident this class of bug caused: a stale
    # fallback here silently spawned an entire duplicate coordinator+supervisor
    # tree under the system Python instead of the installed slot).
    python = resolve_own_runtime_python()

    # Honor service.env (token, host/port pins) if present -- parity with the
    # installed launcher, which loads it before running `serve`.
    env = coordinator_service_environment(dict(os.environ), install_dir)
    env.setdefault("PYTHONUTF8", "1")

    # Runs from the runtime root, never the CWD we inherited (a session-start
    # hook's CWD is often the plugin payload dir, which on Windows would lock it
    # against `copilot plugin update`), and outlives an installer's command Job.
    spawn_dispatch_daemon(
        [python, "-m", "agent_dispatch", "serve"], log_name="serve-service.log", env=env,
        console_children=True,
    )


def _lazy_start_coordinator(*, timeout: float = 20.0, automatic: bool = True, token: str | None = None) -> bool:
    """Start a local coordinator if none answers, then wait until it does.

    Serialized across concurrent CLI processes via an exclusive lock file so a
    burst of commands can't spawn a *herd* of coordinators (the SQLite queue is
    single-writer). A non-starter waits for whoever holds the lock to bring one
    up. Returns True if a live coordinator is available when we return.
    """
    from . import config

    def ready() -> bool | None:
        try:
            return config.has_live_local_coordinator(token=token) if token else config.has_live_local_coordinator()
        except config.CoordinatorStarting:
            return None

    if ready():
        return True
    if os.name == "nt":
        from .action_controls import action_decision
        from .installation_policy import windows_policy
        from .install_paths import install_dir

        root = install_dir()
        decision = action_decision("coordinator-replacement", root=root, automatic=automatic)
        if decision.inhibited or decision.error or not windows_policy(root, observe_supervisor=False)["start_coordinator"]:
            return False
    rd = config.run_dir()
    try:
        rd.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    lock = rd / "autostart.lock"
    starter = False
    try:
        fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        try:
            os.write(fd, str(os.getpid()).encode())
        finally:
            os.close(fd)
        starter = True
    except FileExistsError:
        # Another CLI is starting one. Steal a stale lock (older than the timeout
        # with still no coordinator) so a crashed starter can't wedge autostart.
        try:
            if time.time() - lock.stat().st_mtime > timeout:
                lock.unlink()
                fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
                starter = True
        except OSError:
            starter = False
    try:
        if starter and ready() is False:
            print(
                "agent-dispatch: no local coordinator answering; starting one...",
                file=sys.stderr,
            )
            _spawn_coordinator_process()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if ready():
                return True
            time.sleep(0.4)
        return ready() is True
    finally:
        if starter:
            try:
                lock.unlink()
            except OSError:
                pass


def _ensure_local_coordinator(args: argparse.Namespace, *, automatic: bool = True) -> None:
    """Best-effort: ensure a local coordinator is reachable before a client
    command runs, lazily starting one if not.

    No-op for an explicit ``--url``/``--shared`` target (remote/operator choice),
    for a **WSL guest opted in** to Windows-client mode (``AGENT_DISPATCH_WSL_WINDOWS_CLIENT``;
    the Windows host owns that coordinator), or when opted out via
    ``AGENT_DISPATCH_NO_AUTOSTART``. Every failure is swallowed -- the command then
    fails loudly on its own if the coordinator really is unreachable, so autostart
    never converts a hard error into a silent hang.
    """
    from .client_authority import client_authority

    if client_authority(args) in {"pinned_url", "central"}:
        return
    if os.environ.get(_AUTOSTART_ENV_OPT_OUT):
        return
    try:
        from .config import wsl_windows_client
        from .netinfo import is_wsl

        if is_wsl() and wsl_windows_client():
            return
    except Exception:
        pass
    try:
        token = getattr(args, "token", None)
        discovery = {"token": token} if token else {}
        if automatic:
            _lazy_start_coordinator(**discovery)
        else:
            _lazy_start_coordinator(automatic=False, **discovery)
    except Exception:
        pass


def _cmd_ensure_coordinator(args: argparse.Namespace) -> int:
    """Installer-owned local startup, independent of automatic client inhibition."""
    from .installation_policy import ensure_coordinator_command

    return ensure_coordinator_command(args)


def _cmd_stop_coordinator(args: argparse.Namespace) -> int:
    """Internal, non-public entrypoint: gracefully stop a local coordinator
    that is NOT (or no longer) managed by systemd, via its own HTTP
    ``/shutdown`` route.

    Exists for ``install.sh``'s ``do_stop`` fallback: a coordinator started
    through the tier-1 direct-start fallback (``_cmd_ensure_coordinator``,
    #2524) or plain CLI lazy-autostart is a bare detached process with no
    service-manager entry, so ``systemctl --user stop`` cannot reach it and
    would otherwise leave it running unmanaged. A no-op (exit 0) when no
    local coordinator is reachable at all; fail-soft on any client/transport
    error (a best-effort teardown aid for the installer, never a hard
    requirement). Not part of the public CLI surface.
    """
    from .config import _windows_application_discovery, has_live_local_coordinator

    try:
        live = (
            has_live_local_coordinator(client_observation=False)
            if _windows_application_discovery() else has_live_local_coordinator()
        )
        if not live:
            return 0
        from .client_authority import local_service_args

        with _client(local_service_args(args), ensure=False) as c:
            c.shutdown()
    except Exception:
        return 1
    return 0


def _parse_affinity(pairs: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in pairs or []:
        key, _, val = item.partition("=")
        out[key.strip()] = val.strip()
    return out




def _identity(args: argparse.Namespace) -> tuple[str | None, str | None]:
    """(machine, worktree): explicit flags override the agent-worktrees resolution."""
    machine = getattr(args, "machine", None)
    worktree = getattr(args, "worktree", None)
    if machine is None or worktree is None:
        from .identity import resolve_identity

        r_machine, r_worktree = resolve_identity()
        machine = machine or r_machine
        worktree = worktree or r_worktree
    return (machine, worktree)


_REPO_UNRESOLVED = (
    "agent-dispatch: could not resolve the calling repo (lane). Run inside a repo/"
    "worktree, or pass --repo <name|remote>. Tasks are scoped per repo, so a lane "
    "is required."
)


def _scope_repo(args: argparse.Namespace) -> str | None:
    """Resolve the lane for this command: an explicit ``--repo`` (a local repo
    name or a remote URL) wins; otherwise the calling repo, resolved from the
    CWD. Returns a canonical remote, or ``None`` if nothing resolves.
    """
    from .identity import resolve_repo, resolve_repo_selector

    selector = getattr(args, "repo", None)
    return resolve_repo_selector(selector) if selector else resolve_repo()


def _enrich(result: Any, *, resolve_repo_names: bool = True) -> Any:
    """Annotate task dict(s) with a display-only ``repo_name`` (the local name
    for the canonical ``repo`` remote, when the registry knows it), and parse the
    stored ``latest_progress`` JSON string into an object for clean at-a-glance
    output."""

    def repo_display_name(repo: object) -> str | None:
        value = str(repo or "").rstrip("/")
        if not value:
            return None
        return value.rsplit("/", 1)[-1].removesuffix(".git") or None

    def one(d: Any) -> Any:
        if not isinstance(d, dict):
            return d
        if "repo" in d and "repo_name" not in d:
            if resolve_repo_names:
                from .identity import name_for_repo

                name = name_for_repo(d.get("repo"))
            else:
                name = repo_display_name(d.get("repo"))
            if name:
                d = {**d, "repo_name": name}
        lp = d.get("latest_progress")
        if isinstance(lp, str) and lp:
            try:
                d = {**d, "latest_progress": json.loads(lp)}
            except (ValueError, TypeError):
                pass
        return d

    if isinstance(result, list):
        return [one(x) for x in result]
    if isinstance(result, dict) and any(k in result for k in ("assigned", "owned")):
        return {
            k: (_enrich(v, resolve_repo_names=resolve_repo_names) if isinstance(v, list) else v)
            for k, v in result.items()
        }
    return one(result)


def build_parser() -> argparse.ArgumentParser:
    from .cli_help_examples import SHOW_HELP_EPILOG, TOP_LEVEL_HELP_DESCRIPTION
    parser = _DashDashParser(prog="agent-dispatch", description=TOP_LEVEL_HELP_DESCRIPTION, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    from .task_worker_cli import register_task_worker_flags

    register_task_worker_flags(parser)
    parser.add_argument("--version", action="version", version=f"agent-dispatch {__version__}")
    parser.add_argument(
        "--url", help="coordinator base URL (default: AGENT_DISPATCH_URL or config)"
    )
    parser.add_argument("--token", help="bearer token (default: AGENT_DISPATCH_TOKEN)")
    from .client_control import register_control_token_flags
    register_control_token_flags(parser)
    parser.add_argument(
        "--shared",
        action="store_true",
        help="target the SHARED/elected coordinator (AGENT_DISPATCH_SHARED_URL; "
        "the hosted coordinator) for cross-machine dispatch, instead of this "
        "host's local coordinator. Authenticated with AGENT_DISPATCH_SHARED_TOKEN.",
    )
    parser.add_argument("--local", action="store_true", help="target only the local task authority; never fail over")
    sub = cast("argparse._SubParsersAction[argparse.ArgumentParser]", parser.add_subparsers(dest="command", required=True))

    from .action_controls_cli import register_commands as register_actions
    register_actions(sub)
    from .diagnostic_logs import register_log_commands
    register_log_commands(sub)
    from .telemetry_cli import register as register_telemetry
    register_telemetry(sub)
    register_coordinator_commands(sub)
    register_create_commands(sub)
    register_registrar_commands(sub)

    register_task_lifecycle_commands(sub)
    register_task_recovery_commands(sub)
    from .handoff_claim_cli import register_commands as register_handoff_claim_commands
    register_handoff_claim_commands(sub)
    from .standing_cli import register_standing_commands
    from .standing_next_cli import register_next
    from .pool_advisory_cli import register_pool_advisory

    register_standing_commands(sub)
    register_next(sub)
    register_pool_advisory(sub)
    register_steering_commands(sub)
    register_attention_commands(sub)
    from .category_cli import register_category_commands
    register_category_commands(sub, client_factory=_client, scope_repo=_scope_repo)

    from .cli_convergence import add_format_flag, register_bind_command

    register_list_command(sub, handler=_cmd_list)
    register_doctor_command(sub, handler=_cmd_doctor)
    register_bind_command(sub)

    p = sub.add_parser(
        "inbox",
        help="machine-scoped, cross-lane pickable tasks (default: proposed) -- "
        "what this machine can start, across every repo lane",
    )
    p.add_argument("--category", choices=("work", "maintenance", "all"), default="work")
    p.add_argument(
        "--machine",
        help="machine to scope to; a *remote* machine reads that peer's queue "
        "over the SSH mesh (default: this machine, resolved via agent-worktrees)",
    )
    p.add_argument("--limit-per-category", action="store_true", help="With --board --category all, retain --limit rows per category.")
    p.add_argument(
        "--status",
        default="proposed",
        help="status filter; comma-separate for several (default: proposed). "
        "Ignored when --awaiting-steer is set.",
    )
    p.add_argument(
        "--awaiting-steer",
        dest="awaiting_steer",
        action="store_true",
        help="show the picker steer surface: pickable (proposed) tasks PLUS any "
        "task blocked on operator steering (a posted card's request_input, "
        "in claimed/started/suspended), and nothing else of the owned queue. "
        "Overrides "
        "--status.",
    )
    p.add_argument(
        "--board",
        action="store_true",
        help="status-grouped board for the picker Tasks pivot: tasks across "
        "proposed/queued/claimed/started/suspended PLUS recently "
        "submitted/completed/abandoned, each tagged with a display `group` "
        "(Blocked/Proposed/Started/Queued/Suspended/Submitted/Completed/Abandoned) "
        "and ordered by that priority. Overrides "
        "--status and --awaiting-steer.",
    )
    p.add_argument(
        "--recent-mins",
        dest="recent_mins",
        type=int,
        default=120,
        help="with --board: include submitted/completed/abandoned tasks whose terminal time "
        "is within this many minutes (default: 120).",
    )
    p.add_argument("--label")
    p.add_argument("--limit", type=int, default=200)
    add_format_flag(p)
    p.set_defaults(func=_cmd_inbox)

    p = sub.add_parser("lookup", help="exact repo-scoped live task lookup by dedup key")
    p.add_argument("--dedup-key", required=True)
    p.add_argument("--repo", help="lane to look up; default: calling repo")
    p.set_defaults(func=_cmd_lookup)

    p = sub.add_parser("find", help="substring search over title/prompt, not a key lookup")
    p.add_argument("query")
    p.add_argument("--category", choices=("work", "maintenance", "all"), default="all")
    p.add_argument(
        "--repo", help="lane to search (local name or remote URL); default: calling repo"
    )
    p.add_argument("--limit", type=int, default=50)
    add_format_flag(p)
    p.set_defaults(func=_cmd_find)

    p = sub.add_parser(
        "sweep",
        help="the dedup corpus for the calling repo: every non-abandoned task, "
        "newest first -- read these before creating a task to verify the "
        "work doesn't already exist",
    )
    p.add_argument("--category", choices=("work", "maintenance", "all"), default="all")
    p.add_argument(
        "--repo", help="lane to sweep (local name or remote URL); default: calling repo"
    )
    p.add_argument("--limit", type=int, default=500)
    add_format_flag(p)
    p.set_defaults(func=_cmd_sweep)

    p = sub.add_parser("show", help="show one task", epilog=SHOW_HELP_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("task_id")
    p.add_argument(
        "--history",
        action="store_true",
        help="also include the task's durable attachment history "
        "(every session that has ever attached, newest first)",
    )
    add_format_flag(p)
    p.set_defaults(func=_cmd_show)

    p = sub.add_parser(
        "claimant",
        help="task -> claiming worktree: which worktree owns a task (the inbound "
        "reverse of worktree-status). Reports the assigned workspace, "
        "execution owner, or pinned target, in that order.",
    )
    p.add_argument("task_id")
    p.set_defaults(func=_cmd_claimant)

    # --- namespace-* (process-boundary resolver seam for agent-bridge, #3389)
    # The `dispatch:` namespace resolver, exposed over a process boundary the
    # same way agent-codespaces/agent-containers already are, so agent-bridge
    # never imports agent-dispatch's package or calls its coordinator HTTP
    # API directly (the a-la-carte-independence plugin-stack layering rule).
    sub.add_parser(
        "namespace-list",
        help="Print `[]` -- dispatch tasks are reached by id, never browsed "
        "as a bounded `dispatch:` namespace listing.",
    ).set_defaults(func=lambda _args: _cmd_namespace_list())
    ns_resolve_p = sub.add_parser(
        "namespace-resolve",
        help="Print JSON {type: worktree, worktree_id, venue} resolving a "
        "dispatch-task id to the worktree it's bound to (KeyError -> exit 3 "
        "not-found, ValueError -> exit 4 not yet bound/cross-machine).",
    )
    ns_resolve_p.add_argument(
        "name", help="Task id, optionally `<task_id>@<venue>`",
    )
    ns_resolve_p.set_defaults(func=_cmd_namespace_resolve)
    from .acquisition_receipts import register_cli
    register_cli(sub)

    ns_ready_p = sub.add_parser(
        "namespace-ensure-ready",
        help="Always exit 0 -- a dispatch task has no separate wake-up step.",
    )
    ns_ready_p.add_argument("name", help="Task id")
    ns_ready_p.set_defaults(func=_cmd_namespace_ensure_ready)


    p = sub.add_parser(
        "find-by-session",
        help="session -> task/worktree history: the reverse of `show --history` "
        "-- given an arbitrary session id (an agent-bridge escrow id or a "
        "durable ACP UUID), list every task on THIS HOST's coordinator it has "
        "ever attached to, newest first, with the worktree/machine it ran in. "
        "Empty (not an error) means the session id never attached to a task here.",
    )
    p.add_argument("session_id")
    p.set_defaults(func=_simple("tasks_for_session", "session_id"))

    p = sub.add_parser("events", help="show a task's audit trail")
    p.add_argument("task_id")
    p.set_defaults(func=_simple("events", "task_id"))

    p = sub.add_parser("wakes", help="show a task's durable wake outbox operations")
    p.add_argument("task_id")
    p.set_defaults(func=_simple("wakes", "task_id"))

    p = sub.add_parser("payload", help="show a task's resolved payload (inline or blob)")
    p.add_argument("task_id")
    p.add_argument("--raw", action="store_true", help="print the payload content only (not JSON)")
    p.set_defaults(func=_cmd_payload)

    p = sub.add_parser("result", help="show a task's structured completion result")
    p.add_argument("task_id")
    p.add_argument(
        "--raw", action="store_true", help="print the result JSON only (not the envelope)"
    )
    p.set_defaults(func=_cmd_result)

    p = sub.add_parser(
        "consume",
        help="resume-and-consume a handoff: drive it to submitted (idempotent; "
        "a spent submitted/completed handoff is refused, exit 3, never replayed) "
        "and print its payload -- the successor's one-command pickup",
    )
    p.add_argument("task_id")
    p.add_argument(
        "--worker-id",
        dest="worker_id",
        help="owner id (default: from machine/worktree)",
    )
    p.add_argument("--machine", help="override the resolved machine identity")
    p.add_argument("--worktree", help="override the resolved worktree identity")
    p.add_argument(
        "--repo",
        help="lane to consume from (local name or remote URL). Default: the calling repo.",
    )
    p.add_argument("--result-ref", help="result ref recorded on completion")
    p.add_argument(
        "--defer-complete",
        action="store_true",
        help="takeover pickup: approve->claim->start + print the brief, but do "
        "NOT complete -- the successor completes explicitly when the goal "
        "is reached (deferred completion)",
    )
    p.set_defaults(func=_cmd_consume)

    p = sub.add_parser("recover", help="requeue expired-lease tasks")
    p.set_defaults(func=lambda args: _emit(_client(args).recover()))

    p = sub.add_parser("watch", help="stream task events (SSE) as JSON lines")
    p.set_defaults(func=_cmd_watch)

    p = sub.add_parser("mcp", help="run the local stdio MCP server (per-agent interaction layer)")
    p.set_defaults(func=_cmd_mcp)

    register_producer_commands(sub)

    register_declaration_loop_commands(sub)

    register_webhook_command(sub)

    register_supervise_commands(sub)

    register_workers_commands(sub)

    p = sub.add_parser(
        "_ensure-coordinator",
        help=argparse.SUPPRESS,  # internal: installer-only tier-1 ensure entrypoint
    )
    p.set_defaults(func=_cmd_ensure_coordinator)

    p = sub.add_parser(
        "_stop-coordinator",
        help=argparse.SUPPRESS,  # internal: installer-only direct-stop entrypoint
    )
    p.set_defaults(func=_cmd_stop_coordinator)

    register_recipes_commands(sub)
    from .identities_cli import register_identities_commands
    register_identities_commands(sub)

    register_execution_commands(sub)

    from .source_start import command as source_start

    p = sub.add_parser("__source-start", help=argparse.SUPPRESS, allow_abbrev=False)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=source_start)

    from .cli_convergence import augment_lifecycle_and_events_parsers

    augment_lifecycle_and_events_parsers(sub, core=sys.modules[__name__])

    return parser


def main(argv: list[str] | None = None) -> int:
    from .cli_convergence import maybe_handle_dry_run, rewrite_legacy_argv
    from .early_cli import dispatch

    tokens = sys.argv[1:] if argv is None else argv
    if tokens[:1] == ["__source-systemd-supervisor"] and (result := dispatch(tokens)) is not None:
        return result

    argv = rewrite_legacy_argv(argv)
    args = build_parser().parse_args(argv)
    dry_rc = maybe_handle_dry_run(args, sys.modules[__name__])
    if dry_rc is not None:
        return dry_rc
    try:
        from .task_worker_cli import run_task_worker, task_worker

        worker = task_worker(args)
        if worker is not None:
            return run_task_worker(args, worker)
        return cast(int, args.func(args))
    except DispatchError as exc:
        detail = exc.as_dict()
        if cast(str, detail.get("code", "")).startswith("producer_"):
            json.dump({"error": detail}, sys.stderr, sort_keys=True)
            sys.stderr.write("\n")
        else:
            print(f"agent-dispatch: {exc}", file=sys.stderr)
        return 1
    except (ConnectionError, OSError) as exc:
        print(f"agent-dispatch: cannot reach coordinator: {exc}", file=sys.stderr)
        return 1
    except httpx.TransportError as exc:
        print(f"agent-dispatch: cannot reach coordinator: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
