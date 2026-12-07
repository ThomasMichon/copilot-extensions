#!/usr/bin/env python3
"""Dev-side guard: the reviewed Main release scope classifies this repository.

Fails when a tracked top-level entry is neither released nor excluded (a new
entry stays off Main until a reviewer classifies it), when a promotion unit
source that runs from the promoted candidate falls outside the release scope,
or when an adopter page links into a path Main does not release.

The per-directory ``.promotionignore`` files are also checked: every tracked
one parses, none sits under the Main-owned ``.github``, the reader agrees with
Git's own evaluation (``git ls-files --cached --ignored
--exclude-per-directory=.promotionignore``) and with the JSON policy that
installed readers still load.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import promotion_release_scope as scope_io  # noqa: E402
from promotion_commit_units import selected_test_files  # noqa: E402


def _docs() -> Any:
    spec = importlib.util.spec_from_file_location(
        "docs_consistency", ROOT / "tools" / "check-docs-consistency.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def unreleased_links(root: Path, scope: scope_io.Scope, pages: tuple[str, ...]) -> list[str]:
    """Adopter-page links whose local target exists on Dev but not on Main."""
    local_links = _docs().local_links
    root = root.resolve()
    found = []
    for name in pages:
        page = root / name
        if not page.is_file():
            continue
        for link in local_links(page.read_text(encoding="utf-8")):
            path = urlsplit(link).path
            if not path:
                continue
            target = Path(os.path.abspath(page.parent / unquote(path)))
            try:
                relative = target.relative_to(root).as_posix()
            except ValueError:
                continue
            if relative != "." and not scope.released(relative):
                found.append(f"{name} links into a path Main does not release; use its Dev URL: {link}")
    return found


def ignore_problems(root: Path, tracked: list[str], git_ignored: set[str]) -> list[str]:
    """Disagreements between the ``.promotionignore`` reader, Git and the JSON policy."""
    name = scope_io.IGNORE_FILE
    if not (root / name).is_file():
        return [f"{name} is missing at the repository root"]
    found: list[str] = []
    for path in tracked:
        if path == name or path.endswith("/" + name):
            if path.split("/", 1)[0] == scope_io.CONTROL_ROOT:
                found.append(f"{path}: the Main-owned {scope_io.CONTROL_ROOT} takes no {name}")
            try:
                scope_io.parse_ignore((root / path).read_text(encoding="utf-8"), path)
            except scope_io.ReleaseScopeError as error:
                found.append(str(error))
    if found:
        return found
    ignore = scope_io.IgnoreScope(root)
    policy = scope_io.load_policy(root)
    for path in tracked:
        released = ignore.released(path)
        if released == (path in git_ignored):
            found.append(
                f"Main-owned control paths cannot be excluded: {path}"
                if path.split("/", 1)[0] == scope_io.CONTROL_ROOT
                else f"{name} reader and Git disagree about {path}")
        if policy is not None and released != policy.released(path):
            found.append(f"{name} files and {scope_io.POLICY_PATH} disagree about {path}")
    return found


def problems(
    root: Path, tracked: list[str], pages: tuple[str, ...], git_ignored: set[str] | None = None,
) -> list[str]:
    """Release-scope findings; ``git_ignored`` (Git's evaluation) enables the ``.promotionignore`` checks."""
    if git_ignored is not None and (found := ignore_problems(root, tracked, git_ignored)):
        return found
    scope = scope_io.load_scope(root)
    if scope is None:
        return [f"{scope_io.POLICY_PATH} is missing"]
    found = [f"unclassified top-level entry: {entry}" for entry in scope.unclassified(tracked)]
    # The unit run refuses any other file it reads that is not released.
    found += [f"promotion unit source is not released to Main: {name}"
              for name in selected_test_files(root) if not scope.released(name)]
    return found + unreleased_links(root, scope, pages)


def _git_paths(*args: str) -> list[str]:
    listing = subprocess.run(
        ["git", "ls-files", "-z", *args], cwd=ROOT, capture_output=True, check=True,
    ).stdout.decode("utf-8")
    return [path for path in listing.split("\0") if path]


def main() -> int:
    pages: tuple[str, ...] = _docs().ADOPTER_PAGES
    ignored = set(_git_paths("--cached", "--ignored", f"--exclude-per-directory={scope_io.IGNORE_FILE}"))
    found = problems(ROOT, _git_paths(), pages, ignored)
    for problem in found:
        print(f"  {problem}", file=sys.stderr)
    if found:
        print(
            f"check-promotion-release-scope: FAILED; see {scope_io.IGNORE_FILE} files and "
            f"{scope_io.POLICY_PATH}", file=sys.stderr)
        return 1
    print("check-promotion-release-scope: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())