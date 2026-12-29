"""Focused tests for installer bloat auditing, shrink-only ratcheting, and timings ledgers."""
from __future__ import annotations

import json
from pathlib import Path

import check_installer_bloat as bloat


def _seed_repo(root: Path, *, dup_in_worktrees: bool = False, preflight_spawns: int = 0) -> None:
    sb = root / "libs" / "versioned-runtime" / "standalone_build.py"
    sb.parent.mkdir(parents=True, exist_ok=True)
    sb.write_text(
        'APPLICATION_RESOURCES = {\n'
        '    "agent_worktrees": ("scripts/**/*",),\n'
        '}\n',
        encoding="utf-8",
    )
    aw_scripts = root / "plugins" / "agent-worktrees" / "scripts"
    aw_scripts.mkdir(parents=True, exist_ok=True)
    (root / "plugins" / "agent-worktrees" / "pyproject.toml").write_text(
        '[project]\nname = "agent-worktrees"\n', encoding="utf-8",
    )
    (aw_scripts / "installer_engine.py").write_text("x = 1\n", encoding="utf-8")
    if dup_in_worktrees:
        nested = aw_scripts / "nested"
        nested.mkdir(parents=True, exist_ok=True)
        (nested / "installer_engine.py").write_text("x = 1\n", encoding="utf-8")
    if preflight_spawns:
        plan = (
            root / "plugins" / "agent-worktrees" / "src" / "agent_worktrees" / "update_runtime_plan.py"
        )
        plan.parent.mkdir(parents=True, exist_ok=True)
        calls = "\n".join("subprocess.run(['echo'])" for _ in range(preflight_spawns))
        plan.write_text(f"import subprocess\n{calls}\n", encoding="utf-8")


def test_ratchet_blocks_growth_and_refresh_only_tightens(tmp_path: Path) -> None:
    _seed_repo(tmp_path, dup_in_worktrees=True, preflight_spawns=2)
    audit = bloat.audit_repo(tmp_path)
    cfg = bloat.build_refreshed_config(audit, initialize=True)

    assert audit["application_resources"]["agent_worktrees"]["duplicate_py_names"] == 1
    assert audit["application_resources"]["agent_worktrees"]["max_duplicate_copies"] == 2
    assert audit["preflight"]["subprocess_call_sites"] == 2
    assert bloat.check_budget(audit, cfg) == []
    strict_errors = bloat.check_budget(audit, cfg, strict_target=True)
    assert any("duplicate_py_names=1 exceeds target 0" in e for e in strict_errors)
    assert any("preflight.subprocess_call_sites=2 exceeds target 0" in e for e in strict_errors)

    # Adding a 3rd duplicate copy must fail immediately.
    third = tmp_path / "plugins" / "agent-worktrees" / "scripts" / "third"
    third.mkdir(parents=True)
    (third / "installer_engine.py").write_text("x = 1\n", encoding="utf-8")
    grown = bloat.audit_repo(tmp_path)
    errors = bloat.check_budget(grown, cfg)
    assert any("max_duplicate_copies=3 exceeds baseline 2" in e for e in errors)

    # --refresh-baseline must NEVER raise an existing ceiling.
    refreshed_grown = bloat.build_refreshed_config(grown, cfg)
    assert refreshed_grown["baselines"]["application_resources"]["agent_worktrees"]["max_duplicate_copies"] == 2

    # Removing duplicates drops the baseline permanently and passes strict target.
    (third / "installer_engine.py").unlink()
    (tmp_path / "plugins" / "agent-worktrees" / "scripts" / "nested" / "installer_engine.py").unlink()
    shrunk = bloat.audit_repo(tmp_path)
    refreshed_shrunk = bloat.build_refreshed_config(shrunk, cfg)
    assert "application_resources" not in refreshed_shrunk["baselines"]
    assert bloat.check_budget(shrunk, refreshed_shrunk) == []


def test_init_baseline_refuses_overwrite(tmp_path: Path) -> None:
    _seed_repo(tmp_path)
    bpath = tmp_path / "tools" / "installer-performance-budget.json"
    assert bloat.main(["--repo", str(tmp_path), "--baseline", str(bpath), "--init-baseline"]) == 0
    assert bloat.main(["--repo", str(tmp_path), "--baseline", str(bpath), "--init-baseline"]) == 1


def test_timings_ledger_enforces_5min_ceiling_log_liveness_and_diagnostics(tmp_path: Path) -> None:
    cfg = bloat.build_refreshed_config(bloat.audit_repo(tmp_path), initialize=True)
    ok_ledger = {
        "schema": bloat.TIMINGS_SCHEMA,
        "update_kind": "full_suite",
        "total_s": 142.5,
        "max_log_silence_s": 12.0,
        "missing_diagnostics": False,
    }
    assert bloat.check_timings_ledger(ok_ledger, cfg) == []

    bad_ledger = {
        "schema": bloat.TIMINGS_SCHEMA,
        "update_kind": "full_suite",
        "total_s": 6472.9,
        "max_log_silence_s": 4513.0,
        "missing_diagnostics": True,
    }
    errors = bloat.check_timings_ledger(bad_ledger, cfg)
    assert any("total_s=6472.90s exceeds full_suite ceiling 300s" in e for e in errors)
    assert any("max_log_silence_s=4513.00s exceeds ceiling 30s" in e for e in errors)
    assert any("missing_diagnostics=true" in e for e in errors)

    ledger_path = tmp_path / "timings.json"
    ledger_path.write_text(json.dumps(bad_ledger), encoding="utf-8")
    _seed_repo(tmp_path)
    bpath = tmp_path / "tools" / "installer-performance-budget.json"
    assert bloat.main(["--repo", str(tmp_path), "--baseline", str(bpath), "--init-baseline"]) == 0
    assert bloat.main([
        "--repo", str(tmp_path), "--baseline", str(bpath), "--timings-ledger", str(ledger_path),
    ]) == 1
