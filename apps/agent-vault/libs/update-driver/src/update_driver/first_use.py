"""Fixed owning-payload provision requests, not a command submission interface."""

from __future__ import annotations

import argparse
import base64
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, Callable

from agent_procutil import no_window_kwargs

from . import core
from ._directory import create_queue_directory
from .participant import ENVIRONMENT_KEY, borrowed_custody, participant_environment


# Fixed owning lifecycle actions only; no caller-supplied installer argv.
RECIPES = {
    "agent-vault": "AGENT_VAULT",
    "agent-pull-requests": "AGENT_PULL_REQUESTS",
    "agent-ssh": "AGENT_SSH",
    "agent-codespaces": "AGENT_CODESPACES",
    "agent-logger": "AGENT_LOGGER",
    "agent-bridge": "AGENT_BRIDGE",
    "agent-mcp": "AGENT_MCP",
    "budget-guidance": "BUDGET_GUIDANCE",
    "agent-dispatch": "AGENT_DISPATCH",
}
LOGGER_COMMANDS = (
    ("agent-logger", "agent_logger"),
    ("collate-session", "agent_logger.segmenter.collate"),
    ("read-session-digest", "agent_logger.segmenter.read_digest"),
    ("prepare-session-log", "agent_logger.segmenter.prepare_log"),
    ("ramp-up-session", "agent_logger.segmenter.ramp_up"),
    ("session-sync", "agent_logger.sync.engine"),
)
PROTOCOL = 1
FOREGROUND_CONTRACT = "copilot-extensions.first-use-execution/1/foreground-finite-v1"
INSTALLER_ACTIONS = ("provision", "stamp", "stamp-provision", "install")
CONTEXT_KEYS = (
    "HOME", "USERPROFILE", "COPILOT_EXTENSIONS_CONTEXT", "COPILOT_PLUGIN_ROOT",
    "AGENT_VAULT_HOME", "AGENT_VAULT_INSTALLATION_ID",
    "AGENT_VAULT_NO_SELFPROVISION", "AGENT_VAULT_PINNED_CONTEXT",
    "AGENT_VAULT_ALLOW_DOWNGRADE",
    "AGENT_VAULT_CONFIG", "APPDATA", "XDG_CONFIG_HOME", "AGENT_CONFIGURATION_CONTEXT",
    "_AGENT_VAULT_FIRST_USE_ROOT",
)
PULL_REQUESTS_CONTEXT_KEYS = (
    "HOME", "USERPROFILE", "COPILOT_EXTENSIONS_CONTEXT", "COPILOT_PLUGIN_ROOT",
    "AGENT_PULL_REQUESTS_HOME", "AGENT_PULL_REQUESTS_INSTALLATION_ID",
    "AGENT_PULL_REQUESTS_NO_SELFPROVISION", "AGENT_PULL_REQUESTS_PINNED_CONTEXT",
)
SSH_CONTEXT_KEYS = (
    "HOME", "USERPROFILE", "COPILOT_EXTENSIONS_CONTEXT", "COPILOT_PLUGIN_ROOT",
    "AGENT_SSH_HOME", "AGENT_SSH_INSTALLATION_ID",
    "AGENT_SSH_NO_SELFPROVISION", "AGENT_SSH_PINNED_CONTEXT",
)
CODESPACES_CONTEXT_KEYS = (
    "HOME", "USERPROFILE", "COPILOT_EXTENSIONS_CONTEXT", "COPILOT_PLUGIN_ROOT",
    "AGENT_CODESPACES_HOME", "AGENT_CODESPACES_INSTALLATION_ID",
    "AGENT_CODESPACES_NO_SELFPROVISION", "AGENT_CODESPACES_PINNED_CONTEXT",
)
LOGGER_CONTEXT_KEYS = (
    "HOME", "USERPROFILE", "COPILOT_EXTENSIONS_CONTEXT", "COPILOT_PLUGIN_ROOT",
    "AGENT_LOGGER_HOME", "AGENT_LOGGER_INSTALLATION_ID",
    "AGENT_LOGGER_NO_SELFPROVISION", "AGENT_LOGGER_PINNED_CONTEXT",
)
BRIDGE_CONTEXT_KEYS = (
    "HOME", "USERPROFILE", "COPILOT_EXTENSIONS_CONTEXT", "COPILOT_PLUGIN_ROOT",
    "AGENT_BRIDGE_HOME", "AGENT_BRIDGE_INSTALLATION_ID",
    "AGENT_BRIDGE_NO_SELFPROVISION", "AGENT_BRIDGE_PINNED_CONTEXT",
    "AGENT_BRIDGE_ALLOW_DOWNGRADE", "AGENT_BRIDGE_NONINTERACTIVE",
)
MCP_CONTEXT_KEYS = (
    "HOME", "USERPROFILE", "COPILOT_EXTENSIONS_CONTEXT", "COPILOT_PLUGIN_ROOT",
    "AGENT_MCP_HOME", "AGENT_MCP_INSTALLATION_ID",
    "AGENT_MCP_NO_SELFPROVISION", "AGENT_MCP_PINNED_CONTEXT",
    "AGENT_MCP_NO_CUTOVER", "AGENT_MCP_CUTOVER_DRAIN_TIMEOUT",
    "AGENT_MCP_CUTOVER_HEALTH_TIMEOUT", "AGENT_MCP_NO_VERSION_REAP",
)
BUDGET_CONTEXT_KEYS = (
    "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME",
    "XDG_DATA_HOME", "XDG_CACHE_HOME", "COPILOT_EXTENSIONS_CONTEXT", "COPILOT_PLUGIN_ROOT",
    "BUDGET_GUIDANCE_NO_SELFPROVISION", "BUDGET_GUIDANCE_PINNED_CONTEXT",
    "UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR", "UV_PYTHON_CACHE_DIR",
    "UV_OFFLINE", "UV_NO_CACHE",
)
DISPATCH_SMOKE_KEYS = (
    "COPILOT_PLUGIN_INSTALL_SMOKE", "COPILOT_PLUGIN_INSTALL_SMOKE_SLEEP",
    "COPILOT_PLUGIN_INSTALL_SMOKE_GRANDCHILD",
)
DISPATCH_CONTEXT_KEYS = (
    "HOME", "USERPROFILE", "COPILOT_EXTENSIONS_CONTEXT", "COPILOT_PLUGIN_ROOT",
    "PATH", "UV_PYTHON_INSTALL_DIR", "UV_CACHE_DIR",
    "AGENT_DISPATCH_HOME", "AGENT_DISPATCH_INSTALLATION_ID",
    "AGENT_DISPATCH_NO_SELFPROVISION", "AGENT_DISPATCH_PINNED_CONTEXT",
    "AGENT_DISPATCH_ALLOW_DOWNGRADE", "AGENT_DISPATCH_WSL_WINDOWS_CLIENT",
    "AGENT_DISPATCH_SUPERVISE_MACHINE", "AGENT_DISPATCH_BASE_PYTHON",
    "AGENT_DISPATCH_INSTALLATION_CONFIG",
    *DISPATCH_SMOKE_KEYS,
)
BRIDGE_HELPERS = (
    "installer-engine.ps1", "installer-engine.sh",
    "installer_engine.py", "installer_engine_health.py", "installer_engine_process.py", "runtime_launcher.py",
    "installer_wheel_inputs.py", "installer_wheel_snapshot.py", "installer_wheel_acquisition.py",
    "installer_dependency_policy.py", "installer_dependency_config.py",
    "installer_dependency_arguments.py",
    "installer_source_build.py", "installer_source_wheel_cache.py",
    "installation-context/installation_context.py",
    "installation-context/installation-context.ps1", "installation-context/installation-context.sh",
    "install.ps1", "install.sh", "repair-scheduled-task.ps1",
    "versioned_runtime_native.ps1", "versioned_runtime.py",
    "versioned_runtime_construction.py", "versioned_runtime_source.py",
    "versioned_runtime_publication.py", "versioned_runtime_leases.py",
    "versioned_runtime_cache.py", "daemon_instance_runtime.pyz",
)
MCP_HELPERS = (
    "init.ps1", "init.sh", "installer-engine.ps1", "installer-engine.sh",
    "installer_engine.py", "installer_engine_process.py", "runtime_launcher.py",
    "installer_wheel_inputs.py", "installer_wheel_snapshot.py", "installer_wheel_acquisition.py",
    "installer_dependency_policy.py", "installer_dependency_config.py",
    "installer_dependency_arguments.py", "installer_source_build.py", "installer_source_wheel_cache.py",
    "installation-context/installation_context.py",
    "installation-context/installation-context.ps1", "installation-context/installation-context.sh",
    "installer-instance-reconcile.ps1", "installer-instance-reconcile.sh",
    "installer_instance_reconcile.py", "command_binding.py", "command_lifecycle.py",
    "versioned_runtime_native.ps1", "versioned_runtime.py",
    "versioned_runtime_construction.py", "versioned_runtime_source.py",
    "versioned_runtime_publication.py", "versioned_runtime_leases.py", "uninstall-profile.json",
    "versioned_runtime_cache.py", "daemon_instance_runtime.pyz",
)
DISPATCH_HELPERS = (
    "installer-engine.ps1", "installer-engine.sh",
    "installation-context/cold-first-use.ps1",
    "installer_provider_roots.py", "versioned_runtime_identity.py",
    "bootstrap-uv.ps1", "bootstrap-uv.sh", "installer-instance-python-version.txt",
    "installer_driver.py",
    "installer_engine.py", "installer_engine_health.py", "installer_engine_process.py", "runtime_launcher.py",
    "installer_wheel_inputs.py", "installer_wheel_snapshot.py", "installer_wheel_acquisition.py",
    "installer_dependency_policy.py", "installer_dependency_config.py", "installer_dependency_arguments.py",
    "installer_source_build.py", "installer_source_wheel_cache.py",
    "installation-context/installation_context.py",
    "installation-context/installation-context.ps1", "installation-context/installation-context.sh",
    "install.ps1", "install.sh", "versioned_runtime_native.ps1", "versioned_runtime.py",
    "versioned_runtime_construction.py", "versioned_runtime_source.py",
    "versioned_runtime_publication.py", "versioned_runtime_leases.py",
    "versioned_runtime_cache.py", "daemon_instance_runtime.pyz",
    "installer-instance-reconcile.ps1", "installer-instance-reconcile.sh", "installer_instance_reconcile.py",
    "installer_retained_content.py",
    "source-runtime.ps1", "source-runtime.sh", "supervisor-lifecycle.ps1", "base-python.ps1",
    "runtime-gate.ps1", "runtime-gate.sh", "resolve-runtime.ps1", "resolve-runtime.sh",
)


