"""Thin Python adapter carrying a prebuilt non-Python application.

``--adapter-setup`` is the application's declared setup callback: it verifies
the packaged artifact against the sha256 recorded in ``artifacts/manifest.json``
(written when the adapter wheel is built from ``declaration.json``, never
committed), checks the declared native prerequisite and creates configuration
outside the slot only when absent. Any other invocation runs the verified
artifact from the installed slot. Nothing is built or fetched at install time.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

ARTIFACTS = Path(__file__).resolve().with_name("artifacts")
# The canonical producer binds an application's root to ``<NAME>_HOME``.
ROOT_ENVIRONMENT = "HELLO_NATIVE_HOME"


class AdapterError(Exception):
    """The carried application cannot be set up or run as declared."""


def _platform_key() -> str:
    return "windows" if os.name == "nt" else "posix"


def resolve() -> list[str]:
    """The verified command line that runs this platform's artifact from the slot."""
    try:
        manifest = json.loads((ARTIFACTS / "manifest.json").read_text(encoding="utf-8"))
        entry = manifest["artifacts"][_platform_key()]
        name, expected, runner = str(entry["file"]), str(entry["sha256"]), [str(a) for a in entry["runner"]]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise AdapterError(f"artifact manifest is unreadable: {error}") from error
    artifact = ARTIFACTS / name
    try:
        actual = hashlib.sha256(artifact.read_bytes()).hexdigest()
    except OSError as error:
        raise AdapterError(f"artifact {name} is missing: {error}") from error
    if actual != expected:
        raise AdapterError(f"artifact {name} sha256 {actual} does not match the recorded {expected}")
    program = shutil.which(runner[0])
    if program is None:
        raise AdapterError(f"native prerequisite {runner[0]!r} is not available on PATH")
    return [program, *runner[1:], str(artifact)]


def setup() -> None:
    """Verify the carried artifact and create (never overwrite) configuration outside the slot."""
    resolve()
    root = os.environ.get(ROOT_ENVIRONMENT)
    if not root:
        raise AdapterError(f"{ROOT_ENVIRONMENT} is not set")
    # The application root's state/ survives slot replacement; versions/<slot> does not.
    config = Path(root) / "state" / "config.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    if not config.exists():
        config.write_text(json.dumps({"greeting": "hello"}), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    try:
        if arguments == ["--adapter-setup"]:
            setup()
            return 0
        return subprocess.run([*resolve(), *arguments], check=False).returncode
    except AdapterError as error:
        print(f"hello-native: {error}", file=sys.stderr)
        return 1
