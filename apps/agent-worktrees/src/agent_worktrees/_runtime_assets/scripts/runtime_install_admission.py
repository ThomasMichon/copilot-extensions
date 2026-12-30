"""Invocation-local Worktrees admission under the retained tooling interpreter."""
from __future__ import annotations

from dataclasses import asdict
from importlib.util import find_spec
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
from types import ModuleType
from urllib.parse import urlsplit
from typing import TYPE_CHECKING, Any, Protocol, TypedDict, cast

if TYPE_CHECKING:
    from contextlib import AbstractContextManager
    from installer_engine import FrozenInputs
    from installer_packaging_seed import SeedLimits
    from installer_wheel_acquisition import AcquisitionLimits
    from installer_wheel_inputs import WheelLimits
    from runtime_source_authentication import AuthenticatedSource
    from runtime_source_build import SourceRuntimeInputs
    from runtime_artifact_inputs import ArtifactRuntimeInputs


class RuntimeInputOptions(TypedDict):
    installation: dict[str, Any]
    uv: str
    python: Path
    acquisition_limits: AcquisitionLimits
    wheel_limits: WheelLimits
    max_snapshot_bytes: int
    deadline: float

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import runtime_input_verifier as verification
from runtime_install_governance import InstallationRefused, SourceDescriptorOptions, ordinary_profile_route


def _activate() -> None:
    toolkit = SCRIPTS.parent / "_runtime_admission"
    if not toolkit.is_dir():
        toolkit = SCRIPTS / "_runtime_admission"
    entry = toolkit / "__init__.py"
    try:
        for path, is_expected_kind in ((toolkit, stat.S_ISDIR), (entry, stat.S_ISREG)):
            info = path.lstat()
            if not is_expected_kind(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise InstallationRefused("Worktrees cold admission toolkit is redirected")
    except OSError as error:
        raise InstallationRefused("Worktrees cold admission toolkit is unavailable") from error
    sys.path.insert(0, str(toolkit.parent))
    spec = find_spec("_runtime_admission")
    if spec is None or spec.origin is None or Path(spec.origin) != entry:
        raise InstallationRefused("Worktrees cold admission toolkit is unavailable")
    import _runtime_admission

    _runtime_admission.activate()


class _FrozenProcessEngine(Protocol):
    def _procutil(self, inputs: FrozenInputs) -> ModuleType: ...


def _frozen_process_owner(engine: ModuleType, payload: Path) -> ModuleType:
    """Use the selected engine's loader for the separately retained distribution."""
    inputs = engine.FrozenInputs(payload, engine._package_roots(payload), "")
    return cast(_FrozenProcessEngine, engine)._procutil(inputs)


def _producer(origin: AuthenticatedSource) -> tuple[Path, str]:
    acquired = origin.acquired
    if acquired is None or acquired.commit != origin.identity.source_commit:
        raise InstallationRefused("Admission requires the original held source acquisition")
    if acquired.selection.branch != "main":
        raise InstallationRefused("Ordinary admission requires the promoted source channel")
    locator = acquired.selection.repo
    match = re.fullmatch(r"git@github\.com:([^/]+/[^/]+?)(?:\.git)?", locator)
    if match is not None:
        repository = match[1]
    else:
        parsed = urlsplit(locator)
        if (
            parsed.scheme not in ("https", "ssh") or parsed.hostname != "github.com"
            or parsed.password is not None or parsed.query or parsed.fragment
            or parsed.port is not None
        ):
            raise InstallationRefused("Ordinary release admission requires its GitHub producer")
        repository = parsed.path.strip("/").removesuffix(".git")
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) is None:
        raise InstallationRefused("Acquired source has an invalid GitHub producer")
    return acquired.checkout, repository


def install_ordinary_profile(
    *, installation: dict[str, Any], policy: dict[str, Any], uv: Path, base_python: Path,
    expected_source_identity: dict[str, Any] | None, wait_timeout: float, child_timeout: float,
    frontend: dict[str, str] | None, recover_adopted_manager: bool,
) -> dict[str, Any]:
    if not expected_source_identity:
        raise InstallationRefused("Standalone Worktrees profile installation requires an attributed frontend source")
    _activate()
    from installer_packaging_seed import SeedLimits
    from installer_wheel_acquisition import AcquisitionLimits
    from installer_wheel_inputs import WheelLimits

    return run(
        installation=installation, uv=uv, base_python=base_python, deadline=time.monotonic() + 600,
        seed_limits=SeedLimits(16 << 20, 128 << 20, 64 << 20),
        acquisition_limits=AcquisitionLimits(
            max_packages=200, max_requests=1000, max_redirects=10, max_candidates_per_project=4096,
            max_index_bytes=16 << 20, max_total_metadata_bytes=64 << 20,
            max_wheel_bytes=128 << 20, max_closure_bytes=512 << 20, max_temporary_bytes=2 << 30,
        ),
        wheel_limits=WheelLimits(128 << 20, 1 << 30, 128 << 20, 16 << 20, 100000, 10000, 4 << 20),
            max_subject_bytes=1 << 20, max_lock_bytes=16 << 20, max_snapshot_bytes=2 << 30,
        wait_timeout=wait_timeout, child_timeout=child_timeout, frontend=frontend,
        expected_source_identity=expected_source_identity, expected_policy=policy,
        recover_adopted_manager=recover_adopted_manager,
    )


