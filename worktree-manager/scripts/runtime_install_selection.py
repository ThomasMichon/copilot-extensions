"""Read-only source identity and selected-profile reuse for Manager installation."""

from __future__ import annotations

import json
import re
import shutil
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

import installer_engine as engine
import versioned_runtime as runtime
import versioned_runtime_source as runtime_source

if TYPE_CHECKING:
    from worktree_manager.self_install import SelfInstallResult


@contextmanager
def selection_workspace(inputs: Path, *, can_release: Callable[[], bool] | None = None) -> Iterator[Path]:
    workspace = Path(tempfile.mkdtemp(prefix="manager-selection-", dir=inputs))
    try:
        yield workspace
    except BaseException:
        print(f"Manager selection evidence retained: {workspace}", file=sys.stderr, flush=True)
        raise
    else:
        if can_release is None or can_release():
            shutil.rmtree(workspace)


def selector_text(data: bytes) -> str | None:
    try:
        return data.decode("utf-8").strip() or None
    except UnicodeError:
        return None


def source_digest(payload: Path) -> str:
    return str(runtime.fingerprint_source(engine._source_files(engine._package_roots(payload))))


@contextmanager
def prepared_manager_inputs(snapshot: Path) -> Iterator[tuple[Any, dict[str, Any]]]:
    """Retain the complete source/profile through the existing Manager lifecycle."""
    from install_source import _member, manager_inputs

    with manager_inputs(snapshot) as (selected, wheels):
        installed = {row[0] for row in wheels.distributions}
        local = tuple(sorted(
            engine._package_name(path) for path in engine._package_roots(selected.payload)
            if engine._package_name(path) in installed
        ))
        options: dict[str, Any] = {"wheel_inputs": wheels, "local_packages": local}
        if "application" in selected.project:
            options["application"] = _member(snapshot, selected.project["application"])
        yield selected, options


def base_python() -> Path:
    return Path(getattr(sys, "_base_executable", sys.executable)).resolve(strict=True)


def selected_version(root: Path, marker: str = "current-version") -> str | None:
    """Read ordinary old selection, never follow an unsafe historical name."""
    selector = root / marker
    if runtime._is_link(selector):
        raise ValueError(f"Manager selector is indirect: {selector}")
    try:
        selected = selector.read_text(encoding="utf-8").strip()
        runtime._validate_dev_previous_version(selected)
    except (OSError, ValueError):
        return None
    slot = runtime.version_dir(root, selected)
    return selected if not runtime._is_link(slot) and slot.is_dir() else None


def require_legacy_repair_target(root: Path) -> None:
    from update_entry import manager_slot_is_application, manager_slot_package

    current = selected_version(root)
    python = runtime.resolve_python(root)
    effective = python.relative_to(root / "versions").parts[0] if python is not None else None
    versions = {current, effective}
    if effective is None or effective != current:
        versions.add(selected_version(root, "last-known-good"))
    for version in filter(None, versions):
        slot = runtime.version_dir(root, version)
        if manager_slot_is_application(slot, manager_slot_package(slot)):
            raise RuntimeError("Manager application recovery requires prepared application inputs")


def source_install_selection(
    payload: Path, version: str, selected: Path | None,
    *, wheel_inputs: Any = None, local_packages: tuple[str, ...] | None = None,
) -> tuple[str, bool]:
    """Resolve requested source identity without constructing or publishing."""
    identity = runtime_source.read_source_identity(payload, version, plugin="worktree-manager")
    if wheel_inputs is not None:
        if identity is None:
            raise ValueError("Manager source wheels require an attributed source identity")
        wheel_inputs.verify()
        receipt = wheel_inputs.receipt()
        generation = identity.runtime_version + ".profile." + receipt["lock_id"][7:23]
        reused = _source_profile_reuse(payload, identity, selected)
        return generation, (
            reused is not None and reused[0].receipt() == receipt
            and reused[1] == tuple(sorted(local_packages or ()))
        )
    if identity is None:
        return version, True
    if _source_profile_reuse(payload, identity, selected) is not None:
        return str(identity.runtime_version), True
    if selected is None or not (
        selected.name == identity.runtime_version
        or selected.name.startswith(identity.runtime_version + ".repair.")
    ):
        return str(identity.runtime_version), False
    matches = not runtime._is_link(selected) and runtime.is_complete(selected.parent.parent, selected.name)
    if matches:
        try:
            matches = runtime_source.read_source_identity(
                selected / "payload", version, plugin="worktree-manager",
            ) == identity
        except (OSError, ValueError, TypeError):
            matches = False
    return str(identity.runtime_version), bool(matches)


