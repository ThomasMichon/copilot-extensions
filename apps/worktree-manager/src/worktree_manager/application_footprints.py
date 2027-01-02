"""Finite Manager-owned installation of already prepared application footprints."""
from __future__ import annotations

import argparse
import codecs
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, replace
from graphlib import CycleError, TopologicalSorter
import hashlib
import importlib
import inspect
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from typing import Any
from typing import cast
import uuid

import agent_procutil

try:  # tomllib is stdlib on 3.11+; tomli backports it for 3.10.
    tomllib = importlib.import_module("tomllib")
except ModuleNotFoundError:  # pragma: no cover - exercised only on 3.10
    tomllib = importlib.import_module("tomli")

_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_VERSION = re.compile(r"[0-9][A-Za-z0-9._+-]*")
_BACKEND = "manager-application-footprints"
_MODULE = "worktree_manager.application_footprints"
_SOURCE_DECLARATION = "runtime-source.json"
# ``main`` exits with BUSY_EXIT only when the driver admitted no request because
# request-local execution was busy; nothing ran, so a caller may retry.
BUSY_REASON = "request-local execution is busy; no request admitted"
BUSY_EXIT = 75


@dataclass(frozen=True)
class Application:
    name: str
    version: str
    source: Path
    root: Path
    environment: str
    declaration: bytes
    dependencies: tuple[str, ...]
    # False for Main's source-form apps/<app>: no application.json or uv.lock, stage-only.
    prepared: bool = True

    @property
    def slot(self) -> Path:
        return self.root / "versions" / self.version

    @property
    def declaration_name(self) -> str:
        return "application.json" if self.prepared else _SOURCE_DECLARATION


def _ordinary(path: Path) -> Path:
    if ".." in path.parts:
        raise ValueError("application footprint paths must not contain parent traversal")
    for member in (path, *path.parents):
        try:
            info = member.lstat()
        except FileNotFoundError:
            continue
        if member.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError(f"application footprint path must not be indirect: {member}")
    return path


# footprint.json lists at most 64 small app records. Application declarations
# match the installer's bound for the same files, since a frozen wheel binding
# for a large dependency closure can exceed 64 KiB. Planning retains every
# declaration, so the whole footprint also has an aggregate budget.
_FOOTPRINT_LIMIT = 64 << 10
_DECLARATION_LIMIT = 4 << 20
_FOOTPRINT_DECLARATION_LIMIT = 16 << 20


