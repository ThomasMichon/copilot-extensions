"""Opt-in ``versioned-python-tool`` manager for ``package`` resources.

Installs a local Python project as a *managed tool* made of immutable version
slots, the same layout the plugin's own runtime uses (``versioned_runtime``):

    <install_root>/versions/<generation>/    private venv holding the built wheel
    <install_root>/current-version           atomic selector (plain text)
    <install_root>/launcher/                 stdlib launcher + the runtime helpers
    <bin_dir>/<entry>[.cmd]                  shared-directory launcher per entry point

A reconcile takes one kernel lease (``versioned_runtime``'s ``_kernel_lease``,
kind ``reconcile``) on the install root, so a concurrent reconcile waits or is
reported blocked. The lock file is never deleted and the OS releases it when
its holder dies; nothing here reads a PID or a timestamp to decide ownership.

The install root belongs to exactly one tool: it carries an ownership record
(``.agent-machines-tool.json``: manager and id) written under that lease. A root
that is non-empty without the record, or that records another id, is refused with
no changes (also for a dry run), so two tools can never flip each other's
selector or collect each other's generations.

Under the lease it re-checks, then builds a wheel from a copy of the source staged
inside the root (``staging/<generation>/``, reclaimed with the candidate's
construction lease), installs it into a *new* generation through
``installer_engine_process.run_owned`` (holding that slot's construction lease),
verifies the version and every declared entry point, marks the slot complete and
only then switches ``current-version``. What may be reused is decided by the
source fingerprint *and* the declaration (interpreter, entry points), and a reused
generation is verified like a fresh one. All launchers are published before the
selector moves; if anything fails the old selection stays and the launchers this
run created are removed. A failed build, install or verification leaves the
previous selection untouched. If a child's process tree
cannot be confirmed stopped (a timeout or stop-API error), nothing is switched
and the unconfirmed candidate (and its staging) is kept: its construction lease
stays held by the installer guardian while it runs, cleanup skips it, and the
next run retries into a new generation.

Launchers resolve the selected generation once per start and hold a shared
retention lease on it while the tool runs, so a switch never changes a running
process and cleanup never removes a slot a launcher (or any live process) still
uses. After a switch, idle generations other than the current one and the one
just replaced (kept for rollback) are removed.

The interpreter is project-owned and uv-managed only (the install contract's
*project-owned managed Python*). The request is the declaration's ``python``
option, else the project's ``[project] requires-python``; without either the
reconcile fails rather than let uv pick a default. Construction passes
``--managed-python --python <request>`` to ``uv build`` and ``uv venv`` with the
interpreter-selection environment removed (``agent_procutil.managed_python``'s
list), so neither a system Python nor ``UV_PYTHON``/``VIRTUAL_ENV`` can be chosen.
Launchers record no interpreter: each start asks ``uv python find --system
--no-project --managed-python --no-python-downloads --offline --no-config`` for
the same request under the same cleared environment, so a launch never downloads
Python, never borrows agent-machines' own interpreter and never falls back to
another one. When the prepared interpreter (or the slot's managed base) is
missing, the launch exits 69 with a message that names ``agent-machines
restore``, and the next reconcile rebuilds a slot whose managed base is gone.

The runtime helpers (``versioned_runtime`` and friends, ``installer_engine_process``)
come from the payload's ``scripts`` directory: ``AGENT_MACHINES_PAYLOAD_ROOT`` (set by
the plugin's own launchers), else the install record the PATH binstub uses to find its
payload (``~/.agent-machines/payload-dir``; the binstub does not set the variable), else
the source tree's own ``scripts`` directory. They are never looked up relative to the
installed package, which lives in a separate runtime environment.

The manager only supports a local project ``source: {path: ...}`` and explicit
``entry_points``. A launcher is created with an atomic no-overwrite publish, so
two installs racing for one name in a shared directory leave exactly one winner
and the loser changes nothing; it never overwrites a launcher it does not own.
``--dry-run`` (``dry_run=True``) performs no writes: it reads state without taking
a lease.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import ModuleType
from typing import Any, cast

# The prepared-only UV boundary's interpreter-selection variables (reused, not restated): cleared
# for every construction child and for the launchers' managed-interpreter lookup.
from agent_procutil.managed_python import _SELECTION_ENV

from .managed_python_tool_assets import LAUNCHER_PY, VERIFY

MANAGER = "versioned-python-tool"
PLATFORMS = frozenset({"windows", "linux", "wsl"})
#: Exported by the ``agent-machines`` launcher: the payload (plugin) directory it runs from.
PAYLOAD_ROOT_ENV = "AGENT_MACHINES_PAYLOAD_ROOT"
OWNER_FILE = ".agent-machines-tool.json"
STAGING_DIR = "staging"
#: What the vendored kernel leases leave behind in an otherwise empty root (never deleted).
_LEASE_DIR = re.compile(r"\.[a-z]+-leases")

#: Declaration fields this manager accepts (besides the common resource fields).
_COMMON_FIELDS = frozenset({
    "type", "id", "manager", "platforms", "gate", "owner", "maintenance_safe", "authority", "state",
})
_OPTION_FIELDS = ("install_root", "bin_dir", "python")
_FIELDS = _COMMON_FIELDS | {"source", "entry_points", *_OPTION_FIELDS}
#: Pin/compat fields of other managers: the version comes from the project itself.
_REJECTED = ("version", "minimum_version", "blocked_versions", "pin", "unpin", "process_guard")

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_SLOT_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
#: An interpreter request (a version, specifier list or uv request key) that the launchers can
#: embed literally in cmd and sh: no quoting, expansion or command characters.
_REQUEST = re.compile(r"[A-Za-z0-9.,<>=!~*+_][A-Za-z0-9.,<>=!~*+_ -]*")

#: The prepared-only lookup each launch runs (``agent_procutil.managed_python.resolve_runtime_python``
#: and ``runtime_application_binstubs.slot_binstubs`` flags): never a download, a project, a config
#: file, the network or a virtual environment.
FIND_ARGS = (
    "python", "find", "--system", "--no-project", "--managed-python", "--no-python-downloads",
    "--offline", "--no-config",
)
#: Launch exit codes: no prepared interpreter, no active version (pin failures exit 75).
EXIT_UNAVAILABLE = 69
EXIT_NO_VERSION = 70

LOCK_NAME = "install"
LOCK_KIND = "reconcile"
LOCK_TIMEOUT_S = 300.0
CONSTRUCTION_TIMEOUT_S = 60.0
CHILD_TIMEOUT_S = 600.0
OWNER_PREFIX = "agent-machines versioned-python-tool"

#: The runtime helper family copied next to the launcher (one module imports the rest).
RUNTIME_FILES = (
    "versioned_runtime.py", "versioned_runtime_leases.py", "versioned_runtime_source.py",
    "versioned_runtime_identity.py", "versioned_runtime_fingerprint.py",
    "versioned_runtime_construction.py", "versioned_runtime_publication.py",
    "versioned_runtime_cache.py",
)
#: Everything this manager loads or copies from a ``scripts`` directory.
_REQUIRED_HELPERS = (*RUNTIME_FILES, "installer_engine_process.py")

_SKIP_DIRS = frozenset({
    "__pycache__", ".git", ".venv", "venv", "build", "dist", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", ".tox",
})

class ToolError(Exception):
    """A reconcile failure; the previously selected generation is untouched."""


class Blocked(ToolError):
    """Refused before any change (foreign launcher, contention, no uv)."""


class ChildFailed(ToolError):
    """A child exited non-zero, timed out or could not start; its tree is confirmed stopped."""


class Unconfirmed(ToolError):
    """A child's process tree could not be confirmed stopped: nothing is switched or deleted."""


