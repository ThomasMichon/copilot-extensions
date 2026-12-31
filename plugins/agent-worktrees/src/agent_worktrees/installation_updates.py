"""Read-only installation facts and one-plugin updates under existing custody."""

from __future__ import annotations

import dataclasses
import contextlib
import json
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from . import config, output, reconcile, update_acquisition, update_events, update_options, update_runtime, update_runtime_plan

TARGET_CONTRACT = 1


def _target_manifest(payload: Path | None) -> dict[str, Any]:
    if payload is None:
        raise ValueError("Plugin payload is unavailable")
    manifest = json.loads((payload / "plugin.json").read_text("utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("Plugin manifest must be an object")
    return manifest


def _target_scope(payload: Path | None, *, manifest: dict[str, Any] | None = None) -> str:
    manifest = _target_manifest(payload) if manifest is None else manifest
    scope = manifest.get("runtimeScope", "none")
    if not isinstance(scope, str) or scope not in reconcile.VALID_SCOPES:
        raise ValueError("Invalid runtimeScope; repair the selected payload")
    return scope


def isolated_engine_step(step: update_runtime_plan.RuntimeUpdateStep) -> update_runtime_plan.RuntimeUpdateStep:
    from .update_runtime_application import PreparedApplication

    if step.source is not None and isinstance(step.source.application, PreparedApplication):
        return dataclasses.replace(step, environment={
            **step.environment, "AGENT_WORKTREES_TARGETED_UPDATE": "1",
        })
    # The actual execution source may be a separately prepared payload.
    for platform, extension in (("posix", "sh"), ("windows", "ps1")):
        if step.source is not None and step.source.install_source is not None:
            from .update_runtime_source import source_install_entry

            entry = source_install_entry(step.artifact, platform)
            if entry is None:
                raise ValueError("Prepared engine has no native installation-source capability")
            script = step.artifact / entry["script"]
        else:
            script = step.artifact / "scripts" / f"install.{extension}"
        if not script.is_file() or "AGENT_WORKTREES_TARGETED_UPDATE" not in script.read_text("utf-8"):
            raise ValueError("Installed engine installer lacks targeted-update support; update the suite first")
    return dataclasses.replace(step, environment={
        **step.environment, "AGENT_WORKTREES_TARGETED_UPDATE": "1",
    })


def _effective_payload(name: str, *, repo_dir: Path | None = None) -> Path | None:
    from ._promoted_payload import effective_core_payload_dir

    return effective_core_payload_dir(name, repo_dir=repo_dir)


def target_plan(
    name: str, target: update_runtime._RegisteredPluginTarget, *, check_footprint: bool = True,
) -> update_runtime_plan.RuntimeUpdateStep:
    payload = _effective_payload(name, repo_dir=target.context)
    if payload is not None:
        _target_scope(payload)
    platform: str = vars(config)["detect_platform"]()
    if name == reconcile.SELF_PLUGIN:
        if payload is None:
            raise ValueError("Engine payload is missing; use the explicit setup/repair flow")
        step = update_runtime_plan.plan_engine(
            payload, platform, force=False, check_footprint=check_footprint,
        )
        return isolated_engine_step(step)
    engine = _effective_payload(reconcile.SELF_PLUGIN, repo_dir=target.context)
    if engine is not None and name in update_options._module_dirs(engine) and _target_scope(payload) != "none":
        if payload is None:
            raise ValueError("Plugin payload is unavailable")
        step = update_runtime_plan.plan_module(
            name, payload, platform, force=False, gate_context=target.context,
            repository_contexts=target.planning_contexts(name) if name in {"agent-vault", "agent-ssh"} else (),
            check_footprint=check_footprint,
        )
        return dataclasses.replace(step, fallback_argv=())
    return update_runtime_plan.plan_registered(
        name, platform, force=False, gate_context=target.context,
        repository_contexts=target.planning_contexts(name) if name in {"agent-vault", "agent-ssh"} else (),
        check_footprint=check_footprint,
    )


def _installed_application_inventory(
    name: str, fallback_payload: Path | None = None,
) -> tuple[str, str] | None:
    """Return ``(selected_version, runtime_scope)`` from an installed app-footprint slot, if any."""
    import os
    from .update_runtime_application import selected_version

    if os.environ.get("COPILOT_EXTENSIONS_CONTEXT") or reconcile.install_footprint() != "new":
        return None
    app_root = reconcile._home() / ".copilot-extensions" / "apps" / name
    try:
        version = selected_version(app_root, name)
    except (OSError, ValueError):
        return None
    if not version:
        return None
    decl_path = app_root / "versions" / version / "application.json"
    try:
        decl = json.loads(decl_path.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(decl, dict):
        return None
    scope = decl.get("runtime_scope")
    if isinstance(scope, str) and scope in ("universal", "machine-gated"):
        return version, scope
    if fallback_payload is not None:
        try:
            fallback_scope = _target_scope(fallback_payload)
        except (OSError, ValueError):
            fallback_scope = None
        if fallback_scope in ("universal", "machine-gated"):
            return version, fallback_scope
    return None


def _self_repo_context(
    targets: Mapping[str, update_runtime._RegisteredPluginTarget],
) -> Path | None:
    inv_ctx = update_runtime._invocation_update_context()
    if inv_ctx is not None and _effective_payload(reconcile.SELF_PLUGIN, repo_dir=inv_ctx) is not None:
        return inv_ctx
    self_target = targets.get(reconcile.SELF_PLUGIN)
    if self_target is not None and self_target.context is not None:
        if _effective_payload(reconcile.SELF_PLUGIN, repo_dir=self_target.context) is not None:
            return self_target.context
    for candidate in targets.values():
        if candidate.context is not None and _effective_payload(reconcile.SELF_PLUGIN, repo_dir=candidate.context) is not None:
            return candidate.context
    return inv_ctx


def _target(
    name: str, targets: Mapping[str, update_runtime._RegisteredPluginTarget],
) -> update_runtime._RegisteredPluginTarget | None:
    if name == reconcile.SELF_PLUGIN:
        self_ctx = _self_repo_context(targets)
        if _effective_payload(name, repo_dir=self_ctx) is not None or _installed_application_inventory(name) is not None:
            return update_runtime._RegisteredPluginTarget(
                self_ctx, update_runtime._PluginActivation.ACTIVE,
            )
    target = targets.get(name)
    payload = _effective_payload(name, repo_dir=target.context if target is not None else None)
    if (
        target is None
        and reconcile.core_installed_payload_dir(name) is not None
        and payload is not None
        and _target_scope(payload) == "none"
    ):
        return update_runtime._RegisteredPluginTarget(None, update_runtime._PluginActivation.INACTIVE)
    return target


def _can_update_payload(step: update_runtime_plan.RuntimeUpdateStep) -> bool:
    return not step.blocked and (
        step.eligible or step.status in ("payload-only", update_runtime_plan.CONFIGURATION_EMPTY_SKIP)
    )


def inventory() -> dict[str, Any]:
    from ._promoted_payload import promoted_marketplace_scope

    with promoted_marketplace_scope(
        home=reconcile._home(),
        copilot_home=reconcile._copilot_home(),
        repo_dir=None,
    ):
        return _inventory_scoped()


def _populate_installed_app_profile(
    name: str, app_ver: str, payload: Path | None, application_profiles: dict[str, dict[str, Any]],
) -> None:
    import os

    has_provider = payload is not None and (
        (payload / "runtime-source-target.json").exists()
        or (payload / "runtime-source-target.json").is_symlink()
    )
    if has_provider and payload is not None:
        from .update_runtime_target import application_profile

        try:
            environment, root = reconcile.runtime_installer_environment(name, payload)
            profile = application_profile(name, payload, root, environment)
            if profile is not None:
                application_profiles[name] = {"selection": profile}
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            application_profiles[name] = {"error": str(error)}
        return
    if name != "agent-containers":
        return
    from .update_runtime_target import installed_application_profile

    app_root = reconcile._home() / ".copilot-extensions" / "apps" / name
    try:
        profile = installed_application_profile(
            name, app_root, app_root / "versions" / app_ver, os.environ,
        )
        if profile is not None:
            application_profiles[name] = {"selection": profile}
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        application_profiles[name] = {"error": str(error)}


def _is_new_application_footprint() -> bool:
    import os

    return not os.environ.get("COPILOT_EXTENSIONS_CONTEXT") and reconcile.install_footprint() == "new"


def _inventory_scoped() -> dict[str, Any]:
    from .project_update_controller import delegation_capability
    from .update_driver_cli import (
        PROMOTED_FOOTPRINT_REQUEST_CONTEXT,
        TOOLCHAIN_REQUEST_CONTEXT,
        automatic_update_capabilities,
    )
    from .update_runtime_source import SOURCES_CONTRACT, SOURCES_SCHEMA
    from .update_runtime_target import TARGET_CONTRACT, TARGET_SCHEMA

    targets = update_runtime._registered_plugin_targets()
    names = set(targets) | {name for name, _ in reconcile.discover_core_payload_dirs()}
    names.add(reconcile.SELF_PLUGIN)
    rows: list[dict[str, Any]] = []
    application_profiles: dict[str, dict[str, Any]] = {}
    for name in sorted(names):
        target = targets.get(name)
        repo_ctx = (
            _self_repo_context(targets)
            if name == reconcile.SELF_PLUGIN
            else (target.context if target is not None else None)
        )
        payload = _effective_payload(name, repo_dir=repo_ctx)
        row: dict[str, Any] = {
            "id": name, "title": name, "enabled": target.activation.value if target else "unknown",
            "installed": payload is not None, "payload": "missing", "selected": "unknown",
            "running": "unknown", "source": f"{name}@{reconcile.MARKETPLACE}",
            "kind": "unknown", "updatable": False, "limitation": "",
        }
        app_info = _installed_application_inventory(name, fallback_payload=payload)
        if app_info is not None:
            app_ver, app_scope = app_info
            row.update(
                installed=True, payload=app_ver, selected=app_ver, kind=app_scope,
                running=reconcile.runtime_running_version(
                    name, root=reconcile._home() / ".copilot-extensions" / "apps" / name,
                ) or "unknown / not observed",
                source=f"{name}@{reconcile.MARKETPLACE}; application-footprint",
            )
            selected_target = _target(name, targets)
            if selected_target is not None and selected_target.required:
                row["updatable"] = True
                _populate_installed_app_profile(name, app_ver, payload, application_profiles)
            else:
                row["limitation"] = "Not enabled; enable through configuration before updating its runtime"
        elif payload is None:
            row["limitation"] = "Payload missing; use setup/enablement before updating"
        else:
            row["payload"] = "unknown"
            try:
                manifest = _target_manifest(payload)
                version = manifest.get("version")
                row["payload"] = version if isinstance(version, str) and version else "unknown"
                scope = _target_scope(payload, manifest=manifest)
                row["kind"] = scope
                if scope == "none":
                    row.update(selected="not applicable", running="not applicable")
                else:
                    resolved = reconcile.resolve_runtime_installation(name, payload)
                    from .update_runtime_application import selected_version

                    try:
                        application = selected_version(resolved.runtime_root, name)
                    except (OSError, ValueError):
                        application = "unknown / invalid application selection"
                    row["selected"] = application or (
                        reconcile.runtime_deployed_version(name, root=resolved.runtime_root) or "missing"
                    )
                    row["running"] = reconcile.runtime_running_version(name, root=resolved.runtime_root) or "unknown / not observed"
                    row["source"] += f"; {resolved.actual_mode}: {resolved.reason}"
                selected_target = _target(name, targets)
                if selected_target is None or (not selected_target.required and scope != "none"):
                    raise ValueError("Not enabled; enable through configuration before updating its runtime")
                # On the new application footprint, prepared applications replace legacy
                # plugin scripts/install.{sh,ps1}, so a guidance-only local checkout with
                # an installable scope is updatable without legacy installer files.
                if scope != "none" and _is_new_application_footprint():
                    row["updatable"] = True
                else:
                    # Inventory reports support, not runtime readiness. Updates
                    # revalidate the selected footprint before and after acquisition.
                    plan = target_plan(name, selected_target, check_footprint=False)
                    if not _can_update_payload(plan):
                        raise ValueError(plan.status)
                    row["updatable"] = True
                if scope != "none" and (
                    name == "agent-containers"
                    or (payload / "runtime-source-target.json").exists()
                    or (payload / "runtime-source-target.json").is_symlink()
                ):
                    from .update_runtime_target import application_profile

                    try:
                        environment, root = reconcile.runtime_installer_environment(name, payload)
                        profile = application_profile(name, payload, root, environment)
                        if profile is not None:
                            application_profiles[name] = {"selection": profile}
                    except (OSError, ValueError, subprocess.SubprocessError) as error:
                        application_profiles[name] = {"error": str(error)}
            except (OSError, ValueError) as error:
                row["limitation"] = str(error)
        rows.append(row)
    return {
        "contract": TARGET_CONTRACT, "entries": rows,
        "execution_source": str(config.install_dir().resolve()),
        "toolchain_request_context": dict(TOOLCHAIN_REQUEST_CONTEXT),
        "promoted_footprint_request_context": dict(PROMOTED_FOOTPRINT_REQUEST_CONTEXT),
        "automatic_update_capabilities": automatic_update_capabilities(),
        "project_controller_delegation": cast(Any, delegation_capability)(),
        "runtime_sources": {
            "schema": SOURCES_SCHEMA, "version": SOURCES_CONTRACT,
            "prepared_install_source": 1,
            "application_footprint_targeting": 1,
            "target_contract": {"schema": TARGET_SCHEMA, "version": TARGET_CONTRACT},
            "application_profiles": application_profiles,
        },
    }


def print_inventory() -> int:
    from plugin_resolve import PromotedOverrideError

    try:
        with contextlib.redirect_stdout(sys.stderr):
            result = inventory()
        print(json.dumps(result))
        return 0
    except (OSError, ValueError, PromotedOverrideError) as error:
        output.err(f"Installation inventory: {error}")
        return 1


def update_target(name: str) -> int:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", name):
        output.err("Invalid plugin target")
        return 1
    from plugin_resolve import PromotedOverrideError
    from . import promoted_footprint_overlay
    from ._promoted_payload import effective_repo_context, promoted_marketplace_scope

    try:
        with promoted_marketplace_scope(
            home=reconcile._home(),
            copilot_home=reconcile._copilot_home(),
            repo_dir=effective_repo_context(),
        ):
            targets = update_runtime._registered_plugin_targets()
            target = _target(name, targets)
            if target is None:
                raise ValueError(f"{name}: not enabled or not registered; use setup/enablement")
            with promoted_footprint_overlay.promoted_acquisition_contexts(
                [target.context],
                fallback_resolver=update_runtime._project_update_context,
            ) as effective_contexts:
                acq_cwd = effective_contexts.get(target.context, target.context)
                payload = _effective_payload(name, repo_dir=target.context)
                if not target.required and (
                    payload is None or _target_scope(payload) != "none"
                ):
                    raise ValueError(f"{name}: not enabled or not registered; use setup/enablement")
                if payload is None:
                    raise ValueError(f"{name}: payload absent; use setup, not an implicit installation")
                before = target_plan(name, target)
                if not _can_update_payload(before):
                    raise ValueError(before.status)
                if not cast(Any, update_runtime._refresh_marketplace)(reconcile.MARKETPLACE, cwd=acq_cwd):
                    from . import failure_telemetry
                    failure_telemetry.note_failure_reason("marketplace_fetch_failed")
                    raise ValueError("Selected marketplace refresh failed; resolve its reported source/authentication failure and retry")
                status = (
                    update_acquisition.acquire(
                        name, reconcile.MARKETPLACE, reconcile.resolve_copilot() or "copilot",
                        cwd=acq_cwd, engine=True,
                    )
                    if name == reconcile.SELF_PLUGIN else
                    cast(Any, update_runtime._update_one_plugin_payload)(name, reconcile.MARKETPLACE, cwd=acq_cwd)
                )
                update_events.record("payload_refresh", f"{name}@{reconcile.MARKETPLACE}", status)
                if not status.startswith("OK"):
                    return 1
                acquired = _effective_payload(name, repo_dir=target.context)
                if acquired is None:
                    raise ValueError("Acquired payload is unavailable; inspect acquisition and retry")
                if not target.required and _target_scope(acquired) != "none":
                    raise ValueError("Acquired release now requires a runtime; enable through configuration before updating its runtime")
                step = target_plan(name, target)
                if not _can_update_payload(step):
                    raise ValueError(step.status)
                if name == reconcile.SELF_PLUGIN and not step.status:
                    return update_runtime._run_engine_installer(
                        list(step.argv), step.payload, step.deadline_s, step.environment,
                        runtime_root=step.runtime_root, target_version=step.target_version,
                    )
                status = update_runtime._execute_runtime_step(step)
                ok = status.startswith(("OK", "SKIPPED")) or status == "payload-only"
                update_events.record(step.phase, name, status, changed=status.startswith("OK"))
                (output.ok if ok else output.err)(f"{name}: {status}")
                return 0 if ok else 1
    except (OSError, ValueError, PromotedOverrideError) as error:
        output.err(f"Targeted update blocked: {error}")
        update_events.record("runtime_preflight", name, f"blocked: {error}")
        return 1
