"""Bind a sibling application-footprint root environment before invoking its runtime."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from .procutil import no_window_kwargs

_ENV_BINDINGS: dict[str, tuple[str, ...]] = {
    "agent_bridge": ("AGENT_BRIDGE_INSTALL_DIR", "AGENT_BRIDGE_CONFIG_DIR"),
    "agent_pull_requests": ("AGENT_PULL_REQUESTS_HOME",),
}


def launch_prefix(root: Path, python: Path, module: str, *, isolated: bool = False) -> list[str]:
    """Build a composable prefix that binds ``root`` before executing ``python -m module``."""
    bootstrap = Path(sys.executable)
    if bootstrap.name.lower() == "pythonw.exe":
        bootstrap = bootstrap.with_name("python.exe")
    prefix = [
        str(bootstrap), "-I", "-B", "-X", "utf8", "-m",
        "agent_dispatch._app_sibling_launch", str(root), str(python), module,
    ]
    if isolated:
        prefix.append("--isolated")
    prefix.append("--")
    return prefix


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) < 4:
        print("app sibling launch refused: missing root, python, or module", file=sys.stderr)
        return 126
    root = Path(arguments[0]).expanduser()
    python = Path(arguments[1])
    module = arguments[2]
    rest = arguments[3:]
    isolated = False
    if rest and rest[0] == "--isolated":
        isolated = True
        rest = rest[1:]
    if not rest or rest[0] != "--":
        print("app sibling launch refused: missing argument separator", file=sys.stderr)
        return 126
    rest = rest[1:]
    environment = dict(os.environ)
    for key in _ENV_BINDINGS.get(module, ()):
        if not environment.get(key):
            environment[key] = str(root)
    command = [str(python), *(["-I"] if isolated else []), "-m", module, *rest]
    if os.name != "nt":
        os.execve(command[0], command, environment)
    return subprocess.call(
        command,
        env=environment,
        stdin=sys.stdin,
        stdout=sys.stdout,
        stderr=sys.stderr,
        **no_window_kwargs(),
    )


if __name__ == "__main__":
    raise SystemExit(main())
