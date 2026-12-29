"""Registration-set and process-spec primitives for the supervisor daemon.

Split out of ``supervisor_daemon.py`` (which now holds only the
``SupervisorDaemon`` class itself) purely to keep both modules under their
line-count ceiling as the repo grows. Everything here is pure/stateless --
fingerprinting a registration, diffing a desired set against what is
currently running, building a subprocess command line for a unit, and the
launcher/handle protocols the daemon spawns processes through -- with no
dependency on the daemon class. ``supervisor_daemon.py`` re-imports every
name here (see its own header) so existing ``from .supervisor_daemon
import ...`` call sites and tests are unaffected by the split.
"""

from __future__ import annotations

from agent_procutil.daemon_instances import DaemonInstanceSpec, spawn_instance
from pathlib import Path

import argparse
import json
import os
import platform
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from .companion import CompanionResolution
from .procutil import no_window_kwargs
from .registrations import RegistrationKind, has_placement_provider


class UnsupportedKind(RuntimeError):
    """A registration whose kind the daemon cannot yet run in a subprocess."""


def registration_scope(
    args: argparse.Namespace, *, env: Mapping[str, str] | None = None,
) -> tuple[str | None, str]:
    """Resolve the existing pool override or the master's machine/environment."""
    from .supervisor_pool_allocator import launch_scope
    from . import remote_dispatch

    if scope := launch_scope(args):
        return scope
    machine = getattr(args, "machine", None) or remote_dispatch.local_machine()
    source_env = os.environ if env is None else env
    env_name = getattr(args, "env", None) or source_env.get("AGENT_DISPATCH_ENV") or "default"
    return machine, env_name


def _is_connection_error(exc: BaseException) -> bool:
    """True if ``exc`` is a network-level failure reaching the coordinator.

    Distinguishes "couldn't connect" (a moved/dead ephemeral port -- rebuild the
    client and re-resolve the rendezvous file) from a *live* coordinator returning
    an HTTP error (a :class:`~agent_dispatch.client.DispatchError`, which is a
    plain ``RuntimeError`` and must NOT trigger a reconnect). Covers builtin
    socket errors and, when installed, ``httpx`` transport errors
    (``ConnectError``/``ConnectTimeout``/``ReadError`` all subclass
    ``httpx.TransportError``).
    """
    if isinstance(exc, OSError):
        # ConnectionError and TimeoutError are OSError subclasses -- a refused,
        # reset, or timed-out socket to a moved/dead coordinator port.
        return True
    try:
        import httpx
    except Exception:  # pragma: no cover -- httpx is a hard dep in practice
        return False
    return isinstance(exc, httpx.TransportError)


def _is_coordinator_demoted(exc: BaseException) -> bool:
    """True when a draining coordinator explicitly reports it lost active route ownership."""
    from .client_errors import DispatchError

    return (
        isinstance(exc, DispatchError)
        and exc.status_code == 503
        and exc.detail == "coordinator does not own the active route"
    )


def supervisor_lease_scope(machine: str | None, env: str) -> str:
    """The single-instance election scope for a host's supervisor daemon."""
    return f"supervisor:{machine or 'local'}:{env or 'default'}"


# Live self-update: the daemon notices its own running version has been
# superseded by a newer, fully-installed one (the ``current-version`` marker --
# see ``self_update.py``, shared with the coordinator's own analogous loop in
# ``coordinator.py``) and hands off to it by spawning a successor daemon from
# that version's interpreter, then exiting.
#
# Unlike the coordinator, the daemon has no HTTP routing table or in-flight
# request to race: ``reconcile_once`` runs to completion before the next tick,
# so every tick boundary is already a safe cutover point and no confirmation
# counter is needed -- ``stale_target`` itself already fails safe on a torn
# marker or an incomplete slot.
#
# Default-ON / opt-out, like the coordinator's generation self-retire
# (``AGENT_DISPATCH_SELF_RETIRE``) and, since it has since soaked too, the
# coordinator's own self-update loop. There is no operator-facing protocol in
# this harness's launch paths to set an opt-in env var before a daemon's
# first boot, so an opt-in flag here would simply never get flipped and the
# gap in #2259 would persist unfixed for everyone.
# ``AGENT_DISPATCH_SUPERVISOR_SELF_UPDATE=0`` (or false/no/off) is the escape
# hatch. Deliberately a *separate* flag from the coordinator's
# ``AGENT_DISPATCH_SELF_UPDATE`` -- one arms the coordinator's routing-table
# cutover, the other this daemon's respawn; sharing a flag would couple two
# independently-controllable mechanisms. Validated end-to-end (real process
# spawn, real single-instance lease handoff) by the clean-room
# ``agent-dispatch-supervisor-self-update`` scenario before defaulting on.
_SELF_UPDATE_DEFAULT_POLL_S = 60.0
_SELF_UPDATE_DEFAULT_COOLDOWN_S = 900.0
#: Distinct exit code ``serve()`` returns after handing off to a spawned
#: successor -- lets an external supervisor loop (if one is watching exit
#: codes) tell an intentional version handoff apart from a crash, though the
#: primary mechanism is the spawn itself, not this code.
SELF_UPDATE_EXIT_CODE = 42


