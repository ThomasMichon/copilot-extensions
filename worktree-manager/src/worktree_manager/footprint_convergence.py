"""Read-only evidence for converging an already migrated profile."""

from __future__ import annotations

import argparse
import ast
from collections.abc import Callable
import hashlib
from itertools import dropwhile
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import stat
import subprocess
import sys
from typing import Any, cast

from agent_procutil import _short_runtime_slot
from plugin_resolve import resolve_promoted_marketplace_override
from plugin_resolve.conventions import LOCAL_MARKETPLACE_SOURCE_KINDS, REMOTE_MARKETPLACE_SOURCE_KINDS, SETTINGS_RELS
from plugin_resolve.settings import RepoPluginSettings, local_marketplace_path

from . import footprint_follow as follow
from . import footprint_migration_processes as processes
from . import main_marketplace
from . import promoted_footprint as promoted
from .footprint_migration_state import (
    APPLICATIONS, SHARED_ROOTS, migration_dir, reconciled_digest, suite_root, supported_journal,
)
from .harness_state import copilot_home
from .self_install import _runtime_scripts

MARKETPLACE = "copilot-extensions"
SCHEMA = "copilot-extensions.footprint-convergence"
_APP = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_SLOT = re.compile(r"[0-9][A-Za-z0-9._+-]{0,127}")
_SHA = re.compile(r"[0-9a-f]{40}")
_FRONTDOORS = ("", ".sh", ".cmd", ".ps1")
_MAX_ENTRIES = 4096
_MAX_APPS = 64
_MAX_FRONTDOOR_BYTES = 65536
_MIGRATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}")
_PROJECT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_LATE_PAIR_LIMIT = 128
_LATE_FILE_BYTES = 128 * 1024
_LATE_JOURNAL_BYTES = 4 * 1024 * 1024


def _read_file(path: Path, limit: int) -> bytes | None:
    promoted._ordinary(path)
    try:
        before = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
        raise ValueError("not a bounded ordinary file")
    # O_NONBLOCK also avoids waiting on a FIFO substituted after the stat.
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
            raise ValueError("file changed while opening")
        data = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
        if (
            len(data) > limit or after.st_mtime_ns != before.st_mtime_ns
            or after.st_size != before.st_size or not os.path.samestat(after, path.lstat())
        ):
            raise ValueError("file changed while reading")
    return data


def _directories(root: Path, pattern: re.Pattern[str]) -> tuple[list[Path], bool]:
    found: list[Path] = []
    complete = True
    try:
        promoted._ordinary(root)
        with os.scandir(root) as entries:
            for index, entry in enumerate(entries):
                if index == _MAX_ENTRIES:
                    return sorted(found), False
                if pattern.fullmatch(entry.name) and not entry.name.endswith("."):
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400:
                        found.append(Path(entry.path))
                    else:
                        complete = False
    except FileNotFoundError:
        return sorted(found), not found and not os.path.lexists(root)
    except (OSError, ValueError):
        return sorted(found), False
    return sorted(found), complete


def _selector(path: Path, pattern: re.Pattern[str]) -> dict[str, Any]:
    try:
        data = _read_file(path, 256)
        if data is None:
            return {"path": str(path), "state": "absent"}
        value = data.decode("utf-8-sig").rstrip("\r\n")
        if pattern.fullmatch(value) and not value.endswith("."):
            return {"path": str(path), "state": "observed", "value": value}
    except (OSError, ValueError):
        pass
    return {"path": str(path), "state": "unknown"}


