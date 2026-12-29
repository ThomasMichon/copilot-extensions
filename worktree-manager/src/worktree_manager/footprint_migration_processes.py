"""Read-only process census for the footprint migration drain.

The migration never signals a process it finds: a command-line or executable
match under a state root is evidence that something may still write there, not
proof of ownership. Callers stop before copying while any holder remains.
"""

from __future__ import annotations

import ctypes as c
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass(frozen=True)
class ProcessInfo:
    pid: int
    parent: int | None
    exe: str | None
    cmdline: str | None
    # Platform start-time ticks, comparable only within one enumeration.
    started: int | None = None
    # Argument boundaries where the platform keeps them (Linux /proc).
    argv: tuple[str, ...] | None = None


Enumerator = Callable[[], list[ProcessInfo]]


def _windows_snapshot() -> dict[int, int]:
    from ctypes import wintypes as w

    from .windows_daemon_observation import _close, _native, _ProcessEntry

    native = _native()
    kernel = native.k
    kernel.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = w.HANDLE
    kernel.Process32FirstW.argtypes = [w.HANDLE, c.POINTER(_ProcessEntry)]
    kernel.Process32FirstW.restype = w.BOOL
    kernel.Process32NextW.argtypes = [w.HANDLE, c.POINTER(_ProcessEntry)]
    kernel.Process32NextW.restype = w.BOOL
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    if snapshot == c.c_void_p(-1).value:
        raise OSError("Native process census failed")
    try:
        entry = _ProcessEntry()
        entry.size = c.sizeof(entry)
        if not kernel.Process32FirstW(snapshot, c.byref(entry)):
            raise OSError("Native process census could not read its first entry")
        parents = {int(entry.pid): int(entry.parent)}
        while kernel.Process32NextW(snapshot, c.byref(entry)):
            parents[int(entry.pid)] = int(entry.parent)
        return parents
    finally:
        _close(native, snapshot)


def _windows_image(pid: int) -> str | None:
    from ctypes import wintypes as w

    from .windows_daemon_observation import _process

    try:
        with _process(pid) as (native, handle):
            query = native.k.QueryFullProcessImageNameW
            query.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, c.POINTER(w.DWORD)]
            query.restype = w.BOOL
            size = w.DWORD(32768)
            buffer = c.create_unicode_buffer(size.value)
            if not query(handle, 0, buffer, c.byref(size)):
                return None
            return buffer.value or None
    except OSError:
        return None


def _windows_started(pid: int) -> int | None:
    from .windows_daemon_observation import process_start_time

    try:
        return int(process_start_time(pid))
    except (OSError, ValueError):
        return None


def _windows_processes() -> list[ProcessInfo]:
    from .windows_daemon_observation import process_command_line

    result = []
    for pid, parent in _windows_snapshot().items():
        if pid in (0, 4):
            continue
        try:
            command: str | None = process_command_line(pid)
        except OSError:
            command = None
        result.append(
            ProcessInfo(pid, parent, _windows_image(pid), command, _windows_started(pid))
        )
    return result


def linux_command(raw: bytes) -> tuple[str | None, tuple[str, ...] | None]:
    """The display command line and its NUL-separated arguments."""
    parts = raw.rstrip(b"\0").split(b"\0") if raw.rstrip(b"\0") else []
    argv = tuple(part.decode("utf-8", "replace") for part in parts)
    return (" ".join(argv).strip() or None), (argv or None)


def _linux_processes() -> list[ProcessInfo]:
    result = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            stat_text = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            fields = stat_text[stat_text.rindex(")") + 2:].split()
            # Fields after the command start at stat(5) field 3: ppid is 4, starttime 22.
            parent, started = int(fields[1]), int(fields[19])
        except (OSError, ValueError, IndexError):
            continue
        try:
            exe: str | None = os.readlink(entry / "exe")
        except OSError:
            exe = None
        try:
            command, argv = linux_command((entry / "cmdline").read_bytes())
        except OSError:
            command, argv = None, None
        result.append(ProcessInfo(pid, parent, exe, command, started, argv))
    return result