class ProvisionError(core.DriverError):
    """Owning-source or publication admission refused provisioning."""


def _path(path: Path, *, exists: bool = False) -> Path:
    path = Path(path)
    if not path.is_absolute():
        raise ProvisionError("provision paths must be absolute and unlinked")
    try:
        resolved = path.resolve()
    except RuntimeError as error:
        raise ProvisionError(f"provision path resolution failed: {error}") from error
    if resolved != path:
        raise ProvisionError("provision paths must be absolute and unlinked")
    if exists and not path.is_dir():
        raise ProvisionError("provision source or project directory is unavailable")
    return path


def _environment(payload: Path) -> dict[str, str]:
    result = dict(os.environ)
    result["COPILOT_PLUGIN_ROOT"] = str(payload)
    # An unrelated ambient payload cannot replace the explicitly owning source.
    for key in (
        "COPILOT_PLUGIN_INSTALL_STAGED", "COPILOT_PLUGIN_STAGED_FROM",
        "COPILOT_PROJECT_DIR", "COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT",
        "COPILOT_EXTENSIONS_COMMAND_LIFECYCLE", "UPDATE_DRIVER_WITNESS",
        "AGENT_VAULT_VALIDATED_CONTEXT", "AGENT_PULL_REQUESTS_VALIDATED_CONTEXT",
        "AGENT_PULL_REQUESTS_ACTION", "AGENT_PULL_REQUESTS_FORCE",
        "AGENT_PULL_REQUESTS_INSTALL_DIR",
        "AGENT_SSH_VALIDATED_CONTEXT", "AGENT_SSH_PAYLOAD_ROOT",
        "AGENT_SSH_ACTION", "AGENT_SSH_DRY_RUN",
        "AGENT_CODESPACES_VALIDATED_CONTEXT", "AGENT_CODESPACES_PAYLOAD_ROOT",
        "AGENT_CODESPACES_ACTION", "AGENT_CODESPACES_FORCE", "AGENT_CODESPACES_DRY_RUN",
        "AGENT_LOGGER_VALIDATED_CONTEXT", "AGENT_LOGGER_PAYLOAD_ROOT",
        "AGENT_LOGGER_ACTION", "AGENT_LOGGER_DRY_RUN",
        "AGENT_BRIDGE_VALIDATED_CONTEXT", "AGENT_BRIDGE_PAYLOAD_ROOT",
        "AGENT_BRIDGE_ACTION", "AGENT_BRIDGE_DRY_RUN", "AGENT_BRIDGE_FORCE",
        "AGENT_BRIDGE_CONFIG_DIR", "AGENT_BRIDGE_INSTALL_DIR",
        "AGENT_MCP_VALIDATED_CONTEXT", "AGENT_MCP_PAYLOAD_ROOT", "AGENT_MCP_ACTION",
        "AGENT_MCP_MARKETPLACE_ROOT",
        "BUDGET_GUIDANCE_ACTION", "BUDGET_GUIDANCE_FORCE", "BUDGET_GUIDANCE_INSTALL_DIR",
        "AGENT_DISPATCH_VALIDATED_CONTEXT", "AGENT_DISPATCH_PAYLOAD_ROOT",
        "AGENT_DISPATCH_ACTION", "AGENT_DISPATCH_DRY_RUN", "AGENT_DISPATCH_FORCE",
        "AGENT_DISPATCH_CONFIG_DIR", "AGENT_DISPATCH_INSTALL_DIR",
        "AGENT_DISPATCH_ROUTING_DIR", "AGENT_DISPATCH_RUN_DIR",
        "AGENT_DISPATCH_COMMAND_MODULE",
    ):
        result.pop(key, None)
    return result


