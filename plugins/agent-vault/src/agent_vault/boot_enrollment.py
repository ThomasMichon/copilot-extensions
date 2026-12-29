"""Reconcile the ordinary Linux boot unit without replacing the live Vault."""

from __future__ import annotations

import hashlib
import json
import os
import runpy
import shlex
import stat
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_procutil.footprint import peer_root, read_install_footprint_selector
from agent_procutil.owned_process import run_caller_owned

from . import config, configuration
from .source_start import require_selected_slot

UNIT = "agent-vault.service"


def _literal(value: str) -> str:
    if any(ord(char) < 32 for char in value):
        raise ValueError("Invalid systemd argument")
    return value.replace("%", "%%")


def _token(value: str, *, argument: bool = False) -> str:
    encoded = _literal(value).replace("\\", "\\\\").replace('"', '\\"')
    return '"' + (encoded.replace("$", "$$") if argument else encoded) + '"'


def render_unit(root: Path, launcher: Path, source: str, *, native_default: bool) -> str:
    default_flag = " --native-default-owner" if native_default else ""
    command = f"{_token(str(launcher))} __serve-boot --source {_token(source, argument=True)}"
    return (
        "[Unit]\nDescription=Agent Vault (selected application)\n\n[Service]\nType=simple\n"
        f"WorkingDirectory={_literal(str(root))}/.\n"
        "UnsetEnvironment=AGENT_VAULT_HOME AGENT_VAULT_RUN_DIR AGENT_VAULT_CACHE_DIR "
        "AGENT_VAULT_CORE_RUN_DIR AGENT_VAULT_CONFIG AGENT_VAULT_SOCKET "
        "AGENT_VAULT_INSTALLATION_ID\n"
        f"Environment=AGENT_VAULT_SYSTEMD_UNIT={UNIT}\n"
        f"ExecStart={command}{default_flag}\nRestart=on-failure\nRestartSec=5\n\n"
        "[Install]\nWantedBy=default.target\n"
    )


def _read(path: Path) -> bytes:
    if sys.platform != "linux":
        raise ValueError("Vault boot registration requires Linux")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o022 or info.st_size > 1 << 20
        ):
            raise ValueError(f"Unverified owner file: {path.name}")
        return stream.read((1 << 20) + 1)


def _directory(path: Path) -> None:
    if sys.platform != "linux":
        raise ValueError("Vault boot registration requires Linux")
    if path.resolve() != path:
        raise ValueError("Boot registration directory is redirected")
    for ancestor in (path, *path.parents):
        if ancestor.exists():
            info = ancestor.stat()
            if (
                not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.getuid())
                or info.st_mode & 0o022
            ):
                raise ValueError("Boot registration directory is not account controlled")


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
    expected = generate(
        "agent-vault", record["root_environment"], record["default_directory"], root=root,
    )
    if _read(launcher) != expected[launcher.name].encode("utf-8") or not os.access(
        launcher, os.X_OK,
    ):
        raise ValueError("Global Vault launcher does not match the selected application")
    return root, launcher


def _native(*argv: str) -> str:
    result = run_caller_owned(
        list(argv), timeout=30, max_stdout_bytes=8192, max_stderr_bytes=8192,
    )
    if result.returncode or (argv[0] == "systemd-analyze" and result.stderr.strip()):
        raise ValueError(f"{' '.join(argv[:3])} failed: {result.stderr.strip()}")
    stdout = result.stdout
    if not isinstance(stdout, str):
        raise ValueError("Systemd command did not return text")
    return stdout


def _properties() -> dict[str, str]:
    fields = ("LoadState", "UnitFileState", "FragmentPath", "DropInPaths", "WorkingDirectory")
    text = _native("systemctl", "--user", "show", "--all", f"--property={','.join(fields)}", UNIT)
    values = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    if len(text.splitlines()) != len(fields) or set(values) != set(fields):
        raise ValueError("Incomplete systemd definition for Vault")
    return values


def _historical_unit(data: bytes, legacy: Path) -> bool:
    lines = data.decode("utf-8").splitlines()
    if [line for line in lines if line.startswith("WorkingDirectory=")] != [
        f"WorkingDirectory={legacy}",
    ]:
        return False
    commands = [line.removeprefix("ExecStart=") for line in lines if line.startswith("ExecStart=")]
    if len(commands) != 1:
        return False
    argv = shlex.split(commands[0])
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