class _NotReusable(ToolError):
    """An existing generation matches by fingerprint but does not verify; build a new one instead."""


@dataclass
class Published:
    """The launchers one run wrote, so a failed run can put the shared directory back."""

    created: dict[Path, str] = field(default_factory=dict)  # path -> entry
    replaced: dict[Path, tuple[str, bytes]] = field(default_factory=dict)  # path -> (entry, old bytes)


@dataclass(frozen=True)
class Outcome:
    """What a reconcile did, independent of the resource-result type."""

    action: str  # none | install | update | repair | blocked | error | skip
    changed: bool = False
    detail: str = ""
    reason: str | None = None

    def as_result(self, dry_run: bool) -> tuple[bool, bool, str, dict[str, Any]]:
        """The ``ResourceResult`` fields: ``(changed, dry_run, action, extra keyword fields)``."""
        if self.action == "skip":
            return False, dry_run, "skip", {"skipped_reason": self.reason}
        if self.action == "blocked":
            return False, dry_run, "blocked", {"detail": self.detail, "blocked_reason": self.reason}
        if self.action == "error":
            return True, False, "error", {"detail": self.detail}
        return self.changed, dry_run, self.action, {"detail": self.detail}


@dataclass(frozen=True)
class ToolSpec:
    name: str
    source: Path
    entry_points: tuple[str, ...]
    root: Path
    bin_dir: Path
    python: str | None
    scripts: Path | None = None  # the helper directory in use (``_scripts_dir``)


@dataclass(frozen=True)
class Custody:
    """The construction custody ``run_owned`` needs to keep a candidate slot owned."""

    runtime: ModuleType
    root: Path
    generation: str
    descriptor: int


@dataclass(frozen=True)
class Plan:
    action: str
    current: str | None


# --------------------------------------------------------------------------- #
# Declaration: validation and merge
# --------------------------------------------------------------------------- #
def validate(decl: dict[str, Any]) -> None:
    """Raise ``ValueError`` for an invalid ``versioned-python-tool`` declaration."""
    for key in _REJECTED:
        if key in decl:
            raise ValueError(
                f"package manager '{MANAGER}' takes its version from the project: '{key}' is unsupported"
            )
    unknown = sorted(set(decl) - _FIELDS)
    if unknown:
        raise ValueError(f"package manager '{MANAGER}' does not accept {unknown}")
    if decl.get("state", "present") != "present":
        raise ValueError(f"package manager '{MANAGER}' supports only state: present")
    if not isinstance(decl.get("id"), str) or not _NAME.fullmatch(decl["id"]):
        raise ValueError(f"package manager '{MANAGER}' needs an id of letters, digits, '.', '_' or '-'")
    source = decl.get("source")
    if (
        not isinstance(source, dict) or set(source) != {"path"}
        or not isinstance(source["path"], str) or not source["path"].strip()
        or source["path"].startswith("-")
    ):
        raise ValueError(f"package manager '{MANAGER}' needs source: {{path: <project directory>}}")
    entries = decl.get("entry_points")
    if (
        not isinstance(entries, list) or not entries
        or not all(isinstance(e, str) and _NAME.fullmatch(e) for e in entries)
        or len(set(entries)) != len(entries)
    ):
        raise ValueError(
            f"package manager '{MANAGER}' needs entry_points: a non-empty list of unique command names"
        )
    for key in _OPTION_FIELDS:
        value = decl.get(key)
        if key in decl and (not isinstance(value, str) or not value.strip() or value.startswith("-")):
            raise ValueError(f"package manager '{MANAGER}' option '{key}' must be a non-empty string")


