#!/usr/bin/env python3
"""Qualify the published POSIX Agent MCP legacy footprint in an isolated guest."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any


def names(path: Path) -> set[str]:
    return {entry.name for entry in path.iterdir()} if path.is_dir() else set()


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

    def run(action: str) -> None:
        result = subprocess.run(
            [*command, action, "--install-dir", str(root)],
            cwd=home, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=120,
        )
        if result.returncode:
            raise ValueError(f"legacy {action} failed:\n{result.stdout}\n{result.stderr}")

    run("install")
    contract = profile["contract"]
    report = observe(root, home, contract)
    if not (root / "deploy-manifest.json").is_file() or not (home / ".local/bin/agent-mcp").is_file():
        raise ValueError("the legacy installer did not publish a ready runtime and command")
    fixtures = {
        root / "bridges" / "fixture.txt": b"fixture data\n",
        root / "bin" / "operator-control": b"fixture command\n",
    }
    for path, content in fixtures.items():
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(content)

    run("uninstall")
    retained = names(root) - {"bin", "bridges"}
    preserved = {
        name
        for effect in contract["effects"].values()
        if effect["scope"] == "runtime-root" and effect["disposition"] == "preserve"
        for name in effect["entries"]
    }
    if retained - preserved:
        raise ValueError(f"unexpected runtime entries after uninstall: {sorted(retained - preserved)}")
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
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("payload", type=Path, help="unmodified packaged Agent MCP release directory")
    parser.add_argument("--scratch", type=Path, required=True, help="existing private fixture directory")
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("this portfolio qualifies native POSIX install and uninstall on Linux")
    try:
        prepared = args.scratch.resolve(strict=True)
        owner = prepared.stat()
        if owner.st_uid != os.getuid() or owner.st_mode & 0o077:
            raise ValueError("scratch must be a private directory owned by the caller")
        with tempfile.TemporaryDirectory(prefix="mcp-legacy-", dir=prepared) as scratch:
            report = qualify(args.payload.resolve(strict=True), Path(scratch), prepared)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"check-mcp-legacy-footprint: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
