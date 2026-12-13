"""What ``footprint migrate`` hands its own lifecycle verbs.

The migration holds user-scope maintenance while it stops, switches and starts
services, and every gated launcher refuses invocations during maintenance. Its
own verbs carry its maintenance token in a private environment variable that
the shared installation-context resolution admits only on an exact match with
the active sidecar; the token never appears on a command line or in a log. A
gate older than that admission would refuse them, so a migration refuses
before entering maintenance when an installed or staged gate lacks it.

Services that run against an explicit configuration root (the vault) start
again with the root their stopped process carried.
"""

from __future__ import annotations

import re
import zipfile
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path

from .footprint_migration_processes import ProcessInfo

# The canonical resolver carries this line exactly when it admits the env token.
ADMISSION_MARKER = b"# maintenance admission: token-env-v1"
INDEX_LIFECYCLE_MARKER = b"# maintenance lifecycle admission: index-v1"
_RESOLVERS = ("_installation_context_maintenance.py", "installation-context.sh")
_GATE_DIRECTORIES = ("bin/installation-context", "scripts/installation-context")
_ARGUMENT = re.compile(r'(?:[^\s"]+|"[^"]*")+')
# Activation defers what undoing a failed switch could not stop: dispatch
# supervisors start autonomous sessions, and a Bridge daemon may host them.
# Each defers in the module its activation start runs, until the switch commits.
_DEFERRALS = {
    "agent-dispatch": ("agent_dispatch/source_start.py", "AGENT_DISPATCH_DEFER_SUPERVISOR"),
    "agent-bridge": ("agent_bridge/source_start.py", "AGENT_BRIDGE_NO_ENSURE"),
}
ACTIVATION_DEFERRALS = {app: {variable: "1"} for app, (_module, variable) in _DEFERRALS.items()}


def admission_env() -> str:
    from . import _installation_context as facade

    return str(getattr(facade, "MAINTENANCE_ADMISSION_ENV"))


def admitted_environment(environment: Mapping[str, str], token: str | None) -> dict[str, str]:
    """``environment`` plus the token, for one lifecycle verb's child only."""
    child = dict(environment)
    if token:
        child[admission_env()] = token
    return child


def _unmarked(files: Iterable[Path], marker: bytes = ADMISSION_MARKER) -> list[str]:
    gaps = []
    for path in files:
        try:
            if marker not in path.read_bytes():
                gaps.append(str(path))
        except OSError:
            gaps.append(str(path))
    return gaps


def installed_gaps(
    home: Path, apps: Iterable[str], *, active_apps: Iterable[str] = (),
) -> dict[str, list[str]]:
    """Installed gate resolvers that would refuse the migration's own verbs, per app.

    A legacy global launcher runs its gate from ``~/.<app>/bin`` or from the
    resolved active payload root (global launcher ``<PREFIX>_PAYLOAD_ROOT``,
    ``current-version`` snapshot, ``installed-plugins``, or ``payload-dir``
    last); an app without such a gate is not gated. When ``agent-index`` is in
    ``active_apps`` (running or owed a restart), its legacy ``runtime-gate``
    must also admit maintenance-scoped lifecycle verbs from outside an opted-in
    repository.
    """
    from .footprint_migration_services import resolve_payload_root, side_launcher

    active = set(active_apps)
    result: dict[str, list[str]] = {}
    for app in apps:
        payload = resolve_payload_root(home, app, "legacy")
        selected, _pin = side_launcher(home, app, "legacy")
        if payload is not None and selected is not None and selected.parent == payload / "scripts":
            roots = [payload]
        else:
            roots = [home / f".{app}"]
            if payload is not None and payload not in roots:
                roots.append(payload)
        files = [
            root / directory / name for root in roots for directory in _GATE_DIRECTORIES
            for name in _RESOLVERS if (root / directory / name).is_file()
        ]
        gaps = _unmarked(files)
        if app == "agent-index" and app in active and selected is not None:
            if selected.name in ("runtime-gate.ps1", "runtime-gate.sh"):
                gaps.extend(_unmarked([selected], marker=INDEX_LIFECYCLE_MARKER))
            elif _pin:
                gaps.append(str(selected))
        if gaps:
            result[app] = gaps
    return result