def _self_update_settings() -> tuple[bool, float, float]:
    """``(enabled, poll_seconds, cooldown_seconds)`` for the daemon's own
    self-update loop.

    ``enabled`` is True (default-ON / opt-out) unless
    ``AGENT_DISPATCH_SUPERVISOR_SELF_UPDATE`` is explicitly falsy
    (``0``/``false``/``no``/``off``) -- when disabled, the check never runs (see
    ``self_update_enabled`` on ``SupervisorDaemon``). Poll cadence and the
    cooldown between spawn attempts (so a spawn that fails to land isn't
    retried every tick) are overridable via
    ``AGENT_DISPATCH_SUPERVISOR_SELF_UPDATE_POLL_S`` and
    ``AGENT_DISPATCH_SUPERVISOR_SELF_UPDATE_COOLDOWN_S``. A value that fails to
    parse, or parses to a non-finite float (``nan``/``inf``), falls back to the
    default.
    """
    import math
    import os

    enabled = os.environ.get(
        "AGENT_DISPATCH_SUPERVISOR_SELF_UPDATE", ""
    ).strip().lower() not in ("0", "false", "no", "off")
    try:
        poll = float(
            os.environ.get("AGENT_DISPATCH_SUPERVISOR_SELF_UPDATE_POLL_S", "")
            or _SELF_UPDATE_DEFAULT_POLL_S
        )
        if not math.isfinite(poll):
            raise ValueError(poll)
        poll = max(1.0, poll)
    except ValueError:
        poll = _SELF_UPDATE_DEFAULT_POLL_S
    try:
        cooldown = float(
            os.environ.get("AGENT_DISPATCH_SUPERVISOR_SELF_UPDATE_COOLDOWN_S", "")
            or _SELF_UPDATE_DEFAULT_COOLDOWN_S
        )
        if not math.isfinite(cooldown):
            raise ValueError(cooldown)
        cooldown = max(0.0, cooldown)
    except ValueError:
        cooldown = _SELF_UPDATE_DEFAULT_COOLDOWN_S
    return enabled, poll, cooldown


def _spawn_self_update_successor(
    python_path: Any,
    respawn_argv: list[str],
    *,
    profile_binding: Mapping[str, str] | None = None,
    base_env: Mapping[str, str] | None = None,
) -> None:
    """Fire-and-forget spawn of a successor daemon from *python_path*.

    ``python_path`` is the newer version's own interpreter (resolved by
    :func:`agent_dispatch.self_update.stale_target`); ``respawn_argv`` is this
    process's own ``sys.argv[1:]`` (the exact ``supervise serve ...`` CLI
    invocation, flags included), so the successor reconciles the identical
    scope this daemon was reconciling -- reusing this argv, rather than
    rebuilding one from parsed options, is what guarantees no flag (e.g.
    ``--machine``) is silently dropped.

    Does **not** itself swallow failures -- a bad *python_path* or a
    ``Popen``/exec error raises straight out of this function; the caller
    catches and logs it. Uses ``breakaway=True`` so the successor survives a
    Job-contained launch mode (this daemon may itself live in a Windows Job the
    OS can tear down as a whole tree when this process exits) -- mirrors
    ``coordinator._spawn_self_deploy``.

    Scrubs ``PYTHONPATH``/``PYTHONHOME`` from the child's environment before
    spawning. Unlike the coordinator's one-shot ``deploy`` (which exits after a
    single cutover), this loop re-evaluates the same staleness check on every
    successor -- if either var leaked in from this (stale) process and caused
    ``-m agent_dispatch`` to resolve the *old* package from the new
    interpreter, the successor would see itself as still-stale and spawn
    another successor, unbounded. The versioned slot's own interpreter already
    resolves its own site-packages without either var set.
    """
    import os
    from pathlib import Path

    from .procutil import spawn_dispatch_daemon

    cmd = [python_path, "-m", "agent_dispatch", *respawn_argv]
    source_env = os.environ if base_env is None else base_env
    env = {
        k: v for k, v in source_env.items() if k not in ("PYTHONPATH", "PYTHONHOME")
    }
    if profile_binding is not None:
        env.update(profile_binding)
    # Never the caller's ambient cwd: this respawned successor is a long-lived
    # supervised daemon that may outlive whatever checkout the current (stale)
    # process was running from. Console children: it embodies workers through
    # console programs, which inherit its one hidden console (see
    # docs/patterns/windows-background-process-launch.md).
    spawn_dispatch_daemon(
        cmd,
        log_name="logs/supervisor-successor.log",
        env=env,
        cwd=Path(os.path.expanduser("~")),
    )


