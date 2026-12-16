"""Bind a sibling application-footprint root in-process inside the sibling interpreter.

Executed directly by absolute filename under the sibling's own Python
interpreter (no wrapper child process), so caller timeouts and cancellations
terminate the sibling directly without orphaned descendants holding stdio pipes.
"""

from __future__ import annotations

import os
import runpy
import sys
from pathlib import Path

_ENV_BINDINGS: dict[str, tuple[str, ...]] = {
    "agent_bridge": ("AGENT_BRIDGE_INSTALL_DIR", "AGENT_BRIDGE_CONFIG_DIR"),
    "agent_pull_requests": ("AGENT_PULL_REQUESTS_HOME",),
}


def launch_prefix(root: Path, python: Path, module: str, *, isolated: bool = False) -> list[str]:
    """Build a single-process prefix that binds ``root`` inside ``python`` before ``module``."""
    return [
        str(python),
        *(["-I"] if isolated else []),
        "-B",
        "-X",
        "utf8",
        str(Path(__file__).resolve()),
        str(root),
        module,
        "--",
    ]


def _scrub_script_dir(script_path: Path) -> None:
    """Remove this helper's directory from ``sys.path`` before loading the sibling module."""
    try:
        helper_dir = str(script_path.resolve().parent)
    except OSError:
        return
    normalized = os.path.normcase(os.path.abspath(helper_dir))
    sys.path[:] = [
        entry
        for entry in sys.path
        if not entry or os.path.normcase(os.path.abspath(entry)) != normalized
    ]


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) < 3 or arguments[2] != "--":
        print("app sibling launch refused: expected <root> <module> -- [args...]", file=sys.stderr)
        return 126
    root = Path(arguments[0]).expanduser()
    module = arguments[1]
    if module not in _ENV_BINDINGS:
        print(f"app sibling launch refused: unsupported sibling module {module!r}", file=sys.stderr)
        return 126
    for key in _ENV_BINDINGS[module]:
        if not os.environ.get(key):
            os.environ[key] = str(root)
    _scrub_script_dir(Path(__file__))
    sys.argv = [module, *arguments[3:]]
    runpy.run_module(module, run_name="__main__", alter_sys=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
