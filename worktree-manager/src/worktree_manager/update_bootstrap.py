"""Repair the validated incumbent engine before Manager orchestration."""
from __future__ import annotations

import os
import runpy
import shutil
import subprocess
import sys
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import TYPE_CHECKING, Any, cast

from agent_procutil import no_window_kwargs

if TYPE_CHECKING:
    from .runtime_source import ResolvedSource
    from update_telemetry.human import HumanOperation as _HumanOperation

HumanOperation: type[_HumanOperation] | None
try:
    from update_telemetry.human import HumanOperation as _HumanOperation, current_operation
except ImportError:  # older runtimes retain their original output
    HumanOperation = None
else:
    HumanOperation = _HumanOperation


@dataclass(frozen=True)
class _Installation:
    root: Path
    payload: Path
    identity: dict[str, Any]
    sdk: Path
    context_arguments: dict[str, Any] | None = None
    primitive: ModuleType | None = None
    artifact: Path | None = None
    source_pin: str | None = None
    source_snapshot: Path | None = None
    prepare_artifact_only: bool = False


@dataclass(frozen=True)
class _RefreshedSource:
    identity: dict[str, Any]
    payload: Path
    context: str | None = None
    artifact: Path | None = None


@dataclass(frozen=True)
class _LegacyOwnerSelection:
    payload: Path
    binding: dict[str, Any] | None


@dataclass(frozen=True)
class RepairResult:
    exit_code: int
    environment: dict[str, str] | None = field(default=None, repr=False)


@dataclass(frozen=True)
class PreparedUpdate:
    arguments: list[str]
    fresh_manager: bool = False
    exit_code: int = 0
    environment: dict[str, str] | None = field(default=None, repr=False)


def prepare_update(
    rest: list[str], *, runtime_source: ResolvedSource | None = None,
) -> PreparedUpdate:
    """Consume only the private bootstrap prefix before ordinary orchestration."""
    if rest[:1] != ["--repair-engine"]:
        return PreparedUpdate(rest)
    scope = HumanOperation("update/manager/engine_repair") if HumanOperation else nullcontext()
    with scope as human:
        if len(rest) < 2:
            message = "Update repair requires its fresh source checkout."
            if human is not None:
                human.progress(message, state="failed")
            else:
                print(message, file=sys.stderr)
            prepared = PreparedUpdate(rest, True, 2)
        else:
            repaired = _repair_installation(
                Path(rest[1]),
                **({"runtime_source": runtime_source} if runtime_source is not None else {}),
            )
            prepared = PreparedUpdate(rest[2:], True, repaired.exit_code, repaired.environment)
        if human is not None:
            human.complete(
                "done" if prepared.exit_code == 0 else "failed", f"exit {prepared.exit_code}",
            )
        return prepared


def _resolve_publication_sdk(source: Path, fresh_script: Path) -> Path:
    """Resolve the directory carrying ``scripts/command_binding.py`` independently of ``fresh_script``."""
    from . import dual_layout

    dual_layout.check_ordinary_path(source)
    candidates: list[Path] = [
        source / "apps" / "worktrees",
        source / "plugins" / "agent-worktrees",
        fresh_script.parent.parent,
    ]
    seen: set[Path] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        if not candidate.exists() and not dual_layout.is_link_or_reparse_point(candidate):
            continue
        dual_layout.check_ordinary_path(candidate, root=source)
        binding = candidate / "scripts" / "command_binding.py"
        if not binding.exists() and not dual_layout.is_link_or_reparse_point(binding):
            continue
        dual_layout.check_ordinary_path(binding, root=source)
        if binding.is_file():
            return candidate
    raise RuntimeError("Fresh bootstrap publication SDK (scripts/command_binding.py) is unavailable")


def _policy_sdk(
    source: Path,
) -> tuple[Path, Path, dict[str, Any], dict[str, Any], ModuleType]:
    from . import dual_layout
    from .core_install import install_script

    fresh_script = install_script(source)
    if fresh_script is None:
        raise RuntimeError("Fresh bootstrap engine installer is unavailable")
    sdk = _resolve_publication_sdk(source, fresh_script)
    policy = source / "worktree-manager/scripts/update_entry.py"
    if (
        dual_layout.is_link_or_reparse_point(policy)
        or not policy.is_file()
        or policy.resolve() != policy.absolute()
    ):
        raise RuntimeError("Fresh bootstrap publication reader is unavailable or indirect")
    helper = runpy.run_path(str(policy))
    api, primitive = helper["_publication_api"](sdk)
    return fresh_script, sdk, helper, api, primitive


