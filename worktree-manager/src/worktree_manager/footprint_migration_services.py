"""Service holders, global launchers and their environment for ``footprint migrate``.

A process holding migrated state is either a service whose application declares
a stop and a start verb on its global launcher, or an operator step (a hosted
Copilot session, a Picker window, ...) that the drain waits for. Global
launchers in ``~/.local/bin`` route to whichever footprint was activated last,
so one verb stops the outgoing service before the switch and starts the
incoming one after it. Launchers are snapshotted into the migration journal
before activation rewrites them, so an undo or a rollback can restore them.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import stat
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .footprint_migration_copy import write_json_private, write_private
from .footprint_migration_hosted import (
    HOSTED_ADVICE as HOSTED_ADVICE,
    LAUNCHER_SUFFIXES as LAUNCHER_SUFFIXES,
    EnvReader as EnvReader,
    HostedSessionCache as HostedSessionCache,
    _hosted_program as _hosted_program,
    _shell_script as _shell_script,
    hosted_session as hosted_session,
    read_process_env as _read_process_env,
)
from .footprint_migration_lifecycle import configuration_prefix
from .footprint_migration_processes import ProcessInfo, _launch, _root_pattern, _stem, _under
from .footprint_migration_state import APPLICATIONS, SSH_CARRIERS, suite_root

SNAPSHOT_SCHEMA = "copilot-extensions.footprint-migration-launchers"
_POSIX = os.name != "nt"


@dataclass(frozen=True)
class Service:
    """A long-lived application process with declared lifecycle verbs."""

    app: str
    stop: tuple[str, ...]
    start: tuple[str, ...]
    matches: Callable[[ProcessInfo], bool]
    note: str | None = None
    verify: tuple[str, ...] = ()
    verify_env: tuple[tuple[str, str], ...] = ()


def _pattern(expression: str) -> Callable[[str], bool]:
    compiled = re.compile(expression, re.IGNORECASE)
    return lambda text: compiled.search(text) is not None


def _on_text(matches: Callable[[str], bool]) -> Callable[[ProcessInfo], bool]:
    return lambda process: matches(_text(process))


def _status_monitor(process: ProcessInfo) -> bool:
    """Whether the program ``process`` runs is the status monitor itself.

    Only the executed module or launcher and its own verb count: a wrapper such
    as ``agent-worktrees run -- ... status-monitor`` names the monitor only as
    an argument, and retiring it would terminate a different program.
    """
    launch = _launch(process)
    if launch is None or launch.inline or launch.args[:1] != ("status-monitor",):
        return False
    if launch.module is not None:
        return launch.module in ("agent_worktrees", "agent_worktrees.__main__")
    program = launch.script if launch.script is not None else launch.argv0
    return _stem(program) == "agent-worktrees"


_BRIDGE_INLINE = re.compile(r"run_module\(\s*['\"]agent_bridge['\"]", re.IGNORECASE)
_BRIDGE_START = re.compile(r"(?:^|\s)(?:start|__source-start)(?:\s|$)")
_BRIDGE_START_VERBS = frozenset({"start", "__source-start"})
_BRIDGE_MAIN = re.compile(r"[\\/]agent_bridge[\\/]__main__\.py$", re.IGNORECASE)


def _bridge_daemon(process: ProcessInfo) -> bool:
    """Whether ``process`` is the Agent Bridge daemon itself (module, console script or inline).

    Bridge carriers serve one bridge session each and end with it; the bridge
    daemon itself stops only through its authenticated shutdown endpoint.
    """
    launch = _launch(process)
    if launch is None:
        return False
    if launch.inline:
        text = process.cmdline or ""
        return (
            _BRIDGE_INLINE.search(text) is not None
            and _BRIDGE_START.search(text) is not None
            and re.search(r"(?:^|\s)carrier(?:\s|$)", text) is None
        )
    if "carrier" in launch.args or not any(arg in _BRIDGE_START_VERBS for arg in launch.args):
        return False
    if launch.module is not None:
        return launch.module in ("agent_bridge", "agent_bridge.__main__")
    program = launch.script if launch.script is not None else launch.argv0
    if _BRIDGE_MAIN.search(program):
        return True
    return _stem(program) in ("agent-bridge", "agent_bridge")


# Start order; quiesce stops them in reverse.
SERVICES = (
    Service(
        "agent-vault", ("stop",), ("start",), _on_text(_pattern(r"\bagent_vault\.service\b")),
        note="the vault service restarts locked: run 'agent-vault unlock' after the migration",
    ),
    Service(
        "agent-index", ("stop",), ("restart",),
        _on_text(_pattern(r"\bagent[_-]index[\"']?\s+(?:start|__cell-start|serve)\b")),
    ),
    Service(
        "agent-dispatch", ("_stop-coordinator",), ("_ensure-coordinator",),
        _on_text(_pattern(r"\bagent[_-]dispatch[\"']?\s+(?:--local\s+)?serve\b")),
    ),
    # The status monitor has no stop verb: the Manager retires it through its own
    # control surface (footprint_migration_monitor); its restart verb starts the
    # selected footprint's monitor. Its restart, cleanup and reap helpers are not it.
    Service("agent-worktrees", (), ("status-monitor-restart",), _status_monitor),
)
# Restored after maintenance releases without force-stopping hosted sessions during quiesce.
RESTORE_SERVICES = (
    Service(
        "agent-bridge", ("service", "stop"), ("service", "start"), _bridge_daemon,
        verify=("installer-readiness",), verify_env=(("AGENT_BRIDGE_NO_ENSURE", "1"),),
    ),
)
RETIRE_ADVICE = (
    "retired through its control surface's shutdown (terminated by process identity after "
    "the grace); without a process identity, end it before the drain timeout"
)


_DISPATCH_SUPERVISOR = _on_text(_pattern(r"\bagent[_-]dispatch\b.*\bsupervise\b"))

# Holders with no stop verb: the drain waits for each, so the plan says how it ends.
OPERATOR_STEPS: tuple[tuple[str, Callable[[ProcessInfo], bool], str], ...] = (
    (
        "dispatch-supervisor", _DISPATCH_SUPERVISOR,
        "stop the agent-dispatch supervisor (its scheduled task or service) before the drain: "
        "it starts autonomous sessions; activation does not start it, so start it again "
        "after the migration",
    ),
    (
        "picker",
        _on_text(_pattern(r"\bworktree_manager\b.*\s--project(?:\s|=)|command-errors\.pyz.*\sresolve\s")),
        "close the Picker window; reopen it after the migration",
    ),
    (
        "picker-streamer", _on_text(_pattern(r"agent_worktrees.*\slist\b.*--follow")),
        "ends with its Picker window",
    ),
    (
        "bridge-carrier", _on_text(_pattern(r"agent[_-]bridge.*\scarrier\b")),
        "ends with its bridge session",
    ),
    (
        "bridge-daemon", _bridge_daemon,
        "'agent-bridge service stop' terminates the daemon and every session it hosts, so "
        "migrate does not run it: end the bridge sessions and run it before --apply; "
        "agent-bridge commands are refused during the migration's maintenance, which also "
        "keeps the daemon from restarting, and the drain stops before copying if it still "
        "runs; migration restores agent-bridge on completion or resume",
    ),
)


def _text(process: ProcessInfo) -> str:
    return f"{process.exe or ''} {process.cmdline or ''}"


def _bridge_pids(roots: Iterable[Path]) -> set[int]:
    """PIDs the bridge daemons serving ``roots`` recorded in their pid and port-lock files."""
    pids: set[int] = set()
    for root in roots:
        if root.name.lstrip(".") != "agent-bridge":
            continue
        try:
            entries = [path for path in root.iterdir() if path.name.startswith("agent-bridge.")]
        except OSError:
            continue
        for path in entries:
            if path.name != "agent-bridge.pid" and path.suffix != ".lock":
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if text.isdigit():
                pids.add(int(text))
    return pids


def _recorded_pid(value: object) -> int | None:
    if isinstance(value, dict):
        value = value.get("pid")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _matches_routing_record(
    roots: Iterable[Path],
    app: str,
    relpaths: tuple[str, ...],
    process: ProcessInfo,
    *,
    require_start_time: bool = False,
) -> bool:
    """Whether ``process`` matches a live routing/endpoint record under ``roots``.

    When a routing record carries ``process_start_time`` (or ``require_start_time``
    is set, as for the status monitor whose holder is later terminated by identity),
    a stale PID whose start time no longer matches is rejected.
    """
    for root in roots:
        if root.name.lstrip(".") != app:
            continue
        for relpath in relpaths:
            try:
                data = json.loads((root / relpath).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            for entry in (data, data.get("active"), data.get("previous")):
                if not isinstance(entry, dict) or _recorded_pid(entry) != process.pid:
                    continue
                recorded_start = entry.get("process_start_time")
                if isinstance(recorded_start, str) and recorded_start.strip():
                    if process.started is None or str(process.started) == recorded_start.strip():
                        return True
                    continue
                if not require_start_time or process.started is None:
                    return True
    return False


def _env_value(env: Mapping[str, str], name: str) -> str:
    if name in env:
        return env[name].strip()
    if os.name == "nt":
        target = name.casefold()
        for key, value in env.items():
            if key.casefold() == target:
                return value.strip()
    return ""


def _expand_process_home(raw: str, home: str) -> str:
    if raw == "~":
        return home
    if raw.startswith(("~/", "~\\")):
        return os.path.join(home, raw[2:])
    return raw


def _canonical_candidates(raw: str, home: str) -> tuple[str, ...]:
    expanded = _expand_process_home(raw, home)
    normalized = os.path.normpath(expanded)
    candidates = [normalized]
    try:
        resolved = str(Path(normalized).resolve())
    except OSError:
        resolved = ""
    if resolved and resolved not in candidates:
        candidates.append(resolved)
    return tuple(candidates)


_APP_SLOT_ROOT = re.compile(r"^(.*?[/\\]apps[/\\]agent-dispatch)[/\\]versions[/\\]", re.IGNORECASE)
_DISPATCH_INSTALL_MARKER = re.compile(
    r'(?:^|\s)-X\s+(?:"agent_dispatch_install_dir=([^"]+)"|agent_dispatch_install_dir=([^\s"]+))',
    re.IGNORECASE,
)


def _dispatch_app_slot_root(process: ProcessInfo, env: Mapping[str, str]) -> str | None:
    if process.cmdline:
        marker = _DISPATCH_INSTALL_MARKER.search(process.cmdline)
        if marker:
            return marker.group(1) or marker.group(2)
    for candidate in (
        _env_value(env, "__PYVENV_LAUNCHER__"),
        process.exe or "",
        *(process.argv[:1] if process.argv else ()),
    ):
        if not candidate:
            continue
        match = _APP_SLOT_ROOT.match(candidate.strip("\"'"))
        if match:
            return match.group(1)
    return None


def _dispatch_env_matches(
    process: ProcessInfo, dispatch_roots: Sequence[Path], reader: EnvReader,
) -> bool:
    env = reader(process)
    if env is None:
        return False
    root_paths: list[Path] = []
    for root in dispatch_roots:
        root_paths.append(root)
        try:
            resolved_root = root.resolve()
        except OSError:
            resolved_root = root
        if resolved_root != root:
            root_paths.append(resolved_root)
    patterns = [_root_pattern(root) for root in root_paths]
    home = _env_value(env, "USERPROFILE" if os.name == "nt" else "HOME") or str(Path.home())
    run_dir = _env_value(env, "AGENT_DISPATCH_RUN_DIR")
    if run_dir and any(_under(path, patterns) for path in _canonical_candidates(run_dir, home)):
        return True
    install = _env_value(env, "AGENT_DISPATCH_INSTALL_DIR")
    if install:
        return any(_under(path, patterns) for path in _canonical_candidates(install, home))
    if _env_value(env, "COPILOT_EXTENSIONS_CONTEXT"):
        return False
    slot_root = _dispatch_app_slot_root(process, env)
    if slot_root is not None:
        return any(_under(path, patterns) for path in _canonical_candidates(slot_root, home))
    legacy = str(Path(home) / ".agent-dispatch")  # marketplace-isolation: allow legacy-compatibility
    return any(_under(path, patterns) for path in _canonical_candidates(legacy, home))


def state_writers(
    roots: Iterable[Path], *, env_reader: EnvReader | None = None,
) -> Callable[[ProcessInfo], bool]:
    """State writers the root scan cannot see, because their command lines name no root.

    Attributes shared-interpreter bridge, Index, Worktrees status-monitor, and
    Dispatch coordinator/supervisor daemons to a footprint through their root
    PID records and (for unmarked Dispatch processes) their OS environment.
    """
    scoped = list(roots)
    dispatch_roots = [root for root in scoped if root.name.lstrip(".") == "agent-dispatch"]
    reader: EnvReader = _read_process_env if env_reader is None else env_reader

    def writes(process: ProcessInfo) -> bool:
        if _bridge_daemon(process):
            return process.pid in _bridge_pids(scoped)
        if _status_monitor(process):
            return _matches_routing_record(
                scoped,
                "agent-worktrees",
                ("status-monitor-routing/active.json",),
                process,
                require_start_time=True,
            )
        found = service_for(process)
        if found is not None and found.app == "agent-index":
            return _matches_routing_record(
                scoped, "agent-index", ("active.json", "run/endpoint.json"), process,
            )
        if (found is not None and found.app == "agent-dispatch") or _DISPATCH_SUPERVISOR(process):
            if _matches_routing_record(
                scoped, "agent-dispatch", ("active.json", "run/endpoint.json"), process,
            ):
                return True
            return bool(dispatch_roots) and _dispatch_env_matches(process, dispatch_roots, reader)
        return False

    return writes


def service_for(process: ProcessInfo) -> Service | None:
    return next((service for service in SERVICES if service.matches(process)), None)


def incoming_writer_blockers(
    holders: Sequence[ProcessInfo],
    *,
    home: Path | None = None,
    migrated_roots: Sequence[Path] | None = None,
    cache: HostedSessionCache | None = None,
    env_reader: EnvReader | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """E12: classify incoming-side writers that quiesce/drain will not stop."""
    blockers = [
        classify(
            process, home=home, migrated_roots=migrated_roots, cache=cache, env_reader=env_reader,
        )
        for process in holders
        if not hosted_session(
            process, home=home, migrated_roots=migrated_roots, cache=cache, env_reader=env_reader,
        )
    ]
    if not blockers:
        return [], None
    return blockers, {
        "step": "plan", "reason": "incoming-writers-running",
        "detail": (
            "writers on the incoming footprint are already running and cannot be "
            "stopped automatically if a failed switch must roll back; stop them "
            "before running --apply or --rollback"
        ),
        "holders": blockers,
    }


def classify(
    process: ProcessInfo,
    *,
    home: Path | None = None,
    migrated_roots: Sequence[Path] | None = None,
    cache: HostedSessionCache | None = None,
    env_reader: EnvReader | None = None,
) -> dict[str, Any]:
    """Name the receiver or the operator step that ends one holder."""
    record: dict[str, Any] = {"pid": process.pid, "exe": process.exe, "cmdline": process.cmdline}
    service = service_for(process)
    if service is not None:
        # The vault's gate refuses its verbs outside the root it ran with.
        options = configuration_prefix([process]) if service.app == "agent-vault" else ()
        record.update({
            "class": "service", "app": service.app,
            "start": [service.app, *options, *service.start],
        })
        if service.stop:
            record["stop"] = [service.app, *options, *service.stop]
        else:
            record["retire"] = RETIRE_ADVICE
        if service.note:
            record["note"] = service.note
        return record
    if hosted_session(
        process, home=home, migrated_roots=migrated_roots, cache=cache, env_reader=env_reader,
    ):
        return {**record, "class": "hosted-session", "advice": HOSTED_ADVICE}
    for name, matches, advice in OPERATOR_STEPS:
        if matches(process):
            return {**record, "class": name, "advice": advice}
    return {
        **record, "class": "unclassified",
        "advice": "no declared stop receiver: end this process before the drain timeout",
    }


def services(holders: Iterable[ProcessInfo]) -> dict[str, list[ProcessInfo]]:
    """Running service holders by application, in declaration order."""
    found: dict[str, list[ProcessInfo]] = {}
    for process in holders:
        service = service_for(process)
        if service is not None:
            found.setdefault(service.app, []).append(process)
    order = [service.app for service in SERVICES]
    return {app: found[app] for app in sorted(found, key=order.index)}


def service(app: str) -> Service:
    return next(entry for entry in (*SERVICES, *RESTORE_SERVICES) if entry.app == app)


def service_order() -> list[str]:
    return [entry.app for entry in (*SERVICES, *RESTORE_SERVICES)]


def restore_on_complete(
    home: Path,
    apps: Sequence[Any],
    *,
    side: str,
    already: Sequence[str] = (),
) -> list[str]:
    """Services that quiesce leaves to operator stop but migration restores on completion/resume."""
    migrated = {getattr(app, "name", None) for app in apps}
    pending: list[str] = []
    for entry in RESTORE_SERVICES:
        if entry.app in already:
            continue
        has_launcher = side_launcher(home, entry.app, side)[0] is not None
        if entry.app in migrated or has_launcher:
            pending.append(entry.app)
    return pending


def finish_deferred_restore(
    context: Any,
    steps: Any,
    result: dict[str, Any],
    run_step: Callable[[Any, str, Callable[[], Any]], Any],
) -> None:
    """Restore deferred services (e.g. agent-bridge) after maintenance releases."""
    restore = getattr(steps, "restore_deferred", None)
    if not callable(restore) or not context.quiesced or result.get("outcome") == "refused":
        return
    if not isinstance(result.get("maintenance"), dict) or not result["maintenance"].get("released"):
        return
    try:
        restored = run_step(
            context, "restore-deferred",
            lambda: restore(context, outgoing=not context.switch_committed),
        )
    except Exception as error:  # noqa: BLE001 - reported; footprint selection stays committed
        detail = f"{type(error).__name__}: {error}"
        result["restoreError"] = detail
        result.setdefault("error", f"deferred restore failed: {detail}")
        result["outcome"] = "failed"
        return
    failures = restored.get("failures") if isinstance(restored, dict) else None
    if isinstance(failures, list) and failures:
        detail = "; ".join(str(item) for item in failures)
        result["restoreError"] = detail
        result.setdefault("error", f"deferred restore failed: {detail}")
        result["outcome"] = "failed"


def scrubbed_environment(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The caller's environment without any footprint's pinned roots or interpreter.

    Lifecycle verbs run through global launchers, which select their own root;
    a pinned legacy root inherited from the hosting session would override it.
    Installation-bound callers also pin each footprint's runtime locations
    (routing, run, cache and log directories, socket, pipe, pid and log files,
    service names), which applications prefer over their own root, so those go
    too. Operator data overrides (``_DATA_DIR``, ``_STATE_DIR``, ...) stay.
    """
    prefixes = {
        app.upper().replace("-", "_") for app in APPLICATIONS if app not in SSH_CARRIERS
    }
    suffixes = (
        "_ROOT", "_HOME", "_INSTALL_DIR", "_INSTALLATION_ID", "_PINNED_CONTEXT",
        "_ENGINE_HOME", "_ENGINE_ARGV", "_VALIDATED_CONTEXT",
        "_ROUTING_DIR", "_RUN_DIR", "_CORE_RUN_DIR", "_WINDOWS_RUN_DIR", "_CACHE_DIR",
        "_LOG_DIR", "_CONFIG_DIR", "_SOCKET", "_PIPE", "_PID", "_LOG", "_CONNECT_LOG",
        "_SYSTEMD_UNIT", "_TASK_NAME",
    )
    dropped = {
        "COPILOT_EXTENSIONS_CONTEXT", "AGENT_CONFIGURATION_CONTEXT", "AGENT_HOME",
        "AGENT_RT_ROOT", "AGENT_CONTAINERS_STATE_DIR", "COPILOT_EXTENSIONS_MAINTENANCE_TOKEN",
        "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__",
        *(prefix + suffix for prefix in prefixes for suffix in suffixes),
    }
    source = os.environ if environ is None else environ
    return {key: value for key, value in source.items() if key.upper() not in dropped}