def enroll(*, dry_run: bool, expect_sha256: str | None) -> str:
    if sys.platform != "linux":
        raise ValueError("Vault boot registration requires a Linux user systemd manager")
    home = Path.home().resolve()
    root, launcher = _selected(home)
    if not configuration.runtime_activation():
        raise ValueError("Vault configuration does not opt in to a local service")
    snapshot = configuration.service_configuration_snapshot()
    body = render_unit(
        root, launcher, snapshot["root"],
        native_default=snapshot.get("native_default_owner") == "1",
    )
    configured = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    if configured.resolve() != home / ".config":
        raise ValueError("Nonstandard systemd user unit directory requires native operator setup")
    directory = home / ".config/systemd/user"
    _directory(directory)
    path = directory / UNIT
    try:
        before = _read(path)
    except FileNotFoundError:
        before = None
    content = body.encode("utf-8")
    properties = _properties()
    if properties["DropInPaths"] or properties["LoadState"] not in ("loaded", "not-found"):
        raise ValueError("Vault unit has overrides or ambiguous native registration")
    if properties["LoadState"] == "loaded" and (
        before is None or properties["FragmentPath"] != str(path)
    ):
        raise ValueError("The user manager loaded a different Vault unit")
    digest = None
    if before is not None and before != content:
        old_root = home / ".agent-vault"  # marketplace-isolation: allow legacy-compatibility
        if not _historical_unit(before, old_root):
            raise ValueError("Same-name Vault unit is not the historical owner definition")
        digest = hashlib.sha256(before).hexdigest()
    if dry_run:
        return f"Legacy unit SHA-256: {digest}\n{body}" if digest else body
    if digest and digest != expect_sha256:
        raise ValueError("Preview the legacy unit and pass its exact SHA-256 before replacing it")

    if before != content:
        directory.mkdir(parents=True, exist_ok=True)
        _directory(directory)
        with TemporaryDirectory(prefix=".vault-boot-", dir=directory) as stage:
            candidate = Path(stage) / UNIT
            candidate.write_bytes(content)
            candidate.chmod(0o644)
            _native("systemd-analyze", "--user", "verify", str(candidate))
            if _selected(home) != (root, launcher) or _properties() != properties:
                raise ValueError("Vault publication or native registration changed during preview")
            if before is None:
                os.link(candidate, path, follow_symlinks=False)
            else:
                backups = root / "boot-unit-preimages"
                backups.mkdir(mode=0o700, exist_ok=True)
                _directory(backups)
                preimage = backups / f"{digest}.service"
                try:
                    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                    with os.fdopen(os.open(preimage, flags, 0o600), "wb") as stream:
                        stream.write(before)
                        stream.flush()
                        os.fsync(stream.fileno())
                except FileExistsError:
                    if _read(preimage) != before:
                        raise ValueError("Existing Vault boot preimage does not match")
                if _read(path) != before:
                    raise ValueError("Legacy unit changed before replacement")
                os.replace(candidate, path)
    _native("systemctl", "--user", "daemon-reload")
    properties = _properties()
    if (
        properties["LoadState"] != "loaded" or properties["FragmentPath"] != str(path)
        or properties["DropInPaths"] or Path(properties["WorkingDirectory"]) != root
        or _read(path) != content
    ):
        raise ValueError("The user manager did not load the owned Vault boot definition")
    if properties["UnitFileState"] != "enabled":
        _native("systemctl", "--user", "enable", UNIT)
    link = directory / "default.target.wants" / UNIT
    if _properties()["UnitFileState"] != "enabled" or (
        not link.is_symlink() or link.resolve(strict=True) != path
    ):
        raise ValueError("Vault boot enrollment was not verified in default.target")
    return f"Enabled {UNIT} for future startup (no daemon restart).\n"


def serve(*, source: str, native_default: bool) -> None:
    """Run the selected generation in the owning systemd service process."""
    if sys.platform != "linux":
        raise ValueError("Vault boot service requires Linux")
    require_selected_slot()
    if not Path(source).is_absolute():
        raise ValueError("Vault boot service requires an absolute configuration source")
    python = sys.executable
    args = [
        python, "-I", "-B", "-m", "agent_vault.service", "--foreground", "--persistent",
        "--configuration-root", source,
    ]
    if native_default:
        args.append("--native-default-owner")
    os.execv(python, args)
