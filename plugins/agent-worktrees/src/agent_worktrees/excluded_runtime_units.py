"""Retire obsolete Linux autostart registrations without retiring runtime state."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from .update_runtime_plan import RuntimeUpdateStep
    from .update_runtime_source import PreparedRuntimeSource


_UNITS = {
    "agent-codespaces": ("agent-codespaces-owner.service",),
    "agent-bridge": ("agent-bridge.service",),
    "agent-dispatch": ("agent-dispatch.service", "agent-dispatch-supervisor.service"),
    "agent-vault": ("agent-vault.service",),
    "agent-index": ("agent-index.service", "agent-index-engine.service"),
}
_PROPERTIES = (
    "LoadState", "ActiveState", "SubState", "UnitFileState", "FragmentPath",
    "DropInPaths", "NeedDaemonReload", "ExecStart", "WorkingDirectory", "MainPID",
    "Result", "ExecMainStatus",
)
_ENABLED = {"enabled", "enabled-runtime"}
_PYTHON = {"python", "python3"}
_LIVE_STATES = {"active", "reloading", "deactivating", "refreshing"}
_WRAPPERS = {
    "agent-codespaces-owner.service": ("/bin/sh", "bin/codespaces-owner.sh"),
    "agent-bridge.service": ("/bin/bash", "bin/start-agent-bridge"),
    "agent-index.service": ("/bin/bash", "service.sh"),
    "agent-index-engine.service": ("/bin/bash", "engine.sh"),
}

_Systemctl = Callable[[Sequence[str]], tuple[int, str]]
_Fingerprint = tuple[int, int, str]
_Finding = tuple[str, str, str]


@dataclasses.dataclass(frozen=True)
class ExcludedUnitAssessment:
    plugin: str
    unit: str
    unit_path: Path
    runtime_root: Path | None
    disposition: str
    reason: str
    message: str
    fingerprint: _Fingerprint | None


@dataclasses.dataclass(frozen=True)
class ExcludedUnitRetirementResult:
    unit: str
    retired: bool
    disposition: str
    reason: str
    message: str


class _Ambiguous(ValueError):
    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def _systemctl(args: Sequence[str]) -> tuple[int, str]:
    result = subprocess.run(
        ["systemctl", "--user", *args], capture_output=True, encoding="utf-8",
        errors="strict", timeout=20, check=False,
    )
    return result.returncode, result.stdout


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _indirect(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def _check_directories(path: Path) -> None:
    if not path.is_absolute() or ".." in path.parts:
        raise _Ambiguous("indirect-path", "Expected an absolute path without traversal.")
    for parent in (*reversed(path.parents), path):
        info = _lstat(parent)
        if info is not None and (_indirect(info) or not stat.S_ISDIR(info.st_mode)):
            raise _Ambiguous("indirect-path", "The registration or runtime has indirect ancestry.")


def _read_ordinary(path: Path, reason: str) -> tuple[bytes, _Fingerprint]:
    def ordinary(info: os.stat_result | None) -> bool:
        return info is not None and not _indirect(info) and stat.S_ISREG(
            info.st_mode
        ) and info.st_nlink == 1 and info.st_size <= 65536

    def identity(info: os.stat_result) -> tuple[int, int, int, int]:
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    def refuse() -> _Ambiguous:
        return _Ambiguous(reason, "Expected a small ordinary file with stable identity.")

    _check_directories(path.parent)
    before = _lstat(path)
    if before is None or not ordinary(before):
        raise refuse()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags | getattr(os, "O_BINARY", 0)), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not ordinary(opened) or identity(opened) != identity(before):
            raise refuse()
        data = stream.read(65537)
        after = _lstat(path)
        if after is None or not ordinary(after) or identity(after) != identity(opened):
            raise refuse()
    if len(data) != after.st_size:
        raise refuse()
    return data, (after.st_size, after.st_mtime_ns, hashlib.sha256(data).hexdigest())


def _show(systemctl: _Systemctl, unit: str) -> dict[str, str]:
    try:
        rc, stdout = systemctl(
            ("show", "--all", "--no-pager", f"--property={','.join(_PROPERTIES)}", "--", unit)
        )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        raise _Ambiguous("systemctl-show-failed", "Could not read the user manager state.") from error
    if rc:
        raise _Ambiguous("systemctl-show-failed", f"User manager state query exited {rc}.")
    values: dict[str, str] = {}
    for line in stdout.splitlines():
        if not line:
            continue
        key, sep, value = line.partition("=")
        if not sep or key not in _PROPERTIES or key in values:
            raise _Ambiguous("invalid-manager-properties", "The user manager returned unexpected properties.")
        values[key] = value
    if values.keys() != set(_PROPERTIES):
        raise _Ambiguous("invalid-manager-properties", "The user manager returned incomplete properties.")
    return values


def _enabled_link(path: Path) -> bool:
    for directory in path.parent.iterdir():
        if directory.suffix not in {".wants", ".requires"}:
            continue
        info = _lstat(directory)
        if info is None or _indirect(info) or not stat.S_ISDIR(info.st_mode):
            continue
        link = directory / path.name
        if link.is_symlink() and Path(os.path.abspath(directory / os.readlink(link))) == path:
            _check_directories(directory)
            return True
    return False


def _unit_settings(data: bytes) -> tuple[str, list[str]]:
    values: dict[str, list[str]] = {"WorkingDirectory": [], "ExecStart": []}
    section = ""
    for raw in data.decode("utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.endswith("\\") or "\x00" in line:
            raise _Ambiguous("unsupported-unit-syntax", "The unit contains unsupported syntax.")
        if line.startswith("[") and line.endswith("]"):
            section = line
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if section == "[Service]" and key in values:
            values[key].append(value)
        elif (
            section == "[Install]" and key in {"Also", "Alias", "DefaultInstance"}
            or section == "[Unit]" and key in {"PropagatesStopTo", "JoinsNamespaceOf"}
            or section == "[Service]" and (
                key in {"RootDirectory", "RootImage"}
                or key.startswith("Exec") and (key, value) != ("ExecStopPost", "/bin/sleep 2")
            )
        ):
            raise _Ambiguous("unsupported-unit-directive", "The unit has additional lifecycle directives.")
    if any(len(entries) != 1 for entries in values.values()):
        raise _Ambiguous("ambiguous-unit-settings", "Expected one working directory and one start command.")
    directory, = values["WorkingDirectory"]
    start, = values["ExecStart"]
    if "%" in directory.replace("%%", "") or "%" in start.replace("%%", ""):
        raise _Ambiguous("unsupported-unit-specifier", "The unit uses an unsupported systemd specifier.")
    if "\\" in start or "$" in start:
        raise _Ambiguous("unsupported-unit-syntax", "The unit start command uses unsupported expansion.")
    return directory.replace("%%", "%"), shlex.split(start.replace("%%", "%"))


def _same_path(value: str, path: Path) -> bool:
    return value in (str(path), path.as_posix())


def _normalize_workdir(value: str) -> str:
    cleaned = value.removesuffix("/.").rstrip("/")
    return cleaned or "/"


def _version(value: str) -> bool:
    return (
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", value) is not None
        and not value.endswith(".") and ".." not in value
    )


def _runtime_binary(value: str, root: Path, names: set[str]) -> bool:
    prefix = root.as_posix() + "/"
    if not value.startswith(prefix):
        return False
    parts = value[len(prefix):].split("/")
    if parts[-1] not in names:
        return False
    return parts[:-1] in ([".venv", "bin"], ["venv", "bin"]) or (
        len(parts) >= 4 and parts[0] == "versions" and _version(parts[1])
        and parts[2:-1] in (["bin"], [".venv", "bin"])
    )


def _vault_arguments(args: list[str]) -> bool:
    if args[-1:] == ["--native-default-owner"]:
        args = args[:-1]
    if len(args) >= 2 and args[-2] == "--configuration-root":
        configuration = Path(args[-1])
        if not configuration.is_absolute() or ".." in configuration.parts:
            return False
        args = args[:-2]
    return len(set(args)) == len(args) and set(args) <= {
        "--foreground", "--persistent", "--handoff-stdin",
    }


def _python_command(plugin: str, unit: str, args: list[str]) -> bool:
    while args:
        if args[0] in {"-I", "-B", "-S"}:
            args = args[1:]
        elif (
            len(args) >= 2 and args[0] == "-X" and args[1].startswith("pycache_prefix=")
            and Path(args[1].removeprefix("pycache_prefix=")).is_absolute()
            and ".." not in Path(args[1].removeprefix("pycache_prefix=")).parts
        ):
            args = args[2:]
        else:
            break
    module = plugin.replace("-", "_") + (".service" if plugin == "agent-vault" else "")
    if args[:2] != ["-m", module]:
        return False
    tail = args[2:]
    match plugin:
        case "agent-codespaces":
            return tail == ["owner"]
        case "agent-bridge":
            return tail in (["start"], ["service", "start", "--direct"])
        case "agent-dispatch":
            if tail[:1] == ["--local"]:
                tail = tail[1:]
            return (
                tail[:1] == ["serve"]
                or tail[:1] == ["supervise"] and (len(tail) == 1 or tail[1] == "serve" or tail[1].startswith("-"))
                or len(tail) >= 2 and tail[0] in {"emitter", "schedule", "evaluator", "lane", "webhook"}
                and tail[1] == "serve"
            )
        case "agent-vault":
            return _vault_arguments(tail)
        case "agent-index":
            return tail[:1] in (["start"], ["serve"]) if unit == "agent-index.service" else tail[:2] in (
                ["engine", "start"], ["engine", "run"],
            )
        case _:
            return False


def _owned_target(plugin: str, unit: str, argv: list[str], root: Path) -> tuple[tuple[Path, ...], bool] | None:
    if not argv:
        return None
    wrapper = _WRAPPERS.get(unit)
    if wrapper is not None:
        shell, script = wrapper
        if len(argv) == 2 and argv[0] == shell and argv[1] in (script, (root / script).as_posix()):
            return (root / script,), True
    if _runtime_binary(argv[0], root, _PYTHON) and _python_command(plugin, unit, argv[1:]):
        return (Path(argv[0]),), False
    if plugin == "agent-bridge":
        if _runtime_binary(argv[0], root, {"agent-bridge"}) and argv[1:] == ["start"]:
            return (Path(argv[0]),), False
        if (
            len(argv) == 3 and _runtime_binary(argv[0], root, _PYTHON)
            and _runtime_binary(argv[1], root, {"agent-bridge"}) and argv[2] == "start"
        ):
            return (Path(argv[0]), Path(argv[1])), False
    if plugin == "agent-dispatch":
        gate, supervisor = root / "bin" / "runtime-gate.sh", root / "supervise-service.sh"
        if argv == ["/usr/bin/env", "AGENT_DISPATCH_COMMAND_MODULE=agent_dispatch", "/bin/bash", gate.as_posix(), "serve"]:
            return (gate,), True
        if argv == [supervisor.as_posix(), "--systemd-unit", unit]:
            return (supervisor,), True
    if plugin == "agent-vault":
        vault_script = root / "bin" / "vault-service.sh"
        if (
            len(argv) >= 7 and argv[:2] == ["/bin/sh", vault_script.as_posix()]
            and _runtime_binary(argv[2], root, _PYTHON) and _same_path(argv[3], root)
            and argv[4:7] == ["--foreground", "--persistent", "--handoff-stdin"]
            and _vault_arguments(argv[4:])
        ):
            return (vault_script, Path(argv[2])), False
    return None


def _check_manager(values: dict[str, str], path: Path, root: Path, argv: list[str]) -> None:
    if values["DropInPaths"] or any(
        _lstat(path.parent / name) is not None for name in (f"{path.name}.d", "service.d")
    ):
        raise _Ambiguous("drop-in-overrides-present", "The user manager or unit directory has drop-in overrides.")
    if values["NeedDaemonReload"] != "no":
        raise _Ambiguous("pending-daemon-reload", "The unit has pending on-disk changes awaiting daemon-reload.")
    fields = ("FragmentPath", "ExecStart", "WorkingDirectory")
    if values["LoadState"] == "not-found":
        if values["ActiveState"] == "inactive" and not any(values[key] for key in fields):
            return
        raise _Ambiguous("invalid-manager-properties", "The missing unit has unexpected effective settings.")
    if values["LoadState"] != "loaded":
        raise _Ambiguous("invalid-manager-properties", "The effective unit load state is unknown.")
    if not _same_path(values["FragmentPath"], path) or not _same_path(
        _normalize_workdir(values["WorkingDirectory"]), root
    ):
        raise _Ambiguous("effective-unit-mismatch", "The user manager names a different fragment or runtime.")
    command = re.fullmatch(
        r"\{\s*path=([^;{}\r\n]+?)\s*;\s*argv\[\]=([^;{}\r\n]+?)\s*;"
        r"\s*ignore_errors=no\s*;[^{}\r\n]*\}", values["ExecStart"],
    )
    if (
        "\\" in values["ExecStart"] or command is None
        or command[1] != argv[0] or shlex.split(command[2]) != argv
    ):
        raise _Ambiguous("effective-exec-start-mismatch", "The effective start command does not prove installer ownership.")


def _existing_target(path: Path) -> bool:
    _check_directories(path.parent)
    return _lstat(path) is not None


def _pid(value: object) -> int:
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,10}", value):
        return int(value)
    raise _Ambiguous("invalid-runtime-pid", "A process record does not contain a valid PID.")


def _runtime_custody(root: Path, pid_alive: Callable[[object], bool]) -> _Finding | None:
    if any(_existing_target(root / file) for file in ("install.json", "runtime-deployment.json")):
        raise _Ambiguous("managed-or-cell-ownership", "The runtime has a separate installation owner.")
    if _existing_target(root / "dev-claim.json"):
        return "preserved-active-root", "active-dev-claim", "The runtime has a development claim."
    for name in (
        "running-version.json", "bridge.pid", "vault.pid", "run/agent-vault-service.pid",
        "dispatch.pid", "owner.pid", "service.pid", "engine.pid",
    ):
        path = root.joinpath(*name.split("/"))
        if not _existing_target(path):
            continue
        data, _ = _read_ordinary(path, "invalid-runtime-pid")
        raw: object = data.decode("utf-8").strip()
        if name.endswith(".json"):
            raw = json.loads(data)
            raw = cast("dict[str, object]", raw).get("pid") if isinstance(raw, dict) else None
        pid = _pid(raw)
        if pid > 0 and pid_alive(pid):
            return "preserved-serving", "live-runtime-process", "A runtime process is still alive."
    if any(_existing_target(root / file) for file in ("connection-owner.live.json", "connection-owner.json")):
        return "preserved-serving", "active-connection-owner-state", "Connection owner state remains."
    for name in ("sockets", "ssh", "leases"):
        path = root / name
        info = _lstat(path)
        if info is not None and (_indirect(info) or not stat.S_ISDIR(info.st_mode) or next(path.iterdir(), None) is not None):
            reason = "active-runtime-leases" if name == "leases" else "active-transport-state"
            return "preserved-serving", reason, f"The runtime retains {name} state."
    return None


def _slot_exists(root: Path) -> bool:
    slots = [root / ".venv", root / "venv"]
    for marker in ("current-version", "last-known-good"):
        path = root / marker
        if not _existing_target(path):
            continue
        data, _ = _read_ordinary(path, "invalid-runtime-slot")
        version = data.decode("utf-8").strip()
        if not _version(version):
            raise _Ambiguous("invalid-runtime-slot", "A runtime selector does not name a canonical version.")
        slot = root / "versions" / version
        slots.extend((slot, slot / ".venv"))
    # Some launchers can fall back to a complete slot not named by a selector.
    versions = root / "versions"
    _check_directories(versions)
    if _lstat(versions) is not None:
        for slot in versions.iterdir():
            if _version(slot.name):
                slots.extend((slot, slot / ".venv"))
    return any(_existing_target(slot / "bin" / name) for slot in slots for name in sorted(_PYTHON))


def _canonical_roots(plugin: str, unit: str, home: Path) -> tuple[Path, Path]:
    if plugin == "agent-index" and unit == "agent-index-engine.service":
        return (
            home / ".agent-index" / "engine",
            home / ".copilot-extensions" / "apps" / "agent-index" / "engine",
        )
    return (home / f".{plugin}", home / ".copilot-extensions" / "apps" / plugin)


def _wrapper_effective_root(plugin: str, unit: str, root: Path, home: Path) -> Path:
    if plugin == "agent-index" and unit == "agent-index-engine.service":
        return root
    legacy = home / f".{plugin}"
    if root != legacy:
        return root
    suite = home / ".copilot-extensions"
    selector = suite / "install-footprint"
    if _lstat(selector) is None:
        return root
    data, _ = _read_ordinary(selector, "invalid-install-footprint")
    if data.decode("utf-8").rstrip("\r\n") != "new":
        return root
    candidate = suite / "apps" / plugin
    marker = candidate / "current-version"
    _check_directories(candidate)
    info = _lstat(marker)
    if info is None:
        return root
    if _indirect(info) or not stat.S_ISREG(info.st_mode):
        raise _Ambiguous("invalid-install-footprint", "The selected application footprint marker is not an ordinary file.")
    return candidate


def _dynamic_unit_pattern(plugin: str) -> str | None:
    return {
        "agent-dispatch": r"agent-dispatch-supervisor-[A-Za-z0-9_.@-]+\.service",
        "agent-vault": r"agent-vault-[A-Za-z0-9_.@-]+\.service",
    }.get(plugin)


def _known_unit_name(plugin: str, unit: str) -> bool:
    if plugin not in _UNITS or not unit or "/" in unit or "\\" in unit or ".." in unit:
        return False
    if unit in _UNITS[plugin]:
        return True
    pattern = _dynamic_unit_pattern(plugin)
    return pattern is not None and re.fullmatch(pattern, unit) is not None


def _lock_targets(plugin: str, unit: str, home: Path) -> tuple[tuple[Path, str], ...]:
    roots = _canonical_roots(plugin, unit, home)
    targets: list[tuple[Path, str]] = [(root, ".install.lock") for root in roots]
    if plugin == "agent-index" and unit == "agent-index-engine.service":
        targets.extend((
            (home / ".agent-index", ".install.lock"),
            (home / ".copilot-extensions" / "apps" / "agent-index", ".install.lock"),
        ))
    elif plugin == "agent-dispatch":
        targets.extend((root, ".activate.lock") for root in roots)
    return tuple(dict.fromkeys(targets))


def _pid_lock_owner(path: Path) -> int | None:
    info = _lstat(path)
    if info is None:
        return None
    if stat.S_ISLNK(info.st_mode):
        try:
            owner = os.readlink(path)
        except OSError:
            return -1
        return int(owner) if re.fullmatch(r"[0-9]{1,10}", owner) else -1
    if not stat.S_ISREG(info.st_mode) or info.st_size > 65:
        return -1
    try:
        raw = path.read_bytes()
    except OSError:
        return -1
    if b"\x00" in raw or len(raw) > 65:
        return -1
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        return -1
    if text.endswith("\n"):
        text = text[:-1]
    if text.startswith("copilot-extensions.install-lock-pid:v1:"):
        text = text.removeprefix("copilot-extensions.install-lock-pid:v1:")
    return int(text) if re.fullmatch(r"[0-9]{1,10}", text) else -1


@contextlib.contextmanager
def _hold_pid_receipt_lock(
    root: Path, lock_name: str, pid_alive: Callable[[object], bool], *, acquire: bool,
) -> Iterator[str]:
    info = _lstat(root)
    if info is None:
        yield "ok"
        return
    if _indirect(info) or not stat.S_ISDIR(info.st_mode):
        yield "indirect"
        return
    pid_path = root / f"{lock_name}.pid"
    reap_path = root / f"{lock_name}.pid.reap"
    if _lstat(reap_path) is not None:
        yield "contended"
        return
    existing = _pid_lock_owner(pid_path)
    if existing is not None:
        if existing < 0 or existing == 0 or pid_alive(existing):
            yield "contended"
            return
        if acquire:
            # Never remove another producer's stale receipt without its reaper mutex.
            yield "contended"
            return
        yield "ok"
        return
    if not acquire:
        yield "ok"
        return
    receipt = f"copilot-extensions.install-lock-pid:v1:{os.getpid()}\n".encode("ascii")
    flags = (
        os.O_WRONLY | os.O_CREAT | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    )
    created = False
    try:
        fd = os.open(pid_path, flags, 0o600)
        try:
            os.write(fd, receipt)
        finally:
            os.close(fd)
        created = True
        yield "ok"
    except OSError:
        yield "contended"
    finally:
        if created:
            try:
                if _lstat(pid_path) is not None and pid_path.read_bytes() == receipt:
                    pid_path.unlink()
            except OSError:
                pass


@contextlib.contextmanager
def _hold_install_lock(root: Path, lock_name: str = ".install.lock") -> Iterator[str]:
    info = _lstat(root)
    if info is None:
        yield "ok"
        return
    if _indirect(info) or not stat.S_ISDIR(info.st_mode):
        yield "indirect"
        return
    lock_path = root / lock_name
    lock_info = _lstat(lock_path)
    if lock_info is not None and (_indirect(lock_info) or not stat.S_ISREG(lock_info.st_mode)):
        yield "indirect"
        return
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd: int | None = None
    locked = False
    try:
        fd = os.open(lock_path, flags, 0o600)
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            yield "indirect"
            return
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            locked = True
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        yield "ok"
    except OSError:
        yield "contended"
    finally:
        if fd is not None:
            if locked:
                try:
                    if sys.platform == "win32":
                        import msvcrt

                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass


def _inspect_unit(
    plugin: str, path: Path, home: Path, systemctl: _Systemctl,
    pid_alive: Callable[[object], bool], *, require_enabled: bool = True,
) -> ExcludedUnitAssessment | None:
    root = None
    fingerprint = None
    roots = _canonical_roots(plugin, path.name, home)

    def found(disposition: str, reason: str, message: str) -> ExcludedUnitAssessment:
        return ExcludedUnitAssessment(plugin, path.name, path, root, disposition, reason, message, fingerprint)

    try:
        _check_directories(path.parent)
        info = _lstat(path)
        if info is None:
            return None
        ordinary = not _indirect(info) and stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 65536
        linked = _enabled_link(path)
        try:
            values = _show(systemctl, path.name)
        except _Ambiguous:
            if not ordinary:
                return found("refused-ambiguous", "unit-not-ordinary-file", "The unit is not an ordinary file.")
            raise
        active = values["ActiveState"]
        restarting = values["SubState"] == "auto-restart"
        enabled = linked or values["UnitFileState"] in _ENABLED
        if require_enabled and not enabled and active == "inactive" and not restarting and values["LoadState"] in {"loaded", "not-found"}:
            return None
        if not ordinary:
            return found("refused-ambiguous", "unit-not-ordinary-file", "The unit is not an ordinary file.")
        data, fingerprint = _read_ordinary(path, "unit-not-ordinary-file")
        workdir, argv = _unit_settings(data)
        if ".." in Path(workdir).parts:
            raise _Ambiguous("indirect-path", "The unit working directory contains traversal.")
        root = next((candidate for candidate in roots if _same_path(_normalize_workdir(workdir), candidate)), None)
        if root is None:
            return found("preserved-user-owned", "foreign-working-directory", "The unit names another working directory.")
        _check_directories(root)
        target = _owned_target(plugin, path.name, argv, root)
        if target is None:
            return found("preserved-user-owned", "foreign-exec-start", "The unit start command is not an installer form.")
        _check_manager(values, path, root, argv)
        if active in _LIVE_STATES or (active == "activating" and not restarting):
            return found("preserved-serving", "unit-active", "The user manager reports a live or transitioning unit.")
        if active not in {"inactive", "failed", "activating"}:
            raise _Ambiguous("invalid-manager-properties", "The effective activity state is unknown.")
        if _pid(values["MainPID"]) > 0:
            return found("preserved-serving", "unit-main-pid-present", "The user manager reports a main process.")
        if require_enabled and not enabled and active != "activating" and not restarting:
            return None
        custody = _runtime_custody(root, pid_alive)
        if custody is not None:
            return found(*custody)
        executables, wrapper = target
        if any(not _existing_target(item) for item in executables):
            reason = "orphaned-unit-wrapper-absent" if wrapper else "orphaned-unit-executable-absent"
            return found("retire-candidate", reason, "The installer-owned start target is absent.")
        if not wrapper:
            return found("preserved-active-root", "unit-executable-present", "The unit executable still exists.")
        wrapper_info = _lstat(executables[0])
        if wrapper_info is None or _indirect(wrapper_info) or not stat.S_ISREG(wrapper_info.st_mode):
            raise _Ambiguous("indirect-unit-wrapper", "The installer wrapper is not an ordinary file.")
        effective_root = _wrapper_effective_root(plugin, path.name, root, home)
        if effective_root != root:
            _check_directories(effective_root)
            effective_custody = _runtime_custody(effective_root, pid_alive)
            if effective_custody is not None:
                return found(*effective_custody)
        if _slot_exists(effective_root):
            return found("preserved-active-root", "unit-runtime-slot-present", "A runtime interpreter still exists.")
        return found("retire-candidate", "orphaned-unit-runtime-absent", "The installer wrapper has no runtime interpreter.")
    except _Ambiguous as error:
        return found("refused-ambiguous", error.reason, str(error))
    except (OSError, ValueError, RuntimeError, OverflowError):
        return found("refused-ambiguous", "inspection-failed", "Could not verify unit ownership or runtime custody.")


def inspect_excluded_runtime_units(
    plugin: str, *, home: Path, systemctl: _Systemctl | None = None,
    platform_name: str | None = None, pid_alive: Callable[[object], bool] | None = None,
    unit: str | None = None,
) -> tuple[ExcludedUnitAssessment, ...]:
    platform_name = ("linux" if sys.platform.startswith("linux") else sys.platform) if platform_name is None else platform_name
    if platform_name != "linux" or plugin not in _UNITS:
        return ()
    directory = home / ".config" / "systemd" / "user"
    if unit is not None:
        if not _known_unit_name(plugin, unit):
            return ()
        names: tuple[str, ...] = (unit,)
    else:
        names = _UNITS[plugin]
        dynamic_pattern = _dynamic_unit_pattern(plugin)
        if dynamic_pattern is not None:
            try:
                names += tuple(sorted(
                    path.name for path in directory.iterdir()
                    if re.fullmatch(dynamic_pattern, path.name) and path.name not in names
                ))
            except OSError:
                pass
    paths = tuple(path for name in names if os.path.lexists(path := directory / name))
    if not paths:
        return ()
    if pid_alive is None:
        from .reconcile import _pid_alive

        pid_alive = _pid_alive
    return tuple(
        result for path in paths
        if (result := _inspect_unit(plugin, path, home, systemctl or _systemctl, pid_alive)) is not None
    )


def retire_excluded_runtime_unit(
    plugin: str, unit: str, *, home: Path, expected_fingerprint: _Fingerprint | None = None,
    systemctl: _Systemctl | None = None, platform_name: str | None = None,
    pid_alive: Callable[[object], bool] | None = None,
) -> ExcludedUnitRetirementResult:
    def result(disposition: str, reason: str, message: str) -> ExcludedUnitRetirementResult:
        return ExcludedUnitRetirementResult(unit, disposition == "retired", disposition, reason, message)

    systemctl = systemctl or _systemctl
    if pid_alive is None:
        from .reconcile import _pid_alive

        pid_alive = _pid_alive
    if not _known_unit_name(plugin, unit):
        return result("refused-ambiguous", "registration-not-found", "No enabled or restarting registration was verified.")
    with contextlib.ExitStack() as locks:
        for candidate, lock_name in _lock_targets(plugin, unit, home):
            lock_state = locks.enter_context(_hold_install_lock(candidate, lock_name))
            if lock_state == "indirect":
                return result(
                    "refused-ambiguous", "indirect-path",
                    "The registration or runtime has indirect ancestry.",
                )
            if lock_state != "ok":
                return result(
                    "refused-ambiguous", "active-install-lock",
                    "Another installation or lifecycle operation holds this runtime lock.",
                )
            receipt_state = locks.enter_context(
                _hold_pid_receipt_lock(
                    candidate, lock_name, pid_alive,
                    acquire=(plugin == "agent-vault" and lock_name == ".install.lock"),
                )
            )
            if receipt_state == "indirect":
                return result(
                    "refused-ambiguous", "indirect-path",
                    "The registration or runtime has indirect ancestry.",
                )
            if receipt_state != "ok":
                return result(
                    "refused-ambiguous", "active-install-lock",
                    "Another installation or lifecycle operation holds this runtime lock.",
                )
        inspected = inspect_excluded_runtime_units(
            plugin, home=home, systemctl=systemctl, platform_name=platform_name,
            pid_alive=pid_alive, unit=unit,
        )
        assessment = inspected[0] if inspected else None
        if assessment is None:
            return result("refused-ambiguous", "registration-not-found", "No enabled or restarting registration was verified.")
        if assessment.disposition != "retire-candidate":
            return result(assessment.disposition, assessment.reason, assessment.message)
        fingerprint = assessment.fingerprint
        if fingerprint is None or (expected_fingerprint is not None and expected_fingerprint != fingerprint):
            return result("refused-ambiguous", "unit-changed", "The unit changed since the retirement plan.")
        try:
            _, before = _read_ordinary(assessment.unit_path, "unit-changed")
            if before != fingerprint:
                raise _Ambiguous("unit-changed", "The unit changed during inspection.")
        except (OSError, ValueError):
            return result("refused-ambiguous", "unit-changed", "The unit changed during inspection.")
        try:
            if systemctl(("disable", "--now", unit))[0]:
                return result("refused-ambiguous", "disable-failed", "The user manager could not disable the unit.")
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            return result("refused-ambiguous", "disable-failed", "The user manager could not disable the unit.")
        recheck = _inspect_unit(
            plugin, assessment.unit_path, home, systemctl, pid_alive, require_enabled=False,
        )
        if recheck is None:
            return result("refused-ambiguous", "unit-changed", "The disabled unit could not be verified and removed.")
        if recheck.disposition != "retire-candidate":
            return result(recheck.disposition, recheck.reason, recheck.message)
        if recheck.fingerprint != fingerprint:
            return result("refused-ambiguous", "unit-changed", "The unit changed during disable.")
        try:
            _, after = _read_ordinary(assessment.unit_path, "unit-changed")
            if after != fingerprint:
                raise _Ambiguous("unit-changed", "The unit changed during disable.")
            assessment.unit_path.unlink()
        except (OSError, ValueError):
            return result("refused-ambiguous", "unit-changed", "The disabled unit could not be verified and removed.")
        for args in (("reset-failed", unit), ("daemon-reload",)):
            try:
                systemctl(args)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                pass
        return result("retired", assessment.reason, "Disabled and removed the obsolete registration.")


def plan_excluded_runtime_step(
    step: RuntimeUpdateStep, platform_name: str | None, *, source: PreparedRuntimeSource | None = None,
) -> RuntimeUpdateStep:
    from . import reconcile
    from .update_gate import MACHINE_GATED_SKIP

    platform_name = platform_name or ("linux" if sys.platform.startswith("linux") else sys.platform)
    assessments = inspect_excluded_runtime_units(step.name, home=reconcile._home(), platform_name=platform_name)
    units = tuple(item.unit for item in assessments if item.disposition == "retire-candidate")
    if units:
        return dataclasses.replace(
            step, phase="runtime_retirement", status="", eligible=False, source=source,
            retire_units=units, retirement_assessments=assessments,
        )
    details = _summary(assessments)
    status = f"{MACHINE_GATED_SKIP} ({details})" if details else MACHINE_GATED_SKIP
    return dataclasses.replace(step, status=status, eligible=False, source=source)


def _summary(items: Sequence[ExcludedUnitAssessment | ExcludedUnitRetirementResult]) -> str:
    return "; ".join(f"{item.unit}: {item.disposition} ({item.reason})" for item in items)


def execute_excluded_runtime_retirements(
    plugin: str, units: Sequence[str], *, home: Path, assessments: Sequence[ExcludedUnitAssessment] = (),
) -> str:
    from . import output

    fingerprints = {item.unit: item.fingerprint for item in assessments}
    results = tuple(
        retire_excluded_runtime_unit(plugin, unit, home=home, expected_fingerprint=fingerprints.get(unit))
        for unit in units
    )
    preserved = tuple(item for item in assessments if item.unit not in units)
    observed: tuple[ExcludedUnitAssessment | ExcludedUnitRetirementResult, ...] = (*results, *preserved)
    for item in observed:
        output.info(f"{item.unit} [{item.disposition}] {item.message}")
    detail = _summary(observed)
    if not all(item.retired for item in results):
        return f"FAILED (excluded runtime retirement: {detail})"
    return f"OK (excluded runtime; retired obsolete unit(s): {detail})"


def reconcile_excluded_units(
    name: str, scope: str, home: Path, unset_environment: Sequence[str],
) -> tuple[list[dict[str, object]], list[dict[str, object]], list[dict[str, object]]]:
    updates: list[dict[str, object]] = []
    diagnostics: list[dict[str, object]] = []
    dispositions: list[dict[str, object]] = []
    for assessment in inspect_excluded_runtime_units(name, home=home):
        shared = {
            "service": name, "phase": "runtime-retirement", "detail_reason": assessment.reason,
            "unit": assessment.unit, "unit_path": str(assessment.unit_path),
        }
        if assessment.disposition == "retire-candidate":
            updates.append({
                **shared, "reason": "excluded-runtime-obsolete-unit", "disposition": assessment.disposition,
                "runtime_root": str(assessment.runtime_root) if assessment.runtime_root else None,
                "scope": scope, "command": f"retire obsolete systemd unit {assessment.unit}",
                "argv": [sys.executable, "-B", "-m", __name__, "retire", "--plugin", name,
                         "--unit", assessment.unit, "--home", str(home)],
                "unset_environment": list(unset_environment), "fingerprint": assessment.fingerprint,
            })
        elif assessment.disposition == "refused-ambiguous":
            diagnostics.append({**shared, "reason": assessment.disposition, "message": assessment.message})
        else:
            dispositions.append({**shared, "disposition": assessment.disposition, "message": assessment.message})
    return updates, diagnostics, dispositions


def apply_excluded_unit_retirement(
    update: dict[str, object], home: Path, log: Callable[[str], None],
) -> tuple[dict[str, object], bool]:
    service = str(update.get("service", "?"))
    fp_raw = update.get("fingerprint")
    fp: _Fingerprint | None = (
        cast(_Fingerprint, tuple(fp_raw))
        if isinstance(fp_raw, (list, tuple)) and len(fp_raw) == 3 else None
    )
    result = retire_excluded_runtime_unit(
        service, str(update["unit"]), home=home, expected_fingerprint=fp,
    )
    log(f"provision: {service} [{result.disposition}] {result.message}")
    record: dict[str, object] = {
        "service": service, "argv": list(cast(Sequence[str], update.get("argv") or ())),
        "ok": result.retired, "disposition": result.disposition, "detail_reason": result.reason,
    }
    return record, result.retired


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    retire = commands.add_parser("retire")
    retire.add_argument("--plugin", required=True, choices=sorted(_UNITS))
    retire.add_argument("--unit", required=True)
    retire.add_argument("--home", required=True, type=Path)
    args = parser.parse_args(argv)
    result = retire_excluded_runtime_unit(args.plugin, args.unit, home=args.home)
    print(f"{result.unit} [{result.disposition}] {result.message}")
    return 0 if result.retired else 1


if __name__ == "__main__":
    raise SystemExit(main())