def bin_dir(home: Path) -> Path:
    return home / ".local" / "bin"


def install_root(home: Path, app: str, side: str) -> Path:
    """The installation root for ``app`` on ``side`` (``'legacy'`` or ``'new'``)."""
    return suite_root(home) / "apps" / app if side == "new" else home / f".{app}"


def _door_names(command: str) -> tuple[str, ...]:
    if os.name == "nt":
        return (f"{command}.ps1", f"{command}.cmd")
    return (command, f"{command}.sh")


def side_launcher(home: Path, app: str, side: str) -> tuple[Path | None, bool]:
    """The version-local launcher for ``app`` on ``side``, or the global fallback.

    Returns ``(path, side_specific)`` where ``side_specific`` is True when a door
    inside ``install_root(home, app, side)`` was resolved directly (bypassing the
    generic ``~/.local/bin`` front door, which may point at the opposite footprint).
    """
    root = install_root(home, app, side)
    gate = "runtime-gate.ps1" if os.name == "nt" else "runtime-gate.sh"
    payload = resolve_payload_root(home, app, side)
    if app == "agent-index" and side == "legacy":
        # Legacy agent-index venvs on POSIX expose versions/<ver>/bin/agent-index,
        # which bypasses runtime-gate's maintenance admission and stop normalization.
        if payload is not None:
            payload_gate = payload / "scripts" / gate
            if payload_gate.is_file():
                return payload_gate, True
        candidate = root / "bin" / gate
        if candidate.is_file():
            return candidate, True
    names = _door_names(app)
    current = root / "current-version"
    if current.is_file():
        try:
            version = current.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            version = ""
        if version:
            for base in (root / "versions" / version, root / "versions" / version / "bin"):
                for name in names:
                    candidate = base / name
                    if candidate.is_file():
                        return candidate, True
    for name in names:
        candidate = root / "bin" / name
        if candidate.is_file():
            return candidate, True
    # Prefer the resolved active payload's scripts/runtime-gate.* over root/bin/runtime-gate.*
    # so a stale root/payload-dir snapshot never overrides the migration-selected payload.
    if payload is not None:
        payload_gate = payload / "scripts" / gate
        if payload_gate.is_file():
            return payload_gate, True
    candidate = root / "bin" / gate
    if candidate.is_file():
        return candidate, True
    return launcher(home, app), False


