"""Ownership, file and activity guards shared by scheduler lifecycle operations."""

from __future__ import annotations

import ctypes
import json
import os
import re
import stat
import subprocess
import sys
from base64 import b64encode
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, NoReturn, Protocol, TypeVar

from .legacy_fleet_definitions import (
    historical_linux_bodies,
    historical_windows_arguments,
    windows_action_key,
)
from .automatic_update_ownership import read_update_ownership

_Snapshot = TypeVar("_Snapshot")
WINDOWS_MUTATION_MARKER = "copilot-extensions.scheduler-mutation-started.v1"
WINDOWS_BUSY_MARKER = "copilot-extensions.scheduler-busy.v1"
_WINDOWS_INTEGER_FIELDS = (
    "trigger_value", "action_count", "trigger_count", "repetition_seconds",
    "execution_limit_seconds", "random_delay_seconds",
)


class CommandOutcome(Protocol):
    argv: list[str]
    returncode: int
    stdout: str
    stderr: str

    @property
    def output(self) -> str: ...


class SchedulerRunner(Protocol):
    def __call__(self, argv: list[str], *, timeout: int = 300) -> CommandOutcome: ...


class TaskConfigWriter(Protocol):
    def __call__(
        self, home: Path | None, tier: str, *, installed: bool, opted_in: bool,
        attempted_elevation: bool,
    ) -> None: ...


def require_registration_policy(kind: str, home: Path | None) -> None:
    if kind == "fleet":
        ownership = read_update_ownership(home)
        if ownership.blocks_legacy_schedule:
            raise RetirementRefused(ownership.detail + "; no legacy fleet registration")


class RetirementRefused(RuntimeError):
    """Ownership or inactivity cannot be proved."""


class RetirementBusy(RetirementRefused):
    """An installer or queued invocation must be preserved."""


class RetirementPartialMutation(RetirementRefused):
    """A later refusal must not claim that earlier effects were absent."""

    changed = True


def _windows_output_lines(output: str | bytes | None) -> list[str]:
    if isinstance(output, bytes):
        output = output.decode("utf-8", errors="replace")
    return (output or "").splitlines()


def _windows_busy(output: str | bytes | None) -> bool:
    lines = _windows_output_lines(output)
    return WINDOWS_BUSY_MARKER in lines and WINDOWS_MUTATION_MARKER not in lines


def _windows_mutation_timeout(output: str | bytes | None) -> RetirementPartialMutation:
    receipt = WINDOWS_MUTATION_MARKER in _windows_output_lines(output)
    observed = "after its start receipt" if receipt else "without a complete start receipt"
    return RetirementPartialMutation(
        f"Scheduled Task mutation timed out {observed}; effect outcome is unknown; inspect before retry"
    )


