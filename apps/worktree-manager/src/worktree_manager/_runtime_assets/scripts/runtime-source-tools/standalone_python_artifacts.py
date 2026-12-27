"""Explicit first-party standalone identities and their non-project build inputs."""
from __future__ import annotations

import ast
from collections.abc import Callable
from pathlib import Path
import sys
from typing import Any, Protocol, TYPE_CHECKING, TypedDict, cast

from standalone_consumers import standalone_build_resources as standalone_build_resources

if TYPE_CHECKING:
    from build_toolchain_lock import ToolchainLock


class _EditableRefs(Protocol):
    def _find_symlinked_ancestor(self, path: Path, root: Path) -> Path | None: ...
    def _find_symlink(self, tree: Path, *, skip_test_runs: bool = True) -> str | None: ...


class SourceBuilder(Protocol):
    @property
    def uer(self) -> _EditableRefs: ...
    def resolve_vendored_libs(self, consumer_dir: Path) -> list[tuple[str, Path]]: ...


class HashBuilder(SourceBuilder, Protocol):
    def compute_payload_hash(self, dirs: list[Path], *, workers: int = 1, root: Path | None = None) -> str: ...


class ArtifactBuilder(HashBuilder, Protocol):
    REPO: Path
    PLUGINS_DIR: Path
    LIBS_DIR: Path
    @property
    def ArtifactBuildError(self) -> type[Exception]: ...
    # Injected builders wrap these keyword-forwarding callables in-place.
    build_wheel: Callable[..., Path]
    build_plugin_artifacts: Callable[..., dict[str, Any]]
    build_source_artifacts: Callable[..., dict[str, Any]]
    build_project_artifacts: Callable[..., dict[str, Any]]


class _BuildOptions(TypedDict, total=False):
    uv: str | Path
    deadline: float | None


if TYPE_CHECKING:
    import build_python_artifacts as _default_builder
    _builder_witness: ArtifactBuilder = _default_builder

COMPONENTS = {
    "fleet-manager": "fleet-manager", "pr-service": "services/pr",
    "chat-service": "services/chat", "dispatch-service": "services/dispatch",
    "ssh-service": "services/ssh", "worktree-manager": "worktree-manager",
    "index-service": "services/index", "index-engine": "plugins/agent-index/server",
}
TRUSTED_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TRUSTED_ROOT / "libs" / "versioned-runtime"))
from standalone_build import embedded_members as embedded_members, embedded_projects as embedded_projects

_RESOURCE_PACKAGES = {
    "worktree-manager": "worktree_manager",
    "fleet-manager": "fleet_manager",
    "chat-service": "agent_chat_service",
    "index-service": "agent_index_service",
    "pr-service": "agent_pull_requests_service",
}


def artifact_label(record: dict[str, Any]) -> str:
    """Keep standalone release names separate from unchanged plugin names."""
    if "composition" in record:
        if record["composition"] != "core" or "plugin" in record or "component" in record:
            raise ValueError("invalid core artifact identity")
        return "composition-core"
    if "component" in record:
        component = record["component"]
        if not isinstance(component, str) or component not in COMPONENTS or "plugin" in record:
            raise ValueError("invalid standalone artifact identity")
        return f"standalone-{component}"
    return cast(str, record["plugin"])


def project_key(record: dict[str, Any]) -> str:
    label = artifact_label(record)
    if "composition" in record:
        return "composition:core"
    return f"standalone:{record['component']}" if "component" in record else label


def source_closure(component: str, root: Path, builder: SourceBuilder) -> tuple[Path, list[tuple[str, Path]], tuple[Path, ...]]:
    """Only registered standalone projects can select resource-bearing builds."""
    from build_toolchain_lock import ArtifactBuildError

    if not isinstance(component, str) or component not in COMPONENTS:
        raise ArtifactBuildError("unknown standalone artifact component")
    source = root / COMPONENTS[component]
    resources = standalone_build_resources(COMPONENTS[component], source_root=root)
    for path in (source, *resources):
        if (
            not path.is_dir() or not path.resolve().is_relative_to(root.resolve())
            or builder.uer._find_symlinked_ancestor(path, root) is not None
            or builder.uer._find_symlink(path, skip_test_runs=False) is not None
        ):
            raise ArtifactBuildError("standalone source/resource is missing, linked or outside candidate")
    if not (source / "pyproject.toml").is_file():
        raise ArtifactBuildError("standalone project metadata is missing")
    dependencies = builder.resolve_vendored_libs(source)
    if component == "worktree-manager":
        from artifact_source_build import validate_static_build

        data = validate_static_build(source, trusted_setup=(TRUSTED_ROOT / COMPONENTS[component] / "setup.py").read_bytes())
        if data.get("dependency-groups", {}).get("first-party-core"):
            declared = embedded_projects(source)
            if {directory.resolve() for directory, _data in declared.values()} != {
                directory.resolve() for _name, directory in dependencies
            }:
                raise ArtifactBuildError("embedded first-party declaration differs from source closure")
            resources += tuple(directory for _name, directory in dependencies)
            dependencies = []
    return source, dependencies, resources


