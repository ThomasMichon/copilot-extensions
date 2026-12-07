"""Main's consumption-side release scope: policy admission and index projection."""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

import promotion_release_scope as scope_io


def _policy(**overrides: Any) -> dict[str, Any]:
    policy: dict[str, Any] = {
        "schema": scope_io.SCHEMA,
        "release_roots": ["plugins", "tools", "README.md"],
        "excluded": {"efforts": "planning", "plugins/agent-bridge/contract": "evidence"},
    }
    policy.update(overrides)
    return policy


def _patterns(patterns: dict[str, str] | None = None) -> dict[str, Any]:
    return {
        "schema": scope_io.PATTERNS_SCHEMA,
        "excluded_patterns": patterns if patterns is not None else {
            "*/libs/*/tests": "vendored tests", "*/*/libs/*/tests": "vendored tests"},
    }


def test_projection_keeps_release_roots_and_drops_excluded_and_unclassified() -> None:
    scope = scope_io.parse_scope(_policy())
    tracked = [
        "README.md", "tools/promote_release.py", "plugins/agent-bridge/src/main.py",
        "plugins/agent-bridge/contract/registry.json", "plugins/agent-bridge/contractual.md",
        "efforts/active/x/README.md", "brand-new-root/build.py",
    ]
    assert scope_io.removed_paths(scope, tracked) == [
        "brand-new-root/build.py", "efforts/active/x/README.md",
        "plugins/agent-bridge/contract/registry.json",
    ]
    assert scope.unclassified(tracked) == ["brand-new-root"]


def test_patterns_drop_vendored_library_tests_but_keep_canonical_and_plugin_tests() -> None:
    scope = dataclasses.replace(
        scope_io.parse_scope(
            _policy(release_roots=[".github", "libs", "plugins", "tools", "worktree-manager"])),
        excluded_patterns=scope_io.parse_patterns(_patterns()))
    tracked = [
        "libs/ssh/tests/test_a.py", "libs/ssh/src/ssh/a.py",
        "plugins/agent-ssh/libs/ssh/src/ssh/a.py", "plugins/agent-ssh/libs/ssh/tests/test_a.py",
        "plugins/agent-ssh/libs/ssh/tests", "plugins/agent-ssh/tests/test_b.py",
        "plugins/agent-ssh/libs/ssh/testsuite/x.py", "worktree-manager/libs/ssh/tests/data/x.json",
        "tools/libs/x/tests/a.py", ".github/libs/x/tests/a.yml",
    ]
    assert scope_io.removed_paths(scope, tracked) == [
        "plugins/agent-ssh/libs/ssh/tests", "plugins/agent-ssh/libs/ssh/tests/test_a.py",
        "tools/libs/x/tests/a.py", "worktree-manager/libs/ssh/tests/data/x.json",
    ]


@pytest.mark.parametrize("patterns, message", [
    ({"*/libs/*/tests": " "}, "review reason"),
    ({"plugins/a*/tests": "x"}, "whole path segment"),
    ({"plugins/**/tests": "x"}, "whole path segment"),
    ({"plugins/*": "x"}, "literal segment"),
    ({".github/*/x": "x"}, "Main-owned control"),
])
def test_ambiguous_or_unsafe_patterns_are_refused(patterns: dict[str, str], message: str) -> None:
    with pytest.raises(scope_io.ReleaseScopeError, match=message):
        scope_io.parse_patterns(_patterns(patterns))


def test_primary_policy_keeps_the_v1_shape_installed_readers_accept(tmp_path: Path) -> None:
    """An installed Manager packages its own reader; patterns must not change the primary file."""
    (tmp_path / "tools").mkdir()
    (tmp_path / scope_io.POLICY_PATH).write_text(json.dumps(_policy()), encoding="utf-8")
    assert scope_io.SCHEMA == "copilot-extensions.promotion-release-scope/v1"
    with pytest.raises(scope_io.ReleaseScopeError, match="exactly schema, release_roots and excluded"):
        scope_io.parse_scope({**_policy(), "excluded_patterns": {}})
    without = scope_io.load_policy(tmp_path)
    assert without is not None and without.excluded_patterns == ()
    (tmp_path / scope_io.PATTERNS_PATH).write_text(json.dumps(_patterns()), encoding="utf-8")
    combined = scope_io.load_policy(tmp_path)
    assert combined is not None and combined.excluded == without.excluded
    assert combined.excluded_patterns == (("*", "*", "libs", "*", "tests"), ("*", "libs", "*", "tests"))