def _inspect(
    payload: Path, runtime_root: Path, project: Path, *, installer_action: str = "provision",
) -> dict[str, Any]:
    """Normalize source-controlled validation failures without enclosing custody operations."""
    try:
        return _inspect_payload(payload, runtime_root, project, installer_action=installer_action)
    except ProvisionError:
        raise
    except (AttributeError, RuntimeError) as error:
        raise ProvisionError(f"owning source validation failed: {error}") from error


def _inspect_payload(
    payload: Path, runtime_root: Path, project: Path, *, installer_action: str = "provision",
) -> dict[str, Any]:
    """Run only in the isolated inspection/owned execution process."""
    sys.dont_write_bytecode = True
    if installer_action not in INSTALLER_ACTIONS:
        raise ProvisionError("unsupported owning installer action")
    payload = _path(payload, exists=True)
    runtime_root = _path(runtime_root)
    project = _path(project, exists=True)
    scripts = payload / "scripts"
    helper = scripts / "installation-context" / "installation_context.py"
    if not helper.is_file() or not (scripts / "installer_engine.py").is_file():
        raise ProvisionError("owning payload requires complete materialized installation helpers")
    manifest = json.loads((payload / "payload-invocation.json").read_text(encoding="utf-8"))
    identity = json.loads((payload / "plugin.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or not isinstance(identity, dict):
        raise ProvisionError("owning payload requires object-shaped installation declarations")
    plugin = identity.get("name")
    if not isinstance(plugin, str) or plugin not in RECIPES:
        raise ProvisionError("owning payload does not declare a supported fixed provision recipe")
    if installer_action == "stamp-provision" and plugin != "agent-ssh":
        raise ProvisionError("stamp-to-selected-snapshot provisioning requires SSH")
    if installer_action == "install" and plugin not in ("agent-logger", "agent-bridge", "budget-guidance"):
        raise ProvisionError("fixed install action requires Logger, Bridge or Budget")
    prefix = RECIPES[plugin]
    if plugin == "agent-bridge" and any(not (scripts / name).is_file() for name in BRIDGE_HELPERS):
        raise ProvisionError("Bridge first use requires its complete materialized installation helpers")
    if plugin == "agent-mcp" and any(not (scripts / name).is_file() for name in MCP_HELPERS):
        raise ProvisionError("MCP first use requires its complete materialized installation helpers")
    if plugin == "agent-mcp" and (
        manifest.get("installerLifecycle") is not True
        or manifest.get("inProcessCatalog") is not True
        or manifest.get("windowsCatalogShim") != "cmd"
    ):
        raise ProvisionError("MCP first use requires its native installer lifecycle and CMD catalog")
    if plugin == "agent-dispatch":
        if (
            any(not (scripts / name).is_file() for name in DISPATCH_HELPERS)
            or not (payload / "src/agent_dispatch/windows-scheduling.ps1").is_file()
            or (
                os.path.lexists(runtime_root / "action-controls.json")
                and not (scripts / "action_controls.py").is_file()
            )
        ):
            raise ProvisionError("Dispatch first use requires its complete materialized installation helpers")
        if "AGENT_DISPATCH_INSTALLATION_CONFIG" in os.environ:
            raise ProvisionError("Dispatch first use requires its default installation policy")
        if any(key in os.environ for key in DISPATCH_SMOKE_KEYS):
            raise ProvisionError("Dispatch first use does not support installer smoke controls")
        if manifest.get("installerLifecycle") is not True or manifest.get("windowsCatalogShim") != "cmd":
            raise ProvisionError("Dispatch first use requires its native lifecycle and CMD catalog declaration")
    if plugin == "agent-bridge" and sys.platform.startswith("linux"):
        for tool in ("xargs", "seq"):
            if shutil.which(tool) is None:
                raise ProvisionError(f"Bridge first use requires native tool: {tool}")
    no_self = prefix + "_NO_SELFPROVISION"
    if plugin == "budget-guidance":
        if (
            manifest.get("schema") != "copilot-extensions.payload-invocation"
            or type(manifest.get("version")) is not int or manifest["version"] != 1
            or manifest.get("command") != plugin or manifest.get("module") != "budget_guidance"
            or manifest.get("runtimeRoot") != ".budget-guidance"
            or manifest.get("pythonLauncher") != "uv"
            or not isinstance(manifest.get("bootstrapPython"), str)
            or re.fullmatch(r"3\.\d+\.\d+", manifest["bootstrapPython"], flags=re.ASCII) is None
            or manifest.get("installer") != "install"
            or manifest.get("installerLifecycle") is not True
            or manifest.get("noSelfProvisionEnv") != no_self
            or any(key in manifest for key in (
                "installationContext", "provisionMode", "payloadDispatcher", "commands",
            ))
        ):
            raise ProvisionError("Budget first use requires its fixed V1 installation declaration")
        if (
            runtime_root != Path.home() / ".budget-guidance"
            or payload.parent.parent != Path.home() / ".copilot" / "installed-plugins"
            or payload.name != plugin
        ):
            raise ProvisionError("Budget first use requires its canonical installed payload and default legacy root")
    elif (
        manifest.get("schema") != "copilot-extensions.payload-invocation"
        or type(manifest.get("version")) is not int or manifest["version"] != 2
        or (plugin != "agent-logger" and manifest.get("command") != plugin)
        or manifest.get("installationContext") != "required"
        or (plugin != "agent-logger" and manifest.get("provisionMode", "snapshot") != (
            "snapshot" if plugin in ("agent-ssh", "agent-codespaces") else "direct"
        ))
        or manifest.get("installer", "install") != ("init" if plugin == "agent-mcp" else "install")
        or manifest.get("noSelfProvisionEnv") != no_self
    ):
        raise ProvisionError("owning payload does not declare the fixed provision recipe")
    if plugin == "agent-logger":
        if any(not (scripts / name).is_file() for name in ("command_binding.py", "command_lifecycle.py")):
            raise ProvisionError("Logger first use requires its canonical lifecycle helpers")
        commands = manifest.get("commands")
        if (
            manifest.get("plugin") != plugin or manifest.get("installerLifecycle") is not True
            or any(key in manifest for key in ("command", "module", "provisionMode"))
            or not isinstance(commands, list)
            or any(not isinstance(item, dict) for item in commands)
            or tuple((item.get("command"), item.get("module")) for item in commands) != LOGGER_COMMANDS
        ):
            raise ProvisionError("Logger first use requires its fixed six-command lifecycle declaration")
    if os.environ.get(no_self) or (plugin == "agent-pull-requests" and no_self in os.environ):
        raise ProvisionError("owning plugin self-provisioning is disabled")
    if prefix + "_PINNED_CONTEXT" in os.environ:
        raise ProvisionError("pinned identity reads require a prepared owning runtime")
    if plugin in ("agent-ssh", "agent-codespaces", "agent-logger", "agent-bridge", "agent-mcp", "agent-dispatch"):
        label = {"agent-ssh": "SSH", "agent-codespaces": "CodeSpaces", "agent-logger": "Logger",
                 "agent-bridge": "Bridge", "agent-mcp": "MCP", "agent-dispatch": "Dispatch"}[plugin]
        if (
            (plugin != "agent-logger" and manifest.get("module") != plugin.replace("-", "_"))
            or manifest.get("legacyRuntimeRoot") != "." + plugin
            or manifest.get("payloadRootEnv") != prefix + "_PAYLOAD_ROOT"
            or manifest.get("payloadDispatcher") != {
                "posix": "scripts/runtime-gate.sh", "windows": "scripts/runtime-gate.ps1",
            }
        ):
            raise ProvisionError(f"{label} first use requires its declared native runtime gate")
    if plugin in ("agent-codespaces", "agent-logger", "agent-bridge", "agent-mcp", "agent-dispatch") and (
        prefix + "_INSTALLATION_ID" in os.environ
        or runtime_root != Path.home() / ("." + plugin)
        or not (
            payload.parent.parent == Path.home() / ".copilot" / "installed-plugins"
            and payload.name == plugin
            or plugin in ("agent-logger", "agent-bridge") and installer_action == "provision"
            and payload.parent == runtime_root / "snapshots"
        )
    ):
        raise ProvisionError(
            f"{label} first use requires its canonical installed payload and default legacy root"
        )
    if plugin in ("agent-pull-requests", "agent-ssh", "agent-logger", "agent-bridge"):
        label = {"agent-ssh": "SSH", "agent-logger": "Logger",
                 "agent-bridge": "Bridge",
                 "agent-pull-requests": "Pull Requests"}[plugin]
        installed = (
            payload.parent.parent == Path.home() / ".copilot" / "installed-plugins"
            and (plugin == "agent-pull-requests" or payload.name == plugin)
        )
        snapshot = payload.parent == runtime_root / "snapshots"
        if runtime_root != Path.home() / ("." + plugin) or not (installed or snapshot):
            raise ProvisionError(
                f"{label} first use requires its canonical installed payload or selected legacy snapshot"
            )
        if snapshot:
            receipt_path = _path(payload / "snapshot-provenance.json")
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            if not isinstance(receipt, dict) or receipt.get("schema") != (
                "copilot-extensions.legacy-snapshot-source"
            ):
                raise ProvisionError(f"{label} first use requires canonical selected snapshot provenance")

    sys.path.insert(0, str(scripts))
    import installer_engine as engine
    import versioned_runtime as runtime
    import versioned_runtime_source as runtime_source

    try:
        roots = engine._package_roots(payload)
    except (AttributeError, RuntimeError) as error:
        raise ProvisionError(f"owning source dependencies refused: {error}") from error
    if any(not root.is_relative_to(payload) for root in roots):
        raise ProvisionError("first-use provisioning requires a self-contained owning payload")
    digest = runtime.fingerprint_source(engine._source_files(roots))
    selected_source = None
    if plugin == "agent-bridge" and payload.parent == runtime_root / "snapshots":
        package_version = identity.get("version")
        if not isinstance(package_version, str) or not package_version:
            raise ProvisionError("Bridge selected snapshot requires its package version")
        selected_source = runtime_source.read_source_identity(
            payload, package_version, plugin=plugin,
        )
        if selected_source is None or selected_source.runtime_version != payload.name:
            raise ProvisionError("Bridge first use requires its source-qualified selected snapshot")
    spec = importlib.util.spec_from_file_location("_first_use_installation_context", helper)
    if spec is None or spec.loader is None:
        raise ProvisionError("owning installation helper is unavailable")
    primitive = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = primitive
    spec.loader.exec_module(primitive)
    environment = _environment(payload)
    profile = Path.home()
    arguments = dict(
        payload_root=payload, plugin_id=plugin, project_root=project,
        environment=environment, copilot_home=profile / ".copilot",
    )
    source = primitive.resolve_payload_source(**arguments)
    resolution = primitive.resolve_runtime_deployment(
        **arguments, legacy_root=runtime_root, durable_home=profile / ".copilot-extensions",
    )
    selected_root = resolution["runtimeRoot"] or resolution["legacy"]["root"]
    if (
        resolution["status"] != "ready"
        or resolution["actualMode"] != "legacy"
        or Path(selected_root) != runtime_root
        or resolution["deployment"]["allowPluginPublication"] is not True
    ):
        raise ProvisionError("owning installation does not permit plugin publication")
    if runtime.fingerprint_source(engine._source_files(roots)) != digest:
        raise ProvisionError("owning source changed during provision admission")
    return {
        "schema": "copilot-extensions.owning-plugin-provision", "version": PROTOCOL,
        "plugin": plugin, "payload": str(payload), "runtime_root": str(runtime_root),
        "project": str(project), "input_hash": digest,
        "source": source["source"], "source_fingerprint": source["sourceFingerprint"],
        "marketplace_id": source["marketplaceId"],
        "mode": resolution["actualMode"], "environment": resolution["environment"],
        "context": resolution["context"],
        "install_generation": resolution["installGeneration"],
        **({"runtime_source": selected_source.document()} if selected_source is not None else {}),
        **({"installer_action": installer_action} if installer_action != "provision" else {}),
    }


def inspect(
    payload: Path, runtime_root: Path, project: Path, *, installer_action: str = "provision",
    caller_owned: bool = False,
) -> dict[str, Any]:
    """Read canonical owning-source admission without mutating either installation."""
    if installer_action not in INSTALLER_ACTIONS:
        raise ProvisionError("unsupported owning installer action")
    payload, runtime_root, project = (
        _path(payload, exists=True), _path(runtime_root), _path(project, exists=True),
    )
    argv, imports = core.runtime_command(
        "update_driver.first_use", [
            "_inspect", "--payload", str(payload), "--runtime-root", str(runtime_root),
            "--project", str(project), "--installer-action", installer_action,
        ],
    )
    if caller_owned:
        from agent_procutil.owned_process import run_caller_owned

        result = run_caller_owned(
            list(argv), env={**_environment(payload), **imports}, cwd=project,
            timeout=60, max_stdout_bytes=65536, max_stderr_bytes=65536,
        )
    else:
        result = subprocess.run(
            argv, executable=argv[0], env={**_environment(payload), **imports}, cwd=project,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
            timeout=60, **no_window_kwargs(),
        )
    if result.returncode != 0:
        raise ProvisionError("owning source/publication admission failed:\n" + result.stderr)
    document: object = json.loads(result.stdout)
    if not isinstance(document, dict):
        raise ProvisionError("owning source/publication admission did not return an object")
    return document


def execution_contract() -> dict[str, Any]:
    """This imported generation's support, not a declaration for the native bootstrap fronts."""
    return {
        "contract": "copilot-extensions.first-use-execution", "revision": 1,
        "capabilities": ["foreground-finite-v1"], "scope": "python-provision-only",
        "entrypoint": "update_driver.first_use foreground",
        "foundation": "preexisting-required",
    }


def _dispatch_foundation_context(root: Path) -> dict[str, str]:
    operation = core.foundation_status(root=root)
    if operation is None or operation.state != "completed":
        return {}
    from .foundation_inputs import FoundationInputError
    from .foundation_linux import prerequisite_environment

    bootstrap = root / "bootstrap" / operation.operation_id
    try:
        return prerequisite_environment(bootstrap, path=os.environ.get("PATH", ""))
    except (OSError, FoundationInputError) as error:
        raise ProvisionError("Dispatch foundation prerequisites are unavailable or invalid") from error


def _prepare(
    payload: Path, runtime_root: Path, project: Path, *, root: Path | None = None,
    expected_source: str | None = None, client_only: bool = False,
    installer_action: str = "provision", foreground: bool = False,
) -> tuple[core.RequestSpec, core.TrustedRunner]:
    if ENVIRONMENT_KEY in os.environ or participant_environment():
        raise ProvisionError("nested first-use submission is unsupported; retain the current installation owner")
    if type(client_only) is not bool:
        raise ProvisionError("client-only selection must be a boolean")
    if installer_action not in INSTALLER_ACTIONS:
        raise ProvisionError("unsupported owning installer action")
    if client_only and installer_action != "provision":
        raise ProvisionError("client-only selection requires the provision action")
    if os.name != "nt" and not sys.platform.startswith("linux"):
        raise ProvisionError("native plugin provision execution is not qualified on this platform")
    execution_root = core._root(root)
    for installation in (Path(payload), Path(runtime_root)):
        if execution_root.is_relative_to(installation) or installation.is_relative_to(execution_root):
            raise ProvisionError("execution root must be separate from owning payload and installation")
    admission = (
        inspect(payload, runtime_root, project, installer_action=installer_action, caller_owned=True)
        if foreground else inspect(payload, runtime_root, project, installer_action=installer_action)
    )
    if client_only and admission["plugin"] != "agent-vault":
        raise ProvisionError("client-only selection is unsupported by the owning installer")
    if expected_source is not None and admission["source_fingerprint"] != expected_source:
        raise ProvisionError("owning source differs from native first-use admission")
    encoded = json.dumps(admission, sort_keys=True, separators=(",", ":"))
    argv, imports = core.runtime_command(
        "update_driver.first_use", [
            "_execute", "--root", str(execution_root), "--admission", encoded,
            *(("--client-only",) if client_only else ()),
        ],
    )
    context_keys = {
        "agent-vault": CONTEXT_KEYS,
        "agent-pull-requests": PULL_REQUESTS_CONTEXT_KEYS,
        "agent-ssh": SSH_CONTEXT_KEYS,
        "agent-codespaces": CODESPACES_CONTEXT_KEYS,
        "agent-logger": LOGGER_CONTEXT_KEYS,
        "agent-bridge": BRIDGE_CONTEXT_KEYS,
        "agent-mcp": MCP_CONTEXT_KEYS,
        "budget-guidance": BUDGET_CONTEXT_KEYS,
        "agent-dispatch": DISPATCH_CONTEXT_KEYS,
    }[admission["plugin"]]
    context = {key: os.environ[key] for key in context_keys if key in os.environ}
    if admission["plugin"] == "agent-dispatch" and sys.platform.startswith("linux"):
        context.update(_dispatch_foundation_context(execution_root))
    context["COPILOT_PLUGIN_ROOT"] = str(payload)
    return (
        core.RequestSpec(
            "owning-plugin-provision",
            argv=(
                ("--installer-action", installer_action) if installer_action != "provision" else
                ("--client-only",) if client_only else ()
            ) + (("--execution-contract", FOREGROUND_CONTRACT) if foreground else ()),
            source=encoded, cwd=str(project),
            context=tuple(context.items()),
        ),
        core.TrustedRunner(
            argv, str(project), env=tuple(imports.items()), context_keys=context_keys,
        ),
    )


def enqueue(
    payload: Path, runtime_root: Path, project: Path, *, root: Path | None = None,
    expected_source: str | None = None, client_only: bool = False,
    installer_action: str = "provision",
) -> core.Request:
    """Preserve the legacy queued lifetime until its callers explicitly migrate."""
    spec, runner = _prepare(
        payload, runtime_root, project, root=root, expected_source=expected_source,
        client_only=client_only, installer_action=installer_action,
    )
    return core.enqueue(spec, runner=runner, root=root, coalesce_running=True)


def foreground(
    payload: Path, runtime_root: Path, project: Path, *, execution_contract: str,
    root: Path | None = None, expected_source: str | None = None,
    client_only: bool = False, installer_action: str = "provision",
    on_admitted: Callable[[core.Request], None] | None = None,
) -> core.Request:
    """Run one fixed provision operation in an already available receiving runtime."""
    if execution_contract != FOREGROUND_CONTRACT:
        raise ProvisionError("unsupported required first-use execution contract")
    spec, runner = _prepare(
        payload, runtime_root, project, root=root, expected_source=expected_source,
        client_only=client_only, installer_action=installer_action, foreground=True,
    )
    return core.run_explicit(spec, runner=runner, root=root, on_admitted=on_admitted)


def _execute(admission: dict[str, Any], *, root: Path, client_only: bool = False) -> int:
    custody = borrowed_custody(root=root)
    if custody is None:
        raise ProvisionError("plugin provisioning requires live installation custody")
    with custody, custody.execution_scope():
        payload = Path(admission["payload"])
        runtime_root = Path(admission["runtime_root"])
        installer_action = admission.get("installer_action", "provision")
        selected_snapshot = admission["plugin"] in ("agent-logger", "agent-bridge") and (
            payload.parent == runtime_root / "snapshots"
        )
        label = {"agent-logger": "Logger", "agent-bridge": "Bridge"}.get(admission["plugin"])
        if client_only and (
            installer_action != "provision" or admission["plugin"] != "agent-vault"
        ):
            raise ProvisionError("client-only selection requires the Vault provision action")
        try:
            current = _inspect(
                payload, runtime_root, Path(admission["project"]), installer_action=installer_action,
            )
            if current != admission:
                raise ProvisionError("owning provision source or installation changed after acceptance")
            custody.assert_owned()
            import installer_engine as engine

            # Reuse the canonical complete-input copier under this request's custody.
            # Keep these files: native publication may retain a source path into them.
            legacy_stage = admission["plugin"] in {
                "agent-pull-requests", "agent-ssh", "agent-codespaces", "agent-logger",
                "agent-bridge",
                "agent-mcp",
                "budget-guidance",
                "agent-dispatch",
            }
            inputs = _path(
                runtime_root / ".install-stage" if legacy_stage
                else root / "provision-inputs"
            )
            create_queue_directory(inputs, exist_ok=True)
            destination = inputs / custody.request_id
            if legacy_stage:
                # Keep legacy staging reapers off this live, queue-owned native tree.
                destination = inputs / f"{custody.request_id}-{os.getpid()}" / admission["plugin"]
            try:
                frozen = engine.freeze_inputs(payload, destination)
            except RuntimeError as error:
                if not selected_snapshot:
                    raise
                raise ProvisionError(f"selected {label} snapshot freeze validation failed: {error}") from error
            if frozen.payload_hash != admission["input_hash"] or _inspect(
                payload, runtime_root, Path(admission["project"]), installer_action=installer_action,
            ) != admission:
                raise ProvisionError("owning source or installation changed while freezing provision inputs")
        except (ProvisionError, OSError, ValueError, ImportError, SyntaxError) as error:
            if not selected_snapshot:
                raise
            # No installer has started; this new recipe can certify a settled refusal.
            custody.assert_owned()
            print(f"Selected {label} source refused before installer execution: {error}", file=sys.stderr)
            return 1
        custody.assert_owned()
        environment = _environment(payload)
        if admission["plugin"] == "agent-dispatch":
            for key in ("AGENT_DISPATCH_INSTALLATION_CONFIG", *DISPATCH_SMOKE_KEYS):
                environment.pop(key, None)
        # This trusted adapter, not ambient caller hints, attests the copied
        # source after queue authentication and full before/after verification.
        environment["COPILOT_PLUGIN_INSTALL_STAGED"] = "1"
        environment["COPILOT_PLUGIN_STAGED_FROM"] = str(payload)
        # Native installers can discover the executing retained interpreter even
        # when the original first-use caller had no Python on PATH.
        environment["PATH"] = os.pathsep.join(filter(None, (
            str(Path(sys.executable).parent), environment.get("PATH"),
        )))
        # These installers enter the native installer driver; without this live owner
        # it queues a child request behind this running one and waits on itself.
        if os.name == "nt" and installer_action in {"provision", "install"} and (
            admission["plugin"] in {"agent-bridge", "agent-mcp", "agent-vault", "agent-dispatch"}
        ):
            environment.update(participant_environment())
            environment["COPILOT_EXTENSIONS_NATIVE_INSTALLER"] = admission["plugin"]
        code = _run_installer(
            frozen.plugin, runtime_root, admission["project"], environment,
            "stamp" if installer_action == "stamp-provision" else installer_action,
            plugin_id=admission["plugin"], client_only=client_only,
        )
        if code != 0 or installer_action != "stamp-provision":
            return code
        custody.assert_owned()
        snapshot = _path(Path((runtime_root / "payload-dir").read_text(
            encoding="utf-8-sig",
        ).strip()), exists=True)
        selected = _inspect(snapshot, runtime_root, Path(admission["project"]))
        if snapshot.parent != runtime_root / "snapshots" or any(
            selected[key] != admission[key]
            for key in ("plugin", "source", "source_fingerprint", "marketplace_id")
        ) or _ssh_stamp_hash(frozen.plugin) != _ssh_stamp_hash(snapshot):
            raise ProvisionError("stamped snapshot differs from the accepted owning source")
        retained = engine.freeze_inputs(snapshot, destination.parent / "selected" / admission["plugin"])
        if retained.payload_hash != selected["input_hash"] or _inspect(
            snapshot, runtime_root, Path(admission["project"]),
        ) != selected:
            raise ProvisionError("selected snapshot changed while freezing provision inputs")
        custody.assert_owned()
        environment["COPILOT_PLUGIN_ROOT"] = str(snapshot)
        environment["COPILOT_PLUGIN_STAGED_FROM"] = str(snapshot)
        return _run_installer(
            retained.plugin, runtime_root, admission["project"], environment, "provision",
            plugin_id=admission["plugin"],
        )


def _ssh_stamp_hash(payload: Path) -> str:
    import installer_engine as engine
    import versioned_runtime as runtime

    # The canonical legacy stamp changes only these publication sidecars and
    # intentionally omits top-level tests; every other admitted byte must match.
    sidecars = {"snapshot-provenance.json", ".source-payload-path", ".snapshot-version"}
    files = tuple(
        path for path in engine._source_files(engine._package_roots(payload))
        if path.relative_to(payload).as_posix() not in sidecars
        and path.relative_to(payload).parts[0] != "tests"
    )
    return runtime.fingerprint_source(files)


def _run_installer(
    payload: Path, runtime_root: Path, project: str, environment: dict[str, str],
    installer_action: str, *, plugin_id: str, client_only: bool = False,
) -> int:
    installer = "init" if plugin_id == "agent-mcp" else "install"
    if os.name == "nt":
        native_shell = Path(os.environ["SystemRoot"]) / (
            "System32/WindowsPowerShell/v1.0/powershell.exe"
        )
        argv = [
            str(native_shell), "-NoLogo", "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-File", str(payload / "scripts" / f"{installer}.ps1"),
            installer_action, "-InstallDir", str(runtime_root),
            *(("-NoService",) if client_only else ()),
        ]
        if plugin_id == "agent-mcp" and installer_action == "provision":
            data = base64.b64encode(json.dumps({
                "payload": str(payload), "runtime": str(runtime_root),
            }).encode("utf-8")).decode("ascii")
            command = """
$ErrorActionPreference = 'Stop'
$c = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__CONFIG__')) | ConvertFrom-Json
function Write-Ok([string]$Text) { [Console]::Out.WriteLine($Text) }
function Write-Step([string]$Text) { [Console]::Out.WriteLine($Text) }
function Write-Fail([string]$Text) { [Console]::Error.WriteLine($Text) }
. (Join-Path $c.payload 'scripts\\installer-engine.ps1')
$uv = Ensure-Uv -InstallRoot $c.runtime
if (-not $uv) { throw 'Canonical MCP UV acquisition failed.' }
$env:PATH = [IO.Path]::GetDirectoryName($uv) + ';' + $env:PATH
& (Join-Path $c.payload 'scripts\\init.ps1') provision -InstallDir $c.runtime
exit $LASTEXITCODE
""".replace("__CONFIG__", data)
            argv = [
                str(native_shell), "-NoLogo", "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-Command", command,
            ]
    elif sys.platform.startswith("linux"):
        shell = shutil.which("bash")
        if shell is None:
            raise ProvisionError("native provision shell is unavailable")
        argv = [
            shell, str(payload / "scripts" / f"{installer}.sh"),
            installer_action, "--install-dir", str(runtime_root),
            *(("--no-service",) if client_only else ()),
        ]
        if plugin_id == "agent-mcp" and installer_action == "provision":
            command = """
set -eu
_step() { printf '%s\\n' "$*" >&2; }
_ok() { printf '%s\\n' "$*" >&2; }
_fail() { printf '%s\\n' "$*" >&2; }
source "$1/scripts/installer-engine.sh"
uv="$(ensure_uv "$2")" || exit "$?"
export PATH="$(dirname -- "$uv"):$PATH"
exec "$BASH" "$1/scripts/init.sh" provision --install-dir "$2"
"""
            argv = [shell, "-c", command, "mcp-first-use", str(payload), str(runtime_root)]
        elif plugin_id == "agent-dispatch" and installer_action == "provision":
            command = """
set -eu
source "$1/scripts/bootstrap-uv.sh"
resolve_uv_bootstrap_python "$1/scripts/installer-instance-python-version.txt" Prepare >/dev/null
exec "$BASH" "$1/scripts/install.sh" provision --install-dir "$2"
"""
            argv = [shell, "-c", command, "dispatch-first-use", str(payload), str(runtime_root)]
    else:
        raise ProvisionError("native plugin provision execution is not qualified on this platform")
    if plugin_id == "agent-logger":
        argv = [
            sys.executable, "-I", "-B", "-X", "utf8", str(payload / "scripts/command_binding.py"),
            "--payload-root", str(payload), "--plugin-id", "agent-logger",
            "--legacy-root", str(runtime_root),
            "--source-payload-root", environment["COPILOT_PLUGIN_STAGED_FROM"],
            "--project-root", project,
            *(("--deferred-runtime",) if installer_action == "stamp" else ()),
            "--run-lifecycle", "--", *argv,
        ]
    # The queue's existing owned process encloses this entire native tree.
    # The installer retains its staging, lifecycle and publication checks.
    return subprocess.call(
        argv, executable=argv[0], env=environment, cwd=project,
        stdin=subprocess.DEVNULL, **no_window_kwargs(),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("submit", "foreground", "_inspect"):
        command = commands.add_parser(action)
        command.add_argument("--payload", type=Path, required=True)
        command.add_argument("--runtime-root", type=Path, required=True)
        command.add_argument("--project", type=Path, required=True)
        command.add_argument("--installer-action", choices=INSTALLER_ACTIONS, default="provision")
        if action != "_inspect":
            command.add_argument("--root", type=Path)
            command.add_argument("--expected-source")
            command.add_argument("--client-only", action="store_true")
            if action == "submit":
                command.add_argument("--wait", action="store_true")
            else:
                command.add_argument(
                    "--execution-contract", required=True, choices=(FOREGROUND_CONTRACT,),
                )
    execute = commands.add_parser("_execute")
    execute.add_argument("--root", type=Path, required=True)
    execute.add_argument("--admission", required=True)
    execute.add_argument("--client-only", action="store_true")
    arguments = parser.parse_args()
    try:
        if arguments.action == "_inspect":
            print(json.dumps(_inspect(
                arguments.payload, arguments.runtime_root, arguments.project,
                installer_action=arguments.installer_action,
            ), sort_keys=True))
            return 0
        if arguments.action == "_execute":
            return _execute(
                json.loads(arguments.admission), root=arguments.root,
                client_only=arguments.client_only,
            )
        if arguments.action == "foreground":
            result = foreground(
                arguments.payload, arguments.runtime_root, arguments.project,
                execution_contract=arguments.execution_contract, root=arguments.root,
                expected_source=arguments.expected_source, client_only=arguments.client_only,
                installer_action=arguments.installer_action,
                on_admitted=lambda request: print(json.dumps({
                    "request_id": request.id, "state": request.state,
                }), flush=True),
            )
            if result.state != "completed" or result.exit_code is None:
                raise ProvisionError("foreground provision requires explicit identity-bound recovery")
            core.wait(result.id, root=arguments.root, output=sys.stderr)
            return result.exit_code
        request = enqueue(
            arguments.payload, arguments.runtime_root, arguments.project, root=arguments.root,
            expected_source=arguments.expected_source,
            client_only=arguments.client_only,
            installer_action=arguments.installer_action,
        )
        print(json.dumps({"request_id": request.id, "state": request.state}), flush=True)
        worker_argv, worker_env = core.runtime_command(
            "update_driver", ["worker", "--root", str(core._root(arguments.root))],
        )
        worker = core.ensure_worker(worker_argv, root=arguments.root, env=worker_env)
        if not arguments.wait:
            return 0
        result = core.wait(
            request.id, root=arguments.root, worker=worker, output=sys.stderr,
        )
        if result.state != "completed" or result.exit_code is None:
            raise ProvisionError("plugin provision request requires explicit recovery")
        return result.exit_code
    except (core.DriverError, OSError, ValueError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f"Owning plugin provision refused: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
