"""Latest-wins selection inside the existing queue admission transaction."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .core import RequestSpec, TrustedRunner

_SLOT_RE = re.compile(r"[0-9][A-Za-z0-9._+-]*")


def _selector_path(home: Path | None = None) -> Path:
    return (Path.home() if home is None else home) / ".copilot-extensions" / "install-footprint"


def _require_ordinary(path: Path, expected: Callable[[int], bool]) -> None:
    info = path.lstat()
    if not expected(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError(f"invalid install footprint selector: {path} must be an ordinary path")


def staged_app_manager_ready(app_root: Path) -> bool:
    """Return True only when ``app_root`` selects a completed, single-link staged Manager slot with an interpreter."""
    try:
        current = app_root / "current-version"
        _require_ordinary(app_root.parent, stat.S_ISDIR)
        _require_ordinary(app_root, stat.S_ISDIR)
        current_info = current.lstat()
        if (
            not stat.S_ISREG(current_info.st_mode)
            or current_info.st_nlink != 1
            or getattr(current_info, "st_file_attributes", 0) & 0x400
        ):
            return False
        with current.open("rb") as stream:
            fd_info = os.fstat(stream.fileno())
            if not stat.S_ISREG(fd_info.st_mode) or fd_info.st_nlink != 1:
                return False
            raw = stream.read(4097)
        if len(raw) > 4096:
            return False
        slot = raw.decode("utf-8-sig").strip()
        if not slot or not _SLOT_RE.fullmatch(slot) or slot.endswith("."):
            return False
        versions_dir = app_root / "versions"
        _require_ordinary(versions_dir, stat.S_ISDIR)
        slot_dir = versions_dir / slot
        _require_ordinary(slot_dir, stat.S_ISDIR)
        complete_file = slot_dir / ".install-complete.json"
        complete_info = complete_file.lstat()
        if (
            not stat.S_ISREG(complete_info.st_mode)
            or complete_info.st_nlink != 1
            or getattr(complete_info, "st_file_attributes", 0) & 0x400
        ):
            return False
        with complete_file.open("rb") as stream:
            fd_info = os.fstat(stream.fileno())
            if not stat.S_ISREG(fd_info.st_mode) or fd_info.st_nlink != 1:
                return False
            marker_bytes = stream.read(65537)
        if len(marker_bytes) > 65536:
            return False

        def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
            out: dict[str, object] = {}
            for k, v in pairs:
                if k in out:
                    raise ValueError(f"duplicate key {k!r}")
                out[k] = v
            return out

        marker = json.loads(marker_bytes.decode("utf-8"), object_pairs_hook=_unique_pairs)
        allowed = {"version", "completed_at", "pid", "payload_hash"}
        required = {"version", "completed_at", "pid"}
        if not (
            isinstance(marker, dict)
            and required.issubset(marker)
            and set(marker).issubset(allowed)
            and marker.get("version") == slot
            and isinstance(marker.get("completed_at"), str)
            and bool(marker["completed_at"])
            and isinstance(marker.get("pid"), int)
            and not isinstance(marker.get("pid"), bool)
            and marker["pid"] >= 0
            and ("payload_hash" not in marker or isinstance(marker["payload_hash"], str))
        ):
            return False
        uv_lock = slot_dir / "uv.lock"
        _require_ordinary(uv_lock, stat.S_ISREG)
        venv_dir = slot_dir / ".venv"
        _require_ordinary(venv_dir, stat.S_ISDIR)
        pyvenv_cfg = venv_dir / "pyvenv.cfg"
        _require_ordinary(pyvenv_cfg, stat.S_ISREG)
        launchers = ("worktree-manager.ps1", "worktree-manager.cmd") if os.name == "nt" else ("worktree-manager.sh",)
        for launcher_name in launchers:
            launcher = slot_dir / launcher_name
            _require_ordinary(launcher, stat.S_ISREG)
            if os.name != "nt" and not os.access(launcher, os.X_OK):
                return False
        subpaths = ("Scripts/python.exe",) if os.name == "nt" else ("bin/python", "Scripts/python.exe")
        for sub in subpaths:
            candidate = venv_dir / sub
            if not os.path.lexists(candidate):
                continue
            if os.name == "nt":
                if candidate.is_file() and not candidate.is_symlink():
                    return True
            else:
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    return True
        return False
    except (OSError, UnicodeError, ValueError):
        return False


def install_footprint(home: Path | None = None) -> str:
    """Return ``'new'`` or ``'legacy'`` from the profile's bounded install-footprint selector."""
    path = _selector_path(home)
    try:
        _require_ordinary(path.parent, stat.S_ISDIR)
        _require_ordinary(path, stat.S_ISREG)
        with path.open("rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError(f"install footprint selector must be a regular file: {path}")
            value = stream.read(9)
    except FileNotFoundError:
        return "legacy"
    if value in (b"new", b"new\n", b"new\r\n"):
        return "new"
    if value in (b"legacy", b"legacy\n", b"legacy\r\n"):
        return "legacy"
    raise ValueError(
        f"invalid install footprint selector {path}: expected 'new' or 'legacy', found {value!r}"
    )


def default_manager_root(*, home: Path | None = None, cell: str = "") -> Path:
    """Return the canonical default Manager root for ``home`` (always profile home, not AGENT_HOME)."""
    profile_home = Path.home() if home is None else home
    if not cell and install_footprint(profile_home) == "new":
        candidate = profile_home / ".copilot-extensions" / "apps" / "worktree-manager"
    else:
        candidate = profile_home / ".worktree-manager"
    return candidate.resolve()


def default_manager_root_or_none(*, home: Path | None = None, cell: str = "") -> Path | None:
    """Like :func:`default_manager_root`, returning ``None`` when the selector or path is invalid."""
    profile_home = Path.home() if home is None else home
    try:
        return default_manager_root(home=profile_home, cell=cell)
    except (OSError, RuntimeError, ValueError):
        return None


def _execution_home(value: str, cwd: str) -> str:
    from .core import InvalidRequestError

    selected = os.path.normpath(os.path.join(cwd, value))
    if not os.path.isabs(selected):
        raise InvalidRequestError("installation home requires an absolute execution directory")
    return selected


def capture_home(spec: RequestSpec, runner: TrustedRunner) -> RequestSpec:
    if spec.backend not in {"manager", "engine", "engine-launch-update"}:
        return spec
    context = dict(spec.context)
    home = context.get("AGENT_HOME", "").strip()
    if not home:
        return spec
    context["AGENT_HOME"] = _execution_home(home, runner.cwd)
    return replace(spec, context=tuple(context.items()))


def _default_manager_scope_path(
    *,
    cell: str,
    default_roots: dict[bool, str | None] | None = None,
) -> str | None:
    """Resolve and cache the profile's canonical default Manager root for queue scoping."""
    has_cell = bool(cell)
    if default_roots is not None and has_cell in default_roots:
        return default_roots[has_cell]
    resolved = default_manager_root_or_none(cell=cell)
    key = None if resolved is None else os.path.normcase(os.path.normpath(str(resolved)))
    if default_roots is not None:
        default_roots[has_cell] = key
    return key


def _normalized_cell(spec: RequestSpec) -> str:
    context = dict(spec.context)
    cell = context.get("COPILOT_EXTENSIONS_CONTEXT", "")
    if not cell:
        return ""
    selected = Path(cell).expanduser()
    if not selected.is_absolute():
        if not spec.cwd or not Path(spec.cwd).is_absolute():
            return ""
        selected = Path(spec.cwd) / selected
    receipt = Path(os.path.normcase(os.path.normpath(str(selected))))
    if receipt.name == "install.json" and receipt.parent.parent.name == "plugins":
        return str(receipt.parent.parent.parent)
    return str(receipt)


def _is_superseding_eligible(spec: RequestSpec) -> bool:
    if spec.backend not in {"manager", "engine", "engine-launch-update"}:
        return False
    if spec.backend == "engine-launch-update":
        if "--no-update" in spec.argv or spec.argv[:1] in {
            ("bootstrap",), ("reconcile",), ("staged",),
        }:
            return False
    return True


def prepare_scope_cache(
    spec: RequestSpec, runner: TrustedRunner, *, db_root: Path | None = None,
) -> dict[bool, str | None]:
    """Pre-resolve needed default Manager roots before taking the queue write lock."""
    cache: dict[bool, str | None] = {}
    if not _is_superseding_eligible(spec):
        return cache
    context = dict(spec.context)
    cell = context.get("COPILOT_EXTENSIONS_CONTEXT", "")
    if not context.get("WORKTREE_MANAGER_ROOT"):
        _default_manager_scope_path(cell=cell, default_roots=cache)
        return cache
    if db_root is None:
        return cache
    db_file = db_root / "queue.sqlite3"
    if not db_file.is_file():
        return cache
    target_cell = _normalized_cell(spec)
    from .core import HotJournalRecoveryError, _database, _request

    rows = []
    for create in (False, True):
        try:
            with _database(db_root, create=create) as db:
                rows = db.execute(
                    """SELECT * FROM requests WHERE state='pending' AND started_at IS NULL
                    AND finished_at IS NULL AND boot_id IS NULL""",
                ).fetchall()
            break
        except HotJournalRecoveryError:
            if create:
                raise
    for row in rows:
        waiter = _request(row, db_root)
        if not _is_superseding_eligible(waiter.spec):
            continue
        if _normalized_cell(waiter.spec) != target_cell:
            continue
        waiter_ctx = dict(waiter.spec.context)
        if not waiter_ctx.get("WORKTREE_MANAGER_ROOT"):
            _default_manager_scope_path(
                cell=waiter_ctx.get("COPILOT_EXTENSIONS_CONTEXT", ""),
                default_roots=cache,
            )
            break
    return cache


def _update_scope(
    spec: RequestSpec,
    runner: TrustedRunner,
    *,
    default_roots: dict[bool, str | None] | None = None,
) -> tuple[str, ...] | None:
    from .core import InvalidRequestError

    if not _is_superseding_eligible(spec):
        return None
    context = dict(spec.context)

    def path(value: str) -> str:
        selected = Path(value).expanduser()
        if not selected.is_absolute():
            if not spec.cwd or not Path(spec.cwd).is_absolute():
                raise InvalidRequestError("update scope requires an absolute request cwd")
            selected = Path(spec.cwd) / selected
        return os.path.normcase(os.path.normpath(str(selected)))

    cell = context.get("COPILOT_EXTENSIONS_CONTEXT", "")
    if cell:
        receipt = Path(path(cell))
        # Receipts from different plugins in one installation share its slot.
        if receipt.name == "install.json" and receipt.parent.parent.name == "plugins":
            cell = str(receipt.parent.parent.parent)
        else:
            cell = str(receipt)
    home = os.path.normcase(_execution_home(
        context.get("AGENT_HOME", "").strip() or str(Path.home()), runner.cwd,
    ))
    configured_manager = context.get("WORKTREE_MANAGER_ROOT")
    if configured_manager:
        manager = path(configured_manager)
    else:
        resolved_manager = _default_manager_scope_path(cell=cell, default_roots=default_roots)
        if resolved_manager is None:
            return None
        manager = resolved_manager
    project = spec.project
    if spec.backend == "manager" and project and Path(project).is_absolute() and path(project) == manager:
        project = ""
        for index, argument in enumerate(spec.argv):
            if argument == "--project" and index + 1 < len(spec.argv):
                project = spec.argv[index + 1]
            elif argument.startswith("--project="):
                project = argument.partition("=")[2]
    return home, cell, manager, spec.authority, project


def supersede_waiting(
    db: sqlite3.Connection,
    root: Path,
    spec: RequestSpec,
    runner: TrustedRunner,
    successor: str,
    default_roots: dict[bool, str | None] | None = None,
) -> None:
    from .core import StateError, _request

    cache = {} if default_roots is None else default_roots
    scope = _update_scope(spec, runner, default_roots=cache)
    if scope is None:
        return
    waiting = [
        _request(row, root) for row in db.execute(
            """SELECT * FROM requests WHERE state='pending' AND started_at IS NULL
            AND finished_at IS NULL AND boot_id IS NULL AND id<>?""", (successor,),
        )
    ]
    peers = [
        request for request in waiting
        if _normalized_cell(request.spec) == scope[1]
        and _update_scope(request.spec, request.runner, default_roots=cache) == scope
    ]
    if "--auto" in spec.argv and any("--auto" not in request.spec.argv for request in peers):
        raise StateError("explicit update already waiting; automatic request not admitted")
    if "--auto" in spec.argv:
        incoming_pinned = bool(dict(spec.context).get("WORKTREE_MANAGER_ROOT"))
        peers = [
            request for request in peers
            if bool(dict(request.spec.context).get("WORKTREE_MANAGER_ROOT")) == incoming_pinned
        ]
    db.executemany(
        """UPDATE requests SET state='completed',exit_code=125,error=?,finished_at=?
        WHERE id=?""",
        [
            (f"superseded by update request {successor}; nothing ran", time.time(), request.id)
            for request in peers
        ],
    )


def peek_next_request(root: Path, request_id: str | None) -> Any:
    """Read the next pending/selected request outside SQLite's write transaction."""
    from .core import HotJournalRecoveryError, _database, _request

    if not (root / "queue.sqlite3").is_file():
        return None
    for create in (False, True):
        try:
            with _database(root, create=create) as db:
                row = (
                    db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
                    if request_id is not None else db.execute(
                        "SELECT * FROM requests WHERE state='pending' ORDER BY rowid LIMIT 1",
                    ).fetchone()
                )
            return None if row is None else _request(row, root)
        except HotJournalRecoveryError:
            if create:
                raise
    return None