def merge_options(declarations: list[dict[str, Any]], package_id: str) -> tuple[dict[str, Any], list[str]]:
    """Merge the manager's options across declarations; return options and conflict messages."""
    options: dict[str, Any] = {}
    problems: list[str] = []
    for key in _OPTION_FIELDS:
        values = sorted({str(d[key]) for d in declarations if d.get(key)})
        if len(values) > 1:
            problems.append(
                f"package '{package_id}' ({MANAGER}) declares conflicting {key} values {values} across packages."
            )
        elif values:
            options[key] = values[0]
    entries = sorted({e for d in declarations for e in d.get("entry_points", [])})
    if entries:
        options["entry_points"] = entries
    return options, problems


# --------------------------------------------------------------------------- #
# Environment seams (tests replace these)
# --------------------------------------------------------------------------- #
def _windows() -> bool:
    return os.name == "nt"


_modules: dict[str, ModuleType] = {}


def _scripts_dir(home: Path | None = None) -> Path:
    """The payload's ``scripts`` directory holding the runtime helpers.

    Deployed, ``agent_machines`` is installed in a runtime environment that is separate from the
    payload, so the helpers are found through (1) the payload the plugin's own launchers export
    (``AGENT_MACHINES_PAYLOAD_ROOT``), (2) the install record the PATH binstub uses to find its
    payload (``<home>/.agent-machines/payload-dir``; the binstub runs the runtime without the
    variable) and only then (3) the package's own source tree (a checkout, an editable install).
    A directory counts only if it holds every helper.
    """
    candidates: list[Path] = []
    declared = os.environ.get(PAYLOAD_ROOT_ENV)
    if declared and Path(declared).is_absolute():
        candidates.append(Path(declared) / "scripts")
    if home is not None:
        try:
            recorded = (home / ".agent-machines" / "payload-dir").read_text(encoding="utf-8").strip()
        except OSError:
            recorded = ""
        if recorded and Path(recorded).is_absolute():
            candidates.append(Path(recorded) / "scripts")
    candidates.append(Path(__file__).resolve().parents[2] / "scripts")
    for scripts in candidates:
        if all((scripts / name).is_file() for name in _REQUIRED_HELPERS):
            return scripts
    raise ToolError(
        "the agent-machines runtime helpers (scripts/versioned_runtime.py and its family) were not "
        f"found; looked in {', '.join(str(path) for path in candidates)}. Run through the "
        f"agent-machines launcher, or set {PAYLOAD_ROOT_ENV} to the agent-machines payload directory"
    )


