"""Content-addressed receiving export of the independent Host executable."""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
import zipfile
from importlib.metadata import distribution
from pathlib import Path

import agent_procutil
from agent_procutil._daemon_instance_owner import private_temp_dir

_MAIN = "agent_remote_driver.session_host.entry:main"
_LEGACY_MAIN = "agent_remote_driver.session_host.legacy_launcher:main"
_DRIVER_MODULES = (
    "__init__.py",
    "winjob.py",
    "windows_env.py",
    "native_arguments.py",
    "mux_creation.py",
    "mux_observation_types.py",
    "session_preferences.py",
    "preference_attestation.py",
    "preference_exec.py",
    "bridge_extension/__init__.py",
    "headed/__init__.py",
    "headed/backend.py",
    "headed/staging.py",
    "headed/launcher.py",
    "headed/survivor_wait.py",
    "headed/native_handoff.py",
    "headed/receipt.py",
    "headed/recovery.py",
    "headed/recovery_codec.py",
    "headed/extension.mjs",
    "headed/connection.mjs",
    "headed/connector-extension.mjs",
    "headed/acp-adapter.mjs",
    "headed/host-client.mjs",
    "session_host/__init__.py",
    "session_host/__main__.py",
    "session_host/entry.py",
    "session_host/boot_identity.py",
    "session_host/protocol.py",
    "session_host/client.py",
    "session_host/inspection.py",
    "session_host/host_auth.py",
    "session_host/host_peer.py",
    "session_host/host_shutdown.py",
    "session_host/support.py",
    "session_host/host.py",
    "session_host/osutil.py",
    "session_host/preference_spawn.py",
    "session_host/launcher.py",
    "session_host/host_state.py",
    "session_host/host_custody.py",
    "session_host/host_registration.py",
    "session_host/launch_v2.py",
    "session_host/launch_v2_host.py",
    "session_host/strict_json.py",
    "session_host/startup_admission.py",
    "session_host/legacy_launcher.py",
    "session_host/receiver_policy.py",
    "session_host/child_io.py",
)
_WEBSOCKET_MODULES = ("ws_transport.py", "ws_front.py", "ws_client.py")
_PROCUTIL_MODULES = (
    "__init__.py", "_async.py", "_caller_owned.py", "_darwin_caller_owned.py", "_job_scopes.py",
    "_suspended_handoff.py", "_native_types.py",
    "_daemon_instance_bootstrap.py", "_daemon_instance_bootstrap_identity.py",
    "_daemon_instance_child.py", "_daemon_instance_identity.py", "_daemon_instance_native.py",
    "_short_runtime_slot.py",
    "_daemon_instance_owner.py", "_daemon_instance_clock.py", "_daemon_instance_prune.py",
    "_daemon_instance_reconcile.py",
    "_daemon_instance_records.py", "_daemon_instance_io.py",
    "_daemon_instance_store.py", "_interpreter.py", "_linux_pidfd.py", "_output_relay.py",
    "_windows_caller_owned.py", "_windows_job_types.py", "_windows_low_integrity.py",
    "_windows_low_integrity_io.py", "_windows_owned_output.py", "python_cache.py",
    "python_cache_store.py", "python_cache_permissions.py", "python_cache_catalog.py",
    "daemon.py", "daemon_broker.py", "daemon_instances.py", "daemon_observation.py",
    "linux_daemon_scope.py", "log_rotation.py", "native_child.py",
    "owned_process.py", "cleanup_diagnostics.py", "owned_budget.py", "startup.py", "streaming.py",
)


def _pkg_root() -> Path:
    """The independently installed core package, never a caller checkout."""
    return Path(__file__).resolve().parents[1]


def _bundle_sources() -> tuple[tuple[str, Path], ...]:
    """Archive-relative paths and their source files for the host closure."""
    procutil_root = Path(agent_procutil.__file__).resolve().parent
    driver_root = _pkg_root()
    optional_helpers = ("_windows_owned_output.py", "_native_types.py")
    procutil_modules = tuple(
        name for name in _PROCUTIL_MODULES
        if name not in optional_helpers or (procutil_root / name).is_file()
    )
    for name in optional_helpers:
        if name not in procutil_modules and (procutil_root / name).is_file():
            procutil_modules += (name,)
    return tuple(
        (f"agent_remote_driver/{rel}", driver_root / rel)
        for rel in _DRIVER_MODULES
    ) + tuple(
        (f"agent_procutil/{name}", procutil_root / name) for name in procutil_modules
    )


def _policy_sources() -> tuple[tuple[str, bytes], ...]:
    import io
    import zipfile
    from repository_policy.receiving import build_receiving_policy_archive

    _reader, payload = build_receiving_policy_archive()
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        return tuple((name, archive.read(name)) for name in sorted(archive.namelist()))


def _legacy_sources() -> tuple[tuple[str, bytes], ...]:
    """Import-only compatibility for already supported receiving participants."""
    sources = [
        ("agent_bridge/__init__.py", b'"""Legacy Host import namespace."""\n'),
        ("agent_bridge/session_host/__init__.py",
         b"from agent_remote_driver.session_host import *\n"),
        ("agent_bridge/hosting_policy.py",
         (_pkg_root() / "session_host/receiver_policy.py").read_bytes()),
    ]
    for relative in (
        "winjob", "session_preferences", "preference_attestation", "preference_exec",
        "session_host/protocol", "session_host/host", "session_host/osutil",
        "session_host/preference_spawn", "session_host/receiver_policy", "session_host/launcher",
    ):
        package, _, module = relative.rpartition("/")
        selected = "legacy_launcher" if relative == "session_host/launcher" else module
        selected = selected or relative
        namespace = "agent_remote_driver" + ("." + package.replace("/", ".") if package else "")
        sources.append((
            "agent_bridge/" + relative + ".py",
            (
                "import sys\n"
                f"from {namespace} import {selected} as _implementation\n"
                "sys.modules[__name__] = _implementation\n"
            ).encode("utf-8"),
        ))
    return tuple(sources)


