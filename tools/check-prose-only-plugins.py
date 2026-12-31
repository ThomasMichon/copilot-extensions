#!/usr/bin/env python3
"""Shrink-only CI structure guard for prose-only ``plugins/``.

Enforces the target repository boundary from
``visions/plugin-services/README.md`` and ``docs/patterns/standalone-service-layout.md``:
``plugins/`` must contain only Copilot prose (``skills/``, ``agents/``, ``rules/``),
manifests, hooks, and thin frontdoor scripts — never ``pyproject.toml`` or
runtime Python ``src/`` packages.

During Wave 3 migration, pre-existing legacy packages under ``plugins/`` are
grandfathered in ``tools/prose-only-plugins-baseline.json`` on a **shrink-only**
basis:

* Any new ``pyproject.toml`` or ``src/`` under ``plugins/`` outside the
  baseline fails immediately.
* Any baseline entry that has already been drained from ``plugins/`` also
  fails immediately, requiring the contributor to remove it from the baseline
  until the baseline reaches ``{}``.
* ``--strict`` ignores the baseline and requires zero exceptions.
* ``--refresh-baseline`` shrinks the baseline by removing drained entries, and
  refuses to add any new unbaselined entry.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Literal

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

REPO = Path(__file__).resolve().parent.parent
BASELINE_PATH = REPO / "tools" / "prose-only-plugins-baseline.json"

EntryKind = Literal["pyproject", "src"]
_VALID_KINDS: frozenset[str] = frozenset({"pyproject", "src"})
_SAFE_LIB_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_FLAT_MODULE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_REPARSE_POINT_FLAG = 0x400
_PARITY_IGNORE_DIRS: frozenset[str] = frozenset({"__pycache__", ".pytest_cache", ".ruff_cache"})
# Ignore only VCS and ephemeral tool/cache directories -- never blindly skip
# tests/, build/, or dist/, which could otherwise hide real runtime packages.
_IGNORED_DIRS: frozenset[str] = frozenset({
    ".git",
    ".venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".test-runs",
    "node_modules",
})


def _git_window_kwargs() -> dict[str, Any]:
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def _is_git_repo(root: Path) -> bool:
    return (root / ".git").exists()


def _scan_git_tracked(root: Path) -> dict[str, EntryKind]:
    """Scan git-tracked files under ``plugins/`` for ``pyproject.toml`` or ``src/``."""
    if not _is_git_repo(root):
        return {}
    proc = subprocess.run(
        ["git", "--no-pager", "ls-files", "-z", "--", "plugins"],
        cwd=root,
        capture_output=True,
        check=False,
        **_git_window_kwargs(),
    )
    if proc.returncode != 0:
        return {}
    found: dict[str, EntryKind] = {}
    for raw in proc.stdout.split(b"\0"):
        if not raw:
            continue
        rel = raw.decode("utf-8", errors="surrogateescape")
        if not (root / rel).exists():
            continue
        parts = rel.split("/")
        if len(parts) < 2 or parts[0] != "plugins":
            continue
        if any(part in _IGNORED_DIRS for part in parts[:-1]):
            continue
        for idx in range(1, len(parts) - 1):
            if parts[idx] == "src":
                found["/".join(parts[: idx + 1])] = "src"
        if parts[-1] == "pyproject.toml":
            found[rel] = "pyproject"
    return found


def scan_plugins(root: Path) -> dict[str, EntryKind]:
    """Return every ``pyproject.toml`` file and ``src/`` dir under ``root/plugins``."""
    plugins_dir = root / "plugins"
    found: dict[str, EntryKind] = _scan_git_tracked(root)
    if not plugins_dir.is_dir():
        return dict(sorted(found.items()))
    for current, dirnames, filenames in os.walk(plugins_dir, topdown=True, followlinks=False):
        current_path = Path(current)
        kept: list[str] = []
        for dirname in sorted(dirnames):
            if dirname in _IGNORED_DIRS:
                continue
            entry_path = current_path / dirname
            rel = entry_path.relative_to(root).as_posix()
            if dirname == "src":
                found[rel] = "src"
            kept.append(dirname)
        dirnames[:] = kept
        if "pyproject.toml" in filenames:
            rel = (current_path / "pyproject.toml").relative_to(root).as_posix()
            found[rel] = "pyproject"
    return dict(sorted(found.items()))


def _parse_baseline_document(raw: object, *, label: str) -> dict[str, EntryKind]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label}: expected a JSON object mapping relative paths to 'pyproject' or 'src'")
    baseline: dict[str, EntryKind] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key.startswith("plugins/") or "\\" in key or ".." in key.split("/"):
            raise ValueError(f"{label}: invalid baseline key {key!r}")
        if value not in _VALID_KINDS:
            raise ValueError(f"{label}: invalid baseline kind for {key!r}: {value!r}")
        baseline[key] = "pyproject" if value == "pyproject" else "src"
    return dict(sorted(baseline.items()))


def load_baseline(path: Path) -> dict[str, EntryKind]:
    """Load and validate the shrink-only baseline JSON."""
    if not path.is_file():
        raise ValueError(f"Baseline file does not exist: {path}")
    return _parse_baseline_document(json.loads(path.read_text(encoding="utf-8")), label=str(path))


def _git_ref_exists(root: Path, ref: str) -> bool:
    proc = subprocess.run(
        ["git", "--no-pager", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        cwd=root,
        capture_output=True,
        check=False,
        **_git_window_kwargs(),
    )
    return proc.returncode == 0


def detect_base_ref(root: Path) -> str | None:
    """Auto-detect the git base ref in CI or local branches when available."""
    if not _is_git_repo(root):
        return None
    candidates: list[str] = []
    gh_base = os.environ.get("GITHUB_BASE_REF", "").strip()
    if gh_base:
        candidates.extend([f"origin/{gh_base}", gh_base])
    candidates.append("origin/dev")
    for ref in candidates:
        if _git_ref_exists(root, ref):
            return ref
    return None


def load_base_baseline(
    root: Path, base_ref: str, baseline_relpath: str,
) -> dict[str, EntryKind] | None:
    """Load ``<base_ref>:<baseline_relpath>`` via ``git show``.

    Returns ``None`` only when ``base_ref`` is a valid commit that predates the
    baseline file's introduction; raises ``ValueError`` if ``base_ref`` is
    invalid or the baseline JSON at ``base_ref`` is malformed.
    """
    if not _git_ref_exists(root, base_ref):
        raise ValueError(f"Base git ref does not exist: {base_ref!r}")
    spec = f"{base_ref}:{baseline_relpath}"
    exists_proc = subprocess.run(
        ["git", "--no-pager", "cat-file", "-e", spec],
        cwd=root,
        capture_output=True,
        check=False,
        **_git_window_kwargs(),
    )
    if exists_proc.returncode != 0:
        return None
    show_proc = subprocess.run(
        ["git", "--no-pager", "show", spec],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        **_git_window_kwargs(),
    )
    if show_proc.returncode != 0:
        raise ValueError(f"Failed to read {spec}: {show_proc.stderr.strip()}")
    return _parse_baseline_document(json.loads(show_proc.stdout), label=spec)


def check_baseline_shrink_only(
    candidate: dict[str, EntryKind],
    base: dict[str, EntryKind],
) -> tuple[list[str], list[str]]:
    """Verify ``candidate`` adds zero new entries and mutates zero kinds relative to ``base``."""
    old_toolkit = "plugins/agent-worktrees/scripts/_runtime_admission/"
    cold_toolkit = "plugins/agent-worktrees/_runtime_admission/"
    # Moving the generated cold toolkit does not grant another baseline entry.
    # Require the old location to disappear and preserve both suffix and kind.
    relocated = {
        path
        for path, kind in candidate.items()
        if path.startswith(cold_toolkit)
        and (old := old_toolkit + path.removeprefix(cold_toolkit)) not in candidate
        and base.get(old) == kind
    }
    added = sorted(
        f"{path} ({kind})"
        for path, kind in candidate.items()
        if path not in base and path not in relocated
    )
    changed_kind = sorted(
        f"{path}: base={base[path]!r}, candidate={candidate[path]!r}"
        for path in candidate
        if path in base and base[path] != candidate[path]
    )
    return added, changed_kind


def write_baseline(path: Path, baseline: dict[str, EntryKind]) -> None:
    ordered = dict(sorted(baseline.items()))
    path.write_text(
        json.dumps(ordered, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _tree_file_bytes(tree: Path) -> dict[str, bytes] | None:
    """Return relative-path -> bytes for regular files under ``tree``, or ``None`` on symlink."""
    if tree.is_symlink() or not tree.is_dir():
        return None
    files: dict[str, bytes] = {}
    for current, dirnames, filenames in os.walk(tree, topdown=True, followlinks=False):
        current_path = Path(current)
        kept: list[str] = []
        for dirname in sorted(dirnames):
            if dirname in _PARITY_IGNORE_DIRS:
                continue
            entry = current_path / dirname
            if entry.is_symlink():
                return None
            kept.append(dirname)
        dirnames[:] = kept
        for filename in sorted(filenames):
            if filename.endswith((".pyc", ".pyo")):
                continue
            entry = current_path / filename
            if entry.is_symlink():
                return None
            rel = entry.relative_to(tree).as_posix()
            files[rel] = entry.read_bytes()
    return files


def _is_link_or_reparse(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        info = path.lstat()
    except OSError:
        return False
    return (
        stat.S_ISLNK(info.st_mode)
        or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT_FLAG)
    )


def _read_ordinary_file_bytes(path: Path) -> bytes | None:
    if _is_link_or_reparse(path):
        return None
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            return None
        return path.read_bytes()
    except OSError:
        return None


def _normalize_materialized_uv_sources(
    canonical_sources: object,
    copy_sources: object,
    *,
    canonical_libs_root: Path,
) -> bool:
    """True when ``copy_sources`` differs from ``canonical_sources`` only by materialization-owned rewrites."""
    if not isinstance(canonical_sources, dict) or not isinstance(copy_sources, dict):
        return False
    if set(canonical_sources) != set(copy_sources):
        return False
    changed = False
    for name, c_entry in canonical_sources.items():
        p_entry = copy_sources[name]
        if c_entry == p_entry:
            continue
        if not isinstance(c_entry, dict) or not isinstance(p_entry, dict):
            return False
        raw_path = c_entry.get("path")
        if not isinstance(raw_path, str) or c_entry.get("editable") is not True:
            return False
        path_parts = Path(raw_path).parts
        if (
            len(path_parts) != 2
            or path_parts[0] != ".."
            or _SAFE_LIB_NAME_RE.fullmatch(path_parts[1]) is None
            or path_parts[1] in (".", "..")
            or _is_link_or_reparse(canonical_libs_root / path_parts[1])
            or not (canonical_libs_root / path_parts[1]).is_dir()
        ):
            return False
        expected = {k: v for k, v in c_entry.items() if k != "editable"}
        if p_entry != expected:
            return False
        changed = True
    return changed


def _materialized_manifest_matches(
    canonical_dir: Path, copy_dir: Path,
) -> dict[str, Any] | None:
    """Return parsed canonical ``pyproject.toml`` iff copy matches it (modulo materializer rewrites)."""
    canonical_manifest = _read_ordinary_file_bytes(canonical_dir / "pyproject.toml")
    copy_manifest = _read_ordinary_file_bytes(copy_dir / "pyproject.toml")
    if canonical_manifest is None or copy_manifest is None:
        return None
    try:
        canonical_doc = tomllib.loads(canonical_manifest.decode("utf-8"))
        copy_doc = tomllib.loads(copy_manifest.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        return None
    if canonical_manifest == copy_manifest:
        return canonical_doc
    if set(canonical_doc) != set(copy_doc):
        return None
    for key in canonical_doc:
        if key == "tool":
            continue
        if canonical_doc[key] != copy_doc[key]:
            return None
    c_tool = canonical_doc.get("tool")
    p_tool = copy_doc.get("tool")
    if not isinstance(c_tool, dict) or not isinstance(p_tool, dict) or set(c_tool) != set(p_tool):
        return None
    for key in c_tool:
        if key == "uv":
            continue
        if c_tool[key] != p_tool[key]:
            return None
    c_uv = c_tool.get("uv")
    p_uv = p_tool.get("uv")
    if not isinstance(c_uv, dict) or not isinstance(p_uv, dict) or set(c_uv) != set(p_uv):
        return None
    for key in c_uv:
        if key == "sources":
            continue
        if c_uv[key] != p_uv[key]:
            return None
    if not _normalize_materialized_uv_sources(
        c_uv.get("sources"),
        p_uv.get("sources"),
        canonical_libs_root=canonical_dir.parent,
    ):
        return None
    return canonical_doc


def _flat_module_parity(
    canonical_dir: Path, copy_dir: Path, doc: dict[str, Any],
) -> bool:
    """Verify byte parity for a canonical flat-module library (no ``src/``)."""
    if (copy_dir / "src").exists() or _is_link_or_reparse(copy_dir / "src"):
        return False
    tool = doc.get("tool")
    setuptools = tool.get("setuptools") if isinstance(tool, dict) else None
    if not isinstance(setuptools, dict):
        return False

    checked_any = False
    py_modules = setuptools.get("py-modules")
    if py_modules is not None:
        if (
            not isinstance(py_modules, list)
            or not py_modules
            or len(set(py_modules)) != len(py_modules)
        ):
            return False
        for mod in py_modules:
            if not isinstance(mod, str) or _FLAT_MODULE_RE.fullmatch(mod) is None:
                return False
            c_bytes = _read_ordinary_file_bytes(canonical_dir / f"{mod}.py")
            p_bytes = _read_ordinary_file_bytes(copy_dir / f"{mod}.py")
            if c_bytes is None or p_bytes is None or c_bytes != p_bytes:
                return False
        checked_any = True

    packages = setuptools.get("packages")
    if isinstance(packages, list):
        if not packages or len(set(packages)) != len(packages):
            return False
        for pkg in packages:
            if not isinstance(pkg, str):
                return False
            pkg_parts = pkg.split(".")
            if not pkg_parts or any(_FLAT_MODULE_RE.fullmatch(seg) is None for seg in pkg_parts):
                return False
            rel_pkg = Path(*pkg_parts)
            c_tree = _tree_file_bytes(canonical_dir / rel_pkg)
            p_tree = _tree_file_bytes(copy_dir / rel_pkg)
            if c_tree is None or p_tree is None or c_tree != p_tree:
                return False
        checked_any = True

    return checked_any


def _is_canonical_materialized_lib(
    root: Path,
    rel: str,
    effective: dict[str, EntryKind],
    cache: dict[tuple[str, str], bool],
) -> bool:
    """True only for a valid promoted copy of canonical ``libs/<lib>/`` inside a baselined plugin."""
    parts = rel.split("/")
    if len(parts) != 5 or parts[0] != "plugins" or parts[2] != "libs" or parts[4] not in ("pyproject.toml", "src"):
        return False
    plugin, lib = parts[1], parts[3]
    key = (plugin, lib)
    if key in cache:
        return cache[key]
    ok = False
    if (
        f"plugins/{plugin}/pyproject.toml" in effective
        and _SAFE_LIB_NAME_RE.fullmatch(lib) is not None
        and lib not in (".", "..")
    ):
        canonical_dir = root / "libs" / lib
        copy_dir = root / "plugins" / plugin / "libs" / lib
        if (
            not _is_link_or_reparse(canonical_dir)
            and canonical_dir.is_dir()
            and (canonical_dir / "pyproject.toml").is_file()
            and not _is_link_or_reparse(canonical_dir / "pyproject.toml")
            and not _is_link_or_reparse(copy_dir)
            and copy_dir.is_dir()
            and (copy_dir / "pyproject.toml").is_file()
            and not _is_link_or_reparse(copy_dir / "pyproject.toml")
        ):
            manifest_doc = _materialized_manifest_matches(canonical_dir, copy_dir)
            if manifest_doc is None:
                ok = False
            elif (canonical_dir / "src").exists() or _is_link_or_reparse(canonical_dir / "src"):
                canonical_src = _tree_file_bytes(canonical_dir / "src")
                copy_src = _tree_file_bytes(copy_dir / "src")
                ok = canonical_src is not None and copy_src is not None and canonical_src == copy_src
            else:
                ok = _flat_module_parity(canonical_dir, copy_dir, manifest_doc)
    cache[key] = ok
    return ok


def _declared_packaged_asset_src_paths(
    root: Path, effective: dict[str, EntryKind],
) -> set[str]:
    """Return ``src`` subtrees fully covered with byte parity by baselined plugins' ``packaged-assets.json``."""
    allowed: set[str] = set()
    plugins_dir = root / "plugins"
    if not plugins_dir.is_dir():
        return allowed
    root_resolved = root.resolve()
    baselined_plugins = sorted({
        path.split("/")[1]
        for path in effective
        if path.startswith("plugins/") and len(path.split("/")) == 3 and path.endswith("/pyproject.toml")
    })
    for plugin in baselined_plugins:
        plugin_dir = plugins_dir / plugin
        if _is_link_or_reparse(plugin_dir) or not plugin_dir.is_dir():
            continue
        manifest = plugin_dir / "packaged-assets.json"
        if _is_link_or_reparse(manifest) or not manifest.is_file():
            continue
        try:
            doc = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict) or doc.get("schema") != "copilot-extensions.packaged-assets":
            continue
        raw_groups = doc.get("groups")
        groups = raw_groups if isinstance(raw_groups, list) else [doc]

        # Collect every declared asset mapped to each ancestor `src/` subtree under this plugin.
        declared_by_src: dict[str, dict[str, Path]] = {}
        invalid_src: set[str] = set()
        plugin_resolved = plugin_dir.resolve()

        def _ancestor_src_rels(path: Path) -> list[str]:
            try:
                rel_posix = path.relative_to(root).as_posix()
            except ValueError:
                return []
            parts = rel_posix.split("/")
            return [
                "/".join(parts[: idx + 1])
                for idx in range(1, len(parts) - 1)
                if parts[idx] == "src"
            ]

        for group in groups:
            if not isinstance(group, dict):
                continue
            canonical_rel = group.get("canonicalDir")
            payload_rel = group.get("payloadDir")
            files = group.get("files")
            if (
                not isinstance(canonical_rel, str)
                or not isinstance(payload_rel, str)
                or not isinstance(files, list)
                or ".." in Path(canonical_rel).parts
                or ".." in Path(payload_rel).parts
                or Path(canonical_rel).is_absolute()
                or Path(payload_rel).is_absolute()
            ):
                continue
            for rel_file in files:
                if (
                    not isinstance(rel_file, str)
                    or ".." in Path(rel_file).parts
                    or Path(rel_file).is_absolute()
                ):
                    continue
                src_file = root / canonical_rel / rel_file
                dst_file = plugin_dir / payload_rel / rel_file
                src_rels = [rel for rel in _ancestor_src_rels(dst_file) if rel not in effective]
                if not src_rels:
                    continue
                src_resolved: Path | None = None
                try:
                    src_resolved = src_file.resolve()
                    dst_resolved = dst_file.resolve()
                    src_ok = (
                        not _is_link_or_reparse(src_file)
                        and src_resolved.is_relative_to(root_resolved)
                        and not _is_link_or_reparse(dst_file)
                        and dst_resolved.is_relative_to(plugin_resolved)
                        and src_resolved != dst_resolved
                    )
                    if src_ok:
                        src_rel_posix = src_file.relative_to(root).as_posix()
                        if src_rel_posix.startswith("plugins/"):
                            src_ancestors = _ancestor_src_rels(src_file)
                            src_ok = bool(src_ancestors) and all(anc in effective for anc in src_ancestors)
                except (OSError, ValueError):
                    src_ok = False
                if not src_ok or src_resolved is None:
                    invalid_src.update(src_rels)
                    continue
                for src_rel in src_rels:
                    if src_resolved.is_relative_to((root / src_rel).resolve()):
                        invalid_src.add(src_rel)
                        continue
                    rel_under_src = dst_file.relative_to(root / src_rel).as_posix()
                    bucket = declared_by_src.setdefault(src_rel, {})
                    prior = bucket.get(rel_under_src)
                    if prior is not None and prior.resolve() != src_resolved:
                        invalid_src.add(src_rel)
                    else:
                        bucket[rel_under_src] = src_file

        for src_rel, declared_map in declared_by_src.items():
            if src_rel in invalid_src or not declared_map:
                continue
            src_dir = root / src_rel
            actual_files = _tree_file_bytes(src_dir)
            if actual_files is None or not actual_files:
                continue
            if set(actual_files) != set(declared_map):
                continue
            if all(
                (c_bytes := _read_ordinary_file_bytes(declared_map[rel_under])) is not None
                and actual_bytes == c_bytes
                for rel_under, actual_bytes in actual_files.items()
            ):
                allowed.add(src_rel)
    return allowed