def _load_file_module(name: str, path: Path) -> ModuleType:
    if name not in _modules:
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise ToolError(f"runtime helper is unavailable: {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(name, None)
            raise
        _modules[name] = module
    return _modules[name]


def _load_runtime(scripts: Path | None = None) -> ModuleType:
    return _load_file_module(
        "_agent_machines_tool_runtime", (scripts or _scripts_dir()) / "versioned_runtime.py",
    )


def _owned_module(scripts: Path | None = None) -> ModuleType:
    return _load_file_module(
        "_agent_machines_tool_owned_process", (scripts or _scripts_dir()) / "installer_engine_process.py",
    )


def _procutil() -> ModuleType | None:
    if not _windows():
        return None
    import agent_procutil

    return agent_procutil


def _output(stdout: str | bytes | None, stderr: str | bytes | None) -> str:
    def text(data: str | bytes | None) -> str:
        if data is None:
            return ""
        return data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data

    return f"--- stdout ---\n{text(stdout).rstrip()}\n--- stderr ---\n{text(stderr).rstrip()}"


def _child_env() -> dict[str, str]:
    """The environment of every construction child: interpreter selection removed.

    The same variables the prepared-only UV boundary strips, so ``--managed-python --python
    <request>`` is the only selection input (operator settings such as ``UV_PYTHON_INSTALL_DIR``
    stay).
    """
    return {key: value for key, value in os.environ.items() if key.upper() not in _SELECTION_ENV}


def _run_child(
    argv: list[str], *, cwd: Path, timeout: float, custody: Custody,
) -> subprocess.CompletedProcess[str]:
    """Run one child under ``run_owned``; settled failures become ``ChildFailed``.

    Anything else it raises (a stop-API or teardown error) is deliberately not
    translated: the caller treats it as an unconfirmed process tree.
    """
    owned = _owned_module(Path(cast(str, custody.runtime.__file__)).parent)  # the helpers already in use
    command = subprocess.list2cmdline(argv)
    try:
        return cast(subprocess.CompletedProcess[str], owned.run_owned(
            argv, cwd=cwd, env=_child_env(), timeout=timeout, procutil=_procutil(),
            construction_fd=custody.descriptor, runtime_root=custody.root,
            runtime_version=custody.generation, runtime_path=Path(cast(str, custody.runtime.__file__)),
        ))
    except subprocess.CalledProcessError as exc:
        raise ChildFailed(f"`{command}` exited {exc.returncode}\n{_output(exc.stdout, exc.stderr)}") from exc
    except owned.ChildTimeoutExpired as exc:
        raise ChildFailed(
            f"`{command}` timed out after {timeout:g}s; its process tree is confirmed stopped\n"
            f"{_output(exc.stdout, exc.stderr)}"
        ) from exc
    except owned.ChildLaunchError as exc:
        raise ChildFailed(f"`{command}` could not start: {exc}") from exc


def _child(argv: list[str], *, cwd: Path, custody: Custody) -> subprocess.CompletedProcess[str]:
    result = _run_child(argv, cwd=cwd, timeout=CHILD_TIMEOUT_S, custody=custody)
    if result.returncode != 0:
        raise ChildFailed(
            f"`{subprocess.list2cmdline(argv)}` exited {result.returncode}\n"
            f"{_output(result.stdout, result.stderr)}"
        )
    return result


# --------------------------------------------------------------------------- #
# Spec, project and fingerprint
# --------------------------------------------------------------------------- #
def _anchor(value: str, home: Path) -> Path:
    if value == "~" or value.startswith(("~/", "~\\")):
        path = home / value[2:]
    else:
        path = Path(value)
    if not path.is_absolute():
        raise ToolError(f"path must be absolute (or start with ~): {value}")
    return path


def _spec(desired: dict[str, Any], home: Path, scripts: Path | None = None) -> ToolSpec:
    name = str(desired["id"])
    source = Path(str(desired["source"]["path"])).expanduser()
    if not source.is_absolute():
        raise ToolError(f"source path must be absolute after resolution: {source}")
    root_value = desired.get("install_root")
    root = _anchor(str(root_value), home) if root_value else home / ".agent-machines" / "tools" / name
    bin_value = desired.get("bin_dir")
    if bin_value:
        bin_dir = _anchor(str(bin_value), home)
    else:
        bin_dir = Path(
            os.environ.get("UV_TOOL_BIN_DIR") or os.environ.get("XDG_BIN_HOME") or home / ".local" / "bin"
        )
    if _windows() and any(ch in str(root) for ch in '%"!&^'):
        raise ToolError(f"install_root must not contain any of % \" ! & ^ on Windows: {root}")
    # The normalized root keys the lease: its lock files live inside it, so aliases of one
    # directory (junctions, symlinks, drive mappings) contend on the same lock file.
    return ToolSpec(
        name=name, source=source.resolve(), entry_points=tuple(desired["entry_points"]),
        root=Path(os.path.realpath(root)), bin_dir=bin_dir, python=desired.get("python"), scripts=scripts,
    )


def _project(source: Path) -> tuple[str, str, str | None]:
    """The project's distribution name, slot version and ``requires-python`` (static metadata only)."""
    path = source / "pyproject.toml"
    try:
        tomllib = importlib.import_module("tomllib")  # stdlib from 3.11; lazy so importing this module never needs it
    except ImportError as exc:
        raise ToolError("versioned-python-tool needs Python 3.11+ (tomllib) to read pyproject.toml") from exc
    try:
        project = tomllib.loads(path.read_text(encoding="utf-8")).get("project") or {}
    except (OSError, ValueError) as exc:
        raise ToolError(f"cannot read {path}: {exc}") from exc
    name, version = project.get("name"), project.get("version")
    if not isinstance(name, str) or not isinstance(version, str) or "version" in (project.get("dynamic") or []):
        raise ToolError(f"{path} must declare a static [project] name and version")
    if not _SLOT_VERSION.fullmatch(version) or version.endswith(".") or version.lower() == "dev":
        raise ToolError(f"{path}: version {version!r} cannot name a runtime slot")
    requires = project.get("requires-python")
    if "requires-python" in (project.get("dynamic") or []) or not (requires is None or isinstance(requires, str)):
        raise ToolError(f"{path}: requires-python must be a static string")
    return name, version, (requires.strip() or None) if requires else None


def _request(spec: ToolSpec, requires: str | None, project: Path) -> str:
    """The project-owned interpreter request: the declared ``python`` option, else ``requires-python``.

    There is no default, so uv never picks an interpreter on its own, and the request is embedded
    literally in the launchers, so it may hold only version/specifier characters.
    """
    request = (spec.python or requires or "").strip()
    if not request:
        raise ToolError(
            f"{project / 'pyproject.toml'} declares no requires-python and the declaration has no "
            "python option; declare one (the tool's uv-managed Python is never selected implicitly)"
        )
    if not _REQUEST.fullmatch(request):
        raise ToolError(
            f"interpreter request {request!r} may contain only letters, digits, spaces and . , < > = ! ~ * + _ -"
        )
    return request


def _source_files(source: Path) -> list[Path]:
    """Every regular file the build and the fingerprint cover; a symlink is an explicit error."""
    files: list[Path] = []
    for directory, dirs, names in os.walk(source):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and not d.endswith(".egg-info"))
        for name in [*dirs, *sorted(names)]:
            path = Path(directory) / name
            if path.is_symlink():
                raise ToolError(
                    f"unsupported source: {path} is a symbolic link; replace it with the real "
                    "file or directory (nothing was changed)"
                )
        files += [Path(directory) / n for n in sorted(names) if not n.endswith((".pyc", ".pyo"))]
    if not files:
        raise ToolError(f"no source files under {source}")
    return files


def _fingerprint(runtime: ModuleType, source: Path) -> str:
    try:
        return str(runtime.fingerprint_source(_source_files(source)))
    except (OSError, ValueError) as exc:  # ValueError: an input the shipped fingerprint cannot cover
        raise ToolError(f"cannot fingerprint {source}: {exc} (nothing was changed)") from exc


def _identity(fingerprint: str, spec: ToolSpec) -> str:
    """What a generation must match to be reused: the source *and* the declaration it was built for.

    The interpreter request (``spec.python`` is the effective request, see ``_request``) and the
    entry-point list are not part of the source files, but a slot built for another interpreter or
    another set of commands is a different tool.
    """
    record = {"source": fingerprint, "python": spec.python, "entry_points": sorted(spec.entry_points)}
    return hashlib.sha256(json.dumps(record, sort_keys=True).encode("utf-8")).hexdigest()


def _staging_dir(spec: ToolSpec, generation: str) -> Path:
    return spec.root / STAGING_DIR / generation


def _stage_source(spec: ToolSpec, stage: Path) -> Path:
    """Copy exactly the files that were fingerprinted, so the build never writes into the project."""
    target = stage / "src"
    for path in _source_files(spec.source):
        destination = target / path.relative_to(spec.source)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(path.read_bytes())
        if not _windows():  # on Windows a copied read-only bit would only block removing the stage
            destination.chmod(path.stat().st_mode & 0o777)
    return target