def _source(root: Path) -> dict[str, Any]:
    try:
        selected = resolve_promoted_marketplace_override(root=root)
        if selected is None:
            return {"state": "not-configured"}
        directory = selected.footprint_root
        is_mirror = directory == root / main_marketplace.MAIN_MARKETPLACE_DIR_NAME
        state = "observed"
        commit: str | None = selected.source_commit
        kind = "local-promotion" if (directory / promoted.LOCAL_MANIFEST_NAME).is_file() else "promoted-checkout"
        revision_role = "source-commit" if kind == "local-promotion" else "pipeline-dev-head"
        details: dict[str, Any] = {}
        if is_mirror:
            kind = "main-mirror"
            revision_role = "mirror-commit"
            receipt = root / main_marketplace.MAIN_MARKETPLACE_STATE_NAME
            promoted._ordinary(receipt)
            data = main_marketplace._read_state(receipt) or {}
            sha = data.get("commit")
            tree = data.get("tree")
            if (
                not isinstance(sha, str) or not _SHA.fullmatch(sha)
                or not isinstance(tree, str) or not _SHA.fullmatch(tree)
                or data.get("dev_head") != selected.source_commit
                or data.get("path") != str(directory)
            ):
                state, commit = "unknown", None
            else:
                commit = sha
                details["tree"] = tree
            details["state_file"] = str(receipt)
        return {
            "state": state,
            "footprint": str(directory),
            "marketplace": str(selected.marketplace_dir),
            "kind": kind,
            "commit": commit,
            "revision_role": revision_role,
            **details,
        }
    except (OSError, ValueError, TimeoutError, subprocess.SubprocessError):
        return {"state": "unknown", "reason": "promoted-source-unavailable"}


def _registration(
    files: list[tuple[Path, Path, bool]], market: str | None,
) -> dict[str, Any]:
    result: dict[str, Any] = {"state": "not-declared"}
    unknown: list[str] = []
    for path, base, user_global in files:
        try:
            data = _read_file(path, promoted.MAX_METADATA_BYTES)
            if data is None:
                continue
            raw: bytes | str = data
            if user_global:
                # Copilot allows a leading comment header, not general JSONC.
                raw = "".join(dropwhile(
                    lambda line: not line.strip() or line.lstrip().startswith("//"),
                    data.decode("utf-8-sig").splitlines(keepends=True),
                ))
            document = json.loads(raw, object_pairs_hook=promoted._unique_object_pairs)
            if not isinstance(document, dict):
                raise ValueError("not an object")
            registrations = document.get("extraKnownMarketplaces", {})
            if not isinstance(registrations, dict):
                raise ValueError("invalid registrations")
            if MARKETPLACE not in registrations:
                continue
            definition = registrations[MARKETPLACE]
            source = definition.get("source") if isinstance(definition, dict) else None
            kind = source.get("source") if isinstance(source, dict) else None
            if isinstance(kind, str) and kind in LOCAL_MARKETPLACE_SOURCE_KINDS:
                location = local_marketplace_path(
                    MARKETPLACE, RepoPluginSettings(marketplaces={MARKETPLACE: definition}),
                    repo_dir=base,
                )
                if location is None:
                    raise ValueError("invalid local registration")
                promoted._ordinary(location)
                state = "matches-promoted" if market and location == Path(market) else "other-local"
                result = {"state": state, "file": str(path), "target": str(location)}
            elif isinstance(kind, str) and kind in REMOTE_MARKETPLACE_SOURCE_KINDS:
                result = {"state": "remote-registration", "file": str(path), "kind": kind}
            else:
                raise ValueError("unsupported marketplace source")
        except (OSError, ValueError):
            unknown.append(str(path))
    if unknown:
        return {"state": "unknown", "unreadable_files": unknown, "observed": result}
    return result


def _frontdoor(path: Path, expected: bytes | None, app: Path, cache: Path) -> dict[str, Any]:
    result = {"path": str(path)}
    try:
        value = _read_file(path, _MAX_FRONTDOOR_BYTES)
        if value is None:
            return {**result, "state": "absent"}
        body = value.decode("utf-8-sig").replace("\\", "/").casefold()
        if (
            str(cache).replace("\\", "/").casefold() + "/" in body
            or "/installed-plugins/" + MARKETPLACE + "/" in body
        ):
            return {
                **result, "state": "legacy-cache-reference", "reference": str(cache),
                "proposed_app_root": str(app), "owner": "application-installer",
            }
        if expected is not None and value == expected:
            return {**result, "state": "matches-application-frontdoor", "target": str(app)}
        return {**result, "state": "unknown", "reason": "unattributed-content"}
    except (OSError, ValueError):
        return {**result, "state": "unknown", "reason": "frontdoor-unreadable"}