def _scope_identity(
    receipt: dict[str, Any], activation: dict[str, Any], environment: dict[str, Any],
) -> dict[str, Any]:
    return {
        "owner": {
            "sourceFingerprint": receipt["sourceFingerprint"], "pluginId": "agent-worktrees",
            "mode": "namespaced", "runtimeRoot": receipt["pluginRoot"],
            "environment": environment,
        },
        "context": receipt["installReceipt"],
        "namespaceGeneration": receipt["namespaceGeneration"],
        "installGeneration": receipt["generation"],
        "activationGeneration": activation["activationGeneration"],
    }


def _legacy_owner_selection(
    helper: dict[str, Any], primitive: ModuleType, root: Path,
) -> _LegacyOwnerSelection:
    path = root / "deploy-manifest.json"
    helper["_ordinary"](path)
    manifest = primitive.read_deployment_manifest(path)
    if (
        not isinstance(manifest, dict) or manifest.get("schema_version") != 3
        or manifest.get("service") != "agent-worktrees"
    ):
        raise RuntimeError("Engine repair has no captured incumbent ownership")
    previous = manifest.get("commandBinding")
    if previous is None:
        source = manifest.get("source")
        locator = source.get("path") if isinstance(source, dict) else None
        if not isinstance(locator, str) or not locator or not Path(locator).is_absolute():
            raise RuntimeError("Engine repair has no captured incumbent ownership")
        payload = Path(locator)
        helper["_ordinary"](payload)
        return _LegacyOwnerSelection(payload, None)
    if (
        not isinstance(previous, dict)
        or not isinstance(previous.get("sourceFingerprint"), str)
        or not isinstance(previous.get("payloadRoot"), str)
    ):
        raise RuntimeError("Engine repair captured source identity is incomplete")
    return _LegacyOwnerSelection(Path(previous["payloadRoot"]), previous)


def _legacy_binding(
    helper: dict[str, Any], api: dict[str, Any], primitive: ModuleType,
    root: Path, environment: dict[str, str],
) -> dict[str, Any]:
    selected = _legacy_owner_selection(helper, primitive, root)
    if selected.binding is not None:
        return selected.binding
    query = dict(environment)
    query.pop("COPILOT_PLUGIN_ROOT", None)
    return cast(dict[str, Any], api["publish_legacy_binding"](
        primitive, payload_root=selected.payload, plugin_id="agent-worktrees",
        legacy_root=root, environment=query,
    ))