# --------------------------------------------------------------------------- #
# Launchers and assets (the shared entry directory is never overwritten blindly)
# --------------------------------------------------------------------------- #
def _shim_path(spec: ToolSpec, entry: str) -> Path:
    return spec.bin_dir / (entry + (".cmd" if _windows() else ""))


def _marker(spec: ToolSpec, entry: str) -> str:
    return f"{OWNER_PREFIX}: id={spec.name} root={spec.root} entry={entry}"


def _unavailable_message(spec: ToolSpec) -> str:
    return (
        f"agent-machines: {spec.name} needs uv on PATH and a uv-managed Python matching "
        f"'{spec.python}', which is not prepared on this machine; a launch never downloads or "
        "substitutes Python. Run agent-machines restore to prepare it."
    )


def _shim_text(spec: ToolSpec, entry: str) -> str:
    """The launcher for one entry point: resolve, find the prepared interpreter, pin, run.

    No interpreter is recorded. Every start asks uv for the project's managed request with
    downloads, the network, config files and the selection environment off (the variables are
    cleared only for that lookup, never for the tool), then runs the stdlib launcher under it,
    which pins the generation before anything of the tool starts.
    """
    root = str(spec.root)
    request = cast(str, spec.python)
    if _windows():
        clear = "".join(f'set "{name}="\r\n' for name in sorted(_SELECTION_ENV))
        message = _unavailable_message(spec).replace("^", "^^").replace("<", "^<").replace(">", "^>")
        return (
            "@echo off\r\n"
            f"rem {_marker(spec, entry)}\r\n"
            "setlocal EnableExtensions DisableDelayedExpansion\r\n"
            'set "AM_V="\r\n'
            f'set /p AM_V=<"{root}\\current-version"\r\n'
            f"if not defined AM_V (echo agent-machines: no active version of {spec.name} 1>&2 & "
            f"exit /b {EXIT_NO_VERSION})\r\n"
            'set "AM_PY="\r\n'
            "setlocal\r\n"
            f"{clear}"
            f'for /f "usebackq delims=" %%P in (`uv {" ".join(FIND_ARGS)} "{request}" 2^>nul`) do '
            'if not defined AM_PY set "AM_PY=%%P"\r\n'
            'endlocal & set "AM_PY=%AM_PY%"\r\n'
            "if defined AM_PY goto am_run\r\n"
            f"echo {message} 1>&2\r\n"
            f"exit /b {EXIT_UNAVAILABLE}\r\n"
            ":am_run\r\n"
            f'"%AM_PY%" -I -B "{root}\\launcher\\launcher.py" "{root}" "%AM_V%" "{entry}" %*\r\n'
            "exit /b %ERRORLEVEL%\r\n"
        )
    quoted = shlex.quote(root)
    clear = " ".join(sorted(_SELECTION_ENV))
    return (
        "#!/bin/sh\n"
        f"# {_marker(spec, entry)}\n"
        f'v=$(head -n 1 {quoted}/current-version 2>/dev/null) || v=""\n'
        f'[ -n "$v" ] || {{ echo "agent-machines: no active version of {spec.name}" >&2; exit {EXIT_NO_VERSION}; }}\n'
        f"py=$( (unset {clear}; uv {' '.join(FIND_ARGS)} {shlex.quote(request)}) 2>/dev/null "
        '| head -n 1) || py=""\n'
        f'[ -n "$py" ] || {{ echo {shlex.quote(_unavailable_message(spec))} >&2; exit {EXIT_UNAVAILABLE}; }}\n'
        f'exec "$py" -I -B {quoted}/launcher/launcher.py {quoted} "$v" {shlex.quote(entry)} "$@"\n'
    )


def _shim_state(spec: ToolSpec, entry: str) -> tuple[str, Path]:
    """``(state, path)``: absent | current | stale (ours, outdated) | foreign (never touched)."""
    path = _shim_path(spec, entry)
    shadows = [spec.bin_dir / (entry + ext) for ext in (".exe", ".com", ".bat")] if _windows() else []
    for other in shadows:
        if os.path.lexists(other):
            return "foreign", other  # a legacy launcher that PATHEXT would run before ours
    if not os.path.lexists(path):
        return "absent", path
    if path.is_symlink() or not path.is_file():
        return "foreign", path
    try:
        text = path.read_bytes().decode("utf-8")  # bytes: text mode would fold the CRLF the shim is written with
    except (OSError, UnicodeError):
        return "foreign", path
    if _marker(spec, entry) not in text:
        return "foreign", path
    return ("current" if text == _shim_text(spec, entry) else "stale"), path


def _assets(spec: ToolSpec) -> dict[Path, bytes]:
    """The launcher directory: the stdlib launcher and its runtime helpers (no interpreter record)."""
    scripts = spec.scripts or _scripts_dir()
    directory = spec.root / "launcher"
    assets = {directory / name: (scripts / name).read_bytes() for name in RUNTIME_FILES}
    assets[directory / "launcher.py"] = LAUNCHER_PY.encode("utf-8")
    return assets


def _assets_current(spec: ToolSpec) -> bool:
    try:
        return all(p.is_file() and p.read_bytes() == data for p, data in _assets(spec).items())
    except OSError:
        return False