def run_windows_scheduler_command(
    argv: list[str], *, runner: SchedulerRunner, timeout: int, mutation: bool = False,
) -> CommandOutcome:
    """Keep mutation timeouts uncertain even when captured output is incomplete."""
    from .self_update_types import TIMEOUT_RETURNCODE

    try:
        result = runner(argv, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        if not mutation:
            raise
        if _windows_busy(exc.stdout):
            raise RetirementBusy("legacy update tier is busy; no scheduler mutation") from exc
        raise _windows_mutation_timeout(exc.stdout) from exc
    if mutation and _windows_busy(result.stdout):
        raise RetirementBusy("legacy update tier is busy; no scheduler mutation")
    if mutation and result.returncode == TIMEOUT_RETURNCODE:
        raise _windows_mutation_timeout(result.stdout)
    return result


def _unit_identity(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_size,
        info.st_mtime_ns, info.st_ctime_ns,
    )


@dataclass(frozen=True)
class UnitFileSnapshot:
    contents: bytes | None
    identity: tuple[int, ...] | None


@contextmanager
def _unit_descriptor(path: Path, flags: int, *, mode: int = 0o666) -> Iterator[int]:
    flags |= (
        getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    descriptor = os.open(path, flags, mode)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _unit_file_snapshot(path: Path) -> UnitFileSnapshot:
    try:
        named = path.lstat()
    except FileNotFoundError:
        return UnitFileSnapshot(None, None)
    if not stat.S_ISREG(named.st_mode):
        raise RetirementRefused(f"legacy unit is not an ordinary file: {path}")
    with _unit_descriptor(path, os.O_RDONLY) as descriptor:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or _unit_identity(named) != _unit_identity(opened):
            raise RetirementRefused(f"legacy unit changed before reading: {path}")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            contents = stream.read()
            after = os.fstat(descriptor)
    if not (
        _unit_identity(named) == _unit_identity(opened)
        == _unit_identity(after) == _unit_identity(path.lstat())
    ):
        raise RetirementRefused(f"legacy unit changed while reading: {path}")
    return UnitFileSnapshot(contents, _unit_identity(after))


@dataclass
class LinuxUnitProof:
    """Track named files across an explicitly serialized lifecycle operation.

    These checks detect stale inputs, not scheduler ownership or inactivity.
    Callers still own serialization and scheduler-effect admission.
    """

    files: dict[Path, UnitFileSnapshot]
    mutated: bool = False

    @classmethod
    def capture(cls, paths: tuple[Path, ...]) -> LinuxUnitProof:
        """Snapshot regular files or their absence without creating anything."""
        return cls({path: _unit_file_snapshot(path) for path in paths})

    def verify(self) -> None:
        """Refuse any content, identity or availability change in the set."""
        for path, expected in self.files.items():
            try:
                matches = _unit_file_snapshot(path) == expected
            except (OSError, RetirementRefused) as exc:
                self._refuse(f"legacy unit changed or became unavailable: {path}: {exc}")
            if not matches:
                self._refuse(f"legacy unit changed during scheduler inspection: {path}")

    def _refuse(self, detail: str) -> NoReturn:
        if self.mutated:
            raise RetirementPartialMutation(detail + "; file mutation already started")
        raise RetirementRefused(detail)

    def write(self, path: Path, text: str) -> None:
        """Replace an admitted file through its checked descriptor, or create it."""
        self.verify()
        if path not in self.files:
            self._refuse(f"legacy unit path changed: {path}")
        contents = text.encode("utf-8")
        expected = self.files[path]
        flags = os.O_RDWR
        if expected.contents is None:
            flags |= os.O_CREAT | os.O_EXCL
        with _unit_descriptor(path, flags, mode=0o600) as descriptor:
            if expected.contents is None:
                self.mutated = True
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode) or (
                expected.identity is not None and _unit_identity(opened) != expected.identity
            ):
                self._refuse(f"legacy unit changed before replacement: {path}")
            with os.fdopen(descriptor, "r+b", closefd=False) as stream:
                if expected.identity is not None and (
                    stream.read() != expected.contents
                    or _unit_identity(os.fstat(descriptor)) != expected.identity
                ):
                    self._refuse(f"legacy unit changed before replacement: {path}")
                stream.seek(0)
                self.mutated = True
                stream.write(contents)
                stream.truncate()
                stream.flush()
                self.files[path] = UnitFileSnapshot(contents, _unit_identity(os.fstat(descriptor)))
        self.verify()

    def remove(self, path: Path) -> None:
        """Unlink an admitted file after checking the complete captured set."""
        self.verify()
        if path not in self.files:
            self._refuse(f"legacy unit path changed: {path}")
        if self.files[path].contents is not None:
            path.unlink()
            self.mutated = True
            self.files[path] = UnitFileSnapshot(None, None)
        self.verify()


def _lock_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate lock field: {key}")
        result[key] = value
    return result


def _lock_constant(value: str) -> NoReturn:
    raise ValueError(f"non-JSON lock value: {value}")


def _windows_recorded_pid_alive(pid: int) -> bool:
    kernel = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel.WaitForSingleObject.restype = ctypes.c_uint32
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel.CloseHandle.restype = ctypes.c_int
    last_error = getattr(ctypes, "get_last_error")
    handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE, for a zero-time wait only.
    if not handle:
        error = last_error()
        if error == 87:  # ERROR_INVALID_PARAMETER: no process with this PID.
            return False
        raise RetirementRefused(f"legacy lock process query failed with Windows error {error}")
    try:
        status = kernel.WaitForSingleObject(handle, 0)
        if status == 0:  # WAIT_OBJECT_0: the process has terminated.
            return False
        if status == 258:  # WAIT_TIMEOUT: the process is not signaled.
            return True
        error = last_error() if status == 0xFFFFFFFF else 0
        raise RetirementRefused(
            f"legacy lock process status failed: wait result {status}, Windows error {error}",
        )
    finally:
        if not kernel.CloseHandle(handle):
            error = last_error()
            raise RetirementRefused(
                f"legacy lock process handle close failed with Windows error {error}",
            )


def _recorded_pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        return _windows_recorded_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def live_tier_lock_owner(kind: str, tier: str, home: Path | None) -> int | None:
    """Observe a recorded live PID, not lock ownership or retirement permission.

    Unknown file/process state refuses. The caller still owns lifecycle
    serialization and mutation-time admission; PID reuse may report busy.
    """
    from . import fleet_update_state, self_update_state

    if kind not in {"fleet", "self"}:
        raise RetirementRefused(f"unknown update lock kind: {kind}")
    state = fleet_update_state if kind == "fleet" else self_update_state
    if tier not in state.TIER_SPECS:
        raise RetirementRefused(f"unknown {kind} update lock tier: {tier}")
    path = state.lock_path(tier, home)
    try:
        proof = LinuxUnitProof.capture((path,))
        contents = proof.files[path].contents
        if contents is None:
            proof.verify()
            return None
        record = json.loads(
            contents.decode("utf-8"), object_pairs_hook=_lock_object, parse_constant=_lock_constant,
        )
        pid = record.get("pid") if isinstance(record, dict) else None
        if type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
            raise RetirementRefused(f"legacy update lock owner cannot be verified: {path}")
        alive = _recorded_pid_alive(pid)
        proof.verify()
        return pid if alive else None
    except (OSError, ValueError, OverflowError, RecursionError) as exc:
        raise RetirementRefused(f"legacy update lock cannot be observed: {path}: {exc}") from exc


def _retirement_tasks(kind: str) -> Any:
    from . import fleet_update_tasks, self_update_tasks

    if kind == "self":
        return self_update_tasks
    if kind == "fleet":
        return fleet_update_tasks
    raise RetirementRefused(f"unknown update lock kind: {kind}")


def _require_idle_tier_lock(kind: str, tier: str, home: Path | None) -> None:
    pid = live_tier_lock_owner(kind, tier, home)
    if pid is not None:
        raise RetirementBusy(f"legacy {kind} update lock is active (pid {pid}); no scheduler mutation")


@dataclass(frozen=True)
class UnitActivity:
    """Validated systemd observations, not ownership or mutation permission."""

    load_state: str
    active_state: str
    sub_state: str
    job: int
    main_pid: int
    fragment_path: str
    drop_ins: str
    control_pid: int
    control_group: str
    need_daemon_reload: bool

    @property
    def in_flight(self) -> bool:
        """Report possible activity; a retained cgroup cannot prove inactivity."""
        return (
            self.job != 0
            or self.main_pid != 0
            or self.control_pid != 0
            or bool(self.control_group)
            or self.active_state in {"active", "activating", "reloading", "deactivating"}
        )


def query_unit_activity(unit: str, *, runner: SchedulerRunner) -> UnitActivity:
    """Read one service/timer through the supplied runner; refuse ambiguous output."""
    if not unit.endswith((".service", ".timer")):
        raise RetirementRefused(f"unsupported unit type: {unit}")
    properties = [
        "LoadState", "ActiveState", "SubState", "Job", "FragmentPath", "DropInPaths",
        "NeedDaemonReload",
    ]
    service = unit.endswith(".service")
    if service:
        properties.extend(["MainPID", "ControlPID", "ControlGroup"])
    result = runner(
        [
            "systemctl", "--user", "show", unit,
            *[f"--property={name}" for name in properties],
        ],
        timeout=30,
    )
    values: dict[str, str] = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition("=")
        if not separator or key not in properties or key in values:
            raise RetirementRefused(f"invalid unit activity output for {unit}")
        values[key] = value
    if set(values) != set(properties):
        raise RetirementRefused(f"incomplete unit activity output for {unit}")
    if values["Job"] == "":
        values["Job"] = "0"
    load, active, sub = values["LoadState"], values["ActiveState"], values["SubState"]
    if load not in {"loaded", "not-found"} or active not in {
        "active", "inactive", "failed", "activating", "reloading", "deactivating",
    }:
        raise RetirementRefused(f"unknown unit activity for {unit}: {load}/{active}/{sub}")
    if result.returncode != 0 and load != "not-found":
        raise RetirementRefused(result.output or f"unit activity query failed for {unit}")
    if values["NeedDaemonReload"] not in {"yes", "no"}:
        raise RetirementRefused(f"unverifiable loaded unit freshness for {unit}")
    for name in ("Job", "MainPID", "ControlPID") if service else ("Job",):
        value = values[name]
        if (
            not value.isascii() or not value.isdecimal()
            or len(value) > 10 or int(value) > 0xFFFFFFFF
        ):
            raise RetirementRefused(f"unverifiable unit job/process state for {unit}")
    activity = UnitActivity(
        load, active, sub, int(values["Job"]),
        int(values["MainPID"]) if service else 0,
        values["FragmentPath"], values["DropInPaths"],
        int(values["ControlPID"]) if service else 0,
        values["ControlGroup"] if service else "",
        values["NeedDaemonReload"] == "yes",
    )
    if load == "not-found" and (
        active != "inactive"
        or sub != "dead"
        or activity.job
        or activity.main_pid
        or activity.control_pid
        or activity.control_group
        or activity.fragment_path
        or activity.drop_ins
    ):
        raise RetirementRefused(f"inconsistent not-found unit state for {unit}")
    if active == "inactive" and sub != "dead":
        raise RetirementRefused(f"unknown inactive unit substate for {unit}: {sub}")
    if active == "failed" and sub != "failed":
        raise RetirementRefused(f"unknown failed unit substate for {unit}: {sub}")
    return activity


def linux_unit_directories(tasks: Any, home: Path | None) -> tuple[Path, ...]:
    """Locate legacy and native user-unit directories without creating them."""
    legacy = tasks._linux_unit_dir(home)
    configured = os.environ.get("XDG_CONFIG_HOME")
    if not configured:
        return (legacy,)
    xdg = Path(configured)
    if not xdg.is_absolute():
        raise RetirementRefused("XDG_CONFIG_HOME is not absolute; unit paths cannot be verified")
    native = xdg / "systemd" / "user"
    return (legacy,) if native == legacy else (legacy, native)


def definition_machine(text: str) -> str | None:
    """Invert the Linux renderer's final selector token before full-body matching."""
    commands = [
        line.removeprefix("ExecStart=")
        for line in text.splitlines()
        if line.startswith("ExecStart=")
    ]
    if len(commands) != 1:
        return None
    match = re.search(
        r""" --machine ("(?:[^"\\]|\\["\\])*"|[^\s"'\\]+)$""", commands[0],
    )
    if match is None:
        return None
    token = match.group(1)
    return re.sub(r'\\(["\\])', r'\1', token[1:-1]) if token.startswith('"') else token


def owned_linux_service_bodies(
    kind: str,
    tasks: Any,
    tier: str,
    *,
    home: Path | None,
    machine: str | None = None,
) -> set[str]:
    """Render supported complete definitions, not merely matching actions."""
    current = (
        tasks.render_linux_service_unit(tier, home=home, machine=machine)
        if kind == "self"
        else tasks.render_linux_service_unit(tier, home=home)
    )
    bodies = {current}
    if kind == "fleet":
        return bodies | historical_linux_bodies(tasks, home=home)
    bodies.update(
        "".join(
            line for line in body.splitlines(keepends=True) if not line.startswith("Environment=")
        )
        for body in tuple(bodies)
    )
    return bodies


def _single_linux_unit_directory(tasks: Any, home: Path | None) -> Path:
    directories = linux_unit_directories(tasks, home)
    if len(directories) != 1:
        raise RetirementRefused(
            "XDG_CONFIG_HOME differs from the legacy scheduler directory; "
            f"inspect both {directories[0]} and {directories[1]} before retirement/adoption"
        )
    return directories[0]


def _inspect_linux_definition_proof(
    kind: str,
    tasks: Any,
    tier: str,
    proof: LinuxUnitProof,
    *,
    directory: Path,
    home: Path | None,
    machine: str | None = None,
) -> tuple[bool, Path, str]:
    """Recognize captured service/timer definitions; grant no inactivity proof."""
    if tier not in tasks.TIER_SPECS:
        proof._refuse(f"unsupported scheduler tier: {tier}")
    unit = tasks.TIER_SPECS[tier].task_name
    service, timer = directory / f"{unit}.service", directory / f"{unit}.timer"
    if set(proof.files) != {service, timer}:
        proof._refuse("captured proof must address exactly the service and timer for this tier")
    body = ""
    for path in (service, timer):
        contents = proof.files[path].contents
        if contents is None:
            continue
        try:
            text = contents.decode("utf-8")
        except UnicodeError:
            proof._refuse(f"legacy unit is not UTF-8: {path}")
        expected = (
            owned_linux_service_bodies(
                kind, tasks, tier, home=home,
                machine=(
                    machine if machine is not None
                    else definition_machine(text) if kind == "self" else None
                ),
            )
            if path == service
            else {tasks.render_linux_timer_unit(tier)}
        )
        if text not in expected:
            proof._refuse(f"same-name unit does not match an exact owned body: {path}")
        if path == service:
            body = text
    try:
        selected = _single_linux_unit_directory(tasks, home)
    except RetirementRefused as exc:
        proof._refuse(str(exc))
    if selected != directory:
        proof._refuse("legacy unit directory changed during inspection")
    proof.verify()
    return any(proof.files[path].contents is not None for path in (service, timer)), directory, body


def inspect_linux_definition(
    kind: str,
    tasks: Any,
    tier: str,
    *,
    home: Path | None,
    machine: str | None = None,
) -> tuple[bool, Path, str]:
    """Recognize captured service/timer definitions; grant no inactivity proof."""
    if tier not in tasks.TIER_SPECS:
        raise RetirementRefused(f"unsupported scheduler tier: {tier}")
    directory = _single_linux_unit_directory(tasks, home)
    unit = tasks.TIER_SPECS[tier].task_name
    proof = LinuxUnitProof.capture(tuple(
        directory / f"{unit}.{suffix}" for suffix in ("service", "timer")
    ))
    return _inspect_linux_definition_proof(
        kind, tasks, tier, proof, directory=directory, home=home, machine=machine,
    )


def owned_windows_arguments(
    kind: str,
    tasks: Any,
    tier: str,
    *,
    home: Path | None,
    machine: str | None = None,
) -> tuple[str, ...]:
    """Render supported actions; an action alone is not full task ownership."""
    current = (
        tasks.task_action_arguments(tier, home=home, machine=machine)
        if kind == "self"
        else tasks.task_action_arguments(tier, home=home)
    )
    if kind != "fleet":
        return (current,)
    quoted_auto = (
        (current.removesuffix(" --auto") + ' "--auto"',)
        if current.endswith(" --auto") else ()
    )
    return (current, *quoted_auto, *historical_windows_arguments(tasks, home=home))


def windows_task_snapshot(
    snapshot_type: Callable[..., _Snapshot],
    task_name: str,
    payload: dict[str, Any],
) -> _Snapshot:
    """Adapt read-only query evidence without guessing missing definition fields."""
    if type(payload.get("present")) is not bool:
        raise RetirementRefused("Scheduled Task query returned no boolean presence evidence")
    if payload.get("unavailable", False) is not False:
        raise RetirementRefused("Scheduled Task query availability cannot be verified")
    queried_name = payload.get("task_name")
    if not isinstance(queried_name, str) or not queried_name or queried_name != task_name:
        raise RetirementRefused("Scheduled Task query task name does not match the addressed identity")
    strings = {
        name: payload.get(name) if isinstance(payload.get(name), str) else None
        for name in (
            "state", "logon_type", "description", "execute", "arguments",
            "working_directory", "trigger_kind", "task_path", "run_level", "user_id",
            "observed_computer", "start_boundary", "end_boundary",
        )
    }
    numbers = {
        name: payload.get(name) if type(payload.get(name)) is int else None
        for name in _WINDOWS_INTEGER_FIELDS
    }
    booleans = {
        name: payload.get(name) if type(payload.get(name)) is bool else None
        for name in (
            "enabled", "disallow_start_if_on_batteries", "stop_if_going_on_batteries",
            "start_when_available",
        )
    }
    return snapshot_type(
        task_name=queried_name,
        present=payload["present"],
        **strings,
        **numbers,
        **booleans,
    )


def _windows_selector(token: str) -> str | None:
    """Invert one list2cmdline token, accepting only the renderer's exact spelling."""
    parts: list[str] = []
    quoted = False
    index = 0
    while index < len(token):
        start = index
        while index < len(token) and token[index] == "\\":
            index += 1
        slashes = index - start
        if index < len(token) and token[index] == '"':
            parts.append("\\" * (slashes // 2))
            if slashes % 2:
                parts.append('"')
            else:
                quoted = not quoted
        else:
            parts.append("\\" * slashes)
            if index == len(token):
                break
            if token[index] in " \t" and not quoted:
                return None
            parts.append(token[index])
        index += 1
    value = "".join(parts)
    return value if not quoted and subprocess.list2cmdline([value]) == token else None


def _windows_start_matches(boundary: str | None, kind: str, *, hourly: bool) -> bool:
    """Match the renderer's local clock phase, not its registration date."""
    if not isinstance(boundary, str) or re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.0{1,7})?"
        r"(?:[+-](?:0[0-9]|1[0-4]):[0-5][0-9])?",
        boundary,
    ) is None:
        return False
    try:
        start = datetime.fromisoformat(boundary)
    except ValueError:
        return False
    offset = start.utcoffset()
    if offset is not None and abs(offset.total_seconds()) > 14 * 3600:
        return False
    hour, minute = (0, 5) if hourly else (3 if kind == "self" else 4, 0)
    return (start.hour, start.minute, start.second) == (hour, minute, 0)


_WINDOWS_SID_RE = re.compile(r"^S-[0-9]+-[0-9]+(?:-[0-9]+)*$", re.IGNORECASE)


def _windows_principal_matches(
    user_id: str | None,
    expected_user: str | None,
    *,
    observed_computer: str | None = None,
) -> bool:
    """Match Windows task principal identity across verified local authority and bare user forms."""
    if not isinstance(user_id, str) or not isinstance(expected_user, str):
        return False
    if (
        not user_id
        or not expected_user
        or user_id != user_id.strip()
        or expected_user != expected_user.strip()
    ):
        return False
    if user_id.casefold() == expected_user.casefold():
        return True
    if (
        isinstance(observed_computer, str)
        and observed_computer
        and observed_computer == observed_computer.strip()
        and "\\" in expected_user
        and "\\" not in user_id
        and "@" not in user_id
        and _WINDOWS_SID_RE.fullmatch(user_id) is None
    ):
        authority, sep, account = expected_user.partition("\\")
        if (
            sep
            and authority
            and account
            and "\\" not in account
            and authority.casefold() == observed_computer.casefold()
        ):
            return user_id.casefold() == account.casefold()
    return False


def windows_definition_owned(
    kind: str,
    tasks: Any,
    snapshot: Any,
    tier: str,
    *,
    home: Path | None,
    machine: str | None = None,
    expected_user: str | None = None,
) -> bool:
    """Match complete query evidence, not inactivity or scheduler-mutation authority."""
    if tier not in tasks.TIER_SPECS:
        return False
    spec = tasks.TIER_SPECS[tier]
    if (
        getattr(snapshot, "task_name", None) != spec.task_name
        or getattr(snapshot, "task_path", None) != "\\"
    ):
        return False
    if snapshot.present is False:
        return True
    arguments = windows_action_key(snapshot.arguments or "")
    if kind == "self" and machine is None:
        base = windows_action_key(tasks.task_action_arguments(tier, home=home))
        if len(arguments) == len(base) == 2 and arguments[0] == base[0]:
            prefix = base[1] + " --machine "
            if arguments[1].startswith(prefix):
                machine = _windows_selector(arguments[1][len(prefix):])
    return (
        snapshot.present is True
        and all(type(getattr(snapshot, name, None)) is int for name in _WINDOWS_INTEGER_FIELDS)
        and snapshot.action_count == snapshot.trigger_count == 1
        and (snapshot.execute or "").casefold() == "conhost.exe"
        and snapshot.logon_type in ("Interactive", "S4U")
        and snapshot.run_level == "Limited"
        and _windows_principal_matches(
            snapshot.user_id,
            expected_user,
            observed_computer=getattr(snapshot, "observed_computer", None),
        )
        and snapshot.description == tasks.task_description(tier)
        and arguments in {
            windows_action_key(item)
            for item in owned_windows_arguments(kind, tasks, tier, home=home, machine=machine)
        }
        and (snapshot.working_directory or "").replace("/", "\\").casefold()
        == tasks.task_working_directory(home).replace("/", "\\").casefold()
        and snapshot.trigger_kind == spec.schedule_kind
        and snapshot.trigger_value == spec.schedule_value
        and snapshot.repetition_seconds == (315360000 if spec.schedule_kind == "hourly" else 0)
        and _windows_start_matches(
            snapshot.start_boundary, kind, hourly=spec.schedule_kind == "hourly",
        )
        and snapshot.execution_limit_seconds == 0
        and snapshot.disallow_start_if_on_batteries is False
        and snapshot.stop_if_going_on_batteries is False
        and snapshot.start_when_available is True
        and snapshot.end_boundary == ""
        and snapshot.random_delay_seconds == 0
    )


def require_windows_retirement(
    kind: str,
    snapshot: Any,
    tier: str,
    *,
    home: Path | None,
    machine: str | None = None,
    expected_user: str | None = None,
) -> None:
    """Check supplied definition/activity evidence and a recorded lock, without mutation.

    The caller still owns lifecycle serialization, fresh scheduler observation
    and mutation-time admission.
    """
    tasks = _retirement_tasks(kind)
    _require_idle_tier_lock(kind, tier, home)
    if getattr(snapshot, "unavailable", False) is not False:
        raise RetirementRefused("legacy task availability cannot be verified")
    presence = getattr(snapshot, "present", None)
    if type(presence) is not bool:
        raise RetirementRefused("legacy task presence cannot be verified")
    if getattr(snapshot, "task_name", None) != tasks.TIER_SPECS[tier].task_name:
        raise RetirementRefused("legacy task snapshot does not match the addressed tier")
    if getattr(snapshot, "task_path", None) != "\\":
        raise RetirementRefused("legacy task snapshot does not match the addressed root task path")
    if presence is False:
        _require_idle_tier_lock(kind, tier, home)
        return
    try:
        owned = windows_definition_owned(
            kind, tasks, snapshot, tier, home=home, machine=machine, expected_user=expected_user,
        )
    except AttributeError as exc:
        raise RetirementRefused("legacy task definition evidence is incomplete") from exc
    if not owned:
        raise RetirementRefused("same-name task does not match an exact owned legacy definition")
    state = getattr(snapshot, "state", None)
    if state in ("Running", "Queued"):
        raise RetirementBusy(f"legacy task is {state}; installer must finish")
    if state not in ("Ready", "Disabled") or type(getattr(snapshot, "enabled", None)) is not bool:
        raise RetirementRefused("legacy task inactivity cannot be verified")
    _require_idle_tier_lock(kind, tier, home)


def windows_mutation_guard_script(
    kind: str,
    tasks: Any,
    tier: str,
    snapshot: Any,
    *,
    home: Path | None,
    machine: str | None = None,
) -> str:
    from . import fleet_update_state, self_update_state
    from .windows_scheduler_guard import windows_present_task_guard_script
    from .windows_scheduler_query import _ps_literal, windows_root_task_presence_script

    expected_user = getattr(snapshot, "observed_user", None)
    if not isinstance(expected_user, str) or not expected_user.strip():
        raise RetirementRefused("current scheduler principal cannot be verified")
    require_windows_retirement(
        kind, snapshot, tier, home=home, machine=machine, expected_user=expected_user,
    )
    state = fleet_update_state if kind == "fleet" else self_update_state
    path = state.lock_path(tier, home)
    lock = _unit_file_snapshot(path)
    _require_idle_tier_lock(kind, tier, home)
    if _unit_file_snapshot(path) != lock:
        raise RetirementRefused("legacy update lock changed before scheduler mutation")
    expected_lock = (
        "$null" if lock.contents is None
        else _ps_literal(b64encode(lock.contents).decode("ascii"))
    )
    presence = windows_root_task_presence_script(snapshot.task_name)
    definition_guard = (
        windows_present_task_guard_script(
            kind, snapshot, tier, home=home, machine=machine, expected_user=expected_user,
        )
        if snapshot.present else ""
    )
    return f"""
$ErrorActionPreference = 'Stop'
$currentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
if (-not [string]::Equals($currentUser, {_ps_literal(expected_user)},
                         [StringComparison]::OrdinalIgnoreCase)) {{
  throw 'Current scheduler principal changed; no scheduler mutation'
}}
$expectedLock = {expected_lock}
$observedLock = $null
try {{
  $attributes = [IO.File]::GetAttributes({_ps_literal(str(path))})
  if (($attributes -band [IO.FileAttributes]::ReparsePoint) -or
      ($attributes -band [IO.FileAttributes]::Directory)) {{
    throw 'Legacy update lock is not an ordinary file'
  }}
  $lockStream = [IO.File]::Open({_ps_literal(str(path))},
    [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
  $lockBytes = [IO.MemoryStream]::new()
  try {{
    $lockStream.CopyTo($lockBytes)
    $observedLock = [Convert]::ToBase64String($lockBytes.ToArray())
  }} finally {{
    $lockBytes.Dispose()
  }}
}} catch [IO.FileNotFoundException] {{
  $observedLock = $null
}} catch [IO.DirectoryNotFoundException] {{
  $observedLock = $null
}}
if ($observedLock -cne $expectedLock) {{
  throw 'Legacy update lock changed; no scheduler mutation'
}}
$presence = & {{
{presence}
}} | ConvertFrom-Json
if ($presence.present -ne {'$true' if snapshot.present else '$false'}) {{
  throw 'Scheduled Task presence changed; no scheduler mutation'
}}
{definition_guard}
""".strip()


def windows_mutation_script(kind: str, tier: str, body: str) -> str:
    """Serialize a native guard and mutation with the updater's own tier mutex."""
    from . import fleet_update_state, self_update_state
    from .windows_scheduler_query import _ps_literal

    state = fleet_update_state if kind == "fleet" else self_update_state
    return f"""
$ErrorActionPreference = 'Stop'
$mutex = [Threading.Mutex]::new($false, {_ps_literal(state.mutex_name(tier))})
$acquired = $false
$lockStream = $null
try {{
  try {{
    $acquired = $mutex.WaitOne(0)
  }} catch [Threading.AbandonedMutexException] {{
    $acquired = $true
  }}
  if (-not $acquired) {{
    Write-Output '{WINDOWS_BUSY_MARKER}'
    throw 'Legacy update tier is busy; no scheduler mutation'
  }}
{body}
}} finally {{
  if ($null -ne $lockStream) {{ $lockStream.Dispose() }}
  if ($acquired) {{ $mutex.ReleaseMutex() }}
  $mutex.Dispose()
}}
""".strip()


def windows_retirement_script(
    kind: str,
    tasks: Any,
    tier: str,
    snapshot: Any,
    *,
    home: Path | None,
    machine: str | None = None,
) -> str:
    guard = windows_mutation_guard_script(
        kind, tasks, tier, snapshot, home=home, machine=machine,
    )
    return windows_mutation_script(
        kind, tier,
        guard
        + "\n"
        + f"""
if (-not $presence.present) {{ return }}
Write-Output '{WINDOWS_MUTATION_MARKER}'
Unregister-ScheduledTask `
  -TaskName {tasks._ps_literal(tasks.TIER_SPECS[tier].task_name)} `
  -TaskPath '\\' `
  -Confirm:$false `
  -ErrorAction Stop | Out-Null
""".strip()
    )
