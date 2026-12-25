"""Forward the outgoing footprint's resolver entry points to the selected one.

Live sessions keep the hook commands they were launched with, and those call
the legacy installation's resolvers by path
(``~/.agent-worktrees/bin/resolve-runtime.{ps1,sh}``). A resolver that predates
``footprint_follow`` neither honors the write fence nor follows a completed
migration, so it would keep running the legacy runtime against legacy state.

Before the fence goes up, ``forward`` replaces those resolvers with the incoming
footprint's follow-aware copies; the originals are kept in the migration folder
with their hashes. The replacement is the same self-contained file the
installer publishes, so a resolver that already carries ``MARKER`` is left
alone. Forwarding stays after an apply: the hooks keep calling that path.
``restore`` puts the originals back once a rollback has reselected the legacy
footprint, and when an apply ends before its switch; a file changed since it
was forwarded (an installer update, say) is never overwritten.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from . import footprint_follow as follow
from . import footprint_migration_copy as copying
from . import footprint_migration_services as services
from . import footprint_migration_state as states

APP = "agent-worktrees"
NAMES = ("resolve-runtime.ps1", "resolve-runtime.sh")
RECORD = "forwarding.json"
SCHEMA = "copilot-extensions.footprint-forwarding"
_PACKAGE_SCRIPTS = ("agent_worktrees", "_runtime_assets", "scripts")
_SITE_PACKAGES = (
    "Lib/site-packages", ".venv/Lib/site-packages",
    "lib/python3*/site-packages", ".venv/lib/python3*/site-packages",
)
# A resolver can be open in a live hook at the moment it is replaced (Windows).
_REPLACE_ATTEMPTS = 40
_REPLACE_PAUSE_SECONDS = 0.05


class ForwardingError(RuntimeError):
    """Forwarding could not complete; ``reason`` names why for the receipt."""

    def __init__(self, reason: str, detail: str, record: dict[str, Any] | None = None) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.partial = record


def legacy_bin(home: Path) -> Path:
    return home / f".{APP}" / "bin"


def _follow_aware(data: bytes) -> bool:
    return follow.MARKER.encode("ascii") in data


def report(home: Path) -> list[dict[str, Any]]:
    """Read-only: each legacy resolver and whether it already follows a migration."""
    entries: list[dict[str, Any]] = []
    for name in NAMES:
        path = legacy_bin(home) / name
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            entries.append({"name": name, "path": str(path), "present": False})
            continue
        except OSError as error:
            entries.append({"name": name, "path": str(path), "present": True,
                            "error": f"{type(error).__name__}: {error}"})
            continue
        entries.append({"name": name, "path": str(path), "present": True,
                        "followAware": _follow_aware(data)})
    return entries


def _slots(root: Path, version: str | None) -> list[Path]:
    """Candidate incoming slots: the named version, else current, else newest first."""
    versions = root / "versions"
    named: list[Path] = []
    if version:
        named.append(versions / version)
    try:
        current = (root / "current-version").read_text(encoding="utf-8").strip()
    except OSError:
        current = ""
    if current and "/" not in current and "\\" not in current and current not in (".", ".."):
        named.append(versions / current)
    try:
        others = sorted((entry for entry in versions.iterdir() if entry.is_dir()),
                        key=lambda entry: entry.stat().st_mtime, reverse=True)
    except OSError:
        others = []
    return list(dict.fromkeys([*named, *others]))


def _scripts_dirs(slot: Path) -> Iterable[Path]:
    for pattern in _SITE_PACKAGES:
        for site in sorted(slot.glob(pattern)):
            yield site.joinpath(*_PACKAGE_SCRIPTS)
    yield slot / "scripts"


def source(home: Path, version: str | None = None) -> Path | None:
    """The incoming agent-worktrees runtime's follow-aware resolver directory."""
    root = follow.folder(home).parent / "apps" / APP
    for slot in _slots(root, version):
        for scripts in _scripts_dirs(slot):
            try:
                if all(_follow_aware((scripts / name).read_bytes()) for name in NAMES):
                    return scripts
            except OSError:
                continue
    return None