def _ps_processes() -> list[ProcessInfo]:
    prior: dict[int, int | None] = {}
    if sys.platform == "darwin":
        ids = subprocess.run(
            ["ps", "-ax", "-o", "pid="], capture_output=True, text=True, check=True, timeout=30,
        )
        prior = {int(word): start_ticks(int(word)) for word in ids.stdout.split() if word.isdigit()}
    completed = subprocess.run(
        ["ps", "-axww", "-o", "pid=,ppid=,command="],
        capture_output=True, text=True, check=True, timeout=30,
    )
    result = []
    for line in completed.stdout.splitlines():
        fields = line.split(None, 2)
        if len(fields) < 2 or not fields[0].isdigit() or not fields[1].isdigit():
            continue
        command = fields[2] if len(fields) > 2 else None
        pid = int(fields[0])
        # A PID reused around ps must not lend its old command line to a new birth.
        started = prior.get(pid)
        if started is not None and start_ticks(pid) != started:
            started = None
        result.append(ProcessInfo(pid, int(fields[1]), None, command, started))
    return result


def enumerate_processes() -> list[ProcessInfo]:
    """Every observable process with its parent, image path and command line."""
    if os.name == "nt":
        return _windows_processes()
    if sys.platform.startswith("linux") and Path("/proc/self/stat").exists():
        return _linux_processes()
    return _ps_processes()