def _source_profile_reuse(
    payload: Path, identity: Any, selected: Path | None,
) -> tuple[Any, tuple[str, ...]] | None:
    """Qualify an existing closed-wheel generation, never construct from a receipt."""
    if selected is None or re.fullmatch(
        re.escape(identity.runtime_version) + r"\.profile\.[0-9a-f]{16}(?:\.repair\.[0-9a-f]{32})?",
        selected.name,
    ) is None:
        return None
    root = selected.parent.parent
    if runtime._is_link(selected) or not runtime.is_complete(root, selected.name):
        return None
    packages = engine._package_roots(payload)
    package_names = tuple(engine._package_name(package) for package in packages)
    source_files = engine._source_files(packages)
    reader = runtime._runtime_component("versioned_runtime_construction")
    try:
        if runtime_source.read_source_identity(
            selected / "payload", identity.package_version, plugin="worktree-manager",
        ) != identity:
            return None
        record = reader.read_completion(
            selected / ".runtime-input-origins.json",
            object_pairs_hook=runtime._unique_object_pairs_hook,
        )
        if not isinstance(record, dict) or record.get("schema") != "installer-engine.frozen-input-origins":
            raise ValueError("source profile has no constructor origins")
        if type(record.get("version")) is not int or record["version"] != 2:
            raise ValueError("source profile has unsupported constructor origins")
        reuse = engine.WheelReuseInputs(
            selected.name,
            json.dumps(record["wheel_inputs"], sort_keys=True, separators=(",", ":"), allow_nan=False),
            time.monotonic() + 30,
        )
        receipt = reuse.receipt()
        profile = receipt["binding"]
        if (
            profile.get("component") != "worktree-manager" or profile.get("mode") != "source"
            or profile.get("release") != {
                "identity": "source:" + identity.source_commit,
                "sha256": "sha256:" + identity.assembly_hash,
            }
            or re.fullmatch(
                re.escape(identity.runtime_version + ".profile." + receipt["lock_id"][7:23])
                + r"(?:\.repair\.[0-9a-f]{32})?", selected.name,
            ) is None
        ):
            raise ValueError("source profile differs from its selected source/generation")
        expected_local = tuple(sorted(
            name for name in package_names if name in receipt["distributions"]
        ))
        if record.get("local_packages") != list(expected_local):
            raise ValueError("source profile differs from its local package selection")
    except (OSError, ValueError, TypeError, KeyError):
        return None
    construction = engine._wheel_construction_hash(
        engine._construction_hash(source_files, (), expected_local), reuse,
    )
    if not runtime.is_complete(root, selected.name, expect_hash=construction):
        return None
    return reuse, expected_local


def stage_application(
    root: Path, slot: Path, version: str, unchanged: Callable[[], None],
) -> SelfInstallResult:
    """Prove readiness while the caller retains qualified application inputs."""
    from worktree_manager.runtime_stage import probe
    from worktree_manager.self_install import SelfInstallResult

    probe(root)
    unchanged()
    return SelfInstallResult(
        version=version, action="staged", root=str(root), slot=str(slot), marker=slot.name,
    )


