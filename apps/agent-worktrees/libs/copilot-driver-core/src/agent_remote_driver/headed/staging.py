"""Retain the core's extension assets inside the caller's original launch scope."""

from __future__ import annotations

import hashlib
from importlib.resources import files
import json
import os
from pathlib import Path
import stat
import sys
import time

from agent_procutil._daemon_instance_owner import mkdir_private, private_temp_dir

CONNECTOR_ENV = "COPILOT_DRIVER_NATIVE_CONNECTOR"
CONNECTOR_CONTRACT = "driver-native-v1"
GLOBAL_CONNECTOR_CONTRACT = "driver-global-v1"

# Windows AV/indexer scanners can briefly hold a handle on newly written .mjs
# files inside the staging directory, causing directory os.replace() to fail
# with ERROR_ACCESS_DENIED (5), ERROR_SHARING_VIOLATION (32), or
# ERROR_LOCK_VIOLATION (33).
_WINDOWS_RENAME_RETRY_WINERRORS: frozenset[int] = frozenset({5, 32, 33})
_WINDOWS_RENAME_RETRY_DELAYS: tuple[float, ...] = (0.02, 0.05, 0.1, 0.2, 0.3, 0.5)


def _is_retryable_windows_rename_error(error: OSError) -> bool:
    if sys.platform != "win32":
        return False
    winerror = getattr(error, "winerror", None)
    if winerror is not None:
        return winerror in _WINDOWS_RENAME_RETRY_WINERRORS
    return isinstance(error, PermissionError)