def _spec_fingerprint(reg: dict[str, Any]) -> str:
    """A stable fingerprint of a registration's runtime-relevant identity.

    Changes only when the ``kind``, ``spec``, or explicit runtime revision
    changes, so a reconcile restarts a unit exactly when its definition changed
    -- not on unrelated ``updated_at`` churn.
    """
    if reg.get("managed_launch_digest"):
        return str(reg["managed_launch_digest"])
    spec = dict(reg.get("spec") or {})
    spec.pop("reactive", None)
    spec.pop("reactive_interval", None)
    spec.pop("pool_definition", None)
    runtime_revision = reg.get("runtime_revision")
    return json.dumps(
        {
            "kind": reg.get("kind"),
            "spec": spec,
            "runtime_revision": runtime_revision,
            "companion_runtime": reg.get("companion_runtime"),
        },
        sort_keys=True,
        default=str,
    )


def _runtime_equivalence_fingerprint(reg: dict[str, Any]) -> str:
    """Fingerprint effective behavior, filling omitted lane defaults."""
    kind = str(reg.get("kind") or "")
    spec = dict(reg.get("spec") or {})
    spec.pop("reactive", None)
    spec.pop("reactive_interval", None)
    spec.pop("pool_definition", None)
    if kind in {*RegistrationKind.LANES, RegistrationKind.EVALUATOR}:
        defaults = {
            "labels": [],
            "max_concurrent": 1,
            "max_attempts": 3,
            "label_max_attempts": {},
            "interval": 30.0,
            "heartbeat": True,
            "verify_timeout": 0,
            "embody_backend": "headless",
            "headless_labels": [],
            "cli_labels": [],
            "script_labels": [],
            "disposable_cli_labels": [],
            "idle_nudge_exempt_labels": [],
            "headless_agent": "task-worker",
            "no_pair": False,
        }
        for key, value in defaults.items():
            if spec.get(key) is None:
                spec[key] = value
        for key in (
            "labels",
            "headless_labels",
            "cli_labels",
            "script_labels",
            "disposable_cli_labels",
            "idle_nudge_exempt_labels",
        ):
            spec[key] = sorted(set(spec.get(key) or []))
        for key in ("interval",):
            try:
                spec[key] = float(spec[key])
            except (TypeError, ValueError):
                pass
        for key in ("max_concurrent", "max_attempts", "verify_timeout"):
            try:
                spec[key] = int(spec[key])
            except (TypeError, ValueError):
                pass
        spec["no_pair"] = bool(spec.get("no_pair"))
        label_attempts = {}
        for key, value in (spec.get("label_max_attempts") or {}).items():
            try:
                label_attempts[str(key)] = int(value)
            except (TypeError, ValueError):
                label_attempts[str(key)] = value
        spec["label_max_attempts"] = label_attempts
    return json.dumps(
        {"kind": kind, "spec": spec},
        sort_keys=True,
        default=str,
    )


def registration_logical_ids(reg: dict[str, Any]) -> set[str]:
    """Stable names that can identify one unit across legacy/direct sources."""

    result = {
        str(value)
        for value in (reg.get("logical_id"), reg.get("id"))
        if value not in (None, "")
    }
    spec = reg.get("spec") or {}
    for key in ("id", "name"):
        if spec.get(key) not in (None, ""):
            result.add(str(spec[key]))
    schedules = spec.get("schedules")
    if isinstance(schedules, list) and schedules and isinstance(schedules[0], dict):
        if schedules[0].get("id") not in (None, ""):
            result.add(str(schedules[0]["id"]))
    return result


