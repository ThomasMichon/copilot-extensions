"""Main release scope guard contracts, independent of the live tree."""
from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "release_scope_guard", Path(__file__).with_name("check-promotion-release-scope.py"))
assert SPEC is not None and SPEC.loader is not None
guard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(guard)


def _repo(root: Path, readme: str) -> None:
    (root / "tools").mkdir()
    (root / "tools/promotion-release-scope.json").write_text(json.dumps({
        "schema": "copilot-extensions.promotion-release-scope/v1",
        "release_roots": ["README.md", "docs", "tools"],
        "excluded": {
            "docs/notes": "Dev only.", "efforts": "Dev only.",
            "tools/promotion_unit_tests/test_private.py": "Dev only.",
        },
    }), encoding="utf-8")
    (root / "tools/promotion_unit_tests").mkdir()
    for name in ("test_a.py", "test_private.py"):
        (root / "tools/promotion_unit_tests" / name).write_text("", encoding="utf-8")
    (root / "README.md").write_text(readme, encoding="utf-8")


def test_reports_unclassified_entries_unreleased_sources_and_links(tmp_path: Path) -> None:
    _repo(tmp_path, "[guide](docs/guide.md)\n[notes](docs/notes/plan.md)\n"
          "[effort](efforts/plan.md#plan)\n[dev](https://github.com/o/r/blob/dev/efforts/plan.md)\n")
    found = guard.problems(tmp_path, ["README.md", "efforts/plan.md", "new/x"], ("README.md",))
    assert found == [
        "unclassified top-level entry: new",
        "promotion unit source is not released to Main: tools/promotion_unit_tests/test_private.py",
        "README.md links into a path Main does not release; use its Dev URL: docs/notes/plan.md",
        "README.md links into a path Main does not release; use its Dev URL: efforts/plan.md#plan",
    ]


def test_a_classified_tree_passes(tmp_path: Path) -> None:
    _repo(tmp_path, "[guide](docs/guide.md)\n")
    (tmp_path / "tools/promotion_unit_tests/test_private.py").unlink()
    assert guard.problems(tmp_path, ["README.md", "efforts/x", "tools/y"], ("README.md",)) == []

def _git_repo(root: Path, files: dict[str, str]) -> tuple[list[str], set[str]]:
    for relative, text in files.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text(text, encoding="utf-8")

    def git(*args: str) -> list[str]:
        output = subprocess.run(
            ["git", "-c", "init.defaultBranch=dev", *args], cwd=root, check=True, capture_output=True,
        ).stdout.decode("utf-8")
        return [path for path in output.split("\0") if path]

    git("init", "-q")
    git("add", "-A")
    ignored = git("ls-files", "-z", "--cached", "--ignored", "--exclude-per-directory=.promotionignore")
    return git("ls-files", "-z"), set(ignored)


_IGNORE_FILES = {
    ".promotionignore": (
        "# Dev only until named.\n/*\n\n# Released.\n!/.github\n!/.promotionignore\n!/plugins\n!/tools\n\n"
        "# Planning.\n/efforts\n\n# Vendored tests.\n/*/*/libs/*/tests\n\n# Caches anywhere.\n"
        "__pycache__\n*.py?\n.cache\n"),
    "plugins/.promotionignore": "# Plugin suites.\n/*/tests\n",
    "plugins/keep/.promotionignore": "# This suite ships.\n!/tests\n",
    "plugins/a/tests/.promotionignore": "# Cannot re-include under an excluded directory.\n!keep.py\n",
    "tools/.promotionignore": (
        "# Fixtures at any depth.\n**/fixtures/*.json\n!/x/fixtures/kept.json\n\n# Build outputs.\n"
        "/build/**\n\n# Middle globstar.\n/deep/**/gen\n\n# Single character.\n/data/v?.csv\n"),
}
_PATHS = (
    "plugins/a/src/main.py", "plugins/a/tests/test_a.py", "plugins/a/tests/keep.py",
    "plugins/a/testsuite/x.py", "plugins/keep/tests/test_k.py", "plugins/b/libs/ssh/tests/t.py",
    "plugins/b/libs/ssh/src/s.py", "tools/a/__pycache__/m.cpython-311.pyc", "tools/m.pyc", "tools/m.py",
    "tools/fixtures/a.json", "tools/x/y/fixtures/b.json", "tools/x/fixtures/kept.json",
    "tools/fixtures/a.txt", "tools/build/x/y.txt", "tools/deep/gen/a.py", "tools/deep/p/q/gen/b.py",
    "tools/deep/p/generated.py", "tools/data/v1.csv", "tools/data/v10.csv", "tools/.cache/c",
    "efforts/x/README.md", "brand-new/x.py", ".github/workflows/ci.yml",
)


def test_promotionignore_reader_matches_git(tmp_path: Path) -> None:
    tracked, ignored = _git_repo(tmp_path, {**_IGNORE_FILES, **{path: "x\n" for path in _PATHS}})
    assert len(ignored) > 10 and len(tracked) - len(ignored) > 10
    assert guard.ignore_problems(tmp_path, tracked, ignored) == []


def test_promotionignore_problems_are_reported(tmp_path: Path) -> None:
    files = {
        **_IGNORE_FILES, **{path: "x\n" for path in _PATHS},
        "tools/promotion-release-scope.json": json.dumps({
            "schema": "copilot-extensions.promotion-release-scope/v1",
            "release_roots": [".github", ".promotionignore", "plugins", "tools"],
            "excluded": {"efforts": "Dev only."},
        }),
    }
    tracked, ignored = _git_repo(tmp_path, files)
    found = guard.ignore_problems(tmp_path, tracked, ignored)
    disagree = ".promotionignore files and tools/promotion-release-scope.json disagree about "
    assert f"{disagree}tools/m.pyc" in found and f"{disagree}plugins/a/tests/test_a.py" in found
    assert not [problem for problem in found if not problem.startswith(disagree)]
    assert not [problem for problem in found if "plugins/a/src/main.py" in problem]
    root_rules = (tmp_path / ".promotionignore").read_text(encoding="utf-8")
    (tmp_path / ".promotionignore").write_text(root_rules + "\n# Control.\n/.github/workflows\n")
    (tmp_path / ".github/x/.promotionignore").parent.mkdir(parents=True)
    (tmp_path / ".github/x/.promotionignore").write_text("/unexplained\n")
    tracked, ignored = _git_repo(tmp_path, {})
    assert guard.ignore_problems(tmp_path, tracked, ignored) == [
        ".github/x/.promotionignore: the Main-owned .github takes no .promotionignore",
        ".github/x/.promotionignore:1: start each pattern block with a '#' reason line",
    ]
    (tmp_path / ".github/x/.promotionignore").unlink()
    tracked, ignored = _git_repo(tmp_path, {})
    assert "Main-owned control paths cannot be excluded: .github/workflows/ci.yml" in guard.ignore_problems(
        tmp_path, tracked, ignored)
    (tmp_path / ".promotionignore").unlink()
    assert guard.ignore_problems(tmp_path, tracked, ignored) == [
        ".promotionignore is missing at the repository root"]