def _atomic_write(path: Path, data: bytes, *, executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + ".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if executable and not _windows():
            os.chmod(name, 0o755)
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def _write_assets(spec: ToolSpec) -> None:
    for path, data in _assets(spec).items():
        if not (path.is_file() and path.read_bytes() == data):
            _atomic_write(path, data)


def _create_exclusive(path: Path, data: bytes, *, executable: bool = False) -> None:
    """Publish ``data`` at ``path`` only if nothing exists there; ``FileExistsError`` otherwise.

    The content is written to a temporary file first and then linked/renamed into place with an
    operation that fails rather than replaces, so of two racing creators exactly one wins and the
    other changes nothing. (A filesystem without hard links falls back to an exclusive create.)
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + ".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if executable and not _windows():
            os.chmod(name, 0o755)
        if _windows():
            os.rename(name, path)  # fails if ``path`` exists (never replaces)
            return
        try:
            os.link(name, path)  # fails with FileExistsError if ``path`` exists
        except FileExistsError:
            raise
        except OSError:  # no hard links here: an exclusive create, not atomic in its content
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            fd = os.open(path, flags, 0o755 if executable else 0o644)  # FileExistsError: someone else won
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
            except BaseException:
                path.unlink(missing_ok=True)  # never leave a partial launcher at the final path
                raise
    finally:
        Path(name).unlink(missing_ok=True)


def _write_shims(spec: ToolSpec) -> Published:
    """Publish every launcher (all of them, or none: a failure undoes what this call wrote)."""
    done = Published()
    try:
        for entry in spec.entry_points:
            state, path = _shim_state(spec, entry)  # re-checked at write time
            if state == "foreign":
                raise Blocked(f"{path} is not owned by this install; it was left untouched")
            if state == "current":
                continue
            data = _shim_text(spec, entry).encode("utf-8")
            if state == "absent":
                try:
                    _create_exclusive(path, data, executable=True)
                except FileExistsError:
                    raise Blocked(
                        f"{path} was created by another install while this one was publishing it; "
                        "it was left untouched"
                    ) from None
                done.created[path] = entry
            else:  # stale: ours and outdated, so replaced (this root is serialized by its lease)
                done.replaced[path] = (entry, path.read_bytes())
                _atomic_write(path, data, executable=True)
    except BaseException:
        _undo_shims(spec, done)
        raise
    return done


def _undo_shims(spec: ToolSpec, done: Published) -> None:
    """Put the shared launcher directory back: created launchers removed, replaced ones restored.

    A file is touched only while it still carries this install's marker.
    """
    for path, entry in done.created.items():
        if _shim_state(spec, entry)[0] in {"current", "stale"}:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
    for path, (entry, old) in done.replaced.items():
        if _shim_state(spec, entry)[0] in {"current", "stale"}:
            try:
                _atomic_write(path, old, executable=True)
            except OSError:
                pass


# --------------------------------------------------------------------------- #
# Install-root ownership
# --------------------------------------------------------------------------- #
def _owner_record(spec: ToolSpec) -> bytes:
    return json.dumps({"schema": 1, "manager": MANAGER, "id": spec.name}, sort_keys=True).encode("utf-8")


def _check_owner(spec: ToolSpec) -> bool:
    """``True`` when the install root already carries this tool's ownership record.

    ``False`` when it is free to claim (absent, empty or holding only lease files). ``Blocked``
    for anything else, before any change: a root that is not a directory, is unreadable, is
    non-empty without a record, or records another manager or id.
    """
    root = spec.root
    if not os.path.lexists(root):
        return False
    if not root.is_dir():
        raise Blocked(f"{root} exists and is not a directory, so it cannot be this tool's install root")
    marker = root / OWNER_FILE
    try:
        record = json.loads(marker.read_bytes().decode("utf-8"))
    except FileNotFoundError:
        try:
            names = [entry.name for entry in root.iterdir()]
        except OSError as exc:
            raise Blocked(f"cannot inspect {root}: {exc}") from exc
        if all(_LEASE_DIR.fullmatch(name) for name in names):
            return False
        raise Blocked(
            f"{root} is not empty and is not an install root of '{spec.name}' (no {OWNER_FILE}). "
            "Nothing was changed; choose another install_root or remove it."
        )
    except (OSError, ValueError) as exc:
        raise Blocked(f"{marker} is unreadable ({exc}); {root} was not used and nothing was changed") from exc
    if isinstance(record, dict) and record.get("manager") == MANAGER and record.get("id") == spec.name:
        return True
    owner = record.get("id") if isinstance(record, dict) else None
    raise Blocked(
        f"{root} belongs to another install ({owner!r}), not '{spec.name}'. "
        "Nothing was changed; give each tool its own install_root."
    )


def _claim_owner(spec: ToolSpec) -> None:
    """Record this tool as the root's owner (under the reconcile lease, before any other write)."""
    _atomic_write(spec.root / OWNER_FILE, _owner_record(spec))


# --------------------------------------------------------------------------- #
# Plan and apply
# --------------------------------------------------------------------------- #
def _base_present(runtime: ModuleType, spec: ToolSpec, generation: str) -> bool:
    """Whether the generation's managed base interpreter (``pyvenv.cfg`` ``home``) still exists.

    A slot whose uv-managed Python was uninstalled cannot run; it is rebuilt rather than selected.
    A slot without a readable ``home`` is not judged here (its verification decides).
    """
    try:
        lines = (runtime.version_dir(spec.root, generation) / "pyvenv.cfg").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError, ValueError):
        return True
    for line in lines:
        key, separator, value = line.partition("=")
        if separator and key.strip().lower() == "home" and value.strip():
            return Path(value.strip()).is_dir()
    return True


def _plan(runtime: ModuleType, spec: ToolSpec, payload_hash: str) -> Plan:
    states = [_shim_state(spec, entry) for entry in spec.entry_points]
    for state, path in states:
        if state == "foreign":
            raise Blocked(
                f"{path} exists and is not owned by this install, so it was not overwritten. "
                "Remove it (for example an earlier uv tool install of the same commands), then rerun."
            )
    try:
        current = runtime.current_version(spec.root)
        selected = current is not None and runtime.is_complete(spec.root, current, expect_hash=payload_hash)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ToolError(f"cannot read the active version under {spec.root}: {exc}") from exc
    if selected and not _base_present(runtime, spec, cast(str, current)):
        return Plan("repair", current)  # reuse fails verification, so a new generation is built
    launchers = all(state == "current" for state, _ in states) and _assets_current(spec)
    if selected and launchers:
        return Plan("none", current)
    if selected:
        return Plan("repair", current)
    return Plan("update" if current else "install", current)