def registration_override_logical_ids(reg: dict[str, Any]) -> set[str]:
    """Logical names suitable for an override token, excluding the concrete id."""
    return registration_logical_ids(reg) - {str(reg.get("id") or "")}


def registration_override_ids(reg: dict[str, Any]) -> set[str]:
    """Concrete and logical override tokens that apply to one registration."""
    from .overrides import logical_override_id

    owner = str(reg.get("owner") or "local")
    return {
        str(reg.get("id") or ""),
        *(
            logical_override_id(owner, logical_id)
            for logical_id in registration_override_logical_ids(reg)
        ),
    } - {""}


@dataclass
class DesiredRegistrationSet:
    """One reconciled desired set plus source-migration diagnostics."""

    registrations: dict[str, dict[str, Any]] = field(default_factory=dict)
    deduplicated: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    replacements: dict[str, str] = field(default_factory=dict)


def _pool_policy_equivalent(direct: dict[str, Any], declared: dict[str, Any]) -> bool:
    """Never let runtime-equivalent launch flags erase an explicit pool policy."""
    spec = direct.get("spec") or {}
    if "pool_definition" not in direct and "pool_definition" not in spec:
        return True
    from .pool_instances import PoolDefinitionError, PoolInstanceDefinition

    try:
        left = PoolInstanceDefinition.from_registration(direct).to_dict()
        right = PoolInstanceDefinition.from_registration(declared).to_dict()
    except PoolDefinitionError:
        return False
    left.pop("registration_id")
    right.pop("registration_id")
    return left == right


def merge_registration_sources(
    direct: Iterable[dict[str, Any]], declared: Iterable[dict[str, Any]]
) -> DesiredRegistrationSet:
    """Merge direct and declared registrations without duplicate children.

    An equivalent declaration supersedes a legacy/direct row while it is present;
    the row is retained in the coordinator store so removing the declaration
    restores it.  Same-logical-name entries with different specs are both kept and
    reported rather than silently choosing one.
    """

    direct_regs = list(direct)
    declared_regs = list(declared)
    result = DesiredRegistrationSet(
        registrations={reg["id"]: reg for reg in direct_regs}
    )
    for declared_reg in declared_regs:
        declared_fp = _runtime_equivalence_fingerprint(declared_reg)
        declared_ids = registration_logical_ids(declared_reg)
        for direct_reg in direct_regs:
            direct_id = direct_reg["id"]
            if direct_id not in result.registrations:
                continue
            if (
                _runtime_equivalence_fingerprint(direct_reg) == declared_fp
                and _pool_policy_equivalent(direct_reg, declared_reg)
            ):
                result.registrations.pop(direct_id, None)
                result.deduplicated.append(direct_id)
                result.replacements[direct_id] = declared_reg["id"]
                continue
            shared = sorted(declared_ids & registration_logical_ids(direct_reg))
            if shared:
                result.conflicts.append(
                    f"{direct_id} <> {declared_reg['id']} "
                    f"(logical unit {shared[0]!r}; specs differ)"
                )
        result.registrations[declared_reg["id"]] = declared_reg
    result.deduplicated = sorted(set(result.deduplicated))
    result.conflicts = sorted(set(result.conflicts))
    return result


