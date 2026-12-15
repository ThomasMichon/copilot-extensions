"""Local lifecycle glue for this directory service, not a manager process."""
from __future__ import annotations

import os
from pathlib import Path
import time
from typing import Any

from agent_procutil import spawn_daemon
from agent_procutil.daemon_instances import DaemonInstanceSpec
from fleet_manager.private_state import private_directory
from single_instance_lease import OperationLock, OperationLockedError

from .config import Document, ServiceConfig, check
from .local_control import LocalControl, config_identity, records, request


class LocalStartupUncertain(RuntimeError):
    """Keep the original native candidate attributable when readiness is unknown."""

    def __init__(self, process: Any) -> None:
        self.process = process
        super().__init__("local-startup-outcome-unknown")


def _launch_cwd(data: Path) -> Path:
    # Win32 rejects long lpCurrentDirectory even with an extended executable.
    return Path(data.anchor) if os.name == "nt" and len(str(data)) >= 260 else data


def _matching(binding: Any, config: ServiceConfig) -> list[Document]:
    expected = config_identity(binding, config)
    matches = []
    for record in records(config):
        try:
            if not Path(record["root"]).samefile(binding.root):
                continue
        except OSError:
            continue
        if (record["slot"] == binding.slot.name
                and record["source"] == binding.identity.document()
                and record["config_identity"] == expected):
            matches.append(record)
    return matches


def start(binding: Any, policy_path: Path, config: ServiceConfig) -> Document:
    """Reuse an attested exact owner; cold-replace the addressed native role."""
    from .native_receiver import NativeReceiverConfig

    native = isinstance(config, NativeReceiverConfig)
    deadline = time.monotonic() + (300 if native else 60)
    if not native:
        return _start(binding, policy_path, config, deadline)
    data = Path(config.to_dict()["data_dir"]).resolve()
    private_directory(data)
    operation = OperationLock(data / ".native-lifecycle.lock")
    while True:
        try:
            operation.acquire()
            break
        except OperationLockedError:
            check(time.monotonic() < deadline, "local-start-deadline")
            time.sleep(.05)
    try:
        return _start(binding, policy_path, config, deadline)
    finally:
        operation.release()


def _start(
    binding: Any, policy_path: Path, config: ServiceConfig, deadline: float,
) -> Document:
    from .source_start import ensure_selected, load_provider
    from .native_receiver import NativeReceiverConfig

    ensure_selected(binding)

    def call(record: Document, operation: str) -> Document:
        return request(config, record, operation, timeout=deadline - time.monotonic())

    data = Path(config.to_dict()["data_dir"]).resolve()
    private_directory(data)
    existing = _matching(binding, config)
    for record in existing:
        try:
            health = call(record, "health")
        except (OSError, ValueError, RuntimeError, TimeoutError):
            continue
        if health["ready"]:
            return {"state": "ready", "reused": True}
        preparation = call(record, "prepare")
        if preparation["prepared"]:
            health = call(record, "activate")
            check(health["ready"], "local-service-resume-not-ready")
            return {"state": "ready", "reused": True}
    if isinstance(config, NativeReceiverConfig):
        from .native_receiver import preflight

        replacing = []
        for record in records(config):
            try:
                same_root = Path(record["root"]).samefile(binding.root)
            except OSError:
                same_root = False
            if same_root:
                check(record["peer"]["pid"] != os.getpid(), "local-self-stop-refused")
                replacing.append(record)
        if replacing:
            check(time.monotonic() < deadline, "local-start-deadline")
            preflight(config)
        for record in replacing:
            ensure_selected(binding)
            check(time.monotonic() < deadline, "local-start-deadline")
            request(config, record, "stop", wait_exit=True)
    ensure_selected(binding)
    check(time.monotonic() < deadline, "local-start-deadline")
    logs = binding.root / "logs"
    private_directory(logs)
    bootstrap = binding.slot / ".runtime-bootstrap" / "runtime_launcher.py"
    check(bootstrap.is_file(), "installed-retention-bootstrap-required")
    _, engine = load_provider(binding.slot)._resources(binding.slot)
    process = spawn_daemon(
        [engine._native_retained_path(binding.python), "-I", "-S", "-B", str(bootstrap),
         "-m", "agent_ssh_service",
         "__local-serve", "--config", str(policy_path)],
        cwd=_launch_cwd(data), log_path=logs / "ssh-service.log",
        instance=DaemonInstanceSpec(
            "agent-ssh-service", data, Path(__file__).with_name("__main__.py"),
        ),
    )
    try:
        while True:
            if process.poll() is not None:
                raise RuntimeError("local-service-start-failed")
            for record in _matching(binding, config):
                if record["peer"]["pid"] != process.pid:
                    continue
                preparation = call(record, "prepare")
                check(preparation["prepared"], "local-service-preparation-refused")
                health = call(record, "activate")
                if health["ready"]:
                    return {"state": "ready", "reused": False}
            if time.monotonic() >= deadline:
                raise TimeoutError("local-start-deadline")
            time.sleep(0.1)
    except Exception as error:
        raise LocalStartupUncertain(process) from error


def stop(binding: Any, config: ServiceConfig) -> None:
    """Explicit stop of the exact managed cohort; no PID/legacy fallback."""
    owners = _matching(binding, config)
    check(len(owners) == 1, "exact-local-owner-required")
    check(owners[0]["peer"]["pid"] != os.getpid(), "local-self-stop-refused")
    request(config, owners[0], "stop", wait_exit=True)


async def serve(binding: Any, config: ServiceConfig) -> int:
    """Keep local control inside the actual admitted foreground lifetime."""
    from .__main__ import _foreground

    control = LocalControl(binding, config)
    try:
        return await _foreground(config, lifecycle=control)
    finally:
        await control.close()
