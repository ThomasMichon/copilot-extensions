"""Queue ordinary suite updates; reserve direct execution for checked custody."""

from __future__ import annotations

import argparse
import json
import os
import sys
from contextlib import contextmanager
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from . import config as cfg
from . import update_cli, update_options

if TYPE_CHECKING:
    from update_driver import Request

_CONTEXT_KEYS = (
    "AGENT_HOME", "AGENT_WORKTREES_UPDATE_CONTEXT", "AGENT_WORKTREES_PAYLOAD_ROOT",
    "COPILOT_EXTENSIONS_CONTEXT", "COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT",
    "COPILOT_PLUGIN_ROOT", "WORKTREE_MANAGER_ROOT",
    "WORKTREE_MANAGER_ENGINE_ARGV", "WORKTREE_MANAGER_ENGINE_CMD", "CE_UPDATE_AUTH",
)
_TOOLCHAIN_REQUEST_KEY = "COPILOT_EXTENSIONS_TOOLCHAIN_REQUEST"
_TOOLCHAIN_CONTEXT_KEYS = (
    "COPILOT_EXTENSIONS_TOOLCHAIN_CONFIG",
    "UV_DEFAULT_INDEX", "UV_INDEX_URL", "UV_INDEX", "UV_EXTRA_INDEX_URL",
    "UV_FIND_LINKS", "UV_CONFIG_FILE", "UV_NO_CONFIG", "UV_NO_INDEX", "UV_INSECURE_HOST",
    "UV_PYTHON_INSTALL_MIRROR", "UV_INSTALLER_GITHUB_BASE_URL",
    "UV_INSTALLER_GHE_BASE_URL", "UV_DOWNLOAD_URL", "INSTALLER_DOWNLOAD_URL",
    "PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL", "PIP_FIND_LINKS", "PIP_CONFIG_FILE",
    "PIP_NO_INDEX", "PIP_TRUSTED_HOST",
    "NPM_CONFIG_REGISTRY", "NPM_CONFIG_USERCONFIG", "NPM_CONFIG_GLOBALCONFIG",
    "HOME", "USERPROFILE", "APPDATA", "PROGRAMDATA",
    "XDG_CONFIG_HOME", "XDG_CONFIG_DIRS", "VIRTUAL_ENV",
)
_NPM_CONTEXT_ALIASES = {
    "COPILOT_EXTENSIONS_NPM_REGISTRY": "npm_config_registry",
    "COPILOT_EXTENSIONS_NPM_USERCONFIG": "npm_config_userconfig",
    "COPILOT_EXTENSIONS_NPM_GLOBALCONFIG": "npm_config_globalconfig",
}
_SUPPORTED_CONTEXT_KEYS = (*_CONTEXT_KEYS, *_TOOLCHAIN_CONTEXT_KEYS, _TOOLCHAIN_REQUEST_KEY, *_NPM_CONTEXT_ALIASES)
TOOLCHAIN_REQUEST_CONTEXT = {
    "schema": "copilot-extensions.toolchain-request-context", "version": 1,
}
PROMOTED_FOOTPRINT_REQUEST_CONTEXT = {
    "schema": "copilot-extensions.promoted-footprint-request-context", "version": 1,
}
RUNTIME_BACKEND_INTENT_CAPABILITY = update_options.RUNTIME_BACKEND_INTENT_CAPABILITY
BORROWED_AUTOMATIC_OWNERSHIP_CAPABILITY = "borrowed-engine-automatic-ownership/v1"
TARGETED_RUNNER_TIMEOUT_S = 7200.0
# Matches worktree_manager.runtime_source_update.SUITE_RUNNER_TIMEOUT_S (prep + self-update + engine/closeout).
SUITE_RUNNER_TIMEOUT_S = 12000.0


def _update_runner_timeout(args: argparse.Namespace) -> float:
    if (
        getattr(args, "no_manager", False)
        or getattr(args, "target", None) is not None
        or getattr(args, "phase", None) is not None
    ):
        return TARGETED_RUNNER_TIMEOUT_S
    return SUITE_RUNNER_TIMEOUT_S


