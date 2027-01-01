"""Collect combined runtime installer commands without executing them.

This is the explicit update path, not the pull-free session-launch planner or
a prepare/activate adapter. Installer ownership and execution stay unchanged.
Bridge's installer also reconciles serving state when completed content is
current; the outer updater must not bypass that phase.
Other current-version skips require a selected completed runtime and interpreter.
"""

from __future__ import annotations

import dataclasses
import functools
import json
import os
import shutil
import socket
import subprocess
import sys
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from . import reconcile
from .excluded_runtime_units import ExcludedUnitAssessment, plan_excluded_runtime_step as _plan_machine_excluded_step
from .update_gate import MachineDetectionError
from .update_runtime_application import plan_step as _application_step

if TYPE_CHECKING:
    from .update_runtime import _RegisteredPluginTarget
    from .update_runtime_source import PreparedRuntimeSource
    from .update_runtime_target import SourceRuntimeTarget

# The Index role resolver nests a Worktrees `state-root --configuration` owner
# read bounded at 20 seconds; the outer bound must leave room for that read
# plus interpreter startup, or a loaded host fails the whole update preflight.
INDEX_ROLE_RESOLVER_TIMEOUT_S = 60
CONFIGURATION_EMPTY_SKIP = "SKIPPED (configuration-empty)"


def _seam(owner: str, name: str) -> Any:
    """Resolve a planning seam at call time so patches on its owner apply."""
    # Import only the owner: contract checkers load this module under a
    # synthetic package that provides update_runtime but not update_cli.
    if owner == "update_cli":
        from . import update_cli

        return vars(update_cli)[name]
    from . import update_runtime

    return vars(update_runtime)[name]


def _machine_gate_blocks(name: str, scope: str, context: Path | None) -> bool:
    return bool(_seam("update_runtime", "_machine_gate_blocks")(name, scope, context))


def _installer_timeout(owner: str, name: str, environment: Mapping[str, str], plugin_dir: Path) -> int:
    return int(_seam(owner, "_installer_timeout")(name, environment, plugin_dir))


def _installer_deadline_status(owner: str, error: Exception) -> str:
    return str(_seam(owner, "installer_deadline_status")(error))


@dataclasses.dataclass(frozen=True)
class RuntimeUpdateStep:
    name: str
    phase: str
    payload: Path
    status: str = ""
    required: bool = True
    eligible: bool = False
    environment: Mapping[str, str] = dataclasses.field(default_factory=dict)
    runtime_root: Path | None = None
    target_version: str | None = None
    argv: tuple[str, ...] = ()
    fallback_argv: tuple[str, ...] = ()
    deadline_s: int = 0
    source: PreparedRuntimeSource | None = None
    source_target: SourceRuntimeTarget | None = None
    project_root: Path | None = None
    repository_contexts: tuple[Path, ...] | None = None
    profile_owner: Path | None = None
    retire_units: tuple[str, ...] = ()
    retirement_assessments: tuple[ExcludedUnitAssessment, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "environment", MappingProxyType(dict(self.environment)))

    @property
    def blocked(self) -> bool:
        return bool(self.status) and not (
            self.status.startswith("SKIPPED") or self.status == "payload-only"
        )

    @property
    def artifact(self) -> Path:
        return self.source.payload if self.source is not None else self.payload


def _index_repository(
    payload: Path, project: Path | None, contexts: tuple[Path, ...],
    environment: Mapping[str, str],
) -> Path | None:
    if environment.get("AGENT_INDEX_REPO"):
        return project
    candidates = tuple(dict.fromkeys(
        path.resolve() for path in (*contexts, *((project,) if project is not None else ()))
    ))
    if len(candidates) < 2:
        return candidates[0] if candidates else None
    from . import _preflight_inprocess

    resolver = payload / "scripts" / "resolve-activation-role.py"
    if not resolver.is_file():
        raise ValueError("Index repository-role resolver is unavailable")
    configured = None
    host = None
    machine = environment.get("AGENT_INDEX_MACHINE") or socket.gethostname().split(".")[0]
    for candidate in candidates:
        returncode, stdout = _preflight_inprocess.run_preflight_script(
            resolver,
            ["--repo", str(candidate), "--machine", machine],
            cwd=payload,
            environment=environment,
            timeout_s=INDEX_ROLE_RESOLVER_TIMEOUT_S,
        )
        role = stdout.strip()
        if returncode or role not in {"host", "client", "unconfigured"}:
            raise ValueError("Index repository-role resolution failed")
        if role == "host" and host is None:
            host = candidate
        if role != "unconfigured" and configured is None:
            configured = candidate
    return host or configured or project


