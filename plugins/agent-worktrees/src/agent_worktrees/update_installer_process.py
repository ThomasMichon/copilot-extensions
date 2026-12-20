"""Installer process adaptation and watchdog deadlines for the updater."""

from __future__ import annotations

import contextvars
import json
import os
import re
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agent_procutil import no_window_flags

from . import installer_run, output, update_events
from .installer_capabilities import (
    HUMAN_UTF8_ENV,
    powershell_file_target,
    powershell_human_utf8_supported,
)

if TYPE_CHECKING:
    from .update_runtime_plan import RuntimeUpdateStep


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


def _run_human_installer(argv: Any, *, label: str, receipt_owned: bool = False,
                         capture_log: list[str] | None = None, **kwargs: Any) -> Any:
    """Adapt only known-human installer streams, never a parsed JSON command."""
    run = installer_run.run_installer if receipt_owned else subprocess.run
    buffered = capture_log is not None and receipt_owned
    line_buffer: Any = None
    if capture_log is not None and receipt_owned:
        # Concurrent installers buffer their lines; the caller replays them in plan
        # order (inside any active human operation), never interleaved. A credential
        # prefix stays joined with its continuation line so replay redacts both.
        try:
            from update_telemetry.human import HumanLineBuffer
        except ImportError:  # pragma: no cover - a runtime built before the library existed
            kwargs["log"] = capture_log.append
        else:
            line_buffer = HumanLineBuffer(capture_log.append)
            kwargs["log"] = line_buffer.feed

    def complete(human: Any, result: Any) -> None:
        if human is not None:
            status = result.status if receipt_owned else f"exit {result.returncode}"
            succeeded = status == "OK" if receipt_owned else result.returncode == 0
            human.complete("done" if succeeded else "failed", status)

    try:
        with output.human_operation(
            label, enabled=output.current_operation() is not None and "log" not in kwargs,
        ) as human:
            target = powershell_file_target(argv)
            captured_powershell = False
            if human is not None or buffered:
                # Admission changes only this child's process environment, never
                # its host/options/target invocation or the parent environment.
                environment = dict(kwargs.get("env", os.environ))
                environment.pop(HUMAN_UTF8_ENV, None)
                kwargs["env"] = environment
                captured_powershell = (
                    os.name == "nt" and target is not None
                    and powershell_human_utf8_supported(target)
                )
                if captured_powershell:
                    environment[HUMAN_UTF8_ENV] = "1"
            if human is not None:
                host = Path(str(argv[0])).name.lower() if argv else ""
                captured_posix = (
                    os.name != "nt" and host in {"bash", "sh"} and len(argv) > 1
                    and Path(str(argv[1])).suffix == ".sh"
                )
                if not (captured_powershell or captured_posix):
                    human.progress(
                        "native UTF-8 output contract unavailable; retaining inherited installer streams",
                        state="warning",
                    )
                    result = run(argv, **kwargs)
                    complete(human, result)
                    return result
            with output.native_output() as fd:
                if fd is not None:
                    if receipt_owned and "log" not in kwargs:
                        kwargs["output_fd"] = fd
                    elif not receipt_owned:
                        kwargs.update(stdout=fd, stderr=fd)
                    if os.name == "nt" and not receipt_owned:
                        kwargs.setdefault("creationflags", no_window_flags())
                result = run(argv, **kwargs)
            complete(human, result)
            return result
    finally:
        if line_buffer is not None:
            line_buffer.flush()


# A runtime that owns no service, scheduled task or zero-downtime cutover may
# declare ``parallelLeafReconcile`` and install beside other such leaves;
# everything else runs in the strict serial tail.
_DEFAULT_MAX_PARALLEL_LEAF_WORKERS = 3


def _max_parallel_leaf_workers() -> int:
    try:
        value = int(os.environ.get("AGENT_WORKTREES_UPDATE_PARALLEL_LEAVES", ""))
    except ValueError:
        return _DEFAULT_MAX_PARALLEL_LEAF_WORKERS
    return min(max(value, 1), _DEFAULT_MAX_PARALLEL_LEAF_WORKERS)


def _is_parallel_leaf_step(step: RuntimeUpdateStep) -> bool:
    """Whether a pending step may run beside other leaves; fail closed."""
    if step.status:
        return False
    try:
        manifest = json.loads((step.artifact / "plugin.json").read_text(encoding="utf-8"))
        scripts = step.artifact / "scripts"
        return (
            isinstance(manifest, dict) and manifest.get("parallelLeafReconcile") is True
            and not manifest.get("zeroDowntimeUpdate")
            and not (scripts / "service.yaml").exists()
            and not (scripts / "windows-scheduled-task.ps1").exists()
        )
    except (OSError, ValueError):
        return False


def run_planned_steps(
    plan: Sequence[RuntimeUpdateStep], execute_step: Callable[..., str], *,
    is_leaf: Callable[[RuntimeUpdateStep], bool], max_workers: int,
) -> bool:
    """Run declared leaves side by side, then every other step strictly in plan order."""
    def run(step: RuntimeUpdateStep, **options: Any) -> tuple[str, int]:
        started = time.monotonic()
        status = execute_step(step, **options)
        return status, int((time.monotonic() - started) * 1000)

    leaves = [index for index, step in enumerate(plan) if is_leaf(step)]
    workers = min(max_workers, len(leaves))
    captured: dict[int, list[str]] = {index: [] for index in leaves}
    futures: dict[int, Future[tuple[str, int]]] = {}
    if workers > 1:
        # Each task gets its own context copy; leaving the pool waits for
        # every leaf before any serial-tail step starts.
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                index: pool.submit(
                    contextvars.copy_context().run, run, plan[index],
                    suppress_header=True, capture_log=captured[index],
                )
                for index in leaves
            }
    planned_results: list[str] = []
    for index, step in enumerate(plan):
        if index in futures:
            status, elapsed_ms = futures[index].result()
            output.header(f"Updating Runtime: {step.name}")
            for line in captured[index]:
                output.info(line)
        else:
            status, elapsed_ms = run(step)
        update_events.record(
            step.phase, f"{step.name}@copilot-extensions", status,
            changed=status.startswith("OK"), duration_ms=elapsed_ms,
        )
        planned_results.append(status)
        if status not in ("SKIPPED (current)", "payload-only"):
            report = output.ok if status.startswith("OK") else (
                output.info if status.startswith("SKIPPED") else output.warn
            )
            report(f"{step.name}: {status}")
    return all(
        status.startswith(("OK", "SKIPPED")) or status == "payload-only"
        for status in planned_results
    )
