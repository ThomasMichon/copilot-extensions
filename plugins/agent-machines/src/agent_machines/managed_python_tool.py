"""Opt-in ``versioned-python-tool`` manager for ``package`` resources.

Installs a local Python project as a *managed tool* made of immutable version
slots, the same layout the plugin's own runtime uses (``versioned_runtime``):

    <install_root>/versions/<generation>/    private venv holding the built wheel
    <install_root>/current-version           atomic selector (plain text)
    <install_root>/launchers/<content-id>/   stdlib launcher + the runtime helpers (immutable)
    <bin_dir>/<entry>[.cmd]                  shared-directory launcher per entry point

A reconcile takes one kernel lease (``versioned_runtime``'s ``_kernel_lease``,
kind ``reconcile``) on the install root, so a concurrent reconcile waits or is
reported blocked. The lock file is never deleted and the OS releases it when
its holder dies; nothing here reads a PID or a timestamp to decide ownership.

The install root belongs to exactly one tool: it carries an ownership record
(``.agent-machines-tool.json``: manager, id and the launcher paths it published)
written under that lease. A root that is non-empty without the record, or that
records another id, is refused with no changes (also for a dry run), so two tools
can never flip each other's selector or collect each other's generations.

Under the lease it re-checks, then builds a wheel from a copy of the source staged
inside the root (``staging/<generation>/``, reclaimed with the candidate's
construction lease), installs it into a *new* generation through
``installer_engine_process.run_owned`` (holding that slot's construction lease),
verifies the version and every declared entry point, marks the slot complete and
only then switches ``current-version``. What may be reused is decided by the
source fingerprint *and* the declaration (interpreter, entry points), and a reused
generation is verified like a fresh one. All launchers are published before the
selector moves; if anything fails the old selection stays, the launchers this
run created are removed and the ones it replaced are restored. The stdlib
launcher directory is content-addressed: each launcher names its own
``launchers/<content-id>`` and a new one is written beside the old, never over
it, so a restored launcher still runs the stdlib launcher it was written for. A
launcher directory is removed only after a successful switch and only when no
launcher of this install references it (the one the replaced launchers used is
kept for starts already in flight). Every launcher path this install publishes is
added (as an absolute path) to the ownership record before it is written, so
launchers left in a former ``bin_dir`` still count; if a recorded launcher cannot
be checked, nothing is removed. A record that cannot account for its launchers
(written before they were recorded, or holding a relative path) pins every
launcher directory present at that point: those are never removed automatically.
A failed build, install or verification leaves the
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
``--managed-python --python <request>`` to ``uv build`` and builds the slot with
the installer engine's own managed-only venv form (Windows: ``New-SignedVenv``
from ``installer-engine.ps1``, with its signed managed base and its RedirectionGuard
exact-patch retry; elsewhere ``uv venv --managed-python --python <request>``),
with the interpreter-selection environment removed (``agent_procutil.managed_python``'s
list), so neither a system Python nor ``UV_PYTHON``/``VIRTUAL_ENV`` can be chosen.
The construction protocol is part of every slot's identity, so a slot built before
managed-only construction is never reused.

A slot is selected (or reused) only when it is *runnable*: the launchers' lookup
finds a prepared managed Python for the request, and the slot is admitted (its
``pyvenv.cfg`` base lies under ``uv python dir`` and its interpreter passes the
shared prepared-only resolver, ``resolve_runtime_python``). Otherwise the next
reconcile builds a new generation, so whatever a launch tells the user to restore
is what reconcile repairs. Launchers record no interpreter: each start asks ``uv
python find --system --no-project --managed-python --no-python-downloads --offline
--no-config`` for the same request under the same cleared environment and accepts
only exit 0 with exactly one absolute path to an existing file. The stdlib launcher
then pins the generation, admits the slot through the resolver's own check and runs
the entry point with the selection variables removed (others kept). A launch never
downloads Python, never borrows agent-machines' own interpreter and never falls back
to another one. It exits 127 when uv is not on PATH, 69 when no managed Python for
the request is prepared and 78 when the selected slot is broken (its base missing or
not admitted); each message names ``agent-machines restore``.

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
import stat
import subprocess
import sys
import tempfile
import uuid
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import ModuleType
from typing import Any, cast

# The prepared-only UV boundary (reused, not restated): its interpreter-selection variables are
# cleared for every construction child, the launchers' lookup and the tool itself, and its
# resolver admits a slot's interpreter exactly as the launcher does on every start.
from agent_procutil.managed_python import _SELECTION_ENV
from agent_procutil.managed_python import resolve_runtime_python as _resolve_runtime_python
from agent_procutil.owned_process import run_caller_owned

from .managed_python_tool_assets import LAUNCHER_PY, VERIFY

MANAGER = "versioned-python-tool"
PLATFORMS = frozenset({"windows", "linux", "wsl"})
#: Exported by the ``agent-machines`` launcher: the payload (plugin) directory it runs from.
PAYLOAD_ROOT_ENV = "AGENT_MACHINES_PAYLOAD_ROOT"
OWNER_FILE = ".agent-machines-tool.json"
STAGING_DIR = "staging"
#: Content-addressed stdlib launcher directories; ``launcher`` is the single directory of earlier builds.
LAUNCHERS_DIR = "launchers"
LEGACY_LAUNCHER_DIR = "launcher"
_LAUNCHER_REF = re.compile(r"[\\/](launchers[\\/][0-9a-f]{16}|launcher)[\\/]launcher\.py")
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
#: Launch exit codes (pin failures exit 75): no prepared managed Python for the request, no active
#: version, the selected slot's prepared environment is broken, uv is not on PATH.
EXIT_UNAVAILABLE = 69
EXIT_NO_VERSION = 70
EXIT_BROKEN_SLOT = 78
EXIT_NO_UV = 127
#: The construction protocol, part of every slot's identity: a slot built by an earlier protocol
#: (one that could rest on a system Python) never matches, so it is rebuilt, not reused.
CONSTRUCTION = "managed-python/1"
UV_QUERY_TIMEOUT_S = 10.0
#: The PATH-only uv a launcher resolved, handed to its stdlib launcher so admission asks that
#: same uv (the launcher removes it before the tool starts).
TOOL_UV_ENV = "AGENT_MACHINES_TOOL_UV"
#: An ``X.Y`` request: on Windows it is pinned to the engine's exact managed patch (RedirectionGuard).
_MINOR_REQUEST = re.compile(r"\d+\.\d+")
ENGINE_QUERY_TIMEOUT_S = 120.0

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
_REQUIRED_HELPERS = (*RUNTIME_FILES, "installer_engine_process.py", "installer-engine.ps1")
#: The installer engine's Windows venv construction (signed managed base, RedirectionGuard retry).
ENGINE_SCRIPT = "installer-engine.ps1"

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


def _uv_query(uv: str, args: list[str]) -> str | None:
    """One read-only uv query under the prepared-only environment, or ``None``.

    The answer counts only when uv exits 0 *and* prints exactly one non-empty line: the same
    acceptance rule the launchers apply, so reconcile and launch never disagree about it.
    """
    env = _child_env()
    env.update({"UV_NO_CONFIG": "1", "UV_OFFLINE": "1"})  # as the shared resolver runs uv
    try:
        result = run_caller_owned(
            [uv, *args], timeout=UV_QUERY_TIMEOUT_S, input_text="",
            max_stdout_bytes=65536, max_stderr_bytes=65536, env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise _uv_timeout(uv, args) from exc
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
        return None
    lines = [line for line in str(result.stdout or "").splitlines() if line.strip()]
    if result.returncode != 0 or len(lines) != 1:
        return None
    return lines[0].strip()


def _uv_timeout(uv: str, args: list[str]) -> Blocked:
    """A uv query that did not answer: the machine is busy or uv is stuck, not the slot broken.

    ``run_caller_owned`` has already stopped the query; nothing is rebuilt or selected on it.
    """
    return Blocked(
        f"`{subprocess.list2cmdline([uv, *args])}` did not answer within {UV_QUERY_TIMEOUT_S:g}s, so "
        "whether the installed tool is runnable is unknown; nothing was changed. Rerun agent-machines "
        "restore when uv responds"
    )


def _on_path(name: str) -> str | None:
    """``name`` from the PATH entries only, in PATH order, with PATHEXT on Windows; else ``None``.

    Never the working directory: relative and drive-relative entries are skipped and each
    candidate is a full path (``shutil.which`` with a bare name searches the working directory
    first on Windows under Python 3.11). Forward-slash entries (``C:/tools``, ``//server/share``)
    are absolute on Windows. The cmd and sh launchers resolve uv by the same rule.
    """
    windows = _windows()
    exts = [""]
    if windows:
        exts = [ext for ext in (os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD").split(";") if ext]
    for entry in os.get_exec_path():
        directory = Path(entry) if entry else None
        if directory is None or not directory.is_absolute():
            continue
        for ext in exts:
            candidate = directory / (name + ext)
            if candidate.is_file() and (windows or os.access(candidate, os.X_OK)):
                return str(candidate)
    return None


def _find_managed(uv: str, request: str) -> Path | None:
    """The prepared uv-managed interpreter the launchers find for ``request`` (never a download)."""
    found = _uv_query(uv, [*FIND_ARGS, request])
    if not found or not Path(found).is_absolute() or not Path(found).is_file():
        return None
    return Path(found)


def _managed_dir(uv: str) -> Path | None:
    """uv's managed-Python directory (``uv python dir``, honoring ``UV_PYTHON_INSTALL_DIR``)."""
    found = _uv_query(uv, ["python", "dir"])
    return Path(found) if found and Path(found).is_absolute() else None


def _canonical(path: Path) -> str:
    return os.path.normcase(os.path.realpath(path))


def _slot_python(slot: Path) -> Path:
    return slot / ("Scripts" if _windows() else "bin") / ("python.exe" if _windows() else "python")


def _slot_home(slot: Path) -> Path | None:
    try:
        lines = (slot / "pyvenv.cfg").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError, ValueError):
        return None
    for line in lines:
        key, separator, value = line.partition("=")
        if separator and key.strip().lower() == "home" and value.strip():
            return Path(value.strip())
    return None