def _vault_inactive(payload: Path, project: Path, environment: Mapping[str, str]) -> bool:
    from . import _preflight_inprocess
    from .installation_probe import strict_json_object

    if not project.is_dir():
        raise ValueError("Vault activation project is unavailable")
    reader = payload / "scripts" / "runtime-activation.py"
    if not reader.is_file():
        raise ValueError("Vault activation evidence is unavailable")
    returncode, stdout = _preflight_inprocess.run_preflight_script(
        reader,
        ["--cwd", str(project), "--invocation-cwd", str(payload)],
        cwd=payload,
        environment=environment,
        timeout_s=60.0,
    )
    try:
        evidence = json.loads(stdout, object_pairs_hook=strict_json_object)
    except ValueError as error:
        raise ValueError("Vault activation evidence is unavailable") from error
    if (isinstance(evidence, dict) and evidence.get("schema") == "copilot-extensions.module-readiness"
            and type(evidence.get("version")) is int and evidence["version"] == 1
            and evidence.get("module") == "agent-vault/runtime"):
        if (returncode, evidence.get("state")) == (2, "configuration-empty"):
            return True
        if (returncode, evidence.get("state")) == (0, "configured"):
            return False
    raise ValueError("Vault activation could not be verified")


def _multi_repository(name: str, contexts: tuple[Path, ...]) -> bool:
    return name in {"agent-index", "agent-vault"} and len(contexts) > 1


def _prepared_application(source: PreparedRuntimeSource | None) -> Any | None:
    if source is None or source.application is None or os.environ.get("COPILOT_EXTENSIONS_CONTEXT"):
        return None
    footprint_fn = getattr(reconcile, "install_footprint", None)
    if callable(footprint_fn) and footprint_fn() != "new":
        return None
    try:
        from .update_runtime_application import PreparedApplication
    except ImportError:
        return source.application if hasattr(source.application, "resolved_runtime_scope") else None
    return source.application if isinstance(source.application, PreparedApplication) else None


def _source_runtime_scope(source: PreparedRuntimeSource, fallback_payload: Path | None = None) -> str | None:
    app = _prepared_application(source)
    if app is not None:
        resolved = app.resolved_runtime_scope(fallback_payload)
        return resolved if isinstance(resolved, str) else None
    return reconcile.manifest_runtime_scope(source.payload)


def _resolve_activation_payload(primary: Path, fallback: Path | None, script_name: str, *, allow_fallback: bool) -> Path:
    try:
        from .update_runtime_application import activation_helper_payload
        return activation_helper_payload(primary, fallback, script_name, allow_fallback=allow_fallback)
    except ImportError:
        return primary


def _select_inputs(
    step: RuntimeUpdateStep, source: PreparedRuntimeSource | None,
    project: Path | None = None,
    *, repository_contexts: tuple[Path, ...] = (), platform_name: str | None = None,
) -> RuntimeUpdateStep:
    step = dataclasses.replace(step, repository_contexts=repository_contexts)
    try:
        app = _prepared_application(source)
        is_app_managed = getattr(reconcile, "is_application_footprint_managed", None)
        scope_fallback = step.payload
        owner_payload = (
            app.payload
            if app is not None and callable(is_app_managed) and bool(is_app_managed(step.name, reconcile._home()))
            else step.payload
        )
        if owner_payload != step.payload:
            step = dataclasses.replace(step, payload=owner_payload)
        environment, root = reconcile.runtime_installer_environment(step.name, owner_payload)
        environment = dict(environment)
        source_target = None
        if source is not None:
            from .update_runtime_source import PIN_ENV
            from .update_runtime_target import TARGET_ENV, plan_target

            environment.pop(PIN_ENV, None)
            environment.pop(TARGET_ENV, None)
            scope = _source_runtime_scope(source, scope_fallback)
            if scope not in {"universal", "machine-gated"}:
                raise ValueError("Prepared payload does not declare an installable runtime scope")
            if step.name == "agent-index":
                source.validate(step.name, owner_payload, environment)
                index_payload = _resolve_activation_payload(source.payload, scope_fallback, "resolve-activation-role.py", allow_fallback=app is not None)
                project = _index_repository(index_payload, project, repository_contexts, environment)
                if project is not None and not environment.get("AGENT_INDEX_REPO"):
                    environment["AGENT_INDEX_REPO"] = str(project.resolve())
            try:
                per_repo_gate = step.name == "agent-vault" and len(repository_contexts) > 1
                if not per_repo_gate and _machine_gate_blocks(step.name, scope, project):
                    return _plan_machine_excluded_step(step, platform_name, source=source)
            except MachineDetectionError as error:
                return dataclasses.replace(step, status=f"machine detection failed: {error}")
            if step.name != "agent-index":
                source.validate(step.name, owner_payload, environment)
                project = (project or Path.cwd()).resolve()
        elif step.name == "agent-index":
            project = _index_repository(step.payload, project, repository_contexts, environment)
        install_project = (project or Path.cwd()).resolve()
        if step.name == "agent-vault":
            payload = source.payload if source else step.payload
            vault_payload = _resolve_activation_payload(payload, scope_fallback, "runtime-activation.py", allow_fallback=app is not None)
            candidates = tuple(dict.fromkeys(p.resolve() for p in repository_contexts or (install_project,)))
            if _multi_repository(step.name, repository_contexts):
                if source is not None and _prepared_application(source) is not None:
                    app_scope = _source_runtime_scope(source, scope_fallback)
                    scopes = {app_scope} if app_scope is not None else set()
                else:
                    raw_scopes = {
                        _source_runtime_scope(source, step.payload) if source is not None else reconcile.manifest_runtime_scope(payload),
                        reconcile.manifest_runtime_scope(step.payload),
                    }
                    scopes = {s for s in raw_scopes if s is not None}
            else:
                scopes = set()
            selected = None
            allowed = False
            for candidate in candidates:
                if any(_machine_gate_blocks(step.name, s, candidate) for s in scopes if s is not None):
                    continue
                allowed = True
                environment["COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT"] = str(candidate)
                if not _vault_inactive(vault_payload, candidate, environment) and selected is None:
                    selected = candidate
            if not allowed:
                return _plan_machine_excluded_step(step, platform_name, source=source)
            if selected is None:
                return dataclasses.replace(step, status=CONFIGURATION_EMPTY_SKIP, eligible=False, source=source)
            project = install_project = selected
        environment["COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT"] = str(install_project)
        if source is not None:
            if source.application is not None:
                source.application.validate(owner_payload, root, environment, profile_owner=scope_fallback)
            else:
                source.installer_arguments("windows" if sys.platform == "win32" else "posix")
                source_target = (
                    plan_target(source, step.name, step.payload, root, environment)
                    if source.install_source is None else None
                )
                if source_target is not None:
                    environment[TARGET_ENV] = source_target.document
            environment.update({
                PIN_ENV: source.identity,
                "COPILOT_PLUGIN_STAGED_FROM": str(step.payload.resolve()),
            })
        if step.name == "agent-index" and project is not None and not environment.get("AGENT_INDEX_REPO"):
            environment["AGENT_INDEX_REPO"] = str(project.resolve())
        return dataclasses.replace(
            step, source=source, environment=environment, runtime_root=root,
            source_target=source_target,
            target_version=(
                source.application.version if source and source.application else
                source_target.version if source_target else
                source.version if source else reconcile.payload_version(step.payload)
            ),
            project_root=project,
            profile_owner=scope_fallback,
        )
    except MachineDetectionError as error:
        return dataclasses.replace(step, status=f"machine detection failed: {error}")
    except (OSError, ValueError, SyntaxError, subprocess.SubprocessError) as error:
        label = "installation inputs invalid" if source else "installation context invalid"
        return dataclasses.replace(step, status=f"{label}: {error}")


