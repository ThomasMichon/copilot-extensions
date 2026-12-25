"""Explicit maintenance of provider-declared local runtime prerequisites."""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import importlib.util
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, cast

from agent_procutil.owned_process import OwnedCleanupError

from . import _worktrees, driver, host_restore, mesh

_default_find_module = driver.find_module

def selected_dependencies(
    cwd: Path, machines: Path | None = None, *, deadline: float | None = None,
) -> tuple[str, ...]:
    """Resolve only drivers selected by the fleet, through normal activation."""
    if machines is not None:
        topology = driver.resolve_machines_file(cwd, machines)
    else:
        try:
            own = _worktrees.validate_context()
            selected_path = mesh.find_machines_file(cwd)
            if selected_path is None:
                if deadline is not None:
                    lookup_timeout = min(10.0, _remaining_budget(deadline, "selection"))
                    try:
                        external, status = _worktrees.state_root(cwd, own, timeout=lookup_timeout)
                    except subprocess.TimeoutExpired as error:
                        if time.monotonic() >= deadline:
                            raise _BudgetExhausted(
                                "selection",
                                f"budget-exhausted during selection after {lookup_timeout:g}s: "
                                "installed SSH runtime selection is preserved; "
                                "rerun 'agent-ssh driver-dependencies --apply' to complete dependency maintenance",
                            ) from error
                        raise driver.DriverError(
                            "external topology lookup timed out; no empty fleet was assumed. "
                            "A standalone caller can supply --machines."
                        ) from error
                else:
                    external, status = _worktrees.state_root(cwd, own)
                if external is None:
                    if status == "not-required":
                        _remaining_budget(deadline, "selection")
                        return ()
                    raise driver.DriverError(
                        f"external topology lookup is {status}; no empty fleet was assumed. "
                        "A standalone caller can supply --machines."
                    )
                selected_path = mesh._machines_file_at(external)
            if selected_path is None:
                raise driver.DriverError("no machines.yaml in the selected topology source")
            topology = selected_path.resolve()
        except _BudgetExhausted:
            raise
        except (OSError, ValueError) as error:
            raise driver.DriverError(f"cannot resolve selected topology: {error}") from error
    requested: set[str] = set()
    modules: dict[driver.Driver, dict[str, Any]] = {}

    def include(selected: driver.Driver, key: str, entry: Any, stack: set[driver.Driver]) -> None:
        _remaining_budget(deadline, "selection")
        if selected in stack:
            raise driver.DriverError("selected driver composition contains a cycle")
        if selected not in modules:
            if len(modules) >= 256:
                raise driver.DriverError("selected driver composition exceeds its bound")
            try:
                if deadline is not None and driver.find_module is _default_find_module:
                    path = _default_find_module(selected, cwd, deadline=deadline)
                else:
                    path = driver.find_module(selected, cwd)
            except subprocess.TimeoutExpired as error:
                if deadline is not None and time.monotonic() >= deadline:
                    raise _BudgetExhausted(
                        "selection",
                        "budget-exhausted during selection: installed SSH runtime selection is preserved; "
                        "rerun 'agent-ssh driver-dependencies --apply' to complete dependency maintenance",
                    ) from error
                raise driver.DriverError(
                    f"driver {selected.label} module discovery timed out"
                ) from error
            modules[selected] = driver.load_module(path, selected)
            _remaining_budget(deadline, "selection")
        module = modules[selected]
        declaration = module.get("runtimeDependencies", [])
        if (
            not isinstance(declaration, list) or len(declaration) > 32
            or any(not isinstance(item, str) or not 1 <= len(item) <= 256 for item in declaration)
        ):
            raise driver.DriverError(f"driver {selected.label} runtimeDependencies is invalid")
        requested.update(declaration)
        composed = module.get("composesOutboundDrivers", False)
        if type(composed) is not bool:
            raise driver.DriverError(f"driver {selected.label} composesOutboundDrivers must be a boolean")
        if composed:
            outbound = entry["ssh"].get("outbound", [])
            if not isinstance(outbound, list) or len(outbound) > 32:
                raise driver.DriverError(f"machine '{key}' ssh.outbound must be a bounded driver list")
            for index, reference in enumerate(outbound):
                child = driver.parse_driver(
                    f"{key} outbound[{index}]", {"ssh": {"driver": reference}},
                )
                if child is None:
                    raise driver.DriverError(f"machine '{key}' ssh.outbound has an empty driver")
                include(child, key, entry, stack | {selected})

    for key, entry in driver.load_machines(topology).items():
        selected = driver.parse_driver(key, entry)
        if selected is not None:
            include(selected, key, entry, set())
    if len(requested) > 256:
        raise driver.DriverError("selected driver runtime dependencies exceed their bound")
    _remaining_budget(deadline, "selection")
    return tuple(sorted(requested))


