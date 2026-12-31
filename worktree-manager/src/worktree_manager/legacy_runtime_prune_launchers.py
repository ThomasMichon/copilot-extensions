"""Launcher reference, symlink-target, and tool-dir guards for legacy runtime pruning."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from .footprint_migration_copy import classify, indirect
from .footprint_migration_state import suite_root
from .legacy_runtime_prune_io import (
    VENDORED_TOOL_FILES,
    _has_external_uv,
    _is_contained_ordinary,
    _iter_scandir_bounded,
    _latest_mtime,
    _RunState,
    _safe_remove_tree,
    _try_hold_file_lock,
)
from .legacy_runtime_prune_refs import (
    _LAUNCHER_SUFFIXES,
    _MAX_LAUNCHER_BYTES,
    _has_live_process_referencing_path,
    _is_native_binary_header,
    _link_target_references_path,
)

def _launcher_scan_dirs(app_root: Path, home: Path) -> tuple[Path, ...]:
    return (
        app_root,
        app_root / "bin",
        app_root / "scripts",
        app_root / "engine",
        app_root / "engine" / "bin",
        app_root / "engine" / "scripts",
        suite_root(home) / "footprint-migration" / "legacy-shims-backups",
        home / ".local" / "bin",
    )


_LauncherStat = tuple[int, int, int, int]


@dataclass(frozen=True)
class _LauncherFingerprint:
    """Pre-collected launcher directory and file metadata for O(1) locked revalidation."""

    top_dirs: tuple[tuple[Path, _LauncherStat | None, tuple[str, ...]], ...]
    sub_dirs: tuple[tuple[Path, _LauncherStat | None], ...]
    files: tuple[tuple[Path, _LauncherStat], ...]


def _lstat_sig(path: Path) -> _LauncherStat | None:
    st = path.lstat()
    return (st.st_mode, st.st_ino, st.st_size, st.st_mtime_ns)


def _is_ignored_launcher_infra(name: str) -> bool:
    folded = name.casefold()
    return (
        folded in (".pruning", ".snapshot-pruning")
        or folded.endswith("-leases")
        or folded.endswith(".lock")
        or folded.endswith(".lock.owner")
    )


def _is_inspected_launcher_entry(
    name: str, *, is_link: bool, is_file: bool, is_top: bool
) -> bool:
    """Shared predicate for reference scanning, fingerprint capture, and revalidation."""
    if _is_ignored_launcher_infra(name):
        return False
    if is_link:
        return True
    if not is_file:
        return False
    if is_top and not name.casefold().endswith(_LAUNCHER_SUFFIXES):
        return False
    return True


def _launcher_fingerprint(
    app_root: Path, home: Path, state: _RunState
) -> _LauncherFingerprint | None:
    """Deadline-aware capture of launcher directory and file metadata (run outside locks)."""
    top_level = {app_root, app_root / "engine"}
    top_dirs: list[tuple[Path, _LauncherStat | None, tuple[str, ...]]] = []
    sub_dirs: list[tuple[Path, _LauncherStat | None]] = []
    files: list[tuple[Path, _LauncherStat]] = []
    for directory in _launcher_scan_dirs(app_root, home):
        if state.expired():
            return None
        is_top = directory in top_level
        if not os.path.lexists(directory):
            if is_top:
                top_dirs.append((directory, None, ()))
            else:
                sub_dirs.append((directory, None))
            continue
        try:
            dir_sig = _lstat_sig(directory)
            names: list[str] = []
            with os.scandir(directory) as listing:
                for count, entry in enumerate(listing):
                    if count % 16 == 0 and state.expired():
                        return None
                    if count >= 512:
                        return None
                    path = Path(entry.path)
                    is_link = indirect(path)
                    is_file = not is_link and entry.is_file(follow_symlinks=False)
                    if not _is_inspected_launcher_entry(
                        entry.name, is_link=is_link, is_file=is_file, is_top=is_top
                    ):
                        continue
                    sig = _lstat_sig(path)
                    if sig is not None:
                        files.append((path, sig))
                    if is_top:
                        names.append(entry.name)
            if is_top:
                top_dirs.append((directory, dir_sig, tuple(sorted(names))))
            else:
                sub_dirs.append((directory, dir_sig))
        except OSError:
            return None
    return _LauncherFingerprint(
        top_dirs=tuple(top_dirs),
        sub_dirs=tuple(sub_dirs),
        files=tuple(files),
    )


def _revalidate_launcher_fingerprint(
    before: _LauncherFingerprint, state: _RunState
) -> bool:
    """Deadline-aware locked revalidation of pre-collected launcher metadata (no subdir walks)."""
    for idx, (directory, expected) in enumerate(before.sub_dirs):
        if idx % 16 == 0 and state.expired():
            return False
        try:
            actual = _lstat_sig(directory)
        except FileNotFoundError:
            actual = None
        except OSError:
            return False
        if actual != expected:
            return False
    for directory, expected_dir_sig, expected_names in before.top_dirs:
        if state.expired():
            return False
        try:
            actual_dir_sig = _lstat_sig(directory)
        except FileNotFoundError:
            actual_dir_sig = None
        except OSError:
            return False
        if actual_dir_sig == expected_dir_sig:
            continue
        # Only rescan a top-level root when its own directory mtime changed (e.g.
        # first-run creation of lease/pruning infrastructure), honoring the deadline.
        if actual_dir_sig is None:
            return False
        try:
            current_names: list[str] = []
            with os.scandir(directory) as listing:
                for count, entry in enumerate(listing):
                    if count % 16 == 0 and state.expired():
                        return False
                    if count >= 512:
                        return False
                    path = Path(entry.path)
                    is_link = indirect(path)
                    is_file = not is_link and entry.is_file(follow_symlinks=False)
                    if not _is_inspected_launcher_entry(
                        entry.name, is_link=is_link, is_file=is_file, is_top=True
                    ):
                        continue
                    current_names.append(entry.name)
            if tuple(sorted(current_names)) != expected_names:
                return False
        except OSError:
            return False
    for idx, (path, expected_sig) in enumerate(before.files):
        if idx % 16 == 0 and state.expired():
            return False
        try:
            if _lstat_sig(path) != expected_sig:
                return False
        except OSError:
            return False
    return not state.expired()


def _script_references_preversioned_venv(text: str, venv_name: str) -> bool:
    """Detect variable-relative, relative, or PowerShell Join-Path references to ``venv_name``."""
    escaped = re.escape(venv_name.casefold())
    # Match non-versioned "<var-or-rel>/.venv/bin/python" or "...\.venv\Scripts\python.exe"
    # and PowerShell "Join-Path ... '.venv'" / 'Join-Path ... ".venv"' on non-comment lines.
    rel_exec_re = re.compile(
        rf"(?:^|[\s\"'(=])(?:[^\s\"'(=]*?[/\\])?{escaped}[/\\](?:bin|scripts)[/\\]python"
    )
    join_path_re = re.compile(
        rf"\bjoin-path\b[^\r\n]*['\"]{escaped}(?:[/\\][^\r\n'\"]*)?['\"]"
    )
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("::") or line.startswith("rem "):
            continue
        if "versions/" in line or "versions\\" in line:
            # Skip canonical versioned-slot resolver loops like "$_rt_root/versions/$1/.venv".
            if re.search(rf"versions[/\\][^\s\"']+[/\\]{escaped}\b", line):
                continue
        if rel_exec_re.search(line) or join_path_re.search(line):
            return True
    return False


_PATH_COMPONENT_CONT = frozenset("abcdefghijklmnopqrstuvwxyz0123456789._+-")


def _needle_matches_text(text: str, needle: str, *, exact_component: bool) -> bool:
    if not exact_component:
        return needle in text
    start = 0
    nlen = len(needle)
    tlen = len(text)
    while True:
        pos = text.find(needle, start)
        if pos < 0:
            return False
        end = pos + nlen
        before_ok = pos == 0 or text[pos - 1] not in _PATH_COMPONENT_CONT
        after_ok = end == tlen or text[end] not in _PATH_COMPONENT_CONT
        if before_ok and after_ok:
            return True
        start = pos + 1


def _path_referenced_by_launchers(
    app_root: Path,
    target: Path,
    extra_needles: tuple[str, ...],
    state: _RunState,
    *,
    preversioned_venv_name: str | None = None,
    exact_component: bool = False,
) -> bool:
    """Fail-closed check for launchers/scripts referencing ``target`` (including symlinked ones)."""
    needles = (
        str(target).casefold(),
        str(target).replace("\\", "/").casefold(),
        *(needle.casefold() for needle in extra_needles),
    )
    scan_dirs = _launcher_scan_dirs(app_root, state.home)
    top_level_filtered = {app_root, app_root / "engine"}
    for directory in scan_dirs:
        if state.expired():
            return True
        if not os.path.lexists(directory):
            continue
        if not _is_contained_ordinary(state.home, directory) or classify(directory) != "directory":
            return True
        try:
            is_top = directory in top_level_filtered
            for entry in _iter_scandir_bounded(directory, state):
                path = Path(entry.path)
                is_link = indirect(path)
                is_file = not is_link and entry.is_file(follow_symlinks=False)
                if not _is_inspected_launcher_entry(
                    entry.name, is_link=is_link, is_file=is_file, is_top=is_top
                ):
                    continue
                if is_link:
                    if _link_target_references_path(path, target, needles):
                        return True
                    continue
                folded = entry.name.casefold()
                try:
                    info = path.lstat()
                    if info.st_size > _MAX_LAUNCHER_BYTES:
                        # Skip large compiled binaries (e.g. uv/gh/rg in ~/.local/bin),
                        # but fail closed on oversized text scripts/wrappers that cannot
                        # be fully inspected.
                        if not folded.endswith(_LAUNCHER_SUFFIXES) and _is_native_binary_header(path):
                            continue
                        return True
                    text = path.read_text(encoding="utf-8", errors="ignore").casefold()
                except OSError:
                    return True
                if any(_needle_matches_text(text, needle, exact_component=exact_component) for needle in needles):
                    return True
                if preversioned_venv_name and _script_references_preversioned_venv(
                    text, preversioned_venv_name
                ):
                    return True
            if state.budget_exhausted:
                return True
        except OSError:
            return True
    return False


def _is_candidate_in_use(
    app_root: Path,
    candidate: Path,
    extra_needles: tuple[str, ...],
    state: _RunState,
    *,
    preversioned_venv_name: str | None = None,
    exact_component: bool = False,
) -> str | None:
    """Return a skip reason if ``candidate`` is referenced by a live process or launcher."""
    if _has_live_process_referencing_path(candidate, state):
        return "active-process-consumer"
    if _path_referenced_by_launchers(
        app_root,
        candidate,
        extra_needles,
        state,
        preversioned_venv_name=preversioned_venv_name,
        exact_component=exact_component,
    ):
        return "referenced-by-launcher"
    return None


def _tool_dir_referenced_by_launchers(
    app_root: Path, tool_dir: Path, state: _RunState
) -> bool:
    """Fail-closed check for launchers/scripts embedding ``<app_root>/tool/uv`` paths."""
    return _path_referenced_by_launchers(
        app_root, tool_dir, ("tool/uv", "tool\\uv"), state
    )


def _prune_unused_tool_dir(app_root: Path, state: _RunState) -> None:
    if state.exhausted():
        return
    tool_dir = app_root / "tool"
    if not os.path.lexists(tool_dir):
        return
    if not _is_contained_ordinary(state.home, tool_dir):
        state.skip(tool_dir, "indirect-path")
        return
    if classify(tool_dir) != "directory":
        return
    if not _has_external_uv(tool_dir, state):
        state.skip(tool_dir, "no-external-uv")
        return
    before_launchers = _launcher_fingerprint(app_root, state.home, state)
    if before_launchers is None:
        if not state.budget_exhausted:
            state.skip(tool_dir, "unverifiable-fingerprint")
        return
    if _tool_dir_referenced_by_launchers(app_root, tool_dir, state):
        if not state.budget_exhausted:
            state.skip(tool_dir, "referenced-by-launcher")
        return
    with _try_hold_file_lock(app_root / ".install.lock", create=False) as install_ok:
        if not install_ok:
            state.skip(tool_dir, "active-install-lock")
            return
        if not _revalidate_launcher_fingerprint(before_launchers, state):
            if not state.budget_exhausted:
                state.skip(tool_dir, "state-changed-before-lock")
            return
        latest = _latest_mtime(tool_dir, state)
        if latest is None or state.now - latest < state.min_age_seconds:
            return
        try:
            for entry in _iter_scandir_bounded(tool_dir, state):
                child = Path(entry.path)
                if indirect(child):
                    state.skip(tool_dir, "indirect-path")
                    return
                if not entry.is_file(follow_symlinks=False):
                    state.skip(tool_dir, "unexpected-tool-content")
                    return
                if entry.name.casefold() not in VENDORED_TOOL_FILES:
                    state.skip(tool_dir, "unexpected-tool-content")
                    return
            if state.budget_exhausted:
                return
        except OSError as exc:
            state.error(tool_dir, exc)
            return
        _safe_remove_tree(app_root, tool_dir, state)
