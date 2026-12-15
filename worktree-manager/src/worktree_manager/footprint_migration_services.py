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
from .footprint_migration_lifecycle import configuration_prefix
from .footprint_migration_processes import (
    ProcessInfo,
    _Launch,
    _launch,
    _stem,
    _unwrap_shell_script,
    _unwrap_uv_run,
)
from .footprint_migration_state import APPLICATIONS, SSH_CARRIERS, suite_root

SNAPSHOT_SCHEMA = "copilot-extensions.footprint-migration-launchers"
LAUNCHER_SUFFIXES = ("", ".ps1", ".cmd", ".bat", ".sh", ".exe")
_POSIX = os.name != "nt"


@dataclass(frozen=True)
class Service:
    """A long-lived application process with declared lifecycle verbs."""

    app: str
    stop: tuple[str, ...]
    start: tuple[str, ...]
    matches: Callable[[ProcessInfo], bool]
    note: str | None = None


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


_BRIDGE_PROGRAM = re.compile(
    r"run_module\(\s*['\"]agent_bridge['\"]|(?:^|\s)-m\s+agent_bridge\b"
    r"|[\\/]agent_bridge[\\/]__main__\.py\b",
    re.IGNORECASE,
)
_BRIDGE_START = re.compile(r"\s(?:start|__source-start)(?:\s|$)")


def _bridge_daemon(text: str) -> bool:
    # Bridge carriers serve one bridge session each and end with it; the bridge
    # daemon itself stops only through its authenticated shutdown endpoint.
    return (
        _BRIDGE_PROGRAM.search(text) is not None and _BRIDGE_START.search(text) is not None
        and re.search(r"\scarrier\b", text) is None
    )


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
RETIRE_ADVICE = (
    "retired through its control surface's shutdown (terminated by process identity after "
    "the grace); without a process identity, end it before the drain timeout"
)

# Programs that end only with their hosted Copilot session, by file name. A
# self-updated Copilot CLI keeps running from its renamed image.
_HOSTED_PROGRAM = re.compile(
    r"psmux(?:\.exe)?|session-host-[0-9a-f]+\.pyz|(?:pane-launch|launch-command)\.(?:ps1|sh)"
    r"|copilot(?:\.exe)?(?:\.old-\d+-\d+)?",
    re.IGNORECASE,
)
_PWSH_INLINE = frozenset({"-command", "-c", "-encodedcommand", "-ec", "-e", "-commandwithargs",
                          "-cwa"})
_PWSH_VALUED = frozenset({
    "-executionpolicy", "-ep", "-ex", "-workingdirectory", "-wd", "-windowstyle", "-w",
    "-configurationname", "-inputformat", "-outputformat", "-settingsfile", "-custompipename",
    "-psconsolefile", "-version",
})
_SCRIPT_INLINE = {"sh": {"-c"}, "bash": {"-c"}, "dash": {"-c"}, "zsh": {"-c"},
                  "node": {"-e", "--eval", "-p", "--print"}}
_SCRIPT_VALUED = {"bash": {"-o", "-O", "--rcfile", "--init-file"}, "sh": {"-o"},
                  "zsh": {"-o"}, "node": {"-r", "--require", "--import", "--loader"}}
HOSTED_ADVICE = (
    "a hosted Copilot session and its launch chain follow the move: the selected "
    "footprint's entry points serve its next hook or command, so it keeps running"
)


def _shell_script(launch: _Launch) -> str | None:
    """The script file a PowerShell, POSIX shell or Node launch runs; none for inline code."""
    host = _stem(launch.argv0)
    args = iter(launch.args)
    if host in ("pwsh", "powershell"):
        for token in args:
            option = token.casefold()
            if option in ("-file", "-f"):
                return next(args, None)
            if option in _PWSH_INLINE:
                return None
            if option in _PWSH_VALUED:
                next(args, None)
            elif not option.startswith("-"):
                return token
        return None
    if host not in _SCRIPT_INLINE:
        return None
    for token in args:
        if token in _SCRIPT_INLINE[host]:
            return None
        if token == "--":
            return next(args, None)
        if token in _SCRIPT_VALUED.get(host, ()):
            next(args, None)
        elif not token.startswith("-"):
            return token
    return None


