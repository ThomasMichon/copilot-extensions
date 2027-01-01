"""Dispatch supervision CLI and its registrar/runtime status wiring."""

from __future__ import annotations

from agent_procutil.daemon_instances import daemon_entrypoint

import argparse
import contextlib
import json
import math
import os
import sys
from pathlib import Path
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from . import __version__
from .client_authority import (
    locked_supervisor_status,
    supervisor_authority_target as _supervisor_authority_target,
)
from .loop_commands import _resolve_cli_module
from .logging_setup import configure_file_logging
from .supervisor_registration import registration_scope as _registration_scope
from .supervisor_status_io import (
    runtime_status_path as _supervisor_runtime_status_path,
    status_process_start_token as _status_process_start_token,
    write_cycle_start,
)

if TYPE_CHECKING:
    from .client import DispatchClient
    from .spawn_factories import SpawnFn


def _proxy(name: str) -> Callable[..., Any]:
    """Use the live CLI module, not a second import of ``agent_dispatch.__main__``."""

    def _fn(*args: Any, **kwargs: Any) -> Any:
        return getattr(_resolve_cli_module(required=name), name)(*args, **kwargs)

    return _fn


_client = _proxy("_client")
_emit: Callable[..., int] = _proxy("_emit")
_scope_repo = _proxy("_scope_repo")
_spawn_route = _proxy("_spawn_route")
_parse_label_max_attempts = _proxy("_parse_label_max_attempts")

DEFAULT_DORMANT_GRACE_SECONDS = 300.0

def _dormant_grace_seconds() -> float:
    """Read the suspended-body grace window; invalid values keep the default."""
    raw = os.environ.get("AGENT_DISPATCH_DORMANT_GRACE_SECONDS", "").strip()
    try:
        value = float(raw) if raw else DEFAULT_DORMANT_GRACE_SECONDS
    except ValueError:
        return DEFAULT_DORMANT_GRACE_SECONDS
    return value if math.isfinite(value) and value >= 0 else DEFAULT_DORMANT_GRACE_SECONDS


def _write_supervisor_runtime_status(
    scope: str, summary: Any, *, cycle_id: int | None = None,
    started_at: float | None = None,
) -> None:
    from .supervisor_status_io import write_runtime_status

    write_runtime_status(scope, summary, cycle_id=cycle_id, started_at=started_at)


def _write_supervisor_cycle_failure(scope: str, cycle_id: int) -> None:
    from .supervisor_status_io import write_cycle_failure

    write_cycle_failure(scope, cycle_id, start_token=_status_process_start_token(os.getpid()))


def _write_supervisor_cycle_start(
    scope: str, cycle_id: int, started_at: float, *, authority_target: str | None = None,
    readiness_identity: str | None = None, first_cycle_failed: bool = False,
    profile_binding: dict[str, str] | None = None,
) -> None:
    """Publish the master's queued cycle-start observation, not recovery authority."""
    write_cycle_start(
        _supervisor_runtime_status_path(scope), cycle_id, started_at,
        runtime_version=__version__, pid=os.getpid(),
        start_token=_status_process_start_token(os.getpid()),
        authority_target=authority_target, readiness_identity=readiness_identity,
        first_cycle_failed=first_cycle_failed,
        profile_binding=profile_binding,
    )

def _write_supervisor_progress(scope: str, progress: dict[str, Any]) -> None:
    from .supervisor_status_io import write_progress

    write_progress(
        _supervisor_runtime_status_path(scope), progress,
        pid=os.getpid(), start_token=_status_process_start_token(os.getpid()),
    )


def _read_supervisor_runtime_status(scope: str) -> tuple[dict[str, Any] | None, str | None]:
    from .supervisor_status_io import read_status

    return read_status(_supervisor_runtime_status_path(scope))


def _validate_spec_charter_mode(spec: dict[str, Any]) -> None:
    """Reject a raw ``--spec`` dict combining ``charter`` with any CLI/script
    embody mode -- the same check the flag-based path applies, since a raw
    ``--spec`` bypasses that path entirely and would otherwise persist a
    registration the daemon can never actually start (agent-worktrees embody
    has no charter-binding flag)."""
    if spec.get("restricted_worker") is not None:
        from .restricted_spawn import validate_lane

        try:
            validate_lane(spec)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
    if spec.get("ci_repair_bindings") is not None:
        from .ci_repair_spawn import cli_bindings

        cli_bindings(spec["ci_repair_bindings"], spec.get("ci_repair_admission_command"))
        if spec.get("fleet") or spec.get("embody_backend", "headless") != "headless":
            raise SystemExit("CI repair bindings require a local headless lane")
        if spec.get("cli_labels") or spec.get("script_labels") or spec.get("labels") != ["ci-repair"]:
            raise SystemExit("CI repair bindings require a dedicated label-gated headless lane")
    if (spec.get("model") or spec.get("reasoning_effort")) and (
        spec.get("restricted_worker") is not None or spec.get("ci_repair_bindings") is not None
    ):
        raise SystemExit("supervise register: --spec model/reasoning_effort unsupported with restricted_worker/ci_repair_bindings.")
    if spec.get("charter") or spec.get("model") or spec.get("reasoning_effort"):
        backend = spec.get("embody_backend")
        if backend in ("cli", "script") or spec.get("cli_labels") or spec.get("script_labels"):
            raise SystemExit("supervise register: --spec charter/model/reasoning_effort require a fully headless lane.")