def check_plugins(
    root: Path,
    baseline: dict[str, EntryKind],
    *,
    strict: bool = False,
) -> tuple[list[str], list[str], list[str]]:
    """Compare discovered ``plugins/`` runtime artifacts against ``baseline``.

    Returns ``(new_violations, stale_entries, kind_mismatches)``.
    """
    discovered = scan_plugins(root)
    effective: dict[str, EntryKind] = {} if strict else baseline
    lib_cache: dict[tuple[str, str], bool] = {}
    packaged_src = set() if strict else _declared_packaged_asset_src_paths(root, effective)
    new_violations = sorted(
        f"{path} ({kind})"
        for path, kind in discovered.items()
        if path not in effective
        and (
            strict
            or (
                not _is_canonical_materialized_lib(root, path, effective, lib_cache)
                and not (kind == "src" and path in packaged_src)
            )
        )
    )
    stale_entries = sorted(
        f"{path} ({kind})"
        for path, kind in effective.items()
        if path not in discovered
    )
    kind_mismatches = sorted(
        f"{path}: baseline={effective[path]!r}, actual={discovered[path]!r}"
        for path in discovered
        if path in effective and effective[path] != discovered[path]
    )
    return new_violations, stale_entries, kind_mismatches


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO,
        help="Repository root to scan (default: repo root)",
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=BASELINE_PATH,
        help="Path to prose-only-plugins baseline JSON",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail on ANY pyproject.toml or src/ under plugins/ (zero-exception mode)",
    )
    parser.add_argument(
        "--refresh-baseline",
        action="store_true",
        help="Shrink-only refresh: remove drained entries from baseline (never adds new ones)",
    )
    parser.add_argument(
        "--base",
        type=str,
        default=None,
        help="Git ref whose baseline JSON enforces base-to-head shrink-only (no added entries)",
    )
    parser.add_argument(
        "--no-base",
        action="store_true",
        help="Disable automatic git base-ref detection for shrink-only baseline comparison",
    )
    args = parser.parse_args(argv)

    root: Path = args.root.resolve()
    baseline_path: Path = args.baseline.resolve()

    if args.strict and args.refresh_baseline:
        print("check-prose-only-plugins: --strict and --refresh-baseline cannot be combined", file=sys.stderr)
        return 2
    if args.base and args.no_base:
        print("check-prose-only-plugins: --base and --no-base cannot be combined", file=sys.stderr)
        return 2

    if args.strict:
        baseline: dict[str, EntryKind] = {}
    else:
        try:
            baseline = load_baseline(baseline_path)
        except (OSError, ValueError) as exc:
            print(f"check-prose-only-plugins: {exc}", file=sys.stderr)
            return 1

    # Base-to-head shrink-only check: fail if ANY new baseline entry was added vs <base>.
    base_ref = None if (args.strict or args.no_base) else (args.base or detect_base_ref(root))
    if base_ref is not None and baseline_path.is_relative_to(root):
        baseline_rel = baseline_path.relative_to(root).as_posix()
        try:
            base_baseline = load_base_baseline(root, base_ref, baseline_rel)
        except (OSError, ValueError) as exc:
            print(f"check-prose-only-plugins: {exc}", file=sys.stderr)
            return 1
        if base_baseline is not None:
            added, changed = check_baseline_shrink_only(baseline, base_baseline)
            if added or changed:
                print(
                    f"check-prose-only-plugins: baseline grew relative to {base_ref} "
                    "(shrink-only violation — new entries cannot be added to baseline):",
                    file=sys.stderr,
                )
                for item in added:
                    print(f"  + {item}", file=sys.stderr)
                for item in changed:
                    print(f"  ! {item}", file=sys.stderr)
                return 1

    new_violations, stale_entries, kind_mismatches = check_plugins(
        root, baseline, strict=args.strict,
    )

    if args.refresh_baseline:
        if new_violations or kind_mismatches:
            print(
                "check-prose-only-plugins: refusing --refresh-baseline because unbaselined "
                "runtime packages exist under plugins/:",
                file=sys.stderr,
            )
            for item in [*new_violations, *kind_mismatches]:
                print(f"  - {item}", file=sys.stderr)
            return 1
        discovered = scan_plugins(root)
        shrunk: dict[str, EntryKind] = {
            path: kind for path, kind in baseline.items() if path in discovered
        }
        write_baseline(baseline_path, shrunk)
        print(
            f"check-prose-only-plugins: baseline refreshed ({len(baseline)} -> {len(shrunk)} entries)"
        )
        return 0

    if new_violations or stale_entries or kind_mismatches:
        if new_violations:
            mode_note = " (strict mode)" if args.strict else " (not in shrink-only baseline)"
            print(
                f"check-prose-only-plugins: disallowed runtime Python artifact(s) under plugins/{mode_note}:",
                file=sys.stderr,
            )
            for item in new_violations:
                print(f"  + {item}", file=sys.stderr)
            print(
                "  Place new runtime packages under apps/<domain>/, services/<domain>/, or libs/<lib>/.",
                file=sys.stderr,
            )
        if stale_entries:
            print(
                "check-prose-only-plugins: stale baseline entry/entries already drained from plugins/ "
                "(remove them or run --refresh-baseline):",
                file=sys.stderr,
            )
            for item in stale_entries:
                print(f"  - {item}", file=sys.stderr)
        if kind_mismatches:
            print("check-prose-only-plugins: baseline kind mismatch(es):", file=sys.stderr)
            for item in kind_mismatches:
                print(f"  ! {item}", file=sys.stderr)
        return 1

    label = "strict (0 allowed)" if args.strict else f"shrink-only baseline ({len(baseline)} grandfathered)"
    print(f"check-prose-only-plugins: OK [{label}]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