_HOSTED_MODULES = frozenset({"agent_worktrees.normalized_backend"})
# Session-owned stdio MCP servers launched out of pinned ``versions/<v>`` slots
# that read config or talk over HTTP without writing migrated durable state
# (only excluded caches and runtime markers). ``agent-mcp serve`` is a shared
# resident daemon with no stop/start CLI verbs (only same-root ``cutover``), so
# it is deliberately neither in SERVICES nor listed here.
_HOSTED_STDIO_SERVERS: dict[str, tuple[frozenset[str], str, frozenset[str], frozenset[str]]] = {
    "agent-mcp": (
        frozenset({"agent_mcp", "agent_mcp.__main__"}),
        "/agent_mcp/__main__.py",
        frozenset({"bridge", "forward"}),
        frozenset({"--log-level"}),
    ),
    "agent-index": (
        frozenset({"agent_index", "agent_index.__main__"}),
        "/agent_index/__main__.py",
        frozenset({"mcp"}),
        frozenset(),
    ),
}
_SHELL_LAUNCHER_SUFFIXES = ("", ".ps1", ".sh")


def _hosted_program(path: str) -> bool:
    text = path.replace("\\", "/")
    name = text.rsplit("/", 1)[-1]
    return _HOSTED_PROGRAM.fullmatch(name) is not None or "/@github/copilot/" in text.casefold()


def _hosted_module(launch: _Launch) -> bool:
    """Whether ``launch`` directly executes a stateless hosted-session wrapper module."""
    if launch.module is not None:
        return launch.module in _HOSTED_MODULES
    if launch.script is not None:
        normalized = launch.script.replace("\\", "/").casefold()
        return normalized.endswith("/agent_worktrees/normalized_backend.py")
    return False


def _leading_verb(args: Sequence[str], valued_options: frozenset[str]) -> str | None:
    """Return the subcommand token after known pre-verb options, or ``None``."""
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            return None
        name, has_eq, _ = token.partition("=")
        if has_eq:
            if name not in valued_options:
                return None
            index += 1
            continue
        if token in valued_options:
            if index + 1 >= len(args):
                return None
            index += 2
            continue
        if token.startswith("-"):
            return None
        return token
    return None


def _hosted_stdio_server(launch: _Launch) -> bool:
    """Whether ``launch`` directly executes a Copilot-session-owned stdio MCP server."""
    if launch.module is not None:
        for modules, _suffix, verbs, valued in _HOSTED_STDIO_SERVERS.values():
            if launch.module in modules:
                return _leading_verb(launch.args, valued) in verbs
        return False
    if launch.script is not None:
        normalized = launch.script.replace("\\", "/").casefold()
        name = normalized.rsplit("/", 1)[-1]
        for launcher_name, (_modules, suffix, verbs, valued) in _HOSTED_STDIO_SERVERS.items():
            if name in (launcher_name, f"{launcher_name}-script.py") or normalized.endswith(suffix):
                return _leading_verb(launch.args, valued) in verbs
        return False
    argv0_name = launch.argv0.replace("\\", "/").rsplit("/", 1)[-1].casefold()
    for launcher_name, (_modules, _suffix, verbs, valued) in _HOSTED_STDIO_SERVERS.items():
        if any(argv0_name == launcher_name + ext for ext in LAUNCHER_SUFFIXES):
            return _leading_verb(launch.args, valued) in verbs
    script, trailing = _unwrap_shell_script(launch)
    if script is not None:
        script_name = script.replace("\\", "/").rsplit("/", 1)[-1].casefold()
        for launcher_name, (_modules, _suffix, verbs, valued) in _HOSTED_STDIO_SERVERS.items():
            if any(script_name == launcher_name + ext for ext in _SHELL_LAUNCHER_SUFFIXES):
                return _leading_verb(trailing, valued) in verbs
    return False