def _launcher_renderer(name: str = "global_binstubs") -> Callable[..., Any] | None:
    # Load code from the running Manager's own resources, not the diagnosed slot.
    packaged = _runtime_scripts() / "runtime-input-provider/libs/installer-engine/runtime_application_binstubs.py"
    repo = Path(__file__).resolve().parents[3]
    source = repo / "libs/installer-engine/runtime_application_binstubs.py"
    path = packaged if packaged.is_file() else source if (repo / ".git").exists() else None
    if path is not None:
        try:
            promoted._ordinary(path)
            return cast(Callable[..., Any], runpy.run_path(str(path))[name])
        except (OSError, ValueError, ImportError, SyntaxError, KeyError):
            return None
    return None


def _short_frontdoor_selector(slot: Path) -> str | None:
    source = _short_runtime_slot.__file__
    if source is None:
        return None
    reader = _read_file(Path(source), _MAX_FRONTDOOR_BYTES)
    retained = _read_file(slot / ".runtime-bootstrap/_short_runtime_slot.py", _MAX_FRONTDOOR_BYTES)
    if reader is None or retained != reader:
        return None
    return reader.decode("utf-8")


def _short_bootstrap(slot: Path, app: Path) -> Path | None:
    path = slot / ".venv/pyvenv.cfg"
    if not _owned_publication_file(path):
        return None
    data = _read_file(path, 4096)
    if data is None:
        return None
    fields: dict[str, str] = {}
    for line in data.decode("utf-8").splitlines():
        key, separator, value = line.partition("=")
        key = key.strip().lower()
        if key in {"home", "version_info", "version", "executable"}:
            if not separator or key in fields:
                return None
            fields[key] = value.strip()
    version = re.fullmatch(r"(3\.[0-9]+)\.[0-9]+", fields.get("version_info", fields.get("version", "")))
    home = Path(fields.get("home", ""))
    if version is None or not home.is_absolute() or ".." in home.parts:
        return None
    home = home.resolve(strict=True)
    # The slot interpreter may be a copy. Its environment records the base
    # Python independently of the global launcher under inspection.
    bootstrap = (home / f"python{version[1]}").resolve(strict=True)
    if (
        bootstrap.parent != home or bootstrap.is_relative_to(app) or not bootstrap.is_file()
        or not os.access(bootstrap, os.X_OK)
    ):
        return None
    if "executable" in fields:
        recorded = Path(fields["executable"])
        if not recorded.is_absolute() or ".." in recorded.parts or recorded.resolve(strict=True) != bootstrap:
            return None
    return bootstrap


def _owned_publication_file(path: Path, *, executable: bool = False) -> bool:
    getuid = getattr(os, "getuid", None)
    info = path.lstat()
    return (
        getuid is not None and stat.S_ISREG(info.st_mode)
        and info.st_uid == getuid() and not info.st_mode & 0o022
        and (not executable or os.access(path, os.X_OK))
    )


def _vault_slot_complete(slot: Path, version: str) -> bool:
    marker = slot / ".install-complete.json"
    if (
        not _owned_publication_file(slot / "agent-vault.sh", executable=True)
        or not _owned_publication_file(slot / ".venv/bin/python", executable=True)
        or not _owned_publication_file(marker) or marker.lstat().st_nlink != 1
    ):
        return False
    required = "_complete_at" if _short_runtime_slot.is_short_runtime_name(slot.name) else "is_complete"
    try:
        prerequisites = {
            "versioned_runtime": {required},
            "versioned_runtime_leases": {"construction_lease", "normalize_version"},
            "versioned_runtime_construction": {"native_path", "read_completion"},
        }
        for module, functions in prerequisites.items():
            helper = slot / ".runtime-bootstrap" / f"{module}.py"
            if not _owned_publication_file(helper):
                return False
            script = _read_file(helper, 1 << 20)
            if not script or not functions <= {
                node.name for node in ast.parse(script).body if isinstance(node, ast.FunctionDef)
            }:
                return False
    except (SyntaxError, RecursionError):
        return False
    payload = _read_file(marker, 65536)
    if payload is None:
        return False
    data = json.loads(payload, object_pairs_hook=promoted._unique_object_pairs)
    return (
        isinstance(data, dict)
        and {"version", "completed_at", "pid"} <= data.keys() <= {"version", "completed_at", "pid", "payload_hash"}
        and data["version"] == version and isinstance(data["completed_at"], str)
        and type(data["pid"]) is int and data["pid"] >= 0
        and ("payload_hash" not in data or isinstance(data["payload_hash"], str))
    )