def _lane_flags(spec: dict[str, Any]) -> list[str]:
    """The ``supervise`` lane flags shared by the supervised-lane and evaluator
    kinds (both drive the embody supervisor loop over a lane)."""
    argv: list[str] = []
    if spec.get("all_repos"):
        argv.append("--all-repos")
    elif spec.get("repo"):
        argv += ["--repo", str(spec["repo"])]
    for label in spec.get("labels", []) or []:
        argv += ["--label", str(label)]
    for label in spec.get("reject_labels", []) or []:
        argv += ["--reject-label", str(label)]
    argv += ["--max-concurrent", str(spec.get("max_concurrent", 1))]
    argv += ["--max-attempts", str(spec.get("max_attempts", 3))]
    for k, v in (spec.get("label_max_attempts") or {}).items():
        argv += ["--label-max-attempts", f"{k}={v}"]
    # Embody backend + per-label overrides (headless is the default; emit the flag
    # only when a spec pins a non-default body so older store-backed specs stay
    # byte-stable).
    if spec.get("embody_backend"):
        argv += ["--embody-backend", str(spec["embody_backend"])]
    for label in spec.get("headless_labels", []) or []:
        argv += ["--headless-label", str(label)]
    for label in spec.get("cli_labels", []) or []:
        argv += ["--cli-label", str(label)]
    for label in spec.get("script_labels", []) or []:
        argv += ["--script-label", str(label)]
    for label in spec.get("disposable_cli_labels", []) or []:
        argv += ["--disposable-cli-label", str(label)]
    for label in spec.get("idle_nudge_exempt_labels", []) or []:
        argv += ["--idle-nudge-exempt-label", str(label)]
    if spec.get("idle_nudge_interval") is not None:
        argv += ["--idle-nudge-interval", str(spec["idle_nudge_interval"])]
    if spec.get("wake_filter"):
        argv += ["--wake-filter-command", json.dumps(list(spec["wake_filter"]))]
    if spec.get("no_pair"):
        argv.append("--no-pair")
    # Fleet dispatch: fan bodies across a pool of remote hosts, each driving the
    # origin task back over SSH. Mirrors ``ProfileDeclaration.to_supervise_args``;
    # emitted from spec["fleet"] (which declaration_to_spec now carries). Absent for
    # a non-fleet lane, so store-backed / non-fleet registrations are unaffected.
    fleet = spec.get("fleet") or {}
    if fleet.get("pool"):
        argv += ["--pool", ",".join(str(h) for h in fleet["pool"])]
        if fleet.get("origin"):
            argv += ["--origin", str(fleet["origin"])]
        if fleet.get("headless"):
            argv.append("--headless")
        if fleet.get("placement_provider") is not None:
            from .fleet_placement import PlacementConfigError, declaration_argv

            try:
                argv += declaration_argv(fleet["placement_provider"], [str(h) for h in fleet["pool"]])
            except PlacementConfigError as exc:
                raise UnsupportedKind(str(exc)) from exc
    elif fleet.get("placement_provider") is not None:
        raise UnsupportedKind("fleet.placement_provider requires a non-empty fleet.pool")
    if spec.get("headless_agent"):
        argv += ["--headless-agent", str(spec["headless_agent"])]
    if spec.get("restricted_worker") is not None:
        from .restricted_spawn import validate_lane

        validate_lane(spec)
        argv += ["--restricted-worker", json.dumps(spec["restricted_worker"])]
    if spec.get("charter"):
        argv += ["--charter", str(spec["charter"])]
    if spec.get("model"):
        argv += ["--model", str(spec["model"])]
    if spec.get("reasoning_effort"):
        argv += ["--reasoning-effort", str(spec["reasoning_effort"])]
    if spec.get("ci_repair_bindings") is not None:
        from .ci_repair_spawn import validate_admission_command, validate_bindings

        try:
            validate_bindings(spec["ci_repair_bindings"])
            validate_admission_command(spec.get("ci_repair_admission_command"))
        except ValueError as exc:
            raise UnsupportedKind(str(exc)) from exc
        argv += ["--ci-repair-bindings", json.dumps(spec["ci_repair_bindings"])]
        argv += ["--ci-repair-admission-command", json.dumps(spec["ci_repair_admission_command"])]
    argv += ["--interval", str(spec.get("interval", 30.0))]
    # Full supervise surface (a declaration is a lossless superset of the legacy env
    # profile): these keys are absent in older store-backed specs -- emitted only
    # when present, so existing supervised-lane registrations are unaffected.
    if spec.get("heartbeat") is False:
        argv.append("--no-heartbeat")
    if spec.get("reactive") is False:
        argv.append("--no-reactive")
    if spec.get("reactive_interval") is not None:
        argv += ["--reactive-interval", str(spec["reactive_interval"])]
    if spec.get("verify_timeout"):
        argv += ["--verify-timeout", str(spec["verify_timeout"])]
    return argv


