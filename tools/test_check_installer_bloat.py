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
    assert any("missing_diagnostics to be exactly false" in e for e in errors)

    # Reject NaN / Inf and missing or non-boolean missing_diagnostics values.
    nan_ledger = {
        "schema": bloat.TIMINGS_SCHEMA,
        "update_kind": "full_suite",
        "total_s": float("nan"),
        "max_log_silence_s": float("inf"),
    }
    nan_errors = bloat.check_timings_ledger(nan_ledger, cfg)
    assert any("finite non-negative total_s" in e for e in nan_errors)
    assert any("finite non-negative max_log_silence_s" in e for e in nan_errors)
    assert any("missing_diagnostics to be exactly false" in e for e in nan_errors)

    for bad_diag in (None, 0, 1, "false", True):
        diag_errors = bloat.check_timings_ledger({**ok_ledger, "missing_diagnostics": bad_diag}, cfg)
        assert any("missing_diagnostics to be exactly false" in e for e in diag_errors)

    ledger_path = tmp_path / "timings.json"
    ledger_path.write_text(json.dumps(bad_ledger), encoding="utf-8")
    _seed_repo(tmp_path)
    bpath = tmp_path / "tools" / "installer-performance-budget.json"
    assert bloat.main(["--repo", str(tmp_path), "--baseline", str(bpath), "--init-baseline"]) == 0
    assert bloat.main([
        "--repo", str(tmp_path), "--baseline", str(bpath), "--timings-ledger", str(ledger_path),
    ]) == 1


def test_inventory_matches_builder_suffixes_metadata_fallbacks_and_engine_copy_count(
    tmp_path: Path,
) -> None:
    sb = tmp_path / "libs" / "versioned-runtime" / "standalone_build.py"
    sb.parent.mkdir(parents=True, exist_ok=True)
    sb.write_text(
        'APPLICATION_RESOURCES = {"agent_worktrees": ("scripts/**/*",)}\n'
        'APPLICATION_METADATA_RESOURCES = {"agent_worktrees": ("scripts/meta.txt",)}\n'
        'APPLICATION_SOURCE_FALLBACKS = {"agent_worktrees": (("scripts/fb", "../../shared", ("extra.py",)),)}\n',
        encoding="utf-8",
    )
    (tmp_path / "shared").mkdir(parents=True)
    (tmp_path / "shared" / "extra.py").write_text("y = 2\n", encoding="utf-8")
    aw_scripts = tmp_path / "plugins" / "agent-worktrees" / "scripts"
    aw_scripts.mkdir(parents=True)
    (tmp_path / "plugins" / "agent-worktrees" / "pyproject.toml").write_text(
        '[project]\nname = "agent-worktrees"\n', encoding="utf-8",
    )
    (aw_scripts / "installer_engine.py").write_text("x = 1\n", encoding="utf-8")
    (aw_scripts / "nested").mkdir()
    (aw_scripts / "nested" / "installer_engine.py").write_text("x = 1\n", encoding="utf-8")
    (aw_scripts / "meta.txt").write_text("version=1\n", encoding="utf-8")
    # Excluded by builder suffix allowlist and not in metadata: must not be counted.
    (aw_scripts / "README.md").write_text("# ignored\n", encoding="utf-8")

    audit = bloat.audit_repo(tmp_path)
    app = audit["application_resources"]["agent_worktrees"]
    # 2 installer_engine.py + 1 meta.txt + 1 fallback extra.py = 4 files (README.md excluded)
    assert app["files"] == 4
    assert app["py_files"] == 3
    assert audit["plugin_scripts"]["vendored_installer_engine_copies"] == 2


def test_preflight_counts_all_subprocess_spawning_apis_and_sourceless_assets(
    tmp_path: Path,
) -> None:
    sb = tmp_path / "libs" / "versioned-runtime" / "standalone_build.py"
    sb.parent.mkdir(parents=True, exist_ok=True)
    sb.write_text(
        'APPLICATION_RESOURCES = {"agent_worktrees": ("scripts/**/*",)}\n',
        encoding="utf-8",
    )
    # Source-less pre-embedded _runtime_assets fallback (no scripts/ directory)
    embedded = tmp_path / "plugins" / "agent-worktrees" / "src" / "agent_worktrees" / "_runtime_assets"
    embedded.mkdir(parents=True, exist_ok=True)
    (embedded / "blob.bin").write_bytes(b"x" * 1_500_001)

    plan = (
        tmp_path / "plugins" / "agent-worktrees" / "src" / "agent_worktrees" / "update_runtime_plan.py"
    )
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(
        "import subprocess\n"
        "subprocess.call(['a'])\n"
        "subprocess.getoutput('b')\n"
        "subprocess.getstatusoutput('c')\n",
        encoding="utf-8",
    )

    audit = bloat.audit_repo(tmp_path)
    assert audit["preflight"]["subprocess_call_sites"] == 3
    assert audit["application_resources"]["agent_worktrees"]["files"] == 1
    assert audit["application_resources"]["agent_worktrees"]["bytes"] == 1_500_001
    errors = bloat.check_budget(audit, {"schema": bloat.SCHEMA, "targets": bloat.DEFAULT_TARGETS, "baselines": {}})
    assert any("application_resources.agent_worktrees.bytes=1,500,001 exceeds target" in e for e in errors)
    assert any("preflight.subprocess_call_sites=3 exceeds target 0" in e for e in errors)


