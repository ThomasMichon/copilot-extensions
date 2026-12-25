"""Base-interpreter configuration reads do not need ambient PyYAML."""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest


def _module() -> ModuleType:
    path = Path(__file__).resolve().parents[2] / "plugins/agent-index/scripts/resolve_effective_config.py"
    spec = importlib.util.spec_from_file_location("bootstrap_yaml", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(("style", "expected"), [
    (">-", "The owner's \"quoted\" description continues.\nSecond paragraph."),
    (">", "The owner's \"quoted\" description continues.\nSecond paragraph.\n"),
    ("|-", "The owner's \"quoted\" description\ncontinues.\n\nSecond paragraph."),
    ("|+", "The owner's \"quoted\" description\ncontinues.\n\nSecond paragraph.\n\n"),
])
def test_fallback_preserves_block_scalars_and_following_state_flags(
    style: str, expected: str,
) -> None:
    parsed = _module()._parse_simple_yaml(
        f"description: {style}\n"
        "  The owner's \"quoted\" description\n"
        "  continues.\n"
        "\n"
        "  Second paragraph.\n"
        "\n"
        "stateless: true\n"
        "requires_external_state_root: true\n",
    )
    assert parsed == {
        "description": expected, "stateless": True, "requires_external_state_root": True,
    }


def test_fallback_keeps_more_indented_block_content_literal() -> None:
    parsed = _module()._parse_simple_yaml(
        "settings:\n"
        "  description: >-\n"
        "    example:\n"
        "      - name: literal\n"
        "    end\n"
        "  enabled: true\n",
    )
    assert parsed == {
        "settings": {"description": "example:\n  - name: literal\nend", "enabled": True},
    }


def test_fallback_rejects_partially_dedented_block_content() -> None:
    module = _module()
    with pytest.raises(module.ConfigError, match="invalid block scalar indentation"):
        module._parse_simple_yaml("description: |\n    first\n  invalid\n")


def test_fallback_ends_sequence_mapping_block_before_sibling() -> None:
    parsed = _module()._parse_simple_yaml(
        "items:\n  - description: |-\n      prose\n    enabled: true\n",
    )
    assert parsed == {"items": [{"description": "prose", "enabled": True}]}


def test_fallback_preserves_colons_in_sequence_block_text() -> None:
    parsed = _module()._parse_simple_yaml("items:\n  - |-\n    label: content\n")
    assert parsed == {"items": ["label: content"]}


@pytest.mark.parametrize(("body", "expected"), [
    ("description: >+\n  prose\n\n", "prose\n\n"),
    ("description: >-\n  intro\n\n    code\n  end\n", "intro\n\n  code\nend"),
])
def test_fallback_preserves_folded_blank_line_boundaries(body: str, expected: str) -> None:
    assert _module()._parse_simple_yaml(body) == {"description": expected}


@pytest.mark.parametrize("style", ["|", ">"])
def test_fallback_clip_does_not_add_a_break_at_eof(style: str) -> None:
    assert _module()._parse_simple_yaml(f"description: {style}\n  prose") == {
        "description": "prose",
    }


@pytest.mark.parametrize("header", ["|2-", "|-2", ">2-", ">-2"])
def test_fallback_supports_explicit_block_indentation_in_either_header_order(header: str) -> None:
    parsed = _module()._parse_simple_yaml(
        f"items:\n  - description: {header}\n        indented\n    enabled: true\n",
    )
    assert parsed == {"items": [{"description": "  indented", "enabled": True}]}


def test_fallback_dedented_comment_ends_block_without_becoming_content() -> None:
    parsed = _module()._parse_simple_yaml(
        "description: |-\n    prose\n    # literal text\n  # policy flags follow\nstateless: false\n",
    )
    assert parsed == {"description": "prose\n# literal text", "stateless": False}


@pytest.mark.parametrize(("body", "expected"), [
    ("description: |-\n  first\n    \n  last\n", "first\n  \nlast"),
    ("description: >-\n  first\n  \tcode\n  last\n", "first\n\tcode\nlast"),
    ("description: >-\n  first\n\n  \tcode\n  last\n", "first\n\n\tcode\nlast"),
])
def test_fallback_preserves_whitespace_content_and_folded_boundaries(body: str, expected: str) -> None:
    assert _module()._parse_simple_yaml(body) == {"description": expected}


@pytest.mark.parametrize(("key", "expected"), [
    ("other.repo", "other.repo"),
    (".hidden", ".hidden"),
    ("owner/repo", "owner/repo"),
    ("2026-notes", "2026-notes"),
    ("other repo", "other repo"),
    ("nan", "nan"),
    ("NaN", "NaN"),
    ("inf", "inf"),
    ("Infinity", "Infinity"),
    ("true", "true"),
    ("null", "null"),
    ("'quoted.repo'", "quoted.repo"),
    ('"quoted: repo"', "quoted: repo"),
    ("'owner''s repo'", "owner's repo"),
])
@pytest.mark.parametrize("flow", [False, True])
def test_fallback_preserves_legacy_registry_string_keys(
    key: str, expected: str, flow: bool,
) -> None:
    body = "repos: {" + key + ": {}}\n" if flow else f"repos:\n  {key}: {{}}\n"
    assert _module()._parse_simple_yaml(body) == {"repos": {expected: {}}}


@pytest.mark.parametrize("flow", [False, True])
@pytest.mark.parametrize("text", ["owner's repo", 'owner"s repo', 'owner \'and" repo'])
def test_fallback_keeps_quotes_inside_plain_keys_and_values(text: str, flow: bool) -> None:
    body = f"entry: {{{text}: /opt/{text}/checkout}} # ignored 'quote\n" if flow else (
        f"entry:\n  {text}: /opt/{text}/checkout # ignored 'quote\n"
    )
    assert _module()._parse_simple_yaml(body) == {"entry": {text: f"/opt/{text}/checkout"}}


def test_fallback_keeps_plain_quotes_in_sequences_and_comment_boundaries() -> None:
    assert _module()._parse_simple_yaml(
        "items:\n  - owner's # ignored \"quote\n"
        "  - path: /opt/owner's/#checkout # ignored 'quote\n"
        "flow: [owner's, \"quoted, # value\", 'owner''s # value'] # ignored '\n"
        'mapping: {"quoted: key": "escaped \\"# quote", plain: owner\'s} # ignored "\n',
    ) == {
        "items": ["owner's", {"path": "/opt/owner's/#checkout"}],
        "flow": ["owner's", "quoted, # value", "owner's # value"],
        "mapping": {"quoted: key": 'escaped "# quote', "plain": "owner's"},
    }


@pytest.mark.parametrize("body", [
    "path: 'unterminated\n", 'path: "unterminated\n',
    "items:\n  - 'unterminated\n", 'entry: {path: "unterminated}\n',
])
def test_fallback_still_rejects_unterminated_quoted_scalars(body: str) -> None:
    module = _module()
    with pytest.raises(module.ConfigError, match="unterminated"):
        module._parse_simple_yaml(body)


@pytest.mark.parametrize("flow", [False, True])
@pytest.mark.parametrize("name", ["other.repo", "nan", "null"])
def test_fallback_rejects_duplicate_keys_after_quote_decoding(flow: bool, name: str) -> None:
    module = _module()
    body = (
        f'repos: {{{name}: {{}}, "{name}": {{}}}}\n'
        if flow else f'repos:\n  {name}: {{}}\n  "{name}": {{}}\n'
    )
    with pytest.raises(module.ConfigError, match="duplicate key: " + name):
        module._parse_simple_yaml(body)


@pytest.mark.parametrize("key", ["&repo", "*repo", "!repo", "[repo]", "{repo: empty}"])
def test_fallback_requires_quotes_for_non_scalar_key_syntax(key: str) -> None:
    module = _module()
    with pytest.raises(module.ConfigError):
        module._parse_simple_yaml(f"repos:\n  {key}: {{}}\n")
    assert module._parse_simple_yaml(f'repos:\n  "{key}": {{}}\n') == {"repos": {key: {}}}


@pytest.mark.parametrize("header", ["", "# legacy registry\n"])
def test_fallback_accepts_document_leading_bom(header: str) -> None:
    assert _module()._parse_simple_yaml(
        "\ufeff" + header + "repos:\n  copilot-extensions: {}\n",
    ) == {"repos": {"copilot-extensions": {}}}


def test_fallback_preserves_bom_inside_a_quoted_key() -> None:
    assert _module()._parse_simple_yaml('repos:\n  "\ufeffname": {}\n') == {
        "repos": {"\ufeffname": {}},
    }


@pytest.mark.parametrize(("encoded", "expected"), [
    (r"C:/Users/Ren\xE9/\u03bb/\U0001F680", "C:/Users/Ren\u00e9/\u03bb/\U0001f680"),
    (r"\0\a\b\t\n\v\f\r\e\ \N\_\L\P", "\0\a\b\t\n\v\f\r\x1b \x85\xa0\u2028\u2029"),
    (r'quote\" slash\/ backslash\\xE9', 'quote" slash/ backslash\\xE9'),
])
def test_fallback_decodes_yaml_quoted_keys_and_values(encoded: str, expected: str) -> None:
    quoted = '"' + encoded + '"'
    assert _module()._parse_simple_yaml(quoted + ": " + quoted + "\n") == {expected: expected}


@pytest.mark.parametrize("encoded", [r"\xE", r"\xGG", r"\U00110000", r"\U0001F68", r"\q"])
def test_fallback_rejects_invalid_yaml_quoted_escapes(encoded: str) -> None:
    module = _module()
    with pytest.raises(module.ConfigError, match="invalid quoted scalar"):
        module._parse_simple_yaml('path: "' + encoded + '"\n')