def _slot_admitted(slot: Path, uv: str) -> bool:
    """Whether a slot rests on a prepared uv-managed Python and its interpreter is admitted.

    Its base (``pyvenv.cfg`` ``home``) must exist under uv's managed directory, and the slot's own
    interpreter must pass the shared prepared-only resolver, which is the check the launcher runs
    on every start. A slot that fails is rebuilt (never selected), so what a launch reports as
    broken is what reconcile repairs.
    """
    home = _slot_home(slot)
    managed = _managed_dir(uv)
    python = _slot_python(slot)
    if home is None or managed is None or not home.is_dir() or not python.is_file():
        return False
    base, root = _canonical(home), _canonical(managed)
    try:
        if os.path.commonpath([base, root]) != root:
            return False
    except ValueError:  # another drive
        return False
    try:
        _resolve_runtime_python(str(python), uv=uv)
    except subprocess.TimeoutExpired as exc:  # unknown, not broken: never rebuild on a stuck uv
        raise _uv_timeout(uv, ["python", "find", str(python)]) from exc
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return False
    return True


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
        # Absolute from here on: launchers are published and recorded by this path, and a relative
        # UV_TOOL_BIN_DIR would name a different directory from another working directory.
        bin_dir = Path(os.path.abspath(
            os.environ.get("UV_TOOL_BIN_DIR") or os.environ.get("XDG_BIN_HOME") or home / ".local" / "bin"
        ))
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
    another set of commands is a different tool. So is a slot built by another construction
    protocol (``CONSTRUCTION``): one from before managed-only construction may rest on a system
    Python, so it never matches and is rebuilt in a new generation, not reused.
    """
    record = {
        "source": fingerprint, "python": spec.python, "entry_points": sorted(spec.entry_points),
        "construction": CONSTRUCTION,
    }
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
        f"agent-machines: {spec.name} needs a uv-managed Python matching '{spec.python}', which is "
        "not prepared on this machine; a launch never downloads or substitutes Python. "
        "Run agent-machines restore to prepare it."
    )


def _no_uv_message(spec: ToolSpec) -> str:
    return (
        f"agent-machines: {spec.name} needs uv on PATH to find its prepared uv-managed Python, and "
        "uv was not found; a launch never downloads or substitutes Python. Install uv or add it to "
        "PATH, then run agent-machines restore."
    )


def _cmd_echo(text: str) -> str:
    return text.replace("^", "^^").replace("<", "^<").replace(">", "^>")


def _shim_text(spec: ToolSpec, entry: str) -> str:
    """The launcher for one entry point: resolve, find the prepared interpreter, pin, run.

    No interpreter is recorded. Every start asks uv for the project's managed request with
    downloads, the network, config files and the selection environment off (the variables are
    cleared only for that lookup; the launcher scrubs them for the tool), then runs the stdlib
    launcher under it, which pins the generation and admits the slot before anything of the
    tool starts. The lookup counts only when uv exits 0 *and* prints exactly one absolute path to
    an existing file; anything else is "not prepared". Without uv on PATH it exits
    ``EXIT_NO_UV``; without a prepared interpreter, ``EXIT_UNAVAILABLE``.
    """
    root = str(spec.root)
    launcher = _launcher_id(spec)
    request = cast(str, spec.python)
    if _windows():
        clear = "".join(f'set "{name}="\r\n' for name in sorted(_SELECTION_ENV))
        return (
            "@echo off\r\n"
            f"rem {_marker(spec, entry)}\r\n"
            "setlocal EnableExtensions DisableDelayedExpansion\r\n"
            'set "AM_V="\r\n'
            f'set /p AM_V=<"{root}\\current-version"\r\n'
            f"if not defined AM_V (echo agent-machines: no active version of {spec.name} 1>&2 & "
            f"exit /b {EXIT_NO_VERSION})\r\n"
            # One uv from the PATH entries only (absolute ones, PATHEXT, PATH order; never the
            # working directory), as reconcile resolves it; the lookup and admission both use it.
            'set "AM_UV="\r\n'
            'set "AM_EXT=%PATHEXT%"\r\n'
            'if not defined AM_EXT set "AM_EXT=.COM;.EXE;.BAT;.CMD"\r\n'
            'for %%D in ("%PATH:;=" "%") do if not defined AM_UV call :am_dir "%%~D"\r\n'
            "if defined AM_UV goto am_find\r\n"
            f"echo {_cmd_echo(_no_uv_message(spec))} 1>&2\r\n"
            f"exit /b {EXIT_NO_UV}\r\n"
            ":am_find\r\n"
            'set "AM_PY="\r\n'
            'set "AM_OK="\r\n'
            'set "AM_N=0"\r\n'
            "setlocal\r\n"
            f"{clear}"
            # ``call`` reports uv's own exit status, so ":am-ok" is printed only when the lookup succeeded.
            f'for /f "usebackq delims=" %%P in (`call "%AM_UV%" {" ".join(FIND_ARGS)} "{request}" '
            '2^>nul ^&^& echo :am-ok`) do (if "%%P"==":am-ok" (set "AM_OK=1") else '
            '(set /a AM_N+=1 >nul & set "AM_PY=%%P"))\r\n'
            'endlocal & set "AM_PY=%AM_PY%" & set "AM_OK=%AM_OK%" & set "AM_N=%AM_N%"\r\n'
            "if not defined AM_OK goto am_missing\r\n"
            'if not "%AM_N%"=="1" goto am_missing\r\n'
            'if "%AM_PY:~1,2%"==":\\" goto am_check\r\n'
            'if not "%AM_PY:~0,2%"=="\\\\" goto am_missing\r\n'
            ":am_check\r\n"
            'if not exist "%AM_PY%" goto am_missing\r\n'
            # ``%%~aA`` is the attribute string; it starts with "d" for a directory.
            'set "AM_ATTR="\r\n'
            'for %%A in ("%AM_PY%") do set "AM_ATTR=%%~aA"\r\n'
            'if not defined AM_ATTR goto am_missing\r\n'
            'if /i "%AM_ATTR:~0,1%"=="d" goto am_missing\r\n'
            f'set "{TOOL_UV_ENV}=%AM_UV%"\r\n'
            f'"%AM_PY%" -I -B "{root}\\{LAUNCHERS_DIR}\\{launcher}\\launcher.py" "{root}" "%AM_V%" "{entry}" %*\r\n'
            "exit /b %ERRORLEVEL%\r\n"
            ":am_missing\r\n"
            f"echo {_cmd_echo(_unavailable_message(spec))} 1>&2\r\n"
            f"exit /b {EXIT_UNAVAILABLE}\r\n"
            # One PATH entry: only an absolute (drive or UNC) directory, its uv with PATHEXT, not a folder.
            ":am_dir\r\n"
            'set "AM_D=%~1"\r\n'
            "if not defined AM_D exit /b 0\r\n"
            'set "AM_D=%AM_D:/=\\%"\r\n'  # "C:/x" is as absolute as "C:\x" (as reconcile reads it)
            'if "%AM_D:~1,2%"==":\\" goto am_dir_abs\r\n'
            'if not "%AM_D:~0,2%"=="\\\\" exit /b 0\r\n'
            ":am_dir_abs\r\n"
            'if "%AM_D:~-1%"=="\\" set "AM_D=%AM_D:~0,-1%"\r\n'
            'for %%E in (%AM_EXT%) do if not defined AM_UV if exist "%AM_D%\\uv%%E" '
            'if not exist "%AM_D%\\uv%%E\\" set "AM_UV=%AM_D%\\uv%%E"\r\n'
            "exit /b 0\r\n"
        )
    quoted = shlex.quote(root)
    clear = " ".join(sorted(_SELECTION_ENV))
    return (
        "#!/bin/sh\n"
        f"# {_marker(spec, entry)}\n"
        f'v=$(head -n 1 {quoted}/current-version 2>/dev/null) || v=""\n'
        f'[ -n "$v" ] || {{ echo "agent-machines: no active version of {spec.name}" >&2; exit {EXIT_NO_VERSION}; }}\n'
        # One uv from the absolute PATH entries only (never the working directory), as reconcile
        # resolves it; the lookup and the launcher's admission both use it.
        'am_uv=""\n'
        "am_ifs=$IFS; IFS=:; set -f\n"
        'for am_d in $PATH; do case "$am_d" in /*) '
        'if [ -z "$am_uv" ] && [ -f "$am_d/uv" ] && [ -x "$am_d/uv" ]; then am_uv="$am_d/uv"; fi ;; '
        "esac; done\n"
        "IFS=$am_ifs; set +f\n"
        f'[ -n "$am_uv" ] || {{ echo {shlex.quote(_no_uv_message(spec))} >&2; exit {EXIT_NO_UV}; }}\n'
        f'py=$( (unset {clear}; exec "$am_uv" {" ".join(FIND_ARGS)} {shlex.quote(request)}) 2>/dev/null ) || py=""\n'
        'case "$py" in /*) ;; *) py="" ;; esac\n'
        "nl='\n'\n"
        'case "$py" in *"$nl"*) py="" ;; esac\n'
        f'[ -n "$py" ] && [ -f "$py" ] && [ -x "$py" ] || '
        f"{{ echo {shlex.quote(_unavailable_message(spec))} >&2; exit {EXIT_UNAVAILABLE}; }}\n"
        f'{TOOL_UV_ENV}=$am_uv; export {TOOL_UV_ENV}\n'
        f'exec "$py" -I -B {shlex.quote(f"{root}/{LAUNCHERS_DIR}/{launcher}/launcher.py")} {quoted} "$v" '
        f'{shlex.quote(entry)} "$@"\n'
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


def _asset_contents(spec: ToolSpec) -> dict[str, bytes]:
    """The stdlib launcher and its runtime helpers (no interpreter record), by file name."""
    scripts = spec.scripts or _scripts_dir()
    contents = {name: (scripts / name).read_bytes() for name in RUNTIME_FILES}
    contents["launcher.py"] = LAUNCHER_PY.replace(
        "__SELECTION_ENV__", json.dumps(sorted(_SELECTION_ENV)),
    ).replace("__TOOL_UV_ENV__", TOOL_UV_ENV).encode("utf-8")
    return contents


def _launcher_id(spec: ToolSpec, contents: dict[str, bytes] | None = None) -> str:
    """The content id of the launcher directory: a launcher generation names exactly its own."""
    contents = _asset_contents(spec) if contents is None else contents
    digest = hashlib.sha256()
    for name in sorted(contents):
        digest.update(name.encode("utf-8") + b"\0" + hashlib.sha256(contents[name]).digest())
    return digest.hexdigest()[:16]


def _assets(spec: ToolSpec) -> dict[Path, bytes]:
    """The launcher directory this build's launchers name, and what it holds."""
    contents = _asset_contents(spec)
    directory = spec.root / LAUNCHERS_DIR / _launcher_id(spec, contents)
    return {directory / name: data for name, data in contents.items()}


