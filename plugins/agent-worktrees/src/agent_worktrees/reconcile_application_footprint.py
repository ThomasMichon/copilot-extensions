"""Application-footprint selector and runtime-root helpers for reconcile."""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .installation_probe import strict_json_object

# Protected connectivity carriers: migration deliberately leaves them on legacy.
SSH_CARRIERS = frozenset({"agent-ssh", "agent-ssh-service"})

_SLOT_RE = re.compile(r"[0-9][A-Za-z0-9._+-]*")
_HEX40_OR_64 = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_APP_JSON_LIMIT = 4 * 1024 * 1024
_META_LIMIT = 64 * 1024


def _is_reparse(info: Any) -> bool:
    return bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def _read_ordinary_file(path: Path, *, limit: int) -> bytes | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or _is_reparse(info) or info.st_nlink != 1:
        raise ValueError(f"{path.name} must be an ordinary file")
    if info.st_size > limit:
        raise ValueError(f"{path.name} exceeds the metadata size limit")
    data = path.read_bytes()
    if len(data) > limit:
        raise ValueError(f"{path.name} exceeds the metadata size limit")
    return data


def _require_ordinary_dir(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(info.st_mode) or _is_reparse(info):
        raise ValueError(f"{path.name} must be an ordinary directory")
    return True


def _parse_json_object(raw: bytes, label: str) -> dict[str, Any]:
    value = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=strict_json_object)
    if not isinstance(value, dict):
        raise ValueError(f"{label} must contain an object")
    return value


def _validate_completion_marker(
    marker: dict[str, Any], slot: str, expected_hash: str | None,
) -> None:
    """Match ``versioned_runtime.validate_marker`` plus optional payload-hash binding."""
    allowed = {"version", "completed_at", "pid", "payload_hash"}
    required = {"version", "completed_at", "pid"}
    if not required.issubset(marker) or not set(marker).issubset(allowed):
        raise ValueError("The selected application completion marker is invalid")
    if not isinstance(marker["version"], str) or marker["version"] != slot:
        raise ValueError("The selected application completion marker names another slot")
    if not isinstance(marker["completed_at"], str) or not marker["completed_at"]:
        raise ValueError("The selected application completion marker timestamp is invalid")
    if (
        not isinstance(marker["pid"], int)
        or isinstance(marker["pid"], bool)
        or marker["pid"] < 0
    ):
        raise ValueError("The selected application completion marker pid is invalid")
    if "payload_hash" in marker and not isinstance(marker["payload_hash"], str):
        raise ValueError("The selected application completion marker payload_hash is invalid")
    if expected_hash is not None and marker.get("payload_hash") != expected_hash:
        raise ValueError("The selected application completion marker payload_hash differs")


def application_deployed_slot_manifest(plugin: str, root: Path) -> dict[str, Any] | None:
    """Build a canonical deployment manifest from an installed application-footprint slot.

    Returns ``None`` when ``root`` does not carry an application-footprint slot
    (no ``current-version`` or no ``versions/<slot>/application.json``), so
    legacy roots without ``deploy-manifest.json`` retain their existing
    fail-closed error. Raises ``ValueError`` when an application slot exists
    but is incomplete, malformed, indirect, or names another runtime.
    """
    raw_selected = _read_ordinary_file(root / "current-version", limit=4096)
    if raw_selected is None:
        return None
    slot = raw_selected.decode("utf-8-sig").strip()
    if not slot or not _SLOT_RE.fullmatch(slot) or slot.endswith("."):
        return None
    versions_dir = root / "versions"
    if not _require_ordinary_dir(versions_dir):
        return None
    slot_dir = versions_dir / slot
    if not _require_ordinary_dir(slot_dir):
        return None
    app_bytes = _read_ordinary_file(slot_dir / "application.json", limit=_APP_JSON_LIMIT)
    if app_bytes is None:
        return None
    complete_bytes = _read_ordinary_file(slot_dir / ".install-complete.json", limit=_META_LIMIT)
    if complete_bytes is None:
        raise ValueError("The selected application slot is incomplete")
    marker = _parse_json_object(complete_bytes, ".install-complete.json")
    venv_dir = slot_dir / ".venv"
    venv_bin = venv_dir / ("Scripts" if os.name == "nt" else "bin")
    interpreter = venv_bin / ("python.exe" if os.name == "nt" else "python")
    if (
        not _require_ordinary_dir(venv_dir)
        or not _require_ordinary_dir(venv_bin)
        or not interpreter.is_file()
    ):
        raise ValueError("The selected application slot interpreter is missing")
    app = _parse_json_object(app_bytes, "application.json")
    if app.get("name") != plugin:
        raise ValueError("The selected application declaration names another runtime")
    construction = app.get("construction")
    if not isinstance(construction, dict):
        raise ValueError("The selected application declaration has no construction metadata")
    payload_hash = construction.get("payload_hash")
    if not isinstance(payload_hash, str) or not _HEX64.fullmatch(payload_hash):
        raise ValueError("The selected application declaration payload_hash is invalid")
    _validate_completion_marker(marker, slot, payload_hash)
    runtime_version = construction.get("runtime_version")
    if (
        not isinstance(runtime_version, str)
        or not _SLOT_RE.fullmatch(runtime_version)
        or runtime_version.endswith(".")
    ):
        raise ValueError("The selected application declaration has no valid runtime version")
    if slot != runtime_version and not re.fullmatch(
        re.escape(runtime_version) + r"[+.]repair\.[0-9a-f]{32}", slot,
    ):
        raise ValueError("The selected application slot differs from its declaration")
    identity = construction.get("identity")
    embedded_source = identity.get("runtime_source") if isinstance(identity, dict) else None
    source_bytes = _read_ordinary_file(slot_dir / "runtime-source.json", limit=_META_LIMIT)
    if source_bytes is None:
        raise ValueError("The selected application slot has no runtime-source.json receipt")
    file_source = _parse_json_object(source_bytes, "runtime-source.json")
    if embedded_source is not None and embedded_source != file_source:
        raise ValueError("The selected application source receipt differs from its declaration")
    runtime_source = file_source
    package_version = runtime_source.get("package_version")
    source_commit = runtime_source.get("source_commit")
    assembly_hash = runtime_source.get("assembly_hash")
    if (
        runtime_source.get("schema") != "copilot-extensions.runtime-source"
        or type(runtime_source.get("version")) is not int
        or runtime_source["version"] != 1
        or runtime_source.get("plugin") != plugin
        or not isinstance(package_version, str)
        or not package_version
        or not isinstance(source_commit, str)
        or not _HEX40_OR_64.fullmatch(source_commit)
        or not isinstance(assembly_hash, str)
        or not _HEX64.fullmatch(assembly_hash)
    ):
        raise ValueError("The selected application runtime source receipt is invalid")
    separator = "." if "+" in package_version else "+"
    expected_source_version = (
        f"{package_version}{separator}source.{source_commit}.{assembly_hash[:16]}"
    )
    if runtime_source.get("runtime_version") != expected_source_version:
        raise ValueError("The selected application source receipt runtime_version is invalid")
    if (
        isinstance(identity, dict)
        and "runtime_version" in identity
        and identity["runtime_version"] != expected_source_version
    ):
        raise ValueError("The selected application identity runtime_version differs from receipt")
    if runtime_version != expected_source_version and not re.fullmatch(
        re.escape(expected_source_version) + r"\.profile\.[0-9a-f]{16}",
        runtime_version,
    ):
        raise ValueError(
            "The selected application runtime_version differs from its source receipt"
        )
    manifest: dict[str, Any] = {
        "service": plugin,
        "version": package_version,
        "runtime_slot": slot,
        "runtime_version": slot,
        "source": {
            "kind": "source",
            "plugin": plugin,
            "version": package_version,
            "commit": source_commit,
            "runtime_version": expected_source_version,
            "runtime_source": runtime_source,
        },
        "runtime_source": runtime_source,
    }
    if payload_hash is not None:
        manifest["payload_hash"] = payload_hash
    return manifest


