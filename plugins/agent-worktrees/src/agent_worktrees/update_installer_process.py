"""Installer process adaptation and watchdog deadlines for the updater."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
import re
import subprocess
import threading
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from agent_procutil import no_window_flags

from . import installer_run, output
from .installer_capabilities import (
    HUMAN_UTF8_ENV,
    powershell_file_target,
    powershell_human_utf8_supported,
)


def _installer_timeout(
    name: str, environment: Mapping[str, str], plugin_dir: Path | None = None,
) -> int:
    """Leave the installer watchdog time to terminate its tree and publish failure."""
    variable = re.sub(r"[^A-Za-z0-9]+", "_", name).upper() + "_INSTALL_DEADLINE_SEC"
    raw = environment.get(variable) or environment.get("COPILOT_PLUGIN_INSTALL_DEADLINE_SEC")
    deadline = 480
    if raw:
        try:
            deadline = int(raw)
        except ValueError as error:
            raise ValueError(f"{name}: invalid installer deadline {raw!r}; expected integer seconds") from error
    elif plugin_dir is not None:
        manifest = plugin_dir / "plugin.json"
        try:
            manifest_text = manifest.read_text(encoding="utf-8")
        except FileNotFoundError:
            pass
        else:
            data = json.loads(manifest_text)
            if not isinstance(data, dict):
                raise ValueError(f"{name}: installer manifest must be an object")
            deadline = data.get("installerDeadlineSeconds", 480)
            if type(deadline) is not int or deadline <= 0:
                raise ValueError(f"{name}: installerDeadlineSeconds must be a positive integer")
    # Disabling the inner watchdog must not disable the updater's safety bound.
    return (deadline if deadline > 0 else 480) + 30


def installer_deadline_status(error: Exception) -> str:
    """Status for a failed :func:`_installer_timeout`, keeping its cause.

    An unreadable manifest is an OS failure (its ``[Errno N]`` marker classifies
    it), never an invalid deadline value.
    """
    if isinstance(error, OSError):
        return f"installer manifest unreadable: {error}"
    return f"invalid installer deadline: {error}"


_HEARTBEAT_INTERVAL_S = 15.0


@contextmanager
def _human_heartbeat(
    human: Any, *, interval_s: float = _HEARTBEAT_INTERVAL_S,
) -> Iterator[None]:
    """Emit periodic human-operation progress lines while an installer child runs."""
    if human is None or interval_s <= 0:
        yield
        return
    stop = threading.Event()

    def _beat() -> None:
        while not stop.wait(interval_s):
            human.progress("still working", state="running")

    thread = threading.Thread(
        target=_beat, name="update-installer-heartbeat", daemon=True,
    )
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=1.0)


def _run_human_installer(
    argv: Sequence[str], *, label: str, receipt_owned: bool = False, **kwargs: Any,
) -> Any:
    """Adapt only known-human installer streams, never a parsed JSON command."""
    run = installer_run.run_installer if receipt_owned else subprocess.run

    def run_monitored(human: Any) -> Any:
        heartbeat = globals().get("_human_heartbeat")
        if heartbeat is None:
            return run(argv, **kwargs)
        with heartbeat(human):
            return run(argv, **kwargs)

    def complete(human: Any, result: Any) -> None:
        if human is not None:
            status = result.status if receipt_owned else f"exit {result.returncode}"
            succeeded = status == "OK" if receipt_owned else result.returncode == 0
            human.complete("done" if succeeded else "failed", status)

    with output.human_operation(
        label, enabled=output.current_operation() is not None,
    ) as human:
        target = powershell_file_target(argv)
        if human is not None:
            # Admission changes only this child's process environment, never
            # its host/options/target invocation or the parent environment.
            environment = dict(kwargs.get("env", os.environ))
            environment.pop(HUMAN_UTF8_ENV, None)
            kwargs["env"] = environment
            host = Path(str(argv[0])).name.lower() if argv else ""
            captured_powershell = (
                os.name == "nt" and target is not None
                and powershell_human_utf8_supported(target)
            )
            captured_posix = (
                os.name != "nt" and host in {"bash", "sh"} and len(argv) > 1
                and Path(str(argv[1])).suffix == ".sh"
            )
            if not (captured_powershell or captured_posix):
                human.progress(
                    "native UTF-8 output contract unavailable; retaining inherited installer streams",
                    state="warning",
                )
                result = run_monitored(human)
                complete(human, result)
                return result
            if captured_powershell:
                environment[HUMAN_UTF8_ENV] = "1"
        with output.native_output() as fd:
            if fd is not None:
                if receipt_owned:
                    kwargs["output_fd"] = fd
                else:
                    kwargs.update(stdout=fd, stderr=fd)
                if os.name == "nt" and not receipt_owned:
                    kwargs.setdefault("creationflags", no_window_flags())
            result = run_monitored(human)
        complete(human, result)
        return result
