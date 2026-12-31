"""Reconcile the ordinary Linux boot unit without replacing the live Vault."""

from __future__ import annotations

import hashlib
import json
import os
import runpy
import shlex
import stat
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_procutil.footprint import peer_root, read_install_footprint_selector
from agent_procutil.owned_process import run_caller_owned
from agent_procutil import _short_runtime_slot

from . import config, configuration
from ._peer_launch import _vault_service_suffix
from .source_start import require_selected_slot

UNIT = "agent-vault.service"
BOOT_SCRIPT = "vault-foreground-boot.py"
_SYSTEMD_TIMEOUT = 30
_DISTRO_STOP_POLICY = Path("/usr/lib/systemd/user/service.d/10-timeout-abort.conf")
_HISTORICAL_ENV = frozenset({
    "PYTHONUTF8", "AGENT_VAULT_HOME", "AGENT_VAULT_RUN_DIR", "AGENT_VAULT_CORE_RUN_DIR",
    "AGENT_VAULT_CACHE_DIR", "AGENT_VAULT_SOCKET", "AGENT_VAULT_PID", "AGENT_VAULT_LOG",
    "AGENT_VAULT_SYSTEMD_UNIT", "AGENT_VAULT_TASK_NAME", "AGENT_VAULT_INSTALLATION_ID",
    "AGENT_VAULT_CONFIG",
})


def _literal(value: str) -> str:
    if any(ord(char) < 32 for char in value):
        raise ValueError("Invalid systemd argument")
    return value.replace("%", "%%")


def _token(value: str, *, argument: bool = False) -> str:
    encoded = _literal(value).replace("\\", "\\\\").replace('"', '\\"')
    return '"' + (encoded.replace("$", "$$") if argument else encoded) + '"'


def render_unit(
    root: Path, bootstrap: Path, source: str, config_path: str, *, unit: str, native_default: bool,
) -> str:
    default_flag = " --native-default-owner" if native_default else ""
    command = (
        f"{_token(str(bootstrap))} -I -S -B {_token(str(root / BOOT_SCRIPT), argument=True)} "
        f"--configuration-root {_token(source, argument=True)}"
    )
    return (
        "[Unit]\nDescription=Agent Vault (selected application)\n\n[Service]\nType=simple\n"
        f"WorkingDirectory={_literal(str(root))}/.\n"
        "UnsetEnvironment=AGENT_VAULT_HOME AGENT_VAULT_RUN_DIR AGENT_VAULT_CACHE_DIR "
        "AGENT_VAULT_CORE_RUN_DIR "
        "AGENT_VAULT_INSTALLATION_ID\n"
        f"Environment=AGENT_VAULT_SYSTEMD_UNIT={unit}\n"
        f"Environment={_token(f'AGENT_VAULT_CONFIG={config_path}')}\n"
        f"Environment={_token(f'AGENT_VAULT_SOCKET={root}/run/agent-vault.sock')}\n"
        f"Environment={_token(f'AGENT_VAULT_PID={root}/run/agent-vault-service.pid')}\n"
        f"Environment={_token(f'AGENT_VAULT_LOG={root}/logs/agent-vault-service.log')}\n"
        f"ExecStart={command}{default_flag}\nRestart=on-failure\nRestartSec=5\n\n"
        "[Install]\nWantedBy=default.target\n"
    )


def _read(path: Path, *, owner: int | None = None) -> bytes:
    if sys.platform != "linux":
        raise ValueError("Vault boot registration requires Linux")
    expected_uid = os.getuid() if owner is None else owner
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode) or info.st_uid != expected_uid
            or info.st_mode & 0o022 or info.st_size > 1 << 20
        ):
            raise ValueError(f"Unverified owner file: {path.name}")
        return stream.read((1 << 20) + 1)


def _directory(path: Path, *, owner: int | None = None) -> None:
    if sys.platform != "linux":
        raise ValueError("Vault boot registration requires Linux")
    if path.resolve() != path:
        raise ValueError("Boot registration directory is redirected")
    allowed_uids = (0, os.getuid()) if owner is None else (owner,)
    for ancestor in (path, *path.parents):
        if ancestor.exists():
            info = ancestor.stat()
            if (
                not stat.S_ISDIR(info.st_mode) or info.st_uid not in allowed_uids
                or info.st_mode & 0o022
            ):
                raise ValueError("Boot registration directory is not account controlled")