def run(
    *, installation: dict[str, Any], uv: Path, base_python: Path, deadline: float,
    seed_limits: SeedLimits, acquisition_limits: AcquisitionLimits, wheel_limits: WheelLimits, max_subject_bytes: int,
    max_lock_bytes: int, max_snapshot_bytes: int,
    wait_timeout: float, child_timeout: float, frontend: dict[str, str] | None = None,
    expected_source_identity: dict[str, Any] | None = None, expected_policy: dict[str, Any] | None = None,
    recover_adopted_manager: bool = False,
) -> dict[str, Any]:
    """Keep acquisition and the restricted seed alive through native settlement.

    No receipt substitutes for either live verifier or managed publication custody.
    """
    if base_python.resolve(strict=True) != Path(sys.executable).resolve():
        raise InstallationRefused("Admission must start under the selected base interpreter")
    _activate()
    import installer_engine as engine
    import installer_dependency_policy as dependencies
    from runtime_admission_bootstrap import retain_origin_tooling
    from runtime_source_authentication import retain_installation_origin

    def verify_route() -> None:
        if expected_policy is not None and ordinary_profile_route(
            installation["legacy_root"], installation["payload_root"],
        ) != (installation, expected_policy):
            raise InstallationRefused("Standalone Worktrees profile policy changed during admission")

    verify_route()
    with retain_installation_origin(installation=installation, deadline=deadline) as origin:
        policy = origin.policy()
        if expected_policy is not None and policy != expected_policy:
            raise InstallationRefused("Standalone Worktrees profile policy changed during source acquisition")
        checkout, repository = _producer(origin)
        verification.require_source_contract(origin.payload)
        if expected_source_identity is not None and (
            engine.runtime_source.manifest_fields(origin.identity) != expected_source_identity
        ):
            raise InstallationRefused("Admission source differs from the selected frontend source")
        procutil = _frozen_process_owner(engine, origin.payload)
        def verify_tooling() -> None:
            verify_route()
            ready.verify()

        with retain_origin_tooling(
            origin, installation=installation, uv=uv, python=base_python,
            deadline=deadline, limits=seed_limits,
            acquisition_limits=acquisition_limits, wheel_limits=wheel_limits,
            procutil=procutil,
        ) as ready, verification.LiveInputVerifier(
            verify_tooling, deadline=deadline,
        ) as guard, dependencies._temporary_inputs(None) as temporary:
            result_path = dependencies._private_retained_root(Path(temporary)) / "result.json"
            request = {
                "version": 1, "origin": origin.record(), "policy": policy,
                "payload": str(origin.payload), "checkout": str(checkout),
                "repository": repository, "installation": {
                    key: str(value) if isinstance(value, Path) else value
                    for key, value in installation.items()
                },
                "uv": str(uv), "deadline": deadline,
                "acquisition_limits": asdict(acquisition_limits),
                "wheel_limits": asdict(wheel_limits),
                "max_subject_bytes": max_subject_bytes, "max_lock_bytes": max_lock_bytes,
                "max_snapshot_bytes": max_snapshot_bytes,
                "wait_timeout": wait_timeout, "child_timeout": child_timeout,
                "frontend": frontend, "verifier": guard.identity, "result": str(result_path),
                "recover_adopted_manager": recover_adopted_manager,
            }
            python = ready.slot / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            executable = engine._native_retained_path(python)
            completed = verification.wait_for_settlement(
                [str(executable), "-I", "-B", str(Path(__file__).resolve()),
                 "--semantic-owner", json.dumps(request, allow_nan=False)],
                dict(os.environ), verifier=guard,
            )
            if completed.returncode:
                raise subprocess.CalledProcessError(completed.returncode, completed.args)
            guard.check()
            return cast(dict[str, Any], json.loads(result_path.read_text(encoding="utf-8")))