def injected_resources(component: str, root: Path) -> dict[str, Path]:
    """Describe the trusted standalone helper's outputs without executing candidate code."""
    if component not in _RESOURCE_PACKAGES:
        return {}
    from build_toolchain_lock import ArtifactBuildError

    helper = root / "libs" / "versioned-runtime" / "standalone_build.py"
    trusted = TRUSTED_ROOT / "libs" / "versioned-runtime" / "standalone_build.py"
    if helper.read_bytes() != trusted.read_bytes():
        raise ArtifactBuildError("standalone build helper differs from trusted builder")
    declarations = [
        node.value for node in ast.parse(trusted.read_text(encoding="utf-8")).body
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "RUNTIME_RESOURCES"
            for target in node.targets
        )
    ]
    if len(declarations) != 1:
        raise ArtifactBuildError("invalid trusted runtime resource declaration")
    mapping: dict[str, str] = ast.literal_eval(declarations[0])
    package = _RESOURCE_PACKAGES[component] + "/"
    result: dict[str, Path] = {} if component == "pr-service" else {
        package + destination: helper.parent / name for name, destination in mapping.items()
    }
    if component == "pr-service":
        result.update({
            package + "_attribution/" + name: root / "plugins" / "ai-attribution" / "scripts" / name
            for name in ("attribution_profile.py", "comment_preparation.py")
        })
    elif component == "fleet-manager":
        result.update({
            package + "_runtime_launcher.py": root / "libs" / "installer-engine" / "runtime_launcher.py",
            package + "_installer_process.py": root / "libs" / "installer-engine" / "installer_engine_process.py",
            package + "_construction_procutil/__init__.py": (
                root / "libs" / "agent-procutil" / "src" / "agent_procutil" / "__init__.py"
            ),
            package + "_construction_procutil/_job_scopes.py": (
                root / "libs" / "agent-procutil" / "src" / "agent_procutil" / "_job_scopes.py"
            ),
            package + "_construction_procutil/_windows_job_types.py": (
                root / "libs" / "agent-procutil" / "src" / "agent_procutil" / "_windows_job_types.py"
            ),
            package + "_construction_procutil/streaming.py": (
                root / "libs" / "agent-procutil" / "src" / "agent_procutil" / "streaming.py"
            ),
            package + "_construction_procutil/_output_relay.py": (
                root / "libs" / "agent-procutil" / "src" / "agent_procutil" / "_output_relay.py"
            ),
        })
    elif component == "chat-service":
        result.update({
            package + name: root / "libs" / "installer-engine" / name
            for name in (
                "installer_engine.py", "installer_engine_health.py", "installer_engine_process.py",
                "installer_engine_short_slot.py",
                "installer_dependency_policy.py", "installer_dependency_config.py", "installer_retained_content.py",
                "installer_dependency_arguments.py",
                "installer_wheel_inputs.py", "installer_wheel_snapshot.py", "runtime_launcher.py",
                "installer_source_wheel_cache.py", "installer_source_build.py", "installer_provider_roots.py",
            )
        })
    elif component == "worktree-manager":
        from plugin_runtime_resources import application_resources
        result.update(application_resources(root / COMPONENTS[component], "worktree_manager"))
        embedded = embedded_members(root / COMPONENTS[component])
        if result.keys() & embedded.keys():
            raise ArtifactBuildError("embedded first-party members collide with application resources")
        result.update(embedded)
    source = root / COMPONENTS[component]
    included_helper = source / "_standalone_runtime_build.py"
    optional = [(included_helper, trusted), *(
        (source / "src" / name, path) for name, path in result.items()
    )]
    for included, canonical in optional:
        if included.exists() and included.read_bytes() != canonical.read_bytes():
            raise ArtifactBuildError("included standalone build resource differs from canonical source")
    return result


def validate_build(source: Path, *, component: str, root: Path) -> dict[str, Any]:
    from artifact_source_build import PromotionArtifactError, validate_static_build
    from build_toolchain_lock import ArtifactBuildError

    try:
        injected_resources(component, root)
        if component in {"index-service", "pr-service"} and (
            source / "_build_runtime_resource.py"
        ).read_bytes() != (
            TRUSTED_ROOT / COMPONENTS[component] / "_build_runtime_resource.py"
        ).read_bytes():
            raise ArtifactBuildError("standalone runtime build selector differs from canonical source")
        trusted_setup = (
            (TRUSTED_ROOT / COMPONENTS[component] / "setup.py").read_bytes()
            if component in _RESOURCE_PACKAGES else None
        )
        return validate_static_build(source, trusted_setup=trusted_setup)
    except (OSError, SyntaxError, ValueError, PromotionArtifactError) as exc:
        raise ArtifactBuildError(f"invalid standalone build inputs: {exc}") from exc


def build_standalone_artifacts(
    component: str, *, out_dir: Path, python: str | None = None, toolchain: ToolchainLock | None = None,
    builder: ArtifactBuilder | None = None, uv: str | Path = "uv", deadline: float | None = None,
) -> dict[str, Any]:
    if builder is None:
        import build_python_artifacts as default_builder
        builder = default_builder
    source, dependencies, resources = source_closure(component, builder.REPO, builder)
    validate_build(source, component=component, root=builder.REPO)
    return builder.build_source_artifacts(
        identity={"component": component}, source_dir=source, dependencies=dependencies,
        resources=resources, out_dir=out_dir, python=python, toolchain=toolchain,
        **cast(_BuildOptions, {"uv": uv, "deadline": deadline} if uv != "uv" or deadline is not None else {}),
    )
