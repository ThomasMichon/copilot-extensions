"""Conservative pruning of per-invocation ``unsealed-*`` Python bytecode caches.

Launchers select ``<runtime-root>/cache/python/installed-<digest>`` when a
runtime has valid install evidence and otherwise mint a one-off
``unsealed-<id>`` prefix. Those one-off prefixes are disposable once their
process has exited, but nothing reclaims them automatically. This module
reports (and with ``apply=True`` removes) only directories that are provably
bytecode-only, old enough to be idle, free of reparse points, and not named by
any live process.

Age alone does not prove the owning interpreter exited, so a candidate is
eligible only after a complete process scan (every process environment and
command line was readable) found no reference to it. Where that evidence is
unavailable or incomplete, candidates are retained unless the caller
explicitly accepts the age grace period as the liveness bound
(``allow_age_only``); a failed scan always retains every candidate.
"""

from __future__ import annotations

import argparse
import errno
import json
import math
import os as os
import re
import stat
import sys as sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable
from .python_cache_report import Candidate as Candidate, PruneReport as PruneReport
from typing import Any

DEFAULT_MIN_AGE_SECONDS = 3600.0
_UNSEALED = re.compile(r"^unsealed-[A-Za-z0-9-]+$")
_UNSEALED_REF = re.compile(rb"unsealed-[A-Za-z0-9-]+")
_BYTECODE = re.compile(r"\.pyc(?:\.\d+)?$", re.IGNORECASE)
_REPARSE_POINT = 0x400

# Test seam: invoked after the final inventory, immediately before removal.
_before_remove: Callable[[str], None] | None = None


class _Unsafe(Exception):
    """A candidate failed a safety check and must be preserved."""


@dataclass
class _Node:
    ident: tuple[int, int]
    files: list[str] = field(default_factory=list)
    dirs: list[str] = field(default_factory=list)


def _io_path(path: str) -> str:
    if os.name != "nt":
        return os.path.abspath(path)
    path = os.path.abspath(path)
    if path.startswith("\\\\?\\"):
        return path
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


def _display(path: str) -> str:
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def _is_reparse(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & _REPARSE_POINT)


def _ident(st: os.stat_result) -> tuple[int, int]:
    return (st.st_dev, st.st_ino)


def _owned_layout_chain(cache_root: str) -> list[str]:
    """Return runtime-owned directory chain top-down to *cache_root* (excluding home)."""
    io_root = _io_path(cache_root)
    cache_dir = os.path.dirname(io_root)
    runtime_root = os.path.dirname(cache_dir)
    chain = [runtime_root, cache_dir, io_root]
    parent = os.path.dirname(runtime_root)
    parent_name = os.path.basename(parent).lower()
    if parent_name == ".copilot-extensions":
        chain.insert(0, parent)
    elif parent_name == "apps":
        grandparent = os.path.dirname(parent)
        if os.path.basename(grandparent).lower() == ".copilot-extensions":
            chain = [grandparent, parent, *chain]
    return chain


def _inspect_layout_chain(cache_root: str) -> tuple[str | None, list[tuple[str, tuple[int, int]]] | None]:
    """Inspect runtime-owned containers top-down without following links.

    Returns ``(linked_display_path, chain_idents)``. Returns ``(None, None)``
    when the cache root (or an owned container above it) does not exist.
    Ancestors above the runtime root / ``.copilot-extensions`` container (such
    as a redirected home or temp directory) are never inspected.
    """
    idents: list[tuple[str, tuple[int, int]]] = []
    for path in _owned_layout_chain(cache_root):
        try:
            st = os.stat(path, follow_symlinks=False)
        except (FileNotFoundError, NotADirectoryError):
            return None, None
        if _is_reparse(st) or not stat.S_ISDIR(st.st_mode):
            return _display(path), None
        idents.append((path, _ident(st)))
    return None, idents


def _linked_component(cache_root: str) -> str | None:
    """Return the first linked runtime-owned component of *cache_root*, if any."""
    linked, _ = _inspect_layout_chain(cache_root)
    return linked


