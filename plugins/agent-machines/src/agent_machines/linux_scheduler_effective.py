"""Complete exposed definitions after canonical scheduler-file rebuild binding."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .legacy_fleet_definitions import historical_manager_parts
from .scheduler_retirement import RetirementRefused, definition_machine
from .systemd_cgroup_definition import CGROUP_PROPERTIES, cgroup_properties_match
from .systemd_execution_context import EXECUTION_CONTEXT_PROPERTIES, execution_context_properties_match
from .systemd_manager_defaults import ManagerDefaults
from .systemd_referenced_reader import ReferencedUnit
from .systemd_service_controls import SERVICE_CONTROL_PROPERTIES, service_control_properties_match
from .systemd_timer_definition import timer_properties_match_rendered
from .systemd_unit_definition import unit_properties_match_rendered


def _execution(
    kind: str, tasks: Any, tier: str, home: Path, body: str,
) -> tuple[tuple[str, ...], str, tuple[str, ...]]:
    parts = tuple(
        tasks._task_command_parts(tier, home=home, machine=definition_machine(body))
        if kind == "self" else tasks._task_command_parts(tier, home=home)
    )
    candidates = [parts]
    if kind == "fleet":
        candidates.extend(
            tuple(historical_manager_parts(
                tasks, home=home, marked=marked, automatic=automatic,
            ))
            for marked, automatic in ((False, False), (True, False), (False, True))
        )
    commands = [line for line in body.splitlines() if line.startswith("ExecStart=")]
    selected = [
        candidate for candidate in candidates
        if commands == ["ExecStart=" + " ".join(tasks._systemd_quote(part) for part in candidate)]
    ]
    directories = [line.removeprefix("WorkingDirectory=") for line in body.splitlines()
                   if line.startswith("WorkingDirectory=")]
    assignments = [line for line in body.splitlines() if line.startswith("Environment=")]
    path = f"PATH={home / '.local' / 'bin'}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    if (
        len(selected) != 1 or len(directories) != 1
        or assignments not in ([], ["Environment=" + tasks._systemd_quote(path)])
    ):
        raise RetirementRefused("canonical execution projection is unsupported")
    return selected[0], directories[0], (path,) if assignments else ()


def require_effective_linux_pair(
    kind: str, tasks: Any, tier: str, *, home: Path, directory: Path,
    service_body: str, timer_body: str, service: ReferencedUnit, timer: ReferencedUnit,
    defaults: ManagerDefaults,
) -> None:
    """Compare every exposed Unit/Service/Timer property against admitted file bodies.

    Only the rebuild/file-binding caller may supply these already recognized
    canonical bodies. This is not a cached-file heuristic or activity lease;
    hidden configuration still relies on the enclosing complete rebuild binding.
    """
    stem = tasks.TIER_SPECS[tier].task_name
    if (service.unit.name, timer.unit.name) != (stem + ".service", stem + ".timer"):
        raise RetirementRefused("effective definition did not address the canonical pair")
    for unit, body in ((service, service_body), (timer, timer_body)):
        if not unit_properties_match_rendered(
            unit.unit_properties, unit_name=unit.unit.name, rendered_unit=body,
            fragment_path=str(directory / unit.unit.name),
            default_start_limit_interval_usec=defaults.start_limit_interval_usec,
            default_start_limit_burst=defaults.start_limit_burst,
        ):
            raise RetirementRefused(f"effective Unit definition does not match: {unit.unit.name}")
    values = dict(service.type_properties)
    if (
        len(values) != len(service.type_properties)
        or values.keys() != (
            SERVICE_CONTROL_PROPERTIES | EXECUTION_CONTEXT_PROPERTIES | CGROUP_PROPERTIES
        )
    ):
        raise RetirementRefused("effective Service property set is incomplete or unsupported")
    argv, working_directory, environment = _execution(kind, tasks, tier, home, service_body)
    if not (
        service_control_properties_match(
            tuple((key, value) for key, value in service.type_properties if key in SERVICE_CONTROL_PROPERTIES),
            expected_argv=argv, defaults=defaults.service,
        )
        and execution_context_properties_match(
            tuple((key, value) for key, value in service.type_properties if key in EXECUTION_CONTEXT_PROPERTIES),
            expected_working_directory=working_directory, expected_environment=environment,
            defaults=defaults.execution,
        )
        and cgroup_properties_match(
            tuple((key, value) for key, value in service.type_properties if key in CGROUP_PROPERTIES),
            defaults=defaults.cgroup,
        )
    ):
        raise RetirementRefused(f"effective Service definition does not match: {service.unit.name}")
    if not timer_properties_match_rendered(
        timer.type_properties, rendered_timer=timer_body, service_name=service.unit.name,
        default_accuracy_usec=defaults.timer_accuracy_usec,
    ):
        raise RetirementRefused(f"effective Timer definition does not match: {timer.unit.name}")