def _read(path: Path, *, limit: int, label: str) -> bytes:
    _ordinary(path)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{label} must be a regular file: {path}")
    if info.st_size > limit:
        raise ValueError(f"{label} exceeds its {limit}-byte bound ({info.st_size} bytes): {path}")
    with path.open("rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"{label} must be a regular file: {path}")
        content = stream.read(limit + 1)
    if len(content) > limit:
        raise ValueError(
            f"{label} exceeds its {limit}-byte bound (more than {limit} bytes read): {path}"
        )
    return content


def _read_footprint(directory: Path) -> bytes:
    return _read(
        directory / "footprint.json", limit=_FOOTPRINT_LIMIT, label="application footprint",
    )


def _read_declaration(directory: Path, name: str = "application.json") -> bytes:
    return _read(
        directory / name, limit=_DECLARATION_LIMIT,
        label="runtime source declaration" if name == _SOURCE_DECLARATION else "application declaration",
    )


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate application footprint field: {key}")
        result[key] = value
    return result


def _validate_declaration(app: Any) -> None:
    if (
        not isinstance(app, dict)
        or not isinstance(app.get("name"), str) or not _NAME.fullmatch(app["name"])
        or not isinstance(app.get("construction"), dict)
        or not isinstance(app["construction"].get("runtime_version"), str)
        or not _VERSION.fullmatch(app["construction"]["runtime_version"])
        or app["construction"]["runtime_version"].endswith(".")
        or not isinstance(app.get("root_environment"), str)
        or not re.fullmatch(r"[A-Z][A-Z0-9_]*(?:_ROOT|_HOME|_INSTALL_DIR)", app["root_environment"])
        or "default_directory" in app and (
            not isinstance(app["default_directory"], str)
            or not re.fullmatch(
                r"\.[a-z0-9][a-z0-9-]*(?:/[a-z0-9][a-z0-9-]*)*", app["default_directory"],
            )
        )
        or not isinstance(app.get("commands"), list) or not app["commands"]
        or any(not isinstance(command, str) or not _NAME.fullmatch(command)
               for command in app["commands"])
        or app["name"] not in app["commands"]
        or len(set(app["commands"])) != len(app["commands"])
    ):
        raise ValueError("invalid application footprint declaration")


def _verify_setup(directory: Path, *, locked: bool = True) -> None:
    # Source-form setup creates its own lock, so only prepared footprints carry one.
    for required in ("pyproject.toml", *(("uv.lock",) if locked else ()), "bin/setup.ps1", "bin/setup.sh"):
        path = _ordinary(directory / required)
        if not path.is_file():
            raise ValueError(f"application setup input is unavailable: {path}")


def _parse_footprint_apps(footprint: Path) -> list[dict[str, Any]]:
    record = json.loads(_read_footprint(footprint), object_pairs_hook=_unique)
    if (
        not isinstance(record, dict) or set(record) != {"schema", "version", "apps"}
        or record["schema"] != "copilot-extensions.application-footprint"
        or type(record["version"]) is not int or record["version"] != 1
        or not isinstance(record["apps"], list) or not 0 < len(record["apps"]) <= 64
    ):
        raise ValueError("unsupported application footprint declaration")
    seen: set[str] = set()
    rows: list[dict[str, Any]] = []
    for row in record["apps"]:
        if (
            not isinstance(row, dict) or set(row) != {"name", "version", "dependencies"}
            or not isinstance(row["name"], str) or not _NAME.fullmatch(row["name"])
            or not isinstance(row["version"], str) or not _VERSION.fullmatch(row["version"])
            or row["version"].endswith(".")
            or not isinstance(row["dependencies"], list) or len(row["dependencies"]) > 64
            or any(not isinstance(name, str) or not _NAME.fullmatch(name)
                   for name in row["dependencies"])
            or len(set(row["dependencies"])) != len(row["dependencies"])
            or row["name"] in seen
        ):
            raise ValueError("invalid or duplicate application footprint entry")
        seen.add(row["name"])
        rows.append(row)
    return rows


def inventory(footprint: Path) -> tuple[str, ...]:
    """Return the validated application names declared in ``footprint`` without planning conflicts."""
    footprint = _ordinary(footprint.absolute())
    return tuple(row["name"] for row in _parse_footprint_apps(footprint))


def plan(
    footprint: Path, apps_root: Path, *, selected: tuple[str, ...] = (),
) -> tuple[Application, ...]:
    """Order explicit IPC dependency edges; never resolve or build packages."""
    footprint = _ordinary(footprint.absolute())
    apps_root = _ordinary(apps_root.absolute())
    rows = _parse_footprint_apps(footprint)
    applications: dict[str, Application] = {}
    app_commands: dict[str, tuple[str, ...]] = {}
    retained_bytes = 0
    for row in rows:
        name, version = row["name"], row["version"]
        source = footprint / "apps" / name
        root = apps_root / name
        if source.is_relative_to(root) or root.is_relative_to(source):
            raise ValueError("application source and installation paths must not overlap")
        if any(os.path.lexists(source / entry) for entry in (".venv", "state")):
            raise ValueError("application footprint must not contain a prepared environment or runtime state")
        declaration = _read_declaration(source)
        retained_bytes += len(declaration)
        if retained_bytes > _FOOTPRINT_DECLARATION_LIMIT:
            raise ValueError(
                f"application declarations exceed the {_FOOTPRINT_DECLARATION_LIMIT}-byte footprint budget"
                f" ({retained_bytes} bytes retained through {name})"
            )
        app = json.loads(declaration, object_pairs_hook=_unique)
        _validate_declaration(app)
        if (
            app.get("name") != name
            or app["construction"].get("runtime_version") != version
        ):
            raise ValueError(f"application differs from its footprint entry: {name}")
        _verify_setup(source)
        app_commands[name] = tuple(app["commands"])
        applications[name] = Application(
            name, version, source, root, app["root_environment"],
            declaration, tuple(row["dependencies"]),
        )
    graph = {name: app.dependencies for name, app in applications.items()}
    if any(dependency not in applications for edges in graph.values() for dependency in edges):
        raise ValueError("application footprint is missing an IPC dependency")
    try:
        ordered = tuple(TopologicalSorter(graph).static_order())
    except CycleError as error:
        raise ValueError("application footprint contains an IPC dependency cycle") from error
    if any(name not in applications for name in selected):
        raise ValueError("requested application is absent from the footprint")
    wanted = set(selected or ordered)
    for name in reversed(ordered):
        if name in wanted:
            wanted.update(graph[name])
    planned = tuple(applications[name] for name in ordered if name in wanted)
    environments: set[str] = set()
    commands: dict[str, str] = {}
    for item in planned:
        if item.environment in environments:
            raise ValueError("application root-environment declarations conflict")
        environments.add(item.environment)
        for command in app_commands[item.name]:
            if command in commands:
                raise ValueError(f"application command has multiple owners: {command}")
            commands[command] = item.name
    return planned


def _selector_path(home: Path | None = None) -> Path:
    return (Path.home() if home is None else home) / ".copilot-extensions" / "install-footprint"


def install_footprint(home: Path | None = None) -> str:
    """The profile's install-footprint selector: ``legacy`` unless it opts in with ``new``.

    A missing file selects ``legacy``; anything but exactly ``new`` or ``legacy`` (with an
    optional newline) is refused rather than guessed. ``home`` defaults to the current
    profile.
    """
    from .agent_plugin_runtime import read_install_footprint

    return read_install_footprint(Path.home() if home is None else home)


def _require_opt_in() -> None:
    """Source-form apps/<app> are Stage 1: a profile opts in with install-footprint=new."""
    if install_footprint() != "new":
        raise ValueError(
            "source-form application installation is opt-in: write 'new' to "
            f"{_selector_path()} (the legacy installation remains the default)"
        )


def plan_source(
    tree: Path, apps_root: Path, *, selected: tuple[str, ...] = (),
) -> tuple[Application, ...]:
    """Plan staging of the source-form apps/<app> directories a Main tree publishes."""
    tree = _ordinary(tree.absolute())
    apps_root = _ordinary(apps_root.absolute())
    from .self_install import _runtime_installer

    directory = _ordinary(tree / "apps")
    names: list[str] = []
    with os.scandir(directory) as entries:
        for entry in entries:
            if not entry.is_dir(follow_symlinks=False):
                raise ValueError(f"source application entry must be a directory: {entry.name}")
            names.append(entry.name)
    names.sort()
    if not 0 < len(names) <= 64:
        raise ValueError("source application tree must contain between 1 and 64 applications")
    source_identity = _runtime_installer().runtime_source
    applications: dict[str, Application] = {}
    retained_bytes = 0
    for name in names:
        if not _NAME.fullmatch(name):
            raise ValueError(f"invalid source application name: {name}")
        source = _ordinary(directory / name)
        root = apps_root / name
        if source.is_relative_to(root) or root.is_relative_to(source):
            raise ValueError("application source and installation paths must not overlap")
        if any(os.path.lexists(source / entry) for entry in (".venv", "state")):
            raise ValueError("source application must not contain a prepared environment or runtime state")
        declaration = _read_declaration(source, _SOURCE_DECLARATION)
        retained_bytes += len(declaration)
        if retained_bytes > _FOOTPRINT_DECLARATION_LIMIT:
            raise ValueError(
                f"application declarations exceed the {_FOOTPRINT_DECLARATION_LIMIT}-byte footprint budget"
            )
        _verify_setup(source, locked=False)
        # The slot name is the claimed runtime version, so the whole identity must agree
        # with the app's own package version before anything is copied under it.
        try:
            project = tomllib.loads(_read(
                source / "pyproject.toml", limit=_DECLARATION_LIMIT, label="application project",
            ).decode("utf-8"))["project"]
            package_version = project["version"]
            if not isinstance(package_version, str):
                raise TypeError("package version")
            version = source_identity.parse_source_identity(
                json.loads(declaration, object_pairs_hook=_unique),
                package_version=package_version, plugin=name,
            ).runtime_version
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(f"invalid source application declaration: {name}: {error}") from error
        if not _VERSION.fullmatch(version) or version.endswith("."):
            raise ValueError(f"invalid source application declaration: {name}")
        applications[name] = Application(
            name, version, source, root, "", declaration, (), prepared=False,
        )
    if any(name not in applications for name in selected):
        raise ValueError("requested application is absent from the source tree")
    return tuple(app for name, app in applications.items() if not selected or name in selected)


def _verify_copy(path: Path, application: Application) -> set[tuple[Path, bool]]:
    if _read_declaration(path, application.declaration_name) != application.declaration:
        raise ValueError(f"application declaration changed before setup: {application.name}")
    _verify_setup(path, locked=application.prepared)
    return _verify_tree(path, application)


def _verify_tree(path: Path, application: Application) -> set[tuple[Path, bool]]:
    def unreadable(error: OSError) -> None:
        raise error
    inputs: set[tuple[Path, bool]] = set()
    for directory, children, files in os.walk(path, followlinks=False, onerror=unreadable):
        for name in (*children, *files):
            member = _ordinary(Path(directory) / name)
            mode = member.lstat().st_mode
            if not (stat.S_ISDIR(mode) if name in children else stat.S_ISREG(mode)):
                raise ValueError(f"application input is not an ordinary file or directory: {member}")
            inputs.add((member.relative_to(path), name in children))
        if Path(directory) == path and path == application.slot:
            children[:] = [name for name in children if name not in {".venv", "state"}]
    return inputs


def select_generation(
    application: Application, current: str | None, *,
    qualify: Callable[[Path], object] | None = None,
    deadline: float | None = None,
) -> Application:
    """Reuse a qualified selection or allocate a distinct slot for damaged inputs."""
    from .self_install import _runtime_installer
    from .runtime_application_inputs import provider_root

    incoming_inputs = _verify_copy(application.source, application)
    installer = _runtime_installer()
    owner = importlib.import_module("runtime_application_install")._load(
        provider_root() / "libs" / "installer-engine" / "runtime_application_install.py",
        "_manager_application_construction",
    )
    deadline = time.monotonic() + 180 if deadline is None else deadline

    def validate(record: dict[str, Any]) -> None:
        owner._validate_application(record)
        _validate_declaration(record)
        owner._construction_metadata(record, installer.runtime, installer.engine, deadline)

    validate(json.loads(application.declaration, object_pairs_hook=_unique))
    if qualify is not None:
        try:
            qualify(application.source)
        except Exception as error:
            raise ValueError("incoming application launchers are unavailable") from error
    base = application.version
    if current and re.fullmatch(re.escape(base) + r"\.repair\.[0-9a-f]{32}", current):
        application = replace(application, version=current)
    _ordinary(application.slot)
    if not os.path.lexists(application.slot):
        return application
    installed_inputs = _verify_tree(application.slot, application)
    try:
        installed = _read_declaration(application.slot)
    except (OSError, ValueError):
        installed = None
    if installed == application.declaration:
        try:
            if not incoming_inputs <= installed_inputs:
                raise ValueError("selected application snapshot is incomplete")
            _verify_setup(application.slot)
            if qualify is not None:
                qualify(application.slot)
        except Exception:
            pass
        else:
            return application
    elif installed is not None:
        try:
            record = json.loads(installed, object_pairs_hook=_unique)
            validate(record)
        except (ValueError, UnicodeError):
            pass
        else:
            raise ValueError("application declaration conflicts with its existing generation")
    return replace(application, version=base + ".repair." + uuid.uuid4().hex)


def _selection_key(footprint: Path, applications: tuple[Application, ...]) -> str:
    digest = hashlib.sha256(_read_footprint(footprint))
    for application in applications:
        digest.update(application.name.encode("utf-8") + b"\0" + application.declaration)
    return "footprint:" + digest.hexdigest()


def _source_selection_key(applications: tuple[Application, ...]) -> str:
    digest = hashlib.sha256()
    for application in applications:
        digest.update(application.name.encode("utf-8") + b"\0" + application.declaration)
    return "source-apps:" + digest.hexdigest()


def _require_complete(
    application: Application, incoming: set[tuple[Path, bool]], retained: set[tuple[Path, bool]],
) -> None:
    # A retained slot is reused without copying, so it must already hold every incoming input.
    if not incoming <= retained:
        raise ValueError(f"retained application snapshot is incomplete: {application.name}")


def _preflight(applications: tuple[Application, ...]) -> tuple[Any, str]:
    """Reject known no-effect failures before admitting execution custody."""
    from .self_install import _runtime_installer

    environments = [app.environment for app in applications if app.environment]
    if len(set(environments)) != len(environments):
        raise ValueError("application root-environment declarations conflict")
    for application in applications:
        incoming = _verify_copy(application.source, application)
        _ordinary(application.slot)
        if os.path.lexists(application.slot):
            _require_complete(application, incoming, _verify_copy(application.slot, application))
    installer_factory: Callable[[], Any] = _runtime_installer
    installer = installer_factory()
    shell = shutil.which("pwsh" if os.name == "nt" else "sh")
    if shell is None:
        raise ValueError("application setup requires PowerShell 7 or a POSIX shell")
    return installer, shell


def _clamp_slot_uv_cache(
    process: Any, environment: dict[str, str], slot: Path, *, fallback_cache: Path, cwd: str,
) -> dict[str, str]:
    clamp = getattr(process, "clamp_same_volume_uv_cache", None)
    if callable(clamp):
        return cast(dict[str, str], clamp(
            environment, slot, fallback_cache=fallback_cache, cwd=cwd,
        ))
    # Fallback for un-materialized dev checkouts whose local scripts/ copy predates clamping.
    cache_keys = [key for key in environment if key.upper() == "UV_CACHE_DIR"]
    if not cache_keys:
        return environment
    raw = environment.get("UV_CACHE_DIR", environment[cache_keys[-1]]).strip()
    if os.name == "nt":
        slot_drive = os.path.splitdrive(str(slot.resolve()))[0].lower()
        cache_drive = os.path.splitdrive(str(Path(raw).resolve()) if raw else "")[0].lower() if raw else ""
        if raw and slot_drive and cache_drive == slot_drive:
            return environment
        updated = {key: value for key, value in environment.items() if key.upper() != "UV_CACHE_DIR"}
        updated["UV_CACHE_DIR"] = str(fallback_cache)
        return updated
    if not raw:
        updated = dict(environment)
        updated["UV_CACHE_DIR"] = str(fallback_cache)
        return updated
    return environment


def install(
    applications: tuple[Application, ...], *, stage: bool, deadline: float,
    prepared: tuple[Any, str] | None = None,
    activation: Mapping[str, Mapping[str, str]] | None = None,
    installed_roots: Mapping[str, Path] | None = None,
) -> None:
    """App setup owns environment construction, selection and actual readiness.

    ``activation`` adds environment to the named application's activation setup
    only; no other application's setup inherits it. ``installed_roots`` binds
    already-installed dependencies' root environments for every setup without
    rebuilding or activating them.
    """
    from update_driver import participant_environment
    from .application_install_phase import run_phase
    from ._windows_paths import strip_extended_path

    installer, shell = prepared if prepared is not None else _preflight(applications)
    if not stage and any(not app.prepared for app in applications):
        raise ValueError("source-form applications can only be staged: they construct no wheels of their own")
    runtime = installer.runtime
    construction = runtime._runtime_component("versioned_runtime_construction")
    process = installer.engine
    roots = {app.environment: str(app.root) for app in applications if app.environment}
    for variable, root in (installed_roots or {}).items():
        if variable in roots or any(app.root == root for app in applications):
            raise ValueError(f"installed root binding {variable} overlaps an application in this footprint")
        roots[variable] = str(root)

    def remaining() -> float:
        value = deadline - time.monotonic()
        if not math.isfinite(value) or value <= 0:
            raise TimeoutError("application installation deadline expired")
        return value

    with ExitStack() as retained:
        descriptors: dict[str, Any] = {}

        def _publish_one(application: Application) -> tuple[str, Any, ExitStack]:
            remaining()
            incoming = _verify_copy(application.source, application)
            _ordinary(application.slot)
            application.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            application.slot.parent.mkdir(parents=True, exist_ok=True)

            def verify_snapshot(
                path: Path, app: Application = application,
                expected: set[tuple[Path, bool]] = incoming,
            ) -> None:
                _require_complete(app, expected, _verify_copy(path, app))

            app_stack = ExitStack()
            try:
                with runtime.construction_lease(application.root, application.version, timeout=remaining()):
                    construction.publish_source_snapshot(
                        application.source, application.slot.parent, application.version,
                        runtime=runtime, verify=verify_snapshot, on_progress=remaining,
                    )
                    _slot, desc = app_stack.enter_context(runtime.retention_custody(
                        application.root, application.version,
                        require_installed=False, timeout=remaining(),
                    ))
                return application.name, desc, app_stack
            except BaseException:
                app_stack.close()
                raise

        if len(applications) <= 1:
            for application in applications:
                app_name, desc, app_stack = _publish_one(application)
                retained.push(app_stack.pop_all())
                descriptors[app_name] = desc
        else:
            from concurrent.futures import Future, ThreadPoolExecutor

            pool = ThreadPoolExecutor(max_workers=min(4, len(applications)))
            futs: list[Future[tuple[str, int | None, ExitStack]]] = []
            transferred: set[int] = set()
            first_err: BaseException | None = None
            try:
                for app in applications:
                    futs.append(pool.submit(_publish_one, app))
                for idx, fut in enumerate(futs):
                    try:
                        app_name, desc, app_stack = fut.result()
                    except Exception as exc:
                        if first_err is None:
                            first_err = exc
                        continue
                    retained.push(app_stack.pop_all())
                    descriptors[app_name] = desc
                    transferred.add(idx)
            finally:
                pool.shutdown(wait=True, cancel_futures=True)
                for idx, fut in enumerate(futs):
                    if idx in transferred or not fut.done() or fut.cancelled():
                        continue
                    try:
                        _name, _desc, leftover = fut.result(timeout=0)
                    except BaseException:
                        continue
                    leftover.close()
            if first_err is not None:
                raise first_err
        live_fds = _live_output_fds()
        for staging in ((True,) if stage else (True, False)):
            def prepare(application: Application) -> Callable[[], subprocess.CompletedProcess[str]]:
                remaining()
                _verify_copy(application.slot, application)
                entry = application.slot / "bin" / ("setup.ps1" if os.name == "nt" else "setup.sh")
                # PowerShell's -File authorization check rejects extended Windows paths.
                script = strip_extended_path(entry)
                if script != entry and not script.samefile(entry):
                    raise ValueError("Setup script path does not identify the verified slot entry")
                command = (
                    [shell, "-NoProfile", "-File", str(script)] if os.name == "nt"
                    else [shell, str(entry)]
                )
                if staging:
                    command.append("--stage")
                child_cwd = Path(application.slot.anchor) if os.name == "nt" else application.slot
                environment = {
                    key: value for key, value in os.environ.items()
                    if key.upper() not in {
                        *roots, "PYTHONPATH", "PYTHONHOME",
                        "VIRTUAL_ENV", "__PYVENV_LAUNCHER__",
                        "UV_NO_CACHE", "UV_LINK_MODE",
                    }
                }
                environment["UV_NO_CACHE"] = "0"
                environment = _clamp_slot_uv_cache(
                    process, environment, application.slot,
                    fallback_cache=application.root / "cache" / "uv", cwd=str(child_cwd),
                )
                environment.update(roots)
                environment.update(participant_environment())
                if not staging:
                    environment.update((activation or {}).get(application.name, {}))

                def invoke() -> subprocess.CompletedProcess[str]:
                    return cast(subprocess.CompletedProcess[str], process.run_owned(
                        command, cwd=child_cwd,
                        env=environment, timeout=remaining(), deadline=deadline, procutil=agent_procutil,
                        construction_fd=descriptors[application.name], runtime_root=application.root,
                        runtime_version=application.version, runtime_path=Path(runtime.__file__),
                        allow_breakaway=not staging,
                        output_fds=live_fds or None,
                    ))

                return invoke

            phase_name = "stage" if staging else "activate"
            from .runtime_source_prepare import _preparation_heartbeat

            with _preparation_heartbeat(f"footprint-{phase_name}"):
                run_phase(
                    applications, phase_name, prepare,
                    streamed_streams=_relayed_streams(live_fds, windows_retained=(os.name == "nt")),
                )


def _relayed_streams(live_fds: Mapping[str, int], *, windows_retained: bool) -> tuple[str, ...]:
    """Match run_phase replay suppression to installer_engine_process.run_owned routing.

    On Windows with a retained construction descriptor, the guardian runner
    merges both child stdout and stderr onto guardian stderr and relays them
    only when ``stderr`` is present in ``output_fds``. On POSIX each stream is
    relayed independently.
    """
    if windows_retained:
        return ("stdout", "stderr") if "stderr" in live_fds else ()
    return tuple(live_fds)


def _live_output_fds() -> dict[str, int]:
    """Return real OS stdout/stderr descriptors for live ByteRelay forwarding."""
    fds: dict[str, int] = {}
    for name, stream in (("stdout", sys.stdout), ("stderr", sys.stderr)):
        try:
            stream.flush()
            fd = stream.fileno()
        except (AttributeError, OSError, ValueError):
            continue
        if isinstance(fd, int) and fd >= 0:
            fds[name] = fd
    return fds


def _ensure_utf8_streams() -> None:
    """Relay application output safely on a redirected legacy-codepage stream.

    A driver-owned request child relays each slot's setup output (for example
    a check-mark status glyph) to its own stdout, which Windows opens with the
    ANSI codepage when redirected. Mirrors ``__main__._ensure_utf8_streams``.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="backslashreplace")
        except (OSError, ValueError):
            pass


def main(argv: list[str] | None = None) -> int:
    import update_driver as driver

    _ensure_utf8_streams()
    parser = argparse.ArgumentParser(prog="worktree-manager-install", allow_abbrev=False)
    parser.add_argument("footprint", type=Path)
    parser.add_argument("--source", action="store_true", help=(
        "treat the positional path as a promoted tree whose apps/<app> directories are "
        "source-form applications; opt-in, stage-only"
    ))
    parser.add_argument("--apps-root", type=Path)
    parser.add_argument("--app", action="append", default=[])
    parser.add_argument("--stage", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--timeout", type=float, default=1800.0)
    parser.add_argument("--root-binding", action="append", default=[], metavar="VARIABLE=ROOT", help=(
        "bind an already-installed dependency's root environment for setup; never rebuilt or activated"
    ))
    arguments = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(arguments)
    if not math.isfinite(args.timeout) or not 0 < args.timeout <= 7200:
        parser.error("--timeout must be finite seconds in (0, 7200]")
    if args.apps_root is not None and not args.apps_root.expanduser().is_absolute():
        parser.error("--apps-root must be absolute")
    if args.source and args.apply and not args.stage:
        parser.error("--source installs stage only: add --stage")
    footprint = args.footprint.expanduser().absolute()
    apps_root = (args.apps_root or Path.home() / ".copilot-extensions" / "apps").expanduser().absolute()
    installed_roots: dict[str, Path] = {}
    for binding in args.root_binding:
        variable, _, root = str(binding).partition("=")
        if (
            not re.fullmatch(r"[A-Z][A-Z0-9_]*(?:_ROOT|_HOME|_INSTALL_DIR)", variable)
            or variable in installed_roots or not root or Path(root).parent != apps_root
        ):
            parser.error("--root-binding needs a unique VARIABLE=<apps-root>/<app> for an installed application")
        installed_roots[variable] = Path(root)
    normalized = [
        str(footprint), "--apps-root", str(apps_root), "--timeout", str(args.timeout),
        *(["--source"] if args.source else []),
        *(flag for name in args.app for flag in ("--app", name)),
        *(flag for variable, root in sorted(installed_roots.items())
          for flag in ("--root-binding", f"{variable}={root}")),
        *(["--stage"] if args.stage else []), *(["--apply"] if args.apply else []),
    ]
    try:
        if args.source:
            # The driver-owned child re-runs this request after the parent has passed the gate.
            if driver.borrowed_custody() is None:
                _require_opt_in()
            applications = plan_source(footprint, apps_root, selected=tuple(args.app))
            selection = _source_selection_key(applications)
        else:
            applications = plan(footprint, apps_root, selected=tuple(args.app))
            selection = _selection_key(footprint, applications)
        if not args.apply:
            print(json.dumps({
                "state": "planned", "stage_only": args.stage,
                "applications": [app.name for app in applications],
                "slots": [str(app.slot) for app in applications],
            }))
            return 0
        prepared = _preflight(applications)
        custody = driver.borrowed_custody()
        if custody is not None:
            with custody:
                request = cast("driver.Request", driver.status(custody.request_id, root=custody.root))
                if (
                    request.state != "running" or request.spec.backend != _BACKEND
                    or request.spec.argv != tuple(normalized)
                    or request.spec.source != selection
                ):
                    raise driver.StateError("Manager does not own this application installation request")
                custody.assert_owned()
                failure = None
                with custody.execution_scope():
                    try:
                        install(
                            applications, stage=args.stage,
                            deadline=time.monotonic() + args.timeout, prepared=prepared,
                            installed_roots=installed_roots,
                        )
                    except subprocess.CalledProcessError as error:
                        # The canonical child owner confirmed exit and descendant settlement.
                        failure = error
                if failure is not None:
                    raise failure
                print(json.dumps({"state": "staged" if args.stage else "installed"}))
                return 0
        command, environment = driver.runtime_command(_MODULE, normalized)
        spec = driver.RequestSpec(
            _BACKEND, tuple(normalized), project=str(apps_root),
            cwd=str(footprint), source=selection,
        )
        runner = driver.TrustedRunner(
            command, str(footprint), timeout=args.timeout, env=tuple(environment.items()),
        )
        explicit_params = inspect.signature(driver.run_explicit).parameters
        supports_admitted = (
            "on_admitted" in explicit_params
            or any(param.kind is inspect.Parameter.VAR_KEYWORD for param in explicit_params.values())
        )
        if supports_admitted:
            tail_stop = threading.Event()
            tail_state: dict[str, Any] = {
                "path": None,
                "offset": 0,
                "decoder": codecs.getincrementaldecoder("utf-8")(errors="replace"),
                "thread": None,
            }

            def _drain_log() -> None:
                log_path = tail_state["path"]
                if log_path is None or not log_path.exists():
                    return
                try:
                    with log_path.open("rb") as logfile:
                        logfile.seek(int(tail_state["offset"]))
                        data = logfile.read(65536)
                        tail_state["offset"] = logfile.tell()
                except OSError:
                    return
                if data:
                    try:
                        sys.stdout.write(tail_state["decoder"].decode(data))
                        sys.stdout.flush()
                    except (OSError, ValueError):
                        pass

            def _tail_loop() -> None:
                while not tail_stop.is_set():
                    _drain_log()
                    tail_stop.wait(0.1)

            def _on_admitted(admitted: Any) -> None:
                log_path = getattr(admitted, "log_path", None)
                if log_path is None:
                    return
                tail_state["path"] = Path(log_path)
                thread = threading.Thread(target=_tail_loop, daemon=True)
                tail_state["thread"] = thread
                thread.start()

            try:
                result = driver.run_explicit(spec, runner=runner, on_admitted=_on_admitted)
            finally:
                tail_stop.set()
                thread = tail_state["thread"]
                if thread is not None:
                    thread.join(timeout=2.0)
                if tail_state["path"] is not None:
                    while True:
                        before = int(tail_state["offset"])
                        _drain_log()
                        if int(tail_state["offset"]) == before:
                            break
                    trailing = tail_state["decoder"].decode(b"", final=True)
                    if trailing:
                        try:
                            sys.stdout.write(trailing)
                            sys.stdout.flush()
                        except (OSError, ValueError):
                            pass
            observed = driver.wait(result.id, output=None if tail_state["path"] is not None else sys.stdout)
        else:
            result = driver.run_explicit(spec, runner=runner)
            observed = driver.wait(result.id, output=sys.stdout)
        return _admitted_exit(
            observed.exit_code if observed.state == "completed" and observed.exit_code is not None else 1
        )
    except subprocess.CalledProcessError as error:
        if error.stdout:
            print(error.stdout[-65536:], end="")
        if error.stderr:
            print(error.stderr[-65536:], end="", file=sys.stderr)
        return _admitted_exit(error.returncode)
    except (driver.DriverError, driver.ParticipantError, ImportError, OSError, ValueError, RuntimeError,
            subprocess.SubprocessError) as error:
        print(f"Application installation: {error}", file=sys.stderr)
        if isinstance(error, driver.StateError) and str(error) == BUSY_REASON:
            return BUSY_EXIT
        return 1


def _admitted_exit(code: int) -> int:
    """An admitted request's exit code, never the reserved busy-and-not-admitted code."""
    return 1 if code == BUSY_EXIT else code


if __name__ == "__main__":
    raise SystemExit(main())