def automatic_update_capabilities() -> list[str]:
    """Project only the executing installed adapter and its selected policy owner."""
    try:
        import update_driver
        from update_driver import automatic_updates
        from .project_update_controller import delegation_capability, _module_is_in_prefix

        prefix = Path(sys.prefix).resolve()
        if (
            delegation_capability() is None
            or not Path(__file__).resolve().is_relative_to(prefix)
            or not _module_is_in_prefix(automatic_updates, prefix)
            or getattr(update_driver, "QUEUED_AUTOMATIC_OWNERSHIP_CAPABILITY", None)
            != "queued-automatic-ownership/v1"
            or not callable(getattr(automatic_updates, "automatic_update_refusal", None))
        ):
            return []
        return [
            "queued-automatic-ownership/v1", BORROWED_AUTOMATIC_OWNERSHIP_CAPABILITY,
        ]
    except (AttributeError, ImportError, OSError, TypeError, ValueError):
        return []


def _borrowed_automatic_refusal(request: Request) -> str | None:
    if request.spec.backend != "engine" or "--auto" not in request.spec.argv:
        return None
    try:
        from update_driver.automatic_updates import automatic_update_refusal
    except ImportError:
        return "selected engine lacks automatic ownership admission; nothing ran"
    return automatic_update_refusal(request.spec)


def _context() -> tuple[tuple[str, str], ...]:
    return tuple((key, os.environ[key]) for key in _CONTEXT_KEYS if key in os.environ)


def _execution_context_keys(values: Mapping[str, str]) -> tuple[str, ...]:
    feature = values.keys() - set(_CONTEXT_KEYS)
    if values.keys() - set(_SUPPORTED_CONTEXT_KEYS):
        raise ValueError("update request contains unsupported execution context")
    if feature and (
        values.get(_TOOLCHAIN_REQUEST_KEY) != "1"
        or not values.get("COPILOT_EXTENSIONS_TOOLCHAIN_CONFIG")
    ):
        raise ValueError("update request requires toolchain request context v1")
    return _SUPPORTED_CONTEXT_KEYS if feature else _CONTEXT_KEYS


def _current_authority(driver: Any, *, manual_continuation: bool = False, **kwargs: Any) -> Any:
    inspect = getattr(driver, "current_authority", None)
    if not callable(inspect):
        raise driver.StateError("selected update driver lacks authority support")
    if (
        manual_continuation
        and getattr(driver, "MANUAL_CONTINUATION_CAPABILITY", None)
        == "update-driver.manual-continuation/v1"
    ):
        kwargs["manual_continuation"] = True
    return inspect(**kwargs)


def _invocation_cwd() -> Path:
    from . import __main__ as core

    return (core._INVOCATION_CWD or Path.cwd()).resolve()


def _request_context(
    *,
    controller: bool = False,
    cwd: Path | None = None,
    infer_manager_root: bool = False,
    automatic: bool = False,
) -> tuple[tuple[str, str], ...]:
    context = dict(_context())
    if os.environ.get(_TOOLCHAIN_REQUEST_KEY):
        context.update(
            (key, os.environ[key]) for key in _SUPPORTED_CONTEXT_KEYS if key in os.environ
        )
        _execution_context_keys(context)
    if context.get("AGENT_HOME", "").strip():
        context["AGENT_HOME"] = str(cfg._home())
    selected = update_cli._invocation_update_context()
    if selected is not None:
        context["AGENT_WORKTREES_UPDATE_CONTEXT"] = str(selected)
    if context.get("WORKTREE_MANAGER_ROOT") or controller:
        directory = cwd or _invocation_cwd()
        configured = context.get("WORKTREE_MANAGER_ROOT")
        root = Path(configured).expanduser() if configured else None
        if root is not None and not root.is_absolute():
            root = directory / root
        if controller:
            from . import control_plane_providers, manager_launch_cli, manager_recovery

            cell = bool(context.get("COPILOT_EXTENSIONS_CONTEXT"))
            if not cell and root is not None:
                root = control_plane_providers._manager_root_override(root)
                if root is None:
                    context.pop("WORKTREE_MANAGER_ROOT", None)
            registry = control_plane_providers._machine_control_plane_providers_dir()
            if not registry.is_absolute():
                registry = directory / registry
            provider = None
            if not control_plane_providers._application_layout_selected():
                # Preserve valid legacy registration; stale built-in cards
                # use the recovery owner instead of the launch parser.
                provider, _diagnostic = manager_launch_cli._control_plane_provider_selection(directory=registry)
            if provider is None:
                try:
                    provider, _entries = manager_recovery._registration(registry, root=root)
                except manager_recovery.RecoveryRefused as error:
                    raise ValueError(str(error)) from error
            if provider is not None and provider.provider != "worktree-manager":
                raise ValueError("Project update requires the selected Manager provider")
            layout_bound = provider is not None and getattr(provider, "layout_bound", False)
            registered = (
                Path(provider.provider_root)
                if provider and provider.provider_root and not layout_bound
                and not control_plane_providers._cell_manager_uses_layout() else None
            )
            if registered is not None and not registered.is_absolute():
                raise ValueError("Registered Manager root must be absolute")
            if root is not None and registered is not None and root.resolve() != registered.resolve():
                raise ValueError("Manager root disagrees with its registration")
            if root is None and registered is None:
                profile_home = Path.home()
                if cell:
                    root = control_plane_providers._manager_layout_root()
                elif not automatic and provider is not None and layout_bound:
                    root = Path(provider.provider_root)
                elif not automatic:
                    from .reconcile_application_footprint import (
                        application_runtime_dir,
                        install_footprint,
                    )

                    root = control_plane_providers._manager_application_root()
                    if root is None:
                        if install_footprint(profile_home) == "new":
                            root = application_runtime_dir("worktree-manager", profile_home)
                        else:
                            root = profile_home / ".worktree-manager"
            else:
                root = root or registered
        if root is not None:
            if not root.is_absolute():
                raise ValueError("Manager root requires an absolute invocation directory")
            context["WORKTREE_MANAGER_ROOT"] = str(root.resolve())
    elif infer_manager_root and not automatic and not context.get("COPILOT_EXTENSIONS_CONTEXT"):
        return _with_inferred_manager_root(tuple(context.items()))
    return tuple(context.items())