def _launcher_ref(text: bytes | str) -> str | None:
    """The launcher directory (relative to the install root) that a launcher's text runs."""
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    found = _LAUNCHER_REF.search(text)
    return found.group(1).replace("\\", "/") if found else None


def _launcher_text(path: Path) -> str | None:
    """The text at ``path`` if a launcher could be there; ``None`` when nothing of ours can be.

    ``OSError`` when it cannot be checked (it may still be a launcher of ours).
    """
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
            return None
        return path.read_bytes().decode("utf-8", "replace")
    except (FileNotFoundError, NotADirectoryError):
        return None


def _launcher_refs(spec: ToolSpec) -> tuple[set[str], set[str], set[str], bool]:
    """``(refs, launchers, pinned, complete)`` over every launcher this install published.

    The candidates are this install's recorded launcher paths (in any ``bin_dir`` it has used)
    and the files in the current ``bin_dir``. ``refs`` are the launcher directories the ones
    carrying this install's marker still run, including launchers of entry points no longer
    declared; ``launchers`` are their paths, plus recorded ones that could not be checked.
    ``pinned`` are the launcher directories an older record left unaccounted for (never
    collected). ``complete`` is false when a recorded launcher (or the record itself) could not
    be checked, so the caller cannot know what it still runs and must collect nothing.
    """
    prefix = f"{OWNER_PREFIX}: id={spec.name} root={spec.root} entry="
    refs: set[str] = set()
    launchers: set[str] = set()
    pinned: set[str] = set()
    complete = True
    try:
        recorded_paths, pinned = _recorded_launchers(spec)
        recorded = [Path(value) for value in sorted(recorded_paths)]
    except (OSError, ValueError):
        recorded, complete = [], False
    try:
        listed = list(spec.bin_dir.iterdir())
    except OSError:  # every launcher this install writes is recorded before it is published
        listed = []
    seen: set[str] = set()
    for path, is_recorded in [(p, True) for p in recorded] + [(p, False) for p in listed]:
        key = os.path.normcase(os.path.abspath(path))
        if key in seen:
            continue
        seen.add(key)
        try:
            text = _launcher_text(path)
        except OSError:
            if is_recorded:
                complete = False
                launchers.add(str(path))  # kept on record until it can be checked
            continue
        if text is None or prefix not in text:
            continue  # gone, or replaced by something that is not ours
        launchers.add(str(path))
        ref = _launcher_ref(text)
        if ref is None:
            complete = False  # ours, but what it runs cannot be read
        else:
            refs.add(ref)
    return refs, launchers, pinned, complete