def reconcile(
    desired: dict[str, Any], *, platform: str, home: Path, dry_run: bool,
    lock_timeout: float = LOCK_TIMEOUT_S,
) -> Outcome:
    """Bring the managed tool in line with its source; never raises for expected failures."""
    if platform not in PLATFORMS:
        return Outcome("skip", reason=f"manager '{MANAGER}' not supported on '{platform}'")
    try:
        scripts = _scripts_dir(home)
        spec = _spec(desired, home, scripts)
        _check_owner(spec)  # a foreign root is refused before anything else, also for a dry run
        dist, version, requires = _project(spec.source)
        spec = replace(spec, python=_request(spec, requires, spec.source))  # the effective request
        runtime = _load_runtime(scripts)
        payload_hash = _identity(_fingerprint(runtime, spec.source), spec)
        plan = _plan(runtime, spec, payload_hash)
        if plan.action == "none":
            return Outcome("none", detail=f"present@{version} (generation {plan.current})")
        if dry_run:
            return Outcome(
                plan.action, True,
                f"would {plan.action} {spec.name} {version} into {spec.root}: build a wheel with a "
                f"uv-managed Python matching '{spec.python}', install it into a new generation, "
                "verify, then switch current-version",
            )
        uv = shutil.which("uv")
        if not uv:
            raise Blocked("uv is not on PATH; it builds and installs the wheel")
        stack = ExitStack()
        try:
            stack.enter_context(runtime._kernel_lease(
                spec.root, LOCK_NAME, kind=LOCK_KIND, shared=False, timeout=lock_timeout,
            ))
        except TimeoutError as exc:
            raise Blocked(f"another reconcile holds the install lock for {spec.root}: {exc}") from exc
        with stack:
            if not _check_owner(spec):  # re-checked under the lease: another tool may have claimed it
                _claim_owner(spec)
            plan = _plan(runtime, spec, payload_hash)  # re-check under the lease
            if plan.action == "none":
                return Outcome("none", detail=f"present@{version} (applied by a concurrent reconcile)")
            return _apply(runtime, spec, uv, dist, version, payload_hash, plan)
    except Blocked as exc:
        return Outcome("blocked", detail=str(exc), reason=str(exc))
    except ToolError as exc:
        return Outcome("error", detail=str(exc))
    except (OSError, ValueError) as exc:  # an input this manager cannot use must not abort the whole run
        return Outcome("error", detail=f"unexpected {type(exc).__name__}: {exc}")


def _repair_generation(version: str) -> str:
    return f"{version}+repair.{uuid.uuid4().hex}"  # never touch an unfinished or conflicting slot


def _generation(runtime: ModuleType, spec: ToolSpec, version: str, payload_hash: str) -> tuple[str, bool]:
    decision = runtime.check_admission(spec.root, version, payload_hash=payload_hash)
    if decision == runtime.ADMIT_REUSE and _base_present(runtime, spec, version):
        return version, True
    if decision == runtime.ADMIT_CONSTRUCT and not runtime.version_dir(spec.root, version).exists():
        return version, False
    return _repair_generation(version), False


def _apply(
    runtime: ModuleType, spec: ToolSpec, uv: str, dist: str, version: str, payload_hash: str, plan: Plan,
) -> Outcome:
    previous = plan.current
    _sweep_staging(runtime, spec)  # stages of earlier candidates whose owners are gone
    generation, reuse = _generation(runtime, spec, version, payload_hash)
    while True:
        try:
            _install_generation(runtime, spec, uv, dist, version, payload_hash, generation, reuse)
        except _NotReusable:  # complete by fingerprint but it does not verify: build a new one instead
            generation, reuse = _repair_generation(version), False
            continue
        break
    kept = [previous] if previous and previous != generation else []
    try:
        removed = runtime.gc(spec.root, keep=kept, protect_pids=True, min_age_days=0)
        cleanup = f"; removed idle generations: {', '.join(removed)}" if removed else ""
    except Exception as exc:  # the switch already succeeded; cleanup retries on the next update
        cleanup = f"; cleanup deferred: {exc}"
    _sweep_staging(runtime, spec)
    action = "repair" if plan.action == "repair" else ("update" if previous else "install")
    done = {"install": "installed", "update": "updated", "repair": "repaired"}[action]
    return Outcome(
        action, True,
        f"{done} {spec.name} {version} as generation {generation} (was: {previous or 'none'}){cleanup}",
    )


def _install_generation(
    runtime: ModuleType, spec: ToolSpec, uv: str, dist: str, version: str, payload_hash: str,
    generation: str, reuse: bool,
) -> None:
    """Make ``generation`` complete and verified, publish every launcher, then switch the selector.

    The selector moves last. If a launcher cannot be published (or the switch itself fails) the old
    selection stays and the launchers this call created or replaced are put back.
    """
    with runtime.construction_lease(spec.root, generation, timeout=CONSTRUCTION_TIMEOUT_S) as descriptor:
        custody = Custody(runtime, spec.root, generation, descriptor)
        if reuse:
            try:  # an existing generation is verified exactly like a fresh one before it is selected
                _verify_installed(spec, dist, None, runtime.version_dir(spec.root, generation), custody)
            except Unconfirmed:
                raise
            except ToolError as exc:
                raise _NotReusable(str(exc)) from exc
        else:
            _construct(runtime, spec, uv, dist, version, generation, payload_hash, custody)
        with runtime.retention_lease(spec.root, generation):
            _write_assets(spec)
            published = _write_shims(spec)  # every entry exists before the selector can move
            try:
                runtime.activate(spec.root, generation, link_free=True)  # the atomic switch
            except BaseException:
                _undo_shims(spec, published)
                raise


