"""Every shipped plugin rule (``rules/*.mdc``) loads as intended.

Copilot CLI skips a rule with invalid frontmatter after only a warning, and a
rule without ``alwaysApply: true`` stays disabled until a user enables it. Both
fail silently at session start, so this validates every shipped rule against
the contract in
``skills/authoring-skills/references/plugin-rules.md``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
_PLUGINS_DIR = REPO / "plugins"
_KNOWN_KEYS = {"description", "alwaysApply", "globs"}
_FRONTMATTER = re.compile(r"^---\r?\n(.*?)\r?\n---\r?\n?(.*)$", re.DOTALL)
_FIELD = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*)$")
_MARKDOWN_LINK = re.compile(r"\]\([^)]*\)")
_BLOCK_SCALARS = {"", "|", ">", "|-", ">-", "|+", ">+"}


def rule_errors(text: str) -> list[str]:
    """Return contract violations for one rule file's text."""
    match = _FRONTMATTER.match(text)
    if not match:
        return ["missing '---' frontmatter block"]
    frontmatter, body = match.groups()
    errors: list[str] = []
    fields: dict[str, str] = {}
    for line in frontmatter.splitlines():
        if not line.strip():
            continue
        field = _FIELD.match(line)
        if not field:
            errors.append(f"non-canonical frontmatter line: {line!r}")
            continue
        key, value = field.group(1), field.group(2).strip()
        if key in fields:
            errors.append(f"duplicate key {key!r}")
        fields[key] = value

    for key in sorted(set(fields) - _KNOWN_KEYS):
        errors.append(f"unknown key {key!r}")

    description = fields.get("description")
    if description is None:
        errors.append("missing required 'description'")
    elif description in _BLOCK_SCALARS:
        errors.append("'description' must be a non-empty single-line string")

    always_apply = fields.get("alwaysApply")
    if always_apply is None:
        errors.append("'alwaysApply' must be explicit; absent means disabled")
    elif always_apply == "false":
        if "opt-in" not in (description or "").lower():
            errors.append(
                "'alwaysApply: false' leaves the rule disabled until a user "
                "enables it; use true, or say 'Opt-in' in the description"
            )
    elif always_apply != "true":
        errors.append(f"'alwaysApply' must be a bare boolean, got {always_apply!r}")

    globs = fields.get("globs")
    if globs is not None and (globs in _BLOCK_SCALARS or globs.startswith("[")):
        errors.append("'globs' must be a single-line comma-separated string")

    if not body.strip():
        errors.append("empty rule body")
    if _MARKDOWN_LINK.search(body):
        errors.append("Markdown link in body; use backtick code spans")
    return errors


def _declared_rule_dirs(plugin_root: Path) -> list[Path]:
    manifest = plugin_root / "plugin.json"
    declared = None
    if manifest.is_file():
        declared = json.loads(manifest.read_text(encoding="utf-8")).get("rules")
    if not declared:
        return [plugin_root / "rules"]
    if isinstance(declared, str):
        entries = [declared]
    elif isinstance(declared, dict):
        entries = [value for value in declared.values() if isinstance(value, str)]
    else:
        entries = [value for value in declared if isinstance(value, str)]
    return [plugin_root / entry for entry in entries]


def _plugin_roots() -> list[Path]:
    return sorted(path.parent for path in _PLUGINS_DIR.glob("*/plugin.json"))


def _shipped_rules() -> list[Path]:
    rules: list[Path] = []
    for plugin_root in _plugin_roots():
        for rule_dir in _declared_rule_dirs(plugin_root):
            if rule_dir.is_dir():
                rules.extend(sorted(rule_dir.glob("*.mdc")))
    return rules


@pytest.mark.parametrize(
    "rule",
    _shipped_rules(),
    ids=lambda path: path.relative_to(_PLUGINS_DIR).as_posix(),
)
def test_shipped_rule_meets_contract(rule: Path) -> None:
    assert rule_errors(rule.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    "plugin_root", _plugin_roots(), ids=lambda path: path.name
)
def test_rule_dirs_stay_inside_plugin_and_hold_only_rules(plugin_root: Path) -> None:
    resolved_root = plugin_root.resolve()
    for rule_dir in _declared_rule_dirs(plugin_root):
        assert rule_dir.resolve().is_relative_to(resolved_root), rule_dir
        if not rule_dir.is_dir():
            continue
        stray = [
            path.name
            for path in rule_dir.iterdir()
            if path.is_file() and path.suffix != ".mdc"
        ]
        assert stray == [], f"{rule_dir}: only *.mdc files are loaded as rules"
        for rule in rule_dir.glob("*.mdc"):
            assert rule.resolve().is_relative_to(rule_dir.resolve()), rule


_VALID = "---\ndescription: Standing policy.\nalwaysApply: true\n---\n\nBody.\n"


def test_valid_rule_passes() -> None:
    assert rule_errors(_VALID) == []
    assert rule_errors(_VALID.replace("---\n\n", 'globs: "src/**, docs/**"\n---\n\n', 1)) == []
    opt_in = _VALID.replace("Standing policy.", "Opt-in: strict style.")
    assert rule_errors(opt_in.replace("alwaysApply: true", "alwaysApply: false")) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Body only.\n", "missing '---' frontmatter"),
        (_VALID.replace("description: Standing policy.\n", ""), "missing required 'description'"),
        (_VALID.replace("Standing policy.", ">-\n  folded"), "non-canonical"),
        (_VALID.replace("alwaysApply: true\n", ""), "must be explicit"),
        (_VALID.replace("alwaysApply: true", "alwaysApply: false"), "leaves the rule disabled"),
        (_VALID.replace("alwaysApply: true", 'alwaysApply: "true"'), "bare boolean"),
        (_VALID.replace("---\n\n", "globs: [a, b]\n---\n\n", 1), "'globs' must be"),
        (_VALID.replace("---\n\n", "apply: always\n---\n\n", 1), "unknown key 'apply'"),
        (_VALID.replace("Body.", "See [docs](docs/x.md)."), "Markdown link"),
    ],
)
def test_invalid_rule_is_reported(text: str, expected: str) -> None:
    assert any(expected in error for error in rule_errors(text)), rule_errors(text)