def _deployed_version(step: RuntimeUpdateStep) -> str | None:
    if step.source is not None:
        assert step.runtime_root is not None
        return step.source.deployed_version(
            step.runtime_root, step.payload, target=step.source_target,
        )
    return reconcile.runtime_deployed_version(step.name, root=step.runtime_root)


def _active_promoted_commit(name: str, payload: Path) -> str:
    try:
        from ._promoted_payload import active_promoted_commit
    except ImportError:
        return ""
    return active_promoted_commit(name, payload)


def _apply_promoted_command_binding(step: RuntimeUpdateStep) -> RuntimeUpdateStep:
    """Stage source-qualified inputs and wrap promoted legacy installers to preserve command ownership."""
    if (
        step.source is not None
        or step.status
        or not step.argv
        or step.runtime_root is None
        or step.environment.get("COPILOT_EXTENSIONS_CONTEXT") is not None
    ):
        return step
    try:
        from ._promoted_payload import incumbent_legacy_owner, stage_promoted_source_payload
    except ImportError:
        return step
    environment = dict(step.environment)
    argv = step.argv
    fallback_argv = step.fallback_argv
    artifact = step.artifact
    source_target = step.source_target
    try:
        staged_pair = stage_promoted_source_payload(step.name, step.payload)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return dataclasses.replace(step, status=str(error), argv=(), fallback_argv=())
    if staged_pair is not None:
        staged_dir, source_pin = staged_pair
        from .update_runtime_source import PreparedRuntimeSource
        from .update_runtime_target import TARGET_ENV, plan_target

        try:
            staged_source = PreparedRuntimeSource(payload=staged_dir, identity=source_pin)
            source_target = plan_target(
                staged_source, step.name, step.payload, step.runtime_root, environment,
            )
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return dataclasses.replace(step, status=str(error), argv=(), fallback_argv=())
        if source_target is not None:
            environment[TARGET_ENV] = source_target.document
        raw_src = str(step.payload)
        posix_src = step.payload.as_posix()
        raw_dst = str(staged_dir)
        posix_dst = staged_dir.as_posix()

        def _retarget(items: tuple[str, ...]) -> tuple[str, ...]:
            out: list[str] = []
            for item in items:
                if item.startswith(raw_src):
                    out.append(raw_dst + item[len(raw_src):])
                elif item.startswith(posix_src):
                    out.append(posix_dst + item[len(posix_src):])
                else:
                    out.append(item)
            return tuple(out)

        argv = _retarget(argv)
        fallback_argv = _retarget(fallback_argv) if fallback_argv else ()
        artifact = staged_dir
        environment["COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN"] = source_pin
    incumbent = incumbent_legacy_owner(step.name, step.payload, step.runtime_root)
    if (
        incumbent is None
        and staged_pair is not None
        and (artifact / "scripts" / "command_binding.py").is_file()
    ):
        incumbent = step.payload
    if incumbent is not None:
        project_root = step.project_root or Path.cwd()

        def _wrap(raw: tuple[str, ...]) -> tuple[str, ...]:
            import os

            exe = shutil.which(raw[0])
            if exe is None:
                raise ValueError(f"Runtime installer executable not found: {raw[0]}")
            return (
                sys.executable, "-I", "-B",
                str(artifact / "scripts" / "command_binding.py"),
                "--payload-root", str(artifact),
                "--source-payload-root", str(incumbent),
                "--plugin-id", step.name,
                "--legacy-root", str(step.runtime_root),
                "--project-root", str(project_root),
                "--run-lifecycle", "--managed-deployment",
                "--", os.path.abspath(exe), *raw[1:],
            )

        try:
            argv = _wrap(argv)
            fallback_argv = _wrap(fallback_argv) if fallback_argv else ()
        except ValueError as error:
            return dataclasses.replace(step, status=str(error), argv=(), fallback_argv=())
        environment["COPILOT_PLUGIN_STAGED_FROM"] = str(incumbent.resolve())
    if (
        argv == step.argv
        and fallback_argv == step.fallback_argv
        and artifact == step.artifact
        and source_target == step.source_target
        and environment == step.environment
    ):
        return step
    return dataclasses.replace(
        step,
        argv=argv,
        fallback_argv=fallback_argv,
        payload=artifact,
        source_target=source_target,
        environment=environment,
    )