def hosted_session(process: ProcessInfo) -> bool:
    """Whether ``process`` belongs to a hosted Copilot session's launch chain.

    The multiplexer server, the pane and launch-command shells, the session-host
    archive, the ``agent_worktrees.normalized_backend`` session wrapper,
    session-owned stdio MCP servers (``agent-mcp bridge``/``forward`` and
    ``agent-index mcp``), and the Copilot CLI end only with the session. Only
    the program the process runs counts (its image, invoked path, script or
    module; the Copilot CLI by the name its command line invokes, since a
    self-updated CLI runs from a renamed image), never its arguments:
    ``agent-worktrees run -- psmux ...`` or
    ``agent-worktrees run -- ... normalized_backend`` is a state writer. The
    session's hooks and commands resolve the selected footprint per call, so
    the migration follows them rather than waiting for them.
    """
    launch = _launch(process)
    if launch is not None and not launch.inline:
        unwrapped = _unwrap_uv_run(launch)
        if unwrapped is not None:
            launch = unwrapped
        if not launch.inline and (_hosted_module(launch) or _hosted_stdio_server(launch)):
            return True
    programs = [process.exe]
    if launch is not None and not launch.inline:
        if launch.script is not None and launch.module is None:
            programs.append(launch.script)
        elif launch.script is None and launch.module is None:
            programs += [launch.argv0, _shell_script(launch)]
    return any(_hosted_program(program) for program in programs if program)


# Holders with no stop verb: the drain waits for each, so the plan says how it ends.
OPERATOR_STEPS: tuple[tuple[str, Callable[[str], bool], str], ...] = (
    (
        "dispatch-supervisor", _pattern(r"\bagent[_-]dispatch\b.*\bsupervise\b"),
        "stop the agent-dispatch supervisor (its scheduled task or service) before the drain: "
        "it starts autonomous sessions; activation does not start it, so start it again "
        "after the migration",
    ),
    (
        "picker",
        _pattern(r"\bworktree_manager\b.*\s--project(?:\s|=)|command-errors\.pyz.*\sresolve\s"),
        "close the Picker window; reopen it after the migration",
    ),
    (
        "picker-streamer", _pattern(r"agent_worktrees.*\slist\b.*--follow"),
        "ends with its Picker window",
    ),
    (
        "bridge-carrier", _pattern(r"agent[_-]bridge.*\scarrier\b"),
        "ends with its bridge session",
    ),
    (
        "bridge-daemon", _bridge_daemon,
        "'agent-bridge service stop' terminates the daemon and every session it hosts, so "
        "migrate does not run it: end the bridge sessions and run it before --apply; "
        "agent-bridge commands are refused during the migration's maintenance, which also "
        "keeps the daemon from restarting, and the drain stops before copying if it still "
        "runs; activation does not start it either, so it starts on its first use after the "
        "migration",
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


def _index_pids(roots: Iterable[Path]) -> set[int]:
    """PIDs the Index services in ``roots`` published to their routing and endpoint records."""
    pids: set[int] = set()
    for root in roots:
        if root.name.lstrip(".") != "agent-index":
            continue
        records: list[object] = []
        for path in (root / "active.json", root / "run" / "endpoint.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict):
                # The zdd routing table names its serving and previous cells.
                records.extend([data, data.get("active"), data.get("previous")])
        pids.update(pid for pid in map(_recorded_pid, records) if pid is not None)
    return pids


def state_writers(roots: Iterable[Path]) -> Callable[[ProcessInfo], bool]:
    """State writers the root scan cannot see, because their command lines name no root.

    The bridge daemon runs a base interpreter with an inline bootstrap, and on
    Windows the Index service can run ``-m agent_index`` from a shared base
    interpreter, so each is attributed to a footprint through the PID records it
    keeps in its own root (bridge pid and port-lock files; Index routing table
    and endpoint rendezvous). Those records are read at each match, so a daemon
    started during the drain is still found.
    """
    scoped = list(roots)

    def writes(process: ProcessInfo) -> bool:
        text = _text(process)
        if _bridge_daemon(text):
            return process.pid in _bridge_pids(scoped)
        found = service_for(process)
        return found is not None and found.app == "agent-index" and process.pid in _index_pids(scoped)

    return writes


def service_for(process: ProcessInfo) -> Service | None:
    return next((service for service in SERVICES if service.matches(process)), None)


def incoming_writer_blockers(
    holders: Sequence[ProcessInfo],
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """E12: classify incoming-side writers that quiesce/drain will not stop."""
    blockers = [
        classify(process) for process in holders
        if not hosted_session(process)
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


def classify(process: ProcessInfo) -> dict[str, Any]:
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
    if hosted_session(process):
        return {**record, "class": "hosted-session", "advice": HOSTED_ADVICE}
    text = _text(process)
    for name, matches, advice in OPERATOR_STEPS:
        if matches(text):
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
    return next(entry for entry in SERVICES if entry.app == app)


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