def start_ticks(pid: int) -> int | None:
    """``pid``'s start time in the census's units, or ``None`` when unknowable."""
    if os.name == "nt":
        return _windows_started(pid)
    if sys.platform == "darwin":
        from .footprint_follow import _start_ticks

        return _start_ticks(pid)
    if not sys.platform.startswith("linux"):
        return None
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        return int(text[text.rindex(")") + 2:].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def _normalize(text: str) -> str:
    if text.startswith("\\\\?\\UNC\\"):
        text = "\\\\" + text[8:]
    elif text.startswith("\\\\?\\"):
        text = text[4:]
    return text.replace("\\", "/").casefold() if os.name == "nt" else text


def _root_pattern(root: Path) -> re.Pattern[str]:
    text = _normalize(str(root)).rstrip("/")
    # A root must end at a path boundary: ~/.agent-index is not ~/.agent-index-service.
    return re.compile(re.escape(text) + r"(?=$|[/\"'\s;,:=])")


def _under(value: str | None, patterns: Iterable[re.Pattern[str]]) -> bool:
    if not value:
        return False
    text = _normalize(value)
    return any(pattern.search(text) for pattern in patterns)


def _linked(parent: ProcessInfo | None, child: ProcessInfo) -> bool:
    """Whether ``child.parent`` still names ``parent``, not a reused PID.

    Windows keeps a dead parent's PID in its children, and that PID can be
    reused; a parent started after its child is a different process.
    """
    if parent is None:
        return False
    if parent.started is None and child.started is None:
        return True
    return (
        parent.started is not None and child.started is not None
        and parent.started <= child.started
    )


def _family(processes: list[ProcessInfo], pid: int) -> tuple[list[int], set[int]]:
    """This process's verified ancestor chain (nearest first) and its descendants."""
    by_pid = {process.pid: process for process in processes}
    ancestors: list[int] = []
    current = by_pid.get(pid)
    while current is not None and current.parent:
        parent = by_pid.get(current.parent)
        if parent is None or parent.pid == pid or parent.pid in ancestors:
            break
        if not _linked(parent, current):
            break
        ancestors.append(parent.pid)
        current = parent
    descendants = {pid}
    changed = True
    while changed:
        changed = False
        for process in processes:
            if process.pid in descendants or process.parent not in descendants:
                continue
            if process.parent == pid and pid not in by_pid:
                linked = True
            else:
                linked = _linked(by_pid.get(process.parent or -1), process)
            if linked:
                descendants.add(process.pid)
                changed = True
    return ancestors, descendants


_LAUNCHER = "worktree-manager"
_SUBCOMMAND = "footprint"
_LAUNCHER_MODULES = ("worktree_manager", "worktree_manager.__main__")
_MIGRATION_MODULE = "worktree_manager.footprint_migration"
_MANAGER_MODULE = "worktree_manager"
_TOKEN = re.compile(r'"[^"]*"|\S+')
_INTERPRETER = re.compile(r"(?:pythonw?|pyw?)(?:\d+(?:\.\d+)*)?")
# Retained runtimes run ``<python> <slot>/.runtime-bootstrap/runtime_launcher.py -m <module> ...``.
_BOOTSTRAP = "/.runtime-bootstrap/runtime_launcher.py"


def _stem(token: str) -> str:
    name = token.strip("\"'").replace("\\", "/").rsplit("/", 1)[-1].casefold()
    for suffix in ("-script.py", ".exe", ".py"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


@dataclass(frozen=True)
class _Launch:
    """The program a command line runs: a native image, a script or a module.

    Its arguments are data: ``agent-worktrees run -- <carrier>`` runs the wrapper,
    not the carrier it names.
    """

    argv0: str
    script: str | None = None
    module: str | None = None
    args: tuple[str, ...] = ()
    inline: bool = False


def _interpreted(argv0: str, tokens: Iterable[str]) -> _Launch:
    rest = iter(tokens)
    bootstrap: str | None = None
    for token in rest:
        if token == "-m":
            return _Launch(argv0, bootstrap, next(rest, ""), tuple(rest))
        if token.startswith(("-X", "-W")):
            if len(token) == 2:
                next(rest, "")
            continue
        if token == "-c" or (
            token.startswith("-") and not token.startswith("--") and "c" in token[1:]
        ):
            return _Launch(argv0, bootstrap, inline=True)
        if token.startswith("-"):
            continue
        if bootstrap is None and _normalize(token).endswith(_BOOTSTRAP):
            bootstrap = token
            continue
        if bootstrap is not None:
            return _Launch(argv0, bootstrap, args=(token, *rest))
        return _Launch(argv0, token, args=tuple(rest))
    return _Launch(argv0, bootstrap)


def _launch(process: ProcessInfo) -> _Launch | None:
    tokens = (
        list(process.argv)
        if process.argv
        else [token.strip("\"'") for token in _TOKEN.findall(process.cmdline or "")]
    )
    if not tokens:
        return None
    if _INTERPRETER.fullmatch(_stem(tokens[0])):
        return _interpreted(tokens[0], tokens[1:])
    return _Launch(tokens[0], args=tuple(tokens[1:]))


def _identities(process: ProcessInfo, launch: _Launch | None) -> tuple[str | None, ...]:
    """Paths naming the program this process runs; none for inline ``-c`` code.

    A script launch is its script (the bootstrap for retained runtimes); anything
    else is its image or invoked path, since a Linux venv interpreter resolves to
    its base image.
    """
    if launch is None:
        return (process.exe,)
    if launch.inline:
        return ()
    if launch.script is not None:
        return (launch.script,)
    return (process.exe, launch.argv0)


def _at(values: Iterable[str | None], patterns: Iterable[re.Pattern[str]]) -> bool:
    """Whether any of ``values`` is a path at or under one of the roots."""
    texts = [_normalize(value) for value in values if value]
    return any(pattern.match(text) for pattern in patterns for text in texts)


def _holds_lease(process: ProcessInfo, leases: Mapping[int, set[str]]) -> bool:
    """Whether a writer lease names ``process``; an unknown start errs toward holding."""
    starts = leases.get(process.pid)
    if not starts:
        return False
    return "-" in starts or process.started is None or str(process.started) in starts


def _manager_daemon(launch: _Launch | None) -> bool:
    return (
        launch is not None and launch.module == _MANAGER_MODULE
        and launch.args[:1] == ("mux-daemon",) and "run" in launch.args[1:]
    )


_READ_ONLY_MIGRATION_MODES = frozenset({"--status", "--plan", "--repair-fence"})
_MUTATING_MIGRATION_MODES = frozenset({"--apply", "--rollback", "--settle-launch", "--confirm-fence"})
_SHELL_HOSTS = frozenset({"pwsh", "powershell", "bash", "sh", "dash", "zsh"})
_PWSH_INLINE = frozenset({"-c", "-command", "-encodedcommand", "-ec", "-e", "-commandwithargs", "-cwa"})
_SHELL_VALUED = frozenset({
    "-executionpolicy", "-ep", "-ex", "-workingdirectory", "-wd", "-windowstyle", "-w",
    "-configurationname", "-inputformat", "-outputformat", "-settingsfile", "-custompipename",
    "-psconsolefile", "-version", "-o", "--rcfile", "--init-file",
})


def _unwrap_shell_script(launch: _Launch) -> tuple[str | None, tuple[str, ...]]:
    """Return ``(script, trailing_args)`` for a non-inline shell wrapper, else ``(None, ())``."""
    host = _stem(launch.argv0)
    if host not in _SHELL_HOSTS:
        return None, ()
    is_pwsh = host in ("pwsh", "powershell")
    args = launch.args
    index = 0
    while index < len(args):
        token = args[index]
        lowered = token.casefold()
        if is_pwsh and lowered in ("-file", "-f"):
            if index + 1 < len(args):
                return args[index + 1], args[index + 2:]
            return None, ()
        if not is_pwsh and lowered == "--":
            if index + 1 < len(args):
                return args[index + 1], args[index + 2:]
            return None, ()
        if is_pwsh and lowered in _PWSH_INLINE:
            return None, ()
        if (
            not is_pwsh
            and lowered.startswith("-")
            and not lowered.startswith("--")
            and ("c" in lowered[1:] or "s" in lowered[1:])
        ):
            return None, ()
        if lowered in _SHELL_VALUED:
            index += 2
            continue
        if lowered.startswith("-"):
            index += 1
            continue
        return token, args[index + 1:]
    return None, ()


_UV_GLOBAL_FLAGS = frozenset({
    "-q", "--quiet", "-v", "--verbose", "-n", "--no-cache", "--offline", "--no-offline",
    "--no-config", "--no-progress", "--native-tls", "--system-certs",
    "--no-python-downloads", "--allow-python-downloads", "--managed-python", "--no-managed-python",
})
_UV_GLOBAL_VALUED = frozenset({
    "--color", "--cache-dir", "--directory", "--project", "--config-file",
    "--allow-insecure-host", "--python-preference", "--python-fetch",
})
_UV_RUN_FLAGS = _UV_GLOBAL_FLAGS | frozenset({
    "--locked", "--frozen", "--no-dev", "--dev", "--only-dev", "--no-editable",
    "--exact", "--isolated", "--active", "--no-active", "--no-sync", "--no-project",
    "--no-env-file", "--all-extras", "--all-groups", "--no-default-groups",
    "--no-all-groups", "--all-packages", "--no-index", "--no-sources",
    "--no-build-isolation", "--no-build", "--no-binary",
})
_UV_RUN_VALUED = _UV_GLOBAL_VALUED | frozenset({
    "--link-mode", "-p", "--python", "--package", "--extra", "--no-extra",
    "--group", "--no-group", "--only-group", "--no-editable-package", "--env-file",
    "--python-platform", "--index", "--default-index", "-i", "--index-url",
    "--extra-index-url", "-f", "--find-links", "--index-strategy", "--keyring-provider",
})


def _unwrap_uv_run(launch: _Launch) -> _Launch | None:
    """Return the inner launch for a non-syncing ``uv run`` wrapper, else ``None``."""
    if _stem(launch.argv0) != "uv" or launch.module is not None or launch.script is not None:
        return None
    args = launch.args
    index = 0
    while index < len(args):
        token = args[index]
        if token == "run":
            index += 1
            break
        if not token.startswith("-"):
            return None
        name, has_eq, _ = token.partition("=")
        if has_eq:
            if name not in _UV_GLOBAL_VALUED:
                return None
            index += 1
        elif token in _UV_GLOBAL_FLAGS:
            index += 1
        elif token in _UV_GLOBAL_VALUED:
            if index + 1 >= len(args):
                return None
            index += 2
        else:
            return None
    else:
        return None
    no_sync = False
    no_project = False
    module_mode = False
    while index < len(args):
        token = args[index]
        if token == "--":
            index += 1
            break
        if token in ("-m", "--module"):
            module_mode = True
            index += 1
            continue
        if not token.startswith("-"):
            break
        name, has_eq, _ = token.partition("=")
        if has_eq:
            if name not in _UV_RUN_VALUED:
                return None
            index += 1
        elif token in _UV_RUN_FLAGS:
            if token == "--no-sync":
                no_sync = True
            elif token == "--no-project":
                no_project = True
            index += 1
        elif token in _UV_RUN_VALUED:
            if index + 1 >= len(args):
                return None
            index += 2
        else:
            return None
    if not (no_sync or no_project) or index >= len(args):
        return None
    inner_tokens = args[index:]
    if module_mode:
        return _Launch(launch.argv0, module=inner_tokens[0], args=tuple(inner_tokens[1:]))
    if _INTERPRETER.fullmatch(_stem(inner_tokens[0])):
        return _interpreted(inner_tokens[0], inner_tokens[1:])
    return _Launch(inner_tokens[0], args=tuple(inner_tokens[1:]))


def _script_stem(token: str) -> str:
    name = _stem(token)
    for suffix in (".ps1", ".cmd", ".bat", ".sh"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def read_only_migration(process: ProcessInfo, launch: _Launch | None = None) -> bool:
    """Whether ``process`` is a read-only ``footprint migrate`` observer."""
    parsed = _launch(process) if launch is None else launch
    if parsed is None or parsed.inline:
        return False
    unwrapped_uv = _unwrap_uv_run(parsed)
    if unwrapped_uv is not None:
        parsed = unwrapped_uv
        if parsed.inline:
            return False
    rest: tuple[str, ...]
    if parsed.module == _MIGRATION_MODULE or (
        parsed.module is None and parsed.script is not None
        and _stem(parsed.script) == "footprint_migration"
    ):
        rest = parsed.args
    elif parsed.module in _LAUNCHER_MODULES or (
        parsed.module is None and _script_stem(parsed.script or parsed.argv0) == _LAUNCHER
    ):
        if parsed.args[:2] != (_SUBCOMMAND, "migrate"):
            return False
        rest = parsed.args[2:]
    elif parsed.module is None and parsed.script is None:
        script, trailing = _unwrap_shell_script(parsed)
        if script is None or _script_stem(script) != _LAUNCHER or trailing[:2] != (_SUBCOMMAND, "migrate"):
            return False
        rest = trailing[2:]
    else:
        return False
    flags = {arg.partition("=")[0] for arg in rest}
    return bool(flags & _READ_ONLY_MIGRATION_MODES) and not (flags & _MUTATING_MIGRATION_MODES)


def launches_migration(process: ProcessInfo) -> bool:
    """Whether the program this process runs is the migrate command itself.

    Only ``worktree-manager footprint ...`` (or ``python -m worktree_manager footprint``)
    counts: the same Manager program runs daemons and Pickers that write state, and
    ``agent-worktrees run -- worktree-manager footprint`` names the command only as an
    argument while being a state writer itself.
    """
    launch = _launch(process)
    if launch is None or launch.inline:
        return False
    unwrapped_uv = _unwrap_uv_run(launch)
    if unwrapped_uv is not None:
        launch = unwrapped_uv
        if launch.inline:
            return False
    if launch.module is not None:
        if launch.module == _MIGRATION_MODULE:
            return True
        return launch.module in _LAUNCHER_MODULES and launch.args[:1] == (_SUBCOMMAND,)
    program = _stem(launch.script or launch.argv0)
    if launch.script is not None and program == "footprint_migration":
        return True
    return program == _LAUNCHER and launch.args[:1] == (_SUBCOMMAND,)


@dataclass(frozen=True)
class Census:
    holders: tuple[ProcessInfo, ...]
    excluded: tuple[tuple[str, ProcessInfo], ...]
    # Ancestors of this process that hold a root: waiting cannot drain them.
    hosting: tuple[ProcessInfo, ...] = ()

    def report(self) -> dict[str, object]:
        return {
            "holders": [asdict(process) for process in self.holders],
            "excluded": [{"reason": reason, **asdict(process)} for reason, process in self.excluded],
            "hosting": [asdict(process) for process in self.hosting],
        }


def is_native_session_host(executable: str, roots: Iterable[Path]) -> bool:
    return _at((executable,), (_root_pattern(root) for root in roots))


def census(
    roots: Iterable[Path], *, protected: Iterable[Path] = (), session_hosts: Iterable[Path] = (),
    manager_daemon_roots: Iterable[Path] = (), enumerator: Enumerator = enumerate_processes,
    self_pid: int | None = None, writers: Callable[[ProcessInfo], bool] | None = None,
    hosted: Callable[[ProcessInfo], bool] | None = None,
    waiting: Callable[[], Mapping[int, str]] | None = None,
    leased: Callable[[], Iterable[tuple[int, str]]] | None = None,
) -> Census:
    """Processes whose image or command line is under ``roots``.

    ``writers`` names further state writers whose image and command line do not
    mention a root (a daemon launched from a shared interpreter, say); they are
    judged by the same exclusions. ``leased`` names the process incarnations
    (PID and start time, ``-`` for any) that leased themselves as writers
    before reading the fence, such as hooks running payload scripts under a
    shared interpreter; they are holders too. This process and its descendants
    are excluded, and so are ancestors that
    only launch the migrate command. Other ancestors under a root, such as
    ``agent-worktrees run`` (which writes its owner record when its child
    exits), are holders reported in ``hosting``. Protected SSH carriers,
    terminal-multiplexer session hosts (they host sessions and write no
    migrated state) and the Manager's own mux daemon, which the switch step
    retires, are excluded too, judged by the program each process runs rather
    than paths its arguments mention. ``hosted`` names the launch chain of a
    hosted Copilot session, which follows the move instead of draining, and
    ``waiting`` the processes parked at the migration's write fence, by PID
    with the start time each registered: a registration exempts only that
    process incarnation, never a later process reusing its PID. Each
    exclusion is reported.
    """
    patterns = [_root_pattern(root) for root in roots]
    carrier = [_root_pattern(root) for root in protected]
    hosts = [_root_pattern(root) for root in session_hosts]
    managers = [_root_pattern(root) for root in manager_daemon_roots]
    processes = enumerator()
    me = os.getpid() if self_pid is None else self_pid
    chain, descendants = _family(processes, me)
    ancestors = set(chain)
    holders: list[ProcessInfo] = []
    hosting: list[ProcessInfo] = []
    excluded: list[tuple[str, ProcessInfo]] = []
    parked = waiting() if waiting is not None else {}
    leases: dict[int, set[str]] = {}
    for pid, start in leased() if leased is not None else ():
        leases.setdefault(pid, set()).add(start)
    for process in processes:
        leased_writer = _holds_lease(process, leases)
        if not (
            _under(process.exe, patterns) or _under(process.cmdline, patterns)
            or leased_writer
            or (writers is not None and writers(process))
        ):
            continue
        if leased_writer and process.started is None and process.pid != me:
            # An unpaired command line cannot exempt a leased PID for another incarnation.
            holders.append(process)
            if process.pid in ancestors:
                hosting.append(process)
            continue
        launch = _launch(process)
        program = _identities(process, launch)
        if process.pid in descendants:
            reason = "migration"
        elif process.pid in ancestors and launches_migration(process):
            reason = "migration-launcher"
        elif read_only_migration(process, launch):
            reason = "migration-observer"
        elif _at(program, carrier):
            reason = "protected-ssh-carrier"
        elif hosted is not None and hosted(process):
            reason = "hosted-session"
        elif process.started is not None and parked.get(process.pid) == str(process.started):
            reason = "fence-waiting"
        elif _at((process.exe,), hosts):
            reason = "session-host"
        elif _manager_daemon(launch) and _at(program, managers):
            reason = "manager-daemon"
        else:
            holders.append(process)
            if process.pid in ancestors:
                hosting.append(process)
            continue
        excluded.append((reason, process))
    trampoline_check = getattr(hosted, "trampoline_parent", None) if hosted is not None else None
    if callable(trampoline_check) and holders:
        hosted_pids = {proc.pid for reason, proc in excluded if reason == "hosted-session"}
        if hosted_pids:
            children_by_parent: dict[int, list[ProcessInfo]] = {}
            for proc in processes:
                if proc.parent is not None:
                    children_by_parent.setdefault(proc.parent, []).append(proc)
            still_held: list[ProcessInfo] = []
            for proc in holders:
                kids = [k for k in children_by_parent.get(proc.pid, ()) if _linked(proc, k)]
                if (
                    kids
                    and all(k.pid in hosted_pids for k in kids)
                    and any(bool(trampoline_check(proc, k)) for k in kids)
                ):
                    excluded.append(("hosted-session", proc))
                else:
                    still_held.append(proc)
            holders = still_held
            held_pids = {proc.pid for proc in holders}
            hosting = [proc for proc in hosting if proc.pid in held_pids]
    return Census(tuple(holders), tuple(excluded), tuple(hosting))


def drain(
    roots: Iterable[Path], *, timeout: float, protected: Iterable[Path] = (),
    session_hosts: Iterable[Path] = (), manager_daemon_roots: Iterable[Path] = (),
    enumerator: Enumerator = enumerate_processes, interval: float = 0.5,
    sleep: Callable[[float], None] = time.sleep, monotonic: Callable[[], float] = time.monotonic,
    writers: Callable[[ProcessInfo], bool] | None = None,
    hosted: Callable[[ProcessInfo], bool] | None = None,
    waiting: Callable[[], Mapping[int, str]] | None = None,
    leased: Callable[[], Iterable[tuple[int, str]]] | None = None,
) -> Census:
    """Wait up to ``timeout`` seconds for every holder of ``roots`` to exit."""
    roots, protected = tuple(roots), tuple(protected)
    session_hosts, manager_daemon_roots = tuple(session_hosts), tuple(manager_daemon_roots)
    deadline = monotonic() + max(0.0, timeout)
    while True:
        result = census(
            roots, protected=protected, session_hosts=session_hosts,
            manager_daemon_roots=manager_daemon_roots, enumerator=enumerator, writers=writers,
            hosted=hosted, waiting=waiting, leased=leased,
        )
        # An ancestor never exits while this process waits on it.
        if not result.holders or result.hosting or monotonic() >= deadline:
            return result
        sleep(min(interval, max(0.0, deadline - monotonic())))