_selected_dependencies = selected_dependencies


def repair_command() -> tuple[list[str], dict[str, str]]:
    """Resolve the existing same-source Machines runtime without provisioning."""
    payload = host_restore.payload_root()
    spec = importlib.util.spec_from_file_location(
        "_ssh_dependency_runtime", payload / "scripts" / "snapshot_runtime.py",
    )
    if spec is None or spec.loader is None:
        raise driver.DriverError("canonical runtime resolver is unavailable")
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    return cast(
        tuple[list[str], dict[str, str]],
        adapter.peer_command(payload, _worktrees.validate_context(), "agent-machines"),
    )


_MAX_WARNING_BYTES = driver.MAX_TEXT - 128


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    if max_bytes <= 3:
        return encoded[:max_bytes].decode("utf-8", errors="ignore")
    return encoded[: max_bytes - 3].decode("utf-8", errors="ignore") + "..."


def _is_optional_incomplete(report: dict[str, Any]) -> bool:
    return (
        report.get("status") == "optional-incomplete"
        and report.get("requiredSatisfied") is True
        and report.get("interrupted") is not True
    )


def _optional_incomplete_warning(report: dict[str, Any]) -> str:
    entries: list[str] = []
    unknown_entries: list[str] = []
    outcomes = report.get("outcomes")
    if isinstance(outcomes, list):
        for outcome in outcomes:
            if not isinstance(outcome, dict) or outcome.get("classification") == "required":
                continue
            owner_satisfied = outcome.get("satisfied")
            if owner_satisfied is True:
                continue
            observed = outcome.get("observedAfter") or outcome.get("observedBefore")
            obs_state = observed.get("state") if isinstance(observed, dict) else None
            obs_reason = observed.get("reason") if isinstance(observed, dict) else None
            installer = outcome.get("installer")
            installer_failed = isinstance(installer, dict) and not (
                installer.get("status") == "exited" and installer.get("exitCode") == 0
            )
            blocked_by = outcome.get("blockedBy") if isinstance(outcome.get("blockedBy"), list) else []
            restart_required = bool(outcome.get("restartRequired"))
            if (
                owner_satisfied is None
                and (
                    obs_state == "ready"
                    or (
                        obs_state == "configuration-empty"
                        and outcome.get("configurationEmpty") == "satisfied"
                    )
                )
                and not installer_failed
                and not blocked_by
                and not restart_required
            ):
                continue
            module = str(outcome.get("module") or "unknown-module")
            if (
                owner_satisfied is None
                and obs_state == "configuration-empty"
                and outcome.get("configurationEmpty") is None
                and not installer_failed
                and not blocked_by
                and not restart_required
            ):
                # Older owners omit both satisfied and configurationEmpty; keep
                # these out of mixed-failure warnings rather than misreporting a
                # satisfied empty module as skipped/incomplete.
                unknown_entries.append(f"{module} (configuration-empty; satisfaction policy unknown)")
                continue
            if isinstance(installer, dict) and installer.get("reason"):
                reason = str(installer["reason"])
            elif installer_failed and isinstance(installer, dict):
                exit_code = installer.get("exitCode")
                reason = f"installer-{installer.get('status')}" + (
                    f"(exit {exit_code})" if exit_code is not None else ""
                )
            elif blocked_by:
                reason = "blocked-by:" + ",".join(str(item) for item in blocked_by)
            elif restart_required:
                reason = "restart-required"
            elif obs_state and obs_reason:
                reason = f"{obs_state}: {obs_reason}"
            elif obs_reason:
                reason = str(obs_reason)
            elif obs_state:
                reason = str(obs_state)
            else:
                reason = "incomplete"
            entries.append(f"{module} ({reason})")
    if not entries and unknown_entries:
        entries = unknown_entries
    if not entries:
        return "optional module(s) incomplete (status: optional-incomplete)"
    prefix = "skipped/incomplete optional module(s): "
    kept: list[str] = []
    used = len(prefix.encode("utf-8"))
    for index, entry in enumerate(entries):
        remaining = len(entries) - index - 1
        reserve = len(f", ... (+{remaining + 1} more)".encode("utf-8")) if remaining >= 0 else 0
        sep = ", " if kept else ""
        addition = len((sep + entry).encode("utf-8"))
        if used + addition + (reserve if remaining > 0 else 0) > _MAX_WARNING_BYTES:
            if not kept:
                return _truncate_utf8(prefix + entry, _MAX_WARNING_BYTES)
            omitted = len(entries) - len(kept)
            return f"{prefix}{', '.join(kept)}, ... (+{omitted} more)"
        kept.append(entry)
        used += addition
    return prefix + ", ".join(kept)