def _runtime_footprint_current(step: RuntimeUpdateStep) -> bool:
    """A manifest alone cannot certify an absent or incomplete selected runtime."""
    if step.runtime_root is None:
        return False
    if step.source is not None and step.source.application is not None:
        return _deployed_version(step) == step.target_version
    from . import _preflight_inprocess

    promoted_commit = "" if step.source is not None else _active_promoted_commit(step.name, step.payload)
    return _preflight_inprocess.runtime_footprint_current(
        scripts_dir=step.payload / "scripts",
        payload=step.artifact,
        root=step.runtime_root,
        package=step.target_version or "",
        plugin=step.name,
        prepared=step.source is not None,
        promoted_commit=promoted_commit,
        environment=step.environment,
    )


def _promoted_scope(repo_dir: Path | None, *, inherit_repo: bool = False) -> Any:
    import contextlib

    try:
        from ._promoted_payload import promoted_marketplace_scope
    except ImportError:
        return contextlib.nullcontext()
    return promoted_marketplace_scope(
        home=reconcile._home(),
        copilot_home=reconcile._copilot_home(),
        repo_dir=repo_dir,
        inherit_repo=inherit_repo,
    )


def _namespaced_cell_active(name: str) -> bool:
    try:
        from ._promoted_payload import namespaced_cell_active
    except ImportError:
        return False
    return namespaced_cell_active(name)


def _local_checkout_plugin_dir(name: str, context: Path | None) -> Path | None:
    """Resolve a plugin from the checkout's configured local directory marketplace catalog."""
    if context is None:
        return None
    from ._promoted_payload import local_checkout_plugin_dir

    return local_checkout_plugin_dir(name, context)


def _resolve_non_override_payload_dir(name: str, context: Path | None) -> tuple[bool, Path | None]:
    try:
        from ._promoted_payload import resolve_non_override_payload_dir
        return resolve_non_override_payload_dir(name, context)
    except ImportError:
        return False, reconcile.core_installed_payload_dir(name)


def _live_directory_lookup(name: str, context: Path | None) -> tuple[str, Path | None]:
    try:
        from ._promoted_payload import lookup_live_directory_plugin
        return lookup_live_directory_plugin(name, context)
    except ImportError:
        return "inactive", None


def plan_registered(
    name: str, platform_name: str, *, force: bool, gate_context: Path | None = None,
    source: PreparedRuntimeSource | None = None,
    repository_contexts: tuple[Path, ...] | None = (),
    check_footprint: bool = True,
) -> RuntimeUpdateStep:
    with _promoted_scope(gate_context) as active_override:
        if active_override is not None and not _namespaced_cell_active(name):
            pdir = active_override.plugin_dir(name)
        else:
            removed, pdir = _resolve_non_override_payload_dir(name, gate_context)
            if removed and _prepared_application(source) is None:
                return RuntimeUpdateStep(
                    name, "runtime_reconcile", Path(),
                    status="SKIPPED (not in live marketplace)", required=False,
                )
        return _plan_registered_scoped(
            name, platform_name, force=force, gate_context=gate_context, source=source,
            repository_contexts=repository_contexts, check_footprint=check_footprint, pdir=pdir,
        )


