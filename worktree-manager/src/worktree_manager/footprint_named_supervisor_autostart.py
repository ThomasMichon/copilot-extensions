"""Transfer exact migration-held classic Dispatch boot registrations, never live starts."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from agent_procutil.owned_process import OwnedCleanupError, run_caller_owned

from . import application_footprints
from . import footprint_migration_registration_backends as backends
from . import footprint_migration_registrations as registrations
from . import footprint_migration_services as services
from .footprint_named_supervisor_publication import Publication, journal_directory, journal_path
from .footprint_posix_autostart import _PROPERTIES, _manager_rows, _selected_unit

_LEGACY_UNIT = re.compile(r"agent-dispatch-supervisor-([A-Za-z0-9_-]+)\.service")
_LIMIT = 64 * 1024
_MARKER = "# agent-dispatch Source named supervisor v1\n"
_APP = "agent-dispatch"


class _AdmissionChanged(ValueError):
    pass


class _ProfileChanged(_AdmissionChanged):
    pass


class _LegacyChanged(_AdmissionChanged):
    pass


def _ordinary(path: Path, *, directory: bool = False) -> bool:
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    getuid = getattr(os, "getuid", None)
    return (
        getuid is not None and kind(info.st_mode) and info.st_uid == getuid()
        and path.resolve(strict=True) == path
    )


def _read(path: Path) -> bytes:
    if sys.platform != "linux":
        raise ValueError("named systemd registration requires Linux")
    before = path.lstat()
    if not _ordinary(path):
        raise ValueError("registration input is not an ordinary owned file")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(before, opened) or not stat.S_ISREG(opened.st_mode):
            raise ValueError("registration input changed during open")
        value = stream.read(_LIMIT + 1)
        after = os.fstat(stream.fileno())
    observed = path.lstat()
    if not os.path.samestat(before, observed) or any(
        (sample.st_size, sample.st_mtime_ns, sample.st_ctime_ns) != (
            before.st_size, before.st_mtime_ns, before.st_ctime_ns,
        )
        for sample in (after, observed)
    ):
        raise ValueError("registration input changed during read")
    if len(value) > _LIMIT:
        raise ValueError("registration input exceeds the read budget")
    return value


def _profile_witness(old: Path, root: Path, name: str, expected: str | None = None) -> str:
    config = Path("supervisors") / f"{name}.env"
    try:
        selected = _read(root / config)
        legacy = _read(old / config)
    except (OSError, ValueError) as error:
        raise _ProfileChanged("the selected and held legacy profiles could not be verified") from error
    digest = hashlib.sha256(selected).hexdigest()
    if selected != legacy or (expected is not None and digest != expected):
        raise _ProfileChanged("the selected profile differs from its held legacy profile snapshot")
    return digest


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
) -> bool:
    command = entry.get("command")
    restore = entry.get("restore")
    if (
        not isinstance(command, str) or not isinstance(restore, dict) or restore.get("active") is not False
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


def _require_legacy_hold(
    backend: backends.SystemdBackend, old: Path, profile: str, legacy: str,
    entry: Mapping[str, Any],
) -> None:
    fragment = backend.unit_dir / legacy
    try:
        state = _show(backend, legacy)
        if (
            state["LoadState"] == "loaded" and state["FragmentPath"] == str(fragment)
            and state["UnitFileState"] == "disabled" and state["NeedDaemonReload"] == "no"
            and not state["DropInPaths"]
            and backend._states([legacy])[legacy] in {"inactive", "failed"}
            and _canonical_hold(backend.unit_dir, old, profile, legacy, entry)
        ):
            return
    except OwnedCleanupError:
        raise
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        raise _LegacyChanged("the held legacy boot registration could not be verified") from error
    raise _LegacyChanged("the held legacy boot registration changed during publication")


def _render(home: Path, root: Path, name: str) -> bytes:
    launcher = services.bin_dir(home) / _APP
    if not _ordinary(launcher):
        raise ValueError("selected Dispatch door is not an ordinary owned file")
    env = services.scrubbed_environment()
    env["AGENT_DISPATCH_INSTALL_DIR"] = str(root)
    output = run_caller_owned(
        [str(launcher), "__source-systemd-supervisor", "render", "--", name], cwd=root, env=env,
        timeout=20, max_stdout_bytes=_LIMIT, max_stderr_bytes=4096, binary=True,
    )
    body = output.stdout
    if (output.returncode or not isinstance(body, bytes)
            or not body.startswith(_MARKER.encode("ascii"))):
        raise ValueError("selected Dispatch slot does not qualify the named boot entry")
    return body


def _same_link(path: Path, fragment: Path) -> bool:
    return path.is_symlink() and os.readlink(path) in (str(fragment), f"../{fragment.name}")


def _check_effective(
    backend: backends.SystemdBackend, fragment: Path, link: Path, body: bytes,
) -> None:
    backend._call("daemon-reload")
    effective = _show(backend, fragment.name)
    if (
        effective["LoadState"] != "loaded" or effective["FragmentPath"] != str(fragment)
        or effective["DropInPaths"] or effective["UnitFileState"] != "enabled"
        or effective["NeedDaemonReload"] != "no" or not _same_link(link, fragment)
        or _read(fragment) != body
    ):
        raise ValueError("published registration did not match effective systemd state")


def finalize_visible_before_registration_handoff(
    home: Path, backend: backends.SystemdBackend,
) -> None:
    """Commit a proven visible link before the generic ledger can unlink it."""
    directory = journal_directory(home)
    if not os.path.lexists(directory):
        return
    if not _ordinary(directory, directory=True):
        raise ValueError("redirected registration publication journal")
    pending = sorted(directory.iterdir())
    if not pending:
        return
    root = services.install_root(home, _APP, registrations.NEW)
    old = services.install_root(home, _APP, registrations.LEGACY)
    prefix = _selected_unit("agent-dispatch-supervisor", root).removesuffix(".service")
    selected = application_footprints.install_footprint(home)
    held = registrations.read_ledger(home)
    for path in pending:
        match = re.fullmatch(rf"{re.escape(prefix)}-([A-Za-z0-9_-]+)\.service\.json", path.name)
        if match is None:
            continue
        fragment = backend.unit_dir / path.name.removesuffix(".json")
        link = backend.unit_dir / "default.target.wants" / fragment.name
        if not os.path.lexists(link):
            continue  # No visible link for the native registration ledger to consume.
        hold_key = f"{backends.SYSTEMD_UNIT}:agent-dispatch-supervisor-{match[1]}.service"
        entry = held.get(hold_key)
        if entry is None or entry.get("side") != registrations.LEGACY:
            raise ValueError("visible pending registration lacks an exact legacy hold")
        captured: Mapping[str, Any] = entry
        body = _read(fragment)

        def validate(key: str = hold_key, snapshot: Mapping[str, Any] = captured) -> None:
            if (application_footprints.install_footprint(home) != selected
                    or registrations.read_ledger(home).get(key) != snapshot):
                raise ValueError("footprint or legacy hold changed before registration handoff")

        publication = Publication(home, fragment, link, body, entry, validate)
        if publication.rolling_back() or publication.profile_witness() is None:
            publication.rollback(lambda: backend._call("daemon-reload"))
        else:
            profile = match[1]

            def validate_profile(
                witness: str | None, name: str = profile, snapshot: Mapping[str, Any] = captured,
            ) -> None:
                _require_legacy_hold(
                    backend, old, name, f"agent-dispatch-supervisor-{name}.service", snapshot,
                )
                _profile_witness(old, root, name, witness)

            def check_effective(
                fragment: Path = fragment, link: Path = link, body: bytes = body,
            ) -> None:
                _check_effective(backend, fragment, link, body)

            try:
                publication.publish(
                    check_effective, visible_only=True, validate_profile=validate_profile,
                )
            except _AdmissionChanged:
                publication.rollback(lambda: backend._call("daemon-reload"))


def _publish(
    home: Path, backend: backends.SystemdBackend, name: str, body: bytes,
    initial: Mapping[str, str], entry: Mapping[str, Any], validate: Callable[[], None],
    *, profile_digest: str, validate_profile: Callable[[str | None], None],
) -> str:
    if sys.platform != "linux":
        raise ValueError("named systemd registration requires Linux")
    directory = backend.unit_dir
    fragment = directory / name
    wants = directory / "default.target.wants"
    link = wants / name
    publication = Publication(
        home, fragment, link, body, entry, validate, profile_digest=profile_digest,
    )

    if publication.rolling_back() or (publication.pending() and publication.profile_witness() is None):
        publication.rollback(lambda: backend._call("daemon-reload"))
        initial = _show(backend, name)
    pending = publication.pending()
    if not pending and (
        initial["LoadState"] != "not-found" or os.path.lexists(fragment) or os.path.lexists(link)
    ):
        if (
            initial["LoadState"] == "loaded" and initial["FragmentPath"] == str(fragment)
            and initial["DropInPaths"] == "" and initial["NeedDaemonReload"] == "no"
            and initial["UnitFileState"] == "enabled" and _same_link(link, fragment)
            and _read(fragment) == body
        ):
            return "already-enabled"
        return "preserved-existing"
    if initial["DropInPaths"] or initial["FragmentPath"] or initial["UnitFileState"]:
        if not pending:
            return "preserved-existing"
        if (initial["DropInPaths"] or initial["FragmentPath"] != str(fragment)
                or initial["UnitFileState"] not in ("enabled", "disabled")):
            raise ValueError("pending registration conflicts with effective systemd state")
    if not pending:
        validate_profile(profile_digest)
        publication.prepare()
    try:
        publication.publish(
            lambda: _check_effective(backend, fragment, link, body),
            validate_profile=validate_profile,
        )
    except (OSError, ValueError, backends.RegistrationError):
        publication.rollback(lambda: backend._call("daemon-reload"))
        raise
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
    old = services.install_root(home, _APP, registrations.LEGACY)
    root = services.install_root(home, _APP, registrations.NEW)
    for profile, legacy, entry in sorted(candidates):
        result = {"profile": profile, "status": "unsupported-legacy"}
        report["profiles"].append(result)
        try:
            selected = _selected_unit("agent-dispatch-supervisor", root).removesuffix(".service")
            target = f"{selected}-{profile}.service"
            pending = os.path.lexists(journal_path(home, target))
            fragment = backend.unit_dir / target

            def validate(
                legacy_name: str = legacy, snapshot: Mapping[str, Any] = entry,
            ) -> None:
                hold_key = f"{backends.SYSTEMD_UNIT}:{legacy_name}"
                if (
                    application_footprints.install_footprint(home) != registrations.NEW
                    or registrations.read_ledger(home).get(hold_key) != snapshot
                ):
                    raise ValueError("footprint or legacy hold changed during publication")

            recovery = Publication(
                home, fragment, backend.unit_dir / "default.target.wants" / target,
                None, entry, validate,
            )
            try:
                _require_legacy_hold(backend, old, profile, legacy, entry)
            except _LegacyChanged:
                if pending:
                    recovery.rollback(lambda: backend._call("daemon-reload"))
                    raise
                continue
            new_state = _show(backend, target)
            if not pending and new_state["UnitFileState"] == "disabled":
                result["status"] = "preserved-existing"
                continue
            if (
                new_state["LoadState"] not in ("loaded", "not-found") or new_state["DropInPaths"]
            ):
                if pending:
                    raise ValueError("pending registration conflicts with an operator unit")
                result["status"] = "preserved-existing"
                continue
            if new_state["LoadState"] == "loaded" and (
                new_state["FragmentPath"] != str(fragment) or not _ordinary(fragment)
                or not _read(fragment).startswith(_MARKER.encode("ascii"))
            ):
                if pending:
                    raise ValueError("pending registration fragment no longer qualifies")
                result["status"] = "preserved-existing"
                continue
            def validate_profile(
                witness: str | None, name: str = profile, legacy_name: str = legacy,
                captured: Mapping[str, Any] = entry,
            ) -> None:
                _require_legacy_hold(backend, old, name, legacy_name, captured)
                _profile_witness(old, root, name, witness)

            try:
                witness = recovery.profile_witness() if pending else None
                if pending and (witness is None or recovery.rolling_back()):
                    recovery.rollback(lambda: backend._call("daemon-reload"))
                    pending, witness = False, None
                    new_state = _show(backend, target)
                snapshot = _profile_witness(old, root, profile, witness)
                body = _render(home, root, profile)
                validate_profile(snapshot)
            except _AdmissionChanged:
                if pending:
                    recovery.rollback(lambda: backend._call("daemon-reload"))
                raise
            result["status"] = _publish(
                home, backend, target, body, new_state, entry, validate,
                profile_digest=snapshot, validate_profile=validate_profile,
            )
        except OwnedCleanupError:
            raise
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            result["status"] = "unqualified"
            report["errors"].append(f"{legacy}: {type(error).__name__}: {error}")
    return report