def _is_ordinary_dir(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return (
        stat.S_ISDIR(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and not (getattr(info, "st_file_attributes", 0) & 0x400)
    )


def connector_selection(
    env: dict[str, str], *, session_id: str, cwd: str,
) -> dict[str, object] | None:
    """Validate an explicit receiving selection before staging or native birth."""
    raw = env.get(CONNECTOR_ENV)
    if raw is None:
        return None
    try:
        selected = json.loads(raw)
        if (
            not isinstance(selected, dict) or set(selected) != {
                "contract", "version", "sessionId", "cwd", "scopeId", "attempt",
                "bridgePluginRoot", "driverPluginRoot",
            }
            or selected["contract"] not in (CONNECTOR_CONTRACT, GLOBAL_CONNECTOR_CONTRACT)
            or type(selected["version"]) is not int or selected["version"] != 1
            or selected["sessionId"] != session_id or selected["cwd"] != cwd
            or selected["sessionId"] != env.get("AGENT_BRIDGE_NATIVE_SESSION_ID")
            or selected["scopeId"] != env.get("AGENT_BRIDGE_SCOPE_ID")
            or not selected["scopeId"]
            or selected["attempt"] != env.get("AGENT_BRIDGE_PORTABLE_ATTEMPT")
            or not selected["attempt"]
            or selected["bridgePluginRoot"] != env.get("AGENT_BRIDGE_RECEIVING_PLUGIN_ROOT")
            or selected["driverPluginRoot"] != env.get("AGENT_BRIDGE_REMOTE_DRIVER_ROOT")
            or any(
                not isinstance(selected[key], str) or "\0" in selected[key]
                or not Path(selected[key]).is_absolute()
                for key in ("bridgePluginRoot", "driverPluginRoot")
            )
        ):
            raise ValueError("invalid native connector selection")
    except (ValueError, KeyError, TypeError) as error:
        raise ValueError("Native connector differs from its explicit receiving launch") from error
    return selected


def selected_connector_roots(
    selected: dict[str, object], argv: list[str], *, value_options: set[str],
) -> list[str]:
    """Validate original support roots and omit their independent SDK bootstraps."""
    expected = {
        "agent-bridge": Path(str(selected["bridgePluginRoot"])).resolve(strict=True),
        "agent-remote-driver": Path(str(selected["driverPluginRoot"])).resolve(strict=True),
    }
    found: dict[str, Path] = {}
    seen: set[Path] = set()
    support_arguments: set[int] = set()
    index = 1
    while index < len(argv):
        start = index
        argument = argv[index]
        if argument == "--":
            break
        name, separator, value = argument.partition("=")
        if not separator and name in value_options | {"-C", "--resume"}:
            index += 1
            if index >= len(argv):
                raise ValueError("Missing selected native argument")
            value = argv[index]
        if name == "--plugin-dir":
            path = Path(value)
            if not path.is_absolute():
                raise ValueError("Selected native plugin directories must be absolute")
            path = path.resolve(strict=True)
            if path in seen:
                raise ValueError("Duplicate selected native plugin directory")
            seen.add(path)
            manifest = path / "plugin.json"
            if not manifest.is_file():
                manifest = path / ".github" / "plugin" / "plugin.json"
            metadata = json.loads(manifest.read_text(encoding="utf-8"))
            if not isinstance(metadata, dict) or not isinstance(metadata.get("name"), str):
                raise ValueError("Selected native plugin identity is unavailable")
            plugin_name = metadata["name"]
            if plugin_name in expected:
                if plugin_name in found or path != expected[plugin_name]:
                    raise ValueError("Selected native plugin root changed or duplicated")
                found[plugin_name] = path
                support_arguments.update(range(start, index + 1))
            elif plugin_name == "copilot-driver-headed":
                raise ValueError("The native connector must be staged by its original Host")
        index += 1
    if found != expected:
        raise ValueError("Selected native plugin roots are missing from the original command")
    if selected.get("contract") == GLOBAL_CONNECTOR_CONTRACT:
        try:
            support = json.loads((
                expected["agent-remote-driver"] / "extensions" / "agent-remote-driver" / "native-connector.json"
            ).read_text(encoding="utf-8"))
            if (
                not isinstance(support, dict) or support.get("schema") != "copilot-driver.native-connectors"
                or type(support.get("version")) is not int or support["version"] != 1
                or not isinstance(support.get("contracts"), list)
                or GLOBAL_CONNECTOR_CONTRACT not in support["contracts"]
            ):
                raise ValueError("unsupported global connector")
        except (OSError, ValueError, TypeError) as error:
            raise ValueError("Selected global Driver does not support driver-global-v1") from error
    return [argument for index, argument in enumerate(argv) if index not in support_arguments]


def stage_extension(attempt_directory: Path, *, native_connector: bool = False) -> Path:
    source = files("agent_remote_driver.headed")
    assets = {
        "plugin.json": json.dumps({
            "name": "copilot-driver-headed", "version": "1.0.0",
            "description": "Launch-bound connection to the existing Copilot Driver Host",
        }, sort_keys=True).encode(),
        **{
            "extensions/copilot-driver-headed/" + name: source.joinpath(name).read_bytes()
            for name in ("extension.mjs", "connection.mjs", "acp-adapter.mjs", "host-client.mjs")
        },
        "extensions/copilot-driver-headed/sdk-compat.mjs": files(
            "agent_remote_driver.bridge_extension"
        ).joinpath("sdk-compat.mjs").read_bytes(),
    }
    if native_connector:
        from ..bridge_extension import extension_sources

        prefix = "extensions/copilot-driver-headed/"
        assets[prefix + "extension.mjs"] = source.joinpath("connector-extension.mjs").read_bytes()
        assets.update({prefix + "core/" + name: body for name, body in extension_sources()})
    digest = hashlib.sha256()
    for name, content in sorted(assets.items()):
        digest.update(name.encode() + b"\0" + content + b"\0")
    mkdir_private(attempt_directory, parents=True, exist_ok=True)
    destination = attempt_directory / ("headed-extension-" + digest.hexdigest()[:16])

    def verify() -> None:
        if not _is_ordinary_dir(destination):
            raise ValueError("Retained headed extension assets changed")
        for name, content in assets.items():
            path = destination / name
            current = destination
            for part in Path(name).parts[:-1]:
                current = current / part
                if not _is_ordinary_dir(current):
                    raise ValueError("Retained headed extension assets changed")
            try:
                info = path.lstat()
                if (
                    path.is_symlink()
                    or (getattr(info, "st_file_attributes", 0) & 0x400)
                    or path.read_bytes() != content
                ):
                    raise ValueError("Retained headed extension assets changed")
            except OSError as error:
                raise ValueError("Retained headed extension assets changed") from error

    if destination.exists() or destination.is_symlink():
        verify()
        return destination
    with private_temp_dir(attempt_directory, prefix=".headed-stage-") as temporary:
        staged = temporary / "plugin"
        for name, content in assets.items():
            target = staged / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        for delay in (*_WINDOWS_RENAME_RETRY_DELAYS, None):
            try:
                os.replace(staged, destination)
                break
            except OSError as error:
                if _is_ordinary_dir(destination):
                    verify()
                    break
                if delay is None or not _is_retryable_windows_rename_error(error):
                    raise
                time.sleep(delay)
    return destination
