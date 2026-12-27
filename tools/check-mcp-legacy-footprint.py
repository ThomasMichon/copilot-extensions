#!/usr/bin/env python3
"""Qualify the published POSIX Agent MCP legacy footprint in an isolated guest."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator
from contextlib import contextmanager
import hashlib
import importlib
import json
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any

INVENTORY_ENTRIES = 4096
INVENTORY_DEPTH = 32
INVENTORY_BYTES = 128 * 1024 * 1024
INVENTORY_SECONDS = 20.0


class FixtureUnsettled(RuntimeError):
    """The container owner must settle the installer before fixture removal."""


def require_isolated_guest() -> None:
    if not any(Path(marker).is_file() for marker in ("/.dockerenv", "/run/.containerenv")):
        raise ValueError("a disposable Linux container is required before running the installer")
    init = Path("/proc/1/comm").read_text(encoding="utf-8").strip()
    if init not in {"docker-init", "tini", "dumb-init"} or {
        name for _, name in socket.if_nameindex()
    } != {"lo"}:
        raise ValueError("the container requires its own reaping init and loopback-only networking")


@contextmanager
def fixture_directory(prepared: Path) -> Iterator[Path]:
    directory = Path(tempfile.mkdtemp(prefix="mcp-legacy-", dir=prepared))
    unsettled = False
    try:
        yield directory
    except FixtureUnsettled:
        unsettled = True
        raise
    finally:
        if not unsettled:
            shutil.rmtree(directory)


def run_installer(
    run_owned: Callable[..., subprocess.CompletedProcess[str]],
    command: list[str], env: dict[str, str], home: Path, action: str,
) -> None:
    settled = False

    def confirm_settlement() -> None:
        nonlocal settled
        settled = True

    try:
        result = run_owned(
            command, cwd=home, env=env, timeout=120,
            max_stdout_bytes=131_072, max_stderr_bytes=131_072,
            on_settled=confirm_settlement,
        )
    except BaseException as exc:
        if not settled:
            raise FixtureUnsettled(f"legacy {action} settlement unconfirmed; fixture retained") from exc
        raise
    if not settled:
        raise FixtureUnsettled(f"legacy {action} settlement unconfirmed; fixture retained")
    if result.returncode:
        raise ValueError(f"legacy {action} failed:\n{result.stdout}\n{result.stderr}")


def names(path: Path) -> set[str]:
    found: set[str] = set()
    if path.is_dir():
        for entry in path.iterdir():
            if len(found) >= INVENTORY_ENTRIES:
                raise ValueError("fixture directory exceeds its entry limit")
            found.add(entry.name)
    return found


def install_environment(home: Path, scratch: Path, prepared: Path) -> dict[str, str]:
    uv = shutil.which("uv")
    if uv is None:
        raise ValueError("an existing uv and prepared Python/package inputs are required")
    cache, python = prepared / "uv-cache", prepared / "python"
    if any(not path.is_dir() or path.is_symlink() for path in (cache, python)):
        raise ValueError("scratch must contain ordinary prepared uv-cache and python directories")
    environment = {
        "HOME": str(home), "USERPROFILE": str(home), "TMPDIR": str(scratch),
        "XDG_RUNTIME_DIR": str(scratch / "run"),
        "PATH": os.pathsep.join((str(Path(uv).parent), os.defpath)),
        "UV_CACHE_DIR": str(cache), "UV_PYTHON_INSTALL_DIR": str(python),
        "UV_PYTHON_DOWNLOADS": "never", "UV_OFFLINE": "1",
        "COPILOT_EXTENSIONS_TEST_CONTAINED": "1", "AGENT_MCP_NO_SERVE": "1",
    }
    (scratch / "run").mkdir(mode=0o700)
    return environment


def observe(
    root: Path, home: Path, contract: dict[str, Any],
) -> dict[str, object]:
    profile = contract["profile"]
    declared = {
        "root": set(profile["root_entries"]),
        "bin": set(profile["bin_entries"]),
        "local-bin": set(profile["local_bin_entries"]),
    }
    observed = {
        "root": names(root) - {"bin"},
        "bin": names(root / "bin"),
        "local-bin": names(home / ".local" / "bin"),
    }
    effects = {
        name
        for effect in contract["effects"].values()
        if effect["scope"] == "runtime-root"
        and effect["kind"] in {"runtime-state", "preserved-state"}
        for name in effect["entries"]
    }
    allowed = {**declared, "root": declared["root"] | effects}
    unexpected = {scope: sorted(found - allowed[scope]) for scope, found in observed.items()}
    if any(unexpected.values()):
        raise ValueError(f"undeclared install entries: {json.dumps(unexpected, sort_keys=True)}")
    return {
        "created": {scope: sorted(found) for scope, found in observed.items()},
        "declared_derived_not_created": {
            scope: sorted(entries - observed[scope]) for scope, entries in declared.items()
        },
    }


def preserved_controls(
    root: Path, entries: set[str],
) -> dict[str, tuple[int, int, int, bytes | None]]:
    result: dict[str, tuple[int, int, int, bytes | None]] = {}
    pending = [(root / name, 1) for name in names(root) & entries]
    count, remaining = len(pending), INVENTORY_BYTES
    deadline = time.monotonic() + INVENTORY_SECONDS

    def check_deadline() -> None:
        if time.monotonic() >= deadline:
            raise ValueError("preserved fixture inventory exceeds its time limit")

    while pending:
        check_deadline()
        path, depth = pending.pop()
        name = path.relative_to(root).as_posix()
        info = path.lstat()
        if stat.S_ISREG(info.st_mode):
            if info.st_size > remaining:
                raise ValueError("preserved fixture inventory exceeds its byte limit")
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                while chunk := stream.read(65_536):
                    check_deadline()
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise ValueError("preserved fixture inventory exceeds its byte limit")
                    digest.update(chunk)
            contents = digest.digest()
        elif stat.S_ISDIR(info.st_mode):
            contents = None
            for child in path.iterdir():
                check_deadline()
                count += 1
                if count > INVENTORY_ENTRIES or depth >= INVENTORY_DEPTH:
                    raise ValueError("preserved fixture inventory exceeds its entry or depth limit")
                pending.append((child, depth + 1))
        else:
            raise ValueError(f"unsupported preserved fixture entry: {name}")
        result[name] = (info.st_dev, info.st_ino, info.st_mode, contents)
    return result


def require_preserved_controls(
    root: Path, entries: set[str],
) -> dict[str, tuple[int, int, int, bytes | None]]:
    controls = preserved_controls(root, entries)
    if not controls:
        raise ValueError("the fresh install exposed no declared preservation controls")
    return controls


def verify_preserved_controls(
    root: Path, controls: dict[str, tuple[int, int, int, bytes | None]],
) -> None:
    observed = preserved_controls(root, {name.split("/", 1)[0] for name in controls})
    if any(observed.get(name) != expected for name, expected in controls.items()):
        raise ValueError("uninstall removed or changed an observed coordination entry")


def qualify(payload: Path, scratch: Path, prepared: Path) -> dict[str, object]:
    manifest = json.loads((payload / "plugin.json").read_text(encoding="utf-8"))
    profile = json.loads((payload / "scripts/uninstall-profile.json").read_text(encoding="utf-8"))
    if manifest.get("name") != "agent-mcp" or profile.get("plugin") != "agent-mcp":
        raise ValueError("expected a published agent-mcp payload")
    if any(entry.is_symlink() for entry in payload.rglob("*")):
        raise ValueError("the published payload must not contain links")
    home = scratch / "home"
    marketplace = home / ".copilot" / "installed-plugins" / "copilot-extensions" / "agent-mcp"
    shutil.copytree(payload, marketplace)
    root = home / ".agent-mcp"
    env = install_environment(home, scratch, prepared)
    command = ["bash", str(marketplace / "scripts" / "init.sh")]
    owner_root = marketplace / "libs/agent-procutil/src"
    sys.path.insert(0, str(owner_root))
    owner = importlib.import_module("agent_procutil.owned_process")
    if owner.__file__ is None or Path(owner.__file__).resolve() != (
        owner_root / "agent_procutil/owned_process.py"
    ).resolve():
        raise ValueError("installer ownership helper did not load from the private payload")

    def run(action: str) -> None:
        run_installer(
            owner.run_caller_owned,
            [*command, action, "--install-dir", str(root)],
            env, home, action,
        )

    run("install")
    contract = profile["contract"]
    report = observe(root, home, contract)
    if not (root / "deploy-manifest.json").is_file() or not (home / ".local/bin/agent-mcp").is_file():
        raise ValueError("the legacy installer did not publish a ready runtime and command")
    preserved = {
        name
        for effect in contract["effects"].values()
        if effect["scope"] == "runtime-root" and effect["disposition"] == "preserve"
        for name in effect["entries"]
    }
    controls = require_preserved_controls(root, preserved)
    fixtures = {
        root / "bridges" / "fixture.txt": b"fixture data\n",
        root / "bin" / "operator-control": b"fixture command\n",
    }
    for path, content in fixtures.items():
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(content)

    run("uninstall")
    retained = names(root) - {"bin", "bridges"}
    if retained - preserved:
        raise ValueError(f"unexpected runtime entries after uninstall: {sorted(retained - preserved)}")
    verify_preserved_controls(root, controls)
    if (
        names(root / "bin") != {"operator-control"} or names(root / "bridges") != {"fixture.txt"}
        or names(home / ".local" / "bin")
    ):
        raise ValueError("unexpected resolver, command or configuration inventory after uninstall")
    if any(not path.is_file() or path.read_bytes() != data for path, data in fixtures.items()):
        raise ValueError("uninstall changed fixture user data or the unrelated resolver command")
    return {
        "version": manifest["version"], "profile_revision": profile["revision"],
        **report, "retained_root_entries": sorted(retained | {"bin", "bridges"}),
        "verified_preserved_entries": sorted(controls),
        "declared_preserved_not_observed": sorted(
            preserved - {name.split("/", 1)[0] for name in controls}
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("payload", type=Path, help="unmodified packaged Agent MCP release directory")
    parser.add_argument("--scratch", type=Path, required=True, help="existing private fixture directory")
    args = parser.parse_args(argv)
    if sys.platform != "linux":
        parser.error("this portfolio qualifies native POSIX install and uninstall on Linux")
    try:
        require_isolated_guest()
        prepared = args.scratch.resolve(strict=True)
        owner = prepared.stat()
        if owner.st_uid != os.getuid() or owner.st_mode & 0o077:
            raise ValueError("scratch must be a private directory owned by the caller")
        with fixture_directory(prepared) as scratch:
            report = qualify(args.payload.resolve(strict=True), scratch, prepared)
    except (FixtureUnsettled, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"check-mcp-legacy-footprint: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