def _vault_bootstrap(home: Path) -> Path | None:
    root = suite_root(home) / "apps/agent-vault"
    try:
        current = _selector(root / "current-version", _SLOT)
        if current["state"] != "observed":
            return None
        version = current["value"]
        versions = root / "versions"
        slot = _short_runtime_slot.find_short_runtime_slot(versions, version) or versions / version
        if not _vault_slot_complete(slot, version):
            return None
        entry = root / "vault-foreground-boot.py"
        renderer = _launcher_renderer("vault_foreground_boot")
        pin = _launcher_renderer("read_vault_boot_pin")
        reader_file = _short_runtime_slot.__file__
        if (renderer is None or pin is None or reader_file is None or not _owned_publication_file(entry)
                or _short_bootstrap(slot, root) is None):
            return None
        reader = _read_file(Path(reader_file), _MAX_FRONTDOOR_BYTES)
        content = _read_file(entry, _MAX_FRONTDOOR_BYTES)
        if reader is None or content is None:
            return None
        rendered = renderer(reader.decode("utf-8"))
        if isinstance(rendered, str):
            bootstrap = pin(root, content.decode("utf-8"), rendered)
            if isinstance(bootstrap, Path):
                return bootstrap
    except (OSError, ValueError):
        pass
    return None


def _expected_frontdoors(
    app: Path, current: dict[str, Any], renderer: Callable[..., dict[str, str]] | None,
    global_bin: Path | None = None,
) -> tuple[set[str], dict[str, bytes]]:
    commands: set[str] = {app.name}
    if current["state"] != "observed":
        return commands, {}
    try:
        versions = app / "versions"
        version = current["value"]
        use_short = sys.platform == "linux" and app.name in ("agent-bridge", "agent-vault")
        short = _short_runtime_slot.find_short_runtime_slot(versions, version) if use_short else None
        slot = short if short is not None else versions / version
        data = _read_file(slot / "application.json", promoted.MAX_METADATA_BYTES)
        if data is None:
            return commands, {}
        record = json.loads(data, object_pairs_hook=promoted._unique_object_pairs)
        if not isinstance(record, dict) or record.get("name") != app.name:
            return commands, {}
        declared = record.get("commands")
        environment = record.get("root_environment")
        default = record.get("default_directory")
        if (
            not isinstance(declared, list) or not 1 <= len(declared) <= 64
            or any(not isinstance(cmd, str) or not _APP.fullmatch(cmd) for cmd in declared)
            or len(set(declared)) != len(declared)
        ):
            return commands, {}
        commands.update(declared)
        if renderer is None or not isinstance(environment, str) or not isinstance(default, str):
            return commands, {}
        reader = _short_frontdoor_selector(short) if short is not None else None
        bootstrap = _short_bootstrap(short, app) if short is not None else None
        if short is not None and (reader is None or bootstrap is None or global_bin is None):
            return commands, {}
        rendered: dict[str, bytes] = {}
        for command in declared:
            if reader is None:
                publication = renderer(command, environment, default, root=app)
            else:
                assert global_bin is not None and bootstrap is not None
                helper = f"{command}-select-slot.py"
                try:
                    publication = renderer(
                        command, environment, default, root=app, short_selector=(bootstrap, reader),
                    )
                    companion = global_bin / helper
                    if (
                        not _owned_publication_file(companion)
                        or _read_file(companion, _MAX_FRONTDOOR_BYTES) != publication[helper].encode("utf-8")
                        or not _owned_publication_file(slot / f"{command}.sh", executable=True)
                    ):
                        continue
                except (KeyError, OSError, ValueError):
                    continue
            rendered.update((filename, content.encode("utf-8")) for filename, content in publication.items())
        return commands, rendered
    except (OSError, ValueError):
        return commands, {}