def _collect_launchers(spec: ToolSpec, keep: set[str]) -> None:
    """Remove launcher directories that no launcher of this install references (under the lease)."""
    launchers = spec.root / LAUNCHERS_DIR
    candidates = [spec.root / LEGACY_LAUNCHER_DIR]
    if launchers.is_dir():
        candidates += sorted(launchers.iterdir())
    for path in candidates:
        if path.relative_to(spec.root).as_posix() in keep or path.is_symlink() or not path.is_dir():
            continue
        shutil.rmtree(path, ignore_errors=True)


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


def _write_assets(spec: ToolSpec) -> Path | None:
    """Write this build's launcher directory beside any other; the directory if this call created it.

    An existing directory of the same content id is completed in place (same content, so a launcher
    already using it sees no change); one this call created is removed again if writing it fails.
    """
    assets = _assets(spec)
    directory = next(iter(assets)).parent
    fresh = not os.path.lexists(directory)
    try:
        for path, data in assets.items():
            if not (path.is_file() and path.read_bytes() == data):
                _atomic_write(path, data)
    except BaseException:
        if fresh:
            shutil.rmtree(directory, ignore_errors=True)
        raise
    return directory if fresh else None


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
    """Record this tool as the root's owner (under the reconcile lease, before any other write).

    A fresh root has published no launcher yet, so its (empty) launcher list is complete.
    """
    _record_launchers(spec, set(), set())


