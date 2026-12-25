"""Compatibility publication for the installed Source application's setup."""

from __future__ import annotations

import os
import importlib.util
from pathlib import Path
from uuid import uuid4

from . import app_footprint, installer, output


def _app_command(app: app_footprint.Layout, slot: Path) -> None:
    """Use the verified slot's launcher renderer; do not consult a legacy global command."""
    path = slot / "runtime_application_binstubs.py"
    spec = importlib.util.spec_from_file_location("_worktrees_app_binstubs", path)
    if path.is_symlink() or spec is None or spec.loader is None:
        raise RuntimeError("Worktrees app launcher renderer is unavailable")
    owner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(owner)
    contents = owner.global_binstubs(
        "agent-worktrees", "AGENT_WORKTREES_ROOT", ".agent-worktrees", root=app.root,
    )
    directory = app.commands
    directory.mkdir(exist_ok=True)
    for name, text in contents.items():
        if name not in ("agent-worktrees", "agent-worktrees.sh", "agent-worktrees.cmd", "agent-worktrees.ps1"):
            raise ValueError("Unexpected Worktrees application command")
        dest = directory / name
        if dest.is_symlink():
            raise ValueError("Worktrees app command must not be a link")
        if dest.is_file() and dest.read_bytes() == text.encode("utf-8"):
            continue
        tmp = directory / f".{name}.{uuid4().hex}.tmp"
        try:
            with tmp.open("xb") as handle:
                handle.write(text.encode("utf-8"))
            tmp.chmod(0o700 if dest.suffix in ("", ".sh") else 0o600)
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)


def _render_runtime_resolver(source: Path, *, app_default: bool) -> bytes:
    content = source.read_bytes()
    if not app_default or source.name != "resolve-runtime.sh":
        return content
    shebang = b"# shellcheck shell=sh\n"
    marker = b'_aw_published_root="app"\n'
    if content.startswith(shebang):
        return shebang + marker + content[len(shebang):]
    return marker + content


def _deploy_runtime_resolvers(root: Path, *, app_default: bool = False) -> bool:
    sources = [
        installer.scripts_dir() / name
        for name in ("resolve-runtime.ps1", "resolve-runtime.sh")
    ]
    if any(not source.is_file() for source in sources):
        output.err("Source application is missing its runtime resolvers.")
        return False
    directory = root.resolve() / "bin"
    if directory.exists() and directory.resolve() != directory:
        output.err("Source application runtime resolver directory cannot be indirect.")
        return False
    directory.mkdir(parents=True, exist_ok=True)
    for source in sources:
        destination = directory / source.name
        content = _render_runtime_resolver(source, app_default=app_default)
        if destination.is_file() and destination.read_bytes() == content:
            continue
        temporary = directory / f".{source.name}.{uuid4().hex}.tmp"
        try:
            with temporary.open("xb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.chmod(0o755 if source.suffix == ".sh" else 0o644)
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
    return True


def setup_application() -> int:
    """Publish compatibility readers before the existing registration refresh."""
    root = app_footprint.source_application_root()
    if root is None:
        return installer.setup_application()
    with installer._binstub_lock("__registries__"):
        installer._projects_snapshot_for_mutation()
        app = app_footprint.current()
        if app is not None:
            import sys
            _app_command(app, Path(sys.prefix).parent)
        if not _deploy_runtime_resolvers(root, app_default=app is not None):
            return 1
        return installer.setup_application()