def _applications(home: Path, root: Path, cache: Path) -> tuple[list[dict[str, Any]], bool]:
    installed, complete = _directories(root / "apps", _APP)
    # Include these frontdoors even when a legacy-only install has no apps entry.
    expected = {"agent-bridge", "agent-dispatch"}
    other = sorted(path.name for path in installed if path.name not in expected)
    if len(other) > _MAX_APPS - len(expected):
        complete = False
    names = expected.union(other[:_MAX_APPS - len(expected)])
    global_bin = home / ".local" / "bin"
    renderer = _launcher_renderer()
    rows = []
    for name in sorted(names):
        app = root / "apps" / name
        found, slots_complete = _directories(app / "versions", _SLOT)
        current = _selector(app / "current-version", _SLOT)
        commands, rendered = _expected_frontdoors(app, current, renderer, global_bin)
        aliases = {global_bin / (command + suffix) for command in commands for suffix in _FRONTDOORS}
        selected = {command: shutil.which(command) for command in sorted(commands)}
        aliases.update(Path(path).absolute() for path in selected.values() if path)
        rollback = _selector(app / "last-known-good", _SLOT)
        rows.append({
            "application": name,
            "root": str(app),
            "path_lookups": selected,
            "global_frontdoors": [
                _frontdoor(alias, rendered.get(alias.name), app, cache) for alias in sorted(aliases)
            ],
            "current": current,
            "rollback": rollback,
            "slots": [str(path) for path in found],
            "slots_complete": slots_complete,
        })
    return rows, complete


def _live_references(
    roots: list[Path], applications: list[dict[str, Any]], enumerate_processes: processes.Enumerator,
) -> dict[str, Any]:
    try:
        observed = enumerate_processes()
    except (OSError, subprocess.SubprocessError):
        return {"state": "unknown", "reason": "process-census-unavailable"}
    patterns = [(str(path), processes._root_pattern(path)) for path in roots]
    matches = [
        {"pid": proc.pid, "started": proc.started, "root": root}
        for proc in observed if proc.pid != os.getpid()
        for root, pattern in patterns
        if processes._under(proc.exe, (pattern,)) or processes._under(proc.cmdline, (pattern,))
    ]
    slots = {
        row["application"]: {processes._normalize(Path(slot).name): slot for slot in row["slots"]}
        for row in applications
    }
    discovery_complete = {row["application"]: row["slots_complete"] for row in applications}
    versions = {row["application"]: Path(row["root"]) / "versions" for row in applications}
    slot_patterns = {
        name: re.compile(
            re.escape(processes._normalize(str(root)))
            + r"/([0-9][A-Za-z0-9._+-]{0,127})(?=$|[/\"'\s;,:=])"
        ) for name, root in versions.items()
    }
    slot_references = []
    for proc in observed:
        if proc.pid == os.getpid():
            continue
        image, command = (processes._normalize(value or "") for value in (proc.exe, proc.cmdline))
        for name, pattern in slot_patterns.items():
            matches_for_app = set(pattern.findall(image)) | set(pattern.findall(command))
            known = slots[name]
            for matched in sorted(matches_for_app):
                slot_references.append({
                    "pid": proc.pid, "started": proc.started,
                    "slot": known.get(matched, str(versions[name] / matched)),
                    "directory_state": (
                        "observed" if matched in known
                        else "not-observed" if discovery_complete[name] else "unknown"
                    ),
                })
    return {
        "state": "observed" if matches or slot_references else "none-observed",
        "scope": "visible-process-images-and-command-lines",
        "processes_missing_identity": sum(
            proc.started is None or proc.exe is None or proc.cmdline is None for proc in observed
        ),
        "legacy_references": matches,
        "application_slot_references": slot_references,
        "proves_unused": False,
    }


def _late_pair_paths(
    home: Path, entry: dict[str, Any], projects: set[tuple[str, str, str]],
) -> tuple[Path, Path, Path] | None:
    fields = [entry.get(key) for key in ("source", "target", "sourceRoot", "targetRoot")]
    if not all(isinstance(value, str) for value in fields):
        return None
    source, target, old_root, new_root = cast(list[str], fields)
    legacy, new, old_base, new_base = map(Path, (source, target, old_root, new_root))
    suite = suite_root(home)
    if entry.get("rootKind") == "project":
        name = entry.get("app")
        if not isinstance(name, str) or not _PROJECT_NAME.fullmatch(name) or name.endswith("."):
            return None
        if (
            old_base.parent != home or new_base != suite / "repos" / name
            or (name, old_root, new_root) not in projects
        ):
            return None
    elif old_base != home / ".agent-worktrees" or new_base != suite / "apps" / "agent-worktrees":
        return None
    if not legacy.is_relative_to(old_base):
        return None
    rel = legacy.relative_to(old_base)
    if ".." in rel.parts or new != new_base / rel:
        return None
    return legacy, new, rel