BUDGET_ENV = "AGENT_SSH_DRIVER_DEPENDENCIES_BUDGET_SEC"
DEFAULT_CALL_TIMEOUT_SECONDS = 900.0
MAX_BUDGET_SECONDS = 7200.0


class _BudgetExhausted(driver.DriverError):
    """Classified end-to-end maintenance budget exhaustion identifying the unfinished stage."""

    def __init__(self, stage: str, detail: str) -> None:
        self.stage = stage
        super().__init__(detail)


def resolve_budget(
    explicit: float | None = None,
    environment: Mapping[str, str] | None = None,
) -> float | None:
    """Resolve and validate an optional total run budget in seconds."""
    raw: float | str | None = explicit
    if raw is None:
        env = os.environ if environment is None else environment
        text = env.get(BUDGET_ENV)
        if text is None or not text.strip():
            return None
        raw = text.strip()
    message = f"{BUDGET_ENV} / --budget-seconds must be a positive finite number no greater than {int(MAX_BUDGET_SECONDS)}"
    try:
        budget = float(raw)
    except (TypeError, ValueError):
        raise driver.DriverError(message) from None
    if not math.isfinite(budget) or not 0 < budget <= MAX_BUDGET_SECONDS:
        raise driver.DriverError(message)
    return budget


def _remaining_budget(deadline: float | None, stage: str) -> float:
    if deadline is None:
        return DEFAULT_CALL_TIMEOUT_SECONDS
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _BudgetExhausted(
            stage,
            f"budget-exhausted before {stage}: installed SSH runtime selection is preserved; "
            "rerun 'agent-ssh driver-dependencies --apply' to complete dependency maintenance",
        )
    return min(DEFAULT_CALL_TIMEOUT_SECONDS, remaining)


def _default_request(
    command: list[str],
    environment: dict[str, str],
    cwd: Path,
    arguments: list[str],
    *,
    timeout: float = DEFAULT_CALL_TIMEOUT_SECONDS,
    stage: str = "maintenance",
    deadline: float | None = None,
) -> dict[str, Any]:
    try:
        result = _worktrees.run_caller_owned(
            [*command, *arguments], cwd=cwd, env=environment, timeout=timeout,
            max_stdout_bytes=1024 * 1024, max_stderr_bytes=65536,
        )
    except subprocess.TimeoutExpired as error:
        if deadline is not None and time.monotonic() >= deadline:
            raise _BudgetExhausted(
                stage,
                f"budget-exhausted during {stage} after {timeout:g}s: installed SSH runtime selection is preserved; "
                "rerun 'agent-ssh driver-dependencies --apply' to complete dependency maintenance",
            ) from error
        raise driver.DriverError(
            f"installation owner timed out during {stage} after {timeout:g}s; "
            "installed SSH runtime selection is preserved"
        ) from error
    try:
        report = json.loads(result.stdout)
    except (ValueError, UnicodeError) as error:
        detail = (
            "inspect before retrying an unknown apply"
            if "--apply" in arguments else "no apply was requested"
        )
        raise driver.DriverError(f"installation owner returned no valid result; {detail}") from error
    if result.returncode or not isinstance(report, dict):
        if (
            "--apply" in arguments
            and result.returncode == 2
            and isinstance(report, dict)
            and _is_optional_incomplete(report)
        ):
            return report
        failure = report if isinstance(report, dict) else {"status": "invalid-result"}
        raise driver.DriverError(
            "installation owner refused dependency maintenance; inspect before retrying: "
            + json.dumps(failure, sort_keys=True)[-3000:]
        )
    return report