def _refresh_source(
    source: Path, environment: dict[str, str], *, independent: bool = False,
    lease_stack: ExitStack | None = None,
) -> _RefreshedSource:
    """Validate captured ownership before rehydrating missing or damaged source bytes."""
    from .engine_origin import (
        refresh_registered_origin,
        select_registered_origin,
        verified_standing_mirror_payload_for_origin,
    )

    _script, _sdk, helper, api, primitive = _policy_sdk(source)
    current_environment, profile = primitive._current_environment(
        environment=environment, os_profile=None, platform=None, wsl_distro=None,
    )
    home = Path(profile)
    copilot_home = Path(environment.get("COPILOT_HOME") or home / ".copilot")
    installed = copilot_home / "installed-plugins"
    context = environment.get("COPILOT_EXTENSIONS_CONTEXT", "").strip()
    marketplace = None
    previous = None
    if context:
        path = Path(context)
        if not path.is_absolute() or len(path.parents) < 5:
            raise RuntimeError("Engine repair context must name a canonical installation receipt")
        durable = path.parents[4]
        receipt = primitive.validate_context_receipt(
            path, durable, expected_plugin_id="agent-worktrees", environment=environment,
        )
        root = Path(receipt["pluginRoot"])
        activation = primitive._activation_result(
            plugin_root=root, durable_home=durable, marketplace_id=receipt["marketplaceId"],
            plugin_id="agent-worktrees", current_environment=current_environment,
            legacy_root=home / ".agent-worktrees",
        )
        if (
            activation["state"] != "valid" or activation["actualMode"] != "namespaced"
            or activation["runtimeRoot"] != str(root)
            or activation["installGeneration"] != receipt["generation"]
        ):
            raise RuntimeError("Engine repair context has no current local activation")
        fingerprint = receipt["sourceFingerprint"]
        marketplace = receipt["marketplaceId"]
        hint = Path(receipt["payloadRoot"])
        expected = _scope_identity(receipt, activation, current_environment)
    else:
        root = home / ".agent-worktrees"
        attributable = environment.get("AGENT_WORKTREES_PAYLOAD_ROOT", "")
        if attributable and Path(attributable).is_relative_to(installed):
            hint, fingerprint = Path(attributable), None
        else:
            legacy = _legacy_owner_selection(helper, primitive, root)
            previous, hint = legacy.binding, legacy.payload
            fingerprint = previous["sourceFingerprint"] if previous is not None else None
            if previous is None and not hint.is_relative_to(installed):
                query = dict(environment)
                query.pop("COPILOT_PLUGIN_ROOT", None)
                provenance = primitive.resolve_payload_source(
                    payload_root=hint, plugin_id="agent-worktrees", environment=query,
                )
                fingerprint = provenance["sourceFingerprint"]
                marketplace = provenance["marketplaceId"]
    payload_hint = hint if hint.is_relative_to(installed) else None
    origin = select_registered_origin(
        primitive, copilot_home=copilot_home, plugin_id="agent-worktrees",
        source_fingerprint=fingerprint, marketplace_id=marketplace, payload_hint=payload_hint,
        environment=environment,
    )
    if not context:
        durable = home / ".copilot-extensions"
        cell_root = (
            durable / "marketplaces" / origin.provenance["marketplaceId"]
            / "plugins/agent-worktrees"
        )
        activation = primitive._activation_result(
            plugin_root=cell_root, durable_home=durable,
            marketplace_id=origin.provenance["marketplaceId"], plugin_id="agent-worktrees",
            current_environment=current_environment, legacy_root=root,
        )
        if activation["state"] == "valid" and activation["actualMode"] == "namespaced":
            context = activation["context"]
            receipt = primitive.validate_context_receipt(
                context, durable, expected_plugin_id="agent-worktrees",
                expected_marketplace_id=origin.provenance["marketplaceId"],
                environment=environment,
            )
            if receipt["sourceFingerprint"] != origin.provenance["sourceFingerprint"]:
                raise RuntimeError("Automatic engine context belongs to another source")
            hint = Path(receipt["payloadRoot"])
            expected = _scope_identity(receipt, activation, current_environment)
            root = Path(receipt["pluginRoot"])
        else:
            if activation["state"] not in {"missing", "valid"}:
                raise RuntimeError("Engine repair automatic activation is stale, invalid or foreign")
            if previous is None:
                previous = _legacy_binding(helper, api, primitive, root, environment)
            wanted = api["_legacy_receipt"](
                origin.provenance, {"runtimeRoot": str(root), "environment": current_environment},
            )
            if {key: value for key, value in previous.items() if key != "payloadRoot"} != {
                key: value for key, value in wanted.items() if key != "payloadRoot"
            }:
                raise RuntimeError("Engine repair source, installation or environment identity differs")
            expected = _identity(_Installation(root, origin.payload, wanted, _sdk))
    helper["_ordinary"](root / "bin")
    if (root / "bin").exists() and not (root / "bin").is_dir():
        raise RuntimeError("Engine runtime bin is not an ordinary directory")
    if independent and context:
        raise RuntimeError("Prepared-source engine repair requires an authorized legacy installation")
    if context:
        pre_allowed = [origin.payload]
        mirror_candidate = verified_standing_mirror_payload_for_origin(
            primitive, origin, environment=environment,
        )
        if mirror_candidate is not None:
            pre_allowed.append(mirror_candidate)
        if not any(primitive.paths_equal(hint, cand) for cand in pre_allowed):
            raise RuntimeError(
                "Engine repair scoped receipt payload does not match the registered cache "
                "or verified mirror payload"
            )
    import inspect

    refresh_kwargs: dict[str, Any] = {"environment": environment}
    if lease_stack is not None:
        params = inspect.signature(refresh_registered_origin).parameters
        if "lease_stack" in params or any(
            param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
        ):
            refresh_kwargs["lease_stack"] = lease_stack
    refreshed = refresh_registered_origin(primitive, origin, **refresh_kwargs)
    cache_payload = Path(refreshed.get("payloadRoot") or origin.payload)
    raw_artifact = refreshed.get("artifactRoot")
    refreshed_artifact = Path(raw_artifact) if isinstance(raw_artifact, str) and raw_artifact else None
    if context:
        allowed_payloads = [cache_payload]
        if refreshed_artifact is not None:
            allowed_payloads.append(refreshed_artifact)
        matched_payload = next(
            (cand for cand in allowed_payloads if primitive.paths_equal(hint, cand)),
            None,
        )
        if matched_payload is None:
            raise RuntimeError(
                "Engine repair scoped receipt payload does not match the registered cache "
                "or verified mirror payload"
            )
        refreshed_payload = matched_payload
    else:
        refreshed_payload = cache_payload
    return _RefreshedSource(expected, refreshed_payload, context or None, refreshed_artifact)


