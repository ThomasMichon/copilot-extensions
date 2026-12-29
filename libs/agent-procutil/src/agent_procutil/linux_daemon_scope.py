"""Independent user scopes for residents launched from systemd cleanup units."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path, PurePosixPath


def _native_paths(text: str) -> dict[str, PurePosixPath]:
    paths = {}
    for line in text.splitlines():
        hierarchy, controllers, path = line.split(":", 2)
        if hierarchy == "0" and not controllers:
            key = "unified"
        elif "name=systemd" in controllers.split(","):
            key = "systemd"
        else:
            continue
        if not path.startswith("/"):
            raise ValueError("invalid native caller cgroup")
        paths[key] = PurePosixPath(path)
    return paths


def caller_unit() -> str | None:
    if sys.platform != "linux":
        return None
    paths = _native_paths(Path("/proc/self/cgroup").read_text(encoding="utf-8"))
    boundaries = _native_paths(Path("/proc/1/cgroup").read_text(encoding="utf-8"))
    for key, path in paths.items():
        boundary = boundaries.get(key)
        # A container's host-visible scope belongs to its PID namespace, not
        # the caller's service manager. Keep any local units below that boundary.
        if boundary is not None and path.is_relative_to(boundary):
            path = path.relative_to(boundary)
        for component in reversed(path.parts):
            if component.endswith((".service", ".scope")) and not (
                component.startswith("user@") and component.endswith(".service")
            ):
                return component
    return None


def runner_version(runner: str, environment: Mapping[str, str], *, cwd: str) -> int:
    try:
        result = subprocess.run(
            [runner, "--version"], cwd=cwd, env=dict(environment), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3, check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("resident systemd scope compatibility probe timed out") from error
    match = re.match(rb"systemd (\d+)(?:\s|$)", result.stdout)
    if result.returncode or match is None:
        raise RuntimeError("cannot determine resident systemd scope compatibility")
    return int(match[1])


def resolve_runner(environment: Mapping[str, str], *, cwd: str) -> str:
    search_path = os.pathsep.join(
        entry if os.path.isabs(entry) else os.path.join(cwd, entry)
        for entry in os.get_exec_path(environment)
    )
    runner = shutil.which("systemd-run", path=search_path)
    if runner is None:
        raise RuntimeError("resident systemd lifetime requires systemd-run")
    return os.path.abspath(runner)


class RunnerQualification:
    """Keep only the latest compatible executable and environment for a caller lane."""

    def __init__(self) -> None:
        self._entry: tuple[tuple[object, ...], int] | None = None

    @staticmethod
    def _key(runner: str, scope: bytes, cwd: str) -> tuple[object, ...]:
        path = Path(runner)
        resolved = path.resolve(strict=True)
        info = resolved.stat()
        return (
            runner, resolved, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns, scope, cwd,
        )

    def version(self, runner: str, environment: Mapping[str, str], *, cwd: str) -> int:
        environment_bytes = repr(sorted(environment.items())).encode(errors="surrogateescape")
        scope = hashlib.sha256(environment_bytes).digest()
        key = self._key(runner, scope, cwd)
        if self._entry is not None and key == self._entry[0]:
            return self._entry[1]
        self._entry = None
        version = runner_version(runner, environment, cwd=cwd)
        if self._key(runner, scope, cwd) != key:
            raise RuntimeError("resident systemd runner changed during qualification")
        self._entry = key, version
        return version


def scope_command(
    command: list[str], instance_id: str, environment: Mapping[str, str], *, cwd: str,
    qualification: RunnerQualification | None = None,
) -> list[str]:
    """systemd-run's scope mode execs the target in its own PID after admission."""
    if caller_unit() is None:
        return command
    runner = resolve_runner(environment, cwd=cwd)
    version = (
        runner_version(runner, environment, cwd=cwd) if qualification is None
        else qualification.version(runner, environment, cwd=cwd)
    )
    prefix = [
        runner, "--user", "--scope", "--quiet", "--collect", "--no-ask-password",
        "--unit=agent-daemon-" + instance_id + ".scope",
        "--description=Attributed resident daemon",
    ]
    # Earlier versions never expanded scope argv; 254 introduced expansion.
    if version >= 254:
        prefix.append("--expand-environment=no")
    return [*prefix, "--", *command]
