"""Bounded, unlinked evidence that an installed payload is its refreshed catalog source.

Every helper fails closed by returning a negative answer or raising; callers treat
either as "unproven" and keep normal Copilot acquisition.
"""

from __future__ import annotations

import math
import os
import re
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from time import monotonic
from typing import Any

_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_StatFingerprint = tuple[int, int, int, int, int]  # (st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns)
_CHUNK = 64 * 1024
_GIT_TIMEOUT_S = 30.0


def read_json(root: Path, path: Path, *, jsonc: bool, max_bytes: int) -> dict[str, Any]:
    """Read one unlinked, bounded, regular JSON object under ``root``, rejecting duplicate keys."""
    from plugin_activation.state import read_json_object
    from plugin_resolve.inventory import _require_unlinked_path

    _require_unlinked_path(root, path)
    return read_json_object(path, jsonc_header=jsonc, max_bytes=max_bytes)[1]


def _read_regular_text(root: Path, path: Path, *, max_bytes: int) -> str:
    """Read one unlinked, bounded regular file without ever blocking on a FIFO."""
    from plugin_activation.state import open_binary_shared
    from plugin_resolve.inventory import _require_unlinked_path

    _require_unlinked_path(root, path)
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("git metadata requires a regular file")
    with open_binary_shared(path, nonblocking=True) as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("git metadata requires a regular file")
        raw = stream.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError("git metadata exceeds byte limit")
    return raw.decode("utf-8")


def _matches_remote_origin(source: object, origin: str, raw_origin: str) -> bool:
    """Whether ``source`` is a selector-free github/git source naming the clone (git: exact URL)."""
    from plugin_resolve.remote_identity import normalize_remote

    if not isinstance(source, dict):
        return False
    kind = source.get("source")
    key = "repo" if kind == "github" else "url"
    location = source.get(key)
    if kind not in ("github", "git") or set(source) != {"source", key} or not isinstance(location, str):
        return False
    if kind == "git":
        return location == raw_origin and normalize_remote(location) == origin
    expected = normalize_remote(f"https://github.com/{location}.git")
    return expected is not None and expected.casefold() == origin.casefold()


def _bounded_origin_url(catalog: Path, *, max_bytes: int) -> str | None:
    """``remote.origin.url`` from an unlinked, bounded, regular ``.git/config``; raises when ambiguous."""
    config = catalog / ".git" / "config"
    if not os.path.lexists(config):
        return None
    sections, in_origin = 0, False
    urls: list[str] = []
    for raw in _read_regular_text(catalog, config, max_bytes=max_bytes).splitlines():
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("["):
            parts = line.strip("[]").strip().replace("\t", " ").split(None, 1)
            if parts and parts[0].casefold() in ("include", "includeif"):
                raise ValueError("included git config")
            in_origin = len(parts) == 2 and parts[0].casefold() == "remote" and parts[1] == '"origin"'
            sections += in_origin
            if sections > 1:
                raise ValueError("duplicate origin section")
        elif in_origin and "=" in line:
            key, _, value = line.partition("=")
            if key.strip().casefold() == "url":
                urls.append(value.strip().strip('"'))
                if len(urls) > 1:
                    raise ValueError("duplicate origin url")
    return (urls[0] or None) if urls else None


def _catalog_head(catalog: Path, *, max_bytes: int) -> str:
    """The cached catalog's checked-out commit, read without a subprocess; raises when unproven."""
    git = catalog / ".git"
    head = _read_regular_text(catalog, git / "HEAD", max_bytes=max_bytes).strip()
    if head.startswith("ref: "):
        ref = head[5:].strip()
        if not ref.startswith("refs/") or ".." in ref.split("/"):
            raise ValueError("unsupported catalog HEAD")
        try:
            head = _read_regular_text(git, git.joinpath(*ref.split("/")), max_bytes=max_bytes).strip()
        except FileNotFoundError:
            lines = _read_regular_text(git, git / "packed-refs", max_bytes=max_bytes).splitlines()
            head = next(
                (parts[0] for line in lines if not line.startswith("#") and len(parts := line.split(" ")) == 2 and parts[1] == ref),
                "",
            )
    if not _COMMIT.fullmatch(head):
        raise ValueError("unproven catalog commit")
    return head


