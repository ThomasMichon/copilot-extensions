"""Installation-owned admission and bounded execution for plugin reconciliation."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, TypedDict


class _StreamArguments(TypedDict, total=False):
    output_fd: int
    log: Callable[[str], None]


class _SettlementArguments(TypedDict, total=False):
    on_settled: Callable[[], None]


def run_plan_step(
    argv: Sequence[str], update: dict[str, Any], log: Callable[[str], None],
    *, output_fd: int | None = None,
) -> int:
    """Run one plan step under its installer deadline, killing its tree on expiry."""
    from . import reconcile
    from ._promoted_payload import promoted_marketplace_scope

    with promoted_marketplace_scope(home=reconcile._home(), copilot_home=reconcile._copilot_home()):
        return _run_plan_step_leased(argv, update, log, output_fd=output_fd)


def _run_plan_step_leased(
    argv: Sequence[str], update: dict[str, Any], log: Callable[[str], None],
    *, output_fd: int | None = None,
) -> int:
    from . import reconcile
    from .installer_run import run_installer
    from . import update_runtime

    _installer_timeout: Callable[[str, Mapping[str, str], Path | None], int] = getattr(
        update_runtime, "_installer_timeout",
    )

    env = os.environ.copy()
    for key in update.get("unset_environment", reconcile._RUNTIME_ENV_UNSET):
        env.pop(str(key), None)
    for key, value in update.get("environment", {}).items():
        env[str(key)] = str(value)
    service = str(update.get("service", "plugin"))
    from ._promoted_payload import promoted_payload_dir

    promoted_active, _ = promoted_payload_dir(
        service, home=reconcile._home(), copilot_home=reconcile._copilot_home()
    )
    leased_payload = reconcile.core_installed_payload_dir(service)
    expected_payload = update.get("payload_root")
    if (
        update.get("phase") == "runtime"
        and isinstance(expected_payload, str)
        and expected_payload
        and (promoted_active or not update.get("_staged"))
    ):
        if leased_payload is None or not reconcile._same_path(Path(expected_payload), leased_payload):
            log(
                f"    The runtime plan's payload_root ({expected_payload}) no longer matches "
                f"the leased payload ({leased_payload}); rebuild the plan."
            )
            return 3
    try:
        deadline = _installer_timeout(service, env, leased_payload)
    except (OSError, ValueError) as error:
        log(f"    {error}")
        return 1
    stream: _StreamArguments = (
        {"output_fd": output_fd} if output_fd is not None
        else {"log": lambda line: log(f"    {line}")}
    )
    if (
        update.get("phase") == "payload" and len(argv) == 4
        and argv[1] == "plugin" and argv[2] in ("install", "update")
    ):
        from . import update_acquisition

        def acquire(
            command: list[str], *, cwd: Path | None, env: dict[str, str], timeout: float,
            on_settled: Callable[[], None] | None = None,
        ) -> subprocess.CompletedProcess[str]:
            settlement: _SettlementArguments = {"on_settled": on_settled} if on_settled is not None else {}
            run = run_installer(
                command, cwd=cwd, env=env, deadline_s=timeout,
                require_tree_exit=True, **stream, **settlement,
            )
            if run.rc is None:
                log(f"    {run.status}")
                if run.status.startswith("timed out"):
                    timeout_error = (
                        update_acquisition._QuiescentPayloadTimeout
                        if update_acquisition._WINDOWS else subprocess.TimeoutExpired
                    )
                    raise timeout_error(command, timeout)
            return subprocess.CompletedProcess(
                command, run.rc if run.rc is not None else 1,
            )

        try:
            return update_acquisition._run_install(
                list(argv), argv[3], cwd=None, env=env, timeout=deadline, runner=acquire,
            ).returncode
        except subprocess.TimeoutExpired:
            return 124
    run = run_installer(argv, cwd=None, env=env, deadline_s=deadline, **stream)
    if run.rc is None:
        log(f"    {run.status}")
        return 124 if run.status.startswith("timed out") else 1
    return run.rc


def _matching_path(value: Any, expected: Path | None) -> bool:
    from .reconcile import _same_path

    if expected is None:
        return value is None
    return (
        isinstance(value, str) and bool(value)
        and Path(value).is_absolute() and _same_path(Path(value), expected)
    )


def publication_diagnostic(
    plugin: str, payload: Path, root: Path, *, context: Path | None,
) -> dict[str, Any] | None:
    """Check the addressed installation without changing its deployment policy."""
    from . import reconcile

    def denied(reason: str, message: str) -> dict[str, Any]:
        return {
            "service": plugin, "phase": "runtime", "reason": reason,
            "message": message,
        }

    policy = root / "runtime-deployment.json"
    try:
        policy.lstat()
    except FileNotFoundError:
        # Older standalone payloads need no new helper merely to retain their
        # existing behavior. A present policy always requires canonical proof.
        return None
    except OSError as error:
        return denied("deployment-policy-invalid", str(error))
    try:
        helper = reconcile._installation_context_helper(plugin, payload)
        if helper is None:
            raise ValueError(
                "The payload lacks installation-owned deployment-policy support; "
                "update the plugin adapter explicitly before publishing this runtime."
            )
        result = reconcile._run_installation_mode_helper(
            plugin, payload, helper, reconcile.runtime_dir(plugin),
            context=context, action="probe-plugin-publication",
        )
        if (
            result.get("schema") != reconcile._INSTALLATION_RESOLUTION_SCHEMA
            or result.get("version") != 1
            or result.get("marketplaceId") != reconcile.CORE_MARKETPLACE_ID
            or result.get("pluginId") != plugin
            or result.get("status") not in (
                ("ready", "deactivation-required") if context is not None else ("ready",)
            )
            or result.get("actualMode") != ("namespaced" if context else "legacy")
            or not _matching_path(result.get("runtimeRoot"), root)
            or not _matching_path(result.get("context"), context)
        ):
            raise ValueError("The deployment probe did not confirm the ready installation.")
        deployment = result.get("deployment")
        if not isinstance(deployment, dict) or not _matching_path(deployment.get("path"), policy):
            raise ValueError("The deployment probe returned an invalid policy location.")
        if deployment.get("allowPluginPublication") is True:
            if (
                deployment.get("state") not in {"missing", "valid"}
                or deployment.get("managed") is not False
                or deployment.get("reason") not in {
                    "deployment-default-standalone", "deployment-explicit-standalone",
                }
            ):
                raise ValueError("The deployment probe returned an invalid permission.")
            return None
        reason = deployment.get("reason")
        if reason not in {
            "deployment-managed", "deployment-policy-invalid",
            "deployment-policy-version-unsupported",
        }:
            raise ValueError("The deployment probe returned an invalid refusal.")
        message = " ".join(
            value for key in ("diagnostic", "recovery")
            if isinstance(value := deployment.get(key), str) and value
        )
        if not message:
            raise ValueError("The deployment probe omitted its recovery diagnostic.")
        return denied(reason, message)
    except (OSError, ValueError) as error:
        return denied("deployment-policy-unavailable", str(error))


def execution_diagnostic(
    update: dict[str, Any], *, staged: bool = False,
) -> dict[str, Any] | None:
    """Revalidate runtime steps, retaining the stager's own Worktrees discovery."""
    from . import reconcile

    if update.get("phase") != "runtime":
        return None
    plugin = str(update.get("service", ""))
    from .activation_preservation import PluginStateError
    from plugin_activation import activation_preservation_pending

    try:
        if activation_preservation_pending():
            return {
                "service": plugin, "phase": "runtime", "reason": "payload-custody-pending",
                "message": "Payload acquisition custody must recover before runtime deployment.",
            }
    except (OSError, PluginStateError) as error:
        return {
            "service": plugin, "phase": "runtime", "reason": "payload-custody-unavailable",
            "message": str(error),
        }
    try:
        if staged:
            if plugin != reconcile.SELF_PLUGIN:
                raise ValueError("Staged payload discovery is only supported for agent-worktrees.")
            from .update_stage import discover_plugin_dir

            payload, _layout = discover_plugin_dir()
        else:
            payload = reconcile.core_installed_payload_dir(plugin)
        if payload is None:
            raise ValueError("The owning plugin payload is no longer installed.")
        environment, root = reconcile.runtime_installer_environment(plugin, payload)
        # Do not let a plan prepared for another root or receipt borrow the
        # currently selected installation's permission.
        for field, actual in (("payload_root", payload), ("runtime_root", root)):
            expected = update.get(field)
            if expected is not None and (
                not isinstance(expected, str)
                or not reconcile._same_path(Path(expected), actual)
            ):
                raise ValueError(f"The runtime plan's {field} changed; rebuild the plan.")
        expected_context = update.get("environment", {}).get("COPILOT_EXTENSIONS_CONTEXT")
        if expected_context != environment.get("COPILOT_EXTENSIONS_CONTEXT"):
            raise ValueError("The runtime plan's installation context changed; rebuild the plan.")
        diagnostic = publication_diagnostic(
            plugin, payload, root,
            context=Path(expected_context) if expected_context else None,
        )
        if diagnostic is not None:
            return diagnostic
        from .reconcile_freshness import check_runtime_freshness

        return check_runtime_freshness(
            plugin, payload, root, expected=update.get("runtime_freshness"),
        )[1]
    except (OSError, ValueError) as error:
        return {
            "service": plugin, "phase": "runtime",
            "reason": "deployment-policy-unavailable", "message": str(error),
        }