def verify_stage_readiness(
    root: Path, ready: engine.ReadyCandidate, *,
    wheel_inputs: Any = None, timeout: float = 60,
    child_options: dict[str, Any] | None = None,
) -> None:
    """Probe the installed app under the candidate's existing retained custody."""
    from runtime_install_environment import installation_child_options

    root = root.resolve()
    if ready.slot.parent != root / "versions":
        raise RuntimeError("Manager staging candidate belongs to another installation")
    python = runtime.slot_python(root, ready.slot.name)
    if python is None:
        raise RuntimeError("Manager staging candidate has no interpreter")
    inputs = engine.FrozenInputs(
        ready.frozen_plugin, engine._package_roots(ready.frozen_plugin), ready.payload_hash,
        wheel_inputs=wheel_inputs,
    )
    opts: dict[str, Any] = (
        dict(installation_child_options()) if child_options is None else child_options
    )
    env_val = opts.get("env")
    env: dict[str, str] | None = env_val if isinstance(env_val, dict) else None
    result = engine._child(
        [
            str(python), "-I", "-S", "-B", "-X", "utf8",
            str(ready.slot / ".runtime-bootstrap" / "runtime_launcher.py"),
            "-m", "worktree_manager.runtime_stage", "--root", str(root),
        ],
        inputs=inputs, descriptor=ready.descriptor, timeout=timeout,
        cwd=root, candidate=ready.slot, environment=env,
    )
    record = json.loads(result.stdout)
    if (
        not isinstance(record, dict) or type(record.get("version")) is not int
        or record.get("ready") is not True or record != {
            "schema": "copilot-extensions.manager-stage-readiness", "version": 1,
            "generation": ready.slot.name, "ready": True,
        }
    ):
        raise RuntimeError("Manager staging candidate returned no exact readiness result")


def _dual_layout_entry_resolvers() -> tuple[Callable[..., Any], Callable[..., Any]]:
    """Load dual-layout source/entrypoint resolvers even if ``update_entry`` was stubbed in tests."""
    import importlib.util

    module = sys.modules.get("update_entry")
    resolve_source = getattr(module, "resolve_domain_source", None) if module is not None else None
    resolve_entry = getattr(module, "resolve_install_entrypoint", None) if module is not None else None
    if callable(resolve_source) and callable(resolve_entry):
        return resolve_source, resolve_entry
    helper_path = Path(__file__).resolve().with_name("update_entry.py")
    spec = importlib.util.spec_from_file_location("_runtime_install_update_entry", helper_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load dual-layout resolvers from {helper_path}")
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded.resolve_domain_source, loaded.resolve_install_entrypoint


def resolve_repair_engine_source(payload: Path) -> tuple[object | None, Path | None]:
    """Resolve the sibling dual-layout engine source and entrypoint for ``--repair-update``."""
    source_root = payload.parent
    if not source_root.is_dir():
        return None, None
    resolve_domain_source, resolve_install_entrypoint = _dual_layout_entry_resolvers()
    source = resolve_domain_source(source_root, "agent-worktrees")
    entrypoint = resolve_install_entrypoint(source_root, "agent-worktrees")
    return source, entrypoint


def admit_repair_engine_source(
    payload: Path,
    *,
    expected: tuple[object | None, Path | None] | None = None,
) -> tuple[Path, tuple[object | None, Path | None]]:
    """Resolve and validate the sibling dual-layout checkout root for ``--repair-engine``."""
    source_root = payload.parent
    resolved = resolve_repair_engine_source(payload)
    if expected is not None and resolved != expected:
        raise RuntimeError("Manager repair engine source changed during construction")
    source, entrypoint = resolved
    if source is not None:
        source_path = getattr(source, "path", None)
        if not isinstance(source_path, Path) or source_path.parents[1] != source_root:
            raise RuntimeError(f"Repair engine source escaped checkout root: {source_path}")
        return source_path.parents[1], resolved
    if entrypoint is not None and not entrypoint.is_relative_to(source_root):
        raise RuntimeError(f"Repair engine entrypoint escaped checkout root: {entrypoint}")
    return source_root, resolved
