"""Readiness of the existing Linux primary supervisor, not a launch path."""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any

from . import __version__
from .supervisor_native_lifecycle import NativeOwnershipUnconfirmed

if TYPE_CHECKING:
    from .source_start import SupervisorStartupPlan

log = logging.getLogger(__name__)


def primary_unit(root: Path) -> str:
    """Match the POSIX installer's unit name, including its path normalization."""
    from .install_paths import SCOPED_SERVICE_HASH_LENGTH, legacy_install_dir

    def identity(path: Path) -> bytes:
        return os.fsencode(path).replace(b"\\", b"/").lower()

    selected = identity(root)
    if selected == identity(legacy_install_dir()):
        return "agent-dispatch-supervisor.service"
    suffix = hashlib.sha256(selected).hexdigest()[:SCOPED_SERVICE_HASH_LENGTH]
    return f"agent-dispatch-supervisor-{suffix}.service"


def serve_entry(args: Any) -> int:
    from agent_procutil.daemon_instances import admit_daemon_instance
    from .supervise_cli import _cmd_supervise_serve

    try:
        native = primary_binding(args, list(sys.argv[1:]))
    except (OSError, ValueError, RuntimeError):
        log.warning("native supervisor readiness binding is unconfirmed", exc_info=True)
        native = None
    if native is None:
        return _cmd_supervise_serve(args)
    root, binding = native
    with admit_daemon_instance(
        "agent-dispatch-supervisor", runtime_root=root, source=__file__, purpose="production",
    ) as guard:
        return _cmd_supervise_serve(args, native_source=(root, binding, guard))


def in_primary_unit(pid: int, unit: str) -> bool:
    if sys.platform != "linux" or pid <= 0:
        return False
    try:
        cgroup = Path(f"/proc/{pid}/cgroup").read_text()
    except FileNotFoundError:
        return False
    except OSError as error:
        raise NativeOwnershipUnconfirmed("native supervisor cgroup is unavailable") from error
    return any(line.rsplit("/", 1)[-1] == unit for line in cgroup.splitlines())


