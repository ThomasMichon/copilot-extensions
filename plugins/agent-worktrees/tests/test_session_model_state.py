"""Tests for session model-selection tracking and Resume preservation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from agent_worktrees import copilot_launch_prefs as prefs
from agent_worktrees import session_model_state as sms
from agent_worktrees import tracking
from agent_worktrees.tracking_session_deregistration_write import apply_session_deregister

_SESSION_ID = "e6c876a0-aa10-4b72-ad95-28fdabb5a256"


@pytest.fixture(autouse=True)
def _isolated_copilot_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    copilot_dir = tmp_path / "copilot-home"
    copilot_dir.mkdir()
    monkeypatch.setenv("COPILOT_HOME", str(copilot_dir))
    return copilot_dir


def _write_events(copilot_home: Path, session_id: str, events: list[dict[str, Any]]) -> Path:
    sdir = copilot_home / "session-state" / session_id
    sdir.mkdir(parents=True, exist_ok=True)
    path = sdir / "events.jsonl"
    path.write_text("".join(json.dumps(ev) + "\n" for ev in events), encoding="utf-8")
    return path


def _write_settings(copilot_home: Path, data: dict[str, object]) -> None:
    (copilot_home / "settings.json").write_text(json.dumps(data), encoding="utf-8")


def test_reads_mid_session_model_switch_and_ignores_subagents(
    _isolated_copilot_home: Path,
) -> None:
    _write_events(
        _isolated_copilot_home,
        _SESSION_ID,
        [
            {
                "type": "session.start",
                "data": {"selectedModel": "auto", "contextTier": "long_context"},
            },
            {
                "type": "session.model_change",
                "data": {
                    "source": "startup",
                    "newModel": "auto",
                    "previousModel": "auto",
                    "reasoningEffort": None,
                    "contextTier": None,
                },
            },
            {
                "type": "session.model_change",
                "data": {
                    "source": "model_picker",
                    "newModel": "gpt-6.2-astra",
                    "previousModel": "auto",
                    "reasoningEffort": "high",
                    "contextTier": "long_context",
                },
            },
            # Subagent model_change events must never overwrite main session state.
            {
                "type": "session.model_change",
                "agentId": "subagent-1234",
                "data": {
                    "source": "agent",
                    "newModel": "gpt-6-luna",
                    "reasoningEffort": "low",
                    "contextTier": None,
                },
            },
        ],
    )

    sel = sms.read_session_model_selection(_SESSION_ID)
    assert sel == sms.SessionModelSelection(
        model="gpt-6.2-astra",
        reasoning_effort="high",
        fusion_tier=None,
        context_tier="long_context",
    )


def test_incremental_sidecar_updates_on_appended_model_switch(
    _isolated_copilot_home: Path,
) -> None:
    ev_path = _write_events(
        _isolated_copilot_home,
        _SESSION_ID,
        [
            {
                "type": "session.start",
                "data": {
                    "selectedModel": "gpt-6.2-astra",
                    "reasoningEffort": "high",
                    "contextTier": "long_context",
                },
            },
        ],
    )
    first = sms.read_session_model_selection(_SESSION_ID)
    assert first.model == "gpt-6.2-astra"
    assert first.reasoning_effort == "high"

    # Switch to a different model without effort: stale effort clears, context stays.
    with ev_path.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "type": "session.model_change",
                    "data": {
                        "source": "model_picker",
                        "newModel": "auto",
                        "previousModel": "gpt-6.2-astra",
                        "reasoningEffort": None,
                        "fusionTier": "max",
                        "contextTier": None,
                    },
                }
            )
            + "\n"
        )

    second = sms.read_session_model_selection(_SESSION_ID)
    assert second == sms.SessionModelSelection(
        model="auto",
        reasoning_effort=None,
        fusion_tier="max",
        context_tier="long_context",
    )
    # Re-reading at unchanged size hits the sidecar cache.
    assert sms.read_session_model_selection(_SESSION_ID) == second


def test_resume_reexpresses_last_known_model_over_ambient_defaults(
    _isolated_copilot_home: Path,
) -> None:
    _write_settings(
        _isolated_copilot_home,
        {
            "model": "gpt-6.1-sol",
            "effortLevel": "medium",
            "fusionTier": "high",
            "contextTier": "long_context",
        },
    )
    _write_events(
        _isolated_copilot_home,
        _SESSION_ID,
        [
            {
                "type": "session.model_change",
                "data": {
                    "source": "model_picker",
                    "newModel": "gpt-6.2-astra",
                    "reasoningEffort": "high",
                    "contextTier": "long_context",
                },
            }
        ],
    )

    flags = prefs.resolve_launch_pref_flags([], resuming=True, resume_session=_SESSION_ID)
    assert flags == [
        "--model", "gpt-6.2-astra",
        "--reasoning-effort", "high",
        "--context", "long_context",
    ]

    # Explicit caller --model override wins and does not carry old model's effort.
    overridden = prefs.resolve_launch_pref_flags(
        ["--model", "claude-opus-5.5"], resuming=True, resume_session=_SESSION_ID,
    )
    assert overridden == ["--context", "long_context"]


def test_resume_extracts_session_id_from_passthrough_resume_flag(
    _isolated_copilot_home: Path,
) -> None:
    _write_events(
        _isolated_copilot_home,
        _SESSION_ID,
        [
            {
                "type": "session.model_change",
                "data": {
                    "source": "model_picker",
                    "newModel": "gemini-4-neon",
                    "reasoningEffort": "high",
                    "contextTier": "long_context",
                },
            }
        ],
    )

    flags = prefs.resolve_launch_pref_flags([f"--resume={_SESSION_ID}"], resuming=True)
    assert flags == [
        "--model", "gemini-4-neon",
        "--reasoning-effort", "high",
        "--context", "long_context",
    ]


def test_persisted_selection_seeds_cold_start_and_resume_fallback(
    _isolated_copilot_home: Path,
) -> None:
    _write_settings(
        _isolated_copilot_home,
        {"model": "auto", "effortLevel": "medium", "fusionTier": "high", "contextTier": "default"},
    )
    seeded = sms.SessionModelSelection(
        model="gpt-6.2-astra",
        reasoning_effort="high",
        context_tier="long_context",
    )
    # Cold start prefers seeded selection over ambient defaults and omits fusionTier for non-auto.
    cold = prefs.resolve_launch_pref_flags([], resuming=False, persisted_selection=seeded)
    assert "--model" in cold and cold[cold.index("--model") + 1] == "gpt-6.2-astra"
    assert "--reasoning-effort" in cold and cold[cold.index("--reasoning-effort") + 1] == "high"
    assert "--fusion-tier" not in cold
    assert "--context" in cold and cold[cold.index("--context") + 1] == "long_context"
    # Resume without events.jsonl falls back to persisted selection.
    resumed = prefs.resolve_launch_pref_flags(
        [], resuming=True, resume_session=_SESSION_ID, persisted_selection=seeded,
    )
    assert resumed == [
        "--model", "gpt-6.2-astra",
        "--reasoning-effort", "high",
        "--context", "long_context",
    ]


def test_resume_tier_only_fallback_preserved_only_for_explicit_auto(
    _isolated_copilot_home: Path,
) -> None:
    tier_only = sms.SessionModelSelection(fusion_tier="max")
    # Without an effective auto model, tier-only fallback emits no --fusion-tier.
    assert prefs.resolve_launch_pref_flags(
        [], resuming=True, resume_session=_SESSION_ID, persisted_selection=tier_only,
    ) == []
    # With explicit --model auto, merge_fallback retains fusion_tier and to_cli_flags emits it.
    assert prefs.resolve_launch_pref_flags(
        ["--model", "auto"], resuming=True, resume_session=_SESSION_ID, persisted_selection=tier_only,
    ) == ["--fusion-tier", "max"]
    # With explicit named model, tier-only fallback is still omitted.
    assert prefs.resolve_launch_pref_flags(
        ["--model", "gemini-4-neon"], resuming=True, resume_session=_SESSION_ID, persisted_selection=tier_only,
    ) == []


def test_tracking_record_round_trips_and_deregister_captures_model(
    tmp_path: Path, _isolated_copilot_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_events(
        _isolated_copilot_home,
        _SESSION_ID,
        [
            {
                "type": "session.model_change",
                "data": {
                    "source": "model_picker",
                    "newModel": "gpt-6.2-astra",
                    "reasoningEffort": "high",
                    "contextTier": "long_context",
                },
            }
        ],
    )
    yaml_path = tmp_path / "wt-model-test.yaml"
    rec = tracking.WorktreeRecord(
        worktree_id="wt-model-test",
        branch="worktree/wt-model-test",
        worktree_path=str(tmp_path / "wt"),
        repo="demo",
        machine="host",
        platform="linux",
        started_at="2026-12-07T00:00:00",
        last_resumed_at="2026-12-07T00:00:00",
        resume_count=0,
        title=None,
        status="active",
        completed_at=None,
        sessions=[tracking.SessionEntry(session_id=_SESSION_ID, started_at="2026-12-07T00:00:00")],
        model_selection=sms.SessionModelSelection(model="gpt-6.1-sol", reasoning_effort="medium"),
    )
    tracking.save_record(rec, yaml_path)
    loaded = tracking.load_record(yaml_path)
    assert loaded.model_selection == sms.SessionModelSelection(
        model="gpt-6.1-sol", reasoning_effort="medium",
    )

    monkeypatch.setattr(
        "agent_worktrees.tracking_session_deregistration_write.require_project_record_mutation",
        lambda _rec: None,
    )
    monkeypatch.setattr(
        "agent_worktrees.tracking_session_deregistration_write.stop_fsmonitor_daemon",
        lambda _path: None,
    )
    result = apply_session_deregister({"yaml_path": str(yaml_path), "session_id": _SESSION_ID})
    assert result.get("ok") is True

    after = tracking.load_record(yaml_path)
    expected = sms.SessionModelSelection(
        model="gpt-6.2-astra", reasoning_effort="high", context_tier="long_context",
    )
    assert after.model_selection == expected
    assert after.sessions is not None and after.sessions[0].model_selection == expected


def test_selection_from_cli_args_extracts_both_forms() -> None:
    sel = sms.selection_from_cli_args([
        "--model", "auto",
        "--fusion-tier=max",
        "--reasoning-effort", "high",
        "--context=long_context",
    ])
    assert sel == sms.SessionModelSelection(
        model="auto", reasoning_effort="high", fusion_tier="max", context_tier="long_context",
    )


def test_away_and_back_switch_does_not_resurrect_cleared_effort(
    _isolated_copilot_home: Path,
) -> None:
    _write_events(
        _isolated_copilot_home,
        _SESSION_ID,
        [
            {
                "type": "session.start",
                "data": {"selectedModel": "model-a", "reasoningEffort": "high"},
            },
            {
                "type": "session.model_change",
                "data": {
                    "source": "model_picker",
                    "newModel": "model-b",
                    "reasoningEffort": "low",
                },
            },
            {
                "type": "session.model_change",
                "data": {
                    "source": "model_picker",
                    "newModel": "model-a",
                    "reasoningEffort": None,
                },
            },
        ],
    )
    persisted = sms.SessionModelSelection(
        model="model-a", reasoning_effort="high", context_tier="long_context",
    )
    resolved = sms.resolve_resume_selection(_SESSION_ID, persisted=persisted)
    assert resolved == sms.SessionModelSelection(
        model="model-a", reasoning_effort=None, fusion_tier=None, context_tier="long_context",
    )


def test_split_write_does_not_checkpoint_partial_event(
    _isolated_copilot_home: Path,
) -> None:
    ev_path = _write_events(
        _isolated_copilot_home,
        _SESSION_ID,
        [
            {
                "type": "session.start",
                "data": {"selectedModel": "gpt-6.1-sol", "reasoningEffort": "medium"},
            }
        ],
    )
    full_line = json.dumps({
        "type": "session.model_change",
        "data": {"source": "model_picker", "newModel": "gpt-6.2-astra", "reasoningEffort": "high"},
    }) + "\n"
    half = len(full_line) // 2
    with ev_path.open("a", encoding="utf-8") as fh:
        fh.write(full_line[:half])

    # Mid-write read sees the prior complete event and does not advance past the partial line.
    mid = sms.read_session_model_selection(_SESSION_ID)
    assert mid.model == "gpt-6.1-sol"

    with ev_path.open("a", encoding="utf-8") as fh:
        fh.write(full_line[half:])
    after = sms.read_session_model_selection(_SESSION_ID)
    assert after == sms.SessionModelSelection(model="gpt-6.2-astra", reasoning_effort="high")


def test_bounded_scan_marks_skipped_gap_uncertain_instead_of_emitting_stale_override(
    _isolated_copilot_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sms, "_MAX_FULL_SCAN_BYTES", 200)
    monkeypatch.setattr(sms, "_TAIL_SCAN_BYTES", 100)
    ev_path = _write_events(
        _isolated_copilot_home,
        _SESSION_ID,
        [
            {
                "type": "session.start",
                "data": {"selectedModel": "old-model", "reasoningEffort": "high"},
            },
            {"type": "assistant.message", "data": {"content": "x" * 300}},
        ],
    )
    obs = sms.read_session_model_observation(_SESSION_ID)
    assert obs.uncertain is True
    assert obs.selection.is_empty()
    # Uncertain observation must not fall back to stale persisted selection either.
    persisted = sms.SessionModelSelection(model="old-model", reasoning_effort="high")
    assert sms.resolve_resume_selection(_SESSION_ID, persisted=persisted).is_empty()

    # Once a new model switch appends after the gap, observation becomes authoritative again.
    with ev_path.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps({
                "type": "session.model_change",
                "data": {
                    "source": "model_picker",
                    "newModel": "fresh-model",
                    "reasoningEffort": "high",
                },
            }) + "\n"
        )
    recovered = sms.read_session_model_observation(_SESSION_ID)
    assert recovered.uncertain is False
    assert recovered.selection == sms.SessionModelSelection(
        model="fresh-model", reasoning_effort="high",
    )


def test_stale_save_does_not_overwrite_model_captured_by_deregister(
    tmp_path: Path, _isolated_copilot_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_events(
        _isolated_copilot_home,
        _SESSION_ID,
        [
            {
                "type": "session.model_change",
                "data": {
                    "source": "model_picker",
                    "newModel": "gpt-6.2-astra",
                    "reasoningEffort": "high",
                },
            }
        ],
    )
    yaml_path = tmp_path / "wt-stale-save.yaml"
    initial = tracking.WorktreeRecord(
        worktree_id="wt-stale-save",
        branch="worktree/wt-stale-save",
        worktree_path=str(tmp_path / "wt"),
        repo="demo",
        machine="host",
        platform="linux",
        started_at="2026-12-07T00:00:00",
        last_resumed_at="2026-12-07T00:00:00",
        resume_count=0,
        title=None,
        status="active",
        completed_at=None,
        sessions=[tracking.SessionEntry(session_id=_SESSION_ID, started_at="2026-12-07T00:00:00")],
        model_selection=sms.SessionModelSelection(model="gpt-6.1-sol", reasoning_effort="medium"),
    )
    tracking.save_record(initial, yaml_path)
    stale_snapshot = tracking.load_record(yaml_path)

    monkeypatch.setattr(
        "agent_worktrees.tracking_session_deregistration_write.require_project_record_mutation",
        lambda _rec: None,
    )
    monkeypatch.setattr(
        "agent_worktrees.tracking_session_deregistration_write.stop_fsmonitor_daemon",
        lambda _path: None,
    )
    apply_session_deregister({"yaml_path": str(yaml_path), "session_id": _SESSION_ID})

    # Stale writer (older lifecycle_revision, old model A) saves; must keep deregistered model B.
    stale_snapshot.summary = "stale write"
    tracking.save_record(stale_snapshot, yaml_path)
    reloaded = tracking.load_record(yaml_path)
    assert reloaded.model_selection == sms.SessionModelSelection(
        model="gpt-6.2-astra", reasoning_effort="high",
    )


def test_operand_aware_parsing_ignores_flag_shaped_prompt_values(
    _isolated_copilot_home: Path,
) -> None:
    _write_events(
        _isolated_copilot_home,
        _SESSION_ID,
        [
            {
                "type": "session.model_change",
                "data": {
                    "source": "model_picker",
                    "newModel": "gpt-6.2-astra",
                    "reasoningEffort": "high",
                    "contextTier": "long_context",
                },
            }
        ],
    )
    # Prompt text resembling a model flag must neither seed nor suppress Resume.
    parsed = sms.selection_from_cli_args(
        ["--prompt", "--model=fake", "--reasoning-effort", "low"]
    )
    assert parsed == sms.SessionModelSelection(reasoning_effort="low")
    flags = prefs.resolve_launch_pref_flags(
        ["--prompt", "--model=fake", "-p", "--reasoning-effort=low"],
        resuming=True,
        resume_session=_SESSION_ID,
    )
    assert flags == [
        "--model", "gpt-6.2-astra",
        "--reasoning-effort", "high",
        "--context", "long_context",
    ]


def test_bounded_tail_alignment_skips_oversized_partial_line_and_finds_later_model_change(
    _isolated_copilot_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sms, "_CHUNK_BYTES", 64)
    monkeypatch.setattr(sms, "_MAX_FULL_SCAN_BYTES", 200)
    monkeypatch.setattr(sms, "_TAIL_SCAN_BYTES", 500)
    _write_events(
        _isolated_copilot_home,
        _SESSION_ID,
        [
            {"type": "session.start", "data": {"selectedModel": "old-model"}},
            # Large line (> _CHUNK_BYTES) that the tail window lands inside of.
            {"type": "tool.execution_complete", "data": {"result": "a" * 350}},
            {
                "type": "session.model_change",
                "data": {
                    "source": "model_picker",
                    "newModel": "gpt-6.2-astra",
                    "reasoningEffort": "high",
                },
            },
        ],
    )
    obs = sms.read_session_model_observation(_SESSION_ID)
    assert obs.uncertain is False
    assert obs.selection == sms.SessionModelSelection(
        model="gpt-6.2-astra", reasoning_effort="high",
    )


def test_creation_replay_facts_distinguish_conflicting_model_seeds(
    tmp_path: Path,
) -> None:
    from agent_worktrees import config as cfg
    from agent_worktrees import creation_requests

    anchor = tmp_path / "anchor"
    wt_root = tmp_path / "worktrees"
    anchor.mkdir()
    wt_root.mkdir()
    repo = cfg.RepoConfig(
        anchor=str(anchor), worktree_root=str(wt_root), remote="origin", default_branch="dev",
    )
    config = cfg.Config(
        machine="host",
        platform="linux",
        srcroot=str(tmp_path),
        repo_name="demo",
        repos={"demo": repo},
    )
    base_facts = creation_requests.allocation_facts(
        config,
        kind="session",
        owner=None,
        owner_ref=None,
        interface=None,
        origin=None,
        name=None,
        bound_agent=None,
        no_pair=True,
        pending_seed=None,
        pending_seed_id=None,
        allocation=None,
        admitted_allocation=None,
        dispatch_attempt=None,
    )
    seed_a = sms.yaml_fields(sms.selection_from_cli_args(["--model", "gpt-6.2-astra"]))
    seed_b = sms.yaml_fields(sms.selection_from_cli_args(["--model", "gemini-4-neon"]))
    assert {**base_facts, "model_selection": seed_a} != {**base_facts, "model_selection": seed_b}


def test_bare_resume_flag_does_not_consume_following_option(
    _isolated_copilot_home: Path,
) -> None:
    _write_settings(
        _isolated_copilot_home,
        {"model": "auto", "effortLevel": "high", "contextTier": "long_context"},
    )
    flags = prefs.resolve_launch_pref_flags(
        ["--resume", "--context", "default"], resuming=True,
    )
    assert flags == []
    assert sms.selection_from_cli_args(["-r", "--model", "gpt-6.2-astra"]) == (
        sms.SessionModelSelection(model="gpt-6.2-astra")
    )


def test_deregister_preserves_persisted_context_when_events_omit_context_tier(
    tmp_path: Path, _isolated_copilot_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_events(
        _isolated_copilot_home,
        _SESSION_ID,
        [
            {
                "type": "session.model_change",
                "data": {
                    "source": "model_picker",
                    "newModel": "gpt-6.2-astra",
                    "reasoningEffort": "high",
                    "contextTier": None,
                },
            }
        ],
    )
    yaml_path = tmp_path / "wt-ctx-keep.yaml"
    rec = tracking.WorktreeRecord(
        worktree_id="wt-ctx-keep",
        branch="worktree/wt-ctx-keep",
        worktree_path=str(tmp_path / "wt"),
        repo="demo",
        machine="host",
        platform="linux",
        started_at="2026-12-07T00:00:00",
        last_resumed_at="2026-12-07T00:00:00",
        resume_count=0,
        title=None,
        status="active",
        completed_at=None,
        sessions=[tracking.SessionEntry(session_id=_SESSION_ID, started_at="2026-12-07T00:00:00")],
        model_selection=sms.SessionModelSelection(
            model="gpt-6.1-sol", reasoning_effort="medium", context_tier="long_context",
        ),
    )
    tracking.save_record(rec, yaml_path)
    monkeypatch.setattr(
        "agent_worktrees.tracking_session_deregistration_write.require_project_record_mutation",
        lambda _rec: None,
    )
    monkeypatch.setattr(
        "agent_worktrees.tracking_session_deregistration_write.stop_fsmonitor_daemon",
        lambda _path: None,
    )
    apply_session_deregister({"yaml_path": str(yaml_path), "session_id": _SESSION_ID})
    reloaded = tracking.load_record(yaml_path)
    assert reloaded.model_selection == sms.SessionModelSelection(
        model="gpt-6.2-astra", reasoning_effort="high", context_tier="long_context",
    )


def test_to_cli_flags_only_emits_valid_startup_combinations() -> None:
    # No model -> never emit --fusion-tier (Copilot rejects without auto/fusion).
    assert sms.SessionModelSelection(fusion_tier="high").to_cli_flags([]) == []
    # Concrete or hydrafusion model -> never emit --fusion-tier.
    assert sms.SessionModelSelection(model="hydrafusion", fusion_tier="high").to_cli_flags([]) == [
        "--model", "hydrafusion",
    ]
    # Auto/fusion with conflicting CLI flags -> never emit --fusion-tier.
    assert sms.SessionModelSelection(model="auto", fusion_tier="max").to_cli_flags(
        ["--auto-tier", "intelligence"],
    ) == ["--model", "auto"]
    # --effort alias suppresses duplicate --reasoning-effort.
    assert sms.SessionModelSelection(
        model="gemini-4-neon", reasoning_effort="high", context_tier="long_context",
    ).to_cli_flags(["--effort", "low"]) == [
        "--model", "gemini-4-neon", "--context", "long_context",
    ]
    # Unknown enum values are not passed through to CLI argument parsing.
    assert sms.SessionModelSelection(
        model="auto", reasoning_effort="bogus", fusion_tier="unmanaged", context_tier="huge",
    ).to_cli_flags([]) == ["--model", "auto"]




