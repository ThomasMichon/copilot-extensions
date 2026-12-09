"""User-level *source* override for the Worktree Manager self-updater.

The self-updater (:func:`worktree_manager.self_install.self_update`) normally
pulls the Worktree Manager payload from the canonical GitHub repo's ``main``
branch. This module lets a user durably point it somewhere else — a **fork** or a
**canary / different source branch** — via a small, human-editable, user-level
config file, **not** an environment variable.

The config lives at ``<root>/config.toml`` (``~/.worktree-manager/config.toml`` by
default) under a ``[source]`` table::

    [source]
    repo = "https://github.com/<fork>/copilot-extensions.git"
    ref  = "canary"

Prepared application commands default to their physical app root instead of
the legacy root; an explicit ``WORKTREE_MANAGER_ROOT`` still takes precedence.

Resolution is simply **config file → built-in default** (there is no env knob for
the source). It is managed with the ``worktree-manager source`` command
(``set`` / ``reset`` / show).
"""

from __future__ import annotations

import os
import re
import sys
import importlib
from pathlib import Path
from typing import Any, cast

try:  # tomllib is stdlib on 3.11+; tomli backports it for 3.10.
    tomllib = importlib.import_module("tomllib")
except ModuleNotFoundError:  # pragma: no cover - exercised only on 3.10
    tomllib = importlib.import_module("tomli")

#: Canonical defaults (the bootstrap one-liners fetch from the same place).
DEFAULT_REPO = "https://github.com/ThomasMichon/copilot-extensions.git"
DEFAULT_REF = "main"
CONFIG_NAME = "config.toml"
SOURCE_ANCHOR_ENV = "WORKTREE_MANAGER_SOURCE_ANCHOR"


def _follow(path: Path, follow: bool = True) -> Path:
    if not follow:
        return path
    try:
        from .footprint_follow import follow_root
    except ImportError:  # loaded standalone, without its package
        return path
    return follow_root(path)


def default_root(*, follow: bool = True) -> Path:
    """Manager installation/configuration root, without importing its installer.

    A root of the footprint a completed ``footprint migrate`` left unselected,
    including one inherited through ``WORKTREE_MANAGER_ROOT``, follows the move
    unless ``follow`` is false (the root a process started on, as recorded).
    """
    env = os.environ.get("WORKTREE_MANAGER_ROOT")
    if env:
        return _follow(Path(env).expanduser(), follow)
    if __package__:
        import worktree_manager
        from .runtime_identity import running_application_slot

        slot = running_application_slot()
        if slot is not None and Path(worktree_manager.__file__).resolve().is_relative_to(
            Path(sys.prefix).resolve(),
        ):
            return _follow(slot.parent.parent, follow)
    home = Path(os.environ.get("USERPROFILE") or os.path.expanduser("~"))
    return _follow(home / ".worktree-manager", follow)


def config_path(root: Path | None = None) -> Path:
    """Path to the user-level config file under the install root."""
    return (root or default_root()).expanduser().resolve() / CONFIG_NAME


def _load(root: Path | None = None) -> dict[str, Any]:
    try:
        return cast(dict[str, Any], tomllib.loads(config_path(root).read_text("utf-8")))
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def configured_source(root: Path | None = None) -> tuple[str | None, str | None]:
    """The explicitly-configured ``(repo, ref)`` overrides, ``None`` where unset."""
    src = _load(root).get("source")
    if not isinstance(src, dict):  # tolerate a malformed / non-table [source]
        return None, None
    repo = src.get("repo")
    ref = src.get("ref")
    repo = repo if isinstance(repo, str) and repo else None
    ref = ref if isinstance(ref, str) and ref else None
    return repo, ref


def resolved_repo(root: Path | None = None) -> str:
    """The effective git source: the configured repo, else the canonical default."""
    repo, _ = configured_source(root)
    return repo or DEFAULT_REPO


def absolute_local_source(repo: str) -> str:
    """Anchor filesystem sources before acquisition changes its working directory."""
    if re.match(r"^[^/\\:]+:", repo) and not (os.name == "nt" and Path(repo).drive):
        return repo  # URLs, remote helpers and SCP-style remotes retain Git's semantics.
    path = Path(repo)
    if not path.is_absolute() and SOURCE_ANCHOR_ENV in os.environ:
        anchor = Path(os.environ[SOURCE_ANCHOR_ENV])
        path = anchor / path
        if not anchor.is_absolute() or not path.is_absolute():
            raise ValueError("local source resolution requires an absolute request anchor")
    return str(path.resolve())


def resolved_ref(root: Path | None = None) -> str:
    """The effective branch/ref: the configured ref, else the canonical default."""
    _, ref = configured_source(root)
    return ref or DEFAULT_REF


def _escape(value: str) -> str:
    # Emit a valid TOML basic string: escape backslash/quote first, then the
    # control chars TOML represents with escapes (so a stray newline/tab in a
    # repo/ref can't corrupt the file).
    return (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )


def _render(repo: str | None, ref: str | None) -> str:
    lines = ["[source]"]
    if repo:
        lines.append(f'repo = "{_escape(repo)}"')
    if ref:
        lines.append(f'ref = "{_escape(ref)}"')
    return "\n".join(lines) + "\n"


def _without_source_table(content: str) -> str:
    lines = content.splitlines()
    kept: list[str] = []
    skipping = False
    for line in lines:
        stripped = line.strip()
        if stripped == "[source]":
            skipping = True
            continue
        if skipping and stripped.startswith("[") and stripped.endswith("]"):
            skipping = False
        if not skipping:
            kept.append(line)
    return "\n".join(kept).strip()


def _write(repo: str | None, ref: str | None, root: Path | None = None) -> None:
    """Persist the ``[source]`` table without clobbering other Manager config."""
    p = config_path(root)
    try:
        remainder = _without_source_table(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        remainder = ""
    if not (repo or ref):
        if not remainder:
            try:
                p.unlink()
            except FileNotFoundError:
                pass
            return
        content = remainder + "\n"
    else:
        content = _render(repo, ref)
        if remainder:
            content += "\n" + remainder + "\n"
    if not content:
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(p)  # atomic publish


def _admit() -> None:
    """Hold a Manager mutation at a footprint migration's write fence.

    Before any root resolves or locks, so a write held across the copy lands
    under the selector the migration settled on. Raises ``FenceRefused`` (not
    an ``OSError``) when the fence outlasts the bounded wait.
    """
    try:
        from .footprint_follow import admit
    except ImportError:  # loaded standalone, without its package
        return
    admit()


def set_source(
    *, repo: str | None = None, ref: str | None = None, root: Path | None = None
) -> tuple[str | None, str | None]:
    """Set the repo and/or ref override, preserving whichever is not provided."""
    from .config_write_lock import config_write_lock

    _admit()
    with config_write_lock(config_path(root)):
        cur_repo, cur_ref = configured_source(root)
        _write(
            repo if repo is not None else cur_repo,
            ref if ref is not None else cur_ref,
            root,
        )
        return configured_source(root)


def reset_source(
    *, repo: bool = False, ref: bool = False, root: Path | None = None
) -> None:
    """Clear the repo and/or ref override (both when neither flag is given)."""
    from .config_write_lock import config_write_lock

    _admit()
    with config_write_lock(config_path(root)):
        cur_repo, cur_ref = configured_source(root)
        if not repo and not ref:
            repo = ref = True
        _write(None if repo else cur_repo, None if ref else cur_ref, root)