def _supported_drop_ins(paths: str) -> bool:
    if not paths:
        return True
    if paths != str(_DISTRO_STOP_POLICY):
        return False
    try:
        _directory(_DISTRO_STOP_POLICY.parent, owner=0)
        body = _read(_DISTRO_STOP_POLICY, owner=0)
    except (OSError, ValueError):
        return False
    directives = [
        line for raw in body.splitlines()
        if (line := raw.strip()) and not line.startswith((b"#", b";"))
    ]
    return directives == [b"[Service]", b"TimeoutStopFailureMode=abort"]


def _loaded_owned_unit(properties: dict[str, str], path: Path, root: Path, content: bytes) -> bool:
    return (
        properties["LoadState"] == "loaded" and properties["FragmentPath"] == str(path)
        and _supported_drop_ins(properties["DropInPaths"])
        and Path(properties["WorkingDirectory"]) == root and _read(path) == content
    )


def _selected(home: Path) -> tuple[Path, Path]:
    require_selected_slot()
    root = config.home_dir().resolve()
    if (
        read_install_footprint_selector(home=home) != "new"
        or root != peer_root("agent-vault", home=home, respect_env=False, strict=True).resolve()
    ):
        raise ValueError("Boot registration requires the selected profile application")
    slot = Path(sys.prefix).resolve().parent
    _directory(slot)
    record = json.loads(_read(slot / "application.json"))
    if record.get("name") != "agent-vault" or "agent-vault" not in record.get("commands", []):
        raise ValueError("Vault publication does not own the global command")
    renderer = slot / "runtime_application_binstubs.py"
    _read(renderer)
    generate = runpy.run_path(str(renderer))["global_binstubs"]
    launcher = home / ".local/bin/agent-vault"
    _directory(launcher.parent)
    selector: dict[str, tuple[Path, str]] = {}
    names = [launcher.name]
    if _short_runtime_slot.is_short_runtime_name(slot.name):
        base = getattr(sys, "_base_executable", None)
        if not isinstance(base, str) or not base:
            raise ValueError("Short Vault publication requires its fixed bootstrap")
        bootstrap = slot / ".runtime-bootstrap"
        _directory(bootstrap)
        selector["short_selector"] = (Path(base), _read(bootstrap / "_short_runtime_slot.py").decode("utf-8"))
        names.append(f"{launcher.name}-select-slot.py")
    expected = generate(
        "agent-vault", record["root_environment"], record["default_directory"], root=root, **selector,
    )
    if not os.access(launcher, os.X_OK) or any(
        _read(launcher.with_name(name)) != expected[name].encode("utf-8") for name in names
    ):
        raise ValueError("Global Vault launcher does not match the selected application")
    return root, launcher


def _boot_entry(root: Path, previous: bytes | None = None) -> tuple[Path, bytes]:
    renderer = Path(sys.prefix).resolve().parent / "runtime_application_binstubs.py"
    _read(renderer)
    functions = runpy.run_path(str(renderer))
    render_boot = functions.get("vault_foreground_boot")
    reader = _short_runtime_slot.__file__
    if not callable(render_boot) or reader is None:
        raise ValueError("Selected Vault publication does not provide the stable boot renderer")
    body = str(render_boot(_read(Path(reader)).decode("utf-8")))
    if previous is not None:
        bootstrap = functions["read_vault_boot_pin"](root, previous.decode("utf-8"), body)
        if not isinstance(bootstrap, Path):
            raise ValueError("Same-name Vault boot entry or its enrolled interpreter is unverified")
        return bootstrap, previous
    base = getattr(sys, "_base_executable", None)
    if not isinstance(base, str) or not Path(base).is_absolute():
        raise ValueError("Vault boot requires the application base interpreter")
    bootstrap = Path(os.path.realpath(base, strict=True))
    return bootstrap, str(functions["pinned_vault_boot"](root, bootstrap, body)).encode("utf-8")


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