def _is_gate(parts: Sequence[str]) -> bool:
    """A gate resolver sits in ``scripts``/``bin`` ``installation-context`` or in a package.

    Frozen snapshots nested under a ``libs`` tree are not consulted by launchers.
    """
    if len(parts) >= 3 and parts[-2] == "installation-context":
        return parts[-3] in ("scripts", "bin")
    return parts[-1] == _RESOLVERS[0] and "libs" not in parts


def _members(source: Path, module: str) -> Iterator[tuple[str, bytes | None]]:
    """Each copy of package ``module`` in an application's files and wheels, with its bytes."""
    for path in source.rglob(module.rsplit("/", 1)[-1]):
        if path.as_posix().endswith(module):
            try:
                yield str(path), path.read_bytes()
            except OSError:
                yield str(path), None
    for wheel in source.rglob("*.whl"):
        try:
            with zipfile.ZipFile(wheel) as archive:
                for member in archive.namelist():
                    if member.endswith(module):
                        yield f"{wheel}!{member}", archive.read(member)
        except (OSError, zipfile.BadZipFile) as error:
            yield f"{wheel}: {type(error).__name__}", None


def deferral_gaps(footprint: Path, apps: Iterable[str]) -> dict[str, list[str]]:
    """Staged applications whose activation start would ignore its deferral.

    Activation then starts a writer that undoing a failed switch cannot stop.
    """
    result: dict[str, list[str]] = {}
    for app in apps:
        deferral = _DEFERRALS.get(app)
        source = footprint / "apps" / app
        if deferral is None or not source.is_dir():
            continue
        module, variable = deferral
        found = list(_members(source, module))
        gaps = [where for where, data in found if data is None or variable.encode() not in data]
        if not found:
            gaps.append(f"{source}: {module} not found")
        if gaps:
            result[app] = gaps
    return result


def staged_gaps(footprint: Path, apps: Iterable[str]) -> dict[str, list[str]]:
    """Resolvers in a footprint's applications (files and wheel members) lacking admission."""
    result: dict[str, list[str]] = {}
    for app in apps:
        source = footprint / "apps" / app
        if not source.is_dir():
            continue
        gaps = _unmarked(
            path for name in _RESOLVERS for path in source.rglob(name)
            if _is_gate(path.relative_to(source).parts)
        )
        for wheel in source.rglob("*.whl"):
            try:
                with zipfile.ZipFile(wheel) as archive:
                    for member in archive.namelist():
                        if member.rsplit("/", 1)[-1] in _RESOLVERS and _is_gate(
                            member.split("/"),
                        ) and ADMISSION_MARKER not in archive.read(member):
                            gaps.append(f"{wheel}!{member}")
            except (OSError, zipfile.BadZipFile) as error:
                gaps.append(f"{wheel}: {type(error).__name__}")
        if gaps:
            result[app] = gaps
    return result


def _arguments(process: ProcessInfo) -> list[str]:
    if process.argv is not None:
        return list(process.argv)
    return [token.replace('"', "") for token in _ARGUMENT.findall(process.cmdline or "")]


def _value(arguments: list[str], start: int, exact: bool) -> str:
    """The option value at `start`; a flattened line may have split it at spaces."""
    if not exact:
        for end in range(len(arguments), start + 1, -1):
            joined = " ".join(arguments[start:end])
            if Path(joined).is_dir():
                return joined
    return arguments[start]


def configuration_prefix(processes: Sequence[ProcessInfo]) -> tuple[str, ...]:
    """The global vault options that reselect the root a stopped service ran with.

    Arguments keep their boundaries where the census has them; a flattened
    display line takes the longest space-joined run that names a directory.
    A native default owner is reselected by the vault's own default-owner
    configuration, so it starts without an explicit root; so does a service
    whose command line names no root, or names more than one.
    """
    roots: set[str] = set()
    for process in processes:
        arguments = _arguments(process)
        exact = process.argv is not None
        if "--native-default-owner" in arguments:
            return ()
        for index, argument in enumerate(arguments):
            if argument == "--configuration-root" and index + 1 < len(arguments):
                roots.add(_value(arguments, index + 1, exact))
            elif argument.startswith("--configuration-root="):
                split = [argument.partition("=")[2], *arguments[index + 1:]]
                roots.add(_value(split, 0, exact))
    return ("--configuration-root", roots.pop()) if len(roots) == 1 else ()
