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

This module keeps the declaration, the plan and apply; private siblings hold the rest:
``managed_python_tool_model`` (constants, errors, value types; the public ones are
re-exported here), ``managed_python_tool_env`` (platform, payload helpers, owned
children, uv queries, slot admission), ``managed_python_tool_shims`` (launchers and the
install-root ownership record), ``managed_python_tool_build`` (construction argv and the
managed interpreter selection) and ``managed_python_tool_assets`` (generated texts).
"""


from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import uuid
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import Any, cast

from .managed_python_tool_assets import VERIFY
from .managed_python_tool_model import (
    Blocked as Blocked,
    CHILD_TIMEOUT_S as CHILD_TIMEOUT_S,
    CONSTRUCTION as CONSTRUCTION,
    CONSTRUCTION_TIMEOUT_S as CONSTRUCTION_TIMEOUT_S,
    ChildFailed as ChildFailed,
    Custody as Custody,
    ENGINE_QUERY_TIMEOUT_S as ENGINE_QUERY_TIMEOUT_S,
    ENGINE_SCRIPT as ENGINE_SCRIPT,
    EXIT_BROKEN_SLOT as EXIT_BROKEN_SLOT,
    EXIT_NO_UV as EXIT_NO_UV,
    EXIT_NO_VERSION as EXIT_NO_VERSION,
    EXIT_UNAVAILABLE as EXIT_UNAVAILABLE,
    FIND_ARGS as FIND_ARGS,
    LAUNCHERS_DIR as LAUNCHERS_DIR,
    LEGACY_LAUNCHER_DIR as LEGACY_LAUNCHER_DIR,
    LOCK_KIND as LOCK_KIND,
    LOCK_NAME as LOCK_NAME,
    LOCK_TIMEOUT_S as LOCK_TIMEOUT_S,
    MANAGER as MANAGER,
    OWNER_FILE as OWNER_FILE,
    OWNER_PREFIX as OWNER_PREFIX,
    Outcome as Outcome,
    PAYLOAD_ROOT_ENV as PAYLOAD_ROOT_ENV,
    PLATFORMS as PLATFORMS,
    Plan as Plan,
    Published as Published,
    RUNTIME_FILES as RUNTIME_FILES,
    STAGING_DIR as STAGING_DIR,
    TOOL_UV_ENV as TOOL_UV_ENV,
    ToolError as ToolError,
    ToolSpec as ToolSpec,
    UV_QUERY_TIMEOUT_S as UV_QUERY_TIMEOUT_S,
    Unconfirmed as Unconfirmed,
    _FIELDS,
    _NAME,
    _NotReusable,
    _OPTION_FIELDS,
    _REJECTED,
    _REQUEST,
    _SKIP_DIRS,
    _SLOT_VERSION,
)
from . import managed_python_tool_env as _env
from . import managed_python_tool_shims as _shims
from . import managed_python_tool_build as _build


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
    if _env._windows() and any(ch in str(root) for ch in '%"!&^'):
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
        if not _env._windows():  # on Windows a copied read-only bit would only block removing the stage
            destination.chmod(path.stat().st_mode & 0o777)
    return target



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
    if _env._find_managed(uv, cast(str, spec.python)) is None:
        return False
    return _env._slot_admitted(slot, uv)


def _slot_entry(slot: Path, entry: str) -> Path:
    """Where the slot's console script for ``entry`` lives (as the launcher looks for it)."""
    if _env._windows():
        return slot / "Scripts" / f"{entry}.exe"
    return slot / "bin" / entry