def _unlinked_inventory_paths(effective_cwd: Path, environment: Mapping[str, str]) -> tuple[Path, Path]:
    """``inventory_paths`` after refusing a linked Copilot home or cache root (or a linked cwd-relative path).

    Only the roots themselves are checked: links above a user's home (``/var``, ``/tmp``) are ordinary.
    """
    from plugin_resolve.inventory import _require_unlinked_path, inventory_paths
    from plugin_resolve.marketplace import _is_reparse

    raw_home = environment.get("USERPROFILE") if os.name == "nt" else environment.get("HOME")
    user_home = Path(raw_home) if raw_home else Path.home()
    if os.name == "nt":
        default_cache = Path(environment.get("LOCALAPPDATA") or user_home / "AppData" / "Local") / "copilot"
    elif sys.platform == "darwin":
        default_cache = user_home / "Library" / "Caches" / "copilot"
    else:
        default_cache = Path(environment.get("XDG_CACHE_HOME") or user_home / ".cache") / "copilot"
    for configured, default in (("COPILOT_HOME", user_home / ".copilot"), ("COPILOT_CACHE_HOME", default_cache)):
        root = Path(environment[configured]) if environment.get(configured) else default
        anchored = root if root.is_absolute() else effective_cwd / root
        if not os.path.lexists(anchored):
            continue
        info = anchored.lstat()
        if stat.S_ISLNK(info.st_mode) or _is_reparse(info):
            raise ValueError(f"linked Copilot root: {anchored}")
        if not root.is_absolute():
            _require_unlinked_path(effective_cwd, anchored)
    return inventory_paths(effective_cwd, dict(environment))


def _ledger_names(raw: object, home: Path, installed: Path) -> bool:
    """Whether the ledger's absolute ``cache_path`` is, unlinked, this home's installed directory."""
    from plugin_resolve.marketplace import _is_reparse

    if not isinstance(raw, str) or not raw or not Path(raw).is_absolute():
        return False
    cache_path = Path(raw)
    if ".." in cache_path.parts:
        return False
    tail = (cache_path, cache_path.parent, cache_path.parent.parent, cache_path.parent.parent.parent)
    if any(stat.S_ISLNK(info.st_mode) or _is_reparse(info) for info in (member.lstat() for member in tail)):
        return False
    return tail[3].resolve(strict=True) == home.resolve(strict=True) and cache_path.resolve(strict=True) == installed


def _files_match(
    source: Path, installed: Path, source_info: os.stat_result, installed_info: os.stat_result,
    deadline: float, clock: Callable[[], float],
) -> bool:
    if source_info.st_size != installed_info.st_size or clock() >= deadline:
        return False
    if sys.platform != "win32" and (source_info.st_mode & 0o111) != (installed_info.st_mode & 0o111):
        return False
    from plugin_activation.state import open_binary_shared

    with open_binary_shared(source, nonblocking=True) as left, open_binary_shared(installed, nonblocking=True) as right:
        if not all(stat.S_ISREG(os.fstat(handle.fileno()).st_mode) for handle in (left, right)):
            return False
        while True:
            chunk = left.read(_CHUNK)
            if chunk != right.read(_CHUNK) or clock() >= deadline:
                return False
            if not chunk:
                return True


def _fingerprint(info: os.stat_result) -> _StatFingerprint:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _checkout_fingerprints(catalog: Path, manifest: Path) -> tuple[_StatFingerprint | None, ...]:
    """Stat evidence for the Git index, Git config and catalog manifest; any change voids a Git proof."""
    from plugin_resolve.inventory import _require_unlinked_path
    from plugin_resolve.marketplace import _is_reparse

    prints: list[_StatFingerprint | None] = []
    for path in (catalog / ".git" / "index", catalog / ".git" / "config", manifest):
        if not os.path.lexists(path):
            prints.append(None)
            continue
        _require_unlinked_path(catalog, path)
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or _is_reparse(info):
            raise ValueError("checkout evidence requires a regular file")
        prints.append(_fingerprint(info))
    return tuple(prints)


def _snapshot_source_tree(
    source: Path, deadline: float, *, clock: Callable[[], float] = monotonic,
) -> dict[str, _StatFingerprint | None] | None:
    """Stat evidence for every entry of an unlinked source tree (directories as ``rel/``), else None."""
    from plugin_resolve.marketplace import _is_reparse

    snapshot: dict[str, _StatFingerprint | None] = {}
    pending = [(source, "")]
    while pending:
        directory, prefix = pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                if clock() >= deadline or entry.name == ".git" or stat.S_ISLNK(info.st_mode) or _is_reparse(info):
                    return None
                rel = prefix + entry.name
                if stat.S_ISDIR(info.st_mode):
                    snapshot[rel + "/"] = None
                    pending.append((Path(entry.path), rel + "/"))
                elif stat.S_ISREG(info.st_mode):
                    snapshot[rel] = _fingerprint(info)
                else:
                    return None
    return snapshot