@pytest.mark.parametrize("overrides, message", [
    ({"excluded": {"plugins": "both"}}, "both released and excluded"),
    ({"excluded": {".github/workflows": "control"}}, "Main-owned control"),
    ({"excluded": {"efforts": " "}}, "review reason"),
    ({"release_roots": ["plugins/agent-bridge"]}, "top-level"),
    ({"release_roots": ["../outside"]}, "repository-relative"),
    ({"schema": "other"}, "unsupported"),
])
def test_ambiguous_or_unsafe_policies_are_refused(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(scope_io.ReleaseScopeError, match=message):
        scope_io.parse_scope(_policy(**overrides))


def test_index_projection_removes_out_of_scope_entries(tmp_path: Path) -> None:
    (tmp_path / "tools").mkdir()
    (tmp_path / scope_io.POLICY_PATH).write_text(json.dumps(_policy()), encoding="utf-8")
    (tmp_path / scope_io.PATTERNS_PATH).write_text(json.dumps(_patterns()), encoding="utf-8")
    calls: list[tuple[list[str], str | None]] = []

    def git(args: list[str], *, cwd: Path, input_text: str | None = None) -> str:
        assert cwd == tmp_path
        calls.append((args, input_text))
        return ("README.md\0efforts/a.md\0plugins/agent-bridge/contract/x.json\0tools/a.py\0"
                "plugins/x/libs/y/tests/t.py")

    removed = ["efforts/a.md", "plugins/agent-bridge/contract/x.json", "plugins/x/libs/y/tests/t.py"]
    assert scope_io.project_index(tmp_path, git) == removed
    assert calls[1] == (
        ["update-index", "-z", "--force-remove", "--stdin"], "".join(f"{path}\0" for path in removed),
    )


def test_tree_without_a_policy_is_not_projected(tmp_path: Path) -> None:
    def git(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("no policy means no index change")

    assert scope_io.project_index(tmp_path, git) == []



def _ignore(root: Path, files: dict[str, str]) -> scope_io.IgnoreScope:
    for relative, text in files.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text(text, encoding="utf-8")
    return scope_io.IgnoreScope(root)


def test_promotionignore_follows_gitignore_precedence(tmp_path: Path) -> None:
    scope = _ignore(tmp_path, {
        ".promotionignore": (
            "# Dev only until named.\n/*\n\n# Released.\n!/plugins\n!/tools\n!/.github\n\n"
            "# Planning.\n/efforts\n\n# Vendored tests.\n/*/*/libs/*/tests\n\n# Caches anywhere.\n"
            "__pycache__\n*.py?\n"),
        "plugins/.promotionignore": "# Plugin suites.\n/*/tests\n",
        "plugins/keep/.promotionignore": "# This suite ships.\n!/tests\n",
        "plugins/a/tests/.promotionignore": "# Cannot re-include under an excluded directory.\n!keep.py\n",
        "tools/.promotionignore": (
            "# Fixtures at any depth below tools.\n**/fixtures/*.json\n!/x/fixtures/kept.json\n\n"
            "# Build outputs.\n/build/**\n"),
    })
    expected = {
        "plugins/a/src/main.py": True, "plugins/a/tests/test_a.py": False,
        "plugins/a/tests/keep.py": False, "plugins/a/testsuite/x.py": True,
        "plugins/keep/tests/test_k.py": True, "plugins/b/libs/ssh/tests/t.py": False,
        "plugins/b/libs/ssh/src/s.py": True, "tools/a/__pycache__/m.cpython-311.pyc": False,
        "tools/m.pyc": False, "tools/m.py": True, "tools/fixtures": True,
        "tools/fixtures/a.json": False, "tools/x/y/fixtures/b.json": False,
        "tools/x/fixtures/kept.json": True, "tools/fixtures/a.txt": True,
        "tools/build": True, "tools/build/x/y.txt": False, "efforts/x/README.md": False,
        "brand-new/x.py": False, ".github/x/__pycache__/y.pyc": True,
    }
    assert {path: scope.released(path) for path in expected} == expected
    excluding = scope.excluding_rule("plugins/a/tests/keep.py")
    assert excluding is not None and excluding.source == "plugins/.promotionignore:2"
    assert scope.unclassified(["plugins/x", "efforts/y", "brand-new/z", ".github/w"]) == ["brand-new"]


@pytest.mark.parametrize("text, message", [
    ("/efforts\n", "reason line"),
    ("# Reason.\n/a\n\n/b\n", "reason line"),
    ("#\n/a\n", "reason line"),
    ("# Reason.\n/tests/\n", "trailing '/'"),
    ("# Reason.\n/[ab]\n", "character classes"),
    ("# Reason.\n\\#x\n", "escapes"),
    ("# Reason.\n/a** \n", "trailing whitespace"),
    ("# Reason.\n/a**/b\n", "whole path segment"),
    ("# Reason.\n/a/../b\n", "not a relative path"),
    ("# Reason.\n!\n", "not supported"),
])
def test_promotionignore_refuses_unsupported_or_unexplained_patterns(text: str, message: str) -> None:
    with pytest.raises(scope_io.ReleaseScopeError, match=message):
        scope_io.parse_ignore(text, "x/.promotionignore")


def test_promotionignore_must_be_a_regular_file(tmp_path: Path) -> None:
    (tmp_path / "plugins/.promotionignore").mkdir(parents=True)
    with pytest.raises(scope_io.ReleaseScopeError, match="regular file"):
        scope_io.IgnoreScope(tmp_path).released("plugins/a.py")


def test_load_scope_selects_promotionignore_and_holds_it_to_the_json_policy(tmp_path: Path) -> None:
    (tmp_path / "tools").mkdir()
    (tmp_path / scope_io.POLICY_PATH).write_text(json.dumps(_policy()), encoding="utf-8")
    assert isinstance(scope_io.load_scope(tmp_path), scope_io.ReleaseScope)
    agreeing = (
        "# Dev only until named.\n/*\n\n# Released.\n!/plugins\n!/tools\n!/README.md\n\n"
        "# Planning.\n/efforts\n\n# Evidence.\n/plugins/agent-bridge/contract\n")
    (tmp_path / scope_io.IGNORE_FILE).write_text(agreeing, encoding="utf-8")
    checked = scope_io.load_scope(tmp_path)
    assert isinstance(checked, scope_io.CheckedScope)
    tracked = ["README.md", "efforts/a.md", "plugins/agent-bridge/contract/x.json", "tools/a.py", "new/b"]
    assert scope_io.removed_paths(checked, tracked) == [
        "efforts/a.md", "new/b", "plugins/agent-bridge/contract/x.json"]
    assert checked.unclassified(tracked) == ["new"]
    (tmp_path / "tools" / scope_io.IGNORE_FILE).write_text("# Drift.\n/a.py\n", encoding="utf-8")
    drifted = scope_io.load_scope(tmp_path)
    assert drifted is not None
    with pytest.raises(scope_io.ReleaseScopeError, match="disagree about tools/a.py"):
        drifted.released("tools/a.py")
    (tmp_path / scope_io.IGNORE_FILE).write_text(agreeing.replace("!/README.md\n", ""), encoding="utf-8")
    renamed = scope_io.load_scope(tmp_path)
    assert renamed is not None
    with pytest.raises(scope_io.ReleaseScopeError, match="classify top-level entries differently"):
        renamed.unclassified(["README.md"])
    (tmp_path / scope_io.POLICY_PATH).unlink()
    assert isinstance(scope_io.load_scope(tmp_path), scope_io.IgnoreScope)
    assert scope_io.omits(tmp_path, "efforts/plan.md")