def _build_registration_spec(args: argparse.Namespace) -> dict[str, Any]:
    """Assemble the ``spec`` dict a registration stores from the register args.

    An explicit ``--spec`` (inline JSON or ``@path``) is used verbatim for any
    kind; otherwise a ``supervised-lane`` spec is built from the convenience lane
    flags (repo/labels/limits/evaluator) so the singleton daemon can later
    reconstruct the supervise invocation from the stored row.
    """
    raw = getattr(args, "spec", None)
    if raw:
        text = raw
        if raw.startswith("@"):
            try:
                text = Path(raw[1:]).expanduser().read_text(encoding="utf-8")
            except OSError as exc:
                raise SystemExit(
                    f"supervise register: could not read --spec file {raw[1:]!r}: {exc}"
                ) from exc
        try:
            loaded = json.loads(text)
        except ValueError as exc:
            raise SystemExit(f"supervise register: bad --spec JSON: {exc}") from exc
        if not isinstance(loaded, dict):
            raise SystemExit("supervise register: --spec must be a JSON object")
        _validate_spec_charter_mode(loaded)
        return loaded

    kind = getattr(args, "kind", None) or "supervised-lane"
    if kind not in ("supervised-lane", "evaluator"):
        raise SystemExit(f"supervise register: --spec is required for kind {kind!r}")

    all_repos = bool(getattr(args, "all_repos", False))
    spec: dict[str, Any] = {}
    if all_repos:
        spec["all_repos"] = True
    else:
        repo = _scope_repo(args)
        if not repo:
            raise SystemExit(
                "supervise register: could not resolve a lane; pass --repo or --all-repos"
            )
        spec["repo"] = repo
    labels = [label for label in (getattr(args, "label", None) or []) if label]
    if labels:
        spec["labels"] = labels
    spec["max_concurrent"] = getattr(args, "max_concurrent", 1)
    spec["max_attempts"] = getattr(args, "max_attempts", 3)
    lma = _parse_label_max_attempts(getattr(args, "label_max_attempts", None))
    if lma:
        spec["label_max_attempts"] = lma
    # Embody backend default is headless; record it (+ any per-label overrides) so
    # the daemon rebuilds the same lane. Omit the default to keep older specs stable.
    backend = getattr(args, "embody_backend", None) or "headless"
    if backend != "headless":
        spec["embody_backend"] = backend
    headless = [label for label in (getattr(args, "headless_label", None) or []) if label]
    if headless:
        spec["headless_labels"] = headless
    cli = [label for label in (getattr(args, "cli_label", None) or []) if label]
    if cli:
        spec["cli_labels"] = cli
    script = [label for label in (getattr(args, "script_label", None) or []) if label]
    if script:
        spec["script_labels"] = script
    disposable_cli = [
        label for label in (getattr(args, "disposable_cli_label", None) or []) if label
    ]
    if disposable_cli:
        spec["disposable_cli_labels"] = disposable_cli
    idle_nudge_exempt = [
        label for label in (getattr(args, "idle_nudge_exempt_label", None) or []) if label
    ]
    if idle_nudge_exempt:
        spec["idle_nudge_exempt_labels"] = idle_nudge_exempt
    steering_disallowed = [
        label for label in (getattr(args, "steering_disallowed_label", None) or []) if label
    ]
    if steering_disallowed:
        spec["steering_disallowed_labels"] = steering_disallowed
    if getattr(args, "headless_agent", None):
        spec["headless_agent"] = args.headless_agent
    if getattr(args, "restricted_worker", None):
        from .restricted_spawn import configuration, validate_lane

        spec["restricted_worker"] = configuration(args.restricted_worker)
        validate_lane(spec)
    if getattr(args, "charter", None):
        if backend in ("cli", "script") or cli or script:
            raise SystemExit(
                "supervise register: --charter is only supported for a fully "
                "headless lane today (agent-worktrees embody has no "
                "charter-binding flag) -- drop --embody-backend cli/script and "
                "any --cli-label/--script-label, or drop --charter."
            )
        spec["charter"] = args.charter
    from .wake_filter import apply_cli_lane_preferences_to_spec, validate_headless_only_overrides
    try:
        validate_headless_only_overrides(
            args, backend=backend, cli_labels=cli, script_labels=script, context="supervise register",
        )
        apply_cli_lane_preferences_to_spec(args, spec)
    except ValueError as exc:
        raise SystemExit(f"supervise register: {exc}") from exc
    if getattr(args, "evaluator", None):
        if kind != "evaluator":
            raise SystemExit(
                "supervise register: --evaluator is only valid with "
                "--kind evaluator (a supervised-lane does not run an evaluator)"
            )
        spec["evaluator"] = args.evaluator
    if getattr(args, "evaluator_ref", None):
        if kind != "evaluator":
            raise SystemExit(
                "supervise register: --evaluator-ref is only valid with --kind evaluator"
            )
        spec["evaluator_ref"] = args.evaluator_ref
    spec["interval"] = getattr(args, "interval", 30.0)
    if kind == "evaluator" and not spec.get("evaluator"):
        raise SystemExit(
            "supervise register --kind evaluator: pass --evaluator <spec-path> "
            "(or --spec with an inline 'evaluator_spec')"
        )
    return spec