def _plan_registered_scoped(
    name: str, platform_name: str, *, force: bool, gate_context: Path | None = None,
    source: PreparedRuntimeSource | None = None,
    repository_contexts: tuple[Path, ...] | None = (),
    check_footprint: bool = True,
    pdir: Path | None = None,
) -> RuntimeUpdateStep:
    step = RuntimeUpdateStep(name, "runtime_reconcile", pdir or Path())
    if repository_contexts is None:
        detail = "SSH" if name == "agent-ssh" else "Vault"
        return dataclasses.replace(step, status=f"{detail} repository discovery incomplete")
    app = _prepared_application(source)
    if pdir is None and app is not None:
        pdir = app.payload
        step = dataclasses.replace(step, payload=pdir)
    if pdir is None:
        return dataclasses.replace(step, status="payload not installed")
    scope = (
        _source_runtime_scope(source, pdir) or "none"
        if source is not None and app is not None
        else reconcile.manifest_runtime_scope(pdir) or "none"
    )
    if scope == "none":
        return dataclasses.replace(step, status="payload-only")
    step = dataclasses.replace(step, eligible=True)
    multi_index = name == "agent-index" and len(repository_contexts) > 1
    try:
        if not _multi_repository(name, repository_contexts) and _machine_gate_blocks(name, scope, gate_context):
            return _plan_machine_excluded_step(step, platform_name, source=source)
    except MachineDetectionError as error:
        return dataclasses.replace(step, status=f"machine detection failed: {error}")
    step = _select_inputs(step, source, gate_context, repository_contexts=repository_contexts, platform_name=platform_name)
    if step.status or step.retire_units:
        return step
    if multi_index:
        try:
            if _machine_gate_blocks(name, scope, step.project_root):
                return _plan_machine_excluded_step(step, platform_name, source=source)
        except MachineDetectionError as error:
            return dataclasses.replace(step, status=f"machine detection failed: {error}")
    pdir, environment, pver = step.artifact, step.environment, step.target_version
    if (
        environment.get("COPILOT_EXTENSIONS_CONTEXT") is None
        and name in {"agent-ssh", "agent-ssh-service"}
        and getattr(reconcile, "install_footprint", lambda: "legacy")() == "new"
    ):
        return dataclasses.replace(
            step,
            status="SKIPPED (protected carrier stays on legacy footprint)",
            eligible=False,
        )
    try:
        dver = _deployed_version(step)
    except (OSError, ValueError) as error:
        return dataclasses.replace(step, status=f"source deployment receipt invalid: {error}")
    if (name != "agent-bridge" and not force and pver and dver
            and reconcile._versions_equal(dver, pver)
            and (
                not check_footprint
                or (source is not None and source.application is not None and dver == pver)
                or _runtime_footprint_current(step)
            )):
        return dataclasses.replace(step, status="SKIPPED (current)")
    if source is not None and source.application is not None:
        return _application_step(step, force=force)
    if (
        check_footprint
        and environment.get("COPILOT_EXTENSIONS_CONTEXT") is None
        and getattr(reconcile, "install_footprint", lambda: "legacy")() == "new"
    ):
        return dataclasses.replace(
            step, status="application footprint requires prepared application packet (run worktree-manager update)",
        )
    context = environment.get("COPILOT_EXTENSIONS_CONTEXT")
    if context is not None:
        if force:
            return dataclasses.replace(
                step, status="forced namespaced runtime reconciliation is unsupported",
            )
        try:
            built = reconcile.runtime_installer_argv(pdir, context=Path(context))
        except ValueError as error:
            return dataclasses.replace(step, status=str(error))
        if built is None:
            return dataclasses.replace(step, status="installer not found")
        _, argv = built
    else:
        prefix = _shell_prefix(
            pdir, platform_name, allow_init=True,
            prepared=source is not None and source.install_source is not None,
        )
        if isinstance(prefix, str):
            return dataclasses.replace(step, status=prefix)
        shell_prefix, has_update = prefix
        if platform_name != "windows":
            shell_prefix[1] = Path(shell_prefix[1]).as_posix()
        argv = [*shell_prefix, *(["update"] if has_update else (
            ["-Force" if platform_name == "windows" else "--force"] if force else []
        ))]
        if source is not None:
            argv += source.installer_arguments(platform_name)
    try:
        deadline = _installer_timeout("update_runtime", name, environment, pdir)
    except (OSError, ValueError) as error:
        return dataclasses.replace(step, status=_installer_deadline_status("update_runtime", error))
    return _apply_promoted_command_binding(
        dataclasses.replace(step, argv=tuple(argv), deadline_s=deadline)
    )


def _shell_prefix(
    pdir: Path, platform_name: str, *, allow_init: bool = False, prepared: bool = False,
) -> tuple[list[str], bool] | str:
    windows = platform_name == "windows"
    extension = "ps1" if windows else "sh"
    installer = pdir / "scripts" / f"install.{extension}"
    has_update = installer.exists()
    if prepared:
        from .update_runtime_source import source_install_entry

        entry = source_install_entry(pdir, platform_name)
        if entry is None:
            return "prepared source installer declaration not found"
        installer = pdir / entry["script"]
        has_update = True
    elif allow_init and not has_update:
        installer = pdir / "scripts" / f"init.{extension}"
    if not installer.exists():
        return "installer not found"
    if windows:
        shell = shutil.which("pwsh") or shutil.which("powershell")
        if not shell:
            return "powershell not found"
        return [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(installer)], has_update
    return ["bash", str(installer)], has_update


