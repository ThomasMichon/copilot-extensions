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
import subprocess
import sys
from pathlib import Path
from typing import Any, Literal

REPO = Path(__file__).resolve().parent.parent
BASELINE_PATH = REPO / "tools" / "prose-only-plugins-baseline.json"

EntryKind = Literal["pyproject", "src"]
_VALID_KINDS: frozenset[str] = frozenset({"pyproject", "src"})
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
        if "src" in parts[1:-1]:
            src_idx = parts.index("src", 1)
            found["/".join(parts[: src_idx + 1])] = "src"
        elif parts[-1] == "pyproject.toml":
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
                # Do not recurse inside an already-recorded src/ tree.
                continue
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
    added = sorted(
        f"{path} ({kind})"
        for path, kind in candidate.items()
        if path not in base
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
    new_violations = sorted(
        f"{path} ({kind})"
        for path, kind in discovered.items()
        if path not in effective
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
