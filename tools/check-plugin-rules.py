#!/usr/bin/env python3
"""Validate shipped plugin rules (``plugins/*/rules/*.mdc``).

Copilot CLI skips a rule with invalid frontmatter after only a warning, and a
rule without ``alwaysApply: true`` stays disabled until a user enables it. Both
fail silently at session start, so this guard validates every shipped rule
against the contract in the customizing-copilot
``skills/authoring-skills/references/plugin-rules.md`` reference:

  1. Frontmatter is a leading ``---`` block whose closing ``---`` stands alone.
  2. Only the known keys, in canonical single-line form.
  3. ``description`` is a non-empty YAML string from a safe canonical subset.
  4. ``alwaysApply`` is an explicit bare boolean; ``false`` only for rules
     whose description says ``Opt-in``.
  5. ``globs``, when present, is a single-line string.
  6. A non-empty body without Markdown links.
  7. Declared rule directories stay inside the plugin and hold only ``*.mdc``.

Usage:
  python tools/check-plugin-rules.py

Exit 0 = all clear, 1 = at least one violation. Stdlib-only.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PLUGINS_DIR = REPO / "plugins"

_KNOWN_KEYS = {"description", "alwaysApply", "globs"}
_FRONTMATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)(.*)\Z", re.DOTALL)
_FIELD = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*)$")
_MARKDOWN_LINK = re.compile(r"\]\([^)]*\)")
_BLOCK_SCALARS = {"", "|", ">", "|-", ">-", "|+", ">+"}
_NON_STRING_PLAIN = re.compile(
    r"(?i)^(?:true|false|yes|no|on|off|y|n|null|~"
    r"|[-+]?0x[0-9a-f_]+|[-+]?0o[0-7_]+|[-+]?0b[01_]+"
    r"|[-+]?\d[\d_]*(?::[0-5]?\d)+(?:\.[\d_]*)?"
    r"|[-+]?(?:\d[\d_]*\.?[\d_]*|\.\d[\d_]*)(?:e[-+]?\d+)?"
    r"|[-+]?\.(?:inf|nan))$"
)
_PLAIN_INDICATORS = "[]{}&*!|>%@`#,'\""


def _string_value(key: str, value: str) -> tuple[str | None, str | None]:
    """Return (string value, error) for a single-line YAML string scalar.

    Accepts a single-quoted scalar, a double-quoted scalar without backslash
    escapes, or a plain scalar that YAML reads unambiguously as a string.
    """
    if value in _BLOCK_SCALARS:
        return None, f"{key!r} must be a non-empty single-line string"
    if value[0] in "\"'":
        quote = value[0]
        inner = value[1:-1]
        if quote == '"' and "\\" in inner:
            return None, f"{key!r} uses a backslash escape; use single quotes instead"
        unescaped = inner.replace("''", "") if quote == "'" else inner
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


class ManifestReadError(ValueError):
    """A plugin manifest could not be read as UTF-8."""


def declared_rule_dirs(plugin_root: Path) -> list[Path]:
    """Rule directories a plugin loads: its ``plugin.json`` ``rules`` paths,
    else the default ``rules/``."""
    manifest = plugin_root / "plugin.json"
    declared = None
    if manifest.is_file():
        try:
            content = manifest.read_text(encoding="utf-8")
        except (UnicodeError, OSError) as read_error:
            raise ManifestReadError(str(read_error)) from read_error
        declared = json.loads(content).get("rules")
    if not declared:
        return [plugin_root / "rules"]
    if isinstance(declared, str):
        entries = [declared]
    elif isinstance(declared, dict):
        entries = [value for value in declared.values() if isinstance(value, str)]
    else:
        entries = [value for value in declared if isinstance(value, str)]
    return [plugin_root / entry for entry in entries]


def plugin_roots(plugins_dir: Path = PLUGINS_DIR) -> list[Path]:
    return sorted(path.parent for path in plugins_dir.glob("*/plugin.json"))


def _plugin_rules(plugin_root: Path) -> list[Path]:
    rules: list[Path] = []
    for rule_dir in declared_rule_dirs(plugin_root):
        if rule_dir.is_dir():
            rules.extend(sorted(rule_dir.glob("*.mdc")))
    return rules


def shipped_rules(plugins_dir: Path = PLUGINS_DIR) -> list[Path]:
    return [rule for plugin_root in plugin_roots(plugins_dir) for rule in _plugin_rules(plugin_root)]


def layout_errors(plugin_root: Path) -> list[str]:
    """Rule directories must stay inside the plugin and hold only rules."""
    errors: list[str] = []
    resolved_root = plugin_root.resolve()
    for rule_dir in declared_rule_dirs(plugin_root):
        if not rule_dir.resolve().is_relative_to(resolved_root):
            errors.append(f"{rule_dir}: rule directory escapes the plugin root")
            continue
        if not rule_dir.is_dir():
            continue
        for path in rule_dir.iterdir():
            if path.is_file() and path.suffix != ".mdc":
                errors.append(f"{path}: only *.mdc files are loaded as rules")
            elif path.suffix == ".mdc" and not path.resolve().is_relative_to(rule_dir.resolve()):
                errors.append(f"{path}: rule resolves outside its rule directory")
    return errors


def main() -> int:
    failures: list[str] = []
    rules: list[Path] = []
    for plugin_root in plugin_roots():
        try:
            failures.extend(layout_errors(plugin_root))
            rules.extend(_plugin_rules(plugin_root))
        except (json.JSONDecodeError, ManifestReadError) as decode_error:
            manifest = (plugin_root / "plugin.json").relative_to(REPO).as_posix()
            category = (
                "invalid JSON" if isinstance(decode_error, json.JSONDecodeError)
                else "unreadable manifest"
            )
            failures.append(f"{manifest}: {category}: {decode_error}")
    for rule in rules:
        for error in rule_errors(rule.read_text(encoding="utf-8")):
            failures.append(f"{rule.relative_to(REPO).as_posix()}: {error}")
    budget_file = REPO / "tools" / "launch-context-budget.json"
    if budget_file.is_file():
        tools_dir = str(Path(__file__).resolve().parent)
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        import check_launch_context_budget

        failures.extend(check_launch_context_budget.check_repo(REPO, budget_file))
    for failure in failures:
        print(f"ERROR {failure}")
    print(f"check-plugin-rules: {len(failures)} error(s) across {len(rules)} rule(s).")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