def plan_module(
    name: str, pdir: Path, platform_name: str, *, force: bool,
    gate_context: Path | None = None,
    source: PreparedRuntimeSource | None = None,
    repository_contexts: tuple[Path, ...] | None = (),
    check_footprint: bool = True,
) -> RuntimeUpdateStep:

    step = RuntimeUpdateStep(name, "module_update", pdir)
    if repository_contexts is None:
        return dataclasses.replace(step, status="Vault repository discovery incomplete")
    app = _prepared_application(source)
    if not pdir.is_dir() and app is not None:
        pdir = app.payload
        step = dataclasses.replace(step, payload=pdir)
    if not pdir.is_dir():
        return dataclasses.replace(step, status="source dir not found")
    scope = (
        _source_runtime_scope(source, pdir)
        if source is not None and app is not None
        else reconcile.manifest_runtime_scope(pdir)
    )
    if scope is None:
        return dataclasses.replace(step, status="invalid runtimeScope")
    if scope == "none":
        return dataclasses.replace(step, status="SKIPPED (payload-only)")
    step = dataclasses.replace(step, eligible=True)
    multi_index = name == "agent-index" and len(repository_contexts) > 1
    try:
        if not _multi_repository(name, repository_contexts) and _machine_gate_blocks(name, scope, gate_context):
            return _plan_machine_excluded_step(step, platform_name, source=source)
    except MachineDetectionError as error:
        return dataclasses.replace(step, status=f"machine detection failed: {error}")
    step = _select_inputs(step, source, gate_context, repository_contexts=repository_contexts, platform_name=platform_name)
    if step.status or step.retire_units:
        return step
    if multi_index:
        try:
            if _machine_gate_blocks(name, scope, step.project_root):
                return _plan_machine_excluded_step(step, platform_name, source=source)
        except MachineDetectionError as error:
            return dataclasses.replace(step, status=f"machine detection failed: {error}")
    pdir, environment, pver = step.artifact, step.environment, step.target_version
    if (
        environment.get("COPILOT_EXTENSIONS_CONTEXT") is None
        and name in {"agent-ssh", "agent-ssh-service"}
        and getattr(reconcile, "install_footprint", lambda: "legacy")() == "new"
    ):
        return dataclasses.replace(
            step,
            status="SKIPPED (protected carrier stays on legacy footprint)",
            eligible=False,
        )
    try:
        dver = _deployed_version(step)
    except (OSError, ValueError) as error:
        return dataclasses.replace(step, status=f"source deployment receipt invalid: {error}")
    if (name != "agent-bridge" and not force and pver and dver
            and pver == dver and (
                not check_footprint
                or (source is not None and source.application is not None)
                or _runtime_footprint_current(step)
            )):
        return dataclasses.replace(step, status="SKIPPED (current)")
    if source is not None and source.application is not None:
        return _application_step(step, force=force)
    if (
        check_footprint
        and environment.get("COPILOT_EXTENSIONS_CONTEXT") is None
        and getattr(reconcile, "install_footprint", lambda: "legacy")() == "new"
    ):
        return dataclasses.replace(
            step, status="application footprint requires prepared application packet (run worktree-manager update)",
        )
    # Modules historically use install/update even in a selected cell. Never
    # replace that contract with the registered-runtime init/cell-provision path.
    prefix = _shell_prefix(
        pdir, platform_name,
        prepared=source is not None and source.install_source is not None,
    )
    if isinstance(prefix, str):
        return dataclasses.replace(step, status=prefix)
    shell_prefix, _ = prefix
    update_args = ["update"]
    if source is not None:
        update_args += source.installer_arguments(platform_name)
    if reconcile._zero_downtime_update(pdir):
        if platform_name == "windows":
            update_args.append("-ZeroDowntime")
        elif bool(_seam("update_runtime", "posix_zero_downtime_flag_supported")(pdir)):
            update_args.append("--zero-downtime")
    try:
        deadline = _installer_timeout("update_runtime", name, environment, pdir)
    except (OSError, ValueError) as error:
        return dataclasses.replace(step, status=_installer_deadline_status("update_runtime", error))
    return _apply_promoted_command_binding(dataclasses.replace(
        step, argv=tuple([*shell_prefix, *update_args]),
        fallback_argv=() if name == "agent-bridge" or (
            source is not None and source.install_source is not None
        ) else tuple([
            *shell_prefix, "install",
            *(source.installer_arguments(platform_name) if source else []),
        ]),
        deadline_s=deadline,
    ))


def _can_parallelize_plan(name: str, source: PreparedRuntimeSource | None) -> bool:
    """True only when planning ``name`` avoids in-process cwd/environ mutations."""
    if name in {"agent-index", "agent-vault"}:
        return False
    return source is not None and source.application is not None


def _run_partitioned_plan(
    entries: Sequence[tuple[bool, Callable[[], RuntimeUpdateStep]]],
) -> tuple[RuntimeUpdateStep, ...]:
    """Run parallel-safe planners concurrently and global-mutating planners serially, keeping order."""
    from . import _update_parallel

    parallel_indices = [idx for idx, (ok, _) in enumerate(entries) if ok]
    serial_indices = [idx for idx, (ok, _) in enumerate(entries) if not ok]
    results: dict[int, RuntimeUpdateStep] = {}
    if parallel_indices:
        parallel_out = _update_parallel.run_parallel_tasks([entries[idx][1] for idx in parallel_indices])
        for idx, step in zip(parallel_indices, parallel_out):
            results[idx] = step
    for idx in serial_indices:
        results[idx] = entries[idx][1]()
    return tuple(results[idx] for idx in range(len(entries)))