_PAYLOAD_PS1_SINGLE = r"\$env:{prefix}_PAYLOAD_ROOT\s*=\s*'((?:''|[^'\r\n])*)'"
_PAYLOAD_PS1_DOUBLE = r'\$env:{prefix}_PAYLOAD_ROOT\s*=\s*"([^"\r\n$]*)"'
_PAYLOAD_SH_ASSIGN = r"(?:^|[;\s])(?:export\s+)?{prefix}_PAYLOAD_ROOT=([^\r\n]+)"

_ANSI_C_SIMPLE = {
    "a": b"\a", "b": b"\b", "e": b"\x1b", "E": b"\x1b",
    "f": b"\f", "n": b"\n", "r": b"\r", "t": b"\t",
    "v": b"\v", "\\": b"\\", "'": b"'", '"': b'"', "?": b"?",
}


def _existing_dir(text: str) -> Path | None:
    cleaned = text.strip()
    if not cleaned or cleaned.startswith("$"):
        return None
    candidate = Path(cleaned)
    return candidate if candidate.is_absolute() and candidate.is_dir() else None


def _decode_ansi_c_literal(raw: str) -> str | None:
    """Decode a leading Bash ANSI-C ``$'...'`` token (including octal/hex escapes)."""
    out = bytearray()
    i = 2
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "'":
            return out.decode("utf-8", errors="surrogateescape")
        if ch != "\\":
            out.extend(ch.encode("utf-8"))
            i += 1
            continue
        i += 1
        if i >= n:
            return None
        esc = raw[i]
        if esc in _ANSI_C_SIMPLE:
            out.extend(_ANSI_C_SIMPLE[esc])
            i += 1
        elif esc in "01234567":
            end = i + 1
            while end < min(i + 3, n) and raw[end] in "01234567":
                end += 1
            out.append(int(raw[i:end], 8) & 0xFF)
            i = end
        elif esc == "x":
            end = i + 1
            while end < min(i + 3, n) and raw[end] in "0123456789abcdefABCDEF":
                end += 1
            if end == i + 1:
                return None
            out.append(int(raw[i + 1 : end], 16))
            i = end
        elif esc in ("u", "U"):
            width = 4 if esc == "u" else 8
            end = i + 1
            while end < min(i + 1 + width, n) and raw[end] in "0123456789abcdefABCDEF":
                end += 1
            if end == i + 1:
                return None
            out.extend(chr(int(raw[i + 1 : end], 16)).encode("utf-8"))
            i = end
        else:
            out.extend(("\\" + esc).encode("utf-8"))
            i += 1
    return None


