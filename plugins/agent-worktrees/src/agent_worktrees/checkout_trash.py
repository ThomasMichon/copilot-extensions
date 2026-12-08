"""Retire a checkout quickly under a lock, delete its files after.

Deleting a large checkout file by file can take minutes under I/O pressure.
Callers holding a host-wide lock instead :func:`unregister` it (one same-
filesystem rename plus dropping Git's registration), release the lock, then
:func:`purge` it. :func:`sweep` finishes deletions an earlier process left.
"""

from __future__ import annotations

import contextlib
import os
import secrets
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any, Callable

from . import checkout_hydration_catalog as catalog

TRASH_DIRNAME = catalog.TRASH_DIRNAME


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    from . import git_longpaths

    return subprocess.run(
        ["git", "-c", "core.fsmonitor=false", *git_longpaths.invocation_args(), *args],
        cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )


def trash_root(checkout: Path) -> Path:
    # A sibling of the checkout, so the move is a same-filesystem rename.
    return checkout.parent / TRASH_DIRNAME


def owner_path(trash: Path) -> Path:
    return trash.with_name(trash.name + ".owner")


def _long_path(path: Path) -> str:
    text = str(path)
    if os.name == "nt" and not text.startswith("\\\\?\\"):
        return "\\\\?\\" + text if not text.startswith("\\\\") else "\\\\?\\UNC\\" + text[2:]
    return text


def _clear_readonly(func: Callable[..., Any], path: str, _exc: Any) -> None:
    # Git writes pack and object files read-only, which Windows refuses to delete.
    os.chmod(path, stat.S_IWRITE)
    func(path)


def release_registration(trash: Path) -> bool:
    """Delete the Git admin directory that still registers ``trash``, if any.

    Only an admin directory whose ``gitdir`` points back at this exact trash
    checkout is touched, so a crash between the move and unregistration never
    leaves its branch checked out by a worktree nobody can see.
    """
    try:
        pointer = (trash / ".git").read_text(encoding="utf-8").strip()
    except OSError:
        return True
    if not pointer.startswith("gitdir:"):
        return True
    admin = Path(pointer[len("gitdir:"):].strip())
    try:
        back = (admin / "gitdir").read_text(encoding="utf-8").strip()
    except OSError:
        return True
    if not catalog.same_path(back, trash / ".git") or admin.parent.name != "worktrees":
        return True
    try:
        shutil.rmtree(_long_path(admin), onerror=_clear_readonly)
    except OSError:
        return False
    return True


def purge(trash: Path) -> None:
    """Delete one unregistered checkout; best effort, a later sweep retries."""
    release_registration(trash)
    try:
        shutil.rmtree(_long_path(trash), onerror=_clear_readonly)
    except OSError:
        return
    with contextlib.suppress(OSError):
        owner_path(trash).unlink()


def sweep(root: Path, *, purge_files: bool = True) -> None:
    """Finish deletions an earlier process left behind (crash, or a file it couldn't delete).

    A trash entry whose owner is still alive is that owner's to delete. With
    ``purge_files=False`` only stale Git registrations are released, which is fast.
    """
    from . import locks

    try:
        entries = sorted(root.iterdir())
    except OSError:
        return
    for entry in entries:
        if not entry.is_dir():
            if entry.name.endswith(".owner") and not entry.with_name(entry.name[:-6]).exists():
                with contextlib.suppress(OSError):
                    entry.unlink()
            continue
        owner = owner_path(entry)
        if locks.lock_is_live(locks.read_lock(owner)):
            continue
        if not purge_files:
            release_registration(entry)
            continue
        locks.write_lock(owner)
        purge(entry)


def unregister(anchor: Path, checkout: Path, *, force: bool = False) -> tuple[Path | None, str]:
    """Move ``checkout`` out of the way and drop its Git registration.

    ``git worktree move`` is one rename and keeps Git's own refusals (a locked
    worktree unless ``force``, initialized submodules). Returns ``(trash, "")``
    or ``(None, reason)``; on ``None`` the checkout is where it was.
    """
    from . import locks

    trash = trash_root(checkout) / secrets.token_hex(4)
    try:
        trash.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return None, f"cannot create {trash.parent}: {exc}"
    locks.write_lock(owner_path(trash))
    moved = _git(anchor, "worktree", "move", *(["-f", "-f"] if force else []), str(checkout), str(trash))
    if moved.returncode != 0:
        with contextlib.suppress(OSError):
            owner_path(trash).unlink()
        return None, moved.stderr
    if not release_registration(trash):
        back = _git(anchor, "worktree", "move", str(trash), str(checkout))
        if back.returncode == 0:
            with contextlib.suppress(OSError):
                owner_path(trash).unlink()
        return None, "could not remove the worktree's Git admin directory"
    return trash, ""
