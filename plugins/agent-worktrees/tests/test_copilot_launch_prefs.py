"""Tests for copilot_launch_prefs: translating the persisted model/effort/
context-tier preference into explicit CLI flags at launch time."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_worktrees import copilot_launch_prefs as prefs


@pytest.fixture(autouse=True)
def _clear_copilot_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COPILOT_HOME", raising=False)


def _write_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data: dict[str, object]) -> None:
    home = tmp_path / "home"
    (home / ".copilot").mkdir(parents=True)
    (home / ".copilot" / "settings.json").write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))


def test_no_settings_file_yields_no_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    assert prefs.resolve_launch_pref_flags([]) == []


def test_malformed_settings_file_yields_no_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    (home / ".copilot").mkdir(parents=True)
    (home / ".copilot" / "settings.json").write_text("not json", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    assert prefs.resolve_launch_pref_flags([]) == []


def test_line_comments_in_settings_file_are_tolerated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Copilot CLI's own settings.json may be JSON-with-comments; a plain
    # json.loads would reject the whole file and silently drop every
    # preference, so this must not regress.
    home = tmp_path / "home"
    (home / ".copilot").mkdir(parents=True)
    (home / ".copilot" / "settings.json").write_text(
        '{\n'
        '  // facility default\n'
        '  "model": "claude-sonnet-5", // trailing note\n'
        '  "effortLevel": "medium"\n'
        '}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    assert prefs.resolve_launch_pref_flags([]) == [
        "--model", "claude-sonnet-5",
        "--reasoning-effort", "medium",
    ]


def test_double_slash_inside_a_string_value_is_preserved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # _strip_line_comments must not treat "//" inside a quoted string as a
    # comment marker -- e.g. a URL-shaped value.
    home = tmp_path / "home"
    (home / ".copilot").mkdir(parents=True)
    (home / ".copilot" / "settings.json").write_text(
        '{"model": "https://example.test//model"}', encoding="utf-8"
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    assert prefs.resolve_launch_pref_flags([]) == [
        "--model", "https://example.test//model",
    ]


def test_full_preference_translates_to_cli_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_settings(
        tmp_path,
        monkeypatch,
        {"model": "claude-sonnet-5", "effortLevel": "medium", "contextTier": "long_context"},
    )
    assert prefs.resolve_launch_pref_flags([]) == [
        "--model", "claude-sonnet-5",
        "--reasoning-effort", "medium",
        "--context", "long_context",
    ]


def test_partial_preference_only_emits_known_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_settings(tmp_path, monkeypatch, {"model": "gpt-5.4"})
    assert prefs.resolve_launch_pref_flags([]) == ["--model", "gpt-5.4"]


def test_non_string_or_empty_values_are_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_settings(
        tmp_path,
        monkeypatch,
        {"model": "", "effortLevel": None, "contextTier": 5},
    )
    assert prefs.resolve_launch_pref_flags([]) == []


def test_whitespace_only_value_is_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_settings(tmp_path, monkeypatch, {"model": "   "})
    assert prefs.resolve_launch_pref_flags([]) == []


def test_padded_value_is_trimmed_before_emission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_settings(tmp_path, monkeypatch, {"model": " claude-sonnet-5 "})
    assert prefs.resolve_launch_pref_flags([]) == ["--model", "claude-sonnet-5"]


def test_caller_supplied_bare_flag_is_never_duplicated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_settings(tmp_path, monkeypatch, {"model": "claude-sonnet-5"})
    assert prefs.resolve_launch_pref_flags(["--model", "gpt-5.4"]) == []


def test_caller_supplied_equals_flag_is_never_duplicated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_settings(tmp_path, monkeypatch, {"model": "claude-sonnet-5"})
    assert prefs.resolve_launch_pref_flags(["--model=gpt-5.4"]) == []


def test_only_overridden_keys_are_skipped_others_still_injected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_settings(
        tmp_path,
        monkeypatch,
        {"model": "claude-sonnet-5", "effortLevel": "medium"},
    )
    assert prefs.resolve_launch_pref_flags(["--model", "gpt-5.4"]) == [
        "--reasoning-effort", "medium",
    ]


@pytest.mark.parametrize("tier", ["high", "max"])
def test_fusion_tier_uses_the_persisted_value_when_model_is_auto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tier: str,
) -> None:
    _write_settings(
        tmp_path, monkeypatch,
        {"model": "auto", "fusionTier": f" {tier} ", "contextTier": "long_context"},
    )
    assert prefs.resolve_launch_pref_flags([]) == [
        "--model", "auto", "--fusion-tier", tier, "--context", "long_context",
    ]


@pytest.mark.parametrize("settings_model,passthrough", [
    ("gemini-4-neon", []),
    ("hydrafusion", []),
    (None, []),
    ("auto", ["--model", "gemini-4-neon"]),
    ("auto", ["--model=claude-sonnet-5"]),
])
def test_fusion_tier_is_skipped_unless_effective_model_is_auto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    settings_model: str | None, passthrough: list[str],
) -> None:
    data: dict[str, object] = {
        "effortLevel": "high",
        "fusionTier": "high",
        "contextTier": "long_context",
    }
    if settings_model is not None:
        data["model"] = settings_model
    _write_settings(tmp_path, monkeypatch, data)
    flags = prefs.resolve_launch_pref_flags(passthrough)
    assert "--fusion-tier" not in flags
    assert "--context" in flags


def test_fusion_tier_is_injected_when_cli_overrides_model_to_auto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_settings(
        tmp_path, monkeypatch,
        {"model": "gemini-4-neon", "fusionTier": "high", "contextTier": "long_context"},
    )
    assert prefs.resolve_launch_pref_flags(["--model", "AUTO"]) == [
        "--fusion-tier", "high", "--context", "long_context",
    ]


@pytest.mark.parametrize("settings_data,passthrough,expected", [
    (
        {"model": "auto", "fusionTier": "high", "contextTier": "long_context"},
        [],
        ["--model", "auto", "--fusion-tier", "max", "--context", "long_context"],
    ),
    ({"model": "auto"}, [], ["--model", "auto", "--fusion-tier", "max"]),
    ({"model": "gemini-4-neon", "fusionTier": "high"}, [], ["--model", "gemini-4-neon"]),
    ({"model": "gemini-4-neon", "fusionTier": "high"}, ["--model", "auto"], ["--fusion-tier", "max"]),
])
def test_tier_only_seed_preserves_precedence_when_settings_model_is_auto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    settings_data: dict[str, object], passthrough: list[str], expected: list[str],
) -> None:
    from agent_worktrees.session_model_state import SessionModelSelection

    seed = SessionModelSelection(fusion_tier="max")
    _write_settings(tmp_path, monkeypatch, settings_data)
    assert prefs.resolve_launch_pref_flags(passthrough, persisted_selection=seed) == expected


@pytest.mark.parametrize("tier", [None, False, 5, [], "", "   "])
def test_invalid_fusion_tier_does_not_add_a_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tier: object,
) -> None:
    _write_settings(
        tmp_path, monkeypatch,
        {"model": "auto", "fusionTier": tier, "contextTier": "long_context"},
    )
    assert prefs.resolve_launch_pref_flags([]) == ["--model", "auto", "--context", "long_context"]


@pytest.mark.parametrize("arguments", [["--fusion-tier", "max"], ["--fusion-tier=max"]])
def test_explicit_fusion_tier_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arguments: list[str],
) -> None:
    _write_settings(
        tmp_path, monkeypatch,
        {"model": "auto", "fusionTier": "high", "contextTier": "long_context"},
    )
    assert prefs.resolve_launch_pref_flags(arguments) == [
        "--model", "auto", "--context", "long_context",
    ]


@pytest.mark.parametrize("model", ["fusion", "FUSION"])
def test_fusion_tier_allowed_for_fusion_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str,
) -> None:
    _write_settings(tmp_path, monkeypatch, {"fusionTier": "high"})
    assert prefs.resolve_launch_pref_flags(["--model", model]) == ["--fusion-tier", "high"]


@pytest.mark.parametrize("model", ["hydrafusion", "hydrafusion-max", "fusion-preview"])
def test_fusion_tier_omitted_for_non_auto_fusion_like_model_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str,
) -> None:
    _write_settings(tmp_path, monkeypatch, {"model": model, "fusionTier": "high"})
    assert prefs.resolve_launch_pref_flags([]) == ["--model", model]


@pytest.mark.parametrize("conflict", [
    ["--auto-tier", "intelligence"],
    ["--auto-tier=intelligence"],
    ["--acp"],
    ["--headless"],
    ["--server"],
    ["--cloud"],
    ["--connect", "env-1"],
])
def test_fusion_tier_omitted_when_conflicting_flag_is_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, conflict: list[str],
) -> None:
    _write_settings(tmp_path, monkeypatch, {"model": "auto", "fusionTier": "high"})
    flags = prefs.resolve_launch_pref_flags(conflict)
    assert "--fusion-tier" not in flags


def test_invalid_enum_settings_values_are_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_settings(
        tmp_path, monkeypatch,
        {
            "model": "auto",
            "effortLevel": "turbo",
            "fusionTier": "unmanaged",
            "contextTier": "huge",
        },
    )
    assert prefs.resolve_launch_pref_flags([]) == ["--model", "auto"]


@pytest.mark.parametrize("effort_args", [["--effort", "low"], ["--effort=low"]])
def test_effort_alias_prevents_duplicate_reasoning_effort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, effort_args: list[str],
) -> None:
    _write_settings(tmp_path, monkeypatch, {"model": "gemini-4-neon", "effortLevel": "high"})
    assert prefs.resolve_launch_pref_flags(effort_args) == ["--model", "gemini-4-neon"]


def test_resume_leaves_model_and_effort_to_the_conversation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_settings(
        tmp_path, monkeypatch,
        {"model": "gpt-6.1-sol", "effortLevel": "medium", "fusionTier": "high", "contextTier": "long_context"},
    )
    assert prefs.resolve_launch_pref_flags([], resuming=True) == ["--context", "long_context"]
    assert prefs.resolve_launch_pref_flags(
        ["--model=fusion", "--fusion-tier=max", "--context=default"], resuming=True,
    ) == []