def require_primary_main_pid(pid: int, unit: str) -> None:
    try:
        result = subprocess.run(
            ["systemctl", "--user", "show", "--property=MainPID", "--value", unit],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise NativeOwnershipUnconfirmed("native primary supervisor MainPID is unavailable") from error
    if result.returncode != 0 or result.stdout.strip() != str(pid) or not in_primary_unit(pid, unit):
        raise NativeOwnershipUnconfirmed("native primary supervisor MainPID does not match the owner")


def _native_arguments(plan: SupervisorStartupPlan) -> list[str]:
    from .supervisor_lane_status import profile_arguments

    # Use the generated systemd launcher's defaults, not passive Source defaults.
    return profile_arguments(plan.profile_values or {})


def primary_binding(args: Any, arguments: list[str]) -> tuple[Path, Any] | None:
    """Bind only an ordinary selected Source process started by the primary unit."""
    from .client_authority import supervisor_authority_target
    from .source_start import SupervisorStartupPlan, _path_name, require_selected_source, supervisor_plan
    from .supervise_registration_cli import build_profile_parser
    from .supervisor_lane_status import GENERATION_ENV, PROFILE_ENV
    from .supervisor_native_lifecycle import native_restart_unit
    from .supervisor_profile import OWNER_ENV, MasterProfile
    from .supervisor_source import effective_settings

    if (
        sys.platform != "linux" or ".profile." not in __version__
        or not os.environ.get("AGENT_DISPATCH_SUPERVISOR_SYSTEMD_UNIT")
        or any(key in os.environ for key in (GENERATION_ENV, OWNER_ENV, PROFILE_ENV))
        or args.once or args.no_single_instance or args.source_candidate is not None
    ):
        return None
    unit = native_restart_unit()
    if unit is None:
        return None
    root = _path_name(require_selected_source())
    if unit != primary_unit(root):
        return None
    require_primary_main_pid(os.getpid(), unit)
    plan = supervisor_plan(root)
    if not isinstance(plan, SupervisorStartupPlan) or plan.profile != root / "supervisor.env":
        return None
    values = plan.profile_values or {}
    if (
        os.environ.get("AGENT_DISPATCH_SUPERVISOR_ENV_FILE") != str(plan.profile)
        or any(os.environ.get(key) != value for key, value in values.items())
    ):
        return None
    native_args = build_profile_parser().parse_args(_native_arguments(plan))
    if (
        effective_settings(args) != effective_settings(native_args)
        or supervisor_authority_target(args) != supervisor_authority_target(native_args)
    ):
        return None
    return root, MasterProfile(
        plan.profile, plan.profile_generation, arguments,
        source_primary=True, profile_values=values,
    )


def primary_publisher(root: Path, binding: Any, guard: Any, args: Any, daemon: Any, clients: Any) -> Any:
    from .action_controls import action_inhibited
    from .source_start import require_selected_source
    from .supervisor_source import CandidateAdmission, _profile_current

    receipt = CandidateAdmission(root, __version__, guard, lambda: None, probe=lambda: None)
    clients.callback(receipt.close)
    unit = primary_unit(root)

    def publish() -> None:
        if receipt.artifact is not None:
            return
        if (
            action_inhibited("supervisor-reconcile", root=root, automatic=False, logger=log)
            or not require_selected_source().samefile(root)
            or not _profile_current(binding.preparation())
        ):
            return
        require_primary_main_pid(os.getpid(), unit)
        receipt._publish(daemon, args=args, binding=binding, native_unit=unit)

    return publish


def wait_for_primary(
    plan: SupervisorStartupPlan, lock: Path, pid: int, *, timeout: float,
) -> dict[str, Any]:
    """Observe the native lease; never start a candidate or restart the unit."""
    from .client_authority import supervisor_authority_target
    from .companion import process_start_token
    from .single_instance import is_locked, read_holder_pid
    from .source_start import require_selected_source
    from .supervise_registration_cli import build_profile_parser
    from .supervisor_profile import MasterProfile
    from .supervisor_source import effective_settings, read_prepared
    from .supervisor_status_io import completed_cycle_ready, read_status, runtime_status_path

    assert plan.profile is not None
    token = process_start_token(pid)
    if not token:
        raise NativeOwnershipUnconfirmed("native primary supervisor process birth is unavailable")
    unit = primary_unit(plan.root)
    require_primary_main_pid(pid, unit)
    arguments = _native_arguments(plan)
    args = build_profile_parser().parse_args(arguments)
    binding = MasterProfile(plan.profile, plan.profile_generation, arguments, source_primary=True)
    expected = {
        "settings": effective_settings(args),
        "profile_binding": binding.preparation(),
        "native_unit": unit,
    }
    authority = supervisor_authority_target(args)
    generation = {"pid": pid, "start_token": token}
    owner = {"pid": pid, "authority_target": authority}
    deadline = time.monotonic() + timeout
    while True:
        if not is_locked(lock) or read_holder_pid(lock) != pid or process_start_token(pid) != token:
            raise NativeOwnershipUnconfirmed("native primary supervisor lease changed")
        if (
            not require_selected_source().samefile(plan.root)
            or hashlib.sha256(plan.profile.read_bytes()).hexdigest() != plan.profile_generation
        ):
            raise NativeOwnershipUnconfirmed("native primary supervisor selection or profile changed")
        status, error = read_status(runtime_status_path(plan.scope))
        if error is not None and error != "status-read-unavailable":
            raise NativeOwnershipUnconfirmed(f"native primary supervisor status is unavailable: {error}")
        if status is not None and status.get("generation") == generation:
            if status.get("runtime_version") != __version__:
                raise NativeOwnershipUnconfirmed("selected supervisor requires cutover by its native unit owner")
            if (
                status.get("profile_binding") == expected["profile_binding"]
                and status.get("owner") == owner
                and "completed_cycle" in status and completed_cycle_ready(status)
            ):
                proof = read_prepared(
                    plan.root, __version__, plan.scope, pid=pid, authority=authority, expected=expected,
                )
                if proof is not None and proof["generation"] == generation and proof["owner"] == owner:
                    require_primary_main_pid(pid, unit)
                    if (
                        is_locked(lock) and read_holder_pid(lock) == pid and process_start_token(pid) == token
                        and require_selected_source().samefile(plan.root)
                        and hashlib.sha256(plan.profile.read_bytes()).hexdigest() == plan.profile_generation
                    ):
                        return {"status": "ready", "pid": pid}
        if time.monotonic() >= deadline:
            raise NativeOwnershipUnconfirmed("native primary supervisor prepared owner and completed cycle remain unconfirmed")
        time.sleep(0.1)