def _replace(path: Path, data: bytes) -> None:
    """Atomically replace ``path`` with ``data``, keeping its permission bits."""
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        mode = 0o755 if path.suffix == ".sh" else 0o644
    staged = copying._write_staged(path, data)
    try:
        os.chmod(staged, mode)
        for attempt in range(_REPLACE_ATTEMPTS):
            try:
                os.replace(staged, path)
                break
            except PermissionError:
                if attempt == _REPLACE_ATTEMPTS - 1:
                    raise
                time.sleep(_REPLACE_PAUSE_SECONDS)
        copying._sync_directory(path.parent)
    finally:
        staged.unlink(missing_ok=True)


def _record_path(folder: Path) -> Path:
    return folder / RECORD


def read_record(folder: Path) -> dict[str, Any] | None:
    try:
        record = json.loads(_record_path(folder).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(record, dict) or record.get("schema") != SCHEMA:
        raise ValueError(f"not a forwarding record: {_record_path(folder)}")
    return record


def forward(home: Path, folder: Path, version: str | None = None) -> dict[str, Any]:
    """Forward the legacy resolvers; the record is written before any file changes."""
    bin_dir = legacy_bin(home)
    record: dict[str, Any] = {"schema": SCHEMA, "version": 1, "bin": str(bin_dir), "entries": []}
    pending: list[tuple[Path, bytes]] = []
    scripts: Path | None = None
    for name in NAMES:
        target = bin_dir / name
        try:
            data = target.read_bytes()
        except FileNotFoundError:
            record["entries"].append({"name": name, "status": "absent"})
            continue
        if _follow_aware(data):
            record["entries"].append({"name": name, "status": "already-follow-aware",
                                      "sha256": copying.sha256(target)})
            continue
        scripts = scripts or source(home, version)
        if scripts is None:
            raise ForwardingError(
                "forwarding-source-missing",
                f"{target} predates follow-the-move and the staged {APP} runtime has no "
                "follow-aware resolver to forward it to; live sessions would keep writing "
                "the legacy state",
            )
        replacement = (scripts / name).read_bytes()
        backup = folder / "forwarding" / name
        copying.write_private(backup, data)
        record["entries"].append({
            "name": name, "status": "forwarded", "path": str(target), "backup": str(backup),
            "original": copying.sha256(backup), "forwarded": copying.sha256(scripts / name),
            "source": str(scripts / name),
        })
        pending.append((target, replacement))
    if not pending:
        # Nothing to put back later: leave the migration folder untouched.
        return {"forwarded": [], "entries": record["entries"]}
    record["source"] = str(scripts)
    copying.write_json_private(_record_path(folder), record)
    for target, replacement in pending:
        try:
            _replace(target, replacement)
        except OSError as error:
            raise ForwardingError(
                "forwarding-write-failed", f"{target}: {type(error).__name__}: {error}", record,
            ) from error
    return {"forwarded": [entry["name"] for entry in record["entries"]
                          if entry["status"] == "forwarded"],
            "entries": record["entries"], "record": str(_record_path(folder))}


def restore(folders: Iterable[Path]) -> list[dict[str, Any]]:
    """Put back each forwarded original still exactly as forwarded; never anything else."""
    results: list[dict[str, Any]] = []
    for folder in folders:
        record = read_record(folder)
        if record is None:
            continue
        for entry in record.get("entries", ()):
            if entry.get("status") != "forwarded":
                continue
            target = Path(str(entry["path"]))
            result = {"name": entry["name"], "path": str(target), "record": str(folder)}
            try:
                results.append({**result, "status": _restore_entry(target, entry)})
            except (OSError, KeyError, TypeError) as error:
                results.append({**result, "status": "error",
                                "error": f"{type(error).__name__}: {error}"})
    return results


def _restore_entry(target: Path, entry: dict[str, Any]) -> str:
    try:
        current: str | None = copying.sha256(target)
    except FileNotFoundError:
        return "absent"
    if entry.get("removeOnRestore"):
        if current != entry["forwarded"]:
            return "changed-since-forwarded"
        target.unlink(missing_ok=True)
        return "removed"
    if current == entry["original"]:
        return "original"
    if current != entry["forwarded"]:
        return "changed-since-forwarded"
    backup = Path(str(entry["backup"]))
    original = backup.read_bytes()
    if hashlib.sha256(original).hexdigest() != entry["original"]:
        return "backup-changed"
    _replace(target, original)
    if os.name != "nt" and isinstance(entry.get("mode"), int):
        target.chmod(entry["mode"] & 0o777)
    return "restored"


def problems(home: Path) -> list[dict[str, Any]]:
    """Verification after an apply: no legacy resolver may still ignore the move."""
    return [
        {"reason": "legacy-entry-not-forwarded", "path": entry["path"]}
        for entry in report(home)
        if entry["present"] and not entry.get("followAware", False)
    ]


# Installed CLI front doors and the marker that shows each honors a held
# resolver (it exits 75 instead of provisioning or falling back to a PATH
# python that would write the outgoing roots while the copy runs). The .cmd
# front door runs the .ps1 beside it.
FRONT_DOORS = (("agent-worktrees", b"AW_FENCED"), ("agent-worktrees.ps1", b"AwFenced"))
# Every installed variant the copy window could run must honor the fence too. A
# legacy profile has no .sh door, so one left by an app-footprint activation runs
# that footprint's slot directly; the .cmd must hand off to the .ps1 beside it.
_INSTALLED_DOORS = FRONT_DOORS + (
    ("agent-worktrees.sh", b"AW_FENCED"), ("agent-worktrees.cmd", b"%~dp0agent-worktrees.ps1"),
)
# A rollback also puts the recorded .cmd back: the app footprint's .cmd runs its
# slot directly, while the legacy one runs the fence-aware .ps1 beside it.
_PUBLISHED = {**{name: marker for name, marker in FRONT_DOORS}, "agent-worktrees.cmd": b""}
# Every launcher an app-footprint activation writes; one the apply did not
# record has no fence-aware legacy counterpart and is moved aside instead.
_ACTIVATED = ("agent-worktrees", "agent-worktrees.sh", "agent-worktrees.ps1", "agent-worktrees.cmd")
FRONT_DOOR_RECORD = "front-doors.json"


def _launchers(home: Path, migration_id: str) -> Path:
    return states.migration_dir(home, migration_id) / "launchers"


def _bin_sibling(home: Path, link: str) -> str | None:
    """The ``~/.local/bin`` name a launcher symlink targets, if it stays in that directory."""
    directory = services.bin_dir(home)
    target = Path(link) if Path(link).is_absolute() else directory / link
    same = os.path.normcase(os.path.abspath(target.parent)) == os.path.normcase(
        os.path.abspath(directory))
    return target.name.casefold() if same else None


def _recorded_front_doors(home: Path, applied_id: str) -> list[tuple[dict[str, Any], bytes]] | None:
    """The applied migration's recorded AW front doors, with the bytes each runs.

    ``None`` when the apply recorded no launcher snapshot covering
    agent-worktrees (activation then never replaced its doors, so the installed
    ones stay authoritative); an empty list when the covering snapshot found no
    AW front doors. A door symlinked to a recorded
    sibling (``agent-worktrees -> agent-worktrees.sh``) runs that sibling's
    recorded bytes, since activation replaced the installed one; the sibling
    comes first so it is published before the link that needs it.
    """
    snapshot = _launchers(home, applied_id)
    record = services.read_snapshot(snapshot)
    if record is None:
        return None
    if "agent-worktrees" not in {str(name).casefold() for name in record.get("commands", [])}:
        return None
    rows = {str(row["name"]).casefold(): row for row in record["files"]}
    needed: dict[str, dict[str, Any]] = {}

    def content(row: dict[str, Any], hops: int = 0) -> bytes:
        if "link" not in row:
            return services._blob(snapshot, row)
        sibling = _bin_sibling(home, str(row["link"]))
        if sibling is not None and sibling in rows and hops < len(rows):
            needed[sibling] = rows[sibling]
            return content(rows[sibling], hops + 1)
        # Any other link points into the legacy bin, which the migration never moves.
        return (services.bin_dir(home) / str(row["link"])).read_bytes()

    doors = [(row, content(row)) for name, row in rows.items() if name in _PUBLISHED]
    siblings = [(row, content(row)) for name, row in needed.items() if name not in _PUBLISHED]
    return siblings + doors


def front_door_refusals(home: Path, applied_id: str | None = None) -> list[dict[str, Any]]:
    """Read-only: refuse while a front door the copy window runs would not honor the fence.

    A rollback (``applied_id``) first publishes that apply's recorded legacy doors
    (the installed ones are the app footprint's, which never consult a resolver),
    so those recorded doors are what it checks.
    """
    stale: list[str] = []
    snapshot = False
    if applied_id is not None:
        try:
            doors = _recorded_front_doors(home, applied_id)
            snapshot = doors is not None
            for row, data in doors or ():
                name = str(row["name"])
                if _PUBLISHED.get(name.casefold(), b"") not in data:
                    stale.append(str(services.bin_dir(home) / name))
        except (OSError, ValueError, KeyError) as error:
            stale = [f"{_launchers(home, applied_id)}: {type(error).__name__}: {error}"]
            snapshot = True
    # With a snapshot covering agent-worktrees, even one that found no doors,
    # every installed variant is replaced or moved aside before the fence.
    for name, marker in [] if snapshot else _INSTALLED_DOORS:
        path = home / ".local" / "bin" / name
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            continue
        except OSError:
            data = b""
        if marker not in data:
            stale.append(str(path))
    if not stale:
        return []
    return [{
        "step": "plan", "reason": "front-door-not-fence-aware", "paths": stale,
        "advice": "update agent-worktrees so its installed front doors honor the "
        "migration's write fence, remove a stray agent-worktrees.sh it does not "
        "install, then plan again",
    }]


def publish_front_doors(home: Path, migration_id: str, applied_id: str) -> dict[str, Any]:
    """Before a rollback's fence: put the applied migration's recorded AW front doors back.

    The app footprint's front doors run its runtime directly and never wait at
    the fence, so a CLI call during the copy back could write state the copy
    has already passed. The legacy doors call the forwarded legacy resolvers,
    which wait at the fence and otherwise run the selected footprint. The
    replaced doors are kept in the rollback's folder; its switch installs the
    same legacy launchers anyway, and a rollback that ends with the app
    footprint still selected puts them back (``restore_front_doors``). A
    launcher activation wrote that the apply never recorded (such as
    ``agent-worktrees.sh``) has no fence-aware counterpart, so it is moved
    aside with the same backup.
    """
    folder = states.migration_dir(home, migration_id)
    entries: list[dict[str, Any]] = []
    pending: list[tuple[Path, bytes, dict[str, Any]]] = []
    removed: list[Path] = []

    def keep(name: str) -> dict[str, Any]:
        target = services.bin_dir(home) / name
        entry: dict[str, Any] = {"name": name, "path": str(target)}
        if target.is_symlink():
            entry["link"] = os.readlink(target)
        else:
            try:
                previous = target.read_bytes()
            except FileNotFoundError:
                return entry
            backup = folder / "front-doors" / name
            copying.write_private(backup, previous)
            entry.update(previous=hashlib.sha256(previous).hexdigest(), backup=str(backup),
                         mode=stat.S_IMODE(target.stat().st_mode))
        entry["present"] = True
        return entry

    doors = _recorded_front_doors(home, applied_id)
    if doors is None:
        return {"published": [], "removed": []}
    for row, data in doors:
        if _PUBLISHED.get(str(row["name"]).casefold(), b"") not in data:
            raise ForwardingError("front-door-not-fence-aware", str(row["name"]))
    recorded = {str(row["name"]).casefold() for row, _data in doors}
    for row, data in doors:
        target = services.bin_dir(home) / str(row["name"])
        entry = keep(str(row["name"]))
        entries.append(entry)
        previous = None if "backup" not in entry else Path(entry["backup"]).read_bytes()
        if "link" in row:
            if not (target.is_symlink() and os.readlink(target) == str(row["link"])):
                pending.append((target, b"", row))
        elif previous != data or target.is_symlink():
            pending.append((target, data, row))
    for name in _ACTIVATED:
        target = services.bin_dir(home) / name
        if name.casefold() in recorded or not (target.is_symlink() or target.exists()):
            continue
        entries.append({**keep(name), "removed": True})
        removed.append(target)
    if not entries:
        return {"published": [], "removed": []}
    # Journaled before anything is replaced.
    record = {"schema": SCHEMA, "version": 1, "source": applied_id, "entries": entries}
    copying.write_json_private(folder / FRONT_DOOR_RECORD, record)
    for target, data, row in pending:
        target.parent.mkdir(parents=True, exist_ok=True)
        if "link" in row:
            staged = target.with_name(f".{target.name}.{os.getpid()}.link")
            staged.unlink(missing_ok=True)
            os.symlink(str(row["link"]), staged)
            os.replace(staged, target)
            continue
        if target.is_symlink():
            target.unlink()
        _replace(target, data)
        if os.name != "nt" and "mode" in row:
            os.chmod(target, int(row["mode"]))
    for target in removed:
        target.unlink()
    return {
        "published": [str(target.name) for target, _, _ in pending],
        "removed": [target.name for target in removed],
    }


def restore_front_doors(home: Path, migration_id: str) -> dict[str, Any] | None:
    """A rollback that ends with the app footprint selected puts its doors back.

    ``publish_front_doors`` replaced or moved aside the app footprint's own doors;
    left alone, a stop before the switch would leave the selected footprint
    reachable only through the legacy doors, or through none when the applied
    snapshot recorded no AW doors at all. ``None`` when nothing was published.
    """
    record_path = states.migration_dir(home, migration_id) / FRONT_DOOR_RECORD
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    restored: list[str] = []
    for entry in record["entries"]:
        target = Path(str(entry["path"]))
        if "link" in entry:
            if not (target.is_symlink() and os.readlink(target) == str(entry["link"])):
                staged = target.with_name(f".{target.name}.{os.getpid()}.link")
                staged.unlink(missing_ok=True)
                os.symlink(str(entry["link"]), staged)
                os.replace(staged, target)
                restored.append(target.name)
        elif "backup" in entry:
            data = Path(str(entry["backup"])).read_bytes()
            if target.is_symlink() or not target.is_file() or target.read_bytes() != data:
                if target.is_symlink():
                    target.unlink()
                target.parent.mkdir(parents=True, exist_ok=True)
                _replace(target, data)
                if os.name != "nt" and "mode" in entry:
                    os.chmod(target, int(entry["mode"]))
                restored.append(target.name)
        elif target.is_symlink() or target.exists():
            # Absent before the rollback: only the legacy door published here.
            target.unlink()
            restored.append(target.name)
    return {"restored": restored}


def report_unforward(result: dict[str, Any], folders: list[Path]) -> None:
    """Restore forwarded resolvers; a failure is reported and never undoes the outcome."""
    try:
        result["unforward"] = restore(folders)
    except Exception as error:  # noqa: BLE001 - sessions keep the follow-aware resolver
        result["unforwardError"] = f"{type(error).__name__}: {error}"


def report_restored_doors(result: dict[str, Any], home: Path, migration_id: str) -> None:
    """``restore_front_doors`` before services resume; a failure is reported, never raised."""
    try:
        doors = restore_front_doors(home, migration_id)
        if doors is not None:
            result["frontDoors"] = doors
    except Exception as error:  # noqa: BLE001 - resume and release still follow
        result["frontDoorsError"] = f"{type(error).__name__}: {error}"