def _cmd_supervise_register(args: argparse.Namespace) -> int:
    """``supervise register`` -- add a durable registration and RETURN its handle.

    This is the *supervise-registers-and-returns* behavior: registering supervised
    work writes a registration row and completes, emitting the registration info
    back to the caller, instead of becoming the foreground loop. The singleton
    supervisor daemon (a later increment) is what runs the registered unit.
    """
    kind = getattr(args, "kind", None) or "supervised-lane"
    spec = _build_registration_spec(args)
    machine, env = _registration_scope(args)
    with _client(args) as c:
        rec = c.register_registration(
            kind,
            spec,
            reg_id=getattr(args, "id", None),
            machine=machine,
            env=env,
        )
    if getattr(args, "ensure", False):
        rec = {**rec, "daemon": _ensure_supervisor_daemon(args, machine, env)}
    return _emit(rec)


def _cmd_supervise_status(args: argparse.Namespace) -> int:
    """``supervise status <id>`` -- query a registration by its handle."""
    with _client(args) as c:
        return _emit(c.get_registration(args.id))


def _cmd_supervise_list(args: argparse.Namespace) -> int:
    """``supervise list`` -- list registrations on this (or a filtered) scope."""
    machine = getattr(args, "machine", None)
    env = getattr(args, "env", None)
    with _client(args) as c:
        return _emit(
            c.list_registrations(
                kind=getattr(args, "kind", None),
                machine=machine,
                env=env,
                include_paused=not getattr(args, "active", False),
            )
        )


def _cmd_supervise_remove(args: argparse.Namespace) -> int:
    """``supervise remove <id>`` -- drop a registration by its handle."""
    with _client(args) as c:
        return _emit(c.remove_registration(args.id))


def _spawn_supervisor_daemon_detached(
    machine: str | None, env: str, *, target_args: tuple[str, ...] = (),
) -> bool:
    """Best-effort: launch the singleton supervisor daemon as a detached child.

    Runs ``agent-dispatch supervise serve`` for this (machine, env) fully detached
    so it outlives this CLI process. If a daemon is already running the new child's
    single-instance election stands it down cleanly (pin-not-failover), so a double
    launch is self-correcting. Returns whether the spawn was issued.
    """
    from .procutil import resolve_own_runtime_python, spawn_dispatch_daemon

    # Canonically-resolved current-version slot, not sys.executable -- see
    # resolve_own_runtime_python's docstring for why a raw sys.executable here is
    # a footgun (this is the sibling spawn site to _spawn_coordinator_process).
    argv = [resolve_own_runtime_python(), "-m", "agent_dispatch", *target_args, "supervise", "serve"]
    if machine:
        argv += ["--machine", machine]
    if env:
        argv += ["--env", env]
    try:
        # Console children: the supervisor embodies workers through console
        # programs, which inherit its one hidden console.
        spawn_dispatch_daemon(argv, log_name="logs/supervisor-daemon.log")
        return True
    except OSError as exc:  # pragma: no cover -- launch failure is environmental
        print(f"supervise register: could not ensure daemon: {exc}", file=sys.stderr)
        return False


def _ensure_supervisor_daemon(
    args: argparse.Namespace, machine: str | None, env: str,
) -> dict[str, Any]:
    """Ensure a singleton supervisor daemon is running for this (machine, env).

    ``--machine`` names the work's target, not permission to become that host.
    Foreign scopes are no-ops here: the target machine's own session or
    installed service must ensure its scope (#2791).

    Otherwise, checks the supervisor lease first; an explicit target only
    accepts a holder whose status receipt binds that same target to its PID.
    Conflicting or unknown targets are reported without another daemon.
    Best-effort and fail-soft -- a failure to ensure never fails registration.
    """
    from . import remote_dispatch
    from .config import run_dir
    from .single_instance import is_locked, lock_path_for, read_holder_pid
    from .supervisor_registration import supervisor_lease_scope

    if remote_dispatch.is_peer_machine(machine):
        local = remote_dispatch.local_machine()
        print(
            f"supervise register --ensure: scope names machine '{machine}', "
            f"but this host resolves as '{local}' -- not starting a local "
            "supervisor for a different machine's scope. Run --ensure on "
            f"'{machine}' itself (or its own installed supervisor service) "
            "to ensure that scope.",
            file=sys.stderr,
        )
        return {"ensured": False, "reason": "not-local-machine", "local_machine": local}

    scope = supervisor_lease_scope(machine, env)
    try:
        lock_path = lock_path_for(run_dir(), scope)
        if is_locked(lock_path):
            status, error = _read_supervisor_runtime_status(scope)
            return locked_supervisor_status(
                args, scope, status=status, holder=read_holder_pid(lock_path), error=error,
            )
    except OSError:  # noqa: BLE001 -- fail-soft; fall through to a spawn attempt
        pass
    from .client_authority import target_cli_args

    spawned = _spawn_supervisor_daemon_detached(machine, env, target_args=tuple(target_cli_args(args)))
    return {"ensured": spawned, "reason": "spawned" if spawned else "spawn failed"}