def _payload_trees_match(
    source: Path, installed: Path, deadline: float = math.inf, *, clock: Callable[[], float] = monotonic,
    expected_source: Mapping[str, _StatFingerprint | None] | None = None,
) -> bool:
    """Whether two unlinked trees hold exactly the same names, types and bytes before ``deadline``.

    With ``expected_source``, the source tree must also be exactly that earlier stat snapshot.
    """
    from plugin_resolve.marketplace import _is_reparse

    seen = 0
    pending = [(source, installed, "")]
    while pending:
        left_dir, right_dir, prefix = pending.pop()
        left: dict[str, os.DirEntry[str]] = {}
        with os.scandir(left_dir) as entries:
            for entry in entries:
                if clock() >= deadline or entry.name == ".git":
                    return False
                left[entry.name] = entry
        right: dict[str, os.DirEntry[str]] = {}
        with os.scandir(right_dir) as entries:
            for entry in entries:
                if clock() >= deadline or entry.name not in left:
                    return False  # a stray installed file differs
                right[entry.name] = entry
        if left.keys() != right.keys():
            return False  # a missing hook or command file differs
        for name, left_entry in left.items():
            left_info = left_entry.stat(follow_symlinks=False)
            right_info = right[name].stat(follow_symlinks=False)
            if clock() >= deadline or any(stat.S_ISLNK(info.st_mode) or _is_reparse(info) for info in (left_info, right_info)):
                return False
            if expected_source is not None:
                key = prefix + name + ("/" if stat.S_ISDIR(left_info.st_mode) else "")
                if key not in expected_source or expected_source[key] != (
                    None if stat.S_ISDIR(left_info.st_mode) else _fingerprint(left_info)
                ):
                    return False  # the source changed since Git proved it clean
                seen += 1
            if stat.S_ISDIR(left_info.st_mode) and stat.S_ISDIR(right_info.st_mode):
                pending.append((Path(left_entry.path), Path(right[name].path), prefix + name + "/"))
            elif not (
                stat.S_ISREG(left_info.st_mode) and stat.S_ISREG(right_info.st_mode)
                and _files_match(Path(left_entry.path), Path(right[name].path), left_info, right_info, deadline, clock)
            ):
                return False
    return expected_source is None or seen == len(expected_source)


def _git_executable(environment: Mapping[str, str]) -> str | None:
    """Git from absolute ``PATH`` entries only; a current-directory decoy is never run."""
    names = ("git.exe",) if os.name == "nt" else ("git",)
    for entry in environment.get("PATH", "").split(os.pathsep):
        entry = entry[1:-1] if os.name == "nt" and len(entry) > 1 and entry[0] == entry[-1] == '"' else entry
        if entry and Path(entry).is_absolute():
            for name in names:
                candidate = Path(entry) / name
                if candidate.is_file() and (os.name == "nt" or os.access(candidate, os.X_OK)):
                    return str(candidate)
    return None


def _checkout_matches_commit(
    catalog: Path, head: str, rel_paths: Sequence[str], *, deadline: float,
    environment: Mapping[str, str], clock: Callable[[], float], origin: str | None = None,
) -> bool:
    """Whether Git proves the cached checkout of ``rel_paths`` is clean at ``head``.

    ``git status`` honors ``core.autocrlf``, so a Windows text checkout is not a false
    mismatch; a missing, modified, untracked, ignored or index-hidden file is, and so is
    any effective origin other than ``origin``.
    """
    from agent_procutil import no_window_kwargs
    from plugin_resolve.execution import GIT_REPOSITORY_SELECTORS

    if any(key.upper() == "GIT_CONFIG" and value for key, value in environment.items()):
        return False  # a legacy whole-config override is never a proof scope
    # Keep the refresh's own config overrides (GIT_CONFIG_*); only repository selectors are dropped.
    env = {key: value for key, value in environment.items() if key.upper() not in GIT_REPOSITORY_SELECTORS}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1", NoDefaultCurrentDirectoryInExePath="1")
    executable = _git_executable(env)
    if executable is None:
        return False

    def git(*arguments: str) -> str | None:
        remaining = deadline - clock()
        if remaining <= 0:
            return None
        result = subprocess.run(
            [executable, "--literal-pathspecs", "-c", "core.fsmonitor=false",
             "-c", "core.longpaths=true", "-C", str(catalog), *arguments],
            capture_output=True, text=True, encoding="utf-8", timeout=min(_GIT_TIMEOUT_S, remaining), env=env,
            errors="surrogateescape", **no_window_kwargs(),
        )
        return result.stdout.rstrip("\r\n") if result.returncode == 0 else None

    rev = git("rev-parse", "--show-toplevel", "--verify", "HEAD^{commit}")
    lines = rev.splitlines() if rev is not None else []
    if len(lines) != 2 or Path(lines[0]).resolve(strict=True) != catalog.resolve(strict=True) or lines[1] != head:
        return False
    if origin is not None:  # one stored origin across every config scope, and the same URL after insteadOf
        effective = git("config", "--get-all", "--null", "remote.origin.url")
        if effective is None or not effective.endswith("\0") or effective[:-1].split("\0") != [origin]:
            return False
        if git("remote", "get-url", "--all", "origin") != origin:
            return False
    status = git(
        "status", "--porcelain", "-z", "--untracked-files=all", "--ignored=matching", "--ignore-submodules=none",
        "--", *rel_paths,
    )
    if status != "":
        return False
    # status trusts assume-unchanged/skip-worktree, so index-hidden edits would pass as clean.
    listing = git("ls-files", "-v", "-z", "--", *rel_paths)
    return listing is not None and not any(entry and (entry[0].islower() or entry[0] == "S") for entry in listing.split("\0"))
