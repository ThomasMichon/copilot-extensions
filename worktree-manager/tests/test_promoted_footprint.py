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


def _pipeline_state(dev_head: str | None = None) -> dict[str, object]:
    head = dev_head or ("a" * 40)
    return {
        "schema": pf.PIPELINE_STATE_SCHEMA,
        "version": 1,
        "paused": False,
        "pause_reason": None,
        "last_promotion": {
            "dev_head": head,
            "main_before": "b" * 40,
            "release_id": head,
            "tag": f"promote-dev-{head}",
        },
    }


def _local_manifest(apps: list[str] | None = None, wheels_dir: str | None = "wheels") -> dict[str, object]:
    doc: dict[str, object] = {
        "schema": pf.LOCAL_MANIFEST_SCHEMA,
        "version": pf.LOCAL_MANIFEST_VERSION,
        "kind": "local-promotion",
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

    # 3. Genuine promoted commit with release-pipeline-state and no .changefiles passes.
    (repo / ".changefiles" / "sample.json").unlink()
    (repo / ".changefiles").rmdir()
    promoted = _commit_all(repo, "promoted main")
    observed = pf.validate_promoted_commit(repo, promoted)
    assert observed["kind"] == "promoted-commit"
    assert observed["commit"] == promoted
    assert observed["marker"] == pf.PIPELINE_STATE_PATH

    # 4. Promotion-snapshot commit carrying promoted-footprint.json passes.
    state_file.unlink()
    (repo / pf.LOCAL_MANIFEST_NAME).write_text(json.dumps(_local_manifest()), encoding="utf-8")
    snapshot = _commit_all(repo, "promotion snapshot")
    observed_snap = pf.validate_promoted_commit(repo, snapshot)
    assert observed_snap["kind"] == "promoted-snapshot-commit"
    assert observed_snap["marker"] == pf.LOCAL_MANIFEST_NAME

    # 5. Malformed pipeline state (duplicate JSON keys / wrong schema) fails closed.
    (repo / pf.LOCAL_MANIFEST_NAME).unlink()
    state_file.write_text('{"schema": "copilot-extensions.release-pipeline-state", "schema": "dup"}', encoding="utf-8")
    corrupt = _commit_all(repo, "corrupt state")
    with pytest.raises(pf.PromotedFootprintError, match="Duplicate"):
        pf.validate_promoted_commit(repo, corrupt)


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

    # 4. Promoted checkout folder carrying .github/release-pipeline-state.json passes.
    checkout = tmp_path / "promoted-checkout"
    state_path = checkout / pf.PIPELINE_STATE_PATH
    state_path.parent.mkdir(parents=True)
    state_path.write_text(json.dumps(_pipeline_state()), encoding="utf-8")
    observed_checkout = pf.validate_promoted_directory(checkout)
    assert observed_checkout["kind"] == "promoted-checkout"

    # 5. Relative path is refused.
    with pytest.raises(pf.PromotedFootprintError, match="absolute path"):
        pf.validate_promoted_directory(Path("relative-dir"))


def test_resolve_registered_promoted_folder(tmp_path: Path) -> None:
    registry = tmp_path / "registry"
    registry.mkdir()
    promoted = tmp_path / "promoted-folder"
    (promoted / "apps" / "worktree-manager").mkdir(parents=True)
    (promoted / "wheels").mkdir()
    (promoted / pf.LOCAL_MANIFEST_NAME).write_text(json.dumps(_local_manifest()), encoding="utf-8")

    raw = tmp_path / "raw-worktree"
    (raw / ".changefiles").mkdir(parents=True)

    platform_key = harness_state._platform_key()
    (registry / "repos.yaml").write_text(
        json.dumps({
            "repos": {
                "suite-promoted": {"class": "reference", platform_key: str(promoted)},
                "suite-raw": {"class": "reference", platform_key: str(raw)},
            },
        }),
        encoding="utf-8",
    )

    folder, metadata = pf.resolve_registered_promoted_folder("suite-promoted", registry)
    assert folder == promoted
    assert metadata["kind"] == "local-promotion"

    with pytest.raises(pf.PromotedFootprintError, match="raw source footprint"):
        pf.resolve_registered_promoted_folder("suite-raw", registry)

    with pytest.raises(pf.PromotedFootprintError, match="not present"):
        pf.resolve_registered_promoted_folder("missing-repo", registry)