@daemon_entrypoint("agent-dispatch-supervisor", source=__file__, purpose="production")
def _cmd_supervise_serve(
    args: argparse.Namespace, *, source_guard: Any = None, source_argv: list[str] | None = None,
    native_source: tuple[Path, Any, Any] | None = None,
) -> int:
    """``supervise serve`` -- run the singleton supervisor daemon (foreground).

    One singleton master per (machine, env) reconciles registered subprocesses
    on each tick.
    """
    if source_guard is None and getattr(args, "source_candidate", None) is not None:
        from .supervisor_source import entry

        return int(entry(args))
    from .supervisor_profile import configure_master_profile, take_master_profile
    profile_binding = take_master_profile(source_argv)
    if native_source is not None:
        _, profile_binding, _ = native_source
    readiness_identity = profile_binding.identity if profile_binding else None
    # Never hold the Copilot plugin payload dir as CWD (Windows locks it against
    # `copilot plugin update`); this daemon is lazy-started and inherits the
    # launching session's CWD. Relocate before the long-lived loop.
    from . import procutil
    from .supervisor_daemon import SupervisorDaemon
    from .supervisor_registration import _self_update_settings, selected_epoch_launcher, supervisor_lease_scope

    procutil.relocate_off_payload()
    # This daemon normally runs headless (pythonw.exe, no console) -- without
    # this, every log.info/log.warning/log.exception call across the package
    # (supervisor.py's recovery paths included) is silently dropped. See
    # logging_setup's module docstring (copilot-extensions#4978).
    configure_file_logging("supervisor")

    machine, env = _registration_scope(args)
    epoch_launcher = selected_epoch_launcher(args, machine, env, native=native_source is not None)
    if machine is None and not getattr(args, "no_declared", False):
        # Fail-loud companion to the fail-closed reconcile: an unidentified host
        # will SKIP every machine-pinned declaration (it cannot confirm membership),
        # so a discovered machine-scoped pool would silently never run. Surface it
        # so the operator can pass --machine (or fix host identity) -- private-downstream-repo
        # #5001.
        print(
            "agent-dispatch supervise serve: WARNING -- could not resolve this "
            "host's machine name; machine-scoped declarations will be SKIPPED "
            "(machine-agnostic ones still run). Pass --machine <alias> to scope "
            "this daemon.",
            file=sys.stderr,
        )

    declared_source: Callable[[], Any] | None = None
    if not getattr(args, "no_declared", False):
        import functools
        from . import registrar_discovery
        from .pool_source_snapshot import read_supervisor_declarations

        registrar_sources = registrar_discovery.RegistrarSources()
        declared_source = functools.partial(
            read_supervisor_declarations,
            registrar_sources,
            legacy=getattr(args, "legacy_env", False),
        )
    elif getattr(args, "legacy_env", False):
        # --no-declared drops pointer discovery but --legacy-env still bridges the
        # legacy env profiles.
        from . import registrar_discovery

        declared_source = registrar_discovery.read_legacy_env_profiles

    from .client_authority import target_cli_args
    from .config import load_config
    _su_enabled, _su_poll, _su_cooldown = _self_update_settings()

    with contextlib.ExitStack() as clients:
        client_options = {"ensure": False, "allow_ssh_failover": False} if native_source is not None else {}
        c = None if source_guard is not None else clients.enter_context(_client(args, **client_options))
        daemon = SupervisorDaemon(
            c,
            machine,
            env,
            launcher=epoch_launcher,
            poll_interval=getattr(args, "interval", 5.0),
            declared_source=declared_source,
            pool_publication_enabled=load_config().pool_publication_enabled,
            # Rebuild the client by re-resolving the coordinator endpoint after a
            # connection failure -- the coordinator's ephemeral port moves on
            # restart, so a cached one would wedge the daemon (#3825).
            client_factory=lambda: (
                _client(args, ensure=False) if source_guard is None and native_source is None
                else _client(args, ensure=False, allow_ssh_failover=False)
            ),
            target_args=tuple(target_cli_args(args)),
            # Live self-update (#2259): default-ON / opt-out via
            # AGENT_DISPATCH_SUPERVISOR_SELF_UPDATE=0. Reuses this process's own
            # sys.argv[1:] to respawn the successor with the identical
            # `supervise serve ...` invocation (flags included), so no manual
            # argv reconstruction can silently drop one.
            self_update_enabled=_su_enabled,
            self_update_poll_interval=_su_poll,
            self_update_cooldown=_su_cooldown,
            self_update_argv=source_argv or (list(sys.argv[1:]) if _su_enabled else None),
        )
        if native_source is None:
            configure_master_profile(daemon, profile_binding)
        admission = None
        if source_guard is not None:
            from .supervisor_source import configure_admission

            admission = configure_admission(
                daemon, args, source_guard, clients,
            )
        publish_native = None
        if native_source is not None:
            from .supervisor_native_source import primary_publisher

            native_root, native_binding, native_guard = native_source
            publish_native = primary_publisher(native_root, native_binding, native_guard, args, daemon, clients)

        def _on_cycle_start(cycle_id: int, started_at: float) -> None:
            def publish_start(cycle: int, timestamp: float) -> None:
                _write_supervisor_cycle_start(
                    supervisor_lease_scope(machine, env), cycle, timestamp,
                    authority_target=_supervisor_authority_target(args),
                    readiness_identity=readiness_identity,
                    first_cycle_failed=getattr(daemon, "first_cycle_failed", False),
                    profile_binding=(
                        profile_binding.preparation() if profile_binding is not None else None
                    ),
                )

            daemon.queue_cycle_start(cycle_id, started_at, publish_start)

        def _on_cycle(summary: Any) -> None:
            def publish_completion(
                completed: Any, cycle_id: int, started_at: float | None,
            ) -> None:
                _write_supervisor_runtime_status(
                    supervisor_lease_scope(machine, env), completed,
                    cycle_id=cycle_id, started_at=started_at,
                )
                if publish_native is not None:
                    publish_native()

            daemon.queue_final_runtime_status(summary, publish_completion)
            changed = summary.started or summary.stopped or summary.restarted or summary.revived
            if changed:
                print(
                    f"supervise serve: started={summary.started} "
                    f"stopped={summary.stopped} restarted={summary.restarted} "
                    f"revived={summary.revived} running={summary.running} "
                    f"backing_off={summary.backing_off}",
                    file=sys.stderr,
                )

        def _on_cycle_failure(cycle_id: int) -> None:
            scope = supervisor_lease_scope(machine, env)
            daemon.queue_cycle_failure(
                cycle_id,
                lambda event_cycle_id: _write_supervisor_cycle_failure(scope, event_cycle_id),
            )

        return int(daemon.serve(
            once=getattr(args, "once", False),
            single_instance=not getattr(args, "no_single_instance", False),
            on_cycle=_on_cycle,
            on_cycle_start=_on_cycle_start,
            on_cycle_failure=_on_cycle_failure,
            on_progress=lambda progress: _write_supervisor_progress(
                supervisor_lease_scope(machine, env), progress,
            ),
            **({"source_admission": admission} if admission is not None else {}),
        ))