def test_canonical_only_installer_engine_growth_triggers_byte_budget(
    tmp_path: Path, monkeypatch: object,
) -> None:
    import pytest

    mp = monkeypatch
    assert isinstance(mp, pytest.MonkeyPatch)
    sb = tmp_path / "libs" / "versioned-runtime" / "standalone_build.py"
    sb.parent.mkdir(parents=True, exist_ok=True)
    sb.write_text(
        'APPLICATION_RESOURCES = {"agent_worktrees": ("scripts/**/*",)}\n',
        encoding="utf-8",
    )
    canonical = tmp_path / "libs" / "installer-engine" / "installer_engine.py"
    canonical.parent.mkdir(parents=True, exist_ok=True)
    canonical.write_bytes(b"a" * 100)

    aw_scripts = tmp_path / "plugins" / "agent-worktrees" / "scripts"
    aw_scripts.mkdir(parents=True)
    (tmp_path / "plugins" / "agent-worktrees" / "pyproject.toml").write_text(
        '[project]\nname = "agent-worktrees"\n', encoding="utf-8",
    )
    local_copy = aw_scripts / "installer_engine.py"
    local_copy.write_bytes(b"a" * 100)

    mp.setattr(
        bloat,
        "_materialized_file_projection",
        lambda _repo: {local_copy.resolve(): canonical},
    )
    before = bloat.audit_repo(tmp_path)
    cfg = bloat.build_refreshed_config(before, initialize=True)
    # Grow ONLY the canonical libs/installer-engine/installer_engine.py, leaving scripts/ untouched.
    canonical.write_bytes(b"a" * 1_600_000)
    after = bloat.audit_repo(tmp_path)
    assert after["application_resources"]["agent_worktrees"]["bytes"] == 1_600_000
    assert after["plugin_scripts"]["total_scripts_bytes"] == 1_600_000
    errors = bloat.check_budget(after, cfg)
    assert any("application_resources.agent_worktrees.bytes=1,600,000 exceeds" in e for e in errors)


def test_text_byte_audit_normalizes_crlf_across_platforms(tmp_path: Path) -> None:
    lf = tmp_path / "sample_lf.py"
    crlf = tmp_path / "sample_crlf.py"
    lf.write_bytes(b"a = 1\nb = 2\n")
    crlf.write_bytes(b"a = 1\r\nb = 2\r\n")
    assert bloat._normalized_byte_size(lf) == bloat._normalized_byte_size(crlf) == 12


def test_matches_any_glob_enforces_segment_boundaries() -> None:
    patterns = (
        "scripts/*",
        "scripts/_lifecycle_human/*",
        "scripts/installation-context/*",
        "scripts/project-manager-release/**/*",
    )
    assert bloat._matches_any_glob("scripts/installer_engine.py", patterns) is True
    assert bloat._matches_any_glob("scripts/_lifecycle_human/helper.py", patterns) is True
    assert bloat._matches_any_glob("scripts/installation-context/installation_context.py", patterns) is True
    assert bloat._matches_any_glob("scripts/project-manager-release/runtime_recovery.py", patterns) is True
    assert bloat._matches_any_glob("scripts/project-manager-release/tools/local_install_source.py", patterns) is True
    assert bloat._matches_any_glob("_runtime_admission/libs/installer-engine/installer_engine.py", ("scripts/**/*",)) is False
    assert bloat._matches_any_glob("_runtime_admission/toolkit.json", ("scripts/**/*",)) is False


