"""Focused tests for launch-context-budget auditing, ratcheting, and wire-snapshot gating."""
from __future__ import annotations

import json
from pathlib import Path

import check_launch_context_budget as budget


def _make_plugin(root: Path, name: str, *, rule: str = "", skill_desc: str = "", agent_desc: str = "") -> None:
    pdir = root / "plugins" / name
    pdir.mkdir(parents=True)
    (pdir / "plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")
    if rule:
        (pdir / "rules").mkdir()
        (pdir / "rules" / "core.mdc").write_text(
            f"---\ndescription: 'Core rule'\nalwaysApply: true\n---\n\n{rule}\n",
            encoding="utf-8",
        )
    if skill_desc:
        sdir = pdir / "skills" / f"{name}-skill"
        sdir.mkdir(parents=True)
        (sdir / "SKILL.md").write_text(
            f"---\nname: {name}-skill\ndescription: '{skill_desc}'\n---\n\nBody\n",
            encoding="utf-8",
        )
    if agent_desc:
        adir = pdir / "agents"
        adir.mkdir()
        (adir / f"{name}-agent.agent.md").write_text(
            f"---\nname: {name}-agent\ndescription: '{agent_desc}'\n---\n\nBody\n",
            encoding="utf-8",
        )


def test_audit_ratchet_blocks_growth_and_refresh_only_tightens(tmp_path: Path) -> None:
    _make_plugin(tmp_path, "heavy", rule="x" * 1000, skill_desc="y" * 200, agent_desc="z" * 100)
    audit = budget.audit_repo(tmp_path)
    cfg = budget.build_refreshed_config(audit, initialize=True)

    # Current state passes ratcheting baseline, but fails --strict-target (rules_bytes=1000 > 800).
    assert budget.check_budget(audit, cfg) == []
    strict_errors = budget.check_budget(audit, cfg, strict_target=True)
    assert any("plugin heavy rules_bytes=1,000 exceeds target 800" in err for err in strict_errors)

    # Growing the rule by 10 bytes must fail CI immediately.
    (tmp_path / "plugins" / "heavy" / "rules" / "core.mdc").write_text(
        f"---\ndescription: 'Core rule'\nalwaysApply: true\n---\n\n{'x' * 1010}\n",
        encoding="utf-8",
    )
    grown = budget.audit_repo(tmp_path)
    growth_errors = budget.check_budget(grown, cfg)
    assert any("plugin heavy rules_bytes=1,010 exceeds baseline 1,000" in err for err in growth_errors)

    # Refreshing baseline must NEVER raise an existing ceiling or grandfather new oversized plugins.
    _make_plugin(tmp_path, "new-oversized", rule="n" * 1000)
    grown = budget.audit_repo(tmp_path)
    refreshed_grown = budget.build_refreshed_config(grown, cfg)
    assert refreshed_grown["baselines"]["plugins"]["heavy"]["rules_bytes"] == 1000
    assert "new-oversized" not in refreshed_grown["baselines"]["plugins"]
    assert any("plugin new-oversized rules_bytes=1,000 exceeds target 800" in err
               for err in budget.check_budget(grown, refreshed_grown))

    # Remove new-oversized and shrink heavy below target: clears baseline permanently.
    import shutil
    shutil.rmtree(tmp_path / "plugins" / "new-oversized")
    (tmp_path / "plugins" / "heavy" / "rules" / "core.mdc").write_text(
        f"---\ndescription: 'Core rule'\nalwaysApply: true\n---\n\n{'x' * 500}\n",
        encoding="utf-8",
    )
    shrunk = budget.audit_repo(tmp_path)
    refreshed_shrunk = budget.build_refreshed_config(shrunk, cfg)
    assert "heavy" not in refreshed_shrunk["baselines"]["plugins"]
    assert budget.check_budget(shrunk, refreshed_shrunk, strict_target=True) == []


def test_fallback_yaml_decodes_quoted_scalars() -> None:
    parsed = budget._fallback_yaml(
        "name: review\ndescription: 'Run Maintainer''s review'\ndouble: \"say \\\"hi\\\" \\\\ ok\"\n"
    )
    assert parsed["description"] == "Run Maintainer's review"
    assert parsed["double"] == 'say "hi" \\ ok'