def _collect_module_plan_entries(
    plugin_dir: Path, platform_name: str, skip_modules: list[str] | None,
    *, force: bool = False, targets: Mapping[str, _RegisteredPluginTarget] | None = None,
    force_runtimes: Collection[str] = (),
    sources: Mapping[str, PreparedRuntimeSource] | None = None,
    selected_plugins: Collection[str] = (),
) -> tuple[tuple[RuntimeUpdateStep, ...] | None, list[tuple[str, bool, Callable[[], RuntimeUpdateStep]]]]:
    manifest = plugin_dir / "modules.json"
    if not manifest.exists():
        return (), []
    try:
        data = json.loads(manifest.read_text())
        modules = data.get("modules", [])
        if not isinstance(modules, list) or any(
            not isinstance(mod, dict) or not isinstance(mod.get("name"), str)
            or not isinstance(mod.get("source", mod["name"]), str)
            for mod in modules
        ):
            raise ValueError("modules must contain named source records")
    except (OSError, ValueError, AttributeError) as error:
        return (RuntimeUpdateStep(
            "modules.json", "module_update", plugin_dir, status=f"unreadable: {error}",
        ),), []
    if skip_modules is not None and not skip_modules:
        return (), []

    def _plan_one_module(mod: dict[str, Any]) -> RuntimeUpdateStep:
        name = mod["name"]
        target = targets.get(name) if targets is not None else None
        target_ctx = target.context if target is not None else None
        pdir = plugin_dir.parent / mod.get("source", name)
        if skip_modules and name in skip_modules:
            return RuntimeUpdateStep(name, "module_update", pdir, status="SKIPPED")
        if targets is not None and (target is None or not target.required):
            return RuntimeUpdateStep(
                name, "module_update", pdir, status="SKIPPED (inactive inventory)", required=False,
            )
        with _promoted_scope(target_ctx) as active_override:
            app_source = sources.get(name) if sources is not None else None
            app = _prepared_application(app_source)
            mod_pdir: Path | None = pdir
            live_kind = "inactive"
            if active_override is not None:
                if _namespaced_cell_active(name):
                    mod_pdir = reconcile.core_installed_payload_dir(name) or pdir
                else:
                    mod_pdir = active_override.plugin_dir(name) or (app.payload if app is not None else None)
            else:
                live_kind, live_pdir = _live_directory_lookup(name, target_ctx)
                if live_kind != "inactive":
                    if live_kind == "remote" or _namespaced_cell_active(name):
                        mod_pdir = reconcile.core_installed_payload_dir(name) or pdir
                    else:
                        mod_pdir = live_pdir if live_pdir is not None else (app.payload if app is not None else None)
            if mod_pdir is None:
                missing_status, missing_req = (
                    ("SKIPPED (not in live marketplace)", False) if active_override is None and live_kind == "absent"
                    else ("payload not installed", True)
                )
                return RuntimeUpdateStep(name, "module_update", Path(), status=missing_status, required=missing_req)
            return plan_module(
                name, mod_pdir, platform_name, force=force or name in force_runtimes,
                gate_context=target_ctx, source=app_source,
                repository_contexts=target.planning_contexts(name) if target else (),
            )

    selected_mods = [
        mod for mod in modules
        if not selected_plugins or mod["name"] in selected_plugins
    ]
    return None, [
        (
            mod["name"],
            _can_parallelize_plan(
                mod["name"], sources.get(mod["name"]) if sources is not None else None,
            ),
            functools.partial(_plan_one_module, mod),
        )
        for mod in selected_mods
    ]


def plan_modules(
    plugin_dir: Path, platform_name: str, skip_modules: list[str] | None,
    *, force: bool = False, targets: Mapping[str, _RegisteredPluginTarget] | None = None,
    force_runtimes: Collection[str] = (),
    sources: Mapping[str, PreparedRuntimeSource] | None = None,
    selected_plugins: Collection[str] = (),
) -> tuple[RuntimeUpdateStep, ...]:
    immediate, entries = _collect_module_plan_entries(
        plugin_dir, platform_name, skip_modules, force=force, targets=targets,
        force_runtimes=force_runtimes, sources=sources, selected_plugins=selected_plugins,
    )
    if immediate is not None:
        return immediate
    return _run_partitioned_plan([(ok, fn) for _name, ok, fn in entries])


_DEFAULT_PLAN_MODULES = plan_modules