_request = _default_request


def _call_request(
    command: list[str],
    environment: dict[str, str],
    cwd: Path,
    arguments: list[str],
    *,
    deadline: float | None,
    stage: str,
) -> dict[str, Any]:
    timeout = _remaining_budget(deadline, stage)
    if _request is _default_request:
        return _default_request(
            command, environment, cwd, arguments,
            timeout=timeout, stage=stage, deadline=deadline,
        )
    return _request(command, environment, cwd, arguments)


def _default_maintain(
    cwd: Path,
    *,
    machines: Path | None = None,
    apply: bool = False,
    deadline: float | None = None,
    verified_capabilities: set[tuple[str, ...]] | None = None,
) -> tuple[dict[str, Any], bool]:
    attempted = False
    try:
        _remaining_budget(deadline, "selection")
        if selected_dependencies is _selected_dependencies:
            requested = _selected_dependencies(cwd, machines, deadline=deadline)
        else:
            requested = selected_dependencies(cwd, machines)
        _remaining_budget(deadline, "selection")
        if not requested:
            return driver.make_result("ready", "no selected driver runtime dependencies"), attempted
        command, environment = repair_command()
        environment = dict(environment)
        environment["AGENT_MACHINES_NO_SELFPROVISION"] = "1"
        environment["COPILOT_PROJECT_DIR"] = str(cwd)
        capability_key = tuple(command)
        if verified_capabilities is None or capability_key not in verified_capabilities:
            try:
                capability = _call_request(
                    command[:-2], environment, cwd,
                    ["-c", "import importlib.resources,json\n"
                     "try:\n"
                     " value=importlib.resources.files('agent_machines').joinpath("
                     "'installation-repair-v1.json').read_text(encoding='utf-8')\n"
                     "except (FileNotFoundError,OSError):\n value='{}'\n"
                     "print(value)\n"],
                    deadline=deadline,
                    stage="capability",
                )
            except _BudgetExhausted:
                raise
            except driver.DriverError as error:
                raise driver.DriverError(
                    "installation owner lacks explicit refresh support; update its owning installation"
                ) from error
            if (
                capability.get("schema") != "copilot-extensions.installation-repair"
                or capability.get("version") != 1 or capability.get("refresh") != 1
            ):
                raise driver.DriverError("installation owner lacks explicit refresh support; update its owning installation")
            if verified_capabilities is not None:
                verified_capabilities.add(capability_key)
        base = ["installation-repair", "--project-root", str(cwd), "--json"]
        discovered = _call_request(
            command, environment, cwd, base,
            deadline=deadline,
            stage="discovery",
        )
        available = discovered.get("available")
        if not isinstance(available, list) or any(not isinstance(item, str) for item in available):
            raise driver.DriverError("installation owner returned an invalid module inventory")
        selection: list[str] = []
        for dependency in requested:
            matches = [item for item in available if item.endswith("::" + dependency)]
            if len(matches) != 1:
                raise driver.DriverError(f"dependency {dependency} has no unique active installation owner")
            selection.extend(["--module", matches[0]])
        plan = _call_request(
            command, environment, cwd, [*base, *selection],
            deadline=deadline,
            stage="planning",
        )
        if (
            plan.get("schema") != "copilot-extensions.installation-repair"
            or plan.get("version") != 1 or not isinstance(plan.get("planDigest"), str)
            or not plan["planDigest"] or not plan.get("selected")
        ):
            raise driver.DriverError("installation owner returned no selected repair plan")
        if not apply:
            return driver.make_result("planned", "selected driver dependencies planned; no installer invoked"), attempted
        outcomes = plan.get("outcomes")
        if not isinstance(outcomes, list) or not outcomes:
            raise driver.DriverError("installation owner returned no dependency readiness outcomes")
        if any(not isinstance(row, dict) or row.get("restart") != "none" for row in outcomes):
            raise driver.DriverError(
                "automatic driver dependency refresh supports only restart-free closures; "
                "use the installation owner's explicit refresh, restart confirmation and "
                "non-refresh continuation. No dependency installer was invoked."
            )
        _remaining_budget(deadline, "refresh")
        attempted = True
        completed = _call_request(
            command, environment, cwd,
            [*base, *selection, "--apply", "--refresh", "--expected-plan-digest", plan["planDigest"]],
            deadline=deadline,
            stage="refresh",
        )
        if (
            completed.get("status") == "ready"
            and completed.get("requiredSatisfied") is True
            and completed.get("interrupted") is not True
        ):
            return driver.make_result("applied", "selected driver runtime dependencies converged"), attempted
        if _is_optional_incomplete(completed):
            warning = _optional_incomplete_warning(completed)
            return driver.make_result(
                "applied",
                _truncate_utf8(
                    f"selected required driver runtime dependencies converged; warning: {warning}",
                    driver.MAX_TEXT,
                ),
            ), attempted
        raise driver.DriverError("selected driver dependencies did not converge; inspect installation-repair")
    except OwnedCleanupError:
        raise
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, driver.DriverError) as error:
        return driver.make_result("failed", str(error)[:driver.MAX_TEXT]), attempted