def build_command(
    reg: dict[str, Any],
    *,
    python: str | None = None,
    materialize: Callable[[str, dict[str, Any]], str] | None = None,
    target_args: tuple[str, ...] = (),
) -> list[str]:
    """Build the subprocess argv that runs one registration.

    Each **kind** maps to an ``agent-dispatch`` runtime the daemon drives:

    - ``supervised-lane`` -> the embody supervisor loop (``supervise`` + lane flags);
    - ``evaluator``      -> a coordinator-owned registration consulted on
      explicit verification triggers; no daemon subprocess is launched for it;
    - ``schedule``       -> the timer producer (``schedule serve``) over a
      one-entry spec materialized to a file (a *self-run emitter*, dedup-keyed
      ``sched:<id>:<epoch>`` by the producer);
    - ``emitter``        -> either a periodic command emitter (``emitter serve``)
      or the legacy reactive producer (``webhook``), over a materialized config.

    Kinds that carry an inline spec dict need a ``materialize(name, spec) -> path``
    callback (the daemon supplies one that writes a per-registration file);
    building such a command without it raises. An unknown kind raises
    :class:`UnsupportedKind`.
    """
    kind = reg.get("kind")
    spec = reg.get("spec") or {}
    base = [python or sys.executable, "-m", "agent_dispatch", *target_args]

    def _need_materialize(name: str, payload: dict[str, Any]) -> str:
        if materialize is None:
            raise UnsupportedKind(
                f"registration kind {kind!r} needs a spec file but no materializer "
                "was provided"
            )
        return materialize(name, payload)

    if kind in RegistrationKind.LANES:
        # The placement requirement travels only under its own kind, which a
        # pre-placement daemon refuses as unknown; never run either mismatch.
        if has_placement_provider(spec) != (kind == RegistrationKind.PLACED_LANE):
            raise UnsupportedKind(
                "fleet.placement_provider requires, and is required by, the "
                f"{RegistrationKind.PLACED_LANE!r} kind"
            )
        scope = []
        if reg.get("machine") and reg.get("env"):
            scope = ["--registration-machine", str(reg["machine"]), "--registration-env", str(reg["env"])]
        return base + [
            "supervise",
            "--supervisor-id",
            str(reg["id"]),
            *scope,
            *_lane_flags(spec),
        ]

    if kind == RegistrationKind.EVALUATOR:
        raise UnsupportedKind(
            "evaluator registrations are coordinator-owned and do not launch a daemon process"
        )

    if kind == RegistrationKind.SCHEDULE:
        entry = spec.get("schedules") and spec or {"schedules": [spec]}
        path = _need_materialize("schedule", entry)
        argv = base + ["schedule", "serve", path]
        if spec.get("interval") or (isinstance(entry, dict) and entry.get("interval")):
            argv += ["--interval", str(spec.get("interval") or entry.get("interval"))]
        return argv

    if kind == RegistrationKind.EMITTER:
        path = _need_materialize("emitter", spec)
        if (
            "command" in spec
            or "repository_issue_loop" in spec
            or "effort_driver_loop" in spec
            or "ci_repair" in spec
            or "pr_service_reviewer" in spec
        ):
            holder = str(reg.get("machine") or platform.node() or "local")
            return base + [
                "emitter", "serve", path, "--holder", holder,
                *(["--registration-id", str(reg["id"])] if spec.get("relevance") is not None else []),
            ]
        argv = base + ["webhook", "--config", path]
        argv += ["--host", str(spec.get("host", "127.0.0.1"))]
        argv += ["--port", str(spec.get("port", 9331))]
        return argv

    raise UnsupportedKind(
        f"daemon cannot run registration kind {kind!r}; skipping"
    )


class ProcHandle(Protocol):
    """The minimal subprocess interface the daemon drives (``subprocess.Popen``
    satisfies it; tests inject a fake)."""

    def poll(self) -> int | None: ...
    def terminate(self) -> None: ...
    def wait(self, timeout: float | None = None) -> int: ...


class Launcher(Protocol):
    """Starts a registration's subprocess and returns its handle."""

    def launch(self, reg: dict[str, Any], cmd: list[str]) -> ProcHandle: ...


def settle_exited_registration_instance(proc: object) -> None:
    """Best-effort settle the instance record of an already-exited registration child."""
    receipt = getattr(proc, "instance_receipt", None)
    if receipt is None:
        return
    from agent_procutil.daemon_instances import cleanup_instance

    try:
        cleanup_instance(receipt, terminate=False)
    except Exception:
        pass


