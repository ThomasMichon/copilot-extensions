"""Tests for complete materialized marketplace export inside local-promotion footprints."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time

import pytest

_TOOLS_DIR = Path(__file__).resolve().parent
_WM_SRC = _TOOLS_DIR.parent / "worktree-manager" / "src"
for _entry in (str(_TOOLS_DIR), str(_WM_SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import _local_promoted_marketplace as marketplace
import local_install_source
import local_promoted_footprint as producer
import prepare_runtime_source as preparation
import test_local_promoted_footprint as base_tests
from worktree_manager import promoted_footprint

_CREATION_FLAGS: int = int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if sys.platform == "win32" else 0


@pytest.fixture(autouse=True)
def _clean_git_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.upper().startswith("GIT_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)


def _write_full_marketplace(repo: Path) -> str:
    (repo / ".github" / "plugin").mkdir(parents=True, exist_ok=True)
    (repo / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps(
            {
                "name": "copilot-extensions",
                "plugins": [
                    {"name": "demo-app", "source": "plugins/demo-app"},
                    {"name": "efforts", "source": "./plugins/efforts"},
                ],
            },
            indent=2,
        ) + "\n",
        encoding="utf-8",
    )

    # Runtime plugin with skills, rules, hooks, agents, extensions, scripts, plus tests/ residue.
    demo = repo / "plugins" / "demo-app"
    (demo / "plugin.json").write_text(json.dumps({"name": "demo-app", "version": "0.1.0"}), encoding="utf-8")
    (demo / "skills" / "worktree").mkdir(parents=True, exist_ok=True)
    (demo / "skills" / "worktree" / "SKILL.md").write_text("# Demo Skill\n", encoding="utf-8")
    (demo / "rules").mkdir(parents=True, exist_ok=True)
    (demo / "rules" / "demo.mdc").write_text("---\nalwaysApply: true\n---\nDemo rule\n", encoding="utf-8")
    (demo / "hooks").mkdir(parents=True, exist_ok=True)
    (demo / "hooks" / "hooks.json").write_text(json.dumps({"hooks": []}), encoding="utf-8")
    (demo / "agents").mkdir(parents=True, exist_ok=True)
    (demo / "agents" / "helper.agent.md").write_text("# Helper\n", encoding="utf-8")
    (demo / "extensions" / "demo-ext").mkdir(parents=True, exist_ok=True)
    (demo / "extensions" / "demo-ext" / "extension.mjs").write_text("export default {};\n", encoding="utf-8")
    (demo / "scripts").mkdir(parents=True, exist_ok=True)
    hook_sh = demo / "scripts" / "session-start.sh"
    hook_sh.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    if os.name != "nt":
        hook_sh.chmod(0o755)
    (demo / "tests").mkdir(parents=True, exist_ok=True)
    (demo / "tests" / "test_demo.py").write_text("def test_noop(): pass\n", encoding="utf-8")
    (demo / "libs" / "shared" / "tests").mkdir(parents=True, exist_ok=True)
    (demo / "libs" / "shared" / "tests" / "test_lib.py").write_text("def test_lib(): pass\n", encoding="utf-8")
    (demo / "libs" / "shared" / "src").mkdir(parents=True, exist_ok=True)
    (demo / "libs" / "shared" / "src" / "shared.py").write_text("X = 1\n", encoding="utf-8")

    # Payload-only plugin with skills, rules, and tests/ residue.
    efforts = repo / "plugins" / "efforts"
    efforts.mkdir(parents=True, exist_ok=True)
    (efforts / "plugin.json").write_text(
        json.dumps({"name": "efforts", "version": "0.2.0", "runtimeScope": "none"}),
        encoding="utf-8",
    )
    (efforts / "skills" / "planning-efforts").mkdir(parents=True, exist_ok=True)
    (efforts / "skills" / "planning-efforts" / "SKILL.md").write_text("# Efforts\n", encoding="utf-8")
    (efforts / "rules").mkdir(parents=True, exist_ok=True)
    (efforts / "rules" / "completion-gate.mdc").write_text("Complete all items.\n", encoding="utf-8")
    (efforts / "tests").mkdir(parents=True, exist_ok=True)
    (efforts / "tests" / "test_efforts.py").write_text("def test_efforts(): pass\n", encoding="utf-8")

    return base_tests._commit(repo, "Add full marketplace with runtime and payload-only plugins")


def _make_distinct_composition_tree(repo: Path, commit: str, generated_rel: str, content: str) -> str:
    """Create a real Git tree distinct from ``commit`` carrying a generated asset absent from ``commit``."""
    blob = subprocess.check_output(
        ["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
        input=content, text=True, creationflags=_CREATION_FLAGS,
    ).strip()
    with tempfile.TemporaryDirectory() as idx_dir:
        idx = Path(idx_dir) / "index"
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_INDEX_FILE=str(idx), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        subprocess.run(["git", "-C", str(repo), "read-tree", commit], env=env, check=True)
        subprocess.run(
            ["git", "-C", str(repo), "update-index", "--add", "--cacheinfo", f"100755,{blob},{generated_rel}"],
            env=env, check=True,
        )
        return subprocess.check_output(
            ["git", "-C", str(repo), "write-tree"], env=env, text=True,
        ).strip()


def test_promote_local_exports_complete_materialized_marketplace_and_validates_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, _dev_commit = base_tests._make_repo(tmp_path)
    dev_commit = _write_full_marketplace(repo)
    source_tree = base_tests._git(repo, "rev-parse", f"{dev_commit}^{{tree}}")
    generated_rel = "plugins/demo-app/bin/materialized-wrapper.sh"
    comp_tree = _make_distinct_composition_tree(
        repo, dev_commit, generated_rel, "#!/bin/sh\necho materialized\n",
    )
    assert comp_tree != source_tree

    base_tests._install_fake_pipeline(monkeypatch)
    real_fake_compose = local_install_source.compose

    def compose_with_distinct_tree(*args: object, **kwargs: object) -> dict[str, object]:
        record: dict[str, object] = real_fake_compose(*args, **kwargs)  # type: ignore[arg-type]
        composition = record.get("composition")
        assert isinstance(composition, dict)
        composition["tree"] = comp_tree
        return record

    monkeypatch.setattr(local_install_source, "compose", compose_with_distinct_tree)
    output = tmp_path / "promoted"

    result = producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert result["action"] == "promoted"
    root_manifest = result["manifest"]
    # Constant-target contract: no volatile generations/<id> path appears anywhere in the active manifest.
    assert "generation_dir" not in root_manifest
    assert root_manifest["marketplace_dir"] == "marketplace"
    assert "persistent_marketplace_dir" not in root_manifest
    assert root_manifest["composition_tree"] == comp_tree
    assert not (output / "generations").exists()

    validated = promoted_footprint.validate_promoted_directory(output)
    market_dir = promoted_footprint.promoted_marketplace_dir(output, validated)
    assert market_dir == output / "marketplace"
    assert validated["marketplace_root"] == str(market_dir)

    # Full payload for BOTH runtime and payload-only plugins is present, including
    # the generated asset that exists ONLY in composition_tree (not dev_commit).
    assert (market_dir / ".github" / "plugin" / "marketplace.json").is_file()
    assert (market_dir / generated_rel).read_text(encoding="utf-8") == "#!/bin/sh\necho materialized\n"
    assert (market_dir / "plugins" / "demo-app" / "plugin.json").is_file()
    assert (market_dir / "plugins" / "demo-app" / "skills" / "worktree" / "SKILL.md").is_file()
    assert (market_dir / "plugins" / "demo-app" / "rules" / "demo.mdc").is_file()
    assert (market_dir / "plugins" / "demo-app" / "hooks" / "hooks.json").is_file()
    assert (market_dir / "plugins" / "demo-app" / "agents" / "helper.agent.md").is_file()
    assert (market_dir / "plugins" / "demo-app" / "extensions" / "demo-ext" / "extension.mjs").is_file()
    assert (market_dir / "plugins" / "demo-app" / "libs" / "shared" / "src" / "shared.py").is_file()
    assert (market_dir / "plugins" / "efforts" / "plugin.json").is_file()
    assert (market_dir / "plugins" / "efforts" / "skills" / "planning-efforts" / "SKILL.md").is_file()
    assert (market_dir / "plugins" / "efforts" / "rules" / "completion-gate.mdc").is_file()

    # Executable mode preserved on POSIX.
    script_path = market_dir / "plugins" / "demo-app" / "scripts" / "session-start.sh"
    assert script_path.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(script_path.stat().st_mode) & 0o111

    # Zero .changefiles, zero tests/ or vendored-lib tests/ residue, sibling receipt outside marketplace/.
    assert not (market_dir / ".changefiles").exists()
    assert not (market_dir / "plugins" / "demo-app" / "tests").exists()
    assert not (market_dir / "plugins" / "demo-app" / "libs" / "shared" / "tests").exists()
    assert not (market_dir / "plugins" / "efforts" / "tests").exists()
    assert not (market_dir / marketplace.MARKETPLACE_MANIFEST_NAME).exists()
    assert (output / marketplace.MARKETPLACE_MANIFEST_NAME).is_file()


def test_existing_matches_detects_marketplace_tampering_and_reuses_without_composition_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, _dev_commit = base_tests._make_repo(tmp_path)
    dev_commit = _write_full_marketplace(repo)
    comp_tree = _make_distinct_composition_tree(
        repo, dev_commit, "plugins/efforts/generated.txt", "materialized-only\n",
    )
    calls: list[str] = []
    base_tests._install_fake_pipeline(monkeypatch, calls=calls)
    real_fake_compose = local_install_source.compose

    def compose_with_distinct_tree(*args: object, **kwargs: object) -> dict[str, object]:
        record: dict[str, object] = real_fake_compose(*args, **kwargs)  # type: ignore[arg-type]
        composition = record.get("composition")
        assert isinstance(composition, dict)
        composition["tree"] = comp_tree
        return record

    monkeypatch.setattr(local_install_source, "compose", compose_with_distinct_tree)
    output = tmp_path / "promoted"

    first = producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert first["action"] == "promoted"
    assert (output / "marketplace" / "plugins" / "efforts" / "generated.txt").read_text(
        encoding="utf-8",
    ) == "materialized-only\n"
    assert len(calls) == 2

    # Reuse succeeds via marketplace-manifest.json even when reading composition_tree from Git fails.
    real_git = preparation._git

    def forbid_composition_tree_reads(source: Path, *arguments: str, **kwargs: object) -> str:
        if any(comp_tree in arg for arg in arguments):
            raise AssertionError(f"Reuse must not read composition_tree from Git: {arguments}")
        return real_git(source, *arguments, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(preparation, "_git", forbid_composition_tree_reads)
    try:
        unchanged = producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
        assert unchanged["action"] == "unchanged"
        assert len(calls) == 2
    finally:
        monkeypatch.setattr(preparation, "_git", real_git)

    # 1. Modified payload invalidates reuse and cannot be retained as a rollback backup.
    skill_file = output / "marketplace" / "plugins" / "efforts" / "skills" / "planning-efforts" / "SKILL.md"
    original = skill_file.read_bytes()
    skill_file.write_bytes(b"# Tampered\n")
    with pytest.raises(producer.LocalPromotionError, match="Existing marketplace cannot be backed up: .*digest mismatch"):
        producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert skill_file.read_bytes() == b"# Tampered\n"
    skill_file.write_bytes(original)

    # 2. Injecting an extra file inside marketplace/ also invalidates reuse.
    rogue = output / "marketplace" / "plugins" / "efforts" / "rogue.txt"
    rogue.write_text("injected\n", encoding="utf-8")
    with pytest.raises(producer.LocalPromotionError, match="Existing marketplace cannot be backed up: .*files on disk"):
        producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert rogue.read_text(encoding="utf-8") == "injected\n"
    rogue.unlink()

    # 3. On POSIX, stripping execute bits invalidates reuse even when the file bytes match.
    if os.name != "nt":
        script_path = output / "marketplace" / "plugins" / "demo-app" / "scripts" / "session-start.sh"
        assert stat.S_IMODE(script_path.stat().st_mode) & 0o111
        script_path.chmod(0o644)
        with pytest.raises(producer.LocalPromotionError, match="Existing marketplace cannot be backed up: .*mode mismatch"):
            producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
        assert not stat.S_IMODE(script_path.stat().st_mode) & 0o111


def test_restore_discards_only_unlisted_marketplace_bytecode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, _dev_commit = base_tests._make_repo(tmp_path)
    dev_commit = _write_full_marketplace(repo)
    base_tests._install_fake_pipeline(monkeypatch)
    output = tmp_path / "promoted"
    producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")

    relative = Path("plugins/efforts/__pycache__/helper.cpython-313.pyc")
    cached = output / "marketplace" / relative
    cached.parent.mkdir(parents=True)
    cached.write_bytes(b"locally generated")
    second = producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv", force=True)
    backup = Path(second["previous_backup"])
    backup_bytecode = backup / "marketplace" / relative
    assert backup_bytecode.read_bytes() == b"locally generated"

    rogue = backup_bytecode.parent / "unexpected.py"
    rogue.write_text("unexpected\n", encoding="utf-8")
    restore_target = tmp_path / "restored"
    with pytest.raises(producer.LocalPromotionError, match="files on disk differ"):
        producer.restore_local(restore_target, backup)
    assert not restore_target.exists()
    rogue.unlink()

    assert producer.restore_local(restore_target, backup)["action"] == "restored"
    assert not (restore_target / "marketplace" / relative).exists()
    assert backup_bytecode.read_bytes() == b"locally generated"


def test_retry_recovers_interrupted_marketplace_without_archiving_partial_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, _dev_commit = base_tests._make_repo(tmp_path)
    dev_commit = _write_full_marketplace(repo)
    base_tests._install_fake_pipeline(monkeypatch)
    output = tmp_path / "promoted"
    producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")

    marker = output / ".local-promotion-in-progress.json"
    prior_marker = b'{"nonce":"interrupted-before-selector"}\n'
    marker.write_bytes(prior_marker)
    payload = output / "marketplace" / "plugins" / "efforts" / "skills" / "planning-efforts" / "SKILL.md"
    payload.write_bytes(b"payload moved before selector")

    def fail_selector(_source: Path, _destination: Path) -> None:
        raise OSError("second selector publication failed")

    with monkeypatch.context() as retry:
        retry.setattr(producer, "_replace_selector", fail_selector)
        with pytest.raises(OSError, match="second selector publication failed"):
            producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert marker.read_bytes() == prior_marker
    assert payload.read_bytes() == b"payload moved before selector"

    repaired = producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert repaired["action"] == "promoted"
    assert "previous_backup" not in repaired
    assert not marker.exists()
    assert payload.read_text(encoding="utf-8") == "# Efforts\n"


def test_export_marketplace_fails_closed_on_missing_plugin_json_vendor_pointer_and_symlinks(
    tmp_path: Path,
) -> None:
    repo, _main_commit, _dev_commit = base_tests._make_repo(tmp_path)
    (repo / ".github" / "plugin").mkdir(parents=True, exist_ok=True)
    (repo / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({"name": "copilot-extensions", "plugins": [{"name": "efforts", "source": "plugins/efforts"}]}),
        encoding="utf-8",
    )
    (repo / "plugins" / "efforts" / "skills").mkdir(parents=True, exist_ok=True)
    (repo / "plugins" / "efforts" / "skills" / "SKILL.md").write_text("# No manifest\n", encoding="utf-8")
    missing_pj_commit = base_tests._commit(repo, "Plugin missing plugin.json")
    missing_pj_tree = base_tests._git(repo, "rev-parse", f"{missing_pj_commit}^{{tree}}")

    staged = tmp_path / "staged-1"
    staged.mkdir()
    with pytest.raises(marketplace.LocalPromotionError, match="missing plugin.json"):
        marketplace.export_marketplace(
            repo,
            source_commit=missing_pj_commit,
            source_tree=missing_pj_tree,
            composition_tree=missing_pj_tree,
            staged=staged,
            deadline=time.monotonic() + 60.0,
        )

    # Unmaterialized VENDOR_POINTER.json inside plugin fails closed.
    (repo / "plugins" / "efforts" / "plugin.json").write_text(json.dumps({"name": "efforts"}), encoding="utf-8")
    (repo / "plugins" / "efforts" / "libs" / "shared").mkdir(parents=True, exist_ok=True)
    (repo / "plugins" / "efforts" / "libs" / "shared" / "VENDOR_POINTER.json").write_text("{}", encoding="utf-8")
    vp_commit = base_tests._commit(repo, "Add VENDOR_POINTER.json")
    vp_tree = base_tests._git(repo, "rev-parse", f"{vp_commit}^{{tree}}")

    staged2 = tmp_path / "staged-2"
    staged2.mkdir()
    with pytest.raises(marketplace.LocalPromotionError, match="VENDOR_POINTER.json"):
        marketplace.export_marketplace(
            repo,
            source_commit=vp_commit,
            source_tree=vp_tree,
            composition_tree=vp_tree,
            staged=staged2,
            deadline=time.monotonic() + 60.0,
        )

    # Tracked symlink inside plugin fails closed (using git update-index so it works even on Windows).
    (repo / "plugins" / "efforts" / "libs" / "shared" / "VENDOR_POINTER.json").unlink()
    clean_commit = base_tests._commit(repo, "Clean efforts plugin")
    blob = subprocess.check_output(
        ["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
        input="../outside", text=True, creationflags=_CREATION_FLAGS,
    ).strip()
    with tempfile.TemporaryDirectory() as idx_dir:
        idx = Path(idx_dir) / "index"
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_INDEX_FILE=str(idx), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        subprocess.run(["git", "-C", str(repo), "read-tree", clean_commit], env=env, check=True)
        subprocess.run(
            ["git", "-C", str(repo), "update-index", "--add", "--cacheinfo", f"120000,{blob},plugins/efforts/link"],
            env=env, check=True,
        )
        sym_tree = subprocess.check_output(
            ["git", "-C", str(repo), "write-tree"], env=env, text=True,
        ).strip()

    staged3 = tmp_path / "staged-3"
    staged3.mkdir()
    with pytest.raises(marketplace.LocalPromotionError, match="linked or non-regular"):
        marketplace.export_marketplace(
            repo,
            source_commit=clean_commit,
            source_tree=sym_tree,
            composition_tree=sym_tree,
            staged=staged3,
            deadline=time.monotonic() + 60.0,
        )


def test_persistent_marketplace_path_remains_constant_after_generation_pruning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, _dev_commit = base_tests._make_repo(tmp_path)
    dev_v1 = _write_full_marketplace(repo)
    base_tests._install_fake_pipeline(monkeypatch)
    output = tmp_path / "promoted"

    res1 = producer.promote_local(
        repo, output, commit=dev_v1, apps=("demo-app",), uv="/fake/uv", retain_retired_seconds=0.0,
    )
    assert res1["action"] == "promoted"
    assert "generation_dir" not in res1["manifest"]
    assert res1["manifest"]["marketplace_dir"] == "marketplace"
    constant_mp = output / "marketplace"
    assert (constant_mp / ".github" / "plugin" / "marketplace.json").is_file()

    # Advance dev to v2 and promote with retain_retired_seconds=0 -> constant path serves v2!
    (repo / "plugins" / "efforts" / "skills" / "planning-efforts" / "SKILL.md").write_text(
        "# Planning v2\n", encoding="utf-8",
    )
    dev_v2 = base_tests._commit(repo, "Update efforts skill to v2")
    res2 = producer.promote_local(
        repo, output, commit=dev_v2, apps=("demo-app",), uv="/fake/uv", retain_retired_seconds=0.0,
    )
    assert res2["action"] == "promoted"
    assert "generation_dir" not in res2["manifest"]
    assert res2["manifest"]["marketplace_dir"] == "marketplace"
    assert not (output / "generations").exists()
    # Constant <output>/marketplace path NEVER changed and now serves v2!
    assert (constant_mp / "plugins" / "efforts" / "skills" / "planning-efforts" / "SKILL.md").read_text(
        encoding="utf-8"
    ) == "# Planning v2\n"
    validated = promoted_footprint.validate_promoted_directory(output)
    assert promoted_footprint.promoted_marketplace_dir(output, validated) == constant_mp


def test_selector_failure_restores_previous_persistent_marketplace_and_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, _dev_commit = base_tests._make_repo(tmp_path)
    dev_v1 = _write_full_marketplace(repo)
    base_tests._install_fake_pipeline(monkeypatch)
    output = tmp_path / "promoted"

    res1 = producer.promote_local(
        repo, output, commit=dev_v1, apps=("demo-app",), uv="/fake/uv",
    )
    assert res1["action"] == "promoted"
    v1_receipt = (output / "marketplace-manifest.json").read_text(encoding="utf-8")
    v1_skill = (output / "marketplace" / "plugins" / "efforts" / "skills" / "planning-efforts" / "SKILL.md").read_text(
        encoding="utf-8"
    )

    (repo / "plugins" / "efforts" / "skills" / "planning-efforts" / "SKILL.md").write_text(
        "# Planning v2 uncommitted\n", encoding="utf-8",
    )
    dev_v2 = base_tests._commit(repo, "Update efforts skill to v2")

    def fail_selector(source: Path, destination: Path) -> None:
        raise OSError("simulated selector failure")

    monkeypatch.setattr(producer, "_replace_selector", fail_selector)
    with pytest.raises(OSError, match="simulated selector failure"):
        producer.promote_local(
            repo, output, commit=dev_v2, apps=("demo-app",), uv="/fake/uv",
        )

    # Root manifest, persistent marketplace content, and persistent receipt must all match v1.
    manifest_after = json.loads((output / "promoted-footprint.json").read_text(encoding="utf-8"))
    assert manifest_after["source_commit"] == dev_v1
    assert (output / "marketplace-manifest.json").read_text(encoding="utf-8") == v1_receipt
    assert (
        output / "marketplace" / "plugins" / "efforts" / "skills" / "planning-efforts" / "SKILL.md"
    ).read_text(encoding="utf-8") == v1_skill
    assert not any(
        p.name.startswith((".marketplace-stage-", ".marketplace-prev-", ".marketplace-manifest.json."))
        for p in output.iterdir()
    )


def test_interrupted_first_marketplace_publication_recovers_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import _local_promoted_footprint_fs as _fs

    repo, _main_commit, _dev_commit = base_tests._make_repo(tmp_path)
    dev_v1 = _write_full_marketplace(repo)
    base_tests._install_fake_pipeline(monkeypatch)
    output = tmp_path / "promoted"
    output.mkdir(mode=0o700)
    if os.name != "nt":
        output.chmod(0o700)
    _fs.write_owner_marker(output)
    (output / "generations").mkdir(mode=0o700)
    if os.name != "nt":
        (output / "generations").chmod(0o700)
    leftover_stage = output / ".marketplace-stage-0123456789ab"
    leftover_stage.mkdir()
    (leftover_stage / "partial.txt").write_text("interrupted", encoding="utf-8")
    leftover_tmp = output / ".marketplace-manifest.json.0123456789ab.tmp"
    leftover_tmp.write_text("{}", encoding="utf-8")

    res = producer.promote_local(
        repo, output, commit=dev_v1, apps=("demo-app",), uv="/fake/uv",
    )
    assert res["action"] == "promoted"
    assert not leftover_stage.exists()
    assert not leftover_tmp.exists()
    assert (output / "marketplace" / ".github" / "plugin" / "marketplace.json").is_file()

    # Pruning must only remove producer-owned temp names, never unrelated prefix-matching entries.
    user_dir = output / ".marketplace-prev-user-backup"
    user_dir.mkdir()
    (user_dir / "notes.txt").write_text("keep", encoding="utf-8")
    _fs.prune_inactive_entries(output, active_generation=None)
    assert (user_dir / "notes.txt").read_text(encoding="utf-8") == "keep"

    # Unrelated files beside the ownership marker remain refused.
    unrelated = tmp_path / "unrelated-with-owner"
    unrelated.mkdir(mode=0o700)
    if os.name != "nt":
        unrelated.chmod(0o700)
    _fs.write_owner_marker(unrelated)
    (unrelated / "notes.txt").write_text("keep out", encoding="utf-8")
    with pytest.raises(producer.LocalPromotionError, match="unrelated directory"):
        _fs.assert_safe_replace_target(unrelated)


@pytest.mark.parametrize("force_inplace", [False, True])
def test_persistent_marketplace_update_keeps_directory_present_for_interleaved_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force_inplace: bool,
) -> None:
    import threading
    import _local_promoted_marketplace_publish as _publish

    repo, _main_commit, _dev_commit = base_tests._make_repo(tmp_path)
    dev_v1 = _write_full_marketplace(repo)
    base_tests._install_fake_pipeline(monkeypatch)
    output = tmp_path / "promoted"

    import shutil

    res1 = producer.promote_local(
        repo, output, commit=dev_v1, apps=("demo-app",), uv="/fake/uv",
    )
    assert res1["action"] == "promoted"
    gen1 = tmp_path / "snap-v1"
    shutil.copytree(output, gen1)
    (repo / "plugins" / "efforts" / "skills" / "planning-efforts" / "SKILL.md").write_text(
        "# Planning v2\n", encoding="utf-8",
    )
    (repo / "plugins" / "efforts" / "skills" / "new-skill").mkdir(parents=True, exist_ok=True)
    (repo / "plugins" / "efforts" / "skills" / "new-skill" / "SKILL.md").write_text(
        "# New skill v2\n", encoding="utf-8",
    )
    (repo / "plugins" / "efforts" / "plugin.json").write_text(
        json.dumps({"name": "efforts", "version": "0.1.0", "skills": ["./skills/planning-efforts", "./skills/new-skill"]}),
        encoding="utf-8",
    )
    dev_v2 = base_tests._commit(repo, "Update efforts skill and add new skill in v2")
    res2 = producer.promote_local(
        repo, output, commit=dev_v2, apps=("demo-app",), uv="/fake/uv",
    )
    assert res2["action"] == "promoted"
    gen2 = tmp_path / "snap-v2"
    shutil.copytree(output, gen2)

    if force_inplace:
        monkeypatch.setattr(_publish, "_exchange_directories", lambda a, b: False)

    # Reset to v1 before starting reader, then publish v1 -> v2 (which adds new-skill to plugin.json).
    _publish.publish_persistent_marketplace(output, gen1, deadline=time.monotonic() + 30.0)
    catalog = output / "marketplace" / ".github" / "plugin" / "marketplace.json"
    stop = threading.Event()
    errors: list[str] = []
    reads = 0

    def reader() -> None:
        nonlocal reads
        market_root = output / "marketplace"
        while not stop.is_set():
            try:
                parsed = json.loads(catalog.read_text(encoding="utf-8"))
                plugins = parsed.get("plugins")
                if not isinstance(plugins, list) or not plugins:
                    errors.append("malformed plugins")
                    continue
                for entry in plugins:
                    src_rel = entry["source"].lstrip("./")
                    plugin_root = market_root / src_rel
                    pj_path = plugin_root / "plugin.json"
                    pj = json.loads(pj_path.read_text(encoding="utf-8"))
                    if pj.get("name") != entry["name"]:
                        errors.append(f"mismatched plugin name for {entry['name']}")
                    for declared in pj.get("skills", []):
                        skill_path = plugin_root / declared.lstrip("./")
                        if not skill_path.exists():
                            errors.append(f"missing declared path {declared}")
                reads += 1
            except PermissionError as exc:
                # On Windows, an uncoordinated reader opening a file at the exact instant
                # MoveFileExW replaces it can observe transient EACCES / ERROR_SHARING_VIOLATION.
                if os.name == "nt" and (
                    exc.errno == 13 or getattr(exc, "winerror", None) in {5, 32}
                ):
                    continue
                errors.append(f"{type(exc).__name__}: {exc}")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{type(exc).__name__}: {exc}")

    for _ in range(6):
        _publish.publish_persistent_marketplace(output, gen1, deadline=time.monotonic() + 30.0)
        stop.clear()
        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        try:
            _publish.publish_persistent_marketplace(output, gen2, deadline=time.monotonic() + 30.0)
        finally:
            stop.set()
            thread.join(timeout=5.0)

    assert reads > 0
    assert errors == [], f"Interleaved reader observed missing/corrupt marketplace: {errors[:5]}"


def test_receipt_replacement_failure_rolls_back_and_rollback_failure_retains_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import _local_promoted_marketplace_publish as _publish

    repo, _main_commit, _dev_commit = base_tests._make_repo(tmp_path)
    dev_v1 = _write_full_marketplace(repo)
    base_tests._install_fake_pipeline(monkeypatch)
    output = tmp_path / "promoted"

    import shutil

    res1 = producer.promote_local(
        repo, output, commit=dev_v1, apps=("demo-app",), uv="/fake/uv",
    )
    assert res1["action"] == "promoted"
    gen1 = tmp_path / "snap-receipt-v1"
    shutil.copytree(output, gen1)
    v1_receipt = (output / "marketplace-manifest.json").read_text(encoding="utf-8")
    v1_skill = (
        output / "marketplace" / "plugins" / "efforts" / "skills" / "planning-efforts" / "SKILL.md"
    ).read_text(encoding="utf-8")

    (repo / "plugins" / "efforts" / "skills" / "planning-efforts" / "SKILL.md").write_text(
        "# Planning v2\n", encoding="utf-8",
    )
    dev_v2 = base_tests._commit(repo, "Update efforts skill to v2")
    res2 = producer.promote_local(
        repo, output, commit=dev_v2, apps=("demo-app",), uv="/fake/uv",
    )
    assert res2["action"] == "promoted"
    gen2 = tmp_path / "snap-receipt-v2"
    shutil.copytree(output, gen2)

    # Reset live marketplace back to v1 first so we can attempt a failing v1 -> v2 publish.
    _publish.publish_persistent_marketplace(output, gen1, deadline=time.monotonic() + 30.0)
    real_replace = os.replace
    live_receipt = output / "marketplace-manifest.json"
    receipt_failed = False

    def fail_live_receipt_replace(
        src: str | os.PathLike[str], dst: str | os.PathLike[str],
    ) -> None:
        nonlocal receipt_failed
        if Path(os.fspath(dst)) == live_receipt:
            receipt_failed = True
            raise OSError("simulated receipt replace failure")
        real_replace(src, dst)

    # Case A: receipt replace fails -> rollback restores v1 marketplace + receipt and cleans backup.
    monkeypatch.setattr(os, "replace", fail_live_receipt_replace)
    with pytest.raises(OSError, match="simulated receipt replace failure"):
        _publish.begin_persistent_marketplace_update(output, gen2, deadline=time.monotonic() + 30.0)

    assert (output / "marketplace-manifest.json").read_text(encoding="utf-8") == v1_receipt
    assert (
        output / "marketplace" / "plugins" / "efforts" / "skills" / "planning-efforts" / "SKILL.md"
    ).read_text(encoding="utf-8") == v1_skill
    assert not any(p.name.startswith((".marketplace-stage-", ".marketplace-prev-")) for p in output.iterdir())

    # Case B: receipt replace fails AND rollback fails -> backup directory is retained on all platforms.
    receipt_failed = False
    real_exchange = _publish._exchange_directories
    real_sync = _publish._sync_directory_in_place

    def exchange_fail_on_rollback(first: Path, second: Path) -> bool:
        if receipt_failed:
            raise OSError("simulated rollback exchange failure")
        return real_exchange(first, second)

    def sync_fail_on_rollback(src: Path, dst: Path, *, deadline: float) -> None:
        if receipt_failed:
            raise OSError("simulated rollback sync failure")
        real_sync(src, dst, deadline=deadline)

    monkeypatch.setattr(_publish, "_exchange_directories", exchange_fail_on_rollback)
    monkeypatch.setattr(_publish, "_sync_directory_in_place", sync_fail_on_rollback)
    with pytest.raises(OSError, match="simulated receipt replace failure"):
        _publish.begin_persistent_marketplace_update(output, gen2, deadline=time.monotonic() + 30.0)

    retained_backups = [
        p for p in output.iterdir()
        if p.name.startswith((".marketplace-stage-", ".marketplace-prev-")) and p.is_dir()
    ]
    assert retained_backups, "expected backup marketplace directory to be retained when rollback fails"
    assert (
        retained_backups[0] / "plugins" / "efforts" / "skills" / "planning-efforts" / "SKILL.md"
    ).read_text(encoding="utf-8") == v1_skill


    # Case C: KeyboardInterrupt right after os.replace(temp_receipt, live_receipt) takes effect
    # (before receipt_replaced is set) still restores BOTH v1 marketplace AND v1 receipt.
    import shutil
    monkeypatch.undo()
    base_tests._install_fake_pipeline(monkeypatch)
    for leftover in list(output.iterdir()):
        if leftover.name.startswith((".marketplace-stage-", ".marketplace-prev-", ".marketplace-manifest.json.")):
            if leftover.is_dir():
                shutil.rmtree(leftover)
            else:
                leftover.unlink()
    _publish.publish_persistent_marketplace(output, gen1, deadline=time.monotonic() + 30.0)
    interrupted = False

    def replace_then_interrupt(
        src: str | os.PathLike[str], dst: str | os.PathLike[str],
    ) -> None:
        nonlocal interrupted
        real_replace(src, dst)
        if not interrupted and Path(os.fspath(dst)) == live_receipt:
            interrupted = True
            raise KeyboardInterrupt("simulated interrupt after receipt replace")

    monkeypatch.setattr(os, "replace", replace_then_interrupt)
    with pytest.raises(KeyboardInterrupt, match="after receipt replace"):
        _publish.begin_persistent_marketplace_update(output, gen2, deadline=time.monotonic() + 30.0)

    assert (output / "marketplace-manifest.json").read_text(encoding="utf-8") == v1_receipt
    assert (
        output / "marketplace" / "plugins" / "efforts" / "skills" / "planning-efforts" / "SKILL.md"
    ).read_text(encoding="utf-8") == v1_skill
    assert not any(
        p.name.startswith((".marketplace-stage-", ".marketplace-prev-", ".marketplace-manifest.json."))
        for p in output.iterdir()
    )

    # Case D: KeyboardInterrupt right after _exchange_directories() succeeds (before txn assignment)
    # reconciles the completed exchange and restores v1 marketplace without losing the backup.
    monkeypatch.undo()
    base_tests._install_fake_pipeline(monkeypatch)
    _publish.publish_persistent_marketplace(output, gen1, deadline=time.monotonic() + 30.0)
    exchange_interrupted = False

    def exchange_then_interrupt(first: Path, second: Path) -> bool:
        nonlocal exchange_interrupted
        exchanged = real_exchange(first, second)
        if exchanged and not exchange_interrupted:
            exchange_interrupted = True
            raise KeyboardInterrupt("simulated interrupt after directory exchange")
        return exchanged

    monkeypatch.setattr(_publish, "_exchange_directories", exchange_then_interrupt)
    probe_a = tmp_path / "exchange-probe-a"
    probe_b = tmp_path / "exchange-probe-b"
    probe_a.mkdir()
    probe_b.mkdir()
    supports_exchange = real_exchange(probe_a, probe_b)
    if supports_exchange:
        with pytest.raises(KeyboardInterrupt, match="after directory exchange"):
            _publish.begin_persistent_marketplace_update(output, gen2, deadline=time.monotonic() + 30.0)
        assert (output / "marketplace-manifest.json").read_text(encoding="utf-8") == v1_receipt
        assert (
            output / "marketplace" / "plugins" / "efforts" / "skills" / "planning-efforts" / "SKILL.md"
        ).read_text(encoding="utf-8") == v1_skill
        assert not any(
            p.name.startswith((".marketplace-stage-", ".marketplace-prev-", ".marketplace-manifest.json."))
            for p in output.iterdir()
        )


def test_inplace_fallback_handles_timeout_rollback_and_file_dir_transitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import _local_promoted_marketplace_publish as _publish
    import prepare_runtime_source as preparation

    repo, _main_commit, _dev_commit = base_tests._make_repo(tmp_path)
    dev_v1 = _write_full_marketplace(repo)
    # Add a file that will become a directory in v2, and a directory that will become a file in v2.
    (repo / "plugins" / "efforts" / "morph_to_dir").write_text("was a file\n", encoding="utf-8")
    (repo / "plugins" / "efforts" / "morph_to_file").mkdir(parents=True, exist_ok=True)
    (repo / "plugins" / "efforts" / "morph_to_file" / "nested.txt").write_text("was a dir\n", encoding="utf-8")
    dev_v1 = base_tests._commit(repo, "Add file/dir morph fixtures v1")

    base_tests._install_fake_pipeline(monkeypatch)
    import shutil

    output = tmp_path / "promoted"
    res1 = producer.promote_local(repo, output, commit=dev_v1, apps=("demo-app",), uv="/fake/uv")
    assert res1["action"] == "promoted"
    gen1 = tmp_path / "snap-morph-v1"
    shutil.copytree(output, gen1)
    v1_receipt = (output / "marketplace-manifest.json").read_text(encoding="utf-8")

    # Flip file -> directory and directory -> file in v2.
    (repo / "plugins" / "efforts" / "morph_to_dir").unlink()
    (repo / "plugins" / "efforts" / "morph_to_dir").mkdir()
    (repo / "plugins" / "efforts" / "morph_to_dir" / "child.txt").write_text("now a dir\n", encoding="utf-8")
    shutil.rmtree(repo / "plugins" / "efforts" / "morph_to_file")
    (repo / "plugins" / "efforts" / "morph_to_file").write_text("now a file\n", encoding="utf-8")
    dev_v2 = base_tests._commit(repo, "Flip file/dir morph fixtures v2")
    res2 = producer.promote_local(repo, output, commit=dev_v2, apps=("demo-app",), uv="/fake/uv")
    assert res2["action"] == "promoted"
    gen2 = tmp_path / "snap-morph-v2"
    shutil.copytree(output, gen2)

    # Force in-place fallback (no renameat2 exchange).
    monkeypatch.setattr(_publish, "_exchange_directories", lambda a, b: False)

    # Verify both transitions succeed in-place (v2 -> v1 and v1 -> v2).
    _publish.publish_persistent_marketplace(output, gen1, deadline=time.monotonic() + 30.0)
    assert (output / "marketplace" / "plugins" / "efforts" / "morph_to_dir").is_file()
    assert (output / "marketplace" / "plugins" / "efforts" / "morph_to_file" / "nested.txt").is_file()

    _publish.publish_persistent_marketplace(output, gen2, deadline=time.monotonic() + 30.0)
    assert (output / "marketplace" / "plugins" / "efforts" / "morph_to_dir" / "child.txt").is_file()
    assert (output / "marketplace" / "plugins" / "efforts" / "morph_to_file").is_file()

    # Now test mid-sync timeout rollback with an actually-expired publication deadline:
    # rollback must use a fresh cleanup budget and restore v1 completely (including file/dir flip!).
    _publish.publish_persistent_marketplace(output, gen1, deadline=time.monotonic() + 30.0)
    real_write_atomic = _publish._write_file_atomic
    real_remaining = preparation._remaining
    pub_deadline = time.monotonic() + 10.0
    expired_after_write = False

    def write_then_expire(
        target: Path, data: bytes, *, mode: int = 0o600, deadline: float | None = None,
    ) -> None:
        nonlocal expired_after_write
        real_write_atomic(target, data, mode=mode, deadline=deadline)
        if not expired_after_write:
            expired_after_write = True

    def remaining_with_expiry(deadline: float | None, cap: float = 30.0) -> float:
        if expired_after_write and deadline == pub_deadline:
            # Publication deadline has expired; only a fresh rollback cleanup_deadline (> pub_deadline) passes.
            return real_remaining(time.monotonic() - 1.0, cap=cap)
        return real_remaining(deadline, cap=cap)

    monkeypatch.setattr(_publish, "_write_file_atomic", write_then_expire)
    monkeypatch.setattr(preparation, "_remaining", remaining_with_expiry)
    with pytest.raises(preparation.SourcePreparationError, match="deadline"):
        _publish.begin_persistent_marketplace_update(output, gen2, deadline=pub_deadline)

    assert (output / "marketplace-manifest.json").read_text(encoding="utf-8") == v1_receipt
    assert (output / "marketplace" / "plugins" / "efforts" / "morph_to_dir").read_text(
        encoding="utf-8"
    ) == "was a file\n"
    assert (output / "marketplace" / "plugins" / "efforts" / "morph_to_file" / "nested.txt").read_text(
        encoding="utf-8"
    ) == "was a dir\n"



def test_parse_marketplace_plugins_refuses_overlapping_sources(tmp_path: Path) -> None:
    repo = tmp_path / "overlap-repo"
    repo.mkdir()
    base_tests._git(repo, "init", "-b", "dev")
    (repo / ".github" / "plugin").mkdir(parents=True)
    (repo / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({
            "name": "copilot-extensions",
            "plugins": [
                {"name": "parent", "source": "plugins/parent"},
                {"name": "child", "source": "plugins/parent/child"},
            ],
        }),
        encoding="utf-8",
    )
    commit = base_tests._commit(repo, "Overlapping plugin sources")
    with pytest.raises(marketplace.LocalPromotionError, match="overlapping plugin source"):
        marketplace.discover_expected_plugins(repo, commit, deadline=time.monotonic() + 30.0)


def test_sddl_explicit_user_access_detects_owner_rights_and_admin_owner() -> None:
    import _local_promoted_marketplace_publish as _publish

    user_sid = "S-1-5-21-100-200-300-1001"
    # Legacy OWNER RIGHTS-only protected DACL lacks an explicit TokenUser ACE.
    assert not _publish._sddl_has_explicit_user_access(
        f"O:{user_sid}D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)",
        user_sid, directory=True,
    )
    # S4U-created file/dir owned by BUILTIN\Administrators (BA or S-1-5-32-544) must fail check.
    assert not _publish._sddl_has_explicit_user_access(
        f"O:BAD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;{user_sid})",
        user_sid, directory=True,
    )
    assert not _publish._sddl_has_explicit_user_access(
        f"O:S-1-5-32-544D:AI(A;ID;FA;;;SY)(A;ID;FA;;;BA)(A;ID;FA;;;{user_sid})",
        user_sid, directory=False,
    )
    # Explicit deny ACE for TokenUser must fail check even when an allow ACE exists.
    assert not _publish._sddl_has_explicit_user_access(
        f"O:{user_sid}D:P(D;;FA;;;{user_sid})(A;;FA;;;{user_sid})",
        user_sid, directory=False,
    )
    # Directory allow ACE without OI+CI inheritance flags must fail directory check.
    assert not _publish._sddl_has_explicit_user_access(
        f"O:{user_sid}D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;{user_sid})",
        user_sid, directory=True,
    )
    # Inherit-only (IO) allow ACE grants no access to the directory itself.
    assert not _publish._sddl_has_explicit_user_access(
        f"O:{user_sid}D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICIIO;FA;;;{user_sid})",
        user_sid, directory=True,
    )
    # Read+execute hex mask (0x001200a9) lacks FILE_GENERIC_WRITE and must fail check.
    assert not _publish._sddl_has_explicit_user_access(
        f"O:{user_sid}D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;0x001200a9;;;{user_sid})",
        user_sid, directory=True,
    )
    # Hex mask covering FILE_GENERIC_READ | FILE_GENERIC_WRITE (0x0012019f / 0x001f01ff) passes.
    assert _publish._sddl_has_explicit_user_access(
        f"O:{user_sid}D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;0x0012019f;;;{user_sid})",
        user_sid, directory=True,
    )
    # Canonical explicit TokenUser SDDL (protected and inherited) passes.
    assert _publish._sddl_has_explicit_user_access(
        f"O:{user_sid}D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;{user_sid})",
        user_sid, directory=True,
    )
    assert _publish._sddl_has_explicit_user_access(
        f"O:{user_sid}D:AI(A;OICIID;FA;;;SY)(A;OICIID;FA;;;BA)(A;OICIID;FA;;;{user_sid})",
        user_sid, directory=True,
    )
    assert _publish._sddl_has_explicit_user_access(
        f"O:{user_sid}D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;{user_sid})",
        user_sid, directory=False,
    )


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL repair regression test")
def test_windows_inplace_sync_repairs_legacy_owner_rights_dacl_and_pins_token_user(
    tmp_path: Path,
) -> None:
    import ctypes
    from ctypes import wintypes

    import _local_promoted_footprint_fs as _fs
    import _local_promoted_marketplace_publish as _publish
    from source_preparation_process import procutil_module

    owner_mod = procutil_module("_daemon_instance_owner")
    user_sid = owner_mod._current_sids(os.getpid())[0]

    src = tmp_path / "src-marketplace"
    dst = tmp_path / "dst-marketplace"
    (src / ".github" / "plugin").mkdir(parents=True)
    (src / "plugins" / "demo" / "skills" / "sub").mkdir(parents=True)
    catalog_bytes = b'{"name":"demo","plugins":[{"name":"demo","source":"plugins/demo"}]}\n'
    (src / ".github" / "plugin" / "marketplace.json").write_bytes(catalog_bytes)
    (src / "plugins" / "demo" / "plugin.json").write_bytes(b'{"name":"demo","version":"1.0.0"}\n')
    (src / "plugins" / "demo" / "skills" / "sub" / "SKILL.md").write_bytes(b"# Updated skill\n")

    # Seed existing destination with unchanged marketplace.json and legacy OWNER RIGHTS-only DACL.
    (dst / ".github" / "plugin").mkdir(parents=True)
    (dst / ".github" / "plugin" / "marketplace.json").write_bytes(catalog_bytes)

    advapi, kernel = owner_mod._apis()
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    advapi.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL),
    ]
    advapi.GetSecurityDescriptorDacl.restype = wintypes.BOOL
    advapi.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    advapi.SetNamedSecurityInfoW.restype = wintypes.DWORD

    legacy_sddl = "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)"
    sd = ctypes.c_void_p()
    assert advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        legacy_sddl, 1, ctypes.byref(sd), None,
    )
    try:
        present, dacl, defaulted = wintypes.BOOL(), ctypes.c_void_p(), wintypes.BOOL()
        assert advapi.GetSecurityDescriptorDacl(
            sd, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted),
        )
        assert present.value
        assert advapi.SetNamedSecurityInfoW(
            str(dst), 1, _publish._SDDL_PROTECTED_DACL_INFO, None, None, dacl, None,
        ) == 0
    finally:
        kernel.LocalFree(sd)

    # Confirm preconditions: legacy dst lacks an explicit TokenUser ACE.
    assert not _publish._sddl_has_explicit_user_access(
        _publish._read_windows_sddl(dst), user_sid, directory=True,
    )

    _publish._sync_directory_in_place(src, dst, deadline=time.monotonic() + 30.0)

    # Repaired dst, new nested subdir, unchanged marketplace.json, and new payload files
    # all pin Owner=TokenUser and carry an explicit TokenUser allow ACE.
    assert _publish._sddl_has_explicit_user_access(
        _publish._read_windows_sddl(dst), user_sid, directory=True,
    )
    assert _publish._sddl_has_explicit_user_access(
        _publish._read_windows_sddl(dst / "plugins" / "demo" / "skills" / "sub"),
        user_sid, directory=True,
    )
    for rel in (
        ".github/plugin/marketplace.json",
        "plugins/demo/plugin.json",
        "plugins/demo/skills/sub/SKILL.md",
    ):
        written = dst / rel
        assert _publish._sddl_has_explicit_user_access(
            _publish._read_windows_sddl(written), user_sid, directory=False,
        ), f"Expected explicit TokenUser access on {written}"
        assert written.read_bytes() == (src / rel).read_bytes()

    # Selector temp file also pins Owner=TokenUser + explicit TokenUser allow ACE.
    selector_tmp = _fs.write_selector_temp(dst, {"schema": "test", "version": 1})
    try:
        assert _publish._sddl_has_explicit_user_access(
            _publish._read_windows_sddl(selector_tmp), user_sid, directory=False,
        )
    finally:
        selector_tmp.unlink(missing_ok=True)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL regression tests")
def test_windows_same_commit_unchanged_repairs_legacy_dacl_and_rejects_junction_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ctypes
    from ctypes import wintypes

    import _local_promoted_marketplace_publish as _publish
    from source_preparation_process import procutil_module

    owner_mod = procutil_module("_daemon_instance_owner")
    user_sid = owner_mod._current_sids(os.getpid())[0]

    def _apply_legacy_owner_rights_dacl(path: Path) -> None:
        advapi, kernel = owner_mod._apis()
        advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.DWORD),
        ]
        advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
        advapi.GetSecurityDescriptorDacl.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL),
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL),
        ]
        advapi.GetSecurityDescriptorDacl.restype = wintypes.BOOL
        advapi.SetNamedSecurityInfoW.argtypes = [
            wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ]
        advapi.SetNamedSecurityInfoW.restype = wintypes.DWORD
        sd = ctypes.c_void_p()
        assert advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)",
            1, ctypes.byref(sd), None,
        )
        try:
            present, dacl, defaulted = wintypes.BOOL(), ctypes.c_void_p(), wintypes.BOOL()
            assert advapi.GetSecurityDescriptorDacl(
                sd, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted),
            )
            assert present.value
            assert advapi.SetNamedSecurityInfoW(
                str(path), 1, _publish._SDDL_PROTECTED_DACL_INFO, None, None, dacl, None,
            ) == 0
        finally:
            kernel.LocalFree(sd)

    # Part A: Same-commit promote_local (action == "unchanged") still repairs BOTH a
    # legacy top-level marketplace DACL and a legacy protected nested directory even
    # when the root, marketplace/, and marketplace.json are already healthy.
    repo, _main_commit, _dev_commit = base_tests._make_repo(tmp_path)
    dev_commit = _write_full_marketplace(repo)
    base_tests._install_fake_pipeline(monkeypatch)
    output = tmp_path / "promoted"
    first = producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert first["action"] == "promoted"

    market = output / "marketplace"
    nested = market / "plugins" / "demo-app" / "skills" / "worktree"
    _apply_legacy_owner_rights_dacl(market)
    assert not _publish._sddl_has_explicit_user_access(
        _publish._read_windows_sddl(market), user_sid, directory=True,
    )

    second = producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert second["action"] == "unchanged"
    assert _publish._sddl_has_explicit_user_access(
        _publish._read_windows_sddl(market), user_sid, directory=True,
    )
    assert _publish._sddl_has_explicit_user_access(
        _publish._read_windows_sddl(market / ".github" / "plugin" / "marketplace.json"),
        user_sid, directory=False,
    )

    # Now with output, marketplace/, and marketplace.json all healthy AND the completion
    # receipt present, corrupt ONLY a nested directory with a legacy OWNER RIGHTS-only DACL
    # and confirm same-commit promotion still detects and repairs the nested descendant.
    _apply_legacy_owner_rights_dacl(nested)
    assert not _publish._sddl_has_explicit_user_access(
        _publish._read_windows_sddl(nested), user_sid, directory=True,
    )
    third = producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert third["action"] == "unchanged"
    assert _publish._sddl_has_explicit_user_access(
        _publish._read_windows_sddl(nested), user_sid, directory=True,
    )
    assert _publish._sddl_has_explicit_user_access(
        _publish._read_windows_sddl(nested / "SKILL.md"), user_sid, directory=False,
    )

    # Interruption/retry regression: with a matching receipt present, corrupt BOTH a
    # nested directory AND its protected payload file, interrupt after the directory
    # ACL is repaired (before payload file re-publication), and verify the stale receipt
    # was deleted so the retry completes the payload file repair.
    payload_file = nested / "SKILL.md"
    _apply_legacy_owner_rights_dacl(nested)
    _apply_legacy_owner_rights_dacl(payload_file)
    assert _publish._win_acl_receipt_path(output).is_file()
    real_write_atomic = _publish._write_file_atomic

    def interrupt_on_payload(
        target_path: Path, data: bytes, *, mode: int = 0o600, deadline: float | None = None,
    ) -> None:
        if target_path == payload_file:
            raise RuntimeError("simulated interruption mid-ACL repair")
        real_write_atomic(target_path, data, mode=mode, deadline=deadline)

    monkeypatch.setattr(_publish, "_write_file_atomic", interrupt_on_payload)
    with pytest.raises(RuntimeError, match="simulated interruption mid-ACL repair"):
        producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    # Directory was repaired before interruption, receipt was invalidated, payload still legacy.
    assert not _publish._win_acl_receipt_path(output).exists()
    assert _publish._sddl_has_explicit_user_access(
        _publish._read_windows_sddl(nested), user_sid, directory=True,
    )
    assert not _publish._sddl_has_explicit_user_access(
        _publish._read_windows_sddl(payload_file), user_sid, directory=False,
    )

    monkeypatch.setattr(_publish, "_write_file_atomic", real_write_atomic)
    fourth = producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert fourth["action"] == "unchanged"
    assert _publish._win_acl_receipt_path(output).is_file()
    assert _publish._sddl_has_explicit_user_access(
        _publish._read_windows_sddl(payload_file), user_sid, directory=False,
    )

    # Part B: Deterministic check that BOTH _write_temp_bytes and write_selector_temp
    # route Windows file creation through _daemon_instance_owner.open_private (never
    # plain os.open), so reverting either writer's S4U fix fails deterministically even
    # on a non-elevated runner where TokenOwner == TokenUser.
    import _local_promoted_footprint_fs as _fs

    private_calls: list[Path] = []
    real_open_private = owner_mod.open_private
    real_os_open = os.open

    def spy_open_private(path: Path, flags: int, mode: int = 0o600) -> int:
        private_calls.append(Path(path))
        return int(real_open_private(path, flags, mode))

    def forbid_plain_os_open(path: str | bytes | os.PathLike[str], flags: int, mode: int = 0o777) -> int:
        if isinstance(path, (str, os.PathLike)) and Path(path).parent == tmp_path:
            raise AssertionError(f"Expected open_private instead of plain os.open for {path}")
        return real_os_open(path, flags, mode)

    monkeypatch.setattr(owner_mod, "open_private", spy_open_private)
    monkeypatch.setattr(os, "open", forbid_plain_os_open)
    temp_payload = tmp_path / "payload.tmp"
    _publish._write_temp_bytes(temp_payload, b"payload-bytes", mode=0o600)
    assert temp_payload in private_calls
    temp_payload.unlink(missing_ok=True)

    selector_target = tmp_path / "selector-out"
    selector_target.mkdir()
    selector_tmp = _fs.write_selector_temp(selector_target, {"schema": "test", "version": 1})
    try:
        assert selector_tmp in private_calls
    finally:
        selector_tmp.unlink(missing_ok=True)
    monkeypatch.undo()

    # Part C: Linked/junctioned ancestor inside dst is rejected before mutating external directory ACL.
    external = tmp_path / "external-tree"
    (external / "demo").mkdir(parents=True)
    _apply_legacy_owner_rights_dacl(external / "demo")
    src = tmp_path / "src-junc"
    (src / "plugins" / "demo").mkdir(parents=True)
    (src / "plugins" / "demo" / "plugin.json").write_text('{"name":"demo"}\n', encoding="utf-8")
    dst = tmp_path / "dst-junc"
    dst.mkdir()
    junc = dst / "plugins"
    subprocess.run(
        ["cmd.exe", "/c", "mklink", "/J", str(junc), str(external)],
        check=True, capture_output=True, text=True, creationflags=_CREATION_FLAGS,
    )
    try:
        with pytest.raises(marketplace.LocalPromotionError, match="must not traverse links"):
            _publish._sync_directory_in_place(src, dst, deadline=time.monotonic() + 30.0)
        # External directory's legacy DACL must remain untouched because repair refused the junction.
        assert not _publish._sddl_has_explicit_user_access(
            _publish._read_windows_sddl(external / "demo"), user_sid, directory=True,
        )
    finally:
        junc.rmdir()