def _websocket_sources() -> tuple[tuple[str, bytes], ...]:
    wheel = distribution("websockets")
    files = tuple(
        entry for entry in sorted(wheel.files or ())
        if entry.parts[0] == "websockets" and entry.suffix == ".py"
    )
    licenses = tuple(
        entry for entry in sorted(wheel.files or ())
        if entry.parts[0].endswith(".dist-info") and entry.name in {"LICENSE", "LICENSE.txt"}
    )
    if not {"websockets/__init__.py", "websockets/asyncio/server.py"} <= set(map(str, files)) or not licenses:
        raise RuntimeError("Installed WebSocket distribution has no portable package or license")
    sources = []
    for entry in files + licenses:
        source = wheel.locate_file(entry)
        if not isinstance(source, Path):
            raise RuntimeError("WebSocket distribution must be installed as an ordinary wheel")
        sources.append((entry.as_posix(), source.read_bytes()))
    return tuple(sources) + tuple(
        (f"agent_remote_driver/session_host/{name}", (_pkg_root() / "session_host" / name).read_bytes())
        for name in _WEBSOCKET_MODULES
    )


def _sources(legacy: bool, websocket: bool = False) -> tuple[tuple[str, bytes], ...]:
    from agent_remote_driver.bridge_extension import extension_sources

    if legacy and websocket:
        raise ValueError("Legacy Session Host exports do not support WebSocket")
    module, function = (_LEGACY_MAIN if legacy else _MAIN).split(":")
    entrypoint = f"import sys\nfrom {module} import {function}\nsys.exit({function}())\n"
    return tuple(
        (relative, path.read_bytes()) for relative, path in _bundle_sources()
    ) + tuple(
        ("agent_remote_driver/bridge_extension/" + name, content)
        for name, content in extension_sources()
    ) + _policy_sources() + (_legacy_sources() if legacy else ()) + (
        _websocket_sources() if websocket else ()
    ) + (
        ("__main__.py", entrypoint.encode("utf-8")),
    )


def _source_hash(sources: tuple[tuple[str, bytes], ...], legacy: bool) -> str:
    """A stable sha256 over the source, independent of archive representation."""
    h = hashlib.sha256()
    for archive_rel, contents in sources:
        h.update(archive_rel.encode("utf-8"))
        h.update(b"\0")
        h.update(contents)
        h.update(b"\0")
    h.update((_LEGACY_MAIN if legacy else _MAIN).encode("utf-8"))
    return h.hexdigest()


def bundle_source_hash(*, legacy: bool = False, websocket: bool = False) -> str:
    return _source_hash(_sources(legacy, websocket), legacy)


def bundle_filename(
    source_hash: str | None = None, *, legacy: bool = False, websocket: bool = False,
) -> str:
    """The content-addressed bundle filename (the CS caches under this name)."""
    sha = source_hash or bundle_source_hash(legacy=legacy, websocket=websocket)
    return f"session-host-{sha[:16]}.pyz"


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def _regular_non_symlink(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return (
        stat.S_ISREG(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and not (getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
    )


def build_session_host_bundle(
    dest_dir: str | os.PathLike[str] | None = None,
    *, legacy: bool = False, websocket: bool = False,
) -> tuple[Path, str]:
    """Build (or reuse) the host-side Session Host zipapp.

    Returns ``(path, source_hash)``. The file is named by the source hash and
    reused if already present, so repeated calls (every connect) are cheap and a
    reconnect can skip re-shipping when the CS already has this hash.
    """
    sources = _sources(legacy, websocket)
    sha = _source_hash(sources, legacy)
    dest = (
        Path(dest_dir) if dest_dir
        else Path(tempfile.gettempdir()) / "agent-remote-driver-bundles"
    )
    dest.mkdir(parents=True, exist_ok=True)
    out = dest / bundle_filename(sha)
    if _regular_non_symlink(out):
        expected_members = dict(sources)
        try:
            with zipfile.ZipFile(out, "r") as existing:
                names = existing.namelist()
                if (
                    len(names) == len(expected_members)
                    and set(names) == set(expected_members)
                    and all(existing.read(name) == expected_members[name] for name in names)
                ):
                    return out, sha
        except (OSError, zipfile.BadZipFile, KeyError):
            pass

    with private_temp_dir(dest, prefix="agent-driver-bundle-") as td:
        tmp_out = td / "bundle.pyz"
        with tmp_out.open("wb") as stream:
            stream.write(b"#!/usr/bin/env python3\n")
            with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for archive_rel, contents in sorted(sources):
                    entry = zipfile.ZipInfo(archive_rel)
                    entry.create_system = 3
                    entry.compress_type = zipfile.ZIP_DEFLATED
                    entry.external_attr = (stat.S_IFREG | 0o600) << 16
                    archive.writestr(entry, contents)
        tmp_out.chmod(0o700)
        os.replace(tmp_out, out)
    return out, sha
