"""Enroll the selected Linux application for future user-manager startup."""

from __future__ import annotations

import json
import os
import runpy
import stat
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_procutil._daemon_instance_identity import runtime_slot_paths
from agent_procutil.footprint import peer_root, read_install_footprint_selector
from agent_procutil.owned_process import run_caller_owned
from agent_procutil._short_runtime_slot import is_short_runtime_name
from configuration_context.footprint import application_root

from .install_paths import effective_config_dir, legacy_install_dir, systemd_unit_name
from .source_start import _usable_slot_python

_SYSTEMD_TIMEOUT = 30
_DISTRO_STOP_POLICY = Path("/usr/lib/systemd/user/service.d/10-timeout-abort.conf")
_UNIT_DEFINITION_FIELDS = (
    "LoadState", "UnitFileState", "FragmentPath", "DropInPaths", "WorkingDirectory",
)


def _literal_path(path: Path) -> str:
    value = str(path)
    if not path.is_absolute() or any(char in value for char in "\r\n\0"):
        raise ValueError("Invalid systemd path")
    return value.replace("%", "%%")


def render_unit(root: Path, launcher: Path) -> str:
    command = _literal_path(launcher).replace("\\", "\\\\").replace('"', '\\"')
    return (
        "[Unit]\nDescription=Agent Bridge (selected application)\n"
        "After=network.target\n\n[Service]\nType=simple\n"
        f'ExecStart="{command}" start\nWorkingDirectory={_literal_path(root)}/.\n'
        "UnsetEnvironment=AGENT_BRIDGE_INSTALL_DIR AGENT_BRIDGE_HOME AGENT_BRIDGE_CONFIG_DIR\n"
        "KillMode=process\nRestart=on-failure\nRestartSec=5\n\n"
        "[Install]\nWantedBy=default.target\n"
    )


def _owner_file(path: Path, *, owner: int | None = None) -> bytes:
    if sys.platform != "linux":
        raise ValueError("Boot enrollment requires Linux")
    expected_uid = os.getuid() if owner is None else owner
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode) or info.st_uid != expected_uid
            or info.st_mode & 0o022 or info.st_size > 1 << 20
        ):
            raise ValueError(f"Unverified owner file: {path.name}")
        return stream.read((1 << 20) + 1)


def _owned_executable(path: Path) -> bool:
    if sys.platform != "linux":
        return False
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return (
        stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
        and not info.st_mode & 0o022 and os.access(path, os.X_OK)
    )


def _selected_launcher(home: Path) -> tuple[Path, Path]:
    root = application_root("agent-bridge", origin=__file__)
    prefix = Path(sys.prefix)
    if (
        root is None or read_install_footprint_selector(home=home) != "new"
        or root.resolve() != peer_root(
            "agent-bridge", home=home, respect_env=False, strict=True,
        ).resolve()
        or effective_config_dir().resolve() != root.resolve()
    ):
        raise ValueError("Boot enrollment requires the selected profile application")
    root = root.resolve()
    slot = prefix.resolve().parent
    _check_path(slot)
    identity = runtime_slot_paths(prefix)
    if identity is None or Path(identity[1]) != slot or Path(identity[2]) != root:
        raise ValueError("Boot enrollment requires the selected runtime slot")
    generation = identity[0]
    if _owner_file(root / "current-version").decode("utf-8-sig").strip() != generation:
        raise ValueError("Boot enrollment requires a complete current generation")
    short = is_short_runtime_name(slot.name)
    python = slot / ".venv/bin/python"
    if short:
        retained = slot / ".runtime-bootstrap"
        _check_path(retained)
        owner = retained / "versioned_runtime.py"
        _owner_file(owner)
        complete = runpy.run_path(str(owner)).get("_complete_at")
        completed = callable(complete) and complete(slot, generation)
    else:
        completed = _usable_slot_python(root, generation) == python
    if not completed:
        raise ValueError("Boot enrollment requires a complete current generation")
    _check_path(python.parent)
    if not _owned_executable(python):
        raise ValueError("Boot enrollment requires an owned executable selected interpreter")
    entry = slot / "agent-bridge.sh"
    if not os.access(entry, os.X_OK) or not _owner_file(entry):
        raise ValueError("Boot enrollment requires an executable selected Bridge command")
    record = json.loads(_owner_file(slot / "application.json"))
    if record.get("name") != "agent-bridge" or "agent-bridge" not in record.get("commands", []):
        raise ValueError("Bridge publication does not own the global command")
    renderer = slot / "runtime_application_binstubs.py"
    _owner_file(renderer)
    render_binstubs = runpy.run_path(str(renderer))["global_binstubs"]
    launcher = home / ".local/bin/agent-bridge"
    _check_path(launcher.parent)
    selector: dict[str, tuple[Path, str]] = {}
    names = [launcher.name]
    if short:
        base = getattr(sys, "_base_executable", None)
        if not isinstance(base, str) or not base:
            raise ValueError("Short Bridge publication requires its fixed bootstrap")
        bootstrap = slot / ".runtime-bootstrap"
        _check_path(bootstrap)
        selector["short_selector"] = (Path(base), _owner_file(bootstrap / "_short_runtime_slot.py").decode("utf-8"))
        names.append(f"{launcher.name}-select-slot.py")
    expected = render_binstubs(
        "agent-bridge", record["root_environment"], record["default_directory"], root=root, **selector,
    )
    if not os.access(launcher, os.X_OK) or any(
        _owner_file(launcher.with_name(name)) != expected[name].encode("utf-8") for name in names
    ):
        raise ValueError("Global Bridge launcher is not the selected application publication")
    return root, launcher