def test_packaged_assets_projection_counts_release_files_and_duplicates(
    tmp_path: Path, monkeypatch: object,
) -> None:
    import pytest

    mp = monkeypatch
    assert isinstance(mp, pytest.MonkeyPatch)
    sb = tmp_path / "libs" / "versioned-runtime" / "standalone_build.py"
    sb.parent.mkdir(parents=True, exist_ok=True)
    sb.write_text(
        'APPLICATION_RESOURCES = {\n'
        '    "agent_worktrees": ("scripts/*", "scripts/project-manager-release/**/*"),\n'
        '}\n',
        encoding="utf-8",
    )
    canonical = tmp_path / "libs" / "installer-engine" / "installer_engine.py"
    canonical.parent.mkdir(parents=True, exist_ok=True)
    canonical.write_bytes(b"x" * 500)

    plugin = tmp_path / "plugins" / "agent-worktrees"
    (plugin / "scripts").mkdir(parents=True)
    (plugin / "pyproject.toml").write_text('[project]\nname = "agent-worktrees"\n', encoding="utf-8")
    (plugin / "scripts" / "installer_engine.py").write_bytes(b"x" * 500)
    (plugin / "packaged-assets.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.packaged-assets",
            "version": 2,
            "groups": [{
                "canonicalDir": "libs/installer-engine",
                "payloadDir": "scripts/project-manager-release/libs/installer-engine",
                "files": ["installer_engine.py"],
            }],
        }),
        encoding="utf-8",
    )
    mp.setattr(bloat, "_materialized_file_projection", lambda _repo: {})
    audit = bloat.audit_repo(tmp_path)
    aw = audit["application_resources"]["agent_worktrees"]
    assert aw["files"] == 2
    assert aw["py_files"] == 2
    assert aw["bytes"] == 1000
    assert aw["duplicate_py_names"] == 1
    assert aw["max_duplicate_copies"] == 2
    # Checked-in plugin_scripts stays scoped to on-disk/installer-engine scripts only.
    assert audit["plugin_scripts"]["total_scripts_py_files"] == 1


def test_packaged_assets_projection_covers_launch_wrapper_and_ungrouped_formats(
    tmp_path: Path, monkeypatch: object,
) -> None:
    import pytest

    mp = monkeypatch
    assert isinstance(mp, pytest.MonkeyPatch)
    sb = tmp_path / "libs" / "versioned-runtime" / "standalone_build.py"
    sb.parent.mkdir(parents=True, exist_ok=True)
    sb.write_text(
        'APPLICATION_RESOURCES = {\n'
        '    "agent_worktrees": ("scripts/*", "scripts/extra/**/*"),\n'
        '    "worktree_manager": ("scripts/*", "scripts/libs/payload-invocation/*.py"),\n'
        '}\n',
        encoding="utf-8",
    )
    payload_lib = tmp_path / "libs" / "payload-invocation"
    payload_lib.mkdir(parents=True, exist_ok=True)
    (payload_lib / "generate.py").write_bytes(b"g" * 300)
    (payload_lib / "helper.py").write_bytes(b"h" * 200)

    # 1. worktree-manager launch-wrapper-assets.json (v1)
    wm = tmp_path / "worktree-manager"
    (wm / "scripts").mkdir(parents=True)
    (wm / "launch-wrapper-assets.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.launch-wrapper-assets",
            "version": 1,
            "canonicalDir": "libs/payload-invocation",
            "payloadDir": "scripts/libs/payload-invocation",
            "files": ["generate.py"],
        }),
        encoding="utf-8",
    )
    # 2. ungrouped packaged-assets.json v1 and v2
    aw = tmp_path / "plugins" / "agent-worktrees"
    (aw / "scripts").mkdir(parents=True)
    (aw / "pyproject.toml").write_text('[project]\nname = "agent-worktrees"\n', encoding="utf-8")
    mp.setattr(bloat, "_materialized_file_projection", lambda _repo: {})

    for version, payload_dir in ((1, "scripts"), (2, "scripts/extra/nested")):
        (aw / "packaged-assets.json").write_text(
            json.dumps({
                "schema": "copilot-extensions.packaged-assets",
                "version": version,
                "canonicalDir": "libs/payload-invocation",
                "payloadDir": payload_dir,
                "files": ["helper.py"],
            }),
            encoding="utf-8",
        )
        audit = bloat.audit_repo(tmp_path)
        assert audit["application_resources"]["worktree_manager"]["files"] == 1
        assert audit["application_resources"]["worktree_manager"]["bytes"] == 300
        assert audit["application_resources"]["agent_worktrees"]["files"] == 1
        assert audit["application_resources"]["agent_worktrees"]["bytes"] == 200







