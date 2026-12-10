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
def test_fusion_tier_uses_the_persisted_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tier: str,
) -> None:
    _write_settings(
        tmp_path, monkeypatch,
        {"model": "auto", "fusionTier": f" {tier} ", "contextTier": "long_context"},
    )
    assert prefs.resolve_launch_pref_flags([]) == [
        "--model", "auto", "--fusion-tier", tier, "--context", "long_context",
    ]


@pytest.mark.parametrize("tier", [None, False, 5, [], "", "   "])
def test_invalid_fusion_tier_does_not_add_a_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tier: object,
) -> None:
    _write_settings(tmp_path, monkeypatch, {"fusionTier": tier, "contextTier": "long_context"})
    assert prefs.resolve_launch_pref_flags([]) == ["--context", "long_context"]


@pytest.mark.parametrize("arguments", [["--fusion-tier", "max"], ["--fusion-tier=max"]])
def test_explicit_fusion_tier_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arguments: list[str],
) -> None:
    _write_settings(tmp_path, monkeypatch, {"fusionTier": "high", "contextTier": "long_context"})
    assert prefs.resolve_launch_pref_flags(arguments) == ["--context", "long_context"]


def test_resume_leaves_model_and_effort_to_the_conversation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_settings(
        tmp_path, monkeypatch,
        {"model": "gpt-6.1-sol", "effortLevel": "medium", "fusionTier": "high", "contextTier": "long_context"},
    )
    assert prefs.resolve_launch_pref_flags([], resuming=True) == ["--context", "long_context"]
    assert prefs.resolve_launch_pref_flags(
        ["--model=fusion", "--fusion-tier=max", "--context=default"], resuming=True,
    ) == []


@pytest.mark.parametrize("model", ["gemini-4-neon", "claude-sonnet-5", "gpt-6.1-sol"])
def test_fusion_tier_is_omitted_when_settings_model_is_non_fusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str,
) -> None:
    _write_settings(
        tmp_path, monkeypatch,
        {"model": model, "effortLevel": "high", "fusionTier": "fusion-high", "contextTier": "long_context"},
    )
    assert prefs.resolve_launch_pref_flags([]) == [
        "--model", model, "--reasoning-effort", "high", "--context", "long_context",
    ]


def test_fusion_tier_is_omitted_when_caller_or_seed_overrides_to_non_fusion_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees.session_model_state import SessionModelSelection

    _write_settings(
        tmp_path, monkeypatch,
        {"model": "auto", "effortLevel": "medium", "fusionTier": "high", "contextTier": "long_context"},
    )
    assert prefs.resolve_launch_pref_flags(["--model", "claude-sonnet-5"]) == [
        "--reasoning-effort", "medium", "--context", "long_context",
    ]
    assert prefs.resolve_launch_pref_flags(
        [], persisted_selection=SessionModelSelection(model="gemini-4-neon"),
    ) == ["--model", "gemini-4-neon", "--reasoning-effort", "medium", "--context", "long_context"]