def plan_portfolio(
    plugin_dir: Path, platform_name: str, skip_modules: list[str] | None, *,
    force: bool, targets: Mapping[str, _RegisteredPluginTarget],
    force_runtimes: Collection[str], sources: Mapping[str, PreparedRuntimeSource] | None = None,
    selected_plugins: Collection[str] = (),
    isolated_engine: bool = False,
) -> tuple[RuntimeUpdateStep | None, tuple[RuntimeUpdateStep, ...], tuple[RuntimeUpdateStep, ...]]:
    """Collect the engine, module and remaining active registered runtime owners."""
    with _promoted_scope(None, inherit_repo=True):
        want_engine = not selected_plugins or "agent-worktrees" in selected_plugins

        def _run_engine_plan() -> RuntimeUpdateStep:
            step = plan_engine(
                plugin_dir, platform_name, force=force or "agent-worktrees" in force_runtimes,
                source=sources.get("agent-worktrees") if sources is not None else None,
            )
            if (
                isolated_engine
                and not step.blocked
                and _prepared_application(step.source) is None
            ):
                from .installation_updates import isolated_engine_step

                isolate: Callable[[RuntimeUpdateStep], RuntimeUpdateStep] = isolated_engine_step
                try:
                    step = isolate(step)
                except (OSError, ValueError) as error:
                    step = dataclasses.replace(step, status=f"isolated engine update blocked: {error}")
            return step

        def _reg_entries(excluded_names: set[str]) -> list[tuple[bool, Callable[[], RuntimeUpdateStep]]]:
            if skip_modules is not None and not skip_modules:
                return []
            return [
                (
                    _can_parallelize_plan(name, sources.get(name) if sources is not None else None),
                    functools.partial(
                        plan_registered,
                        name, platform_name, force=force or name in force_runtimes,
                        gate_context=target.context,
                        repository_contexts=target.planning_contexts(name),
                        source=sources.get(name) if sources is not None else None,
                    ),
                )
                for name, target in sorted(targets.items())
                if target.required and name not in excluded_names
            ]

        if plan_modules is _DEFAULT_PLAN_MODULES:
            immediate_modules, module_entries = (
                ((), []) if set(selected_plugins) == {"agent-worktrees"}
                else _collect_module_plan_entries(
                    plugin_dir, platform_name, skip_modules, force=force,
                    targets=targets, force_runtimes=force_runtimes,
                    sources=sources, selected_plugins=selected_plugins,
                )
            )
            mod_names = (
                {s.name for s in immediate_modules}
                if immediate_modules is not None else {n for n, _, _ in module_entries}
            )
            combined: list[tuple[bool, Callable[[], RuntimeUpdateStep]]] = [
                *([(_can_parallelize_plan("agent-worktrees", sources.get("agent-worktrees") if sources else None), _run_engine_plan)] if want_engine else []),
                *((ok, fn) for _, ok, fn in module_entries),
                *_reg_entries(mod_names | {"agent-worktrees"} | set(skip_modules or ())),
            ]
            planned = _run_partitioned_plan(combined)
            cursor = 1 if want_engine else 0
            engine = planned[0] if want_engine else None
            modules = immediate_modules if immediate_modules is not None else planned[cursor:cursor + len(module_entries)]
            if immediate_modules is None:
                cursor += len(module_entries)
            return engine, modules, planned[cursor:]

        engine = _run_engine_plan() if want_engine else None
        modules = () if set(selected_plugins) == {"agent-worktrees"} else plan_modules(
            plugin_dir, platform_name, skip_modules, force=force,
            targets=targets, force_runtimes=force_runtimes,
            sources=sources, selected_plugins=selected_plugins,
        )
        return engine, modules, _run_partitioned_plan(_reg_entries({s.name for s in modules} | {"agent-worktrees"} | set(skip_modules or ())))


def plan_engine(
    plugin_dir: Path, platform_name: str, *, force: bool,
    source: PreparedRuntimeSource | None = None, project_root: Path | None = None,
    check_footprint: bool = True,
    action: str = "update",
) -> RuntimeUpdateStep:

    step = RuntimeUpdateStep("agent-worktrees", "engine_runtime", plugin_dir, eligible=True)
    step = _select_inputs(step, source, project_root)
    if step.status:
        return step
    plugin_dir, root = step.artifact, step.runtime_root
    environment = dict(step.environment)
    environment["AGENT_WORKTREES_DEFER_LOCAL_INTEGRATION"] = "1"
    step = dataclasses.replace(step, environment=environment)
    pver = step.target_version
    try:
        dver = _deployed_version(step)
    except (OSError, ValueError) as error:
        return dataclasses.replace(step, status=f"source deployment receipt invalid: {error}")
    if (not force and pver and pver == dver
            and (
                not check_footprint
                or (source is not None and source.application is not None)
                or _runtime_footprint_current(step)
            )):
        if "COPILOT_EXTENSIONS_CONTEXT" in environment or not reconcile.hook_shims_drifted(plugin_dir):
            return dataclasses.replace(step, status="SKIPPED (current)")
    if action not in {"install", "update", "repair"}:
        raise ValueError("Unsupported native engine installation action")
    if source is not None and source.application is not None:
        return _application_step(step, force=force or action == "repair")
    if (
        check_footprint
        and environment.get("COPILOT_EXTENSIONS_CONTEXT") is None
        and getattr(reconcile, "install_footprint", lambda: "legacy")() == "new"
    ):
        return dataclasses.replace(
            step, status="application footprint requires prepared application packet (run worktree-manager update)",
        )
    prefix = _shell_prefix(
        plugin_dir, platform_name,
        prepared=source is not None and source.install_source is not None,
    )
    if isinstance(prefix, str):
        return dataclasses.replace(step, status=prefix)
    shell_prefix, _ = prefix
    argv = [*shell_prefix, action, "-InstallDir" if platform_name == "windows" else "--install-dir",
            str(root)]
    if source is not None:
        argv += source.installer_arguments(platform_name)
    try:
        deadline = max(
            600, _installer_timeout("update_cli", "agent-worktrees", environment, plugin_dir),
        )
    except (OSError, ValueError) as error:
        return dataclasses.replace(step, status=_installer_deadline_status("update_cli", error))
    return _apply_promoted_command_binding(
        dataclasses.replace(step, argv=tuple(argv), deadline_s=deadline)
    )