HOOK_SHIM_FILES = (
    "resolve-runtime.ps1", "resolve-runtime.sh",
    "session-conduct.ps1", "session-conduct.sh",
    "session-machine.ps1", "session-machine.sh",
    "bootstrap-check.ps1", "bootstrap-check.sh",
    "project-hooks.ps1", "project-hooks.sh",
    "register-session.ps1", "register-session.sh",
    "deregister-session.ps1", "deregister-session.sh",
    "anchor-hygiene-check.ps1", "anchor-hygiene-check.sh",
    "provision-check.ps1", "provision-check.sh",
    "statelessness_guard.py", "guarded_anchor_map.py", "cross_repo_guard.py", "anchor_shell_parser.py", "anchor_registry.py", "anchor_write_guard.py",
    "pr_supersede_guard.py",
    "registry_root.py",
    "hook_client.py", "managed_session.py", "tool_call_forms.py", "managed-session.ps1", "managed-session.sh", "execution_platform.py", "managed_project_identity.py", "remote_identity.py", "hook_pre_policy.py", "hook_policy_process.py",
    "pre-tool-hook.ps1", "hook-read-policy.json", "versioned_runtime_native.ps1",
    "hook_resident_selection.py", "resident-handover.ps1", "resident-handover.sh",
)


def hook_shims_drifted(plugin_dir: Path, bin_dir: Path, *, files: tuple[str, ...]) -> bool:
    """True if any deployed ``bin/`` hook shim is missing or differs from the payload.

    The ``cmd_update`` quick-skip compares only the runtime *version*, but the
    ``bin/`` hook shims deploy independently of it. A payload can add a new shim
    (``resolve-runtime.ps1``, #1106) or rewrite one while the runtime devN
    version is unchanged, and a partial/interrupted deploy can bump the runtime
    slot without redeploying the shims -- so a version-match skip can leave the
    shims stale. That is the failure behind an empty Mux status bar: the
    sessionStart reseed shim early-exits on the retired ``.venv`` python and
    never re-asserts the status-updater. This check lets the
    skip branch re-deploy on shim drift, mirroring the LIVE Windows-Terminal
    carve-out already there.

    Compared by content (bytes). A shim absent from the payload is skipped (not
    every shim exists on every payload); a shim present in the payload but
    missing or differing in ``bin/`` is drift. Any unreadable file counts as
    drift (safer to redeploy than to skip). Returns ``False`` when either
    directory is absent (nothing to compare -> never force a redeploy).
    """
    scripts = plugin_dir / "scripts"
    if not scripts.is_dir() or not bin_dir.is_dir():
        return False
    for name in files:
        src = scripts / name
        if not src.exists():
            continue
        dst = bin_dir / name
        if not dst.exists():
            return True
        try:
            if src.read_bytes() != dst.read_bytes():
                return True
        except OSError:
            return True
    return False