def _decode_posix_assignment(rhs: str) -> str | None:
    """Decode a single POSIX shell value (including Bash %q / $'...' escapes) without executing."""
    raw = rhs.lstrip()
    if not raw:
        return None
    if raw.startswith("$'"):
        return _decode_ansi_c_literal(raw)
    if raw.startswith("$"):
        return None
    if raw.startswith('"'):
        end = 1
        while end < len(raw):
            if raw[end] == "\\" and end + 1 < len(raw):
                end += 2
                continue
            if raw[end] == "$":
                return None
            if raw[end] == '"':
                break
            end += 1
        if end >= len(raw):
            return None
        raw = raw[: end + 1]
    lexer = shlex.shlex(raw, posix=True, punctuation_chars=";")
    lexer.whitespace_split = True
    lexer.commenters = "#"
    try:
        token = lexer.get_token()
    except ValueError:
        return None
    if not token or token == ";":
        return None
    return None if token.startswith("$") else token


def _launcher_payload_root(home: Path, app: str, prefix: str) -> Path | None:
    """Extract ``<PREFIX>_PAYLOAD_ROOT`` from ``app``'s global launcher, if it sets a literal dir."""
    escaped = re.escape(prefix)
    ps1_single = re.compile(_PAYLOAD_PS1_SINGLE.format(prefix=escaped), re.IGNORECASE)
    ps1_double = re.compile(_PAYLOAD_PS1_DOUBLE.format(prefix=escaped), re.IGNORECASE)
    sh_assign = re.compile(_PAYLOAD_SH_ASSIGN.format(prefix=escaped))
    for path in launcher_files(home, (app,)):
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        match = ps1_single.search(content)
        if match is not None:
            found = _existing_dir(match.group(1).replace("''", "'"))
            if found is not None:
                return found
        match = ps1_double.search(content)
        if match is not None:
            found = _existing_dir(match.group(1))
            if found is not None:
                return found
        for sh_match in sh_assign.finditer(content):
            decoded = _decode_posix_assignment(sh_match.group(1))
            if decoded is None:
                continue
            found = _existing_dir(decoded)
            if found is not None:
                return found
    return None