def _properties(name: str) -> dict[str, str]:
    fields = ("LoadState", "UnitFileState", "FragmentPath", "DropInPaths", "WorkingDirectory")
    text = _native("systemctl", "--user", "show", "--all", f"--property={','.join(fields)}", name)
    values = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    if len(text.splitlines()) != len(fields) or set(values) != set(fields):
        raise ValueError("Incomplete systemd definition for Vault")
    return values


def _historical_unit(data: bytes, legacy: Path) -> bool:
    text = data.decode("utf-8")
    if any(ord(char) < 32 and char != "\n" for char in text):
        return False
    sections: dict[str, list[str]] = {}
    section = ""
    for line in text.splitlines():
        if not line:
            continue
        if line in ("[Unit]", "[Service]", "[Install]") and line not in sections:
            section = line
            sections[section] = []
        elif not section or line != line.strip() or line.endswith("\\"):
            return False
        else:
            sections[section].append(line)
    if (
        list(sections) != ["[Unit]", "[Service]", "[Install]"]
        or sections["[Unit]"] != [
            "Description=agent-vault -- local KeePassXC-backed secret store", "After=default.target",
        ]
        or sections["[Install]"] != ["WantedBy=default.target"]
    ):
        return False
    fields: dict[str, str] = {}
    environment: dict[str, str] = {}
    for line in sections["[Service]"]:
        key, separator, value = line.partition("=")
        if not separator or not value:
            return False
        if key == "Environment":
            assignments = shlex.split(value)
            if len(assignments) != 1:
                return False
            name, delimiter, setting = assignments[0].partition("=")
            if not delimiter or name in environment or (not setting and name != "AGENT_VAULT_INSTALLATION_ID"):
                return False
            environment[name] = setting
        elif key in fields:
            return False
        else:
            fields[key] = value
    command = fields.pop("ExecStart", "")
    if fields != {
        "Type": "simple", "Restart": "on-failure", "RestartSec": "5", "WorkingDirectory": str(legacy),
    }:
        return False
    if (
        not _HISTORICAL_ENV <= environment.keys() <= _HISTORICAL_ENV | {"AGENT_VAULT_PIPE", "AGENT_VAULT_PORT"}
        or environment["PYTHONUTF8"] != "1"
        or environment["AGENT_VAULT_HOME"] != str(legacy)
        or environment["AGENT_VAULT_SYSTEMD_UNIT"] != UNIT
        or environment["AGENT_VAULT_TASK_NAME"] != "AgentVault"
        or environment.get("AGENT_VAULT_PORT", "0") != "0"
        or not Path(environment["AGENT_VAULT_CONFIG"]).is_absolute()
    ):
        return False
    argv = shlex.split(command)
    if (
        len(argv) not in (9, 10)
        or argv[:2] != ["/bin/sh", str(legacy / "bin/vault-service.sh")]
        or argv[3:8] != [
            str(legacy), "--foreground", "--persistent", "--handoff-stdin", "--configuration-root",
        ]
        or not Path(argv[8]).is_absolute()
        or argv[9:] not in ([], ["--native-default-owner"])
    ):
        return False
    python = Path(argv[2])
    if not python.is_relative_to(legacy / "versions"):
        return False
    relative = python.relative_to(legacy / "versions").parts
    return len(relative) == 3 and relative[0] != ".." and relative[1:] == ("bin", "python")


def _legacy_fingerprint(home: Path, directory: Path) -> str | None:
    path = directory / UNIT
    properties = _properties(UNIT)
    if properties["LoadState"] == "not-found" and not path.exists() and not path.is_symlink():
        return None
    if (
        properties["LoadState"] != "loaded" or properties["FragmentPath"] != str(path)
        or properties["UnitFileState"] != "disabled" or not _supported_drop_ins(properties["DropInPaths"])
    ):
        raise ValueError("The legacy Vault unit must already be disabled and unambiguous")
    data = _read(path)
    if not _historical_unit(data, home / ".agent-vault"):  # marketplace-isolation: allow legacy-compatibility
        raise ValueError("Legacy Vault unit is not the historical owner definition")
    return hashlib.sha256(data).hexdigest()


