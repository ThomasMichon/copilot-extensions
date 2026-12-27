"""Chat role policy over unchanged, installed canonical construction resources.

This is an internal setup seam, not installation ownership or release selection.
"""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import contextmanager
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

class _Constructor(NamedTuple):
    engine: ModuleType
    digests: tuple[tuple[str, str], ...]
    qualified: tuple[tuple[str, ModuleType], ...]
    aliases: tuple[tuple[str, ModuleType], ...]


class _Runtime(NamedTuple):
    module: ModuleType
    digests: tuple[tuple[str, str], ...]
    qualified: tuple[tuple[str, ModuleType], ...]


_ENGINE: _Constructor | None = None
_RUNTIME: _Runtime | None = None
_RUNTIME_NAME = "agent_chat_service._versioned_runtime"
_IMPORT_LOCK = threading.RLock()
_INSTALLER_NAMES = (
    "versioned_runtime", "versioned_runtime_source",
    "installer_engine_process", "installer_dependency_policy",
    "installer_wheel_inputs", "installer_wheel_snapshot",
    "installer_provider_roots",
    "installer_source_wheel_cache", "installer_source_build", "installer_engine_health",
    "installer_engine_short_slot",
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
_RUNTIME_COMPONENTS = (
    "versioned_runtime_leases", "versioned_runtime_construction", "versioned_runtime_identity",
    "versioned_runtime_fingerprint", "versioned_runtime_publication", "versioned_runtime_cache",
    "versioned_runtime_source",
)


def _component_name(name: str) -> str:
    if name == "versioned_runtime_source":
        return "agent_chat_service." + name
    return _RUNTIME_NAME + "_" + name


def _import_conflict() -> ClientError:
    return ClientError(
        "construction_import_conflict",
        "Chat setup requires its own installed construction resources without foreign bindings.",
    )


def _check_bound(qualified: Iterable[tuple[str, ModuleType]]) -> None:
    if any(sys.modules.get(name) is not module for name, module in qualified):
        raise _import_conflict()


def _verified_module(
    name: str, resource: str, content: bytes, expected: str, owned: dict[str, ModuleType],
    **bindings: Any,
) -> ModuleType:
    path = Path(__file__).with_name(resource)
    if hashlib.sha256(content).hexdigest() != expected:
        raise ClientError("construction_resource_changed", "Chat construction input changed.")
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ClientError("construction_unavailable", "Installed Chat construction is unavailable.")
    module = importlib.util.module_from_spec(spec)
    _lend_names(((name, module),), owned)
    module.__dict__.update(bindings)
    exec(compile(content, str(path), "exec"), module.__dict__)
    return module


def _verified_runtime(catalog: dict[str, Any], contents: dict[str, bytes]) -> ModuleType:
    global _RUNTIME
    resources = ("_versioned_runtime.py", *(name + ".py" for name in _RUNTIME_COMPONENTS))
    digests: dict[str, str] = {name: catalog["resource_sha256s"][name] for name in resources}
    with _IMPORT_LOCK:
        if _RUNTIME is not None:
            _check_bound(_RUNTIME.qualified)
            if _RUNTIME.digests != tuple(digests.items()):
                raise _import_conflict()
            return _RUNTIME.module
        if any(name in sys.modules for name in (_RUNTIME_NAME, *map(_component_name, _RUNTIME_COMPONENTS))):
            raise _import_conflict()
        components: dict[str, ModuleType] = {}
        owned: dict[str, ModuleType] = {}
        try:
            for name in _RUNTIME_COMPONENTS[:-1]:
                resource = name + ".py"
                components[name] = _verified_module(
                    _component_name(name), resource, contents[resource], digests[resource], owned,
                )
            setattr(components["versioned_runtime_publication"], "_leases", components["versioned_runtime_leases"])
            module = _verified_module(
                _RUNTIME_NAME, "_versioned_runtime.py",
                contents["_versioned_runtime.py"], digests["_versioned_runtime.py"], owned,
                _retained_runtime_components=components,
            )
            source = "versioned_runtime_source"
            resource = source + ".py"
            components[source] = _verified_module(
                _component_name(source), resource, contents[resource], digests[resource], owned,
                _retained_runtime=module,
            )
            retained = components.copy()
            qualified = tuple(owned.items())
            _check_bound(qualified)

            def bound_component(name: str) -> ModuleType:
                try:
                    component = retained[name]
                except KeyError:
                    raise FileNotFoundError(f"Chat runtime component is unavailable: {name}") from None
                _check_bound(((component.__name__, component),))
                return component

            setattr(module, "_runtime_component", bound_component)
            _RUNTIME = _Runtime(module, tuple(digests.items()), qualified)
        except BaseException:
            _restore_names(owned.items())
            raise
        return module


def _engine() -> ModuleType:
    global _ENGINE
    if sys.version_info < (3, 11):
        raise ClientError(
            "construction_python_unavailable", "Chat setup requires Python 3.11 or newer.",
        )
    catalog, contents = _construction_catalog()
    with _IMPORT_LOCK:
        if _ENGINE is not None:
            _check_bound(_ENGINE.qualified)
            if _ENGINE.digests != tuple(sorted(catalog["resource_sha256s"].items())):
                raise _import_conflict()
            _verified_runtime(catalog, contents)
            return _ENGINE.engine
        aliases: dict[str, ModuleType] = {}
        loaded: dict[str, ModuleType] = {}
        lent: dict[str, ModuleType] = {}
        borrowed = (*_INSTALLER_NAMES, "installer_engine", "installer_dependency_config")
        names = (*_INSTALLER_HELPERS, *_INSTALLER_NAMES[2:], "installer_engine")
        if any(name in sys.modules for name in (*borrowed, *("agent_chat_service." + n for n in names))):
            raise _import_conflict()
        digests: dict[str, str] = catalog["resource_sha256s"]

        def load(name: str, **bindings: ModuleType) -> ModuleType:
            resource = name + ".py"
            return _verified_module(
                "agent_chat_service." + name, resource, contents[resource], digests[resource],
                loaded, **bindings,
            )

        try:
            runtime = _verified_runtime(catalog, contents)
            aliases["versioned_runtime"] = runtime
            aliases["versioned_runtime_source"] = runtime._runtime_component("versioned_runtime_source")
            helpers: dict[str, ModuleType] = {}
            for name, inputs in _INSTALLER_HELPERS.items():
                helpers[name] = load(name, **{binding: helpers[dep] for binding, dep in inputs.items()})
            for name in (*_INSTALLER_NAMES[2:], "installer_engine"):
                _lend_names(aliases.items(), lent)
                if name == "installer_dependency_policy":
                    aliases[name] = load(name, _retained_configuration=helpers["installer_dependency_config"])
                else:
                    aliases[name] = load(name)
            aliases["installer_dependency_config"] = helpers["installer_dependency_config"]
            constructor = _Constructor(
                aliases["installer_engine"],
                tuple(sorted(digests.items())),
                tuple(loaded.items()),
                tuple(aliases.items()),
            )
            _check_bound(constructor.qualified)
            _ENGINE = constructor
        except BaseException:
            _restore_names(loaded.items())
            raise
        finally:
            _restore_names(lent.items())
        return constructor.engine


def _lend_names(bindings: Iterable[tuple[str, ModuleType]], lent: dict[str, ModuleType]) -> None:
    for name, module in bindings:
        if name in lent:
            if lent[name] is not module or sys.modules.get(name) is not module:
                raise _import_conflict()
        else:
            if name in sys.modules or sys.modules.setdefault(name, module) is not module:
                raise _import_conflict()
            lent[name] = module


def _restore_names(bindings: Iterable[tuple[str, ModuleType]]) -> None:
    for name, module in bindings:
        if sys.modules.get(name) is module:
            del sys.modules[name]


@contextmanager
def _construction_imports(engine: ModuleType) -> Iterator[None]:
    # Deferred imports use ordinary names only during the finite constructor.
    # Bind the original verified objects, never objects looked up from the cache.
    catalog, contents = _construction_catalog()
    with _IMPORT_LOCK:
        constructor = _ENGINE
        if constructor is None or constructor.engine is not engine:
            raise _import_conflict()
        _check_bound(constructor.qualified)
        _verified_runtime(catalog, contents)
        if constructor.digests != tuple(sorted(catalog["resource_sha256s"].items())):
            raise _import_conflict()
        if any(name in sys.modules for name, _module in constructor.aliases):
            raise _import_conflict()
        lent: dict[str, ModuleType] = {}
        try:
            _lend_names(constructor.aliases, lent)
            yield
        finally:
            _restore_names(lent.items())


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
    catalog, contents = _construction_catalog()
    slot = _client_slot()
    runtime = _verified_runtime(catalog, contents)
    if os.path.lexists(runtime.marker_path(slot.parent.parent, slot.name)):
        raise ClientError("construction_slot_complete", "A completed Chat slot cannot be prepared.")
    bootstrap = slot / ".runtime-bootstrap"
    bootstrap.mkdir()
    for name, target in _BOOTSTRAP.items():
        with (bootstrap / target).open("xb") as stream:
            stream.write(contents[name])


def validate_client() -> None:
    """Installed health includes the exact slot-local retention bootstrap."""
    catalog, contents = _construction_catalog()
    slot = _client_slot()
    bootstrap = slot / ".runtime-bootstrap"
    expected = set(_BOOTSTRAP.values())
    runtime = _verified_runtime(catalog, contents)
    if runtime.is_complete(slot.parent.parent, slot.name):
        expected.add("runtime-generation")
        try:
            launcher = importlib.import_module("agent_chat_service.runtime_launcher")
            launcher.runtime_identity(slot)
        except (OSError, ValueError):
            raise ClientError(
                "construction_bootstrap_invalid", "Chat retained runtime identity is invalid.",
            ) from None
    if {path.name for path in bootstrap.iterdir()} != expected:
        raise ClientError("construction_bootstrap_invalid", "Chat retention bootstrap is incomplete.")
    for name, target in _BOOTSTRAP.items():
        if hashlib.sha256(_resource(bootstrap / target)).hexdigest() != (
            catalog["resource_sha256s"][name]
        ):
            raise ClientError("construction_bootstrap_invalid", "Chat retention bootstrap changed.")


def validate_service() -> None:
    """Validate installed imports and retention, not serving or storage readiness."""
    validate_client()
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
    wait_timeout: float = 180, child_timeout: float = 180,
) -> Iterator[ReadyCandidate]:
    """Retain a completed client candidate without publishing or selecting it.

    ``project`` supplies complete independent source-distribution build inputs
    and the unchanged declared local library layout, not a live runtime.
    """
    engine = _engine()
    if TYPE_CHECKING:
        from installer_engine import numbered_candidate
    else:
        numbered_candidate = engine.numbered_candidate
    with _construction_imports(engine), numbered_candidate(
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
    engine = _engine()
    if TYPE_CHECKING:
        from installer_engine import numbered_candidate
    else:
        numbered_candidate = engine.numbered_candidate
    with _construction_imports(engine), numbered_candidate(
        root, version, plugin=project, uv=uv, base_python=python,
        extras=("service",), local_packages=_SERVICE_PACKAGES,
        health_module="agent_chat_service.construction", health_callable="validate_service",
        construction_callable="agent_chat_service.construction:_prepare_client",
        construction_data={"slot": str(root.resolve() / "versions" / version)},
        wait_timeout=wait_timeout, child_timeout=child_timeout,
    ) as candidate:
        yield candidate
