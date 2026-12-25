#!/usr/bin/env python3
"""Enforce footprint-aware peer root resolution via agent_procutil.footprint.

Scans production code under ``plugins/``, ``worktree-manager/``, ``libs/``,
``services/``, and ``fleet-manager/`` for direct hardcoded legacy root
constructions (``Path.home() / ".agent-..."``, ``Path.home() / ".worktree-manager"``,
``$HOME/.agent-...``, ``%USERPROFILE%\\.agent-...``, etc.) outside the central
``agent_procutil.footprint`` library and explicit allowlisted migration, shim,
uninstall, or remote-guest files.

Usage::

    python tools/check-footprint-paths.py
    python tools/check-footprint-paths.py --strict
    python tools/check-footprint-paths.py --changed-since origin/dev --head HEAD --strict

An intentional legacy-compatibility, migration, or remote-venue line may carry
an inline ``footprint-path: allow <reason>`` marker (a non-empty reason is
required).
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
import sys

REPO = Path(__file__).resolve().parent.parent

SCAN_ROOTS = ("plugins", "worktree-manager", "libs", "services", "fleet-manager")
CODE_SUFFIXES = frozenset({".py", ".ps1", ".sh", ".cmd", ".bat"})
SKIP_DIR_NAMES = frozenset({
    "__pycache__", ".pytest_cache", ".ruff_cache", ".venv", "venv",
    "build", "dist", "docs", "examples", "fixtures", "node_modules",
    "snapshots", "tests", "_runtime_assets", "vendor",
})

# Central library, migration, legacy-shim, uninstall, and remote-venue modules
# whose explicit contract is to reference or migrate the legacy dotfolder layout.
ALLOWLISTED_PATHS = frozenset({
    "libs/agent-procutil/src/agent_procutil/footprint.py",
    "libs/agent-procutil/src/agent_procutil/footprint_paths.ps1",
    "libs/agent-procutil/src/agent_procutil/footprint_paths.sh",
    "plugins/agent-worktrees/scripts/footprint-paths.ps1",
    "libs/configuration-layers/src/configuration_context/footprint.py",
    "libs/installation-context/legacy-entrypoint-probe.ps1",
    "libs/installation-context/legacy-entrypoint-probe.sh",
    "libs/installer-engine/installer_engine_footprint.py",
    "libs/installer-engine/installer_engine_uninstall.py",
    "libs/installer-engine/installer_engine_uninstall_darwin.py",
    "libs/installer-engine/installer_engine_uninstall_windows.py",
    "libs/installer-engine/runtime_application_binstubs.py",
    "libs/versioned-runtime/resolve-runtime.ps1",
    "libs/versioned-runtime/resolve-runtime.sh",
})

ALLOWLISTED_PATH_PATTERNS = (
    re.compile(r"(?:^|/)footprint_migration[^/]*\.py$"),
    re.compile(r"(?:^|/)legacy_runtime_prune[^/]*\.py$"),
    re.compile(r"(?:^|/)mux_footprint_handoff\.py$"),
    re.compile(r"(?:^|/)footprint_follow\.py$"),
    re.compile(r"(?:^|/)uninstall[^/]*\.(?:py|ps1|sh)$"),
    re.compile(r"(?:^|/)install\.(?:ps1|sh)$"),
    re.compile(r"(?:^|/)runtime_install[^/]*\.py$"),
    re.compile(r"(?:^|/)self_install[^/]*\.py$"),
    re.compile(r"(?:^|/)project_command_templates\.py$"),
    re.compile(r"(?:^|/)scripts/resolve-runtime\.(?:ps1|sh)$"),
    re.compile(r"(?:^|/)scripts/installer_engine_[^/]*\.py$"),
    re.compile(r"(?:^|/)scripts/runtime_application_[^/]*\.py$"),
    re.compile(r"(?:^|/)scripts/versioned_runtime[^/]*\.py$"),
)

_ALLOW_MARKER = re.compile(r"footprint-path:\s*allow\s+\S+", re.IGNORECASE)

# Direct hardcoded home-based legacy root construction patterns.
_LEGACY_PATH_RE = re.compile(
    r"""(?:"""
    r"""Path\.home\(\)\s*/\s*["']\.(?:agent-[a-z0-9-]+|worktree-manager)(?:[/\\][^"']*)?["']"""
    r"""|Path\(\s*["']~[/\\]\.(?:agent-[a-z0-9-]+|worktree-manager)(?:[/\\][^"']*)?["']\s*\)\.expanduser\(\)"""
    r"""|os\.path\.join\([^)]*expanduser\(["']~["']\)[^)]*["']\.(?:agent-[a-z0-9-]+|worktree-manager)(?:[/\\][^"']*)?["']"""
    r"""|Path\([^)]*expanduser\(["']~["']\)[^)]*\)\s*/\s*["']\.(?:agent-[a-z0-9-]+|worktree-manager)(?:[/\\][^"']*)?["']"""
    r"""|\$\{?HOME\}?/\.(?:agent-[a-z0-9-]+|worktree-manager)(?![a-z0-9.-]*\.ya?ml\b)"""
    r"""|%USERPROFILE%\\\.(?:agent-[a-z0-9-]+|worktree-manager)"""
    r"""|Join-Path\s+(?:\$env:USERPROFILE|\$HOME)\s+["']\.(?:agent-[a-z0-9-]+|worktree-manager)"""
    r"""|\[(?:System\.)?IO\.Path\]::Combine\(\s*(?:\$env:USERPROFILE|\$HOME)\s*,\s*["']\.(?:agent-[a-z0-9-]+|worktree-manager)"""
    r""")""",
    re.IGNORECASE,
)

_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    text: str


def is_allowlisted(rel_posix: str) -> bool:
    if rel_posix in ALLOWLISTED_PATHS:
        return True
    return any(pattern.search(rel_posix) for pattern in ALLOWLISTED_PATH_PATTERNS)


def _is_comment_line(line: str, suffix: str) -> bool:
    stripped = line.lstrip()
    if suffix in {".py", ".ps1", ".sh"}:
        return stripped.startswith("#")
    if suffix in {".cmd", ".bat"}:
        low = stripped.lower()
        return low.startswith("rem ") or low.startswith("::")
    return False


def scan_file(
    path: Path, repo_root: Path, *, only_lines: set[int] | None = None,
) -> list[Finding]:
    rel = path.relative_to(repo_root).as_posix()
    if is_allowlisted(rel):
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    findings: list[Finding] = []
    for index, line in enumerate(lines, start=1):
        if only_lines is not None and index not in only_lines:
            continue
        if _is_comment_line(line, path.suffix.lower()):
            continue
        if _ALLOW_MARKER.search(line):
            continue
        if _LEGACY_PATH_RE.search(line):
            findings.append(Finding(path=rel, line=index, text=line.strip()))
    return findings


def _scan_changed_diff(repo_root: Path, base: str, head: str) -> list[Finding]:
    """Scan only added/modified lines in ``base...head`` directly from the git diff."""
    result = subprocess.run(
        [
            "git", "-C", str(repo_root), "-c", "core.quotePath=false",
            "diff", "--no-color", "-U0", "--diff-filter=ACMR", f"{base}...{head}",
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
    )
    findings: list[Finding] = []
    current_rel: str | None = None
    current_suffix = ""
    line_no = 0
    for raw in result.stdout.splitlines():
        if raw.startswith("+++ b/"):
            rel = raw[6:].strip()
            parts = Path(rel).parts
            suffix = Path(rel).suffix.lower()
            if (
                suffix in CODE_SUFFIXES
                and parts
                and parts[0] in SCAN_ROOTS
                and not (set(parts) & SKIP_DIR_NAMES)
                and not is_allowlisted(rel)
            ):
                current_rel = rel
                current_suffix = suffix
            else:
                current_rel = None
                current_suffix = ""
        elif raw.startswith("+++ "):
            current_rel = None
            current_suffix = ""
        elif current_rel is not None and raw.startswith("@@ "):
            match = _HUNK_HEADER_RE.match(raw)
            if match is not None:
                line_no = int(match.group(1))
        elif current_rel is not None and raw.startswith("+") and not raw.startswith("+++"):
            text = raw[1:]
            if (
                not _is_comment_line(text, current_suffix)
                and not _ALLOW_MARKER.search(text)
                and _LEGACY_PATH_RE.search(text)
            ):
                findings.append(Finding(path=current_rel, line=line_no, text=text.strip()))
            line_no += 1
    return findings


def scan_repo(
    repo_root: Path = REPO, *, base: str | None = None, head: str = "HEAD",
) -> list[Finding]:
    if base is not None:
        return _scan_changed_diff(repo_root, base, head)
    candidates: list[Path] = []
    for root_name in SCAN_ROOTS:
        base_dir = repo_root / root_name
        if not base_dir.is_dir():
            continue
        for path in sorted(base_dir.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in CODE_SUFFIXES:
                continue
            if set(path.relative_to(repo_root).parts) & SKIP_DIR_NAMES:
                continue
            candidates.append(path)
    findings = []
    for candidate in candidates:
        findings.extend(scan_file(candidate, repo_root))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strict", action="store_true", help="Exit 1 when any finding is reported.")
    parser.add_argument("--json", action="store_true", help="Emit findings as JSON.")
    parser.add_argument("--changed-since", help="Only scan files changed since this git ref.")
    parser.add_argument("--head", default="HEAD", help="Git head ref for --changed-since.")
    args = parser.parse_args(argv)
    findings = scan_repo(REPO, base=args.changed_since, head=args.head)
    if args.json:
        print(json.dumps([{"path": f.path, "line": f.line, "text": f.text} for f in findings], indent=2))
    elif findings:
        print(
            f"[{'FAIL' if args.strict else 'WARN'}] check-footprint-paths: "
            f"{len(findings)} hardcoded legacy footprint path(s) found; "
            "use agent_procutil.footprint (or footprint_paths.ps1/.sh) or add "
            "'# footprint-path: allow <reason>':",
            file=sys.stderr,
        )
        for finding in findings:
            print(f"  - {finding.path}:{finding.line}: {finding.text}", file=sys.stderr)
    else:
        print("check-footprint-paths: OK (no unallowlisted hardcoded legacy footprint paths).")
    return 1 if args.strict and findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