def enroll(*, dry_run: bool, expect_sha256: str | None) -> str:
    if sys.platform != "linux":
        raise ValueError("Vault boot registration requires a Linux user systemd manager")
    home = Path.home().resolve()
    root, launcher = _selected(home)
    entry = root / BOOT_SCRIPT
    try:
        previous_entry = _read(entry)
    except FileNotFoundError:
        previous_entry = None
    bootstrap, entry_content = _boot_entry(root, previous_entry)
    if not configuration.runtime_activation():
        raise ValueError("Vault configuration does not opt in to a local service")
    snapshot = configuration.service_configuration_snapshot()
    name = f"agent-vault-{_vault_service_suffix(str(root))}.service"
    body = render_unit(
        root, bootstrap, snapshot["root"], snapshot["config"], unit=name,
        native_default=snapshot.get("native_default_owner") == "1",
    )
    configured = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    if configured.resolve() != home / ".config":
        raise ValueError("Nonstandard systemd user unit directory requires native operator setup")
    directory = home / ".config/systemd/user"
    _directory(directory)
    path = directory / name
    digest = _legacy_fingerprint(home, directory)
    try:
        before = _read(path)
    except FileNotFoundError:
        before = None
    content = body.encode("utf-8")
    properties = _properties(name)
    if not _supported_drop_ins(properties["DropInPaths"]) or properties["LoadState"] not in ("loaded", "not-found"):
        raise ValueError("Vault unit has overrides or ambiguous native registration")
    if properties["LoadState"] == "loaded" and (
        before is None or properties["FragmentPath"] != str(path)
    ):
        raise ValueError("The user manager loaded a different Vault unit")
    if before is not None and before != content:
        raise ValueError("Same-name Vault unit is not the owned boot definition")
    if dry_run:
        return f"Legacy unit SHA-256: {digest}\n{body}" if digest else body
    if digest != expect_sha256:
        raise ValueError("Preview the legacy unit and pass its exact SHA-256 before enrollment")

    if previous_entry is None:
        _directory(root)
        with TemporaryDirectory(prefix=".vault-boot-", dir=root) as stage:
            candidate_entry = Path(stage) / BOOT_SCRIPT
            candidate_entry.write_bytes(entry_content)
            candidate_entry.chmod(0o600)
            if _selected(home) != (root, launcher) or _boot_entry(root) != (bootstrap, entry_content):
                raise ValueError("Vault publication changed before boot entry publication")
            os.link(candidate_entry, entry, follow_symlinks=False)
    if before is None:
        directory.mkdir(parents=True, exist_ok=True)
        _directory(directory)
        with TemporaryDirectory(prefix=".vault-boot-", dir=directory) as stage:
            candidate = Path(stage) / name
            candidate.write_bytes(content)
            candidate.chmod(0o644)
            _native("systemd-analyze", "--user", "verify", str(candidate))
            if _selected(home) != (root, launcher) or _properties(name) != properties:
                raise ValueError("Vault publication or native registration changed during preview")
            if _legacy_fingerprint(home, directory) != digest:
                raise ValueError("Legacy Vault unit changed before publication")
            os.link(candidate, path, follow_symlinks=False)
    _native("systemctl", "--user", "daemon-reload")
    properties = _properties(name)
    if not _loaded_owned_unit(properties, path, root, content):
        raise ValueError("The user manager did not load the owned Vault boot definition")
    if _legacy_fingerprint(home, directory) != digest:
        raise ValueError("Legacy Vault unit changed before enablement")
    if _selected(home) != (root, launcher):
        raise ValueError("Selected Vault publication changed before enablement")
    if _read(entry) != entry_content or _boot_entry(root, entry_content) != (bootstrap, entry_content):
        raise ValueError("Vault boot entry changed before enablement")
    if properties["UnitFileState"] != "enabled":
        _native("systemctl", "--user", "enable", name)
    link = directory / "default.target.wants" / name
    properties = _properties(name)
    if (
        properties["UnitFileState"] != "enabled" or not _loaded_owned_unit(properties, path, root, content)
        or not link.is_symlink() or link.resolve(strict=True) != path
    ):
        raise ValueError("Vault boot enrollment was not verified in default.target")
    return f"Enabled {name} for future startup (no daemon restart).\n"