def _launcher_dirs(spec: ToolSpec) -> set[str]:
    """The launcher directories now in the install root (relative to it)."""
    found = {LEGACY_LAUNCHER_DIR} if (spec.root / LEGACY_LAUNCHER_DIR).is_dir() else set()
    launchers = spec.root / LAUNCHERS_DIR
    if launchers.is_dir():
        found |= {f"{LAUNCHERS_DIR}/{path.name}" for path in launchers.iterdir() if path.is_dir()}
    return found


def _recorded_launchers(spec: ToolSpec) -> tuple[set[str], set[str]]:
    """``(launchers, pinned)``: the absolute launcher paths this install has published, in every
    ``bin_dir`` it has used, and the launcher directories that are never collected.

    A record without a launcher list (written before launcher paths were recorded) or with a
    relative path cannot say which launchers still run which directory: every launcher directory
    present then is pinned, and only directories written after that are ever collected.
    ``OSError``/``ValueError`` when the record cannot be read: nothing is known then.
    """
    record = json.loads((spec.root / OWNER_FILE).read_bytes().decode("utf-8"))
    if not isinstance(record, dict):
        raise ValueError(f"{spec.root / OWNER_FILE} is not an ownership record")
    value, pinned = record.get("launchers"), record.get("pinned_launchers", [])
    for entries in ([] if value is None else value, pinned):
        if not isinstance(entries, list) or not all(isinstance(item, str) for item in entries):
            raise ValueError(f"{spec.root / OWNER_FILE} has no valid launcher list")
    if value is None or not all(os.path.isabs(item) for item in value):  # references unknown
        return {item for item in value or [] if os.path.isabs(item)}, set(pinned) | _launcher_dirs(spec)
    return set(value), set(pinned)