def semantic_owner(request: dict[str, Any]) -> dict[str, Any]:
    """Borrow the original acquisition; never reacquire its exclusive lease."""
    if not isinstance(request, dict) or type(request.get("version")) is not int or request["version"] != 1:
        raise InstallationRefused("Unsupported native admission invocation")
    recover_adopted_manager = request.get("recover_adopted_manager", False)
    if type(recover_adopted_manager) is not bool:
        raise InstallationRefused("Invalid Manager recovery selection for native admission")
    client = verification.current_client(request["verifier"])
    client.check()
    _activate()
    from packaging.markers import default_environment
    from packaging.tags import sys_tags
    from packaging.utils import canonicalize_name
    import installer_dependency_policy as dependencies
    from installer_wheel_acquisition import AcquisitionLimits
    from installer_wheel_inputs import WheelLimits, _check_deadline
    from runtime_profile_policy import plan_discovered_installation_profile
    from runtime_source_authentication import borrow_installation_origin
    from runtime_source_build import retain_source_runtime_inputs
    from runtime_artifact_inputs import retain_artifact_runtime_inputs
    import runtime_install

    deadline = request["deadline"]
    _check_deadline(deadline)
    path_arguments = {
        "legacy_root", "payload_root", "durable_home", "copilot_home", "project_root", "os_profile",
    }
    installation = {
        key: Path(value) if key in path_arguments and value is not None else value
        for key, value in request["installation"].items()
    }
    payload = Path(request["payload"])
    with borrow_installation_origin(
        payload, request["origin"], request["policy"], installation=installation,
        verify_owner=client.check, deadline=deadline,
    ) as origin, dependencies._temporary_inputs(None) as temporary:
        directory = dependencies._private_retained_root(Path(temporary))
        if request["policy"]["selection"]["backend"] != "cpu":
            raise InstallationRefused("Worktrees admission requires its native CPU capability")
        target: dict[str, Any] = {
            "device": "cpu", "environment": default_environment(),
            "tags": [str(tag) for tag in sys_tags()],
        }
        name = canonicalize_name(runtime_install.engine._package_name(payload))
        if name != "agent-worktrees" or origin.identity.plugin != name:
            raise InstallationRefused("Native admission source is not Worktrees")
        roots = [name + "==" + origin.identity.package_version]
        plan = plan_discovered_installation_profile(
            directory, origin, installation=installation, repository=request["repository"],
            source_checkout=Path(request["checkout"]), main_commit=origin.identity.source_commit,
            target=target, component=name, roots=roots,
            max_subject_bytes=request["max_subject_bytes"], deadline=deadline,
        )
        common = RuntimeInputOptions(
            installation=installation, uv=request["uv"], python=Path(sys.executable),
            acquisition_limits=AcquisitionLimits(**request["acquisition_limits"]),
            wheel_limits=WheelLimits(**request["wheel_limits"]),
            max_snapshot_bytes=request["max_snapshot_bytes"], deadline=deadline,
        )
        inputs_owner: AbstractContextManager[SourceRuntimeInputs | ArtifactRuntimeInputs]
        if plan.release_selection is not None:
            inputs_owner = retain_artifact_runtime_inputs(
                plan, origin, directory, source_checkout=Path(request["checkout"]),
                procutil=_frozen_process_owner(runtime_install.engine, payload), **common,
            )
        else:
            inputs_owner = retain_source_runtime_inputs(
                plan, target=target, component=name, max_lock_bytes=request["max_lock_bytes"],
                authenticated_source=origin, **common,
            )
        with inputs_owner as inputs, verification.LiveInputVerifier(
            inputs.verify, deadline=deadline,
        ) as guard:
            result = runtime_install.install(
                Path(request["policy"]["owner"]["runtimeRoot"]), inputs.payload,
                payload=Path(installation["payload_root"]), uv=Path(request["uv"]),
                base_python=Path(sys.executable), wheel_inputs=inputs.wheels,
                expected_source_identity=runtime_install.runtime_source.manifest_fields(inputs.identity),
                wait_timeout=min(request["wait_timeout"], deadline - time.monotonic()),
                child_timeout=min(request["child_timeout"], deadline - time.monotonic()),
                frontend=request["frontend"], input_verifier=guard,
                recover_adopted_manager=recover_adopted_manager,
                **cast(SourceDescriptorOptions, {"source_descriptor": installation["source_descriptor"]}
                   if installation.get("source_descriptor") is not None else {}),
            )
            inputs.verify()
            return result


if __name__ == "__main__":
    try:
        if len(sys.argv) != 3 or sys.argv[1] != "--semantic-owner":
            raise InstallationRefused("Native admission requires its existing invocation owner")
        request = json.loads(sys.argv[2])
        result = semantic_owner(request)
        path = Path(request["result"])
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
            json.dump(result, stream, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        verification.close_clients()