def application_deployed_version(plugin: str, root: Path) -> str | None:
    """Return the package version from a valid application-footprint slot, or None."""
    try:
        manifest = application_deployed_slot_manifest(plugin, root)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        return None
    if manifest is None:
        return None
    version = manifest.get("version")
    return str(version) if isinstance(version, str) and version else None


def install_footprint(home: Path) -> str:
    """Return the active install-footprint selector (``"legacy"`` or ``"new"``).

    Matches ``worktree_manager.application_footprints.install_footprint``: only a
    missing selector defaults to ``"legacy"``; non-ordinary paths, read errors,
    and values other than ``"new"`` or ``"legacy"`` (with optional newline)
    raise ``ValueError`` / ``OSError``.
    """
    selector = home / ".copilot-extensions" / "install-footprint"
    try:
        parent_info = selector.parent.lstat()
        if not stat.S_ISDIR(parent_info.st_mode) or _is_reparse(parent_info):
            raise ValueError(
                f"invalid install footprint selector: {selector.parent} must be an ordinary directory"
            )
        file_info = selector.lstat()
        if not stat.S_ISREG(file_info.st_mode) or _is_reparse(file_info):
            raise ValueError(
                f"invalid install footprint selector: {selector} must be an ordinary file"
            )
        with selector.open("rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError(f"install footprint selector must be a regular file: {selector}")
            raw = stream.read(9)
    except FileNotFoundError:
        return "legacy"
    if raw in (b"new", b"new\n", b"new\r\n"):
        return "new"
    if raw in (b"legacy", b"legacy\n", b"legacy\r\n"):
        return "legacy"
    raise ValueError(
        f"Unrecognized install-footprint selector value in {selector}: {raw!r}"
    )


def is_application_footprint_managed(name: str, home: Path | None = None) -> bool:
    """Return True when ``name`` is managed under ``~/.copilot-extensions/apps``."""
    if name in SSH_CARRIERS:
        return False
    return install_footprint(home or Path.home()) == "new"


def application_runtime_dir(name: str, home: Path) -> Path:
    """Application-footprint runtime root for a plugin (``~/.copilot-extensions/apps/<name>``)."""
    return home / ".copilot-extensions" / "apps" / name


def application_footprint_runtime_diagnostic(
    name: str,
    runtime_env: Mapping[str, str],
    home: Path | None = None,
) -> dict[str, Any] | None:
    """Return a skip diagnostic when selector=new owns ``name`` under apps/."""
    if "COPILOT_EXTENSIONS_CONTEXT" in runtime_env:
        return None
    if not is_application_footprint_managed(name, home):
        return None
    return {
        "service": name,
        "phase": "runtime",
        "reason": "application-footprint-managed",
        "message": (
            f"{name} is managed under the application footprint; "
            "update it via worktree-manager update instead of legacy shell installers"
        ),
    }