def _scoped_incumbent(
    sdk: Path, helper: dict[str, Any], primitive: ModuleType,
    environment: dict[str, str], context: str, home: Path, refreshed_payload: Path,
    *, artifact: Path | None = None,
) -> _Installation:
    path = Path(context)
    if not path.is_absolute() or len(path.parents) < 5:
        raise RuntimeError("Engine repair context must name a canonical installation receipt")
    durable = path.parents[4]
    receipt = primitive.validate_context_receipt(
        path, durable, expected_plugin_id="agent-worktrees", environment=environment,
        expected_payload_root=refreshed_payload,
    )
    payload = Path(receipt["payloadRoot"])
    helper["_ordinary"](payload)
    query = dict(environment)
    query.pop("COPILOT_PLUGIN_ROOT", None)
    arguments: dict[str, Any] = {
        "payload_root": payload, "plugin_id": "agent-worktrees",
        "legacy_root": home / ".agent-worktrees", "context": path,
        "durable_home": durable, "environment": query,
    }
    if artifact is not None and not primitive.paths_equal(payload, artifact):
        helper["_ordinary"](artifact)
        arguments["source_payload_root"] = artifact
    identity, validated = primitive._runtime_publication_identity(arguments)
    root = Path(validated["pluginRoot"])
    helper["_ordinary"](root / "bin")
    if (root / "bin").exists() and not (root / "bin").is_dir():
        raise RuntimeError("Scoped engine runtime bin is not an ordinary directory")
    return _Installation(root, payload, identity, sdk, arguments, primitive)


def _incumbent(
    source: Path, environment: dict[str, str], refreshed_payload: Path,
    *, artifact: Path | None = None,
) -> _Installation:
    """Read existing source/installation ownership with the fresh policy SDK."""
    fresh_script, sdk, helper, api, primitive = _policy_sdk(source)
    _, profile = primitive._current_environment(
        environment=environment, os_profile=None, platform=None, wsl_distro=None,
    )
    home = Path(profile)
    context = environment.get("COPILOT_EXTENSIONS_CONTEXT", "").strip()
    if context:
        return _scoped_incumbent(
            sdk, helper, primitive, environment, context, home, refreshed_payload,
            artifact=artifact,
        )
    root = home / ".agent-worktrees"
    helper["_ordinary"](root / "bin")
    if (root / "bin").exists() and not (root / "bin").is_dir():
        raise RuntimeError("Engine runtime bin is not an ordinary directory")
    payload = refreshed_payload if refreshed_payload.is_dir() else (artifact or refreshed_payload)
    helper["_ordinary"](payload)
    install_source = artifact if artifact is not None else payload
    helper["_ordinary"](install_source)
    from . import dual_layout

    script = dual_layout.resolve_install_entrypoint(
        install_source, "agent-worktrees", platform_name="win32" if os.name == "nt" else "linux",
    )
    if script is None:
        script = install_source / "scripts" / fresh_script.name
    helper["_ordinary"](script)
    if not script.is_file():
        raise RuntimeError("Refreshed engine payload has no supported native installer")
    query = dict(environment)
    query.pop("COPILOT_PLUGIN_ROOT", None)
    receipt = api["publish_legacy_binding"](
        primitive, payload_root=payload, plugin_id="agent-worktrees",
        legacy_root=root, environment=query,
    )
    previous = _legacy_binding(helper, api, primitive, root, environment)
    if {key: value for key, value in previous.items() if key != "payloadRoot"} != {
        key: value for key, value in receipt.items() if key != "payloadRoot"
    }:
        raise RuntimeError("Engine repair current legacy source owner differs")
    if (
        receipt["pluginId"] != "agent-worktrees" or receipt["mode"] != "legacy"
        or Path(receipt["runtimeRoot"]) != root
    ):
        raise RuntimeError("Validated engine publication names another installation")
    return _Installation(root, payload, receipt, sdk)


def _identity(installation: _Installation) -> dict[str, Any]:
    if installation.context_arguments is not None:
        return installation.identity
    return {
        key: installation.identity[key]
        for key in (
            "installationId", "pluginId", "mode", "runtimeRoot", "sourceFingerprint", "environment",
        )
    }


def _wait(command: list[str], environment: dict[str, str], cwd: Path) -> int:
    """Do not kill the admitting lifecycle parent before its native child settles."""
    with subprocess.Popen(
        command, env=environment, cwd=cwd,
        stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr, **no_window_kwargs(),
    ) as process:
        interrupted = False
        while True:
            try:
                rc = process.wait()
                break
            except KeyboardInterrupt:
                interrupted = True
        if interrupted:
            raise KeyboardInterrupt
        return rc