def test_total_bytes_uses_utf8_byte_length_for_multibyte_metadata(tmp_path: Path) -> None:
    _make_plugin(tmp_path, "uni", skill_desc="\u2014" * 10, agent_desc="\u2014" * 5)
    row = budget.audit_repo(tmp_path)["plugins"]["uni"]
    assert row["skills_formatted_bytes"] > row["skills_formatted_chars"]
    assert row["agents_bytes"] > row["agents_chars"]
    assert row["total_bytes"] == row["rules_bytes"] + row["skills_formatted_bytes"] + row["agents_bytes"]


def test_check_repo_returns_error_instead_of_raising_on_malformed_manifest(tmp_path: Path) -> None:
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "launch-context-budget.json").write_text("{}", encoding="utf-8")
    broken = tmp_path / "plugins" / "broken"
    broken.mkdir(parents=True)
    (broken / "plugin.json").write_text("{", encoding="utf-8")
    _make_plugin(tmp_path, "oversized", rule="x" * 1000)
    errors = budget.check_repo(tmp_path)
    assert any("plugins/broken/plugin.json: launch-context-budget audit failed:" in e for e in errors)
    assert any("plugin oversized rules_bytes=1,000 exceeds target 800" in e for e in errors)


def test_init_baseline_refuses_to_overwrite_existing_file(tmp_path: Path) -> None:
    _make_plugin(tmp_path, "small", rule="x" * 100)
    baseline = tmp_path / "tools" / "launch-context-budget.json"
    baseline.parent.mkdir(parents=True)
    assert budget.main(["--repo", str(tmp_path), "--baseline", str(baseline), "--init-baseline"]) == 0
    assert budget.main(["--repo", str(tmp_path), "--baseline", str(baseline), "--init-baseline"]) == 1


def test_disable_model_invocation_skills_excluded_from_launch_catalog(tmp_path: Path) -> None:
    _make_plugin(tmp_path, "quiet", skill_desc="visible")
    hidden = tmp_path / "plugins" / "quiet" / "skills" / "manual-only"
    hidden.mkdir(parents=True)
    (hidden / "SKILL.md").write_text(
        "---\nname: manual-only\ndescription: 'never listed'\ndisable-model-invocation: true\n---\n",
        encoding="utf-8",
    )
    audit = budget.audit_repo(tmp_path)
    assert audit["plugins"]["quiet"]["skills_count"] == 1


def test_wire_snapshot_gate_enforces_thresholds_and_forbids_session_guidance(tmp_path: Path) -> None:
    snap = tmp_path / "analysis.json"
    snap.write_text(json.dumps({
        "schema": "copilot-extensions.client-request-analysis",
        "version": 1,
        "request": {"original_wire_utf8_bytes": 90_000, "message_text_utf8_bytes": 42_000},
        "builtin_prompt": {"system_message_utf8_bytes": 38_000},
        "instruction_files": {
            "present_paths": [
                "AGENTS.md",
                "<session>/instructions/agent-worktrees/session-guidance.instructions.md",
            ],
        },
    }), encoding="utf-8")
    summary, errors = budget.check_wire_snapshot(
        snap,
        max_wire_bytes=80_000,
        max_message_text_bytes=40_000,
        max_system_bytes=35_000,
        forbid_session_guidance=True,
    )
    assert summary["wire_bytes"] == 90_000
    assert len(errors) == 4
    assert any("session-guidance loaded on wire" in err for err in errors)

    # Missing original_wire_utf8_bytes or inventory warnings must fail closed.
    incomplete = tmp_path / "incomplete.json"
    incomplete.write_text(json.dumps({
        "schema": "copilot-extensions.client-request-analysis",
        "version": 1,
        "request": {"canonical_json_utf8_bytes": 10_000, "message_text_utf8_bytes": None},
        "builtin_prompt": {"system_message_utf8_bytes": 4_000},
        "instruction_files": {"present_paths": ["AGENTS.md"], "match_evidence": {"complete": True}},
        "inventory_coverage": {"session_instruction_inventory": "selected_session"},
        "warnings": [{"kind": "inventory_file_unreadable"}],
    }), encoding="utf-8")
    _, cov_errors = budget.check_wire_snapshot(
        incomplete, max_wire_bytes=50_000, max_message_text_bytes=50_000, forbid_session_guidance=True,
    )
    assert any("missing or invalid request.original_wire_utf8_bytes" in err for err in cov_errors)
    assert any("missing or invalid request.message_text_utf8_bytes" in err for err in cov_errors)
    assert any("cannot verify absence of session-guidance" in err for err in cov_errors)