def _record_launchers(spec: ToolSpec, launchers: set[str], pinned: set[str]) -> None:
    """Replace the launcher list (and pinned directories) in the ownership record (under the
    reconcile lease)."""
    record = json.loads(_owner_record(spec))
    record["launchers"] = sorted(launchers)
    if pinned:
        record["pinned_launchers"] = sorted(pinned)
    _atomic_write(spec.root / OWNER_FILE, json.dumps(record, sort_keys=True).encode("utf-8"))


# --------------------------------------------------------------------------- #
# Plan and apply
# --------------------------------------------------------------------------- #
def _runnable(runtime: ModuleType, spec: ToolSpec, uv: str, generation: str) -> bool:
    """Whether a launch of ``generation`` would start: the launchers' helper lookup finds a
    prepared managed Python for the request, the slot itself is admitted, and every declared
    entry point exists in it (the launcher refuses a missing one).

    A slot that fails any of these is rebuilt in a new generation rather than selected, so
    whatever a launch tells the user to restore is what reconcile repairs.
    """
    slot = runtime.version_dir(spec.root, generation)
    for entry in spec.entry_points:
        if not _slot_entry(slot, entry).is_file():
            return False
    if _find_managed(uv, cast(str, spec.python)) is None:
        return False
    return _slot_admitted(slot, uv)


def _slot_entry(slot: Path, entry: str) -> Path:
    """Where the slot's console script for ``entry`` lives (as the launcher looks for it)."""
    if _windows():
        return slot / "Scripts" / f"{entry}.exe"
    return slot / "bin" / entry


def _plan(runtime: ModuleType, spec: ToolSpec, payload_hash: str, uv: str) -> Plan:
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
    if selected and not _runnable(runtime, spec, uv, cast(str, current)):
        return Plan("repair", current)  # it is not reused, so a new generation is built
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
        uv = _on_path("uv")
        if not uv:  # it builds, installs and admits; the launchers need it on PATH too
            raise Blocked(
                "uv is not on PATH; it builds and installs the tool and the launchers find its "
                "prepared Python with it. Install uv or add it to PATH, then rerun agent-machines restore"
            )
        # On Windows an X.Y request becomes the exact managed patch once, for build, slot, admission
        # and the launchers alike (RedirectionGuard refuses the X.Y junction path). This is only a
        # read-only probe: nothing is prepared before the declaration, the install root and the
        # launcher names are validated and the install lock is held.
        requested = cast(str, spec.python)
        spec = replace(spec, python=_selection(spec, uv, requested, prepare=False))
        runtime = _load_runtime(scripts)
        fingerprint = _fingerprint(runtime, spec.source)
        payload_hash = _identity(fingerprint, spec)
        plan = _plan(runtime, spec, payload_hash, uv)
        if plan.action == "none":
            return Outcome("none", detail=f"present@{version} (generation {plan.current})")
        if dry_run:
            return Outcome(
                plan.action, True,
                f"would {plan.action} {spec.name} {version} into {spec.root}: build a wheel with a "
                f"uv-managed Python matching '{spec.python}', install it into a new generation, "
                "verify, then switch current-version",
            )
        stack = ExitStack()
        try:
            stack.enter_context(runtime._kernel_lease(
                spec.root, LOCK_NAME, kind=LOCK_KIND, shared=False, timeout=lock_timeout,
            ))
        except TimeoutError as exc:
            raise Blocked(f"another reconcile holds the install lock for {spec.root}: {exc}") from exc
        with stack:
            owned = _check_owner(spec)  # re-checked under the lease: another tool may have claimed it
            plan = _plan(runtime, spec, payload_hash, uv)  # re-checks the launcher names under the lease
            if _unpinned(requested, cast(str, spec.python)):
                # Only now may the managed Python be prepared (restore's bootstrap form), then pinned.
                spec = replace(spec, python=_selection(spec, uv, requested, prepare=True))
                payload_hash = _identity(fingerprint, spec)
                plan = _plan(runtime, spec, payload_hash, uv)
            if not owned:
                _claim_owner(spec)
            if plan.action == "none":
                return Outcome("none", detail=f"present@{version} (applied by a concurrent reconcile)")
            return _apply(runtime, spec, uv, dist, version, payload_hash, plan)
    except Blocked as exc:
        return Outcome("blocked", detail=str(exc), reason=str(exc))
    except ToolError as exc:
        return Outcome("error", detail=str(exc))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:  # must not abort the whole run
        return Outcome("error", detail=f"unexpected {type(exc).__name__}: {exc}")