def _late_record_paths(
    home: Path, entry: dict[str, Any], projects: set[tuple[str, str, str]],
) -> tuple[Path, Path] | None:
    pair = _late_pair_paths(home, entry, projects)
    if pair is None:
        return None
    legacy, new, rel = pair
    tracking = len(rel.parts) == 2 and rel.parts[0] == "worktrees" and rel.suffix == ".yaml"
    attempt = (
        rel.parts[:1] == ("launch-attempts",) or rel.parts[:2] == ("worktrees", "launch-attempts")
    ) and rel.suffix == ".json"
    if not (tracking or attempt) or entry.get("kind") != "file":
        return None
    return legacy, new


class LateWriteEvidenceError(ValueError):
    """A stable refusal reason for incompatible selected migration evidence."""


def _late_origin(home: Path) -> tuple[str, dict[str, Any], list[Any]]:
    try:
        raw = _read_file(follow.folder(home) / "selected.json", _LATE_JOURNAL_BYTES)
        if raw is None:
            raise LateWriteEvidenceError("selection-record-missing")
        selected = json.loads(raw)
        if not isinstance(selected, dict):
            raise LateWriteEvidenceError("selection-record-incompatible")
        migration_id, roots = selected.get("migrationId"), selected.get("roots")
        if (
            selected.get("schema") != follow.SCHEMA or selected.get("version") != 1
            or selected.get("direction") != "legacy-to-new" or not isinstance(roots, list)
            or not isinstance(migration_id, str) or not _MIGRATION_ID.fullmatch(migration_id)
        ):
            raise LateWriteEvidenceError("selection-record-incompatible")
        raw = _read_file(migration_dir(home, migration_id) / "journal.json", _LATE_JOURNAL_BYTES)
        if raw is None:
            raise LateWriteEvidenceError("journal-missing")
        journal = json.loads(raw)
        if not isinstance(journal, dict):
            raise LateWriteEvidenceError("journal-incompatible")
        entries = journal.get("entries")
        if (
            not supported_journal(journal)
            or journal.get("migrationId") != migration_id or journal.get("direction") != "legacy-to-new"
            or journal.get("state") not in ("switched", "applied")
            or not isinstance(entries, list)
        ):
            raise LateWriteEvidenceError("journal-incompatible")
    except LateWriteEvidenceError:
        raise
    except (OSError, ValueError) as error:
        raise LateWriteEvidenceError("journal-evidence-unreadable") from error
    return migration_id, journal, roots


def _late_projects(roots: list[Any]) -> set[tuple[str, str, str]]:
    projects = set()
    for root in roots:
        if not isinstance(root, dict) or root.get("kind") != "project":
            continue
        name, legacy_root, new_root = (root.get(key) for key in ("app", "legacy", "new"))
        if isinstance(name, str) and isinstance(legacy_root, str) and isinstance(new_root, str):
            projects.add((name, legacy_root, new_root))
    return projects


def _late_legacy_writes(home: Path) -> dict[str, Any]:
    result: dict[str, Any] = {"scope": "recorded-worktree-files", "state": "unavailable"}
    try:
        migration_id, journal, roots = _late_origin(home)
    except LateWriteEvidenceError as error:
        return {**result, "reason": str(error)}
    entries = journal["entries"]
    projects = _late_projects(roots)
    inspected, unobserved, truncated = 0, 0, False
    findings: list[dict[str, str]] = []
    for row in entries:
        if not isinstance(row, dict):
            continue
        pair = _late_record_paths(home, row, projects)
        if pair is None:
            continue
        if inspected + unobserved >= _LATE_PAIR_LIMIT:
            truncated = True
            break
        legacy, new = pair
        before, after = row.get("sha256Before"), row.get("sha256After")
        if (
            not isinstance(before, str) or not _DIGEST.fullmatch(before)
            or not isinstance(after, str) or not _DIGEST.fullmatch(after)
        ):
            unobserved += 1
            continue
        if reconciled := reconciled_digest(journal, legacy, new):
            before = after = reconciled
        try:
            legacy_data = _read_file(legacy, _LATE_FILE_BYTES)
            if legacy_data is None or (legacy_hash := hashlib.sha256(legacy_data).hexdigest()) == before:
                inspected += 1
                continue
            new_data = _read_file(new, _LATE_FILE_BYTES)
        except (OSError, ValueError):
            unobserved += 1
            continue
        inspected += 1
        new_hash = hashlib.sha256(new_data).hexdigest() if new_data is not None else None
        if new_hash == legacy_hash:
            continue
        status = "target-missing" if new_hash is None else "legacy-only" if new_hash == after else "both-changed"
        findings.append({"legacy": str(legacy), "new": str(new), "state": status})
    return {**result, "state": "partial" if truncated or unobserved else "observed",
            "migration_id": migration_id, "inspected": inspected, "unobserved": unobserved,
            "truncated": truncated, "findings": findings}


