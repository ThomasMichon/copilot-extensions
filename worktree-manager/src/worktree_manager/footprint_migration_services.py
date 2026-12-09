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
import shutil
import stat
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .footprint_migration_copy import write_json_private, write_private
from .footprint_migration_processes import ProcessInfo
from .footprint_migration_state import APPLICATIONS, SSH_CARRIERS

SNAPSHOT_SCHEMA = "copilot-extensions.footprint-migration-launchers"
LAUNCHER_SUFFIXES = ("", ".ps1", ".cmd", ".bat", ".sh", ".exe")
_POSIX = os.name != "nt"


@dataclass(frozen=True)
class Service:
    """A long-lived application process with declared lifecycle verbs."""

    app: str
    stop: tuple[str, ...]
    start: tuple[str, ...]
    matches: Callable[[str], bool]
    note: str | None = None


def _pattern(expression: str) -> Callable[[str], bool]:
    compiled = re.compile(expression, re.IGNORECASE)
    return lambda text: compiled.search(text) is not None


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
        "agent-vault", ("stop",), ("start",), _pattern(r"\bagent_vault\.service\b"),
        note="the vault service restarts locked: run 'agent-vault unlock' after the migration",
    ),
    Service(
        "agent-index", ("stop",), ("restart",),
        _pattern(r"\bagent[_-]index[\"']?\s+(?:start|__cell-start|serve)\b"),
    ),
    Service(
        "agent-dispatch", ("_stop-coordinator",), ("_ensure-coordinator",),
        _pattern(r"\bagent[_-]dispatch[\"']?\s+(?:--local\s+)?serve\b"),
    ),
    # The status monitor has no stop verb: the Manager retires it through its own
    # control surface (footprint_migration_monitor); its restart verb starts the
    # selected footprint's monitor. Its restart, cleanup and reap helpers are not it.
    Service(
        "agent-worktrees", (), ("status-monitor-restart",),
        _pattern(r"\bagent_worktrees[\"']?\s+status-monitor(?=$|[\s\"'])"),
    ),
)
RETIRE_ADVICE = (
    "retired through its control surface's shutdown (terminated by process identity after "
    "the grace); without a process identity, end it before the drain timeout"
)

_HOSTED = re.compile(
    r"session-host-[0-9a-f]+\.pyz|(?:pane-launch|launch-command)\.(?:ps1|sh)\b"
    r"|[\\/]psmux(?:\.exe)?\b|[\\/]@github[\\/]copilot[\\/]",
    re.IGNORECASE,
)
# A self-updated Copilot CLI keeps running from its renamed image.
_COPILOT = re.compile(r"copilot(?:\.exe)?(?:\.old-\d+-\d+)?", re.IGNORECASE)
_FIRST = re.compile(r'\s*(?:"([^"]*)"|(\S+))')
HOSTED_ADVICE = (
    "a hosted Copilot session and its launch chain follow the move: the selected "
    "footprint's entry points serve its next hook or command, so it keeps running"
)


def hosted_session(process: ProcessInfo) -> bool:
    """Whether ``process`` belongs to a hosted Copilot session's launch chain.

    The multiplexer server, the pane and launch-command shells, the session-host
    archive and the Copilot CLI (by the program its command line names, since a
    self-updated CLI runs from a renamed image) end only with the session. The
    session's hooks and commands resolve the selected footprint per call, so the
    migration follows them rather than waiting for them.
    """
    text = process.cmdline or ""
    if _HOSTED.search(text):
        return True
    first = _FIRST.match(text)
    names = [first.group(1) or first.group(2)] if first else []
    names.append(process.exe or "")
    return any(
        _COPILOT.fullmatch(name.replace("\\", "/").rsplit("/", 1)[-1]) is not None
        for name in names if name
    )


# Holders with no stop verb: the drain waits for each, so the plan says how it ends.
OPERATOR_STEPS: tuple[tuple[str, Callable[[str], bool], str], ...] = (
    (
        "dispatch-supervisor", _pattern(r"\bagent[_-]dispatch\b.*\bsupervise\b"),
        "stop the agent-dispatch supervisor (its scheduled task or service) before the drain: "
        "it starts autonomous sessions; start it again after the migration",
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
        "migrate does not run it: end the bridge sessions, then run it before the drain "
        "timeout; the daemon restarts on the next agent-bridge command",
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
    text = _text(process)
    return next((service for service in SERVICES if service.matches(text)), None)


def classify(process: ProcessInfo) -> dict[str, Any]:
    """Name the receiver or the operator step that ends one holder."""
    record: dict[str, Any] = {"pid": process.pid, "exe": process.exe, "cmdline": process.cmdline}
    service = service_for(process)
    if service is not None:
        record.update({
            "class": "service", "app": service.app, "start": [service.app, *service.start],
        })
        if service.stop:
            record["stop"] = [service.app, *service.stop]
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
        "AGENT_RT_ROOT", "AGENT_CONTAINERS_STATE_DIR",
        "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__",
        *(prefix + suffix for prefix in prefixes for suffix in suffixes),
    }
    source = os.environ if environ is None else environ
    return {key: value for key, value in source.items() if key.upper() not in dropped}


def bin_dir(home: Path) -> Path:
    return home / ".local" / "bin"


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