def _inventory(directory: str) -> tuple[dict[str, _Node], int, int, float]:
    """Map each relative dir to its identity and bytecode files.

    Returns the tree, file count, total bytes and newest mtime; raises
    ``_Unsafe`` for any reparse point or non-bytecode entry.
    """
    st = os.stat(directory, follow_symlinks=False)
    if _is_reparse(st) or not stat.S_ISDIR(st.st_mode):
        raise _Unsafe("reparse-point")
    tree = {"": _Node(_ident(st))}
    newest, total, count = st.st_mtime, 0, 0
    pending = [""]
    while pending:
        rel = pending.pop()
        node = tree[rel]
        with os.scandir(os.path.join(directory, rel) if rel else directory) as entries:
            for entry in entries:
                est = entry.stat(follow_symlinks=False)
                if _is_reparse(est):
                    raise _Unsafe("reparse-point")
                newest = max(newest, est.st_mtime)
                child = os.path.join(rel, entry.name) if rel else entry.name
                if stat.S_ISDIR(est.st_mode):
                    node.dirs.append(entry.name)
                    # DirEntry.stat() leaves st_ino/st_dev zero on Windows.
                    tree[child] = _Node(_ident(os.stat(entry.path, follow_symlinks=False)))
                    pending.append(child)
                elif stat.S_ISREG(est.st_mode) and _BYTECODE.search(entry.name):
                    node.files.append(entry.name)
                    total += est.st_size
                    count += 1
                else:
                    raise _Unsafe("non-bytecode-content")
    return tree, count, total, newest