def plan(
    home: Path, copilot: Path, checkout: Path | None, *,
    enumerate_processes: processes.Enumerator = processes.enumerate_processes,
    plan_retirement: bool = False,
    inspect_late_writes: bool = False,
    inspect_posix_autostart: bool = False,
    inspect_windows_autostart: bool = False,
) -> dict[str, Any]:
    root = suite_root(home)
    cache = copilot / "installed-plugins" / MARKETPLACE
    source = _source(root)
    user_files = [(copilot / filename, copilot, True) for filename in ("settings.json", "settings.local.json")]
    project_files = [] if checkout is None else [(checkout.joinpath(*rel), checkout, False) for rel in SETTINGS_RELS]
    applications, apps_complete = _applications(home, root, cache)
    legacy, legacy_complete = _directories(root, re.compile(r"agent-[a-z0-9][a-z0-9-]{0,55}"))
    legacy_names = set(APPLICATIONS).union(row["application"] for row in applications)
    legacy_homes = sorted({home / ("." + SHARED_ROOTS.get(name, name)) for name in legacy_names})
    try:
        if checkout is not None:
            promoted._ordinary(checkout)
            if not checkout.is_dir():
                raise ValueError("checkout is unavailable")
        checkout_marketplace = _registration(user_files + project_files, source.get("marketplace"))
    except (OSError, ValueError):
        checkout_marketplace = {"state": "unknown", "reason": "checkout-unavailable"}
    selector = _selector(root / "install-footprint", re.compile(r"new|legacy"))
    process_observations = _live_references([cache, *legacy, *legacy_homes], applications, enumerate_processes)
    retirement: dict[str, Any] = {"state": "report-only", "owner": "native-installation-and-runtime-gc"}
    if plan_retirement:
        from .footprint_retirement_plan import reference_reader, slot_review

        retirement["slot_review"] = slot_review(
            applications, process_observations, new_footprint=selector.get("value") == "new",
            inventory_complete=apps_complete, read_references=reference_reader(),
        )
    autostart = {}
    if inspect_posix_autostart:
        from . import footprint_posix_autostart

        if sys.platform != "linux" or selector.get("value") != "new":
            autostart = {"state": "unavailable", "reason": "requires-linux-new-footprint"}
        else:
            qualified = frozenset(
                (Path(door["path"]), Path(app["root"]))
                for app in applications
                for door in app["global_frontdoors"]
                if door["state"] == "matches-application-frontdoor" and door.get("target") == app["root"]
            )
            autostart = footprint_posix_autostart.inspect(
                home, read_unit=_read_file, qualified_frontdoors=qualified, vault_bootstrap=_vault_bootstrap(home),
            )
    windows_autostart = {}
    if inspect_windows_autostart:
        from . import footprint_windows_autostart

        if sys.platform != "win32":
            windows_autostart = {"state": "unavailable", "reason": "requires-windows-new-footprint"}
        else:
            windows_autostart = footprint_windows_autostart.inspect(home)
    return {
        "schema": SCHEMA,
        "version": 1,
        "mode": "read-only",
        "checkout": str(checkout) if checkout is not None else None,
        "selector": selector,
        "promoted_source": source,
        "user_marketplace": _registration(user_files, source.get("marketplace")),
        "checkout_marketplace": checkout_marketplace,
        "marketplace_owner": "profile-settings-or-checkout-overlay-owner",
        "applications": applications,
        "applications_complete": apps_complete,
        "legacy_suite_directories": [str(path) for path in legacy],
        "legacy_directories_complete": legacy_complete,
        "process_observations": process_observations,
        "retirement": retirement,
        **({"posix_autostart": autostart} if inspect_posix_autostart else {}),
        **({"windows_autostart": windows_autostart} if inspect_windows_autostart else {}),
        **({"late_legacy_writes": _late_legacy_writes(home) if selector.get("value") == "new" else
            {"state": "unavailable", "reason": "not-selected-new"}} if inspect_late_writes else {}),
    }