def _with_inferred_manager_root(
    raw_context: tuple[tuple[str, str], ...],
) -> tuple[tuple[str, str], ...]:
    """Pin the active completed app Manager root on requests that consult Manager policy."""
    context = dict(raw_context)
    if context.get("WORKTREE_MANAGER_ROOT") or context.get("COPILOT_EXTENSIONS_CONTEXT"):
        return raw_context
    from update_driver.pending_updates import staged_app_manager_ready

    from .reconcile_application_footprint import (
        application_runtime_dir,
        install_footprint,
    )

    profile_home = Path.home()
    if install_footprint(profile_home) == "new":
        app_root = application_runtime_dir("worktree-manager", profile_home)
        if staged_app_manager_ready(app_root):
            context["WORKTREE_MANAGER_ROOT"] = str(app_root.resolve())
            return tuple(context.items())
    return raw_context


@contextmanager
def _execution_context(
    context: Mapping[str, str] | Iterable[tuple[str, str]],
) -> Iterator[None]:
    values = dict(context)
    keys = _execution_context_keys(values)
    if values.get(_TOOLCHAIN_REQUEST_KEY) == "1" and os.name != "nt":
        keys = (*keys, *_NPM_CONTEXT_ALIASES.values())
        for encoded, original in _NPM_CONTEXT_ALIASES.items():
            if encoded in values:
                values[original] = values[encoded]
    previous = {key: os.environ[key] for key in keys if key in os.environ}
    try:
        for key in keys:
            os.environ.pop(key, None)
        os.environ.update(values)
        yield
    finally:
        for key in keys:
            os.environ.pop(key, None)
        os.environ.update(previous)


def _report(request: Any, as_json: bool = False) -> None:
    data = {
        "request_id": request.id, "state": request.state, "exit_code": request.exit_code,
        "error": request.error, "log_path": str(request.log_path),
        "settled_at": getattr(request, "settled_at", None),
        "settlement_kind": getattr(request, "settlement_kind", None),
        "recovery_authority": getattr(request, "recovery_authority", None),
        "released_at": getattr(request, "released_at", None),
    }
    flags = getattr(getattr(request, "spec", None), "argv", ())
    phase = next((
        flags[index + 1] for index, flag in enumerate(flags[:-1])
        if flag == "--phase" and flags[index + 1] in update_options.UPDATE_PHASES
    ), None)
    if phase:
        data.update(
            phase=phase,
            plugins=[flags[index + 1] for index, flag in enumerate(flags[:-1]) if flag == "--plugin"],
            full_update=False,
        )
    if as_json:
        print(json.dumps(data))
    else:
        print(f"Update request {request.id}: {request.state}; log: {request.log_path}")
        if request.error:
            print(request.error, file=sys.stderr)
        if data["recovery_authority"]:
            print(f"Repair release: {data['recovery_authority']}; cleanup remains unconfirmed.")