def _active_snapshot_dir(root: Path) -> Path | None:
    """Return ``root/snapshots/<current-version>`` when ``current-version`` names an existing dir."""
    current = root / "current-version"
    if not current.is_file():
        return None
    try:
        version = current.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not version or Path(version).name != version or version in (".", ".."):
        return None
    snapshot = root / "snapshots" / version
    return snapshot if snapshot.is_dir() else None


def resolve_payload_root(home: Path, app: str, side: str) -> Path | None:
    """Resolve the active payload root for ``app`` on ``side`` without letting stale ``payload-dir`` win.

    Priority on the ``legacy`` side matches what the live runtime actually uses:
    1. Provenance-backed snapshot confirmed by ``~/.<app>/current-version``
       (``snapshots/<current-version>`` carrying ``snapshot-provenance.json``).
    2. Explicit ``<PREFIX>_PAYLOAD_ROOT`` from the installed global launcher.
    3. Active snapshot matching ``~/.<app>/current-version`` (``snapshots/<ver>``).
    4. Installed plugin payload under ``~/.copilot/installed-plugins/``.
    5. ``~/.<app>/payload-dir`` only as a last fallback when none of 1–4 exist.
    """
    root = install_root(home, app, side)
    prefix = app.upper().replace("-", "_")
    active_snapshot = _active_snapshot_dir(root)
    if active_snapshot is not None and (active_snapshot / "snapshot-provenance.json").is_file():
        return active_snapshot
    if side == "legacy":
        from_launcher = _launcher_payload_root(home, app, prefix)
        if from_launcher is not None:
            return from_launcher
    if active_snapshot is not None:
        return active_snapshot
    if side == "legacy":
        installed_base = home / ".copilot" / "installed-plugins"
        preferred = installed_base / "copilot-extensions" / app
        if (preferred / "plugin.json").is_file():
            return preferred
        if installed_base.is_dir():
            try:
                for marketplace in sorted(installed_base.iterdir()):
                    candidate = marketplace / app
                    if (candidate / "plugin.json").is_file():
                        return candidate
            except OSError:
                pass
    pointer = root / "payload-dir"
    if pointer.is_file():
        try:
            return _existing_dir(pointer.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            return None
    return None


def _side_payload_root(home: Path, app: str, side: str) -> Path | None:
    """Resolve ``<PREFIX>_PAYLOAD_ROOT`` for ``app``'s side-local ``runtime-gate`` door."""
    return resolve_payload_root(home, app, side)


def side_environment(
    environment: Mapping[str, str], home: Path, app: str, side: str, *, pin_root: bool,
) -> dict[str, str]:
    """Target ``environment`` at ``app``'s ``side`` root when running its side-local door."""
    child = dict(environment)
    if not pin_root:
        return child
    root = str(install_root(home, app, side))
    prefix = app.upper().replace("-", "_")
    child[f"{prefix}_INSTALL_DIR"] = root
    child[f"{prefix}_ROOT"] = root
    child[f"{prefix}_HOME"] = root
    child[f"{prefix}_COMMAND_MODULE"] = app.replace("-", "_")
    payload = _side_payload_root(home, app, side)
    if payload is not None:
        child[f"{prefix}_PAYLOAD_ROOT"] = str(payload)
    child.setdefault("PYTHONUTF8", "1")
    return child


def launcher(home: Path, command: str) -> Path | None:
    """The global launcher this platform runs for ``command``, if one is installed."""
    names = (f"{command}.ps1", f"{command}.cmd") if os.name == "nt" else (command,)
    directory = bin_dir(home)
    return next((directory / name for name in names if (directory / name).is_file()), None)


def launcher_argv(path: Path, arguments: Iterable[str]) -> list[str]:
    suffix = path.suffix.lower()
    if suffix == ".ps1":
        shell = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
        return [
            shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-File", str(path), *arguments,
        ]
    if suffix in (".cmd", ".bat"):
        return [os.environ.get("ComSpec") or "cmd.exe", "/d", "/c", str(path), *arguments]
    if suffix == ".sh":
        return [shutil.which("bash") or "bash", str(path), *arguments]
    return [str(path), *arguments]


def _command_of(name: str) -> tuple[str, str]:
    stem, dot, rest = name.partition(".")
    return stem.casefold(), (dot + rest).casefold()


def launcher_files(home: Path, commands: Iterable[str]) -> list[Path]:
    """Every launcher variant in ``~/.local/bin`` for exactly these commands."""
    directory = bin_dir(home)
    wanted = {command.casefold() for command in commands}
    if not directory.is_dir():
        return []
    return [
        entry for entry in sorted(directory.iterdir())
        if _command_of(entry.name)[0] in wanted and _command_of(entry.name)[1] in LAUNCHER_SUFFIXES
    ]


def snapshot(home: Path, commands: Iterable[str], directory: Path) -> dict[str, Any]:
    """Record the current launchers for ``commands`` before activation replaces them."""
    names = sorted({command for command in commands if command not in SSH_CARRIERS})
    rows: list[dict[str, Any]] = []
    for path in launcher_files(home, names):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            rows.append({"name": path.name, "link": os.readlink(path)})
        elif stat.S_ISREG(info.st_mode):
            data = path.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            write_private(directory / "blobs" / digest, data)
            rows.append({"name": path.name, "sha256": digest, "mode": _mode(path)})
    record = {
        "schema": SNAPSHOT_SCHEMA, "version": 1, "binDir": str(bin_dir(home)),
        "commands": names, "files": rows,
    }
    write_json_private(directory / "launchers.json", record)
    return record


def read_snapshot(directory: Path) -> dict[str, Any] | None:
    path = directory / "launchers.json"
    if not path.is_file():
        return None
    record = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(record, dict) or record.get("schema") != SNAPSHOT_SCHEMA:
        raise ValueError(f"unsupported launcher snapshot: {path}")
    return record


def _blob(directory: Path, row: dict[str, Any]) -> bytes:
    data = (directory / "blobs" / str(row["sha256"])).read_bytes()
    if hashlib.sha256(data).hexdigest() != row["sha256"]:
        raise ValueError(f"launcher snapshot blob is damaged: {row['name']}")
    return data


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _chmod(path: Path, mode: int) -> None:
    os.chmod(path, mode)


def _same_target(path: Path, row: dict[str, Any]) -> bool:
    if not os.path.lexists(path):
        return False
    if "link" in row:
        return path.is_symlink() and os.readlink(path) == str(row["link"])
    if path.is_symlink() or not path.is_file():
        return False
    return hashlib.sha256(path.read_bytes()).hexdigest() == str(row["sha256"])


def _same_mode(path: Path, row: dict[str, Any]) -> bool:
    """A POSIX launcher file must keep its recorded mode; Windows mode bits mean nothing."""
    return not _POSIX or "link" in row or _mode(path) == int(row["mode"])


def _current(path: Path, row: dict[str, Any]) -> bool:
    return _same_target(path, row) and _same_mode(path, row)


def differences(home: Path, record: dict[str, Any]) -> list[str]:
    """Launchers that do not match ``record``: changed, missing or extra variants.

    On POSIX a launcher file whose mode drifted counts as changed.
    """
    directory = bin_dir(home)
    expected = {str(row["name"]).casefold(): row for row in record["files"]}
    problems = [
        str(row["name"]) for row in record["files"] if not _current(directory / row["name"], row)
    ]
    problems += [
        path.name for path in launcher_files(home, record["commands"])
        if path.name.casefold() not in expected
    ]
    return sorted(problems)


def unchanged(home: Path, record: dict[str, Any]) -> list[str]:
    """Launchers still routing as ``record`` captured: activation never replaced them.

    Only the target matters here: a mode change alone does not reroute a launcher.
    """
    directory = bin_dir(home)
    return sorted(
        str(row["name"]) for row in record["files"] if _same_target(directory / row["name"], row)
    )


def restore(home: Path, record: dict[str, Any], directory: Path) -> dict[str, Any]:
    """Make the launchers for the snapshot's commands exactly what it recorded.

    A launcher whose bytes already match still gets its recorded POSIX mode back, so a
    retry after a failed chmod completes the restore.
    """
    target = bin_dir(home)
    expected = {str(row["name"]).casefold() for row in record["files"]}
    blobs = {row["name"]: _blob(directory, row) for row in record["files"] if "link" not in row}
    removed = []
    for path in launcher_files(home, record["commands"]):
        if path.name.casefold() not in expected:
            path.unlink()
            removed.append(path.name)
    restored = []
    for row in record["files"]:
        path = target / row["name"]
        if _same_target(path, row):
            if _same_mode(path, row):
                continue
            _chmod(path, int(row["mode"]))
            restored.append(str(row["name"]))
            continue
        if path.is_symlink():
            path.unlink()
        if "link" in row:
            if os.path.lexists(path):
                path.unlink()
            os.symlink(row["link"], path)
        else:
            write_private(path, blobs[row["name"]])
            if _POSIX:
                _chmod(path, int(row["mode"]))
        restored.append(str(row["name"]))
    return {"restored": restored, "removed": removed}
