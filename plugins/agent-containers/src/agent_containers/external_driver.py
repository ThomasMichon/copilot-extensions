"""External runtime drivers: discovery and the JSON command protocol client.

A driver is a command. agent-containers runs ``<command...> <verb> --json``
with a JSON request on stdin and reads one JSON response object from stdout;
interactive streaming exec instead passes its request as an argument and
passes stdio through. The full contract is ``docs/runtime-drivers.md``.

Drivers are discovered (first match wins) from:

1. a manifest ``<drivers dir>/<name>.json`` -- ``$AGENT_CONTAINERS_DRIVERS_DIR``
   or ``~/.agent-containers/drivers.d`` -- shaped
   ``{"schema_version": 1, "name": "<name>", "command": ["<exe>", ...]}``;
2. an executable named ``agent-containers-driver-<name>`` on ``PATH``.
3. the bundled Podman implementation when ``name`` is ``podman``.

Each manifest is its own fault boundary: an invalid entry becomes a finding
(see ``agent-containers drivers``) and never hides valid ones. An invalid
explicit Podman registration refuses rather than selecting another implementation.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil as shutil
import subprocess
import sys
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .lifecycle import DockerContainerInfo

from .config import (
    FLEET_LABEL,
    RUNTIME_DIR,
    SECURITY_PROFILE_LABEL,
    TRUSTED_PROFILE,
    FleetConfig,
)
from .runtime_drivers import (
    DRIVER_LABEL,
    INSTANCE_LABEL,
    DriverCapabilities,
    DriverError,
    ExecResult,
    RuntimeDriver,
    bind_member,
)

log = logging.getLogger("agent-containers")

PROTOCOL_VERSION = 1
BUNDLED_DRIVERS = {"podman": "agent_containers.podman_driver"}
MANIFEST_SCHEMA_VERSION = 1
PATH_PREFIX = "agent-containers-driver-"
DRIVERS_DIR_ENV = "AGENT_CONTAINERS_DRIVERS_DIR"
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_MEMBER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
# Lowercase hex, like Docker ids: the SSH profile alias, Session Host
# recreation and agent-bridge all key on a hex instance id.
_ID_RE = re.compile(r"^[0-9a-f]{12,64}$")
_MAX_STDOUT = 64 * 1024 * 1024
_MAX_STDERR = 1024 * 1024
_TIMEOUTS = {
    "capabilities": 30.0,
    "list": 60.0,
    "inspect": 60.0,
    "start": 300.0,
    "stop": 300.0,
    "remove": 300.0,
    "provision": 3600.0,
    "copy-in": 600.0,
}


def is_member_ready(info: object) -> bool:
    """False for a stopped member or one its driver reported not ready (it needs ``start``)."""
    return bool(getattr(info, "is_running", True)) and bool(getattr(info, "ready", True))


@dataclass(frozen=True)
class DriverSpec:
    name: str
    command: tuple[str, ...]
    source: str  # manifest path, "PATH", or "bundled"


def drivers_dir() -> Path:
    override = os.environ.get(DRIVERS_DIR_ENV)
    return Path(override).expanduser() if override else RUNTIME_DIR / "drivers.d"


def _resolve_executable(value: str) -> str | None:
    path = Path(value).expanduser()
    if path.is_absolute():
        return str(path) if path.is_file() and os.access(path, os.X_OK) else None
    if os.environ.get("NoDefaultCurrentDirectoryInExePath") == "1":
        if path.name != value:
            return None
        names = [value]
        if os.name == "nt":
            extensions = [
                extension
                for extension in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep)
                if re.fullmatch(r"\.[a-zA-Z0-9]+", extension)
            ]
            if not any(value.lower().endswith(extension.lower()) for extension in extensions):
                names = [value + extension for extension in extensions]
        for entry in os.get_exec_path():
            directory = Path(entry)
            if not directory.is_absolute():
                continue
            for name in names:
                selected = shutil.which(str(directory / name))
                if selected:
                    return selected
        return None
    return shutil.which(value)


def _load_manifest(path: Path) -> DriverSpec:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"unreadable manifest: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("manifest must be a JSON object")
    if data.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        raise ValueError(
            f"unsupported schema_version {data.get('schema_version')!r} "
            f"(expected {MANIFEST_SCHEMA_VERSION})"
        )
    name = data.get("name")
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise ValueError("name must be a lowercase driver name")
    if name != path.stem:
        raise ValueError(f"name {name!r} does not match file name {path.name!r}")
    command = data.get("command")
    if (
        not isinstance(command, list) or not command
        or not all(isinstance(part, str) and part for part in command)
    ):
        raise ValueError("command must be a non-empty list of strings")
    executable = _resolve_executable(command[0])
    if executable is None:
        raise ValueError(f"command executable {command[0]!r} was not found")
    return DriverSpec(name, (executable, *command[1:]), str(path))


def scan_drivers() -> tuple[dict[str, DriverSpec], list[dict[str, str]]]:
    """Return valid manifest drivers plus one finding per invalid entry."""
    specs: dict[str, DriverSpec] = {}
    findings: list[dict[str, str]] = []
    root = drivers_dir()
    try:
        entries = sorted(
            path for path in root.iterdir()
            if fnmatch(path.name, "*.json")
            or (path.stem.casefold() == "podman" and path.suffix.casefold() == ".json")
        ) if root.is_dir() else []
    except OSError as exc:
        return specs, [{"path": str(root), "reason": f"cannot enumerate: {exc}"}]
    for path in entries:
        try:
            spec = _load_manifest(path)
        except ValueError as exc:
            findings.append({"path": str(path), "reason": str(exc)})
            continue
        specs[spec.name] = spec
    return specs, findings


def find_driver(name: str) -> DriverSpec:
    specs, findings = scan_drivers()
    if name in specs:
        return specs[name]
    detail = "".join(
        f"; {finding['path']}: {finding['reason']}"
        for finding in findings
        if (
            Path(finding["path"]).stem == name
            or (name == "podman" and Path(finding["path"]).stem.casefold() == name)
            or (name == "podman" and Path(finding["path"]) == drivers_dir())
        )
    )
    if name == "podman" and detail:
        raise RuntimeError(f"invalid explicit Podman registration{detail}")
    on_path = _resolve_executable(PATH_PREFIX + name)
    if on_path:
        return DriverSpec(name, (on_path,), "PATH")
    if name in BUNDLED_DRIVERS:
        return DriverSpec(name, (sys.executable, "-I", "-B", "-X", "utf8", "-m", BUNDLED_DRIVERS[name]),
                          "bundled")
    raise RuntimeError(
        f"runtime driver '{name}' is not registered: add "
        f"{drivers_dir() / (name + '.json')} or put {PATH_PREFIX}{name} on "
        f"PATH{detail}"
    )


def _require_member_name(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _MEMBER_RE.fullmatch(value):
        raise ValueError(f"{label} must match {_MEMBER_RE.pattern}")
    return value


class ExternalDriver(RuntimeDriver):
    """A fleet's runtime driven through the external command protocol."""

    def __init__(self, spec: DriverSpec, fleet_name: str, fleet: FleetConfig) -> None:
        self.spec = spec
        self.name = spec.name
        self.fleet_name = fleet_name
        self.fleet = fleet
        self._capabilities: DriverCapabilities | None = None

    # -- protocol plumbing -------------------------------------------------

    def _request(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "driver": self.name,
            "fleet": self.fleet_name,
            "driverOptions": self.fleet.driver_options,
            **payload,
        }

    def call(self, verb: str, payload: dict[str, Any] | None = None, *,
             timeout: float | None = None, allow_breakaway: bool = False) -> dict[str, Any]:
        """Run one non-interactive verb and return its validated response."""
        request = json.dumps(self._request(payload or {}))
        limit = timeout if timeout is not None else _TIMEOUTS.get(verb, 120.0)
        try:
            done = self._run([*self.spec.command, verb, "--json"], request, limit,
                             allow_breakaway=allow_breakaway)
        except OSError as exc:  # missing, not executable, ENOEXEC, ...
            raise DriverError(self.name, verb, "runtime_unavailable",
                              f"cannot launch {self.spec.command[0]}: {exc}") from None
        except subprocess.TimeoutExpired:
            raise DriverError(self.name, verb, "timeout",
                              f"no response within {limit:.0f}s") from None
        except (subprocess.SubprocessError, RuntimeError) as exc:
            # Output over budget, or process-tree cleanup that is unconfirmed.
            raise DriverError(self.name, verb, "runtime_unavailable", str(exc)) from None
        except UnicodeError as exc:  # stdout/stderr is not valid UTF-8
            raise DriverError(self.name, verb, "protocol_error",
                              f"driver output is not valid UTF-8: {exc}") from None

        try:
            response = json.loads(done.stdout)
        except ValueError:
            response = None
        if not isinstance(response, dict):
            detail = (done.stderr or done.stdout or "").strip()[-500:]
            raise DriverError(self.name, verb, "protocol_error",
                              f"exit {done.returncode}, no JSON response: {detail}")
        if response.get("protocolVersion") != PROTOCOL_VERSION:
            raise DriverError(
                self.name, verb, "unsupported_protocol",
                f"responded with protocolVersion {response.get('protocolVersion')!r}, "
                f"expected {PROTOCOL_VERSION}",
            )
        if response.get("ok") is not True or done.returncode != 0:
            error = response.get("error")
            if not isinstance(error, dict):
                error = {}
            raise DriverError(
                self.name, verb, str(error.get("code") or "driver_failed"),
                str(error.get("message") or f"exit {done.returncode}"),
            )
        return response

    def _run(self, argv: list[str], request: str, limit: float, *,
             allow_breakaway: bool = False) -> subprocess.CompletedProcess[str]:
        """Run one protocol call as an owned process tree.

        On timeout the driver and every descendant it spawned are retired and
        output draining is bounded, so a call never outlives its deadline.
        ``allow_breakaway`` runs the call through ``run_installation_owned``,
        so host daemons the driver explicitly detaches (Windows
        ``CREATE_BREAKAWAY_FROM_JOB``) outlive it; ordinary descendants stay owned.
        """
        from agent_procutil.owned_process import run_caller_owned, run_installation_owned

        if allow_breakaway:
            return run_installation_owned(
                argv, timeout=limit, input_text=request,
                max_stdout_bytes=_MAX_STDOUT, max_stderr_bytes=_MAX_STDERR,
                errors="strict",
            )
        return run_caller_owned(
            argv, timeout=limit, input_text=request,
            max_stdout_bytes=_MAX_STDOUT, max_stderr_bytes=_MAX_STDERR,
        )

    def _member(self, payload: object, *, expected: str | None = None) -> DockerContainerInfo:
        from .lifecycle import STARTABLE_STATES, DockerContainerInfo

        if not isinstance(payload, dict):
            raise ValueError("member must be an object")
        name = _require_member_name(payload.get("name"), "member.name")
        if expected is not None and name != expected:
            raise ValueError(f"reported member {name!r}, expected {expected!r}")
        member_id = payload.get("id")
        if not isinstance(member_id, str) or not _ID_RE.fullmatch(member_id):
            raise ValueError(f"member {name!r} id must match {_ID_RE.pattern}")
        if payload.get("fleet") != self.fleet_name:
            raise ValueError(
                f"member {name!r} reports fleet {payload.get('fleet')!r}"
            )
        state = payload.get("state")
        if not isinstance(state, str) or not state:
            raise ValueError(f"member {name!r} has no state")
        instance = payload.get("instance") or name
        labels = {
            FLEET_LABEL: self.fleet_name,
            INSTANCE_LABEL: str(instance),
            SECURITY_PROFILE_LABEL: TRUSTED_PROFILE,
            DRIVER_LABEL: self.name,
        }
        repo = payload.get("repo")
        status = str(payload.get("status") or state)
        state_lower = state.lower()
        raw_ready = payload.get("ready")
        if raw_ready is None:
            ready = state_lower == "running" and status.strip().lower() not in STARTABLE_STATES
        elif isinstance(raw_ready, bool):
            ready = raw_ready and state_lower == "running"
        else:
            raise ValueError(f"member {name!r} ready must be a boolean")
        info = DockerContainerInfo(
            name=name,
            container_id=member_id,
            image=str(payload.get("image") or f"{self.name}:{self.fleet_name}"),
            state=state_lower,
            status=status,
            labels=labels,
            fleet=self.fleet_name,
            security_profile=TRUSTED_PROFILE,
            driver=self.name,
            driver_repo=repo if isinstance(repo, str) and repo else None,
        )
        setattr(info, "ready", ready)  # bound to this snapshot; read by is_member_ready
        return info

    def _member_or_error(
        self, verb: str, payload: object, expected: str | None = None,
    ) -> DockerContainerInfo:
        """Parse one reported member without touching routing state."""
        try:
            return self._member(payload, expected=expected)
        except ValueError as exc:
            raise DriverError(self.name, verb, "protocol_error", str(exc)) from None

    def _bind(self, *members: DockerContainerInfo) -> tuple[DockerContainerInfo, ...]:
        """Commit routing only for a response whose every member validated."""
        for info in members:
            bind_member(self, info)
        return members

    # -- RuntimeDriver -----------------------------------------------------

    @property
    def capabilities(self) -> DriverCapabilities:
        if self._capabilities is None:
            raw = self.call("capabilities").get("capabilities")
            if not isinstance(raw, dict):
                raise DriverError(self.name, "capabilities", "protocol_error",
                                  "capabilities must be an object")
            self._capabilities = DriverCapabilities(
                owns_relay=raw.get("owns_relay") is True,
                ssh_transport=raw.get("ssh_transport") is True,
            )
        return self._capabilities

    def provision(self, *, name: str, workspace_folder: str, exec_user: str) -> str:
        response = self.call("provision", {
            "member": {"name": name, "fleet": self.fleet_name, "instance": name},
            "workspaceFolder": workspace_folder,
            "execUser": exec_user,
            "environment": dict(self.fleet.environment),
        }, allow_breakaway=self.capabilities.owns_relay)
        return self._bind(self._member_or_error("provision", response.get("member"), name))[0].name

    def list_members(self, *, timeout: float | None = None) -> list[DockerContainerInfo]:
        members = self.call("list", timeout=timeout).get("members")
        if not isinstance(members, list):
            raise DriverError(self.name, "list", "protocol_error",
                              "members must be a list")
        parsed = [self._member_or_error("list", member) for member in members]
        return list(self._bind(*parsed))

    def lookup_member(self, name: str, *, timeout: float) -> DockerContainerInfo | None:
        if not _MEMBER_RE.fullmatch(name):
            return None  # not a valid protocol member name
        return self._read_member(name, None, timeout=timeout)

    def _read_member(
        self, name: str, instance_id: str | None, *, timeout: float | None = None,
    ) -> DockerContainerInfo | None:
        try:
            response = self.call("inspect", self._identity(name, instance_id), timeout=timeout)
        except DriverError as exc:
            if exc.code == "not_found":
                return None
            raise
        return self._member_or_error("inspect", response.get("member"), name)

    def _inspect_member(
        self, name: str, instance_id: str | None = None,
    ) -> DockerContainerInfo | None:
        try:
            info = self._read_member(name, instance_id)
        except DriverError as exc:
            if exc.code == "conflict":
                return None
            raise
        if info is None or instance_id and info.container_id != instance_id:
            return None
        # A single inspection cannot establish ownership of an unqualified ID.
        bind_member(self, info, include_bare_id=False)
        return info

    @staticmethod
    def inspect_document(info: DockerContainerInfo) -> dict[str, Any]:
        """Build the Docker-inspect-shaped document from a validated driver snapshot."""
        return {
            "Id": info.container_id,
            "Name": "/" + info.name,
            "State": {"Status": info.state, "Running": info.is_running},
            "Config": {"Image": info.image, "Labels": dict(info.labels)},
            "HostConfig": {},
        }

    def inspect(self, name: str, *, instance_id: str | None = None) -> dict[str, Any]:
        info = self._inspect_member(name, instance_id)
        if info is None:
            from .lifecycle import ContainerNotFoundError

            raise ContainerNotFoundError(
                f"No such container: {instance_id or name} "
                f"(runtime driver '{self.name}')"
            )
        return self.inspect_document(info)

    def state(self, name: str, *, instance_id: str | None = None) -> str | None:
        info = self._inspect_member(name, instance_id)
        return info.state if info else None

    @staticmethod
    def _identity(name: str, instance_id: str | None) -> dict[str, str]:
        return {"name": name, **({"id": instance_id} if instance_id else {})}

    def start(self, name: str, *, instance_id: str | None = None) -> None:
        self.call("start", self._identity(name, instance_id),
                  allow_breakaway=self.capabilities.owns_relay)

    def stop(self, name: str, *, instance_id: str | None = None) -> None:
        self.call("stop", self._identity(name, instance_id))

    def remove(self, name: str, *, force: bool = False,
               instance_id: str | None = None) -> None:
        self.call("remove", {**self._identity(name, instance_id), "force": bool(force)})

    def exec(
        self, name: str, argv: Sequence[str], *, user: str | None = None,
        env: Mapping[str, str] | None = None, workdir: str | None = None,
        stdin: str | None = None, timeout: float = 30.0, instance_id: str | None = None,
    ) -> ExecResult:
        response = self.call("exec", {
            **self._identity(name, instance_id), "argv": list(argv), "user": user,
            "env": dict(env or {}), "workdir": workdir, "stdin": stdin,
            "timeoutSeconds": timeout,
        }, timeout=timeout + 15.0)
        code = response.get("exitCode")
        if not isinstance(code, int) or isinstance(code, bool):
            raise DriverError(self.name, "exec", "protocol_error",
                              "exitCode must be an integer")
        return ExecResult(
            code, str(response.get("stdout") or ""), str(response.get("stderr") or ""),
        )

    def stream_exec_argv(
        self, name: str, argv: Sequence[str], *, user: str | None = None,
        env: Mapping[str, str] | None = None, inherit_env: Sequence[str] | None = None,
        workdir: str | None = None, instance_id: str | None = None,
    ) -> list[str]:
        request = self._request({
            **self._identity(name, instance_id), "argv": list(argv), "user": user,
            "env": dict(env or {}), "inheritEnv": list(inherit_env or []),
            "workdir": workdir,
        })
        return [*self.spec.command, "exec-stream", "--json", "--request",
                json.dumps(request, separators=(",", ":"))]

    def copy_in(self, name: str, source: Path, target: str, *,
                instance_id: str | None = None) -> None:
        self.call("copy-in", {**self._identity(name, instance_id),
                              "source": str(Path(source).resolve()), "target": target})