def _invoke(installation: _Installation, action: str, environment: dict[str, str]) -> int:
    """The supported CLI validates ownership, mints a capability, and holds custody."""
    from update_driver import participant_environment
    from . import dual_layout
    from .update_bootstrap_python import prepare

    artifact = installation.artifact or installation.payload
    plat: dual_layout.PlatformKind = "win32" if os.name == "nt" else "linux"
    resolved_entry = (
        dual_layout.resolve_install_entrypoint(artifact, "agent-worktrees", platform_name=plat)
        if artifact.is_dir()
        else None
    )
    script = resolved_entry or (artifact / "scripts" / ("install.ps1" if os.name == "nt" else "install.sh"))
    source_argument = None
    if installation.source_snapshot is not None:
        from .runtime_source_repair import engine_installer

        script, source_argument = engine_installer(
            artifact, "windows" if os.name == "nt" else "posix", prepared=True,
        )
    if os.name == "nt":
        host = shutil.which("pwsh") or shutil.which("powershell.exe")
        if host is None:
            raise RuntimeError("PowerShell is required for engine repair")
        native = [
            host, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
            str(script), action,
            "-InstallDir", str(installation.root),
        ]
        if installation.context_arguments is not None:
            native += ["-BootstrapPython", str(Path(
                getattr(sys, "_base_executable", sys.executable),
            ).resolve())]
    else:
        host = shutil.which("bash")
        if host is None:
            raise RuntimeError("Bash is required for engine repair")
        native = [
            host, str(script), action,
            "--install-dir", str(installation.root),
        ]
        if installation.context_arguments is not None:
            native += ["--runtime-publication-python", str(Path(
                getattr(sys, "_base_executable", sys.executable),
            ).resolve())]
    if (
        action == "update" and installation.context_arguments is None
        and not (installation.root / "bin").is_dir()
    ):
        native.append(
            "-ProvisionMissingRuntime" if os.name == "nt" else "--provision-missing-runtime"
        )
    if installation.source_snapshot is not None:
        if source_argument is None:
            raise RuntimeError("Prepared engine installer argument is unavailable")
        native += [source_argument, str(installation.source_snapshot)]
    base = str(Path(getattr(sys, "_base_executable", sys.executable)).resolve())
    command = [
        base, "-I", "-S", "-B", "-X", "utf8",
        str(installation.sdk / "scripts/command_binding.py"),
        "--payload-root", str(installation.sdk),
        "--source-payload-root", str(installation.payload),
        "--plugin-id", "agent-worktrees", "--legacy-root", str(installation.root),
        "--project-root", str(Path.cwd()),
        "--run-lifecycle", "--managed-deployment", "--", *native,
    ]
    child = {**environment, **participant_environment()}
    # Ownership locators retain the incumbent even when a separate prepared
    # artifact supplies the native installer and frozen build inputs.
    child["COPILOT_PLUGIN_ROOT"] = str(installation.payload)
    child["COPILOT_PLUGIN_STAGED_FROM"] = str(installation.payload)
    if installation.source_pin is not None:
        from .runtime_source_repair import PIN_ENV

        child[PIN_ENV] = installation.source_pin
        child["COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT"] = str(Path.cwd())
        child["AGENT_WORKTREES_TARGETED_UPDATE"] = "1"
    child["PATH"] = str(Path(base).parent) + os.pathsep + child.get("PATH", "")
    prepare_targets = (
        (artifact,) if installation.prepare_artifact_only
        else dict.fromkeys((installation.payload, artifact))
    )
    for payload in prepare_targets:
        prepared = prepare(payload, child, _wait)
        if prepared:
            return prepared
    if installation.context_arguments is not None:
        if installation.primitive is None:
            raise RuntimeError("Scoped repair has no canonical publication SDK")
        pub_source = installation.context_arguments.get("source_payload_root")
        pub_env = (
            {**child, "COPILOT_EXTENSIONS_RUNTIME_PUBLICATION_SOURCE": str(pub_source)}
            if pub_source is not None
            else child
        )
        with installation.primitive.runtime_publication_lease(
            **installation.context_arguments,
        ) as patch:
            return _wait(native, {**pub_env, **patch}, artifact if installation.artifact is not None else installation.payload)
    return _wait(command, child, artifact)


def _install_repaired_engine_footprint(
    footprint: Path, environment: dict[str, str], *, deadline: float,
) -> RepairResult:
    from . import application_footprints, footprint_migration_shims
    from .self_install import current_version

    home = Path.home()
    apps_root = home / ".copilot-extensions" / "apps"
    applications = application_footprints.plan(
        footprint, apps_root, selected=("agent-worktrees",),
    )
    if len(applications) != 1 or applications[0].name != "agent-worktrees":
        raise RuntimeError("Prepared application footprint does not contain agent-worktrees")
    selected = application_footprints.select_generation(
        applications[0], current_version(apps_root / "agent-worktrees"), deadline=deadline,
    )
    application_footprints.install((selected,), stage=False, deadline=deadline)
    if not (apps_root / "agent-worktrees" / "current-version").is_file():
        raise RuntimeError("Application engine repair did not select current-version")
    footprint_migration_shims.install(home)
    return RepairResult(0, environment)


def _repair_local_application_engine(
    leased_target: Path, commit: str, environment: dict[str, str], *, deadline: float,
) -> RepairResult:
    """Repair ``agent-worktrees`` on the ``new`` footprint from a leased local-promotion folder."""
    import tempfile

    from .runtime_source_prepare import prepare_local_footprint, preparer
    from .self_install import default_root

    staging_parent = default_root().absolute() / "runtime-sources" / "prepared"
    staging_parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="engine-repair-", dir=staging_parent) as staging:
        footprint = prepare_local_footprint(
            preparer(), leased_target, Path(staging) / "output", commit=commit,
            applications=("agent-worktrees",), deadline=deadline, environment=environment,
        )
        return _install_repaired_engine_footprint(footprint, environment, deadline=deadline)