def _cmd_supervise_daemon_status(args: argparse.Namespace) -> int:
    """``supervise daemon-status`` -- is a daemon running here, and what would it
    run."""
    from .config import overrides_path, run_dir
    from .overrides import load_overrides, overridden_off_ids
    from .single_instance import is_locked, lock_path_for
    from .supervisor_registration import registration_override_ids, supervisor_lease_scope

    machine, env = _registration_scope(args)
    scope = supervisor_lease_scope(machine, env)
    running = is_locked(lock_path_for(run_dir(), scope))
    with _client(args) as c:
        regs = c.list_registrations(machine=machine, env=env, include_paused=True)
    overrides = load_overrides(overrides_path())
    off = overridden_off_ids(overrides)
    # Annotate each registration with its override state so the overridden-off set
    # is legible right beside what is declared/registered (vision: legibility).
    for reg in regs:
        matching = sorted(registration_override_ids(reg) & off)
        if matching:
            reg["overridden_off"] = True
            reg["override_ids"] = matching
            rec = overrides.get(matching[0]) or {}
            reg["override_reason"] = rec.get("reason")
    return _emit(
        {
            "scope": scope,
            "machine": machine,
            "env": env,
            "running": running,
            "registrations": regs,
            "overrides": overrides,
        }
    )


def _cmd_supervise_override(args: argparse.Namespace) -> int:
    """``supervise override {disable,enable,list}`` -- the operator kill-switch.

    A fast, local, reversible enable/disable veto on a supervised unit (addressed
    by its registration id), applied out of band via the local override store. The
    daemon subtracts overridden-off ids from its desired set on the next reconcile,
    so a disabled unit winds down and stays down until re-enabled -- even across a
    repo re-sync of its declaration.

    ``disable``/``enable`` accept ``--machine <name>`` to apply the override on a
    **different** machine's own store instead: the override store is genuinely
    per-machine (``~/.agent-dispatch/overrides.json`` on whichever host the
    daemon runs), so a cross-machine toggle must run the mutation *on* that
    machine, over SSH, rather than editing a local file that machine never
    reads. ``list`` has no ``--machine`` (Phase 2 scope); it always reports this
    machine's own store.
    """
    from .config import overrides_path
    from .overrides import (
        clear_override,
        load_overrides,
        overridden_off_ids,
        set_override,
    )

    action = getattr(args, "override_command", None)
    machine = getattr(args, "machine", None)
    if action in ("disable", "enable"):
        from . import remote_dispatch

        if remote_dispatch.is_peer_machine(machine):
            argv = remote_dispatch.build_remote_override_argv(
                action, args.id, reason=getattr(args, "reason", None)
            )
            try:
                result = remote_dispatch.browse_remote(str(machine), argv)
            except remote_dispatch.RemoteDispatchUnavailable as exc:
                print(
                    f"agent-dispatch: supervise override {action} on "
                    f"{machine!r} unavailable ({exc})",
                    file=sys.stderr,
                )
                return 2
            if result.stdout:
                sys.stdout.write(result.stdout)
            if result.returncode != 0:
                diagnosis = remote_dispatch.diagnose_remote_failure(
                    str(machine), result.returncode, result.stderr
                )
                print(f"agent-dispatch: {diagnosis}", file=sys.stderr)
            return int(result.returncode)
    path = overrides_path()
    try:
        if action == "disable":
            record = set_override(path, args.id, disabled=True, reason=getattr(args, "reason", None))
            return _emit({"id": args.id, "overridden_off": True, **record})
        if action == "enable":
            cleared = clear_override(path, args.id)
            return _emit({"id": args.id, "overridden_off": False, "cleared": cleared})
    except (OSError, ValueError) as exc:
        print(f"agent-dispatch: supervise override {action} refused; "
              f"override map preserved ({exc})", file=sys.stderr)
        return 2
    # list (default)
    overrides = load_overrides(path)
    off = sorted(overridden_off_ids(overrides))
    return _emit({"path": str(path), "overridden_off": off, "overrides": overrides})