def _repair_generation(version: str) -> str:
    return f"{version}+repair.{uuid.uuid4().hex}"  # never touch an unfinished or conflicting slot


def _generation(
    runtime: ModuleType, spec: ToolSpec, version: str, payload_hash: str, uv: str,
) -> tuple[str, bool]:
    decision = runtime.check_admission(spec.root, version, payload_hash=payload_hash)
    if decision == runtime.ADMIT_REUSE and _runnable(runtime, spec, uv, version):
        return version, True
    if decision == runtime.ADMIT_CONSTRUCT and not runtime.version_dir(spec.root, version).exists():
        return version, False
    return _repair_generation(version), False


def _apply(
    runtime: ModuleType, spec: ToolSpec, uv: str, dist: str, version: str, payload_hash: str, plan: Plan,
) -> Outcome:
    previous = plan.current
    _sweep_staging(runtime, spec)  # stages of earlier candidates whose owners are gone
    generation, reuse = _generation(runtime, spec, version, payload_hash, uv)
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
    selection stays, the launchers this call created or replaced are put back and a launcher
    directory this call created is removed; the old launchers' own directory was never touched.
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
            # Recorded before anything is published, so a launcher left behind in a former bin_dir
            # (or after a crash) is still known when launcher directories are collected. An older
            # record that cannot account for its launchers pins the directories present now.
            try:
                recorded, pinned = _recorded_launchers(spec)
                _record_launchers(spec, recorded | {
                    str(_shim_path(spec, entry)) for entry in spec.entry_points
                }, pinned)
            except (OSError, ValueError) as exc:
                raise ToolError(
                    f"cannot record the launchers of {spec.name} in {spec.root / OWNER_FILE}: {exc}. "
                    "Nothing was published; restore that file's access and rerun agent-machines restore"
                ) from exc
            fresh = _write_assets(spec)  # beside the launcher directory the current launchers run
            try:
                published = _write_shims(spec)  # every entry exists before the selector can move
                try:
                    runtime.activate(spec.root, generation, link_free=True)  # the atomic switch
                except BaseException:
                    _undo_shims(spec, published)
                    raise
            except BaseException:
                if fresh is not None:  # nothing references it once the old launchers are back
                    shutil.rmtree(fresh, ignore_errors=True)
                raise
            # Kept: whatever a launcher of ours still runs, in any bin_dir it was published to, and
            # what the replaced ones ran (a start that read the old launcher just before it was
            # replaced may still be on its way there), and every directory an older record left
            # unaccounted for. If a recorded launcher cannot be checked, what it runs is unknown
            # and nothing is collected.
            try:
                refs, launchers, pinned, complete = _launcher_refs(spec)
                keep = refs | pinned | {
                    ref for _entry, old in published.replaced.values() if (ref := _launcher_ref(old))
                }
                keep.add(f"{LAUNCHERS_DIR}/{_launcher_id(spec)}")
                _record_launchers(spec, launchers | {str(_shim_path(spec, e)) for e in spec.entry_points}, pinned)
                if complete:
                    _collect_launchers(spec, keep)
            except OSError:
                pass  # the switch succeeded; an unreferenced directory is collected next time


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
        _child(_venv_argv(spec, uv, slot, request), cwd=source, custody=custody)
        _child([uv, "pip", "install", "--python", str(python), str(wheels[0])],
               cwd=source, custody=custody)
        _verify_installed(spec, dist, wheel_version, slot, custody)
        if _find_managed(uv, request) is None or not _slot_admitted(slot, uv):
            raise ToolError(
                f"candidate {slot} does not rest on a prepared uv-managed Python matching "
                f"'{request}' (its launchers could not start it); nothing was selected"
            )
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


def _ps_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _engine_argv(spec: ToolSpec, body: str) -> list[str]:
    """A child that dot-sources the installer engine and runs ``body``, as the installer does.

    The policy is bypassed for this process only (``-ExecutionPolicy Bypass``, as the installer
    driver starts its PowerShell), so a Restricted machine or user policy cannot stop it; native
    stderr is not an error (``Continue``, so 5.1 does not turn uv's progress into a terminating
    NativeCommandError before the engine's own fallbacks run), and the exit code is the result.
    """
    host = _on_path("pwsh") or _on_path("powershell")
    if not host:
        raise ToolError("PowerShell (pwsh or powershell) was not found on PATH; it runs the installer engine")
    engine = (spec.scripts or _scripts_dir()) / ENGINE_SCRIPT
    script = (
        "$ErrorActionPreference = 'Continue'\n"
        # The engine's progress helpers, as other callers of the engine define them.
        "function Write-Step([string]$Message) { [Console]::Error.WriteLine($Message) }\n"
        "function Write-Ok([string]$Message) { [Console]::Error.WriteLine($Message) }\n"
        "function Write-Warn([string]$Message) { [Console]::Error.WriteLine($Message) }\n"
        f". {_ps_literal(str(engine))}\n"
        f"{body}\n"
    )
    # The script stays last: it is the one argument -Command takes.
    return [host, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script]


