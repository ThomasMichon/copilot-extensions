"""Real-profile isolation guard and process probes for footprint conformance.

The conformance harness installs and runs applications inside an isolated
profile. This module records the *real* profile's install-relevant surfaces
before and after a run and reports every difference, so a regression that
escapes the isolated roots (a daemon reading the OS user block, a launcher
written to the real ``~/.local/bin``, an autostart registration) fails the run
instead of silently mutating the operator's machine.
"""
from __future__ import annotations

import base64
import binascii
import codecs
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
import fnmatch
import html
import itertools
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import time
from typing import Any

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
Snapshot = dict[str, dict[str, str]]
Provider = Callable[[], dict[str, str]]
_CHUNK_BYTES = 1 << 20
_RECORD_LIMIT = 1 << 20
_ERROR_NO_MORE_ITEMS = 259


@dataclass(frozen=True)
class Change:
    surface: str
    key: str
    kind: str  # added | removed | changed
    value: str = ""

    @property
    def label(self) -> str:
        return f"{self.surface}/{self.key}"


# A changed file's content as text parts in order; raising means it could not be read completely.
ContentReader = Callable[[Change], Iterable[str]]


@dataclass
class GuardResult:
    violations: list[Change] = field(default_factory=list)
    tolerated: list[Change] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # Paths found below a violating, newly added profile directory: they name the writer.
    contents: dict[str, list[str]] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.violations and not self.errors

    def as_dict(self, limit: int = 50) -> dict[str, object]:
        result: dict[str, object] = {
            "ok": self.ok,
            "violations": [f"{c.kind} {c.label}" for c in self.violations[:limit]],
            "violation_count": len(self.violations),
            "tolerated_count": len(self.tolerated),
            "tolerated": [f"{c.kind} {c.label}" for c in self.tolerated[:limit]],
            "errors": self.errors,
        }
        if self.contents:
            result["contents"] = self.contents
        return result


def tree_entries(root: Path) -> dict[str, str]:
    """Files fingerprinted by size and mtime; directories by presence only.

    Only an absent root or an entry removed while walking is skipped; any other read
    failure propagates so the snapshot records the surface as unreadable.
    """
    entries: dict[str, str] = {}
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            iterator = os.scandir(directory)
        except FileNotFoundError:
            continue
        with iterator:
            for entry in iterator:
                path = Path(entry.path)
                key = path.relative_to(root).as_posix()
                try:
                    if entry.is_dir(follow_symlinks=False):
                        entries[key + "/"] = "dir"
                        pending.append(path)
                    else:
                        info = entry.stat(follow_symlinks=False)
                        entries[key] = f"{info.st_size}:{info.st_mtime_ns}"
                except FileNotFoundError:
                    continue
    return entries


def file_entries(files: Mapping[str, Path]) -> dict[str, str]:
    """Named regular files fingerprinted by size and mtime; an absent file or device is omitted."""
    entries: dict[str, str] = {}
    for key, path in files.items():
        try:
            info = path.stat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode):
            entries[key] = f"{info.st_size}:{info.st_mtime_ns}"
    return entries


def top_level_entries(root: Path) -> dict[str, str]:
    try:
        return {entry.name: "dir" if entry.is_dir() else "file" for entry in os.scandir(root)}
    except FileNotFoundError:
        return {}


def directory_sample(root: Path, *, limit: int = 20) -> list[str]:
    """Up to ``limit`` paths below ``root`` in breadth-first order, directories marked with ``/``.

    Read-only and best-effort: it only describes an already-detected violation. Each directory
    is read for at most ``limit`` entries, so a huge new directory cannot make it unbounded.
    """
    found: list[str] = []
    pending = [root]
    while pending and len(found) < limit:
        directory = pending.pop(0)
        try:
            with os.scandir(directory) as iterator:
                entries = sorted(itertools.islice(iterator, limit - len(found)), key=lambda entry: entry.name)
        except OSError:
            continue
        for entry in entries:
            if len(found) >= limit:
                break
            path = Path(entry.path)
            key = path.relative_to(root).as_posix()
            try:
                is_directory = entry.is_dir(follow_symlinks=False)
            except OSError:
                is_directory = False
            found.append(key + "/" if is_directory else key)
            if is_directory:
                pending.append(path)
    return found