def _remove_posix(
    directory: str,
    tree: dict[str, _Node],
    layout_chain: list[tuple[str, tuple[int, int]]] | None = None,
) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)

    def walk(fd: int, rel: str) -> None:
        if _ident(os.fstat(fd)) != tree[rel].ident:
            raise _Unsafe("changed-during-removal")
        node = tree[rel]
        for name in node.dirs:
            child = os.path.join(rel, name) if rel else name
            child_fd = os.open(name, flags, dir_fd=fd)
            try:
                walk(child_fd, child)
            finally:
                os.close(child_fd)
            os.rmdir(name, dir_fd=fd)
        for name in node.files:
            os.unlink(name, dir_fd=fd)

    def open_dir(target: str, *, dir_fd: int | None = None) -> int:
        try:
            return os.open(target, flags) if dir_fd is None else os.open(target, flags, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise _Unsafe("changed-during-removal") from None
            raise

    if layout_chain:
        parent_fd = open_dir(layout_chain[0][0])
        try:
            if _ident(os.fstat(parent_fd)) != layout_chain[0][1]:
                raise _Unsafe("changed-during-removal")
            for next_path, expected_ident in layout_chain[1:]:
                child_fd = open_dir(os.path.basename(next_path), dir_fd=parent_fd)
                os.close(parent_fd)
                parent_fd = child_fd
                if _ident(os.fstat(parent_fd)) != expected_ident:
                    raise _Unsafe("changed-during-removal")
            candidate_name = os.path.basename(directory)
            cand_fd = open_dir(candidate_name, dir_fd=parent_fd)
            try:
                walk(cand_fd, "")
            finally:
                os.close(cand_fd)
            os.rmdir(candidate_name, dir_fd=parent_fd)
        finally:
            os.close(parent_fd)
        return

    fd = open_dir(directory)
    try:
        walk(fd, "")
    finally:
        os.close(fd)
    os.rmdir(directory)


def _open_guard(path: str) -> Any:
    """Open *path* without FILE_SHARE_DELETE so it cannot be renamed or replaced."""
    import ctypes
    from ctypes import wintypes

    native: Any = ctypes
    kernel32 = native.WinDLL("kernel32", use_last_error=True)
    create = kernel32.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    handle = create(path, 0x80, 0x1 | 0x2, None, 3, 0x02000000 | 0x00200000, None)
    if handle in (None, wintypes.HANDLE(-1).value):
        raise native.WinError(native.get_last_error())
    return handle


def _close_guard(handle: Any) -> None:
    import ctypes
    from ctypes import wintypes

    native: Any = ctypes
    close = native.WinDLL("kernel32").CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close(handle)


def _remove_windows(
    directory: str,
    tree: dict[str, _Node],
    layout_chain: list[tuple[str, tuple[int, int]]] | None = None,
) -> None:
    container_guards: list[object] = []
    guards: list[tuple[str, object]] = []
    try:
        if layout_chain:
            for container_path, expected_ident in layout_chain:
                container_guards.append(_open_guard(container_path))
                st = os.stat(container_path, follow_symlinks=False)
                if _is_reparse(st) or not stat.S_ISDIR(st.st_mode) or _ident(st) != expected_ident:
                    raise _Unsafe("changed-during-removal")
        for rel in sorted(tree, key=lambda r: (r.count(os.sep) + bool(r), r)):
            path = os.path.join(directory, rel) if rel else directory
            guards.append((path, _open_guard(path)))
            st = os.stat(path, follow_symlinks=False)
            if _is_reparse(st) or _ident(st) != tree[rel].ident:
                raise _Unsafe("changed-during-removal")
        for rel, node in tree.items():
            base = os.path.join(directory, rel) if rel else directory
            for name in node.files:
                os.unlink(os.path.join(base, name))
        while guards:
            path, handle = guards.pop()
            _close_guard(handle)
            os.rmdir(path)
    finally:
        for _path, handle in guards:
            _close_guard(handle)
        for handle in container_guards:
            _close_guard(handle)


def _remove(
    directory: str,
    tree: dict[str, _Node],
    *,
    layout_chain: list[tuple[str, tuple[int, int]]] | None = None,
) -> None:
    if os.name == "nt":
        _remove_windows(directory, tree, layout_chain=layout_chain)
    elif os.open in os.supports_dir_fd and os.unlink in os.supports_dir_fd:
        _remove_posix(directory, tree, layout_chain=layout_chain)
    else:
        raise _Unsafe("no-anchored-removal")


def live_unsealed_names(proc_root: str = "/proc") -> tuple[str, set[str] | None]:
    """Return (liveness mode, names referenced by live processes).

    ``("process-scan", names)`` when every process environment and command
    line was read; ``("incomplete", names)`` when some live process could not
    be inspected (for example another account's); ``("unavailable", None)``
    where the platform offers no cheap inspection; ``("unknown", None)`` when
    the scan itself failed. Only a process that exited mid-scan is skipped.
    """
    proc = Path(proc_root)
    if not sys.platform.startswith("linux") or not proc.is_dir():
        return "unavailable", None
    names: set[str] = set()
    complete = True
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        return "unknown", None
    for pid in pids:
        for leaf in ("environ", "cmdline"):
            try:
                data = (proc / pid / leaf).read_bytes()
            except (FileNotFoundError, ProcessLookupError):
                break
            except PermissionError:
                complete = False
                continue
            except OSError:
                return "unknown", None
            names.update(m.decode("ascii") for m in _UNSEALED_REF.findall(data))
    return ("process-scan" if complete else "incomplete"), names


def _validate_age(min_age_seconds: float) -> float:
    value = float(min_age_seconds)
    if not math.isfinite(value) or value < 0:
        raise ValueError("min_age_seconds must be a finite, non-negative number")
    return value


def prune_unsealed(
    cache_root: str | os.PathLike[str],
    *,
    apply: bool = False,
    min_age_seconds: float = DEFAULT_MIN_AGE_SECONDS,
    now: float | None = None,
    liveness: tuple[str, Iterable[str] | None] | None = None,
    allow_age_only: bool = False,
) -> PruneReport:
    """Inspect (and optionally remove) idle ``unsealed-*`` dirs under *cache_root*.

    Only direct children named ``unsealed-*`` are considered; ``installed-*``
    and every other name are never touched. A candidate is removed only when
    its whole tree contains nothing but directories and ``.pyc`` files, holds
    no symlink/junction/reparse point (including the root's ancestors), its
    newest entry is older than *min_age_seconds*, and no live process names
    it. *liveness* comes from ``live_unsealed_names``; without a complete
    ``process-scan`` every candidate is retained unless *allow_age_only*
    accepts the grace period as the liveness bound (an ``unknown`` scan is
    never overridden). Any error preserves the candidate (fail closed); root
    level failures are reported as error entries rather than raised.
    """
    min_age = _validate_age(min_age_seconds)
    root_text = os.fspath(cache_root)
    report = PruneReport(_display(os.path.abspath(root_text)), apply, min_age)
    mode, live = liveness if liveness is not None else ("unavailable", None)
    report.liveness = mode
    report.age_only_allowed = bool(allow_age_only)
    proven = mode == "process-scan" or (allow_age_only and mode in ("incomplete", "unavailable"))
    live_names = set(live) if live is not None else set()
    io_root = _io_path(root_text)
    try:
        linked, layout_chain = _inspect_layout_chain(root_text)
    except OSError as exc:
        report.candidates.append(Candidate(report.cache_root, "error", reason=_error(exc)))
        return report
    if linked is not None:
        report.candidates.append(Candidate(report.cache_root, "skipped", reason="cache-root-linked-or-not-directory"))
        return report
    if layout_chain is None:
        return report
    current_time = time.time() if now is None else now
    try:
        with os.scandir(io_root) as entries:
            names = sorted(entry.name for entry in entries if _UNSEALED.match(entry.name))
    except OSError as exc:
        report.candidates.append(Candidate(report.cache_root, "error", reason=_error(exc)))
        return report
    for name in names:
        candidate_path = os.path.join(io_root, name)
        item = Candidate(_display(candidate_path), "skipped")
        report.candidates.append(item)
        try:
            tree, count, total, newest = _inventory(candidate_path)
            item.bytes, item.files = total, count
            item.measured = True
            if not current_time - newest >= min_age:
                item.reason = "younger-than-grace-period"
                continue
            if mode == "unknown":
                item.reason = "liveness-unknown"
                continue
            if not proven:
                item.reason = "liveness-unproven"
                continue
            if name in live_names:
                item.reason = "referenced-by-live-process"
                continue
            if not apply:
                item.status = "eligible"
                continue
            tree, count, total, newest = _inventory(candidate_path)
            if not current_time - newest >= min_age:
                item.reason = "younger-than-grace-period"
                continue
            if _before_remove is not None:
                _before_remove(candidate_path)
            try:
                _remove(candidate_path, tree, layout_chain=layout_chain)
            except _Unsafe as exc:
                item.status = "error"
                item.reason = str(exc)
                item.measured = False
                continue
            item.status = "removed"
        except _Unsafe as exc:
            item.reason = str(exc)
        except OSError as exc:
            item.status = "error"
            item.reason = _error(exc)
            item.measured = False
    return report


def _error(exc: OSError) -> str:
    return f"{type(exc).__name__}: {exc.strerror or exc}"


def _inspect_container(path: Path) -> tuple[str, OSError | None]:
    try:
        st = os.stat(path, follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        return "absent", None
    except OSError as exc:
        return "error", exc
    if _is_reparse(st) or not stat.S_ISDIR(st.st_mode):
        return "linked", None
    return "dir", None


def _list_container_children(path: Path) -> tuple[list[Path], OSError | None]:
    try:
        with os.scandir(path) as entries:
            return sorted((Path(entry.path) for entry in entries), key=lambda p: p.name), None
    except (FileNotFoundError, NotADirectoryError):
        return [], None
    except OSError as exc:
        return [], exc


def _probe_runtime_cache(runtime_root: Path) -> bool:
    """Check ``runtime_root -> cache -> python`` top-down without following links."""
    for step in (runtime_root, runtime_root / "cache", runtime_root / "cache" / "python"):
        try:
            st = os.stat(step, follow_symlinks=False)
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError:
            return True
        if _is_reparse(st):
            return True
        if not stat.S_ISDIR(st.st_mode):
            return False
    return True


def _discover_default_cache_roots(
    home: str | os.PathLike[str] | None = None,
) -> tuple[list[Path], list[tuple[Path, OSError]]]:
    base = Path(home) if home is not None else Path.home()
    runtime_roots: list[Path] = []
    container_errors: list[tuple[Path, OSError]] = []
    for pattern in (".agent-*", ".worktree-manager", ".budget-guidance"):
        runtime_roots.extend(sorted(base.glob(pattern)))
    ext_dir = base / ".copilot-extensions"
    ext_state, ext_err = _inspect_container(ext_dir)
    if ext_state == "error" and ext_err is not None:
        container_errors.append((ext_dir, ext_err))
    elif ext_state == "dir":
        ext_children, list_err = _list_container_children(ext_dir)
        if list_err is not None:
            container_errors.append((ext_dir, list_err))
        else:
            runtime_roots.extend(
                entry for entry in ext_children if entry.name.lower() != "apps"
            )
        apps_dir = ext_dir / "apps"
        apps_state, apps_err = _inspect_container(apps_dir)
        if apps_state == "error" and apps_err is not None:
            container_errors.append((apps_dir, apps_err))
        elif apps_state == "dir":
            apps_children, apps_list_err = _list_container_children(apps_dir)
            if apps_list_err is not None:
                container_errors.append((apps_dir, apps_list_err))
            else:
                runtime_roots.extend(apps_children)
    candidates: list[Path] = []
    seen: set[str] = set()
    for runtime_root in runtime_roots:
        cache = runtime_root / "cache" / "python"
        key = os.path.normcase(os.path.abspath(str(cache)))
        if key in seen:
            continue
        if not _probe_runtime_cache(runtime_root):
            continue
        seen.add(key)
        candidates.append(cache)
    return candidates, container_errors


def default_cache_roots(home: str | os.PathLike[str] | None = None) -> list[Path]:
    """Runtime-owned ``cache/python`` roots for this account's plugin runtimes.

    Linked runtime roots are still returned so ``prune_unsealed`` can report
    them as skipped instead of silently following or hiding them.
    """
    candidates, _ = _discover_default_cache_roots(home)
    return candidates


def add_parsers(sub: Any) -> None:
    parser = sub.add_parser(
        "python-cache",
        help="Inspect or prune per-invocation Python bytecode caches (unsealed-*)",
    )
    actions = parser.add_subparsers(dest="python_cache_action", required=True)
    status_parser = actions.add_parser("status", help="Read cached legacy collection observations")
    status_parser.add_argument("--json", action="store_true")
    from . import python_cache_command

    python_cache_command.add_parser(actions)
    prune = actions.add_parser(
        "prune",
        help="Report (dry run, default) or remove idle bytecode-only unsealed-* cache dirs",
    )
    prune.add_argument(
        "--root", action="append", default=None,
        help="Runtime root whose cache/python is inspected (repeatable); "
             "default: this account's plugin runtime roots",
    )
    prune.add_argument("--apply", action="store_true", help="Remove eligible directories (default: dry run)")
    prune.add_argument(
        "--min-age-hours", type=float, default=DEFAULT_MIN_AGE_SECONDS / 3600,
        help="Grace period since the newest entry was modified (default 1, minimum 1 with --apply)",
    )
    prune.add_argument(
        "--allow-age-only", action="store_true",
        help="Accept the grace period as the liveness bound when a complete process scan "
             "is unavailable (Windows/macOS) or incomplete; a failed scan still retains everything",
    )
    prune.add_argument("--json", action="store_true", help="Emit the report as JSON")


def _human(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{size} B"


def cmd_python_cache(args: argparse.Namespace) -> int:
    if args.python_cache_action == "status":
        from . import python_cache_diagnostics

        value = python_cache_diagnostics.report()
        if args.json:
            print(json.dumps(value, sort_keys=True))
        else:
            python_cache_diagnostics.render(value)
        return 0
    if args.python_cache_action == "collect":
        from . import python_cache_command

        return python_cache_command.run(args)
    min_age_hours = float(args.min_age_hours)
    if not math.isfinite(min_age_hours) or min_age_hours < 0 or (args.apply and min_age_hours < 1):
        print(
            "python-cache prune: --min-age-hours must be finite and >= 1 with --apply (>= 0 otherwise)",
            file=sys.stderr,
        )
        return 2
    container_errors: list[tuple[Path, OSError]] = []
    if args.root:
        roots = [Path(r) / "cache" / "python" for r in args.root]
    else:
        roots, container_errors = _discover_default_cache_roots()
    liveness = live_unsealed_names()
    allow = bool(getattr(args, "allow_age_only", False))
    reports = [
        prune_unsealed(
            root, apply=args.apply, min_age_seconds=min_age_hours * 3600,
            liveness=liveness, allow_age_only=allow,
        )
        for root in roots
    ]
    for container, exc in container_errors:
        display = _display(os.path.abspath(str(container)))
        reports.append(PruneReport(
            display, args.apply, min_age_hours * 3600,
            liveness=liveness[0], age_only_allowed=allow,
            candidates=[Candidate(display, "error", reason=_error(exc))],
        ))
    failed = any(c.status == "error" for report in reports for c in report.candidates)
    if args.json:
        print(json.dumps({
            "apply": args.apply, "liveness": liveness[0], "age_only_allowed": allow,
            "roots": [r.as_dict() for r in reports],
        }, indent=2))
        return 1 if failed else 0
    if not reports:
        print("No plugin runtime Python cache roots found.")
    quiet = ("", "younger-than-grace-period", "liveness-unproven")
    for report in reports:
        summary = report.summary()
        verb = "removed" if args.apply else "eligible"
        print(
            f"{report.cache_root}: {summary.get(verb, 0)} {verb} "
            f"({_human(summary['bytes'])}), {summary.get('skipped', 0)} skipped, "
            f"{_human(summary['held_bytes'])} measured held, "
            f"{summary['unmeasured']} unmeasured, {summary.get('error', 0)} error(s)"
        )
        if report.candidates:
            print(f"  Inspect: {report.inspection_command()}")
        for item in report.candidates:
            if item.status in ("error",) or item.reason not in quiet:
                print(f"  {item.status}: {item.path} ({item.reason})")
    print(f"Liveness evidence: {liveness[0]}{' + age-only (allowed)' if allow else ''}.")
    if any(c.reason == "liveness-unproven" for r in reports for c in r.candidates):
        print(
            "Idle candidates were retained because no complete process scan proved them unused. "
            "Re-run with --allow-age-only to accept the grace period as the liveness bound."
        )
    if not args.apply and any(r.summary().get("eligible") for r in reports):
        print("Dry run only. Re-run with --apply to remove eligible directories.")
    return 1 if failed else 0