def _cmd_supervise(args: argparse.Namespace) -> int:
    """Run the embody spawn supervisor over the lane (once, or as a loop).

    Subcommands manage durable registrations; the bare command runs their lane.
    """
    sub = getattr(args, "supervise_command", None)
    if sub is not None and getattr(args, "writer_epoch", None) is not None:
        raise SystemExit("agent-dispatch supervise: --writer-epoch selects a single foreground lane")
    if sub == "serve":
        from .supervisor_native_source import serve_entry
        return serve_entry(args)
    handlers: dict[str, Callable[[argparse.Namespace], Any]] = {
        "register": _cmd_supervise_register, "status": _cmd_supervise_status,
        "list": _cmd_supervise_list, "remove": _cmd_supervise_remove,
        "daemon-status": _cmd_supervise_daemon_status, "override": _cmd_supervise_override,
    }
    if handler := handlers.get(str(sub or "")):
        return int(handler(args))

    return int(_run_supervise(args))


@daemon_entrypoint("agent-dispatch-lane", source=__file__, purpose="production")
def _run_supervise(args: argparse.Namespace) -> int:
    configure_file_logging("supervisor")
    from .supervisor_pool_allocator import allocation_enabled, launch_scope
    try:
        managed_scope = launch_scope(args)
    except ValueError as exc:
        print(f"agent-dispatch supervise: {exc}", file=sys.stderr)
        return 2
    from .spawn_factories import make_local_resume
    from .supervisor import (  # type: ignore[attr-defined]
        Supervisor,
        make_embody_spawn,
        make_headless_spawn,
        make_label_routed_spawn,
        make_script_spawn,
        make_redrive_sender,
    )

    all_repos = bool(getattr(args, "all_repos", False))
    repo = None if all_repos else _scope_repo(args)
    if not all_repos and not repo:
        print(_resolve_cli_module()._REPO_UNRESOLVED, file=sys.stderr)
        return 2
    pool = [h for h in (getattr(args, "pool", "") or "").split(",") if h.strip()]
    # Embody backend default is HEADLESS: a dispatched/supervised task is a
    # self-contained, autonomous body that needs no human attach, and headless
    # sidesteps the CLI-start-prompt path entirely. `--embody-backend cli` opts the
    # whole lane back to CLI/mux (attachable); `--embody-backend script` opts the
    # whole lane to a plain deterministic subprocess. Per-label overrides fine-tune
    # either way (`--cli-label` forces CLI when the default is headless/script;
    # `--headless-label` or `--script-label` force those bodies when the default
    # is CLI or one another).
    backend = getattr(args, "embody_backend", None) or "headless"
    headless_labels = [label for label in (getattr(args, "headless_label", None) or []) if label]
    cli_labels = [label for label in (getattr(args, "cli_label", None) or []) if label]
    script_labels = [label for label in (getattr(args, "script_label", None) or []) if label]
    disposable_cli_labels = [
        label for label in (getattr(args, "disposable_cli_label", None) or []) if label
    ]
    idle_nudge_exempt_labels = [
        label for label in (getattr(args, "idle_nudge_exempt_label", None) or []) if label
    ]
    charter = getattr(args, "charter", None)
    if getattr(args, "restricted_worker", None):
        from .restricted_spawn import validate_lane

        validate_lane({
            "restricted_worker": args.restricted_worker, "labels": args.label,
            "embody_backend": backend, "max_concurrent": args.max_concurrent,
            "pool": getattr(args, "pool", None), "cli_labels": cli_labels,
            "script_labels": script_labels, "headless_labels": headless_labels,
            "ci_repair_bindings": getattr(args, "ci_repair_bindings", None),
            "no_pair": getattr(args, "no_pair", False),
        })
    if getattr(args, "ci_repair_bindings", None):
        from .ci_repair_spawn import cli_bindings

        ci_bindings, ci_command = cli_bindings(args.ci_repair_bindings, args.ci_repair_admission_command)
        if getattr(args, "pool", None) or backend != "headless" or cli_labels or script_labels or args.label != ["ci-repair"]:
            raise SystemExit("CI repair bindings require a local label-gated headless lane")
    if charter and (backend in ("cli", "script") or cli_labels or script_labels):
        print("agent-dispatch supervise: --charter requires a fully headless lane.", file=sys.stderr)
        return 2
    from .wake_filter import validate_headless_only_overrides, validate_idle_nudge_interval
    try:
        if not pool:
            validate_headless_only_overrides(
                args, backend=backend, cli_labels=cli_labels, script_labels=script_labels, context="agent-dispatch supervise",
            )
        if getattr(args, "idle_nudge_interval", None) is not None:
            validate_idle_nudge_interval(args.idle_nudge_interval)
    except ValueError as exc:
        print(f"agent-dispatch supervise: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "placement_provider", None) and not pool:
        print("agent-dispatch supervise: --placement-provider requires --pool", file=sys.stderr)
        return 2
    from .core_v2.lane_runner import can_run_local_headless_lane_v2, run_local_headless_lane_v2

    if can_run_local_headless_lane_v2(args, repo=repo, managed_scope=managed_scope):
        return run_local_headless_lane_v2(
            args, repo=repo, emit=_emit, managed_scope=managed_scope
        )
    if getattr(args, "writer_epoch", None) is not None:
        raise SystemExit("agent-dispatch supervise: an owner-selected writer epoch requires a local headless v2 lane")
    capacity_gate = None
    redrive_fn = None
    spawn_fn: SpawnFn
    if pool:
        from .supervise_fleet_lane import build_fleet_lane

        lane = build_fleet_lane(
            args, pool, route=_spawn_route, backend=backend, all_repos=all_repos,
            headless_labels=headless_labels, cli_labels=cli_labels,
            script_labels=script_labels, disposable_cli_labels=disposable_cli_labels,
        )
        if isinstance(lane, int):
            return lane
        spawn_fn, capacity_gate = lane.spawner, lane.spawner.can_spawn
        _preflight_agent: str | None = lane.preflight_agent
        _preflight_pool: list[str] | None = lane.preflight_pool
    else:
        # Local (non-fleet) spawn: hand the worker its coordinator routing intent
        # (discovery for the default local coordinator, or the --shared moniker);
        # a raw --url is refused here (a spawned local body must not be pinned to a
        # raw, possibly-dynamic endpoint).
        route = _spawn_route(args)
        redrive_fn = make_redrive_sender(route=route)
        headless_spawn = make_headless_spawn(
            agent=getattr(args, "headless_agent", None) or "task-worker",
            charter=getattr(args, "charter", None), model=getattr(args, "model", None),
            reasoning_effort=getattr(args, "reasoning_effort", None),
            route=route, all_repos=all_repos, no_pair=bool(getattr(args, "no_pair", False)),
        )
        if getattr(args, "restricted_worker", None):
            from .restricted_spawn import make_spawn

            headless_spawn = make_spawn(args.restricted_worker, charter=charter)
        if getattr(args, "ci_repair_bindings", None):
            from .ci_repair_spawn import make_ci_repair_spawn

            headless_spawn = make_ci_repair_spawn(
                ci_bindings, route=route, admission_command=ci_command,
            )
        script_spawn = make_script_spawn(
            route=route,
            all_repos=all_repos,
        )
        embody_spawn = make_embody_spawn(
            verify_timeout=getattr(args, "verify_timeout", 0) or 0, route=route,
            all_repos=all_repos, no_pair=bool(getattr(args, "no_pair", False)),
            charter=getattr(args, "charter", None),
        )
        watched = set(args.label or [])
        disposable = set(disposable_cli_labels)
        if disposable - watched:
            print(
                "agent-dispatch supervise: every --disposable-cli-label must "
                "also be watched by --label.",
                file=sys.stderr,
            )
            return 2
        exempt = set(idle_nudge_exempt_labels)
        if exempt - watched:
            print(
                "agent-dispatch supervise: every --idle-nudge-exempt-label "
                "must also be watched by --label.",
                file=sys.stderr,
            )
            return 2
        if backend == "cli":
            default_spawn = embody_spawn
            overrides = {label: headless_spawn for label in headless_labels}
            overrides.update({label: script_spawn for label in script_labels})
            routed_parts = []
            if headless_labels:
                routed_parts.append(f"headless-ACP for label(s): {', '.join(headless_labels)}")
            if script_labels:
                routed_parts.append(f"script for label(s): {', '.join(script_labels)}")
            routed_note = (
                "CLI embody; " + "; ".join(routed_parts)
                if routed_parts
                else "CLI embody (all watched labels)"
            )
        elif backend == "script":
            default_spawn = script_spawn
            overrides = {label: embody_spawn for label in cli_labels}
            overrides.update({label: headless_spawn for label in headless_labels})
            routed_parts = []
            if cli_labels:
                routed_parts.append(f"CLI for label(s): {', '.join(cli_labels)}")
            if headless_labels:
                routed_parts.append(f"headless-ACP for label(s): {', '.join(headless_labels)}")
            routed_note = (
                "script embody; " + "; ".join(routed_parts)
                if routed_parts
                else "script embody (all watched labels)"
            )
        else:
            # Headless-default lane (the default): CLI/script are the per-label opt-out.
            default_spawn = headless_spawn
            overrides = {label: embody_spawn for label in cli_labels}
            overrides.update({label: script_spawn for label in script_labels})
            routed_parts = []
            if cli_labels:
                routed_parts.append(f"CLI for label(s): {', '.join(cli_labels)}")
            if script_labels:
                routed_parts.append(f"script for label(s): {', '.join(script_labels)}")
            routed_note = (
                "headless-ACP embody; " + "; ".join(routed_parts)
                if routed_parts
                else "headless-ACP embody (all watched labels)"
            )
        spawn_fn = (
            make_label_routed_spawn(default_spawn, overrides=overrides)
            if overrides
            else default_spawn
        )
        print(f"agent-dispatch supervise: {routed_note}", file=sys.stderr)
        # A local lane is headless when the default backend is headless, or when a
        # non-headless default routes a subset of labels to a headless body.
        _headless_active = backend == "headless" or bool(headless_labels)
        _preflight_agent = (
            (getattr(args, "headless_agent", None) or "task-worker") if _headless_active else None
        )
        if getattr(args, "ci_repair_bindings", None):
            _preflight_agent = None  # Task-selected venues have their own admission probe.
        if getattr(args, "restricted_worker", None):
            _preflight_agent = None  # The exact prepared provider target does not exist until claim.
        _preflight_pool = None
    # Best-effort, fail-loud preflight: warn (never block) when the headless
    # embody agent isn't registered with agent-bridge on the host(s) where a body
    # will actually spawn -- turning a silent dead-letter (the classic bogus
    # `task-worker` default) into a diagnosable startup warning. Skipped for
    # `--once` so hot one-shot/cron polls stay cheap and side-effect-free.
    if not args.once and _preflight_agent:
        from . import bridge

        for _warning in bridge.preflight_headless_agent(_preflight_agent, pool=_preflight_pool):
            print(_warning, file=sys.stderr)
    from .client import ResolvingDispatchClient

    with ResolvingDispatchClient(lambda: _client(args, ensure=False)) as resolving:
        c = cast("DispatchClient", resolving)
        evaluator = None
        spec_path = getattr(args, "evaluator", None)
        if spec_path:
            from .producers.evaluator import EvaluatorError, load_registration_evaluator

            try:
                evaluator = load_registration_evaluator(
                    {
                        "evaluator": spec_path,
                        "evaluator_ref": getattr(args, "evaluator_ref", None),
                    }
                )
            except (OSError, ValueError, EvaluatorError) as exc:
                print(f"agent-dispatch supervise: bad --evaluator spec: {exc}", file=sys.stderr)
                return 2
            print(
                "agent-dispatch supervise: evaluator pass enabled -- advancing "
                "terminal tasks across the loop",
                file=sys.stderr,
            )
        from .core_v2.lane_runner import mixed_v2_reconciler
        from .loop_governance import LoopGovernance
        from .wake_filter import wake_filter_from_args

        lane_gov = LoopGovernance()
        try:
            wake_filter_fn = wake_filter_from_args(args)
        except ValueError as exc:
            print(f"agent-dispatch supervise: {exc}", file=sys.stderr)
            return 2
        try:
            mixed_ctx = mixed_v2_reconciler(args, repo=repo, managed_scope=managed_scope, base_capacity_gate=capacity_gate, governance=lane_gov)
            with mixed_ctx as (v2_reconcile, eff_capacity_gate):
                sup = Supervisor(
                    c, machine=_registration_scope(args)[0], spawn_fn=spawn_fn, repo=repo,
                    labels=args.label or None, reject_labels=getattr(args, "reject_label", None),
                    max_concurrent=args.max_concurrent, max_attempts=args.max_attempts,
                    label_max_attempts=_parse_label_max_attempts(getattr(args, "label_max_attempts", None)),
                    heartbeat=not args.no_heartbeat, publish_activity=True,
                    reactive=(not bool(getattr(args, "no_reactive", False)) and not bool(args.once)),
                    reactive_interval=getattr(args, "reactive_interval", 2.0) or 2.0,
                    supervisor_id=getattr(args, "supervisor_id", None),
                    pool_instance=(args.supervisor_id, *managed_scope) if managed_scope else None,
                    pool_allocation_enabled=allocation_enabled(),
                    disposable_cli_labels=disposable_cli_labels,
                    idle_nudge_exempt_labels=idle_nudge_exempt_labels,
                    idle_nudge_interval=getattr(args, "idle_nudge_interval", None),
                    local_resume_fn=make_local_resume(
                        model=getattr(args, "model", None),
                        reasoning_effort=getattr(args, "reasoning_effort", None),
                    ),
                    wake_filter_fn=wake_filter_fn, capacity_gate=eff_capacity_gate,
                    evaluator=evaluator, redrive_fn=redrive_fn,
                    evaluator_ref=getattr(args, "evaluator_ref", None),
                    reserving_timeout=max(600.0, float(getattr(args, "verify_timeout", 0) or 0) + 120.0),
                    dormant_grace_seconds=0.0 if args.once else _dormant_grace_seconds(),
                )
                sup._governance = lane_gov
                if args.once:
                    spawned = sup.poll_once()
                    v2_reconcile()
                    from .supervisor_relevance_finalize_first import drain as drain_finalize_first

                    return _emit({"spawned": spawned, "finalize_first": drain_finalize_first(sup)})

                def _on_cycle(spawned: list[str]) -> None:
                    v2_reconcile()
                    if spawned:
                        print(f"agent-dispatch supervise: spawned {len(spawned)} task(s): {', '.join(spawned)}", file=sys.stderr)

                profile = os.environ.pop("AGENT_DISPATCH_SUPERVISOR_PROFILE", None)
                profile_generation = os.environ.pop("AGENT_DISPATCH_SUPERVISOR_PROFILE_GENERATION", None)
                if profile:
                    from .supervisor_lane_status import serve_classic

                    serve_classic(sup, args.interval, Path(profile), profile_generation, _on_cycle)
                else:
                    sup.serve(interval=args.interval, on_cycle=_on_cycle)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
    return 0