def _verify_installed(
    spec: ToolSpec, dist: str, expected_version: str | None, slot: Path, custody: Custody,
) -> None:
    """The slot runs, the distribution (and version, if known) is installed, every entry exists."""
    scripts = "Scripts" if _windows() else "bin"
    python = slot / scripts / ("python.exe" if _windows() else "python")
    _child([str(python), "-I", "-c", VERIFY, dist, expected_version or "-", *spec.entry_points],
           cwd=spec.source, custody=custody)
    for entry in spec.entry_points:
        exe = slot / scripts / (entry + (".exe" if _windows() else ""))
        if not exe.is_file():
            raise ToolError(f"entry point {entry} was not installed ({exe} is missing)")


def _sweep_staging(runtime: ModuleType, spec: ToolSpec) -> None:
    """Remove stages whose candidate is not owned by anyone any more.

    Ownership is the construction lease, the retention lease (the installer guardian holds that one
    on Windows while its tree runs) and the publication lease, exactly as slot cleanup takes them.
    A stage that is still owned (a build in progress, or an install tree that could not be confirmed
    stopped) is left alone; the sweep after the owner exits reclaims it, so nothing is deleted under a
    writer and nothing is left behind for good.
    """
    staging = spec.root / STAGING_DIR
    if not staging.is_dir():
        return
    for stage in sorted(staging.iterdir()):
        try:
            with runtime._cleanup_lease(spec.root, stage.name) as admitted:  # as slot cleanup does
                if admitted:
                    shutil.rmtree(stage, ignore_errors=True)
        except (TimeoutError, ValueError, OSError):
            continue  # not a generation name, or unreadable: leave it


def _check_staged(
    runtime: ModuleType, spec: ToolSpec, source: Path, dist: str, version: str, payload_hash: str,
) -> None:
    """The copy about to be built must be what was fingerprinted and versioned before the lock.

    Otherwise the completion record would describe content the slot does not hold.
    """
    if _project(source)[:2] != (dist, version) or _identity(_fingerprint(runtime, source), spec) != payload_hash:
        raise ToolError(
            f"the source of {spec.name} changed while this reconcile was running; nothing was built or "
            "published (rerun restore)"
        )


def _construct(
    runtime: ModuleType, spec: ToolSpec, uv: str, dist: str, version: str, generation: str,
    payload_hash: str, custody: Custody,
) -> None:
    slot = runtime.slot(spec.root, generation)
    scripts = "Scripts" if _windows() else "bin"
    python = slot / scripts / ("python.exe" if _windows() else "python")
    stage = _staging_dir(spec, generation)  # inside the root: it lives and dies with this candidate
    try:  # nothing has run yet, so a failure here is a settled one
        source = _stage_source(spec, stage)
        _check_staged(runtime, spec, source, dist, version, payload_hash)
        wheel_dir = stage / "wheel"
        wheel_dir.mkdir(parents=True)
    except (OSError, ToolError) as exc:
        _discard(runtime, spec, generation)
        shutil.rmtree(stage, ignore_errors=True)
        if isinstance(exc, ToolError):
            raise
        raise ToolError(f"cannot stage {spec.source} for the build: {exc}") from exc
    try:
        request = cast(str, spec.python)
        _child([uv, "build", "--wheel", "--managed-python", "--python", request,
                "--out-dir", str(wheel_dir), str(source)], cwd=source, custody=custody)
        wheels = sorted(wheel_dir.glob("*.whl"))
        if len(wheels) != 1:
            raise ToolError(f"`uv build --wheel` left {len(wheels)} wheels in {wheel_dir}; expected 1")
        wheel_version = wheels[0].name.split("-")[1]
        # The installer-engine's construction form (``uv venv <dir> --managed-python --python``):
        # the slot's base is a uv-managed interpreter for the project's request, never a default.
        _child([uv, "venv", str(slot), "--managed-python", "--python", request], cwd=source, custody=custody)
        _child([uv, "pip", "install", "--python", str(python), str(wheels[0])],
               cwd=source, custody=custody)
        _verify_installed(spec, dist, wheel_version, slot, custody)
        if generation in runtime._versions_with_live_process(spec.root):
            raise Unconfirmed(
                f"a process is still running from candidate {slot} after its installer returned"
            )
        try:
            runtime.mark_complete(spec.root, generation, payload_hash=payload_hash)
        except Exception as exc:
            raise ToolError(f"cannot publish candidate {slot} as complete: {exc}") from exc
    except Unconfirmed as exc:  # the stage stays with the candidate: a writer may still be using both
        raise Unconfirmed(_retained(slot, exc)) from exc
    except ToolError:
        _discard(runtime, spec, generation)
        shutil.rmtree(stage, ignore_errors=True)
        raise
    except Exception as exc:
        raise Unconfirmed(_retained(slot, exc)) from exc
    shutil.rmtree(stage, ignore_errors=True)


def _retained(slot: Path, exc: BaseException) -> str:
    return (
        f"an install process tree could not be confirmed stopped ({exc}). The previous install stays "
        f"selected and the candidate {slot} is kept untouched, because that process may still be "
        "writing there; cleanup skips it while it is owned. Rerun restore to retry in a new generation."
    )


def _discard(runtime: ModuleType, spec: ToolSpec, generation: str) -> None:
    try:
        runtime.discard_failed_candidate(spec.root, generation)
    except Exception:
        pass  # an unreclaimed incomplete slot is removed by a later cleanup once idle