_maintain = _default_maintain


def maintain(
    cwd: Path,
    *,
    machines: Path | None = None,
    apply: bool = False,
    budget_seconds: float | None = None,
) -> dict[str, Any]:
    """Converge selected prerequisites only through the canonical repair owner."""
    try:
        budget = resolve_budget(budget_seconds)
    except driver.DriverError as error:
        return driver.make_result("failed", str(error)[:driver.MAX_TEXT])
    deadline = (time.monotonic() + budget) if budget is not None else None
    if _maintain is _default_maintain:
        return _default_maintain(cwd, machines=machines, apply=apply, deadline=deadline)[0]
    return _maintain(cwd, machines=machines, apply=apply)[0]


def command(args: argparse.Namespace) -> int:
    """Print the existing driver-result protocol for explicit maintenance."""
    roots: list[Path] = (
        [Path.cwd()] if args.project_root is None else
        args.project_root if isinstance(args.project_root, list) else [args.project_root]
    )
    try:
        budget = resolve_budget(getattr(args, "budget_seconds", None))
    except driver.DriverError as error:
        result = driver.make_result("failed", str(error)[:driver.MAX_TEXT])
        print(json.dumps(result) if args.json else driver.render_human(result, "driver-dependencies"))
        return driver.exit_code(result)
    deadline = (time.monotonic() + budget) if budget is not None else None
    verified_capabilities: set[tuple[str, ...]] = set()
    results: list[dict[str, Any]] = []
    unique_roots = tuple(dict.fromkeys(path.resolve() for path in roots))
    for index, root in enumerate(unique_roots):
        if deadline is not None and time.monotonic() >= deadline:
            remaining_count = len(unique_roots) - index
            results.append(driver.make_result(
                "failed",
                f"budget-exhausted before context {index + 1}/{len(unique_roots)} "
                f"({remaining_count} repository context(s) unfinished): installed SSH runtime selection is preserved; "
                "rerun 'agent-ssh driver-dependencies --apply' to complete dependency maintenance",
            ))
            break
        if _maintain is _default_maintain:
            result, attempted = _default_maintain(
                root,
                machines=args.machines,
                apply=args.apply,
                deadline=deadline,
                verified_capabilities=verified_capabilities,
            )
        else:
            result, attempted = _maintain(root, machines=args.machines, apply=args.apply)
        results.append(result)
        if result["state"] == "failed" and (
            attempted or result.get("detail", "").startswith("budget-exhausted ")
        ):
            break
    failures = [result["detail"] for result in results if result["state"] == "failed"]
    if failures:
        result = driver.make_result("failed", " | ".join(failures)[:driver.MAX_TEXT])
    else:
        states = {result["state"] for result in results}
        state = "applied" if "applied" in states else "planned" if "planned" in states else "ready"
        warnings = [
            result["detail"].split("; warning: ", 1)[1]
            for result in results
            if "; warning: " in result["detail"]
        ]
        detail = f"checked {len(results)} SSH repository context(s)"
        if warnings:
            bounded_warning = _truncate_utf8(" | ".join(warnings), _MAX_WARNING_BYTES)
            print(f"agent-ssh driver-dependencies: warning: {bounded_warning}", file=sys.stderr)
            detail = _truncate_utf8(f"{detail}; warning: {bounded_warning}", driver.MAX_TEXT)
        result = driver.make_result(state, detail)
    print(json.dumps(result) if args.json else driver.render_human(result, "driver-dependencies"))
    return driver.exit_code(result)