def _repair_application_engine(
    runtime_source: ResolvedSource, environment: dict[str, str],
) -> RepairResult:
    """Repair ``agent-worktrees`` on the ``new`` application footprint."""
    import tempfile
    import time

    from .runtime_source_prepare import prepare_footprint, preparer
    from .self_install import default_root

    staging_parent = default_root().absolute() / "runtime-sources" / "prepared"
    staging_parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + 1800.0
    with tempfile.TemporaryDirectory(prefix="engine-repair-", dir=staging_parent) as staging:
        footprint = prepare_footprint(
            preparer(), runtime_source, Path(staging) / "output",
            applications=("agent-worktrees",), deadline=deadline, environment=environment,
        )
        return _install_repaired_engine_footprint(footprint, environment, deadline=deadline)


def _promoted_override_suppressed(environment: dict[str, str], *, home: Path) -> bool:
    """True when an isolated COPILOT_HOME should not inherit the ambient host override file."""
    from . import promoted_footprint

    if environment.get(promoted_footprint.OVERRIDE_ENV, "").strip():
        return False
    raw_copilot_home = environment.get("COPILOT_HOME", "").strip()
    if not raw_copilot_home:
        return False
    return os.path.normcase(os.path.realpath(Path(raw_copilot_home).expanduser())) != (
        os.path.normcase(os.path.realpath(home / ".copilot"))
    )


def _promoted_legacy_engine_payload(
    leased_target: Path, metadata: dict[str, Any], *, deadline: float,
) -> Path:
    """Resolve and validate ``agent-worktrees`` inside a leased local-promotion marketplace."""
    from . import promoted_footprint

    marketplace_dir = promoted_footprint.promoted_marketplace_dir(leased_target, metadata)
    if (
        marketplace_dir is None
        and leased_target.resolve() != Path(metadata["root"]).resolve()
    ):
        gen_meta = promoted_footprint.validate_promoted_directory(
            leased_target, deadline=deadline,
        )
        marketplace_dir = promoted_footprint.promoted_marketplace_dir(leased_target, gen_meta)
    if marketplace_dir is None:
        raise promoted_footprint.PromotedFootprintError(
            f"Local promoted footprint lacks a materialized marketplace_dir: {leased_target}"
        )
    manifest_file = next(
        (
            marketplace_dir / rel
            for rel in promoted_footprint._MARKETPLACE_JSON_CANDIDATES
            if (marketplace_dir / rel).exists() or (marketplace_dir / rel).is_symlink()
        ),
        None,
    )
    if manifest_file is None:
        raise promoted_footprint.PromotedFootprintError(
            f"Promoted marketplace is missing marketplace.json: {marketplace_dir}"
        )
    parsed = promoted_footprint._read_ordinary_json(manifest_file, label="marketplace.json")
    plugins = parsed.get("plugins")
    if not isinstance(plugins, list):
        raise promoted_footprint.PromotedFootprintError(
            f"Promoted marketplace.json has invalid plugins list: {manifest_file}"
        )
    resolved_market = marketplace_dir.resolve()
    for entry in plugins:
        if not isinstance(entry, dict) or entry.get("name") != "agent-worktrees":
            continue
        raw_source = entry.get("source")
        if not isinstance(raw_source, str) or not raw_source:
            break
        source_rel = PurePosixPath(raw_source)
        parts = tuple(part for part in source_rel.parts if part != ".")
        if source_rel.is_absolute() or any(part == ".." for part in source_rel.parts) or not parts:
            break
        plugin_dir = marketplace_dir.joinpath(*parts)
        promoted_footprint._ordinary(plugin_dir)
        if not plugin_dir.is_dir() or not plugin_dir.resolve().is_relative_to(resolved_market):
            break
        from . import dual_layout

        plat: dual_layout.PlatformKind = "win32" if os.name == "nt" else "linux"
        script = dual_layout.resolve_install_entrypoint(
            plugin_dir, "agent-worktrees", platform_name=plat,
        ) or (plugin_dir / "scripts" / ("install.ps1" if os.name == "nt" else "install.sh"))
        promoted_footprint._ordinary(script)
        if not script.is_file():
            raise promoted_footprint.PromotedFootprintError(
                f"Promoted agent-worktrees payload is missing native installer: {script}"
            )
        return plugin_dir.resolve()
    raise promoted_footprint.PromotedFootprintError(
        f"Promoted marketplace does not provide an installable agent-worktrees plugin: {marketplace_dir}"
    )


def _raise_walk_error(error: OSError) -> None:
    raise error