def run_text(argv: list[str], *, env: Mapping[str, str] | None = None, timeout: float = 120) -> str:
    result = subprocess.run(
        argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, creationflags=NO_WINDOW, env=dict(env) if env is not None else None,
        stdin=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        raise RuntimeError(f"{argv[0]} exited {result.returncode}: {result.stderr[-400:]}")
    return result.stdout


def _powershell() -> str:
    import shutil

    return shutil.which("powershell") or shutil.which("pwsh") or "powershell"


_TASK_HEADER = re.compile(r"^[ \t]*<!--[ \t]*(\\[^\r\n]*?)[ \t]*-->[ \t]*\r?$", re.MULTILINE)


def task_definitions(export: str) -> dict[str, str]:
    """Each task's stable XML definition from a ``schtasks /query /xml ONE`` export.

    The definition holds actions, triggers, principal, settings (including ``Enabled``) and
    working directory; run state such as last or next run time is not part of it.
    """
    parts = _TASK_HEADER.split(export)
    definitions = {
        name: "\n".join(line.strip() for line in body.replace("</Tasks>", "").splitlines() if line.strip())
        for name, body in zip(parts[1::2], parts[2::2])
    }
    if not definitions and "<Task " in export:
        raise RuntimeError("scheduled-task export lists tasks without recognizable task headers")
    return definitions


def scheduled_tasks(env: Mapping[str, str] | None = None) -> dict[str, str]:
    return task_definitions(run_text(["schtasks", "/query", "/xml", "ONE"], env=env))


def registry_values(subkeys: Iterable[str], *, registry: Any = None) -> dict[str, str]:
    values: dict[str, str] = {}
    if registry is None:
        if sys.platform != "win32":
            return values
        import winreg

        registry = winreg
    for subkey in subkeys:
        try:
            key = registry.OpenKey(registry.HKEY_CURRENT_USER, subkey, 0, registry.KEY_READ)
        except FileNotFoundError:
            continue
        with key:
            index = 0
            while True:
                try:
                    name, value, value_type = registry.EnumValue(key, index)
                except OSError as error:
                    if getattr(error, "winerror", None) == _ERROR_NO_MORE_ITEMS:
                        break
                    raise  # a partial enumeration must not pass as a complete snapshot
                values[f"{subkey}\\{name}"] = f"{value_type}:{value!r}"
                index += 1
    return values


def crontab(env: Mapping[str, str] | None = None) -> dict[str, str]:
    try:
        result = subprocess.run(
            ["crontab", "-l"], capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, creationflags=NO_WINDOW, env=dict(env) if env is not None else None,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return {}  # without the crontab tool no user crontab can be installed
    if result.returncode != 0:
        if "no crontab for" in result.stderr.lower():
            return {}
        raise RuntimeError(f"crontab -l exited {result.returncode}: {result.stderr[-400:]}")
    return {line: "line" for line in result.stdout.splitlines() if line.strip()}


def os_user_daemon_registry() -> Path:
    """The OS user's daemon-instance registry, resolved like agent-procutil's owner.

    The owner ignores HOME, USERPROFILE, LOCALAPPDATA and XDG overrides on purpose, so a daemon
    that escapes a redirected environment still registers here.
    """
    if sys.platform == "win32":
        import ctypes

        buffer = ctypes.create_unicode_buffer(32768)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 28, None, 0, buffer) != 0:  # CSIDL_LOCAL_APPDATA
            raise OSError("the OS user's local application data folder is unavailable")
        return Path(buffer.value) / "copilot-extensions" / "daemon-instances"
    import pwd

    state = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local" / "state"
    return state / "copilot-extensions" / "daemon-instances"


@dataclass(frozen=True)
class RealProfile:
    """The real profile's install-relevant locations, captured before isolation."""

    home: Path
    daemon_registry: Path
    environment: dict[str, str]

    @classmethod
    def detect(cls, environ: Mapping[str, str] | None = None) -> RealProfile:
        environ = dict(os.environ if environ is None else environ)
        return cls(home=Path.home(), daemon_registry=os_user_daemon_registry(), environment=environ)

    @property
    def state_root(self) -> Path:
        """The per-user state root repository tooling keys its machine-local state under."""
        if sys.platform == "win32":
            return Path(self.environment.get("LOCALAPPDATA") or self.home / "AppData" / "Local")
        return Path(self.environment.get("XDG_STATE_HOME") or self.home / ".local" / "state")

    @property
    def config_root(self) -> Path:
        """The active XDG configuration directory (Git, systemd user units, autostart)."""
        return Path(self.environment.get("XDG_CONFIG_HOME") or self.home / ".config")

    def providers(self) -> dict[str, Provider]:
        home = self.home
        config = self.config_root
        git_files = {".gitconfig": home / ".gitconfig", "git/config": config / "git" / "config"}
        inherited = self.environment.get("GIT_CONFIG_GLOBAL")
        if inherited and Path(inherited) not in git_files.values():
            git_files["GIT_CONFIG_GLOBAL"] = Path(inherited)
        providers: dict[str, Provider] = {
            "home": lambda: top_level_entries(home),
            # Installers set global Git options (for example core.longpaths) in the profile.
            "git-config": lambda: file_entries(git_files),
            "copilot-extensions": lambda: tree_entries(home / ".copilot-extensions"),
            "local-bin": lambda: tree_entries(home / ".local" / "bin"),
            "daemon-registry": lambda: tree_entries(self.daemon_registry),
            # The producer's governed-feed provenance key; created once per profile, never by a run.
            "producer-state": lambda: tree_entries(
                self.state_root / "copilot-extensions" / "build-python-artifacts"
            ),
        }
        if sys.platform == "win32":
            providers["scheduled-tasks"] = lambda: scheduled_tasks(self.environment)
            providers["hkcu-run"] = lambda: registry_values((
                r"Software\Microsoft\Windows\CurrentVersion\Run",
                r"Software\Microsoft\Windows\CurrentVersion\RunOnce",
            ))
            providers["hkcu-environment"] = lambda: registry_values(("Environment",))
        else:
            providers["crontab"] = lambda: crontab(self.environment)
            providers["systemd-user"] = lambda: tree_entries(config / "systemd" / "user")
            providers["autostart"] = lambda: tree_entries(config / "autostart")
        return providers


def snapshot(providers: Mapping[str, Provider]) -> tuple[Snapshot, list[str]]:
    result: Snapshot = {}
    errors: list[str] = []
    for name, provider in providers.items():
        try:
            result[name] = provider()
        except Exception as error:  # a surface that cannot be read is reported, never assumed clean
            errors.append(f"{name}: {type(error).__name__}: {error}")
    return result, errors


def diff(before: Snapshot, after: Snapshot) -> list[Change]:
    changes: list[Change] = []
    for surface in sorted(set(before) | set(after)):
        old, new = before.get(surface), after.get(surface)
        if old is None or new is None:
            continue  # unreadable on one side; reported as an error by snapshot()
        for key in sorted(set(old) | set(new)):
            if key not in old:
                changes.append(Change(surface, key, "added", new[key]))
            elif key not in new:
                changes.append(Change(surface, key, "removed", old[key]))
            elif old[key] != new[key]:
                changes.append(Change(surface, key, "changed", new[key]))
    return changes


def _attributed(parts: Iterable[str], needles: tuple[str, ...]) -> bool:
    """Whether the concatenated parts mention a needle, holding one part plus a short tail at a time."""
    keep = max((len(needle) for needle in needles), default=1) - 1
    tail = ""
    for part in parts:
        window = tail + (part.casefold() if sys.platform == "win32" else part)
        if any(needle and needle in window for needle in needles):
            return True
        tail = window[-keep:] if keep else ""
    return False


def root_needles(root: Path) -> tuple[str, ...]:
    raw = str(root)
    forms = {raw, raw.replace("\\", "/"), raw.replace("\\", "\\\\"), json.dumps(raw)[1:-1]}
    return tuple(sorted(form.casefold() if sys.platform == "win32" else form for form in forms))


def evaluate(
    changes: list[Change], *, allow: Iterable[str], isolation_root: Path,
    read_file: ContentReader | None = None,
) -> GuardResult:
    """Every change fails unless allowlisted; allowlisted ones still fail when attributed to the run.

    Attribution scans the change's value and, through ``read_file``, its complete current content;
    a read that fails or cannot finish leaves the change unattributable, which fails the guard.
    """
    patterns = tuple(allow)
    needles = root_needles(isolation_root)
    result = GuardResult()
    for change in changes:
        if not any(fnmatch.fnmatchcase(change.label, pattern) for pattern in patterns):
            result.violations.append(change)
            continue
        try:
            content: Iterable[str] = [change.value]
            if change.surface == "scheduled-tasks":
                # Task definitions are XML: a path holding "&" or quotes appears escaped.
                content = [change.value, "\n", html.unescape(change.value)]
            if read_file is not None and change.kind != "removed":
                content = itertools.chain(content, ["\n"], read_file(change))
            attributed = _attributed(content, needles)
        except Exception as error:  # unread content cannot prove the change is unrelated
            result.errors.append(f"{change.label}: {type(error).__name__}: {error}")
            result.violations.append(change)
            continue
        (result.violations if attributed else result.tolerated).append(change)
    return result


def decoded_record(data: str) -> str:
    """A daemon-instance record's base64 field values decoded, or ``""`` for other content.

    Records are ``field<TAB>base64`` lines; attribution must see the decoded paths.
    """
    fields = []
    for line in data.splitlines():
        name, separator, value = line.partition("\t")
        if not separator or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", name):
            return ""
        try:
            fields.append(f"{name}\t{base64.b64decode(value, validate=True).decode('utf-8', 'surrogateescape')}")
        except (binascii.Error, ValueError):
            return ""
    return "\n".join(fields)


def file_reader(profile: RealProfile) -> ContentReader:
    roots = {
        "copilot-extensions": profile.home / ".copilot-extensions",
        "local-bin": profile.home / ".local" / "bin",
        "daemon-registry": profile.daemon_registry,
        "systemd-user": profile.config_root / "systemd" / "user",
        "autostart": profile.config_root / "autostart",
    }

    def read(change: Change) -> Iterator[str]:
        """The changed file's complete text in bounded chunks; a file removed since the snapshot is empty.

        Daemon-instance records are small and are also yielded with their fields decoded; one too
        large to decode completely raises rather than passing unattributed.
        """
        root = roots.get(change.surface)
        if root is None or change.key.endswith("/"):
            return
        try:
            handle = open(root / change.key, "rb")
        except FileNotFoundError:
            return  # nothing of it remains on the real profile to attribute
        with handle:
            if change.surface == "daemon-registry":
                data = handle.read(_RECORD_LIMIT + 1)
                if len(data) > _RECORD_LIMIT:
                    raise ValueError(f"daemon-instance record exceeds {_RECORD_LIMIT} bytes")
                text = data.decode("utf-8", "replace")
                yield text
                yield "\n" + decoded_record(text)
                return
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            while chunk := handle.read(_CHUNK_BYTES):
                yield decoder.decode(chunk)
            yield decoder.decode(b"", final=True)

    return read


class IsolationGuard:
    """Snapshot the real profile before a run and judge it afterwards."""

    def __init__(self, profile: RealProfile, *, providers: Mapping[str, Provider] | None = None) -> None:
        self.profile = profile
        self.providers = dict(providers if providers is not None else profile.providers())
        self.before: Snapshot = {}
        self.errors: list[str] = []

    def start(self) -> None:
        self.before, self.errors = snapshot(self.providers)

    def finish(
        self, *, allow: Iterable[str], isolation_root: Path, read_file: ContentReader | None = None,
    ) -> GuardResult:
        after, errors = snapshot(self.providers)
        result = evaluate(
            diff(self.before, after), allow=allow, isolation_root=isolation_root,
            read_file=read_file,
        )
        result.errors.extend(self.errors + errors)
        for change in result.violations:
            if change.surface == "home" and change.kind == "added" and change.value == "dir":
                result.contents[change.label] = directory_sample(self.profile.home / change.key)
        return result


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        kernel = ctypes.windll.kernel32
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return True
    return state != "Z"


def port_open(port: int, host: str = "127.0.0.1", timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def processes_mentioning(root: Path, *, env: Mapping[str, str] | None = None) -> list[str]:
    """Live processes whose command line or executable names ``root``, as ``pid:name`` entries."""
    if sys.platform == "win32":
        script = (
            "$ErrorActionPreference='Stop';$r=$env:FOOTPRINT_CONFORMANCE_ROOT;"
            "Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and ("
            "($_.CommandLine -and $_.CommandLine.IndexOf($r, [StringComparison]::OrdinalIgnoreCase) -ge 0) -or "
            "($_.ExecutablePath -and $_.ExecutablePath.IndexOf($r, [StringComparison]::OrdinalIgnoreCase) -ge 0)) } | "
            "ForEach-Object { '{0}:{1}' -f $_.ProcessId, $_.Name }"
        )
        scan_env = dict(os.environ if env is None else env)
        scan_env["FOOTPRINT_CONFORMANCE_ROOT"] = str(root)
        text = run_text(
            [_powershell(), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
            env=scan_env, timeout=180,
        )
        return [item for item in text.split() if item]
    needle = str(root).encode()
    found: list[str] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            command = (entry / "cmdline").read_bytes()
            name = (entry / "comm").read_text().strip()
        except OSError:
            continue
        try:
            command += b"\0" + os.fsencode(os.readlink(entry / "exe"))
        except OSError:
            pass
        if needle in command:
            found.append(f"{entry.name}:{name}")
    return found


def command_lines_mentioning(root: Path, *, env: Mapping[str, str] | None = None) -> dict[int, str]:
    """Live processes whose command line names ``root``, mapped to that command line."""
    if sys.platform == "win32":
        script = (
            "$ErrorActionPreference='Stop';$r=$env:FOOTPRINT_CONFORMANCE_ROOT;"
            "Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -and "
            "$_.CommandLine.IndexOf($r, [StringComparison]::OrdinalIgnoreCase) -ge 0 } | "
            "ForEach-Object { ('{0}' + [char]9 + '{1}') -f $_.ProcessId, ($_.CommandLine -replace '[\\r\\n\\t]', ' ') }"
        )
        scan_env = dict(os.environ if env is None else env)
        scan_env["FOOTPRINT_CONFORMANCE_ROOT"] = str(root)
        text = run_text(
            [_powershell(), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
            env=scan_env, timeout=180,
        )
        lines = (line.split("\t", 1) for line in text.splitlines() if "\t" in line)
        return {int(pid.strip()): command for pid, command in lines if pid.strip().isdigit()}
    needle = str(root).encode()
    found: dict[int, str] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            command = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if needle in command:
            found[int(entry.name)] = command.replace(b"\0", b" ").decode("utf-8", "replace").strip()
    return found


@dataclass(frozen=True)
class Endpoint:
    """One lifecycle endpoint published by a routing/marker file."""

    source: str
    pid: int | None
    port: int | None
    version: str | None = None


def _integer(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def read_endpoint(path: Path) -> Endpoint | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    entry = data.get("active", data) if isinstance(data, dict) else None
    if not isinstance(entry, dict):
        return None
    version = entry.get("version")
    port = _integer(entry.get("port"))
    address = entry.get("endpoint")
    if port is None and isinstance(address, str) and entry.get("transport", "tcp") == "tcp":
        text = address.rpartition(":")[2]
        port = _integer(int(text)) if text.isdigit() else None
    return Endpoint(str(path), _integer(entry.get("pid")), port, str(version) if version else None)


Identity = tuple[int | None, int | None, str | None]


def live_services(
    paths: Iterable[Path], ports: Iterable[int], *,
    alive: Callable[[int], bool] = pid_alive, listening: Callable[[int], bool] = port_open,
) -> dict[str, Identity]:
    """Live service identities (pid, port, published version): published routes whose pid is
    alive and, for a TCP route, whose port still listens, plus open global ports."""
    found: dict[str, Identity] = {}
    for path in paths:
        endpoint = read_endpoint(path)
        if endpoint is None or endpoint.pid is None or not alive(endpoint.pid):
            continue
        if endpoint.port is None or listening(endpoint.port):
            found[endpoint.source] = (endpoint.pid, endpoint.port, endpoint.version)
    for port in ports:
        if listening(port):
            found[f"port:{port}"] = (None, port, None)
    return found


def service_problems(before: Mapping[str, Identity], after: Mapping[str, Identity]) -> list[str]:
    """Every service live before the run must survive it with the same identity."""
    problems: list[str] = []
    for key, identity in sorted(before.items()):
        now = after.get(key)
        if now is None:
            problems.append(f"{key}: pre-existing service {list(identity)} disappeared")
        elif tuple(now) != tuple(identity):
            problems.append(f"{key}: pre-existing service changed {list(identity)} -> {list(now)}")
    return problems


def owned_pids(entries: Iterable[str]) -> set[int]:
    return {int(entry.split(":", 1)[0]) for entry in entries if entry.split(":", 1)[0].isdigit()}


def private_endpoint_problems(
    endpoints: Iterable[Endpoint], *, preexisting: Mapping[str, Identity],
    global_ports: Iterable[int] = (), owned: set[int] | None = None,
) -> list[str]:
    """Prove fixture endpoints are new, fixture-owned and off every shared global port."""
    taken_pids = {identity[0] for identity in preexisting.values() if identity[0] is not None}
    taken_ports = {identity[1] for identity in preexisting.values() if identity[1] is not None}
    shared = set(global_ports)
    problems: list[str] = []
    for endpoint in endpoints:
        label = endpoint.source
        if endpoint.pid is None:
            problems.append(f"{label}: publishes no process identity")
            continue
        if endpoint.pid in taken_pids:
            problems.append(f"{label}: routes to pre-existing service pid {endpoint.pid}")
        if endpoint.port is not None and endpoint.port in taken_ports:
            problems.append(f"{label}: routes to pre-existing service port {endpoint.port}")
        if endpoint.port is not None and endpoint.port in shared:
            problems.append(f"{label}: routes to shared global port {endpoint.port}")
        if owned is not None and endpoint.pid not in owned:
            problems.append(f"{label}: pid {endpoint.pid} is not a fixture-rooted process")
    return problems


def github_hosted(environ: Mapping[str, str]) -> bool:
    """A GitHub-hosted runner, discarded after the job."""
    return environ.get("GITHUB_ACTIONS") == "true" and environ.get("RUNNER_ENVIRONMENT") == "github-hosted"


def disposable_host(environ: Mapping[str, str], explicit: bool = False) -> bool:
    """An explicit operator flag, or a GitHub-hosted runner discarded after the job."""
    return explicit or github_hosted(environ)


def wait_until(predicate: Callable[[], bool], *, timeout: float, interval: float = 0.5) -> bool:
    end = time.monotonic() + timeout
    while True:
        if predicate():
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(interval)