def _plan(runtime: ModuleType, spec: ToolSpec, payload_hash: str, uv: str) -> Plan:
    states = [_shims._shim_state(spec, entry) for entry in spec.entry_points]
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
    launchers = all(state == "current" for state, _ in states) and _shims._assets_current(spec)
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
        scripts = _env._scripts_dir(home)
        spec = _spec(desired, home, scripts)
        _shims._check_owner(spec)  # a foreign root is refused before anything else, also for a dry run
        dist, version, requires = _project(spec.source)
        spec = replace(spec, python=_request(spec, requires, spec.source))  # the effective request
        uv = _env._on_path("uv")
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
        spec = replace(spec, python=_build._selection(spec, uv, requested, prepare=False))
        runtime = _env._load_runtime(scripts)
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
            owned = _shims._check_owner(spec)  # re-checked under the lease: another tool may have claimed it
            plan = _plan(runtime, spec, payload_hash, uv)  # re-checks the launcher names under the lease
            if _build._unpinned(requested, cast(str, spec.python)):
                # Only now may the managed Python be prepared (restore's bootstrap form), then pinned.
                spec = replace(spec, python=_build._selection(spec, uv, requested, prepare=True))
                payload_hash = _identity(fingerprint, spec)
                plan = _plan(runtime, spec, payload_hash, uv)
            if not owned:
                _shims._claim_owner(spec)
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
                recorded, pinned = _shims._recorded_launchers(spec)
                _shims._record_launchers(spec, recorded | {
                    str(_shims._shim_path(spec, entry)) for entry in spec.entry_points
                }, pinned)
            except (OSError, ValueError) as exc:
                raise ToolError(
                    f"cannot record the launchers of {spec.name} in {spec.root / OWNER_FILE}: {exc}. "
                    "Nothing was published; restore that file's access and rerun agent-machines restore"
                ) from exc
            fresh = _shims._write_assets(spec)  # beside the launcher directory the current launchers run
            try:
                published = _shims._write_shims(spec)  # every entry exists before the selector can move
                try:
                    runtime.activate(spec.root, generation, link_free=True)  # the atomic switch
                except BaseException:
                    _shims._undo_shims(spec, published)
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
                refs, launchers, pinned, complete = _shims._launcher_refs(spec)
                keep = refs | pinned | {
                    ref for _entry, old in published.replaced.values() if (ref := _shims._launcher_ref(old))
                }
                keep.add(f"{LAUNCHERS_DIR}/{_shims._launcher_id(spec)}")
                _shims._record_launchers(spec, launchers | {str(_shims._shim_path(spec, e)) for e in spec.entry_points}, pinned)
                if complete:
                    _shims._collect_launchers(spec, keep)
            except OSError:
                pass  # the switch succeeded; an unreferenced directory is collected next time


def _verify_installed(
    spec: ToolSpec, dist: str, expected_version: str | None, slot: Path, custody: Custody,
) -> None:
    """The slot runs, the distribution (and version, if known) is installed, every entry exists."""
    scripts = "Scripts" if _env._windows() else "bin"
    python = slot / scripts / ("python.exe" if _env._windows() else "python")
    _env._child([str(python), "-I", "-c", VERIFY, dist, expected_version or "-", *spec.entry_points],
           cwd=spec.source, custody=custody)
    for entry in spec.entry_points:
        exe = slot / scripts / (entry + (".exe" if _env._windows() else ""))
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
    scripts = "Scripts" if _env._windows() else "bin"
    python = slot / scripts / ("python.exe" if _env._windows() else "python")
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
        _env._child([uv, "build", "--wheel", "--managed-python", "--python", request,
                "--out-dir", str(wheel_dir), str(source)], cwd=source, custody=custody)
        wheels = sorted(wheel_dir.glob("*.whl"))
        if len(wheels) != 1:
            raise ToolError(f"`uv build --wheel` left {len(wheels)} wheels in {wheel_dir}; expected 1")
        wheel_version = wheels[0].name.split("-")[1]
        _env._child(_build._venv_argv(spec, uv, slot, request), cwd=source, custody=custody)
        _env._child([uv, "pip", "install", "--python", str(python), str(wheels[0])],
               cwd=source, custody=custody)
        _verify_installed(spec, dist, wheel_version, slot, custody)
        if _env._find_managed(uv, request) is None or not _env._slot_admitted(slot, uv):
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