def _copy_ordinary_tree(source: Path, destination: Path) -> None:
    """Copy a directory tree strictly as ordinary files and directories (rejecting symlinks/errors)."""
    from . import promoted_footprint

    promoted_footprint._ordinary(source)
    destination.mkdir(parents=True, exist_ok=False)
    for root_str, dirnames, filenames in os.walk(
        source, followlinks=False, onerror=_raise_walk_error
    ):
        rel = Path(root_str).relative_to(source)
        target_dir = destination / rel
        for dirname in dirnames:
            src_dir = Path(root_str) / dirname
            promoted_footprint._ordinary(src_dir)
            (target_dir / dirname).mkdir(parents=True, exist_ok=True)
        for filename in filenames:
            src_file = Path(root_str) / filename
            promoted_footprint._ordinary(src_file)
            if not src_file.is_file():
                raise promoted_footprint.PromotedFootprintError(
                    f"Promoted agent-worktrees payload contains non-ordinary file: {src_file}"
                )
            shutil.copy2(src_file, target_dir / filename)


def _prepare_local_promoted_engine(
    promoted_payload: Path,
    metadata: dict[str, Any],
    *,
    staging_dir: Path,
) -> tuple[Path, str]:
    """Stage a source-qualified copy of the promoted engine payload with transaction pin."""
    import json
    from .runtime_source_repair import qualify_engine
    from .self_install import _runtime_installer

    manifest = metadata.get("manifest")
    commit = manifest.get("source_commit") if isinstance(manifest, dict) else None
    tree = manifest.get("source_tree") if isinstance(manifest, dict) else None
    if not isinstance(commit, str) or not commit or not isinstance(tree, str) or not tree:
        raise ValueError("Local promoted-footprint manifest is missing source_commit or source_tree")
    staged = staging_dir / "agent-worktrees"
    _copy_ordinary_tree(promoted_payload, staged)
    runtime_source = _runtime_installer().runtime_source
    source_file = staged / runtime_source.SOURCE_FILE
    if source_file.exists() or source_file.is_symlink():
        source_file.unlink()
    package_version = runtime_source.payload_package_version(staged, "agent-worktrees")
    digest = runtime_source.assembly_hash(staged)
    rt_ver = runtime_source.runtime_version(package_version, commit, digest)
    identity = runtime_source.SourceIdentity(
        "agent-worktrees", package_version, commit, tree, digest, rt_ver,
    )
    source_file.write_text(
        json.dumps(identity.document(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    observed = runtime_source.read_source_identity(
        staged, package_version, plugin="agent-worktrees",
    )
    if observed is None or observed.document() != identity.document():
        raise ValueError("Staged local promoted engine payload failed source-identity validation")
    qualify_engine(staged)
    pin = json.dumps(
        {"runtime_source": observed.document(), "runtime_version": observed.runtime_version},
        sort_keys=True,
    )
    return staged, pin


def _repair_installation(
    source: Path, *, runtime_source: ResolvedSource | None = None,
    prepared_source: Any = None,
) -> RepairResult:
    """Restore only the attributable installation, using its owning source."""
    environment = dict(os.environ)
    try:
        import tempfile
        import time
        from . import application_footprints, promoted_footprint
        from .runtime_source_config import RuntimeSource, configured_source, require_marketplace
        from .runtime_source_update import effective_selection

        with ExitStack() as lease_stack:
            if prepared_source is not None and runtime_source is not None:
                raise ValueError("Engine repair accepts only one explicit source selection")
            if prepared_source is not None:
                if environment.get("COPILOT_EXTENSIONS_CONTEXT"):
                    raise ValueError("Prepared-source repair requires an authorized legacy installation")
            elif runtime_source is None:
                if (
                    not environment.get("COPILOT_EXTENSIONS_CONTEXT")
                    and application_footprints.install_footprint() == "new"
                ):
                    from .runtime_source_prepare import preparer, resolve_leased_promoted_override

                    tool_path: Path | None
                    try:
                        tool_path = preparer()
                    except ValueError:
                        tool_path = None
                    deadline = time.monotonic() + 1800.0
                    leased_override = lease_stack.enter_context(
                        resolve_leased_promoted_override(
                            tool_path, env=environment, deadline=deadline,
                        )
                    )
                    if leased_override is not None and leased_override[1].get("kind") == "local-promotion":
                        folder, metadata, leased_target = leased_override
                        pinned_env = {**environment, promoted_footprint.OVERRIDE_ENV: str(folder)}
                        return _repair_local_application_engine(
                            leased_target,
                            metadata["manifest"]["source_commit"],
                            pinned_env,
                            deadline=deadline,
                        )
                require_marketplace()
            elif effective_selection(configured_source()) != runtime_source.selection:
                override = promoted_footprint.resolve_promoted_footprint_override(env=environment)
                if (
                    override is None
                    or override[1].get("kind") != "promoted-checkout"
                    or runtime_source.selection != RuntimeSource("exact", repo=str(override[0]), ref=override[1]["commit"])
                ):
                    raise ValueError("Runtime source policy changed before engine repair")
                environment = {**environment, promoted_footprint.OVERRIDE_ENV: str(override[0])}
            if (
                runtime_source is not None
                and not environment.get("COPILOT_EXTENSIONS_CONTEXT")
                and application_footprints.install_footprint() == "new"
            ):
                return _repair_application_engine(runtime_source, environment)
            import inspect

            refresh_source_kwargs: dict[str, Any] = (
                {"independent": True}
                if runtime_source is not None or prepared_source is not None
                else {}
            )
            refresh_source_params = inspect.signature(_refresh_source).parameters
            if "lease_stack" in refresh_source_params or any(
                param.kind == inspect.Parameter.VAR_KEYWORD
                for param in refresh_source_params.values()
            ):
                refresh_source_kwargs["lease_stack"] = lease_stack
            refreshed = _refresh_source(source, environment, **refresh_source_kwargs)
            expected = refreshed.identity
            if refreshed.context is not None:
                environment["COPILOT_EXTENSIONS_CONTEXT"] = refreshed.context
            incumbent_kwargs: dict[str, Any] = (
                {"artifact": refreshed.artifact} if refreshed.artifact is not None else {}
            )
            selected = _incumbent(source, environment, refreshed.payload, **incumbent_kwargs)
            if _identity(selected) != expected:
                raise RuntimeError("Engine installation/source identity changed during acquisition")
            artifact = refreshed.artifact
            pin = None
            verify_source_pin = False
            if runtime_source is not None:
                from .runtime_source_repair import prepare_engine

                artifact, pin = prepare_engine(runtime_source)
                verify_source_pin = True
            elif (
                prepared_source is None
                and refreshed.context is None
                and not environment.get("COPILOT_EXTENSIONS_CONTEXT")
                and not _promoted_override_suppressed(environment, home=Path.home())
                and promoted_footprint.resolve_promoted_footprint_override_path(env=environment) is not None
            ):
                from .runtime_source_prepare import preparer, resolve_leased_promoted_override
                from .self_install import default_root

                deadline = time.monotonic() + 1800.0
                leased_override = lease_stack.enter_context(
                    resolve_leased_promoted_override(
                        preparer(), env=environment, deadline=deadline, require_lease=True,
                    )
                )
                if leased_override is not None and leased_override[1].get("kind") == "local-promotion":
                    folder, metadata, leased_target = leased_override
                    promoted_aw = _promoted_legacy_engine_payload(
                        leased_target, metadata, deadline=deadline,
                    )
                    staging_parent = default_root().absolute() / "runtime-sources" / "prepared"
                    staging_parent.mkdir(parents=True, exist_ok=True)
                    staging_dir = Path(
                        lease_stack.enter_context(
                            tempfile.TemporaryDirectory(
                                prefix="promoted-engine-repair-", dir=staging_parent,
                            )
                        )
                    )
                    artifact, pin = _prepare_local_promoted_engine(
                        promoted_aw, metadata, staging_dir=staging_dir,
                    )
                    environment = {**environment, promoted_footprint.OVERRIDE_ENV: str(folder)}
                    verify_source_pin = True
            current = _incumbent(source, environment, refreshed.payload, **incumbent_kwargs)
            if _identity(current) != expected:
                raise RuntimeError("Engine installation/source identity changed during repair")
            if artifact is not None:
                current = replace(
                    current, artifact=artifact, source_pin=pin,
                    prepare_artifact_only=refreshed.artifact is not None and artifact == refreshed.artifact,
                )
            if prepared_source is not None:
                prepared_source.validate("agent-worktrees", current.sdk, environment)
                current = replace(
                    current, artifact=prepared_source.payload, source_pin=prepared_source.identity,
                    source_snapshot=prepared_source.install_source,
                )
            rc = _invoke(current, "update", environment)
            if rc:
                return RepairResult(rc)
            if not (current.root / "bin").is_dir():
                raise RuntimeError("Engine update returned success without its runtime bin")
            if verify_source_pin:
                from .runtime_source_repair import verify_engine

                verify_engine(current.root, current.source_pin)
            if prepared_source is not None and prepared_source.deployed_version(
                current.root, current.sdk,
            ) != prepared_source.version:
                raise ValueError("Engine repair did not select its complete native source generation")
            return RepairResult(0, environment)
    except (OSError, ValueError, RuntimeError, ImportError, SyntaxError) as error:
        message = f"Engine repair refused: {error}"
        human = current_operation() if HumanOperation else None
        if human is not None:
            human.progress(message, state="failed")
        else:
            print(message, file=sys.stderr)
        return RepairResult(1)


def repair_engine(source: Path) -> int:
    """The exit-only repair entry for callers that do not continue orchestration."""
    return _repair_installation(source).exit_code
