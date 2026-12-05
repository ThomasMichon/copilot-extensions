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
_FRONTMATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)(.*)\Z", re.DOTALL)
_FIELD = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*)$")
_MARKDOWN_LINK = re.compile(r"\]\([^)]*\)")
_BLOCK_SCALARS = {"", "|", ">", "|-", ">-", "|+", ">+"}
_NON_STRING_PLAIN = re.compile(
    r"(?i)^(?:true|false|yes|no|on|off|y|n|null|~|[-+]?(?:\d[\d_]*)?\.?\d+(?:e[-+]?\d+)?|[-+]?\.(?:inf|nan))$"
)
_PLAIN_INDICATORS = "[]{}&*!|>%@`#,'\""


def _string_value(key: str, value: str) -> tuple[str | None, str | None]:
    """Return (string value, error) for a single-line YAML string scalar.

    Accepts a quoted scalar or a plain scalar from the safe subset that YAML
    reads unambiguously as a string.
    """
    if value in _BLOCK_SCALARS:
        return None, f"{key!r} must be a non-empty single-line string"
    if value[0] in "\"'":
        quote = value[0]
        inner = value[1:-1]
        unescaped = inner.replace("''", "") if quote == "'" else re.sub(r"\\.", "", inner)
        if len(value) < 2 or value[-1] != quote or quote in unescaped:
            return None, f"{key!r} has an unterminated or malformed quoted string"
        if not inner.strip():
            return None, f"{key!r} must be a non-empty single-line string"
        return inner, None
    if _NON_STRING_PLAIN.match(value):
        return None, f"{key!r} must be a string, got non-string YAML value {value!r}; quote it"
    if (
        value[0] in _PLAIN_INDICATORS
        or value[:2] in {"- ", "? ", ": "}
        or ": " in value
        or value.endswith(":")
        or " #" in value
    ):
        return None, f"{key!r} is not a plain YAML string; quote it"
    return value, None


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

    description = None
    if "description" not in fields:
        errors.append("missing required 'description'")
    else:
        description, error = _string_value("description", fields["description"])
        if error:
            errors.append(error)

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

    if "globs" in fields:
        if fields["globs"].startswith("["):
            errors.append("'globs' must be a single-line comma-separated string")
        else:
            _, error = _string_value("globs", fields["globs"])
            if error:
                errors.append(error)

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
    opt_in = _VALID.replace("Standing policy.", '"Opt-in: strict style."')
    assert rule_errors(opt_in.replace("alwaysApply: true", "alwaysApply: false")) == []
    assert rule_errors(_VALID.replace("---\n\nBody.\n", "---")) != []
    assert rule_errors(_VALID.replace("\n\nBody.\n", "\nBody.")) == []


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
        (_VALID.replace("\n---\n\n", "\n---not-a-delimiter\n\n", 1), "missing '---' frontmatter"),
        (_VALID.replace("Standing policy.", "true"), "non-string YAML value"),
        (_VALID.replace("Standing policy.", "42"), "non-string YAML value"),
        (_VALID.replace("Standing policy.", "Opt-in: strict style."), "not a plain YAML string"),
        (_VALID.replace("Standing policy.", "policy # note"), "not a plain YAML string"),
        (_VALID.replace("Standing policy.", '"unterminated'), "malformed quoted"),
        (_VALID.replace("---\n\n", "globs: false\n---\n\n", 1), "non-string YAML value"),
        (_VALID.replace("---\n\n", 'globs: ""\n---\n\n', 1), "'globs' must be a non-empty"),
    ],
)
def test_invalid_rule_is_reported(text: str, expected: str) -> None:
    assert any(expected in error for error in rule_errors(text)), rule_errors(text)