def _emitter_entitled_to_local_control_command(
    reg: Mapping[str, Any],
    cmd: Sequence[str],
    env: Mapping[str, str],
    *,
    root: Path | None = None,
) -> bool:
    """True only for local relevance-enabled ``emitter serve`` registrations needing control authority."""
    from .install_paths import CONTROL_TOKEN_COMMAND_ENV, _get_env_key, normalized_path

    if sys.platform != "win32" and not sys.platform.startswith("linux"):
        return False
    if reg.get("kind") != RegistrationKind.EMITTER:
        return False
    spec = reg.get("spec")
    if not isinstance(spec, dict) or not isinstance(spec.get("relevance"), dict):
        return False
    reg_id = reg.get("id")
    if not isinstance(reg_id, str) or not reg_id.strip():
        return False
    from .producers.emitter import EmitterError
    from .producers.emitter_relevance import validate_config as validate_relevance
    from .registrar import RegistrarError

    try:
        validate_relevance(spec)
    except (EmitterError, RegistrarError, OverflowError, ValueError, TypeError):
        return False
    # Parse CLI arguments after ``-m agent_dispatch`` (or direct executable).
    tokens = list(cmd)
    if not tokens:
        return False
    idx = 1
    if "-m" in tokens:
        mod_idx = tokens.index("-m")
        if mod_idx + 1 >= len(tokens) or tokens[mod_idx + 1] != "agent_dispatch":
            return False
        idx = mod_idx + 2
    # Walk top-level options before subcommand; refuse shared/explicit-URL/explicit-token invocations.
    explicit_local_cli = False
    while idx < len(tokens) and tokens[idx].startswith("-"):
        flag = tokens[idx]
        opt, has_eq, _val = flag.partition("=")
        if opt == "--shared" or opt in {"--url", "--control-token"}:
            return False
        if opt in {"--token"}:
            idx += 1 if has_eq else 2
            continue
        if opt in {"--local"} and not has_eq:
            explicit_local_cli = True
            idx += 1
            continue
        return False
    sub = tokens[idx:]
    if len(sub) < 3 or sub[0] != "emitter" or sub[1] != "serve":
        return False
    sub_args = sub[2:]
    if any(
        arg == "--shared"
        or arg in {"--url", "--control-token"}
        or arg.startswith(("--url=", "--control-token="))
        for arg in sub_args
    ):
        return False
    found_reg_id: str | None = None
    for pos, arg in enumerate(sub_args):
        if arg == "--registration-id" and pos + 1 < len(sub_args):
            found_reg_id = sub_args[pos + 1]
        elif arg.startswith("--registration-id="):
            found_reg_id = arg.split("=", 1)[1]
    if found_reg_id != reg_id:
        return False
    authority = (_get_env_key(env, "AGENT_DISPATCH_TASK_AUTHORITY") or "").strip().lower()
    if authority not in {"", "local"}:
        return False
    pinned_local = explicit_local_cli or authority == "local"
    if not pinned_local and (
        (_get_env_key(env, "AGENT_DISPATCH_FAILOVER_MACHINE") or "").strip()
        or (_get_env_key(env, "AGENT_DISPATCH_SHARED_URL") or "").strip()
    ):
        return False
    if (_get_env_key(env, "AGENT_DISPATCH_URL") or "").strip():
        return False
    if (_get_env_key(env, "AGENT_DISPATCH_ENDPOINT") or "").strip():
        return False
    if (_get_env_key(env, "AGENT_DISPATCH_WSL_WINDOWS_CLIENT") or "").strip().lower() in {
        "1", "true", "yes", "on",
    }:
        return False
    if root is not None:
        routing_override = (_get_env_key(env, "AGENT_DISPATCH_ROUTING_DIR") or "").strip()
        if routing_override and normalized_path(Path(routing_override)) != normalized_path(root):
            return False
        run_override = (_get_env_key(env, "AGENT_DISPATCH_RUN_DIR") or "").strip()
        if run_override and normalized_path(Path(run_override)) != normalized_path(root / "run"):
            return False
    if (_get_env_key(env, "AGENT_DISPATCH_CONTROL_TOKEN") or "").strip():
        return False
    if (_get_env_key(env, CONTROL_TOKEN_COMMAND_ENV) or "").strip():
        return False
    return True


def _pin_local_cli_flag(command: list[str]) -> list[str]:
    """Ensure ``--local`` is present before ``emitter`` without mutating server-visible env."""
    idx = 1
    if "-m" in command:
        mod_idx = command.index("-m")
        if mod_idx + 1 < len(command) and command[mod_idx + 1] == "agent_dispatch":
            idx = mod_idx + 2
    sub_idx = idx
    while sub_idx < len(command) and command[sub_idx].startswith("-"):
        flag = command[sub_idx]
        if flag == "--local":
            return command
        opt, has_eq, _ = flag.partition("=")
        sub_idx += 1 if (has_eq or opt not in {"--token"}) else 2
    return [*command[:idx], "--local", *command[idx:]]


