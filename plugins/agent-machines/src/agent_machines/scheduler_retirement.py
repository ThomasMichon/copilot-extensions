"""Explicit file, definition and activity checks; no scheduler entrypoint calls them."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn, Protocol

from .legacy_fleet_definitions import historical_linux_bodies


class CommandOutcome(Protocol):
    argv: list[str]
    returncode: int
    stdout: str
    stderr: str

    @property
    def output(self) -> str: ...


class SchedulerRunner(Protocol):
    def __call__(self, argv: list[str], *, timeout: int = 300) -> CommandOutcome: ...


class RetirementRefused(RuntimeError):
    """Ownership or inactivity cannot be proved."""


class RetirementBusy(RetirementRefused):
    """An installer or queued invocation must be preserved."""


class RetirementPartialMutation(RetirementRefused):
    """A later refusal must not claim that earlier effects were absent."""

    changed = True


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
def _unit_descriptor(path: Path, flags: int) -> Iterator[int]:
    flags |= (
        getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    descriptor = os.open(path, flags, 0o666)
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
        with _unit_descriptor(path, flags) as descriptor:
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
    properties = ["LoadState", "ActiveState", "SubState", "Job", "FragmentPath", "DropInPaths"]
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


def inspect_linux_definition(
    kind: str,
    tasks: Any,
    tier: str,
    *,
    home: Path | None,
    machine: str | None = None,
) -> tuple[bool, Path, str]:
    """Recognize captured service/timer definitions; grant no inactivity proof."""
    directory = _single_linux_unit_directory(tasks, home)
    unit = tasks.TIER_SPECS[tier].task_name
    service, timer = directory / f"{unit}.service", directory / f"{unit}.timer"
    proof = LinuxUnitProof.capture((service, timer))
    body = ""
    for path in (service, timer):
        contents = proof.files[path].contents
        if contents is None:
            continue
        try:
            text = contents.decode("utf-8")
        except UnicodeError as exc:
            raise RetirementRefused(f"legacy unit is not UTF-8: {path}") from exc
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
            raise RetirementRefused(f"same-name unit does not match an exact owned body: {path}")
        if path == service:
            body = text
    if _single_linux_unit_directory(tasks, home) != directory:
        raise RetirementRefused("legacy unit directory changed during inspection")
    proof.verify()
    return any(item.contents is not None for item in proof.files.values()), directory, body
