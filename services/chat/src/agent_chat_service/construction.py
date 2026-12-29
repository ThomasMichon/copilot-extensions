"""Chat role policy over unchanged, installed canonical construction resources.

This is an internal setup seam, not installation ownership or release selection.
"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
import hashlib
import importlib as importlib
import importlib.util
import os
from pathlib import Path
import sys as sys
import threading
from types import ModuleType
from typing import Any, Iterator, NamedTuple, TYPE_CHECKING

if TYPE_CHECKING:
    from installer_engine import ReadyCandidate

from .catalog import _construction_catalog, _path_key, _resource
from .client import ClientError

_IMPORT_LOCK = threading.RLock()
_RUNTIME_NAMES = (
    "versioned_runtime_leases", "versioned_runtime_construction", "versioned_runtime_identity",
    "versioned_runtime_fingerprint", "versioned_runtime_publication", "versioned_runtime_cache",
    "versioned_runtime_source",
)
_INSTALLER_NAMES = (
    "installer_engine_process", "installer_dependency_policy", "installer_wheel_inputs",
    "installer_wheel_snapshot", "installer_provider_roots", "installer_source_wheel_cache",
    "installer_source_build", "installer_engine_health", "installer_engine_short_slot",
    "installer_engine",
)
_INSTALLER_HELPERS: dict[str, dict[str, str]] = {
    "installer_dependency_arguments": {},
    "installer_retained_content": {},
    "installer_dependency_config": {
        "_retained_arguments": "installer_dependency_arguments",
        "_retained_content": "installer_retained_content",
    },
}
_CLIENT_PACKAGES = ("agent-endpoint-rendezvous", "agent-procutil")
_SERVICE_PACKAGES = (*_CLIENT_PACKAGES, "agent-single-instance-lease")
_BOOTSTRAP = {
    "_versioned_runtime.py": "versioned_runtime.py",
    "versioned_runtime_leases.py": "versioned_runtime_leases.py",
    "versioned_runtime_construction.py": "versioned_runtime_construction.py",
    "versioned_runtime_publication.py": "versioned_runtime_publication.py",
    "versioned_runtime_source.py": "versioned_runtime_source.py",
    "versioned_runtime_identity.py": "versioned_runtime_identity.py",
    "versioned_runtime_fingerprint.py": "versioned_runtime_fingerprint.py",
    "runtime_launcher.py": "runtime_launcher.py",
}


class _Construction(NamedTuple):
    runtime: ModuleType
    publication: ModuleType
    launcher: ModuleType
    engine: Any
    catalog: dict[str, Any]
    sources: dict[str, bytes]


def _import_conflict() -> ClientError:
    return ClientError(
        "construction_import_conflict", "Chat requires its own verified construction resources.",
    )


@contextmanager
def _construction(*, installer: bool = False) -> Iterator[_Construction]:
    if installer and sys.version_info < (3, 11):
        raise ClientError(
            "construction_python_unavailable", "Chat setup requires Python 3.11 or newer.",
        )
    with _IMPORT_LOCK:
        runtime_names = ("_versioned_runtime", *_RUNTIME_NAMES, "runtime_launcher")
        installer_names = (*_INSTALLER_HELPERS, *_INSTALLER_NAMES) if installer else ()
        names = (*runtime_names, *installer_names)
        aliases = (
            ("versioned_runtime", "versioned_runtime_source", "installer_dependency_config", *_INSTALLER_NAMES)
            if installer else ()
        )
        if any(name in sys.modules for name in (*aliases, *("agent_chat_service." + n for n in names))):
            raise _import_conflict()
        catalog, sources = _construction_catalog()
        owned: dict[str, ModuleType] = {}

        def bind(name: str, module: ModuleType) -> None:
            if name in sys.modules or sys.modules.setdefault(name, module) is not module:
                raise _import_conflict()
            owned[name] = module

        def load(name: str, **bindings: Any) -> ModuleType:
            resource = name + ".py"
            if hashlib.sha256(sources[resource]).hexdigest() != catalog["resource_sha256s"][resource]:
                raise ClientError("construction_resource_changed", "Chat construction input changed.")
            path = Path(__file__).with_name(resource)
            qualified = "agent_chat_service." + name
            spec = importlib.util.spec_from_file_location(qualified, path)
            if spec is None or spec.loader is None:
                raise ClientError("construction_unavailable", "Installed Chat construction is unavailable.")
            module = importlib.util.module_from_spec(spec)
            bind(qualified, module)
            module.__dict__.update(bindings)
            exec(compile(sources[resource], str(path), "exec"), module.__dict__)
            if name in aliases:
                bind(name, module)
            return module

        components: dict[str, ModuleType] = {}

        def component(name: str) -> ModuleType:
            try:
                found = components[name]
            except KeyError:
                raise FileNotFoundError(f"Chat runtime component is unavailable: {name}") from None
            if sys.modules.get(found.__name__) is not found:
                raise _import_conflict()
            return found

        try:
            for name in _RUNTIME_NAMES[:-1]:
                components[name] = load(name)
            publication = component("versioned_runtime_publication")
            setattr(publication, "_leases", component("versioned_runtime_leases"))
            runtime = load("_versioned_runtime", _retained_runtime_component=component)
            if installer:
                bind("versioned_runtime", runtime)
            name = _RUNTIME_NAMES[-1]
            components[name] = load(name, _retained_runtime=runtime)
            launcher = load("runtime_launcher")
            engine = None
            if installer:
                helpers: dict[str, ModuleType] = {}
                for name, inputs in _INSTALLER_HELPERS.items():
                    helpers[name] = load(name, **{key: helpers[dep] for key, dep in inputs.items()})
                for name in _INSTALLER_NAMES:
                    kwargs: dict[str, Any] = {}
                    if name == "installer_dependency_policy":
                        kwargs["_retained_configuration"] = helpers["installer_dependency_config"]
                    if name == "installer_engine_process":
                        kwargs["_retained_guardian_sources"] = {
                            "_installer_process.py": sources["installer_engine_process.py"],
                            **{resource: sources[resource] for resource in _BOOTSTRAP
                               if resource != "runtime_launcher.py"},
                        }
                    engine = load(name, **kwargs)
            if any(sys.modules.get(name) is not module for name, module in owned.items()):
                raise _import_conflict()
            yield _Construction(runtime, publication, launcher, engine, catalog, sources)
        finally:
            for name, module in reversed(tuple(owned.items())):
                if sys.modules.get(name) is module:
                    del sys.modules[name]


def _client_slot() -> Path:
    slot = Path(sys.prefix)
    if slot.parent.name != "versions" or slot.name == "dev":
        raise ClientError(
            "construction_slot_invalid", "Chat construction requires an immutable numbered slot.",
        )
    if not _path_key(Path(__file__)).is_relative_to(_path_key(slot)):
        raise ClientError("construction_slot_invalid", "Chat construction is outside its slot.")
    return slot


def _prepare_client(data: dict[str, Any]) -> None:
    """Called by canonical construction only, before immutable completion."""
    try:
        # Retained Windows interpreters can report the same slot with a verbatim prefix.
        same_slot = (
            set(data) == {"slot", "frozen_plugin"}
            and isinstance(data["slot"], str)
            and Path(data["slot"]).is_absolute()
            and Path(data["slot"]).samefile(_client_slot())
        )
    except (OSError, ValueError):
        same_slot = False
    if not same_slot:
        raise ClientError("construction_slot_invalid", "Chat construction has inconsistent inputs.")
    slot = _client_slot()
    with _construction() as held:
        if os.path.lexists(held.runtime.marker_path(slot.parent.parent, slot.name)):
            raise ClientError("construction_slot_complete", "A completed Chat slot cannot be prepared.")
        bootstrap = slot / ".runtime-bootstrap"
        bootstrap.mkdir()
        for name, target in _BOOTSTRAP.items():
            with (bootstrap / target).open("xb") as stream:
                stream.write(held.sources[name])


def validate_client() -> None:
    """Installed health includes the exact slot-local retention bootstrap."""
    with _construction() as held:
        _validate_client(held)


def _validate_client(held: _Construction) -> None:
    slot = _client_slot()
    bootstrap = slot / ".runtime-bootstrap"
    expected = set(_BOOTSTRAP.values())
    if held.runtime.is_complete(slot.parent.parent, slot.name):
        expected.add("runtime-generation")
        try:
            held.launcher.runtime_identity(slot)
        except (OSError, ValueError):
            raise ClientError(
                "construction_bootstrap_invalid", "Chat retained runtime identity is invalid.",
            ) from None
    if {path.name for path in bootstrap.iterdir()} != expected:
        raise ClientError("construction_bootstrap_invalid", "Chat retention bootstrap is incomplete.")
    for name, target in _BOOTSTRAP.items():
        if hashlib.sha256(_resource(bootstrap / target)).hexdigest() != (
            held.catalog["resource_sha256s"][name]
        ):
            raise ClientError("construction_bootstrap_invalid", "Chat retention bootstrap changed.")


def validate_service() -> None:
    """Validate installed imports and retention, not serving or storage readiness."""
    with _construction() as held:
        _validate_client(held)
    slot = _client_slot().resolve()
    for name in (
        "agent_chat_service.hosting", "agent_procutil.daemon_instances",
        "single_instance_lease", "endpoint_rendezvous",
    ):
        try:
            module = importlib.import_module(name)
        except ImportError:
            raise ClientError(
                "construction_service_unavailable", "Installed Chat hosting imports are unavailable.",
            ) from None
        origin = getattr(module, "__file__", None)
        if (
            not origin or not Path(origin).is_file()
            or not _path_key(Path(origin).resolve()).is_relative_to(_path_key(slot))
        ):
            raise ClientError(
                "construction_service_unavailable",
                "Chat hosting imports must belong to the immutable candidate.",
            )


@contextmanager
def client_candidate(
    root: Path, version: str, *, project: Path, uv: Path, python: Path,
    wait_timeout: float = 180, child_timeout: float = 180, held: _Construction | None = None,
) -> Iterator[ReadyCandidate]:
    """Retain a completed client candidate without publishing or selecting it.

    ``project`` supplies complete independent source-distribution build inputs
    and the unchanged declared local library layout, not a live runtime.
    """
    scope = _construction(installer=True) if held is None else nullcontext(held)
    with scope as selected, selected.engine.numbered_candidate(
            root, version, plugin=project, uv=uv, base_python=python,
            extras=("client",), local_packages=_CLIENT_PACKAGES,
            health_module="agent_chat_service.construction", health_callable="validate_client",
            construction_callable="agent_chat_service.construction:_prepare_client",
            construction_data={"slot": str(root.resolve() / "versions" / version)},
            wait_timeout=wait_timeout, child_timeout=child_timeout,
        ) as candidate:
            yield candidate


@contextmanager
def service_candidate(
    root: Path, version: str, *, project: Path, uv: Path, python: Path,
    wait_timeout: float = 180, child_timeout: float = 180,
) -> Iterator[ReadyCandidate]:
    """Retain a sealed service-role candidate without selecting or starting it.

    Validation imports the installed host and its dependencies; it never opens
    storage, acquires a live writer lease or publishes a serving endpoint.
    """
    with _construction(installer=True) as held, held.engine.numbered_candidate(
        root, version, plugin=project, uv=uv, base_python=python,
        extras=("service",), local_packages=_SERVICE_PACKAGES,
        health_module="agent_chat_service.construction", health_callable="validate_service",
        construction_callable="agent_chat_service.construction:_prepare_client",
        construction_data={"slot": str(root.resolve() / "versions" / version)},
        wait_timeout=wait_timeout, child_timeout=child_timeout,
    ) as candidate:
        yield candidate
