"""Fail-closed validation of promoted footprints and refusal of raw source footprints."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess

import pytest

from worktree_manager import harness_state, promoted_footprint as pf


def _git(directory: Path, *arguments: str) -> str:
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    result = subprocess.run(
        ["git", "-c", f"core.hooksPath={os.devnull}", "-C", str(directory), *arguments],
        env=env, capture_output=True, text=True, check=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return result.stdout.strip()


def _init_repo(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    _git(directory, "init", "-q", "-b", "main")
    _git(directory, "config", "user.name", "Fixture")
    _git(directory, "config", "user.email", "fixture@example.invalid")


def _commit_all(directory: Path, message: str) -> str:
    _git(directory, "add", "-A")
    _git(directory, "commit", "-q", "--allow-empty", "-m", message)
    return _git(directory, "rev-parse", "HEAD")


def _pipeline_state(
    dev_head: str | None = None,
    *,
    main_before: str | None = None,
    paused: bool = False,
    pause_reason: str | None = None,
) -> dict[str, object]:
    head = dev_head or ("a" * 40)
    return {
        "schema": pf.PIPELINE_STATE_SCHEMA,
        "version": 1,
        "paused": paused,
        "pause_reason": pause_reason,
        "last_promotion": {
            "dev_head": head,
            "main_before": main_before or ("b" * 40),
            "release_id": head,
            "tag": f"promote-dev-{head}",
        },
    }


def _local_manifest(
    apps: list[str] | None = None,
    wheels_dir: str | None = "wheels",
    *,
    kind: str = "local-promotion",
) -> dict[str, object]:
    doc: dict[str, object] = {
        "schema": pf.LOCAL_MANIFEST_SCHEMA,
        "version": pf.LOCAL_MANIFEST_VERSION,
        "kind": kind,
        "source_commit": "a" * 40,
        "source_tree": "b" * 40,
        "apps": apps if apps is not None else ["worktree-manager"],
    }
    if wheels_dir is not None:
        doc["wheels_dir"] = wheels_dir
    return doc


@pytest.mark.parametrize("ref", [
    "main", "main~2", "main^1", "a" * 40, "refs/tags/v1.2.3", "v1.2.3", "refs/heads/release-2026",
])
def test_declared_reference_accepts_promoted_refspecs(ref: str) -> None:
    assert pf.validate_declared_reference(ref) == ref


@pytest.mark.parametrize("ref", [
    "dev", "DEV", "dev~1", "dev^", "refs/heads/dev", "refs/heads/dev~3",
    "origin/dev", "refs/remotes/origin/dev",
    "refs/pull/42/head", "pr/my-change", "refs/heads/pr/42", "origin/pr/42",
    "refs/remotes/origin/pr/42",
    "-flag", "+main", "main:other", "", "main ", "main\n",
])
def test_declared_reference_refuses_raw_source_and_malformed_refspecs(ref: str) -> None:
    with pytest.raises(pf.PromotedFootprintError):
        pf.validate_declared_reference(ref)


@pytest.mark.parametrize("name,expected", [
    ("copilot-extensions-promoted", True),
    ("promoted_v1.2", True),
    ("a", True),
    ("https://github.com/example/repo.git", False),
    ("example/repo", False),
    ("./local", False),
    ("../parent", False),
    ("foo..bar", False),
    ("", False),
    (".hidden", False),
])
def test_registered_repo_name_classification(name: str, expected: bool) -> None:
    assert pf.is_registered_repo_name(name) is expected


def test_validate_promoted_commit_accepts_pipeline_state_and_snapshot_and_refuses_raw_source(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    # 1. Empty / unpromoted commit without promotion provenance fails closed.
    bare = _commit_all(repo, "unpromoted")
    with pytest.raises(pf.PromotedFootprintError, match="not a promoted footprint"):
        pf.validate_promoted_commit(repo, bare)

    # 2. Raw source commit carrying .changefiles fails closed even if pipeline state were added.
    (repo / ".changefiles").mkdir()
    (repo / ".changefiles" / "sample.json").write_text("{}", encoding="utf-8")
    state_file = repo / pf.PIPELINE_STATE_PATH
    state_file.parent.mkdir(parents=True)
    state_file.write_text(json.dumps(_pipeline_state()), encoding="utf-8")
    raw_dev = _commit_all(repo, "raw dev")
    with pytest.raises(pf.PromotedFootprintError, match="raw source footprint"):
        pf.validate_promoted_commit(repo, raw_dev)

    # 3. Genuine promoted commit whose parent matches last_promotion.main_before passes.
    (repo / ".changefiles" / "sample.json").unlink()
    (repo / ".changefiles").rmdir()
    state_file.write_text(json.dumps(_pipeline_state(main_before=raw_dev)), encoding="utf-8")
    promoted = _commit_all(repo, "promoted main")
    observed = pf.validate_promoted_commit(repo, promoted)
    assert observed["kind"] == "promoted-commit"
    assert observed["commit"] == promoted
    assert observed["marker"] == pf.PIPELINE_STATE_PATH

    # 3b. Control-only pause/resume commit on top of promoted Main also passes.
    state_file.write_text(
        json.dumps(_pipeline_state(main_before=raw_dev, paused=True, pause_reason="maintenance")),
        encoding="utf-8",
    )
    paused_commit = _commit_all(repo, "pause promotion")
    observed_paused = pf.validate_promoted_commit(repo, paused_commit)
    assert observed_paused["kind"] == "promoted-commit"
    assert observed_paused["commit"] == paused_commit

    # 3c. Unpromoted source edit on top of promoted Main inheriting pipeline state fails closed.
    (repo / "README.md").write_text("unpromoted edit\n", encoding="utf-8")
    unpromoted_on_main = _commit_all(repo, "unpromoted source edit on top of main")
    with pytest.raises(pf.PromotedFootprintError, match="unpromoted changes"):
        pf.validate_promoted_commit(repo, unpromoted_on_main)

    # 3d. A source-editing amendment of a promoted commit on a non-main branch preserves
    #     parent == main_before and pipeline state, but duplicates an already-promoted dev_head.
    _git(repo, "checkout", "-q", "-b", "topic-amend", promoted)
    (repo / "README.md").write_text("amended unpromoted edit\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--amend", "--no-edit")
    amended = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    with pytest.raises(pf.PromotedFootprintError, match="amended promoted commits are refused"):
        pf.validate_promoted_commit(repo, amended)

    # 4. Promotion-snapshot commit carrying promoted-footprint.json requires verifiable
    #    composition_tree matching the commit's tree excluding promoted-footprint.json.
    state_file.unlink()
    _git(repo, "add", "-A")
    composition_tree = _git(repo, "write-tree")
    snapshot_manifest = _local_manifest(wheels_dir=None, kind="promotion-snapshot")
    (repo / pf.LOCAL_MANIFEST_NAME).write_text(json.dumps(snapshot_manifest), encoding="utf-8")
    unverified_snapshot = _commit_all(repo, "snapshot without composition_tree")
    with pytest.raises(pf.PromotedFootprintError, match="composition_tree"):
        pf.validate_promoted_commit(repo, unverified_snapshot)

    snapshot_manifest["composition_tree"] = composition_tree
    (repo / pf.LOCAL_MANIFEST_NAME).write_text(json.dumps(snapshot_manifest), encoding="utf-8")
    snapshot = _commit_all(repo, "promotion snapshot")
    observed_snap = pf.validate_promoted_commit(repo, snapshot)
    assert observed_snap["kind"] == "promoted-snapshot-commit"
    assert observed_snap["marker"] == pf.LOCAL_MANIFEST_NAME

    # 4b. A source-editing child of a promotion snapshot with unchanged manifest fails closed.
    (repo / "README.md").write_text("source edit after snapshot\n", encoding="utf-8")
    edited_child = _commit_all(repo, "unpromoted child edit on snapshot")
    with pytest.raises(pf.PromotedFootprintError, match="composition_tree"):
        pf.validate_promoted_commit(repo, edited_child)

    # 5. Malformed pipeline state (duplicate JSON keys / wrong schema) fails closed.
    (repo / pf.LOCAL_MANIFEST_NAME).unlink()
    state_file.write_text('{"schema": "copilot-extensions.release-pipeline-state", "schema": "dup"}', encoding="utf-8")
    corrupt = _commit_all(repo, "corrupt state")
    with pytest.raises(pf.PromotedFootprintError, match="Duplicate"):
        pf.validate_promoted_commit(repo, corrupt)


@pytest.mark.parametrize("bad_wheels", [None, "", "C:/external-wheels", "C:wheels", "/abs/wheels", "../outside"])
def test_local_promotion_manifest_requires_footprint_relative_wheels_dir(bad_wheels: str | None) -> None:
    manifest = _local_manifest(wheels_dir=None, kind="local-promotion")
    if bad_wheels is not None:
        manifest["wheels_dir"] = bad_wheels
    with pytest.raises(pf.PromotedFootprintError):
        pf.validate_local_manifest(manifest)

    # Explicit null wheels_dir is also refused for local-promotion.
    manifest_null = _local_manifest(wheels_dir=None, kind="local-promotion")
    manifest_null["wheels_dir"] = None
    with pytest.raises(pf.PromotedFootprintError, match="requires a nonempty wheels_dir"):
        pf.validate_local_manifest(manifest_null)


def test_validate_promoted_directory_accepts_local_promotion_and_checkout_and_refuses_raw_source(
    tmp_path: Path,
) -> None:
    # 1. Raw source directory (.changefiles present) fails closed.
    raw = tmp_path / "raw-dev"
    (raw / ".changefiles").mkdir(parents=True)
    with pytest.raises(pf.PromotedFootprintError, match="raw source footprint"):
        pf.validate_promoted_directory(raw)

    # 2. Empty directory without promotion markers fails closed.
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(pf.PromotedFootprintError, match="not a valid promoted footprint"):
        pf.validate_promoted_directory(empty)

    # 3. Local-promotion folder requires manifest + wheels_dir + declared app dirs.
    local = tmp_path / "local-promoted"
    local.mkdir()
    (local / pf.LOCAL_MANIFEST_NAME).write_text(json.dumps(_local_manifest()), encoding="utf-8")
    with pytest.raises(pf.PromotedFootprintError, match="wheels directory"):
        pf.validate_promoted_directory(local)
    (local / "wheels").mkdir()
    with pytest.raises(pf.PromotedFootprintError, match="missing declared application"):
        pf.validate_promoted_directory(local)
    (local / "apps" / "worktree-manager").mkdir(parents=True)
    observed = pf.validate_promoted_directory(local)
    assert observed["kind"] == "local-promotion"
    assert observed["marker"] == pf.LOCAL_MANIFEST_NAME

    # 3b. Directory with kind='promotion-snapshot' is refused fail-closed.
    snap_dir = tmp_path / "snapshot-dir"
    (snap_dir / "apps" / "worktree-manager").mkdir(parents=True)
    (snap_dir / pf.LOCAL_MANIFEST_NAME).write_text(
        json.dumps(_local_manifest(wheels_dir=None, kind="promotion-snapshot")),
        encoding="utf-8",
    )
    with pytest.raises(pf.PromotedFootprintError, match="kind='local-promotion'"):
        pf.validate_promoted_directory(snap_dir)

    # 4. Promoted checkout folder must be a clean Git checkout at a verified promoted commit.
    non_git = tmp_path / "copied-state-non-git"
    copied_state = non_git / pf.PIPELINE_STATE_PATH
    copied_state.parent.mkdir(parents=True)
    copied_state.write_text(json.dumps(_pipeline_state()), encoding="utf-8")
    with pytest.raises(pf.PromotedFootprintError):
        pf.validate_promoted_directory(non_git)

    checkout = tmp_path / "promoted-checkout"
    _init_repo(checkout)
    before = _commit_all(checkout, "main before")
    state_path = checkout / pf.PIPELINE_STATE_PATH
    state_path.parent.mkdir(parents=True)
    state_path.write_text(json.dumps(_pipeline_state(main_before=before)), encoding="utf-8")
    promoted_head = _commit_all(checkout, "promoted main")
    observed_checkout = pf.validate_promoted_directory(checkout)
    assert observed_checkout["kind"] == "promoted-checkout"
    assert observed_checkout["commit"] == promoted_head

    # 4b. Dirty working tree on a promoted checkout fails closed.
    (checkout / "dirty.txt").write_text("untracked\n", encoding="utf-8")
    with pytest.raises(pf.PromotedFootprintError, match="dirty checkouts"):
        pf.validate_promoted_directory(checkout)
    (checkout / "dirty.txt").unlink()

    # 4c. Unpromoted descendant commit on top of promoted checkout fails closed.
    (checkout / "extra.txt").write_text("unpromoted commit\n", encoding="utf-8")
    _commit_all(checkout, "unpromoted descendant")
    with pytest.raises(pf.PromotedFootprintError, match="unpromoted changes"):
        pf.validate_promoted_directory(checkout)

    # 5. Relative path is refused.
    with pytest.raises(pf.PromotedFootprintError, match="absolute path"):
        pf.validate_promoted_directory(Path("relative-dir"))


def test_validate_promoted_commit_enforces_deadline_during_history_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "deadline-repo"
    _init_repo(repo)
    before = _commit_all(repo, "main before")
    state_file = repo / pf.PIPELINE_STATE_PATH
    state_file.parent.mkdir(parents=True)
    state_file.write_text(json.dumps(_pipeline_state(main_before=before)), encoding="utf-8")
    _commit_all(repo, "promoted main")
    for idx in range(3):
        state_file.write_text(
            json.dumps(_pipeline_state(main_before=before, paused=bool(idx % 2), pause_reason=f"step-{idx}")),
            encoding="utf-8",
        )
        head = _commit_all(repo, f"control-{idx}")

    clock = [100.0]
    calls = [0]
    real_git = pf._default_git

    def counting_git(path: Path, *arguments: str) -> str:
        calls[0] += 1
        if calls[0] >= 5:
            clock[0] = 200.0
        return real_git(path, *arguments)

    monkeypatch.setattr("worktree_manager.promoted_footprint.time.monotonic", lambda: clock[0])
    with pytest.raises(pf.PromotedFootprintError, match="deadline exceeded"):
        pf.validate_promoted_commit(repo, head, git=counting_git, deadline=150.0)
    assert calls[0] == 5


def test_resolve_registered_promoted_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))

    registry = tmp_path / "registry"
    registry.mkdir()
    promoted = tmp_path / "promoted-folder"
    (promoted / "apps" / "worktree-manager").mkdir(parents=True)
    (promoted / "wheels").mkdir()
    (promoted / pf.LOCAL_MANIFEST_NAME).write_text(json.dumps(_local_manifest()), encoding="utf-8")

    home_promoted = fake_home / "suite-home-promoted"
    (home_promoted / "apps" / "worktree-manager").mkdir(parents=True)
    (home_promoted / "wheels").mkdir()
    (home_promoted / pf.LOCAL_MANIFEST_NAME).write_text(json.dumps(_local_manifest()), encoding="utf-8")

    raw = tmp_path / "raw-worktree"
    (raw / ".changefiles").mkdir(parents=True)

    platform_key = harness_state._exact_platform_key()
    (registry / "repos.yaml").write_text(
        json.dumps({
            "repos": {
                "suite-promoted": {"class": "reference", platform_key: str(promoted)},
                "suite-home": {"class": "reference", platform_key: "~/suite-home-promoted"},
                "suite-raw": {"class": "reference", platform_key: str(raw)},
            },
        }),
        encoding="utf-8",
    )

    folder, metadata = pf.resolve_registered_promoted_folder("suite-promoted", registry)
    assert folder == promoted
    assert metadata["kind"] == "local-promotion"

    home_folder, home_meta = pf.resolve_registered_promoted_folder("suite-home", registry)
    assert home_folder == home_promoted
    assert home_meta["kind"] == "local-promotion"

    with pytest.raises(pf.PromotedFootprintError, match="raw source footprint"):
        pf.resolve_registered_promoted_folder("suite-raw", registry)

    with pytest.raises(pf.PromotedFootprintError, match="not present"):
        pf.resolve_registered_promoted_folder("missing-repo", registry)


def test_resolve_registered_promoted_folder_uses_exact_registry_platform_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = tmp_path / "registry"
    registry.mkdir()
    wsl_folder = tmp_path / "wsl-promoted"
    linux_folder = tmp_path / "linux-promoted"
    for target in (wsl_folder, linux_folder):
        (target / "apps" / "worktree-manager").mkdir(parents=True)
        (target / "wheels").mkdir()
        (target / pf.LOCAL_MANIFEST_NAME).write_text(json.dumps(_local_manifest()), encoding="utf-8")

    (registry / "repos.yaml").write_text(
        json.dumps({
            "repos": {
                "dual-entry": {
                    "class": "reference",
                    "linux": str(linux_folder),
                    "wsl": str(wsl_folder),
                },
                "linux-only": {
                    "class": "reference",
                    "linux": str(linux_folder),
                },
            },
        }),
        encoding="utf-8",
    )

    # WSL must select the wsl key (never fall back to linux).
    monkeypatch.setattr(harness_state, "_exact_platform_key", lambda: "wsl")
    folder, _meta = pf.resolve_registered_promoted_folder("dual-entry", registry)
    assert folder == wsl_folder
    with pytest.raises(pf.PromotedFootprintError, match="no wsl path"):
        pf.resolve_registered_promoted_folder("linux-only", registry)

    # macOS uses the registry's linux key (not macos).
    monkeypatch.setattr(harness_state, "_exact_platform_key", lambda: "linux")
    monkeypatch.setattr(harness_state, "_platform_key", lambda: "macos")
    folder_mac, _meta_mac = pf.resolve_registered_promoted_folder("linux-only", registry)
    assert folder_mac == linux_folder


def test_validate_promoted_commit_admits_squash_landed_snapshot_beyond_64_main_commits(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "deep-main-repo"
    _init_repo(repo)
    main_before = _commit_all(repo, "initial main")
    state_file = repo / pf.PIPELINE_STATE_PATH
    state_file.parent.mkdir(parents=True)
    dev_head = "1" * 40
    (repo / "payload.txt").write_text("promoted content\n", encoding="utf-8")
    state_file.write_text(json.dumps(_pipeline_state(dev_head=dev_head, main_before=main_before)), encoding="utf-8")
    _git(repo, "add", "-A")
    candidate_tree = _git(repo, "write-tree")
    candidate_sha = _git(repo, "commit-tree", candidate_tree, "-p", main_before, "-m", "candidate snapshot")
    # Squash-land the exact same tree on main with a distinct commit SHA, then advance main 70 commits.
    landed = _git(repo, "commit-tree", candidate_tree, "-p", main_before, "-m", "squash-landed on main")
    current = landed
    for idx in range(70):
        current = _git(repo, "commit-tree", candidate_tree, "-p", current, "-m", f"later main {idx}")
    _git(repo, "update-ref", "refs/heads/main", current)

    observed = pf.validate_promoted_commit(repo, candidate_sha)
    assert observed["kind"] == "promoted-commit"
    assert observed["commit"] == candidate_sha

    # An amended candidate with altered content stays refused even 70+ commits behind main.
    (repo / "payload.txt").write_text("tampered content\n", encoding="utf-8")
    _git(repo, "add", "-A")
    tampered_tree = _git(repo, "write-tree")
    tampered_sha = _git(repo, "commit-tree", tampered_tree, "-p", main_before, "-m", "amended candidate")
    with pytest.raises(pf.PromotedFootprintError, match="amended promoted commits are refused"):
        pf.validate_promoted_commit(repo, tampered_sha)


def test_validate_promoted_directory_generation_backed_layout(tmp_path: Path) -> None:
    root = tmp_path / "local-promoted"
    gen = root / "generations" / "gen-001"
    (gen / "apps" / "worktree-manager").mkdir(parents=True)
    (gen / "wheels").mkdir(parents=True)
    manifest = _local_manifest(wheels_dir="generations/gen-001/wheels")
    manifest["generation_dir"] = "generations/gen-001"
    (root / pf.LOCAL_MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")

    observed = pf.validate_promoted_directory(root)
    assert observed["kind"] == "local-promotion"
    assert observed["root"] == str(root)
    assert observed["generation_root"] == str(gen)

    # Wheels outside the selected generation fail closed.
    (root / "wheels").mkdir()
    outside_wheels = dict(manifest, wheels_dir="wheels")
    (root / pf.LOCAL_MANIFEST_NAME).write_text(json.dumps(outside_wheels), encoding="utf-8")
    with pytest.raises(pf.PromotedFootprintError, match="wheels directory"):
        pf.validate_promoted_directory(root)

    # .changefiles inside the selected generation fails closed.
    (root / pf.LOCAL_MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    (gen / ".changefiles").mkdir()
    with pytest.raises(pf.PromotedFootprintError, match="raw source footprint"):
        pf.validate_promoted_directory(root)
    (gen / ".changefiles").rmdir()

    # Traversal in generation_dir fails closed.
    bad_gen = dict(manifest, generation_dir="../escape")
    (root / pf.LOCAL_MANIFEST_NAME).write_text(json.dumps(bad_gen), encoding="utf-8")
    with pytest.raises(pf.PromotedFootprintError, match="invalid generation_dir"):
        pf.validate_promoted_directory(root)


def _make_local_promotion_dir(root: Path, *, commit: str = "a" * 40, gen_id: str | None = None) -> Path:
    if gen_id is not None:
        gen = root / "generations" / gen_id
        (gen / "apps" / "worktree-manager").mkdir(parents=True)
        (gen / "wheels").mkdir(parents=True)
        manifest = _local_manifest(wheels_dir=f"generations/{gen_id}/wheels")
        manifest["source_commit"] = commit
        manifest["generation_dir"] = f"generations/{gen_id}"
        (root / pf.LOCAL_MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    else:
        (root / "apps" / "worktree-manager").mkdir(parents=True)
        (root / "wheels").mkdir(parents=True)
        manifest = _local_manifest()
        manifest["source_commit"] = commit
        (root / pf.LOCAL_MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    return root


def test_resolve_promoted_footprint_override_precedence_and_tilde(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    cfg_root = home / ".copilot-extensions"
    cfg_root.mkdir()
    from_file = _make_local_promotion_dir(home / "from-file", commit="1" * 40, gen_id="g1")
    from_env = _make_local_promotion_dir(tmp_path / "from-env", commit="2" * 40)
    from_cli = _make_local_promotion_dir(tmp_path / "from-cli", commit="3" * 40)

    # Unconfigured returns None.
    assert pf.resolve_promoted_footprint_override(root=cfg_root, env={}) is None

    # Config file with ~ expansion resolves when explicit and env are unset.
    (cfg_root / pf.OVERRIDE_FILE_NAME).write_text(
        json.dumps({
            "schema": pf.OVERRIDE_SCHEMA,
            "version": pf.OVERRIDE_VERSION,
            "path": "~/from-file",
        }),
        encoding="utf-8",
    )
    resolved = pf.resolve_promoted_footprint_override(root=cfg_root, env={})
    assert resolved is not None
    folder, meta = resolved
    assert folder == from_file
    assert meta["manifest"]["source_commit"] == "1" * 40
    assert pf.promoted_generation_root(folder, meta) == from_file / "generations" / "g1"

    # Empty env value does not override config file.
    resolved_empty_env = pf.resolve_promoted_footprint_override(
        root=cfg_root, env={pf.OVERRIDE_ENV: ""},
    )
    assert resolved_empty_env is not None and resolved_empty_env[0] == from_file

    # Env overrides config file.
    resolved_env = pf.resolve_promoted_footprint_override(
        root=cfg_root, env={pf.OVERRIDE_ENV: str(from_env)},
    )
    assert resolved_env is not None
    assert resolved_env[0] == from_env
    assert pf.promoted_generation_root(*resolved_env) == from_env

    # Explicit CLI overrides env and config file.
    resolved_cli = pf.resolve_promoted_footprint_override(
        explicit=str(from_cli), root=cfg_root, env={pf.OVERRIDE_ENV: str(from_env)},
    )
    assert resolved_cli is not None
    assert resolved_cli[0] == from_cli


def test_resolve_promoted_footprint_override_fails_closed(tmp_path: Path) -> None:
    cfg_root = tmp_path / "suite-root"
    cfg_root.mkdir()
    valid = _make_local_promotion_dir(tmp_path / "valid")

    # Empty explicit string fails closed instead of falling through to env/config.
    with pytest.raises(pf.PromotedFootprintError, match="nonempty path"):
        pf.resolve_promoted_footprint_override(
            explicit="", root=cfg_root, env={pf.OVERRIDE_ENV: str(valid)},
        )

    # Whitespace-only env value fails closed.
    with pytest.raises(pf.PromotedFootprintError, match="nonempty path"):
        pf.resolve_promoted_footprint_override(
            root=cfg_root, env={pf.OVERRIDE_ENV: "   "},
        )

    # Relative path fails closed.
    with pytest.raises(pf.PromotedFootprintError, match="absolute path"):
        pf.resolve_promoted_footprint_override(explicit="relative/path", root=cfg_root, env={})

    # Missing target directory fails closed.
    with pytest.raises(pf.PromotedFootprintError, match="does not exist"):
        pf.resolve_promoted_footprint_override(
            explicit=str(tmp_path / "missing"), root=cfg_root, env={},
        )

    # Raw source directory (.changefiles) fails closed.
    raw = tmp_path / "raw-source"
    (raw / ".changefiles").mkdir(parents=True)
    with pytest.raises(pf.PromotedFootprintError, match="raw source footprint"):
        pf.resolve_promoted_footprint_override(explicit=str(raw), root=cfg_root, env={})

    # Malformed config file fails closed.
    override_file = cfg_root / pf.OVERRIDE_FILE_NAME
    override_file.write_text("{not-json", encoding="utf-8")
    with pytest.raises(pf.PromotedFootprintError, match="Invalid"):
        pf.resolve_promoted_footprint_override(root=cfg_root, env={})

    # Wrong schema fails closed.
    override_file.write_text(
        json.dumps({"schema": "wrong.schema", "version": 1, "path": str(valid)}),
        encoding="utf-8",
    )
    with pytest.raises(pf.PromotedFootprintError, match="Unsupported"):
        pf.resolve_promoted_footprint_override(root=cfg_root, env={})

    # Symlinked override config fails closed.
    override_file.unlink()
    target_cfg = tmp_path / "real-override.json"
    target_cfg.write_text(
        json.dumps({"schema": pf.OVERRIDE_SCHEMA, "version": 1, "path": str(valid)}),
        encoding="utf-8",
    )
    try:
        override_file.symlink_to(target_cfg)
    except OSError:
        return
    with pytest.raises(pf.PromotedFootprintError, match="linked paths"):
        pf.resolve_promoted_footprint_override(root=cfg_root, env={})


def test_resolve_promoted_footprint_override_allows_absent_file_under_symlinked_profile(
    tmp_path: Path,
) -> None:
    real_home = tmp_path / "real-home"
    (real_home / ".copilot-extensions").mkdir(parents=True)
    linked_home = tmp_path / "linked-home"
    try:
        linked_home.symlink_to(real_home, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    linked_root = linked_home / ".copilot-extensions"

    # No override file present: symlinked profile ancestor must NOT break the remote path.
    assert pf.resolve_promoted_footprint_override(root=linked_root, env={}) is None

    # Once an override file actually exists under the symlinked ancestor, fail closed.
    valid = _make_local_promotion_dir(tmp_path / "valid")
    (real_home / ".copilot-extensions" / pf.OVERRIDE_FILE_NAME).write_text(
        json.dumps({"schema": pf.OVERRIDE_SCHEMA, "version": 1, "path": str(valid)}),
        encoding="utf-8",
    )
    with pytest.raises(pf.PromotedFootprintError, match="linked paths"):
        pf.resolve_promoted_footprint_override(root=linked_root, env={})


def test_validate_promoted_directory_validates_marketplace_dir_and_helper(tmp_path: Path) -> None:
    # 1. Invalid marketplace_dir schema fails closed.
    bad_manifest = _local_manifest()
    bad_manifest["marketplace_dir"] = "../escape"
    with pytest.raises(pf.PromotedFootprintError, match="invalid marketplace_dir"):
        pf.validate_local_manifest(bad_manifest)

    # 2. Valid local-promotion generation with constant top-level marketplace_dir returns <root>/marketplace.
    root = _make_local_promotion_dir(tmp_path / "with-market", gen_id="g1")
    root_manifest = json.loads((root / pf.LOCAL_MANIFEST_NAME).read_text(encoding="utf-8"))
    top_market = root / "marketplace"
    (top_market / ".github" / "plugin").mkdir(parents=True)
    (top_market / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({"name": "copilot-extensions", "plugins": [{"name": "efforts", "source": "./plugins/efforts"}]}),
        encoding="utf-8",
    )
    (top_market / "plugins" / "efforts").mkdir(parents=True)
    (top_market / "plugins" / "efforts" / "plugin.json").write_text('{"name":"efforts"}\n', encoding="utf-8")
    top_manifest = {**root_manifest, "marketplace_dir": "marketplace"}
    (root / pf.LOCAL_MANIFEST_NAME).write_text(json.dumps(top_manifest), encoding="utf-8")
    validated_top = pf.validate_promoted_directory(root)
    assert pf.promoted_marketplace_dir(root, validated_top) == top_market

    # 2b. Dual-field mixed-version manifest (marketplace_dir under generation_dir +
    # persistent_marketplace_dir at root) validates both and prefers <root>/marketplace.
    gen_dir = root / "generations" / "g1"
    market = gen_dir / "marketplace"
    (market / ".github" / "plugin").mkdir(parents=True)
    (market / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({"name": "copilot-extensions", "plugins": [{"name": "efforts", "source": "./plugins/efforts"}]}),
        encoding="utf-8",
    )
    (market / "plugins" / "efforts").mkdir(parents=True)
    (market / "plugins" / "efforts" / "plugin.json").write_text(json.dumps({"name": "efforts"}), encoding="utf-8")

    dual_manifest = {
        **root_manifest,
        "marketplace_dir": "generations/g1/marketplace",
        "persistent_marketplace_dir": "marketplace",
    }
    (root / pf.LOCAL_MANIFEST_NAME).write_text(json.dumps(dual_manifest), encoding="utf-8")
    validated_dual = pf.validate_promoted_directory(root)
    assert pf.promoted_marketplace_dir(root, validated_dual) == top_market

    # 2c. Legacy generation-scoped marketplace_dir (without persistent_marketplace_dir) remains valid.
    root_manifest["marketplace_dir"] = "generations/g1/marketplace"
    (root / pf.LOCAL_MANIFEST_NAME).write_text(json.dumps(root_manifest), encoding="utf-8")

    validated = pf.validate_promoted_directory(root)
    assert validated["marketplace_root"] == str(market)
    assert pf.promoted_marketplace_dir(root, validated) == market

    # 3. Missing declared plugin.json fails closed.
    (market / "plugins" / "efforts" / "plugin.json").unlink()
    with pytest.raises(pf.PromotedFootprintError, match="missing plugin.json"):
        pf.validate_promoted_directory(root)

    # 4. Presence of .changefiles inside marketplace_dir fails closed.
    (market / "plugins" / "efforts" / "plugin.json").write_text(json.dumps({"name": "efforts"}), encoding="utf-8")
    (market / ".changefiles").mkdir()
    with pytest.raises(pf.PromotedFootprintError, match=r"\.changefiles"):
        pf.validate_promoted_directory(root)
    (market / ".changefiles").rmdir()

    # 5. Missing marketplace_dir directory fails closed.
    bad_root_manifest = dict(root_manifest)
    bad_root_manifest["marketplace_dir"] = "generations/g1/no-such-marketplace"
    (root / pf.LOCAL_MANIFEST_NAME).write_text(json.dumps(bad_root_manifest), encoding="utf-8")
    with pytest.raises(pf.PromotedFootprintError, match="marketplace directory is missing"):
        pf.validate_promoted_directory(root)

    # 6. Legacy generation with manifest-only marketplace/ and NO marketplace_dir returns None.
    legacy_root = _make_local_promotion_dir(tmp_path / "legacy-market", gen_id="g0")
    legacy_market = legacy_root / "generations" / "g0" / "marketplace"
    (legacy_market / ".github" / "plugin").mkdir(parents=True)
    (legacy_market / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({"name": "copilot-extensions", "plugins": [{"name": "efforts", "source": "./plugins/efforts"}]}),
        encoding="utf-8",
    )
    (legacy_market / "plugins" / "efforts").mkdir(parents=True)
    (legacy_market / "plugins" / "efforts" / "plugin.json").write_text(
        json.dumps({"name": "efforts"}), encoding="utf-8",
    )
    legacy_validated = pf.validate_promoted_directory(legacy_root)
    assert "marketplace_root" not in legacy_validated
    assert pf.promoted_marketplace_dir(legacy_root, legacy_validated) is None