def add_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--checkout", type=Path, help="include plugin settings from this checkout")
    parser.add_argument("--json", action="store_true", help="emit the versioned report")
    parser.add_argument("--plan-retirement", action="store_true", help="list exact runtime slots for owner review")
    parser.add_argument("--inspect-late-writes", action="store_true", help="compare bounded, previously journaled worktree files")
    parser.add_argument("--inspect-posix-autostart", action="store_true", help="verify selected primary user-systemd registrations")
    parser.add_argument("--inspect-windows-autostart", action="store_true", help="verify selected Windows new-footprint logon registrations")


def render(args: argparse.Namespace) -> int:
    checkout = args.checkout
    if checkout is not None:
        checkout = checkout.absolute()
    report = plan(
        Path.home(), copilot_home(), checkout,
        plan_retirement=args.plan_retirement,
        inspect_late_writes=args.inspect_late_writes,
        inspect_posix_autostart=args.inspect_posix_autostart,
        inspect_windows_autostart=args.inspect_windows_autostart,
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print("Footprint convergence (read-only)")
        print("  Install selector:", report["selector"].get("value", report["selector"]["state"]))
        print("  Promoted source:", report["promoted_source"].get("footprint", report["promoted_source"]["state"]))
        print("  User marketplace:", report["user_marketplace"]["state"])
        if checkout is not None:
            print(f"  Effective settings at {checkout}: {report['checkout_marketplace']['state']}")
        for app in report["applications"]:
            suffix = "" if app["slots_complete"] else " (incomplete)"
            print(f"  {app['application']}: {len(app['slots'])} numbered slots{suffix}")
            for door in app["global_frontdoors"]:
                if door["state"] != "absent":
                    print(f"    {door['state']}: {door['path']}")
        for path in report["legacy_suite_directories"]:
            print(f"  Legacy directory (report-only): {path}")
        live = report["process_observations"]
        print(f"  Process references: {live['state']}; no retirement inferred")
        if args.inspect_late_writes:
            late = report["late_legacy_writes"]
            detail = late.get("reason", f"{len(late.get('findings', ()))} differences observed")
            print(f"  Journaled late legacy writes: {late['state']} ({detail})")
            for item in late.get("findings", ()):
                print(f"    {item['state']}: {item['legacy']}")
        if args.inspect_posix_autostart:
            autostart = report["posix_autostart"]
            print(f"  POSIX primary autostart: {autostart.get('reason', autostart['state'])}")
            for unit in autostart.get("units", ()):
                print(f"    {unit['unit']}: {unit['state']}; enablement {unit['unit_file_state']}; "
                      f"legacy {unit['legacy_unit_state']}")
        if args.inspect_windows_autostart:
            win_auto = report["windows_autostart"]
            print(f"  Windows new-footprint logon autostart: {win_auto.get('reason', win_auto['state'])}")
            for item in win_auto.get("applications", ()):
                legacy_states = ", ".join(
                    f"{leg['name']}={leg['state']}" for leg in item.get("legacy_registrations", ())
                ) or "none"
                print(
                    f"    {item['application']}: {item['relaunch_selection']}; "
                    f"slot {item['slot']['state']}; legacy {legacy_states}"
                )
        for item in live.get("legacy_references", ()):
            print(f"    PID {item['pid']}: {item['root']}")
        for item in live.get("application_slot_references", ()):
            print(f"    PID {item['pid']}: {item['slot']}")
        if args.plan_retirement:
            review = report["retirement"]["slot_review"]
            print("  Runtime retirement review (no removal authorized):")
            for reason in review["blockers"]:
                print(f"    {reason}")
            for app in review["applications"]:
                for reason in app["blockers"]:
                    print(f"    {app['root']}: {reason}")
                for slot in app["slots"]:
                    reasons = ", ".join(slot["observed_protection"])
                    detail = f" ({reasons})" if reasons else ""
                    print(f"    {slot['disposition']}: {slot['path']}{detail}")
    return 0