def _native(*argv: str) -> str:
    try:
        result = run_caller_owned(
            list(argv), timeout=_SYSTEMD_TIMEOUT, max_stdout_bytes=8192, max_stderr_bytes=8192,
        )
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"{' '.join(argv[:3])} exceeded its {_SYSTEMD_TIMEOUT}-second deadline") from error
    if result.returncode or (argv[0] == "systemd-analyze" and result.stderr.strip()):
        raise ValueError(f"{' '.join(argv[:3])} failed: {result.stderr.strip()}")
    stdout = result.stdout
    if not isinstance(stdout, str):
        raise ValueError("Systemd command did not return text")
    return stdout


def _properties(name: str, *, extra: tuple[str, ...] = ()) -> dict[str, str]:
    fields = (*_UNIT_DEFINITION_FIELDS, *extra)
    text = _native("systemctl", "--user", "show", "--all", f"--property={','.join(fields)}", name)
    pairs = [line.partition("=") for line in text.splitlines()]
    values = {key: value for key, separator, value in pairs if separator}
    if len(pairs) != len(fields) or set(values) != set(fields):
        raise ValueError(f"Incomplete systemd definition for {name}")
    return values


def _check_path(path: Path, *, owner: int | None = None) -> None:
    if sys.platform != "linux":
        raise ValueError("Boot enrollment requires Linux")
    if path != path.resolve():
        raise ValueError("Systemd registration directory must not be redirected")
    allowed_uids = (0, os.getuid()) if owner is None else (owner,)
    for ancestor in (path, *path.parents):
        if not ancestor.exists():
            continue
        info = ancestor.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid not in allowed_uids:
            raise ValueError("Systemd registration directory is not account controlled")
        if info.st_mode & 0o022:
            raise ValueError("Systemd registration directory is writable by other users")


def _supported_drop_ins(paths: str) -> bool:
    if not paths:
        return True
    if paths != str(_DISTRO_STOP_POLICY):
        return False
    try:
        _check_path(_DISTRO_STOP_POLICY.parent, owner=0)
        body = _owner_file(_DISTRO_STOP_POLICY, owner=0)
    except (OSError, ValueError):
        return False
    directives = [
        line for raw in body.splitlines()
        if (line := raw.strip()) and not line.startswith((b"#", b";"))
    ]
    return directives == [b"[Service]", b"TimeoutStopFailureMode=abort"]


def _loaded_owned_unit(current: dict[str, str], path: Path, root: Path, body: str) -> bool:
    return (
        current["LoadState"] == "loaded" and current["FragmentPath"] == str(path)
        and _supported_drop_ins(current["DropInPaths"]) and Path(current["WorkingDirectory"]) == root
        and _owner_file(path) == body.encode("utf-8")
    )


def _require_legacy_disabled() -> None:
    legacy = _properties(systemd_unit_name(legacy_install_dir()))
    if legacy["LoadState"] != "not-found" and legacy["UnitFileState"] != "disabled":
        raise ValueError(
            "Disable the legacy Bridge boot registration before enrolling its replacement"
        )


def enroll(*, dry_run: bool) -> str:
    """Create or enable the owned unit without starting or stopping anything."""
    if sys.platform != "linux":
        raise ValueError("Boot enrollment requires a Linux user systemd manager")
    home = Path.home().resolve()
    root, launcher = _selected_launcher(home)
    configured = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    if configured.resolve() != home / ".config":
        raise ValueError("Nonstandard systemd user unit directory requires native operator setup")
    directory = home / ".config/systemd/user"
    _check_path(directory)
    name = systemd_unit_name(root)
    path = directory / name
    body = render_unit(root, launcher)
    _require_legacy_disabled()
    current = _properties(name)
    if not _supported_drop_ins(current["DropInPaths"]) or current["LoadState"] not in ("loaded", "not-found"):
        raise ValueError("Bridge unit has overrides or ambiguous native registration")
    try:
        original = _owner_file(path)
    except FileNotFoundError:
        original = None
    if original is not None and original != body.encode("utf-8"):
        raise ValueError("Same-name Bridge unit is not the owned boot definition")
    if current["LoadState"] == "loaded" and (
        original is None or current["FragmentPath"] != str(path)
    ):
        raise ValueError("The user manager loaded a different Bridge unit")
    if dry_run:
        return body

    if original is None:
        directory.mkdir(parents=True, exist_ok=True)
        _check_path(directory)
        with TemporaryDirectory(prefix=".bridge-boot-", dir=directory) as stage:
            candidate = Path(stage) / name
            candidate.write_text(body, encoding="utf-8")
            candidate.chmod(0o644)
            _native("systemd-analyze", "--user", "verify", str(candidate))
            if _selected_launcher(home) != (root, launcher):
                raise ValueError("Selected Bridge publication changed during enrollment")
            os.link(candidate, path, follow_symlinks=False)
    _native("systemctl", "--user", "daemon-reload")
    current = _properties(name)
    if not _loaded_owned_unit(current, path, root, body):
        raise ValueError("The user manager did not load the owned Bridge boot definition")
    _require_legacy_disabled()
    if _selected_launcher(home) != (root, launcher):
        raise ValueError("Selected Bridge publication changed before enablement")
    if current["UnitFileState"] != "enabled":
        _native("systemctl", "--user", "enable", name)
    link = directory / "default.target.wants" / name
    current = _properties(name)
    if (
        current["UnitFileState"] != "enabled" or not _loaded_owned_unit(current, path, root, body)
        or not link.is_symlink() or link.resolve(strict=True) != path
    ):
        raise ValueError("Bridge boot enrollment was not verified in default.target")
    return f"Enabled {name} for future startup (no daemon restart).\n"
