"""Every shipped plugin rule (``rules/*.mdc``) loads as intended.

The validator lives in ``tools/check-plugin-rules.py`` (run by CI); these
tests cover its contract and apply it to every shipped rule. See
``skills/authoring-skills/references/plugin-rules.md``.
"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location(
    "check_plugin_rules", REPO / "tools" / "check-plugin-rules.py"
)
assert _spec is not None and _spec.loader is not None
checker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(checker)
rule_errors = checker.rule_errors


@pytest.mark.parametrize(
    "plugin",
    json.loads((REPO / ".github/plugin/marketplace.json").read_text(encoding="utf-8"))["plugins"],
    ids=lambda plugin: plugin["name"],
)
def test_each_enabled_plugin_advertises_its_own_entrypoint(plugin: dict[str, str]) -> None:
    root = REPO / plugin["source"]
    bodies = []
    for rule in checker._plugin_rules(root):
        header, body = rule.read_text(encoding="utf-8").split("\n---\n", 1)
        if "alwaysApply: true" in header.splitlines():
            bodies.append(body)
    assert bodies, f"No always-on guidance for {plugin['name']}"
    bodies = [body for body in bodies if re.search(r"\bprefer\b", body, re.IGNORECASE)]
    assert bodies, f"No guidance on when to prefer {plugin['name']}"
    invocation = root / "payload-invocation.json"
    scripts: list[str] = []
    if invocation.is_file():
        payload = json.loads(invocation.read_text(encoding="utf-8"))
        scripts = [entry["command"] for entry in payload.get("commands", [payload])]
        assert scripts
    elif plugin["name"] == "agent-remote-driver":
        # The independent Session Host application, not the connector, installs this CLI.
        scripts = ["agent-remote-driver"]
    elif plugin["name"] == "budget-guidance":
        assert (root / "extensions/budget-guidance/extension.mjs").is_file()
        assert any("`budget_guidance_session_quota`" in body for body in bodies)
        return
    if scripts:
        for name in scripts:
            assert any("PATH" in body and re.search(rf"`{re.escape(name)}(?:`| )", body)
                       for body in bodies), f"Missing PATH hint for {name}"
    else:
        skills = [path.parent.name for path in (root / "skills").glob("*/SKILL.md")]
        assert any(f"`{name}`" in body for name in skills for body in bodies), (
            f"Missing skill hint for {plugin['name']}"
        )


def test_suite_discovery_keeps_distinct_routes_and_a_bounded_footprint() -> None:
    for plugin, hints in {
        "agent-worktrees": ("related list", "related resolve", "get execution-identity"),
        "agent-pull-requests": (
            "research --worktrees-command", "create --title", "status --json", "wait --since", "merge --now",
        ),
        "agent-machines": ("agent-machines plan", "doctor"),
        "agent-bridge": ("machines", "list --fleet", "send"),
        "agent-dispatch": ("tasks", "card show"),
        "agent-codespaces": ("list", "status"),
        "agent-containers": ("leases",),
        "agent-index": ("status", "search"),
        "agent-logger": ("read-session-digest", "doctor"),
        "agent-mcp": ("status", "diagnose"),
        "agent-ssh": ("session-snapshot", "doctor"),
        "agent-vault": ("which", "curl --"),
    }.items():
        pointer = checker.PLUGINS_DIR / plugin / "rules" / "session-guidance.mdc"
        body = pointer.read_text(encoding="utf-8").split("\n---\n", 1)[1]
        assert all(hint in body for hint in hints), plugin
    # Count normalized source, not a model-specific token estimate.
    total = sum(len(path.read_text(encoding="utf-8").encode()) for path in checker.shipped_rules())
    assert total <= 30 * 1024, f"{total} rule bytes; move procedures to the owning skills"


@pytest.mark.parametrize(
    "rule",
    checker.shipped_rules(),
    ids=lambda path: path.relative_to(checker.PLUGINS_DIR).as_posix(),
)
def test_shipped_rule_meets_contract(rule: Path) -> None:
    assert rule_errors(rule.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("plugin_root", checker.plugin_roots(), ids=lambda path: path.name)
def test_rule_dirs_stay_inside_plugin_and_hold_only_rules(plugin_root: Path) -> None:
    assert checker.layout_errors(plugin_root) == []


def test_layout_rejects_escaping_dirs_and_stray_files(tmp_path: Path) -> None:
    plugin = tmp_path / "p"
    (plugin / "rules").mkdir(parents=True)
    (plugin / "rules" / "notes.md").write_text("x", encoding="utf-8")
    (plugin / "plugin.json").write_text('{"rules": ["rules", "../elsewhere"]}', encoding="utf-8")
    errors = checker.layout_errors(plugin)
    assert any("escapes the plugin root" in e for e in errors), errors
    assert any("only *.mdc" in e for e in errors), errors


_VALID = "---\ndescription: Standing policy.\nalwaysApply: true\n---\n\nBody.\n"


def test_valid_rule_passes() -> None:
    assert rule_errors(_VALID) == []
    assert rule_errors(_VALID.replace("---\n\n", 'globs: "src/**, docs/**"\n---\n\n', 1)) == []
    opt_in = _VALID.replace("Standing policy.", '"Opt-in: strict style."')
    assert rule_errors(opt_in.replace("alwaysApply: true", "alwaysApply: false")) == []
    assert rule_errors(_VALID.replace("---\n\nBody.\n", "---")) != []
    assert rule_errors(_VALID.replace("\n\nBody.\n", "\nBody.")) == []
    assert rule_errors(_VALID.replace("Standing policy.", "'It''s C:\\policy'")) == []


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
        (_VALID.replace("Standing policy.", '"Windows C:\\project"'), "backslash escape"),
        (_VALID.replace("Standing policy.", '"ends escaped\\"'), "backslash escape"),
        (_VALID.replace("Standing policy.", "'it's'"), "malformed quoted"),
        (_VALID.replace("---\n\n", "globs: false\n---\n\n", 1), "non-string YAML value"),
        *[
            (_VALID.replace("Standing policy.", number), "non-string YAML value")
            for number in ("0x10", "0o10", "12.", "1:30")
        ],
        *[
            (_VALID.replace("---\n\n", f"globs: {number}\n---\n\n", 1), "non-string YAML value")
            for number in ("0x10", "12.")
        ],
        (_VALID.replace("---\n\n", 'globs: ""\n---\n\n', 1), "'globs' must be a non-empty"),
    ],
)
def test_invalid_rule_is_reported(text: str, expected: str) -> None:
    assert any(expected in error for error in rule_errors(text)), rule_errors(text)