def _venv_argv(spec: ToolSpec, uv: str, slot: Path, request: str) -> list[str]:
    """The slot's construction child: the installer engine's own managed-only venv form.

    Windows runs the engine's ``New-SignedVenv`` (a signed uv-managed base when one is prepared,
    else ``uv venv --managed-python`` with its resilient retries and its exact-patch retry when
    RedirectionGuard refuses the X.Y request, ``os error 448``). Elsewhere it is the same
    ``uv venv <dir> --managed-python --python <request>`` form the engine uses. Either way the
    base is a uv-managed interpreter for the project's request, never a default or system one.
    """
    if not _windows():
        return [uv, "venv", str(slot), "--managed-python", "--python", request]
    python = slot / "Scripts" / "python.exe"
    return _engine_argv(spec, (
        "$ok = $false\n"
        f"try {{ if (New-SignedVenv -VenvDir {_ps_literal(str(slot))} -VenvPython {_ps_literal(str(python))} "
        f"-PythonVersion {_ps_literal(request)} -UvCommand {_ps_literal(uv)} -RequireSignedBase $true "
        "-AllowExisting $false -WithoutPip) { $ok = $true } }\n"
        "catch { [Console]::Error.WriteLine(\"New-SignedVenv failed: $_\") }\n"
        "if ($ok) { exit 0 } else { [Console]::Error.WriteLine('New-SignedVenv failed'); exit 1 }"
    ))


def _exact_patch(spec: ToolSpec, uv: str, request: str) -> str | None:
    """The engine's exact managed patch for an ``X.Y`` request (``Resolve-UvManagedPatchVersion``).

    It is what ``New-SignedVenv`` retries with when RedirectionGuard refuses the X.Y path; asking
    it once up front makes build, slot, admission and launch all use that same selection.
    """
    argv = _engine_argv(spec, (
        f"$v = Resolve-UvManagedPatchVersion -PythonVersion {_ps_literal(request)} -UvCommand {_ps_literal(uv)}\n"
        "if ($v) { [Console]::Out.WriteLine($v) }\n"
        "exit 0"
    ))
    try:
        result = run_caller_owned(
            argv, timeout=ENGINE_QUERY_TIMEOUT_S, input_text="",
            max_stdout_bytes=65536, max_stderr_bytes=65536, env=_child_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise Blocked(
            f"the installer engine did not resolve the managed Python patch for '{request}' within "
            f"{ENGINE_QUERY_TIMEOUT_S:g}s; nothing was changed. Rerun agent-machines restore"
        ) from exc
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
        return None
    lines = [line.strip() for line in str(result.stdout or "").splitlines() if line.strip()]
    if result.returncode != 0 or len(lines) != 1 or not re.fullmatch(r"\d+\.\d+\.\d+", lines[0]):
        return None
    return lines[0]


def _prepare_python(uv: str, request: str) -> None:
    """Prepare the managed Python, in the installer bootstrap's own form (bootstrap-uv)."""
    try:
        result = run_caller_owned(
            [uv, "python", "install", "--no-bin", "--no-registry", request],
            timeout=CHILD_TIMEOUT_S, input_text="",
            max_stdout_bytes=65536, max_stderr_bytes=65536, env=_child_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise Blocked(f"`uv python install {request}` did not finish within {CHILD_TIMEOUT_S:g}s") from exc
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as exc:
        raise ToolError(f"cannot prepare a uv-managed Python for '{request}': {exc}") from exc
    if result.returncode != 0:
        raise ToolError(
            f"`uv python install --no-bin --no-registry {request}` failed ({result.returncode}): "
            f"{str(result.stderr or '').strip()[-400:]}"
        )


def _unpinned(requested: str, selected: str) -> bool:
    """Whether the read-only probe left a Windows ``X.Y`` request unpinned (nothing prepared yet)."""
    minor = requested.removeprefix("cpython@")
    return _windows() and bool(_MINOR_REQUEST.fullmatch(minor)) and selected == requested


def _selection(spec: ToolSpec, uv: str, request: str, *, prepare: bool) -> str:
    """The one managed selection used end to end: on Windows an ``X.Y`` request is pinned to the
    engine's exact patch (preparing it first, as restore does, when none is prepared yet);
    otherwise the request itself. Without ``prepare`` it is a read-only probe that keeps the
    request when nothing is prepared; reconcile prepares only under the install lock."""
    minor = request.removeprefix("cpython@")
    if not _windows() or not _MINOR_REQUEST.fullmatch(minor):
        return request
    exact = _exact_patch(spec, uv, minor)
    if exact is None and prepare:
        _prepare_python(uv, minor)
        exact = _exact_patch(spec, uv, minor)
    if exact is not None:
        return exact
    if not prepare:
        return request
    raise ToolError(
        f"no prepared uv-managed Python matches '{request}' after preparing it; run "
        f"`uv python install {minor}`, then rerun agent-machines restore"
    )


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