def _flags(args: argparse.Namespace) -> list[str]:
    execution = argparse.Namespace(**vars(args))
    for name in ("detach", "wait", "supervised_debug", "json"):
        setattr(execution, name, False)
    return update_cli._update_flags(execution)


def cmd_update_request(args: argparse.Namespace) -> int:
    import update_driver as driver

    controller = os.environ.pop("AGENT_WORKTREES_INTERNAL_PROJECT_CONTROLLER", "") == "1"
    update_options.validate_auth_flags(args)
    if getattr(args, "inventory", False):
        from .installation_updates import print_inventory

        if _flags(args) or any(getattr(args, key, False) for key in (
            "detach", "wait", "supervised_debug", "request_status", "recovery_status",
            "recover_after_restart", "recover_for_repair", "auth_report",
        )):
            raise ValueError("--inventory is read-only and cannot select an update operation")
        return print_inventory()
    if getattr(args, "auth_report", False):
        return update_cli.cmd_update(args)
    request = None
    try:
        if getattr(args, "recovery_status", False):
            if _flags(args):
                raise ValueError("recovery inspection does not accept installation options")
            state = driver.recovery_status()
            data = {
                "eligible_requests": list(state.eligible_ids),
                "refused": [
                    {"request_id": item.request_id, "reason": item.reason} for item in state.refused
                ],
                "error": state.error,
            }
            print(json.dumps(data) if getattr(args, "json", False) else f"Update recovery: {data}")
            return 1 if state.error else 0
        if getattr(args, "recover_after_restart", False):
            if _flags(args):
                raise ValueError("recovery does not accept installation options")
            settled = driver.recover_after_restart()
            data = {
                "settled": [
                    {"request_id": row.id, "state": row.state, "settled_at": row.settled_at}
                    for row in settled
                ],
                "replayed": False,
            }
            print(json.dumps(data) if getattr(args, "json", False) else
                  f"Settled {len(settled)} interrupted request(s); no update was run.")
            return 0
        if getattr(args, "recover_for_repair", False):
            if _flags(args):
                raise ValueError("repair recovery does not accept installation options")
            released = driver.recover_for_repair(authorized=True)
            data = {
                "released": [
                    {
                        "request_id": row.id, "state": row.state,
                        "recovery_authority": row.recovery_authority, "released_at": row.released_at,
                        "settled_at": row.settled_at, "settlement_kind": row.settlement_kind,
                    } for row in released
                ],
                "replayed": False,
            }
            print(json.dumps(data) if getattr(args, "json", False) else
                  f"Released {len(released)} queue fence(s) by operator authorization; "
                  "cleanup remains unconfirmed; no update was run.")
            return 0
        request_id = getattr(args, "request_status", None)
        if request_id:
            if _flags(args):
                raise ValueError("--request-status does not accept installation options")
            _report(driver.status(request_id), getattr(args, "json", False))
            return 0
        if getattr(args, "json", False) and not getattr(args, "detach", False):
            raise ValueError("--json requires --detach, --request-status or --auth-report")
        # An in-process participant (source recovery's execution plan) holds
        # scoped custody whose transport left os.environ; enqueueing instead
        # would wait behind its own running request forever.
        inherited = driver.participant_environment()
        custody = (
            driver.participant(root=driver.default_root(), witness=next(iter(inherited.values())))
            if inherited else driver.borrowed_custody()
        )
        if custody is not None:
            with custody:
                request = cast("Request", driver.status(custody.request_id, root=custody.root))
                if request.state != "running" or request.spec.backend not in {
                    "manager", "engine", "source-recovery",
                }:
                    raise driver.StateError("engine does not participate in this update request")
                participant_context = dict(request.spec.context)
                live_promoted = os.environ.get("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT", "").strip()
                if live_promoted and "COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT" not in participant_context:
                    participant_context["COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT"] = live_promoted
                with _execution_context(participant_context):
                    if (
                        request.spec.backend == "engine"
                        and request.spec.source != str(cfg.install_dir().resolve())
                    ):
                        raise driver.StateError("engine installation changed after submission")
                    custody.assert_owned()
                    refusal = _borrowed_automatic_refusal(request)
                    if refusal is not None:
                        print(refusal, file=sys.stderr)
                        return 3
                    selected = _current_authority(
                        driver,
                        root=custody.root,
                        context=dict(request.spec.context).get("COPILOT_EXTENSIONS_CONTEXT", ""),
                        cwd=request.spec.cwd,
                    )
                    missing = object()
                    previous = getattr(args, "_controller_request", missing)
                    previous_authority = getattr(args, "_controller_authority", missing)
                    args._controller_request = request.spec
                    args._controller_authority = selected
                    try:
                        return update_cli.cmd_update(args)
                    finally:
                        if previous is missing:
                            del args._controller_request
                        else:
                            args._controller_request = previous
                        if previous_authority is missing:
                            del args._controller_authority
                        else:
                            args._controller_authority = previous_authority
        from .project_update_controller import probe_for_submission, supports_runtime_backend

        cwd = _invocation_cwd()
        selected = _current_authority(
            driver,
            context=os.environ.get("COPILOT_EXTENSIONS_CONTEXT", ""), cwd=str(cwd),
            manual_continuation=not getattr(args, "auto", False),
        )
        project = cfg.active_project()
        request_authority = ""
        if selected.configured and selected.mode == "standalone":
            args = argparse.Namespace(**vars(args))
            args.no_project_controller = True
            controller = False
            request_authority = "standalone"
        elif selected.configured:
            if (
                getattr(args, "no_project_controller", False) or getattr(args, "phase", None)
                or getattr(args, "target", None) is not None
            ):
                raise driver.StateError("standalone or partial update is disabled by project authority")
            project = selected.project
            if probe_for_submission(args, cwd=cwd, project=project) is not True:
                raise driver.StateError("selected project update controller is unavailable")
            controller = True
            request_authority = "project"
        else:
            selection = (
                True if controller and not getattr(args, "runtime_backend", None)
                else probe_for_submission(args, cwd=cwd)
            )
            controller = selection is True
        if getattr(args, "runtime_backend", None) and (
            not controller or not supports_runtime_backend(project)
        ):
            raise driver.StateError("--runtime-backend requires a capable project update controller")
        flags = _flags(args)
        bypass = ["--no-manager"] if getattr(args, "no_manager", False) else []
        spec = driver.RequestSpec(
            backend="engine", argv=tuple([*bypass, *flags]), project=project or "", cwd=str(cwd),
            source=str(cfg.install_dir().resolve()),
            context=_request_context(
                controller=controller,
                cwd=cwd,
                infer_manager_root=True,
                automatic=getattr(args, "auto", False),
            ),
            repair=not getattr(args, "auto", False),
            authority=request_authority,
        )
        project_args = ["--project", project] if project else []
        argv, environment = driver.runtime_command(
            "agent_worktrees", [*project_args, "update", *bypass, *flags],
        )
        request = driver.enqueue(
            spec, runner=driver.TrustedRunner(
                argv, str(cwd),
                timeout=_update_runner_timeout(args),
                env=tuple(environment.items()),
                context_keys=_execution_context_keys(dict(spec.context)),
            ),
        )
        print(f"Update request {request.id}; log: {request.log_path}", file=sys.stderr)
        worker_process = None
        if getattr(args, "supervised_debug", False):
            driver.drain()
        else:
            worker, environment = driver.runtime_command("update_driver", ["worker"])
            worker_process = driver.ensure_worker(worker, env={
                **os.environ, **environment, "GIT_TERMINAL_PROMPT": "0",
                "GH_PROMPT_DISABLED": "1", "GCM_INTERACTIVE": "never",
            })
        if getattr(args, "detach", False):
            _report(request, getattr(args, "json", False))
            return 0
        result = driver.wait(request.id, output=sys.stderr, worker=worker_process)
        if result.state != "completed" or result.exit_code is None:
            _report(result)
            return 1
        return result.exit_code
    except (driver.DriverError, driver.ParticipantError, OSError, ValueError) as error:
        print(f"Update driver: {error}", file=sys.stderr)
        if getattr(args, "json", False):
            print(json.dumps({
                "request_id": request.id if request is not None else getattr(args, "request_status", None),
                "state": request.state if request is not None else "unavailable",
                "exit_code": None, "error": str(error),
            }))
        return 1
