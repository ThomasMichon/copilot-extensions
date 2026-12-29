"""Retain the canonical systemd command template for one script-worker lane."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from pathlib import Path

_TEMPLATE = "dispatch-qualification"
_UNIT = f"--unit=agent-daemon-{_TEMPLATE}.scope"


class RunnerQualification:
    def __init__(self) -> None:
        self._entry: tuple[tuple[object, ...], tuple[str, ...]] | None = None

    @staticmethod
    def _key(runner: str, environment_digest: bytes, cwd: str) -> tuple[object, ...]:
        target = Path(runner).resolve(strict=True)
        info = target.stat()
        return (
            runner, target, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns, environment_digest, cwd,
        )

    def command(
        self, command: list[str], instance: str, environment: Mapping[str, str], *, cwd: str,
    ) -> list[str]:
        from agent_procutil.linux_daemon_scope import caller_unit, resolve_runner, scope_command

        if caller_unit() is None:
            raise RuntimeError("script worker has no independent systemd scope")
        # Compare the full runner environment without retaining its values.
        raw = repr(sorted(environment.items())).encode(errors="surrogateescape")
        scope = hashlib.sha256(raw).digest()
        runner = resolve_runner(environment, cwd=cwd)
        key = self._key(runner, scope, cwd)
        if self._entry is None or self._entry[0] != key:
            self._entry = None
            prefix = scope_command([], _TEMPLATE, environment, cwd=cwd)
            if (
                not prefix or prefix[0] != runner or prefix[-1] != "--"
                or prefix.count(_UNIT) != 1 or self._key(runner, scope, cwd) != key
            ):
                raise RuntimeError("cannot bind the script worker's systemd runner")
            self._entry = key, tuple(prefix)
        return [
            *(f"--unit=agent-daemon-{instance}.scope" if arg == _UNIT else arg
              for arg in self._entry[1]),
            *command,
        ]
