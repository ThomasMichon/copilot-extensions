"""Transfer exact migration-held classic Dispatch boot registrations, never live starts."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from agent_procutil.owned_process import OwnedCleanupError, run_caller_owned

from . import footprint_migration_registration_backends as backends
from . import footprint_migration_registrations as registrations
from . import footprint_migration_services as services
from .footprint_posix_autostart import _PROPERTIES, _manager_rows, _selected_unit

_LEGACY_UNIT = re.compile(r"agent-dispatch-supervisor-([A-Za-z0-9_-]+)\.service")
_LIMIT = 64 * 1024
_MARKER = "# agent-dispatch Source named supervisor v1\n"
_APP = "agent-dispatch"


def _ordinary(path: Path, *, directory: bool = False) -> bool:
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    getuid = getattr(os, "getuid", None)
    return (
        getuid is not None and kind(info.st_mode) and info.st_uid == getuid()
        and path.resolve(strict=True) == path
    )


def _read(path: Path) -> bytes:
    if not _ordinary(path):
        raise ValueError("registration input is not an ordinary owned file")
    with path.open("rb") as stream:
        value = stream.read(_LIMIT + 1)
    if len(value) > _LIMIT:
        raise ValueError("registration input exceeds the read budget")
    return value


def _show(backend: backends.SystemdBackend, unit: str) -> dict[str, str]:
    code, text = backend.systemctl(
        ["show", "--all", *(f"--property={p}" for p in _PROPERTIES), "--", unit],
    )
    rows = _manager_rows(text)
    if set(rows) != {unit} or set(rows[unit]) != set(_PROPERTIES):
        raise ValueError("systemd did not return exact registration evidence")
    row = rows[unit]
    if code and row["LoadState"] != "not-found":
        raise ValueError("systemd registration observation failed")
    return row


def _canonical_hold(
    unit_dir: Path, legacy: Path, name: str, unit: str, entry: Mapping[str, Any],
    observed: backends.Registration | None,
) -> bool:
    command = entry.get("command")
    restore = entry.get("restore")
    if (
        observed is None or observed.command != command or observed.enabled or observed.running
        or not isinstance(command, str) or not isinstance(restore, dict)
        or restore.get("active") is not False
    ):
        return False
    links = restore.get("links")
    if not isinstance(links, list) or len(links) != 1 or not isinstance(links[0], dict):
        return False
    link, fragment = unit_dir / "default.target.wants" / unit, unit_dir / unit
    target = links[0].get("target")
    if (
        links[0].get("path") != str(link) or target not in (str(fragment), f"../{unit}")
        or os.path.lexists(link) or not _ordinary(fragment)
    ):
        return False
    profile = legacy / "supervisors" / f"{name}.env"
    expected = {
        f"ExecStart={legacy}/supervise-service.sh --systemd-unit {unit}",
        f"WorkingDirectory={legacy}", f"EnvironmentFile=-{profile}",
        f"Environment=AGENT_DISPATCH_INSTALL_DIR={legacy}",
        f"Environment=AGENT_DISPATCH_SUPERVISOR_ENV_FILE={profile}",
        "Environment=PYTHONUTF8=1",
    }
    fields = command.splitlines()
    paths = [line for line in fields if line.startswith("Environment=PATH=")]
    home = legacy.parent
    search = (
        f"Environment=PATH={home}/.local/bin:{home}/.bun/bin:"
        "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    )
    if (
        len(fields) != len(expected) + 1 or len(paths) != 1 or set(fields) != expected | set(paths)
        or paths[0] != search
    ):
        return False
    content = _read(fragment).decode("utf-8")
    wanted = [
        "[Unit]",
        "Description=agent-dispatch -- embody spawn supervisor "
        "(labeled queued tasks -> host embody autopilots)",
        "After=network.target agent-dispatch.service",
        "StartLimitIntervalSec=120",
        "StartLimitBurst=5",
        "[Service]",
        "Type=simple",
        *fields,
    ]
    # _command omits the unit's non-launch fields; don't accept extra directives
    # or repeated sections just because the captured executable still matches.
    wanted.insert(wanted.index(f"WorkingDirectory={legacy}"), "Restart=on-failure")
    wanted.insert(wanted.index(f"WorkingDirectory={legacy}"), "RestartSec=10")
    wanted.extend(("[Install]", "WantedBy=default.target"))
    return wanted == [
        line.strip() for line in content.splitlines()
        if line.strip() and not line.lstrip().startswith(("#", ";"))
    ]


def _render(home: Path, root: Path, name: str) -> bytes:
    launcher = services.bin_dir(home) / _APP
    if not _ordinary(launcher):
        raise ValueError("selected Dispatch door is not an ordinary owned file")
    env = services.scrubbed_environment()
    env["AGENT_DISPATCH_INSTALL_DIR"] = str(root)
    output = run_caller_owned(
        [str(launcher), "__source-systemd-supervisor", "render", name], cwd=root, env=env,
        timeout=20, max_stdout_bytes=_LIMIT, max_stderr_bytes=4096, binary=True,
    )
    body = output.stdout
    if output.returncode or not isinstance(body, bytes) or not body.startswith(_MARKER.encode("ascii")):
        raise ValueError("selected Dispatch slot does not qualify the named boot entry")
    return body


def _same_link(path: Path, fragment: Path) -> bool:
    return path.is_symlink() and os.readlink(path) in (str(fragment), f"../{fragment.name}")


def _publish(
    backend: backends.SystemdBackend, name: str, body: bytes, initial: Mapping[str, str],
) -> str:
    if sys.platform != "linux":
        raise ValueError("named systemd registration requires Linux")
    directory = backend.unit_dir
    fragment = directory / name
    wants = directory / "default.target.wants"
    link = wants / name
    if initial["LoadState"] != "not-found" or os.path.lexists(fragment) or os.path.lexists(link):
        if (
            initial["LoadState"] == "loaded" and initial["FragmentPath"] == str(fragment)
            and initial["DropInPaths"] == "" and initial["NeedDaemonReload"] == "no"
            and initial["UnitFileState"] == "enabled" and _same_link(link, fragment)
            and _read(fragment) == body
        ):
            return "already-enabled"
        return "preserved-existing"
    if initial["DropInPaths"] or initial["FragmentPath"] or initial["UnitFileState"]:
        return "preserved-existing"
    if not _ordinary(directory, directory=True):
        raise ValueError("unit publication directory is redirected or foreign-owned")
    wants.mkdir(mode=0o755, exist_ok=True)
    if not _ordinary(wants, directory=True):
        raise ValueError("unit publication directory is redirected or foreign-owned")
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".dispatch-supervisor-") as stream:
        stream.write(body)
        stream.flush()
        os.fchmod(stream.fileno(), 0o644)
        os.fsync(stream.fileno())
        os.link(stream.name, fragment)
        try:
            os.symlink(f"../{name}", link)
        except OSError:
            # A concurrent enable, edit, or replacement is not ours to undo.
            try:
                if (
                    not os.path.lexists(link)
                    and os.path.samestat(os.fstat(stream.fileno()), fragment.lstat())
                    and _read(fragment) == body
                ):
                    fragment.unlink()
            except FileNotFoundError:
                pass
            raise
    backend._call("daemon-reload")
    effective = _show(backend, name)
    if (
        effective["LoadState"] != "loaded" or effective["FragmentPath"] != str(fragment)
        or effective["DropInPaths"] or effective["UnitFileState"] != "enabled"
        or effective["NeedDaemonReload"] != "no" or not _same_link(link, fragment)
        or _read(fragment) != body
    ):
        raise ValueError("published registration did not match effective systemd state")
    return "enabled"


def reconcile(
    home: Path, *, backend: backends.SystemdBackend, migration_id: str,
) -> dict[str, list[Any]]:
    report: dict[str, list[Any]] = {"profiles": [], "errors": []}
    held = registrations.read_ledger(home)
    candidates = [
        (match[1], entry["name"], entry)
        for key, entry in held.items()
        if entry.get("kind") == backends.SYSTEMD_UNIT and entry.get("side") == registrations.LEGACY
        and entry.get("restoreOn") == registrations.LEGACY and entry.get("heldBy") == migration_id
        and entry.get("apps") == [_APP] and isinstance(entry.get("name"), str)
        and key == f"{backends.SYSTEMD_UNIT}:{entry['name']}"
        and (match := _LEGACY_UNIT.fullmatch(entry["name"]))
    ]
    if not candidates:
        return report
    observed = {unit.name: unit for unit in backend.scan()}
    old = services.install_root(home, _APP, registrations.LEGACY)
    root = services.install_root(home, _APP, registrations.NEW)
    for profile, legacy, entry in sorted(candidates):
        result = {"profile": profile, "status": "unsupported-legacy"}
        report["profiles"].append(result)
        try:
            legacy_state = _show(backend, legacy)
            if (
                legacy_state["LoadState"] != "loaded" or legacy_state["DropInPaths"]
                or legacy_state["FragmentPath"] != str(backend.unit_dir / legacy)
                or legacy_state["NeedDaemonReload"] != "no"
                or legacy_state["UnitFileState"] != "disabled"
                or not _canonical_hold(
                    backend.unit_dir, old, profile, legacy, entry, observed.get(legacy),
                )
            ):
                continue
            selected = _selected_unit("agent-dispatch-supervisor", root).removesuffix(".service")
            target = f"{selected}-{profile}.service"
            new_state = _show(backend, target)
            if (
                new_state["LoadState"] not in ("loaded", "not-found") or new_state["DropInPaths"]
                or new_state["UnitFileState"] not in ("", "enabled")
            ):
                result["status"] = "preserved-existing"
                continue
            fragment = backend.unit_dir / target
            if new_state["LoadState"] == "loaded" and (
                new_state["FragmentPath"] != str(fragment) or not _ordinary(fragment)
                or not _read(fragment).startswith(_MARKER.encode("ascii"))
            ):
                result["status"] = "preserved-existing"
                continue
            config = Path("supervisors") / f"{profile}.env"
            if _read(root / config) != _read(old / config):
                raise ValueError("the selected profile differs from its held legacy profile")
            result["status"] = _publish(backend, target, _render(home, root, profile), new_state)
        except OwnedCleanupError:
            raise
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            result["status"] = "unqualified"
            report["errors"].append(f"{legacy}: {type(error).__name__}: {error}")
    return report