def _registration_child_env(
    reg: Mapping[str, Any],
    cmd: Sequence[str],
    *,
    root: Path,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str] | None:
    """Forward ONLY the declared local control-command reference to entitled relevance emitters."""
    from .emitter_control_env import child_runtime_supports_forwarded_control_command
    from .install_paths import (
        CONTROL_TOKEN_COMMAND_ENV,
        CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV,
        INSTALL_DIR_ENV,
        _set_env_key,
        resolve_emitter_control_token_command,
    )

    source_env = os.environ if base_env is None else base_env
    if not _emitter_entitled_to_local_control_command(reg, cmd, source_env, root=root):
        return None
    if not child_runtime_supports_forwarded_control_command(cmd, env=source_env):
        return None
    command_ref = resolve_emitter_control_token_command(root, base_env=source_env)
    if not command_ref:
        return None
    child_env = dict(source_env)
    _set_env_key(child_env, CONTROL_TOKEN_COMMAND_ENV, command_ref)
    _set_env_key(child_env, INSTALL_DIR_ENV, str(root))
    _set_env_key(child_env, "AGENT_DISPATCH_ROUTING_DIR", str(root))
    _set_env_key(child_env, "AGENT_DISPATCH_RUN_DIR", str(root / "run"))
    _set_env_key(child_env, CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV, str(root))
    return child_env


class SubprocessLauncher:
    """Run argv as a windowless child, lexically pinning its supplied cwd."""

    def __init__(self, *, cwd: str | None = None):
        self.cwd = cwd

    def launch(self, reg: dict[str, Any], cmd: list[str]) -> ProcHandle:
        from .install_paths import install_dir

        dispatch_root = Path(os.path.abspath(install_dir()))
        root = Path(os.path.abspath(self.cwd or Path(__file__).parent))
        command = list(cmd)
        if (
            os.name == "nt"
            and len(command) >= 3
            and Path(command[0]).name.lower() in ("python.exe", "pythonw.exe")
            and "-m" in command
            and not any(
                isinstance(arg, str) and arg.startswith("agent_dispatch_install_dir=")
                for arg in command
            )
        ):
            module_index = command.index("-m")
            if module_index + 1 < len(command) and command[module_index + 1] == "agent_dispatch":
                command[1:1] = [
                    "-X",
                    "agent_dispatch_install_dir=" + str(dispatch_root),
                ]
        child_env = _registration_child_env(reg, command, root=dispatch_root)
        if child_env is not None:
            command = _pin_local_cli_flag(command)
        spec = DaemonInstanceSpec(
            "agent-dispatch-registration", root,
            Path(__file__).resolve(),
        )
        cwd_arg = str(root) if self.cwd else self.cwd
        handle: ProcHandle = spawn_instance(
            command,
            instance=spec,
            stdin=subprocess.DEVNULL,
            cwd=cwd_arg,
            env=child_env,
            **no_window_kwargs(),
        )
        return handle


@dataclass
class ManagedUnit:
    """A registration the daemon is currently running (or trying to)."""

    registration_id: str
    kind: str
    fingerprint: str
    registration: dict[str, Any] = field(default_factory=dict)
    companion_resolution: CompanionResolution | None = None
    proc: ProcHandle | None = None
    started_at: float = 0.0
    #: Timestamp when this unit's process was first observed exited (for rapid-crash detection).
    crashed_at: float | None = None
    restarts: int = 0
    #: Consecutive crashes occurring within the rapid-crash window (for exponential backoff).
    rapid_crashes: int = 0
    #: When set, the earliest time a crashed unit may be restarted (backoff).
    restart_after: float = 0.0
    #: True once the unit exceeded ``max_restarts`` -- retained (so it is not
    #: re-started) but never revived until its registration changes or is removed.
    dead: bool = False


@dataclass
class ReconcileSummary:
    """What one reconcile tick changed (returned for observability + tests)."""

    started: list[str] = field(default_factory=list)
    stopped: list[str] = field(default_factory=list)
    restarted: list[str] = field(default_factory=list)
    revived: list[str] = field(default_factory=list)
    recovered: list[str] = field(default_factory=list)
    unhealthy: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    #: Direct registrations suppressed by equivalent declarations this cycle.
    deduplicated: list[str] = field(default_factory=list)
    #: Same-logical-id direct/declaration pairs preserved because specs differ.
    conflicts: list[str] = field(default_factory=list)
    #: Units whose subprocess is currently alive.
    running: list[str] = field(default_factory=list)
    #: Units tracked but not currently running -- a crashed unit awaiting its
    #: restart backoff (distinct from ``running`` so status output isn't misleading).
    backing_off: list[str] = field(default_factory=list)
    #: Units retained after exhausting their restart budget.
    dead: list[str] = field(default_factory=list)
    #: Latest supervisor progress frame for the runtime-status publisher.
    progress: dict[str, Any] = field(default_factory=dict)
